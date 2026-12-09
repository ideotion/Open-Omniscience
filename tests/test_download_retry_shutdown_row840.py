"""Row 840: a download retry (row 821) whose timer fires once the app's shutdown has begun starts nothing.

The retry timers are daemon threads no stop joins, so the shutdown is noted at its first step
(``src.ingest.download_retry.note_shutdown``) and a retry planned before it does nothing when it falls due.

Offline: every HTTP answer is a fake and the retry timer is the recorded seam the row 821 tests use.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import requests

from src.ingest import download_retry as dr
from src.safety import transport_watch as tw
from tests.js_source_helper import python_function_source
from tests.os_scope import scope_os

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


def _failing_get(url, headers):
    raise requests.ConnectionError("reset")


def _manager(kind, tmp_path):
    if kind == "dump":
        from src.wiki.dumps import DumpDownloadManager

        m = DumpDownloadManager(base_dir=tmp_path, http_get=_failing_get, max_concurrent=1)
        e = m._entry_for("en", "pages-articles")
    else:
        from src.geo.osm_downloads import OsmDownloadManager

        m = OsmDownloadManager(base_dir=tmp_path, http_get=_failing_get, max_concurrent=1)
        e = m._entry_for("monaco")
    e.queued_mode = tw.mode_now()  # approved under the transport now in force
    m.timers = []
    m._start_timer = lambda delay, fn, *args: m.timers.append((delay, fn, args))
    return m, e


def _plan_a_retry(monkeypatch, kind, tmp_path):
    m, e = _manager(kind, tmp_path)
    m._download(e)
    assert e.status == "error" and e.retry_at is not None and len(m.timers) == 1
    launched: list[str] = []
    monkeypatch.setattr(m, "_launch", lambda entry: launched.append(entry.key))
    return m, e, launched


@pytest.mark.parametrize("kind", KINDS)
def test_a_retry_due_after_the_shutdown_began_starts_nothing(monkeypatch, tmp_path, kind):
    m, e, launched = _plan_a_retry(monkeypatch, kind, tmp_path)
    planned_at = e.retry_at
    dr.note_shutdown()
    _d, fn, args = m.timers[0]
    assert fn(*args) is False
    assert launched == [], "a retry falling due during the shutdown started a fetch"
    assert e.status == "error" and e.retry_at == planned_at  # untouched: the next start shows it stopped by the restart
    assert e.key not in m._order


@pytest.mark.parametrize("kind", KINDS)
def test_a_retry_planned_after_an_earlier_shutdown_still_runs_the_control(monkeypatch, tmp_path, kind):
    dr.note_shutdown()  # an earlier app in this process ended; this retry is planned by the next one
    dr.allow_retry_timers()  # the next app's start (the lifespan): row 851's queue reads the exiting note, as the timers do
    m, e, launched = _plan_a_retry(monkeypatch, kind, tmp_path)
    _d, fn, args = m.timers[0]
    assert fn(*args) is True
    assert launched == [e.key]


def test_the_real_timer_fires_into_the_same_refusal():
    """The production timer (a daemon ``threading.Timer``) reaches the wrapped callback, which refuses after a shutdown."""
    import threading

    from src.wiki.dumps import _start_retry_timer

    ran: list[str] = []
    done = threading.Event()

    def due(tag):
        ran.append(tag)
        return True

    def last(_tag):
        done.set()

    _start_retry_timer(0.05, dr.unless_shutdown(due), "before")
    dr.note_shutdown(exiting=False)
    _start_retry_timer(0.15, last, "end")
    assert done.wait(10.0)
    assert ran == []


def test_the_stops_that_skip_the_lifespan_note_the_shutdown_too():
    """The panic wipe and the data-drive restart stop the jobs through ``stop_jobs_and_close``, never the lifespan."""
    from src.database import after_shutdown

    before = dr._SHUTDOWNS
    try:
        after_shutdown.stop_jobs_and_close(0.0)
    finally:
        after_shutdown.clear()
    assert dr._SHUTDOWNS - before == 1
    assert dr.exiting() is False, "after a panic wipe the process can live on: later retries must still get their timers"


def test_the_lifespan_notes_the_shutdown_before_its_first_wait():
    """Source order: the note comes after the lifespan's ``yield`` and before the scheduler's stop (a join of up to 10 s), so
    the whole graceful window is covered, not only the part after the jobs were asked to stop."""
    src = (_ROOT / "src" / "api" / "main.py").read_text(encoding="utf-8")
    body = python_function_source(src, "lifespan")
    after_yield = body[body.index("\n    yield\n") :]
    note = after_yield.index("note_shutdown()")
    assert note < after_yield.index("get_scheduler().stop()")
    assert note < after_yield.index("stop_all_jobs(")
    assert "allow_retry_timers()" in body[: body.index("\n    yield\n")], "a new app in the same process gets its timers back"
    sighup = python_function_source(src, "install_signal_handlers")
    assert sighup.index("note_shutdown()") < sighup.index("os.kill(os.getpid(), _signal.SIGTERM)")


# --------------------------------------------------------------------------- noted when the stop is requested


@pytest.mark.parametrize("kind", KINDS)
def test_a_retry_due_between_the_stop_request_and_the_lifespan_shutdown_starts_nothing(monkeypatch, tmp_path, kind):
    """The power button: uvicorn then waits for the requests in flight (up to 30 s) before the lifespan's shutdown runs."""
    from src.safety.shutdown import request_shutdown

    m, e, launched = _plan_a_retry(monkeypatch, kind, tmp_path)
    armed: list[float] = []
    assert request_shutdown(confirm=True, _arm=armed.append)["ok"] is True and armed == [1.0]
    _d, fn, args = m.timers[0]
    assert fn(*args) is False
    assert launched == [] and e.status == "error"
    assert dr.exiting() is True


def test_a_stop_that_was_not_confirmed_or_could_not_be_armed_leaves_the_retries_alone():
    from src.safety.shutdown import request_shutdown

    def no_thread(_delay):
        raise RuntimeError("can't start new thread")

    before = dr._SHUTDOWNS
    assert request_shutdown(confirm=False)["ok"] is False
    with pytest.raises(RuntimeError):
        request_shutdown(confirm=True, _arm=no_thread)
    assert dr._SHUTDOWNS - before == 0 and dr.exiting() is False


def test_the_signal_to_self_notes_the_shutdown_for_the_stops_that_skip_request_shutdown(monkeypatch):
    """The uninstall and the exit after a panic wipe arm their own thread and call ``stop_self``."""
    from src.safety import shutdown

    sent: list[object] = []
    scope_os(monkeypatch, shutdown, kill=lambda pid, sig: sent.append(sig))
    monkeypatch.setattr(shutdown.signal, "raise_signal", sent.append)
    before = dr._SHUTDOWNS
    shutdown.stop_self()
    assert len(sent) == 1 and dr._SHUTDOWNS - before == 1 and dr.exiting() is True


# --------------------------------------------------------------------------- a retry planned on the way out


@pytest.mark.parametrize("kind", KINDS)
def test_a_retry_planned_while_the_process_is_on_its_way_out_gets_no_timer(monkeypatch, kind):
    import src.geo.osm_downloads as osm
    import src.wiki.dumps as dumps

    mod = dumps if kind == "dump" else osm
    made: list[float] = []

    class _Timer:
        def __init__(self, delay, fn):
            made.append(delay)

        def start(self):
            pass

    monkeypatch.setattr(mod.threading, "Timer", _Timer)
    dr.note_shutdown(exiting=False)  # the panic wipe's stop: the process may live on, so a later retry is planned as usual
    mod._start_retry_timer(60.0, lambda: None)
    assert made == [60.0]
    dr.note_shutdown()
    mod._start_retry_timer(60.0, lambda: None)
    assert made == [60.0], "a retry planned after the stop began got a timer"
    dr.allow_retry_timers()  # the next app in this process
    mod._start_retry_timer(60.0, lambda: None)
    assert made == [60.0, 60.0]
