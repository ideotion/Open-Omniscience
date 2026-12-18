"""Row 1022(b) (security reads of #2682, private plaintext copy hygiene): four low items.

1. A file of a private copy removed without its overwrite (a stop, a second name) is said in the log, not passed over silently.
2. A leftover beside a library kept outside the data folder is labelled as outside it (``.../``), never ``<data>/``.
3. A copy stopped between ``mkdtemp`` and its first look at the folder removes that empty folder instead of reporting a plaintext
   copy left on disk.
4. An in-memory (or file-less) ``DATABASE_URL`` adds no folder to the sweep (it made the folder the app started from sweepable);
   a relative one adds the folder it is opened in, where its private copies are made (security read A of #2706).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from src.database import connect as connect_mod
from src.database.connect import SNAPSHOT_WORK_PREFIX, private_plain_copy
from tests.test_export_private_copy_row1020 import _private_folders, _store


def test_a_file_removed_without_its_overwrite_is_said_in_the_log(tmp_path, monkeypatch, caplog):
    import src.safety.crypto_erase as ce

    real = ce._shred
    told = []

    def not_overwritten(path, **kw):
        seen, _over, unlinked = real(path, **kw)
        told.append(path.name)
        return (seen, False, unlinked)

    monkeypatch.setattr(ce, "_shred", not_overwritten)
    src = tmp_path / "custody_log.db"
    _store(src)
    with caplog.at_level(logging.WARNING, logger="database.connect"), private_plain_copy(src):
        pass
    assert told and _private_folders(tmp_path) == []
    assert "removed without its overwrite (the overwrite did not complete)" in caplog.text
    assert str(tmp_path) not in caplog.text


def test_a_copy_beside_a_library_in_the_data_folder_says_its_missed_overwrite_as_in_it(tmp_path, monkeypatch, caplog):
    """Opus delta read of #2706: a private copy is made beside its store, normally inside the data folder; its missed-overwrite
    line says ``<data>/`` there, as the start-up sweep's lines do."""
    import src.safety.crypto_erase as ce

    real = ce._shred

    def not_overwritten(path, **kw):
        seen, _over, unlinked = real(path, **kw)
        return (seen, False, unlinked)

    monkeypatch.setattr(ce, "_shred", not_overwritten)
    monkeypatch.setattr("src.paths.data_dir_path", lambda: tmp_path)
    src = tmp_path / "custody_log.db"
    _store(src)
    with caplog.at_level(logging.WARNING, logger="database.connect"), private_plain_copy(src):
        pass
    said = [r.getMessage() for r in caplog.records if "without its overwrite" in r.getMessage()]
    assert said and all("<data>/" in m and ".../" not in m for m in said)


def test_a_stop_inside_an_overwrite_is_said_and_passed_on(tmp_path, monkeypatch, caplog):
    """Security read B of #2706's final head: an interrupt inside one file's overwrite leaves the loop, and the removal that follows
    takes the files by name, unwritten. That is said in the log, and the interrupt is passed on as it is."""
    import src.safety.crypto_erase as ce

    def stopped(path, **kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(ce, "_shred", stopped)
    src = tmp_path / "custody_log.db"
    _store(src)
    with caplog.at_level(logging.WARNING, logger="database.connect"), pytest.raises(KeyboardInterrupt), private_plain_copy(src):
        pass
    assert "overwrite was stopped; the file being overwritten and any after it are removed unwritten" in caplog.text
    assert _private_folders(tmp_path) == []  # the removal still ran after the stop
    assert str(tmp_path) not in caplog.text


def test_a_stop_inside_the_overwrite_still_reports_a_copy_it_could_not_remove(tmp_path, monkeypatch, caplog):
    """Security read B of #2706 (67b835a79): a stop inside the overwrite is held until the removal has run, so a copy the removal
    could not take is still said and carried on the stop (``oo_snapshot_left``); the stop is passed on as the same object."""
    import src.safety.crypto_erase as ce

    stop = KeyboardInterrupt()

    def stopped(path, **kw):
        raise stop

    monkeypatch.setattr(ce, "_shred", stopped)
    monkeypatch.setattr(connect_mod, "_empty_and_remove", lambda *a, **k: False)
    src = tmp_path / "custody_log.db"
    _store(src)
    with caplog.at_level(logging.WARNING, logger="database.connect"), pytest.raises(KeyboardInterrupt) as got, \
            private_plain_copy(src):
        pass
    assert got.value is stop
    assert "could not be removed" in caplog.text and str(tmp_path) not in caplog.text
    left = got.value.oo_snapshot_left
    assert left.name.startswith(SNAPSHOT_WORK_PREFIX)
    for f in left.iterdir():  # the test's own clean-up of the copy the stubbed removal left
        f.unlink()
    left.rmdir()


@pytest.mark.parametrize("body", [ValueError("the body's own error"), KeyboardInterrupt()])
def test_a_stop_in_the_overwrite_after_a_failed_body_is_the_one_raised_and_tagged(tmp_path, monkeypatch, caplog, body):
    """Reads of #2706 at 862ae0712: the body failed (an error, or a first stop), then a stop landed in the overwrite and the copy
    stayed on disk. That stop is passed on as the same object, never replaced by SnapshotLeftOnDisk, and it carries the copy."""
    import src.safety.crypto_erase as ce

    stop = SystemExit(3)

    def stopped(path, **kw):
        raise stop

    monkeypatch.setattr(ce, "_shred", stopped)
    monkeypatch.setattr(connect_mod, "_empty_and_remove", lambda *a, **k: False)
    src = tmp_path / "custody_log.db"
    _store(src)
    with caplog.at_level(logging.WARNING, logger="database.connect"), pytest.raises((SystemExit, KeyboardInterrupt)) as got, \
            private_plain_copy(src):
        raise body
    assert got.value is stop and got.value.__context__ is body
    assert "could not be removed" in caplog.text and str(tmp_path) not in caplog.text
    left = got.value.oo_snapshot_left
    assert left.name.startswith(SNAPSHOT_WORK_PREFIX)
    for f in left.iterdir():  # the test's own clean-up of the copy the stubbed removal left
        f.unlink()
    left.rmdir()


def test_a_stop_inside_the_removal_is_said_and_carries_the_copy(tmp_path, monkeypatch, caplog):
    """Security read B of #2706 at 7c0e44001: a stop inside the removal itself leaves the copy on disk; it is said (masked) and
    carried on that stop, which is passed on as the same object."""
    stop = KeyboardInterrupt()

    def stopped(*a, **k):
        raise stop

    monkeypatch.setattr(connect_mod, "_empty_and_remove", stopped)
    src = tmp_path / "custody_log.db"
    _store(src)
    with caplog.at_level(logging.WARNING, logger="database.connect"), pytest.raises((KeyboardInterrupt, SystemExit)) as got, \
            private_plain_copy(src):
        pass
    assert got.value is stop
    assert "could not be removed" in caplog.text and str(tmp_path) not in caplog.text
    left = got.value.oo_snapshot_left
    assert left.name.startswith(SNAPSHOT_WORK_PREFIX)
    for f in left.iterdir():  # the test's own clean-up of the copy the stubbed removal left
        f.unlink()
    left.rmdir()


def test_a_stop_in_the_overwrite_then_in_the_removal_passes_on_the_first(tmp_path, monkeypatch, caplog):
    """Reads of #2706 at 33ee7032d: when the overwrite and then the removal are both stopped, the first stop is passed on (the same
    object) and carries the copy the second one kept on disk."""
    import src.safety.crypto_erase as ce

    first, second = SystemExit(1), KeyboardInterrupt()

    def stopped_overwrite(path, **kw):
        raise first

    def stopped_removal(*a, **k):
        raise second

    monkeypatch.setattr(ce, "_shred", stopped_overwrite)
    monkeypatch.setattr(connect_mod, "_empty_and_remove", stopped_removal)
    src = tmp_path / "custody_log.db"
    _store(src)
    with caplog.at_level(logging.WARNING, logger="database.connect"), pytest.raises((KeyboardInterrupt, SystemExit)) as got, \
            private_plain_copy(src):
        pass
    assert got.value is first
    assert "could not be removed" in caplog.text and str(tmp_path) not in caplog.text
    left = got.value.oo_snapshot_left
    for f in left.iterdir():  # the test's own clean-up of the copy the stubbed removal left
        f.unlink()
    left.rmdir()


def test_a_file_another_name_holds_is_said_as_such(tmp_path, monkeypatch, caplog):
    import src.safety.crypto_erase as ce

    real = ce._shred
    monkeypatch.setattr(ce, "_shred", lambda path, **kw: (real(path, **kw)[0], None, True))
    src = tmp_path / "custody_log.db"
    _store(src)
    with caplog.at_level(logging.WARNING, logger="database.connect"), private_plain_copy(src):
        pass
    assert "removed without its overwrite (another name holds the file)" in caplog.text


def test_a_file_neither_overwritten_nor_removed_is_not_said_as_removed(tmp_path, monkeypatch, caplog):
    import src.safety.crypto_erase as ce

    monkeypatch.setattr(ce, "_shred", lambda path, **kw: (True, False, False))
    monkeypatch.setattr(connect_mod, "_empty_and_remove", lambda *_a, **_k: False)
    src = tmp_path / "custody_log.db"
    _store(src)
    with caplog.at_level(logging.WARNING, logger="database.connect"), pytest.raises(connect_mod.SnapshotLeftOnDisk), \
            private_plain_copy(src):
        pass
    assert "not overwritten and is not removed yet" in caplog.text and "removed without its overwrite" not in caplog.text
    left = _private_folders(tmp_path)
    for f in left:  # the test's own leftover: removed here
        for g in f.iterdir():
            g.unlink()
        f.rmdir()


def test_an_overwritten_copy_says_nothing(tmp_path, caplog):
    src = tmp_path / "custody_log.db"
    _store(src)
    with caplog.at_level(logging.WARNING, logger="database.connect"), private_plain_copy(src):
        pass
    assert "without its overwrite" not in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="the sweep removes nothing where the owner cannot be read")
def test_a_leftover_outside_the_data_folder_is_not_labelled_as_in_it(tmp_path, monkeypatch, caplog):
    data, elsewhere = tmp_path / "data", tmp_path / "elsewhere"
    data.mkdir()
    elsewhere.mkdir()
    monkeypatch.setattr("src.paths.data_dir", lambda: data)
    monkeypatch.setattr(connect_mod, "_live_library_folder", lambda: Path(os.path.realpath(elsewhere)))
    for where in (data, elsewhere):
        left = where / (SNAPSHOT_WORK_PREFIX + "left")
        left.mkdir(mode=0o700)
        (left / "copy.db").write_bytes(b"plaintext" * 10)
        old = 1_000_000_000
        os.utime(left / "copy.db", (old, old))
        os.utime(left, (old, old))
    with caplog.at_level(logging.INFO, logger="database.connect"):
        assert connect_mod.sweep_snapshot_leftovers(elsewhere) == 1
        outside = caplog.text
        caplog.clear()
        assert connect_mod.sweep_snapshot_leftovers(data) == 1
        inside = caplog.text
    assert "removed a snapshot folder" in outside and ".../" in outside and "<data>/" not in outside
    assert "<data>/" in inside


@pytest.mark.skipif(os.name == "nt", reason="the held-folder overwrite path is POSIX; Windows overwrites by name")
def test_a_swept_leftover_in_the_data_folder_says_its_missed_overwrite_as_in_it(tmp_path, monkeypatch, caplog):
    """Opus read A of #2706's final head: the start-up sweep's own overwrite line names a leftover in the data folder the way the
    sweep's other lines do (``<data>/``), not as outside it."""
    import src.safety.crypto_erase as ce

    real = ce._shred

    def not_overwritten(path, **kw):
        seen, _over, unlinked = real(path, **kw)
        return (seen, False, unlinked)

    monkeypatch.setattr(ce, "_shred", not_overwritten)
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr("src.paths.data_dir", lambda: data)
    monkeypatch.setattr(connect_mod, "_live_library_folder", lambda: None)
    left = data / (SNAPSHOT_WORK_PREFIX + "left")
    left.mkdir(mode=0o700)
    (left / "copy.db").write_bytes(b"plaintext" * 10)
    old = 1_000_000_000
    os.utime(left / "copy.db", (old, old))
    os.utime(left, (old, old))
    with caplog.at_level(logging.WARNING, logger="database.connect"):
        connect_mod.sweep_snapshot_leftovers(data)
    said = [r.getMessage() for r in caplog.records if "without its overwrite" in r.getMessage()]
    assert said and all("<data>/" in m and ".../" not in m for m in said)


def test_a_copy_stopped_before_it_looked_at_its_folder_leaves_no_folder_and_names_no_copy(tmp_path, monkeypatch, caplog):
    src = tmp_path / "custody_log.db"
    _store(src)

    def stopped(_work):
        raise KeyboardInterrupt

    monkeypatch.setattr(connect_mod, "_dir_identity", stopped)
    with caplog.at_level(logging.ERROR, logger="database.connect"), pytest.raises(KeyboardInterrupt) as got, private_plain_copy(src):
        pass
    assert _private_folders(tmp_path) == []
    assert "could not be removed" not in caplog.text
    assert not hasattr(got.value, "oo_snapshot_left")


@pytest.mark.parametrize("url", ["sqlite:///:memory:", "sqlite://"])
def test_an_in_memory_library_adds_no_folder_to_the_sweep(monkeypatch, url):
    import src.database.session as session_mod

    monkeypatch.setattr(session_mod, "DATABASE_URL", url)
    assert connect_mod._live_library_folder() is None


def test_a_relative_library_adds_the_folder_it_is_opened_in(tmp_path, monkeypatch):
    """Security read A of #2706: a relative library is opened against the folder the app runs in, and its private copies are made
    there, so that folder stays swept (a crash leftover beside it is not left unseen). A regression guard: the code before #2706
    gave the same folder here; it keeps the in-memory refusal above from widening to relative addresses."""
    import src.database.session as session_mod

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(session_mod, "DATABASE_URL", "sqlite:///relative.db")
    assert connect_mod._live_library_folder() == Path(os.path.realpath(tmp_path))


def test_an_absolute_library_still_adds_its_folder(tmp_path, monkeypatch):
    import src.database.session as session_mod

    monkeypatch.setattr(session_mod, "DATABASE_URL", f"sqlite:///{tmp_path / 'lib.db'}")
    assert connect_mod._live_library_folder() == Path(os.path.realpath(tmp_path))
