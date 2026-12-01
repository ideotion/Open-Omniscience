"""Row 605 probe (diagnostic, not for merge): on a real Windows runner, is test_repair_wal_row299's refusal the test's open
connection, or the repair itself?"""

from __future__ import annotations

import os
import warnings

import pytest

from src.database import repair
from tests import damaged_store_helpers as H
from tests import test_repair as _repair_tests
from tests.test_repair import _count_named
from tests.test_repair_wal_row299 import LEGS, _damaged_names, _pending, _wal_live

reg = _repair_tests.reg
engine_calls = _repair_tests.engine_calls
key_held = _repair_tests.key_held
pytestmark = pytest.mark.usefixtures("reg", "engine_calls")


@pytest.mark.parametrize("encrypted", LEGS)
def test_probe_no_outside_connection_repairs(tmp_path, monkeypatch, request, encrypted):
    """The same WAL store and pending save, the saving connection closed before the repair (its log folded at the close)."""
    live = _wal_live(tmp_path, monkeypatch, request, encrypted)
    _pending(live, "saved then closed").close()
    report = repair.run(repair.plan())
    warnings.warn(" ".join(map(str, ("PROBE no-holder", os.name, encrypted, report["outcome"], report.get("kept_file")))))
    assert report["outcome"] == "repaired"
    assert _count_named(live, "saved then closed") == 1


@pytest.mark.parametrize("encrypted", LEGS)
def test_probe_outside_connection_refused_then_next_start_finishes(tmp_path, monkeypatch, request, encrypted):
    """With the saving connection still open: what the repair says, what it leaves, and whether the next start finishes it."""
    live = _wal_live(tmp_path, monkeypatch, request, encrypted)
    holder = _pending(live, "pending under a holder")
    before = H.sha(live)
    try:
        try:
            report = repair.run(repair.plan())
            first = ("ran", report["outcome"])
        except repair.Declined as refusal:
            first = ("declined", refusal.code)
        left = sorted(p.name for p in tmp_path.iterdir())
        warnings.warn(" ".join(map(str, ("PROBE holder-open", os.name, encrypted, first, "live unchanged:", H.sha(live) == before, left))))
    finally:
        holder.close()
    if first[0] == "declined":
        assert first[1] == "writer-busy"
        work = repair.plan()
        warnings.warn(" ".join(map(str, ("PROBE next start plan", work and work.get("kind")))))
        report = repair.run(work)
        warnings.warn(" ".join(map(str, ("PROBE next start", report["outcome"], report.get("resumed"), _damaged_names(tmp_path)))))
        assert report["outcome"] == "repaired"
    assert _count_named(live, "pending under a holder") == 1
