"""Row 591: the safety copies' bookkeeping and the artifact placement on a platform without ``os.pread`` and ``dir_fd`` (Windows).

Before this row, ``own_net`` read the corpus head with ``os.pread`` and reached the data folder only through a folder handle and
``dir_fd``. Windows has neither, so ``live_state()`` answered None ("not confirmed unchanged") and every refused run's copy was kept,
the list of copies came back empty, and no copy could be deleted by hand (24 tests on the Windows leg, run 46600751215). Each test
here takes the POSIX features away as ``own_net`` (and ``connect.read_at``) see them, so it is red on Linux without the fix.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import errno
from pathlib import Path

import pytest

from tests.os_scope import scope_os
from tests.test_safety_copy_delete_row428 import _copy, _two, folder  # noqa: F401 - the fixture is used by name


def _as_windows(monkeypatch) -> None:
    """``os`` as own_net and connect.read_at see it on Windows: no ``os.pread``, an empty ``os.supports_dir_fd``."""
    from src.backup import own_net
    from src.database import connect

    for module in (own_net, connect):
        scope_os(monkeypatch, module, supports_dir_fd=set())._hidden.add("pread")


def test_the_corpus_state_is_read_without_pread(folder, monkeypatch):  # noqa: F811 - the fixture
    from src.backup import own_net as own

    _as_windows(monkeypatch)
    assert own.live_state() is not None, "an unread state keeps every refused run's copy"


def test_a_refused_run_removes_its_copy_without_dir_fd(folder, monkeypatch):  # noqa: F811 - the fixture
    from src.backup import own_net as own

    data, live, _forgotten = folder
    _as_windows(monkeypatch)
    net = _copy(data, live)
    out = own.remove_if_refused_before_activation(net)
    assert out["removed"] and out["message"] == own.REMOVED and not net.exists(), out


def test_the_list_and_the_delete_work_without_dir_fd(folder, monkeypatch):  # noqa: F811 - the fixture
    from src.backup import own_net as own

    _data, _live, forgotten = folder
    _as_windows(monkeypatch)
    old, new = _two(folder)
    listed = own.list_copies()
    assert {c["name"] for c in listed["copies"]} == {old.name, new.name} and listed["unrecorded"] == 0, listed
    assert all(c["plaintext"] is True for c in listed["copies"]), "read through the portable read"
    out = own.remove_copy(old.name)
    assert out["removed"] and not old.exists() and forgotten == [old.name], out
    assert new.exists()


def test_by_path_a_link_at_a_copys_name_is_never_followed(folder, monkeypatch, tmp_path):  # noqa: F811 - the fixture
    from src.backup import own_net as own

    data, live, _forgotten = folder
    _as_windows(monkeypatch)
    old, _new = _two(folder)
    target = tmp_path / "elsewhere.db"
    target.write_bytes(old.read_bytes())
    old.unlink()
    try:
        old.symlink_to(target)
    except OSError:
        pytest.skip("this account cannot make a symbolic link")
    out = own.remove_copy(old.name)
    assert not out["removed"] and out["message"] == own.NOT_IDENTIFIED, out
    assert target.exists() and old.is_symlink()


def _staged(tmp_path):
    from tests.test_artifact_hf_r787 import _members, _staging

    return _staging(tmp_path), _members()


@pytest.mark.parametrize("winerror", [3, 123, 161, 206])
def test_a_name_windows_cannot_use_refuses_that_member_only(tmp_path, monkeypatch, winerror):
    from src.backup import folder_backup

    staging, members = _staged(tmp_path)
    real = folder_backup._atomic_copy
    bad_name = members[0]["rel"]

    def copy(src, dst, **kw):
        if Path(dst).name == Path(bad_name).name:
            exc = OSError(errno.ENOENT if winerror == 3 else errno.EINVAL, "the name cannot be used here")
            exc.winerror = winerror  # what Windows sets; Linux never does
            raise exc
        return real(src, dst, **kw)

    monkeypatch.setattr(folder_backup, "_atomic_copy", copy)
    tg = {"hf_models": tmp_path / "cache", "wiki_dumps": tmp_path / "wiki"}
    out = folder_backup.place_artifact_file_members(staging, members, targets=tg, place_hf=True)
    assert [r["why"] for r in out["refused"]] == ["a name that cannot be used here"], out
    assert out["placed"] == len(members) - 1, "the members after it are still placed"


def test_a_destination_that_is_gone_stops_the_placement_on_windows(tmp_path, monkeypatch):
    """Windows answers 3 (path not found) for a lost destination too (a drive pulled mid-restore): never a naming refusal."""
    from src.backup import folder_backup

    staging, members = _staged(tmp_path)
    monkeypatch.setattr(folder_backup, "_drive_present", lambda root: False)  # the drive was pulled

    def copy(src, dst, **kw):
        exc = OSError(errno.ENOENT, "The system cannot find the path specified")
        exc.winerror = 3
        raise exc

    monkeypatch.setattr(folder_backup, "_atomic_copy", copy)
    tg = {"hf_models": tmp_path / "cache", "wiki_dumps": tmp_path / "wiki"}
    with pytest.raises(OSError):
        folder_backup.place_artifact_file_members(staging, members, targets=tg, place_hf=True)


def test_a_full_disk_on_windows_still_stops_the_placement(tmp_path, monkeypatch):
    from src.backup import folder_backup

    staging, members = _staged(tmp_path)

    def copy(src, dst, **kw):
        exc = OSError(errno.ENOSPC, "There is not enough space on the disk")
        exc.winerror = 112
        raise exc

    monkeypatch.setattr(folder_backup, "_atomic_copy", copy)
    tg = {"hf_models": tmp_path / "cache", "wiki_dumps": tmp_path / "wiki"}
    with pytest.raises(OSError):
        folder_backup.place_artifact_file_members(staging, members, targets=tg, place_hf=True)
