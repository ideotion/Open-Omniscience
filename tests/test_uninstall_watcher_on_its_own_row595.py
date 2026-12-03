"""Row 595 (security reads of row 587; a 0.6 blocker): the uninstall watcher must outlive the server that starts it.

``start_new_session`` does nothing on Windows and no creation flags were passed, so a watcher started there could end with the server
(a console closed, a launcher's job object that kills its processes on close) after the page had said "will be overwritten" and the
data folder was latched: nothing erased, and the page wrong. The watcher is now started with no console, in its own process group and
out of the app's job where the job allows it, and it says itself, on its stdout, whether it runs on its own; anything but "on its own"
(another answer, silence, an ended watcher) stops it and fails the uninstall BEFORE the latch and the shutdown.
"""
from __future__ import annotations

import io
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from src.safety import uninstall as U
from tests.os_scope import scope_os

_ROOT = Path(__file__).resolve().parent.parent


class _Out(io.BytesIO):
    pass


class _Watcher:
    def __init__(self, answer: bytes | None) -> None:
        self.stdin = io.BytesIO()
        self.stdout = _Out(answer or b"")
        self.killed = False
        if answer is None:  # silence: a pipe nobody writes to
            r, self._w = os.pipe()
            self.stdout = os.fdopen(r, "rb")

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout=None) -> int:
        return 0


def test_the_watcher_s_word_is_needed_and_only_on_its_own_counts():
    assert U._confirm_on_its_own(_Watcher(b"OO-WATCHER on-its-own\n")) is True
    assert U._confirm_on_its_own(_Watcher(b"OO-WATCHER bound\n")) is False
    assert U._confirm_on_its_own(_Watcher(b"")) is False, "a watcher that ended without a word"
    assert U._confirm_on_its_own(_Watcher(None), wait_s=0.3) is False, "silence is never taken as yes"
    assert U._confirm_on_its_own(object()) is False


def test_a_watcher_that_would_stop_with_the_app_fails_the_uninstall_before_the_latch(tmp_path, monkeypatch):
    """MUTATION TARGET: the answer not read, or a "bound" taken as yes: the page says "will be overwritten" and nothing will be."""
    started: list = []
    monkeypatch.setattr(U, "_WATCHER_TMP_DIR", str(tmp_path))
    monkeypatch.setattr(U, "_watcher_python", lambda plan: sys.executable)
    monkeypatch.setattr(U.subprocess, "Popen", lambda argv, **k: started.append(_Watcher(b"OO-WATCHER bound\n")) or started[-1])
    monkeypatch.setattr(U, "plan_uninstall", lambda *a, **k: {
        "launchers": [], "venv": None, "app_folder": None, "wipe_data_dir": None, "audit_log": str(tmp_path / "log"),
        "removable": True, "mode": "secure"})
    armed: list = []
    with pytest.raises(RuntimeError, match="on its own"):
        U.request_uninstall(confirm=True, wipe_data=True, _arm_shutdown=lambda: armed.append(1))
    assert armed == [] and started and started[0].killed, "stopped, before the shutdown"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(U.WATCHER_DIR_PREFIX)], "its file and folder are gone"


def test_on_windows_the_watcher_leaves_the_app_s_console_group_and_job(monkeypatch):
    calls: list = []

    def popen(argv, **kw):
        calls.append(kw)
        if len(calls) == 1:
            err = OSError("access denied")
            err.winerror = 5  # type: ignore[attr-defined]
            raise err
        return "proc"

    monkeypatch.setattr(U.subprocess, "Popen", popen)
    scope_os(monkeypatch, U, name="nt")  # R351: "nt" as the module under test sees it, never for the whole process
    try:
        assert U._popen_detached(["x"], {}) == "proc"
    finally:
        monkeypatch.undo()
    base = U._DETACHED_PROCESS | U._CREATE_NEW_PROCESS_GROUP
    assert calls[0]["creationflags"] == base | U._CREATE_BREAKAWAY_FROM_JOB, "out of the app's job first"
    assert calls[1]["creationflags"] == base, "a job that refuses the breakaway: tried without it; the watcher then says"
    assert all(k["stdout"] is subprocess.PIPE and k["stdin"] is subprocess.PIPE for k in calls)


def test_the_watcher_outlives_the_process_that_started_it(tmp_path):
    """The Windows leg runs this too: a real server stand-in starts the real watcher and exits at once; the watcher, on its own,
    waits for it to be gone and then writes its log."""
    log = tmp_path / "uninstall-audit.log"
    home = tmp_path / "home"
    home.mkdir()
    parent = textwrap.dedent(f"""
        import os, sys
        from src.safety import uninstall as U
        U._watcher_python = lambda plan: sys.executable
        U._WATCHER_TMP_DIR = {str(tmp_path)!r}
        plan = {{"launchers": [], "venv": None, "app_folder": None, "wipe_data_dir": None, "audit_log": {str(log)!r}}}
        U._default_spawn(plan, os.getpid())
        print("spawned", flush=True)
    """)
    env = {**os.environ, "PYTHONPATH": str(_ROOT), "HOME": str(home), "USERPROFILE": str(home)}
    r = subprocess.run([sys.executable, "-c", parent], cwd=_ROOT, env=env, capture_output=True, timeout=120)  # noqa: S603
    assert r.returncode == 0 and b"spawned" in r.stdout, r.stderr[-2000:]
    for _ in range(600):
        if log.exists() and "uninstall watcher done" in log.read_text(encoding="utf-8"):
            break
        time.sleep(0.1)
    text = log.read_text(encoding="utf-8") if log.exists() else ""
    assert "uninstall watcher done" in text, text
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(U.WATCHER_DIR_PREFIX)]


def test_a_watcher_whose_kill_did_not_take_still_erases_nothing_without_the_go(tmp_path, monkeypatch):
    """Security read: the server refused the uninstall, and its kill did not take. The watcher reads end-of-input without the
    server's "go" and ends, erasing nothing (MUTATION TARGET: the watcher going on without the "go")."""
    victim = tmp_path / "launcher.desktop"
    victim.write_text("x", encoding="utf-8")
    log = tmp_path / "uninstall-audit.log"
    monkeypatch.setattr(U, "_WATCHER_TMP_DIR", str(tmp_path))
    monkeypatch.setattr(U, "_watcher_python", lambda plan: sys.executable)
    monkeypatch.setattr(U, "_confirm_on_its_own", lambda proc, *a, **k: False)
    procs: list = []
    real_popen = subprocess.Popen

    def popen(argv, **kw):
        procs.append(real_popen(argv, **kw))
        return procs[-1]

    monkeypatch.setattr(real_popen, "kill", lambda self: None)
    monkeypatch.setattr(U.subprocess, "Popen", popen)
    dead = real_popen([sys.executable, "-c", "pass"])  # noqa: S603 - fixed argv
    dead.wait()
    plan = {"launchers": [str(victim)], "venv": None, "app_folder": None, "wipe_data_dir": None, "audit_log": str(log)}
    with pytest.raises(RuntimeError, match="on its own"):
        U._default_spawn(plan, dead.pid)
    assert procs[0].wait(timeout=60) == 0, "it ended on its own, on end-of-input"
    assert victim.exists() and not log.exists(), "nothing removed, nothing said as done"


@pytest.mark.skipif(os.name != "posix", reason="a watcher left in the server's own session is a POSIX case")
def test_a_real_watcher_left_in_the_server_s_session_says_so_and_the_uninstall_is_refused(tmp_path, monkeypatch):
    """Security read: the real watcher's own answer, not a fake's. Started without its own session it answers "bound", and the
    spawn is refused with nothing left behind (MUTATION TARGET: on_its_own always yes)."""
    monkeypatch.setattr(U, "_WATCHER_TMP_DIR", str(tmp_path))
    monkeypatch.setattr(U, "_watcher_python", lambda plan: sys.executable)
    monkeypatch.setattr(U, "_popen_detached", lambda argv, env: subprocess.Popen(  # noqa: S603 - fixed argv
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env))
    victim = tmp_path / "launcher.desktop"
    victim.write_text("x", encoding="utf-8")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])  # noqa: S603 - fixed argv
    dead.wait()
    plan = {"launchers": [str(victim)], "venv": None, "app_folder": None, "wipe_data_dir": None,
            "audit_log": str(tmp_path / "uninstall-audit.log")}
    with pytest.raises(RuntimeError, match="on its own"):
        U._default_spawn(plan, dead.pid)
    time.sleep(1.0)
    assert victim.exists() and not (tmp_path / "uninstall-audit.log").exists()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(U.WATCHER_DIR_PREFIX)]
