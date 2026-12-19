"""Row 1047 (audit D3-4): a restore that failed because a drive or a disk quota ran out of space says so in plain words, and the page
translates both sentences in all twelve languages. The driver's own words ("database or disk is full", an errno) said nothing a person
could act on. No free-space figure is given: read after the failure, it is the room once the restore's partial files were removed.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import errno
import json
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


_DRIVE = "could not restore this backup: a drive ran out of space. Free up space, then import again."
_QUOTA = "could not restore this backup: a disk quota ran out. Free up space within your quota, then import again."


def _suppressed_context() -> Exception:
    try:
        try:
            raise OSError(errno.ENOSPC, "No space left on device")
        except OSError:
            raise ValueError("a different failure") from None
    except ValueError as outer:
        return outer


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
def test_a_full_drive_is_said_plainly(exc):
    assert merge.classify_restore_error("restore", exc) == _DRIVE


def test_a_full_quota_has_its_own_sentence():
    if not hasattr(errno, "EDQUOT"):
        pytest.skip("no EDQUOT on this platform")
    assert merge.classify_restore_error("restore", OSError(errno.EDQUOT, "Disk quota exceeded")) == _QUOTA


def test_a_windows_quota_has_its_own_sentence():
    e = OSError(errno.EINVAL, "The requested operation cannot be completed due to a disk quota violation")
    e.winerror = 1295  # type: ignore[attr-defined]
    assert merge.classify_restore_error("restore", e) == _QUOTA


def test_a_looping_or_long_chain_is_walked_safely():
    looped = RuntimeError("a")
    looped.__cause__ = looped
    assert "ran out" not in merge.classify_restore_error("restore", looped)
    head: Exception = OSError(errno.ENOSPC, "No space left on device")
    for i in range(40):  # the full drive sits past the walk's 32-link bound
        nxt = RuntimeError(str(i))
        nxt.__cause__ = head
        head = nxt
    assert "ran out" not in merge.classify_restore_error("restore", head)
    assert merge._space_cause(head) is None


@pytest.mark.parametrize(
    "exc",
    [
        OSError(errno.EACCES, "denied"),
        sqlite3.OperationalError("disk I/O error"),
        ValueError("x"),
        RuntimeError("the manifest says: database or disk is full"),  # not a driver: its words are not evidence
        sqlite3.OperationalError("no such table: database or disk is full"),  # a driver quoting a name the backup carries
        _suppressed_context(),  # ``from None``: the earlier full drive is not this failure's cause
    ],
    ids=["eacces", "ioerr", "value", "quoted-words", "driver-quotes-a-name", "suppressed-context"],
)
def test_other_failures_are_not_called_a_full_drive(exc):
    assert "ran out" not in merge.classify_restore_error("restore", exc)


def test_the_page_translates_both_sentences():
    out = _run_server_text([_DRIVE, _QUOTA], translate=True)
    assert out == [
        "T[Could not restore this backup: a drive ran out of space. Free up space, then import again.]",
        "T[Could not restore this backup: a disk quota ran out. Free up space within your quota, then import again.]",
    ], out


def test_both_keys_are_in_all_twelve_locales():
    keys = (
        "Could not restore this backup: a drive ran out of space. Free up space, then import again.",
        "Could not restore this backup: a disk quota ran out. Free up space within your quota, then import again.",
    )
    for p in sorted((_ROOT / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in keys:
            assert d.get(k), f"{p.name} lacks {k!r}"
