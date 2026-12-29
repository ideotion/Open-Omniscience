"""Row 1678 (R1261): no other process is on a database file while another file takes its name, at each of the places that replace one.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The other program is a real process in every test: SQLite's locks are between processes. The two ways of the damage are played with the
opener right between the log's removal and the replace, and with one that opened before the replace and first reads after it; without the
lock both leave a new library that cannot be read ("database disk image is malformed", measured on Linux, encrypted and plain).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from src.backup import merge, swap_wait
from src.database import encrypt_tool, library_generation, rebuild, repair, shut_out
from src.database.connect import connect
from tests.os_scope import scope_os
from tests.test_rebuild_lanes_row256 import PASSPHRASE as _LANE_KEY
from tests.test_rebuild_lanes_row256 import _old_lane, data_dir  # noqa: F401 - the fixture

_REPO = Path(__file__).resolve().parents[1]
_KEY = "a-long-enough-passphrase-for-the-test-9Q"
_POSIX = pytest.mark.skipif(os.name != "posix", reason="the locks are POSIX's; on Windows an open file cannot be replaced at all")

_OTHER = r"""
import sys
sys.path.insert(0, sys.argv[1])
from src.database.connect import connect
path, key = sys.argv[2], sys.argv[3] or None
con = None
for line in sys.stdin:
    word, _, sql = line.rstrip("\n").partition(" ")
    try:
        if word == "open":
            con = connect(path, key=key, timeout=float(sql or 0))
            con.isolation_level = None
            out = "ok"
        elif word == "raw":  # opened and nothing read yet, which this app's own open of an encrypted file is not
            if key:
                import sqlcipher3.dbapi2 as driver
            else:
                import sqlite3 as driver
            con = driver.connect(path, timeout=0, isolation_level=None)
            if key:
                con.execute("PRAGMA key = '" + key + "'")
            out = "ok"
        elif word == "sql":
            out = repr(con.execute(sql).fetchall())
        elif word == "peek":  # what a second Open Omniscience does: it reads the first bytes, and its locks on the file are gone
            open(path, "rb").close()
            out = "ok"
        elif word == "close":
            con.close()
            out = "ok"
    except Exception as exc:
        out = "error " + str(exc)
    print(out, flush=True)
"""


class _Other:
    """A second program on the file, told step by step what to do."""

    def __init__(self, path: Path, key: str | None) -> None:
        self.p = subprocess.Popen(
            [sys.executable, "-c", _OTHER, str(_REPO), str(path), key or ""], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )

    def __call__(self, line: str) -> str:
        assert self.p.stdin and self.p.stdout
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()
        return self.p.stdout.readline().strip()

    def end(self) -> None:
        self.p.kill()
        self.p.wait(20)
        for pipe in (self.p.stdin, self.p.stdout):
            if pipe:
                pipe.close()


@pytest.fixture
def other():
    made: list[_Other] = []

    def make(path: Path, key: str | None = None) -> _Other:
        made.append(_Other(path, key))
        return made[-1]

    yield make
    for one in made:
        one.end()


@pytest.fixture(autouse=True)
def _short(monkeypatch):
    from src.database import repair

    monkeypatch.setattr(shut_out, "WAIT_S", 0.4)
    repair.reset_for_start()  # a test before this one may have left the app closing
    yield
    with shut_out._LOCK:  # what one test replaced is not held in the next
        for fd, _until, key in shut_out._KEPT:
            if shut_out._ours(fd, key):
                os.close(fd)
        shut_out._KEPT.clear()


def _store(path: Path, rows: int, key: str | None = None) -> Path:
    con = connect(path, key=key)
    con.execute("PRAGMA journal_mode=WAL").fetchall()
    con.execute("CREATE TABLE notes(x)")
    con.executemany("INSERT INTO notes VALUES (?)", [(str(i) * 200,) for i in range(rows)])
    con.commit()
    con.close()
    return path


def _whole(path: Path, rows: int, key: str | None = None) -> None:
    con = connect(path, key=key)
    try:
        assert con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert con.execute("SELECT count(*) FROM notes").fetchone()[0] == rows
    finally:
        con.close()


def _bytes(path: Path) -> dict[str, str]:
    """The file, its log and its log's index, each byte for byte."""
    return {
        s: hashlib.sha256(Path(str(path) + s).read_bytes()).hexdigest() for s in ("", "-wal", "-shm") if Path(str(path) + s).exists()
    }


# --------------------------------------------------------------------------- #
#  the two ways of the damage
# --------------------------------------------------------------------------- #
@_POSIX
@pytest.mark.parametrize("key", [None, _KEY], ids=["plain", "encrypted"])
def test_a_program_that_opens_the_library_between_the_log_and_the_replace_is_told_it_is_locked(tmp_path, monkeypatch, other, key):
    live, new = _store(tmp_path / "live.db", 300, key), _store(tmp_path / "new.db", 900, key)
    late, said = other(live, key), []
    real = merge._foreign_log

    def between(target):  # looked at right before the replace, after the log went
        if not said:
            said.append((late("raw"), late("sql INSERT INTO notes VALUES ('late')")))
        return real(target)

    monkeypatch.setattr(merge, "_foreign_log", between)
    merge.swap_in_corpus(new, live)
    assert "locked" in said[0][1]
    _whole(live, 900, key)


@_POSIX
@pytest.mark.parametrize("key", [None, _KEY], ids=["plain", "encrypted"])
def test_a_program_that_opened_the_old_file_and_first_reads_after_the_replace_cannot_join_the_new_log(tmp_path, other, key):
    live, new = _store(tmp_path / "live.db", 300, key), _store(tmp_path / "new.db", 900, key)
    early = other(live, key)
    assert early("raw") == "ok"
    merge.swap_in_corpus(new, live)
    mine = connect(live, key=key)
    try:
        mine.execute("INSERT INTO notes VALUES ('mine')")  # the new library's log is there to be joined
        mine.commit()
        assert "locked" in early("sql INSERT INTO notes VALUES ('early')")
        mine.execute("INSERT INTO notes VALUES ('mine')")
        mine.commit()
    finally:
        mine.close()
    _whole(live, 902, key)


# --------------------------------------------------------------------------- #
#  the lock cannot be had: nothing is changed
# --------------------------------------------------------------------------- #
@_POSIX
@pytest.mark.parametrize("peek", [False, True], ids=["its-locks-in-the-file", "its-locks-in-the-index-only"])
def test_a_swap_is_refused_while_another_program_uses_the_library_and_changes_nothing(tmp_path, other, peek):
    live, new = _store(tmp_path / "live.db", 300), _store(tmp_path / "new.db", 900)
    there = other(live)
    there("open")
    there("sql INSERT INTO notes VALUES ('its own')")
    if peek:
        there("peek")
    before = _bytes(live)
    assert set(before) == {"", "-wal", "-shm"}
    assert shut_out.used_by_another_process(live) is True
    generation = library_generation.current()
    with pytest.raises(shut_out.LibraryOpenElsewhere) as refused:
        merge.swap_in_corpus(new, live)
    assert str(refused.value) == shut_out.OPEN_ELSEWHERE
    assert _bytes(live) == before and new.exists()
    assert library_generation.valid(generation), "the connections of this app go on"
    assert there("sql INSERT INTO notes VALUES ('goes on')") == "[]", "and so does the other program"
    there("close")
    assert shut_out.used_by_another_process(live) is False
    merge.swap_in_corpus(new, live)
    _whole(live, 900)


@_POSIX
def test_the_lock_goes_back_when_the_check_refuses_and_the_other_program_can_work(tmp_path, other):
    live, new = _store(tmp_path / "live.db", 300), _store(tmp_path / "new.db", 900)

    def refuse():
        raise ValueError("no")

    with pytest.raises(ValueError):
        merge.swap_in_corpus(new, live, check=refuse)
    late = other(live)
    late("open")
    assert late("sql INSERT INTO notes VALUES ('late')") == "[]"
    late("close")
    _whole(live, 301)


@_POSIX
def test_a_check_that_closes_our_own_connection_drops_the_lock_and_the_swap_takes_it_again(tmp_path, other):
    """RED WITHOUT ``again``: the opener after the check is let in."""
    live, new = _store(tmp_path / "live.db", 300), _store(tmp_path / "new.db", 900)
    watch, there = connect(live), other(live)
    watch.execute("SELECT count(*) FROM notes").fetchone()

    def check():
        watch.close()
        there("open")
        assert there("sql SELECT count(*) FROM notes") == "[(300,)]"

    with pytest.raises(shut_out.LibraryOpenElsewhere):
        merge.swap_in_corpus(new, live, check=check)
    there("close")
    _whole(live, 300)


def test_our_own_open_connection_does_not_look_like_another_program(tmp_path):
    live = _store(tmp_path / "live.db", 3)
    con = connect(live)
    try:
        con.execute("SELECT count(*) FROM notes").fetchone()
        assert shut_out.used_by_another_process(live) is False
        with shut_out.others_shut_out(live) as held:
            held.again()
        con.execute("INSERT INTO notes VALUES ('still works')")
        con.commit()
    finally:
        con.close()
    _whole(live, 4)


def test_a_file_that_is_not_there_shuts_nobody_out(tmp_path):
    with shut_out.others_shut_out(tmp_path / "none.db") as held:
        held.again()
    assert shut_out.used_by_another_process(tmp_path / "none.db") is False


@_POSIX
def test_a_file_that_cannot_be_opened_or_locked_is_refused(tmp_path, monkeypatch):
    live = _store(tmp_path / "live.db", 3)
    monkeypatch.setattr(shut_out, "_take", lambda fd: False)  # a drive that gives no locks
    with pytest.raises(shut_out.LibraryOpenElsewhere), shut_out.others_shut_out(live):
        pytest.fail("never entered")

    def denied(*_a, **_k):
        raise PermissionError(13, "no")

    monkeypatch.setattr(shut_out, "_descriptor_locked", denied)
    with pytest.raises(shut_out.LibraryOpenElsewhere), shut_out.others_shut_out(live):
        pytest.fail("never entered")


@_POSIX
def test_the_replaced_file_is_let_go_after_its_time_and_a_kept_one_is_not_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(shut_out, "KEEP_S", 0.3)
    live, new = _store(tmp_path / "live.db", 3), _store(tmp_path / "new.db", 5)
    with shut_out.others_shut_out(live):
        pass
    kept = shut_out._PARKED[shut_out._key(live)]
    os.fstat(kept)  # still open: closing it would drop the locks of our own connections
    merge.swap_in_corpus(new, live)
    assert any(fd == kept for fd, _until, _key in shut_out._KEPT), "the same descriptor now guards the replaced file"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not any(fd == kept for fd, _until, _key in shut_out._KEPT):
            break
        time.sleep(0.05)
    assert not any(fd == kept for fd, _until, _key in shut_out._KEPT)


def test_a_log_that_appears_right_before_the_replace_is_never_left_beside_the_new_file(tmp_path, monkeypatch):
    """What Windows relies on, where the lock step does nothing: played by a log written there by hand."""
    monkeypatch.setattr(shut_out, "others_shut_out", _nobody_shut_out)
    live, new = _store(tmp_path / "live.db", 3), _store(tmp_path / "new.db", 5)
    real = merge._clear_stale_side_files

    def then_a_log(target, **kw):
        real(target, **kw)
        Path(str(target) + "-wal").write_bytes(b"another program's log")

    monkeypatch.setattr(merge, "_clear_stale_side_files", then_a_log)
    with pytest.raises(shut_out.LibraryOpenElsewhere):
        merge.swap_in_corpus(new, live)
    assert Path(str(live) + "-wal").read_bytes() == b"another program's log" and new.exists()


def _nobody_shut_out(_path, **_kw):
    from contextlib import nullcontext

    return nullcontext(shut_out.Held(None))


# --------------------------------------------------------------------------- #
#  what the descriptors kept open must never do (the reads of the first version)
# --------------------------------------------------------------------------- #
def _in_a_thread(fn):
    out: list = []
    t = threading.Thread(target=lambda: out.append(fn()))
    t.start()
    t.join(20)
    return out[0]


@_POSIX
def test_a_look_from_another_thread_right_after_the_replace_leaves_the_lock_in_place(tmp_path, monkeypatch, other):
    """The import dialog's status looks while the swap runs: the replaced file has no name then, and its descriptor was closed as a
    deleted file's, which let the early program in and left the new library's own number in the keeper."""
    live, new = _store(tmp_path / "live.db", 300), _store(tmp_path / "new.db", 900)
    early, looked = other(live), []
    early("raw")
    real = merge._flush_live_corpus_parent

    def flush(target):  # the replace has happened, the lock's end has not
        looked.append(_in_a_thread(lambda: shut_out.used_by_another_process(target)))
        real(target)

    monkeypatch.setattr(merge, "_flush_live_corpus_parent", flush)
    merge.swap_in_corpus(new, live)
    assert looked == [False]
    mine = connect(live)
    try:
        mine.execute("INSERT INTO notes VALUES ('mine')")
        mine.commit()
        assert "locked" in early("sql INSERT INTO notes VALUES ('early')")
    finally:
        mine.close()
    late = other(live)
    late("open")
    assert late("sql SELECT count(*) FROM notes") == "[(901,)]", "nobody is locked out of the new library"
    late("close")
    with shut_out.others_shut_out(live):
        pass
    _whole(live, 901)
    assert shut_out._USED == {}


@_POSIX
def test_a_number_that_was_handed_on_is_neither_locked_nor_closed(tmp_path, monkeypatch):
    live, foreign = _store(tmp_path / "live.db", 3), tmp_path / "foreign"
    foreign.write_bytes(b"x")
    with shut_out.others_shut_out(live):
        pass
    key = shut_out._key(live)
    number = shut_out._PARKED[key]
    os.close(number)  # closed by other code, and the number given to another file
    taken = os.open(foreign, os.O_RDWR)
    if taken != number:
        os.dup2(taken, number)
        os.close(taken)
    try:
        assert str(number) not in shut_out.descriptor_numbers()
        with shut_out.others_shut_out(live):
            assert shut_out._PARKED[key] != number
        os.fstat(number)
        monkeypatch.setattr(shut_out, "_KEPT", [(number, 0.0, key)])
        shut_out.erase_kept()
        shut_out.let_go_deleted()
        assert os.pread(number, 1, 0) == b"x"
    finally:
        os.close(number)


@_POSIX
def test_a_store_that_was_looked_at_or_refused_is_not_counted_as_open_here(tmp_path, other):
    from src import sqlite_opens

    live = _store(tmp_path / "live.db", 3)
    there = other(live)
    there("open")
    there("sql SELECT count(*) FROM notes")
    with pytest.raises(shut_out.LibraryOpenElsewhere), shut_out.others_shut_out(live):
        pass
    there("close")
    st = os.stat(live)
    assert sqlite_opens._held_by_a_descriptor({(st.st_dev, st.st_ino)}) is False


@_POSIX
def test_a_file_nobody_may_write_is_still_replaced_and_still_refused_while_it_is_read(tmp_path, monkeypatch, other):
    """No lock for writing can be taken on it, and no program of this account can write it either."""
    live, new = _store(tmp_path / "live.db", 3), _store(tmp_path / "new.db", 5)
    real = os.open

    def read_only(path, flags, *a, **k):
        if flags & os.O_RDWR and str(path) == str(live):
            raise PermissionError(13, "Permission denied")
        return real(path, flags, *a, **k)

    scope_os(monkeypatch, shut_out, open=read_only)
    there = other(live)
    there("open")
    there("sql SELECT count(*) FROM notes")
    with pytest.raises(shut_out.LibraryOpenElsewhere):
        merge.swap_in_corpus(new, live)
    there("close")
    merge.swap_in_corpus(new, live)
    _whole(live, 5)


@_POSIX
def test_only_ordinary_files_are_opened(tmp_path):
    live, elsewhere = _store(tmp_path / "live.db", 3), tmp_path / "elsewhere"
    elsewhere.write_bytes(b"x")
    index = Path(str(live) + "-shm")
    index.symlink_to(elsewhere)
    assert shut_out.used_by_another_process(live) is False
    assert shut_out._key(elsewhere) not in shut_out._PARKED
    index.unlink()
    os.mkfifo(index)
    assert shut_out.used_by_another_process(live) is False
    assert shut_out._key(index) not in shut_out._PARKED


@_POSIX
def test_the_erase_reaches_a_replaced_library_and_lets_it_go(tmp_path):
    from src.safety.crypto_erase import quick_crypto_erase

    live, new = _store(tmp_path / "live.db", 300, _KEY), _store(tmp_path / "new.db", 5, _KEY)
    start = live.read_bytes()[:4096]
    merge.swap_in_corpus(new, live)
    fd, _until, _file = shut_out._KEPT[-1]
    mine = os.dup(fd)  # to read what became of it
    try:
        assert os.pread(mine, 4096, 0) == start
        data = tmp_path / "data"
        data.mkdir()
        quick_crypto_erase(True, data_dir=data)
        assert os.pread(mine, 4096, 0) != start and not shut_out._KEPT
    finally:
        os.close(mine)


def _erase(tmp_path):
    from src.safety.crypto_erase import quick_crypto_erase

    data = tmp_path / "data"
    data.mkdir()
    return quick_crypto_erase(True, data_dir=data)


@_POSIX
def test_an_erase_in_the_moment_of_the_replace_reaches_the_replaced_library(tmp_path, monkeypatch):
    live, new = _store(tmp_path / "live.db", 300, _KEY), _store(tmp_path / "new.db", 5, _KEY)
    start, mine, real = live.read_bytes()[:4096], os.open(live, os.O_RDONLY), merge._flush_live_corpus_parent

    def flush(target):  # the replace has happened, the lock's end has not
        _erase(tmp_path)
        real(target)

    monkeypatch.setattr(merge, "_flush_live_corpus_parent", flush)
    try:
        merge.swap_in_corpus(new, live)
        assert os.pread(mine, 4096, 0) != start
    finally:
        os.close(mine)


@_POSIX
def test_a_replace_that_ends_after_the_erase_looked_overwrites_its_own_file(tmp_path, monkeypatch):
    from src import paths

    live, new = _store(tmp_path / "live.db", 300, _KEY), _store(tmp_path / "new.db", 5, _KEY)
    start, mine, real = live.read_bytes()[:4096], os.open(live, os.O_RDONLY), merge._flush_live_corpus_parent
    monkeypatch.setattr(merge, "_flush_live_corpus_parent",
                        lambda t: (monkeypatch.setattr(paths, "_ERASED", (str(tmp_path / "erased"),)), real(t)))
    try:
        merge.swap_in_corpus(new, live)
        assert os.pread(mine, 4096, 0) != start
    finally:
        os.close(mine)


def test_the_erase_never_waits_for_a_look_that_does_not_end(tmp_path, monkeypatch):
    """A drive that stops answering holds the look, and with it this module's lock: the erase goes on without it, also where it asks
    whether the library was read under its key, before the first key goes."""
    from src.api import unlock
    from src.safety.crypto_erase import quick_crypto_erase

    data = tmp_path / "data"
    data.mkdir()
    live = _store(data / "open_omniscience.db", 30, _KEY)
    start = live.read_bytes()[:16]
    monkeypatch.setattr(unlock, "main_db_path", lambda: live)
    mine = connect(live, key=_KEY, check_same_thread=False)
    mine.execute("SELECT count(*) FROM notes").fetchone()
    copy = os.open(live, os.O_RDONLY) if os.name == "posix" else None
    done: list = []
    t = threading.Thread(target=lambda: done.append(quick_crypto_erase(True, data_dir=data)), daemon=True)
    try:
        with shut_out._LOCK:
            t.start()
            t.join(15)
            assert done, "the erase waited"
        if copy is not None:
            assert os.pread(copy, 16, 0) != start, "the salt is gone"
    finally:
        t.join(30)
        mine.close()
        if copy is not None:
            os.close(copy)


@_POSIX
def test_nothing_is_closed_once_an_erase_has_begun(tmp_path, monkeypatch):
    """The erase locks the files it removed; a close of any descriptor of this process on one of them would drop that lock."""
    from src import paths

    monkeypatch.setattr(shut_out, "KEEP_S", 0.0)
    parked, live, new = _store(tmp_path / "parked.db", 3), _store(tmp_path / "live.db", 3), _store(tmp_path / "new.db", 5)
    assert shut_out.used_by_another_process(parked) is False
    number = shut_out._PARKED[shut_out._key(parked)]
    monkeypatch.setattr(paths, "_ERASED", (str(tmp_path / "erased"),))
    parked.unlink()
    merge.swap_in_corpus(new, live)
    fd = shut_out._KEPT[-1][0]
    time.sleep(0.4)
    shut_out.used_by_another_process(live)
    os.fstat(number), os.fstat(fd)
    shut_out.let_go_deleted()  # the erase is over
    for gone in (number, fd):
        with pytest.raises(OSError):
            os.fstat(gone)


@_POSIX
def test_a_caller_that_read_the_replaced_file_locks_it_again_at_once(tmp_path, monkeypatch, other):
    live, new, old = _store(tmp_path / "live.db", 3), _store(tmp_path / "new.db", 5), tmp_path / "old.db"
    os.link(live, old)  # it keeps a name, as a safety copy
    early = other(live)
    early("raw")
    monkeypatch.setattr(shut_out, "_AGAIN_S", 5.0)  # the keeper alone would be late
    merge.swap_in_corpus(new, live)
    time.sleep(0.3)  # the keeper's first round is over
    old.read_bytes()
    shut_out.lock_again()
    assert "locked" in early("sql SELECT count(*) FROM notes")


@_POSIX
def test_a_room_check_waits_for_the_space_of_a_replaced_library(tmp_path, monkeypatch):
    from src.backup import artifact, folder_backup

    shut_out.let_go_deleted()
    monkeypatch.setattr(shut_out, "KEEP_S", 0.5)
    live, new = _store(tmp_path / "live.db", 3), _store(tmp_path / "new.db", 5)
    merge.swap_in_corpus(new, live)
    monkeypatch.setattr(folder_backup, "free_bytes", lambda _p: 1 if shut_out._KEPT else 100)
    artifact.preflight_free_space(tmp_path, 50, what="restore", suggest_volume=False)
    assert not shut_out._KEPT and shut_out.wait_for_space(tmp_path, 1) is False


# --------------------------------------------------------------------------- #
#  the encryption, the repair, the rebuilds
# --------------------------------------------------------------------------- #
@_POSIX
@pytest.mark.parametrize("library", [True, False], ids=["library", "another-store"])
def test_the_encryption_is_refused_while_another_program_uses_the_file(tmp_path, monkeypatch, other, library):
    live = _store(tmp_path / "live.db", 30)
    there = other(live)
    real = encrypt_tool._link_retired
    before: list[dict[str, str]] = []

    def opened_during_the_export(*a, **k):
        there("open")
        there("sql SELECT count(*) FROM notes")
        before.append(_bytes(live))
        return real_exists(*a, **k)

    real_exists = encrypt_tool._retired_name  # asked right before the window
    monkeypatch.setattr(encrypt_tool, "_retired_name", opened_during_the_export)
    with pytest.raises(encrypt_tool.EncryptToolError) as refused:
        encrypt_tool.encrypt_database(live, _KEY, library=library)
    said = encrypt_tool.HELD_UNTOUCHED if library else "live.db is in use by another connection; it stays unencrypted and is tried again at the next unlock"
    assert str(refused.value) == said
    assert before and _bytes(live) == before[0] and encrypt_tool._link_retired is real
    assert len(list(tmp_path.glob("pre-encrypt-*"))) == (1 if library else 0), "a plaintext copy is kept only where the words name it"
    there("close")
    _whole(live, 30)


@_POSIX
@pytest.mark.parametrize("library", [True, False], ids=["library", "another-store"])
def test_an_encryption_looks_for_another_program_before_it_makes_a_plaintext_copy(tmp_path, other, library):
    live = _store(tmp_path / "live.db", 30)
    there = other(live)
    there("open")
    there("sql SELECT count(*) FROM notes")
    before = sorted(os.listdir(tmp_path))
    with pytest.raises(encrypt_tool.EncryptToolError) as refused:
        encrypt_tool.encrypt_database(live, _KEY, library=library)
    assert (str(refused.value) == shut_out.OPEN_ELSEWHERE) is library
    assert sorted(os.listdir(tmp_path)) == before


@_POSIX
def test_a_program_that_first_reads_after_the_encryption_changes_nothing(tmp_path, other):
    live = _store(tmp_path / "live.db", 30)
    early = other(live)
    early("raw")
    assert encrypt_tool.encrypt_database(live, _KEY, library=True)["encrypted"] is True
    mine = connect(live, key=_KEY)
    try:
        mine.execute("INSERT INTO notes VALUES ('mine')")  # the encrypted file's log is there to be joined
        mine.commit()
        assert "locked" in early("sql INSERT INTO notes VALUES ('early')")
    finally:
        mine.close()
    _whole(live, 31, _KEY)


@_POSIX
def test_a_program_that_first_reads_after_a_lane_was_rebuilt_cannot_join_its_log(data_dir, other):  # noqa: F811
    path = _old_lane("law")
    early = other(path, _LANE_KEY)
    early("raw")
    early("sql PRAGMA cipher_page_size = 4096")  # as the old file was written; still nothing read
    rebuild.run("have_backup", None, "law")
    mine = connect(path)
    try:
        mine.execute("CREATE TABLE mine(x)")
        mine.commit()
        assert "locked" in early("sql SELECT count(*) FROM lane_meta")
    finally:
        mine.close()
    con = connect(path)
    try:
        assert con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    finally:
        con.close()


@_POSIX
def test_a_program_that_opens_a_lane_right_before_its_replace_is_told_it_is_locked(data_dir, monkeypatch, other):  # noqa: F811
    from src.versioned import store

    path = _old_lane("law")
    late, said, real = other(path, _LANE_KEY), [], store.quiet

    def quiet(kind):  # asked again right before the name moves
        if any("rebuild-" in p.name and p.name != path.name and p.stat().st_nlink == 2 for p in data_dir.iterdir()):
            said.append((late("raw"), late("sql PRAGMA cipher_page_size = 4096"), late("sql SELECT count(*) FROM lane_meta"))[-1])
        return real(kind)

    monkeypatch.setattr(store, "quiet", quiet)
    rebuild.run("have_backup", None, "law")
    assert said and "locked" in said[0], said


@_POSIX
def test_repair_and_rebuild_say_who_has_the_library(tmp_path):
    """Both catch the refusal in its own words; the swap they share is played above."""
    import inspect

    assert issubclass(shut_out.LibraryOpenElsewhere, library_generation.LibraryBusy)
    assert "Declined(\"writer-busy\", str(busy))" in inspect.getsource(repair._swap)
    switch = inspect.getsource(rebuild._switch)
    assert switch.index("except LibraryOpenElsewhere") < switch.index("except library_generation.LibraryBusy")
    lane = inspect.getsource(rebuild._switch_lane_held)
    assert lane.index("others_shut_out(target)") < lane.index("_switch_lane_name(")
    name = inspect.getsource(rebuild._switch_lane_name)
    assert name.index("again()") < name.index("os.replace(finished, target)")


def test_every_replace_of_a_live_store_is_one_that_shuts_others_out():
    """The five places of the ruling reach a replace of a live name only through these functions; a new one is a decision, not an accident."""
    for module, function in ((merge, "swap_in_corpus"), (rebuild, "_switch_lane_held"), (encrypt_tool, "_export_and_swap")):
        import inspect

        assert "others_shut_out(" in inspect.getsource(getattr(module, function)), function


# --------------------------------------------------------------------------- #
#  the import: told at its start, waited for at its end, stopped at any time
# --------------------------------------------------------------------------- #
_IMPORT = r'''
import json, subprocess, sys, threading, time
sys.path.insert(0, %(repo)r)
import src.backup.merge as M
from src.backup import swap_wait
from src.backup.artifact import read_artifact
from src.backup.merge import run_restore
from src.backup.sqlite_backup import live_db_path
from src.database import shut_out
from src.database.models import Article
from src.database.session import init_db, session_scope

shut_out.WAIT_S = 0.5
mode, artifact, passphrase = sys.argv[1:4]
init_db()
seen, stopped, notes, child = [], [], [], []
from src.backup import own_net
note = own_net.note_activation
own_net.note_activation = lambda *a, **k: (notes.append(1), note(*a, **k))[1]

def open_elsewhere():
    p = subprocess.Popen([sys.executable, "-c", %(other)r, %(repo)r, str(live_db_path()), ""], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    for line in ("open", "sql SELECT count(*) FROM articles"):
        p.stdin.write(line + "\n"); p.stdin.flush(); p.stdout.readline()
    child.append(p)

def later():
    time.sleep(0.2 if mode == "direct-brief" else 2.0)
    if mode.endswith("stop"):
        stopped.append(time.monotonic())
    else:
        child[-1].kill()

def sample():
    while True:
        seen.append(swap_wait.wait_state()); time.sleep(0.05)

def on_stage(name):
    if name == "swap":
        threading.Thread(target=sample, daemon=True).start()
        if not mode.startswith("late") and not mode.startswith("own-writer"):
            open_elsewhere()
            threading.Thread(target=later, daemon=True).start()

if mode == "late-unseen":  # refused for a holder no look sees, then a program is seen for longer than the patience, then unseen again
    M._bounded_patience_s = lambda: 3.0
    real, tries, ends = M.swap_in_corpus, [], []
    def look(_p):
        if len(tries) == 1 and not ends:
            ends.append(time.monotonic() + 3.0)  # not seen at the refusal itself, only from the next look on
            return False
        return bool(ends) and time.monotonic() < ends[0] + 2.0
    shut_out.used_by_another_process = look
    def swap(*a, **k):
        tries.append(1)
        if len(tries) < 3:
            raise shut_out.LibraryOpenElsewhere
        return real(*a, **k)
    M.swap_in_corpus = swap
elif mode.startswith("own-writer"):  # refused every time for a holder no look sees, and our own writer is waited for in every round
    M._bounded_patience_s = lambda: 3.0
    shut_out.used_by_another_process = lambda _p: False
    real_carry, rounds = M._carry_and_swap, []
    def carry(*a, on_busy=None, **k):
        rounds.append(1)
        if len(rounds) > (2 if mode == "own-writer-long" else 6):  # 2 s apart: well past the patience
            return real_carry(*a, on_busy=on_busy, **k)
        real_gate, M._gate_held_by_another = M._gate_held_by_another, lambda: "a save"
        try:
            time.sleep(4.0 if mode == "own-writer-long" and len(rounds) == 2 else 0)
            on_busy()
        finally:
            M._gate_held_by_another = real_gate
        raise shut_out.LibraryOpenElsewhere
    M._carry_and_swap = carry
elif mode.startswith("late"):  # it opens the library only when the swap itself begins
    real = M.swap_in_corpus
    def swap(*a, **k):
        if not child:
            open_elsewhere()
            threading.Thread(target=later, daemon=True).start()
        return real(*a, **k)
    M.swap_in_corpus = swap
if mode == "direct":
    open_elsewhere()
staged = read_artifact(open(artifact, "rb").read(), passphrase=passphrase)
refused, report, stages = None, {}, []
try:
    kw = {} if mode.startswith("direct") else dict(exclusive=True, should_stop=lambda: bool(stopped))
    report = run_restore(staged, commit=True, reindex_imported=False,
                         stage_progress_cb=lambda n: (stages.append(n), mode != "direct" and on_stage(n)), **kw)
except (M.RestoreRefused, M.RestoreAborted) as exc:
    refused = type(exc).__name__ + ": " + str(exc)
ended = time.monotonic()
for p in child: p.kill(); p.wait()
with session_scope() as s:
    imported = s.query(Article).filter(Article.canonical_url == "https://wire.example/B").count()
print(json.dumps({"committed": report.get("committed"), "imported": imported, "refused": refused, "activations": len(notes), "stages": stages,
                  "labels": sorted({l for s in seen if s for l in (s.get("holder_labels") or [])}),
                  "stop_took_s": ended - stopped[0] if stopped else None}), flush=True)
'''


def _import(tmp_path: Path, mode: str) -> dict:
    from tests.test_swap_keeps_finished_import_row819 import _env

    helper = str(_REPO / "tests" / "torture_helper.py")
    src_dir, data, art = tmp_path / "src", tmp_path / "data", tmp_path / "incoming.oobak.ooenc"
    src_dir.mkdir()
    data.mkdir()
    for args, folder in ((["B", "--artifact", str(art), "--passphrase", "row1678-pw"], src_dir), (["A"], data)):
        made = subprocess.run([sys.executable, helper, "build", *args], capture_output=True, text=True, env=_env(folder), timeout=300)
        assert made.returncode == 0, made.stderr[-2000:]
    script = tmp_path / "scenario.py"
    script.write_text(_IMPORT % {"repo": str(_REPO), "other": _OTHER}, encoding="utf-8")
    run = subprocess.run([sys.executable, str(script), mode, str(art), "row1678-pw"], capture_output=True, text=True, env=_env(data), timeout=300)
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_a_program_that_was_waited_out_starts_the_patience_for_an_unseen_one_again(tmp_path):
    """Else the old time still counts, and the next refusal ends the import at once with its merged work lost."""
    out = _import(tmp_path, "late-unseen")
    assert out["refused"] is None and out["committed"] is True and out["imported"] == 1, out


def test_waiting_for_our_own_writer_does_not_start_that_patience_again(tmp_path):
    """Else a save every few hours keeps an import waiting for ever for a program nobody can name."""
    out = _import(tmp_path, "own-writer")
    assert out["refused"] == "RestoreRefused: " + merge.OPEN_ELSEWHERE_REFUSAL and out["imported"] == 0, out


def test_a_long_wait_for_our_own_writer_does_not_use_that_patience_up(tmp_path):
    """The program nobody can name was in the way twice for a moment; the hours between were ours."""
    out = _import(tmp_path, "own-writer-long")
    assert out["refused"] is None and out["committed"] is True and out["imported"] == 1, out


@_POSIX
@pytest.mark.parametrize("mode", ["before", "late"])
def test_an_import_waits_for_the_other_program_and_lands_when_it_is_gone(tmp_path, mode):
    out = _import(tmp_path, mode)
    assert out["refused"] is None and out["committed"] is True and out["imported"] == 1, out
    assert out["labels"] == [swap_wait.HOLDER_LABELS[swap_wait.OTHER_PROGRAM]], out
    assert out["activations"] == 1, "written once, however often the swap goes round"


@_POSIX
def test_a_stop_ends_the_wait_for_the_other_program_with_nothing_written(tmp_path):
    out = _import(tmp_path, "stop")
    assert out["refused"] and out["refused"].startswith("RestoreAborted: stopped before 'swap'"), out
    assert out["imported"] == 0 and out["committed"] is None and out["stop_took_s"] < 2.0, out


@_POSIX
def test_a_stop_after_a_refused_swap_leaves_the_safety_copy_as_it_was(tmp_path):
    """Its record says the library may have changed only once every other program is shut out."""
    out = _import(tmp_path, "late-stop")
    assert out["refused"] and out["refused"].startswith("RestoreAborted: stopped before 'swap'"), out
    assert out["activations"] == 0 and out["imported"] == 0, out


@_POSIX
def test_a_restore_that_cannot_wait_is_not_refused_for_a_program_that_only_looked(tmp_path):
    out = _import(tmp_path, "direct-brief")
    assert out["refused"] is None and out["imported"] == 1, out


@_POSIX
def test_a_restore_that_cannot_wait_says_so_before_the_work(tmp_path):
    out = _import(tmp_path, "direct")
    assert out["refused"] == "RestoreRefused: " + merge.OPEN_ELSEWHERE_REFUSAL, out
    assert out["imported"] == 0 and "swap" not in out["stages"] and not any("merge" in s for s in out["stages"]), out


@pytest.mark.parametrize("there", [True, False])
def test_the_run_says_from_its_start_that_another_program_has_the_library(tmp_path, monkeypatch, there):
    from tests.test_restore_collector_exit import _running_queue

    swap_wait.clear()
    monkeypatch.setattr(shut_out, "_LOOKED", [])
    monkeypatch.setattr(shut_out, "used_by_another_process", lambda _p: there)
    q = _running_queue(tmp_path)
    assert q.status()["library_open_elsewhere"] is there
    q._state = "done"
    assert q.status()["library_open_elsewhere"] is False, "nothing is said when no import runs"


def test_the_words_are_in_the_dialog_and_in_every_language():
    js = (_REPO / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    start = js.index("st.library_open_elsewhere")
    line = js[js.index('t("', start) + 3 : js.index('")', start)]
    for f in sorted((_REPO / "src" / "static" / "locales").glob("*.json")):
        words = json.loads(f.read_text(encoding="utf-8"))
        for sentence in (line, shut_out.OPEN_ELSEWHERE, merge.OPEN_ELSEWHERE_REFUSAL, swap_wait.HOLDER_LABELS[swap_wait.OTHER_PROGRAM]):
            assert words.get(sentence), f"{f.name}: {sentence[:60]}"
            assert f.name == "en.json" or words[sentence] != sentence, f"{f.name}: {sentence[:60]}"


# --------------------------------------------------------------------------- #
#  Windows: "access denied" is also what a replace of an OPEN file is told
# --------------------------------------------------------------------------- #
def _denied() -> OSError:
    exc = PermissionError(13, "Access is denied")
    exc.winerror = 5  # type: ignore[attr-defined]
    return exc


def test_a_denied_replace_of_an_open_file_leaves_with_the_code_of_a_held_one(tmp_path, monkeypatch):
    monkeypatch.setattr(shut_out, "_open_somewhere", lambda _p: True)
    tries = []

    def replace():
        tries.append(1)
        raise _denied()

    with pytest.raises(PermissionError) as raised:
        shut_out.replace_unless_held(replace, tmp_path / "live.db", lambda: None)
    assert merge._file_is_locked(raised.value) and len(tries) == 1


def test_a_denied_replace_with_nobody_there_is_tried_again_and_looks_before_each_try(tmp_path, monkeypatch):
    monkeypatch.setattr(shut_out, "_open_somewhere", lambda _p: False)
    monkeypatch.setattr(shut_out, "_TRY_S", 0.001)
    order, refusals = [], [_denied(), _denied()]

    def replace():
        order.append("try")
        if refusals:
            raise refusals.pop()

    shut_out.replace_unless_held(replace, tmp_path / "live.db", lambda: order.append("look"))
    assert order == ["try", "look", "try", "look", "try"]


def test_a_replace_that_stays_denied_or_fails_otherwise_is_raised_as_it_came(tmp_path, monkeypatch):
    """A folder or file that may not be written is a permission, not a program to close: its code stays, after the short time only."""
    monkeypatch.setattr(shut_out, "_open_somewhere", lambda _p: False)
    monkeypatch.setattr(shut_out, "PASSING_S", 0.05)
    looks = []
    for exc, again in ((_denied(), True), (OSError(5, "input/output error"), False)):
        looks.clear()

        def replace(exc=exc):
            raise exc

        with pytest.raises(OSError) as raised:
            shut_out.replace_unless_held(replace, tmp_path / "live.db", lambda: looks.append(1))
        assert raised.value is exc and not merge._file_is_locked(exc) and bool(looks) is again


@pytest.mark.parametrize("leaves_its_log", [False, True], ids=["saved-and-closed", "died"])
@pytest.mark.parametrize("which", ["library", "store", "import"])
def test_what_a_program_saved_between_two_tries_is_never_lost(tmp_path, monkeypatch, which, leaves_its_log):
    """Windows, made here on every OS: no lock step, the first try denied. The program that was there saved and is gone, so the next try would
    go through: with its log beside the new file, or, when it closed, over a file that holds what it saved. Refused, and the file is whole."""

    @contextmanager
    def nobody_shut_out(_path, *, wait_s=None):
        yield shut_out.Held(None)

    monkeypatch.setattr(shut_out, "others_shut_out", nobody_shut_out)
    monkeypatch.setattr(shut_out, "_open_somewhere", lambda _p: False)
    live, new = _store(tmp_path / "live.db", 30), _store(tmp_path / "new.db", 90)
    saves = "from src.database.connect import connect; import os, sys; c = connect(sys.argv[1]); c.execute(\"INSERT INTO notes VALUES ('x')\"); c.commit(); "
    tries = []

    def replace(a, b, _real=os.replace):
        if Path(b) != live:
            return _real(a, b)
        tries.append(1)
        if len(tries) == 1:
            subprocess.run([sys.executable, "-c", saves + ("os._exit(0)" if leaves_its_log else "c.close()"), str(live)], check=True, cwd=_REPO)
            raise _denied()
        return _real(a, b)

    scope_os(monkeypatch, merge if which == "import" else encrypt_tool, replace=replace)
    with pytest.raises((shut_out.LibraryOpenElsewhere, encrypt_tool.EncryptToolError)):
        if which == "import":
            merge.swap_in_corpus(new, live, handle_wait_s=5.0)
        else:
            encrypt_tool.encrypt_database(live, _KEY, library=which == "library")
    assert len(tries) == 1
    _whole(live, 31)
    assert not list(tmp_path.glob("*.replaced-*")), "no second name of the unencrypted file is left"


def test_what_a_program_saved_into_a_log_that_would_not_go_yet_is_never_lost(tmp_path, monkeypatch):
    """The step before: the first removal of the custody log's own log is refused; its holder saves and dies. That log is not removed."""

    @contextmanager
    def nobody_shut_out(_path, *, wait_s=None):
        Path(str(live) + "-wal").touch()  # a connection that only looked: its log is there, and empty
        yield shut_out.Held(None)

    monkeypatch.setattr(shut_out, "others_shut_out", nobody_shut_out)
    monkeypatch.setattr(encrypt_tool, "SIDE_FILE_PAUSE_S", 0.001)
    live = _store(tmp_path / "live.db", 30)
    tries = []

    def unlink(path, *a, _real=os.unlink, **k):
        if str(path) == str(live) + "-wal":
            tries.append(1)
            if len(tries) == 1:
                saves = "from src.database.connect import connect; import os, sys; c = connect(sys.argv[1]); "
                saves += "c.execute(\"INSERT INTO notes VALUES ('x')\"); c.commit(); os._exit(0)"
                subprocess.run([sys.executable, "-c", saves, str(live)], check=True, cwd=_REPO)
                exc = PermissionError(13, "in use")
                exc.winerror = 32  # type: ignore[attr-defined]
                raise exc
        return _real(path, *a, **k)

    scope_os(monkeypatch, encrypt_tool, unlink=unlink)
    with pytest.raises(encrypt_tool.EncryptToolError):
        encrypt_tool.encrypt_database(live, _KEY, library=False)
    assert len(tries) == 1
    _whole(live, 31)


def test_a_file_that_cannot_be_looked_at_is_not_taken_for_unchanged(tmp_path, monkeypatch):
    live = _store(tmp_path / "live.db", 3)
    was = shut_out.seen_as(live)
    assert shut_out.still_as(live, was) and shut_out.still_as(tmp_path / "none", None)

    def refused(*_a, **_k):
        raise PermissionError(13, "no")

    scope_os(monkeypatch, shut_out, stat=refused)
    assert not shut_out.still_as(live, was) and not shut_out.still_as(live, shut_out.seen_as(live))


def test_the_three_replaces_of_a_live_store_ask_who_holds_it():
    import inspect

    for module, function in ((merge, "_replace_live_corpus"), (rebuild, "_switch_lane_name"), (encrypt_tool, "_export_and_swap")):
        assert "replace_unless_held(lambda: os.replace(" in inspect.getsource(getattr(module, function)), function


@pytest.mark.skipif(os.name == "posix", reason="Windows refuses to replace an open file; POSIX does not")
def test_windows_an_open_library_is_said_to_be_open_and_is_replaced_once_it_is_closed(tmp_path):
    live, new = _store(tmp_path / "live.db", 3), _store(tmp_path / "new.db", 5)
    with open(live, "rb"):
        with pytest.raises(PermissionError) as raised:
            shut_out.replace_unless_held(lambda: os.replace(new, live), live, lambda: None)
        assert merge._file_is_locked(raised.value)
    shut_out.replace_unless_held(lambda: os.replace(new, live), live, lambda: None)
    _whole(live, 5)


# --------------------------------------------------------------------------- #
#  the stress test: a second program opens, writes and closes all the time
# --------------------------------------------------------------------------- #
_BUSY = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from src.database.connect import connect
print("on", flush=True)
while True:
    try:
        con = connect(sys.argv[2], key=sys.argv[3] or None, timeout=0.05)
        try:
            con.execute("INSERT INTO other VALUES (1)"); con.commit()
        finally:
            con.close()
    except Exception:
        pass
    time.sleep(0.2)
"""


@pytest.mark.parametrize("key", [None, _KEY], ids=["plain", "encrypted"])
def test_many_swaps_beside_a_program_that_never_rests(tmp_path, monkeypatch, key):
    monkeypatch.setattr(shut_out, "WAIT_S", 10.0)
    live = tmp_path / "live.db"

    def make(path: Path, n: int) -> Path:
        _store(path, 50 + n, key)
        con = connect(path, key=key)
        con.execute("CREATE TABLE other(x)")
        con.commit()
        con.close()
        return path

    make(live, 0)
    busy = [
        subprocess.Popen([sys.executable, "-c", _BUSY, str(_REPO), str(live), key or ""], stdout=subprocess.PIPE, text=True) for _ in range(2)
    ]
    done = 0
    try:
        for one in busy:
            assert one.stdout and one.stdout.readline().strip() == "on"
        for n in range(1, 26):
            new = make(tmp_path / f"new{n}.db", n)
            deadline = time.monotonic() + 60
            while True:
                try:
                    merge.swap_in_corpus(new, live, handle_wait_s=10.0)
                    break
                except shut_out.LibraryOpenElsewhere:  # honest: refused, and the caller comes back
                    assert time.monotonic() < deadline
                except OSError as exc:
                    if not merge._file_is_locked(exc) or time.monotonic() >= deadline:
                        raise
            con = connect(live, key=key, timeout=20)
            try:
                assert con.execute("SELECT count(*) FROM notes").fetchone()[0] == 50 + n, f"swap {n}"
                assert con.execute("PRAGMA integrity_check").fetchall() == [("ok",)], f"swap {n}"
            finally:
                con.close()
            done += 1
    finally:
        for one in busy:
            one.kill()
            one.wait(20)
            if one.stdout:
                one.stdout.close()
    assert done == 25 and threading.current_thread() is threading.main_thread()


@_POSIX
def test_a_room_check_does_not_wait_where_the_replaced_file_is_too_small_to_help(tmp_path):
    shut_out.let_go_deleted()
    live, new = _store(tmp_path / "live.db", 3), _store(tmp_path / "new.db", 5)
    merge.swap_in_corpus(new, live)
    held = shut_out._space_held(os.stat(tmp_path).st_dev)
    assert held >= 8192
    began = time.monotonic()
    assert shut_out.wait_for_space(tmp_path, held + 1) is False
    assert time.monotonic() - began < 5


@_POSIX
@pytest.mark.parametrize("key", [None, _KEY], ids=["plain", "encrypted"])
@pytest.mark.parametrize("when", ["before-the-replace", "in-the-check"])
def test_a_program_that_came_in_and_lost_its_own_lock_is_still_seen(tmp_path, monkeypatch, other, key, when):
    """One of our old connections closes, which drops our lock; the other program opens the library then, and reads its first bytes, which
    drops ITS lock in the main file. Only the log's index still shows it."""
    live, new = _store(tmp_path / "live.db", 30, key), _store(tmp_path / "new.db", 90, key)
    late, real = other(live, key), merge._clear_stale_side_files

    def slips_in():
        open(live, "rb").close()
        late("open")
        assert late("sql SELECT count(*) FROM notes") == "[(30,)]"
        late("peek")

    if when == "before-the-replace":
        monkeypatch.setattr(merge, "_clear_stale_side_files", lambda *a, **k: (real(*a, **k), slips_in()))
    with pytest.raises(shut_out.LibraryOpenElsewhere):
        merge.swap_in_corpus(new, live, check=slips_in if when == "in-the-check" else None)
    assert late("sql INSERT INTO notes VALUES ('late')").startswith("[")
    late("close")
    _whole(live, 31, key)


@_POSIX
def test_a_refused_step_leaves_no_lock_on_a_store_nothing_here_has_open(tmp_path, other):
    """A shared one left behind stops the writers of a store without a write-ahead log, and reads as a program that is there."""
    live = tmp_path / "live.db"
    con = connect(live)
    con.execute("PRAGMA journal_mode=DELETE").fetchall()
    con.execute("CREATE TABLE notes(x)")
    con.commit()
    con.close()
    with shut_out.others_shut_out(live):
        pass
    there = other(live)
    there("raw")
    assert there("sql INSERT INTO notes VALUES (1)").startswith("[")
    mine = connect(live)  # with a connection of ours the shared lock stays: it is what that connection counts on
    try:
        mine.execute("BEGIN")
        mine.execute("SELECT count(*) FROM notes").fetchone()
        with shut_out.others_shut_out(live):
            pass
        assert "locked" in there("sql INSERT INTO notes VALUES (2)")
    finally:
        mine.close()


@_POSIX
def test_a_connection_that_opens_while_the_lock_is_given_back_keeps_its_own(tmp_path, monkeypatch, other):
    from src.database import connect as connect_module

    live = _store(tmp_path / "live.db", 3)
    mine, real = [], connect_module._descriptors_on

    def count(ident):  # the open began before the count, and its descriptor comes after it
        n, began = real(ident), connect_module._hdr_gen
        mine.append(connect(live))
        mine[0].execute("SELECT count(*) FROM notes").fetchone()
        connect_module._hdr_gen = began  # its open was counted when it began, before the count
        return n

    monkeypatch.setattr(connect_module, "_descriptors_on", count)
    monkeypatch.setattr(connect_module, "_opening_now_locked", lambda: not mine)
    with shut_out.others_shut_out(live):
        pass
    monkeypatch.undo()
    probe = subprocess.run([sys.executable, "-c", (
        "import fcntl,os,struct,sys; f=os.open(sys.argv[1],os.O_RDWR);"
        "fcntl.lockf(f,fcntl.LOCK_EX|fcntl.LOCK_NB,510,0x40000002)"), str(live)], capture_output=True, text=True)
    for con in mine:
        con.close()
    assert probe.returncode != 0, "another process could take the lock that connection counts on"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="read from /proc")
def test_a_deleted_file_that_was_only_looked_at_gives_its_space_back(tmp_path):
    from src.database import connect as connect_module

    live = _store(tmp_path / "live.db", 3, _KEY)
    assert connect_module.is_encrypted_file(live) is True and shut_out.used_by_another_process(live) is False
    live.unlink()
    assert shut_out.wait_for_space(tmp_path, 1) is False
    open_here = []
    for n in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):
            open_here.append(os.readlink(f"/proc/self/fd/{n}"))
    assert [n for n in open_here if n.startswith(str(tmp_path)) and n.endswith("(deleted)")] == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="read from /proc")
def test_the_space_is_really_given_back_when_the_header_of_the_library_was_read(tmp_path, monkeypatch):
    from src.database import connect as connect_module
    from src.database import store_pins

    monkeypatch.setattr(shut_out, "KEEP_S", 1.0)
    live, new = _store(tmp_path / "live.db", 300, _KEY), _store(tmp_path / "new.db", 5, _KEY)
    monkeypatch.setattr(store_pins, "PINNED", {str(live.resolve())})
    assert connect_module.is_encrypted_file(live) is True  # its reader stays on the file while it is the library
    merge.swap_in_corpus(new, live)
    assert connect_module.is_encrypted_file(live) is True
    assert shut_out.wait_for_space(tmp_path, 1) is True
    open_here = []
    for n in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):
            open_here.append(os.readlink(f"/proc/self/fd/{n}"))
    assert [n for n in open_here if n.startswith(str(tmp_path)) and n.endswith("(deleted)")] == []


@_POSIX
def test_the_header_reader_of_the_new_file_goes_while_the_old_one_is_still_locked(tmp_path, other):
    """The kept descriptor is no connection, so it holds no reader of the NEW file; one of the old file stays, or its close would drop
    the lock."""
    from src.database import connect as connect_module

    live, new = _store(tmp_path / "live.db", 30, _KEY), _store(tmp_path / "new.db", 5, _KEY)
    early = other(live, _KEY)
    early("raw")
    old = shut_out._key(live)
    with connect_module.store_reader(live):  # a reader that is in use over the replace
        merge.swap_in_corpus(new, live)
    assert connect_module.is_encrypted_file(live) is True
    assert shut_out._key(live) not in connect_module._hdr_fds and old in connect_module._hdr_fds
    time.sleep(0.02)
    mine = connect(live, key=_KEY)
    try:
        mine.execute("INSERT INTO notes VALUES ('mine')")
        mine.commit()
        assert "locked" in early("sql SELECT count(*) FROM notes")
    finally:
        mine.close()


@_POSIX
def test_a_swap_that_falls_between_the_sweeps_looks_keeps_its_lock(tmp_path, monkeypatch, other):
    """The sweep lists this module's descriptors, then everybody's: a swap begun after both is in neither, and only the last question,
    right before the close, names the file it holds."""
    from src.database import connect as connect_module

    live, new = _store(tmp_path / "live.db", 30, _KEY), _store(tmp_path / "new.db", 5, _KEY)
    early = other(live, _KEY)
    early("raw")
    old = shut_out._key(live)
    with connect_module.store_reader(live):
        merge.swap_in_corpus(new, live)
    real, asked = shut_out.held_files, []
    monkeypatch.setattr(shut_out, "held_files", lambda: (asked.append(1), real() if len(asked) > 1 else {})[1])
    monkeypatch.setattr(connect_module, "_foreign_fd_keys", lambda _ours: set())
    connect_module._sweep()
    assert len(asked) == 2 and old in connect_module._hdr_fds
    assert "locked" in early("sql SELECT count(*) FROM notes")


@_POSIX
def test_a_stop_ends_the_wait_for_space(tmp_path):
    live, new = _store(tmp_path / "live.db", 3), _store(tmp_path / "new.db", 5)
    merge.swap_in_corpus(new, live)
    began = time.monotonic()
    shut_out.wait_for_space(tmp_path, 1, lambda: True)
    assert time.monotonic() - began < 5


def test_the_windows_question_is_asked_rarely(monkeypatch):
    """Each one writes to the system's event log, and a wait can last hours."""
    asked: list[object] = []
    monkeypatch.setattr(shut_out, "_windows_others", lambda p: bool(asked.append(p)) or True)
    monkeypatch.setattr(shut_out, "_WINDOWS_LOOKED", [])
    assert [shut_out._windows_look("a") for _ in range(50)] == [True] * 50
    assert len(asked) == 1


def test_settings_brought_over_before_a_wait_stay_counted(tmp_path, monkeypatch):
    """The first try carried them, so the second finds nothing left to carry; the report must not say none were."""
    rounds = iter([{"carried": 4, "of": 9}, {"carried": 1, "of": 9}])
    monkeypatch.setattr(merge, "_carry_live_settings", lambda _w: next(rounds))
    refusals = iter([shut_out.LibraryOpenElsewhere()])

    def swap(*_a, **_k):
        for exc in refusals:
            raise exc

    monkeypatch.setattr(merge, "swap_in_corpus", swap)
    report: dict = {}
    with pytest.raises(shut_out.LibraryOpenElsewhere):
        merge._carry_and_swap(tmp_path / "w.db", tmp_path / "live.db", report, comes_back=True)
    merge._carry_and_swap(tmp_path / "w.db", tmp_path / "live.db", report, comes_back=True)
    assert report["settings_carry"] == {"carried": 5, "of": 9}
