"""
The controls a person presses in trouble never wait behind other requests (row 1337).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A plain ``def`` route runs on one of 40 threads that every request shares. With 40 slow reads under way, the airplane button, Stop, the power button and the emergency
wipe each waited for one of them to end: 25 to 73 seconds measured on a small library, during which the app could still fetch.

So those four routes are ``async``: what must happen at once (the kill switch's flag) is done on the event loop the moment the request has passed its checks, and what
takes time runs here, on threads no other route can take:

* :func:`in_order` -- one thread, for the network toggle and Stop: they start and stop the collector, so they run one after the other, in the order they arrived.
* :func:`at_once` -- a few threads, for what ends work under way. Nothing here waits for the collector.
* :func:`power_off` -- the power button's own.
* :func:`wipe` -- the emergency wipe's own, so nothing above can hold it up. A wipe still erasing when the app is closed is finished first (:func:`finish_wipes`).
* :func:`say_if_an_install_goes_on` -- the wait for a stopping AI install, which only the answer of an airplane press or a Stop is late for.

A job handed over always runs, also when the page that asked has gone: the wait is shielded, so a closed tab never takes an accepted wipe or Stop back.

Going ONLINE is only ever as new as its request: see ``src.ingest.arrival_epoch``.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import queue
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import Future

import anyio

_LOG = logging.getLogger(__name__)


class _Lane:
    """A few threads of its own, started with the first jobs. Daemon threads, because they wait for work for ever and must not keep the closed app alive; unlike the
    shared ones, Python does not wait for them at the end, so what must be finished then is waited for by name (:func:`finish_wipes`)."""

    def __init__(self, name: str, threads: int) -> None:
        self._name, self._want = name, threads
        self._jobs: queue.SimpleQueue[tuple[Future, Callable[[], object]]] = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._open: set[Future] = set()  # handed over, not answered

    def submit[T](self, fn: Callable[[], T]) -> Future[T]:
        """Hand ``fn`` over. RuntimeError when not even one thread can be started."""
        with self._lock:
            if len(self._threads) < self._want:  # one more with each of the first jobs, so each of those has a thread of its own
                thread = threading.Thread(target=self._work, name=f"{self._name}-{len(self._threads)}", daemon=True)
                try:
                    thread.start()
                    self._threads.append(thread)
                except RuntimeError:
                    if not self._threads:
                        raise  # with one or more running, the job waits for them instead
        done: Future[T] = Future()
        with self._lock:
            self._open.add(done)
        done.add_done_callback(self._answered)
        self._jobs.put((done, fn))
        return done

    def _answered(self, done: Future) -> None:
        with self._lock:
            self._open.discard(done)

    def busy(self) -> bool:
        with self._lock:
            return bool(self._open)

    def _work(self) -> None:
        while True:
            done, fn = self._jobs.get()
            try:
                done.set_result(fn())
            except BaseException as exc:  # noqa: BLE001 - the caller's to see, as from any thread
                done.set_exception(exc)
            del done, fn  # an idle thread keeps no answer alive


_IN_ORDER = _Lane("oo-control-order", 1)
#: Six: the end of what was under way for an airplane press, a Stop and a wipe (three: what the switch stops, the children, the children once more), and one to spare.
_AT_ONCE = _Lane("oo-control-now", 6)
_POWER = _Lane("oo-control-power", 1)
_ANSWER = _Lane("oo-control-answer", 4)
#: Two: a second press of the wipe, while one is stuck on a dead drive, always could run.
_WIPE = _Lane("oo-control-wipe", 2)


def _hand_over[T](lane: _Lane, fn: Callable[[], T]) -> Awaitable[T]:
    # the request's context goes with it, as it does for a plain ``def`` route (the arrival count, the route's name for the pool watch)
    context = contextvars.copy_context()

    def job() -> T:
        return context.run(fn)

    try:
        return asyncio.shield(asyncio.wrap_future(lane.submit(job)))
    except RuntimeError:
        _LOG.warning("no thread could be started for a control: it takes one of the shared ones")
        return asyncio.shield(asyncio.ensure_future(anyio.to_thread.run_sync(job)))


def in_order[T](fn: Callable[[], T]) -> Awaitable[T]:
    """Run ``fn`` after every earlier :func:`in_order` job. Handed over now; awaiting it waits for its answer."""
    return _hand_over(_IN_ORDER, fn)


def at_once[T](fn: Callable[[], T]) -> Awaitable[T]:
    """Run ``fn`` now, beside everything else."""
    return _hand_over(_AT_ONCE, fn)


def start(fn: Callable[[], object]) -> None:
    """:func:`at_once` from a thread, with nobody waiting for the answer. Never raises."""
    try:
        _AT_ONCE.submit(fn)
    except RuntimeError:
        fn()  # no thread could be started: here, then


def wipe[T](fn: Callable[[], T]) -> Awaitable[T]:
    """Run the emergency wipe."""
    return _hand_over(_WIPE, fn)


def power_off[T](fn: Callable[[], T]) -> Awaitable[T]:
    """Run the power button's work."""
    return _hand_over(_POWER, fn)


async def say_if_an_install_goes_on(out: dict, **also: object) -> dict:
    """Row 1026 (R1023): the answer that says "offline" waits, within a bound (20 s), until no AI install the app started is still downloading, and says so when one is
    (with ``also``). Its own lane: the wait never holds a later press. One can have been made meanwhile, so ``online`` is read again."""
    from src.ingest import kill_switch_active
    from src.llm.install_transport import offline_answer_wait

    if await _hand_over(_ANSWER, offline_answer_wait):
        out.update(also, ai_install_still_running=True)
    if "online" in out:
        out["online"] = not kill_switch_active()
    return out


def finish_wipes(say: Callable[[str], None]) -> None:
    """Called once the server has ended: let an emergency wipe that is still erasing finish, however long it takes, as it did when it ran on a shared thread. Another
    Ctrl-C ends the wait."""
    if not _WIPE.busy():
        return
    with contextlib.suppress(Exception):  # a closed terminal must not cost the wait
        say("The emergency wipe is still erasing. The app closes when it has finished; press Ctrl-C again to stop it now.")
    while _WIPE.busy():
        time.sleep(0.2)  # a sleep, so Ctrl-C is heard on Windows too
