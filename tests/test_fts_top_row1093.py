"""Row 1093 (R1049, R1057): the per-word top lists give the full ranking's page or nothing.

The fuzz test builds lists, then moves the library under them (new articles, deleted ones, rewritten ones, enough to change
every word's IDF and the average length) and compares every page the lists answer with FTS5's own ranked query. It also runs
with the bound check switched off and must then see a wrong page, so the check is what keeps the pages exact (Plan's
condition (b))."""

from __future__ import annotations

import random
import sqlite3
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


def _queries(rng: random.Random) -> list[str]:
    qs = list(_WORDS)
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


def _run(tmp_path, monkeypatch, seed: int, *, check: bool) -> tuple[int, int]:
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
                if not _same_page(got, _full(s, match, k)):
                    wrong += 1
    eng.dispose()
    return used, wrong


@pytest.mark.parametrize("depth", [3, 25])
@pytest.mark.parametrize("seed", [3, 11, 29])
def test_every_page_the_lists_answer_is_the_full_rankings_page(tmp_path, monkeypatch, seed, depth):
    monkeypatch.setattr(fts_top, "DEPTH", depth)
    used, wrong = _run(tmp_path, monkeypatch, seed, check=True)
    assert wrong == 0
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
        for q in ['"grain wheat"', "harbour NOT rail", "har*", "title:harbour"]:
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
                          "limit": lim, "coverage": {}, "ids_only": True}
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
        wake = fts_top.BUILDER._wake.is_set()
        for q in ("harbour", "rail", "crane OR pilot", "w5", "zzzunseenword"):
            m._query_articles(s, query=q, source=None, start_date=None, end_date=None, language=None, tags=None, offset=0,
                              limit=5, coverage={}, ids_only=True)
            s.rollback()
        assert s.execute(text(f"SELECT * FROM {fts_top.WORDS} ORDER BY term")).fetchall() == before
        assert s.execute(text(f"SELECT count(*) FROM {fts_top.TOP}")).scalar() == before_rows
        assert fts_top.BUILDER._wake.is_set() == wake
        assert fts_top.BUILDER._thread is None or not fts_top.BUILDER._thread.is_alive()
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
