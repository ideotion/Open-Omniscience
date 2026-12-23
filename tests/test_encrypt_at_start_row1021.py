"""Row 1021 (R1062): "Encrypt at next start" with two copies instead of three, only where it is proven that no standard-library
connection of the process has the store open, and with every standard-library open of it refused while sqlcipher3 reads it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from src import sqlite_opens

_REPO = Path(__file__).resolve().parents[1]
_HELPER = _REPO / "tests" / "encrypt_at_start_helper.py"
KEY = "pw-row1021-test"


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
        c.executemany("INSERT INTO t(v) VALUES (?)", [(f"row {i}",) for i in range(rows)])
        c.commit()
        c.close()
    return path


# --- the ledger --------------------------------------------------------------------------------------------------------------


def test_a_file_never_opened_is_proven_closed(ledger, tmp_path):
    assert ledger.proven_closed(tmp_path / "never.db")


def test_an_open_outside_an_own_scope_leaves_the_file_unproven_even_once_closed(ledger, tmp_path):
    p = tmp_path / "a.db"
    c = sqlite3.connect(p)
    c.close()  # a close raises no event: it cannot be known here
    assert not ledger.proven_closed(p)
    assert ledger.proven_closed(tmp_path / "b.db")


def test_an_own_open_closed_in_its_scope_keeps_the_proof(ledger, tmp_path):
    p = tmp_path / "a.db"
    with ledger.own_opens():
        sqlite3.connect(p).close()
    assert ledger.proven_closed(p)


def test_an_own_open_left_open_at_the_end_of_its_scope_is_not_proven(ledger, tmp_path):
    p = tmp_path / "a.db"
    with ledger.own_opens():
        c = sqlite3.connect(p)
    try:
        assert not ledger.proven_closed(p)
    finally:
        c.close()


def test_an_open_on_another_thread_during_an_own_scope_is_not_counted_as_own(ledger, tmp_path):
    p = tmp_path / "a.db"
    with ledger.own_opens():
        t = threading.Thread(target=lambda: sqlite3.connect(p).close())
        t.start()
        t.join()
    assert not ledger.proven_closed(p)


@pytest.mark.parametrize("how", ["uri", "link", "hardlink", "relative"])
def test_every_name_of_the_file_counts(ledger, tmp_path, monkeypatch, how):
    p = _store(tmp_path / "a.db")
    if how == "uri":
        sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True).close()
    elif how == "link":
        if os.name == "nt":
            pytest.skip("symbolic links need a privilege on Windows")
        (tmp_path / "alias.db").symlink_to(p)
        sqlite3.connect(tmp_path / "alias.db").close()
    elif how == "hardlink":
        os.link(p, tmp_path / "second.db")
        sqlite3.connect(tmp_path / "second.db").close()
    else:
        monkeypatch.chdir(tmp_path)
        sqlite3.connect("a.db").close()
    assert not ledger.proven_closed(p)


def test_an_open_whose_target_cannot_be_told_leaves_everything_unproven(ledger, tmp_path):
    ledger._hook("sqlite3.connect", (object(),))
    assert not ledger.proven_closed(tmp_path / "x.db")


def test_a_blind_ledger_proves_nothing(ledger, tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite_opens, "_BLIND", True)
    assert not ledger.proven_closed(tmp_path / "x.db")
    with ledger.refusing(tmp_path / "x.db") as proven:
        assert proven is False


def test_an_in_memory_store_is_not_a_file(ledger, tmp_path):
    sqlite3.connect(":memory:").close()
    assert ledger.proven_closed(tmp_path / "x.db")


def test_a_refused_file_cannot_be_opened_by_any_name_and_others_can(ledger, tmp_path):
    p = _store(tmp_path / "a.db")
    other = tmp_path / "b.db"
    with ledger.refusing(p) as proven:
        assert proven is True
        for name in (str(p), p.resolve().as_uri() + "?mode=ro"):
            with pytest.raises(sqlite_opens.OpenRefused):
                sqlite3.connect(name, uri=name.startswith("file:"))
        os.link(p, tmp_path / "second.db")
        with pytest.raises(sqlite_opens.OpenRefused):
            sqlite3.connect(tmp_path / "second.db")
        sqlite3.connect(other).close()
    sqlite3.connect(p).close()  # the hold ends with the block


# --- the direct export: proof, hold, and a stress test ------------------------------------------------------------------------


def test_the_direct_export_refuses_a_store_that_is_not_proven_and_makes_nothing(ledger, tmp_path):
    from src.database.connect import NotProvenQuiet, reencrypt_direct

    p = _store(tmp_path / "a.db")
    sqlite3.connect(p).close()
    dest = tmp_path / "a.db.enc"
    with pytest.raises(NotProvenQuiet):
        reencrypt_direct(p, dest, KEY)
    assert not dest.exists()


def test_no_standard_library_open_reaches_the_store_while_it_is_exported(ledger, tmp_path, monkeypatch):
    """The stress test R1062 asks for: threads keep opening the store through the standard library, under several names, for
    the whole export; every one of them is refused, none reaches the file, and the encrypted copy holds every row."""
    from src.database import connect as dbc

    p = _store(tmp_path / "a.db", rows=2000)
    os.link(p, tmp_path / "second.db")
    names = [str(p), p.resolve().as_uri() + "?mode=ro", str(tmp_path / "second.db")]
    exporting = threading.Event()
    stop = threading.Event()
    tally = {"refused": 0, "reached": 0}
    lock = threading.Lock()

    real_export = dbc._export

    def _slow_export(conn, alias):
        exporting.set()
        time.sleep(0.6)  # the threads hammer the store meanwhile
        real_export(conn, alias)
        time.sleep(0.2)
        stop.set()  # still inside the hold: every open counted was made while sqlcipher3 had the store open
        for t in threads:
            t.join()

    def _hammer(i):
        exporting.wait(5)
        n = 0
        while not stop.is_set():
            name = names[(i + n) % len(names)]
            n += 1
            try:
                sqlite3.connect(name, uri=name.startswith("file:")).close()
            except sqlite_opens.OpenRefused:
                with lock:
                    tally["refused"] += 1
                continue
            with lock:
                tally["reached"] += 1

    monkeypatch.setattr(dbc, "_export", _slow_export)
    threads = [threading.Thread(target=_hammer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    try:
        dbc.reencrypt_direct(p, tmp_path / "a.db.enc", KEY)
    finally:
        stop.set()
        for t in threads:
            t.join()
    assert tally["refused"] > 20 and tally["reached"] == 0, tally
    enc = dbc.connect(tmp_path / "a.db.enc", key=KEY, check_same_thread=False)
    try:
        assert enc.execute("SELECT count(*) FROM t").fetchone()[0] == 2000
    finally:
        enc.close()


def test_the_room_check_counts_two_copies_at_start_and_three_otherwise(tmp_path, monkeypatch):
    from src.database import encrypt_tool

    p = tmp_path / "a.db"
    p.write_bytes(b"\0" * 1000)
    monkeypatch.setattr(encrypt_tool, "_disk_free", lambda where: 2500)
    assert encrypt_tool.room_refusal("corpus", p, copies=2) is None
    three = encrypt_tool.room_refusal("corpus", p)
    assert three is not None and "three copies" in three
    monkeypatch.setattr(encrypt_tool, "_disk_free", lambda where: 1500)
    two = encrypt_tool.room_refusal("corpus", p, copies=2)
    assert two is not None and "two copies" in two and "at this start" in two


@pytest.mark.parametrize("proven", [True, False])
def test_at_start_a_proven_store_is_read_directly_and_another_takes_three_copies(ledger, tmp_path, monkeypatch, proven):
    from src.database import encrypt_tool

    p = _store(tmp_path / "lane.db")
    if not proven:
        sqlite3.connect(p).close()
    seen = {}

    def _room(name, path, *, copies=3):
        seen["copies"] = copies
        return None

    def _encrypt(path, key, **kw):
        seen["direct"] = kw.get("direct")
        return {"skipped": "file does not exist"}

    monkeypatch.setattr(encrypt_tool, "room_refusal", _room)
    monkeypatch.setattr(encrypt_tool, "encrypt_database", _encrypt)
    encrypt_tool.encrypt_store("lane:wiki", p, KEY, at_start=True)
    assert seen == ({"copies": 2, "direct": True} if proven else {"copies": 3, "direct": False})


def test_at_start_a_library_that_is_not_proven_is_refused_before_anything_is_made(ledger, tmp_path, monkeypatch):
    from src.database import encrypt_tool

    p = _store(tmp_path / "open_omniscience.db")
    sqlite3.connect(p).close()
    before = sorted(x.name for x in tmp_path.iterdir())
    with pytest.raises(encrypt_tool.EncryptToolError) as refused:
        encrypt_tool.encrypt_store("corpus", p, KEY, library=True, at_start=True)
    assert "could not prove" in str(refused.value)
    assert sorted(x.name for x in tmp_path.iterdir()) == before


def test_encrypt_database_reads_directly_when_proven_and_the_result_verifies(ledger, tmp_path):
    from src.database.connect import connect, is_encrypted_file
    from src.database.encrypt_tool import encrypt_database

    p = _store(tmp_path / "store.db", rows=500)
    report = encrypt_database(p, KEY, direct=True, keep_snapshot_on_failure=False)
    assert report["encrypted"] is True and report["read_directly"] is True
    assert is_encrypted_file(p) is True
    c = connect(p, key=KEY, check_same_thread=False)
    try:
        assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 500
    finally:
        c.close()
    assert not list(tmp_path.glob("*.enc-*"))  # no export leftover


# --- the request for the next start ------------------------------------------------------------------------------------------


@pytest.fixture()
def marker_dir(tmp_path, monkeypatch):
    from src.database import encrypt_at_start

    monkeypatch.setattr("src.paths.data_dir", lambda: tmp_path)
    monkeypatch.setattr(encrypt_at_start, "_ASKED", None)
    return tmp_path


def test_the_request_holds_no_secret_and_is_read_once_per_process(marker_dir):
    from src.database import encrypt_at_start

    assert encrypt_at_start.asked() is False  # read at the first look: no request
    encrypt_at_start.request()
    marker = marker_dir / encrypt_at_start.MARKER_NAME
    assert json.loads(marker.read_text(encoding="utf-8")) == {"v": 1}
    if os.name != "nt":
        assert (marker.stat().st_mode & 0o077) == 0
    assert encrypt_at_start.asked() is False  # the session that asked is never locked by it
    assert encrypt_at_start.requested_on_disk() is True
    assert encrypt_at_start.clear() is True and not marker.exists()


@pytest.mark.parametrize("content", ['{"v": 2}', "[1]", "not json", '{"v": 1}' + " " * 400])
def test_only_a_well_formed_small_request_counts(marker_dir, content):
    from src.database import encrypt_at_start

    (marker_dir / encrypt_at_start.MARKER_NAME).write_text(content, encoding="utf-8")
    assert encrypt_at_start.asked() is False


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need a privilege on Windows")
def test_a_request_that_is_a_link_does_not_count(marker_dir, tmp_path):
    from src.database import encrypt_at_start

    real = tmp_path / "elsewhere.json"
    real.write_text('{"v": 1}', encoding="utf-8")
    (marker_dir / encrypt_at_start.MARKER_NAME).symlink_to(real)
    assert encrypt_at_start.asked() is False


def test_the_lock_gate_serves_only_the_two_answers_at_a_start_asked_to_encrypt():
    from src.api.unlock import LOCKED_STATES, allowed_while_locked

    assert "encrypt-at-start" in LOCKED_STATES
    for path in ("/api/system/encrypt-at-start", "/api/system/encrypt-at-start/skip"):
        assert allowed_while_locked(path, "encrypt-at-start")
        assert not allowed_while_locked(path, "locked") and not allowed_while_locked(path, "fresh")
    assert allowed_while_locked("/api/system/lock-state", "encrypt-at-start")
    for path in ("/api/sources", "/api/system/encrypt-db", "/api/system/encrypt-at-next-start"):
        assert not allowed_while_locked(path, "encrypt-at-start")


def test_the_start_page_says_the_library_is_not_encrypted_and_offers_to_start_without():
    html = (_REPO / "src" / "static" / "unlock.html").read_text(encoding="utf-8")
    js = (_REPO / "src" / "static" / "unlock.js").read_text(encoding="utf-8")
    view = html.split('id="view-at-start"', 1)[1].split('id="view-open"', 1)[0]
    assert "NOT encrypted yet" in view and 'id="btn-at-start-skip"' in view and "Start without encrypting" in view
    assert 'type="password"' in view and "unavailable while it encrypts" in view
    assert 's.state === "encrypt-at-start"' in js
    assert '"/api/system/encrypt-at-start/skip", {}, await _actionHeaders()' in js


# --- end to end, each start its own process ----------------------------------------------------------------------------------


def _run(data_dir: Path, phase: str, plaintext: str, passphrase: str = "") -> dict:
    env = dict(os.environ, OO_DATA_DIR=str(data_dir), OO_NO_SCHEDULER="1", OO_DB_PLAINTEXT=plaintext, OO_DB_PASSPHRASE=passphrase,
               PYTHONPATH=str(_REPO))
    proc = subprocess.run([sys.executable, str(_HELPER), phase], capture_output=True, text=True, cwd=str(_REPO), env=env,
                          timeout=240)
    assert proc.returncode == 0, f"helper failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_asked_then_encrypted_at_the_next_start_with_two_copies(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    asked = _run(d, "request", "1")
    assert asked["state"] == "unlocked-plaintext" and asked["offer"]["offered"] is True
    assert asked["offer"]["needed_now"] and asked["offer"]["needed_at_start"] and asked["offer"]["free"]
    assert asked["no_consent"] == 400 and asked["asked"] == 200 and asked["state_after"] == "unlocked-plaintext"
    assert json.loads(asked["marker"]) == {"v": 1}
    done = _run(d, "encrypt", "")
    assert done["state"] == "encrypt-at-start" and done["flag"] is True
    assert done["gated"] == 503 and done["root"] is True
    assert done["no_token"] == 403 and done["mismatch"] == 400
    assert done["done"] == 200, done["detail"]
    assert done["read_directly"] is True and done["file_encrypted"] is True and done["after"] == "unlocked-encrypted"
    assert done["marker_left"] is False and done["sources_status"] == 200 and done["sources"] == asked["sources"]


def test_asked_then_started_without_encrypting(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    _run(d, "request", "1")
    out = _run(d, "skip", "")
    assert out["state"] == "encrypt-at-start" and out["skip"] == 200
    assert out["after"] == "unlocked-plaintext" and out["sources"] == 200
    assert out["file_encrypted"] is False and out["marker_left"] is False


# --- from the reads on 90c119082 ---------------------------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="the descriptor list is the POSIX check (Windows locks are per handle)")
def test_an_attach_which_raises_no_event_is_still_seen_through_the_descriptors(ledger, tmp_path):
    p = _store(tmp_path / "a.db")
    assert ledger.proven_closed(p)
    other = sqlite3.connect(":memory:")
    try:
        other.execute("ATTACH DATABASE ? AS a", (str(p),))
        other.execute("SELECT count(*) FROM a.t").fetchone()
        assert not ledger.proven_closed(p)
        with ledger.refusing(p) as proven:
            assert proven is False
    finally:
        other.close()
    assert ledger.proven_closed(p)


@pytest.mark.parametrize("name,memory", [
    ("file:/x/mode=memory/s.db", False),
    ("file:/x.db?cache=shared&note=mode=memory", False),
    ("file:a?mode=memory", True),
    ("file::memory:", True),
    ("file:/x.db?mode=ro", False),
    ("file:/x.db?mode=memory&mode=ro", False),  # SQLite applies a repeated mode in order: the last one reads the file
    ("file:/x.db?mode=ro&mode=memory", True),
])
def test_only_the_mode_parameter_makes_an_in_memory_store(name, memory):
    from src.paths import sqlite_target

    assert (sqlite_target(name) is None) is memory


def test_the_lock_gate_stays_closed_for_the_whole_run(monkeypatch):
    from src.api import unlock
    from src.database import encrypt_at_start

    monkeypatch.setattr(unlock, "main_db_path", lambda: Path("/nonexistent/open_omniscience.db"))
    with encrypt_at_start.run_window():
        assert unlock.app_lock_state() == "encrypt-at-start"
    assert not encrypt_at_start.running()


def test_start_without_encrypting_is_refused_while_the_encryption_runs(monkeypatch):
    from fastapi import HTTPException

    from src.api import unlock
    from src.database import encrypt_at_start

    monkeypatch.setattr(unlock, "main_db_path", lambda: Path("/nonexistent/open_omniscience.db"))
    finished = []
    monkeypatch.setattr(unlock, "_open_after_the_answer", lambda **_k: finished.append(1))
    with encrypt_at_start.run_window(), pytest.raises(HTTPException) as refused:
        unlock.encrypt_at_start_skip()
    assert refused.value.status_code == 409 and not finished


def test_a_request_left_beside_an_encrypted_library_is_removed_at_boot(marker_dir, monkeypatch):
    from src.database import encrypt_at_start

    encrypt_at_start.request()
    lib = marker_dir / "open_omniscience.db"
    lib.write_bytes(b"\x00" * 4096)
    monkeypatch.setattr("src.database.connect.is_encrypted_file", lambda p: False)
    encrypt_at_start.drop_beside_an_encrypted_library(lib)
    assert encrypt_at_start.requested_on_disk()  # beside a plaintext library it stays
    monkeypatch.setattr("src.database.connect.is_encrypted_file", lambda p: True)
    encrypt_at_start.drop_beside_an_encrypted_library(lib)
    assert not encrypt_at_start.requested_on_disk()


# --- from the reads on 4d0da1a49 ---------------------------------------------------------------------------------------------


def test_a_refusal_before_the_swap_changes_nothing_even_with_a_key_from_the_environment(tmp_path):
    """A key held from OO_DB_PASSPHRASE beside a plaintext library is not "the library was handed over": a refusal for room keeps
    the request, the start page and the plaintext library, and opens nothing."""
    d = tmp_path / "data"
    d.mkdir()
    _run(d, "request", "1")
    out = _run(d, "no_room", "", passphrase="an-unrelated-env-key")
    assert out["state"] == "encrypt-at-start" and out["done"] == 507, out
    assert out["after"] == "encrypt-at-start" and out["marker_left"] is True and out["file_encrypted"] is False
    assert out["sources_status"] == 503


def test_an_open_that_fails_after_the_library_was_encrypted_drops_the_key_and_says_so(monkeypatch):
    from fastapi import HTTPException

    from src.api import unlock
    from src.database import connect

    def _fail(*_a, **_k):
        raise RuntimeError("init_db failed")

    from src import ingest
    from src.api import main as app_main
    from src.api import startup_status

    held, offline = [], []
    monkeypatch.setattr(unlock, "_finish_unlock", _fail)
    monkeypatch.setattr(connect, "set_passphrase", lambda v: held.append(v))
    monkeypatch.setattr(unlock, "_close_serves_of_the_cleared_key", lambda: None)
    monkeypatch.setattr(ingest, "activate_kill_switch", lambda: offline.append(1))
    monkeypatch.setattr(app_main, "_boot_open_state", None)
    said_status = []
    monkeypatch.setattr(startup_status, "set_startup", lambda *a, **k: said_status.append((a, k)))
    with pytest.raises(HTTPException) as said:
        unlock._open_after_the_answer(encrypted=True)
    assert said.value.status_code == 500 and said.value.detail == unlock.AT_START_ENCRYPTED_NOT_OPENED
    assert held == [None]  # the next look is the lock screen, never an app that reads as open
    assert offline == [1] and app_main._boot_open_state is None  # offline; the lock gate (not the opening gate) closes it
    assert said_status[-1][1]["error"] == unlock.AT_START_ENCRYPTED_NOT_OPENED  # a reload is told the same words
    held.clear()
    with pytest.raises(HTTPException) as said:
        unlock._open_after_the_answer(encrypted=False)
    assert said.value.detail == unlock.AT_START_NOT_OPENED and held == []
    assert offline == [1, 1] and app_main._boot_open_state == "failed"  # no lock screen follows: the opening gate stays closed
    # round 6 read A of #2744: after a refusal at the quiet point, the refusal's words come first, then the open's own
    with pytest.raises(HTTPException) as said:
        unlock._open_after_the_answer(encrypted=False, said_first="Refused words.")
    # row 1226: never "opens as usual" and then "could not open" as if the same moment; a reload is told all of it too
    both = f"Refused words. {unlock.AT_START_NOT_OPENED_AFTER_ALL}"
    assert said.value.status_code == 500 and said.value.detail == both
    assert said_status[-1][1]["error"] == both


def test_the_unlock_is_refused_while_a_start_waits_for_its_answer_or_runs(monkeypatch):
    from fastapi import HTTPException

    from src.api import unlock

    monkeypatch.setattr(unlock, "app_lock_state", lambda: "encrypt-at-start")
    with pytest.raises(HTTPException) as refused:
        unlock.unlock(unlock.PassphraseBody(passphrase="whatever-passphrase"))
    assert refused.value.status_code == 409


def test_settings_says_a_request_only_beside_a_plaintext_library(monkeypatch):
    from src.api import unlock
    from src.database import encrypt_at_start

    monkeypatch.setattr(encrypt_at_start, "requested_on_disk", lambda: True)
    monkeypatch.setattr(unlock, "main_db_path", lambda: Path("/nonexistent/open_omniscience.db"))
    monkeypatch.setattr(unlock, "app_lock_state", lambda: "unlocked-encrypted")
    assert unlock._at_start_offer()["requested"] is False


def test_the_close_checkpoint_leaves_a_library_whose_start_answer_is_awaited_alone(monkeypatch, tmp_path):
    from src.database import connect, encrypt_at_start, shutdown_checkpoint

    db = _store(tmp_path / "lib.db")
    monkeypatch.setattr(connect, "locked_state", lambda _p: "unlocked-plaintext")
    monkeypatch.setattr(shutdown_checkpoint, "_on_gone_drive", lambda _p: False)
    from src.database import session

    monkeypatch.setattr(encrypt_at_start, "asked", lambda: True)
    monkeypatch.setattr(session, "DB_FILE", str(db))
    out = shutdown_checkpoint.checkpoint_before_dispose(db)
    assert out["outcome"] == "skipped" and out["why"] == "encrypt-at-start"


def test_the_terminal_panel_says_the_start_waits_for_an_answer():
    from src.tui import panel

    snap = panel.Snapshot(reachable=True, lock_state="encrypt-at-start", locked=True)
    assert panel._lock_key(snap) == "at-start"
    assert panel._lock_text(snap) is not None and "?" not in panel._status_line(snap).split("  ·  ")[0]
    running = panel.Snapshot(reachable=True, lock_state="encrypt-at-start", encrypting=True)
    assert panel._lock_key(running) == "at-start-running"


# --- from the reads on d1783e90b ---------------------------------------------------------------------------------------------


def test_a_failed_verification_leaves_the_store_proven_for_a_retry_at_this_start(ledger, tmp_path, monkeypatch):
    """The app's own closed check of the plaintext store (the counts before the swap) never makes it unproven, so the page's next
    "Encrypt now" is not refused with words that blame another open."""
    from src.database import encrypt_tool
    from src.database.connect import is_encrypted_file

    p = _store(tmp_path / "store.db", rows=50)
    calls = []
    real = encrypt_tool._table_counts

    def _counts(conn):
        calls.append(1)
        got = real(conn)
        return {k: v + (1 if len(calls) == 2 else 0) for k, v in got.items()}  # the encrypted copy reads one row off

    monkeypatch.setattr(encrypt_tool, "_table_counts", _counts)
    with pytest.raises(encrypt_tool.EncryptToolError):
        encrypt_tool.encrypt_database(p, KEY, direct=True, keep_snapshot_on_failure=False)
    assert is_encrypted_file(p) is False
    assert ledger.proven_closed(p)


@pytest.mark.parametrize("name,memory", [
    ("file:/x.db?mode=memory&mod%65=rwc", False),  # SQLite %-decodes the name: the last mode is rwc, the file
    ("file:/x.db?mod%65=memory", True),
])
def test_a_percent_encoded_mode_is_read_as_sqlite_reads_it(name, memory):
    from src.paths import sqlite_target

    assert (sqlite_target(name) is None) is memory


def test_a_request_beside_an_encrypted_library_never_makes_an_opened_app_skip_its_upkeep(monkeypatch, tmp_path):
    from src.database import connect, encrypt_at_start, session

    db = tmp_path / "lib.db"
    db.write_bytes(b"\x00" * 4096)  # not a plaintext SQLite header
    monkeypatch.setattr(encrypt_at_start, "asked", lambda: True)
    monkeypatch.setattr(session, "DB_FILE", str(db))
    monkeypatch.setattr(connect, "is_encrypted_file", lambda _p: True)
    assert encrypt_at_start.waiting() is False


def test_lock_state_says_while_the_encryption_runs(monkeypatch):
    from src.api import unlock
    from src.database import encrypt_at_start

    monkeypatch.setattr(unlock, "main_db_path", lambda: Path("/nonexistent/open_omniscience.db"))
    assert unlock.encrypt_at_start_running() is False
    assert unlock.lock_state()["encrypting"] is False
    with encrypt_at_start.run_window():
        assert unlock.encrypt_at_start_running() is True
        st = unlock.lock_state()
        assert st["state"] == "encrypt-at-start" and st["encrypting"] is True


# --- from the reads on f26c4aa4f ---------------------------------------------------------------------------------------------


def test_the_opening_gate_answers_until_the_answered_open_is_done(monkeypatch):
    """After either answer the lock gate is open before init_db runs; the opening gate (row 1076) answers every request until the
    store is open and airplane mode engaged, as at a boot open."""
    from src.api import main as app_main
    from src.api import unlock

    seen = []
    monkeypatch.setattr(unlock, "_finish_unlock", lambda *a, **k: seen.append(app_main._boot_open_state))
    monkeypatch.setattr(app_main, "_boot_open_state", None)
    unlock._open_after_the_answer(encrypted=False)
    assert seen == ["opening"] and app_main._boot_open_state == "open"


def test_a_cleared_key_is_not_read_as_the_hand_over():
    """The panic wipe's clear moves the key generation too; only a generation moved WITH a key held is the hand-over."""
    import inspect

    from src.api import unlock

    src = inspect.getsource(unlock.encrypt_at_start_now)
    assert "key_generation() != gen_before and get_passphrase() is not None" in src
