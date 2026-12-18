"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1135 (R1078) and row 1136 (R1079): a signed evidence bundle and a methods appendix made from a search hold EVERY
article the search matched, or are refused before anything is written, naming the exact count.

Before, a query scope was ``search_ids(db, query)``, whose default limit is the search list's 20,000 best matches, so a
broad search was signed as a bundle of the best 20,000 with nothing saying so. These tests hold the new promises:

* the scope is read unranked and uncapped below the limit (no relevance cut), and the manifest records the query, the
  exact count and that the set is complete;
* past the limit the plan, the export and the appendix refuse with 413 and the exact count, and no key is made;
* verification checks the stated counts against the items, and a bundle made before this still verifies;
* the articles are read in chunks and let go, so the scope's stored text is never held at once;
* the appendix prints the exact count and says which set it is (row 1136).
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.api.main import app
from src.database.models import Article, Source
from src.database.session import SessionLocal, init_db, session_scope
from src.reporting import evidence as ev
from src.reporting import evidence_scope


def _seed(word: str, n: int) -> list[int]:
    init_db()
    ids: list[int] = []
    with session_scope() as s:
        domain = f"evscope-{uuid.uuid4().hex[:8]}.example"
        src = Source(name=f"Scope {domain}", domain=domain, language="en")
        s.add(src)
        s.flush()
        for i in range(n):
            a = Article(
                url=f"https://{domain}/a/{i}",
                canonical_url=f"https://{domain}/a/{i}",
                source_id=src.id,
                title=f"{word} item {i}",
                content=f"{word} body {i} " * 5,
                language="en",
                hash=uuid.uuid4().hex + uuid.uuid4().hex,
            )
            s.add(a)
            s.flush()
            ids.append(a.id)
    return ids


@pytest.fixture()
def key_path(tmp_path, monkeypatch) -> Path:
    p = tmp_path / "keys" / "evidence_ed25519.pem"
    monkeypatch.setattr(ev, "_default_key_path", lambda: p)
    return p


def _word() -> str:
    return "scope" + uuid.uuid4().hex[:10]


def test_a_search_bundle_holds_every_match_and_says_so(key_path, monkeypatch):
    word = _word()
    ids = _seed(word, 7)
    monkeypatch.setattr(evidence_scope, "MAX_ARTICLES", 7)  # exactly at the limit: still every one
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"query": word}).json()
        bundle = client.post("/api/reports/evidence", json={"query": word, "case_name": "c"}).json()
    assert plan["articles"] == 7 and plan["scope_complete"] is True
    m = bundle["manifest"]
    assert sorted(it["id"] for it in m["items"]) == sorted(ids)
    assert m["scope"] == {"query": word, "complete": True, "match_count": 7}
    assert m["item_count"] == 7
    assert ev.verify_bundle(bundle)[0] is True


def test_past_the_limit_every_route_refuses_with_the_exact_count_and_writes_nothing(key_path, monkeypatch):
    word = _word()
    _seed(word, 6)
    monkeypatch.setattr(evidence_scope, "MAX_ARTICLES", 5)
    with TestClient(app) as client:
        for path in ("/api/reports/evidence/plan", "/api/reports/evidence", "/api/reports/methods"):
            r = client.post(path, json={"query": word})
            assert r.status_code == 413, (path, r.text)
            d = r.json()["detail"]
            assert d["reason"] == "scope_too_large" and d["matching"] == 6 and d["limit"] == 5, d
            assert "6" in d["error"] and "Nothing was written" in d["error"]
        r = client.post("/api/reports/methods", json={"query": word, "include_bundle": True})
        assert r.status_code == 413
    assert not key_path.exists(), "a refused export must not create the signing key"


def test_an_explicit_id_list_past_the_limit_is_refused_not_cut(key_path, monkeypatch):
    ids = _seed(_word(), 4)
    monkeypatch.setattr(evidence_scope, "MAX_ARTICLES", 3)
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"article_ids": ids})
    assert r.status_code == 413 and r.json()["detail"]["matching"] == 4


def test_the_scope_is_read_unranked_with_no_relevance_cut(monkeypatch):
    seen = {}

    def ids(db, query, *a, **kw):
        seen.update(kw)
        return [3, 1, 2]

    monkeypatch.setattr(evidence_scope, "search_total", lambda db, q, **kw: 3)
    monkeypatch.setattr(evidence_scope, "search_ids", ids)
    assert evidence_scope.query_scope_ids(None, "x", limit=10) == [1, 2, 3]
    assert seen["ranked"] is False and seen["limit"] == 11 and seen["exclude_quarantined"] is True


def test_the_count_is_taken_before_any_id_is_read(monkeypatch):
    """At a million matches the refusal costs a count, not a million ids."""

    def never(*a, **kw):
        raise AssertionError("ids were read for a scope already known to be too large")

    monkeypatch.setattr(evidence_scope, "search_total", lambda db, q, **kw: 1_000_000)
    monkeypatch.setattr(evidence_scope, "search_ids", never)
    with pytest.raises(HTTPException) as exc:
        evidence_scope.query_scope_ids(None, "x", limit=100_000)
    assert exc.value.status_code == 413 and exc.value.detail["matching"] == 1_000_000


def test_a_set_that_grew_past_the_limit_after_the_count_is_still_refused(monkeypatch):
    monkeypatch.setattr(evidence_scope, "search_total", lambda db, q, **kw: 5)
    monkeypatch.setattr(evidence_scope, "search_ids", lambda db, q, **kw: list(range(kw["limit"])))
    with pytest.raises(HTTPException) as exc:
        evidence_scope.query_scope_ids(None, "x", limit=5)
    assert exc.value.detail["matching"] == 6


def test_articles_are_read_in_chunks_and_let_go(monkeypatch):
    ids = _seed(_word(), 5)
    db = SessionLocal()
    try:
        held = []
        for a in evidence_scope.iter_articles(db, ids, chunk=2):
            held.append(len(db.identity_map))
            assert a.id in ids
        assert max(held) <= 2 + 1, held  # a chunk (and at most a source row), never the whole scope
        assert len(db.identity_map) <= 1
    finally:
        db.close()


def _signed(manifest_edit, key=None):
    key = key or Ed25519PrivateKey.generate()
    items = [{"id": i, "x": i} for i in range(3)]
    leaves = [ev._leaf(it) for it in items]
    manifest = {"bundle_version": ev.BUNDLE_VERSION, "item_count": 3, "items": items,
                "merkle_root": ev.compute_merkle_root(leaves), "scope": {"query": "q", "complete": True, "match_count": 3}}
    manifest_edit(manifest)
    return ev.sign_manifest(manifest, key)


def test_verification_checks_the_stated_counts_even_when_the_signature_is_good():
    assert ev.verify_bundle(_signed(lambda m: None))[0] is True
    ok, reason = ev.verify_bundle(_signed(lambda m: m["scope"].update(match_count=20000)))
    assert not ok and "scope count mismatch" in reason
    ok, reason = ev.verify_bundle(_signed(lambda m: m["scope"].update(complete=False)))
    assert not ok and "not marked complete" in reason
    ok, reason = ev.verify_bundle(_signed(lambda m: m.update(item_count=4)))
    assert not ok and "item count mismatch" in reason


def test_a_bundle_made_before_row_1135_still_verifies():
    old = _signed(lambda m: m.pop("scope"))
    assert ev.verify_bundle(old)[0] is True


def test_the_builder_refuses_a_stated_count_that_is_not_the_items():
    with pytest.raises(ValueError):
        ev.build_manifest([], scope={"query": "q", "complete": True, "match_count": 1})


def test_the_appendix_prints_the_exact_count_and_which_set_it_is(key_path, monkeypatch):
    word = _word()
    ids = _seed(word, 3)
    with TestClient(app) as client:
        q = client.post("/api/reports/methods", json={"query": word}).json()
        given = client.post("/api/reports/methods", json={"article_ids": [*ids, 99_999_999]}).json()
        both = client.post("/api/reports/methods", json={"query": word, "include_bundle": True}).json()
    assert q["article_count"] == 3
    assert "- **Articles selected:** 3 (exact: every article the query matched, all listed below; none chosen by relevance)" in q["markdown"]
    assert "at least" not in q["markdown"].lower()
    assert given["article_count"] == 3
    assert "- **Selection:** 4 explicitly listed article id(s) (no query)." in given["markdown"]
    assert "1 of the ids named no stored article" in given["markdown"]
    assert both["bundle"]["manifest"]["scope"]["match_count"] == 3


def test_the_review_and_both_export_buttons_say_the_refusal_in_the_readers_language():
    root = Path(__file__).resolve().parent.parent / "src" / "static"
    js = (root / "app-evidence.js").read_text(encoding="utf-8")
    assert "function evidenceScopeRefusal(" in js and 'd.reason !== "scope_too_large"' in js
    assert js.count("evidenceScopeRefusal(e, _evTf())") == 2
    assert "evidenceScopeRefusal(e, _evTf())" in (root / "app-ai-tools.js").read_text(encoding="utf-8")
    assert "plan.scope_complete" in js
