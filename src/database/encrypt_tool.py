"""
One-way encrypt tool for EXISTING plaintext stores (maintainer-ruled flow).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Snapshot first, explicit consent, never silent on upgrade: an existing
plaintext database keeps working untouched until the operator explicitly
encrypts it. The pre-encrypt snapshot is DELIBERATELY plaintext — it is the
operator's last escape hatch if the passphrase is mistyped into muscle memory
wrong; the report says so and the operator deletes it when satisfied.
"One-way" means the tool never decrypts in place; an operator who knows the
passphrase can always produce a plaintext *backup* through the normal flow.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.database.connect import (
    ExportSourceUnreadable,
    NotExclusive,
    NotProvenQuiet,
    SnapshotLeftOnDisk,
    WalNotEmpty,
    connect,
    is_encrypted_file,
    reencrypt_direct,
    reencrypt_leftover_copy,
    reencrypt_plain_to,
    said_not_proven_quiet,
    snapshot_to_plaintext,
    store_file,
)
from src.database.file_identity import Pinned, note_replaced
from src.database.file_identity import pin as pin_file
from src.database.file_identity import places as file_places
from src.monitoring import sentence
from src.monitoring.secret_scrub import log_failure, passphrase_bytes
from src.utils.drive_flush import drive_flush

_LOG = logging.getLogger("database.encrypt_tool")


class EncryptToolError(RuntimeError):
    """Raised when an in-place encryption cannot proceed safely."""

    oo_snapshot_unsaid = False  # True: the words name no plaintext copy, so :func:`encrypt_database` keeps none


class AtStartRefused(EncryptToolError):
    """Row 1021 (R1062 as amended 2026-12-19, coordinator): the library did not reach its quiet point at a start asked to encrypt
    (another program has it open or wrote to it, its leftover -wal could not be emptied, its quick check found a problem, or a rollback
    journal lies beside it). Nothing is encrypted; the caller removes the request and opens the library unencrypted, saying why.
    Never retried silently at a later start. The words are FIXED and whole (the page translates them as keys).

    ``AtStartRefused(words)`` with one of the five reasons below makes an instance of that reason's own subclass, so a caller
    that must not read the exception's text (it sits in a passphrase-holding handler) reads the words from its CLASS:
    :data:`AT_START_WORDS_OF`."""

    def __new__(cls, *args: object) -> AtStartRefused:
        if cls is AtStartRefused and len(args) == 1 and isinstance(args[0], str):
            cls = _AT_START_KIND.get(args[0], cls)
        return super().__new__(cls, *args)


#: The refusals of :class:`AtStartRefused`, word for word (keys of the locale files): the REASON, which says the library stays
#: unencrypted and opens as usual. unlock.py adds ONE of the two request sentences after it (removed, or could not be removed:
#: the second words never claim a removal that did not happen; reads of #2744 round 2).
AT_START_OTHER_PROGRAM = (
    "The library was not encrypted at this start: another program has it open, or wrote to it during the encryption; close that "
    "program first. It stays unencrypted and opens as usual."
)
AT_START_WAL_NOT_EMPTIED = (
    "The library was not encrypted at this start: the changes left in its write-ahead log by an earlier stop could not be saved "
    "into it first. It stays unencrypted and opens as usual."
)
AT_START_INTEGRITY = (
    "The library was not encrypted at this start: a quick check of its integrity found a problem. It stays unencrypted and opens as usual."
)
AT_START_NOT_OPENED_FOR_CHECK = (
    "The library was not encrypted at this start: it could not be opened for the checks that come first (it may be read-only, or "
    "its drive may have failed). It stays unencrypted and opens as usual."
)
AT_START_JOURNAL = (
    "The library was not encrypted at this start: a rollback journal left by an earlier stop lies beside it, which this step does "
    "not replay. It stays unencrypted and opens as usual."
)
AT_START_REFUSALS = frozenset(
    {AT_START_OTHER_PROGRAM, AT_START_WAL_NOT_EMPTIED, AT_START_INTEGRITY, AT_START_NOT_OPENED_FOR_CHECK, AT_START_JOURNAL}
)
_AT_START_KIND: dict[str, type[AtStartRefused]] = {
    words: type(name, (AtStartRefused,), {"__module__": __name__, "__doc__": f"AtStartRefused: {words}"})
    for name, words in (
        ("AtStartOtherProgram", AT_START_OTHER_PROGRAM),
        ("AtStartWalNotEmptied", AT_START_WAL_NOT_EMPTIED),
        ("AtStartIntegrity", AT_START_INTEGRITY),
        ("AtStartNotOpenedForCheck", AT_START_NOT_OPENED_FOR_CHECK),
        ("AtStartJournal", AT_START_JOURNAL),
    )
}
for _kind in _AT_START_KIND.values():
    globals()[_kind.__name__] = _kind  # named in this module, as a class must be to be found again (a pickled refusal)
#: A refusal's words by its class (see :class:`AtStartRefused`).
AT_START_WORDS_OF: dict[type, str] = {kind: words for words, kind in _AT_START_KIND.items()}
#: What happened to the request, said after the reason.
AT_START_REQUEST_REMOVED = "The request was removed: ask again from Settings once this is resolved."
AT_START_REQUEST_LEFT = "The request to encrypt at start could not be removed, so the next start asks again."


def _settle_library_at_start(p: Path) -> None:
    """R1062 as amended 2026-12-19 (row 1021, coordinator, conditions 1-4), the library at a start asked to encrypt, before its
    snapshot: a rollback journal (or a super-journal) beside it is refused, never replayed here. Then ONE standard-library
    connection (never sqlcipher3 on the live plaintext file, R1012) takes the store's exclusive SQLite lock, folds a leftover
    ``-wal`` into it (SQLite's own recovery of committed rows, as any start does: the content is kept) and runs ``quick_check``
    under that lock; afterwards the ``-wal`` must be empty or absent. The lock is let go of when this connection closes, and taken
    again by the export (:func:`~src.database.connect.reencrypt_direct`) for its whole run: a connection another process makes in
    between makes that second lock fail, and a write it makes there is seen by the look just before the swap; either refuses.
    (One lock cannot pass from the standard library's connection to sqlcipher3's: the two do not see each other's POSIX locks.)
    Runs inside the caller's ``own_opens`` scope. Raises :class:`AtStartRefused`."""
    import glob
    import sqlite3

    from src.database.connect import _read_only_uri

    if os.path.lexists(str(p) + "-journal") or glob.glob(glob.escape(str(p)) + "-mj*"):
        raise AtStartRefused(AT_START_JOURNAL)
    uri = _read_only_uri(p.resolve())[: -len("?mode=ro")] + "?mode=rw"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0, isolation_level=None, check_same_thread=False)
    except sqlite3.Error:
        raise AtStartRefused(AT_START_NOT_OPENED_FOR_CHECK) from None
    try:
        try:
            conn.execute("PRAGMA locking_mode = EXCLUSIVE")
            conn.execute("BEGIN EXCLUSIVE")
            conn.execute("COMMIT")
        except sqlite3.DatabaseError as exc:
            if isinstance(exc, sqlite3.OperationalError) and _held_by_another(exc):
                raise AtStartRefused(AT_START_OTHER_PROGRAM) from None
            name = str(getattr(exc, "sqlite_errorname", "") or "")
            if name.startswith(("SQLITE_CORRUPT", "SQLITE_NOTADB")):  # the file itself is damaged
                raise AtStartRefused(AT_START_INTEGRITY) from None
            raise AtStartRefused(AT_START_NOT_OPENED_FOR_CHECK) from None
        try:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.DatabaseError:
            raise AtStartRefused(AT_START_WAL_NOT_EMPTIED) from None
        if row is None or row[0] != 0:
            raise AtStartRefused(AT_START_WAL_NOT_EMPTIED)
        try:
            ok = conn.execute("PRAGMA quick_check").fetchone()
        except sqlite3.DatabaseError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):  # extended codes too
                raise AtStartRefused(AT_START_NOT_OPENED_FOR_CHECK) from None  # a read error is not damage found (round 3 read A)
            ok = None
        if ok is None or ok[0] != "ok":
            raise AtStartRefused(AT_START_INTEGRITY)
    finally:
        conn.close()
    try:
        wal_bytes = os.stat(str(p) + "-wal").st_size
    except FileNotFoundError:
        wal_bytes = 0
    if wal_bytes != 0:
        raise AtStartRefused(AT_START_WAL_NOT_EMPTIED)


class EncryptNoRoom(EncryptToolError):
    """A store was not encrypted because the room its three copies need is not there, or was not read (row 323, R793). Raised
    before any file is made for that store, so the store is exactly as it was."""


#: R793: the words of a store refused for room. FIXED frames, English on purpose (they are also the log line and the API's
#: answer); the page reads them back into their parts and writes them from keyed frames (``ooServerText`` in app-core.js), in the
#: same way as the backup's free-space refusal. ``{store}`` is the store's own label as the Settings panel shows it.
NO_ROOM = (
    'Not enough free space to encrypt the store "{store}": it needs about {needed} (three copies of the store and its '
    "write-ahead log), only {free} free on its drive. Nothing was changed for this store. Free up space and press "
    '"Encrypt corpus & custody log" again.'
)
#: Row 1021 (R1062): the same refusal at the next start, where two copies are enough.
NO_ROOM_AT_START = (
    'Not enough free space to encrypt the store "{store}" at this start: it needs about {needed} (two copies of the store and '
    "its write-ahead log), only {free} free on its drive. Nothing was changed for this store."
)
ROOM_NOT_READ_AT_START = (
    'The store "{store}" was not encrypted at this start: whether its drive has the free space it needs could not be checked '
    "({reason}). Nothing was changed for this store."
)
ROOM_NOT_READ = (
    'The store "{store}" was not encrypted: whether its drive has the free space it needs could not be checked ({reason}). '
    'Nothing was changed for this store. Press "Encrypt corpus & custody log" again once this is fixed.'
)
#: Why the room was not read. Fixed words, keyed in every locale; never the OS's own text, which can name a path.
ROOM_REASONS = {
    "size": "its size could not be read",
    "log": "the size of its write-ahead log could not be read",
    "free": "the free space on its drive could not be read",
}


#: Row 1505: a store's name is a link that leads nowhere, or to a folder or a device. Fixed words, keyed in every locale.
LINK_NOT_FOLLOWED = (
    "One of the app's database files is a link that does not lead to an ordinary file, so that database was not encrypted or changed. "
    "Put the real file in place of the link, with the app closed, then try again."
)
#: Row 1505: the name stopped leading to the file the step began on (a link was changed, or a file or its folder was replaced).
STORE_MOVED = (
    "A database file, or a link to it, was replaced while the app was encrypting it, so it was not encrypted. "
    "Try again when nothing else is changing the app's files."
)


#: The same, noticed once the database's write-ahead log was gone: the copy made just before is then the complete one.
STORE_MOVED_LOG_REMOVED = (
    "A database file, or a link to it, was replaced while the app was encrypting it, so it was not encrypted. Its write-ahead log was "
    "already removed, so the unencrypted copy made just before (pre-encrypt-…) is the complete copy. "
    "Try again when nothing else is changing the app's files."
)


def _pinned(path: Path) -> Pinned:
    """Row 1505: the real file of the store at ``path`` (:func:`~src.database.file_identity.pin`), or the refusal said above."""
    try:
        got = pin_file(path)
    except OSError:
        raise EncryptToolError(sentence.said(_SOURCE_UNREADABLE, name=path.name)) from None
    if got is None:
        raise EncryptToolError(LINK_NOT_FOLLOWED)
    return got


def _store_label(name: str) -> str:
    """The store's label as the Settings at-rest panel writes it (app-backup.js ``storeLabel``), in English."""
    if name == "corpus":
        return "Corpus"
    if name == "custody":
        return "Custody log"
    if name == "anchors":
        return "Anchor book"
    if name.startswith("lane:"):
        return f"Source store ({name[5:]})"
    if name.startswith("corpus:seg-"):
        return f"Library part {name[11:]}"
    return name


def _disk_free(where: Path) -> int:
    """Free bytes on the drive that holds ``where``; raises ``OSError`` when it cannot be read (never a 0 that would read as full)."""
    return int(shutil.disk_usage(where).free)


def room_refusal(name: str, path: Path | str, *, copies: int = 3) -> str | None:
    """The ONE room check before a store is encrypted (row 323, R793), shared by the operator's encrypt and the finish at unlock.

    ``None`` when there is room; otherwise the sentence that says why the store is not encrypted. The snapshot, the private copy
    the export reads (row 1020, R1015: removed once the export ends) and the encrypted copy are all written beside the store and
    all carry what its write-ahead log still holds, so the room needed is three times the file plus its ``-wal``. Sizes are read by stat only, never by opening a file (R789). No log file is a log of nothing; any size, or the
    free space, that cannot be read refuses (fail closed) and says which was not read, never a guess. Names no path and no key."""
    from src.backup.folder_backup import human_bytes

    p = file_places(Path(path))[-1]  # row 1505: every copy is written beside the real file, so the room is measured there
    label = _store_label(name)
    not_read = ROOM_NOT_READ if copies == 3 else ROOM_NOT_READ_AT_START
    try:
        size = os.stat(p).st_size
    except OSError:
        return not_read.format(store=label, reason=ROOM_REASONS["size"])
    try:
        size += os.stat(str(p) + "-wal").st_size
    except FileNotFoundError:
        pass  # no log file: nothing beyond the file itself is copied
    except OSError:
        return not_read.format(store=label, reason=ROOM_REASONS["log"])
    try:
        free = _disk_free(p.parent)
    except OSError:
        return not_read.format(store=label, reason=ROOM_REASONS["free"])
    # row 1020 (R1015): the snapshot, the private copy the export reads, the encrypted copy; row 1021 (R1062): at the next start,
    # where no other connection is proven, no private copy (``copies=2``)
    needed = copies * size
    if free < needed:
        from src.database.shut_out import wait_for_space

        wait_for_space(p.parent, needed - free)  # row 1678: a library replaced less than a minute ago may still have been held
        with suppress(OSError):
            free = _disk_free(p.parent)
    if free >= needed:
        return None
    words = NO_ROOM if copies == 3 else NO_ROOM_AT_START
    return words.format(store=label, needed=human_bytes(needed), free=human_bytes(free))


def _quoted(name: str) -> str:
    """A table's name inside double quotes: a leftover copy is a file anyone who can write there may have made (row 1497)."""
    return name.replace('"', '""')


def _table_counts(conn) -> dict[str, int]:
    names = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'article_fts%'"
        )
    ]
    return {n: conn.execute(f'SELECT COUNT(*) FROM "{_quoted(n)}"').fetchone()[0] for n in names}  # noqa: S608  # nosec B608 # identifier from sqlite_master, quoted


def encrypt_database(
    path: Path | str,
    key: str,
    *,
    library: bool = False,
    on_swapped: Callable[[], object] | None = None,
    keep_snapshot_on_failure: bool = True,
    marks: dict | None = None,
    direct: bool = False,
    pinned: Pinned | None = None,
) -> dict:
    """Encrypt one SQLite file in place: snapshot -> export -> verify -> swap. ``marks`` (in memory only, never in the report):
    filled with the swapped file's identity taken just BEFORE its keyed read-back, for the at-rest record (security reads, row 400).
    ``direct`` (row 1021, R1062: the encryption at the next start only): the export reads the store itself, with no private copy, and
    only while it is proven that no standard-library connection of this process has it open (:func:`connect.reencrypt_direct`); this
    call's own standard-library opens (the snapshot, the drain, the checks) are counted as its own and must be closed again.

    The live file is replaced only AFTER the encrypted copy passes
    quick_check and per-table count equality. Returns an honest report.

    ``library`` is True for the file the app's engine is open on (the corpus): the swap then happens inside the one window of
    ``library_generation`` (``backup.merge.swap_in_corpus`` uses it for the restore and the repair). A request that held a pooled
    connection to the old file while it waited for the write gate would otherwise save into the replaced inode after the gate was
    given back: it reports success and the row is in no library. Inside the window every connection made before is refused from its
    first line (``StaleLibraryError``: "do it again"), so that save fails loudly and loses nothing. The other stores (the custody log,
    the lanes) have no engine of that kind and swap as they always did.

    ROW 1505. A store's name may be a link. The real file is looked up once (``pinned``, by a caller that already did) and
    everything is done there: the copies, the log files and the swap are beside it, the link stays a link, now to an encrypted file,
    and no plaintext stays at its target. ``other_names`` in the report counts the other names (hard links) the file had: each still
    leads to the unencrypted file, and the app cannot tell where they are."""
    given = Path(path)
    if pinned is None and not given.is_symlink() and (not given.exists() or given.stat().st_size == 0):
        return {"path": str(given), "skipped": "file does not exist"}
    pinned = pinned or _pinned(given)
    p = pinned.real
    if p.stat().st_size == 0:
        return {"path": str(p), "skipped": "file does not exist"}
    if is_encrypted_file(p):
        return {"path": str(p), "skipped": "already encrypted"}
    if not key or len(key) < 8:
        raise EncryptToolError("use at least 8 characters")
    # BEFORE the plaintext snapshot below: a key that cannot be written as text (a lone surrogate) is refused with fixed words,
    # and no file is made on the drive for it.
    passphrase_bytes(key, error=EncryptToolError)

    from src.database.shut_out import OPEN_ELSEWHERE, still_used_by_another_process

    if still_used_by_another_process(p):  # row 1678: asked before a plaintext snapshot is made; the swap asks again, with the lock
        raise _open_elsewhere(p, library, direct, OPEN_ELSEWHERE)
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    snapshot = p.with_name(f"pre-encrypt-{ts}-{p.name}")
    removed: list[str] = []  # the side files already gone when a step was refused: what the message may still claim
    noted: list[str] = []  # row 1497: this run said on disk that its copy may be the only complete one
    swapped = False
    try:
        from src import sqlite_opens

        if direct and not sqlite_opens.proven_closed(p):  # R1062: refused before any file is made (asked again at the export)
            raise EncryptToolError(said_not_proven_quiet(p.name))
        if direct and library:  # R1062 as amended 2026-12-19: the quiet point, before anything is made
            with sqlite_opens.own_opens():
                _settle_library_at_start(p)
        with sqlite_opens.own_opens() if direct else nullcontext():
            snapshot_to_plaintext(p, snapshot)  # inside: a snapshot a full disk cut short is a partial plaintext copy too
        with _exporting():
            swapped, retired = _export_and_swap(p, key, ts, library, removed, direct=direct, pinned=pinned, snapshot=snapshot, noted=noted)
    except BaseException as failed:
        # R742: an AUTOMATIC retry (the next unlock) that fails before anything was touched drops the snapshot it just made, so a
        # store that keeps failing (a held file, a full disk) does not leave one more full plaintext copy at every start. The
        # operator's own run keeps it, as it always did: the snapshot is that run's documented escape hatch.
        from src.backup import own_net

        # Row 1497: the database kept its log, so the copy is not the only complete one. Both are asked: an interrupt just after the log
        # went leaves it out of ``removed``, and a log there now may be a new one.
        if noted and not swapped and "-wal" not in removed and _holds_bytes(p.with_name(p.name + "-wal"), unreadable=False):
            own_net.note_complete_copy(snapshot.name, False)
            noted.clear()
        # A snapshot cut short is removed by ``snapshot_to_plaintext`` itself (R794), so the name here is a whole copy or nothing;
        # one it could not remove is named in its own error and never touched again from here.
        if (
            (not keep_snapshot_on_failure or getattr(failed, "oo_snapshot_unsaid", False))
            and not swapped
            and not removed
            and not noted
            and not isinstance(failed, SnapshotLeftOnDisk)
            and getattr(failed, "oo_snapshot_left", None) is None  # an interrupt that left one: never removed by name here
        ):
            try:
                snapshot.unlink(missing_ok=True)
            except OSError:
                _LOG.warning("encrypt: a snapshot made for a retry that failed could not be removed")
        raise
    # R742: the key is handed over the moment the file is ciphertext, BEFORE the read-back: a read-back that fails must not leave the
    # app keyless against a file it has just encrypted.
    if on_swapped is not None:
        on_swapped()
    if marks is not None:
        from src.database.at_rest_state import _mark

        marks["before_read"] = _mark(p)
    try:
        tables = len(_table_counts_safe(p, key))  # read back with the key BEFORE the replaced file is overwritten
    finally:
        # Even when the read-back fails: the second name is a plaintext copy nobody asked for, and the deliberate escape hatch is
        # the snapshot. A crash between the swap and here leaves it named ``*.replaced-<time>``; the next unlock removes it.
        overwritten = _shred_retired(retired, pinned)
    _LOG.info("encrypted %s (snapshot kept: %s)", p.name, snapshot.name)
    return {
        "path": str(p),
        "encrypted": True,
        "tables": tables,
        "replaced_file_overwritten": overwritten,
        "other_names": pinned.other_names,  # row 1505: hard links, each still leading to the unencrypted file
        "read_directly": direct,  # row 1021: no private copy was made
        "plaintext_snapshot": str(snapshot),
        "snapshot_note": "an unencrypted copy, kept on purpose in case something goes wrong: Settings lists it among the unencrypted "
        "files, with an Erase button once this database opens with your passphrase",
    }


#: R1010 (row 1005): how often, and how long apart, a side file another handle holds is tried again before the store is left
#: pending. Bounded (about 3 s in all): the gates and the store's own lock are held meanwhile.
SIDE_FILE_TRIES = 12
SIDE_FILE_PAUSE_S = 0.25


def _unlink_side_file(path: Path, *, retry: bool, sleep: Callable[[float], None] | None = None, look: Callable[[], None] | None = None) -> bool:
    """Remove a store's ``-wal`` or ``-shm``; return True when the file VANISHED by itself instead (see below).

    For a store other than the library (R1010, row 1005: on Windows a connection that still holds the custody log's
    write-ahead file refuses the removal), a refusal because another handle has the file open is tried again
    ``SIDE_FILE_TRIES`` times, ``SIDE_FILE_PAUSE_S`` apart, then raised as it came: the store stays pending, its plaintext
    file untouched, and the next unlock tries again. A side file that is gone when tried again (the holder closed, and
    SQLite checkpointed and removed it itself) counts as gone, and the caller must re-read the plaintext store before the
    swap: that checkpoint may have written rows the export never saw. Any other refusal is raised at once. The library is
    never retried here (the gate it holds may be what the holder waits on, R741). ``look`` is called before every try and may raise: the
    holder may have written meanwhile (row 1678). Nothing is logged."""
    import time

    pause = sleep or time.sleep
    for attempt in range(SIDE_FILE_TRIES if retry else 1):
        if look is not None:
            look()
        try:
            os.unlink(path)
            return False
        except FileNotFoundError:
            if not retry:
                raise
            return True
        except OSError as refused:
            # imported only on a refusal, as the swap's own handler does: importing src.backup on every swap would load its
            # modules at a moment a caller may have redirected the data folder (they bind ``data_dir`` once, at import)
            from src.backup.merge import _file_is_locked

            if not retry or not _file_is_locked(refused) or attempt == SIDE_FILE_TRIES - 1:
                raise
        pause(SIDE_FILE_PAUSE_S)
    return False  # unreachable: the last attempt returns or raises


def _table_digests(conn) -> dict[str, str]:
    """One SHA-256 per table over its rows (row 1005): an UPDATE, or a DELETE beside an INSERT, changes it where a count would
    not. Rows are read in rowid order; a table without a rowid in the order of all its columns."""
    import hashlib

    names = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'article_fts%'"
        )
    ]
    out: dict[str, str] = {}
    for n in names:
        h = hashlib.sha256()
        try:
            rows = conn.execute(f'SELECT * FROM "{_quoted(n)}" ORDER BY rowid')  # noqa: S608  # nosec B608 # identifier from sqlite_master, quoted
            for row in rows:
                h.update(repr(row).encode())
        except Exception:  # noqa: BLE001  # a table WITHOUT ROWID: streamed, ordered by every column (the same order in both reads)
            h = hashlib.sha256()
            width = len(conn.execute(f'PRAGMA table_info("{_quoted(n)}")').fetchall())
            order = ", ".join(str(i) for i in range(1, width + 1))
            for row in conn.execute(f'SELECT * FROM "{_quoted(n)}" ORDER BY {order}'):  # noqa: S608  # nosec B608 # identifier from sqlite_master, quoted; column numbers
                h.update(repr(row).encode())
        out[n] = h.hexdigest()
    return out


def _plaintext_matches_export(p: Path, exported: Path, key: str) -> bool:
    """Row 1005 (R1010): after a side file vanished by itself (its holder closed, and SQLite checkpointed into the plaintext
    file), read the plaintext store again, read-only and immutable (so the read creates no ``-wal`` or ``-shm``), and
    compare every table's rows with the verified encrypted copy. False on any difference or any failure to read: the store
    then stays pending. Nothing of either read is logged."""
    try:
        # Row 1020 (R1015): through :func:`connect`, so with the standard library's SQLite, the one the app's own connections on
        # this plaintext store use; sqlcipher3 opens only the encrypted copy, which no other connection has open.
        plain = connect(p, read_only=True, immutable=True, check_same_thread=False)
        try:
            now = _table_digests(plain)
        finally:
            plain.close()
        enc = connect(exported, key=key, check_same_thread=False)
        try:
            return _table_digests(enc) == now
        finally:
            enc.close()
    except Exception:  # noqa: BLE001  # a failed read counts as a difference
        return False


def _store_seen(p: Path) -> tuple:
    """What a store looks like from outside (row 1005): the main file's size, modification time and header change counter
    (bytes 24-27, which a rollback-journal commit moves), and the ``-wal``'s size, an absent one counted as empty. Taken
    once the ``-wal`` was drained into the main file before the export, and again inside the window: any write by another
    connection in between changes one of them (a WAL commit grows the drained ``-wal``; a checkpoint writes the main file).

    Stated limit (round 2 reads of #2744): on a file system whose modification times are coarse (two seconds on FAT), a write by
    another program that commits into the ``-wal``, is checkpointed and has its ``-wal`` truncated back to empty, all within one
    tick and without changing the file's size, leaves this look unchanged (in WAL mode SQLite need not move the header counter).
    For the start-time library export, another program is shut out during the export by its exclusive lock; the gap is between
    the export's close and the swap, a short time in which such a write would also have to happen. Such a write is lost: it is
    in the plaintext file the swap retires (a later docket row closes this, coordinator 2026-12-19 13:14Z)."""
    st = os.stat(p)
    # Row 1072 (audit D3-10): read through the R789 reader, whose close never drops a lock a connection of this process holds
    with store_file(p) as f:
        f.seek(24)
        counter = f.read(4)
    try:
        wal = os.stat(str(p) + "-wal").st_size
    except FileNotFoundError:
        wal = 0
    return (st.st_size, st.st_mtime_ns, counter, wal)


def _drain_wal(p: Path) -> None:
    """Row 1005 (R1010): before the export of a store other than the library, move every committed ``-wal`` frame into the
    main file (SQLite's own TRUNCATE checkpoint, which keeps every row), so a ``-wal`` removed later holds nothing the export
    lacks. Refused, the store left pending, when another connection keeps the checkpoint from finishing."""
    # waits no longer than the side-file retries do (connect's default would wait 30 s, the custody append lock held meanwhile)
    import sqlite3

    try:
        conn = connect(p, check_same_thread=False, timeout=SIDE_FILE_TRIES * SIDE_FILE_PAUSE_S)
        try:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        # Row 1023: after a refusal inside the swap window (its side files already removed), SQLite can answer this checkpoint with
        # a raw "disk I/O error". Said in this tool's fixed words, never the driver's: the store stays pending, tried at the next
        # unlock. An operational refusal (busy, locked, I/O) is the in-use case; any other (a damaged file, not a database) is not
        # called "in use", it is said as a store that could not be read for the encryption (Opus read of #2706).
        log_failure(_LOG, f"the checkpoint before encrypting {p.name} was refused; it stays pending", exc, level=logging.WARNING)
        if _held_by_another(exc):
            raise EncryptToolError(sentence.said(_IN_USE_BEFORE_ENCRYPTING, name=p.name)) from None
        raise EncryptToolError(sentence.said(_SOURCE_UNREADABLE, name=p.name)) from None
    # busy == 1 with every frame copied (log == checkpointed) is a reader that kept the -wal from being TRUNCATED, not from being
    # copied: the main file then holds every committed row, and the fingerprint below sees any later write. Frames left uncopied
    # (or an answer that cannot be read) leave the store pending.
    if row is not None and row[0] != 0 and not (row[1] >= 0 and row[1] == row[2]):
        raise EncryptToolError(sentence.said(_IN_USE_BEFORE_ENCRYPTING, name=p.name))


#: Row 1023: the SQLite error names said as "in use": a busy or locked store, WAL recovery contention, and the I/O error a refusal
#: inside the swap window gives (reproduced: a holder open, its -shm removed, a TRUNCATE checkpoint answers SQLITE_IOERR_SHORT_READ;
#: the plain SQLITE_IOERR kept for builds that do not extend it). A truncated main file answers the same short read, so a damaged
#: store can still be said as in use (stays pending, the safe side). Every other ``SQLITE_IOERR_*`` (a disk, memory, mmap or lock
#: fault) is said as unreadable, and so are SQLITE_READONLY_DBMOVED / SQLITE_IOERR_VNODE (a file replaced under the connection: the
#: store stays pending either way, only the words differ).
_IN_USE_ERROR_NAMES = frozenset({"SQLITE_BUSY", "SQLITE_LOCKED", "SQLITE_PROTOCOL", "SQLITE_IOERR", "SQLITE_IOERR_SHORT_READ"})


def _held_by_another(exc: BaseException) -> bool:
    """Row 1023 (security read B of #2706): only a busy or locked store, or the I/O error SQLite answers after a refusal inside
    the swap window removed its side files, is said as in use; a read-only or unopenable store is not (it would never be "tried
    again" with any other result), and neither is a failing disk or low memory (the other I/O codes: Opus reads A and B of the
    final head). WAL recovery contention (SQLITE_PROTOCOL) is in use. Read from SQLite's own error name, else from its fixed
    message; the message fallback (an error with no name) cannot tell the I/O codes apart, so it leans to "in use" for any disk I/O
    error, the side that keeps the store pending."""
    name = str(getattr(exc, "sqlite_errorname", "") or "")
    if name:
        return name in _IN_USE_ERROR_NAMES or name.startswith(("SQLITE_BUSY_", "SQLITE_LOCKED_"))
    text = str(exc).lower()
    return any(said in text for said in ("database is locked", "database table is locked", "locking protocol", "disk i/o error"))


def _main_file_digest(p: Path) -> str:
    """SHA-256 of the main file's bytes (R1013 (ii)): unlike a size or a time, it cannot miss a page changed in place."""
    import hashlib

    h = hashlib.sha256()
    with store_file(p) as f:  # row 1072: the R789 reader, as above
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _export_drained(p: Path, enc_tmp: Path, key: str, seen: tuple, *, direct: bool = False, copy: bool = False) -> None:
    """R1013 (amends R1012 (1)) and R1015 (row 1020): the export of a store other than the library, after the drain. The -wal must
    be absent or empty just before the copy; the export then reads a private copy the standard library made of the store
    (:func:`~src.database.connect.private_plain_copy`), never the store itself; the main file's bytes are hashed before and after,
    and any difference, a -wal that is no longer empty, or a copy that fails refuses: the store stays pending, the partial copy is
    removed by the caller, the plaintext is never written."""
    from sqlcipher3.dbapi2 import (
        DatabaseError as CipherDatabaseError,  # the class only: this module opens nothing through it
    )

    changed = EncryptToolError(sentence.said(_CHANGED_WHILE_ENCRYPTING, name=p.name))
    try:
        wal = os.stat(str(p) + "-wal").st_size
    except FileNotFoundError:
        wal = 0
    if wal != 0:  # a reader kept the drained -wal from being emptied, or a frame came since
        raise EncryptToolError(sentence.said(_IN_USE_BEFORE_ENCRYPTING, name=p.name))
    before = _main_file_digest(p)
    try:
        _export(p, enc_tmp, key, direct, copy)
    except NotProvenQuiet:
        raise EncryptToolError(said_not_proven_quiet(p.name)) from None
    except (ExportSourceUnreadable, CipherDatabaseError) as failed:  # never said in the driver's words
        if _main_file_digest(p) != before or _store_seen(p) != seen:
            raise changed from None  # the store was written meanwhile
        if isinstance(failed, ExportSourceUnreadable):  # its fixed words, said as this tool's own refusal
            raise EncryptToolError(sentence.said(_SOURCE_UNREADABLE, name=p.name)) from None
        raise EncryptToolError(sentence.said(_COPY_NOT_WRITTEN, name=p.name)) from None  # e.g. the drive is full
    if _main_file_digest(p) != before or _store_seen(p) != seen:
        raise changed


#: Row 1017: the encrypted copy failed while the store stayed as it was (a full drive, a write error): not called a change.
_COPY_NOT_WRITTEN = "{name} could not be encrypted: its encrypted copy could not be made; it stays unencrypted and is tried again at the next unlock"

#: Row 1017: connect.EXPORT_SOURCE_UNREADABLE, word for word (said here as this tool's own refusal; a test keeps them equal).
_SOURCE_UNREADABLE = "{name} could not be copied for encryption, so it was not encrypted and stays as it is"

_IN_USE_BEFORE_ENCRYPTING = (
    "{name} is in use by another connection; it stays unencrypted and is tried again at the next unlock"
)
_CHANGED_WHILE_ENCRYPTING = (
    "{name} changed while it was being encrypted (another connection wrote to it); it stays unencrypted and is "
    "tried again at the next unlock"
)


_EXPORTS_LOCK = threading.Lock()
_EXPORTS_RUNNING = 0


@contextmanager
def _exporting() -> Iterator[None]:
    """Row 1048 (R1039 (2)): counts the encrypted exports running in this process, each of which writes a ``<store>.enc-<time>``
    copy; the Delete button for a leftover of that shape refuses while one runs."""
    global _EXPORTS_RUNNING
    counted = False
    try:
        with _EXPORTS_LOCK:
            _EXPORTS_RUNNING += 1
            counted = True
        yield
    finally:
        if counted:
            with _EXPORTS_LOCK:
                _EXPORTS_RUNNING -= 1


def export_running() -> bool:
    """Whether an encrypted export (the step that writes ``<store>.enc-<time>``) is running in this process."""
    with _EXPORTS_LOCK:
        return _EXPORTS_RUNNING > 0


def _export(p: Path, enc_tmp: Path, key: str, direct: bool, copy: bool = False) -> None:
    """The encrypted copy: through the private copy (row 1020), or, ``direct`` (row 1021), from the store itself while proven quiet;
    ``copy`` (row 1497): from a leftover copy itself, read-only."""
    if copy:
        reencrypt_leftover_copy(p, enc_tmp, key)
    elif direct:
        reencrypt_direct(p, enc_tmp, key)
    else:
        reencrypt_plain_to(p, enc_tmp, key)


def _own_check(own, p: Path, enc_tmp: Path, key: str) -> bool:
    """:func:`_plaintext_matches_export` inside ``own`` (row 1021: at a start asked to encrypt, the app's own closed reads)."""
    with own():
        return _plaintext_matches_export(p, enc_tmp, key)


def _holds_bytes(path: Path, unreadable: bool) -> bool:
    try:
        return path.stat().st_size > 0
    except FileNotFoundError:
        return False
    except OSError:
        return unreadable


def _export_and_swap(
    p: Path, key: str, ts: str, library: bool, removed: list[str], *, direct: bool = False,
    pinned: Pinned | None = None, snapshot: Path | None = None, noted: list[str] | None = None, copy: bool = False,
) -> tuple[bool, Path | None]:
    """Export, verify and swap (the body of :func:`encrypt_database`). ``removed`` collects the side files removed inside the window.
    Returns ``(True, the replaced file's second name or None)`` once the swap is made; raises otherwise."""
    from src import sqlite_opens

    pinned = pinned or _pinned(p)
    enc_tmp = p.with_name(p.name + f".enc-{ts}")
    own = sqlite_opens.own_opens if direct else nullcontext  # row 1021: this call's own opens, each closed again
    from src.database.enc_leftover import export_held

    with ExitStack() as run_held:  # row 1107: a Delete in any process refuses this copy for the whole run
        try:
            run_held.enter_context(export_held(enc_tmp))
        except OSError as exc:
            # row 1107: no sidecar, no run: without it a Delete would have only the time window to go by. The OS's words name a path.
            log_failure(_LOG, f"the run lock beside {p.name} could not be made; it was not encrypted", exc, level=logging.WARNING)
            raise EncryptToolError(sentence.said(_SOURCE_UNREADABLE, name=p.name)) from None
        try:
            seen = None
            if not library:  # the library keeps its gates (R741); another store has none that holds an outside connection
                with own():
                    _drain_wal(p)
                    seen = _store_seen(p)
                    # a commit between that drain and that look would be inside ``seen``: a second drain moves it into the main file,
                    # which the look below then sees (an empty -wal drains without writing anything)
                    _drain_wal(p)
                if _store_seen(p) != seen:
                    raise EncryptToolError(sentence.said(_CHANGED_WHILE_ENCRYPTING, name=p.name))
            # R1062 as amended 2026-12-19: at a start asked to encrypt, the library as it was just before its export; looked at again
            # just before the swap, so a write another process makes once the export's lock is let go of refuses (it would land in
            # the plaintext file the swap retires)
            direct_seen = _store_seen(p) if direct and library else None
            if seen is None:
                try:
                    _export(p, enc_tmp, key, direct)
                except (NotExclusive, WalNotEmpty):  # another process has it open, or wrote to it since the fold
                    if library:
                        raise AtStartRefused(AT_START_OTHER_PROGRAM) from None
                    raise EncryptToolError(said_not_proven_quiet(p.name)) from None
                except NotProvenQuiet:  # row 1021: refused before any file was made
                    raise EncryptToolError(said_not_proven_quiet(p.name)) from None
                except ExportSourceUnreadable:  # row 1017: its fixed words, said as this tool's own refusal
                    raise EncryptToolError(sentence.said(_SOURCE_UNREADABLE, name=p.name)) from None
            else:
                _export_drained(p, enc_tmp, key, seen, direct=direct, copy=copy)

            with own():  # row 1021: the app's own check, closed again, never leaves the store unproven for a retry at this start
                src = connect(p, check_same_thread=False)
                try:
                    if copy and src.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        # row 1497: a damaged file can hold rows SQLite no longer reaches; both counts would miss them and agree
                        raise EncryptToolError("the copy did not pass its check; it is untouched")
                    want = _table_counts(src)
                finally:
                    src.close()
            chk = connect(enc_tmp, key=key, check_same_thread=False)
            try:
                ok = chk.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                got = _table_counts(chk)
            finally:
                chk.close()
            if not ok or got != want:
                if direct_seen is not None and _store_seen(p) != direct_seen:  # another program wrote to it since the export began
                    raise AtStartRefused(AT_START_OTHER_PROGRAM)
                raise EncryptToolError(
                    f"verification failed on {p.name} (quick_check={ok}, counts match="
                    f"{got == want}); the original file is untouched"
                )
            if copy:  # row 1497: the copy may be all there is, so its encrypted form is on the disk before it takes the name
                with open(enc_tmp, "rb+") as fh:
                    os.fsync(fh.fileno())
                    drive_flush(fh.fileno())
            wal = p.with_name(p.name + "-wal")

            retired = _retired_name(p, ts)
            from src.backup import own_net
            from src.database.at_rest_state import probes_held
            from src.database.shut_out import (
                OPEN_ELSEWHERE,
                LibraryOpenElsewhere,
                others_shut_out,
                replace_unless_held,
                seen_as,
                still_as,
            )

            try:
                # Row 149: no status probe holds a connection on the store while it is swapped (on Windows it would refuse the replace);
                # held around the swap only, never the export, so a status read waits a moment at most.
                # Row 1678: no other PROCESS either, from before anything goes until a minute after the replace.
                with probes_held(), _library_window(enc_tmp) if library else nullcontext(), others_shut_out(p) as others:
                    store_was, log_was = seen_as(p), seen_as(wal)

                    def log_unchanged() -> None:
                        if _holds_bytes(wal, unreadable=True) and not still_as(wal, log_was):
                            raise EncryptToolError(sentence.said(_CHANGED_WHILE_ENCRYPTING, name=p.name))

                    if seen is not None and _store_seen(p) != seen:  # row 1005: another connection wrote since the drain
                        raise EncryptToolError(sentence.said(_CHANGED_WHILE_ENCRYPTING, name=p.name))
                    if direct_seen is not None and _store_seen(p) != direct_seen:  # written since the export began
                        raise AtStartRefused(AT_START_OTHER_PROGRAM)
                    if not pinned.holds():  # row 1505: before anything goes; asked again just before the replace
                        raise EncryptToolError(STORE_MOVED)
                    # Row 1497: from here until the replace, a stop may leave the copy made before as the only complete one. Said on
                    # disk first, so a kill or a power cut cannot lose it; no note, no step.
                    at_risk = snapshot is not None and _holds_bytes(wal, unreadable=True)
                    if snapshot is not None and at_risk:
                        if not own_net.note_complete_copy(snapshot.name):
                            from src.database.encrypt_segments import PINS_NOT_WRITTEN

                            raise EncryptToolError(PINS_NOT_WRITTEN)
                        if noted is not None:
                            noted.append(snapshot.name)
                    vanished = False
                    others.again()  # the looks above open and close the file, which drops the lock
                    for suffix in ("-wal", "-shm"):
                        stale = p.with_name(p.name + suffix)
                        # the guard-clause form, not ``if stale.exists(): stale.unlink()``: a loop whose body ends in a bare ``if`` has its back-edge
                        # outside the exception table of the ``try`` around it on CPython 3.13 (R163; tests/test_gates_survive_an_interrupt.py)
                        if not stale.exists():
                            continue
                        if _unlink_side_file(stale, retry=not library, look=None if library else log_unchanged):
                            vanished = True
                            continue
                        removed.append(suffix)
                    if vanished and not _own_check(own, p, enc_tmp, key):
                        raise EncryptToolError(sentence.said(_CHANGED_WHILE_ENCRYPTING, name=p.name))
                    if not library and wal.exists():  # a connection opened and wrote after the side files went
                        raise EncryptToolError(sentence.said(_CHANGED_WHILE_ENCRYPTING, name=p.name))
                    if not pinned.holds():
                        raise EncryptToolError(STORE_MOVED_LOG_REMOVED if "-wal" in removed else STORE_MOVED)
                    retired = _link_retired(p, retired)
                    if copy and retired is None:  # row 1497: without it, the replace would remove the only unencrypted copy for good
                        raise CopyCannotBeUndone("no second name for the copy")

                    def look_again() -> None:
                        others.again()
                        # Windows, where the lock step does nothing: opened and written since, by a program still there or gone again
                        if _holds_bytes(wal, unreadable=True) or not still_as(p, store_was):
                            if library:
                                raise LibraryOpenElsewhere
                            raise EncryptToolError(sentence.said(_CHANGED_WHILE_ENCRYPTING, name=p.name))

                    try:
                        look_again()
                        replace_unless_held(lambda: os.replace(enc_tmp, p), p, look_again)  # atomic on the same filesystem
                        if snapshot is not None and at_risk:
                            own_net.note_complete_copy(snapshot.name, False)
                        note_replaced()  # row 148: a lane connection on the old file is refused at its next statement
                        if library:
                            # R856 (3): the library file was replaced, so no pending source delete the record names may match it again
                            # (a later file given the old inode could otherwise). Never raises.
                            from src.database import at_rest_state

                            main = pinned.given  # the record lies beside the name the app uses
                            at_rest_state.drop_pending_delete(main, at_rest_state.pending_delete_nonces(main))
                    except (OSError, LibraryOpenElsewhere, EncryptToolError):
                        _drop_name(retired)  # only the second NAME goes: the plaintext file is still the library under its own name
                        raise
            except LibraryOpenElsewhere:
                if copy:
                    raise EncryptToolError(OPEN_ELSEWHERE) from None
                raise _open_elsewhere(p, library, direct, _held_words(removed)) from None  # the words name the snapshot this run made
            except OSError as refused:
                # Windows: a request of this app or another program still had the file open (R741, row 145). No retry here: the gate this
                # holds may be what that request waits on. Fixed words, the chain cut (the OS's text names a path). ONLY for the library:
                # the words name the library file and say it was not encrypted, which is true only for the corpus, the FIRST store
                # ``encrypt_all`` encrypts. A later store (the custody log, a lane) refused after the corpus became ciphertext keeps the
                # error it always raised, never a sentence that would tell the operator nothing was encrypted.
                from src.backup.merge import _file_is_locked

                if not library or not _file_is_locked(refused):
                    raise
                raise EncryptToolError(_held_words(removed)) from None
        finally:
            enc_tmp.unlink(missing_ok=True)
        return True, retired


#: The two refusals of a swap Windows would not allow because the library file was still open (R741, row 145). FIXED words (keyed in every
#: locale; the page translates the detail it is given), each true at the step it is given: before any log file went, the file and its log
#: are as they were; after one went, the file was still not replaced but "untouched" would no longer be true, and the snapshot made just
#: before is the complete copy.
HELD_UNTOUCHED = (
    "A request of this app or another program was still using the library file, so it was not encrypted. The original file is untouched, "
    "and the plaintext snapshot made just before (pre-encrypt-…) is kept too. Try again when the app is idle."
)
HELD_LOG_REMOVED = (
    "A request of this app or another program was still using the library file, so it was not encrypted. The library file itself was not "
    "replaced, but its write-ahead log was already removed, so the plaintext snapshot made just before (pre-encrypt-…) is the complete copy. "
    "Try again when the app is idle."
)


def _held_words(removed: list[str]) -> str:
    # Only the ``-wal`` carries saves; a removed ``-shm`` is an index SQLite rebuilds, so the file is still whole without it.
    return HELD_LOG_REMOVED if "-wal" in removed else HELD_UNTOUCHED


@contextmanager
def _library_window(enc_tmp: Path) -> Iterator[None]:
    """The window in which the library's name is moved onto the encrypted copy: connections made before it are refused from here on,
    and the log names about to be removed are announced (``disk_changing``) so a replace that fails after that point does not give the
    earlier connections their validity back. A window that cannot be had (a connection still being opened after its wait) is a named
    refusal before anything was touched."""
    from src.database import library_generation
    from src.database.shut_out import LibraryOpenElsewhere

    try:
        with library_generation.swap_window(enc_tmp):
            library_generation.disk_changing()
            yield
    except LibraryOpenElsewhere:  # its own words, said by the caller
        raise
    except library_generation.LibraryBusy:
        raise EncryptToolError(
            "a connection to the library was still being opened, so the file was not replaced; the original file is untouched"
        ) from None


#: The second name a replaced plaintext store carries between the swap and its overwrite (``<store>.replaced-<time>``).
RETIRED_INFIX = ".replaced-"


def _retired_name(p: Path, ts: str) -> Path | None:
    return p.with_name(f"{p.name}{RETIRED_INFIX}{ts}")


def _link_retired(p: Path, retired: Path | None) -> Path | None:
    """A second name for the plaintext file, made just before the replace, so that once the encrypted copy has taken the library's
    name the replaced file can still be reached and overwritten (R742: the replaced file goes through the secure-delete path rather
    than being left to the free space). A file system that cannot link (FAT) or a refusal gives no second name: the encryption goes
    on, and the report says the replaced file was not overwritten."""
    if retired is None:
        return None
    try:
        os.link(p, retired)
    except OSError:
        return None
    return retired


def _drop_name(retired: Path | None) -> None:
    if retired is None:
        return
    try:
        os.unlink(retired)
    except OSError:
        _LOG.warning("encrypt: a second name of the library file could not be removed")


def _open_elsewhere(p: Path, library: bool, direct: bool, words: str) -> EncryptToolError:
    """The refusal for another program on the store; ``words`` for the library, any other store is said by name and tried again at the next
    unlock."""
    if not library:
        refused = EncryptToolError(sentence.said(_IN_USE_BEFORE_ENCRYPTING, name=p.name))
        refused.oo_snapshot_unsaid = True  # these words name no copy, so none is kept (:func:`encrypt_database`)
        return refused
    return AtStartRefused(AT_START_OTHER_PROGRAM) if direct else EncryptToolError(words)


def _shred_retired(retired: Path | None, pinned: Pinned) -> bool:
    """Overwrite and remove the replaced plaintext file through the crypto-erase path. True only when every byte was overwritten.
    The overwrite is defence in depth only (SSDs and copy-on-write file systems may keep old blocks); the pre-encrypt snapshot
    beside the store is a separate, deliberate plaintext copy that the operator deletes."""
    if retired is None:
        return False
    if not pinned.is_the_file(retired):  # row 1505: never another file that took the name
        _LOG.warning("encrypt: the replaced plaintext file is no longer under its second name, so it was not overwritten")
        return False
    from src.database.shut_out import lock_again
    from src.safety.crypto_erase import _NotThePinned, _shred

    try:
        _seen, overwritten, unlinked = _shred(retired, keyed=False, pin=pinned.file)  # R839/R840: a second name is never written through (said as not overwritten)
    except _NotThePinned:
        _LOG.warning("encrypt: the replaced plaintext file is no longer under its second name, so it was not overwritten")
        return False
    finally:
        lock_again()  # row 1678: the overwrite opened and closed the replaced file, which let its lock go
    if not unlinked:
        _LOG.warning("encrypt: the replaced plaintext file could not be removed after its overwrite")
    return bool(overwritten)


class CopyCannotBeUndone(EncryptToolError):
    """The drive gives a file no second name (FAT, exFAT), so a failure after the replace could not be undone: refused before it."""


def encrypt_copy(path: Path, key: str, ident: tuple[int, int]) -> str:
    """Row 1497, second part: encrypt ONE leftover copy of a database in place, under the same name. ``ident`` is the file the person
    chose. Returns what became of the replaced plaintext: ``whole`` (overwritten, then deleted), ``partial`` (deleted, not overwritten whole)
    or ``left`` (it may still be there under its second name, ``<name>.replaced-<time>``).

    The steps are a store's own (:func:`_export_and_swap`: the encrypted copy is made, checked and compared before it takes the name),
    with no plaintext snapshot and no private plaintext copy. So the copy is the only one there is: a file that does not pass SQLite's quick check is
    refused, and so is a drive that gives no second name; the new file is flushed before it takes the name, its folder before the old
    bytes are overwritten, and where a folder cannot be flushed (Windows) the old file is deleted and not
    overwritten. A read-back that fails puts the original back. Raises, with the file as it was, when anything refuses."""
    from src.custody.keyfile import flush_key_folder

    passphrase_bytes(key, error=EncryptToolError)
    pinned = _pinned(path)
    if pinned.linked or pinned.other_names or pinned.file != ident:
        raise EncryptToolError(STORE_MOVED)
    size = path.stat().st_size
    needed = size + size // 10 + 64 * 1024 * 1024  # the encrypted copy, with a margin
    if (free := _disk_free(path.parent)) < needed:  # row 1678: the copy encrypted just before may still have been held
        from src.database.shut_out import wait_for_space

        wait_for_space(path.parent, needed - free)
    if _disk_free(path.parent) < needed:
        raise EncryptNoRoom("no room for the encrypted copy")
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    with _exporting():
        _swapped, retired = _export_and_swap(path, key, ts, False, [], pinned=pinned, copy=True)
        try:
            _table_counts_safe(path, key)
        except BaseException as exc:
            try:
                if retired is None or not pinned.is_the_file(retired):
                    raise OSError("the unencrypted copy is no longer under its second name")
                os.replace(retired, path)
            except OSError as stuck:
                log_failure(_LOG, "an unencrypted copy could not be put back; it keeps its second name", stuck, level=logging.WARNING)
                if isinstance(exc, Exception):
                    return "left"
            raise
        if not flush_key_folder(path.parent, "encrypted copy"):
            _drop_name(retired)
            done = "partial"
        else:
            done = "whole" if _shred_retired(retired, pinned) else "partial"
        return "left" if retired is not None and os.path.lexists(retired) else done


def dispose_lane_engines() -> None:
    """Close any lane pool: the store swap replaces the file underneath, and a cached engine would go on using a handle to the
    replaced one. Never raises."""
    try:
        from src.versioned.store import dispose_all as _dispose_lanes

        _dispose_lanes()
    except Exception as exc:  # noqa: BLE001 - never let bookkeeping block the encryption
        log_failure(_LOG, "could not dispose the lane engines before encrypting", exc, level=logging.WARNING)


#: A store already encrypted that the key does not open: it is not the operator's passphrase's store, and nothing here may treat it
#: as done (R742: a store is recorded only once it reads back with the key).
#: R821: the header alone never says "encrypted": a store this key does not open may be under another passphrase, or not a database.
NOT_THIS_KEY = "a store does not open with this passphrase (it may be encrypted with another one, or damaged), so it was left as it is"
#: Row 154: the same check met a store another program holds: its key was never checked, so it is not called "not this passphrase".
ALREADY_ENCRYPTED_IN_USE = (
    "a store looks encrypted, but another program is using it right now, so it could not be checked with the passphrase; "
    "it was left as it is, try again in a moment"
)


def encrypt_store(
    name: str,
    path: Path,
    key: str,
    *,
    main: Path | None = None,
    library: bool = False,
    on_swapped: Callable[[], object] | None = None,
    keep_snapshot_on_failure: bool = True,
    at_start: bool = False,
) -> dict:
    """One store's step: encrypt it (idempotent: an already-encrypted store is skipped), read it back with the key, and only then
    add it to the at-rest record (R742). An absent store is skipped and not recorded. The custody log is swapped holding its own
    append lock: its appends are serialised there, not on the write gate, so no append runs while the file is replaced. A log a
    caller opened BEFORE the swap and keeps open checks the identity of its file under that same lock before it reads the tail
    and before it writes, and is refused (row 148, ``file_identity``); a lane connection from before the swap is dropped at
    checkout and refused at commit. The exclusive window and the wait for work in flight that both callers take make such a
    connection unlikely in the first place."""
    from src.database import at_rest_state

    # Row 323 / R793: room for this store's three copies (row 1020), checked before ANY file is made for it. An absent or empty store, or one whose
    # header reads as encrypted, is skipped below and needs no room; a header that could NOT be read is checked too (fail closed:
    # ``encrypt_database`` reads it again, and a second read that says plaintext would otherwise copy it with no check at all).
    pinned = _pinned(Path(path)) if Path(path).is_symlink() else None  # row 1505: the link looked up once, for the whole step
    p = pinned.real if pinned is not None else Path(path)
    # Row 1021 (R1062): at the next start, a store no standard-library connection of this process is proven to have open is read
    # directly (two copies); one that is not proven takes the row 1020 path (three copies), and the library itself is refused then.
    direct = False
    if at_start and p.is_file():
        from src import sqlite_opens

        direct = sqlite_opens.proven_closed(p)
        if not direct and library:
            raise EncryptToolError(said_not_proven_quiet(p.name))
    if p.is_file() and p.stat().st_size > 0 and is_encrypted_file(p) is not True:
        refused = room_refusal(name, p, copies=2 if direct else 3)
        if refused is not None:
            raise EncryptNoRoom(refused)
    if name == "custody":
        from src.custody.log import _APPEND_LOCK

        guard: AbstractContextManager[object] = _APPEND_LOCK
    elif name == "anchors":  # row 1497: the book's own lock, so no root is written while its file is replaced
        from src.custody.anchor import BOOK_LOCK

        guard = BOOK_LOCK
    else:
        guard = nullcontext()
    marks: dict = {}
    with guard:
        report = encrypt_database(
            path, key, library=library, on_swapped=on_swapped, keep_snapshot_on_failure=keep_snapshot_on_failure, marks=marks,
            direct=direct, **({"pinned": pinned} if pinned is not None else {}),
        )
    if report.get("skipped") == "file does not exist":
        return report
    # Security reads (row 400): the file's identity taken BEFORE the keyed read that proves it (the read-back of a fresh encryption,
    # or the check below), compared again when the record is written; one that could not be taken binds nothing.
    expect = marks.get("before_read") if "before_read" in marks else at_rest_state._mark(Path(path))
    if report.get("skipped") == "already encrypted":
        from src.database.connect import StoreHeldError

        try:
            _table_counts_safe(Path(path), key)
        except StoreHeldError:
            raise EncryptToolError(ALREADY_ENCRYPTED_IN_USE) from None
        except Exception:  # noqa: BLE001 - any other failure to read it with this key means it is not this key's store
            raise EncryptToolError(NOT_THIS_KEY) from None
    at_rest_state.record_encrypted(name, main, expect=expect)
    return report


#: The words when the library was encrypted and at least one other store was not (R742). The key is already held, so the app goes
#: on with the encrypted library; the stores left are finished at the next unlock, or by pressing the encrypt button again now.
PARTIAL = (
    "The library is now encrypted with this passphrase and stays open with it: keep the passphrase, it is required at every start. "
    "Some other stores could not be encrypted yet and are still unencrypted; they are finished at the next unlock, or press "
    "the encrypt button again now. Settings shows which."
)


class EncryptPartial(EncryptToolError):
    """The library is encrypted and the key is held, but ``pending`` stores are still plaintext (R742). ``reasons`` are the room
    refusals among them (row 323, R793), each its own fixed sentence, said after the partial words."""

    def __init__(self, pending: list[str], reasons: list[str] | None = None) -> None:
        self.reasons = list(reasons or ())
        super().__init__(" ".join([PARTIAL, *self.reasons]))
        self.pending = list(pending)


def _table_counts_safe(p: Path, key: str) -> dict:
    conn = connect(p, key=key, check_same_thread=False)
    try:
        return _table_counts(conn)
    finally:
        conn.close()


def _still_plaintext(rows: list[tuple[str, Path]]) -> list[str]:
    """The stores whose header reads as plaintext. Its own function for the same reason as :func:`_encrypt_the_rest`."""
    return [name for name, path in rows if is_encrypted_file(path) is False]


#: A later store's fixed refusals the person is told, beside which stores were not done.
_SAID_TO_THE_PERSON = (LINK_NOT_FOLLOWED, STORE_MOVED, STORE_MOVED_LOG_REMOVED)


def _encrypt_the_rest(
    rows: list[tuple[str, Path]], key: str, main: Path, reports: dict, reasons: list[str], *, at_start: bool = False
) -> list[str]:
    """Each store after the library is its own step; one that fails stays plaintext and is named, and the others go on.

    A function of its own so the loop has no ``with`` around it in its own scope (tests/test_database_loop_heads_are_classified.py): an
    interrupt landing on its back-edge leaves this frame normally, and ``encrypt_all``'s ``write_lock`` is released by its own ``with``."""
    pending: list[str] = []
    for name, path in rows:
        try:
            # row 1021: at start a failed store leaves no plaintext snapshot behind (it would eat the room the next try needs)
            reports[name] = encrypt_store(name, path, key, main=main, at_start=at_start, keep_snapshot_on_failure=not at_start)
        except EncryptNoRoom as refused:
            # R793: said to the operator, in its fixed words (no path, no key), beside which stores were not done.
            _LOG.warning("the %s store was not encrypted yet: no room for its copies, or the room was not read; it stays pending", name)
            reasons.append(str(refused))
            pending.append(name)
        except SnapshotLeftOnDisk as left:
            # R794: an unfinished plaintext copy that could not be removed is said to the operator, with its path, never only logged.
            _LOG.error("the %s store was not encrypted yet: an unfinished plaintext copy is still on disk; it stays pending", name)
            reasons.append(str(left))
            pending.append(name)
        except Exception as exc:  # noqa: BLE001 - a later store's failure must not hide that the library is encrypted
            log_failure(_LOG, f"the {name} store could not be encrypted yet; it stays pending", exc, key, level=logging.WARNING)
            if isinstance(exc, EncryptToolError) and str(exc) in _SAID_TO_THE_PERSON and str(exc) not in reasons:
                reasons.append(str(exc))  # row 1505: its fixed words say what to do, and no retry helps before it is done
            pending.append(name)
    return pending


def encrypt_all(key: str, *, on_library_encrypted: Callable[[], object] | None = None, at_start: bool = False) -> dict:
    """Encrypt EVERY at-rest store under THE one passphrase (design D6).
    The caller disposes the engine before and re-opens after.

    ``at_start`` (row 1021, R1062): the encryption at the next start, before any engine opened: each store proven quiet is read
    directly, with no private copy (see :func:`encrypt_store`). A library with parts is not encrypted this way (refused, unchanged).

    THE LIST IS THE FEATURE, and it is the part that rots. This function enumerated
    the corpus and the custody log for as long as those were the only two databases.
    The versioned-source LANES (``wiki.db`` / ``law.db`` / ``osm.db``) are encrypted
    stores too, and left out they would survive "Encrypt my store" untouched: the
    operator consents, the corpus becomes ciphertext, and the lane stays plaintext on
    disk FOREVER — every later open takes ``connect()``'s plaintext branch, which never
    consults the passphrase at all. The lane holds which sources the operator tracks,
    which is exactly the selection Q1005 = a says is as revealing as the data.

    So the lanes are read from the REGISTRY (``src.versioned.lanes``) rather than listed
    here, and an absent lane is skipped rather than created — ``encrypt_database``
    already reports ``skipped`` for a file that does not exist, which is how the custody
    log has always been handled.

    Held under the single-writer gate (audit finding 2026-07-17): encrypt_database
    reads the live file through a RAW sqlcipher3/sqlite3 connection, not the ORM
    session the gate's flush/commit events watch, so without an EXPLICIT hold a
    concurrently-committing scraper could write new rows into the plaintext file
    AFTER the encrypted copy is built but BEFORE the atomic swap -- those rows
    would be silently discarded when the swap lands. The gate makes every other
    writer QUEUE (never error) for the duration, exactly its documented purpose;
    holding it across this one-time, user-consented, non-hot-path operation is
    the safe tradeoff over risking silent data loss.
    """
    from src.api.unlock import main_db_path
    from src.database import at_rest_state
    from src.database.writer import write_lock

    # First of all, before the gate is taken and before any store is looked at: a key that cannot be written as text is refused
    # with fixed words (``encrypt_database`` asks again, for its own callers).
    passphrase_bytes(key, error=EncryptToolError)
    main = main_db_path()
    if main is None:
        raise EncryptToolError("non-SQLite backend: the at-rest layer does not apply")
    # Every store where the app opens it (row 1619: the lanes in the data folder, also when ``DATABASE_URL`` puts the corpus elsewhere).
    # ``at_rest_state.stores`` is the one list, shared with the status and the finish, so the three can never disagree about a file.
    rows = at_rest_state.stores(main)
    reports: dict = {}
    from src.database import encrypt_segments, segment_open

    with write_lock(), ExitStack() as held:
        parts: list = []
        if at_start and _library_has_parts(main):  # row 1021: not offered for a library with parts; nothing is changed
            raise EncryptToolError(AT_START_NOT_WITH_PARTS)
        if _library_has_parts(main):  # looked at under the gate: a part made just before is seen
            try:
                held.enter_context(segment_open.exclusive_files())
            except segment_open.SegmentError:
                raise EncryptToolError(encrypt_segments.PARTS_BUSY) from None
            # R872 step 0, before the shared file is touched: every part checked, room checked, plaintext parts pinned.
            parts = encrypt_segments.prepare(main, key)
        return _encrypt_all_locked(rows, key, main, reports, on_library_encrypted, parts, at_start=at_start)


#: Row 1021: the encryption at the next start is not made for a library with parts (their own path needs three copies).
AT_START_NOT_WITH_PARTS = (
    "The library was not encrypted at this start: it has parts, which are encrypted only from Settings. Nothing was changed."
)


def _parts_pending(parts: list) -> list[str]:
    from src.database.encrypt_segments import store_name

    return [store_name(p.seg.seg_no) for p in parts if p.pin is not None]


def _library_has_parts(main: Path) -> bool:
    """Whether a part file lies in the corpus folder (one directory listing; nothing opened)."""
    from src.database import segment_open

    try:
        return bool(segment_open.segment_files_present())
    except Exception:  # noqa: BLE001 - looked at closely by prepare(), which refuses what it cannot read
        return True


def _encrypt_all_locked(
    rows: list, key: str, main: Path, reports: dict, on_library_encrypted: Any, parts: list, *, at_start: bool = False
) -> dict:
    # The corpus FIRST, alone: a failure here leaves every store as it was (nothing is encrypted yet), so it is raised as before.
    name, path = rows[0]
    # R742: the key is held the moment the library is ciphertext (``on_swapped``, before its read-back), so whatever happens next
    # the app goes on with the library it can open, never keyless against an encrypted file. A library already encrypted (the
    # retry) hands it over once it has read back with the key.
    handed: list[int] = []

    def _hand() -> None:
        handed.append(1)
        if on_library_encrypted is not None:
            on_library_encrypted()

    try:
        reports[name] = encrypt_store(
            name, path, key, main=main, library=True, on_swapped=_hand, keep_snapshot_on_failure=not at_start, at_start=at_start
        )
    except Exception as exc:
        if not handed:
            raise  # nothing was swapped: every store is as it was, raised as before
        # The library IS ciphertext and the key is held, but it did not read back: the other stores are left for the next
        # unlock (or the encrypt button), and the caller takes the partial path (the keyed pool, the plaintext serves retired).
        log_failure(_LOG, "the library is encrypted but did not read back with the key", exc, key, level=logging.WARNING)
        raise EncryptPartial(_parts_pending(parts) + _still_plaintext(rows[1:])) from None
    if not handed:
        _hand()
    dispose_lane_engines()
    reasons: list[str] = []
    pending: list[str] = []
    if parts:
        from src.database import encrypt_segments

        pending += encrypt_segments.run(parts, key, main, reports, reasons)  # R872: each part, after the shared file
    pending += _encrypt_the_rest(rows[1:], key, main, reports, reasons, at_start=at_start)
    from src.custody.wrap_keys import KEYS_LEFT, wrap_all

    keys = reports["signing keys"] = wrap_all(key)  # row 1497: said before the person confirmed; one that fails is as it was
    if keys["left"]:
        reasons.append(KEYS_LEFT)
    if pending:
        raise EncryptPartial(pending, reasons)
    return reports
