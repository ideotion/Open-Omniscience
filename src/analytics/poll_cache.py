"""Background-refreshed memo cache for the POLLED alert strip (field test 2026-07-08, Item 8).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The Home severity-alert strip polls ``GET /api/signals/alerts`` on a short cadence.
That endpoint runs :func:`src.analytics.alerts.compute_alerts`, which re-scans the
space-time convergence pass (``find_convergences`` over a 45-day lookback) on EVERY
poll — measured p50 23.7 s / p95 60 s over 156 calls on the live 59K-article corpus,
saturating the single worker (the request-death-spiral driver). ``alerts.py`` itself
flagged this ("a shared/memoised convergence pass is a later optimisation, not
correctness"). This module IS that memoisation.

WHAT IT DOES (and, just as importantly, does NOT):
  * It serves the LAST computed :func:`compute_alerts` result for the polled params,
    refreshed in the BACKGROUND (from ``warm_cache`` after each scrape pass / at boot,
    and self-healed off the serve path when it goes stale). The convergence scan is
    NEVER run on the request/event-loop thread beyond the very first cold call.
  * The cached value is the SAME real value ``compute_alerts`` would return — just
    memoised. It is NOT a fabricated or a summarised number. A visible ``as_of`` (and
    ``cache_age_s`` / ``cached``) is attached so the UI can disclose the staleness; the
    ``method``/``caveat`` (still "a transparent rule over locally-cached signals, no
    network") are unchanged — the memoisation adds an as_of, it does not change WHAT is
    computed.

SAFE BY CONSTRUCTION (mirrors :mod:`src.analytics.rollup_serve`):
  * BIND-AWARE. A cache entry records the DB engine (``session.get_bind()``) it was
    computed over; it is only ever served to a session bound to that SAME engine. A
    process-lifetime singleton must never answer for a database it was not built from
    (a test fixture, an ad-hoc connection). Any mismatch → a fresh live compute.
  * FALL BACK TO LIVE on ANY miss — cold cache, bind mismatch, or an error path — so a
    caller always gets a correct answer, at worst slower (the first cold call only).
  * The heavy compute NEVER runs while the lock is held (the lock guards only the tiny
    dict read/write); the self-heal refresh runs on a background thread over its own
    ``session_scope`` and swaps the value in atomically. Each statement of that refresh
    is one bounded read and the connection goes back between statements (row 789,
    ``_one_bounded_read_at_a_time``).

No network (``compute_alerts`` reads the local hazard snapshot + local corpus only).
No score anywhere — every figure stays a real count carried straight from
``compute_alerts``.
"""

from __future__ import annotations

import copy
import logging
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

from sqlalchemy import event
from sqlalchemy.orm import Session

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

# Guards the tiny in-memory cache dict (never held across the heavy compute).
_LOCK = threading.Lock()
# Ensures at most ONE background self-heal refresh runs at a time.
_BUILD_LOCK = threading.Lock()

# key -> {"payload": dict, "built_at": float(epoch), "bind": <engine> | None}
_CACHE: dict[str, dict] = {}
# Only a handful of param combos are ever polled (the UI polls the defaults); bound the
# dict so a stray param sweep can never grow it without limit.
_MAX_KEYS = 8

# The endpoint/UI defaults — the key the background warmer populates and the poll reads.
DEFAULT_WITHIN_HOURS = 48
DEFAULT_HAZARD_MAX_AGE_HOURS = 48
DEFAULT_CONVERGENCE_LOOKBACK_DAYS = 45

# How old a served entry may get before the serve path kicks a background refresh. The
# PRIMARY refresher is ``warm_cache`` (after each scrape pass); this TTL is the self-heal
# floor for an idle-but-polled app. Serving continues (with an honest as_of) regardless
# of age — a stale-but-real value never triggers the request-thread recompute that this
# module exists to prevent. OO_ALERTS_CACHE_TTL_S overrides.
def _ttl_s() -> int:
    try:
        return max(1, int(os.getenv("OO_ALERTS_CACHE_TTL_S", "600")))
    except ValueError:
        return 600


def _key(within_hours: int, hazard_max_age_hours: int, convergence_lookback_days: int) -> str:
    return f"alerts|wh={within_hours}|hz={hazard_max_age_hours}|cv={convergence_lookback_days}"


def _bind_of(session: Session | None) -> object | None:
    try:
        return session.get_bind() if session is not None else None
    except Exception:  # noqa: BLE001 - any doubt -> no bind -> not cacheable/served
        return None


def _same_bind(session: Session | None, built_bind: object | None) -> bool:
    """True only when ``session`` queries the SAME database the entry was built over.

    Mirrors :func:`src.analytics.rollup_serve._same_bind` — the correctness net behind a
    process-lifetime singleton. ``get_db`` and ``session_scope`` both derive from the one
    ``SessionLocal`` bound to the module engine, so a background refresh (via
    ``session_scope`` or ``warm_cache``'s session) matches a request's ``get_db`` session
    in production, while a test fixture on its own engine never does.
    """
    if session is None or built_bind is None:
        return False
    try:
        return session.get_bind() is built_bind
    except Exception:  # noqa: BLE001 - any doubt -> live fallback
        return False


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds")


#: The scan's window and list length, the same ``compute_alerts`` defaults the strip always used; named here because the
#: refresh runs the scan itself (row 789) and hands the result to ``compute_alerts``.
_CONVERGENCE_WINDOW_DAYS = 7
_CONVERGENCE_LIMIT = 5
# What a strip with no convergence scan behind it carries: no cluster, and ``convergences_as_of`` null beside it.
_NO_SCAN: dict = {"clusters": [], "clusters_total": 0}


def _scan(session: Session, *, convergence_lookback_days: int) -> dict:
    """The convergence scan the strip shows (raises on failure; the caller decides what a failure means)."""
    from src.analytics.convergence import find_convergences

    return find_convergences(
        session,
        window_days=_CONVERGENCE_WINDOW_DAYS,
        lookback_days=convergence_lookback_days,
        limit=_CONVERGENCE_LIMIT,
    )


def _compute(
    session: Session,
    *,
    within_hours: int,
    hazard_max_age_hours: int,
    convergence_lookback_days: int,
    convergences_found: dict | None = None,
) -> dict:
    """Run the real :func:`compute_alerts` (no caching side effect). ``convergences_found`` is a scan made (or carried)
    by the caller; when absent ``compute_alerts`` runs the scan itself."""
    from src.analytics.alerts import compute_alerts

    return compute_alerts(
        session,
        within_hours=within_hours,
        hazard_max_age_hours=hazard_max_age_hours,
        convergence_lookback_days=convergence_lookback_days,
        convergence_window_days=_CONVERGENCE_WINDOW_DAYS,
        convergence_limit=_CONVERGENCE_LIMIT,
        convergences_found=convergences_found,
    )


def _scan_and_compute(
    session: Session,
    *,
    within_hours: int,
    hazard_max_age_hours: int,
    convergence_lookback_days: int,
) -> tuple[dict, dict | None]:
    """The scan, then ``compute_alerts`` over it. Returns ``(payload, found)``; ``found`` is ``None`` when the scan
    failed, and the payload then has no convergence (what ``compute_alerts`` itself does on a failed scan)."""
    try:
        found: dict | None = _scan(session, convergence_lookback_days=convergence_lookback_days)
    except Exception as exc:  # noqa: BLE001 - a scan problem must never break the alert
        log_failure(_LOG, "alert poll-cache: convergence read failed", exc, level=logging.WARNING)
        found = None
    payload = _compute(
        session,
        within_hours=within_hours,
        hazard_max_age_hours=hazard_max_age_hours,
        convergence_lookback_days=convergence_lookback_days,
        convergences_found=found if found is not None else _NO_SCAN,
    )
    return payload, found


def _store(
    key: str,
    payload: dict,
    bind: object | None,
    *,
    found: dict | None = None,
    found_at: float | None = None,
    fresh_scan: bool = False,
) -> float | None:
    """Cache ``payload`` under ``key`` with its build time + bind. Returns the build
    epoch, or ``None`` when the bind is unknown (an entry with no bind can never pass the
    bind gate, so it is not worth caching — avoids a dead/unservable slot).

    Row 789: the entry also keeps the convergence scan its payload shows (``found``) and when that scan was made
    (``found_at``; the entry's own build time when ``fresh_scan``; ``None`` when no scan is behind it), so a later
    refresh whose scan is stopped can carry it. Both go with the entry: replaced by the next store under the key,
    evicted with it, dropped by :func:`clear`."""
    if bind is None:
        return None
    built_at = time.time()
    with _LOCK:
        _CACHE[key] = {
            "payload": payload,
            "built_at": built_at,
            "bind": bind,
            "found": found,
            "found_at": built_at if fresh_scan else found_at,
        }
        if len(_CACHE) > _MAX_KEYS:
            oldest = min(_CACHE, key=lambda k: _CACHE[k]["built_at"])
            _CACHE.pop(oldest, None)
    return built_at


def _decorate(payload: dict, *, built_at: float, cached: bool, now: float, found_at: float | None = None) -> dict:
    """Attach the visible freshness disclosure. Returns a DEEP COPY of the cached payload
    so NO downstream caller can corrupt the cache: ``{**payload, …}`` only copies the TOP
    level, so a caller that mutates a nested list/dict in a served result (e.g. annotating
    convergence rows) would silently corrupt the shared cached object that later serves —
    and followers — reuse. The deep copy makes each serve independent. The alert payload is
    a small, bounded set of convergence clusters, so copying it is negligible next to the
    convergence scan this whole module exists to avoid. Adds NO score field.

    ``convergences_as_of`` (row 789): when the convergence scan the payload shows was made. It equals ``as_of`` when
    the refresh ran the scan whole, is older when the refresh carried an earlier scan because its own was stopped or
    put off, and is ``None`` when no scan is behind the payload (its convergences are then empty, not measured)."""
    out = copy.deepcopy(payload)
    out.update(
        {
            "as_of": _iso(built_at),
            "convergences_as_of": _iso(found_at) if found_at is not None else None,
            "cache_age_s": max(0, int(now - built_at)),
            "cached": bool(cached),
            "cache_note": (
                "Memoised alert strip: the SAME locally-computed result, refreshed in the "
                "background — see as_of for its age. Nothing here is fetched from the network."
            ),
        }
    )
    return out


def get_alerts(
    session: Session,
    *,
    within_hours: int = DEFAULT_WITHIN_HOURS,
    hazard_max_age_hours: int = DEFAULT_HAZARD_MAX_AGE_HOURS,
    convergence_lookback_days: int = DEFAULT_CONVERGENCE_LOOKBACK_DAYS,
) -> dict:
    """The request path for ``GET /api/signals/alerts`` — never recomputes convergence
    on the request thread once warm.

    Serves the memoised ``compute_alerts`` payload (bind-gated) with a visible ``as_of``,
    kicking a background self-heal when it is older than the TTL. On a cold cache OR a
    bind mismatch it falls back to a live compute (once), populates, and returns it. The
    numbers are identical to a direct ``compute_alerts`` call — only the latency (and the
    added as_of/cached disclosure) differs.
    """
    key = _key(within_hours, hazard_max_age_hours, convergence_lookback_days)
    now = time.time()
    with _LOCK:
        entry = _CACHE.get(key)
    if entry is not None and _same_bind(session, entry.get("bind")):
        built_at = entry["built_at"]
        if (now - built_at) > _ttl_s():
            _trigger_self_heal(within_hours, hazard_max_age_hours, convergence_lookback_days)
        return _decorate(
            entry["payload"], built_at=built_at, cached=True, now=now, found_at=entry.get("found_at"),
        )
    # S3.1: a COLD cache on the POLLED default params no longer computes here.
    #
    # The cold path was the death spiral's own engine. compute_alerts measured
    # p50 23.7 s on the field corpus, and the background build takes just as
    # long -- so every Home poll arriving during that window found the cache
    # still cold and started its OWN full convergence scan, on the request
    # thread, in parallel. _BUILD_LOCK stopped a second BACKGROUND build; it
    # never stopped the request ones.
    #
    # Only the default params take this branch. A caller asking for a window
    # nobody polls is a one-off question that must still get an answer, so it
    # computes live exactly as before (its negative twin pins that).
    #
    # Row 789: the kick always starts a build when none is running (a wait after a stopped scan puts off the scan
    # only, never the build), so "building" is answered only while a build is in fact running.
    # Row 866: one exception, a build thread the system refused to start; that one poll is answered "building" and the next kicks again.
    if _is_default(within_hours, hazard_max_age_hours, convergence_lookback_days):
        _kick_background_refresh(within_hours, hazard_max_age_hours, convergence_lookback_days)
        return _building_payload()
    fresh, found = _scan_and_compute(
        session,
        within_hours=within_hours,
        hazard_max_age_hours=hazard_max_age_hours,
        convergence_lookback_days=convergence_lookback_days,
    )
    built_at = _store(key, fresh, _bind_of(session), found=found, fresh_scan=found is not None) or now
    return _decorate(fresh, built_at=built_at, cached=False, now=now, found_at=built_at if found is not None else None)


def _is_default(within_hours: int, hazard_max_age_hours: int, convergence_lookback_days: int) -> bool:
    return (
        within_hours == DEFAULT_WITHIN_HOURS
        and hazard_max_age_hours == DEFAULT_HAZARD_MAX_AGE_HOURS
        and convergence_lookback_days == DEFAULT_CONVERGENCE_LOOKBACK_DAYS
    )


def _building_payload() -> dict:
    """The honest answer while the first scan is still running.

    The measured fields are OMITTED, not zeroed. ``total: 0`` beside
    ``building: true`` would read as "no alerts" to anything that does not check
    the flag -- and the strip's own render guard is exactly `if (!d.total) hide`,
    so a zero here would turn a scan in flight into a silently empty panel. An
    absent total cannot be mistaken for a measured one.
    """
    return {
        "building": True,
        "cached": False,
        "as_of": None,
        "reason": (
            "the alert scan is running in the background; this is not a result yet"
        ),
        "method": "no figure is reported until the scan that produces it has finished",
    }


def refresh_alerts(
    session: Session,
    *,
    within_hours: int = DEFAULT_WITHIN_HOURS,
    hazard_max_age_hours: int = DEFAULT_HAZARD_MAX_AGE_HOURS,
    convergence_lookback_days: int = DEFAULT_CONVERGENCE_LOOKBACK_DAYS,
) -> dict:
    """THE background refresh path (called from ``warm_cache`` after each scrape pass and
    at boot — always on a background thread, so a multi-second convergence scan here never
    touches the request/event-loop thread). Computes ``compute_alerts`` over ``session``
    and stores it keyed by params + the session's bind. Returns the fresh payload."""
    fresh, found = _scan_and_compute(
        session,
        within_hours=within_hours,
        hazard_max_age_hours=hazard_max_age_hours,
        convergence_lookback_days=convergence_lookback_days,
    )
    _store(
        _key(within_hours, hazard_max_age_hours, convergence_lookback_days),
        fresh,
        _bind_of(session),
        found=found,
        fresh_scan=found is not None,
    )
    return fresh


#: After a refresh whose convergence scan was STOPPED (its bound, short memory, or no pooled connection), the scan is not
#: run again before this many TTLs (``_ttl_s``, 600 s by default) have passed since that refresh ended: 6 TTLs, one hour by
#: default, and it follows ``OO_ALERTS_CACHE_TTL_S``. Refreshes still run meanwhile (hazards and watches are read anew;
#: the last whole scan is carried). Without it the scan would start again after every scrape pass and on every poll of
#: an entry older than the TTL, and hold the log for the bound each time.
_STOPPED_RETRY_TTLS = 6
# key -> time.monotonic() before which the scan is not run for that key (set by a stopped scan, cleared by a whole one).
_RETRY_NOT_BEFORE: dict[str, float] = {}

#: The oldest whole scan a refresh carries, in seconds (row 789). The strip shows no time for its convergences, so a scan
#: that keeps being stopped must not leave a list of any age on screen: past this, nothing is carried and the strip shows
#: no convergences, as main did for a failed scan. Six hours: on main a scan that ran past its bound still finished within
#: hours, so nothing older was shown there either.
_CARRY_MAX_S = 6 * 3600.0


@contextmanager
def _one_bounded_read_at_a_time(session: Session) -> Iterator[dict]:
    """While the block runs, every SELECT the refresh sends through ``session`` is one bounded read (row 789).

    WHAT IT DOES:
      * each statement runs under its own ``statement_deadline`` of ``PRODUCER_DEADLINE_S`` (600 s: the bound Home's
        refresh already puts on the producer that runs this same scan), so one statement holds its place in the
        write-ahead log for that long at most;
      * its rows are fetched whole before the caller sees the first one, and loaded entities are detached from the
        session, so what the refresh carries on is plain values: a later attribute read never sends a statement;
      * the read transaction is then ended and the pooled connection handed back (``release_idle_connection``), so
        between two statements, and during the Python work between them, the refresh holds no connection at all;
      * a statement that was stopped (``StatementTimeout``, ``MemoryShort``) or found no pooled connection is noted in
        the yielded dict (``stopped``: the class name) and raised on, unchanged.

    WHAT IT DOES NOT DO. It does not make the scan faster, and it does not bound the whole refresh: a scan of many
    statements may still take long, each of them under the bound. What a stopped statement means for the strip is the
    caller's business (``_kick_background_refresh``: the last whole convergence scan is carried, hazards and watches
    are read anew).

    WHY. The refresh ran for hours on large stores (a pooled connection of this thread was seen 11,664 s old) with no
    bound on any statement. Measured on the app's driver mode (pysqlite's legacy transactions): a session whose statement
    has ended holds a pool slot but no place in the log, so what kept the log from being reset was each statement for as
    long as it ran, and the hold on the pool slot is what the storage guard's report listed. Under an explicit ``BEGIN``
    (the read-snapshot engines) the whole refresh would be one snapshot, and the release ends that as well.

    THE FIGURES are the same on a store nobody writes to. On a live store each statement reads the store as it is at
    that moment, which is what the app's driver mode already did; the strip's counts were never one snapshot.

    LIMITS. ``statement_deadline``'s own: it cannot stop a statement whose work is one VM opcode, and it is asked once
    per 20,000 opcodes. A statement that is not a SELECT, and one sent on ``session.connection()`` directly, is left
    as it was (the refresh sends neither). An entity read here is detached, so code that relied on a lazy load would
    raise instead of reading; the refresh's readers use loaded columns only. Memory: fetching the rows whole and
    handing them on costs a second list of row objects for a moment (measured on 300,000 six-column rows: a peak of
    162 MB against 130 MB for the plain read; handing the rows over one by one did not lower it). Only this session
    is touched."""
    seen: dict = {"stopped": None}
    try:
        from sqlalchemy.exc import TimeoutError as PoolTimeout

        from src.briefing.registry import PRODUCER_DEADLINE_S
        from src.database.maintenance import StatementTimeout, statement_deadline
        from src.database.session import release_idle_connection
    except Exception:  # noqa: BLE001 - no DB layer: nothing to bound
        yield seen
        return

    # Whether one of this session's statements is being run right now (a statement can run another while its rows are
    # loaded). One session, one thread: a plain cell is enough.
    running = [False]

    def _bounded(state):  # type: ignore[no-untyped-def]
        if not state.is_select:
            return None
        if running[0]:
            # A statement run while an outer one's rows are being loaded: the outer one's deadline is armed on this
            # connection, and ending the transaction here would take the outer cursor with it.
            return None
        running[0] = True
        try:
            with statement_deadline(state.session, seconds=PRODUCER_DEADLINE_S):
                frozen = state.invoke_statement().freeze()
        except (StatementTimeout, PoolTimeout) as exc:  # MemoryShort is a StatementTimeout
            seen["stopped"] = type(exc).__name__
            raise
        finally:
            running[0] = False
            # Detach first: ending the transaction expires every entity still attached, and an expired entity sends
            # a SELECT of its own on its next attribute read. Not when the session carries unwritten work (the
            # refresh has none): detaching would drop it, and the release declines such a session by itself.
            sess = state.session
            if not (sess.new or sess.dirty or sess.deleted):
                sess.expunge_all()
            release_idle_connection(sess)
        return frozen()

    event.listen(session, "do_orm_execute", _bounded)
    try:
        yield seen
    finally:
        try:
            event.remove(session, "do_orm_execute", _bounded)
        except Exception as exc:  # noqa: BLE001 - teardown must never replace the refresh's outcome
            log_failure(_LOG, "alert poll-cache: read listener removal failed", exc, level=logging.DEBUG)


def _kick_background_refresh(
    within_hours: int, hazard_max_age_hours: int, convergence_lookback_days: int
) -> None:
    """Kick ONE background refresh over the PROCESS store (``session_scope``) when no
    refresh is already in flight. Non-blocking; the stale-but-real value keeps being
    served meanwhile. Shared by the ``warm_cache`` hook (:func:`refresh`) and the serve
    path's self-heal (:func:`get_alerts` on a stale entry).

    Row 789. The refresh's reads are bounded one by one (:func:`_one_bounded_read_at_a_time`). The refresh runs the
    convergence scan first, then ``compute_alerts`` over that scan (hazards from the disk snapshot, fired watches):
      * scan whole: the payload is stored; ``convergences_as_of`` is its own time; any wait is cleared;
      * scan stopped (a statement over its bound, short memory, no pooled connection): the payload is stored with the
        last whole scan of the same store carried in and ``convergences_as_of`` set to when that scan was made (none
        to carry: no convergence and ``convergences_as_of`` null), so hazards and watches are always new; and the scan
        is not run again before ``_STOPPED_RETRY_TTLS`` TTLs (one hour by default). During that wait refreshes still
        start as usual, read hazards and watches, and carry the last scan without running it. The wait lives in this
        process and ends with it;
      * scan failed otherwise: the same carry, without the wait (as before row 789, the next refresh tries again).
    If a statement of the hazards or watches part is stopped, ``compute_alerts`` would report that part empty, so such a
    payload does not replace an entry of the same store that is already there (on a cold cache it is stored)."""
    key = _key(within_hours, hazard_max_age_hours, convergence_lookback_days)
    if not _BUILD_LOCK.acquire(blocking=False):
        return  # a refresh is already running

    def _run() -> None:
        scanned = False  # row 1114: a trim only after a refresh that ran the convergence scan
        try:
            from src.database.session import session_scope

            with session_scope() as s, _one_bounded_read_at_a_time(s) as reads:
                with _LOCK:
                    earlier = _CACHE.get(key)
                    not_before = _RETRY_NOT_BEFORE.get(key)
                if earlier is not None and not _same_bind(s, earlier.get("bind")):
                    earlier = None  # a scan of another store is never carried
                carried = earlier.get("found") if earlier is not None else None
                carried_at = earlier.get("found_at") if carried is not None and earlier is not None else None
                if carried_at is not None and time.time() - carried_at > _CARRY_MAX_S:
                    carried, carried_at = None, None  # too old to show without a time on screen

                found = None
                scan_stopped = None
                if not_before is not None and time.monotonic() < not_before:
                    scan_stopped = "wait"  # the last scan was stopped: not run again yet
                else:
                    try:
                        scanned = True
                        found = _scan(s, convergence_lookback_days=convergence_lookback_days)
                    except Exception as exc:  # noqa: BLE001 - a scan problem must never break the alert
                        log_failure(_LOG, "alert poll-cache: convergence read failed", exc, level=logging.WARNING)
                        scan_stopped = reads.get("stopped")
                    with _LOCK:
                        if found is not None:
                            _RETRY_NOT_BEFORE.pop(key, None)
                        elif scan_stopped:
                            _RETRY_NOT_BEFORE[key] = time.monotonic() + _STOPPED_RETRY_TTLS * _ttl_s()
                    if scan_stopped:
                        _LOG.warning(
                            "alert poll-cache: the convergence scan was stopped (%s); the last whole scan is carried "
                            "and the scan is not run again for %d s", scan_stopped, _STOPPED_RETRY_TTLS * _ttl_s(),
                        )
                reads["stopped"] = None

                fresh = _compute(
                    s,
                    within_hours=within_hours,
                    hazard_max_age_hours=hazard_max_age_hours,
                    convergence_lookback_days=convergence_lookback_days,
                    convergences_found=found if found is not None else (carried if carried is not None else _NO_SCAN),
                )
                if reads.get("stopped") and earlier is not None:
                    _LOG.warning(
                        "alert poll-cache: a hazards or watches read of the refresh was stopped (%s); the earlier "
                        "strip is kept", reads.get("stopped"),
                    )
                elif found is not None:
                    _store(key, fresh, _bind_of(s), found=found, fresh_scan=True)
                else:
                    _store(key, fresh, _bind_of(s), found=carried, found_at=carried_at)
        except Exception as exc:  # noqa: BLE001 - a background accelerator must never crash the app
            log_failure(_LOG, "alert poll-cache background refresh failed", exc, level=logging.WARNING)
        finally:
            _BUILD_LOCK.release()
            # Row 1114: the scan's working set and session are let go by now; give the pages back.
            if scanned:
                try:
                    from src.scheduler.hygiene import release_after_burst

                    release_after_burst("the alert strip's refresh")
                except Exception:  # noqa: BLE001 - the trim (and its import) never replaces this work's outcome
                    pass

    try:
        threading.Thread(target=_run, name="alerts-poll-refresh", daemon=True).start()
    except Exception as exc:  # noqa: BLE001 - "can't start new thread" is what a machine short of memory raises
        # Row 866: the thread that would have released the lock never ran. Release it here, or no later refresh starts
        # and ``status()`` says "refreshing" until the app restarts. The next kick tries again.
        _BUILD_LOCK.release()
        log_failure(_LOG, "alert poll-cache: could not start the refresh thread", exc, level=logging.WARNING)


def _trigger_self_heal(
    within_hours: int, hazard_max_age_hours: int, convergence_lookback_days: int
) -> None:
    """Self-heal a STALE served entry off the serve path (for an idle-but-polled app;
    ``warm_cache`` is the primary refresher). Never blocks the request."""
    _kick_background_refresh(within_hours, hazard_max_age_hours, convergence_lookback_days)


def refresh(_session: Session | None = None) -> None:
    """The ``warm_cache`` hook — kick a background (re)build of the DEFAULT-param alert
    payload after each scrape pass / at boot, so the polled strip stays fresh without ever
    paying the convergence scan on the request thread. Mirrors
    :func:`src.analytics.rollup_serve.refresh` / ``map_serve.refresh``: non-blocking, its
    own ``session_scope`` (so it never touches the caller's session), best-effort. The
    ``_session`` argument is accepted for call-site symmetry and intentionally unused."""
    _kick_background_refresh(
        DEFAULT_WITHIN_HOURS, DEFAULT_HAZARD_MAX_AGE_HOURS, DEFAULT_CONVERGENCE_LOOKBACK_DAYS
    )


def status() -> dict:
    """Honest state of the memo cache (for diagnostics/tests). No score."""
    with _LOCK:
        entries = {
            k: {
                "built_at": _iso(v["built_at"]),
                "age_s": max(0, int(time.time() - v["built_at"])),
                "has_bind": v.get("bind") is not None,
            }
            for k, v in _CACHE.items()
        }
    return {"ttl_s": _ttl_s(), "refreshing": _BUILD_LOCK.locked(), "entries": entries}


def clear() -> None:
    """Drop every cached entry (used by tests to stay order-independent)."""
    with _LOCK:
        _CACHE.clear()
        _RETRY_NOT_BEFORE.clear()
