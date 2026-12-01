"""Row 496: a server-written time with no zone is read as UTC, not as the reader's local time.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Plain DateTime columns come back from SQLite with no zone although the app wrote datetime.now(UTC), and the
page's new Date() read them as local time (the Law tab's "last pass" read "just now" for hours in New York and
"9 h ago" at once in Tokyo). The helpers run as real code in ``tests/server_time_node_test.js``, once per pinned
timezone.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("tz", ["America/New_York", "Asia/Tokyo"])
def test_the_time_helpers_run_as_real_code(tz):
    env = dict(os.environ, TZ=tz)
    proc = subprocess.run(
        ["node", str(ROOT / "tests" / "server_time_node_test.js")], capture_output=True, text=True, encoding="utf-8", check=False, env=env
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

