"""
Scrape execution + the in-app background scheduler.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Two layers, kept separate so the work is testable without timing or threads:

  * :func:`run_scrape_once` -- a pure, synchronous pass over the enabled sources
    (RSS feeds or a bounded recursive crawl, per the settings), returning an
    aggregated tally. No threads, no globals: hand it a session + fetcher.
  * :class:`BackgroundScheduler` -- a single daemon thread that calls the runner
    on an interval, with explicit start/stop and a non-overlapping "run now".
    All time/work is injectable so tests drive it deterministically.

Everything still flows through the one ethical fetch path, so periodic scraping
is exactly as robots-respecting and rate-limited as a manual ingest.
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from src.database import damage, pool_watch
from src.database.query import capped
from src.ingest import transport_stopped
from src.ingest.tor_throughput import KindLadder
from src.monitoring.secret_scrub import log_failure
from src.scheduler import storage_guard
from src.scheduler.settings import SchedulerSettings, load_settings

_LOG = logging.getLogger(__name__)


def _ledger_collection(running: bool, **fields: object) -> None:
    """One ``collection`` event on the session ledger. Best-effort and silent: the
    ledger explains the loop, it must never be able to stop it."""
    try:
        from src.monitoring.session_history import record_event

        record_event("collection", running=bool(running),
                     **{k: v for k, v in fields.items() if v is not None})
    except Exception as exc:  # noqa: BLE001 - an instrument never breaks the thing it measures
        log_failure(_LOG, "session ledger: collection event failed", exc, level=logging.DEBUG)


def _activity(action: str, result: object = None, settings: object = None) -> None:
    """One entry on the Activity Ledger (S05-09 S5): what the app just did on its own.
    Best-effort and silent, like the session ledger above: it explains the loop, it
    must never be able to stop it. A step that is switched off (``enabled: False``)
    did not act, so it writes nothing."""
    if isinstance(result, dict) and result.get("enabled") is False:
        return
    try:
        from src.monitoring import activity_ledger

        activity_ledger.record(action, result, settings)
    except Exception as exc:  # noqa: BLE001 - an instrument never breaks the thing it measures
        log_failure(_LOG, f"activity ledger: {action} not recorded", exc, level=logging.DEBUG)


def _tail_phase(name: str, *, pass_id: str | None = None):
    """Record one pass-tail step in the phase journal (S0.5), or do nothing.

    Wrapped so a journal fault can NEVER break a pass: an instrument that can take
    the thing it observes down with it is a second failure layered on the first."""
    try:
        from src.scheduler.pass_journal import phase

        return phase(name, pass_id=pass_id)
    except Exception:  # noqa: BLE001 - the journal is best-effort, always
        from contextlib import nullcontext

        return nullcontext()


def _drain_owed_custody() -> dict | None:
    """Write the custody entries earlier ingest failures owe (CUST-1), or do nothing.
    Never raises: a pass tail that a custody fault could break would be a second failure
    layered on the first."""
    try:
        from src.custody.pending import drain_owed

        return drain_owed()
    except Exception as exc:  # noqa: BLE001 - the entries stay queued for the next pass
        log_failure(_LOG, "custody: owed entries not written at this pass end", exc, level=logging.DEBUG)
        return None


def _catch_up_source_counters() -> dict | None:
    """Recount the article counter of the sources that gained articles since the last count. Never raises."""
    try:
        from src.analytics.store import catch_up_source_counters
        from src.database.session import session_scope

        with session_scope() as session:
            return catch_up_source_counters(session)
    except Exception as exc:  # noqa: BLE001 - the idle reconcile still runs; the pass end goes on
        log_failure(_LOG, "source counters not caught up at this pass end", exc, level=logging.DEBUG)
        return None


def _tail_journal_trim() -> None:
    try:
        from src.scheduler.pass_journal import trim

        trim()
    except Exception as exc:  # noqa: BLE001 - housekeeping; the pass end goes on
        log_failure(_LOG, "pass journal could not be trimmed at this pass end", exc, level=logging.DEBUG)


# Inter-pass gap in CONTINUOUS mode: short enough that passes are effectively
# back-to-back (a real pass takes minutes), long enough to yield CPU and let a
# pathologically fast/empty pass (e.g. every feed answered 304) not hot-spin.
# Interruptible (Event.wait), so stop() still returns promptly.
_CONTINUOUS_GAP_S = 5.0

# A10 off-peak maintenance: the minimum interval between idle-window keyword
# maintenance runs (counter reconcile + orphan prune + language reconcile), so it
# does not fire on every 5 s continuous gap. Default 300 s; 0 = every idle window.
_MAINT_INTERVAL_S_DEFAULT = 300.0


def _maint_interval_s() -> float:
    """Min seconds between off-peak maintenance runs (OO_MAINT_INTERVAL_S)."""
    import os

    try:
        return max(0.0, float(os.getenv("OO_MAINT_INTERVAL_S", str(_MAINT_INTERVAL_S_DEFAULT))))
    except (TypeError, ValueError):
        return _MAINT_INTERVAL_S_DEFAULT


def _mem_reclaim_interval_s() -> float:
    """Min seconds between active memory reclaims WHILE collection is paused low on
    memory (OO_MEM_PAUSE_RECLAIM_S, default 30; 0 = reclaim on every poll)."""
    import os

    try:
        return max(0.0, float(os.getenv("OO_MEM_PAUSE_RECLAIM_S", "") or 30.0))
    except (TypeError, ValueError):
        return 30.0


# --------------------------------------------------------------------------- #
# Pass recycling (P0.3 E2, field event 2026-07-09): ONE continuous crawl pass
# ran 21.6 hours and accumulated per-pass memory until the kernel OOM-killer
# fired. A pass is therefore BOUNDED — in wall-clock (OO_PASS_BUDGET_MINUTES,
# default 60; 0 = unbounded, the old behaviour) and optionally in work
# (OO_PASS_MAX_SOURCES, default 0 = off). When the budget expires the pass ends
# CLEANLY: in-flight sources finish (politeness untouched, no thread is ever
# interrupted), the not-yet-started remainder is DEFERRED and runs FIRST next
# pass (ordering, never exclusion — no source starved), per-pass state is
# released (src/scheduler/hygiene), and continuous mode starts the next pass.
# --------------------------------------------------------------------------- #


def _env_pass_float(name: str, default: float) -> float:
    try:
        v = float(os.getenv(name, "") or default)
        return v if v >= 0 else default
    except (TypeError, ValueError):
        return default


def _pass_budget_s() -> float:
    """The per-pass wall-clock budget in seconds (0 disables recycling). Resolved via the
    power-profile knob (OO_PASS_BUDGET_MINUTES override, else the active profile; Optimized =
    60, byte-identical to today). Read PER PASS, so a profile switch is LIVE on the next pass."""
    from src.config.power_profiles import pass_budget_minutes

    return pass_budget_minutes() * 60.0


def _pass_max_sources() -> int:
    """Optional per-pass work cap (sources admitted); 0 = off."""
    return int(_env_pass_float("OO_PASS_MAX_SOURCES", 0.0))


# Source ids deferred at the last pass boundary, in their fair-rotation order.
# In-process state on purpose: a restart simply runs a fresh full pass (the
# rotation covers everyone over time); within a process the carryover
# guarantees a deferred source is FIRST in line, so recycling never starves.
_DEFER_LOCK = threading.Lock()
_DEFERRED_IDS: list[int] = []


def _record_deferred(ids: list[int]) -> None:
    with _DEFER_LOCK:
        _DEFERRED_IDS[:] = list(ids)


def _consume_deferred() -> list[int]:
    with _DEFER_LOCK:
        ids = list(_DEFERRED_IDS)
        _DEFERRED_IDS.clear()
        return ids


def deferred_carryover_count() -> int:
    """How many sources the last pass boundary deferred (status honesty)."""
    with _DEFER_LOCK:
        return len(_DEFERRED_IDS)


class _PassWindDown:
    """Decides when an in-flight pass stops taking NEW sources.

    Workers consult :meth:`admit` BEFORE starting a source — a cheap check
    (the guard's own mutex + this class's counter mutex, both leaf-level and
    held for nanoseconds), so nothing is ever interrupted mid-fetch. Reasons:
    ``"stopping"`` (an explicit stop was requested — checked FIRST, see below),
    ``"memory"`` (the RSS memory guard engaged — P0.3 E3:
    new work must never start under proven memory pressure),
    ``"storage_wal"`` / ``"storage_disk"`` (the storage guard engaged: the WAL is
    pinned past this machine's limit, or the drive is nearly full),
    ``"budget"`` (wall-clock budget expired), ``"work"`` (per-pass source cap
    reached). ``now`` is injectable for deterministic tests. Thread-safe.

    ``should_stop`` (field report 2026-07-29: importing while collecting was
    3-5x slower): ``BackgroundScheduler.stop()`` sets its event and joins with a
    10 s timeout, but a pass already inside a fetch had NO mid-pass stop check
    at all — it ran its whole remaining source list to completion, which over
    Tor is easily tens of minutes of full contention with the import that just
    asked it to stop. Consulting the stop event HERE makes the pause effective
    within one source instead of one pass.

    Deliberately still "stop admitting", never "abort in flight": an in-flight
    fetch finishes so per-host politeness and the robots contract are untouched,
    and the un-admitted remainder rides the SAME deferral path as a budget
    wind-down (``_record_deferred`` -> ``_consume_deferred`` runs them FIRST next
    pass), so an interrupted pass starves nobody. Ordering, never exclusion.
    """

    def __init__(
        self,
        *,
        budget_s: float,
        max_sources: int,
        now=time.monotonic,
        should_stop: Callable[[], bool] | None = None,
        fetcher: object = None,
    ) -> None:
        self._now = now
        self._deadline = (now() + budget_s) if budget_s > 0 else None
        self._max = max(0, int(max_sources))
        self._admitted = 0
        self._lock = threading.Lock()
        self._should_stop = should_stop
        self._fetcher = fetcher

    def admit(self) -> str | None:
        """None = process the next source; else the wind-down reason."""
        # Module-attribute access on purpose (memguard.memory_guard), so tests
        # can swap the singleton.
        from src.scheduler import memguard

        # An EXPLICIT stop outranks every other reason, and — like "memory" —
        # deliberately has NO forward-progress floor: when the operator (or an
        # exclusive import) has asked collection to stop, admitting "just one
        # more" source is the opposite of what was asked.
        if self._should_stop is not None:
            try:
                if self._should_stop():
                    return "stopping"
            except Exception as exc:  # noqa: BLE001 - a broken predicate must never wedge a pass
                log_failure(_LOG, "wind-down stop predicate raised; pass continues", exc, level=logging.DEBUG)
        # Row 1349: the pass's fetcher was built under a fetch mode that is no longer the one in force. It sends nothing more, so the
        # sources left wait for the next pass, which builds its own fetcher. No forward-progress floor, as for a stop.
        if transport_stopped(self._fetcher):
            return "transport"
        if memguard.memory_guard.engaged:
            return "memory"
        # The storage guard (WAL pinned past this machine's limit, or the drive nearly full):
        # likewise NO forward-progress floor -- one more source on a full drive is the failure
        # the guard exists to stop, and on a pinned WAL it is one more append to the file.
        _storage = storage_guard.storage_guard.admit()
        if _storage is not None:
            return f"storage_{_storage}"
        with self._lock:
            # Forward-progress floor (skeptic-hardened): a pathologically small
            # budget (an env typo) must never yield zero progress forever — the
            # FIRST source of a pass is always admitted; only the budget defers
            # after it. The memory reason above deliberately has NO floor (under
            # proven memory pressure zero new work is the point).
            if (
                self._deadline is not None
                and self._now() >= self._deadline
                and self._admitted > 0
            ):
                return "budget"
            if self._max and self._admitted >= self._max:
                return "work"
            self._admitted += 1
        return None


def round_robin_interleave(sources: list, *, rng: random.Random | None = None) -> list:
    """Reorder sources into a per-country round-robin: one source per country
    per round, country order shuffled each call, within-country order preserved
    (the incoming priority/id order).

    This breaks the volume bias of source-rich countries structurally — every
    country gets equal turns, not turns proportional to how many sources it has
    (maintainer 2026-06-11). Sources without a country share one "unknown"
    bucket. ``rng`` is injectable so tests are deterministic.
    """
    if not sources:
        return []
    chooser = rng or random
    buckets: dict[str, list] = {}
    for s in sources:
        key = (getattr(s, "country", None) or "").strip().lower() or "·unknown"
        buckets.setdefault(key, []).append(s)
    order = list(buckets.keys())
    chooser.shuffle(order)
    queues = [list(buckets[k]) for k in order]
    out: list = []
    while queues:
        # One full round: take the head of each still-nonempty country queue.
        out.extend(q.pop(0) for q in queues)
        queues = [q for q in queues if q]
    return out


def _source_lang(s) -> str:
    """A source's stratum LANGUAGE (the bucket stratified_interleave round-robins by);
    blank/missing share an '·unknown' bucket so they are never dropped."""
    return (getattr(s, "language", None) or "").strip().lower() or "·unknown"


def _source_tag(s) -> str:
    """A source's stratum TAG = its FIRST tag (a multi-tag source picks one
    representative); blank/missing share an '·untagged' bucket."""
    raw = getattr(s, "tags", None) or ""
    first = raw.split(",")[0].strip().lower() if raw else ""
    return first or "·untagged"


def _source_country(s) -> str:
    return (getattr(s, "country", None) or "").strip().lower()


def stratified_interleave(
    sources: list,
    *,
    rng: random.Random | None = None,
    country_priority: dict | None = None,
) -> list:
    """Order sources with TRUE per-pass randomness, fairly STRATIFIED by LANGUAGE
    then by SOURCE TAG (maintainer-ruled 2026-06-17 — supersedes the per-country
    round-robin for the default collection pass; AMENDED 2026-09-10, see below).

    EQUAL RATE, RANDOM PHASE. At every step the next source is drawn by picking
    UNIFORMLY among the languages that still have sources, then UNIFORMLY among that
    language's tags that still have sources, then taking the next member of that
    (language, tag) group (the group itself is shuffled). So at every instant every
    live language is equally likely to be served — no language and no topic-tag is
    over-represented merely by having more sources — while WHERE in the pass a given
    source lands is genuinely random. A source's stratum tag is its FIRST tag (a
    multi-tag source picks one representative); sources with no language / no tag share
    an "·unknown" / "·untagged" bucket so they are never dropped. Per-host politeness is
    unaffected (it lives in the fetcher's host lock); this only decides ORDER. ``rng``
    is injectable so tests are deterministic.

    **AMENDED 2026-09-10 (maintainer, after measuring several blank instances): the
    strict ROUND-ROBIN became this equal-rate DRAW.** The round-robin served each live
    language exactly once per round, which is the same equal rate — but it also fixed
    the PHASE: a language holding exactly one source could only ever be represented in
    round 1, so those sources led every pass on every machine. Measured on the 3,429-row
    catalogue (74 languages, 21 of them holding a single source): two independent
    instances shared 33 % of their first 100 sources, and a source alone in its language
    reached the first 100 with probability 1.00 against 0.001 for one of the 2,358
    English rows. Drawing at random keeps the equality (in expectation at every step,
    rather than exactly per round) and takes the phase with it. The cost is that a
    prefix is now balanced on average instead of exactly: over the first N slots a
    language's count is a draw around its fair share, not pinned to it. Ordering is
    still never exclusion — every source runs exactly once per pass, as before.

    ``country_priority`` (a ``{iso2: weight>0}`` dict, default OFF/None = byte-identical to
    the pure stratified order) applies the maintainer's bandwidth PRIORITY LADDER: it decides
    what runs FIRST under constrained bandwidth, NEVER what runs at all (ordering != exclusion).
    A STABLE sort by descending country weight lifts higher-priority countries earlier while
    preserving the fair language/tag interleave among equal-weight sources — every source
    still runs, an unlisted country just sorts at weight 0 (its existing fair position kept).
    """
    if not sources:
        return []
    chooser = rng or random

    by_lang: dict[str, dict[str, list]] = {}
    for s in sources:
        by_lang.setdefault(_source_lang(s), {}).setdefault(_source_tag(s), []).append(s)

    # One bucket of tag-groups per language. Each group is shuffled, so WHICH member
    # represents its stratum is random; the groups are stored reversed so taking the
    # next member is an O(1) ``pop()`` from the end.
    live: list[list[list]] = []
    for tag_map in by_lang.values():
        groups: list[list] = []
        for grp in tag_map.values():
            members = list(grp)
            chooser.shuffle(members)
            members.reverse()
            groups.append(members)
        live.append(groups)

    # The draw: a uniform language, then a uniform tag within it, until nothing is left.
    # An exhausted group/language is removed by swapping in the last element -- the draw
    # is uniform, so the order of these lists never matters, and removal stays O(1).
    out: list = []
    while live:
        li = chooser.randrange(len(live))
        groups = live[li]
        gi = chooser.randrange(len(groups))
        group = groups[gi]
        out.append(group.pop())
        if not group:
            groups[gi] = groups[-1]
            groups.pop()
            if not groups:
                live[li] = live[-1]
                live.pop()

    # Bandwidth priority ladder (opt-in): a STABLE sort by descending country weight lifts
    # prioritised countries to the front WITHOUT dropping anyone (unlisted = weight 0, its
    # fair position preserved by the stable sort). Empty/None = byte-identical (no sort).
    if country_priority:
        out.sort(key=lambda s: -float(country_priority.get(_source_country(s), 0.0)))
    return out


def _filter_due_feeds(session, sources: list) -> tuple[list, int]:
    """Split RSS sources into (due, backed_off_count) by their feed backoff state.

    A source is "backed off" (skipped THIS pass) when its FeedFetchState carries a
    ``skip_until`` deadline in the future — set after a 200 that served only
    duplicates (field log finding F). The cap on that deadline guarantees the feed
    becomes due again soon, so this is a transport de-churn, never an exclusion.

    Sources without a feed (no ``rss_url``) and sources with no/expired state are
    always due. One bulk query for the relevant states keeps this cheap. Any
    bookkeeping error degrades to "all due" — the backoff is only an optimisation.
    """
    from src.database.models import FeedFetchState
    from src.ingest.pipeline import feed_is_due

    try:
        feed_ids = [s.id for s in sources if getattr(s, "rss_url", None)]
        if not feed_ids:
            return sources, 0
        # ``skip_until`` is the one column ``feed_is_due`` reads: not the entity (the validators are the wide part). The entity load only filled
        # this session's identity map. The pool workers use sessions of their own; the sequential path runs ``_process_source`` on this session, where
        # ``session.get(FeedFetchState, ...)`` now issues its SELECT instead of being served from the map (``expire_on_commit`` refreshed those
        # entities after the first commit anyway, so the read is no staler). FeedFetchState has no relationship or load listener.
        states = {
            st.source_id: st
            for st in session.query(FeedFetchState.source_id, FeedFetchState.skip_until).filter(
                FeedFetchState.source_id.in_(feed_ids)
            )
        }
        due: list = []
        backed_off = 0
        for s in sources:
            if getattr(s, "rss_url", None) and not feed_is_due(states.get(s.id)):
                backed_off += 1
                continue
            due.append(s)
        return due, backed_off
    except Exception as exc:  # noqa: BLE001 - the backoff filter must never break a pass
        log_failure(_LOG, "feed backoff pre-filter failed; treating all feeds as due", exc, level=logging.DEBUG)
        return sources, 0


def select_sources(session, settings: SchedulerSettings):
    """Query of enabled, QUALIFIED sources matching the scheduler's selection criteria.

    Always enabled-only; qualified-only BY DEFAULT (the admission gate, 0.3 CLOSE GATE
    ruling: "only QUALIFIED sources are scraped" -- a not-yet-qualified or disqualified
    source never joins regular collection; it is picked up instead by the qualification
    ride-along, see src.catalog.qualification.advance_qualification). Optionally narrowed
    by language / source_type (exact) and tags (match ANY, substring). Ordered highest-
    priority first. Used by rss/crawl runs and by the targets-preview endpoint so "what
    will be scraped" is explicit.

    THE ``scrape_unqualified`` HATCH IS RETIRED (Q1101 = a, 2026-09-15). It admitted
    sources the engine had not judged, as a 2026-08-03 amendment to the close-gate ruling.
    Q1101 answers the same question at the source instead: a ``qualified`` verdict now
    flips ``enabled=True`` (src.catalog.qualification.evaluate_and_stamp), so qualification
    IS the admission gate and the gate below is unconditional. What made the hatch
    tempting was that qualification admitted nothing on its own; that is no longer true.

    ONE SCOPE TOGGLE remains, defaulting to the behaviour above so an untouched install's
    query is byte-identical:

    ``scrape_app_provided_only`` narrows to the sources that shipped with the app, by their
    seed-time provenance tag. The definition lives in ``catalog.provenance_scope`` because
    the obvious version of it is wrong: ``via:wikidata`` (the committed catalogue) and
    ``via:wikidata-discovery`` (what the running app found) differ by a suffix, so a
    substring match silently captures both and defeats the toggle.
    """
    from sqlalchemy import or_

    from src.catalog.provenance_scope import app_provided_filter
    from src.catalog.qualification import STATUS_QUALIFIED
    from src.database.models import Source

    # Q1101 = a: the gate is unconditional. ENABLED *and* QUALIFIED, with no setting able
    # to widen it -- the widening now happens where the verdict is reached, under an audit
    # trail with an undo, rather than here where nothing recorded it.
    q = session.query(Source).filter_by(enabled=True).filter(Source.status == STATUS_QUALIFIED)
    if getattr(settings, "scrape_app_provided_only", False):
        q = q.filter(app_provided_filter(Source.tags))
    if settings.select_languages:
        q = q.filter(Source.language.in_(settings.select_languages))
    if settings.select_source_types:
        q = q.filter(Source.source_type.in_(settings.select_source_types))
    if settings.select_tags:
        q = q.filter(or_(*[Source.tags.ilike(f"%{t}%") for t in settings.select_tags]))
    return q.order_by(Source.priority.asc(), Source.id.asc())


# Small, tight bound for the crawl-SUPPLEMENT'S per-source config -- deliberately much
# smaller than the operator's own caps (up to 500 pages/depth 6, the bounds the retired
# whole-source mode="crawl" used), which the rung reads through min():
# this is a bounded, polite discovery nibble that runs EVERY due pass, not a full crawl.
_CRAWL_SUPPLEMENT_MAX_PAGES = 20
_CRAWL_SUPPLEMENT_MAX_DEPTH = 2


def _select_crawl_candidates(session, settings: SchedulerSettings, limit: int) -> list:
    """Qualified sources due for the §8 crawl-supplement rung this pass, ordered
    FEEDLESS-first (RSS-invisible sources benefit most -- they have no other
    URL-discovery channel yet) then LEAST-RECENTLY-CRAWLED (NULL = never
    crawled by the supplement, sorts first). Reuses select_sources' own
    enabled+qualified+facet filters (cleared of its priority/id order via
    ``order_by(None)`` so this rotation is not swamped by it) -- a rotation
    that covers every qualified source over time, ordering never exclusion."""
    from src.database.models import Source

    if limit <= 0:
        return []
    q = select_sources(session, settings).order_by(None)
    q = q.order_by(
        Source.rss_url.isnot(None),  # feedless (NULL, False=0) sorts first
        Source.last_crawled_at.is_(None).desc(),  # never-crawled (True=1) first
        Source.last_crawled_at.asc(),  # then oldest-crawled first
    )
    # ONE source per OUTLET per pass (row J, D1): a sitemap and a crawl are a SITE's, so thirty-one feeds of one domain
    # read the same pages thirty-one times. The ordering decides which feed stands for its outlet; the rest follow when
    # ``_lane_step_crawl`` stamps the whole domain, so the rotation advances and the siblings never crowd it.
    picked: list[int] = []
    seen: set[str] = set()
    for sid, domain in q.with_entities(Source.id, Source.domain):
        if domain in seen:
            continue
        seen.add(domain)
        picked.append(int(sid))
        if len(picked) >= limit:
            break
    if not picked:
        return []
    by_id = {s.id: s for s in session.query(Source).filter(Source.id.in_(picked))}
    return [by_id[i] for i in picked if i in by_id]


# --- Live run progress (maintainer-ruled 2026-06-10: the activity chip opens -- #
# a detailed collection view). One thread scrapes at a time (the run lock), so a
# module-level, lock-guarded snapshot is enough. Domains only — never full URLs.
_PROGRESS_LOCK = threading.Lock()
_PROGRESS: dict | None = None


def _progress_set(**fields) -> None:
    global _PROGRESS
    with _PROGRESS_LOCK:
        if fields.get("_clear"):
            _PROGRESS = None
        elif _PROGRESS is None:
            _PROGRESS = dict(fields)
        else:
            _PROGRESS.update(fields)


def current_progress() -> dict | None:
    """A point-in-time copy of the in-flight run's progress (None when idle)."""
    with _PROGRESS_LOCK:
        return dict(_PROGRESS) if _PROGRESS else None


# --- What an ERRORED run record says about how far the pass got ------------------------------------------------- #
# A run that raises has no ``result`` (the value it never returned), so its record carried only the error's class: all 30 of
# the recent runs in each field bundle of 2026-10-16 ended in a pool timeout, and not one said whether the pass had processed
# 40 sources or 4,000, so "the collector is starved" was visible only for the pass in flight. ``run_scrape_once`` notes its
# three counters here as it ends, however it ends, and ``_do_run`` copies them into the record of a run that raised. Reset
# before every run, after the run lock is taken (a run that loses the lock race returns before it, so it cannot wipe the counts
# of the pass that holds it). The key names are the ones the success path uses in ``result``; the record of a run that
# returned does not repeat them.
#
# ``basis`` says which counts these are, and is the reason where they are null:
#   ``pass_returned``  the collect pass returned and the failure came later, in the pass tail: the pass's own counts;
#   ``pass_raised``    the collect pass raised. The counts are every source whose worker returned a result by the time the pass
#                      ended: in a pool pass the sources still queued when the failure surfaced run to their end (the executor's
#                      exit waits and does not cancel), and ``run_scrape_once`` reads their results before it notes the counts.
#                      A source whose worker RAISED processed nothing and is in no count, so ``sources_total`` minus the
#                      processed count is the sources that failed, never ran or were deferred;
#   ``not_reported``   the failure came before the pass counted anything (the session, the choice of sources) or the run
#                      function did not report: the three counts are null, never 0.
COUNTS_COMPLETE = "pass_returned"
COUNTS_PARTIAL = "pass_raised"
COUNTS_UNREPORTED = "not_reported"
_PASS_COUNTS_LOCK = threading.Lock()
_PASS_COUNTS: dict | None = None


def _pass_counts_reset() -> None:
    global _PASS_COUNTS
    with _PASS_COUNTS_LOCK:
        _PASS_COUNTS = None


def _pass_counts_note(basis: str, *, sources_total: int, sources_processed: int, articles_stored: int) -> None:
    """The collect pass's counters at the moment it ends (``sources_total``: the sources the pass chose to run, after the
    backoff and pacing filters)."""
    global _PASS_COUNTS
    with _PASS_COUNTS_LOCK:
        _PASS_COUNTS = {
            "articles_stored": articles_stored,
            "basis": basis,
            "sources_processed": sources_processed,
            "sources_total": sources_total,
        }


def _pass_counts_for_error() -> dict:
    """The ``pass_counts`` member of the record of a run that raised: what the pass noted, else three nulls and the reason."""
    with _PASS_COUNTS_LOCK:
        noted = dict(_PASS_COUNTS) if _PASS_COUNTS else None
    if noted is not None:
        return noted
    return {
        "articles_stored": None,
        "basis": COUNTS_UNREPORTED,
        "sources_processed": None,
        "sources_total": None,
    }


# Coarse PHASE of the in-flight pass, independent of the detailed per-source
# _PROGRESS (which run_scrape_once owns and clears at the end of the scrape).
# This survives the whole pass so the task manager can honestly say WHAT the
# background work is — "collecting articles" vs the post-scrape housekeeping
# (markets/calendars/preflight) that used to run FIRST and look like a stall.
_PHASE_LOCK = threading.Lock()
_PHASE: str | None = None


def _phase_set(phase: str | None) -> None:
    global _PHASE
    with _PHASE_LOCK:
        _PHASE = phase


def current_phase() -> str | None:
    """The current coarse pass phase (e.g. 'collecting'/'background'/'briefing'),
    or None when idle. Backs the task-manager's human label for the collect job."""
    with _PHASE_LOCK:
        return _PHASE


# How many sources the activity-panel preview materialises for its 8 sample
# domains + representative politeness delay. Bounds the per-poll cost: the total
# is a cheap COUNT, only this many rows are decrypted/built into ORM objects.
# Small enough to be fast, large enough that the sampled median delay is stable.
_PLAN_PREVIEW_SAMPLE = int(os.getenv("OO_PLAN_PREVIEW_SAMPLE", "256"))


def plan_preview(session, settings: SchedulerSettings, *, last_result: dict | None) -> dict:
    """What the NEXT pass would do, with an honest duration estimate.

    The estimate is stated arithmetic, not a promise: planned sources × the
    per-source politeness delay × the expected fetches per source (taken from
    the last run's real pages/source when known, else 1 feed fetch each).
    """
    targets: list[str] = []
    # Holds list-of-dict facets PLUS scalar 'sampled'/'note', so the value type is object.
    strata: dict[str, object] = {"languages": [], "tags": []}
    total = 0
    # Q1020 = a: there is no per-pass mode any more -- the pass IS the press lane, so the
    # preview always describes it. (The wiki / law / markets "item-mode" estimate went with
    # the modes; those kinds run beside the pass as lanes, and a lane's own surface owns
    # what it will do next.)
    from sqlalchemy import func

    from src.database.models import Source

    base = select_sources(session, settings)
    # Field perf 2026-06-17: /api/scheduler/activity was the #1 endpoint by
    # server time (4244 polls × ~119 ms), because this preview materialised
    # the WHOLE enabled-source set (3000+ rows decrypted through the SQLCipher
    # codec) on every poll. We only need an honest total + 8 preview domains +
    # a representative politeness delay, so: a cheap COUNT for the total, then
    # a BOUNDED sample (never more than the pass will actually run) for the
    # rest. total still drives the estimate, so it stays the true count.
    # Field diagnostics 2026-09-11 (A5): the "cheap COUNT" above was not cheap.
    # `max_sources_per_run` defaults to 0, so `capped()` returns the query UNTOUCHED
    # (src/database/query.py: 0 means unbounded, because LIMIT 0 returns no rows) --
    # and `base` is an ENTITY query carrying `ORDER BY priority, id`. Query.count()
    # wraps that whole thing in a subquery, so SQLite was asked for all 22 `sources`
    # columns SORTED, and `EXPLAIN QUERY PLAN` duly shows USE TEMP B-TREE FOR ORDER
    # BY -- to produce one integer, on the endpoint that carried 160 of the 187
    # recorded stalls. Reproduced at 45k rows: 24.4 ms against 8.8 ms for a direct
    # count, identical answer. (That measurement is plaintext in-memory SQLite: it
    # proves the SHAPE, not the field magnitude on an encrypted 86k-source store.)
    #
    # `with_entities` rewrites the SELECT list of THE SAME query object, so the
    # WHERE clauses can never drift from select_sources' -- which is why the count
    # is derived here rather than rebuilt from a second copy of the filters. The
    # ORDER BY is dropped because a count does not depend on order.
    #
    # The cap is applied as arithmetic rather than SQL: `capped(base, n).count()`
    # answered `min(n, total)`, and min() answers the same thing without asking the
    # database to run a LIMIT it would only count the rows of.
    total = base.order_by(None).with_entities(func.count(Source.id)).scalar() or 0
    if settings.max_sources_per_run and settings.max_sources_per_run > 0:
        total = min(total, settings.max_sources_per_run)
    sample_n = min(total, _PLAN_PREVIEW_SAMPLE)
    rows = base.limit(sample_n).all() if sample_n else []
    # Same stratified (language + tag, true-random) ordering the pass uses.
    rows = stratified_interleave(rows)
    targets = [r.domain for r in rows[:8]]
    # Show the ACTUAL strata the pass interleaves by (field test 2026-06-22, #5):
    # not just the claim "stratified by language & tag" but the languages/tags
    # present. Derived from the bounded sample ALREADY fetched (zero extra query —
    # /api/scheduler/activity is the hot poll, never add an unbounded DISTINCT scan),
    # so it is a representative sample of the highest-priority due sources, not the
    # whole catalogue — and the pass RE-RANDOMISES every time, so this is a glimpse
    # of the rotation, never a fixed queue. The "·unknown"/"·untagged" buckets are
    # the same ones stratified_interleave uses (never dropped).
    lang_n: dict[str, int] = {}
    tag_n: dict[str, int] = {}
    for r in rows:
        lang_n[_source_lang(r)] = lang_n.get(_source_lang(r), 0) + 1
        tag_n[_source_tag(r)] = tag_n.get(_source_tag(r), 0) + 1
    strata = {
        "languages": [
            {"key": k, "n": n}
            for k, n in sorted(lang_n.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
        ],
        "tags": [
            {"key": k, "n": n}
            for k, n in sorted(tag_n.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
        ],
        "sampled": len(rows),
        "note": (
            "Languages & tags among the next sources sampled; the pass re-randomises "
            "by language & tag every time (a rotation, not a fixed queue)."
        ),
    }
    delays = [max((r.rate_limit_ms or 1000) / 1000.0, 1.0) for r in rows] or [1.0]
    median_delay = sorted(delays)[len(delays) // 2]
    per_source = 1.0
    if last_result and last_result.get("sources_processed"):
        per_source = max(
            1.0,
            (last_result.get("pages_fetched") or 0) / last_result["sources_processed"],
        )
    est = round(total * median_delay * per_source)
    # The sentence also travels as its FRAME and its numbers (click-through B17, T6): with
    # the numbers welded in, no locale key could ever match it, and the task manager showed
    # it in English in every language. `estimate_method` is the same frame filled here, so
    # the English answer is unchanged.
    method_frame = (
        "{sources} source(s) × ~{delay}s politeness delay × ~{fetches} fetch(es) each "
        "(from the last run) — an assumption, not a promise; robots crawl-delays can "
        "stretch it."
    )
    method = method_frame.format(
        sources=total, delay=f"{median_delay:.1f}", fetches=f"{per_source:.1f}"
    )
    return {
        "lane": "press",
        "planned_total": total,
        "next_targets": targets,
        "strata": strata,
        "estimated_seconds": est,
        "estimate_method": method,
        "estimate_method_i18n": method_frame,
        "estimate_method_vars": {
            "sources": total,
            "delay": round(median_delay, 1),
            "fetches": round(per_source, 1),
        },
    }


def _source_label(source) -> str:
    """The source's domain for a log line or a progress line, or ``?``. After a failure rolls the session back, every Source
    object that session holds is expired, and reading one attribute reloads the row through a pooled connection: with the pool
    exhausted that checkout times out, and a label is never worth ending a pass for."""
    try:
        return source.domain
    except Exception:  # noqa: BLE001 - a label; never worth a failure
        return "?"


def _source_key(source) -> int:
    """The source's primary key WITHOUT loading it. The deferred sources are objects of the caller's session, expired by any
    commit or rollback since they were selected, and ``source.id`` on an expired instance reloads the row through a pooled
    connection: with the pool exhausted that timed out inside the pass's ``finally`` and the deferrals were never recorded.
    The session already holds the identity."""
    from sqlalchemy import inspect

    identity = inspect(source).identity
    return identity[0] if identity else source.id


def _process_source(source, *, session, fetcher) -> tuple[dict, int, int]:
    """Scrape ONE source into ``session``; returns (tally, pages_fetched, processed).

    Isolated and fail-safe: one bad source never aborts the pass — its error is
    tallied and reported. Used by both the sequential loop and the parallel
    worker pool; the pool gives each call its OWN session (SQLAlchemy sessions
    are not thread-safe), while the fetcher is shared and per-host-locked — and
    is paired with this call's session (S1.0) so a fetch never runs while that
    session holds a pooled connection.
    """
    from src.ingest.fetch_release import wrap_fetcher
    from src.ingest.pipeline import ingest_source

    # S1.0: pair the fetcher with THIS session so no network call runs while the
    # session holds a pooled connection. N workers used to hold N connections
    # from their first read until the feed bookkeeping committed — across every
    # fetch — and the governor's back-off cannot preempt a holder. Releasing does
    # not free a resident connection's cache (measured); it collapses how many
    # exist at once, so the overflow connections a held-across-fetch worker
    # forces into being are largely never created, the WAL read snapshot is not
    # pinned across a Tor fetch, and the BUSY_SNAPSHOT window shrinks to the
    # statements. Wrapping the fetcher rather than the call sites covers
    # everything reached FROM THIS LOOP, including what a future edit adds
    # inside ingest_source/crawl_source — but not the housekeeping lane's own
    # session+fetcher pairings, which hold one connection each (see
    # src/ingest/fetch_release.py for what is and is not covered).
    fetcher = wrap_fetcher(fetcher, session)

    # Read the label BEFORE the try: a failure inside ingest_source rolls the session
    # back, which expires every attribute, and reading ``source.domain`` in the handler
    # then reloads it through a pooled connection — a second checkout that can time out
    # (the pool is exactly what is exhausted) and escape the handler, ending the pass.
    domain = _source_label(source)

    try:
        # Feeds only. The whole-source crawl branch that sat here served the retired
        # ``mode="crawl"`` (Q1020 = a); crawling now happens beside the pass, bounded, in
        # the housekeeping lane's crawl supplement (``_lane_step_crawl``).
        if not source.rss_url:
            return {}, 0, 0
        return ingest_source(session, source, fetcher=fetcher), 0, 1
    except Exception as exc:  # noqa: BLE001 - one bad source must not abort the batch
        log_failure(_LOG, f"scrape run: source {domain!r} failed", exc, level=logging.WARNING)
        return {"errors": 1}, 0, 0


def run_scrape_once(
    session, fetcher, settings: SchedulerSettings, *, should_stop: Callable[[], bool] | None = None
) -> dict:
    """Run one ingestion pass over enabled sources and return an aggregated tally.

    This is the PRESS lane: each enabled, qualified source with a feed is ingested.
    Before Q1020 = a the scheduler's ``mode`` could swap this pass for a whole-source
    crawl, a markets pass, a wiki pass or a law pass, each of which STOPPED feed
    collection; those kinds now run beside it as lanes (``run_housekeeping_lane``, and
    the Wikipedia stream on the online seam). Sources are taken highest-priority first,
    capped at ``max_sources_per_run``.

    ``should_stop`` (field report 2026-07-29): consulted before each source via
    :class:`_PassWindDown`, so an explicit stop (the operator's, or an exclusive
    import's ``pause_for_exclusive_operation``) takes effect within ONE source
    instead of one whole pass. In-flight work always finishes; the remainder is
    deferred to run first next pass, never dropped.
    """
    started = datetime.now(UTC)

    agg: dict[str, int] = {}
    sources_processed = 0
    pages_fetched = 0

    def _add(tally: dict) -> None:
        for k, v in tally.items():
            if isinstance(v, int):
                agg[k] = agg.get(k, 0) + v

    # R856 (4), row 409 stage 4f part 4: a pending source delete this copy may finish is finished before the pass ingests,
    # logged with counts only. Nothing happens (one indexed read) when no delete is pending.
    from src.database.segment_delete import finish_pending_before_ingest

    finish_pending_before_ingest(session)
    sources = capped(select_sources(session, settings), settings.max_sources_per_run).all()
    # Fair ordering: TRUE-RANDOM stratified by LANGUAGE + SOURCE TAG so no
    # source-rich language or topic dominates a pass, and the order differs every
    # pass (maintainer-ruled 2026-06-17, supersedes the per-country round-robin).
    # Per-host politeness is untouched (the fetcher's host lock); this only orders.
    # An opt-in per-country priority ladder (default OFF) lifts chosen countries FIRST
    # under constrained bandwidth without excluding anyone (ordering != exclusion).
    sources = stratified_interleave(
        sources, country_priority=getattr(settings, "country_priority", None) or None
    )

    # Pass-recycling carryover (P0.3 E2): sources the LAST pass boundary
    # deferred run FIRST this pass, in their recorded order — recycling is
    # ordering, never exclusion, so a wound-down pass can never starve a
    # source. A deferred id no longer in the selection simply drops out.
    carry = _consume_deferred()
    if carry:
        rank = {sid: i for i, sid in enumerate(carry)}
        head = sorted((s for s in sources if s.id in rank), key=lambda s: rank[s.id])
        sources = head + [s for s in sources if s.id not in rank]

    # Per-feed de-churn backoff (field log finding F): skip RSS feeds that are
    # within a CAPPED, self-resetting backoff window (a recent 200 served only
    # duplicates). This is an additive pre-filter — it changes only WHICH feeds
    # run THIS pass, never the dispatch below, and never an exclusion: the cap
    # (BACKOFF_CAP_S ~6 h) guarantees every feed is re-checked soon; any new
    # article / 304 / the first read after failures clears the window, and since row 454 a FAILING feed
    # climbs it too (asked again within the cap, never dropped). Counted honestly as "backed_off", not
    # skipped silently and not as a duplicate/error.
    sources, backed_off = _filter_due_feeds(session, sources)
    if backed_off:
        agg["backed_off"] = agg.get("backed_off", 0) + backed_off

    # Optional per-language cadence lever (default OFF; maintainer opt-in). When a
    # target is set, RE-CHECKS of over-represented languages are probabilistically
    # deferred to a later pass — NEVER excluded (a hard freshness floor keeps any
    # cap-stale or never-fetched source). Empty target = the block is skipped =
    # byte-identical to the pure rotation. Additive + fail-open like the backoff.
    if settings.language_equilibrium:
        try:
            from src.database.models import FeedFetchState
            from src.scheduler.equilibrium import (
                corpus_language_shares,
                equilibrium_filter,
                language_pace,
            )

            pace = language_pace(
                corpus_language_shares(session),
                settings.language_equilibrium,
                floor=settings.equilibrium_floor,
            )
            if pace:
                feed_ids = [s.id for s in sources if getattr(s, "rss_url", None)]
                states = (
                    {
                        st.source_id: st
                        for st in session.query(
                            FeedFetchState.source_id, FeedFetchState.last_checked_at, FeedFetchState.last_status
                        ).filter(
                            FeedFetchState.source_id.in_(feed_ids)
                        )
                    }
                    if feed_ids
                    else {}
                )
                sources, deferred = equilibrium_filter(sources, pace=pace, fetch_state=states)
                if deferred:
                    agg["equilibrium_deferred"] = agg.get("equilibrium_deferred", 0) + deferred
        except Exception as exc:  # noqa: BLE001 - the lever must never break a pass
            log_failure(_LOG, "language-equilibrium pre-filter failed; pass proceeds", exc, level=logging.DEBUG)

    countries = len({(s.country or "").strip().lower() for s in sources if s.country})

    _progress_set(
        lane="press",
        total=len(sources),
        done=0,
        current=None,
        pages=0,
        countries=countries,
        ordering="round-robin",
        started_at=started.isoformat(),
    )
    # The pass-boundary decider (P0.3 E2): when the wall-clock budget or work
    # cap is reached the pass stops ADMITTING new sources; whatever is in
    # flight finishes (politeness untouched) and the remainder is deferred to
    # run first next pass. Checked before each source — never mid-fetch.
    wind = _PassWindDown(
        budget_s=_pass_budget_s(), max_sources=_pass_max_sources(), should_stop=should_stop, fetcher=fetcher
    )
    deferred_sources: list = []
    deferred_lock = threading.Lock()
    wind_reasons: dict[str, int] = {}
    pool_deferred: list = []

    def _defer(source, reason: str) -> None:
        with deferred_lock:
            deferred_sources.append(source)
            wind_reasons[reason] = wind_reasons.get(reason, 0) + 1

    def _defer_unpooled(source) -> None:
        # A source that found no pooled connection is carried to the next pass like a wound-down one, but it is not a wind-down:
        # the pass kept running, so it stays out of ``wind_reasons`` (which names why a pass stopped taking sources).
        with deferred_lock:
            deferred_sources.append(source)
            pool_deferred.append(source)
    # The hard ceiling on concurrent fetches (the governor's upper bound). 1 =
    # the sequential loop (governor off, unchanged behaviour).
    w_max = max(1, getattr(settings, "collect_parallelism", 1) or 1)
    # S1.3 (2026-09-02 ruling 1): below the memory floor, cap the fan-out. The
    # policy lives with the floor (``capped_workers``) so it is testable without
    # slicing this function's source; see FLOOR_MAX_WORKERS for what the cap is
    # actually about -- documents in flight, NOT pooled connections, which S1.0
    # already bounded. The operator's SETTING is never rewritten.
    from src.config.machine_floor import capped_workers as _capped_workers

    # NB: named _floor_verdict, not _floor — this function already binds a
    # _floor (the mem-low permit floor) further down, and one name for two
    # different things is how a later edit reads the wrong one.
    _capped, _floor_verdict = _capped_workers(w_max)
    if _capped != w_max:
        _LOG.info(
            "collect_parallelism capped %d -> %d: %s (%s=1 to lift)",
            w_max, _capped, _floor_verdict["reason"], _floor_verdict["override_env"],
        )
        w_max = _capped
    # Parallel collection requires the gated GLOBAL engine: worker threads open
    # their OWN sessions (through the single-writer gate). A caller that passes a
    # session bound to a DIFFERENT engine (e.g. a test's in-memory DB, where
    # ``:memory:`` hands each thread a SEPARATE database) runs sequentially on that
    # same session — correct on any engine, parallel only where it is safe.
    use_pool = w_max > 1 and len(sources) > 1
    # What the process-wide extraction lock cost this pass (``src.ingest.lock_stats``): set where the pass's monitor
    # writes its summary, so the run report carries the same block as ``collect_perf.jsonl``.
    extraction_lock: dict | None = None
    # The same for the encrypted opens (``src.database.open_stats``).
    encrypted_opens: dict | None = None
    if use_pool:
        try:
            from src.database.session import engine as _global_engine

            use_pool = session.get_bind() is _global_engine
        except Exception:  # noqa: BLE001 - any doubt -> the safe sequential path
            use_pool = False
    try:
        if use_pool:
            # Bandwidth-governed parallel FETCH across DIFFERENT hosts (round-robin
            # order already interleaves countries/hosts, so concurrent sources are
            # different hosts → different Tor circuits). The BandwidthGovernor
            # varies how many workers may fetch at once to track the download-rate
            # target, backing off under CPU/memory/writer contention. Each worker
            # gets its OWN DB session AFTER it holds a permit (so a throttled worker
            # holds no connection); writes still serialise through the single-writer
            # gate, and the shared fetcher's per-host lock keeps politeness intact.
            from concurrent.futures import ThreadPoolExecutor, as_completed

            from sqlalchemy.exc import TimeoutError as _PoolTimeout

            from src.database.models import Source as _Source
            from src.database.pool_reserve import collector_role
            from src.database.session import session_scope
            from src.monitoring.collect_perf import CollectionMonitor
            from src.scheduler import capacity as _capacity
            from src.scheduler.bandwidth import BandwidthGovernor

            # Start from what this machine has DEMONSTRATED it can sustain, not from
            # w_max every time. On any box that has never backed off under memory
            # pressure this returns w_max and the governor is built exactly as before;
            # on one that has, it skips a descent it already paid for (and thrashed
            # through) on the previous pass. The operator's collect_parallelism is
            # untouched and remains the hard ceiling.
            # None on a machine that has never shown memory pressure, which leaves BOTH
            # the seed and the ramp ceiling at the governor's own defaults.
            _learned = _capacity.seed_for(w_max)
            governor = BandwidthGovernor(
                mode=getattr(settings, "collect_rate_mode", "target"),
                target_kbps=getattr(settings, "collect_target_kbps", 500),
                w_max=w_max,
                seed=_learned,
                # The ceiling bounds the RAMP too, not just the starting point: without
                # this the governor climbs back toward w_max inside the same pass,
                # overshoots the capacity the machine just demonstrated, and re-triggers
                # the pressure. Probing for more headroom happens BETWEEN passes, where
                # capacity relaxes the ceiling one doubling after a clean pass.
                ramp_ceiling=_learned,
            )
            # Bound before the monitor is built: its ``sources_fn`` below reads it from another thread.
            done = 0
            monitor = CollectionMonitor(
                governor=governor,
                pass_id=started.isoformat(timespec="seconds"),
                mode="press",
                # Per-component memory gauges (P0.3 E1): the fetcher's host
                # caches are per-pass state; their growth rides every sample.
                cache_stats_fn=getattr(fetcher, "cache_stats", None),
                articles_fn=lambda: agg.get("stored", 0),
                # Every source that RETURNED (a failed, empty or deferred one too): a pass whose sources mostly error would
                # otherwise never close a window and never act on saturation. ``done`` is bound before the monitor is built.
                sources_fn=lambda: done,
            )

            def _worker(source, source_id):
                # Pass boundary check BEFORE any permit/session/gate is taken:
                # a wound-down worker holds nothing and returns immediately
                # (the source is deferred, never dropped).
                reason = wind.admit()
                if reason:
                    _defer(source, reason)
                    return {}, 0, 0
                # Acquire a governor permit BEFORE opening a DB session, so a
                # throttled (parked) worker holds no connection or key in memory.
                governor.acquire()
                try:
                    # D44 = a: a connection this worker checks out counts against the
                    # collector's share of the pool, which leaves the API's margin free.
                    with collector_role(), session_scope() as worker_session:
                        # The worker processes ITS OWN session's copy of the row, found
                        # by an id read on the caller's thread. ``source`` belongs to the
                        # CALLER'S session: the first unloaded relationship a worker
                        # touched on it (``ArticleBatch``'s source city reads
                        # ``source_metadata``) lazy-loaded through that one session and
                        # its one connection, from every worker at once, and segfaulted
                        # the process (2 crashes in 30 runs of the pool test, 2026-09-25).
                        try:
                            own = worker_session.get(_Source, source_id)
                        except _PoolTimeout as exc:
                            # This read is the worker's first pooled checkout. With the pool
                            # exhausted it times out, and an exception out of here ends the
                            # WHOLE pass at ``fut.result()`` — one source ending the batch.
                            # Record it against this source and leave it for the next pass;
                            # nothing retries in this one (a retry holds the very slot the
                            # pool is short of), and the other sources carry on.
                            log_failure(_LOG, f"scrape run: source id {source_id} found no pooled connection", exc, level=logging.WARNING)
                            _defer_unpooled(source)
                            return {"errors": 1}, 0, 0
                        if own is None:  # deleted since the selection: nothing to fetch
                            return {}, 0, 0
                        return _process_source(
                            own,
                            session=worker_session,
                            fetcher=fetcher,
                        )
                finally:
                    governor.release()

            futures: list = []
            read_futures: set = set()
            monitor.start()
            try:
                with ThreadPoolExecutor(
                    max_workers=w_max, thread_name_prefix="oo-collect"
                ) as pool:
                    # The pool's threads answer to the shutdown's job refusal as this pass's thread does (R689): the manual
                    # pass (oo-scrape-now) is refused once the shutdown stops waiting, and its stores are made here.
                    from src.database.after_shutdown import inherit as _inherit_refusal

                    run_worker = _inherit_refusal(_worker)
                    for s in sources:
                        futures.append(pool.submit(run_worker, s, s.id))
                    for fut in as_completed(futures):
                        read_futures.add(fut)
                        tally, pages, processed = fut.result()
                        _add(tally)
                        pages_fetched += pages
                        sources_processed += processed
                        done += 1
                        _progress_set(
                            done=done,
                            pages=pages_fetched,
                            active=governor.active,
                            permits=governor.permits,
                        )
            finally:
                # A worker's failure surfaces through ``fut.result()`` above and leaves the loop; the pool's exit then ran every
                # source still queued to its end (``shutdown(wait=True)`` does not cancel), and none of those results was read.
                # Read them now, so the counts the monitor and the run record carry are every source that returned a result:
                # a pass that fails at its first worker does not report 0 sources for the 19 that ran. A future that raised
                # processed nothing and is in no count.
                for fut in futures:
                    if fut in read_futures or not fut.done() or fut.cancelled():
                        continue
                    try:
                        tally, pages, processed = fut.result()
                    except Exception:  # noqa: BLE001 - a worker that raised processed nothing, and the first failure is already on its way out
                        continue
                    _add(tally)
                    pages_fetched += pages
                    sources_processed += processed
                summary = monitor.stop(
                    result={
                        "articles_stored": agg.get("stored", 0),
                        "sources_processed": sources_processed,
                        "pages_fetched": pages_fetched,
                    }
                )
                # The summary is not written for a pass shorter than one monitor tick; the figures exist all the same.
                extraction_lock = summary.get("extraction_lock") if summary else None
                if extraction_lock is None:
                    extraction_lock = monitor.extraction_lock_block()
                encrypted_opens = summary.get("encrypted_opens") if summary else None
                if encrypted_opens is None:
                    encrypted_opens = monitor.encrypted_opens_block()
                if summary:
                    _LOG.info(
                        "collect perf: bottleneck=%s",
                        summary.get("bottleneck", {}).get("verdict"),
                    )
                    # Carry this pass's demonstrated floor to the next one. Best-effort
                    # by contract: never let a capacity hint break a finished pass.
                    # from_summary owns where the two numbers live in the payload — they
                    # are nested under "bottleneck", and reading them from the top level
                    # yields None for both, which is silently indistinguishable from a
                    # pass that reported nothing.
                    try:
                        _ticks, _floor = _capacity.from_summary(summary)
                        # D2 (2026-09-11): the SECOND pressure source, and the line that
                        # makes the rest of D2 do anything at all. The learner read only
                        # mem_low -- the governor's fixed 512 MB check -- while the memory
                        # guard trips at its own, RSS-relative threshold, which on any
                        # machine above ~3.4 GB is crossed FIRST. So on the field's 4 GB
                        # box mem_low never fired, the learner saw no pressure across
                        # seven armed runs, and `learned_ceiling` stayed null while the
                        # machine sat at 85% RSS. Reading the guard's pressure here is
                        # what feeds it. Without this call site the mechanism is inert:
                        # `guard_pressure_from_summary` mirrors `from_summary`'s own
                        # nesting trap (the numbers live under "bottleneck"; reading them
                        # from the top level yields None for both, silently
                        # indistinguishable from a pass that reported nothing).
                        _gticks, _gfloor = _capacity.guard_pressure_from_summary(summary)
                        _capacity.record_pass(
                            w_max=w_max,
                            mem_low_ticks=_ticks,
                            mem_low_min_permits=_floor,
                            guard_pressure_ticks=_gticks,
                            guard_pressure_min_permits=_gfloor,
                            # S1.4: the denominator that tells RARE pressure from
                            # SUSTAINED. Without it one brushed tick pins the ceiling
                            # for the machine's whole life.
                            samples=_capacity.samples_from_summary(summary),
                        )
                    except Exception:  # noqa: BLE001 - a hint is never worth a failure
                        _LOG.debug("collect capacity: could not record this pass")
        else:
            from src.scheduler import memguard as _memguard

            for idx, source in enumerate(sources):
                # The parallel path's monitor feeds the memory guard each tick;
                # the sequential path has no monitor, so poll it directly every
                # few sources (cheap psutil read) — the guard works both ways.
                if idx % 16 == 0:
                    _memguard.memory_guard.poll()
                reason = wind.admit()
                if reason:
                    _defer(source, reason)
                    continue
                _progress_set(current=_source_label(source), done=idx, pages=pages_fetched)
                tally, pages, processed = _process_source(
                    source, session=session, fetcher=fetcher,
                )
                _add(tally)
                pages_fetched += pages
                sources_processed += processed
    except Exception:
        # The pass failed (a worker's pool timeout surfaces here through ``fut.result()``): say how far it had got, for the
        # record of the run that raises (``_pass_counts_for_error``).
        _pass_counts_note(
            COUNTS_PARTIAL,
            sources_total=len(sources),
            sources_processed=sources_processed,
            articles_stored=agg.get("stored", 0),
        )
        raise
    finally:
        _progress_set(_clear=True)
        # Record deferrals in the FINALLY (skeptic-hardened): even if the pool
        # section raises, whatever was already deferred keeps its run-first
        # claim on the next pass (the exactness invariant: every selected
        # source was either processed or is recorded here, in order).
        if deferred_sources:
            _record_deferred([_source_key(s) for s in deferred_sources])

    recycled: str | None = None
    if wind_reasons:
        recycled = max(wind_reasons.items(), key=lambda kv: kv[1])[0]
        _LOG.info(
            "pass wound down (%s): %d source(s) deferred to run first next pass",
            recycled,
            len(deferred_sources) - len(pool_deferred),
        )
    if pool_deferred:
        _LOG.info("%d source(s) found no pooled connection and run first next pass", len(pool_deferred))

    finished = datetime.now(UTC)
    out = {
        "lane": "press",
        "sources_processed": sources_processed,
        "articles_stored": agg.get("stored", 0),
        "pages_fetched": pages_fetched,
        "tally": agg,
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
        "duration_s": round((finished - started).total_seconds(), 2),
    }
    if deferred_sources:
        if recycled is not None:
            out["recycled"] = recycled
        out["deferred_next_pass"] = len(deferred_sources)
        if pool_deferred:
            out["pool_timeout_deferred"] = len(pool_deferred)
    if (deferred_sources or agg.get("fetch_mode_changed")) and transport_stopped(fetcher):
        out["fetch_mode_changed"] = True  # the Schedule tab says why the pass stopped before its end (row 1349)
    if extraction_lock is not None:
        out["extraction_lock"] = extraction_lock
    if encrypted_opens is not None:
        out["encrypted_opens"] = encrypted_opens
    # The tail after the pass can still fail; the record of that run carries the pass's own counts.
    _pass_counts_note(
        COUNTS_COMPLETE, sources_total=len(sources), sources_processed=sources_processed, articles_stored=agg.get("stored", 0)
    )
    return out


# --------------------------------------------------------------------------- #
# S-B / C1+C2 (2026-07-24 throughput brief): the HOUSEKEEPING LANE.
#
# _default_run_once's post-pass tail used to run ~7 network ride-alongs
# SEQUENTIALLY on the pass thread (calendar/markets/law/world-discovery/
# qualification/country-data/hazards), each a real Tor fetch -- measured as a
# large share of the 3-8 min inter-pass gap on BOTH a 2-core and an 8-core
# field machine (duty cycle 48-65%, two 2026-07-23 diagnostics exports).
# _refresh_briefing_async (S4.1) proved the fix for one such ride-along (a
# background thread with its OWN session, non-overlapping via a lock, task-
# manager-visible); this generalizes that pattern to the rest of the serial
# network ride-alongs, so the pass tail becomes "kick the lane, return" and
# pass N+1's collection can start immediately.
#
# The lane opens its OWN session + fetcher (never the pass's -- "never two
# writers on one cursor" for world-discovery/qualification still holds, since
# writes still serialise through the single process-wide writer gate
# regardless of which session/thread initiates them). Deliberately NOT moved
# here: preflight/feed_preflight (first-run only), field-test instrumentation
# (opt-in, off by default), offline discovery (DB-only, no network), the
# ai_layer/langdetect/source-enrichment ride-alongs (LOCAL loopback inference
# or zero-network, not the S-B "network ride-along" target) -- all stay on the
# pass thread, unchanged.
# --------------------------------------------------------------------------- #

# Every kind the lane may run this pass. "crawl" (§8, C3) is the bounded
# crawl-supplement rung -- see _lane_step_crawl / _select_crawl_candidates.
# "backfill" (C15) is a newly-qualified source's sitemap-enumerated HISTORY --
# see _lane_step_backfill / src.ingest.archive_backfill.
_LANE_KINDS = (
    "markets", "hazards", "calendar", "law",
    "world_discovery", "qualification", "country_data", "crawl", "backfill",
)

# The bandwidth PRIORITY LADDER (ruled 2026-06-13): "(1) commodities/markets/
# weather FIRST -- small payloads, cheap, high value; ... (4) recursive
# crawling ONLY with bandwidth headroom (heaviest)". Weights set a priority
# ORDER (ordering != exclusion -- every due kind still runs every invocation;
# see _lane_kind_order's safety net); floors guarantee the discovery/
# qualification/country-data ride-alongs, the crawl rung and the backfill rung
# are never starved. "crawl" and "backfill" both sit at rate=0 (no priority
# order beyond their floor); "backfill" carries the SMALLEST floor of all --
# the ladder's LOWEST rung (C15's "live collection stays first" requirement) --
# so it only ever consumes headroom after every other kind's own turn,
# including "crawl".
_LANE_RATES: dict[str, float] = {
    "markets": 5.0, "hazards": 4.0,
    "calendar": 2.0, "law": 2.0,
    "world_discovery": 1.0, "qualification": 1.0, "country_data": 1.0,
    "crawl": 0.0, "backfill": 0.0,
}
_LANE_FLOORS: dict[str, float] = {
    "markets": 0.0, "hazards": 0.0, "calendar": 0.0, "law": 0.0,
    "world_discovery": 0.2, "qualification": 0.2, "country_data": 0.2,
    "crawl": 0.05, "backfill": 0.02,
}

# Persistent across lane invocations (module-level; the lane's own lock
# guarantees only one invocation is ever live at a time, so no cross-thread
# race on this state) -- the ladder's virtual-time bookkeeping is what gives
# the stride scheduler its starvation-free guarantee ACROSS repeated
# invocations, like the pass-recycling deferred-ids state above.
_LANE_LADDER = KindLadder(rates=_LANE_RATES, floors=_LANE_FLOORS)

# How many calendar feeds the "calendar" rung VERIFIES per pass (ruling 11's
# "progressive"). Small on purpose: verification is a real fetch each, and the
# directory is ~500 feeds, so this is a slow, polite sweep that finishes over
# many passes rather than a burst. The import half keeps its own budget.
_CALENDAR_VERIFY_PER_PASS = 5


def _concurrency_block(settings: SchedulerSettings) -> dict:
    """The concurrency caps for the status payload (P5). Never raises, and never
    reports a quiet value it could not read: a failure says so, because "no cap" and
    "we could not check for a cap" are opposite answers for a reader trying to find
    out why their collector is slow."""
    try:
        from src.scheduler.capacity import concurrency_report

        return concurrency_report(int(getattr(settings, "collect_parallelism", 1) or 1))
    except Exception as exc:  # noqa: BLE001 - a panel reading never breaks the status
        log_failure(_LOG, "concurrency block unreadable", exc, level=logging.DEBUG)
        return {"read": False, "reason": type(exc).__name__}


def _lane_pending_kinds(settings: SchedulerSettings) -> set[str]:
    """Which housekeeping kinds are DUE this lane invocation, per each
    ride-along's OWN settings toggle/budget -- "budget 0 / toggle off" is a
    kind's off-switch (unchanged from today), never the ladder's job."""
    pending: set[str] = set()
    # The markets lane always runs: its bundled feed import is freshness-gated and has no
    # switch (docs/SECURITY.md says so). Its two operator opt-ins -- the price rules and
    # the subscribed statistics -- are checked INSIDE the step, so an operator who turned
    # both off still gets the feeds they never had a switch for.
    pending.add("markets")
    if settings.auto_import_calendars:
        pending.add("calendar")
    if settings.auto_track_law:
        pending.add("law")
    if settings.auto_track_signals:
        pending.add("hazards")
    if getattr(settings, "world_discovery_per_pass", 0) > 0:
        pending.add("world_discovery")
    if (getattr(settings, "qualification_per_pass", 0) > 0
            or getattr(settings, "qualification_recheck_per_pass", 0) > 0):
        pending.add("qualification")
    if getattr(settings, "country_data_per_pass", 0) > 0:
        pending.add("country_data")
    if getattr(settings, "crawl_supplement", True) and getattr(settings, "crawl_per_pass", 0) > 0:
        pending.add("crawl")
    if getattr(settings, "archive_backfill_per_pass", 0) > 0:
        pending.add("backfill")
    return pending


def _lane_kind_order(pending: set[str], *, ladder: KindLadder | None = None) -> list[str]:
    """Order ``pending`` by the ladder's priority (highest-weight first, floors
    breaking ties among the rest). SAFETY NET (deliberate, not an oversight):
    every member of ``pending`` is a kind whose OWN settings toggle/budget just
    said "run me this pass" -- ordering must never become exclusion, so a kind
    the ladder cannot schedule (an unrecognised name, or a genuine 0-weight
    entry) is still appended at the end rather than silently dropped. A kind's
    OFF switch is its settings toggle/budget (checked before it ever reaches
    ``pending`` -- see ``_lane_pending_kinds``), never the ladder."""
    lad = ladder or _LANE_LADDER
    remaining = set(pending)
    order: list[str] = []
    # Bounded: len(remaining) draws must exhaust it; a ladder bug must never spin.
    for _ in range(len(remaining) + 1):
        if not remaining:
            break
        k = lad.next_kind(remaining)
        if k is None:
            break
        order.append(k)
        remaining.discard(k)
    order.extend(sorted(remaining))  # the safety net documented above
    return order


def _lane_step_markets(session, fetcher, settings: SchedulerSettings) -> dict:
    """The markets lane (Q1020 = a): the bundled feeds always, then its two switches --
    the operator's own price-extraction rules (default off) and the refresh of the
    statistics figures they subscribed to (default on, R31). Those two used to run only
    inside the retired ``mode="markets"`` pass (which also STOPPED feed collection); here
    they run beside it.

    Each switch's work is isolated from the other and from the feed import: a broken rule must
    not cost the operator their commodity prices, and a statistics host that is down must
    not cost them their rules. A failure is RECORDED in the tally under its own key rather
    than only logged, so "nothing was due" and "it broke" stay two different readings.
    """
    from src.markets.pipeline import import_due_feeds

    feeds = import_due_feeds(session, fetcher=fetcher)
    out: dict = {"feed_points": feeds.get("imported", 0)}
    if getattr(settings, "auto_run_market_rules", False):
        try:
            from src.database.models import MarketExtractionRule
            from src.markets.pipeline import run_rules

            rules = capped(
                session.query(MarketExtractionRule)
                .filter_by(enabled=True)
                .order_by(MarketExtractionRule.id.asc()),
                settings.max_sources_per_run,
            ).all()
            result = run_rules(session, rules, fetcher=fetcher)
            out["rules_run"] = len(result.get("outcomes", ()))  # the rules it went through: a Stop ends the batch (R617)
            out["prices_stored"] = result.get("prices_stored", 0)
        except Exception as exc:  # noqa: BLE001 - the feeds above already counted
            log_failure(_LOG, "markets lane: price rules failed", exc, level=logging.WARNING)
            session.rollback()
            # The class name only: the message can carry a path or a stack detail, and
            # this tally reaches /api/scheduler/activity. The full error is in the log.
            out["rules_error"] = exc.__class__.__name__
    # Defaults ON (R31); the getattr fallback matches the field, so a duck-typed settings
    # object without it behaves like a fresh install rather than like a silent opt-out.
    if getattr(settings, "auto_refresh_stat_subscriptions", True):
        try:
            from src.stats.subscriptions import refresh_due

            out["stat_vintages"] = refresh_due(session).get("stored", 0)
        except Exception as exc:  # noqa: BLE001 - never fatal to the lane
            log_failure(_LOG, "markets lane: stat-subscription refresh failed", exc, level=logging.WARNING)
            session.rollback()
            # The class name only: the message can carry a path or a stack detail, and
            # this tally reaches /api/scheduler/activity. The full error is in the log.
            out["stats_error"] = exc.__class__.__name__
    return out


def _lane_step_calendar(session, fetcher, settings: SchedulerSettings) -> dict:
    """Import due calendar feeds, and VERIFY a few of them (ruling 11, 2026-07-31).

    Verification used to be a manual "Verify next 25" button; it is now
    progressive and rides this pass, which is also why it can never run at boot
    -- the housekeeping lane only exists on an online pass. The verify tally is
    returned under its own keys so the task manager can show it separately from
    the import tally; a verification failure never affects the import step.
    """
    from src.events.feeds import auto_import_due_feeds, verify_due_feeds

    out = dict(auto_import_due_feeds(fetcher))
    try:
        checked = verify_due_feeds(fetcher, batch=_CALENDAR_VERIFY_PER_PASS)
    except Exception as exc:  # noqa: BLE001 - verification is a rider; imports still count
        log_failure(_LOG, "calendar feed verification failed this pass", exc, level=logging.WARNING)
        # RECORD the failure in the tally, do not merely log it. A guard that
        # swallows an exception into "no keys" makes a permanently-broken
        # verification indistinguishable from one that had nothing due -- the
        # fallback becomes the hiding place for the bug it was built to survive.
        out["verify_error"] = type(exc).__name__
        return out
    out["verified"] = checked.get("checked", 0)
    out["verified_ok"] = checked.get("ok", 0)
    out["verified_failed"] = checked.get("failed", 0)
    return out


def _lane_step_law(session, fetcher, settings: SchedulerSettings) -> dict:
    """Law auto-track + its AI CHANGE SUMMARIES follow-up (2026-07-24 field-
    feedback Session A §3, ruled). Summarization shares tracking's OWN
    auto_track_law opt-out -- both are now gated ONCE, at
    ``_lane_pending_kinds``, since they were always tied to the same flag
    (collapsing the two separate checks the pre-lane code used into one is
    behavior-identical, not a regression)."""
    from src.law.track import auto_track_due

    out = dict(auto_track_due(session, fetcher))
    try:
        # Row 1367: a few laws of each collection the operator turned on. Under its own keys, beside the daily tracking's.
        from src.law.collect import collect_due

        out.update({f"collected_{name}": n for name, n in collect_due(session, fetcher).items()})
    except Exception as exc:  # noqa: BLE001 - a collection must never break the tracking of single laws
        log_failure(_LOG, "law collection failed this pass", exc, level=logging.WARNING)
        out["collect_error"] = type(exc).__name__
    try:
        from src.law.summarize import advance_law_summaries

        sum_res = advance_law_summaries(session)
        if sum_res.get("ran"):
            out["law_summarized"] = sum_res.get("stored", 0)
    except Exception as exc:  # noqa: BLE001 - AI summarization must never break law tracking
        log_failure(_LOG, "law auto-summary failed", exc, level=logging.WARNING)
    return out


def _lane_step_hazards(session, fetcher, settings: SchedulerSettings) -> dict:
    from src.hazards.track import auto_snapshot_due

    out: dict = {}
    haz = auto_snapshot_due(fetcher, session=session)
    if haz.get("snapshotted"):
        out["hazards_snapshotted"] = haz["snapshotted"]
    try:
        from src.analytics.weather_signals import auto_refresh_weather_due

        wsig = auto_refresh_weather_due(session)
        if wsig.get("refreshed"):
            out["weather_signals"] = wsig["refreshed"]
    except Exception as exc:  # noqa: BLE001 - never fail the lane on signal refresh
        log_failure(_LOG, "weather signals refresh failed", exc, level=logging.WARNING)
    return out


def _lane_step_world_discovery(session, fetcher, settings: SchedulerSettings) -> dict:
    from src.catalog.discover_job import advance_world_discovery

    return advance_world_discovery(
        per_pass=settings.world_discovery_per_pass,
        backlog_bound=settings.world_discovery_backlog_bound,  # R773 (2)
        country_backlog_bound=settings.world_discovery_country_backlog_bound,
    )


def _lane_step_qualification(session, fetcher, settings: SchedulerSettings) -> dict:
    from src.catalog.qualification import advance_qualification, effective_qualification_budgets
    from src.monitoring import tasks as _bgtasks

    new_n, recheck = effective_qualification_budgets(settings)
    # R728 A: the off-site hold is checked first, offline, over the sources that stored articles since the
    # last run. Its own failure never skips qualification (and qualification judges the same rule itself).
    off_site: dict = {}
    if session is not None:
        try:
            from src.catalog.off_site import sweep as _off_site_sweep

            off_site = _off_site_sweep(session)
        except Exception as exc:  # noqa: BLE001 - a hold check that failed is retried next run
            log_failure(_LOG, "off-site hold check failed", exc, level=logging.WARNING)
            session.rollback()
            off_site = {"error": True}
    tok = _bgtasks.register(
        "qualification", "qualifying candidate sources",
        detail=(
            f"up to {new_n} candidate(s)"
            + (f" + {recheck} re-check(s)" if recheck else "")
        ),
    )
    try:
        out = advance_qualification(
            session, fetcher, per_pass=new_n, recheck_per_pass=recheck,
        )
        return {**out, "off_site": off_site}
    finally:
        _bgtasks.finish(tok)


def _lane_step_country_data(session, fetcher, settings: SchedulerSettings) -> dict:
    from src.api.governments import advance_country_data

    return advance_country_data(session, per_pass=settings.country_data_per_pass)


def _lane_step_crawl(session, fetcher, settings: SchedulerSettings) -> dict:
    """§8 crawl-by-default (2026-07-24 throughput brief, C3): a bounded crawl
    sub-pass over qualified sources -- feedless-first, least-recently-crawled
    (_select_crawl_candidates). Adds NO new fetch path: every consumer below
    routes through the ONE ``EthicalFetcher`` (robots fail-closed, per-host
    politeness, same-domain-only, dedup). One bad source never aborts the
    rest (mirrors ``_process_source``'s isolation); ``last_crawled_at`` is
    stamped only for sources actually attempted, so a crash mid-batch leaves
    the untouched remainder correctly first-in-line next time.

    C7's consumer (a) -- "new-URL discovery for a qualified source": a
    sitemap is a source's OWN declared page list, more COMPLETE than blind
    on-page link-following (a source's home page never lists everything it
    publishes). When ``src.ingest.sitemap.discover_sitemap_urls`` finds one,
    its declared article URLs are ingested DIRECTLY
    (:func:`~src.ingest.pipeline.ingest_url`, bounded to the same
    ``max_pages`` this rung already uses) instead of falling back to the
    BFS ``crawl_source``; a confirmed sitemap is persisted (consumer c). A
    source with no discoverable sitemap keeps the ORIGINAL BFS crawl
    unchanged -- this rung never regresses a source it previously covered."""
    from src.database.models import Source
    from src.ingest import kill_switch_active, kill_switch_engaged_since, kill_switch_epoch
    from src.ingest.crawl import CrawlConfig, crawl_source
    from src.ingest.pipeline import IngestResult, ingest_url
    from src.ingest.sitemap import discover_sitemap_urls, update_source_sitemap_url

    max_pages = min(settings.crawl_max_pages, _CRAWL_SUPPLEMENT_MAX_PAGES)
    cfg = CrawlConfig(
        max_depth=min(settings.crawl_max_depth, _CRAWL_SUPPLEMENT_MAX_DEPTH),
        max_pages=max_pages,
    )
    candidates = _select_crawl_candidates(session, settings, settings.crawl_per_pass)
    feed_proposals = 0  # row 463 (R852): feed links read off a feed-less outlet's start page, recorded as proposals only
    sources_crawled = 0
    pages_fetched = 0
    sitemap_urls_ingested = 0
    # Row 526 (R869): outlets whose step raised, by the exception's class name only (never its words, which can carry an address).
    sources_failed = 0
    failed_kinds: dict[str, int] = {}
    # id and domain read before the first commit: a commit expires every loaded row, and an outlet deleted meanwhile would make ``source.domain``
    # raise inside the handler below, skipping the outlets after it.
    batch = [(s, s.id, s.domain) for s in candidates]
    for source, source_id, domain in batch:
        # A Stop is the person's setting, not an outcome of the outlet: the lane checks the switch once, before it starts, so a Stop pressed
        # between two outlets (or inside one) is read HERE, by the switch itself and never by the words of a refusal (R320). An outlet
        # stopped this way is not stamped, so it keeps its place at the front of the rotation.
        # The engagement epoch (R614), captured BEFORE the check that lets this outlet's first request go: its step runs from here to the
        # stamp, waits included, so a Stop pressed and cleared again anywhere inside it is read below as a Stop, as when the switch is still
        # engaged. Taken after the check, a Stop landing between the two would be counted into the epoch and missed.
        epoch = kill_switch_epoch()
        if kill_switch_active():
            break
        try:
            sm_report = discover_sitemap_urls(fetcher, domain, max_urls=max_pages)
            if update_source_sitemap_url(session, source, sm_report):
                # Written before the walk below fetches: the fetcher hands a connection back only for a session with nothing pending, so a staged row would make it decline for the whole walk.
                session.commit()
            if kill_switch_engaged_since(epoch):
                break  # a discovery cut short by the Stop found "no sitemap" only because it was stopped: no BFS fallback either
            if sm_report.urls:
                attempted = 0
                for url in sm_report.urls[:max_pages]:
                    outcome = ingest_url(session, source, url, fetcher=fetcher)
                    if kill_switch_engaged_since(epoch):
                        # a page the Stop refused or cut was not an attempt; one that was fetched and stored before it was, and the rest of the
                        # walk would each be refused
                        if outcome.result is not IngestResult.FETCH_FAILED:
                            attempted += 1
                        break
                    attempted += 1
                sitemap_urls_ingested += attempted
            else:
                from src.stats.ingest import crawl_start_url_for

                report = crawl_source(
                    session, source, fetcher=fetcher, config=cfg,
                    start_url=crawl_start_url_for(source),
                )
                pages_fetched += report.pages_fetched
                feed_links = getattr(report, "feed_links", None)
                if feed_links:
                    from src.ingest.feed_proposals import record_links

                    # staged here and made durable by the stamp's commit below (R852: proposals only)
                    feed_proposals += record_links(session, source_id, feed_links)
            if kill_switch_engaged_since(epoch):
                break  # stopped inside this outlet's step (or stopped and cleared again, R614): what it fetched is kept, but it was not crawled
            now = datetime.now(UTC)
            source.last_crawled_at = now
            # The outlet was crawled once; its other feeds are not due again before the rest of the rotation.
            session.query(Source).filter(Source.domain == domain, Source.id != source_id).update(
                {Source.last_crawled_at: now}, synchronize_session=False)
            # The stamp above is a write (the sibling feeds' update is a bulk statement, which takes the single-writer gate at once): commit
            # it HERE, or the next outlet's sitemap discovery and page walk run with the gate held, and the fetcher's release declines a
            # session that has written. Field 9931cffe: this lane held the gate for 2,933 s, 2,666 s of it between statements.
            session.commit()
            sources_crawled += 1  # counted once the stamp is durable: an outlet whose commit failed was rolled back and is not crawled
        except Exception as exc:  # noqa: BLE001 - one source's failure must not skip the rest
            log_failure(_LOG, f"crawl supplement: source {domain!r} failed", exc, level=logging.WARNING)
            # What this outlet had written and not committed goes with it: left, it would carry the gate into the next outlet's fetches.
            session.rollback()
            # Row 526 (R869): the failed outlet is counted by its exception's class and still stamped, so it takes its turn at the back
            # of the rotation like a crawled one. Left unstamped it stayed first in ``_select_crawl_candidates`` and took a slot of every
            # pass. Not after a Stop: a Stop is the person's setting, not the outlet's outcome, so a stopped outlet is neither counted nor
            # stamped and keeps its place (the rule above). The stamp is its own transaction; a stamp that cannot be written is logged
            # and the lane goes on with the next outlet.
            if not kill_switch_engaged_since(epoch):
                sources_failed += 1
                kind = type(exc).__name__
                failed_kinds[kind] = failed_kinds.get(kind, 0) + 1
                try:
                    now = datetime.now(UTC)
                    session.query(Source).filter(Source.domain == domain).update(
                        {Source.last_crawled_at: now}, synchronize_session=False)
                    session.commit()
                except Exception as stamp_exc:  # noqa: BLE001 - one source's failure must not skip the rest
                    log_failure(_LOG, f"crawl supplement: stamping failed source {domain!r} failed", stamp_exc, level=logging.WARNING)
                    session.rollback()
    out: dict[str, object] = {
        "sources_crawled": sources_crawled,
        "pages_fetched": pages_fetched,
        "sitemap_urls_ingested": sitemap_urls_ingested,
        "feed_proposals": feed_proposals,
    }
    if sources_failed:  # present only when an outlet failed (no permanent zero line), with the kinds beside it
        out["sources_failed"] = sources_failed
        out["failed_kinds"] = failed_kinds
    return out


def _lane_step_backfill(session, fetcher, settings: SchedulerSettings) -> dict:
    """C15 (2026-07-24 throughput brief, S-E slice 2): advance one bounded
    slice of the persisted archive-backfill queue -- a newly-qualified
    source's sitemap-enumerated HISTORY. Sources are enqueued automatically on
    qualification success (src.catalog.qualification.evaluate_and_stamp's
    caller); this ride-along only DRAINS the queue, it never enqueues.
    Task-manager visible (mirrors the qualification ride-along's own token)."""
    from src.ingest.archive_backfill import advance_backfill
    from src.monitoring import tasks as _bgtasks

    tok = _bgtasks.register(
        "backfill", "backfilling a newly-qualified source's archive",
        detail=f"up to {settings.archive_backfill_per_pass} page(s)",
    )
    try:
        return advance_backfill(
            session, fetcher, per_pass=settings.archive_backfill_per_pass
        )
    finally:
        _bgtasks.finish(tok)


# Registry (kept separate from _LANE_KINDS so a "reserved, not yet runnable"
# kind can exist in the ladder table with no step to call -- none reserved
# today; every kind in _LANE_KINDS now has a step).
_LANE_STEPS = {
    "markets": _lane_step_markets,
    "calendar": _lane_step_calendar,
    "law": _lane_step_law,
    "hazards": _lane_step_hazards,
    "world_discovery": _lane_step_world_discovery,
    "qualification": _lane_step_qualification,
    "country_data": _lane_step_country_data,
    "crawl": _lane_step_crawl,
    "backfill": _lane_step_backfill,
}


def run_housekeeping_lane(session, fetcher, settings: SchedulerSettings) -> dict:
    """One lane invocation: run every DUE housekeeping kind, ladder-ordered,
    each isolated so one kind's failure never skips the rest (mirrors
    ``_process_source``'s per-source isolation). Stops taking on NEW kinds
    (never interrupts one mid-flight) once the memory guard engages -- the
    same wind-down discipline the pass itself uses (``_PassWindDown``)."""
    from src.ingest.fetch_release import wrap_fetcher
    from src.scheduler import memguard

    # S1.0, second site. The lane is ONE session shared by every kind, held for
    # the whole invocation -- and it runs on a background thread CONCURRENTLY
    # with the next collection pass, so on the small tier its single held
    # connection is a third of the pool the workers were just taught not to
    # hoard. `_lane_step_crawl` additionally runs the very ingest_url shape
    # `_process_source` now protects. Pairing here covers every kind at once,
    # the same way `_process_source` covers every call reached from the worker
    # loop. Honest limit: a kind that leaves the session DIRTY across its own
    # fetch loop (crawl mutates SourceMetadata without committing) is correctly
    # DECLINED by the guard and gets no benefit until its first commit.
    fetcher = wrap_fetcher(fetcher, session)

    out: dict[str, dict] = {}
    order = _lane_kind_order(_lane_pending_kinds(settings))
    for i, kind in enumerate(order):
        if memguard.memory_guard.engaged:
            out["_paused"] = {"reason": "memory pressure", "remaining": order[i:]}
            break
        _storage = storage_guard.storage_guard.admit()
        if _storage is not None:
            out["_paused"] = {"reason": f"storage ({_storage})", "remaining": order[i:]}
            break
        if transport_stopped(fetcher):
            out["_paused"] = {"reason": "fetch_mode_changed", "remaining": order[i:]}  # row 1349: the next lane has its own fetcher
            break
        step = _LANE_STEPS.get(kind)
        if step is None:
            continue  # a reserved-but-not-yet-runnable kind (e.g. "crawl" pre-C3)
        if kind == "law" and damage.registry.latched("law"):
            # The law lane's FILE was reported damaged: its writer waits, the other steps do not
            # (database/damage.py -- the latch is per file).
            out[kind] = {"skipped": "database-damaged"}
            _activity(f"lane:{kind}", out[kind], settings)  # said, not silent
            continue
        # The step is named for the pool watch and the write gate's journal: a connection this thread checks out while the step runs is
        # listed under ``lane:<kind>``, and a ``gate_hold`` record that names no request names the work instead. A fixed label (the kinds
        # are a fixed set), never built from a path or a name.
        label_token = pool_watch.set_endpoint(f"lane:{kind}")
        try:
            out[kind] = step(session, fetcher, settings)
            # No kind hands the next one a session that still holds the single-writer gate: the next kind's fetches would run with it held
            # (the fetcher's release declines a session that has written).
            session.commit()
            _activity(f"lane:{kind}", out[kind], settings)
        except Exception as exc:  # noqa: BLE001 - one kind's failure must not skip the rest
            log_failure(_LOG, f"housekeeping lane: {kind} failed", exc, level=logging.WARNING)
            out[kind] = {"error": True}
            _activity(f"lane:{kind}", out[kind], settings)
            # Every step shares this ONE session -- a failure that left it
            # mid-transaction (an uncaught OperationalError, not just an
            # IntegrityError a step already handles itself) would otherwise
            # cascade into every REMAINING kind in this lane also failing,
            # not just the one that actually broke (transversal audit 09,
            # 2026-07-25; the same class this file's own docstring already
            # names for the collector's write path).
            session.rollback()
        finally:
            pool_watch.reset_endpoint(label_token)
    return out


def _ensure_storage_supervisor() -> None:
    """Make sure the storage guard's supervisor runs whenever collection can (R112 review S7).

    A boot with ``OO_NO_SCHEDULER=1`` starts none, and collection started afterwards over the
    API would then be sampled only at pass boundaries: an operator's override must be bounded by
    the floor, which only the supervisor's own ticks read, so it is started here. Idempotent,
    zero network, and a failure to start it never stops collection from starting."""
    try:
        storage_guard.start()
    except Exception as exc:  # noqa: BLE001 - the guard is a safety net, never a reason not to start
        log_failure(_LOG, "storage guard supervisor could not be started", exc, level=logging.WARNING)


def _maint_memory_refusal() -> str | None:
    from src.scheduler import memguard

    # A property, not a call. Under memory pressure no write-gate work is added.
    return "memory_pressure" if memguard.memory_guard.engaged else None


def _maint_storage_refusal() -> str | None:
    # A pinned WAL or a nearly full drive: maintenance writes are exactly the work that must not start (they append to the file the
    # guard is bounding), even while the operator's override lets collection itself continue.
    engaged = storage_guard.storage_guard.enabled() and storage_guard.storage_guard.engaged
    return "storage_pressure" if engaged else None


def _maint_damage_refusal() -> str | None:
    # The database reported the corpus file damaged: vacuum, cleanup and checkpoints rewrite pages of exactly the file that cannot be
    # read in full.
    return "database_damage" if damage.registry.corpus_latched() else None


def _maint_check_refusal() -> str | None:
    # The check after an unexpected stop is still reading the files: not a moment to rewrite them.
    return "database_check" if damage.registry.verifying() else None


def _log_pause_in_force() -> bool:
    """The write-ahead log's pause (``storage_guard.log_pause_in_force``); an unreadable guard is read as no pause."""
    try:
        from src.scheduler.storage_guard import log_pause_in_force

        return bool(log_pause_in_force())
    except Exception as exc:  # noqa: BLE001 - a probe must never break a caller
        log_failure(_LOG, "the storage guard could not be read; not holding the owed briefing refresh back", exc, level=logging.WARNING)
        return False


class StartGate:
    """What a gated collection thread waits on before it runs anything (R756): opened, or cancelled. The loop's and the one-off run's
    threads take it as an argument (``_loop_recorded(gate)``, ``_do_run(gate=...)``), so their targets stay the methods themselves.

    ``POST /api/scheduler/start`` and ``/run-now`` make the thread first and open the network after. When they then decline to open it (a
    Stop engaged the switch while the thread was being made), they CANCEL the gate, and the thread returns without running its target: a
    pass that would run with every fetch refused, and a loop left "running" under airplane mode, are what the cancel is for."""

    def __init__(self) -> None:
        self._decided = threading.Event()
        self._go = False

    def open(self) -> None:
        self._go = True
        self._decided.set()

    def cancel(self) -> None:
        self._decided.set()

    def wait(self) -> bool:
        """Block until opened or cancelled; True when opened."""
        self._decided.wait()
        return self._go


class BackgroundScheduler:
    """Daemon-thread scheduler with explicit start/stop and non-overlapping run-now.

    ``run_once_fn`` and ``settings_provider`` are injectable so tests can run the
    state machine with no DB, network, or real waiting. The first run happens
    immediately on start; subsequent runs wait ``interval_minutes`` (interruptibly,
    so :meth:`stop` returns promptly).
    """

    def __init__(self, *, run_once_fn=None, settings_provider=None):
        self._run_once_fn = run_once_fn or self._default_run_once
        self._settings_provider = settings_provider or load_settings
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._run_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._active = False
        self._started_at: datetime | None = None
        self._last_run: datetime | None = None
        self._next_run: datetime | None = None
        self._last_result: dict | None = None
        self._last_error: str | None = None
        # Inter-pass gap in continuous mode (instance attr so tests can shrink it).
        self._continuous_gap_s = _CONTINUOUS_GAP_S
        # How often a memory pause re-polls the guard (instance attr for tests).
        self._mem_pause_poll_s = 5.0
        # The storage pause re-reads the (non-blocking) latch this often; the guard's own
        # supervisor is what samples the drive, so this only bounds how soon a release shows.
        self._storage_pause_poll_s = 2.0
        # How often, WHILE paused, to actively reclaim memory (gc + malloc_trim +
        # library caches) so a pause caused by allocator retention resumes instead
        # of sticking until restart (instance attr for tests). 0 = every poll.
        self._mem_reclaim_interval_s = _mem_reclaim_interval_s()
        # A10 off-peak maintenance: throttle + last-run monotonic stamp (instance
        # attrs so tests can drive them). 0.0 = due on the first idle window.
        self._maint_interval_s = _maint_interval_s()
        self._last_maint = 0.0
        self._last_maintenance: dict | None = None
        # C6 (field diagnostics 2026-09-11): WHY a maintenance window was skipped.
        # The hourly snapshot recorder rides this lane, and the field measured "31
        # hourly samples" over a SIXTEEN-DAY window -- about 1.9 a day where hourly
        # would be ~384, with a five-day hole in the middle. The recorder was never
        # broken; it simply was not CALLED, because every early return below yielded
        # the window in silence. A dropped sample that leaves no trace is
        # indistinguishable from an hour in which nothing happened, so the gaps could
        # not be explained by anything in the bundle. Counted by reason, so they can.
        self._maint_skips: dict[str, int] = {}
        # The guards whose last read FAILED (``_read_maint_guard``): the first failure of each is a WARNING, repeats are DEBUG, and a clean
        # read re-arms it.
        self._maint_unreadable: set[str] = set()
        # S4.1 duty-cycle fix (field-feedback 2026-07-23): the whole-corpus
        # briefing recompute runs in its own background thread (see
        # _refresh_briefing_async); this lock makes overlapping refreshes
        # non-overlapping-but-never-queued (a busy refresh means THIS pass's
        # cycle is skipped, not stacked), and the thread ref lets tests wait
        # for it deterministically.
        self._briefing_bg_lock = threading.Lock()
        self._briefing_thread: threading.Thread | None = None
        # S-B/C1 (2026-07-24 throughput brief): the housekeeping lane's own
        # non-overlapping lock + thread ref, same non-overlapping-never-queued
        # shape as the briefing lock above.
        self._lane_lock = threading.Lock()
        self._lane_thread: threading.Thread | None = None
        self._last_lane_result: dict | None = None
        # S2.5 (b): the two heavy tail consumers -- the housekeeping lane and the
        # whole-corpus briefing recompute -- were each non-overlapping WITH
        # THEMSELVES and free to run CONCURRENTLY with each other, on a box the
        # field report describes as two cores. This lock serialises them: whoever
        # kicks first runs first, the other WAITS (bounded) rather than skipping
        # outright, because skipping on contention would let the earlier kick --
        # always the lane -- starve the briefing refresh permanently.
        self._heavy_tail_lock = threading.Lock()
        self._heavy_tail_waits = 0  # bounded waits that gave up (observability)
        # Field test 2026-11-14 (row 64, report 4.3): the briefing refresh gave up after its 900 s wait behind the
        # housekeeping lane four to seven times per instance, and a pass lasts about a day, so a skipped cycle left Home
        # that old. A refresh that gives up now leaves this set, and the lane starts it the moment it lets go of the
        # heavy-tail lock (``_run_owed_briefing``), so the wait never ends in a skipped cycle twice for one pass.
        self._briefing_owed = False
        # Session A §4 concurrency-skeptic finding (2026-07-24, HIGH): an exclusive
        # operation (a restore) pausing the CONTINUOUS loop via .stop() left run_now()
        # completely unaware -- run_now() spawns its own _do_run() thread gated ONLY on
        # self._active, never on is_running()/self._thread, so a single manual "Run now"
        # click (or its API) during a restore silently defeated the whole "own the
        # machine" isolation the restore's enlarged cache/worker-count claims to have.
        # This flag is INDEPENDENT of the loop thread's own running state (it must hold
        # even when the loop was already stopped before the restore began, e.g. under
        # airplane mode) -- see hold_exclusive/release_exclusive below.
        # R383: COUNTED, not one boolean. Two operations that overlap (a diagnostics bundle's window inside a standalone restore) each
        # hold one claim, and the first to finish takes off only its own: with one boolean it lowered the restore's hold too, and "Run now"
        # or a Start then put collection back on the machine in the middle of the restore. Read through ``_exclusive_hold`` (count > 0).
        self._exclusive_holds = 0
        # R367 (F2 of the read of #1607): the stop signal of a pass that no loop owns. ``_stop`` belongs to the loop thread and ``stop()`` used to
        # return before setting it when that thread was not running, so a "Run now" pass (the shape on a machine that booted in airplane mode) was
        # never asked to wind down and an exclusive operation's wait spent its whole bound on it. Set by ``stop()`` only while a pass is in
        # flight and the loop is not running; cleared at the start of every pass, under the same lock, so it can never outlive the pass it was for.
        self._pass_stop = threading.Event()
        # A ``start()`` refused during an exclusive hold is remembered, not lost: the operation began with the loop stopped (``was_paused`` False),
        # so its resume would otherwise never start anything, and the machine would end up online and not collecting. Consumed by the resume.
        self._start_deferred = False

    # -- lifecycle --------------------------------------------------------- #

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, gate: StartGate | None = None) -> bool:
        """Start the scheduling loop. Returns False if it was already running, or while an exclusive operation holds the machine.

        ``gate`` (R756): when given, the loop's thread is made and started but waits on it before it runs anything, so a caller can open the
        network only once the thread exists -- a start that cannot make its thread then never opened anything. The caller MUST open or
        cancel it (``POST /api/scheduler/start`` does, in a ``finally``); a cancelled loop thread exits without running, so ``is_running()``
        turns false again.

        The hold (R367, F5 of the read of #1607) is refused here exactly as :meth:`run_now` refuses it: the Start button, the network toggle going
        online and the unattended start would otherwise put the loop back in the middle of an import, whose dialog says collection is paused. A
        refused start is REMEMBERED (:meth:`take_deferred_start`) and the operation's resume honours it, so it is delayed, never lost. The resume
        releases the hold BEFORE it calls this (:func:`resume_after_exclusive_operation`), and ``status()["exclusive_hold"]`` says why a start was
        refused (the API; the UI does not read it). The hold is checked and the thread created in ONE lock region, so a pause that claims the hold
        cannot find the loop not yet running and leave it starting under the operation.
        """
        if self.is_running():
            return False
        _ensure_storage_supervisor()
        with self._state_lock:
            if self._exclusive_hold:
                self._start_deferred = True
                return False
            if self.is_running():  # a second start() that got here first
                return False
            self._stop.clear()
            previous = (self._thread, self._started_at)
            self._started_at = datetime.now(UTC)
            self._thread = threading.Thread(target=self._loop_recorded, args=(gate,) if gate is not None else (), name="oo-scheduler", daemon=True)
            try:
                self._thread.start()
            except Exception:
                # ``Thread.start()`` raises RuntimeError ("can't start new thread") before the target runs when the process is out of
                # threads: nothing was started, so ``status()`` keeps saying when the loop LAST started rather than a start that never
                # happened, and no never-started thread is held as the loop. Only an ``Exception`` says that: CPython catches nothing
                # else around the thread's creation, and an interrupt (a ``BaseException``) that lands while ``start()`` waits for the new
                # thread to report in leaves ``ident`` still None although the OS thread exists and is about to run the loop. The record
                # then stays, because dropping it would let the next ``start()`` run a second loop beside the first.
                if self._thread.ident is None:
                    self._thread, self._started_at = previous
                raise
        _clear_resume_abandoned()  # a loop is running again: the claim that nothing would resume it is over
        return True

    def take_deferred_start(self) -> bool:
        """Was a start refused during the hold that has just ended? Reads and clears the memory (the resume's one question)."""
        with self._state_lock:
            deferred, self._start_deferred = self._start_deferred, False
        return deferred

    def _loop_recorded(self, gate: StartGate | None = None) -> None:
        """The loop, bracketed by the two ledger events the chronology reads its bar from
        (RR-10, 2026-09-24): collection started, collection stopped. Recorded HERE, on
        the loop's own thread, because every way collection starts or stops passes
        through this thread's start and exit -- the network toggle, an exclusive
        operation's pause and resume, the release run, a shutdown -- while the call sites
        that ASK for a stop cannot say when the loop actually exited (``stop()``'s join is
        bounded, and a pass deep in a write can outlive it by many minutes). A process
        that dies with the loop running records no stop; the chronology closes the
        stretch at the session's end instead."""
        if gate is not None and not gate.wait():
            return  # cancelled before it began (R756): no pass, no ledger pair, and is_running() turns false again
        _ledger_collection(True)
        failure: str | None = None
        try:
            self._loop()
        except BaseException as exc:
            failure = type(exc).__name__
            raise
        finally:
            _ledger_collection(False, stop_requested=self._stop.is_set(), failure=failure)

    def stop(self, timeout: float = 10.0) -> bool:
        """Signal the loop to stop and join it. Returns False if it wasn't running."""
        if not self.is_running():
            with self._state_lock:
                if self._active:
                    self._pass_stop.set()  # a "Run now" pass: see ``_pass_stop``; the return value stays "the loop was not running"
            return False
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        with self._state_lock:
            self._next_run = None
        return True

    def run_now(self, gate: StartGate | None = None) -> bool:
        """Trigger an immediate one-off run in a worker thread (``gate``: as in :meth:`start`, R756).

        Returns False if a run (scheduled or manual) is already in progress, OR
        an exclusive operation currently holds the machine (see
        :meth:`hold_exclusive` -- a Session A §4 concurrency-skeptic fix,
        2026-07-24: this used to check ONLY ``self._active``, so a manual "Run
        now" during a paused-for-restore window silently spawned a full
        collection pass concurrently with it, defeating the whole point of the
        pause), so runs never overlap and stampede a source.
        """
        # Audit finding 2026-07-17 (L4): read under _state_lock, matching every OTHER
        # instance field it protects -- the real overlap guarantee is _run_lock (a
        # real threading.Lock acquired non-blocking in _do_run), so this quick check
        # was already safe in practice (a bare bool read/write is GIL-atomic and a
        # stale read here at worst spawns a thread that immediately no-ops on the
        # lock), but consistent locking removes the reliance on that implicit fact.
        with self._state_lock:
            if self._active or self._exclusive_hold:
                return False
        _ensure_storage_supervisor()
        threading.Thread(target=self._do_run, kwargs={"gate": gate} if gate is not None else {}, name="oo-scrape-now", daemon=True).start()
        return True

    def hold_exclusive(self, claim: list[bool] | None = None) -> None:
        """Claim the machine for an exclusive operation (a restore): blocks every
        future :meth:`run_now` call until :meth:`release_exclusive`. Independent
        of the continuous loop's own running state -- must hold even when the
        loop was already stopped (e.g. under airplane mode) before the exclusive
        operation began, since a manual "Run now" would otherwise still compete
        for CPU/the single-writer gate with it regardless of the loop's state.

        ``claim`` (R383): a list the caller keeps; ``True`` is appended to it in the same locked step that takes the claim, so the caller
        always knows whether it holds one, even when an interrupt lands right after this returns, and releases exactly its own."""
        with self._state_lock:
            if self._exclusive_holds == 0:
                self._start_deferred = False  # a FRESH claim: only a start refused during this hold is the operation's to honour
            self._exclusive_holds += 1  # counted (R383): a claim made inside another's hold neither erases its deferral nor ends its hold
            if claim is not None:
                claim.append(True)

    def release_exclusive(self, *, hand_over_start: bool = False) -> tuple[bool, bool]:
        """The other half of :meth:`hold_exclusive`: one claim off, by the operation that took it (R383: the hold is counted, so a release
        by anyone else ends somebody else's claim).

        Returns ``(hold_ended, start_wanted)`` decided in ONE locked step with the release, so two operations that end together cannot
        lose a start between them. When this was the LAST claim, ``hold_ended`` is True and ``start_wanted`` is the start refused during
        the hold (consumed here). When another claim still stands, the hold goes on: ``hand_over_start`` (this operation stopped a running
        loop) is queued behind it as a deferred start, and ``(False, False)`` says there is nothing to start now. Floored at zero.
        """
        with self._state_lock:
            self._exclusive_holds = max(0, self._exclusive_holds - 1)
            if self._exclusive_holds == 0:
                wanted, self._start_deferred = self._start_deferred, False
                return True, wanted
            if hand_over_start:
                self._start_deferred = True
            return False, False

    def _pass_should_stop(self) -> bool:
        """What the pass asks before each source: the loop's stop, or the stop aimed at a pass no loop owns."""
        return self._stop.is_set() or self._pass_stop.is_set()

    def holds_exclusive(self) -> bool:
        """Is the machine currently claimed for an exclusive operation?"""
        with self._state_lock:
            return bool(self._exclusive_hold)

    @property
    def _exclusive_hold(self) -> bool:
        """Any claim outstanding (R383: the hold is a count; this is the old boolean's reading of it). Callers hold ``_state_lock``."""
        return self._exclusive_holds > 0

    # -- internals --------------------------------------------------------- #

    def _loop(self) -> None:
        while not self._stop.is_set():
            # RSS memory guard (P0.3 E3): while engaged, PAUSE between passes —
            # loudly (phase + status carry the real numbers), resumably (the
            # guard re-polls and releases itself when memory recovers; stop()
            # still interrupts promptly). Holding here holds NOTHING: no
            # session, no gate, no permit — deadlock-free by construction.
            self._wait_while_memory_paused()
            if self._stop.is_set():
                break
            # The storage guard, the same way: a pinned WAL or a nearly full drive pauses
            # BETWEEN passes (in-flight work finished already), visibly, and it resumes by
            # itself when the supervisor sees the log reset or space return.
            self._wait_while_storage_paused()
            if self._stop.is_set():
                break
            self._do_run()
            if self._stop.is_set():
                break
            # A10: off-peak keyword maintenance runs HERE, in the idle window right
            # after a pass — collector-idle, mutually exclusive with any run-now
            # (holds _run_lock), throttled off-peak, interruptible by stop(). This
            # replaces the old pass-tail coupling (warm_cache no longer reconciles).
            self._run_off_peak_maintenance()
            if self._stop.is_set():
                break
            settings = self._settings_provider()
            if getattr(settings, "continuous", True):
                # Continuous (the default): passes run back-to-back with only a
                # short, interruptible gap. While the operator is online the
                # corpus fills permanently — "scraping never stops" (maintainer
                # 2026-06-13). Going offline stops the thread (scheduler_stop),
                # so the loop needs no separate online gate.
                gap_s = max(0.0, self._continuous_gap_s)
            else:
                # Legacy cadence: one pass, then idle ``interval_minutes``.
                gap_s = max(1, settings.interval_minutes) * 60
            with self._state_lock:
                self._next_run = datetime.now(UTC) + timedelta(seconds=gap_s)
            self._stop.wait(gap_s)

    def _wait_while_memory_paused(self) -> None:
        """Block (interruptibly) while the memory guard is engaged.

        Re-polls the guard on a short cadence so recovery is noticed within
        seconds; the paused state is visible as phase 'paused-low-memory'
        (rides the collect job + scheduler status). Returns immediately when
        the guard is disabled or healthy.
        """
        import time as _t

        from src.scheduler import memguard

        waited = False
        last_reclaim = _t.monotonic()  # the pass boundary just reclaimed; next at +interval
        while not self._stop.is_set() and memguard.memory_guard.poll():
            if not waited:
                waited = True
                # No pass will start while paused: a stale next_run would
                # otherwise render as a live countdown in the UI (honesty).
                with self._state_lock:
                    self._next_run = None
                _LOG.warning(
                    "collection paused (low memory): %s — resumes when memory "
                    "recovers or on operator action",
                    (memguard.memory_guard.state().get("reason") or "memory pressure"),
                )
            # Re-asserted EVERY iteration: a concurrently finishing run-now
            # pass clears the phase in its finally, which would otherwise
            # leave an hours-long pause looking like idle (skeptic finding).
            _phase_set("paused-low-memory")
            # ACTIVE reclaim while paused (P0.3 follow-up, field 2026-07-09: "scraping
            # stops after a few hours"). The pause otherwise just spins re-polling —
            # so a pause caused by allocator retention (glibc arenas holding freed
            # pages, library caches) NEVER recovers and collection sticks until
            # restart. Periodically hand freed/freeable memory back to the OS so the
            # next poll sees the drop and the guard RESUMES. Holds no lock / session /
            # gate here (deadlock-free), throttled, best-effort. A genuine leak
            # (retained references) still can't be freed — the guard correctly stays
            # engaged, and the diagnostics/perf export pinpoints the growth.
            now = _t.monotonic()
            if now - last_reclaim >= self._mem_reclaim_interval_s:
                last_reclaim = now
                try:
                    from src.scheduler.hygiene import release_pass_state

                    release_pass_state()
                except Exception as exc:  # noqa: BLE001 - reclaim is best-effort, never blocks resume
                    log_failure(_LOG, "memory-pause reclaim failed", exc, level=logging.DEBUG)
            self._stop.wait(max(0.01, self._mem_pause_poll_s))
        if waited and current_phase() == "paused-low-memory":
            # Guarded clear: never wipe a phase a just-started pass owns.
            _phase_set(None)

    def _wait_while_storage_paused(self) -> None:
        """Block (interruptibly) while the storage guard is engaged.

        Holds nothing: no session, gate or permit (the drain runs on the guard's own
        supervisor thread, never here). The paused state is visible as phase
        ``paused-wal-pinned`` or ``paused-low-disk`` and in ``status()['storage_guard']``.
        Returns at once when the guard is disabled or healthy, or while the operator's
        override ("Resume anyway", R112) holds: ``admit()`` is None then.

        The supervisor is what RELEASES the latch (fresh readings, the drain), and starting
        collection starts it (:func:`_ensure_storage_supervisor`). Should it not be running (it
        failed to start), this loop takes the readings and the drain itself, so a pause can never
        outlive the condition that caused it.
        """
        waited = False
        shown: str | None = None
        while not self._stop.is_set():
            g = storage_guard.storage_guard
            g.poll_and_drain_unsupervised()  # a no-op while the supervisor thread runs
            kind = g.admit()
            if kind is None:
                break
            phase = {
                "disk": storage_guard.PHASE_DISK,
                "damage": storage_guard.PHASE_DAMAGE,
                "verifying": storage_guard.PHASE_VERIFY,
            }.get(kind, storage_guard.PHASE_WAL)
            if not waited:
                waited = True
                # No pass will start while paused: a stale next_run would render as a
                # live countdown in the UI (honesty).
                with self._state_lock:
                    self._next_run = None
                if kind == "verifying":
                    # Not a limit either: the app is reading the data files after an unexpected stop, and
                    # the pause ends by itself when that ends (database/verify.py).
                    _LOG.warning(
                        "collection paused (database check): the app is checking the data files after an "
                        "unexpected stop -- it resumes when the check ends"
                    )
                elif kind == "damage":
                    # Not a reading that clears: the latch is the database's own report of a damaged
                    # file, and only starting collection again releases it (database/damage.py).
                    _LOG.warning(
                        "collection paused (database damage): %s -- it resumes when collection is "
                        "started again",
                        storage_guard.storage_guard.state().get("reason") or "the database reported damage",
                    )
                else:
                    _LOG.warning(
                        "collection paused (storage, %s): %s -- resumes by itself, or on operator "
                        "action",
                        kind,
                        storage_guard.storage_guard.state().get("reason") or "storage pressure",
                    )
            # Re-asserted EVERY iteration: a concurrently finishing run-now pass clears the
            # phase in its finally, which would otherwise leave an hours-long pause
            # looking like idle (the memory pause's own lesson).
            _phase_set(phase)
            shown = phase
            self._stop.wait(max(0.01, self._storage_pause_poll_s))
        if waited and current_phase() == shown:
            # Guarded clear: never wipe a phase a just-started pass owns.
            _phase_set(None)

    def _do_run(self, gate: StartGate | None = None) -> None:
        # A "Run now" thread waits for the route to open the network first, and returns without running if it declined (R756).
        if gate is not None and not gate.wait():
            return
        # Skip if another run holds the lock (manual + scheduled racing).
        if not self._run_lock.acquire(blocking=False):
            return
        with self._state_lock:
            # Before ``_active``: a stop() that finds the pass active signals THIS pass, never the previous one. A pass that begins UNDER the hold (a
            # "Run now" that passed its check an instant before it was claimed, after ``stop()`` had seen no pass) starts already stopped.
            if self._exclusive_hold:
                self._pass_stop.set()
            else:
                self._pass_stop.clear()
            self._active = True
        started = datetime.now(UTC)
        started_mono = time.monotonic()
        report: dict = {"started_at": started.isoformat(timespec="seconds")}
        # Q1020 = a: every run is the press lane; there is no per-run mode to read.
        report["lane"] = "press"
        _pass_counts_reset()
        try:
            result = self._run_once_fn()
            with self._state_lock:
                self._last_run = datetime.now(UTC)
                self._last_result = result
                self._last_error = None
            report["ok"] = True
            report["result"] = result
        except Exception as exc:  # noqa: BLE001 - record, never crash the thread
            log_failure(_LOG, "scheduled scrape run failed", exc, level=logging.WARNING)
            # A pass that died of a FULL DRIVE latches the storage guard now, instead of the
            # next pass starting into the same failure (one machine logged fourteen in a row).
            storage_guard.storage_guard.note_error(exc, "collect pass")
            with self._state_lock:
                self._last_run = datetime.now(UTC)
                self._last_error = type(exc).__name__
            report["ok"] = False
            report["error"] = type(exc).__name__
            report["pass_counts"] = _pass_counts_for_error()
        finally:
            # Between-pass memory hygiene (P0.3 E1): release per-pass state at
            # the run boundary — never mid-worker; the pool is joined and the
            # run session closed by the time we get here. Measured + recorded
            # on the run report so the effect is auditable, never guessed.
            from src.scheduler.hygiene import run_pass_hygiene

            # S0.5: the checkpoint inside run_pass_hygiene takes the write gate, whose
            # acquire has no timeout — a pass that hangs here leaves no trace at all
            # today, because record_run is BELOW it.
            with _tail_phase("hygiene", pass_id=report.get("pass_id")):
                hygiene = run_pass_hygiene()
            if hygiene:
                report["hygiene"] = hygiene
            # CUST-1 (field round 2026-09-24): custody INGEST entries that failed during
            # ingest are written HERE, marked late -- at the pass boundary, never on the
            # per-article path, where the read they need would compete for the very pool
            # whose exhaustion caused them. Bounded, and recorded on the run report.
            with _tail_phase("custody-late", pass_id=report.get("pass_id")):
                custody_late = _drain_owed_custody()
            if custody_late:
                report["custody_late"] = custody_late
            # Row 75 (field test 2026-11-14): the per-source article counter is otherwise recounted only in the idle
            # window, which a continuously collecting machine never gets; recount the sources this pass (and any other
            # writer since) gave articles to.
            with _tail_phase("source-counters", pass_id=report.get("pass_id")):
                source_counters = _catch_up_source_counters()
            if source_counters:
                report["source_counters"] = source_counters
            report["finished_at"] = datetime.now(UTC).isoformat(timespec="seconds")
            # One auditable line per run (WP3/RM-06); best-effort by design.
            from src.scheduler.runlog import record_run

            with _tail_phase("record-run", pass_id=report.get("pass_id")):
                record_run(report)
            _tail_journal_trim()
            # The storage guard's tail measure: if it first refused while this pass was in
            # flight, how much did the drive lose before the pass ended (what the disk
            # reserve protects). A no-op otherwise; never raises.
            storage_guard.storage_guard.note_pass_ended(started_mono)
            _phase_set(None)
            with self._state_lock:
                self._active = False
            self._run_lock.release()

    def _note_maint_skip(self, reason: str) -> None:
        """Count a yielded maintenance window BY REASON (C6).

        Cheap and lock-free-ish on purpose: this runs on every scheduler loop
        iteration, and the throttle case fires most of them, so it must not become an
        instrument that costs more than the thing it measures (the 2026-08-06 lesson).
        A plain dict increment under the state lock is enough -- these are counters
        read by a human, never a control input.
        """
        with self._state_lock:
            self._maint_skips[reason] = self._maint_skips.get(reason, 0) + 1

    def _read_maint_guard(self, guard: str, refusal: Callable[[], str | None]) -> str | None:
        """The reason ``guard`` refuses this maintenance window, ``None`` when it does not. A guard that cannot be read refuses
        (``guard_unreadable``) and is named in the log: the guards keep vacuum, cleanup and checkpoints off a damaged file and a full
        drive, so an unreadable one is not read as clear. The first failure of a guard is a WARNING (a guard that keeps failing stops
        off-peak maintenance for good, and the window asks again every loop), the repeats are DEBUG, and a read that works re-arms it."""
        try:
            reason = refusal()
        except Exception as exc:  # noqa: BLE001 - never raises into the loop; the window is skipped instead
            with self._state_lock:
                first = guard not in self._maint_unreadable
                self._maint_unreadable.add(guard)
            log_failure(
                _LOG,
                f"off-peak maintenance skipped: the {guard} guard could not be read",
                exc,
                level=logging.WARNING if first else logging.DEBUG,
            )
            return "guard_unreadable"
        with self._state_lock:
            self._maint_unreadable.discard(guard)
        return reason

    def _run_off_peak_maintenance(
        self, *, should_stop: Callable[[], bool] | None = None, continuation: bool = False
    ) -> bool:
        """A10: run the budgeted keyword maintenance in the collector-idle window.

        Mutually exclusive with any collect pass — takes ``_run_lock`` NON-BLOCKING
        so a concurrent run-now is never contended (and, if a run-now owns the lock,
        maintenance simply yields this window). While it holds the lock it sets
        ``_active`` + a labelled ``"maintenance"`` phase, so a concurrent
        :meth:`run_now` HONESTLY returns ``False`` ("busy, retry") instead of a false
        ``True`` + a silently-dropped pass, and ``status()`` shows the scheduler busy
        (never idle-while-holding-the-write-gate). The write-gate work is thus never
        concurrent with collection writes — the A10 point. Throttled to
        ``_maint_interval_s`` so it does not fire every 5 s gap, skipped under memory
        pressure, and interruptible (``_stop``). Best-effort; never raises into the loop.

        ``should_stop`` is for the ONE caller that is not this scheduler's own loop:
        :mod:`src.scheduler.offline_maintenance`, which runs the same window while the
        loop is stopped (airplane mode) and so cannot use ``_stop`` -- a stopped
        loop's ``_stop`` is set for good, which would read as "stopping" forever.

        ``continuation`` runs ONLY the keyword cleanup's resume (the orphan prune is
        budget-bounded and reports ``complete: false`` until its sweep finishes), skipping
        the interval throttle -- so an offline instance with millions of orphans converges
        pass after pass instead of one pass per throttle interval. Every other guard
        (stop, memory pressure, the run lock) is unchanged. Returns whether the window
        ran."""
        import time as _t

        stop = should_stop or self._stop.is_set
        if stop():
            self._note_maint_skip("stopping")
            return False
        now = _t.monotonic()
        if (
            not continuation
            and self._last_maint
            and now - self._last_maint < self._maint_interval_s
        ):
            self._note_maint_skip("throttled")
            return False  # off-peak throttle: not due yet
        # In order: memory, storage, a damaged corpus file, the check after an unexpected stop. A guard that cannot be READ refuses the
        # window and is named (``guard_unreadable`` here, the guard in the log): they exist to keep maintenance off a file or a drive that
        # is already in trouble, so "could not tell" is not read as "clear".
        refusal = (
            self._read_maint_guard("memory", _maint_memory_refusal)
            or self._read_maint_guard("storage", _maint_storage_refusal)
            or self._read_maint_guard("database damage", _maint_damage_refusal)
            or self._read_maint_guard("database check", _maint_check_refusal)
        )
        if refusal is not None:
            self._note_maint_skip(refusal)
            return False
        if not self._run_lock.acquire(blocking=False):
            # THE ONE THAT EXPLAINS THE FIELD GAP: a continuously-collecting machine
            # holds this lock essentially always, so this window -- and the hourly
            # snapshot riding it -- is yielded over and over with nothing recorded.
            self._note_maint_skip("collect_pass_owns_lock")
            return False  # a run-now pass owns the lock — yield this window
        # Mirror _do_run's busy signal: with the lock held but _active False, a
        # concurrent run_now would gate on _active, spawn a pass, fail the lock
        # acquire and silently no-op while replying started:true (skeptic finding).
        # Setting _active + a labelled phase makes run_now honestly return False and
        # status() show the scheduler busy for the (bounded) maintenance window.
        with self._state_lock:
            self._active = True
        _phase_set("maintenance")
        try:
            if continuation:
                from src.scheduler.maintenance import run_cleanup_continuation

                result = run_cleanup_continuation(should_stop=stop)
            else:
                self._last_maint = now
                from src.scheduler.maintenance import run_idle_maintenance

                result = run_idle_maintenance(should_stop=stop)
            with self._state_lock:
                self._last_maintenance = result
            _activity("idle-maintenance", result)
            return True
        except Exception as exc:  # noqa: BLE001 - never let maintenance break the loop
            log_failure(_LOG, "off-peak maintenance failed", exc, level=logging.WARNING)
            return False
        finally:
            _phase_set(None)
            with self._state_lock:
                self._active = False
            self._run_lock.release()

    def _refresh_briefing_async(self) -> bool:
        """S4.1 duty-cycle fix (field-feedback 2026-07-23, two maintainer diagnostics
        exports measuring 65%/48% duty cycle -- 3-8 min inter-pass gaps on BOTH a
        2-core and an 8-core box): ``refresh_briefing`` is a single-core, whole-corpus
        recompute (home-cards alone measured up to ~268s on a 2-core reference box)
        that used to run SYNCHRONOUSLY at the tail of every pass, blocking the very
        next pass's "collecting" phase from starting until it finished -- a large
        share of the measured gap, and one that barely shrinks with more CPU (a
        single-core recompute; the fast box's own gap only improved ~1.4x on 2.7x
        compute). It is READ-MOSTLY (writes only its own file cache + the watch
        evaluation, both already single-writer-gated like every other write in the
        app) so it is handed to its OWN background thread with a FRESH session --
        the caller returns immediately after kicking it off, letting the scheduler
        loop start the next pass's collection concurrently while this finishes.
        Best-effort + NON-OVERLAPPING (never queued): if a previous refresh is still
        running when a later pass finishes, that pass's cycle is skipped outright --
        the corpus grows incrementally between passes, so missing one refresh is
        harmless, the same "occasionally skipped, never stacked" posture the other
        ride-alongs (world-discovery, qualification) already use. Tracked in the task
        manager (kind="briefing") like those ride-alongs, rather than as a scheduler
        phase -- it can now genuinely overlap the next pass's OWN phase.
        """
        if not self._briefing_bg_lock.acquire(blocking=False):
            _LOG.info("background briefing refresh still running; skipping this cycle")
            return False

        try:
            # The import is inside the guard too: a failure here must free the lock like any other (the module is long loaded in practice).
            from src.briefing.service import cache_path_for_a_new_run, pinned_cache_path

            # Resolved here, before the thread exists, and pinned inside it: a thread that asked ``data_dir()`` at each read and write could land
            # the cache in a different folder than the one it started in (R355; the same mechanism as ``service._bg_refresh``).
            cache_path = cache_path_for_a_new_run()
        except Exception as exc:  # noqa: BLE001 - a background refresh must never crash the scheduler
            log_failure(_LOG, "background briefing refresh not started: the cache folder could not be resolved", exc, level=logging.WARNING)
            self._briefing_bg_lock.release()
            return False

        def _run() -> None:
            from src.database.session import session_scope
            from src.monitoring import tasks as _bgtasks

            tok = _bgtasks.register("briefing", "refreshing the Home briefing")
            ran = False  # row 1114: a trim only after a refresh that ran (not after the heavy-tail give-up)
            try:
                from src.briefing.service import refresh_briefing

                # S2.5 (b): never concurrent with the housekeeping lane.
                if not self._acquire_heavy_tail("briefing refresh"):
                    self._briefing_owed = True  # the lane runs it when it ends (``_run_owed_briefing``)
                    return
                ran = True
                try:
                    with pinned_cache_path(cache_path), session_scope() as session:
                        refreshed = refresh_briefing(session)
                        # A refresh that kept the cached feed (memory short, or an enclosing
                        # deadline that left no cards) did not act: a ledger line saying N cards
                        # were surfaced would be false.
                        if not (isinstance(refreshed, dict) and refreshed.get("kept_reason")):
                            _activity("briefing", refreshed)
                finally:
                    self._heavy_tail_lock.release()
            except Exception as exc:  # noqa: BLE001 - a background refresh must never crash the thread
                log_failure(_LOG, "background briefing refresh failed", exc, level=logging.WARNING)
            finally:
                _bgtasks.finish(tok)
                self._briefing_bg_lock.release()
                # Row 1114: the session is closed and both locks let go; give the pages the refresh freed back.
                if ran:
                    try:
                        from src.scheduler.hygiene import release_after_burst

                        release_after_burst("a briefing refresh")
                    except Exception:  # noqa: BLE001 - the trim (and its import) never replaces this work's outcome
                        pass
                # A give-up whose lane ended while this thread still held the lock above: that lane's
                # ``_run_owed_briefing`` could not start a refresh then, so the last of the two to finish does.
                if self._briefing_owed and not self._heavy_tail_lock.locked():
                    self._run_owed_briefing()

        self._briefing_thread = threading.Thread(
            target=_run, daemon=True, name="oo-briefing-bg"
        )
        return self._start_detached(self._briefing_thread, self._briefing_bg_lock, "background briefing refresh")

    def _run_owed_briefing(self) -> None:
        """Start the briefing refresh a give-up left owed, once the heavy-tail lock is free.

        Called by the lane right after it releases that lock, and by the refresh that gave up as its own thread ends (the
        lane can end while that thread still holds ``_briefing_bg_lock``, and then the lane's call cannot start anything):
        whichever comes last starts it. It stays owed, and nothing is started, while the scheduler is stopping, while an
        exclusive operation holds the machine (a restore), or while the write-ahead log's pause is in force (a whole-corpus
        read is exactly what holds the log back; ``service._bg_refresh`` stands aside for the same reason); the next lane
        end or give-up asks again, and the pass-tail refresh runs as usual meanwhile. The flag is put back when the start
        did not happen (another refresh holds ``_briefing_bg_lock``, or no thread could be started). Best-effort: a failure
        is logged and never reaches the caller."""
        if not self._briefing_owed:
            return
        try:
            if self._stop.is_set() or self.holds_exclusive() or _log_pause_in_force():
                return
            self._briefing_owed = False
            if not self._refresh_briefing_async():
                self._briefing_owed = True
        except Exception as exc:  # noqa: BLE001 - the caller's end must never be broken by the owed refresh
            log_failure(_LOG, "the owed briefing refresh could not be started", exc, level=logging.WARNING)

    def whole_corpus_work_running(self) -> bool:
        """True while the pass-tail briefing refresh or the heavy-tail housekeeping holds its lock.

        A read, never a wait: the Home briefing's marker repair asks this and skips a poll when it
        is true, so a repair never overlaps the scheduler's own whole-corpus work (S2.5 b)."""
        return self._briefing_bg_lock.locked() or self._heavy_tail_lock.locked()

    def _heavy_tail_timeout_s(self) -> float:
        try:
            return max(0.0, float(os.getenv("OO_HEAVY_TAIL_WAIT_S", "") or 900.0))
        except (TypeError, ValueError):
            return 900.0

    def _acquire_heavy_tail(self, who: str) -> bool:
        """Serialise the two whole-corpus tail consumers (S2.5 b).

        WAITS rather than skipping on contention, bounded: the lane is always
        kicked first, so a skip-on-contention would mean the briefing refresh
        essentially never ran on a busy machine -- trading one duty-cycle
        problem for a permanently stale Home. The bound stops a wedged consumer
        pinning the other's thread forever; giving up is logged and counted,
        never silent. At most one waiter per consumer exists by construction
        (each already holds its own non-overlapping lock before reaching here).
        ``OO_HEAVY_TAIL_WAIT_S=0`` restores an unbounded wait.
        """
        timeout = self._heavy_tail_timeout_s()
        got = (
            self._heavy_tail_lock.acquire(timeout=timeout)
            if timeout > 0
            else self._heavy_tail_lock.acquire()
        )
        if got:
            return True
        self._heavy_tail_waits += 1
        _LOG.warning(
            "%s gave up after %.0fs waiting for the other heavy tail consumer; "
            "skipping this cycle",
            who,
            timeout,
        )
        return False

    def _kick_housekeeping_lane(self) -> None:
        """S-B (2026-07-24 throughput brief, C1): move the serial network
        ride-alongs (markets/calendar/law/hazards/world-discovery/
        qualification/country-data -- see ``run_housekeeping_lane``) off the
        pass thread, generalizing ``_refresh_briefing_async``'s shape: its OWN
        session + fetcher (never the pass's -- "never two writers on one
        cursor" for world-discovery/qualification still holds, since writes
        still serialise through the single process-wide writer gate
        regardless of which session initiates them), non-overlapping (a lane
        already running means THIS pass's kick is skipped, never queued -- the
        same "occasionally skipped, never stacked" posture the briefing
        refresh already uses -- the corpus/candidates grow incrementally
        between passes, so missing one kick is harmless), task-manager-visible,
        and airplane-aware (refuses up front rather than attempting a lane
        full of individually-refused fetches).
        """
        if not self._lane_lock.acquire(blocking=False):
            _LOG.info("housekeeping lane still running; skipping this cycle's kick")
            return

        def _run() -> None:
            from src.database.session import session_scope
            from src.ingest import kill_switch_active
            from src.monitoring import tasks as _bgtasks
            from src.safety.fetcher import make_fetcher

            tok = _bgtasks.register(
                "housekeeping", "background housekeeping (markets/calendar/law/discovery)"
            )
            try:
                if kill_switch_active():
                    self._last_lane_result = {"skipped": "airplane mode engaged"}
                    return
                # S2.5 (b): never concurrent with the briefing recompute.
                if not self._acquire_heavy_tail("housekeeping lane"):
                    self._last_lane_result = {"skipped": "another heavy tail consumer is running"}
                    return
                try:
                    settings = self._settings_provider()
                    fetcher = make_fetcher()
                    with session_scope() as session:
                        self._last_lane_result = run_housekeeping_lane(session, fetcher, settings)
                finally:
                    self._heavy_tail_lock.release()
                    self._run_owed_briefing()
            except Exception as exc:  # noqa: BLE001 - a background lane must never crash the thread
                log_failure(_LOG, "housekeeping lane failed", exc, level=logging.WARNING)
            finally:
                _bgtasks.finish(tok)
                self._lane_lock.release()

        self._lane_thread = threading.Thread(
            target=_run, daemon=True, name="oo-housekeeping-lane"
        )
        self._start_detached(self._lane_thread, self._lane_lock, "housekeeping lane")

    @staticmethod
    def _start_detached(thread: threading.Thread, lock: threading.Lock, what: str) -> bool:
        """Start a pass-tail thread whose ``_run`` releases ``lock`` when it ends, or, when the thread cannot be started, release it here.

        ``Thread.start()`` raises ``RuntimeError`` ("can't start new thread") when the process is out of threads, before the target has run:
        the lock the caller took would then be held for the life of the process, every later pass would skip this launch as "still
        running", and ``whole_corpus_work_running`` would read true forever. A thread that never got an ident never ran, so its ``finally`` will
        never release; one that did run releases for itself, and releasing again here would raise. A launch is best-effort, so the failure is
        logged and the pass goes on (the launch is due again at the next pass)."""
        try:
            thread.start()
        except Exception as exc:  # noqa: BLE001 - a background launch must never crash the pass tail
            log_failure(_LOG, f"{what}: Thread.start() failed", exc, level=logging.WARNING)
            if thread.ident is None:
                lock.release()
            return thread.ident is not None
        return True

    def _held_back(self, launch: str, held: list[str]) -> bool:
        """Is this detached launch of the pass tail held back by an exclusive operation? The hold winds a pass down but a pass's tail
        still ran whole, and four of its steps start threads or jobs that OUTLIVE the pass (the first-run preflight job, the housekeeping lane,
        the langdetect job, the briefing refresh): they would run on into the restore's working-copy span, past the wait that sees only the
        pass's own thread. A skipped launch is not evaluated (whether it was due is not asked: the preflight runs once ever, the langdetect
        watchdog has an opt-out), so what is reported is "skipped", never "due and held back"; each re-evaluates its own condition at the next
        pass, so nothing is lost. The hold only (a plain Stop keeps today's behaviour: it trips the kill switch, which the lane already honours). Check-then-act:
        a hold claimed between this read and the launch still lets that one launch through, which is the same window the pass thread itself
        has before it reads the stop."""
        if not self.holds_exclusive():
            return False
        held.append(launch)
        return True

    def _default_run_once(self) -> dict:

        from src.database.session import session_scope
        from src.safety.fetcher import make_fetcher

        settings = self._settings_provider()
        fetcher = make_fetcher()
        run_started = datetime.now(UTC)
        # Same identity CollectionMonitor stamps on its samples, so the pass-tail
        # journal (S0.5) and the collector ring join on one key.
        _pass_id = run_started.isoformat(timespec="seconds")
        held: list[str] = []  # the detached launches an exclusive hold kept this tail from starting (see _held_back)
        with session_scope() as session:
            # COLLECT ARTICLES FIRST (maintainer 2026-06-18: "it took 3-5 minutes
            # to get the first article"). The first-run source/feed preflight, the
            # per-pass calendar auto-import and the field-test instrumentation used
            # to run BEFORE the scrape — so over a slow transport (Tor) the operator
            # waited minutes, watching the activity chip sit on a market feed (FRED,
            # the first sampled index) while NO article had landed. The real
            # collection now runs FIRST so articles flow within seconds; all the
            # best-effort housekeeping below piggybacks AFTER it. Robots is enforced
            # LIVE per fetch (EthicalFetcher, fail-closed), so scraping before the
            # preflight LOG is written is safe — the log is instrumentation, not a gate.
            _phase_set("collecting")
            # Hand the pass this scheduler's own stop event: stop()/
            # pause_for_exclusive_operation() then takes effect within one source
            # rather than one whole pass (field report 2026-07-29 -- importing while
            # collecting ran 3-5x slower because the pause could not actually reach
            # an in-flight pass).
            result = run_scrape_once(session, fetcher, settings, should_stop=self._pass_should_stop)
            _activity("collection-pass", result, settings)
            # Opt-in drop-folder export (WP3/RM-06): write the new-articles
            # delta into the operator's local folder. Best-effort; off when
            # export_dir is empty (the default).
            if settings.export_dir:
                try:
                    from src.scheduler.runlog import export_delta

                    path = export_delta(
                        session, started_at=run_started, export_dir=settings.export_dir
                    )
                    if path:
                        result["delta_export"] = path
                except Exception as exc:  # noqa: BLE001 - never fail the scrape on export
                    log_failure(_LOG, "delta drop-folder export failed", exc, level=logging.WARNING)

            # --- Background housekeeping: best-effort, AFTER the articles, so it
            # never delays the first one. The task manager labels this phase honestly
            # ("background tasks: markets · calendars · checks") so the lingering
            # market/calendar fetches are understood, not mistaken for a stall. ---
            _phase_set("background")
            # First-ever scrape: preflight the enabled sources once (reachability +
            # robots verdicts -> per-source settings + a shareable JSONL log), then the
            # NON-source targets (maintainer-ruled 2026-06-10): robots per feed host +
            # a per-provider sample of the bundled calendar/market feeds, into the
            # shareable data/feed_preflight.jsonl. Once, ever. Done here, not at app
            # boot: boot must stay offline; this run is already going to the network.
            #
            # PRH-23: as a TASK-MANAGER-VISIBLE JOB, not inline on this thread. Between
            # them the two halves are up to 50 source checks plus one robots read per
            # feed host plus the samples -- many minutes over Tor, during which the task
            # manager could only show the coarse "background" phase, so a first launch
            # looked stalled while the app was working correctly. The job names the host
            # it is on, counts them, and offers an honest Cancel. Same work, same order,
            # same bounds, same once-only gate; see src/monitoring/preflight_job.py for
            # why the overlap it introduces is bounded and why it takes its own session.
            with _tail_phase("first-run-preflight", pass_id=_pass_id):
                from src.monitoring import preflight_job

                started_pf = None if self._held_back("first-run-preflight", held) else preflight_job.kick(fetcher)
                if started_pf is not None:
                    _activity("first-run-preflight")
                    _LOG.info("first-run preflight: started as job %s", preflight_job.JOB_KIND)
            # S-B (2026-07-24 throughput brief, C1): calendar auto-import, market
            # auto-load, and law auto-track (+ its AI change-summary follow-up) —
            # each a real Tor fetch — used to run HERE, serially, on the pass
            # thread (measured as a large share of the 3-8 min inter-pass gap on
            # both a 2-core and an 8-core field machine). They now ride the
            # HOUSEKEEPING LANE (see run_housekeeping_lane above): a non-
            # overlapping background thread with its own session/fetcher, so
            # this pass's tail no longer waits on them. Kicked ONCE, here, so it
            # starts as early as possible in the tail (still after the real
            # scrape and the first-run preflights above, so it never delays the
            # first article). Their opt-outs (auto_import_calendars/
            # auto_track_law) are honoured inside the lane's own pending-kinds
            # check (_lane_pending_kinds), not here.
            with _tail_phase("lane-kick", pass_id=_pass_id):
                if not self._held_back("housekeeping-lane", held):
                    self._kick_housekeeping_lane()
            # Field-test instrumentation (live-test cycles): exercise every fetch
            # surface once and log verbatim outcomes for the maintainer's debug
            # bundle. OPT-IN since 0.1 (OO_FIELD_TEST=1 enables — a public tag
            # must not auto-instrument by default); see src/monitoring/
            # field_test.py. Runs HERE (the operator's own collect pass), never
            # at boot.
            try:
                from src.monitoring import field_test

                if field_test.enabled():
                    field_test.run_field_test(session, fetcher)
            except Exception as exc:  # noqa: BLE001
                log_failure(_LOG, "field-test instrumentation failed", exc, level=logging.WARNING)
            # Offline source discovery (WP5/RM-19): budgeted, DB-only, and its
            # outcome lands in the run report -- background, never hidden.
            try:
                from src.discovery import run_discovery

                # S2.4: its OWN session, not the pass's.
                #
                # Discovery's savepoint used to live inside the pass session, so when
                # its flush hit SQLITE_BUSY_SNAPSHOT SQLAlchemy issued ROLLBACK TO
                # SAVEPOINT without RELEASE, the stale outer transaction survived, and
                # session_scope's final commit raised PendingRollbackError -- marking a
                # four-hour pass ok:false over a best-effort side feature. A separate,
                # short-lived session cannot poison the pass whatever happens inside it.
                with _tail_phase("discovery", pass_id=_pass_id):
                    with session_scope() as _disc_session:
                        result["discovery"] = run_discovery(
                            _disc_session, per_run=settings.discovery_per_run
                        )
                _activity("discovery", result["discovery"], settings)
            except Exception as exc:  # noqa: BLE001 - never fail the scrape on discovery
                log_failure(_LOG, "offline source discovery failed", exc, level=logging.WARNING)
            # S-B (2026-07-24 throughput brief, C1): world-discovery, qualification,
            # and country-data (each a bounded, budget-gated network ride-along —
            # WORLD source-discovery per maintainer ruling 2026-07-15, qualification
            # per the 0.3 CLOSE GATE ruling clause (c), country-data per the
            # 2026-07-24 field-feedback Session A §2 ruling) now ride the
            # HOUSEKEEPING LANE with hazards/calendar/law/markets (see
            # run_housekeeping_lane above + the C1 kick just before the field-test
            # block) instead of running serially here. Every find still stays a
            # DISABLED source for review (automation covers DISCOVERY, never
            # enabling); ongoing refresh of an already-loaded indicator is still the
            # separate stats.subscriptions.refresh_due call on the markets lane
            # (``auto_refresh_stat_subscriptions``, Q1020 = a),
            # so the two never duplicate work.
            # AUTO-ON-INGEST (opt-in): run every enabled, run_on_ingest custom AI
            # extractor over the most recent articles. Best-effort + bounded; with no
            # auto prompts (the default) it is one empty query, so zero cost. NEVER
            # inline at ingest (a local model in the scrape hot path would stall it) —
            # here, post-pass, off the article path; skip_existing means only NEW
            # articles cost a model call. Results are ai_keyword rows (the AI lens),
            # never the trusted index.
            try:
                from src.ai_layer.auto import run_auto_on_ingest

                _auto = run_auto_on_ingest(session)
                if _auto.get("ran"):
                    result["ai_auto"] = _auto
                    _activity("ai-auto", _auto, settings)
            except Exception as exc:  # noqa: BLE001 - never let AI extraction break a scrape
                log_failure(_LOG, "auto-on-ingest extraction failed", exc, level=logging.WARNING)
            # AUTO-START language detection (2026-07-24 field-feedback Session A §1, ruled
            # default-ON): a cheap watchdog that (re)starts the CONTINUOUS AI language-
            # detection job whenever it is idle, the local model is available, and unknown-
            # language candidates exist -- opt-out via AppSettings.ai_langdetect_auto. The
            # job itself is loopback Ollama inference (airplane-safe, §7) running on its own
            # thread, resilient to transient outages (retries with backoff) -- this need not
            # fire more than once to drain a whole backlog over many future passes.
            try:
                from src.api.ai import advance_langdetect_auto_start

                _ld = {} if self._held_back("langdetect-auto", held) else advance_langdetect_auto_start(session)
                if _ld.get("enabled"):
                    result["langdetect_auto"] = _ld
                    if not _ld.get("skipped"):  # it started the job; a skip did nothing
                        _activity("langdetect-auto", _ld, settings)
            except Exception as exc:  # noqa: BLE001 - never fail the scrape on the AI-layer watchdog
                log_failure(_LOG, "language-detection auto-start ride-along failed", exc, level=logging.WARNING)
            # Auto source-metadata enrichment (local, zero-network): deduce each
            # source's topic tags from the keywords it actually publishes and union
            # them into Source.tags. Freshness-gated (~daily) so it is usually a
            # no-op; best-effort; opt-out via auto_enrich_sources. This is the
            # "automatic on install" half -- the networked Wikidata source_type pass
            # stays a consented Diagnostics action (it egresses to Wikidata).
            try:
                if getattr(settings, "auto_enrich_sources", True):
                    from src.analytics.source_topics import run_auto_source_enrichment

                    # S2.4: its own session, for the same reason as discovery above.
                    with _tail_phase("source-enrichment", pass_id=_pass_id):
                        with session_scope() as _enr_session:
                            _enr = run_auto_source_enrichment(_enr_session)
                    if _enr.get("ran"):
                        _activity("source-enrichment", _enr, settings)
                    if _enr.get("ran") and _enr.get("sources_updated"):
                        result["source_enrich"] = _enr
                        _LOG.info("source auto-enrichment: %s", _enr)
            except Exception as exc:  # noqa: BLE001 - never fail the scrape on enrichment
                log_failure(_LOG, "source auto-enrichment failed", exc, level=logging.WARNING)
            # S-B (2026-07-24 throughput brief, C1): the hazard snapshot + weather
            # SIGNAL refresh (Wave 4 J; session=session so a freshly-saved snapshot
            # is also ingested as corpus Articles -- zero extra network) now rides
            # the HOUSEKEEPING LANE (see run_housekeeping_lane above) instead of
            # running serially here. Opt-out (auto_track_signals) is honoured inside
            # the lane's own pending-kinds check.
            # Precompute + cache the Home briefing so it loads instantly. S4.1
            # (duty-cycle fix, see _refresh_briefing_async's docstring): this used
            # to run synchronously here, blocking the next pass's collection from
            # starting until the whole-corpus recompute finished. It now kicks off
            # a background thread with its OWN session and returns immediately --
            # the phase stays "background" through to the return (the recompute is
            # tracked as its own task-manager entry, not a scheduler phase, since it
            # can now genuinely outlive this pass).
            with _tail_phase("briefing-refresh-kick", pass_id=_pass_id):
                if not self._held_back("briefing-refresh", held):
                    self._refresh_briefing_async()
            if held:
                result["tail_launches_skipped_by_exclusive_operation"] = held
                _LOG.info("pass tail: %s not evaluated, an exclusive operation holds the machine (each is evaluated again at the next pass)", ", ".join(held))
            return result

    # -- introspection ----------------------------------------------------- #

    def status(self) -> dict:
        from src.scheduler import memguard

        s = self._settings_provider()
        # Read outside the state lock (the guard has its own lock; no nesting).
        guard_state = memguard.memory_guard.state()
        storage_state = storage_guard.storage_guard.state()
        with self._state_lock:
            return {
                "running": self.is_running(),
                "active": self._active,
                "exclusive_hold": bool(self._exclusive_hold),  # why a start is refused: an import or restore owns the machine
                # how many operations hold it (R383): a count that stays above zero with nothing running is a claim that was never released
                "exclusive_holds": int(self._exclusive_holds),
                "start_deferred": bool(self._start_deferred),  # a refused start is queued behind the hold and starts when it ends
                "started_at": self._started_at.isoformat() if self._started_at else None,
                "last_run": self._last_run.isoformat() if self._last_run else None,
                "next_run": self._next_run.isoformat() if self._next_run else None,
                "last_result": self._last_result,
                "last_error": self._last_error,
                "settings": s.to_dict(),
                "progress": current_progress(),
                "phase": current_phase(),
                # Pass recycling honesty (P0.3 E2): how many sources the last
                # pass boundary deferred — they run FIRST next pass.
                "deferred_carryover": deferred_carryover_count(),
                # C6: why maintenance windows were yielded, by reason, since this
                # process started. The hourly snapshot recorder rides that lane, so
                # these counts are what turn an unexplained gap in the series into a
                # stated one. Process-scoped and never persisted -- after a restart
                # they honestly read empty rather than implying a quiet run.
                "maintenance_skips": dict(self._maint_skips),
                # RSS memory guard (P0.3 E3): the loud paused-low-memory state
                # with the real numbers — never a silent stall.
                "memory_guard": guard_state,
                # The storage guard (2026-09-30, ranks 1/2/6): the WAL pinned past this
                # machine's limit, or the drive nearly full, with the real numbers and the
                # plain-words reason -- a collection pause must never read as idle.
                "storage_guard": storage_state,
                # A10 off-peak maintenance: the last idle-window keyword-maintenance
                # tally (reconcile + cleanup), so its complete:false disclosure is
                # visible in the scheduler status. None until it first runs.
                "last_maintenance": self._last_maintenance,
                # P5 (2026-09-10): why a pass may be running fewer workers than the
                # operator configured. Both caps existed and neither reached the task
                # manager, so a pass at one worker of a configured fifty read as "the
                # app got slow". Rides the payload that window ALREADY polls, for the
                # reason memory_guard and machine_floor do.
                "concurrency": _concurrency_block(s),
                # SCHED-1: a resume still waiting for the previous pass to exit. Rides the
                # payload the Schedule tab already polls; None when nothing is pending.
                "resume_pending": resume_pending(),
                # The other end of that story: the loop thread AND the watcher thread were both refused, so nothing will resume collection
                # until the operator starts it. Names the class of each refusal, never its words. None when nothing is abandoned.
                "resume_abandoned": resume_abandoned(),
            }

    def _compute_plan(self, settings: SchedulerSettings, last: dict | None) -> dict:
        """The preview on a session of its own (the refresh thread's, never a request's)."""
        from src.database.session import SessionLocal

        session = SessionLocal()
        try:
            return plan_preview(session, settings, last_result=last)
        finally:
            session.close()

    def activity(self, session=None) -> dict:
        """The collection-activity panel's payload: status + plan + transfer rates.

        Polled by three surfaces, so it must not wait on the database pool: with no ``session``
        (the endpoint's form) the plan preview comes from :mod:`src.scheduler.plan_cache` -- the
        last good preview, labelled with its age, refreshed by at most one background thread.
        A caller that already owns a session (tests, a one-shot report) passes it and gets the
        synchronous, uncached computation.
        """
        from src.ingest.fetch_verdict import fetch_failed_reasons
        from src.monitoring.activity import activity_monitor
        from src.monitoring.collect_perf import get_latest
        from src.scheduler.plan_cache import plan_cache

        with self._state_lock:
            last = self._last_result
        settings = self._settings_provider()
        plan = (
            plan_preview(session, settings, last_result=last)
            if session is not None
            else plan_cache.get(settings, lambda: self._compute_plan(settings, last))
        )
        return {
            **self.status(),
            "plan": plan,
            # The last housekeeping lane's own tallies (calendar import + the
            # progressive calendar-feed VERIFICATION, law, discovery, ...). It was
            # computed and stored but never exposed, so a ride-along's work was
            # invisible; ruling 11 requires the verification to be VISIBLE in the
            # task manager, and this is the payload that window already polls.
            "housekeeping": self._last_lane_result,
            # Break the last pass's fetch_failed count down by reason (Tor-403 vs
            # DNS vs connect vs …) so the number is never a mystery. Reads the flat
            # "ff:<reason>" tally keys; empty when the last pass had no failures.
            "fetch_failed_reasons": fetch_failed_reasons(last),
            "per_host_rates": activity_monitor.per_host_rates(),
            # The app's OWN measured download rate (kbit/s, wall-clock) + the latest
            # bandwidth-governor sample, so the Collect UI can show target vs actual.
            "download_rate_kbps": activity_monitor.download_rate_kbps(),
            "collect_perf": get_latest(),
        }


# Process-wide singleton (created lazily; no thread starts at import).
_scheduler: BackgroundScheduler | None = None


def get_scheduler() -> BackgroundScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = BackgroundScheduler()
    return _scheduler


# ONE exclusive window across a whole import (field ruling 2026-07-29 item 10:
# "collection does NOT resume between backups -- a multi-backup run is ONE
# import"). Each volume restore pauses collection for its own duration, so a
# 6-backup run used to pause and RESUME five times in the middle, re-opening
# the very race the pause exists to close.
#
# The mechanism is an explicitly OWNED window, not a nesting counter. A counter
# was the first cut and it was wrong: it self-corrects only under perfect
# pairing, so ONE unbalanced pause anywhere (a bug, an odd exception path, a
# test) leaves it permanently elevated and every later pause silently becomes a
# no-op -- collection would keep running through every subsequent import with
# nothing reporting it. The macOS lane caught exactly that.
#
# Instead: :func:`exclusive_window` is the sole writer, setting and restoring the
# flag in its own try/finally, and the two standalone functions only READ it. An
# imbalance inside the window therefore cannot corrupt anything.
#
# Process-wide (not thread-local) because the nesting is genuinely CROSS-THREAD:
# the import queue opens the window on its worker thread, while each restore it
# drives runs on a thread the sub-manager spawns.
_EXCL_LOCK = threading.Lock()
_EXCL_WINDOW = False
_EXCL_TOKEN = 0
#: How many windows are open right now, and what the flag held before the first of them: windows from two threads OVERLAP without
#: nesting (a backup's window on a job thread, an encryption's on a request thread), so "restore what I found on entry" is wrong for
#: the one that leaves first. Changed only by :func:`exclusive_window`, in its own try/finally, so an imbalance elsewhere cannot move it.
_EXCL_DEPTH = 0
_EXCL_BASE = False
#: A window of the set paused collection: the LAST window out resumes it, whichever one paused.
_EXCL_PAUSED = False
#: The claims the windows of the set took on the scheduler's hold (R383): released by the LAST window out, whichever one took them.
_EXCL_CLAIMS: list[bool] = []


def exclusive_window_open() -> bool:
    """True while an outer exclusive window (an import run) holds the machine."""
    with _EXCL_LOCK:
        return _EXCL_WINDOW


def owns_the_machine() -> bool:
    """Is an exclusive operation genuinely holding this machine right now?

    THE PREDICATE THE THROUGHPUT KNOBS SHOULD ALWAYS HAVE USED (field report
    2026-07-30: a re-index running at ~2 articles/sec). Those knobs -- all-cores
    re-index workers, the enlarged merge cache, the wide commit batch -- were gated
    on ``was_paused``, the return of :func:`pause_for_exclusive_operation`. But that
    is a LIVENESS answer ("did I stop a running collection loop?"), and it is False
    in two situations where the machine is in fact owned MORE completely, not less:

      * a FRESH INSTALL, or any app that has not gone online -- boot engages
        airplane mode and starts no scheduler, so ``stop()`` returns False because
        there was nothing to stop;
      * every item of an import QUEUE, because the queue's own
        :func:`exclusive_window` already paused collection and the per-item pause
        correctly declines to do it twice.

    In both, every knob silently reverted to its conservative default -- most
    damagingly ``OO_REINDEX_COMMIT_BATCH``'s 1, and the un-enlarged merge cache.
    A guard named for a safety property has to enforce that property; this one was
    answering a different question than the one its call sites were asking.

    OWNERSHIP is what ``hold_exclusive()`` records, and it is claimed
    UNCONDITIONALLY by both :func:`pause_for_exclusive_operation` and
    :func:`exclusive_window` -- its own docstring says it "must hold even when the
    loop was already stopped (e.g. under airplane mode)", which is exactly the
    fresh-install case. So this answers the real question, and it stays False when
    no exclusive operation is running, which is the direction that matters: a knob
    turned on while collection could still be scraping is the situation the
    conservative defaults exist for.

    Degrades to False if the scheduler cannot be reached -- an unknown ownership is
    treated as "not owned", never assumed."""
    if exclusive_window_open():
        return True
    try:
        return bool(get_scheduler().holds_exclusive())
    except Exception:  # noqa: BLE001 - unknown ownership is never assumed ownership
        return False


def exclusive_window_token() -> int:
    """A stable identity for the CURRENT exclusive window; 0 when none is open.

    Lets work that should happen ONCE PER RUN (rather than once per item of a run)
    recognise "still the same run" without any plumbing through the queue and its
    sub-managers. MONOTONIC and never reused -- it only ever counts up, so a later
    window can never be mistaken for an earlier one (the project's own recorded
    "never key on something that can recur" rule; ``id()``-style keys are exactly
    what that lesson forbids)."""
    with _EXCL_LOCK:
        return _EXCL_TOKEN if _EXCL_WINDOW else 0


@contextmanager
def exclusive_window(timeout: float = 10.0, *, resume_retries: int = 19) -> Iterator[bool]:
    """Hold ONE exclusive window for everything nested inside it.

    Pauses background collection on entry and resumes it on exit -- once, for the
    whole block, however many individual operations run inside. Yields the same
    ``was_paused`` fact :func:`pause_for_exclusive_operation` returns, for callers
    that tune themselves on whether exclusivity was actually confirmed.

    Re-entrant and imbalance-proof: an inner ``with`` leaves the window standing, so only
    the LAST block out ever lowers the flag and resumes. That holds for windows that
    OVERLAP without nesting too (one opened on a job thread, one on a request thread, the
    first to enter not the last to leave): each exit takes one off the count, and the
    window that finds the count at zero restores what the first one found and resumes
    collection if any window of the set paused it. (The first cut restored, on every exit,
    the value ITS entry found; for a window that began inside another and ended after it,
    that lowered the flag under the survivor and raised it again for good.)

    ``resume_retries`` is passed to :func:`resume_after_exclusive_operation` by the window
    that resumes: a request handler passes 0, so it does not sit in the retry loop (up to 19
    x 30 s) while a lingering pass winds down; the pending-resume watcher takes over."""
    global _EXCL_TOKEN, _EXCL_WINDOW, _EXCL_DEPTH, _EXCL_BASE, _EXCL_PAUSED, _EXCL_CLAIMS
    already = exclusive_window_open()
    # The flag is raised AFTER the pause and lowered BEFORE the resume, so this
    # window's own pause/resume go through the SAME guarded functions everything
    # else uses rather than a private copy of the logic. Raising it first would be
    # self-defeating: the pause would read its own flag and decline to pause.
    #
    # The pause and the count are INSIDE the ``try`` (R171): the pause holds the scheduler (``hold_exclusive``) before it stops it, so an
    # interrupt delivered anywhere between that and the old ``try`` left collection held for good (and, once the count was taken, the
    # depth up for good). ``counted`` is set in the same step as the depth, so the ``finally`` lowers the depth only for a window that
    # raised it. If the interrupt lands before the pause has REPORTED (between the stop and the ``was_paused =`` store), ``was_paused`` is
    # still False and the ``finally`` releases the hold without starting the loop (it cannot tell whether the stop happened): the worst case
    # is a scheduler that is neither held nor running, which the operator's Start button puts right. After the pause has reported, the
    # resume is exact: the ``finally`` raises the paused flag itself when ``was_paused`` is set, so an interrupt between the report and the
    # body's own raising of it (a Python-level lock wrapper, as the tests model one, has that gap; a C lock practically has none) still
    # resumes what the pause stopped.
    was_paused = False
    counted = False
    claim: list[bool] = []  # this window's claim on the scheduler's hold, if its pause took one (R383)
    try:
        # EVERY window pauses, a nested one included (R383, security read of B3 delta 2): inside an open window the pause takes this window's
        # own claim and stops nothing; a window that read ``already`` while another was closing finds none open and pauses for real, so no
        # window ever runs without a claim (Start and Run now refused) and with the loop still running.
        was_paused = pause_for_exclusive_operation(timeout=timeout, claim=claim)
        with _EXCL_LOCK:
            if was_paused:
                _EXCL_PAUSED = True  # before the count: a window that is interrupted next still resumes what it stopped
            if _EXCL_DEPTH == 0:
                _EXCL_BASE = _EXCL_WINDOW  # what the first window found (False outside a test that raises the flag by hand)
                if not _EXCL_WINDOW:
                    _EXCL_TOKEN += 1  # a NEW run; a nested window keeps the outer one's identity
            _EXCL_DEPTH += 1
            counted = True
            _EXCL_WINDOW = True
        yield was_paused
    finally:
        claims: list[bool] = []
        with _EXCL_LOCK:
            if was_paused:
                _EXCL_PAUSED = True  # idempotent with the body's own: the body's may not have run when the interrupt came
            # the claim joins the set's: windows that overlap without nesting leave in any order, and the LAST one out releases them all
            _EXCL_CLAIMS.extend(claim)
            if counted:
                _EXCL_DEPTH = max(0, _EXCL_DEPTH - 1)
            last = _EXCL_DEPTH == 0
            resume = False
            if last:
                if counted:
                    _EXCL_WINDOW = _EXCL_BASE
                resume, _EXCL_PAUSED = _EXCL_PAUSED, False
                claims, _EXCL_CLAIMS = _EXCL_CLAIMS, []
        if last and (counted or not already or claims):  # a window that never counted gives back only the claims it holds
            resume_after_exclusive_operation(resume, claim=claims, retries=resume_retries)


def pause_for_exclusive_operation(timeout: float = 10.0, *, claim: list[bool] | None = None) -> bool:
    """Pause background collection for the duration of an exclusive,
    machine-owning operation (field-feedback Session A §4, "import owns the
    machine": a large restore competes for CPU and the write path with any
    in-flight collection pass).

    NESTED INSIDE AN :func:`exclusive_window` (2026-07-29) this returns False
    without stopping anything -- False being exactly the "I did not pause
    anything, so do not resume anything" contract the return value already had.
    It still takes its OWN claim on the hold (R383), so a window that ends before
    this operation does cannot start collection under it.
    The matching :func:`resume_after_exclusive_operation` likewise leaves the
    outer window standing. So an individual restore running inside an import run
    neither re-pauses nor (crucially) resumes collection mid-run.

    Returns True iff the CONTINUOUS LOOP was actually running and got
    signalled to stop -- the caller MUST call
    :func:`resume_after_exclusive_operation` with that value afterward (in a
    ``finally``), so a scheduler the user had already left stopped is never
    force-started.

    ALWAYS (regardless of the loop's own state, hence unconditional and
    called first) claims :meth:`BackgroundScheduler.hold_exclusive`, which
    blocks any MANUAL "Run now" for the duration too -- a concurrency-skeptic
    HIGH finding (2026-07-24): ``run_now()`` used to check only whether a run
    was already active, with zero awareness of this pause, so a single manual
    trigger during a restore silently ran a full collection pass concurrently
    with it, defeating the whole point of the pause.

    This is mostly a THROUGHPUT courtesy, never a data-safety requirement for
    the corpus itself (every ORM write through the pooled session is still
    serialised by the single-writer gate regardless of whether collection is
    paused) -- but note that gate does NOT cover the restore's own raw,
    file-level atomic swap (``os.replace`` in ``src/backup/merge.py``), which
    has never been gate-protected (unaffected by this diff, confirmed by the
    crash-mid-stage/data-loss skeptic passes); this pause narrows, but does
    not eliminate, that pre-existing swap-concurrency window --
    :meth:`BackgroundScheduler.stop`'s bounded join means a pass already deep
    in a fetch may still be finishing when this returns.
    """
    sch = get_scheduler()
    # The claim FIRST, the window read after it (R383, the security reads of B3). Read the other way round, the last open window could end
    # between the read and the claim, find the hold free and start collection, and this operation would then take its claim over a running
    # loop and return False without stopping it. Claimed first, a window that ends now finds this claim standing and leaves its start
    # deferred behind it; this operation's own release makes that start.
    _hold(sch, claim)
    if exclusive_window_open():
        # The window already stopped the loop; this operation's claim keeps a window that ends first from starting collection under it (a
        # volume restore begun during an export or a bundle).
        return False
    return sch.stop(timeout=timeout)


def _hold(sch: Any, claim: list[bool] | None) -> None:
    """Take one claim on the scheduler's hold and, when the caller keeps a ``claim`` list, record it there (R383).

    The real scheduler records it inside its own locked step. A stand-in without the parameter (a test double) is held the old way and
    the claim recorded right after."""
    if isinstance(sch, BackgroundScheduler):
        sch.hold_exclusive(claim)
        return
    sch.hold_exclusive()
    if claim is not None:
        claim.append(True)


def _release_one(sch: Any, hand_over_start: bool) -> tuple[bool, bool]:
    """Release one claim: ``(hold_ended, start_wanted)`` from :meth:`BackgroundScheduler.release_exclusive`, decided in one locked step.

    A stand-in whose release answers nothing (a test double) is read the pre-R383 way: the deferred start first, then the release, the
    hold taken as ended."""
    if isinstance(sch, BackgroundScheduler):
        return sch.release_exclusive(hand_over_start=hand_over_start)
    take = getattr(sch, "take_deferred_start", None)
    wanted = bool(take()) if callable(take) else False
    sch.release_exclusive()
    return True, wanted


def _start_or_stand_down(retries: int, retry_delay: float) -> bool:
    """True when collection runs or must not be started (the kill switch); False when the retries are spent.

    The retry loop of :func:`resume_after_exclusive_operation`, a function of its own with no handler (R163): CPython 3.13 leaves a loop's
    back-edge outside the exception table of a ``try`` around it, so a loop kept out of every ``try`` has nothing for an interrupt to skip.
    The claims are released before it runs (R383), so an interrupt here can leave collection stopped but never the machine held
    (tests/test_gates_survive_an_interrupt.py)."""
    from src.ingest import kill_switch_active

    for attempt in range(retries + 1):
        if kill_switch_active():
            return True
        if get_scheduler().start():
            return True
        if attempt < retries:
            time.sleep(retry_delay)
    return False


def _defer_start_behind_holder(sch: Any) -> None:
    """Leave a start for the operation that still holds the machine: ``start()`` refuses while a claim stands and REMEMBERS the start, so that
    operation's resume makes it. Never under the kill switch, checked first like every start the resume makes, and never raises (a courtesy)."""
    from src.ingest import kill_switch_active

    try:
        if kill_switch_active():
            return
        sch.start()
    except Exception as exc:  # noqa: BLE001 - a courtesy call never raises into the operation's own finally
        _LOG.warning("could not leave a collection start for the operation holding the machine (%s)", type(exc).__name__)


def _hand_start_to_window() -> bool:
    """A standalone operation ended inside an open window, which owns the machine: its start is the window's to make (R383).

    False when the window closed in between: nothing will resume for it, so the caller starts the loop itself (with its retries and the
    pending-resume watcher). The window's last exit starts the loop with the claims its windows took (see the resume)."""
    global _EXCL_PAUSED
    with _EXCL_LOCK:
        if _EXCL_WINDOW:
            _EXCL_PAUSED = True
            return True
    return False


def _release_claims(sch: Any, claims: int, was_paused: bool) -> tuple[bool, bool]:
    """Release ``claims`` claims, the last with the hand-over; ``(hold_ended, start_wanted)`` of the last release.

    A function of its own with no handler (R163): its loop's back-edge is then outside any ``try`` an interrupt could skip. A start that an
    earlier release reported (a stray release already lowered the count) is kept, not dropped."""
    wanted_early = False
    for _extra in range(claims - 1):  # two windows that paused at once on two threads: all but the last claim end plainly
        ended, wanted = _release_one(sch, hand_over_start=False)
        wanted_early = wanted_early or (ended and wanted)
    hold_ended, wanted = _release_one(sch, hand_over_start=was_paused)
    return hold_ended, wanted or wanted_early


def resume_after_exclusive_operation(
    was_paused: bool, *, claim: list[bool] | None = None, retries: int = 19, retry_delay: float = 30.0
) -> None:
    """The other half of :func:`pause_for_exclusive_operation`.

    ALWAYS releases the caller's own claims on :meth:`BackgroundScheduler.release_exclusive`,
    FIRST, before anything that could fail -- a manual "Run now" must work again the
    instant the last exclusive operation is done, even if the continuous
    loop hasn't actually resumed yet (below).

    ``stop()``'s join is BOUNDED (10 s default) and ``_do_run`` has no
    internal stop-check mid-pass (only between passes, in ``_loop``) — so a
    pass that was already deep in a fetch when ``pause_for_exclusive_
    operation`` was called can still be alive (``is_running()`` True) well
    after ``stop()`` returned. ``start()`` correctly refuses to spawn a
    SECOND thread while the old one is still running — but called only ONCE,
    that leaves a real liveness gap: once the lingering old pass eventually
    finishes on its own, NOTHING would ever call ``start()`` again, silently
    stranding background collection paused indefinitely (a concurrency
    finding from the mandatory skeptic pass, Session A §4).

    So this retries ``start()`` with a bounded backoff — default ~10 minutes
    total (19 retries × 30 s), chosen to comfortably exceed this project's own
    measured worst case for a single blocked write (438 s, see the
    Session-rituals "AUTOFLUSH CAN HAND THE WRITE GATE TO A READ" lesson in
    CLAUDE.md) rather than the too-optimistic 20 s an earlier cut used (a
    concurrency-skeptic LOW finding, 2026-07-24: a short budget made "give up,
    restart manually" the COMMON outcome on Tor-heavy deployments, not a rare
    edge case). This is called from a background job thread, so a few extra
    minutes here costs nothing real. If it genuinely never succeeds (retries
    exhausted), it logs LOUDLY once rather than staying silent, and still
    returns — a caller's own ``finally`` block must never block forever on
    this courtesy call. What happens next CHANGED on 2026-09-24 (SCHED-1): the
    resume is handed to a background watcher that waits for the old pass to
    actually exit, because the fixed budget stranded a field machine's collector
    for five days; the warning says so, and the Schedule tab shows it pending.

    Checked on EVERY attempt: the user's own airplane-mode kill switch always
    wins. If the operator engaged airplane mode of their own accord while
    this operation (or its retry loop) was running, that explicit action must
    never be silently overridden by this best-effort courtesy — bail out
    without starting anything; :func:`~src.api.system.set_network_mode`
    starts the scheduler again the next time THEY choose to go online.

    NESTED INSIDE AN :func:`exclusive_window` (2026-07-29) this starts nothing:
    a single backup finishing inside a multi-backup import run must not put
    collection back on the machine for the rest of the run (field ruling item 10).
    Only the window itself resumes, once, at the end. (Since R383 it still
    releases the caller's own claim first, and hands any start to the window.)

    A COURTESY, NOT THE OPERATOR TRYING AGAIN: this and the pending-resume watcher below put back a
    collector that an exclusive operation (a backup, a restore) stopped, so they do NOT go through
    ``damage.retry_for_collection_start``: a file the database reported damaged stays paused across them,
    and only the operator's own start releases it (``tests/test_database_damage.py``).

    COUNTED CLAIMS (R383). The hold is a count, so a claim is released by the operation that took it and by nobody else. ``claim`` is the
    list the caller handed to :func:`pause_for_exclusive_operation`: one ``True`` per claim that pause took (it takes one also inside an
    open window, so a window that ends first does not start collection under it). Every claim in it is released here, ALWAYS, also when a window is open now, and the list
    is emptied, so a second call with it does nothing. ``claim=None`` is the call that recorded nothing (a caller from before R383): one
    claim is then assumed, since every pause takes one, inside a window too. So ``claim=None`` may only follow a pause that RETURNED, once:
    a resume after a pause that raised before claiming, or a resume never paired with a pause, would end somebody else's claim (no caller in
    ``src/`` does either; every one there keeps a list). The release and the deferred start are read in ONE locked step
    (:meth:`BackgroundScheduler.release_exclusive`), so two operations that end together never strand a start between them. When this was
    not the last claim (another operation still holds the machine) nothing is started: a loop this operation stopped is queued behind the
    holder, whose own resume starts it. When a window is open, the start is handed to the window, whose last exit resumes it.
    """
    window = exclusive_window_open()
    claims = 1 if claim is None else len(claim)  # a pause takes a claim inside a window too, so a caller that kept no list holds one
    if claims == 0:
        # Nothing of this caller's to release: a repeated resume, or a pause that failed before it claimed (every window now claims, so a
        # window's last exit always comes through the branch below). A start this caller is owed is still made, behind any holder.
        if not was_paused or window:
            return
        sch = get_scheduler()
        held = getattr(sch, "holds_exclusive", None)
        if callable(held) and held():
            _defer_start_behind_holder(sch)
            return
    else:
        # The releases come FIRST and outside any ``try``: nothing before them can fail, and ``start()`` refuses while a claim stands (R367, F5).
        sch = get_scheduler()
        hold_ended, wanted = _release_claims(sch, claims, was_paused)
        if claim is not None:
            claim.clear()  # released: a second resume with this list owns nothing (cleared AFTER, so an interrupt before it never leaks a claim)
        if not hold_ended:
            return  # another operation holds the machine; the start (if any) waits for it
        if not (was_paused or wanted):
            return
        if window and _hand_start_to_window():
            return
    start_error: str | None = None
    try:
        started = _start_or_stand_down(retries, retry_delay)
    except Exception as exc:  # noqa: BLE001 - a courtesy call never raises into the operation's own finally
        # The loop's thread could not be created (``start()`` re-raises it: "can't start new thread"). Left to propagate it would turn
        # the operation that has just FINISHED into an error answer (an encrypt whose snapshot report is lost, a diagnostics bundle
        # that was built and is dropped) and skip the watcher below. The class only, never its words: the operation may have held a
        # passphrase. The pending-resume watcher takes over, and says so where the operator looks if it cannot start either. The call
        # is guarded HERE and not inside ``_start_or_stand_down``, whose retry loop must stay free of a handler (R163).
        _LOG.warning(
            "could not start background collection after an exclusive operation (%s); a pending resume takes over",
            type(exc).__name__,
        )
        start_error = type(exc).__name__
        started = False
    if started:
        _clear_resume_abandoned()
        return
    # SCHED-1 (field round 2026-09-24): the retry budget ran out with the old pass
    # still alive. The budget was sized against one blocked WRITE (438 s); on a
    # write-bound machine the unit is a pass's wind-down, and Lenn's took 39 minutes,
    # so the warning below fired, nothing retried again, autostart was off, and
    # collection stayed off for FIVE DAYS. The resume now stays PENDING on a watcher
    # that waits for that pass to actually exit -- and says so where the operator
    # looks (the task manager's Schedule tab), not only in a log line.
    try:
        _watch_for_resume(get_scheduler())
    except Exception as exc:  # noqa: BLE001 - a courtesy call never raises into the operation's own finally
        # The class only, never its words (not ``log_failure``, which scrubs the secrets the process KNOWS and keeps the rest of the line):
        # this runs at the exit of an operation that may have held a passphrase the process does not hold, as the start refusal's log
        # above does. A thread that cannot be created says nothing the class does not.
        _LOG.warning("pending collection resume: the watcher thread could not be started (%s)", type(exc).__name__)
        _note_resume_abandoned(start_error, type(exc).__name__)
        _LOG.warning(
            "could not resume background collection after an exclusive operation, and nothing is waiting to -- collection "
            "stays stopped until it is started again (the Start button, or going online)"
        )
        return
    else:
        _clear_resume_abandoned()  # a watcher IS waiting now: an older abandonment would contradict ``resume_pending``
    _LOG.warning(
        "could not resume background collection after an exclusive operation yet "
        "-- the previous pass is still winding down; collection resumes on its own "
        "the moment it exits (task manager -> Schedule shows it as pending)"
    )


# --------------------------------------------------------------------------- #
#  The pending resume (SCHED-1, 2026-09-24)
# --------------------------------------------------------------------------- #
#
# Like :func:`resume_after_exclusive_operation` it is a courtesy and never releases a database-damage latch.
#
# One watcher at a time, keyed by a GENERATION so a cancel (a shutdown) or a newer
# watcher retires an older one without either racing on shared state. It never starts
# collection over the operator's airplane mode (every operator stop engages the kill
# switch first), never while another exclusive operation holds the machine (it waits
# that out and resumes after), and stands down the moment collection is running on a
# thread other than the one it was waiting for -- someone else already started it.
_RESUME_LOCK = threading.Lock()
_RESUME_PENDING: dict | None = None
_RESUME_GEN = 0
#: Set to retire the CURRENT generation's watcher at once. Every bump of ``_RESUME_GEN`` (a newer watcher, a cancel) swaps in a fresh
#: Event and sets the old one, so a retired watcher leaves in the moment it is retired and not at the end of its poll (30 s by default):
#: before this, a test that handed off to a watcher left a live ``oo-resume-watch`` thread for up to 30 s after its teardown cancelled it.
_RESUME_WAKE = threading.Event()
#: How often the watcher looks. A pass winds down in minutes, never seconds, and a
#: start() that succeeds the minute after the pass exits costs nothing real.
RESUME_POLL_S = 30.0


def resume_pending() -> dict | None:
    """The pending resume, or None: what the Schedule tab shows instead of a silently
    stopped collector."""
    with _RESUME_LOCK:
        return dict(_RESUME_PENDING) if _RESUME_PENDING else None


_RESUME_ABANDONED: dict | None = None


def resume_abandoned() -> dict | None:
    """Nothing is left to resume collection, or None: what ``status()`` shows instead of an idle-looking collector.

    Set when an exclusive operation ended, the loop thread could not be started AND the pending-resume watcher's thread could not be
    started either (the process is out of threads). Before this the only trace was a log line, and with autostart off the collector stayed
    off until the operator pressed Start. It names the CLASS of each refusal, never its words: the operation may have held a passphrase."""
    with _RESUME_LOCK:
        return dict(_RESUME_ABANDONED) if _RESUME_ABANDONED else None


def _note_resume_abandoned(start_error: str | None, watcher_error: str) -> None:
    global _RESUME_ABANDONED
    with _RESUME_LOCK:
        _RESUME_ABANDONED = {
            "since": datetime.now(UTC).isoformat(timespec="seconds"),
            "start_error": start_error,
            "watcher_error": watcher_error,
            "basis": (
                "the process could not create the thread that resumes collection after an exclusive operation, so collection stays "
                "stopped until it is started again (the Start button, or going online)"
            ),
        }


def _clear_resume_abandoned() -> None:
    global _RESUME_ABANDONED
    with _RESUME_LOCK:
        _RESUME_ABANDONED = None


def cancel_pending_resume() -> None:
    """Retire any watcher (called at shutdown, so a watcher can never start collection
    on a process that is going down)."""
    global _RESUME_GEN, _RESUME_PENDING, _RESUME_ABANDONED, _RESUME_WAKE
    with _RESUME_LOCK:
        _RESUME_GEN += 1
        _RESUME_PENDING = None
        _RESUME_ABANDONED = None
        retired, _RESUME_WAKE = _RESUME_WAKE, threading.Event()
    retired.set()  # the watcher leaves now, not at the end of its poll


def _watch_for_resume(sched: BackgroundScheduler, *, poll_s: float | None = None) -> threading.Thread:
    global _RESUME_GEN, _RESUME_PENDING, _RESUME_WAKE
    old = getattr(sched, "_thread", None)
    with _RESUME_LOCK:
        _RESUME_GEN += 1
        gen = _RESUME_GEN
        retired, _RESUME_WAKE = _RESUME_WAKE, threading.Event()
        wake = _RESUME_WAKE
        _RESUME_PENDING = {
            "since": datetime.now(UTC).isoformat(timespec="seconds"),
            "waiting_for": getattr(old, "name", None),
            "basis": (
                "the previous collection pass was still winding down when an exclusive "
                "operation ended; collection starts again the moment that pass exits"
            ),
        }
    retired.set()  # an older watcher is retired by this one: it leaves now
    t = threading.Thread(target=_resume_watch, args=(sched, old, gen, poll_s or RESUME_POLL_S, wake),
                         name="oo-resume-watch", daemon=True)
    try:
        t.start()
    except Exception:
        # ``Thread.start()`` raises before the target runs when the process is out of threads, so the claim above would stay for the life of
        # the process with nothing waiting behind it (the Schedule tab would keep promising a resume). Retract it, unless a newer watcher
        # has published its own, and let the caller say that nothing will resume the collector. Only an ``Exception`` says no thread was
        # created: ``start()`` can also be interrupted (a ``BaseException``) AFTER the OS thread exists, while it waits for the thread to
        # report in, and then ``ident`` is still None although the watcher is about to run and owns the claim.
        with _RESUME_LOCK:
            if gen == _RESUME_GEN and t.ident is None:
                _RESUME_PENDING = None
        raise
    return t


def _resume_watch(
    sched: BackgroundScheduler, old: threading.Thread | None, gen: int, poll_s: float, wake: threading.Event | None = None
) -> None:
    global _RESUME_PENDING
    from src.ingest import kill_switch_active

    outcome = "stopped"
    t0 = time.monotonic()
    while True:
        # Wait FIRST: the retry loop that handed over has just tried start(). The wait ends early when this generation is retired.
        if wake is None:
            time.sleep(poll_s)
        else:
            wake.wait(poll_s)
        with _RESUME_LOCK:
            if gen != _RESUME_GEN:
                return  # retired by a cancel or a newer watcher; they own the state now
        try:
            if kill_switch_active():
                outcome = "not resumed: airplane mode was engaged"
                break
            cur = getattr(sched, "_thread", None)
            if cur is not None and cur is not old and cur.is_alive():
                outcome = "not needed: collection was started by something else"
                break
            holds = getattr(sched, "holds_exclusive", None)
            held = exclusive_window_open() or (bool(holds()) if callable(holds) else False)
            if not held and sched.start():
                outcome = "resumed"
                break
        except Exception as exc:  # noqa: BLE001 - the watcher must outlive a transient error
            log_failure(_LOG, "resume watcher: a check failed", exc, level=logging.DEBUG)
    with _RESUME_LOCK:
        if gen == _RESUME_GEN:
            _RESUME_PENDING = None
    _LOG.warning("pending collection resume ended after %.0f s: %s", time.monotonic() - t0, outcome)
