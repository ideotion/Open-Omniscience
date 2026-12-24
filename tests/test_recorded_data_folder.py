"""The data folder recorded in ``oo.env`` is the one every entry point uses, and the terminal erase never says it is done when it
erased another folder, or nothing.

Every erase here runs in a COPY of the app under ``tmp_path``, with HOME, the state, log and data folders inside it, and the target
is read back and checked to be inside it before the command runs.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from src import launch_env
from src.launch_env import DATA_DIR, READ_MARK, holds_library, read, refusal, settle

REPO = Path(__file__).resolve().parents[1]
posix_only = pytest.mark.skipif(os.name == "nt", reason="a POSIX shell's file")


def _file(folder: Path, body: str | bytes) -> Path:
    f = folder / "oo.env"
    f.write_bytes(body if isinstance(body, bytes) else body.encode())
    return f


# --- reading the file -----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("line, want", [
    ("export OO_DATA_DIR='/mnt/a b/OOS data'", "/mnt/a b/OOS data"),
    ("export OO_DATA_DIR=/mnt/a\\ b", "/mnt/a b"),
    ("export OO_DATA_DIR=\"/mnt/a b\"   # the drive", "/mnt/a b"),
    ("export OO_DATA_DIR='/mnt/it'\"'\"'s'", "/mnt/it's"),
    ("  export  OO_DATA_DIR=/x", "/x"),
    ("export OO_DATA_DIR=/old\nexport OO_DATA_DIR=/new", "/new"),
    ("# export OO_DATA_DIR=/no\nexport OO_PORT=$(echo 1)", None),
    ("export OO_DATA_DIR=", None),
    ("", None),
])
def test_plain_lines_are_read_as_the_shell_reads_them(tmp_path, line, want):
    assert read(_file(tmp_path, line + "\n")).get(DATA_DIR) == want


@posix_only
@pytest.mark.parametrize("name", ["a b", "it's", 'q"q', "é中", "tab\there", "back\\slash", "$HOME", "a`b", "x;y", "#h", "~t", "é\n"[:1] + "\x01"])
def test_what_the_installer_and_the_app_write_reads_back_exactly(tmp_path, name):
    """The two writers' own quoting: bash's ``%q`` (in both locales) and ``shlex.quote``."""
    want = f"/mnt/{name}"
    assert read(_file(tmp_path, f"export OO_DATA_DIR={shlex.quote(want)}\n"))[DATA_DIR] == want
    for locale in ("C", "C.UTF-8"):
        out = subprocess.run(["bash", "-c", 'printf "export OO_DATA_DIR=%q\\n" "$1"', "_", want], capture_output=True, check=True,
                             env={"PATH": os.environ["PATH"], "LC_ALL": locale}).stdout
        assert read(_file(tmp_path, out))[DATA_DIR] == want, (locale, out)


@pytest.mark.parametrize("line", [
    "export OO_DATA_DIR=$HOME/x", 'export OO_DATA_DIR="$HOME/x"', "export OO_DATA_DIR=`pwd`", "export OO_DATA_DIR='/unfinished",
    "OO_DATA_DIR=/not-exported", "export A=1 OO_DATA_DIR=/x", "export OO_DATA_DIR=/x B=2", "export OO_DATA_DIR=/x; rm y",
    "declare -x OO_DATA_DIR=/x", "[ -d /x ] && export OO_DATA_DIR=/x",
])
def test_a_line_only_a_shell_could_evaluate_is_refused_never_guessed(tmp_path, line):
    env: dict[str, str] = {}
    got = settle(_file(tmp_path, line + "\n"), lambda _x: tmp_path / "data", env)
    assert got.state == "unreadable" and DATA_DIR not in env
    assert "could not be read" in (refusal(got) or "")


# --- which folder it comes to ---------------------------------------------------------------------------------------------------


def _settle(tmp_path: Path, env: dict[str, str], recorded: Path | None, extra: str = ""):
    body = (f"export OO_DATA_DIR={shlex.quote(str(recorded))}\n" if recorded else "") + extra
    return settle(_file(tmp_path, body), lambda _x: tmp_path / "data", env)


def test_the_recorded_folder_and_its_drive_id_are_taken(tmp_path):
    env: dict[str, str] = {}
    got = _settle(tmp_path, env, tmp_path / "drive", "export OO_DATA_VOLUME_ID=abc\n")
    assert got.state == "recorded" and refusal(got) is None
    assert env == {DATA_DIR: str(tmp_path / "drive"), "OO_DATA_VOLUME_ID": "abc", READ_MARK: "1"}


def test_another_folder_in_the_environment_wins_and_takes_nothing(tmp_path):
    env = {DATA_DIR: str(tmp_path / "mine")}
    got = _settle(tmp_path, env, tmp_path / "drive", "export OO_DATA_VOLUME_ID=abc\nexport DATABASE_URL=sqlite:////real.db\n")
    assert got.state == "explicit" and got.recorded == tmp_path / "drive"
    assert set(env) == {DATA_DIR, READ_MARK} and env[DATA_DIR] == str(tmp_path / "mine")


def test_a_library_in_the_default_folder_is_never_swapped_for_the_recorded_one(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / launch_env.MAIN_DB).write_bytes(b"x")
    env: dict[str, str] = {}
    got = _settle(tmp_path, env, tmp_path / "drive")
    assert got.state == "two-libraries" and DATA_DIR not in env
    assert str(tmp_path / "drive") in (refusal(got) or "") and str(tmp_path / "data") in (launch_env.notice(got) or "")


def test_a_started_process_keeps_the_folder_its_parent_settled(tmp_path):
    env = {READ_MARK: "1"}
    assert _settle(tmp_path, env, tmp_path / "drive").state == "inherited" and DATA_DIR not in env


def test_a_folder_that_cannot_be_looked_into_holds_no_library():
    assert not holds_library(None) and not holds_library(Path("/nonexistent/x"))


# --- the real command, in a copy of the app -------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def app_copy(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("recorded") / "app"
    skip = shutil.ignore_patterns("__pycache__", "*.woff2")
    for name in ("src", "configs"):
        shutil.copytree(REPO / name, root / name, ignore=skip)
    shutil.copytree(REPO / "docs" / "legal", root / "docs" / "legal")
    shutil.copy(REPO / "pyproject.toml", root / "pyproject.toml")
    return root


class _Install:
    def __init__(self, app: Path, tmp: Path) -> None:
        self.app, self.tmp, self.default, self.chosen = app, tmp, app / "data", tmp / "drive" / "OOS data"
        shutil.rmtree(self.default, ignore_errors=True)
        (app / "oo.env").unlink(missing_ok=True)

    def env(self, **more: str) -> dict[str, str]:
        gone = {*launch_env.NAMES, READ_MARK, "OO_DB_PASSPHRASE", "OO_KEY_PASSPHRASE"}
        inside = {"HOME": "home", "USERPROFILE": "home", "XDG_STATE_HOME": "state", "XDG_DATA_HOME": "xdg", "TMPDIR": ".", "TEMP": ".",
                  "TMP": ".", "OO_AUDIT_DIR": "audit", "OO_AUDIT_EARLIER_DIR": "audit"}
        env = {k: v for k, v in os.environ.items() if k not in gone}
        (self.tmp / "home").mkdir(exist_ok=True)
        return {**env, **{k: str(self.tmp / v) for k, v in inside.items()}, "PYTHONPATH": str(self.app), "OO_NO_SCHEDULER": "1", **more}

    def py(self, *args: str, **more: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, *args], cwd=self.app, env=self.env(**more), capture_output=True, text=True, timeout=240)

    def library(self, folder: Path) -> Path:
        (folder / "keys").mkdir(parents=True)
        (folder / "keys" / "custody_ed25519.pem").write_text("k", encoding="utf-8")
        db = folder / launch_env.MAIN_DB
        db.write_bytes(os.urandom(20000))
        return db

    def record(self, folder: Path) -> None:
        (self.app / "oo.env").write_text(f"export OO_DATA_DIR={shlex.quote(str(folder))}\n", encoding="utf-8")

    def panic(self, *args: str, **more: str) -> subprocess.CompletedProcess:
        # Nothing runs before every target is known to be inside this test's own folders.
        probe = self.py("-c", "import src.paths as p\ntry: print(p.__file__, p.data_dir_path(), sep='\\n')\n"
                              "except OSError: print(p.__file__, p.__file__, sep='\\n')", **more)
        lines = probe.stdout.splitlines()
        assert len(lines) == 2, probe.stderr
        for line in lines:
            assert any(Path(line).resolve().is_relative_to(own.resolve()) for own in (self.app, self.tmp)), line
        return self.py("-m", "src.api.main", "panic", "--yes", *args, **more)


@pytest.fixture
def install(app_copy, tmp_path) -> _Install:
    return _Install(app_copy, tmp_path)


def test_the_terminal_erase_reaches_the_recorded_folder(install):
    db = install.library(install.chosen)
    install.record(install.chosen)
    install.default.mkdir()  # what an earlier start left there: no library
    (install.default / "session_state.json").write_text("{}", encoding="utf-8")
    r = install.panic()
    assert r.returncode == 0, r.stdout + r.stderr
    assert not db.exists() and "under " + str(install.chosen) in r.stdout
    again = install.panic()
    assert again.returncode == 3 and "ERASE FAILED: nothing of this app's data was found" in again.stdout and "Wiped" not in again.stdout


def test_the_terminal_erase_refuses_to_choose_between_two_libraries(install):
    a, b = install.library(install.chosen), install.library(install.default)
    install.record(install.chosen)
    r = install.panic()
    assert r.returncode == 2 and r.stdout.startswith("ERASE FAILED: nothing was erased."), r.stdout + r.stderr
    assert a.exists() and b.exists() and str(install.chosen) in r.stdout and str(install.default) in r.stdout
    named = install.panic(OO_DATA_DIR=str(install.chosen))
    assert named.returncode == 3 and not a.exists() and b.exists(), named.stdout + named.stderr
    assert f"library in the default folder, {install.default}" in named.stdout


def test_erasing_a_folder_that_is_not_the_recorded_one_is_never_a_success(install):
    db, other = install.library(install.chosen), install.library(install.tmp / "other")
    install.record(install.chosen)
    r = install.panic(OO_DATA_DIR=str(other.parent))
    assert r.returncode == 3 and db.exists() and not other.exists(), r.stdout + r.stderr
    assert "THE ERASE IS NOT COMPLETE" in r.stdout and str(install.chosen) in r.stdout


def test_nothing_is_erased_or_opened_when_the_record_cannot_be_read(install):
    db = install.library(install.default)
    (install.app / "oo.env").write_text('export OO_DATA_DIR="$HOME/x"\n', encoding="utf-8")
    r = install.panic()
    assert r.returncode == 2 and db.exists() and "ERASE FAILED: nothing was erased." in r.stdout, r.stdout + r.stderr
    doctor = install.py("-m", "src.api.main", "doctor")
    assert doctor.returncode == 2 and "could not be read" in doctor.stderr and "Traceback" not in doctor.stderr


def test_a_default_install_erases_its_folder_and_succeeds(install):
    db = install.library(install.default)
    r = install.panic()
    assert r.returncode == 0 and not db.exists() and "Wiped" in r.stdout, r.stdout + r.stderr


def test_the_other_commands_and_the_probe_the_installers_use_answer_the_recorded_folder(install):
    install.chosen.mkdir(parents=True)
    install.record(install.chosen)
    probe = "from src.safety.data_scope import uninstall_probe; print(uninstall_probe())"
    assert install.py("-c", probe).stdout.splitlines()[:2] == ["own", str(install.chosen)]
    (install.chosen.parent / "holiday.jpg").write_bytes(b"x")
    install.record(install.chosen.parent)
    assert install.py("-c", probe).stdout.splitlines() == ["shared", str(install.chosen.parent), "shared_folder"]
    install.record(install.tmp / "unplugged")
    assert install.py("-c", probe).stdout.splitlines()[0] == "missing" and not (install.tmp / "unplugged").exists()
    url = "from src.database.session import DATABASE_URL; print(DATABASE_URL)"
    install.record(install.chosen)
    assert "OOS data" in install.py("-c", url).stdout


@posix_only
@pytest.mark.parametrize("shared", [False, True])
def test_the_uninstall_deletes_only_a_folder_of_the_apps_own(install, shared):
    folder = install.chosen.parent if shared else install.chosen
    db = install.library(folder)
    if shared:
        (folder / "holiday.jpg").write_bytes(b"x")
    install.record(folder)
    (install.app / "assets").mkdir(exist_ok=True)
    shutil.copy(REPO / "assets/logo.txt", install.app / "assets/logo.txt")
    script = (REPO / "install.sh").read_text(encoding="utf-8")
    (install.app / "install.sh").write_text(script.replace("ask_yn() {", "ask_yn() { return 0; }\n_unused_ask() {", 1), encoding="utf-8")
    venv = install.app / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
    (venv / "python").chmod(0o755)
    r = subprocess.run(["bash", str(install.app / "install.sh"), "--uninstall"], env=install.env(), capture_output=True, text=True,
                       input="", timeout=120, cwd=install.tmp)
    assert r.returncode == 0, r.stdout + r.stderr
    assert db.exists() is shared and str(folder) in r.stdout + r.stderr
    if shared:
        assert (folder / "holiday.jpg").exists() and "kept whole" in r.stdout + r.stderr


def test_a_process_on_a_folder_of_its_own_is_given_none_of_this_installs_places():
    env = {"OO_DATA_DIR": "/a", "OO_DATA_VOLUME_ID": "x", "DATABASE_URL": "sqlite:////a.db", "OO_COLUMNAR_DIR": "/c", "PATH": "/p"}
    assert launch_env.without_data_location(env) == {"PATH": "/p"}
    for file in ("src/api/main.py", "src/monitoring/release_run.py"):
        assert "**without_data_location(os.environ)" in (REPO / file).read_text(encoding="utf-8")
