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

import ast
import json
import re
import subprocess
from html.parser import HTMLParser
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


def _middleware_ast():
    src = (_ROOT / "src/api/main.py").read_text(encoding="utf-8")
    fn = ast.parse(python_function_source(src, "csrf_and_security_headers")).body[0]
    assert isinstance(fn, ast.AsyncFunctionDef)
    return fn


def _calls_route(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "call_next" for n in ast.walk(node))


def _reads_path(node: ast.AST) -> bool:
    """Any read of the request's path or URL, in any spelling (request.url, request.scope["path"], request["path"])."""
    for n in ast.walk(node):
        if isinstance(n, ast.Attribute) and n.attr in {"url", "scope", "path", "path_params", "base_url"}:
            return True
        if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and n.slice.value in {"path", "raw_path"}:
            return True
    return False


def test_the_check_is_one_unconditional_line_in_the_middleware():
    """No exemption list, no path test: every state-changing request meets the token check before the route runs.

    Read from the parsed function, not its text: the token `if` must sit directly in the method `if`, refuse with a
    403 return, and nothing before it may call the route, return early, or read the path in any spelling."""
    fn = _middleware_ast()
    i = next((k for k, st in enumerate(fn.body)
              if isinstance(st, ast.If) and ast.unparse(st.test) == "request.method in _STATE_CHANGING"), None)
    assert i is not None, "no top-level `if request.method in _STATE_CHANGING:` in the middleware"
    stmt, before = fn.body[i], fn.body[:i]
    assert not any(_calls_route(st) for st in before), "the route runs before the state-changing checks"
    assert not any(isinstance(n, ast.Return) for st in before for n in ast.walk(st)), "an early return skips the token check"
    assert not any(_reads_path(st) for st in before), "code before the token check reads the path"
    j = next((k for k, st in enumerate(stmt.body)
              if isinstance(st, ast.If) and ast.unparse(st.test) == "not _action_token.token_matches(request)"), None)
    assert j is not None, "the token check is not directly inside the state-changing branch"
    inner = stmt.body[j]
    assert not any(_reads_path(st) or _calls_route(st) for st in stmt.body[:j]), "the token check depends on the path"
    assert not stmt.orelse or not _calls_route(ast.Module(body=stmt.orelse, type_ignores=[]))
    first = inner.body[0]
    assert isinstance(first, ast.Return), "a missing token must be refused, not logged"
    assert "status_code=403" in ast.unparse(first.value)


def _documents(text: str) -> list[str]:
    """Each HTML document a file holds: a static page is one; a Python module may render several. The text before the
    first doctype is returned too: a fragment there may be put into any page, so it gets the strictest check."""
    return re.split(r"(?i)(?=<!doctype html)", text)


class _Scripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[dict[str, str | None]] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.tags.append(dict(attrs))


def _script_tags(text: str) -> list[dict[str, str | None]]:
    # Python f-string braces and quotes are harmless here: only <script ...> start tags are looked at
    parser = _Scripts()
    for tag in re.findall(r"<script\b[^>]*>", text, flags=re.IGNORECASE):
        parser.feed(tag)
    return parser.tags


def _waits(attrs: dict[str, str | None]) -> bool:
    """Only an external script marked defer or type=module runs after the parse; inline and async ones may run at once."""
    return bool(attrs.get("src")) and "async" not in attrs and ("defer" in attrs or (attrs.get("type") or "").lower() == "module")


def test_the_script_attribute_reading_is_exact():
    assert not _waits(_script_tags('<script src="/static/deferred.js">')[0])
    assert not _waits(_script_tags('<script data-src="/x.js" defer>')[0])
    assert not _waits(_script_tags('<script src="/x.js" data-defer>')[0])
    assert not _waits(_script_tags('<script src="/x.js" defer async>')[0])
    assert _waits(_script_tags('<SCRIPT SRC="/x.js" DEFER>')[0])
    assert _waits(_script_tags('<script type="module" src="/x.js">')[0])
    assert len(_documents('<!DOCTYPE html><p><script src="/a.js"></script> <!doctype html><script></script>')) == 3


_PAGES = sorted(p for p in (_ROOT / "src/static").rglob("*.html"))
# Every Python module that renders a page loading the app's own scripts (found, not listed, so a new one is covered)
_RENDERED = sorted(p for p in (_ROOT / "src").rglob("*.py") if re.search(r'(?i)<script\b[^>]*\bsrc="/static/', p.read_text(encoding="utf-8", errors="replace")))


def test_the_rendered_page_search_finds_the_known_pages():
    names = {p.relative_to(_ROOT).as_posix() for p in _RENDERED}
    assert {"src/api/main.py", "src/api/law.py"} <= names, names


@pytest.mark.parametrize("page", _PAGES + _RENDERED, ids=lambda p: p.relative_to(_ROOT).as_posix())
def test_every_page_loads_the_token_wrapper_before_any_script_that_runs_at_once(page):
    docs = _documents(page.read_text(encoding="utf-8"))
    for n, doc in enumerate(docs):
        tags = _script_tags(doc)
        is_page = bool(re.match(r"(?i)<!doctype html", doc))
        if not is_page:
            # a fragment can land anywhere in a page, so only scripts that wait for the parse are allowed in one
            assert all(_waits(t) for t in tags), f"{page.name}: a fragment carries a script that may run at once: {tags}"
            continue
        if not tags:
            continue
        at = next((k for k, t in enumerate(tags) if t.get("src") == "/static/oo-token.js"), None)
        assert at is not None, f"{page.name} (document {n}) runs scripts but never loads /static/oo-token.js"
        wrapper = tags[at]
        assert not ({"defer", "async"} & wrapper.keys()) and (wrapper.get("type") or "") != "module", (
            f"{page.name}: the wrapper itself must run at once, before anything else")
        early = [t for t in tags[:at] if not _waits(t)]
        assert not early, f"{page.name} (document {n}): scripts that may run before the token wrapper: {early}"


def test_the_token_never_goes_in_a_url_storage_or_the_console_from_the_wrapper():
    text = (_ROOT / "src/static/oo-token.js").read_text(encoding="utf-8")
    assert "X-OO-Action-Token" in text
    # row 1491: one function keeps the time of an unanswered airplane press, and only that (oo_token_node_test.js, group 7)
    text, kept = re.subn(r"  function unconfirmed\(at\) \{\n.*\n  \}\n", "", text)
    assert kept == 1
    assert not re.search(r"[?&]token=|localStorage\.|sessionStorage|console\.\w+\(|document\.cookie", text)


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
