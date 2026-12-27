"""
The ``app_state`` key→value store — the durable home for small config/UI state (D1).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Why this exists (DB-reliability D1, docs/design/DB_RELIABILITY_02_DESIGN.md §D1):
  Settings and small UI state used to live in loose JSON files under ``data_dir()``.
  A JSON file is **not transactional** (a crash mid-rewrite can truncate it), it is
  **not in the encrypted store** (settings sit in cleartext beside a SQLCipher corpus),
  and it is **absent from every backup** (the backup snapshots the DB, not the side
  files). Moving this state into a row of the encrypted corpus DB fixes all three.

What it is, stated honestly:
  A tiny ``key TEXT PRIMARY KEY → value TEXT`` table (``app_state``) holding one JSON
  blob per namespace. This module is the *generic* read/write primitive; each caller
  (the settings modules, the agenda-prefs endpoint) owns its own key + parse/validate.

Why a lazy raw connection instead of the shared ORM engine:
  ``src.database.session.engine`` is a module singleton bound to ``data_dir()`` at
  IMPORT time. The settings modules, by contrast, resolve ``data_dir()`` LAZILY on every
  call — which is exactly what lets the test-suite point each test at its own throwaway
  ``OO_DATA_DIR`` (per-test isolation). To keep that isolation intact — and to keep the
  callers' read/write API unchanged — this store resolves the live SQLite file the same
  lazy way and opens it through the ONE :func:`src.database.connect.connect` factory
  (so encryption is handled identically to the corpus). Writes take the process-wide
  single-writer gate (:func:`src.database.writer.write_lock`), so a settings write can
  never collide with the collector on the SQLite write lock (the same guarantee the ORM
  path gets). Reads never gate (WAL lets a reader pass a writer).

  A small in-process cache (keyed by db-path + key) means a hot read — e.g. the custody
  auto-log check per ingested article — does NOT re-open the encrypted file every call;
  a write refreshes its own cache entry. Single process (API + scheduler threads), so a
  lock-guarded dict is coherent; the cache is keyed by db-path so two test data dirs
  never see each other's rows.

Non-SQLite backends (a future PostgreSQL ``DATABASE_URL``) are not served here — the
readers return ``None`` so the caller falls back to its legacy file/defaults; the whole
SQLCipher/write-gate machinery is SQLite-only anyway.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import FrameType
from typing import Any

from src.utils.interrupts import wait as _wait

_LOG = logging.getLogger(__name__)

TABLE = "app_state"

# Cache: {(db_path, key): value_str_or_None}. Keyed by db_path so per-test
# ``OO_DATA_DIR`` isolation holds and two data dirs never share a row.
_lock = threading.Lock()
_cache: dict[tuple[str, str], str | None] = {}
#: Moves on every :func:`kv_invalidate`. A read or a write notes it BEFORE it touches the file and fills the cache only if it has
#: not moved since: a reader that missed the cache just before a restore replaced the file would otherwise store the old file's
#: value AFTER the invalidation and serve it for the life of the process.
_epoch = 0
#: Moves only on a WHOLE invalidation (``kv_invalidate()``: a file swap by a panic wipe, a restore, a merge or a migration), never on
#: one key's, so a holder of state read from the store (the bulk queue) can tell "the file was swapped" from "a setting was saved".
_swap_epoch = 0
#: Moves, for ONE key, at every settings write of that key (save or delete). A reader notes it BEFORE it reads the file and fills the
#: cache only if it has not moved: a reader that read the file before a writer's commit could otherwise store its older value after the
#: writer's own fill and serve it for the life of the process. Never cleared (a reset could meet a noted number again); one int per
#: key ever written. The keys are the settings namespaces, but some namespaces write one key per run (qualification_integrity writes one
#: per repair run and never deletes it), so it grows by one small int each time.
_wver: dict[tuple[str, str], int] = {}


# --------------------------------------------------------------------------- #
#  A restore's hold on settings writes
# --------------------------------------------------------------------------- #
#: How long a settings save waits for a restore that is switching the corpus file before it is refused (nothing written). The
#: restore's own file waits can reach minutes (a handle another process holds), and a request must not hang for them.
KV_WRITE_WAIT_S = float(os.environ.get("OO_KV_WRITE_WAIT_S", "30") or 30)
#: Set (to ``1``) by the test suite: a settings write entered by a thread that already holds the single-writer gate raises
#: ``AssertionError``, so the suite itself finds every caller that breaks the contract in :func:`kv_set_json`'s docstring.
_STRICT_GATE_ENV = "OO_KV_STRICT_GATE_ORDER"
#: What strict mode saw (one line each); the suite's fixture asserts it empty after every test and empties it.
STRICT_VIOLATIONS: list[str] = []


class KvWriteRefused(RuntimeError):
    """A settings write was refused, with nothing written, because a restore is switching the corpus file. The words are fixed
    and carry nothing from the engine; the API answers them as a 503 with this text as the detail, which the UI shows.

    ``retry_after_s`` is the whole seconds the API sends as ``Retry-After``, or ``None`` when no figure is true of the refusal (then no
    header is sent): see :func:`_retry_after_s`."""

    def __init__(self, text: str, retry_after_s: int | None = None) -> None:
        super().__init__(text)
        self.retry_after_s = retry_after_s


#: What the ``Retry-After`` of a save refused AT ONCE during a restore's hold is made of (a thread that holds the single-writer gate cannot wait, so it
#: is refused while the hold is mid-flight): a base for the hold's fixed work, plus a rate per GiB of the live file, because the hold ends with
#: an ``os.replace`` that frees the OLD file's blocks. Measured 2026-10-17 on ext4 on a virtual disk (7 runs per cell, plain and SQLCipher, 65 MB to
#: 1 GB: the whole hold 0.04 to 1.95 s, the replace about 0.5 s per GiB; ``fix-source-qualification/restore-hold-2026-10-17/REPORT.md`` in the
#: project files). NOT measured: any store above 1 GB (the rate is extrapolated there), Windows (the replace waits for a handle another process
#: holds, up to 300 s), a store with a large ``-wal``, any real store. A save that waited the full :data:`KV_WRITE_WAIT_S` and was then refused sends no
#: ``Retry-After`` at all: the hold has already outlasted every figure measured, so how much remains is unknown.
RETRY_AFTER_BASE_S = 1.0
RETRY_AFTER_PER_GIB_S = 0.5


def _retry_after_s(file_bytes: int | None) -> int | None:
    """Whole seconds to tell a save refused at once to wait: ``ceil(base + rate x GiB)``; ``None`` (no header) when the live file's size was not read."""
    if file_bytes is None:
        return None
    return math.ceil(RETRY_AFTER_BASE_S + RETRY_AFTER_PER_GIB_S * file_bytes / 2**30)


def _live_file_bytes() -> int | None:
    """The live corpus file's size, or ``None`` (a non-SQLite URL, or a file that cannot be read): then the refusal carries no ``Retry-After``."""
    try:
        path = _db_path()
        return os.stat(path).st_size if path else None
    except OSError:
        return None


class KvLockStuck(KvWriteRefused):
    """A settings save or a restore's hold was refused, with nothing written, because ``_hold_lock`` is owned by a thread that is in none of the
    code that takes it (R144, the stuck-lock detector): the lock was left held, and every later save would wait for it for ever. The words
    are fixed; they name the operation, the kind of thread and the UTC time, never a thread name (a request can choose one). Restart is the
    repair: the lock is never replaced here (a replaced lock lets a thread that is stuck and one that is not share a section under two locks).
    A :class:`KvWriteRefused`, so the API answers it as the same 503 with this text as the detail."""

    def __init__(self, operation: str | None, thread_kind: str, since_utc: str | None) -> None:
        self.lock = "kv_store._hold"
        self.operation = operation
        self.thread_kind = thread_kind
        self.since_utc = since_utc
        what = operation if operation else "operation not recorded"
        when = f"since {since_utc}" if since_utc else "time not recorded"
        super().__init__(
            f"The settings lock ({self.lock}) was left held by an operation that ended without letting it go ({what}, {thread_kind}, {when}), "
            "so settings cannot be saved or restored in this session. Nothing was written. Restart Open Omniscience."
        )


class KvWriteBusy(RuntimeError):
    """:func:`hold_writes` could not start within its budget: a settings save was still in flight (it may be waiting for the
    single-writer gate behind a long writer). Nothing was held."""


class KvHoldTaken(RuntimeError):
    """:func:`hold_writes` was asked while another restore holds settings writes (two restores reached the switch together). Nothing was
    held and the first hold is untouched. A :class:`RuntimeError`, as the bare one it replaces was, so a caller that caught that still does."""


#: The lock is a plain RLock and the Condition is built ON it, and the code takes ``with _hold_lock:``, never ``with _hold:``: a Condition's
#: ``__enter__`` / ``__exit__`` are Python frames, where CPython delivers a signal, so a KeyboardInterrupt landing between "taken" and "will be
#: released" left the lock taken for ever. Measured with real SIGALRM interrupts on CPython 3.13 ONLY: 15,174 of 43,142 left held in a tight loop
#: with ``with condition:``; a C lock's own ``with`` (``BEFORE_WITH``, one bytecode) left 0 of 40,151, 0 of 46,483 with ``notify_all`` inside and
#: 0 of 65,632 with ``wait`` inside; this slot: 3,156 of 29,506 before, 0 of 28,911 after. ON 3.14 THE SAME CODE LEAKS (the with statement no longer
#: compiles to ``BEFORE_WITH``): ``tests/test_condition_with_form.py`` fails on a Python that does not, so a bump re-measures first. ``wait`` /
#: ``notify_all`` stay on the Condition, which needs the lock owned, and it is. An RLock because that is what ``Condition()`` built for itself.
_hold_lock = threading.RLock()
_hold = threading.Condition(_hold_lock)  # guards the three names below; notified when a hold ends or a write finishes
_hold_by: int | None = None  # ident of the thread holding settings writes (a restore), or None
_hold_file_bytes: int | None = None  # size of the live file when the hold started (None: unread), for the refusal's Retry-After
#: What a save refused during the hold is told, and how long it may wait at the door first: a restore's text and
#: :data:`KV_WRITE_WAIT_S` unless the holder named its own (the panic wipe refuses at once, in its own words).
_hold_text: str | None = None
_hold_wait_s: float | None = None
#: One token per settings write between its start and its end (they may be waiting for the gate). A SET and not a count: a write is
#: counted by ONE call (``add``, under ``_hold_lock``, with the hold check) and released by ONE lock-free call (``remove``; a KeyError, caught,
#: for a token that was never added), then the lock is taken only to wake a waiting hold. A KeyboardInterrupt landing in a release that took the
#: lock first used to arrive before the decrement and leave the write counted for ever (about 5 % of interrupted writes with real signals on
#: CPython 3.13), so every later hold refused to start until a restart; the lock-free ``remove`` closes that, and ``_hold_lock`` above closes
#: the same hazard for the lock itself. The residual that stayed (an interrupt inside ``Condition.wait``'s Python code surfacing as a
#: ``RuntimeError`` ("cannot release un-acquired lock") in place of the KeyboardInterrupt, 0.27 % of interrupted waits) is closed by ``_wait_hold``.
_inflight: set[object] = set()


#: Who last entered a section that takes ``_hold_lock``: thread ident -> (operation, wall time). One store BEFORE each first take (the release takes record
#: it inside the lock, after their state change, because a call in a ``finally`` can be interrupted before the release), never
#: removed (a lock that was left held is named from the entry of the thread that owns it); at most one entry per thread ident that ever saved
#: a setting or held writes, and the operating system recycles idents. Written only to NAME a stuck lock; whether it is stuck is decided from the
#: stacks (:func:`_stuck_owner`), not from this.
_sections: dict[int, tuple[str, float]] = {}

#: ``owner=<ident> count=<n>`` of ``repr(RLock)``: the one way to read who owns an RLock without taking it (taking it to look is the very
#: thing that could leave it held). Pinned by ``tests/test_kv_lock_stuck.py`` on this Python; a repr it cannot read makes the detector silent,
#: never wrong (a lock that is not a plain RLock, as a test's wrapper, is not examined).
_OWNER_OF_REPR = re.compile(r"owner=(\d+) count=\d+")


def _section_codes() -> frozenset[Any]:
    """The code objects of the two functions whose bodies take ``_hold_lock``: a thread owns the lock only while one of them is on its stack."""
    return frozenset({_write_slot.__wrapped__.__code__, hold_writes.__wrapped__.__code__})  # type: ignore[attr-defined]


def _stuck_owner() -> tuple[int, tuple[str, float] | None] | None:
    """``(ident, last section entry)`` of the thread that owns ``_hold_lock`` while none of its frames is in the code that takes it, or None.

    A legitimate owner is always inside ``_write_slot`` or ``hold_writes`` (it holds the lock for bookkeeping, never across I/O or a wait, and
    ``Condition.wait`` gives it up), so an owner with no such frame, or a thread that no longer exists, left the section without letting go.
    The lock itself is never touched here."""
    m = _OWNER_OF_REPR.search(repr(_hold_lock))
    owner = int(m.group(1)) if m else 0
    if not owner or owner == threading.get_ident():
        return None
    frame: FrameType | None = sys._current_frames().get(owner)
    codes = _section_codes()
    while frame is not None:
        if frame.f_code in codes:
            return None
        frame = frame.f_back
    return owner, _sections.get(owner)


def _refuse_if_stuck() -> None:
    """Before a section's blocking take of ``_hold_lock``: raise :class:`KvLockStuck` when :func:`_stuck_owner` finds the same owner, with the same
    last section entry, on two looks one scheduling turn apart. NO TIMEOUT AND NO NUMBER: what makes a holder stuck is where it is (outside the
    code that takes the lock), not for how long, so no figure has to be chosen or measured. RESIDUAL, stated: an owner that left the section and
    a new one that entered it in the gap between the looks, by the same thread ident with the entry rewritten identically to the microsecond,
    would be read as one stuck owner. NOT COVERED, by design: only the FIRST take of each section is checked. A save that passed the check and then
    queues for the single-writer gate (the length of a write) takes ``_hold_lock`` again in its release, and a restore takes it for the drain and
    the release; if the lock was left held meanwhile, those takes block without a name. A check at the release is not added: it would be a call
    inside a ``finally``, and a KeyboardInterrupt arriving at that call skips the release itself (measured: with a note there, 8,213 of 218,166
    interrupts left the restore hold set for good). Later saves are still refused and named by their first take."""
    first = _stuck_owner()
    if first is None:
        return
    time.sleep(0)
    second = _stuck_owner()
    if second is None or second != first:
        return
    owner, entry = second
    if owner == threading.main_thread().ident:
        kind = "main thread"
    elif owner in sys._current_frames():
        kind = "worker thread"
    else:
        kind = "a thread that no longer exists"
    since = datetime.fromtimestamp(entry[1], UTC).strftime("%Y-%m-%d %H:%M:%S UTC") if entry else None
    raise KvLockStuck(entry[0] if entry else None, kind, since)


def _note_section(operation: str) -> None:
    _sections[threading.get_ident()] = (operation, time.time())


def _wait_hold(timeout: float) -> None:
    """Wait on the hold (the caller holds ``_hold_lock`` once); an interrupt of the wait stays the interrupt (see ``src.utils.interrupts``)."""
    _wait(_hold, _hold_lock, timeout)


def _caller_of_the_write() -> str:
    """``file:line in function`` of the nearest frame outside this module (the code that called ``kv_set_json`` / ``kv_delete``)."""
    import sys

    frame: FrameType | None = sys._getframe(1)
    while frame is not None and frame.f_globals.get("__name__") in (__name__, "contextlib"):  # the slot is a generator context manager
        frame = frame.f_back
    if frame is None:
        return "an unknown caller"
    return f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno} in {frame.f_code.co_name}"


@contextmanager
def _write_slot() -> Iterator[int]:
    """Around ONE settings write (before the gate is taken, never inside it): waits, bounded by :data:`KV_WRITE_WAIT_S`, while a
    restore holds settings writes, then counts the write as in flight so the restore waits for it to finish. Yields the cache epoch
    noted before the file was touched. The thread that holds the writes passes through (it is the one switching the file).

    NO LOCK IS HELD WHILE WAITING FOR THE GATE: the count is all a restore looks at, so a write queued behind a long writer
    blocks nobody else and nobody blocks it; the gate stays free for the threads that hold a connection to the old file and
    must take it to be refused and let go (a restore that held the gate itself would wait for exactly those handles)."""
    # A background job the shutdown stopped waiting for writes nothing more here (R689), whether or not the write gate is on.
    from src.database import after_shutdown

    after_shutdown.check("a settings write")
    me = threading.get_ident()
    if os.environ.get(_STRICT_GATE_ENV) == "1":
        from src.database.writer import write_gate

        if write_gate.held_by_current_thread():
            # RECORDED as well as raised: an ``except Exception`` between here and the test (thirteen callers wrap a save) swallows the
            # AssertionError, so ``tests/conftest.py`` fails the test that left a violation in the list.
            what = "a settings write was entered by a thread that holds the single-writer gate (see kv_set_json)"
            # The list is process-global, so the test that finds an entry is not always the test that made it (a thread another test
            # left running): the entry names the CALLER, which is the code to fix wherever it was noticed.
            STRICT_VIOLATIONS.append(f"{what}; called from {_caller_of_the_write()} on thread {threading.current_thread().name!r}")
            raise AssertionError(what)
    passthrough = False
    token = object()
    try:
        _note_section("settings save")
        _refuse_if_stuck()
        with _hold_lock:
            if _hold_by == me:
                passthrough = True
            elif _hold_by is not None:
                from src.database.writer import write_gate

                if write_gate.held_by_current_thread():  # waiting here would make the restore wait for this thread's connection: refuse now
                    raise KvWriteRefused(_hold_text or _REFUSED_TEXT, _retry_after_s(_hold_file_bytes))
                deadline = time.monotonic() + (KV_WRITE_WAIT_S if _hold_wait_s is None else _hold_wait_s)
                # the loop is `while True: if not <wanted>: break` and not `while <wanted>:` -- CPython 3.13 leaves the back-edge of the second form outside the `with`'s exception table (src/utils/interrupts.py)
                while True:
                    if _hold_by is None:
                        break
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise KvWriteRefused(_hold_text or _REFUSED_TEXT)
                    _wait_hold(left)
            if not passthrough:
                _inflight.add(token)  # the one statement that counts this write
        after_shutdown.check("a settings write")  # again after any wait for a restore's hold: the database may have closed meanwhile
        with _lock:
            epoch = _epoch
        yield epoch
    finally:
        try:
            _inflight.remove(token)  # one C call, no lock: an interrupt lands before it or after it, never inside
        except KeyError:  # never counted (the holder passing through, a refused write): nothing to wake
            pass
        else:
            with _hold_lock:  # only to wake a hold waiting for the count to reach zero; a missed wake costs that hold its budget, never a wrong start
                _note_section("settings save release")
                _hold.notify_all()


_REFUSED_TEXT = (
    "Your corpus is being replaced by an import right now, so this was not saved — nothing was written. "
    "Try again when the import has finished."
)


@contextmanager
def hold_writes(timeout: float, *, refused_text: str | None = None, wait_s: float | None = None) -> Iterator[None]:
    """Hold settings writes for the calling thread (a restore, from before it reads the live settings to after it has switched the
    file): a write that starts meanwhile waits (:data:`KV_WRITE_WAIT_S`) and then lands in the NEW file, or is refused with nothing
    written. Waits, up to ``timeout``, for the writes already in flight to finish; raises :class:`KvWriteBusy` (and holds nothing)
    when they do not. ``0`` does not wait: it holds only if no settings write is in flight. Not reentrant, and it takes no lock
    the single-writer gate or the corpus knows about. ``refused_text`` / ``wait_s`` replace, for this hold only, what a refused
    save is told and how long a save waits at the door (default :data:`KV_WRITE_WAIT_S`; ``0`` refuses at once)."""
    global _hold_by, _hold_file_bytes, _hold_text, _hold_wait_s
    me = threading.get_ident()
    deadline = time.monotonic() + max(0.0, timeout)
    held = False
    try:  # the hold is set INSIDE the try: an interrupt that lands as the first block ends must not leave it set
        file_bytes = _live_file_bytes()  # read before any lock is taken: the hold lock is bookkeeping only, never across file I/O
        _note_section("restore hold")
        _refuse_if_stuck()
        with _hold_lock:
            if _hold_by is not None:
                raise KvHoldTaken("settings writes are already held")
            held = True  # before the hold itself, so no interrupt can leave the hold set without the flag
            _hold_by = me  # from here a new write waits at the door
            _hold_file_bytes = file_bytes
            _hold_text, _hold_wait_s = refused_text, wait_s
        _note_section("restore hold drain")
        with _hold_lock:
            # the loop is `while True: if not <wanted>: break` and not `while <wanted>:` -- CPython 3.13 leaves the back-edge of the second form outside the `with`'s exception table (src/utils/interrupts.py)
            while True:
                if not _inflight:
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    raise KvWriteBusy("a settings save was still in flight")
                _wait_hold(left)
        yield
    finally:  # on every exit, a KeyboardInterrupt in the drain included: a hold left set refuses every later save
        if held:  # never clears another thread's hold (the "already held" refusal above)
            with _hold_lock:  # no call before this take: a KeyboardInterrupt arriving at a call in this finally would leave the hold set for good
                if _hold_by == me:  # held is set one statement before the hold: another thread may own it by now
                    _hold_by = None
                    _hold_file_bytes = None
                    _hold_text = _hold_wait_s = None
                _note_section("restore hold release")  # after the clear, for the same reason; names a leak of THIS lock by its last entry
                _hold.notify_all()


def _db_path() -> str | None:
    """Resolve the live SQLite file path the *lazy* (current-``data_dir()``) way.

    Returns ``None`` for a non-SQLite ``DATABASE_URL`` (kv-in-DB unsupported there →
    the caller falls back to its legacy file / defaults).
    """
    url = os.getenv("DATABASE_URL", "")
    if url:
        if not url.startswith("sqlite"):
            return None
        return url.removeprefix("sqlite:///")
    from src.paths import data_dir

    return str(data_dir() / "open_omniscience.db")


def _open(path: str, *, read_only: bool = False):
    """Open the live DB through the ONE connect() factory (handles SQLCipher). ``read_only`` opens an existing file ``mode=ro``: the
    connection that closes last on a file checkpoints a leftover ``-wal`` into it and deletes it, and a settings read is made before
    the boot reading of that ``-wal`` can be taken whenever something reads a setting early; a read-only open also never creates a
    file (a missing one raises, and :func:`kv_get_json` reads that as no value)."""
    from src.database.connect import connect

    conn = connect(path, check_same_thread=False, timeout=30, read_only=read_only)
    # A short busy-timeout so a transient checkpoint waits rather than erroring;
    # the write gate already prevents a *contended* writer, this is belt-and-braces.
    try:
        conn.execute("PRAGMA busy_timeout=30000")
    except Exception:  # noqa: BLE001 - pragma failure must never break a settings read
        pass
    return conn


def _ensure_table(conn) -> None:
    """Create ``app_state`` if the file predates it / a fresh test DB never ran init_db.

    Matches the alembic migration + the ``AppState`` model; a self-heal belt in the
    same spirit as ``src.database.maintenance.ensure_*`` (create_all/migration make it
    on real installs; this covers the lazy-opened, never-init_db'd test file).
    """
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE} "
        "(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT)"
    )


def _read_value(path: str, key: str, *, read_only: bool) -> str | None:
    """The raw value stored under ``key`` (``None`` when the row is absent), through one connection opened and closed here."""
    conn = _open(path, read_only=read_only)
    try:
        row = conn.execute(
            f"SELECT value FROM {TABLE} WHERE key = ?",  # noqa: S608  # nosec B608 # {TABLE} is a fixed constant ("app_state"), never input; the key is a bound param
            (key,),
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


class KvReadError(Exception):
    """A stored value that EXISTS (or may) could not be read: the store is locked, keyed to another passphrase, damaged or
    unreachable. Carries the class of the failure and none of the engine's words. Absent (no file, no table, no row) is not this.
    ``damaged`` says the value IS there and cannot be parsed (as against a store that could not be opened): the one case a save
    that supplies the whole choice may replace. ``held`` says another connection holds the file (locked or busy, or a
    keyed open refused as held), so nothing about the value is known; a caller can name that instead of a damaged store."""

    def __init__(self, what: str, damaged: bool = False, held: bool = False) -> None:
        super().__init__(what)
        self.damaged = damaged
        self.held = held


#: How long a failed read is remembered, so that a caller asking again and again (a stream's every event) does not open a
#: failing store each time. It protects the store from a retry storm and nothing else: a write or an invalidation clears it.
_FAIL_HOLD_S = 2.0
_failed: dict[tuple[str, str], tuple[float, str, bool]] = {}
#: Store files read or written in this process: one of them gone later is a failure, where one never there is a first run.
_seen: set[str] = set()

#: The failures of a READ-ONLY open that a read-write open can get past (a hot rollback journal to recover, a directory the
#: process cannot write the ``-shm`` into). Anything else (a wrong key, a lock, a busy timeout, a damaged file) is not retried:
#: a read-write open of a keyed store with a wrong key folds and deletes a leftover ``-wal``, and a lock would stall twice.
_RO_ONLY_FAILURES = ("unable to open database file", "readonly database")


def _ro_only_failure(exc: BaseException | None) -> bool:
    # By name: the keyed driver (sqlcipher3) raises its own ``OperationalError``, not sqlite3's.
    return type(exc).__name__ == "OperationalError" and any(w in str(exc).lower() for w in _RO_ONLY_FAILURES)


def _held_failure(exc: BaseException) -> bool:
    """Whether a failed read failed because another connection holds the file (R788): a keyed open refused as held, or
    SQLite's locked/busy answer. By class name and the engine's fixed words only, so nothing else of the text is kept."""
    if type(exc).__name__ == "StoreHeldError":
        return True
    from src.database.write import is_locked_error

    return is_locked_error(exc)


def kv_get_json_checked(key: str) -> dict | None:
    """:func:`kv_get_json`, except that a read which FAILED raises :class:`KvReadError` instead of reading as absent.

    ``None`` is a fact (no file, no table or no row, or a value that is not an object); an error is not, and a caller whose
    default is the permissive answer (the transport setting) must not take one for the other. The failure is recorded by class
    only: the driver's text can quote a statement, and the error behind a keyed open chains the driver's own."""
    import time

    path = _db_path()
    if path is None:
        return None
    ck = (path, key)
    with _lock:
        if ck in _cache:
            return _parsed(_cache[ck])
        held = _failed.get(ck)
        if held is not None and held[0] > time.monotonic():
            raise KvReadError(held[1], held=held[2])
        epoch, ver = _epoch, _wver.get(ck, 0)
    try:
        try:
            raw = _read_value(path, key, read_only=True)
        except Exception as ro_exc:  # noqa: BLE001 - classified below
            if not _ro_only_failure(ro_exc):
                raise
            _LOG.debug("kv_get_json(%r): read-only open failed (%s); retrying read-write", key, type(ro_exc).__name__)
            raw = _read_value(path, key, read_only=False)
    except Exception as exc:  # noqa: BLE001 - absent is a value; the rest is a failure
        if isinstance(exc, FileNotFoundError) or "no such table" in str(exc).lower():
            with _lock:
                vanished = path in _seen
            if not vanished:
                return None  # a first run: nothing stored yet
            # The store was read (or written) earlier in this process and is gone now: that is a failure, not a first run.
        what = type(exc).__name__
        held_by_other = _held_failure(exc)
        _LOG.debug("kv_get_json(%r) unreadable (%s)", key, what)
        with _lock:
            if _epoch == epoch and _wver.get(ck, 0) == ver:  # a read the swap broke is not held against the file that is live now
                _failed[ck] = (time.monotonic() + _FAIL_HOLD_S, what, held_by_other)
        raise KvReadError(what, held=held_by_other) from None
    with _lock:
        if _epoch == epoch and _wver.get(ck, 0) == ver:  # an invalidation or a save of this key since the read began: what it read may be stale
            _cache[ck] = raw
            _failed.pop(ck, None)
            _seen.add(path)
    return _parsed(raw)


def _parsed(raw: str | None) -> dict | None:
    """``None`` only for an absent value. A value that is there and is not a JSON object is a failed read (damaged), by class."""
    try:
        return _loads_strict(raw)
    except ValueError:
        raise KvReadError("ValueError", damaged=True) from None


def clear_failures() -> None:
    """Forget the failed reads held for :data:`_FAIL_HOLD_S` (the key changed: a store that was locked may read now)."""
    with _lock:
        _failed.clear()


def forget_stores() -> None:
    """Forget the stores seen: one that was erased or created is not a vanished one. Called where a passphrase is actually set,
    a store is created, or the crypto-erase ran, never on a failed unlock's clearing of the key."""
    with _lock:
        _seen.clear()


def is_damaged(exc: BaseException) -> bool:
    """Whether a failed strict read means the value is THERE and cannot be parsed (as against a store that could not be opened)."""
    return isinstance(exc, ValueError) or bool(getattr(exc, "damaged", False))


def refusal_text(exc: BaseException) -> str:
    """The class of a failed read, and the way out when the value is damaged; never the engine's words."""
    out = f"the stored settings could not be read ({type(exc).__name__}); nothing was changed"
    if is_damaged(exc):
        out += " - choose the settings again and save to replace them"
    return out


def kv_get_json(key: str) -> dict | None:
    """Return the JSON object stored under ``key`` (parsed), or ``None`` if absent.

    Read-only: never creates the table or writes. Any error (locked/missing DB, no
    table yet, unreadable value) degrades to ``None`` so the caller can fall back.
    A caller for which the fallback is the permissive answer uses :func:`kv_get_json_checked`.
    """
    try:
        return kv_get_json_checked(key)
    except KvReadError:
        return None


def kv_get_json_strict(key: str) -> dict | None:
    """Like :func:`kv_get_json`, but an UNREADABLE store raises instead of reading as absent.

    ``None`` here means the key is genuinely not there (or the table does not exist yet, which is
    the same fact on a fresh file); a value that IS there but cannot be parsed as a JSON object
    raises too, since reading corruption as "no record" is the same silent replacement. Use it
    where a caller will REWRITE what it read: treating a
    locked or failing database as "no record" and then writing would silently replace a record the
    caller was meant to extend. Bypasses the cache on a miss only, like :func:`kv_get_json`.
    """
    path = _db_path()
    if path is None:
        return None
    ck = (path, key)
    with _lock:
        if ck in _cache:
            return _loads_strict(_cache[ck])
        epoch, ver = _epoch, _wver.get(ck, 0)
    conn = _open(path)
    try:
        try:
            row = conn.execute(
                f"SELECT value FROM {TABLE} WHERE key = ?",  # noqa: S608  # nosec B608 # {TABLE} is a fixed constant ("app_state"), never input; the key is a bound param
                (key,),
            ).fetchone()
        except Exception as exc:  # noqa: BLE001 - only "no such table" means absent
            if "no such table" in str(exc).lower():
                return None
            raise
        raw = row[0] if row else None
    finally:
        conn.close()
    with _lock:
        if _epoch == epoch and _wver.get(ck, 0) == ver:
            _cache[ck] = raw
    return _loads_strict(raw)


class KvSwapped(RuntimeError):
    """A write made with ``expect_swap`` found the file swapped since: nothing was written."""


def _swapped_since(expect_swap: int | None) -> bool:
    if expect_swap is None:
        return False
    with _lock:
        return _swap_epoch != expect_swap


def kv_set_json(key: str, obj: dict, *, expect_swap: int | None = None, keep_existing: bool = False) -> None:
    """Upsert ``obj`` (as JSON) under ``key`` transactionally, under the write gate.

    Raises on a genuine write failure (a locked encrypted store, a disk error) so a
    save the operator initiated is never silently lost.

    CALLER CONSTRAINT: do not call this (nor ``save_settings``) from inside an OPEN ORM
    write transaction on the SAME thread. The write gate is reentrant per-thread, so it
    would let this open a SECOND raw connection whose INSERT then contends with the still-
    open ORM writer on the one SQLite file (busy_timeout stall → OperationalError). Every
    current caller loads/saves settings OUTSIDE a write txn (after commit, or on the
    network/fetcher path); keep it that way. The test suite sets ``OO_KV_STRICT_GATE_ORDER=1``, which makes a call from a thread that
    holds the gate raise, so a caller that breaks this fails a test; a restore that is switching the corpus file refuses such a call
    at once (:class:`KvWriteRefused`) rather than wait for it.

    A restore HOLDS settings writes (:func:`hold_writes`) while it reads the live settings and switches the file: a save that
    arrives then waits, up to ``OO_KV_WRITE_WAIT_S``, and lands in the NEW file; one that cannot wait is refused with nothing
    written (:class:`KvWriteRefused`, answered by the API as a 503 whose detail the UI shows).

    ``keep_existing``: a value already stored under ``key`` stays, whoever stored it and whenever (:func:`kv_row_or_file`).
    """
    path = _db_path()
    if path is None:
        raise RuntimeError("app_state kv is only available on a SQLite backend")
    value = json.dumps(obj, ensure_ascii=False, sort_keys=True)
    now = datetime.now(UTC).isoformat()
    from src.database.writer import write_lock

    with _write_slot() as epoch, write_lock():
        # ``expect_swap`` (:func:`kv_swap_epoch` when the caller read what it writes): checked HERE, after a restore's hold was
        # waited out, because a save that waited lands in the new file, and state read from the old one must not.
        if _swapped_since(expect_swap):
            raise KvSwapped("the corpus file was swapped since this value was read")
        committed = False
        try:
            conn = _open(path)
            try:
                _ensure_table(conn)
                conn.execute(
                    f"INSERT INTO {TABLE} (key, value, updated_at) VALUES (?, ?, ?) "  # noqa: S608  # nosec B608 # {TABLE} is a fixed constant ("app_state"), never input; values are bound params
                    + ("ON CONFLICT(key) DO NOTHING" if keep_existing else
                       "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at"),
                    (key, value, now),
                )
                conn.commit()
                committed = True
            finally:
                conn.close()
        finally:
            # Runs however the write ended, so a failure AFTER the commit landed (the close, an interrupt) cannot leave the older
            # value cached over what the file now holds, nor let a reader that noted the version before the commit fill its older
            # value: the version always moves, and the entry is filled only by a commit that is known to have landed.
            #
            # Filled INSIDE the gate: two saves of one key leave the file in the order they held the gate, and their fills must
            # follow that order (outside it, the earlier save could fill last and serve the older value). With OO_WRITE_GATE=0 the
            # gate does not serialise, and two saves of one key can still fill out of order: the gate is what this relies on. The
            # leaf lock below is never held while anything waits for the gate, so taking it here adds no order.
            #
            # The older entry is dropped FIRST: a signal that lands between the statements below then leaves no entry (the next read
            # goes to the file), never the older one under a version that has moved. (A signal landing before the pop itself leaves
            # the older entry under the older version: the same residual as a read's, and the closing of the section is not atomic.)
            with _lock:
                _cache.pop((path, key), None)
                _wver[(path, key)] = _wver.get((path, key), 0) + 1
                if committed and _epoch == epoch and not keep_existing:  # which value the row now holds is not known
                    # Not filled when an invalidation landed since the write began (a restore's, or another key's: the epoch is
                    # global) or the commit is not known to have landed: an OLDER value must not be served over what was saved.
                    _cache[(path, key)] = value
                    _seen.add(path)
                if committed:
                    _failed.pop((path, key), None)


def kv_row_or_file(key: str, from_file: Callable[[], dict | None], *, read: Callable[[str], dict | None], not_stored: Callable[[str], None]) -> dict | None:
    """The settings stored under ``key``; where the store was read and holds none, those of the old settings file, stored as the row. What
    is stored always wins: the row is read again after the file was, so a save made meanwhile is the answer, and a read that fails raises
    as ``read`` does. A file that could not be stored (``not_stored`` is told the class of the error) is tried again at the next read."""
    raw = read(key)
    if raw is not None:
        return raw
    old = from_file()
    if old is None:
        return None
    try:
        kv_set_json(key, old, keep_existing=True)
    except Exception as exc:  # noqa: BLE001 - best effort; the read below decides
        not_stored(type(exc).__name__)
    raw = read(key)
    return old if raw is None else raw


def kv_delete(key: str, *, expect_swap: int | None = None) -> None:
    """Remove ``key`` (best-effort; a missing table is a no-op). With ``expect_swap``, nothing is removed from a file swapped in
    since (see :func:`kv_set_json`)."""
    path = _db_path()
    if path is None:
        return
    from src.database.writer import write_lock

    with _write_slot(), write_lock():
        if _swapped_since(expect_swap):
            return
        try:
            try:
                conn = _open(path)
                try:
                    _ensure_table(conn)
                    conn.execute(
                        f"DELETE FROM {TABLE} WHERE key = ?",  # noqa: S608  # nosec B608 # {TABLE} is a fixed constant ("app_state"), never input; the key is a bound param
                        (key,),
                    )
                    conn.commit()
                finally:
                    conn.close()
            except Exception as exc:  # noqa: BLE001 - delete is best-effort; the class only (a keyed open chains the driver's error)
                _LOG.debug("kv_delete(%r) failed (%s)", key, type(exc).__name__)
        finally:
            with _lock:  # inside the gate, like the save's fill, and however the delete ended (a BaseException after the commit too)
                _cache.pop((path, key), None)
                _wver[(path, key)] = _wver.get((path, key), 0) + 1
                _failed.pop((path, key), None)


def kv_invalidate(key: str | None = None) -> None:
    """Clear the in-process cache (test hook / after an external DB swap).

    ``None`` clears everything; a key clears just that key's entries across data dirs.
    """
    global _epoch, _swap_epoch
    with _lock:
        _epoch += 1
        if key is None:
            _swap_epoch += 1
            _cache.clear()
            _failed.clear()
            _seen.clear()
        else:
            _forget_key(_failed, key)
            _forget_key(_cache, key)


def kv_forget_if_changed(key: str, raw: str | None) -> bool:
    """Drop ``key``'s cached value when it is not ``raw``, the value just read from the live file by another route (R788).

    For a caller that holds an open connection on the store and has read the row through it: the cache answers a later
    read only if it still says what the file says. Equal, the cached value stays (a pooled store pays one indexed read, not
    a second keyed open). Different, or nothing cached to compare, the cached value is dropped, so the next read goes to
    the file. Either way the KEY's version moves, so a read of this key that began before this one, perhaps on the file as
    it was before a migration, never stores what it read; reads of other keys, and the short failure hold, are left
    alone (a global move here would run on every new connection). Returns whether the value was dropped."""
    path = _db_path()
    with _lock:
        if path is not None:
            _wver[(path, key)] = _wver.get((path, key), 0) + 1
            if (path, key) in _cache and _cache[(path, key)] == raw:
                return False
        _forget_key(_cache, key)
    return True


def save_would_wait() -> bool:
    """Whether a settings save started now would wait: a restore holds them, or another writer has the single-writer gate. A look, not a claim:
    for a save nobody asked for, which can be left to a later moment."""
    from src.database.writer import write_gate

    return _hold_by is not None or write_gate.stats()["holder"] is not None


def kv_swap_epoch() -> int:
    """How many whole invalidations (file swaps) this process has seen; see ``_swap_epoch``."""
    return _swap_epoch


def _forget_key(table: dict, key: str) -> None:
    """Drop every entry of ``table`` whose key is ``(_, key)``. The loop is HERE and not in :func:`kv_invalidate`: a loop of this shape written
    under ``with _lock:`` has a back-edge outside the ``with``'s exception-table entry on CPython 3.13 (see ``src/utils/interrupts.py``), where
    in a function with no handler an interrupt at it simply propagates to the caller's call, which the ``with`` covers."""
    for ck in [ck for ck in table if ck[1] == key]:
        table.pop(ck, None)


def _loads_strict(raw: str | None) -> dict | None:
    """``None`` only for an absent value; a value that is there but is not a JSON object raises."""
    if raw is None:
        return None
    val = json.loads(raw)  # ValueError on a truncated or corrupt value
    if not isinstance(val, dict):
        raise ValueError("stored value is not a JSON object")
    return val


def _loads(raw: str | None) -> dict | None:
    if raw is None:
        return None
    try:
        val = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return val if isinstance(val, dict) else None
