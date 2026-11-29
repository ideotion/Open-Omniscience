"""Row 495: the bulk build's memory gate keeps its margin over the measured sort.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``bulk_build.RAM_BYTES_PER_MENTION`` is the free memory asked per mention row before the dropped mention indexes are rebuilt.
Measured 2026-11-29 (docs/research/storage/INDEX_SORT_MEMORY_2026-11-29.md): the widest rebuild's sort holds about 64 bytes a
row plus the connection's page cache. These pins fail if the gate is lowered under 1.4 times that, or if the comment and the
measurement file stop saying the same thing.
"""

from __future__ import annotations

from pathlib import Path

from src.analytics import bulk_build

ROOT = Path(__file__).resolve().parents[1]
MEASURED_SORT_BYTES_PER_ROW = 64  # the per-row slope of the measurement, cache excluded
MEASUREMENT = ROOT / "docs" / "research" / "storage" / "INDEX_SORT_MEMORY_2026-11-29.md"


def test_the_gate_stays_at_least_1_4_times_the_measured_sort():
    assert bulk_build.RAM_BYTES_PER_MENTION >= 1.4 * MEASURED_SORT_BYTES_PER_ROW, (
        "the memory gate fell under 1.4 times the measured sort; measure again before lowering it"
    )


def test_the_measurement_and_the_comment_say_the_same_thing():
    doc = MEASUREMENT.read_text(encoding="utf-8")
    assert "about 64 bytes" in doc and "| 20,000,000 | 49.4 | 1,285 | 67.4 |" in doc
    src = (ROOT / "src" / "analytics" / "bulk_build.py").read_text(encoding="utf-8")
    assert "INDEX_SORT_MEMORY_2026-11-29.md" in src and "about 64 bytes a\n#: row" in src
    assert "about 41 bytes a row for the sort itself" not in src, "the superseded reading stays out of the gate's evidence"
