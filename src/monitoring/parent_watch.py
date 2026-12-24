"""
End a worker process when the app that started it is gone, however it went (row 1329, audit A9-2).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE FAULT. The keyword workers of a re-index and of an import's analysis wait on the pool's own queues, and every worker holds both
ends of those pipes, so a server that is KILLED (out of memory, ``kill -9``) leaves them waiting for good: no end-of-file ever comes.
Measured on 6,000 articles: five processes and about 2.1 GiB still there 30 s after the kill, in both phases, and each restart that
resumed the work added a set of its own. Row 1067 ends the workers at an orderly shutdown; no handler runs on a SIGKILL.

THE SIGNAL USED. The standard library gives every child a sentinel for its parent (``multiprocessing.parent_process()``): on POSIX
the read end of a pipe whose write end only the parent holds, on Windows a handle on the parent. It becomes ready when the parent
is gone. A thread waits on it and ends the process. The forkserver and the resource tracker need nothing of their own: each ends
when the last process holding its pipe does.

LINUX, A WORKER THAT IS BUSY. That thread needs the interpreter lock, and one long regular expression keeps it. So the same pipe is
also set to raise SIGIO when its write end closes, whose default action, taken by the kernel, is to end the process. A WRITE to the
pipe raises SIGIO too, and the last bytes written there are the ones the worker was started with, so the signal is ignored while the
worker builds what it needs (:func:`end_with_parent`, called first) and lethal from just before its first task
(:func:`end_even_when_busy`, called last).

THE ``fork`` FALLBACK. A worker forked later inherits the write ends of the ones before it, so there the workers end one after the
other, the last one first.

WHY NOT ``PR_SET_PDEATHSIG``. It follows the THREAD that made the child, not the process: a pool started from a helper thread would
lose its healthy workers when that thread ends. And a worker's parent is the forkserver, not the app.

STATED LIMIT. On macOS and Windows a worker inside one long C call ends when that call returns, not before.

Stdlib only: it runs first thing in a worker.
"""

from __future__ import annotations

import logging
import multiprocessing
import os
import signal
import sys
import threading
from typing import Any

_LOG = logging.getLogger(__name__)


def _raise_sigio_when_the_parent_goes(fd: int) -> bool:
    """Linux: have the kernel raise SIGIO here when the last write end of the pipe ``fd`` closes; ignored until
    :func:`end_even_when_busy`. Returns whether it is set."""
    if not sys.platform.startswith("linux"):
        return False  # macOS ignores SIGIO by default; Windows has neither
    try:
        import fcntl

        if signal.getsignal(signal.SIGIO) is not signal.SIG_DFL:
            return False  # somebody else's handler or an inherited "ignore": the thread alone then
        signal.signal(signal.SIGIO, signal.SIG_IGN)
        fcntl.fcntl(fd, fcntl.F_SETOWN, os.getpid())
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_ASYNC)
        return True
    except (OSError, ValueError, AttributeError) as exc:
        _LOG.debug("the kernel's parent signal could not be set (%s); the watching thread stands", type(exc).__name__)
        return False


def _end() -> None:
    # No cleanup on purpose: a worker owns no file and no database, and the process its handlers would report to is gone.
    os._exit(1)


def _end_when_gone(parent: Any) -> None:
    parent.join()
    _end()


#: Whether this process set the pipe's signal itself, so that only then its action is changed.
_signal_set = False


def end_with_parent() -> bool:
    """Called first in a pool worker: from here on this process ends when the one that started it is gone.

    A no-op (False) in a process ``multiprocessing`` did not start, so the serial path can never end the app itself."""
    global _signal_set
    parent = multiprocessing.parent_process()
    if parent is None:
        return False
    threading.Thread(target=_end_when_gone, args=(parent,), name="oo-parent-watch", daemon=True).start()
    _signal_set = _raise_sigio_when_the_parent_goes(parent.sentinel)
    return True


def end_even_when_busy() -> bool:
    """Called last in a worker's start, before its first task: from here on the kernel's signal ends it too (Linux).

    Returns whether it does. A parent that went while the signal was ignored is looked for once, after the change."""
    parent = multiprocessing.parent_process()
    if parent is None or not _signal_set:
        return False
    signal.signal(signal.SIGIO, signal.SIG_DFL)
    if not parent.is_alive():
        _end()
    return True
