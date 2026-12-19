"""An import that waits for background work instead of failing (row 1110), and what its dialog reads while it waits.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The user's ask (2026-12-18): "On some imports, the app fails arguing that another thing is running at the same time. I'd like all
other background stuff to automatically be paused to let imports run as fast as possible." R659's writer check refused a committing
restore while a registered job wrote to the corpus. Since row 1110 the jobs the APP starts (``resume_after_import``) are paused for the
import; a job the OPERATOR started is never paused or cancelled: the import WAITS for it and goes on by itself when it ends.

TWO HALVES, both process memory only (nothing about a backup or a passphrase is written by them, and a restart forgets them):

* :func:`waiting_allowed` -- the import queue's run says, for its own duration, that a restore of the run may wait and how a wait ends
  (its Stop, or a shutdown / wipe). Outside a queue run (a restore asked for directly by the API) nothing waits: the refusal stands, in
  its own words, as before.
* a HEARTBEAT, like :mod:`src.backup.swap_wait`: the dialog says "Waiting for ... to finish" only while beats keep coming, so any end of
  the wait (it went on, it was stopped, an exception) stops the line within :data:`STALE_S`, with no flag to forget to clear.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress

#: A wait whose last beat is older than this is over (the wait beats every :data:`POLL_S` at most).
STALE_S = 10.0
#: How often a waiting import looks again at what it waits for.
POLL_S = 2.0
#: How often, inside one poll, it looks at its Stop (a Stop or a wipe is answered within this).
STOP_STEP_S = 0.25

#: The words a wait that was stopped ends with: a refusal the queue reads as "stopped" (its own Stop is set) or, after a wipe, as the
#: wipe's. Nothing was imported by the item and nothing was written to the corpus by it.
STOPPED_WHILE_WAITING = "the import was stopped while it waited for other work to finish — nothing was imported by it"

_LOCK = threading.Lock()
#: The run that may wait: its ``should_stop``. One at a time (restores never overlap, R907).
_ALLOWED: list[Callable[[], bool] | None] = [None]
_SINCE_WALL: float | None = None
_LAST_BEAT: float | None = None
_LABELS: list[str] = []

#: The clocks, bound here so a test can step them.
_wall = time.time
_mono = time.monotonic
_sleep = time.sleep


@contextmanager
def waiting_allowed(should_stop: Callable[[], bool]) -> Iterator[None]:
    """For the import queue's run: a restore inside it waits for blocking background work instead of refusing, until ``should_stop``
    answers True. Always given back, also when the run raises."""
    try:
        with _LOCK:  # inside the try (R161 shape): the finally below is idempotent, so an interrupt anywhere still gives it back
            _ALLOWED[0] = should_stop
        yield
    finally:
        # Only its own setting: a run that started while this one still leaves its window keeps its own (row 1110).
        with _LOCK:
            mine = _ALLOWED[0] is should_stop
            if mine:
                _ALLOWED[0] = None
        if mine:
            clear()


def give_back(should_stop: Callable[[], bool] | None) -> None:
    """Row 1110: the run that set ``should_stop`` has no restore left: a restore from now on refuses rather than waits (its context
    manager's exit then finds nothing of its own). Never raises."""
    with suppress(Exception):
        with _LOCK:
            mine = should_stop is not None and _ALLOWED[0] is should_stop
            if mine:
                _ALLOWED[0] = None
        if mine:
            clear()


def wait_policy() -> Callable[[], bool] | None:
    """The running import's ``should_stop`` when a restore may wait now, else None (the restore refuses as before)."""
    with _LOCK:
        return _ALLOWED[0]


def wait_a_moment(should_stop: Callable[[], bool], labels: list[str]) -> bool:
    """Say the import waits for ``labels`` and wait up to :data:`POLL_S`. ``False`` when ``should_stop`` answered True (the wait is
    over, the caller ends the item); ``True`` to look again. A ``should_stop`` that raises reads as a stop: never a wait that cannot
    end."""
    beat(labels)
    deadline = _mono() + POLL_S
    while _mono() < deadline:
        if _stopped(should_stop):
            clear()
            return False
        _sleep(STOP_STEP_S)
    if _stopped(should_stop):
        clear()
        return False
    return True


def _stopped(should_stop: Callable[[], bool]) -> bool:
    try:
        return bool(should_stop())
    except Exception:  # noqa: BLE001 - an unreadable Stop ends the wait
        return True


def beat(labels: list[str]) -> None:
    """The import is waiting for ``labels`` (job labels the app already shows and translates) right now. Never raises."""
    global _SINCE_WALL, _LAST_BEAT, _LABELS
    said = _said(labels)  # built before any ``with``: no loop under one (tests/test_loop_heads_reach.py)
    with suppress(Exception):
        now = _mono()
        with _LOCK:
            if _LAST_BEAT is None or now - _LAST_BEAT > STALE_S:
                _SINCE_WALL = _wall()  # a new wait
            _LABELS = said
            _LAST_BEAT = now


def _said(labels: list[str]) -> list[str]:
    try:
        return [str(x) for x in labels]
    except Exception:  # noqa: BLE001
        return []


def clear() -> None:
    """The wait is over."""
    global _SINCE_WALL, _LAST_BEAT, _LABELS
    with _LOCK:
        _SINCE_WALL = None
        _LAST_BEAT = None
        _LABELS = []


def wait_state() -> dict | None:
    """``{"since": epoch seconds, "labels": [...]}`` while the import waits, else None."""
    with _LOCK:
        if _LAST_BEAT is None or _SINCE_WALL is None or _mono() - _LAST_BEAT > STALE_S:
            return None
        return {"since": _SINCE_WALL, "labels": list(_LABELS)}
