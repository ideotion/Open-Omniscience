"""Row 1646: the secure uninstall overwrites free disk space LAST, once every file has gone, so it also covers a library or a columnar
store kept outside the data folder; and a watcher that is stopped part way leaves a log that says so. Only throwaway folders."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from src.safety import uninstall as U
from tests._app_install import mark_app_install, with_app_ident
from tests._watcher_script import watcher_file
from tests.test_uninstall_library_elsewhere_row1499 import _entry

# 300 kB above the reserve once in each pass, then none: never the real disk. What is still there at the first look goes to a file. Before the
# overwrite has started there is room and nothing is counted: where there is no fstatvfs (Windows) each file's own rewrite asks here too.
_DISK = """
import collections as _c, json as _j, os as _o, shutil as _sh
_U = _c.namedtuple("usage", "total used free")
_calls, _early = [0], [0]
def _started():
    try:
        with open(%(log)r, encoding="utf-8") as fh: return "the overwrite of free disk space starts now" in fh.read()
    except FileNotFoundError: return False
def _usage(p):
    if not _started():
        _early[0] += 1
        return _U(1 << 30, 0, 1 << 30 if _early[0] < 200 else 0)  # never without end, should the overwrite start before its line
    _calls[0] += 1
    if _calls[0] == 1:
        with open(%(seen)r, "w") as fh:
            _j.dump({"left": [x for x in %(look)r if _o.path.lexists(x)], "log": open(%(log)r, encoding="utf-8").read(), "at": [_o.stat(p).st_dev, _o.stat(p).st_ino]}, fh)
    if _calls[0] == 2 and %(stop)r == "killed": _o.kill(_o.getpid(), 9)
    if _calls[0] == 2 and %(stop)r == "error": raise RuntimeError("played")
    return _U(1 << 30, 0, (64 << 20) + (300000 if _calls[0] %% 2 else 0))
_sh.disk_usage = _usage
"""
_BY_PATH = "import os as _os\n_os.supports_fd = set()\n_os.__dict__.pop('fstatvfs', None)\n"  # as on Windows
_WALKS = [pytest.param("", id="handles"), pytest.param(_BY_PATH, id="by-path")]


def _run(top: Path, plan: dict, look: list[Path], prelude: str = "", stop: str = "") -> tuple[int, dict, str]:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home, log, seen = top / "home", top / "audit.log", top / "seen.json"
    home.mkdir(exist_ok=True)
    plan = with_app_ident({"files": [], "venv": None, "audit_log": str(log), "wipe_asked": True, "passes": 1, **plan})
    plan["base_idents"] = U._base_idents(plan)
    disk = _DISK % {"seen": str(seen), "look": [str(p) for p in look], "log": str(log), "stop": stop}
    r = subprocess.run([sys.executable, watcher_file(prelude + disk + U._WATCHER_SRC), str(dead.pid)], input=(json.dumps(plan) + "\n").encode("ascii"),
                       timeout=120, env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)}, capture_output=True)
    assert not list(top.rglob("scrub_*.bin")), "the overwrite's file goes however the watcher ends"
    return r.returncode, json.loads(seen.read_text(encoding="utf-8")) if seen.exists() else {}, log.read_text(encoding="utf-8")


def _run_plain(top: Path, plan: dict, prelude: str) -> tuple[int, dict, str]:
    """As ``_run`` with the prelude's own ``shutil.disk_usage`` in the place of the one above."""
    global _DISK
    kept, _DISK = _DISK, "# %(seen)s %(look)s %(log)s %(stop)s\n"
    try:
        return _run(top, plan, [], prelude)
    finally:
        _DISK = kept


def _ident(p: Path) -> list[int]:
    st = os.stat(p)
    return [st.st_dev, st.st_ino]


def _place(tmp_path: Path) -> tuple[Path, Path, Path, dict]:
    data, store, lib = tmp_path / "app" / "data", tmp_path / "store", tmp_path / "elsewhere" / "library.db"
    for d in (data / "keys", store, lib.parent):
        d.mkdir(parents=True)
    (data / "a.bin").write_bytes(b"A" * 100)
    (store / "analytics.duckdb").write_bytes(b"S" * 5000)
    lib.write_bytes(b"SQLite format 3\x00" + b"L" * 20000)
    return data, store, lib, {"wipe_data_dir": str(data), "wipe_store_dir": str(store), "library": _entry(lib)}


@pytest.mark.parametrize("prelude", _WALKS)
def test_the_overwrite_starts_once_every_file_has_gone(tmp_path, prelude):
    data, store, lib, plan = _place(tmp_path)
    app = tmp_path / "app"
    mark_app_install(app)
    code, seen, text = _run(tmp_path, {**plan, "app_folder": str(app)}, [data, store / "analytics.duckdb", lib, app], prelude)
    assert code == 0 and seen["left"] == [], text
    for said in ("wiped data", "columnar store", "erased the library file", "removed app folder", "starts now"):
        assert said in seen["log"], "written before the overwrite starts"
    assert "free disk space overwritten: 300000 bytes" in text and "drive or file system than" not in text, text
    assert text.rstrip().endswith("uninstall watcher done") and not list(tmp_path.rglob(".oo_scrub*")), text
    assert seen["at"] == _ident(tmp_path), "the data folder and the app folder are gone: the folder above them"


@pytest.mark.parametrize("prelude", _WALKS)
@pytest.mark.parametrize("stop", ["killed", "error"])
def test_an_interrupted_overwrite_leaves_a_log_that_says_so(tmp_path, prelude, stop):
    data, _store, lib, plan = _place(tmp_path)
    code, seen, text = _run(tmp_path, plan, [data, lib], prelude, stop)
    assert code != 0 and seen["left"] == [] and "erased the library file" in text, text
    assert "uninstall watcher done" not in text and "free disk space overwritten" not in text, text
    assert "it was interrupted: old copies of erased files may remain in the free space" in text, text
    if stop == "error":
        assert "free disk space was not overwritten, or only in part" in text and not list(tmp_path.rglob(".oo_scrub*")), text


def test_a_watcher_stopped_while_it_erases_has_said_what_that_means(tmp_path):
    data, _store, lib, plan = _place(tmp_path)
    size = lib.stat().st_size
    kill = ("import os as _o\n_real = _o.fsync\ndef _f(fd):\n    _real(fd)\n"
            f"    if _o.fstat(fd).st_size == {size}: _o.kill(_o.getpid(), 9)\n_o.fsync = _f\n")
    code, _seen, text = _run(tmp_path, plan, [], kill)
    assert code != 0 and lib.exists() and not data.exists(), text
    assert "what no line names as erased may still be there" in text and "wiped data" in text, text
    assert "erased the library file" not in text and "uninstall watcher done" not in text, text


@pytest.mark.parametrize("prelude", _WALKS)
def test_each_pass_and_a_kept_data_folder(tmp_path, prelude):
    data, _store, _lib, plan = _place(tmp_path)
    (data / "mine.txt").write_text("mine", encoding="utf-8")
    (data / "open_omniscience.db").write_bytes(b"S" * 8192)
    plan |= {"app_only": U._app_only({"broad": True, "reason": "home"}), "keys_spec": U._keys_spec()}
    _code, seen, text = _run(tmp_path, {**plan, "passes": 3}, [], prelude)
    assert (data / "mine.txt").read_text(encoding="utf-8") == "mine", text
    assert seen["at"] == _ident(data) and "free disk space overwritten: 900000 bytes" in text, text
    assert not list(tmp_path.rglob(".oo_scrub*")), text


def test_no_overwrite_when_the_data_folder_was_not_there_or_is_another(tmp_path):
    data, _store, _lib, plan = _place(tmp_path)
    data.rename(tmp_path / "aside")
    _code, seen, text = _run(tmp_path, plan, [])
    assert not seen and "free disk space was not overwritten: the data folder was not there" in text, text


def test_without_the_choice_nothing_is_said_of_the_free_space(tmp_path):
    _data, _store, _lib, plan = _place(tmp_path)
    _code, seen, text = _run(tmp_path, {**plan, "passes": None}, [])
    assert not seen and "free disk space" not in text and "free space" not in text, text


_FAILS = """
import errno as _e, os as _ow
_write, _n = _ow.write, [0]
def _w(fd, b):
    if len(b) == 300000 and _n[0] == 0: _n[0] += 1; return _write(fd, b[:100000])
    if _n[0] == 1 and len(b) == 200000: _n[0] += 1; raise OSError(_e.%s, "played")
    return _write(fd, b)
_ow.write = _w
import collections as _c2, shutil as _s2
_left = [300000]
_real_write = _ow.write
def _count(fd, b):
    d = _real_write(fd, b)
    if len(b) in (300000, 200000): _left[0] -= d
    return d
_ow.write = _count
_s2.disk_usage = lambda p: _c2.namedtuple("u", "total used free")(1 << 30, 0, (64 << 20) + _left[0])
"""


@pytest.mark.parametrize("error,whole", [("EIO", False), ("EFBIG", True), ("ENOSPC", True)])
def test_a_write_that_fails_is_said_and_a_file_that_is_full_is_followed_by_another(tmp_path, error, whole):
    _data, _store, _lib, plan = _place(tmp_path)
    prelude = _FAILS % error
    _code, _seen, text = _run_plain(tmp_path, plan, prelude)
    assert text.rstrip().endswith("uninstall watcher done"), text
    if whole:
        assert "free disk space overwritten: 300000 bytes" in text, text
    else:
        assert "overwritten only in part: 100000 bytes, then writing stopped on an error (OSError); 0 of 1 passes ended" in text, text
        assert "so the disk would not fill" not in text, text


def test_every_place_on_another_drive_is_named(tmp_path):
    shm = Path("/dev/shm")
    if not shm.is_dir() or os.stat(shm).st_dev == os.stat(tmp_path).st_dev:
        pytest.skip("no second file system here")
    with tempfile.TemporaryDirectory(prefix="oo-1646-", dir=shm) as other:
        _data, _store, _lib, plan = _place(tmp_path)
        store, lib = Path(other) / "store", Path(other) / "lib" / "library.db"
        store.mkdir()
        lib.parent.mkdir()
        (store / "analytics.duckdb").write_bytes(b"S" * 5000)
        lib.write_bytes(b"SQLite format 3\x00" + b"L" * 5000)
        _code, _seen, text = _run(tmp_path, {**plan, "wipe_store_dir": str(store), "library": _entry(lib)}, [])
        assert not lib.exists() and not (store / "analytics.duckdb").exists(), text
    for what in ("columnar store", "library file"):
        assert f"the {what} was on another drive or file system than the data folder" in text, text


def test_the_steps_after_the_library_are_logged_as_they_end(tmp_path):
    _data, _store, _lib, plan = _place(tmp_path)
    venv = tmp_path / "app2" / ".venv"
    venv.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /x\n", encoding="utf-8")
    code, _seen, text = _run(tmp_path, {**plan, "venv": str(venv)}, [], stop="killed")
    assert code != 0 and "venv" in text.split("every other step has ended")[0], text
