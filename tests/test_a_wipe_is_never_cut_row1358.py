"""Row 1358: a stop never cuts an emergency wipe, and one cut all the same is asked about at the next start.

A stop signal ended the process 30 s after it, with the wipe in the middle: uvicorn sends itself the signal again as soon as the app's own shutdown step is over. Here a
real server is stopped in the middle of a stand-in wipe that outlasts its grace. A hard kill or a power cut still ends one, so the wipe says in the data folder that it
has begun, takes that file away last, and a start that finds it opens nothing before the person's answer.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from src.api import control_lane
from src.api.unlock import (
    ALLOWED_EXACT_WHILE_LOCKED,
    KEEP_WHAT_IS_LEFT,
    LOCKED_STATES,
    allowed_while_locked,
)
from src.safety import crypto_erase, panic, wipe_marker
from src.safety.data_scope import APP_FILES
from src.safety.process_owner import own_mark

_ROOT = Path(__file__).resolve().parents[1]
NAME = wipe_marker.MARKER_NAME

# -- the file ---------------------------------------------------------------------------------------------------------


def test_the_file_says_that_a_wipe_began_and_which_process_wipes_and_nothing_else(tmp_path):
    assert not wipe_marker.on_disk(tmp_path)
    assert wipe_marker.write(tmp_path) and wipe_marker.write(tmp_path)
    said = json.loads((tmp_path / NAME).read_text(encoding="utf-8"))
    assert said == {"v": 1, "by": own_mark()} and "host" not in said["by"] and [p.name for p in tmp_path.iterdir()] == [NAME]
    longest = wipe_marker._content(deleted=True, unknown=True, separate=dict.fromkeys(wipe_marker.SEPARATE, "unknown"))
    assert len(longest) + 40 < wipe_marker._MAX_BYTES, "larger numbers fit too"
    assert wipe_marker.on_disk(tmp_path)
    (tmp_path / NAME).write_bytes(b"")  # cut while it was written
    assert wipe_marker.on_disk(tmp_path)
    assert wipe_marker.remove(tmp_path) and not wipe_marker.on_disk(tmp_path) and wipe_marker.remove(tmp_path)


def test_it_is_never_written_where_there_is_no_folder(tmp_path):
    assert not wipe_marker.write(tmp_path / "gone")
    assert not (tmp_path / "gone").exists()


def test_a_link_a_folder_or_a_large_file_of_that_name_is_not_one(tmp_path):
    other = tmp_path / "other"
    other.write_text("mine", encoding="utf-8")
    try:
        (tmp_path / NAME).symlink_to(other)
    except OSError:
        pytest.skip("no links here")
    assert not wipe_marker.on_disk(tmp_path)
    assert wipe_marker.remove(tmp_path) and other.read_text(encoding="utf-8") == "mine"
    (tmp_path / NAME).mkdir()
    assert not wipe_marker.on_disk(tmp_path)
    (tmp_path / NAME).rmdir()
    (tmp_path / NAME).write_bytes(b"x" * (wipe_marker._MAX_BYTES + 1))
    assert not wipe_marker.on_disk(tmp_path)


def test_it_is_one_of_the_app_s_own_files_and_no_backup_names_it():
    assert NAME in APP_FILES  # so a wipe or an uninstall of a shared folder takes it too
    for p in (p for p in (_ROOT / "src" / "backup").rglob("*.py") if p.name != "country_migration.py"):  # which makes no backup file of the folder, and refuses beside it
        assert NAME not in p.read_text(encoding="utf-8") and "wipe_marker" not in p.read_text(encoding="utf-8"), p


# -- the wipe ---------------------------------------------------------------------------------------------------------


def _folder(tmp_path: Path, *, shared: bool) -> Path:
    base = tmp_path / "data"
    (base / "bulletin").mkdir(parents=True)
    (base / "bulletin" / "a.bin").write_bytes(b"c" * 5000)
    (base / "session_state.json").write_text("{}", encoding="utf-8")
    if shared:
        (base / "my thesis.odt").write_text("mine", encoding="utf-8")
    return base


@pytest.mark.parametrize("shared", [False, True], ids=["its own folder", "a shared folder"])
def test_the_wipe_says_it_began_before_anything_and_takes_that_away_last(tmp_path, monkeypatch, shared):
    base = _folder(tmp_path, shared=shared)
    seen: list[tuple[str, bool, list[str]]] = []

    def look(what: str) -> None:
        seen.append((what, wipe_marker.on_disk(base), sorted(p.name for p in base.rglob("*") if p.is_file())))

    real_close, real_remove = panic._close_database_now, wipe_marker.remove
    monkeypatch.setattr(panic, "_close_database_now", lambda: (look("first step"), real_close()))
    monkeypatch.setattr(crypto_erase.wipe_marker, "remove", lambda *a: (look("last step"), real_remove(*a))[1])
    real_folders = crypto_erase._remove_app_folders
    monkeypatch.setattr(crypto_erase, "_remove_app_folders", lambda roots, *a, **k: (look("folders " + ",".join(r.name for r in roots)), real_folders(roots, *a, **k))[1])
    report = panic.panic_wipe(base, confirm=True)
    assert seen[0][:2] == ("first step", True) and "session_state.json" in seen[0][2]
    rest = [n for n in seen[-1][2] if n not in (NAME, "my thesis.odt")]
    assert seen[-1][1] is True and rest == [], "everything of the app's is gone before the file is"
    if not shared:
        assert seen[-1][0].endswith(NAME) or os.name == "nt", "the last name of the folder's removal"
        assert not base.exists() and report["removed"] is True
    else:
        assert [p.name for p in base.iterdir()] == ["my thesis.odt"]
        assert not report.get("not_removed")
    assert report["files_wiped"] == report["files_seen"], "the file is not one of those the report counts"


@pytest.mark.parametrize("planted", ["link", "second name", "large"])
def test_what_has_its_name_already_is_replaced_and_never_written_through(tmp_path, planted):
    base, other = tmp_path / "data", tmp_path / "other"
    base.mkdir()
    other.write_text("mine", encoding="utf-8")
    try:
        {"link": lambda: (base / NAME).symlink_to(other), "second name": lambda: os.link(other, base / NAME), "large": lambda: (base / NAME).write_bytes(b"x" * 300)}[planted]()
    except OSError:
        pytest.skip("no links here")
    assert wipe_marker.write(base) and wipe_marker.on_disk(base)
    assert other.read_text(encoding="utf-8") == "mine" and json.loads((base / NAME).read_bytes())["v"] == 1


def _plain_library(tmp_path: Path, monkeypatch) -> Path:
    import sqlite3

    base = tmp_path / "data"
    base.mkdir()
    db = base / "open_omniscience.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t(x)")
    con.executemany("INSERT INTO t VALUES(?)", [("a private sentence " * 50,)] * 200)
    con.commit()
    con.close()
    monkeypatch.setenv("OO_DATA_DIR", str(base))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db}")
    return base


@pytest.mark.skipif(os.name == "nt", reason="no body overwrite there: only the first page is written")
def test_a_wipe_cut_while_it_overwrites_the_deleted_library_is_asked_about_and_never_called_clean(tmp_path, monkeypatch):
    """The longest part, minutes on a large library: the folder is gone by then, and so was the file that says a wipe did not finish."""
    base = _plain_library(tmp_path, monkeypatch)
    real, seen = crypto_erase._rewrite_plain, []

    def cut(rec, **k):
        seen.append(([p.name for p in base.iterdir()], wipe_marker.says_deleted(base)))
        raise SystemExit  # the process ends here

    monkeypatch.setattr(crypto_erase, "_rewrite_plain", cut)
    with pytest.raises(SystemExit):
        panic.panic_wipe(base, confirm=True)
    assert seen == [([NAME], "plain")]
    assert wipe_marker.on_disk(base) and wipe_marker.says_deleted(base)
    assert "by" not in json.loads((base / NAME).read_bytes()), "nobody wipes any more: the next start asks, and waits for nobody"

    monkeypatch.setattr(crypto_erase, "_rewrite_plain", real)
    report = panic.panic_wipe(base, confirm=True)  # "Finish the wipe"
    assert (report["plaintext_store"]["state"], report["plaintext_store"]["deleted"]) == ("first_page", True)
    assert any("not overwritten" in line for line in crypto_erase.plaintext_store_sentences(report))
    assert not base.exists()


@pytest.mark.skipif(os.name == "nt", reason="as above")
def test_a_second_press_while_the_first_still_overwrites_leaves_the_first_ones_file(tmp_path, monkeypatch):
    """The second erase takes the folder away, and that file with it: a power cut would then be asked about by nobody."""
    base = _plain_library(tmp_path, monkeypatch)
    real, seen, second = crypto_erase._rewrite_plain, [], []

    def pressed_again(rec, **k):
        if second:
            return real(rec, **k)
        second.append(threading.Thread(target=lambda: seen.append(panic.panic_wipe(base, confirm=True))))
        real_erase, erased = crypto_erase.quick_crypto_erase, threading.Event()
        monkeypatch.setattr(crypto_erase, "quick_crypto_erase", lambda **kw: (real_erase(**kw), erased.set())[0])
        second[0].start()
        until = time.monotonic() + 20
        while not (erased.is_set() and wipe_marker._OVERWRITES == 2 and wipe_marker.says_deleted(base)) and time.monotonic() < until:
            time.sleep(0.02)
        seen.append((erased.is_set(), wipe_marker.says_deleted(base)))
        return real(rec, **k)

    monkeypatch.setattr(crypto_erase, "_rewrite_plain", pressed_again)
    report = panic.panic_wipe(base, confirm=True)
    second[0].join(60)
    assert seen[0] == (True, "plain")
    assert seen[1]["plaintext_store"]["state"] == "first_page", "and the second never says that the library is overwritten"
    assert report["plaintext_store"]["state"] == "overwritten" and not base.exists()


@pytest.mark.skipif(os.name == "nt", reason="as above")
def test_from_the_deleted_library_to_the_end_of_its_overwrite_there_is_no_moment_that_leaves_nothing(tmp_path, monkeypatch):
    """The logs' own overwrite, the walk over the other files, and what is closed and cleared between the erase and the overwrite: each can be long, or be where it ends."""
    base, seen = _plain_library(tmp_path, monkeypatch), {}

    def look(module, name):
        real = getattr(module, name)

        def looked(*a, **k):
            seen.setdefault(name, wipe_marker.says_deleted(base))
            return real(*a, **k)

        monkeypatch.setattr(module, name, looked)

    look(crypto_erase, "_take_record")  # just before the library's logs
    look(crypto_erase, "_files_under")
    look(panic, "_tidy_after_erase")
    look(panic, "_dispose_after_erase")
    report = panic.panic_wipe(base, confirm=True)
    assert seen == dict.fromkeys(("_take_record", "_files_under", "_tidy_after_erase", "_dispose_after_erase"), "plain")
    assert report["plaintext_store"]["state"] == "overwritten" and not base.exists()


@pytest.mark.skipif(os.name == "nt", reason="as above")
def test_a_library_whose_encryption_cannot_be_told_is_asked_about_too_and_never_called_unencrypted(tmp_path, monkeypatch):
    base, seen = _plain_library(tmp_path, monkeypatch), []
    with (base / "open_omniscience.db").open("r+b") as f:
        f.write(b"a damaged header")
    real = crypto_erase._files_under
    monkeypatch.setattr(crypto_erase, "_files_under", lambda *a, **k: (seen.append(wipe_marker.says_deleted(base)), real(*a, **k))[1])
    rewrite = crypto_erase._rewrite_plain

    def cut(rec, **k):
        seen.append(wipe_marker.says_deleted(base))
        raise SystemExit

    monkeypatch.setattr(crypto_erase, "_rewrite_plain", cut)
    with pytest.raises(SystemExit):
        panic.panic_wipe(base, confirm=True)
    assert set(seen) == {"unknown"}
    monkeypatch.setattr(crypto_erase, "_rewrite_plain", rewrite)
    report = panic.panic_wipe(base, confirm=True)
    said = crypto_erase.plaintext_store_sentences(report)
    assert said[0] == crypto_erase.PLAIN_STORE_STATE_UNKNOWN["first_page"] and not base.exists()


def _wiki_beside(tmp_path, monkeypatch, *, library: str):
    """``library`` "plain", or "none": nothing here needs the encryption driver, and a wipe with no library takes the same steps for the other databases."""
    base = _plain_library(tmp_path, monkeypatch)
    shutil.copy(base / "open_omniscience.db", base / "wiki.db")
    if library == "none":
        (base / "open_omniscience.db").unlink()
    return base


@pytest.mark.skipif(os.name == "nt", reason="there the overwrite comes before the file is deleted, and before the wipe's own file goes")
@pytest.mark.parametrize("library", ["none", "plain"])
def test_a_wipe_cut_while_it_overwrites_a_separate_database_is_asked_about_and_names_that_one(tmp_path, monkeypatch, library):
    """Row 1610's overwrite comes after everything else, for minutes on a large one; what it says is never said of the library."""
    base, seen, real = _wiki_beside(tmp_path, monkeypatch, library=library), [], crypto_erase._finish_separate

    def cut(*a, **k):
        seen.append((wipe_marker.on_disk(base), wipe_marker.says_separate(base)))
        raise SystemExit

    monkeypatch.setattr(crypto_erase, "_finish_separate", cut)
    with pytest.raises(SystemExit):
        panic.panic_wipe(base, confirm=True)
    assert seen == [(True, {"wiki.db": "plain"})] and wipe_marker.says_separate(base) == {"wiki.db": "plain"}
    assert wipe_marker.says_deleted(base) == ("plain" if library == "plain" else None)
    assert "by" not in json.loads((base / NAME).read_bytes())

    monkeypatch.setattr(crypto_erase, "_finish_separate", real)
    report = panic.panic_wipe(base, confirm=True)  # "Finish the wipe"
    (one,) = report["separate_stores"]
    assert (one["store"], one["state"], one["reason"], one["deleted"]) == ("wiki.db", "not_overwritten", "stopped", True)
    assert any(line.startswith("wiki.db:") and "overwritten in full" not in line for line in crypto_erase.separate_store_sentences(report))
    assert not any("first page" in line for line in crypto_erase.separate_store_sentences(report)), "no write is claimed that may never have been made"
    if library == "none":
        assert not report.get("plaintext_store"), "the library was never there: nothing is said of it"
    assert not base.exists()


@pytest.mark.skipif(os.name == "nt", reason="as above")
def test_from_the_deleted_separate_database_to_the_end_of_its_overwrite_the_file_names_it(tmp_path, monkeypatch):
    base, seen = _wiki_beside(tmp_path, monkeypatch, library="none"), {}

    def look(module, name):
        real = getattr(module, name)

        def looked(*a, **k):
            seen.setdefault(name, wipe_marker.says_separate(base))
            return real(*a, **k)

        monkeypatch.setattr(module, name, looked)

    look(panic, "_tidy_after_erase")
    look(panic, "_dispose_after_erase")
    look(crypto_erase, "_finish_separate")
    report = panic.panic_wipe(base, confirm=True)
    assert seen == dict.fromkeys(("_tidy_after_erase", "_dispose_after_erase", "_finish_separate"), {"wiki.db": "plain"})
    assert [st["state"] for st in report["separate_stores"]] == ["overwritten"] and not base.exists()


@pytest.mark.skipif(os.name == "nt", reason="as above")
def test_a_separate_database_behind_a_link_is_named_in_the_data_folder_from_its_deletion_on(tmp_path, monkeypatch):
    base, away, seen = _wiki_beside(tmp_path, monkeypatch, library="none"), tmp_path / "other drive", []
    away.mkdir()
    os.replace(base / "wiki.db", away / "pages.db")
    (base / "wiki.db").symlink_to(away / "pages.db")
    real = crypto_erase._files_under
    monkeypatch.setattr(crypto_erase, "_files_under", lambda *a, **k: (seen.append(wipe_marker.says_separate(base)), real(*a, **k))[1])
    report = panic.panic_wipe(base, confirm=True)
    assert seen and seen[-1] == {"wiki.db": "plain"}
    assert [(st["state"], st["deleted"]) for st in report["separate_stores"]] == [("overwritten", True)] and list(away.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="as above")
@pytest.mark.parametrize("by", ["a link", "DATABASE_URL"])
def test_a_library_outside_the_data_folder_is_said_there_from_its_deletion_on(tmp_path, monkeypatch, by):
    """The walk over the other files can take hours: a wipe cut in it was asked about, and its end said nothing of the library."""
    base, away = _plain_library(tmp_path, monkeypatch), tmp_path / "other drive"
    away.mkdir()
    db = base / "open_omniscience.db"
    os.replace(db, away / db.name)
    if by == "a link":
        db.symlink_to(away / db.name)
    else:
        resolve = crypto_erase._resolve  # given a folder it takes the library in it; the app itself gives none
        monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**resolve(d), "main_db": away / db.name})
    real = crypto_erase._files_under

    def cut(*a, **k):
        if not (away / db.name).exists():
            raise SystemExit
        return real(*a, **k)

    monkeypatch.setattr(crypto_erase, "_files_under", cut)
    with pytest.raises(SystemExit):
        panic.panic_wipe(base, confirm=True)
    assert wipe_marker.says_deleted(base) == "plain" and not (away / NAME).exists()
    monkeypatch.setattr(crypto_erase, "_files_under", real)
    report = panic.panic_wipe(base, confirm=True)
    assert (report["plaintext_store"]["state"], report["plaintext_store"]["deleted"]) == ("first_page", True)


def test_one_that_cannot_be_overwritten_is_named_with_one_that_still_is(monkeypatch):
    def rec(state, *, deleted=True, form="plain"):
        return {"state": state, "deleted": deleted, "form": form}

    pending = [("wiki.db", rec(None), True, [], {"wiki.db"}), ("pages.db", rec("not_overwritten", form=None), False, [], {"law.db"}),
               ("osm.db", rec("overwritten"), True, [], set()), ("medical.db", rec("not_overwritten", deleted=False), False, [], set())]
    monkeypatch.setitem(crypto_erase._SEPARATE_PENDING, 9001, pending)
    assert crypto_erase.separate_rewrite_ahead(9001) == {"wiki.db": "plain", "law.db": "unknown"}
    monkeypatch.setitem(crypto_erase._SEPARATE_PENDING, 9001, pending[1:])
    assert crypto_erase.separate_rewrite_ahead(9001) == {}, "nothing is overwritten any more: the file is not put back"
    monkeypatch.setitem(crypto_erase._PLAIN_PENDING, 9001, (rec(None), True))
    assert crypto_erase.separate_rewrite_ahead(9001) == {"law.db": "unknown"}, "the library still is, and that can take long"


def test_what_the_file_says_adds_up_and_only_names_the_app_s_own_databases(tmp_path):
    assert wipe_marker.write(tmp_path)
    wipe_marker.separate_deleted(tmp_path, "wiki.db")
    assert wipe_marker.says_deleted(tmp_path) is None and wipe_marker.says_separate(tmp_path) == {"wiki.db": "plain"}
    wipe_marker.library_deleted(tmp_path, unknown=True)
    wipe_marker.separate_deleted(tmp_path, "custody_log.db", unknown=True)
    wipe_marker.separate_deleted(tmp_path, "../notes.db")
    assert wipe_marker.says_deleted(tmp_path) == "unknown"
    assert wipe_marker.says_separate(tmp_path) == {"custody_log.db": "unknown", "wiki.db": "plain"}
    assert json.loads((tmp_path / NAME).read_bytes())["by"] == own_mark()
    for separate in ({"wiki.db": "gone"}, {"x.db": "plain"}, {"wiki.db": ["plain"]}, ["wiki.db"], "wiki.db", None):
        (tmp_path / NAME).write_text(json.dumps({"v": 1, "separate": separate}), encoding="utf-8")
        assert wipe_marker.says_separate(tmp_path) == {}, separate


def test_the_names_the_file_may_hold_are_every_database_kept_apart():
    from src.versioned import lanes

    assert set(wipe_marker.SEPARATE) == {"custody_log.db", *(lane.filename for lane in lanes._SPECS.values())}


@pytest.mark.parametrize("planted", ["link", "second name", "pipe"])
def test_what_has_its_name_is_not_written_when_the_library_goes(tmp_path, planted):
    mine = tmp_path / "mine.txt"
    mine.write_text("a file of the person's", encoding="utf-8")
    p = tmp_path / NAME
    try:
        p.symlink_to(mine) if planted == "link" else os.link(mine, p) if planted == "second name" else os.mkfifo(p)
    except (OSError, AttributeError):
        pytest.skip("not here")
    wipe_marker.library_deleted(tmp_path)
    assert mine.read_text(encoding="utf-8") == "a file of the person's"


@pytest.mark.skipif(os.name == "nt", reason="as above")
def test_a_wipe_of_an_unencrypted_library_that_ends_leaves_nothing(tmp_path, monkeypatch):
    base = _plain_library(tmp_path, monkeypatch)
    report = panic.panic_wipe(base, confirm=True)
    assert report["plaintext_store"]["state"] == "overwritten" and report["removed"] is True and not report.get("folder_back")
    assert not base.exists()


@pytest.mark.parametrize("shared", [False, True], ids=["its own folder", "a shared folder"])
def test_a_wipe_cut_in_the_middle_leaves_the_file(tmp_path, monkeypatch, shared):
    base = _folder(tmp_path, shared=shared)

    def cut(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(crypto_erase, "_shaped_settle", cut)
    with pytest.raises(KeyboardInterrupt):
        panic.panic_wipe(base, confirm=True)
    assert wipe_marker.on_disk(base)


_CUT_ON_A_DRIVE = """
import os, sys
from pathlib import Path
from src.safety import data_volume, wipe_marker
base = Path(os.environ["OO_DATA_DIR"])
(base / "wiki_dumps").mkdir(parents=True)
(base / "wiki_dumps" / "big.bz2").write_bytes(b"w" * 100_000)
os.environ["OO_DATA_VOLUME_ID"] = data_volume.write_marker(base)
def cut(*_a):
    print(data_volume.probe()["state"], wipe_marker.on_disk(base), flush=True)
    os._exit(9)
data_volume.recorded_elsewhere = cut  # asked just before the drive's id is forgotten
from src.safety import panic_wipe
panic_wipe(confirm=True)
"""


def test_a_wipe_cut_on_a_marked_drive_still_finds_the_drive(tmp_path):
    """Its marker used to be overwritten before the app forgot the drive: cut between the two, the next start waited for a drive that was there, and asked nothing."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OO_", "DATABASE_URL"))}
    env |= {"OO_DATA_DIR": str(tmp_path / "data"), "OO_AUDIT_DIR": str(tmp_path / "logs"), "OO_AUDIT_EARLIER_DIR": str(tmp_path / "logs"), "PYTHONPATH": str(_ROOT)}
    r = subprocess.run([sys.executable, "-c", _CUT_ON_A_DRIVE], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert r.returncode == 9 and r.stdout.split() == ["ok", "True"], r.stdout + r.stderr


_BACK_AFTER_THE_LOOK = """
import json, os
from pathlib import Path
from src.paths import erase_owned
from src.safety import crypto_erase, data_volume, panic_wipe, wipe_marker
base, away = Path(os.environ["OO_DATA_DIR"]), Path(os.environ["OO_DATA_DIR"] + ".away")
(base / "keys").mkdir(parents=True)
os.environ["OO_DATA_VOLUME_ID"] = data_volume.write_marker(base)
assert wipe_marker.write(base, deleted=True)  # an earlier wipe was cut while it overwrote the deleted library
base.rename(away)
looks, real = [], crypto_erase._drive_state
def state(b):
    looks.append(1)
    if len(looks) > 1:
        return real(b)
    with erase_owned():  # the drive comes back by itself, not through this process
        away.rename(base)  # it is back right after the first look
    return "absent"
crypto_erase._drive_state = state
print(json.dumps(panic_wipe(confirm=True).get("plaintext_store")))
"""


def test_a_drive_that_comes_back_still_says_what_an_earlier_wipe_left_unwritten(tmp_path):
    """What that wipe's file said was read before the drive was there, and the file was then written again without it: nobody was told."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OO_", "DATABASE_URL"))}
    env |= {"OO_DATA_DIR": str(tmp_path / "data"), "OO_AUDIT_DIR": str(tmp_path / "logs"), "OO_AUDIT_EARLIER_DIR": str(tmp_path / "logs"), "PYTHONPATH": str(_ROOT)}
    r = subprocess.run([sys.executable, "-c", _BACK_AFTER_THE_LOOK], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    store = json.loads(r.stdout.strip().splitlines()[-1])
    assert store and (store["state"], store["reason"], store["deleted"]) == ("first_page", "stopped", True)


def test_a_wipe_of_what_is_off_a_missing_drive_writes_nothing(tmp_path, monkeypatch):
    wrote: list[Path] = []
    monkeypatch.setattr(wipe_marker, "write", wrote.append)
    monkeypatch.setattr(crypto_erase, "_drive_state", lambda base: "absent")
    monkeypatch.setattr(crypto_erase, "_pin_drive", lambda base: 0)
    monkeypatch.setattr(panic, "_close_database_now", lambda: (_ for _ in ()).throw(RuntimeError("far enough")))
    monkeypatch.setattr(crypto_erase, "_latch", lambda base: None)
    with pytest.raises(RuntimeError, match="far enough"):
        panic.panic_wipe(confirm=True)
    assert wrote == []


# -- the start that finds it ------------------------------------------------------------------------------------------


def test_the_gate_lets_only_the_two_answers_through():
    assert "wipe-unfinished" in LOCKED_STATES
    assert allowed_while_locked(KEEP_WHAT_IS_LEFT, "wipe-unfinished")
    for state in LOCKED_STATES:
        assert allowed_while_locked(KEEP_WHAT_IS_LEFT, state) is (state == "wipe-unfinished")
        assert all(allowed_while_locked(p, state) for p in ALLOWED_EXACT_WHILE_LOCKED)
    for other in (KEEP_WHAT_IS_LEFT + "/", "/api/articles", "/api/system/network", "/api/system/data-location", "/api/system/encrypt-at-start/skip"):
        assert not allowed_while_locked(other, "wipe-unfinished"), other


_CHILD = """
import json, os, sys
from pathlib import Path
data, action = Path(os.environ["OO_DATA_DIR"]), sys.argv[1]
from fastapi.testclient import TestClient
from src.api.main import app
from src.api import main as app_main
from src.safety import wipe_marker
out = {}
B = "http://127.0.0.1:8000"
with TestClient(app, base_url=B) as c:
    state = lambda: c.get("/api/system/lock-state").json()["state"]
    out["state"] = state()
    out["articles"] = c.get("/api/articles").status_code
    out["home"] = c.get("/", follow_redirects=False).headers.get("location")
    here = {"Origin": B, "X-OO-Action-Token": c.get("/api/legal/action-token").json()["token"]}
    keep = "/api/system/wipe-unfinished/keep"
    out["refused"] = [c.post(keep, headers={"Origin": B}).status_code, c.post(keep, headers={**here, "Origin": "http://elsewhere.example"}).status_code]
    out["still"] = (data / wipe_marker.MARKER_NAME).exists()
    if action == "unlock":
        r = c.post("/api/system/unlock", headers=here, json={"passphrase": os.environ["TRIED"]})
        out["answer"], out["after"] = r.status_code, state()
    if action == "wait":
        r = c.get("/api/system/lock-state").json()
        out["wipe"] = [r["wipe"], r["wipe_pid"]]
        out["answers"] = [c.post(p, headers=here, json=j).json() for p, j in ((keep, None), ("/api/safety/panic/confirmed", None),
            ("/api/safety/uninstall", {"confirm": True, "mode": "secure"}), ("/api/legal/decline", {"confirm": True, "word": "UNINSTALL"}),
            ("/api/system/unlock", {"passphrase": "x"}))]
        out["there"] = (data / wipe_marker.MARKER_NAME).exists()
        import psutil
        out["runs"] = psutil.pid_exists(int(os.environ["AT_IT"]))
        (data / wipe_marker.MARKER_NAME).unlink()  # it has ended
        out["then"] = [c.get("/api/system/lock-state").json()["wipe"], c.post(keep, headers=here).status_code, c.get("/api/articles").status_code]
    if action == "keep":
        r = c.post(keep, headers=here)
        out["answer"], out["after"] = r.status_code, state()
        out["articles_after"] = c.get("/api/articles").status_code
        out["again"] = c.post(keep, headers=here).status_code
        out["there"] = (data / wipe_marker.MARKER_NAME).exists()
    if action == "finish":
        r = c.post("/api/safety/panic/confirmed", headers=here)
        out["answer"], out["after"] = r.status_code, state()
        out["articles_after"] = c.get("/api/articles").status_code
        out["wipe"] = c.get("/api/system/lock-state").json()["wipe"]
        out["kept"] = c.post(keep, headers=here).status_code
print("RESULT " + json.dumps(out))
"""


def _start(tmp_path: Path, action: str, **env: str) -> dict:
    data, home = tmp_path / "data", tmp_path / "home"
    home.mkdir(exist_ok=True)
    script = tmp_path / "child.py"
    script.write_text(_CHILD, encoding="utf-8")
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("OO_", "DATABASE_URL"))}
    clean |= {"OO_DATA_DIR": str(data), "OO_NO_SCHEDULER": "1", "OO_AUTOSEED": "0", "OO_LLM_AUTOSTART": "0", "OO_STORAGE_GUARD": "0", "OO_AUDIT_DIR": str(tmp_path / "logs"),
              "OO_AUDIT_EARLIER_DIR": str(tmp_path / "logs"), "PYTHONPATH": str(_ROOT), "HOME": str(home)} | env
    run = subprocess.run([sys.executable, str(script), action], env=clean, capture_output=True, text=True, encoding="utf-8", timeout=300, cwd=_ROOT)
    line = next((ln for ln in run.stdout.splitlines() if ln.startswith("RESULT ")), None)
    assert line, run.stdout[-3000:] + run.stderr[-3000:]
    return json.loads(line.removeprefix("RESULT "))


def test_a_start_that_finds_it_opens_nothing_and_either_answer_ends_the_question(tmp_path):
    (tmp_path / "data").mkdir()
    plain = {"OO_DB_PLAINTEXT": "1"}
    first = _start(tmp_path, "look", **plain)
    assert first["state"] == "unlocked-plaintext" and first["articles"] == 200  # an ordinary start, which makes the library
    wipe_marker.write(tmp_path / "data")
    kept = _start(tmp_path, "keep", **plain)
    assert (kept["state"], kept["articles"], kept["home"]) == ("wipe-unfinished", 503, "/unlock")
    assert kept["refused"] == [403, 403] and kept["still"] is True
    assert (kept["answer"], kept["after"], kept["articles_after"], kept["again"], kept["there"]) == (200, "unlocked-plaintext", 200, 409, False)
    assert (tmp_path / "data" / "open_omniscience.db").exists(), "keeping erases nothing"
    wipe_marker.write(tmp_path / "data")
    asked = _start(tmp_path, "look", **plain)
    assert asked["state"] == "wipe-unfinished" and (tmp_path / "data" / "open_omniscience.db").exists(), "not answered: nothing is erased, and it is asked again"
    done = _start(tmp_path, "finish", **plain)
    assert (done["state"], done["answer"]) == ("wipe-unfinished", 200)
    assert (done["after"], done["articles_after"]) == ("wipe-unfinished", 503), "the wiped app opens nothing any more"
    assert (done["wipe"], done["kept"]) == ("ended", 409), "and asks nothing any more"
    left = [p for p in (tmp_path / "data").rglob("*") if p.is_file()] if (tmp_path / "data").exists() else []
    assert left == []


def test_a_locked_library_is_asked_about_first_and_then_locked_as_before(tmp_path):
    from tests.test_wipe_while_locked_row1034 import have_driver

    if not have_driver():
        pytest.skip("sqlcipher3 not installed")
    (tmp_path / "data").mkdir()
    assert _start(tmp_path, "look", OO_DB_PASSPHRASE="a long enough one")["state"] == "unlocked-encrypted"
    wipe_marker.write(tmp_path / "data")
    tried = _start(tmp_path, "unlock", TRIED="a long enough one")  # a lock page left open from before the start
    assert (tried["state"], tried["answer"], tried["after"]) == ("wipe-unfinished", 409, "wipe-unfinished")
    kept = _start(tmp_path, "keep")
    assert (kept["state"], kept["answer"], kept["after"], kept["articles_after"]) == ("wipe-unfinished", 200, "locked", 503)
    wipe_marker.write(tmp_path / "data")
    kept = _start(tmp_path, "keep", OO_DB_PASSPHRASE="a long enough one")  # a start that has the passphrase asks too
    assert (kept["state"], kept["after"], kept["articles_after"]) == ("wipe-unfinished", "unlocked-encrypted", 200)


# -- the stop ---------------------------------------------------------------------------------------------------------

_SERVER = """
import sys, time
import uvicorn
import src.api.main as main, src.safety as safety
from src.api.database import install_stop_signal_cleanup
from src.ingest import activate_kill_switch
activate_kill_switch()
port, said, lasts = int(sys.argv[1]), sys.argv[2], float(sys.argv[3])
def say(x):
    with open(said, "a", encoding="utf-8") as f:
        f.write(x + "\\n")
def stand_in(*, confirm):
    say("began"); time.sleep(lasts); say("ended")
    return {"files_wiped": 0, "files_seen": 0, "data_dir": "x", "limit": ""}
safety.panic_wipe = stand_in
install_stop_signal_cleanup()
uvicorn.run(main.app, host="127.0.0.1", port=port, timeout_graceful_shutdown=1, loop="asyncio", log_level="critical")
"""


class _Server:
    script_name, source = "server.py", _SERVER

    def __init__(self, tmp_path: Path, lasts: float) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.said = tmp_path / "said.txt"
        self.said.touch()
        script = tmp_path / self.script_name
        script.write_text(self.source, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OO_", "DATABASE_URL"))}
        env |= {"OO_DATA_DIR": str(tmp_path / "data"), "OO_NO_SCHEDULER": "1", "OO_AUTOSEED": "0", "OO_LLM_AUTOSTART": "0", "OO_DB_PLAINTEXT": "1", "OO_AUDIT_DIR": str(tmp_path / "logs"),
                "OO_AUDIT_EARLIER_DIR": str(tmp_path / "logs"), "PYTHONPATH": str(_ROOT), "HOME": str(tmp_path)}
        self.out = (tmp_path / "out.txt").open("w+", encoding="utf-8")
        self.process = subprocess.Popen([sys.executable, str(script), str(self.port), str(self.said), str(lasts)], env=env, cwd=_ROOT, stdout=self.out, stderr=self.out)
        deadline = time.monotonic() + 120
        while True:
            try:
                self.token = json.loads(self.ask("GET", "/api/legal/action-token")[1])["token"]
                return
            except OSError:
                assert self.process.poll() is None and time.monotonic() < deadline, (tmp_path / "out.txt").read_text(encoding="utf-8")[-3000:]
                time.sleep(0.2)

    def ask(self, method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
        here = f"http://127.0.0.1:{self.port}"
        headers = {"Origin": here, "Content-Type": "application/json", "X-OO-Action-Token": getattr(self, "token", "")}
        req = urllib.request.Request(here + path, method=method, headers=headers, data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 - this computer
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def began(self) -> None:
        deadline = time.monotonic() + 30
        while "began" not in self.said.read_text(encoding="utf-8"):
            assert time.monotonic() < deadline
            time.sleep(0.05)

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(30)
        self.out.close()


@pytest.mark.skipif(os.name == "nt", reason="a stop signal there is a hard kill")
def test_a_stop_signal_waits_for_the_wipe(tmp_path):
    import threading

    server = _Server(tmp_path, 4)
    try:
        def wipe() -> None:
            with contextlib.suppress(OSError):  # the answer is lost with the server's grace; the page says so without calling it a failure
                server.ask("POST", "/api/safety/panic/confirmed")

        asker = threading.Thread(target=wipe, daemon=True)
        asker.start()
        server.began()
        server.process.send_signal(signal.SIGTERM)
        server.process.wait(60)
        asker.join(30)
        assert server.said.read_text(encoding="utf-8").split() == ["began", "ended"]
        assert "The emergency wipe is still erasing." in (tmp_path / "out.txt").read_text(encoding="utf-8")
    finally:
        server.close()


def test_the_power_button_pressed_during_a_wipe_stops_the_app_after_it_and_the_wipe_is_answered(tmp_path):
    import threading

    server = _Server(tmp_path, 3)
    got: list[int] = []
    try:
        asker = threading.Thread(target=lambda: got.append(server.ask("POST", "/api/safety/panic/confirmed")[0]), daemon=True)
        asker.start()
        server.began()
        status, body = server.ask("POST", "/api/system/shutdown", {"confirm": True})
        said = json.loads(body)
        assert status == 200 and said["wiping"] is True and said["detail"] == "The emergency wipe is still erasing. The app closes when it has finished."
        asker.join(60)
        assert got == [200]
        server.process.wait(60)
        assert server.said.read_text(encoding="utf-8").split() == ["began", "ended"]
    finally:
        server.close()


def test_without_a_wipe_the_power_button_is_what_it_was(monkeypatch):
    import src.safety.shutdown as shutdown
    from src.api.system import ShutdownBody, system_shutdown

    monkeypatch.setattr(shutdown, "request_shutdown", lambda *, confirm: {"ok": confirm})
    assert not control_lane.wiping()
    assert system_shutdown(ShutdownBody(confirm=True)) == {"ok": True}


# -- the pages --------------------------------------------------------------------------------------------------------


def test_the_question_and_its_two_answers_are_on_the_locked_page_and_nothing_presses_them():
    html = (_ROOT / "src/static/unlock.html").read_text(encoding="utf-8")
    view = html[html.index('<div id="view-wipe-unfinished"'):html.index('<div id="view-create"')]
    assert "An emergency wipe did not finish. Finish it?" in view and 'class="hidden"' in view
    assert 'id="wu-finish"' in view and 'id="wu-keep"' in view
    ask = view[view.index('<div id="wu-ask">'):view.index('<div id="wu-told"')]
    assert 'id="wu-finish"' in ask and 'id="wu-keep"' in ask, "hidden with the question while a wipe still runs, and once it has ended"
    js = (_ROOT / "src/static/unlock.js").read_text(encoding="utf-8")
    assert js.count("wipeFinish(") == 2 and js.count("wipeKeep(") == 2 and js.count("lockPanic(") == 3  # each defined once and called from its own click; the question's goes through the wipe's own confirmations
    assert js.index('s.state === "wipe-unfinished"') < js.index('s.state === "fresh"')


@pytest.mark.skipif(not __import__("shutil").which("node"), reason="node is not installed")
def test_the_page_shows_the_question_only_when_nothing_erases_and_follows_the_wipe_to_its_end():
    from tests.test_wipe_while_locked_row1034 import function_source, node_file

    js = (_ROOT / "src/static/unlock.js").read_text(encoding="utf-8")
    prog = """
const els = {}; const $ = (id) => els[id] ||= { textContent: "", hidden: false, classList: { toggle(_c, on) { els[id].hidden = on; } } };
const t = (s) => s, tfl = (s, v) => s.replace("{pid}", v.pid);
let polls = 0, tick = null, reloaded = 0, answer = null; let _wipePoll = null;
const setInterval = (fn) => { polls += 1; tick = fn; return 7; }, clearInterval = () => { tick = null; };
const fetch = async () => ({ json: async () => answer }), location = { reload() { reloaded += 1; } };
async """ + function_source(js, "wipePhase").removeprefix("async ") + """
const shown = () => [$("wu-ask").hidden, $("wu-told").hidden, $("wu-told-head").textContent, $("wu-told-line").textContent, !!tick, polls];
(async () => {
  const out = [], S = (wipe, pid) => ({ state: "wipe-unfinished", wipe, wipe_pid: pid });
  await wipePhase(S("asked", null)); out.push(shown());
  await wipePhase(S("running", 41)); out.push(shown());
  answer = S("ended", null); tick(); await new Promise((r) => setImmediate(r)); await new Promise((r) => setImmediate(r)); out.push(shown());
  answer = S("gone", null); await wipePhase(); out.push(shown());
  answer = S("asked", null); await wipePhase(); out.push(shown());  // it was cut after all
  answer = { state: "locked" }; await wipePhase(); out.push(reloaded);
  process.stdout.write(JSON.stringify(out));
})();
"""
    run = subprocess.run(["node", node_file(prog)], capture_output=True, text=True, timeout=60, check=True, encoding="utf-8")
    asked, running, ended, gone, cut, reloaded = json.loads(run.stdout)
    assert asked[:2] == [False, True] and asked[4] is False
    assert running == [True, False, "An emergency wipe is still running.",
                       "Process 41 of the app is still erasing. Nothing has been opened here. This page changes when the wipe has ended, or when that copy of the app is closed.", True, 1]
    assert ended == [True, False, "The emergency wipe has ended.", "Close this app and start it again to use it.", True, 1]
    assert gone[:3] == [True, False, "The data folder is not there any more."] and "or its drive is disconnected" in gone[3]
    assert cut[:2] == [False, True] and cut[4] is False and reloaded == 1


def test_the_terminal_panel_says_which_of_the_three_it_is():
    from src.tui import panel

    def said(wipe: str) -> str:
        return panel._lock_text(panel.Snapshot(lock_state="wipe-unfinished", wipe=wipe))[0]

    assert said("running") == "An emergency wipe is still running."
    assert said("ended") == "The emergency wipe has ended. Close this app and start it again to use it."
    assert said("gone") == "The data folder is not there any more."
    assert said("asked") == said("") == "Waiting for an answer in the UI: an emergency wipe did not finish. Nothing is open until then."


def test_a_drive_that_comes_back_during_a_wipe_restarts_the_app_after_it(monkeypatch):
    from src.safety import data_volume

    done: list[str] = []
    ended = threading.Event()
    monkeypatch.setattr(data_volume.time, "sleep", lambda s: None)
    monkeypatch.setattr(control_lane, "finish_wipes", lambda: done.append("the wipe"))
    monkeypatch.setattr(data_volume, "_stop_jobs_before_restart", lambda: done.append("jobs"))
    monkeypatch.setattr(data_volume, "_reap", lambda: None)
    monkeypatch.setattr(data_volume, "_restart_process", lambda: (done.append("restart"), ended.set()))
    data_volume._restart_after_reconnect()
    assert ended.wait(20) and done == ["the wipe", "jobs", "restart"]


def test_a_folder_out_of_reach_is_never_said_to_be_wiped(tmp_path, monkeypatch):
    """An unplugged drive takes the file out of sight as a finished wipe does."""
    base = tmp_path / "drive" / "data"
    base.mkdir(parents=True)
    monkeypatch.setenv("OO_DATA_DIR", str(base))
    wipe_marker.write(base)
    assert wipe_marker.asked() and wipe_marker.phase() == "asked"
    for seen in (False, True):  # another process's wipe was under way, or not
        monkeypatch.setattr(wipe_marker, "_SEEN_RUNNING", seen)
        (tmp_path / "drive").rename(tmp_path / "unplugged")
        assert wipe_marker.phase() == "gone"
        (tmp_path / "unplugged").rename(tmp_path / "drive")
        assert wipe_marker.phase() == "asked"
    monkeypatch.setattr(wipe_marker, "_OWN_MOUNT", True)  # the folder was the top of its own drive: an empty mount point stays behind
    (base / NAME).unlink()
    assert wipe_marker.phase() == "gone"
    monkeypatch.setattr(wipe_marker, "_OWN_MOUNT", False)
    assert wipe_marker.phase() == "ended"
    monkeypatch.setattr(wipe_marker, "_DEVICE", os.stat(base).st_dev + 1)  # it was below the top of a drive: the empty mount point above it stays
    assert wipe_marker.phase() == "gone"
    monkeypatch.setattr(wipe_marker, "_DEVICE", os.stat(base).st_dev)
    assert wipe_marker.phase() == "ended"
    monkeypatch.setattr(crypto_erase, "_drive_state", lambda b: "absent")
    assert wipe_marker.phase() == "gone"


@pytest.mark.parametrize(("report", "phase"), [({}, "ended"), ({"drive_absent": True}, "gone"), ({"drive_lost": True}, "gone")])
def test_a_wipe_that_did_not_reach_its_drive_has_not_ended_anything(tmp_path, monkeypatch, report, phase):
    base = tmp_path / "drive" / "data"
    monkeypatch.setenv("OO_DATA_DIR", str(base))
    base.mkdir(parents=True)
    wipe_marker.write(base)
    assert wipe_marker.asked()
    monkeypatch.setattr(panic, "_panic_wipe", lambda *a: (shutil.rmtree(base), dict(report))[1])
    panic.panic_wipe(confirm=True)
    assert wipe_marker.phase() == phase


def test_a_wipe_pressed_while_an_unmarked_drive_is_away_has_not_ended_anything(tmp_path, monkeypatch):
    """Nothing tells the erase that such a drive is away: it found nothing, and its report says no more than that."""
    base = tmp_path / "drive" / "data"
    monkeypatch.setenv("OO_DATA_DIR", str(base))
    base.mkdir(parents=True)
    wipe_marker.write(base)
    assert wipe_marker.asked()
    (tmp_path / "drive").rename(tmp_path / "unplugged")
    monkeypatch.setattr(panic, "_panic_wipe", lambda *a: {})
    panic.panic_wipe(confirm=True)
    assert wipe_marker.phase() == "gone"
    (tmp_path / "unplugged").rename(tmp_path / "drive")
    assert wipe_marker.phase() == "asked"
