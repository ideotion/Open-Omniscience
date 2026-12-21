"""Row 1114: memory freed by a burst is given back to the system after the burst, not only after collect passes.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Field evidence (the 12-16 diagnostics, glibc 2.41): RSS stayed near 3.6 GB after a burst while the Python block count fell
from 36 M to 9 M; ``malloc_trim`` ran only after collect passes and merges. These tests hold that a background briefing refresh
that ran, an alert-strip refresh that ran its convergence scan, and every bulk qualification run and all-diagnostics
archive build (however they end) are followed by a trim once their locks and session are let go; that the trim is skipped
off glibc (no ``libc.so.6`` is loaded there); that it can be turned off; and that one trim runs at a time, with one more
walk for a burst that ends during it.
"""

from __future__ import annotations

import inspect

import pytest

from src.scheduler import hygiene
from tests.os_scope import scope_os


@pytest.fixture()
def trims(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(hygiene, "_burst_trim", {"running": False, "again": None})
    monkeypatch.setattr(hygiene, "_malloc_trim", lambda: calls.append("trim") or True)
    monkeypatch.setattr(hygiene, "_trim_possible", lambda: True)
    monkeypatch.delenv("OO_PASS_HYGIENE", raising=False)
    return calls


def test_each_burst_trims_and_starts_no_thread(trims):
    import threading

    before = {t.ident for t in threading.enumerate()}
    out = hygiene.release_after_burst("a briefing refresh")
    assert trims == ["trim"] and out is not None and out["after"] == "a briefing refresh"
    assert hygiene.release_after_burst("the alert strip's refresh") is not None
    assert trims == ["trim", "trim"]
    assert {t.ident for t in threading.enumerate()} <= before, "no timer or other thread is left behind"
    assert hygiene._burst_trim == {"running": False, "again": None}


def test_a_burst_that_ends_during_a_trim_gets_one_more_walk_of_it(trims, monkeypatch):
    """While one trim runs, two more bursts end: the running trim walks the arenas once more, once."""
    walks: list[str] = []

    def trim_while_others_end():
        walks.append("walk")
        if len(walks) == 1:
            assert hygiene.release_after_burst("the alert strip's refresh") is None
            assert hygiene.release_after_burst("a bulk qualification run") is None
        return True

    monkeypatch.setattr(hygiene, "_malloc_trim", trim_while_others_end)
    out = hygiene.release_after_burst("a briefing refresh")
    assert out is not None and out["after"] == "a briefing refresh"
    assert walks == ["walk", "walk"]
    assert hygiene._burst_trim == {"running": False, "again": None}


def test_an_interrupt_during_a_trim_leaves_no_trim_marked_running(trims, monkeypatch):
    def interrupted():
        raise KeyboardInterrupt

    monkeypatch.setattr(hygiene, "_malloc_trim", interrupted)
    with pytest.raises(KeyboardInterrupt):
        hygiene.release_after_burst("a briefing refresh")
    assert hygiene._burst_trim == {"running": False, "again": None}
    monkeypatch.setattr(hygiene, "_malloc_trim", lambda: trims.append("trim") or True)
    assert hygiene.release_after_burst("a briefing refresh") is not None, "later bursts still trim"


def test_a_failed_walk_still_answers_a_waiting_note(trims, monkeypatch):
    walks: list[str] = []

    def first_fails():
        walks.append("walk")
        if len(walks) == 1:
            hygiene.release_after_burst("the alert strip's refresh")
            raise OSError("no")
        return True

    monkeypatch.setattr(hygiene, "_malloc_trim", first_fails)
    hygiene.release_after_burst("a briefing refresh")
    assert walks == ["walk", "walk"], "the note left during the failed walk is still answered"
    assert hygiene._burst_trim == {"running": False, "again": None}


def test_a_finished_trim_never_unmarks_the_trim_of_a_burst_that_started_after_it(trims, monkeypatch):
    """Between a trim handing its flag back and its call returning, another burst may start its own trim: that trim stays
    marked running (a third burst then leaves a note instead of walking alongside)."""
    import threading

    real = threading.Lock()
    sections = [0]

    class _Lock:
        def __enter__(self):
            real.acquire()

        def __exit__(self, *exc):
            real.release()
            sections[0] += 1
            if sections[0] == 2:  # the first call's loop has just handed the flag back
                with real:
                    hygiene._burst_trim["running"] = True  # another burst starts its trim here

    monkeypatch.setattr(hygiene, "_burst_trim_lock", _Lock())
    assert hygiene.release_after_burst("a briefing refresh") is not None
    assert hygiene._burst_trim["running"] is True, "the other burst's trim is still marked running"


def test_where_no_trim_is_possible_nothing_is_attempted(trims, monkeypatch):
    monkeypatch.setattr(hygiene, "_trim_possible", lambda: False)
    assert hygiene.release_after_burst("a briefing refresh") is None
    assert trims == []


def test_turned_off_it_does_nothing(trims, monkeypatch):
    monkeypatch.setenv("OO_PASS_HYGIENE", "0")
    assert hygiene.release_after_burst("the all-diagnostics archive build") is None
    assert trims == []


def test_off_glibc_no_trim_is_tried(monkeypatch):
    """Off glibc ``_malloc_trim`` answers False before loading any library (the order is pinned by the source: the
    glibc check comes before the ctypes import)."""
    monkeypatch.delenv("OO_PASS_MALLOC_TRIM", raising=False)
    monkeypatch.setattr(hygiene, "_is_glibc", lambda: False)
    assert hygiene._trim_possible() is False
    assert hygiene._malloc_trim() is False
    src = inspect.getsource(hygiene._malloc_trim)
    assert src.index("_trim_possible()") < src.index("import ctypes")


def test_glibc_is_told_from_confstr(monkeypatch):
    scope_os(monkeypatch, hygiene, confstr=lambda _n: "glibc 2.41")
    assert hygiene._is_glibc() is True

    def none(_n):
        raise ValueError("unrecognized configuration name")

    scope_os(monkeypatch, hygiene, confstr=none)
    assert hygiene._is_glibc() is False


def test_a_failing_trim_never_raises_and_leaves_no_trim_marked_running(trims, monkeypatch):
    def boom():
        raise OSError("no")

    monkeypatch.setattr(hygiene, "_rss_mb", boom)
    assert hygiene.release_after_burst("a briefing refresh") is None
    assert hygiene._burst_trim == {"running": False, "again": None}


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
    events.clear()
    monkeypatch.setattr(service, "_log_pinned", lambda: True)
    service._bg_refresh(tmp_path / "briefing.json")
    assert events == [], "a refresh that did not run (log pinned) does not trim"


def test_the_scheduler_briefing_trims_after_its_locks_are_let_go():
    """The scheduler's refresh thread trims in its outer ``finally``, after the heavy-tail and briefing locks."""
    from src.scheduler import runner

    src = inspect.getsource(runner)
    run = src.index("refreshed = refresh_briefing(session)")
    trim = src.index('release_after_burst("a briefing refresh")', run)
    assert src.index("self._heavy_tail_lock.release()", run) < src.index("self._briefing_bg_lock.release()", run) < trim
    assert src.index("if ran:", run) < trim, "only after a refresh that ran"
    assert src.index("ran = True", src.index('self._acquire_heavy_tail("briefing refresh")')) < run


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
    assert seen == ["a bulk qualification run"]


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
    assert seen == ["the all-diagnostics archive build"]


@pytest.mark.parametrize("scans", [True, False], ids=["scanned", "no-store"])
def test_the_alert_strip_refresh_trims_after_its_build_lock_only_when_it_scanned(monkeypatch, scans):
    """The refresh thread's ``finally`` releases the build lock, then trims, and only after a refresh that ran the scan
    (not one whose store could not be opened)."""
    import contextlib
    import threading

    from sqlalchemy.orm import Session

    from src.analytics import poll_cache
    from src.database import session as db_session
    from tests._app_engine import app_sqlite_engine

    seen: list[tuple[str, bool]] = []
    ended = threading.Event()

    @contextlib.contextmanager
    def scope():
        try:
            if not scans:
                raise RuntimeError("no store")
            with Session(app_sqlite_engine(":memory:", future=True)) as s:
                yield s
        finally:
            ended.set()

    monkeypatch.setattr(hygiene, "release_after_burst", lambda what: seen.append((what, poll_cache._BUILD_LOCK.locked())))
    monkeypatch.setattr(db_session, "session_scope", scope)
    monkeypatch.setattr(poll_cache, "_scan", lambda _s, **_k: {"clusters": []})
    monkeypatch.setattr(poll_cache, "_compute", lambda _s, **_k: {"alerts": []})
    monkeypatch.setattr(poll_cache, "_store", lambda *a, **k: None)
    assert poll_cache._BUILD_LOCK.acquire(timeout=30), "no refresh left running by another test"
    poll_cache._BUILD_LOCK.release()
    before = set(threading.enumerate())
    poll_cache._kick_background_refresh(24, 24, 9_999)
    assert ended.wait(30)
    for t in set(threading.enumerate()) - before:
        if t.name == "alerts-poll-refresh":
            t.join(30)
    assert seen == ([("the alert strip's refresh", False)] if scans else [])
