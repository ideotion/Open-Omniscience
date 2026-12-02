"""ONE restore at a time per data folder, across every process that uses it (row 619, R907).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. Each restore path kept only ITS OWN job to one at a time: the folder manager refused a second folder copy, the volume manager
a second volume restore, the queue a second queue. Nothing stopped a folder restore and a volume restore at once, or two app
processes started on one data folder (R176 allows that) each running a restore. Two restores into one data folder can then
interleave on every file both place: the Hugging Face record (row 612) loses entries to a read-merge-write race, a file one
restore places can be replaced or removed under the other's checksum check, and two corpus swaps can each start from a live corpus
the other is about to replace.

WHAT IT IS. A claim, taken when a restore STARTS (so the refusal is the start's own answer, never a background failure) and given
back when its worker ends:

* in this process, one holder at a time under a plain lock;
* across processes, an operating-system lock held on an OPEN HANDLE to ``<data folder>/restore.lock`` (``flock`` on POSIX,
  ``msvcrt.locking`` on Windows, the primitives :mod:`src.safety.file_lock` already uses). The kernel lets go of it when the
  holder ends by any means, a kill included, so the FILE'S EXISTENCE MEANS NOTHING: a leftover sidecar never refuses a restore,
  and there is no stale-lock logic to get wrong (R907 (1)).

The import queue takes the claim for its whole run, and the restores it starts for its items run UNDER it (:func:`acting_under`):
they are its work, not a second restore. A second start of any kind, in this process or another on the same data folder, is
refused with :data:`BUSY`. Two processes on DIFFERENT data folders never meet: the lock file is in the folder (R907 (3)).

WHAT IT IS NOT. Erase and uninstall never take it or wait on it (R907 (4)); an export is still kept apart by
:mod:`src.backup.restore_marker` (R712), which this does not replace. Where the filesystem cannot lock (some network and FUSE
mounts) the claim still holds in this process, the cross-process half is skipped, and ONE warning says so: refusing every restore
on such a folder would be worse than the race it guards against, and the same choice :func:`src.safety.file_lock.file_lock` made
(R176). Windows was written from the documentation of ``msvcrt.locking`` and never run here.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

#: What a refused start says, wherever it surfaces.
BUSY = "Another restore is running; wait for it to finish."
#: The name of the lock file in the data folder. Its existence means nothing; only the lock held on an open handle counts.
LOCK_NAME = "restore.lock"


class RestoreBusy(RuntimeError):
    """Another restore holds the claim, in this process or in another one on the same data folder."""

    def __init__(self) -> None:
        super().__init__(BUSY)


_LOCK = threading.Lock()
_HELD: Claim | None = None
_TL = threading.local()
_WARNED: list[str] = []


class Claim:
    """One restore's hold. :meth:`release` is idempotent; a claim taken under another (``nested``) gives nothing back."""

    def __init__(self, what: str, fd: int | None, *, nested: bool = False, locked: bool = False,
                 parent: Claim | None = None) -> None:
        self.what = what
        self.nested = nested
        #: The claim a nested one was taken under (row 731): the hold it stands on.
        self.parent = parent
        #: Whether the operating-system lock is held (False when nested, or when the filesystem could not lock).
        self.locked = locked
        self._fd = fd
        self.released = False

    def release(self) -> None:
        global _HELD
        with _LOCK:
            if self.released:
                return
            self.released = True
            if self.nested:
                return
            fd, self._fd = self._fd, None
            if _HELD is self:
                _HELD = None
        if fd is not None:
            # Closing the handle is what lets the kernel's lock go; the explicit unlock first only makes it prompt where a
            # descriptor was duplicated (none is here). Never raises: a restore that ended must not fail on its way out.
            with contextlib.suppress(OSError):
                from src.safety.file_lock import _release_os_lock

                _release_os_lock(fd)
            with contextlib.suppress(OSError):
                os.close(fd)


def lock_path() -> Path:
    """``<data folder>/restore.lock``. :func:`src.paths.data_dir` refuses a folder an erase in this process has started on."""
    from src.paths import data_dir

    return data_dir() / LOCK_NAME


def _warn(why: str) -> None:
    if why in _WARNED:
        return
    _WARNED.append(why)
    with contextlib.suppress(Exception):
        sys.stderr.write(f"restore claim: another process on this data folder is not kept out ({why}); this process still runs one restore at a time\n")
        sys.stderr.flush()


def _os_lock() -> tuple[int | None, bool]:
    """Open the lock file and try its lock once. ``(fd, True)`` when held; ``(None, False)`` when the filesystem cannot lock
    (warned once). Raises :class:`RestoreBusy` when another process holds it."""
    from src.safety.file_lock import _contended, _try_os_lock

    path = lock_path()  # after an erase in this process, DataFolderErased: the start is refused in the erase's own words (R802)
    # Not inheritable (PEP 446). ``O_NOFOLLOW`` where the system has it: a link planted at the lock's name is refused (ELOOP, which is
    # not a contention, so the claim runs this process's half only) rather than followed to create a file somewhere else.
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as fault:
        _warn(f"the lock file could not be opened: {type(fault).__name__}")
        return None, False
    try:
        _try_os_lock(fd, False)
    except OSError as fault:
        with contextlib.suppress(OSError):
            os.close(fd)
        if _contended(fault):
            raise RestoreBusy() from None
        _warn(f"the filesystem could not lock: {type(fault).__name__}")
        return None, False
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    return fd, True


def claim(what: str) -> Claim:
    """Take the claim for a restore starting now, or raise :class:`RestoreBusy`. A thread acting under a claim this process
    holds (:func:`acting_under`) gets a nested claim instead: the queue's items are the queue's own restore."""
    global _HELD
    with _LOCK:
        under: Claim | None = getattr(_TL, "under", None)
        if under is not None and under is _HELD and not under.released:
            return Claim(what, None, nested=True, parent=under)
        if _HELD is not None:
            raise RestoreBusy()
        fd, locked = _os_lock()
        _HELD = Claim(what, fd, locked=locked)
        return _HELD


def held() -> bool:
    """Whether a restore in THIS process holds the claim (another process's is not seen here)."""
    with _LOCK:
        return _HELD is not None


def os_locked(c: Claim | None) -> bool:
    """Whether ``c`` is a live hold of the restore lock that keeps OTHER PROCESSES out too (row 731, R950: the only state
    in which a restore removes a leftover temporary file). True only when ``c`` has not been given back, it is this
    process's holder (or was taken under it and that one is still the holder), and the holder has the operating-system
    lock. False for no claim, a released one, and a claim on a filesystem that could not lock (it holds in this process
    only, so another process's restore is not kept out)."""
    with _LOCK:
        if c is None or c.released:
            return False
        top = c.parent if c.nested else c
        return top is not None and top is _HELD and not top.released and top.locked


@contextlib.contextmanager
def acting_under(c: Claim | None) -> Iterator[None]:
    """Run the block as part of ``c``'s restore: a :func:`claim` on this thread inside it is nested, never refused."""
    before = getattr(_TL, "under", None)
    try:
        _TL.under = c
        yield
    finally:
        _TL.under = before


@contextlib.contextmanager
def holding(what: str) -> Iterator[Claim]:
    """Take the claim for the block (a synchronous restore), or raise :class:`RestoreBusy` before it runs."""
    c: Claim | None = None
    try:
        c = claim(what)
        yield c
    finally:
        if c is not None:
            c.release()


def _reset_for_tests() -> None:
    """Drop whatever this process holds: the suite's reset between tests (a real process gives it back as each restore ends)."""
    global _HELD
    with _LOCK:
        c = _HELD
    if c is not None:
        c.release()
    _TL.under = None
