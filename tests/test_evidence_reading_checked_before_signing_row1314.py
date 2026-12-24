"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Rows 1314/1315: the signed manifest states how a search was read (its default NEAR distance, the added forms, the parts
searched as typed), but the check before signing compared the matched articles only, so a NEAR default changed between the
review and the save was signed unseen, and the review never showed the distance. The review now gives the digest of the
query and its reading, the save refuses another reading (nothing signed, no key made), and the review states the distance.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from src.api import search_filters
from src.api.main import app
from src.reporting import evidence_scope
from tests.test_evidence_search_reading_row1214 import _WORDS, _seed, key_path  # noqa: F401


def _expected(plan: dict) -> dict:
    return {k: plan[k] for k in ("articles", "left_out", "ids_sha256", "reading_sha256")}


def test_a_near_default_changed_since_the_review_is_refused_and_the_fresh_review_saves(key_path, monkeypatch):  # noqa: F811
    marker = "ck" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    query = f"climate AND {marker}"  # no NEAR group: the matched set is the same whatever the default is
    monkeypatch.setattr(search_filters, "_near_preference", lambda: 10)
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"query": query}).json()
        monkeypatch.setattr(search_filters, "_near_preference", lambda: 25)
        for url in ("/api/reports/evidence", "/api/reports/methods"):
            r = client.post(url, json={"query": query, "expected": _expected(plan)})
            assert r.status_code == 409 and r.json()["detail"] == evidence_scope.SEARCH_READING_CHANGED, r.text
        assert not key_path.exists(), "a refused save makes no key"
        fresh = client.post("/api/reports/evidence/plan", json={"query": query}).json()
        assert fresh["ids_sha256"] == plan["ids_sha256"] and fresh["reading_sha256"] != plan["reading_sha256"]
        ok = client.post("/api/reports/evidence", json={"query": query, "expected": _expected(fresh)})
        assert ok.status_code == 200 and ok.json()["manifest"]["scope"]["reading"] == fresh["reading"]
        assert fresh["reading"]["near"] == 25


@pytest.mark.parametrize("change", [{"expand": False}, {"exact": True}, {"near": 7}, {"ui_lang": "fr"}])
def test_any_other_reading_than_the_reviewed_one_is_refused(key_path, change):  # noqa: F811
    marker = "ck" + uuid.uuid4().hex[:10]
    _seed(marker, [("en", "zzqqword")] * 2)
    body = {"query": marker, "ui_lang": "en"}
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json=body).json()
        r = client.post("/api/reports/evidence", json={**body, **change, "expected": _expected(plan)})
        assert r.status_code == 409 and r.json()["detail"] == evidence_scope.SEARCH_READING_CHANGED, (change, r.text)
        same = client.post("/api/reports/evidence", json={**body, "expected": _expected(plan)})
        assert same.status_code == 200, same.text


def test_a_changed_reading_is_named_as_that_even_when_the_matches_changed_too(key_path, monkeypatch):  # noqa: F811
    marker = "ck" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    monkeypatch.setattr(search_filters, "_near_preference", lambda: 10)
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"query": marker}).json()
        _seed(marker, [("en", "climate")])
        only_set = client.post("/api/reports/evidence", json={"query": marker, "expected": _expected(plan)})
        assert only_set.json()["detail"] == evidence_scope.SEARCH_CHANGED_SINCE_REVIEW
        monkeypatch.setattr(search_filters, "_near_preference", lambda: 11)
        both = client.post("/api/reports/evidence", json={"query": marker, "expected": _expected(plan)})
        assert both.json()["detail"] == evidence_scope.SEARCH_READING_CHANGED


def test_the_digest_is_optional_checked_for_shape_and_absent_for_a_list(key_path):  # noqa: F811
    marker = "ck" + uuid.uuid4().hex[:10]
    ids = _seed(marker, _WORDS)
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"query": marker}).json()
        exp = _expected(plan)
        bad = client.post("/api/reports/evidence", json={"query": marker, "expected": {**exp, "reading_sha256": "<b>"}})
        assert bad.status_code == 422
        exp.pop("reading_sha256")
        assert client.post("/api/reports/evidence", json={"query": marker, "expected": exp}).status_code == 200
        assert "reading_sha256" not in client.post("/api/reports/evidence/plan", json={"article_ids": ids}).json()


def test_the_digest_does_not_depend_on_key_order_and_covers_the_query():
    a = evidence_scope.reading_sha256("q", {"near": 10, "expand": True})
    assert a == evidence_scope.reading_sha256("q", {"expand": True, "near": 10})
    assert a != evidence_scope.reading_sha256("q2", {"near": 10, "expand": True})
    assert len(evidence_scope.reading_sha256("\ud800", {})) == 64, "an unpaired surrogate is hashed, never a 500"
