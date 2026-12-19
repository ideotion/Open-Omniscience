"""Row 1132 (regression audit G-12): the page reads the body of its interface-language report.

Answers carry no-store (row 1025), and Chromium keeps a response whose body is never read "in flight" for ever, so a page-load
"network idle" never came (it hung the 0.7 audit's first-load measurement). The report is still fire-and-forget: its answer is
read and dropped, and any failure is swallowed as before.
"""

from __future__ import annotations

from pathlib import Path

from tests.js_source_helper import function_source

ROOT = Path(__file__).resolve().parents[1]


def test_the_report_reads_its_answer():
    boot = (ROOT / "src" / "static" / "app-boot.js").read_text(encoding="utf-8")
    body = function_source(boot, "_wireInterfaceLangReport")
    assert '"/api/ai/interface-language"' in body
    assert ".then((r) => r.text()).catch(() => {})" in body
