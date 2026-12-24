#!/usr/bin/env python3
"""
The KPI differ (R2, V1_PATHWAY §2.4) — two KPI snapshots -> a cycle report.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Reads two ``oo-kpi-1`` snapshots (from ``GET /api/diagnostics/kpi``, saved across
an improvement cycle) and reports, PER METRIC, whether it improved / regressed /
unchanged / same-measurement / not-measurable / not-comparable — computed from the
metric's declared ``direction`` (up / down / exact), never a blended verdict and NO
overall score. ``same-measurement`` is the pair whose two sides carry the SAME
``as_of``: a persisted figure quoted twice, which says nothing about whether the metric
moved.

Stdlib-only (runs without the app installed — the ``analyze_keyword_log.py``
pattern). A regression is a FINDING for the PLAN stage, not a CI failure, so the
exit code is 0 for any well-formed comparison. Only a malformed / schema-mismatched
input fails LOUD (exit 2) — two snapshots that are not both ``oo-kpi-1`` cannot be
compared honestly.

Usage:
    python3 scripts/kpi_diff.py OLD.json NEW.json          # human-readable table
    python3 scripts/kpi_diff.py OLD.json NEW.json --json    # machine JSON
"""

from __future__ import annotations

import argparse
import json
import math
import sys

_SCHEMA = "oo-kpi-1"
# The verdict for one metric across the two snapshots.
IMPROVED, REGRESSED, UNCHANGED = "improved", "regressed", "unchanged"
NOT_MEASURABLE, NOT_COMPARABLE, CHANGED = "not-measurable", "not-comparable", "changed"
# Both snapshots quote ONE measurement (identical ``as_of``). Reporting that as
# "unchanged" would read as "the metric held steady", when what actually held steady
# is that nobody re-measured — the difference matters most for the expensive
# instruments, which is exactly where a persisted value is repeated across a cycle.
SAME_MEASUREMENT = "same-measurement"


class KpiDiffError(Exception):
    """A malformed / incompatible snapshot — comparison cannot be honest."""


def load_snapshot(path: str) -> dict:
    """Load + validate one KPI snapshot. Fails LOUD on a bad file / wrong schema."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, RecursionError) as exc:  # JSONDecodeError is a ValueError; so is a >4300-digit integer
        raise KpiDiffError(f"{path}: cannot read a KPI snapshot ({exc})") from exc
    if not isinstance(data, dict) or data.get("schema") != _SCHEMA:
        raise KpiDiffError(
            f"{path}: not an {_SCHEMA} snapshot (schema={_plain(str(data.get('schema'))) if isinstance(data, dict) else '?'})"
        )
    if not isinstance(data.get("metrics"), list):
        raise KpiDiffError(f"{path}: snapshot has no 'metrics' list")
    for m in data["metrics"]:
        if isinstance(m, dict) and not isinstance(m.get("id"), (str, type(None))):
            raise KpiDiffError(f"{path}: a metric id is not text")
    return data


def _numeric(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def classify(old: dict | None, new: dict | None) -> str:
    """Classify one metric across the two snapshots from its direction-of-goodness.

    A metric missing from either side is not-comparable; a not-measurable value on
    either side is not-measurable (no delta can be computed); two sides quoting the
    SAME measurement (identical as_of) are same-measurement, never unchanged; otherwise
    up/down metrics compare values numerically and exact metrics compare their green
    verdict.
    """
    if old is None or new is None:
        return NOT_COMPARABLE
    ov, nv = old.get("value"), new.get("value")
    if ov is None or nv is None:
        return NOT_MEASURABLE
    oa, na = old.get("as_of"), new.get("as_of")
    if oa and na and oa == na:
        # One measurement seen twice, not two agreeing measurements.
        return SAME_MEASUREMENT
    direction = new.get("direction") or old.get("direction")
    if direction in ("up", "down"):
        if not (_numeric(ov) and _numeric(nv)):
            return NOT_COMPARABLE
        if ov == nv:
            return UNCHANGED
        better = (nv > ov) if direction == "up" else (nv < ov)
        return IMPROVED if better else REGRESSED
    # exact: value has no monotone goodness — the GREEN verdict is the goal.
    og, ng = old.get("verdict") == "green", new.get("verdict") == "green"
    if og != ng:
        return IMPROVED if ng else REGRESSED
    return UNCHANGED if ov == nv else CHANGED


def _bar_value(bar):
    """The bar's number, or None when no bar is set (or the entry is not a finite number)."""
    if not isinstance(bar, dict) or not _numeric(bar.get("value")):
        return None
    try:
        return bar["value"] if math.isfinite(bar["value"]) else None
    except OverflowError:  # an integer too large for a float: no honest bar
        return None


def _bar_key(bar):
    """What makes two bars the same bar: its number, its unit and the run that set it."""
    if _bar_value(bar) is None:
        return None
    prov = bar.get("provenance") if isinstance(bar.get("provenance"), dict) else {}
    return (bar["value"], str(bar.get("unit") or ""), str(prov.get("run") or ""))


def _block_bars(metric):
    """K13's blocks each carry their own bar: {block name: the block's bar entry}."""
    out: dict = {}
    verticals = (metric or {}).get("verticals")
    if not isinstance(verticals, list):
        return out
    for b in verticals:
        if isinstance(b, dict) and b.get("vertical"):
            out[str(b["vertical"])] = b.get("bar")
    return out


def _bar_run(bar):
    return _bar_key(bar)[2] if _bar_key(bar) else None


def _bar_unit(bar):
    return _bar_key(bar)[1] if _bar_key(bar) else None


def _moved_block_bars(old, new):
    ob, nb = _block_bars(old), _block_bars(new)
    return {k: {"old_bar": _bar_value(ob.get(k)), "new_bar": _bar_value(nb.get(k)),
                "old_unit": _bar_unit(ob.get(k)), "new_unit": _bar_unit(nb.get(k)),
                "old_run": _bar_run(ob.get(k)), "new_run": _bar_run(nb.get(k))}
            for k in sorted(set(ob) | set(nb)) if _bar_key(ob.get(k)) != _bar_key(nb.get(k))}


def _bar_note(label: str, old_bar, new_bar, old_run, new_run, old_unit=None, new_unit=None) -> str:
    """One bracketed note naming what moved: the number, the unit ("3 s -> 3 ms") and, when a bar is on both sides, the run.

    Never "3 -> 3": when only the run moved it says the bar was set again, and a unit-only change names both units."""
    label, old_run, new_run = _plain(label), _plain(old_run), _plain(new_run)
    same_value = old_bar == new_bar and old_bar is not None
    same_unit = (old_unit or "") == (new_unit or "")
    if same_value and same_unit:
        return f"  [{label} {_shown(old_bar, old_unit)}, {_run_moved(old_run, new_run, 'set again by run')}]"
    note = f"  [{label} {_shown(old_bar, old_unit, same_unit)} -> {_shown(new_bar, new_unit, same_unit)}"
    if old_bar is not None and new_bar is not None and (old_run or "") != (new_run or ""):
        note += f", {_run_moved(old_run, new_run, 'set by run')}"
    return note + "]"


def _run_moved(old_run, new_run, verb: str) -> str:
    """Never claims a run that is not recorded: a bar whose setting run vanished says so instead of "run ?"."""
    if not new_run:
        return f"setting run no longer recorded (was {old_run or '?'})"
    return f"{verb} {new_run} (was {old_run or '?'})"


def _plain(text):
    """One line of plain text: a hand-edited snapshot's unit, run or name cannot forge a report row."""
    if text is None:
        return None
    return "".join(ch if ch.isprintable() else "?" for ch in str(text))


def diff_snapshots(old: dict, new: dict) -> dict:
    """Per-metric cycle report (machine JSON). No overall score — per-category counts only."""
    old_by = {m.get("id"): m for m in old.get("metrics", []) if isinstance(m, dict)}
    new_by = {m.get("id"): m for m in new.get("metrics", []) if isinstance(m, dict)}
    rows: list[dict] = []
    for mid in sorted(set(old_by) | set(new_by), key=lambda x: (len(str(x)), str(x))):
        o, n = old_by.get(mid), new_by.get(mid)
        ref = n or o or {}
        rows.append({
            "id": mid,
            "name": ref.get("name"),
            "direction": ref.get("direction"),
            "classification": classify(o, n),
            "old_value": (o or {}).get("value"),
            "new_value": (n or {}).get("value"),
            "old_verdict": (o or {}).get("verdict"),
            "new_verdict": (n or {}).get("verdict"),
            # S08-02 S2: the bar each side was shown beside (None = no bar set). A bar that moved between the two
            # snapshots is reported on its own, never folded into the classification: a value judged against a new bar
            # has not improved or regressed by that fact.
            "old_bar": _bar_value((o or {}).get("bar")),
            "new_bar": _bar_value((n or {}).get("bar")),
            "bar_changed": _bar_key((o or {}).get("bar")) != _bar_key((n or {}).get("bar")),
            "old_bar_run": _bar_run((o or {}).get("bar")),
            "new_bar_run": _bar_run((n or {}).get("bar")),
            "old_bar_unit": _bar_unit((o or {}).get("bar")),
            "new_bar_unit": _bar_unit((n or {}).get("bar")),
            "block_bars_changed": _moved_block_bars(o, n),
        })
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["classification"]] = counts.get(r["classification"], 0) + 1
    return {
        "schema": "oo-kpi-diff-1",
        "old_generated_at": old.get("generated_at"),
        "new_generated_at": new.get("generated_at"),
        "metrics": rows,
        "counts": counts,  # per-category counts (a listing, not a blended score)
        "method": "per-metric improved/regressed/unchanged/same-measurement/not-measurable/"
                  "not-comparable from the declared direction-of-goodness; no blended verdict, "
                  "no score. same-measurement = both sides quote one persisted measurement "
                  "(identical as_of), so the pair is not evidence that the metric held steady. "
                  "A bar that moved (its number, unit or setting run), the measure's or a K13 block's, is "
                  "listed beside the row (bar_changed, block_bars_changed), never counted as a change "
                  "of the value.",
    }


def _shown(bar_value, unit=None, same_unit=True) -> str:
    if bar_value is None:
        return "no bar"
    unit = _plain(unit)
    if unit:
        return f"{bar_value} {unit}"
    return str(bar_value) if same_unit else f"{bar_value} (no unit)"


def format_report(report: dict) -> str:
    lines = [
        f"KPI cycle diff  ({_plain(str(report.get('old_generated_at')))}  ->  "
        f"{_plain(str(report.get('new_generated_at')))})",
        "-" * 72,
    ]
    for r in report["metrics"]:
        lines.append(
            f"  {_plain(str(r['id'])):4} {str(r['classification']):15} "
            f"{_plain(str(r['old_value'])):>10} -> {_plain(str(r['new_value'])):<10}  "
            f"({_plain(str(r['direction']))})  {_plain(r['name']) or ''}"
            + (_bar_note("bar", r["old_bar"], r["new_bar"], r.get("old_bar_run"), r.get("new_bar_run"),
                         r.get("old_bar_unit"), r.get("new_bar_unit"))
               if r.get("bar_changed") else "")
            + "".join(_bar_note(f"{k} bar", v["old_bar"], v["new_bar"], v.get("old_run"), v.get("new_run"),
                                v.get("old_unit"), v.get("new_unit"))
                      for k, v in (r.get("block_bars_changed") or {}).items())
        )
    lines.append("-" * 72)
    lines.append("  " + " · ".join(f"{k}: {v}" for k, v in sorted(report["counts"].items())))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Diff two oo-kpi-1 snapshots into a cycle report.")
    ap.add_argument("old", help="the earlier KPI snapshot (oo-kpi-1 JSON)")
    ap.add_argument("new", help="the later KPI snapshot (oo-kpi-1 JSON)")
    ap.add_argument("--json", action="store_true", help="emit the machine-readable JSON report")
    args = ap.parse_args(argv)
    try:
        old, new = load_snapshot(args.old), load_snapshot(args.new)
    except KpiDiffError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2  # a malformed/incompatible input fails loud; a regression does NOT
    report = diff_snapshots(old, new)
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    return 0  # reporting never gates — a regression is a PLAN-stage finding


if __name__ == "__main__":
    raise SystemExit(main())
