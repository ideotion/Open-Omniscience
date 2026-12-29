"""Row 1579: the library's log holds no old copy of the store's first page when its disk blocks are given back.

The tests read the log's own bytes just before SQLite empties or removes it: a copy still there then is a copy left in the free space."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from src.database import log_scrub
from src.database.file_identity import identity
from tests.os_scope import scope_os

pytest.importorskip("sqlcipher3")

_KEY = "a made-up passphrase"


@pytest.fixture
def store(tmp_path, monkeypatch):
    from src.database import connect as connect_mod

    monkeypatch.setattr(connect_mod, "_passphrase", _KEY, raising=False)
    path = tmp_path / "open_omniscience.db"
    conn = _open(path)
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    conn.execute("INSERT INTO alembic_version VALUES ('0123abc')")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x BLOB)")
    yield path, conn
    conn.close()


def _open(path: Path):
    import sqlcipher3.dbapi2 as sqlcipher

    conn = sqlcipher.connect(str(path), isolation_level=None)
    conn.execute(f"PRAGMA key = '{_KEY}'")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    return conn


def _overwrite(path: Path, conn) -> int | None:
    """For a store nobody replaced meanwhile: the file at its path is the one ``conn`` was opened on."""
    return log_scrub.scrub_before_emptying(conn, identity(path))


def _grow(conn, n: int = 8) -> None:
    """Saves that each lengthen the store, so each writes its first page to the log."""
    for _ in range(n):
        conn.execute("INSERT INTO t (x) VALUES (randomblob(20000))")


def _wal(path: Path) -> Path:
    return Path(str(path) + "-wal")


def _salt(path: Path) -> bytes:
    salt = path.read_bytes()[:16]
    assert salt and salt != b"SQLite format 3\x00"
    return salt


def _copies(path: Path) -> int:
    return _wal(path).read_bytes().count(_salt(path))


def _rows(path: Path) -> int:
    conn = _open(path)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return conn.execute("SELECT count(*) FROM t").fetchone()[0]
    finally:
        conn.close()


def test_no_copy_of_the_first_page_is_left_in_the_log(store):
    path, conn = store
    _grow(conn, 60)
    conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    before = _copies(path)
    assert before > 50
    size = _wal(path).stat().st_size
    schema = conn.execute("SELECT * FROM sqlite_master").fetchall()
    cache = conn.execute("PRAGMA cache_size").fetchone()
    # fewer than there were by those the transaction that starts the new round wrote over
    assert before - log_scrub._FILL_PAGES <= _overwrite(path, conn) <= before + 1
    assert conn.execute("SELECT * FROM sqlite_master").fetchall() == schema and conn.execute("PRAGMA cache_size").fetchone() == cache
    assert not conn.in_transaction
    assert _copies(path) == 0
    assert _wal(path).stat().st_size == size, "the file neither grows nor shrinks here"
    assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [("0123abc",)]
    _grow(conn, 3)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert _rows(path) == 63


def test_what_the_new_round_wrote_over_itself_reaches_the_disk_too(store, monkeypatch):
    """In a small log the fill goes over every first page and nothing is left to overwrite. It must be synced all the same: the checkpoint gives
    the blocks back at once, and on the disk they would still hold the old pages (measured on raw disk images: 7 copies left, 0 with the sync)."""
    path, conn = store
    _grow(conn, 2)
    assert 0 < _copies(path) < log_scrub._FILL_PAGES
    seen, real = [], os.fsync

    def synced(fd):
        seen.append((os.fstat(fd).st_ino, conn.in_transaction, _copies(path)))
        real(fd)

    scope_os(monkeypatch, log_scrub, fsync=synced)
    flushed = []
    monkeypatch.setattr(log_scrub, "drive_flush", lambda fd: flushed.append(os.fstat(fd).st_ino))
    assert _overwrite(path, conn) == 0
    log = _wal(path).stat().st_ino
    assert seen == [(log, True, 0)] and flushed == [log], "before the transaction ends, and so before anybody can empty the log"


def test_a_save_made_after_the_new_round_began_survives_a_crash(store, tmp_path):
    """The frames of the current round are never touched: a copy of the files as a crash would leave them opens with every row."""
    path, conn = store
    _grow(conn)
    assert _overwrite(path, conn) is not None
    _grow(conn, 2)
    crashed = tmp_path / "crashed"
    crashed.mkdir()
    copy = crashed / path.name
    copy.write_bytes(path.read_bytes())
    _wal(copy).write_bytes(_wal(path).read_bytes())
    assert _rows(copy) == 10


@pytest.mark.parametrize("step", ["finish", "start", "overwrite", "sync"])
def test_a_kill_at_each_step_leaves_every_saved_row(tmp_path, step):
    path = tmp_path / "open_omniscience.db"
    code = textwrap.dedent(
        f"""
        import os, sys
        from pathlib import Path
        from src.database import connect as c, log_scrub as s
        from tests.test_log_scrub_row1579 import _open, _grow, _KEY
        path = Path({str(path)!r})
        conn = _open(path)
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version VALUES ('0123abc')")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x BLOB)")
        _grow(conn)
        def die(*a, **k): os._exit(7)
        def after(real):
            def run(*a, **k):
                real(*a, **k); die()
            return run
        step = {step!r}
        if step == "finish": s._finish_round = after(s._finish_round)
        if step == "start": s._start_round = after(s._start_round)
        if step == "overwrite": s._overwrite_first_pages = after(s._overwrite_first_pages)
        if step == "sync": os.fsync = die
        s.scrub_before_emptying(conn, s.identity({str(path)!r}))
        os._exit(0)
        """
    )
    root = Path(__file__).resolve().parents[1]
    done = subprocess.run([sys.executable, "-c", code], cwd=root, env={**os.environ, "PYTHONPATH": str(root)}, check=False)
    assert done.returncode == 7
    assert _rows(path) == 8


def test_a_log_a_reader_holds_is_left_alone_and_nothing_waits(store):
    path, conn = store
    _grow(conn, 2)
    reader = _open(path)
    reader.execute("BEGIN")
    n = reader.execute("SELECT count(*) FROM t").fetchone()[0]
    _grow(conn, 2)
    before = _wal(path).read_bytes()
    assert _overwrite(path, conn) is None
    assert _wal(path).read_bytes() == before
    assert reader.execute("SELECT count(*) FROM t").fetchone()[0] == n
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000, "the caller's own wait is put back"
    reader.close()


_ALL, _HEADER_ONLY, _COUNT_ONLY = "both", "header", "count"


def _guards(monkeypatch, which: str) -> None:
    """Leave one of the two safeguards working alone: each must be enough."""
    if which == _HEADER_ONLY:
        monkeypatch.setattr(log_scrub, "_saves_by_others", lambda _c: 0)
    if which == _COUNT_ONLY:
        real, first = log_scrub._header, []

        def header(fd):
            now = real(fd)
            first.append(now)
            return first[0] if len(first) == 2 else now  # the look under the write lock sees what the first one saw

        monkeypatch.setattr(log_scrub, "_header", header)


@pytest.mark.parametrize("guard", [_ALL, _HEADER_ONLY, _COUNT_ONLY])
@pytest.mark.parametrize("saves", [1, 3, 60])
def test_a_save_that_lands_before_the_write_lock_is_taken_loses_nothing(store, monkeypatch, tmp_path, saves, guard):
    """Found in review: another connection's save between the checkpoint and the write lock starts the log over itself, so the round on the
    disk is its own and live. Overwriting that page 1 destroyed the library, its salt included."""
    path, conn = store
    _grow(conn)
    other = _open(path)
    real = log_scrub._finish_round

    def with_a_save(c):
        done = real(c)
        _grow(other, saves)
        return done

    monkeypatch.setattr(log_scrub, "_finish_round", with_a_save)
    _guards(monkeypatch, guard)
    before = _salt(path)
    assert _overwrite(path, conn) is None
    crashed = tmp_path / "crashed" / path.name
    crashed.parent.mkdir()
    crashed.write_bytes(path.read_bytes())
    _wal(crashed).write_bytes(_wal(path).read_bytes())
    assert _rows(crashed) == 8 + saves, "as a crash right after it would leave the files"
    assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    other.close()
    assert _salt(path) == before and _rows(path) == 8 + saves


def test_another_programs_saves_meanwhile_are_all_kept(store):
    """Nothing patched: a second process saves without a pause while this one overwrites and empties the log again and again."""
    path, conn = store
    root = Path(__file__).resolve().parents[1]
    code = textwrap.dedent(
        f"""
        import sys, time
        from pathlib import Path
        from tests.test_log_scrub_row1579 import _open
        conn, n, until = _open(Path({str(path)!r})), 0, time.monotonic() + 6
        conn.execute("PRAGMA busy_timeout = 20000")
        while time.monotonic() < until:
            conn.execute("INSERT INTO t (x) VALUES (randomblob(20000))")
            n += 1
        print(n)
        """
    )
    writer = subprocess.Popen([sys.executable, "-c", code], cwd=root, env={**os.environ, "PYTHONPATH": str(root)}, stdout=subprocess.PIPE, text=True)
    scrubbed = 0
    while writer.poll() is None:
        scrubbed += _overwrite(path, conn) is not None
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        time.sleep(0.05)  # row 1715: with no pause at all the writer's waits between two tries can miss every gap for its 20 s
    assert writer.returncode == 0
    assert scrubbed, "the overwrite never ran beside the writer"
    assert _rows(path) == int(writer.stdout.read())


def test_a_connection_that_syncs_nothing_is_left_alone(store):
    path, conn = store
    _grow(conn)
    conn.execute("PRAGMA synchronous = OFF")
    before = _wal(path).read_bytes()
    assert _overwrite(path, conn) is None
    assert _wal(path).read_bytes() == before


def test_a_reader_that_comes_in_after_the_new_round_reads_everything(store, monkeypatch):
    path, conn = store
    _grow(conn)
    real = log_scrub._overwrite_first_pages
    seen: list[int] = []

    def with_a_reader(*a):
        done = real(*a)
        other = _open(path)
        seen.append(other.execute("SELECT count(*) FROM t").fetchone()[0])
        other.close()
        return done

    monkeypatch.setattr(log_scrub, "_overwrite_first_pages", with_a_reader)
    assert _overwrite(path, conn) is not None
    assert seen == [8]


@pytest.mark.skipif(os.name == "nt", reason="an open file cannot be replaced on Windows")
def test_another_stores_log_at_the_path_is_not_touched(store, tmp_path):
    """The store was replaced under the connection: the log at the path is another library's, and its first pages may be live."""
    path, conn = store
    opened = identity(path)
    _grow(conn)
    other_path = tmp_path / "other.db"
    other = _open(other_path)
    other.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x BLOB)")
    _grow(other)
    for suffix in ("", "-wal", "-shm"):
        os.replace(f"{other_path}{suffix}", f"{path}{suffix}")
    before = _wal(path).read_bytes()
    assert log_scrub.scrub_before_emptying(conn, opened) is None
    assert _overwrite(path, conn) is None, "nor when the file check says nothing"
    assert _wal(path).read_bytes() == before
    other.close()


@pytest.mark.skipif(os.name == "nt", reason="a file held open cannot be removed on Windows")
def test_the_switch_to_the_log_overwrites_the_journal_it_leaves(tmp_path, monkeypatch):
    import sqlcipher3.dbapi2 as sqlcipher

    path = tmp_path / "made.db"
    conn = sqlcipher.connect(str(path), isolation_level=None)
    conn.execute(f"PRAGMA key = '{_KEY}'")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x BLOB)")
    salt = _salt(path)
    seen: list[bytes] = []
    real = log_scrub._write_at

    def spied(fd, offset, data):
        seen.append(os.pread(fd, 1 << 20, 0))
        real(fd, offset, data)
        seen.append(os.pread(fd, 1 << 20, 0))

    monkeypatch.setattr(log_scrub, "_write_at", spied)
    cursor = conn.cursor()  # a cursor kept open, as the app's engine does: the switch must be saved before the journal is overwritten
    log_scrub.switch_to_wal(cursor)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    before, after = seen
    assert salt in before and salt not in after and len(after) == len(before)
    assert not Path(f"{path}-journal").exists()
    conn.close()


@pytest.mark.skipif(os.name == "nt", reason="a file held open cannot be removed on Windows")
def test_a_switch_that_is_refused_leaves_the_store_as_it_was(tmp_path, monkeypatch):
    import sqlcipher3.dbapi2 as sqlcipher

    path = tmp_path / "made.db"

    def opened():
        conn = sqlcipher.connect(str(path), isolation_level=None, timeout=0)
        conn.execute(f"PRAGMA key = '{_KEY}'")
        return conn

    conn, other = opened(), opened()
    conn.execute("CREATE TABLE t (x)")
    conn.execute("INSERT INTO t VALUES (1)")
    other.execute("BEGIN")
    assert other.execute("SELECT count(*) FROM t").fetchone()[0] == 1
    with pytest.raises(sqlcipher.OperationalError):
        log_scrub.switch_to_wal(conn)
    other.execute("ROLLBACK")
    held: list[int] = []
    real = log_scrub._overwrite_when_removed
    monkeypatch.setattr(log_scrub, "_overwrite_when_removed", lambda fd: (held.append(fd), real(fd)))
    log_scrub.switch_to_wal(conn)
    assert held, "the empty journal the refused switch left is held the next time"
    conn.execute("INSERT INTO t VALUES (2)")
    assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 2
    conn.close()
    other.close()


def test_a_plaintext_store_and_an_open_transaction_are_left_alone(store, tmp_path):
    path, conn = store
    _grow(conn)
    conn.execute("BEGIN")
    assert _overwrite(path, conn) is None
    assert conn.in_transaction
    conn.execute("ROLLBACK")
    plain = tmp_path / "plain.db"
    con = sqlite3.connect(plain, isolation_level=None)
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("CREATE TABLE app_state (key TEXT, value TEXT)")
    con.execute("INSERT INTO app_state VALUES ('a', 'b')")
    assert _overwrite(plain, con) is None
    con.close()


def test_a_reader_that_hinders_no_checkpoint_still_hinders_none(store):
    """A reader that starts when the log is wholly in the store reads the store alone. Whatever this module writes must leave it nothing to
    stand in front of: the caller's TRUNCATE, and the library's copies, went through before it."""
    path, conn = store
    _grow(conn, 60)
    conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    reader = _open(path)
    reader.execute("BEGIN")
    assert reader.execute("SELECT count(*) FROM t").fetchone()[0] == 60
    assert _overwrite(path, conn) is not None and _copies(path) == 0
    conn.execute("PRAGMA busy_timeout = 0")
    assert tuple(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()) == (0, 0, 0)
    assert _wal(path).stat().st_size == 0
    assert reader.execute("SELECT count(*) FROM t").fetchone()[0] == 60
    reader.close()


def test_a_log_over_its_resting_size_is_not_cut_before_it_is_clean(store):
    path, conn = store
    _grow(conn, 60)
    conn.execute("PRAGMA journal_size_limit = 200000")
    size = _wal(path).stat().st_size
    assert size > 1_000_000 and _overwrite(path, conn) is not None
    assert _wal(path).stat().st_size == size and _copies(path) == 0


# --- the places that empty the library's log -----------------------------------------------------------------------------------------


class _Spy:
    """Counts the copies in the log at the moment SQLite is told to empty it."""

    def __init__(self, inner, path: Path, seen: list[int]) -> None:
        self._inner, self._path, self._seen = inner, path, seen

    def execute(self, sql, *a):
        if "TRUNCATE" in sql:
            self._seen.append(_copies(self._path))
        return self._inner.execute(sql, *a)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_the_unlock_empties_a_clean_log(store):
    from src.api.unlock import _close_after_checkpoint

    path, conn = store
    _grow(conn)
    seen: list[int] = []
    _close_after_checkpoint(_Spy(_open(path), path, seen), None, identity(path))
    assert seen == [0]


@pytest.fixture
def spied_connect(store, monkeypatch):
    from src.database import connect as connect_mod

    path, conn = store
    seen: list[int] = []
    monkeypatch.setattr(connect_mod, "connect", lambda p, **k: _Spy(_open(Path(p)), Path(p), seen))
    monkeypatch.setattr(connect_mod, "get_passphrase", lambda: _KEY)
    _grow(conn)
    return path, seen


def test_the_shutdown_empties_a_clean_log(spied_connect, monkeypatch):
    from src.database import connect as connect_mod
    from src.database.shutdown_checkpoint import checkpoint_before_dispose

    path, seen = spied_connect
    monkeypatch.setattr(connect_mod, "locked_state", lambda _p: "unlocked-encrypted")
    assert checkpoint_before_dispose(path)["outcome"] == "done"
    assert seen == [0]


@pytest.mark.parametrize("name", ["_quiesced_file_copy", "verified_store_copy"])
def test_a_copy_of_the_library_empties_a_clean_log(spied_connect, tmp_path, name):
    from src.database import connect as connect_mod

    path, seen = spied_connect
    getattr(connect_mod, name)(path, tmp_path / "copy.db")
    assert seen[0] == 0


def test_the_pass_boundary_and_the_backup_clean_first(store):
    """By source: both run on the app's own engine. The call stands right before the checkpoint that empties the log."""
    root = Path(__file__).resolve().parents[1]
    hygiene = (root / "src/scheduler/hygiene.py").read_text(encoding="utf-8")
    assert "scrub_before_emptying(cur, raw.info.get(STORE_FILE))\n                    row = cur.execute(\"PRAGMA wal_checkpoint(TRUNCATE)\")" in hygiene
    backup = (root / "src/backup/stream_backup.py").read_text(encoding="utf-8")
    assert "_scrub_log(conn)\n            row = conn.exec_driver_sql(_CKPT_SQL[mode])" in backup


@pytest.mark.skipif(os.name == "nt", reason="an open file cannot be replaced on Windows")
def test_a_save_to_the_store_put_in_its_place_at_the_worst_moment_loses_nothing(store, monkeypatch, tmp_path):
    """Found in review: another copy of the app replaced the store, and its save starts the new store's log over between the check under the
    lock and the fill. The new round then follows the old one in every way the log shows, and its page 1 is live."""
    path, conn = store
    opened = identity(path)
    _grow(conn)
    other_path = tmp_path / "other.db"
    other = _open(other_path)
    other.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x BLOB)")
    _grow(other)
    other.close()
    for suffix in ("-wal", "-shm"):  # as the app's own replacement does: the old log first, then the file
        os.unlink(f"{path}{suffix}")
    os.replace(other_path, path)
    other = _open(path)
    _grow(other)
    real = log_scrub._start_round

    def late(*a):
        other.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()
        _grow(other, 1)
        real(*a)

    monkeypatch.setattr(log_scrub, "_start_round", late)
    assert log_scrub.scrub_before_emptying(conn, opened) is None
    before = _wal(path).read_bytes()
    monkeypatch.setattr(log_scrub, "identity", lambda _p: opened)  # without the check the save above is overwritten
    assert log_scrub.scrub_before_emptying(conn, opened)
    assert _wal(path).read_bytes() != before


def test_a_drive_that_gives_files_no_number_is_left_alone(store):
    path, conn = store
    _grow(conn)
    assert log_scrub.scrub_before_emptying(conn, (identity(path)[0], 0)) is None and _copies(path) > 0


def test_the_apps_pool_knows_which_file_each_connection_was_opened_on(tmp_path):
    code = """
        from src.database import log_scrub
        from src.database.file_identity import identity
        from src.database.session import DB_FILE, engine
        assert identity(DB_FILE) is None, "a new library"
        with engine.begin() as c:  # this one makes the file, so it cannot know it
            assert c.connection.info[log_scrub.STORE_FILE] is None
            c.exec_driver_sql("CREATE TABLE t (x)")
        opened = []
        for _ in range(3):
            with engine.connect() as c:
                assert c.connection.info[log_scrub.STORE_FILE] == identity(DB_FILE) is not None
                opened.append(id(c.connection.driver_connection))
                assert c.exec_driver_sql("SELECT count(*) FROM t").scalar() == 0
        assert len(set(opened)) == 1, "replaced once, then kept"
        from src.database import pool_watch
        assert pool_watch.invalidations()["total"] == 0, "the replacement is no failure of a connection"
    """
    env = {**{k: v for k, v in os.environ.items() if k != "DATABASE_URL"}, "OO_DATA_DIR": str(tmp_path), "OO_DB_PLAINTEXT": "1"}
    done = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=str(Path(__file__).resolve().parents[1]), env=env,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]


@pytest.mark.parametrize("page,opens", [
    ("src/api/unlock.py", "_opened = identity(p)\n            conn = connect(p, key=body.passphrase, check_same_thread=False)"),
    ("src/api/unlock.py", "_close_after_checkpoint(conn, passphrase=body.passphrase, opened=_opened)"),
    ("src/backup/country_migration.py", "opened = identity(db_path)\n    con = connect(db_path, check_same_thread=False, timeout=5)"),
    ("src/backup/country_migration.py", "scrub_before_emptying(con, opened)"),
])
def test_the_unlock_and_the_country_migration_ask_which_file_it_is_before_they_open_it(page, opens):
    assert (Path(__file__).resolve().parents[1] / page).read_text(encoding="utf-8").count(opens) == 1


def test_an_older_engine_with_its_own_race_is_left_alone(store, monkeypatch):
    path, conn = store
    _grow(conn)
    before = _wal(path).read_bytes()
    here = tuple(int(n) for n in conn.execute("SELECT sqlite_version()").fetchone()[0].split("."))
    monkeypatch.setattr(log_scrub, "_SOUND_SQLITE", (here[0], here[1], here[2] + 1))
    assert _overwrite(path, conn) is None
    assert _wal(path).read_bytes() == before
    monkeypatch.setattr(log_scrub, "_SOUND_SQLITE", here)
    assert _overwrite(path, conn) is not None


@pytest.mark.parametrize("version,sound", [("3.51.1", False), ("3.51.2", False), ("3.51.3", True), ("3.53.0", True), ("4.0", True)])
def test_which_engine_counts_as_sound(version, sound):
    class _Conn:
        def execute(self, _sql):
            return sqlite3.connect(":memory:").execute("SELECT ?", (version,))

    assert log_scrub._sqlite_is_sound(_Conn()) is sound
