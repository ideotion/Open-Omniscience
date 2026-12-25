"""What the app says of two unfinished parts of itself: map extracts and country law.

A downloaded OpenStreetMap extract is read only when a person presses a button for a country (row 1365), and the law list
is a chosen set, not a country's law. The screens say so where the reader acts, and the coverage line comes from the stored
counts.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_STATIC = _ROOT / "src" / "static"
_NOT_READ = "Downloading an extract does not add it to the app's map data by itself: a country is read when you press"
_NOT_ALL_LAW = "The app does not collect all the laws of a country yet"


def _index() -> str:
    return (_STATIC / "index.html").read_text(encoding="utf-8")


def test_both_download_places_say_the_extract_is_not_read():
    html = _index()
    assert html.count(_NOT_READ) == 2
    regions = html.index('id="osm-region-list"')
    assert _NOT_READ in html[regions - 1500 : regions]
    assert "this app reads from OpenStreetMap" not in html
    assert "then read into the map data" not in (_STATIC / "app-map.js").read_text(encoding="utf-8")
    assert "cannot read a country for the first time yet" not in html + (_STATIC / "app-map.js").read_text(encoding="utf-8")


def test_the_law_screen_shows_stored_counts_and_its_limit():
    html = _index()
    panel = html[html.index('id="law-status"') : html.index('id="law-status"') + 1200]
    assert 'id="law-coverage"' in panel
    assert _NOT_ALL_LAW in panel
    assert "from official sources worldwide and track" not in html


def test_the_other_places_say_it_too():
    html = _index()
    assert "adding a country's history is a manual developer step today" in html
    assert "Wikipedia pages and a chosen set of laws" in html
    living = (_STATIC / "app-living.js").read_text(encoding="utf-8")
    assert "may still have a law in the list" in living
    assert "return caveat + gap + " in living


def test_the_coverage_line_is_made_of_the_counts():
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    proc = subprocess.run(  # noqa: S603
        ["node", str(_ROOT / "tests" / "law_osm_coverage_words_node_test.js")],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OK" in proc.stdout
