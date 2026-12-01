"""Row 587 (security, lane I's Windows triage row 586): no uninstall mode could start on Windows.

``_default_spawn`` handed the watcher's whole source (about 86,000 characters) to ``python -c``; CreateProcess caps a command line
at 32,767 characters, so every uninstall (the secure wipe included) failed with WinError 206 before anything was latched or the
server stopped: nothing erased, nothing said as done, but nothing possible either. The source is now written whole to a file in a
private folder made for this one uninstall, the command line names that file, and the watcher removes the file and its folder as
its first act; the whole plan, row 519's evidence included, goes over stdin as one line and never in the command line. These tests hold the command line under the limit on every platform,
start a real watcher (on the Windows leg too), and pin that nothing is left behind when nothing starts.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.safety import uninstall as U


class _Pipe:
    def __init__(self) -> None:
        self.buf, self.closed = b"", False

    def write(self, b: bytes) -> int:
        self.buf += b
        return len(b)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _Proc:
    seen: dict = {}

    def __init__(self, argv, **kw) -> None:
        _Proc.seen.update(argv=argv, kw=kw, proc=self, script_text=Path(argv[2]).read_text(encoding="utf-8"))
        self.stdin = _Pipe()


def _plan(tmp_path, broad: bool) -> dict:
    return {"launchers": [str(tmp_path / f"launcher-{i}.desktop") for i in range(3)], "venv": str(tmp_path / "venv"),
            "app_folder": str(tmp_path), "wipe_data_dir": str(tmp_path), "audit_log": str(tmp_path / "uninstall-audit.log"),
            "data_scope": {"broad": broad, "reason": "home"}}


def _drop(script: str) -> None:
    U._remove_watcher_script(Path(script))


@pytest.mark.parametrize("broad", [False, True])
def test_the_watcher_s_command_line_stays_under_the_windows_limit_on_every_platform(tmp_path, monkeypatch, broad, fake_watcher_spawn):
    """MUTATION TARGET: the source put back in the command line (``-c``, _WATCHER_SRC): 86,000 characters, refused by Windows."""
    _Proc.seen.clear()
    monkeypatch.setattr(U.subprocess, "Popen", _Proc)
    monkeypatch.setattr(U, "_watcher_python", lambda plan: r"C:\Program Files\Python313\python.exe")
    U._default_spawn(_plan(tmp_path, broad), 4242)
    argv = _Proc.seen["argv"]
    try:
        assert len(subprocess.list2cmdline(argv)) < 32767, len(subprocess.list2cmdline(argv))
        assert not any("def write_log" in a for a in argv), "the source never rides in the command line"
        script = Path(argv[2])
        assert argv[1] == "-I" and script.name == U.WATCHER_SCRIPT_NAME and script.parent.name.startswith(U.WATCHER_DIR_PREFIX)
        assert script.is_absolute() and _Proc.seen["script_text"] == U._WATCHER_SRC, "the whole source, as it is"
        if os.name == "posix":
            assert (script.parent.stat().st_mode & 0o077) == 0 and (script.stat().st_mode & 0o077) == 0, "private to this user"
        assert argv[3:] == ["4242"], "the pid is the last thing in the command line: the plan rides on stdin"
        sent = _Proc.seen["proc"].stdin.buf
        line, rest = sent.split(b"\n", 1)
        assert rest == U._GO and _Proc.seen["proc"].stdin.closed, "one line, then the go (row 595), then closed"
        assert json.loads(line)["audit_log"] == _plan(tmp_path, broad)["audit_log"]
    finally:
        _drop(argv[2])


def test_a_command_line_past_the_limit_is_refused_before_anything_starts_and_leaves_no_file(tmp_path, monkeypatch):
    started: list = []
    made: list = []
    real = U._write_watcher_script
    monkeypatch.setattr(U, "_write_watcher_script", lambda: made.append(real()) or made[-1])
    monkeypatch.setattr(U.subprocess, "Popen", lambda *a, **k: started.append(a))
    # the plan rides on stdin, so only the interpreter's own path can make the command line long: one past the limit is refused
    monkeypatch.setattr(U, "_watcher_python", lambda plan: str(tmp_path / ("x" * 33000)))
    plan = _plan(tmp_path, False)
    plan["launchers"] = [str(tmp_path / ("x" * 200) / str(i)) for i in range(200)]   # long, and no longer in the command line
    with pytest.raises(RuntimeError, match="longer than Windows allows"):
        U._default_spawn(plan, 4242)
    assert started == [] and made and not made[0].parent.exists(), "nothing started, nothing left behind"


def test_an_interpreter_that_cannot_start_leaves_no_file_and_the_uninstall_fails_before_the_latch(tmp_path, monkeypatch):
    made: list = []
    real = U._write_watcher_script
    monkeypatch.setattr(U, "_write_watcher_script", lambda: made.append(real()) or made[-1])
    monkeypatch.setattr(U, "_watcher_python", lambda plan: str(tmp_path / "no-such-python"))
    monkeypatch.setattr(U, "plan_uninstall", lambda *a, **k: {**_plan(tmp_path, False), "removable": True, "mode": "secure",
                                                             "wipe_data_dir": None})
    armed: list = []
    with pytest.raises(OSError):  # the interpreter's own failure (the write succeeded)
        U.request_uninstall(confirm=True, wipe_data=True, _arm_shutdown=lambda: armed.append(1))
    assert armed == [] and made and not made[0].parent.exists()


def test_an_uninstall_really_starts_its_watcher_which_removes_its_own_file_first(tmp_path, monkeypatch):
    """The Windows leg runs this too: a real interpreter and the real watcher (a plan that removes nothing), which writes its
    audit log. Before row 587 the spawn itself raised WinError 206 there."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(U, "_watcher_python", lambda plan: sys.executable)
    made: list = []
    real = U._write_watcher_script
    monkeypatch.setattr(U, "_write_watcher_script", lambda: made.append(real()) or made[-1])
    dead = subprocess.Popen([sys.executable, "-c", "pass"])  # noqa: S603 - fixed argv
    dead.wait()
    log = tmp_path / "uninstall-audit.log"
    plan = {"launchers": [], "venv": None, "app_folder": None, "wipe_data_dir": None, "audit_log": str(log)}
    U._default_spawn(plan, dead.pid)
    for _ in range(600):
        if log.exists() and "uninstall watcher done" in log.read_text(encoding="utf-8"):
            break
        time.sleep(0.1)
    text = log.read_text(encoding="utf-8") if log.exists() else ""
    assert "uninstall watcher done" in text, text
    assert made and not made[0].parent.exists(), "the watcher removed its own file and folder"
    assert U.WATCHER_SCRIPT_NAME not in text and U.WATCHER_DIR_PREFIX not in text, "never named in the log"


def _run_head_from(script: Path) -> subprocess.CompletedProcess:
    src = U._WATCHER_SRC
    script.write_text(src[: src.index("pid = int(sys.argv[1])")] + "print('ok')\n", encoding="utf-8")
    return subprocess.run([sys.executable, "-I", str(script), "1", "{}"],  # noqa: S603 - fixed argv
                          capture_output=True, timeout=60)


@pytest.mark.parametrize("folder, name", [("plain-folder", U.WATCHER_SCRIPT_NAME), (U.WATCHER_DIR_PREFIX + "x", "other_name.py")])
def test_a_watcher_started_from_any_other_file_removes_nothing_of_its_own(tmp_path, folder, name):
    """MUTATION TARGET: the guard (both the file's name and its folder's prefix) dropped or halved: the file would go."""
    script = tmp_path / folder / name
    script.parent.mkdir()
    r = _run_head_from(script)
    assert r.returncode == 0 and b"ok" in r.stdout and script.exists() and script.parent.exists()


def test_a_watcher_started_from_its_own_file_removes_it_and_its_folder(tmp_path):
    script = tmp_path / (U.WATCHER_DIR_PREFIX + "x") / U.WATCHER_SCRIPT_NAME
    script.parent.mkdir()
    r = _run_head_from(script)
    assert r.returncode == 0 and b"ok" in r.stdout and not script.parent.exists()


def test_a_watcher_run_with_dash_c_removes_nothing(tmp_path):
    src = U._WATCHER_SRC
    r = subprocess.run([sys.executable, "-I", "-c", src[: src.index("pid = int(sys.argv[1])")] + "print('ok')\n", "1", "{}"],  # noqa: S603
                       capture_output=True, timeout=60, cwd=tmp_path)
    assert r.returncode == 0 and b"ok" in r.stdout


def test_a_temporary_folder_that_cannot_be_written_fails_without_naming_it(tmp_path, monkeypatch):
    started: list = []
    monkeypatch.setattr(U.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(U, "_watcher_python", lambda plan: sys.executable)
    secret_dir = tmp_path / "private-name-xyz"
    monkeypatch.setattr(U.tempfile, "mkdtemp", lambda **k: (_ for _ in ()).throw(OSError(28, "No space left", str(secret_dir))))
    with pytest.raises(RuntimeError) as e:
        U._default_spawn(_plan(tmp_path, False), 4242)
    assert "private-name-xyz" not in str(e.value) and e.value.__cause__ is None and started == []


def test_the_length_is_counted_in_utf16_units():
    assert U._command_line_length(["a\U0001F600b"]) == 4


def test_a_plan_that_cannot_be_handed_over_fails_the_uninstall_and_leaves_nothing(tmp_path, monkeypatch):
    """The plan rides on stdin: a watcher that did not get it would remove nothing, so the uninstall fails before the latch,
    the watcher is stopped and its file goes, and the message names no path."""
    seen: dict = {}

    class _Broken(_Pipe):
        def write(self, b: bytes) -> int:
            raise BrokenPipeError(32, "Broken pipe")

    class _P:
        def __init__(self, argv, **kw) -> None:
            seen["script"] = Path(argv[2])
            self.stdin = _Broken()

        def kill(self) -> None:
            seen["killed"] = True

    monkeypatch.setattr(U.subprocess, "Popen", _P)
    monkeypatch.setattr(U, "_watcher_python", lambda plan: sys.executable)
    with pytest.raises(RuntimeError, match="plan could not be handed to it") as caught:
        U._default_spawn(_plan(tmp_path, False), 4242)
    assert seen.get("killed") and not seen["script"].parent.exists()
    assert str(tmp_path) not in str(caught.value)
