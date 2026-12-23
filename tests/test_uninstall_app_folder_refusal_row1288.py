"""Row 1288: the uninstall removes an app folder only when it is positively the app's own install folder.

On a wheel or pip install ``repo_root()`` is the Python packages folder the app was installed into, and Full or Secure
uninstall used to remove that folder whole: every other package in it went too. Now the plan refuses any folder that is, sits
in or holds a packages folder or an interpreter's folder (other than its own ``.venv``), the home folder or a root, or that
does not hold the app's ``install.sh`` and ``src/safety/uninstall.py``; the watcher checks it again. All offline, in temp
folders; nothing outside them is ever touched.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import src.safety.uninstall as U
from tests._app_install import mark_app_install, with_app_ident
from tests._watcher_script import watcher_file

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "src" / "static" / "locales"


def _home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "home"
    (home / ".local" / "share" / "applications").mkdir(parents=True)
    (home / "Desktop").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(U, "_desktop_dir", lambda: home / "Desktop")
    return home


def _wheel_install(tmp_path: Path) -> tuple[Path, Path]:
    """A venv's packages folder after ``pip install open-omniscience``: the app's ``src`` beside other packages."""
    site = tmp_path / "env" / "lib" / "python3.13" / "site-packages"
    (site / "src" / "safety").mkdir(parents=True)
    (site / "src" / "safety" / "uninstall.py").write_text("# the app\n", encoding="utf-8")
    other = site / "requests"
    other.mkdir()
    (other / "__init__.py").write_text("# someone else's package\n", encoding="utf-8")
    return site, other


def test_a_wheel_install_never_plans_its_packages_folder_for_removal(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    site, _other = _wheel_install(tmp_path)
    for wipe in (False, True):
        plan = U.plan_uninstall(site, remove_folder=True, wipe_data=wipe)
        assert plan["app_folder"] is None, plan
        assert plan["app_folder_refused"] == {"path": str(site), "why": "python_packages"}, plan
    assert U.plan_uninstall(site)["app_folder_refused"] is None  # minimal mode asks for no folder, so none is refused
    assert U.plan_uninstall(site)["install_refused"] == {"path": str(site), "why": "python_packages"}  # said when nothing goes


def test_minimal_mode_on_a_packages_folder_never_says_delete_it_manually(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    site, _other = _wheel_install(tmp_path)
    res = U.request_uninstall(confirm=True, src_dir=site, _spawn=lambda *a: None, _arm_shutdown=lambda: None)
    keys = [p["i18n"] for p in res["note_parts"]]
    assert res["scheduled"] is False and keys[0] == U.NOTE_NOTHING_WILL_BE_REMOVED, keys
    assert U.NOTE_NOTHING_TO_REMOVE not in keys and "pip uninstall open-omniscience" in res["note"], res["note"]


def test_an_install_sh_inside_a_packages_folder_does_not_make_it_the_app_folder(tmp_path):
    site, _other = _wheel_install(tmp_path)
    (site / "install.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    assert U.app_folder_refusal(site) == "python_packages"
    assert U.app_folder_refusal(site / "src") == "python_packages"  # inside one, whatever it holds
    dist = tmp_path / "usr" / "lib" / "python3" / "dist-packages"
    mark_app_install(dist)
    assert U.app_folder_refusal(dist) == "python_packages"


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symbolic links")
def test_a_link_to_a_packages_folder_is_judged_by_where_it_leads(tmp_path):
    site, _other = _wheel_install(tmp_path)
    mark_app_install(site)
    link = tmp_path / "Open-Omniscience"
    try:
        link.symlink_to(site, target_is_directory=True)
    except OSError:
        pytest.skip("this system refuses symbolic links here")
    assert U.app_folder_refusal(link) == "python_packages"


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symbolic links")
def test_a_link_to_a_real_install_folder_is_still_the_app_folder(tmp_path):
    app = mark_app_install(tmp_path / "real-app")
    link = tmp_path / "app-link"
    try:
        link.symlink_to(app, target_is_directory=True)
    except OSError:
        pytest.skip("this system refuses symbolic links here")
    assert U.app_folder_refusal(link) is None


def test_a_folder_holding_an_interpreter_other_than_its_own_venv_is_refused(tmp_path, monkeypatch):
    app = mark_app_install(tmp_path / "app")
    own = app / ".venv"
    (own / "lib").mkdir(parents=True)
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [str(own), str(own / "lib")])
    assert U.app_folder_refusal(app) is None  # its own .venv goes with it, as it always did
    stranger = app / "tools" / "python"
    stranger.mkdir(parents=True)
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [str(own), str(stranger)])
    assert U.app_folder_refusal(app) == "interpreter_folder"  # it holds an environment, not a packages folder: no pip advice
    packages = app / "lib" / "site-packages"
    packages.mkdir(parents=True)
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [str(own), str(packages)])
    assert U.app_folder_refusal(app) == "python_packages"
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [str(app.parent)])  # the app folder sits in a prefix (/usr/local/src)
    assert U.app_folder_refusal(app) == "interpreter_folder"


def test_the_home_folder_and_a_folder_holding_it_are_refused(tmp_path, monkeypatch):
    home = mark_app_install(tmp_path / "users" / "jane")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    assert U.app_folder_refusal(home) == "home"
    assert U.app_folder_refusal(mark_app_install(tmp_path / "users")) == "home"


def test_a_root_is_refused():
    assert U.app_folder_refusal(Path(os.path.abspath(os.sep))) == "root"


def test_a_folder_without_the_app_install_files_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    app = tmp_path / "app"
    (app / "src" / "safety").mkdir(parents=True)
    assert U.app_folder_refusal(app) == "not_identified"
    (app / "install.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    assert U.app_folder_refusal(app) == "not_identified"  # install.sh alone is not enough
    (app / "src" / "safety" / "uninstall.py").write_text("#\n", encoding="utf-8")
    assert U.app_folder_refusal(app) == "not_identified"  # the running file is always there: a pyproject naming the app is needed
    (app / "pyproject.toml").write_text('[project]\nname = "my-own-project"\n', encoding="utf-8")
    assert U.app_folder_refusal(app) == "not_identified"
    (app / "pyproject.toml").write_text('[project]\nname = "open-omniscience"\n', encoding="utf-8")
    assert U.app_folder_refusal(app) is None


def test_a_folder_packages_were_installed_into_is_refused(tmp_path, monkeypatch):
    """pip install --target into a project that has its own install.sh: the wheel's metadata folder gives it away."""
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    project = mark_app_install(tmp_path / "my-project")
    (project / "open_omniscience-0.6.0.dist-info").mkdir()
    assert U.app_folder_refusal(project) == "installed_packages"


def test_a_packages_folder_name_is_refused_in_any_case(tmp_path, monkeypatch):
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    app = mark_app_install(tmp_path / "Lib" / "Site-Packages")
    assert U.app_folder_refusal(app) == "python_packages"


def test_a_refused_folder_keeps_its_venv_too(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    folder = tmp_path / "somebody-elses"
    (folder / ".venv").mkdir(parents=True)
    plan = U.plan_uninstall(folder)
    assert plan["venv"] is None, plan
    mark_app_install(folder)
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    plan = U.plan_uninstall(folder, remove_folder=True)
    assert plan["venv"] == str(folder / ".venv") and plan["app_folder"] == str(folder), plan
    st = os.stat(folder)
    assert plan["app_folder_ident"] == [st.st_dev, st.st_ino]


def test_a_check_that_cannot_be_made_refuses(tmp_path, monkeypatch):
    app = mark_app_install(tmp_path / "app")

    def boom():
        raise RuntimeError("cannot tell")

    monkeypatch.setattr(U, "_interpreter_folders", boom)
    assert U.app_folder_refusal(app) == "not_identified"


def test_this_checkout_is_still_the_app_folder():
    """The git + install.sh install, the primary one, keeps its Full uninstall."""
    root = U.repo_root()
    if not (root / "install.sh").is_file():
        pytest.skip("not a source checkout")
    prefix = os.path.realpath(sys.prefix)
    if U._same_or_under(prefix, os.path.realpath(root)) and not U._same_or_under(prefix, os.path.realpath(root / ".venv")):
        pytest.skip("this run's interpreter lives in the checkout outside .venv: refusing it is the right answer here")
    assert U.app_folder_refusal(root) is None


def test_the_request_says_the_folder_is_kept_and_why(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    site, _other = _wheel_install(tmp_path)
    spawned = []
    res = U.request_uninstall(confirm=True, remove_folder=True, src_dir=site,
                              _spawn=lambda *a: spawned.append(a), _arm_shutdown=lambda: spawned.append("arm"))
    assert res["scheduled"] is False and spawned == [], res  # nothing else to remove: nothing is started
    keys = [p["i18n"] for p in res["note_parts"]]
    assert keys[0] == U.NOTE_NOTHING_WILL_BE_REMOVED, keys  # never "delete the app folder manually"
    assert U.NOTE_APP_FOLDER_REFUSED["python_packages"] in keys, keys
    assert "pip uninstall open-omniscience" in res["note"], res["note"]
    assert (site / "requests" / "__init__.py").exists()


def test_with_something_else_to_remove_the_request_still_says_the_folder_is_kept(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    site, _other = _wheel_install(tmp_path)
    (site / ".venv").mkdir()  # inside a packages folder: kept too, never "the virtualenv will be removed"
    (home / ".local" / "share" / "applications" / f"{U.APP_NAME}.desktop").write_text("x", encoding="utf-8")
    captured = {}
    res = U.request_uninstall(confirm=True, remove_folder=True, src_dir=site,
                              _spawn=lambda plan, pid: captured.update(plan=plan), _arm_shutdown=lambda: None)
    assert res["scheduled"] is True and captured["plan"]["app_folder"] is None and captured["plan"]["venv"] is None, res
    keys = [p["i18n"] for p in res["note_parts"]]
    assert keys[0] == U.NOTE_STOP_LAUNCHERS, keys  # never "and delete the app folder"
    assert U.NOTE_APP_FOLDER_REFUSED["python_packages"] in keys and U.NOTE_VENV_KEPT in keys, keys

def _watch(tmp_path: Path, plan: dict) -> str:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "watch-home"
    home.mkdir(exist_ok=True)
    plan = {"files": [], "venv": None, "audit_log": str(tmp_path / "audit.log"), **plan}
    subprocess.run([sys.executable, watcher_file(U._WATCHER_SRC), str(dead.pid)], input=(json.dumps(with_app_ident(plan)) + "\n").encode("ascii"),
                   timeout=120, check=True, env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)})
    return (tmp_path / "audit.log").read_text(encoding="utf-8")


def test_the_watcher_keeps_a_packages_folder_whatever_the_plan_says(tmp_path):
    site, other = _wheel_install(tmp_path)
    mark_app_install(site)  # even with both marker files
    text = _watch(tmp_path, {"app_folder": str(site)})
    assert (other / "__init__.py").exists() and (site / "src" / "safety" / "uninstall.py").exists(), text
    assert "app folder KEPT" in text and "removed app folder" not in text, text


def test_the_watcher_keeps_a_folder_without_the_app_install_files(tmp_path):
    folder = tmp_path / "somewhere"
    folder.mkdir()
    (folder / "install.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (folder / "notes.txt").write_text("mine\n", encoding="utf-8")
    text = _watch(tmp_path, {"app_folder": str(folder)})
    assert (folder / "notes.txt").exists(), text
    assert "app folder KEPT" in text, text


def test_the_watcher_keeps_a_folder_that_is_not_the_one_planned(tmp_path):
    app = mark_app_install(tmp_path / "app")
    st = os.stat(app)
    text = _watch(tmp_path, {"app_folder": str(app), "app_folder_ident": [st.st_dev, st.st_ino + 1]})
    assert (app / "install.sh").exists(), text
    assert "app folder KEPT" in text, text


def test_the_watcher_keeps_a_folder_holding_the_home_folder(tmp_path):
    app = mark_app_install(tmp_path / "app")
    home = app / "home"
    home.mkdir()
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    plan = {"files": [], "venv": None, "audit_log": str(tmp_path / "audit.log"), "app_folder": str(app)}
    subprocess.run([sys.executable, watcher_file(U._WATCHER_SRC), str(dead.pid)], input=(json.dumps(with_app_ident(plan)) + "\n").encode("ascii"),
                   timeout=120, check=True, env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)})
    text = (tmp_path / "audit.log").read_text(encoding="utf-8")
    assert (app / "install.sh").exists(), text
    assert "app folder KEPT" in text, text


def test_the_spawned_watcher_is_handed_the_folder_identity(tmp_path, monkeypatch, fake_watcher_spawn, watcher_popen):
    """The identity planned reaches the real watcher's stdin (the spawn builds its own payload from the plan's keys)."""
    _home(tmp_path, monkeypatch)
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    app = mark_app_install(tmp_path / "app")
    plan = U.plan_uninstall(app, remove_folder=True)
    U._default_spawn(plan, 1)
    st = os.stat(app)
    assert watcher_popen["plan"]["app_folder_ident"] == [st.st_dev, st.st_ino]


def test_the_watcher_keeps_a_planned_folder_without_its_identity(tmp_path):
    app = mark_app_install(tmp_path / "app")
    text = _watch(tmp_path, {"app_folder": str(app), "app_folder_ident": None})
    assert (app / "install.sh").exists(), text
    assert "app folder KEPT" in text, text


def test_the_offline_installers_bundled_python_goes_with_the_app_folder(tmp_path, monkeypatch):
    """install-offline.sh unpacks Python into <app>/.python-runtime and builds .venv on it: the app's own, not someone else's."""
    _home(tmp_path, monkeypatch)
    app = mark_app_install(tmp_path / "app")
    runtime = app / ".python-runtime"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "lib" / "python3.13").mkdir(parents=True)
    (app / ".venv").mkdir()
    (app / ".venv" / "pyvenv.cfg").write_text(f"home = {runtime / 'bin'}\nversion = 3.13.1\n", encoding="utf-8")
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [str(app / ".venv"), str(runtime), str(runtime / "lib" / "python3.13")])
    assert U.app_folder_refusal(app) is None
    plan = U.plan_uninstall(app)
    assert plan["venv"] == str(app / ".venv") and plan["venv_kept"] is None, plan
    elsewhere = tmp_path / "other-python"  # a venv home outside the folder never exempts anything inside it
    (app / ".venv" / "pyvenv.cfg").write_text(f"home = {elsewhere / 'bin'}\n", encoding="utf-8")
    assert U.app_folder_refusal(app) == "interpreter_folder"
    assert U.plan_uninstall(app)["venv"] == str(app / ".venv")  # the app's own venv still goes in every mode


def test_another_python_put_in_the_app_folder_keeps_it(tmp_path, monkeypatch):
    """Only the installers' own runtime folders go with the app: a conda the user put inside, with the .venv built on it, keeps
    the folder (and a home spelled in another case never exempts the app folder itself)."""
    _home(tmp_path, monkeypatch)
    app = mark_app_install(tmp_path / "app")
    conda = app / "miniconda3"
    (conda / "bin").mkdir(parents=True)
    (conda / "envs" / "work").mkdir(parents=True)
    (app / ".venv").mkdir()
    (app / ".venv" / "pyvenv.cfg").write_text(f"home = {conda / 'bin'}\n", encoding="utf-8")
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [str(conda), str(conda / "envs" / "work")])
    assert U.app_folder_refusal(app) == "interpreter_folder"
    (app / "bin").mkdir()
    (app / ".venv" / "pyvenv.cfg").write_text(f"home = {str(app).upper() if os.name == 'nt' else app}/bin\n", encoding="utf-8")
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [str(app)])
    assert U.app_folder_refusal(app) == "interpreter_folder"


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symbolic links")
def test_a_venv_linked_to_the_folder_exempts_nothing(tmp_path, monkeypatch):
    app = mark_app_install(tmp_path / "app")
    conda = app / "conda"
    conda.mkdir()
    try:
        (app / ".venv").symlink_to(app, target_is_directory=True)
    except OSError:
        pytest.skip("this system refuses symbolic links here")
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [str(conda)])
    assert U.app_folder_refusal(app) == "interpreter_folder"



@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symbolic links")
def test_a_linked_venv_exempts_no_runtime_and_is_said_kept(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    app = mark_app_install(tmp_path / "app")
    runtime = app / ".python-runtime"
    (runtime / "bin").mkdir(parents=True)
    outside = tmp_path / "outside-venv"
    outside.mkdir()
    (outside / "pyvenv.cfg").write_text(f"home = {runtime / 'bin'}\n", encoding="utf-8")
    try:
        (app / ".venv").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this system refuses symbolic links here")
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [str(outside), str(runtime)])
    assert U.app_folder_refusal(app) == "interpreter_folder"
    plan = U.plan_uninstall(app)
    assert plan["venv"] is None and plan["venv_link"] == str(app / ".venv") and plan["venv_kept"] is None, plan
    via = tmp_path / "via-link"  # a link ABOVE a real .venv (macOS /tmp) changes nothing
    real_app = mark_app_install(tmp_path / "real-app")
    (real_app / ".venv").mkdir()
    via.symlink_to(real_app, target_is_directory=True)
    assert U.plan_uninstall(via)["venv"] == str(via / ".venv")


def test_the_interpreter_reason_never_says_what_happens_to_the_venv():
    """Whether the .venv goes is said by the stop sentence or NOTE_VENV_KEPT, from the plan; a fixed reason cannot know it."""
    assert ".venv still" not in U.NOTE_APP_FOLDER_REFUSED["interpreter_folder"]


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symbolic links")
def test_a_linked_venv_in_the_apps_own_folder_is_said_as_a_link(tmp_path, monkeypatch):
    """Full mode on the app's own folder whose .venv links elsewhere: the folder goes (with the link), what it points to stays,
    and nothing says the virtualenv is removed or that the folder is not the app's."""
    home = _home(tmp_path, monkeypatch)
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    app = mark_app_install(tmp_path / "app")
    shared = tmp_path / "shared-venv"
    shared.mkdir()
    try:
        (app / ".venv").symlink_to(shared, target_is_directory=True)
    except OSError:
        pytest.skip("this system refuses symbolic links here")
    (home / ".local" / "share" / "applications" / f"{U.APP_NAME}.desktop").write_text("x", encoding="utf-8")
    res = U.request_uninstall(confirm=True, remove_folder=True, src_dir=app, _spawn=lambda *a: None, _arm_shutdown=lambda: None)
    assert res["app_folder"] == str(app) and res["venv"] is None and res["venv_link"] == str(app / ".venv"), res
    keys = [p["i18n"] for p in res["note_parts"]]
    assert keys[0] == U.NOTE_STOP_LAUNCHERS_AND_FOLDER and U.NOTE_VENV_LINK in keys and U.NOTE_VENV_KEPT not in keys, keys
    (app / ".venv").unlink()
    other_case = Path(str(app).swapcase())
    if other_case.exists() and os.path.samefile(other_case, app):  # a disk that ignores case: the same folder spelled otherwise
        (app / ".venv-x").mkdir()
        (app / ".venv").symlink_to(other_case / ".venv-x", target_is_directory=True)
        assert U.plan_uninstall(app, remove_folder=True)["venv_link"] is None  # it goes with the folder: never said to stay
        (app / ".venv").unlink()
    inner = app / ".venv-3.13"
    inner.mkdir()
    (app / ".venv").symlink_to(inner, target_is_directory=True)  # its target goes with the folder: nothing said to stay
    res = U.request_uninstall(confirm=True, remove_folder=True, src_dir=app, _spawn=lambda *a: None, _arm_shutdown=lambda: None)
    assert res["venv_link"] is None and U.NOTE_VENV_LINK not in [p["i18n"] for p in res["note_parts"]], res
    assert res["venv_in_folder"] == str(app / ".venv"), res  # said as removed in the preview, never "No virtualenv found."
    data = app / "data"
    data.mkdir()
    monkeypatch.setenv("OO_DATA_DIR", str(data))
    monkeypatch.setattr(U, "_folder_handles", lambda: False)  # the app folder is then kept whole (row 524): so is the target
    res = U.request_uninstall(confirm=True, remove_folder=True, src_dir=app, _spawn=lambda *a: None, _arm_shutdown=lambda: None)
    assert res["app_folder_kept"] and res["venv_link"] == str(app / ".venv"), res
    assert [p["i18n"] for p in res["note_parts"]][0] == U.NOTE_STOP_LAUNCHERS, res["note_parts"]
    monkeypatch.setattr(U, "_folder_handles", lambda: True)
    (app / ".venv").unlink()
    (data / "venv").mkdir()
    (app / ".venv").symlink_to(data / "venv", target_is_directory=True)  # into a folder kept inside: it stays
    assert U.plan_uninstall(app, remove_folder=True)["venv_link"] == str(app / ".venv")
    twin = app / "DATA"
    try:
        twin.mkdir()  # a different folder only on a disk that tells case apart: it goes with the app folder, so nothing said
    except FileExistsError:
        twin = None
    if twin is not None and not os.path.samefile(twin, data):
        (twin / "venv").mkdir()
        (app / ".venv").unlink()
        (app / ".venv").symlink_to(twin / "venv", target_is_directory=True)
        assert U.plan_uninstall(app, remove_folder=True)["venv_link"] is None
    (app / ".venv").unlink()
    (app / ".venv").write_text("not a folder", encoding="utf-8")  # a plain file is no link and no virtualenv
    assert U.plan_uninstall(app, remove_folder=True)["venv_link"] is None


def test_a_kept_venv_is_said_not_hidden(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    folder = tmp_path / "somebody-elses"
    (folder / ".venv").mkdir(parents=True)
    plan = U.plan_uninstall(folder)
    assert plan["venv"] is None and plan["venv_kept"] == str(folder / ".venv"), plan
    spawned = []
    res = U.request_uninstall(confirm=True, src_dir=folder, _spawn=lambda *a: spawned.append(a), _arm_shutdown=lambda: None)
    assert res["scheduled"] is False and spawned == [], res  # a kept venv is nothing to remove: the app is not stopped for it
    keys = [p["i18n"] for p in res["note_parts"]]
    # never "no virtualenv found": the folder's own reason is said too (it is kept in every mode)
    assert keys == [U.NOTE_NOTHING_WILL_BE_REMOVED, U.NOTE_APP_FOLDER_REFUSED["not_identified"], U.NOTE_VENV_KEPT], keys
    launcher = Path(os.environ["HOME"]) / ".local" / "share" / "applications" / f"{U.APP_NAME}.desktop"
    launcher.write_text("x", encoding="utf-8")  # something to remove, so the scheduled note is said
    res = U.request_uninstall(confirm=True, src_dir=folder, _spawn=lambda *a: None, _arm_shutdown=lambda: None)
    keys = [p["i18n"] for p in res["note_parts"]]
    assert keys[0] == U.NOTE_STOP_LAUNCHERS and U.NOTE_VENV_KEPT in keys, keys  # never "the virtualenv ... will be removed"
    js = (ROOT / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    assert 'p.venv_kept ? withPath("The virtualenv {path} is kept' in js
    for loc in sorted(LOCALES.glob("*.json")):
        assert "{path}" in json.loads(loc.read_text(encoding="utf-8"))[U.NOTE_VENV_KEPT], loc.name


def test_the_watcher_still_removes_the_app_install_folder(tmp_path):
    app = mark_app_install(tmp_path / "app")
    (app / "README.md").write_text("readme\n", encoding="utf-8")
    st = os.stat(app)
    text = _watch(tmp_path, {"app_folder": str(app), "app_folder_ident": [st.st_dev, st.st_ino]})
    assert not app.exists(), text
    assert "removed app folder" in text, text


def test_every_reason_is_said_in_every_language_and_the_page_uses_the_same_words():
    js = (ROOT / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    m = re.search(r"const _APP_FOLDER_REFUSED = \{(.*?)\n    \};", js, re.S)
    assert m, "the preview's list of reasons is missing"
    page = dict(re.findall(r'(\w+): "((?:[^"\\]|\\.)*)"', m.group(1)))
    assert page == U.NOTE_APP_FOLDER_REFUSED, "the preview and the server name the same reasons in the same words"
    assert set(U.NOTE_APP_FOLDER_REFUSED) == set(U.APP_FOLDER_REFUSALS)
    confirm = "The app folder is deleted only if it is the app's own install folder."
    assert f't("{confirm}")' in js
    # 0.6.0 release line: the lock screen offers no uninstall of its own (row 1034 came later; the legal-decline
    # uninstall goes through request_uninstall), so no confirm there is checked.
    unlock = (ROOT / "src" / "static" / "unlock.js").read_text(encoding="utf-8")
    assert "safety/uninstall" not in unlock and 't("Also delete the app folder.")' not in unlock
    for loc in sorted(LOCALES.glob("*.json")):
        strings = json.loads(loc.read_text(encoding="utf-8"))
        for text in (*U.NOTE_APP_FOLDER_REFUSED.values(), confirm):
            assert strings.get(text), (loc.name, text)
            if "{path}" in text:
                assert "{path}" in strings[text], (loc.name, text)
            if "pip uninstall" in text:
                assert "pip uninstall open-omniscience" in strings[text], (loc.name, text)


def test_the_pip_command_names_the_real_distribution():
    import tomllib

    name = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["name"]
    assert U.NOTE_APP_FOLDER_REFUSED["python_packages"].endswith(f"pip uninstall {name}")


@pytest.mark.skipif(os.name != "nt", reason="a junction is a Windows folder link")
def test_a_venv_junction_is_a_link_and_exempts_nothing(tmp_path, monkeypatch):
    import _winapi  # type: ignore[import-not-found]

    _home(tmp_path, monkeypatch)
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    app = mark_app_install(tmp_path / "app")
    shared = tmp_path / "shared-venv"
    shared.mkdir()
    _winapi.CreateJunction(str(shared), str(app / ".venv"))  # needs no privilege, unlike a symbolic link
    assert not U._is_real_venv(str(app / ".venv"))
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["venv"] is None and plan["venv_link"] == str(app / ".venv") and plan["app_folder"] == str(app), plan
    (app / ".venv").rmdir()  # removes the junction only
    conda = app / "conda"
    conda.mkdir()
    _winapi.CreateJunction(str(conda), str(app / ".venv"))
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [str(app / ".venv")])
    assert U.app_folder_refusal(app) == "interpreter_folder"  # a junction to another Python in the folder is no exemption


def test_a_folder_holding_a_prefix_and_its_packages_folder_says_packages_whatever_the_order(tmp_path, monkeypatch):
    """The reason never depends on the order the interpreter folders come in: a packages folder is said first."""
    app = mark_app_install(tmp_path / "app")
    (app / ".venv").mkdir()
    env = app / "env"
    site = env / "lib" / "python3.13" / "site-packages"
    site.mkdir(parents=True)
    for order in ([str(env), str(site)], [str(site), str(env)]):
        monkeypatch.setattr(U, "_interpreter_folders", lambda order=order: list(order))
        assert U.app_folder_refusal(app) == "python_packages", order
        plan = U.plan_uninstall(app, remove_folder=True)
        assert plan["venv"] is None and plan["venv_kept"] == str(app / ".venv"), plan
