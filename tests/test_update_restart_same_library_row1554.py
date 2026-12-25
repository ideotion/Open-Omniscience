"""Row 1554: with libraries in two folders, the start after an in-app update opened the other one, without a word.

An app started with the ``open-omniscience`` command keeps the default folder when a library is already there, although ``oo.env``
records another (``src/launch_env.py``), or uses the folder named to it. The update then starts the app through ``scripts/launch.sh``,
which runs ``oo.env``: the recorded folder replaced the one in use.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from src import launch_env, paths
from src.launch_env import NAMES, READ_MARK, settle
from src.maintenance import self_update as su

REPO = Path(__file__).resolve().parents[1]
posix_only = pytest.mark.skipif(os.name != "posix", reason="the launcher is a shell script")


@pytest.fixture
def two(tmp_path):
    app = tmp_path / "app"
    (app / "scripts").mkdir(parents=True)
    shutil.copy(REPO / "scripts" / "oo_env_check.sh", app / "scripts")
    text = (REPO / "scripts" / "launch.sh").read_text(encoding="utf-8")
    start = text.index('if [ -f "$DIR/oo.env" ]')
    end = text.index("\n", text.index("\nunset OO_UPDATE_SAME_PLACES", start) + 1)
    show = f"{shlex.quote(sys.executable)} -c 'import json, os; print(json.dumps(dict(os.environ)))'\n"
    (app / "part.sh").write_text("set -euo pipefail\nDIR=\"$1\"\ncd \"$DIR\"\n" + text[start:end] + "\n" + show, encoding="utf-8")
    for name in ("default", "recorded", "named"):
        (tmp_path / name).mkdir()
        (tmp_path / name / launch_env.MAIN_DB).write_bytes(b"x")
    return tmp_path, app


def _started(top: Path, app: Path, env: dict) -> launch_env.Settled:
    """The app's own first step: ``env`` gets what it takes from the file."""
    return settle(app / "oo.env", lambda _x: top / "default", env, command=True)


def _after_update(monkeypatch, app: Path, settled, env: dict) -> dict:
    """What the app gets from the launcher that the update starts."""
    monkeypatch.setattr(paths, "LAUNCH", settled)
    out = dict(env)
    out.pop(READ_MARK, None)   # as launch_helper does
    su._same_places(out)
    got = subprocess.run(["bash", str(app / "part.sh"), str(app)], capture_output=True, text=True, timeout=60, env=out)
    assert got.returncode == 0, got.stderr
    return json.loads(got.stdout)


def _clean() -> dict:
    return {k: v for k, v in os.environ.items() if k not in (*NAMES, READ_MARK, su.SAME_PLACES)}


@posix_only
@pytest.mark.parametrize("named", [None, "named", "recorded"])
def test_the_start_after_an_update_opens_the_library_that_was_open(two, monkeypatch, named):
    top, app = two
    (app / "oo.env").write_text(f"export OO_DATA_DIR={shlex.quote(str(top / 'recorded'))}\nexport OO_DATA_VOLUME_ID=drive-1\n"
                                "export OO_COLUMNAR_DIR=/elsewhere\nexport OO_PORT=8123\n", encoding="utf-8")
    env = _clean() | ({"OO_DATA_DIR": str(top / named)} if named else {})
    before = _started(top, app, env)
    assert before.state == {None: "two-libraries", "named": "explicit", "recorded": "recorded"}[named]
    after_env = _after_update(monkeypatch, app, before, env)
    after = _started(top, app, after_env)
    assert {n: after_env.get(n) for n in NAMES} == {n: env.get(n) for n in NAMES}, "the same places, and nothing of the other folder"
    assert (after.state, launch_env.notice(after)) == (before.state, launch_env.notice(before)), "and the same notice on screen"
    assert after_env["OO_PORT"] == "8123" and su.SAME_PLACES not in after_env, "the file's other settings count; the word is for one start"


@posix_only
def test_a_folder_chosen_since_the_start_is_the_one_opened(two, monkeypatch):
    top, app = two
    (app / "oo.env").write_text(f"export OO_DATA_DIR={shlex.quote(str(top / 'recorded'))}\n", encoding="utf-8")
    env = _clean()
    before = _started(top, app, env)
    (app / "oo.env").write_text(f"export OO_DATA_DIR={shlex.quote(str(top / 'named'))}\n", encoding="utf-8")
    assert _after_update(monkeypatch, app, before, env)["OO_DATA_DIR"] == str(top / "named")


@posix_only
def test_an_app_the_launcher_started_follows_the_file_as_before(two, monkeypatch):
    top, app = two
    (app / "oo.env").write_text(f"export OO_DATA_DIR={shlex.quote(str(top / 'recorded'))}\n", encoding="utf-8")
    env = _clean() | {"OO_DATA_DIR": str(top / "recorded"), READ_MARK: launch_env.BY_SHELL}
    before = _started(top, app, env)
    got = _after_update(monkeypatch, app, before, env)
    assert (got["OO_DATA_DIR"], got[READ_MARK]) == (str(top / "recorded"), launch_env.BY_SHELL)


def test_a_relative_place_is_handed_on_in_full(two, monkeypatch):
    """The launcher starts from the app folder, wherever the app was started."""
    top, app = two
    env = _clean() | {"OO_DATA_DIR": "named", "DATABASE_URL": "sqlite:///named/x.db"}
    monkeypatch.setattr(paths, "LAUNCH", _started(top, app, dict(env)))
    monkeypatch.setattr(paths, "_START_DIR", str(top))
    monkeypatch.chdir(top)   # Windows reads a relative place against the folder the app is in, which it never leaves
    su._same_places(env)
    assert Path(env["OO_DATA_DIR"]) == top / "named" and Path(env["DATABASE_URL"].removeprefix("sqlite:///")) == top / "named" / "x.db"


def test_the_helper_is_handed_it(two, monkeypatch):
    top, app = two
    (app / "oo.env").write_text(f"export OO_DATA_DIR={shlex.quote(str(top / 'recorded'))}\n", encoding="utf-8")
    monkeypatch.setattr(paths, "LAUNCH", _started(top, app, _clean()))
    monkeypatch.setattr(paths, "data_dir", lambda: top)
    monkeypatch.setenv(su.SAME_PLACES, "1")
    seen: list = []

    def spawned():
        su.launch_helper("v0.7.1", "a" * 40, "tag", root=REPO, popen=lambda argv, **k: seen.append(k["env"]))
        return seen[-1].get(su.SAME_PLACES)

    if os.name == "posix":
        assert spawned() == "1"
    monkeypatch.setattr(paths, "LAUNCH", launch_env.Settled())
    assert spawned() is None, "one that reached this app is not believed"
