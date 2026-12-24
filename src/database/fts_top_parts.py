"""Search top lists inside each library part, and the first page of a search over every part from them (row 1105 A, R1069).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. Row 1093's lists (:mod:`fts_top`) live in the main file only, so a library with parts (the opt-in faster import, rows
1081-1085) still ranks every match in every part, and row 1089 then scores the best of each again with the whole library's
statistics. A part therefore gets lists of its own, INSIDE ITS OWN FILE (R1069 Q1): deleting an article in a part takes its
list rows in the same transaction (the delete trigger of row 1106 is in the part too), and erasing, encrypting or wiping the
part takes its lists with it. The lists are the same tables, triggers and layout as the main file's (``fts_top.list_ddl``);
the part's schema check accepts them all together or not at all (``segment_open.check_schema``).

BUILT ONCE, WHEN THE PART IS SEALED (:func:`build_part_lists`). A part is written by one bulk load and is closed from then
on; its words are chosen from its own index statistics only (R1021), every word held by at least :func:`part_min` of its
articles, under the same cap and the same share between scripts as the main file's (no prefix lists: each costs a read
merging every word under the prefix, up to tens of seconds on a large part). The seal is the
only moment the part is open for writing with nothing else reading it, so no builder ever writes into a closed part. A part
whose lists are stale (rewrites, or the library's statistics drifted far from its own) is still answered exactly, only less
often from its lists: a page that cannot be proved falls back (R1057). A part's lists are built again when parts are merged
(row 1105 B).

EXACT ACROSS FILES, OR NOTHING (:func:`parts_page`). The page is the first ``k`` rows of the ranking ONE file holding the
whole library would give (row 1089, R1047; near-ties listed by article number, ``global_rank._tie_sorted``), or None and the
search runs as before. Every file (the main file and each part) gives its candidates and a BOUND on every row it did not
give, both converted to the whole library's statistics:

- From a file's lists: an unrewritten row at or below the lists' watermark that is in no list of the query scores, for each
  phrase, at most the list's bound. That bound is FTS5's score of the first row left out, under the statistics of the build;
  divided by that build's IDF it bounds ``f(count, length, avgdl then)``, and ``f`` grows by at most ``max(1, avgdl / avgdl
  then)`` when the average length moves (``global_rank.bound_factor``'s argument), so times the library's IDF it bounds the
  row's term in the library's score. A row listed for some phrases only gets its exact terms for those and the bounds for
  the rest.
- Rows a file's lists do not cover (added above the watermark, or the whole file when it has no list for a word of the query
  and holds fewer than :func:`fts_top.min_articles` matches) are ranked by FTS5 in that file, the best ``k`` taken as
  candidates and the next one's score kept: no other row of that region scores more in its own file, so none scores more in
  the library than that times the file's ``bound_factor``.
- Every candidate's counts are read exactly before it can reach the page (the lists' counts, or a read from the index or the
  text, ``global_rank._read_candidates``) and it is scored with the library's statistics (``global_rank.score_rows``).

The page is returned only when its last score beats every file's bound by :data:`fts_top.MARGIN` (far above the 1e-13 of a
near-tie), and every file's index and lists are what they were at the start. A query with a prefix is not answered here:
parts get no prefix lists (:func:`build_part_lists`), so it is ranked as before.

NOTHING IS WRITTEN by a search: no list is asked for or built because of one (R1021). Nothing here runs until the library has
parts, which the opt-in import makes; that switch stays hidden (R1048, the row 1081 gate list).
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import threading
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

_LOG = logging.getLogger(__name__)

#: A query with more phrases than this is ranked as before: each phrase costs a count and a list read in every file.
MAX_PHRASES = 16
#: The most tokens one row may hold here: more than any article (some 30 MB of text), and few enough that the score loop
#: (``global_rank._freq``, one step per counted word, which no statement deadline can stop) stays near a second. A size
#: past it in a part's index or lists is no build's: the search ranks as before.
MAX_ROW_TOKENS = 1 << 24
#: The most counted words one page attempt may score (each one a step of ``global_rank._freq``, measured at about 25 ns): about a
#: second. An honest page is far below it (at most DEPTH + 1 rows a word a file, each with the few instances an article
#: holds); past it the search ranks as before, so no file, damaged or not, can hold a request in Python no deadline stops.
PAGE_WORDS = 1 << 25
#: The longest blob an honest index stores for a row's sizes (a varint per column, two columns) and for its averages record.
_MAX_SIZE_BLOB = 2 * 9
_MAX_AVERAGES_BLOB = 3 * 9
#: The longest structure record (rowid 10) read here: an honest one lists the index's segments in a few bytes each.
_MAX_STRUCTURE_BLOB = 1 << 20
#: FTS5's marker of a version-2 structure record, after its 4-byte cookie (``FTS5_STRUCTURE_V2``).
_STRUCTURE_V2 = b"\xff\x00\x00\x01"
#: FTS5's most segments (``FTS5_MAX_SEGMENT``): a structure record claiming more levels or segments is no index's.
_MAX_SEGMENTS = 2000
_SPENT = threading.local()


def _charge(words: int) -> None:
    """Count ``words`` scoring steps against the page's :data:`PAGE_WORDS`, before they are taken."""
    _SPENT.n = getattr(_SPENT, "n", 0) + max(0, int(words))
    if _SPENT.n > PAGE_WORDS:
        raise _No("too_many_words")


def _driver_errors() -> tuple[type[BaseException], ...]:
    """The error classes of the drivers a search reads through: the standard library's, SQLAlchemy's wrapper, and
    sqlcipher3's own (it shares no base class with sqlite3's)."""
    import sqlite3

    from sqlalchemy.exc import DBAPIError

    out: list[type[BaseException]] = [sqlite3.Error, DBAPIError]
    try:
        # Its exception class only: a module that imports the driver's connect is a reviewed opener
        # (tests/test_import_scoped_file_check.py), and this one opens nothing through it.
        from sqlcipher3.dbapi2 import Error as _SqlcipherError  # type: ignore[import-not-found,unused-ignore]

        out.append(_SqlcipherError)
    except ImportError:  # pragma: no cover - a build without SQLCipher has no encrypted part to read
        pass
    return tuple(out)


_DRIVER_ERRORS = _driver_errors()


def part_min() -> int:
    """A word gets a list in a part once at least this many of the part's articles hold it (OO_SEARCH_TOP_PART_MIN, default
    the main file's :func:`fts_top.min_articles`): below it a page over parts ranks the part's matches itself, which costs
    about 0.7 us a match, as one file's search does."""
    try:
        return max(1, int(os.getenv("OO_SEARCH_TOP_PART_MIN", str(_main_min()))))
    except (TypeError, ValueError):
        return _main_min()


def _main_min() -> int:
    from src.database import fts_top

    return fts_top.min_articles()


# --------------------------------------------------------------------------- #
# Building a part's lists at its seal
# --------------------------------------------------------------------------- #


class _NoClose:
    """A DB-API connection handed to SQLAlchemy for one block; a close is ignored (the caller owns the connection)."""

    __slots__ = ("_con",)

    def __init__(self, con: Any) -> None:
        self._con = con

    def cursor(self, *args: Any) -> Any:
        return self._con.cursor(*args)

    def commit(self) -> None:
        return None  # the reads below write nothing; the build's own transaction is the caller's

    def rollback(self) -> None:
        return None

    def create_function(self, *args: Any, **kwargs: Any) -> None:
        self._con.create_function(*args, **kwargs)

    def close(self) -> None:
        return None


@contextlib.contextmanager
def _session_over(con: Any) -> Iterator[Any]:
    """A SQLAlchemy session reading through ``con`` (the part being sealed), so :func:`fts_top.wanted_terms` and the other
    readers written for the main file's session read the part. Values never reach a log (R637)."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool

    eng = None
    try:
        eng = create_engine("sqlite://", creator=lambda: _NoClose(con), poolclass=StaticPool, hide_parameters=True)
        with Session(bind=eng) as s:
            yield s
    finally:
        if eng is not None:
            eng.dispose()


def build_part_lists(con: Any, *, stop: threading.Event | None = None) -> int:
    """Make the lists in the part ``con`` is sealing (its index complete, nothing else open on it): the words its own
    statistics choose (:func:`part_min`), each from one ranked read of it alone, written in ONE transaction of their
    own with the tables, triggers and index. Returns how many were listed; 0 leaves the part without lists (a valid part).
    Raises on a database error, with nothing written."""
    from src.database import fts, fts_top
    from src.database import global_rank as gr

    if not fts_top.enabled():
        return 0  # lists turned off (OO_SEARCH_TOP=0): none made, the part is valid without them
    wt, wb = fts._bm25_weights()
    floor = part_min()
    built: list[tuple[str, int, list[tuple[int, int, int, int]], float]] = []
    with _session_over(con) as s:
        reads = gr._SessionReads(s)
        totals = gr.file_totals(reads)
        if totals is None:
            return 0
        # Words only: a prefix list costs one read merging every word under the prefix (measured on a 333,000-article
        # encrypted part: 0.06-0.2 s a word, 0.3-27 s a prefix), which a seal does not pay; a prefix alone over parts is
        # ranked as before.
        words = fts_top.wanted_terms(s, stop=stop, floor=floor)
        tok = gr._tokenizer_of(reads)
    watermark = int(con.execute("SELECT coalesce(max(id), 0) FROM article_fts_docsize").fetchone()[0] or 0)
    for term in words:
        if stop is not None and stop.is_set():
            return 0
        got = _list_of(con, term, totals, (wt, wb), fts_top.DEPTH)
        if got is None:
            continue
        built.append((term, *got))
    if not built:
        return 0
    con.execute("BEGIN IMMEDIATE")
    try:
        _write_lists(con, built, totals, (wt, wb), watermark, tok)
        con.execute("COMMIT")
    except BaseException:
        if getattr(con, "in_transaction", False):
            con.execute("ROLLBACK")
        raise
    return len(built)


def _write_lists(con: Any, built: list, totals: Any, weights: tuple[float, float], watermark: int, tok: str) -> None:
    """The tables, triggers and index, then every list and the state row, in the caller's transaction (its own frame, so
    the loops here sit inside no ``with`` or ``try``: tests/test_database_loop_heads_are_classified.py)."""
    from src.database import fts_top

    for ddl in fts_top.list_ddl():
        con.execute(ddl)
    for term, hits, entries, bound in built:
        con.executemany(
            f"INSERT INTO {fts_top.TOP}(term, article_id, title_n, body_n, len) VALUES (?, ?, ?, ?, ?)",  # noqa: S608  # nosec B608 # a module constant
            [(term, i, tn, bn, d) for i, tn, bn, d in entries],
        )
        con.execute(
            f"INSERT INTO {fts_top.WORDS}(term, wt, wb, rows, tokens, hits, watermark, change_seq, bound, depth, n)"  # noqa: S608  # nosec B608 # a module constant
            " VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)",
            (term, weights[0], weights[1], totals.rows, totals.tokens, hits, watermark, bound, fts_top.DEPTH, len(entries)),
        )
    con.execute(f"INSERT INTO {fts_top.STATE}(k, watermark, tok) VALUES (1, ?, ?)", (watermark, tok))  # noqa: S608  # nosec B608 # a module constant


def _list_of(con: Any, term: str, totals: Any, weights: tuple[float, float],
             depth: int) -> tuple[int, list[tuple[int, int, int, int]], float] | None:
    """``(hits, rows, bound)`` of ``term``'s list in the part, or None (no article, or counts that do not give back FTS5's
    score: never listed). The part is not written while it is sealed, so its reads describe one state."""
    from src.database import fts_top
    from src.database import global_rank as gr

    q = fts_top.match_of(term)
    hits = int(con.execute("SELECT count(*) FROM (SELECT rowid FROM article_fts WHERE article_fts MATCH ?)", (q,)).fetchone()[0] or 0)
    if hits == 0:
        return None
    rows = con.execute(
        "SELECT rowid, bm25(article_fts, ?, ?), bm25(article_fts, 1.0, 0.0), bm25(article_fts, 0.0, 1.0)"
        " FROM article_fts WHERE article_fts MATCH ? ORDER BY bm25(article_fts, ?, ?), rowid LIMIT ?",
        (weights[0], weights[1], q, weights[0], weights[1], depth + 1),
    ).fetchall()
    if not rows:
        return None
    ids = [int(r[0]) for r in rows]
    lengths: dict[int, int] = {}
    for at in range(0, len(ids), gr._CHUNK):
        for rid, sz in con.execute(
            "SELECT id, sz FROM article_fts_docsize WHERE id IN (SELECT value FROM json_each(?))", (gr._ids_json(ids[at : at + gr._CHUNK]),)
        ):
            lengths[int(rid)] = gr._row_length(sz)
    got = fts_top._entries(rows, lengths, totals, hits, weights, depth)
    if got is None:
        return None
    return hits, got[0], got[1]


# --------------------------------------------------------------------------- #
# The first page over every file
# --------------------------------------------------------------------------- #


class _No(Exception):
    """The page cannot be proved from the lists (the reason is counted, never the query)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason  # one of this module's fixed words


@dataclass
class _File:
    """One file's part of the page: its statistics, its candidates with what is known of them, and its bounds."""

    label: int  # 0: the main file; else the part's number
    reads: Any
    gate: str
    totals: Any
    hits: dict[int, int]
    counts: dict[int, dict[int, tuple[int, int]]]
    lengths: dict[int, int]
    #: phrase -> (list bound, IDF then, avgdl then) for the rows at or below the watermark in no list; empty: no list region
    listed: dict[int, tuple[float, float, float]] = field(default_factory=dict)
    #: candidates whose counts are not known yet (rewritten, new, or from a ranked region)
    unread: set[int] = field(default_factory=set)
    #: candidates listed for some phrases only
    partial: set[int] = field(default_factory=set)
    #: the best score (positive, this file's statistics) of a ranked region's rows not taken; 0.0 for none
    region: float = 0.0
    #: re-read at the end: the page stands only if each returns what it did at the start
    checks: list[Callable[[], Any]] = field(default_factory=list)
    start: list[Any] = field(default_factory=list)
    #: a one-phrase query's ranked rows: id -> (weighted score, title-only score, body-only score), this file's statistics
    scored: dict[int, tuple[float, float, float]] = field(default_factory=dict)


def _ids(reads: Any, sql: str, params: dict) -> list[int]:
    return [int(r[0]) for r in reads.execute(sql, params).fetchall()]


def _gated(f: _File, ids: Sequence[int]) -> list[int]:
    """The ids of ``f`` its user gate keeps, in order. The gate is id lists answered once per statement from indexes, so no
    article row is read here; that a row still exists is :func:`_lengths`' (its index row) and, for the page, the caller's
    (its rows are loaded, and a short load gives the page up)."""
    from src.database import global_rank as gr

    where = f.gate.replace("article_fts.rowid", "value")
    out: list[int] = []
    ids = list(ids)
    for at in range(0, len(ids), gr._CHUNK):
        out.extend(_ids(f.reads, f"SELECT value FROM json_each(:ids) WHERE 1{where}",  # nosec B608 # the module gate fragment
                        {"ids": gr._ids_json(ids[at : at + gr._CHUNK])}))
    return sorted(out)


def _segments(reads: Any) -> int:
    """The segment count the index's structure record holds (``fts5StructureDecode``: a 4-byte cookie, the version-2 marker
    if any, then the level and segment counts as varints). An index with rows has at least one."""
    from src.database import global_rank as gr

    row = reads.execute("SELECT block FROM article_fts_data WHERE id = 10", {}).fetchone()
    blob = bytes(row[0] or b"") if row is not None else b""
    i = 4 + (len(_STRUCTURE_V2) if blob[4:8] == _STRUCTURE_V2 else 0)
    if len(blob) <= i:
        return 0
    # FTS5 reads both counts as 32-bit varints (``fts5GetVarint32``: the low 31 bits), so read them the same way: a count
    # that is large in 64 bits and zero to FTS5 must not pass here as "has segments".
    levels, i = gr._varint(blob, i)
    segments, _i = gr._varint(blob, i)
    levels, segments = levels & 0x7FFFFFFF, segments & 0x7FFFFFFF
    if levels > _MAX_SEGMENTS or segments > _MAX_SEGMENTS:
        return 0  # no index's: refused as if empty of segments
    return segments


def _gone(f: _File, plan: Any, ids: set[int]) -> None:
    """Rows with no size are left out only if no phrase of the query matches them any more (deleted since): a row one still
    matches without a size is a damaged index, never left out of a page that says exact. (Defensive where FTS5 ranked the
    rows itself, since its ranking reads their sizes; it is what catches a row the lists or the change log name.)"""
    from src.database import global_rank as gr

    if not ids:
        return
    listed = gr._ids_json(sorted(ids))
    for match in dict.fromkeys(p.match for p in plan.phrases if f.hits.get(p.index) != 0):  # once each; none matching nothing
        if f.reads.execute(_GONE, {"q": match, "ids": listed}).fetchone() is not None:
            raise _No("bad_list")


#: Whether ids still match a phrase: the phrase's matches streamed once, each looked up in the ids (a small list), about
#: the cost of the count the page already took and in constant memory, stopping at the first. Never a seek per id (the
#: ``+`` keeps the ids from FTS5): its cost is ids times segments, or ids times the word's list where a file leaves out its
#: doclist index, and a file can be forged to make either large.
_GONE = "SELECT 1 FROM article_fts WHERE article_fts MATCH :q AND +rowid IN (SELECT value FROM json_each(:ids)) LIMIT 1"


def _lengths(f: _File, ids: Sequence[int]) -> dict[int, int]:
    from src.database import global_rank as gr

    out: dict[int, int] = {}
    ids = list(ids)
    for at in range(0, len(ids), gr._CHUNK):
        # Type and length in SQL first, the value only when it is bytes of a size an index writes (length() of a blob reads
        # no content): a number or text there would make bytes(n) build n bytes, a long blob would be fetched whole.
        for rid, kind, size, sz in f.reads.execute(
            "SELECT id, typeof(sz), CASE WHEN typeof(sz) = 'blob' THEN length(sz) END,"
            " CASE WHEN typeof(sz) = 'blob' AND length(sz) <= :m THEN sz END"
            " FROM article_fts_docsize WHERE id IN (SELECT value FROM json_each(:ids))",
            {"m": _MAX_SIZE_BLOB, "ids": gr._ids_json(ids[at : at + gr._CHUNK])},
        ):
            if str(kind) not in ("blob", "null") or int(size or 0) > _MAX_SIZE_BLOB:
                raise _No("bad_list")
            blob = bytes(sz or b"")
            d = sum(gr._varints(blob))
            if d > MAX_ROW_TOKENS:
                raise _No("bad_list")  # a size no article has (FTS5 reads only 31 bits of it): never scored here
            out[int(rid)] = d
    return out


def _meta(reads: Any, terms: Sequence[str]) -> dict[str, tuple]:
    from src.database import fts_top

    return {str(r[0]): tuple(r) for r in reads.execute(
        f"SELECT term, wt, wb, rows, tokens, hits, watermark, change_seq, bound, depth, n, rowid FROM {fts_top.WORDS}"  # noqa: S608  # nosec B608 # a module constant
        " WHERE term IN (SELECT value FROM json_each(:t))", {"t": fts_top._json(terms)}).fetchall()}


def _held(reads: Any, terms: Sequence[str]) -> dict[str, int]:
    from src.database import fts_top

    got = {str(r[0]): int(r[1]) for r in reads.execute(
        f"SELECT term, count(*) FROM {fts_top.TOP} WHERE term IN (SELECT value FROM json_each(:t)) GROUP BY term",  # noqa: S608  # nosec B608 # a module constant
        {"t": fts_top._json(terms)}).fetchall()}
    return {t: got.get(t, 0) for t in terms}  # a list whose rows were all deleted holds 0, as its n says


def _has_lists(reads: Any) -> bool:
    from src.database import fts_top

    have = {str(r[0]) for r in reads.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger') AND name IN (SELECT value FROM json_each(:n))",
        {"n": fts_top._json([*fts_top.TABLES, *fts_top.TRIGGERS, "article_fts_ai", "article_fts_ad", "article_fts_au"])},
    ).fetchall()}
    # Every table, the lists' three triggers and the index's own three: without them a rewrite or delete would go unseen.
    return len(have) == len(fts_top.TABLES) + len(fts_top.TRIGGERS) + 3


def _state(reads: Any) -> tuple:
    from src.database import fts_top

    row = reads.execute(f"SELECT gen, tok, watermark FROM {fts_top.STATE} WHERE k = 1", {}).fetchone()  # noqa: S608  # nosec B608 # a module constant
    return tuple(row) if row else ()


def _ranked(f: _File, plan: Any, k: int, weights: tuple[float, float], leaving: list[int] | None,
            above: int | None) -> list[tuple[int, float]]:
    """The best ``k + 1`` rows of the query in ``f`` (all of them, or those above ``above``) by FTS5's own ranking in that
    file, through its user gate: ``(id, bm25)``."""
    from src.database import fts

    extra, params = ("", {}) if above is None else ("article_fts.rowid > :oo_top_w", {"oo_top_w": int(above)})
    sql, bound = fts._ranked_sql(plan.match, extra, params, weights=weights, exclude_quarantined=True, limit=k + 1,
                                 with_score=True, leaving=leaving)
    if _one_phrase(plan) is None:
        return [(int(r[0]), float(r[1])) for r in f.reads.execute(sql, bound).fetchall()]
    # One phrase: each column's own score as well (measured at 1M, on an encrypted 333k part: no time added), from which
    # the row's counts follow (:func:`_counts_from_scores`) without reading the candidates again.
    cols = ", bm25(article_fts, :wt, :wb), bm25(article_fts, 1.0, 0.0), bm25(article_fts, 0.0, 1.0) FROM"
    if sql.count(", bm25(article_fts, :wt, :wb) FROM") != 1:
        raise _No("sql")  # not the statement this reads: ranked as before
    rows = f.reads.execute(sql.replace(", bm25(article_fts, :wt, :wb) FROM", cols), bound).fetchall()
    for r in rows:
        f.scored[int(r[0])] = (float(r[1]), float(r[2]), float(r[3]))
    return [(int(r[0]), float(r[1])) for r in rows]


def _one_phrase(plan: Any) -> Any:
    """The query's only phrase when the query is that phrase alone (its score is that phrase's), else None."""
    if len(plan.phrases) == 1 and plan.phrases[0].match == plan.match:
        return plan.phrases[0]
    return None


def _counts_from_scores(f: _File, plan: Any, weights: tuple[float, float]) -> None:
    """Counts for the ranked rows of a one-phrase query, from the per-column scores read with their ranking (the same
    inversion ``global_rank._stream_counts`` makes), each kept only when the counts give back the row's weighted score in
    this file; any other stays unread and is read as before."""
    from src.database import global_rank as gr

    p = _one_phrase(plan)
    if p is None or not f.scored or not f.hits.get(p.index):
        return
    local_idf = gr.idf(f.totals.rows, f.hits[p.index])
    avgdl = f.totals.tokens / f.totals.rows
    for i in sorted(f.unread & set(f.scored)):
        d = f.lengths.get(i)
        if d is None:
            continue
        s, s_t, s_b = f.scored[i]
        try:
            t_n = gr._count_from(s_t, local_idf, float(d), avgdl)
            b_n = gr._count_from(s_b, local_idf, float(d), avgdl)
        except ArithmeticError:
            continue
        if t_n < 0 or b_n < 0 or t_n + b_n > d:
            continue  # no count of this row: read again below
        _charge(t_n + b_n)
        a = gr._freq(t_n, b_n, weights)
        again = -local_idf * ((a * (gr.K1 + 1.0)) / (a + gr.K1 * (1 - gr.B + gr.B * d / avgdl))) if a > 0 else 0.0
        if a <= 0 or abs(again - s) > 1e-12 * max(1e-300, abs(s)):
            continue  # not this file's score: read as before
        f.counts[p.index][i] = (t_n, b_n)
        f.unread.discard(i)


def _take_region(f: _File, ranked: list[tuple[int, float]], k: int) -> None:
    """The best ``k`` of a ranked region become candidates (read before they rank); the next one's score bounds the rest."""
    for i, _s in ranked[:k]:
        f.unread.add(i)
    if len(ranked) > k:
        f.region = max(f.region, -ranked[k][1])


def _prepare(label: int, reads: Any, gate: str, leaving: list[int] | None, plan: Any, k: int,
             weights: tuple[float, float], tok: str) -> _File | None:
    """One file's statistics, candidates and bounds (module text); None for a file whose index is empty. Raises :class:`_No`
    when the page cannot be proved."""
    from src.database import fts_top
    from src.database import global_rank as gr

    # The averages (1) and structure (10) records, checked in SQL before either is fetched: bytes, of a length an index writes
    # (length() is taken of a blob only, which reads no content; any other type is refused).
    for rid, kind, size in reads.execute(
            "SELECT id, typeof(block), CASE WHEN typeof(block) = 'blob' THEN length(block) END FROM article_fts_data"
            " WHERE id IN (1, 10)", {}).fetchall():
        if str(kind) not in ("blob", "null") or int(size or 0) > (_MAX_AVERAGES_BLOB if int(rid) == 1 else _MAX_STRUCTURE_BLOB):
            raise _No("bad_list")
    totals = gr.file_totals(reads)
    if totals is None:
        # No statistics. Empty only if it holds no article, no row has a size, nothing here matches the query and, when no
        # segment is listed, no index page besides those two records (deleting every row leaves its segments listed): a
        # file whose statistics are damaged is never left out of a page that says exact, since its articles still count.
        has_articles = reads.execute("SELECT 1 FROM articles LIMIT 1", {}).fetchone() is not None
        if has_articles and label == 0:
            # The main file's index not built yet, a rebuild interrupted, or its averages record unreadable: it falls back,
            # not counted as a damaged list.
            raise _No("unindexed")
        if has_articles or reads.execute(
                "SELECT 1 FROM article_fts_docsize LIMIT 1", {}).fetchone() is not None or (
                _segments(reads) < 1
                and reads.execute("SELECT 1 FROM article_fts_data WHERE id NOT IN (1, 10) LIMIT 1", {}).fetchone() is not None
        ) or any(
                reads.execute("SELECT 1 FROM article_fts WHERE article_fts MATCH :q LIMIT 1", {"q": p.match}).fetchone()
                for p in plan.phrases):
            raise _No("bad_list")
        return None
    if _segments(reads) < 1 and (totals.tokens > 0 or reads.execute(
            "SELECT 1 FROM article_fts_data WHERE id NOT IN (1, 10) LIMIT 1", {}).fetchone() or reads.execute(
            "SELECT 1 FROM article_fts_docsize WHERE typeof(sz) <> 'blob' OR length(sz) > :m OR length(sz) < 2"
            " OR sz <> zeroblob(length(sz)) LIMIT 1", {"m": _MAX_SIZE_BLOB}).fetchone()):
        # Words but no segment: MATCH would find nothing here, and the file would drop out of the page. Only an index whose
        # rows all hold no word writes no segment: its averages say no token, it holds no index page besides those two
        # records, and every row's size is zero (all three are read, so damage to any one or two of them does not let a
        # file with words through as empty; a file forged empty in all of them is index damage FTS5 does not report).
        raise _No("bad_list")
    if gr._tokenizer_of(reads) != tok:
        raise _No("tokenizer")  # other terms: the library's statistics would add up words that differ

    def key() -> Any:
        t = gr.file_totals(reads)
        return None if t is None else t.key

    terms = sorted(set(plan.terms.values()))
    meta = _meta(reads, terms) if _has_lists(reads) else {}
    state = _state(reads) if meta else ()
    if not all(_sane(m) for m in meta.values()):
        raise _No("bad_list")  # a value no build writes (the tables are not STRICT): the lists are not trusted
    usable = (len(meta) == len(terms) and state[1:2] == (tok,)
              and all(float(m[1]) == weights[0] and float(m[2]) == weights[1] and int(m[9]) >= k for m in meta.values()))
    f = _File(label, reads, gate, totals, {}, {p.index: {} for p in plan.phrases}, {})
    # Read again at the end: the page stands only when the index (its totals key moves with any write to it) and, when used,
    # the lists (the same build, rows and state) are what they were here.
    f.checks.append(key)
    f.start.append(totals.key)
    counted: dict[str, int] = {}  # a phrase repeated in the query is counted once
    for p in plan.phrases:
        if p.match not in counted:
            counted[p.match] = int(reads.execute(
                "SELECT count(*) FROM (SELECT rowid FROM article_fts WHERE article_fts MATCH :q)", {"q": p.match}).fetchone()[0] or 0)
    f.hits = {p.index: counted[p.match] for p in plan.phrases}
    if totals.tokens < max(f.hits.values(), default=0):
        raise _No("bad_list")  # fewer tokens than rows holding a word of the query: averages no index writes
    if not any(f.hits.values()):
        return f  # no row of the query: its statistics count, nothing else
    if not usable:
        if sum(f.hits.values()) >= (fts_top.min_articles() if label == 0 else max(fts_top.min_articles(), part_min())):
            raise _No("no_list")  # too many matches to rank here: the search ranks them as before
        _take_region(f, _ranked(f, plan, k, weights, leaving, None), k)
        f.unread = set(_gated(f, sorted(f.unread)))
        f.lengths = _lengths(f, sorted(f.unread))
        _gone(f, plan, f.unread - set(f.lengths))
        f.unread &= set(f.lengths)  # an index row gone since the ranking: nothing to rank
        _counts_from_scores(f, plan, weights)
        return f
    f.checks.append(lambda: (_meta(reads, terms), _held(reads, terms), _state(reads)))
    f.start.append((meta, {t: int(meta[t][10]) for t in terms}, state))
    watermark = min(int(m[6]) for m in meta.values())
    since = min(int(m[7]) for m in meta.values())
    changed = set(_ids(reads, f"SELECT DISTINCT article_id FROM {fts_top.CHANGES} WHERE seq > :s LIMIT :n",  # noqa: S608  # nosec B608 # a module constant
                       {"s": since, "n": fts_top.MAX_CHANGED + 1}))
    if len(changed) > fts_top.MAX_CHANGED:
        raise _No("stale")
    by_term = {t: [p.index for p in plan.phrases if plan.terms[p.index] == t] for t in terms}
    listed_len: dict[int, int] = {}
    most = sum(int(meta[t][10]) for t in terms)  # a list holds at most its n rows (fewer once rows are deleted)
    rows = reads.execute(
        f"SELECT term, article_id, title_n, body_n, len FROM {fts_top.TOP} WHERE term IN (SELECT value FROM json_each(:t))"  # noqa: S608  # nosec B608 # a module constant
        " LIMIT :n", {"t": fts_top._json(terms), "n": most + 1},
    ).fetchall()
    if len(rows) > most:
        raise _No("bad_list")  # more rows than the lists say: no build's
    for term, aid, tn, bn, d in rows:
        row = _listed_row(aid, tn, bn, d)
        if row is None:
            raise _No("bad_list")  # a listed count no build writes: never trusted
        aid, tn, bn, d = row
        if aid in changed or aid > watermark:
            continue
        if listed_len.setdefault(aid, d) != d:
            raise _No("bad_list")  # two lists give one row two lengths: no build's
        for pi in by_term[str(term)]:
            f.counts[pi][aid] = (tn, bn)
    for p in plan.phrases:
        m = meta[plan.terms[p.index]]
        f.listed[p.index] = (float(m[8]), gr.idf(int(m[3]), int(m[5])), float(m[4]) / float(m[3]))
    _take_region(f, _ranked(f, plan, k, weights, leaving, watermark), k)
    f.unread |= {i for i in changed if i <= watermark}
    keep = _gated(f, sorted(set(listed_len) | f.unread))
    f.lengths = _lengths(f, keep)
    missing = set(keep) - set(f.lengths)
    if missing - f.unread:
        # A listed row with no size the change log does not name. Deleting an article deletes its list rows and its
        # change-log entries in the same transaction (row 1106), so no build or write leaves one; a delete since this
        # page began moved the index, and the page is read again. Either way it is answered here, before any MATCH over
        # the listed ids (the length check below would refuse it too, after).
        raise _No("moved" if [c() for c in f.checks] != f.start else "bad_list")
    _gone(f, plan, missing)
    for aid in keep:
        if aid in listed_len and aid not in f.unread and f.lengths.get(aid) != listed_len[aid]:
            raise _No("length_moved")  # a rewrite no trigger saw: never trusted
    kept = set(f.lengths)
    f.unread &= kept
    for pi in f.counts:  # a row the gate leaves out, a row gone, or one read again below, keeps no listed count
        f.counts[pi] = {i: c for i, c in f.counts[pi].items() if i in kept and i not in f.unread}
    _counts_from_scores(f, plan, weights)
    f.partial = {i for i in kept - f.unread if sum(1 for pi in f.counts if i in f.counts[pi]) < len(plan.phrases)}
    return f


#: A stored value no build writes: text in a column that is not STRICT, an infinity made an integer, a truncated varint,
#: a zero where a count divides.
_BAD_VALUE = (TypeError, ValueError, IndexError, ArithmeticError)


def _sane(m: Any) -> bool:
    """A list's meta row as a build writes it: numbers, finite, of the right sign, no deeper than a build lists (a forged or
    damaged value would lower the bound and pass a page as exact, fail the search where it should fall back, or hold the
    page on a list longer than any build's; lists built under a larger ``fts_top.DEPTH`` fall back until rebuilt). Every
    value read later is parsed here."""
    from src.database import fts_top

    try:
        wt, wb, tokens, bound = float(m[1]), float(m[2]), float(m[4]), float(m[8])
        rows, hits, watermark, since, depth, n = int(m[3]), int(m[5]), int(m[6]), int(m[7]), int(m[9]), int(m[10])
    except _BAD_VALUE:
        return False
    return (all(math.isfinite(v) for v in (wt, wb, tokens, bound)) and rows > 0 and tokens > 0 and 0 < hits <= rows
            and tokens >= hits and bound >= 0 and 0 < depth <= fts_top.DEPTH and 0 <= n <= depth + 1 and watermark >= 0 and since >= 0)


def _listed_row(aid: Any, tn: Any, bn: Any, d: Any) -> tuple[int, int, int, int] | None:
    """A listed row's id, title and body counts and length as numbers a build writes (none negative), else None."""
    try:
        row = (int(aid), int(tn), int(bn), int(d))
    except _BAD_VALUE:
        return None
    aid, tn, bn, d = row
    # A word appears at most once per token: a larger count is no build's, and the score loop runs once per counted word.
    return row if min(row) >= 0 and tn + bn <= d <= MAX_ROW_TOKENS else None


def _owner_ranges(seg_set: Any) -> list[tuple[int, int]]:
    return [(int(s.id_lo), int(s.id_hi)) for s in seg_set.segments if getattr(s, "seg_no", 0) >= 1]


def _part_gate(session: Any) -> tuple[list[int], str]:
    """The sources whose delete is open (read from the main file, as ``segment_search.search_everywhere`` reads them) and the
    user gate a part answers with them, written as integers (a part has no ``derived_meta``)."""
    from src.analytics.quarantine_scope import deleting_sources_select
    from src.database import fts

    leaving = sorted({int(i) for (i,) in session.execute(deleting_sources_select()) if i is not None})
    ids = ",".join(str(int(i)) for i in leaving)  # integers only, never text
    return leaving, fts._QUARANTINE_GATE + (
        f" AND article_fts.rowid NOT IN (SELECT id FROM articles WHERE source_id IN ({ids}))" if ids else "")  # nosec B608 # integers only


def parts_page(session: Any, seg_set: Any, plan: Any, k: int, *, weights: tuple[float, float] | None = None,
               check_bound: bool = True, outcome: list | None = None,
               watch: Any = None) -> tuple[list[int], dict[int, int]] | None:
    """The first ``k`` ids of the ranking one file holding the whole library would give for ``plan`` (main file and every
    part of ``seg_set``), and the part of each id that is in a part; None when that cannot be proved (module text)."""
    from src.database import fts, fts_top
    from src.database import global_rank as gr

    def no(reason: str) -> Any:
        fts_top._count("parts_" + reason)
        if outcome is not None:
            outcome.append(fts_top.Outcome(False, reason))
        return None

    if k <= 0:
        return no("empty")
    if plan.prefixes or any(fts_top.is_prefix(t) for t in plan.terms.values()):
        # Parts have no prefix lists (build_part_lists), and a prefix standing for one word in one file may stand for
        # several in another: ranked as before.
        return no("prefix")
    wt, wb = weights if weights is not None else fts._bm25_weights()
    leaving, part_gate = _part_gate(session)
    _SPENT.n = 0  # this page's scoring steps (PAGE_WORDS), on this thread
    main_reads = gr._SessionReads(session)
    tok = gr._tokenizer_of(main_reads)
    ranges = _owner_ranges(seg_set)
    with contextlib.ExitStack() as stack:
        try:
            got = _prepare(0, main_reads, fts._user_gate(), None, plan, k, (wt, wb), tok)
            if got is not None and any(lo <= i <= hi for i in got.lengths for lo, hi in ranges):
                raise _No("overlap")  # a part's number in the main file: the part's row is the one listed (segment_search)
            files = ([got] if got is not None else []) + _prepare_parts(stack, seg_set, part_gate, leaving, plan, k, (wt, wb), tok, watch)
            with gr.scoring_budget():
                return _rank(files, plan, k, (wt, wb), check_bound, no, outcome, watch)
        except _No as exc:
            return no(exc.reason)
        except gr.TextMoved:
            return no("length_moved")
        except _BAD_VALUE as exc:
            # A file's index statistics, change log or lists hold a value no build writes (the tables are not STRICT): the
            # search ranks as before, as segment_search.fan_out does for a part it cannot read. It only ever falls back, never
            # a page; a bug of these classes would fall back too, so its class is logged.
            _LOG.warning("search top lists over parts: a stored value could not be used (%s)", type(exc).__name__)
            return no("bad_value")


def _prepare_parts(stack: contextlib.ExitStack, seg_set: Any, gate: str, leaving: list[int], plan: Any, k: int,
                   weights: tuple[float, float], tok: str, watch: Any = None) -> list[_File]:
    """Each part's :func:`_prepare`, its connection borrowed until ``stack`` closes (the page's end), so no close or
    rollover takes it while the page reads it again; under ``watch`` (the request's deadline and memory stop, as
    ``segment_search.fan_out`` arms it) while it is lent."""
    out: list[_File] = []
    for seg in sorted(seg_set.segments, key=lambda s: s.seg_no):
        if seg.seg_no < 1:
            continue
        con = stack.enter_context(seg_set.borrow(seg.seg_no))
        if con is None:
            raise _No("part_not_open")  # the search says which parts it could not read; this page cannot
        _arm(stack, con, watch)
        got = _prepare(seg.seg_no, con, gate, leaving, plan, k, weights, tok)
        if got is None:
            continue
        out.append(got)
    return out


def _arm(stack: contextlib.ExitStack, con: Any, watch: Any) -> None:
    """The request's deadline and memory stop on a borrowed part connection, taken off when ``stack`` closes."""
    if watch is None:
        return
    from src.database.segment_search import PROGRESS_STEPS

    con.set_progress_handler(watch.check, PROGRESS_STEPS)
    stack.callback(_disarm, con)


def _disarm(con: Any) -> None:
    with contextlib.suppress(Exception):
        con.set_progress_handler(None, 0)


def lifted_bound(b: float, idf_then: float, avgdl_then: float, idf_now: float, avgdl_now: float) -> float:
    """A list's bound ``b`` (no unlisted row scored more for its word, with the build's idf and average length) lifted to
    the library's statistics. The term is idf * a(K1+1)/(a + K1(1 - B + B d/avgdl)): its idf part scales by
    ``idf_now/idf_then``, and a longer average length raises it by at most ``avgdl_now/avgdl_then`` (a shorter one only
    lowers it)."""
    return idf_now * (b / idf_then) * max(1.0, avgdl_now / avgdl_then)


def _rank(files: list[_File], plan: Any, k: int, weights: tuple[float, float], check_bound: bool,
          no: Callable[[str], Any], outcome: list | None, watch: Any = None) -> tuple[list[int], dict[int, int]] | None:
    from src.database import fts_top
    from src.database import global_rank as gr

    if not files:
        return no("short")
    rows = sum(f.totals.rows for f in files)
    avgdl = float(sum(f.totals.tokens for f in files)) / float(rows)
    # The library's statistics: what one file holding every row would have (global_rank.shared_stats).
    shared = gr.Shared(rows=rows, avgdl=avgdl, idf={p.index: gr.idf(rows, sum(f.hits.get(p.index, 0) for f in files))
                                                    for p in plan.phrases})
    positive = [p.index for p in plan.phrases]

    def phrase_bound(f: _File, pi: int) -> float:
        b, idf_then, avgdl_then = f.listed[pi]
        return lifted_bound(b, idf_then, avgdl_then, shared.idf[pi], avgdl)

    def factor(f: _File) -> float:
        file_avgdl = f.totals.tokens / f.totals.rows
        ratios = [shared.idf[pi] / gr.idf(f.totals.rows, f.hits[pi]) for pi in positive if f.hits.get(pi)]
        if not ratios:
            raise _No("moved")  # cannot happen (a ranked region implies a counted phrase): read again rather than divide by nothing
        return max(1.0, avgdl / file_avgdl) * max(ratios)

    unseen = 0.0
    for f in files:
        if f.listed:
            unseen = max(unseen, sum(phrase_bound(f, pi) for pi in positive))
        if f.region > 0.0:
            unseen = max(unseen, f.region * factor(f))
    if not math.isfinite(unseen):
        raise _No("bad_list")  # an infinite bound would make any page fail; the inputs are checked finite before this
    scores: dict[int, float] = {}
    upper: dict[int, float] = {}
    owner: dict[int, _File] = {}

    def score(f: _File, ids: list[int]) -> None:
        _charge(sum(sum(f.counts[pi][i]) for i in ids for pi in f.counts if i in f.counts[pi]))
        fc = gr.FileCounts(f.totals, f.hits, f.lengths, f.counts)
        for i, s in gr.score_rows(plan.tree, plan.phrases, fc, shared, weights, ids).items():
            if s < 0.0:
                scores[i] = s

    def term(f: _File, pi: int, i: int) -> float:
        t_n, b_n = f.counts[pi][i]
        _charge(t_n + b_n)
        a = gr._freq(t_n, b_n, weights)
        return shared.idf[pi] * ((a * (gr.K1 + 1.0)) / (a + gr.K1 * (1 - gr.B + gr.B * f.lengths[i] / avgdl)))

    for f in files:
        full = []
        for i in f.lengths:
            if i in owner:
                return no("overlap")
            owner[i] = f
            if i in f.unread:
                upper[i] = float("inf")
            elif i in f.partial:
                upper[i] = sum(term(f, pi, i) if i in f.counts[pi] else phrase_bound(f, pi) for pi in positive)
            else:
                full.append(i)
        score(f, full)
    reads_done = 0
    while True:
        order = gr._tie_sorted(scores)
        kth = min(-scores[i] for i in order[:k]) if len(order) >= k else None
        pending = sorted(upper.items(), key=lambda x: -x[1])
        if not pending or (kth is not None and kth > pending[0][1] * (1 + fts_top.MARGIN) + 1e-300):
            break
        batch = [i for i, _u in pending[:64]]
        reads_done += len(batch)  # every row read again, unread and partial alike
        if reads_done > fts_top.MAX_READS:
            return no("too_many_reads")
        for f in {id(owner[i]): owner[i] for i in batch}.values():
            mine = [i for i in batch if owner[i] is f]
            lens, got = gr._read_candidates(f.reads, plan.phrases, mine, f.totals, {p.match: f.hits.get(p.index, 0) for p in plan.phrases},
                                            go_on=None if watch is None else (lambda: gr._watched(watch)))
            for i in mine:  # the score loop runs once per counted word: a size or count no article has is never scored
                d = lens.get(i, f.lengths.get(i, 0))
                if d > MAX_ROW_TOKENS or any(sum(got.get(p.match, {}).get(i, (0, 0))) > d for p in plan.phrases):
                    raise _No("bad_list")
            for p in plan.phrases:
                for i in mine:
                    if i in got.get(p.match, {}):
                        f.counts[p.index][i] = got[p.match][i]
                    else:
                        f.counts[p.index].pop(i, None)
            for i in mine:
                f.lengths[i] = lens.get(i, f.lengths.get(i, 0))
                del upper[i]
            score(f, [i for i in mine if any(i in f.counts[pi] for pi in f.counts)])
    order = gr._tie_sorted(scores)
    if len(order) < k:
        return no("short")
    page = order[:k]
    kth = min(-scores[i] for i in page)
    if check_bound and not kth > unseen * (1 + fts_top.MARGIN):
        return no("bound")
    for f in files:
        if [c() for c in f.checks] != f.start:
            return no("moved")
    fts_top._count("parts_used")
    if outcome is not None:
        outcome.append(fts_top.Outcome(True, "used"))
    return page, {i: owner[i].label for i in page if owner[i].label}


def top_page_over_parts(session: Any, seg_set: Any, query: str, k: int, *, cap: int, expand: Any = None,
                        near_default: int | None = None, exact: bool = False) -> tuple[list[int], dict[int, int]] | None:
    """The user list's first ``k`` relevance-ordered ids for ``query`` over the main file and every part, and the part of
    each id read from one; None (the search runs as before) unless the lists prove the page, the query is of plain words
    with no prefix, field or exact-phrase condition, and more than ``cap`` articles of the library pass the
    user gate (so the list's total is the cap and says so, R864, as :func:`fts_top._top_page`). A database error in the
    lists is never the search's: None."""
    from src.database import fts, fts_top

    if not fts_top.enabled() or k <= 0 or k > fts_top.DEPTH or k > cap:
        return None
    match, neg, extra, _params, has = fts._grammar_sql(
        query, expand=expand, near_default=fts.NEAR_DEFAULT if near_default is None else near_default, exact=exact,
        outer="article_fts.rowid",
    )
    if not has or match is None or neg or extra:
        return None
    from src.database.maintenance import other_connection_watch

    watch = other_connection_watch(session)  # the request's deadline and memory stop, on the parts' statements too
    try:
        plan = fts_top.plan_of(session, match)
        if plan is None or plan.prefixes or any(fts_top.is_prefix(t) for t in plan.terms.values()):
            return None  # parts have no prefix lists: ranked as before
        if len(plan.phrases) > MAX_PHRASES:
            return None  # every phrase costs a count and a list read in every file: ranked as before
        if not _capped_over_parts(session, seg_set, plan, cap, watch):
            return None  # the list's total is a real count: the search answers it as before
        outcome: list = []
        got = parts_page(session, seg_set, plan, k, outcome=outcome, watch=watch)
        for _ in range(2):  # a file's index moved during the read (a collector write): read again
            if got is not None or not outcome or outcome[-1].reason != "moved":
                break
            # No rollback here or on success: each statement already reads the latest commit (pysqlite starts no
            # transaction for a read), and a rollback would end a transaction the caller may still hold open.
            got = parts_page(session, seg_set, plan, k, outcome=outcome, watch=watch)
        return got
    except _DRIVER_ERRORS as exc:
        # Either driver's error (sqlcipher3's shares no base with sqlite3's), an interrupt from a close: the search ranks
        # as before, as segment_search.fan_out does for a part it cannot read. Any other error is a bug, and raised.
        if watch is not None and (watch.stopped is not None or watch.check()):
            # The request's deadline or memory stop, on a part (the watch stopped it) or on the session's own statement
            # (its handler did; check() reads the same clock and floor): the caller's to handle, never a fallback after it.
            # A memory stop whose reading has recovered by now falls back; the fallback runs under the same handler.
            watch.raise_if_stopped()
        fts_top._count("parts_error")
        from src.monitoring.engine_text import engine_text

        _LOG.warning("search top lists over parts not read: %s", engine_text(exc))
        if getattr(exc, "connection_invalidated", False):
            session.rollback()  # a lost connection: the session cannot go on until its transaction is ended
        return None


def _count_part(seg_set: Any, seg_no: int, one: Callable[[Any, str], int], gate: str, watch: Any) -> int | None:
    """``one`` on part ``seg_no`` under ``watch``; None when the part is not open (no count)."""
    with contextlib.ExitStack() as stack:
        con = stack.enter_context(seg_set.borrow(seg_no))
        if con is None:
            return None
        _arm(stack, con, watch)
        return one(con, gate)


def _capped_over_parts(session: Any, seg_set: Any, plan: Any, cap: int, watch: Any = None) -> bool:
    """More than ``cap`` articles of the whole library hold the query and pass the user gate (counted per file, each up to
    the cap)."""
    from src.database import fts
    from src.database import global_rank as gr

    _leaving, part_gate = _part_gate(session)

    def one(reads: Any, gate: str) -> int:
        return int(reads.execute("SELECT count(*) FROM (SELECT rowid FROM article_fts WHERE article_fts MATCH :q" + gate  # nosec B608 # the module gate fragment
                                 + " LIMIT :lim)", {"q": plan.match, "lim": cap + 1}).fetchone()[0] or 0)

    n = one(gr._SessionReads(session), fts._user_gate())
    for seg in seg_set.segments:
        if n > cap:
            break
        if seg.seg_no < 1:
            continue
        got = _count_part(seg_set, seg.seg_no, one, part_gate, watch)
        if got is None:
            return False
        n += got
    return n > cap
