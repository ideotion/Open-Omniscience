"""Ask the drive itself to write out its cache after an ``fsync`` (row 1074, audit D4-13).

On macOS ``fsync`` hands the data to the drive and returns; the drive may hold it in its own cache, and a power cut then
loses a write the app has already called durable. Apple's answer is ``fcntl(fd, F_FULLFSYNC)``, which also asks the drive
to flush. This module is the one helper that asks for it (``src/backup/past_cache.py`` issues it by hand for its own reason), called right after the ``fsync`` at each point that claims a
file, a rename or an overwrite is on disk. On Linux ``fsync`` already asks the drive to flush (where the filesystem keeps
write barriers), and on Windows the C runtime's ``fsync`` is ``FlushFileBuffers``, which does the same: there this is a
no-op that says so.

A filesystem that cannot (a network share, some removable drives answer ``ENOTSUP``/``EINVAL``) is named once on stderr
and counted, and the caller's ``fsync`` stands: the write is as durable as that filesystem allows. Only ``EIO``,
``ENOSPC`` and ``EDQUOT`` are raised, as ``fsync``'s own are: the data may not be on the drive. Every other answer
(``EBADF`` included) is read as "cannot", as SQLite reads every F_FULLFSYNC failure. The cost per call is measured by
``tests/test_drive_flush_row1074.py`` on the macOS CI leg and stated in the 0.7 release lines. Two records written per batch
(the corpus lease file, the re-index cursor) skip it (``drive=False``): they are rebuilt or swept anyway.
"""

from __future__ import annotations

import contextlib
import errno
import sys
import threading

#: ``F_FULLFSYNC`` from macOS ``<sys/fcntl.h>``, for a Python whose ``fcntl`` module does not name it.
_F_FULLFSYNC = 51

_SKIPPED: dict[str, int] = {}
_SKIPPED_LOCK = threading.Lock()


#: The answers that mean the data may not be on the drive: raised, as ``fsync``'s own are. Any other answer means the filesystem
#: cannot do this flush (SQLite reads every F_FULLFSYNC failure that way): named once and counted (read A on 62743cb04).
_RAISED = frozenset(x for x in (getattr(errno, "EIO", None), getattr(errno, "ENOSPC", None), getattr(errno, "EDQUOT", None)) if x is not None)


def _unsupported(fault: OSError) -> bool:
    return fault.errno not in _RAISED


def drive_flush_skips() -> dict[str, int]:
    """How many drive flushes a filesystem refused, by the reason. Empty when every one that was asked for was done."""
    with _SKIPPED_LOCK:
        return dict(_SKIPPED)


def _skip(why: str) -> None:
    with _SKIPPED_LOCK:
        first = why not in _SKIPPED
        _SKIPPED[why] = _SKIPPED.get(why, 0) + 1
    if first:
        # stderr, not logging: this is called from the log journal's own writer (src/safety/file_lock.py)
        with contextlib.suppress(Exception):
            sys.stderr.write(f"drive flush: the filesystem does not flush the drive's cache ({why}); a power cut right after a write may lose it\n")
            sys.stderr.flush()


def drive_flush(fd: int) -> bool:
    """After ``os.fsync(fd)``: on macOS, ask the drive to write out its cache (``F_FULLFSYNC``). ``True`` when the drive was asked
    or the platform's ``fsync`` already asks it; ``False`` when the filesystem refused (named once, counted). Raises any other
    ``OSError``."""
    if sys.platform != "darwin":
        return True
    import fcntl

    try:
        fcntl.fcntl(fd, getattr(fcntl, "F_FULLFSYNC", _F_FULLFSYNC))
    except OSError as fault:
        if not _unsupported(fault):
            raise
        _skip(errno.errorcode.get(fault.errno or 0, "unknown"))
        return False
    return True
