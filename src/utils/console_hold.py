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
line writes the held ones first. The server's own "Shutting down" ends the hold at once, so a Ctrl-C shows the stop as it did before,
after the warnings and errors that were held.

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
#: The lines kept while the panel is drawn, warnings and errors apart from the others (the panel's own reads fill 200 lines in two minutes);
#: older ones are let go. The web server's lines go to the window only; what the app itself logs is in its log files too.
KEEP = 200
#: A longer line is cut in the middle (a traceback names its cause last): 200 of any length would be memory without a bound.
KEEP_CHARS = 8000


class ConsoleHold:
    """Whether the panel is drawing, and the lines kept meanwhile."""

    def __init__(self) -> None:
        # Re-entrant: the server logs from its signal handler, which can interrupt this thread inside this lock (a window being closed).
        self._lock = threading.RLock()
        self._ended = False
        self._until = 0.0
        self._count = 0
        self._kept: deque[tuple[int, logging.StreamHandler, str]] = deque(maxlen=KEEP)
        self._serious: deque[tuple[int, logging.StreamHandler, str]] = deque(maxlen=KEEP)

    def panel_says(self, word: str | None, now: float | None = None) -> None:
        """What the panel's request said about the window; any other word, or none, changes nothing."""
        if word == "drawing":
            with self._lock:
                if self._ended:  # a read still in flight as the server stops must not hide how it ends
                    return
                self._until = (time.monotonic() if now is None else now) + HOLD_S
        elif word == "messages":
            self.release()

    def keep(self, handler: logging.StreamHandler, text: str, now: float | None = None, *, serious: bool = False) -> bool:
        """Keep ``text`` for ``handler`` when the panel is drawing; False when it is not, and the caller writes it."""
        with self._lock:
            if (time.monotonic() if now is None else now) >= self._until:
                return False
            self._count += 1
            if len(text) > KEEP_CHARS:
                text = text[: KEEP_CHARS // 4] + "\n[...]\n" + text[-(KEEP_CHARS * 3 // 4):]
            (self._serious if serious else self._kept).append((self._count, handler, text))
            return True

    def pending(self) -> bool:
        return bool(self._kept or self._serious)

    def release(self, *, stopping: bool = False) -> None:
        """The window is the server's again: write the kept lines, oldest first. ``stopping``: the server is ending, so only the warnings
        and errors are written (no request list in front of them) and nothing is held after it."""
        with self._lock:
            self._ended = self._ended or stopping
            self._until = 0.0
            kept = sorted([*self._serious, *([] if stopping else self._kept)], key=lambda line: line[0])
            self._kept.clear()
            self._serious.clear()
        for _n, handler, text in kept:
            with contextlib.suppress(Exception):  # a window that has gone takes no line, and nothing else may fail for it
                handler.stream.write(text)
                handler.flush()


HOLD = ConsoleHold()


class HeldConsoleHandler(logging.StreamHandler):
    """The console handler of the server's loggers. Built by ``logging_config`` only, which puts it behind the passphrase filter."""

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "uvicorn.error" and record.msg == "Shutting down":
            HOLD.release(stopping=True)
        try:
            text = self.format(record) + self.terminator
        except Exception:  # noqa: BLE001 - as logging's own emit does
            self.handleError(record)
            return
        if HOLD.keep(self, text, serious=record.levelno >= logging.WARNING):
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
