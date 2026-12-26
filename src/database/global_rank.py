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
function that returns it. Each file counts each phrase's rows inside the index (``count(*)`` over the phrase alone, with its
column filter, ``^`` and ``*``: FTS5's ``nHit``), and reads the candidates' per-column instance counts by the cheaper of two
exact reads (row 1092): the phrase run alone selecting ``bm25(article_fts, 1, 0)`` and ``bm25(article_fts, 0, 1)``, keeping
only the candidates (with one column weighted 1 and the other 0 the score is a function of that column's instance count
alone, inverted and rounded to the integer it is), or the candidates' indexed values put in a small in-memory FTS5 index
with the file's tokenizer, whose instance table is read. Only the candidates' counts are kept, bounded per process. The row's length is read from ``article_fts_docsize`` and the file's row and token totals from its averages record (rowid 1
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

NOTHING IS WRITTEN. Every statement on a library file is a read; no temp table is made there (so no temp file can spill
beside an encrypted corpus, R825). The one index this module builds is a separate ``:memory:`` connection with its temp
store in memory too, dropped when the read ends. A file whose statistics cannot be read leaves the order as it was, and the sentence stays.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import math
import re
import threading
from array import array
from bisect import bisect_left
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Sequence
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

# Row 1270: work a damaged or forged library file could make long, in Python or inside one SQL step, where no statement
# deadline can stop it. Every bound is far above what an honest library needs; past one, the read is refused (UnusableValue)
# or made the other way, and the search ranks as it did before these reads existed.

#: The longest blob an honest index stores for a row's sizes (a varint of 9 bytes at most per column, two columns), and for its
#: averages record (the row count, then a total per column).
_SIZE_BLOB_MAX = 2 * 9
_AVERAGES_BLOB_MAX = 3 * 9
#: The longest structure record: 2,000 segments at most, a few bytes each, so far under a megabyte.
_STRUCTURE_BLOB_MAX = 1 << 20
#: Both read in SQL by type and length first (``length()`` of a blob reads no content), so a value no index writes is never
#: fetched: it comes back as the number 0, which the readers below refuse.
_SIZES_SQL = (
    "SELECT id, CASE WHEN sz IS NULL OR (typeof(sz) = 'blob' AND length(sz) <= 18) THEN sz ELSE 0 END AS sz"
    " FROM article_fts_docsize WHERE id IN (SELECT value FROM json_each(:ids))"
)
_RECORDS_SQL = (
    "SELECT id, CASE WHEN block IS NULL OR (typeof(block) = 'blob' AND length(block) <= CASE id WHEN 1 THEN 27 ELSE 1048576 END)"
    " THEN block ELSE 0 END AS block FROM article_fts_data WHERE id IN (1, 10)"
)
#: The most scoring steps one :func:`_freq` may take when the weights are not whole numbers (one step a counted word, about
#: 25 ns): about half a second. No article holds a phrase this often.
_FREQ_STEPS_MAX = 1 << 24
#: The same over the scoring of one page from the lists (:func:`scoring_budget`): about a second.
_PAGE_STEPS_MAX = 1 << 25
#: The most text (bytes) of one article, and of one call together, :func:`_read_candidates` puts through its in-memory index,
#: and the most phrase instances it reads back. One article is indexed inside one step no deadline can stop: about two
#: seconds and 0.3 GB at this size when every word is different (measured), so a longer one is read by the scored pass.
_SCRATCH_ARTICLE_MAX = 4_000_000
_SCRATCH_TEXT_MAX = 32_000_000
_SCRATCH_INSTANCES_MAX = 2_000_000
#: Python steps between two looks at the request's deadline and memory stop.
_LOOK_EVERY = 20_000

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


class UnusableValue(ArithmeticError):
    """A stored value no index build writes, or one that would take unbounded work to use (row 1270). The caller ranks another
    way; it is never a failed search."""


class ReadCancelled(UnusableValue):
    """The caller's own cancel, seen between Python steps: a stop, not a fault of the file read."""


def _row_length(sz: Any) -> int:
    """A row's token count from its ``article_fts_docsize`` blob."""
    blob = bytes(sz or b"") if isinstance(sz, bytes | bytearray | memoryview | None) else None
    if blob is None or len(blob) > _SIZE_BLOB_MAX:
        raise UnusableValue("a row size no index build writes")
    return sum(_varints(blob))


def _varints(buf: bytes) -> list[int]:
    out, i = [], 0
    while i < len(buf):
        v, i = _varint(buf, i)
        out.append(v)
    return out


@dataclass(frozen=True)
class FileTotals:
    """A file's ``article_fts`` totals as FTS5 reads them, and a key (a digest of both records: the caches hold it) that changes
    with any write to its index."""

    rows: int
    tokens: int
    key: bytes


def file_totals(con: Any) -> FileTotals | None:
    """The averages record (rowid 1) and the structure record (rowid 10) of ``article_fts_data``. None for an empty index."""
    got = {int(r[0]): r[1] for r in con.execute(_RECORDS_SQL, {}).fetchall()}
    avg, structure = got.get(1), got.get(10)
    if any(v is not None and not isinstance(v, bytes) for v in (avg, structure)):
        raise UnusableValue("an averages or structure record no index build writes")
    if not avg:
        return None
    vals = _varints(avg)
    rows, tokens = vals[0], sum(vals[1:])
    if rows <= 0:
        return None
    return FileTotals(rows=rows, tokens=tokens, key=hashlib.blake2b(avg + b"|" + (structure or b"")).digest())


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


_ROWS_LOCK = threading.Lock()


def phrase_rows(con: Any, label: Any, totals: FileTotals, phrase: Phrase) -> _PhraseRows:
    """One scored scan of the phrase alone over the file, every matching row held: the reference :func:`file_counts` is
    checked against (row 1092 keeps nothing of this size; ``label`` and ``totals`` name what was read)."""
    del label, totals
    ids, title, body = array("q"), array("d"), array("d")
    for rid, s_title, s_body in con.execute(
        "SELECT rowid, bm25(article_fts, 1.0, 0.0), bm25(article_fts, 0.0, 1.0) FROM article_fts"
        " WHERE article_fts MATCH :q ORDER BY rowid",
        {"q": phrase.match},
    ):
        ids.append(int(rid))
        title.append(float(s_title))
        body.append(float(s_body))
    return _PhraseRows(ids, title, body)


class _Moved(RuntimeError):
    """A file's index changed while it was read: the statistics would mix two states."""


def _forget(label: Any, key: bytes) -> None:
    """Drop what was kept of one file state (its index moved while it was read)."""
    with _ROWS_LOCK:
        _forget_locked(label, key)


# The ``*_locked`` helpers run with ``_ROWS_LOCK`` held by their caller. Their loops sit in a frame with no ``with`` of its
# own, so an interrupt landing on a loop's back-edge skips no release (A-012, R162; tests/test_database_loop_heads_are_classified.py).


def _forget_locked(label: Any, key: bytes) -> None:
    global _cand_held
    gone = _CAND.pop((label, key), None)
    if gone is not None:
        _cand_held -= gone.size()
    for k in list(_PHRASE_DOCS):
        if k[0] != label or k[1] != key:
            continue
        del _PHRASE_DOCS[k]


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


def file_counts_scan(con: Any, label: Any, phrases: Sequence[Phrase], ids: Sequence[int]) -> FileCounts | None:
    """Read what the shared-weights score needs for ``ids`` in one file by one scored scan of each phrase's rows (row
    1089's read; :func:`file_counts` replaced it in row 1092 and is checked against it). None: empty index."""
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
        for rid, sz in con.execute(_SIZES_SQL, {"ids": part}):
            lengths[int(rid)] = _row_length(sz)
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


_STEPS = threading.local()


@contextlib.contextmanager
def scoring_budget() -> Iterator[None]:
    """Hold every :func:`_freq` loop in the block, on this thread, to :data:`_PAGE_STEPS_MAX` steps together."""
    before = getattr(_STEPS, "left", None)
    try:
        _STEPS.left = _PAGE_STEPS_MAX
        yield
    finally:
        _STEPS.left = before


def _freq(title: int, body: int, weights: tuple[float, float]) -> float:
    """``aFreq``: one weight added per instance, title instances first (column 0), as ``fts5Bm25Function`` adds them. With
    whole-number weights (the default 4 and 1) every partial sum is exact below 2^53, so the additions are one product: the
    same number, without a step per instance (row 1270). Other weights are added one by one, within the bounds above."""
    if weights[0].is_integer() and weights[1].is_integer():
        exact = title * int(weights[0]) + body * int(weights[1])
        if exact < 1 << 53:
            return float(exact)
    steps = title + body
    left = getattr(_STEPS, "left", None)
    if steps > _FREQ_STEPS_MAX or (left is not None and steps > left):
        raise UnusableValue("more counted words than a page may score")
    if left is not None:
        _STEPS.left = left - steps
    a = 0.0
    for _ in range(title):
        a += weights[0]
    for _ in range(body):
        a += weights[1]
    return a


def score_rows(
    tree: _Node, phrases: Sequence[Phrase], fc: FileCounts, shared: Shared, weights: tuple[float, float],
    ids: Iterable[int], *, go_on: Callable[[], None] | None = None,
) -> dict[int, float]:
    """Each row's bm25 with the shared statistics (FTS5's value for one file holding the whole library). ``phrases``: every
    phrase of the query, those on the right of a NOT too (whether one is in the row decides what the NOT matches); only
    the others carry a term. ``go_on`` as in :func:`file_counts`."""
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
            if go_on is not None:
                go_on()  # before each count: with weights that round, one may take half a second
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


def _reproduces(
    tree: _Node, phrases: Sequence[Phrase], positive: Sequence[Phrase], fc: FileCounts, weights: tuple[float, float],
    ids: Sequence[int], scores: dict[int, float], *, go_on: Callable[[], None] | None = None,
) -> bool:
    """Self-check: the file's own statistics give back, for each of ``ids``, the score its own search returned. A miss means
    the file changed since the search, or a query form or tokenizer this module does not reproduce: not exact."""
    own = score_rows(tree, phrases, fc, shared_stats([fc], positive), weights, ids, go_on=go_on)
    for i, mine in own.items():
        was = scores.get(i)
        if was is None or abs(mine - was) > 1e-7 * max(1e-6, abs(was)):
            return False
    return True


def _watched(watch: Any) -> None:
    """Raise the request's typed error when its deadline or memory stop has come (asked between Python steps)."""
    if not watch.check():
        return
    watch.raise_if_stopped()
    raise ReadCancelled("the read was cancelled")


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
    go_on = None if watch is None else (lambda: _watched(watch))

    def read(wanted: dict[int, list[int]]) -> dict[int, FileCounts | None] | None:
        out: dict[int, FileCounts | None] = {}

        def one(seg_no: int, con: Any) -> FileCounts | None:
            ss._go_on(seg_set, con)
            return file_counts(con, (id(seg_set), seg_no), phrases, wanted.get(seg_no, []), go_on=go_on)

        segs = [f for f in wanted if f != SHARED]
        # One thread: the reads build a Python array per row, and two threads would take turns at the interpreter lock row
        # by row (measured ten times slower at 100k articles). The shared file is read after, on this thread.
        got, missed = ss.fan_out(seg_set, one, segs=segs, watch=watch, threads=1)
        if missed or (watch is not None and watch.stopped is not None):
            return None
        out.update(got)
        if SHARED in wanted:
            out[SHARED] = file_counts(reads, (id(seg_set), SHARED), phrases, wanted[SHARED], go_on=go_on)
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
            if not _reproduces(tree, phrases, positive, fc, weights, by_file.get(f, [])[:depth], hits.scores, go_on=go_on):
                return ordered, False
        shared = shared_stats(counts.values(), positive)
        scored: dict[int, float] = {}
        for f, fc in counts.items():
            scored.update(score_rows(tree, phrases, fc, shared, weights, by_file.get(f, [])[:depth], go_on=go_on))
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
                if not _reproduces(tree, phrases, positive, extra, weights, again[f], hits.scores, go_on=go_on):
                    return ordered, False
                fc_all = counts[f]
                fc_all.lengths.update(extra.lengths)
                for k, v in extra.counts.items():
                    fc_all.counts[k].update(v)
                scored.update(score_rows(tree, phrases, fc_all, shared, weights, again[f], go_on=go_on))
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


# --------------------------------------------------------------------------- #
# Row 1092: the counts without a scan of every matching row
# --------------------------------------------------------------------------- #


def _tokenizer_of(con: Any) -> str:
    """The ``tokenize=`` option this file's index was created with (an index made before 0.5 has the older one)."""
    row = con.execute("SELECT sql FROM sqlite_master WHERE name = 'article_fts'", {}).fetchone()
    sql = str(row[0] if row else "")
    at = sql.find("tokenize=")
    if at < 0:
        return "tokenize='unicode61'"
    end = sql.find("'", at + len("tokenize='"))
    while end >= 0 and sql[end : end + 2] == "''":  # a quote inside the option is written doubled
        end = sql.find("'", end + 2)
    return sql[at : end + 1]


def _phrase_parts(match: str) -> tuple[str | None, bool, str, bool]:
    """``(column, first, text, prefix)`` of one phrase's MATCH: ``title : ^ "a b"*`` -> ("title", True, "a b", True)."""
    col = None
    body = match.strip()
    if not body.startswith(('"', "^")) and " : " in body:  # a column name comes first, before any quote
        col, body = body.split(" : ", 1)
        col = col.strip()
    first = body.startswith("^ ")
    if first:
        body = body[2:].strip()
    prefix = body.endswith("*")
    if prefix:
        body = body[:-1]
    return col, first, body[1:-1].replace('""', '"'), prefix


class _Scratch:
    """An in-memory FTS5 index (never a file: R825, encrypted stores keep temp in memory) with the file's tokenizer, holding
    the candidates' indexed values; its instance table gives each phrase's exact per-column instance counts."""

    def __init__(self, tokenize: str) -> None:
        import sqlite3

        self.instances = 0  # read so far, over every phrase
        self.con = sqlite3.connect(":memory:")
        try:
            self._create(tokenize)
        except BaseException:
            self.con.close()
            raise

    def _create(self, tokenize: str) -> None:
        self.con.execute("PRAGMA temp_store = MEMORY")  # a sort or index build of article text never spills to a temp file
        self.con.execute(f"CREATE VIRTUAL TABLE scratch_rows USING fts5(title, content, {tokenize})")  # nosec B608 # the file's own option
        self.con.execute("CREATE VIRTUAL TABLE scratch_rows_i USING fts5vocab(scratch_rows, instance)")
        self.con.execute(f"CREATE VIRTUAL TABLE scratch_phrase USING fts5(x, {tokenize})")  # nosec B608 # the same option
        self.con.execute("CREATE VIRTUAL TABLE scratch_phrase_i USING fts5vocab(scratch_phrase, instance)")

    def tokens(self, text: str) -> list[str]:
        self.con.execute("DELETE FROM scratch_phrase")
        self.con.execute("INSERT INTO scratch_phrase(rowid, x) VALUES (1, ?)", (text,))
        return [str(r[0]) for r in self.con.execute("SELECT term FROM scratch_phrase_i ORDER BY offset")]

    def close(self) -> None:
        self.con.close()


def prefix_successor(prefix: str) -> str | None:
    """The smallest string above every string that starts with ``prefix``, in SQLite's binary order of UTF-8 text (which is
    code point order): ``prefix`` with its last character moved up by one (past the surrogates, which UTF-8 cannot hold),
    the last character dropped first when it is already the highest. None when there is no such string."""
    while prefix:
        cp = ord(prefix[-1]) + 1
        if cp == 0xD800:
            cp = 0xE000
        if cp <= 0x10FFFF:
            return prefix[:-1] + chr(cp)
        prefix = prefix[:-1]
    return None


class _TooMuch(Exception):
    """The candidates hold more text, or more instances of the phrases, than the in-memory index may take (row 1270)."""


def _instances(
    sc: _Scratch, col: str | None, first: bool, toks: list[str], prefix: bool, go_on: Callable[[], None] | None = None,
) -> dict[int, list[int]]:
    """Per candidate, ``[title, body]`` instance counts of the phrase ``toks`` (the last token a prefix when ``prefix``).
    :class:`_TooMuch` past :data:`_SCRATCH_INSTANCES_MAX` instances of the call's words together (``sc.instances``)."""
    if not toks:
        return {}
    last = len(toks) - 1
    pos: dict[tuple[int, str, int], set[int]] = {}
    for i, tok in enumerate(toks):
        if go_on is not None:
            go_on()
        if i == last and prefix:
            # Every term starting with ``tok`` and no other (an upper bound of tok + U+10FFFF missed a term holding that
            # character next, row 1104 read): below the prefix's successor, or with no bound when it has none.
            hi = prefix_successor(tok)
            rows = (sc.con.execute("SELECT doc, col, offset FROM scratch_rows_i WHERE term >= ? AND term < ?", (tok, hi)) if hi is not None
                    else sc.con.execute("SELECT doc, col, offset FROM scratch_rows_i WHERE term >= ?", (tok,)))
        else:
            rows = sc.con.execute("SELECT doc, col, offset FROM scratch_rows_i WHERE term = ?", (tok,))
        for doc, c, off in rows:
            sc.instances += 1
            if sc.instances % _LOOK_EVERY == 0:
                if sc.instances > _SCRATCH_INSTANCES_MAX:
                    raise _TooMuch
                if go_on is not None:
                    go_on()
            pos.setdefault((int(doc), str(c), i), set()).add(int(off))
    out: dict[int, list[int]] = {}
    for (doc, c, i), offs in pos.items():
        if i != 0 or (col is not None and c != col):
            continue
        n = 0
        for o in offs:
            if first and o != 0:
                continue
            if all(o + k in pos.get((doc, c, k), ()) for k in range(1, len(toks))):
                n += 1
        if n:
            out.setdefault(doc, [0, 0])[0 if c == "title" else 1] += n
    return out


def file_counts(
    con: Any, label: Any, phrases: Sequence[Phrase], ids: Sequence[int], *, go_on: Callable[[], None] | None = None,
) -> FileCounts | None:
    """What the shared-weights score needs for ``ids`` in one file (None: the file's index is empty). As
    :func:`file_counts_scan`, without keeping or scoring every matching row (row 1092): each phrase's ``nHit`` counted
    inside the index, the candidates' instance counts read from a small in-memory index of their own indexed values.
    What one search learnt of a row (its length, its instance counts) is kept per file state, so the next search with
    the same rows reads only the rows it has not seen; bounded by entries kept (:data:`_CAND_MAX`).
    ``go_on`` is asked between Python steps and raises to stop (the request's deadline)."""
    totals = file_totals(con)
    if totals is None:
        return None
    hits: dict[int, int] = {}
    for p in phrases:
        if go_on is not None:
            go_on()  # many short counts in a row never reach one statement's own look at the deadline
        hits[p.index] = _phrase_docs(con, label, totals, p)
    after = file_totals(con)
    if after is None or after.key != totals.key:  # written while the phrases were counted: no count under the old key
        _forget(label, totals.key)
        raise _Moved(str(label))
    lengths: dict[int, int] = {}
    counts: dict[int, dict[int, tuple[int, int]]] = {p.index: {} for p in phrases}
    if not ids:
        return FileCounts(totals, hits, lengths, counts)
    fkey = (label, totals.key)
    with _ROWS_LOCK:
        todo = _todo_locked(fkey, phrases, ids)
        known = None if todo else _CAND.get(fkey)
        if known is not None:  # everything already kept: read out under the same hold
            _pick_locked(known, phrases, ids, lengths, counts)
    if known is not None:
        return FileCounts(totals, hits, lengths, counts)
    todo = todo or sorted(set(ids))
    fresh = _read_candidates(con, phrases, todo, totals, {p.match: hits[p.index] for p in phrases}, go_on=go_on)
    after = file_totals(con)
    if after is None or after.key != totals.key:
        _forget(label, totals.key)
        raise _Moved(str(label))
    known = _remember(fkey, phrases, todo, fresh)
    with _ROWS_LOCK:
        _pick_locked(known, phrases, ids, lengths, counts)
    return FileCounts(totals, hits, lengths, counts)


def _todo_locked(fkey: tuple[Any, bytes], phrases: Sequence[Phrase], ids: Sequence[int]) -> list[int]:
    """The rows of ``ids`` still to read: a row's length, or a phrase's count for a row it was not read for, missing."""
    known = _CAND.get(fkey)
    if known is None:
        return sorted(set(ids))
    _CAND.move_to_end(fkey)
    todo = {i for i in ids if i not in known.lengths}
    for p in phrases:
        seen = known.covered.get(p.match, set())
        todo.update(i for i in ids if i not in seen)
    return sorted(todo)


def _pick_locked(
    known: _Known, phrases: Sequence[Phrase], ids: Sequence[int],
    lengths: dict[int, int], counts: dict[int, dict[int, tuple[int, int]]],
) -> None:
    for i in ids:
        if i not in known.lengths:
            continue
        lengths[i] = known.lengths[i]
    for p in phrases:
        got = known.counts.get(p.match, {})
        counts[p.index] = {i: got[i] for i in ids if i in got}


@dataclass
class _Known:
    """One file state's rows read so far: their lengths, and per phrase (by its MATCH) the rows its counts were read for
    (``covered``) and the counts of those that hold it (a covered row with no count holds no instance)."""

    lengths: dict[int, int]
    counts: dict[str, dict[int, tuple[int, int]]]
    covered: dict[str, set[int]]

    def size(self) -> int:
        """Entries held: a length per row and a covered mark per (phrase, row); the counts are a subset of the marks."""
        return len(self.lengths) + sum(len(c) for c in self.covered.values())


_CAND: OrderedDict[tuple[Any, bytes], _Known] = OrderedDict()
#: Entries kept over every file state (:meth:`_Known.size`: a row's length, and a mark per phrase and row read for it,
#: with its counts when it holds the phrase; tens of bytes each), oldest file state out first.
_CAND_MAX = 200_000
_cand_held = 0


#: One candidate put in the in-memory index costs about as much as this many rows of a scored pass (measured, see
#: :func:`_read_candidates`); the read with the smaller estimate is taken. Both are exact, so only the time depends on it.
_SCRATCH_COST = 150


def _stream_counts(
    con: Any, totals: FileTotals, phrase: Phrase, n_hit: int, lengths: dict[int, int],
) -> dict[int, tuple[int, int]]:
    """One scored pass over the phrase's rows, keeping only the counts of the rows in ``lengths`` (nothing else held)."""
    local_idf = idf(totals.rows, n_hit)
    avgdl = totals.tokens / totals.rows
    out: dict[int, tuple[int, int]] = {}
    for rid, s_title, s_body in con.execute(
        "SELECT rowid, bm25(article_fts, 1.0, 0.0), bm25(article_fts, 0.0, 1.0) FROM article_fts"
        " WHERE article_fts MATCH :q",
        {"q": phrase.match},
    ):
        d = lengths.get(rid)
        if d is None:
            continue
        out[int(rid)] = (_count_from(float(s_title), local_idf, float(d), avgdl),
                         _count_from(float(s_body), local_idf, float(d), avgdl))
    return out


class TextMoved(Exception):
    """A candidate's indexed values, derived again from its article, do not have the length the index holds for it (a fold
    change without a re-index, another connection's folding): counts read from that text are not the index's."""


def _read_candidates(
    con: Any, phrases: Sequence[Phrase], rows: list[int], totals: FileTotals, n_hits: dict[str, int], *,
    from_text: bool = False, go_on: Callable[[], None] | None = None,
) -> tuple[dict[int, int], dict[str, dict[int, tuple[int, int]]]]:
    """The lengths of ``rows`` and every phrase's instance counts in them, by the cheaper of two exact reads (measured
    at 1M articles, 2 CPUs: a scored pass costs about 1 us per row holding the phrase, an in-memory index of the
    candidates' values about 0.15 ms per candidate): one scored pass per phrase keeping only these rows, or the
    candidates' indexed values put in a small in-memory index whose instance table is read. ``from_text``: always the
    second (row 1104 B: a page that must make no read of a prefix in the index). The values are those the index's own delete
    path relies on (``fts._indexed``: the kept segmenter output or the fold re-run from ``article_fts_norm``), and each row's
    per-column token counts in the small index must equal the index's own record, else :class:`TextMoved`. That catches a
    row the index holds other values for, unless they have the same token count in each column (an index out of step with
    its triggers, which the caller refuses separately by requiring them).

    Row 1270: a phrase the query repeats is read once; candidates holding more text or instances than the in-memory index may
    take (:data:`_SCRATCH_ARTICLE_MAX`, :data:`_SCRATCH_TEXT_MAX`, :data:`_SCRATCH_INSTANCES_MAX`; an honest library reaches one
    only with a book-length article or a page thousands of rows deep) are read by the scored pass instead, as exact, or
    refused as :class:`UnusableValue` under ``from_text``. ``go_on`` as in :func:`file_counts`."""
    lengths: dict[int, int] = {}
    counts: dict[str, dict[int, tuple[int, int]]] = {}
    for at in range(0, len(rows), _CHUNK):
        part = _ids_json(rows[at : at + _CHUNK])
        for rid, sz in con.execute(_SIZES_SQL, {"ids": part}):
            lengths[int(rid)] = _row_length(sz)
    once = list({p.match: p for p in phrases}.values())
    if from_text or sum(n_hits[p.match] for p in once) > _SCRATCH_COST * len(rows):
        try:
            return lengths, _scratch_counts(con, once, rows, from_text=from_text, go_on=go_on)
        except _TooMuch:
            if from_text:
                raise UnusableValue("the candidates hold too much text to read again") from None
    for p in once:
        if go_on is not None:
            go_on()
        counts[p.match] = _stream_counts(con, totals, p, n_hits[p.match], lengths)
    return lengths, counts


def _sqlite_version(con: Any) -> tuple[int, ...]:
    return tuple(int(x) for x in str(con.execute("SELECT sqlite_version()", {}).fetchone()[0]).split(".")[:2])


def _fill_scratch(sc: _Scratch, got: Iterable[Any], taken: int, go_on: Callable[[], None] | None) -> int:
    """Index each article of ``got`` (id, stored bytes, title, content); the bytes taken so far, ``taken`` included. The text is
    measured again as it came: a file with a table no build makes could give another size than the text it hands over."""
    for rid, size, title, content in got:
        size = max(int(size), len(title or "") + len(content or ""))
        taken += size
        if size > _SCRATCH_ARTICLE_MAX or taken > _SCRATCH_TEXT_MAX:
            raise _TooMuch
        if go_on is not None:
            go_on()
        sc.con.execute("INSERT INTO scratch_rows(rowid, title, content) VALUES (?, ?, ?)", (rid, title, content))
    return taken


def _scratch_counts(
    con: Any, phrases: Sequence[Phrase], rows: list[int], *, from_text: bool, go_on: Callable[[], None] | None,
) -> dict[str, dict[int, tuple[int, int]]]:
    """:func:`_read_candidates` by the in-memory index of the candidates' values, one article's text held at a time."""
    from src.database.fts import _indexed

    counts: dict[str, dict[int, tuple[int, int]]] = {}
    # An article past the bound is not fetched, nor folded: its stored size is looked at first. ``octet_length`` (SQLite 3.43)
    # reads no content; an older library reads the text to count its bytes (length() of a text stops at a NUL).
    new = _sqlite_version(con) >= (3, 43)
    a_title, a_content, s_title, s_content = (f"coalesce({f'octet_length({c})' if new else f'length(CAST({c} AS BLOB))'}, 0)"
                                              for c in ("a.title", "a.content", "s.title", "s.content"))
    size = f"({a_title} + {a_content} + coalesce((SELECT {s_title} + {s_content} FROM article_fts_norm s WHERE s.article_id = a.id), 0))"  # nosec B608 # the column names above
    sc = _Scratch(_tokenizer_of(con))
    try:
        taken = 0
        for at in range(0, len(rows), _CHUNK):
            part = _ids_json(rows[at : at + _CHUNK])
            with contextlib.closing(con.execute(
                f"SELECT a.id, {size}, CASE WHEN {size} <= :m THEN {_indexed('a', 'title')} END,"  # nosec B608 # module SQL
                f" CASE WHEN {size} <= :m THEN {_indexed('a', 'content')} END FROM articles a"
                " WHERE a.id IN (SELECT value FROM json_each(:ids))", {"ids": part, "m": _SCRATCH_ARTICLE_MAX},
            )) as got:  # closed when the read stops early: no statement is left open on the library's connection
                taken = _fill_scratch(sc, got, taken, go_on)
        if from_text:
            # Each column's token count, as the index's own record holds it (the same blob layout: both tables have the
            # columns title, content and the default columnsize).
            derived = {int(rid): bytes(sz or b"") for rid, sz in sc.con.execute("SELECT id, sz FROM scratch_rows_docsize")}
            held: dict[int, bytes] = {}
            for at in range(0, len(rows), _CHUNK):
                for rid, sz in con.execute(_SIZES_SQL, {"ids": _ids_json(rows[at : at + _CHUNK])}):
                    held[int(rid)] = bytes(sz or b"")
            if any(derived.get(rid) != held.get(rid) for rid in rows):
                raise TextMoved("indexed text moved")
        for p in phrases:
            col, first, text, prefix = _phrase_parts(p.match)
            found = _instances(sc, col, first, sc.tokens(text), prefix, go_on)
            counts[p.match] = {rid: (v[0], v[1]) for rid, v in found.items()}
    finally:
        sc.close()
    return counts


def _remember(
    fkey: tuple[Any, bytes], phrases: Sequence[Phrase], rows: list[int],
    fresh: tuple[dict[int, int], dict[str, dict[int, tuple[int, int]]]],
) -> _Known:
    with _ROWS_LOCK:
        return _remember_locked(fkey, phrases, rows, fresh)


def _remember_locked(
    fkey: tuple[Any, bytes], phrases: Sequence[Phrase], rows: list[int],
    fresh: tuple[dict[int, int], dict[str, dict[int, tuple[int, int]]]],
) -> _Known:
    global _cand_held
    lengths, counts = fresh
    read = set(rows)
    known = _CAND.get(fkey)
    if known is None:
        known = _Known({}, {}, {})
        _CAND[fkey] = known
    before = known.size()
    known.lengths.update(lengths)
    for p in phrases:
        known.counts.setdefault(p.match, {}).update(counts.get(p.match, {}))
        known.covered.setdefault(p.match, set()).update(read)
    _cand_held += known.size() - before
    _CAND.move_to_end(fkey)
    while _cand_held > _CAND_MAX and len(_CAND) > 1:
        _old, gone = _CAND.popitem(last=False)
        _cand_held -= gone.size()
    if _cand_held > _CAND_MAX:  # one file state past the bound on its own (many phrases searched): start it again
        _cand_held -= known.size()
        _CAND.pop(fkey, None)
    return known


_PHRASE_DOCS: OrderedDict[tuple[Any, bytes, str], int] = OrderedDict()
_PHRASE_DOCS_MAX = 100_000


def _phrase_docs(con: Any, label: Any, totals: FileTotals, phrase: Phrase) -> int:
    """FTS5's ``nHit`` for the phrase alone: its rows counted inside the index (no score, no row kept), kept per file state.
    Measured at 1M articles, 2 CPUs: 2 to 31 ms a phrase, where the scored scan took 50 to 700 ms and kept every row."""
    k = (label, totals.key, phrase.match)
    with _ROWS_LOCK:
        got = _PHRASE_DOCS.get(k)
        if got is not None:
            return got
    row = con.execute(
        "SELECT count(*) FROM (SELECT rowid FROM article_fts WHERE article_fts MATCH :q)", {"q": phrase.match}
    ).fetchone()
    n = int(row[0]) if row else 0
    with _ROWS_LOCK:
        _keep_docs_locked(k, n)
    return n


def _keep_docs_locked(k: tuple[Any, bytes, str], n: int) -> None:
    _PHRASE_DOCS[k] = n
    while len(_PHRASE_DOCS) > _PHRASE_DOCS_MAX:
        _PHRASE_DOCS.popitem(last=False)
