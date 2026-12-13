"""Row 1009 (found by row 776): a connection checked out when the pool is disposed is given back to the pool that disposal replaced, idle and open. On
Windows its handle on the library's -wal refused the next restore's swap (the nightly of 2026-12-09: six restore tests waited 300 s
each and failed after an earlier test had left one there). Every disposal now closes what a replaced pool holds idle.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
import sqlite3

import pytest
from sqlalchemy import text


def _closed(dbapi) -> bool:
    try:
        dbapi.execute("select 1")
    except sqlite3.ProgrammingError:
        return True
    except Exception as exc:  # noqa: BLE001 - sqlcipher3 raises its own ProgrammingError
        return "closed" in str(exc).lower()
    return False


def _checked_out_across_a_disposal():
    """A connection checked out of the app's pool while :func:`dispose_engine` runs, given back after it: the dbapi connection."""
    from src.database import session

    session.init_db()
    conn = session.engine.connect()
    conn.execute(text("select 1"))
    dbapi = conn.connection.dbapi_connection
    session.dispose_engine()
    conn.close()  # given back to the pool the disposal replaced
    return dbapi


def test_a_connection_given_back_after_a_disposal_is_closed_by_the_next_one():
    from src.database import session

    dbapi = _checked_out_across_a_disposal()
    assert not _closed(dbapi), "given back idle to the replaced pool: still open (the state the swap met)"
    session.dispose_engine()
    assert _closed(dbapi)


def test_a_connection_still_checked_out_is_never_closed_by_a_disposal():
    from src.database import session

    session.init_db()
    first = session.engine.connect()
    first.execute(text("select 1"))
    session.dispose_engine()
    try:
        session.dispose_engine()  # the replaced pool is disposed again while the connection is still out
        assert first.execute(text("select 1")).scalar() == 1
    finally:
        first.close()
    session.dispose_engine()


@pytest.mark.skipif(os.name != "nt", reason="the refusal is Windows': elsewhere a file another connection holds can be unlinked")
def test_the_swap_removes_the_library_logs_after_a_connection_was_given_back_to_a_replaced_pool(tmp_path, monkeypatch):
    """The nightly's shape, on Windows: the swap's first disposal closes the given-back connection, so the -wal can be removed."""
    from pathlib import Path

    import src.backup.merge as merge_mod
    from src.database import session

    _checked_out_across_a_disposal()
    target = Path(session.DB_FILE)
    session.dispose_engine()  # what swap_in_corpus does first
    merge_mod._clear_stale_side_files(target, wait_s=15.0)  # raised PermissionError (WinError 32) after the wait before the fix
    assert not Path(str(target) + "-wal").exists()
