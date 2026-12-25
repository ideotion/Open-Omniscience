"""One long piece of work on ``osm.db`` at a time: a read, a daily update, an index build.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

SQLite already serializes the writes. This lock keeps apart what spans many of them: a read commits thousands of pieces and an
index build commits a page at a time, and neither means anything while the other moves the objects under it. Re-entrant, so the
read that ends by building the indexes does not wait for itself. Never held while waiting for the network.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_LOCK = threading.RLock()
_HERE = threading.local()
_WAITING: set[int] = set()  # the threads (idents) that wait for the lane now


class LaneStopped(Exception):  # noqa: N818 - an ending, not a fault
    """The work was asked to stop at a safe point: what was committed stands, and doing it again is right."""


def waited_seconds() -> float:
    """How long this thread has waited for the lane so far, all its waits together."""
    return getattr(_HERE, "waited", 0.0)


def is_waiting(thread: int | None) -> bool:
    """The thread with this ident waits for another job's work on the lane to end."""
    return thread in _WAITING


@contextmanager
def lane_work(stopping: Callable[[], bool] | None = None) -> Iterator[None]:
    """Hold the lane for one long piece of work. With ``stopping``, the wait itself can be ended (:class:`LaneStopped`)."""
    if not _LOCK.acquire(blocking=False):
        me, began = threading.get_ident(), time.monotonic()
        _WAITING.add(me)
        try:
            while not _LOCK.acquire(timeout=0.5):
                if stopping is not None and stopping():
                    raise LaneStopped
        finally:
            _WAITING.discard(me)
            _HERE.waited = waited_seconds() + time.monotonic() - began
    try:
        yield
    finally:
        _LOCK.release()
