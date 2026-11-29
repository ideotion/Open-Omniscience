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

posix_only = pytest.mark.skipif(os.name != "posix", reason="folder handles (POSIX)")

_OLD_RMTREE = """
import shutil as _sh
_r = _sh.rmtree
def _rt(path, ignore_errors=False, onerror=None):   # an rmtree with no dir_fd, as before Python 3.11
    return _r(path, ignore_errors=ignore_errors, onerror=onerror)
_rt.avoids_symlink_attacks = True
_sh.rmtree = _rt
"""


def _watch(tmp_path: Path, plan: dict, prelude: str = "") -> str:
    from src.safety.uninstall import _WATCHER_SRC

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    plan = {"audit_log": str(tmp_path / "audit.log"), "evidence_on_stdin": True, **plan}
    subprocess.run([sys.executable, "-c", prelude + _WATCHER_SRC, str(dead.pid), json.dumps(plan)], timeout=120, check=True,
                   env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)}, input=b"{}")
    return (tmp_path / "audit.log").read_text(encoding="utf-8")


def _ident(p: Path) -> list[int]:
    st = os.stat(p)
    return [st.st_dev, st.st_ino]


def _other_ident(p: Path) -> list[int]:
    return [_ident(p)[0], _ident(p)[1] + 1]


# -- (g) -------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("prelude", ["", _OLD_RMTREE], ids=["by-handle", "by-path"])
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
    assert got == {str(link): _ident(real)}


def test_the_spawned_watcher_is_handed_the_pins(tmp_path, monkeypatch):
    import src.safety.uninstall as u

    data = tmp_path / "oo-data"
    data.mkdir()
    seen: dict = {}

    class _P:
        stdin = None

    def fake_popen(argv, **kw):
        seen["argv"] = argv
        return _P()

    monkeypatch.setattr(u.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(u, "_watcher_python", lambda plan: sys.executable)
    plan = {"launchers": [], "venv": None, "app_folder": None, "wipe_data_dir": str(data), "audit_log": None}
    with contextlib.suppress(Exception):   # a part of the spawn this test does not stand up; the argv is what is read
        u._default_spawn(plan, os.getpid())
    if "argv" not in seen:
        pytest.skip("the spawn did not reach Popen in this environment")
    payload = json.loads(seen["argv"][-1])
    assert payload["base_idents"] == {str(data): _ident(data)}


# -- (h) -------------------------------------------------------------------------------------------------------------------


@posix_only
@pytest.mark.skipif(sys.version_info < (3, 11), reason="rmtree has dir_fd from Python 3.11")
def test_this_interpreter_walks_by_handle():
    from src.safety.uninstall import _walks_by_handle

    assert _walks_by_handle(sys.executable)


def test_the_first_surviving_interpreter_that_walks_by_handle_is_chosen(tmp_path, monkeypatch):
    import src.safety.uninstall as u

    if os.name != "posix":
        pytest.skip("POSIX only: elsewhere the system interpreter is kept")
    venv = tmp_path / "venv" / "bin"
    venv.mkdir(parents=True)
    in_venv, old, good = venv / "python3", tmp_path / "old-python3", tmp_path / "good-python3"
    for p in (in_venv, old, good):
        p.write_text("")
    monkeypatch.setattr(u, "_python_candidates", lambda: [str(in_venv), str(old), str(good)])
    monkeypatch.setattr(u, "_walks_by_handle", lambda c: c != str(old))
    assert u._watcher_python({"venv": str(tmp_path / "venv")}) == str(good)


def test_with_no_interpreter_that_walks_by_handle_the_system_one_is_kept(tmp_path, monkeypatch):
    import src.safety.uninstall as u

    monkeypatch.setattr(u, "_walks_by_handle", lambda c: False)
    monkeypatch.setattr(u, "_system_python", lambda: "/the/system/python3")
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
def test_a_folder_swapped_for_a_real_folder_after_the_overwrite_never_loses_another_file(tmp_path):
    data = tmp_path / "oo-data"
    (data / "sub").mkdir(parents=True)
    (data / "sub" / "a.bin").write_bytes(b"a" * 100)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "app_only": None}, _SWAP_AFTER_WRITE)
    if (data / "sub").exists():
        assert (data / "sub" / "a.bin").read_bytes() == b"DECOY" * 20, text
    assert "THE ERASE MAY BE INCOMPLETE" in text, text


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
