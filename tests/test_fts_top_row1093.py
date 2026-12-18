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
#: Row 1104 B: prefixes of 2 and 3 characters over several words, with lists of their own.
_MULTI = ["st*", "w1*", "w2*", "w3*", "w12*"]


def _queries(rng: random.Random) -> list[str]:
    qs = list(_WORDS) + _PREFIXES + ["harb* rai*", "pilo* OR freig*", "harbour cran*", "harb* harbour"]
    qs += _MULTI  # alone only: with other words a prefix over several words keeps today's path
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


def _run(tmp_path, monkeypatch, seed: int, *, check: bool, prefixed: list | None = None,
         multi: list | None = None, only: list | None = None) -> tuple[int, int]:
    rng, eng = _library(tmp_path, monkeypatch, seed)
    used = wrong = 0
    with Session(eng) as s:
        for w in _WORDS + _MULTI:
            assert fts_top.build_term(s, w)
        _move(s, rng, 120)
        gate = fts._user_gate()
        for q in (_queries(rng) if only is None else only):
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
                if multi is not None and any(fts_top.is_prefix(t) for t in plan.terms.values()):
                    multi.append(sum(fts_top.is_prefix(t) for t in plan.terms.values()))
                if not _same_page(got, _full(s, match, k)):
                    wrong += 1
    eng.dispose()
    return used, wrong


@pytest.mark.parametrize("depth", [3, 25])
@pytest.mark.parametrize("seed", [3, 11, 29])
def test_every_page_the_lists_answer_is_the_full_rankings_page(tmp_path, monkeypatch, seed, depth):
    monkeypatch.setattr(fts_top, "DEPTH", depth)
    prefixed: list[int] = []
    multi: list[int] = []
    used, wrong = _run(tmp_path, monkeypatch, seed, check=True, prefixed=prefixed, multi=multi)
    assert wrong == 0
    if depth > 5:  # row 1104: prefix pages are answered too, a query of two prefixes among them
        assert prefixed and max(prefixed) >= 2
        assert multi  # row 1104 B: and from the prefixes' own lists
        assert fts_top.STATS.get("one_prefix", 0) > 0  # a prefix alone, with no FTS5 read of it (new rows read from text)
    assert used > (5 if depth < 5 else 20)  # the lists do answer, not only fall back


def test_without_the_bound_check_a_wrong_page_is_seen(tmp_path, monkeypatch):
    """The check is what keeps the pages exact: switched off, the moved library yields a page that is not the full one
    (shallow lists, so rows in no list do reach the page)."""
    monkeypatch.setattr(fts_top, "DEPTH", 3)
    wrong = 0
    for seed in (3, 11, 29):
        wrong += _run(tmp_path, monkeypatch, seed, check=False)[1]
    assert wrong > 0


def test_without_the_bound_check_a_wrong_prefix_page_is_seen(tmp_path, monkeypatch):
    """Row 1104 B: the same for a prefix alone (its IDF from the build, its new rows read from text): the bound is what keeps
    its pages exact."""
    monkeypatch.setattr(fts_top, "DEPTH", 3)
    wrong = 0
    for seed in (3, 11, 29):
        wrong += _run(tmp_path, monkeypatch, seed, check=False, only=_MULTI)[1]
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
        # w1x* covers no word, w12x* none; title:/NOT/phrases keep today's path
        for q in ['"grain wheat"', "harbour NOT rail", "w1x*", "title:harbour", "title:harb*", "title:w1*"]:
            assert fts_top.plan_of(s, fts.build_match(q, grammar=True)) is None, q
        # Row 1104 B: a prefix of 2 or 3 characters over several words is its own term when it has a list (with none, no
        # plan: today's path at no cost); a longer one is never listed
        assert fts_top.plan_of(s, fts.build_match("w1*", grammar=True)) is None
        assert fts_top.build_term(s, "w1*") and fts_top.build_term(s, "w12*")
        assert fts_top.plan_of(s, fts.build_match("w1*", grammar=True)).terms == {0: "w1*"}
        assert fts_top.plan_of(s, fts.build_match("w12*", grammar=True)).terms == {0: "w12*"}
        assert fts_top.plan_of(s, fts.build_match("w1*", grammar=True)).prefixes == {}
        for q in ("w1* harbour", "w1* OR w2*", "st* w12*"):  # with other words: today's path (it would be slower)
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
    def held(s, t):
        return int(s.execute(text("SELECT count(*) FROM article_fts WHERE article_fts MATCH :q"), {"q": fts_top.match_of(t)}).scalar())

    with Session(eng) as s:
        words = set(fts_top.wanted_terms(s))
        assert words and all(held(s, w) >= 30 for w in words)
        # Row 1104 B: prefixes chosen from the vocabulary; those whose words share articles below the threshold are not built
        prefixes = fts_top.wanted_prefixes(s)
        assert prefixes and all(fts_top.is_prefix(p) and len(p) - 1 in fts_top.PREFIX_LENGTHS for p in prefixes)
        expected = words | {p for p in prefixes if held(s, p) >= 30}
        assert expected - words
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

def test_prefix_lists_have_their_own_cap(tmp_path, monkeypatch):
    """Row 1104 B: MAX_PREFIXES counts prefix lists only, MAX_WORDS words only: neither pushes the other kind out."""
    _rng, eng = _library(tmp_path, monkeypatch, 41, n=60)
    monkeypatch.setattr(fts_top, "MAX_WORDS", 2)
    monkeypatch.setattr(fts_top, "MAX_PREFIXES", 2)
    with Session(eng) as s:
        for w in ("harbour", "rail", "st*", "w1*", "w2*", "port"):
            assert fts_top.build_term(s, w)
        assert {str(r[0]) for r in s.execute(text(f"SELECT term FROM {fts_top.WORDS}"))} == {"rail", "port", "w1*", "w2*"}
        assert {str(r[0]) for r in s.execute(text(f"SELECT DISTINCT term FROM {fts_top.TOP}"))} == {"rail", "port", "w1*", "w2*"}
    eng.dispose()


def test_the_prefix_cap_is_shared_between_scripts(tmp_path, monkeypatch):
    """Plan's condition (2): in a mixed library one script cannot take every slot. Each script gets its share of the cap by
    its share of the index; a script with fewer articles still gets its slots, even where the other's prefixes are commoner."""
    rng, eng = _library(tmp_path, monkeypatch, 43, n=200)
    cyr = ["привет", "прибор", "пример", "правда", "право", "погода", "порт", "поезд", "город", "голос", "голова", "работа",
           "рабочий", "радио", "сила", "сигнал"]
    rows = []
    for a in g._articles(rng, 60):
        a["content"] = " ".join(rng.choice(cyr) for _ in range(rng.randint(10, 40)))
        a["title"] = None
        rows.append((None, a))
    g._insert_shared(sqlite3.connect(Path(eng.url.database)), rows)
    monkeypatch.setenv("OO_SEARCH_TOP_MIN", "5")
    with Session(eng) as s:
        everything = fts_top.wanted_prefixes(s, cap=10_000)
        commonest = everything[:30]
        chosen = fts_top.wanted_prefixes(s, cap=30)
    eng.dispose()
    cyrillic = [p for p in chosen if fts_top._script(p[0]) == "CYRILLIC"]
    assert len(chosen) == 30 and cyrillic and set(chosen) <= set(everything)
    assert len(cyrillic) > len([p for p in commonest if fts_top._script(p[0]) == "CYRILLIC"])  # the split, not the order, gave them slots
    assert chosen == [p for p in everything if p in set(chosen)]  # listed commonest first


def test_the_word_cap_is_shared_between_scripts(tmp_path, monkeypatch):
    """Plan on row 1104 B, condition (2) for MAX_WORDS: a small script's commonest words get lists even where a large script's
    words, all commoner, would otherwise fill the cap; still chosen from the index alone (fts5vocab)."""
    rng, eng = _library(tmp_path, monkeypatch, 47, n=300)
    cyr = [a + b for a in ("при", "пра", "по", "го", "ра", "си", "ко", "мо") for b in ("вет", "бор", "мер", "да", "во")]  # 40 words
    rows = []
    for a in g._articles(rng, 100):  # enough of the index for a share of the cap, each word rarer than the top Latin ones
        a["content"] = " ".join(rng.choice(cyr) for _ in range(rng.randint(80, 200)))
        a["title"] = None
        rows.append((None, a))
    g._insert_shared(sqlite3.connect(Path(eng.url.database)), rows)
    monkeypatch.setenv("OO_SEARCH_TOP_MIN", "5")
    with Session(eng) as s:
        everything = fts_top.wanted_terms(s, cap=100_000)
        chosen = fts_top.wanted_terms(s, cap=30)
        assert fts_top.wanted_terms(s, cap=len(everything)) == everything  # room for all: the commonest-first list itself
        # Security read B (569b88d46): the one bounded pass chooses what a plain sort of every qualifying word would.
        con = s.connection()
        con.exec_driver_sql("CREATE VIRTUAL TABLE temp.chk USING fts5vocab(main, article_fts, row)")
        rows = [(str(t), int(d)) for t, d in s.execute(text("SELECT term, doc FROM temp.chk")) if t]
        con.exec_driver_sql("DROP TABLE temp.chk")
        weight: dict[str, int] = {}
        for t, d in rows:
            weight[fts_top._script(t[0])] = weight.get(fts_top._script(t[0]), 0) + d
        found = sorted((-d, t) for t, d in rows if d >= 5)
        for cap in (3, 7, 30, 31):
            assert fts_top.wanted_terms(s, cap=cap) == fts_top._share_cap([(-d, t) for d, t in found], weight, cap), cap
        stop = threading.Event()
        stop.set()
        assert fts_top.wanted_terms(s, cap=30, stop=stop) == []
        assert not fts_top._READING  # the pass left nothing registered
    eng.dispose()
    commonest = everything[:30]
    cyrillic = [w for w in chosen if fts_top._script(w[0]) == "CYRILLIC"]
    assert not [w for w in commonest if fts_top._script(w[0]) == "CYRILLIC"]  # by commonness alone they would get none
    assert len(chosen) == 30 and cyrillic and set(chosen) <= set(everything)
    assert chosen == [w for w in everything if w in set(chosen)]  # listed commonest first


def test_a_scripts_share_counts_its_rarer_words_too(tmp_path, monkeypatch):
    """Security read A (08ac94096): a script's share of the word cap is its share of the whole index, rare words included, as
    for the prefixes: here Greek's two common words get slots only because its many rare words weigh it."""
    rng, eng = _library(tmp_path, monkeypatch, 53, n=300)
    rows = []
    for i, a in enumerate(g._articles(rng, 50)):
        rare = " ".join(f"σπανιο{i}λεξη{j}" for j in range(60))  # held by one article each: under the floor
        a["content"] = "αλφα βητα " + rare
        a["title"] = None
        rows.append((None, a))
    g._insert_shared(sqlite3.connect(Path(eng.url.database)), rows)
    monkeypatch.setenv("OO_SEARCH_TOP_MIN", "5")
    with Session(eng) as s:
        everything = fts_top.wanted_terms(s, cap=100_000)
        chosen = fts_top.wanted_terms(s, cap=30)
    eng.dispose()
    assert {"αλφα", "βητα"} <= set(everything) and not {"αλφα", "βητα"} & set(everything[:30])  # not common enough alone
    assert {"αλφα", "βητα"} <= set(chosen)


def test_the_builder_gives_way_to_a_collection_pass(tmp_path, monkeypatch):
    """Plan's condition (3) (R1057): a collection pass that starts while lists are being built stops the building between
    two lists until it ends; no list is built while it runs."""
    _rng, eng = _library(tmp_path, monkeypatch, 47, n=60)
    monkeypatch.setenv("OO_SEARCH_TOP_MIN", "30")
    monkeypatch.setattr(fts_top.Builder, "BUSY_POLL_S", 0.02)
    state = {"busy": False, "polls_while_busy": 0, "built_while_busy": 0, "built": 0}

    def busy() -> bool:
        if state["busy"]:
            state["polls_while_busy"] += 1
            if state["polls_while_busy"] >= 5:
                state["busy"] = False  # the collection pass ends
            return True
        return False

    real = fts_top.build_term

    def build(*a, **k):
        if state["busy"]:
            state["built_while_busy"] += 1
        ok = real(*a, **k)
        state["built"] += 1
        if state["built"] == 1:
            state["busy"] = True  # a collection pass starts right after the first list
        return ok

    monkeypatch.setattr(fts_top.Builder, "_busy", staticmethod(busy))
    monkeypatch.setattr(fts_top, "build_term", build)
    b = fts_top.Builder(session_factory=lambda: Session(eng))
    n = b.pass_once()
    eng.dispose()
    assert n > 2 and state["built"] > 2
    assert state["polls_while_busy"] >= 5 and state["built_while_busy"] == 0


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


def test_a_slow_search_says_it_is_still_searching():
    """Row 1104 B (Plan): a search that still ranks every match can take seconds at 1M; after one second the count line says
    so, in the twelve languages, until the list or its failure replaces it."""
    import json

    root = Path(__file__).resolve().parent.parent / "src" / "static"
    js = (root / "app-analysis.js").read_text(encoding="utf-8")
    assert 'tt("Searching…")' in js and "}, 1000);" in js and js.count("clearTimeout(_slow);") == 2
    for f in sorted((root / "locales").glob("*.json")):
        assert json.loads(f.read_text(encoding="utf-8")).get("Searching…"), f.name


def test_a_prefix_alone_is_answered_without_reading_the_prefix_in_the_index(tmp_path, monkeypatch):
    """Row 1104 B: every FTS5 read of a prefix merges the posting lists of all its words (about 1 s for a two-letter prefix at
    1M), so a one-prefix search answered from its list makes none: the cap is proved from the list's record, the new rows
    are read from their text, and the page is still the full ranking's."""
    rng, eng = _library(tmp_path, monkeypatch, 53, n=400)
    with Session(eng) as s:
        assert fts_top.build_term(s, "w1*")
        s.commit()
        g._insert_shared(sqlite3.connect(Path(eng.url.database)), [(None, a) for a in g._articles(rng, 30)])  # a tail
        seen: list[str] = []
        raw = s.connection().connection.dbapi_connection
        raw.set_trace_callback(seen.append)
        try:
            got = fts_top.top_page(s, "w1*", 10, cap=20)
        finally:
            raw.set_trace_callback(None)
        s.rollback()
        assert got is not None and _same_page(got, _full(s, fts.build_match("w1*", grammar=True), 10))
        mine = [q for q in seen if not q.lstrip().startswith("--")]  # "--" lines are FTS5's own statements on its tables
        assert not [q for q in mine if "MATCH" in q.upper()], [q for q in mine if "MATCH" in q.upper()]
        # Not provable from the record (the cap is past what the list says): counted as before, still the same page.
        assert not fts_top._capped_by_list(s, fts_top.plan_of(s, fts.build_match("w1*", grammar=True)), 10_000, fts._user_gate())
        # Every article left out by the gate comes off the bound: quarantine all but a few and the cap is no longer proved.
        s.execute(text("UPDATE articles SET quarantined = 1 WHERE id > 15"))
        s.commit()
        assert not fts_top._capped_by_list(s, fts_top.plan_of(s, fts.build_match("w1*", grammar=True)), 20, fts._user_gate())
    eng.dispose()


def test_prefix_pages_stay_exact_when_the_average_length_grows(tmp_path, monkeypatch):
    """Security read A (da8413ae0): with the IDF from the build, the average-length factor is the only thing that scales a
    prefix's bound, and no test moved it. Longer new articles raise it (a few percent: past about 8% these shallow lists stop
    proving pages, and past MAX_DRIFT they are built again); every page answered is still exact."""
    from src.database import global_rank as gr

    monkeypatch.setattr(fts_top, "DEPTH", 25)
    used = 0
    for seed in range(59, 67):
        rng, eng = _library(tmp_path, monkeypatch, seed, n=300)
        with Session(eng) as s:
            for p in _MULTI:
                assert fts_top.build_term(s, p)
            before = gr.file_totals(gr._SessionReads(s))
            s.commit()
            long_ones = g._articles(rng, 10)
            for a in long_ones:
                a["content"] = " ".join([a["content"]] * 3)
            g._insert_shared(sqlite3.connect(Path(eng.url.database)), [(None, a) for a in long_ones])
            after = gr.file_totals(gr._SessionReads(s))
            assert (after.tokens / after.rows) > 1.01 * (before.tokens / before.rows)
            for p in _MULTI:
                plan = fts_top.plan_of(s, fts.build_match(p, grammar=True))
                for k in (1, 3, 5, 10):
                    got = fts_top.page(s, plan, k, gate=fts._user_gate())
                    s.rollback()
                    if got is None:
                        continue
                    used += 1
                    assert _same_page(got, _full(s, plan.match, k)), (seed, p, k)
        eng.dispose()
    assert used > 10, dict(fts_top.STATS)


def test_a_new_row_the_index_holds_other_values_for_refuses(tmp_path, monkeypatch):
    """Security read A (da8413ae0, 5c1d596a5): a prefix alone reads its new rows from their text; when the index holds other
    values for such a row (out of step with it: here its update trigger was dropped for one write and put back), the
    per-column sizes differ and the page refuses instead of trusting the text."""
    from src.database import global_rank as gr

    rng, eng = _library(tmp_path, monkeypatch, 67, n=200)
    db = Path(eng.url.database)
    with Session(eng) as s:
        assert fts_top.build_term(s, "w1*")
        s.commit()
    new = g._insert_shared(sqlite3.connect(db), [(None, a) for a in g._articles(rng, 5)])
    raw = sqlite3.connect(db)
    sql = raw.execute("SELECT sql FROM sqlite_master WHERE name = 'article_fts_au'").fetchone()[0]
    raw.execute("DROP TRIGGER article_fts_au")
    raw.execute("UPDATE articles SET content = 'w1 w1 w1 w1 w1 w1 w1 w1 w1 w1 w1 w1 w1 w1 w1 w1 w1 w1 w1 w1' WHERE id = ?", (new[0],))
    raw.execute(sql)
    raw.commit()
    raw.close()
    raised: list[int] = []
    real = gr._read_candidates

    def spy(*a, **k):
        try:
            return real(*a, **k)
        except gr.TextMoved:
            raised.append(1)
            raise

    monkeypatch.setattr(gr, "_read_candidates", spy)
    with Session(eng) as s:
        plan = fts_top.plan_of(s, fts.build_match("w1*", grammar=True))
        out: list = []
        assert fts_top.page(s, plan, 5, gate=fts._user_gate(), outcome=out) is None
        assert out[-1].reason == "length_moved" and raised
    eng.dispose()


def test_a_new_row_split_otherwise_between_its_columns_refuses(tmp_path, monkeypatch):
    """Security read A (8f1be6da8): the same total of tokens split otherwise between title and content (one word moved while
    the index's update trigger was missing) is caught by the per-column sizes, which a total alone would miss."""
    from src.database import fts_norm

    rng, eng = _library(tmp_path, monkeypatch, 67, n=200)
    db = Path(eng.url.database)
    with Session(eng) as s:
        assert fts_top.build_term(s, "w1*")
        s.commit()
    new = g._insert_shared(sqlite3.connect(db), [(None, a) for a in g._articles(rng, 5)])
    raw = sqlite3.connect(db)
    fts_norm.register(raw)
    t, c = raw.execute("SELECT title, content FROM articles WHERE id = ?", (new[0],)).fetchone()
    sql = raw.execute("SELECT sql FROM sqlite_master WHERE name = 'article_fts_au'").fetchone()[0]
    raw.execute("DROP TRIGGER article_fts_au")
    words = (c or "").split()
    raw.execute("UPDATE articles SET title = ?, content = ? WHERE id = ?", (" ".join((t or "").split() + words[:1]), " ".join(words[1:]), new[0]))
    raw.execute(sql)
    raw.commit()
    raw.close()
    with Session(eng) as s:
        plan = fts_top.plan_of(s, fts.build_match("w1*", grammar=True))
        out: list = []
        assert fts_top.page(s, plan, 5, gate=fts._user_gate(), outcome=out) is None and out[-1].reason == "length_moved"
    eng.dispose()


def test_a_look_cut_short_by_collection_is_made_again(tmp_path, monkeypatch):
    """Security reads A/B (5c1d596a5): when a collection pass ends the builder's look early, the index is not marked as looked
    at, so the next pass looks again."""
    _rng, eng = _library(tmp_path, monkeypatch, 73, n=60)
    monkeypatch.setenv("OO_SEARCH_TOP_MIN", "30")
    b = fts_top.Builder(session_factory=lambda: Session(eng))
    monkeypatch.setattr(fts_top.Builder, "_busy", staticmethod(lambda: False))
    assert b.pass_once() > 0 and b._last_key is not None
    with Session(eng) as s:  # move the index so the next pass looks
        s.execute(text("UPDATE articles SET content = content || ' harbour' WHERE id = 1"))
        s.commit()
    b._last_key = None
    calls = {"n": 0}

    def a_short_busy_spell() -> bool:  # a collection pass during the look, over before the builds
        calls["n"] += 1
        return calls["n"] == 3

    monkeypatch.setattr(fts_top.Builder, "_busy", staticmethod(a_short_busy_spell))
    monkeypatch.setattr(fts_top.Builder, "BUSY_POLL_S", 0.01)
    b.pass_once()
    assert calls["n"] >= 3 and not b._stop.is_set()
    assert b._last_key is None  # not stopped, yet not marked: the look was cut short
    monkeypatch.setattr(fts_top.Builder, "_busy", staticmethod(lambda: False))
    b.pass_once()
    assert b._last_key is not None  # a full look marks it
    eng.dispose()


def test_a_dropped_index_trigger_refuses_the_lists(tmp_path, monkeypatch):
    """Security read A (5c1d596a5): with one of the index's own triggers gone, rows may be out of step with their text, so
    no page is answered from the lists."""
    _rng, eng = _library(tmp_path, monkeypatch, 69, n=100)
    with Session(eng) as s:
        assert fts_top.build_term(s, "w1*")
        s.execute(text("DROP TRIGGER article_fts_au"))
        s.commit()
        plan = fts_top.plan_of(s, fts.build_match("w1*", grammar=True))
        out: list = []
        assert fts_top.page(s, plan, 5, gate=fts._user_gate(), outcome=out) is None and out[-1].reason == "unwatched"
    eng.dispose()


def test_without_the_length_factor_a_wrong_prefix_page_is_seen(tmp_path, monkeypatch):
    """Security read A (5c1d596a5): the twin of the test above, as for the bound check: with the average-length factor
    forced to 1, a library whose new articles are long yields a prefix page that is not the full ranking's."""
    monkeypatch.setattr(fts_top, "DEPTH", 3)
    real_growth = fts_top._length_growth
    wrong = {True: 0, False: 0}
    answered = {True: 0, False: 0}
    for seed, forced in [(sd, f) for sd in range(59, 75) for f in (True, False)]:
        monkeypatch.setattr(fts_top, "_length_growth", (lambda now, then: 1.0) if forced else real_growth)
        (tmp_path / ("forced" if forced else "real")).mkdir(exist_ok=True)
        rng, eng = _library(tmp_path / ("forced" if forced else "real"), monkeypatch, seed, n=300)
        with Session(eng) as s:
            for p in _MULTI:
                assert fts_top.build_term(s, p)
            s.commit()
            long_ones = g._articles(rng, 15)
            for a in long_ones:
                a["content"] = " ".join(["zzfill"] * 250)  # long rows holding no prefix: the average length moves ~6%
            g._insert_shared(sqlite3.connect(Path(eng.url.database)), [(None, a) for a in long_ones])
            for p in _MULTI:
                plan = fts_top.plan_of(s, fts.build_match(p, grammar=True))
                for k in (1, 2, 3):
                    got = fts_top.page(s, plan, k, gate=fts._user_gate())
                    s.rollback()
                    if got is None:
                        continue
                    answered[forced] += 1
                    if not _same_page(got, _full(s, plan.match, k)):
                        wrong[forced] += 1
        eng.dispose()
    # Inside MAX_DRIFT (the stale gate plays no part): forced to 1 it errs; the real factor answers pages, all exact.
    assert wrong[True] > 0 and answered[False] > 0 and wrong[False] == 0, (answered, wrong)


def test_prefixes_are_summed_run_by_run_in_bounded_memory(tmp_path, monkeypatch):
    """Security read B (da8413ae0): the pass keeps one running total per length (the vocabulary comes in term order), never one
    entry per distinct prefix; it chooses what a plain sum over every prefix chooses, and a stop ends it with none chosen."""
    _rng, eng = _library(tmp_path, monkeypatch, 71, n=200)
    monkeypatch.setenv("OO_SEARCH_TOP_MIN", "20")
    with Session(eng) as s:
        got = fts_top.wanted_prefixes(s, cap=10_000)
        con = s.connection()
        con.exec_driver_sql("CREATE VIRTUAL TABLE temp.chk USING fts5vocab(main, article_fts, row)")
        sums: dict[str, list[int]] = {}
        for term, doc in s.execute(text("SELECT term, doc FROM temp.chk")):
            for n in fts_top.PREFIX_LENGTHS:
                if term and len(term) >= n:
                    acc = sums.setdefault(term[:n], [0, 0])
                    acc[0] += 1
                    acc[1] += int(doc)
        con.exec_driver_sql("DROP TABLE temp.chk")
        want = {p + "*" for p, (w, d) in sums.items() if w >= 2 and d >= 20}
        assert got and set(got) == want
        stop = threading.Event()
        stop.set()
        assert fts_top.wanted_prefixes(s, cap=10_000, stop=stop) == []
        assert not fts_top._READING  # the pass left nothing registered
    eng.dispose()


def test_a_prefix_alone_with_too_many_new_rows_falls_back_without_reading_the_prefix(tmp_path, monkeypatch):
    """Opus read (1352681c3): past MAX_TAIL_READS new rows the page refuses, and it does so before any count of the prefix
    (each merges every word's posting list), so the search is never slower than with no list."""
    rng, eng = _library(tmp_path, monkeypatch, 79, n=300)
    monkeypatch.setattr(fts_top, "MAX_TAIL_READS", 3)
    with Session(eng) as s:
        assert fts_top.build_term(s, "w1*")
        s.commit()
        g._insert_shared(sqlite3.connect(Path(eng.url.database)), [(None, a) for a in g._articles(rng, 5)])
        seen: list[str] = []
        raw = s.connection().connection.dbapi_connection
        raw.set_trace_callback(seen.append)
        try:
            got = fts_top.top_page(s, "w1*", 10, cap=20)
            # A cap the list cannot prove alone: without the backlog check first, this would count the prefix.
            wide = fts_top.top_page(s, "w1*", 10, cap=1000)
        finally:
            raw.set_trace_callback(None)
        s.rollback()
        assert got is None and wide is None
        mine = [q for q in seen if not q.lstrip().startswith("--")]
        assert not [q for q in mine if "MATCH" in q.upper()]
        plan = fts_top.plan_of(s, fts.build_match("w1*", grammar=True))
        out: list = []
        assert fts_top.page(s, plan, 5, gate=fts._user_gate(), outcome=out) is None and out[-1].reason == "stale"
    eng.dispose()


def test_a_prefix_alone_refuses_rows_within_rounding_of_each_other(tmp_path, monkeypatch):
    """Security read A (bcbacacaa): a one-prefix page's scores carry the build's IDF, so two different rows within rounding
    of each other could order otherwise than FTS5's; such a page refuses (here the margin is widened so real rows fall in
    it), while rows with the same counts and length tie under any IDF and are allowed."""
    _rng, eng = _library(tmp_path, monkeypatch, 83, n=300)
    with Session(eng) as s:
        assert fts_top.build_term(s, "w1*")
        plan = fts_top.plan_of(s, fts.build_match("w1*", grammar=True))
        assert fts_top.page(s, plan, 10, gate=fts._user_gate()) is not None  # answered at the real margin
        s.rollback()
        monkeypatch.setattr(fts_top, "MARGIN", 0.5)
        out: list = []
        assert fts_top.page(s, plan, 10, gate=fts._user_gate(), check_bound=False, outcome=out) is None
        assert out[-1].reason == "near_tie"
    eng.dispose()


def test_a_prefix_alone_refuses_an_exact_tie_between_different_rows(tmp_path, monkeypatch):
    """Security read A (3b4ff7303): two rows whose scores are equal but whose counts or lengths differ tie only under the
    build's IDF, so the page refuses; here the scores are rounded so different rows meet exactly."""
    from src.database import global_rank as gr

    _rng, eng = _library(tmp_path, monkeypatch, 83, n=300)
    real = gr.score_rows

    def rounded(*a, **kw):
        return {i: min(round(v, 1), -0.1) for i, v in real(*a, **kw).items()}  # still negative: a match

    with Session(eng) as s:
        assert fts_top.build_term(s, "w1*")
        plan = fts_top.plan_of(s, fts.build_match("w1*", grammar=True))
        monkeypatch.setattr(gr, "score_rows", rounded)
        out: list = []
        assert fts_top.page(s, plan, 10, gate=fts._user_gate(), check_bound=False, outcome=out) is None
        assert out[-1].reason == "near_tie"
    eng.dispose()


def test_a_prefix_alone_answers_an_exact_tie_between_identical_rows(tmp_path, monkeypatch):
    """Security read A (3b4ff7303): two articles with the same text have the same counts and length, so they tie under any
    IDF and the article number orders them, as in FTS5's ranking; the page answers."""
    rng, eng = _library(tmp_path, monkeypatch, 83, n=300)
    twins = g._articles(rng, 2)
    for a in twins:
        a["title"] = None
        a["content"] = " ".join(["w1"] * 200)  # every word a match: no random article comes near them
    g._insert_shared(sqlite3.connect(Path(eng.url.database)), [(None, a) for a in twins])
    with Session(eng) as s:
        assert fts_top.build_term(s, "w1*")
        s.commit()
        plan = fts_top.plan_of(s, fts.build_match("w1*", grammar=True))
        full = _full(s, plan.match, 10)
        assert full[0][1] == full[1][1]  # the twins lead, tied exactly
        got = fts_top.page(s, plan, 10, gate=fts._user_gate())
        s.rollback()
        assert got is not None and _same_page(got, full)
    eng.dispose()
