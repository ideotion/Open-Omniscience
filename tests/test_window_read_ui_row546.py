"""Row 546 (R879): the page side of the 5 s window read.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

* The node suite (tests/window_read_node_test.js) drives the REAL api(), the not-read block and Home's strip.
* SOURCE GUARD (R879 (3)): no timer and no retry re-issues a keyword read while the window is open. Every keyword
  read in the page goes through api() (which refuses a polled keyword read and retries none while the window was
  seen open) or through the two reader paths that ask the marker first; no setTimeout/setInterval line names a
  keyword endpoint; and the hovers ask the marker before any keyword read.
* The two strings ship x12, in the full UI and in simple mode.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "static"
NOT_READ = "These figures were not read yet."
BUTTON = "Read them now (this slows the import's analysis while it runs)"
LANGS = ("en", "fr", "de", "es", "pt", "ru", "ar", "zh", "ja", "hi", "bn", "id")
KW = re.compile(r"/api/insights/(?:top|trending|trending-windows|trend|associations|keyword-stats|context|graph)\b(?![-\w])")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_node_suite():
    proc = subprocess.run(["node", str(ROOT / "tests" / "window_read_node_test.js")],
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "7 window-read checks passed" in proc.stdout


def _js_files() -> list[Path]:
    return [p for p in STATIC.rglob("*.js") if "vendor" not in p.parts]


def test_no_timer_line_names_a_keyword_endpoint():
    hits = []
    for p in _js_files():
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if KW.search(line) and re.search(r"\bset(?:Timeout|Interval)\s*\(", line):
                hits.append(f"{p.relative_to(ROOT)}:{n}")
    assert not hits, hits


def test_raw_fetches_of_keyword_views_are_only_the_reader_paths_that_ask_the_marker_first():
    allowed = {("reader.js", "keyword-stats")}
    raw = []
    for p in _js_files():
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            m = re.search(r"\bfetch\(\s*[\"'`](/api/insights/[\w-]+)", line)
            if m and KW.search(m.group(1)):
                key = (p.name, m.group(1).rsplit("/", 1)[1])
                if key not in allowed:
                    raw.append(f"{p.relative_to(ROOT)}:{n}")
    assert not raw, f"a keyword read outside api() escapes the window rules: {raw}"
    reader = (STATIC / "reader.js").read_text(encoding="utf-8")
    body = reader.split("function enrichKwStat(", 1)[1].split("\n  }\n", 1)[0]
    assert body.index("/api/insights/window-note") < body.index("/api/insights/keyword-stats"), (
        "the reader's hover must ask the marker before any keyword read")
    lazy = reader.split("function _lazyFetch(", 1)[1].split("\n  }\n", 1)[0]
    assert "not_read" in lazy and "_notReadPane" in lazy


def test_api_refuses_polled_keyword_reads_and_retries_none_while_open():
    from tests.js_source_helper import function_body

    core = (STATIC / "app-core.js").read_text(encoding="utf-8")
    body = function_body(core, "api")
    assert "if (kwView && polled && _ooKwWindowSeenOpen) throw ooNotReadError" in body
    assert "(kwView && _ooKwWindowSeenOpen) ? 0" in body


def test_the_app_hover_asks_the_marker_before_a_keyword_read():
    boot = (STATIC / "app-boot.js").read_text(encoding="utf-8")
    seg = boot.split("async function load(el, term)", 1)[1]
    seg = seg[: seg.index("function onHover(")]
    assert seg.index("await ooWindowNoteInto(null)") < seg.index("/api/insights/keyword-stats")


def test_home_poll_is_the_only_polled_keyword_read():
    polled = []
    for p in _js_files():
        lines = p.read_text(encoding="utf-8").splitlines()
        for n, line in enumerate(lines):
            if KW.search(line) and "polled" in " ".join(lines[n:n + 2]):
                polled.append(p.name)
    assert polled == ["app-home.js"], polled
    home = (STATIC / "app-home.js").read_text(encoding="utf-8")
    assert "{polled: !now}" in home
    assert "if (e.skipped && box.querySelector(\".oo-not-read\")) return;" in home


@pytest.mark.parametrize("lang", LANGS)
def test_strings_x12_in_both_uis(lang):
    full = json.loads((STATIC / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
    simple = json.loads((STATIC / "simple" / "locales" / f"{lang}.json").read_text(encoding="utf-8"))["strings"]
    for key in (NOT_READ, BUTTON):
        assert full.get(key), (lang, key)
        assert simple.get(key), (lang, key)
        if lang != "en":
            assert full[key] != key and simple[key] == full[key], (lang, key)
