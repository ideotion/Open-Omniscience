"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Rows 1314/1315: the signed manifest states how a search was read (its default NEAR distance, the added forms, the parts
searched as typed), but the check before signing compared the matched articles only, so a NEAR default changed between the
review and the save was signed unseen, and the review never showed the distance. The review now gives the digest of the
query and its reading, the save refuses another reading (nothing signed, no key made), and the review states the distance.
"""

from __future__ import annotations

import json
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


@pytest.mark.parametrize("by_query", [True, False])
def test_a_save_refused_at_the_last_check_makes_no_key_row1320(key_path, monkeypatch, by_query):  # noqa: F811
    """Row 1320: an article set aside after the selection was read and before it is signed refuses the save; the install's
    first key was made before that check, so a save that said nothing was written left a key file."""
    from src.api import reporting
    from src.database.models import Article
    from src.database.session import session_scope

    marker = "ky" + uuid.uuid4().hex[:10]
    ids = _seed(marker, _WORDS)
    real = reporting.iter_articles

    def set_aside_then_read(db, wanted, **kw):
        with session_scope() as s:
            s.get(Article, ids[0]).quarantined = True
        return real(db, wanted, **kw)

    body = {"query": marker} if by_query else {"article_ids": ids}
    with TestClient(app) as client:
        monkeypatch.setattr(reporting, "iter_articles", set_aside_then_read)
        r = client.post("/api/reports/evidence", json=body)
        assert r.status_code == 409 and "Nothing was written" in r.json()["detail"], r.text
        assert not key_path.exists(), "nothing was written, the key included"
        monkeypatch.setattr(reporting, "iter_articles", real)
        assert client.post("/api/reports/evidence", json=body).status_code == 200 and key_path.exists()


def test_an_unusable_key_is_still_named_before_the_articles_are_read_row1320(key_path, monkeypatch):  # noqa: F811
    from src.api import reporting

    marker = "ky" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_text("not a key", encoding="utf-8")
    monkeypatch.setattr(reporting, "build_manifest", lambda *a, **k: pytest.fail("the scope was read first"))
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"query": marker})
    assert r.status_code == 409 and r.json()["detail"].startswith(reporting.KEY_UNUSABLE)


@pytest.mark.parametrize("url", ["/api/reports/evidence/plan", "/api/reports/evidence", "/api/reports/methods"])
@pytest.mark.parametrize("field", ["query", "case_name", "notes"])
def test_half_a_surrogate_pair_is_refused_by_name_row1321(key_path, url, field):  # noqa: F811
    """Row 1321: it cannot be written as UTF-8, so it was a server error (and, in a case name, left a new key behind)."""
    if field == "notes" and not url.endswith("methods"):
        pytest.skip("only the appendix has notes")
    body = {"query": "climate", field: "x \ud83d"}
    with TestClient(app) as client:
        r = client.post(url, content=json.dumps(body), headers={"content-type": "application/json"})
    assert r.status_code == 422 and r.json()["detail"] == evidence_scope.NOT_TEXT, r.text
    assert not key_path.exists()


def test_a_whole_emoji_is_not_refused_row1321():
    evidence_scope.refuse_not_text("\U0001f600 climate", None, 5)


def test_only_the_key_the_review_named_signs(key_path):  # noqa: F811
    """The review shows the key that will sign, or says one will be made; a key put there since (a restore, a moved file)
    signed unseen. Now refused, and the fresh review, which names it, saves."""
    from src.reporting import evidence as ev

    marker = "sg" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    body = {"query": marker}

    def named(p: dict) -> dict:
        return {**_expected(p), "signer": p["signer"]["ed25519_pub"] or p["signer"]["state"]}

    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json=body).json()
        assert named(plan)["signer"] == "none"
        first = client.post("/api/reports/evidence", json={**body, "expected": named(plan)})
        assert first.status_code == 200, "none was there, so this save made it"
        late = client.post("/api/reports/evidence", json={**body, "expected": named(plan)})
        assert late.status_code == 409 and late.json()["detail"] == evidence_scope.SIGNER_CHANGED
        with_key = client.post("/api/reports/evidence/plan", json=body).json()
        assert named(with_key)["signer"] == first.json()["public_key"]
        key_path.unlink()
        ev.load_or_create_signing_key()
        for url, more in (("/api/reports/evidence", {}), ("/api/reports/methods", {"include_bundle": True})):
            r = client.post(url, json={**body, **more, "expected": named(with_key)})
            assert r.status_code == 409 and r.json()["detail"] == evidence_scope.SIGNER_CHANGED, r.text
        fresh = client.post("/api/reports/evidence/plan", json=body).json()
        ok = client.post("/api/reports/evidence", json={**body, "expected": named(fresh)})
        assert ok.status_code == 200 and ok.json()["public_key"] == fresh["signer"]["ed25519_pub"]


def test_a_key_put_there_while_the_articles_are_read_never_signs_for_a_review_that_said_none(key_path, monkeypatch):  # noqa: F811
    from src.api import reporting
    from src.reporting import evidence as ev

    marker = "sg" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    body = {"query": marker}
    real = reporting.build_manifest

    def slow(*a, **k):
        out = real(*a, **k)
        ev.load_or_create_signing_key()  # another program's, or a restore's
        return out

    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json=body).json()
        assert plan["signer"]["state"] == "none"
        monkeypatch.setattr(reporting, "build_manifest", slow)
        r = client.post("/api/reports/evidence", json={**body, "expected": {**_expected(plan), "signer": "none"}})
        assert r.status_code == 409 and r.json()["detail"] == evidence_scope.SIGNER_CHANGED, r.text
        key_path.unlink()
        assert client.post("/api/reports/evidence", json=body).status_code == 200, "a caller that names none is not checked"


def test_a_key_that_replaces_an_unreadable_one_after_the_review_never_signs_unseen(key_path):  # noqa: F811
    from src.reporting import evidence as ev

    marker = "sg" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    body = {"query": marker}
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(b"not a key")
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json=body).json()
        assert plan["signer"]["state"] == "unreadable"
        save = {**body, "expected": {**_expected(plan), "signer": "unreadable"}}
        still = client.post("/api/reports/evidence", json=save)
        assert still.status_code == 409 and still.json()["detail"] != evidence_scope.SIGNER_CHANGED, "the unusable key is named as that"
        key_path.unlink()  # moved aside, as the review says
        gone = client.post("/api/reports/evidence", json=save)
        assert gone.status_code == 409 and gone.json()["detail"] == evidence_scope.SIGNER_CHANGED and not key_path.exists()
        ev.load_or_create_signing_key()  # or another one restored
        other = client.post("/api/reports/evidence", json=save)
        assert other.status_code == 409 and other.json()["detail"] == evidence_scope.SIGNER_CHANGED
