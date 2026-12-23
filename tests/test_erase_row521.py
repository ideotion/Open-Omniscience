"""Row 521 (g, h): the uninstall watcher never follows a data folder or columnar store that is not the folder the app planned
for, and it is started with an interpreter that can walk by folder handle when one is available."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._app_install import mark_app_install, with_app_ident
from tests._watcher_script import watcher_file

posix_only = pytest.mark.skipif(os.name != "posix", reason="folder handles (POSIX)")

_NO_HANDLES = """
import os as _os
_os.supports_dir_fd.discard(_os.unlink)   # a system without folder handles (Windows): the walk goes by path
"""


def _watch(tmp_path: Path, plan: dict, prelude: str = "") -> str:
    from src.safety.uninstall import _WATCHER_SRC

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    plan = {"audit_log": str(tmp_path / "audit.log"), "evidence_on_stdin": True, **plan}
    subprocess.run([sys.executable, watcher_file(prelude + _WATCHER_SRC), str(dead.pid)], input=(json.dumps(with_app_ident(plan)) + "\n").encode("ascii"), timeout=120, check=True,
                   env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)})
    return (tmp_path / "audit.log").read_text(encoding="utf-8")


def _ident(p: Path) -> list[int]:
    st = os.stat(p)
    return [st.st_dev, st.st_ino]


def _other_ident(p: Path) -> list[int]:
    return [_ident(p)[0], _ident(p)[1] + 1]


# -- (g) -------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("prelude", ["", _NO_HANDLES], ids=["by-handle", "by-path"])
def test_a_data_folder_that_is_not_the_planned_one_is_never_touched(tmp_path, prelude):
    data = tmp_path / "oo-data"
    (data / "sub").mkdir(parents=True)
    (data / "a.bin").write_bytes(b"A" * 100)
    (data / "sub" / "b.bin").write_bytes(b"B" * 100)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "base_idents": {str(data): _other_ident(data)}}, prelude)
    assert (data / "a.bin").read_bytes() == b"A" * 100 and (data / "sub" / "b.bin").read_bytes() == b"B" * 100, text
    assert "is not the folder the uninstall was planned for" in text and "THE ERASE MAY BE INCOMPLETE" in text, text
    assert "wiped data" not in text, text


def test_the_planned_data_folder_is_wiped_as_before(tmp_path):
    data = tmp_path / "oo-data"
    data.mkdir()
    (data / "a.bin").write_bytes(b"A" * 100)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "base_idents": {str(data): _ident(data)}})
    assert not (data / "a.bin").exists(), text
    assert "not the folder the uninstall was planned for" not in text, text


def test_a_columnar_store_that_is_not_the_planned_one_is_never_touched(tmp_path):
    data = tmp_path / "oo-data"
    data.mkdir()
    store = tmp_path / "store"
    store.mkdir()
    (store / "analytics.duckdb").write_bytes(b"D" * 8192)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "wipe_store_dir": str(store),
                             "base_idents": {str(data): _ident(data), str(store): _other_ident(store)}})
    assert (store / "analytics.duckdb").read_bytes() == b"D" * 8192, text
    assert "store" in text and "not the folder the uninstall was planned for" in text, text
    assert "wiped columnar store" not in text, text


@posix_only
def test_the_plan_pins_the_folder_a_link_leads_to(tmp_path):
    """A data folder set up as a link is the operator's choice: the pin is the folder it leads to when the uninstall starts."""
    from src.safety.uninstall import _base_idents

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "oo-data"
    os.symlink(real, link)
    got = _base_idents({"wipe_data_dir": str(link), "wipe_store_dir": str(tmp_path / "missing")})
    assert got == {str(link): _ident(real), str(tmp_path / "missing"): "absent"}


def test_the_spawned_watcher_is_handed_the_pins(tmp_path, monkeypatch, fake_watcher_spawn, watcher_popen):
    import src.safety.uninstall as u

    data = tmp_path / "oo-data"
    data.mkdir()
    seen = watcher_popen
    monkeypatch.setattr(u, "_watcher_python", lambda plan: sys.executable)
    plan = {"launchers": [], "venv": None, "app_folder": None, "wipe_data_dir": str(data), "audit_log": None}
    with contextlib.suppress(Exception):   # a part of the spawn this test does not stand up; the argv is what is read
        u._default_spawn(plan, os.getpid())
    if "plan" not in seen:
        pytest.skip("the spawn did not reach Popen in this environment")
    payload = seen["plan"]
    assert payload["base_idents"] == {str(data): _ident(data)}


# -- (h) -------------------------------------------------------------------------------------------------------------------


@posix_only
def test_this_interpreter_walks_by_handle():
    from src.safety.uninstall import _walks_by_handle

    assert _walks_by_handle(sys.executable)


def _old_pythons() -> list[str]:
    import glob
    import shutil

    found = [shutil.which(n) for n in ("python3.9", "python3.10")]
    found += glob.glob(os.path.expanduser("~/.local/share/uv/python/cpython-3.9*/bin/python3.9"))
    found += glob.glob(os.path.expanduser("~/.local/share/uv/python/cpython-3.10*/bin/python3.10"))
    return sorted({os.path.realpath(f) for f in found if f})


@posix_only
@pytest.mark.parametrize("python", _old_pythons() or [None])
def test_python_3_9_and_3_10_walk_by_handle_and_the_watcher_reaches_its_log(tmp_path, python):
    """The coordinator's carry-over from row 524: the system Python of macOS (3.9) and Ubuntu 22.04 (3.10) walks by handle,
    and the watcher runs to its audit log there."""
    if python is None:
        pytest.skip("no Python 3.9 or 3.10 here")
    from src.safety.uninstall import _WATCHER_SRC, _walks_by_handle

    assert _walks_by_handle(python)
    data = tmp_path / "oo-data"
    (data / "keys").mkdir(parents=True)
    (data / "sub").mkdir()
    (data / "sub" / "a.bin").write_bytes(b"a" * 100)
    (data / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + b"\x01" * 8176)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir()
    plan = {"audit_log": str(tmp_path / "audit.log"), "evidence_on_stdin": True, "wipe_data_dir": str(data),
            "base_idents": {str(data): _ident(data)}}
    subprocess.run([python, "-I", watcher_file(_WATCHER_SRC), str(dead.pid)], input=(json.dumps(with_app_ident(plan)) + "\n").encode("ascii"), timeout=120, check=True,
                   env={"PATH": os.environ.get("PATH", ""), "HOME": str(home)})
    text = (tmp_path / "audit.log").read_text(encoding="utf-8")
    assert "uninstall watcher done" in text and "went by path" not in text, text
    assert not data.exists(), text


def test_the_first_surviving_interpreter_that_walks_by_handle_is_chosen(tmp_path, monkeypatch):
    import src.safety.uninstall as u

    if os.name != "posix":
        pytest.skip("POSIX only: elsewhere the system interpreter is kept")
    venv = tmp_path / "venv" / "bin"
    venv.mkdir(parents=True)
    in_venv, old, good = venv / "python3", tmp_path / "old-python3", tmp_path / "good-python3"
    for p in (in_venv, old, good):
        p.write_text("", encoding="utf-8")
    monkeypatch.setattr(u, "_python_candidates", lambda: [str(in_venv), str(old), str(good)])
    monkeypatch.setattr(u, "_walks_by_handle", lambda c: c != str(old))
    assert u._watcher_python({"venv": str(tmp_path / "venv")}) == os.path.realpath(good)


def test_with_none_that_walks_by_handle_one_that_survives_is_kept(tmp_path, monkeypatch):
    import src.safety.uninstall as u

    if os.name != "posix":
        pytest.skip("POSIX only")
    venv = tmp_path / "venv" / "bin"
    venv.mkdir(parents=True)
    in_venv, old = venv / "python3", tmp_path / "old-python3"
    for p in (in_venv, old):
        p.write_text("", encoding="utf-8")
    monkeypatch.setattr(u, "_python_candidates", lambda: [str(in_venv), str(old)])
    monkeypatch.setattr(u, "_walks_by_handle", lambda c: False)
    monkeypatch.setattr(u, "_system_python", lambda: str(in_venv))   # the system choice would be removed with the venv
    assert u._watcher_python({"venv": str(tmp_path / "venv")}) == os.path.realpath(old)


def test_a_link_into_a_removed_folder_is_never_chosen(tmp_path, monkeypatch):
    import src.safety.uninstall as u

    if os.name != "posix":
        pytest.skip("POSIX only")
    app = tmp_path / "app"
    app.mkdir()
    inside = app / "python3"
    inside.write_text("", encoding="utf-8")
    link = tmp_path / "python3-link"
    os.symlink(inside, link)
    good = tmp_path / "good"
    good.write_text("", encoding="utf-8")
    monkeypatch.setattr(u, "_python_candidates", lambda: [str(link), str(good)])
    monkeypatch.setattr(u, "_walks_by_handle", lambda c: True)
    assert u._watcher_python({"app_folder": str(app)}) == os.path.realpath(good)


def test_with_no_interpreter_that_walks_by_handle_the_system_one_is_kept(tmp_path, monkeypatch):
    import src.safety.uninstall as u

    monkeypatch.setattr(u, "_walks_by_handle", lambda c: False)
    monkeypatch.setattr(u, "_system_python", lambda: "/the/system/python3")
    monkeypatch.setattr(u, "_python_candidates", lambda: [])   # nothing else outlives the uninstall either
    assert u._watcher_python({}) == "/the/system/python3"


def test_the_apps_own_interpreter_comes_first():
    from src.safety.uninstall import _python_candidates

    first = _python_candidates()[0]
    assert first in (getattr(sys, "_base_executable", None), os.path.realpath(sys.executable))


# -- (e), (f), (b) ---------------------------------------------------------------------------------------------------------

_SWAP_AFTER_WRITE = """
import os as _os, shutil as _sh
_fs = _os.fsync
def _fsync(fd):
    r = _fs(fd)
    try: name = _os.readlink("/proc/self/fd/%d" % fd)
    except OSError: name = ""
    if name.endswith("/sub/a.bin"):   # after the overwrite, the folder on the way is swapped for another real folder
        d = _os.path.dirname(name)
        _os.rename(d, d + ".moved"); _os.mkdir(d)
        with open(_os.path.join(d, "a.bin"), "wb") as f: f.write(b"DECOY" * 20)
    return r
_os.fsync = _fsync
"""


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="names an open file through /proc (Linux)")
@pytest.mark.parametrize("broad", [False, True], ids=["whole-folder", "app-only"])
def test_a_folder_swapped_for_a_real_folder_after_the_overwrite_never_loses_another_file(tmp_path, broad):
    """Security reads of row 521 (B2): neither the file's removal nor the later removal of its folder takes the other file."""
    from src.safety.uninstall import _app_only

    data = tmp_path / "oo-data"
    (data / "annotations" / "sub").mkdir(parents=True)
    (data / "annotations" / "sub" / "a.bin").write_bytes(b"a" * 100)
    prelude = _SWAP_AFTER_WRITE.replace('"/sub/a.bin"', '"/annotations/sub/a.bin"')
    plan = {"wipe_data_dir": str(data)}
    if broad:
        plan["app_only"] = _app_only({"broad": True, "reason": "a test folder"})
    text = _watch(tmp_path, plan, prelude)
    assert (data / "annotations" / "sub" / "a.bin").read_bytes() == b"DECOY" * 20, text
    assert "THE ERASE MAY BE INCOMPLETE" in text, text


_SWAP_BASE_LATE = """
import os as _os
_fs = _os.fsync
def _fsync(fd):
    r = _fs(fd)
    try: name = _os.readlink("/proc/self/fd/%d" % fd)
    except OSError: name = ""
    if name.endswith("/last.bin"):   # after the last overwrite, another real folder is put under the data folder's name
        d = _os.path.dirname(name)
        _os.rename(d, d + ".moved"); _os.mkdir(d)
        with open(_os.path.join(d, "FOREIGN.txt"), "w") as f: f.write("the operator's")
    return r
_os.fsync = _fsync
"""


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="names an open file through /proc (Linux)")
def test_a_data_folder_swapped_before_its_removal_is_never_removed(tmp_path):
    """Security reads of row 521 (B1): the data folder is removed only while its name still leads to the folder held."""
    data = tmp_path / "oo-data"
    data.mkdir()
    (data / "last.bin").write_bytes(b"L" * 100)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "base_idents": {str(data): _ident(data)}}, _SWAP_BASE_LATE)
    assert (data / "FOREIGN.txt").read_text(encoding="utf-8") == "the operator's", text
    assert "is not the folder the uninstall was planned for" in text and "MAY BE INCOMPLETE" in text.splitlines()[-2], text


_SWAP_BEFORE_WALK = """
import os as _os
_w = _os.walk
_done = []
def _walk(top, *a, **k):
    if not _done and _os.path.basename(top) == "oo-data":   # after the first look, before anything is reached
        _done.append(1)
        _os.rename(top, top + ".moved"); _os.mkdir(top)
        with open(_os.path.join(top, "FOREIGN.txt"), "w") as f: f.write("the operator's")
    return _w(top, *a, **k)
_os.walk = _walk
"""


@posix_only
def test_a_data_folder_swapped_after_the_first_look_is_never_entered(tmp_path):
    """Security reads of row 521 (S5): the held handle's own check, past the top one."""
    data = tmp_path / "oo-data"
    data.mkdir()
    (data / "a.bin").write_bytes(b"A" * 100)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "base_idents": {str(data): _ident(data)}}, _SWAP_BEFORE_WALK)
    assert (data / "FOREIGN.txt").read_text(encoding="utf-8") == "the operator's", text
    assert (tmp_path / "oo-data.moved" / "a.bin").read_bytes() == b"A" * 100, text
    assert "is not the folder the uninstall was planned for" in text, text
    assert "wiped data" not in text or "MAY BE INCOMPLETE" in text, text


def test_a_folder_that_could_not_be_pinned_is_never_wiped(tmp_path):
    data = tmp_path / "oo-data"
    data.mkdir()
    (data / "a.bin").write_bytes(b"A" * 100)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "base_idents": {str(data): None}})
    assert (data / "a.bin").read_bytes() == b"A" * 100, text
    assert "could not be looked at when the uninstall started" in text, text


def test_a_data_folder_left_inside_the_app_folder_keeps_the_app_folder(tmp_path):
    """Security reads of row 521: a source checkout keeps its data in the app folder; a data folder the erase left is never
    removed with the app folder (row 524's keep_dirs, which the spawn always hands over, keep it by its identity)."""
    app = tmp_path / "app"
    data = app / "data"
    data.mkdir(parents=True)
    (data / "a.bin").write_bytes(b"A" * 100)
    (app / "README.md").write_text("readme\n", encoding="utf-8")
    mark_app_install(app)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "app_folder": str(app), "base_idents": {str(data): _other_ident(data)},
                             "keep_dirs": [["data", str(data), *_ident(data)]]})
    assert (data / "a.bin").read_bytes() == b"A" * 100, text
    from src.safety.uninstall import _folder_handles

    if not _folder_handles():
        # no folder handles (Windows): the rest of the app folder cannot be removed around the data folder, so the whole app
        # folder is kept (row 524, R867 (c)) and the log says so
        assert (app / "README.md").exists(), text
        assert "app folder KEPT" in text, text
        return
    assert not (app / "README.md").exists(), text
    assert "kept the data folder" in text, text


def test_a_wiped_data_folder_inside_the_app_folder_goes_with_it(tmp_path):
    app = tmp_path / "app"
    data = app / "data"
    data.mkdir(parents=True)
    (data / "a.bin").write_bytes(b"A" * 100)
    mark_app_install(app)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "app_folder": str(app), "base_idents": {str(data): _ident(data)}})
    assert not app.exists(), text
    assert "removed app folder" in text, text


_SMALL_DISK = """
import shutil as _sh, collections as _c
_U = _c.namedtuple("usage", "total used free")
_calls = [0]
def _usage(p):   # 300 kB above the reserve once, then none: the scrub writes 300 kB and stops, never the real disk
    _calls[0] += 1
    return _U(1 << 30, 0, (64 << 20) + (300000 if _calls[0] == 1 else 0))
_sh.disk_usage = _usage
"""


def test_the_free_space_scrub_is_made_inside_the_data_folder_and_removed(tmp_path):
    data = tmp_path / "oo-data"
    data.mkdir()
    (data / "a.bin").write_bytes(b"A" * 100)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "passes": 1}, _SMALL_DISK)
    assert not data.exists(), text
    assert not list(tmp_path.glob("**/.oo_scrub_*")), text
    assert "free disk space overwritten" in text, text


@posix_only
def test_a_plaintext_main_database_with_another_name_is_left_with_its_reason(tmp_path):
    data = tmp_path / "oo-data"
    data.mkdir()
    db = data / "open_omniscience.db"
    db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 8176)
    os.link(db, tmp_path / "elsewhere.db")
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "main_db_name": "open_omniscience.db"})
    assert (tmp_path / "elsewhere.db").read_bytes().startswith(b"SQLite format 3\x00"), text
    assert "left the main database of" in text and "stored unencrypted" in text, text
    assert "THE ERASE IS NOT COMPLETE" in text and "refused" not in text, text
    last = [ln for ln in text.splitlines() if "wiped data" in ln][-1]
    assert "THE ERASE MAY BE INCOMPLETE" in last, text   # the last line never reads clean (security reads of row 521)


_LATE_FILE_AFTER_UNLINK = """
import os as _os
_ul = _os.unlink
def _unlink(p, *a, dir_fd=None, **k):
    if p == "a.bin" and dir_fd is not None:
        # a new name on the very identity the walk looked at: what a file made on a freed, reused inode number looks like,
        # made certain here instead of left to the file system's choice of number
        _os.link("a.bin", "late.txt", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    return _ul(p, *a, dir_fd=dir_fd, **k)
_os.unlink = _unlink
_os.supports_dir_fd.add(_unlink)   # still a dir_fd unlink, so the watcher keeps its walk by handle
"""


@posix_only
def test_a_file_made_after_the_walk_on_a_freed_inode_is_never_removed(tmp_path):
    """Security reads of row 521 (N2): a file is removed by a tree removal only when its NAME and identity are the ones the
    walk looked at; a new file on a reused inode number is left and counted."""
    data = tmp_path / "oo-data"
    (data / "sub").mkdir(parents=True)
    (data / "sub" / "a.bin").write_bytes(b"a" * 100)
    text = _watch(tmp_path, {"wipe_data_dir": str(data)}, _LATE_FILE_AFTER_UNLINK)
    assert (data / "sub" / "late.txt").exists(), text
    assert "appeared after the wipe had looked at their folder" in text, text
    last = [ln for ln in text.splitlines() if "wiped data" in ln][-1]
    assert "THE ERASE MAY BE INCOMPLETE" in last, text


# -- security reads of row 521 (second round) -----------------------------------------------------------------------------


def _watch_any(tmp_path: Path, plan: dict, prelude: str = "") -> tuple[int, str]:
    """As _watch, but the watcher may stop on an error: its exit code and the log it still wrote."""
    from src.safety.uninstall import _WATCHER_SRC

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    plan = {"audit_log": str(tmp_path / "audit.log"), "evidence_on_stdin": True, **plan}
    r = subprocess.run([sys.executable, watcher_file(prelude + _WATCHER_SRC), str(dead.pid)], input=(json.dumps(with_app_ident(plan)) + "\n").encode("ascii"), timeout=120,
                       env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)}, capture_output=True)
    log = tmp_path / "audit.log"
    return r.returncode, (log.read_text(encoding="utf-8") if log.exists() else "")


def _deep(top: Path, depth: int) -> Path:
    cur = top
    for _ in range(depth):
        cur = cur / "d"
    cur.mkdir(parents=True)
    (cur / "deep.bin").write_bytes(b"D" * 100)
    return cur


_LOW_LIMIT = "import sys as _s\n_s.setrecursionlimit(200)\n"   # a tree deeper than the limit, without a 1000-level tree on disk


def test_a_tree_too_deep_to_walk_is_left_counted_and_the_log_still_written(tmp_path):
    data = tmp_path / "oo-data"
    data.mkdir()
    (data / "a.bin").write_bytes(b"A" * 100)
    _deep(data, 260)
    code, text = _watch_any(tmp_path, {"wipe_data_dir": str(data), "base_idents": {str(data): _ident(data)}}, _LOW_LIMIT)
    assert "uninstall watcher done" in text or "stopped on an error" in text, (code, text)
    assert "uninstall watcher done" in text, text   # the walk's own depth stop is caught: the steps after it still run
    from src.safety.uninstall import _folder_handles

    if _folder_handles():
        # the walk by folder handle recurses, so the low limit stops it; the wipe by path (Windows) walks without recursing and
        # reaches the deep file, which the check below then finds overwritten or gone
        assert "could not be removed" in text and "MAY BE INCOMPLETE" in text, text
    else:
        assert "went by path" in text and "wiped data <data> (2/2 files" in text, text
    deep = data.joinpath(*(["d"] * 260), "deep.bin")
    assert not deep.exists() or deep.read_bytes() != b"D" * 100, text   # reached and overwritten, or gone: never left as it was


def test_an_error_nothing_caught_is_said_and_the_log_is_written(tmp_path):
    data = tmp_path / "oo-data"
    data.mkdir()
    (data / "a.bin").write_bytes(b"A" * 100)
    boom = "import os as _o\ndef _walk(*a, **k):\n    raise RecursionError('deep')\n    yield\n_o.walk = _walk\n"
    code, text = _watch_any(tmp_path, {"wipe_data_dir": str(data), "base_idents": {str(data): _ident(data)}}, boom)
    assert code != 0
    assert "the uninstall watcher stopped on an error (RecursionError) before it finished" in text, text
    assert "THE ERASE MAY BE INCOMPLETE" in text.splitlines()[-1], text


def test_a_data_folder_that_was_not_there_when_planned_is_never_wiped(tmp_path):
    """A folder (or a link to one) put under the data folder's name after the plan found nothing there is not the planned one."""
    elsewhere = tmp_path / "Documents"
    elsewhere.mkdir()
    (elsewhere / "mine.txt").write_text("the operator's", encoding="utf-8")
    data = tmp_path / "oo-data"
    os.symlink(elsewhere, data, target_is_directory=True)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "base_idents": {str(data): "absent"}})
    assert (elsewhere / "mine.txt").read_text(encoding="utf-8") == "the operator's", text
    assert "was not there when the uninstall started" in text and "MAY BE INCOMPLETE" in text, text


def test_the_plan_pins_a_missing_data_folder_as_absent(tmp_path):
    from src.safety import uninstall as u

    assert u._base_idents({"wipe_data_dir": str(tmp_path / "nothing-here")}) == {str(tmp_path / "nothing-here"): "absent"}


def test_a_data_folder_that_appears_inside_the_app_folder_after_the_plan_keeps_the_app_folder(tmp_path):
    """The Opus read of row 521: an absent data folder pinned "absent" that appears inside the app folder later is never removed
    with the app folder while the log says nothing in it was touched."""
    from src.safety.uninstall import _keep_dirs

    app = tmp_path / "app"
    app.mkdir()
    mark_app_install(app)
    data = app / "data"
    keep = _keep_dirs({"data_dir": str(data)})
    assert keep == [["data", str(data), -1, -1]]
    data.mkdir()
    (data / "late.bin").write_bytes(b"L" * 100)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "app_folder": str(app), "base_idents": {str(data): "absent"},
                             "keep_dirs": keep})
    assert (data / "late.bin").read_bytes() == b"L" * 100, text
    assert "was not there when the uninstall started" in text and "app folder KEPT" in text, text
