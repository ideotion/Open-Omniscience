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


def _seed(word: str, n: int, domain: str | None = None) -> list[int]:
    init_db()
    ids: list[int] = []
    with session_scope() as s:
        domain = domain or f"evscope-{uuid.uuid4().hex[:8]}.example"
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
    assert {k: v for k, v in m["scope"].items() if k != "reading"} == {"query": word, "complete": True, "match_count": 7}
    assert m["scope"]["reading"]["expand"] is True  # row 1214: how Search read the query is recorded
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
            assert d["reason"] == "scope_too_large" and d["kind"] == "query", d
            assert d["matching"] == 6 and d["limit"] == 5, d
            assert d["error"].startswith("This search matches 6 articles") and "Nothing was written" in d["error"]
            assert "date range" not in d["error"], "these routes take no date filter, so the advice must not offer one"
        r = client.post("/api/reports/methods", json={"query": word, "include_bundle": True})
        assert r.status_code == 413
    assert not key_path.exists(), "a refused export must not create the signing key"


def test_an_explicit_id_list_past_the_limit_is_refused_not_cut(key_path, monkeypatch):
    ids = _seed(_word(), 4)
    monkeypatch.setattr(evidence_scope, "MAX_ARTICLES", 3)
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"article_ids": ids})
    d = r.json()["detail"]
    assert r.status_code == 413 and d["matching"] == 4 and d["kind"] == "ids"
    assert d["error"].startswith("This selection holds 4 articles"), "no search ran, so none is named"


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
    """Even while the caller still holds every article it was handed, the session lets each chunk go once it is
    consumed (the weak identity map alone would not show that: the strong references here keep them alive)."""
    from sqlalchemy import inspect

    ids = _seed(_word(), 5)
    db = SessionLocal()
    try:
        held = []
        for k, a in enumerate(evidence_scope.iter_articles(db, ids, chunk=2)):
            held.append(a)
            assert a.id == ids[k]
            done_chunks = k // 2  # chunks fully consumed before this article's chunk
            assert all(inspect(h).detached for h in held[: done_chunks * 2]), k
            assert not inspect(a).detached, "the article being read is still attached (its source loads lazily)"
        assert all(inspect(h).detached for h in held)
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
    for not_a_count in (3.0, "3", None):
        ok, reason = ev.verify_bundle(_signed(lambda m, v=not_a_count: m["scope"].update(match_count=v)))
        assert not ok and "scope count mismatch" in reason, not_a_count


def test_a_boolean_is_not_a_count():
    key = Ed25519PrivateKey.generate()
    item = {"id": 1}
    manifest = {"bundle_version": ev.BUNDLE_VERSION, "item_count": True, "items": [item],
                "merkle_root": ev.compute_merkle_root([ev._leaf(item)])}
    ok, reason = ev.verify_bundle(ev.sign_manifest(manifest, key))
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
    assert "- **Articles selected:** 3 (exact: every article the search matched, read as stated here, all listed below; none chosen by relevance)" in q["markdown"]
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
    assert "evidenceScopeRefusal(e, _evTf(), {noReview: true})" in (root / "app-ai-tools.js").read_text(encoding="utf-8")
    assert "plan.scope_complete" in js


def test_a_scope_larger_than_one_read_chunk_is_whole(key_path):
    word = _word()
    ids = _seed(word, evidence_scope.CHUNK + 23)
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"query": word}).json()
        bundle = client.post("/api/reports/evidence", json={"query": word}).json()
        methods = client.post("/api/reports/methods", json={"query": word}).json()
    assert plan["articles"] == len(ids) and plan["sources"] == 1
    assert sorted(it["id"] for it in bundle["manifest"]["items"]) == sorted(ids)
    assert bundle["manifest"]["scope"]["match_count"] == len(ids)
    assert methods["article_count"] == len(ids)


def test_a_field_only_query_counts_and_reads_the_same_set(key_path):
    domain = f"evfield-{uuid.uuid4().hex[:8]}.example"
    ids = _seed(_word(), 4, domain=domain)
    q = f"source:{domain.split('.')[0]}"
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"query": q}).json()
        bundle = client.post("/api/reports/evidence", json={"query": q}).json()
    assert plan["articles"] == 4, plan
    assert sorted(it["id"] for it in bundle["manifest"]["items"]) == sorted(ids)
    scope = {k: v for k, v in bundle["manifest"]["scope"].items() if k != "reading"}
    assert scope == {"query": q, "complete": True, "match_count": 4}
    assert bundle["manifest"]["scope"]["reading"]["field_only"] is True  # row 1214: a browse, as in Search


def test_a_quarantined_match_is_left_out_of_count_and_items_alike(key_path):
    word = _word()
    ids = _seed(word, 4)
    with session_scope() as s:
        s.get(Article, ids[0]).quarantined = True
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"query": word}).json()
        bundle = client.post("/api/reports/evidence", json={"query": word}).json()
    assert plan["articles"] == 3
    assert sorted(it["id"] for it in bundle["manifest"]["items"]) == sorted(ids[1:])
    assert bundle["manifest"]["scope"]["match_count"] == 3


def test_an_article_gone_between_the_read_and_its_chunk_refuses_rather_than_signs_short(key_path, monkeypatch):
    """The search read ids that are no longer all there to write (removed, or set aside, in between)."""
    word = _word()
    ids = _seed(word, 3)
    monkeypatch.setattr(evidence_scope, "search_total", lambda db, q, **kw: 4)
    monkeypatch.setattr(evidence_scope, "search_ids", lambda db, q, **kw: [*ids, 99_999_998])
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"query": word})
        m = client.post("/api/reports/methods", json={"query": word})
    assert r.status_code == 409 and "library changed" in r.json()["detail"]
    assert m.status_code == 409


def test_a_query_given_with_ids_selects_the_ids_and_claims_no_search(key_path):
    word = _word()
    ids = _seed(word, 3)
    with TestClient(app) as client:
        bundle = client.post("/api/reports/evidence", json={"query": word, "article_ids": ids[:2]}).json()
        methods = client.post("/api/reports/methods", json={"query": word, "article_ids": ids[:2]}).json()
    assert "scope" not in bundle["manifest"] and bundle["manifest"]["item_count"] == 2
    assert "**Query (" not in methods["markdown"] and methods["article_count"] == 2


def test_an_article_set_aside_or_leaving_between_the_read_and_its_chunk_refuses(key_path, monkeypatch):
    """The chunked read applies both halves of the search's gate again; an article with quarantined NULL is kept."""
    from sqlalchemy import text

    word = _word()
    ids = _seed(word, 3)
    monkeypatch.setattr(evidence_scope, "search_total", lambda db, q, **kw: 3)
    monkeypatch.setattr(evidence_scope, "search_ids", lambda db, q, **kw: list(ids))
    with session_scope() as s:
        s.get(Article, ids[1]).quarantined = None  # never judged: kept, as the search keeps it
    with TestClient(app) as client:
        ok = client.post("/api/reports/evidence", json={"query": word})
        assert ok.status_code == 200 and ok.json()["manifest"]["scope"]["match_count"] == 3
        with session_scope() as s:
            s.get(Article, ids[0]).quarantined = True  # set aside after the search read it
        assert client.post("/api/reports/evidence", json={"query": word}).status_code == 409
        assert client.post("/api/reports/methods", json={"query": word}).status_code == 409
        with session_scope() as s:
            s.get(Article, ids[0]).quarantined = False
            source_id = s.get(Article, ids[0]).source_id
            s.execute(text("INSERT INTO derived_meta (key, value) VALUES (:k, '{}')"),
                      {"k": f"segment_delete.source.{source_id}"})
        try:
            r = client.post("/api/reports/evidence", json={"query": word})
            assert r.status_code == 409, "its source's delete opened after the search read it"
        finally:
            with session_scope() as s:
                s.execute(text("DELETE FROM derived_meta WHERE key = :k"), {"k": f"segment_delete.source.{source_id}"})


def test_a_set_that_grew_after_the_count_is_refused_with_a_fresh_exact_count(monkeypatch):
    counts = iter([5, 9])
    monkeypatch.setattr(evidence_scope, "search_total", lambda db, q, **kw: next(counts))
    monkeypatch.setattr(evidence_scope, "search_ids", lambda db, q, **kw: list(range(kw["limit"])))
    with pytest.raises(HTTPException) as exc:
        evidence_scope.query_scope_ids(None, "x", limit=5)
    assert exc.value.detail["matching"] == 9, "the refusal names the recount, not the cap + 1 lower bound"


def test_a_query_cannot_add_lines_to_the_methods_appendix():
    from src.reporting import methods as m

    assert m._code_span("a`b") == "``a`b``"
    assert m._code_span("`x") == "`` `x ``"
    assert m._code_span("plain") == "`plain`"
    sneaky = "zebra`\n- **Articles selected:** 1"
    assert "\n" not in m._code_span(sneaky) and "\n" not in m._one_line(sneaky)
    assert m._code_span(sneaky).startswith("``")
    assert m._code_span(" foo ") == "`  foo  `"
    md = m.build_methods_markdown([], query=sneaky, case_name="case\n# Fake heading", notes=None, corpus_total=0,
                                  corpus_range=(None, None))
    lines = md.splitlines()
    assert sum(ln.startswith("- **Articles selected:**") for ln in lines) == 1
    assert sum(ln.startswith("#") for ln in lines) == sum(
        ln.startswith("#") for ln in m.build_methods_markdown([], query="zebra", case_name="case", notes=None,
                                                              corpus_total=0, corpus_range=(None, None)).splitlines())
