"""Row 1358: "an emergency wipe has begun and has not finished", one small file in the data folder.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A wipe destroys the keys first and the files after them, which can take hours on a large unencrypted library. The app waits for it before it closes, but a power cut or a
hard kill still ends it in the middle, and what is left (page files, logs, copies) then stayed on the disk without a word. So the emergency wipe writes
:data:`MARKER_NAME` before its first step, leaves it out of its own two walks over the files, and removes it last. A start that finds it opens nothing: its page asks
"An emergency wipe did not finish. Finish it?", with the wipe's own confirmations, or goes on with what is left, which removes the file.

It is a QUESTION and never an order: anyone who can write into the folder, or who hands over a prepared one, can put such a file there. Nothing is ever erased because
of it alone. It says ``{"v": 1}``: no time, no name. No backup carries it (backups take named files only).

It is not flushed to the disk by itself: nothing may stand between the press and the first destroyed key. The key overwrites that follow are flushed, and on the usual
file systems its creation goes with them.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import threading
from pathlib import Path

from src.utils.drive_flush import drive_flush

MARKER_NAME = "oo-wipe-unfinished.json"
_CONTENT = b'{"v": 1}'
_DELETED = b'{"v": 1, "deleted": true}'
#: The same of a library whose encryption could not be told, so that finishing says that and never "unencrypted".
_DELETED_UNKNOWN = b'{"v": 1, "deleted": true, "form": "unknown"}'
#: Anything larger is not one of ours.
_MAX_BYTES = 256

_LOCK = threading.Lock()
_ASKED: bool | None = None  # read once per process, at the first look (the boot's own lock-state read)


def write(base: Path, *, deleted: bool = False, unknown: bool = False) -> bool:
    """Say in ``base`` that a wipe of it begins, or (``deleted``) that the library is deleted and its overwrite goes on; whether the file is there. Only into a folder that
    is there, and always a new file: what has the name already, a link or a file with a second name, is never written through. Never raises."""
    p = base / MARKER_NAME
    try:
        if not base.is_dir():
            return False
        p.unlink(missing_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, (_DELETED_UNKNOWN if unknown else _DELETED) if deleted else _CONTENT)
        finally:
            os.close(fd)
    except OSError:
        return False
    return True


def says_deleted(base: Path) -> str | None:
    """``"plain"`` when the file in ``base`` was left by a wipe that had deleted an unencrypted library and was still overwriting it, ``"unknown"`` when that library's
    encryption could not be told, else ``None``."""
    if not on_disk(base):
        return None
    try:
        got = json.loads((base / MARKER_NAME).read_bytes()[:_MAX_BYTES])
        return None if got.get("deleted") is not True else "unknown" if got.get("form") == "unknown" else "plain"
    except (OSError, ValueError, RecursionError, AttributeError):
        return None


def library_deleted(folder: str | Path, dfd: int | None = None, *, unknown: bool = False) -> None:
    """The library, not known to be encrypted, that was in ``folder`` has just lost its name there: the file, when this wipe left one beside it, says so from now on, in place. Never raises."""
    try:
        flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(Path(folder) / MARKER_NAME, flags) if dfd is None else os.open(MARKER_NAME, flags, dir_fd=dfd)
        try:
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size <= _MAX_BYTES:  # anything else is not the one this wipe wrote
                os.write(fd, _DELETED_UNKNOWN if unknown else _DELETED)
                os.ftruncate(fd, len(_DELETED_UNKNOWN if unknown else _DELETED))
                os.fsync(fd)
                drive_flush(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def overwriting(base: Path, *, unknown: bool = False) -> bool:
    """A deleted library is still to be overwritten: the file is there again, on the disk before this returns, and the folder with it when the wipe had removed that (what
    is returned, for :func:`overwritten`). Left by an exception or a cut, both stay and the next start asks. Not covered: a cut in the milliseconds between the erase's own
    removal of the file, its last step, and this."""
    made = False
    with contextlib.suppress(OSError):
        os.mkdir(base, 0o700)
        made = True
    if write(base, deleted=True, unknown=unknown) and os.name != "nt":
        for folder in (base, base.parent):
            with contextlib.suppress(OSError):
                fd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(fd)
                    drive_flush(fd)
                finally:
                    os.close(fd)
    return made


def overwritten(base: Path, made: bool) -> None:
    """The other end of :func:`overwriting`."""
    remove(base)
    if made:
        with contextlib.suppress(OSError):
            os.rmdir(base)


def remove(base: Path, dfd: int | None = None) -> bool:
    """Take the file away, by name through the folder's handle when there is one; whether none is left. A link of that name goes, never its target. Never raises."""
    try:
        if dfd is None:
            (base / MARKER_NAME).unlink(missing_ok=True)
        else:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(MARKER_NAME, dir_fd=dfd)
    except OSError:
        return False
    return True


def on_disk(base: Path | None = None) -> bool:
    """Whether the file is there: a regular one, no link, no larger than :data:`_MAX_BYTES`. Its content is not read: a cut can leave it empty."""
    if base is None:
        from src.paths import data_dir_path

        base = data_dir_path()
    try:
        st = os.lstat(base / MARKER_NAME)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size <= _MAX_BYTES


def asked() -> bool:
    """Whether THIS start found an unfinished wipe and its page still waits for the answer. A wipe begun later in this process never turns it on."""
    global _ASKED
    if _ASKED is None:
        with _LOCK:
            if _ASKED is None:
                _ASKED = on_disk()
    return _ASKED


def keep_what_is_left() -> bool:
    """The other answer: the file is removed and this start goes on. False, and nothing changed, when it cannot be removed."""
    global _ASKED
    from src.paths import data_dir_path

    if not remove(data_dir_path()):
        return False
    with _LOCK:
        _ASKED = False
    return True
