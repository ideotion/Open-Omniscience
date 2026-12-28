"""Row 1270: what a damaged or forged library file can make a search do in Python, or in one SQL step, is bounded.

A statement deadline stops SQL between its steps, never Python between statements. So the score's arithmetic takes no step per
counted word, a stored size or averages record longer than an index writes is refused before it is walked, a candidate's text
goes through the in-memory index only up to a bound, a repeated word is read once, and the loops left ask the request's
deadline themselves. Every refusal ranks the search another way: never a failed search, never another page."""

from __future__ import annotations

import contextlib
import random
import sqlite3
import time

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.database import fts, fts_norm, fts_top, maintenance, segment_open
from src.database import fts_top_parts as parts
from src.database import global_rank as gr
from src.database.maintenance import StatementTimeout, statement_deadline
from tests._app_engine import app_sqlite_engine
from tests.test_fts_top_parts_row1105a import _library as _parts_library
from tests.test_fts_top_row1093 import _full, _library, _same_page
from tests.test_search_relevance_one_order_row1089 import _build, _open_set, _run


def _forget_kept_rows() -> None:
    gr._CAND.clear()
    gr._cand_held = 0


@pytest.fixture(autouse=True)
def _closed():
    fts_top.STATS.clear()
    _forget_kept_rows()  # keyed by the open set's id(), which a later set may be given again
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
    for rid, bad in ((1, b"\x01" * 28), (1, "text"), (1, 9), (10, 10**13), (10, "text"), (10, bytes(2 << 20))):
        con.execute("DELETE FROM article_fts_data")
        con.execute("INSERT INTO article_fts_data VALUES (1, ?)", (b"\x02\x05\x05",))
        totals = gr.file_totals(con)
        assert totals is not None and (totals.rows, totals.tokens, len(totals.key)) == (2, 10, 64)
        con.execute("INSERT OR REPLACE INTO article_fts_data VALUES (?, ?)", (rid, bad))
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


@pytest.mark.parametrize("bound", ["_SCRATCH_ARTICLE_MAX", "_SCRATCH_TEXT_MAX", "_SCRATCH_INSTANCES_MAX"])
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
    (f"UPDATE {fts_top.TOP} SET title_n = 1000000000000", "bad_list"),
    (f"UPDATE {fts_top.TOP} SET body_n = -5", "bad_list"),
    (f"UPDATE {fts_top.TOP} SET title_n = 'x'", "bad_list"),
    (f"UPDATE {fts_top.TOP} SET title_n = 0, body_n = 0", "bad_list"),  # else dropped from the page in silence
    (f"UPDATE {fts_top.WORDS} SET bound = -1", "bad_list"),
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

    _forget_kept_rows()  # the second run must read: its set may get the first one's id()
    monkeypatch.setattr(gr, "_read_candidates", refuse)
    (ids, total2, exact, _across), = _run(split, monkeypatch, cases, with_segments=True)
    assert len(ids) == 5 and total2 == total and not exact


def test_an_article_past_the_bound_is_neither_fetched_nor_folded(tmp_path, monkeypatch):
    con, phrases, ids, totals, hits = _one_file(tmp_path, monkeypatch)
    con.execute("UPDATE articles SET content = ? WHERE id = ?", ("harbour " * 1000, ids[0]))
    totals = gr.file_totals(con)
    seen: list[tuple] = []

    def fill(_sc, got, *_a):
        seen.extend(got)
        raise gr._TooMuch

    monkeypatch.setattr(gr, "_fill_scratch", fill)
    monkeypatch.setattr(gr, "_SCRATCH_COST", 0)
    monkeypatch.setattr(gr, "_SCRATCH_ARTICLE_MAX", 5000)
    gr._read_candidates(con, phrases, ids, totals, hits)
    by_id = {r[0]: r for r in seen}
    assert by_id[ids[0]][1] >= 8000 and by_id[ids[0]][2:] == (None, None)
    assert by_id[ids[1]][2] and by_id[ids[1]][3]


@pytest.mark.parametrize("version", [(3, 40), (3, 53)])
def test_a_text_with_a_nul_is_measured_whole_on_any_sqlite(tmp_path, monkeypatch, version):
    con, phrases, ids, totals, hits = _one_file(tmp_path, monkeypatch)
    con.execute("UPDATE articles SET content = ? WHERE id = ?", ("x\0" + "harbour " * 1000, ids[0]))
    seen: list[tuple] = []
    monkeypatch.setattr(gr, "_sqlite_version", lambda _c: version)
    monkeypatch.setattr(gr, "_fill_scratch", lambda _sc, got, *_a: seen.extend(got) or 0)
    gr._scratch_counts(con, phrases, ids, from_text=False, go_on=None)
    assert {r[0]: r[1] for r in seen}[ids[0]] > 8000


def test_a_text_longer_than_its_stated_size_is_measured_as_it_came(monkeypatch):
    monkeypatch.setattr(gr, "_SCRATCH_ARTICLE_MAX", 100)
    with contextlib.closing(gr._Scratch("tokenize='unicode61'")) as sc:
        assert gr._fill_scratch(sc, [(1, 8, "t", "short")], 0, None) == 8
        with pytest.raises(gr._TooMuch):  # a table with two rows for one article can state one size and hand over the other
            gr._fill_scratch(sc, [(2, 8, "t", "word " * 50)], 0, None)


class _Asked(Exception):
    pass


def _stop_on(n: int):
    left = [n]

    def go_on() -> None:
        left[0] -= 1
        if left[0] <= 0:
            raise _Asked

    return go_on, left


def test_every_python_loop_asks_the_deadline(tmp_path, monkeypatch):
    """The hits loop asks once a phrase, the in-memory index once an article and once a word of a phrase (and inside a word's
    instances), the score once a counted word of a row: counted, so a loop that stops asking is seen."""
    con, phrases, ids, totals, hits = _one_file(tmp_path, monkeypatch)
    monkeypatch.setattr(gr, "_SCRATCH_COST", 0)
    go_on, left = _stop_on(10**9)
    gr.file_counts(con, "asked", phrases, [], go_on=go_on)
    assert 10**9 - left[0] == len(phrases)
    go_on, left = _stop_on(10**9)
    gr._read_candidates(con, phrases, ids, totals, hits, go_on=go_on)
    assert 10**9 - left[0] == len(ids) + 2  # two different words, one token each
    monkeypatch.setattr(gr, "_LOOK_EVERY", 1)
    go_on, left = _stop_on(10**9)
    gr._read_candidates(con, phrases, ids, totals, hits, go_on=go_on)
    assert 10**9 - left[0] > len(ids) + 2 + len(ids)
    fc = gr.file_counts(con, "asked", phrases, ids)
    tree, _p = gr.phrases_of(fts.build_match("harbour rail harbour", grammar=True))
    go_on, _left = _stop_on(3)
    with pytest.raises(_Asked):
        gr.score_rows(tree, phrases, fc, gr.shared_stats([fc], phrases), (4.0, 1.0), ids, go_on=go_on)


def _expires_at_the_candidate_read(monkeypatch) -> None:
    watch = maintenance.OtherConnectionWatch(time.monotonic() + 600, None)
    monkeypatch.setattr(maintenance, "other_connection_watch", lambda *_a, **_k: watch)
    real = gr._read_candidates

    def late(con, *a, **kw):
        if hasattr(con, "set_progress_handler"):
            con.set_progress_handler(None, 0)  # what stops must be a Python step, not a statement
        watch._at = 0.0
        return real(con, *a, **kw)

    monkeypatch.setattr(gr, "_read_candidates", late)


def test_the_requests_deadline_reaches_the_lists_candidate_read(tmp_path, monkeypatch):
    eng = _listed(tmp_path, monkeypatch)
    try:
        with Session(eng) as s:
            _expires_at_the_candidate_read(monkeypatch)
            with pytest.raises(StatementTimeout):
                fts_top.top_page(s, "harbour rail", 5, cap=5)
    finally:
        eng.dispose()


def test_the_requests_deadline_reaches_the_order_over_parts_and_is_no_fault_of_a_part(tmp_path, monkeypatch):
    split, _whole = _build(tmp_path, monkeypatch, 7, key=None)
    _expires_at_the_candidate_read(monkeypatch)
    moved: list[int] = []
    monkeypatch.setattr(segment_open, "bump_view", lambda: moved.append(1))
    got: list = []
    real = gr.reorder

    def reorder(*a, **kw):
        moved.clear()
        try:
            got.append(real(*a, **kw)[1])
        except StatementTimeout:
            got.append("timeout")
            raise
        finally:
            got.append(list(moved))
        return a[3], False

    monkeypatch.setattr(gr, "reorder", reorder)
    with contextlib.suppress(StatementTimeout):
        _run(split, monkeypatch, [{"query": "harbour", "offset": 0, "limit": 5}], with_segments=True)
    assert got[:2] in ([False, []], ["timeout", []]), got  # stopped, and no part marked as failed


def test_the_requests_deadline_reaches_a_page_over_parts(tmp_path, monkeypatch):
    seen: list = []
    real = gr._read_candidates

    def spy(*a, **kw):
        seen.append(kw.get("go_on"))
        return real(*a, **kw)

    monkeypatch.setattr(gr, "_read_candidates", spy)
    watch = maintenance.OtherConnectionWatch(time.monotonic() + 600, None)
    page = parts.parts_page
    monkeypatch.setattr(fts_top, "DEPTH", 12)
    split, _whole = _parts_library(tmp_path, monkeypatch, 5, random.Random(5), lists=(True, True, True))
    monkeypatch.setenv("OO_DATA_DIR", str(split))
    sset = _open_set(split, monkeypatch, None)
    eng = app_sqlite_engine(split / "open_omniscience.db")
    try:
        with Session(eng) as s:
            for w in ("harbour", "rail"):
                fts_top.build_term(s, w)
            s.commit()
            for q in ("harbour rail", "harbour OR rail", "harbour"):
                plan = fts_top.plan_of(s, fts.build_match(q, grammar=True))
                if plan is not None:
                    page(s, sset, plan, 5, watch=watch)
    finally:
        eng.dispose()
    assert seen and all(callable(g) for g in seen)
    watch._at = 0.0
    with pytest.raises(StatementTimeout):
        seen[0]()


def test_a_page_with_weights_that_round_is_ranked_as_before_past_the_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_BM25_TITLE_WEIGHT", "2.5")
    eng = _listed(tmp_path, monkeypatch)
    try:
        with Session(eng) as s:
            assert fts_top.top_page(s, "harbour rail", 5, cap=5) is not None
            monkeypatch.setattr(gr, "_PAGE_STEPS_MAX", 3)
            fts_top.STATS.clear()
            assert fts_top.top_page(s, "harbour rail", 5, cap=5) is None and fts_top.STATS["bad_value"] == 1
    finally:
        eng.dispose()


def test_a_tokenizer_that_cannot_be_made_closes_the_in_memory_index(monkeypatch):
    made: list = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: made.append(real(*a, **k)) or made[-1])
    with pytest.raises(sqlite3.OperationalError):
        gr._Scratch("tokenize='no_such_tokenizer'")
    with pytest.raises(sqlite3.ProgrammingError):
        made[0].execute("SELECT 1")
