"""R873 (row 535, docket row 409 stage 7): the corpus segment files in a volume backup.

A segmented corpus is the shared file plus ``corpus/seg-<n>.db`` files (R826). A backup of it is complete or says it is not
(R873 (3)): every registered segment file in state ``open`` or ``closed`` rides as its own member, its bytes exactly as on
disk (SQLCipher ciphertext for an encrypted corpus, never decrypted here, like the shared file), and one that cannot be
read is listed "not backed up" with its reason and, where it could be counted, its article count. A ``reserved`` or
``abandoned`` registry row is not corpus and is named by number only.

The inventory is taken INSIDE :func:`segment_open.frozen_files` (no segment write of this process runs or starts while it is
held, readers carry on), which the backup holds inside its corpus window, so the files streamed are the files counted.
The open source-delete intents are recorded as pending, counts only (R856 (3), R862 (3)); the at-rest record (nonce, run
token, R820/R828 evidence) is never carried (R828).

Nothing here writes, opens a file for writing, or builds a segment path by hand: a path is
``segment_open.corpus_folder() / segments.segment_file_name(n)``, and a registry ``file_name`` that disagrees with it is
refused, never followed."""

from __future__ import annotations

import logging
import os
import stat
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
            out.append("segment numbers reserved or abandoned, holding no corpus: " + ", ".join(map(str, self.not_corpus)))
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


def _registry_rows() -> list[dict[str, Any]] | None:
    """The registry's file rows (every state), read from the shared file; None when it could not be read."""
    from src.database import segments
    from src.database.session import SessionLocal

    try:
        with SessionLocal() as s:
            con = s.connection().connection.driver_connection
            return segments.file_manifest(con)
    except Exception as exc:  # noqa: BLE001 - an unread registry is said in the backup, never taken as "no segments"
        log_failure(_LOG, "backup: the corpus segment registry could not be read", exc, level=logging.WARNING)
        return None


def _open_intents() -> list[dict[str, Any]] | None:
    from src.database import segment_delete
    from src.database.session import SessionLocal

    try:
        with SessionLocal() as s:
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


def _newsletter_sources() -> list[int] | None:
    """The shared file's newsletter bucket source ids (the same domains the shared file's filter drops); None when unread."""
    from src.backup.artifact import _NEWSLETTER_DOMAINS
    from src.database.session import SessionLocal

    try:
        with SessionLocal() as s:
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


def take_inventory(*, include_newsletters: bool = True) -> Inventory | None:
    """The live corpus's segments, taken inside :func:`segment_open.frozen_files`. None when no segment file is registered
    and the registry was read (every corpus before the segment switch): the backup is then exactly as before.

    A backup that excludes newsletters cannot filter a segment file it streams as it is on disk, so a segment holding any
    newsletter article is listed "not backed up" (``holds_newsletters``) with its count, never carried with them."""
    from src.database import segment_open, segments

    rows = _registry_rows()
    if rows is None:
        return Inventory(registry_unread=True, pending_deletes=_open_intents())
    if not rows:
        return None
    inv = Inventory(pending_deletes=_open_intents())
    nl_sources: list[int] | None = None
    nl_unread = False
    if not include_newsletters:
        nl_sources = _newsletter_sources()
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
        }))
    return inv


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
