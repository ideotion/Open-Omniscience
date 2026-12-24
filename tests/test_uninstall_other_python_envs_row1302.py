"""Row 1302 (R1145): the uninstall keeps the app folder when it holds a Python environment other than the app's own ``.venv``.

The plan and the watcher each look, with one function (``src/safety/python_envs.py``). Offline, in temp folders.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import src.safety.uninstall as U
from src.safety.python_envs import python_environment_in
from tests._app_install import mark_app_install, with_app_ident
from tests._watcher_script import watcher_file
from tests.os_scope import scope_os

# what is made in the app folder (paths relative to it; a trailing slash is a folder), by the kind of environment
ENVS = {
    "venv": ["venv/pyvenv.cfg"],
    "env": ["env/pyvenv.cfg"],
    "nested": ["tools/deep/er/myenv/pyvenv.cfg"],
    "conda": ["miniconda3/envs/work/conda-meta/history"],
    "empty conda": ["work/conda-meta/"],
    "old virtualenv": ["old/lib/python2.7/site-packages/"],
    "debian": ["root/usr/lib/python3/dist-packages/"],
    "unpacked python": ["py/lib/python3.13/os.py", "py/lib/python3.13/site.py"],
    "embeddable python": ["pyw/python313._pth"],
    "free-threaded embeddable": ["pyw/python314t._pth"],
    "embeddable without its _pth": ["pyw/python313.zip", "pyw/python.exe"],
    "its library only": ["pyw/python314t.dll"],
    "pip install --target": ["libs/requests/__init__.py", "libs/requests-2.32.0.dist-info/"],
    "spelled in capitals": ["W/Lib/Site-Packages/"],
    "the folder itself": ["pyvenv.cfg"],
    "a stray bundled python": [".python-runtime/lib/python3.13/site-packages/"],
}


def _make(app: Path, names: list[str]) -> None:
    for n in names:
        p = app / n
        if n.endswith("/"):
            p.mkdir(parents=True, exist_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x\n", encoding="utf-8")


def _own_venv(app: Path, home: str = "/usr/bin") -> Path:
    _make(app, [".venv/lib/python3.13/site-packages/requests/__init__.py"])
    (app / ".venv" / "pyvenv.cfg").write_text(f"home = {home}\n", encoding="utf-8")
    return app / ".venv"


@pytest.fixture
def app(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(U, "_desktop_dir", lambda: home / "Desktop")
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])  # none of these is the running Python's
    a = mark_app_install(tmp_path / "app")
    _own_venv(a)
    return a


def _watch(tmp_path: Path, plan: dict) -> str:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home"
    plan = {"files": [], "venv": None, "audit_log": str(tmp_path / "audit.log"), **plan}
    subprocess.run([sys.executable, watcher_file(U._WATCHER_SRC), str(dead.pid)],
                   input=(json.dumps(with_app_ident(plan)) + "\n").encode("ascii"), timeout=120, check=True,
                   env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)})
    return (tmp_path / "audit.log").read_text(encoding="utf-8")


def _handed(plan: dict) -> dict:
    """What the plan hands the watcher for the folder steps."""
    return {k: plan[k] for k in ("venv", "app_folder", "app_folder_ident", "app_env_skip")}


@pytest.mark.parametrize("kind", ENVS)
def test_the_plan_keeps_the_folder_and_still_removes_the_apps_own_venv(app, kind):
    _make(app, ENVS[kind])
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["app_folder"] is None, plan
    assert plan["app_folder_refused"] == {"path": str(app), "why": "interpreter_folder"}, plan
    assert plan["venv"] == str(app / ".venv"), plan


@pytest.mark.parametrize("kind", ENVS)
def test_the_watcher_keeps_the_folder_whatever_the_plan_says(app, tmp_path, kind):
    """An environment made between the plan and the removal: the watcher's own look keeps it."""
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["app_folder"] == str(app), plan
    _make(app, ENVS[kind])
    text = _watch(tmp_path, _handed(plan))
    for n in ENVS[kind]:
        assert (app / n).exists(), text
    assert (app / "install.sh").exists() and "app folder KEPT" in text, text
    assert "Python environment other than its own .venv" in text, text
    assert not (app / ".venv").exists(), text


def test_a_folder_with_only_its_own_venv_is_removed(app, tmp_path):
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["app_folder"] == str(app) and plan["app_folder_refused"] is None, plan
    text = _watch(tmp_path, _handed(plan))
    assert not app.exists(), text


@pytest.mark.parametrize("runtime", [".python-runtime", ".python-x64"])
def test_the_installers_python_the_venv_was_built_on_goes_with_the_folder(app, tmp_path, runtime):
    """The venv is gone when the watcher looks, so the plan names the runtime for it."""
    _make(app, [f"{runtime}/lib/python3.13/site-packages/pip/__init__.py", f"{runtime}/bin/python3"])
    _own_venv(app, str(app / runtime / "bin"))
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["app_folder"] == str(app), plan
    text = _watch(tmp_path, _handed(plan))
    assert not app.exists(), text


def test_a_folder_number_used_again_since_the_plan_skips_nothing(app, tmp_path):
    """The .venv is gone by the time the watcher looks, and a new folder may have been given its number."""
    plan = U.plan_uninstall(app, remove_folder=True)
    shutil.rmtree(app / ".venv")
    _make(app, ["theirs/pyvenv.cfg"])
    st = (app / "theirs").stat()
    handed = _handed(plan)
    assert [k[0] for k in handed["app_env_skip"]][0] == os.path.realpath(app / ".venv"), handed
    handed["app_env_skip"] = [[k[0], st.st_dev, st.st_ino] for k in handed["app_env_skip"]]
    text = _watch(tmp_path, handed)
    assert (app / "theirs" / "pyvenv.cfg").exists() and "app folder KEPT" in text, text


def test_a_disk_that_gives_no_folder_numbers_skips_nothing(app, monkeypatch):
    real = os.stat

    def stat(p, *a, **k):
        st = real(p, *a, **k)
        return os.stat_result([st.st_mode, 0, *st[2:]]) if str(p).endswith(".venv") else st

    scope_os(monkeypatch, U, stat=stat)
    assert U._app_env_skip(app) == []


def test_nothing_to_remove_never_says_to_delete_a_folder_holding_an_environment(app):
    """Minimal mode with no .venv and no launcher: the note gives why the folder is kept, not "delete it manually"."""
    shutil.rmtree(app / ".venv")
    _make(app, ["theirs/pyvenv.cfg"])
    out = U.request_uninstall(confirm=True, src_dir=app, _spawn=lambda *_a: pytest.fail("spawned"))
    assert out["scheduled"] is False and out["install_refused"] == {"path": str(app), "why": "interpreter_folder"}, out
    assert "manually" not in out["note"], out


def test_the_data_folder_is_not_looked_into(app, monkeypatch):
    """The app's own vLLM environment is made in the data folder, whose fate is its own choice."""
    data = app / "data"
    _make(app, ["data/vllm_venv/pyvenv.cfg"])
    monkeypatch.setattr("src.paths.data_dir", lambda: data)
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["app_folder"] == str(app), plan
    assert [k["path"] for k in plan["kept_inside"]] == [str(data)], plan
    _make(app, ["other/pyvenv.cfg"])
    assert U.plan_uninstall(app, remove_folder=True)["app_folder"] is None


def test_a_mode_that_keeps_the_folder_looks_for_nothing(app, monkeypatch):
    def never(*_a):
        raise AssertionError("looked")

    monkeypatch.setattr(U.python_envs, "python_environment_in", never)
    assert U.plan_uninstall(app)["app_folder_refused"] is None


def test_an_environment_reached_through_a_link_does_not_count(app, tmp_path):
    """The link goes as a link; what it leads to stays, so it is no reason to keep the folder."""
    outside = tmp_path / "outside"
    _make(outside, ["pyvenv.cfg"])
    try:
        (app / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this system refuses symbolic links here")
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["app_folder"] == str(app), plan
    text = _watch(tmp_path, _handed(plan))
    assert not app.exists() and (outside / "pyvenv.cfg").exists(), text


def test_a_folder_that_cannot_be_looked_at_keeps_the_app_folder(app, monkeypatch):
    real = os.listdir

    def listdir(p):
        if os.path.basename(str(p)) == "src":
            raise OSError(errno.ENAMETOOLONG, "too long")
        return real(p)

    scope_os(monkeypatch, U.python_envs, listdir=listdir)
    assert U.app_folder_refusal(app) == "not_identified"


def test_a_folder_this_account_may_not_list_is_passed_over(tmp_path, monkeypatch):
    _make(tmp_path, ["shut/pyvenv.cfg", "open/x"])
    real = os.listdir

    def listdir(p):
        if os.path.basename(str(p)) == "shut":
            raise PermissionError(errno.EACCES, "no")
        return real(p)

    scope_os(monkeypatch, U.python_envs, listdir=listdir)
    assert python_environment_in(str(tmp_path), set(), lambda *_a: None) is None


def test_this_repository_itself_holds_no_marker():
    """The app's own tracked files never look like an environment, or no checkout could ever be removed."""
    root = Path(__file__).resolve().parents[1]
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True)
    if listed.returncode:
        pytest.skip("not a git checkout")
    dirs: dict[str, set[str]] = {}
    for f in listed.stdout.decode("utf-8").split("\0"):
        parts = f.casefold().split("/")
        for i, part in enumerate(parts):
            dirs.setdefault("/".join(parts[:i]), set()).add(part)
    marks = {"pyvenv.cfg", "conda-meta", "site-packages", "dist-packages", "__pypackages__"}
    assert not [d for d, names in dirs.items() if names & marks or {"os.py", "site.py"} <= names
                or any(n.endswith((".dist-info", "._pth", ".dll")) or n.startswith("python3") for n in names)]


def test_the_watcher_carries_the_plans_own_function():
    assert "__PYTHON_ENVS__" not in U._WATCHER_SRC
    assert "def python_environment_in(top, skip, boundary):" in U._WATCHER_SRC
