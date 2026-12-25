"""Row 1021 (R1062): "Encrypt at next start", offered when the encryption's three copies do not fit and two do.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Since row 1020 a plaintext store is encrypted from a private copy the standard library makes of it, so the room needed is three
copies of the store (the snapshot, that private copy, the encrypted copy). At the next start, before the app has opened anything,
it can be proven that no standard-library connection has the store open (:mod:`src.sqlite_opens`), and the export may read the
store itself: two copies. So when three do not fit and two do, the encrypt button offers to do it at the next start.

The request is a file in the data folder (:data:`MARKER_NAME`) holding only a format number: no passphrase, no key, no name, no
time. It is read ONCE per process, at the first look (:func:`asked`): the button that writes it never locks the session it is
pressed in. At the next start, while it is there and the library is still plaintext, the app opens nothing and its page asks for
the passphrase twice, saying plainly that the library is NOT encrypted yet, with "Start without encrypting" beside it (which removes
the request and starts as usual): never a lock screen over plaintext. The passphrase is typed at that start and is never stored or
carried across a restart. An interrupted run leaves the original as it was; what is encrypted is read from the files.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
from pathlib import Path

from src.utils.drive_flush import drive_flush

_LOG = logging.getLogger("database.encrypt_at_start")

MARKER_NAME = "encrypt-at-next-start.json"
_FORMAT = 1
#: The largest marker read; anything larger is not one of ours.
_MAX_BYTES = 256

_LOCK = threading.Lock()
_ASKED: bool | None = None  # read once per process, at the first look (the boot's own lock-state read)


def _marker() -> Path:
    from src.paths import data_dir

    return data_dir() / MARKER_NAME


def _read_marker() -> bool:
    """Whether a well-formed marker is there: a regular file (no link followed), at most :data:`_MAX_BYTES`, ``{"v": 1}``."""
    p = _marker()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        if os.name == "nt":  # no O_NOFOLLOW there: a link (or any reparse point) is looked at first, and never followed
            import stat as _stat

            st0 = os.lstat(p)
            if _stat.S_ISLNK(st0.st_mode) or getattr(st0, "st_file_attributes", 0) & 0x400:
                return False
        fd = os.open(p, flags)
    except OSError:
        return False
    try:
        import stat

        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_BYTES:
            return False
        data = os.read(fd, _MAX_BYTES + 1)
    except OSError:
        return False
    finally:
        os.close(fd)
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return isinstance(doc, dict) and doc.get("v") == _FORMAT


def asked() -> bool:
    """Whether this start was asked to encrypt (the marker, read once per process; :func:`clear` turns it off)."""
    global _ASKED
    with _LOCK:
        if _ASKED is None:
            _ASKED = _read_marker()
        return _ASKED


def drop_beside_an_encrypted_library(main: Path | None) -> None:
    """At boot: a request left beside a library that is not plaintext (a run that encrypted it and stopped before it removed the
    request, or one encrypted another way) is removed, so it never says "at the next start" again. Reads the header only."""
    if main is None or not requested_on_disk():
        return
    from src.database.connect import is_encrypted_file

    if is_encrypted_file(main) is True and withdraw():
        _LOG.info("a request to encrypt at start was left beside an encrypted library; removed")


_RUNNING = threading.Event()


def running() -> bool:
    """Whether the encryption at this start is running now (the lock gate stays closed until it ends, whatever the header says)."""
    return _RUNNING.is_set()


@contextlib.contextmanager
def run_window():
    """Marks the encryption at this start as running, for the lock gate, until the block ends."""
    _RUNNING.set()
    try:
        yield
    finally:
        _RUNNING.clear()


def waiting() -> bool:
    """Whether this start's answer is still awaited or running: the library has not been opened by this process yet, so a helper that
    would open it (a close-time checkpoint, a run token, a suspend checkpoint) leaves it alone (row 1021)."""
    from src.safety import wipe_marker

    if running() or wipe_marker.asked():  # row 1358: nor before the answer to "an emergency wipe did not finish"
        return True
    if not asked():
        return False
    # asked, and only while the library is still plaintext: a request left beside an encrypted library (one the boot could not
    # remove) never makes an opened app skip its own upkeep
    from src.database import connect
    from src.database.session import DB_FILE

    db = DB_FILE
    if not db or db == ":memory:":
        return False
    return connect.is_encrypted_file(db) is not True  # only a header read as ciphertext lifts the wait (fail closed)


def request() -> None:
    """Write the request for the next start (owner-only, written whole then renamed, under the file's lock; R176). Raises
    ``OSError`` when it cannot be. It holds no secret: ``{"v": 1}``."""
    from src.safety.file_lock import file_lock

    p = _marker()
    with file_lock(p):
        fd, tmp = tempfile.mkstemp(prefix=".encrypt-at-next-start.", suffix=".tmp", dir=p.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"v": _FORMAT}, f)
                f.flush()
                os.fsync(f.fileno())
                drive_flush(f.fileno())  # row 1074: on macOS, the drive's own cache too
            os.replace(tmp, p)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


def withdraw() -> bool:
    """Remove a request made in this session or earlier (the Settings "Cancel" and "Start without encrypting"). True when no
    request is left on disk. Under the file's lock, as the request is written (round 6 read S2 of #2744: a Cancel racing an
    Ask never answers "removed" while the Ask's rename puts the request back)."""
    from src.safety.file_lock import file_lock

    p = _marker()
    try:
        with file_lock(p):
            p.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def clear() -> bool:
    """End this start's request: the marker removed and the state read once more as not asked. True when it is gone."""
    global _ASKED
    gone = withdraw()
    with _LOCK:
        _ASKED = False
    return gone


def requested_on_disk() -> bool:
    """Whether a request is on disk now (for Settings: "it will be done at the next start")."""
    return _read_marker()
