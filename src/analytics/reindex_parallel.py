"""
Parallel precomputation of the pure, DB-free half of ``index_article`` (keyword
extraction + sentiment scoring) for a batch of articles.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY: after a backup restore-merge, every newly-merged article is re-indexed
against the current extraction engine (P0-4). That loop calls ``index_article``
article-by-article, and its two most CPU-expensive steps -- ``extractor.extract``
(tokenize + stopword filter + entity/acronym detection over the whole article
body) and ``score_article`` (VADER) -- are PURE functions of the article's own
text: they need no database access at all. Yet the loop runs on a single Python
thread, so a large re-index pins exactly one CPU core while the rest of the
machine sits idle (field report: a 6-core restore showed one core at 100%, the
other five idle, disk writes trickling to a crawl every 30+ seconds -- the
interval between one article's commit and the next, spent entirely inside that
single-threaded extraction).

This module offloads JUST those two pure steps to a bounded process pool, so N
articles' text extraction runs across N cores concurrently while the caller's
single DB session/writer still applies the results serially, exactly as before
-- the single-writer SQLite design is untouched; only the CPU-bound, DB-free
precomputation is parallelised.

WHEN/WHERE/WHO IS PART OF THAT PRECOMPUTE (2026-07-30). This module used to say
WWW "is more tightly DB-coupled ... and is not the dominant per-article cost",
and left it running inline. That claim was asserted, never measured, and it is
FALSE. Measured on date/place-SPARSE generic prose, so it is not an artifact of
date-dense synthetic text:

    body size   extract_dates   extract_locations   serial total   ceiling
       10 KB         57.9 ms            22.5 ms         80.5 ms   12.4 art/s
       25 KB        143.9 ms            47.6 ms        191.5 ms    5.2 art/s
       40 KB        226.1 ms            71.7 ms        297.8 ms    3.4 art/s
       50 KB        278.7 ms            94.2 ms        373.0 ms    2.7 art/s

against ~36 ms for the pooled half at the same size. At this project's own
stated ~35 KB article (the SQLCipher codec-trap lesson), the SERIAL half was
roughly TEN TIMES the parallel one -- so the pool was carefully parallelising
the cheap part while the expensive part pinned one core. A field import
measured ~2 articles/sec, which is exactly the ceiling that table predicts and
which no amount of extra workers could have moved.

The EXTRACTION half of when/where/who is as pure as the other two -- a function
of the article's own text -- so it now rides the same pool. Only the STORE half
(savepoints, live-session error handling, the mention-row diff write) stays in
the main process, where it belongs and where its cost is small.

SAFE BY CONSTRUCTION:
  * a worker process is handed only plain data (article id + text/title/
    language) and returns plain data (terms + sentiment) -- no ORM object, no
    session, ever crosses a process boundary.
  * each worker reconstructs the extractor ONCE (at pool startup) via the same
    ``get_extractor(name, gazetteer=...)`` factory every other caller uses --
    so parallel dispatch is attempted only for the two REGISTERED extractor
    kinds (``baseline``/``spacy``). An unrecognised/custom extractor (e.g. a
    test double) always takes the serial path below, where the CALLER's own
    object runs directly -- never silently reconstructed as something else.
  * a single article's extraction failure is isolated inside the worker and
    reported back as an error marker -- it never drops or corrupts the rest of
    the batch's parallel work.
  * ANY failure to build/use the pool (process spawn restricted in this
    environment, a pickling hiccup, a broken worker, ...) degrades to the
    exact serial computation over the WHOLE batch -- a parallelism problem
    must never cost a re-index its result, only its speed.
  * ...INCLUDING a pool that does not fail but simply never answers. An
    exception handler cannot catch a deadlock, so the pool also runs under a
    wall-clock timeout and is torn down WITHOUT joining its workers; see
    ``_pool_context`` and ``_abandon_pool``.
  * a small batch skips the pool entirely (process-spawn overhead would cost
    more than it saves) -- see ``_MIN_PARALLEL_BATCH``.
"""

from __future__ import annotations

import contextlib
import logging
import multiprocessing as _mp
import os
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from multiprocessing.connection import wait as _wait_ready
from typing import Any

from src.analytics.extract import ExtractedTerm
from src.monitoring.parent_watch import end_even_when_busy, end_with_parent
from src.monitoring.secret_scrub import log_failure, record_text

_LOG = logging.getLogger(__name__)

# Below this batch size, process-spawn + IPC overhead is not worth it -- just
# compute inline (the byte-identical serial path is also the fallback).
_MIN_PARALLEL_BATCH = 16
# How long ONE precompute window may sit in the pool before we abandon it and
# redo that window serially. Deliberately generous -- this is a backstop against
# a wedged pool, NOT a performance budget, and a false trip costs real parallel
# work. ``OO_REINDEX_POOL_TIMEOUT_S`` overrides; 0 disables the timeout.
_POOL_TIMEOUT_S = 900.0
# Starting ONE worker that returns True: short, because this is a liveness
# question and not a workload. Generous enough for a cold interpreter start.
_PROBE_TIMEOUT_S = 60.0
# One article of SERIAL precompute above this is reported, by id and size. Well
# above any legitimate article: the module's own measurements put a 50 KB body at
# 373 ms, so ~160x the worst measured case. High enough that a healthy import is
# silent, low enough that a multi-hour stall is named within the first minute.
_SLOW_ARTICLE_WARN_S = 60.0
# How often the watchdog looks. Only cost is a sleeping thread per window.
_WATCHDOG_TICK_S = 15.0
# One POOL window in flight above this is reported, with how many of its results
# have arrived. A window is 500 articles and the field's own healthy rate put that
# at roughly two minutes, so this is comfortably above normal while still naming a
# stall long before the 900 s pool timeout would end it.
_SLOW_WINDOW_WARN_S = 300.0
# Which start method actually works here, resolved once -- see _pool_context.
_POOL_CTX_LOCK = threading.Lock()
_POOL_CTX_RESOLVED = False
_POOL_CTX: Any = None
# Every pool this process currently has workers for. See terminate_live_pools.
_LIVE_POOLS_LOCK = threading.Lock()
_LIVE_POOLS: set[ProcessPoolExecutor] = set()
# A hard cap independent of core count: on a huge box, dozens of worker
# processes buy little beyond a handful (the DB-writing main process stays the
# other half of the pipeline) and cost more idle memory per worker.
_MAX_WORKERS_CAP = 8
# A separate, higher cap for the exclusive "own the machine" path
# (all_cores_worker_count, below): deliberately allows meaningfully MORE than
# _MAX_WORKERS_CAP on a big multi-core box (that IS the point of the exclusive
# mode), while still bounding the worst case -- a data-loss-lens skeptic
# finding (2026-07-24, MEDIUM): the first cut had NO ceiling at all, so a
# 64+-core machine would spawn a same-sized ProcessPoolExecutor, once per
# _PRECOMPUTE_WINDOW articles, stacking with the concurrently-enlarged SQLite
# merge-connection cache (import_cache_mb) -- a real resource-exhaustion
# exposure even though it occurs strictly post-swap (the already-committed
# corpus can't be corrupted by it; worst case is a temporarily un-reindexed
# batch, an already-designed-for, recoverable outcome).
_MAX_EXCLUSIVE_WORKERS_CAP = 32
# Extractor kinds the worker can safely rebuild BY NAME (mirrors get_extractor's
# own registry). Anything else takes the serial path so the caller's own
# (possibly custom/test) extractor object is used directly, never guessed at.
_RECONSTRUCTIBLE_EXTRACTORS = ("baseline", "spacy")

#: One task. The first five elements are ``(article_id, content, title, language,
#: sentiment_language)``; a SIXTH, optional element carries the when/where/who
#: context ``(country, anchor_iso_date, today_iso_date)`` and opts that article
#: into pooled WWW extraction. Deliberately optional rather than a widened
#: tuple: every existing caller and its exact-equality assertions keep working
#: unchanged, and a caller that cannot supply the context (or does not want WWW
#: precomputed) simply omits it and gets the previous behaviour exactly.
Task = tuple  # (int, str, str, str, str | None[, WwwContext | None])

#: ``(country, anchor_iso, today_iso)`` -- plain data, never an ORM object.
WwwContext = tuple


@dataclass
class ArticleDerivatives:
    """The DB-free half of one article's ``index_article`` result."""

    article_id: int
    terms: list[ExtractedTerm]
    sentiment_score: float | None
    sentiment_label: str | None
    error: str | None = None  # set only when THIS article's compute failed
    #: The when/where/who EXTRACTION result, when the task asked for it. ``None``
    #: means "not precomputed" -- which the caller must treat as "extract it
    #: inline", NOT as "this article has none". The two are different facts and
    #: conflating them would silently drop every date and place on any path that
    #: does not use the pool.
    www: dict | None = None


def worker_count(requested: int | None = None) -> int:
    """How many worker processes to use. <= 1 means "don't parallelise" (the
    caller then always takes the serial path).

    ``OO_REINDEX_WORKERS`` overrides the default when set (``0`` disables
    parallel precompute entirely -- useful in a constrained/sandboxed
    environment or for debugging); otherwise the default leaves ONE core for
    the writer process, which is doing DB work concurrently with the pool.

    When set, the env var outranks an explicit ``requested`` as well. It is the
    operator's escape hatch for a box in trouble, and a hatch that an internal
    default silently outranks is not a hatch: the import's exclusive path passes
    ``all_cores_worker_count()`` explicitly, so the documented ``=0`` used to
    have no effect on precisely the run most likely to need it (found while
    root-causing a field import wedged for over an hour, 2026-07-30).
    """
    raw = os.getenv("OO_REINDEX_WORKERS", "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    if requested is not None:
        return max(0, requested)
    cpu = os.cpu_count() or 1
    return max(0, min(_MAX_WORKERS_CAP, cpu - 1))


def all_cores_worker_count() -> int:
    """Most of the machine's CPU cores -- an explicit override of
    :func:`worker_count`'s conservative default (field-feedback Session A §4,
    "import owns the machine": re-index workers scale with core count). Used
    ONLY when a restore is genuinely running exclusively (background
    collection confirmed paused for its duration, i.e. the caller only reaches
    this when its own ``was_paused`` is True), so there is no writer process
    competing for the other cores. Every per-worker task is CPU-bound
    pure-Python extraction with no DB/ORM access (see the module docstring),
    so handing it many cores is safe from a CORRECTNESS standpoint -- but
    still bounded at :data:`_MAX_EXCLUSIVE_WORKERS_CAP` (never literally
    unbounded) so a huge box can't spawn an equally huge process pool, once
    per precompute window, stacked on top of the concurrently-enlarged SQLite
    cache -- a resource-EXHAUSTION concern, not a correctness one.

    THE WRITER IS ALSO A COMPETITOR (rows 413 and 416, measured 2026-11-24). "No writer process competing" holds for
    the collector, not for the drain's own writer: the parent applies every article serially while the pool computes
    the next window, so on 4 cores W=4 drained no faster than W=3 (43.5 vs 43.8 articles/s), and on 2 cores W=3 fell
    back to the serial rate (27.8 vs 27.0). So above two cores one core is left to the writer. At two cores it is
    NOT: one worker means the serial path, which measured 27.0 against 33.9 for two workers, so two cores keep two
    workers. That is ``max(2, cores - 1)`` from two cores up, and one on a one-core machine."""
    cpu = os.cpu_count() or 1
    return max(1, min(_MAX_EXCLUSIVE_WORKERS_CAP, cpu if cpu <= 2 else cpu - 1))


def _pool_timeout_s() -> float | None:
    """Wall-clock budget for one precompute window, or ``None`` for no limit."""
    raw = os.getenv("OO_REINDEX_POOL_TIMEOUT_S", "").strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            return _POOL_TIMEOUT_S
        return parsed if parsed > 0 else None
    return _POOL_TIMEOUT_S


#: What the forkserver imports at its start (``src/monitoring/core_guard_preload.py``): it holds that process, and so every worker
#: forked from it, to the core guard. The server swallows an ``ImportError``, so a test imports this name.
_FORKSERVER_PRELOAD = "src.monitoring.core_guard_preload"


def _noop_probe() -> bool:
    """Module-level (so it pickles) no-op used to prove a start method works."""
    return True


def _probe_context(method: str) -> Any:
    """Return the context for ``method`` only if a worker actually STARTS.

    Availability is not usability. ``forkserver`` and ``spawn`` both re-import
    ``__main__`` in the worker, so either can be unusable for reasons that have
    nothing to do with this module -- an entry point that is not importable, a
    launcher without an ``if __name__ == "__main__"`` guard. Asking
    ``get_context`` merely asks whether the platform HAS the method; only
    running something proves the pool can serve a window.
    """
    try:
        ctx = _mp.get_context(method)
    except (ValueError, RuntimeError):  # not supported on this platform
        return None
    if method == "forkserver":
        # Before the server starts: its import of this module is where the guard is engaged (see ``_FORKSERVER_PRELOAD``).
        with contextlib.suppress(AttributeError, ValueError, RuntimeError):
            ctx.set_forkserver_preload([_FORKSERVER_PRELOAD])
    probe: ProcessPoolExecutor | None = None
    try:
        # The probe's worker watches the app too: a server killed during the probe would leave it, and so the forkserver, behind.
        probe = ProcessPoolExecutor(max_workers=1, mp_context=ctx, initializer=end_with_parent)
        _register_pool(probe)
        if probe.submit(_noop_probe).result(timeout=_PROBE_TIMEOUT_S) is True:
            _unregister_pool(probe)
            probe.shutdown(wait=True)
            probe = None
            return ctx
    except Exception as exc:  # noqa: BLE001 - an unusable method is a fact to record, not an error
        log_failure(_LOG, f"start method {method!r} is unusable here", exc, level=logging.DEBUG)
    finally:
        if probe is not None:
            _abandon_pool(probe)
    return None


def _first_usable_context() -> Any:
    """The first fork-safe start method that probes usable, or ``None``.

    The loop is a function of its own, called from inside ``_pool_context``'s ``with _POOL_CTX_LOCK:``: CPython 3.13 leaves a loop's back-edge
    outside the exception table of the ``with`` around it, so an interrupt delivered there would leave the lock owned (R163; the CLI entry
    ``release_run_fresh_restore`` reaches it). A function with no handler has nothing to skip."""
    for method in ("forkserver", "spawn"):
        ctx = _probe_context(method)
        if ctx is not None:
            return ctx
    return None


def _pool_context() -> Any:
    """A multiprocessing context that is SAFE to start workers from here.

    ``fork`` -- CPython's historical POSIX default -- copies the parent's memory
    but only the CALLING thread. Any mutex some other thread happened to hold at
    that instant (the allocator's arena lock, a logging handler lock) is
    inherited already-locked, with no owner left alive to ever release it, so the
    child deadlocks the first time it allocates or logs. This module is called
    from the API/scheduler process, which is emphatically multithreaded, and
    ``_worker_init`` allocates immediately -- it builds an extractor.

    That is not a theoretical hazard: it wedged a field import for over an hour
    at a window boundary, parent blocked in ``pool.map``, no exception to catch.
    Memory pressure makes it far likelier, by widening the window in which a
    lock is held, which is how a latent race became reproducible.

    ``forkserver`` fixes it at the root. Its server process is started via exec
    -- a fresh interpreter that inherits no locks -- and is single-threaded, so
    every worker forks from THAT rather than from us. Workers stay cheap to
    create, which matters because a pool is built once per precompute window.
    ``spawn`` is the fallback where forkserver is unavailable (Windows); it is
    equally safe, only slower to start.

    Resolved ONCE per process (a probe costs a process start) and cached. If
    neither is usable we return ``None`` -- the platform default, i.e. the
    unsafe ``fork`` we are trying to avoid. That is deliberate rather than
    refusing to parallelise at all: the pool timeout still converts the
    worst case from "hangs forever" into "one slow window, then serial", and
    a loud warning says which tradeoff is in force.
    """
    global _POOL_CTX, _POOL_CTX_RESOLVED
    with _POOL_CTX_LOCK:
        if _POOL_CTX_RESOLVED:
            return _POOL_CTX
        _POOL_CTX = _first_usable_context()
        if _POOL_CTX is None:
            _LOG.warning(
                "no fork-safe start method is usable here; falling back to the platform "
                "default. On POSIX that is fork, which can deadlock when called from a "
                "threaded process -- the pool timeout is the only backstop."
            )
        _POOL_CTX_RESOLVED = True
        return _POOL_CTX


def _register_pool(pool: ProcessPoolExecutor) -> None:
    with _LIVE_POOLS_LOCK:
        _LIVE_POOLS.add(pool)
    try:
        _refuse_after_a_wipe()  # after the registering, so a wipe that comes in between finds it; a pool starts its workers with its first task
    except PoolUnavailable:
        _unregister_pool(pool)
        raise


def _refuse_after_a_wipe() -> None:
    """Row 1337: no worker starts once an emergency wipe was accepted."""
    from src.safety.children import WIPED, may_start

    if not may_start():
        raise PoolUnavailable(WIPED)


def _unregister_pool(pool: ProcessPoolExecutor) -> None:
    with _LIVE_POOLS_LOCK:
        _LIVE_POOLS.discard(pool)


#: How long the workers of a pool that is being ended are waited for, all together, before they are killed outright.
_END_WORKERS_S = 2.0


def _stop_processes(workers: list) -> int:
    """Terminate these processes, wait :data:`_END_WORKERS_S` at most for all of them, then kill what is left. Returns how many ran."""
    ended = 0
    for worker in workers:
        try:
            if worker.is_alive():
                worker.terminate()
                ended += 1
        except Exception as exc:  # noqa: BLE001 - best effort, per pool worker
            log_failure(_LOG, "could not terminate a pool worker", exc, level=logging.DEBUG)
    deadline = time.monotonic() + _END_WORKERS_S
    for worker in workers:
        # The sentinel is waited on, never ``join``: the manager thread reaps these processes, and only one of us may.
        # A worker forked from this process (the last-resort start method) inherits a handler for SIGTERM, hence the kill.
        with contextlib.suppress(Exception):
            if not _wait_ready([worker.sentinel], timeout=max(0.0, deadline - time.monotonic())):
                worker.kill()
    return ended


def _end_workers(pool: ProcessPoolExecutor) -> int:
    """End ``pool``'s worker processes and shut it down without joining it. Returns how many were running. Never raises.

    Private attributes by necessity: there is no public API for "stop waiting and kill", and leaving a deadlocked worker alive would
    keep its share of the memory that most likely caused the deadlock in the first place.

    THE ORDER. Both attributes are read BEFORE ``shutdown``, which sets them to None: a worker list looked up after it is always empty
    and a wedged worker keeps its memory for as long as the app runs (row 1329). The workers are ended before it too: once one of them
    has died, the pool's manager thread holds the lock ``shutdown`` needs while it joins the others, so with a worker that outlives
    SIGTERM the call would never return. Then once more, for a worker another thread's ``submit`` was starting at that moment.

    THE RESULT PIPE. A worker ended while it writes a result leaves half of one in the pipe, and the manager thread, already reading
    it, waits for the rest: this process holds a write end too, so no end-of-file comes, and ``concurrent.futures`` joins that thread
    at the interpreter's exit. So once the workers are gone our own write end, which nothing here writes to, is closed.

    ON WINDOWS THAT IS NOT ALWAYS ENOUGH (row 1651). There a worker is given the pipe as a copy of the handle made in THIS process, which it takes
    over when it starts; one ended before that leaves its copy here, open and unknown to anyone, so still no end-of-file comes. And a result goes with
    the worker that was writing it, so the manager thread, told that there is one, can start to read an empty pipe. That read is cancelled
    (:func:`_until_it_ends`)."""
    processes = getattr(pool, "_processes", None) or {}
    results = getattr(pool, "_result_queue", None)
    manager = getattr(pool, "_executor_manager_thread", None)
    first = list(processes.values())
    ended = _stop_processes(first)
    try:
        pool.shutdown(wait=False, cancel_futures=True)
    except Exception as exc:  # noqa: BLE001 - teardown must never mask the original failure
        log_failure(_LOG, "pool shutdown raised while ending its workers", exc, level=logging.DEBUG)
    ended += _stop_processes([w for w in list(processes.values()) if w not in first])
    if results is not None:
        # Under a lock: two threads ending one pool (a Stop and the power button) must not close one descriptor number twice.
        with contextlib.suppress(Exception), _LIVE_POOLS_LOCK:
            results._writer.close()
        if os.name == "nt" and manager is not None:
            try:
                if not _until_it_ends(manager, _cancel_reads(results._reader)):
                    _LOG.warning("a given-up worker pool's thread still waits: the app's process may not end when the app is closed")
            except Exception as exc:  # noqa: BLE001 - teardown must never mask the original failure
                log_failure(_LOG, "a given-up worker pool's read could not be cancelled", exc, level=logging.WARNING)
    return ended


def _until_it_ends(manager: threading.Thread, cancel: Callable[[], object]) -> bool:
    """Call ``cancel`` until ``manager`` ends, :data:`_END_WORKERS_S` at most: a cancel that comes just before the read is started cancels nothing. Returns
    whether it ended."""
    deadline = time.monotonic() + _END_WORKERS_S
    while manager.is_alive() and time.monotonic() < deadline:
        cancel()
        manager.join(0.02)
    return not manager.is_alive()


def _cancel_reads(reader: Any) -> Callable[[], object]:
    """Windows only: what cancels every read of this process that waits on ``reader``, from any thread. The reading side gets an error, and the pool's
    manager thread takes that for a broken pool and ends."""
    import ctypes
    from ctypes import wintypes

    cancel = ctypes.WinDLL("kernel32", use_last_error=True).CancelIoEx  # type: ignore[attr-defined]  # Windows only
    cancel.argtypes, cancel.restype = [wintypes.HANDLE, wintypes.LPVOID], wintypes.BOOL
    return lambda: cancel(reader.fileno(), None)


def terminate_live_pools() -> int:
    """Kill every worker process this module currently owns. Returns how many died.

    WHY THIS IS NOT ALREADY COVERED. ``_abandon_pool`` terminates workers, but only
    from inside this module's own except/finally paths -- i.e. only when the PARENT
    notices something and unwinds. The app's shutdown does none of that: the power
    button sends SIGTERM to ITSELF (``safety.shutdown``), and the lifespan shutdown
    that signal runs stops the background jobs, writes the log back and disposes the
    engine (R689). Pool workers are separate OS processes, not threads, so nothing in
    that path reaps them. A worker
    still running when the parent dies is reparented to init and keeps burning CPU
    with no UI left to stop it.

    Field-reported 2026-08-03, and the mechanism is worth stating exactly because it
    is the one where the leak is guaranteed rather than possible: the operator killed
    an import whose pool workers were measurably BUSY -- four live children at 0.57
    cores in the run journal -- so the parent never reached an except path, never
    called ``_abandon_pool``, and the children outlived the app. The operator had to
    restart the environment to clear them.

    Best-effort and never raises: shutdown must not be blocked by a stuck worker,
    which is the same reasoning ``_abandon_pool`` already applies one level down.
    """
    with _LIVE_POOLS_LOCK:
        pools = list(_LIVE_POOLS)
        _LIVE_POOLS.clear()
    killed = 0
    for pool in pools:
        killed += _end_workers(pool)
    if killed:
        _LOG.warning("shutdown: terminated %d live precompute worker(s)", killed)
    return killed


def stop_forkserver() -> bool:
    """Row 1067 (audit D5-7): stop the forkserver this process started for its pools, if any. Returns whether one was stopped.

    The forkserver is a separate process the first pool starts (``_pool_context``) and keeps for the life of the app: every worker
    is forked from it. It ends on its own when this process exits, but a server whose shutdown was asked for by SIGTERM had left it,
    and three workers of about 290 MB each, running behind it. Called at the app's shutdown after :func:`terminate_live_pools`. Uses
    the standard library's own stop (``ForkServer._stop``, private, the one way to stop it); best-effort and never raises."""
    try:
        from multiprocessing import forkserver as _fs

        server = getattr(_fs, "_forkserver", None)
        if server is None or getattr(server, "_forkserver_pid", None) is None:
            return False
        stop = getattr(server, "_stop", None)
        if stop is None:
            return False
        # ``_stop`` takes the server's lock and waits for the process with no time limit: on a thread of its own, waited for 5 s at
        # most, so a forkserver that does not exit (or a lock held elsewhere) never holds up the shutdown (security read A of #2695).
        t = threading.Thread(target=stop, name="oo-forkserver-stop", daemon=True)
        t.start()
        t.join(5.0)
        return not t.is_alive()
    except Exception as exc:  # noqa: BLE001 - shutdown must never be blocked by this
        log_failure(_LOG, "could not stop the forkserver at shutdown", exc, level=logging.DEBUG)
        return False


def _abandon_pool(pool: ProcessPoolExecutor) -> None:
    """Tear a pool down WITHOUT waiting for its workers.

    ``with ProcessPoolExecutor(...)`` exits via ``shutdown(wait=True)``, which
    joins every worker -- so on the single failure this code most needs to
    survive, a wedged worker, the cleanup hangs exactly as hard as the thing it
    is cleaning up after. Hence: never join, and forcibly terminate whatever is
    still alive. A leaked worker is strictly better than a hung import.
    """
    _unregister_pool(pool)
    _end_workers(pool)


#: How many articles one kept pool computes before it is replaced by a fresh one (row 416). See :class:`DrainPool`.
_RECYCLE_AFTER_ARTICLES = 50_000


def _recycle_after_articles() -> int | None:
    """``OO_REINDEX_POOL_RECYCLE_ARTICLES`` overrides; ``0`` means never recycle (one pool for the whole drain)."""
    raw = os.getenv("OO_REINDEX_POOL_RECYCLE_ARTICLES", "").strip()
    if raw:
        try:
            parsed = int(raw)
        except ValueError:
            return _RECYCLE_AFTER_ARTICLES
        return parsed if parsed > 0 else None
    return _RECYCLE_AFTER_ARTICLES


class DrainPool:
    """ONE worker pool kept across the windows of a drain (row 416), instead of one pool per window.

    WHY. :func:`precompute_batch` used to build a pool for every window and shut it down after. A worker starts with no
    dictionaries, so the first article it sees in each language loads that language's stoplists, lemmatiser
    dictionaries, place tables and date patterns: measured at about 4.4 s of CPU per worker for one article in each of
    the twelve languages, against 0.21 s for the same twelve once warm. A mixed-language import meets most languages in
    every window, so every window paid that again, in every worker -- about 4,000 times over a 2M-article drain. Keeping
    the pool measured +29% drain throughput on 2 cores and +24% on 4 on a three-window run, with identical output; the
    gain grows with drain length.

    WHAT DOES NOT CHANGE. Every task is computed by the same ``_worker_compute`` in a worker built by the same
    ``_worker_init``; windows are still applied strictly in order by the caller. Only process lifetime changes.

    BOUNDED MEMORY. A worker's caches grow with the vocabulary it has seen, so the pool is replaced by a fresh one once
    it has computed :data:`_RECYCLE_AFTER_ARTICLES` articles (``OO_REINDEX_POOL_RECYCLE_ARTICLES``), between windows,
    when nothing is in flight. One warm-up per that many articles instead of one per window.

    FAILURE. A pool that breaks or times out is killed (:func:`_abandon_pool`) and forgotten; the window that saw it is
    computed serially exactly as before (the ruled fallback), and the next window gets a fresh pool. Never a hang, and
    nothing the caller already committed is touched.

    OWNERSHIP. The caller closes it in a ``finally`` (:meth:`close`); while open, its pool is registered in
    ``_LIVE_POOLS`` like any other, so :func:`terminate_live_pools` still reaches its workers at app shutdown. At most
    one window uses it at a time (the re-index has at most one window in flight); the lock makes the bookkeeping safe
    whichever thread that window runs on.
    """

    def __init__(self, *, recycle_after: int | None = None) -> None:
        self._lock = threading.Lock()
        self._pool: ProcessPoolExecutor | None = None
        self._key: tuple | None = None
        self._articles = 0
        self._n = 0
        self._closed = False
        self._recycle_after = recycle_after if recycle_after is not None else _recycle_after_articles()
        #: Pools started, how many of those replaced a pool that had reached the recycle count, and how many broke.
        #: Measurements, not control: a run whose ``started`` is close to its window count did not keep its pool.
        self.started = 0
        self.recycled = 0
        self.broken = 0
        self.shrunk = 0

    def acquire(self, *, n_workers: int, extractor_name: str, gazetteer: dict[str, str] | None) -> ProcessPoolExecutor:
        """The pool to compute the next window in: the kept one when it fits and is not due for recycling, else a new one."""
        key = (extractor_name, repr(sorted(gazetteer.items())) if gazetteer else None)
        with self._lock:
            if self._closed:
                # The drain ended (a stop, an exception in the apply) while a window computed ahead was still on its way
                # here: starting a pool now would leave one nobody closes (security read of row 416, finding 1).
                raise PoolUnavailable("the drain this pool belonged to has ended")
            # A kept pool is reused while it is no LARGER than asked for. A smaller ask (memory got tighter, see
            # pool_workers) replaces it with a smaller pool; a larger one does not grow it -- that waits for the recycle,
            # so a reading that moves back and forth cannot restart the workers every window.
            if self._pool is not None and self._key == key and self._n <= n_workers:
                if self._recycle_after is None or self._articles < self._recycle_after:
                    return self._pool
                self.recycled += 1
            elif self._pool is not None and self._key == key:
                self.shrunk += 1
            if self._pool is not None:
                self._close_locked(abandon=False)
            _refuse_after_a_wipe()  # asked before the start method is tried out, which starts a worker too
            ctx = _pool_context()
            pool = ProcessPoolExecutor(
                max_workers=n_workers,
                initializer=_worker_init,
                initargs=(extractor_name, gazetteer),
                **({"mp_context": ctx} if ctx is not None else {}),
            )
            _register_pool(pool)
            self._pool, self._key, self._articles, self._n = pool, key, 0, n_workers
            self.started += 1
            return pool

    def held_mb(self) -> float:
        """Resident memory of the kept pool's live workers, in MiB (0 when there is none or it cannot be read).

        :func:`pool_workers` adds this back to the machine's available memory: those workers are what the drain would
        give up to start the next pool, so counting them as used would shrink the pool every window."""
        with self._lock:
            pool = self._pool
        if pool is None:
            return 0.0
        try:
            import psutil

            total = 0
            for proc in list((getattr(pool, "_processes", None) or {}).values()):
                with contextlib.suppress(Exception):
                    total += psutil.Process(proc.pid).memory_info().rss
            return total / (1024 * 1024)
        except Exception:  # noqa: BLE001 - unread is 0: the cap then errs small, the safe direction
            return 0.0

    def computed(self, pool: ProcessPoolExecutor, n_articles: int) -> None:
        """Count a window ``pool`` finished toward its recycle point."""
        with self._lock:
            if pool is self._pool:
                self._articles += n_articles

    def discard(self, pool: ProcessPoolExecutor) -> None:
        """Kill ``pool`` after it broke; when it is the kept one, the next :meth:`acquire` starts a fresh pool."""
        with self._lock:
            if pool is self._pool:
                self.broken += 1
                self._close_locked(abandon=True)
                return
        _abandon_pool(pool)

    def close(self, *, abandon: bool = False) -> None:
        """End the drain's pool. ``abandon`` kills the workers without waiting: for a drain that ended with a window
        still in flight, so a Stop is answered now rather than when that window ends. Final: a window still on its way
        to :meth:`acquire` after this gets ``PoolUnavailable`` rather than a new pool."""
        with self._lock:
            self._closed = True
            self._close_locked(abandon=abandon)

    def release(self) -> None:
        """Close the kept pool for now (memory ran short); unlike :meth:`close`, a later window may start a new one."""
        with self._lock:
            self._close_locked(abandon=False)

    def _close_locked(self, *, abandon: bool) -> None:
        pool = self._pool
        self._pool, self._key, self._articles, self._n = None, None, 0, 0
        if pool is None:
            return
        if abandon:
            _abandon_pool(pool)
            return
        _unregister_pool(pool)
        try:
            pool.shutdown(wait=True)
        except Exception as exc:  # noqa: BLE001 - a pool that will not close cleanly is killed instead
            log_failure(_LOG, "closing the kept precompute pool failed; terminating it", exc, level=logging.WARNING)
            _abandon_pool(pool)


# --------------------------------------------------------------------------- #
#  worker process: the extractor is reconstructed ONCE at pool startup and
#  reused for every task handed to that worker.
# --------------------------------------------------------------------------- #
_worker_extractor: Any = None  # process-local global, set by _worker_init


def _worker_init(extractor_name: str, gazetteer: dict[str, str] | None) -> None:
    global _worker_extractor
    # FIRST: a worker is exec'd (``forkserver``'s server, ``spawn``), the environment it inherits held the passphrase on a scripted
    # start before the take (``connect.py`` removes it at import), and where the hard core limit is 0 the non-dumpable flag the parent set does not survive that exec.
    from src.monitoring import core_guard

    core_guard.engage()
    # Then, before anything that takes time or memory: a worker whose server is killed ends too (row 1329).
    end_with_parent()
    from src.analytics.extract import get_extractor

    _worker_extractor = get_extractor(extractor_name, gazetteer=gazetteer)
    # Last, before the first task: a killed server now ends this worker inside one long expression too (Linux).
    end_even_when_busy()


def _extract_www(content: str, language: str | None, www_ctx) -> dict | None:
    """The PURE half of when/where/who: extraction only, no database.

    ``language`` is consumed by ``extract_dates`` ALONE -- ``extract_locations``
    and ``extract_entities`` never see it -- and it is load-bearing rather than a
    hint: the month/weekday tables are language-GATED, so a homograph resolves to
    a DIFFERENT month per language (measured: "12 listopadu 2024" is 2024-11-12
    under ``cs`` and 2024-10-12 under ``hr``) and a gated weekday resolves to
    nothing at all without its own language. An unknown language REFUSES rather
    than guessing, so passing the wrong one costs recall and never fabricates.

    Returns plain, picklable data (lists of dicts) or ``None`` when the caller
    did not ask for it. Runs in a worker process, so it must never touch an ORM
    object or a session -- it is handed only the article's own text plus the
    three scalars the extractors need (``country`` for place disambiguation,
    ``anchor`` for relative dates like "yesterday", ``today`` for the same).

    A failure here returns ``None`` rather than raising: ``None`` means "not
    precomputed", so the caller falls back to extracting inline exactly as it
    did before, and a broken WWW extraction can never cost the article its
    keywords.

    ...WHICH IS WHY THE FAILURE IS RECORDED, not just swallowed. This degrade is
    SILENT BY DESIGN -- correct results, quietly at the old speed -- so on its own
    it is a perfect hiding place for the very bug it exists to survive. (Proven
    immediately: the first cut imported ``extract_entities`` from the wrong module,
    every call returned None, every article fell back to inline extraction, and
    NOTHING failed -- the optimisation simply did not happen. A benchmark caught it;
    no test would have.) The ``__www_error__`` marker rides back with the result so
    the caller can count it and the import report can say so."""
    if not www_ctx:
        return None
    from datetime import date as _date

    country, anchor_iso, today_iso = (list(www_ctx) + [None, None, None])[:3]
    # The fifth slot, when present, is the text the STORE's own inline path would read (``article.content``), which differs from
    # the keyword text for an article kept compressed: the inline store reads the raw column there. Extracting from it keeps the
    # precomputed rows identical to the inline ones, which the engine pin and the derived carry both rely on.
    if len(www_ctx) > 4 and www_ctx[4] is not None:
        content = www_ctx[4]
    try:
        from src.timemap.dateextract import extract_dates
        from src.timemap.entextract import extract_entities
        from src.timemap.locextract import extract_locations

        return {
            "dates": extract_dates(
                content or "",
                today=_date.fromisoformat(today_iso) if today_iso else None,
                anchor=_date.fromisoformat(anchor_iso) if anchor_iso else None,
                language=language,
            ),
            "places": extract_locations(content or "", source_country=country),
            "entities": extract_entities(content or ""),
        }
    except Exception as exc:  # noqa: BLE001 - degrades to inline, never to "none found"
        log_failure(_LOG, "pooled when/where/who extraction failed", exc, level=logging.WARNING)
        return {"__www_error__": record_text(exc)}


def _worker_compute(
    article_id: int,
    content: str,
    title: str,
    language: str,
    sentiment_lang: str | None,
    www_ctx=None,
) -> tuple[int, list[ExtractedTerm], float | None, str | None, str | None, "dict | None"]:
    """Runs in a worker process. Never raises: one article's extraction error
    is returned as a marker (5th element) so the caller can isolate just that
    article, instead of losing the whole batch's parallel work."""
    from src.analytics.sentiment import score_article

    try:
        terms = _worker_extractor.extract(
            content or "", title=title or "", language=language or "en"
        )
        score, label = score_article(content, sentiment_lang)
        # R697: dates take the article's OWN language, the fourth slot of the context, never the
        # extractor's ``or "en"`` stoplist pick in ``language``. It was the one path that differed:
        # the inline store, the collector and the ingest precompute all hand ``extract_dates``
        # ``article.language``, so an untagged article got English month and numeric-order rules
        # only when the re-index ran in the pool. A context without the slot means unknown (None):
        # the extractor then uses only its language-neutral patterns rather than guessing.
        date_language = www_ctx[3] if www_ctx and len(www_ctx) > 3 else None
        return article_id, terms, score, label, None, _extract_www(content, date_language, www_ctx)
    except Exception as exc:  # noqa: BLE001 - isolate one bad article, never the batch
        return article_id, [], None, None, record_text(exc), None


# --------------------------------------------------------------------------- #
#  serial computation: the reference implementation AND the universal fallback
# --------------------------------------------------------------------------- #
def _compute_one(
    extractor,
    article_id: int,
    content: str,
    title: str,
    language: str,
    sentiment_lang: str | None,
    www_ctx=None,
) -> ArticleDerivatives:
    from src.analytics.sentiment import score_article

    try:
        terms = extractor.extract(content or "", title=title or "", language=language or "en")
        score, label = score_article(content, sentiment_lang)
        # ``www`` is left to the CALLER of this function: ``_serial`` adds it when the
        # task carries a context, ``compute_derivatives_with_www`` for the collector.
        # Keeping it out keeps this function the byte-identical reference for terms and
        # sentiment, and ``www=None`` still means "extract inline" downstream.
        return ArticleDerivatives(article_id, terms, score, label)
    except Exception as exc:  # noqa: BLE001 - one bad article's precompute must not abort the batch
        log_failure(_LOG, f"precompute failed for article {article_id}", exc, level=logging.WARNING)
        return ArticleDerivatives(article_id, [], None, None, error=record_text(exc))


def _serial(tasks: Sequence[Task], extractor) -> dict[int, ArticleDerivatives]:
    """The reference implementation AND the universal fallback.

    WATCHED, because it is the one unbounded stretch in the whole re-index. The
    pool path carries ``_POOL_TIMEOUT_S`` -- "the only thing standing between a
    deadlocked worker and an import that never finishes", as the fallback's own
    comment puts it -- and then hands the window to THIS function, which had no
    bound of any kind. Python cannot preempt a running C-level regex, so this
    does not add a timeout it could not honour; it adds a NAME.

    That is the missing half. Two field imports (2026-07-31 and 2026-08-01) each
    stopped advancing at an exact window boundary -- one for 9.8 h before
    recovering, one for 6 h until it was killed -- burning ~0.75 of a core with
    the WAL byte-frozen and the write gate free. All three facts say "in-process
    pure-CPU work", i.e. here; none of them says WHICH ARTICLE, so a 19 h import
    left nothing to reproduce from. A watchdog turns the next one into a row.
    """
    total = len(tasks)
    # ONE tuple, rebound as a whole: the watchdog reads a consistent snapshot
    # under the GIL. Two separate fields could be read torn -- a new article's id
    # against the previous one's start time -- which would invent a slow article.
    cur: list = [None]  # [(aid, t0, chars, i)] or [None] between articles
    stop = threading.Event()

    def _watch() -> None:
        while not stop.wait(_WATCHDOG_TICK_S):
            snap = cur[0]
            if snap is None:
                continue
            aid, t0, chars, i = snap
            held = time.monotonic() - t0
            if held >= _SLOW_ARTICLE_WARN_S:
                _LOG.warning(
                    "serial precompute still on article %s after %.0f s "
                    "(%d chars, %d/%d in this window)",
                    aid, held, chars, i, total,
                )

    # Daemon: a diagnostic must never be the reason a process refuses to exit.
    threading.Thread(target=_watch, name="oo-precompute-watchdog", daemon=True).start()
    # The loop is a function of its own, called from inside the ``try``: CPython 3.13 leaves a loop's
    # back-edge outside the exception table of the ``try`` around it, so an interrupt delivered there
    # would skip ``stop.set()`` (src/utils/interrupts.py, "THE LOOP FORM IS PART OF THE GUARANTEE").
    # A function with no handler has nothing to skip: the interrupt reaches the call below, which the
    # ``finally`` covers. R162/R163; tests/test_gates_survive_an_interrupt.py pins it.
    def _compute_all() -> dict[int, ArticleDerivatives]:
        out: dict[int, ArticleDerivatives] = {}
        for i, t in enumerate(tasks, 1):
            t0 = time.monotonic()
            cur[0] = (t[0], t0, len(t[1] or ""), i)
            d = _compute_one(extractor, t[0], t[1], t[2], t[3], t[4])
            www_ctx = t[5] if len(t) > 5 else None
            if www_ctx:  # an article whose keyword half failed is redone inline whole, so this result is then simply unused
                # When/where/who OUTSIDE the write window, as the pool does. This path runs
                # before ``index_article`` takes the gate, so the work leaves the gate rather
                # than moving at equal cost (C16's reasoning, now true here too: the live
                # re-index rate measured 2026-11-15 spent ~37% of each window extracting
                # inline under the gate). Dates take the article's own language, the fourth
                # slot (R697), exactly as ``_worker_compute``.
                date_language = www_ctx[3] if len(www_ctx) > 3 else None
                d.www = _extract_www(t[1], date_language, www_ctx)
            out[t[0]] = d
            cur[0] = None
            took = time.monotonic() - t0
            if took >= _SLOW_ARTICLE_WARN_S:
                # It finished, so this is the RECOVERED case (the 9.8 h run):
                # the article is now identified rather than merely survived.
                _LOG.warning(
                    "serial precompute of article %s took %.0f s (%d chars)",
                    t[0], took, len(t[1] or ""),
                )
        return out

    try:
        return _compute_all()
    finally:
        stop.set()


def compute_derivatives_with_www(
    extractor,
    key: int,
    content: str,
    *,
    title: str,
    extraction_language: str,
    sentiment_language: str | None,
    date_language: str | None,
    country: str | None,
    anchor_iso: str | None,
) -> ArticleDerivatives:
    """The WHOLE DB-free half of ``index_article`` for ONE article, computed
    SERIALLY in the calling thread -- terms, sentiment AND when/where/who.

    C16 (2026-07-24 throughput brief, S-D). :func:`_compute_one` deliberately
    leaves ``www`` unset, and its comment gives the reason: on the re-index path
    "serial means one core, which is the situation pooled WWW exists to escape;
    doing it here would move the same work from one place to another at identical
    cost". That reasoning is exact for the re-index and INVERTED for the
    collector, where the "other place" is INSIDE the single-writer gate: moving
    the work is the entire point, and the cost is identical only in CPU, not in
    how long every other writer is blocked. Measured on the real ingest path
    (8 articles x ~22 KiB): the gate window is 3.68-3.85 s of which 3.45-3.59 s
    (93.3-93.7%, three runs) is these pure steps, and only ~0.24 s is the write.

    Delegating to ``_compute_one`` rather than re-implementing it is deliberate:
    a second copy of "what index_article's pure half computes" would drift
    silently the next time that function changes.

    The three language arguments are SEPARATE on purpose, because
    ``index_article`` feeds three different values to the three consumers:
    ``extraction_language`` is the keyword extractor's stoplist pick (its ``or
    "en"`` is a documented working assumption), ``sentiment_language`` is the
    known/deduced language VADER is gated on, and ``date_language`` is what the
    caller's own inline path hands ``extract_dates`` (see :func:`_extract_www`).
    Collapsing them would change WHAT is computed, which this move must not.
    """
    d = _compute_one(extractor, key, content, title, extraction_language, sentiment_language)
    if d.error is None:
        # A per-article precompute failure already falls back to index_article's
        # own inline computation for that one article, so leaving www unset on
        # the error path is the correct (and only honest) thing to do.
        d.www = _extract_www(content, date_language, (country, anchor_iso, None))
    return d


#: Resident memory one worker reaches, MiB. MEASURED 2026-11-24 (row 416): a worker that has met all twelve UI languages
#: sits at about 686 MiB after its first window and 703 MiB after 28,800 articles carrying 1.15M never-seen words (a
#: 58-window drain on one kept pool); a per-window pool reaches the same figure within each window. Rounded up.
_WORKER_MEMORY_MB = 750
#: Memory left free beside the workers, MiB: the writer's own growth, the database page cache and the OS file cache the
#: import's reads and writes go through. A worker costs the drain its speed only; this room costs it the disk.
_MEMORY_RESERVE_MB = 1536


def pool_workers(workers: int | None = None, *, drain_pool: DrainPool | None = None) -> int:
    """How many worker processes to start now: :func:`worker_count`, bounded by the memory that is free for them.

    MEMORY-AWARE (row 416, the coordinator's condition). A worker holds about :data:`_WORKER_MEMORY_MB` for as long as it
    lives, and a kept pool lives for the whole drain; on a 2-core machine with 6-8 GB and a corpus larger than RAM, two
    workers too many would push the writer's file cache out, or the app into swap. So the count is also
    ``(available - reserve) / per-worker``, where available is the machine's or the cgroup's, whichever is smaller
    (:func:`src.config.cgroup_memory.effective_memory`), with the kept pool's own workers added back. It is read before
    every window, so pressure that appears mid-drain shrinks the pool at the next window, and below two workers the
    window is computed serially and the pool is closed.

    Unchanged when the memory cannot be read (an unmeasured machine is not a small one), and when ``OO_REINDEX_WORKERS``
    is set: the operator's explicit number is never second-guessed."""
    n = worker_count(workers)
    if n <= 1 or os.getenv("OO_REINDEX_WORKERS", "").strip():
        return n
    try:
        from src.config.cgroup_memory import effective_memory

        avail = effective_memory().get("available_mb")
    except Exception:  # noqa: BLE001 - unreadable memory leaves the core-based count
        avail = None
    if avail is None:
        return n
    held = drain_pool.held_mb() if drain_pool is not None else 0.0
    return max(0, min(n, int((avail + held - _MEMORY_RESERVE_MB) // _WORKER_MEMORY_MB)))


def uses_pool(n_tasks: int, *, extractor, workers: int | None = None, drain_pool: DrainPool | None = None) -> bool:
    """Whether :func:`precompute_batch` would hand ``n_tasks`` tasks to the process pool (before any fallback).

    The ONE answer to that question, so a caller that plans around it (the re-index pipelines the next window's precompute only
    when the work runs in other processes) cannot drift from the function that decides it."""
    return (
        n_tasks >= _MIN_PARALLEL_BATCH
        and getattr(extractor, "name", None) in _RECONSTRUCTIBLE_EXTRACTORS
        and pool_workers(workers, drain_pool=drain_pool) > 1
        and getattr(extractor, "name", None) in _RECONSTRUCTIBLE_EXTRACTORS
    )


class PoolUnavailable(RuntimeError):
    """Raised by :func:`precompute_batch` with ``serial_fallback=False`` instead of computing serially in this process.

    For a caller that runs the precompute BESIDE other work (the re-index's window computed ahead): a serial redo there would
    run in this process, in a helper thread, during an apply that holds the write gate. The caller computes it itself instead,
    when nothing else is running."""


def precompute_batch(
    tasks: Sequence[Task],
    *,
    extractor,
    workers: int | None = None,
    stats: dict | None = None,
    serial_fallback: bool = True,
    drain_pool: DrainPool | None = None,
) -> dict[int, ArticleDerivatives]:
    """Compute ``{article_id: ArticleDerivatives}`` for a batch of
    ``(article_id, content, title, language, sentiment_language)`` tuples.

    Runs in a bounded process pool when the batch is large enough and the
    extractor is a known, by-name-reconstructible kind; otherwise (or on ANY
    pool failure) computes serially in-process with the CALLER's own
    ``extractor`` object -- byte-identical to calling ``extractor.extract`` +
    ``score_article`` directly per article, just batched.

    ``stats`` (optional, an out-parameter the caller owns): accumulates WHICH
    PATH actually ran -- ``pool`` / ``serial`` (the deliberate small-batch or
    unknown-extractor short-circuit) / ``fallback`` (a pool that broke and
    degraded). Without this a wall-clock measurement of this function cannot
    distinguish genuine parallel CPU work from a SILENT degradation to one
    core, which is exactly the question a "why is my import slow?" report has
    to answer. An out-parameter rather than a changed return type, so every
    existing caller and its exact-equality assertions are untouched.

    ``drain_pool`` (row 416): a :class:`DrainPool` the caller keeps across windows. With it, the window runs in that
    pool and the pool is left running for the next window; without it, a pool is built and shut down for this window
    alone, as before.
    """
    if not tasks:
        return {}

    def _note(path: str, seconds: float) -> None:
        if stats is None:
            return
        stats["windows"] = stats.get("windows", 0) + 1
        stats["articles"] = stats.get("articles", 0) + len(tasks)
        stats["seconds"] = round(stats.get("seconds", 0.0) + seconds, 3)
        by = stats.setdefault("by_path", {})
        by[path] = by.get(path, 0) + 1

    n_workers = pool_workers(workers, drain_pool=drain_pool)
    if stats is not None and n_workers < worker_count(workers):
        stats["memory_capped_windows"] = stats.get("memory_capped_windows", 0) + 1
    if not (n_workers > 1 and len(tasks) >= _MIN_PARALLEL_BATCH and getattr(extractor, "name", None) in _RECONSTRUCTIBLE_EXTRACTORS):
        if drain_pool is not None:
            drain_pool.release()  # computed here: a kept pool would only hold memory the serial path may need
        if not serial_fallback:
            raise PoolUnavailable("this window would not run in the pool")
        _t0 = time.monotonic()
        out_serial = _serial(tasks, extractor)
        _note("serial", time.monotonic() - _t0)
        return out_serial

    # A str here: uses_pool() above only answers True for a name in _RECONSTRUCTIBLE_EXTRACTORS.
    extractor_name: str = str(getattr(extractor, "name", ""))
    gazetteer = getattr(extractor, "gazetteer", None)
    if drain_pool is None:
        # A pool for one window is never larger than the window. A kept pool keeps its size across windows: a short
        # last window leaves a worker idle rather than starting a second pool.
        n_workers = min(n_workers, len(tasks))
    chunksize = max(1, len(tasks) // (n_workers * 4))
    _t0 = time.monotonic()
    # Deliberately NOT `with`: that exits via shutdown(wait=True), which joins
    # the very worker that may be wedged. See _abandon_pool.
    pool: ProcessPoolExecutor | None = None
    try:
        out: dict[int, ArticleDerivatives] = {}
        if drain_pool is not None:
            pool = drain_pool.acquire(n_workers=n_workers, extractor_name=extractor_name, gazetteer=gazetteer)
        else:
            _refuse_after_a_wipe()
            ctx = _pool_context()
            pool = ProcessPoolExecutor(
                max_workers=n_workers,
                initializer=_worker_init,
                initargs=(extractor_name, gazetteer),
                **({"mp_context": ctx} if ctx is not None else {}),
            )
            _register_pool(pool)
        # Tolerate BOTH task shapes (5-tuple, or 6-tuple with the WWW context)
        # in the same batch: zip(*tasks) would raise on a ragged mix, and a
        # caller that supplies context for some articles and not others is a
        # legitimate case (an article with no usable anchor, say).
        ids = [t[0] for t in tasks]
        contents = [t[1] for t in tasks]
        titles = [t[2] for t in tasks]
        languages = [t[3] for t in tasks]
        slangs = [t[4] for t in tasks]
        ctxs = [t[5] if len(t) > 5 else None for t in tasks]

        # WATCH THE POOL WINDOW, not just the serial one. `_serial` has named its
        # slow article since 2026-08-02; the POOL path had nothing, so a window that
        # never came back left only "done stopped at a multiple of the window size".
        #
        # That is exactly what the 2026-08-03 field import produced: frozen 2 h 20 m
        # at article 9000 (= 18 x 500) with four workers measurably BUSY at 0.57
        # cores. Busy workers and no results is a completely different diagnosis from
        # a deadlock -- and nothing in the log could tell them apart, because nothing
        # reported how many of the window's results had arrived.
        #
        # `received` is rebound as a whole int (atomic under the GIL), so the watchdog
        # never reads a torn value. Cost is one sleeping thread per pool window.
        received = [0]
        w_stop = threading.Event()
        _lo, _hi = (min(ids), max(ids)) if ids else (None, None)
        _chars = sum(len(c or "") for c in contents)

        def _watch_window() -> None:
            while not w_stop.wait(_WATCHDOG_TICK_S):
                held = time.monotonic() - _t0
                if held >= _SLOW_WINDOW_WARN_S:
                    _LOG.warning(
                        "pool precompute window still running after %.0f s: "
                        "%d/%d results, articles %s..%s, %d chars, %d worker(s)",
                        held, received[0], len(tasks), _lo, _hi, _chars, n_workers,
                    )

        threading.Thread(
            target=_watch_window, name="oo-precompute-window-watchdog", daemon=True
        ).start()
        # The loop is a function of its own, called from inside the ``try``, for the reason given in
        # ``_serial``: its back-edge would sit outside the ``finally``'s exception table.
        def _receive_all(live: ProcessPoolExecutor) -> None:
            for aid, terms, score, label, err, www in live.map(
                _worker_compute, ids, contents, titles, languages, slangs, ctxs,
                chunksize=chunksize,
                timeout=_pool_timeout_s(),
            ):
                out[aid] = ArticleDerivatives(aid, terms, score, label, error=err, www=www)
                received[0] += 1
                if stats is not None and isinstance(www, dict) and "__www_error__" in www:
                    stats["www_errors"] = stats.get("www_errors", 0) + 1
                elif stats is not None and www:
                    stats["www_precomputed"] = stats.get("www_precomputed", 0) + 1

        try:
            _receive_all(pool)
        finally:
            w_stop.set()
        if drain_pool is not None:
            drain_pool.computed(pool, len(tasks))
        else:
            _unregister_pool(pool)
            pool.shutdown(wait=True)
        pool = None
        _note("pool", time.monotonic() - _t0)
        return out
    except Exception as exc:  # noqa: BLE001 - a multiprocessing hiccup must NEVER cost a re-index its result
        # Covers a TIMEOUT too (pool.map raises TimeoutError from the iterator),
        # which is the only thing standing between a deadlocked worker and an
        # import that never finishes.
        log_failure(_LOG, "parallel precompute failed; falling back to serial", exc, level=logging.WARNING)
        if pool is not None:
            if drain_pool is not None:
                drain_pool.discard(pool)
            else:
                _abandon_pool(pool)
            pool = None
        if not serial_fallback:
            _note("pool_failed", time.monotonic() - _t0)
            # ``from None``: the failure is already logged above, scrubbed; the caller only needs to know it happened.
            raise PoolUnavailable("the pool failed; this caller computes the window itself") from None
        out_fb = _serial(tasks, extractor)
        # Charge the WHOLE window (the wasted pool attempt AND the serial redo) to the
        # fallback -- measured from _t0, before the pool was attempted. That total is
        # what the operator actually waited for; timing only the redo would understate
        # exactly the degradation this stat exists to expose.
        _note("fallback", time.monotonic() - _t0)
        return out_fb
    finally:
        # Only reachable via BaseException (KeyboardInterrupt, SystemExit): both
        # normal exits clear `pool` themselves. Without this, a Ctrl-C mid-window
        # would leave a live pool whose atexit handler joins it -- turning a
        # deliberate interrupt into the same hang, at shutdown instead.
        if pool is not None:
            if drain_pool is not None:
                drain_pool.discard(pool)
            else:
                _abandon_pool(pool)
