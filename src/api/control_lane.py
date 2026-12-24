"""
The controls a person presses in trouble never wait behind other requests (row 1337).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A plain ``def`` route runs on one of 40 threads that every request shares. With 40 slow reads under way, the airplane button, Stop, the power button and the emergency
wipe each waited for one of them to end: 25 to 73 seconds measured on a small library, during which the app could still fetch.

So those four routes are ``async``: what must happen at once (the kill switch's flag) is done on the event loop the moment the request has passed its checks, and what
takes time runs here, on threads no other route can take:

* :func:`in_order` -- one thread, for the network toggle and Stop: they start and stop the collector, so they run one after the other, in the order they arrived.
* :func:`at_once` -- a few threads, for what ends work under way and for the power button. Nothing here waits for the collector.
* :func:`wipe` -- the emergency wipe's own, so nothing above can hold it up.

A job handed over always runs, also when the page that asked has gone: the wait is shielded, so a closed tab never takes an accepted wipe or Stop back.

Going ONLINE is only ever as new as its request: see ``src.ingest.arrival_epoch``.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import queue
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import Future

import anyio

_LOG = logging.getLogger(__name__)


class _Lane:
    """A few threads of its own, started with the first jobs. Daemon threads, as the shared ones are: a wipe stuck on a dead drive must not keep the app from closing."""

    def __init__(self, name: str, threads: int) -> None:
        self._name, self._want = name, threads
        self._jobs: queue.SimpleQueue[tuple[Future, Callable[[], object]]] = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()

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
        self._jobs.put((done, fn))
        return done

    def _work(self) -> None:
        while True:
            done, fn = self._jobs.get()
            try:
                done.set_result(fn())
            except BaseException as exc:  # noqa: BLE001 - the caller's to see, as from any thread
                done.set_exception(exc)
            del done, fn  # an idle thread keeps no answer alive


_IN_ORDER = _Lane("oo-control-order", 1)
#: Four: the end of what was under way for an airplane press, a Stop and a wipe, and the power button, all at the same moment.
_AT_ONCE = _Lane("oo-control-now", 4)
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


def wipe[T](fn: Callable[[], T]) -> Awaitable[T]:
    """Run the emergency wipe."""
    return _hand_over(_WIPE, fn)
