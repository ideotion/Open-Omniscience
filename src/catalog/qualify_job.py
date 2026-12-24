"""
Bulk source QUALIFICATION as a background job — draining the candidate backlog.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

2026-07-23 field-feedback workflow, slice S1.2 (see the ledger CLAUDE.md "SOURCE
QUALIFICATION" thread). The steady-state RIDE-ALONG
(:func:`src.catalog.qualification.advance_qualification`, ``qualification_per_pass=5``
per online collection pass) cannot honestly drain a backlog of tens of thousands of
Wikidata-discovered candidates in reasonable time — measured on the maintainer's
2026-07-23 field diagnostics: 42,612–66,697 candidates at 5/pass (~4 passes/hour) is
90+ days. This worker runs :func:`src.catalog.qualification.run_qualification_pass`
REPEATEDLY, in bounded BATCHES, as a cancellable background job, until the backlog is
drained or the run is stopped/paused.

NO PERSISTED CURSOR (unlike ``src.catalog.discover_job``'s ``world_discovery.json``):
the correctness net here is the DATABASE ITSELF — ``Source.status`` is the durable
progress marker (a candidate LEAVES the unqualified pool the moment it is stamped
qualified/disqualified, and the re-qualification ladder's own append-only attempt
history already tracks disqualified retries), so a cancel/crash/restart just means
"run again": :func:`~src.catalog.qualification.select_unqualified` /
:func:`~src.catalog.qualification.select_due_disqualified` will never re-propose an
already-stamped source. This is a deliberate simplification versus the world-discovery
job, which DOES need a file cursor because "a country" isn't a persisted row with its
own durable state the way a Source row is.

Memory-guard aware, exactly like the collector's own pass loop: before each batch the
run polls the SAME process-wide ``MemoryGuard`` singleton the scheduler consults
(``src.scheduler.memguard.memory_guard``) and pauses cleanly — honestly named, never a
silent stall — when it is engaged, so a bulk run never pushes a low-RAM machine over
the edge just to drain the backlog faster. It does NOT auto-resume (the same
convention as the world-discovery job): a paused run is restarted explicitly.

No score anywhere. A NO-PROGRESS run (several consecutive batches that judge nothing —
e.g. a persistent glut of feed-less, evidence-less candidates sitting at the front of
the FIFO queue, per the 2026-07-23 zero-evidence fix in ``qualification.py``) is
detected and the run stops HONESTLY rather than spinning forever on candidates it can
never resolve — mirrors ``discover_job.py``'s ``_MAX_CONSECUTIVE_FAILURES`` convention.

KNOWN, ACCEPTED CONCURRENCY RISK (adversarial review, 2026-07-23, recorded rather than
silently missed): this job and the steady-state ride-along use INDEPENDENT sessions
with no row-level locking between them, so both could select overlapping candidates
before either commits (``per_source_metrics`` is a whole-corpus scan that takes real
wall-clock time). The single-writer GATE still serialises the actual COMMITS, so the
worst outcome is a redundant ``SourceQualificationAttempt`` row and a minor skew to
``consecutive_disqualifications`` for a source judged twice in the same window — never
data loss or a corrupted stamp (the last commit's verdict simply wins, and it is always
a real evaluation, not a guess). NOT fixed here: the fix would need real coordination
(e.g. a claimed-candidate lock) for a narrow, low-probability window with a bounded,
non-corrupting worst case — out of scope for this slice; revisit if it is ever measured
to matter in practice (the project's own "reproducer-first for gate-hold riders" rule).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime

from src.jobs.background import Framed

_LOG = logging.getLogger(__name__)

# Consecutive batches with ZERO stamped progress (qualified + disqualified == 0)
# before an honest stop — protects against spinning forever on a run of candidates
# that can never be resolved (no reachable feed, no prior evidence).
_MAX_CONSECUTIVE_NO_PROGRESS = 10

# A small pause between batches: politeness + a chance for the memory guard's next
# poll to reflect a fresh reading, never a tight hot loop.
_DEFAULT_SLEEP_S = 0.5


def initial_backlog_estimate(session) -> dict:
    """Cheap COUNTS only (never a fabricated total) of what a bulk run would face:
    the never-yet-qualified pool (the bulk of any real backlog) and the currently-due
    re-qualification pool (small, and itself grows/shrinks on the ladder's own clock —
    stated honestly as a SEPARATE, dynamic figure, not folded into one misleading
    total)."""
    from datetime import UTC as _UTC
    from datetime import datetime as _dt

    from src.catalog.qualification import STATUS_UNQUALIFIED, select_due_disqualified
    from src.database.models import Source
    from src.database.stand_in import not_a_stand_in_source

    unqualified = int(
        session.query(Source).filter_by(status=STATUS_UNQUALIFIED).filter(not_a_stand_in_source()).count()
    )
    due = len(select_due_disqualified(session, now=_dt.now(_UTC), limit=10_000))
    return {"unqualified": unqualified, "due_disqualified": due}


def run_bulk_qualification(
    ctx,
    *,
    batch_size: int = 20,
    fetcher=None,
    session_factory=None,
    sleep_s: float = _DEFAULT_SLEEP_S,
    now_fn=None,
) -> dict:
    """Drain the qualification backlog in bounded batches until it is empty, the run
    is cancelled, airplane mode engages, or the memory guard trips.

    ``ctx`` is the :class:`src.jobs.background.JobContext` (cooperative stop +
    progress). ``fetcher``/``session_factory``/``now_fn`` are test seams; production
    builds a real :class:`~src.safety.fetcher.EthicalFetcher` via
    :func:`src.safety.fetcher.make_fetcher` and uses the app's ``session_scope``.
    Returns an honest summary — ``complete`` is True only when a batch call finds
    NOTHING left to evaluate; a pause/stop names its reason.
    """
    from src.ingest import kill_switch_active, transport_stopped
    from src.scheduler import memguard

    if session_factory is None:
        from src.database.session import session_scope

        session_factory = session_scope
    if fetcher is None:
        from src.safety.fetcher import make_fetcher

        fetcher = make_fetcher()

    with session_factory() as db:
        backlog = initial_backlog_estimate(db)
    total_backlog = backlog["unqualified"] + backlog["due_disqualified"]

    totals = {
        "batches_run": 0, "evaluated": 0, "qualified": 0, "disqualified": 0,
        "no_evidence": 0, "trial_fetch_errors": 0,
        # R845: sources not judged on too little or too old evidence, and of them how many have no dated article.
        "not_enough_data": 0, "not_enough_data_undated": 0,
    }
    consecutive_no_progress = 0
    streak_not_enough = 0
    # Every line below is a Framed string: the English sentence exactly as before, plus
    # the keyed frame the task managers and the Sources panel write in the UI language
    # (click-through B19, Q12).
    paused_reason: Framed | None = None
    declined: dict | None = None
    complete = False
    cohort: dict | None = None

    def _pause_check() -> bool:
        """Consulted every few thousand rows INSIDE the whole-corpus scan (S5.2). The guard
        polled only between batches, so the largest transient in the pass was the one part
        of it nothing could interrupt. ``poll()`` is the same call the loop above makes, so
        the two can never disagree about the machine."""
        return bool(memguard.memory_guard.poll())

    ctx.set_progress(done=0, total=total_backlog, detail=Framed("starting…", "starting…"))

    while True:
        if ctx.stopping:
            paused_reason = _fixed("cancelled — progress is saved (each source's status), start again to resume")
            break
        if kill_switch_active():
            paused_reason = _fixed("airplane mode engaged — progress is saved, start again to resume")
            break
        if transport_stopped(fetcher):
            paused_reason = _fixed("the fetch mode changed or could not be read — progress is saved, start again to resume")
            break
        if memguard.memory_guard.poll():
            paused_reason = _memory_paused(memguard.memory_guard.state().get("reason") or "memory pressure")
            break

        now = now_fn() if now_fn is not None else datetime.now(UTC)
        with session_factory() as db:
            # S5.1: the COHORT baselines are frozen once per RUN, not once per batch. The
            # measured cost was ~131.8 MiB of Python plus the connection's page cache per
            # call, and a batch of 20 candidates does not change a corpus-wide cohort -- so
            # every batch after the first was paying for the same numbers again. This loop
            # is what "a run" means, which is why the freeze is owned HERE rather than
            # hidden in a module-level cache with a guessed lifetime. Passed as a PROVIDER
            # so a pass with no candidates never triggers it at all.
            def _cohort(db=db) -> dict:
                nonlocal cohort
                if cohort is None:
                    cohort = freeze_cohort(db, should_pause=_pause_check)
                return cohort

            result = qualification_pass(
                db, fetcher, batch_size, now,
                cohort_provider=_cohort, should_pause=_pause_check,
            )
        if result.get("paused"):
            # S5.2: the scan itself gave up under pressure. Nothing was stamped.
            paused_reason = _memory_paused(str(result.get("reason") or "memory pressure"))
            break
        if result.get("skipped") == "memory":
            # QUAL-1 (field round 2026-09-24): the pass DECLINED its whole-corpus scan
            # below the memory floor (S1.3) and said so -- and this loop read its
            # ``evaluated: 0`` as "the backlog is empty", marked the run complete, and
            # broke before updating its progress, so every field machine showed
            # "done [0/79977] starting…". A decline is a named refusal, carried to the
            # result and the progress line with the switch that lifts it; never complete.
            env = str(result.get("override_env") or "OO_ALLOW_BIG_SCANS")
            declined = {k: result.get(k) for k in ("reason", "reason_i18n", "reason_vars",
                                                   "available_mb", "need_mb", "caveat")}
            declined["override_env"] = env
            why = str(result.get("reason") or "below the memory floor")
            # The reason rides as its own keyed clause when the floor sent one, so the
            # progress line is not a translated frame around an English measurement.
            why_value: object = (
                {"i18n": result["reason_i18n"], "vars": result.get("reason_vars") or {}}
                if result.get("reason_i18n") else why
            )
            paused_reason = Framed(
                "declined on this machine: " + why
                + f" — nothing was judged; restart the app with {env}=1 to run it anyway",
                "declined on this machine: {reason} — nothing was judged; "
                "restart the app with {env}=1 to run it anyway",
                reason=why_value, env=env,
            )
            ctx.set_progress(done=0, total=total_backlog, detail=paused_reason)
            break
        if result.get("skipped") == "airplane mode engaged":
            # R617 (R614): a Stop touched the batch's first trial, still engaged or cleared again, so the pass judged nothing and
            # deferred the batch. Its ``evaluated: 0`` is not an empty backlog: the run pauses as the check at the top does.
            paused_reason = _fixed("airplane mode engaged — progress is saved, start again to resume")
            break

        if result.get("skipped") == "fetch mode changed":  # row 1349: the same, for a change of the fetch mode
            paused_reason = _fixed("the fetch mode changed or could not be read — progress is saved, start again to resume")
            break

        evaluated = int(result.get("evaluated", 0))
        totals["batches_run"] += 1
        if evaluated == 0:
            complete = True
            break

        qualified = int(result.get("qualified", 0))
        disqualified = int(result.get("disqualified", 0))
        totals["evaluated"] += evaluated
        totals["qualified"] += qualified
        totals["disqualified"] += disqualified
        totals["no_evidence"] += int(result.get("no_evidence", 0))
        totals["not_enough_data"] += int(result.get("not_enough_data", 0))
        totals["not_enough_data_undated"] += int(result.get("not_enough_data_undated", 0))
        totals["trial_fetch_errors"] += int(result.get("trial_fetch_errors", 0))

        progressed = qualified + disqualified
        consecutive_no_progress = 0 if progressed else consecutive_no_progress + 1
        # Row 494: how many of the batches in the current no-progress run judged nothing for lack of data (R845), so the
        # breaker's reason names that cause too, never only "no evidence".
        streak_not_enough = 0 if progressed else streak_not_enough + int(result.get("not_enough_data", 0))
        # EVERY batch reports, including one that judged nothing. This used to sit after
        # the no-progress breaker, so a run whose batches all came back no-evidence never
        # reported once: the 0.4 release run's job ended "done", "starting…", 0 of 17,082,
        # which reads as a job that did nothing rather than one that tried 200 candidates
        # and could not judge any of them.
        ctx.set_progress(
            done=totals["evaluated"],
            total=max(total_backlog, totals["evaluated"]),  # the estimate is a floor, not a cap
            detail=Framed(_tally(totals) + " so far",
                          "so far: {qualified} · {disqualified} · {no_evidence} · {not_enough}" if _has_not_enough(totals)
                          else "so far: {qualified} · {disqualified} · {no_evidence}", **_tally_vars(totals)),
        )
        _ned = int(result.get("not_enough_data", 0))
        if consecutive_no_progress >= _MAX_CONSECUTIVE_NO_PROGRESS and evaluated and _ned >= evaluated:
            # R845: the last batch was all judged-for-nothing on too little or too old evidence, which is not
            # "no reachable feed / no prior articles": it says what did happen.
            paused_reason = _fixed(
                "Stopped: every source in the last batch has not enough data yet "
                "(fewer than 5 articles, or none in the last 180 days)."
            )
            break
        if consecutive_no_progress >= _MAX_CONSECUTIVE_NO_PROGRESS and streak_not_enough:
            # Row 494: part of the run judged nothing for lack of data (R845), not for lack of evidence: both causes named.
            paused_reason = Framed(
                f"stopped after {consecutive_no_progress} consecutive batches that judged no source — the remaining "
                "candidates had no evidence to judge (no reachable feed / no prior articles) or not enough data yet "
                "(fewer than 5 articles, or none in the last 180 days); they stay unqualified and will be retried on a "
                "later run",
                "stopped after {n} consecutive batches that judged no source — the remaining candidates had no evidence "
                "to judge (no reachable feed / no prior articles) or not enough data yet (fewer than 5 articles, or none "
                "in the last 180 days); they stay unqualified and will be retried on a later run",
                n=consecutive_no_progress,
            )
            break
        if consecutive_no_progress >= _MAX_CONSECUTIVE_NO_PROGRESS:
            paused_reason = Framed(
                f"stopped after {consecutive_no_progress} consecutive batches with no "
                "evidence to judge — the remaining candidates could not be evaluated "
                "(no reachable feed / no prior articles); they stay unqualified and "
                "will be retried on a later run",
                "stopped after {n} consecutive batches with no evidence to judge — the "
                "remaining candidates could not be evaluated (no reachable feed / no prior "
                "articles); they stay unqualified and will be retried on a later run",
                n=consecutive_no_progress,
            )
            break

        if sleep_s and evaluated:
            time.sleep(sleep_s)

    # THE LAST THING THE TASK MANAGER SHOWS IS WHY THE RUN ENDED. The reason lived only in
    # the job's result, so every surface that reads a job's progress line (the task
    # manager's row, the expedition digest) kept showing the last batch's tally -- or
    # "starting…" -- under a state of "done", whichever way the run actually ended. The
    # declined path already wrote its own line and is left as it is.
    if declined is None:
        ctx.set_progress(
            done=totals["evaluated"],
            total=max(total_backlog, totals["evaluated"]),
            detail=(
                Framed(f"{paused_reason} ({_tally(totals)})",
                       "{reason} ({qualified} · {disqualified} · {no_evidence} · {not_enough})" if _has_not_enough(totals)
                       else "{reason} ({qualified} · {disqualified} · {no_evidence})",
                       reason=_phrase(paused_reason), **_tally_vars(totals))
                if paused_reason
                else Framed("finished: nothing left to judge (" + _tally(totals) + ")",
                            "finished: nothing left to judge ({qualified} · {disqualified} · {no_evidence} · {not_enough})"
                            if _has_not_enough(totals)
                            else "finished: nothing left to judge ({qualified} · {disqualified} · {no_evidence})",
                            **_tally_vars(totals))
            ),
        )

    summary: dict = {"complete": complete, **totals, "initial_backlog": backlog}
    if paused_reason:
        summary["paused_reason"] = str(paused_reason)
        # The keyed twin, so the Sources panel writes the reason in the UI language.
        summary["paused_reason_i18n"] = paused_reason.i18n
        summary["paused_reason_vars"] = dict(paused_reason.vars)
    if declined is not None:
        summary["declined"] = declined
    return summary


def _has_not_enough(totals: dict) -> bool:
    """Row 494: whether a tally frame carries the not-enough-data slot (``{not_enough}``). Only when that count is above 0,
    so a run with none keeps its frames, and their translations, exactly as before."""
    return int(totals.get("not_enough_data", 0)) > 0


def _tally(totals: dict) -> str:
    line = (
        f"{totals['qualified']} qualified · {totals['disqualified']} disqualified · "
        f"{totals['no_evidence']} no-evidence"
    )
    if _has_not_enough(totals):
        line += f" · {int(totals['not_enough_data'])} not enough data yet"
    return line


def _tally_vars(totals: dict) -> dict:
    """The tally as keyed phrases, each count with its noun in ONE frame chosen by the
    count -- the pairs the Sources panel's own final line uses (app-ai-tools.js)."""
    def phrase(n: int, one: str, many: str) -> dict:
        return {"i18n": one if n == 1 else many, "vars": {"n": n}}

    out = {
        "qualified": phrase(totals["qualified"], "{n} source qualified", "{n} sources qualified"),
        "disqualified": phrase(totals["disqualified"], "{n} source disqualified", "{n} sources disqualified"),
        "no_evidence": phrase(totals["no_evidence"], "{n} source with no evidence yet",
                              "{n} sources with no evidence yet"),
    }
    if _has_not_enough(totals):
        # Row 494: the Sources panel's own phrases (app-ai-tools.js _qualNotEnough), already keyed in every language.
        n, m = int(totals["not_enough_data"]), int(totals.get("not_enough_data_undated", 0))
        if n == 1:
            key = ("{n} source with not enough data yet (it has no dated articles)" if m
                   else "{n} source with not enough data yet")
        else:
            key = ("{n} sources with not enough data yet ({m} of them have no dated articles)" if m
                   else "{n} sources with not enough data yet")
        out["not_enough"] = {"i18n": key, "vars": {"n": n, "m": m} if m and n != 1 else {"n": n}}
    return out


def _fixed(text: str) -> Framed:
    """A fixed sentence: its own frame."""
    return Framed(text, text)


def _memory_paused(reason: str) -> Framed:
    return Framed(
        "paused: " + reason + " — progress is saved, start again once memory recovers",
        "paused: {reason} — progress is saved, start again once memory recovers",
        reason=reason,
    )


def _phrase(framed: Framed) -> dict:
    """A Framed line as a frame VALUE (a keyed phrase inside another frame)."""
    return {"i18n": framed.i18n, "vars": dict(framed.vars)}


def qualification_pass(db, fetcher, batch_size: int, now: datetime, *,
                       cohort_provider: Callable[[], dict] | None = None,
                       should_pause: Callable[[], bool] | None = None) -> dict:
    """Thin seam so tests can stub the underlying pass without patching a module-level
    import inside :func:`run_bulk_qualification`."""
    from src.catalog.qualification import run_qualification_pass

    return run_qualification_pass(
        db, fetcher, per_pass=batch_size, now=now,
        cohort_provider=cohort_provider, should_pause=should_pause,
    )


def freeze_cohort(db, *, should_pause: Callable[[], bool] | None = None) -> dict:
    """Its own seam, for the same reason ``qualification_pass`` is one: a test needs to be
    able to count how many times the whole-corpus cohort is computed across a multi-batch
    run without stubbing the pass that consumes it."""
    from src.analytics.source_audit import frozen_cohort
    from src.catalog.qualification import (
        QUALIFICATION_SAMPLE_ARTICLES,
        TRIAL_MIN_ARTICLES,
        cohort_plan,
    )

    # FD03 b: the plan is read at FREEZE time, the moment the scan actually happens, so a
    # machine below the memory floor freezes the bounded sample rather than the corpus.
    sampled = cohort_plan(db)["mode"] == "sample"
    return frozen_cohort(
        db, should_pause=should_pause, min_articles=TRIAL_MIN_ARTICLES,
        sample_articles=QUALIFICATION_SAMPLE_ARTICLES if sampled else None,
    )
