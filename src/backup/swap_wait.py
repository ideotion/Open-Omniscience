"""What the import dialog reads while the swap waits for another job to finish writing (row 823).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Since row 819 the swap of a restore that owns the machine waits up to hours for a batch that holds a corpus lease, or for
the write gate the checkpoint before the swap needs. The phase bar sits on its "swap" stage the whole time; the dialog
says why only if it knows. The swap loop in ``merge.run_restore`` calls :func:`beat` while it is really waiting on another
job (a lease is held, or a checkpoint try met a busy gate or a pinned log), and the queue's status serves
:func:`wait_state` beside the run, the same way it serves ``collector_exit.wait_state``.

A HEARTBEAT, NOT A FLAG. The wait ends by many paths (folded, refused, stopped, an exception); a flag that one of them
forgot to clear would keep saying "waiting" over the next item. A wait is shown only while beats keep coming (the loop
beats every quarter second), so any end stops it within :data:`STALE_S`. ``since`` is when the swap began (the time a
refusal would name as waited), measured on the server's own clock, never an estimate of the time left.
"""

from __future__ import annotations

import threading
import time
from contextlib import suppress

#: A wait whose last beat is older than this is over. The loop beats every 0.25 s while it waits; a checkpoint try in
#: flight beats as often once a busy answer was seen.
STALE_S = 5.0

_LOCK = threading.Lock()
_SINCE_WALL: float | None = None
_LAST_BEAT: float | None = None
#: Row 833: what the swap waits for (the write gate's holder thread, or the names of the leases still held), so the status can name
#: it; None when the swap does not know yet.
_HOLDER: str | None = None
#: The clocks, bound here so a test can step them.
_wall = time.time
_mono = time.monotonic


def beat(since: float | None = None, holder: str | None = None) -> None:
    """The swap is waiting for another job right now. ``since`` (epoch seconds) is when the swap began, so the time shown is
    the time the refusal would name; without it, the first beat of this run of beats. ``holder`` names what it waits for (row
    833); a beat without one keeps the name the last beat gave. Never raises (a display hint must not touch the swap)."""
    global _SINCE_WALL, _LAST_BEAT, _HOLDER
    with suppress(Exception):  # a display hint never fails the swap
        now = _mono()
        with _LOCK:
            if _LAST_BEAT is None or now - _LAST_BEAT > STALE_S:
                _HOLDER = None  # a new wait: an old name is not this wait's
                if since is None:
                    _SINCE_WALL = _wall()
            if since is not None:
                _SINCE_WALL = float(since)
            if holder is not None:
                _HOLDER = str(holder)
            _LAST_BEAT = now


def clear() -> None:
    """The wait is over (the swap goes on)."""
    global _SINCE_WALL, _LAST_BEAT, _HOLDER
    with _LOCK:
        _SINCE_WALL = None
        _LAST_BEAT = None
        _HOLDER = None


def wait_state() -> dict | None:
    """``{"since": epoch seconds}`` while the swap waits, else None; with ``"holder"`` when the swap knows what it waits for."""
    with _LOCK:
        if _LAST_BEAT is None or _SINCE_WALL is None or _mono() - _LAST_BEAT > STALE_S:
            return None
        if _HOLDER is None:
            return {"since": _SINCE_WALL}
        return {"since": _SINCE_WALL, "holder": _HOLDER}
