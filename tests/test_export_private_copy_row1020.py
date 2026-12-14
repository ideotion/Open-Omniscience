"""Row 1020 (R1015): sqlcipher3 never opens a plaintext file the app's own connections have open.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The app's own connections on a plaintext store use the standard library's SQLite; the encryption export and the rebuild copy
use sqlcipher3. Two SQLite libraries in one process do not see each other's POSIX locks, and even a read-only sqlcipher3 open
truncates and rebuilds the ``-shm`` the app's connections have mapped: their next access to it crashed the process (SIGBUS).
So the standard library copies the store into a private file first (its online backup, the same library and locks as the app's
connections), and sqlcipher3 reads that copy. The copy is plaintext: it lives in a fresh owner-only folder beside the store,
is overwritten and removed on every exit, a crash leftover is swept (overwritten) at the next start, and the room checks count
it.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from src.database import connect as connect_mod
from src.database import encrypt_tool
from src.database.connect import (
    SNAPSHOT_WORK_PREFIX,
    ExportSourceUnreadable,
    SnapshotLeftOnDisk,
    SnapshotStopped,
    copy_at_current_settings,
    private_plain_copy,
    reencrypt_plain_to,
)

_KEY = "a-long-enough-passphrase-for-row-1020-Qm4"


def _store(path: Path, rows: int = 3) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE notes(x TEXT)")
    conn.executemany("INSERT INTO notes VALUES (?)", [(f"row {i}",) for i in range(rows)])
    conn.commit()
    conn.close()


def _private_folders(where: Path) -> list[Path]:
    return [p for p in where.iterdir() if p.name.startswith(SNAPSHOT_WORK_PREFIX)]


def test_the_private_copy_is_whole_owner_only_beside_the_store_and_gone_after(tmp_path):
    src = tmp_path / "custody_log.db"
    _store(src)
    app = sqlite3.connect(str(src))
    app.execute("PRAGMA wal_autocheckpoint=0")
    app.execute("INSERT INTO notes VALUES ('only in the log')")
    app.commit()
    try:
        with private_plain_copy(src) as copy:
            folder = copy.parent
            assert folder.parent == tmp_path and folder.name.startswith(SNAPSHOT_WORK_PREFIX)
            assert len(folder.name) > len(SNAPSHOT_WORK_PREFIX) + 6  # mkdtemp's unpredictable part
            if os.name != "nt":
                assert (os.stat(folder).st_mode & 0o777) == 0o700
            got = sqlite3.connect(str(copy))
            try:
                assert got.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
                assert [r[0] for r in got.execute("SELECT x FROM notes ORDER BY rowid")][-1] == "only in the log"
            finally:
                got.close()
            assert sorted(p.name for p in folder.iterdir()) == ["copy.db"]  # no -wal or -shm beside it
        assert not folder.exists() and _private_folders(tmp_path) == []
        app.execute("INSERT INTO notes VALUES ('saved after')")  # the app's connection is untouched
        app.commit()
        assert app.execute("SELECT count(*) FROM notes").fetchone()[0] == 5
    finally:
        app.close()


def test_every_file_of_the_private_copy_is_overwritten_before_it_is_removed(tmp_path, monkeypatch):
    from src.safety import crypto_erase

    src = tmp_path / "custody_log.db"
    _store(src)
    shredded: list[str] = []
    real = crypto_erase._shred

    def _spy(path, **kw):
        shredded.append(Path(path).name)
        return real(path, **kw)

    monkeypatch.setattr(crypto_erase, "_shred", _spy)
    reencrypt_plain_to(src, tmp_path / "enc.db", _KEY)
    assert shredded == ["copy.db"]
    assert _private_folders(tmp_path) == []


@pytest.mark.parametrize("how", ["refused", "export-error", "interrupt"])
def test_the_private_copy_is_removed_on_every_exit(tmp_path, monkeypatch, how):
    from sqlcipher3 import dbapi2 as sqc

    src = tmp_path / "custody_log.db"
    _store(src)
    before = src.read_bytes()
    if how == "refused":
        def _refuse(*_a, **_k):
            raise sqlite3.OperationalError("database or disk is full")

        monkeypatch.setattr(connect_mod, "_backup_plain", _refuse)
        expected: type[BaseException] = ExportSourceUnreadable
    else:
        failure: BaseException = sqc.OperationalError("disk I/O error") if how == "export-error" else KeyboardInterrupt()

        def _fail(*_a, **_k):
            raise failure

        monkeypatch.setattr(connect_mod, "_export", _fail)
        expected = type(failure)
    with pytest.raises(expected):
        reencrypt_plain_to(src, tmp_path / "enc.db", _KEY)
    assert _private_folders(tmp_path) == []
    assert src.read_bytes() == before


def test_a_private_copy_that_cannot_be_removed_is_named_never_kept_silently(tmp_path, monkeypatch):
    src = tmp_path / "custody_log.db"
    _store(src)
    monkeypatch.setattr(connect_mod, "_empty_and_remove", lambda *_a, **_k: False)
    with pytest.raises(SnapshotLeftOnDisk) as left, private_plain_copy(src):
        pass
    assert SNAPSHOT_WORK_PREFIX in str(left.value)


def test_a_stop_during_the_rebuilds_copy_removes_the_private_copy(tmp_path):
    src = tmp_path / "wiki.db"
    _store(src, rows=200)
    with pytest.raises(SnapshotStopped):
        copy_at_current_settings(src, tmp_path / "rebuilt.db", should_stop=lambda: True)
    assert _private_folders(tmp_path) == [] and not (tmp_path / "rebuilt.db").exists()


def test_the_rebuilds_copy_of_a_plaintext_store_is_whole_and_leaves_nothing_behind(tmp_path):
    src = tmp_path / "wiki.db"
    _store(src, rows=50)
    copy_at_current_settings(src, tmp_path / "rebuilt.db", should_stop=lambda: False)
    conn = sqlite3.connect(str(tmp_path / "rebuilt.db"))
    try:
        assert conn.execute("SELECT count(*) FROM notes").fetchone()[0] == 50
    finally:
        conn.close()
    assert _private_folders(tmp_path) == []


@pytest.mark.skipif(os.name == "nt", reason="the sweep removes nothing where the owner cannot be read")
def test_a_crash_leftover_is_overwritten_and_removed_by_the_sweep(tmp_path, monkeypatch):
    from src.safety import crypto_erase

    monkeypatch.setattr("src.paths.data_dir", lambda: tmp_path)
    left = tmp_path / (SNAPSHOT_WORK_PREFIX + "crashed1")
    left.mkdir(mode=0o700)
    (left / "copy.db").write_bytes(b"plaintext rows" * 100)
    old = 1_000_000_000
    os.utime(left / "copy.db", (old, old))
    os.utime(left, (old, old))
    shredded: list[str] = []
    real = crypto_erase._shred

    def _spy(path, **kw):
        shredded.append(Path(path).name)
        return real(path, **kw)

    monkeypatch.setattr(crypto_erase, "_shred", _spy)
    assert connect_mod.sweep_snapshot_leftovers(tmp_path) == 1
    assert shredded == ["copy.db"] and not left.exists()


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need a privilege on Windows")
def test_the_overwrite_never_writes_through_a_link(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"keep me")
    folder = tmp_path / (SNAPSHOT_WORK_PREFIX + "x")
    folder.mkdir(mode=0o700)
    (folder / "copy.db").symlink_to(outside)
    st = os.lstat(folder)
    held = connect_mod._open_dir(folder, (st.st_dev, st.st_ino))
    try:
        connect_mod._overwrite_private(folder, (st.st_dev, st.st_ino), held)
    finally:
        if held is not None:
            os.close(held)
    assert outside.read_bytes() == b"keep me"


def test_the_encryption_room_counts_three_copies(tmp_path, monkeypatch):
    src = tmp_path / "custody_log.db"
    src.write_bytes(b"\0" * 1000)
    monkeypatch.setattr(encrypt_tool, "_disk_free", lambda _w: 2500)
    said = encrypt_tool.room_refusal("custody", src)
    assert said is not None and "three copies of the store" in said
    monkeypatch.setattr(encrypt_tool, "_disk_free", lambda _w: 3000)
    assert encrypt_tool.room_refusal("custody", src) is None


def test_the_rebuild_room_counts_the_private_copy_of_a_plaintext_store_only(tmp_path, monkeypatch):
    from src.database import rebuild

    plain = tmp_path / "wiki.db"
    _store(plain)
    size = plain.stat().st_size
    with_copy = rebuild.preflight(plain, 1000)["needed_bytes"]
    monkeypatch.setattr(connect_mod, "is_encrypted_file", lambda _p: True)
    without = rebuild.preflight(plain, 1000)["needed_bytes"]
    assert with_copy - without >= size


_STRESS = textwrap.dedent(
    """
    import sqlite3, sys, threading
    from pathlib import Path
    from src.database.connect import reencrypt_plain_to

    where = Path(sys.argv[1])
    src = where / "custody_log.db"
    app = sqlite3.connect(str(src), check_same_thread=False)
    app.execute("PRAGMA journal_mode=WAL")
    app.execute("PRAGMA wal_autocheckpoint=5")
    app.execute("CREATE TABLE notes(n INTEGER, x TEXT)")
    app.commit()
    reader = sqlite3.connect(str(src), check_same_thread=False)
    done = threading.Event()
    errors = []
    committed = [-1]

    def write():
        n = 0
        while not done.is_set():
            try:
                # the store stays near 300 rows, so each round copies about the same amount
                app.execute("INSERT INTO notes VALUES (?, hex(randomblob(1500)))", (n,))
                app.execute("DELETE FROM notes WHERE n < ?", (n - 300,))
                app.commit()
                committed[0] = n
                n += 1
            except Exception as exc:
                errors.append("write " + type(exc).__name__ + ": " + str(exc)[:60])
                try:
                    app.rollback()
                except Exception:
                    pass

    def read():
        while not done.is_set():
            try:
                reader.execute("SELECT count(*), max(n) FROM notes").fetchone()
            except Exception as exc:
                errors.append("read " + type(exc).__name__ + ": " + str(exc)[:60])

    threads = [threading.Thread(target=write), threading.Thread(target=read)]
    for t in threads:
        t.start()
    try:
        for k in range(int(sys.argv[2])):
            out = where / f"e{k}.db"
            reencrypt_plain_to(src, out, "a-long-enough-passphrase-for-row-1020-Qm4")
            out.unlink()
    finally:
        done.set()
        for t in threads:
            t.join(timeout=60)
    assert errors == [], errors[:5]
    assert app.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert app.execute("SELECT max(n) FROM notes").fetchone()[0] == committed[0]  # the last commit is there
    print("OK", committed[0])
    """
)


def test_fifty_exports_beside_a_busy_writer_and_reader_never_crash_or_lose_a_row(tmp_path):
    """R1015: at least 50 runs with a standard-library writer and reader on the same store. Run in a child process, so a crash
    (the SIGBUS a sqlcipher3 open of the live file caused) is seen as its exit code instead of taking the test run with it."""
    root = Path(__file__).resolve().parents[1]
    run = subprocess.run(
        [sys.executable, "-c", _STRESS, str(tmp_path), "50"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
        env={**os.environ, "PYTHONPATH": str(root)},
    )
    assert run.returncode == 0, (run.returncode, run.stdout[-500:], run.stderr[-2000:])
    assert run.stdout.startswith("OK")
    assert _private_folders(tmp_path) == []


# --- the two security reads' fixes ---------------------------------------------------------------------------------------------


def test_a_failed_step_whose_private_copy_stays_says_the_copy_not_the_step(tmp_path, monkeypatch):
    from sqlcipher3 import dbapi2 as sqc

    src = tmp_path / "custody_log.db"
    _store(src)
    monkeypatch.setattr(connect_mod, "_empty_and_remove", lambda *_a, **_k: False)

    def _fail(*_a, **_k):
        raise sqc.OperationalError("disk I/O error")

    monkeypatch.setattr(connect_mod, "_export", _fail)
    with pytest.raises(SnapshotLeftOnDisk) as left:
        reencrypt_plain_to(src, tmp_path / "enc.db", _KEY)
    assert SNAPSHOT_WORK_PREFIX in str(left.value) and left.value.__cause__ is None


def test_an_interrupt_during_the_overwrite_still_removes_the_copy(tmp_path, monkeypatch):
    src = tmp_path / "custody_log.db"
    _store(src)

    def _interrupted(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(connect_mod, "_overwrite_private", _interrupted)
    with pytest.raises(KeyboardInterrupt), private_plain_copy(src):
        pass
    assert _private_folders(tmp_path) == []


@pytest.mark.skipif(os.name == "nt", reason="flock is POSIX")
def test_the_sweep_leaves_a_folder_another_copy_holds(tmp_path, monkeypatch):
    import fcntl

    monkeypatch.setattr("src.paths.data_dir", lambda: tmp_path)
    left = tmp_path / (SNAPSHOT_WORK_PREFIX + "reading")
    left.mkdir(mode=0o700)
    (left / "copy.db").write_bytes(b"x" * 100)
    old = 1_000_000_000
    os.utime(left / "copy.db", (old, old))
    os.utime(left, (old, old))
    fd = os.open(left, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another open of the folder: a separate lock, as another process's
        assert connect_mod.sweep_snapshot_leftovers(tmp_path) == 0
        assert (left / "copy.db").read_bytes() == b"x" * 100
    finally:
        os.close(fd)
    assert connect_mod.sweep_snapshot_leftovers(tmp_path) == 1 and not left.exists()


def test_a_store_that_vanished_is_never_created_by_the_copy(tmp_path):
    src = tmp_path / "custody_log.db"
    with pytest.raises(ExportSourceUnreadable), private_plain_copy(src):
        pass
    assert not src.exists() and _private_folders(tmp_path) == []


def test_the_stepped_copy_finishes_under_a_busy_writer_and_is_one_instant(tmp_path):
    import threading

    src = tmp_path / "wiki.db"
    app = sqlite3.connect(str(src), check_same_thread=False)
    app.execute("PRAGMA journal_mode=WAL")
    app.execute("CREATE TABLE notes(n INTEGER, x TEXT)")
    app.executemany("INSERT INTO notes VALUES (?, hex(randomblob(2000)))", [(i,) for i in range(20000)])
    app.commit()
    done = threading.Event()

    def _write():
        n = 20000
        while not done.is_set():
            app.execute("INSERT INTO notes VALUES (?, 'x')", (n,))
            app.commit()
            n += 1

    thread = threading.Thread(target=_write)
    thread.start()
    try:
        with private_plain_copy(src, should_stop=lambda: False) as copy:
            got = sqlite3.connect(str(copy))
            try:
                count, top = got.execute("SELECT count(*), max(n) FROM notes").fetchone()
                assert got.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            finally:
                got.close()
    finally:
        done.set()
        thread.join(timeout=60)
        app.close()
    assert count == top + 1  # every row up to one instant, none after it


@pytest.mark.skipif(os.name == "nt", reason="the sweep removes nothing where the owner cannot be read")
def test_a_leftover_beside_a_library_outside_the_data_folder_is_swept(tmp_path, monkeypatch):
    """R1015: a crash leftover is removed at the next start, also where the library is kept outside the data folder (the start
    sweep and the off-peak sweep both pass the live library's folder)."""
    data, elsewhere = tmp_path / "data", tmp_path / "elsewhere"
    data.mkdir()
    elsewhere.mkdir()
    monkeypatch.setattr("src.paths.data_dir", lambda: data)
    monkeypatch.setattr(connect_mod, "_live_library_folder", lambda: Path(os.path.realpath(elsewhere)))
    left = elsewhere / (SNAPSHOT_WORK_PREFIX + "crashed2")
    left.mkdir(mode=0o700)
    (left / "copy.db").write_bytes(b"plaintext" * 10)
    old = 1_000_000_000
    os.utime(left / "copy.db", (old, old))
    os.utime(left, (old, old))
    assert connect_mod.sweep_snapshot_leftovers(elsewhere) == 1 and not left.exists()
    other = tmp_path / "not-the-library"
    other.mkdir()
    (other / (SNAPSHOT_WORK_PREFIX + "x")).mkdir(mode=0o700)
    assert connect_mod.sweep_snapshot_leftovers(other) == 0  # any other folder outside the data folder is left alone
