"""R873 (row 535, docket row 409 stage 7): the corpus segment members of a volume backup, restored row by row.

A segment row names rows of the backup's SHARED file by id (``segment_schema.SHARED_REFERENCES``), and the additive merge
gives the backup's sources and keywords new local ids. So a segment file is never adopted as a file here (that is stage
7b): each one that passes its checks has its rows folded into the staged copy of the backup's shared file, where they
sit beside the articles that file already holds, and the one merge every restore runs carries them with every id
remapped and local always winning. Nothing is created under ``corpus/``.

A segment is not a critical member (R873, the R778 rule): one that could not be staged, opened, checked or folded is
named with the article count its backup recorded, its rows are left out, and the restore goes on and says it is
incomplete. The shared file stays the critical member.

**Order.** This runs while the backup is staged, after the members are reassembled and checksum-verified and before a
plaintext corpus is sealed (R829 A2), so no segment file is left in the staging once it is done: a folded or refused one
is removed at once. The staged shared file is checked and disarmed first (its schema, then every trigger and view
dropped, row 432), so the rows written into it run no SQL a backup carried.

**Each segment member is foreign input** (R826 b): it is opened only through
:func:`segment_open.open_staged_segment` (a regular file, its header's encryption equal to the manifest's, the keyed
read-only open, rollback-journal mode, the hardening, the exact segment schema and the identity the signed manifest
names), and every row it holds must lie in that identity's id range. Keys go to SQLite only, through the app's factory;
none is written, logged or reported.
"""

from __future__ import annotations

import logging
import re
from contextlib import suppress
from pathlib import Path
from typing import Any

from src.backup.segment_members import is_segment_member
from src.monitoring.secret_scrub import log_failure
from src.utils.interrupts import kept, kept_items

_LOG = logging.getLogger(__name__)

#: R887 (3) and (4): the two report lines (user-facing, x12 in the locale files; the UI reads them by these English keys).
LEFT_FOR_DELETE = (
    "Articles left out, as the delete asked: {k} (from sources that were being deleted when the backup was made: {n})."
)
PENDING_NOT_CHECKED = (
    "The backup's pending source deletions could not be checked: articles of a source that was being deleted may have been"
    " restored."
)

#: Rows copied per statement batch: bounds the memory of the fold, never its result.
_BATCH = 2000

#: R887: the most pending source deletions a backup's list is read with. A real list holds a few; a longer one is not
#: followed (it would build statements of any size from foreign input) and reads as "could not be checked" (R887 (4)).
PENDING_MAX = 10_000

#: How deep the leave-out follows declared foreign keys from an article or a source (the schema has two levels:
#: ``article_source_relationships.link_id`` names an ``article_links`` row). A cycle stops here, never loops.
_FK_DEPTH = 4

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_REASON = re.compile(r"^[a-z_]{1,40}$")


def _whole(v: object, lo: int = 0) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= lo else None


def _reason(v: object) -> str:
    """A reason code a backup recorded, kept only when it has the shape of one (the manifest is foreign input)."""
    return v if isinstance(v, str) and _REASON.match(v) else "unknown"


def _listed(block: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[int]]:
    """The backup's own list, read defensively: (segment files it carries, files it said it left out, reserved or
    abandoned numbers). An entry that is not well formed is never followed; it is named as not readable."""
    from src.backup.segment_members import member_name

    files: list[dict[str, Any]] = []
    for e in block.get("files") or []:
        if not isinstance(e, dict):
            continue
        n, lo, hi = _whole(e.get("seg_no"), 1), _whole(e.get("id_lo"), 1), _whole(e.get("id_hi"), 0)
        try:
            expected = member_name(n) if n is not None else None
        except Exception:  # noqa: BLE001 - a number out of range is no member of ours
            expected = None
        files.append({
            "seg_no": n,
            "member": e.get("member") if expected is not None and e.get("member") == expected else None,
            "identity": (n, lo, hi) if None not in (n, lo, hi) else None,
            "encrypted": e.get("encrypted") if isinstance(e.get("encrypted"), bool) else None,
            "articles": _whole(e.get("articles")),
        })
    left_out = [
        {"seg_no": _whole(e.get("seg_no"), 1), "reason": _reason(e.get("reason")), "articles": _whole(e.get("articles"))}
        for e in block.get("not_backed_up") or []
        if isinstance(e, dict)
    ]
    not_corpus = [n for n in (_whole(v, 1) for v in block.get("not_corpus") or []) if n is not None]
    return files, left_out, not_corpus


def _check_and_open(path: Path, identity: tuple[int, int, int], encrypted: bool, keys: list[str]):
    """The checked read-only connection on a staged segment, trying each passphrase that may open it (a segment has its
    own salt under the corpus's passphrase). Raises ``SegmentUnavailable`` with the last fixed reason."""
    from src.database.segment_open import SegmentUnavailable, open_staged_segment

    if not encrypted:
        return open_staged_segment(path, identity, key=None, encrypted=False)
    last: SegmentUnavailable | None = None
    for k in dict.fromkeys(k for k in keys if k):
        try:
            return open_staged_segment(path, identity, key=k, encrypted=True)
        except SegmentUnavailable as exc:
            last = exc
            if exc.reason != "unreadable":  # only a key that did not open it is worth another try
                raise
    raise last if last is not None else SegmentUnavailable(identity[0], "locked")


def _columns(con: Any, schema: str, table: str) -> list[str]:
    return [str(r[1]) for r in con.execute(f'PRAGMA {schema}.table_info("{table}")').fetchall()]


def _outside_range(seg: Any, lo: int, hi: int) -> bool:
    """Whether the segment holds an article outside its identity's range, or a row of another table naming an article
    it does not hold: rows a segment this app made never has."""
    from src.database.segment_schema import SEGMENT_TABLES

    if seg.execute("SELECT EXISTS (SELECT 1 FROM articles WHERE id < ? OR id > ?)", (lo, hi)).fetchone()[0]:
        return True
    for t in SEGMENT_TABLES[1:]:
        if "article_id" not in _columns(seg, "main", t):
            continue
        q = f'SELECT EXISTS (SELECT 1 FROM "{t}" WHERE article_id NOT IN (SELECT id FROM articles))'  # noqa: S608  # nosec B608 # t is from the app's own fixed table list
        if seg.execute(q).fetchone()[0]:
            return True
    return False


def _fold_one(seg: Any, dst: Any, leaving: list[int]) -> tuple[int, dict[int, int]]:
    """Copy the rows of the checked segment into the staged shared file, in one transaction of the caller's. The
    articles keep their ids (global ranges: a clash is refused by the shared file's own key); a child row's own ``id`` is
    left for the shared file to assign. The rows of a source in ``leaving`` (a delete was pending when the backup was
    made) are left out with their children, as the delete asked (R887). Returns (articles copied, {source: articles left
    out})."""
    from src.database.segment_schema import SEGMENT_TABLES

    ids = ",".join(str(int(i)) for i in sorted(set(leaving)))
    gone = f"SELECT id FROM articles WHERE source_id IN ({ids})" if ids else ""  # nosec B608 # whole numbers only
    left = (
        {int(a): int(b) for a, b in seg.execute(
            f"SELECT source_id, count(*) FROM articles WHERE source_id IN ({ids}) GROUP BY source_id")}  # noqa: S608  # nosec B608
        if ids else {}
    )
    articles = 0
    for t in SEGMENT_TABLES:
        cols = _columns(seg, "main", t)
        have = set(_columns(dst, "main", t))
        if not cols or not all(_IDENT.match(c) for c in cols) or not set(cols) <= have:
            raise _Refused("schema")
        where = ""
        if ids and t == "articles":
            where = f" WHERE source_id NOT IN ({ids})"
        elif ids and "article_id" in cols:
            where = f" WHERE article_id NOT IN ({gone})"
        if t != "articles":
            cols = [c for c in cols if c != "id"]
        names = ", ".join(f'"{c}"' for c in cols)
        marks = ", ".join("?" * len(cols))
        cur = seg.execute(f'SELECT {names} FROM "{t}"{where}')  # noqa: S608  # nosec B608 # app table, checked column names, whole numbers
        ins = f'INSERT INTO main."{t}" ({names}) VALUES ({marks})'  # noqa: S608  # nosec B608 # the same
        while True:
            rows = cur.fetchmany(_BATCH)
            if not rows:
                break
            dst.executemany(ins, rows)
            if t == "articles":
                articles += len(rows)
    return articles, left


def _leave_out_shared(dst: Any, leaving: list[int]) -> tuple[dict[int, int], set[int]]:
    """R887 (1): leave out of the staged shared file exactly what the app's own source delete removes, for every source
    whose delete was pending when the backup was made. That delete (``SourceManager._delete_in_shared``) deletes the
    source row; its foreign keys then cascade (``ON DELETE CASCADE``), set a column to NULL (``places.article_id``,
    ``ON DELETE SET NULL``), and the ORM removes the articles, their link and date rows and the source's metadata and
    group rows; a row keyed only by domain text (fetch history, feed proposals by host) is kept. So here: every row a
    declared foreign key ties to one of its articles or to the source goes, except that a ``SET NULL`` key is set to NULL
    and its row kept; then the articles and the source row. This is the disposable incoming copy; nothing local is read
    or changed, and the merge's id maps then carry none of it. Returns ({source: articles left out}, sources whose row
    was left out), measured before the rows go."""
    ids = ",".join(str(int(i)) for i in sorted(set(leaving)))
    per = {int(a): int(b) for a, b in dst.execute(
        f"SELECT source_id, count(*) FROM main.articles WHERE source_id IN ({ids}) GROUP BY source_id")}  # noqa: S608  # nosec B608 # whole numbers only
    rows = {int(r[0]) for r in dst.execute(f"SELECT id FROM main.sources WHERE id IN ({ids})")}  # noqa: S608  # nosec B608
    children = _children(dst)
    _drop(dst, children, "articles", f"source_id IN ({ids})", 0)
    _drop(dst, children, "sources", f"id IN ({ids})", 0)
    return per, rows


def _children(dst: Any) -> dict[str, list[tuple[str, str, str, str]]]:
    """Every declared foreign key of the staged shared file, by the table it points at: ``{parent: [(child table, child
    column, parent column, on delete)]}``. Names that are not plain identifiers are never used."""
    out: dict[str, list[tuple[str, str, str, str]]] = {}
    for (t,) in dst.execute("SELECT name FROM main.sqlite_master WHERE type = 'table'").fetchall():
        t = str(t)
        if not _IDENT.match(t):
            continue
        for fk in dst.execute(f'PRAGMA main.foreign_key_list("{t}")').fetchall():
            parent, col, to = str(fk[2]), str(fk[3]), str(fk[4] or "id")
            if _IDENT.match(parent) and _IDENT.match(col) and _IDENT.match(to):
                out.setdefault(parent, []).append((t, col, to, str(fk[6] or "").upper()))
    return out


def _drop(dst: Any, children: dict[str, list[tuple[str, str, str, str]]], table: str, where: str, depth: int) -> None:
    """Delete the rows of ``table`` matching ``where`` and, first, every row a declared key ties to them, at any depth up
    to ``_FK_DEPTH``; a ``SET NULL`` key is set to NULL and its row kept. ``where`` is built here from checked names and
    whole numbers only."""
    if depth < _FK_DEPTH:
        for child, col, to, on_delete in children.get(table, []):
            if child == table:
                continue  # a row naming another of its own table is not followed (the schema has none to these tables)
            sub = f'SELECT "{to}" FROM main."{table}" WHERE {where}'  # nosec B608 # checked names
            if on_delete == "SET NULL":
                dst.execute(f'UPDATE main."{child}" SET "{col}" = NULL WHERE "{col}" IN ({sub})')  # noqa: S608  # nosec B608 # checked names
            else:
                _drop(dst, children, child, f'"{col}" IN ({sub})', depth + 1)
    dst.execute(f'DELETE FROM main."{table}" WHERE {where}')  # noqa: S608  # nosec B608 # checked names


class _Refused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _remove(path: Path) -> None:
    for p in (path, *(path.with_name(path.name + s) for s in ("-journal", "-wal", "-shm"))):
        with suppress(OSError):
            p.unlink()


def _source_ids(entries: list[Any]) -> list[int]:
    """The well-formed source ids of a pending-deletion list, sorted, each once (guard-clause form: see fold_segments)."""
    out: set[int] = set()
    for e in entries:
        if not isinstance(e, dict):
            continue
        sid = _whole(e.get("source_id"), 1)
        if sid is None:
            continue
        out.add(sid)
    return sorted(out)


def _given_keys(keys: list[str | None]) -> list[str]:
    """The passphrases actually given (guard-clause form: see fold_segments)."""
    out: list[str] = []
    for k in keys:
        if not k:
            continue
        out.append(k)
    return out


def fold_segments(staged: Any, keys: list[str | None]) -> dict[str, Any] | None:
    """Fold each checked segment member of ``staged`` into its staged shared file and set ``staged.segment_report``.
    None (and nothing done) for a backup whose manifest lists no segments. Never raises for one segment: a segment that
    cannot be restored is named in the report. Raises only when the staged shared file itself cannot be prepared, which
    the restore refuses as it refuses that file anyway."""
    from src.backup.artifact import member_path
    from src.backup.staged_key import open_staged
    from src.database.segment_open import SegmentUnavailable

    manifest = staged.manifest or {}
    block = manifest.get("segments")
    has_members = any(isinstance(mm, dict) and mm.get("role") == "corpus-segment" for mm in manifest.get("members") or [])
    if not isinstance(block, dict):
        if not has_members:
            return None
        block = {}  # segment members with no list: each is named and removed, and the restore says it is incomplete
    files, left_out, not_corpus = _listed(block)
    pend = block.get("pending_deletes")
    # R887: a source whose delete was pending when the backup was made has every row left out (segment files and shared
    # file, and the source row), as the person asked; the restore writes no intent (derived_meta is never merged). A list
    # that cannot be read is said, never guessed at: what it names well is still applied.
    entries = pend if isinstance(pend, list) and len(pend) <= PENDING_MAX else []
    # The loops of this function end on a statement, never a bare ``if`` (filters go through ``kept`` or a helper's guard
    # clauses): a restore can run on the main thread (the release run's fresh-install restore), where a bare ``if`` ending
    # a loop leaves its back-edge outside the try below and an interrupt there would skip closing the staged file.
    leaving = _source_ids(entries)
    checked = isinstance(pend, list) and len(pend) <= PENDING_MAX and all(
        isinstance(e, dict) and _whole(e.get("source_id"), 1) is not None for e in entries
    )
    # The members the SIGNED manifest calls segments: only these are read as one, and every one of them goes from the
    # staging here, listed or not (a member the list does not name is named "not_a_segment_file" and never read).
    signed = {str(mm["name"]) for mm in kept(manifest.get("members") or [], is_segment_member)}
    left_by_source: dict[int, int] = {}
    left_rows: set[int] = set()
    report: dict[str, Any] = {
        "restored": [],
        "unread": [],
        "not_in_backup": left_out,
        "not_corpus": not_corpus,
        "pending_deletes_checked": checked,
        "registry_read": block.get("registry_read") is True,
    }
    problems = getattr(staged, "segment_problems", {}) or {}
    staging = Path(staged.staging_dir)
    dst = None
    if (files or leaving) and not staged.hash_failures:
        from src.backup.merge import _check_staged_schema_file

        _check_staged_schema_file(staged.corpus_path)  # checked and disarmed before a row is written into it
        dst = open_staged(staged.corpus_path, read_only=False, check_same_thread=False)
        dst.isolation_level = None
        if leaving:
            # Only a source the backup holds can have rows left out; the rest of the list is never put in a statement.
            present = {int(r[0]) for r in dst.execute("SELECT id FROM main.sources")}
            leaving = kept(leaving, lambda sid: sid in present)
    seen: set[str] = set()
    try:
        for f in files:
            n = f["seg_no"]
            path = member_path(staging, f["member"]) if f["member"] else None

            def unread(reason: str, _f: dict[str, Any] = f, _n: int | None = n) -> None:
                report["unread"].append({"seg_no": _n, "reason": reason, "articles": _f["articles"]})

            if f["member"] is not None and f["member"] in seen:  # listed twice: read once
                unread("not_a_segment_file")
                continue
            if f["member"] in signed:
                seen.add(f["member"])
            if path is None or f["identity"] is None or f["encrypted"] is None or f["member"] not in signed:
                unread("not_a_segment_file")
                if path is not None and f["member"] in signed:
                    _remove(path)
                continue
            if f["member"] in problems or not path.exists():
                unread(problems.get(f["member"], "damaged"))
                _remove(path)
                continue
            if dst is None:  # the artifact failed its own hashes: the restore is refused, nothing is read
                unread("not_read")
                _remove(path)
                continue
            seg = None
            try:
                seg = _check_and_open(path, f["identity"], f["encrypted"], _given_keys(keys))
                lo, hi = f["identity"][1], f["identity"][2]
                if _outside_range(seg, lo, hi):
                    raise _Refused("identity")
                dst.execute("BEGIN IMMEDIATE")
                try:
                    copied, left = _fold_one(seg, dst, leaving)
                    dst.execute("COMMIT")
                except BaseException:
                    with suppress(Exception):
                        dst.execute("ROLLBACK")
                    raise
                report["restored"].append({"seg_no": n, "articles": copied})
                for sid, k in left.items():
                    left_by_source[sid] = left_by_source.get(sid, 0) + k
            except SegmentUnavailable as exc:
                unread(_reason(exc.reason))
            except _Refused as exc:
                unread(exc.reason)
            except Exception as exc:  # noqa: BLE001 - one segment's failure is named, never the restore's end
                # A clash with the shared file's own rows (the same id or a unique key twice) or a read that failed part
                # way: the transaction is rolled back, so none of its rows stay. The driver's words stay in the debug log.
                log_failure(_LOG, "restore: a corpus segment could not be folded in", exc, level=logging.DEBUG)
                unread("conflict" if _is_integrity(exc) else "unreadable")
            finally:
                if seg is not None:
                    with suppress(Exception):
                        seg.close()
                _remove(path)  # folded or refused, the staged file goes now
        for name in sorted(signed - seen):
            # A member the signed manifest calls a segment that its list does not carry as one: never read, and gone.
            report["unread"].append({"seg_no": None, "reason": "not_a_segment_file", "articles": None})
            stray = member_path(staging, name)
            if stray is None:
                continue
            _remove(stray)
        for stray in sorted(staging.glob("corpus-seg-*")):
            # A file of a segment's name that no signed member is (an unsigned index can stage one): never read, gone.
            if stray.name in signed or not stray.is_file():
                continue
            _remove(stray)
        if leaving and dst is not None:
            dst.execute("BEGIN IMMEDIATE")
            try:
                per, left_rows = _leave_out_shared(dst, leaving)
                dst.execute("COMMIT")
            except Exception as exc:  # noqa: BLE001 - said as not checked (R887 (4)), never the restore's end
                with suppress(Exception):
                    dst.execute("ROLLBACK")
                log_failure(_LOG, "restore: the rows of a source being deleted could not be left out", exc,
                            level=logging.WARNING)
                per, left_rows = {}, set()
                report["pending_deletes_checked"] = False
            except BaseException:
                with suppress(Exception):
                    dst.execute("ROLLBACK")
                raise
            for sid, k in per.items():
                left_by_source[sid] = left_by_source.get(sid, 0) + k
    finally:
        if dst is not None:
            with suppress(Exception):
                dst.close()
    # Counted from what was actually left out (R887 (3)), never from the manifest; never counted as restored or failed.
    report["left_for_pending_delete"] = {
        "sources": len(set(kept_items(left_by_source, lambda s, k: k)) | left_rows),
        "articles": sum(left_by_source.values()),
    }
    report["complete"] = bool(report["registry_read"] and not report["unread"] and not report["not_in_backup"])
    staged.segment_report = report
    return report


def _is_integrity(exc: BaseException) -> bool:
    return type(exc).__name__ == "IntegrityError"


def notes(report: dict[str, Any] | None) -> list[str]:
    """Plain sentences for the restore's report: numbers and counts only, never a path or a key."""
    if not report:
        return []
    out: list[str] = []
    if report.get("restored"):
        out.append(f"{len(report['restored'])} corpus segment file(s) of the backup were restored")
    for e in report.get("unread") or []:
        k = e.get("articles")
        what = f"{k} article(s) were not restored" if isinstance(k, int) else "its articles were not restored"
        out.append(f"corpus segment {e.get('seg_no')} of the backup could not be read ({e.get('reason')}): {what}")
    for e in report.get("not_in_backup") or []:
        k = e.get("articles")
        what = f"{k} article(s)" if isinstance(k, int) else "its articles"
        out.append(f"corpus segment {e.get('seg_no')} was not in the backup ({e.get('reason')}): {what} not restored")
    if not report.get("registry_read"):
        out.append("the backup could not read its corpus segment list: it may not hold every corpus file")
    lp = report.get("left_for_pending_delete") or {}
    if lp.get("sources"):
        out.append(LEFT_FOR_DELETE.format(k=lp.get("articles", 0), n=lp["sources"]))
    if not report.get("pending_deletes_checked"):
        out.append(PENDING_NOT_CHECKED)
    if not report.get("complete"):
        out.append("restore incomplete: part of the backup's corpus was not restored")
    return out
