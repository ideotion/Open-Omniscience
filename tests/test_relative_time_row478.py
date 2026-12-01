"""Row 478: the task manager's Last run says how long ago, not "any moment now".

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The helpers run as real code in ``tests/relative_time_node_test.js``.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_relative_times_run_as_real_code():
    proc = subprocess.run(
        ["node", str(ROOT / "tests" / "relative_time_node_test.js")], capture_output=True, text=True, encoding="utf-8", check=False
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
