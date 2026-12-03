"""Row 731 (R950): a restore removes the temporary files an earlier stopped copy left, and nothing else.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The rules under test: only in a folder this restore copies into, only a regular file with one of the two temporary
name forms the copy itself creates, last written more than 24 hours ago, only while this restore holds the restore
lock (R907); never a link, a folder, a hard-linked file, another name, a younger or future-dated file, anything on
the backup side or anywhere else in the data folder. What was found, removed and kept is counted, by class only.
"""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest

import src.backup.folder_backup as fb
from src.backup import restore_claim
from src.backup.folder_backup import (
    BackupItem,
    FolderBackupManager,
    restore_folder_backup,
    write_folder_backup,
)
from src.backup.import_queue import ImportQueueManager
from tests.os_scope import scope_os

EN = "enwiki-latest-pages-articles.xml.bz2"
FR = "frwiki-latest-pages-articles.xml.bz2"
DAY = 24 * 3600

pytestmark = pytest.mark.skipif(not fb._SWEEP_BY_HANDLE, reason="the sweep runs only where a folder can be worked by handle")


def _touch(p: Path, data: bytes, *, age: float | None = None) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if age is not None:
        _aged(p, age)
    return p


def _aged(p: Path, age: float) -> Path:
    when = time.time() - age
    os.utime(p, (when, when), follow_symlinks=False)
    return p


def _backup(tmp_path: Path, *rels: str) -> Path:
    backup = tmp_path / "drive"
    src = _touch(tmp_path / "src" / "a.bz2", b"d" * 100)
    write_folder_backup(backup, [BackupItem("wiki_dumps", rel, src, 100) for rel in (rels or (EN,))])
    return backup


@pytest.fixture
def claim(tmp_path, monkeypatch):
    """The restore lock, held as a restore holds it, on a data folder of this test's own."""
    data = tmp_path / "data-folder"
    data.mkdir()
    monkeypatch.setattr(restore_claim, "lock_path", lambda: data / restore_claim.LOCK_NAME)
    with restore_claim.holding("folder") as c:
        assert c.locked
        yield c


# --------------------------------------------------------------------------- #
# What is removed
# --------------------------------------------------------------------------- #
def test_the_old_leftovers_of_both_name_forms_are_removed_and_counted_before_and_after(tmp_path, claim):
    backup = _backup(tmp_path)
    live = tmp_path / "live" / "wiki_dumps"
    per_copy = _touch(live / (EN + ".0123abcd.oopart"), b"x" * 7, age=DAY + 3600)
    fixed = _touch(live / (EN + ".oopart"), b"y" * 3, age=30 * DAY)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, sweep_under=claim)
    assert res["restored"] == 1 and (live / EN).read_bytes() == b"d" * 100
    assert not per_copy.exists() and not fixed.exists()
    assert sorted(p.name for p in live.iterdir()) == [EN]
    assert (res["leftover_temps_before"], res["leftover_temp_bytes_before"]) == (2, 10)
    assert (res["leftover_temps_removed"], res["leftover_temp_bytes_removed"]) == (2, 10)
    assert res["leftover_temps_kept_by_why"] == {} and res["leftover_temp_folders_unread_by_why"] == {}
    assert (res["leftover_temps"], res["leftover_temp_bytes"]) == (0, 0)  # what is there after


def test_a_leftover_in_a_sub_folder_the_restore_copies_into_is_removed(tmp_path, claim):
    blob = "sha256-" + hashlib.sha256(b"d" * 100).hexdigest()
    backup = tmp_path / "drive"
    src = _touch(tmp_path / "src" / "blob", b"d" * 100)
    write_folder_backup(backup, [BackupItem("models", "blobs/" + blob, src, 100)])
    live = tmp_path / "live" / "models"
    old = _touch(live / "blobs" / (blob + ".89abcdef.oopart"), b"x" * 5, age=2 * DAY)
    above = _touch(live / (blob + ".89abcdef.oopart"), b"x" * 5, age=2 * DAY)  # no copy is made into this folder
    beside = _touch(live / "manifests" / (blob + ".89abcdef.oopart"), b"x" * 5, age=2 * DAY)  # nor into this one
    res = restore_folder_backup(backup, targets={"models": live}, sweep_under=claim)
    assert res["restored"] == 1 and (live / "blobs" / blob).is_file()
    assert not old.exists() and above.exists() and beside.exists()
    assert (res["leftover_temps_before"], res["leftover_temps_removed"]) == (1, 1)


# --------------------------------------------------------------------------- #
# What is kept
# --------------------------------------------------------------------------- #
def test_everything_outside_the_rules_is_kept(tmp_path, claim):
    backup = _backup(tmp_path)
    live = tmp_path / "live" / "wiki_dumps"
    old = 3 * DAY
    removed = _touch(live / (FR + ".0123abcd.oopart"), b"r" * 11, age=old)

    young = _touch(live / (EN + ".11111111.oopart"), b"a" * 2, age=DAY - 3600)
    future = _touch(live / (EN + ".22222222.oopart"), b"b" * 3, age=-2 * DAY)
    twin = _touch(tmp_path / "elsewhere" / "twin", b"c" * 4, age=old)
    hard = live / (EN + ".33333333.oopart")
    os.link(twin, hard)
    kept_files = {young: "young", future: "future-dated", hard: "hard-linked"}

    # a link with a matching name (and the old file it points at), and a folder with a matching name
    outside = _touch(tmp_path / "elsewhere" / "target.44444444.oopart", b"o" * 6, age=old)
    link = live / (EN + ".44444444.oopart")
    os.symlink(outside, link)
    _aged(link, old)
    folder = live / (EN + ".55555555.oopart")
    inside_folder = _touch(folder / "x.66666666.oopart", b"f", age=old)
    _aged(folder, old)

    # names that only resemble the two forms
    resembling = [
        _touch(live / n, b"n", age=old)
        for n in (".oopart", EN + ".oopart.bak", EN + ".OOPART", EN + ".0123abcd.oopart~", EN + "oopart", "oopart",
                  EN + ".tmp.12.34", EN + ".part", EN + ".0123abcd.oopart ",
                  "line\nbreak.0123abcd.oopart", "zero\u200bwidth.oopart")
    ]

    # matching names where this restore copies nothing: a sibling folder, the data folder above, the backup side
    elsewhere = [
        _touch(live / "not-copied-into" / (EN + ".77777777.oopart"), b"s", age=old),
        _touch(tmp_path / "live" / (EN + ".88888888.oopart"), b"s", age=old),
        _touch(tmp_path / "live" / "osm_regions" / "x.osm.pbf.99999999.oopart", b"s", age=old),
        _touch(backup / "wiki_dumps" / (EN + ".aaaaaaaa.oopart"), b"s", age=old),
        _touch(backup / (EN + ".oopart"), b"s", age=old),
        _touch(backup / "wiki_dumps" / "deeper" / (EN + ".oopart"), b"s", age=old),
    ]

    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, sweep_under=claim)

    assert res["restored"] == 1
    assert not removed.exists()
    for p in [*kept_files, outside, twin, folder, inside_folder, *resembling, *elsewhere]:
        assert p.exists(), p.name
    assert link.is_symlink() and os.readlink(link) == str(outside)
    assert folder.is_dir()
    assert (res["leftover_temps_removed"], res["leftover_temp_bytes_removed"]) == (1, 11)
    assert (res["leftover_temps_before"], res["leftover_temp_bytes_before"]) == (4, 11 + 2 + 3 + 4)
    assert res["leftover_temps_kept_by_why"] == {"young": 1, "future-dated": 1, "hard-linked": 1}
    assert (res["leftover_temps"], res["leftover_temp_bytes"]) == (3, 2 + 3 + 4)
    for why in res["leftover_temps_kept_by_why"]:
        assert why in fb.LEFTOVER_KEPT_WHY


def test_a_file_written_exactly_24_hours_ago_is_kept(tmp_path, claim, monkeypatch):
    backup = _backup(tmp_path)
    live = tmp_path / "live" / "wiki_dumps"
    now = 2_000_000_000.0
    edge = _touch(live / (EN + ".oopart"), b"e")
    os.utime(edge, (now - DAY, now - DAY))
    past = _touch(live / (FR + ".oopart"), b"p")
    os.utime(past, (now - DAY - 1, now - DAY - 1))
    monkeypatch.setattr(fb, "_sweep_now", lambda: now)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, sweep_under=claim)
    assert edge.exists() and not past.exists()
    assert res["leftover_temps_kept_by_why"] == {"young": 1} and res["leftover_temps_removed"] == 1


# --------------------------------------------------------------------------- #
# Only under the restore lock
# --------------------------------------------------------------------------- #
def _one_old_leftover(tmp_path: Path) -> tuple[Path, Path, Path]:
    backup = _backup(tmp_path)
    live = tmp_path / "live" / "wiki_dumps"
    return backup, live, _touch(live / (EN + ".0123abcd.oopart"), b"x" * 7, age=2 * DAY)


def _kept_for(res: dict, why: str) -> None:
    assert (res["leftover_temps_before"], res["leftover_temp_bytes_before"]) == (1, 7)
    assert (res["leftover_temps_removed"], res["leftover_temp_bytes_removed"]) == (0, 0)
    assert res["leftover_temps_kept_by_why"] == {why: 1}
    assert (res["leftover_temps"], res["leftover_temp_bytes"]) == (1, 7)


def test_nothing_is_removed_by_a_restore_that_was_not_handed_the_lock(tmp_path):
    backup, live, old = _one_old_leftover(tmp_path)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 1 and old.exists()
    _kept_for(res, "no-lock")


def test_nothing_is_removed_while_another_restore_in_this_process_holds_the_lock(tmp_path, claim):
    backup, live, old = _one_old_leftover(tmp_path)
    assert restore_claim.held()
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})  # the lock is held, but not by this call
    assert old.exists()
    _kept_for(res, "no-lock")


def test_nothing_is_removed_under_a_lock_that_was_given_back(tmp_path, claim):
    backup, live, old = _one_old_leftover(tmp_path)
    claim.release()
    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, sweep_under=claim)
    assert old.exists()
    _kept_for(res, "no-lock")


def test_nothing_is_removed_where_the_lock_does_not_keep_other_processes_out(tmp_path, monkeypatch):
    """A filesystem that cannot lock: the claim holds in this process only, so another process's copy is not kept out."""
    backup, live, old = _one_old_leftover(tmp_path)
    monkeypatch.setattr(restore_claim, "_os_lock", lambda: (None, False))
    with restore_claim.holding("folder") as c:
        assert not c.locked
        res = restore_folder_backup(backup, targets={"wiki_dumps": live}, sweep_under=c)
    assert old.exists()
    _kept_for(res, "no-lock")


def test_a_restore_started_under_the_queues_lock_sweeps(tmp_path, claim):
    backup, live, old = _one_old_leftover(tmp_path)
    with restore_claim.acting_under(claim):
        nested = restore_claim.claim("folder")
    assert nested.nested and restore_claim.os_locked(nested)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, sweep_under=nested)
    assert not old.exists() and res["leftover_temps_removed"] == 1
    claim.release()
    assert not restore_claim.os_locked(nested) and not restore_claim.os_locked(claim) and not restore_claim.os_locked(None)


def test_a_restore_run_by_the_manager_holds_the_lock_and_sweeps(tmp_path, monkeypatch):
    data = tmp_path / "data-folder"
    data.mkdir()
    monkeypatch.setattr(restore_claim, "lock_path", lambda: data / restore_claim.LOCK_NAME)
    backup, live, old = _one_old_leftover(tmp_path)
    mgr = FolderBackupManager()
    mgr.start(str(backup), ["wiki_dumps"], mode="restore", _targets={"wiki_dumps": live})
    mgr._thread.join(30)
    s = mgr.status()
    assert s["state"] == "done" and (live / EN).is_file() and not old.exists()
    assert s["progress"]["leftover_temps_before"] == 1 and s["progress"]["leftover_temps_removed"] == 1
    assert s["progress"]["leftover_temp_bytes_removed"] == 7 and s["progress"]["leftover_temps"] == 0
    assert not restore_claim.held()


# --------------------------------------------------------------------------- #
# Failures are counted, never raised; a swapped folder cannot redirect a removal
# --------------------------------------------------------------------------- #
def test_a_file_that_cannot_be_removed_is_counted_and_the_restore_goes_on(tmp_path, claim, monkeypatch):
    backup, live, old = _one_old_leftover(tmp_path)
    real = os.unlink

    def stuck(path, *a, **k):
        if os.fspath(path).endswith(".0123abcd.oopart"):
            raise PermissionError(13, "in use", os.fspath(path))
        return real(path, *a, **k)

    scope_os(monkeypatch, fb, unlink=stuck)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, sweep_under=claim)
    assert res["restored"] == 1 and old.exists()
    _kept_for(res, "not-removed")
    assert EN not in repr(res["leftover_temps_kept_by_why"])


def test_a_file_swapped_between_the_look_and_the_removal_is_kept(tmp_path, claim, monkeypatch):
    backup, live, old = _one_old_leftover(tmp_path)
    real = os.stat
    looks: list[str] = []

    def swapping(path, *a, **k):
        st = real(path, *a, **k)
        if os.fspath(path).endswith(".0123abcd.oopart") and k.get("dir_fd") is not None:
            looks.append("look")
            if len(looks) == 1:  # after the first look: another file takes the name
                os.unlink(old)
                old.write_bytes(b"N" * 7)
                _aged(old, 2 * DAY)
        return st

    scope_os(monkeypatch, fb, stat=swapping)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, sweep_under=claim)
    assert old.read_bytes() == b"N" * 7 and len(looks) >= 2  # the two looks of the sweep (the end count looks again)
    assert res["leftover_temps_kept_by_why"] == {"changed": 1} and res["leftover_temps_removed"] == 0


def test_a_folder_on_the_way_that_is_a_link_is_never_entered(tmp_path, claim):
    root = tmp_path / "live" / "wiki_dumps"
    root.mkdir(parents=True)
    away = tmp_path / "away"
    old = _touch(away / (EN + ".0123abcd.oopart"), b"x" * 7, age=2 * DAY)
    os.symlink(away, root / "sub")
    tally = fb._new_leftover_tally()
    fb._sweep_leftover_temps(root, root / "sub", claim, tally)
    assert old.exists()
    # nothing is counted through the link: the folder is reported as one folder not looked at, with no file figure
    assert (tally["before"], tally["before_bytes"], tally["removed"], tally["kept"]) == (0, 0, 0, {})
    assert tally["unread"] == {"folder-not-opened": 1}
    assert fb._count_leftover_temps({root / "sub": root}) == (0, 0)  # the end count does not follow it either


def test_a_target_folder_that_is_itself_a_link_is_not_swept(tmp_path, claim):
    real_root = tmp_path / "real"
    old = _touch(real_root / (EN + ".0123abcd.oopart"), b"x" * 7, age=2 * DAY)
    root = tmp_path / "live-link"
    os.symlink(real_root, root)
    tally = fb._new_leftover_tally()
    fb._sweep_leftover_temps(root, root, claim, tally)
    assert old.exists() and (tally["before"], tally["removed"], tally["kept"]) == (0, 0, {})
    assert tally["unread"] == {"folder-not-opened": 1}
    assert fb._count_leftover_temps({root: root}) == (0, 0)


def test_a_folder_outside_the_target_is_never_swept(tmp_path, claim):
    root = tmp_path / "live" / "wiki_dumps"
    root.mkdir(parents=True)
    old = _touch(tmp_path / "live" / "other" / (EN + ".0123abcd.oopart"), b"x" * 7, age=2 * DAY)
    for folder in (old.parent, root / ".." / "other"):
        tally = fb._new_leftover_tally()
        fb._sweep_leftover_temps(root, folder, claim, tally)
        assert old.exists() and (tally["before"], tally["removed"], tally["kept"]) == (0, 0, {}), folder
        assert tally["unread"] == {"folder-not-opened": 1}
        assert fb._count_leftover_temps({folder: root}) == (0, 0)


def test_a_folder_that_is_not_there_yet_is_not_reported(tmp_path, claim):
    root = tmp_path / "live" / "wiki_dumps"
    tally = fb._new_leftover_tally()
    fb._sweep_leftover_temps(root, root / "new", claim, tally)
    assert tally == fb._new_leftover_tally()


def test_a_folder_that_cannot_be_listed_is_counted_as_a_folder_with_its_reason(tmp_path, claim, monkeypatch):
    backup, live, old = _one_old_leftover(tmp_path)
    real = os.scandir

    def unlistable(where, *a, **k):
        if isinstance(where, int) and os.path.samestat(os.fstat(where), os.stat(live)):
            raise PermissionError(13, "not listed")
        return real(where, *a, **k)

    scope_os(monkeypatch, fb, scandir=unlistable)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, sweep_under=claim)
    assert res["restored"] == 1 and old.exists()
    assert (res["leftover_temps"], res["leftover_temp_bytes"]) == (0, 0)  # the end count could not list it either
    # the folder's files are not known: no file figure, one folder with a fixed reason
    assert (res["leftover_temps_before"], res["leftover_temps_removed"], res["leftover_temps_kept_by_why"]) == (0, 0, {})
    assert res["leftover_temp_folders_unread_by_why"] == {"not-listed": 1}
    for why in res["leftover_temp_folders_unread_by_why"]:
        assert why in fb.LEFTOVER_FOLDER_UNREAD_WHY


def test_the_sweep_does_not_run_where_a_folder_cannot_be_worked_by_handle(tmp_path, claim, monkeypatch):
    backup, live, old = _one_old_leftover(tmp_path)
    monkeypatch.setattr(fb, "_SWEEP_BY_HANDLE", False)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, sweep_under=claim)
    assert old.exists()
    _kept_for(res, "not-supported")


@pytest.mark.parametrize("name, ok", [
    (EN + ".oopart", True), (EN + ".0123abcd.oopart", True), ("a.oopart", True), ("a b.é.oopart", True),
    # a control or format character anywhere in the name (Unicode Cc, Cf)
    ("line\nbreak.oopart", False), ("tab\t.oopart", False), ("nul\x00.oopart", False), ("del\x7f.0123abcd.oopart", False),
    ("c1\x85.oopart", False), ("zero\u200bwidth.oopart", False), ("rtl\u202egnp.oopart", False), ("bom\ufeff.oopart", False),
    ("\r.oopart", False), ("soft\u00adhyphen.oopart", False),
    (".oopart", False), ("oopart", False), (EN + ".OOPART", False), (EN + ".oopart.bak", False), (EN + ".oopart\n", False),
    (EN + ".tmp.1.2", False), (EN, False), ("", False),
])
def test_the_name_rule_is_a_whole_name_match(name, ok):
    assert fb._is_leftover_temp_name(name) is ok


def test_the_names_the_copy_creates_match_the_name_rule(tmp_path):
    for dst in (tmp_path / EN, tmp_path / "a", tmp_path / ("n" * 255)):
        assert fb._is_leftover_temp_name(fb._temp_for(dst).name)
        assert fb._is_leftover_temp_name(dst.name[:200] + fb._PART_SUFFIX)  # the fixed form older versions wrote


# --------------------------------------------------------------------------- #
# The numbers reach the queue's summary
# --------------------------------------------------------------------------- #
class _FakeJob:
    def __init__(self, progress: dict) -> None:
        self._progress = progress

    def start(self, *a, **k):
        return {"state": "running"}

    def status(self):
        return {"state": "done", "progress": self._progress, "error": None}

    def cancel(self):
        pass


def test_the_queue_summary_carries_what_was_found_removed_and_kept(tmp_path, monkeypatch):
    progress = {
        "restored": 1, "skipped": 0,
        "leftover_temps_before": 5, "leftover_temp_bytes_before": 50,
        "leftover_temps_removed": 3, "leftover_temp_bytes_removed": 30,
        "leftover_temps_kept_by_why": {"young": 2}, "leftover_temp_folders_unread_by_why": {"not-listed": 1},
        "leftover_temps": 2, "leftover_temp_bytes": 20,
    }
    monkeypatch.setattr("src.backup.folder_backup.get_folder_manager", lambda: _FakeJob(progress))
    out = ImportQueueManager(state_path=tmp_path / "q.json")._run_blobs({"path": str(tmp_path), "categories": []})
    for k, v in progress.items():
        if k not in ("restored", "skipped"):
            assert out[k] == v, k
