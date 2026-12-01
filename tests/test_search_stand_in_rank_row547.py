"""Row 547: with quarantined items included, a stand-in row never takes a ranked place the list then hides.

A stand-in is the place-holder a repair writes for a lost article: quarantined, with the reason ``stand_in.ARTICLE_REASON``
and the text ``(lost articles N)``. The list leaves stand-ins out in every view (``main._quarantine_gate``), and the
ranking query left them out only with quarantined items excluded. So in the view that includes them, a search for
"lost" or "articles" ranked the stand-ins, the list hid them, and the page listed fewer matches than it had and could
say "At least N" because of them. The cap is patched to 3 here.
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
from src.database.stand_in import ARTICLE_REASON, LOST_TEXT
from tests._app_engine import app_sqlite_engine

CAP = 3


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

        # 3 real articles about lost articles, 1 quarantined real one, and 3 stand-ins whose whole text is the query.
        for i in range(CAP):
            add("a", i, f"archive {i}", "the archive found the lost articles of a closed paper")
        add("aq", 0, "archive q", "lost articles lost articles", quarantined=True, quarantine_reason="navigation page")
        for n in range(3):
            lost = LOST_TEXT.format(table="articles", row_id=900 + n)
            s.add(Article(url=lost, canonical_url=lost, source_id=src.id, title=lost, content=lost, hash=lost,
                          quarantined=True, quarantine_reason=ARTICLE_REASON))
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


def test_a_stand_in_never_takes_a_ranked_place_when_quarantined_items_are_included(client):
    # Before: 7 raw matches past a cap of 3, the 3 stand-ins ranked first and hidden, so nothing real listed. Now the cap
    # counts what this view can show: 3 real + 1 quarantined real article, still past 3.
    d = _get(client, query="lost articles", limit=50, include_quarantined="true")
    titles = [r["title"] for r in d["results"]]
    assert len(titles) == CAP and not any(t.startswith("(lost") for t in titles), titles
    assert d["total"] == CAP and d["total_exact"] is False and d["candidate_cap"] == CAP


def test_the_default_view_is_unchanged(client):
    d = _get(client, query="lost articles", limit=50)
    assert sorted(r["title"] for r in d["results"]) == [f"archive {i}" for i in range(CAP)]
    assert d["total_exact"] is True


def test_the_stand_in_gate_reads_the_hash_index_and_binds_its_bounds(client):
    import src.database.fts as fts

    sql, bound = fts._ranked_sql('"lost"', "", {}, weights=None, exclude_quarantined=False, limit=5, with_score=False,
                                 exclude_stand_ins=True)
    assert fts._STAND_IN_GATE in sql and bound["oo_si_lo"] == "(lost articles " and bound["oo_si_hi"][-1] == ":"
    sql2, bound2 = fts._ranked_sql('"lost"', "", {}, weights=None, exclude_quarantined=True, limit=5, with_score=False,
                                   exclude_stand_ins=True)
    assert fts._STAND_IN_GATE not in sql2 and "oo_si_lo" not in bound2  # a stand-in is quarantined: one gate is enough


def test_an_article_leaving_with_its_source_never_takes_a_ranked_place_in_the_quarantined_view(client):
    # R856 (4) (Plan, on merging row 547 with lane S's gate): the view that includes quarantined items still never shows an
    # article whose source's delete is open (main._deletion_pending_gate), so its ranking leaves those out too. Three
    # articles of a leaving source rank above two kept ones; with a cap of 3 they filled the ranked places and the list
    # showed fewer matches than it had.
    import json

    from src.database import segment_delete
    from src.database.models import DerivedMeta
    from src.database.session import get_db

    db = next(app.dependency_overrides[get_db]())
    gone, kept = Source(name="Gone", domain="gone.test"), Source(name="Kept", domain="kept.test")
    db.add_all([gone, kept])
    db.flush()
    t0 = datetime(2026, 2, 1)
    for i in range(3):
        db.add(Article(url=f"https://gone/{i}", canonical_url=f"https://gone/{i}", source_id=gone.id, title=f"harbour {i}",
                       content="harbour harbour harbour harbour", hash=f"g{i:063d}", published_at=t0))
    for i in range(2):
        db.add(Article(url=f"https://kept/{i}", canonical_url=f"https://kept/{i}", source_id=kept.id, title=f"quay {i}",
                       content="a quiet harbour", hash=f"k{i:063d}", published_at=t0))
    rec = {"v": 2, "source": gone.id, "segments": [], "shifts": {}}
    db.add(DerivedMeta(key=segment_delete.INTENT_PREFIX + str(gone.id), value=json.dumps(rec)))
    db.commit()
    db.close()
    d = _get(client, query="harbour", limit=50, include_quarantined="true")
    assert sorted(r["title"] for r in d["results"]) == ["quay 0", "quay 1"], d["results"]
    assert d["total"] == 2 and d["total_exact"] is True


def test_the_quarantined_views_ranking_names_the_leaving_sources_in_each_file():
    import inspect

    import src.database.fts as fts
    from src.database import segment_search

    shared, _b = fts._ranked_sql('"x"', "", {}, weights=(1.0, 1.0), exclude_quarantined=False, limit=5, with_score=True,
                                 exclude_stand_ins=True)
    assert "derived_meta" in shared, "the shared file reads the open deletes itself"
    seg, _b = fts._ranked_sql('"x"', "", {}, weights=(1.0, 1.0), exclude_quarantined=False, limit=5, with_score=True,
                              exclude_stand_ins=True, leaving=[7, 3, 7])
    assert "derived_meta" not in seg and "source_id IN (3,7)" in seg and fts._STAND_IN_GATE in seg
    none, _b = fts._ranked_sql('"x"', "", {}, weights=(1.0, 1.0), exclude_quarantined=False, limit=5, with_score=True,
                               exclude_stand_ins=True, leaving=[])
    assert "source_id IN" not in none and "derived_meta" not in none
    raw, _b = fts._ranked_sql('"x"', "", {}, weights=(1.0, 1.0), exclude_quarantined=False, limit=5, with_score=True)
    assert "source_id IN" not in raw and fts._STAND_IN_GATE not in raw, "a raw caller keeps the raw match set"
    src = inspect.getsource(segment_search.search_everywhere)
    assert "if exclude_quarantined or exclude_stand_ins:" in src
