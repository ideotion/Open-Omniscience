"""Row 1055 (audit D4-4): a publication-date range cannot hold an article with no publication date, and the search
dropped those silently. The list now says how many matched everything else: ``undated_left_out`` = ``{"count": N,
"exact": bool}``, beside the total, for a text search and a browse, from the URL range and the advanced one alike."""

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
        wire, other = Source(name="Wire", domain="wire.test"), Source(name="Other", domain="other.test")
        s.add_all([wire, other])
        s.flush()
        t0 = datetime(2026, 1, 1)
        n = 0

        def add(src, content, when, **kw):
            nonlocal n
            n += 1
            s.add(Article(url=f"https://a/{n}", canonical_url=f"https://a/{n}", source_id=src.id, title=f"t {n}",
                          content=content, hash=f"{n:064d}", published_at=when, **kw))

        for i in range(6):  # dated flood stories, two inside January
            add(wire, "flood story", t0 + timedelta(days=10 * i))
        for _ in range(3):  # undated flood stories: a range cannot hold them
            add(wire, "flood story", None)
        add(other, "flood story", None)  # undated, another source
        add(wire, "drought story", None)  # undated, another word
        add(wire, "flood story", None, quarantined=True, quarantine_reason="navigation page")  # never counted
        s.commit()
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


def test_a_text_search_in_a_range_says_how_many_undated_matches_it_leaves_out(client):
    d = _get(client, query="flood", start_date="2026-01-01", end_date="2026-01-31")
    assert d["total"] == 4  # days 0, 10, 20 and 30 (31 January)
    assert d["undated_left_out"] == {"count": 4, "exact": True}  # three Wire, one Other; the quarantined one is not shown


def test_the_other_filters_still_apply_to_the_undated_count(client):
    d = _get(client, query="flood", source="Wire", start_date="2026-01-01")
    assert d["undated_left_out"] == {"count": 3, "exact": True}
    assert _get(client, query="drought", end_date="2026-12-31")["undated_left_out"] == {"count": 1, "exact": True}


def test_a_browse_in_a_range_says_it_too(client):
    d = _get(client, start_date="2026-01-01")
    assert d["total"] == 6 and d["undated_left_out"] == {"count": 5, "exact": True}


def test_no_range_says_nothing(client):
    assert "undated_left_out" not in _get(client, query="flood")
    assert "undated_left_out" not in _get(client)


def test_no_match_counts_zero(client):
    assert _get(client, query="zzzqq", start_date="2026-01-01")["undated_left_out"] == {"count": 0, "exact": True}


def test_at_the_ranking_cap_the_count_is_a_lower_bound(client, monkeypatch):
    monkeypatch.setattr(main_mod, "_MAX_FTS_CANDIDATES", 3)
    d = _get(client, query="flood", start_date="2026-01-01")
    assert d["undated_left_out"]["exact"] is False
