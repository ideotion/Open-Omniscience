"""The server's console lines while the terminal panel is drawn in the same window (0.7.2; ``src/utils/console_hold.py``).

The flicker the user reported on 2026-12-27: every request wrote an access line at the bottom of the window, which scrolled the panel up,
and the panel erased and redrew itself. These tests pin what holds the lines back, what lets them out, and what is never held.
"""

from __future__ import annotations

import io
import logging
import threading

import pytest

from src.utils import console_hold as C
from src.utils.logging_config import uvicorn_log_config


@pytest.fixture
def hold(monkeypatch):
    fresh = C.ConsoleHold()
    monkeypatch.setattr(C, "HOLD", fresh)
    return fresh


def _handler():
    out = io.StringIO()
    h = C.HeldConsoleHandler(out)
    h.setFormatter(logging.Formatter("%(message)s"))
    return h, out


def _record(msg, name="uvicorn.access", level=logging.INFO):
    return logging.LogRecord(name, level, __file__, 1, msg, None, None)


def test_nothing_is_held_until_a_panel_says_it_draws(hold):
    h, out = _handler()
    h.handle(_record("one"))
    hold.panel_says(None)
    hold.panel_says("anything else")
    h.handle(_record("two"))
    assert out.getvalue() == "one\ntwo\n"


def test_lines_wait_while_the_panel_draws_and_come_out_in_order_when_it_shows_them(hold):
    h, out = _handler()
    hold.panel_says("drawing")
    h.handle(_record("one"))
    h.handle(_record("two"))
    assert out.getvalue() == "", "a line written under the panel scrolls it: the flicker"
    hold.panel_says("messages")
    assert out.getvalue() == "one\ntwo\n"
    h.handle(_record("three"))
    assert out.getvalue() == "one\ntwo\nthree\n", "while the messages are shown, a line is written as it comes"


def test_a_panel_that_went_away_gives_the_window_back_by_itself(hold, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(C.time, "monotonic", lambda: now[0])
    h, out = _handler()
    hold.panel_says("drawing")
    h.handle(_record("held"))
    now[0] += C.HOLD_S + 1
    h.handle(_record("next"))
    assert out.getvalue() == "held\nnext\n"


def test_only_the_newest_lines_are_kept(hold):
    h, out = _handler()
    hold.panel_says("drawing")
    for i in range(C.KEEP + 5):
        h.handle(_record(f"line {i}"))
    hold.panel_says("messages")
    lines = out.getvalue().splitlines()
    assert len(lines) == C.KEEP and lines[0] == "line 5" and lines[-1] == f"line {C.KEEP + 4}"


def test_the_servers_shutdown_is_shown_at_once_without_the_backlog(hold):
    h, out = _handler()
    hold.panel_says("drawing")
    h.handle(_record("GET /api/jobs"))
    h.handle(_record("Shutting down", name="uvicorn.error"))
    h.handle(_record("Finished", name="uvicorn.error"))
    assert out.getvalue() == "Shutting down\nFinished\n"


def test_an_error_is_neither_pushed_out_by_requests_nor_lost_when_the_server_stops(hold):
    """The web server's own traceback goes to the window only, and the panel's reads fill 200 lines in two minutes."""
    h, out = _handler()
    hold.panel_says("drawing")
    h.handle(_record("before"))
    h.handle(_record("Exception in ASGI application", name="uvicorn.error", level=logging.ERROR))
    for i in range(C.KEEP):
        h.handle(_record(f"line {i}"))
    hold.panel_says("messages")
    lines = out.getvalue().splitlines()
    assert lines[0] == "Exception in ASGI application" and len(lines) == C.KEEP + 1, "in the order they came"
    hold.panel_says("drawing")
    h.handle(_record("GET /"))
    h.handle(_record("another", name="uvicorn.error", level=logging.ERROR))
    h.handle(_record("Shutting down", name="uvicorn.error"))
    assert out.getvalue().splitlines()[C.KEEP + 1:] == ["another", "Shutting down"]


def test_a_very_long_line_is_cut_while_it_is_held(hold):
    h, out = _handler()
    hold.panel_says("drawing")
    h.handle(_record("Traceback" + "x" * 1_000_000 + "\nValueError: the cause"))
    hold.panel_says("messages")
    said = out.getvalue()
    assert len(said) < C.KEEP_CHARS + 20 and said.startswith("Traceback") and said.endswith("\nValueError: the cause\n")


def test_a_read_in_flight_as_the_server_stops_hides_nothing_after_it(hold):
    h, out = _handler()
    h.handle(_record("Shutting down", name="uvicorn.error"))
    hold.panel_says("drawing")
    h.handle(_record("an error in the teardown", name="uvicorn.error"))
    assert out.getvalue() == "Shutting down\nan error in the teardown\n"


def test_a_line_logged_by_a_signal_handler_inside_the_lock_does_not_wait_for_itself(hold, monkeypatch):
    """The server logs from its SIGHUP handler (a closed window), which can run on the thread that holds the lock."""
    h, _ = _handler()
    hold.panel_says("drawing")
    clock, nested = C.time.monotonic, []

    def interrupted():
        if not nested:
            nested.append(1)
            h.handle(_record("from the signal handler"))
        return clock()

    monkeypatch.setattr(C.time, "monotonic", interrupted)
    t = threading.Thread(target=lambda: h.handle(_record("the line it interrupted")), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "waits for its own lock for ever: the app would stay up with no window"
    assert len(hold._kept) == 2


def test_a_window_that_has_gone_breaks_nothing(hold):
    h, out = _handler()
    hold.panel_says("drawing")
    h.handle(_record("one"))
    out.close()
    hold.panel_says("messages")  # must not raise into the health route
    assert not hold.pending()


def test_the_servers_console_handlers_are_the_held_ones_and_keep_the_passphrase_filter():
    """uvicorn's two console handlers write to the window too, and the held class must not have lost the filter in front of it."""
    cfg = uvicorn_log_config()
    consoles = [c for c in cfg["handlers"].values() if "stream" in c]
    assert consoles and all(c["class"] == "src.utils.console_hold.HeldConsoleHandler" for c in consoles)
    assert all(c.get("filters") for c in consoles), "the passphrase filter runs before a line is held"


def test_the_health_read_carries_the_panels_word_and_its_schema_does_not(hold, monkeypatch):
    from fastapi.testclient import TestClient

    import src.api.main as main

    monkeypatch.setattr(main, "HOLD", hold)
    h, out = _handler()
    client = TestClient(main.app, base_url="http://127.0.0.1:8000")
    assert client.get("/api/health", headers={"X-OO-Panel": "drawing"}).status_code == 200
    h.handle(_record("held"))
    assert out.getvalue() == ""
    assert client.get("/api/health").status_code == 200
    assert out.getvalue() == "", "another reader of the health page changes nothing"
    assert client.get("/api/health", headers={"X-OO-Panel": "messages"}).status_code == 200
    assert out.getvalue() == "held\n"
    assert "x-oo-panel" not in str(main.app.openapi()["paths"]["/api/health"]).lower()
