"""Row 1143 (R1077 (1), R864's treatment): the analysis facet chips and the facet drill count within the articles the
analysis read; when those are fewer than the matches, or the match total is itself a lower bound, each count is said as a
lower bound (on the number, with the reason beside it), never shown as a plain total. Driven in node by
``facet_counts_partial_node_test.js``; the endpoints' own fields are pinned here."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_node_suite() -> None:
    proc = subprocess.run(  # noqa: S603
        ["node", str(_ROOT / "tests" / "facet_counts_partial_node_test.js")],  # noqa: S607
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_both_facet_endpoints_say_what_they_counted_within() -> None:
    src = (_ROOT / "src" / "api" / "insights.py").read_text(encoding="utf-8")
    for name in ("def insights_corpus_facet_articles", "def insights_corpus_source_language_facets"):
        body = src[src.index(name):]
        body = body[: body.index("\n@router")]
        assert '"corpus_n": len(ids)' in body and '"corpus_total": total' in body and "**total_flags(_capped)" in body, name
