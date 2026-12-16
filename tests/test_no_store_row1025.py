"""Row 1025 (R1020): no response outside /static/ may be kept in the browser's cache.

A browser keeps what it caches on disk, in plaintext, outside the encrypted corpus and beyond the panic wipe. Article text,
search results and queries travel in /api/* answers and in the reader pages, so every response outside /static/ is sent
``Cache-Control: no-store`` by the one security-headers middleware, over whatever a route set itself. Static assets (the
app's own files, no user content) keep ``no-cache`` (revalidate, may be stored).
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.testclient import TestClient

from src.api import main


def _mini() -> TestClient:
    """A bare app with only the real middleware, and routes that try every way of setting their own header."""
    mini = FastAPI()
    mini.middleware("http")(main.csrf_and_security_headers)

    @mini.get("/api/plain")
    def plain():
        return {"article": "text"}

    @mini.get("/api/opts-out")
    def opts_out(response: Response):
        response.headers["Cache-Control"] = "public, max-age=31536000"
        return {"query": "words"}

    @mini.get("/api/articles/1/view")
    def view():
        return HTMLResponse("<p>article</p>", headers={"Cache-Control": "private, max-age=600"})

    @mini.get("/desk")
    def desk():
        return HTMLResponse("<p>page</p>")

    @mini.get("/api/err")
    def err():
        return JSONResponse({"detail": "x"}, status_code=404)

    @mini.get("/static/app.js")
    def static_js():
        return Response("js", media_type="text/javascript")

    @mini.get("/favicon.ico")
    def favicon():
        return Response(b"ico", media_type="image/x-icon")

    return TestClient(mini)


def test_every_response_outside_static_is_no_store_whatever_the_route_set():
    c = _mini()
    for path in ("/api/plain", "/api/opts-out", "/api/articles/1/view", "/desk", "/api/err"):
        assert c.get(path).headers.get("cache-control") == "no-store", path


def test_static_assets_and_the_listed_paths_stay_cacheable():
    c = _mini()
    assert c.get("/static/app.js").headers.get("cache-control") == "no-cache"
    assert c.get("/favicon.ico").headers.get("cache-control") is None


def test_the_cacheable_list_is_pinned():
    # The ratchet: a path the browser may keep is added only here, with its reason in main.py, in the same commit.
    assert set(main._BROWSER_CACHE_ALLOWED_PATHS) == {"/favicon.ico"}
    assert all(why.strip() for why in main._BROWSER_CACHE_ALLOWED_PATHS.values())


def test_the_real_app_sends_no_store_on_its_pages_and_api():
    with TestClient(main.app) as c:
        assert c.get("/api/health").headers.get("cache-control") == "no-store"
        assert c.get("/static/app-map.js").headers.get("cache-control") == "no-cache"


def test_the_answers_made_outside_the_middleware_say_no_store_themselves():
    # the security reads of row 1025: the catch-all 500 is made by Starlette's outermost layer, and its text can quote the
    # request; the lock gate and the serving gate answer before the headers middleware runs
    mini = FastAPI()
    mini.add_exception_handler(Exception, main._unhandled_exception_no_store)

    @mini.get("/api/boom")
    def boom():
        raise RuntimeError("secret query words")

    r = TestClient(mini, raise_server_exceptions=False).get("/api/boom")
    assert r.status_code == 500 and r.headers.get("cache-control") == "no-store"
    src = Path(main.__file__).read_text(encoding="utf-8")
    from tests.js_source_helper import python_function_source

    gate = python_function_source(src, "_lock_gate")
    assert gate.count("headers=_NO_STORE") == 2
    assert 'SERVING_GATE_REFUSAL}, headers=_NO_STORE)' in src
    assert main.app.exception_handlers.get(Exception) is main._unhandled_exception_no_store
