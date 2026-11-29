"""Which members of the Diagnostics build are SCANS, what each costs, and the time Quick spends on them.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE SPLIT (R119, R124; docs/plans/2026-10-06-diagnostics-redesign/PLAN.md section 8). A build used to
run every member inside one exclusive window, so collection stood still for all of it: 9 to 48
minutes, measured over 17 builds. Most of that is not the records. Of the members, 60 read state
(histories, counts, settings, the session's own forensics) and took 163 to 225 s in every build
read; 16 re-read the corpus or time the machine, and took 380 to 2,661 s. So:

* the RECORDS run first, with collection still running, and
* the SCANS run after them, under the exclusive window, in one of two modes:
  - ``quick`` (the default): one shared budget, :data:`SCAN_BUDGET_S`, scans shortest first;
  - ``thorough``: every scan under its own 300 s deadline and no shared budget by default (R466); the operator's ``budget_min``
    sets one for one run, ``OO_DIAG_THOROUGH_BUDGET_S`` for the install (R757, amended to defer to R466).

A scan that does not fit is NAMED (``skipped-budget``, with its own estimate and the reason), never
dropped without a word and never written as a smaller version of itself.

WHAT THE NUMBERS PROTECT. :data:`SCAN_BUDGET_S` protects two costs, and nothing else: the time
collection is paused (the scans hold the machine exclusive), and the time before the user has a
file. It is not a size limit and not a quality bar. :data:`SCAN_FLOOR_S` protects a scan from being
started with so little time left that all it could do is begin: it is named as skipped, with the
reason, instead of being written as a file that gathered next to nothing. (A scan the budget cuts
after it has started is ``partial-deadline`` with what it had, the outcome eight members already
end with at their 300 s deadline.)

WHERE THE ESTIMATES COME FROM. ``est_s`` is the member's median wall time over the 17 field bundles
read on 2026-10-06 (``members.csv`` of the plan), taken over the builds in which it had work to do
and capped at the 300 s deadline every scan already ran under. Three members cost under a second in
the median over all 17 only because eleven builds declined them (the Light profile) or the machine
did; their figures here are the cost where they ran (300, 300 and 167 s). A build orders by THIS machine's own
figure for a scan it has timed before (:func:`machine_table`: its last wall time, scaled by the mention rows), and by
the field median only for one it has not: the card audit sits at 60.5 s in the table and took about 300 s on the
largest corpus every build (field report 2026-11-14 row 74). An estimate only ORDERS the
scans (shortest first, so that a Quick build runs as many as fit); it never decides that a scan is
too long: a scan starts if :data:`SCAN_FLOOR_S` are left, whatever it is expected to cost, and is
asked to stop at the time that is left. That bounds the pause, not to the second: a database scan stops at its next
progress check, Python work after its last query is not interrupted, and a scan that is not a database read is abandoned on
its thread, which runs on, so a scan can hold the window past the budget by that overrun (its ``wall_s`` against its ``deadline_s`` says by how much).

A scan an owner adds states its estimate by one line in :data:`SCAN_EST_S` (the slot table has no
estimate field); one that states none counts as :data:`DEFAULT_SCAN_S`. This module is a table and a few small functions. It reads nothing, opens no
file and imports nothing heavy, so the tests can pin it.
"""

from __future__ import annotations

import math
from typing import Any

#: The two modes. ``quick`` is what the panel asks for unless the user ticks Thorough.
MODES = ("quick", "thorough")

#: The time Quick spends on all the scans together, in seconds. It protects the collection pause and
#: the user's wait before there is a file (see the module docstring), and a scan that does not fit
#: is named in the manifest. A bound on what a scan is ASKED for, not a promise to the second: a scan's own deadline is the
#: smaller of its 300 s and the time left here, and one that does not stop on request can pass it (see the module docstring).
SCAN_BUDGET_S = 600.0

#: A scan is started only while at least this much of the budget is left.
SCAN_FLOOR_S = 30.0

#: The deadline every scan ran under before the budget existed, and the cost taken for a scan that
#: states no estimate: the longest a scan was ever allowed.
DEFAULT_SCAN_S = 300.0

#: THE THOROUGH BUILD'S DEFAULT SCAN BUDGET, in seconds: NONE (R466, the user's answer S3 = b: "none by default, so with no budget
#: set it behaves as today"). R757 (row 209) asked for a default total and was amended to defer to R466. So a Thorough build has no
#: total unless its operator sets one per run (``budget_min``) or for the install (``OO_DIAG_THOROUGH_BUDGET_S``, seconds); 17 scans
#: of up to 300 s each can then hold collection for 85 minutes, and a field build on a 12 M-mention corpus took 53.5
#: (RELEASE_0.5_GATE item 44). What a build ran under is in its manifest's ``scan_limits``, beside where each figure is changed.
THOROUGH_BUDGET_S: float | None = None

#: The environment variable that replaces :data:`THOROUGH_BUDGET_S` for an install, in seconds.
THOROUGH_BUDGET_ENV = "OO_DIAG_THOROUGH_BUDGET_S"

#: Where each limit can be changed, written into every manifest's ``scan_limits`` so the file says it itself.
LIMIT_OVERRIDES: dict[str, str] = {
    "thorough_total": (
        "budget_min (minutes) on POST /api/diagnostics/all-job for one run, the 'Stop scans after' field beside Thorough; "
        f"{THOROUGH_BUDGET_ENV} (seconds) for the install"
    ),
    "per_scan_cap": "OO_ALL_DIAG_DB_MEMBER_DEADLINE_S and OO_ALL_DIAG_NONDB_MEMBER_DEADLINE_S (seconds, 1 to 3600; records too)",
    "quick_total": "fixed: Quick's budget is the product's; tick Thorough for a longer build",
}

#: What a scan entry says when a limit stopped it, never a pass or a fail (R757).
STATUS_BUDGET_REACHED = "not finished, budget reached"
STATUS_NOT_STARTED = "not started, budget reached"
STATUS_CAP_REACHED = "not finished, its own time cap reached"

#: The 17 scans of the build, with ``est_s`` (see the module docstring for where each comes from).
SCAN_EST_S: dict[str, float] = {
    "country-code-duplicates.json": 20.0,
    "merge-diag.json": 25.5,
    # Row 531 (R870), not a field median: its one statement read the table in row order in 2.2 s on a 3 M-row plain
    # synthetic table here with a small cache, scaled to about 15 M rows and doubled for the encrypted file, then rounded
    # up. Replaced by this machine's own figure once it has run.
    "keyword-fanout.json": 30.0,
    "non-article-scan.json": 58.4,
    "card-audit.json": 60.5,
    "criteria-calibration.json": 61.8,
    "date-extraction.json": 64.9,
    "lemma-preview.json": 75.4,
    "article-length.json": 103.2,
    "keyword-growth.json": 113.3,
    "keyword-log-digest.json": 167.0,
    "keyword-engine.json": 231.0,
    "leads-quality.json": 275.0,  # field figure before row 18; 0.01 s from a fresh Home feed, else the producer pass
    "benchmark.json": 300.0,
    "bulletin-weekly.json": 300.0,  # field figure before row 18 dropped its cards section from the bundle (107 s to 29 s on 200k)
    "performance.json": 300.0,
    "source-audit.json": 300.0,
}


#: The topical classes of the zip, so a reader opening a bundle on a machine that crashed can go to
#: "memory" or "database" rather than read 50 file names (the manifest's ``area`` per member; R119).
#: A class says WHAT A MEMBER IS ABOUT, never how serious it is, and no member is in two.
AREAS = (
    "overview", "memory", "storage", "database", "sessions", "runs", "keywords",
    "interface", "sources", "ai", "selftests", "build", "osm",
)

#: Member to area, for every member ``bundle.py`` lists itself (the slots carry their own, in
#: ``diagnostics_slots``). ``tests/test_diagnostic_slots.py`` fails on a member without one.
MEMBER_AREAS: dict[str, str] = {
    "debug-bundle.json": "overview",
    "home-cards.json": "interface",
    "card-audit.json": "interface",
    "frontend-errors.json": "interface",
    "bulletin-weekly.json": "interface",
    "bulletin-language.json": "interface",
    "request-latency.json": "interface",
    "search-timing.json": "interface",
    "kpi.json": "interface",
    "elections-floor.json": "sources",
    "leads-quality.json": "interface",
    "keyword-engine.json": "keywords",
    "keyword-log-digest.json": "keywords",
    "keyword-growth.json": "keywords",
    "keyword-fanout.json": "keywords",
    "lemma-preview.json": "keywords",
    "month-occupancy.json": "keywords",
    "article-length.json": "keywords",
    "date-extraction.json": "keywords",
    "selftests.json": "selftests",
    "performance.json": "memory",
    "benchmark.json": "memory",
    "merge-diag.json": "memory",
    "columnar.json": "storage",
    "storage.json": "storage",
    "windows-locks.json": "storage",
    "fixity.json": "storage",
    "contention.json": "database",
    "slow-queries.json": "database",
    "schema-drift.json": "database",
    "corpus-integrity.json": "database",
    "country-code-duplicates.json": "database",
    "country-form.json": "database",
    "session-forensics.json": "sessions",
    "chronology.json": "sessions",
    "release-run.json": "sessions",
    "p0-validation.json": "sessions",
    "run-journal.json": "runs",
    "run-timeline.json": "runs",
    "soak-window.json": "runs",
    "wiki-lane-history.json": "runs",
    "source-audit.json": "sources",
    "non-article-scan.json": "sources",
    "criteria-calibration.json": "sources",
    "source-qualification-export.json": "sources",
    "qualification-integrity.json": "sources",
    "law-coverage.json": "sources",
    "law-ingest.json": "sources",
    "network.json": "sources",
    "ai.json": "ai",
    "ai-runs.json": "ai",
    "ai-activity.json": "ai",
    "freshness.json": "build",
}

#: What a member that nobody classified reads as; ``tests/test_diagnostic_slots.py`` fails on it.
UNCLASSIFIED_AREA = "unclassified"


def resolve_mode(requested: Any) -> str:
    """The mode a caller asked for. ``thorough`` for anything that is not a recognised name.

    The direction is deliberate: a typo, a stale client or a future mode name must never produce a
    SMALLER build than the user believes they asked for. A Quick build that was meant to be Thorough
    costs the scans that did not run; a Thorough one that was meant to be Quick costs time, which
    the progress text names while it runs. (A call that passes no mode at all, over HTTP, gets the
    route's own default, which is ``quick``: this function sees only what the caller wrote.)"""
    if not isinstance(requested, str):
        return "thorough"
    value = requested.strip().lower()
    return value if value in MODES else "thorough"


def scan_est_s(name: str, table: dict[str, float] | None = None) -> float:
    """What the scan ``name`` is expected to cost, in seconds; :data:`DEFAULT_SCAN_S` where none is stated."""
    return float((SCAN_EST_S if table is None else table).get(name, DEFAULT_SCAN_S))


def is_scan(name: str, table: dict[str, float] | None = None) -> bool:
    """Whether ``name`` is a scan (a member that re-reads the corpus or times the machine)."""
    return name in (SCAN_EST_S if table is None else table)


def split_members(
    members: list[tuple[str, Any]], table: dict[str, float] | None = None
) -> tuple[list[tuple[str, Any]], list[tuple[str, Any]]]:
    """``(records, scans)`` from a member list: records in the order given, scans shortest first.

    Ties keep the order of the list. With :func:`machine_table`'s figures the order also follows this machine's earlier builds, so
    two manifests can order the same corpus differently; each ``planned`` entry says which figure it was ordered by (``est_from``)."""
    est = SCAN_EST_S if table is None else table
    records = [m for m in members if m[0] not in est]
    scans = [m for m in members if m[0] in est]
    scans.sort(key=lambda m: scan_est_s(m[0], est))  # stable: ties keep the list's order
    return records, scans


#: Records that read what the scans WRITE, so they run after the scans: ``kpi.json`` resolves K5/K6 (keyword-engine), K7 (the date
#: diagnostics) and K8 (source-audit) from the records those scans persist (R706), and as a record before them it reported the
#: previous build's figures (field report 2026-11-14: K5 "not run" and K6 at 12.6 % beside keyword-engine.json's 19.8 %).
AFTER_SCANS: tuple[str, ...] = ("kpi.json",)


def after_scans(records: list[tuple[str, Any]]) -> tuple[list[tuple[str, Any]], list[tuple[str, Any]]]:
    """``(records, tail)``: the records in :data:`AFTER_SCANS` moved to a tail that runs after the scans, order kept."""
    return [m for m in records if m[0] not in AFTER_SCANS], [m for m in records if m[0] in AFTER_SCANS]


def operator_budget_s(minutes: Any) -> float | None:
    """The scan budget an operator set for a THOROUGH build, in seconds, or ``None`` for none (the build then runs under
    :func:`thorough_default_budget_s`, R757). Refuses a value that is not a finite number of minutes above zero with ``ValueError`` (the route
    answers 400), rather than reading a typo as "no limit" or as a limit nobody chose. No upper bound: the operator owns the
    pause, and a budget shorter than :data:`SCAN_FLOOR_S` simply runs no scan, each one named."""
    if minutes is None or (isinstance(minutes, str) and not minutes.strip()):
        return None
    try:
        value = float(minutes)
    except (TypeError, ValueError):
        raise ValueError("budget_min must be a number of minutes") from None
    seconds = value * 60.0
    # Checked AFTER the conversion: "1e307" minutes is finite and its seconds are not, and an infinite budget would start a
    # build the start answer cannot carry (JSON has no Infinity) and write an invalid manifest. No upper bound beyond that
    # (no fixed caps): a finite budget longer than every scan simply runs them all, exactly as no budget does.
    if not math.isfinite(value) or value <= 0 or not math.isfinite(seconds):
        raise ValueError("budget_min must be a finite number of minutes above zero")
    return seconds


def thorough_default_budget_s(env: dict[str, str] | None = None) -> tuple[float | None, str | None]:
    """``(seconds, set_by)``: the budget a Thorough build runs under when its operator set none for the run.

    ``(seconds, "environment")`` when :data:`THOROUGH_BUDGET_ENV` holds a finite number of seconds above zero; otherwise
    :data:`THOROUGH_BUDGET_S` with ``"default"``, which is ``(None, None)``: no budget (R466). A value that is not a number of
    seconds sets nothing, and :func:`scan_limits` says it was ignored rather than leaving the operator to guess."""
    import os

    raw = (os.environ if env is None else env).get(THOROUGH_BUDGET_ENV, "")
    try:
        value = float(str(raw).strip()) if str(raw).strip() else math.nan
    except ValueError:
        value = math.nan
    if math.isfinite(value) and value > 0:
        return value, "environment"
    return (THOROUGH_BUDGET_S, "default") if THOROUGH_BUDGET_S is not None else (None, None)


def scan_budget_for(mode: str, thorough_budget_s: float | None) -> float | None:
    """The one shared scan budget a build runs under: Quick's own :data:`SCAN_BUDGET_S`; for Thorough the operator's, else the
    install's (:func:`thorough_default_budget_s`), else ``None``: no budget (R466). An operator budget is never applied to
    Quick, whose budget is the product's."""
    if mode == "quick":
        return SCAN_BUDGET_S
    return thorough_budget_s if thorough_budget_s is not None else thorough_default_budget_s()[0]


def scan_budget_set_by(mode: str, thorough_budget_s: float | None) -> str | None:
    """Who set the budget :func:`scan_budget_for` returns: ``product`` (Quick), ``operator`` (``budget_min``),
    ``environment`` (:data:`THOROUGH_BUDGET_ENV`), or ``None`` when there is none."""
    if mode == "quick":
        return "product"
    if thorough_budget_s is not None:
        return "operator"
    return thorough_default_budget_s()[1]


def scan_limits(mode: str, thorough_budget_s: float | None, db_cap_s: float, nondb_cap_s: float) -> dict[str, Any]:
    """The manifest's ``scan_limits`` header (R757): the total a build's scans ran under (``None``: no total, R466), who set
    it, each scan's own cap, and where every one of them can be changed, so a reader never has to know the code to read the
    limits."""
    import os

    raw = str(os.environ.get(THOROUGH_BUDGET_ENV, "")).strip()
    ignored = bool(raw) and mode != "quick" and thorough_budget_s is None and thorough_default_budget_s()[1] != "environment"
    return {
        "mode": mode,
        "total_s": scan_budget_for(mode, thorough_budget_s),
        "total_set_by": scan_budget_set_by(mode, thorough_budget_s),
        "thorough_default_s": THOROUGH_BUDGET_S,
        **({"environment_ignored": f"{THOROUGH_BUDGET_ENV} is set but is not a number of seconds above zero"} if ignored else {}),
        "per_scan_cap_s": {"database": db_cap_s, "other": nondb_cap_s},
        "floor_s": SCAN_FLOOR_S,
        "override": dict(LIMIT_OVERRIDES),
        "at_limit": (
            f"a scan the total stopped reads '{STATUS_BUDGET_REACHED}' with what it had; one it never reached, "
            f"'{STATUS_NOT_STARTED}'; one its own cap stopped, '{STATUS_CAP_REACHED}'. None of them is a pass or a fail."
        ),
    }


def scan_status_text(outcome: str | None, budget_cut: bool) -> str | None:
    """The plain status a scan entry carries when a limit ended it (R757), ``None`` when none did."""
    if outcome == "skipped-budget":
        return STATUS_NOT_STARTED
    if outcome in ("partial-deadline", "skipped-deadline"):
        return STATUS_BUDGET_REACHED if budget_cut else STATUS_CAP_REACHED
    return None


def scan_deadline_s(cap_s: float, elapsed_s: float, budget_s: float | None) -> tuple[float | None, bool]:
    """The deadline a scan runs under, and whether the budget (not its own cap) is what sets it.

    ``cap_s`` is the scan's own deadline (300 s by default), ``elapsed_s`` the time the scans have
    taken so far, ``budget_s`` the shared budget (``None``: no budget, which no build passes since R757). Returns
    ``(None, False)`` when the scan must not start: fewer than :data:`SCAN_FLOOR_S` of the budget are
    left. Otherwise the smaller of the cap and the time left: what the scan is asked to stop at, so the budget bounds the
    pause up to the overrun of a scan that does not stop on request."""
    if budget_s is None:
        return cap_s, False
    left = budget_s - elapsed_s
    if left < SCAN_FLOOR_S:
        return None, False
    if left < cap_s:
        return left, True
    return cap_s, False


def scans_block(
    results: list[dict[str, Any]], *, mode: str, budget_s: float | None,
    table: dict[str, float] | None = None, basis: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The manifest's ``scans`` block: what was planned, what ran, what was cut and what was skipped.

    Built from the member results the build wrote, so it can never say something the members do not:
    ``planned`` is every scan that has an entry, in the order it was run; ``ran`` those that began
    (any outcome but a skip or a decline); ``partial`` those the deadline or the budget cut after
    they had gathered something; ``skipped`` those that never began for want of budget, each with
    its own estimate and the reason."""
    est = SCAN_EST_S if table is None else table
    scans = [r for r in results if r.get("file") in est]
    planned = [
        {"file": r["file"], "est_s": scan_est_s(r["file"], est), **({"est_from": basis[r["file"]]} if basis and r["file"] in basis else {})}
        for r in scans
    ]
    ran = [r["file"] for r in scans if r.get("outcome") not in ("skipped-budget", "declined-ram", "declined-light")]
    partial = [r["file"] for r in scans if r.get("outcome") == "partial-deadline"]
    skipped = [
        {"file": r["file"], "est_s": scan_est_s(r["file"], est), "reason": r.get("skipped_reason")}
        for r in scans if r.get("outcome") == "skipped-budget"
    ]
    declined = [r["file"] for r in scans if r.get("outcome") in ("declined-ram", "declined-light")]
    # ``ran`` counts a scan that began, whatever the budget left it: the ones the budget STOPPED are named here (a scan
    # whose deadline was the time the budget had left AND that ended on a deadline: partial with what it had, or cut to
    # nothing, which is ``skipped-deadline``), so the budget's effect is one list. A scan that had less than its own
    # 300 s left and finished anyway carries ``budget_cut`` on its entry (that was its deadline) and is not listed.
    cut_by_budget = [
        r["file"] for r in scans
        if r.get("budget_cut") and r.get("outcome") in ("partial-deadline", "skipped-deadline")
    ]
    return {
        "mode": mode,
        "scan_budget_s": budget_s,
        "floor_s": SCAN_FLOOR_S if budget_s is not None else None,
        "order": (
            "shortest estimate first (est_s: this machine's last time for the scan, scaled by its mention rows, where it has one "
            "and it is above the field median, else the field median; est_from says which), ties in the build's own order"
        ),
        "planned": planned,
        "ran": ran,
        "partial": partial,
        "cut_by_budget": cut_by_budget,
        "skipped": skipped,
        "declined": declined,
        "scan_seconds": round(sum(float(r.get("wall_s") or 0.0) for r in scans), 1),
    }


#: Where a build keeps how long each scan took, per scan, with the mention-row count of that day (the app-state key-value store).
SCAN_WALLS_KEY = "diagnostics.scan_walls.v1"


def walls_to_remember(results: list[dict[str, Any]], rows_now: int | None, at_iso: str) -> dict[str, dict[str, Any]]:
    """What a finished build teaches the next estimate: for each scan that did its own work, its wall time and the mention rows then.

    A scan that did not begin, was declined, or was stopped by the BUDGET's deadline (not its own) says nothing about its cost and is left
    out; one that FINISHED under a deadline the budget had shortened is kept (that is its whole cost, and without it a scan Quick runs late
    could never be timed lower); one that reached its own 300 s deadline is kept at that figure (it cost at least that). No rows reading, nothing to scale by: nothing kept."""
    if not rows_now or rows_now <= 0:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for r in results:
        name = r.get("file")
        if name not in SCAN_EST_S or r.get("outcome") not in ("ok", "partial-deadline"):
            continue
        if r.get("budget_cut") and r.get("outcome") != "ok":  # stopped by the BUDGET's deadline: says nothing of its own cost
            continue
        wall = r.get("wall_s")
        if isinstance(wall, int | float) and wall >= 0:
            out[str(name)] = {"wall_s": round(float(wall), 1), "rows": int(rows_now), "at": at_iso}
    return out


def machine_table(
    history: dict[str, Any] | None, rows_now: int | None, table: dict[str, float] | None = None, *, at_least_median: bool = True
) -> tuple[dict[str, float], dict[str, str]]:
    """Every scan's expected cost on THIS machine, and where each figure comes from (``this-machine`` or ``field-median``).

    A scan this machine has timed costs what it took here last time, scaled by the mention rows now against the rows then (an
    assumption: cost grows with them), and never more than its 300 s deadline; one it has not timed, or whose kept figure cannot be
    read as a time, costs the field median of :data:`SCAN_EST_S`. Field report 2026-11-14 row 74: the card audit, at 60.5 s in the
    field table, took about 300 s on that corpus every build, so Quick ran it fourth and it spent half the budget the scans after it
    were planned to have.

    ``at_least_median`` (what a build ORDERS by): a figure here below the field median is not used, because one cheap run is not the
    next run's cost (``leads-quality`` takes 0.01 s from a fresh Home feed and up to 240 s without one), and a scan ordered first on a
    cheap run would spend the budget exactly as the card audit did. Underestimating is the harm this table exists to stop; a scan
    ordered later than it needed only waits. The Thorough estimate (a sum, not an order) passes ``False``."""
    est = SCAN_EST_S if table is None else table
    hist = history if isinstance(history, dict) else {}
    out: dict[str, float] = {}
    basis: dict[str, str] = {}
    for name, table_s in est.items():
        median = min(DEFAULT_SCAN_S, float(table_s))
        h = hist.get(name)
        wall, rows = (h.get("wall_s"), h.get("rows")) if isinstance(h, dict) else (None, None)
        here: float | None = None
        if (
            isinstance(wall, int | float) and not isinstance(wall, bool)
            and isinstance(rows, int) and not isinstance(rows, bool) and rows > 0 and rows_now and rows_now > 0
        ):
            try:  # a damaged store can hold an integer too large for a float: that is no figure, never a failed build
                scaled = float(wall) * rows_now / rows
            except (OverflowError, ValueError):
                scaled = math.nan
            if math.isfinite(scaled) and scaled >= 0:
                here = round(min(DEFAULT_SCAN_S, scaled), 1)
        if here is not None and (not at_least_median or here > median):
            out[name], basis[name] = here, "this-machine"
        else:
            out[name], basis[name] = median, "field-median"
    return out, basis


def thorough_estimate(
    history: dict[str, Any] | None, rows_now: int | None, table: dict[str, float] | None = None
) -> dict[str, Any]:
    """How long a Thorough build is expected to hold the machine, read from THIS machine's earlier builds where it has them.

    The SUM of :func:`machine_table`, because the scans run one after another. It is an estimate and says so: the field table's own
    medians undershot on the largest corpus read (card-audit 60.5 s expected, 302 s taken)."""
    costs, basis = machine_table(history, rows_now, table, at_least_median=False)
    from_history = sum(1 for b in basis.values() if b == "this-machine")
    return {
        "est_s": round(sum(costs.values())),
        "scans": len(costs),
        "from_this_machine": from_history,
        "from_field_medians": len(costs) - from_history,
        "basis": (
            "each scan's time on this machine's last build, scaled by today's mention rows against that day's (an assumption: cost grows with them), "
            "never above its 300 s deadline; a scan not yet timed here uses the field median"
        ),
        "pauses_collection": True,
    }
