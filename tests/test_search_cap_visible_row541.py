"""R875, row 541: "At least N" and the cap are true of the articles the list can show.

The ranking query took the cap (``_MAX_FTS_CANDIDATES``, patched to 5 here) of raw matches, quarantined ones included,
and the list then hid the quarantined ones. So quarantined matches that ranked high filled ranked places: the list
showed fewer articles than matched, called the total a lower bound when every visible match was in it, and named a
cap of 5 "most relevant matches" it did not list. The ranking query now leaves quarantined matches out unless the
reader asked for them, so the cap counts visible articles only.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import src.api.main as main_mod
from src.api.main import app
from src.api.ratelimit import limiter
from src.database.models import Article, Base, Source
from src.database.session import get_db
from tests._app_engine import app_sqlite_engine

CAP = 5

#: The quarantine gate as it was before row 541: a correlated EXISTS reading each matched row's flag (past its body).
OLD_ROW_GATE = " AND EXISTS (SELECT 1 FROM articles a WHERE a.id = article_fts.rowid AND a.quarantined IS NOT 1)"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from src.config import kv_store
    from src.database.country_form import stamp_new_store
    from src.database.fts import ensure_fts
    from src.database.fts_norm import install_pool_hook

    install_pool_hook()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 's.db'}")
    kv_store.kv_invalidate()
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    stamp_new_store(engine, had_tables=False)
    ensure_fts(engine)
    TS = sessionmaker(bind=engine, future=True)

    def _db():
        db = TS()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    with TS() as s:
        src = Source(name="Wire", domain="wire.test")
        s.add(src)
        s.flush()
        t0 = datetime(2026, 1, 1)

        def add(key, i, title, content, **kw):
            s.add(Article(url=f"https://{key}/{i}", canonical_url=f"https://{key}/{i}", source_id=src.id, title=title,
                          content=content, hash=f"{key}{i:063d}", published_at=t0 + timedelta(days=i), **kw))

        # "harbour": exactly CAP visible matches, and 4 quarantined ones that rank above them (the word in the title
        # and many times in the body), so raw matches pass the cap while visible ones only reach it.
        for i in range(CAP):
            add("h", i, f"story {i}", "a harbour story")
        for i in range(4):
            add("hq", i, "harbour harbour", "harbour " * 30, quarantined=True, quarantine_reason="navigation page")
        # "quay": more visible matches than the cap, so the lower bound stays.
        for i in range(CAP + 3):
            add("k", i, f"quay {i}", "a quay story")
        for i in range(2):
            add("kq", i, "quay quay", "quay " * 30, quarantined=True, quarantine_reason="navigation page")
        # "pier": the only article matching it that ranks first is quarantined; one visible match below it.
        add("p", 0, "pier note", "a pier")
        add("pq", 0, "pier pier", "pier " * 30, quarantined=True, quarantine_reason="navigation page")
        s.commit()
    monkeypatch.setattr(main_mod, "_MAX_FTS_CANDIDATES", CAP)
    limiter.reset()
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    limiter.reset()
    kv_store.kv_invalidate()


def _get(c, **params):
    r = c.get("/api/articles", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_quarantined_matches_never_fill_a_ranked_place(client):
    # Before: 9 raw matches past a cap of 5, 4 of the 5 ranked places quarantined, so 1 article listed, "At least 1",
    # and a cap of 5 named. Every visible match is listed now, and the total is exact.
    d = _get(client, query="harbour", limit=50)
    assert len(d["results"]) == CAP
    assert d["total"] == CAP and d["total_exact"] is True
    assert "candidate_cap" not in d


def test_a_lower_bound_is_still_said_when_visible_matches_pass_the_cap(client):
    d = _get(client, query="quay", limit=50)
    assert d["total_exact"] is False and d["candidate_cap"] == CAP
    # "At least N": N is reached by visible articles, every one of them listed.
    assert d["total"] == CAP == len(d["results"])
    assert all(r["title"].startswith("quay ") for r in d["results"])


def test_a_quarantined_top_match_leaves_the_visible_one_listed(client):
    d = _get(client, query="pier", limit=50)
    assert [r["title"] for r in d["results"]] == ["pier note"] and d["total_exact"] is True


def test_a_reader_who_includes_quarantined_items_ranks_them_as_before(client):
    d = _get(client, query="harbour", limit=50, include_quarantined="true")
    assert d["total_exact"] is False and d["candidate_cap"] == CAP and d["total"] == CAP
    assert sum(r["title"] == "harbour harbour" for r in d["results"]) == 4  # the ranked places are theirs, as asked


def test_the_ranked_order_of_visible_matches_is_unchanged(client, monkeypatch):
    """Leaving rows out of the ranking query never reorders the rows it keeps: bm25 scores one document at a time."""
    monkeypatch.setattr(main_mod, "_MAX_FTS_CANDIDATES", 100)
    for q in ("harbour", "quay", "pier"):
        every = [r["url"] for r in _get(client, query=q, limit=50, include_quarantined="true")["results"]]
        visible = [r["url"] for r in _get(client, query=q, limit=50)["results"]]
        assert visible == [u for u in every if "q/" not in u.split("://")[1][:3]], q


def test_the_gate_is_answered_by_the_quarantine_index_and_keeps_what_the_row_form_keeps(tmp_path):
    """The ranking query's gate reads no article row (row 541 measured the per-row form at 2.5-2.8 s on a 63,000-match term
    over 100,000 encrypted articles, against about 0.1 s for this one), and both forms keep the same rows in the same order,
    a never-judged NULL and a foreign stored value included."""
    import sqlite3

    from sqlalchemy import text

    import src.database.fts as fts
    from src.database.fts import ensure_fts

    engine = app_sqlite_engine(tmp_path / "g.db", future=True)
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    with sessionmaker(bind=engine, future=True)() as s:
        src = Source(name="W", domain="w.test")
        s.add(src)
        s.flush()
        for i, flag in enumerate([None, False, True, None, True, False, False, True]):
            s.add(Article(url=f"https://g/{i}", canonical_url=f"https://g/{i}", source_id=src.id, title=f"tide {i}",
                          content="tide " * (1 + i), hash=f"g{i:063d}", quarantined=flag))
        s.commit()
    con = sqlite3.connect(tmp_path / "g.db")
    try:
        con.execute("UPDATE articles SET quarantined = 'true' WHERE url = 'https://g/0'")  # as an additive restore may copy it
        con.commit()
        base = "SELECT rowid FROM article_fts WHERE article_fts MATCH 'tide'"
        order = " ORDER BY bm25(article_fts)"
        by_index = [r[0] for r in con.execute(base + fts._QUARANTINE_GATE + order)]
        by_row = [r[0] for r in con.execute(base + OLD_ROW_GATE + order)]
        assert by_index == by_row and len(by_index) == 5
        plan = " ".join(r[-1] for r in con.execute("EXPLAIN QUERY PLAN " + base + fts._QUARANTINE_GATE + order))
        assert "idx_article_quarantined" in plan and "SEARCH a " not in plan, plan
    finally:
        con.close()
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM articles WHERE quarantined IS 1")).scalar() == 3


# -- Every exclude_quarantined=True caller gets the same ids, in the same order, under the index form and the old row form.
#    Each caller reaches the gate only through fts.search_ids / fts.search_total (the guard below), so the matrix runs those
#    two the way each caller calls them, on a store whose quarantined rows rank among the matches.

_CALLER_QUERIES = [
    "tide", "tide OR reef", "tide NOT reef", '"tide reef"', "ti*", "NEAR(tide reef, 3)", "tide author:ana", "title:tide",
    "author:ana", "reef -tide",
]


@pytest.fixture()
def gated_store(tmp_path):
    from src.database.fts import ensure_fts
    from src.database.fts_norm import install_pool_hook

    install_pool_hook()
    engine = app_sqlite_engine(tmp_path / "m.db", future=True)
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    TS = sessionmaker(bind=engine, future=True)
    with TS() as s:
        src = Source(name="W", domain="w.test")
        s.add(src)
        s.flush()
        flags = [None, False, True, None, True, False, False, True, True, None, False, True]
        for i, flag in enumerate(flags * 3):
            words = ("tide " * (1 + i % 5)) + ("reef " * (i % 3)) + ("tidal " if i % 4 == 0 else "")
            s.add(Article(url=f"https://m/{i}", canonical_url=f"https://m/{i}", source_id=src.id, title=f"tide {i}" if i % 2 else f"reef {i}",
                          content=words, author="ana" if i % 3 else "bo", hash=f"m{i:063d}", quarantined=flag,
                          published_at=datetime(2026, 1, 1) + timedelta(days=i)))
        s.commit()
    return TS


def _every_caller_form(session):
    """Each exclude_quarantined=True call shape in src (the guard below lists the call sites)."""
    from sqlalchemy import text

    from src.database.fts import MAX_CANDIDATES, matches_sql, search_ids, search_total

    out = {}
    for q in _CALLER_QUERIES:
        out[("search_ids", q)] = search_ids(session, q, exclude_quarantined=True)  # framing, reporting, commodity, watches, claims, cards
        out[("search_ids+cap", q)] = search_ids(session, q, MAX_CANDIDATES + 1, exclude_quarantined=True)  # llm synthesis
        out[("search_ids:3", q)] = search_ids(session, q, 3, exclude_quarantined=True)  # a cap that cuts the matches
        out[("search_total", q)] = search_total(session, q, exclude_quarantined=True)  # omnibar, insights, watches
        every = matches_sql(q, exclude_quarantined=True)  # rows 1139/1142: commodity correlation, framing's total
        out[("matches_sql", q)] = None if every is None else sorted(r[0] for r in session.execute(text(every[0]), every[1]))
    return out


def test_every_exclude_quarantined_caller_gets_the_same_ids_and_order_under_both_gate_forms(gated_store, monkeypatch):
    import src.database.fts as fts

    with gated_store() as s:
        new = _every_caller_form(s)
        monkeypatch.setattr(fts, "_QUARANTINE_GATE", OLD_ROW_GATE)
        old = _every_caller_form(s)
    assert new == old
    assert any(isinstance(v, list) and len(v) > 3 for v in new.values()), "the matrix must reach real match sets"
    with gated_store() as s:  # and the gate is applied: no quarantined id in any answer
        from sqlalchemy import text

        hidden = {r[0] for r in s.execute(text("SELECT id FROM articles WHERE quarantined IS 1"))}
    assert hidden and not any(hidden & set(v) for v in new.values() if isinstance(v, list))


def test_every_exclude_quarantined_caller_goes_through_search_ids_or_search_total():
    """The matrix above covers a caller only if it reaches the gate through those two (or the title index, whose gate is its
    own and unchanged). A new caller of the private SQL builders would need its own equivalence test."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "src"
    # _field_only_sql and title_prefix_ids carry gates of their own (on articles a0, on the title index), unchanged here.
    allowed = {
        "search_ids", "search_total", "matches_sql", "title_prefix_ids", "_ranked_sql", "_field_only_ids", "_field_only_sql",
        "search_everywhere",
    }
    seen = set()
    for f in root.rglob("*.py"):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and any(k.arg == "exclude_quarantined" for k in node.keywords):
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "?")
                assert name in allowed, f"{f.relative_to(root.parent)}:{node.lineno} passes exclude_quarantined to {name}"
                seen.add(name)
    assert {"search_ids", "search_total"} <= seen


def test_an_index_entry_with_no_article_row_is_never_listed(client):
    """The gate's one deliberate difference from its old row form (fts._QUARANTINE_GATE): an index entry whose article row is
    gone passes the gate, and the list still never shows it, because the resolve reads ``articles``."""
    from sqlalchemy import text

    from src.database.session import get_db

    db = next(app.dependency_overrides[get_db]())
    try:
        db.execute(text("INSERT INTO article_fts(rowid, title, content) VALUES (987654, 'pier ghost', 'pier pier pier')"))
        db.commit()
    finally:
        db.close()
    d = _get(client, query="pier", limit=50)
    assert [r["title"] for r in d["results"]] == ["pier note"] and d["total"] == 1 and d["total_exact"] is True
