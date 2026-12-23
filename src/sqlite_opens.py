"""Row 1021 (R1062): which SQLite files this process has opened through the standard library, and whether every such open is
known to be closed again.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Two SQLite libraries in one process (the standard library's ``sqlite3`` and ``sqlcipher3``) do not see each other's POSIX locks:
a ``sqlcipher3`` connection on a file a standard-library connection holds open can truncate its ``-shm`` under it or remove its
``-wal`` (rows 1017, 1018, 1020). Since row 1020 the encryption therefore never lets ``sqlcipher3`` read a live plaintext store:
the standard library copies it first, which needs room for a third copy. Row 1021 gets back to two copies where it can be PROVEN
that no standard-library connection to the store is open: this module is that proof.

The interpreter raises an audit event for every ``sqlite3.connect`` (with the name it opens) and another once the connection
exists (with the connection object). The hook installed here, at the first import of ``src``, before anything of the app can
open a file, records every file opened that way, by resolved path and by device and inode:

* an open made inside :func:`own_opens` (the encryption's own snapshot and checks, on the thread that runs them) is kept with its
  connection object until the scope ends, and counts as closed only when that object then says it is closed;
* any other open marks its file as possibly still open, for the rest of the process (a connection's close raises no event);
* an open whose target cannot be told, or a ``sqlite3`` module already imported before this hook (opens before it are unknown),
  makes every file unproven.

:func:`refusing` holds a file shut to the standard library while ``sqlcipher3`` reads it: an open of it raises instead of
reaching SQLite. The proof and the hold are taken under one lock, so no open slips in between.

Not every way into a file raises an event: an ``ATTACH DATABASE`` from a standard-library connection on another file does not,
nor does a library that is not the standard one (apsw, an extension), and a connection closed while one of its statements is
still unfinished keeps its descriptor until that statement is collected. So the proof also asks the system: on Linux
(``/proc/self/fd``) and macOS (``/dev/fd``) no descriptor of this process may be the store, its ``-wal`` or its ``-shm``
(device and inode); a POSIX system where that list cannot be read proves nothing. Windows has no such list, and does not need
it for what this guards: there SQLite locks through byte-range locks on each handle, which the two libraries see across handles
in one process; the hazard is POSIX's per-process advisory locks. Opens in another interpreter of the process (a
subinterpreter, none in this app) raise their events there, not here.

``sqlcipher3`` opens raise no event and are not recorded: they are the same library as the export, which sees its own locks.
Nothing here opens a file, and nothing records a path anywhere but in memory.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
from collections.abc import Iterator
from typing import Any

_LOCK = threading.Lock()
_INSTALLED = False
#: True when opens may have been made that this hook did not see (``sqlite3`` imported first) or could not place.
_BLIND = False
#: Files a standard-library connection may still have open: ``("p", realpath)`` and ``("i", device, inode)`` keys.
_MAYBE_OPEN: set[tuple] = set()
#: Files no standard-library open may reach right now (their keys), each with how many holds ask for it.
_REFUSED: dict[tuple, int] = {}
#: How many opens :func:`refusing` turned away (for tests and the log; never a path).
REFUSED_COUNT = 0
_LOCAL = threading.local()


class OpenRefused(RuntimeError):
    """A standard-library open of a file that is being encrypted right now (row 1021). Fixed words, no path."""


REFUSED_WORDS = "this store is being encrypted right now and cannot be opened until that ends"


def _target(name: Any) -> str | None:
    """The file a ``sqlite3.connect`` of ``name`` reaches, as :func:`src.paths.sqlite_target` reads it; None for an in-memory
    store. Raises ``TypeError`` for a name that is not text or a path."""
    if isinstance(name, bytes):
        name = os.fsdecode(name)
    if not isinstance(name, (str, os.PathLike)):
        raise TypeError("not a name")
    from src.paths import sqlite_target

    return sqlite_target(os.fspath(name))


def keys_of(path: str | os.PathLike[str]) -> set[tuple]:
    """The keys a file is known by here: its resolved path, and its device and inode when it exists."""
    real = os.path.realpath(os.fspath(path))
    out: set[tuple] = {("p", os.path.normcase(real))}
    try:
        st = os.stat(real)
    except OSError:
        return out
    if st.st_ino:
        out.add(("i", st.st_dev, st.st_ino))
    return out


def _hook(event: str, args: tuple) -> None:
    global _BLIND, REFUSED_COUNT
    if event == "sqlite3.connect":
        try:
            target = _target(args[0] if args else None)
            keys = keys_of(target) if target is not None else set()
        except Exception:  # noqa: BLE001 - an open that cannot be placed leaves every file unproven
            with _LOCK:
                _BLIND = True
            _LOCAL.pending = None
            return
        with _LOCK:
            if keys & _REFUSED.keys():
                REFUSED_COUNT += 1
                _LOCAL.pending = None
                raise OpenRefused(REFUSED_WORDS)
            scope = getattr(_LOCAL, "scope", None)
            if scope is None:
                _MAYBE_OPEN.update(keys)
        _LOCAL.pending = (target, keys)
    elif event == "sqlite3.connect/handle":
        pending = getattr(_LOCAL, "pending", None)
        _LOCAL.pending = None
        if not pending or pending[0] is None:
            return
        target, keys = pending
        try:
            keys = keys | keys_of(target)  # the file exists now: its device and inode too
        except Exception:  # noqa: BLE001
            with _LOCK:
                _BLIND = True
            return
        scope = getattr(_LOCAL, "scope", None)
        with _LOCK:
            if scope is None:
                _MAYBE_OPEN.update(keys)
            else:
                scope.append((keys, args[0] if args else None))


def install() -> None:
    """Install the hook once per process (``src/__init__``). A ``sqlite3`` module already imported means opens may have been made
    that no hook saw: every file is then unproven for the life of the process."""
    global _INSTALLED, _BLIND
    with _LOCK:
        if _INSTALLED:
            return
        _INSTALLED = True
        if "sqlite3" in sys.modules or "_sqlite3" in sys.modules:
            _BLIND = True
    sys.addaudithook(_hook)


def _is_closed(conn: Any) -> bool:
    try:
        conn.total_changes  # noqa: B018 - a closed connection raises here
    except Exception as exc:  # noqa: BLE001
        return type(exc).__name__ == "ProgrammingError"
    return False


@contextlib.contextmanager
def own_opens() -> Iterator[None]:
    """The opens this thread makes inside the block are its own: each is kept until the block ends, and counts as closed only if
    its connection then says so; one still open marks its file as possibly open, as any other open does. Not nested."""
    if getattr(_LOCAL, "scope", None) is not None:
        yield  # an outer scope already collects them
        return
    scope: list = []
    _LOCAL.scope = scope
    try:
        yield
    finally:
        _LOCAL.scope = None
        _settle(scope)


def _settle(scope: list) -> None:
    """At the end of an :func:`own_opens` block: a connection that does not say it is closed marks its file as possibly open."""
    with _LOCK:
        for keys, conn in scope:
            if conn is None or not _is_closed(conn):
                _MAYBE_OPEN.update(keys)
    scope.clear()


def _store_ids(path: str | os.PathLike[str]) -> set[tuple[int, int]]:
    """Device and inode of the store, its ``-wal`` and its ``-shm``, those that exist."""
    base = os.path.realpath(os.fspath(path))
    out: set[tuple[int, int]] = set()
    for name in (base, base + "-wal", base + "-shm"):
        try:
            st = os.stat(name)
        except OSError:
            continue
        out.add((st.st_dev, st.st_ino))
    return out


def _held_by_a_descriptor(ids: set[tuple[int, int]], ignore: frozenset[str] = frozenset()) -> bool:
    """Whether a descriptor of this process is one of ``ids``, as the system lists them (see the module's words on Windows). A POSIX
    system whose list cannot be read answers True: nothing is proven there. ``ignore``: descriptor numbers left out (row 1224: the
    ones the start-time export's own sqlcipher3 connection holds, see :func:`descriptors_on`)."""
    if os.name == "nt":
        return False
    where = next((d for d in ("/proc/self/fd", "/dev/fd") if os.path.isdir(d)), None)
    if where is None:
        return True
    try:
        names = [n for n in os.listdir(where) if n not in ignore]
    except OSError:
        return True
    # The read-only descriptors the app's header reads keep parked on a store (R789: closing them would drop the POSIX locks
    # its connections hold) are not connections: they take no lock and map nothing, and are never closed while another
    # descriptor is on the file. Each is left out only while it is still that reader (row 335).
    try:
        from src.database.connect import _parked_reader_numbers

        readers = _parked_reader_numbers()
    except Exception:  # noqa: BLE001 - not known: none is left out (fails closed)
        readers = set()
    for name in names:
        if name in readers:
            continue
        try:
            st = os.fstat(int(name))
        except (OSError, ValueError):
            continue  # closed since the listing, or not a number
        if (st.st_dev, st.st_ino) in ids:
            return True
    return False


def one_per_file(fds: frozenset[str]) -> bool:
    """Row 1224: whether the descriptors ``fds`` (from :func:`descriptors_on`) are each on a different file. One that cannot be read
    (closed since) answers False: nothing is proven."""
    seen: set[tuple[int, int]] = set()
    for name in fds:
        try:
            st = os.fstat(int(name))
        except (OSError, ValueError):
            return False
        key = (st.st_dev, st.st_ino)
        if key in seen:
            return False
        seen.add(key)
    return True


def descriptors_on(ids: set[tuple[int, int]]) -> frozenset[str] | None:
    """Row 1224: the numbers of this process's descriptors that are one of ``ids`` right now (the parked header readers left out, as
    in :func:`_held_by_a_descriptor`). None where the list cannot be read (Windows, or a POSIX system without one): nothing is known."""
    if os.name == "nt":
        return None
    where = next((d for d in ("/proc/self/fd", "/dev/fd") if os.path.isdir(d)), None)
    if where is None:
        return None
    try:
        names = os.listdir(where)
    except OSError:
        return None
    try:
        from src.database.connect import _parked_reader_numbers

        readers = _parked_reader_numbers()
    except Exception:  # noqa: BLE001 - not known: none is left out
        readers = set()
    out = set()
    for name in names:
        if name in readers:
            continue
        try:
            st = os.fstat(int(name))
        except (OSError, ValueError):
            continue
        if (st.st_dev, st.st_ino) in ids:
            out.add(name)
    return frozenset(out)


def _proof_locked(keys: set[tuple], ids: set[tuple[int, int]]) -> bool:
    return _INSTALLED and not _BLIND and not (keys & _MAYBE_OPEN) and not _held_by_a_descriptor(ids)


def proven_closed(path: str | os.PathLike[str]) -> bool:
    """Whether it is proven that no standard-library connection in this process has ``path`` open: the hook was installed before
    any could be made, every open could be placed, none of ``path``'s keys was opened outside an own scope or left open in one,
    and no descriptor of the process is the store or its side files.
    """
    import gc

    gc.collect()  # a connection whose last statement is collected now lets go of its descriptor first
    keys, ids = keys_of(path), _store_ids(path)
    with _LOCK:
        return _proof_locked(keys, ids)


@contextlib.contextmanager
def refusing(path: str | os.PathLike[str]) -> Iterator[bool]:
    """Hold ``path`` shut to standard-library opens for the block. Yields whether, at the moment the hold was taken (under the same
    lock), it was proven that none had it open; the caller must not let ``sqlcipher3`` read it when this is False."""
    import gc

    taken: list[tuple] = []  # the holds this block took, given back once each (an interrupt anywhere leaves none behind)
    try:
        gc.collect()
        keys, ids = keys_of(path), _store_ids(path)
        with _LOCK:
            proven = _proof_locked(keys, ids)
            for k in keys:
                _REFUSED[k] = _REFUSED.get(k, 0) + 1
                taken.append(k)
        yield proven
    finally:
        with _LOCK:
            for k in taken:
                n = _REFUSED.get(k, 0) - 1
                if n > 0:
                    _REFUSED[k] = n
                else:
                    _REFUSED.pop(k, None)
