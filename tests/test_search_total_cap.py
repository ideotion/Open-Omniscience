"""R864 (1) and (3), row 508: a search total is never shown as exact unless it is.

Full-text search ranks a bounded number of candidates (``fts.MAX_CANDIDATES``, 20,000). A query matching more
used to report the count among those as its total, which the screen showed as exact, and a sort other than
relevance ordered those only, with nothing saying so. Now the payload says the total is a lower bound and
names the cap, the ordering carries a visible statement for every non-relevance sort, and the export says the
same. The cap is patched down to a handful here, so a small corpus crosses it.
"""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import src.api.main as main_mod
from src.api.main import app
from src.api.ratelimit import limiter
from src.api.search_filters import _CAP_STATEMENTS, result_ordering
from src.database.models import Article, Base, Source
from src.database.session import get_db
from tests._app_engine import app_sqlite_engine

CAP = 5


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
        # 12 "broad" matches (more than CAP), exactly CAP "exact" matches, one quarantined broad match.
        for i in range(12):
            s.add(Article(url=f"https://b/{i}", canonical_url=f"https://b/{i}", source_id=src.id, title=f"broad {i}",
                          content="broad story " * (1 + i % 3), hash=f"b{i:063d}", published_at=t0 + timedelta(days=i)))
        for i in range(CAP):
            s.add(Article(url=f"https://e/{i}", canonical_url=f"https://e/{i}", source_id=src.id, title=f"exact {i}",
                          content="exact story", hash=f"e{i:063d}", published_at=t0 + timedelta(days=i)))
        s.add(Article(url="https://q/0", canonical_url="https://q/0", source_id=src.id, title="broad q",
                      content="broad story", hash=f"q{0:063d}", quarantined=True, quarantine_reason="navigation page"))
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


def test_a_query_past_the_cap_reports_a_lower_bound_and_names_the_cap(client):
    d = _get(client, query="broad")
    assert d["total_exact"] is False
    assert d["candidate_cap"] == CAP
    assert d["total"] <= CAP  # what was counted: the most relevant matches only
    assert "cap_statement" not in d["ordering"]  # relevance: the list IS the most relevant matches


def test_exactly_the_cap_is_still_exact(client):
    d = _get(client, query="exact")
    assert d["total_exact"] is True and d["total"] == CAP
    assert "candidate_cap" not in d


def test_a_browse_and_a_narrow_query_are_exact(client):
    assert _get(client)["total_exact"] is True
    narrow = _get(client, query="exact 3")
    assert narrow["total_exact"] is True and "candidate_cap" not in narrow


@pytest.mark.parametrize("sort_by", ["date", "source", "title", "language", "words", "sentiment", "top_keyword"])
def test_a_sorted_list_past_the_cap_says_it_sorted_the_most_relevant_only(client, sort_by):
    d = _get(client, query="broad", sort_by=sort_by, sort_dir="desc")
    assert d["ordering"]["among_most_relevant"] == CAP
    assert d["ordering"]["cap_statement"] == _CAP_STATEMENTS[sort_by]
    assert "{n}" in d["ordering"]["cap_statement"]  # a template the screen fills after translating
    assert "cap_statement" not in _get(client, query="exact", sort_by=sort_by)["ordering"]


def test_every_cap_statement_is_a_translated_key():
    import json
    from pathlib import Path

    loc = Path(__file__).resolve().parent.parent / "src" / "static" / "locales"
    for f in sorted(loc.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        for key in [*_CAP_STATEMENTS.values(), "At least {n} results (showing {shown})",
                    "Only the {n} most relevant matches are listed and sorted; the full count was not made."]:
            assert key in d and "{n}" in d[key], (f.name, key)


def test_result_ordering_states_the_cap_only_where_it_applies():
    assert "cap_statement" not in result_ordering("x", None, None, capped_at=20000)  # relevance
    assert "cap_statement" not in result_ordering("x", "date", "desc")  # not capped
    o = result_ordering("x", "keyword_count", "desc", capped_at=20000)
    assert o["cap_statement"] == _CAP_STATEMENTS["keyword_count"] and o["among_most_relevant"] == 20000
    # keyword_count not applied (no keyword resolved): the order is relevance, so no statement
    assert "cap_statement" not in result_ordering("x", "keyword_count", "desc", keyword_resolved=False, capped_at=20000)


def test_the_export_says_what_the_list_says(client):
    r = client.get("/api/articles/export", params={"query": "broad", "sort_by": "date", "format": "csv"})
    assert r.status_code == 200, r.text
    assert r.headers["X-OO-Candidate-Cap"] == str(CAP)
    note = r.headers["X-OO-Ordering-Note"]
    assert f"the {CAP} most relevant" in note and "Sorted by date" in note and "{n}" not in note
    assert len(list(csv.reader(io.StringIO(r.text)))) - 1 <= CAP
    j = client.get("/api/articles/export", params={"query": "broad", "sort_by": "date", "format": "json"}).json()
    assert j["candidate_cap"] == CAP and j["cap_note"] == note
    assert j["ordering"]["cap_statement"] == _CAP_STATEMENTS["date"]
    plain = client.get("/api/articles/export", params={"query": "exact", "format": "csv"})
    assert "X-OO-Candidate-Cap" not in plain.headers and "X-OO-Ordering-Note" not in plain.headers


def test_a_query_with_no_ranked_part_never_reaches_the_cap(client):
    """Field filters alone are a browse: it never takes the capped candidate list, so it is never called a lower bound.
    (``NOT exact``, a negative alone, is refused since row 1030: see the tests at the end of this file.)"""
    d = _get(client, query="author:nobody NOT exact")
    assert d["total_exact"] is True and "candidate_cap" not in d

def test_the_analysis_list_and_the_synthesis_pool_say_at_least_past_the_cap():
    """The two other places the list's total is drawn read ``total_exact`` too (the independent read's finding)."""
    from pathlib import Path

    js = (Path(__file__).resolve().parent.parent / "src" / "static" / "app-analysis.js").read_text(encoding="utf-8")
    total_line = js[js.index('id="an-art-total"'):][:400]
    assert "total_exact === false" in total_line and "At least {n} articles" in total_line
    assert "totalExact: data.total_exact !== false" in js
    matched = js[js.index('t("Matched")'):][:300]
    assert "totalExact === false" in matched and "At least {n} articles" in matched


# --- Row 1030 (audit D4-1): a query of exclusions alone is refused, never answered with every article ---------------

@pytest.mark.parametrize("q", ["NOT broad", "NOT broad NOT exact", "NOT (broad OR exact)", "-broad", "-broad -exact", "-(broad OR exact)"])
def test_a_query_of_exclusions_alone_is_refused_in_the_list_and_the_export(client, q):
    from src.database.fts import EXCLUSIONS_ONLY_CODE, EXCLUSIONS_ONLY_NOTICE

    r = client.get("/api/articles", params={"query": q})
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == {"error": EXCLUSIONS_ONLY_NOTICE, "code": EXCLUSIONS_ONLY_CODE, "i18n": True}  # row 1122
    for fmt in ("csv", "json"):
        e = client.get("/api/articles/export", params={"query": q, "format": fmt})
        assert e.status_code == 400, e.text  # no file of the whole corpus with the query in its header
        assert e.json()["detail"]["code"] == EXCLUSIONS_ONLY_CODE
    # the omnibar's own words for the same text
    assert EXCLUSIONS_ONLY_NOTICE.startswith("Query not searchable as typed")


def test_exclusions_beside_a_word_or_a_field_still_run(client):
    d = _get(client, query="story NOT exact")
    assert d["total"] > 0 and not any(a["title"].startswith("exact") for a in d["results"])
    f = _get(client, query="source:wire.test NOT broad")
    assert f["total"] == CAP and all(a["title"].startswith("exact") for a in f["results"])


def test_a_minus_excludes_as_not_does(client):
    """Row 1054 (audit D4-3): ``-word`` made the word REQUIRED; it now excludes, with the same rows as ``NOT word``."""
    for minus, word in (("story -exact", "story NOT exact"), ('story -"exact"', 'story NOT "exact"'),
                        ("source:wire.test -broad", "source:wire.test NOT broad")):
        a, b = _get(client, query=minus), _get(client, query=word)
        assert a["total"] == b["total"] > 0, minus
        assert [r["id"] for r in a["results"]] == [r["id"] for r in b["results"]], minus


def test_the_refusal_is_said_in_the_readers_language():
    from pathlib import Path

    from src.database.fts import EXCLUSIONS_ONLY_CODE, EXCLUSIONS_ONLY_NOTICE

    js = Path("src/static/app-analysis.js").read_text(encoding="utf-8")
    assert f'e.detail.code === "{EXCLUSIONS_ONLY_CODE}"' in js
    assert f't("{EXCLUSIONS_ONLY_NOTICE}")' in js
    import json

    for loc in Path("src/static/locales").glob("*.json"):
        assert EXCLUSIONS_ONLY_NOTICE in json.loads(loc.read_text(encoding="utf-8")), loc.name
