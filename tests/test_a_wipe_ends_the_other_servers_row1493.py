"""Row 1493: an emergency wipe ends the other servers of the app on the same data folder, and never calls itself clean when one could not be ended.

What refuses every write after a wipe is in the memory of the process that wiped. A second server on the folder (R176 allows it) made the folder and an empty library
again within seconds of a wipe that had said "removed". Here two real servers share a folder. A record is only a file, so the negative space is tested as much: another
program's process number, a recycled one, and a record from another computer end nothing.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.safety import other_servers, panic, wipe_marker
from src.safety.data_scope import APP_DIRS
from src.safety.process_owner import machine_tag, owner_record
from tests.test_a_wipe_is_never_cut_row1358 import _ROOT, _Server, _start
from tests.test_wipe_while_locked_row1034 import _CLEAN, _lines_for

_REAL = """
import sys, uvicorn
import src.api.main as main
from src.ingest import activate_kill_switch
activate_kill_switch()
uvicorn.run(main.app, host="127.0.0.1", port=int(sys.argv[1]), timeout_graceful_shutdown=1, loop="asyncio", log_level="critical")
"""
_WAITS = "import sys, time; print('up', flush=True); time.sleep(120)"
_SENTENCE = "Another copy of the app may still be running on this data folder (process {pid}), so the erase may be incomplete. Close it, open this app again and run the wipe again."


class _App(_Server):
    """A real server. Its script is named as the installed command is, so its command line reads as the app's own."""

    script_name = "open-omniscience"
    source = _REAL


def _files(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()) if folder.exists() else []


def _program(tmp_path: Path, name: str) -> subprocess.Popen:
    """A process that only waits, started from a script of that name, or as the module ``src.api.main`` of a folder of its own."""
    if name == "src.api.main":
        script = tmp_path / "its" / "src" / "api" / "main.py"
        script.parent.mkdir(parents=True)
        how = ["-m", name]
    else:
        script = tmp_path / name
        how = [str(script)]
    script.write_text(_WAITS, encoding="utf-8")
    p = subprocess.Popen([sys.executable, *how], stdout=subprocess.PIPE, cwd=tmp_path / "its" if name == "src.api.main" else None)
    assert p.stdout is not None and p.stdout.readline().strip() == b"up"
    return p


def _record_of(pid: int) -> dict:
    code = "import json,sys; from src.safety import process_owner as o; import psutil; p=psutil.Process(int(sys.argv[1])); print(json.dumps({**o.owner_record(), 'pid': p.pid, 'started': round(p.create_time(), 3), **o._boot_fields(p.pid)}))"
    return json.loads(subprocess.run([sys.executable, "-c", code, str(pid)], capture_output=True, text=True, check=True, cwd=_ROOT, env={**os.environ, "PYTHONPATH": str(_ROOT)}).stdout)


def _put(base: Path, record: object, name: str = "4242") -> None:
    (base / other_servers.FOLDER).mkdir(exist_ok=True)
    (base / other_servers.FOLDER / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


@pytest.fixture
def program(tmp_path):
    started: list[subprocess.Popen] = []

    def start(name: str) -> subprocess.Popen:
        started.append(_program(tmp_path, name))
        return started[-1]

    yield start
    for p in started:
        p.kill()
        p.wait(30)
        p.stdout.close()


# -- two real servers ---------------------------------------------------------------------------------------------------


def test_a_wipe_from_one_server_ends_the_other_and_nothing_comes_back(tmp_path):
    first = _App(tmp_path, 0)
    second = None
    try:
        second = _App(tmp_path, 0)
        folder = tmp_path / "data"
        assert sorted(map(other_servers._number, (folder / other_servers.FOLDER).iterdir())) == sorted([str(first.process.pid), str(second.process.pid)])
        assert second.ask("GET", "/api/articles")[0] == 200
        status, body = first.ask("POST", "/api/safety/panic/confirmed")
        report = json.loads(body)
        assert status == 200 and report["other_servers"] == {"ended": 1, "left": []}
        assert report["other_holder"] == ("unknown" if os.name == "nt" else "none") and report["removed"] is True
        assert second.process.wait(10) != 0, "ended hard, not asked to stop"
        time.sleep(1.5)
        assert _files(folder) == []
    finally:
        first.close()
        if second is not None:
            second.close()


def test_a_server_takes_its_record_away_when_it_stops(tmp_path):
    if os.name == "nt":
        pytest.skip("a stop signal there is a hard kill")
    server = _App(tmp_path, 0)
    folder = tmp_path / "data" / other_servers.FOLDER
    try:
        assert [other_servers._number(p) for p in folder.iterdir()] == [str(server.process.pid)]
        server.process.terminate()
        server.process.wait(60)
        assert list(folder.iterdir()) == []
    finally:
        server.close()


# -- who is ended, who is named -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["open-omniscience", "src.api.main"])
def test_a_server_of_the_app_is_ended(tmp_path, program, name):
    p = program(name)
    _put(tmp_path, _record_of(p.pid))
    assert other_servers.end_others(tmp_path) == {"ended": 1, "left": []}
    assert p.wait(10) != 0


@pytest.mark.parametrize(("argv", "ours"), [
    (["/venv/bin/python", "-m", "src.api.main", "serve"], True), (["python3.13", "-X", "utf8", "-u", "-m", "src.api.main"], True), ([r"C:\\venv\\python.exe", "-m", "src.api.main"], True),
    (["/venv/bin/uvicorn", "src.api.main:app", "--port", "8000"], True), (["python", "-m", "uvicorn", "--loop", "asyncio", "src.api.main:app"], True),
    (["python", "/venv/bin/uvicorn", "src.api.main:app"], True), (["/venv/bin/open-omniscience"], True), (["/venv/bin/python", "/venv/bin/open-omniscience", "serve"], True),
    ([r"C:\\venv\\python.exe", r"C:\\venv\\open-omniscience.exe"], True), (["python", "/app/src/api/main.py"], True),
    (["code", "/home/me/open-omniscience"], False), (["python", "/usr/bin/meld", "/home/me/open-omniscience"], False), (["rsync", "-a", "/x/open-omniscience", "/y"], False),
    (["vim", "/app/src/api/main.py"], False), (["python", "-m", "pytest", "src/api/main.py"], False), (["python", "-c", "x", "src.api.main"], False), (["grep", "src.api.main:app"], False),
    (["python", "-um", "src.api.main"], True), (["python", "--check-hash-based-pycs", "never", "-Im", "src.api.main"], True), (["python", "-msrc.api.main"], True), (["python", "-mpy_compile", "src/api/main.py"], False), (["pythonista", "/app/src/api/main.py"], False),
    (["python", "-Ic", "x", "src.api.main"], False), ([""], False), ([], False), (["python"], False), (["python", "-m"], False)])
def test_the_app_is_told_by_how_it_was_started_never_by_a_name_it_was_given(argv, ours):
    assert other_servers._started_as_this_app(argv) is ours


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no pipes with a name here")
def test_a_pipe_in_place_of_a_record_never_holds_the_wipe(tmp_path):
    (tmp_path / other_servers.FOLDER).mkdir()
    os.mkfifo(tmp_path / "session_state.json")
    os.mkfifo(tmp_path / other_servers.FOLDER / "7.json")
    began = time.monotonic()
    assert other_servers.end_others(tmp_path) == {"ended": 0, "left": []} and time.monotonic() - began < 5
    assert other_servers._read(tmp_path / "session_state.json", 100) is None


def test_the_same_folder_with_another_device_number_is_still_the_same_folder(tmp_path, program):
    """A network share or a drive that came back: a server that runs on it is not one of "another folder"."""
    p = program("open-omniscience")
    _put(tmp_path, _record_of(p.pid) | {"folder": [1, 2], "place": other_servers._place(tmp_path)})
    assert other_servers.end_others(tmp_path) == {"ended": 1, "left": []}


@pytest.mark.parametrize("uses_it", [True, False], ids=["a file of the folder open", "nothing shows it"])
def test_the_running_session_of_the_version_before_is_ended_when_it_uses_the_folder_and_named_otherwise(tmp_path, program, monkeypatch, uses_it):
    p = program("open-omniscience")
    mark = {k: v for k, v in _record_of(p.pid).items() if k not in ("host", "machine")}
    (tmp_path / "session_state.json").write_text(json.dumps({"state": "running", "owner": mark}), encoding="utf-8")
    monkeypatch.setattr(other_servers, "_uses", lambda pid, base: uses_it and pid == p.pid and base == tmp_path)
    assert other_servers.end_others(tmp_path) == ({"ended": 1, "left": []} if uses_it else {"ended": 0, "left": [str(p.pid)]})
    assert (p.poll() is None) is not uses_it


def test_a_process_uses_a_folder_when_it_has_a_file_of_it_open(tmp_path):
    held = tmp_path / "a" / "b"
    held.parent.mkdir()
    with held.open("w"):
        assert other_servers._uses(os.getpid(), tmp_path / "a")
        assert not other_servers._uses(os.getpid(), tmp_path / "ab")
    assert not other_servers._uses(os.getpid(), tmp_path / "a")


def test_the_server_of_the_folder_a_copy_was_made_from_is_left_alone(tmp_path, program):
    """The person copies the data folder while the app runs, then wipes the copy: the records came along."""
    p = program("open-omniscience")
    first, copy = tmp_path / "library", tmp_path / "copy"
    first.mkdir()
    _put(first, _record_of(p.pid) | {"folder": other_servers._identity(first), "place": other_servers._place(first)}, str(p.pid))
    shutil.copytree(first, copy)
    assert other_servers.end_others(copy) == {"ended": 0, "left": []} and not other_servers.any_left(copy)
    assert p.poll() is None
    assert other_servers.any_left(first) and other_servers.end_others(first) == {"ended": 1, "left": []}


@pytest.mark.parametrize("second_name", [False, True], ids=["link", "second name"])
def test_a_start_never_writes_its_record_through_what_has_the_name(tmp_path, monkeypatch, second_name):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    mine = tmp_path / "mine.txt"
    mine.write_text("a file of the person's", encoding="utf-8")
    folder = tmp_path / "data" / other_servers.FOLDER
    folder.mkdir(parents=True)
    try:
        name = folder / other_servers._own_name(owner_record())
        os.link(mine, name) if second_name else name.symlink_to(mine)
    except OSError:
        pytest.skip("no links here")
    other_servers.register()
    assert mine.read_text(encoding="utf-8") == "a file of the person's"
    record = json.loads(name.read_text(encoding="utf-8"))
    assert record["pid"] == os.getpid() and record["folder"] == other_servers._identity(tmp_path / "data")


def test_an_empty_record_of_nobody_goes_at_the_next_start(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    folder = tmp_path / other_servers.FOLDER
    folder.mkdir()
    (folder / "999999999.json").write_bytes(b"")
    (folder / "1.json").write_bytes(b"")  # a process has that number: it may be about to write
    other_servers.register()
    assert sorted(map(other_servers._number, folder.iterdir())) == sorted(["1", str(os.getpid())])


def test_a_record_never_gets_another_program_ended(tmp_path, program):
    p = program("my-editor.py")
    _put(tmp_path, _record_of(p.pid))
    assert other_servers.end_others(tmp_path) == {"ended": 0, "left": [str(p.pid)]}
    assert p.poll() is None


def test_a_process_number_used_again_since_is_left_alone(tmp_path, program):
    p = program("open-omniscience")
    record = _record_of(p.pid)
    record["started"] -= 500
    if "ticks" in record:
        record["ticks"] -= 500
    _put(tmp_path, record)
    assert other_servers.end_others(tmp_path) == {"ended": 0, "left": []}, "its server is gone"
    assert p.poll() is None


@pytest.mark.parametrize("record", [
    None, [], {}, "x", {"pid": "a"}, {"pid": -1, "started": 1.0}, {"pid": 10**30, "started": 1.0}, {"pid": 0, "started": 1.0}, {"pid": None, "started": None},
])
def test_a_record_that_cannot_be_read_ends_nothing(tmp_path, record):
    _put(tmp_path, record)
    got = other_servers.end_others(tmp_path)
    assert got["ended"] == 0 and len(got["left"]) <= 1


def test_a_server_of_another_computer_is_named_with_its_computer(tmp_path):
    _put(tmp_path, {"pid": 77, "started": 1.0, "host": "the-other\n one", "machine": "m"})
    assert other_servers.end_others(tmp_path) == {"ended": 0, "left": ["77 (the-other one)"]}


@pytest.mark.skipif(sys.platform != "linux", reason="the kernel's mark of the boot is Linux's")
def test_a_changed_computer_name_changes_nothing_while_the_computer_is_on(tmp_path, program, monkeypatch):
    p = program("open-omniscience")
    mine = owner_record()
    _put(tmp_path, _record_of(p.pid))
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    other_servers.register()
    monkeypatch.setattr("platform.node", lambda: "renamed")
    assert other_servers.is_this_process(mine)
    assert other_servers.end_others(tmp_path) == {"ended": 1, "left": []}
    other_servers.unregister()
    assert _files(tmp_path / other_servers.FOLDER) == ["4242.json"]


# -- a wipe that another process is at -------------------------------------------------------------------------------


def _at_it(base: Path, by: object) -> None:
    (base / wipe_marker.MARKER_NAME).write_text(json.dumps({"v": 1, "by": by}), encoding="utf-8")


def _mark_of(pid: int) -> dict:
    return {k: v for k, v in _record_of(pid).items() if k not in ("host", "machine")}


def test_a_wipe_under_way_in_another_process_is_neither_ended_nor_repeated(tmp_path, monkeypatch, program, capsys):
    from src import diagnostics
    from src.api import main
    from src.backup import country_migration
    from src.safety import uninstall

    base = tmp_path / "data"
    base.mkdir()
    (base / "a.bin").write_bytes(b"x")
    p = program("open-omniscience")
    _put(base, _record_of(p.pid))
    _at_it(base, _mark_of(p.pid))
    monkeypatch.setenv("OO_DATA_DIR", str(base))
    was = _files(base)
    with pytest.raises(wipe_marker.WipeRunning) as refused:
        panic.panic_wipe(confirm=True)
    assert refused.value.pid == p.pid and str(refused.value) == wipe_marker.STILL_RUNNING
    with pytest.raises(wipe_marker.WipeRunning):
        uninstall.request_uninstall(confirm=True, wipe_data=True, _spawn=lambda *a: pytest.fail("it would stop the wipe"), _arm_shutdown=lambda: pytest.fail("as above"))
    with pytest.raises(SystemExit) as end:
        main._panic_cli(force=True)
    assert end.value.code == 3 and f"process {p.pid}" in capsys.readouterr().out
    assert country_migration.main(["--estimate"]) == 2 and wipe_marker.STILL_RUNNING in capsys.readouterr().err
    assert diagnostics.run_doctor() == 1 and f"still running (process {p.pid})" in capsys.readouterr().out
    assert p.poll() is None and _files(base) == was

    p.kill()
    p.wait(30)
    assert wipe_marker.elsewhere(base) is None and wipe_marker.phase() == "asked", "cut: it is asked about"
    assert country_migration.main(["--estimate"]) == 2 and wipe_marker.NOT_FINISHED in capsys.readouterr().err
    assert diagnostics.run_doctor() == 1 and wipe_marker.NOT_FINISHED in capsys.readouterr().out
    assert _files(base) == was, "neither opens or makes anything there"


def test_a_file_that_only_names_a_running_program_holds_up_no_wipe(tmp_path, program):
    base = tmp_path / "data"
    base.mkdir()
    editor = program("an-editor")
    gone = _mark_of(program("open-omniscience").pid) | {"pid": 4_000_000}
    for by in (_mark_of(editor.pid), gone, None, 7, "x", {"pid": "a"}, owner_record()):
        _at_it(base, by)
        assert wipe_marker.elsewhere(base) is None, by
    _at_it(base, _mark_of(editor.pid))
    assert panic.panic_wipe(base, confirm=True)["removed"] is True and not base.exists()
    assert editor.poll() is None


def test_a_start_beside_a_running_wipe_waits_for_it_and_answers_nothing(tmp_path, program):
    base = tmp_path / "data"
    base.mkdir()
    p = program("open-omniscience")
    _put(base, _record_of(p.pid))
    _at_it(base, _mark_of(p.pid))
    got = _start(tmp_path, "wait", OO_DB_PLAINTEXT="1", AT_IT=str(p.pid))
    assert got["state"] == "wipe-unfinished" and got["wipe"] == ["running", p.pid]
    assert [a["detail"] for a in got["answers"]] == [wipe_marker.STILL_RUNNING] * 4 + ["An emergency wipe is still running."]
    assert got["there"] is True and got["runs"] is True and p.poll() is None
    assert got["then"] == ["ended", 409, 503]


def test_one_that_may_not_be_ended_is_named(tmp_path, program, monkeypatch):
    import psutil

    p = program("open-omniscience")
    _put(tmp_path, _record_of(p.pid))

    def refused(self):
        raise psutil.AccessDenied(self.pid)

    monkeypatch.setattr(psutil.Process, "kill", refused)
    assert other_servers.end_others(tmp_path) == {"ended": 0, "left": [str(p.pid)]}
    monkeypatch.undo()
    monkeypatch.setattr(psutil.Process, "kill", lambda self: None)  # the call went through and the process goes on
    monkeypatch.setattr(other_servers, "_GONE_WAIT_S", 0.05)
    assert other_servers.end_others(tmp_path) == {"ended": 0, "left": [str(p.pid)]}


def test_this_process_is_never_ended_nor_named(tmp_path):
    _put(tmp_path, owner_record(), str(os.getpid()))
    (tmp_path / "session_state.json").write_text(json.dumps({"owner": owner_record()}), encoding="utf-8")
    assert other_servers.end_others(tmp_path) == {"ended": 0, "left": []}


# -- the records --------------------------------------------------------------------------------------------------------


def test_a_start_drops_the_records_of_the_dead_and_keeps_those_it_cannot_judge(tmp_path, monkeypatch, program):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    gone = _record_of(program("a").pid) | {"pid": 4_000_000}
    _put(tmp_path, gone, "4000000")
    _put(tmp_path, {"pid": 5, "started": 1.0, "host": "elsewhere", "machine": machine_tag()}, "5")
    other_servers.register()
    assert sorted(map(other_servers._number, (tmp_path / other_servers.FOLDER).iterdir())) == sorted(["5", str(os.getpid())])
    other_servers.unregister()
    assert [p.stem for p in (tmp_path / other_servers.FOLDER).iterdir()] == ["5"]
    assert other_servers.FOLDER in APP_DIRS  # so a wipe or an uninstall of a shared folder takes it too


def test_a_server_in_another_container_with_the_same_number_keeps_its_record(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    theirs = owner_record() | {"host": "another-container"}
    if "pidns" in theirs:
        theirs["pidns"] += 1  # what makes it another one, whatever the names are
    _put(tmp_path, theirs, other_servers._own_name(theirs).removesuffix(".json"))
    _put(tmp_path, theirs, str(os.getpid()))
    other_servers.register()
    assert len(list((tmp_path / other_servers.FOLDER).iterdir())) == 3
    named = f"{os.getpid()} (another-container)"
    assert other_servers.end_others(tmp_path) == {"ended": 0, "left": [named, named]}
    other_servers.unregister()
    assert len(list((tmp_path / other_servers.FOLDER).iterdir())) == 2


def test_a_record_is_never_written_through_a_link_nor_into_a_folder_that_is_not_there(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    other_servers.register()
    assert not (tmp_path / "data").exists()
    (tmp_path / "data").mkdir()
    (tmp_path / "elsewhere").mkdir()
    try:
        (tmp_path / "data" / other_servers.FOLDER).symlink_to(tmp_path / "elsewhere")
    except OSError:
        pytest.skip("no links here")
    other_servers.register()
    assert list((tmp_path / "elsewhere").iterdir()) == []


# -- what the wipe says -------------------------------------------------------------------------------------------------


def _wiped(tmp_path: Path) -> dict:
    base = tmp_path / "data"
    base.mkdir(exist_ok=True)
    (base / "session_hwm.json").write_text("{}", encoding="utf-8")
    return panic.panic_wipe(base, confirm=True)


def test_the_others_end_before_the_first_step_of_the_erase(tmp_path, monkeypatch):
    order: list[str] = []
    real = panic._close_database_now
    monkeypatch.setattr(other_servers, "end_others", lambda base: (order.append("others"), {"ended": 0, "left": []})[1])
    monkeypatch.setattr(panic, "_close_database_now", lambda: (order.append("close"), real())[1])
    report = _wiped(tmp_path)
    assert order == ["others", "close"] and report["other_servers"] == {"ended": 0, "left": []} and not other_servers.left_sentence(report)


def test_one_that_could_not_be_ended_is_said_everywhere_and_the_wipe_is_never_clean(tmp_path, monkeypatch):
    monkeypatch.setattr(other_servers, "end_others", lambda base: {"ended": 0, "left": ["77 (the-other)"]})
    report = _wiped(tmp_path)
    assert report["other_holder"] != "none"
    assert "77 (the-other)" in other_servers.left_sentence(report) and "MAY BE INCOMPLETE" in other_servers.left_sentence(report)
    lines = _lines_for({**_CLEAN, "other_servers": report["other_servers"]})
    assert lines[0] == "erase may be incomplete" and any("77 (the-other)" in line for line in lines)
    page = (_ROOT / "src/static/app-backup.js").read_text(encoding="utf-8")
    assert re.search(r'const clean = holder === "none" &&[^;]* && !othersLeft\.length[^;]*;', page) and _SENTENCE in page
    for p in (_ROOT / "src/static/locales").glob("*.json"):
        text = json.loads(p.read_text(encoding="utf-8"))[_SENTENCE]
        assert "{pid}" in text and (p.stem == "en" or text != _SENTENCE), p.name


def _command_line(tmp_path: Path, *args: str, program: str = "src.api.main", **more: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OO_", "DATABASE_URL"))}
    env |= {"OO_DATA_DIR": str(tmp_path / "data"), "OO_AUDIT_DIR": str(tmp_path / "logs"), "OO_AUDIT_EARLIER_DIR": str(tmp_path / "logs"), "PYTHONPATH": str(_ROOT), **more}
    return subprocess.run([sys.executable, "-m", program, *args], env=env, cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)


@pytest.mark.parametrize("other", [False, True], ids=["alone", "one that cannot be ended"])
def test_the_terminal_s_wipe_ends_with_3_when_a_copy_may_still_be_running(tmp_path, other):
    import sqlite3

    (tmp_path / "data").mkdir()
    con = sqlite3.connect(tmp_path / "data" / "open_omniscience.db")
    con.execute("create table t(x)")
    con.commit()
    con.close()
    if other:
        _put(tmp_path / "data", {"pid": 4242, "started": 1.0, "host": "the-other", "machine": None})
    r = _command_line(tmp_path, "panic", "--yes")
    assert (r.returncode, "another copy of the app may still be running" in r.stdout) == ((3, True) if other else (0, False)), r.stdout + r.stderr


@pytest.mark.skipif(os.name == "nt", reason="the launcher is a bash script")
@pytest.mark.parametrize("wiped", ["folder gone", "still erasing", "never wiped"])
def test_the_launcher_of_an_ended_copy_makes_nothing_again(tmp_path, wiped):
    """The wipe ends the other copy hard, and its launcher used to note that end in the data folder: the folder was back after a wipe that had said "removed"."""
    from tests.test_exit_evidence import _launcher_tree, _run_launcher

    data = tmp_path / "data"
    body = {"folder gone": 'rm -rf "$OO_DATA_DIR"', "still erasing": f'rm -rf "$OO_DATA_DIR"/diagnostics/*.jsonl; echo x > "$OO_DATA_DIR/{wipe_marker.MARKER_NAME}"', "never wiped": ":"}[wiped]
    root, env = _launcher_tree(tmp_path, body + "\nsleep 0.5; kill -9 $$\n")
    r = _run_launcher(root, env | {"OO_DATA_DIR": str(data)})
    assert r.returncode == 137 and ("ended from outside" in r.stdout + r.stderr) is (wiped == "never wiped"), r.stdout + r.stderr
    time.sleep(1.0)  # what a launcher hands on to a child of its own
    rows = sorted(p.name for p in data.rglob("*.jsonl"))
    if wiped == "never wiped":
        assert "launcher_exits.jsonl" in rows
    else:
        assert rows == [] and data.exists() == (wiped == "still erasing")


def test_a_wipe_of_what_is_off_a_missing_drive_ends_nothing(tmp_path, monkeypatch):
    from src.safety import crypto_erase

    asked: list[Path] = []
    monkeypatch.setattr(other_servers, "end_others", asked.append)
    monkeypatch.setattr(crypto_erase, "_drive_state", lambda base: "absent")
    monkeypatch.setattr(crypto_erase, "_pin_drive", lambda base: 0)
    monkeypatch.setattr(crypto_erase, "_latch", lambda base: None)
    monkeypatch.setattr(panic, "_close_database_now", lambda: (_ for _ in ()).throw(RuntimeError("far enough")))
    with pytest.raises(RuntimeError, match="far enough"):
        panic.panic_wipe(confirm=True)
    assert asked == []
