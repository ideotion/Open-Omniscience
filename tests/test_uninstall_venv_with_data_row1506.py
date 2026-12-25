"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1506, the rest: a library or data folder placed by hand inside the app's own ``.venv`` was deleted with it, in every
uninstall mode, although the preview said it is kept. A ``.venv`` with anything in it that is not erased now stays, whole, in every
mode; what an uninstall does erase in it is overwritten before the ``.venv`` goes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.safety import uninstall as U
from src.safety import uninstall_library as L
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
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: folder / "open_omniscience.db")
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
    assert [p["i18n"] for p in res["note_parts"]] == [U.NOTE_NOTHING_WILL_BE_REMOVED, L.NOTE_LIBRARY["venv_kept"]], res["note_parts"]
    assert res["note_parts"][1]["vars"] == {"path": os.path.realpath(folder / "open_omniscience.db")}


def test_a_data_folder_in_the_venv_is_said_with_the_venv(tmp_path, monkeypatch):
    app, folder = _install(tmp_path, monkeypatch)
    (folder / "open_omniscience.db").unlink()   # no library yet: what is kept is the folder
    monkeypatch.setenv("OO_DATA_DIR", str(folder))
    res = U.request_uninstall(confirm=True, src_dir=app, _spawn=lambda *a: pytest.fail("nothing is removed"), _arm_shutdown=lambda: None)
    assert [p["i18n"] for p in res["note_parts"]] == [U.NOTE_NOTHING_WILL_BE_REMOVED, U.NOTE_VENV_DATA], res["note_parts"]
    assert res["note_parts"][1]["vars"] == {"path": str(app / ".venv")}


def test_the_data_folder_in_use_inside_the_venv_keeps_it_too_unless_it_is_wiped(tmp_path, monkeypatch):
    app, folder = _install(tmp_path, monkeypatch)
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
    assert seen["venv"] is None and keys[0] == U.NOTE_STOP_LAUNCHERS and L.NOTE_LIBRARY["venv_kept"] in keys, keys


@posix_only
@pytest.mark.parametrize(("inside", "as_data"), [("library", False), ("library", True), ("", False)])
def test_a_full_uninstall_keeps_the_venv_that_holds_your_data_whole(tmp_path, monkeypatch, inside, as_data):
    """Row 1547 too: what the preview calls kept is still there after the uninstall."""
    app, folder = _install(tmp_path, monkeypatch, inside=inside)
    if as_data:
        monkeypatch.setenv("OO_DATA_DIR", str(folder))
    before = (folder / "open_omniscience.db").read_bytes()
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["venv"] is None and plan["venv_in_folder"] is None and plan["venv_data"] == str(app / ".venv"), plan
    assert not as_data or {"what": "data", "path": str(folder), "wiped": False} in plan["kept_inside"], plan
    text = _run(tmp_path, plan)
    assert (folder / "open_omniscience.db").read_bytes() == before and (app / ".venv" / "bin" / "tool").exists(), text
    assert not (app / "install.sh").exists() and "kept the virtualenv, which holds some of your data," in text, text


@posix_only
def test_a_copy_of_the_library_in_the_venv_keeps_it_too(tmp_path, monkeypatch):
    """A copy is named as not erased, so the folder it is in must not go: the library erased where it is, or by the data folder's wipe."""
    app, folder = _install(tmp_path, monkeypatch)
    copy = folder / "pre-encrypt-20261224T101010Z-open_omniscience.db"
    copy.write_bytes(b"d" * 100)
    real = L._plan
    monkeypatch.setattr(L, "_plan", lambda *a, **k: {
        **{f: v for f, v in real(*a, **k).items() if f != "venv"}, "what": "erase", "why": None, "form": "plain"})
    plan = U.plan_uninstall(app, remove_folder=True, wipe_data=True)
    assert plan["library"]["copies"] == [os.path.realpath(copy)] and plan["venv"] is None and plan["venv_data"] == str(app / ".venv"), plan
    copy.unlink()
    plan = U.plan_uninstall(app, remove_folder=True, wipe_data=True)
    assert plan["venv"] == str(app / ".venv") and plan["venv_data"] is None, plan


def test_without_folder_handles_the_whole_app_folder_stays(tmp_path, monkeypatch):
    app, _folder = _install(tmp_path, monkeypatch)
    monkeypatch.setattr(U, "_folder_handles", lambda: False)
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["app_folder_kept"] is True and plan["venv"] is None and plan["venv_data"] == str(app / ".venv"), plan


def test_a_venv_on_another_disk_with_data_inside_is_said_once(tmp_path, monkeypatch):
    app, folder = _install(tmp_path, monkeypatch)
    monkeypatch.setattr(U, "_mount_points", lambda: {str(app / ".venv")})
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["venv"] is None and plan["venv_in_folder"] is None and plan["venv_link"] is None, plan
    assert plan["venv_data"] == str(app / ".venv") and plan["venv_boundary"] is None and plan["boundary_kept"] == [], plan
    assert (folder / "open_omniscience.db").exists()


@posix_only
@pytest.mark.parametrize("full", [True, False])
def test_an_erase_overwrites_the_data_in_the_venv_before_the_venv_goes(tmp_path, monkeypatch, watcher_popen, fake_watcher_spawn, full):
    """The watcher removed the .venv first, so the library in it was only unlinked while the page said "overwritten"."""
    app, folder = _install(tmp_path, monkeypatch)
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


@posix_only
@pytest.mark.parametrize("what", ["data", "store", "library"])
@pytest.mark.parametrize("where", ["outside", "in the venv"])
def test_a_place_that_cannot_be_looked_at_keeps_the_venv_only_when_it_is_named_in_there(tmp_path, monkeypatch, what, where):
    """A drive that answers with an error is no reason to keep a .venv it is not in: the page said the .venv goes."""
    app, _folder = _install(tmp_path, monkeypatch)
    top = app / ".venv" if where == "in the venv" else tmp_path
    loop = top / "loop"
    loop.symlink_to(loop)   # looked at through it: "too many levels of links", for root too
    plan = {"venv": str(app / ".venv"), "app_folder": None, "data_dir": None, "store_dir": None, "kept_inside": []}
    if what == "library":
        plan["library"] = {"path": str(loop / "library.db"), "what": "not_erased", "why": "not_found"}
    else:
        plan["data_dir" if what == "data" else "store_dir"] = str(loop / "folder")
    text = _run(tmp_path, plan)
    assert (app / ".venv" / "bin" / "tool").exists() is (where == "in the venv"), text
    assert ("removed venv" in text) is (where == "outside") and "watcher done" in text, text


@posix_only
@pytest.mark.parametrize("swapped", [False, True])
def test_a_data_folder_named_through_a_link_and_moved_after_the_plan_keeps_the_venv(tmp_path, monkeypatch, watcher_popen, fake_watcher_spawn, swapped):
    app, folder = _install(tmp_path, monkeypatch, "OOS data")
    link = tmp_path / "data link"
    link.symlink_to(folder)
    monkeypatch.setenv("OO_DATA_DIR", str(link))
    plan = U.plan_uninstall(app, wipe_data=True)
    assert plan["venv"] == str(app / ".venv") and plan["wipe_data_dir"], plan
    U._default_spawn(plan, 1)
    folder.rename(folder.with_name("moved"))
    if swapped:
        folder.mkdir()
    dead = subprocess.Popen(["true"])
    dead.wait()
    payload = {**watcher_popen["plan"], "audit_log": str(tmp_path / "audit.log")}
    subprocess.run([sys.executable, watcher_file(U._WATCHER_SRC), str(dead.pid)], input=(json.dumps(payload) + "\n").encode("ascii") + U._GO,
                   timeout=120, check=True, env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)})
    text = (tmp_path / "audit.log").read_text(encoding="utf-8")
    assert (folder.with_name("moved") / "open_omniscience.db").exists() and "venv KEPT" in text, text


@posix_only
def test_a_venv_that_became_a_broken_link_does_not_stop_the_uninstall(tmp_path, monkeypatch):
    app, _folder = _install(tmp_path, monkeypatch)
    (app / ".venv").rename(app / "aside")
    (app / ".venv").symlink_to(tmp_path / "nowhere")
    text = _run(tmp_path, {"venv": str(app / ".venv"), "app_folder": None, "data_dir": None, "store_dir": None, "kept_inside": []})
    assert "watcher done" in text and "stopped on an error" not in text and (app / "aside" / "bin" / "tool").exists(), text


@posix_only
@pytest.mark.parametrize("full", [True, False])
@pytest.mark.parametrize("case", ["mine", "swapped", "renamed", "clean"])
def test_what_the_wipe_leaves_in_the_venv_never_goes_with_it(tmp_path, monkeypatch, watcher_popen, fake_watcher_spawn, full, case):
    """MUTATION TARGET: the .venv removed after a wipe that kept something in it. A data folder with the app's own name is wiped whole,
    but what the app did not create in it stays, and so does a folder that is not the one planned."""
    app, folder = _install(tmp_path, monkeypatch, "OOS data")
    monkeypatch.setenv("OO_DATA_DIR", str(folder))
    mine = folder / "models" / "mine.gguf"
    if case == "mine":
        mine.parent.mkdir()
        mine.write_bytes(b"my own model")
    plan = U.plan_uninstall(app, remove_folder=full, wipe_data=True)
    assert plan["venv"] == str(app / ".venv") and plan["wipe_data_dir"] == str(folder), plan
    U._default_spawn(plan, 1)
    if case in ("swapped", "renamed"):
        folder.rename(folder.with_name("moved"))
    if case == "swapped":
        mine.parent.mkdir(parents=True)
        mine.write_bytes(b"my own model")
    dead = subprocess.Popen(["true"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir()
    payload = {**watcher_popen["plan"], "audit_log": str(tmp_path / "audit.log")}
    subprocess.run([sys.executable, watcher_file(U._WATCHER_SRC), str(dead.pid)], input=(json.dumps(payload) + "\n").encode("ascii") + U._GO,
                   timeout=120, check=True, env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)})
    text = (tmp_path / "audit.log").read_text(encoding="utf-8")
    if case == "clean":
        assert not (app / ".venv").exists() and "removed venv" in text and app.exists() is not full, text
        return
    assert (case == "renamed" or mine.read_bytes() == b"my own model") and (app / ".venv" / "bin" / "tool").exists(), text
    assert "venv KEPT, with everything in it, because something" in text and "removed venv" not in text, text
    assert (app / "install.sh").exists() is (not full or case == "swapped"), text   # another folder under its name: the app folder stays whole
    assert case == "mine" or (folder.with_name("moved") / "open_omniscience.db").exists(), text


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
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: tmp_path / "elsewhere" / "open_omniscience.db")
    for full in (False, True):
        plan = U.plan_uninstall(app, remove_folder=full)
        assert plan["venv"] == str(app / ".venv") and plan["venv_data"] is None and plan["removable"] is True, plan


def test_the_page_says_it_in_every_language():
    js = read_static("app-backup.js")
    assert js.count(f'"{U.NOTE_VENV_DATA}"') == 1, "one sentence for the page and for the question before it"
    assert "p.venv_data ? withPath(_VENV_DATA, p.venv_data)" in function_source(js, "_uninstallPreviewHtml")
    assert "_uninstallVenvData(p) ? [tf2(_VENV_DATA, { path: p.venv_data })]" in function_source(js, "_uninstallLibraryParts")
    files = sorted((ROOT / "src" / "static" / "locales").glob("*.json"))
    assert len(files) == 12
    for p in files:
        assert "{path}" in json.loads(p.read_text(encoding="utf-8"))[U.NOTE_VENV_DATA], p.name
