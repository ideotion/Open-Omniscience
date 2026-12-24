"""Row 1289 (R1135): the uninstall never crosses a device boundary. Anything inside a folder it removes or wipes that is on another
device, a mount point, or on Windows a junction or other reparse point, is kept untouched with the folders that hold it; a link goes
as a link. The watcher checks at removal time (an unreadable device keeps the entry); the plan, the preview and the note name what
is kept, x12; the log names everything kept. All offline, in temporary folders: a real mount only where this process may mount
(root on Linux), a device made to look different by a prelude everywhere else, a junction on Windows."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import src.safety.uninstall as U
from tests._app_install import mark_app_install, with_app_ident
from tests._watcher_script import watcher_file
from tests.js_source_helper import python_function_source

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "src" / "static" / "locales"
posix_only = pytest.mark.skipif(os.name != "posix", reason="folder handles (POSIX)")

# Run in the watcher before its own code: an entry named OTHERDEV reports another device (as a folder mounted from another disk
# does), wherever the watcher asks (by handle or by path). The open handle still reports the real one, as it would not matter.
_OTHER_DEV = r'''
import os as _os
_NAMES = {"OTHERDEV"}
_real_stat, _real_lstat = _os.stat, _os.lstat
def _shift(r, p):
    if _os.path.basename(_os.fspath(p)) in _NAMES:
        t = list(r)[:10]; t[2] = t[2] + 1
        return _os.stat_result(t)
    return r
def _stat(p, *a, **k): return _shift(_real_stat(p, *a, **k), p)
def _lstat(p, *a, **k): return _shift(_real_lstat(p, *a, **k), p)
_os.stat, _os.lstat = _stat, _lstat
if _real_stat in _os.supports_dir_fd:   # the stand-ins still take a folder handle, so the watcher keeps its by-handle walk
    _os.supports_dir_fd = set(_os.supports_dir_fd) | {_stat, _lstat}
'''


def _watch(tmp_path: Path, plan: dict, prelude: str = "") -> str:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    plan = with_app_ident({"files": [], "venv": None, "audit_log": str(tmp_path / "audit.log"), **plan})
    subprocess.run([sys.executable, watcher_file(prelude + U._WATCHER_SRC), str(dead.pid)],
                   input=(json.dumps(plan) + "\n").encode("ascii"), timeout=120, check=True,
                   env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)})
    return (tmp_path / "audit.log").read_text(encoding="utf-8")


def _app(tmp_path: Path) -> Path:
    app = mark_app_install(tmp_path / "app")
    (app / "src" / "pkg").mkdir(parents=True)
    (app / "src" / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    return app


def _can_mount() -> bool:
    if sys.platform != "linux" or os.geteuid() != 0 or not shutil.which("mount"):
        return False
    return True


def _mount(*args: str) -> bool:
    return subprocess.run(["mount", *args], capture_output=True, timeout=30).returncode == 0


def _umount(p: Path) -> None:
    subprocess.run(["umount", "-l", str(p)], capture_output=True, timeout=30)


@posix_only
@pytest.mark.parametrize("by_handle", [True, False])
def test_a_full_uninstall_keeps_a_folder_on_another_device_untouched(tmp_path, by_handle):
    app = _app(tmp_path)
    other = app / "var" / "OTHERDEV"
    other.mkdir(parents=True)
    (other / "photo.jpg").write_bytes(b"theirs")
    (app / "var" / "cache.tmp").write_bytes(b"c")
    prelude = _OTHER_DEV + ("" if by_handle else "import os as _o2\n_o2.supports_dir_fd = set()\n")
    text = _watch(tmp_path, {"app_folder": str(app)}, prelude)
    assert (other / "photo.jpg").read_bytes() == b"theirs", text   # never entered, never removed
    assert not (app / "src").exists() and not (app / "var" / "cache.tmp").exists(), text   # the rest went
    assert (app / "var").is_dir() and app.is_dir(), text   # the folders holding it stay
    assert "kept untouched .../OTHERDEV in the app folder: it is on another disk or file system" in text, text
    assert "except what is kept untouched in it" in text, text


@posix_only
def test_a_link_inside_is_removed_as_a_link_and_its_target_kept(tmp_path):
    app = _app(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f").write_bytes(b"x")
    (app / "lnk").symlink_to(outside, target_is_directory=True)
    text = _watch(tmp_path, {"app_folder": str(app)})
    assert not app.exists() and (outside / "f").read_bytes() == b"x", text
    assert "kept untouched" not in text, text


@posix_only
def test_the_venv_keeps_what_is_on_another_device(tmp_path):
    venv = tmp_path / "venv"
    (venv / "lib" / "OTHERDEV").mkdir(parents=True)
    (venv / "lib" / "OTHERDEV" / "f").write_bytes(b"theirs")
    (venv / "bin").mkdir()
    (venv / "bin" / "python").write_bytes(b"#!")
    text = _watch(tmp_path, {"venv": str(venv)}, _OTHER_DEV)
    assert (venv / "lib" / "OTHERDEV" / "f").read_bytes() == b"theirs", text
    assert not (venv / "bin").exists(), text
    assert "kept untouched .../OTHERDEV in the venv" in text and "removed the venv except what is kept" in text, text


@posix_only
@pytest.mark.parametrize("by_handle", [True, False])
def test_a_secure_wipe_never_writes_or_removes_what_is_on_another_device(tmp_path, by_handle):
    data = tmp_path / "data"
    (data / "annotations" / "OTHERDEV").mkdir(parents=True)
    (data / "annotations" / "OTHERDEV" / "theirs.txt").write_bytes(b"theirs")
    (data / "annotations" / "n.json").write_bytes(b"{}")
    (data / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + os.urandom(8176))
    prelude = _OTHER_DEV + ("" if by_handle else "import os as _o2\n_o2.supports_dir_fd = set()\n")
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "keys_spec": U._keys_spec()}, prelude)
    assert (data / "annotations" / "OTHERDEV" / "theirs.txt").read_bytes() == b"theirs", text
    assert not (data / "annotations" / "n.json").exists() and not (data / "open_omniscience.db").exists(), text
    assert "kept untouched <data>/.../OTHERDEV in the data folder" in text, text
    assert "THE ERASE MAY BE INCOMPLETE" in text, text
    assert ("went by path" not in text) == (by_handle and os.name == "posix"), text   # each arm walks the way it says


@pytest.mark.skipif(not _can_mount(), reason="needs mount (root on Linux)")
@pytest.mark.parametrize("kind", ["tmpfs", "bind"])
def test_a_real_mount_inside_the_app_folder_is_kept_untouched(tmp_path, kind):
    app = _app(tmp_path)
    mnt = app / "mnt"
    mnt.mkdir()
    src = tmp_path / "elsewhere"
    src.mkdir()
    ok = _mount("-t", "tmpfs", "none", str(mnt)) if kind == "tmpfs" else _mount("--bind", str(src), str(mnt))
    if not ok:
        pytest.skip("this system refuses the mount")
    try:
        (mnt / "theirs.txt").write_bytes(b"theirs")
        plan = U.plan_uninstall(app, remove_folder=True)
        assert {"path": str(mnt), "why": "other_device" if kind == "tmpfs" else "mount_point"} in plan["boundary_kept"], plan
        text = _watch(tmp_path, {"app_folder": str(app)})
        assert (mnt / "theirs.txt").read_bytes() == b"theirs", text
        assert "kept untouched .../mnt in the app folder" in text, text
        assert not (app / "src").exists(), text
    finally:
        _umount(mnt)


@pytest.mark.skipif(not _can_mount(), reason="needs mount (root on Linux)")
def test_a_real_mount_inside_the_data_folder_survives_a_secure_wipe(tmp_path):
    data = tmp_path / "data"
    (data / "annotations").mkdir(parents=True)
    (data / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + os.urandom(8176))
    mnt = data / "annotations" / "mnt"
    mnt.mkdir()
    if not _mount("-t", "tmpfs", "none", str(mnt)):
        pytest.skip("this system refuses the mount")
    try:
        (mnt / "theirs.txt").write_bytes(b"theirs")
        text = _watch(tmp_path, {"wipe_data_dir": str(data), "keys_spec": U._keys_spec()})
        assert (mnt / "theirs.txt").read_bytes() == b"theirs", text
        assert "kept untouched <data>/.../mnt in the data folder" in text and "THE ERASE MAY BE INCOMPLETE" in text, text
    finally:
        _umount(mnt)


def test_the_plan_names_what_is_kept_and_the_note_says_it(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    monkeypatch.setattr(U, "_launcher_paths", lambda: [])
    app = _app(tmp_path)
    (app / "mnt").mkdir()
    monkeypatch.setattr(U, "_mount_points", lambda: {str(app / "mnt")})
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["boundary_kept"] == [{"path": str(app / "mnt"), "why": "mount_point"}] and plan["boundary_checked"], plan
    res = U.request_uninstall(confirm=True, remove_folder=True, src_dir=app, _spawn=lambda *a: None, _arm_shutdown=lambda: None)
    keys = [p["i18n"] for p in res["note_parts"]]
    assert U.NOTE_BOUNDARY_KEPT["mount_point"] in keys, keys
    monkeypatch.setattr(U, "_BOUNDARY_MAX_DIRS", 0)   # the look stops before every folder is seen: said, never "nothing"
    res = U.request_uninstall(confirm=True, remove_folder=True, src_dir=app, _spawn=lambda *a: None, _arm_shutdown=lambda: None)
    assert res["boundary_checked"] is False and U.NOTE_BOUNDARY_UNCHECKED in [p["i18n"] for p in res["note_parts"]], res
    monkeypatch.setattr(U, "_BOUNDARY_MAX_DIRS", 20000)
    monkeypatch.setattr(U, "_BOUNDARY_NAMED", 0)
    res = U.request_uninstall(confirm=True, remove_folder=True, src_dir=app, _spawn=lambda *a: None, _arm_shutdown=lambda: None)
    assert res["boundary_more"] == 1 and {"i18n": U.NOTE_BOUNDARY_MORE, "vars": {"n": "1"}} in res["note_parts"], res


def test_nothing_removed_means_nothing_looked_for(tmp_path, monkeypatch):
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    app = _app(tmp_path)
    plan = U.plan_uninstall(app)   # minimal: no folder goes, no venv here
    assert plan["boundary_kept"] == [] and plan["boundary_checked"] is True, plan


def test_every_boundary_sentence_is_said_in_every_language_and_the_page_uses_the_same_words():
    js = (ROOT / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    keys = [*U.NOTE_BOUNDARY_KEPT.values(), U.NOTE_BOUNDARY_MORE, U.NOTE_BOUNDARY_UNCHECKED]
    for k in keys:
        assert json.dumps(k) in js or f'"{k}"' in js, k
    for why in U.NOTE_BOUNDARY_KEPT:
        assert f"{why}: " in js, why
    for loc in sorted(LOCALES.glob("*.json")):
        table = json.loads(loc.read_text(encoding="utf-8"))
        for k in keys:
            v = table[k]
            for ph in ("{path}", "{n}"):
                assert (ph in k) == (ph in v), (loc.name, k)


def test_the_watcher_checks_the_boundary_on_every_removal_path():
    src = U._WATCHER_SRC
    assert "shutil.rmtree(" not in src   # every removal goes through the bounded walks
    for walk in ("_rm_fd", "_rm_path", "rm_tree_fd", "remove_around"):
        assert "boundary(" in python_function_source(src, walk), walk


@pytest.mark.skipif(os.name != "nt", reason="a junction is a Windows folder link")
def test_a_junction_inside_the_app_folder_is_kept_untouched_on_windows(tmp_path):
    import _winapi  # type: ignore[import-not-found]

    app = _app(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "theirs.txt").write_bytes(b"theirs")
    _winapi.CreateJunction(str(outside), str(app / "jn"))
    text = _watch(tmp_path, {"app_folder": str(app)})
    assert (outside / "theirs.txt").read_bytes() == b"theirs", text
    assert (app / "jn").exists(), text   # the junction itself is kept untouched too (R1135)
    assert "junction or another reparse point" in text, text
    assert not (app / "src").exists(), text


def _other_dev(*names: str) -> str:
    """The prelude, with these folder names on another device too."""
    return _OTHER_DEV + f"_NAMES.update({set(names)!r})\n"


def _secure_payload(data: Path) -> dict:
    return {"wipe_data_dir": str(data), "keys_spec": U._keys_spec(), "shaped_spec": U._shaped_spec(None),
            "hf_token_files": list(U._hf_token_files())}


def _data_with_mountable_models_and_keys(tmp_path: Path) -> tuple[Path, Path, Path]:
    from src.safety.data_scope import APP_KEY_NAMES

    data = tmp_path / "data"
    token_name = sorted(U._hf_token_files())[0]
    token = data / "models" / "huggingface" / token_name
    token.parent.mkdir(parents=True)
    token.write_bytes(b"hf_secret")
    key = data / "keys" / sorted(APP_KEY_NAMES)[0]
    key.parent.mkdir(parents=True)
    key.write_bytes(b"key-bytes")
    (data / "keys" / "not-the-apps.txt").write_bytes(b"theirs")   # keys then holds what the app did not write: its key files are roots
    (data / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + os.urandom(8176))
    return data, token, key


@posix_only
def test_a_secure_wipe_never_reaches_through_a_mounted_folder_between_the_data_folder_and_what_it_wipes(tmp_path):
    """A models or keys folder of the data folder on another disk: the token and key files in it are its, never written or removed
    (the check runs from the data folder down to every file it wipes, not only from each file's own folder)."""
    data, token, key = _data_with_mountable_models_and_keys(tmp_path)
    text = _watch(tmp_path, _secure_payload(data), _other_dev("models", "keys"))
    assert token.read_bytes() == b"hf_secret" and key.read_bytes() == b"key-bytes", text
    assert "kept untouched <data>/.../models in the data folder" in text, text
    assert "kept untouched <data>/.../keys in the data folder" in text, text
    assert not (data / "open_omniscience.db").exists() and "THE ERASE MAY BE INCOMPLETE" in text, text
    assert text.count("kept untouched <data>/.../models") == 1, text   # named once, whichever walk met it


@posix_only
@pytest.mark.parametrize("by_handle", [True, False])
def test_a_venv_on_another_device_is_kept_whole(tmp_path, by_handle):
    app = _app(tmp_path)
    venv = app / ".venv"
    (venv / "lib").mkdir(parents=True)
    (venv / "lib" / "f").write_bytes(b"theirs")
    prelude = _other_dev(".venv") + ("" if by_handle else "import os as _o2\n_o2.supports_dir_fd = set()\n")
    text = _watch(tmp_path, {"app_folder": str(app), "venv": str(venv)}, prelude)
    assert (venv / "lib" / "f").read_bytes() == b"theirs", text
    assert not (app / "src").exists(), text
    assert "venv KEPT untouched (named below)" in text and "kept untouched .../.venv in the venv" in text, text
    assert text.count("kept untouched .../.venv") == 1, text


@pytest.mark.skipif(not _can_mount(), reason="needs mount (root on Linux)")
def test_real_mounts_at_models_keys_and_the_venv_are_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    data, token, key = _data_with_mountable_models_and_keys(tmp_path)
    app = _app(tmp_path)
    venv = app / ".venv"
    venv.mkdir()
    mounts = []
    try:
        for m in (data / "models", data / "keys", venv):
            keep = {p.name: p.read_bytes() for p in m.rglob("*") if p.is_file()} if m.exists() else {}
            saved = tmp_path / ("saved-" + m.name)
            shutil.copytree(m, saved)
            if not _mount("-t", "tmpfs", "none", str(m)):
                pytest.skip("this system refuses the mount")
            mounts.append(m)
            shutil.copytree(saved, m, dirs_exist_ok=True)
            assert {p.name: p.read_bytes() for p in m.rglob("*") if p.is_file()} == keep
        (venv / "theirs").write_bytes(b"theirs")
        plan = U.plan_uninstall(app, remove_folder=True)   # before the watcher: it is what the preview says
        assert {"path": str(venv), "why": "other_device"} in plan["boundary_kept"], plan
        text = _watch(tmp_path, {**_secure_payload(data), "app_folder": str(app), "venv": str(venv)})
        assert token.read_bytes() == b"hf_secret" and key.read_bytes() == b"key-bytes", text
        assert (venv / "theirs").read_bytes() == b"theirs" and not (app / "src").exists(), text
    finally:
        for m in reversed(mounts):
            _umount(m)


def test_the_planner_never_names_a_folder_kept_anyway_and_names_a_mounted_venv(tmp_path, monkeypatch):
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    app = _app(tmp_path)
    (app / ".venv" / "bin").mkdir(parents=True)
    (app / "data").mkdir()
    monkeypatch.setattr(U, "_mount_points", lambda: {str(app / ".venv"), str(app / "data")})
    found, complete = U._boundary_points([str(app)], skip=[str(app / "data")], tops=[str(app / ".venv")])
    assert complete and found == [{"path": str(app / ".venv"), "why": "mount_point"}], found


def _tmpfs(where: Path) -> bool:
    where.mkdir(parents=True, exist_ok=True)
    return _mount("-t", "tmpfs", "none", str(where))


@pytest.mark.skipif(not _can_mount(), reason="needs mount (root on Linux)")
def test_a_data_folder_or_store_linked_to_another_disk_is_still_wiped(tmp_path):
    """The operator's choice: a data folder (or columnar store) set up as a link to another drive is wiped where it leads, the
    device compared with the folder the link leads to, never with the link itself."""
    disk = tmp_path / "disk"
    if not _tmpfs(disk):
        pytest.skip("this system refuses the mount")
    try:
        real = disk / "data"
        real.mkdir()
        (real / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + os.urandom(8176))
        (real / "annotations").mkdir()
        (real / "annotations" / "a.json").write_bytes(b"{}")
        store = disk / "store"
        store.mkdir()
        (store / "analytics.duckdb").write_bytes(os.urandom(4096))
        (tmp_path / "data").symlink_to(real, target_is_directory=True)
        (tmp_path / "store").symlink_to(store, target_is_directory=True)
        text = _watch(tmp_path, {**_secure_payload(tmp_path / "data"), "wipe_store_dir": str(tmp_path / "store")})
        assert not (real / "open_omniscience.db").exists() and not (real / "annotations" / "a.json").exists(), text
        assert not (store / "analytics.duckdb").exists(), text
        assert "kept untouched" not in text and "appeared after" not in text, text
        found, complete = U._boundary_points([str(tmp_path / "data")], files=[str(tmp_path / "store" / "analytics.duckdb")])
        assert found == [] and complete, found
    finally:
        _umount(disk)


@posix_only
def test_a_mount_inside_the_keys_folder_is_named_in_the_log(tmp_path):
    data, token, key = _data_with_mountable_models_and_keys(tmp_path)
    (data / "keys" / "OTHERDEV").mkdir()
    (data / "keys" / "OTHERDEV" / "theirs").write_bytes(b"theirs")
    text = _watch(tmp_path, _secure_payload(data), _OTHER_DEV)
    assert (data / "keys" / "OTHERDEV" / "theirs").read_bytes() == b"theirs", text
    assert [ln for ln in text.splitlines() if "kept untouched" in ln and "OTHERDEV" in ln], text


@posix_only
@pytest.mark.parametrize("around", [False, True])
def test_the_app_folder_line_says_what_stays_when_only_the_venv_is_kept(tmp_path, around):
    app = _app(tmp_path)
    venv = app / ".venv"
    (venv / "lib").mkdir(parents=True)
    extra = {}
    if around:   # a folder kept inside the app folder: the rest goes around it, by handle
        (app / "data").mkdir()
        extra = {"keep_dirs": U._keep_dirs({"data_dir": str(app / "data")})}
    if around:   # by handle: the stat prelude would turn handles off here, so a real mount
        if not _can_mount() or not _tmpfs(venv):
            pytest.skip("needs mount (root on Linux)")
        try:
            (venv / "lib").mkdir()
            text = _watch(tmp_path, {"app_folder": str(app), "venv": str(venv), **extra})
            assert (venv / "lib").is_dir() and not (app / "src").exists(), text
        finally:
            _umount(venv)
    else:
        text = _watch(tmp_path, {"app_folder": str(app), "venv": str(venv)}, _other_dev(".venv"))
    assert (app / ".venv").is_dir() and not (app / "src").exists(), text
    assert "app folder KEPT" not in text, text
    lines = [ln.split("  ", 1)[-1] for ln in text.splitlines()]
    assert not [ln for ln in lines if ln.startswith("removed app folder") and "kept inside it" not in ln], text
    assert [ln for ln in lines if "except what is kept untouched" in ln or "around the folder(s) kept inside it" in ln], text


def test_a_venv_on_another_disk_is_never_said_to_be_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    app = _app(tmp_path)
    (app / ".venv" / "bin").mkdir(parents=True)
    monkeypatch.setattr(U, "_mount_points", lambda: {str(app / ".venv")})
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["venv"] is None and plan["venv_kept"] is None and plan["venv_boundary"] == str(app / ".venv"), plan
    assert {"path": str(app / ".venv"), "why": "mount_point"} in plan["boundary_kept"], plan
    res = U.request_uninstall(confirm=True, src_dir=app, remove_folder=True, _spawn=lambda p, pid: None, _arm_shutdown=lambda: None)
    keys = [p["i18n"] for p in res["note_parts"]]
    assert keys[0] == U.NOTE_STOP_LAUNCHERS_AND_FOLDER and U.NOTE_BOUNDARY_KEPT["mount_point"] in keys, keys
    minimal = U.plan_uninstall(app, remove_folder=False)
    if not minimal["launchers"]:
        assert minimal["removable"] is False, minimal


def test_a_data_folder_inside_the_app_folder_that_is_a_mount_is_wiped_not_said_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    app = _app(tmp_path)
    data = app / "OOS data"
    data.mkdir()
    (data / "corpus.db").write_text("x", encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(data))
    monkeypatch.setattr(U, "_mount_points", lambda: {str(data)})
    plan = U.plan_uninstall(app, remove_folder=True, wipe_data=True)
    assert plan["wipe_data_dir"] and all(b["path"] != str(data) for b in plan["boundary_kept"]), plan


@pytest.mark.skipif(not _can_mount(), reason="needs mount (root on Linux)")
def test_a_store_inside_the_data_folder_is_looked_into_and_on_its_own_disk_is_wiped(tmp_path):
    data = tmp_path / "data"
    store = data / "columnar"
    inner = store / "mnt"
    inner.mkdir(parents=True)
    (data / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + os.urandom(8176))
    held = [str(data), str(store)]
    if not _tmpfs(inner):
        pytest.skip("this system refuses the mount")
    try:   # the store on the data folder's disk: the data walk goes through it, so a mount in it is named
        found, complete = U._boundary_points([str(data)], skip=[str(data)], held=held)
        assert found == [{"path": str(inner), "why": "other_device"}] and complete, found
    finally:
        _umount(inner)
    if not _tmpfs(store):
        pytest.skip("this system refuses the mount")
    try:   # the store folder on its own disk: the operator's choice, its files wiped by its own pass, named as such
        (store / "analytics.duckdb").write_bytes(os.urandom(4096))
        (store / "theirs.txt").write_bytes(b"theirs")
        found, complete = U._boundary_points([str(data)], skip=[str(data)], held=held)
        assert found == [{"path": str(store), "why": "holds_wiped"}] and complete, found
        text = _watch(tmp_path, {**_secure_payload(data), "wipe_store_dir": str(store)})
        assert not (store / "analytics.duckdb").exists() and not (data / "open_omniscience.db").exists(), text
        assert (store / "theirs.txt").read_bytes() == b"theirs", text
        assert "kept untouched <" not in text and "holds the data folder or the columnar store (the lines above" in text, text
    finally:
        _umount(store)


@pytest.mark.skipif(not _can_mount(), reason="needs mount (root on Linux)")
@pytest.mark.parametrize("by_handle", [True, False])
def test_a_mount_in_the_app_folder_holding_the_wiped_data_folder_is_named_as_holding_it(tmp_path, monkeypatch, by_handle):
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    app = _app(tmp_path)
    x = app / "x"
    if not _tmpfs(x):
        pytest.skip("this system refuses the mount")
    try:
        data = x / "OOS data"
        data.mkdir()
        (data / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + os.urandom(8176))
        (x / "other.txt").write_bytes(b"theirs")
        monkeypatch.setenv("OO_DATA_DIR", str(data))
        plan = U.plan_uninstall(app, remove_folder=True, wipe_data=True)
        assert {"path": str(x), "why": "holds_wiped"} in plan["boundary_kept"], plan
        payload = {**_secure_payload(data), "app_folder": str(app), "keep_dirs": U._keep_dirs({"data_dir": str(data)})}
        text = _watch(tmp_path, payload, "" if by_handle else "import os as _o2\n_o2.supports_dir_fd = set()\n")
        assert (x / "other.txt").read_bytes() == b"theirs" and not (data / "open_omniscience.db").exists(), text
        assert not (app / "src").exists(), text
        assert "kept untouched ." not in text and "holds the data folder or the columnar store" in text, text
        lines = [ln.split("  ", 1)[-1] for ln in text.splitlines()]
        assert not [ln for ln in lines if ln.startswith("removed app folder") and "kept inside it" not in ln], text
        assert not [ln for ln in lines if ln.startswith("app folder KEPT")], text
    finally:
        _umount(x)


@posix_only
def test_a_deeper_mount_inside_the_keys_folder_is_named_in_the_log(tmp_path):
    data, token, key = _data_with_mountable_models_and_keys(tmp_path)
    (data / "keys" / "sub" / "OTHERDEV").mkdir(parents=True)
    (data / "keys" / "sub" / "OTHERDEV" / "theirs").write_bytes(b"theirs")
    text = _watch(tmp_path, _secure_payload(data), _OTHER_DEV)
    assert (data / "keys" / "sub" / "OTHERDEV" / "theirs").read_bytes() == b"theirs", text
    assert [ln for ln in text.splitlines() if "kept untouched" in ln and "OTHERDEV" in ln], text


def test_a_venv_link_into_a_kept_mount_is_never_said_to_be_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    app = _app(tmp_path)
    (app / "venvs" / "py" / "bin").mkdir(parents=True)
    (app / ".venv").symlink_to(app / "venvs" / "py", target_is_directory=True)
    monkeypatch.setattr(U, "_mount_points", lambda: {str(app / "venvs")})
    plan = U.plan_uninstall(app, remove_folder=True)
    assert {"path": str(app / "venvs"), "why": "mount_point"} in plan["boundary_kept"], plan
    assert not plan["venv"] and not plan["venv_in_folder"], plan


@pytest.mark.skipif(not _can_mount(), reason="needs mount (root on Linux)")
def test_a_mount_in_the_data_folder_holding_the_store_is_named_and_the_rest_kept(tmp_path):
    data = tmp_path / "data"
    m = data / "m"
    m.mkdir(parents=True)
    (data / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + os.urandom(8176))
    if not _tmpfs(m):
        pytest.skip("this system refuses the mount")
    try:
        store = m / "columnar"
        store.mkdir()
        (store / "analytics.duckdb").write_bytes(os.urandom(4096))
        (m / "notes.txt").write_bytes(b"theirs")
        found, complete = U._boundary_points([str(data)], skip=[str(data)], held=[str(data), str(store)])
        assert found == [{"path": str(m), "why": "holds_wiped"}] and complete, found
        text = _watch(tmp_path, {**_secure_payload(data), "wipe_store_dir": str(store)})
        assert not (store / "analytics.duckdb").exists() and (m / "notes.txt").read_bytes() == b"theirs", text
        assert "kept <data>/.../m in the data folder" in text and "THE ERASE MAY BE INCOMPLETE" in text, text
    finally:
        _umount(m)


@pytest.mark.skipif(not _can_mount(), reason="needs mount (root on Linux)")
def test_a_file_mounted_in_the_keys_folder_is_named_in_the_log(tmp_path):
    data, token, key = _data_with_mountable_models_and_keys(tmp_path)
    src = tmp_path / "elsewhere.bin"
    src.write_bytes(b"theirs")
    bound = data / "keys" / "bound.bin"
    bound.write_bytes(b"")
    if not _mount("--bind", str(src), str(bound)):
        pytest.skip("this system refuses the mount")
    try:
        text = _watch(tmp_path, _secure_payload(data))
        assert src.read_bytes() == b"theirs", text
        assert [ln for ln in text.splitlines() if "kept untouched" in ln and "bound.bin" in ln], text
    finally:
        _umount(bound)


def test_a_venv_link_into_a_kept_mount_is_said_as_a_link(tmp_path, monkeypatch):
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    app = _app(tmp_path)
    (app / "venvs" / "py" / "bin").mkdir(parents=True)
    (app / ".venv").symlink_to(app / "venvs" / "py", target_is_directory=True)
    monkeypatch.setattr(U, "_mount_points", lambda: {str(app / "venvs")})
    res = U.request_uninstall(confirm=True, src_dir=app, remove_folder=True, _spawn=lambda p, pid: None, _arm_shutdown=lambda: None)
    assert res["venv_link"] == str(app / ".venv"), res
    assert [p["i18n"] for p in res["note_parts"]][0] == U.NOTE_STOP_LAUNCHERS_AND_FOLDER, res["note_parts"]


@pytest.mark.skipif(os.name != "nt", reason="a junction is a Windows folder link")
def test_a_data_folder_that_is_a_junction_is_wiped_through_it_and_kept(tmp_path):
    target = tmp_path / "elsewhere" / "data"
    target.mkdir(parents=True)
    (target / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + os.urandom(8176))
    (target / "sub").mkdir()
    (target / "sub" / "f").write_bytes(b"x")
    data = tmp_path / "data"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(data), str(target)], check=True, capture_output=True)
    text = _watch(tmp_path, _secure_payload(data))
    assert not (target / "open_omniscience.db").exists() and not (target / "sub" / "f").exists(), text
    assert "kept untouched" not in text, text



@posix_only
def test_a_data_folder_that_is_a_link_is_said_kept_as_a_link_once_emptied(tmp_path):
    real = tmp_path / "elsewhere" / "OOS data"
    real.mkdir(parents=True)
    (real / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + os.urandom(8176))
    data = tmp_path / "data"
    data.symlink_to(real, target_is_directory=True)
    text = _watch(tmp_path, _secure_payload(data))
    assert not os.listdir(real) and data.is_symlink(), text
    assert "is a link or a junction: what it leads to was emptied, and the link itself is kept" in text, text
    assert "remove it by hand" not in text, text


def _watcher_reparse_boundary():
    """The watcher's own ``reparse_boundary``, taken out of its source, so the tag rule runs on every system (Windows CI too)."""
    ns: dict = {}
    exec(python_function_source(U._WATCHER_SRC, "reparse_boundary"), ns)   # noqa: S102 - the app's own source, a pure function of a stat result
    return ns["reparse_boundary"]


@pytest.mark.parametrize(("attrs", "tag", "kept"), [
    (0, 0, False),                 # not a reparse point
    (0x400, 0xA0000003, True),     # a junction or a volume mount point (IO_REPARSE_TAG_MOUNT_POINT)
    (0x400, 0xA000000C, True),     # a symbolic link (name surrogate)
    (0x400, 0, True),              # a reparse point whose tag could not be read: kept, fail safe
    (0x400, 0x9000001A, False),    # a OneDrive placeholder (IO_REPARSE_TAG_CLOUD_6): an ordinary file
    (0x400, 0x80000013, False),    # a deduplicated file (IO_REPARSE_TAG_DEDUP)
    (0x400, 0x80000017, False),    # a compressed file (IO_REPARSE_TAG_WOF)
    (0x400, 0x8000001B, False),    # an app execution alias (IO_REPARSE_TAG_APPEXECLINK)
])
def test_only_a_name_surrogate_or_unreadable_reparse_point_is_a_boundary(attrs, tag, kept):
    """Coordinator 12-23, aligned with R779: the planner and the watcher apply the same tag rule."""
    import types

    st = types.SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_dev=1, st_file_attributes=attrs, st_reparse_tag=tag)
    assert U._reparse_boundary(st) is kept
    assert _watcher_reparse_boundary()(st) is kept
    assert (U._boundary_why("x", st, 1, set()) == "reparse_point") is kept


def test_the_planner_names_an_unreadable_venv_and_never_twice(tmp_path, monkeypatch):
    venv = tmp_path / "app" / ".venv"
    venv.mkdir(parents=True)
    real = os.lstat

    def refuse(p, *a, **k):
        if os.fspath(p) == str(venv):
            raise PermissionError(13, "denied", str(venv))
        return real(p, *a, **k)

    from tests.os_scope import scope_os

    with pytest.MonkeyPatch.context() as mp:   # R351: os.lstat replaced as this module sees it, never process-wide
        scope_os(mp, U, lstat=refuse)
        found, _ = U._boundary_points([], tops=[str(venv)])
    assert found == [{"path": str(venv), "why": "unreadable"}], found
    monkeypatch.setattr(U, "_mount_points", lambda: {str(venv)})
    monkeypatch.setattr(U, "_BOUNDARY_MAX_DIRS", 1)
    found, complete = U._boundary_points([str(tmp_path / "app")], tops=[str(venv)])
    assert [f["path"] for f in found].count(str(venv)) == 1, found


def test_the_planner_names_another_device_and_a_folder_holding_the_wiped_data_as_a_normal_user(tmp_path):
    """The planner's own device comparison runs on every runner, not only where a root run can mount: ``os.lstat`` and ``os.stat``
    report another device for two folders as this module sees them (R351), one of them holding the data folder wiped on purpose."""
    import types

    from tests.os_scope import scope_os

    app = _app(tmp_path)
    other = app / "elsewhere"
    holds = app / "holder"
    data = holds / "data"
    for d in (other, data):
        d.mkdir(parents=True)
    (other / "f.txt").write_text("x", encoding="utf-8")
    moved = {str(other), str(holds), str(other / "f.txt")}
    real_lstat, real_stat = os.lstat, os.stat

    def shifted(real):
        def call(p, *a, **k):
            st = real(p, *a, **k)
            if os.fspath(p) in moved:
                fields = {n: getattr(st, n) for n in dir(st) if n.startswith("st_")}
                fields["st_dev"] = st.st_dev + 1
                return types.SimpleNamespace(**fields)
            return st
        return call

    with pytest.MonkeyPatch.context() as mp:
        scope_os(mp, U, lstat=shifted(real_lstat), stat=shifted(real_stat))
        mp.setattr(U, "_mount_points", lambda: set())
        found, complete = U._boundary_points([str(app)], held=[str(data), ""])
    assert complete
    assert {"path": str(other), "why": "other_device"} in found, found
    assert {"path": str(holds), "why": "holds_wiped"} in found, found
    assert len(found) == 2, found
