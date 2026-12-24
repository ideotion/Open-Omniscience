"""
Tests for the custody REST API (src/api/custody.py) and its registration.

Confirms the router is actually wired into the app (the gap that left PR #18's
endpoints dead), that log -> verify round-trips, that the standalone verifier
script accepts an exported bundle, and that an unavailable public-chain anchor
returns a clear 503 rather than a fake success.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    # Custody DB + signing keys live under the data dir; point it at tmp.
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    with TestClient(app) as c:
        yield c


def test_log_and_verify_roundtrip(client):
    r = client.post(
        "/api/custody/log",
        json={
            "item_id": "article:1",
            "item_hash": "a" * 64,
            "action": "ingest",
            "actor": "tester",
        },
    )
    assert r.status_code == 200, r.text
    entry = r.json()
    assert entry["action"] == "ingest"
    assert entry["entry_hash"]

    client.post(
        "/api/custody/log",
        json={
            "item_id": "article:1",
            "item_hash": "a" * 64,
            "action": "access",
        },
    )

    v = client.get("/api/custody/article:1/verify")
    assert v.status_code == 200
    assert v.json()["verified"] is True

    e = client.get("/api/custody/article:1")
    assert e.json()["entry_count"] == 2


def test_unknown_action_rejected(client):
    r = client.post(
        "/api/custody/log",
        json={
            "item_id": "x",
            "item_hash": "b" * 64,
            "action": "frobnicate",
        },
    )
    assert r.status_code == 400


def test_export_then_offline_verify(client, tmp_path):
    client.post(
        "/api/custody/log",
        json={
            "item_id": "article:7",
            "item_hash": "c" * 64,
            "action": "ingest",
        },
    )
    bundle = client.post("/api/custody/export").json()
    assert bundle["entry_count"] == 1

    # Posted-bundle verify endpoint.
    v = client.post("/api/custody/verify", json={"bundle": bundle})
    assert v.json()["verified"] is True

    # The standalone script verifies the same bundle with no app/DB.
    bundle_file = tmp_path / "custody.json"
    bundle_file.write_text(json.dumps(bundle), encoding="utf-8")
    repo = Path(__file__).resolve().parents[1]
    res = subprocess.run(
        [sys.executable, str(repo / "scripts" / "verify_custody.py"), str(bundle_file)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "VERIFIED       : True" in res.stdout


def test_providers_listed(client):
    r = client.get("/api/custody/providers")
    assert r.status_code == 200
    provs = r.json()["providers"]
    assert "local" in provs and "ethereum" in provs


def test_local_anchor_via_api(client):
    r = client.post("/api/custody/anchor", json={"merkle_root": "d" * 64, "provider": "local"})
    assert r.status_code == 200, r.text
    assert r.json()["provider"] == "local"


def test_public_chain_anchor_returns_503(client):
    r = client.post("/api/custody/anchor", json={"merkle_root": "e" * 64, "provider": "ethereum"})
    assert r.status_code == 503
    assert "not implemented" in r.json()["detail"].lower()


def test_verify_missing_item_404(client):
    assert client.get("/api/custody/nope/verify").status_code == 404


# --------------------------------------------------------------------------- #
# P1 audit finding (2026-09-08): OpenTimestamps anchoring is real, IP-revealing
# network egress and must not fire without explicit per-call consent (see also
# tests/test_custody_consent_gates.py for the shared-egress-point coverage in
# src.custody.timestamp.ots_stamp, which does not need the full app import).
# --------------------------------------------------------------------------- #


def test_opentimestamps_anchor_without_consent_is_refused(client):
    r = client.post(
        "/api/custody/anchor",
        json={"merkle_root": "f" * 64, "provider": "opentimestamps"},
    )
    assert r.status_code == 400, r.text
    assert "consent" in r.json()["detail"].lower()


def test_opentimestamps_anchor_with_consent_reaches_the_provider(client, monkeypatch):
    """consent: true must actually let the request through to the provider --
    proven by monkeypatching the provider's egress point to a controlled,
    NETWORK-FREE stand-in, so the assertion is about routing, not real Bitcoin
    calendar reachability (which this test suite never depends on)."""
    from src.custody import anchor as anchor_mod
    from src.custody.timestamp import TimestampProof

    def _fake_ots_stamp(digest, **kwargs):
        return TimestampProof(
            kind="opentimestamps",
            digest=digest.hex(),
            asserted_time=None,
            proof_b64="ZmFrZQ==",
            detail="fake proof (test)",
        )

    monkeypatch.setattr(anchor_mod, "ots_stamp", _fake_ots_stamp)
    r = client.post(
        "/api/custody/anchor",
        json={"merkle_root": "f" * 64, "provider": "opentimestamps", "consent": True},
    )
    assert r.status_code == 200, r.text
    assert r.json()["provider"] == "opentimestamps"


def test_public_chain_anchor_without_consent_still_returns_503_not_400(client):
    """The consent gate is scoped to "opentimestamps" specifically: the
    ethereum/ipfs/arweave stubs never attempt egress at all, so they must keep
    their own honest 503 "not implemented" rather than a misleading 400 about
    consent for an action that was never going to happen (see test_custody_api's
    pre-existing test_public_chain_anchor_returns_503, unaffected by this gate)."""
    r = client.post(
        "/api/custody/anchor",
        json={"merkle_root": "f" * 64, "provider": "ipfs"},  # no consent field
    )
    assert r.status_code == 503
    assert "not implemented" in r.json()["detail"].lower()


def test_local_anchor_needs_no_consent(client):
    r = client.post("/api/custody/anchor", json={"merkle_root": "f" * 64, "provider": "local"})
    assert r.status_code == 200, r.text


def test_a_country_code_in_the_metadata_still_verifies_once_exported_row1263(client):
    # The entry is signed in the form the app's JSON sends it in ("FRA"), never "fr" signed and "FRA" sent.
    client.post("/api/custody/log", json={"item_id": "article:8", "item_hash": "d" * 64, "action": "ingest",
                                          "metadata": {"country": "fr", "countries": ["de"]}})
    bundle = client.post("/api/custody/export").json()
    assert bundle["entries"][0]["metadata"] == {"country": "FRA", "countries": ["DEU"]}
    assert client.post("/api/custody/verify", json={"bundle": bundle}).json()["verified"] is True
