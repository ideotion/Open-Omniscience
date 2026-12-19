"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1214 (R1099, R1101): Search reads a query across languages by default (cross-language expansion), but a signed
evidence bundle and a methods appendix made from the same search used the literal query only, while saying the file
held "every article the query matched" (audit 12-19 M-1: Search 9, file 3, "complete").

Now the export, its review and the appendix take the article set Search showed: the request carries Search's reading
(expansion and its cap, the reader's language, sense choices, exact mode, NEAR), the scope is read through the same
hook, the signed manifest records the reading (expansion on or off, the forms added and their languages), the 100,000
cap and its exact-count refusal apply to the expanded set, and a save whose set changed since the review is refused.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.database.models import Article, Source
from src.database.session import init_db, session_scope
from src.reporting import evidence as ev
from src.reporting import evidence_scope
from tests.js_source_helper import function_body

_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def key_path(tmp_path, monkeypatch) -> Path:
    p = tmp_path / "keys" / "evidence_ed25519.pem"
    monkeypatch.setattr(ev, "_default_key_path", lambda: p)
    return p


def _seed(marker: str, words: list[tuple[str, str]]) -> list[int]:
    init_db()
    ids: list[int] = []
    with session_scope() as s:
        domain = f"reading-{uuid.uuid4().hex[:8]}.example"
        src = Source(name=f"Reading {domain}", domain=domain, language="en")
        s.add(src)
        s.flush()
        for i, (lang, word) in enumerate(words):
            a = Article(url=f"https://{domain}/a/{i}", canonical_url=f"https://{domain}/a/{i}", source_id=src.id,
                        title=f"{word} {marker} {i}", content=f"{word} {marker} body {i} " * 4, language=lang,
                        hash=uuid.uuid4().hex + uuid.uuid4().hex)
            s.add(a)
            s.flush()
            ids.append(a.id)
    return ids


_WORDS = [("en", "climate")] * 3 + [("fr", "climat")] * 3 + [("de", "Klima")] * 3


def _search_total(client, query: str, **params) -> int:
    r = client.get("/api/articles", params={"query": query, "limit": 100, **params})
    assert r.status_code == 200, r.text
    return int(r.json()["total"])


def test_the_file_holds_the_set_search_showed_with_other_languages(key_path):
    marker = "rd" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    query = f"climate AND {marker}"
    with TestClient(app) as client:
        shown = _search_total(client, query, ui_lang="en")
        assert shown == 9, "Search adds the French and German forms"
        plan = client.post("/api/reports/evidence/plan", json={"query": query, "ui_lang": "en"}).json()
        assert plan["articles"] == shown
        reading = plan["reading"]
        assert reading["expand"] is True and reading["exact"] is False
        term = next(t for t in reading["expanded_terms"] if t["term"] == "climate")
        assert "climat" in term["languages"].get("fr", []) and "klima" in term["languages"].get("de", [])
        bundle = client.post("/api/reports/evidence", json={"query": query, "ui_lang": "en"}).json()
        scope = bundle["manifest"]["scope"]
        assert scope["match_count"] == shown and len(bundle["manifest"]["items"]) == shown
        assert scope["reading"] == reading, "the signed record is what the review showed"
        assert client.post("/api/reports/evidence/verify", json={"bundle": bundle}).json()["verified"] is True
        md = client.post("/api/reports/methods", json={"query": query, "ui_lang": "en"}).json()
        assert md["article_count"] == shown
        assert "**Read as Search reads it:** cross-language expansion on" in md["markdown"]
        assert "`climate` also searched as" in md["markdown"] and "`climat`" in md["markdown"]


@pytest.mark.parametrize("params", [{"expand": False}, {"exact": True}])
def test_expansion_off_or_exact_reads_only_the_words_as_typed(key_path, params):
    marker = "rd" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    query = f"climate AND {marker}"
    with TestClient(app) as client:
        shown = _search_total(client, query, **{k: str(v).lower() for k, v in params.items()})
        assert shown == 3
        plan = client.post("/api/reports/evidence/plan", json={"query": query, **params}).json()
        assert plan["articles"] == shown and plan["reading"]["expand"] is False
        assert plan["reading"]["expanded_terms"] == []
        md = client.post("/api/reports/methods", json={"query": query, **params}).json()["markdown"]
        assert "cross-language expansion off" in md


def test_the_cap_and_its_exact_count_apply_to_the_expanded_set(key_path, monkeypatch):
    marker = "rd" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    monkeypatch.setattr(evidence_scope, "MAX_ARTICLES", 5)
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"query": f"climate AND {marker}"})
        assert r.status_code == 413 and r.json()["detail"]["matching"] == 9, r.text
        ok = client.post("/api/reports/evidence/plan", json={"query": f"climate AND {marker}", "expand": False})
        assert ok.status_code == 200 and ok.json()["articles"] == 3
    assert not key_path.exists()


def test_a_save_whose_search_changed_since_the_review_is_refused(key_path):
    marker = "rd" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    query = f"climate AND {marker}"
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"query": query}).json()
        expected = {"articles": plan["articles"], "left_out": plan["left_out"], "ids_sha256": plan["ids_sha256"]}
        _seed(marker, [("de", "Klima")])  # a new German match lands between the review and the save
        r = client.post("/api/reports/evidence", json={"query": query, "expected": expected})
        assert r.status_code == 409 and r.json()["detail"] == evidence_scope.SEARCH_CHANGED_SINCE_REVIEW, r.text
        assert not key_path.exists(), "a refused save makes no key"
        plan2 = client.post("/api/reports/evidence/plan", json={"query": query}).json()
        expected2 = {"articles": plan2["articles"], "left_out": plan2["left_out"], "ids_sha256": plan2["ids_sha256"]}
        ok = client.post("/api/reports/evidence", json={"query": query, "expected": expected2})
        assert ok.status_code == 200 and len(ok.json()["manifest"]["items"]) == 10


def test_the_export_buttons_send_searchs_reading_and_the_save_its_review():
    tools = (_ROOT / "src" / "static" / "app-ai-tools.js").read_text(encoding="utf-8")
    reading = function_body(tools, "_reportReading")
    for k in ("expand", "literal_cap", "ui_lang", "sense", "exact", "near", "_anApplyLens"):
        assert k in reading, k
    scope = function_body(tools, "_reportScope")
    assert scope.count("_reportReading(") == 2 and "searchParams()" in scope
    evjs = (_ROOT / "src" / "static" / "app-evidence.js").read_text(encoding="utf-8")
    assert "scope.query" in function_body(evjs, "evidenceSaveBody")
    assert "refused: the library changed since the review" in function_body(evjs, "_evListChanged")
    assert "evidenceReadingHtml(plan, t, tf)" in evjs
