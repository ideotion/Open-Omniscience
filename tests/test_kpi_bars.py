"""S08-02 S2 / R1085: the KPI bars in Settings → Diagnostics, set from recorded values only.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The renderer is run as real code in node (``kpi_bars_node_test.js``). This file pins what node cannot see: the bars table
holds only numbers with their full provenance (Q1017 = a, V1-6: no bar from a guess), every measure and every K13 block
carries a ``bar`` key, a bar without provenance fails the self-test, the panel sits in the Diagnostics panel and reads the
one KPI GET only on a click, and every string is keyed in all twelve locales.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from src.monitoring import kpi as K
from tests.js_source_helper import function_body

_ROOT = Path(__file__).resolve().parents[1]
_STATIC = _ROOT / "src" / "static"

_STRINGS = [
    "Measures and their bars",
    "Each measure beside the bar it is judged against. A bar is set only from values that real runs recorded; where no "
    "run has recorded a value, it says so.",
    "Show the measures",
    "Reads the measures this install has recorded, in one quick read: nothing is scanned and nothing goes online. Hover a "
    "measure for its method.",
    "KPI bar", "no bar set yet", "value", "The target the V1 board states for this measure.", "target", "not judged against this bar yet", "not measured yet", "recorded", "as of", "n = {n}",
    "A bar is set only from values that real runs recorded, never from a guess.",
    "Set from the run {run} on {corpus}, {date}, on {machine} ({release}).",
]

_PROV = {"run": "dates-2026-12-01", "corpus": "the maintainer's corpus", "date": "2026-12-01",
         "machine": "reference VM", "release": "0.7.0"}


def test_kpi_bars_node_suite() -> None:
    proc = subprocess.run(["node", str(_ROOT / "tests" / "kpi_bars_node_test.js")],  # noqa: S607
                          capture_output=True, text=True, encoding="utf-8", check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "all assertions passed" in proc.stdout


def test_no_bar_is_set_until_a_recorded_run_sets_one() -> None:
    """No release has recorded the lane values yet, so the table is empty: a session never writes a number from a guess."""
    assert K._BARS == {}, "a bar was set: it needs the run that recorded its values (Q1017 = a) and a ruling"
    for key in K._BARS:
        assert key in {s["id"] for s in K._SPECS} or key.startswith("K13."), key


def test_every_measure_and_every_k13_block_carries_a_bar_key() -> None:
    snap = K.kpi_snapshot()
    for m in snap["metrics"]:
        assert "bar" in m and m["bar"] is None, m["id"]
        for block in m.get("verticals") or []:
            assert "bar" in block and block["bar"] is None, block.get("vertical")
    assert K.run_kpi_selftest()["passed"]


@pytest.mark.parametrize("bad", [
    {"value": 0.6},                                                   # no provenance at all
    {"value": 0.6, "provenance": {**_PROV, "machine": ""}},           # one field empty
    {"value": float("nan"), "provenance": _PROV},                     # not a finite number
    {"value": True, "provenance": _PROV},                             # a bool is not a figure
    {"value": "0.6", "provenance": _PROV},                            # a string is not a figure
])
def test_a_bar_without_a_recorded_run_fails_the_selftest(monkeypatch, bad) -> None:
    monkeypatch.setattr(K, "_BARS", {"K7": bad})
    assert not K.bar_is_honest(bad)
    result = K.run_kpi_selftest()
    assert not result["passed"]
    assert any(c["name"] == "bars_table_honest" and not c["passed"] for c in result["checks"])
    k7 = next(m for m in K.kpi_snapshot()["metrics"] if m["id"] == "K7")
    assert k7["bar"] is None, "a bar without its recorded run is never served"


def test_a_bar_on_a_measure_with_a_stated_target_is_refused(monkeypatch) -> None:
    """K2 and K11 are judged against the target the V1 board states: a recorded bar there would sit beside a verdict
    judged against another number, so it is never served and the self-test names it."""
    monkeypatch.setattr(K, "_BARS", {"K2": {"value": 450, "unit": "ms", "provenance": dict(_PROV)}})
    k2 = next(m for m in K.kpi_snapshot()["metrics"] if m["id"] == "K2")
    assert k2["bar"] is None
    assert not K.run_kpi_selftest()["passed"]


# "K99", "k7" and "" were already refused by the open-target check; the dotted keys pin _bar_key_known itself.
@pytest.mark.parametrize("key", ["K99", "k7", "K7.law", "K13.lawx", "K13.", "", "K13.law.x"])
def test_a_bar_under_a_key_the_board_does_not_have_fails_the_selftest(monkeypatch, key) -> None:
    """A misspelt key serves nothing and would sit in the table unseen: the self-test names it."""
    monkeypatch.setattr(K, "_BARS", {key: {"value": 1, "provenance": dict(_PROV)}})
    assert K.bar_for(key) is None
    assert not K.run_kpi_selftest()["passed"]


def test_the_k13_bar_keys_follow_the_blocks_the_board_builds() -> None:
    k13 = next(m for m in K.kpi_snapshot()["metrics"] if m["id"] == "K13")
    assert tuple(b["vertical"] for b in k13["verticals"]) == K.K13_BLOCKS
    assert all(K._bar_key_known(f"K13.{v}") for v in K.K13_BLOCKS)


def test_a_bar_with_its_provenance_is_served_beside_the_value(monkeypatch) -> None:
    monkeypatch.setattr(K, "_BARS", {"K7": {"value": 0.6, "unit": "share", "provenance": dict(_PROV)},
                                     "K13.law": {"value": 12, "provenance": dict(_PROV)}})
    snap = K.kpi_snapshot()
    k7 = next(m for m in snap["metrics"] if m["id"] == "K7")
    assert k7["bar"] == {"value": 0.6, "unit": "share", "provenance": _PROV}
    k13 = next(m for m in snap["metrics"] if m["id"] == "K13")
    law = next(b for b in k13["verticals"] if b["vertical"] == "law")
    assert law["bar"]["value"] == 12 and law["bar"]["provenance"] == _PROV
    # The served bar is a copy: editing it never edits the table.
    k7["bar"]["provenance"]["run"] = "edited"
    assert K._BARS["K7"]["provenance"]["run"] == _PROV["run"]
    assert K.run_kpi_selftest()["passed"]


def test_the_bars_sit_in_the_diagnostics_panel_and_load_only_on_a_click() -> None:
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    start = html.index('id="diagnostics-panel"')
    panel = html[start:html.index("</section>", start)]
    assert 'id="diag-kpi-bars"' in panel, "the bars left Settings > Diagnostics (R1085)"
    assert 'data-on-click="renderKpiBars(this)"' in panel, "the bars load on a click, never on open"
    lib = (_STATIC / "app-library.js").read_text(encoding="utf-8")
    assert 'api("/api/diagnostics/kpi")' in function_body(lib, "renderKpiBars")
    on = (_STATIC / "oo-on.js").read_text(encoding="utf-8")
    assert on.count('"renderKpiBars"') == 2, "the click binding must be in the allowlist and the click row"


def test_every_bars_string_is_keyed_in_all_twelve_locales() -> None:
    lib = (_STATIC / "app-library.js").read_text(encoding="utf-8")
    for s in ("no bar set yet", "not measured yet", "Set from the run {run} on {corpus}, {date}, on {machine} ({release})."):
        assert f'"{s}"' in lib, s
    missing = []
    locales = sorted((_STATIC / "locales").glob("*.json"))
    assert len(locales) == 12
    for path in locales:
        data = json.loads(path.read_text(encoding="utf-8"))
        for s in _STRINGS:
            if not str(data.get(s, "")).strip():
                missing.append(f"{path.name}: {s[:48]!r}")
            elif s.count("{") and path.name != "en.json":
                for hole in ("{run}", "{corpus}", "{date}", "{machine}", "{release}", "{n}"):
                    if hole in s:
                        assert hole in data[s], f"{path.name}: {hole} lost in {s[:40]!r}"
    assert not missing, missing
