"""Row 1005, PROOF ONLY: a pending custody store whose write-ahead log another connection holds, finished at the next unlock.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The unlock upkeep (``at_rest_state.finish_pending``) encrypts every store still pending once the key is held. For a store
other than the library, ``encrypt_tool._export_and_swap`` removes the store's ``-wal`` and ``-shm`` with a plain
``os.unlink`` and no wait for a lock, and re-raises the refusal. On Windows a file another handle holds cannot be
removed, so the question the row asks is what happens there when a connection holds the custody log's ``-wal`` at that
moment. This file builds that state on real files (no injected fault):

* the custody log was left pending by an encrypt that failed on it (the R742 shape);
* the log is in WAL mode (a log created before the custody code stopped switching to WAL keeps that mode in its header);
* ANOTHER connection has a saved entry in the log and stays open across the unlock, so the ``-wal`` file exists and is held.

What a pass means: the store is encrypted at that unlock, with the held connection's entry in it. On POSIX a held file
can be unlinked, so it passes. Where it fails, the test says what was seen. It changes no product code: the fix, if one
is needed, is key handling and goes to the coordinator first.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

import src.api.unlock as unlock_mod
from src.database import at_rest_state, encrypt_tool
from src.database.connect import connect, is_encrypted_file
from src.database.writer import write_gate
from src.versioned.lanes import all_lanes

_REAL_ENCRYPT = encrypt_tool.encrypt_database
_KEY = "a-long-enough-passphrase-for-row-1005-Qm4"


def _sqlite(path: Path, value: str = "saved") -> None:
    c = sqlite3.connect(str(path))
    c.execute("CREATE TABLE notes(x TEXT)")
    c.execute("INSERT INTO notes VALUES (?)", (value,))
    c.commit()
    c.close()


@pytest.fixture(autouse=True)
def _clean_gate():
    write_gate._reset_for_tests()
    yield
    write_gate._reset_for_tests()


@pytest.fixture()
def stores(tmp_path, monkeypatch):
    """Every at-rest store in the clear, as tests/test_encrypt_partial_r742.py builds them."""
    main = tmp_path / "corpus.db"
    _sqlite(main)
    _sqlite(tmp_path / "custody_log.db")
    for spec in all_lanes():
        _sqlite(tmp_path / spec.filename)
    monkeypatch.setattr(unlock_mod, "main_db_path", lambda: main)
    monkeypatch.setattr("src.paths.data_dir", lambda: tmp_path)

    @contextmanager
    def window(_enc_tmp):  # the library's swap window needs a live engine; not what is tested here
        yield

    monkeypatch.setattr(encrypt_tool, "_library_window", window)
    monkeypatch.setattr(encrypt_tool, "dispose_lane_engines", lambda: None)
    return main


def _leave_custody_pending(monkeypatch) -> None:
    def run(path, key, *, library=False, **kw):
        if Path(path).name == "custody_log.db":
            raise OSError(28, "No space left on device")
        return _REAL_ENCRYPT(path, key, library=library, **kw)

    monkeypatch.setattr(encrypt_tool, "encrypt_database", run)
    with pytest.raises(encrypt_tool.EncryptPartial):
        encrypt_tool.encrypt_all(_KEY)
    monkeypatch.setattr(encrypt_tool, "encrypt_database", _REAL_ENCRYPT)


def _hold_the_log_in_wal(custody: Path) -> sqlite3.Connection:
    """Another connection: the log switched to WAL, one entry saved, auto-checkpoint off so the ``-wal`` keeps it, left open."""
    holder = sqlite3.connect(str(custody), check_same_thread=False)
    assert holder.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
    holder.execute("PRAGMA wal_autocheckpoint=0")
    holder.execute("INSERT INTO notes VALUES ('held')")
    holder.commit()
    return holder


def test_the_state_is_built_as_the_row_describes(stores, monkeypatch):
    """The precondition, on every OS: custody pending, in WAL mode, its ``-wal`` present with the held entry in it."""
    _leave_custody_pending(monkeypatch)
    custody = stores.parent / "custody_log.db"
    holder = _hold_the_log_in_wal(custody)
    try:
        assert at_rest_state.status(stores)["pending"] == ["custody"]
        wal = custody.with_name(custody.name + "-wal")
        assert wal.is_file() and wal.stat().st_size > 0
    finally:
        holder.close()


@pytest.mark.xfail(
    os.name == "nt",
    strict=True,
    reason="row 1005: on Windows the unlock upkeep cannot remove a -wal another connection holds, so the custody store stays pending",
)
def test_a_pending_custody_log_whose_wal_another_connection_holds_is_finished_at_the_unlock(stores, monkeypatch, caplog):
    _leave_custody_pending(monkeypatch)
    custody = stores.parent / "custody_log.db"
    holder = _hold_the_log_in_wal(custody)
    try:
        out = at_rest_state.finish_pending(_KEY, stores)
        seen = {
            "out": out,
            "custody_encrypted": is_encrypted_file(custody),
            "wal_left": custody.with_name(custody.name + "-wal").exists(),
            "log": [r.getMessage() for r in caplog.records if "custody" in r.getMessage()],
        }
        assert out == {"finished": ["custody"], "still_pending": []}, seen
        assert is_encrypted_file(custody) is True, seen
    finally:
        holder.close()
    c = connect(custody, key=_KEY, check_same_thread=False)
    try:
        assert sorted(r[0] for r in c.execute("SELECT x FROM notes")) == ["held", "saved"]
    finally:
        c.close()
    assert at_rest_state.status(stores)["complete"] is True
