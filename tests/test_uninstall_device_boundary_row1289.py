"""Row 1289 (R1135): the uninstall never crosses a device boundary. Anything inside a folder it removes or wipes that is on another
device, a mount point, or on Windows a junction or other reparse point, is kept untouched with the folders that hold it; a link goes
as a link. The watcher checks at removal time (an unreadable device keeps the entry); the plan, the preview and the note name what
is kept, x12; the log names everything kept. All offline, in temporary folders: a real mount only where this process may mount
(root on Linux), a device made to look different by a prelude everywhere else, a junction on Windows."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import src.safety.uninstall as U
from tests._app_install import mark_app_install, with_app_ident
from tests._watcher_script import watcher_file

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
    for walk in ("def _rm_fd(", "def _rm_path(", "def rm_tree_fd(", "def remove_around("):
        body = src.split(walk, 1)[1].split("\ndef ", 1)[0]
        assert "boundary(" in body, walk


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
