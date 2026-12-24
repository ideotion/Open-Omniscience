"""Row 1270: what a damaged or forged library file can make a search do in Python, or in one SQL step, is bounded.

A statement deadline stops SQL between its steps, never Python between statements. So the score's arithmetic takes no step per
counted word, a stored size or averages record longer than an index writes is refused before it is walked, a candidate's text
goes through the in-memory index only up to a bound, a repeated word is read once, and the loops left ask the request's
deadline themselves. Every refusal ranks the search another way: never a failed search, never another page."""

from __future__ import annotations

import random
import sqlite3
import time

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.database import fts, fts_norm, fts_top, segment_open
from src.database import global_rank as gr
from src.database.maintenance import StatementTimeout, statement_deadline
from tests.test_fts_top_row1093 import _full, _library, _same_page
from tests.test_search_relevance_one_order_row1089 import _build, _run


@pytest.fixture(autouse=True)
def _closed():
    fts_top.STATS.clear()
    yield
    segment_open.close_all()


def _loop(title: int, body: int, w: tuple[float, float]) -> float:
    a = 0.0
    for _ in range(title):
        a += w[0]
    for _ in range(body):
        a += w[1]
    return a


@pytest.mark.parametrize("w", [(4.0, 1.0), (1.0, 0.0), (0.0, 1.0), (10.0, 3.0), (2.5, 0.1), (0.3, 0.7)])
def test_the_frequency_is_the_one_added_instance_by_instance(w):
    rng = random.Random(1)
    for _ in range(300):
        t, b = rng.randint(0, 40), rng.randint(0, 3000)
        assert gr._freq(t, b, w) == _loop(t, b, w)


def test_a_count_no_article_has_takes_no_step_per_word():
    t0 = time.monotonic()
    assert gr._freq(10**12, 10**12, (4.0, 1.0)) == 5e12
    with pytest.raises(gr.UnusableValue):  # past 2^53 the product is not the additions: never looped over
        gr._freq(10**17, 0, (4.0, 1.0))
    with pytest.raises(gr.UnusableValue):  # weights that round: one step a word, so refused
        gr._freq(0, 10**12, (4.0, 0.1))
    assert time.monotonic() - t0 < 1.0


def test_one_pages_scoring_shares_one_budget(monkeypatch):
    monkeypatch.setattr(gr, "_PAGE_STEPS_MAX", 100)
    with gr.scoring_budget():
        gr._freq(0, 60, (4.0, 0.1))
        with pytest.raises(gr.UnusableValue):
            gr._freq(0, 60, (4.0, 0.1))
        gr._freq(0, 10**6, (4.0, 1.0))  # whole-number weights spend nothing
    gr._freq(0, 200, (4.0, 0.1))  # outside a page nothing is counted


def test_a_blob_longer_than_an_index_writes_is_refused_before_it_is_walked():
    assert gr._row_length(b"\x02\x05") == 7
    assert gr._row_length(None) == 0
    for bad in (b"\x01" * 19, 7, "text"):
        with pytest.raises(gr.UnusableValue):
            gr._row_length(bad)
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE article_fts_data(id INTEGER PRIMARY KEY, block)")
    for bad in (b"\x01" * 28, "text", 9):
        con.execute("INSERT OR REPLACE INTO article_fts_data VALUES (1, ?)", (bad,))
        with pytest.raises(gr.UnusableValue):
            gr.file_totals(con)


def _one_file(tmp_path, monkeypatch):
    _s, whole = _build(tmp_path, monkeypatch, 1270, key=None)
    con = sqlite3.connect(whole / "open_omniscience.db")
    fts_norm.register(con)
    _t, phrases = gr.phrases_of(fts.build_match("harbour rail harbour", grammar=True))
    assert len(phrases) == 3
    ids = sorted(int(r[0]) for r in con.execute("SELECT rowid FROM article_fts WHERE article_fts MATCH 'harbour'"))[:60]
    totals = gr.file_totals(con)
    hits = {p.match: gr._phrase_docs(con, "one", totals, p) for p in phrases}
    return con, phrases, ids, totals, hits


def test_a_repeated_word_is_read_once(tmp_path, monkeypatch):
    con, phrases, ids, totals, hits = _one_file(tmp_path, monkeypatch)
    streamed: list[str] = []
    real = gr._stream_counts
    monkeypatch.setattr(gr, "_stream_counts", lambda c, t, p, n, ln: streamed.append(p.match) or real(c, t, p, n, ln))
    monkeypatch.setattr(gr, "_SCRATCH_COST", 10**9)
    a = gr._read_candidates(con, phrases, ids, totals, hits)
    assert sorted(streamed) == sorted({p.match for p in phrases})
    walked: list[tuple] = []
    inst = gr._instances
    monkeypatch.setattr(gr, "_instances", lambda sc, *r: walked.append(tuple(r[2])) or inst(sc, *r))
    monkeypatch.setattr(gr, "_SCRATCH_COST", 0)
    b = gr._read_candidates(con, phrases, ids, totals, hits)
    assert len(walked) == len(set(walked)) == 2
    assert a == b and any(a[1].values())


@pytest.mark.parametrize("bound", ["_SCRATCH_TEXT_MAX", "_SCRATCH_INSTANCES_MAX"])
def test_too_much_text_or_too_many_instances_go_to_the_scored_pass(tmp_path, monkeypatch, bound):
    con, phrases, ids, totals, hits = _one_file(tmp_path, monkeypatch)
    monkeypatch.setattr(gr, "_SCRATCH_COST", 0)
    monkeypatch.setattr(gr, "_LOOK_EVERY", 1)
    want = gr._read_candidates(con, phrases, ids, totals, hits)
    streamed: list[str] = []
    real = gr._stream_counts
    monkeypatch.setattr(gr, "_stream_counts", lambda c, t, p, n, ln: streamed.append(p.match) or real(c, t, p, n, ln))
    monkeypatch.setattr(gr, bound, 5)
    assert gr._read_candidates(con, phrases, ids, totals, hits) == want  # the same counts, the other way
    assert streamed
    with pytest.raises(gr.UnusableValue):  # a page that may make no read of the word in the index has no other way
        gr._read_candidates(con, phrases, ids, totals, hits, from_text=True)


@pytest.mark.parametrize("cost", [0, 10**9])
def test_the_candidate_read_stops_at_the_deadline_between_steps(tmp_path, monkeypatch, cost):
    con, phrases, ids, totals, hits = _one_file(tmp_path, monkeypatch)
    monkeypatch.setattr(gr, "_SCRATCH_COST", cost)

    def stop() -> None:
        raise StatementTimeout("past the deadline")

    with pytest.raises(StatementTimeout):
        gr._read_candidates(con, phrases, ids, totals, hits, go_on=stop)
    with pytest.raises(StatementTimeout):
        gr.file_counts(con, "one", phrases, ids, go_on=stop)


def _listed(tmp_path, monkeypatch):
    monkeypatch.setattr(fts_top, "MAX_DRIFT", 10.0)
    monkeypatch.setattr(fts_top, "MAX_READS", 10_000)
    monkeypatch.setattr(fts_top, "DEPTH", 25)
    _rng, eng = _library(tmp_path, monkeypatch, 3)
    with Session(eng) as s:
        for w in ("harbour", "rail"):
            assert fts_top.build_term(s, w)
        s.commit()
    return eng


@pytest.mark.parametrize(("sql", "reason"), [
    (f"UPDATE {fts_top.TOP} SET title_n = 1000000000000", None),
    (f"UPDATE {fts_top.TOP} SET body_n = -5", "bad_list"),
    (f"UPDATE {fts_top.TOP} SET title_n = 'x'", "bad_value"),
    (f"UPDATE {fts_top.WORDS} SET depth = 1000000000", "bad_list"),
    (f"UPDATE {fts_top.WORDS} SET n = 1000000000", "bad_list"),
    (f"UPDATE {fts_top.WORDS} SET n = -1", "bad_list"),
    (f"UPDATE {fts_top.WORDS} SET n = n - 1", "moved"),
    ("UPDATE article_fts_docsize SET sz = zeroblob(1000000)", "bad_value"),
    ("UPDATE article_fts_data SET block = zeroblob(1000000) WHERE id = 1", "bad_value"),
    ("UPDATE article_fts_data SET block = x'0a0000' WHERE id = 1", "bad_value"),  # no token over rows with words
])
def test_a_one_file_library_with_forged_values_never_hangs_or_fails_the_search(tmp_path, monkeypatch, sql, reason):
    eng = _listed(tmp_path, monkeypatch)
    try:
        with Session(eng) as s:
            assert fts_top.top_page(s, "harbour rail", 5, cap=5) is not None  # honest: the lists answer
            s.execute(text(sql))
            s.commit()
            fts_top.STATS.clear()
            t0 = time.monotonic()
            got = fts_top.top_page(s, "harbour rail", 5, cap=5)
            assert time.monotonic() - t0 < 5.0
            if reason is not None:
                assert got is None and fts_top.STATS[reason] >= 1, dict(fts_top.STATS)
    finally:
        eng.dispose()


def test_a_query_that_cannot_be_read_is_still_refused_not_ranked_another_way(tmp_path, monkeypatch):
    eng = _listed(tmp_path, monkeypatch)
    try:
        with Session(eng) as s, pytest.raises(fts.SearchQueryError):
            fts_top.top_page(s, "(harbour", 5, cap=5)
    finally:
        eng.dispose()


def test_an_honest_page_is_unchanged_under_a_deadline(tmp_path, monkeypatch):
    eng = _listed(tmp_path, monkeypatch)
    try:
        with Session(eng) as s, statement_deadline(s, seconds=60):
            for q in ("harbour", "harbour rail", "harbour harbour rail"):
                got = fts_top.top_page(s, q, 5, cap=5)
                if q == "harbour harbour rail" and got is None:
                    continue  # its bound may not be met: the full ranking answers
                assert got is not None, q
                assert _same_page(got, _full(s, fts.build_match(q, grammar=True), 5)), q
    finally:
        eng.dispose()


def test_a_refused_read_leaves_the_order_over_parts_as_it_was_and_says_so(tmp_path, monkeypatch):
    split, _whole = _build(tmp_path, monkeypatch, 7, key=None)
    cases = [{"query": "harbour", "offset": 0, "limit": 5}]
    (_ids, total, exact, _across), = _run(split, monkeypatch, cases, with_segments=True)
    assert exact

    def refuse(*_a, **_k):
        raise gr.UnusableValue("a forged size")

    monkeypatch.setattr(gr, "_read_candidates", refuse)
    (ids, total2, exact, _across), = _run(split, monkeypatch, cases, with_segments=True)
    assert len(ids) == 5 and total2 == total and not exact
