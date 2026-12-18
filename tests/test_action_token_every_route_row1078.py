"""Row 1078 (R1037): the per-start action token is required on EVERY state-changing route.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The CSRF middleware let a request with no Origin and no Referer through, and a page the user merely visits can make one. Now
every POST, PUT, PATCH and DELETE must carry the token ``GET /api/legal/action-token`` hands out (src/api/action_token.py),
checked once in ``csrf_and_security_headers`` for every path. This is the RATCHET: it walks every state-changing route the app
serves and sends it a request without the token, so a route added tomorrow is covered the day it is added, with no list to
keep. The app's pages add the token through /static/oo-token.js (driven as real code in tests/oo_token_node_test.js), so the
other half pins that every page that runs a script loads that file before any script that runs at once.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from src.api import action_token
from tests.js_source_helper import python_function_source

_ROOT = Path(__file__).resolve().parent.parent
_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}


def _flat(routes, prefix=""):
    for r in routes:
        if type(r).__name__ == "_IncludedRouter":
            yield from _flat(r.original_router.routes, prefix + (r.include_context.prefix or ""))
        else:
            yield r, prefix


def _changing_routes() -> list[tuple[str, str]]:
    from src.api.main import app

    out = set()
    for r, prefix in _flat(app.routes):
        if isinstance(r, APIRoute):
            for m in r.methods & _CHANGING:
                out.add((m, prefix + r.path))
    return sorted(out)


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}:]+:path\}", "a/b", re.sub(r"\{[^}:]+\}", "1", path))


@pytest.fixture()
def bare_client():
    from src.api.main import app

    c = TestClient(app)
    c.headers.pop(action_token.ACTION_TOKEN_HEADER, None)  # tests/conftest.py adds it by default
    return c


def test_every_state_changing_route_refuses_a_request_without_the_token(bare_client):
    routes = _changing_routes()
    # a FastAPI upgrade that renamed the private include fields would flatten to nothing and pass while checking nothing
    assert len(routes) > 300, f"only {len(routes)} state-changing routes flattened: the walk broke"
    same_origin = {"Origin": "http://testserver"}
    let_through = []
    for method, path in routes:
        url = _concrete(path)
        for headers in ({}, same_origin, {**same_origin, action_token.ACTION_TOKEN_HEADER: "not-the-token"}):
            r = bare_client.request(method, url, headers=headers, json={})
            if r.status_code != 403 or r.headers.get(action_token.REFUSED_HEADER) != "1" or r.json().get("detail") != action_token.MISSING:
                let_through.append((method, path, sorted(headers), r.status_code))
    assert not let_through, f"state-changing routes reachable without the token: {let_through[:20]} ({len(let_through)})"


def test_the_token_passes_the_check_and_a_foreign_origin_is_still_refused_with_it(bare_client):
    tok = bare_client.get("/api/legal/action-token").json()["token"]
    assert tok == action_token.token()
    # a harmless write: the scheduler config read-back with nothing changed is not needed; any route will do, since the check
    # runs before the route: what matters is that the guard did not answer
    r = bare_client.post("/api/legal/decline", json={}, headers={action_token.ACTION_TOKEN_HEADER: tok})
    assert r.headers.get(action_token.REFUSED_HEADER) is None
    r = bare_client.post(
        "/api/legal/decline", json={}, headers={action_token.ACTION_TOKEN_HEADER: tok, "Origin": "http://localhost:9999"}
    )
    assert r.status_code == 403 and r.headers.get(action_token.REFUSED_HEADER) is None  # the Origin check, which still runs first


def test_reads_need_no_token(bare_client):
    assert bare_client.get("/api/legal/action-token").status_code == 200
    assert bare_client.get("/api/health").status_code != 403


def test_the_check_is_one_unconditional_line_in_the_middleware():
    """No exemption list, no path test: every state-changing request meets it. A future exemption has to change this test."""
    src = (_ROOT / "src/api/main.py").read_text(encoding="utf-8")
    whole = python_function_source(src, "csrf_and_security_headers")
    body, sep, _ = whole.partition("response = await call_next(request)")
    assert sep, "the middleware no longer calls the route where this test expects"
    assert "if request.method in _STATE_CHANGING:" in body
    assert "        if not _action_token.token_matches(request):\n" in body
    assert "request.url.path" not in body, "the token check must not depend on the path"


def _script_tags(text: str) -> list[str]:
    return re.findall(r"<script\b[^>]*>", text, flags=re.IGNORECASE)


_PAGES = sorted(p for p in (_ROOT / "src/static").rglob("*.html"))
# Every Python module that renders a page loading the app's own scripts (found, not listed, so a new one is covered)
_RENDERED = sorted(p for p in (_ROOT / "src").rglob("*.py") if '<script src="/static/' in p.read_text(encoding="utf-8", errors="replace"))


def test_the_rendered_page_search_finds_the_known_pages():
    names = {p.relative_to(_ROOT).as_posix() for p in _RENDERED}
    assert {"src/api/main.py", "src/api/law.py"} <= names, names


@pytest.mark.parametrize("page", _PAGES + _RENDERED, ids=lambda p: p.relative_to(_ROOT).as_posix())
def test_every_page_loads_the_token_wrapper_before_any_script_that_runs_at_once(page):
    tags = _script_tags(page.read_text(encoding="utf-8"))
    if not tags:
        return
    first = '<script src="/static/oo-token.js">'
    assert first in tags, f"{page.name} runs scripts but never loads /static/oo-token.js"
    at = tags.index(first)

    def waits(t: str) -> bool:  # only an external defer or module script runs after the parse; inline and async ones may not
        low = t.lower()
        return "src=" in low and "async" not in low and ("defer" in low or 'type="module"' in low)

    early = [t for t in tags[:at] if not waits(t)]
    assert not early, f"{page.name}: scripts that may run before the token wrapper: {early}"


def test_the_token_never_goes_in_a_url_storage_or_the_console_from_the_wrapper():
    text = (_ROOT / "src/static/oo-token.js").read_text(encoding="utf-8")
    assert "X-OO-Action-Token" in text
    assert not re.search(r"[?&]token=|localStorage|sessionStorage|console\.\w+\(|document\.cookie", text)


def test_wrapper_node_suite():
    out = subprocess.run(["node", str(_ROOT / "tests" / "oo_token_node_test.js")], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "7 groups passed" in out.stdout


# ------------------------------------------------------------------------------------------ the terminal panel (src/tui)


def test_the_terminal_panel_sends_the_token_on_a_write_and_reads_it_again_once_when_stale(monkeypatch):
    from src.tui import panel

    tokens = iter(["T1", "T2"])
    sent = []

    def fake_one(port, method, path, data, headers, timeout):
        if path == "/api/legal/action-token":
            return 200, json.dumps({"token": next(tokens)}).encode(), False
        sent.append((method, headers.get("X-OO-Action-Token")))
        if method == "GET":
            return 200, b"{}", False
        stale = headers.get("X-OO-Action-Token") != "T2"
        return (403, b"{}", True) if stale else (200, b'{"ok": true}', False)

    monkeypatch.setattr(panel, "_one", fake_one)
    monkeypatch.setattr(panel, "_ACTION_TOKENS", {})
    assert panel.api(8000, "GET", "/api/health") == {}
    assert panel.api(8000, "POST", "/api/scheduler/stop", {}) == {"ok": True}
    assert sent == [("GET", None), ("POST", "T1"), ("POST", "T2")]
