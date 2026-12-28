"""Nobody else on a database file while another file takes its name (row 1678, R1261).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE DAMAGE (measured on Linux, encrypted and plain). A swap removes the old file's write-ahead log and then moves the new file onto the
name. SQLite finds a log BY NAME and never asks whose it is, so another PROCESS can join the two files in two ways:

1. it opens the library between the two steps, and its new log, written for the old file, then lies beside the new one;
2. it opened the old file BEFORE the replace and first reads AFTER it: it still holds the old file, finds the new library's log by
   name, takes part in it and writes pages of the old file into it.

Either way the new library cannot be read any more. The swap window (``library_generation``) keeps this process out; it says nothing to
another one, and several servers may share a data folder (R176).

WHAT THIS DOES. :func:`others_shut_out` takes SQLite's own lock bytes of the old file for writing before anything goes, and keeps them for
:data:`KEEP_S` after the replace. It can have them only while no other process has a connection in use (in write-ahead mode every
connection holds a shared lock there for as long as it lives), and whoever comes later is told "database is locked" and changes nothing.
Rollback-journal mode was tried instead and does not help: SQLite takes the log it finds by name whatever mode the file is in.

WHO IS THERE is asked of the log's index as well (``-shm``): every process that has used the log holds a lock in it, and keeps it when it
loses the ones in the main file (a second Open Omniscience does, by the third fact below, each time it reads the file's first bytes).

THREE FACTS ABOUT THESE LOCKS shape the code. They belong to the process, so our own connections never stop us (the window already
refuses them). They are dropped when ANY descriptor this process has on the file is closed, for example an old connection of a request
that ends: so they are taken again before each step and every :data:`_AGAIN_S` afterwards. And for the same reason a descriptor opened
here on a file our own connections may be using is never closed while the file is the library: it is parked, one per file.

WINDOWS needs no lock for way 2: a file another program has open cannot be replaced there. Way 1 is left to the swap, which looks for a
log again right before every try. Who has the file open is asked of the system (the Restart Manager), for the dialogs only.

LIMITS. A program that opened the old file before the replace and first reads later than :data:`KEEP_S` after it, or after this process
has died. One of our own old connections closing in the very moment another program opens the file (until the lock is taken again). A
network drive that does not pass locks between computers.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from src.database.library_generation import LibraryBusy

_LOG = logging.getLogger(__name__)

#: SQLite's lock bytes in the main file: PENDING, RESERVED, and the 510 of SHARED (fixed by its file format).
_START, _TWO, _SHARED = 0x40000000, 2, 510
#: How long a swap tries to have the file for itself before it refuses. Nothing has been changed by then. Another app's short read ends within it.
WAIT_S = 10.0
#: How long the old file stays locked after the replace: twice what an opener of this app waits on a lock (30 s), so none of them outlasts it.
KEEP_S = 60.0
_AGAIN_S = 0.1
_TRY_S = 0.02  # between two tries for the lock: short, so a program that comes and goes leaves a gap to take it in

#: Fixed words, keyed in every locale.
OPEN_ELSEWHERE = (
    "Another program is using this database file (for example a second Open Omniscience on the same data folder), so the file was not "
    "replaced. Close that program and try again."
)


class LibraryOpenElsewhere(LibraryBusy):
    """Another process uses the file, or that could not be ruled out. The file still has its name and all its content."""

    def __init__(self) -> None:
        super().__init__(OPEN_ELSEWHERE)


_LOCK = threading.Lock()
#: (device, inode) -> the one descriptor this process keeps on a file it may have connections to. Never closed while the file is in use.
_PARKED: dict[tuple[int, int], int] = {}
#: Descriptors of replaced files: [descriptor, until when it is kept].
_KEPT: list[tuple[int, float]] = []
_keeper: threading.Thread | None = None


def _key(path: Path | str) -> tuple[int, int]:
    st = os.stat(path)
    return st.st_dev, st.st_ino


def _descriptor(path: Path | str) -> tuple[int, tuple[int, int]]:
    """This process's one descriptor on the file at ``path``, and which file that is. Raises ``OSError``."""
    with _LOCK:
        for old, parked in tuple(_PARKED.items()):
            _drop_if_deleted(old, parked)
        held = _PARKED.get(_key(path))
        if held is not None:
            return held, _key(path)
        fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))  # to lock for writing; nothing is read or written through it
        st = os.fstat(fd)
        # Put in place even if the name moved to another file in between, and even over an entry of the same file: a descriptor is
        # never closed here, because closing one drops every lock our own connections have on that file.
        _PARKED[(st.st_dev, st.st_ino)] = fd
        return fd, (st.st_dev, st.st_ino)


def _drop_if_deleted(key: tuple[int, int], fd: int) -> None:
    """A parked file that has no name any more is nobody's database: its descriptor goes, and its space with it. Called with the lock held."""
    with suppress(OSError):
        if os.fstat(fd).st_nlink == 0:
            del _PARKED[key]
            os.close(fd)


def _take(fd: int) -> bool:
    import fcntl

    try:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, _TWO + _SHARED, _START)
    except OSError:  # another process has them, or the drive gives no locks: either way nobody was shut out
        return False
    return True


def _index_shared(path: Path | str) -> bool:
    """Whether another process holds a lock in the index of the log beside ``path``. False when there is none or it cannot be told."""
    from src.safety.crypto_erase import _other_holder

    try:
        return bool(_other_holder(_descriptor(str(path) + "-shm")[0]))
    except OSError:
        return False


def _give_back(fd: int) -> None:
    """The file kept its name: the lock goes back to the shared one our own open connections count on having."""
    import fcntl

    with suppress(OSError):
        fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB, _SHARED, _START + _TWO)
        fcntl.lockf(fd, fcntl.LOCK_UN, _TWO, _START)


def _keep_locked() -> None:
    """The keeper thread: every replaced file stays locked until its time, then its descriptor is closed (and its space given back)."""
    global _keeper
    while True:
        with _LOCK:
            now = time.monotonic()
            for entry in tuple(_KEPT):
                fd, until = entry
                if now < until:
                    _take(fd)
                    continue
                _KEPT.remove(entry)
                with suppress(OSError):
                    os.close(fd)
            if not _KEPT:
                _keeper = None
                return
        time.sleep(_AGAIN_S)


def _keep(fd: int, key: tuple[int, int]) -> None:
    global _keeper
    with _LOCK:
        if _PARKED.get(key) == fd:
            del _PARKED[key]
        _KEPT.append((fd, time.monotonic() + KEEP_S))
        if _keeper is None:
            thread = threading.Thread(target=_keep_locked, name="oo-replaced-file-lock", daemon=True)
            try:
                thread.start()
            except RuntimeError:  # no thread to be had (the app is ending): the lock stands until the process ends
                _LOG.warning("the replaced database file stays locked until the app ends: no thread could be started")
                return
            _keeper = thread


class Held:
    """What :func:`others_shut_out` gives its body."""

    def __init__(self, fd: int | None) -> None:
        self._fd = fd

    def again(self) -> None:
        """Right before a step that cannot be shared: the lock, taken again in case one of our own closes dropped it. Raises
        :class:`LibraryOpenElsewhere` when another process came in meanwhile."""
        if self._fd is not None and not _take(self._fd):
            raise LibraryOpenElsewhere


@contextmanager
def others_shut_out(path: Path | str, *, wait_s: float | None = None) -> Iterator[Held]:
    """No other process uses the database file at ``path`` from here on, and none can. If the body gave the name to another file, the old
    one stays locked for :data:`KEEP_S`; if not, the lock is given back. Raises :class:`LibraryOpenElsewhere` after ``wait_s``
    (:data:`WAIT_S`) with nothing changed. A path with no file has nobody to shut out. On Windows it does nothing (see above)."""
    if os.name != "posix":
        yield Held(None)
        return
    try:
        fd, key = _descriptor(path)
    except FileNotFoundError:
        yield Held(None)
        return
    except OSError:
        raise LibraryOpenElsewhere from None
    until = time.monotonic() + (WAIT_S if wait_s is None else wait_s)
    while True:  # the guard-clause form (src/utils/interrupts.py)
        if _take(fd):
            if not _index_shared(path):
                break
            _give_back(fd)
        if time.monotonic() >= until:
            raise LibraryOpenElsewhere
        time.sleep(_TRY_S)
    try:
        yield Held(fd)
    finally:
        try:
            replaced = _key(path) != key
        except OSError:
            replaced = True  # the name is gone or cannot be read: the careful answer
        if replaced:
            _keep(fd, key)
        else:
            _give_back(fd)


def used_by_another_process(path: Path | str) -> bool:
    """Whether another process has a connection in use on the database file at ``path``, now. Looks only: takes no lock, and False where it
    cannot tell (no such file, a drive without shared locks). Never raises."""
    try:
        if os.name != "posix":
            return _windows_others(path)
        from src.safety.crypto_erase import _other_holder

        return bool(_other_holder(_descriptor(path)[0])) or _index_shared(path)
    except Exception:  # noqa: BLE001 - a look that fails says nothing; the swap's own lock is what protects
        return False


def still_used_by_another_process(path: Path | str) -> bool:
    """:func:`used_by_another_process` for :data:`WAIT_S` on end: a program that only looked at the file is not one that keeps it."""
    until = time.monotonic() + WAIT_S
    while True:  # the guard-clause form (src/utils/interrupts.py)
        if not used_by_another_process(path):
            return False
        if time.monotonic() >= until:
            return True
        time.sleep(_AGAIN_S)


def _windows_others(path: Path | str) -> bool:
    """Windows: whether the Restart Manager names a process other than this one that has the file open. It answers for the programs of
    this user without special rights. Nothing about them is read out but whether one of them is not us."""
    import ctypes
    from ctypes import wintypes

    class Process(ctypes.Structure):
        _fields_ = [
            ("pid", wintypes.DWORD), ("started", wintypes.FILETIME), ("app", wintypes.WCHAR * 256), ("service", wintypes.WCHAR * 64),
            ("kind", ctypes.c_int), ("status", wintypes.ULONG), ("session", wintypes.DWORD), ("restartable", wintypes.BOOL),
        ]

    manager = ctypes.WinDLL("rstrtmgr")  # type: ignore[attr-defined,unused-ignore]
    session = wintypes.DWORD()
    if manager.RmStartSession(ctypes.byref(session), 0, ctypes.create_unicode_buffer(33)) != 0:
        return False
    try:
        name = ctypes.c_wchar_p(os.path.abspath(path))
        if manager.RmRegisterResources(session, 1, ctypes.byref(name), 0, None, 0, None) != 0:
            return False
        room = 64
        needed, got, why = wintypes.UINT(), wintypes.UINT(room), wintypes.DWORD()
        found = (Process * room)()
        answer = manager.RmGetList(session, ctypes.byref(needed), ctypes.byref(got), found, ctypes.byref(why))
        if answer != 0:  # 234: more of them than there is room for, so not only this process
            return bool(answer == 234)
        return any(found[i].pid != os.getpid() for i in range(got.value))
    finally:
        manager.RmEndSession(session)


#: The dialog's look, at most every :data:`LOOK_S`: [when, which file, the answer].
LOOK_S = 5.0
_LOOKED: list[tuple[float, str, bool]] = []


def lately_used_by_another_process(path: Path | str) -> bool:
    """:func:`used_by_another_process` for a status that is read every second: the answer is up to :data:`LOOK_S` old."""
    now, name = time.monotonic(), str(path)
    last = _LOOKED[-1] if _LOOKED else None
    if last is not None and last[1] == name and now - last[0] < LOOK_S:
        return last[2]
    answer = used_by_another_process(path)
    _LOOKED[:] = [(now, name, answer)]
    return answer
