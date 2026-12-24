"""Row 1336: a second start on a data folder whose server is running leaves that server's session records alone.

A stand-in process holds the claim (it is a real, live, other process; no server is needed for the record keeping), and one test starts the real ``serve`` twice.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from src.monitoring import forensics, native_inflight, session_claim, session_history, session_hwm
from src.safety import process_owner

ROOT = Path(__file__).resolve().parents[1]

HOLDER = """
import sys, time
from src.monitoring import forensics
if sys.argv[1] == "claim-only":
    forensics.claim_session("127.0.0.1", 8000)
else:
    forensics.claim_session("127.0.0.1", 8000)
    forensics.record_session_start()
if sys.argv[1] == "closing":
    forensics.record_shutdown_phase("shutting-down", reason="lifespan shutdown")
print("ready", flush=True)
for line in sys.stdin:
    if line.strip() == "finish":
        forensics.record_clean_shutdown()
        print("finished", flush=True)
"""


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OO_SESSION_LIVENESS", "0")
    for name, value in (("_PENDING", None), ("_OTHER", None), ("_CLOSING", None), ("_MINE", None), ("_ADDRESS", (None, None)), ("PATIENCE_S", 0.0)):
        monkeypatch.setattr(session_claim, name, value)
    for name in ("_PREV_AT_BOOT", "_PREV_LOADED", "_WAL_AT_BOOT", "_SESSION_STARTED_AT", "_SESSION_STARTED_MONO", "_SHUTDOWN_BEGUN", "_OOM_AT_BOOT", "_BOOT_ID_AT_BOOT"):
        monkeypatch.setattr(forensics, name, getattr(forensics, name))
    monkeypatch.setattr(forensics, "_PREV_LOADED", False)
    for name in ("_SESSION_ID", "_STARTED_AT", "_STARTED_MONO"):
        monkeypatch.setattr(session_history, name, None)
    monkeypatch.setattr(native_inflight, "_STATE", {"map": None, "file": None, "failed": False, "previous": None, "captured": False})
    session_hwm.reset_for_tests()
    yield tmp_path
    session_hwm.reset_for_tests()


@pytest.fixture
def holder(folder):
    made: list[subprocess.Popen[str]] = []

    def start(how: str = "running") -> subprocess.Popen[str]:
        env = {**os.environ, "OO_DATA_DIR": str(folder), "PYTHONPATH": str(ROOT), "OO_SESSION_LIVENESS": "0"}
        proc = subprocess.Popen([sys.executable, "-c", HOLDER, how], cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        made.append(proc)
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        return proc

    yield start
    for proc in made:
        proc.kill()
        proc.communicate(timeout=30)


def _kill(proc: subprocess.Popen[str]) -> None:
    proc.kill()
    proc.wait(30)


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file() and p.suffix != ".lock" and p.name != "app_errors.jsonl"}  # the shared error log is no session's


def _sentinel(folder: Path) -> dict:
    return json.loads((folder / "session_state.json").read_text(encoding="utf-8"))


def _records(kind: str) -> list[dict]:
    return [r for r in session_history.read_records() if r.get("kind") == kind]


def test_a_second_start_changes_no_session_record_of_the_running_one(folder, holder):
    first = holder()
    before = _snapshot(folder)
    assert before

    assert forensics.record_session_start() is None
    assert session_hwm.capture_previous() is None
    assert session_hwm.previous() is None, "the running server's marks are not a previous session's"
    session_hwm.observe("test", force_why="test")
    session_hwm.flush()
    with native_inflight.native_call("dns"):
        pass
    session_history.record_event("network", online=False)
    forensics.record_power_event("suspend")
    forensics.record_init_db({"steps": []})
    forensics.record_unlock_timing({"phases": []})
    forensics.record_shutdown_phase("shutting-down", reason="lifespan shutdown")
    forensics.record_clean_shutdown()

    assert _snapshot(folder) == before
    assert _sentinel(folder)["pid"] == first.pid
    assert session_claim.other_session()["pid"] == first.pid


def test_a_crash_of_the_first_after_a_second_launch_reads_as_unclean(folder, holder):
    first = holder()
    forensics.record_session_start()
    forensics.record_shutdown_phase("shutting-down")
    forensics.record_clean_shutdown()
    _kill(first)

    third = forensics.record_session_start()  # the next start
    assert third is not None
    assert third["state"] == "running"
    assert third["pid"] == first.pid
    ends = _records("end")
    assert [e["clean"] for e in ends] == [False]
    assert ends[0]["session_id"].endswith(f"-{first.pid}")
    assert _sentinel(folder)["pid"] == os.getpid()


def test_the_same_address_is_told_and_another_is_let_in(folder, holder, monkeypatch, capsys):
    from src.api import main

    first = holder()
    started: list[int] = []
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: started.append(k["port"]))
    monkeypatch.setattr(main, "_BOOT_IN_BACKGROUND", False)
    monkeypatch.setattr(main, "install_signal_handlers", lambda: None)
    monkeypatch.setattr("src.api.database.install_stop_signal_cleanup", lambda: None)
    monkeypatch.setenv("OO_CRASH_TRACE", "0")
    monkeypatch.setenv("OO_HOST", "127.0.0.1")
    monkeypatch.setenv("OO_PORT", "8000")
    monkeypatch.setattr(session_claim, "_listens", lambda pid, host, port: True)
    main._serve()
    said = capsys.readouterr().out
    assert "already running at http://127.0.0.1:8000" in said
    assert str(first.pid) in said
    assert started == []

    monkeypatch.setenv("OO_PORT", "8001")  # R176: several servers may share one folder
    main._serve()
    assert started == [8001]


def test_a_start_waits_for_a_server_whose_port_is_already_closed(folder, holder, monkeypatch):
    """Told to stop, a server closes its port at once and finishes its last requests with the state still ``running``: never "already running", nothing refused."""
    first = holder()
    monkeypatch.setattr(session_claim, "PATIENCE_S", 60.0)
    said: list[str] = []

    def closes(text: str) -> None:
        said.append(text)
        first.stdin.write("finish\n")
        first.stdin.flush()
        first.stdin.close()

    assert forensics.claim_session("127.0.0.1", _moved_to_a_free_port(folder), say=closes) is None
    first.wait(30)
    assert len(said) == 1 and str(first.pid) in said[0]
    prev = forensics.record_session_start()
    assert prev["state"] == "clean" and session_claim.other_session() is None
    assert [e["clean"] for e in _records("end")] == [True], "it was given the time to write its own end"


def _moved_to_a_free_port(folder: Path) -> int:
    """The holder's recorded address moved to a port nothing listens on."""
    port = _free_port()
    path = folder / "session_state.json"
    path.write_text(json.dumps({**_sentinel(folder), "port": port}), encoding="utf-8")
    return port


def test_a_server_that_never_answers_does_not_keep_the_app_closed(folder, holder, capsys):
    first = holder()
    port = _moved_to_a_free_port(folder)
    assert forensics.claim_session("127.0.0.1", port) is None, "after the patience it starts all the same"
    assert session_claim.other_session()["pid"] == first.pid
    assert _sentinel(folder)["pid"] == first.pid


def test_the_wait_has_one_limit_and_one_message(folder, holder, monkeypatch):
    holder()
    port = _moved_to_a_free_port(folder)
    monkeypatch.setattr(session_claim, "PATIENCE_S", 1.0)
    started = time.monotonic()
    said: list[str] = []
    assert forensics.claim_session("127.0.0.1", port, say=said.append) is None
    assert 1.0 <= time.monotonic() - started < 1.9, "three rounds share one limit"
    assert ["Waiting for it" in line for line in said] == [True]


LISTENER = """
import socket, sys
from src.monitoring import core_guard
if sys.argv[1] == "guarded":
    core_guard._prctl(core_guard._PR_SET_DUMPABLE, 0)
s = socket.socket()
s.bind((sys.argv[2], 0))
s.listen()
print(s.getsockname()[1], flush=True)
sys.stdin.readline()
s.close()
print("closed", flush=True)
sys.stdin.readline()
"""


@pytest.mark.parametrize("bound", ["127.0.0.1", "0.0.0.0"])
@pytest.mark.parametrize("how", ["plain", "guarded"])
def test_an_open_port_is_seen_without_a_connection(folder, monkeypatch, how, bound):
    """``guarded`` is how the app runs on Linux where a crash would write a core file: its open files are hidden from every other process of the same user."""
    if how == "guarded" and sys.platform != "linux":
        pytest.skip("prctl is Linux's")

    def never(*_a, **_k):
        raise AssertionError("no connection, no lookup")

    monkeypatch.setattr(socket.socket, "connect", never)
    monkeypatch.setattr(socket, "getaddrinfo", never)
    with subprocess.Popen(
        [sys.executable, "-c", LISTENER, how, bound], cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as proc:
        port = int(proc.stdout.readline())
        assert session_claim._listens(proc.pid, "127.0.0.1", port)
        assert not session_claim._listens(proc.pid, "127.0.0.1", _free_port())
        assert session_claim._listens(proc.pid, "localhost", port), "a name is not looked up"
        proc.stdin.write("\n")
        proc.stdin.flush()
        assert proc.stdout.readline().strip() == "closed"
        assert not session_claim._listens(proc.pid, "127.0.0.1", port), "the state of a server that finishes its last requests"
        if sys.platform == "linux":  # only Linux gives every address of 127/8 to a program
            with socket.socket() as elsewhere:
                elsewhere.bind(("127.0.0.2", port))
                elsewhere.listen()
                assert not session_claim._listens(proc.pid, "127.0.0.1", port), "another program's port, at another address"
        monkeypatch.setitem(sys.modules, "psutil", None)
        assert not session_claim._listens(proc.pid, "127.0.0.1", port), "a psutil that cannot be loaded never stops the app"
        proc.stdin.close()


def test_a_session_killed_while_closing_never_lends_it_an_older_clean_end(folder, holder, monkeypatch):
    from src.database import damage

    session_history._append({"kind": "boot", "session_id": "z"})
    session_history._append({"kind": "end", "session_id": "z", "clean": True, "at": "2026-01-01T00:00:00+00:00", "basis": "x"})
    first = holder("closing")
    forensics.record_session_start()
    _kill(first)
    assert damage._previous_end()["clean"] is False


def test_a_closing_session_cannot_put_its_end_over_a_claim_made_meanwhile(folder, holder):
    from src.safety.file_lock import atomic_replace, file_lock

    first = holder("closing")
    path = folder / "session_state.json"
    with file_lock(path):  # the claim of a new start, held while the old session goes to write "clean"
        first.stdin.write("finish\n")
        first.stdin.flush()
        time.sleep(1.0)
        atomic_replace(path, json.dumps({"state": "running", "pid": os.getpid(), "owner": process_owner.own_mark()}), fsync=False)
    assert first.stdout.readline().strip() == "finished"
    assert (_sentinel(folder)["pid"], _sentinel(folder)["state"]) == (os.getpid(), "running")


def test_a_closing_session_cannot_stamp_a_later_one_that_was_killed_meanwhile(folder, holder):
    """A closes for longer than the next start waits; B takes over, runs and is killed; A ends. B's crash must still read as one."""
    first, second = holder("closing"), holder()
    assert _sentinel(folder)["pid"] == second.pid
    _kill(second)
    first.stdin.write("finish\n")
    first.stdin.flush()
    assert first.stdout.readline().strip() == "finished"
    assert (_sentinel(folder)["pid"], _sentinel(folder)["state"]) == (second.pid, "running")
    assert forensics.record_session_start()["state"] == "running"
    ends = {r["session_id"].rsplit("-", 1)[-1]: r["clean"] for r in _records("end")}
    assert ends == {str(first.pid): True, str(second.pid): False}


def test_a_server_that_claims_late_still_records_its_address(folder, holder):
    first = holder()
    assert forensics.claim_session("127.0.0.1", 8001) is None
    assert session_claim.other_session()["pid"] == first.pid
    _kill(first)  # it ends before this server's lifespan runs
    forensics.record_session_start()
    assert (_sentinel(folder)["pid"], _sentinel(folder)["host"], _sentinel(folder)["port"]) == (os.getpid(), "127.0.0.1", 8001)


def test_a_second_server_makes_no_lock_file_in_a_wiped_folder(folder, holder):
    holder()
    forensics.record_session_start()
    for path in folder.glob("session_state.json*"):
        path.unlink()
    forensics.record_shutdown_phase("shutting-down")
    forensics.record_clean_shutdown()
    assert list(folder.glob("session_state.json*")) == []


def test_port_zero_is_never_the_same_address(folder, holder, monkeypatch):
    holder()
    path = folder / "session_state.json"
    path.write_text(json.dumps({**_sentinel(folder), "port": 0}), encoding="utf-8")
    monkeypatch.setattr(session_claim, "PATIENCE_S", 30.0)
    started = time.monotonic()
    assert forensics.claim_session("127.0.0.1", 0) is None
    assert time.monotonic() - started < 5


def test_a_run_of_the_closing_session_is_read_as_ended(monkeypatch):
    mine = {"pid": 77, "started": 5.0, "ticks": 9.0, "boot_id": "b", "pidns": 1}
    monkeypatch.setattr(session_claim, "is_alive", lambda owner: True)
    monkeypatch.setattr(session_claim, "_CLOSING", None)
    assert session_claim.runs_elsewhere(mine)
    monkeypatch.setattr(session_claim, "_CLOSING", {**mine, "started": 8.0})  # the clock was corrected between the two marks
    assert not session_claim.runs_elsewhere(mine)
    assert session_claim.runs_elsewhere({**mine, "ticks": 10.0}), "another process that got the same pid"


@pytest.mark.parametrize("bad", ['{"pid": Infinity, "started": 1}', '{"pid": 5, "started": 1' + "0" * 400 + "}", '{"pid": "x"}', "[1]", '"x"', '{"pid": 1e400, "started": 1, "ticks": 1, "boot_id": "b", "pidns": 1}'])
def test_a_damaged_mark_is_nobodys(folder, bad):
    assert process_owner.is_alive(json.loads(bad)) is False
    (folder / "session_state.json").write_text('{"state": "running", "owner": ' + bad + "}", encoding="utf-8")
    assert forensics.claim_session("127.0.0.1", 8000) is None
    assert forensics.record_session_start()["state"] == "running"
    assert _sentinel(folder)["pid"] == os.getpid()


@pytest.mark.skipif(sys.platform == "win32", reason="no such state on Windows")
def test_a_killed_process_nobody_has_reaped_holds_nothing(folder, holder):
    first = holder()
    first.kill()
    os.waitid(os.P_PID, first.pid, os.WEXITED | os.WNOWAIT)
    assert not process_owner.is_alive(_sentinel(folder)["owner"])


def test_the_address_on_record_is_this_servers_even_when_the_claim_could_not_be_written(folder, monkeypatch):
    path = folder / "session_state.json"
    path.write_text(json.dumps({"state": "clean", "host": "127.0.0.1", "port": 8000}), encoding="utf-8")

    def refuse(*_a, **_k):
        raise OSError(28, "disk full")

    with monkeypatch.context() as m:
        m.setattr(session_claim, "atomic_replace", refuse)
        assert forensics.claim_session("127.0.0.1", 8001) is None
    forensics.record_session_start()
    assert _sentinel(folder)["port"] == 8001


def test_a_start_that_has_only_claimed_turns_a_second_one_away(folder, holder):
    """The double-click: neither has stamped its session yet, and the old sentinel still says how the session before ended."""
    old = {"state": "clean", "pid": 1, "started_at": "2026-01-01T00:00:00+00:00", "ended_at": "2026-01-01T01:00:00+00:00"}
    (folder / "session_state.json").write_text(json.dumps(old), encoding="utf-8")
    first = holder("claim-only")
    assert session_claim.claim(folder / "session_state.json", host="127.0.0.1", port=8000)["pid"] == first.pid
    _kill(first)
    # and a claim whose process died before it stamped anything still hands the older end on
    prev = forensics.record_session_start()
    assert {k: prev[k] for k in old} == old


def test_a_first_claim_that_died_is_no_previous_session(folder, holder):
    _kill(holder("claim-only"))
    assert forensics.record_session_start() is None
    assert session_claim.other_session() is None


def test_a_start_during_the_teardown_takes_the_records_and_keeps_them(folder, holder):
    first = holder("closing")
    prev = forensics.record_session_start()
    assert prev["pid"] == first.pid
    assert session_claim.other_session() is None
    assert _records("end") == []  # it is still closing: its end line is its own to write

    first.stdin.write("finish\n")
    first.stdin.flush()
    assert first.stdout.readline().strip() == "finished"
    assert (_sentinel(folder)["pid"], _sentinel(folder)["state"]) == (os.getpid(), "running")
    assert [(e["clean"], e["session_id"].endswith(f"-{first.pid}")) for e in _records("end")] == [(True, True)]


def test_a_sentinel_without_a_mark_or_with_a_dead_one_is_taken_over(folder):
    path = folder / "session_state.json"
    path.write_text(json.dumps({"state": "running", "pid": os.getppid()}), encoding="utf-8")  # an older version's, whatever its pid
    assert forensics.record_session_start()["state"] == "running"
    assert session_claim.other_session() is None

    mark = {**process_owner.own_mark(), "started": 1.0}  # a recycled pid: ours, with another start time
    if "ticks" in mark:
        mark["ticks"] = 1.0
    path.write_text(json.dumps({"state": "running", "pid": os.getpid(), "owner": mark}), encoding="utf-8")
    assert forensics.record_session_start()["owner"] == mark
    assert session_claim.other_session() is None


def test_the_mark_names_no_machine(folder):
    forensics.record_session_start()
    mark = _sentinel(folder)["owner"]
    assert mark["pid"] == os.getpid()
    assert not {"host", "machine"} & set(mark)
    assert not process_owner.is_alive(mark)  # this process is not "another"
    assert process_owner.is_alive({}) is False
    assert process_owner.is_alive(None) is False


def test_the_second_server_says_whose_the_records_are(folder, holder, monkeypatch):
    first = holder()
    forensics.record_session_start()
    report = forensics.previous_session_report()
    assert report["previous_session"] == "unknown"
    assert f"process {first.pid}" in report["note"]
    assert report["wal_at_boot"]["state"] == "unreadable"

    from src.database import damage

    ended = [{"kind": "end", "session_id": "an earlier one", "clean": False, "at": "2026-01-01T00:00:00+00:00", "basis": "sentinel"}]
    monkeypatch.setattr(session_history, "read_records", lambda *a, **k: ended)
    assert damage._previous_end() is None


def test_a_live_run_keeps_its_journal_and_its_queue(folder, monkeypatch):
    from src.backup import runlog
    from src.backup.import_queue import ImportQueueManager

    script = """
import json, sys, time
from src.backup import runlog
from src.backup.import_queue import ImportQueueManager
rl = runlog.begin("import", label="x")
m = ImportQueueManager()
m._state, m._items = "running", [{"kind": "corpus", "state": "staged", "summary": {"journal_run_id": rl.run_id}}]
m._save()
print(rl.run_id, flush=True)
time.sleep(120)
"""
    env = {**os.environ, "OO_DATA_DIR": str(folder), "PYTHONPATH": str(ROOT)}
    proc = subprocess.Popen([sys.executable, "-c", script], cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True)
    try:
        run_id = proc.stdout.readline().strip()
        journal = runlog.run_logs_dir() / f"{run_id}.jsonl"
        before = journal.read_bytes()
        assert runlog.promote_incomplete_runs() == []
        other = ImportQueueManager()
        assert (other._state, other._items) == ("idle", [])
        assert journal.read_bytes() == before
    finally:
        _kill(proc)
        proc.stdout.close()
    # the same files once that process is gone: a run that died
    assert [i["run_id"] for i in runlog.promote_incomplete_runs()] == [run_id]
    assert ImportQueueManager()._items[0]["state"] == "interrupted"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL")
def test_the_real_server_started_twice_and_then_killed(tmp_path):
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower() and k not in ("OO_NO_SCHEDULER", "OO_DB_PASSPHRASE")}
    env.update(OO_DATA_DIR=str(tmp_path), OO_AUDIT_DIR=str(tmp_path / "audit"), OO_DB_PLAINTEXT="1", OO_PORT=str(port), OO_HOST="127.0.0.1", PYTHONPATH=str(ROOT))
    cmd = [sys.executable, "-m", "src.api.main", "serve"]
    with open(tmp_path / "a.log", "wb") as log:
        first = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=log, stderr=log, start_new_session=True)
    try:
        for _ in range(480):
            assert first.poll() is None, (tmp_path / "a.log").read_text(encoding="utf-8", errors="replace")[-2000:]
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5).read()
                break
            except OSError:
                time.sleep(0.25)
        sentinel = _sentinel(tmp_path)
        native = tmp_path / "diagnostics" / "native_inflight.bin"
        whose = native.read_bytes()[:16] if native.exists() else None  # magic, version, pid
        again = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        assert again.returncode == 0
        assert "already running" in again.stdout
        assert (_sentinel(tmp_path)["pid"], _sentinel(tmp_path)["state"]) == (sentinel["pid"], "running") == (first.pid, "running")
        assert (native.read_bytes()[:16] if native.exists() else None) == whose, "the running server's record of native calls stays its own"
        kinds = [json.loads(line)["kind"] for line in (tmp_path / "session_history.jsonl").read_text(encoding="utf-8").splitlines()]
        assert kinds.count("boot") == 1
        assert "end" not in kinds
    finally:
        os.killpg(first.pid, signal.SIGKILL)
        first.wait(30)


def test_the_session_still_finds_its_own_record_after_the_clock_was_corrected(folder, monkeypatch):
    """Where the system keeps no start count (macOS), a process reads a moved start time for itself once the clock is corrected."""
    first = {"pid": os.getpid(), "started": 1000.0}
    monkeypatch.setattr(session_claim, "own_mark", lambda: dict(first))
    path = folder / "session_state.json"
    assert session_claim.claim(path, host="127.0.0.1", port=1) is None
    monkeypatch.setattr(session_claim, "own_mark", lambda: {**first, "started": 1003.7})
    assert session_claim.may_write(json.loads(path.read_text(encoding="utf-8")))
    _, mine = session_claim.take(path)
    assert mine["owner"] == first


def test_ctrl_c_while_the_second_start_waits_ends_it_quietly(monkeypatch):
    from src.api import main

    def pressed(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(forensics, "claim_session", pressed)
    monkeypatch.setattr("src.monitoring.secret_scrub.guard_process", lambda: None)
    with pytest.raises(SystemExit) as ended:
        main._serve()
    assert ended.value.code == 130
