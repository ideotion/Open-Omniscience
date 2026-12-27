"""Leftover encrypted exports, ``<store>.enc-<time>`` (row 1048; R1036, amended by R1039).

Encrypting a store writes an encrypted copy beside it under ``<store>.enc-<UTC stamp>`` and swaps it in; the copy is removed only by
the ``finally`` of the same process, so a stop between the export and the swap (a crash, a kill, a power cut) leaves a full-size
file that nothing listed or removed. Here it is found and listed (the at-rest status and the safety-copy list, read at start and
whenever those panels open), and the user can delete it through the same Delete button as a safety copy, behind its confirmation.
It is also covered by the whole-data erase (panic wipe, uninstall, the Settings erase), which takes the whole data folder.

What is said about it comes from the file itself, never from its name (R1039 (1)): "encrypted" only when its own first 16 bytes are
read and are not SQLite's plaintext header; SQLite's header says plaintext and vetoes the claim (R892); a file whose first bytes
cannot be read is unclassified. A plaintext or unclassified leftover is overwritten through the erase's own per-file rewrite before
its name goes, said in the erase's words (R797), with the SSD and copy-on-write limit; an encrypted one is removed and said to have
been "an encrypted, possibly incomplete copy". The delete refuses while an encryption or another listed job runs, and when the file
is the same file (device and file number) as any configured store (R1039 (2)). Nothing here runs by itself: never removed
automatically.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from src.database.file_identity import places

if TYPE_CHECKING:
    from src.backup.own_net import Folder

#: ``<store file name>.enc-<UTC stamp>``: the exact name ``encrypt_tool._export_and_swap`` writes. ASCII digits only; ``\\Z``: a
#: name ending in a newline is never one.
NAME = re.compile(r"^(?P<store>.+)\.enc-[0-9]{8}T[0-9]{6}Z\Z")

ENCRYPTED = "encrypted"
PLAINTEXT = "plaintext"

REMOVED_ENCRYPTED = "Leftover copy removed (it was an encrypted, possibly incomplete copy)."
OVERWRITTEN = "Leftover copy overwritten, then deleted."
PARTIAL = (
    "Leftover copy partially overwritten, then deleted: the overwrite stopped before the end (to keep free space on the drive, "
    "or a write failed), so parts of it may remain recoverable on the disk."
)
OVERWRITTEN_NOT_DELETED = "The leftover copy was overwritten, but the file could not be deleted afterwards."
PARTIAL_NOT_DELETED = (
    "The leftover copy was partially overwritten, so parts of it may remain recoverable, and the file could not be deleted "
    "afterwards. Deleting it again overwrites it again."
)
KEPT_AFTER_OVERWRITE = {"whole": OVERWRITTEN_NOT_DELETED, "partial": PARTIAL_NOT_DELETED}
#: A leftover written to more recently than this may still be the output of an encryption running in another process.
RECENT_S = 600.0
RECENT = (
    "This leftover copy was written to in the last few minutes, so an encryption may still be making it. Nothing was deleted; "
    "try again later."
)
NOT_OVERWRITTEN = (
    "The leftover copy was not deleted: it may not be encrypted, and it could not be overwritten first. Nothing was changed."
)
NOT_IDENTIFIED = (
    "This leftover copy could not be identified, so nothing was deleted. You can delete it by hand from your data folder."
)
IS_A_STORE = "This file is one of your stores in use, not a leftover copy, so nothing was deleted."
NOT_DELETED = "The leftover copy could not be deleted."
BUSY = (
    "A leftover copy cannot be deleted while an encryption, import, restore, backup, snapshot or erase is running."
)

_LOCK = threading.Lock()

#: Row 1107: the sidecar an encryption holds an operating-system lock on for its whole run, ``<leftover name>.held``. Its
#: existence means nothing (a killed run leaves it): only the lock held on an open handle says a run is still making the copy.
HELD_SUFFIX = ".held"


@contextmanager
def export_held(enc_tmp: Path) -> Iterator[None]:
    """Row 1107: held around an encryption's export, verification and swap of ``enc_tmp`` (``<store>.enc-<time>``), so a Delete
    in ANY process sees the run however long it lasts (the :data:`RECENT_S` window alone missed a verification longer than it).
    ``flock`` on POSIX, ``msvcrt.locking`` on Windows; the kernel lets go when the run ends by any means. A sidecar that cannot be
    made stops the run before anything is exported (the OS error is raised: no sidecar would leave the copy to the time window
    alone). Where the sidecar is made but the filesystem cannot lock it, the run goes on unheld, and a Delete on that filesystem
    cannot lock it either, so it refuses (:func:`_run_holds`). The sidecar is removed at the end. A Delete that can lock where the
    run could not (a transient lock-service failure) is the stated limit: the time window then still applies."""
    from src.safety.file_lock import _contended, _release_os_lock, _try_os_lock

    side: Path | None = None
    fd: int | None = None
    locked = False
    try:
        side = enc_tmp.with_name(enc_tmp.name + HELD_SUFFIX)
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(side, flags, 0o600)  # a new file only: never one planted at the name
        for attempt in range(5):
            try:
                _try_os_lock(fd, False)
                locked = True
                break
            except OSError as fault:
                if not _contended(fault):
                    break  # a filesystem that cannot lock: the Delete there cannot lock it either and refuses
                if attempt == 4:
                    raise  # a Delete's look kept it all this time: the run does not start unheld (read on ff0b9a5f5)
                time.sleep(0.05)
        yield
    finally:
        if fd is not None and side is not None:
            if locked:
                with contextlib.suppress(OSError):
                    _release_os_lock(fd)
            with contextlib.suppress(OSError):
                os.close(fd)
            for attempt in range(2):  # Windows: a Delete's look at the sidecar can hold it for a moment (no share-delete)
                try:
                    side.unlink()
                    break
                except FileNotFoundError:
                    break
                except OSError:
                    if attempt == 0:
                        time.sleep(0.2)


#: :func:`_run_holds`'s answers.
FREE, RUNNING, UNKNOWN = "free", "running", "unknown"


def _run_holds(folder: Folder, name: str) -> str:
    """Row 1107: whether an encryption run (in this process or another) still holds the leftover ``name``'s sidecar.
    :data:`FREE`: no sidecar (an older run, or none), or one whose lock this call can take (left by a run that ended; it goes
    with the leftover). :data:`RUNNING`: its lock is held. :data:`UNKNOWN`: it is not a plain file of its own, or it cannot be
    opened or locked for any other reason; nothing is deleted then (fail closed). A shared lock is asked for, which a read-only
    handle can take everywhere (NFS emulates ``flock`` with record locks) and which a run's exclusive lock still refuses."""
    from src.safety.file_lock import _contended, _release_os_lock, _try_os_lock

    try:
        fd = folder.open_ro(name + HELD_SUFFIX)
    except FileNotFoundError:
        return FREE
    except OSError:
        return UNKNOWN
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return UNKNOWN
        try:
            _try_os_lock(fd, True)
        except OSError as fault:
            return RUNNING if _contended(fault) else UNKNOWN
        with contextlib.suppress(OSError):
            _release_os_lock(fd)
        return FREE
    except OSError:
        return UNKNOWN
    finally:
        os.close(fd)


def _stores() -> list[tuple[str, Path]]:
    from src.database import at_rest_state

    try:
        return at_rest_state.stores()
    except Exception:  # noqa: BLE001 - no store read: nothing listed, nothing deleted
        return []


def _store_idents(rows: list[tuple[str, Path]]) -> set[tuple[int, int]] | None:
    """The ``(st_dev, st_ino)`` of every configured store that is there, its configured path followed as the app opens it; None
    when one that is there cannot be read (then nothing is deleted)."""
    out: set[tuple[int, int]] = set()
    for _name, p in rows:
        try:
            st = os.stat(p)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        out.add((st.st_dev, st.st_ino))
    return out


def _candidates(rows: list[tuple[str, Path]]) -> list[tuple[Path, str, str]]:
    """``(folder, file name, store id)`` of every file of the leftover shape beside a store whose name it carries."""
    by_folder: dict[Path, dict[str, str]] = {}
    for sid, p in rows:
        for at in places(p):  # row 1505: beside the real file too, when the store's name is a link
            by_folder.setdefault(at.parent, {})[at.name] = sid
    out: list[tuple[Path, str, str]] = []
    for folder, names in sorted(by_folder.items()):
        try:
            entries = sorted(e.name for e in os.scandir(folder))
        except OSError:
            continue
        for n in entries:
            m = NAME.match(n)
            if m and m.group("store") in names:
                out.append((folder, n, names[m.group("store")]))
    return out


def _kind(folder: Folder, name: str, ident: tuple[int, int]) -> str | None:
    """:data:`ENCRYPTED`, :data:`PLAINTEXT` or None (unread), from the very file's first 16 bytes."""
    from src.backup.own_net import header_kind

    try:
        fd = folder.open_ro(name)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != ident or not stat.S_ISREG(st.st_mode):
            return None
        got = header_kind(fd)
    except OSError:
        return None
    finally:
        os.close(fd)
    return None if got is None else (PLAINTEXT if got else ENCRYPTED)


def _listed_kind(folder: Folder, name: str, st: os.stat_result) -> str | None:
    """What the list says the file is: for one this app already rewrote, what it was first said to be (never "encrypted": its
    first bytes are random now); else its own first bytes."""
    from src.backup.own_net import overwritten_before

    mark = overwritten_before(name, st)
    if mark is not None:
        return PLAINTEXT if mark.get("plain") else None
    return _kind(folder, name, (st.st_dev, st.st_ino))


def names() -> list[str]:
    """The leftover file names only (the at-rest status). Never raises."""
    try:
        return [n for _f, n, _s in _candidates(_stores())]
    except Exception:  # noqa: BLE001 - listed as none rather than failing the status
        return []


def list_leftovers() -> list[dict]:
    """``[{"name", "store", "bytes", "modified_at", "kind"}]``: file names only, never a folder's path. ``kind`` is
    :data:`ENCRYPTED`, :data:`PLAINTEXT` or None (unread), from the file's own first bytes. Never raises."""
    from src.backup import own_net

    out: list[dict] = []
    try:
        rows = _stores()
        for folder_path, name, sid in _candidates(rows):
            try:
                folder = own_net.Folder(folder_path)
            except OSError:
                continue
            try:
                st = folder.lstat(name)
                if not stat.S_ISREG(st.st_mode):
                    continue
                out.append({
                    "name": name,
                    "store": sid,
                    "bytes": st.st_size,
                    "modified_at": datetime.fromtimestamp(st.st_mtime, UTC).isoformat(timespec="seconds"),
                    "kind": _listed_kind(folder, name, st),
                })
            except OSError:
                continue
            finally:
                folder.close()
    except Exception:  # noqa: BLE001 - listed as none rather than failing the list
        return out
    return out


def _named(rows, name: str) -> list[tuple]:
    """The leftovers whose folder-listing name is ``name`` (the lookup kept out of the caller's lock block, so its loop holds
    nothing an interrupt could leave held)."""
    return [(f, n) for f, n, _s in _candidates(rows) if n == name]


def remove_leftover(name: str, busy: list[str] | Callable[[], list[str]] | None = None) -> dict:
    """Delete the ONE leftover ``name`` (R1039). ``busy`` names what is running, or is a function that does, asked again just
    before the file is opened; anything named, or an encryption running here, refuses. ``{"removed": True, "name", "freed",
    "message", "note"?, "overwritten"?}`` or ``{"removed": False, "name", "message", "reason"?}``. Never raises."""
    from src.backup import own_net
    from src.database.encrypt_tool import export_running

    out: dict = {"removed": False, "name": None}
    if not isinstance(name, str) or not NAME.match(name):
        return {**out, "message": NOT_IDENTIFIED}  # a refused name is never echoed back

    def _running() -> list[str]:
        got: list[str] = []
        try:
            got = list(busy()) if callable(busy) else list(busy or [])
        except Exception:  # noqa: BLE001 - unreadable = running
            got = ["unknown"]
        if export_running():
            got.append("an encryption")
        return got

    if _running():
        return {**out, "message": BUSY, "busy": _running()}
    with _LOCK:
        rows = _stores()
        found = _named(rows, name)
        if len(found) != 1:
            return {**out, "message": NOT_IDENTIFIED}
        folder_path, name = found[0]  # from here the name is the folder listing's own, never the request's
        out["name"] = name
        now_busy = _running()
        if now_busy:
            return {**out, "message": BUSY, "busy": now_busy}
        try:
            folder = own_net.Folder(folder_path)
        except OSError as exc:
            return {**out, "message": NOT_DELETED, "reason": exc.strerror or type(exc).__name__}
        held_by = _run_holds(folder, name)  # row 1107: an encryption in this or another process is still making it, however long
        if held_by != FREE:
            folder.close()
            if held_by == RUNNING:
                return {**out, "message": BUSY, "busy": ["an encryption"]}
            return {**out, "message": NOT_IDENTIFIED}  # whether a run holds it cannot be told: deleted by hand
        overwrite: str | None = None
        kind: bool | None = None
        try:
            try:
                fd = folder.open_ro(name)
            except OSError:
                return {**out, "message": NOT_IDENTIFIED}
            fd_open = True
            try:
                held = os.fstat(fd)
                at = folder.lstat(name)
                if not stat.S_ISREG(at.st_mode) or not stat.S_ISREG(held.st_mode):
                    return {**out, "message": NOT_IDENTIFIED}
                if (at.st_dev, at.st_ino) != (held.st_dev, held.st_ino) or held.st_nlink != 1:
                    return {**out, "message": NOT_IDENTIFIED}
                idents = _store_idents(rows)
                if idents is None:
                    return {**out, "message": NOT_IDENTIFIED}
                if (held.st_dev, held.st_ino) in idents:
                    return {**out, "message": IS_A_STORE}
                # R1039 (2), across processes too: the command-line encryption runs in a process of its own, whose export this
                # process cannot count; a leftover written to within the last minutes may still be its live output
                prior = own_net.overwritten_before(name, at)  # by name, as the mark was written (row 591: a handle's times can differ on Windows); this app's own rewrite moved its time: never "recent" for that
                # a pending mark is a rewrite that may have written only its first page: still this app's own time change
                if not prior and time.time() - held.st_mtime < RECENT_S:
                    return {**out, "message": RECENT}
                kind = prior.get("plain") if prior else own_net.header_kind(fd)
                if prior or kind is not False:
                    # marked before the rewrite starts (a stop inside it must not leave random first bytes unmarked)
                    if not own_net.note_overwritten(name, held, "pending", kind):
                        return {**out, "message": NOT_OVERWRITTEN}
                    overwrite = own_net.overwrite_before_delete(folder, name, held)
                    if overwrite not in ("whole", "partial"):
                        own_net._undo_pending(name, held, prior, kind)
                        msg = NOT_OVERWRITTEN if overwrite == own_net.NOT_OVERWRITTEN else NOT_IDENTIFIED
                        return {**out, "message": msg}
                    # marked now, before anything below can stop the delete (security read A of #2709)
                    own_net.note_overwritten(name, held, overwrite, kind)
                failed = KEPT_AFTER_OVERWRITE[overwrite] if overwrite else NOT_DELETED
                before = folder.free_bytes()
                try:
                    last = folder.lstat(name)
                except OSError as exc:
                    return {**out, "message": failed, "reason": exc.strerror or type(exc).__name__}
                if (last.st_dev, last.st_ino) != (held.st_dev, held.st_ino):
                    return {**out, "message": NOT_IDENTIFIED if overwrite is None else failed}
                if os.name != "posix":
                    os.close(fd)  # Windows refuses to delete a file this process holds open
                    fd_open = False
                try:
                    folder.unlink(name)
                except OSError as exc:
                    return {**out, "message": failed, "reason": exc.strerror or type(exc).__name__}
                own_net.drop_overwritten(name)
                with contextlib.suppress(OSError):  # row 1107: a sidecar left by a run that ended goes with its leftover
                    folder.unlink(name + HELD_SUFFIX)
            finally:
                if fd_open:
                    os.close(fd)
            after = folder.free_bytes()
        finally:
            folder.close()
    freed = (after - before) if (before is not None and after is not None and after > before) else None
    if overwrite is not None:
        return {**out, "removed": True, "freed": freed, "overwritten": overwrite,
                "message": OVERWRITTEN if overwrite == "whole" else PARTIAL,
                "note": own_net.LIMIT_PLAIN if kind else own_net.LIMIT_UNREAD}
    return {**out, "removed": True, "freed": freed, "message": REMOVED_ENCRYPTED}
