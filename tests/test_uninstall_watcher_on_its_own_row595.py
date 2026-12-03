"""Row 595 (security reads of row 587; a 0.6 blocker): the uninstall watcher must outlive the server that starts it.

``start_new_session`` does nothing on Windows and no creation flags were passed, so a watcher started there could end with the server
(a console closed, a launcher's job object that kills its processes on close) after the page had said "will be overwritten" and the
data folder was latched: nothing erased, and the page wrong. The watcher is now started with no console, in its own process group and
out of the app's job where the job allows it, and it says itself, on its stdout, whether it runs on its own; anything but "on its own"
(another answer, silence, an ended watcher) stops it and fails the uninstall BEFORE the latch and the shutdown.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import textwrap
import threading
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
            raise PermissionError(13, "access denied")   # what ERROR_ACCESS_DENIED (5) is raised as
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


def test_on_windows_only_a_refused_breakaway_is_tried_again(monkeypatch):
    calls: list = []

    def popen(argv, **kw):
        calls.append(kw)
        raise FileNotFoundError(2, "no such interpreter")

    monkeypatch.setattr(U.subprocess, "Popen", popen)
    scope_os(monkeypatch, U, name="nt")
    with pytest.raises(FileNotFoundError):
        U._popen_detached(["x"], {})
    assert len(calls) == 1, "any other error is raised, never retried without the breakaway"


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


# ---- the security reads of the merged row (2026-12-03) -----------------------------------------------------------------------


def _dead_pid() -> int:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])  # noqa: S603 - fixed argv
    dead.wait()
    return dead.pid


def test_a_watcher_that_cannot_reach_the_home_folder_is_refused_before_anything_is_promised(tmp_path, monkeypatch):
    """What can fail without touching the user's files (leaving for the home folder) happens BEFORE the watcher answers, so it reads
    as silence and the uninstall is refused. MUTATION TARGET: the chdir after the go: the watcher dies after "will be overwritten"."""
    missing = tmp_path / "no-such-home"
    monkeypatch.setenv("HOME", str(missing))
    monkeypatch.setenv("USERPROFILE", str(missing))
    monkeypatch.setattr(U, "_WATCHER_TMP_DIR", str(tmp_path))
    monkeypatch.setattr(U, "_watcher_python", lambda plan: sys.executable)
    victim = tmp_path / "launcher.desktop"
    victim.write_text("x", encoding="utf-8")
    log = tmp_path / "uninstall-audit.log"
    plan = {"launchers": [str(victim)], "venv": None, "app_folder": None, "wipe_data_dir": None, "audit_log": str(log)}
    with pytest.raises(RuntimeError, match="on its own"):
        U._default_spawn(plan, _dead_pid())
    assert victim.read_text(encoding="utf-8") == "x" and not log.exists(), "nothing removed, nothing said as done"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(U.WATCHER_DIR_PREFIX)]


class _PipeProc:
    """A stand-in watcher whose stdin is a real pipe: what reaches the watcher is what can be read from ``self.read_fd``."""

    def __init__(self, stdin_wrapper=None) -> None:
        self.read_fd, w = os.pipe()
        self.raw = os.fdopen(w, "wb")
        self.stdin = stdin_wrapper(self.raw) if stdin_wrapper else self.raw
        self.stdout = None
        self.killed = False
        self.waited: list = []

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout=None) -> int:
        self.waited.append(timeout)
        return 0

    def received(self) -> bytes:
        """Everything the watcher's end can read once the server's end is closed."""
        assert self.raw.closed, "the server closed its end"
        out = b""
        while True:
            chunk = os.read(self.read_fd, 65536)
            if not chunk:
                os.close(self.read_fd)
                return out
            out += chunk


class _SecondFlushRaises:
    """A buffered pipe whose second flush raises once: what it holds then still goes out when it is closed."""

    def __init__(self, raw) -> None:
        self._raw, self._flushes = raw, 0

    def write(self, b: bytes) -> int:
        return self._raw.write(b)

    def flush(self) -> None:
        self._flushes += 1
        if self._flushes == 2:
            raise OSError(5, "Input/output error")
        self._raw.flush()

    def fileno(self) -> int:
        return self._raw.fileno()

    def close(self) -> None:
        self._raw.close()


def _spawn_with(monkeypatch, tmp_path, proc) -> bool:
    """Run the spawn against ``proc`` with the watcher's answer taken as "on its own"; True when the uninstall was refused."""
    monkeypatch.setattr(U, "_WATCHER_TMP_DIR", str(tmp_path))
    monkeypatch.setattr(U, "_watcher_python", lambda plan: sys.executable)
    monkeypatch.setattr(U, "_confirm_on_its_own", lambda p, *a, **k: True)
    monkeypatch.setattr(U.subprocess, "Popen", lambda argv, **k: proc)
    plan = {"launchers": [], "venv": None, "app_folder": None, "wipe_data_dir": None, "audit_log": str(tmp_path / "log")}
    try:
        U._default_spawn(plan, 4242)
    except RuntimeError as exc:
        assert "on its own" in str(exc)
        return True
    return False


def test_a_refusal_after_a_failed_flush_never_leaves_a_go_for_the_watcher(tmp_path, monkeypatch):
    """MUTATION TARGET: the go written through the pipe's buffer: a flush that raises once leaves the byte in the buffer, the close
    delivers it, and the server says "nothing was erased" to a watcher that got its go."""
    proc = _PipeProc(_SecondFlushRaises)
    refused = _spawn_with(monkeypatch, tmp_path, proc)
    line, rest = proc.received().split(b"\n", 1)
    assert json.loads(line)["confirm_on_its_own"] is True
    assert rest == (b"" if refused else U._GO), "a refused uninstall and a delivered go never go together"


def test_a_go_that_could_not_be_written_refuses_the_uninstall_and_none_is_delivered(tmp_path, monkeypatch):
    """The go is one unbuffered write: when it raises, nothing was delivered, the watcher is stopped and the uninstall refused."""
    proc = _PipeProc()

    def no_write(fd, data):
        if data == U._GO:
            raise BrokenPipeError(32, "Broken pipe")
        return os.write(fd, data)   # the watcher's own file is written as ever

    scope_os(monkeypatch, U, write=no_write)
    assert _spawn_with(monkeypatch, tmp_path, proc) is True
    line, rest = proc.received().split(b"\n", 1)
    assert rest == b"" and proc.killed and proc.waited, "no go; stopped and waited for"


def test_a_silent_watcher_whose_kill_does_not_take_does_not_hold_the_refusal(tmp_path, monkeypatch):
    """MUTATION TARGET: closing the watcher's stdout while the reader thread still reads it: the close waits for the read, which
    waits for a watcher that never speaks and did not die. The refusal comes back; the reader thread keeps the pipe."""
    out_r, out_w = os.pipe()   # nobody writes: silence, for as long as the write end stays open
    proc = _PipeProc()
    proc.stdout = os.fdopen(out_r, "rb")

    def wait(timeout=None):
        proc.waited.append(timeout)
        raise subprocess.TimeoutExpired("watcher", timeout)   # the kill did not take

    proc.wait = wait  # type: ignore[method-assign]
    real = U._confirm_on_its_own
    monkeypatch.setattr(U, "_WATCHER_TMP_DIR", str(tmp_path))
    monkeypatch.setattr(U, "_watcher_python", lambda plan: sys.executable)
    monkeypatch.setattr(U, "_confirm_on_its_own", lambda p, *a, **k: real(p, wait_s=0.2))
    monkeypatch.setattr(U.subprocess, "Popen", lambda argv, **k: proc)
    plan = {"launchers": [], "venv": None, "app_folder": None, "wipe_data_dir": None, "audit_log": str(tmp_path / "log")}
    result: list = []
    back = threading.Event()

    def run() -> None:
        try:
            U._default_spawn(plan, 4242)
        except BaseException as exc:  # noqa: BLE001 - handed to the assertion below
            result.append(exc)
        finally:
            back.set()

    threading.Thread(target=run, daemon=True).start()
    try:
        assert back.wait(30), "the refusal is held by the close of a pipe the reader thread still reads"
        assert result and isinstance(result[0], RuntimeError) and "on its own" in str(result[0])
        assert proc.killed and proc.waited, "still stopped and waited for (bounded)"
        assert not [p for p in tmp_path.iterdir() if p.name.startswith(U.WATCHER_DIR_PREFIX)], "its file and folder are gone"
    finally:
        os.close(out_w)   # lets the reader thread end


def test_a_plan_that_cannot_be_handed_over_also_waits_for_the_stopped_watcher(tmp_path, monkeypatch):
    class _Broken:
        def write(self, b: bytes) -> int:
            raise BrokenPipeError(32, "Broken pipe")

        def close(self) -> None:
            pass

    proc = _PipeProc(lambda raw: _Broken())
    monkeypatch.setattr(U, "_WATCHER_TMP_DIR", str(tmp_path))
    monkeypatch.setattr(U, "_watcher_python", lambda plan: sys.executable)
    monkeypatch.setattr(U.subprocess, "Popen", lambda argv, **k: proc)
    plan = {"launchers": [], "venv": None, "app_folder": None, "wipe_data_dir": None, "audit_log": str(tmp_path / "log")}
    try:
        with pytest.raises(RuntimeError, match="plan could not be handed to it"):
            U._default_spawn(plan, 4242)
        assert proc.killed and proc.waited and proc.waited[0], "killed, then waited for with a bound"
    finally:
        proc.raw.close()
        os.close(proc.read_fd)


@pytest.mark.skipif(os.name != "posix", reason="process 1 and sessions are the POSIX case")
@pytest.mark.parametrize("server_pid, answer", [("1", b"OO-WATCHER bound\n"), (None, b"OO-WATCHER on-its-own\n")])
def test_a_watcher_whose_server_is_process_1_says_bound(tmp_path, server_pid, answer):
    """A container's first process takes every process with it when it ends, the watcher's own session or not: with the server as
    process 1 the watcher answers "bound" (MUTATION TARGET: its own session taken as enough). It gets no go here and ends."""
    from tests._watcher_script import watcher_file

    pid = server_pid or str(_dead_pid())
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    w = subprocess.Popen([sys.executable, "-I", watcher_file(U._WATCHER_SRC), pid], stdin=subprocess.PIPE,  # noqa: S603
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True, env=env)
    try:
        w.stdin.write((json.dumps({"confirm_on_its_own": True, "launchers": [], "audit_log": str(tmp_path / "log")}) + "\n").encode("ascii"))
        w.stdin.flush()
        assert w.stdout.readline(64) == answer
    finally:
        w.stdin.close()
        assert w.wait(timeout=60) == 0
        w.stdout.close()
    assert not (tmp_path / "log").exists(), "no go: nothing done, nothing logged"


def test_on_windows_the_watcher_runs_on_the_base_interpreter_not_the_environment_s_redirector(tmp_path, monkeypatch):
    """In a virtual environment on Windows ``sys.executable`` is a redirector that starts the real interpreter as its child. The
    watcher is standard library only, so it runs on the base interpreter when there is one that is a file, is another file than
    ``sys.executable`` and is not inside what the uninstall removes; otherwise the choice is as before. NOT run on Windows here."""
    base = tmp_path / "Python313" / "python.exe"
    redirector = tmp_path / "venv" / "Scripts" / "python.exe"
    for f in (base, redirector):
        f.parent.mkdir(parents=True)
        f.write_bytes(b"")
    scope_os(monkeypatch, U, name="nt")
    monkeypatch.setattr(U, "_system_python", lambda: "the-choice-as-before")
    monkeypatch.setattr(sys, "executable", str(redirector))
    monkeypatch.setattr(sys, "_base_executable", str(base), raising=False)
    plan = {"venv": str(tmp_path / "venv"), "app_folder": None, "wipe_data_dir": None}
    assert U._watcher_python(plan) == str(base)
    assert U._watcher_python({**plan, "app_folder": str(tmp_path / "Python313")}) == "the-choice-as-before", "it would be removed"
    monkeypatch.setattr(sys, "_base_executable", str(redirector), raising=False)
    assert U._watcher_python(plan) == "the-choice-as-before", "no environment: nothing to prefer"
    monkeypatch.setattr(sys, "_base_executable", str(tmp_path / "gone" / "python.exe"), raising=False)
    assert U._watcher_python(plan) == "the-choice-as-before", "not a file"
