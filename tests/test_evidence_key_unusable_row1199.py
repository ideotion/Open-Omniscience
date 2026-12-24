"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1199: an evidence signing key file that is there but cannot be used is refused by name (409), never a bare 500.

The case that escaped: a PKCS8 PEM naming an algorithm the cryptography library has no code for raises
``UnsupportedAlgorithm``, which is not a ``ValueError``, so it passed every handler between the key loader and the
methods appendix (``/api/reports/methods`` with ``include_bundle``) and the evidence export. Nothing may be signed, and
no new key may be made over the file that is there.
"""

from __future__ import annotations

import base64
import uuid

import pytest
from fastapi.testclient import TestClient

from src.api import reporting as reporting_api
from src.api.main import app
from src.reporting import evidence as ev


def _unknown_algorithm_pem() -> bytes:
    """A well-formed PKCS8 PrivateKeyInfo whose algorithm is the made-up OID 1.2.3.4."""
    inner = bytes.fromhex("020100" "3005" "06032a0304" "040400000000")
    der = bytes([0x30, len(inner)]) + inner
    return b"-----BEGIN PRIVATE KEY-----\n" + base64.encodebytes(der) + b"-----END PRIVATE KEY-----\n"


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    from src.database import connect

    monkeypatch.delenv("OO_KEY_PASSPHRASE", raising=False)
    monkeypatch.setattr(connect, "_passphrase", None)
    path = tmp_path / "keys" / "evidence_ed25519.pem"
    path.parent.mkdir(parents=True)
    path.write_bytes(_unknown_algorithm_pem())
    monkeypatch.setattr(ev, "_default_key_path", lambda: path)
    return path


def _seed_one_article() -> int:
    from src.database.models import Article, Source
    from src.database.session import init_db, session_scope

    init_db()
    with session_scope() as s:
        domain = f"row1199-{uuid.uuid4().hex[:8]}.example"
        src = Source(name=f"Row 1199 {domain}", domain=domain, language="en")
        s.add(src)
        s.flush()
        art = Article(
            url=f"https://{domain}/a",
            canonical_url=f"https://{domain}/a",
            source_id=src.id,
            title="Row 1199 article",
            content="Body " * 30,
            language="en",
            hash=uuid.uuid4().hex + uuid.uuid4().hex,
        )
        s.add(art)
        s.flush()
        return art.id


def test_the_loader_names_a_key_of_an_unknown_algorithm_as_unusable(key_file):
    raw = key_file.read_bytes()
    # since row 1293 an algorithm other than Ed25519 is named before OpenSSL sees it; UnsupportedAlgorithm stays caught
    with pytest.raises(ev.EvidenceKeyError, match="does not hold an Ed25519 private key"):
        ev.load_or_create_signing_key()
    assert key_file.read_bytes() == raw
    assert ev.existing_public_key_hex() is None


@pytest.mark.parametrize(
    ("route", "body"),
    [("/api/reports/methods", {"include_bundle": True}), ("/api/reports/evidence", {})],
)
def test_the_export_refuses_by_name_signs_nothing_and_makes_no_key(key_file, route, body):
    art_id = _seed_one_article()
    raw = key_file.read_bytes()
    before = sorted(p.name for p in key_file.parent.rglob("*"))
    with TestClient(app, raise_server_exceptions=False) as client:
        r = client.post(route, json={"article_ids": [art_id], **body})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail.startswith(reporting_api.KEY_UNUSABLE), detail
    assert "does not hold an Ed25519 private key" in detail
    assert "bundle" not in r.json() and "signature" not in r.json()
    # no new key over the file, nothing else written beside it
    assert key_file.read_bytes() == raw
    assert sorted(p.name for p in key_file.parent.rglob("*")) == before


def test_the_page_puts_the_refusal_in_the_readers_language():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "src" / "static"
    js = (root / "app-evidence.js").read_text(encoding="utf-8")
    assert f'const keyLead = "{reporting_api.KEY_UNUSABLE}";' in js
