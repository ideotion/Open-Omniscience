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

WINDOWS needs no lock for way 2: a file another program has open cannot be replaced there (:func:`replace_unless_held` recognises that
refusal, which comes as "access denied"). Way 1 is left to the swap, which looks for a
log, and for a change of the file itself, right before every try. Who has the file open is asked of the system (the Restart Manager), for the dialogs only.

LIMITS. A program that opened the old file before the replace and first reads later than :data:`KEEP_S` after it, or after this process
has died. One of our own old connections closing in the very moment another program opens the file (until the lock is taken again). A
network drive that does not pass locks between computers. A Stop pressed while an import waits for the space of a replaced file is
seen when that wait ends (about a minute at most).
"""

from __future__ import annotations

import errno
import logging
import os
import stat
import threading
import time
from collections.abc import Callable, Iterator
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
#: Descriptors some :func:`others_shut_out` works with right now, and how many do: never closed by a look of another thread.
_USED: dict[int, int] = {}
#: Descriptors of replaced files: (descriptor, until when it is kept, which file it is).
_KEPT: list[tuple[int, float, tuple[int, int]]] = []
#: A second descriptor on a parked file (its name moved between the look and the open): only counted as ours until the process ends.
_SPARE: list[tuple[int, tuple[int, int]]] = []
_keeper: threading.Thread | None = None

#: Marks a descriptor of this module: nothing SQLite opens carries it, and on an ordinary file it has no effect.
_MARK = getattr(os, "O_NONBLOCK", 0)
_FLAGS = _MARK | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_BINARY", 0)
_NOT_WRITABLE = frozenset({errno.EACCES, errno.EPERM, errno.EROFS})


def _key(path: Path | str) -> tuple[int, int]:
    st = os.stat(path)
    return st.st_dev, st.st_ino


def _ours(fd: int, key: tuple[int, int]) -> bool:
    """Whether the number ``fd`` is still this module's descriptor on the file ``key``: a close by other code can hand a number on
    (row 335), and one that is not ours any more is neither locked nor closed here."""
    import fcntl

    try:
        st = os.fstat(fd)
        return (st.st_dev, st.st_ino) == key and bool(fcntl.fcntl(fd, fcntl.F_GETFL) & _MARK)
    except (OSError, ValueError):
        return False


def _descriptor_locked(path: str, *, follow: bool) -> tuple[int, tuple[int, int]]:
    """This process's one descriptor on the ordinary file at ``path``, and which file that is. Raises ``OSError``. ``_LOCK`` is held."""
    for old, parked in tuple(_PARKED.items()):
        _drop_if_deleted(old, parked)
    st = os.stat(path, follow_symlinks=follow)
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, "not an ordinary file")
    key = (st.st_dev, st.st_ino)
    held = _PARKED.get(key)
    if held is not None:
        if _ours(held, key):
            return held, key
        del _PARKED[key]
    flags = _FLAGS | (0 if follow else getattr(os, "O_NOFOLLOW", 0))
    try:
        fd = os.open(path, flags | os.O_RDWR)  # to lock for writing; nothing is read or written through it
    except OSError as exc:
        if exc.errno not in _NOT_WRITABLE:
            raise
        fd = os.open(path, flags | os.O_RDONLY)  # a file nobody may write: see :func:`_take`
    st = os.fstat(fd)
    # Kept even if the name moved to another file in between: a descriptor is never closed here, because closing one drops every lock
    # our own connections have on that file.
    key = (st.st_dev, st.st_ino)
    if key in _PARKED:
        _SPARE.append((_PARKED[key], key))
    _PARKED[key] = fd
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, "not an ordinary file")
    return fd, key


def _erasing() -> bool:
    from src import paths

    return bool(paths._ERASED)


def _drop_if_deleted(key: tuple[int, int], fd: int) -> None:
    """A parked file that has no name any more is nobody's database: its descriptor goes, and its space with it. ``_LOCK`` is held. Not
    while :func:`others_shut_out` works with it: the file a swap has just replaced has no name either, and its lock must stay. Nor once
    an erase has begun: a close would drop the locks the erase itself takes on the files it removed (R792)."""
    if fd in _USED or _erasing():
        return
    if not _ours(fd, key):
        del _PARKED[key]
        return
    with suppress(OSError):
        if os.fstat(fd).st_nlink == 0:
            del _PARKED[key]
            os.close(fd)


def descriptor_numbers() -> set[str]:
    """The numbers of this module's descriptors, each checked: they are no connections, and the counts of what this process has open on
    a store leave them out (``connect._parked_reader_numbers``)."""
    return {str(fd) for fd in held_files()}


def held_files() -> dict[int, tuple[int, int]]:
    """This module's descriptors, each checked, and the file each is on. NO LOCK: the erase asks it before it destroys the first key, and
    ``_LOCK`` may be held by a look at a drive that stopped answering. Each collection is copied in one step, and a descriptor that moves
    from one to another is in the new one before it leaves the old."""
    if os.name != "posix":
        return {}
    mine = [(fd, key) for key, fd in list(_PARKED.items())] + [(fd, key) for fd, _until, key in list(_KEPT)] + list(_SPARE)
    return {fd: key for fd, key in mine if _ours(fd, key)}


def _take(fd: int) -> bool:
    import fcntl

    try:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, _TWO + _SHARED, _START)
    except OSError as exc:
        if exc.errno == errno.EBADF:
            # A file this account may not write, opened for reading: it cannot be locked for writing, and another program of the account
            # cannot write it (or a log for it) either. Whoever has it open is still refused. LIMIT: a program of another account that may
            # write it, or an administrator's, is not kept out after this look.
            from src.safety.crypto_erase import _other_holder

            return _other_holder(fd) is False
        return False  # another process has them, or the drive gives no locks: either way nobody was shut out
    return True


def _seen_by_another(path: Path | str, side: str = "") -> bool:
    """Whether another process holds a lock on the file at ``path`` (``side``: on that file of its log). False when there is no such file
    or it cannot be told. Under ``_LOCK`` for the whole look, so no other thread closes the descriptor meanwhile."""
    from src.safety.crypto_erase import _other_holder

    try:
        real = os.path.realpath(path)
        with _LOCK:
            return bool(_other_holder(_descriptor_locked(real + side, follow=False)[0]))
    except OSError:
        return False


def _give_back(fd: int) -> None:
    """The file kept its name: the lock goes back to the shared one our own open connections count on having, or goes whole when this
    process has nothing else open on the file (a shared one left behind would read as a program that is there)."""
    import fcntl

    from src.database import connect

    with suppress(OSError):
        fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB, _SHARED, _START + _TWO)
        fcntl.lockf(fd, fcntl.LOCK_UN, _TWO, _START)
        st = os.fstat(fd)
        with connect._hdr_lock:
            if connect._opening_now_locked():  # its descriptor may come after the count: the shared lock stays
                return
            opened = connect._hdr_gen
        alone = connect._descriptors_on((st.st_dev, st.st_ino)) == 0
        with connect._hdr_lock:  # not if a connection was opened since the count: it may be on this file, and its lock would go
            if alone and connect._hdr_gen == opened and not connect._opening_now_locked():
                fcntl.lockf(fd, fcntl.LOCK_UN, _SHARED, _START + _TWO)


def _keep_locked() -> None:
    """The keeper thread: every replaced file stays locked until its time, then its descriptor is closed (and its space given back)."""
    global _keeper
    while True:
        with _LOCK:
            now = time.monotonic()
            for entry in tuple(_KEPT):
                fd, until, key = entry
                if not _ours(fd, key):
                    _KEPT.remove(entry)
                    continue
                if now < until or _erasing():  # an erase's own locks would go with the close
                    _take(fd)
                    continue
                _KEPT.remove(entry)
                with suppress(OSError):
                    os.close(fd)
            if not _KEPT:
                _keeper = None
                return
        time.sleep(_AGAIN_S)


def lock_again() -> None:
    """For a caller that has just opened and closed a replaced file itself (its close dropped the lock): every replaced file still kept is
    locked again now, not at the keeper's next round. Never raises."""
    if os.name != "posix":
        return
    with _LOCK:
        for fd, _until, key in _KEPT:
            if not _ours(fd, key):
                continue
            _take(fd)


def _done(fd: int, key: tuple[int, int], *, keep: bool) -> None:
    """The end of one :func:`others_shut_out`: the descriptor is no longer in use, and with ``keep`` it goes to the keeper, in one step."""
    global _keeper
    with _LOCK:
        left = _USED.get(fd, 1) - 1
        if left > 0:
            _USED[fd] = left
        else:
            _USED.pop(fd, None)
        if not keep:
            return
        _KEPT.append((fd, time.monotonic() + KEEP_S, key))  # first: see held_files
        if _PARKED.get(key) == fd:
            del _PARKED[key]
        if _erasing():  # an erase began while this file was being replaced, and could not find it by a name
            _erase_head(fd, key)
        if _keeper is None:
            thread = threading.Thread(target=_keep_locked, name="oo-replaced-file-lock", daemon=True)
            try:
                thread.start()
            except RuntimeError:  # no thread to be had (the app is ending): the lock stands until the process ends
                _LOG.warning("the replaced database file stays locked until the app ends: no thread could be started")
                return
            _keeper = thread


def wait_for_space(folder: Path | str, missing: int, should_stop: Callable[[], bool] | None = None) -> bool:
    """A room check that is about to refuse for want of ``missing`` bytes: whether replaced files without a name held at least that much on
    the drive of ``folder`` and have now let it go (at most :data:`KEEP_S`, or until ``should_stop``). False at once when waiting would not help. The caller
    measures again either way: one may have been let go right after its first look."""
    if os.name != "posix":
        return False
    try:
        drive = os.stat(folder).st_dev
    except OSError:
        return False
    from src.database.connect import _sweep

    if not 0 < missing <= _space_held(drive):
        with suppress(Exception):
            _sweep()  # the look may just have let a deleted file go: its header readers with it
        return False
    until = time.monotonic() + KEEP_S + 5
    while True:  # the guard-clause form (src/utils/interrupts.py)
        if time.monotonic() >= until or not _space_held(drive) or (should_stop is not None and should_stop()):
            break
        time.sleep(_AGAIN_S)
    # The header readers kept on the same file (R789) stay while ours is open on it; now nothing holds them.
    with suppress(Exception):
        _sweep()
    return True


def _space_held(drive: int) -> int:
    held = 0
    with _LOCK:
        for old, parked in tuple(_PARKED.items()):
            _drop_if_deleted(old, parked)  # deleted by the app since: nothing to wait for
        for fd, _until, key in _KEPT:
            if key[0] != drive or not _ours(fd, key):
                continue
            st = os.fstat(fd)
            if st.st_nlink:
                continue
            held += max(st.st_blocks * 512, st.st_size)  # blocks still to be written count in the free space, not in st_blocks
    return held


def erase_kept() -> None:
    """For the erase (panic wipe, uninstall): a replaced library this module still has open has no name the erase could reach it by. Its
    first pages, the salt included, are overwritten. A file with a name is the erase's own to find. Nothing is closed here
    (:func:`let_go_deleted`). It never holds the erase up: a lock another thread keeps (a drive that stopped answering) is waited for one
    second. Never raises."""
    if os.name != "posix":
        return
    with suppress(Exception), _briefly() as ours:
        if ours:
            for fd, key in [(fd, key) for key, fd in _PARKED.items()] + [(fd, key) for fd, _until, key in _KEPT]:
                _erase_head(fd, key)


def let_go_deleted() -> None:
    """After the erase has let its own descriptors go: ours on the files it removed, so an overwrite of the free space reaches them. Not
    those a swap still works with. Never raises."""
    if os.name != "posix":
        return
    with suppress(Exception), _briefly() as ours:
        if ours:
            for key, fd in tuple(_PARKED.items()):
                if fd in _USED or not _nameless(fd, key):
                    continue
                del _PARKED[key]
                os.close(fd)
            for entry in tuple(_KEPT):
                if not _nameless(entry[0], entry[2]):
                    continue
                _KEPT.remove(entry)
                os.close(entry[0])


@contextmanager
def _briefly() -> Iterator[bool]:
    ours = False
    try:
        ours = _LOCK.acquire(timeout=1.0)
        yield ours
    finally:
        if ours:
            _LOCK.release()


def _nameless(fd: int, key: tuple[int, int]) -> bool:
    return _ours(fd, key) and os.fstat(fd).st_nlink == 0


def _erase_head(fd: int, key: tuple[int, int]) -> None:
    with suppress(OSError):
        if _nameless(fd, key):
            os.pwrite(fd, os.urandom(min(os.fstat(fd).st_size, _HEAD)), 0)
            os.fsync(fd)


#: How much of a kept file's start :func:`erase_kept` overwrites: the largest page SQLite has.
_HEAD = 65536


class Held:
    """What :func:`others_shut_out` gives its body."""

    def __init__(self, fd: int | None, path: Path | str = "") -> None:
        self._fd, self._path = fd, path

    def again(self) -> None:
        """Right before a step that cannot be shared: the lock, taken again in case one of our own closes dropped it. Raises
        :class:`LibraryOpenElsewhere` when another process came in meanwhile; the index is asked too, for one that came in and lost its
        own lock in the main file since."""
        if self._fd is not None and (not _take(self._fd) or _seen_by_another(self._path, "-shm")):
            raise LibraryOpenElsewhere


def _begin(path: Path | str) -> tuple[int, tuple[int, int]]:
    with _LOCK:
        fd, key = _descriptor_locked(os.fspath(path), follow=True)
        _USED[fd] = _USED.get(fd, 0) + 1
        return fd, key


@contextmanager
def others_shut_out(path: Path | str, *, wait_s: float | None = None) -> Iterator[Held]:
    """No other process uses the database file at ``path`` from here on, and none can. If the body gave the name to another file, the old
    one stays locked for :data:`KEEP_S`; if not, the lock is given back. Raises :class:`LibraryOpenElsewhere` after ``wait_s``
    (:data:`WAIT_S`) with nothing changed. A path with no file has nobody to shut out. On Windows it does nothing (see above)."""
    if os.name != "posix":
        yield Held(None)
        return
    try:
        fd, key = _begin(path)
    except FileNotFoundError:
        yield Held(None)
        return
    except OSError:
        raise LibraryOpenElsewhere from None
    keep = taken = False
    try:
        until = time.monotonic() + (WAIT_S if wait_s is None else wait_s)
        while True:  # the guard-clause form (src/utils/interrupts.py)
            if _take(fd):
                if not _seen_by_another(path, "-shm"):
                    break
                _give_back(fd)
            if time.monotonic() >= until:
                raise LibraryOpenElsewhere
            time.sleep(_TRY_S)
        taken = True
        yield Held(fd, path)
    finally:
        if taken:
            try:
                keep = _key(path) != key
            except OSError:
                keep = True  # the name is gone or cannot be read: the careful answer
            if not keep:
                _give_back(fd)
        _done(fd, key, keep=keep)


#: Windows: "access denied", and "another program has it open". The replace of an open file is refused with the first (measured 2026-12-29).
_DENIED, _HELD = 5, 32
#: How long a denied replace is tried again when nobody can be seen on the file: a program that only looked is gone by then (as row 1063).
PASSING_S = 2.0


def _open_somewhere(path: Path) -> bool:
    """Windows: whether anybody, this process too, has the file open now. It is asked for by opening it without sharing, for a moment."""
    from src.monitoring.windows_locks import _exclusive_open_probe

    return _exclusive_open_probe(path).get("winerror") in (_HELD, 33)


def seen_as(path: Path) -> tuple[int, ...] | None:
    """What a file looks like from outside: which one it is, its size, and when it was last written. None: there is none. Empty: it cannot
    be told, which :func:`still_as` never takes for unchanged."""
    try:
        now = os.stat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return ()
    return (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns)


def still_as(path: Path, before: tuple[int, ...] | None) -> bool:
    """Whether nobody wrote to the file since ``before``. Asked before every try of a replace: where the lock step does nothing (Windows), a
    program may save and close between two tries, and what it saved is then in the old file only, with no log left to show it."""
    return before != () and seen_as(path) == before


def replace_unless_held(replace: Callable[[], object], target: Path, look_again: Callable[[], None]) -> None:
    """Run ``replace``, which moves a file onto ``target``. Windows refuses that with the same code for a file that is open and for one that
    may not be written, and the callers wait out, or say in their own words, only the first. So a denied one is asked about: when the file is
    open, the error leaves here with the code that says so. When nobody is seen on it, it is tried again for :data:`PASSING_S`
    (``look_again`` before each try: the swap's own looks) and then raised as it came. Any other error is raised at once."""
    until = time.monotonic() + PASSING_S
    while True:
        try:
            replace()
            break  # a wait loop ends on a break (R161 to R165)
        except OSError as refused:
            if getattr(refused, "winerror", None) != _DENIED:
                raise
            if _open_somewhere(target):
                refused.winerror = _HELD  # type: ignore[attr-defined,unused-ignore]
                raise
            if time.monotonic() >= until:
                raise
        time.sleep(_TRY_S)
        look_again()


def used_by_another_process(path: Path | str) -> bool:
    """Whether another process has a connection in use on the database file at ``path``, now. Looks only: takes no lock, and False where it
    cannot tell (no such file, a drive without shared locks). Never raises."""
    try:
        if os.name != "posix":
            return _windows_look(path)
        return _seen_by_another(path) or _seen_by_another(path, "-shm")
    except Exception:  # noqa: BLE001 - a look that fails says nothing; the swap's own lock is what protects
        return False


def still_used_by_another_process(path: Path | str) -> bool:
    """:func:`used_by_another_process` for :data:`WAIT_S` on end: a program that only looked at the file is not one that keeps it."""
    if os.name != "posix":
        if not used_by_another_process(path):
            return False
        time.sleep(WAIT_S)
        _WINDOWS_LOOKED.clear()
        return used_by_another_process(path)
    until = time.monotonic() + WAIT_S
    while True:  # the guard-clause form (src/utils/interrupts.py)
        if not used_by_another_process(path):
            return False
        if time.monotonic() >= until:
            return True
        time.sleep(_AGAIN_S)


#: Windows: [when, which file, the answer]. Every question to the Restart Manager writes two lines in the system's event log and keeps the
#: file's path in the user's registry while it runs (Microsoft's own bookkeeping), so a wait of hours asks it at most this often: what is said may be
#: that old, and a swap waits that much longer at most. No swap relies on it.
_WINDOWS_LOOK_S = 30.0
_WINDOWS_LOOKED: list[tuple[float, str, bool]] = []


def _windows_look(path: Path | str) -> bool:
    now, name = time.monotonic(), str(path)
    last = _WINDOWS_LOOKED[-1] if _WINDOWS_LOOKED else None
    if last is not None and last[1] == name and now - last[0] < _WINDOWS_LOOK_S:
        return last[2]
    answer = _windows_others(path)
    _WINDOWS_LOOKED[:] = [(now, name, answer)]
    return answer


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
