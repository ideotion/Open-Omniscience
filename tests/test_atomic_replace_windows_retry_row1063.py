"""Row 1063 (audit D4-12): ``atomic_replace`` tries the move again, for a bounded time, when Windows refuses it because another
program holds the target open without delete sharing (ERROR_ACCESS_DENIED 5 / ERROR_SHARING_VIOLATION 32), and raises the last
error once that time is spent, the old file whole and no temp left behind.

The first two tests run on Windows CI with a REAL hold (Python's own ``open`` on Windows shares read and write but not delete, so
``os.replace`` onto the open file is refused); before the fix the first one fails there. The others pin the loop on every OS.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
import sys
import threading
import time

import pytest

import src.safety.file_lock as fl
from tests.os_scope import scope_os

_windows = pytest.mark.skipif(sys.platform != "win32", reason="a real sharing violation needs Windows")


@_windows
def test_a_brief_hold_on_windows_is_waited_out(tmp_path):
    target = tmp_path / "state.json"
    target.write_text("old", encoding="utf-8")
    held = open(target, "rb")  # noqa: SIM115 - the hold IS the test
    released = threading.Event()

    def release():
        time.sleep(0.3)
        released.set()  # before the close: the replace may succeed the instant the hold ends
        held.close()

    threading.Thread(target=release, daemon=True).start()
    fl.atomic_replace(target, "new")
    assert released.is_set()
    assert target.read_text(encoding="utf-8") == "new"
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


@_windows
def test_a_hold_that_outlasts_the_budget_raises_and_keeps_the_old_file(tmp_path, monkeypatch):
    monkeypatch.setattr(fl, "_REPLACE_RETRY_S", 0.3)
    target = tmp_path / "state.json"
    target.write_text("old", encoding="utf-8")
    with open(target, "rb"):
        t0 = time.monotonic()
        with pytest.raises(OSError) as err:
            fl.atomic_replace(target, "new")
        assert getattr(err.value, "winerror", None) in (5, 32)
        assert time.monotonic() - t0 < 2.0
    assert target.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def _refusing(times: int, winerror: int | None):
    real = os.replace
    calls: list[int] = []

    def replace(src, dst):
        calls.append(1)
        if len(calls) <= times:
            e = PermissionError(13, "The process cannot access the file because it is being used by another process")
            if winerror is not None:
                e.winerror = winerror  # type: ignore[attr-defined]
            raise e
        return real(src, dst)

    return replace, calls


@pytest.mark.parametrize("code", [5, 32])
def test_a_sharing_refusal_is_tried_again_until_it_clears(tmp_path, monkeypatch, code):
    replace, calls = _refusing(3, code)
    scope_os(monkeypatch, fl, replace=replace)
    target = tmp_path / "s.json"
    target.write_text("old", encoding="utf-8")
    fl.atomic_replace(target, "new", fsync=False)
    assert target.read_text(encoding="utf-8") == "new" and len(calls) == 4


def test_a_refusal_without_a_windows_code_is_raised_at_once(tmp_path, monkeypatch):
    replace, calls = _refusing(1, None)
    scope_os(monkeypatch, fl, replace=replace)
    target = tmp_path / "s.json"
    target.write_text("old", encoding="utf-8")
    with pytest.raises(PermissionError):
        fl.atomic_replace(target, "new", fsync=False)
    assert len(calls) == 1 and target.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["s.json"]


def test_the_retry_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(fl, "_REPLACE_RETRY_S", 0.2)
    replace, calls = _refusing(10**6, 32)
    scope_os(monkeypatch, fl, replace=replace)
    target = tmp_path / "s.json"
    target.write_text("old", encoding="utf-8")
    t0 = time.monotonic()
    with pytest.raises(PermissionError):
        fl.atomic_replace(target, "new", fsync=False)
    assert time.monotonic() - t0 < 1.0 and 1 < len(calls) < 50
    assert target.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["s.json"]


def test_a_caller_with_its_own_bound_gets_one_try(tmp_path, monkeypatch):
    replace, calls = _refusing(10**6, 32)
    scope_os(monkeypatch, fl, replace=replace)
    target = tmp_path / "s.json"
    target.write_text("old", encoding="utf-8")
    with pytest.raises(PermissionError):
        fl.atomic_replace(target, "new", fsync=False, replace_retry_s=0.0)
    assert len(calls) == 1 and target.read_text(encoding="utf-8") == "old"


def test_the_segment_claim_keeps_its_own_short_bound_under_the_registry_lock():
    """Its five tries (0.37 s of waiting) are the bound under _REGISTRY_LOCK; a 2 s wait inside each would make it ~10 s."""
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src" / "database" / "segment_write.py").read_text(encoding="utf-8")
    assert "_retrying(atomic_replace, path, json.dumps(record), fsync=True, replace_retry_s=0.0)" in src
