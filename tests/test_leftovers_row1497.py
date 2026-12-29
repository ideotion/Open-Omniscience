"""Row 1497: what "Encrypt this corpus" leaves unencrypted is found, named, and erased only when the person asks and it is safe."""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("sqlcipher3")

from src.backup import own_net  # noqa: E402
from src.backup.merge import _prune_snapshots, prune_pre_restore_snapshots_by_age  # noqa: E402
from src.database import at_rest_state, connect, encrypt_tool, rebuild, repair  # noqa: E402
from src.safety import leftovers  # noqa: E402
from tests.os_scope import scope_os  # noqa: E402

KEY = "correct horse battery"
WORD = b"READABLEWORD"
OLD = time.time() - 3600


def _db(p: Path, key: str | None = None) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    c = connect.connect(p, key=key, check_same_thread=False) if key else sqlite3.connect(p)
    c.execute("create table articles(t text)")
    c.execute("insert into articles values('READABLEWORD')")
    c.commit()
    c.close()
    os.utime(p, (OLD, OLD))
    return p


@pytest.fixture()
def home(tmp_path, monkeypatch):
    """An encrypted library, its custody log, and the key held, in a data folder of its own."""
    from src import paths
    from src.api import unlock

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("OO_DATA_DIR", str(data))
    for mod in (paths, own_net):
        monkeypatch.setattr(mod, "data_dir", lambda: data)
    main = data / "open_omniscience.db"
    monkeypatch.setattr(unlock, "main_db_path", lambda: main)
    rows = [("corpus", main), ("custody", data / "custody_log.db")]
    monkeypatch.setattr(at_rest_state, "stores", lambda m=None: rows)
    monkeypatch.setattr(connect, "get_passphrase", lambda: KEY)
    at_rest_state._probed.clear()
    _db(main, KEY)
    _db(data / "custody_log.db", KEY)
    at_rest_state.record_encrypted("corpus")  # as the encryption does, once it has read each back
    at_rest_state.record_encrypted("custody")
    return data


def _listed(home: Path) -> dict[str, dict]:
    got = leftovers.find()
    assert got["unread"] == 0
    return {f["name"]: f for f in got["files"]}


POSIX = os.name == "posix"


def _erase(f: dict) -> dict:
    return leftovers.erase(f["place"], f["name"], f["id"], lambda: [])


STAMP = "20261224T101112Z"


def test_every_writers_own_name_is_found(home, monkeypatch):
    """Each name is made by the function that names it, so a writer that changes its name fails here."""
    main = home / "open_omniscience.db"
    fresh = home / "plain.db"
    _db(fresh)
    monkeypatch.setattr(at_rest_state, "stores", lambda m=None: [("corpus", main), ("custody", home / "custody_log.db"), ("lane:x", fresh)])
    snapshot = Path(encrypt_tool.encrypt_database(fresh, KEY)["plaintext_snapshot"])
    made = {
        snapshot.name: leftovers.PRE_ENCRYPT,
        repair._damaged_name(main, STAMP).name: leftovers.DAMAGED,
        repair._numbered(main, repair._damaged_name(main, STAMP), 2).name: leftovers.DAMAGED,
        repair._salvage_target(main, STAMP).name: leftovers.REPAIR_WORK,
        rebuild._kept_name(main, STAMP).name: leftovers.PRE_REBUILD,
        rebuild._partial_name(main, STAMP).name: leftovers.REBUILD_WORK,
        encrypt_tool._retired_name(main, STAMP).name: leftovers.REPLACED,
        f"pre-restore-{STAMP}.db": leftovers.PRE_RESTORE,
    }
    for name in made:
        if name != snapshot.name:
            _db(home / name)
    from src.api.database import _BACKUP_DIR_PREFIX
    from src.backup.stream_backup import _TEMP_DIR_PREFIXES
    from src.monitoring.merge_diag import _PROBE_PREFIX

    known = leftovers.FOLDERS + leftovers.DEST_FOLDERS
    assert {connect.SNAPSHOT_WORK_PREFIX, _BACKUP_DIR_PREFIX, _PROBE_PREFIX, *_TEMP_DIR_PREFIXES} <= set(known)
    for prefix in leftovers.FOLDERS:
        _db(home / f"{prefix}abc" / "copy.db")
        made[f"{prefix}abc"] = leftovers.WORK_FOLDER
    got = _listed(home)
    assert {n: f["kind"] for n, f in got.items()} == made
    assert {f["state"] for f in got.values()} == {"plaintext"}
    assert not any(str(home) in json.dumps(f) for f in got.values()), "names only, never a folder's path"


def test_a_backup_cut_short_in_its_own_folder_is_found(home, tmp_path):
    from src.backup.stream_backup import _DESTS_FILE

    drive = tmp_path / "usb"
    _db(drive / ".bak-build-1" / "open_omniscience.db")
    (home / _DESTS_FILE).write_text(json.dumps([str(tmp_path / "unplugged"), str(drive)]), encoding="utf-8")
    f = _listed(home)[".bak-build-1"]
    assert f["place"] == "backup-2" and f["state"] == "plaintext" and f["bytes"] > 0


def test_a_backup_s_private_folder_in_the_data_folder_is_listed_once_and_can_be_erased(home, monkeypatch):
    """An export stages the signing keys and the custody log in the data folder; that folder may also be a remembered destination."""
    from src.backup.stream_backup import _DESTS_FILE

    work = home / ".bak-build-abc123"
    _db(work / "custody_log.db")
    (home / _DESTS_FILE).write_text(json.dumps([str(home)]), encoding="utf-8")
    monkeypatch.setattr(leftovers, "RECENT_S", 0.0)
    got = [f for f in leftovers.find()["files"] if f["name"] == work.name]
    assert [f["place"] for f in got] == ["data"] and got[0]["state"] == "plaintext"
    assert _erase(got[0])["removed"] is True and not work.exists()


def test_an_encrypted_copy_is_not_listed_and_one_that_cannot_be_opened_is(home):
    _db(home / f"pre-encrypt-{STAMP}-open_omniscience.db", KEY)
    _db(home / f"pre-encrypt-{STAMP}-custody_log.db", "another passphrase here")
    (home / f"open_omniscience.db.replaced-{STAMP}").write_bytes(b"\0" * 4096)
    got = _listed(home)
    assert {n: f["state"] for n, f in got.items()} == {
        f"pre-encrypt-{STAMP}-custody_log.db": "unknown", f"open_omniscience.db.replaced-{STAMP}": "unknown"}


def test_the_anchor_book_and_the_keys_are_listed_and_never_erased(home):
    _db(home / "anchors.db")
    keys = home / "keys"
    keys.mkdir()
    (keys / "evidence_ed25519.pem").write_bytes(b"-----BEGIN PRIVATE KEY-----\nMC4C\n-----END PRIVATE KEY-----\n")
    (keys / "custody_ed25519.pem").write_bytes(b"-----BEGIN ENCRYPTED PRIVATE KEY-----\nMC4C\n-----END ENCRYPTED PRIVATE KEY-----\n")
    (keys / "custody_ml_dsa_65.key").write_bytes(b"k" * (1952 + 4032))
    got = _listed(home)
    assert set(got) == {"anchors.db", "evidence_ed25519.pem", "custody_ml_dsa_65.key"}
    before = {n: (home / n if n == "anchors.db" else keys / n).read_bytes() for n in got}
    for n, f in got.items():
        assert f["erase"] is False and f["why"] in (leftovers.KEEP_ANCHORS, leftovers.KEEP_KEY)
        assert _erase(f) == {"removed": False, "name": n, "message": f["why"]}
    assert {n: (home / n if n == "anchors.db" else keys / n).read_bytes() for n in got} == before


@pytest.mark.parametrize("name", [f"pre-encrypt-{STAMP}-open_omniscience.db", f"open_omniscience.damaged-{STAMP}.db",
                                  f"open_omniscience.pre-rebuild-{STAMP}.db", f"open_omniscience.db.replaced-{STAMP}"])
def test_a_copy_goes_overwritten_when_its_database_opens_and_is_whole(home, name):
    p = _db(home / name)
    side = home / (name + "-wal")
    side.write_bytes(WORD * 100)
    fd = os.open(p, os.O_RDONLY) if POSIX else None  # what the disk holds once the name is gone (Windows deletes no open file)
    try:
        library = (home / "open_omniscience.db").read_bytes()
        f = _listed(home)[name]
        assert f["erase"] is True and f["bytes"] == p.stat().st_size + side.stat().st_size
        got = _erase(f)
        assert got["removed"] is True and got["overwritten"] == "whole" and got["note"] == leftovers.LIMIT, got
        assert fd is None or WORD not in os.pread(fd, 1 << 20, 0)
    finally:
        if fd is not None:
            os.close(fd)
    assert not p.exists() and not side.exists() and (home / "open_omniscience.db").read_bytes() == library
    assert _listed(home) == {}


def test_a_copy_is_kept_when_its_own_database_does_not_open_or_is_damaged(home, monkeypatch):
    custody = home / "custody_log.db"
    _db(home / f"pre-encrypt-{STAMP}-custody_log.db")
    f = _listed(home)[f"pre-encrypt-{STAMP}-custody_log.db"]
    monkeypatch.setattr(leftovers, "_store_is_whole", lambda sid, key: False)
    assert _erase(f)["message"] == leftovers.STORE_NOT_WHOLE
    custody.write_bytes(os.urandom(8192))
    at_rest_state._probed.clear()
    f = _listed(home)[f["name"]]
    assert f["erase"] is False and f["why"] == leftovers.STORE_NOT_OPEN and _erase(f)["message"] == leftovers.STORE_NOT_OPEN
    assert (home / f["name"]).exists()


def test_the_check_reads_the_whole_database(home):
    assert leftovers._store_is_whole("corpus", KEY) is True and leftovers._store_is_whole("corpus", "wrong key here") is False
    big = home / "custody_log.db"
    big.unlink()
    c = connect.connect(big, key=KEY, check_same_thread=False)
    c.execute("create table t(x)")
    c.executemany("insert into t values(?)", [(os.urandom(2000).hex(),) for _ in range(100)])
    c.commit()
    c.close()
    raw = bytearray(big.read_bytes())
    raw[len(raw) // 2 : len(raw) // 2 + 64] = b"\x55" * 64
    big.write_bytes(raw)
    assert leftovers._store_is_whole("custody", KEY) is False


def test_nothing_is_offered_while_the_library_is_not_encrypted(home):
    main = home / "open_omniscience.db"
    main.unlink()
    _db(main)
    f0 = _db(home / f"pre-encrypt-{STAMP}-open_omniscience.db")
    assert _listed(home) == {} and f0.exists()  # every file there is as readable as these: no list, and the panel says it is not encrypted
    shutil.copy(home / "custody_log.db", main)  # there, encrypted, and not opening with the held passphrase
    main.write_bytes(os.urandom(8192))
    f = _listed(home)[f0.name]
    assert f["erase"] is False and f["why"] == leftovers.STORE_NOT_OPEN


def test_a_file_put_there_since_the_list_is_refused(home):
    p = _db(home / f"pre-encrypt-{STAMP}-open_omniscience.db")
    f = _listed(home)[p.name]
    p.unlink()
    p.write_bytes(b"someone's own file")
    assert _erase(f)["message"] == leftovers.NOT_THE_FILE and p.read_bytes() == b"someone's own file"
    for bad in ({**f, "place": "library-9"}, {**f, "name": "../" + f["name"]}, {**f, "name": "open_omniscience.db"}, {**f, "id": "é"}):
        assert leftovers.erase(bad["place"], bad["name"], bad["id"], lambda: [])["removed"] is False
    assert p.exists() and (home / "open_omniscience.db").exists()


def test_a_link_a_pipe_or_a_second_name_is_never_written(home, tmp_path):
    mine = tmp_path / "mine.txt"
    mine.write_bytes(WORD)
    (home / f"pre-encrypt-{STAMP}-open_omniscience.db").symlink_to(mine)
    if POSIX:
        os.mkfifo(home / f"open_omniscience.damaged-{STAMP}.db")
    (home / ".restore-x").symlink_to(tmp_path)
    kept = _db(home / f"open_omniscience.pre-rebuild-{STAMP}.db")
    os.link(kept, tmp_path / "second")
    os.symlink(tmp_path, home / "corpus")
    os.symlink(mine, home / "anchors.db")
    got = leftovers.find()  # a link or a pipe under one of the app's names is counted, never silently left out
    assert [f["name"] for f in got["files"]] == [kept.name] and got["unread"] == (5 if POSIX else 4)
    (f,) = got["files"]
    assert f["erase"] is False and f["why"] == leftovers.OTHER_NAME  # no button that could never work
    assert _erase(f)["message"] == leftovers.OTHER_NAME
    assert mine.read_bytes() == WORD and WORD in (tmp_path / "second").read_bytes()


def test_a_file_a_repair_still_needs_or_one_just_written_is_kept(home):
    p = _db(home / f"open_omniscience.damaged-{STAMP}.db")
    note = home / f"open_omniscience.salvage-{STAMP}.db.json"
    note.write_text(json.dumps({"damaged": p.name}), encoding="utf-8")
    assert _listed(home)[p.name]["why"] == leftovers.REPAIR_UNFINISHED
    note.unlink()
    assert _listed(home)[p.name]["erase"] is True
    work = _db(home / f"open_omniscience.rebuild-{STAMP}.db.partial")
    os.utime(work)
    assert _listed(home)[work.name]["why"] == leftovers.RECENT


def test_a_working_folder_goes_with_everything_in_it_and_nothing_a_link_leads_to(home, tmp_path, monkeypatch):
    from src.backup.stream_backup import active_staging

    mine = tmp_path / "mine.txt"
    mine.write_bytes(WORD)
    work = home / ".restore-abc"
    _db(work / "deep" / "inner" / "corpus.db")
    (work / "deep" / "link").symlink_to(mine)
    for p in [*work.rglob("*"), work]:
        if POSIX or not p.is_symlink():
            os.utime(p, (OLD, OLD), **({"follow_symlinks": False} if POSIX else {}))
    if not POSIX:   # a link's own time cannot be set there, and the one made just now would count as a recent change
        monkeypatch.setattr(leftovers, "RECENT_S", 0.0)
    with active_staging(work):
        assert _listed(home)[work.name]["why"] == leftovers.IN_USE
    f = _listed(home)[work.name]
    assert f["erase"] is True and _erase(f)["overwritten"] == "whole"
    assert not work.exists() and mine.read_bytes() == WORD


def test_nothing_is_erased_while_something_runs(home):
    p = _db(home / f"pre-encrypt-{STAMP}-open_omniscience.db")
    f = _listed(home)[p.name]
    assert leftovers.erase(f["place"], f["name"], f["id"], lambda: ["an import"])["message"] == leftovers.BUSY

    def broken():
        raise RuntimeError("cannot say")

    assert leftovers.erase(f["place"], f["name"], f["id"], broken)["message"] == leftovers.BUSY and p.exists()


def test_an_overwrite_that_cannot_be_done_deletes_nothing(home, monkeypatch):
    p = _db(home / f"pre-encrypt-{STAMP}-open_omniscience.db")
    f = _listed(home)[p.name]
    monkeypatch.setattr(own_net, "overwrite_before_delete", lambda *a: own_net.NOT_OVERWRITTEN)
    assert _erase(f)["message"] == leftovers.NOT_OVERWRITTEN and WORD in p.read_bytes()
    assert _listed(home)[p.name]["state"] == "plaintext"


def test_a_stop_inside_the_overwrite_never_reads_as_encrypted(home, monkeypatch):
    p = _db(home / f"pre-encrypt-{STAMP}-open_omniscience.db")

    def stopped(folder, name, held):
        with open(folder.path / name, "r+b") as fh:
            fh.write(os.urandom(4096))
        raise KeyboardInterrupt

    monkeypatch.setattr(own_net, "overwrite_before_delete", stopped)
    with pytest.raises(KeyboardInterrupt):
        _erase(_listed(home)[p.name])
    assert _listed(home)[p.name]["state"] == "plaintext"


# --- the app's own removal of old safety copies (ruled 2026-12-24) ---------------------------------------------------------


def _safety(home: Path, hours: float, seq: int | None, *, key: str | None = None) -> Path:
    made = datetime.now(UTC) - timedelta(hours=hours)
    p = _db(home / made.strftime("pre-restore-%Y%m%dT%H%M%SZ.db"), key)
    if seq is not None:
        rec = own_net.read_record() or {}
        st = p.stat()
        rec[p.name] = {"state": "activated", "file": list(own_net._file_id(st)), "made_ns": int(made.timestamp() * 1e9), "seq": seq}
        rec[own_net.SEQ_KEY] = max(seq, rec.get(own_net.SEQ_KEY, 0))
        (home / own_net.RECORD_NAME).write_text(json.dumps(rec), encoding="utf-8")
    return p


def test_a_copy_made_since_the_last_clean_import_is_never_removed_by_itself(home):
    old = [_safety(home, h, s) for h, s in ((900, 1), (800, 2), (700, 3), (600, 4), (500, 5))]
    assert prune_pre_restore_snapshots_by_age() == [] and _prune_snapshots() == []
    own_net.note_run_verified(3)
    assert sorted(prune_pre_restore_snapshots_by_age()) == sorted(p.name for p in old[:3])
    assert [p.exists() for p in old] == [False, False, False, True, True]
    got = _listed(home)
    assert {got[p.name]["why"] for p in old[3:]} == {own_net.LATEST_UNFINISHED}


def test_a_copy_with_no_record_is_placed_by_the_time_in_its_name(home):
    unrecorded_before, unrecorded_after = _safety(home, 1000, None), _safety(home, 400, None)
    recorded = _safety(home, 600, 1)
    assert prune_pre_restore_snapshots_by_age() == []
    own_net.note_run_verified(1)
    assert sorted(prune_pre_restore_snapshots_by_age()) == sorted([unrecorded_before.name, recorded.name])
    assert unrecorded_after.exists() and own_net.may_be_swept(unrecorded_after.name) is False
    assert own_net.may_be_swept(unrecorded_before.name) is True, "the time stays known after the recorded copy is gone"
    (home / own_net.RECORD_NAME).write_text("{ not json", encoding="utf-8")
    assert own_net.may_be_swept(unrecorded_before.name) is False


def test_an_old_copy_is_overwritten_first_and_a_start_leaves_it_for_later(home, monkeypatch):
    p = _safety(home, 600, 1)
    own_net.note_run_verified(1)
    report: dict[str, list[str]] = {}
    assert prune_pre_restore_snapshots_by_age(overwrite=False, report=report) == [] and report == {"later": [p.name]}
    keep = own_net.overwrite_before_delete
    monkeypatch.setattr(own_net, "overwrite_before_delete", lambda *a: own_net.NOT_OVERWRITTEN)
    report.clear()
    assert prune_pre_restore_snapshots_by_age(report=report) == [] and report == {"kept": [p.name]} and WORD in p.read_bytes()
    monkeypatch.setattr(own_net, "overwrite_before_delete", keep)
    fd = os.open(p, os.O_RDONLY) if POSIX else None
    try:
        assert prune_pre_restore_snapshots_by_age() == [p.name] and (fd is None or WORD not in os.pread(fd, 1 << 20, 0))
    finally:
        if fd is not None:
            os.close(fd)


def test_an_old_copy_proven_encrypted_is_removed_without_an_overwrite(home, monkeypatch):
    src = home / "open_omniscience.db"
    p = _safety(home, 600, None)
    shutil.copy(src, p)
    assert at_rest_state.record_copy(p, src, "corpus") is True
    _safety(home, 500, 1)
    own_net.note_run_verified(1)
    monkeypatch.setattr(own_net, "overwrite_before_delete", lambda *a: pytest.fail("not needed"))
    assert prune_pre_restore_snapshots_by_age(overwrite=False) == [p.name] and not p.exists()


def test_the_names_are_the_app_s_and_nothing_near_them(home):
    for n in (f"pre-encrypt-{STAMP}-notes.db", f"open_omniscience.damaged-{STAMP}.db.txt", "pre-restore-old.db", f"x-pre-encrypt-{STAMP}-open_omniscience.db"):
        _db(home / n)
    assert _listed(home) == {}
    assert all(re.compile(leftovers._for(s, Path("a.db"))) for s in leftovers.SHAPES.values())


# --- the first reads' findings ------------------------------------------------------------------------------------------------
def _work(home: Path, name: str = ".restore-abc") -> Path:
    work = home / name
    _db(work / "b" / "data" / "open_omniscience.db")
    for p in [*work.rglob("*"), work]:
        os.utime(p, (OLD, OLD))
    return work


@pytest.mark.skipif(os.name == "nt", reason="the swap needs a rename under an open folder")
def test_a_folder_swapped_for_a_link_during_the_walk_is_never_followed(home, tmp_path, monkeypatch):
    # S1-1: the walk went by path, so a link put in place of a folder led it into the live library
    work = _work(home)
    f = _listed(home)[work.name]
    before = {p: p.read_bytes() for p in home.glob("*.db")}
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "data").symlink_to(home)
    real, swapped = own_net.Folder.enter, []

    def enter(self, name, want):
        if name == "b":
            swapped.append(name)
            if len(swapped) == 2:  # the first is the list's own look at the folder; this is the erase's
                os.rename(work / "b", tmp_path / "gone")
                os.symlink(tmp_path / "home", work / "b")
        return real(self, name, want)

    monkeypatch.setattr(own_net.Folder, "enter", enter)
    got = _erase(f)
    assert len(swapped) == 2 and got["removed"] is False
    assert {p: p.read_bytes() for p in home.glob("*.db")} == before


def test_a_file_the_app_uses_is_never_overwritten_whatever_name_led_to_it(home):
    # S1-1, the second net: the live files are refused by identity
    used = leftovers._in_use_idents()
    live = home / "open_omniscience.db"
    st = os.lstat(live)
    before = live.read_bytes()
    folder = own_net.Folder(home)
    try:
        assert leftovers._erase_file(folder, live.name, (st.st_dev, st.st_ino), used) == leftovers.NOT_THE_FILE
    finally:
        folder.close()
    assert live.read_bytes() == before


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a pipe")
def test_a_pipe_where_a_note_is_expected_never_holds_the_list(home):
    # S1-2: it waited for ever, with the lock every erase needs
    import threading

    from src.backup.stream_backup import _OWNER_MARKER

    work = _work(home)
    os.mkfifo(work / _OWNER_MARKER)
    os.utime(work, (OLD, OLD))
    p = _db(home / f"open_omniscience.damaged-{STAMP}.db")
    os.mkfifo(home / f"open_omniscience.salvage-{STAMP}.db.json")
    got: list[dict] = []
    t = threading.Thread(target=lambda: got.append(leftovers.find()), daemon=True)
    t.start()
    t.join(30)
    assert got, "the list is still waiting"
    assert {f["name"]: f["why"] for f in got[0]["files"]}[p.name] == leftovers.REPAIR_UNFINISHED  # unread = it may still need it


@pytest.mark.skipif(os.name == "nt", reason="flock")
def test_a_folder_another_copy_is_reading_is_in_use(home):
    import fcntl

    work = _work(home, ".oo-snapshot-abcd1234")
    fd = os.open(work, os.O_RDONLY)
    try:
        f = _listed(home)[work.name]
        assert f["erase"] is True
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert _listed(home)[work.name]["why"] == leftovers.IN_USE and _erase(f)["message"] == leftovers.IN_USE
    finally:
        os.close(fd)
    connect._active_work.add(os.path.realpath(work))
    try:
        assert _erase(f)["message"] == leftovers.IN_USE
    finally:
        connect._active_work.discard(os.path.realpath(work))
    assert _erase(f)["removed"] is True


def test_a_file_changed_during_the_long_check_is_refused(home, monkeypatch):
    p = _db(home / f"pre-encrypt-{STAMP}-open_omniscience.db")
    f = _listed(home)[p.name]
    monkeypatch.setattr(leftovers, "_store_is_whole", lambda *_a: p.write_bytes(b"new content") or True)
    assert _erase(f)["message"] == leftovers.NOT_THE_FILE and p.read_bytes() == b"new content"


def test_the_only_complete_copy_is_never_offered(home, monkeypatch):
    # A1: the encryption removed the log and then stopped, so its copy may hold saves the database lost
    p = _db(home / f"pre-encrypt-{STAMP}-open_omniscience.db")
    f = _listed(home)[p.name]
    own_net.note_complete_copy(p.name)
    assert _listed(home)[p.name]["why"] == leftovers.COMPLETE_COPY and _erase(f)["message"] == leftovers.COMPLETE_COPY
    own_net._record_path().write_text("not json", encoding="utf-8")
    assert _listed(home)[p.name]["why"] == leftovers.COMPLETE_COPY  # unreadable = it may be


def test_a_half_written_key_is_listed_and_never_offered(home):
    from src.safety.data_scope import APP_KEY_NAMES

    name = sorted(n for n in APP_KEY_NAMES if n.endswith(".pem"))[0] + ".123.456.0123456789ab.new"
    (home / "keys" / ".pending").mkdir(parents=True)
    (home / "keys" / ".pending" / name).write_bytes(b"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n")
    f = _listed(home)[name]
    assert (f["place"], f["kind"], f["erase"], f["why"]) == ("keys-pending", "key", False, leftovers.KEY_UNFINISHED)
    assert _erase(f)["message"] == leftovers.KEY_UNFINISHED


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads every folder")
def test_a_folder_that_cannot_be_read_is_counted(home):
    (home / "corpus").mkdir()
    (home / "corpus").chmod(0)
    try:
        assert leftovers.find()["unread"] == 1
    finally:
        (home / "corpus").chmod(0o700)


def test_a_folder_that_cannot_be_read_is_counted_whoever_runs(home, monkeypatch):
    (home / "corpus").mkdir()
    real = os.scandir

    def scandir(p="."):
        if str(p).endswith("corpus"):
            raise PermissionError(13, "no")
        return real(p)

    scope_os(monkeypatch, leftovers, scandir=scandir)
    assert leftovers.find()["unread"] == 1


def test_a_partial_overwrite_is_never_said_to_be_whole(home, monkeypatch):
    p = _db(home / f"pre-encrypt-{STAMP}-open_omniscience.db")
    f = _listed(home)[p.name]
    monkeypatch.setattr(own_net, "overwrite_before_delete", lambda *_a: "partial")
    monkeypatch.setattr(own_net.Folder, "unlink", lambda *_a: (_ for _ in ()).throw(PermissionError(13, "no")))
    got = _erase(f)
    assert got["removed"] is False and got["message"] == leftovers.PARTLY_KEPT


# --- a restore outside the queue (ruling 17:23Z) -----------------------------------------------------------------------------
CLEAN = {"committed": True, "verification": {"file_check": "full", "file_ok": True}}


@pytest.mark.parametrize(("report", "stopped", "queue", "owed", "frees"), [
    (CLEAN, False, "idle", None, True),
    (CLEAN, True, "idle", None, False),
    (CLEAN, False, "running", None, False),  # one item of a run: the queue decides for all of it
    (CLEAN, False, "idle", {"x": 1}, False),
    ({**CLEAN, "committed": False}, False, "idle", None, False),
    ({"committed": True, "verification": {"file_check": "full", "file_ok": False}}, False, "idle", None, False),
    ({"committed": True, "verification": {"file_check": "quick", "file_ok": True}}, False, "idle", None, False),
    ({"committed": True}, False, "idle", None, False), (None, False, "idle", None, False),
])
def test_a_restore_checked_whole_outside_the_queue_frees_the_older_copies(home, monkeypatch, report, stopped, queue, owed, frees):
    from src.backup import import_queue, merge

    monkeypatch.setattr(import_queue, "get_import_queue", lambda: type("Q", (), {"status": lambda self: {"state": queue}})())
    monkeypatch.setattr(merge, "unverified_activation", lambda: owed)
    p = _safety(home, 1, 1)
    old = _safety(home, 200, None)  # one an older version made, which the record does not name: it takes room too
    assert leftovers.find()["kept"] == {"n": 2, "bytes": p.stat().st_size + old.stat().st_size}
    if report is CLEAN:
        report = {**CLEAN, "pre_restore_snapshot": str(p)}
    own_net.note_restore_checked(report, stopped=stopped)
    assert (leftovers.find()["kept"]["n"] == 0) is frees


def test_a_copy_made_after_the_checked_restore_stays_kept(home, monkeypatch):
    from src.backup import import_queue

    monkeypatch.setattr(import_queue, "get_import_queue", lambda: type("Q", (), {"status": lambda self: {"state": "idle"}})())
    first, later = _safety(home, 2, 1), _safety(home, 1, 2)
    own_net.note_restore_checked({**CLEAN, "pre_restore_snapshot": str(first)})
    assert own_net.may_be_swept(first.name) and not own_net.may_be_swept(later.name)


def test_a_folder_in_a_backup_place_is_offered_only_with_the_app_s_own_note(home, tmp_path, monkeypatch):
    from src.backup.stream_backup import _DESTS_FILE, _OWNER_MARKER

    place = tmp_path / "usb"
    work = _work(place, ".bak-build-abc")  # the person's own folder, renamed by someone who can write there
    (home / _DESTS_FILE).write_text(json.dumps([str(place)]), encoding="utf-8")
    f = _listed(home)[work.name]
    refused = leftovers.NOT_RECORDED if POSIX else leftovers.BY_HAND  # Windows holds no handle on a folder: never offered there
    assert f["why"] == refused and _erase(f)["message"] == refused and list(work.rglob("*.db"))
    (work / _OWNER_MARKER).write_text(json.dumps({"pid": 1, "started": 1}), encoding="utf-8")
    os.utime(work, (OLD, OLD))
    assert _listed(home)[work.name]["why"] in ((None, leftovers.RECENT, leftovers.IN_USE) if POSIX else (leftovers.BY_HAND,))
    monkeypatch.setattr(own_net.Folder, "read_small", lambda *_a: None)
    (home / _DESTS_FILE).write_text("not json", encoding="utf-8")
    assert leftovers.find()["unread"] == 1  # which backup folders there are is not known


def test_a_folder_that_only_begins_like_the_app_s_is_counted_and_never_offered(home, tmp_path):
    # another account's name could break the answer, or write part of the question
    for name in (*((".restore-x\n\nDELETE? it is safe",) if POSIX else ()), ".restore-my photos"):
        (home / name).mkdir()
    if os.name == "posix":
        try:
            os.mkdir(os.fsencode(home) + b"/.restore-\xff")
        except OSError as exc:
            # macOS keeps only names that are valid text, so such a folder cannot exist there
            if sys.platform != "darwin" or exc.errno != errno.EILSEQ:
                raise
    got = leftovers.find()
    assert got["files"] == [] and got["unread"] == len([n for n in os.listdir(home) if n.startswith(".restore-")])
    json.dumps(got, ensure_ascii=False).encode("utf-8")


def test_a_folder_beside_a_linked_database_is_the_persons(home, tmp_path):
    # since row 1505 that folder is any folder of theirs
    away = tmp_path / "docs"
    away.mkdir()
    main = home / "open_omniscience.db"
    os.replace(main, away / "lib.db")
    try:
        main.symlink_to(away / "lib.db")
    except OSError:
        pytest.skip("this system does not let the test make a link")
    _work(away, ".restore-myphotos")
    snap = _work(away, ".oo-snapshot-abcd1234")
    got = leftovers.find()
    assert [f["name"] for f in got["files"]] == [snap.name]
    # the plain download makes its folder there too, with the app's note in it
    from src.backup.stream_backup import _OWNER_MARKER

    down = _work(away, ".oo-backup-abcd1234")
    assert _listed(home)[down.name]["why"] == leftovers.NOT_RECORDED
    (down / _OWNER_MARKER).write_text(json.dumps({"pid": 1, "started": 1}), encoding="utf-8")
    os.utime(down / _OWNER_MARKER, (OLD, OLD))
    os.utime(down, (OLD, OLD))
    assert _listed(home)[down.name]["why"] != leftovers.NOT_RECORDED


def test_the_keys_folder_under_another_name_is_never_offered(home):
    from src.safety.data_scope import APP_KEY_NAMES

    work = home / ".restore-zz"
    work.mkdir()
    key = work / sorted(APP_KEY_NAMES)[0]
    key.write_bytes(b"-----BEGIN PRIVATE KEY-----\nAAAA\n")
    for p in (key, work):
        os.utime(p, (OLD, OLD))
    f = _listed(home)[work.name]
    assert f["why"] == leftovers.NOT_RECORDED and _erase(f)["removed"] is False and key.exists()


def test_the_library_parts_folder_under_another_name_is_never_offered(home):
    parts = _work(home, ".restore-parts")
    _db(parts / "seg-1.db")
    os.utime(parts, (OLD, OLD))
    assert _listed(home)[parts.name]["why"] == leftovers.NOT_RECORDED


def test_a_name_that_is_not_the_apps_takes_no_kept_copys_place(home):
    made = _safety(home, 1, 1)
    own_net.note_run_verified(1)
    for n in range(4):
        (home / f"pre-restore-z{n}.db").write_bytes(b"x")
    report: dict[str, list[str]] = {}
    assert _prune_snapshots(overwrite=True, report=report) == [] and made.exists() and report == {}


def test_a_copys_log_goes_first_and_one_left_alone_is_listed(home, monkeypatch):
    p = _db(home / f"open_omniscience.damaged-{STAMP}.db")
    wal = p.with_name(p.name + "-wal")
    wal.write_bytes(WORD * 9)
    os.utime(wal, (OLD, OLD))
    real = own_net.overwrite_before_delete
    monkeypatch.setattr(own_net, "overwrite_before_delete", lambda d, n, st: own_net.NOT_OVERWRITTEN if n.endswith("-wal") else real(d, n, st))
    assert _erase(_listed(home)[p.name])["message"] == leftovers.FOLDER_LEFT
    assert p.name in _listed(home)  # its line, and its button, stay
    monkeypatch.setattr(own_net, "overwrite_before_delete", real)
    # and a copy that cannot be written, or marked, keeps its log: "nothing was changed" is true
    with monkeypatch.context() as m:
        m.setattr(own_net.Folder, "open_rw", lambda *_a: (_ for _ in ()).throw(PermissionError(13, "no")))
        assert _erase(_listed(home)[p.name])["message"] == leftovers.NOT_OVERWRITTEN and wal.read_bytes() == WORD * 9
    with monkeypatch.context() as m:
        m.setattr(own_net, "note_overwritten", lambda *_a: False)
        assert _erase(_listed(home)[p.name])["message"] == leftovers.NOT_OVERWRITTEN and wal.read_bytes() == WORD * 9
    p.unlink()
    note = home / f"open_omniscience.salvage-{STAMP}.db.json"
    note.write_text(json.dumps({"damaged": p.name}), encoding="utf-8")  # the repair's note names the copy, not its log
    assert _listed(home)[wal.name]["why"] == leftovers.REPAIR_UNFINISHED
    note.unlink()
    f = _listed(home)[wal.name]
    assert f["kind"] == "damaged" and _erase(f)["removed"] is True and not wal.exists()


def test_the_idle_pass_applies_the_number_rule_too(home):
    from src.scheduler import maintenance

    made = [_safety(home, h, 9 - h) for h in range(8, 0, -1)]
    own_net.note_run_verified(8)
    assert _prune_snapshots() == []  # a restore does not wait for the overwrites
    report: dict[str, list[str]] = {}
    assert len(_prune_snapshots(overwrite=True, report=report)) == 5 and [p.exists() for p in made] == [False] * 5 + [True] * 3
    assert "_prune_snapshots(overwrite=True" in Path(maintenance.__file__).read_text(encoding="utf-8")


def test_both_restores_outside_the_queue_note_it():
    root = Path(__file__).resolve().parents[1]
    for rel in ("src/api/backup_v2.py", "src/backup/volume_job.py"):
        assert (root / rel).read_text(encoding="utf-8").count("own_net.note_restore_checked(report") == 1, rel


def test_the_page_draws_the_list_and_every_sentence_is_in_every_language():
    import subprocess

    root = Path(__file__).resolve().parents[1]
    node = root / "tests" / "unencrypted_files_row1497_node_test.js"
    out = subprocess.run(["node", str(node)], capture_output=True, text=True, timeout=60, check=False)
    assert out.returncode == 0, out.stdout + out.stderr
    said = [v for k, v in vars(leftovers).items() if k.isupper() and not k.startswith("_") and isinstance(v, str) and " " in v]
    said += [encrypt_tool.LINK_NOT_FOLLOWED, encrypt_tool.STORE_MOVED, encrypt_tool.STORE_MOVED_LOG_REMOVED]
    assert len(said) > 17
    for loc in sorted((root / "src" / "static" / "locales").glob("*.json")):
        words = json.loads(loc.read_text(encoding="utf-8"))
        assert [s for s in said if not words.get(s)] == [], loc.name


_TAKE = (
    "import os, sys\nfrom src.database import connect\n"
    "c = connect.connect(sys.argv[1], key=os.environ['T_KEY'], timeout=0)\nc.isolation_level = None\nc.execute('BEGIN IMMEDIATE')\n"
)


def test_a_second_name_of_the_library_in_use_never_costs_it_its_locks(home):
    """Row 1721: an app stopped between giving the library a second name and the swap leaves a "damaged" or "replaced" copy that IS the
    library in use. On Linux and macOS, closing any descriptor on it would let another program save in the middle of a save."""
    main = home / "open_omniscience.db"
    second = home / f"open_omniscience.damaged-{STAMP}.db"
    os.link(main, second)
    root = str(Path(__file__).resolve().parents[1])
    env = {**os.environ, "T_KEY": KEY, "PYTHONPATH": root}

    def refused() -> bool:
        r = subprocess.run([sys.executable, "-c", _TAKE, str(main)], env=env, cwd=root, capture_output=True, text=True, timeout=120)
        assert r.returncode == 0 or "locked" in r.stderr, r.stderr
        return r.returncode != 0

    con = connect.connect(main, key=KEY, check_same_thread=False)
    try:
        con.isolation_level = None
        con.execute("BEGIN IMMEDIATE")
        con.execute("insert into articles values('two')")
        assert refused()
        _listed(home)
        assert refused(), "the list gave the library's locks away"
        folder = own_net.Folder(home)
        want = (main.stat().st_dev, main.stat().st_ino)
        try:
            assert leftovers._erase_file(folder, second.name, want, set()) == leftovers.NOT_THE_FILE
            Path(f"{second}-wal").write_bytes(b"x")  # a log beside it takes the other way in
            assert leftovers._erase_with_its_log(folder, second.name, want, set()) == leftovers.NOT_THE_FILE
            assert own_net.overwrite_before_delete(folder, second.name, main.stat()) == own_net.NOT_OVERWRITTEN
        finally:
            folder.close()
        assert refused(), "an erase that was refused gave the library's locks away"
        con.execute("COMMIT")
    finally:
        con.close()
