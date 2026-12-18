"""Row 1093 (R1049, R1057): the per-word top lists give the full ranking's page or nothing.

The fuzz test builds lists, then moves the library under them (new articles, deleted ones, rewritten ones, enough to change
every word's IDF and the average length) and compares every page the lists answer with FTS5's own ranked query. It also runs
with the bound check switched off and must then see a wrong page, so the check is what keeps the pages exact (Plan's
condition (b))."""

from __future__ import annotations

import random
import sqlite3
import threading
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

import tests.test_search_golden_one_file_vs_split_row1083 as g
from src.database import fts, fts_top, segment_open
from tests._app_engine import app_sqlite_engine

_WORDS = ["harbour", "port", "crane", "pilot", "fee", "rail", "freight", "strike", "tariff", "grain"]


@pytest.fixture(autouse=True)
def _small(monkeypatch):
    monkeypatch.setattr(fts_top, "DEPTH", 25)
    monkeypatch.setattr(fts_top, "MAX_DRIFT", 10.0)
    monkeypatch.setattr(fts_top, "MAX_TAIL_FRACTION", 1.0)
    monkeypatch.setattr(fts_top, "MAX_READS", 10_000)
    fts_top.STATS.clear()
    yield
    segment_open.close_all()


def _library(tmp_path: Path, monkeypatch, seed: int, n: int = 500):
    rng = random.Random(seed)
    d = tmp_path / f"lib{seed}"
    con = g._store(d, monkeypatch)
    g._insert_shared(con, [(None, a) for a in g._articles(rng, n)])
    con.close()
    eng = app_sqlite_engine(d / "open_omniscience.db")
    return rng, eng


def _full(s: Session, match: str, k: int) -> list[tuple[int, float]]:
    sql, b = fts._ranked_sql(match, "", {}, weights=None, exclude_quarantined=True, limit=k, with_score=True)
    return [(int(r[0]), float(r[1])) for r in s.execute(text(sql), b).fetchall()]


def _same_page(got: list[int], full: list[tuple[int, float]]) -> bool:
    """Equal, or different only by swaps of rows whose scores tie to the 13th digit (R1047: fused multiply-add)."""
    want = [i for i, _ in full]
    if got == want:
        return True
    if sorted(got) != sorted(want):
        return False
    score = dict(full)
    return all(abs(score[a] - score[b]) <= 1e-13 * abs(score[b]) for a, b in zip(got, want, strict=True) if a != b)


_PREFIXES = ["harb*", "cran*", "pilo*", "rai*", "freig*"]  # row 1104: each covers one word of the synthetic vocabulary


def _queries(rng: random.Random) -> list[str]:
    qs = list(_WORDS) + _PREFIXES + ["harb* rai*", "pilo* OR freig*", "harbour cran*", "harb* harbour"]
    for _ in range(25):
        a, b = rng.sample(_WORDS, 2)
        qs.append(f"{a} {b}")
        qs.append(f"{a} OR {b}")
    return qs


def _move(s: Session, rng: random.Random, n_new: int) -> None:
    """New articles (above the watermark), deleted ones and rewritten ones (logged by the triggers)."""
    con_path = Path(s.get_bind().url.database)
    s.commit()
    con = sqlite3.connect(con_path)
    con.close()
    g._insert_shared(sqlite3.connect(con_path), [(None, a) for a in g._articles(rng, n_new)])
    ids = [int(r[0]) for r in s.execute(text("SELECT id FROM articles ORDER BY id")).fetchall()]
    for i in rng.sample(ids[:300], 30):
        s.execute(text("DELETE FROM keyword_mentions WHERE article_id = :i"), {"i": i})
        s.execute(text("DELETE FROM articles WHERE id = :i"), {"i": i})
    left = [int(r[0]) for r in s.execute(text("SELECT id FROM articles WHERE id <= 300")).fetchall()]
    for i in rng.sample(left, 15):
        s.execute(text("UPDATE articles SET content = :c WHERE id = :i"),
                  {"c": " ".join(rng.choice(_WORDS) for _ in range(rng.randint(5, 60))), "i": i})
    s.commit()


def _run(tmp_path, monkeypatch, seed: int, *, check: bool, prefixed: list | None = None) -> tuple[int, int]:
    rng, eng = _library(tmp_path, monkeypatch, seed)
    used = wrong = 0
    with Session(eng) as s:
        for w in _WORDS:
            assert fts_top.build_term(s, w)
        _move(s, rng, 120)
        gate = fts._user_gate()
        for q in _queries(rng):
            match = fts.build_match(q, grammar=True)
            plan = fts_top.plan_of(s, match)
            assert plan is not None, q
            for k in (1, 3, 5, 10, 25):
                got = fts_top.page(s, plan, k, gate=gate, check_bound=check)
                s.rollback()
                if got is None:
                    continue
                used += 1
                if prefixed is not None and plan.prefixes:
                    prefixed.append(len(plan.prefixes))
                if not _same_page(got, _full(s, match, k)):
                    wrong += 1
    eng.dispose()
    return used, wrong


@pytest.mark.parametrize("depth", [3, 25])
@pytest.mark.parametrize("seed", [3, 11, 29])
def test_every_page_the_lists_answer_is_the_full_rankings_page(tmp_path, monkeypatch, seed, depth):
    monkeypatch.setattr(fts_top, "DEPTH", depth)
    prefixed: list[int] = []
    used, wrong = _run(tmp_path, monkeypatch, seed, check=True, prefixed=prefixed)
    assert wrong == 0
    if depth > 5:  # row 1104: prefix pages are answered too, a query of two prefixes among them
        assert prefixed and max(prefixed) >= 2
    assert used > (5 if depth < 5 else 20)  # the lists do answer, not only fall back


def test_without_the_bound_check_a_wrong_page_is_seen(tmp_path, monkeypatch):
    """The check is what keeps the pages exact: switched off, the moved library yields a page that is not the full one
    (shallow lists, so rows in no list do reach the page)."""
    monkeypatch.setattr(fts_top, "DEPTH", 3)
    wrong = 0
    for seed in (3, 11, 29):
        wrong += _run(tmp_path, monkeypatch, seed, check=False)[1]
    assert wrong > 0


def test_a_quiet_library_answers_from_the_lists(tmp_path, monkeypatch):
    rng, eng = _library(tmp_path, monkeypatch, 5)
    with Session(eng) as s:
        assert fts_top.build_term(s, "harbour")
        plan = fts_top.plan_of(s, fts.build_match("harbour", grammar=True))
        assert plan is not None
        got = fts_top.page(s, plan, 10, gate=fts._user_gate())
        assert got is not None
        assert _same_page(got, _full(s, plan.match, 10))
    eng.dispose()


def test_rewrites_and_reused_numbers_are_logged_and_a_rebuild_empties_the_lists(tmp_path, monkeypatch):
    rng, eng = _library(tmp_path, monkeypatch, 7, n=80)
    with Session(eng) as s:
        assert fts_top.build_term(s, "harbour")
        top = int(s.execute(text("SELECT max(id) FROM articles")).scalar())
        s.execute(text("UPDATE articles SET content = 'harbour harbour' WHERE id = 3"))
        s.execute(text("UPDATE articles SET title = title WHERE id = 4"))  # an update of the column, logged too
        s.execute(text("DELETE FROM keyword_mentions WHERE article_id = :i"), {"i": top})
        s.execute(text("DELETE FROM articles WHERE id = :i"), {"i": top})
        s.commit()
        g._insert_shared(sqlite3.connect(Path(eng.url.database)), [(None, a) for a in g._articles(rng, 1)])
        logged = {int(r[0]) for r in s.execute(text(f"SELECT article_id FROM {fts_top.CHANGES}")).fetchall()}
        assert {3, 4, top} <= logged  # the new row took the freed number, which sits at the watermark
        fts.rebuild_index(s.connection())
        s.commit()
        assert s.execute(text(f"SELECT count(*) FROM {fts_top.TOP}")).scalar() == 0
        assert s.execute(text(f"SELECT count(*) FROM {fts_top.WORDS}")).scalar() == 0
    eng.dispose()


def test_a_query_the_lists_do_not_cover_has_no_plan(tmp_path, monkeypatch):
    _rng, eng = _library(tmp_path, monkeypatch, 9, n=40)
    with Session(eng) as s:
        for q in ['"grain wheat"', "harbour NOT rail", "w1*", "title:harbour", "title:harb*"]:  # w1* covers many words
            assert fts_top.plan_of(s, fts.build_match(q, grammar=True)) is None, q
        assert fts_top.plan_of(s, fts.build_match("harbour OR (grain AND wheat)", grammar=True)) is not None
    eng.dispose()


def test_the_app_list_is_the_same_with_and_without_the_lists(tmp_path, monkeypatch):
    """Through ``_query_articles``: the capped relevance list, page by page, with the lists on and off."""
    import src.api.main as m

    rng, eng = _library(tmp_path, monkeypatch, 13)
    monkeypatch.setattr(m, "_MAX_FTS_CANDIDATES", 30)
    with Session(eng) as s:
        for w in _WORDS:
            fts_top.build_term(s, w)
        _move(s, rng, 40)
        seen = 0
        for q in _queries(rng)[:30]:
            for off, lim in ((0, 10), (10, 10), (0, 25)):
                kw = {"query": q, "source": None, "start_date": None, "end_date": None, "language": None, "tags": None, "offset": off,
                          "limit": lim, "coverage": {}, "ids_only": True, "keyword_id": 1}  # the main search passes one
                monkeypatch.setenv("OO_SEARCH_TOP", "0")
                a = m._query_articles(s, **kw)
                monkeypatch.setenv("OO_SEARCH_TOP", "1")
                before = fts_top.STATS.get("used", 0)
                b = m._query_articles(s, **kw)
                seen += fts_top.STATS.get("used", 0) - before
                assert a[1] == b[1], q
                full = _full(s, fts.build_match(q, grammar=True), off + lim)[off:]
                assert _same_page(list(b[0]), full) and _same_page(list(a[0]), full), q
        assert seen > 5
    eng.dispose()


def test_the_builder_lists_common_words_from_the_index_alone(tmp_path, monkeypatch):
    _rng, eng = _library(tmp_path, monkeypatch, 17, n=60)
    monkeypatch.setattr("src.shared.import_owns_the_machine", lambda: False)
    monkeypatch.setenv("OO_SEARCH_TOP_MIN", "30")
    with Session(eng) as s:
        expected = set(fts_top.wanted_terms(s))
        assert expected and all(
            int(s.execute(text("SELECT count(*) FROM article_fts WHERE article_fts MATCH :q"), {"q": f'"{w}"'}).scalar()) >= 30
            for w in expected)
    b = fts_top.Builder(session_factory=lambda: Session(eng))
    assert b.pass_once() == len(expected)
    assert b.pass_once() == 0  # nothing due on a quiet library
    with Session(eng) as s:
        assert {str(r[0]) for r in s.execute(text(f"SELECT term FROM {fts_top.WORDS}"))} == expected
    eng.dispose()


def test_searching_never_changes_which_lists_exist(tmp_path, monkeypatch):
    """R1021: the lists are written, so nothing about a query may choose them. A search for a word with no list, and one with
    a list, leave the table and the builder exactly as they were."""
    import src.api.main as m

    _rng, eng = _library(tmp_path, monkeypatch, 23, n=200)
    monkeypatch.setattr(m, "_MAX_FTS_CANDIDATES", 5)
    with Session(eng) as s:
        assert fts_top.build_term(s, "harbour")
        before = s.execute(text(f"SELECT * FROM {fts_top.WORDS} ORDER BY term")).fetchall()
        before_rows = s.execute(text(f"SELECT count(*) FROM {fts_top.TOP}")).scalar()
        wake, thread = fts_top.BUILDER._wake.is_set(), fts_top.BUILDER._thread
        for q in ("harbour", "rail", "crane OR pilot", "w5", "zzzunseenword"):
            m._query_articles(s, query=q, source=None, start_date=None, end_date=None, language=None, tags=None, offset=0,
                              limit=5, coverage={}, ids_only=True)
            s.rollback()
        assert s.execute(text(f"SELECT * FROM {fts_top.WORDS} ORDER BY term")).fetchall() == before
        assert s.execute(text(f"SELECT count(*) FROM {fts_top.TOP}")).scalar() == before_rows
        assert fts_top.BUILDER._wake.is_set() == wake
        assert fts_top.BUILDER._thread is thread
    eng.dispose()

def test_only_the_newest_lists_are_kept(tmp_path, monkeypatch):
    _rng, eng = _library(tmp_path, monkeypatch, 19, n=60)
    monkeypatch.setattr(fts_top, "MAX_WORDS", 2)
    with Session(eng) as s:
        for w in ("harbour", "rail", "port"):
            assert fts_top.build_term(s, w)
        assert {str(r[0]) for r in s.execute(text(f"SELECT term FROM {fts_top.WORDS}"))} == {"rail", "port"}
        assert {str(r[0]) for r in s.execute(text(f"SELECT DISTINCT term FROM {fts_top.TOP}"))} == {"rail", "port"}
    eng.dispose()


def test_change_numbers_are_never_reused_after_a_prune(tmp_path, monkeypatch):
    """Security reads A/B (c521ca35a): a pruned change log handed out its numbers again, so a list built after the prune
    could skip a rewrite logged with an old number. Build, rewrite, build again (prunes), rewrite: the page stays exact."""
    rng, eng = _library(tmp_path, monkeypatch, 31, n=200)
    monkeypatch.setattr(fts_top, "DEPTH", 3)
    with Session(eng) as s:
        assert fts_top.build_term(s, "harbour")
        ids = [int(r[0]) for r in s.execute(text("SELECT id FROM articles ORDER BY id LIMIT 40")).fetchall()]
        s.execute(text("UPDATE articles SET content = 'harbour' WHERE id = :i"), {"i": ids[0]})
        s.commit()
        first = int(s.execute(text(f"SELECT max(seq) FROM {fts_top.CHANGES}")).scalar())
        assert fts_top.build_term(s, "harbour")  # its change mark passes the log: the log is emptied
        assert s.execute(text(f"SELECT count(*) FROM {fts_top.CHANGES}")).scalar() == 0
        s.execute(text("UPDATE articles SET content = 'harbour harbour harbour', title = 'harbour' WHERE id = :i"), {"i": ids[1]})
        s.commit()
        assert int(s.execute(text(f"SELECT min(seq) FROM {fts_top.CHANGES}")).scalar()) > first
        plan = fts_top.plan_of(s, fts.build_match("harbour", grammar=True))
        got = fts_top.page(s, plan, 3, gate=fts._user_gate())
        s.rollback()
        assert got is not None and _same_page(got, _full(s, plan.match, 3))
        assert ids[1] in got  # the rewritten article now leads, and the lists saw it
    eng.dispose()


def test_choosing_the_words_does_not_take_the_writer_gate(tmp_path, monkeypatch):
    """Security read B (c521ca35a): the temp vocabulary's CREATE went through the session and took the writer gate for the
    whole scan of the index. The gated session's own listeners are attached; the gate is free while the scan runs."""
    from sqlalchemy import event
    from sqlalchemy.orm import sessionmaker

    from src.database import writer

    if not writer.gate_enabled():
        pytest.skip("write gate disabled")
    _rng, eng = _library(tmp_path, monkeypatch, 37, n=60)
    factory = sessionmaker(bind=eng)
    event.listen(factory, "do_orm_execute", writer._on_orm_execute)
    event.listen(factory, "after_transaction_end", writer._on_after_transaction_end)
    seen: list[int] = []

    def during_the_scan() -> int:
        seen.append(writer.write_gate.depth_of_current_thread())
        return 30

    monkeypatch.setattr(fts_top, "min_articles", during_the_scan)
    s = factory()
    try:
        assert fts_top.due_terms(s)
        assert seen and set(seen) == {0}
    finally:
        s.close()
    eng.dispose()


@pytest.mark.parametrize("what", ["rebuild", "swap", "first_build_rebuild", "reused_number", "stopped"])
def test_a_build_that_read_an_older_index_writes_nothing(tmp_path, monkeypatch, what):
    """Security read B (c521ca35a): a list read before a rebuild of the index, or before the library file was swapped,
    must not be written after it."""
    from src.database import library_generation

    _rng, eng = _library(tmp_path, monkeypatch, 41, n=120)
    with Session(eng) as s:
        if what != "first_build_rebuild":
            assert fts_top.build_term(s, "rail")
        real_ensure = fts_top.ensure
        gen0 = library_generation.current()
        stop = threading.Event()

        def moved_meanwhile(session):
            real_ensure(session)
            if what == "swap":
                monkeypatch.setattr(library_generation, "current", lambda: gen0 + 1)
            elif what == "reused_number":  # security read A (8f43d2a68): the top number freed and taken again, not yet logged
                top = int(session.execute(text("SELECT max(id) FROM articles")).scalar())
                session.execute(text("DELETE FROM keyword_mentions WHERE article_id = :i"), {"i": top})
                session.execute(text("UPDATE articles SET content = 'harbour harbour harbour harbour' WHERE id = :i"), {"i": top})
                session.commit()  # another writer's commit, in the test on the same connection
            elif what == "stopped":
                stop.set()
            else:  # the index rebuilt between the reads and the write (moves the generation, or the index's own totals)
                fts.rebuild_index(session.connection())

        monkeypatch.setattr(fts_top, "ensure", moved_meanwhile)
        if what == "first_build_rebuild":
            monkeypatch.setattr(fts_top, "_has_tables", lambda session: False)
        before = s.execute(text(f"SELECT count(*) FROM {fts_top.TOP} WHERE term = 'harbour'")).scalar() if what != "first_build_rebuild" else 0
        assert not fts_top.build_term(s, "harbour", stop=stop)
        monkeypatch.undo()
        if what != "first_build_rebuild" or fts_top._has_tables(s):
            assert s.execute(text(f"SELECT count(*) FROM {fts_top.TOP} WHERE term = 'harbour'")).scalar() == before
    eng.dispose()


def test_a_missing_trigger_or_another_tokenizer_falls_back(tmp_path, monkeypatch):
    """Without both triggers a rewrite would go unseen (a store written by an older release); with another tokenizer the
    listed terms are other terms. Either way the search ranks every match."""
    _rng, eng = _library(tmp_path, monkeypatch, 43, n=120)
    with Session(eng) as s:
        assert fts_top.build_term(s, "harbour")
        plan = fts_top.plan_of(s, fts.build_match("harbour", grammar=True))
        assert fts_top.page(s, plan, 5, gate=fts._user_gate()) is not None
        s.rollback()
        s.execute(text(f"UPDATE {fts_top.STATE} SET tok = 'porter unicode61'"))
        out: list = []
        assert fts_top.page(s, plan, 5, gate=fts._user_gate(), outcome=out) is None and out[-1].reason == "unwatched"
        s.rollback()
        s.execute(text("DROP TRIGGER article_fts_top_au"))
        out = []
        assert fts_top.page(s, plan, 5, gate=fts._user_gate(), outcome=out) is None and out[-1].reason == "unwatched"
        s.rollback()
    eng.dispose()


def test_tables_of_another_layout_fall_back_and_are_made_again(tmp_path, monkeypatch):
    """Security read A (8f43d2a68): tables of an unreleased build's layout gave an error on every common-word search."""
    import src.api.main as m

    _rng, eng = _library(tmp_path, monkeypatch, 47, n=120)
    monkeypatch.setattr(m, "_MAX_FTS_CANDIDATES", 5)
    with Session(eng) as s:
        assert fts_top.build_term(s, "harbour")
        s.execute(text(f"DROP TABLE {fts_top.STATE}"))
        s.execute(text(f"CREATE TABLE {fts_top.STATE} (k INTEGER PRIMARY KEY, watermark INTEGER NOT NULL)"))
        s.execute(text(f"INSERT INTO {fts_top.STATE} VALUES (1, 0)"))
        s.commit()
        before = fts_top.STATS.get("used", 0)
        got = m._query_articles(s, query="harbour", source=None, start_date=None, end_date=None, language=None, tags=None,
                                offset=0, limit=5, coverage={}, ids_only=True)
        s.rollback()
        assert len(got[0]) == 5 and fts_top.STATS.get("used", 0) == before
        assert fts_top.build_term(s, "harbour")  # dropped and made again
        assert fts_top._has_tables(s)
        assert s.execute(text(f"SELECT count(*) FROM {fts_top.WORDS}")).scalar() == 1
    eng.dispose()


def test_turned_off_the_lists_are_emptied_once(tmp_path, monkeypatch):
    """Security read B (8f43d2a68): with the lists off, a pass writes only when there is something to empty."""
    _rng, eng = _library(tmp_path, monkeypatch, 53, n=60)
    with Session(eng) as s:
        assert fts_top.build_term(s, "harbour")
    monkeypatch.setenv("OO_SEARCH_TOP", "0")
    monkeypatch.setattr(fts_top.Builder, "_busy", staticmethod(lambda: False))
    b = fts_top.Builder(session_factory=lambda: Session(eng))
    forgot: list[int] = []
    real = fts_top.forget_all
    monkeypatch.setattr(fts_top, "forget_all", lambda con: (forgot.append(1), real(con)))
    b.pass_once()
    b.pass_once()
    assert forgot == [1]
    with Session(eng) as s:
        assert s.execute(text(f"SELECT count(*) FROM {fts_top.TOP}")).scalar() == 0
    eng.dispose()


def test_a_rebuild_over_tables_of_another_layout_drops_them(tmp_path, monkeypatch):
    """Security read A (4290e8900): the full rebuild's forget step failed on an unreleased build's state table."""
    _rng, eng = _library(tmp_path, monkeypatch, 59, n=60)
    with Session(eng) as s:
        assert fts_top.build_term(s, "harbour")
        s.execute(text(f"DROP TABLE {fts_top.STATE}"))
        s.execute(text(f"CREATE TABLE {fts_top.STATE} (k INTEGER PRIMARY KEY, watermark INTEGER NOT NULL)"))
        s.commit()
        fts.rebuild_index(s.connection())
        s.commit()
        assert fts_top._tables(s) == 0
        # Security reads A/B (caa9cb69d): the triggers go with the tables, so articles can still be written.
        assert not s.execute(text("SELECT count(*) FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'article_fts_top_%'")).scalar()
        s.execute(text("UPDATE articles SET title = 'harbour again' WHERE id = 2"))
        s.commit()
        g._insert_shared(sqlite3.connect(Path(eng.url.database)), [(None, a) for a in g._articles(random.Random(1), 2)])
        assert fts_top.build_term(s, "harbour") and fts_top._has_tables(s)
    eng.dispose()


def test_a_stop_interrupts_a_build_that_is_reading(tmp_path, monkeypatch):
    """Security read B (4290e8900): a quit interrupts the build's reads (``sqlite3_interrupt`` aborts the running statement)
    instead of waiting for them, and the build then writes nothing."""
    from src.database import global_rank as gr

    _rng, eng = _library(tmp_path, monkeypatch, 61, n=200)
    b = fts_top.Builder(session_factory=lambda: Session(eng))
    interrupted: list[object] = []

    class Spy:
        def interrupt(self):
            interrupted.append(self)

    spy = Spy()
    real_totals = gr.file_totals
    registered: list[bool] = []

    def totals_then_stop(reads):
        if not registered:
            registered.append(any(ev is b._stop for ev, _raw in fts_top._READING))
            with fts_top._READING_LOCK:
                fts_top._READING.append((b._stop, spy))
            b.stop()
            with fts_top._READING_LOCK:
                fts_top._READING.remove((b._stop, spy))
        return real_totals(reads)

    monkeypatch.setattr(gr, "file_totals", totals_then_stop)
    with Session(eng) as s:
        assert not fts_top.build_term(s, "harbour", stop=b._stop)
        assert registered == [True] and interrupted == [spy] and not fts_top._READING
        assert not fts_top._has_tables(s) or not s.execute(text(f"SELECT count(*) FROM {fts_top.WORDS}")).scalar()  # nothing listed
    eng.dispose()


def test_the_fast_page_has_the_full_paths_shape(tmp_path, monkeypatch):
    """Opus read (f6ec750dc): articles loaded (ids_only False), the cap marked in ``capped``, and an empty page."""
    import src.api.main as m

    _rng, eng = _library(tmp_path, monkeypatch, 67)
    monkeypatch.setattr(m, "_MAX_FTS_CANDIDATES", 30)
    with Session(eng) as s:
        assert fts_top.build_term(s, "harbour")
        base = {"query": "harbour", "source": None, "start_date": None, "end_date": None, "language": None, "tags": None,
                "coverage": {}}
        for off, lim in ((0, 10), (5, 0)):
            out = {}
            for on in ("0", "1"):
                monkeypatch.setenv("OO_SEARCH_TOP", on)
                capped: dict = {}
                before = fts_top.STATS.get("used", 0)
                rows, total = m._query_articles(s, **base, offset=off, limit=lim, ids_only=False, capped=capped)
                out[on] = ([a.id for a in rows], total, capped.get("cap"), fts_top.STATS.get("used", 0) - before)
                s.rollback()
            assert out["0"][:3] == out["1"][:3], (off, lim)
            assert out["1"][1] == 30 and out["1"][2] == 30
            assert out["1"][3] == 1 or not lim
    eng.dispose()


def test_an_index_row_without_its_article_falls_back(tmp_path, monkeypatch):
    """Opus read (f6ec750dc): a new index row whose article row is gone never takes a place on a page from the lists."""
    rng, eng = _library(tmp_path, monkeypatch, 71, n=120)
    with Session(eng) as s:
        assert fts_top.build_term(s, "harbour")
        s.commit()
        g._insert_shared(sqlite3.connect(Path(eng.url.database)), [(None, a) for a in g._articles(rng, 3)])
        top = int(s.execute(text("SELECT max(id) FROM articles")).scalar())
        s.execute(text("INSERT INTO article_fts(rowid, title, content) VALUES (:i, 'harbour', 'harbour harbour harbour')"),
                  {"i": top + 1})
        s.commit()
        plan = fts_top.plan_of(s, fts.build_match("harbour", grammar=True))
        out: list = []
        got = fts_top.page(s, plan, 5, gate=fts._user_gate(), outcome=out)
        assert got is None and out[-1].reason == "orphan"
    eng.dispose()


def test_a_prefix_over_one_word_is_that_words_ranking(tmp_path, monkeypatch):
    """Row 1104: FTS5 ranks a prefix that the index holds one word under exactly as that word; the lists answer it."""
    _rng, eng = _library(tmp_path, monkeypatch, 73, n=300)
    with Session(eng) as s:
        assert fts_top.build_term(s, "harbour")
        plan = fts_top.plan_of(s, fts.build_match("harb*", grammar=True))
        assert plan is not None and plan.terms == {0: "harbour"} and plan.prefixes == {0: "harb"}
        for k in (1, 5, 25):
            got = fts_top.page(s, plan, k, gate=fts._user_gate())
            s.rollback()
            assert got is not None and _same_page(got, _full(s, plan.match, k))
            assert _same_page(got, _full(s, fts.build_match("harbour", grammar=True), k))
    eng.dispose()


def test_a_word_added_under_the_prefix_refuses_the_page(tmp_path, monkeypatch):
    """Row 1104: a second word under the prefix, written after the plan was made, makes the page refuse (it would no longer
    be the one word's ranking)."""
    rng, eng = _library(tmp_path, monkeypatch, 79, n=200)
    with Session(eng) as s:
        assert fts_top.build_term(s, "harbour")
        plan = fts_top.plan_of(s, fts.build_match("harb*", grammar=True))
        assert plan is not None
        s.rollback()
        a = g._articles(rng, 1)[0]
        a["content"] = "harbourside " * 30
        g._insert_shared(sqlite3.connect(Path(eng.url.database)), [(None, a)])
        out: list = []
        assert fts_top.page(s, plan, 5, gate=fts._user_gate(), outcome=out) is None and out[-1].reason == "prefix_moved"
        s.rollback()
        assert fts_top.plan_of(s, fts.build_match("harb*", grammar=True)) is None  # two words now: today's path
    eng.dispose()


def test_a_word_holding_the_highest_character_after_the_prefix_is_seen(tmp_path, monkeypatch):
    """Security read A (0a05fef8a): unicode61 keeps U+10FFFF in a token, and a bound of prefix + U+10FFFF missed such a word,
    so harb* looked like one word. The vocabulary read and the scratch counts (global_rank) both see it now."""
    from src.database import global_rank as gr

    rng, eng = _library(tmp_path, monkeypatch, 83, n=60)
    a = g._articles(rng, 1)[0]
    a["content"] = "harb\U0010ffffx " * 5
    g._insert_shared(sqlite3.connect(Path(eng.url.database)), [(None, a)])
    with Session(eng) as s:
        assert fts_top._only_word_under(s, "harb") is None
        assert fts_top.plan_of(s, fts.build_match("harb*", grammar=True)) is None
    eng.dispose()
    assert gr.prefix_successor("harb") == "harc"
    assert gr.prefix_successor("ab\U0010ffff") == "ac"
    assert gr.prefix_successor("\U0010ffff") is None
    assert gr.prefix_successor("a\ud7ff") == "a\ue000"
    sc = gr._Scratch("tokenize = 'unicode61 remove_diacritics 2'")
    try:
        sc.con.execute("INSERT INTO scratch_rows(rowid, title, content) VALUES (1, '', ?)", ("harbour harb\U0010ffffx",))
        assert gr._instances(sc, None, False, ["harb"], True) == {1: [0, 2]}
    finally:
        sc.close()
