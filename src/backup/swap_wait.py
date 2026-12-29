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
#: Row 833: the corpus lease names the code itself gives (a lease file of another server or machine can carry any name).
#: ``tests/test_swap_waits_until_stop_row833.py`` checks this list against src.
FIXED_LEASES = frozenset({
    "keyword-fold", "keyword-indexes", "mention-places", "newsletter-import", "offline-maintenance", "quarantine", "reindex", "reindex-resume",
    "rollup-benchmark", "sample-confirm", "screening", "search-reindex", "source-coverage-benchmark", "storage-guard-drain", "wiki-lane-drain",
})
#: Row 833 (wording approved 2026-12-09): the dialog says "It is waiting for: {holder}." only with a job label the app ALREADY
#: shows and translates elsewhere (the background jobs list, the Wikipedia lane's button), never a raw thread or lease name. A
#: holder with no such label gets the approved waiting sentence alone; its raw name stays in the run journal line.
#: Row 1678: the swap waits for a program that is not this one and has the library file open.
OTHER_PROGRAM = "another-program"
HOLDER_LABELS: dict[str, str] = {
    OTHER_PROGRAM: "another program that has the library open; close it",
    "wiki-lane-drain": "Wikipedia live stream",  # the Wikipedia lane's button (index.html)
    "oo-wiki-drain": "Wikipedia live stream",
    "oo-wiki-stream": "Wikipedia live stream",
    "reindex": "Re-indexing the corpus",  # the jobs list (api/jobs.py)
    "reindex-resume": "resuming re-index",  # the import dialog's own stage 4 line
    "search-reindex": "Re-indexing search for Arabic, Chinese and Japanese",  # the jobs list
    "keyword-fold": "Folding keyword forms into their base form",  # the jobs list
    "keyword-indexes": "Rebuilding the keyword indexes",  # the jobs list (bulk_build.HEAL_LABEL)
    "quarantine": "Quarantining flagged non-article junk",  # the jobs list
}


def holder_labels(holder: str | None) -> list[str] | None:
    """The job labels (locale keys) for what the swap waits for (lease names come joined by ", "), or None when any of them has
    no label the app already shows: then the dialog names nothing."""
    if not holder:
        return None
    labels: list[str] = []
    for name in holder.split(", "):
        label = HOLDER_LABELS.get(name)
        if label is None:
            return None
        if label not in labels:
            labels.append(label)
    return labels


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
    """``{"since": epoch seconds}`` while the swap waits, else None; with ``"holder_labels"`` (locale keys) when the swap knows
    what it waits for and every part of it has a job label (:func:`holder_labels`). The raw name never leaves the server here;
    the run journal keeps it."""
    with _LOCK:
        if _LAST_BEAT is None or _SINCE_WALL is None or _mono() - _LAST_BEAT > STALE_S:
            return None
        labels = holder_labels(_HOLDER)
        if labels is None:
            return {"since": _SINCE_WALL}
        return {"since": _SINCE_WALL, "holder_labels": labels}
