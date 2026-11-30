"""Serve-stale + ONE background recompute for the POLLED count endpoints (S3.2).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHAT THIS REPLACES, and WHY the thing it replaces did not work.

``/api/database/stats`` is polled every 4 s by the Library storage view and every
15 s by Home; ``/api/database/figures`` every 16 s; ``/api/library/overview``
reuses the first. Each recomputes whole-table ``COUNT(*)``s -- on the field
corpus the ``keyword_mentions`` count alone measured 43 s, on the request thread.

Both endpoints carried a cache described as VERIFIED: an entry was served only
while two probes -- ``PRAGMA data_version`` and ``SELECT total_changes()`` --
proved the database unchanged. The claim was true and the mechanism was dead.
Both probe components are PER CONNECTION, and they diverge by opposite
mechanisms:

  * ``total_changes()`` counts only the writes THIS connection made since it
    opened, so two pooled connections disagree PERMANENTLY, not transiently;
  * ``data_version`` is the inverse -- it does NOT tick for the connection that
    made the change and DOES tick for every other one.

Measured through the production functions on a two-connection pool with ZERO
writes: six reads, six recomputes -- a 0% hit rate. The default engine runs
``pool_size=5`` + 10 overflow, so on a live server the cache essentially never
served, and every poll paid the full scan inline. That is the request-thread
death spiral this module exists to end.

THE PROBE THIS USES INSTEAD is the write gate's own ``grants`` counter: one
process-global monotonic int, bumped once per write transaction by whichever
thread performs it. Measured against the four properties the pair could not hold
together: pure reads do not bump it (10 reads, unchanged); it sees this
connection's own write (0 -> 1); it sees another connection's write read from
anywhere (1 -> 2); and it is comparable across connections by construction.

ITS HONEST LIMITS, stated rather than papered over. ``grants`` is bumped by the
ORM flush / ORM-DML listeners and by explicit ``write_lock()``, so it does NOT
see (a) a write made on a Core connection outside the gate (a bare textual
``session.execute(text("INSERT ..."))`` was this too, measured unchanged at 2,
until 2026-10-06, when the gate learned to read a textual write's first word),
nor (b) a write from another PROCESS. (b) is
bounded by the same assumption the whole single-writer design already rests on;
(a) is what ``write_lock()`` exists to prevent. Neither is left to luck: the
corpus-swap path calls :func:`invalidate` explicitly, and every served payload
carries its real ``as_of``/``cache_age_s`` -- the guarantee offered is that the
age is VISIBLE, never that it is zero.

THE SHAPE (mirrors :mod:`src.analytics.poll_cache`, which does this for alerts):
  * BIND-AWARE. An entry records the engine it was built over and is served only
    to a session bound to that same engine; a test fixture on its own engine
    never reads another database's numbers.
  * SERVE-STALE. A warm entry is returned immediately, always. A recompute is
    kicked in the BACKGROUND (its own ``session_scope``) only when the entry is
    older than its TTL *and* the probe says something was written -- so an idle
    app rebuilds nothing at all and a collecting one rebuilds at most once per
    TTL, never on the request thread.
  * SINGLE-FLIGHT COLD START. By default the first caller computes inline (these are
    plain ``def`` handlers, so that blocks a threadpool worker, not the event loop);
    concurrent cold callers wait on the same per-key lock and then find the entry
    warm. N simultaneous polls can never start N scans. A key whose compute is a
    whole-table scan passes ``cold_payload`` instead: the first caller is answered at
    once with the cheap part marked ``pending`` and the scan runs once, in the
    background (``/api/database/figures``: 55 s inline on the field corpus, 2026-10-16).

The numbers are the SAME real counts the endpoints always returned -- memoised,
never estimated, never a score.
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

_LOCK = threading.Lock()
#: Signalled, under ``_LOCK``, each time a build lock is released, so an inline waiter retakes it under ``_LOCK`` too.
_BUILD_RELEASED = threading.Condition(_LOCK)
# key -> {"payload", "built_at", "checked_at", "probe", "bind"}
_CACHE: dict[str, dict] = {}
# One build lock PER KEY: a cold /figures must not block a warm /stats behind it.
_BUILD_LOCKS: dict[str, threading.Lock] = {}
_BUILD_LOCKS_GUARD = threading.Lock()
# key -> when the background recount now in flight for it started (under _LOCK).
# Published as ``recount_running_s``, so a client can say "the server is busy"
# only when a recount has MEASURABLY failed to finish, never from age alone.
_RECOUNT_STARTED: dict[str, float] = {}
# Bumped by :func:`invalidate` under ``_LOCK`` (the whole cache, or one key). A compute captures ``_generation(key)`` BEFORE it reads
# the database and :func:`_store` refuses, under the same lock, to store what was computed across a bump: a swap that lands after a
# compute's last own check and before its store would otherwise cache the old file's numbers on the same engine object. The counters
# are never reset (a Python int does not overflow); a key that was never invalidated reads (all, 0).
_GEN_ALL = [0]
_GEN_KEYS: dict[str, int] = {}
# Only a handful of fixed keys exist (they are module constants at the call
# sites, never user input), but bound the dict anyway.
_MAX_KEYS = 16


def _build_lock(key: str) -> threading.Lock:
    with _BUILD_LOCKS_GUARD:
        lock = _BUILD_LOCKS.get(key)
        if lock is None:
            lock = _BUILD_LOCKS[key] = threading.Lock()
        return lock


def change_probe() -> int | None:
    """A process-global, cross-connection-comparable "was anything written" token.

    Returns the write gate's ``grants`` count, or ``None`` when no such reading is
    available (the gate disabled via ``OO_WRITE_GATE=0``, or an unexpected error).
    ``None`` means "no probe" and is NEVER treated as "nothing changed": the
    caller then falls back to the TTL alone, which is the conservative direction.
    """
    try:
        from src.database.writer import gate_enabled, write_gate_stats

        if not gate_enabled():
            return None
        return int(write_gate_stats().get("grants", 0))
    except Exception:  # noqa: BLE001 - a probe that cannot read must not break a read
        return None


def _bind_of(session: Session | None) -> object | None:
    try:
        return session.get_bind() if session is not None else None
    except Exception:  # noqa: BLE001 - any doubt -> no bind -> not cacheable
        return None


def _same_bind(session: Session | None, built_bind: object | None) -> bool:
    """True only when ``session`` queries the SAME database the entry was built over.

    The correctness net behind a process-lifetime singleton, mirroring
    :func:`src.analytics.poll_cache._same_bind`.
    """
    if session is None or built_bind is None:
        return False
    try:
        return session.get_bind() is built_bind
    except Exception:  # noqa: BLE001 - any doubt -> live fallback
        return False


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds")


def _decorate(
    entry: dict,
    *,
    ttl_s: int,
    cached: bool,
    now: float,
    verified: bool = False,
    recount_started: float | None = None,
) -> dict:
    """Attach the visible freshness disclosure to a DEEP COPY of the cached payload.

    A deep copy because ``{**payload}`` copies only the top level: a caller that
    mutated a nested dict in a served result (``counts`` here) would corrupt the
    shared object every later serve reuses. These payloads are small maps of
    integers, so copying them is nothing next to the scan being avoided.

    AGE IS NOT STALENESS. ``cache_age_s`` is time since the value was BUILT, and on
    an idle app it grows without bound because nothing is ever rebuilt -- correctly,
    since nothing was written. Home read every such value as "(server busy)" beside
    "Automatic collection: stopped" (2026-09-27 re-walk H-1, P-5, T-4, U-1). So the
    payload also says what the server KNOWS: ``verified_current`` is true only when
    the write counter proves nothing was written since ``as_of`` (the value is exact
    now, whatever its age; a missing probe is never read as verified), and
    ``recount_running_s`` is how long the background recount in flight has run, or
    ``None`` when none is -- a measurement a "busy" claim can rest on.
    """
    built_at = entry["built_at"]
    out = copy.deepcopy(entry["payload"])
    out["computed_at"] = _iso(built_at)
    out["cache_ttl_s"] = ttl_s
    out["as_of"] = _iso(built_at)
    out["cache_age_s"] = max(0, int(now - built_at))
    out["cached"] = bool(cached)
    out["verified_current"] = bool(verified)
    out["recount_running_s"] = (
        None if recount_started is None else max(0, int(now - recount_started))
    )
    return out


def _recount_started(key: str) -> float | None:
    with _LOCK:
        return _RECOUNT_STARTED.get(key)


def _generation(key: str) -> tuple[int, int]:
    """The invalidation generation a compute of ``key`` is about to start under; see ``_GEN_ALL``."""
    with _LOCK:
        return _GEN_ALL[0], _GEN_KEYS.get(key, 0)


def invalidation_count() -> int:
    """How many times :func:`invalidate` has dropped every entry: a caller that keeps a result beside the cache keys on it,
    so a swap, a VACUUM or the panic wipe changes its key as well as running its hook (row 513 A)."""
    with _LOCK:
        return _GEN_ALL[0]


def _store(key: str, payload: dict, bind: object | None, probe: int | None, generation: tuple[int, int] | None = None) -> None:
    """Cache ``payload``. An entry with no bind is not stored: it could never pass
    the bind gate, so it would occupy a slot that can never be served.

    ``generation``, when given, is what :func:`_generation` read before the payload's compute began: if the cache was invalidated
    since (checked under the lock the store takes), the payload may be about a file that was swapped out and is not stored."""
    now = time.time()
    # A payload may carry ``__ttl_s__``: how long THIS entry stands before a recompute is considered. It is how a recorded
    # failure holds its stated window instead of being retried at the endpoint's normal interval (the retry is a scan).
    own_ttl = payload.pop("__ttl_s__", None) if isinstance(payload, dict) else None
    # ``__unverified__``: the payload carries a part that is NOT as of the probe (a count carried from an earlier pass), so the
    # probe must never vouch for it. Stored with no probe, the entry is never "still exactly right because nothing was
    # written": every poll past the TTL recomputes, and the compute decides what is still carried.
    if isinstance(payload, dict) and payload.pop("__unverified__", None):
        probe = None
    # ``__discard__``: the payload was computed over a corpus that may have been swapped out while it ran; it is returned to the
    # caller that asked and never stored, so the next poll computes again over the file that is there now.
    if isinstance(payload, dict) and payload.pop("__discard__", None):
        return
    if bind is None:
        return
    with _LOCK:
        if generation is not None and generation != (_GEN_ALL[0], _GEN_KEYS.get(key, 0)):
            return
        _CACHE[key] = {
            "payload": payload,
            "built_at": now,
            "checked_at": now,
            "probe": probe,
            "bind": bind,
            "ttl_s": own_ttl,
        }
        if len(_CACHE) > _MAX_KEYS:
            oldest = min(_CACHE, key=lambda k: _CACHE[k]["built_at"])
            _CACHE.pop(oldest, None)


def refresh(key: str, compute, *, probe: int | None = None) -> dict | None:
    """THE background recompute path: run ``compute(session)`` over a FRESH
    ``session_scope`` session and store the result.

    Always called on a background thread (or directly by a test), never on the
    request thread. Returns the fresh payload, or ``None`` if it could not run.
    """
    try:
        from src.database.session import session_scope

        with session_scope() as s:
            generation = _generation(key)  # BEFORE the compute reads anything
            fresh = compute(s)
            _store(key, fresh, _bind_of(s), change_probe() if probe is None else probe, generation)
            return fresh
    except Exception as exc:  # noqa: BLE001 - a background accelerator must never crash the app
        log_failure(_LOG, f"served-cache background refresh failed for {key}", exc, level=logging.WARNING)
        return None


def _kick_background_refresh(key: str, compute) -> float | None:
    """Kick ONE background recompute for ``key`` when none is already in flight.

    Non-blocking: the stale-but-real value keeps being served meanwhile, which is
    the entire point -- a poll must never wait on the scan.

    Returns when the recompute in flight started: the one this call started, or the one already running, or ``None`` when
    none is (one that was running has just ended). The caller takes the start from HERE, never from a second read after
    the kick: a compute fast enough to end before that read has already taken its start out of ``_RECOUNT_STARTED``, which
    answered a cold poll "computing" with no start time (``pending_since: null``, seen on CI, run 43808845357).
    """
    lock = _build_lock(key)
    # The build lock and the recorded start change together, under ``_LOCK``, here and where the compute ends: a lock that is
    # held always has a start beside it, so a poll that finds the lock taken never reads "running, since nothing". Taking
    # the build lock without waiting while ``_LOCK`` is held cannot deadlock (the inline path's order, build lock then
    # ``_LOCK``, never waits on ``_LOCK`` while another thread waits on it for the build lock).
    with _LOCK:
        if not lock.acquire(blocking=False):
            return _RECOUNT_STARTED.get(key)  # a rebuild for this key is already running
        started = time.time()
        _RECOUNT_STARTED[key] = started

    def _run() -> None:
        # The probe is read BEFORE the compute: a write that lands mid-scan must
        # leave the stored token behind the current one, so the next expiry
        # rebuilds again rather than treating the half-old value as verified.
        before = change_probe()
        try:
            refresh(key, compute, probe=before)
        finally:
            with _LOCK:
                _RECOUNT_STARTED.pop(key, None)
                lock.release()
                _BUILD_RELEASED.notify_all()

    try:
        threading.Thread(target=_run, name=f"served-cache-{key}", daemon=True).start()
    except Exception:
        # A thread that never started must not look in flight, nor hold the lock.
        with _LOCK:
            _RECOUNT_STARTED.pop(key, None)
            lock.release()
            _BUILD_RELEASED.notify_all()
        raise
    return started


def cached(key: str, compute, session: Session, *, ttl_s: int, cold_payload=None) -> dict:
    """Serve ``key``, computing at most once and never on a poll.

    ``compute`` takes a Session and returns the payload dict, so the SAME callable
    can be re-run by the background refresher over its own session -- a closure
    over the request's session would be used after that session is closed, from
    another thread.

    ``cold_payload`` (a callable taking the request's Session and returning the CHEAP part of the payload) makes the cold start
    non-blocking: the first caller starts ONE background compute (single-flight, the same path as a stale refresh) and is
    answered at once with that cheap part, marked ``pending`` with the time the compute started. Without it the first caller
    computes inline, as before. A cold-start scan on the request thread measured 55 s on the field corpus.
    """
    now = time.time()
    probe = change_probe()
    with _LOCK:
        entry = _CACHE.get(key)
        servable = entry is not None and _same_bind(session, entry.get("bind"))
        snapshot = dict(entry) if (servable and entry is not None) else None

    if snapshot is not None:
        age = now - snapshot["checked_at"]
        verified = probe is not None and probe == snapshot["probe"]
        own_ttl = snapshot.get("ttl_s")
        if age >= (own_ttl or ttl_s):
            if verified and not own_ttl:
                # Nothing was written since this value was computed, so it is not
                # merely fresh enough -- it is still exactly right. Re-stamp the
                # CHECK time and leave built_at alone, so `as_of` keeps telling the
                # truth about the value's real age while the interval restarts.
                with _LOCK:
                    live = _CACHE.get(key)
                    if live is not None and live["built_at"] == snapshot["built_at"]:
                        live["checked_at"] = now
            else:
                # An unverified value, OR a recorded failure whose window has ended: a failure is not a value that "is still
                # exactly right" because nothing was written (the load that caused it ends exactly when the writes stop), so
                # the window ending starts the compute again, as the failure's own text promises.
                _kick_background_refresh(key, compute)
        return _decorate(snapshot, ttl_s=ttl_s, cached=True, now=now, verified=verified,
                         recount_started=_recount_started(key))

    if cold_payload is not None:
        # Non-blocking cold start: one background compute (a second caller finds the lock taken and starts nothing), the cheap
        # part answered now. The cheap part is read BEFORE the kick returns control to the poll, never after the scan.
        started = _kick_background_refresh(key, compute)
        if started is None:
            started = _recount_started(key)  # a kick that reports nothing (a stand-in): read what is in flight
        if started is None:
            # Defence in depth: every holder of the build lock records its start under ``_LOCK`` (the kick and
            # ``_hold_with_start``), so a real kick always reports one. This keeps a stand-in kick, or a holder added later
            # without a start, from answering "computing" with no start time: if nothing is in flight, the compute has
            # ENDED, and its value is the answer if it stored one.
            with _LOCK:
                entry = _CACHE.get(key)
                done = dict(entry) if (entry is not None and _same_bind(session, entry.get("bind"))) else None
            if done is not None:
                later = change_probe()
                return _decorate(done, ttl_s=ttl_s, cached=True, now=time.time(),
                                 verified=later is not None and later == done["probe"])
            # It ended without storing (it failed, or its payload was not to be kept): start one again, so this answer is
            # "computing" with a real start, as on any other cold poll.
            started = _kick_background_refresh(key, compute)
        out = _decorate(
            {"payload": cold_payload(session), "built_at": time.time()},
            ttl_s=ttl_s, cached=False, now=time.time(), verified=False, recount_started=started,
        )
        out["pending"] = True
        out["pending_since"] = None if started is None else _iso(started)
        return out

    # Cold (or a bind we may not answer for): compute ONCE, under the per-key
    # build lock, and let concurrent cold callers reuse that one result.
    lock = _build_lock(key)
    _hold_with_start(key, lock)
    try:
        with _LOCK:
            entry = _CACHE.get(key)
            servable = entry is not None and _same_bind(session, entry.get("bind"))
            snapshot = dict(entry) if (servable and entry is not None) else None
        if snapshot is not None:
            later = change_probe()
            # This thread holds the build lock, so no other compute of the key is running: the start beside the lock is
            # this call's own, which is a read of the cache, not a recount.
            return _decorate(snapshot, ttl_s=ttl_s, cached=True, now=time.time(),
                             verified=later is not None and later == snapshot["probe"],
                             recount_started=None)
        generation = _generation(key)  # BEFORE the compute reads anything
        fresh = compute(session)
        _store(key, fresh, _bind_of(session), probe, generation)
        built = {"payload": fresh, "built_at": time.time()}
        later = change_probe()
        return _decorate(built, ttl_s=ttl_s, cached=False, now=time.time(),
                         verified=probe is not None and later == probe)
    finally:
        with _LOCK:
            _RECOUNT_STARTED.pop(key, None)
            lock.release()
            _BUILD_RELEASED.notify_all()


def _hold_with_start(key: str, lock: threading.Lock) -> None:
    """Take ``key``'s build lock for the inline path, recording its start beside it as the background kick does.

    The lock is only ever TAKEN under ``_LOCK`` (without waiting), so a held build lock always has a start beside it,
    whichever path holds it: a cold poll that finds it taken reads a real "running since". The wait is on
    ``_BUILD_RELEASED``, which gives ``_LOCK`` up while waiting and is signalled under it at every release, never on the
    build lock itself: a waiter that took the build lock to learn it was free would hold it, for that instant, with no
    start beside it.
    """
    with _LOCK:
        while not lock.acquire(blocking=False):
            _BUILD_RELEASED.wait(timeout=1.0)  # a release that skipped the notify costs a second, never a stuck request
        _RECOUNT_STARTED[key] = time.time()


def invalidate(key: str | None = None) -> None:
    """Drop one entry, or every entry when ``key`` is None.

    The explicit belt for the writes the ``grants`` probe cannot see -- a corpus
    SWAP (restore) replaces the file wholesale through raw connections that never
    touch the gate, so the counts it serves must be dropped by name rather than
    left to a probe that is blind to exactly that path.
    """
    with _LOCK:
        if key is None:
            _CACHE.clear()
            _GEN_ALL[0] += 1
        else:
            _CACHE.pop(key, None)
            _GEN_KEYS[key] = _GEN_KEYS.get(key, 0) + 1
    # State a caller keeps BESIDE the cache (a carried scan) is about the same corpus the entry was, so it goes with it.
    for hook in tuple(_INVALIDATE_HOOKS):
        try:
            hook()
        except Exception as exc:  # noqa: BLE001 - one caller's reset must not stop the swap that is invalidating
            log_failure(_LOG, "served-cache invalidate hook failed", exc, level=logging.WARNING)


#: Callables run by :func:`invalidate`: a module that carries a result outside ``_CACHE`` registers its reset here.
_INVALIDATE_HOOKS: list = []


def on_invalidate(hook) -> None:
    """Register ``hook`` (no arguments) to run whenever :func:`invalidate` runs. Idempotent."""
    if hook not in _INVALIDATE_HOOKS:
        _INVALIDATE_HOOKS.append(hook)


def status() -> dict:
    """Honest state of the cache, for diagnostics and tests. No score."""
    now = time.time()
    with _LOCK:
        return {
            "probe": change_probe(),
            "entries": {
                k: {
                    "as_of": _iso(v["built_at"]),
                    "age_s": max(0, int(now - v["built_at"])),
                    "checked_age_s": max(0, int(now - v["checked_at"])),
                    "has_bind": v.get("bind") is not None,
                }
                for k, v in _CACHE.items()
            },
        }
