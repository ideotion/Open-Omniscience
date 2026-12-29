"""
The ONE SQLite connection factory: every database open in the app goes here.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Design (docs/design/DB_RELIABILITY_02_DESIGN.md §4, maintainer-ruled):
the working database file is SQLCipher-encrypted BY DEFAULT, unlocked at app
start by THE passphrase — one stable secret, no recovery, no decryption
alternative (the maintainer's recorded rationale: the corpus is
reconstitutable from the web; a lost passphrase costs re-collection time,
not unique data — a premise that EXPIRES when newsletters ship).

Honesty rules implemented here:
  * Encryption state is a property of the FILE (header check), never an
    assumption. A plaintext file opens plaintext (with the state reported by
    doctor) — there is no lock screen over a plaintext file.
  * Wrong passphrases fail LOUDLY (SQLCipher's HMAC check) — never garbage.
  * Threat model, stated wherever this surfaces: an encrypted file protects
    a seized/off machine or a copied file. It cannot protect a compromised
    running session (the key lives in this process's memory after unlock).

Cross-key copies: SQLCipher's backup API only works between same-key
databases (verified empirically in the PR-E sandbox); crossing the boundary
requires ``sqlcipher_export``. The two snapshot helpers below are therefore
INTENTIONAL: ``snapshot_preserving`` for safety nets and working copies
(same encryption as the source — a restore must never silently decrypt the
corpus), ``snapshot_to_plaintext`` for portable artifact members (whose
protection is the artifact's own OOENC1 envelope).
"""

from __future__ import annotations

import collections
import contextlib
import contextvars
import errno
import hashlib
import logging
import os
import shutil
import sqlite3
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path, PurePath, PureWindowsPath
from typing import Any

if os.name != "nt":
    import fcntl

from src.database import open_stats, store_pins
from src.monitoring import sentence

_LOG = logging.getLogger("database.connect")

_SQLITE_MAGIC = b"SQLite format 3\x00"

# DB-10 §1a (ruled 2026-07-17, "I agree with your proposal to change the
# auto_vacuum to incremental"): every NEW corpus is created with incremental
# auto-vacuum so free pages (deletes/re-indexes) can be reclaimed a little at a
# time (src/scheduler/maintenance.py's idle pass) instead of only via a full,
# blocking VACUUM. Must be set on the connection BEFORE any table exists —
# SQLite records the mode in the file header once the first object is created,
# and it is read back transparently on every later open (unlike page_size
# below, auto_vacuum carries NO reopen hazard). Existing stores are untouched
# (this only fires on the fresh-file branches of connect()).
_FRESH_AUTO_VACUUM = 2  # INCREMENTAL

# DB-10 §1b — RULED, TWICE OVER. Merging PR #749 was the ratification under the
# §4.1.5 self-labeling convention (the §1a precedent), and the maintainer then made
# it EXPLICIT on 2026-08-13: "Let's consider this as finished" (0.3 gate row 6,
# recorded in docs/ledger/OPEN_QUEUE.md). Evidence: 2026-07-19/20 on real 3 GB and
# 22 GB encrypted corpora — warm p50 index-window queries -34%/-50%, and the one
# shape 4K won at 3 GB INVERTS at 22 GB, so it was a cache-fit artifact.
#
# THIS COMMENT USED TO READ "FIRM recommendation", AND THAT COST A REAL DECISION
# (2026-09-07): a session reading it concluded the default was unratified, put
# "ratify 16384" to the maintainer as ruling V1-7, and spent a maintainer decision
# re-ratifying something already settled three weeks earlier — because it trusted a
# code comment about a RULING'S STATUS instead of the ledger that records rulings.
# The comment is the artifact that went stale, so it is corrected here rather than
# only in the ledger. GENERAL FORM: a comment may state the EVIDENCE for a decision;
# whether the decision was TAKEN is the ledger's to say, and a comment that answers
# that question will eventually answer it wrongly.
# UNLIKE auto_vacuum, this carries a REAL reopen hazard: SQLCipher decodes a
# database ONLY at the page size it was created with, and that size is NOT
# discoverable from the file (the 2026-07-19 field incident — a correct
# passphrase read as wrong because the opener never redeclared a non-default
# size).
#
# DESIGN CHOICE (the brief's §4.1.2 option (b), verify-then-fallback probe —
# NOT a persisted marker (option (a))): building this, a persisted marker was
# tried FIRST and found UNSAFE in THIS codebase specifically — several
# existing internal mechanisms (snapshot_preserving/reencrypt_plain_to below,
# and likely others in backup/custody) create a FRESH encrypted file at a
# LIVE path via ATTACH + sqlcipher_export WITHOUT declaring cipher_page_size
# on the attached target, so they silently write the file back out at
# SQLCipher's compiled-in default — desyncing a path-keyed marker from the
# file's REAL on-disk size and reproducing the EXACT field incident this fix
# exists to prevent (empirically reproduced while building this: a live
# corpus reopened fine right after creation, then failed with "hmac check
# failed for pgno=1" after a merge-restore cycle silently rewrote it at a
# different size while a stale marker still said 16384). A probe that always
# re-verifies against the REAL file, every open, cannot go stale — it has no
# persisted state to desync. The cost is one extra page-1 HMAC check
# (microseconds, not proportional to corpus size) on a store NOT at the
# ruled default; every fresh store this factory creates from now on pays it
# exactly ZERO times (see the "state is True" branch below).
_FRESH_PAGE_SIZE = 16384

# The full set of page sizes SQLite/SQLCipher can validly use (powers of 2,
# 512..65536). This was the same domain the DB-10 page-size A/B bench probed;
# that bench was removed on 2026-07-31 (Settings review ruling 6) once its job
# was done — the 16384 default below IS its result — so the domain is stated
# here rather than by reference. An adversarial-review finding (2026-07-23):
# probing ONLY
# [16384, None] left any store at some OTHER legitimate size (e.g. one this
# factory's own snapshot/re-encrypt machinery faithfully PRESERVES via
# _match_source_pragmas below, for a corpus that predates this ruling at a
# non-4096 size) unopenable with no explicit cipher_page_size — reproducing
# this fix's own target bug for exactly that case (found via
# encrypt_tool.py's immediate post-encrypt self-verify, which passes no
# explicit size). Ordered by REAL-WORLD likelihood so the common cases stay
# cheap: the new ruled default, then the historical SQLite/SQLCipher
# compiled-in default, then the rest of the valid range. ``None`` (no PRAGMA
# at all — whatever THIS build's compiled-in default is) stays the final
# fallback for a build whose default isn't in this list.
_PAGE_SIZE_CANDIDATES: tuple[int, ...] = (16384, 4096, 8192, 32768, 2048, 1024, 512, 65536)

_lock = threading.Lock()
# In-process cache of the LAST candidate that successfully opened a given
# path (keyed by its resolved absolute path string) — pure performance, never
# a correctness dependency: every open still calls _try_open_encrypted and
# gets verified for real, so a stale/wrong cache entry just falls through to
# the full candidate list on its own (self-healing, same as the probe
# itself). Purely in-memory (dies with the process) — this is NOT the
# persisted marker design that was rejected above; it cannot desync ACROSS a
# restart, and _match_source_pragmas keeps a live path's real size constant
# for its whole existence, so it cannot desync WITHIN a process either. Caps
# the doubled-KDF cost the probe would otherwise pay on EVERY new pooled
# connection to a non-16384 store (SQLCipher's key derivation is
# deliberately expensive — ~173 ms, CLAUDE.md's rate-limiting-is-a-
# deliberate-omission entry).
_last_good_page_size: dict[str, int | None] = {}
# R819 (1): the (device, inode) of every file this process read under a key, never persisted. A plaintext open of the
# same identity forgets it, so an inode the file system hands to a plaintext file later never carries the evidence over. The
# erase reads it (:func:`opened_with_key`) as positive evidence that a store is encrypted; a header alone never is.
_opened_with_key: set[tuple[int, int]] = set()
# The identities this process opened as plaintext (and has not opened under a key since): POSITIVE evidence of a plaintext open,
# which is all the at-rest record's bookkeeping acts on. The absence of keyed evidence never is (delta security read, row 396).
_opened_plain: set[tuple[int, int]] = set()
# Row 594: where each identity in ``_opened_with_key`` was read under a key, for the Windows answer (see :func:`opened_with_key`).
_keyed_path: dict[tuple[int, int], str] = {}


def _note_open(p: Path, keyed: bool) -> None:
    """Record (keyed) or forget (plaintext) the identity of the file at ``p`` just opened. Never raises: evidence that cannot be
    taken is simply absent, and the erase then says "could not be determined"."""
    try:
        st = os.stat(p)
    except OSError:
        return
    ident = (st.st_dev, st.st_ino)
    with _lock:
        if keyed:
            _opened_with_key.add(ident)
            _keyed_path[ident] = os.path.abspath(p)
            _opened_plain.discard(ident)
        else:
            _opened_with_key.discard(ident)
            _keyed_path.pop(ident, None)
            _opened_plain.add(ident)


def last_open_of(ident: tuple[int, int]) -> str | None:
    """How this process last opened the file with this (device, inode): ``"keyed"``, ``"plain"``, or None (not since the last pool
    disposal, or the evidence could not be taken). A plain membership read, no descriptor test: for the at-rest record's
    bookkeeping right after an open, and for the uninstall to tell the library by its identity (row 1499); never as the erase's
    evidence of encryption (which asks :func:`opened_with_key`)."""
    with _lock:
        if ident in _opened_with_key:
            return "keyed"
        return "plain" if ident in _opened_plain else None


def opened_with_key(ident: tuple[int, int]) -> bool:
    """R819 (1): whether this process read the file with this (device, inode) under a key, has not since opened it as plaintext,
    and still holds a descriptor on it. State the process already holds: no file is read. The descriptor matters: while one is
    open the file system cannot hand that inode to another file, so the file at the erase's pin is the very one read under the
    key; once every descriptor is closed the inode may be reused by a plaintext file the app never opened (security reads, row
    396). Where descriptors cannot be listed the answer is False, and the erase falls back to its record (R820).

    Windows (row 594): descriptors cannot be listed, and a file index can be handed to another file (FAT and exFAT number a
    file by its directory slot). The file at the path the key read is asked instead: it must still carry this identity, and an
    open that shares nothing must be refused with a sharing violation, which means a handle is open on it. SQLite and
    ``os.open`` hold files without delete sharing, so while that handle is open the file cannot be deleted or replaced. The
    probe opens and closes a handle of its own; on Windows that never drops another handle's byte-range locks (R789 is POSIX)."""
    with _lock:
        if ident not in _opened_with_key:
            return False
        path = _keyed_path.get(ident)
    if os.name == "nt":
        return path is not None and _held_open_nt(path, ident)
    return _holds_descriptor_on(ident)


def _held_open_nt(path: str, ident: tuple[int, int]) -> bool:
    """Windows: True when the file at ``path`` still has this identity and some handle is open on it (an open with no sharing
    is refused, ERROR_SHARING_VIOLATION), the identity read again after the refusal. False when it cannot be told: the erase then
    falls back to its record (R820). Stated limit (R894): some process holds it, not necessarily this one (Windows gives no cheap
    list of a process's own handles). On FAT/exFAT a file's identity is its directory slot, so a keyed store deleted while this
    process held nothing can hand its identity to a new plaintext file at the same path, and if another program holds that file
    open the answer is True. The share-nothing probe is exclusive for its instant,
    so another open of the store at that moment is refused once."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    if (st.st_dev, st.st_ino) != tuple(ident):
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        create = kernel32.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                           wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        generic_read, open_existing, sharing_violation = 0x80000000, 3, 32
        close = kernel32.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        handle = create(path, generic_read, 0, None, open_existing, 0, None)
        if handle is None or handle == wintypes.HANDLE(-1).value:
            if ctypes.get_last_error() != sharing_violation:  # type: ignore[attr-defined]
                return False
            st2 = os.stat(path)  # the name may have been moved to another, held file between the two: the identity again
            return (st2.st_dev, st2.st_ino) == tuple(ident)
        close(handle)
        return False  # nothing holds it: its identity may go to another file once it is deleted
    except Exception:  # noqa: BLE001 - any doubt (ctypes.ArgumentError included) is "cannot be told": the record decides (R820)
        return False


def _holds_descriptor_on(ident: tuple[int, int]) -> bool:
    from src.database.shut_out import descriptor_numbers

    ours = descriptor_numbers()  # row 1678: may have been opened after the read under the key, so they are no evidence of it
    for folder in ("/proc/self/fd", "/dev/fd"):
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for n in names:
            if n in ours:
                continue
            try:
                st = os.fstat(int(n))  # this process's own descriptor: a stat, never a read
            except (OSError, ValueError):
                continue
            if (st.st_dev, st.st_ino) == tuple(ident):
                return True
        return False
    return False


def forget_keyed_reads() -> None:
    """Drop every identity read under a key: called when the app's own pool is disposed (restore, repair, unlock, power), after
    which the store at the path may be another file. The next keyed read records it again."""
    with _lock:
        _opened_with_key.clear()
        _keyed_path.clear()
        _opened_plain.clear()


def _guard_the_key() -> None:
    """What this process does before it holds a passphrase or hands one to the engine (2026-10-06): hold its core dumps to
    nothing and put every log handler behind the passphrase filter (``secret_scrub.guard_process``; ``src.monitoring.core_guard``
    explains the limit and what it cannot cover). The net under every entry point that forgot to say so first, and it is called
    at EVERY place this module hands a key to the engine (the store's key, the encrypt tool's ``ATTACH ... KEY``) and where a
    process first holds one (the environment at import, ``set_passphrase``): a key typed into a request is given to the engine
    before it is held, so "when it is held" is too late for a server that was not started by ``_serve`` (the uvicorn command
    line), and for a command line tool that reads one. Never raises and never blocks an open: where the guard cannot be engaged
    the boot record says so, and a store that will not open helps no one."""
    with contextlib.suppress(Exception):
        from src.monitoring.secret_scrub import guard_process

        guard_process()


_passphrase: str | None = os.environ.get("OO_DB_PASSPHRASE") or None
if _passphrase:
    _guard_the_key()
# The passphrases this process was started with leave its environment now, before anything starts a child: a process started by
# ``exec`` with the parent's environment (the standard library's resource tracker, the forkserver) holds a copy no code of ours
# has run in to guard. The app reads them from the scrub module from here on (``env_secret``), and a child that must have one is
# handed it by name.
#: The class of a failure to import the scrub module or to take (never its text); the boot record names it (``env_take``).
_TAKE_FAILED: str | None = None
try:
    from src.monitoring.secret_scrub import take_from_environment

    take_from_environment()
except Exception as _take_exc:  # noqa: BLE001 - never blocks an open; the class is recorded
    _TAKE_FAILED = type(_take_exc).__name__


class DatabaseLockedError(RuntimeError):
    """The store is encrypted (or must be created encrypted) and no passphrase
    has been provided yet. The app serves only the unlock flow in this state."""


class WrongPassphraseError(RuntimeError):
    """The provided passphrase does not open this database (loud, typed)."""


class StoreHeldError(WrongPassphraseError):
    """Row 154: another connection held the file, so the passphrase was never checked. A ``WrongPassphraseError`` for every
    caller that only needs "it did not open"; a caller that answers the person catches this first, by its class, and says
    "in use, try again" instead of "wrong passphrase". The busy error is chained as its cause."""


def set_passphrase(p: str | None) -> None:
    global _passphrase, _key_generation
    if p:
        _guard_the_key()  # before the process holds the key, not after
    with _lock:
        _passphrase = p or None
        _key_generation += 1
    try:  # a store that was locked may read now: do not serve the held failure of the old key
        from src.config.kv_store import clear_failures, forget_stores

        clear_failures()
        if p:
            forget_stores()  # a key is actually set (unlock, create): the store seen before is not this one
    except Exception:  # noqa: BLE001, S110 - never a reason for the key to be refused
        pass
    # The scrub keeps ONE cache entry: the passphrases it last took out of a text and the shapes it made of them. A failed
    # unlock or create and the crypto-erase clear the session's passphrase here, so they clear that copy too (a core dump is in
    # the rule). Outside the lock, and never a reason for the call to fail.
    try:
        from src.monitoring.secret_scrub import forget_held

        forget_held()
    except Exception:  # noqa: BLE001 - the passphrase is set; a copy that could not be dropped is replaced by the next scrub
        pass


def get_passphrase() -> str | None:
    with _lock:
        return _passphrase


#: Moves on EVERY ``set_passphrase`` (a set or a clear), so a holder of something opened with the key can tell whether the key it
#: was opened with is still the one held: the same passphrase set again after a clear is a new generation (open-on-main row 85).
_key_generation = 0


def key_generation() -> int:
    with _lock:
        return _key_generation


def plaintext_mode() -> bool:
    """Explicit plaintext opt-out (special setups, tests, CI). Never implied."""
    return os.environ.get("OO_DB_PLAINTEXT", "") == "1"


def have_driver() -> bool:
    try:
        import sqlcipher3  # noqa: F401

        return True
    except ImportError:  # pragma: no cover - wheels ship for all 3 OSes
        return False


def is_encrypted_file(path: Path | str) -> bool | None:
    """True = ciphertext header, False = plaintext SQLite, None = missing/empty.

    R789 (row 310): on POSIX this never CLOSES a descriptor on the file. Closing any descriptor on a file drops every
    fcntl lock the process holds on it, SQLite's included, and this runs on every :func:`connect`: measured, one plain
    ``open``/``close`` here let another process take a store this process still had a connection on (the country
    migration took it under a running app, whose next write left an alpha-3 marker over alpha-2 rows; in some runs two
    writers on one WAL zeroed the header). The header is read with ``pread`` on a descriptor kept per file
    (:func:`store_reader`). Windows has no such locks and a held descriptor would block ``os.replace`` there, so it reads
    as it always did."""
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return None
    if st.st_size == 0:
        return None
    if os.name == "nt":
        try:
            with open(p, "rb") as fh:
                return fh.read(16) != _SQLITE_MAGIC
        except OSError:
            return None
    for _attempt in range(3):
        try:
            with store_reader(p) as fd:
                head = os.pread(fd, 16, 0)
                after = os.fstat(fd)
            if (after.st_dev, after.st_ino) == (st.st_dev, st.st_ino):
                return head != _SQLITE_MAGIC
            # Row 335: the number led to another file by the end of the read (a close elsewhere freed it and an open took
            # it), or the name was replaced. Bytes of the file the name leads to NOW are its answer; any other file's are not.
            st = p.stat()
        except OSError:
            return None
        if st.st_size == 0:
            return None
        if (after.st_dev, after.st_ino) == (st.st_dev, st.st_ino):
            return head != _SQLITE_MAGIC
    # Three reads, none of the file the name leads to: the answer an unreadable file has always had ("could not read").
    # Never a verdict from another file's bytes, and never a made-up True: callers act on True (an encrypt skips the store
    # as "already encrypted", an erase skips the whole-file rewrite a plaintext body needs).
    return None


# --- R789: header reads that never drop a lock ----------------------------------------------------------------- #
#
# A Python read of a file SQLite may have open here takes a read-only descriptor through :func:`_acquire` and gives it
# back through :func:`_release`. The descriptor is CLOSED at the release only when closing it can drop nothing: no other
# descriptor of this process is open on the file or on the other files of its SQLite group (``X``, ``X-wal``, ``X-shm``,
# ``X-journal``: a connection on ``X`` opens its logs lazily, so a log with no descriptor yet is still "held" while ``X``
# has one), no SQLite open is in flight in this process (:func:`sqlite_opening`, entered by :func:`connect` and the other
# places that open a store), and no other reader of ours is using it. Otherwise it is PARKED, reused by the next read of
# the same file, and closed by a later release once the group is free. So a file SQLite holds is never closed under it,
# and a file it does not hold (a backup member, an export, a candidate on a removable drive) is not kept open. The decision
# and the close happen under ``_hdr_lock``, and a SQLite open counts itself in under the same lock before it opens, so a
# connection cannot appear between the check and the close. Descriptors are opened ``O_CLOEXEC`` and ``O_NONBLOCK`` (a FIFO
# at a store path never blocks while the lock is held) and only for regular files.
_hdr_fds: dict[tuple[int, int], list[int]] = {}  # every descriptor of ours on a file; the first is the one read
_hdr_names: dict[tuple[int, int], str] = {}  # the name the file was read by, for its group
_hdr_uses: dict[tuple[int, int], int] = {}  # readers of ours using it now
_hdr_opening = 0  # SQLite opens in flight in this process
_hdr_lock = threading.RLock()  # re-entrant: the audit hook below may run while this thread holds it
_sweep_lock = threading.Lock()  # one sweep at a time: only a sweep closes, so a listing it made stays true for it
_hdr_gen = 0  # bumped by every SQLite open that starts in this process (counted or audited)
_audit_pending: dict[int, list[float]] = {}  # thread -> start times of stdlib sqlite3 opens not yet returned
_AUDIT_STALE_S = 60.0  # an open that never reported its handle (it raised) stops counting after this
_GROUP_SUFFIXES = ("-wal", "-shm", "-journal")
_hdr_forgotten: list[tuple[tuple[int, int], int]] = []  # (key, number) of records forgotten since the last sweep (row 335)


@contextlib.contextmanager
def sqlite_opening():
    """Around every SQLite open (sqlcipher3's above all, which the interpreter does not audit) of a file this process may
    also read from Python (R789): while one is in flight, no read of ours closes a descriptor, and one that started during a
    sweep makes that sweep close nothing, so a lock the new connection takes cannot be dropped by a close that raced it."""
    global _hdr_opening, _hdr_gen
    counted = False
    try:
        with _hdr_lock:
            _hdr_opening += 1
            _hdr_gen += 1
            counted = True
        yield
    finally:
        with _hdr_lock:
            if counted:
                _hdr_opening -= 1
        _sweep()  # what reads during the open parked; the new connection's own files stay (they are foreign now)


def _sqlite_audit(event: str, args) -> None:
    """Every stdlib ``sqlite3.connect`` anywhere in the process counts as an open in flight from before it opens the file
    until its handle exists (the interpreter's ``sqlite3.connect`` and ``sqlite3.connect/handle`` audit events), so an
    opener nobody wrapped in :func:`sqlite_opening` is covered too. One that raises never reports a handle: it stops
    counting after ``_AUDIT_STALE_S`` (an open itself takes no lock and does not wait on one)."""
    if event == "sqlite3.connect":
        global _hdr_gen
        with _hdr_lock:
            _hdr_gen += 1
            _audit_pending.setdefault(threading.get_ident(), []).append(time.monotonic())
    elif event == "sqlite3.connect/handle":
        with _hdr_lock:
            pending = _audit_pending.get(threading.get_ident())
            if pending:
                pending.pop()


def _opening_now_locked() -> bool:
    if _hdr_opening:
        return True
    cutoff = time.monotonic() - _AUDIT_STALE_S
    for tid in list(_audit_pending):
        live = [t for t in _audit_pending[tid] if t > cutoff]
        if live:
            _audit_pending[tid] = live
            return True
        del _audit_pending[tid]
    return False


if os.name != "nt":
    sys.addaudithook(_sqlite_audit)


def pin_store(path: Path | str) -> None:
    """See :func:`src.database.store_pins.pin_store` (the session names the library there, without importing this module)."""
    store_pins.pin_store(path)


def _not_regular(mode: int) -> OSError:
    if stat.S_ISDIR(mode):
        return IsADirectoryError(errno.EISDIR, "is a directory")
    return OSError(errno.EINVAL, "not a regular file")


def _still_ours_locked(fd: int, key: tuple[int, int]) -> bool:
    """Whether the recorded descriptor ``fd`` is still the one this module opened on ``key`` (row 335). Call under ``_hdr_lock``,
    in the same hold as the reuse or the close it permits.

    A number is only a number: a double close anywhere in the process (a library, another component) frees it, and the next
    open of any file takes it, a SQLite connection's above all. Closing it then drops that connection's locks; reading it
    reads another file. Ours is a regular file on ``key`` opened read-only with ``O_NONBLOCK``, which SQLite never sets, and
    without ``O_NOFOLLOW``, which SQLite sets, as do this repository's other non-blocking readers except
    ``regular_file`` with ``follow_links=True`` (sealed and backup files, never a store's group: the (device, inode) half
    keeps those apart). A descriptor that fails any part, or that
    ``fstat`` or ``fcntl`` cannot answer for, is not ours: never closed, never read.

    STATED LIMITS: the ``fstat`` runs under ``_hdr_lock`` (the ruling: the check and the use in one hold), and a sweep checks
    EVERY record (a stale record of any file may be the number a connection on the store being closed now holds), so a stalled
    network mount or a pulled drive holding any parked descriptor stalls the opens that wait for the lock with it. An
    ``fstat`` or ``fcntl`` error, even a passing one, forgets the record without closing it (the ruling: fail closed), so a
    flaky mount can leave descriptors open. On macOS ``F_GETFL`` does not report ``O_NOFOLLOW``, so there the flags half tells
    ours from SQLite's (``O_NONBLOCK``) but not from this repository's other non-blocking readers; the (device, inode) half
    still holds, and a sweep closes a number only while no connection holds the store's group, so no lock is dropped. A number freed and reused WHILE
    a reader of ours is using it (between :func:`_acquire` and :func:`_release`) cannot be seen by any check here; the header
    read checks the file again after reading (:func:`is_encrypted_file`)."""
    if os.name == "nt":
        return False  # no descriptor is ever recorded on Windows (its readers return early); never reach the absent fcntl
    try:
        st = os.fstat(fd)
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    except OSError:
        return False
    return (
        (st.st_dev, st.st_ino) == key
        and (flags & os.O_ACCMODE) == os.O_RDONLY
        and bool(flags & getattr(os, "O_NONBLOCK", 0))
        and not flags & getattr(os, "O_NOFOLLOW", 0)
    )


def _forget_fd_locked(key: tuple[int, int], fd: int) -> None:
    """Drop ``fd`` from the record of ``key`` WITHOUT closing it: it is no longer ours (row 335). The number and the key go to
    :data:`_hdr_forgotten`, so a sweep that listed the process's descriptors before this (leaving the number out as ours)
    still counts what the number now leads to as foreign."""
    _hdr_forgotten.append((key, fd))
    fds = _hdr_fds.get(key)
    if fds is None:
        return
    while fd in fds:
        fds.remove(fd)
    if not fds:
        del _hdr_fds[key]
        if not _hdr_uses.get(key):
            _hdr_names.pop(key, None)
            _hdr_uses.pop(key, None)


def _validate_ours_locked() -> tuple[set[tuple[int, int]], bool]:
    """Check every recorded descriptor (row 335) and forget each one that is no longer ours. Returns the (device, inode) the
    sweep must count as foreign, and whether a number could not be placed (then this sweep closes nothing: what sits on it
    may be a connection's).

    Foreign: the file each forgotten number was recorded on (fail closed: it counts as held for this sweep), and the file it
    now leads to. That covers the numbers forgotten here and every number a reader forgot since the last sweep
    (:data:`_hdr_forgotten`), which this sweep's listing may have left out as ours."""
    for key, fds in list(_hdr_fds.items()):
        for fd in list(fds):
            if not _still_ours_locked(fd, key):
                _forget_fd_locked(key, fd)
    now_foreign: set[tuple[int, int]] = set()
    unplaced = False
    forgotten = list(_hdr_forgotten)
    _hdr_forgotten.clear()
    for key, fd in forgotten:
        now_foreign.add(key)
        try:
            st = os.fstat(fd)
        except OSError as exc:
            if exc.errno != errno.EBADF:
                unplaced = True  # something is there and cannot be read: keep everything
            continue
        now_foreign.add((st.st_dev, st.st_ino))
    return now_foreign, unplaced


def _acquire(p: Path) -> tuple[tuple[int, int], int]:
    """A read-only descriptor on the regular file at ``p`` and its (device, inode), counted in use until :func:`_release`.
    Raises ``OSError`` as ``os.open`` does; ``IsADirectoryError`` for a directory, ``OSError`` for another non-regular file.
    The stat and the open run OUTSIDE ``_hdr_lock`` (a hung mount stalls this read, not every connect); a descriptor not
    yet recorded is foreign to other reads, which then keep theirs: the safe direction."""
    name = os.path.abspath(p)  # before any open: a later chdir must not change which files the name means
    st = os.stat(name)
    if not stat.S_ISREG(st.st_mode):
        raise _not_regular(st.st_mode)  # refused before any open: no FIFO wait, no terminal, no device side effect
    key = (st.st_dev, st.st_ino)
    with _hdr_lock:
        fd = next((n for n in _hdr_fds.get(key, ()) if _still_ours_locked(n, key)), -1)
        for stale in list(_hdr_fds.get(key, ())):
            if stale == fd or _still_ours_locked(stale, key):
                continue  # row 1721: two reads that opened the file at once recorded one each; both stay ours, so a sweep closes both
            _forget_fd_locked(key, stale)  # row 335: a stale number is never handed to a read, and never closed
        if fd >= 0:
            _hdr_names[key] = name
            _hdr_uses[key] = _hdr_uses.get(key, 0) + 1
            return key, fd
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(name, flags)
    got = os.fstat(fd)  # should this raise, the descriptor stays open: closing one we cannot place could drop a lock
    if not stat.S_ISREG(got.st_mode):
        os.close(fd)  # the name now leads to a non-regular file, which no SQLite connection holds a lock on
        raise _not_regular(got.st_mode)
    return _record(fd, got, name), fd


def _record(fd: int, got: os.stat_result, name: str) -> tuple[int, int]:
    """Write down a descriptor of ours, just opened on ``got``, in use until :func:`_release`."""
    key = (got.st_dev, got.st_ino)  # what was opened, even if the name moved since the stat
    with _hdr_lock:
        for other, fds in list(_hdr_fds.items()):
            if fd not in fds:
                continue
            _forget_fd_locked(other, fd)  # row 335: a record of this number from before a foreign close is stale
        if key in _hdr_fds:
            _hdr_fds[key].append(fd)  # never closed here: another of ours is open on the file
        else:
            _hdr_fds[key] = [fd]
        _hdr_names[key] = name
        _hdr_uses[key] = _hdr_uses.get(key, 0) + 1
        return key  # the caller reads through the one just opened: an older number recorded for the key was not checked here (row 335)


def _release(key: tuple[int, int]) -> None:
    with _hdr_lock:
        _hdr_uses[key] -= 1
        if not _hdr_uses[key] and key not in _hdr_fds:  # its record was forgotten while in use (row 335): drop the rest
            _hdr_uses.pop(key, None)
            _hdr_names.pop(key, None)
    _sweep()


def _base_of(name: str) -> str:
    for suf in _GROUP_SUFFIXES:
        if name.endswith(suf):
            return name[: -len(suf)]
    return name


def _group_of(name: str) -> tuple[str, set[tuple[int, int]], bool]:
    """The realpath of the store ``name`` belongs to, the (device, inode) of that store and its logs as they are now, and
    whether any of them could not be read for a reason other than its absence (a network mount's EIO, ESTALE): then the
    group is not known and the descriptor is kept."""
    base = _base_of(name)
    keys = set()
    uncertain = False
    for n in (base, *(base + s for s in _GROUP_SUFFIXES)):
        try:
            st = os.stat(n)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            uncertain = True  # a member that cannot be read may be the one a connection holds: keep
            continue
        keys.add((st.st_dev, st.st_ino))
    try:
        real = os.path.realpath(base)
    except (OSError, ValueError):
        real = base
    return real, keys, uncertain


def _leads_out_of_an_erase(name: str) -> bool:
    """Row 1603: whether, once an erase has started, the store ``name`` belongs to is a link or lies outside what is being erased. Judged
    from the name and the link alone: its drive may not answer, and the erase must not wait for it. False while nothing is erased."""
    from src import paths

    latched = paths._ERASED
    if not latched:
        return False
    base = _base_of(name)
    text = os.path.normcase(os.path.abspath(base))
    # The name first: one outside is never looked at, not even as a link.
    return not any(text == e or text.startswith(e.rstrip(os.sep) + os.sep) for e in latched) or os.path.islink(base)


def _foreign_fd_keys(ours: set[int]) -> set[tuple[int, int]] | None:
    """The (device, inode) of every descriptor of this process not in ``ours``; None if they cannot be listed. Lists
    ``/proc/self/fd`` or ``/dev/fd`` and ``fstat``s each: nothing is opened to find out."""
    for d in ("/proc/self/fd", "/dev/fd"):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        keys = set()
        for name in names:
            try:
                n = int(name)
            except ValueError:
                continue
            if n in ours:
                continue
            try:
                st = os.fstat(n)
            except OSError as exc:
                if exc.errno == errno.EBADF:
                    continue  # closed since the listing (the listing's own descriptor among them)
                return None  # a descriptor that cannot be read (EIO, ESTALE) may be a connection's: keep everything
            keys.add((st.st_dev, st.st_ino))
        return keys
    return None


def _idle_names_locked() -> dict[tuple[int, int], str]:
    return {k: _hdr_names.get(k, "") for k in _hdr_fds if not _hdr_uses.get(k)}


def _ours_locked() -> set[int]:
    return {fd for fds in _hdr_fds.values() for fd in fds}


def _sweep() -> None:
    """Close every descriptor of ours that no reader uses and that closing cannot hurt (see the block comment above).

    Three steps, so no stat, listing or open waits while ``_hdr_lock`` is held: under the lock, nothing may be opening,
    and the open generation is noted; with no lock, the process's descriptors are listed and the groups resolved by name;
    under the lock again, if any SQLite open started since the note (counted or audited) or one is in flight, nothing is
    closed; otherwise the decision and the close are made. The close itself stays under the lock: deciding and closing
    must be one step against any open, so a close that a stalled mount holds up holds up opens with it. A descriptor any
    connection made before the note is in the listing; one made after it changed the generation. A descriptor that cannot
    be read, or a group member that cannot be stat'ed for a reason other than its absence, keeps everything. Sweeps run
    one at a time (``_sweep_lock``), and only a sweep closes, so the descriptor numbers listed stay what they were.

    What this costs: a descriptor whose sweep was skipped (another sweep running, an open in flight) stays open until a
    later read of ours sweeps, so a file deleted meanwhile keeps its disk space until then or until the process exits. The
    audit hook sees this interpreter only; nothing here runs SQLite in a subinterpreter."""
    if not _sweep_lock.acquire(blocking=False):
        return  # another sweep is running; what this release parked waits for the next one
    try:
        with _hdr_lock:
            if _opening_now_locked():
                return
            gen = _hdr_gen
            idle = _idle_names_locked()
            names = [_hdr_names.get(k, "") for k in _hdr_fds]
            ours = _ours_locked()
        if not idle or any(_leads_out_of_an_erase(name) for name in names):
            return  # row 1603: the steps below ask every descriptor of ours. All are kept then, and a kept descriptor drops nothing
        from src.database.shut_out import held_files

        locked = held_files()  # row 1678: no connections; but closing a reader of the same file would drop their lock on it
        foreign = _foreign_fd_keys(ours | locked.keys())
        if foreign is None:
            return  # cannot tell: keep them all (a kept descriptor drops nothing)
        groups = {k: _group_of(name) for k, name in idle.items()}
        with _hdr_lock:
            if _hdr_gen != gen or _opening_now_locked():
                return
            # Row 335: the listing left out every number recorded as ours. One a foreign close freed and an open reused is not
            # ours any more: it is forgotten, and what it now leads to (a connection's file, perhaps) counts as foreign.
            now_foreign, unplaced = _validate_ours_locked()
            if unplaced:
                return
            # Asked again: a swap begun since the first list holds a file that list does not name; one ended since is still named.
            _close_free_locked(groups, foreign | now_foreign, {*locked.values(), *held_files().values()})
    finally:
        _sweep_lock.release()


_IDLE_READERS_MAX = 64  # row 1721: a loop over many files waits at this many descriptors kept with no reader
_ROOM_WAIT_S = _AUDIT_STALE_S + 5  # and gives up after this long: by then an open that raised has stopped counting
_full_since: float | None = None  # when the loops first found no room; one clock for all of them, so many files wait once


def _idle_readers() -> int:
    with _hdr_lock:
        return sum(len(fds) for k, fds in _hdr_fds.items() if not _hdr_uses.get(k))


def room_for_a_reader() -> None:
    """Row 1721: called before each file by a loop that looks at MANY files through :func:`store_reader`. While a SQLite open may be in
    flight nothing is closed (one that raised counts for ``_AUDIT_STALE_S``), and a few hundred files looked at meanwhile would use up the
    descriptors of the process. It waits for a sweep that closes them; one that never comes ends in ``OSError``, as for a file that cannot
    be opened. Returns at once with nothing kept, and on Windows, where nothing ever is."""
    global _full_since
    while _idle_readers() >= _IDLE_READERS_MAX:
        _sweep()
        if _idle_readers() < _IDLE_READERS_MAX:
            break
        with _hdr_lock:
            if _full_since is None:
                _full_since = time.monotonic()
            waited = time.monotonic() - _full_since
        if waited >= _ROOM_WAIT_S:
            raise OSError(errno.EMFILE, "too many files kept open")
        time.sleep(0.05)
    with _hdr_lock:
        _full_since = None


def let_go_of_idle_readers() -> None:
    """Row 1627: the sweep on its own, for a store that was deleted with no read of ours left to come: until a descriptor kept on it is
    closed, none of its blocks is free. Closes only what :func:`_sweep` may close."""
    if os.name != "nt":  # no descriptor is ever parked there
        _sweep()


def _close_free_locked(
    groups: dict[tuple[int, int], tuple[str, set[tuple[int, int]], bool]], foreign: set[tuple[int, int]], locked: set[tuple[int, int]]
) -> None:
    for key, (real, group, uncertain) in groups.items():
        if key not in _hdr_fds or _hdr_uses.get(key) or uncertain or key in locked:
            continue
        reachable = key in group  # the name still leads to this file
        if reachable and real in store_pins.PINNED:
            continue  # the library: kept while it is the library (the coordinator's fallback)
        if reachable:
            # The store and its logs as the name finds them now, and any older file of ours recorded under the same store
            # name (a connection may still have it open and would open its logs by name).
            base = _base_of(_hdr_names.get(key, ""))
            held = group | {k for k, n in _hdr_names.items() if k in _hdr_fds and _base_of(n) == base} | {key}
        else:
            held = {key}  # a replaced file is judged alone: its name now leads elsewhere, and so would a lazy log open
        if held & foreign:
            continue
        if any(_hdr_uses.get(k) for k in held if k != key):
            continue  # a reader of ours on the same group: the group's descriptors stay with it
        for fd in _hdr_fds.pop(key):
            if not _still_ours_locked(fd, key):
                continue  # row 335: not ours any more (checked under this same hold): forgotten, never closed
            with contextlib.suppress(OSError):
                os.close(fd)
        _hdr_names.pop(key, None)
        _hdr_uses.pop(key, None)


@contextlib.contextmanager
def store_reader(path: Path | str):
    """A read-only descriptor on ``path`` whose use never drops this process's locks on it (R789), for every Python read of
    a file SQLite may have open here: the store, its ``-wal``/``-shm``, a snapshot being written.

    On POSIX the descriptor may be SHARED with other readers of the same file: read it only at explicit offsets
    (:func:`read_at`, ``os.sendfile`` with an offset), never with ``read``/``lseek``, which move a shared position. It is
    closed after the block only when nothing of this process holds the file (see :func:`_acquire`). On Windows (no fcntl
    locks) it is a private descriptor, closed on exit. Raises ``OSError`` as ``os.open`` does."""
    if os.name == "nt":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            yield fd
        finally:
            os.close(fd)
        return
    key, fd = _acquire(Path(path))
    try:
        yield fd
    finally:
        _release(key)


_READ_MAX = 0x7FFFF000  # the most one read returns on Linux


class _HeldFile:
    """A read-only file object over a :func:`store_reader` descriptor with a position of its OWN (``read``, ``seek``,
    ``tell``, ``fileno``), so code written for ``open(path, "rb")`` reads the store without closing a descriptor SQLite's
    locks depend on (R789). ``close`` gives the descriptor back (``on_close``); it never closes one SQLite needs."""

    def __init__(self, fd: int, on_close=None) -> None:
        self._fd = fd
        self._pos = 0
        self._on_close = on_close
        self.closed = False

    def fileno(self) -> int:
        return self._fd

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            parts = []
            while True:  # one pread returns at most _READ_MAX on Linux: read to the end as a file object does
                # What is left and one byte (row 1721): never more memory than the file, and one part, so the join copies nothing
                left = max(0, os.fstat(self._fd).st_size - self._pos)
                data = read_at(self._fd, min(left + 1, _READ_MAX), self._pos)
                if not data:
                    break
                parts.append(data)
                self._pos += len(data)
            return b"".join(parts)
        data = read_at(self._fd, n, self._pos)
        self._pos += len(data)
        return data

    def readinto(self, buf) -> int:
        data = self.read(len(buf))
        buf[: len(data)] = data
        return len(data)

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_SET:
            self._pos = offset
        elif whence == os.SEEK_CUR:
            self._pos += offset
        elif whence == os.SEEK_END:
            self._pos = os.fstat(self._fd).st_size + offset
        else:
            raise ValueError(sentence.said("whence {whence!r}", whence=whence))
        return self._pos

    def tell(self) -> int:
        return self._pos

    def readable(self) -> bool:
        return True

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            if self._on_close is not None:
                self._on_close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def open_held(path: Path | str, mode: str = "rb", buffering: int = 0):
    """A drop-in for ``open(path, "rb", buffering=0)`` on a file SQLite may have open in this process (R789): on POSIX a
    :class:`_HeldFile` whose ``close`` never closes a descriptor SQLite's locks depend on; on Windows the ordinary ``open``.
    Close it (a ``with`` block): until then the descriptor counts as in use."""
    if mode != "rb":
        raise ValueError("open_held reads only")
    if os.name == "nt":
        return open(path, "rb", buffering=buffering)  # noqa: SIM115 - the caller's ``with`` closes it
    key, fd = _acquire(Path(path))
    return _HeldFile(fd, on_close=lambda: _release(key))


def held_from(fd: int, path: Path | str):
    """:func:`open_held` for a regular file that the caller found by the handle of its folder and has just opened as ``fd``, which leads
    there from ``path``: a file somewhere else may be a second name of one SQLite has open here. ``fd`` is read-only, opened with
    ``O_NONBLOCK`` and, where the system reports it, without ``O_NOFOLLOW`` (:func:`_still_ours_locked`). It belongs to the file returned.
    One with a single name is no second name of anything, and is closed as any file is: the caller has found it in a folder that is none
    of a store's. LIMIT: a drive that gives every file one name, a folder mounted at two places, or models kept in the folder of the
    app's own data itself."""
    if os.name == "nt":
        return os.fdopen(fd, "rb")
    got = os.fstat(fd)  # should this raise, it stays open, as in _acquire
    if got.st_nlink == 1:
        os.set_blocking(fd, True)  # an empty read must mean the end of the file
        return os.fdopen(fd, "rb")
    key = _record(fd, got, os.path.abspath(path))
    return _HeldFile(fd, on_close=lambda: _release(key))


def held_again(got: os.stat_result, *, any_names: bool = False) -> Any:
    """:func:`held_from` for a file the caller has looked at and not opened: through a descriptor kept on it, when it has several names (or
    ``any_names``) and one is kept. Each one more would stay open for as long as SQLite has the file."""
    if os.name == "nt" or got.st_nlink == 1 and not any_names:
        return None
    key = (got.st_dev, got.st_ino)
    with _hdr_lock:
        fd = next((n for n in _hdr_fds.get(key, ()) if _still_ours_locked(n, key)), -1)
        if fd < 0:
            return None
        _hdr_uses[key] = _hdr_uses.get(key, 0) + 1
    return _HeldFile(fd, on_close=lambda: _release(key))


def open_looked_at(path: Path | str, none_of_ours: Callable[[str], bool]) -> Any:
    """:func:`open_held` for a file that may be anything, a link to a store of this app too: where the system can (``O_PATH``), looked at by
    a handle before it is opened, so that a file exchanged meanwhile leaves no descriptor behind. ``none_of_ours``: whether the file's
    real path tells that it is no store's; with one name it is then closed as any file is, and is not one of those that wait."""
    if not hasattr(os, "O_PATH"):
        room_for_a_reader()
        return open_held(path)
    binary = getattr(os, "O_BINARY", 0)
    seen = os.open(path, os.O_PATH | binary)
    try:
        st = os.fstat(seen)
        if not stat.S_ISREG(st.st_mode):
            raise _not_regular(st.st_mode)
        very = f"/proc/self/fd/{seen}"
        if st.st_nlink == 1 and none_of_ours(os.readlink(very)):
            return open(very, "rb")  # noqa: SIM115 - the caller's ``with`` closes it
        if (own := held_again(st, any_names=True)) is not None:
            return own
        room_for_a_reader()
        fd = os.open(very, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | binary)
    finally:
        os.close(seen)
    key = _record(fd, os.fstat(fd), os.path.abspath(path))
    return _HeldFile(fd, on_close=lambda: _release(key))


@contextlib.contextmanager
def store_file(path: Path | str):
    """``open(path, "rb")`` for a file SQLite may have open in this process (R789): a :class:`_HeldFile` over
    :func:`store_reader`, so leaving the block never closes a descriptor SQLite's locks depend on, on POSIX."""
    with store_reader(path) as fd:
        yield _HeldFile(fd)


def read_at(fd: int, n: int, offset: int) -> bytes:
    """``n`` bytes at ``offset`` (fewer at the end of the file) without moving the descriptor's position where the platform
    can (``os.pread``); Windows, whose descriptor from :func:`store_reader` is private, seeks then reads."""
    if hasattr(os, "pread"):
        return os.pread(fd, n, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, n)


def _sql_literal_escape(value: str) -> str:
    """SQL string-literal escaping: double embedded single quotes so ``value``
    stays a correct literal instead of breaking out of its surrounding quotes.
    Neither PRAGMA nor ``sqlcipher_export`` accepts a bound parameter for the
    strings they take, so this is the interpolation-site defense used
    wherever this module builds one of those statements (the passphrase in
    ``_apply_key``/the two ATTACH ... KEY sites, and ``_export``'s alias)."""
    return value.replace("'", "''")


def _apply_key(conn, key: str) -> None:
    # A key with a lone surrogate in it cannot be written into a statement, and the error the driver raises for it names the
    # character and its place in the key: refused first with fixed words (``secret_scrub.passphrase_bytes``).
    from src.monitoring.secret_scrub import passphrase_bytes

    _guard_the_key()  # the key is about to go to the engine, and a process that was only handed it has not held it yet
    passphrase_bytes(key)
    cur = conn.cursor()
    try:
        # The key never reaches any log.
        cur.execute(f"PRAGMA key = '{_sql_literal_escape(key)}'")
    finally:
        cur.close()


def _read_only_uri(p: PurePath) -> str:
    """The ``mode=ro`` URI of an ABSOLUTE path, in any of the forms a Windows data directory takes. ``as_uri`` writes a UNC path with
    the server as the URI's authority (``file://nas/share/x``), and SQLite refuses a URI authority other than ``localhost``: it wants
    the empty authority and the path ``//nas/share/x`` (``file:////nas/share/x``). The extended prefixes (``\\\\?\\D:\\x``,
    ``\\\\?\\UNC\\nas\\share\\x``) are written without the prefix first, which ``as_uri`` turns into a nonsense authority."""
    if isinstance(p, PureWindowsPath):
        text = str(p)
        if text.upper().startswith("\\\\?\\UNC\\"):
            text = "\\\\" + text[8:]
        elif text.startswith(("\\\\?\\", "\\\\.\\")):
            text = text[4:]
        uri = PureWindowsPath(text).as_uri()
        if not uri.startswith("file:///"):
            uri = "file:////" + uri[len("file://"):]
    else:
        uri = p.as_uri()
    return uri + "?mode=ro"


def _read_only_target(p: Path, *, immutable: bool = False) -> str:
    """The URI of ``p`` opened ``mode=ro`` (``uri=True`` goes with it). The path is made absolute and
    percent-encoded by ``as_uri``, so a space or a ``?`` in a directory name is not read as URI syntax.

    ``immutable`` (R826 stage 4a, the split corpus's identity confirmation only) adds ``immutable=1``: SQLite then takes no
    lock and never looks at a ``-journal`` (measured on both drivers: a hot journal is left byte-identical, and nothing is
    created beside the file), so the file is read exactly as it lies on disk, uncommitted pages included."""
    return _read_only_uri(p.resolve()) + ("&immutable=1" if immutable else "")


def _existing_no_follow_target(p: Path) -> str:
    """R826 stage 3b: the URI of an EXISTING ``p`` opened read-write, ``mode=rw``: SQLite never creates the file (a missing
    one fails). The folder is resolved, the file's own name never is (a link there stays a link, which
    :func:`_refuse_unless_regular` refuses).

    SQLite CANNOT be told here not to follow a link: its no-follow is an ``sqlite3_open_v2`` flag (SQLITE_OPEN_NOFOLLOW) that
    Python's drivers do not pass, and it has no URI parameter (``nofollow=1`` is silently ignored, measured on both drivers).
    So the link refusal is the ``lstat`` just before the open. That is NOT airtight: a link swapped in after the ``lstat`` and
    swapped back out before the caller's identity check (``segment_open._check_open``, which re-reads the NAME, not the
    file the connection holds) goes unseen, and a hot journal at the name is rolled into the link's target by the open
    itself. Doing that needs write access to the file's folder, which already lets that writer change the file directly,
    so it gains nothing; the caller's checks on the connection (schema, identity row, generation) still bound what such a
    file can be. The hot-journal case is closed in stage 4a (docket row 409): a journal is rolled back only after an
    ``immutable`` read-only open of the same name has confirmed its schema, segment id and generation
    (``segment_open._confirm_beside_journal``), and the writer's read-write open is refused while a ``-journal`` sits
    beside a file its read-only open did not confirm."""
    uri = _read_only_uri(p.parent.resolve() / p.name)
    if not uri.endswith("?mode=ro"):  # pragma: no cover - the helper above always ends so
        raise ValueError("unexpected database URI form")
    return uri[: -len("?mode=ro")] + "?mode=rw"


def _refuse_unless_regular(p: Path) -> None:
    """The name must be a regular file itself (never a symbolic link, a folder or anything else) with one name only (never
    a hard link to a file named elsewhere) before an existing-only open."""
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        raise FileNotFoundError(sentence.said("{p_name} does not exist: this open never creates a file", p_name=p.name)) from None
    if not stat.S_ISREG(st.st_mode):
        raise FileNotFoundError(sentence.said("{p_name} is not a regular file: this open never follows a link", p_name=p.name))
    if st.st_nlink != 1:
        raise FileNotFoundError(sentence.said("{p_name} has another name: this open never follows a link", p_name=p.name))


#: SQLite's primary "busy" and "locked" result codes (an extended code, such as SQLITE_BUSY_SNAPSHOT, is masked to its primary).
_HELD_CODES = (5, 6)


def held_by_another(exc: BaseException | None) -> bool:
    """True when an open failed because another connection holds a lock on the file (row 154): a fact about the file now, never
    about the key or the page size, so no other candidate can open it either."""
    code = getattr(exc, "sqlite_errorcode", None)
    return isinstance(code, int) and (code & 0xFF) in _HELD_CODES


def _try_open_encrypted(
    p: Path,
    key: str,
    check_same_thread: bool,
    timeout: float,
    page_size,
    *,
    last_error=None,
    read_only: bool = False,
    existing_no_follow: bool = False,
    immutable: bool = False,
):
    """One attempt: a FRESH sqlcipher3 connection, keyed, optionally declaring
    ``page_size``, verified readable. Returns the connection on success or
    ``None`` (closed) on ANY failure in that sequence — NEVER raises, so the
    caller can retry with a genuinely fresh connection at a different
    candidate size (empirically required: reusing one connection object
    after a failed HMAC check leaves the codec in a stuck error state — a
    same-connection retry fails even at the CORRECT size). The WHOLE
    sequence (connect, key, page-size pragma, verify) is guarded — not just
    the final read — so a transient failure on any of those steps (e.g. a
    momentary ``database is locked`` under this factory's own connection-pool
    concurrency) closes the connection cleanly instead of leaking it and
    surfacing a raw, untyped exception out of ``connect()``. If ``last_error``
    (a one-slot mutable list) is given, the raised exception is stashed there
    so the caller can chain it into a final ``from exc`` for debuggability —
    never lost even though this function itself never raises. ``read_only`` opens the file ``mode=ro`` (see
    :func:`connect`)."""
    from sqlcipher3 import dbapi2 as sqc

    conn = None
    try:
        if read_only:
            conn = sqc.connect(
                _read_only_target(p, immutable=immutable), uri=True, check_same_thread=check_same_thread, timeout=timeout
            )
        elif existing_no_follow:
            conn = sqc.connect(_existing_no_follow_target(p), uri=True, check_same_thread=check_same_thread, timeout=timeout)
        else:
            conn = sqc.connect(str(p), check_same_thread=check_same_thread, timeout=timeout)
        _apply_key(conn, key)
        if page_size is not None:
            conn.execute(f"PRAGMA cipher_page_size = {int(page_size)}")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except Exception as exc:
        if conn is not None:
            conn.close()
        if last_error is not None:
            last_error[:] = [exc]
        return None


def _connect(
    path: Path | str,
    *,
    key: str | None = None,
    create_encrypted: bool | None = None,
    check_same_thread: bool = True,
    timeout: float = 30.0,
    cipher_page_size: int | None = None,
    read_only: bool = False,
    sqlcipher_host: bool = False,
    existing_no_follow: bool = False,
    immutable: bool = False,
):
    """Open ``path`` with the right driver and key for ITS state.

    - encrypted file  -> sqlcipher3 + key (argument, else the process passphrase);
                         no key available raises DatabaseLockedError; a wrong key
                         raises WrongPassphraseError.
    - plaintext file  -> stdlib sqlite3 (zero behaviour change for legacy data).
    - missing file    -> created ENCRYPTED when a key is available (the ruled
                         default), plaintext only under OO_DB_PLAINTEXT=1 or
                         create_encrypted=False; otherwise DatabaseLockedError
                         (the unlock/create flow supplies the passphrase first).
                         Every fresh file (encrypted or plaintext) is created
                         with ``auto_vacuum=INCREMENTAL`` (DB-10 §1a) before its
                         first table exists — a pre-ruling store is untouched.
                         A fresh ENCRYPTED file is ALSO created at
                         ``cipher_page_size=16384`` (DB-10 §1b) unless the
                         caller passes an explicit ``cipher_page_size``.

    ``timeout`` is the WHOLE wait for a store another connection holds (row 154): the page-size walk below stops at the first
    busy or locked candidate, where it once waited ``timeout`` at each of up to nine.

    ``cipher_page_size``: SQLCipher decodes a database ONLY at the page size it
    was created with, and that size is NOT discoverable from the file — a store
    created at a non-default size reads as wrong-passphrase unless the opener
    declares the same size right after keying. An explicit value here ALWAYS
    wins (e.g. the page-size bench's rebuilt targets — no probing). Leave it
    ``None`` and ``connect()`` PROBES automatically: try every valid SQLite
    page size (``_PAGE_SIZE_CANDIDATES``, ruled default first, then the
    historical compiled-in default, then the rest of the valid range, then a
    final undeclared attempt) until one opens. This is what makes the app's
    NORMAL boot reopen path (``session.py``'s engine creator, unchanged) safe
    with ZERO call-site change: every fresh store this factory creates from
    now on matches the FIRST candidate, so the probe costs nothing there; an
    in-process cache (``_last_good_page_size``, never persisted) remembers
    the winning candidate per path so a REPEATED open of the same
    non-default store pays the (deliberately expensive, ~173 ms) key
    derivation only once per candidate tried, not on every pooled
    connection. Self-healing by construction — there is no persisted marker
    to go stale when something else silently rewrites the file at a
    different size (see the design-choice comment above
    ``_FRESH_PAGE_SIZE``); the cache is pure performance, never trusted
    blindly — a wrong/stale entry just falls through to the full probe.
    Ignored for plaintext files (their page size is self-describing; no
    reopen hazard).

    ``read_only`` opens an EXISTING file ``mode=ro``: the connection cannot write the file, its log or the
    key, and it never creates one (a missing or empty file raises ``FileNotFoundError``). It exists because
    ``PRAGMA query_only`` does NOT make a connection harmless: the LAST connection on a file that closes
    checkpoints a leftover ``-wal`` into the file and deletes it, with the right key and with a wrong one
    (measured on a real encrypted store: 65 KB of log folded into the file by a read that closed, a wrong
    key included), and that destroys the leftover log a crash left for whoever reads it next. A read-only
    connection leaves the file and its log as they were (the ``-shm`` beside them is the log's index in shared
    memory, rebuilt by any reader; it may create an empty ``-wal`` and a ``-shm`` beside a file that had none,
    which the next read-write open takes over). The
    price: it needs a directory its process can write to, for those two files, and where it cannot have
    them the open fails and reads as a wrong key.
    """
    p = Path(path)
    if existing_no_follow:
        if read_only or sqlcipher_host:
            raise ValueError("existing_no_follow is a read-write open of its own")
        _refuse_unless_regular(p)
    state = is_encrypted_file(p)
    use_key = key if key is not None else get_passphrase()
    if existing_no_follow and state is None:
        raise FileNotFoundError(sentence.said("{p_name} is empty: this open never makes a fresh file", p_name=p.name))
    if read_only and state is None:
        raise FileNotFoundError(sentence.said(
            "{p_name} does not exist or is empty: a read-only open never creates a file",
            p_name=p.name,
        ))

    if state is True:
        if not have_driver():  # pragma: no cover - core dependency
            raise DatabaseLockedError(
                sentence.said(
                    "{p_name} is encrypted but the sqlcipher3 driver is unavailable",
                    p_name=p.name,
                )
            )
        if not use_key:
            raise DatabaseLockedError(sentence.said("{p_name} is encrypted: a passphrase is required", p_name=p.name))
        if cipher_page_size is not None:
            candidates: list[int | None] = [cipher_page_size]
        else:
            resolved = str(p.resolve())
            with _lock:
                cached = _last_good_page_size.get(resolved)
            # The cached hit (if any) goes FIRST — a repeated open of the
            # same path skips straight to the size that actually worked last
            # time. Deduped against the standard list so a match there is
            # never tried twice; the full list + final None always follows,
            # so a stale/wrong cache entry (the file genuinely changed) still
            # self-heals via the complete probe.
            ordered = [cached, *_PAGE_SIZE_CANDIDATES, None] if resolved in _last_good_page_size else [
                *_PAGE_SIZE_CANDIDATES,
                None,
            ]
            seen: set[int | None] = set()
            candidates = []
            for c in ordered:
                if c not in seen:
                    seen.add(c)
                    candidates.append(c)
        conn = None
        winning_candidate: int | None = None
        last_error: list = []
        first_error: list = []
        past_page_one: list = []
        held: BaseException | None = None
        for candidate in candidates:
            # Each attempt pays one key derivation: counted for the pass summary (``open_stats``; numbers only, it is
            # handed the path and whether the file opened, never the key or the exception).
            counted = open_stats.begin()
            conn = _try_open_encrypted(
                p,
                use_key,
                check_same_thread,
                timeout,
                candidate,
                last_error=last_error,
                read_only=read_only,
                existing_no_follow=existing_no_follow,
                # passed only when asked, so the stand-ins of this helper that tests install keep their signature
                **({"immutable": True} if immutable else {}),
            )
            open_stats.end(counted, p, conn is not None)
            if conn is not None:
                winning_candidate = candidate
                break
            if last_error:
                if not first_error:
                    first_error = list(last_error)
                if not past_page_one and getattr(last_error[0], "sqlite_errorcode", None) not in (None, 26):
                    past_page_one = list(last_error)
                if held_by_another(last_error[0]):
                    held = last_error[0]
                    # Row 154: the file is locked by another connection, which no page size changes: every later candidate
                    # would wait out its own busy timeout and pay its own key derivation to fail the same way. It raises
                    # StoreHeldError, chained from this busy error even when an earlier candidate failed another way: the
                    # at-rest status reads it as busy and the unlock routes as "in use" (409), never as a wrong passphrase.
                    # The trade: a lock released after the first busy timeout is not waited out again by the next
                    # candidate (30 s at the default timeout, nine of them before).
                    break
        if conn is None and held is not None:
            raise StoreHeldError(
                sentence.said(
                    "another program is using {p_name} right now, so the passphrase could not be checked",
                    p_name=p.name,
                )
            ) from held
        if conn is None:
            # Chained from the error of the candidate that got PAST page 1 (any code but 26, the HMAC check every wrong
            # page size and every wrong passphrase fails on), else the first candidate's: the LAST candidate is the
            # undeclared default size, whose failure is always code 26, so a damaged schema page under the right key and
            # size read as a wrong passphrase. The first candidate is the right size only when it is cached for the path;
            # a file nothing opened yet in this process reaches its size later in the list.
            cause = (past_page_one or first_error or [None])[0]
            raise WrongPassphraseError(
                sentence.said(
                    "the passphrase does not open {p_name} (or the file is damaged)",
                    p_name=p.name,
                )
            ) from cause
        if cipher_page_size is None:
            with _lock:
                _last_good_page_size[str(p.resolve())] = winning_candidate
        # R819 (1): a page read under a key succeeded, so this very file is encrypted (with whichever key opened it: its salt is
        # what the erase destroys). Only this branch records; a fresh file is recorded by its first keyed reopen.
        _note_open(p, keyed=True)
        return conn

    if state is False:
        _note_open(p, keyed=False)  # R819 (1): plaintext now, whatever this identity was before
        if sqlcipher_host:
            # A plaintext store opened through the encrypting driver, keyless: the same plaintext file, on a connection
            # that can ATTACH an encrypted staged copy with its key (R829 A2 on a plaintext install).
            # Row 1019 (R1061): only while no standard-library connection of this process holds the file, and none may
            # open it until this one closes (:func:`open_hosted`: two SQLite libraries do not see each other's locks).
            from sqlcipher3 import dbapi2 as sqc

            if read_only:
                return open_hosted(p, lambda factory: sqc.connect(
                    _read_only_target(p, immutable=immutable), uri=True, check_same_thread=check_same_thread, timeout=timeout,
                    factory=factory,
                ))
            return open_hosted(p, lambda factory: sqc.connect(
                str(p), check_same_thread=check_same_thread, timeout=timeout, factory=factory))
        if read_only:
            return sqlite3.connect(
                _read_only_target(p, immutable=immutable), uri=True, check_same_thread=check_same_thread, timeout=timeout
            )
        if existing_no_follow:
            return sqlite3.connect(
                _existing_no_follow_target(p), uri=True, check_same_thread=check_same_thread, timeout=timeout
            )
        return sqlite3.connect(str(p), check_same_thread=check_same_thread, timeout=timeout)

    # Fresh file. Decide its at-rest fate EXPLICITLY (never by accident):
    # an explicit caller key outranks the ambient plaintext opt-out; the
    # opt-out outranks the process passphrase; no decision = locked.
    if key:
        if not have_driver():  # pragma: no cover
            raise DatabaseLockedError("sqlcipher3 driver unavailable; cannot create encrypted DB")
        from sqlcipher3 import dbapi2 as sqc

        conn = sqc.connect(str(p), check_same_thread=check_same_thread, timeout=timeout)
        try:
            _apply_key(conn, key)
            # ORDER MATTERS (empirically verified, DB-10 §1b, 2026-07-17): on a fresh
            # SQLCipher connection cipher_page_size MUST be set BEFORE auto_vacuum —
            # setting auto_vacuum first corrupts page 1's HMAC once the schema is
            # written, and the store then fails to reopen AT ALL, not merely at the
            # wrong size. This was proven by the page-size A/B bench's own
            # rebuild_at_pragmas; the bench was removed on 2026-07-31 (Settings review
            # ruling 6) after delivering its verdict, so the ordering fact is recorded
            # here — it is load-bearing for every encrypted store this factory creates.
            page_size = cipher_page_size if cipher_page_size is not None else _FRESH_PAGE_SIZE
            conn.execute(f"PRAGMA cipher_page_size = {int(page_size)}")
            conn.execute(f"PRAGMA auto_vacuum = {_FRESH_AUTO_VACUUM}")
        except BaseException:
            # An engine that refuses the key or a page setting must not leave its connection open; a close that fails too
            # must not replace the error being raised.
            with contextlib.suppress(Exception):
                conn.close()
            raise
        return conn
    if create_encrypted is False or (create_encrypted is None and plaintext_mode()):
        conn = sqlite3.connect(str(p), check_same_thread=check_same_thread, timeout=timeout)
        conn.execute(f"PRAGMA auto_vacuum = {_FRESH_AUTO_VACUUM}")
        _note_open(p, keyed=False)  # R819 (1): a fresh plaintext file never inherits an identity an older file left behind
        return conn
    if use_key:
        if not have_driver():  # pragma: no cover
            raise DatabaseLockedError("sqlcipher3 driver unavailable; cannot create encrypted DB")
        from sqlcipher3 import dbapi2 as sqc

        conn = sqc.connect(str(p), check_same_thread=check_same_thread, timeout=timeout)
        try:
            _apply_key(conn, use_key)
            # Same ordering requirement as the explicit-key branch above.
            page_size = cipher_page_size if cipher_page_size is not None else _FRESH_PAGE_SIZE
            conn.execute(f"PRAGMA cipher_page_size = {int(page_size)}")
            conn.execute(f"PRAGMA auto_vacuum = {_FRESH_AUTO_VACUUM}")
        except BaseException:
            # An engine that refuses the key or a page setting must not leave its connection open; a close that fails too
            # must not replace the error being raised.
            with contextlib.suppress(Exception):
                conn.close()
            raise
        return conn
    raise DatabaseLockedError(
        sentence.said(
            "{p_name} does not exist yet: choose a passphrase (encrypted by default) or set OO_DB_PLAINTEXT=1 "
            "explicitly",
            p_name=p.name,
        )
    )


def connect(
    path: Path | str,
    *,
    key: str | None = None,
    create_encrypted: bool | None = None,
    check_same_thread: bool = True,
    timeout: float = 30.0,
    cipher_page_size: int | None = None,
    read_only: bool = False,
    sqlcipher_host: bool = False,
    existing_no_follow: bool = False,
    immutable: bool = False,
):
    """Open ``path`` (see :func:`_connect` for the driver and key rules) with the search
    index's transform functions registered.

    The article index's sync triggers call them (Q506/Q507, ``src/database/fts_norm.py``),
    so a raw connection without them could not write ``articles`` -- the merge's working
    copy is written through exactly this factory.

    ``read_only=True`` opens an existing file ``mode=ro`` and writes nothing, its leftover log included:
    see :func:`_connect` for why ``PRAGMA query_only`` is not that.

    ``existing_no_follow=True`` (R826 stage 3b, opt-in, the split corpus's segment opens only) opens an EXISTING regular file
    read-write and never creates one: ``mode=rw``, after an ``lstat`` that the name is a regular file itself (see
    :func:`_existing_no_follow_target` for why the link refusal is that ``lstat`` and not SQLite's). A
    missing or empty file, a link or anything else at the name raises ``FileNotFoundError``. Every other caller's open is
    unchanged.

    ``immutable=True`` (R826 stage 4a, opt-in, the split corpus's identity confirmation beside a hot journal only; it needs
    ``read_only=True``) opens ``mode=ro&immutable=1``: no lock is taken and a ``-journal`` is neither read nor rolled back, so
    the file is read as it lies, its uncommitted pages included, and nothing at all is written. Every other caller's open is
    unchanged.

    ``sqlcipher_host=True`` opens a PLAINTEXT file through the encrypting driver, keyless, so the connection can attach
    an encrypted staged copy of an import (R829 A2 on a plaintext install). An encrypted file is unaffected.

    R802: a store in a folder an erase in this process has started on is never opened (``DataFolderErased``): an open of a missing file
    would make a fresh store in the folder being erased, and one that is there is the erase's to destroy."""
    from src.paths import refuse_if_erased, sqlite_target

    if immutable and not read_only:
        raise ValueError("an immutable open is a read-only open")
    _target = sqlite_target(str(path))  # a "file:" URI is read the way SQLite reads it, never let through as a name
    if _target is not None:
        refuse_if_erased(_target)
    _IN_FACTORY.depth = getattr(_IN_FACTORY, "depth", 0) + 1
    try:
        with sqlite_opening():  # R789: no Python read closes a descriptor while this open may be taking a lock
            conn = _connect(
                path,
                key=key,
                create_encrypted=create_encrypted,
                check_same_thread=check_same_thread,
                timeout=timeout,
                cipher_page_size=cipher_page_size,
                read_only=read_only,
                sqlcipher_host=sqlcipher_host,
                existing_no_follow=existing_no_follow,
                immutable=immutable,
            )
    finally:
        _IN_FACTORY.depth -= 1
    from src.database.fts_norm import register

    register(conn)
    _watch_this_connection(path, conn)
    return conn


# --- R827 R7(a): which tables a restore wrote into its working copy ----------------------- #
#
# The import checks a working copy at an intermediate checkpoint with ``PRAGMA quick_check(<table>)`` on the
# tables it WROTE rather than a walk of the whole file (the full walk runs before the run's final activation).
# The write set is taken from SQLite's own authorizer on every connection this factory opens to a watched
# path, so a write through any helper is seen, not only the merge's. It errs toward too many tables: a write
# fired by a trigger counts, a virtual table's write counts its shadow tables (the caller adds them), and
# anything that changes the schema of a table or an index, or rewrites the file (REINDEX, writable_schema,
# incremental_vacuum), or a callback that fails, records ``"*"``: unknown, so the whole file is checked.
#
# Row 834 (maintainer, 2026-12-09): every ATTACH records ``"*"``, the merge's own ATTACH of the staged copy included, so
# a real merge is always followed by the whole-file check before its swap. The scoped check is reached only by a write
# set with no ATTACH in it, and only on a store with incremental auto-vacuum (src.backup.merge._scoped_check_tables).

#: The write set of a watched path: table names, plus "*" when it cannot be known.
WRITE_SET_UNKNOWN = "*"


class _WriteSet(set):
    """A watched write set that also remembers WHY it first became unknown (row 827, a debug aid for CI logs): the
    authorizer action's name and its first argument (a table or pragma name), never a value, a key or a path."""

    first_unknown: str | None = None


def _unknown(seen: set[str], reason: str) -> None:
    if WRITE_SET_UNKNOWN not in seen and isinstance(seen, _WriteSet):
        seen.first_unknown = reason
    seen.add(WRITE_SET_UNKNOWN)


def unknown_reason(path: Path | str) -> str | None:
    """Why the write set of ``path`` first became ``"*"``, or None (not watched, or still known). Debug only."""
    key = _watch_key(path)
    with _WRITE_WATCH_LOCK:
        got = _WRITE_WATCH.get(key) if key is not None else None
    return got.first_unknown if isinstance(got, _WriteSet) else None


_WRITE_WATCH: dict[str, set[str]] = {}
_WRITE_WATCH_LOCK = threading.Lock()
#: Pragmas that rewrite pages of the file when given a value (row 834 adds SQLCipher's re-key, which re-encrypts every
#: page, and ``auto_vacuum``, whose FULL mode moves pages of any table at every commit).
_FILE_WIDE_PRAGMAS = frozenset(
    {"writable_schema", "incremental_vacuum", "schema_version", "rekey", "hexrekey", "auto_vacuum"}
)
#: Pragmas that write the file even with no argument (row 834: ``cipher_migrate`` rewrites an older SQLCipher file whole).
_ALWAYS_FILE_WIDE_PRAGMAS = frozenset({"incremental_vacuum", "optimize", "cipher_migrate"})
#: Row 827: the ONE named allowance. While :func:`planner_stats_refresh_unrecorded` holds a connection, its planner
#: statistics refresh (``PRAGMA analysis_limit``, ``PRAGMA optimize``, the ANALYZE it runs and that ANALYZE's rows in the
#: statistics tables) is left out of the write set. A refresh that has to CREATE a statistics table (``sqlite_stat1`` on a
#: store never analysed; ``sqlite_stat4`` the first time a STAT4 build -- sqlcipher3, macOS's system SQLite -- analyses
#: it) records ``sqlite_master`` and that table's name, never ``"*"``; creating a table under ANY other name, and any other
#: write on that connection, is recorded as always. Safe because :func:`src.backup.merge._scoped_check_tables` always
#: quick-checks ``sqlite_master`` and the statistics tables when they exist, written or not.
_STATS_TABLES = frozenset({"sqlite_stat1", "sqlite_stat4"})
_STATS_REFRESH_PRAGMAS = frozenset({"analysis_limit", "optimize"})
_STATS_REFRESH_CONN: contextvars.ContextVar[object | None] = contextvars.ContextVar("oo_stats_refresh_conn", default=None)


@contextlib.contextmanager
def planner_stats_refresh_unrecorded(conn: object) -> Iterator[None]:
    """Leave ``conn``'s planner statistics refresh out of its watched write set (row 827); see :data:`_STATS_TABLES`."""
    token = _STATS_REFRESH_CONN.set(conn)
    try:
        yield
    finally:
        _STATS_REFRESH_CONN.reset(token)


def _watch_key(path: Path | str) -> str | None:
    try:
        return str(Path(path).resolve())
    except (OSError, RuntimeError, ValueError):
        return None


#: The connect() factory's own opens (the recorder is installed on them): the audit hook below leaves them alone.
_IN_FACTORY = threading.local()


def _unrecorded_open(event: str, args: tuple) -> None:
    """``sys.addaudithook`` for CPython's ``sqlite3.connect`` event: an open of a WATCHED file that did not come through
    :func:`connect` has no recorder, so whatever it writes is unseen and the set becomes unknown. Read-only opens
    (``mode=ro``) cannot write and are left alone. Returns at once when nothing is watched; never raises (an audit
    hook that raises would fail the caller's open)."""
    depth: int = getattr(_IN_FACTORY, "depth", 0)
    if event != "sqlite3.connect" or not _WRITE_WATCH or depth > 0:
        return
    try:
        name = args[0] if args else None
        if isinstance(name, bytes):
            name = os.fsdecode(name)
        if not isinstance(name, (str, os.PathLike)):
            return
        name = os.fspath(name)
        if name.startswith("file:") and "mode=ro" in name.partition("?")[2]:
            return
        from src.paths import sqlite_target

        target = sqlite_target(name)
        key = _watch_key(target) if target else None
        with _WRITE_WATCH_LOCK:
            seen = _WRITE_WATCH.get(key) if key is not None else None
        if seen is not None:
            _unknown(seen, "unrecorded_open")
    except Exception:  # noqa: BLE001 - when this cannot tell, every watched set becomes unknown: the whole file is checked
        with _WRITE_WATCH_LOCK:
            for seen in _WRITE_WATCH.values():
                _unknown(seen, "open_target_unknown")


_AUDIT_HOOK_ADDED = False


def _add_audit_hook_once() -> None:
    global _AUDIT_HOOK_ADDED
    with _WRITE_WATCH_LOCK:
        if _AUDIT_HOOK_ADDED:
            return
        _AUDIT_HOOK_ADDED = True
    sys.addaudithook(_unrecorded_open)


def _another_process_holds(path: Path | str) -> bool | None:
    """Whether ANOTHER process holds a POSIX lock on ``path`` or its ``-wal``/``-shm`` right now: every SQLite connection
    in WAL mode does, for as long as it is open. Read from ``/proc/locks`` by inode, so this process opens no descriptor
    on the files (closing one would drop its own SQLite locks, R789). None where it cannot be told (no ``/proc/locks``:
    every system but Linux). Only a yes or no comes out; no process id is kept."""
    try:
        raw = Path("/proc/locks").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    # Matched by INODE alone (security read, 2026-11-24): on a btrfs subvolume or an overlay, stat()'s device is not the
    # one /proc/locks prints, so a (device, inode) match would miss a foreign holder. An inode shared by another file on
    # another device only costs a whole-file check, the safe direction.
    #
    # RESIDUAL GAP (accepted by Plan, 2026-11-24): a process that opens the file, writes and exits entirely between two
    # probes (every instrumented open and every read of the set) holds no lock when looked at, and is not seen; nor is
    # an idle connection to a file not in WAL mode. The run's final activation always takes the whole-file check, which
    # covers any such write.
    ids: set[int] = set()
    for suffix in ("", "-wal", "-shm"):
        try:
            st = os.stat(f"{path}{suffix}")
        except FileNotFoundError:
            continue
        except OSError:
            return None
        ids.add(st.st_ino)
    return _foreign_lock_in(raw, ids, os.getpid())


def _foreign_lock_in(raw: str, ids: set[int], me: int) -> bool | None:
    """``/proc/locks`` lines: ``N: KIND MODE TYPE PID MAJ:MIN:INODE START END`` (a ``->`` blocked waiter adds one field).
    Any pid other than ours counts: an OFD lock (-1) and a holder in another pid namespace (0) included."""
    for line in raw.splitlines():
        parts = line.replace("->", " ").split()
        try:
            at = next(i for i, part in enumerate(parts) if part.count(":") == 2)
            pid = int(parts[at - 1])
            _maj, _mnr, ino = parts[at].split(":")
            key = int(ino)
        except (StopIteration, ValueError, IndexError):
            continue  # a line not in this shape names no file of ours
        if key in ids and pid != me:
            return True
    return False


def watch_writes(path: Path | str) -> set[str]:
    """Start recording which tables of ``path`` the connections this process opens write; returns the live set
    (shared by every later call for the same path until :func:`unwatch_writes`)."""
    _add_audit_hook_once()
    key = _watch_key(path)
    if key is None:
        return {WRITE_SET_UNKNOWN}
    with _WRITE_WATCH_LOCK:
        fresh = key not in _WRITE_WATCH
        seen = _WRITE_WATCH.setdefault(key, _WriteSet())
    # Row 834: a connection this process opened BEFORE the watch has no recorder, so what it writes would leave the set
    # empty. Only on a fresh set: a later call shares a set whose connections were recorded from its start.
    if fresh and _open_in_this_process(path):
        with _WRITE_WATCH_LOCK:
            _unknown(seen, "open_before_watch")
    return seen


def _open_in_this_process(path: Path | str) -> bool | None:
    """Whether this process holds a descriptor on ``path`` right now (every SQLite connection keeps its main file open
    for its whole life, whatever its driver or journal mode). Read from ``/proc/self/fd`` with ``stat`` only, so no
    descriptor is opened on the file (R789). None where it cannot be told: the systems without ``/proc``, where
    :func:`_another_process_holds` cannot tell either and every set is already unknown at every read. Where ``/proc``
    exists, anything else it cannot tell (an EMFILE from the listing, say) is True: the set becomes unknown.
    The read-only descriptors R789's header reads keep parked on the file (:func:`store_reader`) are not connections and
    are left out, each only while :func:`_still_ours_locked` says the number is still that reader (a foreign double close
    can hand a recorded number to a SQLite connection, row 335; SQLite's descriptors are read-write and fail it)."""
    if not Path("/proc/self/fd").is_dir():
        return None
    try:
        want = os.stat(path)
    except FileNotFoundError:
        return False  # no file yet: nothing can hold it
    except OSError:
        return True
    try:
        fds = os.listdir("/proc/self/fd")
        readers = _parked_reader_numbers()
    except Exception:  # noqa: BLE001 - cannot tell: the set becomes unknown
        return True
    return _fd_on([fd for fd in fds if fd not in readers], (want.st_dev, want.st_ino))


def _parked_reader_numbers() -> set[str]:
    """The descriptor numbers that are still R789's parked header readers, each checked (row 335), and those row 1678 locks a file through
    (``shut_out``): none of them is a connection. A loop of its own (R163)."""
    from src.database.shut_out import descriptor_numbers

    out: set[str] = descriptor_numbers()
    with _hdr_lock:
        for key, held in _hdr_fds.items():
            for fd in held:
                if not _still_ours_locked(fd, key):
                    continue
                out.add(str(fd))
    return out


def _fd_on(fds: list[str], ident: tuple[int, int]) -> bool:
    """Whether one of this process's descriptors ``fds`` (names in ``/proc/self/fd``) is the file ``ident``. A loop of
    its own (R163)."""
    for fd in fds:
        try:
            st = os.stat(f"/proc/self/fd/{fd}")
        except OSError:
            continue  # closed meanwhile, or the directory's own descriptor
        if (st.st_dev, st.st_ino) == ident:
            return True
    return False


# --------------------------------------------------------------------------------------------------------------------- #
#  Row 1019 (R1061): a plaintext file opened through the encrypting driver is held by it alone
# --------------------------------------------------------------------------------------------------------------------- #
#: Row 1019: the refusal when another connection of this process holds the file (fixed words, never a path).
_HELD_BESIDE = ("a database file is open on another connection of this app through the other SQLite library, so it was not "
                "opened beside it; try again once that work has finished")
#: Row 1019: the refusal when this process's open descriptors could not be read (fixed words, never a path).
_CANNOT_TELL = ("it could not be checked whether another connection of this app holds this database file through the other "
                "SQLite library, so it was not opened")


class SharedOpenRefused(sqlite3.OperationalError):
    """Row 1019 (R1061): a plaintext file was not opened through one SQLite library while this process holds it through the
    other. sqlcipher3 and the standard library each carry their own SQLite, and two SQLite libraries in one process do not
    see each other's POSIX locks (row 1020: a sqlcipher3 open can truncate the ``-shm`` under a standard-library connection,
    SIGBUS; a close can remove the ``-wal`` it still uses). A ``sqlite3.OperationalError``, so every caller that handles a
    failed open handles this one. Its words are one of two fixed sentences, never a path or a driver's text, so a record
    may keep them: ``secret_scrub.is_driver_error`` keeps them only while ``args`` is exactly one of ``_oo_fixed_words`` and no
    note was added. Raised inside the handling of a driver error, the record withholds the chain as it does for any driver
    error (stated limit: safe side)."""

    _oo_fixed_words: tuple[str, ...] = (_HELD_BESIDE, _CANNOT_TELL)

    def __init__(self, *, cannot_tell: bool = False) -> None:
        self.cannot_tell = cannot_tell
        super().__init__(_CANNOT_TELL if cannot_tell else _HELD_BESIDE)

    def __reduce__(self) -> tuple[Any, ...]:
        # BaseException rebuilds as cls(*args); this one takes no positional message, so copy and pickle go by the kind.
        return (_rebuild_shared_open_refused, (self.cannot_tell,))


def _rebuild_shared_open_refused(cannot_tell: bool) -> SharedOpenRefused:
    return SharedOpenRefused(cannot_tell=cannot_tell)


#: Row 1019: the identity of a file: (device, inode), or (device, real path) on a volume that reports no inode numbers
#: (FAT/exFAT, some network and FUSE mounts give every file ``st_ino == 0``; keying those by (device, 0) would make every
#: file of the volume one file).
_Ident = tuple[int, int | str]
#: Row 1019: the plaintext files a sqlcipher3 connection of this process holds right now, by identity, with how many.
_HOSTED: dict[_Ident, int] = {}
_HOSTED_LOCK = threading.RLock()  # re-entrant: a finalizer run inside a region that holds it may open a file (the hook)
#: How deep this thread is inside ``_HOSTED_LOCK``: releases are applied only at depth 1, never in the middle of an outer
#: read-modify-write of ``_HOSTED`` that a finalizer interrupted (that would lose a count: a file refused for good).
_hosted_depth = threading.local()
#: One hosted open at a time, from its marking through its second descriptor read, so a count above zero in ``_HOSTED``
#: is always a VERIFIED hosting (a second open of the same file may then skip the reads: no standard-library connection
#: was beside the first, and none has opened since, the audit hook refusing them).
_HOSTING_OPENS = threading.Lock()
#: Files a refused hosted open marked as never verified (row 1190: set before its close is tried, unless the file was
#: already hosted and verified, and set then too if that close fails, only to err on the refusing side: the file is then
#: refused until every count, its first holder's included, is gone),
#: or that a refused open's name led to instead (from the refusal until that connection closes, unless the file was already
#: hosted and verified). A count reaching zero takes the mark away; until then the next hosted open of the file checks again.
_UNVERIFIED: set[_Ident] = set()
#: Releases, queued first and applied by whoever holds ``_HOSTED_LOCK`` next: a close can run inside garbage collection
#: (a finalizer) while another thread holds the lock, and a release applied late only refuses a little longer.
_RELEASES: collections.deque[_Ident] = collections.deque()
_HOSTED_HOOK_ADDED = False
_hook_target: Any = None  # src.paths.sqlite_target, imported once when the hook is installed


def _file_ident(path: Any) -> _Ident | None:
    try:
        st = os.stat(path)
    except (OSError, TypeError, ValueError):
        return None
    if st.st_ino:
        return (st.st_dev, st.st_ino)
    try:
        return (st.st_dev, os.path.realpath(path))
    except (OSError, TypeError, ValueError):
        return None


def _descriptors_on(ident: _Ident) -> int | None:
    """Row 1019: how many descriptors of this process are on the file ``ident`` (every SQLite connection keeps its main
    file open for its whole life, whatever its library; so does any other open of the file), R789's parked header readers
    left out. ``/proc/self/fd`` (Linux) or ``/dev/fd`` (macOS), each number read with ``fstat`` only, so no descriptor is
    opened on the file. None on Windows only, where both libraries' locks are the system's per-handle locks, which each
    library sees. Where it cannot tell, -1: the caller refuses (a system other than Linux, macOS and Windows, a listing
    that cannot be read, a volume without inode numbers whose descriptors cannot be named)."""
    if os.name == "nt":
        return None
    # /dev/fd lists every descriptor on macOS; elsewhere (a BSD without fdescfs) it can list only 0-2: cannot tell.
    listing = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd" if sys.platform == "darwin" else ""
    if not listing or not os.path.isdir(listing):
        return -1
    try:
        names = os.listdir(listing)
        readers = _parked_reader_numbers()
    except Exception:  # noqa: BLE001 - cannot tell: refused
        return -1
    count = 0
    for name in names:
        if name in readers:
            continue
        try:
            st = os.fstat(int(name))
        except (OSError, ValueError):
            continue  # closed meanwhile, or the listing's own descriptor
        if isinstance(ident[1], int):
            if (st.st_dev, st.st_ino) == ident:
                count += 1
        elif st.st_dev == ident[0] and not st.st_ino:
            if listing != "/proc/self/fd":
                return -1  # a descriptor on this inode-less volume that cannot be named
            try:
                if os.path.realpath(os.readlink(os.path.join(listing, name))) == ident[1]:
                    count += 1
            except OSError:
                return -1
    return count


@contextlib.contextmanager
def _hosted_locked() -> Iterator[None]:
    with _HOSTED_LOCK:
        prev = getattr(_hosted_depth, "n", 0)
        try:
            _hosted_depth.n = prev + 1
            yield
            if prev == 0:
                _drain_releases_locked()  # what a finalizer queued inside this section, now that no update is under way
        finally:
            _hosted_depth.n = prev


def _drain_releases_locked() -> None:
    if getattr(_hosted_depth, "n", 0) > 1:
        return  # nested (a finalizer inside an outer section): the outer section applies it when it ends
    while _RELEASES:
        ident = _RELEASES.popleft()
        n = _HOSTED.get(ident, 0) - 1
        if n > 0:
            _HOSTED[ident] = n
        else:
            _HOSTED.pop(ident, None)
            _UNVERIFIED.discard(ident)


def _refuse_hosted_open(event: str, args: tuple) -> None:
    """``sys.addaudithook`` for CPython's ``sqlite3.connect`` event (raised BEFORE the standard library opens anything): an
    open of a file a sqlcipher3 connection of this process holds is refused (raising from an audit hook fails that open).
    Returns at once while nothing is held. sqlcipher3 raises no audit event, so its own opens never reach here. A name
    that starts with ``file:`` is read as a URI (the event does not say whether ``uri=True`` was passed): at worst a
    refusal of a file that was not the one meant. Anything unexpected while something is held refuses, by name."""
    if event != "sqlite3.connect" or not _HOSTED:
        return
    try:
        name = args[0] if args else None
        if isinstance(name, bytes):
            name = os.fsdecode(name)
        if not isinstance(name, (str, os.PathLike)):
            return
        target = _hook_target(os.fspath(name))
        ident = _file_ident(target) if target else None
        if ident is None:
            return
        with _hosted_locked():
            _drain_releases_locked()
            held = _HOSTED.get(ident, 0) > 0
    except Exception:  # noqa: BLE001 - cannot tell while a file is hosted: refused
        held = True
    if held:
        _forget_pending_open()
        raise SharedOpenRefused()


def _forget_pending_open() -> None:
    """A refused open never reports a handle: take back the in-flight mark R789's hook (which ran first) just counted, so
    header readers are not parked for ``_AUDIT_STALE_S`` after every refusal."""
    with _hdr_lock:
        pending = _audit_pending.get(threading.get_ident())
        if pending:
            pending.pop()


def _add_hosted_hook_once() -> None:
    """Install the refusal of standard opens of a hosted file, on every system: on Windows too, where the two libraries
    do see each other's locks, the refusal stays on purpose (one rule everywhere; the files hosted are the app's own
    working copies, which nothing else opens meanwhile, so it costs nothing there)."""
    global _HOSTED_HOOK_ADDED, _hook_target
    with _HOSTED_LOCK:
        if _HOSTED_HOOK_ADDED:
            return
        from src.paths import sqlite_target

        _hook_target = sqlite_target
        sys.addaudithook(_refuse_hosted_open)
        _HOSTED_HOOK_ADDED = True  # only once it is really in place


def _release_hosted(ident: _Ident) -> None:
    """Queue the release and apply it now if the lock is free: never waits (it can run inside garbage collection)."""
    _RELEASES.append(ident)
    if getattr(_hosted_depth, "n", 0):
        return  # this thread is inside a section already: the section applies the queue when it ends
    got = False
    try:
        got = _HOSTED_LOCK.acquire(blocking=False)
        if got:
            _hosted_depth.n = 1
            _drain_releases_locked()
    finally:
        if got:
            _hosted_depth.n = 0
            _HOSTED_LOCK.release()


def hosted_holds(path: Path | str) -> bool:
    """Row 1019: whether a sqlcipher3 connection of this process holds the plaintext file at ``path`` right now."""
    ident = _file_ident(path)
    if ident is None:
        return False
    with _hosted_locked():
        _drain_releases_locked()
        return _HOSTED.get(ident, 0) > 0


def open_hosted(path: Path | str, opener: Any) -> Any:
    """Row 1019 (R1061): open the PLAINTEXT file ``path`` through sqlcipher3 only while no other descriptor of this process
    is on it, and keep every ``sqlite3.connect`` of it refused until that connection closes.

    ``opener(factory)`` makes the connection (the driver's ``connect`` given ``factory=factory``). One hosted open runs at
    a time. The file is marked as hosted (from then on the audit hook refuses any ``sqlite3.connect`` of it), then the descriptors of
    this process are read (:func:`_descriptors_on`): any on the file (a standard-library connection holding it, or any
    other open of it; R789's parked header readers aside) refuses with :class:`SharedOpenRefused` and nothing is opened.
    They are read again once the connection is open: more than its own one refuses too, for a standard-library open that
    passed the hook before the marking and opened since. A standard-library open that passed the hook before the marking
    but reaches its own file open only after that second read is not seen (usually microseconds; longer if that thread is
    descheduled), on files (a merge's working copy, a library part being rewritten, an import's staged member) no other
    part of the app opens meanwhile; and a refusal by the second read closes the new connection, which on POSIX drops
    this process's locks on the file, the racing connection's included.
    The marking ends once the connection's close has succeeded (:class:`~src.database.sqlcipher_hosted.HostedConnection`:
    its own ``close``, or the close its ``__del__`` makes when it is collected unclosed, which runs before the handle is
    freed); a close that fails keeps it, so the file stays refused rather than shared. The proof is per process: another
    process's connection is not this hazard, its locks are seen.
    Stated limit (row 1190): a second open of a file already hosted skips the descriptor reads, and its only check that it
    opened the file that was checked is that the name leads to it again once the open is done; a rename away and back
    during that open is not seen (the files hosted are the app's own private working copies, which nothing renames
    meanwhile). On a volume without inode numbers a file is known by its real path (``_Ident``), so a rename there changes
    its identity: a file renamed while hosted is no longer refused under its new name, and another file put in place under
    the same name during an open is not seen by the end-of-open check."""
    from src.database.sqlcipher_hosted import HostedConnection

    ident = _file_ident(path)
    if ident is None:
        raise FileNotFoundError(sentence.said("{p_name} is not there to open", p_name=Path(path).name))
    _add_hosted_hook_once()
    once = threading.Lock()

    def release() -> None:  # called once the connection's close succeeded; once, even from two threads
        if once.acquire(blocking=False):
            _release_hosted(ident)

    with _HOSTING_OPENS:
        with _hosted_locked():
            _drain_releases_locked()
            # Verified (one hosted open at a time): no standard-library connection beside the first, none opened since.
            already = _HOSTED.get(ident, 0) > 0 and ident not in _UNVERIFIED
            _HOSTED[ident] = _HOSTED.get(ident, 0) + 1
        conn = None
        try:
            if not already:
                seen = _descriptors_on(ident)
                if seen == -1:
                    raise SharedOpenRefused(cannot_tell=True)
                if seen:
                    raise SharedOpenRefused()
            conn = opener(HostedConnection)
            conn._oo_release = release  # from here every successful close releases it, collected or not
            now = _file_ident(path)
            if now != ident:
                if now is not None:
                    # Row 1190: the connection may be on THAT file, never checked and never marked: marked as soon as the
                    # open returns (never verified), so no new standard-library open lands beside it while the refusal
                    # closes the connection; that close (or a later one, if it fails) releases both files.
                    _mark_swapped(conn, now, release)
                raise SharedOpenRefused()  # the name led to another file by the end of the open: that one was never checked
            if not already:
                seen = _descriptors_on(ident)
                if seen == -1:
                    raise SharedOpenRefused(cannot_tell=True)
                if seen not in (None, 1):
                    raise SharedOpenRefused()  # a holder beside its own descriptor, or (0) not the file that was checked
        except BaseException:
            if conn is None:
                release()
            else:
                # Row 1190: a file not verified before this open is marked as never verified BEFORE the close is tried, so
                # a failed close, or an interrupt landing in the close, cannot leave this never-checked marking read as
                # checked (before, only an ``Exception`` from the close marked it, after the fact). A close that releases
                # takes the mark away with the count (``_drain_releases_locked``). Stated limit: an interrupt landing in the
                # few steps between entering this handler and the mark (the lock's setup, the ``add``) still leaves it
                # unmarked; closing that would take signal masking. A file already hosted and verified keeps its standing:
                # the connection beside its holder is a sqlcipher3 one, which leaves that verification true (unless its close
                # fails, below, which marks it only to err on the refusing side).
                if not already:
                    with _hosted_locked():
                        _UNVERIFIED.add(ident)
                try:
                    conn.close()
                except BaseException as close_exc:  # still open: its __del__ releases after its close
                    if already:  # errs on the refusing side: refused until every count, the holder's too, is gone
                        with _hosted_locked():
                            _UNVERIFIED.add(ident)
                    if not isinstance(close_exc, Exception):
                        raise  # an interrupt goes on in place of the refusal (which stays its __context__)
                else:
                    release()  # closed (whether or not its release was attached yet); once only
            raise
    return conn


def _mark_swapped(conn: Any, swapped: _Ident, release: Any) -> None:
    """Row 1190: a hosted open whose name led to ANOTHER file (``swapped``) by the end of the open is refused; until its
    connection has closed, that file is marked as hosted (and as never verified, unless it was already hosted and verified),
    and the connection's successful close (its own, or the one its ``__del__`` makes) releases both files, each once. Stated limits: ``swapped`` is where the name led just
    after the open, the best this process can tell of the file the driver opened (a name that then led nowhere marks
    nothing); a standard-library connection ALREADY on that file is not seen, only new opens of it are refused (and the
    refusal's close of the sqlcipher3 connection, which has run no statement, happens beside it and drops this process's
    POSIX locks on that file, that connection's included); and an
    asynchronous interrupt inside the locked section below can leave the file counted with nothing to give it back (refused
    until the app restarts) or marked unverified at a count of zero (one extra descriptor read): the refusing side, both.
    A swapped file already hosted and verified keeps that standing even when the refusal's close fails and this count is
    never given back: while any count stands the audit hook refuses every standard-library open of it, so no such connection
    joins the sqlcipher3 ones (the original file is marked again in that case only to err on the refusing side)."""
    once = threading.Lock()
    taken: list[bool] = []  # set AFTER the count is taken (the other order could give back another holder's count)

    def release_both() -> None:
        release()
        if taken and once.acquire(blocking=False):
            _release_hosted(swapped)

    conn._oo_release = release_both  # first: from here any successful close gives back whatever was taken
    with _hosted_locked():
        _drain_releases_locked()
        # A file not hosted yet is marked as never verified; one already counted keeps its own standing (a verified
        # hosting means no standard-library connection was on it, and none has opened since).
        if _HOSTED.get(swapped, 0) == 0:
            _UNVERIFIED.add(swapped)
        _HOSTED[swapped] = _HOSTED.get(swapped, 0) + 1
        taken.append(True)


def refuse_keyless_attach_beside_standard(conn: Any, path: Path | str) -> None:
    """Row 1019: before a sqlcipher3 connection ATTACHes the PLAINTEXT file ``path`` (``KEY ''``), refuse with
    :class:`SharedOpenRefused` while another descriptor of this process is on it (a standard-library connection holding it:
    two SQLite libraries on one file). Before a standard-library connection ATTACHes it, refuse while a sqlcipher3 one
    hosts it (the audit hook sees no ATTACH). The ATTACHed file is not marked as hosted: these are an import's own staged
    members, which nothing else of the app opens while they are attached keyless (stated limit). Row 1190: the one open
    beside an attached staged copy, the integrity walk that runs beside a merge (``merge._quick_check_alongside``), reads
    a staged CORPUS, which is always sealed (keyed) before the merge attaches it, so it never meets a keyless ATTACH.
    Stated limit, safe side: on the sqlcipher3 side every other descriptor on the file counts, another sqlcipher3
    connection's too, so a plaintext file a hosted connection holds is refused rather than attached beside it."""
    refusal = keyless_attach_refusal(conn, path)
    if refusal is not None:
        raise refusal


def keyless_attach_refusal(conn: Any, path: Path | str) -> SharedOpenRefused | None:
    """The refusal :func:`refuse_keyless_attach_beside_standard` would raise, handed back instead (None: the ATTACH may
    go ahead), for a caller that words it in its own terms (``lane_merge``)."""
    if _is_sqlcipher_conn(conn):
        ident = _file_ident(path)
        seen = _descriptors_on(ident) if ident is not None else None
        if seen == -1:
            return SharedOpenRefused(cannot_tell=True)
        if seen:
            return SharedOpenRefused()
    elif hosted_holds(path):
        return SharedOpenRefused()
    return None


def watched_writes(path: Path | str) -> set[str] | None:
    """The write set recorded for ``path`` so far, or None when it is not watched (unknown).

    The set is a proof only while every writer of the file was recorded (Plan, row 408 R7a: fail safe by default).
    Writes from this process through :func:`connect` are; an open of the file through the standard driver anywhere
    else in this process makes the set unknown (:func:`_unrecorded_open`). ``sqlcipher3`` raises no audit event, so its
    direct importers are a reviewed, test-pinned list instead (none opens a working copy). Another process holding the file open
    now, or a system where that cannot be told, makes it unknown here. A process that reports its own tables adds them
    to the set :func:`watch_writes` returns (or adds :data:`WRITE_SET_UNKNOWN`)."""
    key = _watch_key(path)
    with _WRITE_WATCH_LOCK:
        got = _WRITE_WATCH.get(key) if key is not None else None
    if got is None:
        return None
    _note_foreign_holder(path, got)
    with _WRITE_WATCH_LOCK:
        return set(got)


def _note_foreign_holder(path: Path | str, seen: set[str]) -> None:
    try:
        held = _another_process_holds(path)
    except Exception:  # noqa: BLE001 - could not be told: unknown
        held = None
    if held is not False:
        with _WRITE_WATCH_LOCK:
            _unknown(seen, "foreign_holder" if held else "holders_unknown")


def unwatch_writes(path: Path | str) -> None:
    key = _watch_key(path)
    if key is not None:
        with _WRITE_WATCH_LOCK:
            _WRITE_WATCH.pop(key, None)


def _watch_this_connection(path: Path | str, conn) -> None:
    if not _WRITE_WATCH:
        return
    key = _watch_key(path)
    with _WRITE_WATCH_LOCK:
        seen = _WRITE_WATCH.get(key) if key is not None else None
    if seen is None:
        return
    _note_foreign_holder(path, seen)  # sampled at every open as well as at the check, so a holder that leaves early is seen
    # The authorizer's action codes are SQLite's own C constants, the same numbers in every driver (sqlite3, sqlcipher3).
    import sqlite3 as _s

    ok = _s.SQLITE_OK
    writes = {_s.SQLITE_INSERT, _s.SQLITE_UPDATE, _s.SQLITE_DELETE}
    triggers = {_s.SQLITE_CREATE_TRIGGER, _s.SQLITE_DROP_TRIGGER}
    file_wide = {
        _s.SQLITE_CREATE_TABLE, _s.SQLITE_DROP_TABLE, _s.SQLITE_CREATE_INDEX, _s.SQLITE_DROP_INDEX,
        _s.SQLITE_ALTER_TABLE, _s.SQLITE_CREATE_VTABLE, _s.SQLITE_DROP_VTABLE, _s.SQLITE_REINDEX,
    }
    pragma = _s.SQLITE_PRAGMA
    create_table = _s.SQLITE_CREATE_TABLE
    attach = _s.SQLITE_ATTACH
    analyze = _s.SQLITE_ANALYZE

    names = {  # the authorizer's action codes, by their C names (for the first-unknown reason only)
        _s.SQLITE_CREATE_INDEX: "SQLITE_CREATE_INDEX",
        _s.SQLITE_CREATE_TABLE: "SQLITE_CREATE_TABLE",
        _s.SQLITE_CREATE_TRIGGER: "SQLITE_CREATE_TRIGGER",
        _s.SQLITE_CREATE_VIEW: "SQLITE_CREATE_VIEW",
        _s.SQLITE_DELETE: "SQLITE_DELETE",
        _s.SQLITE_DROP_INDEX: "SQLITE_DROP_INDEX",
        _s.SQLITE_DROP_TABLE: "SQLITE_DROP_TABLE",
        _s.SQLITE_DROP_TRIGGER: "SQLITE_DROP_TRIGGER",
        _s.SQLITE_DROP_VIEW: "SQLITE_DROP_VIEW",
        _s.SQLITE_INSERT: "SQLITE_INSERT",
        _s.SQLITE_PRAGMA: "SQLITE_PRAGMA",
        _s.SQLITE_READ: "SQLITE_READ",
        _s.SQLITE_SELECT: "SQLITE_SELECT",
        _s.SQLITE_TRANSACTION: "SQLITE_TRANSACTION",
        _s.SQLITE_UPDATE: "SQLITE_UPDATE",
        _s.SQLITE_ATTACH: "SQLITE_ATTACH",
        _s.SQLITE_DETACH: "SQLITE_DETACH",
        _s.SQLITE_ALTER_TABLE: "SQLITE_ALTER_TABLE",
        _s.SQLITE_REINDEX: "SQLITE_REINDEX",
        _s.SQLITE_ANALYZE: "SQLITE_ANALYZE",
        _s.SQLITE_CREATE_VTABLE: "SQLITE_CREATE_VTABLE",
        _s.SQLITE_DROP_VTABLE: "SQLITE_DROP_VTABLE",
        _s.SQLITE_FUNCTION: "SQLITE_FUNCTION",
        _s.SQLITE_SAVEPOINT: "SQLITE_SAVEPOINT",
        _s.SQLITE_RECURSIVE: "SQLITE_RECURSIVE",
    }

    def _why(action, arg1, db) -> str:  # the action and a name, never arg2 (a PRAGMA's value can be a key) or a path
        name = None if action == attach else arg1
        return f"{names.get(action, action)}({name!r}, db={db!r})"

    def _record(action, arg1, arg2, db, _trigger):  # names only: a PRAGMA's value (a key, say) is never kept
        try:
            if action == attach:
                # VACUUM attaches a scratch database ('') and rewrites every page through it; an ATTACH of a watched file
                # writes it under another name. Either way the set cannot say what changed (security reads, 2026-11-24).
                # Row 834: EVERY ATTACH, a literal name of an unwatched file included (a name the authorizer is shown
                # can still reach the watched file: a link, a URI). The merge's own bound ATTACH of the staged copy is
                # one of them, on purpose (maintainer, 2026-12-09): a real merge keeps the whole-file check.
                _unknown(seen, _why(action, arg1, db))
                return ok
            if isinstance(db, str) and db.startswith("vacuum_"):
                _unknown(seen, _why(action, arg1, db))
                return ok
            if db not in (None, "main"):
                return ok
            if _STATS_REFRESH_CONN.get() is conn and (
                action == analyze
                or (action == pragma and str(arg1 or "").lower() in _STATS_REFRESH_PRAGMAS)
                or (action in writes and str(arg1 or "") in _STATS_TABLES)
            ):
                return ok  # row 827's named allowance: the statistics refresh only, never the schema or "*"
            if _STATS_REFRESH_CONN.get() is conn and action == create_table and str(arg1 or "") in _STATS_TABLES:
                seen.update(("sqlite_master", str(arg1)))  # the schema row and the new table, both checked by name
                return ok
            if action == analyze:
                _unknown(seen, _why(action, arg1, db))  # a repeat ANALYZE rewrites sqlite_stat1 with no INSERT the authorizer sees
            elif action in writes and arg1:
                seen.add(str(arg1))
            elif action in triggers:
                seen.add("sqlite_master")  # the schema itself is checked; the tables keep their pages
            elif action in file_wide:
                _unknown(seen, _why(action, arg1, db))
            elif action == pragma and str(arg1 or "").lower() in _ALWAYS_FILE_WIDE_PRAGMAS:
                _unknown(seen, _why(action, arg1, db))  # these write with no argument (``incremental_vacuum``, ``optimize``)
            elif action == pragma and arg2 is not None and str(arg1 or "").lower() in _FILE_WIDE_PRAGMAS:
                _unknown(seen, _why(action, arg1, db))
        except Exception:  # noqa: BLE001 - recording never refuses a statement; it makes the set unknown instead
            _unknown(seen, "recorder_error")
        return ok

    try:
        conn.set_authorizer(_record)
    except Exception:  # noqa: BLE001 - a connection that cannot record makes the set unknown: the whole file is checked
        _unknown(seen, "set_authorizer_failed")


def state_for_header(header: bool | None) -> str:
    """The lock-state DECISION, given the file's header reading.

    Split out of :func:`locked_state` so the middleware can reach it with a
    CACHED header (S3.6) without a second copy of the decision -- two
    implementations of one rule drift, and this one decides whether the app
    answers at all. The passphrase/plaintext inputs are read LIVE here, so only
    the file read is ever cached; unlocking changes the answer immediately.
    """
    if header is False:
        return "unlocked-plaintext"
    if header is True:
        return "unlocked-encrypted" if get_passphrase() else "locked"
    if plaintext_mode() or get_passphrase():
        return "unlocked-plaintext" if plaintext_mode() else "unlocked-encrypted"
    return "fresh"


def locked_state(path: Path | str) -> str:
    """One word for the boot machine + doctor: unlocked-plaintext |
    unlocked-encrypted | locked | fresh. Reads the header every call -- callers
    pass arbitrary paths (staged artifacts, backup members), so this one is
    deliberately uncached; :func:`main_header_state` is the hot-path variant."""
    return state_for_header(is_encrypted_file(path))


# --- S3.6: the header read, off the request path --------------------------- #
#
# The lock middleware runs for EVERY request -- every API call and every static
# asset -- and reached is_encrypted_file, i.e. exists() + stat() + open() +
# read(16) on the live store. MEASURED here: 19 us per call page-cached, 95 us
# with the page evicted before each call (4.9x) on a healthy disk. Small either
# way, and it is blocking file I/O on the EVENT LOOP that the answer does not
# need: the header changes only when the store file itself is created, replaced
# or wiped, and every one of those paths is ours.
#
# So the header is cached with BOTH belts the brief asks for: explicit
# invalidation from each mutator (enumerated at the call sites), and a short TTL
# so a path someone forgets to enumerate self-heals in seconds rather than
# never. The passphrase is NOT cached -- see state_for_header.
# Three separate variables rather than one dict[str, object]: the three values
# have three different types, and a heterogeneous dict would only be readable
# through casts -- which is how a cache starts returning the wrong field.
_HEADER_TTL_S = 5.0
_header_path: str | None = None
_header_value: bool | None = None
_header_at: float = 0.0
_header_lock = threading.Lock()


def invalidate_header_cache() -> None:
    """Forget the cached store header. Call from EVERY path that creates,
    replaces or removes the live database file."""
    global _header_path
    with _header_lock:
        _header_path = None


def main_header_state(path: Path | str) -> bool | None:
    """:func:`is_encrypted_file` for the live store, cached (see above)."""
    global _header_path, _header_value, _header_at
    key = str(path)
    now = time.monotonic()
    with _header_lock:
        if _header_path == key and (now - _header_at) < _HEADER_TTL_S:
            return _header_value
    header = is_encrypted_file(path)
    with _header_lock:
        _header_path, _header_value, _header_at = key, header, now
    return header


def attach(conn, path: Path | str, alias: str) -> None:
    """ATTACH a staged database. A staged corpus or custody log the import keyed (R829 A, ``src.backup.staged_key``)
    is attached with its key as a bound parameter; anything else is a PLAINTEXT member (lanes, files). On a SQLCipher
    connection the empty KEY clause is mandatory or the attached DB would inherit the main key; stdlib sqlite3 has no
    KEY clause."""
    from src.backup.staged_key import attach_staged

    if attach_staged(conn, path, alias):
        return
    with sqlite_opening():  # R789: an ATTACH opens a file the audit hook does not see
        refuse_keyless_attach_beside_standard(conn, path)  # row 1019: the audit hook sees no ATTACH
        if _is_sqlcipher_conn(conn):
            conn.execute(f'ATTACH DATABASE ? AS "{alias}" KEY \'\'', (str(path),))
        else:
            conn.execute(f'ATTACH DATABASE ? AS "{alias}"', (str(path),))


def _is_sqlcipher_conn(conn) -> bool:
    return "sqlcipher" in type(conn).__module__


def _export(conn, alias: str) -> None:
    # Every real caller passes a fixed module-level literal ("snap"/"enc") for
    # the ATTACHed alias it just created — the assertion makes a future caller
    # that derives ``alias`` from anything else (a filename, a table name) fail
    # loudly here rather than silently opening a single-quote breakout inside
    # sqlcipher_export's string argument; _sql_literal_escape is the belt
    # underneath that suspenders, so a legitimately quote-containing value
    # (should this ever loosen) still produces a correct, safe literal.
    assert alias.isalnum(), f"_export alias must be alphanumeric, got {alias!r}"
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT sqlcipher_export('{_sql_literal_escape(alias)}')")
    finally:
        cur.close()


def _match_source_pragmas(conn, alias: str) -> None:
    """Read the SOURCE connection's REAL ``page_size``/``auto_vacuum`` and
    declare the SAME values on the freshly-ATTACHed ``alias`` target, BEFORE
    ``sqlcipher_export`` creates its schema (an empty ATTACHed encrypted
    database otherwise defaults to SQLCipher's compiled-in page size,
    regardless of the source's real size — found empirically while building
    DB-10 §1b: a merge/restore cycle silently downgraded a fresh 16384-page
    corpus back to 4096 through exactly this gap, which connect()'s reopen
    probe survives [it never fails to open] but which would otherwise
    silently erase the §1b performance ruling on every corpus that goes
    through a routine snapshot/restore). This is the natural extension of
    this module's own stated principle — a snapshot/re-encrypt "must never
    silently change" the source's characteristics; that already covered the
    encryption state, this covers the page framing too. Order matters (see
    connect()'s fresh-file branches): cipher_page_size before auto_vacuum."""
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    auto_vacuum = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0])
    conn.execute(f"PRAGMA {alias}.cipher_page_size = {page_size}")
    conn.execute(f"PRAGMA {alias}.auto_vacuum = {auto_vacuum}")


#: R794: the one sentence said when a plaintext copy failed part-way and its unfinished file could not be removed. It names the
#: path (the operator must find it) and nothing else: no key, no driver text. Translated x12 through ``ooServerText``.
SNAPSHOT_LEFT_ON_DISK = (
    'A plaintext copy of the store did not finish, and the unfinished file could not be removed: an incomplete plaintext copy may '
    'still be on disk at "{path}". It is not a usable snapshot; check that file and delete it yourself.'
)
class SnapshotLeftOnDisk(OSError):
    """R794: a plaintext copy failed part-way and the unfinished file it made could not be removed. The message is
    :data:`SNAPSHOT_LEFT_ON_DISK` with the path; raised with no cause or context, so no driver text travels with it and the
    words reach the operator whole (``http_detail`` keeps only the class of a chain that holds a driver's error)."""

    def __init__(self, path: Path) -> None:
        super().__init__(SNAPSHOT_LEFT_ON_DISK.format(path=path))
        self.path = path


#: R799: said when the private folder was moved during the copy and its files could not be removed (no handle on it could be held,
#: as on Windows, or removing through the handle failed). Translated x12 through ``ooServerText``.
SNAPSHOT_FOLDER_MOVED = (
    "A plaintext copy of the store did not finish, and its private folder was moved during the copy, so the unfinished file could "
    'not be removed: an incomplete plaintext copy may still be on disk, in the folder that was at "{path}". It is not a usable '
    "snapshot; find that folder, check it and delete it yourself."
)


class SnapshotFolderMoved(SnapshotLeftOnDisk):
    """R799: :class:`SnapshotLeftOnDisk` for a private folder moved during the copy whose files could not be removed."""

    def __init__(self, path: Path) -> None:
        OSError.__init__(self, SNAPSHOT_FOLDER_MOVED.format(path=path))
        self.path = path


def _make_new(dest_p: Path) -> tuple[int, int]:
    """Create ``dest_p`` as a new, empty regular file (never through a link, never over a file already there) and return its
    device and inode: the identity :func:`_remove_made` removes by, so a failure removes the file this call made and nothing
    else. An empty file opens as a new database; the descriptor is closed before SQLite opens the name."""
    fd = os.open(dest_p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0),
                 0o644)
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    return st.st_dev, st.st_ino


def _still_made(dest_p: Path, made: tuple[int, int]) -> bool:
    """Whether ``dest_p`` is still the regular file :func:`_make_new` created (the name not followed)."""
    try:
        st = os.lstat(dest_p)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) == made


#: R799: every plaintext snapshot is written inside a fresh private folder with this name start, made beside its destination (so the
#: finished file is moved into place on the same file system) and removed whole on any failure. A folder left by a crash is removed at
#: the next snapshot in that folder and at start, only under the conditions :func:`sweep_snapshot_leftovers` lists.
SNAPSHOT_WORK_PREFIX = ".oo-snapshot-"
#: A leftover touched more recently than this may belong to a copy still running in another process: left for a later sweep.
_LEFTOVER_QUIET_S = 15 * 60
_active_work: set[str] = set()  # this process's private folders while their copy runs: never swept
_active_lock = threading.Lock()


def _dir_identity(path: Path) -> tuple[int, int] | None:
    """Device and inode of ``path`` when it is a real folder (the name not followed), else ``None``."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino) if stat.S_ISDIR(st.st_mode) else None


def _open_dir(work: Path, ident: tuple[int, int] | None) -> int | None:
    """A descriptor of the private folder ``work`` just made, held for the whole copy so its files are removed through it wherever
    the folder has been moved to; ``None`` where the platform cannot hold one (Windows) or the folder is not the one made."""
    if ident is None or os.unlink not in os.supports_dir_fd or not hasattr(os, "O_DIRECTORY"):
        return None
    try:
        fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    st = os.fstat(fd)
    if (st.st_dev, st.st_ino) != ident:
        os.close(fd)
        return None
    return fd


def _empty_held(work: Path, ident: tuple[int, int], fd: int) -> bool:
    """Empty the private folder through the descriptor held since it was made (R799, the coordinator's R794 condition): its files go
    wherever the folder now sits, even renamed away mid-copy. The emptied folder is then removed by name only while the name still
    holds it; an empty folder left elsewhere holds no copy. Returns whether no file of the copy is left. Never raises."""
    try:
        for name in os.listdir(fd):
            with contextlib.suppress(OSError):  # one entry that fails never keeps the others; what stays is said below
                os.unlink(name, dir_fd=fd)  # never follows; a sub-folder (never made here) fails, and the copy is said to be left
        if os.listdir(fd):
            return False
    except OSError:
        return False
    if _dir_identity(work) == ident:
        with contextlib.suppress(OSError):
            os.rmdir(work)
    return True


def _empty_and_remove(work: Path, ident: tuple[int, int], fd: int | None = None) -> bool:
    """Remove ``work`` and the files in it while it is still the folder ``ident`` names, never through a link: each entry is
    unlinked by name (an unlink never follows a link) and a sub-folder is never entered. Relative to a descriptor of the folder
    where the platform allows it, so a folder swapped for a link mid-way is not walked. With ``fd`` (the descriptor held since the
    folder was made) the files go through it wherever the folder now sits. Returns whether no file of it is left. Never raises."""
    if fd is not None:
        return _empty_held(work, ident, fd)
    try:
        if _dir_identity(work) != ident:
            return False
        if os.unlink in os.supports_dir_fd and hasattr(os, "O_DIRECTORY"):
            fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
            try:
                st = os.fstat(fd)
                if (st.st_dev, st.st_ino) != ident:
                    return False
                for name in os.listdir(fd):
                    os.unlink(name, dir_fd=fd)  # a sub-folder (never made here) fails, and the folder stays: said by the caller
            finally:
                os.close(fd)
        else:  # Windows: by name, the folder's identity checked again before each entry and each entry not followed
            for name in os.listdir(work):
                entry = work / name
                if _dir_identity(work) != ident or stat.S_ISDIR(os.lstat(entry).st_mode):
                    return False
                os.unlink(entry)
        if _dir_identity(work) != ident:
            return False
        os.rmdir(work)
        return True
    except OSError:
        # a name that vanished mid-walk may be the folder moved away with the copy still in it: never said to be removed
        return False


def _place(inner: Path, dest_p: Path) -> None:
    """Give the finished copy its name. The name is checked without following it and is never replaced: a hard link fails if
    anything (a file, a link) holds the name; where hard links are not available (some removable drives) the name is checked
    again and the file renamed, a rename that replaces a link replaces the link itself and never writes through it."""
    if os.path.lexists(dest_p):
        raise FileExistsError(errno.EEXIST, "the snapshot's name was taken during the copy")
    if os.name != "nt":
        try:
            os.link(inner, dest_p, follow_symlinks=False)
        except FileExistsError:
            raise
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK):
                raise
        else:
            return  # the private name goes with its folder: the caller records the placement first
        if os.path.lexists(dest_p):
            raise FileExistsError(errno.EEXIST, "the snapshot's name was taken during the copy")
    os.rename(inner, dest_p)  # Windows refuses an existing name


def _masked_place(name: str, *, in_data: bool = True) -> str:
    """A private folder's place for the log (R736): its folder as a role (the data folder, or ``...`` elsewhere), its own name
    masked. No user name or home folder is written."""
    from src.database.address_mask import masked_path

    return ("<data>/" if in_data else ".../") + masked_path(name)


def _lock_folder(held: int | None) -> None:
    """Row 1020: an exclusive ``flock`` on a private folder for as long as its copy is read (POSIX). The start-up sweep of
    another process tries the same lock without waiting and leaves the folder when it cannot take it. Never raises."""
    if held is None or os.name == "nt":
        return
    with contextlib.suppress(OSError):
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _folder_in_use(held: int | None) -> bool:
    """Whether another process holds :func:`_lock_folder`'s lock on the folder ``held`` names (POSIX; never on Windows)."""
    if held is None or os.name == "nt":
        return False
    try:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


def _overwrite_and_remove(work: Path, ident: tuple[int, int], *, in_data: bool = False) -> bool:
    """A leftover private folder's plaintext files are overwritten before they are removed (row 1020, R1015: the plaintext-removal
    rule), through a descriptor of the folder held for both steps. Returns whether no file of it is left. Never raises."""
    held = _open_dir(work, ident)
    try:
        if _folder_in_use(held):  # a copy another process is still reading (row 1020)
            return False
        try:
            _overwrite_private(work, ident, held, in_data=in_data)
        finally:
            removed = _empty_and_remove(work, ident, held)
        return removed
    finally:
        if held is not None:
            with contextlib.suppress(OSError):
                os.close(held)


def _in_data_folder(folder: Path) -> bool:
    """Whether ``folder`` is inside the data folder (the start-up sweep's own test), so its log lines say ``<data>/`` the way the
    sweep's do (Opus delta read of #2706). Never raises: anything unreadable is said as outside (``.../``)."""
    try:
        # a reader: never makes or checks the data folder for a label (R802)
        from src.paths import data_dir_path

        root = Path(os.path.realpath(data_dir_path()))
        here = Path(os.path.realpath(folder))
        return here == root or root in here.parents
    except Exception:  # noqa: BLE001 - a label only
        return False


def _live_library_folder() -> Path | None:
    """The real folder of the library the app is configured with, or ``None``. Never raises."""
    try:
        from src.api.unlock import main_db_path

        live = main_db_path()
        # Row 1022(b): an in-memory DATABASE_URL (or one naming no file) has no folder and no private copies: it adds none to the
        # sweep. A relative one is opened against the folder the app runs in, and its private copies are made there, so that folder
        # is the library's and stays swept (security read A of #2706). Limit: a dialect or query-string URL gives a folder named from
        # the URL's text, which does not exist, so the sweep finds nothing there and removes nothing (Opus read B of #2706).
        if live is None or live.name in ("", ":memory:") or str(live).startswith("sqlite:"):
            return None
        return Path(os.path.realpath(os.path.dirname(os.path.abspath(live))))
    except Exception:  # noqa: BLE001 - no live library: only the data folder is swept
        return None


def sweep_snapshot_leftovers(folder: Path | str) -> int:
    """Remove the private folders a crashed snapshot left in ``folder`` (R799). A folder is removed ONLY when it is a real folder
    (not a link), owned by the user running the app, carries :data:`SNAPSHOT_WORK_PREFIX`, sits directly inside the data folder (or
    a folder inside it, or the live library's own folder where that is elsewhere: row 1020 copies beside it), is not this
    process's running copy, is not locked by another process's copy (row 1020), and nothing in it changed for
    :data:`_LEFTOVER_QUIET_S`. Anything else with the prefix is left as it is and named in the log, masked. Where the owner cannot
    be read (Windows), nothing is removed. Each file of a folder removed is overwritten first (row 1020). Returns how many were
    removed. Never raises."""
    removed = 0
    try:
        from src.paths import data_dir

        root = Path(os.path.realpath(data_dir()))
        here = Path(os.path.realpath(folder))
        in_data = here == root or root in here.parents
        if not in_data and here != _live_library_folder():
            return 0
        entries = [e.name for e in os.scandir(here) if e.name.startswith(SNAPSHOT_WORK_PREFIX)]
    except Exception:  # noqa: BLE001 - a sweep never stops a snapshot or the start
        return 0
    for name in entries:
        path = here / name
        try:
            with _active_lock:
                if os.path.realpath(path) in _active_work:
                    continue
            st = os.lstat(path)
            why = None
            if not stat.S_ISDIR(st.st_mode):
                why = "not a folder"
            elif not hasattr(os, "getuid"):
                why = "its owner cannot be checked on this system"
            elif st.st_uid != os.getuid():
                why = "owned by another user"
            else:
                newest = max([st.st_mtime] + [os.lstat(path / n).st_mtime for n in os.listdir(path)])
                if time.time() - newest < _LEFTOVER_QUIET_S:
                    why = "changed recently (a copy may still be running)"
            if why is None and _overwrite_and_remove(path, (st.st_dev, st.st_ino), in_data=in_data):
                removed += 1
                _LOG.info("removed a snapshot folder a stopped copy left: %s", _masked_place(name, in_data=in_data))
                continue
            _LOG.warning("a snapshot folder was left as it is (%s): %s", why or "it could not be removed",
                         _masked_place(name, in_data=in_data))
        except Exception:  # noqa: BLE001 - one entry never stops the others
            _LOG.warning("a snapshot folder was left as it is (it could not be read): %s", _masked_place(name, in_data=in_data))
    return removed


def snapshot_to_plaintext(src: Path | str, dest: Path | str) -> Path:
    """Consistent PLAINTEXT snapshot of ``src`` (artifact members; the artifact's
    own envelope is the at-rest protection there).

    R794: a name this returns is always a WHOLE copy. R799: the copy is written inside a fresh private folder made beside ``dest``
    (``mkdtemp``: a new, unpredictable name made atomically; mode 0700, owner-only on POSIX; on Windows, with the Python 3.13 this app
    requires, an access list limited to the owner, SYSTEM and Administrators) and is given
    its name only once finished, the name checked without following it and never replaced (:func:`_place`). On any failure the
    whole private folder is removed, never through a link; if that removal fails, :class:`SnapshotLeftOnDisk` names the path that
    may still hold an incomplete plaintext copy (an interrupt is raised again as it was, carrying that path, with the path logged
    as an error). It narrows where plaintext can land; it does not make that impossible for a program running as the same user."""
    src_p, dest_p = Path(src), Path(dest)
    dest_p.parent.mkdir(parents=True, exist_ok=True)
    dest_p.unlink(missing_ok=True)
    sweep_snapshot_leftovers(dest_p.parent)
    import tempfile

    work = Path(tempfile.mkdtemp(prefix=SNAPSHOT_WORK_PREFIX, dir=dest_p.parent))
    with _active_lock:
        _active_work.add(os.path.realpath(work))  # the sweep compares real paths: a data folder reached through a link still matches
    ident = _dir_identity(work)
    held = _open_dir(work, ident)  # POSIX: the folder's files are removed through this, wherever it is moved to
    inner = work / dest_p.name
    made: tuple[int, int] | None = None
    placed = False
    try:
        try:
            if ident is None:
                raise OSError("the snapshot's private folder is not a folder")
            made = _make_new(inner)
            _snapshot_into(src_p, inner)
            if _dir_identity(work) != ident or not _still_made(inner, made):
                # SQLite opens by NAME: a folder or file replaced between their making and that open means the copy went
                # elsewhere, so it is never given the snapshot's name.
                raise OSError("the snapshot's private folder or file was replaced during the copy")
            try:
                _place(inner, dest_p)
            finally:
                # Recorded whatever happened after the link or rename: a name that holds this copy is removed with it on a failure.
                placed = _still_made(dest_p, made)
            if not placed:
                raise OSError("the snapshot's name no longer holds the file this copy made")
        except BaseException as failed:
            left, moved = _undo(work, ident, dest_p if placed else None, made, held)
            if left is None:
                raise
            # the error itself names the whole path for the operator (R794); the log line keeps it masked (R736)
            _LOG.error(
                "a plaintext copy failed (%s) and its unfinished file could not be removed: %s",
                type(failed).__name__,
                _masked_place(left.name, in_data=not moved and _in_data_folder(work)),  # a moved folder: no place claimed
            )
            if not isinstance(failed, Exception):
                # an interrupt, an exit: passed on as it is, carrying the path, so no caller removes that name again by itself
                with contextlib.suppress(Exception):
                    failed.oo_snapshot_left = left  # type: ignore[attr-defined]
                raise
        else:
            if ident is not None and not _empty_and_remove(work, ident, held):
                # the copy is whole under its name; the empty (or second-name) folder goes at the next sweep
                _LOG.warning(
                    "a finished snapshot's private folder could not be removed yet: %s", _masked_place(work.name, in_data=_in_data_folder(work))
                )
            return dest_p
    finally:
        with _active_lock:
            _active_work.discard(os.path.realpath(work))
        if held is not None:
            with contextlib.suppress(OSError):
                os.close(held)
    # outside the handler: no cause, no context, no driver text
    raise SnapshotFolderMoved(left) if moved else SnapshotLeftOnDisk(left)


def _undo(
    work: Path, ident: tuple[int, int] | None, placed: Path | None, made: tuple[int, int] | None, held: int | None
) -> tuple[Path | None, bool]:
    """After a failure: the name given to the copy (only while it still holds that file, never through a link) and the whole private
    folder go, through the held descriptor where there is one. Returns a path that may still hold an incomplete plaintext copy (or
    ``None``) and whether the folder was moved, so that path no longer holds it. Never raises."""
    if placed is not None and made is not None:
        try:
            st = os.lstat(placed)
            if stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) == made:
                os.unlink(placed)
            else:
                return placed, False
        except FileNotFoundError:
            pass
        except OSError:
            return placed, False
    if ident is None:
        return (work if os.path.lexists(work) else None), False
    if _empty_and_remove(work, ident, held):
        return None, False
    return work, _dir_identity(work) != ident  # moved: the copy is wherever the folder went, so the message says so


def _snapshot_into(src_p: Path, dest_p: Path) -> None:
    if is_encrypted_file(src_p):
        conn = connect(src_p, check_same_thread=False)
        try:
            conn.execute("ATTACH DATABASE ? AS snap KEY ''", (str(dest_p),))
            _export(conn, "snap")
            conn.execute("DETACH DATABASE snap")
        finally:
            conn.close()
        return
    with sqlite_opening():  # R789: the live store, opened outside connect()
        src_conn = sqlite3.connect(str(src_p))
    try:
        dst_conn = sqlite3.connect(str(dest_p))
        try:
            src_conn.backup(dst_conn)  # online backup API: WAL-safe, page-consistent
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def reencrypt_plain_to(src_plain: Path | str, dest: Path | str, key: str) -> Path:
    """Copy a PLAINTEXT database into a new ENCRYPTED file under ``key``
    (sqlcipher_export; the encrypt tool -- the replace-restore path that once shared it was
    removed 2026-06-13)."""
    if not have_driver():  # pragma: no cover - core dependency
        raise DatabaseLockedError("sqlcipher3 driver unavailable")
    from sqlcipher3 import dbapi2 as sqc

    from src.monitoring.secret_scrub import passphrase_bytes

    # The source is plaintext, so no ``_apply_key`` has looked at this key yet: the process is guarded here, as there, and the
    # key goes into the ATTACH statement as text that the driver encodes by itself, so a lone surrogate fails there with the
    # character, its place in the statement and the statement (with the key in it) held. Refused first, with fixed words.
    _guard_the_key()
    passphrase_bytes(key)
    src_p, dest_p = Path(src_plain), Path(dest)
    dest_p.parent.mkdir(parents=True, exist_ok=True)
    dest_p.unlink(missing_ok=True)
    # Row 1020 (R1015; rows 1017/1018 before it): sqlcipher3 never opens the live plaintext file. The app's own connections on
    # it use the standard library's SQLite, which does not see this library's POSIX locks: a read-write close here could remove
    # a -wal under them (lost saves), and even a read-only open truncates and rebuilds the -shm they have mapped (SIGBUS). The
    # standard library copies the store into a private file first (:func:`private_plain_copy`), and sqlcipher3 reads that.
    with private_plain_copy(src_p) as copy:
        with sqlite_opening():  # R789: sqlcipher3 opens are not audited
            conn = sqc.connect(str(copy))  # a plaintext file opens with no key; this file is the private copy's alone
        try:
            conn.execute("PRAGMA temp_store = MEMORY")  # a sorter or temp table spilled to disk would be plaintext
            conn.execute(f"ATTACH DATABASE ? AS enc KEY '{_sql_literal_escape(key)}'", (str(dest_p),))
            _match_source_pragmas(conn, "enc")
            _export(conn, "enc")
            conn.execute("DETACH DATABASE enc")
        finally:
            conn.close()
    return dest_p


def reencrypt_leftover_copy(src_plain: Path, dest: Path, key: str) -> Path:
    """Row 1497: :func:`reencrypt_plain_to` for a leftover COPY of a database, which no connection of the app uses, without another plaintext
    copy. sqlcipher3 opens it read-only and ``immutable``: no lock is taken, no side file is made, nothing is written; and through
    :func:`open_hosted`, so a descriptor of this process on it refuses, and so does every standard-library open of it meanwhile. A write
    by another process is seen by the caller, which hashes the file before and after."""
    if not have_driver():  # pragma: no cover - core dependency
        raise DatabaseLockedError("sqlcipher3 driver unavailable")
    from sqlcipher3 import dbapi2 as sqc

    from src.monitoring.secret_scrub import passphrase_bytes

    _guard_the_key()
    passphrase_bytes(key)
    dest.unlink(missing_ok=True)
    uri = _read_only_uri(src_plain.resolve()) + "&immutable=1"
    with sqlite_opening():  # R789: sqlcipher3 opens are not audited
        conn = open_hosted(src_plain, lambda factory: sqc.connect(uri, uri=True, timeout=2.0, factory=factory))  # no key
    try:
        conn.execute("PRAGMA temp_store = MEMORY")  # a sorter or temp table spilled to disk would be plaintext
        conn.execute(f"ATTACH DATABASE ? AS enc KEY '{_sql_literal_escape(key)}'", (str(dest),))
        _match_source_pragmas(conn, "enc")
        _export(conn, "enc")
        conn.execute("DETACH DATABASE enc")
    finally:
        conn.close()
    return dest


#: Row 1021 (R1062): said when the direct export could not prove that no standard-library connection has the store open. No path.
NOT_PROVEN_QUIET = (
    "{name} was not encrypted at this start: the app could not prove that nothing else in it had the file open, so it stays "
    "as it is"
)


def said_not_proven_quiet(name: str) -> str:
    """:data:`NOT_PROVEN_QUIET` said for the store ``name`` (for callers in other modules: a template stays where it is defined)."""
    return sentence.said(NOT_PROVEN_QUIET, name=name)


class NotProvenQuiet(RuntimeError):
    """Row 1021: the direct export was refused: the quiet point was not proven. Raised before the encrypted copy is made, except
    by the descriptor look after the export (the caller removes that copy, as it removes any copy of a refused run)."""


class WalNotEmpty(NotProvenQuiet):
    """Row 1021 (R1062 as amended 2026-12-19): the store's ``-wal`` holds frames at the export (a connection wrote to it since the
    caller's fold, or crashed). Refused; sqlcipher3 never recovers a log into the live plaintext file."""


class NotExclusive(NotProvenQuiet):
    """Row 1021 (R1062 as amended 2026-12-19): the export could not take the store's exclusive SQLite lock: a connection of
    ANOTHER process (a second copy of the app, a database browser) has it open. Refused before any file is made."""


def _wal_has_frames(p: Path) -> bool:
    """Whether ``p``'s ``-wal`` exists with any byte in it."""
    try:
        return os.stat(str(p) + "-wal").st_size != 0
    except FileNotFoundError:
        return False


def reencrypt_direct(src_plain: Path | str, dest: Path | str, key: str) -> Path:
    """Row 1021 (R1062): :func:`reencrypt_plain_to` without the private copy, for the encryption at the next start. sqlcipher3 reads
    the live plaintext store itself, which row 1020 forbids while a standard-library connection may have it open (the two libraries
    do not see each other's POSIX locks). So this runs only while :mod:`src.sqlite_opens` proves that no standard-library connection
    in this process has the store open, and holds every standard-library open of it refused until sqlcipher3 has closed it: the
    proof and the hold are taken at one instant (the hold refuses ``sqlite3.connect`` only: an ATTACH from another standard-library
    connection is seen by the descriptor look taken again after the export). Not proven: :class:`NotProvenQuiet`. Another process
    is shut out by the store's exclusive SQLite lock, held for the whole export (:class:`NotExclusive` when it cannot be taken).
    The store is opened ``mode=rw`` (a vanished store is an error, never a new file; the exclusive lock needs it) and no row is
    written. A ``-wal`` holding frames is refused (R1062 as amended 2026-12-19: the caller folds a leftover log first, with the
    standard library), so sqlcipher3 never recovers or folds a log into the live plaintext file."""
    if not have_driver():  # pragma: no cover - core dependency
        raise DatabaseLockedError("sqlcipher3 driver unavailable")
    from sqlcipher3 import dbapi2 as sqc

    from src import sqlite_opens
    from src.monitoring.secret_scrub import passphrase_bytes

    _guard_the_key()
    passphrase_bytes(key)
    src_p, dest_p = Path(src_plain), Path(dest)
    with sqlite_opens.refusing(src_p) as proven:
        if not proven:
            raise NotProvenQuiet(sentence.said(NOT_PROVEN_QUIET, name=src_p.name))
        from src.paths import refuse_if_erased

        refuse_if_erased(src_p)  # R802: never opened in a folder an erase has started on
        dest_p.parent.mkdir(parents=True, exist_ok=True)
        dest_p.unlink(missing_ok=True)
        # ``mode=rw`` (a vanished store is an error, never a new file), written as the ``mode=ro`` URI is for every form a Windows
        # data folder takes (a UNC path's server is no URI authority SQLite accepts)
        # R1062 as amended 2026-12-19: no -wal content outstanding at the proof point. The caller folds a leftover log first, with
        # the standard library (never sqlcipher3 on the live plaintext file, R1012); one still holding frames here is refused.
        if _wal_has_frames(src_p):
            raise WalNotEmpty(sentence.said(NOT_PROVEN_QUIET, name=src_p.name))
        uri = _read_only_uri(src_p.resolve())[: -len("?mode=ro")] + "?mode=rw"
        # Row 1019 (R1061): through the hosting, so every standard-library connect() of the store, and every ATTACH of it
        # through connect.attach, is refused while this connection is open; a descriptor of this process already on it refuses
        try:
            with sqlite_opening():  # R789: sqlcipher3 opens are not audited
                conn = open_hosted(src_p, lambda factory: sqc.connect(uri, uri=True, timeout=2.0, factory=factory))  # no key
        except SharedOpenRefused:
            raise NotProvenQuiet(sentence.said(NOT_PROVEN_QUIET, name=src_p.name)) from None
        try:
            # Security read S1 of #2744 (R1062 as amended, condition 5): the proof above sees this process only. The store's
            # EXCLUSIVE SQLite lock, taken before the first read and kept until the close (locking_mode EXCLUSIVE keeps it past the
            # COMMIT), shows that no connection of another process has it open (an open WAL connection holds a shared lock) and
            # keeps one from opening it during the export. In this mode SQLite also never maps the -shm, so the standard library's
            # side files are left alone. Not obtained: refused before any file is made.
            conn.execute("PRAGMA locking_mode = EXCLUSIVE")
            try:
                conn.execute("BEGIN EXCLUSIVE")
                conn.execute("COMMIT")
            except sqc.OperationalError:
                raise NotExclusive(sentence.said(NOT_PROVEN_QUIET, name=src_p.name)) from None
            # Security read S2b of #2744: looked at again under the lock (a writer that died between the look above and the lock
            # leaves frames). Stated limit: SQLite has read such a log into memory at the lock, and the close below checkpoints it
            # into the file (SQLite's own recovery, content kept); the export is refused all the same. Accepted by the coordinator
            # 2026-12-19 13:14Z (R1062 as amended, condition (2) reworded: the planned fold is the standard-library connection's;
            # sqlcipher3 never opens the live plaintext file while any other connection can hold it). Here sqlcipher3 reads or
            # recovers nothing of the file until it holds the exclusive lock, with no standard-library connect() of it open in this
            # process (an ATTACH by one is seen only after the export, as stated below). Pinned by test_a_log_left_in_the_gap_is_kept_and_the_export_refused.
            if _wal_has_frames(src_p):
                raise WalNotEmpty(sentence.said(NOT_PROVEN_QUIET, name=src_p.name))
            conn.execute("PRAGMA temp_store = MEMORY")  # a sorter or temp table spilled to disk would be plaintext
            conn.execute(f"ATTACH DATABASE ? AS enc KEY '{_sql_literal_escape(key)}'", (str(dest_p),))
            _match_source_pragmas(conn, "enc")
            _export(conn, "enc")
            conn.execute("DETACH DATABASE enc")
        finally:
            conn.close()
        # Security read S1 of #2744: the hold above refuses ``sqlite3.connect`` only; an ATTACH of the store from another
        # standard-library connection raises no audit event. The descriptor look is taken again once sqlcipher3 has closed it:
        # a descriptor on the store now refuses (the caller removes the encrypted copy). No live path ATTACHes the library.
        if sqlite_opens._held_by_a_descriptor(sqlite_opens._store_ids(src_p)):
            raise NotProvenQuiet(sentence.said(NOT_PROVEN_QUIET, name=src_p.name))
    return dest_p


def _overwrite_private(work: Path, ident: tuple[int, int] | None, held: int | None, *, in_data: bool = False) -> None:
    """Row 1020 (R1015): overwrite every regular file in a private plaintext folder before it is removed (the plaintext-removal
    rule: defence in depth only, as for the replaced store; SSDs and copy-on-write file systems may keep old blocks). Through the
    folder's held descriptor where there is one, so a folder moved or swapped for a link is never written through; on Windows by
    name, the folder's identity checked first. A link, or any entry that is not a regular file, is never written. ``in_data``: the
    folder is inside the data folder, so its lines name it the way the start-up sweep does (Opus read A of #2706). Never raises an
    ``Exception``; a stop (an interrupt, an exit) is said and passed on."""
    if ident is None:
        return
    try:
        from src.safety.crypto_erase import _At, _shred
    except Exception:  # noqa: BLE001 - the removal below still runs
        return
    try:
        names = os.listdir(held) if held is not None else os.listdir(work)
    except OSError:
        return
    try:
        for name in names:
            try:
                if held is not None:
                    st = os.stat(name, dir_fd=held, follow_symlinks=False)
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    seen, overwritten, unlinked = _shred(work / name, keyed=False, at=_At(held, name), pin=(st.st_dev, st.st_ino))
                else:
                    if _dir_identity(work) != ident:
                        return
                    st = os.lstat(work / name)
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    seen, overwritten, unlinked = _shred(work / name, keyed=False, pin=(st.st_dev, st.st_ino))
                if seen and not overwritten:
                    # Row 1022(b): the overwrite did not happen (a stop, or a second name holds the file: never written through). Said
                    # as removed only when ``_shred`` removed it; a file it could not remove is said by the folder's removal below.
                    _LOG.warning(
                        "a private plaintext copy was %s without its overwrite (%s): %s",
                        "removed" if unlinked else "not overwritten and is not removed yet",
                        "another name holds the file" if overwritten is None else "the overwrite did not complete",
                        _masked_place(work.name, in_data=in_data),
                    )
            except Exception:  # noqa: BLE001 - one entry never stops the others; the removal below says what stays
                with contextlib.suppress(Exception):  # the line never turns into an error of its own
                    _LOG.warning(
                        "a private plaintext copy could not be overwritten before its removal: %s", _masked_place(work.name, in_data=in_data)
                    )
    except Exception:  # not a stop: passed on as it is, never said as one
        raise
    except BaseException:
        # Security read B of #2706: a stop (an interrupt, an exit) inside one file's overwrite leaves this loop; the caller's
        # removal then takes that file and the ones after it by name, unwritten. Said, then passed on as it is (the line itself
        # never replaces the stop).
        with contextlib.suppress(Exception):
            _LOG.warning(
                "a private plaintext copy's overwrite was stopped; the file being overwritten and any after it are removed unwritten"
                " where the removal runs: %s",
                _masked_place(work.name, in_data=in_data),
            )
        raise


#: Row 1020 (R1015): said when the private copy a plaintext store is read through could not be made from it (an unreadable
#: store, a full drive). No path, no driver text: the name only.
EXPORT_SOURCE_UNREADABLE = "{name} could not be copied for encryption, so it was not encrypted and stays as it is"

#: Row 1020: the same for the copy a rebuild reads.
COPY_SOURCE_UNREADABLE = "{name} could not be read for the copy, so it was not copied and stays as it is"


class ExportSourceUnreadable(RuntimeError):
    """Rows 1017/1020: the private copy :func:`reencrypt_plain_to` or :func:`copy_at_current_settings` reads a plaintext store
    through could not be made. The store itself was only read, by the app's own (standard library) SQLite."""


#: Pages copied per backup step when the copy can be stopped: a stop is seen between two steps.
_PRIVATE_COPY_STEP_PAGES = 4096


class _CopyStopped(Exception):
    pass


@contextlib.contextmanager
def private_plain_copy(src: Path | str, *, for_rebuild: bool = False, should_stop=None) -> Iterator[Path]:
    """Row 1020 (R1015): a private, whole copy of the PLAINTEXT store ``src``, made by the standard library's online backup (the
    same SQLite the app's own connections on that store use, so its locks are seen and its ``-wal`` and ``-shm`` are never
    touched by anything they do not see), for the encrypting library (sqlcipher3) to read instead of the live file. sqlcipher3
    then never opens a file the app's own connections have open: two SQLite libraries in one process do not see each other's
    POSIX locks, and a sqlcipher3 open of the live file could truncate its ``-shm`` under them (row 1020: SIGBUS) or remove its
    ``-wal`` (rows 1017/1018: lost saves).

    The copy is plaintext and is treated as such: it is written in a fresh private folder beside the store (same drive; made by
    ``mkdtemp``: a new, unpredictable name, owner-only; the prefix :data:`SNAPSHOT_WORK_PREFIX`, so a crash leftover is found by
    :func:`sweep_snapshot_leftovers` at the next start), set to the rollback journal so no ``-wal`` or ``-shm`` sits beside it,
    and on EVERY exit (success, refusal, error, interrupt) each of its files is overwritten and the folder removed. A folder that
    could not be removed is raised as :class:`SnapshotLeftOnDisk` naming its path, unless another error is already on its way.
    A backup the source refuses (unreadable, the drive full) is :class:`ExportSourceUnreadable` with fixed words
    (:data:`EXPORT_SOURCE_UNREADABLE`, or :data:`COPY_SOURCE_UNREADABLE` ``for_rebuild``). ``should_stop`` stops the copy between two backup steps (:class:`SnapshotStopped`)."""
    import tempfile

    src_p = Path(src)
    work: Path | None = None
    ident: tuple[int, int] | None = None
    held: int | None = None
    pending: BaseException | None = None
    try:
        # every step that makes or takes something is inside the try: an interrupt anywhere still reaches the give-back below
        work = Path(tempfile.mkdtemp(prefix=SNAPSHOT_WORK_PREFIX, dir=src_p.parent))
        with _active_lock:
            _active_work.add(os.path.realpath(work))
        ident = _dir_identity(work)
        held = _open_dir(work, ident)
        _lock_folder(held)  # another process's sweep leaves a folder whose lock it cannot take
        inner = work / "copy.db"
        if ident is None:
            raise OSError("the private copy's folder is not a folder")
        made = _make_new(inner)
        try:
            _backup_plain(src_p, inner, should_stop)
        except _CopyStopped:
            raise SnapshotStopped("the copy was stopped") from None
        except sqlite3.Error:
            if for_rebuild:
                raise ExportSourceUnreadable(sentence.said(COPY_SOURCE_UNREADABLE, name=src_p.name)) from None
            raise ExportSourceUnreadable(sentence.said(EXPORT_SOURCE_UNREADABLE, name=src_p.name)) from None
        if _dir_identity(work) != ident or not _still_made(inner, made):
            raise OSError("the private copy's folder or file was replaced during the copy")
        yield inner
    except BaseException as failed:
        pending = failed
        raise
    finally:
        gone = work is None  # mkdtemp itself failed: nothing was made
        stopped_overwrite: BaseException | None = None
        try:
            if work is not None:
                try:
                    _overwrite_private(work, ident, held, in_data=_in_data_folder(work))
                except BaseException as stop:
                    # Security read B of #2706: a stop inside the overwrite is held until the removal below has run and a copy
                    # it could not remove has been said, then passed on as it is. It is the one raised, so it is also the one
                    # the report below reads and tags (a body's earlier error stays its ``__context__``), never replaced by
                    # SnapshotLeftOnDisk. (``_overwrite_private`` raises nothing but a stop.)
                    stopped_overwrite = stop
                    pending = stop
                try:  # an interrupt during the overwrite still removes the copy
                    if ident is not None:
                        gone = _empty_and_remove(work, ident, held)
                    else:
                        # Row 1022(b): stopped between ``mkdtemp`` and the first look at the folder: nothing was copied into it
                        # yet. ``rmdir`` removes only an empty folder (never a link's target), so an empty one is not said as a
                        # plaintext copy left on disk.
                        with contextlib.suppress(OSError):
                            os.rmdir(work)
                        gone = not os.path.lexists(work)
                except BaseException as stop:
                    # Security read B of #2706 (7c0e44001): a stop inside the removal itself leaves the copy (or part of it) on
                    # disk: ``gone`` stays False, so it is said below and carried on the stop passed on. A stop already held from
                    # the overwrite stays the one passed on (the first stop wins); this one is only what kept the copy.
                    if stopped_overwrite is None:
                        stopped_overwrite = stop
                        pending = stop
        finally:
            if work is not None:
                with _active_lock:
                    _active_work.discard(os.path.realpath(work))
            if held is not None:
                with contextlib.suppress(OSError):
                    os.close(held)
        if not gone and work is not None:
            with contextlib.suppress(Exception):  # the line never replaces the stop or the error below
                _LOG.error("a private plaintext copy could not be removed: %s", _masked_place(work.name, in_data=_in_data_folder(work)))
            if pending is not None and not isinstance(pending, Exception):
                # an interrupt, an exit: passed on as it is, carrying the path (as snapshot_to_plaintext does)
                with contextlib.suppress(Exception):
                    pending.oo_snapshot_left = work  # type: ignore[attr-defined]
            else:
                # the copy left on disk is said in place of any other error: "stays as it is" would hide a plaintext copy
                left = SnapshotFolderMoved(work) if ident is not None and _dir_identity(work) != ident else SnapshotLeftOnDisk(work)
                raise left from None
        if stopped_overwrite is not None:
            raise stopped_overwrite


def _backup_plain(src_p: Path, dest_p: Path, should_stop) -> None:
    """The standard library's online backup of ``src_p`` into the new empty file ``dest_p``: one read transaction for the whole
    copy (one step, or steps under a transaction held across them, so it is one instant and never restarts), then the copy is
    set to the rollback journal. The source is opened with the app's own plaintext library and closed the way the app's own
    connections close it."""
    from src.paths import refuse_if_erased

    refuse_if_erased(src_p)  # R802: never opened in a folder an erase has started on
    with sqlite_opening():  # R789: the live store, opened outside connect()
        # ``mode=rw``: a store that vanished meanwhile is an error, never a new empty file
        src_conn = sqlite3.connect(src_p.resolve().as_uri() + "?mode=rw", uri=True)
    try:
        dst_conn = sqlite3.connect(str(dest_p))
        try:
            if should_stop is None:
                src_conn.backup(dst_conn)
            else:
                if should_stop():
                    raise _CopyStopped

                def _step(_status, _remaining, _total) -> None:
                    if should_stop():
                        raise _CopyStopped

                # one read transaction held across the steps: the copy is one instant, and another connection's commit
                # between two steps no longer sends the backup back to its first page
                src_conn.execute("BEGIN")
                src_conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
                try:
                    src_conn.backup(dst_conn, pages=_PRIVATE_COPY_STEP_PAGES, progress=_step)
                finally:
                    src_conn.rollback()
            dst_conn.execute("PRAGMA journal_mode = DELETE")  # the copy alone: no -wal or -shm beside it
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def copy_at_current_settings(src: Path | str, dest: Path | str, *, should_stop=None) -> Path:
    """Copy ``src`` into a NEW file at the settings a new store is created with today (R702: DB-10's rebuild at new settings).

    The one place a snapshot does NOT keep the source's framing: where :func:`snapshot_preserving` declares the source's own
    ``page_size``/``auto_vacuum`` on the target (``_match_source_pragmas``), this declares :data:`_FRESH_PAGE_SIZE` and
    :data:`_FRESH_AUTO_VACUUM`, in that order (the fresh-file branches of :func:`connect` say why), and keeps the encryption state:
    an encrypted store is copied under the same key, a plaintext one stays plaintext. VACUUM cannot do this: it never changes
    SQLCipher's page size, it cannot change ``page_size`` in WAL mode, and at 16 KiB with ``temp_store=FILE`` it wrote a corrupt
    encrypted store (``maintenance.VACUUM_RAM_FACTOR``). ``sqlcipher_export`` writes straight into the attached file.

    ``should_stop`` (a no-argument callable) interrupts the copy (``sqlcipher_export`` is one statement, aborted within the
    watcher's quarter second); :class:`SnapshotStopped` is raised. The partial file is removed on a stop and on any failure, so a
    name this returns is always a whole copy."""
    src_p, dest_p = Path(src), Path(dest)
    dest_p.unlink(missing_ok=True)
    encrypted = is_encrypted_file(src_p)
    if encrypted is None:
        raise FileNotFoundError(sentence.said("{src_p_name} is missing or empty", src_p_name=src_p.name))
    try:
        with contextlib.ExitStack() as private:  # row 1020: the private copy of a plaintext store, removed on every exit
            _copy_into(src_p, dest_p, encrypted, private, should_stop)
    except BaseException:
        for side in ("", "-journal", "-wal", "-shm"):
            with contextlib.suppress(OSError):
                Path(str(dest_p) + side).unlink()  # never leave a partial copy to be mistaken for one
        raise
    return dest_p


def _copy_into(src_p: Path, dest_p: Path, encrypted: bool, private: contextlib.ExitStack, should_stop) -> None:
    """:func:`copy_at_current_settings`' copy itself; a plaintext source's private copy is entered on ``private``."""
    attach_args: tuple[str, ...]
    if encrypted:
        key = get_passphrase()
        if not key:
            raise DatabaseLockedError(sentence.said(
                "{src_p_name} is encrypted: cannot copy it while locked",
                src_p_name=src_p.name,
            ))
        conn = connect(src_p, check_same_thread=False)
        # the key is BOUND, never in the statement's text (ATTACH takes an expression for KEY)
        attach, attach_args, size_pragma = "ATTACH DATABASE ? AS rebuilt KEY ?", (str(dest_p), key), "cipher_page_size"
    else:
        from sqlcipher3 import dbapi2 as sqc

        # Row 1020 (R1015; row 1018 before it): sqlcipher3 never opens the live plaintext store (see reencrypt_plain_to): the
        # standard library copies it into a private file first, removed (overwritten) when this copy ends, whatever the end.
        # The copy is consistent at one instant; a lane save after it is caught by the rebuild's probe, which refuses the switch.
        copy = private.enter_context(private_plain_copy(src_p, for_rebuild=True, should_stop=should_stop))
        with sqlite_opening():  # R789: sqlcipher3 opens are not audited
            conn = sqc.connect(str(copy), check_same_thread=False)  # this file is the private copy's alone
        attach, attach_args, size_pragma = "ATTACH DATABASE ? AS rebuilt KEY ''", (str(dest_p),), "page_size"
    try:
        conn.execute("PRAGMA temp_store = MEMORY")  # a sorter or temp table spilled to disk would be plaintext, whatever the build
        conn.execute(attach, attach_args)
        conn.execute(f"PRAGMA rebuilt.{size_pragma} = {int(_FRESH_PAGE_SIZE)}")
        conn.execute(f"PRAGMA rebuilt.auto_vacuum = {int(_FRESH_AUTO_VACUUM)}")
        if should_stop is None:
            _export(conn, "rebuilt")
        else:
            if should_stop():  # a stop already given: the watcher looks only every 0.25 s, and a small copy is done by then
                raise SnapshotStopped("the copy was stopped")
            with _interrupt_when(conn, should_stop) as fired:
                try:
                    _export(conn, "rebuilt")
                except Exception:
                    if fired[0]:
                        raise SnapshotStopped("the copy was stopped") from None
                    raise
        conn.execute("DETACH DATABASE rebuilt")
    finally:
        conn.close()


def _note_snapshot_checkpoint(row, seconds: float) -> None:
    """Put the snapshot's TRUNCATE in the storage-events journal (a lazy import: this module sits under everything else, and the
    journal must never be the reason a snapshot fails). Never raises."""
    try:
        from src.monitoring import storage_events

        storage_events.note_checkpoint("snapshot", truncate=row, seconds=seconds)
    except Exception:  # noqa: BLE001 - best effort by contract
        pass


def _quiesced_file_copy(src_p: Path, dest_p: Path) -> bool:
    """Try to snapshot an encrypted store by COPYING ITS BYTES. Returns whether it ran.

    IMPORT-SPEED FIX (field report 2026-07-30, "a week for 130 GB"). The ordinary
    snapshot path re-encrypts the whole corpus row by row through the SQLCipher codec
    (``sqlcipher_export``); a restore takes TWO whole-corpus snapshots (the merge's
    working copy and the pre-restore safety net), so an N-backup import queue pays 2N
    of them over a corpus that grows with every item. A byte copy does ZERO codec work,
    is a kernel-side ``copy_file_range``/``sendfile`` on Linux, and is BIT-IDENTICAL --
    which also makes it strictly safer on the property ``_match_source_pragmas`` exists
    to protect (it cannot get ``page_size``/``auto_vacuum`` wrong, because it does not
    re-create anything). Measured here on a 0.52 GB encrypted store: 9.6 s for
    ``sqlcipher_export`` vs 2.3 s for the copy.

    THE PRECONDITION IS THE WHOLE POINT: copying a live WAL-mode database file while a
    writer is active yields a TORN copy. So this runs only when both halves of a proof
    hold, and REFUSES (returning False, caller falls back to the codec path) otherwise:

      1. the process-wide single-writer gate is HELD for the whole checkpoint+copy, so
         no ORM or raw-SQL write in this process can land mid-copy, and
      2. ``wal_checkpoint(TRUNCATE)`` reports it actually drained (busy == 0) AND the
         ``-wal`` file is genuinely 0 bytes afterwards -- i.e. every committed page is
         in the main file and nothing is left only in the log.

    A busy checkpoint means some reader still holds a snapshot the WAL must serve; that
    is a legitimate state, not an error, so it degrades to the slow-but-always-correct
    path rather than copying something it cannot prove complete. Never a silent torn
    copy: the failure direction is "slower", never "wrong".

    ...WHICH IS WHY THE GATE IS CHECKED, NOT ASSUMED. ``write_lock()`` is a documented
    NO-OP when ``OO_WRITE_GATE=0``, so on that escape hatch precondition 1 would be
    silently false and this would copy a file nothing was holding still -- a guard named
    for a safety property that does not enforce it. With the gate off there is no way to
    prove the source is quiescent, so the honest answer is to refuse and let the codec
    path (which is consistent by construction, being a read transaction) do the work."""
    from src.database.file_identity import identity
    from src.database.log_scrub import scrub_before_emptying
    from src.database.writer import gate_enabled, write_lock

    if not gate_enabled():
        return False
    with write_lock():
        opened = identity(src_p)
        conn = connect(src_p, check_same_thread=False)
        try:
            began = time.monotonic()
            scrub_before_emptying(conn, opened)  # row 1579
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            _note_snapshot_checkpoint(row, time.monotonic() - began)
        finally:
            conn.close()
        if not row or int(row[0]) != 0:
            return False  # busy: a reader still needs the log — fall back, never guess
        wal = src_p.with_name(src_p.name + "-wal")
        if wal.exists() and wal.stat().st_size > 0:
            return False
        if os.name == "nt":
            shutil.copyfile(src_p, dest_p)
        else:
            _copy_from_held(src_p, dest_p)
        # A snapshot is a lone file: any -wal/-shm the destination inherited from a
        # previous life would be read as ITS log and corrupt the read.
        for suffix in ("-wal", "-shm"):
            dest_p.with_name(dest_p.name + suffix).unlink(missing_ok=True)
    # Prove the copy opens under the same key before reporting success (page-1 HMAC;
    # microseconds, not proportional to corpus size).
    connect(dest_p, check_same_thread=False).close()
    return True


class StoreCopyRefused(OSError):
    """A byte copy of the store was refused before or during the copy; the reason is the message, the partial is gone."""


def _copy_from_held(
    src_p: Path, dest_p: Path, *, chunk: int = 8 * 1024 * 1024, use_sendfile: bool = True, digest: object = None
) -> None:
    """Byte-copy the live store from the descriptor kept for it (R789): ``shutil.copyfile`` opened and CLOSED the store,
    and on POSIX that close dropped every lock this process held on it, so after every restore and stream backup another
    process could take or write the store under the running app.

    Called under the write gate with the checkpoint drained and the ``-wal`` empty (the caller's preconditions, unchanged).
    The kept descriptor must be the file now at ``src_p`` (device and inode, the name not followed if it is a link), or the
    copy is refused: a stale or replaced file is never copied. The size is read once from the descriptor and exactly that
    many bytes are copied; a short read, or a size that changes during the copy, fails it and removes the partial."""
    try:
        os.stat(src_p, follow_symlinks=False)
    except OSError as exc:
        raise StoreCopyRefused(sentence.said(
            "the store could not be found at its path ({cls})",
            cls=sentence.judged(type(exc).__name__),
        )) from None
    with store_reader(src_p) as fd:  # in use for the whole copy: no other read of ours closes it meanwhile
        _copy_fd(src_p, fd, dest_p, chunk=chunk, use_sendfile=use_sendfile, digest=digest)


def _copy_chunk(fd: int, out: int, done: int, want: int, size: int, state: dict) -> int:
    """One chunk of :func:`_copy_fd` at offset ``done``; returns the bytes written (0 when ``sendfile`` just gave way to the
    pread loop). A loop body of its own, so the copy loop's back-edge stays inside the ``try`` around it (R163)."""
    sendfile = state["sendfile"]
    if sendfile is not None:
        try:
            n = sendfile(out, fd, done, want)  # an explicit offset: the shared position is not moved
        except OSError:
            state["sendfile"] = None  # not supported for this pair of files here: the pread loop does it
            return 0
        if n == 0:
            raise StoreCopyRefused(sentence.said(
                "the store ended after {done} of {size} bytes during the copy",
                done=done,
                size=size,
            ))
        return n
    data = read_at(fd, want, done)
    if not data:
        raise StoreCopyRefused(sentence.said(
            "the store ended after {done} of {size} bytes during the copy",
            done=done,
            size=size,
        ))
    digest = state.get("digest")
    if digest is not None:
        digest.update(data)  # the source's bytes as read, in order: the pread loop only (sendfile never surfaces them)
    view = memoryview(data)
    while view:
        view = view[os.write(out, view) :]
    return len(data)


class _DigestBeside:
    """Feed a hash on its own thread while the copy loop goes on reading and writing (R830: the safety net's sha256 is
    taken while copying, and on one thread it nearly doubled the copy's time on ext4). ``hashlib`` releases the GIL
    for large updates, as ``pread``/``write`` do, so the two overlap. Chunks are handed over in order through a
    bounded queue (at most ``depth`` chunks held), so the hash is of exactly the bytes read, in the order written.
    :meth:`close` waits for the hash to take every chunk and raises :class:`StoreCopyRefused` when the hash failed on its
    thread (fixed words: the hash's own error is never carried)."""

    def __init__(self, digest: object, depth: int = 4) -> None:
        import queue

        self._digest = digest
        self._q: queue.Queue = queue.Queue(maxsize=depth)
        self._failed = False
        self._thread = threading.Thread(target=self._run, name="oo-copy-digest", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:  # the guard-clause form (R163)
            data = self._q.get()
            if data is None:
                return
            if not self._failed:
                try:
                    self._digest.update(data)  # type: ignore[attr-defined]
                except BaseException:  # noqa: BLE001 - said on the copying thread by update()/close()
                    self._failed = True

    def _raise_if_failed(self) -> None:
        if self._failed:
            raise StoreCopyRefused("the sha256 of the copy could not be taken; the copy was discarded")

    def update(self, data: bytes) -> None:
        self._raise_if_failed()
        self._q.put(data)

    def close(self) -> None:
        self._q.put(None)
        self._thread.join()
        self._raise_if_failed()


def _copy_fd(src_p: Path, fd: int, dest_p: Path, *, chunk: int, use_sendfile: bool, digest: object = None) -> None:
    def _same_file_at_path() -> bool:
        try:
            now = os.stat(src_p, follow_symlinks=False)
        except OSError:
            return False
        held = os.fstat(fd)
        return (held.st_dev, held.st_ino) == (now.st_dev, now.st_ino)

    if not _same_file_at_path():
        raise StoreCopyRefused("the store at its path is not the file this process holds; nothing was copied")
    size = os.fstat(fd).st_size
    # A new file only (the caller removed any old one), never through a link: 0o666 less the umask, as shutil.copyfile made it.
    # O_BINARY (row 588): without it Windows opens the descriptor in TEXT mode and os.write turns every LF byte into CR LF,
    # so the copy came out larger than the store and was refused ("does not match ... (size)"), failing every import there.
    out = os.open(
        dest_p,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        0o666,
    )
    try:
        try:
            beside = _DigestBeside(digest) if digest is not None else None
            state = {
                "sendfile": getattr(os, "sendfile", None) if use_sendfile and digest is None else None,
                "digest": beside,
            }
            done = 0
            try:
                while True:  # the guard-clause form: the back-edge stays inside the try (R163)
                    if done >= size:
                        break
                    done += _copy_chunk(fd, out, done, min(chunk, size - done), size, state)
            finally:
                if beside is not None:
                    beside.close()  # every chunk hashed before the copy is reported done (or its failure raised)
            if os.fstat(fd).st_size != size:
                raise StoreCopyRefused("the store changed size during the copy; the copy was discarded")
            if not _same_file_at_path():
                raise StoreCopyRefused("the store at its path was replaced during the copy; the copy was discarded")
        finally:
            os.close(out)  # the destination, a new private file: closing it drops no lock anyone holds
    except BaseException:
        dest_p.unlink(missing_ok=True)
        raise


def _sha256_of_file(path: Path, *, chunk: int = 8 * 1024 * 1024, should_stop=None) -> tuple[int, str]:
    """``(bytes read, sha256 hex)`` of a file this process just wrote, read back from disk, never through a link.

    ``should_stop`` (optional, checked between chunks) ends the read early with :class:`StoreCopyRefused`."""
    h = hashlib.sha256()
    n = 0
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        while True:  # the guard-clause form: the back-edge stays inside the try (R163)
            if should_stop is not None and should_stop():
                raise StoreCopyRefused("the read-back of the safety copy was stopped before it finished")
            data = os.read(fd, chunk)
            if not data:
                break
            h.update(data)
            n += len(data)
    finally:
        os.close(fd)
    return n, h.hexdigest()


def verified_store_copy(src_p: Path, dest_p: Path, *, read_back: bool = True) -> dict | None:
    """A byte copy of the encrypted store, VERIFIED WHOLE before it is trusted: R827 R5/R6(a), R830.

    The import's safety net, the copy that is never written to. Same proof as
    :func:`_quiesced_file_copy` (the write gate held, the checkpoint drained, an empty ``-wal``) and, under
    that SAME gate hold, the source's sha256 is taken from the bytes as they are copied. The copy is then
    flushed to disk (fsync), its size compared with the source's, and it is opened under the same key: the
    cheap checks. With ``read_back`` (the default) the copy is also read back from disk and hashed here, and
    kept only when the hash equals the source's. A mismatch removes it and raises :class:`StoreCopyRefused`;
    nothing is written to the source either way.

    ``read_back=False`` is for a caller that runs :func:`store_copy_reads_back` itself, off the critical path,
    and refuses before using the copy for anything that cannot be undone (R830: the import runs it beside the
    merge and refuses before the swap). The returned dict then says ``"read_back": False`` -- the copy is not
    yet verified whole, and must not be reported as verified until that check has passed.

    Returns ``{"bytes": n, "sha256": hex, "read_back": bool}``, or None when the store is plaintext or the proof
    cannot be made (the caller then takes its copies the way it did before)."""
    from src.database.file_identity import identity
    from src.database.log_scrub import scrub_before_emptying
    from src.database.writer import gate_enabled, write_lock

    src_p, dest_p = Path(src_p), Path(dest_p)
    if not is_encrypted_file(src_p) or not gate_enabled():
        return None
    if not get_passphrase():
        raise DatabaseLockedError(sentence.said("{src_p_name} is encrypted: cannot snapshot while locked", src_p_name=src_p.name))
    dest_p.parent.mkdir(parents=True, exist_ok=True)
    dest_p.unlink(missing_ok=True)
    with write_lock():
        opened = identity(src_p)
        conn = connect(src_p, check_same_thread=False)
        try:
            began = time.monotonic()
            scrub_before_emptying(conn, opened)  # row 1579
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            _note_snapshot_checkpoint(row, time.monotonic() - began)
        finally:
            conn.close()
        if not row or int(row[0]) != 0:
            return None
        wal = src_p.with_name(src_p.name + "-wal")
        if wal.exists() and wal.stat().st_size > 0:
            return None
        source = hashlib.sha256()
        _copy_from_held(src_p, dest_p, use_sendfile=False, digest=source)
        for suffix in ("-wal", "-shm"):
            dest_p.with_name(dest_p.name + suffix).unlink(missing_ok=True)
        try:
            with store_reader(src_p) as fd:
                src_bytes = os.fstat(fd).st_size
            _fsync_file(dest_p)  # on disk before anything relies on it (R830)
            _fsync_dir(dest_p.parent)  # and its name too, so a power cut after the swap cannot lose the net's entry
            copy_bytes = os.stat(dest_p, follow_symlinks=False).st_size
            if copy_bytes != src_bytes:
                raise StoreCopyRefused(
                    "the safety copy does not match the corpus it was copied from (size); it was removed"
                )
            if read_back:
                store_copy_reads_back(dest_p, {"bytes": src_bytes, "sha256": source.hexdigest()})
        except BaseException:
            dest_p.unlink(missing_ok=True)
            raise
    try:
        connect(dest_p, check_same_thread=False).close()  # opens under the same key (page-1 HMAC)
    except BaseException:
        dest_p.unlink(missing_ok=True)
        raise
    return {"bytes": copy_bytes, "sha256": source.hexdigest(), "read_back": bool(read_back)}


def _fsync_file(path: Path) -> None:
    """Flush a file this process just wrote to the disk, opened without following a link. Opened for writing (row 588):
    Windows refuses fsync on a read-only handle (EBADF), which failed every backup import there."""
    # Imported here, not at module import: connect.py's import must not load src.utils (row 1074).
    from src.utils.drive_flush import drive_flush

    fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        os.fsync(fd)
        drive_flush(fd)  # row 1074: on macOS, the drive's own cache too
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    """Flush a directory's entries (POSIX); where a directory cannot be opened for that (Windows), nothing is done."""
    if os.name != "posix":
        return
    # Imported here, not at module import (see _fsync_file).
    from src.utils.drive_flush import drive_flush

    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
        try:
            os.fsync(fd)
            drive_flush(fd)  # row 1074: on macOS, the drive's own cache too
        finally:
            os.close(fd)


def store_copy_reads_back(dest_p: Path, facts: dict, *, should_stop=None) -> None:
    """Read a copy made by :func:`verified_store_copy` back from disk and compare it with the source's size and
    sha256 (``facts``, as that call returned them). Raises :class:`StoreCopyRefused` when they differ, or when
    ``should_stop`` ends the read first; never removes or changes the copy itself (the caller decides)."""
    n, h = _sha256_of_file(Path(dest_p), should_stop=should_stop)
    if n != int(facts["bytes"]) or h != str(facts["sha256"]):
        raise StoreCopyRefused("the safety copy does not match the corpus it was copied from (size or sha256)")


def clone_file(src_p: Path, dest_p: Path, *, chunk: int = 64 * 1024 * 1024) -> None:
    """Copy a file this process owns (never the live store) to a NEW file, sharing extents where the
    filesystem can (``copy_file_range`` reflinks on Btrfs and XFS; elsewhere it is an in-kernel copy).
    A short copy removes the partial and raises :class:`StoreCopyRefused`."""
    src_p, dest_p = Path(src_p), Path(dest_p)
    dest_p.unlink(missing_ok=True)
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(src_p, os.O_RDONLY | getattr(os, "O_BINARY", 0) | flags)
    try:
        size = os.fstat(fd).st_size
        out = os.open(dest_p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | flags, 0o666)
        try:
            try:
                cfr = getattr(os, "copy_file_range", None)
                done = 0
                while True:  # the guard-clause form: the back-edge stays inside the try (R163)
                    if done >= size:
                        break
                    want = min(chunk, size - done)
                    n = 0
                    if cfr is not None:
                        try:
                            n = cfr(fd, out, want, done, done)
                        except OSError:
                            cfr = None
                    if cfr is None:
                        data = read_at(fd, want, done)
                        n = _write_all(out, data)
                    if n == 0:
                        raise StoreCopyRefused(sentence.said(
                            "the copy ended after {done} of {size} bytes",
                            done=done,
                            size=size,
                        ))
                    done += n
            finally:
                os.close(out)
        except BaseException:
            dest_p.unlink(missing_ok=True)
            raise
    finally:
        os.close(fd)


def _write_all(out: int, data: bytes) -> int:
    """Write all of ``data`` to ``out``; returns its length. Its own scope, outside the caller's ``try`` (R163)."""
    view = memoryview(data)
    while view:
        view = view[os.write(out, view) :]
    return len(data)


def snapshot_open_connection(conn, dest: Path | str) -> Path:
    """Consistent snapshot of the database ``conn`` is ALREADY open on, taken through that connection and KEEPING
    its encryption state (an encrypted corpus stays ciphertext under the same key).

    :func:`snapshot_preserving` opens the file itself, which a caller holding the file EXCLUSIVELY (the country-form
    migration, ``PRAGMA locking_mode=EXCLUSIVE``) cannot let it do: a second connection is refused, which is the point of
    the lock. This takes the copy through the connection that holds it."""
    dest_p = Path(dest)
    dest_p.parent.mkdir(parents=True, exist_ok=True)
    dest_p.unlink(missing_ok=True)
    try:
        if _is_sqlcipher_conn(conn):
            key = get_passphrase()
            if not key:
                raise DatabaseLockedError("the store is encrypted: cannot snapshot without its passphrase")
            # The key is BOUND (ATTACH ... KEY takes an expression), so no passphrase is ever spliced into the statement text.
            conn.execute("ATTACH DATABASE ? AS snap KEY ?", (str(dest_p), key))
            _match_source_pragmas(conn, "snap")
            _export(conn, "snap")
            conn.execute("DETACH DATABASE snap")
        else:
            dst = sqlite3.connect(str(dest_p))
            try:
                conn.backup(dst)
            finally:
                dst.close()
    except BaseException:
        dest_p.unlink(missing_ok=True)  # never leave a partial copy to be mistaken for one
        raise
    return dest_p


class SnapshotStopped(Exception):
    """A snapshot was interrupted because its caller's ``should_stop`` turned true. The partial
    copy has been removed."""


@contextlib.contextmanager
def _interrupt_when(conn, should_stop):
    """Watch ``should_stop`` from a daemon thread and call ``conn.interrupt()`` the moment it turns
    true (``sqlite3_interrupt`` is thread-safe and aborts a running statement, which is what
    ``sqlcipher_export`` is). Yields a one-element list that holds True once it fired."""
    fired = [False]
    done = threading.Event()

    def watch() -> None:
        while not done.wait(0.25):
            try:
                if should_stop():
                    fired[0] = True
                    conn.interrupt()
                    return
            except Exception:  # noqa: BLE001 - a broken callback must never kill the copy
                return

    t = threading.Thread(target=watch, name="oo-snapshot-stop-watch", daemon=True)
    t.start()
    try:
        yield fired
    finally:
        done.set()
        t.join(1.0)


def snapshot_preserving(
    src: Path | str,
    dest: Path | str,
    *,
    allow_file_copy: bool = False,
    should_stop=None,
) -> Path:
    """Consistent snapshot KEEPING the source's encryption state — working
    copies and pre-restore safety nets must never silently change the corpus's
    at-rest protection (an encrypted corpus stays ciphertext on disk).

    ``allow_file_copy`` opts into the byte-copy fast path (see
    :func:`_quiesced_file_copy` for the proof it demands and the failure direction).
    It is OPT-IN rather than automatic because the fast path holds the single-writer
    gate for the whole copy: that is free during an import (which owns the machine and
    has collection paused) and rude during ordinary operation, so the caller — who
    knows which it is — decides.

    ``should_stop`` (optional, a no-argument callable) lets the caller cancel a long copy:
    an ENCRYPTED copy is one statement and is interrupted within about a second (the partial
    file is removed and :class:`SnapshotStopped` raised). A PLAINTEXT copy uses SQLite's backup
    API in one step, which ``interrupt()`` cannot abort (measured) and which must stay one
    step: stepping it in chunks restarts it whenever another connection commits. So a stop
    takes effect when a plaintext copy ends, and the caller polls it then."""
    src_p, dest_p = Path(src), Path(dest)
    dest_p.parent.mkdir(parents=True, exist_ok=True)
    dest_p.unlink(missing_ok=True)
    if not is_encrypted_file(src_p):
        return snapshot_to_plaintext(src_p, dest_p)
    key = get_passphrase()
    if not key:
        raise DatabaseLockedError(sentence.said("{src_p_name} is encrypted: cannot snapshot while locked", src_p_name=src_p.name))
    if allow_file_copy:
        try:
            if _quiesced_file_copy(src_p, dest_p):
                return dest_p
        except Exception as exc:  # noqa: BLE001 - the codec path below is always correct
            # Imported here: this module must import without it (the env-take child in test_env_passphrase_taken).
            from src.monitoring.secret_scrub import log_failure

            log_failure(_LOG, "the quiesced file-copy snapshot failed; falling back to sqlcipher_export", exc, key, level=logging.WARNING)
        dest_p.unlink(missing_ok=True)  # never let a partial copy be mistaken for one
    conn = connect(src_p, check_same_thread=False)
    try:
        conn.execute(f"ATTACH DATABASE ? AS snap KEY '{_sql_literal_escape(key)}'", (str(dest_p),))
        _match_source_pragmas(conn, "snap")
        if should_stop is None:
            _export(conn, "snap")
        else:
            with _interrupt_when(conn, should_stop) as fired:
                try:
                    _export(conn, "snap")
                except Exception:
                    if fired[0]:
                        raise SnapshotStopped("the snapshot was stopped") from None
                    raise
        conn.execute("DETACH DATABASE snap")
    except SnapshotStopped:
        conn.close()
        dest_p.unlink(missing_ok=True)  # never leave a partial copy to be mistaken for one
        raise
    finally:
        with contextlib.suppress(Exception):
            conn.close()
    return dest_p
