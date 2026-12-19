"""Row 1034 (R1026): declining the legal documents (uninstall, wipe of data and keys) is accepted only from the app's own page.

It answers while an encrypted store is locked, because the first-launch step runs before any store exists. So it needs more than
the Origin check every state-changing call passes, which lets a client that sends no Origin through: here the Origin must be sent
and name this server, and the request must carry the token GET /api/legal/documents hands out, made fresh at each start.
The uninstall is stubbed: nothing is ever removed.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.api.legal as legal_api
from src.legal import documents

_HERE = "http://127.0.0.1:8000"
_BODY = {"confirm": True, "word": "UNINSTALL"}


@pytest.fixture()
def calls(monkeypatch):
    seen: list[int] = []
    monkeypatch.setattr(legal_api, "perform_decline_uninstall", lambda: (seen.append(1), {"scheduled": True, "note": "stub"})[1])
    return seen


def _client() -> TestClient:
    a = FastAPI()
    a.include_router(legal_api.router)
    c = TestClient(a, base_url=_HERE)
    c.headers.pop("X-OO-Action-Token", None)  # row 1078: tests/conftest.py adds it by default; these cases choose it themselves
    return c


def _token(c: TestClient) -> str:
    tok = c.get("/api/legal/documents?lang=en").json()["action_token"]
    assert isinstance(tok, str) and len(tok) >= 32
    return tok


def test_the_app_page_with_origin_and_token_is_accepted(calls):
    c = _client()
    r = c.post("/api/legal/decline", json=_BODY, headers={"Origin": _HERE, legal_api.DECLINE_TOKEN_HEADER: _token(c)})
    assert r.status_code == 200 and calls == [1]


@pytest.mark.parametrize("headers", [
    {},  # a client that sends no Origin (curl, a script): let through elsewhere, refused here
    {"Origin": _HERE},  # the right Origin without the token
    {"Origin": _HERE, legal_api.DECLINE_TOKEN_HEADER: "guess"},
    {"Origin": _HERE, legal_api.DECLINE_TOKEN_HEADER: ""},
    {"Origin": "null", "TOKEN": True},
    {"Origin": "http://127.0.0.1:9999", "TOKEN": True},  # another local app on another port
    {"Origin": "https://example.org", "TOKEN": True},
    {"TOKEN": True},  # the token without an Origin
])
def test_anything_else_is_refused_before_the_confirmation_is_read(calls, headers):
    c = _client()
    headers = dict(headers)
    if headers.pop("TOKEN", False):
        headers[legal_api.DECLINE_TOKEN_HEADER] = _token(c)
    r = c.post("/api/legal/decline", json=_BODY, headers=headers)
    assert r.status_code == 403, (headers, r.status_code)
    assert calls == []


def test_the_refusal_comes_before_the_body_is_validated(calls):
    r = _client().post("/api/legal/decline", json={"confirm": "not a bool", "word": []}, headers={"Origin": "https://example.org"})
    assert r.status_code == 403 and calls == []


def test_the_refusal_is_worded_on_the_page_in_every_language():
    from pathlib import Path

    assert documents.LEGAL_UI_EN["decline_refused"] and documents.LEGAL_UI_FR["decline_refused"]
    for lang in ("ar", "bn", "de", "es", "hi", "id", "ja", "pt", "ru", "zh"):
        ui = documents.load_ui_strings(lang)
        assert ui["decline_refused"] != documents.LEGAL_UI_EN["decline_refused"], lang
    js = (Path(__file__).resolve().parents[1] / "src/static/unlock.js").read_text(encoding="utf-8")
    assert '"X-OO-Action-Token": _legalDeclineToken' in js and "data.action_token" in js
    assert "e.status === 403 && _legalRefused" in js


def test_the_token_header_is_not_allowed_by_the_cors_preflight():
    """A page on another origin cannot even send it: the header is not in the preflight's allowed list."""
    from src.api import main

    cors = next(m for m in main.app.user_middleware if m.cls.__name__ == "CORSMiddleware")
    allowed = [h.lower() for h in cors.kwargs["allow_headers"]]
    assert legal_api.DECLINE_TOKEN_HEADER.lower() not in allowed
