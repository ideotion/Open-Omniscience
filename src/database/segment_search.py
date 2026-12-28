"""Text search across the corpus segment files (R826 stage 4c, docket row 409).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WITH NO SEGMENT NOTHING HERE RUNS. :func:`active` answers None for every corpus that has no segment file registered (every
corpus today: the writer stays behind its off switch), and the search endpoint then takes exactly the path it took before
this module existed. A test pins that.

HOW A TEXT SEARCH REACHES EVERY FILE. The ranked index query :func:`fts.search_ids` runs (``fts._ranked_sql``) runs on the
shared file and on every open segment, newest first, on :data:`SEARCH_THREADS` threads, each returning ``(id, bm25)``. The
lists are merged by the raw bm25 score and the candidate cap (``fts._MAX_CANDIDATES``) is applied ONCE, after the merge.
bm25 is computed inside each file (its document count and average length are that file's own), so this merged order is
close to a single index's, not exact; :mod:`global_rank` then scores the page's candidates again with the whole library's
statistics (row 1089), and where it cannot (a NEAR query, a file not read) the page says the order can differ (R1045).

WHAT A SEGMENT CANNOT ANSWER IS SAID, NEVER GUESSED. A segment that is not open (unavailable, still opening, closed
meanwhile) or whose query fails is "not searched", and :class:`Coverage` carries the count: the page then says "Searched N
of M segments". A segment whose own query stopped at the cap counts as searched (its best matches are in).

THE SOURCES MIRROR. A field filter (``source:``, ``tag:``) and the source sort name the shared file's ``sources`` table,
which a segment does not hold. Each segment connection gets a TEMP copy of the columns those read, rebuilt when the shared
rows change (a digest of them is kept beside it). ``temp_store=MEMORY`` is set when the segment is opened and checked again
here before the table is made: a temp table spilled to a file would be plaintext beside an encrypted corpus (R825).

ROWS FROM A SEGMENT ARE READ-ONLY STAND-INS. A page row loaded from a segment is a :class:`SegmentArticle`, the article's
columns plus its ``source`` (the shared file's row), never an ORM object: nothing a reader does to it can write to either
file.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

#: Threads the per-segment queries run on (R826 stage 4c).
SEARCH_THREADS = 2

#: VM steps between two calls of a watch's progress handler (as ``maintenance.statement_deadline``'s).
PROGRESS_STEPS = 20_000

#: The ``sources`` columns a segment query may read: the field filters' (``fts._FIELD_COLUMNS``), the source sort's and the
#: source-level filters'.
MIRROR_COLUMNS: tuple[str, ...] = ("id", "name", "domain", "tags", "language", "country", "region", "source_type")


@dataclass
class Coverage:
    """How many segment files one search read: ``searched`` of ``total``; ``capped`` when the merged matches passed the cap."""

    searched: int = 0
    total: int = 0
    capped: bool = False
    cap: int = 0
    not_searched: list[int] = field(default_factory=list)
    # Segments this KIND of search does not reach yet (a field-only query is a browse, which reads the main file only until
    # stage 4f): not searched, and not unreadable either, so the page gives them their own reason.
    not_covered: int = 0

    def complete(self) -> bool:
        return self.searched >= self.total

    def to_dict(self) -> dict:
        return {"searched": self.searched, "total": self.total, "capped": self.capped, "cap": self.cap,
                "not_covered": self.not_covered}


@dataclass
class Hits:
    """A merged text search: ``ids`` best first (capped), ``where`` the segment of each id that came from one (an id absent
    from it is the shared file's), and the :class:`Coverage`."""

    ids: list[int]
    where: dict[int, int]
    coverage: Coverage
    #: Row 1089 (R1047): each ranked id's bm25 in its own file, and the compiled MATCH, for :mod:`global_rank`.
    scores: dict[int, float] = field(default_factory=dict)
    match: str | None = None


def active():
    """The live segment set when at least one segment file is registered, else None (the path before segments)."""
    from src.database.segment_open import current_set

    s = current_set()
    if s is None or not s.segments:
        return None
    return s


class _NoClose:
    """A borrowed segment connection handed to SQLAlchemy: the calls its SQLite dialect makes go to it, and a close is
    ignored (the set owns the connection)."""

    __slots__ = ("_con",)

    def __init__(self, con: Any) -> None:
        self._con = con

    def cursor(self, *args: Any) -> Any:
        return self._con.cursor(*args)

    def commit(self) -> None:
        self._con.commit()

    def rollback(self) -> None:
        self._con.rollback()

    def create_function(self, *args: Any, **kwargs: Any) -> None:
        self._con.create_function(*args, **kwargs)

    def close(self) -> None:
        return None


@contextlib.contextmanager
def bound(seg_set, con: Any) -> Iterator[Any]:
    """A SQLAlchemy connection over a borrowed segment connection, for one block: the app's own statements (ORM selects
    included) then run on the segment, their values converted exactly as they are from the shared file. The engine is kept
    with the connection (its compiled-statement cache with it) and dropped when the connection closes."""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    eng = seg_set.helper(con, lambda: create_engine(
            "sqlite://", creator=lambda: _NoClose(con), poolclass=StaticPool, hide_parameters=True  # values never reach a log (R637)
        ))
    with eng.connect() as c:
        try:
            yield c
        finally:
            c.rollback()  # a read: nothing to keep, and no transaction is left open on the segment


def _require_memory_temp(con: Any) -> None:
    # A build compiled TEMP_STORE=0 keeps temp tables in files whatever the pragma reads back: no temp table there.
    opts = {str(r[0]).upper() for r in con.execute("PRAGMA compile_options").fetchall()}
    if "TEMP_STORE=0" in opts:
        raise RuntimeError("this SQLite keeps temp tables in files; no temp table is made on a segment connection")
    con.execute("PRAGMA temp_store = MEMORY")
    mode = con.execute("PRAGMA temp_store").fetchone()
    if mode is None or int(mode[0]) != 2:
        raise RuntimeError("temp_store is not MEMORY on a segment connection; no temp table is made")


def source_rows(session) -> tuple[list[tuple], str]:
    """The shared file's ``sources`` rows the mirror copies, and their digest."""
    from sqlalchemy import text

    cols = ", ".join(MIRROR_COLUMNS)
    rows = [tuple(r) for r in session.execute(text(f"SELECT {cols} FROM sources ORDER BY id"))]  # nosec B608 # constant column list
    h = hashlib.sha256()
    for r in rows:
        h.update(repr(r).encode("utf-8", "surrogatepass"))
        h.update(b"\x00")
    return rows, h.hexdigest()


def ensure_mirror(con: Any, rows: list[tuple], digest: str) -> None:
    """A TEMP ``sources`` on this segment connection holding ``rows``; rebuilt only when its digest differs."""
    _require_memory_temp(con)
    try:
        have = con.execute("SELECT digest FROM temp.oo_sources_mirror_meta").fetchone()
    except Exception:  # noqa: BLE001 - no mirror yet
        have = None
    if have is not None and have[0] == digest:
        return
    cols = ", ".join(MIRROR_COLUMNS)
    marks = ", ".join("?" for _ in MIRROR_COLUMNS)
    con.execute("DROP TABLE IF EXISTS temp.sources")
    con.execute("DROP TABLE IF EXISTS temp.oo_sources_mirror_meta")
    con.execute(f"CREATE TEMP TABLE sources (id INTEGER PRIMARY KEY, {', '.join(MIRROR_COLUMNS[1:])})")  # nosec B608 # constant column list
    con.executemany(f"INSERT INTO temp.sources ({cols}) VALUES ({marks})", rows)  # nosec B608 # constant column list
    con.execute("CREATE TEMP TABLE oo_sources_mirror_meta (digest TEXT NOT NULL)")
    con.execute("INSERT INTO temp.oo_sources_mirror_meta (digest) VALUES (?)", (digest,))
    con.commit()


def _stopped_by(watch: Any, exc: BaseException) -> bool:
    """True when ``exc`` is the watch's own stop, seen between Python steps (row 1270), or the interrupt it caused: SQLite's "interrupted", raw or wrapped by SQLAlchemy, from
    the stdlib driver or SQLCipher's (whose ``OperationalError`` is its own class, not a subclass of the stdlib one)."""
    if watch is None or watch.stopped is None:
        return False
    from src.database.global_rank import ReadCancelled
    from src.database.maintenance import StatementTimeout

    if isinstance(exc, StatementTimeout | ReadCancelled):
        return True
    orig = getattr(exc, "orig", None) or exc
    return type(orig).__name__ == "OperationalError" and "interrupt" in str(orig).lower()


def fan_out(
    seg_set, fn: Callable[[int, Any], Any], segs: list[int] | None = None, *, watch: Any = None, threads: int | None = None,
) -> tuple[dict[int, Any], list[int]]:
    """``fn(seg_no, con)`` for each open segment (``segs``, default every one), newest first, on :data:`SEARCH_THREADS`
    threads. Returns ``({seg_no: result}, not_searched)``: a segment not open, or whose call raised, is not searched.

    ``watch`` (a :class:`~src.database.maintenance.OtherConnectionWatch`): the enclosing deadline and memory stop, armed as
    each borrowed connection's progress handler for the call and taken off after it, so a segment's statements stop when
    the session's would. The caller asks ``watch.stopped`` afterwards: a segment it stopped is in ``not_searched`` too.

    ``threads`` (default :data:`SEARCH_THREADS`): 1 for a ``fn`` that does Python work per row it reads, which two threads
    would make take turns at the interpreter lock row by row (measured, row 1089: ten times slower than one thread)."""
    wanted = sorted(segs if segs is not None else [s.seg_no for s in seg_set.segments], reverse=True)

    def one(seg_no: int) -> tuple[int, bool, Any]:
        with seg_set.borrow(seg_no) as con:
            if con is None:
                return seg_no, False, None
            if watch is not None and watch.stopped is not None:
                return seg_no, False, None  # stopped already: nothing more is started
            try:
                if watch is not None:
                    con.set_progress_handler(watch.check, PROGRESS_STEPS)
                return seg_no, True, fn(seg_no, con)
            except Exception as exc:  # noqa: BLE001 - one segment never fails the search; it is counted as not searched
                # Row 557: WARNING, since the page now says the total is a lower bound because of it; log_failure scrubs
                # the message (no path, no query text, no key).
                if watch is None or watch.stopped is None:  # a stop the watch made is the caller's to report
                    log_failure(_LOG, "a corpus segment could not be searched", exc, level=logging.WARNING)
                if not _stopped_by(watch, exc):
                    # R826 condition (1): this file failed a read, so an exact answer cached while it read is not served
                    # now. Decided from the error itself: the watch is shared by every thread, and a stop elsewhere must
                    # not hide a disk or corruption error here.
                    from src.database.segment_open import bump_view

                    bump_view()
                if watch is not None:  # off before the rollback, which a stopped watch would interrupt too
                    with contextlib.suppress(Exception):
                        con.set_progress_handler(None, 0)
                with contextlib.suppress(Exception):
                    con.rollback()
                return seg_no, False, None
            finally:
                if watch is not None:
                    with contextlib.suppress(Exception):
                        con.set_progress_handler(None, 0)

    out: dict[int, Any] = {}
    missed: list[int] = []
    if not wanted:
        return out, missed
    with ThreadPoolExecutor(max_workers=threads or SEARCH_THREADS, thread_name_prefix="oo-segment-search") as pool:
        for seg_no, ok, res in pool.map(one, wanted):
            if ok:
                out[seg_no] = res
            else:
                missed.append(seg_no)
    return out, sorted(missed, reverse=True)


def search_everywhere(
    session, seg_set, query: str, *, expand: Any = None, near_default: int, exact: bool, exclude_quarantined: bool = False,
    exclude_stand_ins: bool = False, unranked: bool = False, watch: Any = None,
) -> Hits | None:
    """The text search over the shared file and every segment, merged (module text). ``None``: the query has no text
    constraint (as :func:`fts.search_ids` answers it). ``exclude_quarantined`` leaves quarantined matches out of the ranking
    query in every file (R875, row 541), so the cap and ``capped`` count only what the list can show; ``exclude_stand_ins``
    does the same for the stand-in rows when quarantined items are included (row 547).

    ``unranked`` (R864 (2), row 509, stage 4f): EVERY match of every file, in no order and with no cap, for a caller that
    only counts them (``fts.search_ids(ranked=False)`` in each file). ``watch`` bounds the segments' statements by the
    session's deadline (:func:`fan_out`)."""
    from sqlalchemy import text

    from src.database import fts

    total = len(seg_set.segments)
    match, neg, extra, params, has = fts._grammar_sql(
        query, expand=expand, near_default=near_default, exact=exact, outer="article_fts.rowid"
    )
    if not has:
        return None
    if match is None:
        # A query with no positive term ranks nothing; its newest-first answer is a browse (stage 4f). The shared file is
        # searched as before and every segment is said to be not searched, never silently left out.
        ids = fts.search_ids(
            session, query, expand=expand, near_default=near_default, exact=exact, exclude_quarantined=exclude_quarantined,
            exclude_stand_ins=exclude_stand_ins,
        ) or []
        cov = Coverage(searched=0, total=total, cap=fts._MAX_CANDIDATES, not_covered=total, not_searched=sorted((s.seg_no for s in seg_set.segments), reverse=True))
        return Hits(ids=ids, where={}, coverage=cov)
    cap = fts._MAX_CANDIDATES
    # One past the cap in each file (R864, as the single-file path): a file holding exactly ``cap`` matches is then known to be
    # complete, and is not called capped (row 541's independent read).
    leaving = None
    if exclude_quarantined or exclude_stand_ins:
        # R856 (4): the sources whose delete is open, read from the shared file (a segment has no derived_meta) and
        # left out of the ranking in every file, so the cap counts only what the list can show.
        from src.analytics.quarantine_scope import deleting_sources_select

        leaving = sorted({int(i) for (i,) in session.execute(deleting_sources_select()) if i is not None})
    sql, bound_params = fts._ranked_sql(
        match, extra, params, weights=None, exclude_quarantined=exclude_quarantined, limit=cap + 1, with_score=True,
        exclude_stand_ins=exclude_stand_ins, leaving=leaving,
    )
    mirror = source_rows(session) if "sources" in extra else None
    if unranked:
        return _every_match(session, seg_set, match, extra, params, mirror, exclude_quarantined, exclude_stand_ins, leaving, watch)

    def run(seg_no: int, con: Any) -> list[tuple[int, float]]:
        if mirror is not None:
            ensure_mirror(con, *mirror)
        # The index query is plain text with named parameters, which the driver binds itself: no SQLAlchemy layer here.
        return [(int(r[0]), float(r[1])) for r in con.execute(sql, bound_params)]

    # The shared file's query on this thread (its session is this thread's), the segments' on the pool meanwhile.
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="oo-segment-fanout") as outer:
        pending = outer.submit(fan_out, seg_set, run, watch=watch)
        shared = [(int(r[0]), float(r[1])) for r in session.execute(text(sql), bound_params)]
        per_seg, missed = pending.result()
    capped = len(shared) > cap or any(len(v) > cap for v in per_seg.values())
    # One entry per id. Ids are global: a segment's range is its own, so an id both files answer for is the segment's (the
    # registry gave it that range) and the shared copy is never listed beside it, never counted twice.
    best: dict[int, tuple[float, int]] = {i: (score, 0) for i, score in shared}
    for seg_no, rows in per_seg.items():
        for i, score in rows:
            if best.get(i, (0.0, 0))[1] == 0:
                best[i] = (score, seg_no)
    # bm25: lower is better. At equal scores the main file's rows keep the order its own query gave them (so with no segment
    # match the list is exactly the one the search without segments gives), then a segment's rows newest id first.
    pos = {i: n for n, (i, _s) in enumerate(shared)}
    merged = sorted(
        (score, (1, -i) if seg else (0, pos[i]), i, seg) for i, (score, seg) in best.items()
    )
    if len(merged) > cap:
        capped = True
        merged = merged[:cap]
    where = {i: seg for _s, _t, i, seg in merged if seg}
    cov = Coverage(searched=total - len(missed), total=total, capped=capped, cap=cap, not_searched=missed)
    return Hits(
        ids=[i for _s, _t, i, _seg in merged], where=where, coverage=cov, scores={i: s for s, _t, i, _seg in merged},
        match=match,
    )


def _every_match(
    session, seg_set, match: str, extra: str, params: dict, mirror, exclude_quarantined: bool, exclude_stand_ins: bool,
    leaving: list[int] | None, watch: Any,
) -> Hits:
    """:func:`search_everywhere`'s ``unranked`` form: each file's every match, unordered and uncapped, one entry per id (an
    id both files answer for is the segment's, as the ranked merge counts it)."""
    from sqlalchemy import text

    from src.database import fts

    sql, bound_params = fts._ranked_sql(
        match, extra, params, weights=None, exclude_quarantined=exclude_quarantined, limit=-1, with_score=False,
        ranked=False, exclude_stand_ins=exclude_stand_ins, leaving=leaving,
    )

    def run(seg_no: int, con: Any) -> list[int]:
        if mirror is not None:
            ensure_mirror(con, *mirror)
        return [int(r[0]) for r in con.execute(sql, bound_params)]

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="oo-segment-fanout") as outer:
        pending = outer.submit(fan_out, seg_set, run, watch=watch)
        shared = [int(r[0]) for r in session.execute(text(sql), bound_params)]
        per_seg, missed = pending.result()
    where: dict[int, int] = {}
    for seg_no, ids in per_seg.items():
        for i in ids:
            where.setdefault(i, seg_no)
    ids_out = [i for i in shared if i not in where] + list(where)
    total = len(seg_set.segments)
    cov = Coverage(searched=total - len(missed), total=total, capped=False, cap=0, not_searched=missed)
    return Hits(ids=ids_out, where=where, coverage=cov)


class SegmentClosed(RuntimeError):
    """The set closed this reader's connection between two of its statements: the segment is not searched."""


def _go_on(seg_set, con: Any) -> None:
    if not seg_set.still_lent(con):
        raise SegmentClosed("the corpus segment was closed while it was being read")


class SegmentArticle:
    """A read-only article row loaded from a segment file: its columns as attributes, ``source`` the shared file's row
    (or None), ``segment`` the file's number. Never an ORM object, so nothing done to it writes anywhere."""

    def __init__(self, values: dict, source: Any, segment: int) -> None:
        self.__dict__.update(values)
        self.__dict__["source"] = source
        self.__dict__["segment"] = segment

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("a segment article row is read-only")


def load_rows(
    session, seg_set, ids_by_seg: dict[int, list[int]], *, chunk: int = 900, watch: Any = None,
) -> tuple[dict[int, SegmentArticle], list[int]]:
    """Full rows for these ids, each from its own segment, with ``source`` read from the shared file. Returns ``({id:
    row}, segments not read)``.

    ``watch`` (docket row 725): the enclosing deadline and memory stop for the segments' statements (:func:`fan_out`). A
    stop it made raises the session's own typed error (``watch.raise_if_stopped``), as the other watched segment reads do;
    a cancel is left to the caller, whose segments are then in "not read"."""
    from sqlalchemy import select

    from src.database.models import Article, Source

    table = Article.__table__

    def run(seg_no: int, con: Any) -> list[dict]:
        ids = ids_by_seg.get(seg_no) or []
        out: list[dict] = []
        with bound(seg_set, con) as c:
            for i in range(0, len(ids), chunk):
                _go_on(seg_set, con)
                part = ids[i : i + chunk]
                out.extend(dict(r._mapping) for r in c.execute(select(table).where(table.c.id.in_(part))))
        return out

    got, missed = fan_out(seg_set, run, segs=[s for s, v in ids_by_seg.items() if v], watch=watch)
    if watch is not None:
        watch.raise_if_stopped()
    sources: dict[int, Any] = {}
    rows: dict[int, SegmentArticle] = {}
    for seg_no, values in got.items():
        for v in values:
            sid = v.get("source_id")
            if sid is not None and sid not in sources:
                sources[sid] = session.get(Source, sid)
            rows[int(v["id"])] = SegmentArticle(v, sources.get(sid) if sid is not None else None, seg_no)
    return rows, missed


def segment_of(seg_set, article_id: int) -> int | None:
    """The segment whose id range holds ``article_id``, or None (the shared file's)."""
    for s in seg_set.segments:
        if s.id_lo <= article_id and (s.id_hi is None or article_id <= s.id_hi):
            return s.seg_no
    return None


def keyword_counts(
    seg_set, keyword_id: int, article_ids: list[int], *, chunk: int = 900, missed: list[int] | None = None,
    where: dict[int, int] | None = None, watch: Any = None,
) -> dict[int, int]:
    """``{article_id: count}`` of one keyword's mentions for the ids a segment holds, read from that segment's own
    ``keyword_mentions``. A segment that could not be read gives no count for its ids (absent, never 0) and is added to
    ``missed`` when one is passed.

    ``watch`` (docket row 765): the enclosing deadline and memory stop for the segments' statements (:func:`fan_out`), as
    :func:`load_rows` takes it. A stop it made raises the session's own typed error (``watch.raise_if_stopped``). A cancel
    raises nothing and gives no count at all: every segment asked is then in ``missed``, so the counts of the segments
    that had answered are never taken for the whole."""
    by_seg: dict[int, list[int]] = {}
    for i in article_ids:
        # The file the id was read from when the caller knows it: a main-file copy inside a segment's range keeps its own count.
        s = where.get(i) if where is not None else segment_of(seg_set, i)
        if s is not None:
            by_seg.setdefault(s, []).append(i)
    if not by_seg:
        return {}

    def run(seg_no: int, con: Any) -> list[tuple[int, int]]:
        ids = by_seg[seg_no]
        out: list[tuple[int, int]] = []
        for j in range(0, len(ids), chunk):
            _go_on(seg_set, con)
            part = ids[j : j + chunk]
            marks = ", ".join("?" for _ in part)
            out.extend(
                (int(a), int(n))
                for a, n in con.execute(
                    f"SELECT article_id, count FROM keyword_mentions WHERE keyword_id = ? AND article_id IN ({marks})",  # nosec B608 # only "?" marks are joined
                    (keyword_id, *part),
                )
            )
        return out

    got, not_read = fan_out(seg_set, run, segs=list(by_seg), watch=watch)
    if watch is not None:
        watch.raise_if_stopped()
        if watch.stopped is not None:  # cancelled: the caller's own stop, and nothing partial
            got, not_read = {}, sorted(by_seg, reverse=True)
    if missed is not None:
        missed.extend(not_read)
    return {a: n for rows in got.values() for a, n in rows}
