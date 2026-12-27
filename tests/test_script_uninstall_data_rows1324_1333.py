"""Rows 1324, 1325, 1333, 1334: the installer scripts' uninstall finds the data where the app keeps it, and deletes only its own.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``install.sh --uninstall`` looked only at the default folder (or the one in its environment): it deleted that one and said
"Deleted data directory" while the library stayed in the folder chosen on the first-launch page, and it deleted a folder shared
with the operator's own files whole. ``install.ps1 -Uninstall -Yes`` deleted the data without a question. Both now ask
``src/safety/script_uninstall_data.py`` first.

Offline, in temporary folders: the whole script runs on a small copy of the app whose virtualenv is this Python. A question is
answered through a terminal of the test's own (POSIX), as a person answers it.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import cryptography
import pytest

from src import launch_env, paths
from src.safety import script_uninstall_data as sud
from tests.js_source_helper import ps_function_body, strip_ps_comments

REPO = Path(__file__).resolve().parents[1]
_POSIX = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="install.sh is the Linux/macOS installer")


#: What decides where the data is, and the mark of a process that has read ``oo.env``.
_NAMES = (*launch_env.NAMES, launch_env.READ_MARK)


def _answer() -> dict:
    """What the scripts are told in a new process: ``src/paths.py`` reads the pretend checkout's ``oo.env`` first."""
    os.environ.pop(launch_env.READ_MARK, None)
    paths.LAUNCH = launch_env.settle(paths._REPO_ROOT / "oo.env", paths._default_dir)
    return sud.answer()


# --- which folder, and whose ---------------------------------------------------------------------------------------------------


@pytest.fixture
def app(tmp_path, monkeypatch):
    """A pretend checkout: ``repo_root`` and ``oo.env`` in a folder of the test's own; none of the settings from outside."""
    root = tmp_path / "app"
    root.mkdir()
    (root / "pyproject.toml").write_text('name = "open-omniscience"\n', encoding="utf-8")
    monkeypatch.setattr(paths, "_REPO_ROOT", root)
    monkeypatch.setattr(paths, "LAUNCH", paths.LAUNCH)  # put back after the test: _answer() settles it again
    for name in _NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    before = dict(os.environ)
    yield root
    for name in _NAMES:  # settling loads oo.env into the environment
        os.environ.pop(name, None)
        if name in before:
            os.environ[name] = before[name]


def _library(folder: Path) -> Path:
    (folder / "keys").mkdir(parents=True)
    (folder / "keys" / "custody_ed25519.pem").write_text("k", encoding="utf-8")
    (folder / "open_omniscience.db").write_text("lib", encoding="utf-8")
    return folder


def _choose(root: Path, folder: Path, volume: str | None = None) -> None:
    lines = [f"export OO_DATA_DIR={shlex.quote(str(folder))}"] + ([f"export OO_DATA_VOLUME_ID={volume}"] if volume else [])
    (root / "oo.env").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def test_the_folder_chosen_on_the_first_page_is_the_one_and_what_the_default_one_holds_is_named(app, tmp_path):
    chosen = _library(tmp_path / "drive" / "OOS data")
    (app / "data" / "keys").mkdir(parents=True)
    _choose(app, chosen)
    got = _answer()
    assert (got["state"], got["path"], got["also"]) == ("own", str(chosen), [str(app / "data")])


@pytest.mark.parametrize("there", [True, False])
def test_with_two_libraries_nothing_is_own_until_the_person_names_one(app, tmp_path, monkeypatch, there):
    """The app opens the default one and ``scripts/launch.sh`` the recorded one (row 1403): the scripts do not choose."""
    chosen = tmp_path / "drive" / "OOS data"
    if there:
        _library(chosen)
    _library(app / "data")
    _choose(app, chosen)
    away = "" if there else " (nothing there now: its disk may not be connected)"
    got = _answer()
    assert got["state"] == "unresolved" and "set OO_DATA_DIR" in got["why"] and got["also"] == [f"{chosen}{away}", str(app / "data")]
    monkeypatch.setenv("OO_DATA_DIR", str(app / "data"))
    got = _answer()
    assert (got["state"], got["path"], got["also"]) == ("own", str(app / "data"), [f"{chosen}{away}"])


def test_the_folder_the_person_names_wins_over_the_recorded_one(app, tmp_path, monkeypatch):
    chosen, mine = _library(tmp_path / "drive" / "OOS data"), _library(tmp_path / "mine" / "OOS data")
    other = _library(tmp_path / "other") / "open_omniscience.db"
    _choose(app, chosen)
    with (app / "oo.env").open("a", encoding="utf-8", newline="\n") as f:
        f.write(f"export DATABASE_URL='sqlite:///{other}?timeout=5'\n")
    monkeypatch.setenv("OO_DATA_DIR", str(mine))
    got = _answer()
    assert (got["state"], got["path"], got["also"]) == ("own", str(mine), [str(chosen), str(other)])


def test_a_folder_that_holds_another_data_folder_of_the_install_is_never_own(app, tmp_path, monkeypatch):
    outer = _library(tmp_path / "outer" / "OOS data")
    inner = _library(outer / "corpus" / "OOS data")
    _choose(app, inner)
    monkeypatch.setenv("OO_DATA_DIR", str(outer))
    got = _answer()
    assert got["state"] == "shared" and got["path"] == str(outer)
    monkeypatch.setattr(sud, "_judge", lambda _folder: ("own", ""))  # on its own, whatever the other questions say
    got = _answer()
    assert got["state"] == "shared" and str(inner) in got["why"]


def test_a_mark_from_a_terminal_the_app_opened_is_not_believed(tmp_path):
    """In a process whose parent read the file, ``src/paths.py`` does not read it again; for the scripts it does."""
    root = tmp_path / "app"
    shutil.copytree(REPO / "src", root / "src", ignore=shutil.ignore_patterns("static", "__pycache__"))
    (root / "pyproject.toml").write_text('name = "open-omniscience"\n', encoding="utf-8")
    chosen = _library(tmp_path / "drive" / "OOS data")
    _choose(root, chosen)
    before = sorted(tmp_path.rglob("*"))
    for mark in ({}, {launch_env.READ_MARK: "1"}, {launch_env.READ_MARK: launch_env.BY_SHELL}):
        out = subprocess.run([sys.executable, "-m", "src.safety.script_uninstall_data", "--json"], cwd=root, capture_output=True, text=True,
                             env={**_env(tmp_path, **mark), "PYTHONPATH": str(root)}, timeout=120)
        got = json.loads(out.stdout)
        assert (got["state"], got["path"]) == ("own", str(chosen)), (mark, out.stderr)
    shutil.move(str(chosen), str(tmp_path / "unplugged"))
    out = subprocess.run([sys.executable, "-m", "src.safety.script_uninstall_data", "--json"], cwd=root, capture_output=True, text=True,
                         env={**_env(tmp_path), "PYTHONPATH": str(root)}, timeout=120)
    assert json.loads(out.stdout)["state"] == "missing" and not chosen.exists()
    shutil.move(str(tmp_path / "unplugged"), str(chosen))
    assert [p for p in sorted(tmp_path.rglob("*")) if "__pycache__" not in p.parts] == before, "the question made or removed something"


def test_the_default_folder_is_own_and_nothing_is_made(app):
    assert _answer()["state"] == "missing"
    assert not (app / "data").exists()
    _library(app / "data")
    assert _answer() == {"state": "own", "path": str(app / "data"), "why": "", "also": []}


def test_a_folder_that_holds_anything_else_is_never_own(app, tmp_path, monkeypatch):
    for folder, set_env in ((app / "data", False), (tmp_path / "x" / "OOS data", True), (tmp_path / "shared", True)):
        _library(folder)
        (folder / "thesis.txt").write_text("mine", encoding="utf-8")
        if set_env:
            monkeypatch.setenv("OO_DATA_DIR", str(folder))
        got = _answer()
        assert got["state"] == "shared" and got["path"] == str(folder), folder


@pytest.mark.parametrize("entry", ["keys/id_rsa", "models/mine.gguf", "models/huggingface/mine.txt", "cache/mine/x"])
def test_a_file_of_the_operators_inside_the_apps_folders_makes_it_shared(app, entry):
    _library(app / "data")
    f = app / "data" / entry
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("mine", encoding="utf-8")
    got = _answer()
    assert got["state"] == "shared" and f"its {entry.split('/')[0]} folder" in got["why"]


@pytest.mark.skipif(sys.platform == "win32", reason="a link needs a right most Windows accounts lack")
def test_a_library_behind_a_link_in_the_data_folder_is_named(app, tmp_path):
    """The link goes as a link; the library it leads to stays on its disk, and the scripts say where."""
    data = _library(app / "data")
    kept = tmp_path / "big" / "lib.db"
    kept.parent.mkdir()
    (data / "open_omniscience.db").rename(kept)
    (data / "open_omniscience.db").symlink_to(kept)
    got = _answer()
    assert (got["state"], got["also"]) == ("own", [str(kept)])
    kept.rename(tmp_path / "unplugged.db")
    got = _answer()
    assert got["state"] == "own" and got["also"] == [f"{kept} (nothing there now: its disk may not be connected)"]


def test_the_folder_around_the_data_folder_is_named_only_when_it_holds_more(app):
    chosen = _library(app / "data" / "OOS data")
    _choose(app, chosen)
    assert _answer()["also"] == []
    _library(app / "data")
    assert _answer()["also"] == [str(app / "data")]


def test_a_name_never_reaches_the_terminal_raw(app):
    if sys.platform == "win32":
        assert sud._said("a\x1b[31m\r") == "a?[31m?"
        return
    _library(app / "data")
    (app / "data" / "a\x1b[31mb\r").write_text("x", encoding="utf-8")
    assert "a?[31mb?" in _answer()["why"]


def test_the_home_folder_is_shared(app, tmp_path, monkeypatch):
    _library(tmp_path / "home")
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "home"))
    got = _answer()
    assert got["state"] == "shared" and "home folder" in got["why"]


def test_a_drive_that_is_away_or_another_one_is_missing(app, tmp_path):
    folder = tmp_path / "drive" / "OOS data"
    _choose(app, folder, "aaaa")
    assert _answer()["state"] == "missing"
    _library(folder)
    assert _answer()["state"] == "missing"  # no marker: not known to be the drive chosen
    (folder / ".oos-volume").write_text(json.dumps({"id": "bbbb"}), encoding="utf-8")
    got = _answer()
    assert got["state"] == "missing" and "another drive" in got["why"]
    (folder / ".oos-volume").write_text(json.dumps({"id": "aaaa"}), encoding="utf-8")
    assert _answer()["state"] == "own"


def test_an_env_file_that_cannot_be_read_with_certainty_is_unresolved(app):
    _library(app / "data")
    (app / "oo.env").write_text("export OO_DATA_DIR=$HOME/x\n", encoding="utf-8", newline="\n")
    got = _answer()
    assert got["state"] == "unresolved" and got["also"] == [str(app / "data")]


def test_an_env_file_nobody_can_read_is_named_when_the_person_names_the_folder(app, monkeypatch):
    _library(app / "data")
    (app / "oo.env").write_text("export OO_DATA_DIR=$HOME/x\n", encoding="utf-8", newline="\n")
    monkeypatch.setenv("OO_DATA_DIR", str(app / "data"))
    got = _answer()
    assert got["state"] == "own" and got["also"] == [f"the folder named in {app / 'oo.env'}, which could not be read with certainty"]


def test_what_a_file_manager_leaves_does_not_make_the_folder_shared(app):
    _library(app / "data")
    for name in ("", "keys", "models", "models/ollama", "cache", "wiki_dumps"):
        (app / "data" / name).mkdir(parents=True, exist_ok=True)
        (app / "data" / name / ".DS_Store").write_text("x", encoding="utf-8")
    assert _answer()["state"] == "own"
    (app / "data" / "models" / "mine.gguf").write_text("x", encoding="utf-8")
    assert _answer()["why"].endswith(": mine.gguf")
    (app / "data" / "models" / "mine.gguf").unlink()
    (app / "data" / "models" / "ollama" / "mine.txt").write_text("x", encoding="utf-8")
    assert _answer()["why"].endswith(": ollama")


def test_a_relative_folder_is_never_own_whatever_set_it(app, monkeypatch):
    monkeypatch.setattr(paths, "_is_source_checkout", lambda: False)
    monkeypatch.setenv("XDG_DATA_HOME", "rel")
    monkeypatch.chdir(app)
    _library(app / "rel" / "open-omniscience")
    assert _answer()["state"] == "unresolved"


@pytest.mark.parametrize("url", ["sqlite:///{}?timeout=5", "sqlite+pysqlite:///{}", "sqlite+pysqlite:///{}?x=1&y=2"])
def test_a_library_kept_elsewhere_is_named_however_it_is_written(app, tmp_path, monkeypatch, url):
    _library(app / "data")
    other = _library(tmp_path / "other") / "open_omniscience.db"
    monkeypatch.setenv("DATABASE_URL", url.format(other))
    assert _answer()["also"] == [str(other)]
    other.unlink()
    monkeypatch.setenv("OO_COLUMNAR_DIR", str(tmp_path / "col"))
    away = "(nothing there now: its disk may not be connected)"
    assert _answer()["also"] == [f"{other} {away}", f"{tmp_path / 'col'} {away}"]


def test_a_library_kept_elsewhere_is_named(app, tmp_path, monkeypatch):
    _library(app / "data")
    other = _library(tmp_path / "other") / "open_omniscience.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{other}")
    assert _answer()["also"] == [str(other)]


@pytest.mark.skipif(sys.platform == "win32", reason="a link needs an administrator on Windows")
def test_a_link_and_a_path_that_is_not_full_are_never_own(app, tmp_path, monkeypatch):
    _library(tmp_path / "real")
    (app / "data").symlink_to(tmp_path / "real")
    assert _answer()["state"] == "link"
    monkeypatch.setenv("OO_DATA_DIR", "data")
    assert _answer()["state"] == "unresolved"
    # ".." after a link: the app opens far/OOS data; the path shortened would name another library
    (tmp_path / "far" / "in").mkdir(parents=True)
    _library(tmp_path / "far" / "OOS data")
    _library(tmp_path / "near" / "OOS data")
    (tmp_path / "near" / "l").symlink_to(tmp_path / "far" / "in")
    monkeypatch.setenv("OO_DATA_DIR", f"{tmp_path}/near/l/../OOS data")
    got = _answer()
    assert got["state"] == "unresolved" and got["also"][0].endswith("near/l/../OOS data")


# --- the whole scripts ---------------------------------------------------------------------------------------------------------


@pytest.fixture
def copy(tmp_path):
    """A small copy of the app with a virtualenv that is this Python."""
    root = tmp_path / "app"
    root.mkdir()
    shutil.copy(REPO / "pyproject.toml", root / "pyproject.toml")
    sh = (REPO / "install.sh").read_text(encoding="utf-8")
    assert sh.count("HAVE_WHIPTAIL=1; fi") == 1  # its questions in plain text, whatever this machine has installed
    (root / "install.sh").write_text(sh.replace("HAVE_WHIPTAIL=1; fi", "HAVE_WHIPTAIL=0; fi"), encoding="utf-8", newline="\n")
    # not Windows: only the guard that refuses to run elsewhere is turned off
    ps1 = (REPO / "install.ps1").read_text(encoding="utf-8")
    assert ps1.count("if ($env:OS -ne 'Windows_NT') {") == 1
    (root / "install.ps1").write_text(
        ps1 if sys.platform == "win32" else ps1.replace("if ($env:OS -ne 'Windows_NT') {", "if ($false) {"), encoding="utf-8")
    (root / "src" / "safety").mkdir(parents=True)
    shutil.copy(REPO / "src" / "safety" / "uninstall.py", root / "src" / "safety" / "uninstall.py")
    (tmp_path / "home" / "Desktop").mkdir(parents=True)
    return root


def _venv(root: Path) -> None:
    """The virtualenv's Python: this one, run on this repository's code with ``root`` as the app's folder."""
    code = ("import os, sys; from pathlib import Path; from src import launch_env, paths; from src.safety import script_uninstall_data as s; "
            f"paths._REPO_ROOT = Path({str(root)!r}); os.environ.pop(launch_env.READ_MARK, None); "
            "paths.LAUNCH = launch_env.settle(paths._REPO_ROOT / 'oo.env', paths._default_dir); sys.exit(s.main(sys.argv[1:]))")
    if sys.platform == "win32":
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(root / ".venv")], check=True, timeout=120)
        (root / ".venv" / "Lib" / "site-packages" / "app.pth").write_text(f"{root}\n{Path(cryptography.__file__).parents[1]}\n", encoding="utf-8")
        shutil.rmtree(root / "src")
        shutil.copytree(REPO / "src", root / "src", ignore=shutil.ignore_patterns("static", "__pycache__"))
        return
    for sub in ("bin/python", "Scripts/python.exe"):
        f = root / ".venv" / sub
        f.parent.mkdir(parents=True)
        f.write_text(f"#!/bin/sh\nshift 2\ncd {shlex.quote(str(REPO))} && exec {shlex.quote(sys.executable)} -c {shlex.quote(code)} \"$@\"\n",
                     encoding="utf-8")
        f.chmod(0o755)


def _env(tmp_path: Path, **more: str) -> dict[str, str]:
    drop = {*_NAMES, "OO_ASSUME_YES"}
    base = {k: v for k, v in os.environ.items() if k not in drop}
    return {**base, "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"), "LOCALAPPDATA": str(tmp_path / "home" / "local"),
            "TERM": "dumb", **more}


def _typed(argv: list[str], env: dict[str, str], cwd: Path, answers: str) -> str:
    """Run ``argv`` on a terminal of its own and type ``answers``, one per question; what it said."""
    import pty
    import select
    import time

    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - the child
        try:
            os.chdir(cwd)
            os.execvpe(argv[0], argv, env)
        finally:
            os._exit(127)
    said, left, asked, end = b"", list(answers), 0, time.monotonic() + 90
    try:
        while time.monotonic() < end:
            if not select.select([fd], [], [], 1)[0]:
                continue
            try:
                got = os.read(fd, 65536)
            except OSError:
                break
            if not got:
                break
            said += got
            while left and said.count(b"[y/N]") > asked:
                asked += 1
                os.write(fd, left.pop(0).encode() + b"\n")
        else:
            os.kill(pid, 9)
    finally:
        os.waitpid(pid, 0)
        os.close(fd)
    return said.decode("utf-8", "replace")


def _sh(root: Path, tmp_path: Path, answers: str, **more: str) -> str:
    return _typed(["bash", str(root / "install.sh"), "--uninstall"], _env(tmp_path, **more), root, answers)


@_POSIX
def test_install_sh_deletes_the_chosen_folder_and_not_the_default_one(copy, tmp_path):
    _venv(copy)
    chosen = _library(tmp_path / "drive" / "OOS data")
    (_library(copy / "data") / "open_omniscience.db").unlink()  # its keys are left there
    _choose(copy, chosen)
    said = _sh(copy, tmp_path, "yyy")
    assert f"Deleted data directory: {chosen}" in said and not chosen.exists()
    assert (copy / "data" / "keys" / "custody_ed25519.pem").exists() and not (copy / ".venv").exists()
    assert said.index(str(copy / "data")) < said.index("Proceed with removing")


@_POSIX
def test_install_sh_deletes_neither_of_two_libraries_and_the_one_the_person_names(copy, tmp_path):
    _venv(copy)
    chosen = _library(tmp_path / "drive" / "OOS data")
    _library(copy / "data")
    _choose(copy, chosen)
    said = _sh(copy, tmp_path, "yyy")
    assert "Deleted" not in said and "Also DELETE" not in said and "No data was deleted" in said
    assert (chosen / "open_omniscience.db").exists() and (copy / "data" / "open_omniscience.db").exists()
    assert max(said.index(str(chosen)), said.index(str(copy / "data")), said.index("set OO_DATA_DIR")) < said.index("Proceed with removing")
    _venv(copy)
    said = _sh(copy, tmp_path, "yyy", OO_DATA_DIR=str(chosen))
    assert not chosen.exists() and (copy / "data" / "open_omniscience.db").exists() and f"Deleted data directory: {chosen}" in said


@_POSIX
def test_install_sh_never_deletes_a_shared_folder(copy, tmp_path):
    _venv(copy)
    shared = _library(tmp_path / "shared")
    (shared / "thesis.txt").write_text("mine", encoding="utf-8")
    said = _sh(copy, tmp_path, "yyy", OO_DATA_DIR=str(shared))
    assert (shared / "thesis.txt").exists() and (shared / "open_omniscience.db").exists()
    assert "Deleted" not in said and "Also DELETE" not in said and "No data was deleted" in said
    assert said.index("which this script never deletes") < said.index("Proceed with removing")


@_POSIX
@pytest.mark.parametrize("broken", ["no python", "python fails", "half an answer", "a drive that is away"])
def test_install_sh_deletes_no_data_when_it_cannot_tell(copy, tmp_path, broken):
    _library(copy / "data")
    away = tmp_path / "drive" / "OOS data"
    _choose(copy, away, "aaaa")
    if broken == "a drive that is away":
        _venv(copy)
    else:
        py = copy / ".venv" / "bin" / "python"
        py.parent.mkdir(parents=True)
        if broken != "no python":
            half = f"printf 'own\\0{copy / 'data'}\\0'" if broken == "half an answer" else "exit 3"
            py.write_text(f"#!/bin/sh\n{half}\n", encoding="utf-8")
            py.chmod(0o755)
    said = _sh(copy, tmp_path, "yyy")
    assert (copy / "data" / "open_omniscience.db").exists() and not away.exists()
    assert "Deleted" not in said and "No data was deleted" in said
    assert str(away) in said and str(copy / "data") in said


def _powershell() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


@_POSIX
@pytest.mark.parametrize("how", ["recorded", "database url", "no python"])
def test_install_sh_keeps_a_virtualenv_with_data_inside(copy, tmp_path, how):
    """Row 1506: the script said "kept" of the library and then removed the .venv with it."""
    inside = _library(copy / ".venv" / "OOS data")
    more = {}
    if how == "no python":
        _choose(copy, tmp_path / "elsewhere")
    else:
        _venv(copy)
        if how == "recorded":
            _choose(copy, inside)
        else:
            (inside / "open_omniscience.db").rename(inside / "mine.sqlite")
            more["DATABASE_URL"] = f"sqlite:///{inside / 'mine.sqlite'}"
    said = _sh(copy, tmp_path, "yn", **more)
    assert (inside / "keys" / "custody_ed25519.pem").exists() and len(list(inside.iterdir())) == 2, said
    assert "Proceed with removing the launcher?" in said and "The virtualenv was kept, because data of the app was inside it" in said, said
    assert "Removed virtualenv" not in said and said.index("data of the app is inside it") < said.index("Proceed with removing"), said


@pytest.mark.skipif(os.name != "posix", reason="install.sh")
@pytest.mark.parametrize("python, setting", [
    ("named", "export DATABASE_URL='sqlite:///{0}/mine.sqlite\n"), (False, "export DATABASE_URL='sqlite:///{0}/mine.sqlite'\n"), (True, "export DATABASE_URL='sqlite:///{0}/mine.sqlite\n"),
    (False, "export OO_DATA_DIR='{0}'\n")])
def test_install_sh_keeps_a_virtualenv_a_setting_points_into_when_nobody_can_say_where_the_data_is(copy, tmp_path, python, setting):
    inside = _library(copy / ".venv" / "OOS data")
    if python:
        _venv(copy)
    (inside / "open_omniscience.db").rename(inside / "mine.sqlite")
    (inside / "keys" / "custody_ed25519.pem").rename(inside / "keys" / "other.pem")
    (copy / "oo.env").write_text(setting.format(inside), encoding="utf-8")
    # "named": the person did what the first run said, and named the data folder in the terminal
    said = _sh(copy, tmp_path, "ynn", **({"OO_DATA_DIR": str(_library(copy / "data"))} if python == "named" else {}))
    assert (inside / "mine.sqlite").exists() and "Removed virtualenv" not in said, said
    assert "the place named in" in said and "Data deleted" not in said, said


@pytest.mark.skipif(os.name != "posix", reason="install.sh")
@pytest.mark.parametrize("name", ["custody_ed25519.pem", "analytics.duckdb"])
def test_install_sh_finds_the_apps_own_files_in_a_virtualenv_when_nothing_names_them(copy, tmp_path, name):
    (copy / ".venv" / "kept").mkdir(parents=True)
    (copy / ".venv" / "kept" / name).write_bytes(b"x")
    said = _sh(copy, tmp_path, "y")
    assert (copy / ".venv" / "kept" / name).exists() and "Removed virtualenv" not in said, said


@pytest.mark.skipif(_powershell() is None, reason="needs pwsh/powershell")
@pytest.mark.parametrize("answered", [True, False])
def test_install_ps1_keeps_a_virtualenv_with_data_inside(copy, tmp_path, answered):
    inside = _library(copy / ".venv" / "OOS data")
    if answered:
        _venv(copy)
        _choose(copy, inside)
    said = _ps(copy, tmp_path, "-Yes")
    assert (inside / "open_omniscience.db").exists() and "The .venv was kept" in said and "Removed .venv" not in said, said


_NOT_TYPED = "    if ([Console]::IsInputRedirected) { return $false }\n"


def _ps(root: Path, tmp_path: Path, *args: str, answers: str = "", **more: str) -> str:
    exe = _powershell()
    assert exe is not None
    argv = [exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(root / "install.ps1"), "-Uninstall", *args]
    if sys.platform != "win32":
        argv[2:4] = []
    if answers:  # the refusal of an answer that is not typed is turned off, so that Read-Host takes these
        script = (root / "install.ps1").read_text(encoding="utf-8")
        assert script.count(_NOT_TYPED) == 1
        (root / "install.ps1").write_text(script.replace(_NOT_TYPED, ""), encoding="utf-8")
    out = subprocess.run(argv, input="".join(a + "\n" for a in answers), capture_output=True, text=True, encoding="utf-8", errors="replace",
                         env=_env(tmp_path, **more), cwd=root, timeout=180)
    return out.stdout + out.stderr


@pytest.mark.skipif(_powershell() is None, reason="needs pwsh/powershell")
def test_install_ps1_yes_never_deletes_data_and_leaves_the_shared_python(copy, tmp_path):
    _venv(copy)
    _library(copy / "data")
    python = tmp_path / "home" / "local" / "Open-Omniscience" / "python-x64"
    if sys.platform == "win32":
        python.mkdir(parents=True)
    said = _ps(copy, tmp_path, "-Yes")
    assert (copy / "data" / "open_omniscience.db").exists() and not (copy / ".venv").exists(), said
    assert "Data kept at" in said and "Data deleted" not in said
    assert sys.platform != "win32" or python.is_dir() and "Left in place" in said


@pytest.mark.skipif(_powershell() is None, reason="needs pwsh/powershell")
def test_install_ps1_removes_nothing_from_a_folder_that_is_not_the_apps(copy, tmp_path):
    other = tmp_path / "project"
    (other / ".venv").mkdir(parents=True)
    _library(other / "data")
    (other / "pyproject.toml").write_text('[project]\nname = "mine"\n', encoding="utf-8")
    said = _ps(copy, tmp_path, "-Yes", "-Path", str(other))
    assert (other / ".venv").is_dir() and (other / "data" / "open_omniscience.db").exists()
    assert "Nothing was removed" in said


@pytest.mark.skipif(_powershell() is None, reason="needs pwsh/powershell")
@pytest.mark.parametrize("answers", ["yn", "yy"])
def test_install_ps1_deletes_the_data_on_two_answers_only(copy, tmp_path, answers):
    _venv(copy)
    _library(copy / "data")
    said = _ps(copy, tmp_path, "-Yes", answers=answers)
    assert (copy / "data").exists() is (answers == "yn"), said
    assert ("Data deleted:" in said) is (answers == "yy"), said


@pytest.mark.skipif(_powershell() is None, reason="needs pwsh/powershell")
@pytest.mark.parametrize("two", [False, True])
def test_install_ps1_follows_the_recorded_folder_and_never_takes_the_default_one_around_it(copy, tmp_path, two):
    """Row 1403: the app reads ``oo.env`` on Windows too. Here the folder it names is inside ``data``."""
    _venv(copy)
    chosen = _library(copy / "data" / "OOS data")
    (copy / "data" / "notes.txt").write_text("mine", encoding="utf-8")
    if two:
        (copy / "data" / "open_omniscience.db").write_text("lib", encoding="utf-8")
    _choose(copy, chosen)
    said = _ps(copy, tmp_path, "-Yes", answers="yy")
    assert (copy / "data" / "notes.txt").exists() and chosen.exists() is two, said
    assert ("Data deleted:" in said) is (not two) and ("set OO_DATA_DIR" in said) is two, said


def test_install_ps1_asks_for_data_only_at_the_keyboard():
    ps = strip_ps_comments((REPO / "install.ps1").read_text(encoding="utf-8"))
    ask = ps_function_body(ps, "Confirm-DataDeletion")
    assert "$Yes" not in ask and "IsInputRedirected) { return $false }" in ask
    block = ps[ps.index("if ($Uninstall) {"):ps.index("if ($Check) {")]
    assert block.count("Confirm-DataDeletion") == 2 and "-Path $vendoredRoot" not in block
