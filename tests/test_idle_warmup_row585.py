"""Row 585: the warm-up after start-up stops for good on every condition Plan named, pauses for the operator, writes
nothing, and its poll allowlist names only what the page really polls.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import event

from src.api import idle_warmup as W

_STATIC = Path(__file__).resolve().parents[1] / "src" / "static"


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    W._STOP.clear()
    W._STOP_REASON[0] = None
    monkeypatch.setattr(W, "STEPS", ())
    yield
    W._STOP.clear()
    W._STOP_REASON[0] = None


def _run(clock=None, *, requests=lambda: 0, writers=lambda: False, stopping=lambda: None, **kw):
    clock = clock or _Clock()
    return W._Run(requests=requests, writers=writers, stopping=stopping, clock=clock, sleep=clock.sleep, **kw), clock


def _steps(*fns):
    return tuple((f"s{i}", fn) for i, fn in enumerate(fns))


# ----------------------------------------------------------------------------------------------- the stops, each for good
def test_a_lock_stops_it_for_good(monkeypatch):
    from src.database import connect

    gen = [connect.key_generation()]
    monkeypatch.setattr(connect, "key_generation", lambda: gen[0])
    run, _ = _run()
    done = []

    def s0(r):
        done.append(0)
        gen[0] += 1  # the store is locked (or re-keyed) during the first step

    monkeypatch.setattr(W, "STEPS", _steps(s0, lambda r: done.append(1)))
    assert W.run_warmup(run)["stopped_by"] == "lock"
    assert done == [0]


def test_an_erase_stops_it_for_good(monkeypatch):
    from src import paths

    monkeypatch.setattr(W, "STEPS", _steps(lambda r: monkeypatch.setattr(paths, "_ERASED", ("/x",)), lambda r: None))
    run, _ = _run()
    rec = W.run_warmup(run)
    assert rec["stopped_by"] == "erase" and list(rec["steps"]) == ["s0"]


def test_a_shutdown_stops_it_for_good(monkeypatch):
    from src.jobs import background

    n = [background.stop_all_count()]
    monkeypatch.setattr(background, "stop_all_count", lambda: n[0])
    monkeypatch.setattr(W, "STEPS", _steps(lambda r: n.__setitem__(0, n[0] + 1), lambda r: None))
    run, _ = _run()
    assert W.run_warmup(run)["stopped_by"] == "shutdown"


def test_stop_called_by_the_app_ends_it_and_any_later_one(monkeypatch):
    monkeypatch.setattr(W, "STEPS", _steps(lambda r: W.stop("shutdown"), lambda r: None))
    run, _ = _run()
    assert W.run_warmup(run)["stopped_by"] == "shutdown"
    assert W.start_after_boot() is False


@pytest.mark.parametrize("job", ["an import", "a re-index drain", "a restore", "a backup"])
def test_an_import_drain_restore_or_backup_starting_stops_it_for_good(monkeypatch, job):
    started = [False]
    monkeypatch.setattr(W, "STEPS", _steps(lambda r: started.__setitem__(0, True), lambda r: None))
    run, _ = _run(stopping=lambda: "job" if started[0] else None)
    rec = W.run_warmup(run)
    assert rec["stopped_by"] == "job" and list(rec["steps"]) == ["s0"]


def test_the_real_job_probe_names_each_kind(monkeypatch):
    """The probe itself: each of the four kinds (and an unreadable state) is read as a reason to stop."""
    from src.api import backup_v2
    from src.jobs import background

    monkeypatch.setattr(background, "get_job", lambda kind: None)
    for busy in (["an import"], ["a restore"], ["a backup"], ["a backup, restore or snapshot"]):
        monkeypatch.setattr(backup_v2, "_safety_copy_busy", lambda b=busy: b)
        assert W._stopping_job() == "job"
    monkeypatch.setattr(backup_v2, "_safety_copy_busy", lambda: [])
    assert W._stopping_job() is None

    class _Drain:
        def _alive(self):
            return True

    monkeypatch.setattr(background, "get_job", lambda kind: _Drain() if kind == "reindex-resume" else None)
    assert W._stopping_job() == "job"

    def _boom():
        raise RuntimeError("unreadable")

    monkeypatch.setattr(backup_v2, "_safety_copy_busy", _boom)
    assert W._stopping_job() == "unreadable"


def test_the_budget_counts_active_time_only():
    clock = _Clock()
    calls = []

    def slow(r):
        calls.append(1)
        clock.t += 12.0  # 12 s of work

    busy = iter([1] * 300 + [0] * 10_000)  # 30 s of the operator's requests first: waited, not spent
    run, _ = _run(clock, requests=lambda: next(busy), budget_s=20.0)
    W.STEPS = _steps(slow, slow, slow)
    rec = W.run_warmup(run)
    assert rec["stopped_by"] == "budget"
    assert len(calls) == 2  # 12 s + 12 s spent: the third step never starts
    assert rec["waited_s"] >= 30.0 and rec["active_s"] == 24.0


def test_the_wall_clock_cap_ends_a_warm_up_that_never_gets_a_quiet_moment():
    run, clock = _run(requests=lambda: 1, wall_s=600.0)
    W.STEPS = _steps(lambda r: None)
    rec = W.run_warmup(run)
    assert rec["stopped_by"] == "wall-clock" and rec["steps"] == {} and clock.t >= 600.0


# ----------------------------------------------------------------------------------------------- the pauses
def test_it_waits_two_quiet_seconds_and_pauses_while_a_writer_job_runs():
    states = iter([True] * 50 + [False] * 10_000)
    seen = []
    run, clock = _run(writers=lambda: next(states))
    W.STEPS = _steps(lambda r: seen.append(clock.t))
    assert W.run_warmup(run)["stopped_by"] == "done"
    assert seen and seen[0] >= 5.0 + W.QUIET_S - 1e-9


def test_the_quiet_carries_over_between_steps_and_a_request_restarts_it():
    """Two quiet seconds once, not before every step (the healed-store run paid 6 s idle for three steps); after an
    interruption the warm-up waits for a fresh quiet spell."""
    run, _ = _run()
    W.STEPS = _steps(lambda r: None, lambda r: None, lambda r: None)
    rec = W.run_warmup(run)
    assert rec["stopped_by"] == "done" and abs(rec["waited_s"] - W.QUIET_S) < 0.2, rec

    busy, tries = [0], []

    def s1(r):
        tries.append(1)
        if len(tries) == 1:
            busy[0] = 1
            try:
                r.between()
            finally:
                busy[0] = 0

    run, _ = _run(requests=lambda: busy[0])
    W.STEPS = _steps(lambda r: None, s1)
    rec = W.run_warmup(run)
    assert rec["retries"] == 1 and abs(rec["waited_s"] - 2 * W.QUIET_S) < 0.2, rec


def test_a_request_during_a_step_interrupts_it_and_it_runs_again_later():
    tries = []
    busy = [0]

    def step(r):
        tries.append(1)
        if len(tries) == 1:
            busy[0] = 1  # the operator clicks
            try:
                r.between()  # the step's next look: interrupted
            finally:
                busy[0] = 0  # the click's request ends; the warm-up may resume once it has been quiet

    run, _ = _run(requests=lambda: busy[0])
    W.STEPS = _steps(step)
    rec = W.run_warmup(run)
    assert rec["stopped_by"] == "done" and rec["retries"] == 1 and len(tries) == 2


def test_a_running_statement_is_interrupted_by_a_request(monkeypatch):
    """The corpus total is one statement; a request arriving while it runs stops it (sqlite's progress handler)."""
    from sqlalchemy import text

    from src.analytics import pmi_total

    def endless(session, start=None, end=None):
        return session.execute(text(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 50000000) SELECT count(*) FROM n"
        )).scalar()

    monkeypatch.setattr(pmi_total, "corpus_article_total", endless)
    monkeypatch.setattr(W, "_CHECK_EVERY_S", 0.0)
    calls = [0]

    def requests():
        calls[0] += 1
        return 1 if calls[0] > 3 else 0  # quiet when the step starts, then a request arrives

    run = W._Run(requests=requests, writers=lambda: False, stopping=lambda: None)
    with pytest.raises(W._Interrupted):
        W._corpus_total(run)


def test_a_running_statement_is_stopped_by_a_stop_condition(monkeypatch):
    from sqlalchemy import text

    from src.analytics import pmi_total

    monkeypatch.setattr(pmi_total, "corpus_article_total", lambda s, start=None, end=None: s.execute(text(
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 50000000) SELECT count(*) FROM n"
    )).scalar())
    monkeypatch.setattr(W, "_CHECK_EVERY_S", 0.0)
    n = [0]

    def stopping():
        n[0] += 1
        return "job" if n[0] > 2 else None

    run = W._Run(requests=lambda: 0, writers=lambda: False, stopping=stopping)
    with pytest.raises(W._Stop) as e:
        W._corpus_total(run)
    assert e.value.reason == "job"


# ----------------------------------------------------------------------------------------------- what it reads and writes
def test_the_real_steps_write_nothing():
    from src.database.derived_views import ensure_derived_views
    from src.database.models import Base
    from src.database.session import engine

    Base.metadata.create_all(engine)  # the store as the app opens it, made before the listener watches
    ensure_derived_views(engine)
    seen: list[str] = []

    def _b(conn, cur, st, params, ctx, many):  # noqa: ANN001
        seen.append(st)

    event.listen(engine, "before_cursor_execute", _b)
    try:
        run = W._Run(requests=lambda: 0, writers=lambda: False, stopping=lambda: None)
        for _name, fn in (("connections", W._connections), ("files", W._files), ("corpus-total", W._corpus_total)):
            fn(run)
    finally:
        event.remove(engine, "before_cursor_execute", _b)
    writes = [s for s in seen if re.match(r"\s*(INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)\b", s, re.I)]
    assert not writes, writes
    assert any("keyword_mentions_all" in s for s in seen), seen  # the corpus total really ran its statement


def test_the_record_is_counts_and_names_only():
    run, _ = _run()
    W.STEPS = _steps(lambda r: None)
    rec = W.run_warmup(run)
    assert set(rec) == {"steps", "active_s", "waited_s", "retries", "stopped_by"}
    assert all(isinstance(v, int) for v in rec["steps"].values())


def test_off_switch_and_headless_runs():
    import os

    old = dict(os.environ)
    try:
        os.environ["OO_NO_SCHEDULER"] = "0"
        os.environ["OO_WARMUP"] = "0"
        assert W.enabled() is False
        os.environ["OO_WARMUP"] = "1"
        assert W.enabled() is True
        os.environ["OO_NO_SCHEDULER"] = "1"
        assert W.enabled() is False
    finally:
        os.environ.clear()
        os.environ.update(old)


def test_no_lemma_dictionary_is_loaded():
    """Plan's ruling: about 580 MB for a view the operator may never open. The steps never reach the lemmatiser."""
    src = (Path(W.__file__)).read_text(encoding="utf-8")
    code = src.split('"""', 2)[2]  # past the module docstring, which names the exclusion
    assert "lemma" not in code.lower()


# ----------------------------------------------------------------------------------------------- the poll allowlist
def _polled_paths() -> set[str]:
    """Every /api path the page's own timers call: setInterval bodies, and the functions they name."""
    out: set[str] = set()
    for js in _STATIC.rglob("*.js"):
        if "vendor" in js.parts:
            continue
        out |= set(re.findall(r'"(/api/[a-z0-9/_-]+)', js.read_text(encoding="utf-8")))
    return out


def test_every_allowlisted_poll_is_a_real_get_route_the_page_calls():
    import ast

    src = Path(__file__).resolve().parents[1] / "src"
    routes: set[str] = set()
    for py in (src / "api").rglob("*.py"):
        text_ = py.read_text(encoding="utf-8")
        prefix = re.search(r'APIRouter\(prefix="([^"]+)"', text_)
        pre = prefix.group(1) if prefix else ""
        for node in ast.walk(ast.parse(text_)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for d in node.decorator_list:
                    if (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "get"
                            and d.args and isinstance(d.args[0], ast.Constant)):
                        base = pre if isinstance(d.func.value, ast.Name) and d.func.value.id == "router" else ""
                        routes.add(base + d.args[0].value)
    polled = _polled_paths()
    for method, path in W.POLL_ROUTES:
        assert method == "GET"
        assert path in routes, f"{path} is not a GET route"
        assert path in polled, f"{path} is not called by the page"


def test_the_allowlist_is_exactly_the_reviewed_set():
    """A route added here is a decision (a request that does not pause the warm-up): this list changes on purpose."""
    assert {p for _m, p in W.POLL_ROUTES} == {
        "/api/health", "/api/llm/health", "/api/system/egress-window", "/api/system/network", "/api/system/vitals",
        "/api/system/lock-state", "/api/system/startup-status", "/api/system/unlock-progress",
        "/api/system/data-volume", "/api/scheduler/activity", "/api/scheduler/status",
    }


def test_a_poll_does_not_count_as_the_operator_and_a_click_does(monkeypatch):
    from src.monitoring import latency

    monkeypatch.setattr(latency, "_INFLIGHT", {})
    latency._INFLIGHT[1] = {"route": "x", "started": 0, "scope": {"path": "/api/system/network", "method": "GET"}, "method": "GET"}
    latency._INFLIGHT[2] = {"route": "x", "started": 0, "scope": {"path": "/static/app.css", "method": "GET"}, "method": "GET"}
    assert W.user_requests_in_flight() == 0
    latency._INFLIGHT[3] = {"route": "x", "started": 0, "scope": {"path": "/api/search/omni", "method": "GET"}, "method": "GET"}
    assert W.user_requests_in_flight() == 1
    latency._INFLIGHT[4] = {"route": "x", "started": 0, "scope": {"path": "/api/system/network", "method": "POST"}, "method": "POST"}
    assert W.user_requests_in_flight() == 2  # the airplane toggle is the operator, not a poll


# --------------------------------------------------------------------------------------------------------------------------
# Two security reads of #2550: a pool disposal (lock, re-key, erase, shutdown) while the warm-up held the pool's base
# connections left them OPEN, keyed, in the replaced pool, since ``Engine.dispose()`` cannot close a checked-out one.
# --------------------------------------------------------------------------------------------------------------------------


def _still_open(raws) -> int:
    n = 0
    for r in raws:
        try:
            r.execute("select 1")
            n += 1
        except Exception:  # noqa: BLE001 - closed is the answer we want
            pass
    return n


def test_a_lock_while_the_warmup_holds_connections_leaves_none_open(monkeypatch):
    import threading

    from src.database import connect, session
    from src.database.models import Base

    Base.metadata.create_all(session.engine)
    eng = session.engine
    real_connect = eng.connect
    raws, n = [], [0]

    def connect_then_lock():
        c = real_connect()
        raws.append(c.connection.driver_connection)
        n[0] += 1
        if n[0] == 2:  # the lock path runs, on another thread, while the warm-up holds two connections

            def lock():
                connect.set_passphrase(connect.get_passphrase())  # the key generation moves, as on a lock or a re-key
                session.dispose_engine()

            t = threading.Thread(target=lock)
            t.start()
            t.join()
        return c

    monkeypatch.setattr(eng, "connect", connect_then_lock)
    monkeypatch.setattr(W, "STEPS", (("connections", W._connections),))
    rec = W.run_warmup(W._Run(requests=lambda: 0, writers=lambda: False, stopping=lambda: None))
    assert rec["stopped_by"] == "lock"
    assert len(raws) == 2 and _still_open(raws) == 0


def test_an_erase_mid_open_leaves_no_warmup_connection_open(monkeypatch):
    from src import paths
    from src.database import session
    from src.database.session import engine

    engine.dispose()
    calls = [0]
    real_connect = type(engine).connect
    raws = []

    def connect(self):
        c = real_connect(self)  # this open was already under way when the erase began
        raws.append(c.connection.driver_connection)
        calls[0] += 1
        if calls[0] == 2:
            monkeypatch.setattr(paths, "_ERASED", ("/erased",))  # the erase's latch
            session.dispose_engine()  # the erase's own pool disposal
        return c

    monkeypatch.setattr(type(engine), "connect", connect)
    monkeypatch.setattr(engine.pool, "size", lambda: 4)
    W._RUNNING[0] += 1  # as inside run_warmup
    try:
        run = W._Run(requests=lambda: 0, writers=lambda: False, stopping=lambda: None)
        with pytest.raises(W._Stop) as e:
            W._connections(run)
    finally:
        W._RUNNING[0] -= 1
    assert e.value.reason == "erase"
    assert len(raws) == 2 and _still_open(raws) == 0


def test_a_disposal_with_no_warmup_running_stops_nothing():
    assert W._RUNNING[0] == 0
    assert W.release_for_disposal() is False
    assert not W._STOP.is_set()  # a warm-up that starts after this disposal still runs


def test_a_disposal_waits_for_the_running_warmup_thread_to_give_back(monkeypatch):
    import threading

    entered, done = threading.Event(), threading.Event()

    def step(run):
        entered.set()
        while not W._STOP.is_set():
            W.time.sleep(0.01)
        done.set()
        run.check()

    monkeypatch.setattr(W, "STEPS", (("s", step),))
    monkeypatch.setattr(W, "enabled", lambda: True)
    monkeypatch.setattr("src.api.boot_sequence.set_step_state", lambda *a, **k: None)
    monkeypatch.setattr("src.api.boot_sequence.note_detail", lambda *a, **k: None)
    assert W.start_after_boot()
    assert entered.wait(5)
    assert W.release_for_disposal(wait_s=5) is True
    assert done.is_set() and not W._THREAD[0].is_alive()  # it had given back before the disposal went on


def test_dispose_engine_asks_the_warmup_first():
    import inspect

    from src.database import session

    src = inspect.getsource(session.dispose_engine)
    assert src.index("release_for_disposal()") < src.index("engine.dispose()")


def test_when_the_wait_runs_out_the_disposal_counts_the_held_connection_and_it_closes_on_return(monkeypatch):
    """Plan's question: a warm-up blocked in a slow keyed open past the wait. The disposal does not hang; it reports the
    connection the warm-up still holds (the count an erase turns into ``own_connections_open``), and that connection, and the
    one the slow open returns, are closed the moment the warm-up gives them back, never pooled."""
    import threading

    from src.database import session
    from src.database.models import Base

    Base.metadata.create_all(session.engine)
    eng = session.engine
    real_connect = eng.connect
    raws, calls = [], [0]
    slow, release = threading.Event(), threading.Event()

    def connect():
        calls[0] += 1
        if calls[0] == 2:  # the second open is the slow one: it outlasts the disposal's wait
            slow.set()
            assert release.wait(10)
        c = real_connect()
        raws.append(c.connection.driver_connection)
        return c

    monkeypatch.setattr(eng, "connect", connect)
    monkeypatch.setattr(eng.pool, "size", lambda: 2)
    monkeypatch.setattr(W, "STEPS", (("connections", W._connections),))
    monkeypatch.setattr(W, "RELEASE_WAIT_S", 0.2)
    monkeypatch.setattr(W, "enabled", lambda: True)
    monkeypatch.setattr("src.api.boot_sequence.set_step_state", lambda *a, **k: None)
    monkeypatch.setattr("src.api.boot_sequence.note_detail", lambda *a, **k: None)
    session.dispose_engine()
    monkeypatch.setattr(session, "_LEFT_BEHIND", 0)  # this test's own count only, not what earlier tests' disposals left
    assert W.start_after_boot()
    assert slow.wait(5)
    seen = session.dispose_engine()  # the lock or erase: waits 0.2 s, then goes on
    assert seen.get("checked_out") == 1  # the held connection is reported, so the erase says the store may still be open
    assert W._THREAD[0].is_alive()
    release.set()
    W._THREAD[0].join(5)
    assert not W._THREAD[0].is_alive()
    assert len(raws) == 2 and _still_open(raws) == 0  # both closed on return, neither pooled


def test_a_panic_wipe_and_a_second_disposal_never_wait_for_the_warmup(monkeypatch):
    """A panic wipe joins no thread (src/safety/panic.py), and a second disposal in the same operation (encrypt disposes two or
    three times) does not wait again: the invalidation on give-back holds alone."""
    import threading

    from src.api import safety

    started, release = threading.Event(), threading.Event()

    def step(run):
        started.set()
        assert release.wait(10)
        run.check()

    monkeypatch.setattr(W, "STEPS", (("s", step),))
    monkeypatch.setattr(W, "enabled", lambda: True)
    monkeypatch.setattr("src.api.boot_sequence.set_step_state", lambda *a, **k: None)
    monkeypatch.setattr("src.api.boot_sequence.note_detail", lambda *a, **k: None)
    assert W.start_after_boot()
    assert started.wait(5)
    safety._PANIC_RUNNING.set()
    try:
        t0 = W.time.monotonic()
        assert W.release_for_disposal(wait_s=5) is True
        assert W.time.monotonic() - t0 < 1.0  # told to stop, never waited for
    finally:
        safety._PANIC_RUNNING.clear()
    t0 = W.time.monotonic()
    assert W.release_for_disposal(wait_s=5) is True  # already told: a second disposal does not wait either
    assert W.time.monotonic() - t0 < 1.0
    release.set()
    W._THREAD[0].join(5)
    assert not W._THREAD[0].is_alive()


def test_a_disposal_before_the_run_begins_still_stops_it(monkeypatch):
    """Counted before its thread starts: a shutdown's disposal that lands before ``run_warmup`` is entered still stops it."""
    import threading

    gate, details = threading.Event(), []

    def set_state(name, state, **k):
        if state == "running":
            assert gate.wait(10)  # the gap between the thread starting and the run beginning

    monkeypatch.setattr(W, "STEPS", (("s", lambda run: None),))
    monkeypatch.setattr(W, "enabled", lambda: True)
    monkeypatch.setattr("src.api.boot_sequence.set_step_state", set_state)
    monkeypatch.setattr("src.api.boot_sequence.note_detail", lambda name, d: details.append(d))
    assert W.start_after_boot()
    assert W.release_for_disposal(wait_s=0) is True
    gate.set()
    W._THREAD[0].join(5)
    assert details and details[0]["stopped_by"] == "disposed" and details[0]["steps"] == {}
    assert W._RUNNING[0] == 0


def test_a_disposal_inside_the_library_swap_window_does_not_wait(monkeypatch):
    """A disposal made while this thread holds the swap window exclusively (merge, repair) would wait for an open that waits
    for that window: it is told to stop and not waited for."""
    import threading

    from src.database import library_generation

    started, release = threading.Event(), threading.Event()

    def step(run):
        started.set()
        assert release.wait(10)
        run.check()

    monkeypatch.setattr(W, "STEPS", (("s", step),))
    monkeypatch.setattr(W, "enabled", lambda: True)
    monkeypatch.setattr("src.api.boot_sequence.set_step_state", lambda *a, **k: None)
    monkeypatch.setattr("src.api.boot_sequence.note_detail", lambda *a, **k: None)
    monkeypatch.setattr(library_generation._LOCK, "held_here", lambda: True)
    assert W.start_after_boot()
    assert started.wait(5)
    t0 = W.time.monotonic()
    assert W.release_for_disposal(wait_s=5) is True
    assert W.time.monotonic() - t0 < 1.0
    release.set()
    W._THREAD[0].join(5)


class _StoppedClock:
    """``time`` as the warm-up module sees it, its ``monotonic`` standing still and counting how often it is read. The
    statement's progress callback reads it once each time it found no latch (and never when it found one), so the count is
    the number of callbacks that let the statement go on; and with no time passing the quarter-second look is never due."""

    def __init__(self) -> None:
        import time as _real

        self._real, self.reads, self.stopped = _real, 0, True

    def monotonic(self) -> float:
        self.reads += 1
        return -1e9 if self.stopped else self._real.monotonic()  # far in the past: once the clock runs again the next look is due at once, also on a machine just started

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_a_panic_latch_gets_the_running_statement_s_connection_back_within_milliseconds(monkeypatch):
    """Plan's panic question: a panic latches the erase at its first step and disposes the pool only after its erase, and a
    plaintext body is rewritten only when no connection of this process is still open. So the warm-up's one long statement
    (the corpus total, seconds on a large store) must give its connection back long before that disposal: it looks at the
    latch on every progress callback, not at the next quarter-second check.

    Row 766: proved by ORDER, with no wall-clock bound (the old one, 20 ms, was met in 0.6 to 0.8 ms here and missed on a
    loaded macOS runner at 20.04 and 22.5 ms). The module's clock stands still, so the quarter-second look can never be
    what stops the statement; the latch is set once the statement is provably running (callbacks counted); and the statement
    ends at the very next callback: at most one more passes, the one already past its latch read when the latch was set."""
    import threading
    import time as _t

    from sqlalchemy import text

    from src import paths
    from src.database import session

    running, out = threading.Event(), {}

    def slow_total(s):
        running.set()
        s.execute(text("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 500000000) SELECT count(*) FROM c"))

    clock = _StoppedClock()
    monkeypatch.setattr(W, "time", clock)  # the module's own name only, never the process's clock
    monkeypatch.setattr("src.analytics.pmi_total.corpus_article_total", slow_total)
    monkeypatch.setattr(W, "STEPS", (("corpus-total", W._corpus_total),))
    base = session.engine.pool.checkedout()

    def body():
        out["rec"] = W.run_warmup(W._Run(requests=lambda: 0, writers=lambda: False, stopping=lambda: None, quiet_s=0.0))

    th = threading.Thread(target=body)
    th.start()
    try:
        assert running.wait(10)
        end = _t.monotonic() + 30
        while clock.reads < 20 and _t.monotonic() < end:  # 1 read before the statement, then one per callback that let it go on
            _t.sleep(0.001)
        assert clock.reads >= 20, "the statement never got to its progress callbacks"
        assert th.is_alive(), "the statement is still running: nothing has stopped it yet"
        before = clock.reads
        monkeypatch.setattr(paths, "_ERASED", ("/erased",))  # the panic's first step
        th.join(30)
        ended, after = not th.is_alive(), clock.reads
    finally:
        clock.stopped = False  # a statement the latch did not stop is stopped by the quarter-second look, so no thread is left
        th.join(30)
    assert ended, "the latch alone must end the statement: with the clock stopped, no quarter-second look ever comes"
    assert after - before <= 1, (before, after)  # ended at the next callback; at most the one already past its latch read
    assert out["rec"]["stopped_by"] == "erase"
    assert session.engine.pool.checkedout() == base  # given back (and invalidated), not still checked out
