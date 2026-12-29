"""Row 1329 (audit A9-2): a KILLED server takes its re-index and import-analysis worker processes with it.

Row 1067 covers an orderly shutdown. Nothing runs on a SIGKILL (the kernel's out-of-memory killer), and the pool's workers wait on
queues whose ends they all hold, so they stayed for good: about 2.1 GiB per kill, and another set at each restart that resumed the
work. Each test starts a stand-in server (a child process with the app's own pools), kills it and looks for what is left.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import ast
import collections
import contextlib
import itertools
import json
import multiprocessing
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from src.analytics import reindex_parallel as R
from src.monitoring import parent_watch

ROOT = Path(__file__).resolve().parents[1]
_METHODS = [m for m in ("forkserver", "spawn") if m in multiprocessing.get_all_start_methods()]
_LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the kernel's signal on the parent's pipe is Linux's")


# Run in the workers, so it is an importable name of this module.
def hold_the_interpreter_lock() -> None:
    """One C loop that never comes back and never looks at a signal: it keeps the lock, so nothing of the worker's Python runs again."""
    print("STUCK\n", end="", flush=True)  # one write: the server prints to the same pipe
    collections.deque(itertools.repeat(0), maxlen=0)


_HEAD = """
import json, multiprocessing, sys, threading, time
from concurrent.futures import ProcessPoolExecutor
from src.analytics import reindex_parallel as rp
from src.analytics.extract import get_extractor
from tests import test_workers_end_with_the_app_row1329 as T

METHOD = sys.argv[1]
rp._POOL_CTX, rp._POOL_CTX_RESOLVED = multiprocessing.get_context(METHOD), True
TASKS = [(i, "The council of Geneva met on 3 May 2026 to vote the budget. " * 4, "Budget", "en", "en") for i in range(1, 33)]

def report(pool):
    print("PIDS " + json.dumps(sorted(pool._processes)) + "\\n", end="", flush=True)
"""
# The kept pool of a re-index (Settings) and of an import's analysis: a finished window, its workers waiting for the next one.
_KEPT = _HEAD + """
kept = rp.DrainPool()
stats = {}
rp.precompute_batch(TASKS, extractor=get_extractor("baseline"), workers=2, stats=stats, drain_pool=kept)
assert stats["by_path"] == {"pool": 1}, stats
report(kept._pool)
time.sleep(120)
"""
# A pool built for one window, killed while that window runs.
_ONE_WINDOW = _HEAD + """
threading.Thread(target=rp.precompute_batch, args=([(t[0], t[1] * 1500, *t[2:]) for t in TASKS],),
                 kwargs={"extractor": get_extractor("baseline"), "workers": 2}, daemon=True).start()
while not (rp._LIVE_POOLS and len(next(iter(rp._LIVE_POOLS))._processes or ()) == 2):
    time.sleep(0.02)
report(next(iter(rp._LIVE_POOLS)))
time.sleep(120)
"""
# A worker whose FIRST task never comes back (a resumed job hands the same bad article to a fresh worker).
_BUSY = _HEAD + """
pool = ProcessPoolExecutor(max_workers=1, mp_context=rp._POOL_CTX, initializer=rp._worker_init, initargs=("baseline", None))
stuck = pool.submit(T.hold_the_interpreter_lock)
report(pool)
time.sleep(120)
"""
# One worker dead and one that outlives SIGTERM (forked from the server, it would inherit the server's own handler).
_STUBBORN = _HEAD + """
import os, signal
pool = ProcessPoolExecutor(max_workers=2, mp_context=rp._POOL_CTX, initializer=signal.signal, initargs=(signal.SIGTERM, signal.SIG_IGN))
for _ in range(2):
    pool.submit(time.sleep, 60)
time.sleep(1)
workers = list(pool._processes.values())
rp._register_pool(pool)
workers[0].kill()
time.sleep(1)  # the pool's manager thread has seen it and is joining the other
rp.terminate_live_pools()
for w in workers:
    w.join(10)
print("LEFT " + json.dumps([w.is_alive() for w in workers]) + "\\n", end="", flush=True)
os._exit(0)
"""


def _start(script: str, method: str) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONUNBUFFERED": "1", "OO_REINDEX_WORKERS": "2"}
    return subprocess.Popen([sys.executable, "-c", script, method], cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True)


def _kill_all(proc: subprocess.Popen) -> None:
    """The stand-in server and everything it started: a worker left alive would hold the pipe this test reads, and keep it waiting."""
    try:
        family = psutil.Process(proc.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        family = []
    proc.kill()
    for p in family:
        with contextlib.suppress(psutil.NoSuchProcess):
            p.kill()


def _lines(proc: subprocess.Popen, starts: tuple[str, ...], *, wait_s: float = 120) -> dict[str, str]:
    """The first output line for each of ``starts``, in whichever order they come (a worker and its server write to one pipe).
    A child that hangs is killed, which ends the read."""
    assert proc.stdout is not None
    got: dict[str, str] = {}
    guard = threading.Timer(wait_s, _kill_all, (proc,))
    guard.start()
    try:
        for ln in proc.stdout:
            got.update({s: ln for s in starts if ln.startswith(s) and s not in got})
            if len(got) == len(starts):
                break
        return got
    finally:
        guard.cancel()


def _left(family: list[psutil.Process]) -> list[int]:
    out = []
    for p in family:
        try:
            if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                out.append(p.pid)
        except psutil.NoSuchProcess:
            pass
    return out


def _kill_and_look(proc: subprocess.Popen, workers: int, *, stuck: bool = False) -> None:
    """Kill the stand-in server; every process it had started, the forkserver and the resource tracker included, must end."""
    family: list[psutil.Process] = []
    try:
        starts = ("PIDS ", "STUCK") if stuck else ("PIDS ",)
        got = _lines(proc, starts)
        assert set(got) == set(starts), "the stand-in server ended before it had a pool"
        pids = json.loads(got["PIDS "][5:])
        assert len(pids) == workers
        if stuck:
            time.sleep(0.5)  # from the line to well inside the expression
        family = psutil.Process(proc.pid).children(recursive=True)
        assert set(pids) <= {p.pid for p in family}
        proc.kill()
        proc.wait(30)
        deadline = time.monotonic() + 30
        while _left(family) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _left(family) == [], "processes of the killed server are still running"
    finally:
        proc.kill()
        for p in family:
            with contextlib.suppress(psutil.NoSuchProcess):  # row 1692: it can end between a look and the kill, which is what is wanted
                p.kill()
        proc.communicate()


@pytest.mark.parametrize("method", [*_METHODS, *(["fork"] if sys.platform.startswith("linux") else [])])
def test_the_kept_pools_idle_workers_end_when_the_server_is_killed(method):
    """MUTATION TARGET: ``end_with_parent()`` taken out of ``_worker_init``."""
    _kill_and_look(_start(_KEPT, method), 2)


@pytest.mark.parametrize("method", _METHODS)
def test_a_window_in_flight_ends_when_the_server_is_killed(method):
    _kill_and_look(_start(_ONE_WINDOW, method), 2)


@_LINUX
@pytest.mark.parametrize("method", [*_METHODS, "fork"])
def test_a_worker_stuck_in_one_regular_expression_ends_when_the_server_is_killed(method):
    """Its very first task: the watching thread cannot run while the expression holds the interpreter lock, so the kernel's signal
    must be ready before any task is. MUTATION TARGET: ``end_even_when_busy()`` taken out of ``_worker_init``."""
    _kill_and_look(_start(_BUSY, method), 1, stuck=True)


@pytest.mark.parametrize("method", _METHODS)
def test_a_watched_worker_goes_on_working_and_ends_normally_while_its_server_lives(method):
    """The watch must never end a healthy worker: it still answers, is the same process, and leaves with code 0."""
    from concurrent.futures import ProcessPoolExecutor

    pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context(method), initializer=R._worker_init,
                               initargs=("baseline", None))
    first = pool.submit(os.getpid).result(60)
    worker = pool._processes[first]
    for _ in range(5):
        time.sleep(0.2)
        assert pool.submit(os.getpid).result(60) == first
    pool.shutdown(wait=True)
    assert worker.exitcode == 0


def test_a_pool_given_up_on_leaves_no_worker_behind():
    """A window that broke or timed out abandons its pool. The executor forgets its processes at ``shutdown``, so they are listed
    before it. MUTATION TARGET: the list read after the shutdown (a wedged worker then stays for as long as the app runs)."""
    from concurrent.futures import ProcessPoolExecutor

    pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context(_METHODS[0]))
    pool.submit(os.getpid).result(60)
    wedged = pool.submit(time.sleep, 60)
    deadline = time.monotonic() + 60
    while not wedged.running() and time.monotonic() < deadline:  # handed to the worker, so no longer cancellable
        time.sleep(0.01)
    assert wedged.running()
    worker = next(iter(pool._processes.values()))
    R._abandon_pool(pool)
    worker.join(20)
    assert not worker.is_alive()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGTERM to outlive: terminate() ends the process there")
@pytest.mark.parametrize("method", [*_METHODS, *(["fork"] if sys.platform.startswith("linux") else [])])
def test_a_worker_that_outlives_sigterm_cannot_hold_up_the_shutdown(method):
    """The executor's own ``shutdown`` waits for a lock its manager thread holds while it joins that worker, so the workers are ended
    first. MUTATION TARGET: ``pool.shutdown`` called before them."""
    proc = _start(_STUBBORN, method)
    try:
        assert _lines(proc, ("LEFT ",), wait_s=40) == {"LEFT ": "LEFT [false, false]\n"}
    finally:
        _kill_all(proc)
        proc.communicate()


def large_result() -> bytes:
    return b"x" * 30_000_000


def test_a_pool_given_up_on_while_results_arrive_leaves_no_thread_waiting():
    """A worker ended in the middle of a result leaves half of one in the pipe. The pool's manager thread, joined at the interpreter's
    exit, must not wait for the rest. MUTATION TARGET: our own write end of the result pipe left open."""
    from concurrent.futures import ProcessPoolExecutor

    for _ in range(4):  # each try lands in a transfer about two times in three
        pool = ProcessPoolExecutor(max_workers=2, mp_context=multiprocessing.get_context(_METHODS[0]))
        pool.submit(large_result).result(60)
        for _ in range(40):
            pool.submit(large_result)
        time.sleep(0.2)
        manager = pool._executor_manager_thread
        R._abandon_pool(pool)
        manager.join(20)
        assert not manager.is_alive()


@pytest.mark.skipif(os.name != "nt", reason="only there does a worker get its end of the pipe as a copy made in this process")
def test_a_copy_of_the_pipe_left_in_this_process_keeps_no_thread_waiting(monkeypatch):
    """Row 1651, made certain: a copy of the write end stays here, as a worker ended before it took it over leaves it, and the manager thread starts to read once the
    workers are gone and nothing is left to read. MUTATION TARGET: the read that is not cancelled (it then waits for ever)."""
    import _winapi
    from concurrent.futures import ProcessPoolExecutor

    me = _winapi.GetCurrentProcess()
    pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context(_METHODS[0]))
    pool.submit(int).result(60)
    reader, (worker,) = pool._result_queue._reader, pool._processes.values()
    left = _winapi.DuplicateHandle(me, pool._result_queue._writer.fileno(), me, 0, False, _winapi.DUPLICATE_SAME_ACCESS)
    real, entered, reading = reader.recv, threading.Event(), threading.Event()

    def recv():
        entered.set()
        while worker.is_alive() or reader.poll():  # what the worker had begun goes with it
            if not worker.is_alive():
                with contextlib.suppress(Exception):
                    real()
            time.sleep(0.01)
        reading.set()
        return real()

    try:
        monkeypatch.setattr(reader, "recv", recv, raising=False)
        pool.submit(large_result)
        manager = pool._executor_manager_thread
        assert entered.wait(60), "a result is on its way"
        R._abandon_pool(pool)
        manager.join(20)
        assert reading.is_set()
        assert not manager.is_alive()
    finally:
        _winapi.CloseHandle(left)


@pytest.mark.skipif(os.name != "nt", reason="CancelIoEx")
@pytest.mark.parametrize("how", ["recv", "wait"])
def test_a_read_of_an_empty_pipe_is_cancelled(how):
    """Row 1651: the Windows call itself, with nothing else to wake the thread: the write end stays open and sends nothing."""
    from multiprocessing.connection import wait

    reader, writer = multiprocessing.Pipe(duplex=False)
    raised = []

    def read():
        try:
            if how == "wait":
                wait([reader])
            reader.recv()
        except Exception as exc:  # noqa: BLE001 - what the pool's own thread catches
            raised.append(exc)

    t = threading.Thread(target=read, daemon=True)
    t.start()
    try:
        time.sleep(0.2)
        assert t.is_alive() and R._until_it_ends(t, R._cancel_reads(reader)) and len(raised) == 1
    finally:
        writer.close()
        t.join(10)
        reader.close()


@pytest.mark.parametrize("starts_late", [False, True])
def test_a_read_is_cancelled_until_the_thread_ends(starts_late):
    """Row 1651, the part that runs anywhere: a cancel just before the read is started cancels nothing, so one is not enough."""
    reads, cancelled, first = threading.Event(), threading.Event(), threading.Event()

    def manager():
        if starts_late:
            first.wait(10)
        reads.set()
        cancelled.wait(10)

    def cancel():
        if reads.is_set():
            cancelled.set()
        first.set()

    t = threading.Thread(target=manager, daemon=True)
    t.start()
    assert R._until_it_ends(t, cancel) and cancelled.is_set() and not t.is_alive()


def test_a_thread_that_does_not_end_is_not_waited_for_without_end(monkeypatch):
    monkeypatch.setattr(R, "_END_WORKERS_S", 0.1)
    let_go = threading.Event()
    t = threading.Thread(target=let_go.wait, args=(30,), daemon=True)
    t.start()
    try:
        began = time.monotonic()
        assert R._until_it_ends(t, lambda: None) is False and time.monotonic() - began < 5
    finally:
        let_go.set()


def test_the_app_itself_is_never_watched():
    """The serial path runs in the server: there is no parent to watch, and nothing may end it."""
    before = {t.name for t in threading.enumerate()}
    assert parent_watch.end_with_parent() is False and parent_watch.end_even_when_busy() is False
    assert "oo-parent-watch" not in {t.name for t in threading.enumerate()} - before


def test_every_worker_pool_of_the_app_watches_its_server():
    """A pool added without the watch would bring the leftover processes back. ``_worker_init`` and ``end_with_parent`` have it."""
    seen = []
    for path in sorted((ROOT / "src").rglob("*.py")):
        text = path.read_text("utf-8")
        if "ProcessPoolExecutor" not in text and "multiprocessing" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Call):
                continue
            called = ast.unparse(node.func).rsplit(".", 1)[-1]
            if called in ("Process", "Pool") and "psutil" not in ast.unparse(node.func):
                raise AssertionError(f"{path.name}:{node.lineno}: a worker process started here needs end_with_parent() too")
            if called == "ProcessPoolExecutor":
                given = {k.arg: ast.unparse(k.value) for k in node.keywords}
                seen.append(given.get("initializer"))
    assert sorted(map(str, seen)) == ["_worker_init", "_worker_init", "end_with_parent"], seen
