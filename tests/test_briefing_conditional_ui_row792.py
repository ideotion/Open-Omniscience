"""Row 792, the page's half: the Home feed poll sends the tag it holds, and the 1.5 s repoll stands still while hidden.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The behaviour is driven in tests/briefing_conditional_node_test.js (the shipped ``api()`` and ``_scheduleBriefRepoll``,
extracted by name). The source checks below pin the two call sites, which the node suite does not run.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tests.js_source_helper import function_body, read_static, strip_comments

_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_briefing_conditional_node_suite() -> None:
    proc = subprocess.run(
        ["node", str(_ROOT / "tests" / "briefing_conditional_node_test.js")],
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "7 briefing-conditional checks passed" in proc.stdout


def test_both_feed_reads_pass_the_one_holder() -> None:
    app = read_static("app.js")
    for fn in ("refreshHomeLive", "loadBriefing"):
        body = strip_comments(function_body(app, fn))
        assert "conditional: _briefCond" in body, f"{fn} reads /api/briefing without the conditional holder"
    assert strip_comments(app).count("const _briefCond = {}") == 1
