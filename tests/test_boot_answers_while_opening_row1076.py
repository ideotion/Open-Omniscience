"""Row 1076 (audit D5-6): a real launch answers HTTP while the store is being opened.

Before, ``main()`` ran ``init_db`` and the catalogue seeding before the server listened, and the lifespan ran the startup
whole before the first request: a store's first boot answered nothing for 12 s at 10k articles and 55 s at 100k. Now a
real launch opens the store in a background thread and an opening gate answers meanwhile. These tests drive the opener
with ``init_db`` and the upkeep replaced (no store is opened), and read the gate through the in-process client.
"""

from __future__ import annotations

import ast
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api import main

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def opener(monkeypatch):
    from src.api import startup_status

    release = threading.Event()
    seen: dict[str, object] = {"upkeep": 0, "init": 0}

    def _init_db():
        seen["init"] = int(seen["init"]) + 1  # type: ignore[call-overload]
        assert release.wait(10), "the test never released init_db"
        if seen.get("raise"):
            raise RuntimeError("synthetic open failure")

    def _upkeep():
        seen["upkeep"] = int(seen["upkeep"]) + 1  # type: ignore[call-overload]

    monkeypatch.setattr(main, "init_db", _init_db)
    monkeypatch.setattr(main, "_run_startup_upkeep", _upkeep)
    monkeypatch.setattr(main, "_note_boot_init_db", lambda: None)
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")
    monkeypatch.setattr(main, "_boot_open_state", None)
    saved = startup_status.get_startup()
    yield release, seen
    release.set()
    main._boot_open_state = None
    startup_status.set_startup(str(saved["state"]), str(saved["phase"]), queryable=bool(saved["queryable"]))


def _wait_for(pred, timeout=5.0):
    done = threading.Event()
    for _ in range(int(timeout / 0.02)):
        if pred():
            return True
        done.wait(0.02)
    return pred()


def test_the_app_answers_while_the_store_opens_and_opens_after(opener):
    release, seen = opener
    main._start_deferred_startup_in_background()
    client = TestClient(main.app)
    health = client.get("/api/health")
    assert health.status_code == 200 and health.json()["opening"] is True and health.json()["opening_failed"] is False
    status = client.get("/api/system/startup-status").json()
    assert status["state"] == "running" and status["queryable"] is False
    refused = client.get("/api/articles")
    assert refused.status_code == 503 and refused.json()["opening"] is True, refused.text
    assert refused.headers["cache-control"] == "no-store"
    home = client.get("/", follow_redirects=False)
    assert home.status_code == 307 and home.headers["location"] == "/unlock"
    deep = client.get("/?corpus=abc", follow_redirects=False)
    assert deep.status_code == 307 and deep.headers["location"] == "/unlock?corpus=abc"
    assert client.get("/unlock").status_code == 200
    release.set()
    assert _wait_for(lambda: client.get("/api/system/startup-status").json()["state"] == "ready")
    assert "opening" not in client.get("/api/health").json()
    assert seen == {"init": 1, "upkeep": 1}
    assert main._boot_open_state == "open"


def test_a_failed_open_keeps_the_gate_closed_and_says_so(opener):
    release, seen = opener
    seen["raise"] = True
    main._start_deferred_startup_in_background()
    release.set()
    assert _wait_for(lambda: main._boot_open_state == "failed")
    client = TestClient(main.app)
    status = client.get("/api/system/startup-status").json()
    assert status["state"] == "error" and status["queryable"] is False and status["error"]
    refused = client.get("/api/articles")
    assert refused.status_code == 503 and refused.json()["failed"] is True
    assert client.get("/api/health").json()["opening_failed"] is True
    assert seen["upkeep"] == 0


def test_an_app_not_launched_by_main_opens_in_the_lifespan_as_before():
    assert main._BOOT_IN_BACKGROUND is False
    src = (ROOT / "src/api/main.py").read_text("utf-8")
    assert "if _BOOT_IN_BACKGROUND:\n            _start_deferred_startup_in_background()" in src


def test_serve_no_longer_opens_the_store_before_the_server_listens():
    tree = ast.parse((ROOT / "src/api/main.py").read_text("utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_serve")
    called = {n.func.id for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert "init_db" not in called and "seed_default_sources" not in called
    assigns = [n for n in ast.walk(fn) if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "_BOOT_IN_BACKGROUND" for t in n.targets)]
    assert assigns, "_serve() must turn the background open on for a real launch"


def test_the_unlock_page_shows_the_opening_progress():
    js = (ROOT / "src/static/unlock.js").read_text("utf-8")
    assert 'st.state === "running" || st.state === "error"' in js and "waitReadyThenEnter(false, true)" in js


def test_a_shutdown_during_the_open_stops_it_before_the_upkeep(opener):
    release, seen = opener
    main._start_deferred_startup_in_background()
    t = main._boot_open_thread
    assert t is not None and t.is_alive()
    stopper = threading.Thread(target=lambda: seen.__setitem__("left", main._stop_background_open(10.0)))
    stopper.start()
    release.set()
    stopper.join(15)
    assert seen["left"] is None and not t.is_alive()
    assert seen["upkeep"] == 0  # no timers or threads started after the shutdown asked it to stop


def test_a_still_running_open_is_handed_to_the_shutdown(opener):
    release, _seen = opener
    main._start_deferred_startup_in_background()
    left = main._stop_background_open(0.05)
    assert left is main._boot_open_thread and left.is_alive()
    release.set()
    left.join(10)
