"""Row 1119: a memory snapshot names the route TEMPLATE a request thread serves, never a value of the request.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1118 closed as not found: the snapshot keeps a thread's innermost frame, and a request thread holding a large result
sits inside SQLAlchemy, so the route could not be named. The snapshot now carries the template (``GET
/api/things/{thing_id}``) beside an AnyIO worker thread. The diagnostics bundle is shared by the user, so these tests send a
request with an id in the path, a search term in the query string and a body, take the snapshot while the endpoint runs,
and assert that none of those values is anywhere in the snapshot or in the end-of-session record built from it.
"""

from __future__ import annotations

import json
import threading

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from src.monitoring import route_frames, session_history, session_hwm

_ID = "987654321"
_TERM = "zebracorn-secret-term"
_BODY = "body-value-quokka"


@pytest.fixture()
def app_in_flight(monkeypatch):
    app = FastAPI()
    entered, release = threading.Event(), threading.Event()

    @app.post("/api/things/{thing_id}")
    def hold_thing(thing_id: str, q: str = "", payload: dict | None = None):
        entered.set()
        release.wait(30)
        return {"ok": True}

    saved = route_frames._APP
    route_frames.set_app(app)
    yield app, entered, release
    release.set()
    route_frames.set_app(saved)


def _in_flight(app, entered, release, take):
    client = TestClient(app)
    done: dict = {}

    def call():
        done["r"] = client.post(f"/api/things/{_ID}", params={"q": _TERM}, json={"secret": _BODY})

    t = threading.Thread(target=call)
    t.start()
    assert entered.wait(30), "the endpoint started"
    try:
        return take()
    finally:
        release.set()
        t.join(30)
        assert done["r"].status_code == 200


def test_the_snapshot_names_the_template_and_no_value_of_the_request(app_in_flight):
    app, entered, release = app_in_flight
    threads = _in_flight(app, entered, release, session_hwm.thread_snapshot)
    routes = [t.get("route") for t in threads if t.get("route")]
    assert routes == ["POST /api/things/{thing_id}"]
    text = json.dumps(threads)
    for value in (_ID, _TERM, _BODY):
        assert value not in text


def test_the_end_record_carries_the_template_and_no_value_of_the_request(app_in_flight):
    app, entered, release = app_in_flight
    threads = _in_flight(app, entered, release, session_hwm.thread_snapshot)
    # The serving thread first, as the busiest would be: the record keeps the first few working threads.
    threads.sort(key=lambda t: 0 if t.get("route") else 1)
    for t in threads:
        t.pop("waiting", None)
        t.pop("sampler", None)
    snap = {"why": "memory short", "at": "2026-12-18T00:00:00Z", "rss_mb": 1.0, "threads": threads, "names_scrubbed": True}
    record = session_history._pressure_record({"pressure": [snap]})
    assert record is not None
    assert any(t.get("route") == "POST /api/things/{thing_id}" for t in record.get("threads", [])), record
    text = json.dumps(record)
    for value in (_ID, _TERM, _BODY):
        assert value not in text


def test_a_thread_serving_no_route_has_none(app_in_flight):
    import sys

    frame = sys._current_frames()[threading.get_ident()]
    assert route_frames.route_of(frame) is None


def test_the_template_is_found_from_code_never_from_a_frame_s_values():
    """The lookup reads ``f_code`` and ``f_back`` only: a frame-like object with locals that raise when read is walked
    without touching them."""

    class Code:
        pass

    class Frame:
        def __init__(self, code, back):
            self.f_code, self.f_back = code, back

        @property
        def f_locals(self):  # pragma: no cover - the point is that it is never read
            raise AssertionError("a local was read")

    hit = Code()
    route_frames._TEMPLATES, saved = {hit: "GET /x/{id}"}, route_frames._TEMPLATES
    saved_app, saved_built = route_frames._APP, route_frames._BUILT_FOR
    try:
        route_frames._APP = type("A", (), {"routes": []})()
        route_frames._BUILT_FOR = 0
        assert route_frames.route_of(Frame(Code(), Frame(hit, None))) == "GET /x/{id}"
        assert route_frames.route_of(Frame(Code(), Frame(hit, None)), {hit: "GET /y"}) == "GET /y"
    finally:
        route_frames._TEMPLATES, route_frames._APP, route_frames._BUILT_FOR = saved, saved_app, saved_built


def test_the_app_registers_its_routes():
    import inspect

    from src.api import main

    src = inspect.getsource(main)
    at = src.index("_route_frames.set_app(app)")
    assert at > src.index("wire(app)")
    assert at > src.rindex("\n@app."), "after the module's last route, so the startup build has every route"


def test_routes_inside_included_routers_are_named_with_their_prefix(monkeypatch):
    """FastAPI keeps an included router as one lazy entry in ``app.routes``: its routes are named with the include
    prefix. A decorator's wrapper, shared by two routes, names neither (no wrong route); each endpoint's own code names
    its own route; one function behind two routes names none."""
    import functools

    app = FastAPI()
    inner = APIRouter()
    outer = APIRouter()

    def shared_wrapper(fn):
        @functools.wraps(fn)
        def wrapper(*a, **k):
            return fn(*a, **k)

        return wrapper

    @inner.get("/one/{x}")
    @shared_wrapper
    def one(x: str):
        return {}

    @inner.get("/two/{x}")
    @shared_wrapper
    def two(x: str):
        return {}

    def both():
        return {}

    inner.add_api_route("/both-a", both)
    inner.add_api_route("/both-b", both)
    outer.include_router(inner, prefix="/inner")
    app.include_router(outer, prefix="/api/outer")
    saved = route_frames._APP
    try:
        route_frames.set_app(app)
        known = route_frames.templates()
    finally:
        route_frames.set_app(saved)
    by_name = {code.co_name: text for code, text in known.items()}
    assert by_name.get("one") == "GET /api/outer/inner/one/{x}"
    assert by_name.get("two") == "GET /api/outer/inner/two/{x}"
    assert "wrapper" not in by_name, "a wrapper's code is never mapped"
    assert "both" not in by_name, "a function behind two routes names neither"


def test_the_real_app_s_router_routes_are_mapped():
    """The shipped app keeps almost every route in included routers: the map must reach them (the first build of row
    1119 mapped 16 of about 880)."""
    from src.api import main

    saved = route_frames._APP
    try:
        route_frames.set_app(main.app)
        known = route_frames.templates()
    finally:
        route_frames.set_app(saved)
    texts = set(known.values())
    assert len(known) > 500, len(known)
    assert any(t.startswith("GET /api/insights/") for t in texts)
    assert "GET /api/articles/{article_id}/view" in texts


def test_the_rendered_report_shows_the_route():
    from src.monitoring import forensics

    snap = {"at": "2026-12-18T00:00:00Z", "why": "memory short", "rss_mb": 900.0,
            "threads": [{"name": "AnyIO worker thread", "tid": 7, "cpu_s": 3.0, "stack": ["sqlalchemy/engine.py:1 in fetch"],
                         "route": "GET /api/insights/top"}]}
    text = "\n".join(forensics._render_pressure([snap]))
    assert "AnyIO worker thread [serving GET /api/insights/top]" in text


def test_an_endpoint_calling_another_s_function_is_named_by_the_dispatched_route():
    """``/outer`` returns ``inner()``, another route's endpoint: a thread inside it serves ``/outer``."""
    import sys

    app = FastAPI()
    seen: dict = {}

    @app.get("/inner")
    def inner():
        known = route_frames.templates()
        seen["route"] = route_frames.route_of(sys._getframe(), known)
        return {}

    @app.get("/outer")
    def outer():
        return inner()

    saved = route_frames._APP
    try:
        route_frames.set_app(app)
        client = TestClient(app)
        assert client.get("/outer").status_code == 200
        assert seen["route"] == "GET /outer"
        assert client.get("/inner").status_code == 200
        assert seen["route"] == "GET /inner"
    finally:
        route_frames.set_app(saved)
