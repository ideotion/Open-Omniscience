"""Row 1114: memory freed by a burst is given back to the system after the burst, not only after collect passes.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Field evidence (the 12-16 diagnostics, glibc 2.41): RSS stayed near 3.6 GB after a burst while the Python block count fell
from 36 M to 9 M; ``malloc_trim`` ran only after collect passes and merges. These tests hold that a briefing refresh, the
alert strip's refresh, a qualification run and a diagnostics export each end with one trim, however they end; that the
trim is skipped off glibc (no ``libc.so.6`` is loaded there); that it can be turned off; and that two bursts in a row trim
once.
"""

from __future__ import annotations

import inspect

import pytest

from src.scheduler import hygiene
from tests.os_scope import scope_os


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def trims(monkeypatch):
    calls: list[str] = []
    timers: list[tuple[float, object]] = []

    class _Timer:  # records the owed trim instead of starting a thread
        def __init__(self, delay, fn):
            timers.append((delay, fn))
            self.daemon, self.name = False, ""

        def start(self):
            pass

    clock = _Clock()
    monkeypatch.setattr(hygiene, "_last_burst_trim", {"at": None, "owed": None})
    monkeypatch.setattr(hygiene, "_malloc_trim", lambda: calls.append("trim") or True)
    monkeypatch.setattr(hygiene, "_monotonic", clock)
    monkeypatch.setattr(hygiene, "_timer", _Timer)
    monkeypatch.delenv("OO_PASS_HYGIENE", raising=False)
    monkeypatch.delenv("OO_PASS_MALLOC_TRIM", raising=False)
    return calls, timers, clock


def test_a_burst_trims_and_one_inside_the_gap_is_owed_one_trim_after_it(trims):
    calls, timers, clock = trims
    out = hygiene.release_after_burst("a briefing refresh")
    assert calls == ["trim"]
    assert out is not None and out["after"] == "a briefing refresh"
    clock.now += 5
    assert hygiene.release_after_burst("the alert strip's refresh") is None
    assert calls == ["trim"], "not trimmed again inside the gap"
    assert [d for d, _f in timers] == [hygiene._BURST_TRIM_MIN_GAP_S - 5], "one trim owed, when the gap has passed"
    clock.now += 1
    hygiene.release_after_burst("a qualification run")
    assert len(timers) == 1, "a third burst inside the gap joins the trim already owed"
    clock.now += 25
    timers[0][1]()  # the timer fires
    assert calls == ["trim", "trim"], "what the later bursts freed is given back too"
    clock.now += 5
    assert hygiene.release_after_burst("a diagnostics export") is None, "the owed trim starts a new gap"
    clock.now += hygiene._BURST_TRIM_MIN_GAP_S
    timers[1][1]()
    assert calls == ["trim", "trim", "trim"]
    clock.now += hygiene._BURST_TRIM_MIN_GAP_S
    assert hygiene.release_after_burst("a briefing refresh") is not None, "past the gap a burst trims at once"
    assert calls == ["trim", "trim", "trim", "trim"] and len(timers) == 2


def test_turned_off_it_does_nothing(trims, monkeypatch):
    calls, timers, _clock = trims
    monkeypatch.setenv("OO_PASS_HYGIENE", "0")
    assert hygiene.release_after_burst("a diagnostics export") is None
    assert calls == [] and timers == []


def test_off_glibc_no_trim_is_tried(monkeypatch):
    """Off glibc ``_malloc_trim`` answers False before loading any library (the order is pinned by the source: the
    glibc check comes before the ctypes import)."""
    monkeypatch.delenv("OO_PASS_MALLOC_TRIM", raising=False)
    monkeypatch.setattr(hygiene, "_is_glibc", lambda: False)
    assert hygiene._malloc_trim() is False
    src = inspect.getsource(hygiene._malloc_trim)
    assert src.index("_is_glibc()") < src.index("import ctypes")


def test_glibc_is_told_from_confstr(monkeypatch):
    scope_os(monkeypatch, hygiene, confstr=lambda _n: "glibc 2.41")
    assert hygiene._is_glibc() is True

    def none(_n):
        raise ValueError("unrecognized configuration name")

    scope_os(monkeypatch, hygiene, confstr=none)
    assert hygiene._is_glibc() is False


def test_a_failing_trim_never_raises(trims, monkeypatch):

    def boom():
        raise OSError("no")

    monkeypatch.setattr(hygiene, "_malloc_trim", boom)
    assert hygiene.release_after_burst("a briefing refresh") is None


def _record(monkeypatch) -> list[str]:
    seen: list[str] = []
    monkeypatch.setattr(hygiene, "release_after_burst", lambda what: seen.append(what))
    return seen


@pytest.mark.parametrize("fails", [False, True], ids=["ends", "raises"])
def test_a_background_briefing_refresh_trims_after_its_session_is_closed(monkeypatch, tmp_path, fails):
    """The trim runs once the refresh's session is closed (its loaded objects let go), however the refresh ended; a
    refresh a request runs itself does not trim (it would add to the answer's time)."""
    import contextlib

    from src.briefing import service
    from src.database import session as db_session

    events: list[str] = []
    monkeypatch.setattr(hygiene, "release_after_burst", lambda what: events.append(f"trim: {what}"))

    @contextlib.contextmanager
    def scope():
        events.append("session open")
        try:
            yield None
        finally:
            events.append("session closed")

    def body(_session, on_progress=None):
        events.append("refresh")
        if fails:
            raise RuntimeError("producer failed")
        return {"cards": []}

    monkeypatch.setattr(db_session, "session_scope", scope)
    monkeypatch.setattr(service, "_log_pinned", lambda: False)
    monkeypatch.setattr(service, "_refresh_briefing", body)
    service._bg_refresh(tmp_path / "briefing.json")
    assert events == ["session open", "refresh", "session closed", "trim: a briefing refresh"]
    events.clear()
    if fails:
        with pytest.raises(RuntimeError):
            service.refresh_briefing(None)
    else:
        service.refresh_briefing(None)
    assert events == ["refresh"], "the refresh itself (also run on a request) does not trim"


def test_the_scheduler_briefing_trims_after_its_locks_are_let_go():
    """The scheduler's refresh thread trims in its outer ``finally``, after the heavy-tail and briefing locks."""
    from src.scheduler import runner

    src = inspect.getsource(runner)
    at = src.index("self._briefing_bg_lock.release()\n                # Row 1114")
    assert 'release_after_burst("a briefing refresh")' in src[at:at + 400]
    assert src.index("self._heavy_tail_lock.release()", src.index("refreshed = refresh_briefing(session)")) < at


@pytest.mark.parametrize("fails", [False, True], ids=["ends", "raises"])
def test_a_qualification_run_ends_with_a_trim(monkeypatch, fails):
    from src.api import source_management
    from src.catalog import qualify_job

    seen = _record(monkeypatch)

    def run(_ctx, **_kw):
        if fails:
            raise RuntimeError("stopped")
        return {"done": True}

    monkeypatch.setattr(qualify_job, "run_bulk_qualification", run)
    if fails:
        with pytest.raises(RuntimeError):
            source_management._bulk_qualification_worker(None, batch_size=5)
    else:
        source_management._bulk_qualification_worker(None, batch_size=5)
    assert seen == ["a qualification run"]


@pytest.mark.parametrize("fails", [False, True], ids=["ends", "raises"])
def test_a_diagnostics_export_ends_with_a_trim(monkeypatch, fails, tmp_path):
    from src.api.diagnostics import bundle

    seen = _record(monkeypatch)
    monkeypatch.setattr(bundle._diag_runs, "begin_run", lambda *a, **k: {})
    monkeypatch.setattr(bundle._diag_runs, "end_run", lambda *a, **k: None)
    monkeypatch.setattr(bundle._diag_runs, "summarise_members", lambda *a, **k: None)

    def build(*_a, **_k):
        if fails:
            raise RuntimeError("member failed")
        return {"bytes": 1, "members": []}

    monkeypatch.setattr(bundle, "_all_diagnostics_build", build)
    if fails:
        with pytest.raises(RuntimeError):
            bundle._all_diagnostics_worker(None)
    else:
        bundle._all_diagnostics_worker(None)
    assert seen == ["a diagnostics export"]


def test_the_alert_strip_refresh_trims_after_its_build_lock_is_released(monkeypatch):
    """The refresh thread's ``finally`` releases the build lock, then trims, even when the refresh failed."""
    import threading

    from src.analytics import poll_cache
    from src.database import session as db_session

    done = threading.Event()
    seen: list[tuple[str, bool]] = []

    def record(what):
        seen.append((what, poll_cache._BUILD_LOCK.locked()))
        done.set()

    def no_session():
        raise RuntimeError("no store")

    monkeypatch.setattr(hygiene, "release_after_burst", record)
    monkeypatch.setattr(db_session, "session_scope", no_session)
    poll_cache._kick_background_refresh(24, 24, 45)
    assert done.wait(30), "the refresh thread trimmed"
    assert seen == [("the alert strip's refresh", False)]
