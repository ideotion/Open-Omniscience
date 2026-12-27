"""
A read-only WAL snapshot session for heavy exports (field finding C).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Why this exists:
  The heavy keyword-diagnostics export scans ``keyword_mentions`` twice over a
  field-scale corpus — each in-range page a SQLCipher decrypt — and the field log
  measured it running SLOWER on a second run *because it was contending with the live
  scrape* (run1 29.6 s → run2 65.2 s). A read never takes the single-writer gate (WAL
  lets a reader pass a writer), so it does not *block* the collector; but on the shared
  engine it competes for a pooled connection for the whole multi-minute scan and rides
  the same connection lifecycle a WAL checkpoint can churn.

What this gives the export:
  A DEDICATED read-only connection on its OWN ``NullPool`` engine (never a shared-pool
  slot held for minutes), opened through the ONE :func:`src.database.connect.connect`
  factory (so SQLCipher is handled identically), with:

  * ``PRAGMA query_only=ON`` — a hard belt: this connection can NEVER issue a write, so
    the export can never take the write gate or stall a writer, by construction;
  * one held read transaction across the whole streamed response — WAL pins a single
    consistent snapshot for the export's duration (its two big scans agree), and the
    reader is isolated from concurrent commits.

  The engine is ``NullPool`` so each export's connection is opened fresh and CLOSED at
  the end (a re-derived SQLCipher key per export is a negligible cost against a
  multi-second scan) — it never leaves a ``query_only`` connection in the shared pool.

Non-SQLite backends fall back to the main engine (PostgreSQL MVCC gives read isolation).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import Depends
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session as SASession
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from src.database import library_generation as _library_generation
from src.database import pool_watch as _pool_watch
from src.database.session import get_db
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

# One read engine per DB URL (production has exactly one; tests may point at a temp DB).
_engines: dict[str, Engine] = {}
_factories: dict[str, sessionmaker] = {}
#: The open connections of those engines (row 1525), by their pool record.
_OPEN: set[int] = set()
_OPEN_LOCK = threading.RLock()  # re-entrant: a collected connection can close from inside the block


def _build_read_engine(url: str) -> Engine:
    if not url.startswith("sqlite"):
        # Non-SQLite: reuse the main engine (server backends have their own MVCC).
        from src.database.session import engine

        return engine

    db_path = url.removeprefix("sqlite:///")

    def _creator():
        from src.database.connect import connect

        return connect(db_path, check_same_thread=False, timeout=30)

    eng = create_engine(
        url, future=True, creator=_library_generation.guarded_creator(_creator), poolclass=NullPool,
        hide_parameters=True,  # as the corpus engine (src/database/session.py): an error names the statement, never its values
    )
    # This engine's read transaction is held across a WHOLE export, which is exactly the
    # shape that pins the WAL (a snapshot taken at the first read, kept to the last). The
    # pin report (storage guard, hygiene's checkpoint record) lists pooled checkouts, so an
    # engine nobody registered was invisible to it: a pinned WAL during an export read as
    # "nobody is reading". Registering names the export's thread and how long it has held.
    _pool_watch.register(eng, label="read_snapshot")
    # The diagnostics routes read the WHOLE corpus through this engine (the backup reads through raw
    # drivers, which carry no listener: OPEN_QUEUE "(h)"), which is exactly the read most likely to meet a
    # bad page: it must name the damage and not only fail (database/damage.py). It cannot write
    # (query_only), so it adds no false-positive source.
    from src.database import damage as _damage

    _damage.attach(eng, _damage.FILE_CORPUS)
    # An export that holds a read connection across a repair's or a restore's swap fails loudly instead of reading the old file, and a
    # connection is never opened between the removal of the live log names and the replace (``database/library_generation.py``).
    _library_generation.attach(eng)

    @event.listens_for(eng, "connect")
    def _read_pragmas(dbapi_connection, _record) -> None:  # noqa: ANN001
        # Take pysqlite OUT of its legacy implicit-transaction mode so SQLAlchemy fully
        # controls transactions (the documented recipe below). Without this, pysqlite
        # runs SELECTs in autocommit — each read sees the latest commit, so a two-scan
        # export would NOT get one consistent WAL snapshot.
        try:
            dbapi_connection.isolation_level = None
        except Exception:  # noqa: BLE001 - non-pysqlite driver: leave as-is
            pass
        cur = dbapi_connection.cursor()
        try:
            cur.execute("PRAGMA busy_timeout=30000")
            # Hard guarantee: nothing on this connection can write (so it can never
            # take the write gate nor block the collector). Reversible per-connection,
            # and the connection is discarded on close (NullPool) so it never pollutes
            # a shared pool.
            cur.execute("PRAGMA query_only=ON")
        finally:
            cur.close()

    @event.listens_for(eng, "connect")
    def _country_form_recheck(dbapi_connection, _record) -> None:  # noqa: ANN001
        # R788 (row 309): an export or a diagnostics read opens a new connection here, never through the corpus pool,
        # so the same recheck runs on it: the cached form answers only what this file says, and a store a country
        # migration left half done is refused rather than read (``country_form.recheck_on_new_connection``).
        from src.database.country_form import recheck_on_new_connection

        recheck_on_new_connection(dbapi_connection)

    @event.listens_for(eng, "begin")
    def _explicit_begin(conn) -> None:  # noqa: ANN001
        # With the driver in autocommit (above), emit a real BEGIN when SQLAlchemy's
        # transaction starts, so a single DEFERRED read transaction is held across the
        # whole export: the WAL snapshot pins at the first read and every later scan sees
        # the SAME consistent view (the export's two keyword_mentions passes agree, and a
        # racing write can neither corrupt nor stall the scan).
        conn.exec_driver_sql("BEGIN")

    _count_open(eng)
    return eng


def _count_open(eng: Engine) -> None:
    """Row 1525: count this engine's open connections, from the driver's own connect and close, so a wipe that closes the
    app's connections knows of an export that still holds the store (``session.dispose_engine``)."""

    @event.listens_for(eng, "connect")
    def _opened(_dbapi_connection, record) -> None:  # noqa: ANN001
        with _OPEN_LOCK:
            _OPEN.add(id(record))

    @event.listens_for(eng, "close")
    def _closed(_dbapi_connection, record) -> None:  # noqa: ANN001
        with _OPEN_LOCK:
            _OPEN.discard(id(record))

    @event.listens_for(eng, "close_detached")
    def _closed_detached(_dbapi_connection) -> None:  # noqa: ANN001
        # never used here (nothing detaches); without a record the entry stays, which counts too many, never too few
        _LOG.debug("a detached snapshot connection was closed")


def open_snapshots() -> int:
    """How many read-snapshot connections are open now, idle or in use (NullPool keeps none idle)."""
    with _OPEN_LOCK:
        return len(_OPEN)


def holds_snapshot(bind) -> bool:
    """Whether ``bind`` is one of this module's read engines, whose one explicit BEGIN holds a snapshot.

    A reader made of several statements (``database.query.windowed_group_counts``) hands its connection back
    between pieces on an ordinary session, and must NOT on one of these: ending the transaction would give
    the next piece, and everything the caller reads after, a newer snapshot than the one the export is
    reading. ``False`` for any other bind, and for every bind before the first snapshot session exists.
    (Off SQLite the read engine IS the main engine, so there it answers ``True`` for every session: the
    release is declined, slower and never wrong.)"""
    return any(bind is eng for eng in list(_engines.values()))


def _factory(url: str | None = None) -> sessionmaker:
    if url is None:
        from src.database.session import DATABASE_URL

        url = DATABASE_URL
    if url not in _factories:
        _engines[url] = _build_read_engine(url)
        _factories[url] = sessionmaker(
            bind=_engines[url], autocommit=False, autoflush=False, future=True
        )
    return _factories[url]


@contextmanager
def read_snapshot_session(url: str | None = None) -> Iterator[SASession]:
    """A read-only, ``query_only`` session holding one WAL snapshot; always closed.

    ``url`` overrides the corpus DB (tests point at a temp file); default = the live
    corpus (:data:`src.database.session.DATABASE_URL`).
    """
    session = _factory(url)()
    try:
        yield session
    finally:
        session.close()


def read_only_db(db: SASession = Depends(get_db)) -> Iterator[SASession]:
    """FastAPI dependency: a read-only WAL-snapshot session for a pure-read handler.

    It COMPOSES ``get_db`` so it transparently inherits any test dependency override
    (a test that overrides ``get_db`` with its own engine is served that engine, so the
    read-snapshot never breaks such tests). Only when it sees the real production engine
    does it swap to the dedicated ``query_only`` NullPool read engine — freeing the shared
    pool connection immediately and running the export on an isolated WAL snapshot. The
    session (and its snapshot) lives until FastAPI closes the dependency AFTER the streamed
    response is fully sent.
    """
    from src.database.session import engine as main_engine

    bind = db.get_bind()
    if bind is not main_engine or getattr(bind.dialect, "name", "") != "sqlite":
        # A test override, or a non-SQLite backend: use the injected session as-is.
        yield db
        return

    # Production: release the shared-pool connection we won't use, and run the export on
    # a dedicated read-only snapshot connection instead.
    db.close()
    session = _factory()()
    try:
        yield session
    finally:
        session.close()


def dispose_read_engines() -> None:
    """Dispose all read engines (app shutdown / test teardown)."""
    for eng in _engines.values():
        try:
            eng.dispose()
        except Exception as exc:  # noqa: BLE001 - cleanup must never raise
            log_failure(_LOG, "read engine dispose failed", exc, level=logging.DEBUG)
    _engines.clear()
    _factories.clear()
