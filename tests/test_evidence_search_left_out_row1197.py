"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1197 (R1097): a signed evidence bundle or methods appendix made from a SEARCH read the search's ids with no second
gate, so an article set aside, or whose source's delete opened, after the search ran was signed (the search itself
already leaves both out). Now a search's matches pass the same gate and the same read as an explicit list (row 1178):
such an article is left out and counted (review, manifest, appendix), one changed after that gate refuses (409), and a
save that no longer matches the review is refused (409).
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.api import reporting as evidence_scope
from src.api.main import app
from src.database.models import Article, Source
from src.database.session import init_db, session_scope
from src.reporting import evidence as ev


def _seed(word: str, per_source: int = 2) -> tuple[list[int], list[int]]:
    """Two sources, each with ``per_source`` articles carrying ``word``: (first source's ids, second source's ids)."""
    init_db()
    out: list[list[int]] = []
    with session_scope() as s:
        for k in range(2):
            domain = f"evsearch-{uuid.uuid4().hex[:8]}.example"
            src = Source(name=f"Search {domain}", domain=domain, language="en")
            s.add(src)
            s.flush()
            ids = []
            for i in range(per_source):
                a = Article(url=f"https://{domain}/a/{i}", canonical_url=f"https://{domain}/a/{i}", source_id=src.id,
                            title=f"{word} {k}-{i}", content=f"{word} body {k}-{i} " * 5, language="en",
                            hash=uuid.uuid4().hex + uuid.uuid4().hex)
                s.add(a)
                s.flush()
                ids.append(a.id)
            out.append(ids)
    return out[0], out[1]


def _open_delete(article_id: int) -> str:
    with session_scope() as s:
        key = f"segment_delete.source.{s.get(Article, article_id).source_id}"
        s.execute(text("INSERT INTO derived_meta (key, value) VALUES (:k, '{}')"), {"k": key})
    return key


def _close_delete(key: str) -> None:
    with session_scope() as s:
        s.execute(text("DELETE FROM derived_meta WHERE key = :k"), {"k": key})


@pytest.fixture()
def key_path(tmp_path, monkeypatch) -> Path:
    p = tmp_path / "keys" / "evidence_ed25519.pem"
    monkeypatch.setattr(ev, "_default_key_path", lambda: p)
    return p


def test_a_search_already_leaves_out_a_source_being_deleted(key_path):
    """The search itself (R856 (4)) drops an open delete's articles; the export keeps that."""
    word = "zq" + uuid.uuid4().hex[:10]
    leaving, kept = _seed(word)
    key = _open_delete(leaving[0])
    try:
        with TestClient(app) as client:
            plan = client.post("/api/reports/evidence/plan", json={"query": word}).json()
            bundle = client.post("/api/reports/evidence", json={"query": word}).json()
    finally:
        _close_delete(key)
    assert plan["articles"] == 2
    assert sorted(it["id"] for it in bundle["manifest"]["items"]) == sorted(kept)


def test_a_delete_opened_after_the_search_leaves_its_articles_out_and_says_so(key_path, monkeypatch):
    """Row 1197: between the search and the read, a source's delete opens (or an article is set aside). Before, the
    search's ids were read with no second gate and those articles were signed; now they are left out and counted."""
    word = "zq" + uuid.uuid4().hex[:10]
    leaving, kept = _seed(word)
    real = evidence_scope.search_ids
    opened: list[str] = []

    def search_then_open_delete(*a, **kw):
        found = real(*a, **kw)
        if not opened:
            opened.append(_open_delete(leaving[0]))
        return found

    monkeypatch.setattr("src.api.reporting.search_ids", search_then_open_delete)
    try:
        with TestClient(app) as client:
            bundle = client.post("/api/reports/evidence", json={"query": word}).json()
            _close_delete(opened.pop())
            methods = client.post("/api/reports/methods", json={"query": word, "include_bundle": True}).json()
    finally:
        for k in opened:
            _close_delete(k)
    m = bundle["manifest"]
    assert sorted(it["id"] for it in m["items"]) == sorted(kept)
    assert m["left_out"] == {"quarantined": 0, "source_being_deleted": 2}
    assert ev.verify_bundle(bundle)[0] is True
    assert methods["article_count"] == 2
    assert sorted(it["id"] for it in methods["bundle"]["manifest"]["items"]) == sorted(kept)
    assert "- **Left out:** 2 matching article(s), in neither the table nor the count: 0 set aside (quarantined), " \
           "2 from a source being deleted." in methods["markdown"]


def test_a_clean_search_records_nothing_left_out(key_path):
    word = "zq" + uuid.uuid4().hex[:10]
    a, b = _seed(word)
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"query": word}).json()
        bundle = client.post("/api/reports/evidence", json={"query": word}).json()
    assert plan["articles"] == 4 and plan["left_out"] == {"quarantined": 0, "source_being_deleted": 0}
    assert "left_out" not in bundle["manifest"]
    assert sorted(it["id"] for it in bundle["manifest"]["items"]) == sorted(a + b)


def test_a_search_save_that_no_longer_matches_the_review_is_refused(key_path):
    word = "zq" + uuid.uuid4().hex[:10]
    leaving, _kept = _seed(word)
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"query": word}).json()
        expected = {"articles": plan["articles"], "left_out": plan["left_out"]}
        key = _open_delete(leaving[0])  # the library changes between the review and the save
        try:
            r = client.post("/api/reports/evidence", json={"query": word, "expected": expected})
            assert not key_path.exists(), "a refused save makes no key"
        finally:
            _close_delete(key)
        ok = client.post("/api/reports/evidence", json={"query": word, "expected": expected})
    assert r.status_code == 409 and r.json()["detail"] == evidence_scope.LIST_CHANGED
    assert ok.status_code == 200 and ok.json()["manifest"]["item_count"] == 4


def test_a_search_article_changed_after_the_gate_refuses_rather_than_signs(key_path, monkeypatch):
    """The read after the gate is the re-gated one: an article set aside between them refuses (409), unsigned."""
    word = "zq" + uuid.uuid4().hex[:10]
    a, _b = _seed(word)
    real = evidence_scope._gate_listed_ids

    def gate_then_quarantine(db, given, **kw):
        kept, left = real(db, given, **kw)
        with session_scope() as s:
            s.get(Article, a[0]).quarantined = True
        return kept, left

    monkeypatch.setattr("src.api.reporting._gate_listed_ids", gate_then_quarantine)
    try:
        with TestClient(app) as client:
            r = client.post("/api/reports/evidence", json={"query": word})
            with session_scope() as s:
                s.get(Article, a[0]).quarantined = False
            m = client.post("/api/reports/methods", json={"query": word, "include_bundle": True})
    finally:
        with session_scope() as s:
            s.get(Article, a[0]).quarantined = False
    assert r.status_code == 409 and r.json()["detail"] == evidence_scope.LIST_CHANGED
    assert m.status_code == 409 and m.json()["detail"] == evidence_scope.LIST_CHANGED
    assert not key_path.exists()


def test_an_id_list_sent_with_a_query_says_listed(key_path):
    word = "zq" + uuid.uuid4().hex[:10]
    a, _b = _seed(word)
    with session_scope() as s:
        s.get(Article, a[0]).quarantined = True
    with TestClient(app) as client:
        md = client.post("/api/reports/methods", json={"article_ids": a, "query": word}).json()["markdown"]
    assert "- **Left out:** 1 listed article(s)" in md
