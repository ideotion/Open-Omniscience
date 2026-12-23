"""Row 1021 (R1062 as amended 2026-12-19, coordinator): the library's quiet point at a start asked to encrypt.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

From the reads of #2744: a leftover ``-wal`` (a crash) is folded into the library by the app's own standard-library connection,
under the store's exclusive SQLite lock, and checked, before anything is made; a connection of ANOTHER process (which the
in-process proof cannot see) refuses through that lock; a write by another process after the export refuses before the swap; a
rollback journal beside it is refused, never replayed here; a damaged library is refused. Each refusal leaves the library
plaintext, readable, with the same rows.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from src import sqlite_opens

KEY = "pw-row1021-quiet-test"
_REPO = Path(__file__).resolve().parents[1]


@pytest.fixture()
def ledger(monkeypatch):
    """The open ledger as a fresh process has it (the test process imported sqlite3 before ``src``, which makes it blind)."""
    assert sqlite_opens._INSTALLED, "the hook is installed at the first import of src"
    monkeypatch.setattr(sqlite_opens, "_BLIND", False)
    monkeypatch.setattr(sqlite_opens, "_MAYBE_OPEN", set())
    monkeypatch.setattr(sqlite_opens, "_REFUSED", {})
    return sqlite_opens


def _store(path: Path, rows: int = 200) -> Path:
    with sqlite_opens.own_opens():
        c = sqlite3.connect(path)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
        c.execute("CREATE INDEX t_v ON t(v)")
        c.executemany("INSERT INTO t(v) VALUES (?)", [(f"row {i}",) for i in range(rows)])
        c.commit()
        c.close()
    return path


_CRASH_WRITER = """
import os, sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("PRAGMA wal_autocheckpoint=0")
c.executemany("INSERT INTO t(v) VALUES (?)", [("crash %d" % i,) for i in range(int(sys.argv[2]))])
c.commit()
os._exit(0)  # no close: the committed rows stay in the -wal, as after a crash
"""

_HOLDER = """
import sqlite3, sys, time
c = sqlite3.connect(sys.argv[1])
c.execute("SELECT count(*) FROM t").fetchone()
print("held", flush=True)
sys.stdin.readline()
c.close()
"""

_WRITER = """
import sqlite3, sys
c = sqlite3.connect(sys.argv[1], timeout=10)
c.execute("INSERT INTO t(v) VALUES ('written by another program')")
c.commit()
c.close()
"""


def _python(code: str, *args: str, **kw):
    return subprocess.run([sys.executable, "-c", code, *args], check=True, capture_output=True, text=True, timeout=60, **kw)


def _digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _plain_rows(p: Path) -> int:
    with sqlite_opens.own_opens():
        c = sqlite3.connect(p)
        try:
            return c.execute("SELECT count(*) FROM t").fetchone()[0]
        finally:
            c.close()


def _encrypt_library(p: Path) -> dict:
    from src.database import encrypt_tool

    return encrypt_tool.encrypt_database(p, KEY, library=True, direct=True, keep_snapshot_on_failure=False)


def _no_leftovers(folder: Path) -> None:
    assert not list(folder.glob("*.enc-*")) and not list(folder.glob("pre-encrypt-*"))


def test_a_crash_leftover_wal_is_folded_first_and_its_rows_are_encrypted(ledger, tmp_path, monkeypatch):
    from src.database import encrypt_tool
    from src.database.connect import connect, is_encrypted_file

    monkeypatch.setattr(encrypt_tool, "_library_window", lambda _enc: __import__("contextlib").nullcontext())
    p = _store(tmp_path / "open_omniscience.db")
    _python(_CRASH_WRITER, str(p), "300")
    assert os.stat(str(p) + "-wal").st_size > 0, "the crash left committed rows in the -wal"
    report = _encrypt_library(p)
    assert report["encrypted"] is True and report["read_directly"] is True
    assert is_encrypted_file(p) is True
    c = connect(p, key=KEY, check_same_thread=False)
    try:
        assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 500  # the 300 rows of the -wal are in the encrypted library
    finally:
        c.close()


def test_another_process_holding_the_library_refuses_and_changes_nothing(ledger, tmp_path):
    from src.database import encrypt_tool
    from src.database.connect import is_encrypted_file

    p = _store(tmp_path / "open_omniscience.db")
    before = _digest(p)
    holder = subprocess.Popen([sys.executable, "-c", _HOLDER, str(p)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(encrypt_tool.AtStartRefused) as refused:
            _encrypt_library(p)
    finally:
        holder.communicate("\n", timeout=30)
    assert str(refused.value) == encrypt_tool.AT_START_OTHER_PROGRAM
    assert is_encrypted_file(p) is False and _digest(p) == before and _plain_rows(p) == 200
    _no_leftovers(tmp_path)


def test_the_export_refuses_a_store_another_process_holds(ledger, tmp_path):
    """The export's own lock (a store other than the library, or another process that connects after the fold)."""
    from src.database.connect import NotExclusive, reencrypt_direct

    p = _store(tmp_path / "lane.db")
    holder = subprocess.Popen([sys.executable, "-c", _HOLDER, str(p)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(NotExclusive):
            reencrypt_direct(p, tmp_path / "lane.db.enc", KEY)
    finally:
        holder.communicate("\n", timeout=30)
    assert not (tmp_path / "lane.db.enc").exists()


_TRY_WRITER = """
import sqlite3, sys
c = sqlite3.connect(sys.argv[1], timeout=0.5)
try:
    c.execute("INSERT INTO t(v) VALUES ('written by another program')")
    c.commit()
    print("written")
except sqlite3.OperationalError as exc:
    print("refused", exc.sqlite_errorname)
c.close()
"""


def test_another_program_cannot_write_between_the_export_and_the_swap(ledger, tmp_path, monkeypatch):
    """Row 1224 (closes R1105's coarse-timestamp limit): the export's exclusive lock is kept until the swap, so another program that
    tries to write to the library after the export is written is shut out (busy), the swap goes ahead, and nothing it might have
    written is lost in the plaintext file the swap retires. Checked on POSIX, where the lock is held through the swap."""
    import contextlib

    from src.database import connect as connect_mod
    from src.database import encrypt_tool
    from src.database.connect import is_encrypted_file

    if os.name == "nt":
        pytest.skip("on Windows the lock is let go of just before the replace (row 1224's stated limit)")
    monkeypatch.setattr(encrypt_tool, "_library_window", lambda _enc: contextlib.nullcontext())
    p = _store(tmp_path / "open_omniscience.db")
    real = connect_mod.held_direct_export
    tried = []

    @contextlib.contextmanager
    def _then_another_program_tries(src, dest, key):
        with real(src, dest, key) as held:
            tried.append(_python(_TRY_WRITER, str(src)).stdout.strip())  # the export is written; the lock is still held
            yield held

    monkeypatch.setattr(encrypt_tool, "held_direct_export", _then_another_program_tries)
    report = _encrypt_library(p)
    assert tried == ["refused SQLITE_BUSY"]
    assert report["encrypted"] is True and report["read_directly"] is True and is_encrypted_file(p) is True
    from src.database.connect import connect as app_connect

    enc = app_connect(p, key=KEY, check_same_thread=False)
    try:
        assert enc.execute("SELECT count(*) FROM t").fetchone()[0] == 200
    finally:
        enc.close()
    assert not list(tmp_path.glob("*.enc-*"))


def test_an_attach_by_a_connection_of_this_process_refuses_before_the_swap(ledger, tmp_path, monkeypatch):
    """Row 1224: while the export's connection is held, a descriptor of this process on the library other than its own (an ATTACH,
    which the hosting does not refuse) refuses before the swap; the library stays plaintext with every row."""
    import contextlib

    from src.database import connect as connect_mod
    from src.database import encrypt_tool
    from src.database.connect import is_encrypted_file

    if sqlite_opens.descriptors_on(set()) is None:
        pytest.skip("no descriptor list on this system (Windows)")
    monkeypatch.setattr(encrypt_tool, "_library_window", lambda _enc: contextlib.nullcontext())
    p = _store(tmp_path / "open_omniscience.db")
    real = connect_mod.held_direct_export
    extra = []

    @contextlib.contextmanager
    def _then_a_second_descriptor(src, dest, key):
        with real(src, dest, key) as held:
            extra.append(os.open(src, os.O_RDONLY))  # stands for an ATTACH: a descriptor on the store that is not the export's
            yield held

    monkeypatch.setattr(encrypt_tool, "held_direct_export", _then_a_second_descriptor)
    try:
        with pytest.raises(encrypt_tool.EncryptToolError):
            _encrypt_library(p)
    finally:
        for fd in extra:
            os.close(fd)
    assert is_encrypted_file(p) is False and _plain_rows(p) == 200
    _no_leftovers(tmp_path)


def test_an_attach_made_before_the_export_lists_its_own_descriptors_refuses(ledger, tmp_path, monkeypatch):
    """Reads A and S1 of #2775: a standard-library ATTACH of the library made between the proof and the moment the export lists its
    own descriptors would otherwise pass as one of them. A second descriptor on one file is another connection: refused, the
    library stays plaintext with every row."""
    import sqlite3

    from src.database import encrypt_tool
    from src.database.connect import is_encrypted_file

    if sqlite_opens.descriptors_on(set()) is None:
        pytest.skip("no descriptor list on this system (Windows)")
    p = _store(tmp_path / "open_omniscience.db")
    real = sqlite_opens.descriptors_on
    other = []

    def _attach_first(ids):
        if not other:
            c = sqlite3.connect(":memory:")
            c.execute("ATTACH DATABASE ? AS lib", (str(p),))
            c.execute("SELECT COUNT(*) FROM lib.t").fetchone()
            other.append(c)
        return real(ids)

    monkeypatch.setattr(sqlite_opens, "descriptors_on", _attach_first)
    try:
        with pytest.raises(encrypt_tool.EncryptToolError) as said:
            _encrypt_library(p)
    finally:
        for c in other:
            c.close()
    assert other, "the ATTACH was made"
    assert str(said.value) == encrypt_tool.said_not_proven_quiet(p.name), "refused by this check, not by a later look"
    assert is_encrypted_file(p) is False and _plain_rows(p) == 200
    _no_leftovers(tmp_path)


def test_a_log_left_in_the_gap_is_kept_and_the_export_refused(ledger, tmp_path, monkeypatch):
    """Coordinator 2026-12-19 13:14Z (R1062 as amended, the stated limit): another program commits into the -wal and stops between
    the export's first look and its lock. The export is refused; sqlcipher3's close folds that log into the still-plaintext
    library (SQLite's own recovery): every row is kept, the library stays plaintext, no snapshot and no .enc copy are left."""
    from src.database import connect as connect_mod
    from src.database import encrypt_tool
    from src.database.connect import is_encrypted_file

    monkeypatch.setattr(encrypt_tool, "_library_window", lambda _enc: __import__("contextlib").nullcontext())
    p = _store(tmp_path / "open_omniscience.db", rows=500)
    real = connect_mod._wal_has_frames
    calls = []

    def _a_writer_stops_in_the_gap(path):
        if not calls:
            calls.append(real(path))  # the first look sees the log the fold emptied
            _python(_CRASH_WRITER, str(p), "77")  # then a program commits 77 rows into it and stops without closing
            return calls[0]
        calls.append(real(path))
        return calls[-1]

    monkeypatch.setattr(connect_mod, "_wal_has_frames", _a_writer_stops_in_the_gap)
    with pytest.raises(encrypt_tool.AtStartRefused) as refused:
        _encrypt_library(p)
    assert str(refused.value) == encrypt_tool.AT_START_OTHER_PROGRAM
    assert calls == [False, True]  # refused by the look under the lock, not by a later check
    wal = Path(str(p) + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0  # sqlcipher3's close folded the log (read before any standard-library open)
    assert is_encrypted_file(p) is False and _plain_rows(p) == 577
    _no_leftovers(tmp_path)


def test_a_rollback_journal_beside_the_library_is_refused_and_never_replayed(ledger, tmp_path):
    from src.database import encrypt_tool
    from src.database.connect import is_encrypted_file

    p = _store(tmp_path / "open_omniscience.db")
    journal = Path(str(p) + "-journal")
    journal.write_bytes(b"not replayed here")
    before = _digest(p)
    with pytest.raises(encrypt_tool.AtStartRefused) as refused:
        _encrypt_library(p)
    assert str(refused.value) == encrypt_tool.AT_START_JOURNAL
    assert is_encrypted_file(p) is False and _digest(p) == before and journal.read_bytes() == b"not replayed here"
    _no_leftovers(tmp_path)


def test_a_damaged_library_is_refused(ledger, tmp_path):
    from src.database import encrypt_tool
    from src.database.connect import is_encrypted_file

    p = _store(tmp_path / "open_omniscience.db", rows=3000)
    with sqlite_opens.own_opens():
        c = sqlite3.connect(p)
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        page = c.execute("PRAGMA page_size").fetchone()[0]
        pages = c.execute("PRAGMA page_count").fetchone()[0]
        c.close()
    with open(p, "r+b") as f:  # the type byte of an interior page of the index: no longer a b-tree page
        f.seek((pages - 2) * page)
        f.write(b"\xee")
    with pytest.raises(encrypt_tool.AtStartRefused) as refused:
        _encrypt_library(p)
    assert str(refused.value) == encrypt_tool.AT_START_INTEGRITY
    assert is_encrypted_file(p) is False
    _no_leftovers(tmp_path)


def test_every_refusal_is_a_key_in_every_language():
    from src.database import encrypt_tool

    words = [*sorted(encrypt_tool.AT_START_REFUSALS), encrypt_tool.AT_START_REQUEST_REMOVED, encrypt_tool.AT_START_REQUEST_LEFT]
    assert len(encrypt_tool.AT_START_REFUSALS) == 5
    for f in sorted((_REPO / "src" / "static" / "locales").glob("*.json")):
        if f.name == "en-plurals.json":
            continue
        d = json.loads(f.read_text(encoding="utf-8"))
        for w in words:
            assert d.get(w), (f.name, w[:60])


def test_a_refusal_at_the_quiet_point_removes_the_request_and_opens_the_library_unencrypted(tmp_path):
    """End to end: the answer meets a library another process holds; the request is removed, the app opens unencrypted, and the
    page is told why (409, the fixed words)."""
    from src.database import encrypt_tool

    d = tmp_path / "data"
    d.mkdir()
    env = dict(os.environ, OO_DATA_DIR=str(d), OO_NO_SCHEDULER="1", PYTHONPATH=str(_REPO))
    helper = _REPO / "tests" / "encrypt_at_start_helper.py"

    def _run(phase: str, plaintext: str) -> dict:
        proc = subprocess.run([sys.executable, str(helper), phase], capture_output=True, text=True, cwd=str(_REPO),
                              env=dict(env, OO_DB_PLAINTEXT=plaintext, OO_DB_PASSPHRASE=""), timeout=240)
        assert proc.returncode == 0, f"helper failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}"
        return json.loads(proc.stdout.strip().splitlines()[-1])

    _run("request", "1")
    out = _run("refused_held", "")
    assert out["state"] == "encrypt-at-start"
    assert out["done"] == 409
    assert out["detail"] == f"{encrypt_tool.AT_START_OTHER_PROGRAM} {encrypt_tool.AT_START_REQUEST_REMOVED}"
    assert out["after"] == "unlocked-plaintext" and out["sources_status"] == 200
    assert out["file_encrypted"] is False and out["marker_left"] is False


def test_a_refusal_whose_request_cannot_be_removed_still_opens_and_says_the_next_start_asks_again(tmp_path):
    """Round 2 (three readers): the request's removal fails. The app still opens unencrypted (never served without its unlock
    steps), the words say the next start asks again (never "removed"), and the request stays on disk."""
    from src.database import encrypt_tool

    d = tmp_path / "data"
    d.mkdir()
    env = dict(os.environ, OO_DATA_DIR=str(d), OO_NO_SCHEDULER="1", PYTHONPATH=str(_REPO))
    helper = _REPO / "tests" / "encrypt_at_start_helper.py"

    def _run(phase: str, plaintext: str) -> dict:
        proc = subprocess.run([sys.executable, str(helper), phase], capture_output=True, text=True, cwd=str(_REPO),
                              env=dict(env, OO_DB_PLAINTEXT=plaintext, OO_DB_PASSPHRASE=""), timeout=240)
        assert proc.returncode == 0, f"helper failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}"
        return json.loads(proc.stdout.strip().splitlines()[-1])

    _run("request", "1")
    out = _run("refused_held_kept", "")
    assert out["state"] == "encrypt-at-start"
    assert out["done"] == 409
    assert out["detail"] == f"{encrypt_tool.AT_START_OTHER_PROGRAM} {encrypt_tool.AT_START_REQUEST_LEFT}"
    assert out["after"] == "unlocked-plaintext" and out["sources_status"] == 200
    assert out["file_encrypted"] is False and out["marker_left"] is True


def test_a_marker_temp_left_by_a_kill_is_the_apps_own():
    """Round 6 reads of #2744: a kill between the temp's creation and its rename leaves ``.encrypt-at-next-start.<x>.tmp``; the
    data folder's scope still reads it as the app's (an erase takes it), and the marker's lock sidecar too."""
    from src.safety.data_scope import is_app_owned

    assert is_app_owned(".encrypt-at-next-start.ab12cd.tmp")
    assert is_app_owned("encrypt-at-next-start.json") and is_app_owned("encrypt-at-next-start.json.lock")
