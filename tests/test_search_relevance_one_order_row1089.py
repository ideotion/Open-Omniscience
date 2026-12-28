"""Row 1089 (R1047): a relevance list over the shared file and its segments is in the order one file would give.

``global_rank`` scores the candidates again with the whole library's statistics, by FTS5's own formula. The tests:

- on one file, the rebuilt score of every match equals FTS5's ``bm25()`` (bit for bit, or to 1e-13 where SQLite fuses multiply-add), for every query form the compiler
  writes except NEAR (AND, OR, NOT, phrases, prefixes, the title filter, a NOT under an OR, a repeated word);
- the same articles split over the shared file and two segments, plaintext and encrypted, give the one-file order on every
  page (past the re-scored depth too), with a language filter, and the list then carries no R1045 sentence;
- with the depth made small, the bound sends a file to the full re-score, and the order is still exact;
- a NEAR query keeps each file's order and the sentence, with the same set of results;
- the per-phrase counts kept for a file are read again after a write to it.
"""

from __future__ import annotations

import math
import random
import sqlite3
from pathlib import Path

import pytest

import tests.test_search_golden_one_file_vs_split_row1083 as g
from src.database import fts_norm, segment_open, segment_write
from src.database import global_rank as gr
from tests._app_engine import app_sqlite_engine

_KEY = "correct horse battery staple 1089"
_PER_FILE = 260
# Every form the article grammar compiles to, NEAR aside (module text of ``global_rank``).
_QUERIES = [
    "harbour", "rail", "harbour rail", '"grain wheat"', "harbour OR rail", "harbour NOT rail", "har*", "price index",
    "(harbour OR rail) NOT storm", "harbour OR (grain AND wheat)", "title:harbour", "title:har*", "title:port rail",
    "(harbour NOT rail) OR storm", "harbour harbour", "w3 OR crane", "source:eight harbour", "tag:ports grain",
]
_PAGES = [(0, 10), (0, 50), (190, 20), (300, 40), (0, None)]


@pytest.fixture(autouse=True)
def _closed_after():
    yield
    segment_open.close_all()


def _build(tmp_path: Path, monkeypatch, seed: int, *, key: str | None) -> tuple[Path, Path]:
    """As row 1083's builder, with ``_PER_FILE`` articles a file and, with ``key``, keyed (sqlcipher) segment files."""
    rng = random.Random(seed)
    batches = [g._articles(rng, _PER_FILE) for _ in range(3)]
    split = tmp_path / "split"
    con = g._store(split, monkeypatch)
    if key is not None:
        monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: True)
    everything = list(zip(g._insert_shared(con, [(None, a) for a in batches[0]]), batches[0], strict=True))
    w = segment_write.open_writer(con, key=key)
    for n, batch in enumerate(batches[1:], start=1):
        if n > 1:
            w = segment_write.rollover(w, key=key)
        with w.transaction() as t:
            ids = t.add_articles(batch)
            t.add_rows("keyword_mentions", [m for aid, a in zip(ids, batch, strict=True) for m in g._mentions(rng, aid, a)])
        everything += list(zip(ids, batch, strict=True))
    w.close()
    con.close()
    segment_open.close_all()
    if key is not None:
        assert b"SQLite format 3" not in (split / "corpus" / "seg-1.db").read_bytes()[:16]
    whole = tmp_path / "whole"
    con = g._store(whole, monkeypatch)
    g._insert_shared(con, everything)
    con.close()
    return split, whole


def _open_set(d: Path, monkeypatch, key: str | None):
    if key is None:
        return g._open(d)
    from src.database import segments as sg

    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: True)  # the whole store's builder set it back
    shared = sqlite3.connect(d / "open_omniscience.db")
    try:
        sset = segment_open.SegmentSet(segments=segment_open.SegmentSet.wanted(sg.registry(shared)))
    finally:
        shared.close()
    sset.open_all(key=key)
    assert not sset._unavailable, sset._unavailable
    monkeypatch.setattr(segment_open, "_CURRENT", sset)
    return sset


def _run(d: Path, monkeypatch, cases: list[dict], *, with_segments: bool, key: str | None = None) -> list[tuple]:
    from sqlalchemy.orm import Session

    from src.api.main import _across_parts, _query_articles

    monkeypatch.setenv("OO_DATA_DIR", str(d))
    import src.api.unlock as unlock

    monkeypatch.setattr(unlock, "main_db_path", lambda **_: d / "open_omniscience.db")
    segment_open.close_all()
    sset = _open_set(d, monkeypatch, key) if with_segments else None
    eng = app_sqlite_engine(d / "open_omniscience.db")
    out = []
    try:
        with Session(eng) as s:
            for c in cases:
                kw = dict(c)
                cov: dict = {}
                rows, total = _query_articles(
                    s, query=kw.pop("query"), source=kw.pop("source", None), start_date=None, end_date=None,
                    language=kw.pop("language", None), tags=kw.pop("tags", None), offset=kw.pop("offset", 0),
                    limit=kw.pop("limit", None), coverage=cov, **kw,
                )
                if with_segments:
                    assert cov.get("searched") == cov.get("total") == 2, (c, cov)
                out.append(([r.id for r in rows], total, bool(cov.get("relevance_exact")), _across_parts(cov)))
    finally:
        eng.dispose()
        if sset is not None and key is not None:
            sset.close()
        segment_open.close_all()
    return out


def _cases(queries=_QUERIES) -> list[dict]:
    out = [{"query": q, "offset": o, "limit": n} for q in queries for o, n in _PAGES]
    out += [{"query": q, "language": "en", "offset": 0, "limit": 30} for q in ("harbour", "harbour OR rail", "har*")]
    return out


#: How far the rebuilt score may stand from FTS5's own: a few units in the last place. Where SQLite is built to fuse a
#: multiply and an add into one rounding (clang's default on arm64, so macOS), ``bm25()`` and the same arithmetic done
#: in Python round differently at the 16th digit; elsewhere they agree bit for bit.
_ULPS = 1e-13


def _same_scores(got: list[float], want: list[float]) -> bool:
    if len(got) != len(want):
        return False
    return all(math.isclose(a, b, rel_tol=_ULPS, abs_tol=0.0) for a, b in zip(got, want, strict=True))


def _same_order(got: list[int], want: list[int], score: dict[int, float]) -> bool:
    """The one-file order, where two rows may change places only when their scores agree to the last digits."""
    if len(got) != len(want):
        return False
    return all(
        a == b or math.isclose(score[a], score[b], rel_tol=_ULPS * 10, abs_tol=0.0)
        for a, b in zip(got, want, strict=True)
    )


def test_the_rebuilt_score_is_fts5s_own_bit_for_bit(tmp_path, monkeypatch):
    """On one file the library's statistics are the file's: the rebuilt score must be ``bm25()`` itself, every row (to
    the last few digits where SQLite fuses multiply-add, see :data:`_ULPS`)."""
    from src.database import fts

    _split, whole = _build(tmp_path, monkeypatch, 1089, key=None)
    con = sqlite3.connect(whole / "open_omniscience.db")
    fts_norm.register(con)  # the app's connections carry it; the candidates' indexed values use it
    wt, wb = fts._bm25_weights()
    try:
        for q in _QUERIES:
            if ":" in q and not q.startswith("title:"):
                continue
            match = fts.build_match(q, grammar=True)
            tree, phrases = gr.phrases_of(match)
            positive = [p for p in phrases if p.index not in gr._negated(tree)]
            native = con.execute(
                "SELECT rowid, bm25(article_fts, ?, ?) FROM article_fts WHERE article_fts MATCH ?"
                " ORDER BY bm25(article_fts, ?, ?), rowid", (wt, wb, match, wt, wb),
            ).fetchall()
            assert native, q
            ids = [int(r) for r, _s in native]
            fc = gr.file_counts(con, ("one", 1089), phrases, ids)
            assert fc is not None
            got = gr.score_rows(tree, phrases, fc, gr.shared_stats([fc], positive), (wt, wb), ids)
            assert _same_scores([got[i] for i in ids], [float(s) for _r, s in native]), q
    finally:
        con.close()


def _one_file_scores(whole, key, queries) -> dict[str, dict[int, float]]:
    """FTS5's own score of every matching row of the one-file store, per query (to tell a near-tie from a wrong order)."""
    from src.database import fts

    eng = app_sqlite_engine(whole / "open_omniscience.db")
    wt, wb = fts._bm25_weights()
    out: dict[str, dict[int, float]] = {}
    try:
        with eng.connect() as con:
            for q in queries:
                match = fts.build_match(q, grammar=True)
                rows = con.exec_driver_sql(
                    "SELECT rowid, bm25(article_fts, ?, ?) FROM article_fts WHERE article_fts MATCH ?", (wt, wb, match),
                ).fetchall()
                out[q] = {int(r): float(v) for r, v in rows}
    finally:
        eng.dispose()
    return out


@pytest.mark.parametrize("key", [None, _KEY], ids=["plaintext", "encrypted"])
def test_the_split_relevance_order_is_the_one_file_order(tmp_path, monkeypatch, key):
    split, whole = _build(tmp_path, monkeypatch, 409, key=key)
    cases = _cases()
    want = _run(whole, monkeypatch, cases, with_segments=False)
    got = _run(split, monkeypatch, cases, with_segments=True, key=key)
    scores = _one_file_scores(whole, key, {c["query"] for c in cases})
    for c, (w_ids, w_total, _we, _wa), (s_ids, s_total, exact, across) in zip(cases, want, got, strict=True):
        assert s_total == w_total, c
        assert _same_order(s_ids, w_ids, scores[c["query"]]), c
        if w_total:
            assert exact and not across, c  # no R1045 sentence: the order is the one file's


def test_a_small_depth_sends_files_to_the_full_rescore_and_stays_exact(tmp_path, monkeypatch):
    split, whole = _build(tmp_path, monkeypatch, 7, key=None)
    monkeypatch.setattr(gr, "MIN_DEPTH", 3)
    fallbacks: list[int] = []
    real = gr.file_counts

    def spy(con, label, phrases, ids, **kw):
        fallbacks.append(len(ids))
        return real(con, label, phrases, ids, **kw)

    monkeypatch.setattr(gr, "file_counts", spy)
    cases = [{"query": q, "offset": 0, "limit": 5} for q in ("harbour", "harbour OR rail", "har*", "price index")]
    want = _run(whole, monkeypatch, cases, with_segments=False)
    calls_before = len(fallbacks)
    got = _run(split, monkeypatch, cases, with_segments=True)
    assert [x[0] for x in got] == [x[0] for x in want]
    assert all(x[2] for x in got)
    # three reads a search (shared + 2 segments) when the bound holds; more when a file went to the full re-score
    assert len(fallbacks) - calls_before > 3 * len(cases)


def test_a_near_query_keeps_each_files_order_and_says_so(tmp_path, monkeypatch):
    split, whole = _build(tmp_path, monkeypatch, 1083, key=None)
    cases = [{"query": "NEAR(harbour rail, 5)", "offset": 0, "limit": None}]
    (w_ids, w_total, _we, _wa), = _run(whole, monkeypatch, cases, with_segments=False)
    (s_ids, s_total, exact, across), = _run(split, monkeypatch, cases, with_segments=True)
    assert w_total and s_total == w_total and set(s_ids) == set(w_ids)
    assert not exact and across


def test_a_files_kept_counts_are_read_again_after_a_write():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE VIRTUAL TABLE article_fts USING fts5(title, content)")
    con.execute("INSERT INTO article_fts(rowid, title, content) VALUES (1, 'harbour', 'x'), (2, 'rail', 'y')")
    con.commit()
    ph = [gr.Phrase(0, '"harbour"')]
    t1 = gr.file_totals(con)
    assert t1 is not None and gr.phrase_hits(con, "f", t1, ph) == {0: 1}
    con.execute("INSERT INTO article_fts(rowid, title, content) VALUES (3, 'harbour', 'z')")
    con.execute("DELETE FROM article_fts WHERE rowid = 2")
    con.commit()
    t2 = gr.file_totals(con)
    assert t2 is not None and t2.key != t1.key and t2.rows == 2
    assert gr.phrase_hits(con, "f", t2, ph) == {0: 2}


@pytest.mark.parametrize("match", ['NEAR("a" "b", 3)', '("x" OR NEAR("a" "b", 3))'])
def test_near_is_not_covered(match):
    with pytest.raises(gr.NotCovered):
        gr.phrases_of(match)


def test_the_phrases_are_numbered_as_fts5_numbers_them():
    q = '(title : ("a" OR "b c") AND "d"*) NOT ((title : ^ "e"*))'
    p = gr._Parser(gr._tokens(q))
    tree, ph = p.parse(), p.phrases
    assert [x.match for x in ph] == ['title : "a"', 'title : "b c"', '"d"*', 'title : ^ "e"*']
    assert gr._negated(tree) == {3}
    with pytest.raises(gr.NotCovered):  # its title filter sits under an AND that is not the root
        gr.phrases_of(q)


@pytest.mark.parametrize("match", [
    '"delta" OR (title : ("eps") AND ("zeta" OR "gamma"))',  # the Opus read's minimal case
    '"alpha" OR ("beta gamma" AND ("delta" OR "eps"))',
    '("a" AND ^ "b") OR "c"',
])
def test_a_position_checked_phrase_under_a_nested_and_is_not_covered(match):
    """FTS5 empties the position lists under an AND that misses a row, phrases already on a later row included, so their
    instances there do not count: the module cannot follow that, and such a query keeps each file's order."""
    with pytest.raises(gr.NotCovered):
        gr.phrases_of(match)


def test_every_covered_query_form_scores_as_fts5_does_random_queries(tmp_path, monkeypatch):
    """A fuzz on one file: random queries mixing the title filter, prefixes, quoted phrases, OR, NOT and groups, compiled
    by the app. Each one the module covers scores exactly as ``bm25()`` (the Opus read found 401 of 1,500 such queries
    differing before nested ANDs with position-checked phrases were left out)."""
    from src.database import fts

    _split, whole = _build(tmp_path, monkeypatch, 1092, key=None)
    con = sqlite3.connect(whole / "open_omniscience.db")
    fts_norm.register(con)  # the app's connections carry it; the candidates' indexed values use it
    wt, wb = fts._bm25_weights()
    rng = random.Random(20261217)
    words = ["harbour", "rail", "storm", "grain", "wheat", "price", "index", "port", "crane", "w3", "w7", "w12"]

    def term() -> str:
        w = rng.choice(words)
        k = rng.random()
        if k < 0.2:
            return "title:" + w
        if k < 0.3:
            return w[:3] + "*"
        if k < 0.45:
            return '"' + w + " " + rng.choice(words) + '"'
        return w

    def expr(depth: int) -> str:
        if depth == 0 or rng.random() < 0.35:
            return term()
        op = rng.choice([" ", " OR ", " NOT "])
        return "(" + expr(depth - 1) + op + expr(depth - 1) + ")"

    covered = 0
    try:
        for _ in range(400):
            q = expr(3)
            match = fts.build_match(q, grammar=True)
            if not match:
                continue
            try:
                tree, phrases = gr.phrases_of(match)
            except gr.NotCovered:
                continue
            native = con.execute(
                "SELECT rowid, bm25(article_fts, ?, ?) FROM article_fts WHERE article_fts MATCH ?", (wt, wb, match),
            ).fetchall()
            if not native:
                continue
            positive = [p for p in phrases if p.index not in gr._negated(tree)]
            if not positive:
                continue
            ids = [int(r) for r, _s in native]
            fc = gr.file_counts(con, ("fuzz", 1092), phrases, ids)
            assert fc is not None
            got = gr.score_rows(tree, phrases, fc, gr.shared_stats([fc], positive), (wt, wb), ids)
            assert _same_scores([got[i] for i in ids], [float(x) for _r, x in native]), (q, match)
            covered += 1
    finally:
        con.close()
    assert covered >= 100, covered


def test_the_self_check_refuses_exact_when_a_files_own_score_is_not_reproduced(tmp_path, monkeypatch):
    """With the nested-AND rule switched off, a query the module scores wrongly is still never called exact: each file's
    own statistics must give back the score the search returned, and here they do not."""
    split, _whole = _build(tmp_path, monkeypatch, 409, key=None)
    monkeypatch.setattr(gr, "_zeroed_under_and", lambda *a, **k: False)
    real = gr.score_rows

    def off(tree, phrases, fc, shared, weights, ids, **kw):
        out = real(tree, phrases, fc, shared, weights, ids, **kw)
        return {i: v * 1.5 for i, v in out.items()}  # as a wrong reproduction would

    monkeypatch.setattr(gr, "score_rows", off)
    (ids, total, exact, across), = _run(split, monkeypatch, [{"query": "harbour", "offset": 0, "limit": 10}],
                                         with_segments=True)
    assert total and not exact and across


def test_a_capped_list_is_exact_on_the_page_only_when_the_rows_past_the_cap_cannot_reach_it(tmp_path, monkeypatch):
    """R864's cap leaves rows out in every file; they are bounded by the cap's last score, and the order is called exact
    only when none of them could reach the page. When it is called exact, it is the one-file page."""
    import src.api.main as main_mod
    from src.database import fts

    split, whole = _build(tmp_path, monkeypatch, 409, key=None)
    monkeypatch.setattr(fts, "_MAX_CANDIDATES", 120)
    monkeypatch.setattr(main_mod, "_MAX_FTS_CANDIDATES", 120)
    cases = [{"query": q, "offset": 0, "limit": 10} for q in ("harbour", "rail", "harbour OR rail", "har*", "w3 OR crane")]
    want = _run(whole, monkeypatch, cases, with_segments=False)
    got = _run(split, monkeypatch, cases, with_segments=True)
    exact_seen = 0
    for c, (w_ids, _wt, _we, _wa), (s_ids, _st, exact, across) in zip(cases, want, got, strict=True):
        if exact:
            exact_seen += 1
            assert s_ids == w_ids and not across, c
        else:
            assert across, c  # not exact: the sentence stays
    assert exact_seen, "the bound holds for some capped list"


def test_near_ties_are_listed_by_article_number_and_do_not_chain():
    """Plan 12-17: scores within TIE are one tie (lowest id first) so a page is the same on every computer; a run is
    anchored on its first row, and anything further apart keeps its score order."""
    base = -3.0
    near = base * (1 + gr.TIE / 4)  # within TIE of base, and better (more negative)
    far = base * (1 + 1e-9)
    assert gr._tie_sorted({9: near, 2: base, 5: far}) == [5, 2, 9]
    assert gr._tie_sorted({1: -2.0, 2: -2.0, 3: -1.0}) == [1, 2, 3]
    step = base * gr.TIE * 0.6  # each next row within TIE of the one before, the third not of the first
    chain = {30: base, 20: base - step, 10: base - 2 * step}
    assert gr._tie_sorted(chain) == [20, 30, 10]  # 30 and 20 tie (by id), 10 is past TIE from 30: after
    assert not _same_order([1, 2], [2, 1], {1: -3.0, 2: -2.0})  # a real difference still fails the order test
