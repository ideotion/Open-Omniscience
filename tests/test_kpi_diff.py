"""
The KPI differ (R2, scripts/kpi_diff.py) — hand-computed fixture deltas.

Pins: classification by declared direction (up/down improved/regressed, exact by verdict),
not-measurable / not-comparable honesty, no blended verdict, exit 0 for a well-formed diff and
a LOUD exit 2 on a schema-mismatched input. Stdlib-only (imported from the script file, the
analyze_keyword_log pattern — runs without the app installed).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


def _mod():
    path = _ROOT / "scripts" / "kpi_diff.py"
    spec = importlib.util.spec_from_file_location("kpi_diff", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


kd = _mod()


def _m(mid, value, direction, verdict="green"):
    return {"id": mid, "name": mid, "value": value, "direction": direction, "verdict": verdict}


def _snap(metrics):
    return {"schema": "oo-kpi-1", "generated_at": "2026-07-14T00:00:00+00:00", "metrics": metrics}


def test_classify_down_metric_improvement():
    # a "down" metric (e.g. p95) getting smaller = improved.
    assert kd.classify(_m("K2", 600.0, "down"), _m("K2", 400.0, "down")) == "improved"
    assert kd.classify(_m("K2", 400.0, "down"), _m("K2", 600.0, "down")) == "regressed"


def test_classify_up_metric_regression():
    assert kd.classify(_m("K6", 40.0, "up"), _m("K6", 30.0, "up")) == "regressed"
    assert kd.classify(_m("K6", 40.0, "up"), _m("K6", 55.0, "up")) == "improved"


def test_classify_exact_uses_verdict_and_equal_is_unchanged():
    assert kd.classify(_m("K11", 100.0, "exact"), _m("K11", 100.0, "exact")) == "unchanged"
    # verdict flip on an exact metric:
    assert kd.classify(_m("K11", 98.0, "exact", "red"), _m("K11", 100.0, "exact", "green")) == "improved"
    assert kd.classify(_m("K11", 100.0, "exact", "green"), _m("K11", 98.0, "exact", "red")) == "regressed"


def test_classify_not_measurable_on_either_side():
    assert kd.classify(_m("K7", None, "up"), _m("K7", 50.0, "up")) == "not-measurable"
    assert kd.classify(_m("K7", 50.0, "up"), _m("K7", None, "up")) == "not-measurable"


def test_classify_missing_metric_is_not_comparable():
    assert kd.classify(None, _m("K13", 1, "exact")) == "not-comparable"
    assert kd.classify(_m("K13", 1, "exact"), None) == "not-comparable"


def test_diff_snapshots_counts_and_no_score_key():
    old = _snap([_m("K2", 600.0, "down"), _m("K6", 40.0, "up"), _m("K7", None, "up")])
    new = _snap([_m("K2", 400.0, "down"), _m("K6", 30.0, "up"), _m("K9", 1, "up")])
    r = kd.diff_snapshots(old, new)
    by = {row["id"]: row["classification"] for row in r["metrics"]}
    assert by["K2"] == "improved" and by["K6"] == "regressed"
    assert by["K7"] == "not-comparable"  # present old, absent new
    assert by["K9"] == "not-comparable"  # absent old, present new
    assert r["counts"]["improved"] == 1 and r["counts"]["regressed"] == 1
    # no blended score anywhere in the report keys
    for row in r["metrics"]:
        for k in row:
            assert not any(b in k.lower() for b in ("score", "ranking", "rating", "grade"))


def test_a_wrong_schema_error_carries_no_control_characters(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schema": "\x1b[2J\nok", "metrics": []}), encoding="utf-8")
    with pytest.raises(kd.KpiDiffError) as err:
        kd.load_snapshot(str(bad))
    assert "schema=?[2J?ok" in str(err.value)
    assert str(err.value).isprintable()


def test_load_rejects_wrong_schema_loud(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schema": "something-else", "metrics": []}), encoding="utf-8")
    with pytest.raises(kd.KpiDiffError):
        kd.load_snapshot(str(bad))


def test_main_exit_codes(tmp_path, capsys):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps(_snap([_m("K2", 600.0, "down")])), encoding="utf-8")
    b.write_text(json.dumps(_snap([_m("K2", 400.0, "down")])), encoding="utf-8")
    assert kd.main([str(a), str(b)]) == 0  # a regression/improvement never gates
    assert kd.main([str(a), str(b), "--json"]) == 0
    out = capsys.readouterr().out
    assert '"classification": "improved"' in out
    # a schema-mismatched input fails LOUD (exit 2)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schema": "nope", "metrics": []}), encoding="utf-8")
    assert kd.main([str(a), str(bad)]) == 2


# --------------------------------------------------------------------------- #
#  same-measurement: one persisted figure quoted twice is not evidence of stability
#  (added 2026-09-07 with K6's persisted resolver)
# --------------------------------------------------------------------------- #

def _mk(mid, value, direction, as_of, verdict="measured-no-bar"):
    return {"id": mid, "name": mid, "value": value, "direction": direction,
            "verdict": verdict, "as_of": as_of}


def test_two_snapshots_quoting_one_measurement_are_not_unchanged():
    """The trap this closes: an expensive instrument reports a PERSISTED value, so a
    cycle in which nobody re-ran it shows the identical figure on both sides. Calling
    that "unchanged" reads as "coverage held steady", when what held steady is that it
    was never re-measured."""
    a = _mk("K6", 12.2, "up", "2026-08-01T00:00:00+00:00")
    b = _mk("K6", 12.2, "up", "2026-08-01T00:00:00+00:00")
    assert kd.classify(a, b) == "same-measurement"
    assert kd.classify(a, b) != "unchanged"


def test_two_real_measurements_that_agree_are_still_unchanged():
    """NEGATIVE SPACE. The new classification keys on the as_of, never on the value:
    two genuine runs that happen to land on the same figure DID hold steady, and calling
    that same-measurement would hide a real result behind a caveat about staleness."""
    a = _mk("K6", 12.2, "up", "2026-08-01T00:00:00+00:00")
    b = _mk("K6", 12.2, "up", "2026-09-01T00:00:00+00:00")
    assert kd.classify(a, b) == "unchanged"
    c = _mk("K6", 15.0, "up", "2026-09-01T00:00:00+00:00")
    assert kd.classify(a, c) == "improved"
    assert kd.classify(c, a) == "regressed"


def test_metrics_without_an_as_of_are_unaffected_by_the_new_classification():
    """Live in-process metrics (K2, K11) stamp a fresh as_of every snapshot, and the
    not-measurable ones carry none at all — so the change is scoped by construction to
    the persisted case and cannot disturb the rest of the board."""
    a, b = _m("K2", 600.0, "down"), _m("K2", 400.0, "down")  # no as_of at all
    assert "as_of" not in a
    assert kd.classify(a, b) == "improved"
    # a missing as_of on ONE side is not a repeated measurement either
    assert kd.classify(_mk("K6", 9.0, "up", "2026-08-01T00:00:00+00:00"),
                       _m("K6", 9.0, "up")) == "unchanged"


def test_the_report_names_same_measurement_in_its_method_and_counts():
    a = _snap([_mk("K6", 12.2, "up", "2026-08-01T00:00:00+00:00")])
    b = _snap([_mk("K6", 12.2, "up", "2026-08-01T00:00:00+00:00")])
    r = kd.diff_snapshots(a, b)
    assert r["counts"] == {"same-measurement": 1}
    assert "same-measurement" in r["method"]
    assert "same-measurement" in kd.format_report(r)


def test_a_bar_that_moved_is_listed_and_never_counted_as_a_change():
    m = _mod()
    old = _snap([dict(_m("K7", 0.5, "up", "measured-no-bar"), bar=None)])
    new = _snap([dict(_m("K7", 0.5, "up", "measured-no-bar"),
                      bar={"value": 0.6, "provenance": {"run": "r"}})])
    row = m.diff_snapshots(old, new)["metrics"][0]
    assert row["old_bar"] is None and row["new_bar"] == 0.6 and row["bar_changed"] is True
    assert row["classification"] == "unchanged"
    assert "[bar no bar -> 0.6]" in m.format_report(m.diff_snapshots(old, new))
    same = m.diff_snapshots(old, old)["metrics"][0]
    assert same["bar_changed"] is False and same["block_bars_changed"] == {}


def test_a_k13_block_bar_that_moved_is_listed_and_a_reset_from_another_run_counts():
    m = _mod()
    prov_a, prov_b = {"run": "a"}, {"run": "b"}
    def k13(law_bar, osm_bar):
        return _snap([dict(_m("K13", 2, "up", "measured-no-bar"),
                           verticals=[{"vertical": "law", "bar": law_bar}, {"vertical": "osm", "bar": osm_bar}])])
    old = k13(None, {"value": 3, "provenance": prov_a})
    new = k13({"value": 12, "provenance": prov_a}, {"value": 3, "provenance": prov_b})
    row = m.diff_snapshots(old, new)["metrics"][0]
    assert row["block_bars_changed"] == {
        "law": {"old_bar": None, "new_bar": 12, "old_unit": None, "new_unit": "", "old_run": None, "new_run": "a"},
        "osm": {"old_bar": 3, "new_bar": 3, "old_unit": "", "new_unit": "", "old_run": "a", "new_run": "b"}}
    assert row["classification"] == "unchanged"
    report = m.format_report(m.diff_snapshots(old, new))
    assert "[law bar no bar -> 12]" in report and "[osm bar 3, set again by run b (was a)]" in report


def test_a_nan_bar_in_a_hand_made_snapshot_is_no_bar():
    m = _mod()
    s = _snap([dict(_m("K7", 0.5, "up", "measured-no-bar"), bar={"value": float("nan")})])
    row = m.diff_snapshots(s, s)["metrics"][0]
    assert row["new_bar"] is None and row["bar_changed"] is False


def _bar_snap(bar):
    return _snap([dict(_m("K7", 0.5, "up", "measured-no-bar"), bar=bar)])


def test_a_measure_bar_set_again_by_another_run_names_both_runs_in_the_json_and_the_report():
    m = _mod()
    old = _bar_snap({"value": 3, "unit": "s", "provenance": {"run": "a"}})
    new = _bar_snap({"value": 3, "unit": "s", "provenance": {"run": "b"}})
    report = m.diff_snapshots(old, new)
    row = report["metrics"][0]
    assert row["bar_changed"] is True and row["classification"] == "unchanged"
    assert (row["old_bar_run"], row["new_bar_run"]) == ("a", "b")
    assert (row["old_bar_unit"], row["new_bar_unit"]) == ("s", "s")
    assert "[bar 3 s, set again by run b (was a)]" in m.format_report(report)


def test_a_unit_only_change_names_both_units_and_claims_no_new_run():
    m = _mod()
    old = _bar_snap({"value": 3, "unit": "s", "provenance": {"run": "a"}})
    new = _bar_snap({"value": 3, "unit": "ms", "provenance": {"run": "a"}})
    text = m.format_report(m.diff_snapshots(old, new))
    assert "[bar 3 s -> 3 ms]" in text
    assert "set again" not in text and "set by run" not in text


def test_a_unit_and_run_change_names_both():
    m = _mod()
    old = _bar_snap({"value": 3, "unit": "s", "provenance": {"run": "a"}})
    new = _bar_snap({"value": 3, "unit": "ms", "provenance": {"run": "b"}})
    assert "[bar 3 s -> 3 ms, set by run b (was a)]" in m.format_report(m.diff_snapshots(old, new))


def test_a_bar_without_a_run_prints_a_question_mark():
    m = _mod()
    old = _bar_snap({"value": 3})
    new = _bar_snap({"value": 3, "provenance": {"run": "b"}})
    row = m.diff_snapshots(old, new)["metrics"][0]
    assert row["old_bar_run"] == "" and row["new_bar_run"] == "b"
    assert "[bar 3, set again by run b (was ?)]" in m.format_report(m.diff_snapshots(old, new))


def test_a_bar_whose_run_vanished_never_claims_it_was_set_again():
    m = _mod()
    old = _bar_snap({"value": 3, "unit": "s", "provenance": {"run": "a"}})
    new = _bar_snap({"value": 3, "unit": "s"})
    text = m.format_report(m.diff_snapshots(old, new))
    assert "[bar 3 s, setting run no longer recorded (was a)]" in text and "set again" not in text


def test_a_unit_that_appears_is_shown_as_no_unit_before():
    m = _mod()
    old = _bar_snap({"value": 3, "provenance": {"run": "a"}})
    new = _bar_snap({"value": 3, "unit": "s", "provenance": {"run": "a"}})
    assert "[bar 3 (no unit) -> 3 s]" in m.format_report(m.diff_snapshots(old, new))


def test_a_hand_made_unit_cannot_forge_a_report_row():
    m = _mod()
    old = _bar_snap({"value": 3, "unit": "s", "provenance": {"run": "a"}})
    new = _bar_snap({"value": 3, "unit": "s\n  K9   improved    1 -> 2", "provenance": {"run": "a"}})
    text = m.format_report(m.diff_snapshots(old, new))
    assert len(text.splitlines()) == 5 and "\n  K9" not in text and "s?  K9" in text


def test_hostile_numbers_and_shapes_are_no_bar_not_a_crash(tmp_path):
    m = _mod()
    huge = _bar_snap({"value": 10 ** 400})
    assert m.diff_snapshots(huge, huge)["metrics"][0]["new_bar"] is None
    odd = _snap([dict(_m("K13", 2, "up"), verticals=5)])
    assert m.diff_snapshots(odd, odd)["metrics"][0]["block_bars_changed"] == {}
    big = tmp_path / "big.json"
    big.write_text('{"schema": "oo-kpi-1", "metrics": [], "x": ' + "9" * 5000 + "}", encoding="utf-8")
    with pytest.raises(m.KpiDiffError):
        m.load_snapshot(str(big))


def test_the_text_report_prints_a_not_measured_or_missing_measure_without_crashing():
    m = _mod()
    old = _snap([_m("K1", None, "up", "not-measurable"), _m("K2", 1, "up")])
    new = _snap([_m("K1", 5, "up")])
    text = m.format_report(m.diff_snapshots(old, new))
    assert "K1" in text and "None -> 5" in text and "1 -> None" in text


def test_a_value_and_run_that_both_moved_name_the_run_too():
    m = _mod()
    old = _bar_snap({"value": 3, "unit": "s", "provenance": {"run": "a"}})
    new = _bar_snap({"value": 4, "unit": "s", "provenance": {"run": "b"}})
    assert "[bar 3 s -> 4 s, set by run b (was a)]" in m.format_report(m.diff_snapshots(old, new))


def test_hostile_ids_nesting_and_dates_fail_loud_or_print_plain(tmp_path):
    m = _mod()
    bad_id = tmp_path / "id.json"
    bad_id.write_text(json.dumps(_snap([{"id": ["x"], "value": 1}])), encoding="utf-8")
    deep = tmp_path / "deep.json"
    deep.write_text('{"schema": "oo-kpi-1", "metrics": [], "x": ' + "[" * 100000 + "]" * 100000 + "}",
                    encoding="utf-8")
    for p in (bad_id, deep):
        with pytest.raises(m.KpiDiffError):
            m.load_snapshot(str(p))
    snap = dict(_snap([_m("K1", 1, "up")]), generated_at="x\n  K9   improved    1 -> 2")
    assert len(m.format_report(m.diff_snapshots(snap, snap)).splitlines()) == 5
