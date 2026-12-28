"""Row 1678 (R1261): no other process is on a database file while another file takes its name, at each of the places that replace one.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The other program is a real process in every test: SQLite's locks are between processes. The two ways of the damage are played with the
opener right between the log's removal and the replace, and with one that opened before the replace and first reads after it; without the
lock both leave a new library that cannot be read ("database disk image is malformed", measured on Linux, encrypted and plain).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from src.backup import merge, swap_wait
from src.database import encrypt_tool, library_generation, rebuild, repair, shut_out
from src.database.connect import connect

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
    monkeypatch.setattr(shut_out, "WAIT_S", 0.4)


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

    monkeypatch.setattr(shut_out, "_descriptor", denied)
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
    assert any(fd == kept for fd, _until in shut_out._KEPT), "the same descriptor now guards the replaced file"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not any(fd == kept for fd, _until in shut_out._KEPT):
            break
        time.sleep(0.05)
    assert not any(fd == kept for fd, _until in shut_out._KEPT)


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
    said = shut_out.OPEN_ELSEWHERE if library else "live.db is in use by another connection; it stays unencrypted and is tried again at the next unlock"
    assert str(refused.value) == said
    assert before and _bytes(live) == before[0] and encrypt_tool._link_retired is real
    there("close")
    _whole(live, 30)


@_POSIX
def test_a_program_that_first_reads_after_the_encryption_changes_nothing(tmp_path, other):
    live = _store(tmp_path / "live.db", 30)
    early = other(live)
    early("open")
    assert encrypt_tool.encrypt_database(live, _KEY, library=True)["encrypted"] is True
    assert early("sql INSERT INTO notes VALUES ('early')").startswith("error")
    _whole(live, 30, _KEY)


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
    time.sleep(2.0)
    if mode == "stop":
        stopped.append(time.monotonic())
    else:
        child[-1].kill()

def sample():
    while True:
        seen.append(swap_wait.wait_state()); time.sleep(0.05)

def on_stage(name):
    if name == "swap":
        threading.Thread(target=sample, daemon=True).start()
        if mode != "late":
            open_elsewhere()
            threading.Thread(target=later, daemon=True).start()

if mode == "late":  # it opens the library only when the swap itself begins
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
    kw = {} if mode == "direct" else dict(exclusive=True, should_stop=lambda: bool(stopped))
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
