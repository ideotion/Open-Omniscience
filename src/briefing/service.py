"""
Briefing assembly, caching, and dismissal — the feed behind Home.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

App-efficiency rule (offline, single machine): **precompute, cache, serve cached.**
The briefing never computes per request — Home reads a cached card set and loads
instantly. The cache is refreshed by the background scheduler after each scrape (or
on an explicit user "Refresh"). Dismissals are stored separately so a dismissed card
can be restored and a later recompute re-applies the user's choice, not overwrites it.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import json
import logging
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from src.briefing.card import BUCKET_LABELS, BUCKETS, NEAR_IDENTICAL_CARD_TYPES
from src.briefing.producers import register_default_producers
from src.briefing.registry import PRODUCER_DEADLINE_S, run_all_bounded
from src.monitoring.secret_scrub import log_failure
from src.safety.file_lock import atomic_replace, holding

_LOG = logging.getLogger(__name__)

# Bumped 1->2 (field report 2026-06-22): a card-SHAPE change (set-based producers now
# carry article_ids, so a card hard-links to its EXACT corpus instead of falling back
# to a fuzzy text search of its seed term) does NOT trip the corpus-growth staleness
# check, so an existing install kept serving pre-fix cards (clicking source-laundering
# searched the origin domain and loaded tens of thousands of articles, not the card's
# exact citing set). Bumping the version forces ONE recompute so live cards gain their
# article_ids. The home-card click diagnostics tool (GET /api/diagnostics/home-cards)
# is the recurring check that every card hard-links.
# Bumped 2->3 (re-walk 2026-09-27, L-1/L-2/N-8/M-6): cards now carry keyed i18n frames
# and the ranking line its order_explain_i18n, both written at CACHE-WRITE time, so a
# v2 cache kept Home English in fr/ar/zh until a scrape or 10% corpus growth, which an
# airplane-mode install may never see. A v2 cache is still SERVED (its shape is a
# subset: the renderer falls back to the English fields) but counts as stale, so the
# first read recomputes it -- in the background on the HTTP path, with the old cards
# on screen meanwhile rather than an empty "building" Home. A v1 cache (no
# article_ids) is still refused outright.
# Bumped 3->4 (audit 2026-12-24): the near-identical-text detector behind the card types below joined articles that share
# only a passage and missed real copies. A v2 or v3 cache is served while it recomputes, without those cards: they may
# state something false about named sources.
CACHE_VERSION = "oo-briefing-cache-4"
_SERVABLE_PRIOR_VERSIONS: frozenset[str] = frozenset({"oo-briefing-cache-2", "oo-briefing-cache-3"})

# Register the built-in producers once, at import.
register_default_producers()


# --------------------------------------------------------------------------- #
# Background-refresh coordinator. The HTTP path (get_briefing(..., background=True))
# must NEVER recompute on the request thread — a 60K-article run_all + warm_cache takes
# minutes, which froze Home on "Loading the briefing…" (field test 2026-06-24). It kicks
# ONE background recompute (its OWN session) and serves the best cache it has now, plus a
# refreshing flag + determinate progress so the UI shows a real progress bar.
# --------------------------------------------------------------------------- #
_refresh_lock = threading.Lock()
_refresh_state: dict[str, int | bool | str] = {"refreshing": False, "done": 0, "total": 0, "paused": ""}
#: The background rebuild's thread, kept so a caller can find it without walking ``threading.enumerate()`` (a test that must not leave it
#: running, a later shutdown step). Set under ``_refresh_lock`` when the thread is started; it stays set after the thread ends (``is_alive()`` says
#: whether it is still running). Nothing in ``shutdown.py`` joins it today: the daemon thread dies with the process, as before.
_refresh_thread: threading.Thread | None = None
#: The cache file a background rebuild writes, fixed when its thread STARTS (``_ensure_background_refresh``) and read by ``_cache_path`` in that
#: thread alone (a ContextVar set inside the thread). Unset everywhere else, where the path is resolved from the data folder at each use, as before.
_run_cache_path: contextvars.ContextVar[Path | None] = contextvars.ContextVar("oo_briefing_run_cache_path", default=None)


def _log_pinned() -> bool:
    """Whether a rebuild should stand aside now: the write-ahead log is pinned and the guard that ends the pin is running (the same
    question every pause asks, ``storage_guard.log_pause_in_force``). A non-blocking read that never raises into a view."""
    try:
        from src.scheduler.storage_guard import log_pause_in_force

        return bool(log_pause_in_force())
    except Exception as exc:  # noqa: BLE001 - a view must never break on the guard
        log_failure(_LOG, "briefing: the storage guard could not be read; not pausing", exc, level=logging.WARNING)
        return False


def _bg_refresh(cache_path: Path) -> None:
    """Recompute the briefing in a daemon thread with its OWN session, publishing
    per-producer progress. Best-effort: a failure is logged, never crashes the app.

    ``cache_path`` is where the caller meant the cache to be when it started this thread, and every read and write of the cache in this run
    goes there. A thread that asked ``data_dir()`` again at its write could land the cache in a different folder than the one it started in
    (a data folder changed while it ran, a test that moved ``OO_DATA_DIR`` and left the thread behind)."""
    from src.database.session import session_scope

    def _progress(done: int, total: int, _name: str) -> None:
        with _refresh_lock:
            _refresh_state["done"] = done
            _refresh_state["total"] = total

    token = _run_cache_path.set(cache_path)
    ran = False  # row 1114: a trim only after a refresh that ran (not after the log-pin early return)
    try:
        # A rebuild is a run of whole-corpus scans, the readers that hold the write-ahead log's checkpoint back (the 16 Oct 2026 pin
        # reports named them). While the LOG latch is engaged it does not start: the thread ends at once and the view says ``paused``,
        # with ``refreshing`` false, so the stale cards stay on screen, the Refresh button works and Home does not poll at its fast
        # cadence for as long as the pin lasts. It is not parked: a thread that waited would hold ``refreshing`` true for a pin that has
        # lasted hours. The next poll after the pin drains finds the cache stale again and starts the rebuild. The drive latch is not
        # asked: a full drive does not hurt a read.
        if _log_pinned():
            with _refresh_lock:
                _refresh_state["paused"] = "wal"
            return
        ran = True
        with session_scope() as session:
            refresh_briefing(session, on_progress=_progress)
    except Exception as exc:  # noqa: BLE001 - a background refresh must never crash the app
        log_failure(_LOG, "background briefing refresh failed", exc, level=logging.WARNING)
    finally:
        _run_cache_path.reset(token)  # a dedicated thread's context dies with it; a pooled one would keep the pin for its next task
        with _refresh_lock:
            _refresh_state["refreshing"] = False
        # Row 1114: the session is closed and the producers' working sets freed by now; give the pages back. Not on the
        # request path (a refresh a request runs itself), where it would add to the answer's time.
        if ran:
            try:
                from src.scheduler.hygiene import release_after_burst

                release_after_burst("a briefing refresh")
            except Exception:  # noqa: BLE001 - the trim (and its import) never replaces this work's outcome
                pass


def _ensure_background_refresh() -> None:
    """Start ONE background recompute if none is running (idempotent under the
    concurrent Home polls)."""
    global _refresh_thread
    try:
        cache_path = _cache_path()  # resolved once, here, for the whole run (see _bg_refresh)
    except Exception as exc:  # noqa: BLE001 - a background refresh must never crash the app
        log_failure(_LOG, "background briefing refresh not started: the cache folder could not be resolved", exc, level=logging.WARNING)
        return
    with _refresh_lock:
        if _refresh_state["refreshing"]:
            return
        _refresh_state["refreshing"] = True
        _refresh_state["done"] = 0
        _refresh_state["total"] = 0
        thread = threading.Thread(target=_bg_refresh, args=(cache_path,), name="oo-briefing-refresh", daemon=True)
        _refresh_thread = thread
    try:
        thread.start()
    except RuntimeError as exc:  # no thread could be started: leave the state as it was, or ``refreshing`` stays true for good
        with _refresh_lock:
            _refresh_state["refreshing"] = False
            if _refresh_thread is thread:
                _refresh_thread = None
        log_failure(_LOG, "background briefing refresh not started: no thread could be started", exc, level=logging.WARNING)


def _refresh_status() -> dict:
    """The current background-refresh state for the API view: a ``refreshing`` bool and,
    while refreshing, a ``progress`` {done, total} for a determinate bar. ``paused`` (``"wal"``)
    is present only while the last rebuild was held back by the write-ahead log's pin AND the pin
    still stands; it is read against the guard each time, so it never outlives its cause."""
    pinned = _log_pinned()
    with _refresh_lock:
        if not pinned:
            _refresh_state["paused"] = ""
        refreshing = bool(_refresh_state["refreshing"])
        status: dict = {"refreshing": refreshing}
        if refreshing:
            status["progress"] = {
                "done": int(_refresh_state["done"]),
                "total": int(_refresh_state["total"]),
            }
        if _refresh_state["paused"]:
            status["paused"] = str(_refresh_state["paused"])
    return status


def _cache_path():
    fixed = _run_cache_path.get()
    if fixed is not None:
        return fixed
    from src.paths import data_dir

    return data_dir() / "briefing_cache.json"


def cache_path_for_a_new_run() -> Path:
    """The cache file a rebuild started NOW reads and writes. A caller that starts a rebuild on a thread of its own (the scheduler's pass tail)
    resolves it before the thread exists and hands it to ``pinned_cache_path`` inside the thread, for the reason ``_bg_refresh`` gives."""
    return _cache_path()


@contextlib.contextmanager
def pinned_cache_path(path: Path) -> Iterator[None]:
    """Inside the block, ``_cache_path()`` answers ``path`` in the calling thread, whatever the data folder is meanwhile. The pin is reset on the
    way out, so a pooled thread does not carry it into its next task."""
    token = _run_cache_path.set(path)
    try:
        yield
    finally:
        _run_cache_path.reset(token)


# A cache is STALE once the corpus has grown by this fraction AND this many
# articles since it was generated — only then is recomputing (run_all, heavy)
# worth it. Bounds the regen frequency: normal online operation refreshes the
# cache post-pass, so this safety net fires rarely (e.g. boot-airplane, or a bulk
# import without a scrape pass), not on every Home poll.
_STALE_GROWTH_FRAC = 0.10
_STALE_GROWTH_MIN = 25


def _article_count(session) -> int:
    """Cheap indexed COUNT of articles (the corpus size; no score, no scan)."""
    from sqlalchemy import func

    from src.analytics.quarantine_scope import not_counted
    from src.database.models import Article

    try:
        # R831: the articles the cards count, so a cache goes stale when the screening lets an import's articles in
        return int(session.query(func.count(Article.id)).filter(not_counted(Article.id)).scalar() or 0)
    except Exception:  # noqa: BLE001 - a count failure must never break the feed
        return 0


def _is_cache_stale(session, payload: dict, *, current: int | None = None) -> bool:
    """True iff the corpus has grown materially since the cache was generated, so
    the cached cards no longer reflect the corpus (the empty-Home-despite-data bug).
    A cache with no recorded count (pre-this-change) is treated as stale once."""
    cached = payload.get("article_count")
    if current is None:                      # D4: reuse a count the caller already paid for
        current = _article_count(session)
    if cached is None:
        # Unknown baseline: refresh once only if the corpus is non-trivial, so an
        # already-empty corpus doesn't trigger a pointless recompute.
        return current >= _STALE_GROWTH_MIN
    grew = current - int(cached)
    return grew >= _STALE_GROWTH_MIN and grew >= int(cached) * _STALE_GROWTH_FRAC


# A feed that carries a stop marker (``kept_reason`` / ``incomplete_reason``) is repaired
# without anyone pressing Refresh: once the machine has headroom again, the next Home poll
# starts ONE background refresh. Three things keep that from becoming a loop:
#   * ``_MARKER_RETRY_S`` seconds must pass AFTER the last refresh FINISHED (any refresh, the
#     scheduler's included), so a refresh that keeps ending early, or one that itself takes
#     minutes on a large corpus, never runs back to back;
#   * memory must be a margin ABOVE the floor, not a megabyte over it (the floor, up to
#     ``_REPAIR_MARGIN_MAX_MB``): a refresh started there only stops again at the first producer
#     boundary and re-marks the feed. A guard floor set above what the machine usually has free
#     therefore leaves the repair off, and the Refresh button as the way out;
#   * the scheduler's own briefing refresh and housekeeping lane are not running when the
#     repair STARTS. The other direction is not closed: a pass-tail refresh that starts during a
#     repair is not held back, exactly as for the stale-cache refresh and the Refresh button,
#     which never took those locks either.
# The state is per process, so a restart (an app update) tries once straight away.
_MARKER_RETRY_S = 600.0
_REPAIR_MARGIN_MAX_MB = 512.0
_marker_retry: dict[str, float | None] = {"at": None}


def _monotonic() -> float:
    return time.monotonic()


def _scheduler_is_busy_with_the_whole_corpus() -> bool:
    """True while the scheduler's pass-tail briefing refresh or its heavy-tail housekeeping runs."""
    try:
        from src.scheduler import runner

        sched = runner._scheduler  # never created here: no scheduler means nothing is running
        return sched is not None and sched.whole_corpus_work_running()
    except Exception:  # noqa: BLE001 - a probe failure must never break Home
        return False


def _has_headroom_for_a_repair() -> bool:
    """Memory is a margin above the guard's floor (or cannot be measured, the honest default)."""
    try:
        from src.database.maintenance import _available_mb, _read_memory_floor_mb

        floor, avail = _read_memory_floor_mb(), _available_mb()
    except Exception:  # noqa: BLE001 - no DB layer, or no reading
        return True
    return floor is None or avail is None or avail > floor + min(floor, _REPAIR_MARGIN_MAX_MB)


def _marker_wants_refresh(payload: dict) -> bool:
    """True when ``payload`` carries a stop marker and a repair is allowed right now."""
    if not (payload.get("kept_reason") or payload.get("incomplete_reason")):
        return False
    if not _has_headroom_for_a_repair() or _scheduler_is_busy_with_the_whole_corpus():
        return False
    with _refresh_lock:
        last = _marker_retry["at"]
    return last is None or _monotonic() - last >= _MARKER_RETRY_S


# A feed OLDER than this, over a corpus that has grown by at least ``_STALE_GROWTH_MIN`` articles since it was made, is
# refreshed on a Home poll, under the same three conditions as the marker repair (headroom, the scheduler's whole-corpus work
# not running, ``_MARKER_RETRY_S`` after the last refresh finished). Field test 2026-11-14 (report 4.3, row 64): the cache on
# two instances was 12-13 h old, because the growth threshold (10% of the corpus) is about 20,000 articles on a 200,000-article
# corpus, more than a day of collection at the measured 9-14 articles a minute, and the pass-tail refresh runs once a pass
# (about a day) and gave up four to seven times per instance behind the housekeeping lane. Three hours, so a Home that is open
# while collection runs shows cards at most a few hours old, at the cost of one whole-corpus read about every three hours
# while it is open. ``OO_BRIEFING_MAX_AGE_S`` sets it; 0 turns the cause off.
_MAX_AGE_DEFAULT_S = 3 * 3600.0


def _max_age_s() -> float:
    import os

    raw = os.getenv("OO_BRIEFING_MAX_AGE_S", "")
    try:
        value = float(raw) if raw.strip() else _MAX_AGE_DEFAULT_S
    except ValueError:
        return _MAX_AGE_DEFAULT_S
    return value if value == value and value >= 0 else _MAX_AGE_DEFAULT_S  # NaN or negative: the default


def _feed_age_s(payload: dict) -> float | None:
    """Seconds since the feed was made, or None when its ``generated_at`` is absent or unreadable (never a guess)."""
    raw = payload.get("generated_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        made = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if made.tzinfo is None:
        made = made.replace(tzinfo=UTC)
    return (datetime.now(UTC) - made).total_seconds()


def _age_wants_refresh(payload: dict, *, count) -> bool:
    """True when the feed is older than ``_max_age_s()``, the corpus grew by ``_STALE_GROWTH_MIN`` articles since, and a
    refresh is allowed right now. ``count`` is the caller's once-per-request article count (``get_briefing``'s
    ``_count_once``), so this cause adds no count of its own."""
    limit = _max_age_s()
    if limit <= 0:
        return False
    age = _feed_age_s(payload)
    if age is None or age < limit:
        return False
    cached = payload.get("article_count")
    if not isinstance(cached, int) or count() - cached < _STALE_GROWTH_MIN:
        return False
    # The log's pause: ``_bg_refresh`` would stand aside at once, and this cause stays true for the whole pause, so
    # every Home poll would start a thread that does nothing.
    if _log_pinned() or not _has_headroom_for_a_repair() or _scheduler_is_busy_with_the_whole_corpus():
        return False
    with _refresh_lock:
        last = _marker_retry["at"]
    return last is None or _monotonic() - last >= _MARKER_RETRY_S


def _stoplist_fingerprint() -> str | None:
    """The shipped stoplist's fingerprint, or None when it cannot be read (never raises)."""
    try:
        from src.analytics.stoplist_recompute import current_fingerprint

        return current_fingerprint()
    except Exception:  # noqa: BLE001 - an unreadable list must not make the feed stale
        return None


def _stoplist_differs(payload: dict) -> bool:
    """True when the cards were made under another shipped stoplist than the one shipped now (an unreadable list never counts)."""
    current = _stoplist_fingerprint()
    return current is not None and payload.get("stoplist") != current


def _feed_outdated(session, payload: dict, *, count=None) -> bool:
    """An older cache shape, or a corpus that has grown past the stale threshold since the feed was made. ``count`` (a
    zero-argument callable) supplies the article count, and is only called when the shape is current."""
    if payload.get("version") != CACHE_VERSION:
        return True
    return _is_cache_stale(session, payload, current=count() if count is not None else None)


def feed_is_current(session, payload: dict) -> bool:
    """Home's own staleness test without its repair throttles: the feed is in the current cache shape, the corpus has
    not grown past the stale threshold since it was made, and it was made under the stoplist shipped now. A stop marker
    (``kept_reason`` / ``incomplete_reason``) or ``stopped_producers`` does not make it outdated; a reader of such a feed
    says it is partial. Used by readers that would otherwise rerun every producer (the all-diagnostics leads-quality
    member), so they and Home cannot drift apart."""
    return not _feed_outdated(session, payload) and not _stoplist_differs(payload)


def _stoplist_wants_refresh(payload: dict) -> bool:
    """True when the cards were made under another shipped stoplist and a refresh is allowed now.

    A word an update hides stays in the titles of cached cards until they are recomputed
    (R111 step T3). The same background refresh the other stale causes use does it, under the
    marker repair's own throttle, so a refresh that keeps ending early (``kept_reason``) is
    retried every ``_MARKER_RETRY_S``, never on every Home poll. A cache written before this
    field existed has none and is refreshed once."""
    if not _stoplist_differs(payload):
        return False
    if not _has_headroom_for_a_repair() or _scheduler_is_busy_with_the_whole_corpus():
        return False
    with _refresh_lock:
        last = _marker_retry["at"]
    return last is None or _monotonic() - last >= _MARKER_RETRY_S


def _dismissed_path():
    from src.paths import data_dir

    return data_dir() / "briefing_dismissed.json"


def _bucket_rank(bucket: str) -> int:
    try:
        return BUCKETS.index(bucket)
    except ValueError:
        return len(BUCKETS)


def _magnitude(card: dict) -> float:
    """A within-bucket ordering proxy: the size of the measured signal, else n."""
    value = (card.get("signal") or {}).get("value")
    if isinstance(value, (int, float)):
        return abs(float(value))
    n = card.get("n")
    return float(n) if isinstance(n, (int, float)) else 0.0


def _sorted(cards: list[dict]) -> list[dict]:
    """Sort Home cards by bucket priority, then by the Leads-2.0 DISCLOSED order_key
    (independent sources -> magnitude tier -> recency) instead of a raw single-value
    magnitude (S5.2, Leads-calibration — "This visibly reorders Home", ship
    conservative + flagged). Defensive: any failure in the reorder falls back to the
    original raw-magnitude sort untouched, so Home is never broken by this change —
    a browser click-through against the Settings→Leads preview is still owed."""
    try:
        from src.briefing.leads import order_key as _leads_order_key

        now = datetime.now(UTC)

        def _wrap(c: dict):
            from types import SimpleNamespace

            return SimpleNamespace(
                evidence=c.get("evidence") or [], n=c.get("n"),
                article_ids=c.get("article_ids") or [],
                type=c.get("type"), key=c.get("key"),
            )

        def _key(c: dict):
            sources, tier, recency = _leads_order_key(_wrap(c), now=now)
            return (_bucket_rank(c["bucket"]), -sources, -tier, -recency)

        out = sorted(cards, key=_key)
        # Attach the DISCLOSED reason each card sits where it does (2026-08-01
        # ruling 5). The ordering was already honest, but explain_order had ZERO
        # frontend callers after the Settings restructure removed the Leads
        # preview — so the transparency surface existed and was invisible. It
        # rides the payload the feed already fetches: no second request, and the
        # explanation can never drift from the sort that produced it, because
        # both come from the same order_key here.
        try:
            from src.briefing.card import frames_text
            from src.briefing.leads import explain_order_frames

            for c in out:
                # The keyed frames beside their English (re-walk N-8): Home renders the
                # frames in the reader's language, and a cache written before they
                # existed still has the English line.
                c["order_explain_i18n"] = explain_order_frames(_wrap(c), now=now)
                c["order_explain"] = frames_text(c["order_explain_i18n"])
        except Exception as exc:  # noqa: BLE001 - an explanation is additive, never load-bearing
            log_failure(_LOG, "Leads-2.0 order explanation failed; cards keep their order", exc, level=logging.WARNING)
        return out
    except Exception as exc:  # noqa: BLE001 - a reorder problem must never break Home
        log_failure(_LOG, "Leads-2.0 order_key sort failed; using the raw-magnitude fallback", exc, level=logging.WARNING)
        return sorted(cards, key=lambda c: (_bucket_rank(c["bucket"]), -_magnitude(c)))


def _dismissed_shape(d) -> bool:
    return isinstance(d, dict) and isinstance(d.get("ids", []), list) and all(isinstance(x, str) for x in d.get("ids", []))


def _read_dismissed(*, locked: bool) -> set[str]:
    from src.safety.state_file import read_json_state

    d = read_json_state(_dismissed_path(), shape=_dismissed_shape, locked=locked, label="briefing_dismissed.json")
    return set(d.get("ids", [])) if d else set()


def dismissed_ids() -> set[str]:
    """The dismissed cards, for the feed. A damaged file is moved aside to a dated copy and a fresh one starts (row 1053, R1024); one that
    cannot be read just now reads as empty for this request and is left as it is (a bad file must not break the feed)."""
    from src.safety.state_file import StateFileUnavailable

    try:
        return _read_dismissed(locked=False)
    except StateFileUnavailable as exc:
        log_failure(_LOG, "briefing_dismissed.json could not be read just now; shown as empty and left as it is", exc, level=logging.WARNING)
        return set()


def _save_dismissed(ids: set[str]) -> None:
    atomic_replace(_dismissed_path(), json.dumps({"version": CACHE_VERSION, "ids": sorted(ids)}, indent=2), encoding="utf-8")


@holding(lambda: _dismissed_path())
def dismiss(card_id: str) -> set[str]:
    ids = _read_dismissed(locked=True)  # a file that cannot be read just now refuses the change (StateFileUnavailable), never written over
    ids.add(card_id)
    _save_dismissed(ids)
    return ids


@holding(lambda: _dismissed_path())
def restore(card_id: str) -> set[str]:
    ids = _read_dismissed(locked=True)
    ids.discard(card_id)
    _save_dismissed(ids)
    return ids


@holding(lambda: _dismissed_path())
def clear_dismissed() -> None:
    _read_dismissed(locked=True)  # read first: a damaged file is moved aside before the empty set is written, never written over
    _save_dismissed(set())


def refresh_briefing(session, on_progress=None) -> dict:
    """Recompute the briefing from all producers and write the cache. Returns it.

    Whatever the outcome, the time it finished is remembered: a marker repair waits
    ``_MARKER_RETRY_S`` from there (see ``_marker_wants_refresh``).
    """
    try:
        return _refresh_briefing(session, on_progress)
    finally:
        with _refresh_lock:
            _marker_retry["at"] = _monotonic()


#: The producer whose cards a saved watch's firing becomes (``producers.watch_matches``, catalog label "A watch matched"): the kind
#: of card Home names as missing when the watch pass is stopped at its bound (R695).
_WATCH_PRODUCER = "watch_matches"


def _evaluate_watches_bounded(session) -> bool:
    """Evaluate the saved watches under the producers' bound; True when the pass was stopped at it (R695, item 32's residual).

    The pass runs before the producers so a watch that just crossed its threshold surfaces in the same refresh, and it was the one
    part of the refresh R666 left unbounded: its reads hold the write-ahead log's read mark like a producer's. It now runs under
    :data:`PRODUCER_DEADLINE_S` (not armed under an enclosing deadline, which bounds the whole refresh). ``statement_deadline``
    cannot cut Python between statements, so the loop also asks the deadline before each watch: a pass that ran past the bound
    stops at the next watch. Only a pass that left watches unevaluated is reported as stopped; one whose last watch ran past the
    bound reached every watch, and its cards are all there (unlike a producer's, nothing is dropped), so Home is not told any are
    missing. The pass's writes are flushed after the deadline has exited, so none is interrupted; the firings it recorded before
    a stop are kept, and the watches it did not reach stay unstamped and are evaluated by the next refresh. A watch problem never
    blocks the briefing."""
    from src.briefing.registry import _is_memory_short, _is_statement_timeout, _producer_deadline

    armed = timed_out = finished = False
    began = time.monotonic()
    try:
        from src.analytics.watches import evaluate_watches

        with _producer_deadline(session, PRODUCER_DEADLINE_S) as bound:
            armed = bool(bound)
            began = time.monotonic()
            evaluate_watches(session, flush=False)
        finished = True
    except Exception as exc:  # noqa: BLE001 - the watch pass is additive, never fatal to the feed
        timed_out = armed and _is_statement_timeout(type(exc)) and not _is_memory_short(type(exc))
        if not armed and _is_statement_timeout(type(exc)) and not _is_memory_short(type(exc)):
            # An ENCLOSING deadline (a diagnostics member) ran out: a stop, not a failure; that deadline's owner reports it.
            _LOG.info("watch evaluation stopped by an enclosing deadline; the watches it did not reach are evaluated next refresh")
        elif not timed_out:
            log_failure(_LOG, "watch evaluation failed; briefing continues", exc, level=logging.WARNING)
    took = time.monotonic() - began
    if finished or timed_out:
        # Outside the deadline, so no write is interrupted: the firings and stamps the pass made are written whole. A pass that
        # failed for any other reason (a memory stop among them) is not flushed here; what it left pending is written by the
        # producer loop's opening commit, as before R695.
        try:
            session.flush()
        except Exception as exc:  # noqa: BLE001 - see above
            log_failure(_LOG, "watch evaluation could not be written; briefing continues", exc, level=logging.WARNING)
            # A failed flush leaves the session unusable for the producers that follow; if the rollback fails too, they report it.
            with contextlib.suppress(Exception):
                session.rollback()
    if timed_out:
        _LOG.warning(
            "watch evaluation stopped after %.0f s (bound %.0f s); the watches it did not reach are evaluated next refresh",
            took, PRODUCER_DEADLINE_S,
        )
        return True
    return False


def _read_the_weeks_once(session) -> contextlib.AbstractContextManager[None]:
    """Row 1535: the weeks four producers and the map read are read once, for all of them, and the pages keep the answers. Given up
    at one producer's bound, on short memory or a pinned log; the producers then read for themselves, as they did before."""
    from src.analytics import kept_answers
    from src.briefing.registry import _log_pin_in_force, _memory_short, _producer_deadline

    until = time.monotonic() + PRODUCER_DEADLINE_S
    with contextlib.suppress(Exception), _producer_deadline(session, PRODUCER_DEADLINE_S):
        done = kept_answers.refresh(
            session, should_stop=lambda: time.monotonic() > until or _memory_short() is not None or _log_pin_in_force())
        _LOG.info("the pages' shared reading: %s", done)
        if done["kept"]:
            return kept_answers.for_the_cards()
    return contextlib.nullcontext()


def _refresh_briefing(session, on_progress=None) -> dict:
    """The body of :func:`refresh_briefing`.

    ``on_progress(done, total, name)`` (optional) is forwarded to ``run_all`` so a
    background recompute can publish a progress bar; callers that don't need it
    (the scheduler, an explicit synchronous get) pass nothing — unchanged behaviour."""
    # The convergence WATCH engine is ON by default (ruling #3): evaluate saved watches
    # BEFORE producing cards, so a watch that just crossed its threshold surfaces in
    # this very refresh. Local-only; a watch problem must never block the briefing.
    watches_stopped = _evaluate_watches_bounded(session)
    # Which feed was on disk when this run STARTED: a refresh that lands while this one runs
    # must not be overwritten with the feed it just replaced, and only a read taken before the
    # run can tell (two reads taken after it cannot).
    previous = _read_cache() or {}
    started_with = previous.get("generated_at")
    # R666: the producers the previous refresh stopped at their bound run last this time, so their ten minutes come after
    # every other producer has had its turn rather than before.
    stopped_before = previous.get("stopped_producers")
    run_last = frozenset(n for n in stopped_before if isinstance(n, str)) if isinstance(stopped_before, list) else None
    # Home is the one place the lane-only cards are made for (Q823: no bulletin carries them).
    # Item 32: each producer is bounded (PRODUCER_DEADLINE_S) and the log latch is asked between producers, so one producer can
    # no longer hold the write-ahead log's read mark for hours while the log fills the disk.
    timings: list[dict] = []
    with _read_the_weeks_once(session):
        produced, stats = run_all_bounded(
            session, on_progress=on_progress, lanes=True, memory_stop=True,
            producer_deadline_s=PRODUCER_DEADLINE_S, log_pin_stop=True, run_last=run_last, timings=timings,
        )
    cards = [c.to_dict() for c in produced]

    # S2.3: a truncated run must not REPLACE a good feed with what it managed to
    # finish. The producer loop now stops when an enclosing statement deadline
    # expires (S2.2), so a diagnostic running under one can reach here with a
    # partial -- or empty -- set that is a fact about the DEADLINE, not about the
    # corpus.
    #
    # Gated STRICTLY on that expiry, and only when the new set is EMPTY and the
    # cached one is not. An unconditional "never replace non-empty with empty"
    # would freeze a stale Home forever on a corpus that genuinely yields no cards,
    # which is a worse failure than the one being fixed: the feed would stop being
    # about the corpus at all, and nothing would say so.
    #
    # MEMORY is the second reason, and there a PARTIAL set is not good enough either
    # (diagnostics rank 4): the run stopped because the machine was nearly out of memory,
    # so the producers it never reached are the ones whose cards would silently vanish
    # from Home -- the feed would look complete and be missing whatever ran last. When a
    # cached feed exists it is kept whole and the stop is logged; when none exists the
    # partial set is written (something beats an empty Home), and ``truncated_reason`` in
    # ``run_all_bounded``'s stats records why.
    memory_stopped = stats.get("truncated_reason") == "memory_short"
    # A pinned log is the same kind of stop as a memory one (the run ended between producers for a reason about the machine, not
    # the corpus), so it gets the same treatment: the previous feed is kept whole rather than shown with whatever ran last missing.
    pin_stopped = stats.get("truncated_reason") == "wal_pinned"
    machine_stopped = memory_stopped or pin_stopped
    stop_reason = "memory_short" if memory_stopped else "wal_pinned" if pin_stopped else "deadline"
    if stats.get("truncated") and (machine_stopped or not cards):
        existing = _read_cache()
        if existing and existing.get("cards"):
            _LOG.warning(
                "briefing refresh %s; keeping the %d cached cards rather than "
                "replacing Home with %d",
                "stopped because the machine was nearly out of memory"
                if memory_stopped
                else "stopped because the write-ahead log is pinned"
                if pin_stopped
                else "truncated by an enclosing deadline and produced no cards",
                len(existing["cards"]),
                len(cards),
            )
            # Said in the payload, not only in a log: the caller must not record this as a
            # refresh that surfaced cards (the Activity Ledger would claim one).
            kept = {**existing, "kept_reason": stop_reason}
            # Written into the cache as well, so Home (which reads the cache, not this return
            # value) can say that the feed it shows is the previous one and why. The next
            # refresh that completes replaces the whole payload, marker included.
            # (A refresh that lands between the read above and the write below still loses to
            # this one; the marker repair puts that right, so it is not guarded a second time.)
            if existing.get("generated_at") != started_with:
                # A refresh landed during this run: its feed is the newer one, so the marker is
                # not written (Home would call a fresh feed "the previous feed"); this call
                # still reports that it kept the cache, which is what its caller records.
                return kept
            try:
                _write_cache(kept)
            except OSError as exc:
                log_failure(_LOG, "could not record that the briefing refresh kept the cache", exc, level=logging.WARNING)
            return kept

    payload = {
        "version": CACHE_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        # The corpus size at generation time, so get_briefing can detect a STALE
        # cache (the corpus grew but the scheduler hasn't refreshed — e.g. the app
        # boots in airplane mode, so the scheduler is idle and a briefing built when
        # the corpus was tiny would otherwise show an empty Home forever despite a
        # large corpus; P0-3, field test 2026-06-22).
        "article_count": _article_count(session),
        # The shipped stoplist these cards were made under (R111 step T3): a different one
        # makes the cache stale, because a newly hidden word would otherwise stay in a title.
        "stoplist": _stoplist_fingerprint(),
        "cards": _sorted(cards),
        # Each producer's time and outcome on this refresh, and which producer made each card, for the card quality check
        # (Lane X). A map beside the cards rather than a key inside them: the cards keep Card.to_dict's shape.
        "producer_timings": timings,
        "card_producers": {
            str(getattr(c, "id", "")): getattr(c, "produced_by", "") for c in produced if getattr(c, "produced_by", "")
        },
    }
    if stats.get("truncated"):
        # A feed that is missing the producers the run never reached says so, in the cache
        # and in the view: a short feed must not read as a complete one.
        payload["incomplete_reason"] = stop_reason
    stopped = [str(p.get("name")) for p in stats.get("stopped_producers") or [] if p.get("name")]
    if watches_stopped and _WATCH_PRODUCER not in stopped:
        # R695: the watch pass stopped at the same bound, so the firings it did not reach are missing from this feed's watch cards.
        stopped.append(_WATCH_PRODUCER)
    if stopped:
        # Item 32: the producers stopped by their own bound, BY NAME, so Home can say which kinds of card this feed is missing.
        # Deliberately not an ``incomplete_reason``: that marker asks for an automatic repair every _MARKER_RETRY_S, and a
        # producer that needs longer than its bound would then be re-run, and re-stopped, every ten minutes for good.
        payload["stopped_producers"] = stopped
        payload["producer_deadline_s"] = PRODUCER_DEADLINE_S
    _write_cache(payload)
    _LOG.info("briefing refreshed: %d cards", len(cards))
    record_card_self_check(payload)
    # Warm the heavy whole-corpus read cache (top / trending / map) in this same
    # background pass, so the Home + Insights surfaces are instant and never trigger
    # a cold multi-second aggregation in the UI (perf, field report 2026-06-18).
    #
    # Not after a memory stop: the warm-up reads more of the corpus, and the run just
    # stopped because the machine was nearly out of memory.
    if not machine_stopped:
        try:
            from src.api.insights import warm_cache

            warm_cache(session)
        except Exception as exc:  # noqa: BLE001 - warming is best-effort, never fatal to the feed
            log_failure(_LOG, "insights cache warm failed; briefing continues", exc, level=logging.WARNING)
    return payload


_self_check_lock = threading.Lock()


def _self_check_path() -> Path:
    return _cache_path().with_name("card_quality_selfcheck.jsonl")


def record_card_self_check(payload: dict) -> None:
    """The recurring card self-check: the cheap card quality checks over the feed just written, one line kept in
    ``card_quality_selfcheck.jsonl`` beside the cache (newest 200). The Field data button carries the history; nothing
    is shown on Home. Pure work over the cards in memory (no corpus read), and never fatal to the feed."""
    try:
        from src.briefing.card_audit import check_trigger
        from src.briefing.card_quality import append_history, self_check
        from src.briefing.registry import producers

        per_card = {
            str(c.get("id")): {"arithmetic": check_trigger(c.get("trigger"))}
            for c in payload.get("cards") or [] if isinstance(c, dict)
        }
        record = self_check(payload, registered=[n for n, _p in producers()], per_card=per_card)
        path = _self_check_path()
        with _self_check_lock:  # two overlapping refreshes must not each drop the other's line
            lines = path.read_text("utf-8").splitlines() if path.exists() else []
            atomic_replace(path, "\n".join(append_history(lines, record)) + "\n", encoding="utf-8", fsync=False)
    except Exception as exc:  # noqa: BLE001 - a quality check must never break the feed it checks
        log_failure(_LOG, "card self-check not recorded; briefing continues", exc, level=logging.WARNING)


def _write_cache(payload: dict) -> None:
    atomic_replace(_cache_path(), json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8", fsync=False)


def _read_cache() -> dict | None:
    path = _cache_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text("utf-8"))
        if data.get("version") != CACHE_VERSION and data.get("version") not in _SERVABLE_PRIOR_VERSIONS:
            return None
        if data.get("version") != CACHE_VERSION:
            data["cards"] = [c for c in data.get("cards") or [] if c.get("type") not in NEAR_IDENTICAL_CARD_TYPES]
        return data
    except Exception as exc:  # noqa: BLE001 - a corrupt cache just triggers a recompute
        log_failure(_LOG, "briefing_cache.json unreadable; will recompute", exc, level=logging.WARNING)
        return None


def _present(payload: dict, *, include_dismissed: bool) -> dict:
    """Shape a cache payload into the API view, applying dismissals + grouping."""
    dismissed = dismissed_ids()
    cards = payload.get("cards", [])
    if not include_dismissed:
        visible = [c for c in cards if c["id"] not in dismissed]
    else:
        visible = [{**c, "dismissed": c["id"] in dismissed} for c in cards]
    buckets = []
    for b in BUCKETS:
        items = [c for c in visible if c["bucket"] == b]
        if items:
            buckets.append({"bucket": b, "label": BUCKET_LABELS[b], "cards": items})
    view = {
        "generated_at": payload.get("generated_at"),
        "count": len(visible),
        "total": len(cards),
        # Only the dismissed cards this feed holds: an id kept from a card no producer emits any
        # more is not a card the "Show N dismissed cards" button could bring back.
        "dismissed_count": sum(1 for c in cards if c["id"] in dismissed),
        "buckets": buckets,
        "cards": visible,
    }
    # Why this feed may not be the whole picture (diagnostics rank 4): the last refresh
    # stopped early, either leaving cards out ("incomplete") or leaving this earlier feed
    # in place ("kept"). Absent when the last refresh completed.
    for key in ("incomplete_reason", "kept_reason"):
        if payload.get(key) in ("memory_short", "deadline", "wal_pinned"):
            view[key] = payload[key]
    # Item 32: the kinds of card this feed is missing because their producer was stopped at its time bound, as the catalog's
    # plain labels (a name the catalog does not know is left out, never echoed: the cache is a file on disk).
    stopped = payload.get("stopped_producers")
    if isinstance(stopped, list) and stopped:
        labels = _producer_labels(stopped)
        if labels:
            view["stopped_producers"] = labels
            minutes = payload.get("producer_deadline_s")
            view["producer_deadline_min"] = (
                round(float(minutes) / 60.0) if isinstance(minutes, (int, float)) and minutes > 0
                else round(PRODUCER_DEADLINE_S / 60.0)
            )
    return view


def _producer_labels(names: list) -> list[str]:
    """The catalog's plain label for each known producer name, in order, without repeats. Never raises."""
    try:
        from src.briefing.catalog import spec_for
    except Exception:  # noqa: BLE001 - a missing catalog must never break Home
        return []
    out: list[str] = []
    for name in names[:64]:
        spec = spec_for(name) if isinstance(name, str) else None
        label = getattr(spec, "label", None) if spec is not None else None
        if isinstance(label, str) and label and label not in out:
            out.append(label)
    return out


# Row 792: what one Home poll reads from the database, kept per corpus GENERATION. A field instance answered this route
# 2,275 times in 11.9 h at a median 2.2 s, each call running the article count and the min/max of the dates again
# although nothing had been written in between. ``generation`` is the caller's token for "nothing was committed since"
# (``src/api/briefing.py`` builds it from the probes ``src/api/insights.py`` already keeps); ``None`` means it could not
# be read, and then nothing is remembered. One entry, the latest generation. Limit, stated: while something writes (a
# collection pass commits per batch) every poll sees a new generation and reads both again, as before.
_poll_lock = threading.Lock()
_poll_memo: dict = {"generation": None, "count": None, "tier": None}


def _poll_memo_get(generation, key: str):
    if generation is None:
        return None
    with _poll_lock:
        return _poll_memo[key] if _poll_memo["generation"] == generation else None


def _poll_memo_put(generation, key: str, value) -> None:
    if generation is None:
        return
    with _poll_lock:
        if _poll_memo["generation"] != generation:
            _poll_memo.update(generation=generation, count=None, tier=None)
        _poll_memo[key] = value


def _counter(session, generation):
    """A zero-argument callable that counts the corpus at most once per request, and not at all when the count of this
    ``generation`` is remembered. A count of 0 is never remembered: ``_article_count`` answers 0 for a failed read too."""
    counted: list[int] = []

    def _count_once() -> int:
        if not counted:
            known = _poll_memo_get(generation, "count")
            if known is None:
                known = _article_count(session)
                if known > 0:
                    _poll_memo_put(generation, "count", known)
            counted.append(known)
        return counted[0]

    return _count_once


def _cache_and_need(session, *, force: bool, count_once) -> tuple[dict | None, bool, bool]:
    """``(cached, need_recompute, stale)``: the cache as read, and whether a missing, forced or stale cache asks for a
    recompute. It starts nothing. The first half of :func:`get_briefing`, which documents the causes."""
    cached = _read_cache()
    # The first two causes are ``feed_is_current``'s, which readers that reuse this feed apply too (unthrottled there).
    stale = cached is not None and (
        _feed_outdated(session, cached, count=count_once)  # a servable prior shape, or a corpus that grew
        or _marker_wants_refresh(cached)
        or _stoplist_wants_refresh(cached)
        or _age_wants_refresh(cached, count=count_once)
    )
    return cached, bool(force or cached is None or stale), bool(stale)


def poll_unchanged_status(session, *, generation) -> dict:
    """Row 792, the conditional poll: everything a Home poll DOES besides building its answer (a missing or stale
    cache still starts ONE background refresh, under the same throttles), then the refresh state as the view carries
    it. The caller compares that state with the one it last served. It reads the cache file to judge staleness; it
    builds no view, reads no corpus tier and, on a remembered ``generation``, runs no count."""
    _cached, need_recompute, _stale = _cache_and_need(session, force=False, count_once=_counter(session, generation))
    if need_recompute:
        _ensure_background_refresh()
    return _refresh_status()


def get_briefing(
    session, *, force: bool = False, include_dismissed: bool = False, background: bool = False, generation=None
) -> dict:
    """Return the cached briefing (computing once if absent, ``force``, or STALE).

    Stale-recompute (P0-3): the scheduler refreshes the cache after each scrape, but
    the app boots in airplane mode (scheduler idle), so a briefing built when the
    corpus was small would otherwise leave Home empty forever despite a large corpus.
    If the corpus has grown materially since the cache, recompute — bounded so a
    stable corpus always reads the cache instantly.

    ``background`` (the HTTP path, field test 2026-06-24): NEVER recompute on the
    caller's thread — a 60K-article run_all + warm_cache takes minutes and froze Home
    on "Loading the briefing…". Kick ONE background recompute and serve the best cache
    we have now (the stale cards, or an honest ``building`` placeholder) with a
    ``refreshing`` flag + progress, so the request returns instantly and the UI shows a
    progress bar. ``background=False`` (tests / scheduler / explicit in-process callers)
    keeps the recompute SYNCHRONOUS on ``session`` — unchanged behaviour.

    ``generation`` (row 792): the caller's corpus-generation token, or ``None``. With one, the article count and the
    corpus tier are read once per generation (``_poll_memo``) instead of once per request."""
    # D4 (field diagnostics 2026-09-11): /api/briefing measured p95 60,113.8 ms, and it
    # ran the SAME `SELECT count(Article.id)` THREE times per request -- once for the
    # staleness check and twice more inside corpus_tier (which called _corpus_articles
    # and _is_young, each counting independently). Over a 1.34M-row table that is three
    # full index scans for one number that cannot change mid-request. Counted at most
    # ONCE here, lazily (a request that needs neither still pays nothing), and threaded
    # into both consumers.
    #
    # NOT the mechanism the field brief proposed. It looked for "a second pool
    # acquisition or a retry" on the strength of three routes landing within 700 ms of
    # exactly 60 s = 2x pool_timeout. There is no second acquisition: none of these
    # routes opens a second session on the request thread, and the ~60 s is
    # OO_STATEMENT_TIMEOUT_S, a DELIBERATE single statement deadline that happens to sit
    # at twice the pool timeout. /api/insights/latest and /api/insights/trending-windows
    # are therefore working as designed and are left alone. This route had a real
    # duplicate-work defect, and it is this one.
    _count_once = _counter(session, generation)
    cached, need_recompute, stale = _cache_and_need(session, force=force, count_once=_count_once)
    if need_recompute and background:
        # Off-request: kick one background recompute, serve the current cache meanwhile.
        _ensure_background_refresh()
        payload = cached
    elif need_recompute:
        if stale:
            _LOG.info("briefing cache is stale (corpus grew, an older cache shape, a stop marker to repair, a new stoplist, or an old feed over a grown corpus); recomputing")
        payload = refresh_briefing(session)
    else:
        payload = cached
    if payload is None:
        # Background path with no cache yet — an honest "building" placeholder that
        # never blocks; the UI shows the progress bar and re-polls until cards land.
        view: dict = {
            "generated_at": None,
            "count": 0,
            "total": 0,
            "dismissed_count": 0,
            "buckets": [],
            "cards": [],
            "building": True,
        }
    else:
        view = _present(payload, include_dismissed=include_dismissed)
    view.update(_refresh_status())
    # Additive: the corpus maturity STAGE (descriptive, never a score) so a Home
    # reader can calibrate how much weight to give the evidence cards. Computed
    # live from real corpus facts (cheap min/max + count) — not cached, so it is
    # always honest about the corpus as it stands right now. Never breaks the feed.
    from src.briefing.producers import corpus_tier

    try:
        tier = _poll_memo_get(generation, "tier")
        if tier is None:
            tier = corpus_tier(session, article_count=_count_once())
            if tier.get("articles", 0) > 0:  # a 0 may be a count that failed: not remembered
                _poll_memo_put(generation, "tier", tier)
        view["corpus_tier"] = copy.deepcopy(tier)
    except Exception as exc:  # noqa: BLE001 - the tier must never break the feed
        log_failure(_LOG, "corpus_tier failed; omitting from briefing", exc, level=logging.WARNING)
    return view
