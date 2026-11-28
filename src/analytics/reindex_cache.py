"""A bigger SQLite page cache for the connection a bulk re-index writes through.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY: a re-index whose rows change rewrites ~80 mention rows per article through the mention table's ten or so indexes. On an
encrypted store each index page that is not in SQLite's own cache is read back and DECRYPTED. Measured (SQLCipher, 100,000 articles,
2.9 GB, 1,000 articles re-indexed, older-engine case, warm OS cache, one run each): 64 MiB cache 40.4 s of mention write, 1,024 MiB
12.8 s (3.2x), wall 99 s -> 78 s (1.27x). The commit got slower (11 s -> 21 s, the dirty pages are written together), which is why the
whole gain is 1.27x and not 3.2x. Limits are in /mnt/project-files/reindex-lane/step1-sqlcipher-100k-2026-11-01.md.

WHY NOT THE POOL: the per-connection default is 64 MiB because the pool's worst case is 72 connections (memory_budget, 4.6 GB on a
16 GB machine). The bigger cache therefore applies to the connections the CALLING THREAD checks out for the duration of one
re-index, and is put back when each is returned to the pool. Other threads' checkouts are never touched.

HOW MUCH: 1/16 of RAM, at most 1,024 MiB, and nothing at all below 4 GiB of RAM or when the RAM cannot be measured (an unmeasured
machine keeps today's behaviour). ``OO_REINDEX_CACHE_MB`` overrides (0 switches it off); an unreadable value falls back to the
default and never to "off". A size not above the cache the connection already has is never applied: this only ever grows it.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
from collections.abc import Iterator
from typing import Any

_LOG = logging.getLogger(__name__)

#: Never above this, whatever the RAM (a measured gain at 1,024 MiB; nothing larger was tried).
MAX_CACHE_MB = 1024
#: Below this much RAM nothing is applied.
MIN_RAM_MB = 4096


def reindex_cache_mb() -> int:
    """The cache in MiB a bulk re-index should use; 0 = leave the connection as it is."""
    raw = os.getenv("OO_REINDEX_CACHE_MB", "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass  # a typo must not switch it off; fall through to the default
    from src.config.memory_budget import budget_ram_mb

    ram = budget_ram_mb()[0]  # bounded by a cgroup limit (R302): a cache sized to the host would outgrow a container
    if ram is None or ram < MIN_RAM_MB:
        return 0
    return int(min(MAX_CACHE_MB, ram // 16))


def _pragma(dbapi_conn, sql: str):
    cur = dbapi_conn.cursor()
    try:
        cur.execute(sql)
        return cur.fetchall()
    finally:
        cur.close()


class _PoolHooks:
    """The two pool listeners, registered ONCE, on the ``Pool`` class, when this module is imported, and never removed.

    Row 468: they used to be registered per engine on the first re-index, while other threads were checking connections out of that
    same engine. SQLAlchemy keeps a pool's listeners in a deque and iterates it with no lock, so an ``event.listen`` landing while
    another thread was inside a checkout raised "deque mutated during iteration" IN THAT THREAD: its write (a collector flush, a UI
    save, an import) failed on a listener it had nothing to do with. Removing a listener has the same hazard, so nothing is ever
    removed either. :mod:`src.database.session` imports this module before it builds the app engine, so the registration happens
    before any pool exists to dispatch on it.

    Registering on the class is itself safe only before any pool is live (an instance dispatch walks the class-level deque too), so
    this must stay an import-time step: never call it from a running app, and never ``importlib.reload`` this module (a reload makes
    new function objects, which ``event.contains`` does not recognise, and registers a second pair onto live pools).

    State: which (thread, pool) pairs are inside a block, and which connection RECORDS were grown."""

    def __init__(self) -> None:
        self.lock = threading.RLock()  # a checkin can run inside garbage collection, on a thread that already holds it
        # (thread ident, the pool OBJECT) -> [MiB, nesting depth]. The object, not its id: a pool freed mid-block could hand its id
        # to a later pool, whose connections this thread would then grow. The entry lives only as long as the block.
        self.growers: dict[tuple[int, Any], list[int]] = {}
        self.saved: dict[Any, int] = {}  # connection RECORD -> the cache_size it had (it outlives an invalidated DBAPI object)
        self.warned = False
        from sqlalchemy import event
        from sqlalchemy.pool import Pool

        if not event.contains(Pool, "checkout", _on_checkout):
            event.listen(Pool, "checkout", _on_checkout)
        if not event.contains(Pool, "checkin", _on_checkin):
            event.listen(Pool, "checkin", _on_checkin)
        # A detached connection never comes back through checkin: put its cache back as it leaves the pool, and forget its record.
        if not event.contains(Pool, "detach", _on_checkin):
            event.listen(Pool, "detach", _on_checkin)

    def grow(self, dbapi_conn, record, mb: int) -> None:
        try:
            current = int(_pragma(dbapi_conn, "PRAGMA cache_size")[0][0])
            wanted = -mb * 1024  # negative = KiB
            # Only grow, and only compare like with like: a size set as a positive PAGE count is left alone.
            if current >= 0 or current <= wanted:
                return
            with self.lock:
                self.saved.setdefault(record, current)  # a nested block must not overwrite the true original with the outer's size
            _pragma(dbapi_conn, f"PRAGMA cache_size={wanted}")
        except Exception as exc:  # noqa: BLE001
            with self.lock:
                self.saved.pop(record, None)
            if not self.warned:
                self.warned = True
                _LOG.warning("could not enlarge the re-index page cache: %s", type(exc).__name__)

    def on_checkout(self, dbapi_conn, record, proxy) -> None:
        if not self.growers:  # every checkout of every pool passes here: nothing is being re-indexed, nothing to do
            return
        pool = getattr(proxy, "_pool", None)
        if pool is None:
            return
        entry = self.growers.get((threading.get_ident(), pool))
        if entry is not None:
            self.grow(dbapi_conn, record, entry[0])

    def on_checkin(self, dbapi_conn, record) -> None:
        if not self.saved:
            return
        with self.lock:
            old = self.saved.pop(record, None)
        if old is not None and dbapi_conn is not None:  # None = invalidated: the connection is gone, nothing to restore
            with contextlib.suppress(Exception):
                _pragma(dbapi_conn, f"PRAGMA cache_size={old}")


# Module-level functions, so ``event.contains`` recognises them when ``_PoolHooks`` is built again (a reload is another matter: above).
def _on_checkout(dbapi_conn, record, proxy) -> None:
    _HOOKS.on_checkout(dbapi_conn, record, proxy)


def _on_checkin(dbapi_conn, record) -> None:
    _HOOKS.on_checkin(dbapi_conn, record)


_HOOKS = _PoolHooks()


def _prepare(session, size_mb: int | None):
    """``(mb, pool)`` for a block, or ``(0, None)`` when nothing should be applied. Never raises."""
    try:
        mb = reindex_cache_mb() if size_mb is None else size_mb
        bind = session.get_bind()
        engine = getattr(bind, "engine", bind)  # a session bound to a Connection resolves to that connection's engine
        if mb > 0 and engine.dialect.name == "sqlite":
            return mb, engine.pool
    except Exception:  # noqa: BLE001 - no bind, a test double: nothing to tune
        pass
    return 0, None


@contextlib.contextmanager
def bulk_page_cache(session, size_mb: int | None = None) -> Iterator[int]:
    """Enlarge the page cache of every connection THIS THREAD checks out of ``session``'s engine while the block runs.

    Yields the MiB applied (0 = nothing, the block runs exactly as before). Never raises for a cache problem: a connection that
    refuses the PRAGMA keeps the cache it had, and the failure is logged once.

    WHEN IT PAYS: a connection handed back to the pool is shrunk at once, which drops the cached pages, so a caller that commits (and
    so returns its connection) after every article starts each one cold. :func:`~src.analytics.store.reindex_articles` therefore
    applies this only for ``commit_batch`` above 1 (the restore-merge and the backlog drain both use 200).

    A grown connection is put back as it was when the POOL takes it back, not when the block ends: the block may end (or raise)
    while the session still holds one, and reaching into the session then would check out a connection nobody asked for."""
    hooks = _HOOKS
    entered = False
    key: tuple[int, Any] = (0, None)
    try:
        mb, pool = _prepare(session, size_mb)
        if pool is not None:
            key = (threading.get_ident(), pool)
            with hooks.lock:
                entry = hooks.growers.setdefault(key, [mb, 0])
                entry[0] = max(entry[0], mb)  # a nested block asking for more raises the size for this thread's new checkouts
                entry[1] += 1
                entered = True
            # A session already inside a transaction holds a connection checked out before the block: grow that one now.
            # (Never ask a session with no transaction for a connection: that would check one out for nothing.)
            with contextlib.suppress(Exception):
                if session.in_transaction():
                    fairy = session.connection().connection
                    hooks.grow(fairy.dbapi_connection, fairy._connection_record, mb)
        yield mb
    finally:
        if entered:
            with hooks.lock:
                entry[1] -= 1
                if entry[1] <= 0:
                    hooks.growers.pop(key, None)
