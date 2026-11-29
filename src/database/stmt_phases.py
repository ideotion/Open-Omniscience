"""Named Python phases inside a timed merge step (row 489).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The merge times each SQL statement from its start to the next statement's start (``merge._step_watch``: SQLite's trace
callback sees only starts). Python work done between two statements is therefore charged to the statement before it:
the FTS transform of 20,000 articles, run after a one-row ``sqlite_master`` read, read as a 2.5 s ``SELECT sql FROM
sqlite_master`` in the import report (row 488 chased it). A code path that does such work wraps it in :func:`phase`;
while a step watch is listening on this thread, the phase becomes its own entry, ``python: <label>``, and its time is
taken off the statement it would otherwise be charged to, so every total is unchanged. With no watch listening it costs
one thread-local read.

The split is explicit on purpose. A generic one (the time after a statement's last VM step) cannot tell Python after a
statement from a slow SQL function the statement itself called, and would credit that function's time to Python.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress

_local = threading.local()


def listen(handler: Callable[[str, float], None] | None) -> Callable[[str, float], None] | None:
    """Set (or clear, with None) this thread's listener, ``handler(label, seconds)`` as each phase ends, and return the
    one it replaces so a nested watch can put it back."""
    previous = getattr(_local, "handler", None)
    _local.handler = handler
    return previous


@contextmanager
def phase(label: str) -> Iterator[None]:
    """Time the body as the named Python phase ``label`` when a listener is set on this thread."""
    handler = getattr(_local, "handler", None)
    if handler is None:
        yield
        return
    started = time.monotonic()
    try:
        yield
    finally:
        with suppress(Exception):  # reporting never breaks the work it times
            handler(label, time.monotonic() - started)
