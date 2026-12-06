"""Row 785: the memory guard is fed by the session ledger's liveness tick, so it observes while no collection pass runs.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Field observation (in general words): on small machines the kernel killed the app during a backup restore and during a
diagnostics export with available memory at 20-57 MB for 20-45 minutes, and the guard had never engaged: its samples came
from the collection pass's sampler and the scheduler's loop, and neither was running.
"""

from __future__ import annotations

import sys
import threading
import types

import pytest

from src.monitoring import session_history
from src.scheduler import memguard
from src.scheduler.memguard import MemoryGuard

LOW = {"rss_mb": 900.0, "mem_avail_mb": 40.0, "mem_total_mb": 1000.0}
FINE = {"rss_mb": 300.0, "mem_avail_mb": 700.0, "mem_total_mb": 1000.0}


def _guard(readings, **kw):
    released = []
    stopped = []

    def _release():
        released.append(threading.current_thread().name)
        return {"freed_mb": 1.0}

    g = MemoryGuard(
        rss_pct=85.0,
        avail_floor_mb=256.0,
        trip_after=kw.pop("trip_after", 3),
        resume_after=2,
        readings_fn=readings,
        release_fn=_release,
        stop_fn=lambda decision, guard: stopped.append(decision),
        **kw,
    )
    return g, released, stopped


def _join_release(g):
    t = g._release_thread
    if t is not None:
        t.join(timeout=5)


class _Waits:
    """Stands in for the liveness thread's stop event: lets the loop body run ``n`` times, then ends the loop."""

    def __init__(self, n):
        self.left = n

    def wait(self, _timeout=None):
        self.left -= 1
        return self.left < 0


def _own_clock(monkeypatch, clock):
    """The guard module's OWN ``time`` name, not the interpreter's clock: nothing else in the process sees it."""
    monkeypatch.setattr(memguard, "time", types.SimpleNamespace(monotonic=lambda: clock["t"]))


@pytest.fixture
def no_runner(monkeypatch):
    """No import or restore holds the machine, whatever earlier tests left in the runner."""
    monkeypatch.setattr(memguard, "_machine_held", lambda: False)


def _run_loop(monkeypatch, guard, n):
    monkeypatch.setattr(memguard, "memory_guard", guard)
    monkeypatch.setattr(session_history, "_STOP", _Waits(n))
    monkeypatch.setattr(session_history, "tick_once", lambda *a, **k: None)
    from src.monitoring import session_hwm, vitals_history

    monkeypatch.setattr(session_hwm, "observe", lambda *a, **k: None)
    monkeypatch.setattr(vitals_history, "tick", lambda *a, **k: None)
    session_history._loop()


def test_the_liveness_loop_feeds_the_guard_with_no_collection_pass_running(monkeypatch, no_runner):
    g, released, _stopped = _guard(lambda: dict(LOW))
    assert g.state()["feeds"] == {"sampler": 0, "tick": 0}
    _run_loop(monkeypatch, g, 2)
    assert g.state()["feeds"] == {"sampler": 0, "tick": 2}
    assert g.state()["last_reading"]["mem_avail_mb"] == 40.0
    assert not g.engaged  # two samples: one short of the three it takes
    _run_loop(monkeypatch, g, 1)
    assert g.engaged
    assert "40 MB" in g.state()["reason"]
    _join_release(g)
    assert released == ["oo-memory-release"]  # the ladder ran, and not on the liveness thread
    assert g.last_release()["engagement"] == 1


def test_the_tick_trips_at_the_guards_own_thresholds_and_resumes(no_runner):
    now = {"r": {"rss_mb": 300.0, "mem_avail_mb": 257.0, "mem_total_mb": 1000.0}}
    g, released, _ = _guard(lambda: dict(now["r"]))
    for _ in range(5):
        assert g.tick() is False  # one MB above the floor, RSS at 30%: never
    now["r"] = {"rss_mb": 300.0, "mem_avail_mb": 256.0, "mem_total_mb": 1000.0}
    assert [g.tick(), g.tick(), g.tick()] == [False, False, True]  # at the floor, the third consecutive sample
    _join_release(g)
    assert released == ["oo-memory-release"]
    now["r"] = dict(FINE)
    assert [g.tick(), g.tick()] == [True, False]
    now["r"] = {"rss_mb": 850.0, "mem_avail_mb": 600.0, "mem_total_mb": 1000.0}
    assert [g.tick(), g.tick(), g.tick()] == [False, False, True]  # RSS at 85% of total
    assert g.state()["engagements"] == 2


def test_the_loop_survives_a_reading_that_fails(monkeypatch, no_runner):
    calls = []

    def _boom():
        calls.append(1)
        raise OSError("no /proc here")

    g, _, _ = _guard(_boom)
    assert g.tick() is None  # the guard's own tick swallows it
    after = []
    monkeypatch.setattr(memguard, "memory_guard", g)
    monkeypatch.setattr(session_history, "_STOP", _Waits(2))
    from src.monitoring import session_hwm, vitals_history

    monkeypatch.setattr(session_hwm, "observe", lambda *a, **k: after.append("hwm"))
    monkeypatch.setattr(vitals_history, "tick", lambda *a, **k: after.append("vitals"))
    session_history._loop()
    assert len(calls) == 3 and after == ["hwm", "vitals"] * 2  # the rest of each tick still ran
    assert g.state()["feeds"]["tick"] == 0 and not g.engaged  # a failed reading counts nothing

    class _Broken:
        def tick(self):
            raise RuntimeError("a guard that raises")

    monkeypatch.setattr(memguard, "memory_guard", _Broken())
    monkeypatch.setattr(session_history, "_STOP", _Waits(1))
    session_history._loop()  # the loop's own net: no exception leaves it
    monkeypatch.setattr(memguard, "memory_guard", object())  # a stand-in with no tick at all
    monkeypatch.setattr(session_history, "_STOP", _Waits(1))
    session_history._loop()
    assert after == ["hwm", "vitals"] * 4
    monkeypatch.setattr(memguard, "memory_guard", g)  # the suite's own teardown resets whatever guard is in place


def test_a_reading_with_nothing_in_it_counts_nothing(no_runner):
    g, _, _ = _guard(lambda: {"rss_mb": None, "mem_avail_mb": None, "mem_total_mb": None})
    for _ in range(5):
        assert g.tick() is False
    assert g.state()["feeds"] == {"sampler": 0, "tick": 0}


def test_the_tick_stands_back_while_the_sampler_feeds(no_runner):
    reads = []

    def _low():
        reads.append(1)
        return dict(LOW)

    g, _, _ = _guard(_low)
    g.observe(**LOW)  # the collection pass's sampler: one over-threshold sample
    for _ in range(5):
        assert g.tick() is None  # within the quiet time: not even a reading
    assert reads == []
    assert g.state()["feeds"] == {"sampler": 1, "tick": 0}
    assert not g.engaged  # five ticks did not turn one sample into three
    g.observe(**LOW)
    assert not g.engaged
    g.observe(**LOW)
    assert g.engaged  # the sampler's own third


def test_the_quiet_time_is_decided_under_the_lock_too(no_runner):
    """The tick's check before its reading and the sampler's sample can cross: the sample that arrives second is dropped."""
    g, _, _ = _guard(lambda: dict(LOW))
    g.observe(**LOW)
    assert g.observe(**LOW, tick_quiet_s=memguard.TICK_QUIET_S) is False
    assert g.state()["feeds"] == {"sampler": 2 - 1, "tick": 0}


def test_the_tick_feeds_again_once_the_sampler_has_gone_quiet(monkeypatch, no_runner):
    g, _, _ = _guard(lambda: dict(LOW))
    clock = {"t": 1000.0}
    _own_clock(monkeypatch, clock)
    g.observe(**LOW)
    clock["t"] += memguard.TICK_QUIET_S - 0.1
    assert g.tick() is None
    clock["t"] += 0.2
    assert g.tick() is False
    assert g.state()["feeds"] == {"sampler": 1, "tick": 1}
    # The tick's own samples never hold it back: five seconds apart, each one counts.
    clock["t"] += 5.0
    assert g.tick() is True
    assert g.state()["feeds"] == {"sampler": 1, "tick": 2}


def test_a_trip_from_the_sampler_still_runs_the_ladder_on_its_own_thread_of_call(no_runner):
    g, released, _ = _guard(lambda: dict(LOW))
    for _ in range(3):
        g.observe(**LOW)
    assert released == [threading.current_thread().name]  # unchanged: inline, at the trip
    assert g.tick() is None and g._release_thread is None  # nothing owed to the tick


def _plateau(monkeypatch, g, clock, feed, seconds=330, step=5.0):
    for _ in range(int(seconds / step)):
        clock["t"] += step
        feed()
        t = g._stop_thread
        if t is not None:
            t.join(timeout=5)


def test_the_clean_stop_is_reachable_from_the_tick_alone(monkeypatch, no_runner):
    g, _, stopped = _guard(lambda: dict(LOW))
    clock = {"t": 1000.0}
    _own_clock(monkeypatch, clock)
    _plateau(monkeypatch, g, clock, g.tick)
    assert g.engaged and len(stopped) == 1 and stopped[0]["due"] is True
    assert g.state()["stop"]["started"] is True


def test_while_a_restore_holds_the_machine_the_tick_only_latches(monkeypatch):
    held = {"v": True}
    monkeypatch.setattr(memguard, "_machine_held", lambda: held["v"])
    g, released, stopped = _guard(lambda: dict(LOW))
    clock = {"t": 1000.0}
    _own_clock(monkeypatch, clock)
    _plateau(monkeypatch, g, clock, g.tick)
    assert g.engaged and g.state()["engagements"] == 1  # visible, with its numbers
    assert released == [] and g._release_thread is None  # no ladder beside the restore
    assert stopped == [] and g.state()["stop"]["started"] is False  # and no stop
    assert g.state()["stop"]["last_decision"] is None  # the held samples are not in the stall window
    # The hold ends: the owed ladder runs at the next tick, and the stall window starts from there.
    held["v"] = False
    clock["t"] += 5.0
    g.tick()
    _join_release(g)
    assert released == ["oo-memory-release"] and g.last_release()["engagement"] == 1
    assert stopped == [] and g.state()["stop"]["last_decision"]["why"] == "too few readings in the window"


def test_an_owed_ladder_is_dropped_when_the_guard_resumed_during_the_hold(monkeypatch):
    held = {"v": True}
    monkeypatch.setattr(memguard, "_machine_held", lambda: held["v"])
    now = {"r": dict(LOW)}
    g, released, _ = _guard(lambda: dict(now["r"]))
    for _ in range(3):
        g.tick()
    assert g.engaged and g._release_owed == 1
    now["r"] = dict(FINE)
    g.tick()
    g.tick()
    assert not g.engaged
    held["v"] = False
    g.tick()
    assert released == [] and g._release_owed is None


def test_a_release_thread_that_cannot_start_leaves_the_ladder_owed(monkeypatch, no_runner):
    g, released, _ = _guard(lambda: dict(LOW))
    real = threading.Thread

    def _no_thread(*a, **k):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(memguard.threading, "Thread", _no_thread)
    for _ in range(3):
        g.tick()  # never raises, never runs the ladder on this thread
    assert g.engaged and released == [] and g._release_owed == 1
    monkeypatch.setattr(memguard.threading, "Thread", real)
    g.tick()
    _join_release(g)
    assert released == ["oo-memory-release"]


class _Sched:
    hold = False

    def holds_exclusive(self):
        return self.hold


def _app(m, *, sched=None, window=None, shutdown=False, restoring=False, claimed=False):
    """Stand-ins for the four modules ``_machine_held`` reads, as loaded modules."""
    made = []

    def _make():
        made.append(1)
        return _Sched()

    window = window if window is not None else {"open": False}
    m.setitem(
        sys.modules,
        "src.scheduler.runner",
        types.SimpleNamespace(_scheduler=sched, exclusive_window_open=lambda: window["open"], get_scheduler=_make),
    )
    m.setitem(sys.modules, "src.monitoring.forensics", types.SimpleNamespace(_SHUTDOWN_BEGUN=shutdown))
    m.setitem(sys.modules, "src.backup.restore_marker", types.SimpleNamespace(_DEPTH=1 if restoring else 0))
    m.setitem(sys.modules, "src.backup.restore_claim", types.SimpleNamespace(_HELD=object() if claimed else None))
    return made


def test_before_a_scheduler_exists_the_machine_counts_as_held_and_none_is_made(monkeypatch):
    with monkeypatch.context() as m:  # undone before the suite's teardown, which needs the real modules
        m.delitem(sys.modules, "src.scheduler.runner", raising=False)
        assert memguard._machine_held() is True  # start-up: the runner is not even loaded
        made = _app(m, sched=None)
        assert memguard._machine_held() is True  # loaded, no scheduler object yet (the migrations of start-up)
        assert made == []  # and the tick did not create one
        made = _app(m, sched=_Sched())
        assert memguard._machine_held() is False
        assert made == []


def test_a_shutdown_that_has_begun_counts_as_held(monkeypatch):
    with monkeypatch.context() as m:
        _app(m, sched=_Sched(), shutdown=True)
        assert memguard._machine_held() is True


def test_the_scheduler_hold_and_the_import_window_count_as_held(monkeypatch):
    with monkeypatch.context() as m:
        sched, window = _Sched(), {"open": False}
        _app(m, sched=sched, window=window)
        assert memguard._machine_held() is False
        sched.hold = True
        assert memguard._machine_held() is True
        sched.hold, window["open"] = False, True
        assert memguard._machine_held() is True


def test_a_lone_restore_is_seen_through_its_marker_or_its_claim(monkeypatch):
    """The single-file restore takes no hold and no window: only the restore marker and the restore claim say it runs."""
    with monkeypatch.context() as m:
        _app(m, sched=_Sched(), restoring=True)
        assert memguard._machine_held() is True
        _app(m, sched=_Sched(), claimed=True)
        assert memguard._machine_held() is True
        _app(m, sched=_Sched())
        m.delitem(sys.modules, "src.backup.restore_marker")
        m.delitem(sys.modules, "src.backup.restore_claim")
        assert memguard._machine_held() is False  # never loaded: no restore has started in this process


def test_the_real_marker_and_claim_are_what_the_guard_reads(monkeypatch):
    from src.backup import restore_claim, restore_marker

    with monkeypatch.context() as m:
        m.setitem(sys.modules, "src.scheduler.runner", types.SimpleNamespace(_scheduler=_Sched(), exclusive_window_open=lambda: False))
        m.setitem(sys.modules, "src.monitoring.forensics", types.SimpleNamespace(_SHUTDOWN_BEGUN=False))
        assert restore_claim.held() is False and memguard._machine_held() is False
        with restore_marker.restoring():
            assert memguard._machine_held() is True
        assert memguard._machine_held() is False


def test_a_marker_lock_held_elsewhere_does_not_stall_the_tick(monkeypatch):
    """Other code holds the marker's lock across file work; the hold is read without it, so the liveness thread never waits."""
    import threading

    from src.backup import restore_marker

    with monkeypatch.context() as m:
        m.setitem(sys.modules, "src.scheduler.runner", types.SimpleNamespace(_scheduler=_Sched(), exclusive_window_open=lambda: False))
        m.setitem(sys.modules, "src.monitoring.forensics", types.SimpleNamespace(_SHUTDOWN_BEGUN=False))
        taken, release = threading.Event(), threading.Event()

        def hold():
            with restore_marker.LOCK:
                taken.set()
                release.wait(10)

        th = threading.Thread(target=hold, daemon=True)
        th.start()
        assert taken.wait(10)
        try:
            out: list[bool] = []
            reader = threading.Thread(target=lambda: out.append(memguard._machine_held()), daemon=True)
            reader.start()
            reader.join(2)
            assert out == [False], "the tick waited for the marker's lock"
        finally:
            release.set()
            th.join(10)


def test_the_real_runner_and_forensics_have_the_names_the_guard_reads():
    """``_machine_held`` reads two private names by attribute; a rename must fail here, not turn the tick into a latch for good."""
    from src.monitoring import forensics
    from src.scheduler import runner

    assert isinstance(forensics._SHUTDOWN_BEGUN, bool)
    assert "_scheduler" in vars(runner)
    from src.backup import restore_claim, restore_marker

    assert isinstance(restore_marker._DEPTH, int) and "_HELD" in vars(restore_claim)
    assert runner.get_scheduler() is runner._scheduler


def test_a_hold_that_cannot_be_read_counts_as_held(monkeypatch):
    with monkeypatch.context() as m:
        _app(m, sched=_Sched())

        def _broken():
            raise RuntimeError("unreadable")

        sys.modules["src.scheduler.runner"].exclusive_window_open = _broken
        assert memguard._machine_held() is True


def test_a_feeder_with_empty_readings_does_not_silence_the_tick(no_runner):
    g, _, _ = _guard(lambda: dict(LOW))
    g.observe(rss_mb=None, mem_avail_mb=None, mem_total_mb=None)  # a sampler that could read nothing
    assert g.tick() is False  # the tick still feeds
    assert g.state()["feeds"] == {"sampler": 0, "tick": 1}


def test_a_reset_starts_the_ticks_own_state_again(monkeypatch):
    held = {"v": True}
    monkeypatch.setattr(memguard, "_machine_held", lambda: held["v"])
    g, released, _ = _guard(lambda: dict(LOW))
    for _ in range(3):
        g.tick()
    assert g.engaged and g._release_owed == 1
    g.observe(**LOW)
    assert g.tick() is None  # inside the sampler's quiet time
    g.reset(reason="test")
    assert g._release_owed is None and g._fed_other_mono is None
    assert g.state()["feeds"] == {"sampler": 0, "tick": 0}
    held["v"] = False
    assert g.tick() is False  # no quiet time left over from before the reset
    assert released == []  # and no ladder for the engagement the reset ended


def test_a_hold_that_begins_during_the_reading_is_honoured(monkeypatch):
    held = {"v": False}
    starts = {"on": False}
    monkeypatch.setattr(memguard, "_machine_held", lambda: held["v"])

    def _reading():
        if starts["on"]:
            held["v"] = True  # a restore starts while the tick reads
        return dict(LOW)

    # The trip itself: the ladder is not started beside the restore that began during the reading.
    g, released, _ = _guard(_reading, trip_after=1)
    starts["on"] = True
    assert g.tick() is True
    assert released == [] and g._release_thread is None and g._release_owed == 1

    # An engaged guard: the sample read while the restore began does not enter the stall window.
    held["v"], starts["on"] = False, False
    g2, _, stopped = _guard(_reading, trip_after=1)
    g2.tick()
    g2.tick()
    _join_release(g2)
    before = len(g2._stall)
    assert before == 1
    starts["on"] = True
    g2.tick()
    assert len(g2._stall) == before and stopped == []


def test_a_disabled_guard_is_not_read_by_the_tick(monkeypatch, no_runner):
    reads = []
    g, _, _ = _guard(lambda: reads.append(1) or dict(LOW))
    monkeypatch.setenv("OO_MEM_GUARD", "0")
    assert g.tick() is None and reads == []
