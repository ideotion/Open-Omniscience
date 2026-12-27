"""
The server's console lines, held while the terminal panel is drawn in the same window.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The launcher's window holds two things: the server, whose log handlers write to it, and the terminal panel (the ``src/tui`` package),
which draws the whole of it. Each request wrote an access line at the bottom of the window, the terminal scrolled the panel up by one
line, and the panel repainted itself: the flicker the user reported on 2026-12-27. The panel's own reads (five every three seconds)
were enough to cause it with no browser open.

So while the panel says it is drawing (the ``X-OO-Panel: drawing`` header on its health reads), :class:`HeldConsoleHandler` keeps the
newest :data:`KEEP` lines in memory instead of writing them, and writes them out when the panel shows the server's messages (its ``l``
key sends ``X-OO-Panel: messages``). A panel that stops asking (it ended, it was killed) is taken as gone after :data:`HOLD_S`: the next
line writes the held ones first. The server's own "Shutting down" ends the hold at once, so a Ctrl-C shows the stop as it did before.

ONLY THE CONSOLE. The log files, the error journal and the in-memory journals are other handlers and are never held. A held line is the
text the handler would have written: the passphrase filter runs before ``emit``, as for any handler. A line printed by something other
than these handlers (``print``, a native library) still reaches the window; the panel's repaint covers it.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import deque

#: How long one "drawing" stands. The panel reads at least every 8 s, and a busy server can keep each of its reads waiting for seconds.
HOLD_S = 60.0
#: The lines kept while the panel is drawn; older ones are let go (the log files have them).
KEEP = 200


class ConsoleHold:
    """Whether the panel is drawing, and the lines kept meanwhile."""

    def __init__(self) -> None:
        # Re-entrant: the server logs from its signal handler, which can interrupt this thread inside this lock (a window being closed).
        self._lock = threading.RLock()
        self._ended = False
        self._until = 0.0
        self._kept: deque[tuple[logging.StreamHandler, str]] = deque(maxlen=KEEP)

    def panel_says(self, word: str | None, now: float | None = None) -> None:
        """What the panel's request said about the window; any other word, or none, changes nothing."""
        if word == "drawing":
            with self._lock:
                if self._ended:  # a read still in flight as the server stops must not hide how it ends
                    return
                self._until = (time.monotonic() if now is None else now) + HOLD_S
        elif word == "messages":
            self.release()

    def keep(self, handler: logging.StreamHandler, text: str, now: float | None = None) -> bool:
        """Keep ``text`` for ``handler`` when the panel is drawing; False when it is not, and the caller writes it."""
        with self._lock:
            if (time.monotonic() if now is None else now) >= self._until:
                return False
            self._kept.append((handler, text))
            return True

    def pending(self) -> bool:
        return bool(self._kept)

    def release(self, *, write: bool = True) -> None:
        """The window is the server's again: write the kept lines, oldest first (``write=False``: the server is stopping; it lets them go
        and nothing is held after it)."""
        with self._lock:
            self._ended = self._ended or not write
            self._until = 0.0
            kept = list(self._kept)
            self._kept.clear()
        if not write:
            return
        for handler, text in kept:
            with contextlib.suppress(Exception):  # a window that has gone takes no line, and nothing else may fail for it
                handler.stream.write(text)
                handler.flush()


HOLD = ConsoleHold()


class HeldConsoleHandler(logging.StreamHandler):
    """The console handler of the server's loggers. Built by ``logging_config`` only, which puts it behind the passphrase filter."""

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "uvicorn.error" and record.msg == "Shutting down":
            HOLD.release(write=False)
        try:
            text = self.format(record) + self.terminator
        except Exception:  # noqa: BLE001 - as logging's own emit does
            self.handleError(record)
            return
        if HOLD.keep(self, text):
            return
        if HOLD.pending():
            HOLD.release()
        try:
            self.stream.write(text)
            self.flush()
        except RecursionError:
            raise
        except Exception:  # noqa: BLE001 - as logging's own emit does
            self.handleError(record)
