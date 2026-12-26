"""Row 1358: "an emergency wipe has begun and has not finished", one small file in the data folder.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A wipe destroys the keys first and the files after them, which can take hours on a large unencrypted library. The app waits for it before it closes, but a power cut or a
hard kill still ends it in the middle, and what is left (page files, logs, copies) then stayed on the disk without a word. So the emergency wipe writes
:data:`MARKER_NAME` before its first step, leaves it out of its own two walks over the files, and removes it last. A start that finds it opens nothing: its page asks
"An emergency wipe did not finish. Finish it?", with the wipe's own confirmations, or goes on with what is left, which removes the file.

It is a QUESTION and never an order: anyone who can write into the folder, or who hands over a prepared one, can put such a file there. Nothing is ever erased because
of it alone. It names the process that wipes (its number and its start, :mod:`src.safety.process_owner`), no person and no folder: a start that finds it while that
process still erases asks nothing and waits (:func:`elsewhere`). No backup carries it (backups take named files only).

It is not flushed to the disk by itself: nothing may stand between the press and the first destroyed key. The key overwrites that follow are flushed, and on the usual
file systems its creation goes with them.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from src.safety.process_owner import is_alive, own_mark
from src.utils.drive_flush import drive_flush

MARKER_NAME = "oo-wipe-unfinished.json"
#: Anything larger is not one of ours.
_MAX_BYTES = 512
#: The databases kept apart from the library, by the app's own names (row 1610): the only ones the file may name, whoever wrote it.
SEPARATE = ("custody_log.db", "law.db", "medical.db", "osm.db", "wiki.db")
_FORMS = ("plain", "unknown")

_LOCK = threading.Lock()
_ASKED: bool | None = None  # read once per process, at the first look (the boot's own lock-state read)
_HERE: set[object] = set()  # wipes under way in this process: a second press runs beside a first one that still overwrites
_OVERWRITES = 0  # wipes of this process that still overwrite what they deleted
_SAID: dict[str, Any] = {}  # what those have deleted, for the file
_MADE = False  # one of them had to make the folder again for the file
_DEVICE: int | None = None  # the device number of the folder above it, as this start found the file
_OWN_MOUNT = False  # the folder was the top of a drive of its own: once that is gone, its place looks like that of a removed folder
_SEEN_RUNNING = False  # this start found the wipe of another process under way
_ENDED_HERE = False  # a wipe of this process ended, with the folder in reach


class WipeRunning(RuntimeError):
    """Another process is erasing this folder: nothing was done, and nothing cuts it."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        super().__init__(STILL_RUNNING)


STILL_RUNNING = "An emergency wipe is still running, so nothing was done. Try again when it has ended."
HAS_ENDED = "The emergency wipe has ended."
START_AGAIN = "Close this app and start it again to use it."
#: The command line's words for a file no running wipe holds.
NOT_FINISHED = "An emergency wipe did not finish: open the app to finish it, or to keep what is left."


def _content(*, deleted: bool, unknown: bool, mine: bool = True, separate: Mapping[str, str] | None = None) -> bytes:
    """``deleted``: the library is gone and its overwrite goes on. ``unknown``: its encryption could not be told, so that finishing says that and never "unencrypted".
    ``separate``: the databases kept apart from it of which the same is true, each with its form (:data:`_FORMS`). ``mine``: this process wipes now."""
    said: dict[str, Any] = {"v": 1}
    if deleted:
        said["deleted"] = True
        if unknown:
            said["form"] = "unknown"
    if separate := _known(separate):
        said["separate"] = separate
    if mine and (mark := own_mark()):
        said["by"] = mark
    return json.dumps(said).encode()


def _known(separate: object) -> dict[str, str]:
    """Only the app's own names, each with a form of the two: the file is no place for another word."""
    return {n: separate[n] for n in SEPARATE if separate.get(n) in _FORMS} if isinstance(separate, Mapping) else {}


def _parsed(raw: bytes) -> dict[str, Any]:
    try:
        got = json.loads(raw[:_MAX_BYTES])
    except (ValueError, RecursionError):
        return {}
    return got if isinstance(got, dict) else {}


def _read(base: Path) -> dict[str, Any]:
    """What the file says; ``{}`` for none, and for one that says nothing (a cut can leave it empty)."""
    try:
        return _parsed((base / MARKER_NAME).read_bytes()) if on_disk(base) else {}
    except OSError:
        return {}


def write(base: Path, *, deleted: bool = False, unknown: bool = False, separate: Mapping[str, str] | None = None) -> bool:
    """Say in ``base`` that a wipe of it begins, or (``deleted``, ``separate``) that the library, or a database kept apart from it, is deleted and its overwrite goes on;
    whether the file is there. Only into a folder that is there, and always a new file: what has the name already, a link or a file with a second name, is never written
    through. Never raises."""
    p = base / MARKER_NAME
    try:
        if not base.is_dir():
            return False
        p.unlink(missing_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, _content(deleted=deleted, unknown=unknown, separate=separate))
        finally:
            os.close(fd)
    except OSError:
        return False
    return True


def says_deleted(base: Path) -> str | None:
    """``"plain"`` when the file in ``base`` was left by a wipe that had deleted an unencrypted library and was still overwriting it, ``"unknown"`` when that library's
    encryption could not be told, else ``None``."""
    got = _read(base)
    return None if got.get("deleted") is not True else "unknown" if got.get("form") == "unknown" else "plain"


def says_separate(base: Path) -> dict[str, str]:
    """The databases kept apart from the library that such a wipe had deleted and not yet overwritten, each with its form (``"plain"`` or ``"unknown"``)."""
    return _known(_read(base).get("separate"))


def elsewhere(base: Path | None = None) -> int | None:
    """The number of ANOTHER process of this app that is erasing ``base`` now, from the file it left there; else ``None``. The file alone is no proof: that
    very process must be running, started as this app, so a stale one or one from another computer holds up nothing. One that names a running copy of the app holds up a wipe
    until that copy is closed: whoever can write it here could as well delete the library."""
    global _SEEN_RUNNING
    if base is None:
        from src.paths import data_dir_path

        base = data_dir_path()
    by = _read(base).get("by")
    if not isinstance(by, dict) or not is_alive(by):
        return None
    from src.safety.other_servers import is_this_app

    if not is_this_app(int(by["pid"])):
        return None
    _SEEN_RUNNING = True
    return int(by["pid"])


def under_way() -> int | None:
    """The number of the process that is erasing the app's data folder now, this one or another; else ``None``."""
    return os.getpid() if _HERE else elsewhere()


def _taken_away(base: Path) -> bool:
    """Whether the file is not there although the folder's place is in reach. An unplugged drive takes the file out of sight too, and proves nothing."""
    from src.safety.crypto_erase import _drive_state

    try:
        os.lstat(base / MARKER_NAME)
        return False
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        return False
    if _drive_state(base) not in ("unwatched", "ok") or _OWN_MOUNT and not os.path.ismount(base):
        return False
    return (here := _device(Path(os.path.realpath(base)).parent)) is not None and here == (_DEVICE or here)  # another one: the drive went and left its empty mount point


def _device(folder: Path) -> int | None:
    try:
        return os.stat(folder).st_dev
    except OSError:
        return None


def phase() -> str:
    """For a start that found the file and whose wipe is not running: ``asked`` (the page's question stands), ``ended`` (it has ended since, nothing is left to ask) or
    ``gone`` (the folder is out of reach: the wipe removed it, or its drive is disconnected, and which cannot be told)."""
    from src.paths import data_dir_path

    base = data_dir_path()
    if on_disk(base):
        return "asked"
    if _ENDED_HERE or _SEEN_RUNNING and _taken_away(base):
        return "ended"
    return "asked" if base.is_dir() and _taken_away(base) else "gone"  # taken away with the folder still there: another copy of the app was answered


def ended_here() -> None:
    """A wipe of this process has ended, and the file was there when it began: it was in the folder this start asks about."""
    global _ENDED_HERE
    from src.paths import data_dir_path

    _ENDED_HERE = _taken_away(data_dir_path())


@contextlib.contextmanager
def wiping_here(base: Path) -> Iterator[None]:
    """A wipe of ``base`` runs in this process. When the last one ends and the file is still there (it failed, or the file could not be removed), it stops naming this
    process, so the next start asks instead of waiting."""
    global _MADE, _OVERWRITES, _SAID
    one = object()
    try:
        with _LOCK:
            _HERE.add(one)
        yield
    finally:
        with _LOCK:
            _HERE.discard(one)
            if last := not _HERE:
                _OVERWRITES, _MADE, _SAID = 0, False, {}  # one that an exception ended goes on no more
        if last:
            from src.paths import erase_owned
            from src.safety.other_servers import is_this_process

            if is_this_process(_read(base).get("by")):
                with erase_owned():  # the latch refuses every other write into the wiped folder
                    _in_place(base, None, mine=False)


def library_deleted(folder: str | Path, dfd: int | None = None, *, unknown: bool = False) -> None:
    """The library, not known to be encrypted, that was in ``folder`` has just lost its name there: the file, when this wipe left one beside it, says so from now on, in place. Never raises."""
    _in_place(folder, dfd, library="unknown" if unknown else "plain")


def separate_deleted(folder: str | Path, name: str, dfd: int | None = None, *, unknown: bool = False) -> None:
    """The same for a database kept apart from the library, ``name`` the app's own name for it (row 1610): never said of the library. Never raises."""
    _in_place(folder, dfd, separate={name: "unknown" if unknown else "plain"})


def _in_place(folder: str | Path, dfd: int | None, *, library: str | None = None, separate: Mapping[str, str] | None = None, mine: bool = True) -> None:
    """Add to what the file says, in the file itself."""
    try:
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(Path(folder) / MARKER_NAME, flags) if dfd is None else os.open(MARKER_NAME, flags, dir_fd=dfd)
        try:
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size <= _MAX_BYTES:  # anything else is not the one this wipe wrote
                got = _parsed(os.read(fd, _MAX_BYTES))
                said = _content(deleted=bool(library) or got.get("deleted") is True, unknown=(library or got.get("form")) == "unknown",
                                separate={**_known(got.get("separate")), **(separate or {})}, mine=mine)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, said)
                os.ftruncate(fd, len(said))
                os.fsync(fd)
                drive_flush(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def overwriting(base: Path, *, deleted: bool = True, unknown: bool = False, separate: Mapping[str, str] | None = None) -> bool:
    """A deleted library (``deleted``), or one or more databases kept apart from it (``separate``), are still to be overwritten: the file is there again, on the disk before this returns, and the folder with it when the wipe had removed that (what
    is returned, for :func:`overwritten`). Left by an exception or a cut, both stay and the next start asks. Not covered: a cut in the milliseconds between the erase's own
    removal of the file, its last step, and this."""
    global _OVERWRITES, _SAID
    with _LOCK:
        _OVERWRITES += 1
        # with what an earlier press still overwrites: this one has just taken its file away
        _SAID = {"deleted": deleted or _SAID.get("deleted", False), "unknown": unknown or _SAID.get("unknown", False),
                 "separate": {**_SAID.get("separate", {}), **(separate or {})}}
        said = _SAID
    made = False
    with contextlib.suppress(OSError):
        os.mkdir(base, 0o700)
        made = True
    if write(base, **said) and os.name != "nt":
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
    """The other end of :func:`overwriting`. While another one goes on (a second wipe pressed meanwhile), or was left by an exception, the file stays for it."""
    global _OVERWRITES, _MADE, _SAID
    with _LOCK:
        _OVERWRITES -= 1
        _MADE = _MADE or made
        if _OVERWRITES:
            return  # with the folder, whichever of them made it
        made, _MADE, _SAID = _MADE, False, {}
    remove(base)
    if made:
        with contextlib.suppress(OSError):
            os.rmdir(base)


def still_overwriting() -> bool:
    """Whether this process still overwrites a database that is deleted: a second wipe, whose erase takes the file away, puts it back for the first."""
    return _OVERWRITES > 0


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
    global _ASKED, _DEVICE, _OWN_MOUNT
    if _ASKED is None:
        with _LOCK:
            if _ASKED is None:
                if found := on_disk():
                    from src.paths import data_dir_path

                    _OWN_MOUNT, _DEVICE = os.path.ismount(data_dir_path()), _device(Path(os.path.realpath(data_dir_path())).parent)
                    elsewhere()  # whether it still runs is seen now: it can end before the page asks
                _ASKED = found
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
