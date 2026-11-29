"""The PMI denominator, read once and reused until something could have changed it (row 543, R877).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``associations()`` divides by the number of distinct articles in the mention table (stand-ins, quarantined and
queued-for-screening articles left out). Counting them scans the whole table on every call: 3.0 s at 87M mention rows on
two cores (row 534's measurement), on every keyword hover and every mind-map open, in and out of the re-index window.

The SAME query is still the only source of the number; its answer is kept in memory and handed back only while nothing it
reads can have changed. A reuse needs every one of these to be unchanged since the answer was read:

* the write gate's count of ENDED holds (``writer.write_gate.holds_ended``). Every write the gate serialises (each ORM flush,
  bulk DML, each ``write_lock`` block) commits or rolls back before its hold ends, so a write the counting statement did not see
  ends a hold after the number was read, and moves it;
* the count of commits by connections that ran a write statement (this module's engine listeners, which read a statement
  as the write gate does): each is counted at the engine's ``commit`` and once more at that connection's next statement or
  when it goes back to the pool. This covers a write through the engine that never took the gate (start-up maintenance,
  ``engine.begin()``, a Core connection committing several times);
* the library generation (``library_generation.current()``): a restore, repair or encrypt-in-place swap of the file;
* the size, modification time and inode of the database file and of its ``-wal``, read with ``os.stat``: a commit by ANY
  connection, this process's or another program's (a script run beside the app), writes one of the two;
* this module's own era, moved by :func:`forget` (``session.dispose_engine``: every lock, unlock, restore and repair), so an
  answer is never reused across a lock and an unlock, or onto another file.

Each counter is read BEFORE the counting statement starts, and the answer is filed under those values. A write the statement saw
or did not see moves a counter afterwards, either way, so the worst a race can do is make the next caller count again.

It is never reused, and never kept:

* when the gate is off (``OO_WRITE_GATE=0``), since then no hold marks the end of a write;
* on a thread that holds the gate (its own uncommitted rows would be counted, or missed);
* when the connection is already inside a transaction (an explicit BEGIN, or a DML still open). There, the statement would
  read a snapshot older than the counters;
* on any database that is not SQLite;
* for a different engine than the one that produced it (compared by identity, never by ``id()``).

One case none of the in-process keys covers: a count run on a connection whose EARLIER statement is still being stepped
(a result not yet read to its end) runs inside that statement's older read snapshot. No caller does this today (they read
the count on a fresh statement). The file marks are the net under the other keys: they see a write by another program or by a raw driver connection that
bypasses the app's engine. Their one blind spot is two commits by another program inside one tick of the filesystem's
clock that leave the ``-wal`` the same size (a log restarted from its start); the next commit of anyone moves them again.
"""

from __future__ import annotations

import threading
import weakref
from dataclasses import dataclass
from typing import Any

from sqlalchemy import event, func
from sqlalchemy.engine import Engine
from sqlalchemy.pool import Pool

_LOCK = threading.Lock()
#: Writes noticed on a pooled connection, counted when the connection goes back to the pool.
_WROTE = "oo_pmi_total_wrote"
#: Set by the engine's ``commit`` on a connection that wrote; counted again at its next statement or check-in.
_COMMITTED = "oo_pmi_total_committed"
_checkins_after_write = 0
_era = 0
_CACHE: dict[tuple[Any, Any], _Entry] = {}
#: Distinct windows kept at once (corpus-wide plus a few date windows); the oldest goes first.
_MAX_ENTRIES = 8


@dataclass(frozen=True)
class _Entry:
    stamp: tuple[Any, ...]
    bind: weakref.ReferenceType
    value: int


def _bump() -> None:
    global _checkins_after_write
    with _LOCK:
        _checkins_after_write += 1


def _note_write(conn, cursor, statement, parameters, context, executemany) -> None:  # pragma: no cover - event
    """``before_cursor_execute``: mark the pooled connection when it runs a write statement, with the write gate's own
    reading of a statement (its first word after whitespace and comments, or a ``WITH`` that carries a write). A connection
    that committed a write since its last statement counts once more here, so a connection held across several commits
    moves the count at its next statement, not only when it is given back. Never raises."""
    try:
        info = conn.info
        if info.pop(_COMMITTED, False):
            _bump()
        if info.get(_WROTE) or not isinstance(statement, str):
            return
        from src.database.writer import (
            _SQL_FIRST_WORD,
            _SQL_LEADING,
            _SQL_WRITE_ANYWHERE,
            _SQL_WRITES,
        )

        head = _SQL_LEADING.match(statement)
        word = _SQL_FIRST_WORD.match(statement, head.end() if head else 0)
        first = word.group(0).upper() if word else ""
        if first in _SQL_WRITES or (first == "WITH" and _SQL_WRITE_ANYWHERE.search(statement) is not None):
            info[_WROTE] = True
    except Exception:  # noqa: BLE001 - an event on every statement must never fail it
        return


def _on_commit(conn) -> None:  # pragma: no cover - event
    """The engine's ``commit``, BEFORE the driver commits: counted now, and once more at the connection's next statement or
    when it is given back (whichever comes first), since a reader may have read the count during the commit itself."""
    try:
        if conn.info.get(_WROTE):
            _bump()
            conn.info[_COMMITTED] = True
    except Exception:  # noqa: BLE001
        return


def _on_checkin(dbapi_connection, connection_record) -> None:  # pragma: no cover - event
    """A connection that wrote is given back: its commit (or rollback) is over, so the count moves."""
    try:
        if connection_record is None:
            return
        info = connection_record.info
        wrote = info.pop(_WROTE, False)
        committed = info.pop(_COMMITTED, False)
        if wrote or committed:
            _bump()
    except Exception:  # noqa: BLE001
        return


# The three listeners go on the Engine and Pool CLASSES here, at import, never from a function at runtime (rows 468/469:
# SQLAlchemy walks its listener deques unlocked, so a registration while another thread dispatches fails that thread).
# src.database.session imports this module before it builds any engine, as it does src.analytics.reindex_cache.
event.listen(Engine, "before_cursor_execute", _note_write)
event.listen(Engine, "commit", _on_commit)
event.listen(Pool, "checkin", _on_checkin)


def forget() -> None:
    """Drop every kept answer and move the era: nothing read before this call is reused after it."""
    global _era
    with _LOCK:
        _era += 1
        _CACHE.clear()


def _file_marks(engine: Any) -> tuple[Any, ...] | None:
    """(size, mtime in ns, inode) of the database file and of its ``-wal``, read now: a commit by ANY connection, this
    process's or another program's, writes one of the two and moves the mark. ``("memory",)`` for an in-memory database,
    which no other connection can write; None (keep nothing) when the file cannot be read."""
    import os

    path = getattr(engine.url, "database", None)
    if not path or path == ":memory:" or str(path).startswith("file::memory:"):
        return ("memory",)
    marks: list[Any] = []
    for name in (str(path), str(path) + "-wal"):
        try:
            st = os.stat(name)
        except FileNotFoundError:
            marks.append(None)
            continue
        except OSError:
            return None
        marks.append((st.st_size, st.st_mtime_ns, st.st_ino))
    return tuple(marks)


def _stamp(engine: Any) -> tuple[Any, ...] | None:
    from src.database import library_generation
    from src.database.writer import write_gate

    files = _file_marks(engine)
    if files is None:
        return None
    with _LOCK:
        return (write_gate.holds_ended(), _checkins_after_write, library_generation.current(), _era, files)


def _reusable_here(session) -> Any:
    """The engine to file the answer under, or None when this call must neither reuse nor keep one."""
    from src.database.writer import gate_enabled, write_gate

    if not gate_enabled() or write_gate.held_by_current_thread():
        return None
    try:
        bind = session.get_bind()
        engine = getattr(bind, "engine", bind)
        if engine.dialect.name != "sqlite":
            return None
        dbapi = session.connection().connection.dbapi_connection
        if dbapi is None or getattr(dbapi, "in_transaction", True):
            return None
        return engine
    except Exception:  # noqa: BLE001 - when in doubt, count
        return None


def _key(start: Any, end: Any) -> tuple[Any, Any]:
    return (None if not start else str(start), None if not end else str(end))


def corpus_article_total(session, start=None, end=None) -> int:
    """Distinct articles with at least one mention in the window, stand-ins, quarantined and queued articles left out: the
    query ``associations()`` and the layered graph have always run, reused while nothing it reads can have changed."""
    from src.analytics.quarantine_scope import not_counted
    from src.analytics.queries import _window_filter
    from src.database.derived_views import KeywordMentionRead
    from src.database.stand_in import not_a_stand_in_article_id

    engine = _reusable_here(session)
    key = _key(start, end)
    stamp = _stamp(engine) if engine is not None else None
    if stamp is not None:
        with _LOCK:
            hit = _CACHE.get(key)
        if hit is not None and hit.stamp == stamp and hit.bind() is engine:
            return hit.value
    value = int(
        _window_filter(
            session.query(func.count(func.distinct(KeywordMentionRead.article_id))).filter(
                not_a_stand_in_article_id(KeywordMentionRead.article_id),
                not_counted(KeywordMentionRead.article_id),  # R831
            ),
            start,
            end,
        ).scalar()
        or 0
    )
    if engine is not None and stamp is not None:
        with _LOCK:
            if stamp[3] == _era:  # a forget() during the count: keep nothing
                _CACHE.pop(key, None)
                _CACHE[key] = _Entry(stamp, weakref.ref(engine), value)
                while len(_CACHE) > _MAX_ENTRIES:
                    _CACHE.pop(next(iter(_CACHE)))
    return value
