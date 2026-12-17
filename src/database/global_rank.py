"""One relevance order over the shared file and every corpus segment (R1047, docket row 1089).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY THIS EXISTS. FTS5's ``bm25()`` scores a row with its own file's statistics: the row count, the average row length and,
per phrase, how many rows hold it. A library stored in several files therefore ranks each file's matches with different
weights, and the merged order can differ from the order one file holding every article would give (R1045). This module
scores the candidates again with the statistics of the WHOLE library, summed over the files, using FTS5's own formula
(``ext/fts5/fts5_aux.c``, ``fts5Bm25Function``) in the same operations and the same order, so a score here is the score the
one file would give: bit for bit where SQLite is built without fused multiply-add, to about the 16th digit where it is
(macOS on arm64). Two scores within :data:`TIE` of each other are one tie, listed by article number, so a page is the same
on every computer.

HOW A ROW'S SCORE IS REBUILT. bm25 needs, per row and per query phrase, the phrase's weighted frequency; FTS5 offers no SQL
function that returns it. Each file therefore runs each phrase alone (with its column filter, ``^`` and ``*``) once over its
rows, selecting ``bm25(article_fts, 1, 0)`` and ``bm25(article_fts, 0, 1)``: with one column weighted 1 and the other 0 the
score is a function of that column's instance count alone, which is inverted and rounded to the integer it is, and the
number of rows returned is the phrase's row count. The row's length is read from ``article_fts_docsize`` and the file's row and token totals from its averages record (rowid 1
of ``article_fts_data``), the values FTS5 itself reads. Which phrases count for a row follows FTS5's rule for a full-detail
index: a phrase's instances count when every node above it matches the row (an AND when all its children do, an OR when
one does, a NOT when its left side does and its right side does not), so the right side of a NOT never counts.

WHAT IS NOT COVERED IS SAID. A ``NEAR`` group counts only the instances that sit near each other, which a phrase run alone
cannot tell; a query holding one (a typed ``NEAR``, or Chinese and Japanese text, which the index meets as a NEAR of its
words) is left in each file's own order, and the list keeps the R1045 sentence.

EXACT BY CONSTRUCTION, NOT BY SAMPLE. Each file's best ``K`` candidates are re-scored, ``K = max(200, offset + limit)``. A
candidate further down a file cannot beat the page when an upper bound on its shared-weights score is below the page's last
score: its own file's score is no better than the first candidate not re-scored, and the shared score of any row is at most
its own file's score times ``max(1, shared avgdl / file avgdl) * max over phrases of (shared IDF / file IDF)`` (each phrase's
term grows by at most the IDF ratio, and by at most the length ratio, since ``f / (f + k(1 - b + b D / avgdl))`` changes by at
most that factor when ``avgdl`` does). When the bound does not hold, every candidate of that file is re-scored. Ties
(scores within :data:`TIE`) fall to the lower id first. One file's ranked query (``fts._ranked_sql``) does the same for
equal scores; for two scores that differ only past the 13th digit it keeps their score order, so there (and only there) the
two lists can differ. "Exact" below means exact up to such ties.

NOTHING IS WRITTEN. Every statement here is a read; no temp table is made (so no temp file can spill beside an encrypted
corpus, R825). A file whose statistics cannot be read leaves the order as it was, and the sentence stays.
"""

from __future__ import annotations

import logging
import math
import re
import threading
from array import array
from bisect import bisect_left
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

_LOG = logging.getLogger(__name__)

#: FTS5's constants (``fts5Bm25Function``).
K1 = 1.2
B = 0.75
#: The re-scored depth below the page (R1047): ``max(MIN_DEPTH, offset + limit)``.
MIN_DEPTH = 200
#: Rows per ``rowid IN`` statement (json_each, one bound parameter).
_CHUNK = 5_000

# --------------------------------------------------------------------------- #
# The compiled MATCH as a tree (the grammar ``fts._render`` writes, nothing more)
# --------------------------------------------------------------------------- #

_TOKEN = re.compile(r'\s*(?:(")((?:[^"]|"")*)"(\*?)|(\()|(\))|(\^)|(NEAR\()|([A-Za-z_][A-Za-z0-9_]*)\s*(:)|(AND|OR|NOT)\b)')


class NotCovered(ValueError):
    """The query holds a form whose per-phrase frequency a phrase run alone cannot give (a NEAR group)."""


@dataclass(frozen=True)
class Phrase:
    """One query phrase as FTS5 numbers them: its own MATCH (the phrase with its column filter, ``^`` and ``*``)."""

    index: int
    match: str


@dataclass
class _Node:
    kind: str  # "phrase", "and", "or", "not"
    children: list[_Node]
    phrase: int = -1  # the phrase number for kind "phrase"


def _tokens(match: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    pos = 0
    text = match.strip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if m is None or m.end() == pos:
            raise NotCovered("unrecognised query syntax")
        pos = m.end()
        if m.group(1):
            out.append(("phrase", '"' + m.group(2) + '"' + m.group(3)))
        elif m.group(4):
            out.append(("(", "("))
        elif m.group(5):
            out.append((")", ")"))
        elif m.group(6):
            out.append(("^", "^"))
        elif m.group(7):
            raise NotCovered("NEAR")
        elif m.group(9):
            out.append(("col", m.group(8)))
        else:
            out.append(("op", m.group(10)))
        while pos < len(text) and text[pos].isspace():
            pos += 1
    return out


class _Parser:
    """FTS5's precedence over the tokens: NOT binds tighter than AND, AND tighter than OR (``fts5parse.y``). The renderer
    parenthesises every group, so precedence only decides a chain such as ``A AND B NOT C``, read as ``A AND (B NOT C)``."""

    def __init__(self, toks: list[tuple[str, str]]) -> None:
        self.toks = toks
        self.i = 0
        self.phrases: list[Phrase] = []

    def _peek(self) -> tuple[str, str] | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def parse(self) -> _Node:
        node = self._or(None)
        if self._peek() is not None:
            raise NotCovered("trailing syntax")
        return node

    def _or(self, col: str | None) -> _Node:
        kids = [self._and(col)]
        while self._peek() == ("op", "OR"):
            self.i += 1
            kids.append(self._and(col))
        return kids[0] if len(kids) == 1 else _Node("or", kids)

    def _and(self, col: str | None) -> _Node:
        kids = [self._not(col)]
        while True:
            t = self._peek()
            if t == ("op", "AND"):
                self.i += 1
                kids.append(self._not(col))
            elif t is not None and t[0] in ("phrase", "(", "^", "col"):  # implicit AND
                kids.append(self._not(col))
            else:
                break
        return kids[0] if len(kids) == 1 else _Node("and", kids)

    def _not(self, col: str | None) -> _Node:
        left = self._atom(col)
        while self._peek() == ("op", "NOT"):
            self.i += 1
            left = _Node("not", [left, self._atom(col)])
        return left

    def _atom(self, col: str | None) -> _Node:
        t = self._peek()
        if t is None:
            raise NotCovered("unexpected end")
        if t[0] == "col":
            if col is not None:
                raise NotCovered("nested column filter")
            self.i += 1
            return self._atom(t[1])
        if t[0] == "(":
            self.i += 1
            node = self._or(col)
            if self._peek() != (")", ")"):
                raise NotCovered("unbalanced group")
            self.i += 1
            return node
        first = False
        if t[0] == "^":
            first = True
            self.i += 1
            t = self._peek()
        if t is None or t[0] != "phrase":
            raise NotCovered("expected a phrase")
        self.i += 1
        body = ("^ " if first else "") + t[1]
        n = len(self.phrases)
        self.phrases.append(Phrase(n, f"{col} : {body}" if col else body))
        return _Node("phrase", [], phrase=n)


def _position_checked(phrase: Phrase) -> bool:
    """A phrase FTS5 tests position by position: a column filter, a ``^`` or more than one word."""
    body = phrase.match
    if " : " in body or body.startswith("^ "):
        return True
    inner = body[body.find('"') + 1 : body.rfind('"')] if '"' in body else body
    return len(re.findall(r"\w+", inner)) > 1


def _zeroed_under_and(node: _Node, phrases: list[Phrase], root: bool = True) -> bool:
    """Whether a non-root AND holds a position-checked phrase. FTS5 empties the position lists of every phrase under an
    AND that does not match a row (``fts5ExprNodeZeroPoslist``), phrases already moved to a later row included, so their
    instances there are not counted: the presence rule of :func:`_live` cannot follow that (Opus read of row 1089)."""
    if node.kind == "phrase":
        return False
    if node.kind == "and" and not root and any(_position_checked(phrases[i]) for i in _phrase_ids(node)):
        return True
    return any(_zeroed_under_and(c, phrases, False) for c in node.children)


def _phrase_ids(node: _Node) -> list[int]:
    if node.kind == "phrase":
        return [node.phrase]
    return [i for c in node.children for i in _phrase_ids(c)]


def phrases_of(match: str) -> tuple[_Node, list[Phrase]]:
    """The query tree and its phrases, numbered as FTS5 numbers them (left to right). Raises :class:`NotCovered`, also for
    a query whose scores this module cannot reproduce (a position-checked phrase under an AND that is not the root)."""
    p = _Parser(_tokens(match))
    tree = p.parse()
    if _zeroed_under_and(tree, p.phrases):
        raise NotCovered("position-checked phrase under a nested AND")
    return tree, p.phrases


def _negated(node: _Node, under_not: bool = False, out: set[int] | None = None) -> set[int]:
    """Phrases on the right side of a NOT: never counted for a matching row (module text)."""
    out = set() if out is None else out
    if node.kind == "phrase":
        if under_not:
            out.add(node.phrase)
    elif node.kind == "not":
        _negated(node.children[0], under_not, out)
        _negated(node.children[1], True, out)
    else:
        for c in node.children:
            _negated(c, under_not, out)
    return out


def _live(node: _Node, present: set[int], live: set[int]) -> bool:
    """Whether ``node`` matches a row holding the phrases ``present``; adds to ``live`` the phrases whose instances count."""
    if node.kind == "phrase":
        if node.phrase in present:
            live.add(node.phrase)
            return True
        return False
    if node.kind == "and":
        mark: set[int] = set()
        if all(_live(c, present, mark) for c in node.children):
            live |= mark
            return True
        return False
    if node.kind == "or":
        mark = set()
        hit = False
        for c in node.children:
            sub: set[int] = set()
            if _live(c, present, sub):
                hit = True
                mark |= sub
        if hit:
            live |= mark
        return hit
    mark = set()
    if _live(node.children[0], present, mark) and not _live(node.children[1], present, set()):
        live |= mark
        return True
    return False


# --------------------------------------------------------------------------- #
# Per-file statistics
# --------------------------------------------------------------------------- #


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    """SQLite's varint (``sqlite3Fts5GetVarint``): big-endian 7-bit groups, a ninth byte of 8 bits."""
    v = 0
    for _ in range(8):
        c = buf[i]
        i += 1
        if c < 0x80:
            return (v << 7) | c, i
        v = (v << 7) | (c & 0x7F)
    return (v << 8) | buf[i], i + 1


def _varints(buf: bytes) -> list[int]:
    out, i = [], 0
    while i < len(buf):
        v, i = _varint(buf, i)
        out.append(v)
    return out


@dataclass(frozen=True)
class FileTotals:
    """A file's ``article_fts`` totals as FTS5 reads them, and a key that changes with any write to its index."""

    rows: int
    tokens: int
    key: bytes


def file_totals(con: Any) -> FileTotals | None:
    """The averages record (rowid 1) and the structure record (rowid 10) of ``article_fts_data``. None for an empty index."""
    got = {int(r[0]): r[1] for r in con.execute("SELECT id, block FROM article_fts_data WHERE id IN (1, 10)", {}).fetchall()}
    avg = got.get(1)
    if not avg:
        return None
    vals = _varints(bytes(avg))
    rows, tokens = vals[0], sum(vals[1:])
    if rows <= 0:
        return None
    return FileTotals(rows=rows, tokens=tokens, key=bytes(avg) + b"|" + bytes(got.get(10) or b""))


@dataclass(frozen=True)
class _PhraseRows:
    """Every row of one file holding one phrase (FTS5's ``nHit`` is their number), in rowid order, with the phrase's
    one-column bm25 scores (title weighted 1 and body 0, then the reverse)."""

    ids: array
    title: array
    body: array

    def find(self, rid: int) -> int:
        at = bisect_left(self.ids, rid)
        return at if at < len(self.ids) and self.ids[at] == rid else -1


#: The rows of each phrase, keyed by the file's label and its index key (so any write or delete in the file is a new key):
#: a closed segment's are read once and kept, the shared file's are read again after each of its writes. Bounded by rows
#: held (24 bytes a row), oldest first out. STATED LIMIT (Plan 12-16, kept at 2M under R1040's 3 GB budget): a query whose
#: phrase rows overflow it is read again on every search, slower (about +5 s at 1M articles, 2 CPUs) and still exact.
#: Row 1092 replaces this with a bounded-memory re-score for very common terms.
_ROWS_CACHE: OrderedDict[tuple[Any, bytes, str], _PhraseRows] = OrderedDict()
_ROWS_LOCK = threading.Lock()
_ROWS_MAX = 2_000_000
_rows_held = 0


def phrase_rows(con: Any, label: Any, totals: FileTotals, phrase: Phrase) -> _PhraseRows:
    """One scan of the phrase alone over the file. A ``rowid IN`` restriction would be no cheaper: FTS5 counts the
    phrase's rows again for its IDF at every rowid it seeks, so one pass over the phrase's rows is the least it costs."""
    global _rows_held
    k = (label, totals.key, phrase.match)
    with _ROWS_LOCK:
        got = _ROWS_CACHE.get(k)
        if got is not None:
            _ROWS_CACHE.move_to_end(k)
            return got
    ids, title, body = array("q"), array("d"), array("d")
    for rid, s_title, s_body in con.execute(
        "SELECT rowid, bm25(article_fts, 1.0, 0.0), bm25(article_fts, 0.0, 1.0) FROM article_fts"
        " WHERE article_fts MATCH :q ORDER BY rowid",
        {"q": phrase.match},
    ):
        ids.append(int(rid))
        title.append(float(s_title))
        body.append(float(s_body))
    got = _PhraseRows(ids, title, body)
    with _ROWS_LOCK:
        if k not in _ROWS_CACHE and len(ids) <= _ROWS_MAX:
            _ROWS_CACHE[k] = got
            _rows_held += len(ids)
            _trim_rows_locked()
    return got


def _trim_rows_locked() -> None:
    """Oldest phrase rows out until the cache is within :data:`_ROWS_MAX`. The caller holds ``_ROWS_LOCK``; the loop
    sits in this frame, outside any ``with``, so an interrupt between two turns skips no cleanup (A-012, R162)."""
    global _rows_held
    while _rows_held > _ROWS_MAX and _ROWS_CACHE:
        _old, gone = _ROWS_CACHE.popitem(last=False)
        _rows_held -= len(gone.ids)


class _Moved(RuntimeError):
    """A file's index changed while it was read: the statistics would mix two states."""


def _forget(label: Any, key: bytes) -> None:
    with _ROWS_LOCK:
        _drop_rows_locked(label, key)


def _drop_rows_locked(label: Any, key: bytes) -> None:
    """The phrase rows kept for one file state, dropped. The caller holds ``_ROWS_LOCK`` (loop outside any ``with``, as
    :func:`_trim_rows_locked`)."""
    global _rows_held
    for k in list(_ROWS_CACHE):
        if k[0] != label or k[1] != key:
            continue
        _rows_held -= len(_ROWS_CACHE.pop(k).ids)


def phrase_hits(con: Any, label: Any, totals: FileTotals, phrases: Iterable[Phrase]) -> dict[int, int]:
    """How many rows of this file hold each phrase (FTS5's ``nHit``: the phrase alone, with its column filter)."""
    return {p.index: len(phrase_rows(con, label, totals, p).ids) for p in phrases}


def idf(rows: int, hits: int) -> float:
    """FTS5's IDF, floored at 1e-6 (``fts5Bm25GetData``)."""
    v = math.log((rows - hits + 0.5) / (hits + 0.5))
    return v if v > 0.0 else 1e-6


def _k(doc_len: float, avgdl: float) -> float:
    return K1 * (1 - B + B * doc_len / avgdl)


def _count_from(score: float, idf_value: float, doc_len: float, avgdl: float) -> int:
    """The instance count behind a one-column bm25 score (that column weighted 1, the other 0)."""
    f = -score / idf_value
    if f <= 0.0:
        return 0
    if f >= K1 + 1.0:
        raise ArithmeticError("frequency past the bm25 ceiling")
    return int(round(f * _k(doc_len, avgdl) / ((K1 + 1.0) - f)))


def _ids_json(ids: Sequence[int]) -> str:
    return "[" + ",".join(str(int(i)) for i in ids) + "]"


@dataclass
class FileCounts:
    """One file's evidence for its candidates: each row's length and, per phrase, its (title, body) instance counts."""

    totals: FileTotals
    hits: dict[int, int]
    lengths: dict[int, int]
    counts: dict[int, dict[int, tuple[int, int]]]  # phrase -> {row: (title, body)}


def file_counts(con: Any, label: Any, phrases: Sequence[Phrase], ids: Sequence[int]) -> FileCounts | None:
    """Read what the shared-weights score needs for ``ids`` in one file. None: the file's index is empty."""
    totals = file_totals(con)
    if totals is None:
        return None
    rows = {p.index: phrase_rows(con, label, totals, p) for p in phrases}
    after = file_totals(con)
    if after is None or after.key != totals.key:  # written during the scans: drop what was kept under the older key
        _forget(label, totals.key)
        raise _Moved(str(label))
    hits = {i: len(r.ids) for i, r in rows.items()}
    lengths: dict[int, int] = {}
    counts: dict[int, dict[int, tuple[int, int]]] = {p.index: {} for p in phrases}
    if not ids:
        return FileCounts(totals, hits, lengths, counts)
    avgdl = totals.tokens / totals.rows
    for at in range(0, len(ids), _CHUNK):
        part = _ids_json(ids[at : at + _CHUNK])
        for rid, sz in con.execute(
            "SELECT id, sz FROM article_fts_docsize WHERE id IN (SELECT value FROM json_each(:ids))", {"ids": part}
        ):
            lengths[int(rid)] = sum(_varints(bytes(sz or b"")))
    for p in phrases:
        pr = rows[p.index]
        local_idf = idf(totals.rows, hits[p.index])
        for rid in ids:
            at = pr.find(rid)
            if at < 0:
                continue
            d = float(lengths.get(rid, 0))
            counts[p.index][rid] = (
                _count_from(pr.title[at], local_idf, d, avgdl),
                _count_from(pr.body[at], local_idf, d, avgdl),
            )
    return FileCounts(totals, hits, lengths, counts)


# --------------------------------------------------------------------------- #
# The shared-weights score
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Shared:
    """The whole library's statistics: rows, average length and IDF per phrase (summed over the files read)."""

    rows: int
    avgdl: float
    idf: dict[int, float]


def shared_stats(files: Iterable[FileCounts], phrases: Sequence[Phrase]) -> Shared:
    fs = list(files)
    rows = sum(f.totals.rows for f in fs)
    tokens = sum(f.totals.tokens for f in fs)
    return Shared(
        rows=rows, avgdl=float(tokens) / float(rows),
        idf={p.index: idf(rows, sum(f.hits[p.index] for f in fs)) for p in phrases},
    )


def _freq(title: int, body: int, weights: tuple[float, float]) -> float:
    """``aFreq``: one weight added per instance, title instances first (column 0), as ``fts5Bm25Function`` adds them."""
    a = 0.0
    for _ in range(title):
        a += weights[0]
    for _ in range(body):
        a += weights[1]
    return a


def score_rows(
    tree: _Node, phrases: Sequence[Phrase], fc: FileCounts, shared: Shared, weights: tuple[float, float],
    ids: Iterable[int],
) -> dict[int, float]:
    """Each row's bm25 with the shared statistics (FTS5's value for one file holding the whole library). ``phrases``: every
    phrase of the query, those on the right of a NOT too (whether one is in the row decides what the NOT matches); only
    the others carry a term."""
    out: dict[int, float] = {}
    for rid in ids:
        present = {p.index for p in phrases if rid in fc.counts[p.index]}
        live: set[int] = set()
        _live(tree, present, live)
        d = float(fc.lengths.get(rid, 0))
        score = 0.0
        for p in phrases:
            if p.index not in live or p.index not in shared.idf:
                continue  # aFreq 0: FTS5 adds 0.0, which changes no sum
            t, b_ = fc.counts[p.index][rid]
            a = _freq(t, b_, weights)
            score += shared.idf[p.index] * ((a * (K1 + 1.0)) / (a + K1 * (1 - B + B * d / shared.avgdl)))
        out[rid] = -1.0 * score
    return out


def bound_factor(tree_phrases: Sequence[Phrase], fc: FileCounts, shared: Shared) -> float:
    """``max(1, shared avgdl / file avgdl) * max(shared IDF / file IDF)``: no row of this file scores, with the shared
    statistics, more than its own file's score times this (module text)."""
    file_avgdl = fc.totals.tokens / fc.totals.rows
    ratio = max((shared.idf[p.index] / idf(fc.totals.rows, fc.hits[p.index]) for p in tree_phrases), default=1.0)
    return max(1.0, shared.avgdl / file_avgdl) * ratio


# --------------------------------------------------------------------------- #
# The order over every file
# --------------------------------------------------------------------------- #


class _SessionReads:
    """The shared file's session behind the ``execute(sql, params)`` the per-file reads use (named parameters)."""

    def __init__(self, session: Any) -> None:
        self._s = session

    def execute(self, sql: str, params: dict) -> Any:
        from sqlalchemy import text

        return self._s.execute(text(sql), params)


#: The label of the shared file in the per-file maps (a segment's is its number, from 1).
SHARED = 0


#: Two scores this close (relative) are one tie, listed lowest article number first. FTS5's ``bm25()`` and this module's
#: same arithmetic agree bit for bit where SQLite is built without fused multiply-add, and to about the 16th digit where it
#: is fused (clang's default on arm64, so macOS): without this, two rows that tie in the one-file order could be listed
#: either way round, depending on the computer.
TIE = 1e-13


def _tie_sorted(scored: dict[int, float]) -> list[int]:
    """Best score first (scores are negative); rows within :data:`TIE` of the first row of their run are one tie, listed
    by article number. Each run is anchored on its first row, so the grouping does not chain."""
    order = sorted(scored, key=lambda i: (scored[i], i))
    out: list[int] = []
    at = 0
    while at < len(order):
        head = scored[order[at]]
        end = at + 1
        while end < len(order) and abs(scored[order[end]] - head) <= TIE * abs(head):
            end += 1
        out.extend(sorted(order[at:end]))
        at = end
    return out


def reorder(
    session: Any, seg_set: Any, hits: Any, ordered: list[int], *, page_end: int, watch: Any = None,
) -> tuple[list[int], bool]:
    """``ordered`` (the relevance list after the filters, each file's rows in its own score order) in the order one file
    holding the whole library would give, exact (up to ties, :data:`TIE`) for the first ``page_end`` rows; ``(ordered, False)`` unchanged when that
    cannot be made (a NEAR query, a file not read, a capped list whose rows past the cap could still reach the page), and
    True with the new order when it is exact.

    The rows past ``page_end`` follow, in their merged order: a later page asks again with its own ``page_end``."""
    from src.database import fts
    from src.database import segment_search as ss

    match = getattr(hits, "match", None)
    if not match or not ordered or hits.coverage.not_searched:
        return ordered, False
    try:
        tree, phrases = phrases_of(match)
    except NotCovered:
        return ordered, False
    negated = _negated(tree)
    positive = [p for p in phrases if p.index not in negated]
    if not positive:
        return ordered, False
    weights = fts._bm25_weights()
    by_file: dict[int, list[int]] = {}
    for i in ordered:
        by_file.setdefault(hits.where.get(i, SHARED), []).append(i)
    depth = max(MIN_DEPTH, int(page_end))
    files = [SHARED, *sorted((s.seg_no for s in seg_set.segments), reverse=True)]
    reads = _SessionReads(session)

    def read(wanted: dict[int, list[int]]) -> dict[int, FileCounts | None] | None:
        out: dict[int, FileCounts | None] = {}

        def one(seg_no: int, con: Any) -> FileCounts | None:
            ss._go_on(seg_set, con)
            return file_counts(con, (id(seg_set), seg_no), phrases, wanted.get(seg_no, []))

        segs = [f for f in wanted if f != SHARED]
        # One thread: the reads build a Python array per row, and two threads would take turns at the interpreter lock row
        # by row (measured ten times slower at 100k articles). The shared file is read after, on this thread.
        got, missed = ss.fan_out(seg_set, one, segs=segs, watch=watch, threads=1)
        if missed or (watch is not None and watch.stopped is not None):
            return None
        out.update(got)
        if SHARED in wanted:
            out[SHARED] = file_counts(reads, (id(seg_set), SHARED), phrases, wanted[SHARED])
        return out

    try:
        first = read({f: by_file.get(f, [])[:depth] for f in files})
        if first is None:
            return ordered, False
        if any(first.get(f) is None for f in files if by_file.get(f)):  # candidates in a file read without totals
            return ordered, False
        counts = {f: fc for f, fc in first.items() if fc is not None}
        # Self-check: each file's own statistics must give back the score the search itself returned for its rows. A
        # mismatch means the file changed since the search, or a query form this module does not reproduce: not exact.
        for f, fc in counts.items():
            own = score_rows(tree, phrases, fc, shared_stats([fc], positive), weights, by_file.get(f, [])[:depth])
            for i, mine in own.items():
                was = hits.scores.get(i)
                if was is None or abs(mine - was) > 1e-7 * max(1e-6, abs(was)):
                    return ordered, False
        shared = shared_stats(counts.values(), positive)
        scored: dict[int, float] = {}
        for f, fc in counts.items():
            scored.update(score_rows(tree, phrases, fc, shared, weights, by_file.get(f, [])[:depth]))
        page = _tie_sorted(scored)
        last = -scored[page[min(len(page), int(page_end)) - 1]] if page else 0.0
        # A capped list (R864) left out every row whose own score is past the cap's last one, in any file: such a row is no
        # better than that score, so it is bounded the same way (and a file that could still reach the page through it
        # makes the order not exact: the rows past the cap are not read).
        cut = -hits.scores[hits.ids[-1]] if hits.coverage.capped and hits.ids else None
        again: dict[int, list[int]] = {}
        for f in counts:
            ids = by_file.get(f, [])
            factor = bound_factor(positive, counts[f], shared) * (1.0 + 1e-9)
            if cut is not None and cut * factor >= last:
                return ordered, False
            if len(ids) > depth and -hits.scores[ids[depth]] * factor >= last:  # the best row of this file not scored again
                again[f] = ids[depth:]
        if again:
            more = read(again)
            if more is None:
                return ordered, False
            for f, extra in more.items():
                if extra is None or extra.totals != counts[f].totals:  # written meanwhile: not one library's statistics
                    return ordered, False
                fc_all = counts[f]
                fc_all.lengths.update(extra.lengths)
                for k, v in extra.counts.items():
                    fc_all.counts[k].update(v)
                scored.update(score_rows(tree, phrases, fc_all, shared, weights, again[f]))
            page = _tie_sorted(scored)
    except Exception as exc:  # noqa: BLE001 - the order stays each file's own, and the sentence stays
        from src.database.maintenance import StatementTimeout
        from src.monitoring.secret_scrub import log_failure

        if isinstance(exc, StatementTimeout):  # a deadline or a memory stop (MemoryShort) is the caller's to handle
            raise

        log_failure(_LOG, "the shared relevance order could not be made", exc, level=logging.WARNING)
        return ordered, False
    done = set(page)
    return page + [i for i in ordered if i not in done], True
