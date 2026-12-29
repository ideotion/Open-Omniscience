"""Row 1499: a library that ``DATABASE_URL`` (or a link) keeps outside the data folder.

R1208: only with its own box ticked (off by default); a file whose overwrite failed is kept; every file is named as erased or not.

A Secure uninstall said "your data and keys will be overwritten" and left that library whole, or deleted it unwritten with the app
folder around it, and neither the page nor the log named it. It is now erased when it is the very file this process opened, and
named as not erased, with the reason, when it is not. Every folder here is the test's own; the child checks that before it asks.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.safety import uninstall as U
from src.safety import uninstall_library as L
from tests._app_install import mark_app_install, with_app_ident
from tests._watcher_script import watcher_file
from tests.js_source_helper import function_source, read_static
from tests.os_scope import scope_os
from tests.test_uninstall_device_boundary_row1289 import _can_mount, _mount, _umount

ROOT = Path(__file__).resolve().parents[1]
posix_only = pytest.mark.skipif(os.name != "posix", reason="the detached watcher is stopped with a Windows test runner's job")
WORDS = b"the words of a kept article"

_CHILD = """
import json, os, sys
from pathlib import Path
from src.safety import uninstall as U
top, app, opened, wipe, folder = Path(sys.argv[1]).resolve(), Path(sys.argv[2]), sys.argv[3] == "open", sys.argv[4] == "wipe", sys.argv[5] == "folder"
tick = sys.argv[6]
if opened:
    from sqlalchemy import text
    from src.database.session import engine
    c = engine.connect()
    c.execute(text("CREATE TABLE t (x)"))
    for i in range(300):
        c.execute(text("INSERT INTO t VALUES ('the words of a kept article' || :i)"), {"i": i})
    c.commit()
    engine.connect().execute(text("SELECT count(*) FROM t"))   # a store made just now is known as the app's from the next connection on
plan = U.plan_uninstall(app, remove_folder=folder, wipe_data=wipe, wipe_library=tick)
lib = plan["library"] or {}
targets = [plan["src_dir"], plan["data_dir"], plan["audit_log"], str(Path.home())] + ([lib["path"]] if lib.get("path") else []) + ([plan["wipe_store_dir"]] if plan["wipe_store_dir"] else [])
bad = [t for t in targets if not (t and os.path.isabs(t) and Path(t).resolve().is_relative_to(top))]
if bad or plan["launchers"]:
    sys.exit("refused: not a throwaway folder: %r %r" % (bad, plan["launchers"]))
res = U.request_uninstall(confirm=True, src_dir=app, remove_folder=folder, wipe_data=wipe, wipe_library=tick, _arm_shutdown=lambda: None)
print("RESULT " + json.dumps({k: res.get(k) for k in ("library", "note", "data_kept", "kept_inside", "scheduled")}))
"""


@pytest.fixture
def place(tmp_path):
    top = Path(os.path.realpath(tmp_path))
    app = mark_app_install(top / "app")
    (top / "home").mkdir()
    data = top / "data"
    (data / "keys").mkdir(parents=True)
    (data / "custody_log.db").write_bytes(b"x" * 5000)
    (top / "elsewhere").mkdir()
    (top / "elsewhere" / "mine.txt").write_text("the user's own", encoding="utf-8")
    return top, app, data


def _uninstall(top: Path, app: Path, lib: Path | None, *, key: str = "", opened: bool = True, wipe: bool = True, folder: bool = False,
               tick: Path | None = None) -> tuple[dict, str]:
    home = top / "home"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OO_", "XDG_", "DATABASE_"))}
    env |= {"HOME": str(home), "USERPROFILE": str(home), "PYTHONPATH": str(ROOT), "OO_DATA_DIR": str(top / "data"),
            "OO_AUDIT_DIR": str(top / "audit"), "OO_AUDIT_EARLIER_DIR": str(top / "audit-earlier")}
    env |= {"DATABASE_URL": f"sqlite:///{lib}"} if lib else {}
    env |= {"OO_DB_PASSPHRASE": key} if key else {"OO_DB_PLAINTEXT": "1"}
    got = subprocess.run([sys.executable, "-c", _CHILD, str(top), str(app), "open" if opened else "shut", "wipe" if wipe else "keep",
                          "folder" if folder else "stay", str(tick or "")], cwd=top, env=env, capture_output=True, text=True, timeout=120)
    assert got.returncode == 0, got.stderr[-2000:]
    res, log = json.loads(got.stdout.split("RESULT ", 1)[1]), home / ".open-omniscience-uninstall.log"
    end = time.monotonic() + 90
    while res["scheduled"] and time.monotonic() < end and "uninstall watcher done" not in (log.read_text(encoding="utf-8") if log.exists() else ""):
        time.sleep(0.2)
    return res, log.read_text(encoding="utf-8") if log.exists() else ""


@posix_only
@pytest.mark.parametrize("key", ["", "correct horse battery"])
def test_the_library_elsewhere_is_erased_and_named(place, key):
    top, app, _data = place
    if key:
        pytest.importorskip("sqlcipher3")
    lib = top / "elsewhere" / "library.db"
    lib.touch()
    with lib.open("rb") as held:   # read through a handle of the test's own: what is on the disk after the name is gone
        res, text = _uninstall(top, app, lib, key=key, tick=lib)
        left = held.read()
    assert res["library"]["what"] == "erase" and res["library"]["path"] == str(lib) and str(lib) in res["note"]
    assert res["data_kept"] is False
    rest = {p.name for p in lib.parent.iterdir()}
    assert rest - {"at_rest_encryption.json", "at_rest_encryption.json.lock"} == {"mine.txt"}, text   # the record holds no key or word
    assert left and WORDS not in left and not left.startswith(b"SQLite format 3"), "overwritten before its name went"
    line = next(x for x in text.splitlines() if "erased the library file" in x)
    assert "erased: " in text and "not erased" not in text, text
    assert ("salt page destroyed" if key else "overwritten") in line and "INCOMPLETE" not in text, text


@posix_only
@pytest.mark.parametrize("tick", ["", "another"])
@pytest.mark.parametrize("where", ["elsewhere", ".venv"])
def test_without_its_box_ticked_for_it_the_library_is_kept_and_named(place, tick, where):
    """R1208 (1) and (3): nothing outside the data folder is erased without its own tick, which holds for the path shown only; a library
    in the ``.venv`` is never deleted unwritten with it. MUTATION TARGET: the box taken for ticked, or for any path."""
    top, app, data = place
    lib = (top / where if where == "elsewhere" else app / where) / "library.db"
    if where == ".venv":
        (lib.parent / "bin").mkdir(parents=True)
        (lib.parent / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
    lib.touch()
    res, text = _uninstall(top, app, lib, tick=top / "elsewhere" / "other.db" if tick else None)
    got = res["library"]
    assert (got["what"], got["why"], got["can_erase"]) == ("not_erased", "not_ticked", True)
    assert WORDS in b"".join(p.read_bytes() for p in lib.parent.iterdir() if p.is_file()) and not (data / "custody_log.db").exists(), text
    assert L.NOTE_FILE_LEFT.format(path=lib) in res["note"] and "Will be erased" not in res["note"]
    assert U.NOTE_DATA_WILL_BE_OVERWRITTEN not in res["note"] and "not every file of your library" in res["note"]
    assert "not erased, still at " in text and "was not ticked" in text and "INCOMPLETE" in text, text
    assert where != ".venv" or (lib.parent / "bin").is_dir() and U.NOTE_VENV_DATA.format(path=lib.parent) in res["note"]


@posix_only
def test_a_copy_beside_a_link_in_the_venv_keeps_the_venv_and_the_library_folder(tmp_path, monkeypatch):
    """Row 1506: the library's own folder stays whole in the modes that keep data, whatever else is kept."""
    app = mark_app_install(Path(os.path.realpath(tmp_path)) / "app")
    lib, venv = app / "var" / "real.db", app / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr", encoding="utf-8")
    lib.parent.mkdir()
    lib.write_bytes(WORDS)
    (venv / "library.db").symlink_to(lib)
    (venv / "library.db.replaced-20261224T101010Z").write_bytes(WORDS)
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: venv / "library.db")
    monkeypatch.setattr(U, "_open_database_folder", lambda: str(lib.parent))
    plan = U.plan_uninstall(app, remove_folder=True)
    assert plan["venv"] is None and plan["library"]["venv"] == str(venv)
    assert plan["folder_holds_data"], "never: delete the app folder manually"
    assert {"what": "data", "path": str(lib.parent), "wiped": False} in plan["kept_inside"]


@posix_only
def test_an_unticked_library_with_a_second_name_in_the_data_folder_is_not_written(place):
    """R1208 (1). MUTATION TARGET: the data folder's wipe takes ``open_omniscience.db`` for the app's own by its name, and overwrites
    the first page of the same file outside."""
    pytest.importorskip("sqlcipher3")
    top, app, data = place
    lib = top / "elsewhere" / "library.db"
    lib.touch()
    os.link(lib, data / "open_omniscience.db")
    res, text = _uninstall(top, app, lib, key="correct horse battery")
    assert res["library"]["why"] == "not_ticked" and lib.exists() and not (data / "open_omniscience.db").exists(), text
    got = subprocess.run([sys.executable, "-c", "import sys, sqlcipher3 as s; c = s.connect(sys.argv[1]); c.execute(\"PRAGMA key = 'correct horse battery'\");"
                          " c.execute('PRAGMA cipher_page_size = 16384');"
                          " print(c.execute('SELECT count(*) FROM t').fetchone()[0])", str(lib)], capture_output=True, text=True, timeout=60)
    assert got.stdout.strip() == "300", (got.stderr, text)


@posix_only
def test_a_ticked_library_in_the_venv_is_overwritten_before_the_venv_goes(place):
    """R1208 (3). MUTATION TARGET: the ``.venv`` removed before the wipes."""
    top, app, _data = place
    lib = app / ".venv" / "library.db"
    (lib.parent / "bin").mkdir(parents=True)
    (lib.parent / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
    lib.touch()
    with lib.open("rb") as held:
        res, text = _uninstall(top, app, lib, tick=lib)
        left = held.read()
    assert res["library"]["what"] == "erase" and left and WORDS not in left, text
    assert not lib.parent.exists() and "removed venv" in text and "INCOMPLETE" not in text, text


@posix_only
def test_one_the_app_did_not_open_is_named_and_kept(place):
    """MUTATION TARGET: the file taken by the setting's text alone."""
    top, app, _data = place
    lib = top / "elsewhere" / "library.db"
    lib.write_bytes(b"SQLite format 3\x00" + WORDS * 400)
    res, text = _uninstall(top, app, lib, opened=False, tick=lib)
    assert (res["library"]["what"], res["library"]["why"]) == ("not_erased", "not_opened") and "will NOT be erased" in res["note"]
    assert WORDS in lib.read_bytes()
    assert "left the library file" in text and "THE ERASE MAY BE INCOMPLETE" in text, text


@posix_only
@pytest.mark.parametrize("case", ["erase", "shut", "keep"])
def test_a_library_inside_the_app_folder_is_never_deleted_unwritten(place, case):
    top, app, _data = place
    lib = app / "var" / "library.db"
    lib.parent.mkdir()
    lib.write_bytes(b"" if case != "shut" else b"SQLite format 3\x00" + WORDS * 400)
    beside = lib.parent / "notes.txt"
    beside.write_text("mine", encoding="utf-8")
    with lib.open("rb") as held:
        res, text = _uninstall(top, app, lib, opened=case != "shut", wipe=case != "keep", folder=True, tick=lib)
        left = held.read()
    if case == "erase":
        assert not app.exists() and WORDS not in left and left, text
        assert "erased the library file" in text and "INCOMPLETE" not in text, text
        return
    assert WORDS in b"".join(p.read_bytes() for p in lib.parent.iterdir()) and not (app / "install.sh").exists(), text   # the rest of the app folder went around it
    assert {"what": "library", "path": str(lib), "wiped": False} in res["kept_inside"]
    assert "kept the library file" in text, text
    # 0.7.0 (row 1403): in the modes that keep data, what lies beside the library stays with it
    assert case != "keep" or beside.exists() and {"what": "data", "path": str(lib.parent.resolve()), "wiped": False} in res["kept_inside"], text


@posix_only
def test_a_library_reached_through_a_link_in_the_data_folder_is_erased_where_it_is(place):
    top, app, data = place
    lib = top / "elsewhere" / "library.db"
    lib.touch()
    (data / "open_omniscience.db").symlink_to(lib)
    res, text = _uninstall(top, app, None, tick=lib)
    assert res["library"]["path"] == str(lib)
    assert not lib.exists() and (lib.parent / "mine.txt").exists(), text
    assert "its target was not touched" not in text and "INCOMPLETE" not in text, text


def _watch(tmp_path: Path, plan: dict, prelude: str = "") -> str:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    plan = with_app_ident({"files": [], "venv": None, "audit_log": str(tmp_path / "audit.log"), "wipe_asked": True, **plan})
    plan["base_idents"] = U._base_idents(plan)
    subprocess.run([sys.executable, watcher_file(prelude + U._WATCHER_SRC), str(dead.pid)], input=(json.dumps(plan) + "\n").encode("ascii"),
                   timeout=120, check=True, env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)})
    return (tmp_path / "audit.log").read_text(encoding="utf-8")


def _entry(lib: Path, **more) -> dict:
    st = lib.stat()
    return L.watcher_library({"what": "erase", "why": None, "path": str(lib), "form": "plain", "ident": [st.st_dev, st.st_ino], "copies": [], **more})


@pytest.fixture
def lib(tmp_path):
    top = Path(os.path.realpath(tmp_path))
    f = top / "elsewhere" / "library.db"
    f.parent.mkdir()
    f.write_bytes(b"SQLite format 3\x00" + WORDS * 400)
    (f.parent / "library.db-wal").write_bytes(WORDS * 200)
    (f.parent / "library.db.txt").write_text("the user's own", encoding="utf-8")
    return f


def test_the_watcher_takes_the_library_and_its_logs_and_nothing_beside_them(tmp_path, lib):
    text = _watch(tmp_path, {"library": _entry(lib)})
    assert [p.name for p in lib.parent.iterdir()] == ["library.db.txt"], text
    assert "erased the library file" in text and "(2 of 2 files, overwritten)" in text, text


@pytest.mark.parametrize("change", ["swapped", "gone", "folder"])
def test_another_file_or_folder_under_the_name_is_left(tmp_path, lib, change):
    entry = _entry(lib)
    if change == "folder":
        entry["folder_ident"] = [1, 1]
    lib.rename(lib.with_name("the first"))
    if change != "gone":
        lib.write_bytes(b"another file")
    text = _watch(tmp_path, {"library": entry})
    assert change == "gone" or lib.read_bytes() == b"another file"
    assert WORDS in lib.with_name("the first").read_bytes() and WORDS in (lib.parent / "library.db-wal").read_bytes()
    assert "left the library file" in text and "THE ERASE MAY BE INCOMPLETE" in text and "erased the library" not in text, text


@pytest.mark.skipif(not hasattr(os, "link") or os.name == "nt", reason="hard links (POSIX)")
def test_a_library_with_another_name_is_never_called_erased(tmp_path, lib):
    os.link(lib, tmp_path / "other name.db")
    text = _watch(tmp_path, {"library": _entry(lib)})
    assert WORDS in (tmp_path / "other name.db").read_bytes()
    assert "THE ERASE IS NOT COMPLETE" in text and "did not erase the library file" in text and "only in part" not in text, text
    assert WORDS in lib.read_bytes() and WORDS in (lib.parent / "library.db-wal").read_bytes(), "R1208 (5): kept, its logs with it"
    assert text.count("not erased, still at ") == 2 and "another name elsewhere on the disk" in text and "erased: " not in text, text


@pytest.mark.skipif(not hasattr(os, "link") or os.name == "nt", reason="hard links (POSIX)")
@pytest.mark.parametrize("form", ["plain", "keyed"])
def test_the_page_never_promises_the_erase_of_one_with_another_name(tmp_path, lib, monkeypatch, form):
    """The watcher never writes an unencrypted file it does not hold alone: the page says so before, and offers no box for it."""
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: lib)
    monkeypatch.setattr("src.database.connect.last_open_of", lambda _i: form)
    before = U._library_plan(str(tmp_path / "data"), wiping=True, broad=False, ticked=str(lib))
    assert before["what"] == "erase", before
    os.link(lib, tmp_path / "other name.db")
    got = U._library_plan(str(tmp_path / "data"), wiping=True, broad=False, ticked=str(lib))
    if form == "keyed":   # its salt is overwritten through any of its names
        assert got["what"] == "erase"
        return
    assert (got["what"], got["why"], got["can_erase"]) == ("not_erased", "other_name", False), got
    assert not any(erased for _f, erased in got["files"])
    text = _watch(tmp_path, {"library": L.watcher_library(got)})
    assert "another name elsewhere on the disk, so it was not erased" in text and WORDS in lib.read_bytes(), text


@pytest.mark.parametrize("fails", ["library.db", "library.db-wal"])
@pytest.mark.parametrize("venv", [False, True, "app"])
def test_a_file_that_could_not_be_overwritten_is_kept_and_named(tmp_path, lib, fails, venv):
    """R1208 (5). MUTATION TARGET: the name removed whatever the overwrite did."""
    prelude = "import os, errno\n_fsync = os.fsync\n"
    more: dict = {}
    if venv == "app":   # with no folder handles, as on Windows, the app folder goes whole or not at all
        app = Path(os.path.realpath(mark_app_install(tmp_path / "app")))
        lib.parent.rename(app / "var")
        lib = app / "var" / lib.name
        prelude += "os.supports_dir_fd = set()\n"
        more = {"app_folder": str(app), "keep_dirs": [["library", str(lib), *_entry(lib)["ident"]]]}
    elif venv:
        lib.parent.rename(lib.parent.with_name(".venv"))
        lib = lib.parent.with_name(".venv") / lib.name
        more = {"venv": str(lib.parent)}
    ino = (lib.parent / fails).stat().st_ino
    prelude += (f"def _f(fd):\n    if os.fstat(fd).st_ino == {ino}: raise OSError(errno.EIO, 'no')\n    return _fsync(fd)\nos.fsync = _f\n")
    text = _watch(tmp_path, {"library": _entry(lib), **more}, prelude)
    kept = {"library.db", "library.db-wal"} if fails == "library.db" else {"library.db-wal"}
    assert {p.name for p in lib.parent.iterdir()} == kept | {"library.db.txt"}, text
    assert text.count("not erased, still at ") == len(kept) and "only in part" in text and "INCOMPLETE" in text, text
    assert (" erased: " in text) is (fails != "library.db"), text
    assert venv != "app" or "app folder KEPT" in text, text
    assert venv is not True or "venv KEPT, with everything in it" in text, text


COPIES = sorted(["pre-encrypt-20261224T101010Z-library.db", "library.db.enc-20261224T101010Z", "library.salvage-20261224T101010Z.db",
                 "library.db.replaced-20261224T101010Z"])


@pytest.mark.parametrize("where", ["elsewhere", "app", "app, no folder handles"])
def test_copies_the_app_made_beside_it_are_named_as_left(tmp_path, lib, where):
    """The plaintext copy an encryption keeps is the whole library: never erased in silence, never "erased" while it stays."""
    app = mark_app_install(tmp_path / "app")
    handles, where = os.name == "posix" and "no folder" not in where, where.split(",")[0]   # Windows never has them
    if where == "app":
        lib.parent.rename(app / "var")
        lib = Path(os.path.realpath(app)) / "var" / "library.db"
    for n in (*COPIES, "library.db.enc-notes", "my pre-encrypt-20261224T101010Z-library.db"):
        (lib.parent / n).write_bytes(WORDS)
    copies = L._copies(str(lib))
    assert copies == [str(lib.parent / n) for n in COPIES]
    entry = _entry(lib, copies=copies)
    more = {"app_folder": str(app), "keep_dirs": [["library", str(lib), *entry["ident"]]]} if where == "app" else {}
    text = _watch(tmp_path, {"library": entry, **more}, "" if handles else "import os\nos.supports_dir_fd = set()\n")
    assert not lib.exists() and all(WORDS in Path(c).read_bytes() for c in copies), text
    assert "copies of the library" in text and all(n in text for n in COPIES) and "THE ERASE IS NOT COMPLETE" in text, text
    if where == "app":   # without folder handles the rest of the app folder cannot go around what stays
        assert (app / "install.sh").exists() is not handles, text
        assert ("around the folder(s) kept inside it" if handles else "app folder KEPT") in text, text


def test_a_library_on_another_windows_drive_is_overwritten_first(tmp_path, lib):
    """``os.path.relpath`` raises across two drives: the file was then removed unwritten."""
    data = tmp_path / "data"
    data.mkdir()
    prelude = ("import os\n_rel = os.path.relpath\ndef _r(p, s=os.curdir):\n    if 'elsewhere' in str(p) and 'elsewhere' not in str(s): raise ValueError('mount D:')\n"
               "    return _rel(p, s)\nos.path.relpath = _r\n")
    with lib.open("rb") if os.name == "posix" else open(os.devnull, "rb") as held:
        text = _watch(tmp_path, {"library": _entry(lib), "wipe_data_dir": str(data)}, prelude)
        assert WORDS not in held.read()
    assert "(2 of 2 files, overwritten)" in text, text


def test_a_database_server_is_said_as_not_erased_and_its_address_never_shown(tmp_path, monkeypatch):
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: None)
    lib = U._library_plan(str(tmp_path), wiping=True, broad=False)
    assert (lib["what"], lib["why"], lib["path"]) == ("not_erased", "not_local", None)
    assert U._library_parts({"library": lib}) == [{"i18n": L.NOTE_LIBRARY["not_local"]}]
    assert U._library_plan(str(tmp_path), wiping=False, broad=False) is None


@pytest.mark.parametrize(("why", "words"), [("not_local", "on a database server"), ("not_known", "could not find out")])
def test_the_log_says_a_library_without_a_file_was_not_erased(tmp_path, why, words):
    text = _watch(tmp_path, {"library": L.watcher_library({"what": "not_erased", "why": why, "path": None, "copies": []})})
    assert words in text and "THE ERASE IS NOT COMPLETE" in text, text


def test_a_library_that_is_not_there_is_named(tmp_path, monkeypatch):
    """On an unplugged drive, or behind a link in the data folder whose target is gone."""
    data = Path(os.path.realpath(tmp_path)) / "data"
    data.mkdir()
    gone = data.parent / "unplugged" / "library.db"
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: gone)
    lib = U._library_plan(str(data), wiping=True, broad=False)
    assert (lib["what"], lib["why"], lib["path"]) == ("not_erased", "not_found", str(gone))
    text = _watch(tmp_path, {"library": L.watcher_library(lib)})
    assert "left the library file" in text and "THE ERASE MAY BE INCOMPLETE" in text, text
    assert U._library_plan(str(data), wiping=False, broad=False) is None
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: data / "open_omniscience.db")
    assert U._library_plan(str(data), wiping=True, broad=False) is None, "a new install without a library yet"


@posix_only
@pytest.mark.parametrize("folder", [True, False])
def test_the_venv_that_holds_the_library_is_kept_when_the_data_is(place, folder):
    """Row 1506: Full deleted a library in the app folder while it said that the data is kept."""
    top, app, _data = place
    lib = app / ".venv" / "library.db"
    (lib.parent / "bin").mkdir(parents=True)
    (lib.parent / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
    lib.write_bytes(b"")
    res, text = _uninstall(top, app, lib, wipe=False, folder=folder)
    assert WORDS in b"".join(p.read_bytes() for p in lib.parent.iterdir() if p.is_file()) and (lib.parent / "bin").is_dir(), text
    assert L.NOTE_LIBRARY["venv_kept"].format(path=lib) in res["note"] and "manually" not in res["note"], res["note"]
    assert (app / "install.sh").exists() is not folder, text
    assert not folder or "kept the virtualenv, which holds some of your data," in text, text


@pytest.mark.parametrize("sub", ["var", ".venv"])
def test_a_data_folder_around_the_app_folder_keeps_nothing_of_it(tmp_path, monkeypatch, sub):
    """Row 1506: the home folder as the data folder, the app below it: "your data is kept" says nothing of the app folder."""
    home = Path(os.path.realpath(tmp_path))
    app = home / "app"
    lib = app / sub / "library.db"
    lib.parent.mkdir(parents=True)
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: lib)

    def plan(**more):
        return U._library_plan(str(home), **{"wiping": False, "broad": True, "venv": str(app / ".venv"), "app": str(app), **more})

    assert plan() is None, "nothing there yet"
    copy = lib.parent / COPIES[-1]
    copy.write_bytes(WORDS)
    assert (plan()["what"], plan()["copies"]) == ("copies", [str(copy)]), "all there is left of it"
    lib.write_bytes(WORDS)
    got = plan()
    assert (got["what"], got["why"], got["in_app"]) == ("keep", "venv_kept" if sub == ".venv" else None, True)
    assert U._library_plan(str(lib.parent), wiping=False, broad=False, venv=None, app=str(app)) is None


def test_one_the_app_did_not_open_keeps_its_venv(tmp_path, monkeypatch):
    app = mark_app_install(Path(os.path.realpath(tmp_path)) / "app")
    venv = app / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr", encoding="utf-8")
    lib = venv / "vol" / "library.db"
    lib.parent.mkdir()
    lib.write_bytes(WORDS)
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: lib)
    plan = U.plan_uninstall(app, wipe_data=True, wipe_library=True)
    assert (plan["venv"], plan["library"]["venv"], plan["library"]["files"]) == (None, str(venv), [[str(lib), False]])
    assert (plan["library"]["what"], plan["library"]["why"], plan["library"]["path"]) == ("not_erased", "not_opened", str(lib)), plan["library"]


@pytest.mark.skipif(not _can_mount(), reason="needs mount (root on Linux)")
def test_a_library_on_a_disk_mounted_in_the_venv_is_erased_there(place):
    top, app, _data = place
    vol = app / ".venv" / "vol"
    vol.mkdir(parents=True)
    (app / ".venv" / "bin").mkdir()
    (app / ".venv" / "pyvenv.cfg").write_text("home = /usr", encoding="utf-8")
    if not _mount("-t", "tmpfs", "none", str(vol)):
        pytest.skip("this system refuses the mount")
    try:
        (vol / "mine.txt").write_text("mine", encoding="utf-8")
        res, text = _uninstall(top, app, vol / "library.db", folder=True, tick=vol / "library.db")
        assert res["library"]["what"] == "erase" and "erased the library file" in text, text
        assert [p.name for p in vol.iterdir()] == ["mine.txt"], text
    finally:
        _umount(vol)


def test_a_kept_folder_whose_library_is_erased_never_says_your_data_is_kept(tmp_path, monkeypatch):
    """0.7.0 keeps the install's other data folder inside the app folder; the library in use may lie in it and is erased."""
    app = mark_app_install(Path(os.path.realpath(tmp_path)) / "app")
    other = app / "data"
    other.mkdir()
    (other / "library.db").write_bytes(WORDS)
    lib = {"what": "erase", "why": None, "path": str(other / "library.db"), "form": "plain", "ident": [1, 2], "copies": [], "in_app": True}
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(U, "_other_data_folders", lambda _d: [str(other)])
    monkeypatch.setattr(U, "_library_plan", lambda *_a, **_k: lib)
    plan = U.plan_uninstall(app, remove_folder=True, wipe_data=True)
    assert plan["kept_inside"] == [{"what": "data", "path": str(other), "wiped": False, "library_erased": True}]
    (tmp_path / "elsewhere").mkdir()
    lib["path"] = str(tmp_path / "elsewhere" / "library.db")
    Path(lib["path"]).write_bytes(WORDS)
    assert "library_erased" not in U.plan_uninstall(app, remove_folder=True, wipe_data=True)["kept_inside"][0]
    assert U.NOTE_KEPT_BUT_LIBRARY in read_static("app-backup.js"), "the page says it before, the answer after"


@posix_only
def test_a_link_to_another_name_in_a_shared_data_folder_is_taken_up(tmp_path, monkeypatch):
    """There the wipe goes by the app's own names, which the link's target does not have."""
    (tmp_path / "real.db").write_bytes(WORDS)
    (tmp_path / "named.db").symlink_to(tmp_path / "real.db")
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: tmp_path / "named.db")
    assert U._library_plan(str(tmp_path), wiping=True, broad=True)["path"] == os.path.realpath(tmp_path / "real.db")
    assert U._library_plan(str(tmp_path), wiping=True, broad=False) is None


def test_the_lock_screen_says_it_before_the_question():
    js = read_static("unlock.js")
    assert 'const _LIBRARY_ELSEWHERE = "If your library file is kept outside the data folder' in js
    body = function_source(js, "lockUninstall")
    assert body.index("t(_LIBRARY_ELSEWHERE)") < body.index("if (!confirm(msg")
    said = re.search(r'const _LIBRARY_ELSEWHERE = "([^"]+)"', js)[1]
    assert f'<p id="lg-decline-warn"></p><p>{said}</p>' in read_static("unlock.html"), "declining the legal documents erases too, while locked"


@posix_only
def test_copies_beside_a_link_are_found_too(tmp_path, monkeypatch):
    """The app names a copy after the path it was given, which is the link's; in the data folder the wipe takes it."""
    top = Path(os.path.realpath(tmp_path))
    for d in ("data", "a", "b"):
        (top / d).mkdir()
    (top / "b" / "real.db").write_bytes(WORDS)
    for d in ("a", "data"):
        (top / d / "link.db").symlink_to(top / "b" / "real.db")
        copy = top / d / "pre-encrypt-20261224T101010Z-link.db"
        copy.write_bytes(WORDS)
        monkeypatch.setattr("src.api.unlock.main_db_path", lambda d=d, **_k: top / d / "link.db")
        assert U._library_plan(str(top / "data"), wiping=True, broad=False)["copies"] == ([str(copy)] if d == "a" else [])
    # the library itself in the data folder (its wipe takes it) or in the .venv, the link outside: the copy is named all the same
    for d, what in (("data", "copies"), ("venv", "not_erased")):
        (top / d).mkdir(exist_ok=True)
        (top / d / "real.db").write_bytes(WORDS)
        (top / "a" / "link.db").unlink()
        (top / "a" / "link.db").symlink_to(top / d / "real.db")
        monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: top / "a" / "link.db")
        lib = U._library_plan(str(top / "data"), wiping=True, broad=False, venv=str(top / "venv"))
        assert (lib["what"], lib["copies"]) == (what, [str(top / "a" / "pre-encrypt-20261224T101010Z-link.db")])
        parts = U._library_parts({"library": lib, "wipe_data": True})
        assert [p["i18n"] for p in parts] == ([L.NOTE_LIBRARY_COPIES, L.NOTE_FILE_LEFT] if d == "data" else
                                              [L.NOTE_LIBRARY["not_opened"], L.NOTE_LIBRARY_COPIES] + [L.NOTE_FILE_LEFT] * 2)
        assert lib.get("venv") == (str(top / "venv") if d == "venv" else None)   # row 1506: the .venv is kept for it, and said with it
        text = _watch(tmp_path, {"library": L.watcher_library(lib)})
        assert "link.db" in text and "THE ERASE IS NOT COMPLETE" in text and ("left the library file" in text) is (d == "venv"), text


@posix_only
def test_a_copy_in_the_app_folder_is_kept_whatever_its_folder_is_called(tmp_path, lib):
    """MUTATION TARGET: a copy known by its path's spelling, which a mount or a letter case can give another form."""
    app = Path(os.path.realpath(mark_app_install(tmp_path / "app")))
    lib.parent.rename(app / "var")
    copy = app / "var" / COPIES[-1]
    copy.write_bytes(WORDS)
    entry = _entry(app / "var" / "library.db", copies=[str(copy)])
    entry["copies"][0][0] = str(tmp_path / "another spelling" / copy.name)
    text = _watch(tmp_path, {"library": entry, "app_folder": str(app), "keep_dirs": [["library", entry["path"], *entry["ident"]]]})
    assert copy.exists() and not (app / "install.sh").exists(), text


def test_one_that_cannot_be_looked_at_is_named_and_an_address_never_shown(tmp_path, monkeypatch):
    real, there = os.lstat, str(Path(os.path.realpath(tmp_path)) / "x" / "library.db")

    def lstat(p, *a, **k):
        if str(p) == there:
            raise PermissionError(13, "no")
        return real(p, *a, **k)

    (tmp_path / "data").mkdir()
    scope_os(monkeypatch, L, lstat=lstat)
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: Path(there))
    for broad in (True, False):
        lib = U._library_plan(str(tmp_path / "data"), wiping=True, broad=broad, venv=str(tmp_path / "none"))
        assert (lib["why"], lib["path"]) == ("not_found", there)
    (tmp_path / "x").mkdir()
    for app in (tmp_path / "x", tmp_path / "app"):
        kept = U._library_plan(str(tmp_path / "data"), wiping=False, broad=False, app=str(app))
        assert kept["what"] == "keep" and L.keep_entries(kept)[0][1] == there, "never deleted unnamed with the app folder"
        assert kept["in_app"] is (app.name == "x"), "and never said to be in it when it is not"
    kept = U._library_plan(str(tmp_path / "data"), wiping=False, broad=False, venv=str(tmp_path / "x"), app=str(tmp_path))
    assert kept["why"] == "venv_kept" and kept["venv"] == os.path.realpath(tmp_path / "x") and L.keep_entries(kept)[0][0] == "library"
    there = str(Path(os.path.realpath(tmp_path)) / "data" / "keys" / "library.db")
    assert U._library_plan(str(tmp_path / "data"), wiping=True, broad=False)["path"] == there, "where the wipe does not reach"
    there = str(Path(os.path.realpath(tmp_path)) / "data" / "library.db")
    assert U._library_plan(str(tmp_path / "data"), wiping=True, broad=False) is None
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: Path("sqlite+pysqlcipher://:SECRET@/x.db"))
    assert "SECRET" not in repr(U._library_plan(str(tmp_path / "data"), wiping=True, broad=False))


def test_a_library_that_cannot_be_looked_for_is_said(monkeypatch):
    def boom(**_k):
        raise OSError("no")
    monkeypatch.setattr("src.api.unlock.main_db_path", boom)
    assert U._library_parts({"library": U._library_plan(None, wiping=True, broad=False)}) == [{"i18n": L.NOTE_LIBRARY["not_known"]}]


@pytest.mark.parametrize(("where", "broad", "named"), [("lib.db", False, False), ("lib.db", True, False), ("sub/lib.db", False, False),
                                                      ("sub/lib.db", True, True), ("keys/lib.db", False, True), ("models/lib.db", False, True)])
def test_a_library_the_data_folder_s_wipe_reaches_is_not_named_twice(tmp_path, monkeypatch, where, broad, named):
    lib = tmp_path / where
    lib.parent.mkdir(exist_ok=True)
    lib.write_bytes(b"x" * 100)
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: lib)
    assert (U._library_plan(str(tmp_path), wiping=True, broad=broad) is not None) is named
    assert U._library_plan(str(tmp_path), wiping=False, broad=broad) is None


def test_the_page_and_the_answer_say_the_same_sentences():
    js = read_static("app-backup.js")
    for k, words in L.NOTE_LIBRARY.items():
        assert f'{k}: "{words}"' in js, k
    body = function_source(js, "_uninstallPreviewHtml")
    for part in (body, function_source(js, "_uninstallLibraryParts")):   # the preview, and the question itself (row 1506)
        assert "_LIBRARY_LINES[lib.why || lib.what]" in part and U.NOTE_KEPT_INSIDE["library"] in part and L.NOTE_LIBRARY_COPIES in part
    assert "p.venv_boundary || (p.library && p.library.why === \"venv_kept\") ? null" in body, 'never "No virtualenv found." of one that is kept'
    assert f'"{U.NOTE_DATA_BUT_LIBRARY}"' in js and f'"{U.NOTE_VENV_DATA}"' in js
    assert L.NOTE_FILE_ERASED in body and L.NOTE_FILE_LEFT in body, "R1208 (4): each file"
    ask = function_source(js, "uninstallApp")
    assert ask.count("_uninstallLibraryParts(plan, tfr)") == 3 and ask.rindex("_uninstallLibraryParts(") < ask.index('t("Continue?")')


def test_the_box_is_off_and_goes_with_the_path_the_page_showed():
    """R1208 (1): unticked in the page as served, hidden until a library is there to erase, and sent as the path it was shown with."""
    html, js = read_static("index.html"), read_static("app-backup.js")
    assert '<div id="uninstall-library-box" style="display:none' in html
    assert re.search(r'<input type="checkbox" id="uninstall-library" data-on-change="onUninstallMode\(\)">', html), "never checked"
    offer = function_source(js, "_offerUninstallLibrary")
    assert "lib.can_erase" in offer and "tick.checked = false" in offer
    ask = function_source(js, "uninstallApp")
    guard = "if (sel.wipe_data && ((!plan && !window._ooWiped) || (sel.wipe_library && !(plan && plan.library && plan.library.what === \"erase\" && plan.library.path === sel.wipe_library))))"
    assert ask.index(guard) < ask.index("confirm(") < ask.index("wipe_library: sel.wipe_library")
    from src.api.safety import UninstallBody

    assert UninstallBody(confirm=True, mode="secure").wipe_library == ""
