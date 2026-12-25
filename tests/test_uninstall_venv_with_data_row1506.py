"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1506, the rest: a library or data folder placed by hand inside the app's own ``.venv`` was deleted with it, in every
uninstall mode, although the preview said it is kept. The ``.venv`` now stays when only it would go; when the app folder goes,
the rest of the ``.venv`` goes with that folder, around the data.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.safety import uninstall as U
from tests._app_install import mark_app_install, with_app_ident
from tests._watcher_script import watcher_file
from tests.js_source_helper import function_source, read_static

ROOT = Path(__file__).resolve().parents[1]
posix_only = pytest.mark.skipif(os.name != "posix", reason="folder handles (POSIX)")


def _install(tmp_path: Path, monkeypatch, inside: str = "library") -> tuple[Path, Path]:
    app = mark_app_install(tmp_path / "Open-Omniscience")
    folder = app / ".venv" / inside if inside else app / ".venv"
    folder.mkdir(parents=True)
    (app / ".venv" / "bin").mkdir()
    (app / ".venv" / "bin" / "tool").write_text("x", encoding="utf-8")
    (folder / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + b"d" * 100)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("OO_DATA_DIR", str(elsewhere))
    monkeypatch.setattr(U, "_launcher_paths", lambda: [])
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    monkeypatch.setattr(U, "_open_database_folder", lambda: str(folder))
    return app, folder


def _run(tmp_path: Path, plan: dict) -> str:
    """The real watcher on the plan as the app hands it over (the kept folders with their identity)."""
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    payload = with_app_ident({"files": [], "venv": plan["venv"], "app_folder": plan["app_folder"], "audit_log": str(tmp_path / "audit.log"),
                              "keep_dirs": U._keep_dirs(plan)})
    subprocess.run([sys.executable, watcher_file(U._WATCHER_SRC), str(dead.pid)], input=(json.dumps(payload) + "\n").encode("ascii"),
                   timeout=120, check=True, env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)})
    return (tmp_path / "audit.log").read_text(encoding="utf-8")


def test_a_library_in_the_venv_keeps_the_venv_when_only_it_would_go(tmp_path, monkeypatch):
    app, folder = _install(tmp_path, monkeypatch)
    plan = U.plan_uninstall(app)
    assert plan["venv"] is None and plan["venv_data"] == str(app / ".venv"), plan
    assert plan["venv_kept"] is None and plan["removable"] is False, "the folder is the app's own: another reason, and nothing goes"
    res = U.request_uninstall(confirm=True, src_dir=app, _spawn=lambda *a: pytest.fail("nothing is removed"), _arm_shutdown=lambda: None)
    assert [p["i18n"] for p in res["note_parts"]] == [U.NOTE_NOTHING_WILL_BE_REMOVED, U.NOTE_VENV_DATA], res["note_parts"]
    assert res["note_parts"][1]["vars"] == {"path": str(app / ".venv")}


def test_the_data_folder_in_use_inside_the_venv_keeps_it_too_unless_it_is_wiped(tmp_path, monkeypatch):
    app, folder = _install(tmp_path, monkeypatch)
    monkeypatch.setattr(U, "_open_database_folder", lambda: None)
    monkeypatch.setenv("OO_DATA_DIR", str(folder))
    assert U.plan_uninstall(app)["venv_data"] == str(app / ".venv")
    wiped = U.plan_uninstall(app, wipe_data=True)
    assert wiped["wipe_data_dir"] == str(folder) and wiped["venv_data"] is None and wiped["venv"] == str(app / ".venv"), wiped


def test_with_launchers_the_request_says_only_they_go_and_why(tmp_path, monkeypatch):
    app, _folder = _install(tmp_path, monkeypatch)
    icon = tmp_path / "icon.desktop"
    icon.write_text("x", encoding="utf-8")
    monkeypatch.setattr(U, "_launcher_paths", lambda: [icon])
    seen: dict = {}
    res = U.request_uninstall(confirm=True, src_dir=app, _spawn=lambda p, _pid: seen.update(p), _arm_shutdown=lambda: None)
    keys = [p["i18n"] for p in res["note_parts"]]
    assert seen["venv"] is None and keys[0] == U.NOTE_STOP_LAUNCHERS and U.NOTE_VENV_DATA in keys, keys


@posix_only
def test_a_full_uninstall_removes_the_rest_of_the_venv_around_the_library(tmp_path, monkeypatch):
    app, folder = _install(tmp_path, monkeypatch)
    before = (folder / "open_omniscience.db").read_bytes()
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["venv"] is None and plan["venv_data"] is None and plan["venv_in_folder"] == str(app / ".venv"), plan
    assert {"what": "data", "path": str(folder), "wiped": False} in plan["kept_inside"], plan
    text = _run(tmp_path, plan)
    assert (folder / "open_omniscience.db").read_bytes() == before, text
    assert not (app / ".venv" / "bin").exists() and not (app / "install.sh").exists(), text


@posix_only
def test_a_library_at_the_top_of_the_venv_keeps_all_of_it(tmp_path, monkeypatch):
    app, folder = _install(tmp_path, monkeypatch, inside="")
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["venv"] is None and plan["venv_in_folder"] is None and plan["venv_data"] == str(app / ".venv"), plan
    text = _run(tmp_path, plan)
    assert (folder / "open_omniscience.db").exists() and (folder / "bin" / "tool").exists() and not (app / "install.sh").exists(), text


def test_without_folder_handles_the_whole_app_folder_stays(tmp_path, monkeypatch):
    app, _folder = _install(tmp_path, monkeypatch)
    monkeypatch.setattr(U, "_folder_handles", lambda: False)
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["app_folder_kept"] is True and plan["venv"] is None and plan["venv_data"] == str(app / ".venv"), plan


def test_a_venv_on_another_disk_with_data_inside_is_said_as_that(tmp_path, monkeypatch):
    app, folder = _install(tmp_path, monkeypatch)
    monkeypatch.setattr(U, "_mount_points", lambda: {str(app / ".venv")})
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["venv"] is None and plan["venv_in_folder"] is None, plan
    if plan["app_folder_kept"]:
        assert plan["venv_data"] == str(app / ".venv"), plan   # no folder handles (Windows): the whole folder stays
    else:
        assert plan["venv_boundary"] == str(app / ".venv") and plan["venv_data"] is None and plan["venv_link"] is None, plan
    assert (folder / "open_omniscience.db").exists()


@posix_only
@pytest.mark.parametrize("full", [True, False])
def test_an_erase_overwrites_the_data_in_the_venv_before_the_venv_goes(tmp_path, monkeypatch, watcher_popen, fake_watcher_spawn, full):
    """The watcher removed the .venv first, so the library in it was only unlinked while the page said "overwritten"."""
    app, folder = _install(tmp_path, monkeypatch)
    monkeypatch.setattr(U, "_open_database_folder", lambda: None)
    monkeypatch.setenv("OO_DATA_DIR", str(folder))
    held = open(folder / "open_omniscience.db", "rb")  # noqa: SIM115 - the file's own bytes, whatever happens to its name
    before = held.read()
    held.seek(0)
    plan = U.plan_uninstall(app, remove_folder=full, wipe_data=True)
    assert plan["venv"] == str(app / ".venv") and plan["wipe_data_dir"] == str(folder), plan
    U._default_spawn(plan, 1)
    dead = subprocess.Popen(["true"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir()
    payload = {**watcher_popen["plan"], "audit_log": str(tmp_path / "audit.log")}
    subprocess.run([sys.executable, watcher_file(U._WATCHER_SRC), str(dead.pid)], input=(json.dumps(payload) + "\n").encode("ascii") + U._GO,
                   timeout=120, check=True, env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)})
    text = (tmp_path / "audit.log").read_text(encoding="utf-8")
    after = held.read()
    held.close()
    assert after != before and b"d" * 50 not in after, text
    assert "wiped data" in text and "was not there when the erase ran" not in text and "removed venv" in text, text
    assert not (app / ".venv").exists() and app.exists() is not full, text


def test_an_erase_that_keeps_the_app_folder_keeps_a_library_it_does_not_erase(tmp_path, monkeypatch):
    """Customize, "wipe data" without "delete the app folder": a library that DATABASE_URL puts in the .venv is not in what is wiped."""
    app, _folder = _install(tmp_path, monkeypatch)
    plan = U.plan_uninstall(app, wipe_data=True)
    assert plan["mode"] == "custom" and plan["venv"] is None and plan["venv_data"] == str(app / ".venv"), plan
    # a shared folder around the app folder, taken as the data folder: only the app's own names at its top are wiped
    (tmp_path / "notes.txt").write_text("mine", encoding="utf-8")
    (tmp_path / "open_omniscience.db").write_bytes(b"x")
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    plan = U.plan_uninstall(app, wipe_data=True)
    assert plan["wipe_data_dir"] == str(tmp_path) and plan["venv"] is None and plan["venv_data"] == str(app / ".venv"), plan


def test_a_venv_without_data_still_goes(tmp_path, monkeypatch):
    app, _folder = _install(tmp_path, monkeypatch)
    monkeypatch.setattr(U, "_open_database_folder", lambda: str(tmp_path / "elsewhere"))
    for full in (False, True):
        plan = U.plan_uninstall(app, remove_folder=full)
        assert plan["venv"] == str(app / ".venv") and plan["venv_data"] is None and plan["removable"] is True, plan


def test_the_page_says_it_in_every_language():
    for name in ("_uninstallPreviewHtml", "uninstallApp"):
        body = function_source(read_static("app-backup.js"), name)
        assert "venv_data" in body and f'"{U.NOTE_VENV_DATA}"' in body, name
    files = sorted((ROOT / "src" / "static" / "locales").glob("*.json"))
    assert len(files) == 12
    for p in files:
        assert "{path}" in json.loads(p.read_text(encoding="utf-8"))[U.NOTE_VENV_DATA], p.name
