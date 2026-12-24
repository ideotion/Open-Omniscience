"""Row 1491: an airplane press and a confirmed wipe count also when their page closes in the same moment.

The web server gives up a request that has a body when its connection closes before it was read, so with the server busy for a moment both presses were lost. Without a
body the request counts once its first bytes are in. A real server, real connections, and its event loop stalled for as long as the press and the close take.
The page's side (the address, keepalive, the note, the next load) is groups 14 and 15 of tests/oo_make_room_node_test.js.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import threading
import time

import pytest

import src.ingest as ingest
from src.api import action_token
from src.api.main import app

_WAIT_S = 20.0


@pytest.fixture(autouse=True)
def _online(monkeypatch):
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")
    was = ingest.kill_switch_active()
    ingest.clear_kill_switch()
    yield
    if was:
        ingest.activate_kill_switch()
    else:
        ingest.clear_kill_switch()


@contextlib.contextmanager
def _served():
    """The port of the app on a real server, and a way to stall its event loop."""
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, loop="asyncio", lifespan="off", log_level="critical"))
    loops: list[asyncio.AbstractEventLoop] = []

    async def serve() -> None:
        loops.append(asyncio.get_running_loop())
        await server.serve()

    thread = threading.Thread(target=asyncio.run, args=(serve(),), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + _WAIT_S
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        yield server.servers[0].sockets[0].getsockname()[1], lambda s: loops[0].call_soon_threadsafe(time.sleep, s)
    finally:
        server.should_exit = True
        thread.join(_WAIT_S)
    assert not thread.is_alive()


def _press_and_close(port: int, stall, path: str, body: dict | None) -> None:
    stall(0.6)
    time.sleep(0.2)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=_WAIT_S)
    headers = {"Origin": f"http://127.0.0.1:{port}", action_token.ACTION_TOKEN_HEADER: action_token.token(), "Content-Type": "application/json"}
    conn.request("POST", path, body=None if body is None else json.dumps(body), headers=headers)
    conn.close()


def _soon(true, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while not true() and time.monotonic() < deadline:
        time.sleep(0.02)
    return bool(true())


def test_an_airplane_press_counts_when_its_page_closes_at_once():
    with _served() as (port, stall):
        _press_and_close(port, stall, "/api/system/network/offline", None)
        assert _soon(ingest.kill_switch_active)


def test_a_confirmed_wipe_counts_when_its_page_closes_at_once(monkeypatch):
    import src.api.safety as api
    import src.safety as safety
    import src.safety.children as children

    asked: list[bool] = []
    monkeypatch.setattr(safety, "panic_wipe", lambda *, confirm: asked.append(confirm) or {"files_wiped": 0})
    monkeypatch.setattr(children, "end_every_child", lambda: None)
    try:
        with _served() as (port, stall):
            _press_and_close(port, stall, "/api/safety/panic/confirmed", None)
            assert _soon(lambda: asked)
    finally:
        api._PANIC_DONE.clear()
    assert asked == [True] and ingest.kill_switch_active()


def test_control_the_same_press_with_a_body_is_lost():
    """Why the pages no longer send it so. If this ever fails, the server has learned to keep such a request and the second address is no longer needed."""
    with _served() as (port, stall):
        _press_and_close(port, stall, "/api/system/network", {"online": False})
        assert not _soon(ingest.kill_switch_active, 2.0)


def test_the_state_says_since_when_the_app_is_online():
    """What an old note is compared with: only going from offline to online sets it, and there is none while offline."""
    ingest.activate_kill_switch()
    assert ingest.online_since() is None
    before = time.time()
    assert ingest.clear_kill_switch_unless_engaged_since(ingest.arrival_epoch())
    first = ingest.online_since()
    assert first is not None and before <= first <= time.time()
    ingest.clear_kill_switch()  # already online: not a new press
    assert ingest.online_since() == first
    ingest.activate_kill_switch()
    ingest.clear_kill_switch()
    second = ingest.online_since()
    assert second is not None and second >= first


@pytest.mark.parametrize("path", ["/api/system/network/offline", "/api/safety/panic/confirmed"])
def test_neither_address_works_without_the_page_s_token(path):
    with _served() as (port, _stall):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=_WAIT_S)
        conn.request("POST", path, headers={"Origin": f"http://127.0.0.1:{port}"})
        assert conn.getresponse().status == 403
        conn.close()
        assert not ingest.kill_switch_active()
