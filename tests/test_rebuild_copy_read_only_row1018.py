"""Row 1018 (R1014): the rebuild's copy reads a plaintext source read-only.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``connect.copy_at_current_settings`` (the storage rebuild in Settings, R702) copied a plaintext library or lane through
sqlcipher3 opened read-write, while the app's own connections on that store use the standard library's SQLite. Two SQLite
libraries in one process do not see each other's POSIX locks, so the copy's close could checkpoint and remove a ``-wal`` an app
connection still had open, and that connection's next saves went to the removed file. A read-only open never does that, and
still reads every committed page, the ones only in the ``-wal`` included.
"""

from __future__ import annotations

import inspect
import sqlite3
from pathlib import Path

import pytest

from src.database import connect as connect_mod
from src.database.connect import ExportSourceUnreadable, copy_at_current_settings


def _app_connection(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), check_same_thread=False)
    assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE notes(x TEXT)")
    conn.execute("INSERT INTO notes VALUES ('in the log only')")
    conn.commit()
    return conn


def _rows(path: Path) -> list[str]:
    conn = sqlite3.connect(str(path))
    try:
        return [r[0] for r in conn.execute("SELECT x FROM notes ORDER BY rowid")]
    finally:
        conn.close()


def test_a_committed_row_only_in_the_wal_arrives_in_the_copy(tmp_path):
    src = tmp_path / "wiki.db"
    app = _app_connection(src)
    try:
        assert Path(str(src) + "-wal").stat().st_size > 0
        copy_at_current_settings(src, tmp_path / "copy.db")
        assert _rows(tmp_path / "copy.db") == ["in the log only"]
    finally:
        app.close()


def test_the_app_connections_later_saves_survive_the_copys_close(tmp_path):
    src = tmp_path / "wiki.db"
    app = _app_connection(src)
    wal = Path(str(src) + "-wal")
    try:
        before = wal.stat().st_ino
        copy_at_current_settings(src, tmp_path / "copy.db")
        assert wal.exists() and wal.stat().st_ino == before  # the copy's close left the app's log where it was
        app.execute("INSERT INTO notes VALUES ('saved after the copy')")
        app.commit()
        assert _rows(src) == ["in the log only", "saved after the copy"]
    finally:
        app.close()
    assert _rows(src) == ["in the log only", "saved after the copy"]


def test_a_source_that_cannot_be_copied_is_refused_and_never_opened_by_sqlcipher3(tmp_path, monkeypatch):
    """Row 1020 (R1015) supersedes the read-only open: the source is read by the standard library's backup only."""
    from sqlcipher3 import dbapi2 as sqc

    src = tmp_path / "wiki.db"
    sqlite3.connect(str(src)).execute("CREATE TABLE notes(x TEXT)").connection.commit()
    opened: list[str] = []
    real = sqc.connect

    def _spy(target, *a, **k):
        opened.append(str(target))
        return real(target, *a, **k)

    def _refuse(*_a, **_k):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(sqc, "connect", _spy)
    monkeypatch.setattr(connect_mod, "_backup_plain", _refuse)
    with pytest.raises(ExportSourceUnreadable) as refused:
        copy_at_current_settings(src, tmp_path / "copy.db")
    assert opened == []
    assert str(refused.value) == "wiki.db could not be read for the copy, so it was not copied and stays as it is"
    assert refused.value.__cause__ is None and refused.value.__suppress_context__
    assert sorted(p.name for p in tmp_path.iterdir()) == ["wiki.db"]  # no copy, no private folder


def test_the_copy_reads_a_plaintext_source_through_a_private_copy_only():
    body = inspect.getsource(connect_mod._copy_into)
    assert "private_plain_copy(src_p, for_rebuild=True, should_stop=should_stop)" in body
    assert "sqc.connect(str(copy), check_same_thread=False)" in body
    assert "sqc.connect(str(src_p)" not in body and "_read_only_target(src_p)" not in body
