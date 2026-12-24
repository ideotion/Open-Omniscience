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
    for name, value in (("_PENDING", None), ("_OTHER", None)):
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
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file() and p.suffix != ".lock"}


def _sentinel(folder: Path) -> dict:
    return json.loads((folder / "session_state.json").read_text(encoding="utf-8"))


def _records(kind: str) -> list[dict]:
    return [r for r in session_history.read_records() if r.get("kind") == kind]


def test_a_second_start_changes_no_session_record_of_the_running_one(folder, holder):
    first = holder()
    before = _snapshot(folder)
    assert before

    assert forensics.record_session_start() is None
    session_hwm.capture_previous()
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
    main._serve()
    said = capsys.readouterr().out
    assert "already running at http://127.0.0.1:8000" in said
    assert str(first.pid) in said
    assert started == []

    monkeypatch.setenv("OO_PORT", "8001")  # R176: several servers may share one folder
    main._serve()
    assert started == [8001]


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
            assert first.poll() is None, (tmp_path / "a.log").read_text(errors="replace")[-2000:]
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5).read()
                break
            except OSError:
                time.sleep(0.25)
        sentinel = _sentinel(tmp_path)
        again = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        assert again.returncode == 0
        assert "already running" in again.stdout
        assert (_sentinel(tmp_path)["pid"], _sentinel(tmp_path)["state"]) == (sentinel["pid"], "running") == (first.pid, "running")
        kinds = [json.loads(line)["kind"] for line in (tmp_path / "session_history.jsonl").read_text(encoding="utf-8").splitlines()]
        assert kinds.count("boot") == 1
        assert "end" not in kinds
    finally:
        os.killpg(first.pid, signal.SIGKILL)
        first.wait(30)
