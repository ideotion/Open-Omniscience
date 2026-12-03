"""Row 747 (R950): a folder whose leftover temporary files could not be looked at always carries a fixed reason word.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Three cases gave a low figure with no reason: the count at the END of a restore passed over a folder it could not open
or list; a folder under a parent the process cannot search was taken for "not there yet"; and where a folder cannot be
worked by handle a listing failure counted as none. Each is now one FOLDER with a word of
``LEFTOVER_FOLDER_UNREAD_WHY``: in ``leftover_temp_folders_unread_by_why`` for the look before the copies, in
``leftover_temp_folders_uncounted_by_why`` for the count at the end. Nothing here changes what is removed.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

import src.backup.folder_backup as fb
from src.backup import restore_claim
from src.backup.folder_backup import BackupItem, restore_folder_backup, write_folder_backup
from src.backup.import_queue import ImportQueueManager
from tests.os_scope import scope_os

EN = "enwiki-latest-pages-articles.xml.bz2"
DAY = 24 * 3600

pytestmark = pytest.mark.skipif(not fb._SWEEP_BY_HANDLE, reason="the cases are built on a system that works a folder by handle")
_cannot_deny = pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0,
                                  reason="a folder's permissions do not stop this user")


def _touch(p: Path, data: bytes, *, age: float | None = None) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if age is not None:
        when = time.time() - age
        os.utime(p, (when, when), follow_symlinks=False)
    return p


def _backup(tmp_path: Path) -> Path:
    backup = tmp_path / "drive"
    src = _touch(tmp_path / "src" / "a.bz2", b"d" * 100)
    write_folder_backup(backup, [BackupItem("wiki_dumps", EN, src, 100)])
    return backup


@pytest.fixture
def claim(tmp_path, monkeypatch):
    data = tmp_path / "data-folder"
    data.mkdir()
    monkeypatch.setattr(restore_claim, "lock_path", lambda: data / restore_claim.LOCK_NAME)
    with restore_claim.holding("folder") as c:
        assert c.locked
        yield c


@pytest.fixture
def closed_parent(tmp_path):
    """``(target, folder, old)``: ``folder`` holds an old leftover and sits under a parent this process cannot search."""
    root = tmp_path / "live" / "models"
    old = _touch(root / "shut" / "blobs" / (EN + ".0123abcd.oopart"), b"x" * 7, age=2 * DAY)
    (root / "shut").chmod(0)
    try:
        yield root, root / "shut" / "blobs", old
    finally:
        (root / "shut").chmod(0o700)


def _words_are_fixed(by_why: dict) -> None:
    for why, n in by_why.items():
        assert why in fb.LEFTOVER_FOLDER_UNREAD_WHY and type(n) is int


# --------------------------------------------------------------------------- #
# (ii) the look before the copies: a folder under a parent that cannot be searched
# --------------------------------------------------------------------------- #
@_cannot_deny
def test_a_folder_under_a_parent_that_cannot_be_searched_is_reported_before_the_copies(closed_parent, claim):
    root, folder, old = closed_parent
    tally = fb._new_leftover_tally()
    fb._sweep_leftover_temps(root, folder, claim, tally)
    # whether it is there cannot be told: one folder with its own word, no file figure, nothing removed
    assert tally["unread"] == {"folder-not-seen": 1}
    assert (tally["before"], tally["before_bytes"], tally["removed"], tally["kept"]) == (0, 0, 0, {})
    _words_are_fixed(tally["unread"])
    (root / "shut").chmod(0o700)
    assert old.exists()


def test_a_folder_that_is_not_there_is_still_not_reported(tmp_path, claim):
    root = tmp_path / "live" / "wiki_dumps"
    _touch(root / "a-file", b"x")
    for folder in (root / "new", root / "new" / "deeper", root / "a-file" / "below"):
        tally = fb._new_leftover_tally()
        fb._sweep_leftover_temps(root, folder, claim, tally)
        assert tally == fb._new_leftover_tally(), folder
        uncounted: dict[str, int] = {}
        assert fb._count_leftover_temps({folder: root}, uncounted) == (0, 0) and uncounted == {}, folder


def test_a_folder_that_is_there_and_cannot_be_opened_keeps_its_word(tmp_path, claim):
    root = tmp_path / "live" / "wiki_dumps"
    root.mkdir(parents=True)
    away = tmp_path / "away"
    old = _touch(away / (EN + ".0123abcd.oopart"), b"x" * 7, age=2 * DAY)
    os.symlink(away, root / "sub")
    tally = fb._new_leftover_tally()
    fb._sweep_leftover_temps(root, root / "sub", claim, tally)
    assert tally["unread"] == {"folder-not-opened": 1} and old.exists()


# --------------------------------------------------------------------------- #
# (i) the count at the end of the restore
# --------------------------------------------------------------------------- #
def test_the_end_count_gives_a_reason_for_a_folder_it_cannot_open(tmp_path):
    root = tmp_path / "live" / "wiki_dumps"
    root.mkdir(parents=True)
    away = tmp_path / "away"
    old = _touch(away / (EN + ".0123abcd.oopart"), b"x" * 7, age=2 * DAY)
    os.symlink(away, root / "sub")
    _touch(root / "plain" / (EN + ".89abcdef.oopart"), b"y" * 3)
    uncounted: dict[str, int] = {}
    # the folder behind the link is in no file figure; the plain one is counted as before
    assert fb._count_leftover_temps({root / "sub": root, root / "plain": root}, uncounted) == (1, 3)
    assert uncounted == {"folder-not-opened": 1} and old.exists()
    _words_are_fixed(uncounted)


@_cannot_deny
def test_the_end_count_gives_a_reason_for_a_folder_under_a_parent_that_cannot_be_searched(closed_parent):
    root, folder, _old = closed_parent
    uncounted: dict[str, int] = {}
    assert fb._count_leftover_temps({folder: root}, uncounted) == (0, 0)
    assert uncounted == {"folder-not-seen": 1}


def test_the_end_count_gives_a_reason_for_a_folder_it_cannot_list(tmp_path, claim, monkeypatch):
    backup = _backup(tmp_path)
    live = tmp_path / "live" / "wiki_dumps"
    young = _touch(live / (EN + ".0123abcd.oopart"), b"x" * 7)
    real = os.scandir
    calls: list[int] = []

    def unlistable_the_second_time(where, *a, **k):
        if isinstance(where, int) and os.path.samestat(os.fstat(where), os.stat(live)):
            calls.append(1)
            if len(calls) > 1:
                raise PermissionError(13, "not listed")
        return real(where, *a, **k)

    scope_os(monkeypatch, fb, scandir=unlistable_the_second_time)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, sweep_under=claim)
    assert res["restored"] == 1 and young.exists() and len(calls) == 2
    # the look before the copies listed it; the count at the end could not, and says so
    assert (res["leftover_temps_before"], res["leftover_temps_kept_by_why"]) == (1, {"young": 1})
    assert res["leftover_temp_folders_unread_by_why"] == {}
    assert (res["leftover_temps"], res["leftover_temp_bytes"]) == (0, 0)
    assert res["leftover_temp_folders_uncounted_by_why"] == {"not-listed": 1}
    _words_are_fixed(res["leftover_temp_folders_uncounted_by_why"])


def test_a_restore_that_looked_at_every_folder_reports_none_uncounted(tmp_path, claim):
    backup = _backup(tmp_path)
    live = tmp_path / "live" / "wiki_dumps"
    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, sweep_under=claim)
    assert res["restored"] == 1
    assert res["leftover_temp_folders_unread_by_why"] == {} and res["leftover_temp_folders_uncounted_by_why"] == {}


# --------------------------------------------------------------------------- #
# (iii) where a folder cannot be worked by handle: a listing failure is a folder with a reason, not "none"
# --------------------------------------------------------------------------- #
def _unlistable_by_path(monkeypatch, folder: Path, *, after: int = 0) -> None:
    real = os.scandir
    seen: list[int] = []

    def scandir(where, *a, **k):
        if not isinstance(where, int) and Path(where) == folder:
            seen.append(1)
            if len(seen) > after:
                raise PermissionError(13, "not listed", os.fspath(where))
        return real(where, *a, **k)

    scope_os(monkeypatch, fb, scandir=scandir)


def test_without_folder_handles_a_folder_that_cannot_be_listed_is_reported_before_the_copies(tmp_path, claim, monkeypatch):
    live = tmp_path / "live" / "wiki_dumps"
    old = _touch(live / (EN + ".0123abcd.oopart"), b"x" * 7, age=2 * DAY)
    monkeypatch.setattr(fb, "_SWEEP_BY_HANDLE", False)
    _unlistable_by_path(monkeypatch, live)
    tally = fb._new_leftover_tally()
    fb._sweep_leftover_temps(live, live, claim, tally)
    assert tally["unread"] == {"not-listed": 1} and old.exists()
    assert (tally["before"], tally["before_bytes"], tally["removed"], tally["kept"]) == (0, 0, 0, {})


def test_without_folder_handles_the_end_count_gives_a_reason_for_a_folder_it_cannot_list(tmp_path, claim, monkeypatch):
    backup = _backup(tmp_path)
    live = tmp_path / "live" / "wiki_dumps"
    old = _touch(live / (EN + ".0123abcd.oopart"), b"x" * 7, age=2 * DAY)
    monkeypatch.setattr(fb, "_SWEEP_BY_HANDLE", False)
    _unlistable_by_path(monkeypatch, live, after=1)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, sweep_under=claim)
    assert res["restored"] == 1 and old.exists()
    assert (res["leftover_temps_before"], res["leftover_temps_kept_by_why"]) == (1, {"not-supported": 1})
    assert res["leftover_temp_folders_unread_by_why"] == {}
    assert (res["leftover_temps"], res["leftover_temp_bytes"]) == (0, 0)
    assert res["leftover_temp_folders_uncounted_by_why"] == {"not-listed": 1}


def test_without_folder_handles_a_folder_that_is_not_there_is_not_reported(tmp_path, claim, monkeypatch):
    monkeypatch.setattr(fb, "_SWEEP_BY_HANDLE", False)
    root = tmp_path / "live" / "wiki_dumps"
    tally = fb._new_leftover_tally()
    fb._sweep_leftover_temps(root, root / "new", claim, tally)
    assert tally == fb._new_leftover_tally()
    uncounted: dict[str, int] = {}
    assert fb._count_leftover_temps({root / "new": root}, uncounted) == (0, 0) and uncounted == {}


def test_without_folder_handles_a_listing_that_fails_part_way_gives_no_file_figure(tmp_path, monkeypatch):
    live = tmp_path / "live" / "wiki_dumps"
    for i in range(3):
        _touch(live / f"{EN}.0123abc{i}.oopart", b"x" * 7)
    real = os.scandir

    class _Breaks:
        def __init__(self, it):
            self._it = it

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._it.close()

        def __iter__(self):
            yield next(self._it)
            raise OSError(5, "listing broke")

    scope_os(monkeypatch, fb, scandir=lambda where, *a, **k: _Breaks(real(where, *a, **k)))
    unread: dict[str, int] = {}
    # a part of a listing is not a count of the folder: no figure, one folder with its reason
    assert fb._count_leftover_temps_by_path(live, unread) == (0, 0)
    assert unread == {"not-listed": 1}


# --------------------------------------------------------------------------- #
# Only numbers and fixed words reach the records
# --------------------------------------------------------------------------- #
def test_the_run_journal_carries_the_end_counts_folders_by_fixed_word(tmp_path, monkeypatch):
    data = tmp_path / "data-folder"
    data.mkdir()
    monkeypatch.setattr(restore_claim, "lock_path", lambda: data / restore_claim.LOCK_NAME)
    backup = _backup(tmp_path)
    live = tmp_path / "live" / "wiki_dumps"
    _touch(live / (EN + ".0123abcd.oopart"), b"x" * 7)
    real = os.scandir
    calls: list[int] = []

    def unlistable_the_second_time(where, *a, **k):
        if isinstance(where, int) and os.path.samestat(os.fstat(where), os.stat(live)):
            calls.append(1)
            if len(calls) > 1:
                raise PermissionError(13, "not listed " + str(live))
        return real(where, *a, **k)

    scope_os(monkeypatch, fb, scandir=unlistable_the_second_time)
    ended: list[dict] = []
    monkeypatch.setattr(fb.runlog, "end", lambda outcome, **fields: ended.append(fields))
    mgr = fb.FolderBackupManager()
    mgr.start(str(backup), ["wiki_dumps"], mode="restore", _targets={"wiki_dumps": live})
    mgr._thread.join(30)
    s = mgr.status()
    assert s["state"] == "done"
    assert s["progress"]["leftover_temp_folders_uncounted_by_why"] == {"not-listed": 1}
    (fields,) = [f for f in ended if "leftover_temps" in f]  # the restore's own line (the run's closing call adds none)
    assert fields["leftover_temp_folders_uncounted_by_why"] == {"not-listed": 1}
    assert fields["leftover_temp_folders_unread_by_why"] == {}
    for key in ("leftover_temp_folders_uncounted_by_why", "leftover_temp_folders_unread_by_why"):
        _words_are_fixed(fields[key])
        assert str(live) not in repr(fields[key]) and EN not in repr(fields[key])


class _FakeJob:
    def __init__(self, progress: dict) -> None:
        self._progress = progress

    def start(self, *a, **k):
        return {"state": "running"}

    def status(self):
        return {"state": "done", "progress": self._progress, "error": None}

    def cancel(self):
        pass


def test_the_queue_summary_carries_the_end_counts_folders(tmp_path, monkeypatch):
    progress = {"restored": 1, "skipped": 0, "leftover_temp_folders_uncounted_by_why": {"folder-not-seen": 2}}
    monkeypatch.setattr("src.backup.folder_backup.get_folder_manager", lambda: _FakeJob(progress))
    out = ImportQueueManager(state_path=tmp_path / "q.json")._run_blobs({"path": str(tmp_path), "categories": []})
    assert out["leftover_temp_folders_uncounted_by_why"] == {"folder-not-seen": 2}
    monkeypatch.setattr("src.backup.folder_backup.get_folder_manager", lambda: _FakeJob({"restored": 1, "skipped": 0}))
    out = ImportQueueManager(state_path=tmp_path / "q.json")._run_blobs({"path": str(tmp_path), "categories": []})
    assert out["leftover_temp_folders_uncounted_by_why"] == {}
