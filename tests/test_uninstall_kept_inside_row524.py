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
    (app / "src" / "pkg" / "mod.py").write_text("x = 1\n")
    (app / "README.md").write_text("readme\n")
    data = app / "data"
    (data / "keys").mkdir(parents=True)
    (data / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + os.urandom(8176))
    (data / "keys" / "custody_ed25519.pem").write_bytes(os.urandom(64))
    (data / "annotations").mkdir()
    (data / "annotations" / "n.json").write_text('{"a": 1}')
    store = app / "var" / "columnar"
    store.mkdir(parents=True)
    (store / "analytics.duckdb").write_bytes(os.urandom(4096))
    (app / "var" / "cache.tmp").write_bytes(b"c" * 10)
    return app, data, store


def _digest(folder: Path) -> dict[str, str]:
    return {str(p.relative_to(folder)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.rglob("*")) if p.is_file()}


def _watch(tmp_path: Path, plan: dict) -> str:
    from src.safety.uninstall import _WATCHER_SRC

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    plan = {"files": [], "venv": None, "audit_log": str(tmp_path / "audit.log"), **plan}
    subprocess.run([sys.executable, "-c", _WATCHER_SRC, str(dead.pid), json.dumps(plan)], timeout=120, check=True,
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
    assert plan["kept_inside"] == [{"what": "data", "path": str(data)}]
    assert u.plan_uninstall(app, remove_folder=False)["kept_inside"] == []           # minimal: no app folder removed
    seen = {}
    r = u.request_uninstall(src_dir=app, confirm=True, remove_folder=True, _spawn=lambda p, pid: seen.update(p),
                            _arm_shutdown=lambda: None)
    assert any(x.get("i18n") == KEY_DATA and x["vars"]["path"] == str(data) for x in r["note_parts"]), r["note_parts"]


def test_the_spawned_watcher_is_handed_the_folders_to_keep(tmp_path, monkeypatch):
    from src.safety import uninstall as u

    app, data, store = _checkout(tmp_path)
    seen: dict = {}

    class _P:
        def __init__(self, argv, **kw):
            seen["argv"] = argv

    monkeypatch.setattr(u.subprocess, "Popen", _P)
    plan = {"launchers": [], "venv": None, "app_folder": str(app), "data_dir": str(data), "store_dir": str(store),
            "audit_log": str(tmp_path / "a.log")}
    u._default_spawn(plan, 1)
    payload = json.loads(seen["argv"][-1])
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
