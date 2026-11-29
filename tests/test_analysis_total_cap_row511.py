"""R864, row 511: the analysis tabs never show a matched total as exact unless it is.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The Explore analysis tabs and simple mode read ``total_matched`` (or ``corpus_total``) from ``_resolve_corpus``,
which counts the matches among the candidates full-text search ranks (``fts.MAX_CANDIDATES``). Past that cap it
was shown as exact, beside the article list's own "At least N results" (row 508). Now every such payload carries
row 508's names, ``total_exact`` and, past the cap, ``candidate_cap``; the renderers say "At least N articles".
The cap is patched down to a handful here, so a small corpus crosses it.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import src.api.insights as insights_mod
import src.api.main as main_mod
from src.api.main import app
from src.api.ratelimit import limiter
from src.database.models import Article, Base, Source
from src.database.session import get_db
from tests._app_engine import app_sqlite_engine

CAP = 5
_ROOT = Path(__file__).resolve().parents[1]

# Every route whose payload states a matched total of the analysis set, and the key it states it under.
_TOTAL_ROUTES = [
    ("/api/insights/corpus-keywords", "total_matched"),
    ("/api/insights/corpus-www", "total_matched"),
    ("/api/insights/corpus-sentiment", "total_matched"),
    ("/api/insights/corpus-sources", "total_matched"),
    ("/api/insights/corpus-coordination", "total_matched"),
    ("/api/insights/corpus-source-language-facets", "corpus_total"),
    ("/api/links/corpus", "total_matched"),
    ("/api/medical/corpus-papers", "total_matched"),
]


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
        # 12 "broad" matches (more than CAP) and exactly CAP "exact" matches.
        for i in range(12):
            s.add(Article(url=f"https://b/{i}", canonical_url=f"https://b/{i}", source_id=src.id, title=f"broad {i}",
                          content="broad story " * (1 + i % 3), hash=f"b{i:063d}", published_at=t0 + timedelta(days=i)))
        for i in range(CAP):
            s.add(Article(url=f"https://e/{i}", canonical_url=f"https://e/{i}", source_id=src.id, title=f"exact {i}",
                          content="exact story", hash=f"e{i:063d}", published_at=t0 + timedelta(days=i)))
        s.commit()
    monkeypatch.setattr(main_mod, "_MAX_FTS_CANDIDATES", CAP)
    monkeypatch.setattr(insights_mod, "_CACHE_TTL_S", 0)  # every request computes; none is served from another's cache
    limiter.reset()
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    limiter.reset()
    kv_store.kv_invalidate()


@pytest.mark.parametrize(("route", "key"), _TOTAL_ROUTES)
def test_past_the_cap_the_total_is_marked_a_lower_bound_with_the_cap_named(client, route, key):
    r = client.get(route, params={"query": "broad"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d[key] == CAP  # the count among the ranked candidates, as before -- now said to be a lower bound
    assert d["total_exact"] is False and d["candidate_cap"] == CAP


@pytest.mark.parametrize(("route", "key"), _TOTAL_ROUTES)
def test_at_exactly_the_cap_the_total_stays_exact(client, route, key):
    d = client.get(route, params={"query": "exact"}).json()
    assert d[key] == CAP and d["total_exact"] is True and "candidate_cap" not in d


@pytest.mark.parametrize(("route", "key"), _TOTAL_ROUTES)
def test_an_explicit_article_set_is_never_called_capped(client, route, key):
    d = client.get(route, params={"article_ids": ",".join(str(i) for i in range(1, 15))}).json()
    assert d["total_exact"] is True and "candidate_cap" not in d


def test_every_payload_that_states_a_matched_total_carries_the_flag():
    """A route added later that states ``total_matched`` from ``_resolve_corpus`` must say whether it is exact."""
    for rel in ("src/api/insights.py", "src/api/link_analysis.py", "src/api/medical.py"):
        text = (_ROOT / rel).read_text(encoding="utf-8")
        stated = len(re.findall(r'"(?:total_matched|corpus_total)"\]? *[:=] *total\b', text))
        flagged = text.count("total_flags(_capped)")
        assert stated and flagged >= stated, (rel, stated, flagged)


def test_the_synthesis_total_past_the_cap_is_marked_a_lower_bound(monkeypatch):
    """The synthesis reads search_ids itself; past the cap its "top n of N" says "at least"."""
    import src.api.llm as llm_mod

    src = (_ROOT / "src/api/llm.py").read_text(encoding="utf-8")
    assert "MAX_CANDIDATES + 1" in src and '"total_exact": total_exact' in src
    assert llm_mod.MAX_CANDIDATES > 0


def test_the_renderers_say_at_least_when_the_total_is_not_exact():
    simple = (_ROOT / "src/static/simple/simple.js").read_text(encoding="utf-8")
    assert 'exact === false ? t("At least {n} articles"' in simple
    assert "matchedTotal(www.total_matched, www.total_exact)" in simple
    assert "matchedTotal(lr.data.corpus_total, lr.data.total_exact)" in simple
    assert "fmtInt(www.total_matched)" not in simple and "fmtInt(lr.data.corpus_total)" not in simple
    full = (_ROOT / "src/static/app-analysis.js").read_text(encoding="utf-8")
    assert 'r.total_exact === false\n            ? TF("top {n} of at least {total}"' in full
