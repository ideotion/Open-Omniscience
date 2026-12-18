"""Row 1047 (audit D3-4): a restore that failed because a drive ran out of space says so in plain words, with the free space now
on the drive of the data folder when it can be read, and the page translates that sentence in all twelve languages. The driver's
own words ("database or disk is full", an errno) said nothing a person could act on.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import errno
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

import src.backup.merge as merge
from tests.test_clickthrough_b13_leftovers import _run_server_text

_ROOT = Path(__file__).resolve().parents[1]


def _chained_full() -> Exception:
    try:
        try:
            raise OSError(errno.ENOSPC, "No space left on device")
        except OSError as inner:
            raise RuntimeError("the copy stopped") from inner
    except RuntimeError as outer:
        return outer


def _winerror_full() -> OSError:
    e = OSError(errno.EINVAL, "There is not enough space on the disk")
    e.winerror = 112  # type: ignore[attr-defined]
    return e


@pytest.mark.parametrize(
    "exc",
    [
        OSError(errno.ENOSPC, "No space left on device"),
        sqlite3.OperationalError("database or disk is full"),
        _chained_full(),
        _winerror_full(),
    ],
    ids=["enospc", "sqlite-full", "chained", "winerror-112"],
)
def test_a_full_drive_is_said_plainly_with_the_free_space(exc, monkeypatch, tmp_path):
    monkeypatch.setattr(merge, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**12, 10**12 - 5 * 1024**2, 5 * 1024**2))  # type: ignore[attr-defined]
    text = merge.classify_restore_error("restore", exc)
    assert text == (
        "could not restore this backup: a drive ran out of space (5.0 MB free now on the drive of your data folder). "
        "Free up space, then import again."
    )


def test_without_a_readable_free_space_it_is_said_without_the_figure(monkeypatch):
    def boom(p):
        raise OSError(errno.EACCES, "denied")

    monkeypatch.setattr(shutil, "disk_usage", boom)
    assert merge.classify_restore_error("restore", OSError(errno.ENOSPC, "full")) == (
        "could not restore this backup: a drive ran out of space. Free up space, then import again."
    )


@pytest.mark.parametrize("exc", [OSError(errno.EACCES, "denied"), sqlite3.OperationalError("disk I/O error"), ValueError("x")])
def test_other_failures_are_not_called_a_full_drive(exc):
    assert "ran out of space" not in merge.classify_restore_error("restore", exc)


def test_the_page_translates_both_sentences():
    with_free = (
        "could not restore this backup: a drive ran out of space (5.0 MB free now on the drive of your data folder). "
        "Free up space, then import again."
    )
    without = "could not restore this backup: a drive ran out of space. Free up space, then import again."
    out = _run_server_text([with_free, without], translate=True)
    assert out[0].startswith("T[Could not restore this backup: a drive ran out of space (") and out[0].endswith(
        " free now on the drive of your data folder). Free up space, then import again.]"
    ), out
    assert "5" in out[0] and "MB" in out[0] and "{free}" not in out[0], out
    assert out[1] == "T[Could not restore this backup: a drive ran out of space. Free up space, then import again.]", out


def test_both_keys_are_in_all_twelve_locales():
    keys = (
        "Could not restore this backup: a drive ran out of space ({free} free now on the drive of your data folder). Free up space, then import again.",
        "Could not restore this backup: a drive ran out of space. Free up space, then import again.",
    )
    for p in sorted((_ROOT / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in keys:
            assert d.get(k), f"{p.name} lacks {k!r}"
        assert "{free}" in d[keys[0]], p.name


def test_a_full_quota_is_said_without_the_drives_free_space(monkeypatch):
    """Read 1 on ed527ebbb: a drive's free space says nothing about a disk quota, so the figure is left out."""
    if not hasattr(errno, "EDQUOT"):
        pytest.skip("no EDQUOT on this platform")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**12, 1, 10**12))  # type: ignore[attr-defined]
    assert merge.classify_restore_error("restore", OSError(errno.EDQUOT, "Disk quota exceeded")) == (
        "could not restore this backup: a drive ran out of space. Free up space, then import again."
    )
