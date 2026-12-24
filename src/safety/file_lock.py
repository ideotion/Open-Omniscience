"""
Cross-process lock and atomic replace for the files several servers share (R176).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Before: a file the server appends to, trims or rewrites (a journal, a ledger, a state file) was protected only by a lock inside ONE process, and about sixty of them
were rewritten through one fixed ``<name>.tmp``. Two servers on one data folder (R176 allows that) could lose an appended line to the other's trim, or leave a
half file when both wrote the one temp name.

Now a writer takes :func:`file_lock` on ``<name>.lock`` (a sidecar that is never deleted, so there is no stale-lock case: the kernel releases the lock when the
holder ends by any means) and replaces the file through :func:`atomic_replace` (a temp named for the process and the thread, flushed, then ``os.replace``, then the folder flushed where the platform can). An
append takes the lock SHARED (appends of one line do not tear on the filesystems measured, and a trim waits for them); a trim or a read-modify-write takes it
EXCLUSIVE.

What it does not do: it does not stop two servers doing the same JOB twice, or fighting over one job's state; the database write gates stay per process (R176).
Where the filesystem cannot lock (some network and FUSE mounts) the section runs UNLOCKED with a unique temp and ONE warning that names the file and says so.
Windows (``msvcrt.locking``, exclusive only, polled with ``LK_NBLCK`` because ``LK_LOCK`` has a hidden ten-second give-up) was written from its documentation and
never run here. There is no fixed timeout: a wait ends when the holder lets go, unless the caller gives a ``patience`` (row 1492: what a start or a stop of the
app waits on must end, also when another program holds the file for good); :func:`stats` reports the longest wait and hold seen per file name so a test can
pin them.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import os
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from src.utils.drive_flush import drive_flush
from src.utils.interrupts import wait as _wait

#: How long a waiter sleeps between two non-blocking attempts at the operating-system lock, in seconds. It is a poll interval, not a limit: a wait has no end
#: but the holder letting go, or the caller's own ``patience``. 50 ms keeps a waiter's cost under a thousandth of a core.
_POLL_S = 0.05
_SIDECAR = ".lock"
#: The youngest a temp may be and still be removed by :func:`sweep_dead_temps`, in seconds of its last modification (R287 L1). A pid is judged only inside this
#: host's pid namespace, so a writer in a container or on another machine sharing the folder looks dead by pid while its copy is in flight. A copy is in flight
#: from its open to its swap; the longest write-to-swap is measured per file name (``max_swap_s`` in :func:`stats`) and pinned far under this bound by
#: ``tests/test_file_lock.py`` (measured 2026-11-08 in the sandbox: 0.05 s for 32 MiB flushed, 0.35 s for 256 MiB;
#: a disk at 30 MB/s would take about 9 s for the 256 MiB). An hour costs only that a dead writer's copy waits an hour to be
#: swept. It is not a wait and nothing blocks on it.
SWEEP_MIN_AGE_S = 3600.0

_UNLOCKED_WARNED: set[str] = set()
_DIR_FLUSH_SKIPPED: dict[str, int] = {}
_STATS: dict[str, dict[str, float]] = {}
#: Re-entrant (R144): the garbage collector can run a finalizer at any allocation, the finalizer may log, and the journal's write takes :func:`file_lock` on
#: the thread that already holds this lock. What that re-entry may do is limited by :func:`_registry` (see there).
_REGISTRY_LOCK = threading.RLock()
_IN_REGISTRY = threading.local()


@dataclass
class _Local:
    """What this process knows of one lock file: how many hold it and in which mode.

    ``lock`` is the plain lock under ``cond`` and the one a section ENTERS (R144): ``Condition.__enter__`` and ``__exit__`` are Python frames, and an interrupt that
    lands in them leaves the lock owned; ``with lock:`` is one bytecode. ``cond`` is only waited on and notified, with ``lock`` held."""

    lock: threading.RLock
    cond: threading.Condition
    writer: int | None = None  # thread ident of the exclusive holder
    reader_threads: set[int] | None = None


_LOCALS: dict[str, _Local] = {}


@dataclass
class Held:
    """What :func:`file_lock` yields: whether the operating-system lock is really held. ``reason`` says why not."""

    locked: bool
    reason: str | None = None


@contextlib.contextmanager
def _registry() -> Iterator[None]:
    """Hold the registry lock for the body. A statistic noted by the SAME thread while the body runs (a finalizer's log record reaching :func:`file_lock`) is held
    and applied once the lock is let go, so no walk over ``_STATS`` is ever changed under its feet; the other sections stay correct under re-entry on their own
    (``_local`` registers with ``setdefault``, ``_warn_unlocked`` and ``_sweep_due`` can at worst do their harmless thing twice)."""
    outermost = False
    try:
        with _REGISTRY_LOCK:
            outermost = not getattr(_IN_REGISTRY, "busy", False)
            if outermost:
                _IN_REGISTRY.busy, _IN_REGISTRY.pending = True, []
            yield
    finally:
        if outermost:
            held, _IN_REGISTRY.pending, _IN_REGISTRY.busy = _IN_REGISTRY.pending, [], False
            for name, field, seconds in held:
                _note(name, field, seconds)


def _local(key: str) -> _Local:
    with _registry():
        got = _LOCALS.get(key)
        if got is None:
            # ``setdefault`` and not a check then a set: a finalizer's re-entry may have registered this key while the object above was being built, and two
            # objects for one lock file would let two threads hold it at once.
            lock = threading.RLock()
            got = _LOCALS.setdefault(key, _Local(lock=lock, cond=threading.Condition(lock), reader_threads=set()))
        return got


def _contended(fault: OSError) -> bool:
    return isinstance(fault, BlockingIOError) or fault.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK)


def _fsync_unsupported(fault: OSError) -> bool:
    return fault.errno in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS)


def _try_os_lock(fd: int, shared: bool) -> None:
    """One non-blocking attempt. Raises a contention ``OSError`` when another process holds it, any other ``OSError`` when the filesystem cannot lock."""
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]  # exclusive only: a "shared" section is exclusive here
    else:
        import fcntl

        fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)


def _release_os_lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _warn_unlocked(path: Path, why: str) -> None:
    """One warning per file NAME. The name only, never the folder: a path can carry a user name, and the warning must carry nothing else."""
    name = path.name
    with _registry():
        if name in _UNLOCKED_WARNED:
            return
        _UNLOCKED_WARNED.add(name)
    # To stderr, not through ``logging``: the journal's own handler writes THIS file, so a warning about it would re-enter the section that raised it.
    with contextlib.suppress(Exception):
        sys.stderr.write(f"file lock: {name} runs UNLOCKED ({why}); a second server on this folder could lose a line to it\n")
        sys.stderr.flush()


def directory_flush_skips() -> dict[str, int]:
    """How many replaces did not flush their folder's entry, by the reason (a platform or filesystem that cannot, a folder that could not be opened). Empty
    when every replace that asked for it was flushed."""
    with _registry():
        return dict(_DIR_FLUSH_SKIPPED)


def _skip_directory_flush(why: str) -> None:
    """Count a replace whose folder entry was not flushed, and say so ONCE per reason on stderr (not through ``logging``, for the reason ``_warn_unlocked``
    gives). The reason names the cause and never a path."""
    with _registry():
        first = why not in _DIR_FLUSH_SKIPPED
        _DIR_FLUSH_SKIPPED[why] = _DIR_FLUSH_SKIPPED.get(why, 0) + 1
    if first:
        with contextlib.suppress(Exception):
            sys.stderr.write(f"file lock: a replaced file's folder entry is not flushed to disk ({why}); a power cut right after a replace can bring the old file back\n")
            sys.stderr.flush()


def _flush_directory(path: Path, *, drive: bool = True) -> None:
    """Flush the folder that holds ``path`` so the rename ``os.replace`` just did survives a power cut (audit 0.5.0 A-030): the data was flushed before the
    move, but the move itself is a change to the folder, and until the folder is flushed the old file can come back. POSIX only; where the platform or the
    filesystem cannot, the replace stands and :func:`_skip_directory_flush` names why. Any other failure (EIO, a full disk reported only here) is raised, as the
    file's own flush does: the new file is then in place and may not survive a power cut, which the caller is told."""
    flush_folder(path.parent, drive=drive)


def flush_folder(folder: Path, *, drive: bool = True) -> bool:
    """Flush ``folder`` itself, so a rename, link or unlink done in it survives a power cut; ``True`` only when the folder WAS flushed. The rules
    of :func:`_flush_directory`, which calls this: POSIX only, a platform or filesystem that cannot is named once and passes (``False``), any other
    failure is raised. Also used for the private key files (``src/custody/keyfile.py``), whose names change by ``os.replace``, ``os.link`` and
    ``os.unlink`` and never through :func:`atomic_replace`, and which must know whether the rename is on disk before they overwrite what it freed.
    ``True`` is the folder's ``fsync``; on macOS a filesystem that refuses the drive-cache flush after it (row 1074) is counted by
    :func:`src.utils.drive_flush.drive_flush_skips` and named once, and does not make this ``False``: the bool keeps the meaning its callers
    were written for. ``drive=False`` skips the drive-cache flush, for a record that is rebuilt anyway."""
    if sys.platform == "win32":
        _skip_directory_flush("this build does not flush a folder on windows")
        return False
    fd: int | None = None
    try:
        try:
            fd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError as fault:
            _skip_directory_flush(f"the folder could not be opened: {type(fault).__name__}")
            return False
        try:
            os.fsync(fd)
            if drive:
                drive_flush(fd)  # row 1074: on macOS, the drive's own cache too
        except OSError as fault:
            if not _fsync_unsupported(fault):
                raise
            _skip_directory_flush(f"the filesystem cannot flush a folder: {errno.errorcode.get(fault.errno or 0, 'unknown')}")
            return False
        return True
    finally:
        if fd is not None:
            os.close(fd)


def _note(name: str, field: str, seconds: float) -> None:
    if getattr(_IN_REGISTRY, "busy", False):
        _IN_REGISTRY.pending.append((name, field, seconds))
        return
    with _registry():
        row = _STATS.setdefault(name, {"max_wait_s": 0.0, "max_hold_s": 0.0})
        if seconds > row.get(field, 0.0):
            row[field] = seconds


def stats() -> dict[str, dict[str, float]]:
    """The longest wait and the longest hold seen per file name since the process began (seconds), and ``max_swap_s``, the longest
    :func:`atomic_replace` from opening its temp to the swap. A row is absent until a lock on that file was taken or the file was replaced."""
    with _registry():
        return {k: dict(v) for k, v in _STATS.items()}


def _take_back(sidecar: Path, fd: int, *, folder: bool) -> int | None:
    """Row 1359: an erase of the folder began while the sidecar was being made, and may have listed the folder before the file was in it: take the file away again, and
    with ``folder`` the folder too when it is empty (this lock had just made it: its ``mkdir`` crossed the end of the erase). Only the very file just opened, and only an empty one. The descriptor is closed; ``None``."""
    from src.paths import erase_owned

    with contextlib.suppress(OSError), erase_owned():
        mine = os.fstat(fd)
        os.close(fd)  # before the unlink: Windows removes no open file
        found = os.lstat(sidecar)
        if (found.st_dev, found.st_ino, found.st_size) == (mine.st_dev, mine.st_ino, 0):
            os.unlink(sidecar)
            if folder:
                os.rmdir(sidecar.parent)  # refused by the system while anything is in it
    return None


def _out_of_patience(path: Path, patience: float) -> TimeoutError:
    return TimeoutError(f"{path.name} has been locked by another program for {patience:.0f} s")  # the name only: a path can carry a user name


@contextlib.contextmanager
def file_lock(path: Path, *, shared: bool = False, create_folder: bool = True, patience: float | None = None) -> Iterator[Held]:
    """Hold ``<path>.lock`` for the body: exclusive by default, shared with ``shared=True`` (appends). Not re-entrant: taking it again in the same thread raises
    ``RuntimeError`` rather than deadlocking.

    Everything that can fail is inside the ``try`` that releases, and the in-process gate is entered through the plain lock under its Condition, never
    through the Condition (R144). MEASURED with real SIGALRM interrupts, one per call, CPython 3.13.14, 20 s each (``scripts/signal_leak_probe.py gate_file_lock``
    and ``gate_file_lock_contended``): 0 of 65,901 interrupts left the lock owned with the file free and 0 of 66,074 with another thread holding it, with no
    ``RuntimeError`` taking an interrupt's place; the ``with <Condition>`` form this replaced left 18 of 66,290 and 5 of 65,998 owned, and 7 of the second became a
    ``RuntimeError`` (audit 0.5.0 A-005). The probe is the claim: re-run it on any new interpreter.

    R802: a file in a folder an erase in this process has started on is refused (``DataFolderErased``) before anything is taken or made, and
    ``create_folder=False`` (the error journal's) never makes a missing folder for the sidecar: the lock is then not taken and the caller's own open fails.

    ``patience``: the longest wait, in seconds, after which ``TimeoutError`` (an ``OSError``) is raised and the body does not run. Without it the wait has no end."""
    from src.paths import DataFolderErased, erased_folder_of, refuse_if_erased

    refuse_if_erased(path)
    path = Path(path)
    me = threading.get_ident()
    loc: _Local | None = None
    fd: int | None = None
    held: Held | None = None
    entering = False  # set before this thread's mark goes into the gate; what to give back is read from the gate itself, so no line between can strand it
    began = time.perf_counter()
    got_at = began
    try:
        sidecar = path.with_name(path.name + _SIDECAR)
        loc = _local(os.path.realpath(sidecar))  # one key per file, whatever spelling of its path (relative, or through a symlink) a caller used
        held = Held(locked=False, reason="not taken")
        with loc.lock:
            # ``while True: if not <wanted>: break``, not ``while <wanted>:`` (R161): on CPython 3.13 the back-edge of the second sits outside the ``with``'s exception-table entry
            while True:
                if loc.writer == me or (loc.reader_threads is not None and me in loc.reader_threads):
                    raise RuntimeError("file_lock is not re-entrant: this thread already holds it")
                if loc.writer is None and (shared or not loc.reader_threads):
                    break
                if patience is not None and time.perf_counter() - began >= patience:
                    raise _out_of_patience(path, patience)
                _wait(loc.cond, loc.lock, _POLL_S)
            entering = True
            if shared:
                assert loc.reader_threads is not None
                loc.reader_threads.add(me)
            else:
                loc.writer = me
        made = False
        try:
            if create_folder:
                made = not path.parent.is_dir()
                path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(sidecar, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)  # not inheritable (PEP 446)
        except DataFolderErased:
            raise  # an erase that began since the look above (row 1359): refused as there, never run without the lock
        except OSError as fault:
            held = Held(locked=False, reason=f"the lock file could not be opened ({type(fault).__name__})")
            _warn_unlocked(path, held.reason or "")
        if fd is not None and erased_folder_of(path):
            try:
                refuse_if_erased(path)  # row 1359: once more, now that the sidecar is there. The erase says it began BEFORE it lists the folder, so it or this sees the file.
            except DataFolderErased:
                fd = _take_back(sidecar, fd, folder=made)
                raise
        if fd is not None:
            while True:
                try:
                    _try_os_lock(fd, shared)
                    held = Held(locked=True)
                    break
                except OSError as fault:
                    if not _contended(fault):
                        held = Held(locked=False, reason=f"the filesystem could not lock ({type(fault).__name__})")
                        _warn_unlocked(path, held.reason or "")
                        break
                if patience is not None and time.perf_counter() - began >= patience:
                    raise _out_of_patience(path, patience)
                time.sleep(_POLL_S)
        got_at = time.perf_counter()
        _note(path.name, "max_wait_s", got_at - began)
        yield held
    finally:
        # Give back first, count after: the count takes the registry lock and allocates, and an interrupt there must not be able to leave a lock held.
        try:
            if fd is not None:
                if held is not None and held.locked:
                    with contextlib.suppress(OSError):
                        _release_os_lock(fd)
                with contextlib.suppress(OSError):
                    os.close(fd)
        finally:
            if entering and loc is not None:
                with loc.lock:
                    if loc.writer == me:
                        loc.writer = None
                    if loc.reader_threads is not None:
                        loc.reader_threads.discard(me)
                    loc.cond.notify_all()
        _note(path.name, "max_hold_s", time.perf_counter() - got_at)


def temp_name(path: Path) -> Path:
    """``<name>.tmp.<pid>.<thread>``: no two writers share one, and the owner can be told from the name."""
    return path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")


def sweep_dead_temps(path: Path) -> None:
    """Remove ``<name>.tmp.<pid>.<thread>`` left by a process that no longer runs. Where that cannot be told (no psutil) nothing is removed.

    A copy is removed only when it was last modified at least :data:`SWEEP_MIN_AGE_S` ago AND its owner is gone: its pid does not exist here, or the pid is
    this process's own and the copy is older than this process (a predecessor that got the same pid, as a container's server does, and was killed at the swap:
    R287 L2). The age test is what keeps a live writer in another pid namespace or on another machine safe (R287 L1): its pid means nothing here.
    Stated limits: the age is this host's clock against an mtime another clock may have set (a NAS or file server, an SMB client that stamps on close). So a
    sweeper whose clock runs ahead of the folder's by more than the bound (a machine keeping its hardware clock in local time is off by whole hours), a forward
    clock step of more than the bound during one write, or a writer stopped for longer than the bound (a suspended VM on a shared folder) can still lose that
    one write to a peer's sweep; its ``os.replace`` then raises and the old file stays whole. A clock BEHIND the folder's only keeps copies longer."""
    try:
        import psutil

        now = time.time()
        me = os.getpid()
        my_start: float | None = None
        for old in path.parent.glob(path.name + ".tmp.*"):
            pid = old.name.rsplit(".tmp.", 1)[1].split(".")[0]
            if not pid.isdigit():
                continue
            try:
                mtime = old.stat().st_mtime
            except OSError:
                continue  # gone already, or unreadable: never a reason to remove
            if now - mtime < SWEEP_MIN_AGE_S:
                continue
            if int(pid) == me:
                if my_start is None:
                    my_start = psutil.Process().create_time()
                if mtime < my_start:
                    old.unlink(missing_ok=True)
            elif not psutil.pid_exists(int(pid)):
                old.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001, S110 - a sweep never breaks the writer
        pass


_SWEPT_AT: dict[str, float] = {}


def _sweep_due(path: Path, every_s: float) -> bool:
    now = time.perf_counter()
    key = str(path)
    with _registry():
        last = _SWEPT_AT.get(key)
        if last is not None and now - last < every_s:
            return False
        _SWEPT_AT[key] = now
        return True


#: Row 1063 (audit D4-12): Windows refuses to replace a file another program holds open without delete sharing (an indexer, an
#: antivirus scan, a backup tool), with ERROR_ACCESS_DENIED (5) or ERROR_SHARING_VIOLATION (32). Such a hold is usually brief, so
#: the move is tried again for at most this long, then the last error is raised (the temp is removed and the old file stays whole).
_REPLACE_RETRY_S = 2.0
_REPLACE_RETRY_WINERRORS = (5, 32)


def _replace_with_retry(tmp: Path, path: Path, retry_s: float) -> None:
    """``os.replace(tmp, path)``, tried again on Windows for up to ``retry_s`` while the target is held (see :data:`_REPLACE_RETRY_S`)."""
    deadline = time.monotonic() + retry_s
    delay = 0.02
    while True:
        try:
            os.replace(tmp, path)
            break  # R161-R165: a wait loop ends on a break
        except OSError as fault:
            if getattr(fault, "winerror", None) not in _REPLACE_RETRY_WINERRORS or time.monotonic() + delay > deadline:
                raise
        time.sleep(delay)
        delay = min(delay * 2, 0.25)


def atomic_replace(
    path: Path,
    data: str | bytes,
    *,
    encoding: str = "utf-8",
    newline: str | None = None,
    fsync: bool = True,
    sweep_every_s: float = 0.0,
    drive: bool = True,
    replace_retry_s: float | None = None,
) -> None:
    """Write ``data`` to a unique temp beside ``path``, flush it, move it over ``path`` and flush the folder. The caller holds :func:`file_lock` when the new
    content depends on the old. A failure before the move leaves the old file whole and removes the temp; one of the folder's flush, after the move, is raised
    with the new file already in place (see :func:`_flush_directory`). ``fsync=False`` is for a state file rewritten every few seconds that is rebuilt after a
    power cut anyway: neither the file nor its folder is flushed. ``sweep_every_s`` limits the dead-temp sweep to once per that many seconds per file (0: after
    every replace). ``drive=False`` keeps the ``fsync`` but skips macOS's drive-cache flush (row 1074), for a small record written per batch that
    is rebuilt or swept anyway, where the flush (tens of ms on an external drive) would buy nothing. On Windows the move may wait up to
    :data:`_REPLACE_RETRY_S` while another program holds the target (row 1063), and any lock the caller holds is held that long too; a refusal that
    never clears (a read-only file, a denied permission) is raised after that wait. ``replace_retry_s`` overrides that wait for a caller that bounds its
    own retries under a lock (0: one try)."""
    from src.paths import refuse_if_erased

    refuse_if_erased(path)  # R802: never a temp, or a file, in a folder an erase in this process has started on
    path = Path(path)
    tmp = temp_name(path)
    began = time.perf_counter()
    try:
        fh: IO[Any] = tmp.open("wb") if isinstance(data, bytes) else tmp.open("w", encoding=encoding, newline=newline)
        with fh as f:
            f.write(data)
            f.flush()
            if fsync:
                try:
                    os.fsync(f.fileno())
                    if drive:
                        drive_flush(f.fileno())  # row 1074: on macOS, the drive's own cache too
                except OSError as fault:
                    # A filesystem that has no fsync (EINVAL, ENOTSUP) cannot promise it; any other failure (EIO, a full disk reported only here) means the data is
                    # NOT on disk, and renaming it over the good file would replace it with something that may read back empty.
                    if not _fsync_unsupported(fault):
                        raise
        _replace_with_retry(tmp, path, _REPLACE_RETRY_S if replace_retry_s is None else replace_retry_s)
        swap_s = time.perf_counter() - began
        if fsync:
            _flush_directory(path, drive=drive)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _note(path.name, "max_swap_s", swap_s)
    if _sweep_due(path, sweep_every_s):
        sweep_dead_temps(path)


def locked_append(path: Path, text: str, *, encoding: str = "utf-8", newline: str | None = None, create_folder: bool = True) -> None:
    """Append ``text`` under a SHARED lock (a trim holds it exclusive, so no append lands between the trim's read and its swap). ``create_folder`` as
    :func:`file_lock`'s."""
    path = Path(path)
    with file_lock(path, shared=True, create_folder=create_folder), path.open("a", encoding=encoding, newline=newline) as f:
        f.write(text)


def holding(path_of):
    """Decorator: run the function inside :func:`file_lock` on ``path_of()``, for a read-change-write that is one section (the lock is taken per call, so a test that
    redirects the path is followed). Not re-entrant: a decorated function must not call another that is decorated for the same file."""

    def wrap(fn):
        @functools.wraps(fn)
        def inner(*args, **kwargs):
            with file_lock(path_of()):
                return fn(*args, **kwargs)

        return inner

    return wrap
