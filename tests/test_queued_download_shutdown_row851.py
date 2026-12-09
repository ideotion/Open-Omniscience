"""Row 851, a follow-up to row 840: once the app's shutdown has begun, the download queue starts nothing, and a Ctrl-C or a
SIGTERM from outside is noted when the signal arrives.

1. A download that ends while the app is stopping frees its slot and pumps the queue. The pump now reads the same note as the
   retry timers (``src.ingest.download_retry.exiting``) and launches nothing; the waiting entry stays queued, as it is after any
   stop, and the next start reads it queued.
2. uvicorn's own handler takes SIGINT and SIGTERM and the lifespan's shutdown runs only after its wait for the requests in
   flight. ``src.api.main.note_shutdown_at_signal`` (called by the lifespan's startup) chains a note in front of uvicorn's
   handler, which still runs, unchanged.

Offline: every HTTP answer is a fake; the worker threads are released and joined by events, nothing waits on a clock.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import signal
import threading
from pathlib import Path

import pytest

from src.ingest import download_retry as dr
from src.safety import transport_watch as tw
from tests.js_source_helper import python_function_source

_ROOT = Path(__file__).resolve().parents[1]
KINDS = ["dump", "osm"]


@pytest.fixture(autouse=True)
def _online(monkeypatch):
    import src.safety.settings as settings
    from src.ingest import clear_kill_switch

    st = settings.SafetySettings()
    monkeypatch.setattr(settings, "load_settings", lambda: st)
    monkeypatch.setattr(tw, "RECHECK_S", 0.0)
    monkeypatch.setattr(dr, "_EXITING", False)  # put back afterwards: these tests note shutdowns in the suite's one process
    clear_kill_switch()
    yield
    clear_kill_switch()


class _Gate:
    """A fake transport: every GET is recorded, waits for ``release`` and then fails for good (no retry is planned)."""

    def __init__(self) -> None:
        self.urls: list[str] = []
        self.entered = threading.Event()
        self.release = threading.Event()

    def get(self, url, headers):
        self.urls.append(url)
        self.entered.set()
        assert self.release.wait(30.0), "the test never released the fake transport"
        raise ValueError("refused by the fake")


def _manager(kind, tmp_path, gate):
    if kind == "dump":
        from src.wiki.dumps import DumpDownloadManager

        return DumpDownloadManager(base_dir=tmp_path, http_get=gate.get, max_concurrent=1)
    from src.geo.osm_downloads import OsmDownloadManager

    return OsmDownloadManager(base_dir=tmp_path, http_get=gate.get, max_concurrent=1)


def _start_two(kind, m):
    """The first download runs (its GET is held by the gate), the second waits its turn in the queue. Returns their keys."""
    if kind == "dump":
        first, second = m.start("en", "pages-articles"), m.start("fr", "pages-articles")
    else:
        first, second = m.start("monaco"), m.start("andorra")
    assert first["status"] == "downloading" and second["status"] == "queued"
    return first["key"], second["key"]


def _join_workers(m) -> None:
    for _ in range(4):  # a worker that pumps may register another: read the table again until every one has ended
        for t in list(m._threads.values()):
            t.join(30.0)
            assert not t.is_alive()


def _stored(m, key) -> dict:
    return json.loads(m.state_path.read_text("utf-8"))["entries"][key]


@pytest.mark.parametrize("kind", KINDS)
def test_a_download_ending_during_the_shutdown_starts_no_queued_one(tmp_path, kind):
    gate = _Gate()
    m = _manager(kind, tmp_path, gate)
    running, waiting = _start_two(kind, m)
    assert gate.entered.wait(30.0)
    as_queued = _stored(m, waiting)
    dr.note_shutdown()  # the stop was requested (or the signal arrived); the running download then ends and frees its slot
    gate.release.set()
    _join_workers(m)
    assert len(gate.urls) == 1, "a queued download was started from the queue while the app was shutting down"
    assert m._entries[waiting].status == "queued" and m.queue_order() == [waiting]
    assert set(m._threads) == {running}
    assert _stored(m, waiting) == as_queued, "the entry that was not started is stored exactly as it was while it waited"

    # The next start: the same entry, still queued and not held, first in the queue; nothing is fetched by reading the state.
    again = _manager(kind, tmp_path, gate)
    entry = again._entries[waiting]
    assert (entry.status, entry.held_by, entry.paused_by) == ("queued", None, None)
    assert again.queue_order() == [waiting]
    assert len(gate.urls) == 1


@pytest.mark.parametrize("kind", KINDS)
def test_a_download_ending_while_the_app_runs_starts_the_next_one_the_control(tmp_path, kind):
    gate = _Gate()
    m = _manager(kind, tmp_path, gate)
    _running, waiting = _start_two(kind, m)
    assert gate.entered.wait(30.0)
    gate.release.set()
    _join_workers(m)
    assert len(gate.urls) == 2 and m._entries[waiting].status == "error"  # it was launched, and the fake refused it


@pytest.mark.parametrize("kind", KINDS)
def test_the_queue_starts_again_once_an_app_starts_in_the_same_process(monkeypatch, tmp_path, kind):
    """The note is the retry timers' own (``exiting``): set by a stop, cleared by the next start (the tests' lifespans). The
    panic stop (``exiting=False``), after which the process can live on, does not stop the queue."""
    gate = _Gate()
    m = _manager(kind, tmp_path, gate)
    launched: list[str] = []
    monkeypatch.setattr(m, "_launch", lambda entry: launched.append(entry.key))
    entry = m._entry_for("en", "pages-articles") if kind == "dump" else m._entry_for("monaco")
    entry.queued_mode = tw.mode_now()
    m._order.append(entry.key)

    dr.note_shutdown()
    m._pump()
    assert launched == [] and entry.status == "queued" and m._order == [entry.key]
    dr.allow_retry_timers()
    dr.note_shutdown(exiting=False)
    m._pump()
    assert launched == [entry.key] and entry.status == "downloading"


# --------------------------------------------------------------------------- noted when the signal arrives


def _uvicorn_server():
    import uvicorn

    async def _app(scope, receive, send):  # never served
        return None

    return uvicorn.Server(uvicorn.Config(_app, log_config=None))


def test_a_signal_from_outside_is_noted_when_it_arrives_and_uvicorn_handles_it_as_before():
    """Inside uvicorn's own capture: the note is taken at the signal, uvicorn's handler still asks the server to exit, and on
    the way out uvicorn puts back the handler it found and raises the signal again, as it always did."""
    from src.api import main

    assert threading.current_thread() is threading.main_thread()
    server = _uvicorn_server()
    seen: list[int] = []

    def found(signum, _frame):
        seen.append(signum)

    before_handler = signal.signal(signal.SIGTERM, found)
    before_int = signal.getsignal(signal.SIGINT)
    try:
        shutdowns = dr._SHUTDOWNS
        with server.capture_signals():
            chained = main.note_shutdown_at_signal()
            assert "SIGTERM" in chained and "SIGINT" in chained
            assert main.note_shutdown_at_signal() == [], "a second call must not chain a second note"
            assert dr.exiting() is False and server.should_exit is False
            signal.raise_signal(signal.SIGTERM)
            assert dr.exiting() is True and dr._SHUTDOWNS - shutdowns == 1
            assert server.should_exit is True and server.force_exit is False
            assert seen == []
        assert seen == [signal.SIGTERM], "uvicorn raises the captured signal again for the handler it found"
        assert signal.getsignal(signal.SIGTERM) is found
        assert signal.getsignal(signal.SIGINT) is before_int
    finally:
        signal.signal(signal.SIGTERM, before_handler)
        signal.signal(signal.SIGINT, before_int)


def test_only_uvicorns_own_handler_is_chained():
    """Any other handler (the default, an ignored signal, another server's, a test runner's) is left exactly as it is: the
    lifespan's own note then stays the first one, as before."""
    from src.api import main

    def other(_signum, _frame):
        return None

    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        assert main.note_shutdown_at_signal() == []
        assert {sig: signal.getsignal(sig) for sig in before} == before
        signal.signal(signal.SIGTERM, other)
        assert main.note_shutdown_at_signal() == []
        assert signal.getsignal(signal.SIGTERM) is other
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)


def test_off_the_main_thread_nothing_is_chained():
    """A lifespan run off the main thread (the tests' clients) cannot set a handler and must not try."""
    from src.api import main

    out: list[object] = []
    t = threading.Thread(target=lambda: out.append(main.note_shutdown_at_signal()))
    t.start()
    t.join(30.0)
    assert out == [[]]


def test_the_lifespan_chains_the_note_at_its_start():
    src = (_ROOT / "src" / "api" / "main.py").read_text(encoding="utf-8")
    body = python_function_source(src, "lifespan")
    before_yield = body[: body.index("\n    yield\n")]
    assert "note_shutdown_at_signal()" in before_yield
    assert before_yield.index("allow_retry_timers()") < before_yield.index("note_shutdown_at_signal()")
