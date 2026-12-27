"""
The REAL, operator-runnable LLM keyword-TRIAGE RUN (Section 8, maintainer-ruled 2026-07-20).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``src/ai_layer/triage.py`` HAS the measure-before-trust core (head-scope selection,
the batch runner, the constrained-verdict parser, echo-back validation, canaries,
timing pass-through, EXPORT-ONLY JSONL) -- but ``run_triage_batch``'s only caller was
its own selftest (a stub client, no network). This module is the thin, REAL wiring:
a ``BackgroundJob`` worker that drives the SAME core over the LIVE corpus and appends
to a dated JSONL log, per the ruling ("ai-proposed -> claude-verified ->
maintainer-merged"). Nothing here is a new mechanism -- every validation rule (echo-
back, canaries, constrained verdicts, EXPORT-ONLY) is triage.py's, reused wholesale.

HONESTY BY CONSTRUCTION
  * EXPORT-ONLY: the only DB access is a READ (``select_triage_head``, a counter-only
    scan); the only write anywhere is the append-only JSONL. A crash or Ctrl-C leaves
    the trusted keyword index untouched.
  * CANARIES ride every batch (a fixed, hand-graded anchor set -- never corpus-derived,
    so the model can never learn to game them from the batch itself).
  * The RUN HEADER is written first (model + prompt version + selection params +
    corpus snapshot + started_at); a trailing SUMMARY record (this module's addition,
    since the header is written before the outcome is known and JSONL is append-only)
    carries the honest terminal state -- ``done`` / ``cancelled`` / ``error`` -- so a
    partial log is self-describing, never silently mistaken for a completed run.
  * A per-batch VERDICTS detail record (this module's addition; triage.py's own
    ``batch_record`` is counts-only, by design, to keep its 18-check selftest stable)
    carries the actual echo-validated verdicts, so a later Claude verification session
    can re-judge a stratified sample against what the model actually said.
  * Degrades LOUDLY: Ollama going unavailable mid-run (model unloaded, the process
    killed, or -- for a misconfigured non-loopback ``OO_OLLAMA_URL`` -- airplane
    mode engaged) stops the job and marks the summary ``error`` -- never a
    fabricated completion.

Airplane-mode note: this job runs against LOOPBACK Ollama, which the client's own
``_check_kill_switch`` (``src/llm/ollama.py``) treats as airplane-safe -- the run
starts and generates fine while airplane mode is engaged, same as every other
loopback LLM feature in the app. Only a genuinely non-loopback backend URL still
refuses under airplane mode (defense in depth against a misconfigured client).
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path

from src.ai_layer import triage as T
from src.jobs import progress_state as _progress_state
from src.monitoring import live_stats
from src.monitoring.secret_scrub import record_text

_LOG = logging.getLogger("ai_layer.triage_job")

KEYWORD_TRIAGE_RUN_HEADER_SCHEMA = "oo-keyword-triage-run-1"  # T.run_header's own schema
KEYWORD_TRIAGE_RUN_SUMMARY_SCHEMA = "oo-keyword-triage-run-summary-1"
KEYWORD_TRIAGE_VERDICTS_SCHEMA = "oo-keyword-triage-verdicts-1"


def _verdicts_record(batch_no: int, pb, chunk) -> dict:
    """The per-batch verdicts record, with each judged term's LANGUAGE beside its verdict.

    The language is what decides whether a stoplist addition is safe: a per-language SCOPED
    entry is collision-free by construction, a GLOBAL one is not (English "content" is
    French *content* = happy). Earlier logs carried the verdict alone, so a proposal built
    from them had to join back to the live keyword rows to find out — which works, and
    ``triage_proposal`` still does it for those logs, but it makes the artifact depend on a
    corpus that may since have been pruned or moved to another machine. Carrying it here
    makes a log self-describing: the run's own evidence travels with the run.

    ONE builder for both call sites (the one-shot batch run and the progressive sweep), so
    the two record shapes cannot drift apart.
    """
    langs = {it.term: it.language for it in chunk if it.language}
    return {
        "schema": KEYWORD_TRIAGE_VERDICTS_SCHEMA,
        "batch": batch_no,
        "verdicts": pb.verdicts,
        "missing": pb.missing,
        # Only the terms actually judged, and only where the corpus HAS a language: an
        # absent entry means "this keyword carries no language", never a guessed one.
        "languages": {t: langs[t] for t in pb.verdicts if t in langs},
    }


DEFAULT_BATCH_SIZE = 25
DEFAULT_LIMIT = 500

# B5 (2026-07-24 Session B): the progressive-toggle sweep's persisted cursor filename
# -- lives beside the JSONL logs, but excluded from last_keyword_triage_report's
# oo-keyword-triage-*.jsonl glob (a different name, never a run log itself).
_PROGRESS_STATE_FILENAME = "triage_progress_state.json"
DEFAULT_MIN_ARTICLES = 1

# Fixed, hand-graded CANARY anchors -- mixed into EVERY batch (never corpus-derived,
# so the model cannot learn to special-case them). Deliberately simple/obvious verdicts;
# a real triage run's canary set is a tripwire, not a hard eval.
CANARIES: tuple[T.TriageItem, ...] = (
    T.TriageItem("cookie banner", language="en"),
    T.TriageItem("subscribe to our newsletter", language="en"),
)
CANARY_EXPECTED: dict[str, dict] = {
    "cookie banner": {"verdict": "junk"},
    "subscribe to our newsletter": {"verdict": "junk"},
}

# 2026-07-26 field-remarks item 7: run_progressive_triage_job's per-batch try/except
# caught ONLY LLMUnavailable and paused (resumable, but silently) on the very first
# hiccup -- a single slow response (OllamaClient's own 120s read timeout maps to
# LLMUnavailable) or a genuine LLMError (e.g. a context-length-overflow 500 from a
# server that's up but erroring) both ended a "sweep everything" run early, invisibly.
# Ports the SAME transient-retry-with-backoff-then-give-up-loudly shape already ruled
# and shipped for the language-detection job (2026-07-24 Session A, src/api/ai.py's
# _LANGDETECT_* constants + _langdetect_worker) -- these three knobs are this job's own
# copy (env-tunable, same defaults) rather than importing api.ai's (that would be a
# layering inversion: src.ai_layer must not depend on src.api).
_TRIAGE_MAX_CONSECUTIVE_FAILURES = int(os.getenv("OO_TRIAGE_MAX_CONSECUTIVE_FAILURES", "10"))
_TRIAGE_BACKOFF_BASE_S = float(os.getenv("OO_TRIAGE_BACKOFF_BASE_S", "5"))
_TRIAGE_BACKOFF_CAP_S = float(os.getenv("OO_TRIAGE_BACKOFF_CAP_S", "60"))


def _triage_sleep_interruptible(seconds: float, ctx, *, step: float = 0.5) -> None:
    """Sleep up to ``seconds``, checking ``ctx.stopping`` every ``step`` so a cancel
    fired during a backoff wait is honoured promptly instead of blocking the full delay."""
    import time

    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end:
        if ctx.stopping:
            return
        time.sleep(min(step, end - time.monotonic()))


def _triage_dir() -> Path:
    from src.paths import data_dir

    d = data_dir() / "triage"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _export_path() -> Path:
    # Microsecond precision: two runs started within the same wall-clock second (a
    # tight automated loop, never a human click) must never collide onto one file
    # and silently interleave two runs' records.
    return _triage_dir() / f"oo-keyword-triage-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.jsonl"


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def run_keyword_triage_job(
    ctx,
    *,
    model: str,
    limit: int = DEFAULT_LIMIT,
    min_articles: int = 1,
    batch_size: int = DEFAULT_BATCH_SIZE,
    keep_alive: str | None = None,
) -> dict:
    """``BackgroundJob`` worker: select the head scope, batch it through
    ``run_triage_batch`` (canaries on every batch), append EXPORT-ONLY JSONL,
    return ``{path, filename, state, totals, batches_total}``.

    Read-only on the corpus (``select_triage_head`` is a counter-only scan); the
    ONLY write is the JSONL file. ``ctx.stopping`` is checked between batches
    (cooperative cancel -- a batch already in flight always finishes); an Ollama
    outage mid-run (``LLMUnavailable``) stops the job with an honest ``error``
    summary, never a fabricated completion.

    NOT the live endpoint's worker (has zero callers outside its own test/this
    module -- ``POST /api/diagnostics/keyword-triage/run`` wires
    :func:`run_progressive_triage_job` below, which persists a resumable keyset
    cursor and retries a transient outage with backoff instead of stopping on the
    first one; see the 2026-07-26 field-remarks item 7 investigation). Kept only
    as a simpler standalone reference / a regression guard for its own
    one-shot-error behaviour -- do not assume this function's semantics describe
    what an operator actually experiences."""
    from src.database.session import session_scope
    from src.llm.ollama import LLMUnavailable, OllamaClient

    client = OllamaClient()
    started_at = datetime.now().isoformat(timespec="seconds")

    with session_scope() as session:
        from src.database.models import Keyword

        items = T.select_triage_head(session, limit, min_articles=min_articles)
        corpus_snapshot = {
            "keywords_considered": len(items),
            "keywords_total": int(session.query(Keyword.id).count()),
        }

    path = _export_path()
    header = T.run_header(model=model, model_digest=None, hardware=None)
    header["library_covers"] = _covers()  # R1046 (row 1082): what the articles read here cover
    header["started_at"] = started_at
    header["params"] = {
        "limit": limit,
        "min_articles": min_articles,
        "batch_size": batch_size,
    }
    header["corpus"] = corpus_snapshot
    T.export_triage_jsonl(path, [header])

    batches = list(_chunks(items, max(1, batch_size)))
    ctx.set_progress(done=0, total=len(batches), detail="starting")

    totals = {"keywords_in": 0, "verdicts_out": 0, "parse_failures": 0, "missing": 0}
    canary_ok_overall = True
    wall_total = 0.0
    state = "done"
    error_msg: str | None = None
    batches_completed = 0

    for i, chunk in enumerate(batches):
        if ctx.stopping:
            state = "cancelled"
            break
        t0 = datetime.now().isoformat(timespec="seconds")
        try:
            out = T.run_triage_batch(
                client,
                chunk,
                model=model,
                canaries=CANARIES,
                canary_expected=CANARY_EXPECTED,
                keep_alive=keep_alive,
            )
        except LLMUnavailable as exc:
            state = "error"
            error_msg = record_text(exc, limit=300)
            break
        pb = out["parsed"]
        rec = T.batch_record(
            started_at=t0,
            finished_at=datetime.now().isoformat(timespec="seconds"),
            gen_meta=out["gen_meta"],
            pb=pb,
            canary=out["canary"],
            model=model,
        )
        detail = _verdicts_record(i, pb, chunk)
        T.export_triage_jsonl(path, [rec, detail])
        totals["keywords_in"] += pb.keywords_in
        totals["verdicts_out"] += pb.verdicts_out
        totals["parse_failures"] += pb.parse_failures
        if pb.parse_failures:
            live_stats.bump("ai_bad_format")
        totals["missing"] += len(pb.missing)
        canary_ok_overall = canary_ok_overall and bool(out["canary"].get("ok", True))
        wall_total += out["wall_s"]
        batches_completed += 1
        ctx.set_progress(
            done=batches_completed,
            total=len(batches),
            detail=f"batch {batches_completed}/{len(batches)}",
        )

    footer = {
        "schema": KEYWORD_TRIAGE_RUN_SUMMARY_SCHEMA,
        "state": state,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "batches_completed": batches_completed,
        "batches_total": len(batches),
        **totals,
        "canary_ok_overall": canary_ok_overall,
        "wall_s_total": round(wall_total, 3),
        "throughput_valid_per_s": T.valid_verdicts_per_sec(totals["verdicts_out"], wall_total),
        "error": error_msg,
    }
    T.export_triage_jsonl(path, [footer])
    _LOG.info(
        "keyword-triage run %s: state=%s batches=%s/%s verdicts_out=%s",
        path.name,
        state,
        batches_completed,
        len(batches),
        totals["verdicts_out"],
    )
    return {
        "path": str(path),
        "filename": path.name,
        "state": state,
        "totals": totals,
        "batches_total": len(batches),
        "batches_completed": batches_completed,
        "canary_ok_overall": canary_ok_overall,
        "error": error_msg,
    }


# --------------------------------------------------------------------------- #
# B5 (2026-07-24 Session B, ruled): the numeric limit/top-N inputs are REPLACED by
# an ON/OFF toggle driving a PROGRESSIVE sweep across ALL head-scope keywords --
# bounded batches, a persisted cursor (survives an app restart, not just a
# BackgroundJob cancel), honest pauses (never a silent stall, never a fabricated
# "done" on an outage), one continuing JSONL log per sweep (a fresh file only on a
# genuine restart/new sweep -- resumed batches APPEND to the SAME file).
# --------------------------------------------------------------------------- #
def _progress_state_path() -> Path:
    return _triage_dir() / _PROGRESS_STATE_FILENAME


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


def run_progressive_triage_job(
    ctx,
    *,
    model: str,
    batch_size: int = DEFAULT_BATCH_SIZE,
    min_articles: int = DEFAULT_MIN_ARTICLES,
    keep_alive: str | None = None,
    restart: bool = False,
    max_batches: int | None = None,
    session_factory=None,
    client=None,
    state_path: Path | None = None,
) -> dict:
    """``BackgroundJob`` worker (the progressive toggle): sweep the ENTIRE head
    scope (``Keyword.article_count >= min_articles``) in bounded batches, resuming
    from a PERSISTED keyset cursor (``select_triage_head`` -> ``select_triage_batch_
    after``) so a cancel, an app restart, or a local-model outage all resume exactly
    where the sweep left off -- never re-triaging what already has a verdict logged,
    never silently starting over.

    ``max_batches`` bounds ONE call (mirrors ``run_world_discovery``'s per-pass
    budget) -- a bounded call ends cleanly, cursor advanced, ``complete: False``.
    ``restart=True`` discards any saved cursor and starts a brand-new sweep (a new
    dated log file); otherwise an existing unfinished sweep's log is REUSED (batches
    append to it) and a finished sweep's cursor stays put until explicitly
    restarted. Read-only on the corpus except the ONE append-only JSONL log + this
    small local progress-cursor file (never the trusted keyword index) -- a
    TRANSIENT Ollama outage (a timeout, a hiccup, a momentary erroring response)
    is retried with exponential backoff rather than pausing on the first one
    (2026-07-26 field-remarks item 7), since the whole point of a progressive
    sweep is to survive a hiccup over a multi-hour run; only after
    ``_TRIAGE_MAX_CONSECUTIVE_FAILURES`` such failures in a row does it give up,
    and it does so LOUDLY (raises, so the outer ``BackgroundJob`` state genuinely
    becomes ``error`` -- never a benign-looking ``done``). A genuine user cancel
    (``ctx.stopping``) still stops immediately, no retry."""
    from src.database.session import session_scope
    from src.llm.activation import recover_backend
    from src.llm.backend import outage_detail, outage_reason
    from src.llm.ollama import (  # LLMUnavailable IS-A LLMError; catching the base catches both
        LLMError,
        is_context_overflow,
    )

    if session_factory is None:
        session_factory = session_scope
    if client is None:
        from src.llm.backend import get_client_with_name

        _, client = get_client_with_name()

    path_state = state_path or _progress_state_path()
    state = {} if restart else load_progress_state(path_state)

    raw_cursor = state.get("cursor")
    cursor: tuple[int, int, int] | None = tuple(raw_cursor) if raw_cursor else None  # type: ignore[assignment]

    saved_log = state.get("log_path")
    started_fresh = False
    if saved_log and Path(saved_log).exists() and not restart and not state.get("completed_at"):
        path = Path(saved_log)
    else:
        path = _export_path()
        started_fresh = True
        cursor = None
        header = T.run_header(model=model, model_digest=None, hardware=None)
        header["library_covers"] = _covers()  # R1046 (row 1082): what the articles read here cover
        header["started_at"] = datetime.now().isoformat(timespec="seconds")
        header["params"] = {
            "batch_size": batch_size,
            "min_articles": min_articles,
            "mode": "progressive",
        }
        T.export_triage_jsonl(path, [header])
        state = {"started_at": header["started_at"]}

    if not started_fresh and cursor is not None:
        T.export_triage_jsonl(
            path,
            [{
                "schema": "oo-keyword-triage-resume-1",
                "resumed_at": datetime.now().isoformat(timespec="seconds"),
                "cursor": list(cursor),
            }],
        )

    totals = dict(
        state.get("totals")
        or {"keywords_in": 0, "verdicts_out": 0, "parse_failures": 0, "missing": 0}
    )
    batches_completed = int(state.get("batches_completed", 0))
    canary_ok_overall = bool(state.get("canary_ok_overall", True))
    wall_total = float(state.get("wall_s_total", 0.0))

    with session_factory() as session:
        from src.database.models import Keyword

        total_estimate = int(
            session.query(Keyword.id).filter(Keyword.article_count >= min_articles).count()
        )

    paused_reason: str | None = None
    complete = False
    batches_this_call = 0
    consecutive_failures = 0
    # The batch size actually in use. Starts at the operator's and SHRINKS when the
    # server says the prompt did not fit -- see the overflow branch below.
    working_batch = max(1, batch_size)

    ctx.set_progress(
        done=batches_completed * max(1, batch_size), total=total_estimate, detail="starting…"
    )

    while True:
        if ctx.stopping:
            paused_reason = "cancelled — progress is saved; start again to resume"
            break
        if max_batches is not None and batches_this_call >= max_batches:
            break  # the per-call budget is spent — a clean bounded end, not a pause
        with session_factory() as session:
            chunk = T.select_triage_batch_after(
                session, working_batch, min_articles=min_articles, after=cursor
            )
        if not chunk:
            complete = True
            break
        t0 = datetime.now().isoformat(timespec="seconds")
        try:
            out = T.run_triage_batch(
                client,
                chunk,
                model=model,
                canaries=CANARIES,
                canary_expected=CANARY_EXPECTED,
                keep_alive=keep_alive,
            )
        except LLMError as exc:
            # AN OVERSIZED PROMPT IS NOT AN OUTAGE, and must not be paid for like one.
            # The backoff below exists for a backend that might come back; a context
            # overflow is deterministic, so re-sending the SAME batch cannot succeed --
            # a field run spent ten minutes proving that and then ended the sweep. The
            # cursor is untouched on failure, so halving the batch and continuing
            # re-selects the same keywords in a smaller chunk: self-correcting, bounded
            # at ~log2(batch) halvings, and it costs no outage budget because nothing
            # about the backend is wrong.
            if is_context_overflow(exc) and working_batch > 1:
                working_batch = max(1, working_batch // 2)
                ctx.set_progress(
                    detail=(
                        f"the prompt did not fit the model's context window — "
                        f"retrying with {working_batch} keywords per batch"
                    )
                )
                continue
            # LLMUnavailable IS-A LLMError (src/llm/ollama.py) -- catching the base
            # class here catches both a hard connection failure/timeout AND a "the
            # server answered but with an HTTP error" case (e.g. a context-length
            # overflow 500), which the old except-LLMUnavailable-only clause missed
            # (2026-07-26 field-remarks item 6/7). A SINGLE such failure no longer
            # ends the sweep: retry with exponential backoff first, same shape as
            # the language-detection job's proven fix (src/api/ai.py's
            # _langdetect_worker). The cursor is untouched on a failure, so a retry
            # naturally re-attempts the exact same batch.
            consecutive_failures += 1
            # WHY it failed, in the resolver's own words -- the budget is untouched
            # (a probe cannot tell a gone backend from a momentarily unreachable one),
            # only what the operator is told (field report 2026-08-02).
            _why = outage_reason()
            # The app's own hands: a backend that is down stays down unless
            # something starts it, and until now nothing in a background run did.
            _fix = recover_backend(_why)
            if consecutive_failures >= _TRIAGE_MAX_CONSECUTIVE_FAILURES:
                err = (
                    f"stopped after {consecutive_failures} consecutive local-model "
                    f"failures ({batches_completed} batches completed, "
                    f"{totals['verdicts_out']} verdicts so far): {record_text(exc, limit=200)}"
                    # The backend's own reason BESIDE the raw error, not instead of it:
                    # "connection refused" says what happened, "vLLM installed but its
                    # server is not running" says what to DO about it.
                    + (f" [{_why}]" if _why else "")
                )
                footer = {
                    "schema": KEYWORD_TRIAGE_RUN_SUMMARY_SCHEMA,
                    "state": "error",
                    "finished_at": datetime.now().isoformat(timespec="seconds"),
                    "batches_completed": batches_completed,
                    **totals,
                    "canary_ok_overall": canary_ok_overall,
                    "wall_s_total": round(wall_total, 3),
                    "error": err,
                }
                T.export_triage_jsonl(path, [footer])
                state.update({
                    "log_path": str(path),
                    "totals": totals,
                    "batches_completed": batches_completed,
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                })
                _save_progress_state(state, path_state)
                # Raise (never return) so the outer BackgroundJob genuinely reaches
                # state=="error" -- the generic /api/jobs task-manager list has no
                # triage-specific knowledge, so this is the only way it surfaces a
                # real, non-resumable-in-place outage instead of a benign "done".
                raise RuntimeError(err) from exc
            backoff = min(
                _TRIAGE_BACKOFF_BASE_S * (2 ** (consecutive_failures - 1)), _TRIAGE_BACKOFF_CAP_S
            )
            ctx.set_progress(
                detail=(
                    f"{outage_detail(_why, exc, recovery=_fix)} — retrying in "
                    f"{backoff:.0f}s in case it comes back ({consecutive_failures}/"
                    f"{_TRIAGE_MAX_CONSECUTIVE_FAILURES})"
                )
            )
            live_stats.bump("ai_retried")
            _triage_sleep_interruptible(backoff, ctx)
            continue  # retry the SAME batch (cursor was never advanced)
        consecutive_failures = 0  # this batch made it through cleanly
        pb = out["parsed"]
        rec = T.batch_record(
            started_at=t0,
            finished_at=datetime.now().isoformat(timespec="seconds"),
            gen_meta=out["gen_meta"],
            pb=pb,
            canary=out["canary"],
            model=model,
        )
        detail = _verdicts_record(batches_completed, pb, chunk)
        T.export_triage_jsonl(path, [rec, detail])
        totals["keywords_in"] += pb.keywords_in
        totals["verdicts_out"] += pb.verdicts_out
        totals["parse_failures"] += pb.parse_failures
        if pb.parse_failures:
            live_stats.bump("ai_bad_format")
        totals["missing"] += len(pb.missing)
        canary_ok_overall = canary_ok_overall and bool(out["canary"].get("ok", True))
        wall_total += out["wall_s"]
        batches_completed += 1
        batches_this_call += 1

        last = chunk[-1]
        cursor = (last.article_count or 0, last.mention_count or 0, last.keyword_id)  # type: ignore[assignment]

        state.update({
            "cursor": list(cursor) if cursor else None,
            "log_path": str(path),
            "totals": totals,
            "batches_completed": batches_completed,
            "canary_ok_overall": canary_ok_overall,
            "wall_s_total": round(wall_total, 3),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        })
        _save_progress_state(state, path_state)
        ctx.set_progress(
            done=batches_completed * max(1, batch_size),
            total=max(total_estimate, batches_completed * max(1, batch_size)),
            detail=f"batch {batches_completed} · {totals['verdicts_out']} verdicts so far",
        )

    if complete:
        footer = {
            "schema": KEYWORD_TRIAGE_RUN_SUMMARY_SCHEMA,
            "state": "done",
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "batches_completed": batches_completed,
            **totals,
            "canary_ok_overall": canary_ok_overall,
            "wall_s_total": round(wall_total, 3),
            "throughput_valid_per_s": T.valid_verdicts_per_sec(totals["verdicts_out"], wall_total),
            "error": None,
        }
        T.export_triage_jsonl(path, [footer])
        state["completed_at"] = datetime.now().isoformat(timespec="seconds")
        _save_progress_state(state, path_state)

    _LOG.info(
        "progressive keyword-triage %s: complete=%s batches=%s verdicts_out=%s",
        path.name,
        complete,
        batches_completed,
        totals["verdicts_out"],
    )
    summary = {
        "path": str(path),
        "filename": path.name,
        "complete": complete,
        "batches_completed": batches_completed,
        "batches_this_call": batches_this_call,
        "totals": totals,
        "canary_ok_overall": canary_ok_overall,
        "cursor": list(cursor) if cursor else None,
    }
    if paused_reason:
        summary["paused_reason"] = paused_reason
    return summary


def last_keyword_triage_report() -> dict:
    """A JSON SUMMARY of the newest saved run (never the raw JSONL -- this feeds the
    all-diagnostics bundle + the panel, both of which want a small parsed dict).
    Reads the header (first line) + summary footer (if the run finished/aborted
    cleanly) + a batch count. An honest ``{available: false}`` stub when no run has
    ever been made; ``summary: {state: "in_progress"}`` when the file has no footer
    yet (a run currently in flight, or one that crashed hard before writing one)."""
    import json

    try:
        files = sorted(_triage_dir().glob("oo-keyword-triage-*.jsonl"))
        if not files:
            return {
                "schema": KEYWORD_TRIAGE_RUN_SUMMARY_SCHEMA,
                "available": False,
                "note": (
                    "no keyword-triage run has been made yet -- run it from Settings -> "
                    "Diagnostics, or POST /api/diagnostics/keyword-triage/run."
                ),
            }
        path = files[-1]
        header: dict = {}
        footer: dict | None = None
        batches = 0
        # THE FOOTER DESCRIBES ONE INVOCATION; THE FILE DESCRIBES THE RUN. A sweep resumes
        # by APPENDING to the same dated log, and each invocation's counters start from the
        # persisted cursor state -- so an invocation that did nothing (the backend was down)
        # writes a footer of zeros beside thousands of batches of real work. A field log
        # showed exactly that: 6,208 batch records under a footer reading
        # `batches_completed: 0, verdicts_out: 0`, which every reader of the footer alone
        # renders as "this run found nothing". These totals are summed from the per-batch
        # records the run itself wrote, so they are the FILE's own account, exact and
        # invocation-independent. Free: the loop already visits every line.
        logged = {"keywords_in": 0, "verdicts_out": 0, "parse_failures": 0, "missing": 0}
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                schema = rec.get("schema")
                if schema == KEYWORD_TRIAGE_RUN_HEADER_SCHEMA:
                    header = rec
                elif schema == "oo-keyword-triage-batch-1":
                    batches += 1
                    for k in logged:
                        logged[k] += int(rec.get(k, 0) or 0)
                elif schema == KEYWORD_TRIAGE_RUN_SUMMARY_SCHEMA:
                    footer = rec
        return {
            "schema": KEYWORD_TRIAGE_RUN_SUMMARY_SCHEMA,
            "available": True,
            "filename": path.name,
            "run_header": header,
            "batches_logged": batches,
            # What the whole file holds, beside what the last invocation reported. Kept as
            # separate fields rather than reconciled into one number: they measure different
            # things, and a reader that needs the last attempt's own outcome (its state, its
            # error) still has it in `summary`.
            "logged_totals": logged,
            "summary": footer or {"state": "in_progress"},
        }
    except Exception as exc:  # noqa: BLE001 - a diagnostic must degrade, never 500
        return {
            "schema": KEYWORD_TRIAGE_RUN_SUMMARY_SCHEMA,
            "available": False,
            "error": record_text(exc, limit=300),
        }


def _covers() -> str:
    """R1046 (row 1082): ``library_covers`` for a file built from the articles (imported here, when a file is made)."""
    from src.analytics.split_gate import covers

    return covers()
