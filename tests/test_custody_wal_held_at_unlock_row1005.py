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

Proven on Windows 12-14 (run 49227713434: the log stayed pending). R1010 (the fix, ruled by the coordinator): the removal
of a held side file is tried again for a bounded time while the gates are held; a holder that lets go within it no longer
leaves the log pending, and one that does not leaves it pending, its plaintext untouched, read as not encrypted from the
file itself, and tried again at the next unlock.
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


def _read_plain(custody: Path) -> list[str]:
    c = sqlite3.connect(str(custody))
    try:
        return sorted(r[0] for r in c.execute("SELECT x FROM notes"))
    finally:
        c.close()


def _read_keyed(custody: Path) -> list[str]:
    c = connect(custody, key=_KEY, check_same_thread=False)
    try:
        return sorted(r[0] for r in c.execute("SELECT x FROM notes"))
    finally:
        c.close()


def test_a_pending_custody_log_whose_wal_is_held_for_a_moment_is_finished_at_the_unlock(stores, monkeypatch):
    """R1010: the removal of the held ``-wal`` is tried again for a bounded time; a holder that lets go within it does not
    leave the store pending (on Windows the first try is refused; on POSIX it is not)."""
    import threading

    _leave_custody_pending(monkeypatch)
    custody = stores.parent / "custody_log.db"
    holder = _hold_the_log_in_wal(custody)
    timer = threading.Timer(0.6, holder.close)
    timer.start()
    try:
        out = at_rest_state.finish_pending(_KEY, stores)
    finally:
        timer.join()
        holder.close()
    assert out == {"finished": ["custody"], "still_pending": []}
    assert is_encrypted_file(custody) is True
    assert _read_keyed(custody) == ["held", "saved"]
    assert at_rest_state.status(stores)["complete"] is True


def test_a_custody_log_whose_wal_stays_held_is_left_pending_untouched_and_never_called_encrypted(stores, monkeypatch, caplog):
    """R1010: on Windows a holder that never lets go leaves the log pending after the bounded tries: its plaintext keeps
    every entry, the status reads it from the file as not encrypted, and the next unlock tries again. Nothing logged names
    the passphrase. (POSIX can remove a held file, so there the log is finished, as before.)"""
    _leave_custody_pending(monkeypatch)
    custody = stores.parent / "custody_log.db"
    holder = _hold_the_log_in_wal(custody)
    try:
        out = at_rest_state.finish_pending(_KEY, stores)
        st = at_rest_state.status(stores)
        if os.name == "nt":
            assert out == {"finished": [], "still_pending": ["custody"]}
            assert is_encrypted_file(custody) is False and st["pending"] == ["custody"] and st["complete"] is False
            assert _read_plain(custody) == ["held", "saved"]  # the pending plaintext is never deleted or overwritten
        else:
            assert out == {"finished": ["custody"], "still_pending": []}
    finally:
        holder.close()
    assert not any(_KEY in r.getMessage() for r in caplog.records)
    out = at_rest_state.finish_pending(_KEY, stores)  # the next unlock, the holder gone
    assert is_encrypted_file(custody) is True and _read_keyed(custody) == ["held", "saved"]
    assert at_rest_state.status(stores)["complete"] is True


# --- the bounded retry itself, on every OS ----------------------------------------------------------------------------


class _Held(PermissionError):
    winerror = 32


def test_a_held_side_file_is_tried_again_a_bounded_number_of_times(tmp_path, monkeypatch):
    from tests.os_scope import scope_os

    side = tmp_path / "custody_log.db-wal"
    side.write_bytes(b"x")
    real = os.unlink
    calls = {"n": 0}

    def _refuse_twice(path, *a, **k):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise _Held(13, "held")
        return real(path, *a, **k)

    scope_os(monkeypatch, encrypt_tool, unlink=_refuse_twice)
    slept: list[float] = []
    encrypt_tool._unlink_side_file(side, retry=True, sleep=slept.append)
    assert not side.exists() and calls["n"] == 3 and slept == [encrypt_tool.SIDE_FILE_PAUSE_S] * 2


def test_a_side_file_still_held_after_the_last_try_is_refused_as_the_system_said(tmp_path, monkeypatch):
    from tests.os_scope import scope_os

    side = tmp_path / "custody_log.db-wal"
    side.write_bytes(b"x")
    calls = {"n": 0}

    def _always_held(path, *a, **k):
        calls["n"] += 1
        raise _Held(13, "held")

    scope_os(monkeypatch, encrypt_tool, unlink=_always_held)
    with pytest.raises(_Held):
        encrypt_tool._unlink_side_file(side, retry=True, sleep=lambda _s: None)
    assert calls["n"] == encrypt_tool.SIDE_FILE_TRIES and side.exists()
    assert encrypt_tool.SIDE_FILE_TRIES * encrypt_tool.SIDE_FILE_PAUSE_S <= 5  # bounded: the gates are held meanwhile


@pytest.mark.parametrize("retry, error", [(False, _Held(13, "held")), (True, PermissionError(13, "denied"))])
def test_the_library_or_another_refusal_is_not_tried_again(tmp_path, monkeypatch, retry, error):
    from tests.os_scope import scope_os

    side = tmp_path / "corpus.db-wal"
    side.write_bytes(b"x")
    calls = {"n": 0}

    def _refuse(path, *a, **k):
        calls["n"] += 1
        raise error

    scope_os(monkeypatch, encrypt_tool, unlink=_refuse)
    with pytest.raises(PermissionError):
        encrypt_tool._unlink_side_file(side, retry=retry, sleep=lambda _s: pytest.fail("no pause"))
    assert calls["n"] == 1


def test_the_swap_retries_only_beside_a_store_other_than_the_library():
    import inspect

    src = inspect.getsource(encrypt_tool._export_and_swap)
    assert "_unlink_side_file(stale, retry=not library, look=None if library else log_unchanged)" in src and "os.unlink(stale)" not in src


def test_a_side_file_that_vanishes_after_a_held_refusal_counts_as_gone_and_asks_for_a_recount(tmp_path, monkeypatch):
    """The holder closes between two tries: SQLite checkpoints and removes the -wal itself, so the next try finds no file."""
    from tests.os_scope import scope_os

    side = tmp_path / "custody_log.db-wal"
    side.write_bytes(b"x")
    real = os.unlink
    calls = {"n": 0}

    def _held_then_closed(path, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            real(path)  # the holder's close removes it ...
            raise _Held(13, "held")  # ... after this try was refused
        return real(path, *a, **k)

    scope_os(monkeypatch, encrypt_tool, unlink=_held_then_closed)
    assert encrypt_tool._unlink_side_file(side, retry=True, sleep=lambda _s: None) is True
    assert calls["n"] == 2 and not side.exists()


def test_the_library_still_refuses_a_side_file_that_vanished(tmp_path):
    with pytest.raises(FileNotFoundError):
        encrypt_tool._unlink_side_file(tmp_path / "corpus.db-wal", retry=False, sleep=lambda _s: pytest.fail("no pause"))


def test_a_removed_side_file_is_not_called_vanished(tmp_path):
    side = tmp_path / "custody_log.db-shm"
    side.write_bytes(b"x")
    assert encrypt_tool._unlink_side_file(side, retry=True, sleep=lambda _s: pytest.fail("no pause")) is False
    assert not side.exists()


def _wal_store(path: Path):
    """A plaintext store in WAL mode with two rows, and a second connection left open on it: its -wal exists and is held."""
    # The app's own SQLite library for both: two libraries in one process do not see each other's POSIX locks (on Windows the
    # proof above holds with either, the locks there belong to the handle).
    conn = connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY, text TEXT)")
    conn.executemany("INSERT INTO entries (text) VALUES (?)", [("held",), ("saved",)])
    conn.commit()
    holder = connect(path, check_same_thread=False)
    holder.execute("SELECT COUNT(*) FROM entries").fetchone()
    conn.close()
    assert Path(str(path) + "-wal").exists()
    return holder


def _rows(path: Path) -> list[str]:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        return [r[0] for r in conn.execute("SELECT text FROM entries ORDER BY id")]
    finally:
        conn.close()


def _closes_on_the_first_try(monkeypatch, holder, write=None):
    """The holder lets go just as the first removal of the -wal is refused (Windows shape, built on every OS): before it
    closes it may write; its close checkpoints into the plaintext file and removes the -wal itself."""
    from tests.os_scope import scope_os

    real = os.unlink
    state = {"first": True}

    def _unlink(path, *a, **k):
        if state["first"] and str(path).endswith("-wal"):
            state["first"] = False
            if write:
                holder.execute(write)
                holder.commit()
            holder.close()
            raise _Held(13, "held")
        return real(path, *a, **k)

    scope_os(monkeypatch, encrypt_tool, unlink=_unlink)
    monkeypatch.setattr(encrypt_tool, "SIDE_FILE_PAUSE_S", 0.0)


def test_a_holder_that_closes_without_writing_lets_the_store_be_encrypted(tmp_path, monkeypatch):
    p = tmp_path / "custody_log.db"
    holder = _wal_store(p)
    _closes_on_the_first_try(monkeypatch, holder)
    swapped, _retired = encrypt_tool._export_and_swap(p, _KEY, "t1005", False, [])
    assert swapped and is_encrypted_file(p)


@pytest.mark.parametrize(
    "write",
    [
        "UPDATE entries SET text = 'edited' WHERE id = 1",  # the count stays the same
        "DELETE FROM entries WHERE id = 1",
        "INSERT INTO entries (text) VALUES ('late')",
    ],
)
def test_a_holder_that_writes_as_it_closes_leaves_the_store_pending_with_its_write(tmp_path, monkeypatch, write):
    p = tmp_path / "custody_log.db"
    holder = _wal_store(p)
    _closes_on_the_first_try(monkeypatch, holder, write)
    with pytest.raises(encrypt_tool.EncryptToolError, match="tried again at the next unlock"):
        encrypt_tool._export_and_swap(p, _KEY, "t1005", False, [])
    assert not is_encrypted_file(p)
    after = _rows(p)
    assert after != ["held", "saved"]  # the late write is still in the plaintext file, never dropped by a swap
    assert not list(tmp_path.glob("custody_log.db.enc-*"))


_HOLDER = """
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("PRAGMA wal_autocheckpoint=0")
c.execute("INSERT INTO entries (text) VALUES ('held')")
c.commit()
print("ready", flush=True)
for line in sys.stdin:
    cmd = line.strip()
    if cmd == "write":
        c.execute("INSERT INTO entries (text) VALUES ('late')")
        c.commit()
        print("done", flush=True)
    elif cmd == "update":
        c.execute("UPDATE entries SET text = 'edited' WHERE text = 'held'")
        c.commit()
        print("done", flush=True)
    elif cmd == "read":
        c.execute("BEGIN")
        c.execute("SELECT COUNT(*) FROM entries").fetchone()
        print("done", flush=True)
    else:
        break
c.close()
"""


def test_a_wal_that_grew_after_the_export_leaves_the_store_pending(tmp_path, monkeypatch):
    """Another PROCESS keeps the log open (its own locks, as an outside program would) and writes between the verified export
    and the window: the -wal changed, so nothing is removed and the store stays pending with every row."""
    import subprocess
    import sys
    from contextlib import contextmanager

    p = tmp_path / "custody_log.db"
    conn = sqlite3.connect(p)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY, text TEXT)")
    conn.commit()
    conn.close()
    child = subprocess.Popen(  # noqa: S603  # nosec B603 # this interpreter, a fixed script, a test path
        [sys.executable, "-c", _HOLDER, str(p)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        real_held = at_rest_state.probes_held

        @contextmanager
        def _write_first():
            child.stdin.write("write\n")
            child.stdin.flush()
            assert child.stdout.readline().strip() == "done"
            with real_held():
                yield

        monkeypatch.setattr(at_rest_state, "probes_held", _write_first)
        with pytest.raises(encrypt_tool.EncryptToolError, match="tried again at the next unlock"):
            encrypt_tool._export_and_swap(p, _KEY, "t1005", False, [])
        assert Path(str(p) + "-wal").exists() and not is_encrypted_file(p)
    finally:
        child.stdin.close()
        child.wait(timeout=30)
    assert _rows(p) == ["held", "late"]


def test_the_library_is_not_given_the_check_for_an_outside_writer():
    import inspect

    src = inspect.getsource(encrypt_tool._export_and_swap)
    assert "if not library:" in src and "_drain_wal(p)" in src and "seen = _store_seen(p)" in src
    assert "if seen is not None and _store_seen(p) != seen:" in src
    assert "if vanished and not _own_check(own, p, enc_tmp, key):" in src  # row 1021: the same check, inside own_opens at start
    assert "return _plaintext_matches_export(p, enc_tmp, key)" in inspect.getsource(encrypt_tool._own_check)


def test_the_content_comparison_sees_an_update_a_count_would_not(tmp_path):
    from src.database.connect import reencrypt_plain_to

    p = tmp_path / "custody_log.db"
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY, text TEXT)")
    conn.execute("CREATE TABLE pairs (k TEXT PRIMARY KEY, v TEXT) WITHOUT ROWID")
    conn.execute("INSERT INTO entries (text) VALUES ('a')")
    conn.execute("INSERT INTO pairs VALUES ('k', 'v')")
    conn.commit()
    conn.close()
    exported = reencrypt_plain_to(p, tmp_path / "export.db", _KEY)
    assert encrypt_tool._plaintext_matches_export(p, exported, _KEY) is True
    assert not Path(str(p) + "-wal").exists() and not Path(str(p) + "-shm").exists()  # the read makes no side file
    for change in ("UPDATE entries SET text = 'b'", "UPDATE pairs SET v = 'w'"):
        conn = sqlite3.connect(p)
        conn.execute(change)
        conn.commit()
        conn.close()
        assert encrypt_tool._plaintext_matches_export(p, exported, _KEY) is False
        exported = reencrypt_plain_to(p, tmp_path / "export.db", _KEY)
    assert encrypt_tool._plaintext_matches_export(tmp_path / "gone.db", exported, _KEY) is False  # a failed read


@contextmanager
def _holder_process(p: Path):
    import subprocess
    import sys

    conn = sqlite3.connect(p)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS entries (id INTEGER PRIMARY KEY, text TEXT)")
    conn.commit()
    conn.close()
    child = subprocess.Popen(  # noqa: S603  # nosec B603 # this interpreter, a fixed script, a test path
        [sys.executable, "-c", _HOLDER, str(p)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        assert child.stdout.readline().strip() == "ready"

        def send(cmd: str) -> None:
            child.stdin.write(cmd + "\n")
            child.stdin.flush()
            assert child.stdout.readline().strip() == "done"

        yield send
    finally:
        child.stdin.close()
        child.wait(timeout=30)


def test_an_update_made_during_the_export_leaves_the_store_pending_with_it(tmp_path, monkeypatch):
    """Read B's case: an outside UPDATE (the count unchanged) committed while the export runs is never lost."""
    p = tmp_path / "custody_log.db"
    real_export = encrypt_tool.reencrypt_plain_to
    with _holder_process(p) as send:

        def _export_then_update(src, dest, key, **kw):
            out = real_export(src, dest, key, **kw)
            send("update")
            return out

        monkeypatch.setattr(encrypt_tool, "reencrypt_plain_to", _export_then_update)
        with pytest.raises(encrypt_tool.EncryptToolError, match="tried again at the next unlock"):
            encrypt_tool._export_and_swap(p, _KEY, "t1005", False, [])
        assert not is_encrypted_file(p)
    assert _rows(p) == ["edited"]


def test_the_drain_puts_every_committed_frame_in_the_main_file_before_the_export(tmp_path):
    p = tmp_path / "custody_log.db"
    with _holder_process(p):
        assert Path(str(p) + "-wal").stat().st_size > 0  # the holder's row is only in the -wal
        encrypt_tool._drain_wal(p)
        assert Path(str(p) + "-wal").stat().st_size == 0
        assert _rows(p) == ["held"]  # now in the main file (an immutable read sees no -wal)


def test_a_reader_that_keeps_frames_from_being_copied_leaves_the_store_pending(tmp_path, monkeypatch):
    """A reader whose snapshot is older than the last commit pins the frames after it: the drain cannot copy them, so the
    store stays pending with every row."""
    p = tmp_path / "custody_log.db"
    with _holder_process(p) as send:
        send("read")  # an open read transaction, its snapshot taken now
        writer = sqlite3.connect(str(p))
        writer.execute("INSERT INTO entries (text) VALUES ('after the reader')")
        writer.commit()
        writer.close()  # not the last connection: the -wal keeps the new frame
        with pytest.raises(encrypt_tool.EncryptToolError, match="in use by another connection"):
            encrypt_tool._export_and_swap(p, _KEY, "t1005", False, [])
        assert not is_encrypted_file(p)
        assert Path(str(p) + "-wal").exists()
    assert _rows(p) == ["held", "after the reader"]


def test_a_reader_that_keeps_the_wal_from_being_truncated_leaves_the_store_pending(tmp_path):
    """Every frame copied, only the TRUNCATE refused by a reader: R1013 (i) still refuses a -wal that is not empty just before
    the immutable read, so the store stays pending with every row."""
    p = tmp_path / "custody_log.db"
    with _holder_process(p) as send:
        send("write")
        send("read")  # its snapshot includes every commit
        with pytest.raises(encrypt_tool.EncryptToolError, match="tried again at the next unlock"):
            encrypt_tool._export_and_swap(p, _KEY, "t1005", False, [])
        assert not is_encrypted_file(p)
    assert _rows(p) == ["held", "late"]


def test_a_rollback_journal_store_written_after_the_export_is_left_pending(tmp_path, monkeypatch):
    """No -wal at all: the main file's header change counter shows the write."""
    p = tmp_path / "custody_log.db"
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY, text TEXT)")
    conn.execute("INSERT INTO entries (text) VALUES ('held')")
    conn.commit()
    conn.close()
    real_export = encrypt_tool.reencrypt_plain_to

    def _export_then_update(src, dest, key, **kw):
        out = real_export(src, dest, key, **kw)
        c = sqlite3.connect(p)
        c.execute("UPDATE entries SET text = 'edited'")
        c.commit()
        c.close()
        return out

    monkeypatch.setattr(encrypt_tool, "reencrypt_plain_to", _export_then_update)
    with pytest.raises(encrypt_tool.EncryptToolError, match="tried again at the next unlock"):
        encrypt_tool._export_and_swap(p, _KEY, "t1005", False, [])
    assert _rows(p) == ["edited"] and not is_encrypted_file(p)


def test_an_untouched_store_with_a_holder_still_open_stays_as_it_is_until_the_holder_is_gone(tmp_path, monkeypatch):
    """Row 1678: another PROCESS that only stays open refuses the swap too, on POSIX as on Windows: its next save would land in a file
    nobody reads. The store is as it was, and the next try encrypts it."""
    from src.database import shut_out

    monkeypatch.setattr(shut_out, "WAIT_S", 0.3)
    if os.name == "nt":
        pytest.skip("Windows refuses the removal of a -wal another process holds")
    p = tmp_path / "custody_log.db"
    with _holder_process(p):
        with pytest.raises(encrypt_tool.EncryptToolError, match="is in use by another connection; .* tried again at the next unlock"):
            encrypt_tool._export_and_swap(p, _KEY, "t1005", False, [])
        assert not is_encrypted_file(p)
    swapped, _retired = encrypt_tool._export_and_swap(p, _KEY, "t1005", False, [])
    assert swapped and is_encrypted_file(p)


@pytest.mark.parametrize(("raised", "said"), [
    (sqlite3.OperationalError("disk I/O error"), "in use by another connection"),
    (sqlite3.OperationalError("database is locked"), "in use by another connection"),
    (sqlite3.DatabaseError("database disk image is malformed"), "could not be copied for encryption"),  # never called "in use"
    (sqlite3.OperationalError("attempt to write a readonly database"), "could not be copied for encryption"),
    (sqlite3.OperationalError("unable to open database file"), "could not be copied for encryption"),
])
def test_a_raw_sqlite_error_at_the_drain_is_said_in_fixed_words(tmp_path, monkeypatch, raised, said, caplog):
    """Row 1023: after a refusal inside the swap window (its side files removed), the drain's checkpoint can meet a raw SQLite
    error. It is refused in the tool's fixed words (the store stays pending), never with the driver's message."""
    p = tmp_path / "custody.db"
    p.write_bytes(b"")

    class _Conn:
        def execute(self, *_a):
            raise raised

        def close(self):
            pass

    monkeypatch.setattr(encrypt_tool, "connect", lambda *a, **k: _Conn())
    with pytest.raises(encrypt_tool.EncryptToolError) as got:
        encrypt_tool._drain_wal(p)
    words = str(got.value)
    assert said in words and "custody.db" in words
    assert str(raised) not in words and got.value.__cause__ is None and got.value.__suppress_context__
    assert type(raised).__name__ in caplog.text and "custody.db" in caplog.text and str(raised) not in caplog.text  # driver words withheld


def test_a_real_busy_store_is_said_in_use_by_sqlites_own_error_name(tmp_path):
    """Row 1023: the classification reads SQLite's own error name where the driver gives one (a real lock, not a made-up message)."""
    p = tmp_path / "held.db"
    a = sqlite3.connect(str(p))
    a.execute("CREATE TABLE t(x)")
    a.commit()
    a.execute("BEGIN EXCLUSIVE")
    b = sqlite3.connect(str(p), timeout=0)
    try:
        with pytest.raises(sqlite3.OperationalError) as got:
            b.execute("SELECT * FROM t").fetchall()
    finally:
        b.close()
        a.rollback()
        a.close()
    assert str(got.value.sqlite_errorname).startswith("SQLITE_BUSY")  # the name branch is the one read, not the text fallback
    assert encrypt_tool._held_by_another(got.value)


class _Named(sqlite3.OperationalError):
    """A driver error carrying SQLite's own error name, as Python 3.11+ sets it."""

    def __init__(self, errorname: str):
        super().__init__("some driver text")
        self.sqlite_errorname = errorname


@pytest.mark.parametrize(("errorname", "in_use"), [
    ("SQLITE_BUSY", True), ("SQLITE_LOCKED", True), ("SQLITE_IOERR_SHMLOCK", False), ("SQLITE_BUSY_SNAPSHOT", True), ("SQLITE_LOCKED_SHAREDCACHE", True), ("SQLITE_PROTOCOL", True),
    ("SQLITE_IOERR", True), ("SQLITE_IOERR_SHORT_READ", True), ("SQLITE_IOERR_SHMMAP", False), ("SQLITE_IOERR_SHMSIZE", False),
    ("SQLITE_IOERR_SHMOPEN", False), ("SQLITE_IOERR_LOCK", False),
    ("SQLITE_IOERR_READ", False), ("SQLITE_IOERR_WRITE", False), ("SQLITE_IOERR_NOMEM", False), ("SQLITE_IOERR_CORRUPTFS", False),
    ("SQLITE_READONLY", False), ("SQLITE_CANTOPEN", False), ("SQLITE_CORRUPT", False),
])
def test_only_a_holder_or_the_swap_windows_short_read_is_said_in_use_by_name(errorname, in_use):
    """Row 1023 (Opus reads A and B of the final head): a failing disk or low memory is not "in use by another connection" (a retry
    at the next unlock would meet it again); WAL recovery contention is."""
    assert encrypt_tool._held_by_another(_Named(errorname)) is in_use


@pytest.mark.parametrize(("message", "in_use"), [
    ("locking protocol", True), ("disk I/O error", True), ("database is locked", True),
    ("attempt to write a readonly database", False), ("database disk image is malformed", False),
])
def test_an_unnamed_error_is_read_from_sqlites_fixed_message(message, in_use):
    """Row 1023: an error that carries no SQLite error name (a wrapped one) is read from SQLite's fixed message."""
    assert encrypt_tool._held_by_another(sqlite3.DatabaseError(message)) is in_use
