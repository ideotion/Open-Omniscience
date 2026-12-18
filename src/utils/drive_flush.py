"""Ask the drive itself to write out its cache after an ``fsync`` (row 1074, audit D4-13).

On macOS ``fsync`` hands the data to the drive and returns; the drive may hold it in its own cache, and a power cut then
loses a write the app has already called durable. Apple's answer is ``fcntl(fd, F_FULLFSYNC)``, which also asks the drive
to flush. This module is the one place that asks for it, called right after the ``fsync`` at each point that claims a
file, a rename or an overwrite is on disk. On Linux ``fsync`` already asks the drive to flush (where the filesystem keeps
write barriers), and on Windows the C runtime's ``fsync`` is ``FlushFileBuffers``, which does the same: there this is a
no-op that says so.

A filesystem that cannot (a network share, some removable drives answer ``ENOTSUP``/``EINVAL``) is named once on stderr
and counted, and the caller's ``fsync`` stands: the write is as durable as that filesystem allows. Any other failure
(``EIO``) is raised, as ``fsync``'s own is: the data may not be on the drive. The cost is measured on macOS CI and stated
in the 0.7 release lines.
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


def _unsupported(fault: OSError) -> bool:
    return fault.errno in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.ENOTTY)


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
