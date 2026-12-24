"""R873 (row 535, docket row 409 stage 7): the corpus segment files in a volume backup.

A segmented corpus is the shared file plus ``corpus/seg-<n>.db`` files (R826). A backup of it is complete or says it is not
(R873 (3)): every registered segment file in state ``open`` or ``closed`` rides as its own member, its bytes exactly as on
disk (SQLCipher ciphertext for an encrypted corpus, never decrypted here, like the shared file), and one that cannot be
read is listed "not backed up" with its reason and, where it could be counted, its article count. A ``reserved`` or
``abandoned`` registry row is not corpus and is named by number only.

The inventory is taken INSIDE :func:`segment_open.frozen_files` (no segment write of this process runs or starts while it is
held, readers carry on), which the backup takes inside the write gate and holds until the shared file's image is taken
(streamed, or copied), so the files streamed are the files counted and the same moment as the shared file. When the
backup copies the shared file, the segments are copied under that same freeze (:func:`copy_files`, into the backup's
private temporary folder) and the copies are streamed.
The open source-delete intents are recorded as pending, counts only (R856 (3), R862 (3)); the at-rest record (nonce, run
token, R820/R828 evidence) is never carried (R828).

Nothing here writes in the corpus folder, opens a file there for writing, or builds a segment path by hand: a path is
``segment_open.corpus_folder() / segments.segment_file_name(n)``, and a registry ``file_name`` that disagrees with it is
refused, never followed."""

from __future__ import annotations

import logging
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

#: The manifest role of a segment member, and the prefix of its member name (``corpus-seg-<n>``).
ROLE = "corpus-segment"
MEMBER_PREFIX = "corpus-seg-"

#: The states whose file is corpus and rides in the backup (R873 (3)); the others are listed by number.
BACKED_UP_STATES = ("open", "closed")

_SQLITE_MAGIC = b"SQLite format 3\x00"


_MEMBER_NAME = re.compile(r"corpus-seg-[1-9][0-9]{0,3}")


def is_segment_member(entry: Any) -> bool:
    """Whether a manifest member entry is a corpus segment: the role AND a name of the segment shape, so a signed entry
    naming another file (the corpus, the custody log) with this role is never treated as a non-critical segment."""
    return (
        isinstance(entry, dict)
        and entry.get("role") == ROLE
        and isinstance(entry.get("name"), str)
        and bool(_MEMBER_NAME.fullmatch(entry["name"]))
    )


def member_name(seg_no: int) -> str:
    from src.database.segments import segment_file_name

    segment_file_name(seg_no)  # refuses anything but a whole number 1..9999
    return f"{MEMBER_PREFIX}{seg_no}"


@dataclass
class SegmentFile:
    """One registered segment file to stream: where it is, and its manifest entry (without the member's own digests)."""

    seg_no: int
    path: Path
    entry: dict[str, Any]
    ident: tuple[int, int] | None = None  # (device, inode) of the very file that was opened, checked and counted


@dataclass
class Inventory:
    """What the backup carries of the corpus segments and what it says about the rest."""

    files: list[SegmentFile] = field(default_factory=list)
    not_backed_up: list[dict[str, Any]] = field(default_factory=list)
    not_corpus: list[int] = field(default_factory=list)
    pending_deletes: list[dict[str, Any]] | None = None
    registry_unread: bool = False

    def manifest_block(self, emitted: dict[int, dict[str, Any]]) -> dict[str, Any]:
        """The manifest's ``segments`` block: every streamed file with its member's digest and size, every file left out
        with its reason, the registry rows that are not corpus, and the pending deletes."""
        backed = []
        for f in self.files:
            e = emitted.get(f.seg_no)
            if e is None:
                continue
            backed.append({**f.entry, "sha256": e["plaintext_sha256"], "bytes": e["plaintext_bytes"]})
        return {
            "files": backed,
            "not_backed_up": list(self.not_backed_up),
            "not_corpus": list(self.not_corpus),
            "pending_deletes": self.pending_deletes,
            "registry_read": not self.registry_unread,
        }

    def notes(self) -> list[str]:
        """Plain sentences for the backup's summary (counts and numbers only, never a path)."""
        out: list[str] = []
        if self.registry_unread:
            out.append("the corpus segment list could not be read: this backup may not hold every corpus file")
        if self.files:
            out.append(f"{len(self.files)} corpus segment file(s) ride in this backup")
        for m in self.not_backed_up:
            n = m.get("articles")
            what = f"{n} article(s)" if isinstance(n, int) else "its articles could not be counted"
            out.append(f"corpus segment {m['seg_no']} is not in this backup ({m['reason']}); {what}")
        if self.not_corpus:
            out.append("segment numbers reserved, abandoned or joined into another part, holding no corpus: " + ", ".join(map(str, self.not_corpus)))
        if self.pending_deletes:
            out.append(
                f"{len(self.pending_deletes)} source deletion(s) were pending; a restore leaves out their articles in the"
                " corpus segment files"
            )
        if self.pending_deletes is None:
            out.append("the pending source deletions could not be read")
        return out

    @property
    def complete(self) -> bool:
        return not self.registry_unread and not self.not_backed_up


#: ``take_inventory``'s default: open a session of its own. A backup inside the write gate passes the session it took
#: BEFORE the gate instead (the connection first, then the gate: ``writer.connection_first``), or None when that could not
#: be had, which reads as "could not be read", never as "no segments".
OWN_SESSION: Any = object()


@contextmanager
def _session(session: Any) -> Iterator[Any]:
    if session is not OWN_SESSION:
        if session is None:
            raise RuntimeError("no database connection was available before the write gate")
        yield session
        return
    from src.database.session import SessionLocal

    with SessionLocal() as s:
        yield s


def _registry_rows(session: Any = OWN_SESSION) -> list[dict[str, Any]] | None:
    """The registry's file rows (every state), read from the shared file; None when it could not be read."""
    from src.database import segments

    try:
        with _session(session) as s:
            con = s.connection().connection.driver_connection
            return segments.file_manifest(con)
    except Exception as exc:  # noqa: BLE001 - an unread registry is said in the backup, never taken as "no segments"
        log_failure(_LOG, "backup: the corpus segment registry could not be read", exc, level=logging.WARNING)
        return None


def open_intents(session: Any = OWN_SESSION) -> list[dict[str, Any]] | None:
    """The open source-delete intents, counts only (R856 (3), R862 (3)); None when they could not be read."""
    from src.database import segment_delete

    try:
        with _session(session) as s:
            return segment_delete.open_intents(s)
    except Exception as exc:  # noqa: BLE001 - said as not read, never as "none pending"
        log_failure(_LOG, "backup: the pending source deletions could not be read", exc, level=logging.WARNING)
        return None


def _plain_single_file(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1


def _header_encrypted(path: Path) -> bool | None:
    """Whether the file's first 16 bytes are not SQLite's plaintext magic, read through the descriptor kept for a file
    SQLite may hold (R789); None when the header could not be read."""
    from src.database import connect

    try:
        with connect.store_file(path) as fh:
            fh.seek(0)
            head = fh.read(16)
    except OSError:
        return None
    if len(head) < 16:
        return None
    return head != _SQLITE_MAGIC


def _newsletter_sources(session: Any = OWN_SESSION) -> list[int] | None:
    """The shared file's newsletter bucket source ids (the same domains the shared file's filter drops); None when unread."""
    from src.backup.artifact import _NEWSLETTER_DOMAINS

    try:
        with _session(session) as s:
            con = s.connection().connection.driver_connection
            if con is None:
                return None
            marks = ",".join("?" * len(_NEWSLETTER_DOMAINS))
            return [int(r[0]) for r in con.execute(
                f"SELECT id FROM sources WHERE domain IN ({marks})", tuple(_NEWSLETTER_DOMAINS))]  # noqa: S608  # nosec B608 # only ?-placeholders
    except Exception as exc:  # noqa: BLE001 - unread means every segment is held back, never sent unfiltered
        log_failure(_LOG, "backup: the newsletter sources could not be read", exc, level=logging.WARNING)
        return None


def _article_count(seg_no: int, newsletter_sources: list[int] | None = None) -> tuple[int | None, str | None]:
    """The segment's article count through the live set's own connection, or (None, reason) when it is not open. With
    ``newsletter_sources`` (the backup excludes newsletters) a segment holding any newsletter article gives
    (count, "holds_newsletters"): its file cannot ride as it is without carrying them."""
    from src.database import segment_open

    cur = segment_open.current_set()
    if cur is None:
        return None, "not_open"
    for u in cur.status().get("unavailable", []):
        if u.get("segment") == seg_no:
            return None, str(u.get("reason") or "unavailable")
    with cur.borrow(seg_no) as con:
        if con is None:
            return None, "not_open"
        try:
            n = int(con.execute("SELECT count(*) FROM articles").fetchone()[0])
            if newsletter_sources is not None and n:
                marks = ",".join("?" * len(newsletter_sources)) or "NULL"
                held = con.execute(
                    f"SELECT EXISTS (SELECT 1 FROM articles WHERE newsletter_attached_via IS NOT NULL"  # noqa: S608  # nosec B608
                    f" OR source_id IN ({marks}))", tuple(newsletter_sources)).fetchone()[0]
                if held:
                    return n, "holds_newsletters"
            return n, None
        except Exception as exc:  # noqa: BLE001 - a segment that cannot be counted is not backed up as if whole
            log_failure(_LOG, "backup: a corpus segment could not be counted", exc, level=logging.DEBUG)
            return None, "unreadable"


#: How long the list of parts waits for parts that are being opened.
PARTS_OPEN_WAIT_S = 30.0


def take_inventory(*, include_newsletters: bool = True, session: Any = OWN_SESSION) -> Inventory | None:
    """The live corpus's segments, taken inside :func:`segment_open.frozen_files`. None when no segment file is registered
    and the registry was read (every corpus before the segment switch): the backup is then exactly as before.

    A backup that excludes newsletters cannot filter a segment file it streams as it is on disk, so a segment holding any
    newsletter article is listed "not backed up" (``holds_newsletters``) with its count, never carried with them.

    ``session``: the one the backup checked out before it took the write gate (the connection first, then the gate), so
    nothing here waits for the pool while the gate is held; by default a session of its own."""
    from src.database import segment_open, segments

    rows = _registry_rows(session)
    if rows is None:
        return Inventory(registry_unread=True, pending_deletes=open_intents(session))
    if not rows:
        return None
    # A join of two parts, or an encrypt, may have ended a moment ago: its parts are being opened again. Bounded: this may run
    # with the app's write gate held.
    segment_open.wait_opened(PARTS_OPEN_WAIT_S)
    inv = Inventory(pending_deletes=open_intents(session))
    nl_sources: list[int] | None = None
    nl_unread = False
    if not include_newsletters:
        nl_sources = _newsletter_sources(session)
        nl_unread = nl_sources is None
    folder = segment_open.corpus_folder()
    for r in rows:
        n = int(r["seg_no"])
        if r["state"] not in BACKED_UP_STATES:
            inv.not_corpus.append(n)
            continue
        try:
            expected = segments.segment_file_name(n)
        except Exception:  # noqa: BLE001 - a number out of range is no file of ours
            inv.not_backed_up.append({"seg_no": n, "reason": "not_a_segment_file", "articles": None})
            continue
        path = folder / expected
        if r.get("file_name") != expected or not _plain_single_file(path):
            inv.not_backed_up.append({"seg_no": n, "reason": "not_a_segment_file", "articles": None})
            continue
        if nl_unread:
            inv.not_backed_up.append({"seg_no": n, "reason": "newsletters_not_checked", "articles": None})
            continue
        if segment_open._journal_left(path):
            # Under frozen_files no write of this process runs, so a journal here is one a crash left: not a whole image.
            # Counted when the live set still reads it (a hot journal usually makes it unavailable: then not counted).
            articles, why = _article_count(n)
            inv.not_backed_up.append(
                {"seg_no": n, "reason": "interrupted_write", "articles": articles if why is None else None}
            )
            continue
        articles, why = _article_count(n, nl_sources)
        if why == "holds_newsletters":
            inv.not_backed_up.append({"seg_no": n, "reason": why, "articles": articles})
            continue
        if why is not None:
            inv.not_backed_up.append({"seg_no": n, "reason": why, "articles": None})
            continue
        enc = _header_encrypted(path)
        if enc is None:
            inv.not_backed_up.append({"seg_no": n, "reason": "unreadable", "articles": articles})
            continue
        lo, hi = int(r["id_lo"]), (None if r["id_hi"] is None else int(r["id_hi"]))
        inv.files.append(SegmentFile(n, path, {
            "seg_no": n,
            "member": member_name(n),
            "state": r["state"],
            "id_lo": lo,
            "id_hi": hi,
            "identity": [n, lo, hi],
            "encrypted": enc,
            "articles": articles,
        }, _opened_from(n)))
    return inv


def _opened_from(seg_no: int) -> tuple[int, int] | None:
    from src.database import segment_open

    cur = segment_open.current_set()
    return None if cur is None else cur.opened_from(seg_no)


def estimated_sizes() -> list[int]:
    """The on-disk sizes of the registered ``open``/``closed`` segment files, read before the backup sizes its volumes and
    checks the destination's free space (the inventory itself is taken later, inside the freeze, and may differ). Empty
    when nothing is registered or the registry cannot be read: the inventory then says so."""
    from src.database import segment_open, segments

    rows = _registry_rows()
    if not rows:
        return []
    folder = segment_open.corpus_folder()
    out: list[int] = []
    for r in rows:
        if r["state"] not in BACKED_UP_STATES:
            continue
        try:
            st = os.lstat(folder / segments.segment_file_name(int(r["seg_no"])))
        except Exception:  # noqa: BLE001 - a file that cannot be sized is listed by the inventory, not here
            continue
        if stat.S_ISREG(st.st_mode):
            out.append(st.st_size)
    return out


def unfrozen_inventory(session: Any = OWN_SESSION) -> Inventory | None:
    """R873 with row 576: the segment files could not be frozen (``segment_open.FreezeTimedOut``: a segment write ran past
    the wait), so none of them is a fixed image and none rides. Every ``open``/``closed`` file is listed "not backed up"
    (``not_frozen``) with its article count where the live set can count it, and the backup says it is incomplete. None
    when no segment file is registered and the registry was read."""
    rows = _registry_rows(session)
    if rows is None:
        return Inventory(registry_unread=True, pending_deletes=open_intents(session))
    if not rows:
        return None
    inv = Inventory(pending_deletes=open_intents(session))
    for r in rows:
        n = int(r["seg_no"])
        if r["state"] not in BACKED_UP_STATES:
            inv.not_corpus.append(n)
            continue
        articles, why = _article_count(n)
        inv.not_backed_up.append({"seg_no": n, "reason": "not_frozen", "articles": articles if why is None else None})
    return inv


_COPY_CHUNK = 4 * 1024 * 1024


class CopyStopped(Exception):  # noqa: N818 - named for what happened, like VolumeStopped
    """The person stopped the backup while the segment files were copied."""


def _named_now(path: Path) -> tuple[int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return int(st.st_dev), int(st.st_ino)


def copy_files(inv: Inventory, into: Path, should_stop: Any = None) -> int:
    """Copy each listed segment file into the private folder ``into`` (owner only, 0700; each copy 0600, created new,
    never through a link), read through the descriptor kept for a file SQLite may hold (R789), and point the inventory at
    the copies. Used when the backup copies the shared file (a reader held the log, or newsletters are filtered): the
    segments are copied under the same freeze, so the two are one moment of the corpus, and the backup then streams the
    copies after the freeze is released. Bytes as on disk (ciphertext for an encrypted corpus). A file that could not be
    copied is listed "not backed up" (``unreadable``) with its count; a stop raises :class:`CopyStopped`. Returns the
    bytes copied."""
    from src.backup.regular_file import create_new
    from src.database import connect

    into.mkdir(mode=0o700, exist_ok=False)
    total = 0
    kept: list[SegmentFile] = []
    for f in inv.files:
        dst = into / f.entry["member"]
        # Another server on this data folder can replace a part between the list and the end of its copy (a join of two parts, an
        # encrypt), and then overwrites the old file in place: what is at the name must be the file that was counted, before
        # and after the copy, or the part is not backed up.
        was = f.ident or _named_now(f.path)
        try:
            if was is None or _named_now(f.path) != was:
                raise OSError("the part was replaced after it was listed")
            with connect.store_file(f.path) as src, create_new(dst, mode=0o600) as out:
                src.seek(0)
                while True:
                    if should_stop is not None and should_stop():
                        raise CopyStopped("the corpus segment copy was stopped")
                    b = src.read(_COPY_CHUNK)
                    if not b:
                        break
                    out.write(b)
                    total += len(b)
                if _named_now(f.path) != was:
                    raise OSError("the part was replaced while it was copied")
        except OSError as exc:
            log_failure(_LOG, "backup: a corpus segment could not be copied", exc, level=logging.WARNING)
            with suppress(OSError):
                dst.unlink()
            inv.not_backed_up.append({"seg_no": f.seg_no, "reason": "unreadable", "articles": f.entry.get("articles")})
            continue
        kept.append(SegmentFile(f.seg_no, dst, f.entry))
    inv.files = kept
    return total
