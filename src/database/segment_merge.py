"""Two small library parts joined into one (docket row 1105 B, ruled R1069).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. Every import made the fast way leaves one part, and a search asks every part. Joining neighbours keeps their number
small. This module is the join itself; ``src/jobs/part_merge.py`` decides when one runs. Nothing here runs for a library in
one file, nor while the one switch for writing parts (``segment_open.writes_enabled``) is off.

HOW, for two neighbouring closed parts ``a`` and ``b`` (``a`` below ``b``, :func:`merge_pair`):

1. BUILD. A new file ``seg-<a>.db.rw-<16 hex>`` (the name every erase, uninstall and leftover sweep already knows) is filled
   from both parts through the reader's own checked, read-only connections, in small pages; no lock is held between pages,
   so searches, deletes and backups go on. Article ids are kept (the two ranges are disjoint); the child tables' own row
   ids of ``b`` move past ``a``'s highest. The search index is made once at the end, as an import's seal makes it.
2. VERIFY. Every row of every table is read back from the new file and its SHA-256 compared with the one taken while the rows
   were read from ``a`` and ``b``; the search index holds each article once; ``quick_check`` passes; schema and identity are
   the reader's own checks.
3. SWAP (:func:`_swap`), under the app's write gate and :func:`segment_open.exclusive_files`, so no writer, reader, backup or
   encrypt sees a step of it. Refused unless ``a`` and ``b`` are byte for byte the files that were read: each commit to a
   SQLite file rewrites its first page (the change counter; under the corpus key also a new IV), so the first page, the size
   and the (device, inode) are compared. A delete that reached either part since is therefore never undone: the join is
   dropped and tried again later. A source delete still pending blocks it too.

   ======  ==========================================================  =====================================
   step    what is durable after it                                    a crash here is
   ======  ==========================================================  =====================================
   1       the intent record, in the shared file (:data:`INTENT_KEY`)  rolled back (nothing had moved)
   2       ``a`` renamed to ``seg-<a>.db.old-<hex>``                   rolled back (``a`` gets its name again)
   3       the new file renamed to ``seg-<a>.db``                      rolled back (both names, as above)
   4       ONE shared transaction: ``a``'s range covers both, ``b``    finished (steps 5 and 6)
           is ``merged`` with an empty range
   5       ``b`` renamed to ``seg-<a>.db.old-<hex>``                   finished
   6       both old copies recorded as retired, the intent removed     the ordinary state
   ======  ==========================================================  =====================================

   :func:`settle` does the rolling back and the finishing. It runs inside the same hold when a step fails, and at start
   before the registry is read. Undoing recognises the files by their content's SHA-256, and ``a``'s copy also when it opens
   whole as part ``a`` (a delete may have reached it just before it was set aside); finishing opens the joined part and
   ``b`` with every reader check instead (a delete may have changed them since), and ``a``'s copy by its SHA-256.
4. RETIRE. Both old copies now carry the name of a copy that part ``a``'s file replaced, which is what they are, so the one
   rule for retired copies (R1042: the swap's own record, and the replacement open and checked) overwrites and removes them:
   at once, and otherwise at the next start. Until then the Storage panel lists them, and an erase takes them like any other.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.database.segments import Segment, SegmentError
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

#: The ``derived_meta`` key of the one join in progress (never two at once).
INTENT_KEY = "segment_merge.intent"

#: A part under this many articles is joined with a small neighbour (a starting value; the row's cost figures use it).
SMALL_PART = 100_000

#: Rows read and written per page of a table.
_PAGE = 5_000

#: Free space a join asks for beyond the two parts' own size: the new file's transaction log and the working margin of the
#: rest of the app.
_SPARE_BYTES = 1024 * 1024 * 1024

#: Bytes of a part's first page (``segment_open.SEGMENT_PAGE_SIZE``), read for :class:`Seen`.
_FIRST_PAGE = 16384

#: The bytes of text a page may hold before the next ones are made shorter (a part with few but very long articles).
_PAGE_BYTES = 32 * 1024 * 1024

#: With more parts than this, two neighbours are joined whatever their sizes; below it only parts of comparable size are, so a
#: growing part is not copied again for every small import.
MANY_PARTS = 8
_COMPARABLE = 4

#: How long :func:`settle` waits at start for the app's write gate, and how long a swap does.
SETTLE_GATE_WAIT_S = 30.0
SWAP_GATE_WAIT_S = 10.0

#: Held for the renames of a swap and its recovery. An erase takes it for a moment (:func:`halt`), so it never lists the
#: folder between two of them.
_RENAMES = threading.Lock()
_HALTED = threading.Event()


class MergeRefused(SegmentError):
    """This pair is not joined now; nothing was changed. ``code`` is one fixed word."""

    def __init__(self, code: str) -> None:
        super().__init__(f"the two library parts were not joined ({code}); nothing was changed")
        self.code = code


class MergeStopped(SegmentError):
    """The caller asked the join to stop; nothing was changed."""


class MergeUnfinished(SegmentError):
    """The swap could neither be finished nor undone here: its record stays, no other join runs, the next start looks again."""

    def __init__(self) -> None:
        super().__init__("the join of two library parts could not be finished; it is looked at again at the next start")


@dataclass(frozen=True)
class Seen:
    """A part's file as it was read: any commit to it since changes one of these."""

    ident: tuple[int, int]
    size: int
    head: str  # SHA-256 of the first page


@dataclass(frozen=True)
class Merged:
    """What one join did, counts only."""

    seg_no: int
    absorbed: int
    articles: int


# --- choosing a pair ---------------------------------------------------------------------------------------------------


def pick_pair(registry: list[Segment], counts: dict[int, int], *, small: int | None = None, skip: frozenset = frozenset()) -> tuple[Segment, Segment] | None:
    """The neighbouring closed parts to join next: both under ``small`` articles, together at most a part's normal size,
    the pair with the fewest articles first, and of comparable size (within :data:`_COMPARABLE` times) unless there are more than
    :data:`MANY_PARTS` parts, so rows are copied few times. None when there is none. A part
    whose count is not known is never picked, and neither is one beside a part still open or being loaded: "neighbouring"
    is in the registry's order of ranges, with nothing but abandoned and already joined rows between."""
    from src.database.segments import DEFAULT_SEGMENT_SIZE

    limit = SMALL_PART if small is None else small
    rows = sorted(
        (s for s in registry if not s.implicit and s.seg_no >= 1 and s.state not in ("abandoned", "merged")),
        key=lambda s: s.id_lo,
    )
    crowded = len(rows) > MANY_PARTS
    best: tuple[int, Segment, Segment] | None = None
    for a, b in zip(rows, rows[1:], strict=False):
        if a.state != "closed" or b.state != "closed" or a.id_hi is None or b.id_hi is None:
            continue
        if (a.seg_no, b.seg_no) in skip:
            continue
        na, nb = counts.get(a.seg_no), counts.get(b.seg_no)
        if na is None or nb is None or na >= limit or nb >= limit or na + nb > DEFAULT_SEGMENT_SIZE:
            continue
        if not crowded and _COMPARABLE * min(na, nb) < max(na, nb):
            continue
        if best is None or na + nb < best[0]:
            best = (na + nb, a, b)
    return None if best is None else (best[1], best[2])


def files_bytes(a: Segment, b: Segment) -> int:
    """The size of both parts' files together."""
    from src.database.segment_open import corpus_folder

    return sum(os.lstat(corpus_folder() / str(s.file_name)).st_size for s in (a, b))


def space_needed(a: Segment, b: Segment) -> int:
    """Free bytes a join of ``a`` and ``b`` asks for: the new file is about as large as both, and both stay until it is in
    place; half as much again for its transaction log."""
    both = files_bytes(a, b)
    return both + both // 2 + _SPARE_BYTES


# --- reading the two parts ---------------------------------------------------------------------------------------------


def look_at(path: Path) -> Seen | None:
    """The file at ``path`` now, or None when it is not a regular single-named file that can be read."""
    from src.database.connect import read_at, store_reader
    from src.database.segment_open import _identity_of_name

    before = _identity_of_name(path)
    if before is None:
        return None
    try:
        with store_reader(path) as fd:
            st = os.fstat(fd)
            head = read_at(fd, _FIRST_PAGE, 0)
    except OSError:
        return None
    if (st.st_dev, st.st_ino) != before or _identity_of_name(path) != before:
        return None
    return Seen(before, int(st.st_size), hashlib.sha256(head).hexdigest())


def _refuse_if_halted() -> None:
    if _HALTED.is_set():
        raise MergeStopped("the library is being erased; the parts were not joined")


def _whole_digest(path: Path, step: Callable[[int], None] = lambda _n: None) -> str | None:
    """The SHA-256 of the whole file at ``path``; None when it is not a regular single-named file or cannot be read. Ends at
    once when an erase began (:func:`halt`)."""
    from src.database.connect import read_at, store_reader
    from src.database.segment_open import _identity_of_name

    before = _identity_of_name(path)
    if before is None:
        return None
    h = hashlib.sha256()
    try:
        with store_reader(path) as fd:
            if (os.fstat(fd).st_dev, os.fstat(fd).st_ino) != before:
                return None
            at = 0
            while True:  # the guard-clause form (R161)
                _refuse_if_halted()
                step(0)
                chunk = read_at(fd, 1 << 20, at)
                if not chunk:
                    break
                h.update(chunk)
                at += len(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _columns(con: Any, table: str) -> tuple[str, ...]:
    return tuple(str(r[1]) for r in con.execute(f"PRAGMA table_info({table})").fetchall())


def _row_key(table: str, columns: tuple[str, ...]) -> str:
    """The integer primary key a table is paged by: ``article_id`` for the per-article stamps, ``id`` for the rest."""
    return "id" if "id" in columns else "article_id"


def _pages(con: Any, table: str, columns: tuple[str, ...], lo: int | None = None, hi: int | None = None) -> Iterator[list[tuple]]:
    """Every row of ``table`` in key order, a page at a time (each a statement read to its end, so no lock is kept between
    pages), optionally with ``lo < key <= hi``."""
    key = _row_key(table, columns)
    k = columns.index(key)
    names = ", ".join(columns)
    last, page = lo, min(500, _PAGE)
    while True:
        where, args = [], []
        if last is not None:
            where.append(f"{key} > ?")
            args.append(last)
        if hi is not None:
            where.append(f"{key} <= ?")
            args.append(hi)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        rows = con.execute(f"SELECT {names} FROM {table}{clause} ORDER BY {key} LIMIT ?", (*args, page)).fetchall()  # noqa: S608  # nosec B608 # table and column names come from the checked schema
        if not rows:
            return
        yield rows
        last = rows[-1][k]
        size = sum(len(v) for r in rows for v in r if isinstance(v, (str, bytes)))
        page = max(1, page // 4) if size > _PAGE_BYTES else min(_PAGE, page * 2) if size < _PAGE_BYTES // 4 else page


def _hash_rows(h: Any, rows: list[tuple]) -> None:
    # repr of a tuple of int/float/str/bytes/None names each value AND its type, with every string quoted and escaped, so
    # two different rows never give the same text.
    for r in rows:
        h.update(repr(tuple(r)).encode("utf-8", "surrogatepass"))


def _identity(con: Any) -> dict[str, Any]:
    row = con.execute(
        "SELECT seg_no, id_lo, id_hi, generation, next_id, corpus_id, delete_generation, screened_with FROM segment_meta"
    ).fetchall()
    if len(row) != 1:
        raise MergeRefused("identity")
    names = ("seg_no", "id_lo", "id_hi", "generation", "next_id", "corpus_id", "delete_generation", "screened_with")
    return dict(zip(names, row[0], strict=True))


def _merged_identity(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """The joined part's identity (R1069): ``a``'s number, both ranges, one generation above both, and the screening rules
    BOTH were judged with. Parts screened with different rules, or with none recorded, are not joined: the file records one
    rule version for all its articles, and neither would be true of the other half."""
    from src.database.segments import is_corpus_id

    if not is_corpus_id(a["corpus_id"]) or a["corpus_id"] != b["corpus_id"]:
        raise MergeRefused("corpus_identity")
    if a["screened_with"] is None or a["screened_with"] != b["screened_with"]:
        raise MergeRefused("screening")
    for d in (a, b):
        if type(d["delete_generation"]) is not int or type(d["generation"]) is not int or type(d["next_id"]) is not int:
            raise MergeRefused("identity")
    return {
        "seg_no": a["seg_no"], "id_lo": a["id_lo"], "id_hi": b["id_hi"],
        "generation": max(a["generation"], b["generation"]) + 1, "next_id": b["next_id"], "corpus_id": a["corpus_id"],
        "delete_generation": max(a["delete_generation"], b["delete_generation"]), "screened_with": a["screened_with"],
    }


# --- the new file ------------------------------------------------------------------------------------------------------


@dataclass
class _Built:
    a: Segment
    b: Segment
    seen_a: Seen
    seen_b: Seen
    seen_new: Seen
    name: str
    ident: tuple[int, int]
    identity: dict[str, Any]
    articles: int
    sha: dict[str, str]  # whole-file SHA-256 of a, b and the new file
    encrypted: bool


def _copy_table(src: Any, dest: Any, table: str, columns: tuple[str, ...], shift: int, h: Any, step: Callable[[int], None]) -> int:
    """``table``'s rows from ``src`` into ``dest``, the row ids moved by ``shift``; the hash is of the rows as they must be
    read back."""
    key = columns.index(_row_key(table, columns))
    marks = ", ".join("?" * len(columns))
    sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})"  # noqa: S608  # nosec B608 # names from the checked schema
    n = 0
    for rows in _pages(src, table, columns):
        if shift:
            rows = [(*r[:key], r[key] + shift, *r[key + 1:]) for r in rows]
        dest.executemany(sql, rows)
        _hash_rows(h, rows)
        n += len(rows)
        step(len(rows) if table == "articles" else 0)
    return n


def _fill(src_a: Any, src_b: Any, dest: Any, identity: dict[str, Any], step: Callable[[int], None]) -> tuple[dict[str, tuple[int, str]], int]:
    """Copy both parts' rows, then make what a seal makes: the deferred indexes and triggers, the search index, the search
    lists and the identity. Returns each table's (rows, SHA-256) as read from the sources, and the article count."""
    from src.database import fts
    from src.database.segment_open import segment_ddl
    from src.database.segment_schema import SEGMENT_TABLES, bulk_split
    from src.database.segment_write import _part_lists
    from src.database.segments import _SEGMENT_META_DDL, _now

    want: dict[str, tuple[int, str]] = {}
    dest.execute("BEGIN IMMEDIATE")
    try:
        for table in SEGMENT_TABLES:
            columns = _columns(dest, table)
            if _columns(src_a, table) != columns or _columns(src_b, table) != columns:
                raise MergeRefused("schema")
            key = _row_key(table, columns)
            h = hashlib.sha256()
            n = _copy_table(src_a, dest, table, columns, 0, h, step)
            shift = 0
            if key == "id" and table != "articles":  # a row id of the file's own, which nothing outside it names
                shift = int(dest.execute(f"SELECT coalesce(max(id), 0) FROM {table}").fetchone()[0])  # noqa: S608  # nosec B608 # a module constant
            n += _copy_table(src_b, dest, table, columns, shift, h, step)
            want[table] = (n, h.hexdigest())
        want[_TITLES] = _titles(src_a, src_b)
        for ddl in bulk_split(segment_ddl())[1]:
            step(0)
            dest.execute(ddl)
        fts.rebuild_index(dest)
        dest.execute("COMMIT")
    except BaseException:
        if getattr(dest, "in_transaction", False):
            dest.execute("ROLLBACK")
        raise
    step(0)
    _part_lists(dest)
    step(0)
    dest.execute("BEGIN IMMEDIATE")
    dest.execute(_SEGMENT_META_DDL)
    dest.execute(
        "INSERT INTO segment_meta (seg_no, id_lo, id_hi, created_at, generation, next_id, corpus_id, delete_generation,"
        " screened_with) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (identity["seg_no"], identity["id_lo"], identity["id_hi"], _now(), identity["generation"], identity["next_id"],
         identity["corpus_id"], identity["delete_generation"], identity["screened_with"]),
    )
    dest.execute("COMMIT")
    return want, want["articles"][0]


#: The title index's own list of the articles it holds: an article may be in it or not, and the joined part must agree.
_TITLES = "article_fts_title_docsize"


def _titles(*cons: Any) -> tuple[int, str]:
    h, n = hashlib.sha256(), 0
    for con in cons:
        for rows in _pages(con, _TITLES, ("id",)):
            _hash_rows(h, rows)
            n += len(rows)
    return n, h.hexdigest()


def _verify(path: Path, ident: tuple[int, int], key: str | None, encrypted: bool, identity: dict[str, Any],
            want: dict[str, tuple[int, str]], step: Callable[[int], None]) -> None:
    """The new file read back through the reader's checks: identity, schema, every row of every table, the search index's
    article list and ``quick_check``. Raises :class:`MergeRefused` when anything differs."""
    from src.database.segment_open import _identity_of_name, open_staged_segment
    from src.database.segment_schema import SEGMENT_TABLES

    con = open_staged_segment(path, (identity["seg_no"], identity["id_lo"], identity["id_hi"]), key=key, encrypted=encrypted)
    try:
        con.set_progress_handler(_handler(step), 20_000)
        if _identity_of_name(path) != ident or _identity(con) != identity:
            raise MergeRefused("verify_identity")
        for table in SEGMENT_TABLES:
            _verify_table(con, table, want[table], step)
        lo, hi = identity["id_lo"], identity["id_hi"]
        outside = con.execute("SELECT count(*) FROM articles WHERE id < ? OR id > ?", (lo, hi)).fetchone()[0]
        indexed = con.execute("SELECT count(*) FROM article_fts_docsize").fetchone()[0]
        unindexed = con.execute(
            "SELECT count(*) FROM articles a WHERE NOT EXISTS (SELECT 1 FROM article_fts_docsize d WHERE d.id = a.id)"
        ).fetchone()[0]
        if outside or unindexed or indexed != want["articles"][0] or _titles(con) != want[_TITLES]:
            raise MergeRefused("verify_index")
        if [tuple(r) for r in con.execute("PRAGMA quick_check").fetchall()] != [("ok",)]:
            raise MergeRefused("verify_check")
    finally:
        con.close()


def _verify_table(con: Any, table: str, want: tuple[int, str], step: Callable[[int], None]) -> None:
    h, n = hashlib.sha256(), 0
    for rows in _pages(con, table, _columns(con, table)):
        _hash_rows(h, rows)
        n += len(rows)
        step(0)
    if (n, h.hexdigest()) != want:
        raise MergeRefused("verify_rows")


def _handler(step: Callable[[int], None]) -> Callable[[], int]:
    """The step as SQLite's progress handler: long statements (an index, the search index) stop and wait like the pages do.
    The exception cannot cross SQLite, so the statement is interrupted and the next plain ``step`` raises it."""

    def tick() -> int:
        try:
            step(0)
        except BaseException:  # noqa: BLE001 - raised again by the step after the interrupted statement
            return 1
        return 0

    return tick


class _Sticky:
    """A step whose first exception is raised again by every later call: one raised inside a long statement (and lost there,
    :func:`_handler`) still ends the join, even when its cause was gone a moment later. :meth:`forget` when the join is over:
    the exception holds the frames it came through, a page of rows among them."""

    def __init__(self, step: Callable[[int], None]) -> None:
        self._step = step
        self._raised: BaseException | None = None

    def __call__(self, n: int) -> None:
        if self._raised is not None:
            raise self._raised
        try:
            self._step(n)
        except BaseException as exc:
            self._raised = exc
            raise

    def forget(self) -> None:
        self._raised = None


def _build(a: Segment, b: Segment, key: str | None, step: Callable[[int], None]) -> _Built:
    from src.database.segment_open import (
        _connect_new,
        _discard_rewrite,
        _shared_is_encrypted,
        _take_rewrite_name,
        corpus_folder,
        open_segment,
        segment_ddl,
        working_rewrite,
    )
    from src.database.segment_schema import bulk_split

    folder = corpus_folder()
    path_a, path_b = folder / str(a.file_name), folder / str(b.file_name)
    encrypted = _shared_is_encrypted()
    if encrypted is None:
        raise MergeRefused("unreadable")
    with contextlib.ExitStack() as held:
        src_a = open_segment(a, key=key)
        held.callback(src_a.close)
        src_b = open_segment(b, key=key)
        held.callback(src_b.close)
        seen_a, seen_b = look_at(path_a), look_at(path_b)
        if seen_a is None or seen_b is None:
            raise MergeRefused("unreadable")
        identity = _merged_identity(_identity(src_a), _identity(src_b))
        path, ident = _take_rewrite_name(a)
        done = False
        try:
            held.enter_context(working_rewrite(path.name))
            dest = _connect_new(path, ident, key, encrypted, ())
            try:
                dest.execute("PRAGMA temp_store = MEMORY")  # R825: never a plaintext temporary file
                dest.execute("PRAGMA journal_mode = DELETE")
                for ddl in bulk_split(segment_ddl())[0]:
                    dest.execute(ddl)
                dest.execute("PRAGMA foreign_keys = ON")
                # As ``open_bulk_load``: the title index's triggers call the app's own functions. The schema is this call's.
                dest.execute("PRAGMA trusted_schema = ON")
                dest.set_progress_handler(_handler(step), 20_000)
                try:
                    want, articles = _fill(src_a, src_b, dest, identity, step)
                except BaseException as exc:
                    step(0)  # a statement the progress handler interrupted: the stop is the reason, not the interrupt
                    if type(exc).__name__ == "IntegrityError":  # a row whose article is missing, or one both parts hold
                        raise MergeRefused("orphan_rows" if "FOREIGN KEY" in str(exc) else "same_article") from None
                    raise
            finally:
                dest.close()
            try:
                _verify(path, ident, key, encrypted, identity, want, step)
            except BaseException:
                step(0)
                raise
            # The sources are the files that were read, from the first row to the last.
            if look_at(path_a) != seen_a or look_at(path_b) != seen_b:
                raise MergeRefused("changed")
            seen_new = look_at(path)
            if seen_new is None or seen_new.ident != ident:
                raise MergeRefused("changed")
            sha: dict[str, str] = {}
            for name, p in (("a", path_a), ("b", path_b), ("new", path)):
                got = _whole_digest(p, step)
                if got is None:
                    raise MergeRefused("unreadable")
                sha[name] = got
            done = True
        finally:
            if not done and not _discard_rewrite(folder, path.name, ident):
                _LOG.warning("an unfinished join of library parts could not be removed; it is removed at the next start")
    return _Built(a, b, seen_a, seen_b, seen_new, path.name, ident, identity, articles, sha, bool(encrypted))


# --- the intent and the registry ---------------------------------------------------------------------------------------


def read_intent(con: Any) -> dict[str, Any] | None:
    """The join in progress as the shared file records it, or None. A value that does not read as one is None."""
    try:
        row = con.execute("SELECT value FROM derived_meta WHERE key = ?", (INTENT_KEY,)).fetchone()
        rec = json.loads(row[0]) if row is not None else None
    except Exception:  # noqa: BLE001 - no table, or a value nobody here wrote
        return None
    return rec if _is_intent(rec) else None


def _is_intent(rec: Any) -> bool:
    from src.database.segment_open import RETIRED_RE, REWRITE_RE
    from src.database.segments import SEGMENT_NAME_RE

    try:
        a, b = rec["a"], rec["b"]
        for p in (a, b):
            if not all(type(p[k]) is int for k in ("no", "lo", "hi")) or SEGMENT_NAME_RE.match(f"seg-{p['no']}.db") is None:
                return False
        m = REWRITE_RE.match(rec["new"])
        old = [RETIRED_RE.match(rec[k]) for k in ("old_a", "old_b")]
        mine = f"seg-{a['no']}.db"
        return (
            rec["v"] == 1 and a["no"] != b["no"] and a["lo"] <= a["hi"] < b["lo"] <= b["hi"]
            and m is not None and m.group(1) == mine and not m.group(2)
            and all(o is not None and o.group(1) == mine for o in old) and rec["old_a"] != rec["old_b"]
            and all(isinstance(rec["sha"][k], str) and len(rec["sha"][k]) == 64 for k in ("a", "b", "new"))
        )
    except (KeyError, TypeError, IndexError):
        return False


def _write(con: Any, fn: Callable[[], None]) -> None:
    from src.database.segments import _begin, _commit, _rollback

    _begin(con)
    try:
        fn()
    except BaseException:
        _rollback(con)
        raise
    _commit(con)


def _put_intent(con: Any, rec: dict[str, Any]) -> None:
    from src.database.segments import _now

    con.execute("INSERT INTO derived_meta (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (INTENT_KEY, json.dumps(rec, sort_keys=True), _now()))


def _drop_intent(con: Any) -> None:
    _write(con, lambda: con.execute("DELETE FROM derived_meta WHERE key = ?", (INTENT_KEY,)))


def _row(con: Any, seg_no: int) -> tuple | None:
    row = con.execute("SELECT state, id_lo, id_hi FROM corpus_segments WHERE seg_no = ?", (seg_no,)).fetchone()
    return None if row is None else tuple(row)


def _registry_joined(con: Any, rec: dict[str, Any]) -> bool | None:
    """True: the registry has the joined part (step 4 committed). False: it still has both. None: neither, so nothing here
    may be concluded from it."""
    a, b = rec["a"], rec["b"]
    ra, rb = _row(con, a["no"]), _row(con, b["no"])
    if ra == ("closed", a["lo"], b["hi"]) and rb is not None and rb[0] == "merged":
        return True
    if ra == ("closed", a["lo"], a["hi"]) and rb == ("closed", b["lo"], b["hi"]):
        return False
    return None


def _same_content(path: Path, was: Seen) -> bool:
    """:func:`look_at` for a file this join renamed a moment ago: on a FAT or exFAT drive under Windows a file's identity is its
    place in the folder, which a longer name can change."""
    now = look_at(path)
    return now is not None and (now.size, now.head) == (was.size, was.head)


def _join_in_registry(con: Any, rec: dict[str, Any], generation: int, same: Callable[[], bool] = lambda: True) -> None:
    """Step 4, one shared-file transaction. ``b`` keeps its row (its number is never given out again), with an empty range.
    ``same``: whether both old files still hold what was joined. A delete by another server commits in the parts before it drops
    its record in the shared file, so inside this transaction one of the two shows it."""
    from src.database.segment_delete import deleting_source_ids
    from src.database.segments import _now

    a, b = rec["a"], rec["b"]

    def change() -> None:
        if deleting_source_ids(con):  # another server's, recorded since step 1: it reaches a and b, never the joined part
            raise MergeRefused("delete_pending")
        if not same():
            raise MergeRefused("changed")
        n = con.execute(
            "UPDATE corpus_segments SET id_hi = ?, generation = ?, state_at = ?"
            " WHERE seg_no = ? AND state = 'closed' AND id_lo = ? AND id_hi = ?",
            (b["hi"], generation, _now(), a["no"], a["lo"], a["hi"]),
        ).rowcount
        m = con.execute(
            "UPDATE corpus_segments SET state = 'merged', id_hi = id_lo - 1, state_at = ?"
            " WHERE seg_no = ? AND state = 'closed' AND id_lo = ? AND id_hi = ?",
            (_now(), b["no"], b["lo"], b["hi"]),
        ).rowcount
        if (n, m) != (1, 1):
            raise MergeRefused("registry")

    _write(con, change)


def _blocked(con: Any) -> str | None:
    """Why no join may start or be put in place now, from the shared file alone; None when nothing is in the way."""
    from src.database.encrypt_segments import PIN_KEY
    from src.database.segment_delete import deleting_source_ids

    if con.execute("SELECT 1 FROM derived_meta WHERE key = ?", (INTENT_KEY,)).fetchone() is not None:
        return "unfinished"
    if deleting_source_ids(con):
        return "delete_pending"
    if con.execute("SELECT 1 FROM derived_meta WHERE substr(key, 1, ?) = ? LIMIT 1", (len(PIN_KEY), PIN_KEY)).fetchone():
        return "encrypt_pending"
    return None


# --- the swap ----------------------------------------------------------------------------------------------------------


def halt(wait_s: float = 2.0) -> None:
    """An erase is about to run: no join renames a file from here on in this process, and the renames of one under way end
    first (waited for at most ``wait_s``: a wipe never hangs on this)."""
    _HALTED.set()
    if _RENAMES.acquire(timeout=max(0.0, wait_s)):
        _RENAMES.release()


#: One search asks the parts one after another: this long after a read it may still be between two of them.
_READ_GAP_S = 1.0

#: Windows refuses to rename a file another program (an antivirus scan, a search indexer) has open: tried again this long.
_RENAME_AGAIN_S = 2.0

#: How long settling an interrupted join waits, with the write gate held, for a sweep that overwrites old copies.
_SWEEP_WAIT_S = 5.0


@contextlib.contextmanager
def _no_sweep() -> Iterator[None]:
    from src.database.segment_open import _REWRITE_SWEEP_LOCK

    if not _REWRITE_SWEEP_LOCK.acquire(timeout=_SWEEP_WAIT_S):
        raise MergeRefused("busy")
    try:
        yield
    finally:
        _REWRITE_SWEEP_LOCK.release()


@contextlib.contextmanager
def _renaming() -> Iterator[None]:
    with _RENAMES:
        _refuse_if_halted()
        yield


def _side_files(path: Path) -> bool:
    """A journal or log beside the file: a write that did not end, which the file's own bytes do not show."""
    return any(os.path.lexists(f"{path}{x}") for x in ("-journal", "-wal", "-shm"))


@contextlib.contextmanager
def _swap_hold() -> Iterator[None]:
    """The write gate, a write section and the part files, each for a bounded wait: whatever else holds one of them is let
    go first, and the join is tried again later. ``MergeRefused("reading")`` when a reader began while the gate was waited for:
    the files would be closed under it."""
    from src.database.segment_open import (
        announce_start,
        exclusive_files,
        files_in_use,
        reading,
        run_announced_start,
        seconds_since_read,
        write_section,
    )
    from src.database.writer import WriteGateBusy, write_lock

    inside = announced = False
    if files_in_use():
        raise MergeRefused("busy")  # a sweep may take minutes; it is not waited for with the write gate held
    try:
        with write_lock(timeout=SWAP_GATE_WAIT_S), write_section():
            if files_in_use():
                raise MergeRefused("busy")
            if reading() or seconds_since_read() < _READ_GAP_S:
                raise MergeRefused("reading")
            with exclusive_files(reopen=False):
                inside = True
                # Counted while everything is still held, run once the gate is let go (it takes a pooled connection, which a writer
                # in the queue may hold): a backup next in the queue waits for the parts and does not list them as not open.
                announce_start()
                announced = True
                yield
    except (WriteGateBusy, SegmentError) as exc:
        if inside or isinstance(exc, (MergeRefused, MergeStopped)):
            raise
        raise MergeRefused("busy") from None
    finally:
        if announced:
            run_announced_start()


def _busy_error(exc: BaseException) -> bool:
    """SQLite's "database is locked" (either driver): somebody else is writing, nothing is wrong with the file."""
    return type(exc).__name__ == "OperationalError" and ("locked" in str(exc) or "busy" in str(exc))


def _settled(con: Any, rec: dict[str, Any], key: str | None) -> str:
    """:func:`_settle_locked` for the swap itself: an error there means neither finished nor undone, as far as this can say."""
    try:
        return _settle_locked(con, rec, key, fresh=True)
    except Exception as exc:
        raise MergeUnfinished() from exc


def _swap(con: Any, built: _Built, key: str | None, stopping: Callable[[], bool]) -> None:
    """Steps 1 to 6 (module text). Raises with everything as it was, or returns with the join complete: a step that fails is
    settled before the hold ends. :class:`MergeUnfinished` when neither could be proved."""
    import secrets

    from src.database.segment_open import corpus_folder, open_segment
    from src.paths import refuse_if_erased

    folder = corpus_folder()
    a, b = built.a, built.b
    mine = str(a.file_name)
    rec: dict[str, Any] = {
        "v": 1, "a": {"no": a.seg_no, "lo": a.id_lo, "hi": a.id_hi}, "b": {"no": b.seg_no, "lo": b.id_lo, "hi": b.id_hi},
        "new": built.name, "old_a": f"{mine}.old-{secrets.token_hex(8)}", "old_b": f"{mine}.old-{secrets.token_hex(8)}",
        "sha": built.sha,
    }
    seen = ((folder / mine, built.seen_a), (folder / str(b.file_name), built.seen_b), (folder / built.name, built.seen_new))

    def begin() -> None:
        # Inside the shared file's own write transaction, so another server on this data folder (which none of the holds above
        # keeps out) cannot commit a delete between these looks and the record: its delete is recorded there first.
        why = _blocked(con)
        if why is not None:
            raise MergeRefused(why)
        if _registry_joined(con, rec) is not False:
            raise MergeRefused("registry")
        if any(look_at(p) != was or _side_files(p) for p, was in seen):
            raise MergeRefused("changed")  # a delete reached one of them since it was read, or a write to it did not end
        _put_intent(con, rec)

    with _swap_hold():
        if stopping():
            raise MergeStopped("the join of two library parts was stopped; nothing was changed")
        refuse_if_erased(folder)
        with _renaming():
            try:
                _write(con, begin)
            except Exception as exc:
                if _busy_error(exc) and not getattr(con, "in_transaction", False) and read_intent(con) is None:
                    raise MergeRefused("busy") from None
                raise
            try:
                if any(look_at(p) != was for p, was in seen):
                    raise MergeRefused("changed")
                _move(mine, rec["old_a"], folder)
                _move(rec["new"], mine, folder)
                # Opened under its own name with every reader check while the join can still be undone.
                open_segment(Segment(a.seg_no, mine, "closed", a.id_lo, b.id_hi, generation=built.identity["generation"]), key=key).close()
                _join_in_registry(con, rec, built.identity["generation"], lambda: (
                    _same_content(folder / rec["old_a"], built.seen_a) and look_at(folder / str(b.file_name)) == built.seen_b))
            except BaseException as exc:
                # A commit that raised yet landed is finished here, not reported as a join that did not happen.
                how = _settled(con, rec, key)
                if how == "left":
                    raise MergeUnfinished() from exc
                if how != "finished":
                    raise
                return
            if _settled(con, rec, key) != "finished":
                raise MergeUnfinished()


def _move(old: str, new: str, folder: Path) -> None:
    from src.database.segment_open import _folder_fd, _rename, _sync_folder

    dfd = _folder_fd(folder)
    try:
        until = time.monotonic() + _RENAME_AGAIN_S
        while True:
            _refuse_if_halted()
            try:
                _rename(old, new, dfd, folder)
                break
            except PermissionError:
                if os.name != "nt" or time.monotonic() >= until:
                    raise
            time.sleep(0.05)
        _sync_folder(dfd, folder)
    finally:
        if dfd is not None:
            os.close(dfd)


# --- finishing or rolling back -----------------------------------------------------------------------------------------


def settle(con: Any, *, key: str | None = None) -> str | None:
    """At start, before the registry is read (or after a failed step): put a join a crash interrupted back as it was, or
    finish it (module text). ``con`` is a DB-API connection to the shared file in autocommit mode. Returns ``"rolled_back"``,
    ``"finished"``, ``"left"`` (neither could be proven: nothing was touched, no join runs, and the next start looks again)
    or None when none was interrupted. One small read when there is nothing to do."""
    from src.database.writer import write_lock

    try:
        there = con.execute("SELECT 1 FROM derived_meta WHERE key = ?", (INTENT_KEY,)).fetchone()
    except Exception:  # noqa: BLE001 - no such table: no library part was ever joined
        return None
    if there is None:
        return None
    from src.database.corpus_lease import corpus_lease, held_by_a_live_neighbour
    from src.database.segment_open import (
        _FILES_LOCK,
        FilesFrozen,
        write_section,
        writes_enabled,
    )

    # Untouched by a build that writes no part, and while another server on this data folder is joining: the record is its.
    if not writes_enabled() or _FILES_LOCK.locked() or held_by_a_live_neighbour("part-merge"):
        return "left"
    # Bounded: file work that holds the gate waits for the start to end, and this runs in the start. Refused (WriteGateBusy),
    # the caller logs it and the reopen after that file work settles instead.
    try:
        # The lease first, then the look for a neighbour's: of two servers that start together, at most one settles.
        with corpus_lease("part-merge"), write_lock(timeout=SETTLE_GATE_WAIT_S), write_section(wait=False), _no_sweep(), _renaming():
            if held_by_a_live_neighbour("part-merge"):
                return "left"
            if con.execute("SELECT 1 FROM derived_meta WHERE key = ?", (INTENT_KEY,)).fetchone() is None:
                return None
            rec = read_intent(con)
            if rec is None:
                _LOG.warning("the record of an interrupted join of library parts cannot be read; nothing was changed")
                return "left"
            return _settle_locked(con, rec, key)
    except FilesFrozen:
        return "left"  # a backup is reading the parts: nothing is renamed under it


def _settle_locked(con: Any, rec: dict[str, Any], key: str | None, *, fresh: bool = False) -> str:
    """``fresh``: the swap itself asks, a moment after it compared every file, so ``a``'s copy is not read whole again."""
    joined = _registry_joined(con, rec)
    if joined is None:
        _LOG.warning("an interrupted join of library parts does not match the list of parts; nothing was changed")
        return "left"
    return _finish(con, rec, key, fresh=fresh) if joined else _roll_back(con, rec, key)


def _opens_as(p: dict[str, int], hi: int, key: str | None) -> bool:
    """Whether the file at part ``p``'s name opens as that part with the range up to ``hi`` (every reader check)."""
    from src.database.segment_open import SegmentUnavailable, open_segment

    try:
        open_segment(Segment(p["no"], f"seg-{p['no']}.db", "closed", p["lo"], hi), key=key).close()
        return True
    except SegmentUnavailable:
        return False


def _is_own(path: Path, p: dict[str, int], key: str | None) -> bool:
    """Whether the file at ``path`` opens, whatever its name, as part ``p`` with its old range, whole: a delete committed to it in
    the moment before it was set aside changes its bytes, not what it is."""
    from src.database.segment_open import (
        SegmentUnavailable,
        _shared_is_encrypted,
        open_staged_segment,
    )

    encrypted = _shared_is_encrypted()
    if encrypted is None:
        return False
    try:
        con = open_staged_segment(path, (p["no"], p["lo"], p["hi"]), key=key, encrypted=encrypted)
    except SegmentUnavailable:
        return False
    try:
        return [tuple(r) for r in con.execute("PRAGMA quick_check").fetchall()] == [("ok",)]
    except Exception:  # noqa: BLE001 - it does not read: not proven
        return False
    finally:
        con.close()


def _roll_back(con: Any, rec: dict[str, Any], key: str | None) -> str:
    """Steps 1 to 3 undone: ``a``'s own file, recognised by its content, has its name again; the new file goes back to its
    working name, where the leftover sweep overwrites and removes it. ``b`` was never touched."""
    from src.database.segment_open import corpus_folder

    folder = corpus_folder()
    mine = f"seg-{rec['a']['no']}.db"
    sha = rec["sha"]
    aside, new_there = os.path.lexists(folder / rec["old_a"]), False
    if aside:
        if _whole_digest(folder / rec["old_a"]) != sha["a"] and not _is_own(folder / rec["old_a"], rec["a"], key):
            _LOG.warning("library part %d's own file is not the one the join set aside; nothing was changed", rec["a"]["no"])
            return "left"
        if os.path.lexists(folder / mine):
            if _whole_digest(folder / mine) != sha["new"] or os.path.lexists(folder / rec["new"]):
                _LOG.warning("library part %d has an unexpected file; nothing was changed", rec["a"]["no"])
                return "left"
            new_there = True

    def undo() -> None:
        # The files above were read for seconds or minutes: another server (one whose lease could not be judged) may have gone
        # on with this very join meanwhile. Inside this transaction it cannot commit its step 4, and what it committed is seen.
        if read_intent(con) != rec or _registry_joined(con, rec) is not False:
            raise MergeRefused("registry")
        if new_there:
            _move(mine, rec["new"], folder)
        if aside:
            _move(rec["old_a"], mine, folder)
        con.execute("DELETE FROM derived_meta WHERE key = ?", (INTENT_KEY,))

    if aside:
        _LOG.warning("an interrupted join of library parts %d and %d is undone", rec["a"]["no"], rec["b"]["no"])
    elif not _opens_as(rec["a"], rec["a"]["hi"], key) and _whole_digest(folder / mine) != sha["a"]:
        # Its own file is neither set aside nor at its name: the record is all that says what happened, so it stays.
        _LOG.warning("library part %d's own file was not found; nothing was changed", rec["a"]["no"])
        return "left"
    try:
        _write(con, undo)
    except MergeRefused:
        _LOG.warning("an interrupted join of library parts went on elsewhere; it is looked at again")
        return "left"
    return "rolled_back"


def _keep_quiet(name: str) -> None:
    from src.database import segment_open

    with segment_open._REMOVED_LOCK:
        segment_open._UNANNOUNCED.add(name)


def _finish(con: Any, rec: dict[str, Any], key: str | None, *, fresh: bool) -> str:
    """Steps 5 and 6: the joined part opens with every reader check first; then ``b``'s file takes its retired name and both
    copies are recorded as replaced by the joined part's file (which may have changed since: a delete reaches it once it is in
    the registry). A file at ``a``'s retired name that is not ``a``'s own is never recorded, so nothing removes it by itself."""
    from src.database.at_rest_state import forget_segment, record_present
    from src.database.segment_open import (
        _identity_of_name,
        _note_retired,
        _shared_is_encrypted,
        corpus_folder,
        record_keyed,
    )
    from src.database.segments import registry

    folder = corpus_folder()
    a, b = rec["a"], rec["b"]
    path = folder / f"seg-{a['no']}.db"
    seg = next(s for s in registry(con) if s.seg_no == a["no"])
    if not _opens_as(a, b["hi"], key):
        _LOG.warning("the joined library part %d does not open; the parts it was made from are kept", a["no"])
        return "left"
    ident = _identity_of_name(path)
    # The at-rest record names the joined part before any old copy is listed for removal: until then a's copy, which the record
    # still names, is what tells an erase in a shared folder that this part is the app's. With no record at all (a data folder
    # copied without it) no copy names anything, a later try would find the same, and the old copies must not stay for that.
    encrypted = _shared_is_encrypted()
    if encrypted is None:
        return "left"
    try:
        if not encrypted:
            forget_segment(path)
        elif record_present(folder.parent):
            record_keyed(seg, path, key)  # in place of a's entry, in one write
        else:
            _LOG.warning("there is no at-rest record to name the joined library part %d in", a["no"])
    except Exception as exc:  # noqa: BLE001 - tried again at the next start
        log_failure(_LOG, "a joined library part could not be named in the at-rest record", exc, level=logging.WARNING)
        return "left"
    file_b = folder / f"seg-{b['no']}.db"
    if os.path.lexists(file_b):
        if not _opens_as(b, b["hi"], key) and _whole_digest(file_b) != rec["sha"]["b"]:
            _LOG.warning("library part %d's name holds another file; it is left in place", b["no"])
            return "left"
        _move(file_b.name, rec["old_b"], folder)
    for old in (rec["old_a"], rec["old_b"]):
        if not os.path.lexists(folder / old):
            continue
        if old == rec["old_a"] and not fresh and _whole_digest(folder / old) != rec["sha"]["a"]:
            _LOG.warning("a file beside library part %d is not the copy the join set aside; it is left in place", a["no"])
            continue
        _note_retired(folder / old, ident)  # unrecorded, it is only listed for the person (R1042), and holds the next join back
        _keep_quiet(old)
    forget_segment(file_b)
    _drop_intent(con)
    return "finished"


# --- one join ----------------------------------------------------------------------------------------------------------


_SWAP_TRIES = 5


def merge_pair(con: Any, a: Segment, b: Segment, *, key: str | None = None, step: Callable[[int], None] = lambda _n: None,
               stopping: Callable[[], bool] = lambda: False, quiet: Callable[[], None] = lambda: None) -> Merged:
    """Join ``b`` into ``a`` (module text). ``con``: a DB-API connection to the shared file in autocommit mode, used only for
    short reads and the swap. ``step(n)`` is called often while the new file is built, with the articles copied since the
    last call; it may wait, and it raises :class:`MergeStopped` to stop. ``quiet()`` is called before the swap and may
    wait for a moment nobody is searching; again (at most :data:`_SWAP_TRIES` times) when somebody began to read meanwhile. Raises :class:`MergeRefused` with nothing changed when the pair cannot be joined."""
    from src.database.corpus_lease import corpus_lease
    from src.database.segment_open import (
        _discard_rewrite,
        corpus_folder,
        earlier_copies_of,
        require_writes,
        working_rewrite,
    )
    from src.database.segments import registry

    require_writes()
    asked = _Sticky(step)
    rows = {s.seg_no: s for s in registry(con)}
    if rows.get(a.seg_no) != a or rows.get(b.seg_no) != b or a.state != "closed" or b.state != "closed":
        raise MergeRefused("registry")
    if a.id_hi is None or b.id_hi is None or not a.id_lo <= a.id_hi < b.id_lo <= b.id_hi:
        raise MergeRefused("registry")
    why = _blocked(con)
    if why is not None:
        raise MergeRefused(why)
    if earlier_copies_of(str(a.file_name)) or earlier_copies_of(str(b.file_name)):
        raise MergeRefused("copies_left")  # they are removed only beside the very file that replaced them, and joins never pile them up
    folder = corpus_folder()
    if shutil.disk_usage(folder).free < space_needed(a, b):
        raise MergeRefused("space")
    # The lease for the whole of it: a restore, an encrypt or a repair that swaps the library waits until the new file is in
    # place or gone, and the job stops as soon as one of them waits (``src/jobs/part_merge.py``).
    with corpus_lease("part-merge"):
        try:
            built = _build(a, b, key, asked)
        finally:
            asked.forget()
        placed = False
        try:
            with working_rewrite(built.name):
                for left in range(_SWAP_TRIES - 1, -1, -1):
                    quiet()
                    try:
                        _swap(con, built, key, stopping)
                        break
                    except MergeRefused as exc:
                        if exc.code != "reading":
                            raise
                        if not left:
                            raise MergeRefused("busy") from None
            placed = True
        finally:
            if not placed and not _discard_rewrite(folder, built.name, built.ident):
                _LOG.warning("an unfinished join of library parts could not be removed; it is removed at the next start")
    return Merged(a.seg_no, b.seg_no, built.articles)
