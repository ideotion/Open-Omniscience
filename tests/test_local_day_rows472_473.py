"""Rows 472/473: the agenda's "from today" and the synthesis note's date are the reader's local day.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The agenda sent ``new Date().toISOString().slice(0, 10)`` (the UTC day) as ``from=``, and the imported-events
reader drops every entry dated before it, so west of UTC in the evening the reader's own today vanished. The
helper itself runs as real code, with the offset pinned, in ``tests/local_day_node_test.js``.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_the_server_drops_entries_before_from():
    """The other half of the defect: the cut is server-side, so the page must send the right day."""
    src = (ROOT / "src" / "events" / "feeds.py").read_text(encoding="utf-8")
    assert 'if frm and entry["date"] < frm:' in src


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_local_day_runs_as_real_code():
    proc = subprocess.run(
        ["node", str(ROOT / "tests" / "local_day_node_test.js")], capture_output=True, text=True, encoding="utf-8", check=False
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
