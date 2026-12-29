"""Take the library's key data out of its write-ahead log BEFORE the log's disk blocks are given back (row 1579, R1242).

Why: an encrypted store's first page starts with the 16 random bytes its key is derived from, together with the passphrase. The panic
wipe destroys the copy in the store and in the log beside it. The log also holds EARLIER copies of that page, and SQLite frees the log's
blocks unwritten when a ``TRUNCATE`` checkpoint empties it and when the last connection closes. Someone holding the disk AND the
passphrase could find such a copy in the free space after a wipe and read the store's pages that are still there (measured on ext4).

How, with nothing SQLite does not allow, and no change of format:

1. ``wal_checkpoint(RESTART)``: every page of the log is in the store and synced, and no reader is on the log. It never waits here (busy timeout
   0): a log someone is using is left as it was, and the caller's checkpoint does what it always did.
2. One transaction that is never committed. It takes the write lock (so nobody appends) and writes a few pages of nothing, more than the
   small page cache it is given for that moment can hold, so SQLite has to put some of them in the log. To do that it starts the log over: it writes and
   syncs a new header with new salts, which it does only while holding every reader lock. From then on every frame in the file is dead: an
   earlier round's, whose salts are not the header's, or this transaction's own, which never commits. No reader uses one, and a recovery after a
   crash stops at the first one.

   That holds only if THIS transaction started the log over. Between step 1 and the write lock another connection can save, and then it is
   that save which starts the log over, with the same salts this one would have given it: its page 1 is live. So, with the lock held and before
   anything is written, two things must still be as they were before step 1: the log's header, and SQLite's own count of other
   connections' saves (``PRAGMA data_version``). Either one is enough to see it; without them the library was lost in the reviews' test.
3. In the same transaction, every first page in the log is overwritten with zeros and synced. Then ROLLBACK.

Nothing is saved, so nothing is left for the caller's checkpoint to copy: a small committed save here would let a reader that came in
meanwhile, which hinders no checkpoint of a finished log, hinder this one (measured in the reviews of this row).

Only on an SQLite from 3.51.3 on. An older one has a rare race of its own ("WAL-reset", sqlite.org/changes.html): a checkpoint that began before the log was
started over can copy the log's old frames into the store afterwards. Without this module that loses a save or damages the file; with it the
frame copied could be a first page of zeros, and the library's salt with it (made to happen in a review, with a debugger holding the checkpoint).

The file's header is read before step 1 and in step 2 through ONE descriptor, and the new round must be the direct successor of the old
one (SQLite adds 1 to the first salt): a log that is not this connection's (the store was replaced, another drive is at the path) does
not follow, and is left alone. That does not see one case: a save to the OTHER store that starts its log over between the check under the lock and the
fill. So the caller says which file was at the path before its connection was opened (``file_identity.identity``), and once the log is open the same file must
still be there. Every replacement of the library, this program's or another copy's, removes the old log first and moves the new file in after it: a log
opened while the old file is still in place is the old store's, whatever happens to the names next.

What it does not reach, said in docs/SECURITY.md: a log a reader held at that moment; the part of a log over the resting limit
(``journal_size_limit``) when a save of the app's own starts the log over first; the log of a large save that was undone, or of a scrub that
was killed, when nothing was saved after it (it counts as empty, so step 1 has nothing to finish); the other encrypted stores' logs; blocks a copy-on-write file
system or an SSD wrote elsewhere. Best effort: it never raises and never makes the caller wait for a lock.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from src.database.file_identity import identity
from src.utils.drive_flush import drive_flush

_LOG = logging.getLogger("database.log_scrub")

_OPEN = os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_HEADER = 32
_FRAME = 24
_MAGIC = (0x377F0682, 0x377F0683)
#: The pages of nothing step 2 writes, and the page cache it has meanwhile (SQLite's own least is about 10 pages).
_FILL_PAGES = 48
#: The first SQLite without the race the docstring names (its release of 2026-03-13).
_SOUND_SQLITE = (3, 51, 3)
_FILL_CACHE = 10


#: Where a connection of the app's own pool keeps what ``identity`` said (``session.py`` puts it there, in the pool's record of it).
STORE_FILE = "oo_store_file"


def scrub_before_emptying(conn: Any, opened: tuple[int, int] | None) -> int | None:
    """Overwrite the store's first pages in the log's finished rounds, before the caller empties the log. ``conn`` is a driver connection (or
    its cursor) on the store, outside any transaction, whose ``busy_timeout`` is put back as it was. ``opened`` is what ``file_identity.identity`` said
    before ``conn`` was opened; without it nothing is done. Returns how many frames were
    overwritten, or None when nothing could be done (a store that is not encrypted, no log, a log in use, any failure). Never raises."""
    try:
        from src.database.connect import is_encrypted_file

        store = _main_file(conn)
        if opened is None or not store or not is_encrypted_file(store):
            return None
        wal = Path(store + "-wal")
        if not wal.exists() or wal.stat().st_size <= _HEADER:
            return None
        driver = getattr(conn, "connection", conn)
        if getattr(driver, "in_transaction", False):
            return None
        previous = conn.execute("PRAGMA busy_timeout").fetchone()
        conn.execute("PRAGMA busy_timeout=0")
        try:
            return _scrub(conn, wal, store, opened)
        finally:
            conn.execute(f"PRAGMA busy_timeout={int(previous[0]) if previous else 30000}")
    except Exception as exc:  # noqa: BLE001 - the caller's own checkpoint runs whatever this did
        # The class only: at the unlock the driver's words can carry a passphrase this process does not hold yet.
        _LOG.debug("the library's log could not be cleaned before it is emptied (%s)", type(exc).__name__)
        return None


def switch_to_wal(cursor: Any) -> None:
    """``PRAGMA journal_mode=WAL``, for an encrypted store not yet in that mode (a library just made or just encrypted) without leaving a copy of
    its first page behind: the switch saves that page in a rollback journal, which SQLite then removes unwritten. An empty journal file is
    put there first (SQLite takes an empty one for none) and held open, so its blocks can still be overwritten once SQLite removed the
    name. Not on Windows, where a file held open cannot be removed and the switch would fail. Raises what the switch itself raises."""
    held = None if os.name == "nt" else _hold_a_journal(cursor)
    try:
        cursor.execute("PRAGMA journal_mode=WAL").fetchall()  # to its end: the driver saves the switch only once the answer is read out
    finally:
        if held is not None:
            _overwrite_when_removed(held)


def _hold_a_journal(cursor: Any) -> int | None:
    from src.database.connect import is_encrypted_file

    try:
        if str(cursor.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "delete":
            return None
        store = _main_file(cursor)
        if not store or not is_encrypted_file(store):  # nothing written yet: the switch has no page to save
            return None
        fd = os.open(store + "-journal", _OPEN | os.O_CREAT, 0o600)
        if os.fstat(fd).st_size:  # a real one, which SQLite will want
            os.close(fd)
            return None
        return fd  # new, or an empty one an earlier refused switch left
    except Exception as exc:  # noqa: BLE001 - a journal already there, a store in use: the switch runs as it always did
        _LOG.debug("the journal of the switch to a write-ahead log is not held (%s)", type(exc).__name__)
        return None


def _overwrite_when_removed(fd: int) -> None:
    """Overwrite the held journal, only when no name leads to it any more: one still there belongs to a switch that did not finish."""
    try:
        facts = os.fstat(fd)
        if facts.st_nlink == 0 and facts.st_size:
            _write_at(fd, 0, bytes(facts.st_size))  # one page and the journal's own header
            os.fsync(fd)
            drive_flush(fd)
    except OSError as exc:
        _LOG.debug("the journal of the switch to a write-ahead log could not be overwritten (%s)", type(exc).__name__)
    finally:
        os.close(fd)


def _main_file(conn: Any) -> str:
    return next((str(r[2]) for r in conn.execute("PRAGMA database_list").fetchall() if r[1] == "main"), "")


def _sqlite_is_sound(conn: Any) -> bool:
    """The library this connection runs on, asked of itself: the driver's, not Python's own."""
    return tuple(int(n) for n in str(conn.execute("SELECT sqlite_version()").fetchone()[0]).split(".")[:3]) >= _SOUND_SQLITE


def _scrub(conn: Any, wal: Path, store: str, opened: tuple[int, int]) -> int | None:
    if not _sqlite_is_sound(conn):
        return None
    if int(conn.execute("PRAGMA synchronous").fetchone()[0]) == 0:
        return None  # nothing SQLite wrote is known to be on the disk, so the log may be the only copy after a power cut
    fd = os.open(wal, _OPEN)
    try:
        if not opened[1] or identity(store) != opened:  # no file number (some network drives): nothing tells two files apart
            return None  # the store was replaced since: the log just opened may be the new one's
        saves = _saves_by_others(conn)
        before = _header(fd)
        if before is None or not _finish_round(conn):
            return None
        cache = int(conn.execute("PRAGMA cache_size").fetchone()[0])
        conn.execute(f"PRAGMA cache_size={_FILL_CACHE}")
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if _header(fd) != before or _saves_by_others(conn) != saves:
                    return None  # someone saved since: the round on the disk is theirs, and live
                _start_round(conn, before[0])
                now = _header(fd)
                if now is None or now[0] != before[0] or _first_salt(now[1]) != (_first_salt(before[1]) + 1) & 0xFFFFFFFF:
                    return None  # a reader came in, so SQLite appended to the log and did not start it over; or it is not this store's log
                done = _overwrite_first_pages(fd, now[0])
                # Also with nothing left to overwrite: in a small log the fill itself went over every first page, and it is not on the disk yet. The
                # caller's checkpoint gives the blocks back at once, and what was not written by then never is.
                os.fsync(fd)
                drive_flush(fd)
                return done
            finally:
                conn.execute("ROLLBACK")
        finally:
            conn.execute(f"PRAGMA cache_size={cache}")
    finally:
        os.close(fd)


def _saves_by_others(conn: Any) -> int:
    return int(conn.execute("PRAGMA data_version").fetchone()[0])


def _finish_round(conn: Any) -> bool:
    row = conn.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()
    return row is not None and int(row[0]) == 0 and int(row[1]) > 0 and int(row[2]) == int(row[1])


def _start_round(conn: Any, page: int) -> None:
    """Make SQLite write to the log inside the open transaction, which the caller rolls back: a table of its own, never seen by anyone."""
    conn.execute("CREATE TABLE oo_log_scrub (x)")
    conn.execute("INSERT INTO oo_log_scrub VALUES (zeroblob(?))", (page * _FILL_PAGES,))


def _read_at(fd: int, offset: int, size: int) -> bytes:
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, size)


def _write_at(fd: int, offset: int, data: bytes) -> None:
    os.lseek(fd, offset, os.SEEK_SET)
    left = memoryview(data)
    while left:
        left = left[os.write(fd, left) :]


def _header(fd: int) -> tuple[int, bytes, bytes] | None:
    """The log's page size, the 8 bytes of salts its current round carries and the whole header, or None when it is no log header."""
    head = _read_at(fd, 0, _HEADER)
    if len(head) < _HEADER or int.from_bytes(head[:4], "big") not in _MAGIC:
        return None
    page = int.from_bytes(head[8:12], "big")
    if page < 512 or page > 65536 or page & (page - 1):
        return None
    return page, head[16:24], head


def _first_salt(salts: bytes) -> int:
    return int.from_bytes(salts[:4], "big")


def _overwrite_first_pages(fd: int, page: int) -> int:
    """Zero page 1 in every frame of the file. The caller holds the write lock in a transaction that itself started the log over and is
    rolled back, so no frame of it is in use."""
    size = os.fstat(fd).st_size
    zeros = bytes(page)
    done = 0
    for at in range(_HEADER, size - _FRAME, _FRAME + page):
        frame = _read_at(fd, at, _FRAME)
        if len(frame) < _FRAME or int.from_bytes(frame[:4], "big") != 1:
            continue
        _write_at(fd, at + _FRAME, zeros[: size - at - _FRAME])  # never past the end: the file does not grow
        done += 1
    return done
