"""Row 1391 (R1186): a data folder set without a full path (``OO_DATA_DIR=mydata``) is the same folder for the app and for the
uninstall's watcher, and an erase that found no data folder says so.

The app used the relative name as written; the watcher works from the home folder, so it found nothing there, overwrote nothing and
wrote no line about it, after the page had said the data would be overwritten.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src import paths
from src.safety import uninstall as U
from tests._app_install import mark_app_install
from tests._watcher_script import watcher_file

ROOT = Path(__file__).resolve().parents[1]
FILES = ("open_omniscience.db", "custody_log.db", "keys/custody_ed25519.pem")
NOT_THERE = "was not there when the erase ran: nothing in it was overwritten or removed; THE ERASE MAY BE INCOMPLETE"

# Runs the real uninstall with the real detached watcher, on throwaway folders only: it stops before anything is planned to go
# unless every resolved path is inside the test's own folder.
_CHILD = """
import json, os, sys
from pathlib import Path
from src.safety import uninstall as U
top, app, store = Path(sys.argv[1]).resolve(), Path(sys.argv[2]), sys.argv[3]
plan = U.plan_uninstall(app, remove_folder=sys.argv[4] == "folder", wipe_data=True)
targets = [plan["src_dir"], plan["data_dir"], plan["audit_log"], str(Path.home())] + ([plan["wipe_store_dir"]] if store else [])
bad = [t for t in targets if not (t and os.path.isabs(t) and Path(t).resolve().is_relative_to(top))]
if bad or plan["launchers"]:
    sys.exit("refused: not a throwaway folder: %r %r" % (bad, plan["launchers"]))
res = U.request_uninstall(confirm=True, src_dir=app, remove_folder=sys.argv[4] == "folder", wipe_data=True, _arm_shutdown=lambda: None)
print("RESULT " + json.dumps({"data_kept": res["data_kept"], "wipe": res["wipe_data_dir"], "store": res["wipe_store_dir"]}))
"""


def _fill(data: Path) -> Path:
    for name in FILES:
        (data / name).parent.mkdir(parents=True, exist_ok=True)
        (data / name).write_bytes(b"the user's words " * 300)
    return data


def _uninstall(top: Path, app: Path, start: Path, *, store: str = "", folder: bool = False) -> tuple[dict, str]:
    home = top / "home"
    home.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OO_", "XDG_", "DATABASE_"))}
    env |= {"HOME": str(home), "USERPROFILE": str(home), "PYTHONPATH": str(ROOT), "OO_DATA_DIR": "mydata", "OO_AUDIT_DIR": str(top / "audit"),
            "OO_AUDIT_EARLIER_DIR": str(top / "audit-earlier"),
            "DATABASE_URL": f"sqlite:///{start / 'mydata' / 'open_omniscience.db'}"}
    if store:
        env["OO_COLUMNAR_DIR"] = store
    got = subprocess.run([sys.executable, "-c", _CHILD, str(top), str(app), store, "folder" if folder else "data"], cwd=start, env=env,
                         capture_output=True, text=True, timeout=120)
    assert got.returncode == 0, got.stderr[-2000:]
    log = home / ".open-omniscience-uninstall.log"
    end = time.monotonic() + 90
    while time.monotonic() < end and "uninstall watcher done" not in (log.read_text(encoding="utf-8") if log.exists() else ""):
        time.sleep(0.2)
    text = log.read_text(encoding="utf-8")
    assert "uninstall watcher done" in text, text
    return json.loads(got.stdout.split("RESULT ", 1)[1]), text


@pytest.mark.skipif(os.name != "posix", reason="the detached watcher is stopped with a Windows test runner's job")
@pytest.mark.parametrize("decoy", [False, True])
def test_a_relative_data_folder_is_wiped_by_the_uninstall(tmp_path, decoy):
    """MUTATION TARGET: the folder handed on as written; with ``decoy`` the home folder holds another folder of that name."""
    top = Path(os.path.realpath(tmp_path))
    app, start = mark_app_install(top / "app"), top / "start"
    data = _fill(start / "mydata")
    other = _fill(top / "home" / "mydata") if decoy else None
    store = start / "columns"
    store.mkdir()
    (store / "analytics.duckdb").write_bytes(b"x" * 9000)
    res, text = _uninstall(top, app, start, store="columns")
    assert res == {"data_kept": False, "wipe": str(data), "store": str(store)}
    assert not any((data / n).exists() for n in FILES), text
    assert not (store / "analytics.duckdb").exists(), text
    assert "wiped data" in text and "INCOMPLETE" not in text, text
    if other is not None:
        assert all((other / n).read_bytes() == b"the user's words " * 300 for n in FILES), "the home folder's own is not the app's"


@pytest.mark.skipif(os.name != "posix", reason="the detached watcher is stopped with a Windows test runner's job")
def test_a_relative_data_folder_inside_the_app_folder_is_wiped_too(tmp_path):
    """``scripts/launch.sh`` starts the app in its own folder, so the data folder is inside the one a full uninstall removes."""
    top = Path(os.path.realpath(tmp_path))
    app = mark_app_install(top / "app")
    data = _fill(app / "mydata")
    _res, text = _uninstall(top, app, app, folder=True)
    assert not any((data / n).exists() for n in FILES), text
    assert "wiped data" in text and "INCOMPLETE" not in text, text


def _watch(tmp_path: Path, plan: dict) -> str:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    plan = {"files": [], "venv": None, "audit_log": str(tmp_path / "audit.log"), **plan}
    subprocess.run([sys.executable, watcher_file(U._WATCHER_SRC), str(dead.pid)], input=(json.dumps(plan) + "\n").encode("ascii"),
                   timeout=120, check=True, env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)})
    return (tmp_path / "audit.log").read_text(encoding="utf-8")


def test_a_folder_that_is_not_there_is_never_passed_over_in_silence(tmp_path):
    text = _watch(tmp_path, {"wipe_data_dir": str(tmp_path / "gone"), "wipe_store_dir": str(tmp_path / "gone store")})
    assert [line for line in text.splitlines() if "data folder" in line and NOT_THERE in line], text
    assert [line for line in text.splitlines() if "columnar store" in line and NOT_THERE in line], text


def test_a_store_that_went_with_the_data_folder_is_not_called_missing(tmp_path):
    data = _fill(tmp_path / "data")
    (data / "columns").mkdir()
    (data / "columns" / "analytics.duckdb").write_bytes(b"x" * 9000)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "wipe_store_dir": str(data / "columns")})
    assert not data.exists() and "was not there" not in text, text


@pytest.mark.parametrize("key", ["wipe_data_dir", "wipe_store_dir"])
def test_a_folder_with_no_full_path_starts_no_watcher(monkeypatch, key):
    monkeypatch.setattr(U.subprocess, "Popen", lambda *a, **k: pytest.fail("a watcher was started"))
    with pytest.raises(RuntimeError, match="no full path"):
        U._default_spawn({"launchers": [], "venv": None, key: "mydata"}, os.getpid())


def test_every_reader_of_the_setting_gets_the_same_full_path(tmp_path, monkeypatch):
    from src.analytics.columnar import _store_dir
    from src.safety.crypto_erase import _resolve

    monkeypatch.setattr(paths, "_START_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OO_DATA_DIR", "mydata")
    monkeypatch.setenv("OO_COLUMNAR_DIR", "columns")
    assert paths.data_dir() == paths.data_dir_path() == tmp_path / "mydata"
    assert _store_dir() == _resolve(None)["store_dir"] == tmp_path / "columns"
    assert _resolve(None)["base"] == tmp_path / "mydata"
    assert paths.data_dir_as_set() == Path("mydata"), "what the uninstall scripts read: they run in another folder"
    monkeypatch.delenv("OO_DATA_DIR")
    monkeypatch.setattr(paths, "_is_source_checkout", lambda: False)
    monkeypatch.setenv("XDG_DATA_HOME", "share")
    assert paths.data_dir_path() == tmp_path / "share" / paths.APP_DIRNAME


@pytest.mark.skipif(os.name != "posix", reason="how POSIX reads .. after a link")
def test_the_full_path_is_joined_never_shortened(monkeypatch):
    monkeypatch.setattr(paths, "_START_DIR", "/start")
    assert os.fspath(paths.from_start(Path("link/../mydata"))) == "/start/link/../mydata"
    assert paths.from_start(Path("/data")) == Path("/data")
    monkeypatch.setattr(paths, "_START_DIR", None)
    assert paths.from_start(Path("mydata")) == Path("mydata"), "the folder the app started in is gone: refused at the uninstall"
