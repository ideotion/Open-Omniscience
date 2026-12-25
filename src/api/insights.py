"""
Insights API: keyword & entity analytics over the corpus.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Read endpoints (trends, top/trending, associations, context, map) plus a chunked
"index corpus" action that backfills mentions for articles that lack them. Every
number is a real aggregate with method/caveat carried through from
src/analytics/queries.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import json
import logging
import os as _os
import threading as _threading
import time as _time
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.analytics import queries as q
from src.analytics import readmodel as rm
from src.analytics.convergence import find_convergences
from src.analytics.quarantine_scope import not_counted, split_not_screened, with_not_analysed
from src.api import served_cache
from src.api.heavy import HeavyBusy, flight_key, guarded_read, run_heavy
from src.api.search_filters import AdvancedSearch, advanced_search_params
from src.catalog.countries import country_param
from src.database import dispose_hooks as _dispose_hooks
from src.database.maintenance import StatementTimeout, statement_deadline
from src.database.session import get_db
from src.database.source_names import shown_source_name
from src.database.stand_in import (
    not_a_stand_in_article,
    not_a_stand_in_article_id,
    stand_in_article_ids,
)
from src.jobs.background import BackgroundJob, register_job
from src.monitoring.secret_scrub import http_detail, log_failure
from src.utils.cache import SimpleCache

_LOG = logging.getLogger("api.insights")

router = APIRouter(prefix="/api/insights", tags=["insights"])

_VALID_KINDS = ("term", "entity", "non_term", "person", "org", "location")

# --------------------------------------------------------------------------- #
# Response-model POC (audit P3-10, exploratory): field-typed Pydantic response
# schemas for a handful of routes, as a demonstration of what a real (not
# response_model=dict) schema contract would look like on this app's
# dict-first API. See the "response_model coverage" trade-off note in the PR
# description this landed with for the reasoning and the cost/benefit call.
# Deliberately NOT a repo-wide migration — every other route in this module
# (and the other 57 api modules) keeps its bare ``-> dict`` return, unchanged.
# --------------------------------------------------------------------------- #


class _CacheEnvelopeFields(BaseModel):
    """The three keys ``_cached``/``_deadlined`` (see below) splice onto EVERY payload
    they wrap, whenever the read cache is enabled (``OO_INSIGHTS_CACHE_TTL`` != 0, the
    default): ``cached`` (was this a hit), ``computed_at`` (when the underlying compute
    last ran) and ``cache_ttl_s``. They are not part of any handler's own return value —
    read the handler bodies below and you will not find them — but they ARE part of what
    the route actually sends over the wire, so a real response_model has to declare them
    or FastAPI silently drops them from the JSON response, which is exactly the kind of
    response-shape regression this POC exists to prevent, not to introduce. Optional
    because they vanish entirely when the cache is disabled (``OO_INSIGHTS_CACHE_TTL=0``)."""

    cached: bool | None = None
    computed_at: str | None = None
    cache_ttl_s: int | None = None


class InsightsStatus(_CacheEnvelopeFields):
    """Shape of ``queries.status`` -- indexing progress + corpus totals."""

    total_articles: int
    keywords: int
    entities: int
    # R831(2): what the status total holds, absent when it could not be read.
    quarantined: int | None = None
    not_screened: int | None = None
    not_analysed: int | None = None  # R832 (row 421): the re-index has not finished them; never also counted as not screened
    # The three figures that need a full pass over the mention index are ``None`` while that pass has not finished (or failed),
    # with ``index_counts_state`` saying which; never a zero standing for "not known".
    indexed_articles: int | None = None
    remaining: int | None = None
    mentions: int | None = None
    index_counts_state: str | None = None  # "counted" | "computing" | "failed"
    index_counts_computed_at: str | None = None
    index_counts_recount_after_s: int | None = None
    index_counts_reason: str | None = None
    index_counts_failure: dict | None = None
    # The disclosure :mod:`src.api.served_cache` attaches to every payload it serves.
    as_of: str | None = None
    cache_age_s: int | None = None
    verified_current: bool | None = None
    recount_running_s: int | None = None
    pending: bool | None = None
    pending_since: str | None = None


class SourceTypeFacet(BaseModel):
    source_type: str
    articles: int


class SourceTypeFacetsResponse(_CacheEnvelopeFields):
    """Shape of ``queries.source_type_facets``."""

    facets: list[SourceTypeFacet]
    total: int
    method: str
    caveat: str
    # D3 (2026-09-11): present only when served from the off-peak in-memory rollup
    # (src.analytics.source_type_rollup) rather than computed live -- discloses the
    # staleness rather than hiding it (the informed-consent rule every rollup here
    # follows). ``None`` on the live-compute path, exactly like ``cached`` above.
    basis: dict | None = None


class KeywordStatsResolved(BaseModel):
    term: str
    normalized: str
    kind: str
    language: str | None = None


class KeywordStatsTrend(BaseModel):
    window_days: int
    baseline_days: int
    recent: int
    prior: int
    recent_per_day: float
    prior_per_day: float
    expected: float
    growth: float
    growth_is_ratio: bool


class KeywordCooccurrence(BaseModel):
    term: str
    normalized: str | None = None
    cooccur: int
    pmi: float


class KeywordStatsResponse(_CacheEnvelopeFields):
    """Shape of ``queries.keyword_stats`` -- BOTH branches (a resolved keyword
    and the honest "not in your corpus yet" miss both return this same shape;
    ``resolved`` is the only field that differs, so it stays optional here)."""

    term: str
    resolved: KeywordStatsResolved | None = None
    mentions: int
    articles: int
    trend: KeywordStatsTrend
    cooccurrences: list[KeywordCooccurrence]
    method: str
    caveat: str
    #: Row 534 (R877): present while the re-index window is open; ``{"done", "total"}`` of the drain, or ``{}``.
    rebuilding: dict[str, int | str] | None = None

# ---------------------------------------------------------------------------- #
# Whole-corpus read cache (perf, field report 2026-06-18).
#
# top / trending / trending-windows / map all GROUP BY over the full 829k-mention
# table per call (measured 2.7-36 s), and the Home "Trending" panel POLLS one of
# them — 132 calls in one session. They recompute the SAME numbers every time. A
# short TTL cache makes the UI instant; honest about it (computed_at + cache_ttl_s
# + a `cached` flag travel in the payload, like the database-stats cache). We use a
# plain TTL (NOT a write-invalidated probe) on purpose: under continuous scraping a
# write-invalidated cache would be cold on every pass — exactly when the operator is
# looking — so a small disclosed staleness buys a permanently-snappy UI. The cache
# is WARMED in the background after each scrape (warm_cache), so even the first open
# rarely hits a cold query. OO_INSIGHTS_CACHE_TTL overrides; 0 disables.
_CACHE_TTL_S = int(_os.getenv("OO_INSIGHTS_CACHE_TTL", "120"))

# The (limit, series_top) shapes the UI actually requests for trending-windows — the
# warmer MUST mirror these or it warms keys nothing reads (P0-4). Kept in sync with
# src/static/app.js (loadHomeTrends / loadTrendWindows) by a test_repo_invariants guard.
WARM_TRENDING_HOME = (4, 4)
WARM_TRENDING_INSIGHTS = (6, 6)
_read_cache = SimpleCache(max_size=128, default_ttl=max(1, _CACHE_TTL_S))
#: Moved by ``forget_read_answers``: a read that began before it neither stores its answer nor is shared with one that began after.
_read_generation = 0
_read_generation_lock = _threading.Lock()


def forget_read_answers() -> None:
    """Drop every kept answer: something they were computed from changed that a short staleness must not hide (the missing countries
    were filled in, ``mention_places``)."""
    global _read_generation
    with _read_generation_lock:
        _read_generation += 1
        _read_cache.clear()
        _degraded_cache.clear()


def _keep_read(key: str, out: dict, generation: int) -> None:
    with _read_generation_lock:
        if generation == _read_generation:
            _read_cache.set(key, out)


def _degraded_window_s() -> float:
    """How long (``OO_DEGRADED_REPLAY_S``, default 30 s; 0 turns it off) a heavy read that FAILED at the hard statement
    deadline, or came back PARTIAL, is answered again from that outcome instead of being recomputed.

    What it protects is the one corpus connection and the writer behind it: a scan that has just spent its whole
    deadline (60 s) on a corpus the rollup cannot serve is not going to finish sooner a moment later, and Home's 15 s
    tick plus every other open view asked for it again each time (2026-10-16: 533 requests, 362 of them 503 at 60 s,
    75% of a session's wall clock on one question). The window is two ticks of that poll. It is not a cache of
    results: see ``_degraded_cache``."""
    try:
        return max(0.0, float(_os.environ.get("OO_DEGRADED_REPLAY_S", "30")))
    except (TypeError, ValueError):
        return 30.0


#: The short-lived replay store of ``_deadlined(degraded_replay=True)``. ITS WINDOW (``_degraded_window_s``, 30 s) is two
#: ticks of Home's 15 s poll, and that tick storm is all it protects: the same failed or partial scan is not started
#: again inside it, by that poll or by any other open view. Kept apart from ``_read_cache`` on purpose: a
#: partial answer or a failure is a statement about the last few seconds, never a value to serve as the full one for
#: the normal TTL (a partial in ``_read_cache`` was served as the answer for 120 s, and a full hit there must always
#: win over anything in here).
_degraded_cache = SimpleCache(max_size=32, default_ttl=30)


def _degraded_put(key: str, kind: str, value: Any) -> None:
    window = _degraded_window_s()
    if window <= 0:
        return
    _degraded_cache.set(key, {"kind": kind, "value": value, "stored_at": _time.monotonic(), "window_s": window},
                        ttl=max(1, int(window + 0.999)))


def _degraded_get(key: str) -> dict | None:
    """The replayable outcome for ``key`` with the seconds left in its window, or None (expired, off or absent)."""
    hit = _degraded_cache.get(key)
    if not isinstance(hit, dict):
        return None
    left = hit["window_s"] - (_time.monotonic() - hit["stored_at"])
    return {**hit, "left_s": left} if left > 0 else None


def _ckey(name: str, **params) -> str:
    return name + "|" + "|".join(f"{k}={params[k]}" for k in sorted(params))


def _akey(adv: AdvancedSearch | None) -> dict:
    """The advanced filter set's part of a cache key: NOTHING for the default set, so
    every key -- and every warmed key -- a search without advanced filters builds stays
    byte-identical; the whole stored form otherwise, so two filter sets never share one."""
    if adv is None or adv.is_default:
        return {}
    import json

    return {"adv": json.dumps(adv.to_dict(), sort_keys=True)}


# --- S3.3: ONE key builder per cached endpoint ----------------------------- #
#
# The warm keys and the request keys were written out by hand in two places, and
# both had drifted so far that NEITHER warmed spec could ever be read:
#
#   trending-windows  warm  ...|series_top=4|tl=None
#                     req   ...|series_top=4|tl=en      <- the UI always sends
#                                                          target_lang, so this
#                                                          missed for EVERY
#                                                          language, English
#                                                          included, despite the
#                                                          comment claiming the
#                                                          English path was warm
#   top               warm  top|country=None|days=None|group=True|kind=None|limit=20
#                     req   top|...|limit=20|tl=None    <- the warm omitted the
#                                                          tl COMPONENT, so it
#                                                          missed even the
#                                                          no-target_lang caller
#
# warm_cache reported `warmed: [<keys>]` throughout, which reads as success. A
# shared builder is the durable fix: a hand-written near-miss cannot recur if
# there is only one expression.


def trending_windows_key(*, country, kind, limit, series_top) -> str:
    """The cache key for /trending-windows -- used by the endpoint AND the warmer.

    Deliberately carries NO target language: the aggregation is language-neutral
    and the translation is annotated onto a COPY after the cache read, so one
    entry serves all twelve UI languages instead of none.
    """
    return _ckey(
        "trending-windows", country=country, kind=kind, limit=limit, series_top=series_top
    )


def top_key(*, days, country, kind, limit, group, tl) -> str:
    """The cache key for /top -- used by the endpoint AND the warmer."""
    return _ckey(
        "top", days=days, country=country, kind=kind, limit=limit, group=group, tl=tl
    )


def _bind_key(db, key: str) -> str:
    """Bind-qualify a TTL cache key with the session's DB engine id (D5), so a cached
    insights payload is NEVER shared across databases — a test fixture on its own engine and
    the live store computing the same query params get DISTINCT entries (the latent Wave-1
    cross-corpus-share class the audit flagged). Byte-identical BEHAVIOUR for the single-engine
    production case (a constant prefix on every key → the same hit/miss). On an unknown bind we
    return the UNqualified key (never a per-instance key), so dummy-``db`` unit tests still share
    correctly and the background warmer's keys still match the endpoint's for the same engine."""
    try:
        return f"e{id(db.get_bind())}|{key}"
    except Exception:  # noqa: BLE001 - unknown bind -> unqualified (shared), never per-caller
        return key


def _cached(key: str, compute, *, degraded_replay: bool = False):
    """Return the cached payload (flagged ``cached: true``) or compute, stamp the
    freshness window, store and return it. Disabled when the TTL is 0.

    ``degraded_replay``: a payload that says ``partial: true`` is NOT stored here (it would be served as the answer for
    the whole TTL); it goes to the short replay store instead (``_degraded_cache``) and is returned as computed."""
    if _CACHE_TTL_S <= 0:
        return compute()
    hit = _read_cache.get(key)
    if isinstance(hit, dict):
        return {**hit, "cached": True}
    generation = _read_generation
    out = compute()
    if degraded_replay and isinstance(out, dict) and out.get("partial"):
        _degraded_put(key, "partial", out)
        return {**out, "cached": False}
    if isinstance(out, dict) and out.get("segments_not_read"):
        # R826 stage 4f part 3: a segment file that could not be read is a passing fault; the lower bound it caused is
        # returned as computed and never served again from here.
        return {**out, "cached": False}
    if isinstance(out, dict):
        out = {
            **out,
            "computed_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "cache_ttl_s": _CACHE_TTL_S,
        }
        _keep_read(key, out, generation)
        return {**out, "cached": False}
    return out


def _window_noted(fn):
    """Row 534 (R877): the keyword view adds ``rebuilding`` while the re-index window is open. Read on every request,
    after the (possibly cached) answer, so a cached answer never carries a note from another time; one primary-key
    read of ``derived_meta`` through the request's session, no write and no gate (src/analytics/window_note.py).

    Row 546 (R879): while the marker is set, the view's read runs as a WINDOW read: ``_deadlined`` gives it at most
    5 s, and a read that does not finish (or comes back partial, or finds no free slot) answers a 503 whose detail
    says ``not_read`` with the note, never partial figures, zeros or an earlier answer. Its read transaction is ended
    before the answer goes, so the stopped read leaves no snapshot pinning the write-ahead log. ``read_now=1`` (the
    page's one button) runs the read under the ordinary deadline instead. With the marker cleared, the view runs
    exactly as before and ``read_now`` changes nothing."""
    import functools
    import inspect

    from src.analytics import window_note

    @functools.wraps(fn)
    def inner(*args, read_now: bool = False, **kwargs):
        db = kwargs.get("db")
        if db is None:
            return fn(*args, **kwargs)
        note = window_note.rebuilding(db)
        if note is None:
            return window_note.with_note(db, fn(*args, **kwargs))
        try:
            with window_note.window_read(bool(read_now)):
                out = fn(*args, **kwargs)
        except window_note.WindowNotRead:
            _end_read(db)
            raise HTTPException(status_code=503, detail=window_note.not_read_detail(note)) from None
        return window_note.with_note(db, out)

    sig = inspect.signature(fn)
    extra = inspect.Parameter(
        "read_now", inspect.Parameter.KEYWORD_ONLY,
        default=Query(False, description="Row 546: while the re-index window is open, read without its 5 s limit "
                      "(the page's one button). No effect outside the window."),
        annotation=bool,
    )
    params = list(sig.parameters.values())
    inner.__signature__ = sig.replace(parameters=[*params, extra])  # type: ignore[attr-defined]
    return inner


def _end_read(db: Session) -> None:
    """End the request's read transaction now, so a read the window stopped holds no snapshot of the write-ahead log
    while the answer goes out (the request's teardown would end it too, later)."""
    try:
        db.rollback()
    except Exception as exc:  # noqa: BLE001 - the teardown ends it anyway; the answer is not lost to this
        _LOG.debug("window read: rollback after a stopped read failed (%s)", type(exc).__name__)


def _deadlined(db: Session, key: str, compute, *, on_timeout=None, on_busy=None, degraded_replay: bool = False,
               segments_in_key: bool = False):
    """Cache + a bounded-concurrency guard + a statement DEADLINE around the heaviest reads.

    The per-keyword analysis subtabs (associations / graph / framing) and the polled
    windowed aggregations (top / trending / trending-windows / latest / corpus facets)
    are whole-corpus scans that, on a large encrypted corpus, could each run for minutes —
    the field "Loading… forever" freeze, and worse, the request DEATH-SPIRAL where the
    polls stack faster than they finish (field test 2026-07-08, Item 8). Three nested nets:

      * TTL CACHE + background warm (#455/#458) — the primary speed lever; a hot hit never
        touches the connection (the guard/deadline below only run on a cache MISS).
      * BOUNDED CONCURRENCY + SINGLE-FLIGHT (:func:`src.api.heavy.run_heavy`) — at most
        ``OO_HEAVY_CONCURRENCY`` distinct heavy computes at once, and identical concurrent
        misses share ONE compute; the excess fast-fails :class:`HeavyBusy` (→ 429) so the
        polls can never pile onto the one SQLCipher connection.
      * A statement DEADLINE (``statement_deadline``, OO_STATEMENT_TIMEOUT_S, default 60 s)
        aborts a runaway aggregation with a typed StatementTimeout (→ 503) instead of an
        unbounded hang.

    ``on_timeout(exc)`` / ``on_busy(exc)``: when given, a StatementTimeout / HeavyBusy
    returns that value (an honest DEGRADED payload) instead of raising — the graph endpoint
    uses on_timeout so a too-large graph degrades to a message, never a 60s->503 (Item 8).
    A degraded/busy payload is NOT cached (both exceptions fire OUTSIDE ``_cached``, before
    the miss stores), so a transient overrun/backpressure never poisons the cache.

    ``degraded_replay=True`` (the polled trending-windows read): the one exception to "a failure recomputes next time".
    A hard-deadline 503, or a ``partial: true`` payload, is kept for ``_degraded_window_s()`` seconds in a store of its
    own, and a request that finds no full cached answer is given THAT outcome again (the same 503 with a
    ``Retry-After`` of what is left, or the partial payload marked ``replayed``) instead of starting another scan of
    the corpus. A full answer in the normal cache always wins; a partial is never stored there.
    """
    from src.analytics import window_note

    # R826 stage 4f part 3: a payload read over every corpus file is read over the segment files registered when it was
    # computed, so a file added or removed is another key (no earlier answer is served for a corpus that has changed shape). Nothing without segments.
    # Only for a payload read over every file (``segments_in_key``): the others read the shared file alone, and their warm
    # keys (``warm_cache``) must keep matching.
    _sk = _segment_key() if segments_in_key else None
    if _sk is not None:
        key = f"{key}|segments={_sk}"
    # Row 546 (R879): None outside the re-index window (everything below as before), "window" for a read the open
    # window bounds to 5 s, "now" for the read the page's button asked for. Each mode flies on its own key, so a
    # clicked read never shares (and inherits the 5 s stop of) a bounded one, and identical clicks share one read.
    wmode = window_note.read_mode()
    fkey = flight_key(db, key if wmode is None else f"{key}|window-read={wmode}")
    if _read_generation:
        fkey = f"{fkey}|after={_read_generation}"
    bkey = _bind_key(db, key)  # D5: bind-qualify the TTL cache key (never cross-corpus)

    def _run():
        limit = window_note.deadline_seconds(None)
        # Outside the window (and for the clicked read) the call is exactly the one of before.
        with (statement_deadline(db) if limit is None else statement_deadline(db, limit)):
            out = compute()
        if wmode == "window" and isinstance(out, dict) and out.get("partial"):
            # Partial figures are not shown while the window bounds the read: "not read yet" instead (R879).
            raise window_note.WindowNotRead("partial")
        return out

    # Inside the window no earlier outcome is replayed: a bounded read answers for itself, and a click reads afresh.
    if (degraded_replay and wmode is None and _CACHE_TTL_S > 0
            and not isinstance(_read_cache.get(bkey), dict)):
        again = _degraded_get(bkey)
        if again is not None:
            left = int(again["left_s"]) + 1
            if again["kind"] == "failure":
                raise HTTPException(status_code=503, detail=again["value"], headers={"Retry-After": str(left)})
            # still partial, with its own caveat: ``replayed`` and the age of the answer are added, nothing is removed
            return {**again["value"], "cached": True, "replayed": True,
                    "replayed_age_s": round(again["window_s"] - again["left_s"], 1),
                    "replay_window_s": again["window_s"]}

    try:
        return _cached(bkey, lambda: run_heavy(fkey, _run), degraded_replay=degraded_replay)
    except StatementTimeout as exc:
        if wmode == "window":
            raise window_note.WindowNotRead("deadline") from exc
        if on_timeout is not None:
            return on_timeout(exc)
        detail = http_detail(exc)
        if degraded_replay and wmode is None:
            _degraded_put(bkey, "failure", detail)
        raise HTTPException(status_code=503, detail=detail) from exc
    except HeavyBusy as exc:
        _raise_if_heavy_paused(type(exc), http_detail(exc))  # a pause may be typed as a kind of busy: it is still a named pause, not a 429
        if wmode == "window":
            # A 429 is retried by the page on its own; inside the window nothing re-issues a keyword read (R879).
            raise window_note.WindowNotRead("busy") from exc
        if on_busy is not None:
            return on_busy(exc)
        raise HTTPException(
            status_code=429, detail=http_detail(exc), headers={"Retry-After": "2"}
        ) from exc
    except HTTPException:
        # A typed answer that is already an HTTP one (the real ``HeavyPaused`` is, with its own status, words and headers):
        # it goes out as it is. Rebuilding it from ``str(exc)`` doubled the status into the detail ("503: Paused ...") and
        # lost the type.
        raise
    except Exception as exc:
        _raise_if_heavy_paused(type(exc), http_detail(exc))
        raise


#: What ``Retry-After`` a named scan pause carries (the pause's own wait is short; the client's back-off does the rest).
_PAUSE_RETRY_AFTER_S = "10"


def _raise_if_heavy_paused(kind: type, detail: str) -> None:
    """Scans are paused on purpose (``HeavyPaused``, raised by ``run_heavy`` while the write-ahead-log latch is engaged):
    answer 503 with a ``Retry-After`` and the pause's OWN words, so the screen can name it. Matched by class name through
    the MRO, so this file does not depend on where the class lives. It is not stored anywhere: nothing was computed, so
    there is no data to cache, and a replay would go on naming a pause that has already ended (raising it costs
    nothing, the next call asks again). Anything else returns and the caller re-raises."""
    if not any(klass.__name__ == "HeavyPaused" for klass in kind.__mro__):
        return
    # ``X-OO-Paused: wal`` is how a client tells this pause from a statement-deadline 503 (the WAL follow-on sends the same)
    raise HTTPException(
        status_code=503, detail=detail, headers={"Retry-After": _PAUSE_RETRY_AFTER_S, "X-OO-Paused": "wal"}
    ) from None


def _graph_budget_s() -> float:
    """Soft wall-clock budget for the keyword-graph build (Item 8), well under the hard
    statement deadline (OO_STATEMENT_TIMEOUT_S, 60 s). ``layered_graph`` stops expanding
    to hop-2 once it exceeds this and returns the hop-1 graph already built — so the
    endpoint returns a bounded PARTIAL in a few seconds rather than running to the hard
    deadline and 503ing. Read per-call so it can be tuned/overridden in tests."""
    try:
        return max(1.0, float(_os.environ.get("OO_GRAPH_BUDGET_S", "15")))
    except (TypeError, ValueError):
        return 15.0


def _graph_degraded(exc, *, level, term=None, n_articles=None):
    """An honest DEGRADED graph payload for the last-resort hard-deadline net: an EMPTY
    graph (renders as the frontend's graceful "no associations yet" state) carrying an
    actionable message in the fields the frontend already shows (``caveat``), never a 503.
    The soft budget in ``layered_graph`` makes this rare — it returns a partial first.

    The shape MIRRORS the level it stands in for so a client that branches on ``level``
    isn't misled on the timeout path: the ``article_ids`` radial-map path reports
    ``level="article"`` + ``n_articles`` (like ``article_graph``), the keyword/family/
    supergroup path reports the co-occurrence ``method`` + ``term``.
    """
    msg = (
        "This graph is too large to build within the time budget — narrow the "
        + ("selection" if level == "article" else "term or the time window (fewer articles)")
        + " for a result."
    )
    out: dict = {
        "level": level or "keyword",
        "nodes": [],
        "edges": [],
        "degraded": True,
        "bounded": True,
        "disclosure": msg,
    }
    if level == "article":
        out["n_articles"] = n_articles
        out["method"] = (
            "Keywords of the selected article(s), sized by mention count, radiating "
            "from the most-mentioned term (deterministic, always outward)."
        )
        out["caveat"] = (
            "A concept map of the keywords present, not a co-occurrence network; not causation. "
            + msg
        )
    else:
        out["term"] = term
        # Mirror the REAL per-level method/caveat (queries.layered_graph) so a family/
        # supergroup timeout isn't handed the keyword co-occurrence wording (#591 nit).
        _level_wording = {
            "family": (
                "shared-article overlap between keyword FAMILIES (top members each)",
                "Families group surface forms of one entity; overlap counts articles, not causation.",
            ),
            "supergroup": (
                "shared-article overlap between SUPER-GROUPS (curated groups of families); "
                "top unassigned families shown for context",
                "Super-groups are the user's own curation; overlap counts articles, not causation.",
            ),
        }
        method, caveat = _level_wording.get(
            out["level"],
            (
                "PMI/co-occurrence association, two hops (relatives, and their relatives)",
                "Association is not causation; PMI on small samples is noisy.",
            ),
        )
        out["method"] = method
        out["caveat"] = caveat + " " + msg
    return out


# Audit finding 2026-07-17: several downstream analytics functions (corpus_keywords,
# corpus_www, corpus_sentiment, corpus_sources, corpus_facet_article_ids, who_aggregate,
# where_aggregate — src/analytics/queries.py) filter with an UNCHUNKED
# ``X.article_id.in_(article_ids)``. The corpus-* endpoints accept ``cap`` up to 5000
# (Query(..., le=5000)) — well past SQLite's historical 999 bound-variable ceiling, the
# same repo-wide invariant already respected elsewhere (latest.py:_SQL_IN_CHUNK=900, the
# per-module *_IN_CHUNK helpers, GRAPH_ARTICLE_CAP=900). A card/agenda event carrying more
# than this many explicit article_ids (now a real path: diet_self_audit/capacity_implausible
# can carry up to 2000) or a plain search with a high ``cap`` would raise
# "OperationalError: too many SQL variables" instead of an honest result. Clamped HERE,
# at the one shared resolver every corpus-* endpoint funnels through, rather than adding
# per-function chunk+merge logic to each of the ~10 call sites (safer: one bound, not ten
# subtly-different re-aggregations to get right). The existing ``total > len(ids)``
# "capped" disclosure already reports this honestly regardless of why len(ids) < total.
_SQLITE_SAFE_IN_CAP = 900


# --- the per-query id memo (row 513 A, R878) ---------------------------------------------------------------------- #
#
# Explore's Overview asks four endpoints about ONE search at once (keywords, when/where/who, sources, sentiment), and
# each resolved the same query through ``_query_articles``: about 370 ms a call on a 1.1M-article store, four times.
# The memo keeps the ANSWER of that resolution -- the ids, the total and the capped mark, nothing of any article --
# so the other three reuse the first. The terms (R878): ids only, in memory only; keyed by every argument plus a
# corpus GENERATION that any write, delete, quarantine change or restore moves; dropped on unlock (and lock); at most
# ``_IDS_MEMO_MAX`` entries; output identical. The generation (:func:`_ids_memo_generation`) is SQLite's own
# ``data_version`` on the pinned probe connection, the write gate's ``grants`` and ``served_cache``'s invalidation count
# (a restore's swap, a VACUUM and the panic wipe call ``served_cache.invalidate``, which also clears the memo through its
# hook; an engine dispose, which the unlock does, clears it through ``dispose_hooks``). A mover that cannot be read
# means no memo, never "nothing changed". An entry also ages out after ``_IDS_MEMO_TTL_S``: the four calls land within
# a second, so a short life costs nothing. Concurrent callers of one key wait for the first (single
# flight), which is what lets the four parallel GETs share one resolution at all.

_IDS_MEMO_MAX = 8
_IDS_MEMO_TTL_S = 30.0
_IDS_MEMO_WAIT_S = 60.0
_IDS_MEMO_LOCK = _threading.Lock()
#: key -> (bind, generation, stored_at monotonic, ids tuple, total, capped items tuple)
_IDS_MEMO: dict = {}
#: key -> Event set when the first caller's resolution finishes (stored or not)
_IDS_MEMO_FLIGHT: dict = {}
#: bumped by every clear, so a resolution that started before a clear never stores its answer after it
_IDS_MEMO_EPOCH = [0]


def _ids_memo_clear() -> None:
    """Forget every remembered resolution: a corpus swap, the panic wipe, an unlock."""
    with _IDS_MEMO_LOCK:
        _IDS_MEMO.clear()
        _IDS_MEMO_EPOCH[0] += 1


served_cache.on_invalidate(_ids_memo_clear)


def _ids_memo_clear_on_dispose(_engine) -> None:
    """An engine dispose (the unlock opens the store on a fresh pool; a swap, a repair, a lock) forgets the memo too."""
    _ids_memo_clear()


_dispose_hooks.on_engine_disposed(_ids_memo_clear_on_dispose)


def _ids_memo_generation(bind):
    """The corpus generation the memo keys on, or ``None`` when it cannot be read (then nothing is remembered).

    Three movers, each covering what another cannot see: ``PRAGMA data_version`` on the pinned probe connection
    (:func:`_data_version`) moves on a commit by ANY other connection, gated or not, this process or another; the write
    gate's ``grants`` moves on every gated write transaction; ``served_cache.invalidation_count`` moves on a swap,
    a VACUUM or the panic wipe. Only for a pool of interchangeable connections (``_detachable``): on a single-
    connection pool the probe IS the writer, and SQLite does not move ``data_version`` for a connection's own commits."""
    if not _detachable(bind):
        return None
    version, probe = _data_version_read(bind)  # one lock hold: the number and the connection that read it
    grants = served_cache.change_probe()
    if version is None or grants is None or probe is None:
        return None
    from src.analytics import equivalence

    # ``data_version`` restarts on a NEW connection (a fresh one reads 1 again), so a probe that was rebuilt after an error
    # could read the number an entry was stored under: the probe's own identity is part of the generation. The concept
    # rings that widen a query live in files, not the database, and a ring load or a ring-file restore replaces them through
    # ``invalidate_ring_caches`` without a commit: the loaded ring tuple's identity is part of it too. Both are compared by
    # identity (``_Same``), and the entry holds them, so a freed object's id can never be reused under it.
    rings = equivalence.load_rings() if _os.environ.get("OO_KEYWORD_EQUIV", "1") != "0" else None
    return (version, grants, served_cache.invalidation_count(), _Same(probe), _Same(rings))


class _Same:
    """An object compared by identity in a generation tuple (``==`` on the wrapped object could compare contents)."""

    __slots__ = ("obj",)

    def __init__(self, obj) -> None:
        self.obj = obj

    def __eq__(self, other) -> bool:
        return isinstance(other, _Same) and other.obj is self.obj

    def __hash__(self) -> int:
        return id(self.obj)


def _ids_memo_enabled() -> bool:
    return _os.environ.get("OO_IDS_MEMO", "1") != "0"


def _memoised_resolution(db: Session, key: tuple, resolve):
    """``resolve()`` -> ``(ids, total, capped_items)``, shared by concurrent and back-to-back callers of ``key``."""
    if not _ids_memo_enabled():
        return resolve()
    try:
        bind = db.get_bind()
    except Exception:  # noqa: BLE001 - no bind, no memo
        return resolve()
    while True:
        gen = _ids_memo_generation(bind)
        if gen is None:
            return resolve()
        now = _time.monotonic()
        with _IDS_MEMO_LOCK:
            hit = _IDS_MEMO.get(key)
            if hit is not None:
                if hit[0] is bind and hit[1] == gen and now - hit[2] <= _IDS_MEMO_TTL_S:
                    return list(hit[3]), hit[4], hit[5]
                del _IDS_MEMO[key]
            flight = _IDS_MEMO_FLIGHT.get(key)
            if flight is None:
                flight = _IDS_MEMO_FLIGHT[key] = _threading.Event()
                epoch = _IDS_MEMO_EPOCH[0]
                leader = True
            else:
                leader = False
        if not leader:
            # another caller is resolving this key: wait for it, then look again (its answer, or our own turn)
            if not flight.wait(_IDS_MEMO_WAIT_S):
                return resolve()
            continue
        try:
            ids, total, capped_items = resolve()
            with _IDS_MEMO_LOCK:
                # stored under the generation read BEFORE the resolution: a write during it makes the entry stale at once
                # ... and never one a segment file could not be read for (R826 stage 4f part 3: a passing fault)
                if _IDS_MEMO_EPOCH[0] == epoch and "segments_not_read" not in dict(capped_items):
                    _IDS_MEMO[key] = (bind, gen, now, tuple(ids), total, capped_items)
                    while len(_IDS_MEMO) > _IDS_MEMO_MAX:
                        _IDS_MEMO.pop(next(iter(_IDS_MEMO)))
            return ids, total, capped_items
        finally:
            with _IDS_MEMO_LOCK:
                _IDS_MEMO_FLIGHT.pop(key, None)
            flight.set()


def _resolve_corpus(
    db: Session,
    article_ids: str | None,
    *,
    query: str | None,
    source: str | None,
    start_date: str | None,
    end_date: str | None,
    language: str | None,
    tags: str | None,
    cap: int,
    expand: bool = True,
    ui_lang: str | None = None,
    sense: list[str] | None = None,
    literal_cap: int | None = -1,
    adv: AdvancedSearch | None = None,
    capped: dict | None = None,
    files_out: list | None = None,
) -> tuple[list[int], int]:
    """Resolve the analysis corpus to ``(ids, total)``.

    ``files_out`` (R826 stage 4f part 3): a list the caller passes when its aggregates read every corpus file. With
    segment files registered, the corpus is then resolved over every file (the shared file alone otherwise), and a
    :class:`~src.analytics.corpus_files.CorpusFiles` saying which file each id lives in is appended to it. Without
    ``files_out`` the corpus is the shared file's and ``capped`` names the segment files it left out (row 569).

    ``capped`` (row 511, R864): a dict the caller passes in, filled with ``{"cap": N}`` when the
    search matched more articles than the N candidates full-text search ranks. ``total`` is then
    the count among those N only, a lower bound, and the payload says so (:func:`total_flags`).
    An explicit id set is never capped this way: its total is the size of the set it names.

    ``adv`` is the advanced search's filter set (S05-01): the analysis window analyses
    exactly the set its Advanced subtab describes, through the same ``_query_articles``
    call the Articles list and the export make.

    An EXPLICIT article-id set (a Home card / agenda event's *precise* selection,
    comma-separated) takes precedence — deduped, order-preserving, bounded by ``cap``;
    ``total`` discloses the full requested size so the endpoints' ``capped`` flag stays
    honest. Otherwise the article SEARCH runs (the omnibar path), byte-for-byte
    unchanged. This is the substrate for exact-corpus card seeding (maintainer-ruled
    2026-06-16: a card opens the analysis window over the EXACT articles it identified).

    ``cap`` is additionally clamped to ``_SQLITE_SAFE_IN_CAP`` so the returned ids can
    always be safely used in a single ``.in_(...)`` filter downstream.

    CROSS-LANGUAGE (Q501, Q516). ``expand`` / ``ui_lang`` / ``sense`` / ``literal_cap``
    are the same four controls ``/api/articles`` exposes, and threading them here is what
    makes the gate row's bar — *every analysis tab agrees with the Articles list on the
    same concept* — true by construction rather than by coincidence. Before this, the
    hook existed one hop below (``_query_articles`` has taken ``expand`` since R1) and
    ``_resolve_corpus`` simply never passed it, so five analysis tabs searched the literal
    query while the Articles tab beside them searched the concept.

    An EXPLICIT id set is untouched by any of it: there is no term to widen, so sending
    the controls would offer a choice that does not exist.

    ``literal_cap`` uses the sentinel ``-1`` for "the ruled default" because ``None`` is
    the reader turning the cap OFF, and the two must not be spelled the same way.
    """
    cap = min(cap, _SQLITE_SAFE_IN_CAP)
    if article_ids:
        seen: set[int] = set()
        ids: list[int] = []
        for tok in article_ids.split(","):
            tok = tok.strip()
            if tok.isdigit():
                v = int(tok)
                if v not in seen:
                    seen.add(v)
                    ids.append(v)
        # A stand-in (the place-holder a salvage copy writes at a lost id) is no article of the set it was named in: dropped before the cap and the
        # total, so every corpus-* analysis, the link graph and the source coverage leave it (and its "(lost sources N)" source) out.
        lost = stand_in_article_ids(db)
        from src.analytics import corpus_files as _cf
        from src.database import segment_search as _ss

        _before = _cf.snapshot() if files_out is not None else None  # row 409: read before the set is looked up
        _esegs = _ss.active() if files_out is not None else None
        if files_out is not None and _esegs is not None:
            # R826 stage 4f part 3: each id is located first, so a stand-in is recognised in its own file (the shared
            # file's at an id a segment holds is not this corpus's article, and a segment's own is read there).
            files = _locate(db, _esegs, ids, capped, stand_ins=True)
            ids = [v for v in ids if not (v in files.stand_ins if v in files.where else v in lost)]
            total = len(ids)
            ids = ids[:cap]
            files_out.append(files)
            return ids, total
        if _before is not None:
            _closed_set_flag(capped, _before)
        if lost:
            ids = [v for v in ids if v not in lost]
        return ids[:cap], len(ids)
    from src.api.main import _query_articles, _query_expander
    from src.database import segment_search as _segsearch

    _all_files = files_out is not None and _segsearch.active() is not None

    def resolve():
        exact = bool(adv is not None and adv.exact)
        expander = _query_expander(
            query, enabled=expand and not exact, ui_lang=ui_lang, senses=sense, cap=literal_cap
        )
        mark: dict = {}
        cov: dict = {}
        wh: dict = {}
        ids, total = _query_articles(
            db, query=query, source=source, start_date=start_date, end_date=end_date,
            language=language, tags=tags, limit=cap, offset=0, expand=expander, adv=adv,
            # R826 stage 4c: a tab that counts over the main file only counts the main file's set (its ids and its total
            # agree), and the page says the other parts are not covered; a tab whose aggregates read every file (stage 4f
            # part 3, ``files_out``) resolves over every file.
            shared_only=not _all_files,
            coverage=cov if _all_files else None,
            # Row 505: the ids alone, in the same order -- not 900 full rows (bodies decrypted) read for their ids.
            ids_only=True,
            capped=mark,  # R864, row 511: past the candidate cap the total is a lower bound
            where_out=wh if _all_files else None,
        )
        if _all_files:
            # the file the list read each id from rides with the memoised ids, under a key no flag uses
            mark[_WHERE_ITEM] = tuple(sorted(wh.items()))
        if cov:
            # files the search could not read, or does not reach: their matches are not in the total (a lower bound)
            not_covered = int(cov.get("not_covered", 0) or 0)
            unread = max(0, int(cov.get("total", 0) or 0) - int(cov.get("searched", 0) or 0) - not_covered)
            if unread:
                mark["segments_not_read"] = unread
            if not_covered:  # files this kind of search does not reach: a lasting reason, said as such (row 569)
                mark["segments_not_covered"] = not_covered
        return list(ids), total, tuple(sorted(mark.items()))

    # Row 513 A (R878): every argument the resolution reads is in the key; ``repr`` of the advanced-search dataclass
    # names each of its fields.
    key = (
        "resolve", query, source, start_date, end_date, language, tags, cap, bool(expand), ui_lang,
        tuple(sense) if sense is not None else None, literal_cap, repr(adv) if adv is not None else None,
        # stage 4f part 3: a resolution over every file is a different answer, and so is one over another set of files
        _segment_key() if _all_files else None,
    )
    ids, total, capped_items = _memoised_resolution(db, key, resolve)
    items = dict(capped_items)
    known = items.pop(_WHERE_ITEM, None)
    if capped is not None:
        capped.update(items)
    if _all_files and files_out is not None:
        segs = _segsearch.active()
        if known and segs is None:
            # The segment set closed between the search and now: the ids the list read there are in no figure (never a
            # shared-file row at the same id), and the payload says the figures are a lower bound.
            from src.analytics.corpus_files import CorpusFiles

            gone = {s for _i, s in known}
            if capped is not None:
                capped["segments_not_read"] = max(int(capped.get("segments_not_read", 0) or 0), len(gone))
            files_out.append(CorpusFiles(None, where=dict(known), missed=gone))
            return ids, total
        if known is not None and segs is not None:
            # The search or browse that listed these ids named each one's file: the figures read the very article the list
            # shows (a shared-file row that matched at a segment's id stays the shared file's, as the list has it).
            from src.analytics.corpus_files import CorpusFiles

            files_out.append(CorpusFiles(segs, where=dict(known)))
        else:
            _locate_into(db, ids, files_out, capped)
        return ids, total
    if capped is not None:
        # Row 569: the segment files this main-file-only read left out (``total_flags`` then says the total is a lower
        # bound). Read here, outside the id memo, so a segment file registered after a resolution was memoised is still named
        # (a route's whole-payload cache, ``_CACHE_TTL_S``, can still serve its earlier answer until it expires).
        from src.database import segment_search as _segsearch

        _segs = _segsearch.active()
        if _segs is not None:
            capped["segments_not_covered"] = len(_segs.segments)
        else:
            _closed_set_flag(capped, None)
    return ids, total


def _closed_set_flag(capped: dict | None, before: tuple[int, bool] | None) -> None:
    """Row 409 (R826 condition (1) follow-up): this corpus was read with no segment set open while segment files exist
    (:func:`~src.analytics.corpus_files.segments_closed_with_files`; with ``before``, a snapshot taken before the set was
    looked up, also a set that opened while the read ran: :func:`~src.analytics.corpus_files.read_missed_segments`). The
    segments' articles are in no figure: a lower bound (``segments_not_read``; how many files is not known while the set is
    closed, so at least one is said)."""
    from src.analytics import corpus_files as _cf

    if capped is None:
        return
    if _cf.read_missed_segments(before) if before is not None else _cf.segments_closed_with_files():
        capped["segments_not_read"] = max(int(capped.get("segments_not_read", 0) or 0), 1)


#: The ``capped`` item a resolution over every file stores its ``{id: segment}`` map under (never a flag: it is popped first).
_WHERE_ITEM = "__where__"


def _segment_key() -> tuple | None:
    """The registered segment files, as a memo key part: a file added, removed or re-registered is another corpus. With
    them, the segment view (``segment_open.view``, R826 condition (1)): a segment that became unreadable, or a set opened
    again, is another key too, so an exact answer that read a file is never served once that file cannot be read."""
    from src.database import segment_open as _segopen
    from src.database import segment_search as _segsearch

    # Read first: a change after this read can pair this view with the files it left, a key no later read uses; never an
    # answer computed before a change under a key read after it.
    v = _segopen.view()
    segs = _segsearch.active()
    if segs is None:
        # Segment files that may exist but are not open here (held by a restore or encrypt, closed and not yet opened
        # again, or a registry that was not read) are another key too, never the one of a corpus that has none.
        return (v, "closed") if _segopen.segments_closed() else None
    return v, tuple((s.seg_no, s.id_lo, s.id_hi, s.generation) for s in segs.segments)


def _locate_into(db: Session, ids: list[int], files_out: list, capped: dict | None) -> None:
    """Append where each id of ``ids`` lives (R826 stage 4f part 3) to ``files_out``; a segment that cannot be read makes
    the corpus's figures a lower bound (``segments_not_read`` in ``capped``). Nothing is appended without segments."""
    from src.database import segment_search as _segsearch

    segs = _segsearch.active()
    if segs is not None:
        files_out.append(_locate(db, segs, ids, capped))


def _locate(db: Session, segs, ids: list[int], capped: dict | None, *, stand_ins: bool = False):
    """:func:`~src.analytics.corpus_files.locate` under the session's deadline; a segment it cannot read is named in
    ``capped`` (``segments_not_read``)."""
    from src.analytics.corpus_files import locate
    from src.database.maintenance import other_connection_watch

    files = locate(segs, ids, watch=other_connection_watch(db), stand_ins=stand_ins)
    if files.missed and capped is not None:
        capped["segments_not_read"] = max(int(capped.get("segments_not_read", 0) or 0), len(files.missed))
    return files


def corpus_files_flags(files_out: list, capped: dict) -> None:
    """After the aggregates ran: a segment one of them could not read joins ``segments_not_read`` (a lower bound)."""
    if files_out and files_out[0].missed:
        capped["segments_not_read"] = max(int(capped.get("segments_not_read", 0) or 0), len(files_out[0].missed))


def total_flags(capped: dict | None) -> dict:
    """``total_exact`` and, past the cap, ``candidate_cap`` -- the names the article list uses (R864, row 508).

    ``total_exact: False`` means ``total_matched`` counts the most relevant matches only (a lower bound, said on
    screen as "At least N"); ``candidate_cap`` is the number full-text search ranks."""
    capped = capped or {}
    # Row 569 (557's rule): a query corpus is read from the main file alone while segment files exist (stage 4f), so their
    # matches are left out and the total is a lower bound then too. ``segments_not_covered`` counts those files.
    not_covered = int(capped.get("segments_not_covered", 0) or 0)
    # R826 stage 4f part 3: segment files a corpus read over every file could not read (never guessed): a lower bound too.
    not_read = int(capped.get("segments_not_read", 0) or 0)
    out: dict = {"total_exact": "cap" not in capped and not not_covered and not not_read}
    if "cap" in capped:
        out["candidate_cap"] = int(capped["cap"])
    if not_covered:
        out["segments_not_covered"] = not_covered
    if not_read:
        out["segments_not_read"] = not_read
    return out


def _corpus_expander(
    db,
    *,
    article_ids: str | None,
    query: str | None,
    expand: bool,
    ui_lang: str | None,
    sense: list[str] | None,
    literal_cap: int | None = -1,
):
    """The disclosure hook for ONE analysis-tab request, or ``None``.

    Built with the SAME arguments ``_resolve_corpus`` resolves the corpus with, so the
    sentence a tab prints and the search it printed it about come from one configuration.
    ``None`` for an id-seeded corpus (nothing was widened) and for a reader who turned
    expansion off, so those payloads carry no extra weight and no extra sentence.

    It is deliberately a SECOND object rather than the one ``_resolve_corpus`` used: an
    expander records what it did, and handing the same instance to two searches would
    make the disclosure describe both at once.
    """
    if article_ids or not query or not expand:
        return None
    from src.api.main import _query_expander

    return _query_expander(
        query, enabled=True, ui_lang=ui_lang, senses=sense, cap=literal_cap
    )


def _cross_language_block(
    db,
    *,
    article_ids: str | None,
    query: str | None,
    expand: bool,
    ui_lang: str | None,
    sense: list[str] | None,
    literal_cap: int | None = -1,
) -> dict | None:
    """The ``cross_language`` disclosure for one analysis tab, or ``None``.

    An expander records what it did only once something ASKS it, so this re-runs the very
    parse the search ran (``build_match`` is pure — no database, no index) and reads the
    disclosure off the result. That is what makes the sentence and the search agree by
    construction: a block built from the same query under the same settings cannot
    describe an expansion the search did not perform.

    A parse failure yields ``None`` rather than raising: the corpus resolution above has
    already answered, and blanking an analysis tab to explain a query the reader can see
    on screen would trade a caveat for an outage.
    """
    exp = _corpus_expander(
        db,
        article_ids=article_ids,
        query=query,
        expand=expand,
        ui_lang=ui_lang,
        sense=sense,
        literal_cap=literal_cap,
    )
    if exp is None:
        return None
    from src.database.fts import build_match

    try:
        build_match(query, expand=exp, grammar=True)
    except Exception:  # noqa: BLE001 - a disclosure must never blank the tab it explains
        return None
    return exp.disclosure()


class KeywordFilterUpdate(BaseModel):
    excluded: list[str] | str | None = None
    min_length: int | None = None
    drop_numeric: bool | None = None
    use_builtin_stopwords: bool | None = None


class TermBody(BaseModel):
    term: str


@router.get("/filter")
def get_filter() -> dict:
    """Current keyword-filter settings (excluded terms, min length, options)."""
    from src.analytics.filters import load_settings

    return load_settings().to_dict()


@router.put("/filter")
def update_filter(update: KeywordFilterUpdate) -> dict:
    """Update keyword-filter settings (excluded list / min length / options)."""
    from src.analytics.filters import save_settings

    return save_settings(update.model_dump(exclude_unset=True)).to_dict()


@router.get("/filter/builtin")
def get_builtin_stopwords(q: str = "", limit: int = 500) -> dict:
    """The built-in multilingual stoplist actually filtering keywords — read-only.

    The manual excluded list (GET /filter) is small and editable, but the bulk of the
    filtering is this automatic ~2,500-word multilingual stoplist, which the user could
    not see before (only a toggle). Surface it so "show the current filter-out list" is
    honest: return the total count plus a bounded, optionally-searched slice (these words
    are curated + language-scoped, so editing them is a code change — this view is
    read-only; the toggle in /filter turns the whole list on or off)."""
    from src.analytics.extract import global_stopwords

    terms = sorted(global_stopwords())
    total = len(terms)
    needle = " ".join(q.split()).casefold()
    if needle:
        terms = [w for w in terms if needle in w]
    matched = len(terms)
    lim = max(1, min(2000, int(limit) if str(limit).lstrip("-").isdigit() else 500))
    return {"total": total, "matched": matched, "terms": terms[:lim], "capped": matched > lim}


@router.post("/exclude")
def exclude_term(body: TermBody) -> dict:
    """Hide a keyword from all listings (reversible; stored mentions are kept)."""
    from src.analytics.filters import add_excluded

    if not body.term.strip():
        raise HTTPException(status_code=400, detail="term is required")
    return add_excluded(body.term).to_dict()


@router.post("/include")
def include_term(body: TermBody) -> dict:
    """Re-include a previously excluded keyword."""
    from src.analytics.filters import remove_excluded

    return remove_excluded(body.term).to_dict()


# --- /status data-version probe (D0) -------------------------------------- #
# The /status cache key must change whenever the corpus is written by ANY connection, so a
# poll after a commit never serves a stale count. SQLite's ``PRAGMA data_version`` reports
# exactly that — but ONLY on a LONG-LIVED connection: the value is connection-LOCAL, and on
# a FRESH connection it reads a value that does NOT track other connections' commits, while
# ``total_changes()`` resets to 0. Under the churning overflow pool (session.py closes
# overflow connections on return, each re-deriving the SQLCipher key) a request handler
# tends to see a fresh connection, so probing on the request's own connection went blind: a
# poll on a fresh connection AFTER another connection committed produced the SAME key and
# served the stale count for the whole TTL (the confirmed #595/A3 defect).
#
# The fix: read ``data_version`` on our OWN pinned, probe-only connection per engine. Because
# that connection is never a writer's, it observes every OTHER-connection commit (the
# pragma's documented purpose). It is read-only, guarded by a lock (a raw DBAPI connection is
# not safe for concurrent use), and rebuilt once on any error (dispose-safe). A strong engine
# reference is held alongside so ``id(engine)`` cannot be recycled onto a stale probe
# connection (the test-fixture hazard); tests clear it via ``_reset_status_probe_for_tests``.
#
# THE PROBE IS DETACHED FROM THE POOL (2026-09-30, field diagnostics rank 12; only for a pool of
# interchangeable connections, see ``_detachable``). It used to stay
# a pooled checkout for the life of the process: all 16 field instances showed "one API-thread
# checkout held for the whole process life", which hands-on on the real app turned out to be
# exactly this connection (GET /api/articles -> _browse_total_with_source -> here). It is idle and
# does not pin the WAL (tests/test_wal_pin_facts.py), but it took one of the pool's slots for
# ever and nothing counted it: on the small tier (6 + 6, margin 4) the app really had three
# slots for API requests, and D44's "cap 8, pool 12, margin 4" held only on paper. A detached
# connection is the pool's no longer (the slot is free, ``close()`` really closes it), so the
# cost is the probe's own one extra connection, and the price is that ``engine.dispose()``
# does not close it: a listener on the engine's ``engine_disposed`` event does (unlock, a
# restore's swap, a shutdown all dispose), so a replaced store file is never read through a
# stale handle and Windows is not left holding the old file.
_PROBE_LOCK = _threading.Lock()
# id(engine) -> dedicated raw DBAPI connection (detached from the pool when ``_detachable``)
_PROBE_CONNS: dict[int, Any] = {}
_PROBE_ENGINES: dict[int, Any] = {}  # id(engine) -> engine (strong ref pins id() against recycle)
_PROBE_CLOSE_WAIT_S = 5.0  # how long a dispose waits for a probe read in flight before leaving it to rebuild


def _detachable(bind) -> bool:
    """Whether the engine's pool may give up the probe's connection for good.

    A queue pool (the app's own, file-backed) and a null pool hand out interchangeable
    connections, so a detached one is simply a connection that is the pool's no more. A
    ``StaticPool`` or ``SingletonThreadPool`` (an in-memory test engine) owns ONE connection that
    IS the database: detaching it empties the pool's record and the next checkout opens a new,
    empty ``:memory:`` database ("no such table"; #1289 broke eleven tests in four files this
    way). Those keep the probe pooled, as before; the app never builds one. The test is by pool
    CLASS, not by database: a queue or null pool over an in-memory URL would be detached although
    each of its connections is a different empty database. Nothing in ``src/`` builds that (every
    engine is file-backed or not SQLite), and an unknown pool, or none, is kept pooled.
    """
    try:
        from sqlalchemy.pool import NullPool, QueuePool

        return isinstance(bind.pool, (QueuePool, NullPool))
    except Exception:  # noqa: BLE001 - unknown pool -> keep the safe, pooled behaviour
        return False


def _data_version(bind) -> str | None:
    """The SQLite ``PRAGMA data_version`` read on a PINNED probe-only connection for ``bind``
    (an Engine) — a value that bumps whenever ANY other connection commits, and is stable
    otherwise. Returns the value as a string, or ``None`` when unavailable (the caller then
    falls back to a per-call key — never a wrong cache hit)."""
    return _data_version_read(bind)[0]


def _data_version_read(bind) -> tuple[str | None, Any]:
    """:func:`_data_version` and the probe connection it was read on, taken in ONE hold of ``_PROBE_LOCK``: a value
    is only meaningful against the connection that produced it (``data_version`` restarts on a new one)."""
    eid = id(bind)
    with _PROBE_LOCK:
        for attempt in (0, 1):  # rebuild the pinned connection once if it went stale/disposed
            conn = _PROBE_CONNS.get(eid)
            try:
                if conn is None:
                    conn = bind.raw_connection()  # held, never .close()d on success -> pinned
                    # Out of the pool's accounting: the pool's slot is free again and the
                    # dispose listener below owns this connection's end of life. Only for a
                    # pool that hands out interchangeable connections (see _detachable).
                    if _detachable(bind):
                        conn.detach()
                    _PROBE_CONNS[eid] = conn
                    _PROBE_ENGINES[eid] = bind
                cur = conn.cursor()
                try:
                    cur.execute("PRAGMA data_version")
                    row = cur.fetchone()
                finally:
                    cur.close()
                return (str(row[0]) if row and row[0] is not None else None), conn
            except Exception:  # noqa: BLE001 - stale/disposed conn -> drop + rebuild once, else give up
                _PROBE_CONNS.pop(eid, None)
                try:
                    if conn is not None:
                        conn.close()
                except Exception:  # noqa: BLE001 - best-effort cleanup
                    pass
                if attempt == 1:
                    return None, None
        return None, None


def _close_probe(eid: int) -> bool:
    """Close and forget the probe for engine ``eid``. Waits a bounded time for a read in
    flight (a raw DBAPI connection is not safe for concurrent use); if that read does not end
    the entry is dropped anyway, so the NEXT call builds a fresh connection -- never a read
    through a stale one. Returns whether a connection was closed."""
    got = _PROBE_LOCK.acquire(timeout=_PROBE_CLOSE_WAIT_S)
    try:
        conn = _PROBE_CONNS.pop(eid, None)
        _PROBE_ENGINES.pop(eid, None)
        if conn is None:
            return False
        if not got:
            return False  # a read holds the lock; it will finish on the dropped handle
        with contextlib.suppress(Exception):  # best-effort: the file handle is what matters
            conn.close()
        return True
    finally:
        if got:
            _PROBE_LOCK.release()


def _close_probe_on_engine_disposed(engine) -> None:
    """Close the probe of an engine that was just disposed (a no-op for every other engine).

    ``Engine.dispose()`` closes the pool's CHECKED-IN connections and leaves everything else:
    a detached probe would outlive an unlock, a restore's file swap and a shutdown, reading a
    replaced file (and pinning the old one open on Windows).

    Row 469: this used to be an ``event.listen`` on the live engine, added on the first probe read
    while other threads ran statements on it (the race row 468 found in the re-index page cache).
    It is now one callback in :mod:`src.database.dispose_hooks`, whose single class-level listener
    is registered before any engine exists. ``_PROBE_ENGINES`` holds the engine itself, so the
    identity check cannot match a new engine that reuses a freed one's id."""
    eid = id(engine)
    if _PROBE_ENGINES.get(eid) is engine:
        _close_probe(eid)


_dispose_hooks.on_engine_disposed(_close_probe_on_engine_disposed)


def _reset_status_probe_for_tests() -> None:
    """Close every pinned probe connection and clear the registry (test hook). A fixture
    engine's ``id()`` must not survive into another test's probe, and its pinned connection
    must not leak — the autouse fixtures in the /status tests call this between tests."""
    with _PROBE_LOCK:
        for conn in _PROBE_CONNS.values():
            with contextlib.suppress(Exception):  # best-effort cleanup
                conn.close()
        _PROBE_CONNS.clear()
        _PROBE_ENGINES.clear()


# --------------------------------------------------------------------------- #
# /status: the two whole-index scans run in the BACKGROUND, carried in proportion to their cost
# --------------------------------------------------------------------------- #
#
# ``/api/insights/status`` is polled every 6 s by the Insights tab. It used to be keyed on ``PRAGMA data_version``, which changes
# on every commit by any connection, so during a collection pass (a commit per batch, ``index_article`` inside it) EVERY poll was a
# miss and ran two whole-table scans of the mention index on the request thread, with no deadline and no concurrency cap
# (audit 0.5.0, A-002; ``count(*)`` over about 12 M mentions measured 55 s, 182 s under other load, on the field corpus).
# It now goes through :mod:`src.api.served_cache` like ``/api/database/figures``: the totals (index-backed, exact now) answer at
# once, the two scans run once at a time on a background thread under a statement deadline, and a finished scan is carried for ten
# times its own measured duration. The scan fields are ``null`` with a named state while they are not known, never a zero.

#: Seconds before a served status is considered for a background recompute (when something was written). A recompute inside the
#: scans' window refreshes only the index-backed totals and starts no scan. Matches the Home stats interval (15 s).
_STATUS_TTL_S = 15

#: The served-cache key, namespaced because the cache dict is process-global and shared with the database and library routes.
_STATUS_KEY = "insights:status"

#: The statement deadline of EACH background scan, in seconds. It protects the pooled connection and the read snapshot a scan
#: holds (an open read pins the WAL from checkpointing), not the request, which no longer waits on it. The field's worst measured
#: ``count(id)`` over this index is 182 s (diagnostics of 2026-10-16: ``SELECT count(keyword_mentions_all.id)``, 182,137 ms, on an
#: ENCRYPTED store -- ``at_rest_state: "unlocked-encrypted"``, 6.7 GB file, 2 CPUs -- so no plaintext-to-SQLCipher factor applies
#: to it); the figures count, the same shape, measured 55 s under less load. The OTHER scan here, ``count(distinct article_id)``,
#: measured 1.2 to 1.4 times ``count(id)`` cold on a synthetic 12 M-row PLAINTEXT index (2026-10-26), and 1.2 to 1.7 times on
#: RC2's SQLCipher indexes at 12 M and 36 M rows (``rc-diagnostics/remeasure-a002-2026-10-26.md``; ratios transfer, its absolute
#: seconds do not). So its worst on the field box is INFERRED at 1.4 x 182 = 255 s (310 s at the 1.7 worst ratio): a floor-ish
#: estimate, not a bound. 500 s is 1.6 times 310 s (the worst measured ratio) and 2.0 times 255 s. A scan that passes it is a
#: named, retried failure, not a wrong number. ``OO_STATUS_SCAN_DEADLINE_S`` changes it; 0 disables it.
_STATUS_SCAN_DEADLINE_S = 500.0

#: A finished pair of scans is carried, not repeated, for this many times its own measured duration: the same factor #1439 gave the
#: figures count (``_FIGURES_COUNT_DUTY_FACTOR``), which caps the scans at 1/10 of one core, what the collectors on a 2-core box
#: need. The window is shorter than ``_STATUS_TTL_S`` only when the scans take under 1.5 s, where they simply repeat.
_STATUS_SCAN_DUTY_FACTOR = 10

#: How long a scan that failed is NOT retried, in seconds: 1,200 s. Each of the two scans has its OWN deadline, so a pair that
#: fails on its second scan has spent up to twice the deadline (1,000 s) before it is thrown away: a failing corpus holds a
#: connection and a snapshot for at most 1,000 s in every 2,200 s. The figures use 900 s for their 300 s deadline.
_STATUS_FAILURE_WINDOW_S = 1200

_STATUS_MEMO_LOCK = _threading.Lock()
#: The last finished scans: {"bind", "epoch", "total_articles", "indexed", "mentions", "duration_s", "finished_at" (epoch s)}. In
#: memory only, so after a restart the first scans run at once and are measured again. Bound to the database they scanned by the
#: engine OBJECT (a second engine never inherits them) AND by the corpus epoch AND by a generation that ``served_cache.invalidate()``
#: (a restore's swap, a VACUUM) bumps. The engine object alone says nothing: a swap keeps the one module-level engine while the
#: file under it is replaced (the trap ``source_country_rollup`` records). The epoch is 0 on any file never bumped, so it tells
#: two young corpora apart only when a re-index, prune, fold or restore-merge has bumped one of them: in practice the generation
#: is what covers a swap, and the panic wipe calls ``served_cache.invalidate()`` too (0.5.1 item 38). ``total_articles`` is read right after the distinct-article scan, so ``remaining`` is the
#: difference of two readings taken together.
_STATUS_MEMO: dict = {}
#: When the last pair FAILED: {"bind", "epoch", "at" (epoch s), "payload" (the failure fields)}. It lives here, not in the cache
#: entry's TTL, so the cheap totals keep refreshing while the failure stands; a retry happens when the window ends.
_STATUS_FAILURE: dict = {}
#: Bumped whenever the carried state is forgotten, so a scan that was already running when the corpus was swapped does not
#: store its numbers afterwards.
_STATUS_GENERATION = [0]


def _status_now_s() -> float:
    return _time.time()


def _status_clock() -> float:
    """The monotonic clock the scans are timed with (a seam, so a test can move it)."""
    return _time.monotonic()


def _forget_status_scans() -> None:
    """Forget the carried scans and any recorded failure. Run by ``served_cache.invalidate`` (a restore's swap, a VACUUM) and by
    the tests: what was counted is about the file that was there before."""
    with _STATUS_MEMO_LOCK:
        _STATUS_MEMO.clear()
        _STATUS_FAILURE.clear()
        _STATUS_GENERATION[0] += 1


served_cache.on_invalidate(_forget_status_scans)


def _corpus_epoch(db: Session) -> int:
    from src.analytics.corpus_epoch import get_corpus_epoch

    return get_corpus_epoch(db)


def _status_scan_deadline_s() -> float:
    try:
        return float(_os.environ.get("OO_STATUS_SCAN_DEADLINE_S", _STATUS_SCAN_DEADLINE_S))
    except ValueError:
        return _STATUS_SCAN_DEADLINE_S


def _same_database(db: Session, held: dict, epoch: int) -> bool:
    """Whether ``held`` (the memo or the failure record) was made over the database ``db`` reads now."""
    try:
        return bool(held) and db.get_bind() is held["bind"] and held["epoch"] == epoch
    except Exception:  # noqa: BLE001 - any doubt about the database -> scan again
        return False


def _carried_status_scans(db: Session, epoch: int) -> dict | None:
    """The previous scans, when still inside their cost-proportional window and made over this database; else None."""
    with _STATUS_MEMO_LOCK:
        memo = dict(_STATUS_MEMO)
    if not _same_database(db, memo, epoch):
        return None
    return memo if _status_now_s() - memo["finished_at"] < _STATUS_SCAN_DUTY_FACTOR * memo["duration_s"] else None


def _held_status_failure(db: Session, epoch: int) -> dict | None:
    """The recorded failure, while its retry window stands over this database; else None (and the scans run again)."""
    with _STATUS_MEMO_LOCK:
        failure = dict(_STATUS_FAILURE)
    if not _same_database(db, failure, epoch):
        return None
    return failure if _status_now_s() - failure["at"] < _STATUS_FAILURE_WINDOW_S else None


def _remember_status_scans(
    db: Session, epoch: int, generation: int, total: int, indexed: int, mentions: int, duration_s: float,
) -> dict | None:
    try:
        bind = db.get_bind()
    except Exception:  # noqa: BLE001 - without a bind the scans cannot be told apart from another database's
        return None
    memo = {
        "bind": bind, "epoch": epoch, "total_articles": total, "indexed": indexed, "mentions": mentions,
        "duration_s": duration_s, "finished_at": _status_now_s(),
    }
    with _STATUS_MEMO_LOCK:
        if _STATUS_GENERATION[0] != generation:
            return None  # the carried state was forgotten while these scans ran: they may be about the file that was swapped out
        _STATUS_MEMO.clear()
        _STATUS_FAILURE.clear()
        _STATUS_MEMO.update(memo)
    return memo


def _status_scan_fields(memo: dict) -> dict:
    """The scan fields of the payload, with WHEN they were counted and how long they are carried: ``remaining`` is the difference of
    the two readings taken together at that moment, not of today's total."""
    return {
        "indexed_articles": memo["indexed"],
        "remaining": max(0, memo["total_articles"] - memo["indexed"]),
        "mentions": memo["mentions"],
        "index_counts_state": "counted",
        "index_counts_computed_at": datetime.fromtimestamp(memo["finished_at"], UTC).isoformat(timespec="seconds"),
        "index_counts_recount_after_s": int(_STATUS_SCAN_DUTY_FACTOR * memo["duration_s"]),
    }


def _compute_status(db: Session) -> dict:
    """The background computation: the index-backed totals, then the two mention scans, each under a statement deadline.

    A scan that cannot finish is a NAMED failure (``index_counts_state: "failed"`` with its kind, deadline, time and retry window),
    and the failure is held for that window instead of being tried again per poll. A finished pair is carried for
    ``_STATUS_SCAN_DUTY_FACTOR`` times its measured duration. Either way a recompute inside the window refreshes the cheap totals
    and starts no scan, and the entry is stored UNVERIFIED (``__unverified__``): the write probe vouches for the totals, never for
    a count taken earlier, so the window ending is noticed even when nothing was written."""
    from src.api.database import _failure_kind
    from src.database.maintenance import MemoryShort

    with _STATUS_MEMO_LOCK:
        generation = _STATUS_GENERATION[0]  # BEFORE the first read: an invalidate after this point makes every number below suspect
    out = q.status_totals(db)
    epoch = _corpus_epoch(db)
    carried = _carried_status_scans(db, epoch)
    if carried is not None:
        out.update(_status_scan_fields(carried))
        out["__unverified__"] = True
        return out
    held = _held_status_failure(db, epoch)
    if held is not None:
        out.update(held["payload"])
        out["index_counts_failure"] = {
            **held["payload"]["index_counts_failure"],
            "retry_after_s": max(0, int(_STATUS_FAILURE_WINDOW_S - (_status_now_s() - held["at"]))),
        }
        out["__unverified__"] = True
        return out
    deadline = _status_scan_deadline_s()
    started = _status_clock()
    try:
        with statement_deadline(db, deadline):
            indexed = q.status_indexed_articles(db)
        total = q.status_totals(db)["total_articles"]
        with statement_deadline(db, deadline):
            mentions = q.status_mentions(db)
    except Exception as exc:  # noqa: BLE001 - a failed scan is recorded, never raised into a poller
        fields = {
            "indexed_articles": None,
            "remaining": None,
            "mentions": None,
            "index_counts_state": "failed",
            "index_counts_failure": {
                "kind": _failure_kind(type(exc), MemoryShort, StatementTimeout),
                "deadline_s": deadline,
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "retry_after_s": _STATUS_FAILURE_WINDOW_S,
            },
        }
        out.update(fields)
        out["__unverified__"] = True
        with contextlib.suppress(Exception):
            bind = db.get_bind()
            with _STATUS_MEMO_LOCK:
                if _STATUS_GENERATION[0] == generation:
                    _STATUS_FAILURE.clear()
                    _STATUS_FAILURE.update({"bind": bind, "epoch": epoch, "at": _status_now_s(), "payload": fields})
        with contextlib.suppress(Exception):
            db.rollback()  # the interrupted statement leaves the transaction unusable for the next caller of this session
        return out
    memo = _remember_status_scans(db, epoch, generation, total, indexed, mentions, max(_status_clock() - started, 0.001))
    if memo is None:
        out.update(
            {
                "indexed_articles": indexed,
                "remaining": max(0, total - indexed),
                "mentions": mentions,
                "index_counts_state": "counted",
                "index_counts_computed_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "__discard__": True,  # not carried and not cached (no bind, or the corpus was swapped mid-scan): counted over a file that may be gone
            }
        )
    else:
        out.update(_status_scan_fields(memo))
    return out


def _status_pending(db: Session) -> dict:
    """What a cold request is answered with while the scans run: the totals, exact now, and the scan fields as NOT YET KNOWN."""
    out = q.status_totals(db)
    out.update(
        {
            "indexed_articles": None,
            "remaining": None,
            "mentions": None,
            "index_counts_state": "computing",
            "index_counts_reason": "counting the keyword index in the background; the totals are exact now",
        }
    )
    return out


@router.get("/status", response_model=InsightsStatus)
def insights_status(db: Session = Depends(get_db)) -> dict:
    """Indexing progress + corpus keyword/entity totals.

    POLLED every 6 s by the Insights "N to index" ticker, so a poll never waits on a scan. The totals (articles, keywords,
    entities) are exact at ``as_of``; the three figures that need a full pass over the mention index (``indexed_articles``,
    ``remaining``, ``mentions``) are computed once in the BACKGROUND, under a statement deadline, and carried for ten times their
    measured duration (``index_counts_computed_at`` says when, ``index_counts_recount_after_s`` for how long). Until the first
    pass lands they are ``null`` with ``index_counts_state: "computing"``; a pass that cannot finish is ``"failed"`` with its
    kind, deadline and retry window. The values are the same exact counts the route always returned (:func:`q.status`), never an
    estimate and never a score."""
    return served_cache.cached(_STATUS_KEY, _compute_status, db, ttl_s=_STATUS_TTL_S, cold_payload=_status_pending)


@router.post("/reindex")
def insights_reindex(limit: int = Query(300, ge=1, le=5000), db: Session = Depends(get_db)) -> dict:
    """Index up to ``limit`` not-yet-indexed articles (call repeatedly to finish).

    Superseded by the server's backlog job (``POST /api/insights/backlog``). While that job runs, this answers with nothing indexed
    and ``busy``, instead of draining the same rows beside it for one batch (Lane E follow-up (e))."""
    from src.analytics.extract import get_extractor
    from src.analytics.store import backfill_corpus
    from src.jobs.insights_backlog import _JOB as _BACKLOG_JOB
    from src.jobs.insights_backlog import KIND as _BACKLOG_KIND
    from src.scheduler.maintenance import note_page_drain

    if _BACKLOG_JOB.status().get("running"):
        return {"indexed": 0, "newly_indexed": 0, "no_terms": 0, "failed": 0, "remaining": None, "never_attempted": None,
                "busy": _BACKLOG_KIND, "reason": "the Insights backlog job is indexing these articles now"}

    # The idle-maintenance backlog slice stands back while this page drains the same rows: stamped at the start AND the end of
    # the batch, so a batch longer than the slice's quiet window is never taken for a page that has gone.
    note_page_drain()
    try:
        return backfill_corpus(db, extractor=get_extractor("baseline"), limit=limit)
    finally:
        note_page_drain()


@router.post("/backlog")
def insights_backlog_start() -> dict:
    """Start draining the never-attempted indexing backlog on the server (src/jobs/insights_backlog.py, R600's second PR): the
    drain the Insights page used to run as a loop in the tab, so it now goes on with the browser closed and shows in the task
    manager. Idempotent: ``started`` False with a ``reason`` when it runs already, other work owns the rows, or a stuck backlog
    stopped the restarts."""
    from src.jobs.insights_backlog import start

    return start()


@router.get("/mention-places")
def insights_mention_places(offer: bool = False, db: Session = Depends(get_db)) -> dict:
    """Whether keyword mentions lack their source's country (an import or a re-index of a version before 0.7.0 left it out, or the
    source was given it later, so the per-country figures leave those articles out), and the state of the job that fills it in. A
    bounded read; starts nothing. ``checking``: not known yet, ask again. ``offer=true`` also says (``offer``) whether the fill could
    start now, for the pages that offer it once and must not beside an unfinished import."""
    from src.analytics.mention_places import status

    return status(db.connection(), offer=offer)


@router.post("/mention-places")
def insights_mention_places_start() -> dict:
    """Fill the missing countries and cities from the sources already stored, in the background: no article is changed or analysed
    again, and nothing goes online. Stopped from the task manager, it goes on from there at the next press. ``started`` False with
    a ``reason`` when it runs already, or an import, its analysis, a re-index or another writer job is using the library."""
    from src.analytics.mention_places import start

    return start()


@router.post("/prune-keywords")
def insights_prune_keywords(db: Session = Depends(get_db)) -> dict:
    """Garbage-collect keywords that no view references (zero mentions) — the cleanup
    that shrinks an inflated keyword count after a markup re-index drain. Pure GC, not a
    cap: a keyword with any mention is never touched; curated terms are kept.

    P1.12: the pass runs under a soft deadline (OO_PRUNE_BUDGET_S, default 30 s) so this
    synchronous request can never hang the worker on a multi-million-keyword corpus; a
    partial pass says so honestly (``complete: false`` + the persisted resume cursor) and
    the sweep continues on the next call or the automatic background cleanup."""
    from src.analytics.store import prune_orphan_keywords

    return prune_orphan_keywords(db)


@router.post("/reconcile-keyword-language")
def insights_reconcile_keyword_language(db: Session = Depends(get_db)) -> dict:
    """Re-language keywords to their signature-majority article language (P4.2) — the fix
    for the first-write-wins ``Keyword.language`` that ingest never reconciles. Background
    pass (off the request path conceptually; bounded covering scans, no per-row article
    join). Counts only, no score; a tag only changes on a clear majority."""
    from src.analytics.store import reconcile_keyword_language

    return reconcile_keyword_language(db)


@router.post("/reconcile-article-language")
def insights_reconcile_article_language(
    limit: int = Query(300, ge=1, le=2000),
    after_id: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    """Backfill the DEDUCED language of UNKNOWN articles (maintainer ask 2026-07-02) — an
    article with NEITHER an asserted ``language`` nor a ``detected_language``. Two tiers,
    most-reliable first: the offline TEXT detector, then (fallback) the DOMINANT language
    among the article's own indexed KEYWORDS (gated on a real majority). The result is
    stored ONLY in ``detected_language`` (the deduced channel) — the asserted ``language``
    is never overwritten. Bounded + resumable (call repeatedly with ``after_id=last_id``
    until ``done``). Counts only, no score."""
    from src.analytics.store import reconcile_article_language

    return reconcile_article_language(db, limit=limit, after_id=after_id)


@router.post("/reindex-all")
def insights_reindex_all(
    limit: int = Query(300, ge=1, le=2000),
    after_id: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    """FORCE-re-index a batch of ALL articles (not just un-indexed ones) — the
    maintenance drain for stale keyword/metadata an OLD extraction engine produced
    (e.g. pre-2026-06-20 .eml bodies that leaked bare CSS keywords). Heavy; call
    repeatedly with ``after_id=last_id`` until ``done``."""
    from src.analytics.extract import get_extractor
    from src.analytics.store import reindex_all_batch

    return reindex_all_batch(db, extractor=get_extractor("baseline"), limit=limit, after_id=after_id)


@router.get("/library-change")
def insights_library_change(fresh: bool = Query(False)) -> dict:
    """Row 553 (R880 point 4 as ruled): whether the text-analysis libraries on this computer changed since part of the corpus was
    analysed, how many articles carry the earlier analysis (or ``articles: null`` when that could not be read), which libraries and
    which counts they feed. READS ONLY and starts nothing: the re-analysis is the user's click on ``/reindex-job``. Cached ten
    minutes (``engine_change._TTL_S``); ``available: false`` when it could not be read."""
    from src.analytics.engine_change import live_library_change

    return live_library_change(fresh=fresh)


@router.post("/reindex-job")
def insights_reindex_job(
    scope: str = Query("full"),
    prune_after: bool = Query(False),
    restart: bool = Query(False),
) -> dict:
    """Start the whole-corpus re-index as a BACKGROUND JOB (Phase 1.1) — it survives a
    tab close and RESUMES from a persisted cursor (no more "keep the tab open / restart
    from 0"). Pausable from the task manager (kind="reindex", a DB-writer). ``scope``
    (Phase 1.2): "full" recomputes keywords + when/where/who + sentiment; "keywords"
    does the keyword pass only (≈⅔ less work for a keyword cleanup). When ``prune_after``
    is set, the orphan-keyword GC chains on a complete pass (the one-click "clean up
    keywords" flow). 400 on a bad scope; 409 if a re-index is already running.

    A PAUSED RUN IS CONTINUED, NOT RESTARTED. This endpoint is what the Settings button
    calls, and it used to start from article 0 whatever was on disk -- a day of work
    discarded without a word (field report 2026-08-12). ``restart=true`` is the explicit
    way to begin again; without it, a paused run with different settings is refused (409)
    rather than thrown away."""
    if scope not in ("full", "keywords"):
        raise HTTPException(status_code=400, detail="scope must be 'full' or 'keywords'")
    from src.analytics.reindex_job import get_reindex_manager

    try:
        return get_reindex_manager().start(
            scope=scope, prune_after=prune_after, restart=restart
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc


@router.get("/reindex-job/status")
def insights_reindex_job_status() -> dict:
    """Live state of the (single) background re-index job — for the UI + /api/jobs."""
    from src.analytics.reindex_job import get_reindex_manager

    return get_reindex_manager().status()


@router.post("/reindex-job/{action}")
def insights_reindex_job_action(action: str) -> dict:
    """Pause / resume / cancel the running background re-index."""
    from src.analytics.reindex_job import get_reindex_manager

    mgr = get_reindex_manager()
    if action == "pause":
        mgr.pause()
        return mgr.status()
    if action == "resume":
        try:
            return mgr.resume()
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=http_detail(exc)) from exc
    if action == "cancel":
        mgr.cancel()
        return mgr.status()
    raise HTTPException(status_code=400, detail=f"unknown action {action!r}")


@router.post("/keyword-fold-job")
def insights_keyword_fold_job() -> dict:
    """Start the keyword FOLD job (Q416 = a), or continue a paused one.

    Re-keys keywords written before lemmatisation exactly as a re-index would (``studies``
    joins ``study``), without reading article text, then sets each keyword's language to
    the majority of its mentions' (Q413/Q414). A background DB-writer job (kind
    "keyword-fold"), pausable and resumable from the task manager. 409 with a CODE when it
    is already running or lemmatisation is off in this install; never exception text."""
    from src.analytics.keyword_fold import FoldRefused, get_fold_manager, refusal_code

    mgr = get_fold_manager()
    try:
        return mgr.start()
    except FoldRefused:
        raise HTTPException(status_code=409, detail={"code": refusal_code(mgr)}) from None


@router.get("/keyword-fold-job/status")
def insights_keyword_fold_job_status() -> dict:
    """Live state of the (single) keyword fold job — for the UI + /api/jobs."""
    from src.analytics.keyword_fold import get_fold_manager

    return get_fold_manager().status()


@router.get("/keyword-fold-job/report")
def insights_keyword_fold_job_report() -> dict:
    """The report the last COMPLETED fold wrote (the gate's artifact); 404 before one."""
    from src.analytics.keyword_fold import last_report

    report = last_report()
    if report is None:
        raise HTTPException(status_code=404, detail={"code": "no-report"})
    return report


@router.post("/keyword-fold-job/{action}")
def insights_keyword_fold_job_action(action: str) -> dict:
    """Pause / resume / cancel the keyword fold job."""
    from src.analytics.keyword_fold import FoldRefused, get_fold_manager, refusal_code

    mgr = get_fold_manager()
    if action == "pause":
        mgr.pause()
        return mgr.status()
    if action == "resume":
        try:
            return mgr.resume()
        except FoldRefused:
            raise HTTPException(status_code=409, detail={"code": refusal_code(mgr)}) from None
    if action == "cancel":
        mgr.cancel()
        return mgr.status()
    raise HTTPException(status_code=400, detail={"code": "unknown-action"})


@router.get("/corpus-keywords")
def insights_corpus_keywords(
    query: str | None = None,
    source: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    language: str | None = None,
    tags: str | None = None,
    kind: str | None = Query(None),
    article_ids: str | None = Query(None, description="explicit article-id set (exact card corpus)"),
    expand: Annotated[
        bool,
        Query(
            description="cross-language: search the concept in every language its ring "
            "covers (Q501). false = only the words you typed."
        ),
    ] = True,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(
            description="Q503: cap the cross-language fan-out at 40 forms, most frequent "
            "first. false = search every form the concept has."
        ),
    ] = True,
    limit: int = Query(30, ge=1, le=100),
    cap: int = Query(1000, ge=1, le=5000),
    target_lang: str | None = Query(None, description="UI language for verified ring translations"),
    adv: AdvancedSearch = Depends(advanced_search_params),
    db: Session = Depends(get_db),
) -> dict:
    """Top keywords across the analysis corpus — either an EXPLICIT article-id set (a
    card / agenda event's exact selection) or the article SEARCH (the omnibar path).

    Bounded to ``cap`` articles; the bound is DISCLOSED (``total_matched``/``capped``)
    — it scopes the analysis, never a hidden cut. No score; counts only, honest caveat.
    ``target_lang`` annotates each row with its verified cross-language translation.
    """
    # Cache by the resolved-corpus identity so re-opening a keyword / switching back to
    # this subtab is instant instead of re-paying the search + aggregation (field test
    # 2026-06-24: the analysis window's "Loading…"). Resolve INSIDE the compute so a hit
    # skips the search too. TTL-disclosed (cached/computed_at), like every cached endpoint.
    key = _ckey("corpus-keywords", **_akey(adv), **_xkey(expand, ui_lang, sense, literal_cap),
                ids=article_ids, q=query, src=source, sd=start_date,
                ed=end_date, lang=language, tags=tags, kind=kind, limit=limit, cap=cap, tl=target_lang)

    def _compute() -> dict:
        _capped: dict = {}  # R864, row 511
        _files: list = []  # R826 stage 4f part 3: the keywords are summed in every corpus file
        ids, total = _resolve_corpus(
            db, article_ids, capped=_capped, query=query, source=source, start_date=start_date,
            end_date=end_date, language=language, tags=tags, cap=cap,
            expand=expand, ui_lang=ui_lang, sense=sense,
            literal_cap=-1 if literal_cap else None, adv=adv, files_out=_files)
        resolved = len(ids)
        ids, not_yet = split_not_screened(db, ids)  # R830 group D: the figure leaves queued results out, says how many
        res = q.corpus_keywords(db, article_ids=ids, kind=_kind(kind), limit=limit, target_lang=_tlang(target_lang),
                                files=_files[0] if _files else None)
        corpus_files_flags(_files, _capped)
        res["total_matched"] = total
        res.update(total_flags(_capped))  # R864, row 511: "At least N" past the candidate cap
        _xl = _cross_language_block(
            db, article_ids=article_ids, query=query, expand=expand, ui_lang=ui_lang,
            sense=sense, literal_cap=-1 if literal_cap else None,
        )
        if _xl is not None:
            res["cross_language"] = _xl
        res["capped"] = total > resolved
        res["method"] = "Keyword counts across the matched articles, ordered by how many mention each term."
        res["caveat"] = (
            f"Counts only, never a score — scoped to the top {resolved} matched "
            "article(s) by relevance."
        )
        # The same sentence as a keyable FRAME + its data (M14), so the client renders it
        # in the reader's language; ``caveat`` stays the English fallback.
        res["caveat_i18n"] = (
            "Counts only, never a score — scoped to the top {n} matched article(s) by relevance."
        )
        # The top ``resolved`` by relevance, of which ``not_counted_yet`` are still queued and left out
        # of the counts (said on its own line), so the number names the set the reader sees.
        res["caveat_vars"] = {"n": resolved}
        # S3 (keyword -> super-group navigation): ONE batched reverse lookup for the
        # whole page of terms — the reverse index is cached per process, so this is
        # in-memory lookups, never an N+1 query per row. Plural membership renders as
        # every hit (never picked down to one).
        from src.analytics.supergroup_index import supergroups_for_keywords

        terms = res.get("terms", [])
        sg_by_term = supergroups_for_keywords(
            db, [(t["normalized"], t.get("language")) for t in terms]
        )
        for t in terms:
            hits = sg_by_term.get(t["normalized"], [])
            if hits:
                t["supergroups"] = hits
        res["not_counted_yet"] = not_yet
        return with_not_analysed(res, db, ids)  # R832: of the counted ids, those the re-index has not finished

    return _deadlined(db, key, _compute, segments_in_key=True)  # R826 stage 4f part 3: read over every file


@router.get("/corpus-www")
def insights_corpus_www(
    query: str | None = None,
    source: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    language: str | None = None,
    tags: str | None = None,
    article_ids: str | None = Query(None, description="explicit article-id set (exact card corpus)"),
    expand: Annotated[
        bool,
        Query(
            description="cross-language: search the concept in every language its ring "
            "covers (Q501). false = only the words you typed."
        ),
    ] = True,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(
            description="Q503: cap the cross-language fan-out at 40 forms, most frequent "
            "first. false = search every form the concept has."
        ),
    ] = True,
    limit: int = Query(40, ge=1, le=200),
    cap: int = Query(1000, ge=1, le=5000),
    adv: AdvancedSearch = Depends(advanced_search_params),
    db: Session = Depends(get_db),
) -> dict:
    """Who (people/orgs) + Where (places) + When (mentioned years) DEDUCED across the
    analysis corpus (an explicit article-id set or the search) — the analysis window's
    When/Where/Who facet surface. Each facet value is clickable (the drill endpoint
    below narrows the corpus). Deduced from text, never confirmed; no score. Bounded to
    ``cap`` (disclosed)."""
    key = _ckey("corpus-www", **_akey(adv), **_xkey(expand, ui_lang, sense, literal_cap),
                ids=article_ids, q=query, src=source, sd=start_date,
                ed=end_date, lang=language, tags=tags, limit=limit, cap=cap)

    def _compute() -> dict:
        _capped: dict = {}  # R864, row 511
        _files: list = []  # R826 stage 4f part 3: people, places and years are counted in every corpus file
        ids, total = _resolve_corpus(
            db, article_ids, capped=_capped, query=query, source=source, start_date=start_date,
            end_date=end_date, language=language, tags=tags, cap=cap,
            expand=expand, ui_lang=ui_lang, sense=sense,
            literal_cap=-1 if literal_cap else None, adv=adv, files_out=_files)
        resolved = len(ids)
        ids, not_yet = split_not_screened(db, ids)  # R830 group D: the figure leaves queued results out, says how many
        _f = _files[0] if _files else None
        out: dict[str, Any] = {
            "who": q.corpus_who(db, article_ids=ids, limit=limit, files=_f),
            "where": q.corpus_where(db, article_ids=ids, limit=limit, files=_f),
            "when": q.corpus_when(db, article_ids=ids, limit=limit, files=_f),
        }
        corpus_files_flags(_files, _capped)  # after the reads: a file they could not read joins the flags below
        out |= {
            "n_articles": len(ids),
            "total_matched": total,
            **total_flags(_capped),  # R864, row 511: "At least N" past the candidate cap
            "capped": total > resolved,
            "not_counted_yet": not_yet,
            "caveat": "Deduced from article text, never confirmed; counts only.",
        }
        with_not_analysed(out, db, ids)  # R832: places, people and dates come from the re-index
        # S05-03: people and places on the entity spine (Q415, Q818, Q827) -- additive
        # keys only, and a failure here must never blank the facet it annotates.
        try:
            from src.entities.spine import annotate_www

            annotate_www(db, out, ui_lang)
        except Exception as exc:  # noqa: BLE001 - the facets stand without the spine
            log_failure(_LOG, "entity spine annotation failed", exc, level=logging.WARNING)
        return out

    return _deadlined(db, key, _compute, segments_in_key=True)  # R826 stage 4f part 3: read over every file


@router.get("/corpus-facet-articles")
def insights_corpus_facet_articles(
    facet: str = Query(..., description="entity | place | when | source | language"),
    value: str = Query(..., description="the facet value to drill into"),
    query: str | None = None,
    source: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    language: str | None = None,
    tags: str | None = None,
    article_ids: str | None = Query(None, description="explicit article-id set (exact card corpus)"),
    expand: Annotated[
        bool,
        Query(
            description="cross-language: search the concept in every language its ring "
            "covers (Q501). false = only the words you typed."
        ),
    ] = True,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(
            description="Q503: cap the cross-language fan-out at 40 forms, most frequent "
            "first. false = search every form the concept has."
        ),
    ] = True,
    cap: int = Query(1000, ge=1, le=5000),
    adv: AdvancedSearch = Depends(advanced_search_params),
    db: Session = Depends(get_db),
) -> dict:
    """The facet DRILL — the article ids WITHIN the current analysis corpus that carry a
    given facet value (an ``entity`` name, a ``place`` name, a ``when`` year, a ``source``
    ID, or a ``language`` code). This is what makes a facet co-equal with the text query: a
    facet value narrows the corpus, and the caller spawns a refined analysis window over the
    returned ids. ``source``/``language`` power the Articles-tab corpus filter (2026-07-20
    ruling, item 3): for an id-seeded corpus (``article_ids`` set) this INTERSECTS — ids ∩
    facet — rather than clearing the seeded set, exactly the drill grammar entity/place/when
    already use. entity/place/when are deduced from text, never confirmed; source/language
    are stored article metadata (counts only, no score either way). ``source``'s value is
    ``Source.id`` (not name) — Source.name has no uniqueness constraint, so drilling by name
    can collide across two same-named sources; the chip UI supplies the id directly."""
    if facet not in ("entity", "place", "when", "source", "language"):
        raise HTTPException(status_code=400, detail="facet must be entity|place|when|source|language")
    _capped: dict = {}  # R864, row 511
    _files: list = []  # R826 stage 4f part 3: the drill reads each article in its own file
    ids, total = _resolve_corpus(
        db, article_ids, capped=_capped, query=query, source=source, start_date=start_date,
        end_date=end_date, language=language, tags=tags, cap=cap,
        expand=expand, ui_lang=ui_lang, sense=sense,
        literal_cap=-1 if literal_cap else None, adv=adv, files_out=_files)
    matched = q.corpus_facet_article_ids(db, article_ids=ids, facet=facet, value=value,
                                         files=_files[0] if _files else None)
    corpus_files_flags(_files, _capped)
    return {
        "facet": facet,
        "value": value,
        "article_ids": matched,
        "total": len(matched),
        "corpus_n": len(ids),
        "corpus_total": total,
        **total_flags(_capped),  # R864, row 511: "At least N" past the candidate cap
        "caveat": "Deduced from text, never confirmed — these articles mention the value.",
    }


@router.get("/corpus-source-language-facets")
def insights_corpus_source_language_facets(
    query: str | None = None,
    source: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    language: str | None = None,
    tags: str | None = None,
    article_ids: str | None = Query(None, description="explicit article-id set (exact card corpus)"),
    expand: Annotated[
        bool,
        Query(
            description="cross-language: search the concept in every language its ring "
            "covers (Q501). false = only the words you typed."
        ),
    ] = True,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(
            description="Q503: cap the cross-language fan-out at 40 forms, most frequent "
            "first. false = search every form the concept has."
        ),
    ] = True,
    cap: int = Query(1000, ge=1, le=5000),
    adv: AdvancedSearch = Depends(advanced_search_params),
    db: Session = Depends(get_db),
) -> dict:
    """Sources + languages PRESENT in the CURRENT corpus, with counts — the facet list
    the Articles-subtab filter controls populate (2026-07-20 ruling, item 3): what the
    corpus actually contains, not free text. Reuses ``_resolve_corpus`` so it honours
    whatever corpus is active (an exact id set OR the search + Advanced filters)."""
    _capped: dict = {}  # R864, row 511
    _files: list = []  # R826 stage 4f part 3: sources and languages are counted in every corpus file
    ids, total = _resolve_corpus(
        db, article_ids, capped=_capped, query=query, source=source, start_date=start_date,
        end_date=end_date, language=language, tags=tags, cap=cap,
        expand=expand, ui_lang=ui_lang, sense=sense,
        literal_cap=-1 if literal_cap else None, adv=adv, files_out=_files)
    # The filter options of the LIST, which shows every result, queued for screening or not (R830 group D).
    facets = q.corpus_source_language_facets(db, article_ids=ids, files=_files[0] if _files else None)
    corpus_files_flags(_files, _capped)
    return {
        "sources": facets["sources"],
        "languages": facets["languages"],
        "corpus_n": len(ids),
        "corpus_total": total,
        **total_flags(_capped),  # R864, row 511: "At least N" past the candidate cap
    }


_ALGEBRA_EXPANSIONS = ("intensity", "trend")


def _lens_scope_or_400(db: Session, channel: str | None, place: str | None) -> dict:
    from src.analytics.conjunction import lens_scope

    try:
        return lens_scope(db, channel=(channel or "").strip() or None, place_id=(place or "").strip() or None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc


def _intensity_with_titles(db: Session, intensity: dict) -> dict:
    """Title, source and date beside each densest article, so the panel can name what it lists."""
    from src.database.models import Article, Source

    ids = [r["article_id"] for r in intensity.get("articles", [])]
    if not ids:
        return intensity
    meta = {
        int(aid): (title, shown_source_name(src, dom), pub)
        for aid, title, src, dom, pub in db.query(Article.id, Article.title, Source.name, Source.domain, Article.published_at)
        .outerjoin(Source, Source.id == Article.source_id)
        .filter(Article.id.in_(ids))
        .all()
    }
    for r in intensity["articles"]:
        title, src, pub = meta.get(r["article_id"], (None, None, None))
        r["title"] = title
        r["source"] = src
        r["published_at"] = pub.isoformat() if pub else None
    return intensity


@router.get("/corpus-algebra")
def insights_corpus_algebra(
    terms: str = Query(..., description="comma-separated keywords for the N-keyword set algebra"),
    op: str = Query("intersection", description="intersection | union | difference"),
    cap: int = Query(4000, ge=1, le=20000),
    expand: str | None = Query(
        None, description="comma-separated extra views over the SAME set: intensity | trend"
    ),
    bucket: str = Query("week", description="trend bucket: day | week | month"),
    channel: str | None = Query(
        None, description="read one vertical only: a content-provenance class (web | wikipedia | law | …)"
    ),
    place: str | None = Query(None, description="read only the articles naming this Place (its id)"),
    db: Session = Depends(get_db),
) -> dict:
    """§1 Conjunction Lens: set algebra over N keywords — the combined article-id set that seeds
    the analysis window. ``intersection`` = articles mentioning ALL terms, ``union`` = ANY,
    ``difference`` = the first term minus the rest (``conjunction.ALGEBRA_OPS``). The set
    expression IS the transparent corpus label. 400 on an unknown op. Co-occurrence in your
    corpus, never causation; counts only, no score; the candidate scan bounded at ``cap``
    (disclosed).

    ``channel`` / ``place`` (S05-11 S3) read one VERTICAL (press and the web, Wikipedia, law …)
    or the articles naming one Place; every count, the terms' ``n`` included, is then within
    that scope, and the response's ``scope`` names it. 400 on an unknown channel or place.

    ``expand`` adds views over the SAME ``article_ids``: ``intensity`` (which articles pack the
    most of the N terms, with their titles) and ``trend`` (when the conjunction was discussed).
    OPT-IN: an expansion is extra database work, and a caller that does not ask does not pay.

    ``near`` (two terms or more) is the full-text query that finds the same words within
    ``fts.NEAR_DEFAULT`` words of each other, in the Search tab's own grammar: the keyword
    index says an article NAMES the terms, the text index can say they stand together."""
    from src.analytics.conjunction import (
        ALGEBRA_OPS,
        conditional_trend,
        corpus_algebra,
        near_match_expression,
        per_article_intensity,
    )
    from src.database.fts import NEAR_DEFAULT

    term_list = [t.strip() for t in terms.split(",") if t.strip()]
    wanted = [w.strip().lower() for w in (expand or "").split(",") if w.strip()]
    unknown = [w for w in wanted if w not in _ALGEBRA_EXPANSIONS]
    if unknown:
        # Refused BEFORE the work, and by name -- an unknown expansion silently ignored is a
        # caller believing it asked for a view it never got (the same failure the unknown-op
        # 400 below exists to prevent).
        raise HTTPException(
            status_code=400,
            detail=f"unknown expand: {unknown} (use {list(_ALGEBRA_EXPANSIONS)})",
        )
    if op not in ALGEBRA_OPS:
        raise HTTPException(status_code=400, detail=f"unknown op {op!r}; expected one of {ALGEBRA_OPS}")
    scope = _lens_scope_or_400(db, channel, place)
    result = corpus_algebra(db, term_list, op=op, cap=cap, scope=scope)
    ids = result["article_ids"]
    if "intensity" in wanted:
        result["intensity"] = _intensity_with_titles(db, per_article_intensity(db, ids, term_list))
    if "trend" in wanted:
        result["trend"] = conditional_trend(db, ids, bucket=bucket, undated=True)
    near = near_match_expression([t["term"] for t in result["terms"]], distance=NEAR_DEFAULT)
    result["near"] = {"query": near, "distance": NEAR_DEFAULT} if near else None
    return result


@router.get("/corpus-contrast")
def insights_corpus_contrast(
    terms: str = Query(..., description="side A: comma-separated keywords"),
    op: str = Query("intersection", description="side A: intersection | union | difference"),
    vs_terms: str = Query(..., description="side B: comma-separated keywords"),
    vs_op: str | None = Query(None, description="side B's operation (default: side A's)"),
    cap: int = Query(4000, ge=1, le=20000),
    channel: str | None = Query(None, description="both sides read this vertical only"),
    place: str | None = Query(None, description="both sides read the articles naming this Place"),
    db: Session = Depends(get_db),
) -> dict:
    """§1 vocabulary contrast between TWO keyword combinations the reader built (S05-11 S3).

    Side A is the combination on screen, side B one more the reader types; both are computed
    in the SAME scope. The contrast is each keyword's article spread on each side and the
    difference, with each side's n: which words travel with one combination and not the other.
    The reader names both sides, so no split is invented for them. The terms that define the
    two sets are left out (they top their own side by construction). Counts only, no score."""
    from src.analytics.conjunction import ALGEBRA_OPS, corpus_algebra, public_scope, set_contrast

    a_terms = [t.strip() for t in terms.split(",") if t.strip()]
    b_terms = [t.strip() for t in vs_terms.split(",") if t.strip()]
    b_op = vs_op or op
    for o in (op, b_op):
        if o not in ALGEBRA_OPS:
            raise HTTPException(status_code=400, detail=f"unknown op {o!r}; expected one of {ALGEBRA_OPS}")
    if not a_terms or not b_terms:
        raise HTTPException(status_code=400, detail="both sides need at least one keyword")
    scope = _lens_scope_or_400(db, channel, place)
    a = corpus_algebra(db, a_terms, op=op, cap=cap, scope=scope)
    b = corpus_algebra(db, b_terms, op=b_op, cap=cap, scope=scope)
    out = set_contrast(db, a["article_ids"], b["article_ids"], exclude=a_terms + b_terms)
    out["a"] = {k: a[k] for k in ("op", "terms", "n_combined", "result_bounded")}
    out["b"] = {k: b[k] for k in ("op", "terms", "n_combined", "result_bounded")}
    out["scope"] = public_scope(scope)
    return out


@router.get("/leads-view")
def insights_leads_view(
    sort: str = Query("default", description="default (as Home) | prominence"),
    min_n: int = Query(50, ge=0, le=1_000_000),
    min_sources: int = Query(5, ge=0, le=100_000),
    cluster: bool = Query(False, description="stack leads built from overlapping article sets"),
    db: Session = Depends(get_db),
) -> dict:
    """§2 Leads 2.0 surfacing (browser-gated UI): the SAME cached briefing leads Home shows, plus
    per-lead EVIDENCE CHIPS (n · distinct independent sources · freshest-evidence age), a disclosed
    order-explanation, and a major-lead threshold FACT. ``sort=default`` is byte-identical to Home's
    order; ``sort=prominence`` reorders by the disclosed ``order_key``. Reads the cached briefing
    (never recomputes on this thread). 400 on a bad sort; no score."""
    from src.briefing.leads import assemble_leads_view
    from src.briefing.service import get_briefing

    try:
        brief = get_briefing(db, background=True)
        view = assemble_leads_view(
            list(brief.get("cards") or []),
            now=datetime.now(UTC),
            sort=sort,
            floors={"min_n": min_n, "min_sources": min_sources},
            cluster=cluster,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    view["generated_at"] = brief.get("generated_at")
    return view


@router.get("/corpus-sentiment")
def insights_corpus_sentiment(
    query: str | None = None,
    source: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    language: str | None = None,
    tags: str | None = None,
    article_ids: str | None = Query(None, description="explicit article-id set (exact card corpus)"),
    expand: Annotated[
        bool,
        Query(
            description="cross-language: search the concept in every language its ring "
            "covers (Q501). false = only the words you typed."
        ),
    ] = True,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(
            description="Q503: cap the cross-language fan-out at 40 forms, most frequent "
            "first. false = search every form the concept has."
        ),
    ] = True,
    cap: int = Query(1000, ge=1, le=5000),
    adv: AdvancedSearch = Depends(advanced_search_params),
    db: Session = Depends(get_db),
) -> dict:
    """Tone distribution across the analysis corpus (an explicit article-id set or the
    search) — the Sentiment tab — from the STORED per-article VADER valence. VADER is
    English-lexicon based, so the response carries the English share + a caveat that
    non-English scores are unreliable. Counts only; tone is a measured word-valence,
    never a verdict. Bounded to ``cap`` (disclosed)."""
    key = _ckey("corpus-sentiment", **_akey(adv), **_xkey(expand, ui_lang, sense, literal_cap),
                ids=article_ids, q=query, src=source, sd=start_date,
                ed=end_date, lang=language, tags=tags, cap=cap)

    def _compute() -> dict:
        _capped: dict = {}  # R864, row 511
        _files: list = []  # R826 stage 4f part 3: the tone is read in every corpus file
        ids, total = _resolve_corpus(
            db, article_ids, capped=_capped, query=query, source=source, start_date=start_date,
            end_date=end_date, language=language, tags=tags, cap=cap,
            expand=expand, ui_lang=ui_lang, sense=sense,
            literal_cap=-1 if literal_cap else None, adv=adv, files_out=_files)
        resolved = len(ids)
        ids, not_yet = split_not_screened(db, ids)  # R830 group D: the figure leaves queued results out, says how many
        res = q.corpus_sentiment(db, article_ids=ids, files=_files[0] if _files else None)
        corpus_files_flags(_files, _capped)
        with_not_analysed(res, db, ids)  # R832: the sentiment is written by the re-index
        res["total_matched"] = total
        res.update(total_flags(_capped))  # R864, row 511: "At least N" past the candidate cap
        _xl = _cross_language_block(
            db, article_ids=article_ids, query=query, expand=expand, ui_lang=ui_lang,
            sense=sense, literal_cap=-1 if literal_cap else None,
        )
        if _xl is not None:
            res["cross_language"] = _xl
        res["capped"] = total > resolved
        res["not_counted_yet"] = not_yet
        return res

    return _deadlined(db, key, _compute, segments_in_key=True)  # R826 stage 4f part 3: read over every file


@router.get("/corpus-sources")
def insights_corpus_sources(
    query: str | None = None,
    source: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    language: str | None = None,
    tags: str | None = None,
    article_ids: str | None = Query(None, description="explicit article-id set (exact card corpus)"),
    expand: Annotated[
        bool,
        Query(
            description="cross-language: search the concept in every language its ring "
            "covers (Q501). false = only the words you typed."
        ),
    ] = True,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(
            description="Q503: cap the cross-language fan-out at 40 forms, most frequent "
            "first. false = search every form the concept has."
        ),
    ] = True,
    limit: int = Query(40, ge=1, le=200),
    cap: int = Query(1000, ge=1, le=5000),
    adv: AdvancedSearch = Depends(advanced_search_params),
    db: Session = Depends(get_db),
) -> dict:
    """How each SOURCE covers the analysis corpus (an explicit article-id set or the
    search) — the source view: per-source volume, mean tone, publication span. Counts +
    dates exact; mean tone inherits the VADER English caveat. No ranking, no verdict —
    coverage, not credibility. Bounded to ``cap`` (disclosed)."""
    key = _ckey("corpus-sources", **_akey(adv), **_xkey(expand, ui_lang, sense, literal_cap),
                ids=article_ids, q=query, src=source, sd=start_date,
                ed=end_date, lang=language, tags=tags, limit=limit, cap=cap)

    def _compute() -> dict:
        _capped: dict = {}  # R864, row 511
        _files: list = []  # R826 stage 4f part 3: sources are counted in every corpus file
        ids, total = _resolve_corpus(
            db, article_ids, capped=_capped, query=query, source=source, start_date=start_date,
            end_date=end_date, language=language, tags=tags, cap=cap,
            expand=expand, ui_lang=ui_lang, sense=sense,
            literal_cap=-1 if literal_cap else None, adv=adv, files_out=_files)
        resolved = len(ids)
        ids, not_yet = split_not_screened(db, ids)  # R830 group D: the figure leaves queued results out, says how many
        res = q.corpus_sources(db, article_ids=ids, limit=limit, files=_files[0] if _files else None)
        corpus_files_flags(_files, _capped)
        with_not_analysed(res, db, ids)  # R832: the per-source tone averages Article.sentiment_score, which the re-index writes
        res["n_articles"] = len(ids)
        _xl = _cross_language_block(
            db, article_ids=article_ids, query=query, expand=expand, ui_lang=ui_lang,
            sense=sense, literal_cap=-1 if literal_cap else None,
        )
        if _xl is not None:
            res["cross_language"] = _xl
        res["total_matched"] = total
        res.update(total_flags(_capped))  # R864, row 511: "At least N" past the candidate cap
        res["capped"] = total > resolved
        res["not_counted_yet"] = not_yet
        return res

    return _deadlined(db, key, _compute, segments_in_key=True)  # R826 stage 4f part 3: read over every file


@router.get("/corpus-coordination")
def insights_corpus_coordination(
    query: str | None = None,
    source: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    language: str | None = None,
    tags: str | None = None,
    article_ids: str | None = Query(None, description="explicit article-id set (exact card corpus)"),
    expand: Annotated[
        bool,
        Query(
            description="cross-language: search the concept in every language its ring "
            "covers (Q501). false = only the words you typed."
        ),
    ] = True,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(
            description="Q503: cap the cross-language fan-out at 40 forms, most frequent "
            "first. false = search every form the concept has."
        ),
    ] = True,
    cap: int = Query(400, ge=1, le=2000),
    adv: AdvancedSearch = Depends(advanced_search_params),
    db: Session = Depends(get_db),
) -> dict:
    """Near-duplicate / coordination clusters within the analysis corpus (an explicit
    article-id set or the search) -- the ambient "N near-identical copies across M sources
    = one voice" surface that lets the user BRANCH a cluster into a new corpus. Structural
    near-duplication only (MinHash+LSH, estimated); independence = distinct sources;
    counts only, NO score. Bounded to ``cap`` (disclosed) because clustering reads full
    article text."""
    key = _ckey("corpus-coordination", **_akey(adv), **_xkey(expand, ui_lang, sense, literal_cap),
                ids=article_ids, q=query, src=source, sd=start_date,
                ed=end_date, lang=language, tags=tags, cap=cap)

    def _compute() -> dict:
        _capped: dict = {}  # R864, row 511
        _files: list = []  # R826 stage 4f part 3b: each article's text is read in its own corpus file
        ids, total = _resolve_corpus(
            db, article_ids, capped=_capped, query=query, source=source, start_date=start_date,
            end_date=end_date, language=language, tags=tags, cap=cap,
            expand=expand, ui_lang=ui_lang, sense=sense,
            literal_cap=-1 if literal_cap else None, adv=adv, files_out=_files)
        resolved = len(ids)
        ids, not_yet = split_not_screened(db, ids)  # R830 group D: the figure leaves queued results out, says how many
        res = q.corpus_coordination(db, article_ids=ids, files=_files[0] if _files else None)
        corpus_files_flags(_files, _capped)
        res["total_matched"] = total
        res.update(total_flags(_capped))  # R864, row 511: "At least N" past the candidate cap
        _xl = _cross_language_block(
            db, article_ids=article_ids, query=query, expand=expand, ui_lang=ui_lang,
            sense=sense, literal_cap=-1 if literal_cap else None,
        )
        if _xl is not None:
            res["cross_language"] = _xl
        res["capped"] = total > resolved
        res["not_counted_yet"] = not_yet
        return res

    return _deadlined(db, key, _compute, segments_in_key=True)  # R826 stage 4f part 3b: read over every file


def _annotate_windows(payload, tl: str | None, db: Session | None = None, country: str | None = None):
    """Add the verified ring translations to a /trending-windows payload (S3.3).

    Works on a DEEP COPY: ``_cached`` returns ``{**hit, ...}``, a TOP-level copy
    only, so the nested term dicts are the very objects the cache will serve to
    the next caller -- annotating them in place would stamp one reader's language
    onto everybody's. No copy at all when there is nothing to annotate, so the
    no-target_lang path stays byte-identical to before.

    The rows carry what the annotation needs by construction: a ring row has its
    ``ring_id`` and a solo row its own ``language``, which is why this can run
    after the cache without the ``stored_lang`` fallback the in-query call uses.
    """
    if not tl or not isinstance(payload, dict):
        return payload
    windows = payload.get("windows")
    if not isinstance(windows, list):
        return payload
    from datetime import date as _date
    from datetime import timedelta as _td

    from src.analytics.queries import _annotate_translations, annotate_label_languages

    out = copy.deepcopy(payload)
    # The window each row was counted over ends after today (the endpoint passes no
    # `end`), so the label's per-language counts are read over that same window (M11, M12).
    w_end = _date.today() + _td(days=1)
    for w in out.get("windows") or []:
        terms = w.get("terms") if isinstance(w, dict) else None
        if isinstance(terms, list):
            _annotate_translations(terms, tl)
            wdays = w.get("window_days")
            if db is not None and isinstance(wdays, int) and wdays > 0:
                annotate_label_languages(
                    db, terms, tl, start=w_end - _td(days=wdays), end=w_end, days=wdays,
                    country=country,
                )
    return out


def _tlang(target_lang: str | None) -> str | None:
    """Sanitise the target-language code for verified-translation annotation.

    Type-safe: some tests call the endpoint FUNCTIONS directly (e.g.
    ``list_supergroups(db=s)``), so an unset ``target_lang`` arrives as its FastAPI
    ``Query(None)`` default OBJECT, not ``None`` — treat any non-str as no-filter."""
    if not isinstance(target_lang, str):
        return None
    c = target_lang.strip().lower()
    return c if (2 <= len(c) <= 3 and c.isalpha()) else None


@router.get("/latest")
def insights_latest(
    limit: int = Query(20, ge=1, le=100),
    window_days: int = Query(30, ge=1, le=3650),
    min_words: int = Query(0, ge=0, description="Substance gate: minimum article word count"),
    min_sources: int = Query(
        0, ge=0, description="Substance gate: minimum in-article cited (external) sources"
    ),
    content_type: str | None = Query(None, description="Facet: source channel/content type"),
    tag: str | None = Query(None, description="Facet: a source tag"),
    collapse: bool = Query(True, description="Collapse near-identical wire reprints"),
    facets: bool = Query(True, description="Include the available content-type/tag options"),
    db: Session = Depends(get_db),
) -> dict:
    """Home "Latest in your corpus": newest articles (by un-spoofable collection time)
    that pass TWO transparent substance gates (min words AND min cited sources), with
    near-identical wire reprints collapsed. A recency LENS + filters, never a score or
    a reweighting; each row shows its real word_count + cited-source count."""
    from src.analytics.latest import latest_articles

    key = _ckey(
        "latest", limit=limit, window_days=window_days, min_words=min_words,
        min_sources=min_sources, content_type=content_type or "", tag=tag or "",
        collapse=collapse, facets=facets,
    )
    return _deadlined(
        db,
        key,
        lambda: latest_articles(
            db, limit=limit, window_days=window_days, min_words=min_words,
            min_sources=min_sources, content_type=content_type, tag=tag,
            collapse=collapse, facets=facets,
        ),
    )


@router.get("/top")
@_window_noted
def insights_top(
    days: int | None = Query(None, ge=1, le=3650),
    country: str | None = None,
    kind: str | None = Query(None),
    limit: int = Query(20, ge=1, le=200),
    group: bool = Query(True, description="Merge surface variants into entity families"),
    target_lang: str | None = Query(
        None, description="UI language: annotate each row with its verified ring translation into this language"
    ),
    db: Session = Depends(get_db),
) -> dict:
    """Most-mentioned keywords (optionally windowed / per-country / per-kind).

    ``target_lang`` makes the rows language-aware: a foreign keyword whose concept is
    in a cross-language ring gains its verified translation into that language."""
    country = country_param(country)  # both forms in (S05-02 S2); never a guess
    tl = _tlang(target_lang)
    key = top_key(days=days, country=country, kind=kind, limit=limit, group=group, tl=tl)

    def _compute() -> dict:
        out = rm.top_terms(
            db, days=days, country=country, kind=_kind(kind), limit=limit, group=group,
            target_lang=tl,
        )
        # Honesty envelope over the counts (Slice 2). The corpus-wide path reads the
        # maintained counters -> disclose their freshness; the windowed/per-country path
        # is a live GROUP BY computed now -> exact. ADDITIVE: a new `counts` key only.
        if days or country:
            from src.analytics.envelope import Envelope, now_iso

            out["counts"] = Envelope.exact(
                out.get("count", 0),
                as_of=now_iso(),
                method="live mention aggregation over the window",
                n=out.get("count", 0),
            ).to_dict()
        else:
            _with_counter_basis(db, out)
        return out

    return _deadlined(db, key, _compute)


def _with_counter_basis(db: Session, out: dict) -> dict:
    """Attach the maintained counters' envelope as ``counts``: the corpus-wide /top reads them, so the reader is told
    whether they are exact or estimated. The warm-up uses it too (row 422 P6): a warmed /top is the same answer, and
    without it the first read after a warm carried no basis at all."""
    from src.analytics.store import counter_envelope

    out["counts"] = counter_envelope(db).to_dict()
    return out


def _warm_top_with_counter_basis(db: Session) -> dict:
    """The warm-up's /top: the same answer the endpoint computes, envelope included. An envelope that cannot be read
    leaves the warmed value without one, as every warmed /top was before row 422 P6 (the endpoint's own miss path still
    attaches it)."""
    out = rm.top_terms(db, days=None, country=None, kind=None, limit=20, group=True)
    try:
        return _with_counter_basis(db, out)
    except Exception as exc:  # noqa: BLE001 - a warm never fails on its disclosure
        log_failure(_LOG, "warm /top: counter envelope not read", exc, level=logging.INFO)
        return out


@router.get("/trending")
@_window_noted
def insights_trending(
    window_days: int = Query(7, ge=1, le=365),
    baseline_days: int = Query(30, ge=1, le=3650),
    country: str | None = None,
    kind: str | None = None,
    limit: int = Query(20, ge=1, le=200),
    target_lang: str | None = Query(None, description="UI language for verified ring translations"),
    db: Session = Depends(get_db),
) -> dict:
    """Rising keywords by a transparent recent-vs-prior ratio."""
    country = country_param(country)  # both forms in (S05-02 S2); never a guess
    tl = _tlang(target_lang)
    key = _ckey("trending", window_days=window_days, baseline_days=baseline_days,
                country=country, kind=kind, limit=limit, tl=tl)
    return _deadlined(db, key, lambda: rm.trending(
        db,
        window_days=window_days,
        baseline_days=baseline_days,
        country=country,
        kind=_kind(kind),
        limit=limit,
        target_lang=tl,
    ))


def _trending_live_budget_s() -> float | None:
    """How long one /trending-windows request may spend on the LIVE scan (``OO_TRENDING_LIVE_BUDGET_S``, default
    20 s; 0 turns the bound off). It only matters while no rollup serves: summing the rollup is a few rows. The
    hard statement deadline (60 s) stays beneath it; this one exists so that deadline is not the normal outcome
    (2026-10-16: 533 requests, 362 of them 503 at 60 s, on an install whose rollup build had been stopped)."""
    try:
        value = float(_os.environ.get("OO_TRENDING_LIVE_BUDGET_S", "20"))
    except (TypeError, ValueError):
        value = 20.0
    from src.analytics import window_note

    if window_note.read_mode() == "window":
        # Row 546: inside the window the whole read has 5 s; the budget cannot be longer than the read it bounds.
        return min(value, window_note.WINDOW_READ_DEADLINE_S) if value > 0 else window_note.WINDOW_READ_DEADLINE_S
    return value if value > 0 else None


@router.get("/trending-windows")
@_window_noted
def insights_trending_windows(
    country: str | None = None,
    kind: str | None = None,
    limit: int = Query(10, ge=1, le=50),
    series_top: int = Query(
        0,
        ge=0,
        le=10,
        description="Attach a daily mention-count series to the first N terms of "
        "each window (0 = none; reuses the /trend day series, counts only).",
    ),
    target_lang: str | None = Query(None, description="UI language for verified ring translations"),
    db: Session = Depends(get_db),
) -> dict:
    """Rising keywords across THREE preset windows side by side — past 24h · past
    week · past month — for the Insights "Trends" redesign (maintainer-ruled
    2026-06-16). Each window is the transparent recent-vs-prior ratio (no score);
    short windows are sparse, so n + the early-corpus caveat travel with the data.

    ADDITIVE: ``series_top > 0`` attaches a per-term daily ``series`` (reusing the
    /trend day buckets) to the top terms so the frontend can draw an ooChart each;
    ``series_top=0`` (default) is byte-identical to the prior response."""
    country = country_param(country)  # both forms in (S05-02 S2); never a guess
    tl = _tlang(target_lang)
    # S3.3: cache the AGGREGATION (language-neutral), annotate the translation
    # onto a copy afterwards. The annotation is a pure in-memory pass over the
    # rows against the Wikidata ring index -- no DB -- so moving it out of the
    # cached compute costs nothing and lets ONE entry serve every UI language.
    key = trending_windows_key(country=country, kind=kind, limit=limit, series_top=series_top)
    budget = _trending_live_budget_s()
    # Row 459 (R853): a card with a sparkline says how many of its articles are drawn at their collection date (a
    # no-op without series_top, since only a card that carries a series is counted).
    out = _deadlined(db, key, lambda: q.annotate_trending_undated(db, rm.trending_windows(
        db, country=country, kind=_kind(kind), limit=limit, series_top=series_top,
        target_lang=None, live_budget_s=budget,
    ), country=country), degraded_replay=True)
    return _annotate_windows(out, tl, db, country)


def _xkey(expand: bool, ui_lang: str | None, sense, literal_cap: bool) -> dict:
    """The four cross-language controls, as cache-key components.

    EVERY cached concept-aware endpoint must fold these in. A key that omits them serves
    a reader who just turned expansion OFF the expanded answer they were trying to get
    away from — a cache keyed on the wrong thing, which reads as the toggle being broken
    rather than as a caching bug. One helper so a new control cannot be added to the
    signature and forgotten in the key.
    """
    return {
        "x": 1 if expand else 0,
        "xl": (ui_lang or "").strip().casefold(),
        "xs": ",".join(sorted(str(s) for s in (sense or []))),
        "xc": 1 if literal_cap else 0,
    }


def _concept_for(db, term, *, expand, ui_lang, sense, literal_cap):
    """The ONE :class:`ConceptKeywords` a keyword-keyed request resolves with (Q501).

    Resolved once per request and handed to whichever aggregate the endpoint runs, so a
    tab's numbers and its ``concept`` block come from one resolution. ``None`` for a term
    the reader narrowed with ``expand=false`` — the aggregate then takes its literal path
    and is byte-identical to the pre-ring behaviour.
    """
    if not term or not expand:
        return None
    try:
        return q.resolve_concept_keywords(
            db, term, ui_lang=ui_lang, sense=sense, expand=True,
            cap=-1 if literal_cap else None,
        )
    except Exception:  # noqa: BLE001 - an unreadable ring file must never break an aggregate
        return None


@router.get("/concept-forms")
def insights_concept_forms(
    term: str,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(description="Q503: measure only the 40 forms the search actually used"),
    ] = True,
    db: Session = Depends(get_db),
) -> dict:
    """Q509 — how many articles each FORM of the concept matches, plus the single total.

    *"climate 120 · climat 45 · Klima 30 · …"* — the ruling's own example, and its NOTE
    adds the single total beside it. This is that, and three things about it are the
    whole point.

    **THE COUNTS SHARE THE ARTICLES LIST'S DENOMINATOR.** Each form is counted with the
    same ``search_total`` the list's own total comes from, over the same quarantine gate,
    so a reader adding a form's figure to the total is comparing like with like. The
    cheaper route — summing ``keyword_mentions`` per form — would have been one indexed
    query instead of N, and it counts a DIFFERENT thing (extracted terms, not full-text
    matches), so it would have put two same-sounding quantities on one line.

    **THE PER-FORM FIGURES OVERLAP AND THE TOTAL DOES NOT.** An article carrying both
    ``climate`` and ``climat`` is counted under each form and ONCE in ``total``, so the
    forms do not add up to it. Said in the payload, not left to the reader.

    **IT IS LAZY AND BOUNDED.** N counts per call, so it is never on the search path: a
    surface asks for it when a reader opens the chip. With the cap on it measures exactly
    the forms the search used; with the cap off it measures every form, and either way
    ``measured_forms`` and ``total_forms`` are both stated so the list can never be read
    as the whole concept when it is not.
    """
    from src.database.fts import search_total

    ck = q.resolve_concept_keywords(
        db, term, ui_lang=ui_lang, sense=sense, expand=True,
        cap=-1 if literal_cap else None,
    )
    concept = ck.concept
    # The ring's own language for each form (a Wikidata statement), not the stored
    # Keyword.language (first-write-wins) -- the same choice concept_block documents.
    lang_of: dict[str, str] = {}
    applied = concept.expansion.applied
    if applied is not None:
        for lg, t in applied.members:
            lang_of.setdefault(t, lg)

    def _count(one: str) -> int | None:
        try:
            return search_total(db, one, exclude_quarantined=True)
        except Exception:  # noqa: BLE001 - one unreadable form must not blank the chip
            return None

    forms = []
    for lit in concept.literals:
        n = _count(lit)
        row: dict[str, Any] = {"form": lit, "language": lang_of.get(str(lit).casefold())}
        # An unreadable form is ABSENT with a reason, never a 0: a zero here would read
        # as "this corpus has nothing in that language", a different fact entirely.
        if n is None:
            row["unmeasured"] = "this form could not be counted"
        else:
            row["articles"] = int(n)
        forms.append(row)
    forms.sort(key=lambda r: (-(r.get("articles") or 0), str(r["form"])))

    total = None
    try:
        total = search_total(db, term, exclude_quarantined=True, expand=concept)
    except Exception:  # noqa: BLE001
        total = None

    out: dict[str, Any] = {
        "term": term,
        "forms": forms,
        "measured_forms": len(forms),
        "total_forms": concept.total_forms,
        "capped": concept.cap_applied,
        "ordering": concept.ordering,
        "method": (
            "each form counted with the SAME full-text count the Articles list's own total "
            "comes from, over the same quarantine gate; the language of a form is the ring's "
            "own (a Wikidata statement), not the stored Keyword.language"
        ),
        "caveat": (
            "These figures overlap: an article carrying two forms of the concept is counted "
            "under each of them and ONCE in the total, so the per-form numbers do not add up "
            "to it."
        ),
    }
    if total is not None:
        out["total"] = int(total)
    if concept.cap_applied:
        out["forms_not_measured"] = concept.total_forms - concept.searched_forms
    return out


@router.get("/concept-map")
def insights_concept_map(
    term: str,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(description="Q503: cap the cross-language fan-out at 40 forms"),
    ] = True,
    limit: Annotated[int, Query(ge=1, le=20, description="associations per arm")] = 8,
    db: Session = Depends(get_db),
) -> dict:
    """Q512 — the concept as a tree: the ring at the centre, one arm per language.

    A SEPARATE endpoint from ``/graph`` rather than a mode on it, and the reason is the
    shape. ``/graph`` returns a flat ``nodes`` + ``edges`` list whose consumers draw a
    radial map by SIZE; this returns a genuine two-level TREE whose second level is
    language. Folding the two into one payload would mean a renderer deciding which
    picture it is holding, and the mind-map rules ("centre → arms → always outward,
    deterministic, no cross-tangle") are exactly the kind of thing that stops being true
    when one renderer serves two shapes.

    Returns ``expanded: false`` and no arms when the term is in no ring, or when the
    corpus carries it in one language only: a one-armed tree is a straight line drawn as
    if it were a structure.
    """
    ck = q.resolve_concept_keywords(
        db, term, ui_lang=ui_lang, sense=sense, expand=True,
        cap=-1 if literal_cap else None,
    )
    if not ck.is_ring:
        return {
            "term": term,
            "expanded": False,
            "arms": [],
            "skipped": (
                "this term is in no concept ring, or this corpus carries it in one "
                "language only"
            ),
            "concept": q.concept_block(ck),
        }
    out = q.concept_arms(db, ck, assoc_limit=limit)
    out["term"] = term
    out["expanded"] = True
    out["concept"] = q.concept_block(ck)
    return out


@router.get("/window-note")
def insights_window_note(db: Session = Depends(get_db)) -> dict:
    """Row 534 (R877): ``{"rebuilding": {...}}`` while the re-index window is open, else ``{"rebuilding": null}``.

    The keyword views ask this first so the note shows at once, before their own (possibly slow) figures arrive: it
    is answered as soon as the marker is read."""
    from src.analytics import window_note

    return {"rebuilding": window_note.rebuilding(db)}


#: Row 1475: the largest analysed set the trend is counted over on its own (a list of whole numbers held in memory).
_TREND_SET_MAX = 100_000


def _trend_set(
    db: Session, *, article_ids: str | None, query: str | None, source: str | None, start_date: str | None,
    end_date: str | None, language: str | None, expand: bool, ui_lang: str | None, sense: list[str] | None,
    literal_cap: int | None, adv: AdvancedSearch,
) -> tuple[str | None, list[int] | None]:
    """Row 1475: the article set a trend is asked for: ``("set", ids)``, ``("library", None)`` when the set cannot be
    listed (more than ``_TREND_SET_MAX`` articles, or not within the exact count's time and memory), or ``(None, None)`` when the
    request names no set at all. EVERY match, not the best-ranked few the other lenses read: a chart over the newest or
    most relevant articles alone would draw a rise or a fall nobody measured."""
    if article_ids:
        ids = {int(t) for t in article_ids.split(",") if t.strip().isdecimal() and len(t.strip()) < 20}
        if len(ids) > _TREND_SET_MAX:
            return "library", None
        from src.database.models import Article

        # Only the ones a chart counts, so the number the page gives is theirs.
        named = func.json_each(json.dumps(sorted(ids))).table_valued("value")
        return "set", sorted(i for (i,) in db.query(Article.id).filter(
            Article.id.in_(select(named.c.value)), not_a_stand_in_article_id(Article.id), not_counted(Article.id)))
    # How words are read is not a filter: on its own it names no set.
    if not (any((query, source, start_date, end_date, language))
            or set(adv.to_dict()) - {"exact", "near", "lang_basis", "include_quarantined"}):
        return None, None
    from src.api.main import (
        _query_articles,
        _query_expander,
        _search_count_deadline_s,
        _validate_date,
    )

    _validate_date(start_date, "start_date")
    _validate_date(end_date, "end_date")
    # Set-aside articles are in no trend, so they are not in the number the page gives either.
    adv = dataclasses.replace(adv, include_quarantined=False)

    def resolve():
        expander = _query_expander(query, enabled=expand and not adv.exact, ui_lang=ui_lang, senses=sense, cap=literal_cap)
        listed: list[int] = []
        rows, total = _query_articles(
            db, query=query, source=source, start_date=start_date, end_date=end_date, language=language, tags=None,
            limit=_TREND_SET_MAX, offset=0, expand=expander, adv=adv, shared_only=True, ids_only=True,
            count_all=True, ids_out=listed, ids_out_max=_TREND_SET_MAX,
        )
        got = listed or list(rows)
        return (got, total, ()) if len(got) == total else ([], total, ())

    key = ("trend-set", query, source, start_date, end_date, language, bool(expand), ui_lang,
           tuple(sense) if sense else None, literal_cap, repr(adv))
    try:
        with statement_deadline(db, seconds=_search_count_deadline_s()):
            ids_, total, _items = _memoised_resolution(db, key, resolve)
    except StatementTimeout:
        return "library", None
    return ("set", ids_) if len(ids_) == total else ("library", None)


def _day_or_none(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value[:10]) if value else None
    except ValueError:
        return None


@router.get("/trend")
@_window_noted
def insights_trend(
    term: str,
    bucket: str = Query("week", pattern="^(day|week|month)$"),
    country: str | None = None,
    expand: Annotated[
        bool,
        Query(
            description="cross-language: aggregate over every form of the concept its "
            "ring covers (Q417/Q501). false = only the word you typed."
        ),
    ] = True,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(
            description="Q503: cap the concept at its 40 most-mentioned forms. "
            "false = every form."
        ),
    ] = True,
    target_lang: str | None = Query(None, description="UI language for the resolved keyword's label"),
    article_ids: str | None = Query(None, description="count only in these articles (an exact set)"),
    query: str | None = Query(None, description="count only in the articles this search matches"),
    source: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    language: str | None = None,
    adv: AdvancedSearch = Depends(advanced_search_params),
    db: Session = Depends(get_db),
) -> dict:
    """Mention volume over time for one keyword.

    With an article set (``article_ids``, or a search and its filters; row 1475) only that set's mentions are counted and
    ``scope`` says so: ``"set"`` with ``set_size``, or ``"library"`` when the set was too large to list and the figures are
    the whole library's over all dates. ``part_counted`` names the drawn weeks or months only part of which is counted.

    ``target_lang`` (M7): the resolved keyword is DRAWN as a label ("Resolved to …"), so
    it walks the same translation ladder as every other keyword row and carries its tier
    fields; without it the payload is unchanged."""
    country = country_param(country)  # both forms in (S05-02 S2); never a guess
    scope, ids = _trend_set(
        db, article_ids=article_ids, query=query, source=source, start_date=start_date, end_date=end_date,
        language=language, expand=expand, ui_lang=ui_lang, sense=sense, literal_cap=-1 if literal_cap else None, adv=adv,
    )
    out = q.trend(
        db, term, bucket=bucket, country=country, article_ids=ids,
        concept=_concept_for(
            db, term, expand=expand, ui_lang=ui_lang, sense=sense, literal_cap=literal_cap
        ),
        undated=True,  # row 459 (R853): the chart says how many of its articles are drawn at their collection date
    )
    ranged = scope == "set" and not article_ids
    out["part_counted"] = q.part_counted_buckets(
        out["points"], bucket=bucket, today={date.today(), datetime.now(UTC).date()},
        starts=[d for d in map(_day_or_none, (start_date, adv.collected_from)) if d and ranged],
        ends=[d for d in map(_day_or_none, (end_date, adv.collected_to)) if d and ranged],
    )
    if scope is not None:
        out["scope"] = scope
        if ids is not None:
            out["set_size"] = len(ids)
    tl = _tlang(target_lang)
    resolved = out.get("resolved")
    if tl and isinstance(resolved, dict):
        rows = [dict(resolved)]
        q._annotate_translations(rows, tl, None, q._tentative_for(db, rows, tl))
        q.annotate_label_languages(db, rows, tl)
        out = {**out, "resolved": rows[0]}
    return out


@router.get("/trend-articles")
def insights_trend_articles(
    term: str,
    start: str = Query(..., description="ISO date, inclusive — the brushed span's left edge"),
    end: str = Query(..., description="ISO date, inclusive — the brushed span's right edge"),
    bucket: str = Query("day", pattern="^(day|week|month)$"),
    expand: Annotated[
        bool,
        Query(
            description="cross-language: aggregate over every form of the concept its "
            "ring covers (Q417/Q501). false = only the word you typed."
        ),
    ] = True,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(
            description="Q503: cap the concept at its 40 most-mentioned forms. "
            "false = every form."
        ),
    ] = True,
    db: Session = Depends(get_db),
) -> dict:
    """The articles behind a brushed span of a keyword trend chart (plan F4).

    Resolves against ``KeywordMentionRead.observed_on`` — the column the chart's x-axis is
    actually drawn from — rather than through the ``published_at`` date filter, which
    means a different thing and would return fewer articles than the selected bars were
    counting. ``bucket`` must be the bucket the CHART was drawn with: the span is widened
    to whole buckets, because a brush over a weekly chart can only honestly select whole
    weeks. Without it a bar inside the band could contribute none of its height and the
    total would disagree with the bars (measured 65 drawn vs 50 reported). Returns both the article count and the mention total, because a bar's height
    is the latter. Quarantined articles are removed here so the number reported is the
    number that opens in the analysis window.
    """
    try:
        lo = date.fromisoformat(start)
        hi = date.fromisoformat(end)
    except ValueError:
        raise HTTPException(
            status_code=400, detail="start and end must be ISO dates (YYYY-MM-DD)"
        ) from None
    if lo > hi:
        raise HTTPException(status_code=400, detail="start must not be after end")
    key = _ckey(
        "trend-articles", term=term, start=start, end=end, bucket=bucket,
        **_xkey(expand, ui_lang, sense, literal_cap),
    )
    return _deadlined(
        db, key,
        lambda: q.trend_range_article_ids(
            db, term, start=lo, end=hi, bucket=bucket,
            concept=_concept_for(
                db, term, expand=expand, ui_lang=ui_lang, sense=sense,
                literal_cap=literal_cap,
            ),
        ),
    )


@router.get("/associations")
@_window_noted
def insights_associations(
    term: str,
    limit: int = Query(20, ge=1, le=100),
    min_cooccur: int = Query(2, ge=1, le=50),
    group: bool = Query(True, description="Merge surface variants into entity families"),
    expand: Annotated[
        bool,
        Query(
            description="cross-language: aggregate over every form of the concept its "
            "ring covers (Q417/Q501). false = only the word you typed."
        ),
    ] = True,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(
            description="Q503: cap the concept at its 40 most-mentioned forms. "
            "false = every form."
        ),
    ] = True,
    db: Session = Depends(get_db),
) -> dict:
    """Keywords co-occurring with ``term`` (PMI-ranked) — powers the mind-map."""
    key = _ckey(
        "associations", term=term, limit=limit, min_cooccur=min_cooccur, group=group,
        **_xkey(expand, ui_lang, sense, literal_cap),
    )
    return _deadlined(db, key, lambda: rm.associations(
        db, term, limit=limit, min_cooccur=min_cooccur, group=group,
        concept=_concept_for(
            db, term, expand=expand, ui_lang=ui_lang, sense=sense, literal_cap=literal_cap
        )))


@router.get("/source-types", response_model=SourceTypeFacetsResponse)
def insights_source_types(db: Session = Depends(get_db)) -> dict:
    """Article counts per raw source CHANNEL (content-provenance S2 facet), so the
    corpus can be sliced by channel (news/newsletter/wiki/statistics/law/market/
    discovery). An asserted descriptive fact, NO score. The `source_type=` param on
    /api/articles applies the actual filter.

    D3 (2026-09-11): the underlying aggregate measured 48.5 s worst-case / 7.2 s p50
    -- the single slowest query in the field perf bundle -- so a warm request is
    served from the off-peak in-memory rollup (src.analytics.source_type_rollup)
    rather than recomputed here; a cold/foreign-bind/stale-epoch rollup falls back
    to the identical TTL/deadline/heavy-guarded live path unchanged below.
    """
    from src.analytics import source_type_rollup

    served = source_type_rollup.served(db)
    if served is not None:
        return served
    return _deadlined(db, _ckey("source-types"), lambda: q.source_type_facets(db))


@router.get("/reading-diet-by-type")
def insights_reading_diet_by_type(
    days: int = Query(30, ge=1, le=3650),
    db: Session = Depends(get_db),
) -> dict:
    """Reading diet across content CHANNELS (content-provenance S3): over the last
    ``days`` days, the SHARE of the corpus each content channel (news/newsletter/wiki/
    statistics/law/market/discovery/...) accounts for, with a concentration measure
    (dominant-channel share + Gini) and an honest Wilson 95% interval. "How much of my
    reading is newsletters vs web vs wiki." The SAME diet/concentration lens as the
    source-axis reading-diet Lead, applied to the channel axis. Counts only, method +
    caveat, NO score; an honest empty state when the window holds no articles."""
    from src.analytics.concentration import reading_diet_by_type

    return _deadlined(db, _ckey("reading-diet-by-type", days=days),
                      lambda: reading_diet_by_type(db, days=days))


@router.get("/keyword-stats", response_model=KeywordStatsResponse)
@_window_noted
def insights_keyword_stats(
    term: str,
    window_days: int = Query(7, ge=1, le=365),
    baseline_days: int = Query(30, ge=1, le=3650),
    cooccur_limit: int = Query(5, ge=0, le=20),
    expand: Annotated[
        bool,
        Query(
            description="cross-language: aggregate over every form of the concept its "
            "ring covers (Q417/Q501). false = only the word you typed."
        ),
    ] = True,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(
            description="Q503: cap the concept at its 40 most-mentioned forms. "
            "false = every form."
        ),
    ] = True,
    db: Session = Depends(get_db),
) -> dict:
    """Hover stats for one keyword (mention n · distinct-article spread · windowed
    trend RATE · top co-occurrences) — the clickable-in-article-keyword hover.
    Counts only, method + caveat, NO score."""
    key = _ckey(
        "keyword-stats", term=term, window_days=window_days,
        baseline_days=baseline_days, cooccur_limit=cooccur_limit,
        **_xkey(expand, ui_lang, sense, literal_cap),
    )
    return _deadlined(
        db, key,
        lambda: q.keyword_stats(
            db, term, window_days=window_days,
            baseline_days=baseline_days, cooccur_limit=cooccur_limit,
            concept=_concept_for(
                db, term, expand=expand, ui_lang=ui_lang, sense=sense,
                literal_cap=literal_cap,
            ),
        ),
    )


@router.get("/context")
@_window_noted
def insights_context(
    term: str,
    limit: int = Query(10, ge=1, le=50),
    expand: Annotated[
        bool,
        Query(
            description="cross-language: aggregate over every form of the concept its "
            "ring covers (Q417/Q501). false = only the word you typed."
        ),
    ] = True,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(
            description="Q503: cap the concept at its 40 most-mentioned forms. "
            "false = every form."
        ),
    ] = True,
    db: Session = Depends(get_db),
) -> dict:
    """Recent mention snippets for a keyword, with article + source links."""
    return q.context(
        db, term, limit=limit,
        concept=_concept_for(
            db, term, expand=expand, ui_lang=ui_lang, sense=sense, literal_cap=literal_cap
        ),
    )


@router.get("/subjectivity")
def insights_subjectivity(
    article_id: int,
    db: Session = Depends(get_db),
) -> dict:
    """S5.2: the loaded-language / subjectivity annotation for ONE article — a DEDUCED
    (rule-based, never AI, never asserted) surface. Returns the descriptive components +
    spans for a highlight, or an honest gap when the article's language has no lexicon.
    Labelled with its provenance class so it is never blended with the source-asserted or
    AI-derived layers. Counts only, no score. 404 if the article is absent (a stand-in, the
    place-holder a salvage copy writes at a lost id, is absent)."""
    from src.analytics.subjectivity import subjectivity
    from src.database.models import Article

    art = db.query(Article).filter(Article.id == article_id, not_a_stand_in_article()).first()
    if art is None:
        raise HTTPException(status_code=404, detail="article not found")
    result = subjectivity(art.get_content() or "", art.language)
    # Three-class provenance discipline: this is DEDUCED from the text, never confirmed.
    return {"article_id": article_id, "provenance": "deduced", **result}


def _map_live_budget_s() -> float | None:
    """How long (``OO_MAP_LIVE_BUDGET_S``, default 20 s; 0 turns it off) the map's first scan may take before the second
    is not started (see ``q.map_data``). The hard statement deadline stays beneath it."""
    try:
        value = float(_os.environ.get("OO_MAP_LIVE_BUDGET_S", "20"))
    except (TypeError, ValueError):
        return 20.0
    return value if value > 0 else None


def _corpus_epoch_for_key(db: Session) -> int:
    """The corpus epoch as a cache-key part: read fresh (never ``session.get``, whose identity map would hide another
    connection's bump), ``0`` when unreadable. An unreadable epoch can only make a key coarser, never serve across a
    bump that was seen."""
    try:
        from src.analytics.corpus_epoch import CORPUS_EPOCH_KEY
        from src.database.models import DerivedMeta

        raw = db.query(DerivedMeta.value).filter(DerivedMeta.key == CORPUS_EPOCH_KEY).scalar()
        return int(raw) if raw is not None else 0
    except Exception:  # noqa: BLE001 - a cache key must never fail the read
        return 0


def _filter_fingerprint() -> str:
    """The keyword-filter settings (exclusions, minimum length, numeric drop, built-in stoplist on/off) as a cache-key
    part: the map hides terms with them, so a cached map must not outlive a change to them. ``"?"`` when unreadable
    (a coarser key, never a failed read)."""
    try:
        import hashlib
        import json

        from src.analytics.filters import load_settings

        raw = json.dumps(load_settings().to_dict(), sort_keys=True).encode("utf-8")
        return hashlib.blake2s(raw, digest_size=6).hexdigest()
    except Exception:  # noqa: BLE001 - a cache key must never fail the read
        return "?"


@router.get("/map")
def insights_map(
    days: int | None = Query(30, ge=1, le=3650),
    kind: str | None = None,
    top_per_area: int = Query(5, ge=1, le=20),
    db: Session = Depends(get_db),
) -> dict:
    """Top keywords per country and per city (for the world map).

    City entries are enriched with lat/lon from the city gazetteer (disambiguated
    by country) so the UI can plot them; cities not in the gazetteer keep their
    keyword data but carry no coordinates (honest: no fabricated position).
    """
    # cached_index(): the gazetteer is generated offline and never written at
    # runtime, so re-parsing its YAML on every request bought nothing (17 s at
    # 50,000 cities -- an endpoint-level freeze, since a `def` handler holds a
    # threadpool slot for the whole time).
    from src.catalog.cities import cached_index, lookup

    def _compute() -> dict:
        data = q.map_data(db, days=days, kind=_kind(kind), top_per_area=top_per_area, budget_s=_map_live_budget_s())
        index = cached_index()
        placed = 0
        for city in data.get("cities", []):
            hit = lookup(index, city.get("name", ""), city.get("country"))
            if hit:
                city["lat"], city["lon"] = hit.lat, hit.lon
                placed += 1
        data["cities_placed"] = placed
        return data

    # 2026-10-16: this read had no deadline, no cache and no rollup, so every open of the map paid two scans of the
    # window's mentions (neither area column is indexed) on a held worker. It now has the statement deadline, the
    # cache (keyed on the corpus epoch and on the keyword-filter settings as well as the parameters, so a re-index,
    # prune, restore or a newly excluded keyword never serves the old map; ingest alone is covered by the TTL, which
    # the payload states) and the short failure/partial replay.
    key = _ckey("map", days=days, kind=_kind(kind), top=top_per_area, epoch=_corpus_epoch_for_key(db),
                filters=_filter_fingerprint())
    return _deadlined(db, key, _compute, degraded_replay=True)


def _count_sources_not_candidates(db: Session, data: dict) -> None:
    """R773 (row 39): restate the map's per-country ``sources`` as sources only and put the
    candidates not yet checked beside them, from one live read of the small sources table, so
    the served rollup and the live query say the same thing. A country with candidates and no
    source stays listed with ``sources`` 0: it is not covered."""
    from src.catalog.source_standing import CANDIDATE_LINE, counted_by_country

    sources, candidates = counted_by_country(db)
    rows = {r["country"]: r for r in data.get("by_country", [])}
    for code in set(sources) | set(candidates):
        if code and code not in rows:
            rows[code] = {"country": code, "articles": 0, "keywords": 0, "sentiment": None, "sentiment_n": 0}
    kept = []
    for code, row in rows.items():
        row["sources"] = sources.get(code, 0)
        row["candidates"] = candidates.get(code, 0)
        if row["sources"] or row["candidates"] or row.get("articles"):
            kept.append(row)
    kept.sort(key=lambda r: (-r["sources"], -r["candidates"], r["country"]))
    data["by_country"] = kept
    unloc = data.setdefault("unlocated", {})
    unloc["sources"] = sources.get("", 0)
    unloc["candidates"] = candidates.get("", 0)
    data["total_sources"] = sum(sources.values())
    data["candidates_not_checked"] = sum(candidates.values())
    data["candidate_line"] = CANDIDATE_LINE


@router.get("/map-coverage")
def insights_map_coverage(db: Session = Depends(get_db)) -> dict:
    """Per-country COVERAGE for the choropleth (ooMap, slice 2): how many sources
    -- and the articles collected from them -- originate in each country.

    The FIRST map dimension is ``sources``. Counts only, NO score. Sources with
    no catalogued country are surfaced in ``unlocated`` and never placed on the
    map. Each located country also carries a centroid (``lat``/``lon`` from the
    gazetteer) so the UI can fall back to a POINT for territories the coarse
    110m geometry has no polygon for -- a point, never an invented border.
    """
    def _compute() -> dict:
        from src.analytics import map_serve
        from src.catalog.countries import continent_of, country_display_name
        from src.timemap.geocode import geocode

        # In-memory D4 rollup serve — AUTO-ON when duckdb is available (P1.11; the map
        # country GROUP BY was the 12:14 field logs' #1 slow query at ~150 s/call). Any
        # miss falls back to the IDENTICAL live query. A served response carries a
        # ``basis`` disclosure (source + as-of); off/fallback it is the untouched live path.
        data = map_serve.map_coverage(db) or rm.source_country_counts(db)
        _count_sources_not_candidates(db, data)
        for row in data["by_country"]:
            cc = row["country"]
            disp = country_display_name(cc)
            # A real country gets its name; an unknown code shows uppercased (honest:
            # the code itself), never a fabricated name.
            row["name"] = disp if (disp and disp != cc) else cc.upper()
            row["continent"] = continent_of(cc)
            pt = geocode(country=cc)
            if pt:
                row["lat"], row["lon"] = pt["lat"], pt["lon"]
        data["dimension"] = "sources"
        data["method"] = (
            "Count of sources whose country = each ISO-2 area: sources the app collected from "
            "or may collect from now (enabled and qualified); candidates not yet checked are "
            "counted apart (articles = those collected from them). Counts only, no score."
        )
        data["caveat"] = (
            "Country is operator/catalogue-asserted; sources without a country are "
            "counted as 'unlocated', never placed on the map."
        )
        return data

    return _deadlined(db, _ckey("map-coverage"), _compute)


@router.get("/server-locations")
def insights_server_locations(db: Session = Depends(get_db)) -> dict:
    """The ooMap "server location" layer (Slice 6c): the captured server IPs (Slice 6a)
    geolocated OFFLINE (Slice 6b), per-country, with IP/host CLUSTERING + honest
    unavailable buckets (Tor/proxy, not-captured, unknown-IP).

    DISTINCT from the editorial ``map-coverage`` (Source.country) layer: this is the
    NETWORK location we actually connected to -- our vantage point (often a CDN edge /
    anycast), never proof of the publisher's origin. Counts only, NO score; the caveat is
    visible by default. Until the country DB is bundled (a networked-machine step), the
    located countries are empty and everything lands honestly in the unavailable buckets.
    """
    return _deadlined(db, _ckey("server-locations"), lambda: q.server_locations(db))


@router.get("/lunar-correlation")
def insights_lunar_correlation(
    term: str | None = Query(
        None, description="A single keyword to test (uncorrected); omit to screen the top-N."
    ),
    limit: int = Query(40, ge=1, le=200, description="Terms to screen when no term is given"),
    fdr_q: float = Query(0.05, gt=0.0, le=1.0, description="FDR level for the screen"),
    expected_direction: str | None = Query(
        None,
        pattern="^(positive|negative)$",
        description=(
            "PRE-REGISTRATION: the direction you expect, declared BEFORE the test. "
            "REQUIRED with 'term' (a single test without a declared hypothesis is the "
            "p-hacking surface this exists to close). Not accepted on the screen, which "
            "is exploratory by design."
        ),
    ),
    db: Session = Depends(get_db),
) -> dict:
    """Test whether a keyword's daily coverage lines up with the moon — HONESTLY.

    With ``term`` set, returns a single circular-shift correlation (r, p-value, n) with the
    explicit note that one test is not a screen. Without ``term``, screens the top-N
    most-mentioned keywords against the moon's illuminated fraction and corrects the whole
    family with Benjamini-Hochberg FDR — so a survivor is one that beat multiple-testing,
    never a bare significant p. Correlation is NOT causation (stated on every result); the
    common, honest outcome is that nothing survives. Counts + statistics only, no score.

    PRE-REGISTRATION (the docket's missing piece): a SINGLE test must declare its expected
    direction first, and the endpoint refuses without one — 400, not a silent default. The
    refusal lives here and not only in the UI for the same reason the OpenTimestamps consent
    gate does (invariant #14f): a caller that never went through the form gets the same
    honest answer. The SCREEN takes no declaration at all — screening many series is
    exploratory by definition, which is what the FDR correction is for, and demanding one
    hypothesis for forty series would be a rubber stamp rather than a pre-registration.
    """
    from src.analytics import lunar

    if term and not expected_direction:
        raise HTTPException(
            status_code=400,
            detail=(
                "expected_direction is required for a single-term test: declare whether you "
                "expect a positive or negative correlation BEFORE running it. Testing one "
                "series and reading whichever sign appears is the degree of freedom this "
                "requirement removes. Omit 'term' to run the FDR-corrected screen instead."
            ),
        )
    if expected_direction and not term:
        raise HTTPException(
            status_code=400,
            detail=(
                "expected_direction does not apply to the screen: it tests many series at "
                "once, so there is no single hypothesis to declare. The screen's honesty "
                "mechanism is the Benjamini-Hochberg correction, not pre-registration."
            ),
        )

    def _compute() -> dict:
        if term:
            corr = lunar.correlate_keyword(db, term, expected_direction=expected_direction)
            return {
                "term": term,
                "result": corr.to_dict() if corr else None,
                "single_test": True,
                "expected_direction": expected_direction,
                "variable": "illuminated_fraction",
                "method": lunar.LUNAR_METHOD,
                "caveat": lunar.CORRELATION_CAVEAT,
                "preregistration": lunar.PREREGISTRATION_NOTE,
                "note": (
                    "A single test, NOT corrected for multiple comparisons — screen many series "
                    "(omit 'term') for an honest, FDR-corrected result."
                    if corr else "Too few active days to test this keyword honestly."
                ),
            }
        return lunar.lunar_screen(db, limit=limit, fdr_q=fdr_q)

    # No TTL cache here (not polled); the corpus-wide lunar SCREEN is one of the heaviest
    # unprotected scans (measured 57-142 s) — the cap + deadline stop it thrashing the one
    # connection (field test 2026-07-08, Item 8).
    # The declaration is part of the KEY: the payload carries matches_expectation, so a
    # result cached under "positive" must never be served to a caller who declared
    # "negative" -- that would hand back a verdict on a hypothesis they did not make.
    key = _ckey("lunar-correlation", term=term or "", limit=limit, fdr_q=fdr_q,
                expected_direction=expected_direction or "")
    return guarded_read(db, key, _compute)




def _safe_rollback(db: Session) -> None:
    """Roll back `db` after a step's exception, tolerating a bogus non-Session `db`
    (e.g. the `db=object()` unit-test double) and any error `rollback()` itself raises.

    A FAILED `db.commit()` (e.g. an IntegrityError, or a genuine 'database is locked'
    under the single-writer gate) leaves a real SQLAlchemy Session's transaction marked
    'must rollback' -- SQLAlchemy does NOT reset it automatically. warm_cache() runs
    SEVERAL steps sharing ONE session, each in its own try/except that only LOGS a
    failure; without an explicit rollback() here, the NEXT step's first DB touch would
    raise `PendingRollbackError` (unrelated to that step's own work) and get logged as
    if it independently failed too -- a cascade that hides the real, first failure
    behind misleading noise in every subsequent step's log line. Best-effort: NEVER lets
    a rollback failure propagate past this call.
    """
    try:
        db.rollback()
    except Exception as exc:  # noqa: BLE001 - rollback itself must never break the caller
        log_failure(_LOG, "warm_cache: rollback after a failed step also failed", exc, level=logging.WARNING)


def _warm_deadline_seconds() -> float | None:
    """The time budget of ONE cache warm-up compute; ``None`` = the endpoints' own default.

    A warm-up runs in the background at the pass tail, where a slow machine may legitimately
    need longer than the 60 s an interactive request is given (a cold whole-corpus trending
    read is the case: before this, warming was the only thing that ever filled its cache
    there). So it gets ``OO_WARM_DEADLINE_S``, default FIVE TIMES the endpoint deadline: what
    the number protects is the pass tail never hanging without limit, and what it leaves
    alone is the memory floor, which is the same at every budget. The memory stop rides on
    ``statement_deadline``, so a disabled endpoint deadline (``OO_STATEMENT_TIMEOUT_S=0``)
    stays disabled here too and takes the warm-up's memory stop with it: that is the
    operator's explicit choice of "no limits", not a floor this function can keep.
    """
    from src.database.maintenance import _deadline_seconds

    base = _deadline_seconds()
    if base <= 0:
        return None
    try:
        value = float(_os.environ.get("OO_WARM_DEADLINE_S", ""))
    except ValueError:
        return base * 5
    # Only a positive, finite number overrides: 0, a negative or nan cannot be a deadline and
    # would disarm it, and the memory stop rides on it. There is deliberately NO ceiling (no
    # fixed caps): a huge finite value is the operator saying "wait as long as it takes", and
    # a tiny one stops every read at its first tick, which turns the warm-up off.
    return value if 0 < value < float("inf") else base * 5


def warm_cache(db: Session) -> dict:
    """Pre-compute the common whole-corpus views into the read cache so the Home /
    Insights surfaces never hit a cold heavy query (perf, field report 2026-06-18).

    Called best-effort AFTER each scrape's briefing refresh (same cadence, same
    background thread), using the DEFAULT parameter combos the UI actually requests.
    Stores under the exact keys the endpoints use, so a warmed value is a cache HIT.
    """
    # A10 (2026-07-12): the keyword MAINTENANCE (counter reconcile + orphan prune +
    # language reconcile) used to run HERE, coupled to the pass tail (warm_cache runs
    # after every scrape via refresh_briefing). It is now SCHEDULER-OWNED and OFF-PEAK
    # — the scheduler runs it in the collector-idle window between passes, mutually
    # exclusive with collection and throttled off-peak (src/scheduler/maintenance.py:
    # run_idle_maintenance, wired in BackgroundScheduler._run_off_peak_maintenance).
    # warm_cache keeps ONLY the cache-warming below (which must stay at the pass tail
    # so the UI is warm right after a pass). The freshness gates + deadline budgets +
    # complete:false disclosure are unchanged; only WHEN maintenance runs moved.

    # Maintain the derived COLUMNAR read-model — ONLY when the store is PERSISTED
    # (Slice 4 D). A no-op when columnar is unavailable / in-memory (an in-memory store
    # is rebuilt per process, so persisting it in the background would be wasted work).
    # Uses the SAME corpus passphrase (no second key surface). Best-effort, off the
    # request path; the canonical store stays the source of truth.
    try:
        from src.analytics.columnar import refresh_persisted_read_model
        from src.database.connect import get_passphrase

        refresh_persisted_read_model(db, passphrase=get_passphrase())
        # PR-D / W1 (docs/design/AUTONOMOUS_SESSION_BRIEF_2026-07-26_HARDWARE_
        # DIAGNOSTICS_COMPARISON.md §1): release the transaction this step's DB
        # reads opened before the next step starts, so warm_cache's several
        # heavy steps don't pin ONE long-lived WAL read snapshot for the whole
        # pass tail. A commit failure (e.g. a bogus non-Session `db` in a unit
        # test) is swallowed by the SAME except below — never fatal.
        db.commit()
    except Exception as exc:  # noqa: BLE001 - never fatal to a pass
        log_failure(_LOG, "columnar read-model refresh failed during warm_cache", exc, level=logging.WARNING)
        # PR-D / W1 fix-forward: a failed db.commit() above leaves the session's
        # transaction poisoned -- roll it back so the NEXT step doesn't cascade-fail.
        _safe_rollback(db)

    # Opt-in (OO_COLUMNAR_SERVE=1) in-memory rollup serve: (re)build it in the background so
    # the windowed views pick up new articles. No-op unless opted in; never blocks.
    try:
        from src.analytics import map_serve, rollup_serve

        rollup_serve.refresh(db)
        map_serve.refresh(db)  # D4 map serve (auto-on with duckdb, P1.11); no-op when off
        db.commit()  # PR-D / W1: release the transaction between steps (see above)
    except Exception as exc:  # noqa: BLE001 - a background accelerator must never break a pass
        log_failure(_LOG, "rollup serve refresh failed during warm_cache", exc, level=logging.WARNING)
        _safe_rollback(db)  # PR-D / W1 fix-forward: never cascade a poisoned session

    # Background-refresh the POLLED alert strip (field test 2026-07-08, Item 8): the
    # Home strip polls /api/signals/alerts, whose compute_alerts runs a 45-day space-time
    # convergence scan (p50 23.7s / p95 60s) that MUST NOT run on the request thread. This
    # (re)builds the memoised result off the request path (own session_scope, guarded so
    # at most one runs), so every poll is served instantly from cache with a visible
    # as_of. Non-blocking; runs regardless of the insights TTL below. Best-effort.
    try:
        from src.analytics import poll_cache

        poll_cache.refresh(db)
        db.commit()  # PR-D / W1: release the transaction between steps (see above)
    except Exception as exc:  # noqa: BLE001 - a background accelerator must never break a pass
        log_failure(_LOG, "alert poll-cache refresh failed during warm_cache", exc, level=logging.WARNING)
        _safe_rollback(db)  # PR-D / W1 fix-forward: never cascade a poisoned session

    warmed: list[str] = []
    # Warm the EXACT keys the surfaces request, or the warm value is never a hit and
    # the user pays the cold heavy query themselves (P0-4, field test 2026-06-22: the
    # old limit=10 keys matched NOTHING — Home asks limit=4/series_top=4, Insights
    # limit=8/series_top=5 — and they ALSO omitted `tl`, which the endpoint always
    # includes, so warming was dead for trending-windows). The key params here MUST
    # mirror src/static/app.js (loadHomeTrends + loadTrendWindows); the WARM_TRENDING_*
    # constants are asserted against app.js in tests so a drift reddens CI. Warmed for
    # the English (tl=None) path — a non-English UI still recomputes once (a follow-up:
    # decouple the cheap translation annotation from the expensive aggregation cache).
    # D5: bind-qualify the warm keys with THIS session's engine, exactly as the endpoints do
    # (_deadlined), so a warmed value is a HIT for the same production engine — and never
    # warms a key a request on a different engine would read (the P0-4 dead-warm trap avoided).
    # `Callable[..., Any]`, not `Callable[[], Any]`: every spec is CALLED with no
    # arguments, but each lambda carries `lim=lim, st=st` default parameters -- the
    # late-binding capture idiom -- so its signature is not zero-arity.
    specs: list[tuple[str, Callable[..., Any]]] = []
    for lim, st in (WARM_TRENDING_HOME, WARM_TRENDING_INSIGHTS):
        specs.append(
            (
                _bind_key(db, trending_windows_key(
                    country=None, kind=None, limit=lim, series_top=st,
                )),
                # Row 459 (R853): the warmed payload carries the same undated marks the endpoint adds, or the
                # cards read from this warm entry would show none for the whole TTL.
                lambda lim=lim, st=st: q.annotate_trending_undated(db, rm.trending_windows(
                    db, country=None, kind=None, limit=lim, series_top=st, target_lang=None
                ), country=None),
            )
        )
    specs.append(
        # HONEST GAP, stated rather than silently half-fixed: this warms the
        # no-target_lang key, which an API caller reads and the UI does NOT --
        # Insights asks /top with group=true&limit=200 (and 80) AND a
        # target_lang. Warming those would need the same annotate-after-cache
        # split trending-windows just got, and that is blocked here: with
        # group=true the rows are FAMILY dicts and Family.to_dict() carries no
        # `language`, so annotating after the cache would silently drop the
        # translation for every non-ringed family row. Teaching Family its
        # language is its own slice; until then this spec is correct for the
        # callers it can serve, and the UI's /top calls are simply not warmed.
        (_bind_key(db, top_key(
            days=None, country=None, kind=None, limit=20, group=True, tl=None,
        )),
         lambda: _warm_top_with_counter_basis(db))
    )
    if _CACHE_TTL_S <= 0:
        return {"warmed": warmed, "disabled": True}
    for key, compute in specs:
        # Already fresh (warmed within the TTL) -> skip; keeps warming cheap when
        # passes run faster than the TTL, recomputing only once a value expires.
        if _read_cache.get(key) is not None:
            continue
        generation = _read_generation
        try:
            # The same statement deadline and memory stop every endpoint read runs under
            # (`_deadlined`): warming used to compute OUTSIDE it, so a whole-corpus trending
            # scan on a small machine ran with no stop at all and the pass tail took the
            # process down with it (diagnostics rank 4). A refusal or abort here skips the
            # spec, is logged, and caches nothing -- the endpoint recomputes under its own
            # deadline when somebody asks, which is where a 503 belongs.
            with statement_deadline(db, seconds=_warm_deadline_seconds()):
                out = compute()
            if isinstance(out, dict):
                out = {**out, "computed_at": datetime.now(UTC).isoformat(timespec="seconds"),
                       "cache_ttl_s": _CACHE_TTL_S}
                _keep_read(key, out, generation)
                warmed.append(key)
        except StatementTimeout as exc:
            log_failure(_LOG, f"insights cache warm stopped for {key}", exc, level=logging.WARNING)
            _safe_rollback(db)
            continue
        except Exception as exc:  # noqa: BLE001 - warming is best-effort, never fatal to a pass
            log_failure(_LOG, f"insights cache warm failed for {key}", exc, level=logging.WARNING)
            # The `continue` skipped the release below, so a failed spec left the transaction its reads opened (and the log's read
            # mark with it) standing for every spec after it. Roll it back as the StatementTimeout branch above does: these
            # specs only read, so nothing is lost, and a session a failure poisoned stops failing the rest.
            _safe_rollback(db)
            continue
        # PR-D / W1: release the transaction compute()'s DB reads opened before the
        # next spec starts — otherwise the WHOLE specs loop (one shared `db` session,
        # never committed between items) pins a single WAL read snapshot for its
        # entire duration, starving any checkpoint attempted meanwhile (the diagnosed
        # mechanism). Independent of whether warming itself succeeded above: the
        # commit is best-effort and a failure (e.g. a bogus non-Session `db` in a
        # unit test) must never undo the warmed value already recorded.
        try:
            db.commit()
        except Exception as exc:  # noqa: BLE001 - a commit failure must not break warming
            log_failure(_LOG, f"warm_cache: commit after warming {key} failed", exc, level=logging.WARNING)
            # PR-D / W1 fix-forward: without this, a poisoned session would make
            # EVERY remaining spec in this loop fail too (PendingRollbackError),
            # each misreported as its own independent warming failure.
            _safe_rollback(db)
    return {"warmed": warmed}


@router.get("/who")
def insights_who(
    entity_class: str | None = Query(
        None, description="person | organization (default: both)"
    ),
    days: int | None = Query(None, ge=1, le=3650),
    country: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    min_articles: int = Query(1, ge=1, le=10000),
    db: Session = Depends(get_db),
) -> dict:
    """Corpus-wide WHO — people & organizations deduced from article text at
    ingest, aggregated with honest counts (distinct articles + summed
    mentions). No scores; names are lexical surface forms, deduced never
    confirmed. Optionally windowed (``days``), per-country, or class-filtered.
    """
    country = country_param(country)  # both forms in (S05-02 S2); never a guess
    key = _ckey("who", entity_class=entity_class, days=days, country=country,
                limit=limit, min_articles=min_articles)
    return _deadlined(db, key, lambda: _computed(q.who_aggregate(
        db,
        entity_class=entity_class,
        days=days,
        country=country,
        limit=limit,
        min_articles=min_articles,
    )))


@router.get("/where")
def insights_where(
    kind: str | None = Query(None, description="city | country (default: both)"),
    days: int | None = Query(None, ge=1, le=3650),
    country: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    min_articles: int = Query(1, ge=1, le=10000),
    placed_only: bool = Query(
        False, description="only places the gazetteer can locate, filtered before the limit (a map)"
    ),
    db: Session = Depends(get_db),
) -> dict:
    """Corpus-wide WHERE — places deduced from article text at ingest,
    aggregated with honest counts (distinct articles + summed mentions) and a
    gazetteer coordinate when known. No scores; deduced, never confirmed.
    ``country`` selects places located in that country. Optionally windowed
    (``days``) or kind-filtered (``city`` | ``country``).
    """
    country = country_param(country)  # both forms in (S05-02 S2); never a guess
    # placed_only joins the key only when set, so every default key stays byte-identical.
    key = _ckey("where", kind=kind, days=days, country=country,
                limit=limit, min_articles=min_articles,
                **({"placed_only": True} if placed_only else {}))
    return _deadlined(db, key, lambda: q.where_aggregate(
        db,
        kind=kind,
        days=days,
        country=country,
        limit=limit,
        min_articles=min_articles,
        placed_only=placed_only,
    ))


@router.get("/convergences")
def insights_convergences(
    window_days: int = Query(7, ge=1, le=90, description="±days around an anchor event date"),
    lookback_days: int | None = Query(
        None, ge=1, le=36500, description="only mentioned-dates within N days of today (None = all history)"
    ),
    min_articles: int = Query(3, ge=2, le=100, description="surfacing gate: distinct articles"),
    min_sources: int = Query(2, ge=2, le=100, description="surfacing gate: DISTINCT sources"),
    limit: int = Query(12, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    """Read-only space-time convergences over the deduced When×Where×Who substrate
    (the 0.0.9 flagship logic, surfaced as a view). Groups articles converging on
    the same PLACE within a time window on the MENTIONED event date.

    Honesty by construction (all baked into ``find_convergences``): independence is
    measured by DISTINCT SOURCES (never article count), the surfacing gate is
    ``>=min_articles`` AND ``>=min_sources`` (a chatty single source can't manufacture
    one), shared-outbound-link counts flag false triangulation, the metric is
    ``distinct_sources`` (NO score), and every cluster carries the verbatim
    "never causation … a prompt to read, not proof anything happened" caveat. Totals
    are always disclosed so ``limit`` never silently hides how much qualified.
    """
    key = _ckey("convergences", window_days=window_days, lookback_days=lookback_days,
                min_articles=min_articles, min_sources=min_sources, limit=limit)
    return _deadlined(db, key, lambda: find_convergences(
        db,
        window_days=window_days,
        lookback_days=lookback_days,
        min_articles=min_articles,
        min_sources=min_sources,
        limit=limit,
    ))


@router.get("/ring-countries")
def insights_ring_countries(
    ring_id: str = Query(..., description="an equivalence-ring id, e.g. 'inflation'"),
    days: int | None = Query(None, ge=1, le=36500, description="restrict to articles published within N days"),
    limit: int = Query(40, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict:
    """Split a cross-language equivalence ring's coverage by SOURCE country.

    The multi-perspective / de-US-centring lens: the trans-language layer already merges
    a concept across languages (élection+election+wahl); this shows WHO covers it, by the
    producing source's country. Counts only, no score, no ranking — coverage is not
    credibility. Reuses the language-qualified ring resolver (no fabricated merge); a
    keyword with no stored language is excluded; unlocated sources bucket as null."""
    from src.analytics.queries import ring_country_split

    key = _ckey("ring-countries", ring_id=ring_id, days=days, limit=limit)
    return _deadlined(db, key, lambda: ring_country_split(db, ring_id=ring_id, days=days, limit=limit))


@router.get("/ring-stats")
def insights_ring_stats(
    ring_id: str = Query(..., description="an equivalence-ring id, e.g. 'inflation'"),
    window_days: int = Query(7, ge=1, le=90),
    baseline_days: int = Query(30, ge=1, le=365),
    series_days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
) -> dict:
    """Honest statistics for ONE group (GROUPS layer amendment §C).

    A group is a cross-language equivalence ring — the SAME resolution primitive
    the sibling super-group statistics use, one level down: members resolved to
    their distinct keyword-id set FIRST, every figure computed from that set. The
    disclosure is adapted to this level — top-LANGUAGE dominance (never a top-
    member dominance, which is the super-group's own concern), the same disclosed
    recent-vs-baseline rate, and a daily series for the sparkline. Counts and
    ratios only, no composite score."""
    from src.analytics.group_stats import group_stats

    # Type-safe against the direct-call test pattern (_tlang's docstring): an unset
    # int Query() default arrives as its FastAPI sentinel OBJECT, not an int, when a
    # test calls this function directly rather than through the ASGI app.
    window_days = window_days if isinstance(window_days, int) else 7
    baseline_days = baseline_days if isinstance(baseline_days, int) else 30
    series_days = series_days if isinstance(series_days, int) else 30

    key = _ckey(
        "ring-stats", ring_id=ring_id, window_days=window_days,
        baseline_days=baseline_days, series_days=series_days,
    )
    return _deadlined(
        db,
        key,
        lambda: group_stats(
            db, ring_id, window_days=window_days, baseline_days=baseline_days,
            series_days=series_days,
        ),
    )


@router.get("/ring-country-articles")
def insights_ring_country_articles(
    ring_id: str = Query(..., description="an equivalence-group (ring) id, e.g. 'inflation'"),
    country: str | None = Query(
        None, description="ISO-2 source country; omit for the 'not mapped' (unlocated) bucket"
    ),
    days: int | None = Query(None, ge=1, le=36500),
    limit: int = Query(2000, ge=1, le=5000),
    db: Session = Depends(get_db),
) -> dict:
    """The concept-map §D drill: the exact article ids behind ONE country row of
    ring-countries' table (or the 'not mapped' bucket when ``country`` is omitted
    — the largest bucket is often unlocated, and it must be investigable too,
    never a dead end). Same keyword resolution as ring-countries, so the drilled
    set can never disagree with the number beside it. Bounded and disclosed."""
    country = country_param(country)  # both forms in (S05-02 S2); never a guess
    from src.analytics.queries import ring_country_article_ids

    limit = limit if isinstance(limit, int) else 2000
    days = days if isinstance(days, int) else None

    key = _ckey("ring-country-articles", ring_id=ring_id, country=country, days=days, limit=limit)
    return _deadlined(
        db, key,
        lambda: ring_country_article_ids(db, ring_id=ring_id, country=country, days=days, limit=limit),
    )


@router.get("/observatory")
def insights_observatory(
    window_days: int = Query(7, ge=1, le=90),
    baseline_days: int = Query(30, ge=1, le=365),
    target_lang: str | None = Query(
        None, description="label language for the member keywords the readout names (M7)"
    ),
    db: Session = Depends(get_db),
) -> dict:
    """The Observatory's universe (cluster) + galaxy (super-group) data spine
    (docs/design/OBSERVATORY_DESIGN.md; backend-only — the ``ooSky`` renderer
    is browser-verify-gated, design §9). Reuses the super-groups brief's S1
    stats core one tier up (a scaffold domain's totals are a deduped union of
    its member galaxies' keyword ids, never a naive sum). Counts and ratios
    only, no composite score."""
    from src.analytics.observatory import observatory_payload

    window_days = window_days if isinstance(window_days, int) else 7
    baseline_days = baseline_days if isinstance(baseline_days, int) else 30

    key = _ckey("observatory", window_days=window_days, baseline_days=baseline_days)
    payload = _deadlined(
        db, key,
        lambda: observatory_payload(db, window_days=window_days, baseline_days=baseline_days),
    )
    return _observatory_member_labels(payload, db, _tlang(target_lang))


def _observatory_member_labels(payload, db: Session, tl: str | None):
    """The label fields for the member KEYWORDS the Observatory's readout names (M7).

    A galaxy's name is a curated group label, but its dominance line and its shared-member
    line name MEMBERS -- keywords and rings -- which were printed as stored keys ("voting"
    in a French readout). Annotated AFTER the cache, on a copy, like ``_annotate_windows``:
    the cached sky is language-free and one reader's language never reaches another's.
    Only the members the readout can name are resolved, never every member of every group.
    """
    if not tl or not isinstance(payload, dict) or not payload.get("galaxies"):
        return payload
    from src.analytics.queries import _annotate_translations, annotate_label_languages
    from src.database.models import Keyword, KeywordSuperGroupMember

    keys: set[str] = set()
    for g in payload["galaxies"]:
        dom = g.get("dominance") or {}
        if dom.get("member"):
            keys.add(str(dom["member"]))
        keys.update(str(k) for k in (g.get("cross_group_overlap") or {}))
    if not keys:
        return payload
    ring_of: dict[str, str | None] = {
        str(norm): rid
        for norm, rid in db.query(
            KeywordSuperGroupMember.normalized_term, KeywordSuperGroupMember.ring_id
        ).filter(KeywordSuperGroupMember.normalized_term.in_(sorted(keys)))
    }
    rows = [{"normalized": k, "term": k, **({"ring_id": ring_of[k]} if ring_of.get(k) else {})}
            for k in sorted(keys)]
    fams = [r["normalized"] for r in rows if not r.get("ring_id")]
    stored: dict[str, str | None] = {
        str(norm): lang
        for norm, lang in db.query(Keyword.normalized_term, Keyword.language).filter(
            Keyword.normalized_term.in_(fams)
        )
    } if fams else {}
    _annotate_translations(rows, tl, stored)
    annotate_label_languages(db, rows, tl)
    out = copy.deepcopy(payload)
    out["member_labels"] = {r.pop("normalized"): r for r in rows}
    return out


def _computed(payload: object) -> object:
    """The list routes' answer with the moment it was computed (R685: a list says when it was made).

    Stamped INSIDE the cached compute, so a cache hit carries the time the scan actually ran, not
    the time it was served. A non-dict answer (a degraded payload) passes through untouched."""
    if isinstance(payload, dict):
        from datetime import UTC, datetime

        return {**payload, "computed_at": datetime.now(UTC).isoformat(timespec="seconds")}
    return payload


@router.get("/source-laundering")
def insights_source_laundering(
    min_sources: int = Query(3, ge=2, le=100, description="distinct-source surfacing gate"),
    min_articles: int = Query(3, ge=2, le=100),
    days: int | None = Query(None, ge=1, le=36500),
    limit: int = Query(12, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    """Origins cited by many DISTINCT sources — apparent corroboration that isn't
    independent (manipulation-pattern card #6). Names the STRUCTURE, never intent:
    independence is distinct sources (not article count); social/storefront origins
    are excluded; the innocent explanation is stated beside the pattern; no score."""
    from src.analytics.laundering import find_source_laundering

    key = _ckey("source-laundering", min_sources=min_sources, min_articles=min_articles,
                days=days, limit=limit)
    return _deadlined(db, key, lambda: _computed(find_source_laundering(
        db, min_sources=min_sources, min_articles=min_articles, days=days, limit=limit
    )))


@router.get("/recycled-claims")
def insights_recycled_claims(
    recent_days: int = Query(14, ge=1, le=3650, description="window for a 'current' resurfacing"),
    lookback_days: int = Query(
        365, ge=1, le=36500, description="how far back to look for an original"
    ),
    min_gap_days: int = Query(60, ge=1, le=36500, description="minimum dormancy gap to surface"),
    limit: int = Query(12, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    """Recent articles that near-duplicate a much OLDER one — a claim resurfacing after
    dormancy (manipulation-pattern card). Names the STRUCTURE, never intent: the trigger
    is a measured time gap (not a score); a single source recycling its own evergreen is
    flagged; the innocent explanations are stated beside the pattern."""
    from src.analytics.recycled_claim import find_recycled_claims

    key = _ckey("recycled-claims", recent_days=recent_days, lookback_days=lookback_days,
                min_gap_days=min_gap_days, limit=limit)
    return _deadlined(db, key, lambda: _computed(find_recycled_claims(
        db,
        recent_days=recent_days,
        lookback_days=lookback_days,
        min_gap_days=min_gap_days,
        max_clusters=limit,
    )))


@router.get("/headline-body-mismatch")
def insights_headline_body_mismatch(
    recent_days: int = Query(14, ge=1, le=3650, description="recent window to scan"),
    d_min: float = Query(0.67, ge=0.0, le=1.0, description="lexical-divergence fire threshold"),
    limit: int = Query(12, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    """Recent articles whose HEADLINE leads with content the body does not substantiate
    (manipulation-pattern card #7). Names the STRUCTURE, never intent: real ratios
    (lexical divergence + an English-only sentiment gap), no score; a summarising or
    metaphorical headline does this innocently — stated beside the pattern."""
    from src.analytics.headline_body import find_headline_body_mismatch

    return _deadlined(
        db,
        _ckey("headline-body-mismatch", recent_days=recent_days, d_min=d_min, limit=limit),
        lambda: _computed(find_headline_body_mismatch(
            db, recent_days=recent_days, d_min=d_min, max_items=limit
        )),
    )


@router.get("/manufactured-emergence")
def insights_manufactured_emergence(
    recent_days: int = Query(7, ge=1, le=365, description="onset window"),
    min_sources: int = Query(3, ge=2, le=100, description="distinct sources to be 'born wide'"),
    limit: int = Query(12, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    """New keywords that appeared wide-and-sudden across many sources with NO datable
    anchor (manipulation-pattern card #3). Names the STRUCTURE, never intent: born-wide
    independence is distinct SOURCES, the anchor gate suppresses genuine breaking news,
    and the false-negative caveat is stated. No score."""
    from src.analytics.emergence import find_manufactured_emergence

    return _deadlined(
        db,
        _ckey("manufactured-emergence", recent_days=recent_days, min_sources=min_sources, limit=limit),
        lambda: _computed(find_manufactured_emergence(
            db, recent_days=recent_days, min_sources=min_sources, max_items=limit
        )),
    )


@router.get("/flooded-topics")
def insights_flooded_topics(
    recent_days: int = Query(7, ge=1, le=365, description="recent window"),
    z_min: float = Query(2.5, ge=0.0, le=20.0, description="share-jump z-score fire threshold"),
    limit: int = Query(12, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    """Sources flooding a single topic far above their OWN history (manipulation card #4).
    A two-proportion z-test of the source's recent share vs its prior share — names the
    STRUCTURE, never intent; the innocent twin (volume isn't importance) is stated; no
    score. Reads the denormalised source_id, so it covers re-indexed articles."""
    from src.analytics.concentration import find_flooded_topics

    return _deadlined(
        db,
        _ckey("flooded-topics", recent_days=recent_days, z_min=z_min, limit=limit),
        lambda: _computed(find_flooded_topics(db, recent_days=recent_days, z_min=z_min, max_items=limit)),
    )


@router.get("/copypasta")
def insights_copypasta(
    recent_days: int = Query(14, ge=1, le=365, description="recent window to scan"),
    k: int = Query(8, ge=3, le=40, description="minimum verbatim phrase length, in words"),
    min_sources: int = Query(3, ge=2, le=100, description="distinct-source surfacing gate"),
    limit: int = Query(12, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    """Verbatim phrases copied across many DISTINCT sources in articles that are NOT whole
    duplicates — a coordinated talking point / copypasta (manipulation-pattern card). Names
    the STRUCTURE, never intent: independence is distinct sources (not article count); whole-
    article wire republish is excluded (echo_chamber's job); the innocent twin (shared quote /
    boilerplate) is stated beside the pattern; no score."""
    from src.analytics.copypasta import find_copypasta

    return _deadlined(
        db,
        _ckey("copypasta", recent_days=recent_days, k=k, min_sources=min_sources, limit=limit),
        lambda: _computed(find_copypasta(
            db, recent_days=recent_days, k=k, min_sources=min_sources, max_items=limit
        )),
    )


def _kind(kind: str | None) -> str | None:
    """Pass through only recognised kind filters (others ignored)."""
    return kind if kind in _VALID_KINDS else None


# -- Keyword-family overrides (manual merge / split — "the user disposes") ---- #


class FamilyMerge(BaseModel):
    normalized: list[str]
    label: str | None = None
    kind: str | None = None


class FamilySplit(BaseModel):
    normalized: str
    label: str | None = None
    kind: str | None = None


def _n(s: str | None) -> str:
    return " ".join((s or "").split()).casefold()


def _upsert_override(
    db: Session, normalized: str, family_key: str, label: str | None, kind: str | None
) -> None:
    from src.database.models import KeywordFamilyOverride

    row = db.query(KeywordFamilyOverride).filter_by(normalized_term=normalized).first()
    if row:
        row.family_key, row.canonical_label, row.kind = family_key, label, kind
    else:
        db.add(
            KeywordFamilyOverride(
                normalized_term=normalized, family_key=family_key, canonical_label=label, kind=kind
            )
        )


@router.get("/family/overrides")
def family_overrides(db: Session = Depends(get_db)) -> dict:
    """List the user's manual family overrides, grouped by family."""
    from src.database.models import KeywordFamilyOverride

    fams: dict[str, dict] = {}
    for o in db.query(KeywordFamilyOverride).order_by(KeywordFamilyOverride.family_key).all():
        f = fams.setdefault(
            o.family_key,
            {
                "family_key": o.family_key,
                "label": o.canonical_label,
                "kind": o.kind,
                "members": [],
                "split": o.family_key.startswith("__alone__:"),
            },
        )
        f["members"].append(o.normalized_term)
    return {"count": sum(len(f["members"]) for f in fams.values()), "families": list(fams.values())}


@router.post("/family/merge")
def family_merge(body: FamilyMerge, db: Session = Depends(get_db)) -> dict:
    """Force two or more surface forms into one family (authoritative over auto-rules)."""
    from src.analytics.families import canonical_key

    norms = list(dict.fromkeys(n for n in (_n(x) for x in body.normalized) if n))
    if len(norms) < 2:
        raise HTTPException(status_code=400, detail="Provide at least two distinct forms to merge.")
    label = body.label or norms[0]
    family_key = canonical_key(_n(label)) or norms[0]
    for n in norms:
        _upsert_override(db, n, family_key, label, body.kind)
    db.commit()
    return {"merged": norms, "family_key": family_key, "label": label}


@router.post("/family/split")
def family_split(body: FamilySplit, db: Session = Depends(get_db)) -> dict:
    """Pin a surface form standalone, removing it from any automatic family."""
    n = _n(body.normalized)
    if not n:
        raise HTTPException(status_code=400, detail="normalized is required.")
    _upsert_override(db, n, "__alone__:" + n, body.label or body.normalized, body.kind)
    db.commit()
    return {"split": n}


@router.delete("/family/override")
def family_override_clear(normalized: str, db: Session = Depends(get_db)) -> dict:
    """Remove an override for a form, restoring automatic grouping."""
    from src.database.models import KeywordFamilyOverride

    n = _n(normalized)
    deleted = db.query(KeywordFamilyOverride).filter_by(normalized_term=n).delete()
    db.commit()
    return {"cleared": n, "deleted": int(deleted)}


# -- Keyword super-groups (a user-named group of families) -------------------- #


class SuperGroupCreate(BaseModel):
    name: str
    color: str | None = None


class SuperGroupMembers(BaseModel):
    normalized: list[str] = []
    rings: list[str] = []  # ring ids — a ring MEMBER is a cross-language concept (super-ring)


def _supergroup_totals(
    db: Session, member_rows: set[tuple[str, str | None]]
) -> tuple[dict[str, dict], dict[str, set[int]], dict[int, int]]:
    """Aggregate mentions/articles per member.

    A FAMILY member (``ring_id`` None) matches its own normalized term (+ canonical
    key), as before. A RING member aggregates over ALL the ring's cross-language
    terms, so a super-group with a ring spans languages — the super-ring model.
    Keyed by the member's ``normalized_term`` (the ring id for a ring); a display
    total, best-effort like the original (one term feeds one member key).

    ALSO returns ``id_sets`` (member key -> the DISTINCT keyword ids it resolves
    to) and ``mention_by_id`` (keyword id -> its mention_count) so a caller can
    compute a GROUP's true deduped total (supergroups brief §0 row 3: a keyword
    covered by two members of the same group must count once, never per-member)
    without any further query — the id-per-key resolution now tracks EVERY member
    key a term maps to (a set, not the prior scalar last-write-wins), which is
    exactly what makes the overlap detectable at all.

    A keyword the stoplist hides is NOT counted (R111 step T2), the same rule
    ``supergroup_stats.resolve_member_keyword_ids`` applies, so this panel and the Observatory,
    the rising test and the drill-through agree on which keywords are hidden (they are two functions; a test
    resolves one group through both). Only the LIST hides (stopwords +
    the user's exclusions), not the too-short rule: a member is a deliberate pick (`ai`)."""
    from src.analytics.equivalence import ring_meta
    from src.analytics.families import canonical_key
    from src.analytics.filters import hidden_set
    from src.database.models import Keyword

    hidden = hidden_set()
    term_to_key: dict[str, set[str]] = {}
    canon_to_key: dict[str, set[str]] = {}
    keys: list[str] = []
    for norm_key, ring_id in member_rows:
        keys.append(norm_key)
        if ring_id:
            meta = ring_meta(ring_id)
            for _lang, term in meta.members if meta else ():
                term_to_key.setdefault(_n(term), set()).add(norm_key)
        else:
            term_to_key.setdefault(norm_key, set()).add(norm_key)
            canon_to_key.setdefault(canonical_key(norm_key), set()).add(norm_key)

    totals = {k: {"mentions": 0, "articles": 0} for k in keys}
    id_sets: dict[str, set[int]] = {k: set() for k in keys}
    mention_by_id: dict[int, int] = {}
    if not keys:
        return totals, id_sets, mention_by_id

    # PERFORMANCE (field report 2026-06-18: "Groups" took 132 s and froze the UI on a
    # 245k-keyword / 829k-mention corpus). The old query GROUP BY'd EVERY keyword joined
    # to EVERY mention, then kept only the handful belonging to a super-group — i.e. it
    # aggregated 829k mentions to discard 99.99% of them. Instead, resolve the member
    # keyword IDs FIRST (cheap, small columns), then aggregate mentions for ONLY those.
    # Chunked IN-clauses (the established _IN_CHUNK convention) — this endpoint spans
    # ALL super-groups' members at once, which can exceed SQLite's variable cap.
    from src.analytics.supergroup_stats import _chunks

    matched_ids: set[int] = set()
    # Exact terms (every ring term + each family member's own term) — an indexed lookup.
    if term_to_key:
        for chunk in _chunks(list(term_to_key)):
            for (kid,) in db.query(Keyword.id).filter(Keyword.normalized_term.in_(chunk)).all():
                matched_ids.add(kid)
    # Family morphological variants (country↔countries) match by canonical key, which is
    # a Python function (not a column) — so a scan is unavoidable, but ONLY when a family
    # (non-ring) member exists, and over the small (id, term) columns, never the mentions.
    # In id-ordered chunks, never one ``.all()``: that held every keyword in memory at
    # once, about four Python objects per row (``keyset_scan``).
    if canon_to_key:
        from src.database.query import keyset_scan

        for kid, norm in keyset_scan(db.query(Keyword.id, Keyword.normalized_term), Keyword.id):
            if canonical_key(norm) in canon_to_key:
                matched_ids.add(kid)
    if not matched_ids:
        return totals, id_sets, mention_by_id
    # Read the denormalised per-keyword counters (maintained at index time) for the
    # resolved member ids — NO keyword_mentions join / GROUP BY. mention_count ==
    # SUM(count) and article_count == COUNT(DISTINCT article_id) by construction
    # (src/analytics/store.py + tests/test_keyword_counters.py), so the per-member
    # totals are identical; the residual mention aggregation over the matched ids is
    # gone, leaving a small index-only read on the keywords table.
    rows = []
    for chunk in _chunks(sorted(matched_ids)):
        rows.extend(
            db.query(
                Keyword.id, Keyword.normalized_term, Keyword.mention_count, Keyword.article_count
            )
            .filter(Keyword.id.in_(chunk))
            .all()
        )
    from src.analytics.quarantine_scope import (
        any_deleting,
        any_pending,
        pending_keyword_contributions,
    )

    # R830: take out what articles still queued for screening put into the counters, as every aggregate does; R856 (4): and
    # what a source whose delete is open still puts there.
    pend = pending_keyword_contributions(db, (r[0] for r in rows)) if any_pending(db) or any_deleting(db) else {}
    adjusted = [(kid, norm, int(m or 0) - pend.get(int(kid), (0, 0))[0], int(a or 0) - pend.get(int(kid), (0, 0))[1])
                for kid, norm, m, a in rows]
    for kid, norm, m, a in adjusted:
        if norm in hidden:
            continue
        mention_by_id[int(kid)] = int(m or 0)
        keys_for_norm = term_to_key.get(norm) or canon_to_key.get(canonical_key(norm)) or set()
        for key in keys_for_norm:
            totals[key]["mentions"] += int(m or 0)
            totals[key]["articles"] = max(totals[key]["articles"], int(a or 0))
            id_sets[key].add(int(kid))
    return totals, id_sets, mention_by_id


def _get_supergroup(db: Session, sg_id: int):
    from src.database.models import KeywordSuperGroup

    sg = db.query(KeywordSuperGroup).filter_by(id=sg_id).first()
    if sg is None:
        raise HTTPException(status_code=404, detail=f"Super-group {sg_id} not found.")
    return sg


@router.get("/supergroups")
def list_supergroups(
    target_lang: str | None = Query(None, description="UI language for verified ring translations"),
    series_top: int = Query(
        0, ge=0, le=30, description="attach a windowed rate + daily series to the top-N groups"
    ),
    window_days: int = Query(7, ge=1, le=90),
    baseline_days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
) -> dict:
    """List super-groups with their members (families AND rings) + aggregate totals.

    ``series_top`` (S1.5, bounded — never all groups): the first N groups of the
    already-sorted (by mentions) list ALSO gain a ``rate`` (the disclosed recent-
    vs-baseline ratio) and a ``series`` (a daily mention count over ``window_days``)
    — both summed over the SAME deduped keyword-id set the group's headline total
    uses, so the sparkline never re-introduces the row-3 double count the totals
    fix removed. ``series_top=0`` (the default) is byte-identical to before.

    ``target_lang`` binds the verified cross-language ``translation`` to each ring
    member (the maintainer ruling: translations bind to keyword families AND groups),
    so a super-ring shows its concept in the reader's language."""
    from src.analytics.equivalence import ring_meta
    from src.analytics.supergroup_stats import cross_group_membership, member_overlaps
    from src.database.models import KeywordSuperGroup

    # Type-safe against the direct-call test pattern (_tlang's docstring): an unset
    # int Query() default arrives as its FastAPI sentinel OBJECT, not an int, when a
    # test calls this function directly rather than through the ASGI app.
    series_top = series_top if isinstance(series_top, int) else 0
    window_days = window_days if isinstance(window_days, int) else 7
    baseline_days = baseline_days if isinstance(baseline_days, int) else 30

    tl = _tlang(target_lang)
    sgs = db.query(KeywordSuperGroup).order_by(KeywordSuperGroup.name).all()
    member_rows = {(m.normalized_term, m.ring_id) for sg in sgs for m in sg.members}
    totals, id_sets, mention_by_id = _supergroup_totals(db, member_rows)

    # Row 2 (cross-group overlap): a member row (e.g. the "logic" ring) legitimately
    # sitting in more than one group — computed ONCE, in memory, over the scaffold's
    # own membership rows (no extra query).
    all_group_members = [
        (sg.name, [(m.normalized_term, m.ring_id) for m in sg.members]) for sg in sgs
    ]
    cross = cross_group_membership(all_group_members)

    out = []
    group_ids_by_sgid: dict[int, set[int]] = {}
    for sg in sgs:
        members = []
        for m in sg.members:
            t = totals.get(m.normalized_term, {})
            entry = {
                "normalized": m.normalized_term,
                "mentions": t.get("mentions", 0),
                "articles": t.get("articles", 0),
            }
            if m.ring_id:  # a ring member is a cross-language concept (super-ring)
                meta = ring_meta(m.ring_id)
                entry["ring_id"] = m.ring_id
                entry["ring_members"] = [f"{lg}:{term}" for lg, term in (meta.members if meta else ())]
                # Its translation is the ladder's, resolved by ring id with every other
                # member's below (M7), so the two can never disagree.
            other_groups = [n for n in cross.get((m.normalized_term, m.ring_id), []) if n != sg.name]
            if other_groups:
                entry["also_in"] = other_groups  # row 2 disclosure, per member
            members.append(entry)
        members.sort(key=lambda x: -x["mentions"])

        # Row 3 (within-group double counting): the group's headline total is the
        # DEDUPED union of every member's resolved keyword ids — never a naive sum
        # of per-member totals, which double-counts a keyword covered by two
        # members of the same group (e.g. a plain "ai" family beside the covering
        # "artificial-intelligence" ring).
        member_id_sets = {m.normalized_term: id_sets.get(m.normalized_term, set()) for m in sg.members}
        group_ids: set[int] = set()
        for ids in member_id_sets.values():
            group_ids |= ids
        group_mentions = sum(mention_by_id.get(i, 0) for i in group_ids)

        # Row 1 (dominance): which member accounts for the largest share of the
        # group's TRUE (deduped) total — mandatory disclosure, never optional.
        dominance = None
        if group_mentions > 0 and members:
            top = max(members, key=lambda x: x["mentions"])
            if top["mentions"] > 0:
                dominance = {
                    "member": top["normalized"],
                    "mentions": top["mentions"],
                    "share": round(top["mentions"] / group_mentions, 4),
                }

        within_overlap = {k: v for k, v in member_overlaps(member_id_sets).items() if v}

        group_ids_by_sgid[sg.id] = group_ids
        out.append(
            {
                "id": sg.id,
                "name": sg.name,
                "color": sg.color,
                "members": members,
                "count": len(members),
                "mentions": group_mentions,
                "distinct_keywords": len(group_ids),
                "dominance": dominance,
                "within_group_overlap": within_overlap,
            }
        )
    out.sort(key=lambda s: -cast(int, s["mentions"]))

    # M7: the members are keywords the reader sees, so they carry the SAME label fields
    # every keyword list does -- a family member translated or tagged through the ladder
    # (by its stored language), a ring member named in the reader's language -- and the
    # mention languages behind a foreign-looking tag (M11). Only when a language is asked.
    if tl:
        from src.analytics.queries import (
            _annotate_translations,
            _tentative_for,
            annotate_label_languages,
        )
        from src.database.models import Keyword

        all_members = [m for entry in out for m in cast(list, entry["members"])]
        fams = sorted({m["normalized"] for m in all_members if not m.get("ring_id")})
        stored_lang: dict[str, str | None] = {}
        for i in range(0, len(fams), 900):
            for norm, lang in db.query(Keyword.normalized_term, Keyword.language).filter(
                Keyword.normalized_term.in_(fams[i : i + 900])
            ):
                stored_lang.setdefault(norm, lang)
        _annotate_translations(all_members, tl, stored_lang, _tentative_for(db, all_members, tl))
        annotate_label_languages(db, all_members, tl)

    # S1.5 (bounded, never all groups): the top series_top groups of the already-
    # sorted list gain a windowed rate + daily series, over the SAME deduped id set
    # their headline total used (group_ids_by_sgid) — never a fresh, inconsistent
    # resolution.
    if series_top > 0:
        from datetime import date as _date

        from src.analytics.supergroup_stats import (
            rates_and_series,
            series_window,
            undated_blocks,
        )

        # ONE `today` for the series, its window and the rate — a second call to
        # date.today() a millisecond later can land on the next day, and then the
        # axis and the points it holds describe different windows (PRH-31).
        today = _date.today()
        sparkline_groups = out[:series_top]
        # Row 474: one windowed read serves every sparkline's undated mark (it was two reads per group).
        marks = undated_blocks(
            db, [group_ids_by_sgid.get(cast(int, e["id"]), set()) for e in sparkline_groups], days=window_days, today=today
        )
        # Row 490: one read serves every sparkline's rate and daily series (it was three reads per group).
        figures = rates_and_series(
            db,
            [group_ids_by_sgid.get(cast(int, e["id"]), set()) for e in sparkline_groups],
            window_days=window_days,
            baseline_days=baseline_days,
            today=today,
        )
        for entry, undated_mark, (rate, series) in zip(sparkline_groups, marks, figures, strict=True):
            entry["rate"] = rate
            entry["series"] = series
            # The axis the sparkline is drawn on. Without it the renderer places
            # points by INDEX and a series that omits its zero days shows day 1 and
            # day 5 adjacent — a run where there was a gap.
            entry["series_window"] = series_window(window_days, today=today)
            # Row 466 (R853): how many of the articles behind this sparkline are drawn at their collection date.
            entry["undated"] = undated_mark

    # Honesty envelope over the maintained counters the super-group totals read (Slice
    # 2). ADDITIVE: a new `counts` key only. Disclosed `exact` when the counters were
    # reconciled within the freshness window, else `estimated` (may have drifted).
    from src.analytics.store import counter_envelope

    return {
        "count": len(out),
        "supergroups": out,
        "counts": counter_envelope(db).to_dict(),
        "method": (
            "Each group's mentions total is the DEDUPED union of every member's "
            "resolved keyword ids (a keyword covered by two members of the same "
            "group counts once, never twice)."
        ),
        "caveat": (
            "A group's total can be dominated by one member (see 'dominance') and "
            "a member can legitimately sit in more than one group (see a member's "
            "'also_in') — both are disclosed, never silently summed as if exclusive. "
            "Counts only, no composite score."
        ),
    }


@router.get("/supergroup-articles")
def insights_supergroup_articles(
    group_id: int = Query(..., description="a super-group id from /api/insights/supergroups"),
    cap: int = Query(4000, ge=1, le=20000),
    db: Session = Depends(get_db),
) -> dict:
    """The article set BEHIND a super-group's own headline numbers — ONE resolver.

    THE DEFECT THIS CLOSES (recorded 2026-09-09 as measured-latent, reproduced and
    fixed here). The Observatory's drill-through resolved a galaxy's membership in
    the BROWSER: it read each member's ``normalized`` term plus a ring member's
    cross-language surface forms and handed those STRINGS to ``corpus-algebra``,
    which matches ``Keyword.normalized_term`` literally. The galaxy's own numbers
    come from :func:`resolve_member_keyword_ids`, which additionally resolves a
    FAMILY member's ``canonical_key`` variants. So the ranked table and the set its
    click opened were computed by two different resolvers, and they can disagree.

    Constructed on a two-article corpus: a family member ``boeing`` beside a keyword
    ``boeing's``. The resolver returns both keyword ids and the galaxy's headline
    counts 8 mentions across both articles; the term path returned one article. The
    table said two, the click opened one — exactly the class audit §4.3 is about,
    which is why it is fixed rather than left disclosed.

    Measured on the live corpus 2026-09-09 the two AGREED on every super-group,
    because every member there is a ring member and the family branch never fires.
    That is what made it latent, not what made it safe: a corpus with family members
    is an ordinary corpus.

    Bounded, and the bound is REPORTED: at ``cap`` distinct articles the answer is a
    true SUBSET (it may be missing members) and never a set with a fabricated one --
    the same convention ``corpus_algebra`` states. A group whose membership resolves
    to no keyword at all returns ``keyword_ids: 0``, which the caller reads as
    "cannot be resolved" rather than as an empty corpus.
    """
    from src.analytics.supergroup_stats import (
        _chunks,
        distinct_ids,
        resolve_member_keyword_ids,
    )
    from src.database.derived_views import KeywordMentionRead
    from src.database.models import KeywordSuperGroup

    sg = db.query(KeywordSuperGroup).filter(KeywordSuperGroup.id == group_id).one_or_none()
    if sg is None:
        raise HTTPException(status_code=404, detail=f"no super-group with id {group_id}")

    member_rows = [(m.normalized_term, m.ring_id) for m in sg.members]
    keyword_ids = distinct_ids(resolve_member_keyword_ids(db, member_rows))

    found: set[int] = set()
    for chunk in _chunks(sorted(keyword_ids)):
        for (aid,) in (
            db.query(KeywordMentionRead.article_id)
            .filter(KeywordMentionRead.keyword_id.in_(chunk), not_a_stand_in_article_id(KeywordMentionRead.article_id))
            .distinct()
            .all()
        ):
            found.add(int(aid))
    # Capped AFTER the whole set is known, so the bound takes a deterministic prefix
    # rather than whichever chunk happened to fill it first.
    ordered = sorted(found)
    bounded = len(ordered) > int(cap)
    article_ids = ordered[: int(cap)]

    return {
        "group_id": sg.id,
        "name": sg.name,
        "members": len(member_rows),
        "keyword_ids": len(keyword_ids),
        "article_ids": article_ids,
        "n_articles": len(article_ids),
        "total_articles": len(ordered),
        "bounded": bounded,
        "method": (
            "The group's members resolved to their DEDUPED keyword-id set by the same "
            "resolver the group's own totals use (a ring member matches every one of "
            "the ring's cross-language terms; a family member also matches its "
            "canonical-key variants), then the distinct articles those keywords are "
            "mentioned in."
        ),
        "caveat": (
            "Counts only, never a score. MEMBERSHIP here is resolved by the same "
            "function the group's own totals use, so the ranked table and this set "
            "cannot disagree about WHICH keywords the group holds. The table's "
            "mention and article COUNTS are a separate matter: they read the "
            "denormalised keyword counters maintained at index time, and their "
            "freshness travels with that payload's own envelope. A bounded result "
            "is a true subset — it may be missing members, never carrying an "
            "invented one."
        ),
    }


@router.get("/supergroups/redundant-members")
def supergroup_redundant_members(db: Session = Depends(get_db)) -> dict:
    """S4.1: plain family members that are fully redundant with a ring already in
    the same group — the legacy-residue pattern the field export flagged (e.g. a
    plain "ai" member beside the covering "artificial-intelligence" ring). A
    REPORT only; the maintainer reviews each row and removes it (or not) via the
    existing member-remove action — never an automated purge."""
    from src.analytics.supergroup_stats import (
        REDUNDANT_MEMBER_METHOD,
        find_redundant_family_members,
    )

    items = find_redundant_family_members(db)
    return {"items": items, "count": len(items), "method": REDUNDANT_MEMBER_METHOD}


@router.get("/rings")
def list_rings() -> dict:
    """The cross-language equivalence rings (curated + Wikidata-generated), so the UI
    can show them and pick one to add to a super-group (the super-ring model). Read-only;
    rings come from the config files, not the corpus — no DB."""
    from src.analytics.equivalence import load_rings

    rings: list[dict[str, Any]] = [
        {
            "id": r.id,
            "members": [f"{lg}:{t}" for lg, t in r.members],
            "languages": sorted({lg for lg, _ in r.members}),
            "size": len(r.members),
        }
        for r in load_rings()
    ]
    rings.sort(key=lambda x: (-len(x["languages"]), x["id"]))
    return {"count": len(rings), "rings": rings}


@router.post("/supergroups")
def create_supergroup(body: SuperGroupCreate, db: Session = Depends(get_db)) -> dict:
    """Create a named super-group (the umbrella; members are added separately)."""
    from src.database.models import KeywordSuperGroup

    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required.")
    if db.query(KeywordSuperGroup).filter_by(name=name).first():
        raise HTTPException(status_code=409, detail=f"A super-group named {name!r} already exists.")
    sg = KeywordSuperGroup(name=name, color=(body.color or None))
    db.add(sg)
    db.commit()
    from src.analytics.supergroup_index import invalidate as _invalidate_sg_index

    _invalidate_sg_index()  # S3: the keyword->super-group reverse lookup is stale now
    return {"id": sg.id, "name": sg.name, "color": sg.color}


@router.delete("/supergroups/{sg_id}")
def delete_supergroup(sg_id: int, db: Session = Depends(get_db)) -> dict:
    """Delete a super-group (its memberships cascade; keyword data is untouched)."""
    sg = _get_supergroup(db, sg_id)
    db.delete(sg)
    db.commit()
    from src.analytics.supergroup_index import invalidate as _invalidate_sg_index

    _invalidate_sg_index()
    return {"deleted": sg_id}


@router.post("/supergroups/{sg_id}/members")
def add_supergroup_members(
    sg_id: int, body: SuperGroupMembers, db: Session = Depends(get_db)
) -> dict:
    """Assign families (by normalized term) and/or RINGS (by ring id) to a super-group.

    Idempotent. A ring member makes the super-group cross-language (the super-ring
    model); unknown ring ids are rejected (400)."""
    from src.analytics.equivalence import ring_meta
    from src.database.models import KeywordSuperGroupMember

    sg = _get_supergroup(db, sg_id)
    existing = {m.normalized_term for m in sg.members}
    added = []
    for raw in body.normalized:
        n = _n(raw)
        if n and n not in existing:
            db.add(KeywordSuperGroupMember(supergroup_id=sg.id, normalized_term=n))
            existing.add(n)
            added.append(n)
    for raw in body.rings:
        rid = (raw or "").strip()
        if not rid or rid in existing:
            continue
        if ring_meta(rid) is None:
            raise HTTPException(status_code=400, detail=f"unknown ring {rid!r}")
        db.add(KeywordSuperGroupMember(supergroup_id=sg.id, normalized_term=rid, ring_id=rid))
        existing.add(rid)
        added.append(rid)
    db.commit()
    from src.analytics.supergroup_index import invalidate as _invalidate_sg_index

    _invalidate_sg_index()
    return {"supergroup": sg.id, "added": added, "members": sorted(existing)}


@router.delete("/supergroups/{sg_id}/members")
def remove_supergroup_member(sg_id: int, normalized: str, db: Session = Depends(get_db)) -> dict:
    """Remove one family from a super-group."""
    from src.database.models import KeywordSuperGroupMember

    _get_supergroup(db, sg_id)
    n = _n(normalized)
    deleted = (
        db.query(KeywordSuperGroupMember).filter_by(supergroup_id=sg_id, normalized_term=n).delete()
    )
    db.commit()
    from src.analytics.supergroup_index import invalidate as _invalidate_sg_index

    _invalidate_sg_index()
    return {"supergroup": sg_id, "removed": n, "deleted": int(deleted)}


@router.get("/graph")
@_window_noted
def insights_graph(
    level: str = Query("keyword", description="keyword | family | supergroup"),
    term: str | None = Query(None, description="seed term (keyword level only)"),
    article_ids: str | None = Query(
        None, description="explicit article-id set → a radial keyword map over that "
        "exact selection (the reader / analysis 'corpus of 1+'); overrides term/level"
    ),
    expand: Annotated[
        bool,
        Query(
            description="cross-language: search the concept in every language its ring "
            "covers (Q501). false = only the words you typed."
        ),
    ] = True,
    ui_lang: Annotated[
        str | None,
        Query(description="the reader's own locale; only ever NARROWS an ambiguous term"),
    ] = None,
    sense: Annotated[
        list[str] | None,
        Query(description="term:ring_id — the reader's own sense pick, repeatable (Q504)"),
    ] = None,
    literal_cap: Annotated[
        bool,
        Query(
            description="Q503: cap the cross-language fan-out at 40 forms, most frequent "
            "first. false = search every form the concept has."
        ),
    ] = True,
    query: str | None = Query(None, description="analysis-window search scope (same as corpus-keywords)"),
    source: str | None = Query(None, description="analysis-window source-domain scope"),
    language: str | None = Query(None, description="analysis-window language scope"),
    start_date: str | None = Query(None, description="analysis-window search start (YYYY-MM-DD)"),
    end_date: str | None = Query(None, description="analysis-window search end (YYYY-MM-DD)"),
    tags: str | None = Query(None, description="analysis-window source-tag scope"),
    hops: int = Query(2, ge=1, le=2),
    days: int | None = Query(None, ge=1, le=3650, description="window: last N days"),
    start: str | None = Query(None, description="window start (YYYY-MM-DD)"),
    end: str | None = Query(None, description="window end (YYYY-MM-DD)"),
    cap: int = Query(1000, ge=1, le=5000),
    target_lang: str | None = Query(
        None, description="label language for an article-set map's nodes (M7); UI locale"
    ),
    adv: AdvancedSearch = Depends(advanced_search_params),
    db: Session = Depends(get_db),
) -> dict:
    """The layered keyword graph (maintainer-ruled 2026-06-10): a keyword with
    its relatives AND its relatives' relatives (two hops); zoom out to keyword
    FAMILIES; zoom out again to curated SUPER-GROUPS. Every edge is real
    article co-occurrence with the method stated per level.

    With ``article_ids`` — OR any analysis-window search scope (``query``/``source``/
    ``language``/``start_date``/``end_date``/``tags``, the same params every sibling
    analysis-window endpoint accepts) — it instead returns a RADIAL keyword map over
    exactly that corpus: the reader's Mindmap tab (article = corpus of 1), the analysis
    window's mindmap subtab seeded by an exact article set, AND an analysis window
    seeded by a typed query (an-mindmap-wrong-corpus-scope, P1: this endpoint used to
    have no way to scope a term-seeded graph by anything but an explicit article_ids
    set, so a query-seeded analysis silently got the WHOLE corpus's graph instead of
    its own matched set). Any of these scope params takes precedence over the plain
    corpus-wide term/level exploration below (the Insights tab's own "explore this term
    everywhere" use of this same endpoint, which passes none of them)."""
    if article_ids or query or source or language or start_date or end_date or tags:
        _capped: dict = {}  # R864, row 511
        _files: list = []  # R826 stage 4f part 3b: the map's keywords are counted in every corpus file
        ids, _total = _resolve_corpus(
            db, article_ids, capped=_capped, query=query, source=source, start_date=start_date,
            end_date=end_date, language=language, tags=tags, cap=cap,
            expand=expand, ui_lang=ui_lang, sense=sense,
            literal_cap=-1 if literal_cap else None, adv=adv, files_out=_files)
        ids, _not_yet = split_not_screened(db, ids)  # R830 group D: the mind map is a figure, queued results stay out
        # Cache by the exact id set so re-opening the same analysis mindmap is instant --
        # and by the label language, whose translations the nodes now carry (M7).
        _tl = _tlang(target_lang)
        _f = _files[0] if _files else None

        def _graph() -> dict:
            out = rm.article_graph(db, article_ids=ids, target_lang=_tl, files=_f)
            if _f is not None and _f.missed and isinstance(out, dict):
                # a segment the keyword read could not reach: a lower bound, never cached (``_cached``)
                out["segments_not_read"] = len(_f.missed)
            return out

        # Which file each segment id was read from: one id list can name a segment's article or a shared-file row at the
        # same id (a query follows the list it came from), and the two are different maps.
        _in_segs = ",".join(f"{i}:{_f.where[i]}" for i in sorted(ids) if i in _f.where) if _f is not None else ""
        graph = _deadlined(
            db, _ckey("graph-articles", ids=",".join(map(str, ids)), tl=_tl, **({"files": _in_segs} if _in_segs else {})),
            _graph,
            on_timeout=lambda exc: _graph_degraded(exc, level="article", n_articles=len(ids)),
            segments_in_key=True,  # R826 stage 4f part 3b: read over every file
        )
        # A segment the corpus resolution could not read (or a file left out of a query) says so too (a copy: shared cache).
        _flags = {k: v for k, v in total_flags(_capped).items() if k in ("segments_not_read", "segments_not_covered")}
        if _flags and isinstance(graph, dict):
            graph = {**graph, **{k: max(int(v), int(graph.get(k, 0) or 0)) for k, v in _flags.items()}}
        # Say how many results the map left out, so a corpus still queued for screening does not
        # read as one with too few keywords (a copy: the cached graph is shared across callers).
        if _not_yet and isinstance(graph, dict):
            graph = {**graph, "not_counted_yet": _not_yet}
        if isinstance(graph, dict):  # R832: the map's keywords come from the re-index (a copy: the cached graph is shared)
            graph = with_not_analysed(dict(graph), db, ids)
        return graph
    if level not in ("keyword", "family", "supergroup"):
        raise HTTPException(status_code=400, detail="level must be keyword|family|supergroup")
    if level == "keyword" and not (term or "").strip():
        raise HTTPException(status_code=400, detail="keyword level needs ?term=")
    from datetime import date as _date

    def _parse(d):
        try:
            return _date.fromisoformat(d) if d else None
        except ValueError:
            raise HTTPException(status_code=400, detail=f"bad date: {d!r}") from None

    # The label language is part of the key: the nodes carry translations INTO it (M-3/M-5).
    _gtl = _tlang(target_lang)
    key = _ckey("graph", level=level, term=term, hops=hops, days=days, start=start, end=end, tl=_gtl)
    # The keyword build is BOUNDED (bounded fan-out + per-term article sample + a soft
    # wall-clock budget that returns the hop-1 graph if hop-2 would overrun) so it finishes
    # in a few seconds regardless of corpus size; the hard deadline + degraded fallback are
    # the last-resort net so a pathological corpus degrades to a message, NEVER a 60s->503.
    return _deadlined(
        db, key,
        lambda: rm.layered_graph(
            db, level=level, term=term, hops=hops, days=days,
            start=_parse(start), end=_parse(end), time_budget_s=_graph_budget_s(),
            target_lang=_gtl,
        ),
        on_timeout=lambda exc: _graph_degraded(exc, level=level, term=term),
    )


# --- Keyword tags (Item AC): explore + user curation of type/topic tags -------- #
#
# Tags are LABELLED ASSERTIONS along two axes (a semantic ``type`` and a ``topic``),
# never ground truth and never a score. A curated baseline applies them at index
# time (source="baseline"); these endpoints let the user explore them and add/remove
# their OWN (source="user"), fully reversible. Nothing in the keyword store is
# rewritten. See src/analytics/baseline.py + docs/design/KEYWORD_BASELINE_AND_MANAGEMENT.md.

_TAG_AXES = ("type", "topic")


class TagBody(BaseModel):
    normalized: str
    axis: str
    tag: str


def _norm_tag(axis: str | None, tag: str | None) -> tuple[str, str]:
    """Validate + normalise a (axis, tag) pair (lowercased, bounded). Raises 400."""
    ax = (axis or "").strip().lower()
    tg = " ".join((tag or "").split()).lower()
    if ax not in _TAG_AXES:
        raise HTTPException(status_code=400, detail=f"axis must be one of {list(_TAG_AXES)}")
    if not tg:
        raise HTTPException(status_code=400, detail="tag is required")
    if len(tg) > 64:
        raise HTTPException(status_code=400, detail="tag too long (max 64)")
    return ax, tg


@router.get("/keyword-tags")
def keyword_tags(normalized: str = Query(...), db: Session = Depends(get_db)) -> dict:
    """One keyword's tags, grouped by axis, with per-tag source provenance.

    Read-only; labels only, never a score. The ``sources`` map keys are
    ``"axis:tag"`` → ``"baseline"`` | ``"user"`` so the UI can show provenance."""
    from src.analytics.store import tags_for_keyword
    from src.database.models import Keyword, KeywordTag

    norm = _n(normalized)
    kw = db.query(Keyword).filter_by(normalized_term=norm).first()
    sources: dict[str, str] = {}
    if kw is not None:
        for r in db.query(KeywordTag).filter_by(keyword_id=kw.id):
            sources[f"{r.axis}:{r.tag}"] = r.source
    return {"normalized": norm, "tags": tags_for_keyword(db, norm), "sources": sources}


@router.post("/keyword-tags")
def add_keyword_tag(body: TagBody, db: Session = Depends(get_db)) -> dict:
    """Add a USER tag on a keyword (a labelled assertion; idempotent; reversible)."""
    from src.analytics.store import tags_for_keyword
    from src.database.models import Keyword, KeywordTag

    norm = _n(body.normalized)
    axis, tag = _norm_tag(body.axis, body.tag)
    kw = db.query(Keyword).filter_by(normalized_term=norm).first()
    if kw is None:
        raise HTTPException(status_code=404, detail="unknown keyword")
    exists = (
        db.query(KeywordTag).filter_by(keyword_id=kw.id, axis=axis, tag=tag, source="user").first()
    )
    if exists is None:
        db.add(KeywordTag(keyword_id=kw.id, axis=axis, tag=tag, source="user"))
        db.commit()
    return {"normalized": norm, "tags": tags_for_keyword(db, norm)}


@router.post("/keyword-tags/remove")
def remove_keyword_tag(body: TagBody, db: Session = Depends(get_db)) -> dict:
    """Remove a tag from a keyword (local curation — any source). Reversible by
    re-adding; a removed baseline tag is NOT re-applied (tagging is forward-only)."""
    from src.analytics.store import tags_for_keyword
    from src.database.models import Keyword, KeywordTag

    norm = _n(body.normalized)
    axis, tag = _norm_tag(body.axis, body.tag)
    kw = db.query(Keyword).filter_by(normalized_term=norm).first()
    if kw is not None:
        db.query(KeywordTag).filter_by(keyword_id=kw.id, axis=axis, tag=tag).delete()
        db.commit()
    return {"normalized": norm, "tags": tags_for_keyword(db, norm)}


@router.get("/keyword-tags/facets")
def keyword_tag_facets(db: Session = Depends(get_db)) -> dict:
    """Distinct tags per axis with DISTINCT-keyword counts — the explore filter.

    Counts only, no score. Empty axes are still listed so the UI is stable."""
    from sqlalchemy import func

    from src.database.models import KeywordTag

    rows = (
        db.query(
            KeywordTag.axis, KeywordTag.tag, func.count(func.distinct(KeywordTag.keyword_id))
        )
        .group_by(KeywordTag.axis, KeywordTag.tag)
        .all()
    )
    facets: dict[str, list[dict]] = {a: [] for a in _TAG_AXES}
    for axis, tag, n in rows:
        facets.setdefault(axis, []).append({"tag": tag, "keywords": int(n or 0)})
    for a in facets:
        facets[a].sort(key=lambda x: (-x["keywords"], x["tag"]))
    return {"axes": list(_TAG_AXES), "facets": facets}


@router.get("/keyword-tags/keywords")
def keywords_by_tag(
    axis: str = Query(...),
    tag: str = Query(...),
    limit: int = Query(100, ge=1, le=1000),
    db: Session = Depends(get_db),
) -> dict:
    """Keywords carrying a given (axis, tag), with mention/article counts + source.

    The explore view's main query. Ordered by article spread then mentions; counts
    only, never a score."""
    from sqlalchemy import func

    from src.database.derived_views import KeywordMentionRead
    from src.database.models import Keyword, KeywordTag

    ax, tg = _norm_tag(axis, tag)

    def _compute() -> dict:
        # ONE ROW PER KEYWORD, and the counts measured without the tag join.
        #
        # This grouped by ``(Keyword.id, KeywordTag.source)``, so a keyword carrying the
        # SAME (axis, tag) from both the baseline pass and the operator came back TWICE --
        # a visibly duplicated row in the explorer. That state is reachable (``add_keyword_tag``
        # only de-duplicates within ``source="user"``, so adding a tag the baseline already
        # asserts writes a second row) and the per-keyword tag editor makes it easy to reach.
        # Grouping by keyword alone would have been worse than the duplicate: two tag rows
        # FAN OUT the outer join to mentions, doubling ``sum(count)``. So the matching
        # keywords are selected as a DISTINCT id subquery and the mention aggregate is taken
        # against that, with no tag table in the aggregating query at all.
        matching = (
            db.query(KeywordTag.keyword_id)
            .filter(KeywordTag.axis == ax, KeywordTag.tag == tg)
            .distinct()
            .subquery()
        )
        rows = (
            db.query(
                Keyword.id,
                Keyword.normalized_term,
                Keyword.term,
                Keyword.language,
                func.coalesce(func.sum(KeywordMentionRead.count), 0),
                func.count(func.distinct(KeywordMentionRead.article_id)),
            )
            .join(matching, matching.c.keyword_id == Keyword.id)
            .outerjoin(KeywordMentionRead, KeywordMentionRead.keyword_id == Keyword.id)
            .group_by(Keyword.id)
            .all()
        )
        # Who asserted it. Both can be true at once, and saying so is the honest answer:
        # a single value would have to pick a winner and would be reporting a choice as
        # a measurement.
        by_kw: dict[int, set[str]] = {}
        for kid, source in db.query(KeywordTag.keyword_id, KeywordTag.source).filter(
            KeywordTag.axis == ax, KeywordTag.tag == tg
        ):
            by_kw.setdefault(int(kid), set()).add(str(source))
        items: list[dict[str, Any]] = [
            {
                "normalized": norm,
                "term": term,
                "language": lang,
                "sources": sorted(by_kw.get(int(kid), set())),
                "source": "+".join(sorted(by_kw.get(int(kid), set()))),
                "mentions": int(m or 0),
                "articles": int(a or 0),
            }
            for kid, norm, term, lang, m, a in rows
        ]
        # Stoplisted words are hidden at read time like every other listing (R111 step T2).
        from src.analytics.queries import _hidden_predicate

        is_hidden = _hidden_predicate()
        items = [it for it in items if not is_hidden(it["normalized"])]
        items.sort(key=lambda x: (-x["articles"], -x["mentions"], x["normalized"]))
        return {"axis": ax, "tag": tg, "total": len(items), "keywords": items[:limit]}

    return _deadlined(db, _ckey("keyword-tags-keywords", axis=ax, tag=tg, limit=limit), _compute)


def _backfill_tags_worker(ctx, *, limit: int | None) -> dict:
    """Baseline-tag backfill off the request thread (field test Item 8 P1). A DB writer with
    no network; opaque to progress (it scans the keyword table internally), soft cancel."""
    from src.analytics.store import backfill_baseline_tags
    from src.database.session import session_scope

    with session_scope() as db:
        return backfill_baseline_tags(db, limit=limit)


_TAGS_BACKFILL_JOB = register_job(
    BackgroundJob(
        "keyword-tags-backfill", "Applying baseline keyword tags", _backfill_tags_worker,
        is_writer=True,
    )
)


@router.post("/keyword-tags/backfill")
def backfill_keyword_tags(limit: int = Query(0, ge=0, le=500000)) -> dict:
    """Apply curated baseline tags to EXISTING keywords (the retroactive pass) as a
    BACKGROUND JOB — it scans the whole keyword table (~1 min at 60K articles), so it must
    not run synchronously in the request (field test 2026-07-08, Item 8 P1). Tagging at
    ingest is forward-only, so a pre-existing corpus has no baseline tags until this runs.
    Idempotent; counts only, never invents a tag. ``limit=0`` = all. Poll
    ``/keyword-tags/backfill/status`` or the task manager for the result."""
    try:
        return {"started": True, "job": _TAGS_BACKFILL_JOB.start(limit=(limit or None))}
    except RuntimeError:
        return {"started": False, "job": _TAGS_BACKFILL_JOB.status()}


@router.get("/keyword-tags/backfill/status")
def backfill_keyword_tags_status() -> dict:
    """Live status of the background baseline-tag backfill (state/result/error)."""
    return _TAGS_BACKFILL_JOB.status()


# ===== S04-06 S6: the consented in-app Wikidata ring load (Q406 = b) ======= //
# Three endpoints, and the shape of them is the ruling. The GAP is local and free, so it
# is readable without consent; the LOAD egresses, so it passes the ONE network consent in
# the UI (invariant #14) and refuses here as well -- because a caller that never opened
# the UI must meet the same refusal, which is the lesson #14f recorded when OpenTimestamps
# had a gated button in front of an ungated endpoint.


def _ring_load_worker(ctx, *, limit: int = 20, languages: list[str] | None = None) -> dict:
    from src.analytics import ring_loader as rl
    from src.database.session import session_scope

    with session_scope() as db:
        cands = rl.gap_candidates(db, limit=limit, languages=languages)
    ctx.set_progress(done=0, total=len(cands), detail="starting")

    def _progress(i: int, total: int, term: str) -> None:
        # The TERM, not a URL: the task manager shows what the app is working on, and a
        # Wikidata query string on a progress line is plumbing (invariant #8).
        ctx.set_progress(done=i, total=total, detail=term)

    return rl.load_rings_from_wikidata(
        cands, should_stop=lambda: ctx.stopping, progress=_progress,
    )


# cancellable=True is HONEST here: the worker checks ctx.stopping between candidates AND
# inside the 10 s rate wait, so Cancel stops within a quarter-second rather than leaving
# the operator watching a dead button for ten (the no-theater rule for cancel buttons).
#: NOT A WRITER in the database sense (``is_writer=False``, the ``bulletin`` precedent):
#: the only writes are the local ring YAML on disk and the job's own state (the worker's
#: one session reads the keyword index and writes nothing). The flag's only consumer is
#: ``offline_maintenance.yield_reason``, which skips the whole maintenance window (orphan
#: prune, counter and language reconcile, incremental vacuum, hourly snapshot) while a
#: flagged job runs; claiming it would hold that window off for a contention that does
#: not exist.
_RING_LOAD_JOB = register_job(
    BackgroundJob(
        "wikidata-rings", "Loading keyword translations from Wikidata", _ring_load_worker,
        is_writer=False, cancellable=True,
    )
)


@router.get("/ring-gaps")
def ring_gaps(languages: str = Query("", max_length=200)) -> dict:
    """What a ring load WOULD ask for — computed locally, with NO network call.

    Not gated by the network consent, and that is a deliberate reading of invariant #14e
    rather than an omission: #14e gates every estimate that runs before an action BECAUSE
    those egress first ("Estimate size" fired a live HEAD). This one reads the keyword
    index and the ring files off this machine, so gating it would ask an operator to
    consent to a network call nobody is going to make. The payload says so in its own
    method string, where a reader can check the claim.
    """
    from src.analytics.ring_loader import gap_summary
    from src.database.session import session_scope

    want = [x for x in (languages or "").replace(",", " ").split() if x] or None
    with session_scope() as db:
        out = gap_summary(db, languages=want)
        # Row 422 P6: candidates are chosen by the maintained article counters, so their basis travels. A basis that
        # cannot be read leaves the preview as it was rather than failing it.
        try:
            return _with_counter_basis(db, out)
        except Exception as exc:  # noqa: BLE001 - the preview never fails on its disclosure
            log_failure(_LOG, "ring gaps: counter envelope not read", exc, level=logging.INFO)
            return out


@router.post("/ring-load")
def ring_load(
    limit: int = Query(20, ge=1, le=500),
    languages: str = Query("", max_length=200),
) -> dict:
    """Load rings from Wikidata for the worst-covered keywords (Q406 = b, Q408 = a).

    EGRESSES to ``www.wikidata.org`` at one request per 10 seconds (R8), through the
    guarded fetch path, and refuses up front under airplane mode with a 409 that NAMES
    the kill switch — never a generic failure that would send an operator looking at
    Wikidata for their own setting (invariant #14e's corollary).
    """
    from src.ingest import kill_switch_active
    from src.ingest.fetch_verdict import NETWORK_REFUSED

    if kill_switch_active():
        raise HTTPException(
            status_code=409,
            detail=NETWORK_REFUSED,
        )
    want = [x for x in (languages or "").replace(",", " ").split() if x] or None
    try:
        return {"started": True, "job": _RING_LOAD_JOB.start(limit=limit, languages=want)}
    except RuntimeError:
        # Already running: return the live status rather than 409, so the button is
        # idempotent and a double click never reads as an error.
        return {"started": False, "job": _RING_LOAD_JOB.status()}


@router.get("/ring-load/status")
def ring_load_status() -> dict:
    """Live status of the background Wikidata ring load (state/progress/result/error)."""
    return _RING_LOAD_JOB.status()


# ===== Figure endpoints (the GUI visualization plan §7) ==================== //
# Read-only chartable aggregates. Each returns the rows plus the method/caveat/n the
# frontend's figMeta panel renders verbatim, so "every displayed figure carries its
# method, its caveat and its n" is satisfied by the PAYLOAD rather than by each call
# site remembering to add it. All three go through _deadlined for the same reason
# every other aggregate here does: on a large encrypted corpus an ungated whole-table
# scan is the request death-spiral (field test 2026-07-08, Item 8).


@router.get("/figures/quarantine-composition")
def figures_quarantine_composition(
    limit: int = Query(40, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict:
    """C1 — how many articles each quarantine reason condemned, per criteria version."""
    from src.analytics.figures import quarantine_composition

    key = _ckey("fig-quarantine", limit=limit)
    return _deadlined(db, key, lambda: quarantine_composition(db, limit=limit))


@router.get("/figures/sentiment-measurability")
def figures_sentiment_measurability(
    limit: int = Query(24, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    """C2 — per language, how many articles carry a tone measurement and how many do not.

    The point of the figure is the SECOND number: tone is English-only, so most of a
    multilingual corpus is unmeasured, and until now nothing said so on screen.
    """
    from src.analytics.figures import sentiment_measurability

    key = _ckey("fig-sentiment-measurability", limit=limit)
    return _deadlined(db, key, lambda: sentiment_measurability(db, limit=limit))


@router.get("/figures/source-concentration")
def figures_source_concentration(
    limit: int = Query(400, ge=2, le=5000),
    db: Session = Depends(get_db),
) -> dict:
    """C5 — the Lorenz curve of how unequally the corpus draws on its sources, plus Gini."""
    from src.analytics.figures import source_concentration

    key = _ckey("fig-source-concentration", limit=limit)
    return _deadlined(db, key, lambda: source_concentration(db, limit=limit))


@router.get("/figures/article-length")
def figures_article_length(
    min_n: int = Query(1, ge=1, le=100000),
    db: Session = Depends(get_db),
) -> dict:
    """C4 — the article word-count distribution over labelled ranges, per language.

    A FULL articles scan (src/analytics/article_length.py iterates every row), so the
    frontend must put this behind an explicit action rather than a tab-select
    autoload. Deadlined like every other whole-corpus read here.
    """
    from src.analytics.figures import article_length_distribution

    key = _ckey("fig-article-length", min_n=min_n)
    return _deadlined(db, key, lambda: article_length_distribution(db, min_n=min_n))
