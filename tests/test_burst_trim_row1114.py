"""Row 1114: memory freed by a burst is given back to the system after the burst, not only after collect passes.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Field evidence (the 12-16 diagnostics, glibc 2.41): RSS stayed near 3.6 GB after a burst while the Python block count fell
from 36 M to 9 M; ``malloc_trim`` ran only after collect passes and merges. These tests hold that a briefing refresh, the
alert strip's refresh, a qualification run and a diagnostics export each end with one trim, however they end; that the
trim is skipped off glibc (no ``libc.so.6`` is loaded there); that it can be turned off; and that two bursts in a row trim
once.
"""

from __future__ import annotations

import inspect

import pytest

from src.scheduler import hygiene
from tests.os_scope import scope_os


@pytest.fixture()
def trims(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(hygiene, "_last_burst_trim", {"at": None})
    monkeypatch.setattr(hygiene, "_malloc_trim", lambda: calls.append("trim") or True)
    monkeypatch.delenv("OO_PASS_HYGIENE", raising=False)
    return calls


def test_one_trim_per_burst_and_two_bursts_in_a_row_trim_once(trims, monkeypatch):
    out = hygiene.release_after_burst("a briefing refresh")
    assert trims == ["trim"]
    assert out is not None and out["after"] == "a briefing refresh"
    assert hygiene.release_after_burst("the alert strip's refresh") is None
    assert trims == ["trim"], "a second burst within the gap does not trim again"
    clock = [hygiene.time.monotonic() + hygiene._BURST_TRIM_MIN_GAP_S + 1]
    monkeypatch.setattr(hygiene.time, "monotonic", lambda: clock[0])
    hygiene.release_after_burst("a qualification run")
    assert trims == ["trim", "trim"]


def test_turned_off_it_does_nothing(trims, monkeypatch):
    monkeypatch.setenv("OO_PASS_HYGIENE", "0")
    assert hygiene.release_after_burst("a diagnostics export") is None
    assert trims == []


def test_off_glibc_no_libc_is_loaded(monkeypatch):
    import ctypes

    monkeypatch.delenv("OO_PASS_MALLOC_TRIM", raising=False)
    monkeypatch.setattr(hygiene, "_is_glibc", lambda: False)

    def no_load(*_a, **_k):
        raise AssertionError("libc.so.6 was loaded off glibc")

    monkeypatch.setattr(ctypes, "CDLL", no_load)
    assert hygiene._malloc_trim() is False


def test_glibc_is_told_from_confstr(monkeypatch):
    scope_os(monkeypatch, hygiene, confstr=lambda _n: "glibc 2.41")
    assert hygiene._is_glibc() is True

    def none(_n):
        raise ValueError("unrecognized configuration name")

    scope_os(monkeypatch, hygiene, confstr=none)
    assert hygiene._is_glibc() is False


def test_a_failing_trim_never_raises(monkeypatch):
    monkeypatch.setattr(hygiene, "_last_burst_trim", {"at": None})

    def boom():
        raise OSError("no")

    monkeypatch.setattr(hygiene, "_malloc_trim", boom)
    assert hygiene.release_after_burst("a briefing refresh") is None


def _record(monkeypatch) -> list[str]:
    seen: list[str] = []
    monkeypatch.setattr(hygiene, "release_after_burst", lambda what: seen.append(what))
    return seen


@pytest.mark.parametrize("fails", [False, True], ids=["ends", "raises"])
def test_a_briefing_refresh_ends_with_a_trim(monkeypatch, fails):
    from src.briefing import service

    seen = _record(monkeypatch)

    def body(_session, _on_progress=None):
        if fails:
            raise RuntimeError("producer failed")
        return {"cards": []}

    monkeypatch.setattr(service, "_refresh_briefing", body)
    if fails:
        with pytest.raises(RuntimeError):
            service.refresh_briefing(None)
    else:
        service.refresh_briefing(None)
    assert seen == ["a briefing refresh"]


@pytest.mark.parametrize("fails", [False, True], ids=["ends", "raises"])
def test_a_qualification_run_ends_with_a_trim(monkeypatch, fails):
    from src.api import source_management
    from src.catalog import qualify_job

    seen = _record(monkeypatch)

    def run(_ctx, **_kw):
        if fails:
            raise RuntimeError("stopped")
        return {"done": True}

    monkeypatch.setattr(qualify_job, "run_bulk_qualification", run)
    if fails:
        with pytest.raises(RuntimeError):
            source_management._bulk_qualification_worker(None, batch_size=5)
    else:
        source_management._bulk_qualification_worker(None, batch_size=5)
    assert seen == ["a qualification run"]


@pytest.mark.parametrize("fails", [False, True], ids=["ends", "raises"])
def test_a_diagnostics_export_ends_with_a_trim(monkeypatch, fails, tmp_path):
    from src.api.diagnostics import bundle

    seen = _record(monkeypatch)
    monkeypatch.setattr(bundle._diag_runs, "begin_run", lambda *a, **k: {})
    monkeypatch.setattr(bundle._diag_runs, "end_run", lambda *a, **k: None)
    monkeypatch.setattr(bundle._diag_runs, "summarise_members", lambda *a, **k: None)

    def build(*_a, **_k):
        if fails:
            raise RuntimeError("member failed")
        return {"bytes": 1, "members": []}

    monkeypatch.setattr(bundle, "_all_diagnostics_build", build)
    if fails:
        with pytest.raises(RuntimeError):
            bundle._all_diagnostics_worker(None)
    else:
        bundle._all_diagnostics_worker(None)
    assert seen == ["a diagnostics export"]


def test_the_alert_strip_refresh_ends_with_a_trim():
    """The refresh runs in its own thread; its ``finally`` releases the build lock and then trims."""
    from src.analytics import poll_cache

    src = inspect.getsource(poll_cache)
    at = src.index("_BUILD_LOCK.release()\n            # Row 1114")
    assert 'release_after_burst("the alert strip\'s refresh")' in src[at:at + 300]
