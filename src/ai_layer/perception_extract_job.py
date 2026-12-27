"""
The REAL, operator-runnable who/where/when EXTRACTION run (B6.2, 2026-07-24 field-
feedback Session B).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``src/ai_layer/perception_extract.py`` has the measure-before-trust CORE (the per-
language harness gate, the per-article extraction-and-store batch runner) -- this
module is the thin, REAL wiring: a ``BackgroundJob`` worker driving that core over the
LIVE corpus, mirroring ``src/ai_layer/triage_job.py``'s progressive-toggle chassis
EXACTLY (persisted cursor, honest pauses, one continuing JSONL log per sweep).

ONE difference from the triage/source-tags chassis: ``Article.id`` is a simple,
strictly-ordered integer primary key (no ties), so the persisted cursor here is a
PLAIN INT -- no OR-decomposed keyset tuple is needed (that machinery in
``select_triage_batch_after`` exists specifically because many keywords can share the
same ``(article_count, mention_count)`` pair).

HONESTY BY CONSTRUCTION
  * EVAL-GATED: every fresh sweep re-reads the LAST live perception-eval report
    (``perception_job.last_perception_eval_live_report``) and records exactly which
    languages it cleared/disabled (and why) in the run header -- never a fabricated
    capability, and the log is self-describing about what evidence gated it.
  * The only DB writes are ``ai_keyword`` rows via ``record_keywords`` (never the
    trusted rule-based tables); the only file write is the append-only JSONL log +
    this module's own tiny cursor-state file.
  * Degrades LOUDLY: a TRANSIENT local-model outage mid-sweep is retried with
    exponential backoff (2026-07-26 field-remarks items 6/7); only after
    repeated consecutive failures does it give up, and it does so by raising
    (the outer ``BackgroundJob`` state genuinely becomes ``error``) -- never a
    fabricated completion, and never a silent pause-that-looks-like-done on the
    very first hiccup.

Airplane-mode note: identical to ``triage_job.py`` -- this runs against LOOPBACK
inference, which the client's own kill-switch check treats as airplane-safe.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path

from src.ai_layer import perception_extract as PE
from src.jobs import progress_state as _progress_state
from src.monitoring import live_stats
from src.monitoring.secret_scrub import record_text

_LOG = logging.getLogger("ai_layer.perception_extract_job")

PERCEPTION_EXTRACT_RUN_HEADER_SCHEMA = "oo-perception-extract-run-1"
PERCEPTION_EXTRACT_RUN_SUMMARY_SCHEMA = "oo-perception-extract-run-summary-1"
PERCEPTION_EXTRACT_BATCH_SCHEMA = "oo-perception-extract-batch-1"
PERCEPTION_EXTRACT_RESUME_SCHEMA = "oo-perception-extract-resume-1"

DEFAULT_BATCH_SIZE = 25
# Lives beside the triage/source-tags progress files (the same log home), but a
# DIFFERENT filename -- never confused with either sweep's own cursor.
_PROGRESS_STATE_FILENAME = "perception_extract_progress_state.json"

# 2026-07-26 field-remarks items 6/7 (checked here too, per the doc's "worth
# checking" note for this sibling chassis): same transient-retry-with-backoff-
# then-give-up-loudly shape as triage_job.py/source_tags_job.py's own copies.
# NOTE the shape here is genuinely different, not a blind copy-paste:
# extract_perception_batch (perception_extract.py) already isolates a PER-ARTICLE
# LLMError inside its run_concurrent results loop (an isolated failure is tallied
# and the batch continues) -- only an LLMUnavailable ends the WHOLE batch, signalled
# via tally["aborted"], never by raising. So the retry belongs around THAT signal
# (below), not around a try/except -- there is nothing to except here.
_PERCEPTION_EXTRACT_MAX_CONSECUTIVE_FAILURES = int(
    os.getenv("OO_PERCEPTION_EXTRACT_MAX_CONSECUTIVE_FAILURES", "10")
)
_PERCEPTION_EXTRACT_BACKOFF_BASE_S = float(os.getenv("OO_PERCEPTION_EXTRACT_BACKOFF_BASE_S", "5"))
_PERCEPTION_EXTRACT_BACKOFF_CAP_S = float(os.getenv("OO_PERCEPTION_EXTRACT_BACKOFF_CAP_S", "60"))


def _perception_extract_sleep_interruptible(seconds: float, ctx, *, step: float = 0.5) -> None:
    """Sleep up to ``seconds``, checking ``ctx.stopping`` every ``step`` so a cancel
    fired during a backoff wait is honoured promptly instead of blocking the full delay."""
    import time

    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end:
        if ctx.stopping:
            return
        time.sleep(min(step, end - time.monotonic()))


def _dir() -> Path:
    from src.paths import data_dir

    d = data_dir() / "triage"  # one AI-run archive, shared with triage/source-tags/eval logs
    d.mkdir(parents=True, exist_ok=True)
    return d


def _export_path() -> Path:
    # Microsecond precision: two runs started within the same wall-clock second must
    # never collide onto one file and silently interleave two runs' records.
    return _dir() / f"oo-perception-extract-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.jsonl"


def _progress_state_path() -> Path:
    return _dir() / _PROGRESS_STATE_FILENAME


def load_progress_state(state_path: Path | None = None) -> dict:
    """The persisted sweep cursor ({} when no sweep ever ran / the file is
    unreadable -- a corrupt/missing state file just means "start fresh").

    The generic read/write logic lives in ``src.jobs.progress_state``, shared with
    the other progressive job modules; only this module's default state PATH is
    module-specific.
    """
    return _progress_state.load_progress_state(state_path or _progress_state_path())


def _save_progress_state(state: dict, state_path: Path) -> None:
    """Atomic write (tmp + os.replace) so a crash mid-save never corrupts the cursor --
    see ``src.jobs.progress_state`` for the shared implementation."""
    _progress_state.save_progress_state(state, state_path)


def run_progressive_perception_extract_job(
    ctx,
    *,
    model: str,
    batch_size: int = DEFAULT_BATCH_SIZE,
    keep_alive: str | None = None,
    restart: bool = False,
    max_batches: int | None = None,
    max_workers: int = 1,
    skip_existing: bool = True,
    session_factory=None,
    client=None,
    state_path: Path | None = None,
    gate_report: dict | None = None,
) -> dict:
    """``BackgroundJob`` worker (the B5 chassis, applied to per-article who/where/when
    extraction): sweep every non-quarantined article id-ascending, in bounded batches,
    through :func:`src.ai_layer.perception_extract.extract_perception_batch` -- a
    language that failed the S6.5 harness is honestly skipped (never attempted), a
    persisted cursor survives a cancel/restart/outage, and a TRANSIENT local-model
    outage is retried with backoff (2026-07-26 field-remarks items 6/7) rather than
    pausing the sweep on the first hiccup; only after
    ``_PERCEPTION_EXTRACT_MAX_CONSECUTIVE_FAILURES`` such failures in a row does it
    give up, and it does so LOUDLY (raises -- the outer ``BackgroundJob`` state
    genuinely becomes ``error``). A genuine user cancel still stops immediately.

    ``gate_report`` is the test/injection seam for "the last live perception-eval
    report"; when ``None`` it resolves via
    :func:`src.ai_layer.perception_job.last_perception_eval_live_report` (an empty/
    never-run report gates EVERY language as "never evaluated" -- the sweep then
    REFUSES TO START rather than walking the corpus to discover that fact once per
    article; see the ``refused`` return below).

    ``max_batches`` bounds ONE call (mirrors ``run_progressive_triage_job``'s per-call
    budget). ``restart=True`` discards any saved cursor and starts a brand-new sweep (a
    new dated log file); otherwise an existing unfinished sweep's log is REUSED."""
    from src.ai_layer.perception import PERCEPTION_PROMPT_VERSION
    from src.ai_layer.triage import export_triage_jsonl
    from src.database.session import session_scope

    if session_factory is None:
        session_factory = session_scope
    if client is None:
        from src.llm.backend import get_client_with_name

        _, client = get_client_with_name()
    if gate_report is None:
        from src.ai_layer.perception_job import last_perception_eval_live_report

        gate_report = last_perception_eval_live_report()
    # R704: the measurement must be of THIS model, or every language reads unmeasured.
    gate = PE.apply_operator_off(
        PE.bind_gate_to_model(PE.gate_languages_from_report(gate_report), gate_report, model),
        PE.operator_off_languages(),
    )

    # REFUSE TO START WHEN THE GATE CLEARS NOTHING (2026-09-05, field defect 1's
    # second half). The gate is resolved here, before any work; if no language is
    # active then EVERY article will be refused, and walking the corpus to establish
    # that costs one SELECT per batch and one log line per batch to learn the same
    # fact again. The field run did it 31,762 times over 33 days and finished
    # `state: "done"` with `attempted: 0` -- a sweep that cannot do anything must say
    # so once, not iterate.
    #
    # NOT a completion and NOT an error: the cursor is untouched and no footer is
    # written, so the moment a perception-eval lands the very next call resumes the
    # SAME sweep from where it was. Nothing is logged either -- a refusal appended
    # per invocation would reproduce the spam in a new shape (14,135 resumes).
    active_langs = sorted(lang for lang, g in gate.items() if g.get("active") is True)
    if not active_langs:
        reason = (
            "the perception-eval gate clears no language, so every article would be "
            "refused -- run the live perception eval first (Settings -> AI, or POST "
            "/api/diagnostics/perception-eval-live). Nothing was swept and no progress "
            "was lost."
        )
        measured_model = gate_report.get("model")
        if gate and measured_model and not any(g.get("model_matches") for g in gate.values()):
            reason = (
                f"the last perception eval measured {measured_model}, not {model}, so no "
                f"language is cleared for {model} -- run the live perception eval with it "
                "first (Settings -> AI). Nothing was swept and no progress was lost."
            )
        ctx.set_progress(detail=reason)
        _LOG.info("progressive perception-extract refused to start: %s", reason)
        return {
            "state": "refused",
            "refused": True,
            "reason": reason,
            "active_languages": [],
            "gate_languages": len(gate),
            "gate_source": {
                "report_status": gate_report.get("status")
                or ("ok" if gate_report.get("available") else "none"),
                "report_run_at": gate_report.get("run_at"),
            },
        }

    path_state = state_path or _progress_state_path()
    state = {} if restart else load_progress_state(path_state)

    cursor = 0 if restart else int(state.get("cursor") or 0)

    saved_log = state.get("log_path")
    started_fresh = False
    if saved_log and Path(saved_log).exists() and not restart and not state.get("completed_at"):
        path = Path(saved_log)
    else:
        path = _export_path()
        started_fresh = True
        cursor = 0
        header = {
            "schema": PERCEPTION_EXTRACT_RUN_HEADER_SCHEMA,
            "library_covers": _covers(),  # R1046 (row 1082): what the articles read here cover
            "prompt_version": PERCEPTION_PROMPT_VERSION,
            "model": model,
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "params": {
                "batch_size": batch_size,
                "skip_existing": skip_existing,
                "max_workers": max_workers,
            },
            "gate_source": {
                "report_status": gate_report.get("status") or (
                    "ok" if gate_report.get("available") else "none"
                ),
                "report_run_at": gate_report.get("run_at"),
                "report_model": gate_report.get("model"),
            },
            # TRI-STATE (2026-07-29): "evaluated + failed" and "no harness evidence at
            # all" are DIFFERENT facts and are recorded apart -- folding them together
            # (both are falsy) would let the run log read as "we measured it and disabled
            # it" for a language the harness never touched.
            # The SAME list the refusal above tested, not a second derivation of it --
            # a header that could disagree with the guard is a header that will.
            "active_languages": active_langs,
            "disabled_languages": {
                lang: g.get("reason") for lang, g in gate.items() if g.get("active") is False
            },
            "unmeasured_languages": {
                lang: g.get("reason") for lang, g in gate.items() if g.get("active") is None
            },
        }
        export_triage_jsonl(path, [header])
        # log_path is set IMMEDIATELY (not only once a batch completes) -- an outage
        # on the very FIRST batch must still resume the SAME log + carry forward its
        # partial totals on the next call, never silently start a second fresh log.
        state = {"started_at": header["started_at"], "log_path": str(path)}

    if not started_fresh and cursor:
        export_triage_jsonl(
            path,
            [{
                "schema": PERCEPTION_EXTRACT_RESUME_SCHEMA,
                "resumed_at": datetime.now().isoformat(timespec="seconds"),
                "cursor": cursor,
            }],
        )

    totals = dict(
        state.get("totals")
        or {
            "attempted": 0, "skipped_existing": 0, "gated": 0, "stored": 0,
            "who": 0, "where": 0, "when": 0,
            # E-S3: how many articles had each FIELD discarded because that field's
            # language never cleared the harness. Without it a zero `who` count reads
            # as "the model found nobody" instead of "we refused to store it".
            "field_gated": {"who": 0, "where": 0, "when": 0},
        }
    )
    totals.setdefault("field_gated", {"who": 0, "where": 0, "when": 0})
    batches_completed = int(state.get("batches_completed", 0))

    with session_factory() as session:
        from src.database.models import Article

        total_estimate = int(
            session.query(Article.id).filter(Article.quarantined.isnot(True)).count()
        )

    paused_reason: str | None = None
    complete = False
    batches_this_call = 0
    consecutive_failures = 0

    ctx.set_progress(done=cursor, total=total_estimate, detail="starting…")

    while True:
        if ctx.stopping:
            paused_reason = "cancelled — progress is saved; start again to resume"
            break
        if max_batches is not None and batches_this_call >= max_batches:
            break  # the per-call budget is spent — a clean bounded end, not a pause
        with session_factory() as session:
            work = PE.select_perception_batch(session, cursor, batch_size)
            if not work:
                complete = True
                break
            t0 = datetime.now().isoformat(timespec="seconds")
            # extract_perception_batch never raises -- LLMUnavailable/per-item errors
            # are isolated by run_concurrent and reported via result["aborted"] below
            # (mirrors bulk_llm's/detect_for_articles's own convention).
            result = PE.extract_perception_batch(
                session, work, client, model=model, gate=gate,
                keep_alive=keep_alive, max_workers=max_workers, skip_existing=skip_existing,
            )

        detail_rec = {
            "schema": PERCEPTION_EXTRACT_BATCH_SCHEMA,
            "batch": batches_completed,
            "started_at": t0,
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "last_id": work[-1].article_id,
            **{k: v for k, v in result.items() if k not in ("aborted", "reason")},
        }
        export_triage_jsonl(path, [detail_rec])
        for key in ("attempted", "skipped_existing", "gated", "stored", "who", "where", "when"):
            totals[key] += int(result.get(key) or 0)
        for fld, n in (result.get("field_gated") or {}).items():
            totals["field_gated"][fld] = totals["field_gated"].get(fld, 0) + int(n or 0)
        batches_completed += 1
        batches_this_call += 1

        if result.get("aborted"):
            # DO NOT advance the cursor past this batch: an abort partway through
            # ``work`` means some of its articles were never even attempted, and
            # jumping the cursor to work[-1] would skip them FOREVER. Leaving the
            # cursor where it was makes the NEXT resumed call re-fetch this exact
            # window; skip_existing then re-skips whatever already got stored, so
            # only the truly-unattempted tail is retried -- never lost, never redone.
            #
            # 2026-07-26 field-remarks items 6/7: a TRANSIENT outage (extract_
            # perception_batch's tally["aborted"] fires ONLY on LLMUnavailable --
            # a per-article LLMError is already isolated above and never reaches
            # here) is retried with exponential backoff first, same shape as
            # triage_job.py/source_tags_job.py's identical fix, rather than
            # pausing on the very first hiccup.
            consecutive_failures += 1
            # WHY it failed, in the resolver's own words; the budget is untouched
            # (field report 2026-08-02).
            from src.llm.activation import recover_backend
            from src.llm.backend import outage_detail, outage_reason

            _why = outage_reason()
            # See triage_job.py: a background run may bring its own backend up.
            _fix = recover_backend(_why)
            state.update({
                "totals": totals,
                "batches_completed": batches_completed,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            })
            _save_progress_state(state, path_state)
            if consecutive_failures >= _PERCEPTION_EXTRACT_MAX_CONSECUTIVE_FAILURES:
                err = (
                    f"stopped after {consecutive_failures} consecutive local-model "
                    f"failures ({batches_completed} batches completed, "
                    f"{totals['stored']} articles extracted so far): "
                    f"{result.get('reason') or ''}"
                    + (f" [{_why}]" if _why else "")
                )
                footer = {
                    "schema": PERCEPTION_EXTRACT_RUN_SUMMARY_SCHEMA,
                    "state": "error",
                    "finished_at": datetime.now().isoformat(timespec="seconds"),
                    "batches_completed": batches_completed,
                    **totals,
                    "error": err,
                }
                export_triage_jsonl(path, [footer])
                state["updated_at"] = datetime.now().isoformat(timespec="seconds")
                _save_progress_state(state, path_state)
                # Raise (never return) so the outer BackgroundJob genuinely reaches
                # state=="error" instead of a benign-looking "done".
                raise RuntimeError(err)
            backoff = min(
                _PERCEPTION_EXTRACT_BACKOFF_BASE_S * (2 ** (consecutive_failures - 1)),
                _PERCEPTION_EXTRACT_BACKOFF_CAP_S,
            )
            ctx.set_progress(
                detail=(
                    f"{outage_detail(_why, result.get('reason'), recovery=_fix)} — retrying in "
                    f"{backoff:.0f}s in case it comes back ({consecutive_failures}/"
                    f"{_PERCEPTION_EXTRACT_MAX_CONSECUTIVE_FAILURES})"
                )
            )
            live_stats.bump("ai_retried")
            _perception_extract_sleep_interruptible(backoff, ctx)
            continue  # retry the SAME window (cursor was never advanced)

        consecutive_failures = 0  # this batch made it through cleanly
        cursor = int(work[-1].article_id)
        state.update({
            "cursor": cursor,
            "log_path": str(path),
            "totals": totals,
            "batches_completed": batches_completed,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        })
        _save_progress_state(state, path_state)
        ctx.set_progress(
            done=cursor, total=max(total_estimate, cursor),
            detail=f"batch {batches_completed} · {totals['stored']} articles extracted so far",
        )

    if complete:
        footer = {
            "schema": PERCEPTION_EXTRACT_RUN_SUMMARY_SCHEMA,
            "state": "done",
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "batches_completed": batches_completed,
            **totals,
            "error": None,
        }
        export_triage_jsonl(path, [footer])
        state["completed_at"] = datetime.now().isoformat(timespec="seconds")
        _save_progress_state(state, path_state)

    _LOG.info(
        "progressive perception-extract %s: complete=%s batches=%s stored=%s",
        path.name, complete, batches_completed, totals["stored"],
    )
    summary = {
        "path": str(path),
        "filename": path.name,
        "complete": complete,
        "batches_completed": batches_completed,
        "batches_this_call": batches_this_call,
        "totals": totals,
        "cursor": cursor,
    }
    if paused_reason:
        summary["paused_reason"] = paused_reason
    return summary


def last_perception_extract_report() -> dict:
    """A JSON SUMMARY of the newest saved extraction run (never the raw JSONL -- this
    feeds the all-diagnostics bundle + the panel). Mirrors
    ``triage_job.last_keyword_triage_report`` exactly. Honest ``{available: false}``
    stub when no run has ever been made; ``summary: {state: "in_progress"}`` when the
    file has no footer yet."""
    try:
        files = sorted(_dir().glob("oo-perception-extract-*.jsonl"))
        if not files:
            return {
                "schema": PERCEPTION_EXTRACT_RUN_SUMMARY_SCHEMA,
                "available": False,
                "note": (
                    "no perception-extract run has been made yet -- run it from "
                    "Settings -> AI, or POST /api/diagnostics/perception-extract/run."
                ),
            }
        path = files[-1]
        header: dict = {}
        footer: dict | None = None
        batches = 0
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                schema = rec.get("schema")
                if schema == PERCEPTION_EXTRACT_RUN_HEADER_SCHEMA:
                    header = rec
                elif schema == PERCEPTION_EXTRACT_BATCH_SCHEMA:
                    batches += 1
                elif schema == PERCEPTION_EXTRACT_RUN_SUMMARY_SCHEMA:
                    footer = rec
        return {
            "schema": PERCEPTION_EXTRACT_RUN_SUMMARY_SCHEMA,
            "available": True,
            "filename": path.name,
            "run_header": header,
            "batches_logged": batches,
            "summary": footer or {"state": "in_progress"},
        }
    except Exception as exc:  # noqa: BLE001 - a diagnostic must degrade, never 500
        return {
            "schema": PERCEPTION_EXTRACT_RUN_SUMMARY_SCHEMA,
            "available": False,
            "error": record_text(exc, limit=300),
        }


def current_language_gate() -> dict[str, dict]:
    """A cheap, read-only preview of the language gate the NEXT sweep would use
    (computed from the last saved live-eval report) -- so the toggle UI can show
    which strata are active and why WITHOUT starting a job (the standing "gate bites"
    ruling: the toggle UI shows which strata are active and why)."""
    from src.ai_layer.perception_job import last_perception_eval_live_report

    report = last_perception_eval_live_report()
    return PE.apply_operator_off(
        PE.bind_gate_to_model(PE.gate_languages_from_report(report), report, _stored_extract_model()),
        PE.operator_off_languages(),
    )


def _stored_extract_model() -> str | None:
    """The model a sweep would run, read from the STORED settings only (R704's preview).

    The preview is a GET and opens no socket (tests/test_get_routes_side_effects.py), so
    it cannot ask ``resolve_backend``/``active_model`` which backend is live -- both probe
    the local servers. It reads the backend the way ``resolve_backend`` ranks it without
    a probe -- ``OO_LLM_BACKEND`` first, then the stored setting -- and the model stored
    for it: the vLLM model when the backend is vLLM, otherwise the Ollama model or the
    app's default. A machine on ``auto`` that is actually serving vLLM can therefore
    preview a language the sweep then refuses. The preview never licenses a store: the
    sweep binds again to the model it really runs and names both in its refusal. ``None``
    (an unchosen vLLM model, unreadable settings) clears nothing in the preview even
    where the sweep's own fallback model might clear -- the cautious direction.
    """
    try:
        import os

        from src.config.app_settings import load_settings
        from src.llm.ollama import DEFAULT_MODEL

        s = load_settings()
        env = os.getenv("OO_LLM_BACKEND", "").strip().lower()
        backend = env if env in ("vllm", "ollama") else s.llm_backend
        if backend == "vllm":
            return s.llm_model_vllm or None
        return s.llm_model or DEFAULT_MODEL
    except Exception:  # noqa: BLE001 - an unreadable choice of model clears nothing (R704)
        return None


__all__ = [
    "current_language_gate",
    "last_perception_extract_report",
    "load_progress_state",
    "run_progressive_perception_extract_job",
]


def _covers() -> str:
    """R1046 (row 1082): ``library_covers`` for a file built from the articles (imported here, when a file is made)."""
    from src.analytics.split_gate import covers

    return covers()
