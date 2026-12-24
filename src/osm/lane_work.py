"""One long piece of work on ``osm.db`` at a time: a read, a daily update, an index build.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

SQLite already serializes the writes. This lock keeps apart what spans many of them: a read commits thousands of pieces and an
index build commits a page at a time, and neither means anything while the other moves the objects under it. Re-entrant, so the
read that ends by building the indexes does not wait for itself. Never held while waiting for the network.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_LOCK = threading.RLock()


class LaneStopped(Exception):  # noqa: N818 - an ending, not a fault
    """The work was asked to stop at a safe point: what was committed stands, and doing it again is right."""


@contextmanager
def lane_work(stopping: Callable[[], bool] | None = None) -> Iterator[None]:
    """Hold the lane for one long piece of work. With ``stopping``, the wait itself can be ended (:class:`LaneStopped`)."""
    if stopping is None:
        _LOCK.acquire()
    else:
        while not _LOCK.acquire(timeout=0.5):
            if stopping():
                raise LaneStopped
    try:
        yield
    finally:
        _LOCK.release()
