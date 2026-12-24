"""The split corpus's segment opener (R826, row 409, stage 2).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHAT THIS STAGE IS. How a segment file in ``<data>/corpus/`` is opened, checked and held, and how the set of them is
opened in the background after an unlock. Nothing reads an article from a segment yet (stage 4) and nothing writes
one (stage 3): :func:`create_segment` exists so the opener can be tested on real files, behind
:data:`SEGMENT_WRITES_ENABLED`, which stays False until the erase, backup/restore and passphrase stages are on main.
With an empty registry (every corpus today) :func:`start_background_open` opens nothing and starts no thread.

EVERY OPEN (R826 b and d):

1. The folder is the data folder's own ``corpus`` folder, a real directory; the file is ``seg-<n>.db`` exactly, a
   regular file with one name, and so is any ``-wal``, ``-shm`` or ``-journal`` beside it. Anything else is never
   opened. Its first 100 bytes are read BEFORE any driver sees the file: a plaintext file must be in rollback-journal
   mode (header bytes 18 and 19 both 1, as every segment this app makes is), so a read-only open never creates or
   writes a ``-wal`` or ``-shm``, and its encryption must already match the shared file's (step 3).
2. The open goes through the app's factory (:func:`src.database.connect.connect`), READ-ONLY, so it never creates a
   file and never writes one, with the corpus key and the page size this app creates segments at. A key that does not
   open the file makes THIS segment unavailable: the wrong-passphrase verdict comes from the shared file alone (R826
   Q4), never from a segment.
3. The segment must be encrypted exactly when the shared file is: checked on the header before the open, and again on
   the driver the open actually used (sqlcipher3 or the standard one), never on evidence kept from an earlier open.
   A plaintext segment beside an encrypted corpus is refused, never read: it would be a file this app did not make,
   or a downgrade.
4. Before any row is read: ``trusted_schema`` off, ``cell_size_check`` on, ``writable_schema`` off, no memory map,
   and SQLite's defensive setting where the driver exposes it (the standard driver does; SQLCipher's driver has no
   ``db_config``, so on an encrypted segment the exact schema check below is what stands in its place).
5. The schema must be EXACTLY the schema this build makes a segment with (:func:`segment_ddl`, compared object by
   object, SQL text included): no trigger, view, virtual table, index or table more or less. Only SQLite's own
   statistics tables may be there besides, with SQLite's own SQL.
6. The file's recorded identity (number and id range, written by ``segments.commit_segment``) must equal its
   registry row, so a file swapped in under a segment's name is never read as that segment.

A segment that fails any step is "segment N unavailable" with a fixed reason code, never a smaller count (R775).
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import os
import re
import sqlite3
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.database.segments import (
    _SEGMENT_META_DDL,
    SEGMENT_NAME_RE,
    Reservation,
    Segment,
    SegmentError,
    commit_segment,
    registry,
    segment_counters,
    segment_identity,
)
from src.monitoring.secret_scrub import log_failure
from src.utils.drive_flush import drive_flush

#: The plaintext SQLite header's first 16 bytes.
_SQLITE_MAGIC = b"SQLite format 3\x00"

#: What a segment's sidecar files may be called; each, if present, must be a regular file with one name.
_SIDECARS = ("-wal", "-shm", "-journal")

_LOG = logging.getLogger(__name__)

#: Stays False until stages 6, 7 and 8 (erase, backup/restore, passphrase change) are on main (R826). Nothing in the
#: app sets it; tests turn it on to make real segment files.
SEGMENT_WRITES_ENABLED = False

#: The schema a segment of this build is made with, in order. Stage 3 adds the per-article tables here; the opener's
#: check compares against exactly what these statements make, so the two can never drift apart.
def segment_ddl() -> tuple[str, ...]:
    """Every statement a segment is made with, in order: its identity table, the per-article tables and indexes, and the two
    search indexes (``segment_schema``: derived from the models and the shared file's own DDL, never typed)."""
    from src.database.segment_schema import segment_search_ddl, segment_table_ddl

    return (_SEGMENT_META_DDL, *segment_table_ddl(), *segment_search_ddl())

#: SQLite's own statistics tables (``ANALYZE``, ``PRAGMA optimize``), allowed with exactly the SQL this SQLite writes for them:
#: read from an in-memory database ``ANALYZE`` just ran in, on the driver that opened the segment, never typed here.
def _sqlite_own(con: Any = None) -> frozenset[tuple[str, str, str, str]]:
    import importlib

    driver = importlib.import_module(type(con).__module__) if con is not None else sqlite3
    mem = driver.connect(":memory:")
    try:
        mem.executescript("CREATE TABLE t(x); CREATE INDEX i ON t(x); INSERT INTO t VALUES (1), (2); ANALYZE;")
        return frozenset(row for row in _schema_of(mem) if row[1].startswith("sqlite_stat"))
    finally:
        mem.close()

#: A closed segment is only read: its page cache is capped so 64 of them stay near 512 MB (Q4 measurement).
CLOSED_CACHE_KIB = 8192

#: Segments open on this many threads, newest first (R826 Q4; Q4 measured 2 vCPUs).
OPEN_THREADS = 2

#: How long a close waits for readers to give their segment connections back (they are interrupted first).
CLOSE_WAIT_S = 5.0

#: The page size this app creates every encrypted segment at, declared on open so a wrong key costs one derivation.
SEGMENT_PAGE_SIZE = 16384

#: Why a segment is unavailable. Fixed codes: never a driver's text, a path or a key.
REASONS = (
    "missing",  # no file at the segment's name
    "not_a_segment_file",  # a link, a directory, a file with a second name, or a folder that is not the corpus folder
    "locked",  # the corpus is locked: no key to open it with
    "in_use",  # another program holds a lock on the file
    "encryption_differs",  # plaintext beside an encrypted corpus, or the reverse
    "schema",  # the schema is not exactly the one this app makes
    "identity",  # the file records another segment, or no identity
    "changed_while_opening",  # the name led to another file by the end of the open
    "older_copy",  # the file records an older generation than the registry: an earlier copy put back in its place
    "recovery_unavailable",  # a crash's journal is beside a file that cannot be read as it lies, and this system cannot
    #                          make the recovery copy (no descriptor-relative calls and not Windows, or on Windows a volume
    #                          whose files have no stable identity, row 470): the file and its journal are left untouched
    "unreadable",  # anything else: damaged, held by another program, I/O, or a page 1 that fails its check
    "files_busy",  # R871: a backup, restore or encrypt is working on the segment files (:func:`exclusive_files`)
)
#: A diagnostic beside a reason, naming what failed and never why (R855 (2)): a page 1 that fails its check under the corpus
#: key is a wrong key OR a damaged page, and nothing here can tell which, so neither is named.
DETAILS = ("page_1_check_failed",)


class SegmentUnavailable(Exception):
    """One segment could not be opened. ``reason`` is one of :data:`REASONS`; the message is fixed words only."""

    def __init__(self, seg_no: int, reason: str, detail: str | None = None) -> None:
        assert reason in REASONS, reason
        assert detail is None or detail in DETAILS, detail
        super().__init__(f"segment {seg_no} unavailable")
        self.seg_no = seg_no
        self.reason = reason
        self.detail = detail


def writes_enabled() -> bool:
    """Whether this build writes segment files (:data:`SEGMENT_WRITES_ENABLED`), for a caller that chooses a path by it
    rather than refusing (row 1084): the switch itself is named only here."""
    return SEGMENT_WRITES_ENABLED


def require_writes() -> None:
    """Refuse unless :data:`SEGMENT_WRITES_ENABLED`: the first statement of every function that writes a segment file,
    here and in ``segment_write``, so the one switch stays in this module (and stays False until R826's stages allow).
    No segment file changes under a backup's read: the write itself runs inside :func:`write_section`, which waits."""
    if not SEGMENT_WRITES_ENABLED:
        raise SegmentError("segment files are not written by this build yet")


def corpus_folder() -> Path:
    from src.database.at_rest_state import SEGMENT_DIR
    from src.paths import data_dir_path

    return data_dir_path() / SEGMENT_DIR


def _normal_sql(sql: Any) -> str:
    return " ".join(str(sql or "").split())


def reference_schema(con: Any = None) -> frozenset[tuple[str, str, str, str]]:
    """What :func:`segment_ddl` makes, as (type, name, tbl_name, SQL with whitespace folded), read from an in-memory
    database the statements just ran in. Computed on every call: cheap, and never a stale copy."""
    import importlib

    driver = importlib.import_module(type(con).__module__) if con is not None else sqlite3
    mem = driver.connect(":memory:")
    try:
        for ddl in segment_ddl():
            mem.execute(ddl)
        return _schema_of(mem)
    finally:
        mem.close()


def _schema_of(con: Any) -> frozenset[tuple[str, str, str, str]]:
    rows = con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master").fetchall()
    return frozenset((str(t), str(n), str(tb), _normal_sql(s)) for t, n, tb, s in rows)


def lists_schema(con: Any = None) -> frozenset[tuple[str, str, str, str]]:
    """Row 1105 A: what the search top lists (``fts_top.list_ddl``) add to a segment made by :func:`segment_ddl`, read from
    an in-memory database both just ran in (their tables, triggers, index and SQLite's ``sqlite_sequence``)."""
    import importlib

    from src.database import fts_top

    driver = importlib.import_module(type(con).__module__) if con is not None else sqlite3
    mem = driver.connect(":memory:")
    try:
        for ddl in segment_ddl():
            mem.execute(ddl)
        base = _schema_of(mem)
        for ddl in fts_top.list_ddl():
            mem.execute(ddl)
        return _schema_of(mem) - base
    finally:
        mem.close()


def check_schema(con: Any) -> bool:
    """True when the open file's schema is exactly :func:`reference_schema`, plus at most SQLite's own statistics tables, and
    either none or ALL of the search top lists' objects (:func:`lists_schema`, row 1105 A: derived lists a part is sealed
    with); False only for a schema that was READ and differs. A read that fails raises (the opener names it: "in_use" when
    another program holds a lock, "unreadable" otherwise), so a held or damaged file is never reported as a foreign schema.
    Reads ``sqlite_master`` only."""
    got = _schema_of(con) - _sqlite_own(con)
    ref = reference_schema(con)
    return got == ref or got == ref | lists_schema(con)


def harden(con: Any, *, closed: bool) -> bool:
    """The settings a segment is read under, before any row is read. Returns whether SQLite's defensive setting is on
    (the standard driver only; see the module text)."""
    con.execute("PRAGMA trusted_schema = OFF")
    con.execute("PRAGMA cell_size_check = ON")
    con.execute("PRAGMA writable_schema = OFF")
    con.execute("PRAGMA mmap_size = 0")
    # R825: a sorter or temp table (stage 4c's sources mirror) spilled to a file would be plaintext beside an encrypted corpus.
    con.execute("PRAGMA temp_store = MEMORY")
    if closed:
        con.execute(f"PRAGMA cache_size = -{int(CLOSED_CACHE_KIB)}")
    setconfig = getattr(con, "setconfig", None)
    if setconfig is None:
        return False
    setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
    return True


def _identity_of_name(path: Path) -> tuple[int, int] | None:
    """(device, inode) of the regular, single-named file at ``path`` inside the corpus folder, else None."""
    folder = corpus_folder()
    if path.parent != folder:
        return None
    try:
        fst = os.lstat(folder)
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISDIR(fst.st_mode):
        return None  # a link where the corpus folder should be
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None
    return (st.st_dev, st.st_ino)


def _sidecars_are_plain(path: Path) -> bool:
    """Every ``-wal``/``-shm``/``-journal`` beside ``path`` is absent or a regular file with one name: SQLite would open
    and could write one, and a hard link or a link there would point that write at another file."""
    for suffix in _SIDECARS:
        try:
            st = os.lstat(f"{path}{suffix}")
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return False
    return True


def _absent_sidecars(path: Path) -> frozenset[str]:
    """The sidecar suffixes with nothing at their name now."""
    out = []
    for suffix in _SIDECARS:
        try:
            os.lstat(f"{path}{suffix}")
        except FileNotFoundError:
            out.append(suffix)
        except OSError:
            pass
    return frozenset(out)


def _remove_sidecars_made(path: Path, absent_before: frozenset[str]) -> None:
    """After a refused open: remove the ``-wal``/``-shm`` an open of a WAL-mode file made (a read-only open of one creates
    both). Only a name that was empty before the open and is now a regular file with one name, and a ``-wal`` only while
    it is empty (it then holds no page); never a ``-journal``, which a writer of the same file may be using. Best effort."""
    for suffix in ("-wal", "-shm"):
        if suffix not in absent_before:
            continue
        side = f"{path}{suffix}"
        try:
            st = os.lstat(side)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or (suffix == "-wal" and st.st_size != 0):
            continue
        with contextlib.suppress(OSError):
            os.unlink(side)


def _held_or_unreadable(exc: BaseException) -> str:
    from src.database.connect import held_by_another

    return "in_use" if held_by_another(exc) else "unreadable"


def _header_of(path: Path, ident: tuple[int, int]) -> bytes | None:
    """The first 100 bytes of the file at ``path``, read through the store's shared read descriptor (R789: never closes a
    descriptor another of this process's connections may hold a lock through), or None when the descriptor is not on
    the file ``ident`` names."""
    from src.database.connect import read_at, store_reader

    try:
        with store_reader(path) as fd:
            got = os.fstat(fd)
            if (got.st_dev, got.st_ino) != ident:
                return None
            return read_at(fd, 100, 0)
    except OSError:
        return None


def _header_encrypted(header: bytes) -> bool | None:
    """True: not a plaintext SQLite header (SQLCipher's page 1 begins with its random salt). False: a plaintext header in
    rollback-journal mode. None: a plaintext header in any other journal mode (WAL), or too short to be a segment."""
    if len(header) < 100:
        return None
    if header[:16] != _SQLITE_MAGIC:
        return True
    return False if (header[18], header[19]) == (1, 1) else None


def _shared_is_encrypted() -> bool | None:
    """The shared file's header, read now (never the cached reading: an encrypt-in-place changes it under the same name)."""
    from src.api.unlock import main_db_path
    from src.database.connect import is_encrypted_file

    main = main_db_path()
    return None if main is None else is_encrypted_file(main)


def open_segment(seg: Segment, *, key: str | None = None, plaintext_pin: tuple[int, int] | None = None):
    """Open one registered segment for reading, checked as the module text says. Returns the connection (the caller
    closes it) or raises :class:`SegmentUnavailable`. ``key`` defaults to the process passphrase.

    ``plaintext_pin`` (R871, stage 8's resume only, through :func:`rewrite_segment`): a PLAINTEXT segment beside an
    encrypted corpus is read, with every other check kept, only when the file at the name is the very file ``(device,
    inode)`` names; without it such a file is refused ("encryption_differs"), the refusal that keeps a planted file out.
    While :func:`exclusive_files` is held, only the thread holding it opens a segment ("files_busy" for any other)."""
    return _open_with_identity(seg, key=key, plaintext_pin=plaintext_pin)[0]


def _name_identity(seg: Segment) -> tuple[int, int] | None:
    """R1042: the (device, inode) of the regular file at the segment's name now, or None. Read just before and just after the
    set opens a segment: equal, the connection was opened from that file (the name led to it throughout)."""
    if not seg.file_name:
        return None
    try:
        st = os.lstat(corpus_folder() / seg.file_name)
    except OSError:
        return None
    return (int(st.st_dev), int(st.st_ino)) if stat.S_ISREG(st.st_mode) else None


def _open_with_identity(seg: Segment, *, key: str | None, plaintext_pin: tuple[int, int] | None = None):
    """:func:`open_segment`, with the (device, inode) of the very file every check ran on and the connection reads."""
    _refuse_while_busy(seg)
    path, before, shared_encrypted = _prechecked(seg, plaintext_pin=plaintext_pin)
    encrypted = bool(shared_encrypted)
    # A journal beside the file is either a live writer's (it holds the lock, and the read-only open below reads the last
    # committed state or waits) or a crash's: a HOT journal, which SQLite itself detects and refuses to roll back through a
    # read-only open. Only that refusal leads to a rollback, so a live transaction is never mistaken for a crash.
    try:
        return _open_and_check(seg, path, before, key, encrypted), before
    except _HotJournal:
        pass
    if not SEGMENT_WRITES_ENABLED:
        # Rolling a journal back writes the file, and this build writes no segment (the switch stays off): such a
        # segment is unreadable here, and its file and journal are left exactly as they are.
        raise SegmentUnavailable(seg.seg_no, "unreadable")
    try:
        # R871: a rollback is a write. It never waits for a backup's freeze (a writer's open calls this under the registry
        # lock): the segment is "files_busy" until the backup is done.
        with write_section(wait=False):
            return _recover_and_open(seg, path, before, key, encrypted), before
    except FilesFrozen:
        raise SegmentUnavailable(seg.seg_no, "files_busy") from None


def _recover_and_open(seg: Segment, path: Path, before: tuple[int, int], key: str | None, encrypted: bool):
    journal = _journal_identity(path)
    if journal is None:
        raise SegmentUnavailable(seg.seg_no, "unreadable")
    with _RECOVERY_LOCK:  # one confirmation and rollback at a time in this process: a copy is never another's to remove
        outcome = (seg.seg_no, before, journal)
        failed = _FAILED_RECOVERIES.get(outcome)
        if failed is not None:
            # The same file beside the same journal failed its confirmation earlier this session: said again, never copied
            # again (a copy is the whole segment, and a key derivation more).
            raise SegmentUnavailable(seg.seg_no, *failed)
        try:
            _confirm_beside_journal(seg, path, before, key, encrypted, journal)
        except _CopyNotMade as exc:
            # The copy could not be MADE (no room, an I/O error): a passing condition, tried again at the next open.
            raise SegmentUnavailable(seg.seg_no, exc.reason, exc.detail) from None
        except SegmentUnavailable as exc:
            if exc.reason not in ("in_use", "locked", "changed_while_opening"):  # those can change on their own
                _FAILED_RECOVERIES[outcome] = (exc.reason, exc.detail)
            raise
        _roll_back_journal(seg, path, before, key, encrypted, journal)
    try:
        return _open_and_check(seg, path, before, key, encrypted)
    except _HotJournal:
        raise SegmentUnavailable(seg.seg_no, "unreadable") from None


class _CopyNotMade(SegmentUnavailable):
    """The recovery copy could not be made (no room, an I/O error): never remembered as the file's own failure."""


class _HotJournal(SegmentUnavailable):
    """The read-only open met a hot journal (SQLITE_READONLY_ROLLBACK): a crash's, never a live writer's."""


def _is_hot_journal_refusal(exc: BaseException, path: Path) -> bool:
    """SQLite's refusal to roll a hot journal back through a read-only open. The standard driver names it
    (SQLITE_READONLY_ROLLBACK); sqlcipher3 gives only the primary code (SQLITE_READONLY), so there it also needs a
    journal beside the file. Measured on both drivers (R826 stage 4a): a live writer's journal gives "database is
    locked" or a clean read instead, never this."""
    name = getattr(exc, "sqlite_errorname", None)
    if name == "SQLITE_READONLY_ROLLBACK":
        return True
    return name in (None, "SQLITE_READONLY") and "readonly database" in str(exc) and _journal_left(path)


def _open_and_check(seg: Segment, path: Path, before: tuple[int, int], key: str | None, encrypted: bool):
    """The read-only open and every check after it. Raises :class:`_HotJournal` when SQLite meets a hot journal."""
    absent_before = _absent_sidecars(path)
    try:
        con = _checked_connect(seg, path, key, encrypted, read_only=True)
    except SegmentUnavailable:
        _remove_sidecars_made(path, absent_before)
        raise
    try:
        _check_open(seg, con, path, before, encrypted)
    except SegmentUnavailable:
        con.close()
        _remove_sidecars_made(path, absent_before)
        raise
    except Exception as exc:  # noqa: BLE001 - see above
        con.close()
        _remove_sidecars_made(path, absent_before)
        if _is_hot_journal_refusal(exc, path):
            raise _HotJournal(seg.seg_no, "unreadable") from None
        log_failure(_LOG, "a corpus segment could not be checked", exc, level=logging.DEBUG)
        raise SegmentUnavailable(seg.seg_no, _held_or_unreadable(exc)) from None
    return con


def _prechecked(seg: Segment, *, plaintext_pin: tuple[int, int] | None = None) -> tuple[Path, tuple[int, int], bool]:
    """Everything checked before any driver sees the file: the name, a regular single-named file in the corpus folder,
    plain sidecars, the header's encryption and journal mode against the shared file's. Returns (path, identity,
    shared_encrypted) or raises :class:`SegmentUnavailable`. With ``plaintext_pin`` (see :func:`open_segment`) a plaintext
    file whose identity is the pin is accepted beside an encrypted corpus, and the third value is False: the encryption
    every later check expects is the file's."""
    if seg.implicit or seg.file_name is None or seg.seg_no < 1:
        raise SegmentError("segment 0 is the shared file itself; it is not opened here")
    if SEGMENT_NAME_RE.match(seg.file_name) is None:
        raise SegmentUnavailable(seg.seg_no, "not_a_segment_file")
    path = corpus_folder() / seg.file_name
    try:
        os.lstat(path)
    except FileNotFoundError:
        raise SegmentUnavailable(seg.seg_no, "missing") from None
    except OSError:
        raise SegmentUnavailable(seg.seg_no, "unreadable") from None
    before = _identity_of_name(path)
    if before is None or not _sidecars_are_plain(path):
        raise SegmentUnavailable(seg.seg_no, "not_a_segment_file")
    header = _header_of(path, before)
    if header is None:
        raise SegmentUnavailable(seg.seg_no, "changed_while_opening")
    on_disk = _header_encrypted(header)
    if on_disk is None:
        raise SegmentUnavailable(seg.seg_no, "not_a_segment_file")
    shared_encrypted = _shared_is_encrypted()
    if plaintext_pin is not None and on_disk is False and shared_encrypted is True and tuple(plaintext_pin) == before:
        return path, before, False
    if shared_encrypted is None or on_disk != shared_encrypted:
        raise SegmentUnavailable(seg.seg_no, "encryption_differs")
    return path, before, shared_encrypted


def _journal_identity(path: Path) -> tuple[int, int, int, int] | None:
    """The ``-journal`` beside the file as it lies: (device, inode, size, mtime), or None when it is not a regular file with
    one name. Taken once before the confirmation; the copy is made from exactly that journal and the rollback replays
    exactly that journal, so one swapped in between is refused, never replayed unchecked."""
    try:
        st = os.lstat(f"{path}-journal")
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _journal_left(path: Path) -> bool:
    """A non-empty, regular, single-named ``-journal`` beside the file: what a crash inside a write transaction leaves (a
    hot journal), which a read-only open cannot roll back (SQLITE_READONLY_ROLLBACK)."""
    try:
        st = os.lstat(f"{path}-journal")
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size > 0


def _no_log_beside(path: Path) -> bool:
    """No ``-wal`` and no ``-shm`` beside the file. A read-write open of a file with a write-ahead log beside it would fold
    that log into the file when it closes, the loss the read-only open exists to prevent; a segment never has one."""
    for suffix in ("-wal", "-shm"):
        try:
            os.lstat(f"{path}{suffix}")
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return False
    return True


def _confirm_beside_journal(
    seg: Segment,
    path: Path,
    before: tuple[int, int],
    key: str | None,
    shared_encrypted: bool,
    journal: tuple[int, int, int, int] | None = None,
) -> None:
    """Before a hot journal is rolled back (a write to the file), prove the file is THIS segment, without writing anything:
    an ``immutable`` read-only open (no lock, the journal neither read nor touched) must show the same file, the same
    driver, the exact schema, this segment's identity and a generation no older than the registry's. The file is read as
    it lies, its uncommitted pages included: the identity is written once and never changes, and a generation only rises,
    so an interrupted transaction can show the committed number or a newer one, never an older. Anything READ that differs
    (a file swapped in under the name, another program's database with a journal of its own) is refused, and the file and
    its journal are left byte-identical (R826 stage 4a, docket row 409).

    What cannot be READ as it lies (a page torn by a power cut, which under SQLCipher also fails the page check the
    factory reports as a wrong passphrase) is confirmed on a rolled-back COPY instead (:func:`_confirm_on_a_copy`, R854
    stage 4d); a real wrong key fails there too, and the real file is still untouched."""
    from src.database.connect import _is_sqlcipher_conn, held_by_another

    try:
        con = _checked_connect(seg, path, key, shared_encrypted, read_only=True, immutable=True)
    except SegmentUnavailable as exc:
        if exc.reason != "unreadable":
            raise
        _confirm_on_a_copy(seg, path, before, key, shared_encrypted, journal)
        return
    torn = False
    try:
        if _identity_of_name(path) != before:
            raise SegmentUnavailable(seg.seg_no, "changed_while_opening")
        if _is_sqlcipher_conn(con) != shared_encrypted:
            raise SegmentUnavailable(seg.seg_no, "encryption_differs")
        harden(con, closed=True)
        if not check_schema(con):
            raise SegmentUnavailable(seg.seg_no, "schema")
        ident = segment_identity(con)
        counters = segment_counters(con)
        if ident is not None and ident != (seg.seg_no, seg.id_lo, seg.id_hi):
            raise SegmentUnavailable(seg.seg_no, "identity")
        if ident is None or counters is None:
            torn = True  # the identity or the counters could not be READ as the file lies: never taken as a mismatch
        elif seg.generation is not None and counters[0] < seg.generation:
            raise SegmentUnavailable(seg.seg_no, "older_copy")
    except SegmentUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - torn or damaged pages: confirmed on a copy below, the text in the debug log
        if held_by_another(exc):
            raise SegmentUnavailable(seg.seg_no, "in_use") from None
        log_failure(_LOG, "a corpus segment beside a journal could not be read as it lies", exc, level=logging.DEBUG)
        torn = True
    finally:
        con.close()
    if torn:
        _confirm_on_a_copy(seg, path, before, key, shared_encrypted, journal)


# --- R854 (stage 4d): a torn segment is confirmed on a rolled-back copy -------------------------------------------------

#: The one folder inside the corpus folder where a recovery copy is made. The erase sweeps it by exactly this name and these
#: file names (``crypto_erase.RECOVERY_DIR`` and ``_RECOVERY_RE``, #2443); a test fails if the two ever drift apart.
RECOVERY_DIR = "recovery"
_COPY_SUFFIX = ".check.db"
#: The only names in the folder that are the app's, exactly the erase's (``crypto_erase._RECOVERY_RE``): a copy is made only
#: under a name the erase sweeps, so a segment number of more than four digits is never copied, it stays unavailable.
_COPY_RE = re.compile(r"^(seg-[1-9][0-9]{0,3})\.check\.db(-journal)?\Z")
#: Room kept free beyond the copy itself (R793): a recovery never fills the disk the corpus lives on.
_RECOVERY_SPARE = 64 * 1024 * 1024
_COPY_CHUNK = 1024 * 1024
#: A confirmation beside a journal that failed, this session: (segment, file identity, journal identity) -> reason. Forgotten
#: when the set is closed (lock, erase, shutdown), so a new unlock (perhaps with another key) tries once more.
_FAILED_RECOVERIES: dict[tuple, tuple[str, str | None]] = {}
#: Held around every confirmation-and-rollback and around the unlock sweep: copy names are fixed per segment, so two
#: recoveries in this process (an opener thread and a writer, or an unlock's sweep) never remove each other's copy.
_RECOVERY_LOCK = threading.RLock()
#: What SQLite would leave beside a copy whose rolled-back page 1 said WAL (refused, but made before the refusal): never
#: made by a real segment's journal, swept at unlock all the same. The erase's own names are :data:`_COPY_RE`.
_COPY_LOG_RE = re.compile(r"^(seg-[1-9][0-9]{0,3})\.check\.db-(wal|shm)\Z")


def recovery_folder() -> Path:
    return corpus_folder() / RECOVERY_DIR


def _copy_names(seg_no: int) -> tuple[str, str]:
    name = f"seg-{int(seg_no)}{_COPY_SUFFIX}"
    return name, name + "-journal"


#: Row 470 (R855 (3)): a platform without descriptor-relative file calls (Windows) reaches the recovery folder BY PATH, its
#: identity checked again before every step on a file in it. Only Windows; any other such platform makes no copy.
_RECOVERY_BY_PATH = os.name == "nt"


def _recovery_mode() -> str | None:
    """"fd" (the folder held by a descriptor, its files reached through it: POSIX), "path" (Windows, row 470) or None (no
    copy can be made here: the segment stays unavailable, its file untouched)."""
    if os.name == "posix" and os.open in os.supports_dir_fd:
        return "fd"
    return "path" if _RECOVERY_BY_PATH else None


#: A reparse tag whose target is another name (a junction, a symbolic link): bit 29 of the tag (Microsoft's IsReparseTagNameSurrogate).
_NAME_SURROGATE = 0x20000000


def _redirects(st: Any) -> bool:
    """On Windows, an entry that points at another name: a junction or a symbolic link (``lstat`` reports a junction as a folder
    with the reparse-point attribute set). Other reparse points (a cloud placeholder, a deduplicated file) are the file itself.
    A reparse point whose tag cannot be read counts as one that redirects."""
    if not getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return False
    tag = getattr(st, "st_reparse_tag", None)
    return tag is None or bool(tag & _NAME_SURROGATE)


def _plain_dir(st: Any) -> bool:
    """A real folder: never a link, never a junction."""
    return stat.S_ISDIR(st.st_mode) and not _redirects(st)


def _plain_file(st: Any) -> bool:
    """A regular file with one name, never a link."""
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and not _redirects(st)


def _hold_windows_folder(folder: Path) -> Any:
    """Row 470 (security reads): on Windows, a handle on the folder itself (the reparse point if it is one, never its target),
    shared for reading and writing but NOT for deletion, held for the whole recovery. While it is open the folder, and any
    folder above it, cannot be renamed, moved or removed (each needs delete access, which the missing share refuses), so the
    path the recovery reaches its files by keeps naming this folder from the identity check to the last unlink."""
    _winapi: Any = importlib.import_module("_winapi")  # Windows only

    access = 0x0001 | 0x0080  # FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES: a data access, so the share mode is enforced
    share = 0x00000001 | 0x00000002  # FILE_SHARE_READ | FILE_SHARE_WRITE: no FILE_SHARE_DELETE
    flags = 0x02000000 | 0x00200000  # FILE_FLAG_BACKUP_SEMANTICS (a folder) | FILE_FLAG_OPEN_REPARSE_POINT (never followed)
    return _winapi.CreateFile(str(folder), access, share, 0, 3, flags, 0)  # 3 = OPEN_EXISTING


#: Row 470 (security reads): the Windows file systems whose file index is a stable identity. FAT and exFAT give a number a
#: new file can take after a delete, and a network share may give anything: no copy is made there (R888 (5)).
_FILE_ID_FILE_SYSTEMS = frozenset({"NTFS", "REFS"})


def _file_system_name(path: Path) -> str | None:
    """The name of the file system ``path`` is on (Windows), or None when it cannot be read or ``path`` is on a network
    share (whose reported name says nothing about the disk under it)."""
    import ctypes

    c: Any = ctypes  # WinDLL exists on Windows only
    try:
        k = c.WinDLL("kernel32", use_last_error=True)
        vol = c.create_unicode_buffer(1024)
        if not k.GetVolumePathNameW(str(path), vol, 1024):
            return None
        if str(vol.value).startswith("\\\\") or k.GetDriveTypeW(vol) == 4:  # a UNC path or DRIVE_REMOTE: a share names
            return None  # whatever file system its server reports (NTFS from Samba over any disk), never trusted here
        name = c.create_unicode_buffer(261)
        if not k.GetVolumeInformationW(vol, None, 0, None, None, None, name, 261):
            return None
    except Exception:  # noqa: BLE001 - anything unexpected (ctypes.ArgumentError too) refuses the copy
        return None
    return str(name.value)


def _redirect_above(folder: Path) -> bool:
    """Whether a folder above ``folder`` is a junction or a link (Windows). Its target could be changed while the recovery
    holds its folder, so the path would name another one; a real folder above cannot be renamed while the handle is held,
    nor made a junction in place while it holds a folder (a junction is set only on an empty folder). Unreadable: True."""
    try:
        return any(_redirects(os.lstat(p)) for p in folder.parents)
    except OSError:
        return True


def _path_mode_usable(path: Path) -> bool:
    """Row 470 (R888 (5)): by path, a copy is made only where files keep a stable identity and nothing above the recovery
    folder redirects. Elsewhere the segment stays unavailable ("recovery_unavailable"), its file untouched."""
    try:
        if not os.lstat(path).st_ino:
            return False
    except OSError:
        return False
    if _redirect_above(recovery_folder()):
        return False
    return not _RECOVERY_BY_PATH or str(_file_system_name(path) or "").upper() in _FILE_ID_FILE_SYSTEMS


def _release_windows_folder(handle: Any) -> None:
    _winapi: Any = importlib.import_module("_winapi")
    _winapi.CloseHandle(handle)


class _RecoveryDir:
    """``corpus/recovery`` as it was found: held by a descriptor (POSIX), or on Windows (row 470) reached by path while a
    handle that refuses deletion keeps the folder, and every folder above it, from being renamed or replaced. :meth:`confirm`
    also checks the folder's identity again before each step on a file in it."""

    def __init__(self, fd: int | None, ident: tuple[int, int], held: Any = None) -> None:
        self.fd, self.ident, self.held = fd, ident, held

    def where(self, name: str) -> str:
        return name if self.fd is not None else str(recovery_folder() / name)

    def kw(self) -> dict:
        return {"dir_fd": self.fd} if self.fd is not None else {}

    def confirm(self) -> None:
        if self.fd is not None:
            return
        st = os.lstat(recovery_folder())
        if not _plain_dir(st) or (st.st_dev, st.st_ino) != self.ident:
            raise OSError("the recovery folder changed")

    def listdir(self) -> list[str]:
        self.confirm()
        return os.listdir(self.fd if self.fd is not None else recovery_folder())

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        if self.held is not None:
            held, self.held = self.held, None
            _release_windows_folder(held)


def _open_recovery_folder(create: bool) -> _RecoveryDir | None:
    """``corpus/recovery``: a private folder (0700, this user's, on POSIX; on Windows it has the data folder's own access
    rules), held by a descriptor opened no-follow where the platform can, else by path (row 470). ``create`` makes it when
    absent; otherwise an absent folder answers None. Anything else at the name (a link, a junction, a file, a folder open to
    others) raises :class:`OSError`, and nothing is made or followed."""
    mode = _recovery_mode()
    if mode is None:
        raise OSError("no recovery copy can be made on this system")
    folder = recovery_folder()
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(folder, 0o700)
    try:
        st = os.lstat(folder)
    except FileNotFoundError:
        if create:
            raise
        return None
    if not _plain_dir(st) or (os.name == "posix" and (st.st_uid != os.getuid() or st.st_mode & 0o077)):
        raise OSError("the recovery folder is not this app's private folder")
    if mode == "path":
        if not st.st_ino:
            raise OSError("this volume gives its folders no stable identity")
        held = _hold_windows_folder(folder) if os.name == "nt" else None
        d = _RecoveryDir(None, (st.st_dev, st.st_ino), held)
        try:
            d.confirm()  # the handle is on the folder that was checked: nothing could replace it once the handle was open
            if _redirect_above(folder):  # checked with the handle held: no real folder above can become a link after it
                raise OSError("a folder above the recovery folder is a junction or a link")
        except BaseException:
            d.close()
            raise
        return d
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(folder, flags)
    got = os.fstat(fd)
    if (got.st_dev, got.st_ino) != (st.st_dev, st.st_ino):
        os.close(fd)
        raise OSError("the recovery folder changed while it was opened")
    return _RecoveryDir(fd, (st.st_dev, st.st_ino))


def _remove_copy(d: _RecoveryDir, name: str) -> bool:
    """R854 (4): a copy's page 1 (or a journal's header) overwritten with random bytes and synced, then the name unlinked.
    Only a regular file with one name is touched. Returns False when nothing is at the name; anything else there that cannot
    be removed this way (a second name, a link, a file replaced meanwhile) is left and raises :class:`OSError`, so a copy
    that is still there is never taken for a removed one (R854: the copy is destroyed BEFORE the real file is rolled back)."""
    where = d.where(name)
    d.confirm()
    try:
        st = os.stat(where, follow_symlinks=False, **d.kw())
    except FileNotFoundError:
        return False
    if not _plain_file(st):
        raise OSError("a recovery copy name holds something that is not a plain file: left as it is")
    flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(where, flags, **d.kw())  # O_NONBLOCK: a pipe swapped in after the check never blocks the open
    try:
        got = os.fstat(fd)
        if (got.st_dev, got.st_ino) != (st.st_dev, st.st_ino):
            raise OSError("a recovery copy was replaced while it was being removed: left as it is")
        n = min(int(got.st_size), SEGMENT_PAGE_SIZE)
        if n:
            os.lseek(fd, 0, os.SEEK_SET)
            if os.write(fd, os.urandom(n)) != n:
                raise OSError("page 1 was not overwritten in full")  # left for the next sweep, never unlinked half-done
            os.fsync(fd)
            drive_flush(fd)  # row 1074: on macOS, the drive's own cache too
    finally:
        os.close(fd)
    d.confirm()
    os.unlink(where, **d.kw())
    return True


def _remove_copies_of(d: _RecoveryDir, seg_no: int) -> None:
    """Both of a segment's copy names, each tried whatever happened to the other; the first failure is raised after."""
    failed: OSError | None = None
    for name in _copy_names(seg_no):
        try:
            _remove_copy(d, name)
        except OSError as exc:
            failed = failed or exc
    if failed is not None:
        raise failed


def _drop_folder_if_empty() -> None:
    with contextlib.suppress(OSError):  # not empty (a copy left, or something not the app's), or gone: left as it is
        os.rmdir(recovery_folder())


def sweep_recovery_leftovers() -> int:
    """R854 (5): every recovery copy a crash left, removed as (4) says, at unlock. A leftover is never used as a segment
    and never put over the real file: a recovery always starts again from the real file. Makes nothing: an absent folder
    stays absent. Names that are not the app's are left. Returns how many files were removed."""
    if _recovery_mode() is None:
        return 0  # no copy is ever made there (:func:`_confirm_on_a_copy`)
    if not _RECOVERY_LOCK.acquire(blocking=False):
        return 0  # a recovery is running in this process: it removes its own copy, and the next unlock sweeps the rest
    try:
        return _sweep_locked()
    finally:
        _RECOVERY_LOCK.release()


def _sweep_locked() -> int:
    try:
        d = _open_recovery_folder(create=False)
    except OSError:
        return 0
    if d is None:
        return 0
    removed = 0
    try:
        for name in sorted(d.listdir()):
            if not (_COPY_RE.match(name) or _COPY_LOG_RE.match(name)):
                continue
            try:
                removed += _remove_copy(d, name)
            except OSError as exc:
                log_failure(_LOG, "a leftover recovery copy could not be removed", exc, level=logging.DEBUG)
    except OSError as exc:
        log_failure(_LOG, "the recovery folder could not be listed", exc, level=logging.DEBUG)
    finally:
        d.close()
    _drop_folder_if_empty()
    return removed


def _copy_bytes(read_at: Any, src_fd: int, out: int, size: int) -> None:
    """The loop of :func:`_copy_through`, in a scope with no cleanup of its own: the descriptor is closed by the caller."""
    for off in range(0, size, _COPY_CHUNK):
        want = min(_COPY_CHUNK, size - off)
        chunk = read_at(src_fd, want, off)
        if len(chunk) != want or os.write(out, chunk) != want:
            raise OSError("the copy is not the file's size")


def _copy_through(src_fd: int, d: _RecoveryDir, name: str, size: int) -> tuple[int, int]:
    """``size`` bytes of ``src_fd`` (read at offsets, never moving a shared position) into a NEW file ``name`` in the
    recovery folder: created exclusively, no-follow, 0600, synced."""
    from src.database.connect import read_at

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    d.confirm()
    out = os.open(d.where(name), flags, 0o600, **d.kw())  # O_EXCL: never a file (or a link) already at the name
    try:
        _copy_bytes(read_at, src_fd, out, size)
        os.fsync(out)
        drive_flush(out)  # row 1074: on macOS, the drive's own cache too
        st = os.fstat(out)
        return st.st_dev, st.st_ino  # the file written: the check later opens it by name and compares
    finally:
        os.close(out)


def _confirm_on_a_copy(
    seg: Segment,
    path: Path,
    before: tuple[int, int],
    key: str | None,
    shared_encrypted: bool,
    journal: tuple[int, int, int, int] | None = None,
) -> None:
    """R854: the file and its hot journal copied into ``corpus/recovery`` (through kept read descriptors, R789; a free-space
    check first, R793), the COPY rolled back by SQLite and checked (same driver, rollback-journal mode, exact schema, this
    segment's identity, a generation no older than the registry's, ``quick_check``), then the copy removed (R854 (4)), on
    success and on failure alike (R794). Returns when the copy passed; the caller then rolls the real file back. Raises
    :class:`SegmentUnavailable` otherwise, the real file and its journal untouched."""
    import shutil

    from src.database.connect import _is_sqlcipher_conn, connect, store_reader

    require_writes()
    mode = _recovery_mode()
    if mode is None or (mode == "path" and not _path_mode_usable(path)):
        # The folder is held by a descriptor (POSIX) or, on Windows, by a handle that refuses its renaming, its identity
        # checked before each step (row 470). A platform that can do neither makes no copy, nor does a volume whose files
        # have no stable identity (FAT, exFAT, a network share) or a data folder reached through a junction or a link: a
        # torn segment stays unavailable, its file untouched.
        raise SegmentUnavailable(seg.seg_no, "recovery_unavailable")
    jpath = Path(f"{path}-journal")
    try:
        jst = os.lstat(jpath)
    except OSError:
        raise SegmentUnavailable(seg.seg_no, "unreadable") from None
    if not _plain_file(jst):
        raise SegmentUnavailable(seg.seg_no, "not_a_segment_file")
    if journal is not None and (jst.st_dev, jst.st_ino, jst.st_size, jst.st_mtime_ns) != journal:
        raise SegmentUnavailable(seg.seg_no, "changed_while_opening")
    copy_name, journal_name = _copy_names(seg.seg_no)
    if not (_COPY_RE.match(copy_name) and _COPY_RE.match(journal_name)):
        raise SegmentUnavailable(seg.seg_no, "unreadable")  # a name the erase would not sweep: no copy is made
    dfd: _RecoveryDir | None = None
    try:
        dfd = _open_recovery_folder(create=True)
        assert dfd is not None
        if dfd.ident[0] != os.lstat(path).st_dev:
            raise SegmentUnavailable(seg.seg_no, "unreadable")  # R854 (1): the copy is made on the corpus's own filesystem
        _remove_copies_of(dfd, seg.seg_no)  # a leftover is never used: the recovery starts again from the real file
        with store_reader(path) as fd, store_reader(jpath) as jfd:
            fst, jfst = os.fstat(fd), os.fstat(jfd)
            if (fst.st_dev, fst.st_ino) != before or (jfst.st_dev, jfst.st_ino) != (jst.st_dev, jst.st_ino):
                raise SegmentUnavailable(seg.seg_no, "changed_while_opening")
            if shutil.disk_usage(recovery_folder()).free < fst.st_size + jfst.st_size + _RECOVERY_SPARE:
                raise _CopyNotMade(seg.seg_no, "unreadable")  # no room for the copy: nothing is made (R793)
            written = _copy_through(fd, dfd, copy_name, int(fst.st_size))
            _copy_through(jfd, dfd, journal_name, int(jfst.st_size))
        if _identity_of_name(path) != before:
            raise SegmentUnavailable(seg.seg_no, "changed_while_opening")
        copy = recovery_folder() / copy_name

        def same_copy() -> bool:
            # The check opens the copy by NAME; the name must still lead to the file written above (a renamed or linked
            # folder would point the check at another file, and its pass would let the real rollback through).
            try:
                dfd.confirm()
                st = os.stat(dfd.where(copy_name), follow_symlinks=False, **dfd.kw())
                nst = os.lstat(copy)
            except OSError:
                return False
            return _plain_file(nst) and (st.st_dev, st.st_ino) == written == (nst.st_dev, nst.st_ino)

        if not same_copy():
            raise SegmentUnavailable(seg.seg_no, "changed_while_opening")
        from src.database.connect import WrongPassphraseError

        try:
            con = connect(copy, key=key, read_only=False, existing_no_follow=True, check_same_thread=False,
                          cipher_page_size=SEGMENT_PAGE_SIZE)
        except WrongPassphraseError:
            # A wrong key and a page 1 the journal did not restore look the same here: never named as either (R855 (2)).
            raise SegmentUnavailable(seg.seg_no, "unreadable", "page_1_check_failed") from None
        except Exception as exc:  # noqa: BLE001 - the copy did not open: the reason is fixed words, the text in the debug log
            log_failure(_LOG, "a corpus segment's recovery copy could not be opened", exc, level=logging.DEBUG)
            raise SegmentUnavailable(seg.seg_no, "unreadable") from None
        try:
            con.execute("PRAGMA temp_store = MEMORY")  # R825
            mode = con.execute("PRAGMA journal_mode").fetchone()  # the first read: SQLite rolls the copy's journal back
            if mode is None or str(mode[0]).lower() != "delete":
                raise SegmentUnavailable(seg.seg_no, "not_a_segment_file")
            if _is_sqlcipher_conn(con) != shared_encrypted:
                raise SegmentUnavailable(seg.seg_no, "encryption_differs")
            harden(con, closed=True)
            if not check_schema(con):
                raise SegmentUnavailable(seg.seg_no, "schema")
            if segment_identity(con) != (seg.seg_no, seg.id_lo, seg.id_hi):
                raise SegmentUnavailable(seg.seg_no, "identity")
            counters = segment_counters(con)
            if counters is None:
                raise SegmentUnavailable(seg.seg_no, "identity")
            if seg.generation is not None and counters[0] < seg.generation:
                raise SegmentUnavailable(seg.seg_no, "older_copy")
            check = con.execute("PRAGMA quick_check").fetchall()
            if [tuple(r) for r in check] != [("ok",)]:
                raise SegmentUnavailable(seg.seg_no, "unreadable")
            if not same_copy():
                raise SegmentUnavailable(seg.seg_no, "changed_while_opening")
        except SegmentUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - the rolled-back copy is damaged too: one fixed reason
            log_failure(_LOG, "a corpus segment's recovery copy did not pass its checks", exc, level=logging.DEBUG)
            raise SegmentUnavailable(seg.seg_no, "unreadable") from None
        finally:
            con.close()
    except SegmentUnavailable:
        raise
    except OSError as exc:
        log_failure(_LOG, "a corpus segment's recovery copy could not be made", exc, level=logging.DEBUG)
        raise _CopyNotMade(seg.seg_no, "unreadable") from None
    finally:
        removed = True
        if dfd is not None:
            try:
                _remove_copies_of(dfd, seg.seg_no)
            except OSError as exc:
                removed = False
                log_failure(_LOG, "a corpus segment's recovery copy could not be removed", exc, level=logging.DEBUG)
            for leftover in ("-wal", "-shm"):  # never made (rollback-journal mode, checked above); never left either
                try:
                    _remove_copy(dfd, copy_name + leftover)
                except OSError as exc:
                    removed = False
                    log_failure(_LOG, "a corpus segment's recovery copy could not be removed", exc, level=logging.DEBUG)
            dfd.close()
            _drop_folder_if_empty()
    if not removed:
        # R854: the copy is destroyed BEFORE the real file is rolled back. A copy that could not be removed (it waits for
        # the unlock sweep) means no rollback now, even after a passed check.
        raise _CopyNotMade(seg.seg_no, "unreadable")


def _roll_back_journal(
    seg: Segment,
    path: Path,
    before: tuple[int, int],
    key: str | None,
    shared_encrypted: bool,
    journal: tuple[int, int, int, int] | None = None,
) -> None:
    """Roll a hot journal back with one read-write open of the checked file through the app's factory (SQLite rolls back on
    the first read), so the read-only open that follows sees the last committed state. The journal is SQLite's own record
    of the pages it was changing; writing them back restores exactly the committed file. Nothing else is read or written."""
    from src.database.connect import _is_sqlcipher_conn

    if not _no_log_beside(path):
        raise SegmentUnavailable(seg.seg_no, "not_a_segment_file")
    if journal is not None and _journal_identity(path) != journal:
        raise SegmentUnavailable(seg.seg_no, "changed_while_opening")  # not the journal that was confirmed: never replayed
    absent_before = _absent_sidecars(path)
    # The file was confirmed as this segment a moment before (:func:`_confirm_beside_journal`). The factory's open reads
    # page 1 before the identity below is checked again, so a rollback may already have run by then: swapping the name in
    # that moment needs write access to the app's 0700 corpus folder, which already grants more than this.
    con = _checked_connect(seg, path, key, shared_encrypted, read_only=False)
    try:
        if _identity_of_name(path) != before:
            raise SegmentUnavailable(seg.seg_no, "changed_while_opening")
        if _is_sqlcipher_conn(con) != shared_encrypted:
            raise SegmentUnavailable(seg.seg_no, "encryption_differs")
        con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    except SegmentUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - one fixed reason, the text stays in the debug log
        log_failure(_LOG, "a corpus segment's journal could not be rolled back", exc, level=logging.DEBUG)
        raise SegmentUnavailable(seg.seg_no, _held_or_unreadable(exc)) from None
    finally:
        con.close()
        _remove_sidecars_made(path, absent_before)


def _checked_connect(
    seg: Segment,
    path: Path,
    key: str | None,
    shared_encrypted: bool,
    *,
    read_only: bool,
    immutable: bool = False,
    sqlcipher_host: bool = False,
):
    """The factory's open of a prechecked segment, its failures named with the fixed reasons."""
    from src.database.connect import (
        DatabaseLockedError,
        SharedOpenRefused,
        StoreHeldError,
        WrongPassphraseError,
        connect,
    )

    try:
        return connect(
            path,
            key=key,
            read_only=read_only,
            immutable=immutable,
            existing_no_follow=not read_only,  # a read-write open never creates the file and never follows a link (3b)
            check_same_thread=False,
            cipher_page_size=SEGMENT_PAGE_SIZE,
            sqlcipher_host=sqlcipher_host,
        )
    except SharedOpenRefused as exc:
        # Row 1019: a standard connection of this process holds the file a hosted open needs alone ("in_use", passes), or
        # this system cannot list its own open files ("unreadable": trying again does not help).
        raise SegmentUnavailable(seg.seg_no, "unreadable" if exc.cannot_tell else "in_use") from None
    except StoreHeldError:
        raise SegmentUnavailable(seg.seg_no, "in_use") from None
    except WrongPassphraseError as exc:
        # The factory names every failed keyed open a wrong passphrase, chained from the error that got past page 1: a hot
        # journal's refusal is one of those, and is told apart here (measured: sqlcipher3, code 8 under the right key).
        if read_only and not immutable and exc.__cause__ is not None and _is_hot_journal_refusal(exc.__cause__, path):
            raise _HotJournal(seg.seg_no, "unreadable") from None
        # A wrong key and a damaged page 1 fail the same check: the cause is never named (R855 (2)).
        raise SegmentUnavailable(seg.seg_no, "unreadable", "page_1_check_failed") from None
    except DatabaseLockedError:
        # No key: the corpus is locked, or (a plaintext corpus) the file is not plaintext like the corpus is.
        reason = "locked" if shared_encrypted else "encryption_differs"
        raise SegmentUnavailable(seg.seg_no, reason) from None
    except FileNotFoundError:
        raise SegmentUnavailable(seg.seg_no, "missing") from None
    except Exception as exc:  # noqa: BLE001 - damaged, held, I/O: one fixed reason, the text stays in the debug log
        if read_only and not immutable and _is_hot_journal_refusal(exc, path):
            raise _HotJournal(seg.seg_no, "unreadable") from None
        log_failure(_LOG, "a corpus segment could not be opened", exc, level=logging.DEBUG)
        raise SegmentUnavailable(seg.seg_no, _held_or_unreadable(exc)) from None


def _check_open(seg: Segment, con: Any, path: Path, before: tuple[int, int], shared_encrypted: bool) -> None:
    """Every check after the open, before any row is read: the same file, the same driver, rollback-journal mode, the
    hardening, the exact schema, the identity, and a generation no older than the registry's. Raises
    :class:`SegmentUnavailable` (or the driver's error, which the caller names)."""
    from src.database.connect import _is_sqlcipher_conn

    if _identity_of_name(path) != before:
        raise SegmentUnavailable(seg.seg_no, "changed_while_opening")
    # An encrypted header hides the journal mode, so it is asked here: a segment is always in rollback-journal mode
    # (the mode this app makes it in). A WAL-mode file is refused, and the -wal/-shm its open made are removed below.
    mode = con.execute("PRAGMA journal_mode").fetchone()
    if mode is None or str(mode[0]).lower() != "delete":
        raise SegmentUnavailable(seg.seg_no, "not_a_segment_file")
    # The driver the open used, never evidence from an earlier open: a plaintext file swapped in for the open and back
    # out again is opened by the standard driver, and is refused here.
    if _is_sqlcipher_conn(con) != bool(shared_encrypted):
        raise SegmentUnavailable(seg.seg_no, "encryption_differs")
    harden(con, closed=seg.state == "closed")
    if not check_schema(con):
        raise SegmentUnavailable(seg.seg_no, "schema")
    if segment_identity(con) != (seg.seg_no, seg.id_lo, seg.id_hi):
        raise SegmentUnavailable(seg.seg_no, "identity")
    counters = segment_counters(con)
    if counters is None:
        raise SegmentUnavailable(seg.seg_no, "identity")
    # Only a file OLDER than the registry is refused. A newer one is what a crash between the file's raise and the
    # registry's leaves (the file is always raised first); the writer catches the registry up.
    if seg.generation is not None and counters[0] < seg.generation:
        raise SegmentUnavailable(seg.seg_no, "older_copy")


def _take_name(r: Reservation) -> tuple[Path, Path, tuple[int, int], bool]:
    """Take the reservation's file name, EMPTY, for this call alone: (folder, path, the new file's (device, inode), whether
    the shared file is encrypted). O_EXCL refuses any file or link already there, O_NOFOLLOW any link, and the factory then
    treats the empty file as fresh. Refused unless :data:`SEGMENT_WRITES_ENABLED`."""
    from src.paths import refuse_if_erased

    if not SEGMENT_WRITES_ENABLED:
        raise SegmentError("segment files are not written by this build yet")
    if SEGMENT_NAME_RE.match(r.file_name) is None:
        raise SegmentError("not a segment file name")
    folder = corpus_folder()
    refuse_if_erased(folder)
    with contextlib.suppress(FileExistsError):
        os.mkdir(folder, 0o700)
    st = os.lstat(folder)
    if not stat.S_ISDIR(st.st_mode):
        raise SegmentError("the corpus folder is not a folder")
    encrypted = _shared_is_encrypted()
    if encrypted is None:
        raise SegmentError("the shared file's encryption could not be read")
    path = folder / r.file_name
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0),
                     0o600)
    except FileExistsError:
        raise SegmentError("a file already has this segment's name; it is never overwritten") from None
    try:
        made = os.fstat(fd)
    finally:
        os.close(fd)  # nothing of this process holds the new, empty file yet (R789)
    return folder, path, (made.st_dev, made.st_ino), bool(encrypted)


def _connect_new(path: Path, ident: tuple[int, int], key: str | None, encrypted: bool, statements: tuple[str, ...]) -> Any:
    """The factory's connection to the new, empty file at ``path``, in autocommit mode, with ``statements`` run. Its
    (device, inode) is checked against ``ident`` before and after, so a name swapped for a link to another file (the shared
    corpus, under the same key) gets no table and no row."""
    from src.database.connect import connect

    if encrypted:
        con = connect(path, key=key, create_encrypted=True, cipher_page_size=SEGMENT_PAGE_SIZE)
    else:
        con = connect(path, create_encrypted=False)
    try:
        if _identity_of_name(path) != ident:
            raise SegmentError("the segment's name led to another file while it was being made; nothing was written")
        con.isolation_level = None
        for ddl in statements:
            con.execute(ddl)
        if _identity_of_name(path) != ident:
            raise SegmentError("the segment's name led to another file while it was being made; nothing was written")
    except BaseException:
        con.close()
        raise
    return con


def _free_failed(folder: Path, path: Path, ident: tuple[int, int]) -> None:
    """After a create or a bulk load failed: free its name (:func:`_remove_failed_create`) and forget any at-rest entry that
    named the file (R828 (4)); a name that leads to another file is left in place and said so."""
    if _remove_failed_create(folder, path.name, ident):
        from src.database.at_rest_state import forget_segment

        forget_segment(path)
        return
    raise SegmentError(
        "the segment could not be made, and the file at its name is not the one this call made; it was left in place"
    ) from None


def record_keyed(seg: Segment, path: Path, key: str | None) -> None:
    """Name a new encrypted segment in the at-rest record while a keyed read of it is open (lane D, R828): a fresh file
    counts as keyed only once it is reopened with the key, here by the reader with every check."""
    from src.database.at_rest_state import record_segment

    back = open_segment(seg, key=key)
    try:
        if not record_segment(path):
            raise SegmentError("the new segment could not be named in the at-rest record")
    finally:
        back.close()


def create_segment(r: Reservation, *, key: str | None = None) -> Path:
    """Make the new, empty segment file of a reservation (``segments.reserve_segment`` step 2): created through the app's
    factory with the corpus key (SQLCipher gives every new file its own random salt in page 1), the schema of
    :func:`segment_ddl` and its identity written in the file's own transaction, then read back with the key and named in
    the at-rest record while that keyed read is open (R828). Refused unless :data:`SEGMENT_WRITES_ENABLED`."""
    if not SEGMENT_WRITES_ENABLED:
        raise SegmentError("segment files are not written by this build yet")
    with write_section(wait=False):  # R871: never under a backup's read; made under the registry lock, so it never waits
        return _create_segment(r, key)


def _create_segment(r: Reservation, key: str | None) -> Path:
    folder, path, ident, encrypted = _take_name(r)
    try:
        con = _connect_new(path, ident, key, encrypted, tuple(d for d in segment_ddl() if d is not _SEGMENT_META_DDL))
        try:
            commit_segment(con, r)
        finally:
            con.close()
        if encrypted:
            record_keyed(Segment(r.seg_no, r.file_name, "reserved", r.id_lo, r.id_hi), path, key)
    except BaseException:
        _free_failed(folder, path, ident)
        raise
    return path


def create_bulk_segment(r: Reservation, *, key: str | None = None) -> tuple[Path, tuple[int, int], Any, bool]:
    """The new file of a bulk load (``segment_write.BulkLoad``): taken and made as :func:`create_segment` makes a segment,
    but with only the statements :func:`segment_schema.bulk_split` keeps for the load (no non-unique index, no search sync
    trigger) and NO identity: until the seal writes one, the file proves nothing, so a crash mid-load leaves a reservation
    that ``segments.reconcile`` abandons, and the half-loaded file is never read. Returns (path, its (device, inode), the
    open connection, whether it is encrypted). The at-rest record names the file only at the seal (until then an erase
    treats it as of unknown encryption and overwrites it whole)."""

    if not SEGMENT_WRITES_ENABLED:
        raise SegmentError("segment files are not written by this build yet")
    with write_section(wait=False):  # R871: as create_segment; the load's own transactions and seal take it again
        return _create_bulk_segment(r, key)


def _create_bulk_segment(r: Reservation, key: str | None) -> tuple[Path, tuple[int, int], Any, bool]:
    from src.database.segment_schema import bulk_split

    folder, path, ident, encrypted = _take_name(r)
    try:
        now, _later = bulk_split(segment_ddl())
        con = _connect_new(path, ident, key, encrypted, tuple(d for d in now if d is not _SEGMENT_META_DDL))
    except BaseException:
        _free_failed(folder, path, ident)
        raise
    return path, ident, con, encrypted


def _remove_failed_create(folder: Path, name: str, ident: tuple[int, int]) -> bool:
    """A create that failed frees its name: the file goes when the name still leads to the very file this call made (same
    device and inode, regular, one name), looked at and removed relative to the corpus folder's own descriptor where the
    system offers one. Anything else at the name is never touched, and False says so. True also when the name is already
    empty. Once the file is gone, a regular single-named sidecar left at its name goes too: a journal left beside a name
    would otherwise be rolled into the next file made there."""
    if os.unlink in os.supports_dir_fd and os.lstat in os.supports_dir_fd and hasattr(os, "O_DIRECTORY"):
        flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            dfd = os.open(folder, flags)
        except OSError:
            return False
        try:
            return _remove_at(name, ident, dfd)
        finally:
            os.close(dfd)
    if _identity_of_name(folder / name) not in (None, ident):
        return False
    return _remove_at(str(folder / name), ident, None)


def _remove_at(name: str, ident: tuple[int, int], dfd: int | None) -> bool:
    def plain(n: str) -> os.stat_result | None:
        st = os.lstat(n, dir_fd=dfd)
        return st if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 else None

    try:
        try:
            st = plain(name)
        except FileNotFoundError:
            gone = True
        else:
            if st is None or (st.st_dev, st.st_ino) != ident:
                return False
            os.unlink(name, dir_fd=dfd)
            gone = True
        for suffix in _SIDECARS:
            with contextlib.suppress(OSError):
                if plain(name + suffix) is not None:
                    os.unlink(name + suffix, dir_fd=dfd)
        return gone
    except OSError:
        return False


@dataclass
class SegmentSet:
    """The registered segments of the corpus and their connections, opened in the background newest first. Thread-safe;
    :meth:`status` is what the UI and every count read while opening (R826 Q4: "N of M segments")."""

    segments: list[Segment] = field(default_factory=list)
    _cons: dict[int, Any] = field(default_factory=dict)
    #: R1042: the (device, inode) of the very file each segment was opened and checked from (the sweep of retired copies
    #: removes one only while the file now at the replacement's name is that file).
    _opened_from: dict[int, tuple[int, int]] = field(default_factory=dict)
    _unavailable: dict[int, str] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _done: threading.Event = field(default_factory=threading.Event)
    _closed: bool = False
    # R826 stage 4c: readers. A borrowed connection is never closed under its reader: a close, a rollover or an eviction marks
    # it, and the last reader to give it back closes it. One reader at a time per connection (a sqlite3 connection is not
    # safe for two statements at once from two threads).
    # Keyed by the connection object's id, never the segment number: a segment re-opened while its old connection is still
    # held is a second connection with a count of its own.
    _borrowed: dict[int, int] = field(default_factory=dict)
    _retired: dict[int, Any] = field(default_factory=dict)
    _use: dict[int, threading.Lock] = field(default_factory=dict)
    # A reader's per-connection helper (stage 4c: the SQLAlchemy engine over it, so its statement cache lasts), dropped with
    # the connection.
    _helpers: dict[int, Any] = field(default_factory=dict)

    @staticmethod
    def wanted(all_segments: list[Segment]) -> list[Segment]:
        """The segments that hold articles in their own file: open or closed, numbered 1 and up, newest first."""
        out = [s for s in all_segments if not s.implicit and s.seg_no >= 1 and s.state in ("open", "closed")]
        return sorted(out, key=lambda s: s.seg_no, reverse=True)

    def open_all(self, *, threads: int = OPEN_THREADS, key: str | None = None) -> None:
        """Open every wanted segment, newest first, on ``threads`` threads; returns when all have been tried."""
        try:
            if not self.segments:
                return
            with ThreadPoolExecutor(max_workers=max(1, threads), thread_name_prefix="oo-segment-open") as pool:
                for _ in pool.map(lambda s: self._open_one(s, key), self.segments):
                    pass
        finally:
            self._done.set()
        try:
            sweep_retired_copies(self)  # R1042 (row 1088): a retired copy whose replacement is open and checked goes
        except Exception as exc:  # noqa: BLE001 - tried again at the next unlock
            log_failure(_LOG, "a retired segment copy could not be removed", exc, level=logging.DEBUG)

    def _open_one(self, seg: Segment, key: str | None) -> None:
        with self._lock:
            if self._closed:
                return  # a closed set opens nothing more
        try:
            before = _name_identity(seg)
            con = open_segment(seg, key=key)
            opened_from = before if before is not None and _name_identity(seg) == before else None
        except SegmentUnavailable as exc:
            with self._lock:
                self._unavailable[seg.seg_no] = exc.reason
            bump_view()
            return
        except Exception as exc:  # noqa: BLE001 - one segment never stops the others
            log_failure(_LOG, "a corpus segment could not be opened", exc, level=logging.DEBUG)
            with self._lock:
                self._unavailable[seg.seg_no] = "unreadable"
            bump_view()
            return
        warm_up(con)
        with self._lock:
            if self._closed:
                con.close()
                return
            self._cons[seg.seg_no] = con
            if opened_from is not None:
                self._opened_from[seg.seg_no] = opened_from
            else:
                self._opened_from.pop(seg.seg_no, None)
        bump_view()  # opened late: a lower bound memoised while it was opening is not kept for the memo's whole TTL

    def connection(self, seg_no: int):
        with self._lock:
            return self._cons.get(seg_no)

    def opened_from(self, seg_no: int) -> tuple[int, int] | None:
        """R1042: the (device, inode) segment ``seg_no`` was opened and checked from, while it is open; else None."""
        with self._lock:
            return self._opened_from.get(seg_no) if seg_no in self._cons else None

    def opened(self) -> list[int]:
        """The segments open now, newest first."""
        with self._lock:
            return sorted(self._cons, reverse=True)

    @contextlib.contextmanager
    def borrow(self, seg_no: int, *, background: bool = False):
        """The connection to segment ``seg_no`` for one reader, or None when it is not open (closed, unavailable, still
        opening). Held for the block: no close, rollover or eviction closes it meanwhile, and no other reader uses it at the
        same time. ``background``: the app's own upkeep, not somebody reading (:func:`seconds_since_read`)."""
        con = None
        reading = False
        try:
            if not background:
                reading = True  # before the count: the finally gives back what may have been taken
                _reading(1)
            with self._lock:
                found = None if self._closed else self._cons.get(seg_no)
                if found is not None:
                    k = id(found)
                    self._borrowed[k] = self._borrowed.get(k, 0) + 1
                    con = found  # counted: the finally gives it back
                    use = self._use.setdefault(k, threading.Lock())
            if con is None:
                yield None
                return
            with use:
                with self._lock:
                    # Closed or evicted while this reader waited its turn: it reads nothing more from the connection.
                    gone = self._closed or id(con) in self._retired
                yield None if gone else con
        finally:
            if reading:
                _reading(-1)
            if con is not None:
                self._give_back(con)

    def still_lent(self, con: Any) -> bool:
        """False once the set closed or retired ``con``: a reader stops before its next statement, so a close never waits on
        a reader that is between statements (an interrupt stops only the one that is running)."""
        with self._lock:
            return not self._closed and id(con) not in self._retired

    def _still_held(self) -> int:
        with self._lock:
            return len(self._retired)

    def _give_back(self, con: Any) -> None:
        k = id(con)
        with self._lock:
            left = self._borrowed.get(k, 1) - 1
            if left > 0:
                self._borrowed[k] = left
                return
            self._borrowed.pop(k, None)
            retired = self._retired.pop(k, None)
            if retired is not None:
                self._use.pop(k, None)
                self._helpers.pop(k, None)
        if retired is not None:
            _close_quietly(retired)

    def _retire_or_close(self, con: Any) -> Any:
        """Under :attr:`_lock`: a connection leaving the set. Returns it when nobody holds it (the caller closes it, outside
        the lock); a held one is kept for its last reader to close."""
        k = id(con)
        if self._borrowed.get(k):
            self._retired[k] = con
            return None
        self._use.pop(k, None)
        self._helpers.pop(k, None)
        return con

    def helper(self, con: Any, make: Any) -> Any:
        """The helper kept for this borrowed connection, made by ``make()`` the first time; dropped when it closes."""
        k = id(con)
        with self._lock:
            h = self._helpers.get(k)
            if h is None:
                h = self._helpers[k] = make()
            return h

    def evict(self, seg_no: int) -> None:
        """Take segment ``seg_no`` out of the set (a rollover closed it, an erase or delete is about to touch it): closed now
        when no reader holds it, else by its last reader."""
        with self._lock:
            con = self._cons.pop(seg_no, None)
            if con is not None:
                con = self._retire_or_close(con)
        bump_view()  # R826 condition (1): an answer that read this segment is not served for the set without it
        if con is not None:
            _close_quietly(con)

    def status(self) -> dict:
        """``total`` M, ``opened`` N, ``opening`` (still trying), and each unavailable segment with its reason code. Numbers
        only, never a path."""
        with self._lock:
            return {
                "total": len(self.segments),
                "opened": len(self._cons),
                "opening": not self._done.is_set(),
                "unavailable": [
                    {"segment": n, "reason": self._unavailable[n]} for n in sorted(self._unavailable)
                ],
            }

    def close(self, *, wait: float = CLOSE_WAIT_S) -> int:
        """Close every connection. One a reader holds is interrupted (its statement stops at once) and closed by that reader
        as it gives it back; this waits up to ``wait`` seconds for that, so a lock, an erase or a restore does not run while
        a search still holds a segment open. Returns how many were still held when the wait ended (0 normally)."""
        with self._lock:
            self._closed = True
            now: list[Any] = []
            for con in self._cons.values():  # the guard-clause form: an interrupt cannot land on a back-edge outside the lock
                free = self._retire_or_close(con)
                if free is None:
                    continue
                now.append(free)
            self._cons = {}
            held = list(self._retired.values())
        for con in now:
            _close_quietly(con)
        for con in held:
            _interrupt_quietly(con)
        deadline = time.monotonic() + max(0.0, wait)
        while self._still_held() and time.monotonic() < deadline:
            time.sleep(0.01)
        left = self._still_held()
        if left:
            _LOG.warning("%d corpus segment connection(s) still held by a reader after the close", left)
        return left


#: The read the opener makes on each segment it opened (R826 stage 4c), so the first search after an unlock does not pay
#: for the index's first pages: a search for a term no article holds (it reads the index's structure record and the top of
#: its term tree, then finds nothing) and the highest article id (the top of the id tree). Reads only; ``OO_SEGMENT_WARMUP=0``
#: turns it off (the measurement in the stage's pull request compares the two).
_WARM_UP = (
    "SELECT rowid FROM article_fts WHERE article_fts MATCH '\"oowarmupnoterm\"' LIMIT 1",
    "SELECT max(id) FROM articles",
)


def warm_up(con: Any) -> None:
    if os.environ.get("OO_SEGMENT_WARMUP", "1").strip() == "0":
        return
    try:
        for sql in _WARM_UP:
            con.execute(sql).fetchall()
    except Exception as exc:  # noqa: BLE001 - a warm-up that fails changes nothing: the search reads the pages itself
        log_failure(_LOG, "a corpus segment was not warmed up", exc, level=logging.DEBUG)


def _close_quietly(con: Any) -> None:
    try:
        con.close()
    except Exception as exc:  # noqa: BLE001 - closing is best effort
        log_failure(_LOG, "a corpus segment did not close cleanly", exc, level=logging.DEBUG)


def _interrupt_quietly(con: Any) -> None:
    try:
        con.interrupt()
    except Exception as exc:  # noqa: BLE001 - an interrupt is best effort: the reader still closes it as it gives it back
        log_failure(_LOG, "a held corpus segment could not be interrupted", exc, level=logging.DEBUG)


#: When a reader last asked for a part (``time.monotonic``); 0 before the first. The join of parts waits while they are read.
_READ_AT: list[float] = [0.0]
_READING = [0]
_READING_LOCK = threading.Lock()


def _reading(change: int) -> None:
    with _READING_LOCK:
        _READING[0] = max(0, _READING[0] + change)
        _READ_AT[0] = time.monotonic()


def reading() -> bool:
    """Whether a reader holds a library part in this process now."""
    with _READING_LOCK:
        return _READING[0] > 0


def seconds_since_read() -> float:
    """Seconds since a reader (a search, a count, a page) last held a library part in this process; 0 while one does."""
    with _READING_LOCK:
        if _READING[0]:
            return 0.0
        return time.monotonic() - _READ_AT[0] if _READ_AT[0] else float("inf")


_CURRENT: SegmentSet | None = None
_CURRENT_LOCK = threading.Lock()
#: Bumped by every :func:`close_all` (each disposal: lock, erase, restore): a set built from a registry read that a disposal
#: overtook is closed, never installed.
_EPOCH = 0
#: R826 condition (1) (docket row 409, Plan's condition from #2514's Opus read): bumped whenever what this process can read
#: of the segment files may have changed: a set installed, replaced or closed, a segment that could not be opened, one taken
#: out of the set, one that opened late, a read that failed in one during a search fan-out. Every payload cached over every corpus file carries it in its key
#: (``src.api.insights._segment_key``), so an exact answer computed before a segment became unreadable is never served after.
#: A key, not a clear: a store racing the bump lands under the old key and is never read again. Any later path that changes
#: which segments are readable here (the write wiring's rollover, a new file added to a live set) calls :func:`bump_view`.
_VIEW = 0
_VIEW_LOCK = threading.Lock()
#: What the last registry read here found: segment files registered (True) or none (False). Only a registry read changes
#: it, so while a set is closed and not yet opened again (a lock, a restore or encrypt, the reopen after them) "no set
#: open" is never read as "a corpus without segments".
_LAST_HAD_SEGMENTS = False
#: True when the last start could not read the registry: health then says so, never "no segments".
_REGISTRY_UNREAD = False
#: Docket row 721: True once a registry read here has completed (whatever it found). Until then :data:`_LAST_HAD_SEGMENTS`
#: is no answer: a process that has not read the registry yet does not know whether segments exist, so the exactness flag
#: (``corpus_files.segments_closed_with_files``) looks in the corpus folder instead. Never set back: a failed read or a
#: close leaves what the last completed read found.
_REGISTRY_EVER_READ = False

#: What the status says when the registry could not be read: the number of segments is unknown, never 0 (R775).
REGISTRY_UNREADABLE: dict[str, Any] = {"total": None, "opened": None, "opening": False, "unavailable": [], "registry": "unreadable"}


#: Row 1084 (Plan, item 6): the start (the sweeps, then the registry read) runs off the unlock request, in its own thread.
#: Until it ends no reader lists the parts (:func:`segments_closed` is True, the status says "starting") and no import writes
#: a new part (:func:`wait_started`). A count, since a second init can start one while the first still runs.
_STARTS = 0
_STARTS_LOCK = threading.RLock()
_STARTS_DONE = threading.Condition(_STARTS_LOCK)  # entered through _STARTS_LOCK only (R144)

#: What the status says while the start runs: the number of parts is not known yet, never 0.
STARTING_STATUS: dict[str, Any] = {"total": None, "opened": None, "opening": True, "unavailable": [], "registry": "starting"}


#: How long file work (backup, restore, encrypt) waits for a running start before it is refused.
FILE_WORK_START_WAIT_S = 120.0


def starting() -> bool:
    """True while a start (sweeps and registry read) is running here."""
    with _STARTS_LOCK:
        return _STARTS > 0


def files_in_use() -> bool:
    """True while a start or a sweep works on the part files here: it may be overwriting an old copy for minutes, and file work
    would wait for it with the app's write gate held."""
    return starting() or _REWRITE_SWEEP_LOCK.locked()


def wait_opened(timeout: float) -> None:
    """Wait at most ``timeout`` seconds for the start and for the parts it opens, so that a list of the parts made now (a
    backup's) does not call one that is a moment from open "not open". Returns either way."""
    until = time.monotonic() + timeout
    if wait_started(timeout):
        cur = current_set()
        if cur is not None:
            cur._done.wait(max(0.0, until - time.monotonic()))


def wait_started(timeout: float | None = None) -> bool:
    """Wait until no start is running; False if one still runs after ``timeout`` seconds. Never waits inside a start's own
    thread (a disposal or file work it reaches would otherwise wait on itself)."""
    if getattr(_IN_START, "on", False):
        return True
    from src.utils.interrupts import wait

    deadline = None if timeout is None else time.monotonic() + float(timeout)
    with _STARTS_LOCK:
        while True:  # the guard-clause form (R161)
            if _STARTS == 0:
                return True
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                return False
            wait(_STARTS_DONE, _STARTS_LOCK, left)


def start_in_background(shared_con_factory: Any = None) -> None:
    """:func:`start_background_open` in its own thread (row 1084), so the unlock request never waits on a sweep. Marked as
    started BEFORE this returns, so a reader or an import that comes after the unlock already sees the start running."""
    announce_start()
    try:
        threading.Thread(target=_run_start, args=(shared_con_factory,), name="oo-segment-start", daemon=True).start()
    except BaseException:
        _start_ended()
        raise


def announce_start() -> None:
    """Count a start before it runs: from here on everyone who waits for the parts waits for it. The caller ends it with
    :func:`run_announced_start`, whatever happens."""
    global _STARTS
    with _STARTS_LOCK:
        _STARTS += 1


def run_announced_start() -> None:
    """Run, on this thread, the start :func:`announce_start` counted."""
    before = getattr(_IN_START, "on", False)
    try:
        _run_start(None)
    finally:
        _IN_START.on = before


_IN_START = threading.local()


def _run_start(shared_con_factory: Any) -> None:
    _IN_START.on = True
    try:
        start_background_open(shared_con_factory)
    except Exception as exc:  # noqa: BLE001 - a start that fails opens nothing; the next unlock starts again
        log_failure(_LOG, "the library parts could not be opened", exc, level=logging.DEBUG)
    finally:
        _start_ended()


def _start_ended() -> None:
    global _STARTS
    with _STARTS_LOCK:
        _STARTS -= 1
        _STARTS_DONE.notify_all()


def bump_view() -> None:
    """Say that what this process can read of the segment files may have changed (:data:`_VIEW`)."""
    global _VIEW
    with _VIEW_LOCK:
        _VIEW += 1


def view() -> int:
    """The current :data:`_VIEW`: equal at two reads only if no segment became unreadable and no set changed between them."""
    with _VIEW_LOCK:
        return _VIEW


def segments_closed() -> bool:
    """True when segment files may exist but no set is open here: the registry could not be read, the files are held
    (:func:`exclusive_files`), or the last registry read found segments and no set is open now (closed by a lock, a
    restore or encrypt, and not yet opened again). A cache key then says so (R826 condition (1)), so an answer stored for a
    corpus without segments is never served in that window."""
    if starting():
        return True  # row 1084: the start's sweeps have not ended, so no set is listed yet
    with _CURRENT_LOCK:
        if _CURRENT is not None:
            return False
        closed = _REGISTRY_UNREAD or _LAST_HAD_SEGMENTS
    return closed or _FILES_LOCK.locked()


def segment_files_present() -> bool:
    """Row 409: is a ``seg-<n>.db`` file in the corpus folder? One directory listing, never memoised (a restore or an erase
    changes these files). No folder: False (no segment file was ever made here). A folder that cannot be listed: True
    (segments may be there, so a read without them is never called exact)."""
    try:
        with os.scandir(corpus_folder()) as it:
            return any(SEGMENT_NAME_RE.match(e.name) for e in it)
    except FileNotFoundError:
        return False
    except OSError:
        return True


def segment_file_numbers() -> frozenset[int] | None:
    """The part numbers of the ``seg-<n>.db`` files in the corpus folder, from one directory listing, never memoised. No
    folder: empty. A folder that cannot be listed: None (the caller fails closed)."""
    try:
        with os.scandir(corpus_folder()) as it:
            return frozenset(int(m.group(1)) for e in it if (m := SEGMENT_NAME_RE.match(e.name)))
    except FileNotFoundError:
        return frozenset()
    except OSError:
        return None


def current_set() -> SegmentSet | None:
    """The live set, or None (no segment registered, nothing started, the registry unread, or a start still running)."""
    if starting():
        return None  # row 1084: never a set the start's sweeps have not finished with
    with _CURRENT_LOCK:
        return _CURRENT


def current_status() -> dict:
    """The live set's :meth:`SegmentSet.status`; :data:`REGISTRY_UNREADABLE` when the last start could not read the
    registry; an empty set's (``total`` 0) when none is registered or nothing was started."""
    if _FILES_LOCK.locked():
        return dict(FILES_BUSY_STATUS)
    if starting():
        return dict(STARTING_STATUS)
    with _CURRENT_LOCK:
        cur, unread = _CURRENT, _REGISTRY_UNREAD
    if cur is None:
        return dict(REGISTRY_UNREADABLE) if unread else {"total": 0, "opened": 0, "opening": False, "unavailable": []}
    return cur.status()


def start_background_open(shared_con_factory: Any = None) -> SegmentSet | None:
    """Read the registry from the shared file and open its segments in a background thread, replacing (and closing) any
    set opened before. With no segment file registered (every corpus today) nothing starts and None is returned.
    ``shared_con_factory`` returns a DB-API connection to the shared file (default: one from the app's pool)."""
    global _CURRENT, _REGISTRY_UNREAD, _LAST_HAD_SEGMENTS, _REGISTRY_EVER_READ
    if shared_con_factory is None and not _shared_is_sqlite():
        return None  # segments are SQLite files beside a SQLite corpus; another backend has none
    if _FILES_LOCK.locked():
        return None  # R871: the files are being backed up, restored or encrypted; the holder reopens them when it is done
    try:
        sweep_recovery_leftovers()  # R854 (5): a copy a crash left is removed, never used; makes nothing when none is there
    except Exception as exc:  # noqa: BLE001 - a leftover that cannot be removed now is tried again at the next unlock
        log_failure(_LOG, "the corpus recovery folder could not be swept", exc, level=logging.DEBUG)
    try:
        recover_interrupted_encrypt()  # R872 step 2: a part an encrypt left with no file at its name gets its plaintext back
    except Exception as exc:  # noqa: BLE001 - tried again at the next unlock; the part reads "missing" meanwhile
        log_failure(_LOG, "an interrupted encrypt of a library part could not be rolled back", exc, level=logging.DEBUG)
    try:
        sweep_rewrite_leftovers()  # R871: a rewrite a crash interrupted, removed while the segment's own file is in place
    except Exception as exc:  # noqa: BLE001 - tried again at the next unlock
        log_failure(_LOG, "an interrupted segment rewrite could not be removed", exc, level=logging.DEBUG)
    with _CURRENT_LOCK:
        epoch = _EPOCH
    try:
        con = shared_con_factory() if shared_con_factory is not None else _shared_read_only()
        try:
            _settle_part_merge(con)  # row 1105 B: a join of two parts a crash interrupted is undone or finished first
            rows = registry(con)
            segs = SegmentSet.wanted(rows)
        finally:
            con.close()
        try:
            sweep_abandoned_loads(rows=rows)  # R1040 (row 1087): a load that never finished leaves no file behind
        except Exception as exc:  # noqa: BLE001 - tried again at the next unlock
            log_failure(_LOG, "an abandoned segment load could not be removed", exc, level=logging.DEBUG)
    except Exception as exc:  # noqa: BLE001 - an unreadable registry opens nothing, and the status says it was not read
        log_failure(_LOG, "the corpus segment registry could not be read", exc, level=logging.DEBUG)
        with _CURRENT_LOCK:
            if epoch == _EPOCH:
                old, _CURRENT, _REGISTRY_UNREAD = _CURRENT, None, True
            else:
                old = None
        bump_view()
        if old is not None:
            old.close()
        return None
    new = SegmentSet(segments=segs) if segs else None
    with _CURRENT_LOCK:
        if epoch != _EPOCH:
            # A disposal ran while the registry was read: that registry may be the old store's, and the key may be gone.
            return None
        old, _CURRENT, _REGISTRY_UNREAD = _CURRENT, new, False
        _LAST_HAD_SEGMENTS = new is not None
        _REGISTRY_EVER_READ = True
    bump_view()
    if old is not None:
        old.close()
    if new is None:
        return None
    threading.Thread(target=new.open_all, name="oo-segment-opener", daemon=True).start()
    return new


def _settle_part_merge(con: Any) -> None:
    """``segment_merge.settle`` on the start's own connection to the shared file, before the registry is read (row 1105 B):
    one small read when no join was interrupted. Never raises: what could not be settled is tried at the next start, and the
    part it left reads unavailable meanwhile."""
    from src.database.segment_merge import settle

    try:
        raw: Any = con._raw.driver_connection if isinstance(con, _PooledShared) else con
        before = raw.isolation_level
        raw.isolation_level = None  # settle writes its own short transactions
        try:
            undone = settle(raw) == "rolled_back"
        finally:
            raw.isolation_level = before
        if undone:
            sweep_rewrite_leftovers()  # the new file, back under its working name after this start's sweep of them
    except Exception as exc:  # noqa: BLE001
        log_failure(_LOG, "an interrupted join of library parts could not be settled", exc, level=logging.WARNING)


def close_all() -> None:
    """Close the live set (lock, erase, shutdown)."""
    global _CURRENT, _EPOCH, _REGISTRY_UNREAD
    with _CURRENT_LOCK:
        old, _CURRENT, _REGISTRY_UNREAD = _CURRENT, None, False
        _EPOCH += 1
    bump_view()
    with _RECOVERY_LOCK:
        _FAILED_RECOVERIES.clear()
    if old is not None:
        old.close()


# --- R871 (stages 7 and 8): the segment files worked on as files -----------------------------------------------------

#: R872 (amended): the ONLY names besides ``seg-<n>.db`` (and its ``-wal``/``-shm``/``-journal``) and the R854 ``recovery``
#: folder that the corpus folder ever holds, defined here once and imported by the erase, the uninstall, the recovery and the
#: backup. A rewrite in progress (``.rw-``, with the journal SQLite keeps beside it while the copy is written) is a segment's
#: whole content under the corpus key or under the key it is being moved to; a retired file (``.old-``) is the segment as it
#: was before an encrypt, so possibly PLAINTEXT, which the erase overwrites in full and words "overwritten" (R815).
REWRITE_RE = re.compile(r"\A(seg-[1-9][0-9]{0,3}\.db)\.rw-[0-9a-f]{16}(-journal)?\Z")
RETIRED_RE = re.compile(r"\A(seg-[1-9][0-9]{0,3}\.db)\.old-[0-9a-f]{16}\Z")
LEFTOVER_PATTERNS: tuple[re.Pattern[str], ...] = (REWRITE_RE, RETIRED_RE)

#: R871: :func:`frozen_files` against :func:`write_section`. A write section runs only while no freeze is held, and a
#: freeze is held only once no write section runs (a reader-writer gate whose exclusive side is the backup's read).
#: Entered as the plain lock, never ``with`` the Condition (R144: a signal inside ``Condition.__enter__`` can leave it held).
_FROZEN_LOCK = threading.RLock()
_FROZEN_COND = threading.Condition(_FROZEN_LOCK)
_FROZEN_BY: list[int] = []
_ACTIVE_WRITES = 0
_IN_SECTION = threading.local()


class FilesFrozen(SegmentError):
    """A segment write that may not wait (it runs under ``segment_write``'s registry lock) met a backup's freeze."""


class FreezeTimedOut(SegmentError):
    """Row 576: :func:`frozen_files` waited its whole bound for the segment writes already running and was not taken.

    The freeze is given up (writes go on) and nothing is held. A backup that meets this says it could not freeze the parts
    of its corpus and stops or leaves them out, said as such (R873: complete, or says it is not); it never waits on."""


#: Row 576: how long :func:`frozen_files` waits for the segment writes already running. A backup takes the freeze while it
#: holds the app's write gate, so a write section that is itself waiting for that gate would otherwise keep it forever.
FREEZE_WAIT_S = 60.0

#: Row 579: how long a write section waits for a backup's freeze when its thread holds the app's write gate (a segment
#: writer's transaction, a source delete's step). Every other write in the app queues behind that gate, and a backup copies
#: whole segment files while it holds the freeze, so past this the write is refused (:class:`FilesFrozen`, "nothing was
#: written") and the gate is let go. A write section whose thread does not hold the gate waits until the freeze ends.
GATE_HOLDER_WAIT_S = 2.0


def _holds_write_gate() -> bool:
    """Whether this thread holds the app's write gate. Unknown counts as held, so the wait stays bounded."""
    try:
        from src.database.writer import gate_enabled, write_gate

        return gate_enabled() and write_gate.held_by_current_thread()
    except Exception:  # noqa: BLE001 - never a reason to wait without a bound
        return True


@contextlib.contextmanager
def write_section(*, wait: bool = True):
    """R871: every write to a segment file runs inside this (a writer's or a bulk load's transaction, a seal, a create, a
    delete's step, a journal rollback, a rewrite and a replace). Refused unless :data:`SEGMENT_WRITES_ENABLED`; waits while a
    backup holds :func:`frozen_files`. Reentrant on one thread.

    Row 579: a thread that holds the app's write gate waits at most :data:`GATE_HOLDER_WAIT_S` for a freeze to end, then
    :class:`FilesFrozen` is raised and nothing was written, so a backup's copy never holds every writer of the app behind it.

    ``wait=False`` for a write made under ``segment_write``'s registry lock (a create, a rollback inside a writer's open):
    it raises :class:`FilesFrozen` instead of waiting, since a seal finishing inside its own section may need that lock
    (the lock order is: a write section never waits while the registry lock is held)."""
    global _ACTIVE_WRITES
    depth = getattr(_IN_SECTION, "depth", 0)
    counted = False
    try:
        require_writes()
        if depth == 0:
            bounded = _holds_write_gate()  # read before the freeze lock: the gate's own lock is never taken inside it
            deadline = time.monotonic() + GATE_HOLDER_WAIT_S
            with _FROZEN_LOCK:
                while True:  # the guard-clause form: the back-edge stays inside the lock's cleanup (R161)
                    if not _FROZEN_BY:
                        break
                    if not wait:
                        raise FilesFrozen("the segment files are held for a backup; nothing was written")
                    left = deadline - time.monotonic()
                    if bounded and left <= 0:
                        raise FilesFrozen("the segment files are held for a backup and this write holds the app's write "
                                          "gate; nothing was written")
                    _FROZEN_COND.wait(left if bounded else None)
                _ACTIVE_WRITES += 1
                counted = True
        _IN_SECTION.depth = depth + 1
        yield
    finally:
        _IN_SECTION.depth = depth
        if counted:
            with _FROZEN_LOCK:
                _ACTIVE_WRITES -= 1
                _FROZEN_COND.notify_all()


@contextlib.contextmanager
def frozen_files(*, timeout: float | None = None):
    """R871 (stage 7): no segment file of this process changes while this is held. It is taken once every running
    :func:`write_section` has finished, and every new one waits until it is released (writer and bulk-load transactions, a
    seal, a create, a delete's step, a rewrite and a replace); a hot journal is not rolled back ("files_busy"). Readers keep
    their connections, so search goes on. A backup holds it inside the app's write gate, so each registered file it reads is
    a complete committed image. The holder must not write a segment or take ``segment_write``'s registry lock (a writer
    waiting here may hold it). Holds from several threads count.

    Row 576: the wait for running writes is bounded by ``timeout`` seconds (:data:`FREEZE_WAIT_S` when None); past it the
    freeze is given up (new writes go on unless another freeze is held), and :class:`FreezeTimedOut` is raised, so a caller
    holding a gate never hangs."""
    me = threading.get_ident()
    added = False
    try:
        limit = FREEZE_WAIT_S if timeout is None else float(timeout)
        if not 0 <= limit <= threading.TIMEOUT_MAX:  # also refuses NaN and infinity, which Condition.wait cannot take
            raise ValueError(f"the freeze's wait must be a finite number of seconds, not {timeout!r}")
        if getattr(_IN_SECTION, "depth", 0):
            raise SegmentError("a segment write is running on this thread; the files cannot be frozen inside it")
        deadline = time.monotonic() + limit
        with _FROZEN_LOCK:
            _FROZEN_BY.append(me)
            added = True
            while True:  # the guard-clause form (R161)
                if not _ACTIVE_WRITES:
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    raise FreezeTimedOut(
                        f"segment writes still running after {limit:g} s; the segment files could not be frozen"
                    )
                _FROZEN_COND.wait(left)
        yield
    finally:
        if added:
            with _FROZEN_LOCK:
                _FROZEN_BY.remove(me)
                _FROZEN_COND.notify_all()


#: Held by the unlock's sweep of interrupted rewrites, and by :func:`exclusive_files` for its whole hold (after the files
#: lock), so a sweep never runs beside a rewrite; readers never wait on it.
_REWRITE_SWEEP_LOCK = threading.Lock()

#: Held while the segment files are worked on as files (a restore, an encrypt or decrypt).
_FILES_LOCK = threading.Lock()
_FILES_OWNER: int | None = None

#: What the status says while :func:`exclusive_files` is held: how many segments are open is not known (R775), never 0.
FILES_BUSY_STATUS: dict[str, Any] = {"total": None, "opened": None, "opening": False, "unavailable": [], "paused": "file_work"}


def _refuse_while_busy(seg: Segment) -> None:
    if _FILES_LOCK.locked() and threading.get_ident() != _FILES_OWNER:
        raise SegmentUnavailable(seg.seg_no, "files_busy")


def _require_exclusive() -> None:
    if not (_FILES_LOCK.locked() and threading.get_ident() == _FILES_OWNER):
        raise SegmentError("the segment files are worked on only inside exclusive_files()")


@contextlib.contextmanager
def exclusive_files(*, reopen: bool = True):
    """R871: the segment files, held for this thread alone while they are worked on as files. Every segment connection of
    this process is closed (:func:`close_all`, which interrupts readers and waits for them), no new one opens on another
    thread ("files_busy"), the background opener does not start, and the status says "paused for file work". On leaving,
    the opener starts again in the background unless ``reopen`` is False. Refused, never waited for, while another thread
    holds it. Within this process only: another process is kept out by the corpus lease, which the caller holds."""
    global _FILES_OWNER
    taken = swept = False
    # Row 1084: the start's sweeps (encrypt recovery among them) run after the unlock returns; file work waits for them, so
    # the two never rename the same file. Refused, as for any other holder, when they have not ended in time.
    if not wait_started(FILE_WORK_START_WAIT_S):
        raise SegmentError("the library parts are still being opened; try again in a moment")
    try:
        taken = _FILES_LOCK.acquire(blocking=False)
        if not taken:
            raise SegmentError("another operation is working on the segment files")
        _FILES_OWNER = threading.get_ident()
        # A start launched between the wait above and the lock may be sweeping: it is let finish (any start launched from
        # here on sees the lock and returns at once), so no sweep renames a file the holder works on.
        if not wait_started(FILE_WORK_START_WAIT_S):
            raise SegmentError("the library parts are still being opened; try again in a moment")
        swept = _REWRITE_SWEEP_LOCK.acquire()  # a sweep already walking finishes first (it never blocks)
        close_all()
        yield
    finally:
        if swept:
            _REWRITE_SWEEP_LOCK.release()
        if taken:
            _FILES_OWNER = None
            _FILES_LOCK.release()
            if reopen:
                try:
                    start_background_open()
                except Exception as exc:  # noqa: BLE001 - the next unlock opens them; the status says what it found
                    log_failure(_LOG, "the corpus segments could not be reopened", exc, level=logging.DEBUG)


@dataclass(frozen=True)
class Rewritten:
    """A segment's whole content in a new file beside it, checked (:func:`rewrite_segment`), not yet in its place."""

    seg: Segment
    path: Path  # corpus/seg-<n>.db.rw-<16 hex>
    ident: tuple[int, int]  # the new file's (device, inode)
    encrypted: bool
    source_ident: tuple[int, int]  # the (device, inode) of the segment file the copy was read from
    source_encrypted: bool = True  # False: the source is plaintext, so it is only ever retired, never replaced over


def _table_counts(con: Any) -> dict[str, int]:
    """Rows in every table of the file that is not virtual and not SQLite's own (the search indexes' shadow tables count)."""
    rows = con.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
        "AND coalesce(sql, '') NOT LIKE 'CREATE VIRTUAL%' ORDER BY name"
    ).fetchall()
    out = {}
    for (name,) in rows:
        quoted = '"' + str(name).replace('"', '""') + '"'
        out[str(name)] = int(con.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0])  # noqa: S608  # nosec B608 # a table name the file holds, quoted
    return out


def _folder_fd(folder: Path) -> int | None:
    if not (os.rename in os.supports_dir_fd and os.lstat in os.supports_dir_fd and hasattr(os, "O_DIRECTORY")):
        return None
    return os.open(folder, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))


def _plain_at(name: str, dfd: int | None, folder: Path) -> tuple[int, int] | None:
    """(device, inode) of the regular, single-named file at ``name`` in the corpus folder (through its descriptor where
    there is one), else None."""
    try:
        st = os.lstat(name, dir_fd=dfd) if dfd is not None else os.lstat(folder / name)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None
    return (st.st_dev, st.st_ino)


def _take_rewrite_name(seg: Segment) -> tuple[Path, tuple[int, int]]:
    """A new, empty ``seg-<n>.db.rw-<16 hex>`` in the corpus folder, made O_EXCL|O_NOFOLLOW at 0600; its (device, inode)."""
    import secrets

    from src.paths import refuse_if_erased

    folder = corpus_folder()
    refuse_if_erased(folder)
    st = os.lstat(folder)
    if not stat.S_ISDIR(st.st_mode):
        raise SegmentError("the corpus folder is not a folder")
    name = f"{seg.file_name}.rw-{secrets.token_hex(8)}"
    assert REWRITE_RE.match(name), name
    path = folder / name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        made = os.fstat(fd)
    finally:
        os.close(fd)
    return path, (made.st_dev, made.st_ino)


def _sqlcipher_host(seg: Segment, path: Path, before: tuple[int, int]) -> Any:
    """The plaintext segment ``before`` names, opened read-only through the encrypting driver (keyless), so it can export
    into an encrypted file; checked again (same file, rollback-journal mode, plaintext header, schema, identity)."""
    con = _checked_connect(seg, path, None, False, read_only=True, sqlcipher_host=True)
    try:
        if _identity_of_name(path) != before:
            raise SegmentUnavailable(seg.seg_no, "changed_while_opening")
        header = _header_of(path, before)
        if header is None or _header_encrypted(header) is not False:
            raise SegmentUnavailable(seg.seg_no, "encryption_differs")
        mode = con.execute("PRAGMA journal_mode").fetchone()
        if mode is None or str(mode[0]).lower() != "delete":
            raise SegmentUnavailable(seg.seg_no, "not_a_segment_file")
        harden(con, closed=True)
        if not check_schema(con) or segment_identity(con) != (seg.seg_no, seg.id_lo, seg.id_hi):
            raise SegmentUnavailable(seg.seg_no, "schema")
    except BaseException:
        con.close()
        raise
    return con


def rewrite_segment(
    seg: Segment, *, key_from: str | None = None, key_to: str | None, plaintext_pin: tuple[int, int] | None = None
) -> Rewritten:
    """R871: the whole content of registered segment ``seg`` copied into a NEW file beside it, under ``key_to`` (None: a
    plaintext copy, for a decrypt). Only inside :func:`exclusive_files`, and refused unless :data:`SEGMENT_WRITES_ENABLED`.

    The source is opened with every reader check (:func:`open_segment`, ``key_from``; ``plaintext_pin`` for a plaintext file
    beside an encrypted corpus, stage 8's resume). The copy is ``sqlcipher_export`` from that checked connection into
    ``seg-<n>.db.rw-<16 hex>``, made by this call O_EXCL|O_NOFOLLOW at 0600 (an encrypted copy gets SQLCipher's fresh random
    salt and the segment page size); temporary storage is memory only on both sides (R825). Before it is returned the copy
    is read back under ``key_to`` and must show: the expected encryption, rollback-journal mode, the exact schema, the same
    identity and counters, ``quick_check`` ok and the same row count in every table. The source file is never written. Any
    failure overwrites the new file in full and removes it (only while its name still leads to it: a decrypt's copy is
    plaintext), and raises. The caller puts it in place with :func:`replace_segment`."""

    _require_exclusive()
    if seg.implicit or seg.file_name is None or SEGMENT_NAME_RE.match(seg.file_name) is None:
        raise SegmentError("only a registered segment file is rewritten")
    with write_section():
        return _rewrite(seg, key_from, key_to, plaintext_pin)


def _rewrite(seg: Segment, key_from: str | None, key_to: str | None, plaintext_pin: tuple[int, int] | None) -> Rewritten:
    from src.database.connect import _export, _is_sqlcipher_conn, sqlite_opening

    assert seg.file_name is not None
    src, before = _open_with_identity(seg, key=key_from, plaintext_pin=plaintext_pin)
    path = corpus_folder() / seg.file_name
    try:
        # ``before`` is the file every check ran on: a file renamed in at the name since is never read or put in place.
        if _identity_of_name(path) != before:
            raise SegmentUnavailable(seg.seg_no, "changed_while_opening")
        source_encrypted = _is_sqlcipher_conn(src)
        if not source_encrypted:
            if key_to is None:
                raise SegmentError("a plaintext segment is not rewritten as plaintext")
            src.close()
            src = _sqlcipher_host(seg, path, before)
        counts = _table_counts(src)
        ident0, counters0 = segment_identity(src), segment_counters(src)
        dest, dest_ident = _take_rewrite_name(seg)
        folder = dest.parent
        try:
            if _identity_of_name(dest) != dest_ident:
                raise SegmentError("the rewrite's name led to another file; nothing was written")
            with sqlite_opening():  # R789: an ATTACH opens a file the audit hook does not see
                src.execute("ATTACH DATABASE ? AS rw KEY ?", (str(dest), key_to if key_to is not None else ""))
            try:
                if key_to is not None:
                    src.execute(f"PRAGMA rw.cipher_page_size = {int(SEGMENT_PAGE_SIZE)}")
                src.execute("PRAGMA rw.journal_mode = DELETE")
                _export(src, "rw")
                if key_to is None:
                    # SQLCipher's SQLite writes sqlite_stat4, which the standard driver that reads a plaintext segment does
                    # not know (its schema check would refuse the copy). Statistics are advisory: dropped, never needed.
                    for stat_table in ("sqlite_stat4", "sqlite_stat3"):
                        src.execute(f"DROP TABLE IF EXISTS rw.{stat_table}")
            finally:
                src.execute("DETACH DATABASE rw")
            if _identity_of_name(path) != before or _identity_of_name(dest) != dest_ident:
                raise SegmentError("a segment file or its rewrite changed during the copy; the rewrite was removed")
            _verify_rewrite(seg, dest, dest_ident, key_to, counts, ident0, counters0)
        except BaseException:
            if not _discard_rewrite(folder, dest.name, dest_ident):
                _LOG.warning("a failed segment rewrite could not be removed; it is removed at the next unlock")
            raise
    finally:
        src.close()
    return Rewritten(
        seg=seg, path=dest, ident=dest_ident, encrypted=key_to is not None, source_ident=before, source_encrypted=source_encrypted
    )


def _overwrite_whole(name: str, dfd: int | None, folder: Path, ident: tuple[int, int] | None) -> bool:
    """Overwrite the regular single-named file at ``name`` in full with zeros and sync it, only while it is the file
    ``ident`` names (any file, when None). False when it is not, or not there."""
    # O_NONBLOCK: a FIFO swapped in at the name never blocks the open (it is then refused below as not a regular file).
    flags = (
        os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(name, flags, dir_fd=dfd) if dfd is not None else os.open(folder / name, flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or (ident is not None and (st.st_dev, st.st_ino) != ident):
            return False
        zero = bytes(_COPY_CHUNK)
        done = 0
        while True:  # the guard-clause form (R161)
            if done >= st.st_size:
                break
            done += os.write(fd, zero[: min(_COPY_CHUNK, st.st_size - done)])
        os.fsync(fd)
        drive_flush(fd)  # row 1074: on macOS, the drive's own cache too
        return True
    finally:
        os.close(fd)


def _discard_rewrite(folder: Path, name: str, ident: tuple[int, int] | None, dfd: int | None = None) -> bool:
    """A rewrite that will not be used: it and its ``-journal`` overwritten in full (either may hold plaintext pages, a
    decrypt's or an encrypt's source) and removed, each only while its name leads to a regular single-named file (the
    rewrite itself only while it is the file ``ident`` names). True when the rewrite's name is empty after."""
    own = dfd is None
    if own:
        try:
            dfd = _folder_fd(folder)
        except OSError:
            return False
    try:
        removed = True
        if _plain_at(name, dfd, folder) is not None:
            removed = _overwrite_whole(name, dfd, folder, ident)
            if removed:
                with contextlib.suppress(OSError):
                    os.unlink(name, dir_fd=dfd) if dfd is not None else os.unlink(folder / name)
            removed = removed and not os.path.lexists(folder / name)
        elif os.path.lexists(folder / name):
            return False
        journal = name + "-journal"
        if _plain_at(journal, dfd, folder) is not None and _overwrite_whole(journal, dfd, folder, None):
            with contextlib.suppress(OSError):
                os.unlink(journal, dir_fd=dfd) if dfd is not None else os.unlink(folder / journal)
        return removed
    finally:
        if own and dfd is not None:
            os.close(dfd)


def open_staged_segment(path: Path | str, identity: tuple[int, int, int], *, key: str | None, encrypted: bool):
    """R871 (stage 7): a segment file OUTSIDE the corpus folder (a restore's staging), opened read-only with the reader's
    checks, against the identity ``(seg_no, id_lo, id_hi)`` a backup's manifest names rather than a registry row: a
    regular single-named file in a real folder, plain sidecars, its header's encryption read through the handle equal to
    ``encrypted``, the keyed open, then the same file still, rollback-journal mode, the driver ``encrypted`` asks for, the
    hardening, the exact schema and that identity. Returns the connection (the caller closes it) or raises
    :class:`SegmentUnavailable`."""
    from src.database.connect import _is_sqlcipher_conn

    p = Path(path)
    seg_no, id_lo, id_hi = identity
    seg = Segment(seg_no=int(seg_no), file_name=None, state="closed", id_lo=int(id_lo), id_hi=id_hi)

    def plain_file() -> tuple[int, int] | None:
        try:
            fst = os.lstat(p.parent)
            st = os.lstat(p)
        except OSError:
            return None
        if not stat.S_ISDIR(fst.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return None
        return (st.st_dev, st.st_ino)

    before = plain_file()
    if before is None or not _sidecars_are_plain(p):
        raise SegmentUnavailable(seg.seg_no, "not_a_segment_file")
    header = _header_of(p, before)
    if header is None:
        raise SegmentUnavailable(seg.seg_no, "changed_while_opening")
    on_disk = _header_encrypted(header)
    if on_disk is None:
        raise SegmentUnavailable(seg.seg_no, "not_a_segment_file")
    if on_disk != bool(encrypted):
        raise SegmentUnavailable(seg.seg_no, "encryption_differs")
    absent_before = _absent_sidecars(p)
    con = _checked_connect(seg, p, key, bool(encrypted), read_only=True)
    try:
        if plain_file() != before:
            raise SegmentUnavailable(seg.seg_no, "changed_while_opening")
        mode = con.execute("PRAGMA journal_mode").fetchone()
        if mode is None or str(mode[0]).lower() != "delete":
            raise SegmentUnavailable(seg.seg_no, "not_a_segment_file")
        if _is_sqlcipher_conn(con) != bool(encrypted):
            raise SegmentUnavailable(seg.seg_no, "encryption_differs")
        harden(con, closed=True)
        if not check_schema(con):
            raise SegmentUnavailable(seg.seg_no, "schema")
        if segment_identity(con) != (seg.seg_no, seg.id_lo, seg.id_hi) or segment_counters(con) is None:
            raise SegmentUnavailable(seg.seg_no, "identity")
    except SegmentUnavailable:
        con.close()
        _remove_sidecars_made(p, absent_before)
        raise
    except Exception as exc:  # noqa: BLE001 - damaged or held: one fixed reason, the text in the debug log
        con.close()
        _remove_sidecars_made(p, absent_before)
        log_failure(_LOG, "a staged corpus segment could not be checked", exc, level=logging.DEBUG)
        raise SegmentUnavailable(seg.seg_no, _held_or_unreadable(exc)) from None
    return con


def _verify_rewrite(
    seg: Segment, dest: Path, ident: tuple[int, int], key: str | None, counts: dict, ident0: Any, counters0: Any
) -> None:
    from src.database.connect import _is_sqlcipher_conn

    want_encrypted = key is not None
    header = _header_of(dest, ident)
    if header is None or _header_encrypted(header) is not want_encrypted:
        raise SegmentError("the rewritten segment is not encrypted as asked; it was removed")
    con = _checked_connect(seg, dest, key, want_encrypted, read_only=True)
    try:
        if _identity_of_name(dest) != ident or _is_sqlcipher_conn(con) != want_encrypted:
            raise SegmentError("the rewritten segment changed while it was checked; it was removed")
        mode = con.execute("PRAGMA journal_mode").fetchone()
        if mode is None or str(mode[0]).lower() != "delete":
            raise SegmentError("the rewritten segment is not in rollback-journal mode; it was removed")
        harden(con, closed=True)
        ok = con.execute("PRAGMA quick_check").fetchall()
        if ok != [("ok",)]:
            raise SegmentError("the rewritten segment failed its integrity check; it was removed")
        if not check_schema(con):
            raise SegmentError("the rewritten segment's schema differs; it was removed")
        if segment_identity(con) != ident0 or segment_counters(con) != counters0:
            raise SegmentError("the rewritten segment's identity differs; it was removed")
        if _table_counts(con) != counts:
            raise SegmentError("the rewritten segment's row counts differ; it was removed")
    finally:
        con.close()


def replace_segment(rw: Rewritten, *, key: str | None = None, retire: bool = False) -> str | None:
    """R871: put a checked rewrite in its segment's place, inside :func:`exclusive_files`. Both names must still lead to
    the files :func:`rewrite_segment` read and made (refused otherwise, nothing moved).

    ``retire=False`` (a rekey or a decrypt): the rewrite is renamed over the segment's name in one step. ``retire=True`` (an
    encrypt, R872 (3)): the segment's file is first renamed to ``seg-<n>.db.old-<16 hex>`` and the folder synced, then the
    rewrite renamed to ``seg-<n>.db`` and the folder synced again, so the old file has one name at all times and is never
    unlinked here: the caller overwrites it in full after its own keyed reopen (R872 (4)). The swap then records the retired
    copy and the identity of its replacement (R1042); only :func:`sweep_retired_copies` removes a ``.old-`` name on its own,
    on that record. Returns that name, or None. A plaintext source is only ever retired (``retire=False`` is
    refused for it: a rename over it would unlink it unoverwritten). Then the at-rest entry of the old file goes and, for an
    encrypted rewrite, the new file is named in the record while a keyed read of it is open (R872 (5), R828). The replace is
    complete once the renames are done: a record that cannot be written then raises :class:`ReplacedNotRecorded`, which
    carries the retired name (the segment then only LOOKS encrypted to an erase, which fails closed: it is rewritten whole)."""
    _require_exclusive()
    if not retire and not rw.source_encrypted:
        raise SegmentError("a plaintext segment is retired, never replaced over; nothing was replaced")
    with write_section():
        return _replace_segment(rw, key, retire)


class ReplacedNotRecorded(SegmentError):
    """The rewrite is in its segment's place, but the at-rest record could not name it. ``retired``: the old file's name."""

    def __init__(self, retired: str | None) -> None:
        super().__init__("the segment was replaced, but the at-rest record could not name the new file")
        self.retired = retired


def _replace_segment(rw: Rewritten, key: str | None, retire: bool) -> str | None:
    import secrets

    from src.database.at_rest_state import forget_segment

    folder = corpus_folder()
    name = rw.seg.file_name
    assert name is not None
    dfd = _folder_fd(folder)
    try:
        if _plain_at(name, dfd, folder) != rw.source_ident or _plain_at(rw.path.name, dfd, folder) != rw.ident:
            raise SegmentError("the segment or its rewrite changed since the rewrite; nothing was replaced")
        retired = None
        if retire:
            retired = f"{name}.old-{secrets.token_hex(8)}"
            assert RETIRED_RE.match(retired), retired
            if _plain_at(retired, dfd, folder) is not None or os.path.lexists(folder / retired):
                raise SegmentError("a file already has the retired name; nothing was replaced")
            _rename(name, retired, dfd, folder)
            _sync_folder(dfd, folder)
            _rename(rw.path.name, name, dfd, folder)
        else:
            _replace(rw.path.name, name, dfd, folder)
        _sync_folder(dfd, folder)
        if retired is not None:
            _note_retired(folder / retired, rw.ident)  # R1042: the swap names its retired copy; without it, only listed
    finally:
        if dfd is not None:
            os.close(dfd)
    path = folder / name
    try:
        forget_segment(path)
        if rw.encrypted:
            record_keyed(rw.seg, path, key)
    except Exception as exc:  # noqa: BLE001 - the swap is done; the caller still needs the retired name
        log_failure(_LOG, "a replaced segment could not be named in the at-rest record", exc, level=logging.DEBUG)
        raise ReplacedNotRecorded(retired) from None
    return retired


def _rename(old: str, new: str, dfd: int | None, folder: Path) -> None:
    if os.path.lexists(folder / new):
        raise SegmentError("a file already has the name a segment is moved to; nothing was moved")
    if dfd is not None:
        os.rename(old, new, src_dir_fd=dfd, dst_dir_fd=dfd)
    else:
        os.rename(folder / old, folder / new)


def _replace(old: str, new: str, dfd: int | None, folder: Path) -> None:
    if dfd is not None:
        os.replace(old, new, src_dir_fd=dfd, dst_dir_fd=dfd)
    else:
        os.replace(folder / old, folder / new)


def _sync_folder(dfd: int | None, folder: Path) -> None:
    if dfd is not None:
        os.fsync(dfd)
        drive_flush(dfd)  # row 1074: on macOS, the drive's own cache too
        return
    if os.name == "posix":
        fd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
            drive_flush(fd)  # row 1074: on macOS, the drive's own cache too
        finally:
            os.close(fd)


#: Rewrites a running job of this process is still writing (row 1105 B's join, which holds no exclusive_files while it
#: builds): never a leftover of a crash, so the sweep leaves them alone.
_WORKING_REWRITES: set[str] = set()
_WORKING_LOCK = threading.Lock()


@contextlib.contextmanager
def working_rewrite(name: str):
    """``name`` is being written by this process for the length of the block (see :data:`_WORKING_REWRITES`)."""
    added = False
    try:
        with _WORKING_LOCK:
            added = name not in _WORKING_REWRITES
            _WORKING_REWRITES.add(name)
        yield
    finally:
        if added:
            with _WORKING_LOCK:
                _WORKING_REWRITES.discard(name)


def _is_working(name: str) -> bool:
    with _WORKING_LOCK:
        return name.removesuffix("-journal") in _WORKING_REWRITES


def _joined_elsewhere() -> bool:
    """Another server on this data folder is joining two parts now (row 1105 B): the rewrite in the folder is its."""
    try:
        from src.database.corpus_lease import held_by_a_live_neighbour

        return held_by_a_live_neighbour("part-merge")
    except Exception:  # noqa: BLE001 - unknown: the leftover waits for the next start
        return True


def _set_aside_by_a_join(name: str) -> bool:
    """Whether the record of an unfinished join names this copy (it may be the only good one). A shared file that cannot be
    asked answers no: the question "it may be the only copy" is then still put to the person, as before (R1042)."""
    from src.database.segment_merge import INTENT_KEY

    try:
        con = _shared_read_only()
        try:
            row = con.execute("SELECT value FROM derived_meta WHERE key = ?", (INTENT_KEY,)).fetchone()
        finally:
            con.close()
        return row is not None and name in str(row[0])
    except Exception:  # noqa: BLE001
        return False


def sweep_rewrite_leftovers() -> int:
    """R871: a ``seg-<n>.db.rw-<16 hex>`` (and its ``-journal``) that an interrupted rewrite left, overwritten in full and
    removed at unlock (it may hold plaintext pages), but only while ``seg-<n>.db`` itself is a regular single-named file:
    with no file at the segment's name, a crash fell between an encrypt's two renames, and the rewrite is the stage 8
    recovery's to use. A ``.old-`` name is never touched here (the encrypt's recovery overwrites it in full). Not while
    :func:`exclusive_files` is held, and an :func:`exclusive_files` that starts during the walk waits for it to end, so it
    never runs beside a rewrite; readers are never held by it. Makes nothing; returns how many rewrites were removed."""
    if _FILES_LOCK.locked() or _joined_elsewhere() or not _REWRITE_SWEEP_LOCK.acquire(blocking=False):
        return 0
    try:
        return _sweep_rewrites_locked()
    finally:
        _REWRITE_SWEEP_LOCK.release()


def _sweep_rewrites_locked() -> int:
    folder = corpus_folder()
    try:
        fst = os.lstat(folder)
    except OSError:
        return 0
    if not stat.S_ISDIR(fst.st_mode):
        return 0
    try:
        dfd = _folder_fd(folder)
    except OSError:
        return 0
    removed = 0
    try:
        names = os.listdir(dfd) if dfd is not None and os.listdir in os.supports_fd else os.listdir(folder)
        for n in sorted(names):
            m = REWRITE_RE.match(n)
            if m is None or n.endswith("-journal") or _is_working(n) or _plain_at(m.group(1), dfd, folder) is None:
                continue
            removed += int(_discard_rewrite(folder, n, None, dfd))
        for n in sorted(names):
            m = REWRITE_RE.match(n)
            # A journal whose rewrite is gone (a crash after the rewrite's removal), beside its segment: overwritten and removed.
            if m is None or not n.endswith("-journal") or _is_working(n) or _plain_at(m.group(1), dfd, folder) is None:
                continue
            if not os.path.lexists(folder / n) or os.path.lexists(folder / n[: -len("-journal")]):
                continue
            if not _overwrite_whole(n, dfd, folder, None):
                continue
            with contextlib.suppress(OSError):
                os.unlink(n, dir_fd=dfd) if dfd is not None else os.unlink(folder / n)
    except OSError:
        pass
    finally:
        if dfd is not None:
            os.close(dfd)
    return removed


# --- R1042 (row 1088): retired copies (``seg-<n>.db.old-<16 hex>``) -------------------------------------------------------


def _main_path() -> Path | None:
    from src.api.unlock import main_db_path

    got = main_db_path()
    return Path(got) if got is not None else None


def _note_retired(path: Path, replacement: tuple[int, int] | None) -> bool:
    """Never raises: the swap is done, and a copy with no entry is only listed for the person (R1042)."""
    from src.database.at_rest_state import note_retired

    try:
        main = _main_path()
        return bool(main is not None and replacement is not None and note_retired(main, path, replacement))
    except Exception as exc:  # noqa: BLE001
        log_failure(_LOG, "a retired segment copy could not be recorded; it will only be listed", exc, level=logging.DEBUG)
        return False


#: What the last start removed, told to the person once (the Storage panel shows it until it is dismissed); the log has it too.
_REMOVED_COPIES: list[dict[str, Any]] = []
_REMOVED_LOCK = threading.Lock()
#: Copies the app's own join of two parts retired in this process (row 1105 B): removed like any other, logged, not announced
#: (the person asked for no copy and lost none).
_UNANNOUNCED: set[str] = set()


def _copy_size(name: str, folder: Path) -> int:
    total = 0
    for n in (name, *(name + x for x in _SIDECARS)):
        with contextlib.suppress(OSError):
            st = os.lstat(folder / n)
            if stat.S_ISREG(st.st_mode):
                total += int(st.st_size)
    return total


def _erase_copy(name: str, dfd: int | None, folder: Path, ident: tuple[int, int]) -> str:
    """The erase rule for a retired copy, whatever its record says: it may be plaintext (the segment as it was before an
    encrypt) and no keyed read vouches for it, so it is overwritten in full with zeros and synced, side files first, then
    unlinked (R815/R892: "overwritten", never "destroyed"). Returns what is true afterwards: ``"removed"`` (the name is gone
    with every side file), ``"overwritten"`` (overwritten in full, but the name or a side file is still there) or
    ``"untouched"`` (not overwritten in full: it stays, listed). Never raises."""
    if _plain_at(name, dfd, folder) != tuple(ident):
        return "untouched"  # another file now at the name: neither it nor its side files are touched
    try:
        if not _overwrite_sidecars(name, dfd, folder) or not _overwrite_whole(name, dfd, folder, ident):
            return "untouched"
    except OSError as exc:
        log_failure(_LOG, "a retired segment copy could not be overwritten in full", exc)
        return "untouched"
    try:
        os.unlink(name, dir_fd=dfd) if dfd is not None else os.unlink(folder / name)
    except OSError as exc:
        log_failure(_LOG, "a retired segment copy was overwritten but could not be removed", exc)
        return "overwritten"
    if _discard_sidecars(name, dfd, folder) and not os.path.lexists(folder / name):
        return "removed"
    return "overwritten"


def erase_retired(retired: str, pin: tuple[int, int]) -> str:
    """R872 (4), inside :func:`exclusive_files`: the encrypt's own overwrite of the plaintext it retired, after the keyed
    reopen of the new file. Only while the name still leads to the pinned file. Returns :func:`_erase_copy`'s outcome
    (``"untouched"`` when the name no longer leads to that file); a copy no longer named in the folder drops its entry."""
    _require_exclusive()
    if RETIRED_RE.match(retired) is None:
        return "untouched"
    folder = corpus_folder()
    dfd = _folder_fd(folder)
    try:
        ident = _plain_at(retired, dfd, folder)
        done = _erase_copy(retired, dfd, folder, ident) if ident is not None and ident == tuple(pin) else "untouched"
    finally:
        if dfd is not None:
            os.close(dfd)
    if done != "untouched":
        main = _main_path()
        if main is not None:
            from src.database.at_rest_state import drop_retired

            drop_retired(main, retired)
    return done


def undo_replace(seg: Segment, retired: str, pin: tuple[int, int]) -> bool:
    """R872 step 3's recovery, inside :func:`exclusive_files`: the new file did not open with the key. It is renamed to a
    ``.rw-`` name (the leftover sweep overwrites and removes it) and the retired plaintext, only while its name leads to the
    pinned file, back to the part's name, the folder synced after each; its retired entry goes. True when the part is back
    as it was."""
    import secrets

    _require_exclusive()
    name = seg.file_name
    m = RETIRED_RE.match(retired)
    if not name or m is None or m.group(1) != name:
        return False
    folder = corpus_folder()
    main = _main_path()
    if main is not None:
        from src.database.at_rest_state import drop_retired

        drop_retired(main, retired)  # first: a crash between the renames below is then the start-up recovery's to finish
    dfd = _folder_fd(folder)
    try:
        if _plain_at(retired, dfd, folder) != tuple(pin):
            return False
        if _plain_at(name, dfd, folder) is not None:
            _rename(name, f"{name}.rw-{secrets.token_hex(8)}", dfd, folder)
            _sync_folder(dfd, folder)
        _rename(retired, name, dfd, folder)
        _sync_folder(dfd, folder)
    finally:
        if dfd is not None:
            os.close(dfd)
    _LOG.warning("part %d did not open with the key after its encrypt; it was put back unencrypted and stays pending",
                 seg.seg_no)
    return True


def earlier_copies_of(part: str) -> list[str]:
    """The ``.old-`` names of ``part`` in the corpus folder now (names only)."""
    try:
        return sorted(n for n in os.listdir(corpus_folder()) if (m := RETIRED_RE.match(n)) is not None and m.group(1) == part)
    except OSError:
        return []


def erase_pinned_copies(part: str, pin: tuple[int, int]) -> bool:
    """R872 step 5's recovery, inside :func:`exclusive_files`, once the part's encrypted file opened with the key: every
    retired copy of ``part`` whose identity is the pin (whole, partly overwritten, recorded or not) is overwritten in full and
    removed. True when none is left."""
    _require_exclusive()
    folder = corpus_folder()
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return False
    dfd = _folder_fd(folder)
    try:
        return _erase_pinned_locked(part, (int(pin[0]), int(pin[1])), names, dfd, folder)
    finally:
        if dfd is not None:
            os.close(dfd)


def _erase_pinned_locked(part: str, pin: tuple[int, int], names: list[str], dfd: int | None, folder: Path) -> bool:
    main = _main_path()
    clean = True
    for n in names:
        m = RETIRED_RE.match(n)
        if m is None or m.group(1) != part or _plain_at(n, dfd, folder) != pin:
            continue
        done = _erase_copy(n, dfd, folder, pin)
        clean = clean and done == "removed"
        if done != "untouched" and main is not None:
            from src.database.at_rest_state import drop_retired

            drop_retired(main, n)
    return clean


def recover_interrupted_encrypt() -> int:
    """R872 step 2's recovery, at start before any part opens: a crash between an encrypt's two renames left no file at a
    part's name, its plaintext under a ``.old-`` name and the new copy under a ``.rw-`` name. Only where the at-rest record
    pins that part, only while a ``.rw-`` copy of it lies there, only the ``.old-`` file whose identity is the pin and that no
    completed swap recorded, is renamed back to the part's name (the copy beside it is then the leftover sweep's). A pin
    forged into the record gains nothing: beside an encrypted library a plaintext part opens only through the pin the
    library itself holds (``encrypt_segments``). Never while :func:`exclusive_files` is held. Makes nothing; returns how many parts were put back."""
    from src.database.at_rest_state import plaintext_pins

    main = _main_path()
    if main is None or _FILES_LOCK.locked():
        return 0
    pins = plaintext_pins(main)
    if not pins:
        return 0
    # The person's Delete of an earlier copy holds this lock while it overwrites one: the rename back never runs beside it
    # (a reopen after file work starts without the start counter). Busy: the next start recovers.
    if not _REWRITE_SWEEP_LOCK.acquire(blocking=False):
        return 0
    try:
        return _recover_listed(pins, main)
    finally:
        _REWRITE_SWEEP_LOCK.release()


def _recover_listed(pins: dict[str, tuple[int, int]], main: Path) -> int:
    folder = corpus_folder()
    try:
        names = sorted(os.listdir(folder))
        dfd = _folder_fd(folder)
    except OSError:
        return 0
    try:
        return _recover_locked(pins, names, dfd, folder)
    finally:
        if dfd is not None:
            os.close(dfd)


def _recover_locked(pins: dict[str, tuple[int, int]], names: list[str], dfd: int | None, folder: Path) -> int:
    from src.database.at_rest_state import retired_names

    main = _main_path()
    copies = {m.group(1) for m in map(REWRITE_RE.match, names) if m is not None and not m.group(2)}
    back = 0
    for n in names:
        m = RETIRED_RE.match(n)
        part = m.group(1) if m is not None else None
        if part is None or part not in pins or part not in copies or os.path.lexists(folder / part):
            continue  # only the crash between the two renames: no file at the name AND the new copy still beside it
        if _plain_at(n, dfd, folder) != tuple(pins[part]):
            continue  # not the pinned plaintext: left, listed
        if main is not None and retired_names(main, folder / n) is not None:
            continue  # the swap completed (it recorded this copy): never brought back over a newer part
        _rename(n, part, dfd, folder)
        _sync_folder(dfd, folder)
        _LOG.warning("an interrupted encrypt was rolled back for part %s; it is plaintext and pending",
                     part.split(".")[0].split("-")[1])
        back += 1
    return back


def sweep_retired_copies(seg_set: SegmentSet | None) -> int:
    """R1042 (row 1088): at start, once the segments are open, a retired copy is overwritten and removed ONLY when the swap
    record names it (the at-rest record's entry, bound to that very file by device, inode and a MAC of its first bytes) AND
    the segment that replaced it is open in ``seg_set`` (opened, its schema and identity checked). Any other ``.old-`` file
    stays and is listed for the person (:func:`earlier_copies`). Never while :func:`exclusive_files` is held. The person is
    told once what went and the space returned. Returns how many copies were removed."""
    if seg_set is None or _FILES_LOCK.locked() or not _REWRITE_SWEEP_LOCK.acquire(blocking=False):
        return 0
    try:
        if _FILES_LOCK.locked():
            return 0
        return _sweep_retired_locked(seg_set)
    finally:
        _REWRITE_SWEEP_LOCK.release()


def _attached_from(seg_set: SegmentSet) -> dict[str, tuple[int, int]]:
    """Each open segment's file name -> the (device, inode) it was opened and checked from."""
    out: dict[str, tuple[int, int]] = {}
    for s in seg_set.segments:
        got = seg_set.opened_from(s.seg_no) if s.file_name else None
        if got is not None and s.file_name:
            out[s.file_name] = got
    return out


def _drop_pin_of(main: Path, part: str, ident: tuple[int, int]) -> None:
    from src.database.at_rest_state import drop_pins, plaintext_pins

    if plaintext_pins(main).get(part) == tuple(ident):
        drop_pins(main, part)


def _announce_removed(name: str, part: int, size: int) -> None:
    with _REMOVED_LOCK:
        if name in _UNANNOUNCED:
            _UNANNOUNCED.discard(name)
            return
        _REMOVED_COPIES.append({"part": part, "bytes": size, "verdict": "overwritten and removed"})


def erase_copies_replaced_by(part: str, ident: tuple[int, int]) -> int:
    """Inside :func:`exclusive_files`, before the file ``ident`` at ``part``'s name is itself replaced, and after it was opened with
    every reader check: the recorded retired copies it replaced (two, after a join) are overwritten and removed now, since
    afterwards nothing would tell which file replaced them. Returns how many went."""
    _require_exclusive()
    return _sweep_retired_beside({part: ident})


def _sweep_retired_locked(seg_set: SegmentSet) -> int:
    return _sweep_retired_beside(_attached_from(seg_set))


def _sweep_retired_beside(attached: dict[str, tuple[int, int]]) -> int:
    """``attached``: each part's name -> the file open and checked there."""
    from src.database.at_rest_state import drop_retired, retired_entry_names, retired_names

    main = _main_path()
    if main is None:
        return 0
    recorded = retired_entry_names(main)
    if not recorded:
        return 0
    folder = corpus_folder()
    try:
        dfd = _folder_fd(folder)
    except OSError:
        return 0
    removed = 0
    gone: list[str] = []
    try:
        for name in sorted(recorded):
            m = RETIRED_RE.match(name)
            if m is None:
                continue
            ident = _plain_at(name, dfd, folder)
            if ident is None:
                if not os.path.lexists(folder / name):
                    gone.append(name)  # removed by hand or by a wipe: the entry names nothing now
                continue
            replaced_by = retired_names(main, folder / name)
            if replaced_by is None:
                continue  # the entry no longer names this file: listed, never removed on its name
            if attached.get(m.group(1)) != replaced_by or _plain_at(m.group(1), dfd, folder) != replaced_by:
                continue  # the replacement the swap put there is not the file open and checked now: the copy stays, listed
            size = _copy_size(name, folder)
            done = _erase_copy(name, dfd, folder, ident)
            if done == "untouched":
                _LOG.warning("a retired segment copy could not be overwritten in full; it stays, listed")
                continue
            gone.append(name)
            _drop_pin_of(main, m.group(1), ident)  # R872: an encrypt that stopped before its own overwrite leaves no pin
            if done == "overwritten":
                _LOG.warning("a retired segment copy was overwritten in full but a name of it is still there; listed")
                continue
            removed += 1
            _LOG.warning("a retired copy of part %s was overwritten and removed (%d bytes returned)",
                         m.group(1).split(".")[0].split("-")[1], size)
            _announce_removed(name, int(m.group(1).split(".")[0].split("-")[1]), size)
    finally:
        if dfd is not None:
            os.close(dfd)
    if gone:
        drop_retired(main, gone)
    return removed


def earlier_copies() -> dict[str, Any]:
    """R1042: what the Storage panel shows: the copies the last start removed (told once, until dismissed) and every ``.old-``
    file still in the corpus folder, with its part, size (with side files), date and whether the part it was replaced by is
    there. Reads names and sizes only; opens no file."""
    from datetime import UTC, datetime

    with _REMOVED_LOCK:
        removed = [dict(x) for x in _REMOVED_COPIES]
    listed: list[dict[str, Any]] = []
    folder = corpus_folder()
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        names = []
    for n in names:
        m = RETIRED_RE.match(n)
        if m is None:
            continue
        try:
            st = os.lstat(folder / n)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        listed.append({
            "name": n,
            "part": int(m.group(1).split(".")[0].split("-")[1]),
            "bytes": _copy_size(n, folder),
            "modified": datetime.fromtimestamp(st.st_mtime, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            # True only when the part at the name is the very file the live set opened and checked (R1042): a part that
            # is there but did not open makes this copy possibly the only readable one, and the confirm says so.
            "replacement_present": _replacement_checked(folder, m.group(1)),
        })
    return {"removed": removed, "listed": listed}


def _replacement_checked(folder: Path, part: str, dfd: int | None = None) -> bool:
    cur = current_set()
    m = SEGMENT_NAME_RE.match(part)
    if cur is None or m is None:
        return False
    opened = cur.opened_from(int(m.group(1)))
    try:
        st = os.lstat(part, dir_fd=dfd) if dfd is not None else os.lstat(folder / part)
    except OSError:
        return False
    return opened is not None and stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) == opened


def dismiss_removed_copies() -> None:
    with _REMOVED_LOCK:
        _REMOVED_COPIES.clear()


def _listed_entry(name: str) -> str | None:
    """The corpus folder's own entry equal to ``name``, or None (no such entry, or the folder cannot be listed)."""
    try:
        names = os.listdir(corpus_folder())
    except OSError:
        return None
    return next((e for e in names if e == name), None)


def delete_earlier_copy(name: str, *, alone_acknowledged: bool = False) -> dict[str, Any]:
    """R1042: the person's Delete on one listed ``.old-`` file (the route asks for the confirm). Overwritten in full and
    removed (R892: no keyed evidence vouches for it, so it is handled as plaintext). Refused, with a reason and nothing
    touched: a name that is not a retired copy's, anything but a regular single-named file there, or while the segment files
    are being worked on. The milder confirm (the part that replaced it is there) is checked again here, under the sweep
    lock: unless the person was asked the stronger question (``alone_acknowledged``), a copy whose replacement this
    process has not opened and checked at that name is refused with "confirm_alone", so a listing that went stale between
    the page and the click never removes what may be the only copy on the milder words.
    Returns ``{"removed": bool, "bytes": n, "verdict"| "reason": ...}``."""
    m = RETIRED_RE.match(name) if isinstance(name, str) else None
    if m is None:
        return {"removed": False, "reason": "not_an_earlier_copy"}
    # From here on the name is the folder's own entry, never the request's text (CodeQL py/path-injection on #2700).
    listed = _listed_entry(name)
    if listed is None:
        return {"removed": False, "reason": "not_a_plain_file"}
    name = listed
    m = RETIRED_RE.match(name)
    if m is None:
        return {"removed": False, "reason": "not_an_earlier_copy"}
    if starting():  # row 1084: the start's encrypt recovery may be renaming this very copy back into place
        return {"removed": False, "reason": "busy"}
    if _FILES_LOCK.locked() or not _REWRITE_SWEEP_LOCK.acquire(blocking=False):
        return {"removed": False, "reason": "busy"}
    try:
        if _FILES_LOCK.locked() or starting():
            return {"removed": False, "reason": "busy"}
        folder = corpus_folder()
        try:
            dfd = _folder_fd(folder)
        except OSError:
            return {"removed": False, "reason": "unreadable"}
        try:
            ident = _plain_at(name, dfd, folder)
            if ident is None:
                return {"removed": False, "reason": "not_a_plain_file"}
            if _set_aside_by_a_join(name):
                return {"removed": False, "reason": "busy"}
            if not alone_acknowledged and not _replacement_checked(folder, m.group(1), dfd):
                return {"removed": False, "reason": "confirm_alone"}
            size = _copy_size(name, folder)
            done = _erase_copy(name, dfd, folder, ident)
            if done == "untouched":
                return {"removed": False, "reason": "not_overwritten"}
            if done == "overwritten":
                return {"removed": False, "reason": "overwritten_not_removed", "bytes": size}
        finally:
            if dfd is not None:
                os.close(dfd)
        main = _main_path()
        if main is not None:
            from src.database.at_rest_state import drop_retired

            drop_retired(main, name)
        return {"removed": True, "bytes": size, "verdict": "overwritten and removed"}
    finally:
        _REWRITE_SWEEP_LOCK.release()


def sweep_abandoned_loads(shared_con_factory: Any = None, *, key: str | None = None, rows: Any = None) -> int:
    """R1040 (row 1087): the file of a load that never finished, overwritten in full and removed at unlock through the erase
    rules, so a failed import leaves no half-built segment behind and its name and space come back.

    Only a file the registry names under an ``abandoned`` row (a terminal state: a reservation that failed or that a settle
    found proving nothing; its number and id range are never given out again), only while that name leads to a regular
    single-named file in the corpus folder, and only when the file is POSITIVELY half-built: it records no identity
    (``segments.segment_identity``), or a crash's journal lies beside it, which can only be a load's unfinished transaction
    (the identity is the file's last write, in a transaction of its own, so a file that records one and still has a journal
    was never completed either). A file that records an identity, or that cannot be opened and read at all, is never removed:
    it is left in place and logged, since the app cannot tell a damaged complete segment from a half-built one.

    Never while :func:`exclusive_files` is held (a backup, a restore or an encrypt works on the files), never a name a
    non-abandoned row also names, and never a ``.old-`` copy (R1042: those follow their own rule). The file and each sidecar
    are overwritten with zeros and synced before they are unlinked; the at-rest record's entry for the name is dropped.
    ``rows`` is a registry already read (the unlock passes the one it just read). Makes nothing; returns how many files were
    removed."""
    if _FILES_LOCK.locked() or not _REWRITE_SWEEP_LOCK.acquire(blocking=False):
        return 0
    try:
        if _FILES_LOCK.locked():  # an exclusive_files that won the race between the two checks
            return 0
        return _sweep_abandoned_locked(shared_con_factory, key, rows)
    finally:
        _REWRITE_SWEEP_LOCK.release()


def _sweep_abandoned_locked(shared_con_factory: Any, key: str | None, rows: Any) -> int:
    segs = rows
    if segs is None:
        try:
            con = shared_con_factory() if shared_con_factory is not None else _shared_read_only()
            try:
                segs = registry(con)
            finally:
                con.close()
        except Exception as exc:  # noqa: BLE001 - an unreadable registry removes nothing; the next unlock tries again
            log_failure(_LOG, "the corpus segment registry could not be read for the abandoned-load sweep", exc,
                        level=logging.DEBUG)
            return 0
    live = {s.file_name for s in segs if s.file_name and s.state != "abandoned"}
    names = sorted({s.file_name for s in segs if s.file_name and s.state == "abandoned"} - live)
    if not names:
        return 0
    folder = corpus_folder()
    try:
        fst = os.lstat(folder)
    except OSError:
        return 0
    if not stat.S_ISDIR(fst.st_mode):
        return 0
    from src.database.at_rest_state import forget_segment

    removed = 0
    for name in names:
        if not SEGMENT_NAME_RE.match(name):
            continue
        try:
            dfd = _folder_fd(folder)
        except OSError:
            return removed
        try:
            ident = _plain_at(name, dfd, folder)
            if ident is None:
                if os.path.lexists(folder / name):
                    _LOG.warning("an abandoned segment's name holds something that is not a plain file; it is left in place")
                elif _discard_sidecars(name, dfd, folder):
                    forget_segment(folder / name)  # already gone (a crash after its unlink): side files and record go too
                continue
            if not _half_built(name, dfd, folder, key):
                _LOG.warning("an abandoned segment file records an identity or cannot be read; it is left in place")
                continue
            if _plain_at(name, dfd, folder) != ident:
                _LOG.warning("an abandoned segment file changed while it was read; it is judged again at the next start")
                continue
            # Side files first (a journal holds page images): a crash after the file's unlink then leaves only zeros,
            # and the next start, finding the name gone, removes them.
            if not _overwrite_sidecars(name, dfd, folder) or not _overwrite_whole(name, dfd, folder, ident):
                _LOG.warning("an abandoned segment file could not be overwritten; it is left in place")
                continue
            try:
                os.unlink(name, dir_fd=dfd) if dfd is not None else os.unlink(folder / name)
            except OSError as exc:
                log_failure(_LOG, "an abandoned segment file was overwritten but could not be removed; the next start "
                            "tries again", exc)
                continue  # its sidecars stay with it until the file itself goes
            if _discard_sidecars(name, dfd, folder) and not os.path.lexists(folder / name):
                removed += 1
                forget_segment(folder / name)
        finally:
            if dfd is not None:
                os.close(dfd)
    return removed


def _overwrite_sidecars(name: str, dfd: int | None, folder: Path) -> bool:
    """Each regular single-named side file of ``name`` overwritten in full; False when one could not be."""
    ok = True
    for suffix in _SIDECARS:
        side = name + suffix
        if _plain_at(side, dfd, folder) is not None and not _overwrite_whole(side, dfd, folder, None):
            ok = False
    return ok


def _discard_sidecars(name: str, dfd: int | None, folder: Path) -> bool:
    """Each regular single-named side file of ``name`` overwritten and removed; False when one is left (logged)."""
    ok = True
    for suffix in _SIDECARS:
        side = name + suffix
        if _plain_at(side, dfd, folder) is None:
            if os.path.lexists(folder / side):
                _LOG.warning("a side file of an abandoned segment is not a plain file; it is left in place")
                ok = False
            continue
        if not _overwrite_whole(side, dfd, folder, None):
            _LOG.warning("a side file of an abandoned segment could not be overwritten; it is left in place")
            ok = False
            continue
        try:
            os.unlink(side, dir_fd=dfd) if dfd is not None else os.unlink(folder / side)
        except OSError as exc:
            log_failure(_LOG, "a side file of an abandoned segment could not be removed", exc)
            ok = False
    return ok


_HEADER_BYTES = 100


def _read_head(name: str, dfd: int | None, folder: Path) -> bytes | None:
    """The first bytes of the regular file at ``name`` (opened without following a link), or None when it cannot be read."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(name, flags, dir_fd=dfd) if dfd is not None else os.open(folder / name, flags)
    except OSError:
        return None
    try:
        return os.read(fd, _HEADER_BYTES)
    except OSError:
        return None
    finally:
        os.close(fd)


def _half_built(name: str, dfd: int | None, folder: Path, key: str | None) -> bool:
    """True only when the file is positively a load that never finished: a non-empty journal beside it; a header of zeros
    only (an earlier sweep overwrote it and could not remove it); or a keyed read-only open that reads its schema and finds
    no ``segment_meta`` table, or one that holds no row. False on any failure to open or read, and on any other row count
    (a damaged complete segment is kept, never removed on a guess)."""
    if _plain_at(name + "-journal", dfd, folder) is not None:
        jhead = _read_head(name + "-journal", dfd, folder)
        if jhead is None:
            return False  # a journal the app cannot read: kept
        if jhead.strip(b"\x00"):
            return True  # a hot journal: the load's transaction never committed
    head = _read_head(name, dfd, folder)
    if head is None:
        return False
    if len(head) == _HEADER_BYTES and not head.strip(b"\x00"):
        return True
    from src.database.connect import connect

    try:
        con = connect(folder / name, key=key, read_only=True, check_same_thread=False,
                      cipher_page_size=SEGMENT_PAGE_SIZE)
    except Exception:  # noqa: BLE001 - a file the key does not open, damaged or held: kept, never removed on a guess
        return False
    try:
        try:
            has = con.execute("SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = 'segment_meta'"
                              ).fetchone()[0]
            if not has:
                return True
            return int(con.execute("SELECT count(*) FROM segment_meta").fetchone()[0]) == 0
        except Exception:  # noqa: BLE001 - unreadable: kept
            return False
    finally:
        con.close()


class _PooledShared:
    """A pooled connection to the shared file, with the two calls :func:`segments.registry` makes."""

    def __init__(self, raw: Any) -> None:
        self._raw = raw

    def execute(self, sql: str, *args: Any):
        return self._raw.driver_connection.execute(sql, *args)

    def close(self) -> None:
        self._raw.close()  # back to the pool, never a close of the store


def _shared_is_sqlite() -> bool:
    from src.database.session import engine

    return engine.dialect.name == "sqlite"


def _shared_read_only() -> _PooledShared:
    from src.database.session import engine

    return _PooledShared(engine.raw_connection())
