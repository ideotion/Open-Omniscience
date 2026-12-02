"""Row 585 (R: W1 of row 582): after the boot sequence's heavy steps, do the first-call work of the read surfaces while
nobody is using the app, so the operator's first omnibar, hover or Explore Overview does not pay it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHAT IT DOES, in order, and only what those surfaces read on their own first use (row 582 measured each on the healed
300k store):

1. ``connections``: open the pool's base connections (each encrypted open pays one key derivation, 1.2 s of Explore
   Overview's first use) and read the stored settings through the read-only settings read (0.7 s, its own connection).
2. ``files``: parse the ring files, the events catalogue and the stopword lists (package and data-folder files the
   omnibar and the keyword views parse on their first use).
3. ``corpus-total``: the all-time corpus article total that hover and the term mind map divide by
   (``pmi_total.corpus_article_total``, 4.4 s), memoised there by the store's stamp and reused until the store changes.

The lemma dictionaries are NOT loaded: about 580 MB of memory for a view the operator may never open (Plan's ruling,
revisit with row 555).

WHEN IT RUNS. The boot sequence starts it on its own thread once the rollup's first build has ended, unless the re-index
resume is about to start a drain. It works only while no request is in flight other than the UI's polls (the
:data:`POLL_ROUTES` allowlist), and only after 2 s with none; a running statement is interrupted when a request arrives
and the step is tried again at the next quiet moment. It also waits while any background job that writes to the corpus
runs (the keyword index rebuild, the daily counts build).

WHEN IT STOPS FOR GOOD: the store is locked or re-keyed (the key generation moves), an erase runs or ran, the app shuts
down, an import, re-index drain, restore or backup (snapshot and folder backup included) starts, the 20 s budget of
ACTIVE time is spent, or 10 minutes have passed since it started. ``OO_WARMUP=0`` turns it off.

IT WRITES NOTHING OF ITS OWN: every read is one the app makes anyway, the settings read is the read-only one (never the
legacy-file migration a full settings load can do), and the corpus total goes into the in-memory memo the surfaces already
use. STATED LIMITS, all of them what the same reads do when a surface makes them: a new pool connection runs the pool's
connect-time PRAGMAs (``journal_mode=WAL``); a reader can create the ``-wal``/``-shm`` files; the settings read retries
read-write on a "readonly" or "unable to open" failure (``kv_get_json_checked``); and the rings read resolves the data folder,
which makes it again when it was deleted outside the app (never after an in-app erase, which refuses it).

A POOL DISPOSAL WAITS FOR IT (two security reads of #2550): ``Engine.dispose()`` cannot close a connection a thread has
checked out, and this warm-up can hold the pool's base connections for seconds, so a lock, an erase or a shutdown landing
then left them open, keyed, in the replaced pool. :func:`src.database.session.dispose_engine` now calls
:func:`release_for_disposal` first, which stops the warm-up for good and waits for it (bounded); and once a stop is set,
every connection it gives back is invalidated (really closed), never pooled open. Its
one record is the boot sequence's row for the step (:func:`src.api.boot_sequence.note_detail`): which steps ran, their
milliseconds, the active and waited seconds, and what stopped it. Counts and names, nothing else.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

STEP_NAME = "idle-warmup"
BUDGET_ACTIVE_S = 20.0  # active time only: waiting for a quiet moment is not spent
WALL_CAP_S = 600.0  # it never lingers: 10 minutes after it starts, whatever is left is not done
QUIET_S = 2.0  # how long with no request before a step starts
_TICK_S = 0.1  # how often a pause looks again
_CHECK_EVERY_S = 0.25  # how often a running statement looks at the stop and pause conditions

#: The routes the page polls on its own while nobody touches it (method and path). A request for any other ``/api`` path is
#: someone using the app: the warm-up pauses for it. Pinned against the UI's polling code in
#: tests/test_idle_warmup_row585.py, so a poll added there without being listed here only pauses the warm-up (a missed
#: gain), never the other way round.
POLL_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/api/health"),
    ("GET", "/api/llm/health"),
    ("GET", "/api/system/egress-window"),
    ("GET", "/api/system/network"),
    ("GET", "/api/system/vitals"),
    ("GET", "/api/system/lock-state"),
    ("GET", "/api/system/startup-status"),
    ("GET", "/api/system/unlock-progress"),
    ("GET", "/api/system/data-volume"),
    ("GET", "/api/scheduler/activity"),
    ("GET", "/api/scheduler/status"),
})


class _Stop(Exception):  # noqa: N818 - a signal, not an error
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Interrupted(Exception):  # noqa: N818 - a signal: a request arrived during a statement
    pass


def enabled() -> bool:
    """``OO_WARMUP=0`` turns it off; so does ``OO_NO_SCHEDULER=1`` (headless runs and the test suite), like the boot
    sequence's other background starts."""
    return os.getenv("OO_WARMUP", "1").strip() != "0" and os.getenv("OO_NO_SCHEDULER", "0") != "1"


# --------------------------------------------------------------------------------------------------------------------------
# The conditions
# --------------------------------------------------------------------------------------------------------------------------


def user_requests_in_flight() -> int:
    """How many ``/api`` requests other than the polls are in flight now (the latency monitor's in-flight table)."""
    from src.monitoring import latency

    with latency._LOCK:
        rows = list(latency._INFLIGHT.values())
    n = 0
    for v in rows:
        scope = v.get("scope") or {}
        path = str(scope.get("path") or "") if isinstance(scope, dict) else ""
        method = str(v.get("method") or (scope.get("method") if isinstance(scope, dict) else "") or "").upper()
        if not path.startswith("/api/"):
            continue  # the page and its static files: the requests that follow from them are what count
        if (method, path.rstrip("/") or path) in POLL_ROUTES:
            continue
        n += 1
    return n


def _writer_jobs_running() -> bool:
    from src.jobs.background import running_writer_jobs

    return bool(running_writer_jobs())


def _stopping_job() -> str | None:
    """The job whose start ends the warm-up for good, or ``None``: an import, a re-index drain, a restore, a backup or
    snapshot, an erase. An unreadable state is read as running (the warm-up is the one to give way)."""
    try:
        from src.api.backup_v2 import _safety_copy_busy

        busy = _safety_copy_busy()  # import, restore, backup, snapshot, erase (unreadable = running)
    except Exception:  # noqa: BLE001 - cannot tell: give way
        return "unreadable"
    if busy:
        return "job"
    try:
        from src.jobs.background import get_job

        drain = get_job("reindex-resume")
        if drain is not None and drain._alive():
            return "job"
    except Exception:  # noqa: BLE001 - cannot tell: give way
        return "unreadable"
    return None


class _Run:
    """One warm-up: its clocks, the record it leaves, and the checks every wait and every statement make."""

    def __init__(self, *, budget_s: float = BUDGET_ACTIVE_S, wall_s: float = WALL_CAP_S, quiet_s: float = QUIET_S,
                 requests: Callable[[], int] = user_requests_in_flight,
                 writers: Callable[[], bool] = _writer_jobs_running,
                 stopping: Callable[[], str | None] = _stopping_job,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        from src.database.connect import key_generation
        from src.jobs.background import stop_all_count

        self.budget_s, self.wall_s, self.quiet_s = budget_s, wall_s, quiet_s
        self._requests, self._writers, self._stopping = requests, writers, stopping
        self._clock, self._sleep = clock, sleep
        self._t0 = clock()
        self._key0 = key_generation()
        self._stop0 = stop_all_count()
        self.active_s = 0.0
        self._quiet_since: float | None = None
        self.waited_s = 0.0
        self.steps: dict[str, int] = {}  # step -> ms of active time, the steps that finished
        self.retries = 0
        self.stopped_by: str | None = None
        self.stop_said: str | None = None  # the reason the last check stopped on

    # -- the stop conditions (for good) ------------------------------------------------------------------------------------
    def stop_reason(self) -> str | None:
        from src.database.connect import key_generation
        from src.jobs.background import stop_all_count

        # The named causes first: a disposal (``release_for_disposal``) also sets the stop, and a lock or an erase says more.
        if key_generation() != self._key0:
            return "lock"
        if self._erased():
            return "erase"
        if stop_all_count() != self._stop0:
            return "shutdown"
        if _STOP.is_set():
            return _STOP_REASON[0] or "shutdown"
        job = self._stopping()
        if job is not None:
            return "job"
        if self.active_s >= self.budget_s:
            return "budget"
        if self._clock() - self._t0 >= self.wall_s:
            return "wall-clock"
        return None

    @staticmethod
    def _erased() -> bool:
        from src import paths

        return bool(paths._ERASED)

    def check(self) -> None:
        reason = self.stop_reason()
        if reason is not None:
            self.stop_said = reason  # the record reads it here, never from the exception (the record sweep's rule)
            raise _Stop(reason)

    def busy(self) -> bool:
        return self._requests() > 0 or self._writers()

    # -- waiting for a quiet moment ----------------------------------------------------------------------------------------
    def wait_quiet(self) -> None:
        """Return once nothing but the polls has been in flight, and no writer job has run, for ``quiet_s``.

        The quiet carries over from one step to the next: a step that ran without being interrupted saw no request,
        so the next one starts at once rather than waiting ``quiet_s`` again (measured: three steps paid 6 s idle)."""
        while True:
            self.check()
            now = self._clock()
            if self.busy():
                self._quiet_since = None
            elif self._quiet_since is None:
                self._quiet_since = now
            elif now - self._quiet_since >= self.quiet_s:
                return
            t = self._clock()
            self._sleep(_TICK_S)
            self.waited_s += self._clock() - t

    # -- one step ----------------------------------------------------------------------------------------------------------
    def step(self, name: str, fn: Callable[[_Run], None]) -> None:
        """Run ``fn`` at a quiet moment; a request that arrives during it interrupts it, and it is run again at the next."""
        while True:
            self.wait_quiet()
            t = self._clock()
            try:
                fn(self)
            except _Interrupted:
                self.active_s += self._clock() - t
                self.retries += 1
                self._quiet_since = None  # someone used the app: wait for a fresh quiet spell
                continue
            except _Stop:
                self.active_s += self._clock() - t
                raise
            took = self._clock() - t
            self.active_s += took
            self.steps[name] = round(took * 1000)
            return

    def between(self) -> None:
        """Between two parts of a step: a stop ends it, a request interrupts it."""
        self.check()
        if self.busy():
            raise _Interrupted()

    def record(self) -> dict[str, Any]:
        return {
            "steps": dict(self.steps),
            "active_s": round(self.active_s, 1),
            "waited_s": round(self.waited_s, 1),
            "retries": self.retries,
            "stopped_by": self.stopped_by or "done",
        }


_STOP = threading.Event()
_STOP_REASON: list[str | None] = [None]


def stop(reason: str = "shutdown") -> None:
    """End a running warm-up for good (and any later one in this process)."""
    _STOP_REASON[0] = reason
    _STOP.set()


#: The warm-up's thread while one runs, and how many runs are inside :func:`run_warmup` (a test runs one on its own thread).
_THREAD: list[threading.Thread | None] = [None]
_RUNNING = [0]
_RUNNING_LOCK = threading.Lock()
RELEASE_WAIT_S = 2.5  # one encrypted open (about 1.2 s) and a statement's next progress check, with room


def release_for_disposal(wait_s: float | None = None) -> bool:
    """Before the pool is disposed (lock, re-key, erase, failed unlock, restore, repair, shutdown): end a running warm-up for
    good and wait, up to ``wait_s``, for it to give its connections back. ``Engine.dispose()`` cannot close a connection a
    thread has checked out, so one the warm-up still held would stay open, keyed, in the replaced pool. Once the stop is set
    every connection the warm-up gives back is invalidated (really closed), so a warm-up that outlives the wait still never
    returns an open one. Does nothing when no warm-up runs (a later one is not stopped by a disposal before it starts).
    Never raises; True when a running warm-up was told to stop.

    WHEN THE WAIT RUNS OUT (a slow keyed open): the disposal goes on, and the connection the warm-up still holds is counted in
    what :func:`src.database.session.dispose_engine` returns (``checked_out``, read after this wait), so an erase says the store
    may still be open (``own_connections_open``) exactly as it does for any other straggler; the moment the warm-up gives it
    back it is invalidated, never pooled."""
    try:
        with _RUNNING_LOCK:
            running = _RUNNING[0] > 0
        if not running:
            return False
        told_before = _STOP.is_set()  # a later disposal in the same operation (encrypt disposes 2-3 times) waits no more
        stop("disposed")
        from src.api.safety import _PANIC_RUNNING
        from src.database import library_generation

        # A panic wipe races a seizure, so no step of it joins a thread (src/safety/panic.py); and a disposal inside the library
        # swap window (merge, repair) would wait for an open that waits for that very window. The invalidation alone holds there.
        t = _THREAD[0]
        if (not told_before and not _PANIC_RUNNING.is_set() and not library_generation._LOCK.held_here() and t is not None
                and t is not threading.current_thread() and t.is_alive()):
            t.join(RELEASE_WAIT_S if wait_s is None else wait_s)
        return True
    except Exception as exc:  # noqa: BLE001 - a disposal must never fail because of the warm-up
        log_failure(_LOG, "warm-up: could not be stopped before a disposal", exc, level=logging.DEBUG)
        return False


def _giving_back(run: _Run) -> bool:
    """Whether a connection the warm-up gives back must be closed rather than pooled: the run is stopping for good."""
    return _STOP.is_set() or run.stop_reason() is not None


# --------------------------------------------------------------------------------------------------------------------------
# The steps
# --------------------------------------------------------------------------------------------------------------------------


def _connections(run: _Run) -> None:
    """Open the pool's base connections (each encrypted open pays its key derivation now) and read the settings."""
    from src.database.session import engine

    size = 0
    try:
        size = int(engine.pool.size())  # type: ignore[attr-defined]  # QueuePool has it; others fall back below
    except Exception:  # noqa: BLE001 - a pool without a size: one connection
        size = 1
    held = []
    try:
        for _ in range(max(1, size)):
            run.between()
            held.append(engine.connect())
    finally:
        close_them = _giving_back(run)
        for c in held:
            try:
                if close_them:
                    c.invalidate()  # a lock, an erase or a disposal is under way: really closed, never pooled open
                c.close()  # back to the pool, open, otherwise
            except Exception as exc:  # noqa: BLE001 - a connection that will not close is the pool's to drop
                log_failure(_LOG, "warm-up: a pool connection did not close", exc, level=logging.DEBUG)
    run.between()
    from src.config import app_settings

    # The read-only read the settings load starts with (never its legacy-file migration, which writes).
    if app_settings._use_kv():
        from src.config.kv_store import kv_get_json

        kv_get_json(app_settings._KV_KEY)


def _files(run: _Run) -> None:
    """The ring files, the events catalogue and the stopword lists: parsed and kept by their own memos."""
    from src.analytics import equivalence, extract

    for fn in (equivalence.shipped_rings, equivalence.load_rings, equivalence._index, equivalence._multi_index):
        run.between()
        fn()
    run.between()
    from src.events import catalog

    catalog.layered_read()
    run.between()
    extract.global_stopwords()


def _corpus_total(run: _Run) -> None:
    """The all-time corpus total into its memo, through a session whose statement stops when a request arrives."""
    from src.analytics.pmi_total import corpus_article_total
    from src.database.session import close_session, get_session

    s = get_session()
    try:
        raw = s.connection().connection.driver_connection
        if raw is None:  # no live driver connection to watch: skip rather than run a statement nothing can stop
            return
        last = [time.monotonic()]
        why: list[type[Exception] | None] = [None]

        from src import paths
        from src.jobs.background import stop_all_count

        stop0 = run._stop0

        def _progress() -> int:
            # A panic or an erase latches, and a shutdown counts its stop-all, at its very first step and disposes the pool only
            # after its erase: checked on EVERY callback (flag reads, no lock), so this statement gives its connection back
            # within about a millisecond, long before that disposal, instead of at the next quarter-second look.
            if _STOP.is_set() or paths._ERASED or stop_all_count() != stop0:
                why[0] = _Stop
                return 1
            now = time.monotonic()
            if now - last[0] < _CHECK_EVERY_S:
                return 0
            last[0] = now
            if run.stop_reason() is not None:
                why[0] = _Stop
                return 1
            if run.busy():
                why[0] = _Interrupted
                return 1
            return 0

        raw.set_progress_handler(_progress, 10_000)
        try:
            corpus_article_total(s)
        except Exception:
            if why[0] is _Interrupted:
                raise _Interrupted() from None
            if why[0] is _Stop:
                run.check()
            raise
        finally:
            raw.set_progress_handler(None, 0)
            s.rollback()
    finally:
        if _giving_back(run):
            s.invalidate()  # as in ``_connections``: never pooled open across a lock, an erase or a disposal
        close_session(s)


STEPS: tuple[tuple[str, Callable[[_Run], None]], ...] = (
    ("connections", _connections),
    ("files", _files),
    ("corpus-total", _corpus_total),
)


def run_warmup(run: _Run | None = None) -> dict[str, Any]:
    """Every step in order, or until a stop; returns the record (also the boot sequence row's detail)."""
    run = run or _Run()
    with _RUNNING_LOCK:
        _RUNNING[0] += 1
    try:
        for name, fn in STEPS:
            run.step(name, fn)
    except _Stop:
        run.stopped_by = run.stop_said or "stopped"
    except Exception as exc:  # noqa: BLE001 - a warm-up must never take anything down
        run.stopped_by = f"error:{type(exc).__name__}"
        log_failure(_LOG, "warm-up step failed; nothing else depends on it", exc, level=logging.INFO)
    finally:
        with _RUNNING_LOCK:
            _RUNNING[0] -= 1
    return run.record()


def start_after_boot() -> bool:
    """Start the warm-up on its own thread (the boot sequence calls this after the rollup step). False when off."""
    if not enabled() or _STOP.is_set():
        return False
    from src.api import boot_sequence

    def _body() -> None:
        t = time.monotonic()
        state = "failed"
        try:
            boot_sequence.set_step_state(STEP_NAME, "running", started=True)
            detail = run_warmup()
            boot_sequence.note_detail(STEP_NAME, detail)
            state = "done" if detail["stopped_by"] == "done" else "declined"
            _LOG.info("warm-up after start-up: %s", detail)
        except Exception as exc:  # noqa: BLE001 - never fatal
            log_failure(_LOG, "warm-up after start-up failed", exc, level=logging.INFO)
        finally:
            boot_sequence.set_step_state(STEP_NAME, state, seconds=time.monotonic() - t)
            with _RUNNING_LOCK:
                _RUNNING[0] -= 1

    t = threading.Thread(target=_body, name="oo-idle-warmup", daemon=True)
    _THREAD[0] = t
    # Counted BEFORE the thread starts: a disposal (a shutdown) between here and the run's first check still stops it.
    with _RUNNING_LOCK:
        _RUNNING[0] += 1
    try:
        t.start()
    except BaseException:
        with _RUNNING_LOCK:
            _RUNNING[0] -= 1
        raise
    return True
