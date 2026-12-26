"""The data folder recorded in ``oo.env`` is the one every entry point uses, and the terminal erase never says it is done when it
erased another folder, or nothing.

Every erase here runs in a COPY of the app under ``tmp_path``, with HOME, the state, log and data folders inside it, and the target
is read back and checked to be inside it before the command runs.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from src import launch_env
from src.launch_env import DATA_DIR, READ_MARK, holds_library, read, refusal, settle
from tests.os_scope import scope_os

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
    ('export OO_EXTRA="$HOME/a b"\nOO_B=${HOME}\nexport OO_DATA_DIR=/x', "/x"),
    ("export OO_PORT=9000  # beside OO_DATA_DIR\nexport OO_DATA_DIR=/x", "/x"),
    ("", None),
])
def test_plain_lines_are_read_as_the_shell_reads_them(tmp_path, line, want):
    if want is not None:
        want = str(tmp_path / want)  # the path itself on POSIX; on Windows "/x" is meant from the drive the file is on
    assert read(_file(tmp_path, line + "\n")).get(DATA_DIR) == want


@pytest.mark.parametrize("value", ["~root/x", "~nosuchuser0", "~nosuchuser0\\x", "./~root/x", "././~root"])
def test_windows_never_makes_up_the_home_of_a_named_account(tmp_path, monkeypatch, value):
    """There Python answers a folder beside this account's own for any ``~name``, so an erase could have followed it. Run on every
    system: the refusal comes before Python is asked."""
    scope_os(monkeypatch, launch_env, name="nt")
    with pytest.raises(ValueError):
        launch_env._place(DATA_DIR, value, tmp_path)
    assert launch_env._place(DATA_DIR, "~", tmp_path) == str(Path("~").expanduser())


@pytest.mark.parametrize("name", [DATA_DIR, "OO_COLUMNAR_DIR", "XDG_DATA_HOME"])
@pytest.mark.parametrize("value", ["./~root/x", "./~", ".//~nosuchuser0"])
def test_a_folder_called_tilde_something_is_never_read_as_a_home(tmp_path, name, value):
    """The shell keeps ``./~root/x`` as written; Python drops the ``./`` and then answers that account's home."""
    with pytest.raises(ValueError):
        read(_file(tmp_path, f"export {name}={shlex.quote(value)}\n"))
    assert launch_env._place(name, "a/~root", tmp_path) == str(tmp_path / "a" / "~root")


@pytest.mark.skipif(os.name != "nt", reason="only Windows has drives")
@pytest.mark.parametrize("name, value", [(DATA_DIR, "Q:x"), ("OO_COLUMNAR_DIR", "Q:~x"), ("DATABASE_URL", "sqlite:///Q:x.db"),
                                          (DATA_DIR, ".\\~nosuchuser0")])
def test_a_drive_without_a_root_is_refused_on_windows(tmp_path, name, value):
    with pytest.raises(ValueError):
        launch_env._place(name, value, tmp_path)


@posix_only
@pytest.mark.parametrize("name", ["a b", "it's", 'q"q', "é中", "back\\slash", "$HOME", "a`b", "x;y", "#h", "~t", "a~1", "é", "{a,b}"])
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
    "declare -x OO_DATA_DIR=/x", "export A=1; return 0\nexport OO_DATA_DIR=/x", "A=1 exit 0\nexport OO_DATA_DIR=/x",
    "A=1; if false; then\nexport OO_DATA_DIR=/x\nA=1; fi", "HOME=/other\nexport OO_DATA_DIR=~/x", "export A=(\nexport OO_DATA_DIR=/x\n)",
    'export A="a\\"\nexport OO_DATA_DIR=/x', "A=1 &&\nexport OO_DATA_DIR=/x", "[ -d /x ] && export OO_DATA_DIR=/x", "export OO_DATA_DIR=/m{a,b}", "export OO_DATA_DIR=~+/x",
    "export OO_DATA_DIR=/m:~/y", "export OO_DATA_DIR=~nosuchuser0/x", "export OO_DATA_DIR='~nosuchuser0/x'",
    "export OO_DATA_DIR=$'/x\\ny'", "if false; then\nexport OO_DATA_DIR=/x\nfi", "return 0\nexport OO_DATA_DIR=/x",
    "export A='\nexport OO_DATA_DIR=/x\n'", "export A=b\\\nexport OO_DATA_DIR=/x",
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


def test_a_relative_place_is_meant_from_the_files_folder_as_for_the_launcher(tmp_path):
    got = read(_file(tmp_path, "export OO_DATA_DIR=mine\nexport DATABASE_URL=sqlite:///lib/a.db\nexport OO_COLUMNAR_DIR=~/col\n"))
    assert got == {DATA_DIR: str(tmp_path / "mine"), "DATABASE_URL": f"sqlite:///{tmp_path / 'lib' / 'a.db'}",
                   "OO_COLUMNAR_DIR": str(Path.home() / "col")}


def test_what_the_launchers_shell_read_is_not_read_again(tmp_path):
    """``scripts/launch.sh`` runs the file: a line only a shell can evaluate never stops the start it worked for."""
    env = {READ_MARK: launch_env.BY_SHELL, DATA_DIR: str(tmp_path / "x")}
    got = settle(_file(tmp_path, 'export OO_DATA_DIR="$HOME/x"\n'), lambda _x: tmp_path / "data", env)
    assert (got.state, got.recorded, env[READ_MARK]) == ("recorded", tmp_path / "x", "1")
    text = (REPO / "scripts" / "launch.sh").read_text(encoding="utf-8")
    assert 'set +e +o pipefail\n        # shellcheck disable=SC1091\n        . "$DIR/oo.env" || true\n        set -euo pipefail\n' in text   # bash 3.2, as on macOS
    after = text.partition('. "$DIR/oo.env" || true\n')[2]
    assert after.index("        else\n            export OO_LAUNCH_ENV_READ=shell") < after.index("\n    else\n")   # row 1554: but after an update


@pytest.mark.skipif(os.name != "posix", reason="the launcher is a shell script")
@pytest.mark.parametrize("body, mark, folder, said", [
    ("export OO_DATA_DIR='/x y'\n", "shell", "/x y", False),
    ("export OO_PORT=1\nfalse\nexport OO_DATA_DIR=/x\n", "shell", "/x", False),         # a command that fails is no damage
    ("export OO_DATA_DIR='/x\n", "", "", True),                                          # a quote never closed
    # the check and the launcher run the file under the same options, and the file's own never reach the check
    ('export OO_DATA_DIR="$(echo "${NOT_SET}/x")"\n', "", "", True), ("export OO_DATA_DIR=/drive/$NOT_SET\n", "", "", True),
    ("export OO_NOTE=$NOT_SET\n", "", "", True), ("export OO_NOTE=${NOT_SET:-a}\nexport OO_DATA_DIR=/x\n", "shell", "/x", False),
    ("export HTTPS_PROXY=socks5h://$NOT_SET:9050\n", "", "", True), ("N=x\nexport OO_DATA_DIR=/$N\n", "shell", "/x", False),
    ("if yes | head -1 >/dev/null; then export OO_DATA_DIR=/x; fi\n", "shell", "/x", False),
    ("set -euo pipefail\nexport OO_DATA_DIR=/x\n", "shell", "/x", False),
    ("set -o pipefail\nOO_DATA_DIR=/x\n", "", "", True), ("set -euo pipefail\nHTTPS_PROXY=socks5h://127.0.0.1:9050\n", "", "", True),
    ("set -o pipefail\nexport OO_FETCH_MODE=nope\n", "", "", True),
    ("export OO_DATA_DIR=/x\nexport DATABASE_URL='sqlite:////lib.db\n", "", "", True),  # nothing is taken from a damaged file
    ("OO_DATA_DIR = '/x'\n", "", "", True), ("expor OO_DATA_DIR='/x'\n", "", "", True),  # it parses, and sets nothing
    ("OO_DATA_DIR='/x'\n", "", "", True),                                               # set, and not handed to the app
    ("exit 0\nexport OO_DATA_DIR='/x'\n", "", "", True),
    ("export OO_DATA_DIR=/nowhere/my drive/oo\n", "", "", True),                         # cut at the space
    ("export OO_DATA_DIR=/nowhere/x\r\n", "", "", True),                                # a Windows line end is part of the name
    ("export OO_DATA_DIR='/nowhere/x\nexport OO_PORT='8001\n", "", "", True),           # two missing quotes that pair up
    ("DATABASE_URL='sqlite:////nowhere/x.db'\n", "", "", True), ("expor XDG_DATA_HOME=/x\n", "", "", True),
    ("export OO_DATA_DIR=/x\nexport DATABASE_URL=sqlite:////nowhere/x.db\r\n", "", "", True),
    ("export OO_DATA_DIR=/x OO_PORT=1  # a comment\n", "shell", "/x", False), ("export OO_DATA_DIR=/x ; true\n", "shell", "/x", False),
    ("export OO_DATA_DIR=/x\\ y\nexport DATABASE_URL=\nexport OO_COLUMNAR_DIR='' # none\n", "shell", "/x y", False),
    ('export OO_DATA_DIR="${XDG_DATA_HOME:-/x}/oo"\nunset DATABASE_URL\n', "shell", "/x/oo", False),       # it reads a name, or unsets it
    ("export OO_DATA_DIR_OLD=/y TEST_DATABASE_URL=z\nexport OO_NOTE='see OO_DATA_DIR'\n", "shell", "", False),
    ("export OO_DATA_DIR=/x 2>/dev/null\nexport DATABASE_URL='' OO_PORT=1\n", "shell", "/x", False),
    ("export OO_PORT=1 OO_DATA_DIR=/nowhere/my drive\n", "", "", True), ("export OO_DATA_DIR=/x\nOO_DATA_VOLUME_ID=a\n", "", "", True),
    ("export OO_DATA_DIR= /x\n", "", "", True), ("export OO_DATA_DIR '/x'\n", "", "", True), ("OO_DATA_DIR: /x\n", "", "", True),
    ("OO_DATA_DIR=/nowhere/x; export OO_DATA_DIR\nexport DATABASE_URL= OO_PORT=1\n", "shell", "/nowhere/x", False),
    ("export OO_DATA_DIR=/x\nOO_FETCH_MODE=protected\n", "", "", True), ("export OO_FETCH_MODE=protected\r\n", "", "", True),
    ("export OO_FETCH_MODE=Protected\n", "", "", True), ("expor OO_HTTP_PROXIES=a:1\n", "", "", True),
    ("HTTPS_PROXY=socks5h://127.0.0.1:9050\n", "", "", True), ("export https_proxy=socks5h://127.0.0.1:9050\r\n", "", "", True),
    ("export HTTPS_PROXY=socks5h://127.0.0.1:9050 OO_PORT=1\n", "shell", "", False),
    ("export OO_FETCH_MODE=protected\nexpor OO_HTTP_PROXY=socks5h://127.0.0.1:9050\n", "", "", True),
    ("export OO_FETCH_MODE=protected OO_HTTP_PROXY=socks5h://127.0.0.1:9050 # Tor\n", "shell", "", False),
    ("export OO_DATA_DIR=/x\necho hello\n", "shell", "/x", False),
    ("export OO_PORT=1 # OO_DATA_DIR\n# export OO_DATA_DIR=/x\n", "shell", "", False),
])
def test_the_launcher_never_goes_on_with_part_of_a_damaged_file(tmp_path, body, mark, folder, said):
    """The shell stopped at the damage and the app then opened the default folder in place of the recorded one. Now the launcher
    does not start on such a file; nor does the app when it reads the file itself (the refusal of the tests above)."""
    text = (REPO / "scripts" / "launch.sh").read_text(encoding="utf-8")
    start = text.index('if [ -f "$DIR/oo.env" ]')
    block = text[start:text.index("\nfi\n", start) + 4]
    _file(tmp_path, body)
    (tmp_path / "scripts").mkdir()
    shutil.copy(REPO / "scripts" / "oo_env_check.sh", tmp_path / "scripts")
    script = tmp_path / "part.sh"
    script.write_text("set -euo pipefail\nDIR=\"$1\"\n" + block + 'printf "%s|%s" "${OO_LAUNCH_ENV_READ:-}" "${OO_DATA_DIR:-}"\n', encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in (*launch_env.NAMES, READ_MARK) and not k.lower().endswith("_proxy")}
    r = subprocess.run(["bash", str(script), str(tmp_path)], capture_output=True, text=True, timeout=60, env=env)
    want = (1, "", True) if said else (0, f"{mark}|{folder}", False)
    assert (r.returncode, r.stdout.removeprefix("hello\n"), "is damaged" in r.stderr) == want, r
    if said and any(name in body for name in launch_env.NAMES) and "OO_FETCH_MODE" not in body:
        got = settle(tmp_path / "oo.env", lambda _x: tmp_path / "data", {})
        assert got.state == "unreadable" and "could not be read" in (refusal(got) or "")


@pytest.mark.skipif(os.name != "posix", reason="the launcher is a shell script")
def test_the_launcher_says_how_to_repair_a_broken_python_environment(tmp_path):
    """bash 3.2 (macOS) used to end at the missing file, before the message."""
    text = (REPO / "scripts" / "launch.sh").read_text(encoding="utf-8")
    start = text.index("\nset +e  # bash 3.2")
    (tmp_path / "part.sh").write_text('set -euo pipefail\nDIR="$PWD"\n' + text[start:text.index("\nfi\n", start) + 4], encoding="utf-8")
    bash = shutil.which("bash") or "bash"
    r = subprocess.run([bash, "part.sh"], capture_output=True, text=True, timeout=60, cwd=tmp_path, stdin=subprocess.DEVNULL,
                       env={"PATH": str(tmp_path)})
    assert r.returncode == 1 and "Python environment looks broken" in r.stderr, r


@pytest.mark.skipif(os.name != "posix", reason="the launcher is a shell script")
def test_the_launcher_goes_on_with_a_folder_that_is_there_under_an_odd_name(tmp_path):
    """A Windows line end made a folder called "lib\\r" on the first start: that library is the one in use, and stays it."""
    (tmp_path / "lib\r").mkdir()
    text = (REPO / "scripts" / "launch.sh").read_text(encoding="utf-8")
    start = text.index('if [ -f "$DIR/oo.env" ]')
    _file(tmp_path, f"export OO_DATA_DIR={shlex.quote(str(tmp_path / 'lib'))}\r\n")
    (tmp_path / "scripts").mkdir()
    shutil.copy(REPO / "scripts" / "oo_env_check.sh", tmp_path / "scripts")
    script = tmp_path / "part.sh"
    script.write_text("DIR=\"$1\"\n" + text[start:text.index("\nfi\n", start) + 4] + 'printf "%s|%q" "${OO_LAUNCH_ENV_READ:-}" "$OO_DATA_DIR"\n', encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in (*launch_env.NAMES, READ_MARK)}
    r = subprocess.run(["bash", str(script), str(tmp_path)], capture_output=True, text=True, timeout=60, env=env)
    assert r.stdout.startswith("shell|") and "\\r" in r.stdout, r
    # a folder the caller names wins over a file that does not speak of it
    _file(tmp_path, "export OO_PORT=1\n")
    r = subprocess.run(["bash", str(script), str(tmp_path)], capture_output=True, text=True, timeout=60, env={**env, "OO_DATA_DIR": "/own\r"})
    assert r.stdout.endswith("|$'/own\\r'"), r


@pytest.mark.skipif(os.name != "posix", reason="the launcher is a shell script")
def test_the_launcher_never_drops_a_tor_or_proxy_setting_of_a_damaged_file(tmp_path):
    """The whole launcher: it used to go on with the settings before the damage, and once with none of them, on a direct connection."""
    (tmp_path / "scripts").mkdir()
    for name in ("launch.sh", "oo_env_check.sh"):
        shutil.copy(REPO / "scripts" / name, tmp_path / "scripts")
    _file(tmp_path, "export OO_FETCH_MODE=protected\nexport OO_HTTP_PROXY=socks5h://127.0.0.1:9050\nexport OO_NOTE='broken\n")
    r = subprocess.run(["bash", str(tmp_path / "scripts" / "launch.sh")], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert r.returncode == 1 and "can't start: its settings file is damaged" in r.stderr and "not installed yet" not in r.stderr, r


def test_a_library_where_a_plain_start_finds_it_is_kept_when_the_file_moves_the_users_data_folder(tmp_path):
    def default(xdg):
        return Path(xdg or tmp_path / "home") / "app"

    (tmp_path / "home" / "app").mkdir(parents=True)
    (tmp_path / "home" / "app" / launch_env.MAIN_DB).write_bytes(b"x")
    env: dict[str, str] = {}
    got = settle(_file(tmp_path, f"export XDG_DATA_HOME={shlex.quote(str(tmp_path / 'new'))}\n"), default, env)
    assert "XDG_DATA_HOME" not in env and got.default == tmp_path / "home" / "app"


def test_an_empty_place_where_the_marked_drive_is_mounted_may_hold_a_library(tmp_path):
    assert not launch_env.may_hold_library(tmp_path) and launch_env.may_hold_library(tmp_path, "id")
    (tmp_path / launch_env.DRIVE_MARKER).write_text("{}", encoding="utf-8")
    assert not launch_env.may_hold_library(tmp_path, "id")
    from src.safety.data_volume import MARKER_NAME

    assert MARKER_NAME == launch_env.DRIVE_MARKER


def test_a_mark_that_reached_a_command_from_another_process_is_not_believed(tmp_path):
    env = {READ_MARK: "1"}
    file = _file(tmp_path, f"export OO_DATA_DIR={shlex.quote(str(tmp_path / 'drive'))}\n")
    assert settle(file, lambda _x: tmp_path / "data", env, command=True).state == "recorded"
    assert launch_env.own_command(["python", "/v/bin/open-omniscience", "doctor"]) and launch_env.own_command(["python", "-m", "src.api.main"])
    assert not launch_env.own_command(["python", "-c", "from multiprocessing.spawn import spawn_main"])


def test_the_environment_and_the_file_naming_two_places_is_said(tmp_path):
    env = {"OO_COLUMNAR_DIR": str(tmp_path / "c1")}
    got = _settle(tmp_path, env, tmp_path / "drive", f"export OO_COLUMNAR_DIR={shlex.quote(str(tmp_path / 'c2'))}\n")
    assert got.state == "recorded" and got.left_aside == ("OO_COLUMNAR_DIR",) and got.elsewhere == (("OO_COLUMNAR_DIR", tmp_path / "c2"),)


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
    assert again.returncode == 3 and "is not there now, so nothing in it was erased" in again.stdout and "Wiped" not in again.stdout


def test_with_two_libraries_and_nobody_to_ask_nothing_is_erased(install):
    a, b = install.library(install.chosen), install.library(install.default)
    install.record(install.chosen)
    r = install.panic()
    assert r.returncode == 2 and "ERASE FAILED: nothing was erased, because no folder was chosen." in r.stdout, r.stdout + r.stderr
    assert a.exists() and b.exists() and f"1  {install.chosen}" in r.stdout and f"2  {install.default}" in r.stdout and "Wiped" not in r.stdout
    named = install.panic(OO_DATA_DIR=str(install.chosen))
    assert named.returncode == 3 and not a.exists() and b.exists(), named.stdout + named.stderr
    assert f"there is also a library in {install.default}" in named.stdout


def test_keys_or_stores_left_in_the_other_folder_are_never_a_success_and_small_files_are_named(install):
    db = install.library(install.chosen)
    install.record(install.chosen)
    (install.default / "keys").mkdir(parents=True)
    (install.default / "keys" / "custody_ed25519.pem").write_text("k", encoding="utf-8")
    r = install.panic()
    assert r.returncode == 3 and not db.exists() and "keys, databases, notes or copies of the app in " + str(install.default) in r.stdout, r.stdout
    both = install.panic("--both", OO_DATA_DIR=str(install.chosen))
    assert not (install.default / "keys").exists() and "Erasing " + str(install.default) in both.stdout, both.stdout + both.stderr


@pytest.mark.parametrize("name", ["annotations", "triage", "bulletin"])
def test_notes_left_in_the_other_folder_are_never_small_files(install, name):
    install.library(install.default)
    (install.chosen / name).mkdir(parents=True)
    (install.chosen / name / "a.json").write_text("{}", encoding="utf-8")
    install.record(install.chosen)
    r = install.panic()
    assert r.returncode == 3 and str(install.chosen) in r.stdout and "small files" not in r.stdout, r.stdout


def test_an_inherited_mark_never_hides_the_second_library(install):
    a, b = install.library(install.chosen), install.library(install.default)
    install.record(install.chosen)
    for mark in ("1", launch_env.BY_SHELL):
        r = install.panic(**{READ_MARK: mark})
        assert r.returncode == 2 and a.exists() and b.exists(), r.stdout


def test_both_with_an_empty_default_folder_is_one_complete_erase(install):
    db = install.library(install.chosen)
    install.default.mkdir()
    install.record(install.chosen)
    r = install.panic("--both")
    assert r.returncode == 0 and not db.exists(), r.stdout + r.stderr
    third = install.library(install.tmp / "third")
    install.library(install.default)
    r = install.panic("--both", OO_DATA_DIR=str(third.parent))
    assert r.returncode == 2 and third.exists() and "neither of the two data folders" in r.stdout, r.stdout


def test_a_folder_inside_a_shared_one_is_not_said_to_go_with_it(install):
    db = install.library(install.default)
    install.library(install.tmp / "x")
    install.record(install.app)  # the app's own folder: shared with its code, so never erased whole
    r = install.panic(OO_DATA_DIR=str(install.app))
    assert db.exists() and r.returncode == 3 and "is erased with it" not in r.stdout and str(install.default) in r.stdout, r.stdout
    assert (install.app / "src").is_dir()


def test_one_folder_inside_the_other_is_said_and_never_erased_unsaid(install):
    install.chosen = install.default / "OOS data"
    outer, inner = install.library(install.default), install.library(install.chosen)
    install.record(install.chosen)
    r = install.panic()
    assert r.returncode == 2 and outer.exists() and inner.exists(), r.stdout + r.stderr
    assert "Folder 1 is inside folder 2, so folder 2 is not offered alone." in r.stdout
    r = install.panic(OO_DATA_DIR=str(install.default))
    assert not outer.exists() and not inner.exists() and "is erased with it" in r.stdout and "does not touch" not in r.stdout, r.stdout


@posix_only
def test_stopping_the_erase_of_both_leaves_the_second_alone(install):
    import signal

    install.library(install.chosen)
    second = install.library(install.default)
    install.record(install.chosen)
    # The first erase is a stand-in that waits and says so itself, so the stop always lands inside it.
    code = ("import subprocess, sys, time\nreal = subprocess.run\n"
            "def slow(*a, **k):\n    return real([sys.executable, '-c', 'import time; print(\"WAITING\", flush=True); time.sleep(60)'])\n"
            "subprocess.run = slow\nsys.argv = ['open-omniscience', 'panic', '--both']\nimport src.api._panic_precheck")
    p = subprocess.Popen([sys.executable, "-c", code], cwd=install.app, env=install.env(), stdout=subprocess.PIPE, text=True, start_new_session=True)
    seen = ""
    while "WAITING" not in seen:
        line = p.stdout.readline()
        assert line, seen
        seen += line
    os.killpg(p.pid, signal.SIGINT)
    rest = p.communicate(timeout=60)[0]
    assert p.returncode == 2 and second.exists() and f"Nothing in {install.default} was erased." in rest, seen + rest


@posix_only
def test_a_library_file_still_there_after_the_erase_is_never_a_success(install):
    db = install.library(install.default)
    code = ("import sys\nfrom src.safety import crypto_erase\nimport os\nreal = os.path.lexists\n"
            "sys.argv = ['x', 'panic', '--yes']\nimport src.api.main as m\n"
            f"import pathlib\nm._main_db_file = lambda: pathlib.Path({str(db.parent.parent / 'pyproject.toml')!r})\nm.main()")
    assert install.py("-c", "import src.api.main as m; print(m._main_db_file())").stdout.strip() == str(db)
    r = install.py("-c", code)
    assert r.returncode == 3 and "ERASE FAILED: the library's file is still there" in r.stdout and "Wiped" not in r.stdout, r.stdout + r.stderr


def test_a_recorded_folder_that_is_not_there_is_never_wiped(install):
    install.record(install.tmp / "unplugged")
    r = install.panic(OO_COLUMNAR_DIR=str(install.library(install.tmp / "store").parent))
    assert r.returncode == 3 and "is not there now, so nothing in it was erased" in r.stdout and "Wiped" not in r.stdout, r.stdout + r.stderr


def test_erasing_the_default_folder_keeps_the_id_of_the_recorded_drive(install):
    install.library(install.default)
    (install.app / "oo.env").write_text(f"export OO_DATA_DIR={shlex.quote(str(install.tmp / 'unplugged'))}\nexport OO_DATA_VOLUME_ID=abc\n", encoding="utf-8")
    r = install.panic("--both")
    assert r.returncode in (2, 3), r.stdout + r.stderr
    assert "OO_DATA_VOLUME_ID=abc" in (install.app / "oo.env").read_text(encoding="utf-8")


def test_the_erase_never_starts_without_a_yes(install):
    db = install.library(install.default)
    r = install.py("-m", "src.api.main", "panic")
    assert r.returncode == 2 and db.exists() and "nobody confirmed it" in r.stdout and "Traceback" not in r.stderr, r.stdout + r.stderr
    assert install.py("-m", "src.api.main", "panic", "--both").returncode == 2 and db.exists()


@posix_only
def test_a_link_in_the_default_place_never_makes_a_shared_folder_the_apps_own(install):
    shared = install.tmp / "projects"
    db = install.library(shared)
    (shared / "thesis.docx").write_bytes(b"x")
    install.default.symlink_to(shared)
    try:
        r = install.panic(OO_DATA_DIR=str(shared))
    finally:
        install.default.unlink()
    assert (shared / "thesis.docx").exists() and not db.exists(), r.stdout + r.stderr


def test_the_uninstall_keeps_and_names_the_other_folder_inside_the_app(install):
    install.chosen = install.app / "OOS data"
    install.library(install.chosen)
    install.library(install.default)
    install.record(install.chosen)
    script = install.app / "install.sh"
    script.write_text("", encoding="utf-8")
    try:
        code = ("import json; from src.safety import uninstall as u; p = u.plan_uninstall(remove_folder=True); "
                "print(json.dumps([[k['path'] for k in p['kept_inside']], [d[1] for d in u._keep_dirs(p)]]))")
        r = install.py("-c", code)
        said, kept = json.loads(r.stdout)
        assert {str(install.chosen), str(install.default)} <= set(said) and set(said) <= set(kept), r.stdout + r.stderr
        inner = install.default / "OOS data"
        install.library(inner)
        install.record(inner)
        code = ("import json; from src.safety import uninstall as u; "
                "print(json.dumps(u.plan_uninstall(remove_folder=True, wipe_data=True)['also_wiped']))")
        assert json.loads(install.py("-c", code).stdout) == [str(inner)], "named before anyone confirms"
        assert "p.also_wiped" in (REPO / "src/static/app-backup.js").read_text(encoding="utf-8")
    finally:
        shutil.rmtree(install.chosen)
        script.unlink()


def test_both_libraries_are_erased_when_told_to(install):
    a, b = install.library(install.chosen), install.library(install.default)
    other = install.library(install.tmp / "other")
    install.record(install.chosen)
    r = install.panic("--both")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not a.exists() and not b.exists() and other.exists() and r.stdout.count("Wiped") == 2
    assert not (install.default / "keys").exists(), "the default folder is the app's own, also when it is named"


def test_an_erase_of_both_is_not_complete_when_one_of_them_was_not_reached(install):
    db = install.library(install.default)
    install.record(install.tmp / "unplugged")
    r = install.panic("--both")
    assert r.returncode == 3 and not db.exists(), r.stdout + r.stderr
    assert f"THE ERASE IS NOT COMPLETE: {install.tmp / 'unplugged'} was not fully erased" in r.stdout
    assert f"THE ERASE IS NOT COMPLETE: {install.default}" not in r.stdout


def test_a_recorded_folder_that_is_not_there_is_no_success_because_a_database_elsewhere_went(install):
    db = install.library(install.tmp / "internal")
    gone = install.tmp / "unplugged"
    lines = f"export DATABASE_URL={shlex.quote('sqlite:///' + db.as_posix())}\n"
    (install.app / "oo.env").write_text(f"export OO_DATA_DIR={shlex.quote(str(gone))}\n" + lines, encoding="utf-8")
    r = install.panic()
    assert r.returncode == 3 and not db.exists() and f"ERASE FAILED: {gone} is not there now" in r.stdout, r.stdout + r.stderr
    # the default folder that was never made is another matter: the library was only ever in the other place
    db.write_bytes(os.urandom(20000))
    shutil.rmtree(install.default, ignore_errors=True)
    (install.app / "oo.env").write_text(lines, encoding="utf-8")
    r = install.panic()
    assert r.returncode == 0 and not db.exists(), r.stdout + r.stderr


def test_an_erase_of_both_names_a_database_or_store_that_the_file_names_and_was_not_used(install):
    install.library(install.chosen)
    install.library(install.default)
    kept = install.library(install.tmp / "named")
    store = install.tmp / "c2"
    store.mkdir()
    (store / "analytics.duckdb").write_bytes(b"x" * 100)
    (install.app / "oo.env").write_text(
        f"export OO_DATA_DIR={shlex.quote(str(install.chosen))}\nexport OO_COLUMNAR_DIR={shlex.quote(str(store))}\n"
        f"export DATABASE_URL={shlex.quote('sqlite:///' + kept.as_posix())}\n", encoding="utf-8")
    used = install.library(install.tmp / "used")
    r = install.panic("--both", OO_COLUMNAR_DIR=str(install.tmp / "c1"), DATABASE_URL="sqlite:///" + used.as_posix())
    assert r.returncode == 3 and kept.exists() and (store / "analytics.duckdb").exists(), r.stdout + r.stderr
    assert f"DATABASE_URL ({kept})" in r.stdout and f"OO_COLUMNAR_DIR ({store})" in r.stdout


@pytest.mark.parametrize("both", [False, True])
def test_a_named_place_that_was_not_there_is_said_though_its_mount_folder_is(install, both):
    db = install.library(install.default)
    mount = install.tmp / "mnt"
    mount.mkdir()
    line = f"export DATABASE_URL={shlex.quote('sqlite:///' + (mount / 'real.db').as_posix())}\n"
    if both:
        install.library(install.chosen)
        line += f"export OO_DATA_DIR={shlex.quote(str(install.chosen))}\n"
    (install.app / "oo.env").write_text(line, encoding="utf-8")
    r = install.panic(*(["--both"] if both else []))
    assert r.returncode == 3 and not db.exists(), r.stdout + r.stderr
    assert f"{mount / 'real.db'}, which is not there now" in r.stdout


@pytest.mark.parametrize("both", [False, True])
@pytest.mark.parametrize("by_file", [False, True])
@pytest.mark.parametrize("name", ["DATABASE_URL", "OO_COLUMNAR_DIR"])
def test_a_library_or_store_in_use_that_is_not_there_is_no_success(install, both, by_file, name):
    (install.tmp / "mnt").mkdir()
    place = install.tmp / "mnt" / "real"
    value = ("sqlite:///" if name == "DATABASE_URL" else "") + place.as_posix()
    install.library(install.chosen)
    (install.default / "keys").mkdir(parents=True)
    (install.default / "keys" / "custody_ed25519.pem").write_text("k", encoding="utf-8")
    install.record(install.chosen)
    if by_file:
        with (install.app / "oo.env").open("a", encoding="utf-8") as f:
            f.write(f"export {name}={shlex.quote(value)}\n")
    r = install.panic(*(["--both"] if both else []), **({} if by_file else {name: value}))
    said = r.stdout.replace("\\", "/")  # on Windows a place read from the file is shown with that system's separators
    assert r.returncode == 3 and f"{place.as_posix()}, was not there when this erase started" in said, r.stdout + r.stderr
    assert r.stdout.count("was not there when") == 1


def test_a_database_that_the_erase_of_both_took_is_not_said_to_be_missing(install):
    install.library(install.chosen)
    install.library(install.default)
    install.record(install.chosen)
    used = install.library(install.tmp / "used")
    r = install.panic("--both", DATABASE_URL="sqlite:///" + used.as_posix())
    assert r.returncode == 0 and not used.exists() and "not there" not in r.stdout, r.stdout + r.stderr


def test_a_relative_place_in_the_environment_is_the_same_file_for_both_erases(install):
    install.library(install.chosen)
    install.library(install.default)
    install.record(install.chosen)
    here, name = install.tmp / "here", "same_name.db"
    here.mkdir()
    (here / "src").mkdir()
    (here / "src" / "__init__.py").write_text("raise SystemExit('a folder of the same name was imported')", encoding="utf-8")
    (here / name).write_bytes(os.urandom(20000))
    other = install.app / name
    other.write_bytes(b"another file")
    env = install.env(DATABASE_URL="sqlite:///" + name)
    assert install.panic("--both", DATABASE_URL="sqlite:///" + str(install.tmp / "none.db")).returncode in (0, 3)  # its own check of every target
    install.library(install.chosen)
    install.library(install.default)
    code = ("import runpy, sys\nsys.argv = ['open-omniscience', 'panic', '--yes', '--both']\n"
            f"sys.path[:] = [{str(install.app)!r}] + [p for p in sys.path if p]\nrunpy.run_module('src.api.main', run_name='__main__')")
    try:
        r = subprocess.run([sys.executable, "-P", "-c", code], cwd=here, env=env, capture_output=True, text=True, timeout=240)
        assert r.returncode == 0 and not (here / name).exists(), r.stdout + r.stderr
        assert other.read_bytes() == b"another file", "the file of that name in the app folder is not the one meant"
    finally:
        other.unlink(missing_ok=True)


def test_a_database_name_is_taken_as_written(install):
    install.library(install.default)
    db = install.tmp / "lib.db?timeout=5"
    if os.name == "nt":
        pytest.skip("no such file name there")
    db.write_bytes(os.urandom(20000))
    r = install.panic(DATABASE_URL="sqlite:///" + db.as_posix())
    assert r.returncode == 0 and not db.exists() and "not there" not in r.stdout, r.stdout + r.stderr


def test_a_place_the_file_names_inside_the_erased_folder_is_not_said_to_be_left(install):
    db = install.library(install.chosen)
    (install.app / "oo.env").write_text(
        f"export OO_DATA_DIR={shlex.quote(str(install.chosen))}\nexport DATABASE_URL="
        f"{shlex.quote('sqlite:///' + (install.chosen / 'sub.db').as_posix())}\n", encoding="utf-8")
    (install.chosen / "sub.db").write_bytes(b"x" * 100)
    r = install.panic(DATABASE_URL="sqlite:///" + db.as_posix())
    assert r.returncode == 0 and not db.exists() and "also names" not in r.stdout, r.stdout + r.stderr


def test_the_full_uninstall_keeps_a_library_in_use_that_is_in_the_app_folder_and_not_in_the_data_folder(install):
    code = ("import json; from src.safety import uninstall as u; p = u.plan_uninstall(remove_folder=True); "
            "print(json.dumps([[k['path'] for k in p['kept_inside']], [d[1] for d in u._keep_dirs(p)], p['app_folder_kept']]))")
    script = install.app / "install.sh"
    script.write_text("", encoding="utf-8")
    db = install.library(install.app / "lib")
    top = install.app / "top.db"
    top.write_bytes(b"x" * 100)
    try:
        r = install.py("-c", code, DATABASE_URL="sqlite:///" + db.as_posix())
        said, kept, _whole = json.loads(r.stdout)
        assert str(db.parent.resolve()) in said and str(db.parent.resolve()) in kept, r.stdout + r.stderr
        assert json.loads(install.py("-c", code, DATABASE_URL="sqlite:///" + top.as_posix()).stdout)[2] is True, (
            "a library directly in the app folder: the whole folder is kept, and said to be")
    finally:
        shutil.rmtree(db.parent)
        top.unlink()
        script.unlink()


def test_a_long_line_of_the_file_is_read_in_no_time():
    import time

    line = "X=" + '"' + "".join(f"$LIBRARY_PATH{i}:" for i in range(40)) + '"; true'
    started = time.monotonic()
    assert not launch_env._one_line(line) and launch_env._one_line(line.removesuffix("; true"))
    assert time.monotonic() - started < 5


def test_an_empty_recorded_folder_is_not_a_second_library(install):
    db = install.library(install.default)
    install.chosen.mkdir(parents=True)
    install.record(install.chosen)
    r = install.panic()
    assert r.returncode == 0 and not db.exists(), r.stdout + r.stderr


@posix_only
@pytest.mark.parametrize("answer, gone, status", [("1", (True, False), 3), ("2", (False, True), 3), ("both", (True, True), 0), ("yes", (False, False), 2)])
def test_at_a_terminal_the_erase_asks_which(install, answer, gone, status):
    import pty

    libraries = (install.library(install.chosen), install.library(install.default))
    install.record(install.chosen)
    ours, theirs = pty.openpty()
    try:
        os.write(ours, (answer + "\n").encode())
        r = subprocess.run([sys.executable, "-m", "src.api.main", "panic"], cwd=install.app, env=install.env(), stdin=theirs,
                           capture_output=True, text=True, timeout=240)
    finally:
        os.close(ours)
        os.close(theirs)
    assert (tuple(not db.exists() for db in libraries), r.returncode) == (gone, status), r.stdout + r.stderr
    assert "was not fully erased" not in r.stdout, "the folder chosen was erased"
    assert ("you chose one folder" in r.stdout) is (status == 3)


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
    assert install.panic("--both").returncode == 2 and db.exists()
    doctor = install.py("-m", "src.api.main", "doctor")
    assert doctor.returncode == 2 and "could not be read" in doctor.stderr and "Traceback" not in doctor.stderr


def test_a_default_install_erases_its_folder_and_succeeds(install):
    db = install.library(install.default)
    r = install.panic()
    assert r.returncode == 0 and not db.exists() and "Wiped" in r.stdout, r.stdout + r.stderr


def test_windows_restarts_as_a_child_of_the_waiting_page_and_never_under_a_running_app(monkeypatch):
    """``os.execve`` on Windows splits a path with a space and ends the process the launcher's window watches."""
    from src.safety import data_volume as dv

    ended: list = []

    def leave(code):
        ended.append(code)
        raise SystemExit(code)

    scope_os(monkeypatch, dv, name="nt", _exit=leave, execve=lambda *_a: ended.append("execve"))
    monkeypatch.setenv(READ_MARK, "1")

    class Child:
        waits = 0

        def __init__(self, argv, env):
            assert READ_MARK not in env

        def wait(self):
            Child.waits += 1
            if Child.waits == 1:
                raise KeyboardInterrupt  # it reaches the app too, which is given its time to stop
            return 7

    monkeypatch.setattr(subprocess, "Popen", Child)
    with pytest.raises(SystemExit):
        dv._restart_process(wait=True)
    assert ended == [7]
    with pytest.raises(OSError):
        dv._restart_process()
    monkeypatch.setattr(sys, "argv", ["C:/x/open-omniscience.exe"])
    assert dv._is_server_launch()


def test_the_other_commands_and_the_probe_the_installers_use_answer_the_recorded_folder(install):
    install.chosen.mkdir(parents=True)
    install.record(install.chosen)
    def asked() -> dict:
        return json.loads(install.py("-m", "src.safety.script_uninstall_data", "--json").stdout)

    got = asked()
    assert (got["state"], got["path"]) == ("own", str(install.chosen))
    (install.chosen.parent / "holiday.jpg").write_bytes(b"x")
    install.record(install.chosen.parent)
    got = asked()
    assert (got["state"], got["path"]) == ("shared", str(install.chosen.parent)) and "holds entries" in got["why"]
    inside = install.default / "OOS data"
    install.record(inside)
    inside.mkdir(parents=True)
    got = asked()
    assert (got["state"], got["path"]) == ("own", str(inside))  # only that one is ever deleted, never the default folder around it
    install.library(install.default)
    install.library(inside)
    got = asked()
    assert got["state"] == "unresolved" and str(inside) in got["also"]
    shutil.rmtree(install.default)
    install.record(install.tmp / "unplugged")
    assert asked()["state"] == "missing" and not (install.tmp / "unplugged").exists()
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
        assert (folder / "holiday.jpg").exists() and "which this script never deletes" in r.stdout + r.stderr


# --- which library a start opens, on every platform: the table in the pull request ------------------------------------------------


def _opened(install: _Install, **env: str) -> dict:
    """What a start of the app itself opens; on Windows through the launcher's own server script, as the desktop icon does."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    args = [sys.executable, "-m", "src.api.main"]
    if os.name == "nt":
        exe = shutil.which("open-omniscience")
        assert exe, "the console script the Windows launcher starts is not installed"
        args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(REPO / "scripts" / "launch_server.ps1"), "-App", exe]
    log = install.tmp / "server.log"
    with log.open("wb") as out:
        proc = subprocess.Popen(args, cwd=install.app, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                env=install.env(OO_PORT=str(port), OO_DB_PLAINTEXT="1", OO_AUTOSEED="0", OO_PANEL="0", **env))
    try:
        end = time.monotonic() + 150
        while time.monotonic() < end and proc.poll() is None:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/system/data-folders", timeout=5) as r:
                    return json.load(r)
            except (OSError, ValueError):
                time.sleep(0.5)
        raise AssertionError(log.read_text(encoding="utf-8", errors="replace")[-3000:])
    finally:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        else:
            proc.kill()
        proc.wait(30)


def _real_library(folder: Path) -> None:
    folder.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(folder / launch_env.MAIN_DB)) as con:
        con.execute("CREATE TABLE probe (x)")
        con.commit()


@pytest.mark.parametrize("case, opens, other", [
    ("recorded", "chosen", None), ("default", "default", None), ("both", "default", "chosen"), ("neither", "chosen", None),
])
def test_which_library_a_start_opens(install, case, opens, other):
    if case in ("recorded", "both"):
        _real_library(install.chosen)
    if case in ("default", "both"):
        _real_library(install.default)
    if case != "default":
        install.record(install.chosen)
    places = {"chosen": str(install.chosen), "default": str(install.default), None: None}
    assert _opened(install) == {"opened": places[opens], "recorded_not_opened": places[other]}
    if case == "both":  # nothing moved, merged or deleted
        assert (install.chosen / launch_env.MAIN_DB).exists() and [p.name for p in install.chosen.iterdir()] == [launch_env.MAIN_DB]


def test_the_folder_the_first_launch_page_records_is_the_one_the_next_start_opens(install):
    """Row 1385: the page's own writer, then a start that reads no shell file (on Windows the desktop icon's). Until row 1403 that start opened
    an empty default library. No start decides the folder itself: the Windows scripts ask the app (or name no folder at all)."""
    install.chosen.parent.mkdir(parents=True)
    wrote = install.py("-c", "import sys; from src.safety.data_location import persist; persist(sys.argv[1])", str(install.chosen.parent))
    assert wrote.returncode == 0, wrote.stderr
    assert (install.app / "oo.env").is_file() and not (install.default / launch_env.MAIN_DB).exists()
    assert _opened(install) == {"opened": str(install.chosen), "recorded_not_opened": None}
    assert not (install.default / launch_env.MAIN_DB).exists(), "an empty library was made in the default folder"
    server = (REPO / "scripts" / "launch_server.ps1").read_text(encoding="utf-8")
    assert "from src.paths import data_dir" in server and "OO_DATA_DIR" not in server
    assert "OO_DATA_DIR" not in (REPO / "scripts" / "launch.cmd").read_text(encoding="utf-8")


def test_other_places_in_the_file_never_move_a_library_that_opens_today(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / launch_env.MAIN_DB).write_bytes(b"x")
    env: dict[str, str] = {}
    got = _settle(tmp_path, env, None, "export DATABASE_URL=sqlite:////elsewhere.db\n")
    assert set(env) == {READ_MARK} and got.left_aside == ("DATABASE_URL",)


def test_the_paths_are_not_answered_while_the_app_is_locked():
    from src.api.unlock import allowed_while_locked

    assert not any(allowed_while_locked("/api/system/data-folders", s) for s in ("locked", "fresh", "encrypt-at-start"))


def test_the_page_names_both_folders_and_the_locked_page_names_neither():
    node = shutil.which("node")
    if not node:
        pytest.skip("no node")
    r = subprocess.run([node, str(REPO / "tests" / "data_other_notice_node_test.js")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_process_on_a_folder_of_its_own_is_given_none_of_this_installs_places():
    env = {"OO_DATA_DIR": "/a", "OO_DATA_VOLUME_ID": "x", "DATABASE_URL": "sqlite:////a.db", "OO_COLUMNAR_DIR": "/c", "PATH": "/p"}
    assert launch_env.without_data_location(env) == {"PATH": "/p"}
    for file in ("src/safety/ephemeral.py", "src/monitoring/release_run.py"):
        assert "**without_data_location(os.environ)" in (REPO / file).read_text(encoding="utf-8")
