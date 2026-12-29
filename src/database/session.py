"""
Database engine, session lifecycle, and FastAPI dependency.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Design (single local user, loopback-only, SQLite default):
  * NO side effects at import. The engine is created lazily; tables are created
    only by an explicit ``init_db()`` call from the application lifespan. Importing
    this module (or ``models``) must never create a database file or spawn a thread.
  * SQLite runs in WAL mode with a busy timeout and foreign keys enforced, so the
    single-writer + concurrent-reader pattern (API reading while the scraper writes)
    behaves correctly instead of throwing "database is locked".
  * Sessions are acquired per-request / per-operation via ``get_db`` (FastAPI
    ``Depends``) or the ``session_scope`` context manager -- never one global
    Session shared across threads.

**SQLite is the only SUPPORTED backend** (audit ARCH-06 / question J3, ruled
2026-09-07; see ``docs/ARCHITECTURE.md``). A non-SQLite ``DATABASE_URL`` is not
rejected -- the engine is still built and ordinary ORM reads and writes work -- but
this docstring used to call that "honoured … the SQLite-specific PRAGMAs are simply
skipped", and that understated the loss by a wide margin. What a non-SQLite engine
actually skips is the SQLCipher connection factory and therefore **at-rest
encryption**, which is this app's whole stated security model; FTS5 and therefore
**the entire search path**; the single-writer gate; and the boot index self-heal.
``_build_engine`` logs a WARNING naming that, so such a URL degrades LOUDLY instead
of producing a half-working app that looks fine.
"""

from __future__ import annotations

import logging
import math
import os
import sys
import threading
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, event, exc
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session as SASession
from sqlalchemy.orm import sessionmaker

# Row 543: the PMI denominator's write counters, on the Engine and Pool classes, before any engine exists (same reason).
from src.analytics import pmi_total as _pmi_total  # noqa: F401

# Row 468: the bulk re-index page-cache listeners go on the Pool class here, before any engine exists, never on a live pool
# (SQLAlchemy iterates a pool's listeners unlocked; a registration mid-checkout failed another thread's write).
from src.analytics import reindex_cache as _reindex_cache  # noqa: F401

# --------------------------------------------------------------------------- #
# Paths & URL
# --------------------------------------------------------------------------- #
# Data directory resolution is centralised in src.paths so a source checkout, an
# editable install under $HOME, and a wheel install into a read-only location all
# behave correctly (see that module's docstring). OO_DATA_DIR still wins.
from src.database import damage as _damage
from src.database import dispose_hooks as _dispose_hooks  # noqa: F401 - row 469: one class-level dispose listener, before any engine
from src.database import drive_pin as _drive_pin  # noqa: F401 - R812: tracks every pool connection from the first

# Before any engine exists: every pool's new connections get the search index's transform
# functions, which its sync triggers call (Q506/Q507, src/database/fts_norm.py).
from src.database import fts_norm as _fts_norm  # noqa: F401
from src.database import library_generation as _library_generation
from src.database.file_identity import identity
from src.database.init_steps import recorded as _record_init_steps
from src.database.init_steps import step as _init_step
from src.database.log_scrub import STORE_FILE, switch_to_wal
from src.database.pool_reserve import ReservingQueuePool
from src.database.statement_kind import is_plain_read as _is_plain_read
from src.database.writer import _SESSION_FLAG as _WRITE_GATE_SESSION_FLAG
from src.monitoring.secret_scrub import log_failure
from src.paths import data_dir, default_sqlite_url

DATA_DIR = data_dir()

DATABASE_URL = os.getenv("DATABASE_URL", default_sqlite_url())
_IS_SQLITE = DATABASE_URL.startswith("sqlite")


def _sqlite_file(url: str) -> str:
    """The file a ``sqlite:///`` URL names, as the creator opens it (the string as written, not SQLAlchemy's parsed ``url.database``, which
    drops a ``?`` suffix and un-escapes ``%``)."""
    return url.removeprefix("sqlite:///")


#: The database file the pool's connections are opened on, or ``None`` off SQLite. The one source the shutdown write-back reads, so the step
#: and the creator cannot name different files.
DB_FILE: str | None = _sqlite_file(DATABASE_URL) if _IS_SQLITE else None
if DB_FILE:
    # R789: the library's descriptor for Python reads is never closed while the name leads to it (src.database.connect).
    from src.database.store_pins import pin_store as _pin_store

    _pin_store(DB_FILE)


#: Which file was at the library's path right before this thread's newest pooled connection was opened (row 1579), until the listener below files it.
_OPENED = threading.local()


def _pool_timeout_s() -> float:
    """``OO_DB_POOL_TIMEOUT``: how long a checkout waits for a pooled connection (default 30 s).

    A value the pool cannot use is refused and the default used, with a log line: ``nan`` (it
    spins a core at full speed for ever), ``inf`` or anything above ``threading.TIMEOUT_MAX``
    (``OverflowError`` from the first checkout that has to wait), a negative number
    (``ValueError``, there as well), and an unparseable value (``abc``, empty), which used to stop
    the app at import. Every value the pool CAN use, ``0`` (fail at once) and a wait of minutes
    included, is kept as it is: this is not a clamp."""
    raw = os.getenv("OO_DB_POOL_TIMEOUT", "30")
    try:
        value = float(raw)
    except ValueError:
        value = float("nan")
    if not math.isfinite(value) or value < 0 or value > threading.TIMEOUT_MAX:
        # Resolved by NAME: this runs inside the module-level ``_build_engine()`` call, above the
        # module's ``_LOG``.
        logging.getLogger("database.session").warning(
            "OO_DB_POOL_TIMEOUT=%r is not a number of seconds the pool can wait; using the default, 30 s", raw
        )
        return 30.0
    return value


def _build_engine() -> Engine:
    """Create the SQLAlchemy engine with backend-appropriate settings."""
    if _IS_SQLITE:
        # Every connection comes from the ONE factory (src/database/connect.py),
        # which opens the file per its real at-rest state: SQLCipher + PRAGMA key
        # when encrypted (the ruled default), stdlib sqlite3 when plaintext, and
        # a loud DatabaseLockedError while an encrypted store awaits its
        # passphrase. The URL is kept so engine.url.database stays truthful.
        # check_same_thread=False is safe here because sessions are
        # request/operation scoped (see module docstring), not shared globally.
        db_path = _sqlite_file(DATABASE_URL)

        def _creator():
            from src.database.at_rest_state import note_main_open
            from src.database.connect import connect

            _OPENED.file = identity(db_path)
            conn = connect(db_path, check_same_thread=False, timeout=30)
            note_main_open(db_path)  # R820 (4): the record's identity of the corpus, once per process; never fails the open
            return conn

        # Pool sized for the bandwidth-governed collector: up to ~50 workers may
        # hold a session concurrently (reads; writes still serialise through the
        # single-writer gate), so the default QueuePool (5 + 10 overflow) would
        # block them. Overflow connections beyond pool_size are closed on return
        # (each re-open re-derives the SQLCipher key — a known, logged cost); the
        # governor's memory back-off keeps the number actually open in check.
        # S1.1: the pool's SIZE is now a function of the machine, not a constant.
        # 8 + 64 connections at 64 MiB of page cache each is a 4.6 GB worst case that
        # nothing computed before; on the 3.3 GB field machine that is the whole
        # machine. The budget resolves it from total RAM ONCE, and an explicit
        # OO_DB_POOL_SIZE / OO_DB_MAX_OVERFLOW still wins (it is read inside the
        # budget, and reported there as an override). Read HERE, at engine build, so
        # it is applied before the first connection exists — the pool size cannot be
        # changed on a live engine.
        from src.config.memory_budget import budget as _memory_budget

        _b = _memory_budget()
        return create_engine(
            DATABASE_URL,
            future=True,
            # The independent read's S1 on R637: an error's text and the engine's INFO log name the statement, never the values bound
            # to it. Those values are a title, a page's text, a feed address with its login (url_to_store puts a kept login back into
            # an edit), and an escaped error reaches the server's "Exception in ASGI application" line as it made its message, behind
            # a filter that takes out passphrases only. ``exc.params`` and a pickled error still hold them; nothing in src/ reads them.
            hide_parameters=True,
            # Opened under the library lock, stamped with the generation read under it (``database/library_generation.py``).
            creator=_library_generation.guarded_creator(_creator),
            pool_size=int(_b["db_pool_size"]),
            max_overflow=int(_b["db_max_overflow"]),
            pool_timeout=_pool_timeout_s(),
            # D44 = a: collector-role checkouts leave the API's margin free.
            poolclass=ReservingQueuePool,
            # R470 (D1): hand out the connection that was returned LAST. A connection's page cache is its own, so a
            # flush on the connection the previous flush used reads from a warm cache: 50 to 54 of 84 flushes on a
            # 4.4 GB encrypted store, 2,322 / 2,151 pages read before the COMMIT against 3,076 under the default
            # first-in-first-out order (the rotation that hands every flush a connection another flush warmed last).
            # An upper bound: a commit by any other connection between two flushes drops the cache whatever the order.
            pool_use_lifo=True,
        )
    # NOT SQLite. Nothing here refuses the URL -- refusing would break an install in
    # the name of documenting it -- but a silent half-working app is the dishonest
    # outcome, so say what is missing, once, at the only place that knows. The logger
    # is resolved by NAME rather than through the module's ``_LOG``, because that
    # binding lives below the module-level ``_build_engine()`` call this line runs
    # inside. Only the SCHEME is printed: a DATABASE_URL carries a password, and the
    # error log ships inside the diagnostics bundle an operator hands to somebody else.
    logging.getLogger("database.session").warning(
        "DATABASE_URL is %s, not SQLite. SQLite is the only supported backend "
        "(docs/ARCHITECTURE.md): this engine has NO at-rest encryption (the SQLCipher "
        "connection factory is SQLite-only), NO full-text search (FTS5 -- search will "
        "be empty), no single-writer gate and no boot index self-heal.",
        DATABASE_URL.split("://", 1)[0] + "://...",
    )
    # PostgreSQL / other: modest pool suitable for a single-user server.
    return create_engine(
        DATABASE_URL,
        future=True,
        hide_parameters=True,  # as the SQLite engine above (the independent read's S1 on R637)
        pool_pre_ping=True,
        pool_size=int(os.getenv("DB_POOL_SIZE", "5")),
        max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "10")),
        pool_recycle=3600,
    )


engine: Engine = _build_engine()


def wal_size_limit_bytes() -> int:
    """The ``-wal``'s RESTING ceiling in force (``OO_WAL_SIZE_LIMIT_MB``, default 64; ``<= 0``
    restores SQLite's no-limit default, answered as ``-1``), in bytes. A log that ever grew past
    it is truncated back to EXACTLY this size and rests there, so a leftover ``-wal`` of this size
    says how big the log once was, not how much of it is unapplied (the unlock page's recovery
    floor reads it for that reason)."""
    try:
        wal_mb = int(os.getenv("OO_WAL_SIZE_LIMIT_MB", "64"))
    except ValueError:
        wal_mb = 64
    return wal_mb * 1024 * 1024 if wal_mb > 0 else -1


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_connection, _connection_record) -> None:
    """Apply WAL + safety/concurrency PRAGMAs to every new SQLite connection."""
    if not _IS_SQLITE:
        return
    cursor = dbapi_connection.cursor()
    try:
        switch_to_wal(cursor)
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=30000")  # ms; wait instead of erroring
        cursor.execute("PRAGMA synchronous=NORMAL")  # safe with WAL, much faster
        if sys.platform == "darwin":
            # Row 1074: a checkpoint is where a WAL commit reaches the database file; on macOS make that flush reach the
            # drive's own cache too (F_FULLFSYNC). Each commit stays synchronous=NORMAL, as on every platform.
            cursor.execute("PRAGMA checkpoint_fullfsync=ON")
        # Trade RAM for CPU (maintainer field report 2026-06-12: 600 MB RAM idle
        # while 2 cores saturate). SQLite's default page cache is ~2 MB per
        # connection, so a 243 MB corpus is re-walked from cold pages on every
        # aggregation; 64 MB keeps the hot b-trees decoded. temp_store=MEMORY
        # moves GROUP BY / ORDER BY scratch trees off disk. Both matter MORE
        # under SQLCipher, where every page re-read costs a decrypt.
        #
        # MEMORY KNOB (field log 2026-06-18: process RSS 1.28 GB on a 6 GB box).
        # This cache is PER CONNECTION, so the worst case is ~cache_mb × (pool_size
        # + max_overflow) connections held warm. The default stays 64 MiB (the
        # aggregation speed-up is real), but OO_SQLITE_CACHE_MB lets a memory-
        # constrained operator turn it down (e.g. 16) without code changes.
        # Resolved via the power-profile knob (OO_SQLITE_CACHE_MB override, else the active
        # profile; Optimized = 64, byte-identical to today). Read PER CONNECTION, so a profile
        # switch applies to new connections; never raises (clamped ≥ 2).
        # S1.1: the profile knob still decides when the operator set one; otherwise the
        # RAM-aware budget does, so the per-connection cache scales with the machine
        # instead of being a flat 64 MiB on a 3.3 GB box.
        from src.config.memory_budget import budget as _memory_budget
        from src.config.power_profiles import sqlite_cache_mb

        cache_mb = (
            sqlite_cache_mb()
            if os.getenv("OO_SQLITE_CACHE_MB") is not None
            else int(_memory_budget()["sqlite_cache_mb"])
        )
        cursor.execute(f"PRAGMA cache_size=-{cache_mb * 1024}")  # negative = KiB
        cursor.execute("PRAGMA temp_store=MEMORY")
        # WAL RESTING CEILING (STORAGE_5TB_PLAN §3 Phase-A: "journal_size_limit is set
        # NOWHERE"). journal_mode=WAL grows the -wal to its high-water mark and, by default
        # (limit -1), NEVER truncates it back after a checkpoint — so on our workload
        # (continuous ingest + always-on UI polls) the -wal sits at its peak between the
        # inter-pass TRUNCATE checkpoints, wasting disk. This caps the size the -wal is
        # truncated to on an automatic checkpoint, giving it a resting ceiling; it does NOT
        # bound growth DURING a long transaction/reader-starvation (that is measured, not
        # tuned — see the storage diagnostic's wal_bytes). OO_WAL_SIZE_LIMIT_MB overrides;
        # <=0 restores SQLite's default (no limit). Bytes.
        cursor.execute(f"PRAGMA journal_size_limit={wal_size_limit_bytes()}")
        # mmap for PLAINTEXT stores only: SQLCipher pages cannot be memory-
        # mapped through the codec (every page passes the decrypt), so mmap
        # there would be a fabricated speed-up. For plaintext files it lets
        # reads come straight from the OS page cache without a copy.
        if "sqlcipher" not in type(dbapi_connection).__module__:
            cursor.execute("PRAGMA mmap_size=268435456")  # 256 MiB
    finally:
        cursor.close()


@event.listens_for(engine, "connect")
def _country_form_recheck(dbapi_connection, _connection_record) -> None:
    """R788: a new physical connection re-reads the store's country form and migration journal before anything runs on
    it, so a migration this process did not see (its pool was empty) is not written over in the old form, and a store a
    cut run left in both forms is refused here, the connection closed (``country_form.recheck_on_new_connection``)."""
    if not _IS_SQLITE:
        return
    from src.database.country_form import recheck_on_new_connection

    recheck_on_new_connection(dbapi_connection)


#: The SQLite messages a vanished drive produces (R86): the file's device is gone.
_DISK_GONE = ("disk i/o error", "unable to open database file", "no such device")


@event.listens_for(engine, "handle_error")
def _data_drive_on_disk_error(context) -> None:
    """A disk error on the corpus asks the data-drive watchdog to look NOW (R86) rather
    than at its next 2 s tick. Observes only: the error still propagates unchanged."""
    msg = str(getattr(context, "original_exception", "") or "").lower()
    hit = next((m for m in _DISK_GONE if m in msg), None)
    if hit is None:
        return
    try:
        from src.safety.data_volume import MONITOR

        MONITOR.poke(f"database error: {hit}")  # our own marker, never the driver's words
    except Exception:  # noqa: BLE001 - an observer never replaces the real error
        pass


@event.listens_for(engine, "handle_error")
def _storage_guard_on_disk_full(context) -> None:
    """A write that FAILED for want of space stops collection NOW (storage guard, rank 2).

    On the field's fullest machine one pass after another failed on the same full drive
    (fourteen in a row), because nothing connected "the disk is full" to "do not start the
    next pass". The guard's supervisor would see the free figure within five seconds; this
    closes the gap between the failure and that sample, and covers a drive that reports
    room but refuses writes (a quota). SQLite's plain "disk I/O error" counts when the drive's
    free space is below the reserve (a copy-on-write filesystem reports ENOSPC at fsync that
    way). Observes only: the error still propagates unchanged.
    """
    try:
        from src.scheduler.storage_guard import on_engine_error

        on_engine_error(context)
    except Exception:  # noqa: BLE001 - an observer never replaces the real error
        pass


# A failed statement whose DRIVER error is SQLITE_CORRUPT names the corpus file as damaged and pauses
# its writers (``database/damage.py``). Observes only: the error still propagates unchanged.
_damage.attach(engine, _damage.FILE_CORPUS)

# A connection made before a repair (or a restore) switched the library to a new file must not be used after it: its statements and
# its COMMIT would land in the file that is now kept under a second name (``database/library_generation.py``).
_library_generation.attach(engine)


class ConnectionReplaced(exc.DisconnectionError):
    """Not a failure: the pool is asked to open another connection (``pool_watch`` does not count it)."""

    oo_planned = True


if DB_FILE:

    @event.listens_for(engine, "connect")
    def _note_store_file(_dbapi_connection, connection_record) -> None:
        connection_record.info[STORE_FILE] = getattr(_OPENED, "file", None)

    @event.listens_for(engine, "checkout")
    def _replace_the_connection_that_made_the_file(_dbapi_connection, connection_record, _proxy) -> None:
        """A connection that made a new library itself does not know its file (there was none before it), and the log would never be overwritten
        through it: it is used once, and the pool opens another in its place the next time."""
        info = connection_record.info
        if info.get(STORE_FILE) is None and info.setdefault("oo_used", 0) and identity(str(DB_FILE)) is not None:
            raise ConnectionReplaced("this connection made the library's file; another one is opened on it")
        info["oo_used"] = 1


@event.listens_for(engine, "reset")
def _disarm_progress_handler(dbapi_connection, _connection_record, _reset_state) -> None:
    """S2.1: no connection may re-enter the pool carrying a progress handler.

    ``statement_deadline`` arms the SQLite progress handler, which is state on
    the DBAPI CONNECTION, not on the session. A block that ends (or merely
    commits) while its deadline is still running returns an ARMED connection to
    the pool, and the next thread to check it out is interrupted on the first
    thread's clock -- reproduced against the shipped code: with
    ``pool_size=1`` thread B's own statement raised ``interrupted`` while
    thread A was still inside its block.

    ``reset`` is the right hook, verified against the installed SQLAlchemy
    (2.0.52) rather than assumed: it fires before checkin on QueuePool, before
    close on NullPool (the read-snapshot engines), and on a bare
    ``raw_connection()`` checkout+close -- so there is no return path that
    escapes it.

    Defensive by construction: a driver without the attribute, or a connection
    already closed, needs no disarm and must never turn a checkin into an error.
    """
    try:
        handler = getattr(dbapi_connection, "set_progress_handler", None)
        if handler is not None:
            handler(None, 0)
    except Exception:  # noqa: BLE001 - a checkin must never fail on a teardown
        pass


# Session factory. Explicit commits/flushes for predictable transaction control.
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False, future=True)

# Back-compat alias: a lot of existing code does ``from ...models import Session``.
Session = SessionLocal

from src.database import after_shutdown as _after_shutdown  # noqa: E402

# Every engine refuses a job the shutdown stopped waiting for (R689); idle cost: one dict read. Installed BEFORE the write gate's
# listeners, so a refused commit is refused before the gate opens a commit segment it would never close.
_after_shutdown.install()

# The single-writer gate (keystone #1): serialise every write through one
# in-process queue so two writers never collide on the SQLite write lock. Wired
# via session events so ORM write paths need no call-site change; SQLite only
# (a server PostgreSQL backend has its own concurrency control). See
# src/database/writer.py for the full rationale.
if _IS_SQLITE:
    from src.database.writer import register_write_gate

    register_write_gate(SessionLocal)

# The task manager's live statistics (R1256): counts staged on a session are added when it commits, dropped when it does not.
from src.monitoring import live_stats as _live_stats  # noqa: E402

_live_stats.register(SessionLocal)

# S2.6 (b): record which thread holds each POOLED CONNECTION. Not a duplicate of
# the write gate -- a long-lived READ transaction pins the WAL with the gate free
# the whole time, and that is the thread the gate can never name. Backend-neutral
# (it records checkouts, not writes) and cheap: a dict entry per checkout, dropped
# on checkin, no statement text.
from src.database import pool_watch as _pool_watch  # noqa: E402

_pool_watch.register(engine)

# Row 469: the slow-query timers go on the engine here, before any thread uses it. They used to be attached during the startup
# upkeep, with other threads already running statements on this engine, and SQLAlchemy walks an engine's listeners unlocked: a
# registration then can fail a statement in flight ("deque mutated during iteration"). The boot's own call is now a no-op.
from src.monitoring import slowquery as _slowquery  # noqa: E402

_slowquery.install(engine)


@_record_init_steps
def init_db() -> None:
    """
    Create all tables. Call this ONCE explicitly (app lifespan / installer / tests).

    Imported lazily to avoid a circular import (models imports this module).

    Every step names itself with ``_init_step`` BEFORE it runs, and ``@_record_init_steps`` keeps the
    time of each (``src/database/init_steps.py``, STORE-02): a step you add needs its line, and
    ``tests/test_init_steps.py`` fails when it has none, because the time of an unnamed step is
    charged to the one before it.
    """
    _init_step("import:models")
    from src.database.models import Base  # local import breaks the cycle

    # A country-form migration that began and did not end leaves rows in both forms: nothing boots on such a store
    # (every start path goes through here), and ``store_form()`` refuses the writes of anything already running: its next new
    # connection re-reads the journal (R788, ``_country_form_recheck``), and while it holds one open no run can start.
    _init_step("import:country_form")
    from src.database.country_form import refuse_if_unfinished, stamp_new_store

    _init_step("refuse_if_unfinished")
    refuse_if_unfinished()

    # A file that already holds a corpus keeps the country form it has (src/database/country_form.py); one the
    # app is creating NOW is stamped alpha-3 right after the tables exist, before any row can carry a code.
    _init_step("import:sqlalchemy")
    from sqlalchemy import inspect as _sa_inspect

    # ``app_state`` alone is not a corpus: the settings store can create it before the first boot reaches here.
    _init_step("any:country_form_look")
    _had_tables = any(t != "app_state" for t in _sa_inspect(engine).get_table_names())

    _init_step("create_all")
    Base.metadata.create_all(engine)

    _init_step("stamp_new_store")
    stamp_new_store(engine, had_tables=_had_tables)

    # Ensure the full-text search index (SQLite FTS5). No-op on other backends. The index
    # is maintained incrementally by triggers, so ``ensure_fts`` rebuilds ONLY when needed
    # (fresh table with existing articles, or an interrupted past build) — NOT on every
    # boot, which was the P0.4 unlock-at-scale regression (a corpus-scaled codec rebuild
    # recurring 981 s → 1,645 s at 130 GB). A rebuild is a one-time, honestly-logged event.
    _init_step("import:fts")
    from src.database.fts import ensure_fts

    _init_step("ensure_fts")
    _fts_action = ensure_fts(engine)
    if _fts_action == "rebuilt":
        _LOG.info(
            "FTS index rebuilt from the base table (one-time: fresh table with existing "
            "articles, or a prior incomplete build); steady-state boots skip this."
        )

    # Mark a freshly-created DB at the current migration baseline so future schema
    # changes apply via `alembic upgrade head`. No-op if already alembic-managed.
    _init_step("import:bulk_build")
    from src.analytics.bulk_build import heal_bulk_build

    _init_step("import:migrate")
    from src.database.migrate import stamp_if_unstamped

    _init_step("stamp_if_unstamped")
    stamp_if_unstamped(engine)

    # Hot-path indexes for databases created before they existed (create_all
    # never adds indexes to existing tables; not every install runs alembic).
    _init_step("import:maintenance")
    from src.database.maintenance import (
        ensure_article_analysis_columns,
        ensure_article_detected_language_column,
        ensure_article_feed_entry_date_column,
        ensure_article_fetched_host_column,
        ensure_article_identity_columns,
        ensure_article_ip_columns,
        ensure_article_keyword_indexed_column,
        ensure_article_newsletter_attach_column,
        ensure_article_newsletter_list_id_column,
        ensure_article_quarantine_columns,
        ensure_article_source_revision_column,
        ensure_article_top_keyword_columns,
        ensure_corpus_segment_generation_column,
        ensure_external_source_discovery_columns,
        ensure_feed_backoff_columns,
        ensure_hot_indexes,
        ensure_keyword_counter_columns,
        ensure_keyword_extractor_column,
        ensure_keyword_mention_source_column,
        ensure_law_document_language_columns,
        ensure_law_l0_columns,
        ensure_law_model_columns,
        ensure_law_source_type,
        ensure_law_text_columns,
        ensure_merge_batch_source_digest,
        ensure_merged_rows_row_key_column,
        ensure_qualification_attempt_failing_column,
        ensure_source_catalog_baseline_column,
        ensure_source_counter_columns,
        ensure_source_last_crawled_column,
        ensure_source_qualification_columns,
        ensure_stamp_provenance_columns,
        ensure_supergroup_ring_column,
        ensure_watch_filters_column,
        ensure_wiki_text_columns,
    )

    # Denormalised keyword counters (+ their index, + one-time backfill) BEFORE the
    # generic hot-index pass, since the counters' index depends on the column.
    _init_step("ensure_keyword_counter_columns")
    ensure_keyword_counter_columns(engine)

    # K1/K2 identity seams on articles (self-heal + backfill for pre-existing stores).
    _init_step("ensure_article_identity_columns")
    ensure_article_identity_columns(engine)

    # Source IP provenance columns (self-heal for pre-existing stores; no backfill).
    _init_step("ensure_article_ip_columns")
    ensure_article_ip_columns(engine)

    # Which artifact a merge batch came from (self-heal; NO backfill -- an unknown
    # digest must never match, or a never-done import could be skipped).
    _init_step("ensure_merge_batch_source_digest")
    ensure_merge_batch_source_digest(engine)

    # QUARANTINE columns (S3.2, self-heal for pre-existing stores; no backfill) --
    # BEFORE ensure_hot_indexes, since idx_article_quarantined needs the column to exist.
    _init_step("ensure_article_quarantine_columns")
    ensure_article_quarantine_columns(engine)

    # Secondary/deduced language column (field §2.6; self-heal, populates forward).
    _init_step("ensure_article_detected_language_column")
    ensure_article_detected_language_column(engine)

    # Own-top-keyword precompute columns (rulings 23/38/39; self-heal, no backfill) --
    # BEFORE ensure_hot_indexes, whose idx_article_top_keyword is built over them.
    _init_step("ensure_article_top_keyword_columns")
    ensure_article_top_keyword_columns(engine)

    # The keyword pass's attempt record (PRH-01; self-heal, no backfill) -- what lets
    # the backfill queue rotate past an article that legitimately yields zero terms.
    _init_step("ensure_article_keyword_indexed_column")
    ensure_article_keyword_indexed_column(engine)

    # Denormalised keyword_mentions.source_id (flood/bury card; self-heal, no backfill).
    _init_step("ensure_keyword_mention_source_column")
    ensure_keyword_mention_source_column(engine)

    # The version anchor on articles (S4; self-heal, no backfill) -- which upstream
    # revision an article's stored TEXT came from, for versioned sources.
    _init_step("ensure_article_source_revision_column")
    ensure_article_source_revision_column(engine)

    # The newsletter List-Id on articles (ingest provenance; self-heal, no backfill) --
    # the ruled stable key for a platform sender whose host names no publication.
    _init_step("ensure_article_newsletter_list_id_column")
    ensure_article_newsletter_list_id_column(engine)
    _init_step("ensure_article_newsletter_attach_column")
    ensure_article_newsletter_attach_column(engine)
    # Where a page was fetched from, after its redirects (queue item 61; self-heal, no backfill).
    _init_step("ensure_article_fetched_host_column")
    ensure_article_fetched_host_column(engine)
    # The feed entry's own date, for an article whose page gave none (row 457, R847; self-heal, no backfill).
    _init_step("ensure_article_feed_entry_date_column")
    ensure_article_feed_entry_date_column(engine)
    _init_step("ensure_source_catalog_baseline_column")
    ensure_source_catalog_baseline_column(engine)
    # The names of the criteria that failed on a judging attempt (row 450; self-heal, no backfill).
    _init_step("ensure_qualification_attempt_failing_column")
    ensure_qualification_attempt_failing_column(engine)
    # The stamps' stage version and carry provenance (R824, row 405; self-heal, no backfill): index_article writes both.
    _init_step("ensure_stamp_provenance_columns")
    ensure_stamp_provenance_columns(engine)

    # The read seam over the derived keyword rows (segmented-index step 0, R96): create the
    # view for a database made before it existed, or re-create it if the table's columns
    # moved. AFTER the column self-heals above -- a view naming a column the table does not
    # yet have blocks every ALTER ... RENAME until it is repaired. Boot makes no network call
    # and this reads one sqlite_master row when the view is current.
    _init_step("import:derived_views")
    from src.database.derived_views import ensure_derived_views

    _init_step("ensure_derived_views")
    ensure_derived_views(engine)

    # The two article-list indexes (R128) are left to the ``article-indexes`` start-up step, which shows
    # its progress in the task manager; building them here would be a silent wait inside opening the
    # database, on a big store minutes long (src/database/article_indexes.py).
    _init_step("ensure_hot_indexes")
    ensure_hot_indexes(engine, include_deferred=False)

    # R23 / PR 5: finish a bulk build that a crash interrupted with its indexes dropped.
    #
    # THIS IS NOT COVERED BY ensure_hot_indexes ABOVE, which is why it is a second call
    # rather than an entry in HOT_INDEXES: of the 14 indexes the bulk window may drop,
    # only FOUR are in that map. The other ten exist solely because `create_all` or
    # alembic built them once, and neither adds an index to an EXISTING table -- so a
    # process that died between the DROP and the rebuild would leave them gone for good,
    # turning every query that used them into a full scan, silently. The heal is driven
    # by a durable marker and asks sqlite_master what is actually absent, so it is a
    # no-op (one small read, no DDL) on every boot where nothing was interrupted.
    # R825 (b): the heal no longer BUILDS here. A CREATE INDEX over a corpus-sized table inside the call
    # that opens the database is minutes with nothing on screen; reads stay correct without the dropped
    # indexes (the unique ones and ix_mention_article are never dropped), so this only reads the marker and
    # says what is owed; the re-index drain or the background heal (bulk_build.start_heal, started by the boot
    # sequence's re-index step and after a restore) rebuilds it.
    _init_step("heal_bulk_build")
    heal_bulk_build(engine, inline=False)

    # Per-feed de-churn backoff columns (field log finding F) for databases that
    # already had feed_fetch_state before these columns existed (create_all never
    # ALTERs an existing table; not every install runs alembic).
    _init_step("ensure_feed_backoff_columns")
    ensure_feed_backoff_columns(engine)

    # article_analyses.prompt_text (exact prompt provenance) for stores created
    # before that column existed — same self-heal reason as the feed columns.
    _init_step("ensure_article_analysis_columns")
    ensure_article_analysis_columns(engine)

    # 0.09-cycle columns that shipped WITHOUT a boot self-heal (upgrade audit,
    # release 0.1): keywords.extractor (migration c3d4e5f6a7b8), the wiki
    # living-source columns (b6c7d8e9f0a1 + c9d8e7f6a5b4) and the super-ring
    # member marker (f4a5b6c7d8e9). Without these, a 0.0.8/early-0.09 store
    # opened by 0.1 code raises "no such column" on the first ORM query.
    _init_step("ensure_keyword_extractor_column")
    ensure_keyword_extractor_column(engine)
    _init_step("ensure_watch_filters_column")
    ensure_watch_filters_column(engine)
    _init_step("ensure_corpus_segment_generation_column")
    ensure_corpus_segment_generation_column(engine)
    _init_step("ensure_wiki_text_columns")
    ensure_wiki_text_columns(engine)
    _init_step("ensure_supergroup_ring_column")
    ensure_supergroup_ring_column(engine)

    # Q4a: external_sources.discovered_via provenance (self-heal, no backfill; populates forward
    # as the discovery funnel resolves domains into the registry).
    _init_step("ensure_external_source_discovery_columns")
    ensure_external_source_discovery_columns(engine)

    # Law versioned-text columns (the versioned-sources ruling): materialised latest + per-revision
    # full text (self-heal, no backfill; populates forward as the law tracker stores full text).
    _init_step("ensure_law_text_columns")
    ensure_law_text_columns(engine)

    # S4b: law_documents.language/.country (the Cambodia fix — self-heal, no backfill;
    # populates forward as documents are re-registered/re-synced from the catalog).
    _init_step("ensure_law_document_language_columns")
    ensure_law_document_language_columns(engine)

    # S04-10 S1 (Q917): the adapter's dates + the diff's anchor (self-heal, no backfill;
    # populates forward as the tracker records revisions -- a pre-existing row's NULL
    # diff_basis honestly reads "recorded before the basis was tracked").
    _init_step("ensure_law_l0_columns")
    ensure_law_l0_columns(engine)
    _init_step("ensure_law_model_columns")
    ensure_law_model_columns(engine)
    _init_step("ensure_law_source_type")
    ensure_law_source_type(engine)

    # S6: maintained per-source article counter (self-heal, no backfill; reconcile populates
    # forward + stamps freshness, a NULL count reads live).
    _init_step("ensure_source_counter_columns")
    ensure_source_counter_columns(engine)

    # Qualification lifecycle STAMP columns (0.3 CLOSE GATE ruling): self-heal + the
    # one-time "already scraped -> already qualified" backfill (never starves an
    # install that was already collecting before this column existed).
    _init_step("ensure_source_qualification_columns")
    ensure_source_qualification_columns(engine)

    # C3: crawl-supplement rotation marker (self-heal, no backfill; populates
    # forward as the §8 crawl-by-default rung visits sources).
    _init_step("ensure_source_last_crawled_column")
    ensure_source_last_crawled_column(engine)

    # A source is keyed on (domain, feed) -- row J, S05-10. AFTER every sources column self-heal above (the
    # rebuild carries the columns that exist and needs the rest present) and BEFORE the seeder, which asks
    # whether the store can hold several feeds of one domain. Additive column + backfill, then one
    # cascade-proof table rebuild; a refusal is logged by class and the store keeps one feed per domain.
    _init_step("import:source_identity")
    from src.database.source_identity import ensure_source_composite_key, ensure_source_outlet_id

    _init_step("ensure_source_composite_key")
    ensure_source_composite_key(engine)

    # R177: the integer outlet id on sources (and its three triggers). After the rebuild above, which replays the triggers
    # an old table held. A refusal of the ADD COLUMN itself fails every Source query (the model maps the column, as with any
    # self-healed column); a refusal of the triggers or the heal leaves NULL rows, which a gate reads exactly while any exist
    # (``outlets_unhealed``) until the next boot.
    _init_step("ensure_source_outlet_id")
    ensure_source_outlet_id(engine)

    # R625: the two triggers that mark a day of the per-day keyword counts stale when a mention is deleted or
    # moved, and the counts' state row. Never builds the counts (the visible ``keyword-day-counts`` job does,
    # after the start-up steps); a refusal leaves them incomplete and trending reads live.
    _init_step("import:day_counts")
    from src.analytics.day_counts import ensure_day_counts

    _init_step("ensure_day_counts")
    ensure_day_counts(engine)

    # R71 (b): the natural key of a restored text-keyed row (places, Wikidata items).
    _init_step("ensure_merged_rows_row_key_column")
    ensure_merged_rows_row_key_column(engine)

    # R101: a store written before 0.5.1 still counts quarantined articles in the keyword counters, the rollup and
    # the day counts. The fast half here (an epoch bump, and the counters marked estimated); the recompute is a
    # boot-sequence step, so a large store is never held closed for it (src/analytics/quarantine_transition.py).
    _init_step("import:quarantine_transition")
    from src.analytics.quarantine_transition import prepare_r101_transition

    _init_step("prepare_r101_transition")
    prepare_r101_transition(engine)

    # DB-8: the self-heals above bring an OLD store's schema to head WITHOUT touching the
    # alembic stamp, leaving a "lying stamp" (behind head while the schema is ahead) that
    # breaks the next real migration and the cross-version restore's `alembic upgrade`
    # (re-adding already-present columns -> "duplicate column"). Align the stamp to head,
    # but ONLY when the schema is verified fully at head (a genuinely-behind store keeps its
    # stamp and still migrates). Cheap when already at head; best-effort, never raises.
    _init_step("import:migrate:for_align")
    from src.database.migrate import align_stamp_to_head

    _init_step("align_stamp_to_head")
    _stamp = align_stamp_to_head(engine)
    # THE STAMP ALIGNMENT RUNS ALEMBIC, and env.py drops the derived-row view for any run that
    # is not already at head (SQLite refuses a column drop or table re-create while a view
    # names the column). The ensure further up ran BEFORE this, so on the first boot of an
    # install whose stamp lagged its self-healed schema the view would be gone and every
    # migrated reader would 500 until the next restart. Re-ensure: one sqlite_master read when
    # the view is present, so it costs nothing at steady state.
    _init_step("ensure_derived_views:after_align")
    ensure_derived_views(engine)
    if _stamp.get("data_steps"):
        # Row 1029: a store stamped below the data floor got the migrations no self-heal redoes (revision ids only).
        _LOG.info(
            "alembic: ran the data migrations this store had skipped %s; stamp moved from %s to the data floor.",
            _stamp["data_steps"],
            _stamp.get("from"),
        )
    if _stamp.get("action") == "advanced":
        _LOG.info(
            "alembic stamp aligned to head (%s -> %s) after schema self-heal; the stamp "
            "no longer lags the healed schema.",
            _stamp.get("from"),
            _stamp.get("to"),
        )
    elif _stamp.get("action") in ("schema-behind", "behind-data-floor"):
        _LOG.info(
            "alembic stamp left at %s (%s): kept so a pending migration runs rather than "
            "being stamped forward. detail=%s",
            _stamp.get("from"),
            _stamp.get("action"),
            _stamp.get("diffs") or _stamp.get("floor"),
        )

    # R826 stage 2: the split corpus's segment files, opened in the background. HERE, at the end of every init_db, because
    # every path that opens the store calls it: the boot, the unlock, and each disposal-then-reopen (restore, repair, merge,
    # rebuild). A start that opened them anywhere else would leave an unlocked or restored corpus with none open, which
    # reads as a corpus without segments. Nothing starts when no segment is registered; it never fails the init.
    _init_step("_open_segments")
    _open_segments()


def _open_segments() -> None:
    try:
        from src.database.segment_open import start_in_background

        start_in_background()  # row 1084: the sweeps and the registry read run off the unlock request
    except Exception as exc:  # noqa: BLE001 - a segment that cannot open is "unavailable", never a failed start
        logging.getLogger(__name__).debug("corpus segments not opened (%s)", type(exc).__name__)


def get_session() -> SASession:
    """Return a new session. Caller is responsible for closing it.

    Prefer ``session_scope()`` or the ``get_db`` dependency, which close for you.
    """
    return SessionLocal()


_LOG = logging.getLogger("database.session")


def close_session(session: SASession) -> None:
    """Close a session, swallowing errors (best-effort cleanup).

    The swallow is deliberate (cleanup must never raise), but we log at debug
    so a recurring close failure -- a symptom of a connection leak -- is visible
    when debugging rather than silent (finding BUG-04).
    """
    try:
        session.close()
    except Exception as exc:
        log_failure(_LOG, "close_session: error during session.close()", exc, level=logging.DEBUG)


# "This transaction has written." Tracked on the Session CLASS, so it holds for
# every session in the process — including one bound to an engine the
# single-writer gate was never wired to (a test engine, a read-snapshot engine).
# The gate's own flag is checked too, but relying on it ALONE would make the
# guard blind exactly where the gate is absent. Same listener shape writer.py
# already proves: set on the first flush / ORM bulk DML, cleared when the
# OUTERMOST transaction ends (a savepoint has a parent and must not clear it).
#
# COST, measured rather than waved away (the recorded "an instrument on a hot
# path is a load source" lesson): +6 us per ORM statement, against 57 us for a
# trivial in-memory read -- ~10% there, and a far smaller share of any statement
# that touches the encrypted store. ``do_orm_execute`` is the per-statement one
# and it is the price of seeing bulk DML at all: it leaves no ORM state, so
# ``before_flush`` never fires for it. writer.py already pays this exact shape
# for gated sessions; this one holds for EVERY session in the process, which is
# what makes the guard sound on an engine the gate was never wired to.
_WROTE_FLAG = "_oo_txn_wrote"


def _mark_wrote(session: SASession) -> None:
    session.info[_WROTE_FLAG] = True


@event.listens_for(SASession, "before_flush")
def _wrote_on_flush(session, _flush_context, _instances) -> None:  # pragma: no cover - event
    _mark_wrote(session)


@event.listens_for(SASession, "do_orm_execute")
def _wrote_on_bulk_dml(orm_execute_state) -> None:  # pragma: no cover - event
    if (
        orm_execute_state.is_insert
        or orm_execute_state.is_update
        or orm_execute_state.is_delete
    ):
        _mark_wrote(orm_execute_state.session)


# "What the DRIVER had changed when this transaction began." The three markers above are the SESSION's: they see an ORM flush and an
# ORM-level bulk statement, and nothing that goes round the ORM -- ``session.connection().execute(...)``, a Core statement on that
# connection, the DBAPI cursor. A rollback after one of those discards the write without a sound (measured: both writes lost).
# The driver counts every row INSERT / UPDATE / DELETE changes on its connection (``sqlite3.Connection.total_changes``, the same
# attribute on the SQLCipher driver), so the count at the start of the transaction, read again at the release, says whether anything
# was written in between, whatever path it took. Keyed by the connection (a session bound to two would hold two entries, and the
# release declines it: it can say nothing about the second). ``in_transaction`` would not do: SQLite reports it for an explicit BEGIN
# (a read pin the release exists to give back) exactly as for a write -- ``tests/test_all_diag_read_release.py::
# test_a_pinned_snapshot_is_released_at_the_boundary_so_the_log_can_be_checkpointed`` is the pin a plain flag would redden.
_CHANGES_BASELINE = "_oo_txn_rows_changed"

# "A statement other than a plain read ran on this connection's transaction." The count above does not move for a schema change
# (CREATE / DROP / ALTER / REINDEX) or a PRAGMA that writes the header (``user_version``), and under an explicit BEGIN the rollback
# undoes both. SQLAlchemy shows every statement it sends to ``before_cursor_execute``; ``statement_kind.is_plain_read`` (an
# allowlist: an unknown statement is not a read) says whether it could have changed anything, and the answer is kept on the DBAPI
# connection's ``info`` -- the one place the statement listener (it has the connection, never the session) and the release (it has
# the session, and through it the connection) can both reach. Reset when a root transaction first meets the connection.
_NON_READ_STATEMENT = "_oo_txn_ran_a_non_read"

# The same count, taken one layer down: when the CONNECTION's transaction begins (the Engine ``begin`` event), which is before a Session
# that is later bound to that connection can begin. A Session joined to a connection that already had a transaction open (``Session(bind=
# connection)`` after writes on it) would otherwise record its baseline AFTER those writes, and the release would find "nothing changed"
# and roll them back (reproduced 2026-10-16 by the independent read). The Session's own baseline is the earlier of the two.
_CONNECTION_BEGAN_AT = "_oo_conn_txn_rows_changed"


def _driver_rows_changed(connection: Any) -> int | None:
    """Rows the DBAPI connection under the SQLAlchemy ``connection`` has changed since it was opened; ``None`` when it cannot say.

    Never raises: it runs when a transaction begins, on every session in the process."""
    try:
        count = connection.connection.dbapi_connection.total_changes
    except Exception:  # noqa: BLE001 - a driver that cannot count is "cannot say", and the release then declines
        return None
    return count if type(count) is int else None


@event.listens_for(Engine, "begin")
def _note_connection_transaction_start(conn) -> None:  # pragma: no cover - event
    """A transaction began on ``conn``: remember the driver's count of changed rows and forget the last transaction's statement flag.

    Both live on the DBAPI connection's ``info`` (it outlives the checkout, so the flag is cleared HERE, at every beginning, and never
    carries a schema change an earlier use of the pooled connection made into the next). A savepoint is not a ``begin``, so a nested
    transaction moves neither. Never raises: a count that could not be taken leaves the last one, which is older, and an older baseline
    can only make the release decline."""
    try:
        info = conn.info
        info[_CONNECTION_BEGAN_AT] = _driver_rows_changed(conn)
        info.pop(_NON_READ_STATEMENT, None)
    except Exception:  # noqa: BLE001 - see the docstring: the worst outcome is a declined release
        return


@event.listens_for(SASession, "after_begin")
def _note_rows_changed_at_begin(session, transaction, connection) -> None:  # pragma: no cover - event
    """Take the baseline the first time this ROOT transaction meets ``connection``; a savepoint beginning later must not move it.

    ``after_begin`` fires for a nested transaction too. Measured 2026-10-16: an unseen write, then a savepoint that began and
    ended, and the baseline had moved up to the count with the write in it -- the release then found "nothing changed" and the
    rollback discarded the row. The count is the one the connection's own transaction recorded when it began
    (:func:`_note_connection_transaction_start`) when that is at hand and not newer than the driver's now, so a Session that joins a
    connection with writes already on it does not take them for its starting point."""
    baseline = session.info.setdefault(_CHANGES_BASELINE, {})
    if id(connection) in baseline:
        return
    started = _driver_rows_changed(connection)
    try:
        earlier = connection.info.get(_CONNECTION_BEGAN_AT)
    except Exception:  # noqa: BLE001 - no earlier count to compare with: the count above stands
        earlier = None
    if type(earlier) is int and type(started) is int and earlier <= started:
        started = earlier
    baseline[id(connection)] = started


@event.listens_for(Engine, "before_cursor_execute")
def _note_statement_that_is_not_a_read(conn, cursor, statement, parameters, context, executemany) -> None:  # pragma: no cover - event
    if not _is_plain_read(statement):
        conn.info[_NON_READ_STATEMENT] = True


@event.listens_for(SASession, "after_transaction_end")
def _clear_wrote(session, transaction) -> None:  # pragma: no cover - event
    if transaction.parent is None:
        session.info.pop(_WROTE_FLAG, None)
        session.info.pop(_CHANGES_BASELINE, None)


def release_idle_connection(session: SASession) -> bool:
    """End ``session``'s READ transaction so its pooled connection goes back.

    S1.0. A ``Session`` holds a DBAPI connection only while a transaction is open
    and re-acquires one transparently on its next statement — measured here on
    SQLAlchemy 2.0.52 with this project's own pool settings (fresh 0, a read 1,
    ``rollback()`` 0, the next read 1 again).

    WHAT THIS BUYS, measured rather than assumed. Ending the transaction does NOT
    free a resident connection's page cache: a 64 MiB warm cache stayed at
    112.5 MB RSS across ``rollback()`` + ``malloc_trim`` and fell to 46 MB only on
    ``PRAGMA shrink_memory`` or ``close()``. What it changes is how MANY
    connections exist at once. Before, each collector worker held one from its
    first read until its feed bookkeeping committed — across the feed fetch and
    every article fetch — so 50 workers meant 50 warm connections, 42 of them
    ``max_overflow`` connections this pool CLOSES on return. Releasing between
    statements collapses simultaneous checkouts to the number of statements
    actually running, so those overflow connections are largely never created,
    and any that are hand their cache back when they close. The ``pool_size``
    core stays resident with its cache by design, at every worker count: that
    floor is S1.1's job, not this one's.

    Two further effects, and on the field evidence they are the stronger
    argument: the worker no longer pins a WAL read snapshot across a Tor fetch
    (the "a long-lived reader blocks a checkpoint" note on all three 2026-09-02
    bundles), and the read-then-write window that produces ``SQLITE_BUSY_SNAPSHOT``
    — the fleet's most frequent recorded error — shrinks to the statements
    themselves.

    COST, stated because it is real and unpriced elsewhere: a re-acquire that the
    pool cannot satisfy opens a physical connection, and on the encrypted store
    that re-derives the SQLCipher key (~160-173 ms). Measured at 50 workers, the
    multiplier is dominated by ``pool_size`` — 13.9x at pool 2, 3.9x at pool 6,
    1.0x at pool 8 — which is why S1.1's small tier is shaped for slots rather
    than for the smallest possible floor.

    WHAT THE GUARD CAN AND CANNOT SEE. ``session.new/dirty/deleted`` describe
    pending, UN-FLUSHED unit-of-work state. They are all empty once a caller has
    flushed, while the rows sit unwritten in the open transaction — and
    ``Session.rollback()`` rolls back to the ROOT, so it would discard them and
    would destroy an enclosing ``begin_nested()`` savepoint as well. Three
    further checks close that: an active savepoint, and the single-writer gate's
    own ``session.info`` flag, which ``writer.py`` sets on the first flush or bulk
    DML and clears at the outermost transaction end — i.e. exactly "this
    transaction has written". Bulk ``session.execute(insert()/update()/delete())``
    leaves no ORM state at all and is caught only by that flag.

    A write that goes ROUND the ORM -- ``session.connection().execute(...)``, a
    Core or textual statement on that connection, the DBAPI cursor -- sets none of
    those, and a rollback discards it without a sound (measured 2026-10-06 by the
    deep read of the read-chunking change: both writes lost). The DRIVER knows:
    ``total_changes``, the rows INSERT / UPDATE / DELETE have changed on the
    connection since it was opened, is recorded when the session's transaction
    begins (:func:`_note_rows_changed_at_begin`) and read again here; any
    difference declines, and so does a count that cannot be read, a transaction
    with no recorded start, and a session bound to more than one connection. Why
    not SQLite's ``in_transaction``: it is True for an explicit BEGIN (the recipe
    ``read_snapshot.py`` uses, and what the all-diagnostics build's members leave
    open, the pin this helper is there to give back between members) exactly as it
    is for a write, so it cannot tell the two apart
    (``tests/test_all_diag_read_release.py::test_a_pinned_snapshot_is_released_at_the_boundary_so_the_log_can_be_checkpointed``
    is the test a plain flag reddens).

    The count does not move for a schema change (CREATE / DROP / ALTER) or a
    PRAGMA that writes the header, and under an explicit BEGIN a rollback undoes
    both. :func:`_note_statement_that_is_not_a_read` therefore flags, on the
    connection, any statement SQLAlchemy sent that is not a plain read
    (``statement_kind.is_plain_read``, an allowlist), and the release declines
    when the flag is set. WHAT IT STILL CANNOT SEE: a schema change or header
    PRAGMA sent straight to the DBAPI cursor (``connection.connection.cursor()``),
    which bypasses SQLAlchemy's statement events and moves no row count -- no
    caller in this repository does that on a session's connection.

    Three edges of "the connection the transaction holds". (1) A transaction that has not met a connection yet holds nothing: it is
    declined without asking the session for one, because asking CHECKS ONE OUT (a physical connect, and on the encrypted store a key
    derivation, or a wait on an exhausted pool) only to roll it back. (2) A connection the pool DISCARDED under the transaction (the
    damage observer does it after a read of a damaged page) took everything the transaction ran with it, and the session cannot run
    another statement until it is rolled back, so the rollback is made: declining would leave every later reader of the session
    raising ``PendingRollbackError`` (the all-diagnostics build lost every member after the damaged one). (3) A Session joined to a
    connection that already had a transaction takes the count from the connection's own beginning (:func:`_note_connection_transaction_start`),
    so writes made on it before the Session began are still seen.

    The statement listener costs, measured by the independent read of this change on a plaintext file with trivial ``SELECT``s: about
    1.5 microseconds per statement on an engine that already had listeners (every engine the app builds does), and about 5 on one that
    had none, because registering on the ``Engine`` class turns event dispatch on for every engine in the process (the classifier alone
    is 0.38 for a ``SELECT``, 1.25 for a ``PRAGMA``). The app's main engine runs pysqlite in its legacy mode, where DDL outside a
    transaction a DML opened autocommits, so the flag protects a narrow case there (a DML that matched no row, then DDL or a header
    PRAGMA); under an explicit BEGIN, the ``read_snapshot`` recipe and the tests, it protects every schema change.
    A read-only savepoint that is rolled back (``ROLLBACK TO SAVEPOINT`` is not a plain read) also declines the release for the rest of
    its transaction; nothing is lost.

    So: this releases a session that has READ and not yet written. Anything else
    is declined — slower, never wrong. Returns whether a connection was handed
    back, so a caller can REPORT the effect instead of assuming it. Never raises.
    """
    try:
        # Un-flushed ORM work: a rollback would discard it outright.
        if session.new or session.dirty or session.deleted:
            return False
        # Flushed-but-uncommitted work, and bulk DML that leaves no ORM state.
        # Two independent markers, deliberately: our own (set for EVERY session in
        # the process by the listeners below) and the single-writer gate's, so a
        # session that is gated but somehow missed by ours is still declined.
        if session.info.get(_WROTE_FLAG) or session.info.get(_WRITE_GATE_SESSION_FLAG):
            return False
        # A rollback would roll back to the ROOT, not to the savepoint, taking
        # the caller's enclosing block with it.
        if session.in_nested_transaction():
            return False
        if not session.in_transaction():
            return False
        # No connection recorded for this transaction (it began and has not run a statement): nothing is held, so nothing is given
        # back, and asking the session for its connection would CHECK ONE OUT (a physical connect and a key derivation on the
        # encrypted store, a wait on an exhausted pool) only to roll it back.
        began_at = session.info.get(_CHANGES_BASELINE) or {}
        if not began_at:
            return False
        # The connection the transaction holds is dead (a damaged page invalidated it): what ran on it is gone with it, the session
        # cannot run another statement until it is rolled back, and the rollback below loses nothing. Declining here would leave
        # every later reader of this session raising ``PendingRollbackError``. Otherwise: a write that went round the ORM is a
        # statement that is not a plain read (a schema change or a header PRAGMA move no row count), then the driver's own count of
        # changed rows against the one taken when the transaction began (see ``_CHANGES_BASELINE``). Unreadable, unrecorded or
        # different: declined.
        connection = session.connection()
        if getattr(connection, "invalidated", False) is not True:
            if connection.info.get(_NON_READ_STATEMENT):
                return False
            before = began_at.get(id(connection)) if len(began_at) == 1 else None
            now = _driver_rows_changed(connection)
            if before is None or now is None or now != before:
                return False
        session.rollback()
        return True
    except Exception as exc:  # noqa: BLE001 - releasing early is never worth an error
        log_failure(_LOG, "release_idle_connection: could not end the transaction", exc, level=logging.DEBUG)
        return False


@contextmanager
def session_scope() -> Iterator[SASession]:
    """Transactional scope: commit on success, rollback on error, always close."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
        _release_write_gate(session)


def get_db() -> Iterator[SASession]:
    """FastAPI dependency. Yields a session and guarantees it is closed.

    Usage:
        @app.get("/x")
        def handler(db: Session = Depends(get_db)): ...
    """
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        _release_write_gate(session)


def _release_write_gate(session: SASession) -> None:
    """Safety net: release the single-writer gate if this session still holds it
    after close (the implicit rollback on close has already resolved any open
    write transaction). A no-op when the gate is off or already released by an
    event — never lets the gate leak past a session's lifetime."""
    if not _IS_SQLITE:
        return
    try:
        from src.database.writer import release_if_held

        release_if_held(session)
    except Exception as exc:  # noqa: BLE001 - cleanup must never raise
        log_failure(_LOG, "write-gate safety release failed", exc, level=logging.DEBUG)


def pool_checkouts(eng: Engine | None = None) -> dict[str, Any]:
    """How many connections a thread has checked out of the pool right now, from the pool's own count: ``{"checked_out": n}``, or
    ``{"checked_out": None, "checked_out_why": ...}`` when the pool cannot say (another pool class has no ``checkedout()``; a
    count that fails to read is reported by its exception class, never as 0). Never raises."""
    pool = (eng if eng is not None else engine).pool
    try:
        return {"checked_out": int(pool.checkedout())}  # type: ignore[attr-defined]
    except AttributeError:
        return {"checked_out": None, "checked_out_why": f"{type(pool).__name__} has no checkedout()"}
    except Exception as exc:  # noqa: BLE001 - a count that cannot be read is said so, never turned into zero
        return {"checked_out": None, "checked_out_why": f"the pool's count could not be read ({type(exc).__name__})"}


def _snapshots_out() -> int | None:
    """Row 1525: the read-only snapshot connections open now (an export's, src/database/read_snapshot.py). They are no pool's, so
    the pool's own count misses them while they hold the store open; ``None`` when that cannot be told. Never raises."""
    mod = sys.modules.get("src.database.read_snapshot")
    if mod is None:
        return 0  # never imported: none was ever opened
    try:
        return int(mod.open_snapshots())
    except Exception as exc:  # noqa: BLE001 - a count that cannot be read is said so, never turned into zero
        log_failure(_LOG, "counting the open read snapshots failed", exc, level=logging.DEBUG)
        return None


#: What the reason says when an earlier disposal replaced the pool this one is counting (R202): the count is then not the whole truth.
EARLIER_DISPOSAL = "an earlier disposal replaced the pool"
_LEFT_BEHIND_LOCK = threading.Lock()
#: How many connections EARLIER :func:`dispose_engine` calls left checked out on the pool each replaced (``None`` once one could not count).
#: ``Engine.dispose()`` swaps in a new pool, so a connection checked out at that moment belongs to the old one: it stays open when it is
#: given back (it lands idle in a pool nothing disposes) and no later count sees it.
_LEFT_BEHIND: int | None = 0
#: Row 1009 (found by row 776): the pools earlier :func:`dispose_engine` calls replaced, held weakly (a pool nothing else holds is freed as before). A
#: connection checked out at a disposal is given back to the pool it came from, where it stays idle and OPEN: no later disposal
#: reached it, so on Windows its handle on the library's ``-wal`` refused the next restore's swap until the 300 s wait ran out (the
#: nightly of 2026-12-09: six restore tests after a test that had left one there). Each disposal now also closes what such a pool
#: holds idle; a connection still checked out is never touched, and is closed by the first disposal after it is given back.
_REPLACED_POOLS: weakref.WeakSet[Any] = weakref.WeakSet()
_REPLACED_LOCK = threading.Lock()
#: Held across reading the pool and replacing it, so a pool another disposal swaps in between is never missed. Re-entrant: a close
#: inside the disposal can run a callback that disposes again (row 390's pins, the dispose hooks).
_REPLACED_DISPOSE_LOCK = threading.RLock()


def _close_idle_in_replaced_pools() -> None:
    """Close the idle connections of every pool an earlier disposal replaced (row 1009). Through the pool's own ``dispose``, so every
    close goes where an ordinary disposal's goes (``drive_pin``'s patched close included, R812). Never raises."""
    with _REPLACED_LOCK:
        pools = list(_REPLACED_POOLS)
    for pool in pools:
        try:
            pool.dispose()
        except Exception as exc:  # noqa: BLE001 - a courtesy to the next file step, never a reason for a disposal to fail
            log_failure(_LOG, "closing the idle connections of a replaced pool failed", exc, level=logging.DEBUG)


def close_returned_connections() -> None:
    """Row 1627: after a disposal, close the connections that threads have given back since: they went back to the replaced pool, which
    keeps them open and idle, and with them the file (and, once it is deleted, every one of its blocks). Never raises."""
    _drive_pin.pin_if_gone()  # row 390, as in dispose_engine: before any close
    _close_idle_in_replaced_pools()


def _forget_keyed_reads() -> None:
    try:
        from src.database.connect import forget_keyed_reads

        forget_keyed_reads()
    except Exception as exc:  # noqa: BLE001 - a disposal never fails on bookkeeping; the erase then has less evidence, never more
        logging.getLogger(__name__).debug("keyed-read evidence not cleared (%s)", type(exc).__name__)


def _close_segments() -> None:
    try:
        from src.database.segment_open import FILE_WORK_START_WAIT_S, close_all, wait_started

        # Row 1084: the parts' start runs in its own thread and holds a connection to the shared file while it reads the
        # registry; a disposal lets it end first (bounded), so "the pool holds nothing" is true when this returns.
        wait_started(FILE_WORK_START_WAIT_S)
        close_all()
    except Exception as exc:  # noqa: BLE001 - a disposal never fails on the segments; their read-only connections write nothing on close
        logging.getLogger(__name__).debug("corpus segments not closed (%s)", type(exc).__name__)


def _forget_pmi_totals() -> None:
    """Row 543: drop the kept PMI denominators (src/analytics/pmi_total.py). Never raises: a disposal must not fail on it."""
    try:
        from src.analytics import pmi_total

        pmi_total.forget()
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).debug("the kept PMI denominators could not be dropped")


def dispose_engine() -> dict[str, Any]:
    """Dispose the engine's connection pool (call on app shutdown), and say what the pool held when it did.

    ``Engine.dispose()`` closes the connections that are IN the pool. One a thread still has checked out stays open, and SQLite writes
    the log back into the database and removes it only when the LAST connection on the file closes, so with one straggler the disposal
    leaves the whole log where it was (measured: a 300 MiB log, 100 % left, plain and encrypted). The return value is
    :func:`pool_checkouts` read just BEFORE the disposal, so a caller that wants to say so can; callers that ignore it are unchanged.

    When an EARLIER call (the in-app power button disposes before it signals the process; so do the unlock, restore and repair paths)
    left connections checked out on the pool it replaced, the count of this one would read the new, nearly empty pool and say ``0`` while
    connections are still open: it says ``None`` and :data:`EARLIER_DISPOSAL` instead (26 Oct 2026, measured: ``checked_out`` 1 before the
    first disposal, 0 after, the returned connection idle in the old pool). A call that follows only disposals that held nothing is
    counted as before. A read-only snapshot (an export in progress) is counted too (row 1525)."""
    # Row 390: a connection on a data drive that is not the marked one is pinned BEFORE the disposal, checked out or not: one checked
    # out now goes back to the replaced pool and is freed with it, a close no patched close sees (src/database/drive_pin.py). It never
    # raises.
    _drive_pin.pin_if_gone()
    # Row 585: the idle warm-up gives its connections back first (it may hold the pool's base connections for seconds),
    # bounded and never raising; whatever it gives back after this is closed, never pooled open.
    from src.api.idle_warmup import release_for_disposal

    release_for_disposal()
    _close_segments()  # R826 stage 2: a lock, an erase or a restore never leaves a segment open under the old key
    global _LEFT_BEHIND
    seen = pool_checkouts()
    with _REPLACED_DISPOSE_LOCK:  # two disposals at once must each record the pool THEY replaced (the security reads of row 1009)
        replaced = engine.pool
        engine.dispose()
        with _REPLACED_LOCK:
            _REPLACED_POOLS.add(replaced)
    _close_idle_in_replaced_pools()
    _forget_keyed_reads()  # R819 (1): after a disposal the store at the path may be another file (restore, repair, a swap)
    _forget_pmi_totals()  # row 543: a kept PMI denominator is never reused across a lock, an unlock, a restore or a repair
    n = seen.get("checked_out")
    with _LEFT_BEHIND_LOCK:
        earlier = _LEFT_BEHIND
        _LEFT_BEHIND = None if earlier is None or n is None else earlier + n
    if earlier is None or earlier > 0:
        return {"checked_out": None, "checked_out_why": EARLIER_DISPOSAL}
    if n is None:
        return seen
    # Row 1525: counted after the disposal and apart from the pools it replaces, as a snapshot belongs to none of them
    snapshots = _snapshots_out()
    if snapshots is None:
        return {"checked_out": None, "checked_out_why": "the open read snapshots could not be counted"}
    return {"checked_out": n + snapshots}
