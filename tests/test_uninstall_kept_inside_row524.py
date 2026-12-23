"""Row 524 (R867): a full uninstall of a source checkout keeps the data folder (<repo>/data) and a columnar store inside the
app folder whole. The rest of the app folder is removed around them by folder handle; when it cannot be established that a
kept folder is the one planned, the app folder is not removed at all. Said in the preview before confirming, and in the log."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._app_install import mark_app_install, with_app_ident
from tests._watcher_script import watcher_file
from tests.js_source_helper import function_source, read_static

ROOT = Path(__file__).resolve().parents[1]
posix_only = pytest.mark.skipif(os.name != "posix", reason="folder handles (POSIX)")
KEY_DATA = "Your data at {path} is inside the app folder and is kept: the rest of the app folder is deleted around it."
KEY_STORE = ("Your columnar store at {path} is inside the app folder and is kept: the rest of the app folder is deleted around "
             "it.")


def _checkout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A source layout: the app folder holds the code, a venv, <repo>/data (with keys) and a columnar store in data's sibling."""
    app = tmp_path / "Open-Omniscience"
    (app / "src" / "pkg").mkdir(parents=True)
    (app / "src" / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (app / "README.md").write_text("readme\n", encoding="utf-8")
    mark_app_install(app)
    data = app / "data"
    (data / "keys").mkdir(parents=True)
    (data / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + os.urandom(8176))
    (data / "keys" / "custody_ed25519.pem").write_bytes(os.urandom(64))
    (data / "annotations").mkdir()
    (data / "annotations" / "n.json").write_text('{"a": 1}', encoding="utf-8")
    store = app / "var" / "columnar"
    store.mkdir(parents=True)
    (store / "analytics.duckdb").write_bytes(os.urandom(4096))
    (app / "var" / "cache.tmp").write_bytes(b"c" * 10)
    return app, data, store


def _digest(folder: Path) -> dict[str, str]:
    return {str(p.relative_to(folder)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.rglob("*")) if p.is_file()}


def _watch(tmp_path: Path, plan: dict, prelude: str = "") -> str:
    from src.safety.uninstall import _WATCHER_SRC

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    plan = with_app_ident({"files": [], "venv": None, "audit_log": str(tmp_path / "audit.log"), **plan})
    subprocess.run([sys.executable, watcher_file(prelude + _WATCHER_SRC), str(dead.pid)], input=(json.dumps(with_app_ident(plan)) + "\n").encode("ascii"), timeout=120, check=True,
                   env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)})
    return (tmp_path / "audit.log").read_text(encoding="utf-8")


def _keep(data: Path, store: Path | None = None) -> list:
    from src.safety.uninstall import _keep_dirs

    return _keep_dirs({"data_dir": str(data), "store_dir": str(store) if store else None})


@posix_only
def test_a_full_uninstall_of_a_source_checkout_keeps_every_byte_of_data_store_and_keys(tmp_path):
    app, data, store = _checkout(tmp_path)
    before_data, before_store = _digest(data), _digest(store)
    keep = [[w, str(f), os.stat(f).st_dev, os.stat(f).st_ino] for w, f in (("data", data), ("store", store))]   # built by hand:
    text = _watch(tmp_path, {"app_folder": str(app), "keep_dirs": keep})          # the same payload fails on the old watcher
    assert _digest(data) == before_data, text          # the database, the keys and the rest, byte for byte
    assert _digest(store) == before_store, text
    assert not (app / "src").exists() and not (app / "README.md").exists(), text   # the rest of the app folder went
    assert not (app / "var" / "cache.tmp").exists(), text                          # beside the store, on the way down to it
    assert "kept the data folder" in text and "kept the columnar store" in text, text
    assert "removed app folder" in text and "around the folder(s) kept inside it" in text, text


@posix_only
def test_a_kept_folder_that_is_not_the_one_planned_keeps_the_whole_app_folder(tmp_path):
    app, data, _store = _checkout(tmp_path)
    keep = _keep(data)
    keep[0][3] = keep[0][3] + 1   # the identity the plan recorded is not the folder there now
    text = _watch(tmp_path, {"app_folder": str(app), "keep_dirs": keep})
    assert (app / "src" / "pkg" / "mod.py").exists() and (data / "open_omniscience.db").exists(), text
    assert "app folder KEPT" in text and "could not be established" in text, text


@posix_only
def test_a_kept_folder_that_cannot_be_looked_at_when_planned_keeps_the_whole_app_folder(tmp_path):
    app, data, _store = _checkout(tmp_path)
    text = _watch(tmp_path, {"app_folder": str(app), "keep_dirs": [["data", str(data), -1, -1]]})
    assert (app / "README.md").exists() and (data / "keys" / "custody_ed25519.pem").exists(), text
    assert "could not be established" in text, text


@posix_only
def test_a_data_folder_outside_the_app_folder_leaves_the_app_folder_removed_whole(tmp_path):
    app, _data, _store = _checkout(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "x.db").write_bytes(b"x")
    text = _watch(tmp_path, {"app_folder": str(app), "keep_dirs": _keep(outside)})
    assert not app.exists(), text
    assert (outside / "x.db").read_bytes() == b"x", text
    assert "removed app folder" in text and "around" not in text, text


@posix_only
def test_a_link_into_the_data_folder_is_removed_as_a_link(tmp_path):
    app, data, _store = _checkout(tmp_path)
    (app / "src" / "to-data").symlink_to(data, target_is_directory=True)
    before = _digest(data)
    text = _watch(tmp_path, {"app_folder": str(app), "keep_dirs": _keep(data)})
    assert _digest(data) == before, text
    assert not (app / "src").exists(), text


@posix_only
def test_a_data_folder_reached_through_a_link_inside_the_app_folder_is_kept(tmp_path):
    app, data, _store = _checkout(tmp_path)
    link = app / "data-link"
    link.symlink_to(data, target_is_directory=True)
    before = _digest(data)
    text = _watch(tmp_path, {"app_folder": str(app), "keep_dirs": _keep(link)})
    assert _digest(data) == before, text
    assert "kept the data folder" in text, text


def test_the_plan_names_what_is_kept_inside_and_the_note_says_it(tmp_path, monkeypatch):
    from src.safety import uninstall as u

    app, data, _store = _checkout(tmp_path)
    monkeypatch.setenv("OO_DATA_DIR", str(data))
    monkeypatch.setattr(u, "_launcher_paths", lambda: [])
    plan = u.plan_uninstall(app, remove_folder=True)
    assert plan["kept_inside"] == [{"what": "data", "path": str(data), "wiped": False}]
    assert plan["app_folder_kept"] is (os.name != "posix")
    assert u.plan_uninstall(app, remove_folder=False)["kept_inside"] == []           # minimal: no app folder removed
    seen = {}
    r = u.request_uninstall(src_dir=app, confirm=True, remove_folder=True, _spawn=lambda p, pid: seen.update(p),
                            _arm_shutdown=lambda: None)
    if plan["app_folder_kept"]:
        # no folder handles (Windows): the app folder is kept whole, and the note says that instead of "deleted around it"
        assert any(x.get("i18n") == u.NOTE_APP_FOLDER_KEPT and x["vars"]["path"] == str(plan["app_folder"]) for x in r["note_parts"]), r["note_parts"]
        assert not any(x.get("i18n") == KEY_DATA for x in r["note_parts"]), r["note_parts"]
    else:
        assert any(x.get("i18n") == KEY_DATA and x["vars"]["path"] == str(data) for x in r["note_parts"]), r["note_parts"]


def test_the_spawned_watcher_is_handed_the_folders_to_keep(tmp_path, monkeypatch, fake_watcher_spawn, watcher_popen):
    from src.safety import uninstall as u

    app, data, store = _checkout(tmp_path)
    seen = watcher_popen
    plan = {"launchers": [], "venv": None, "app_folder": str(app), "data_dir": str(data), "store_dir": str(store),
            "audit_log": str(tmp_path / "a.log")}
    u._default_spawn(plan, 1)
    payload = seen["plan"]
    st = os.stat(data)
    assert ["data", str(data), st.st_dev, st.st_ino] in payload["keep_dirs"]
    assert any(k[0] == "store" and k[1] == str(store) for k in payload["keep_dirs"])


def test_the_preview_names_a_kept_folder_inside_the_app_folder_in_every_language():
    body = function_source(read_static("app-backup.js"), "_uninstallPreviewHtml")
    assert f'"{KEY_DATA}"' in body and f'"{KEY_STORE}"' in body and "p.kept_inside" in body
    for p in sorted((ROOT / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in (KEY_DATA, KEY_STORE):
            assert d.get(k) and "{path}" in d[k], (p.name, k)


KEY_AFTER_WIPE = ("The folder {path} inside the app folder is kept after the wipe, with anything in it the app did not write: the "
                  "rest of the app folder is deleted around it.")
KEY_APP_KEPT = "The app folder {path} is kept: your data is inside it, and this system cannot delete the rest of it safely."

_OLD_RMTREE = """
import shutil as _sh
_rt = _sh.rmtree
def _rmtree(path, *a, **k):   # the system Python of macOS (3.9) and Ubuntu 22.04 (3.10): no dir_fd
    if "dir_fd" in k: raise TypeError("rmtree() got an unexpected keyword argument 'dir_fd'")
    return _rt(path, *a, **k)
_sh.rmtree = _rmtree
"""


@posix_only
def test_a_system_python_without_rmtree_by_handle_still_keeps_the_data_and_writes_its_log(tmp_path):
    """Security reads of row 524 (B1): the watcher runs on the system Python, which may be 3.9 or 3.10."""
    app, data, store = _checkout(tmp_path)
    before = _digest(data)
    text = _watch(tmp_path, {"app_folder": str(app), "keep_dirs": _keep(data, store)}, _OLD_RMTREE)
    assert _digest(data) == before and not (app / "src").exists(), text
    assert "removed app folder" in text and "uninstall watcher done" in text, text


_LISTDIR_FAILS_LATER = """
import os as _os
_ld = _os.listdir; _n = [0]
def _listdir(p="."):
    if isinstance(p, int):
        _n[0] += 1
        if _n[0] == 3: raise PermissionError(13, "denied")
    return _ld(p)
_os.listdir = _listdir
_os.supports_fd.add(_listdir)
"""


@posix_only
def test_a_walk_that_fails_part_way_says_what_it_removed(tmp_path):
    """Security reads of row 524 (S1): a partial removal is never logged as none."""
    app, data, store = _checkout(tmp_path)
    for i in range(5):
        (app / f"d{i}").mkdir()
        (app / f"d{i}" / "f").write_text("x", encoding="utf-8")
    before = _digest(data)
    text = _watch(tmp_path, {"app_folder": str(app), "keep_dirs": _keep(data, store)}, _LISTDIR_FAILS_LATER)
    assert _digest(data) == before, text
    assert "removed part of the app folder" in text and "could not be removed" in text, text
    assert "was not removed" not in text, text


_NO_HANDLES = """
import os as _os
_os.supports_dir_fd.discard(_os.open)
"""


@posix_only
def test_without_folder_handles_the_app_folder_is_kept_whole(tmp_path):
    app, data, _store = _checkout(tmp_path)
    text = _watch(tmp_path, {"app_folder": str(app), "keep_dirs": _keep(data)}, _NO_HANDLES)
    assert (app / "README.md").exists() and (data / "open_omniscience.db").exists(), text
    assert "cannot remove the rest of it by folder handle" in text, text


def test_without_folder_handles_the_preview_says_the_app_folder_is_kept(tmp_path, monkeypatch):
    from src.safety import uninstall as u

    app, data, _store = _checkout(tmp_path)
    monkeypatch.setenv("OO_DATA_DIR", str(data))
    monkeypatch.setattr(u, "_launcher_paths", lambda: [])
    monkeypatch.setattr(u, "_folder_handles", lambda: False)
    plan = u.plan_uninstall(app, remove_folder=True)
    assert plan["app_folder_kept"] is True
    r = u.request_uninstall(src_dir=app, confirm=True, remove_folder=True, _spawn=lambda p, pid: None, _arm_shutdown=lambda: None)
    keys = [x.get("i18n") for x in r["note_parts"]]
    assert KEY_APP_KEPT in keys and u.NOTE_STOP_AND_FOLDER not in keys, keys


@posix_only
def test_a_data_folder_moved_elsewhere_inside_the_app_folder_is_still_kept(tmp_path):
    """Security reads of row 524 (low): a kept folder is known by its identity wherever it is found."""
    app, data, _store = _checkout(tmp_path)
    keep = _keep(data)
    before = _digest(data)
    moved = app / "src" / "pkg" / "data-moved"
    data.rename(moved)
    text = _watch(tmp_path, {"app_folder": str(app), "keep_dirs": keep})
    assert _digest(moved) == before, text
    assert not (app / "README.md").exists() and not (app / "src" / "pkg" / "mod.py").exists(), text
    assert "found at another place inside the app folder" in text, text


@posix_only
def test_a_store_inside_the_data_folder_and_a_data_folder_that_is_the_app_folder(tmp_path):
    app, data, _store = _checkout(tmp_path)
    inner = data / "columnar"
    inner.mkdir()
    (inner / "analytics.duckdb").write_bytes(b"d" * 100)
    before = _digest(data)
    text = _watch(tmp_path, {"app_folder": str(app), "keep_dirs": _keep(data, inner)})
    assert _digest(data) == before, text
    other = tmp_path / "t2"
    other.mkdir()
    app2, _d2, _s2 = _checkout(other)
    text2 = _watch(other, {"app_folder": str(app2), "keep_dirs": _keep(app2)})
    assert (app2 / "README.md").exists() and "it is your data folder or columnar store itself" in text2, text2


@posix_only
def test_spellings_that_differ_never_decide_whether_a_folder_is_inside(tmp_path):
    """Security reads of row 524 (S2): inside is decided by identity. A second spelling of the app folder (a link here, letter
    case on a case-insensitive disk) still keeps the data."""
    app, data, _store = _checkout(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(app, target_is_directory=True)
    before = _digest(data)
    text = _watch(tmp_path, {"app_folder": str(app), "keep_dirs": _keep(alias / "data")})
    assert _digest(data) == before, text
    from src.safety.uninstall import _inside

    assert _inside(str(alias / "data"), str(app)) and not _inside(str(tmp_path / "home"), str(app))


@posix_only
def test_a_wiped_store_left_inside_the_app_folder_is_named_before_confirming(tmp_path, monkeypatch):
    from src.safety import uninstall as u

    app, data, store = _checkout(tmp_path)
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "outside-data"))
    (tmp_path / "outside-data").mkdir()
    monkeypatch.setenv("OO_COLUMNAR_DIR", str(store))
    monkeypatch.setattr(u, "_launcher_paths", lambda: [])
    plan = u.plan_uninstall(app, remove_folder=True, wipe_data=True)
    if plan.get("wipe_store_dir") != str(store):
        pytest.skip("the columnar store is not configurable here")
    assert {"what": "store", "path": str(store), "wiped": True} in plan["kept_inside"]
    r = u.request_uninstall(src_dir=app, confirm=True, remove_folder=True, wipe_data=True, _spawn=lambda p, pid: None,
                            _arm_shutdown=lambda: None)
    assert any(x.get("i18n") == KEY_AFTER_WIPE for x in r["note_parts"]), r["note_parts"]


def test_the_two_further_sentences_are_in_the_preview_and_in_every_language():
    body = function_source(read_static("app-backup.js"), "_uninstallPreviewHtml")
    assert f'"{KEY_AFTER_WIPE}"' in body and f'"{KEY_APP_KEPT}"' in body and "p.app_folder_kept" in body
    for p in sorted((ROOT / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in (KEY_AFTER_WIPE, KEY_APP_KEPT):
            assert d.get(k) and "{path}" in d[k], (p.name, k)


def _old_pythons() -> list[str]:
    """Interpreters older than 3.11 on this machine (the system Python of macOS is 3.9, of Ubuntu 22.04 3.10)."""
    import glob
    import shutil

    found = [shutil.which(n) for n in ("python3.9", "python3.10")]
    found += glob.glob(os.path.expanduser("~/.local/share/uv/python/cpython-3.9*/bin/python3.9"))
    found += glob.glob(os.path.expanduser("~/.local/share/uv/python/cpython-3.10*/bin/python3.10"))
    return sorted({os.path.realpath(f) for f in found if f})


@posix_only
@pytest.mark.parametrize("python", _old_pythons() or [None])
def test_the_watcher_runs_to_its_log_on_an_older_system_python(tmp_path, python):
    """The coordinator's check on row 524: no watcher path dies before writing its audit log on 3.9 or 3.10, a secure wipe of a
    data folder and the removal around a kept store included."""
    if python is None:
        pytest.skip("no Python 3.9 or 3.10 here (the no-dir_fd behaviour is covered by the rmtree test above)")
    from src.safety.uninstall import _WATCHER_SRC

    app, data, store = _checkout(tmp_path)
    wiped = tmp_path / "wiped-data"
    (wiped / "keys").mkdir(parents=True)
    (wiped / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + os.urandom(8176))
    (wiped / "keys" / "custody_ed25519.pem").write_bytes(os.urandom(64))
    before = _digest(store)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir()
    plan = {"files": [], "venv": None, "audit_log": str(tmp_path / "audit.log"), "app_folder": str(app),
            "wipe_data_dir": str(wiped), "keep_dirs": _keep(wiped, store)}
    subprocess.run([python, "-I", watcher_file(_WATCHER_SRC), str(dead.pid)], input=(json.dumps(with_app_ident(plan)) + "\n").encode("ascii"), timeout=120, check=True,
                   env={"PATH": os.environ.get("PATH", ""), "HOME": str(home)})
    text = (tmp_path / "audit.log").read_text(encoding="utf-8")
    assert "uninstall watcher done" in text, text
    assert _digest(store) == before and not (app / "src").exists(), text
    assert not wiped.exists() or not (wiped / "keys" / "custody_ed25519.pem").exists(), text


# -- Row 525 (R868): os.path.isjunction is Python 3.12+; the watcher runs on the system Python ------------------------------

_NO_ISJUNCTION = """
import os.path as _op
if hasattr(_op, "isjunction"): del _op.isjunction   # the system Python of every Mac (3.9) and of Ubuntu 22.04 (3.10)
"""


def _secure_data(tmp_path: Path) -> tuple[Path, bytes]:
    from src.safety.data_scope import APP_KEY_NAMES

    data = tmp_path / "wiped-data"
    (data / "keys").mkdir(parents=True)
    (data / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + os.urandom(8176))
    key = os.urandom(64)
    (data / "keys" / sorted(APP_KEY_NAMES)[0]).write_bytes(key)
    return data, key


def _secure_plan(tmp_path: Path, data: Path) -> dict:
    from src.safety.uninstall import _keys_spec

    return {"app_folder": None, "wipe_data_dir": str(data), "keys_spec": _keys_spec()}


def _hold(data: Path) -> int:
    from src.safety.data_scope import APP_KEY_NAMES

    return os.open(data / "keys" / sorted(APP_KEY_NAMES)[0], os.O_RDONLY)


def _overwritten(fd: int, key: bytes) -> bool:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        return key not in os.read(fd, 1 << 16)
    finally:
        os.close(fd)


@posix_only
def test_without_isjunction_a_secure_wipe_overwrites_the_keys_and_never_calls_a_folder_a_link(tmp_path):
    data, key = _secure_data(tmp_path)
    held = _hold(data)
    text = _watch(tmp_path, _secure_plan(tmp_path, data), _NO_ISJUNCTION)
    assert _overwritten(held, key), text   # the key file's own bytes, read through a handle held across the wipe
    assert not data.exists(), text
    assert "is a link" not in text and "kept the data folder" not in text, text


@posix_only
def test_without_isjunction_a_full_uninstall_keeps_data_and_keys_byte_for_byte(tmp_path):
    app, data, store = _checkout(tmp_path)
    before = _digest(data)
    text = _watch(tmp_path, {"app_folder": str(app), "keep_dirs": _keep(data, store)}, _NO_ISJUNCTION)
    assert _digest(data) == before and not (app / "src").exists(), text


@posix_only
@pytest.mark.parametrize("python", _old_pythons() or [None])
def test_a_secure_wipe_on_an_older_system_python_overwrites_the_keys(tmp_path, python):
    if python is None:
        pytest.skip("no Python 3.9 or 3.10 here (the prelude test above covers a Python without isjunction)")
    from src.safety.uninstall import _WATCHER_SRC

    data, key = _secure_data(tmp_path)
    held = _hold(data)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir()
    plan = {"files": [], "venv": None, "audit_log": str(tmp_path / "audit.log"), **_secure_plan(tmp_path, data)}
    subprocess.run([python, "-I", watcher_file(_WATCHER_SRC), str(dead.pid)], input=(json.dumps(with_app_ident(plan)) + "\n").encode("ascii"), timeout=120, check=True,
                   env={"PATH": os.environ.get("PATH", ""), "HOME": str(home)})
    text = (tmp_path / "audit.log").read_text(encoding="utf-8")
    assert _overwritten(held, key) and not data.exists(), text
    assert "is a link" not in text and "uninstall watcher done" in text, text


def test_a_store_inside_a_data_folder_wiped_whole_is_never_named_as_kept(tmp_path, monkeypatch):
    """Security reads of row 524 (low): the data wipe removes such a store with its folder, so the preview never says it stays."""
    from src.safety import uninstall as u

    app, data, _store = _checkout(tmp_path)
    inner = data / "cache"   # an app folder name, so the data folder stays the app's own (not broad)
    inner.mkdir()
    monkeypatch.setenv("OO_DATA_DIR", str(data))
    monkeypatch.setenv("OO_COLUMNAR_DIR", str(inner))
    monkeypatch.setattr(u, "_launcher_paths", lambda: [])
    import src.safety.data_scope as ds

    monkeypatch.setattr(ds, "folder_scope", lambda p: {"broad": False, "reason": None})   # the app's own data folder
    plan = u.plan_uninstall(app, remove_folder=True, wipe_data=True)
    assert plan["wipe_store_dir"] == str(inner), plan
    assert not any(k["what"] == "store" for k in plan["kept_inside"]), plan["kept_inside"]
