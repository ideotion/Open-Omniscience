"""Boot order: the three heavy start-up jobs run one after the other, not all at once.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE DEFECT (diagnostics 2026-09-30, the crashing instance, cause C). Every restart began the
insights cache warm-up, the in-memory keyword rollup and the re-index resume within the same
minute: four threads had used 56.8 s, 52.0 s and 35.4 s of CPU by the time the machine had 1 GB
free, and thirteen minutes after boot the rollup was still building. Three whole-corpus jobs
side by side are three working sets in memory at once and three claims on the write gate, and
the process was SIGKILLed with all of them running.

THE ORDER, and why. (0) the check of the data files after an unexpected stop (``database/verify.py``),
which does nothing after a clean end: it goes FIRST because it reads each table once before anything writes
to the files again, and the warm-up and the rollup are whole-corpus reads that would compete with it;
(0a) the repair of a damaged library file (``database/repair.py``, E3), which does nothing unless that check
found the corpus file damaged: it comes right after the check because it acts on the verdict the check just measured, while
the app is still offline and nothing writes, and before everything else because the index build and the warm-up would
read, and the rollup would aggregate, a file that is about to be replaced by a copy;
(0b) the build of the article list's two indexes (``database/article_indexes.py``, R128), which does
nothing once they exist: it comes second because it is a one-time statement per index that reads the whole
articles table and holds the write lock, and the warm-up's reads would only slow it, while a re-index
(which writes) would queue it for the lock; it is a task-manager job, so the wait is on screen;
(1) the cache warm-up: about a minute, and what makes Home fast; (2) the
rollup's first build: the biggest read, which analytics need and which the warm-up's own reads
kick off; (3) the re-index resume: it owes hours and holds the write gate, so it goes last. After
the first run of each the order no longer applies: a rollup rebuilt later for a changed corpus, or
a re-index the operator starts, run as before. Nothing is slowed for good. A rollup that a serve
kicks AFTER the re-index has started builds beside it, as it always did; it already declines when
memory is short, and ``snapshot()`` says so rather than adding a wait. A later start-up job (the
keyword recompute, T3) takes its place in ``STEPS``, after the re-index; none is wired yet.

NO TIMEOUT. A step that never ends keeps the later ones waiting; that step is the fault and has to
be seen, not bypassed. Two things make it seen: a step that takes five minutes or more is logged as
a WARNING (the rolling error log keeps warnings) naming what it held up, and ``snapshot()`` (the
diagnostics bundle's columnar.json) says for every step its state, when it started and how long it
has run or waited. A step that raises, is skipped or declines always releases the next one: each
ends in a ``finally``.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import threading
import time
from collections.abc import Callable

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

# Seconds after which a step is worth a warning in the error log: long enough that the warm-up
# and an ordinary rollup never trip it, short enough that a build that holds the re-index back
# for the afternoon is on record while it is still running.
SLOW_STEP_S = 300.0

# The steps, in the order they run. A step's state: pending | running | done | failed | skipped | declined.
STEPS = ("verify-database", "repair-database", "article-indexes", "warm-cache", "rollup", "idle-warmup", "reindex-resume")

_LOCK = threading.Lock()
_STATE: dict[str, object] = {"warm": "pending", "reindex_pending": None}
_STEPS: dict[str, dict[str, object]] = {}
_SEQUENCE: dict[str, object] = {"started_at": None}


def _reset() -> None:
    with _LOCK:
        _STEPS.clear()
        _STEPS.update({n: {"state": "pending", "started_at": None, "seconds": None, "detail": None} for n in STEPS})
        _SEQUENCE["started_at"] = None


_reset()


def snapshot() -> dict:
    """Where the boot sequence is, for the diagnostics bundle: per step its state, when it started
    (UTC) and the seconds it has run (a running step) or took (a finished one); for a pending step
    the seconds it has waited behind the earlier ones. Counts and times only, no score."""
    from src.database import article_indexes, repair

    now = time.time()
    progress = _progress_of("rollup")  # read before _LOCK: the build holds its own lock briefly, never this one
    indexes = article_indexes.snapshot()
    repair_state = repair.snapshot()
    with _LOCK:
        began = _SEQUENCE["started_at"]
        steps = []
        for name in STEPS:
            row = dict(_STEPS[name])
            if row["state"] == "running" and row["started_at"] is not None:
                row["seconds"] = round(now - float(row["started_at"]), 1)  # type: ignore[arg-type]
            elif row["state"] == "pending" and began is not None:
                row["waited_s"] = round(now - float(began), 1)  # type: ignore[arg-type]
            if name == "rollup" and row["state"] == "running" and progress is not None:
                row["progress"] = progress
            if row["started_at"] is not None:
                row["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(row["started_at"])))  # type: ignore[arg-type]
            steps.append({"step": name, **row})
        return {
            "order": list(STEPS),
            "steps": steps,
            "reindex_requested": _STATE["reindex_pending"],
            # What the article-indexes step did: its outcome, the seconds each index took, the rows and
            # free space it measured, the seconds it waited for the writer gate ({} before it has run).
            "article_indexes": indexes,
            # What the repair step did (``{}`` before it has run): its outcome, the numbers and the reason code of a refusal.
            "repair_database": repair_state,
            "method": (
                "The check of the data files after an unexpected stop (nothing after a clean end), the "
                "build of the article list's two indexes (nothing once they exist) and the three heavy "
                "start-up jobs run one after the other. A rollup a serve kicks after "
                "the re-index has started builds beside it, and declines when memory is short. "
                "No timeout: a step that does not end shows here as running, with its seconds; the rollup step "
                "also shows its build's stage, rows streamed, rows/s and seconds since it last moved, and the "
                f"log says so when it has not moved for {SLOW_STEP_S:.0f} s (checked every {SLOW_STEP_S:.0f} s)."
            ),
        }


def request_reindex(articles_pending: int) -> None:
    """Ask for the re-index resume to start at the end of the sequence (it is not started here)."""
    with _LOCK:
        _STATE["reindex_pending"] = int(articles_pending)


def warm_running() -> bool:
    """True from the sequence's start until its warm-up step ends (the check after an unexpected stop included):
    the rollup declines meanwhile."""
    with _LOCK:
        return _STATE["warm"] == "running"


def heavy_step_verdict() -> dict | None:
    """The decline a serve-kicked heavy build (the map coverage serve, the rollup) answers with
    while the boot's cache warm-up or rollup step runs, else ``None``."""
    with _LOCK:
        busy = _STATE["warm"] == "running" or _STEPS["rollup"]["state"] == "running"
    if busy:
        return {
            "reason": "boot_order",
            "detail": "the start-up file check, the repair of a damaged library file, the article list's index build, the cache warm-up or the rollup build is running; this build waits its turn",
        }
    return None


#: The steps that carry their own progress channel (see ``_progress_of``).
_PROGRESS_STEPS = frozenset({"rollup"})


def _progress_of(name: str) -> dict | None:
    """What the step reports about its own progress: today only the rollup build does (rows streamed, the
    rate and when it last moved). ``None`` for a step with no progress channel, or when none is readable."""
    if name not in _PROGRESS_STEPS:
        return None
    try:
        from src.analytics import rollup_serve

        return rollup_serve.build_progress()
    except Exception:  # noqa: BLE001 - a missing reading is no information, never an error
        return None


def _progress_text(p: dict) -> str:
    rate = f" at {p['rows_per_s']:,} rows/s" if p.get("rows_per_s") else ""
    return f"{p['stage']}: {p['rows_done']:,} rows{rate}, last moved {p['idle_s']:.0f} s ago"


def _warn_still_running(name: str, holds: str) -> None:
    p = _progress_of(name)
    _LOG.warning(
        "boot step %s is still running after %.0f s; %s waiting behind it%s",
        name, SLOW_STEP_S, holds, f" ({_progress_text(p)})" if p else "",
    )


class _SlowWatch:
    """The warning for a step that runs long, re-armed for as long as the step runs.

    It speaks once when the step passes ``SLOW_STEP_S`` (it is still running, and what it reports), then
    every ``SLOW_STEP_S`` after that ONLY when the step's own progress has not moved for that long: a build
    that is streaming rows is slow, a build that has stopped moving is stuck, and the log should say which.
    A step with no progress channel is warned about once, as before."""

    def __init__(self, name: str, holds: str) -> None:
        self.name, self.holds = name, holds
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._stopped = False
        self._first = True

    def start(self) -> None:
        self._arm()

    def _arm(self) -> None:
        timer = threading.Timer(SLOW_STEP_S, self._fire)
        timer.name = "oo-boot-slow-watch"  # a named thread can be attributed; an anonymous Thread-N cannot
        timer.daemon = True
        with self._lock:
            if self._stopped:
                return
            self._timer = timer
        timer.start()

    def _fire(self) -> None:
        if _STOP.is_set():
            return  # row 1285: nothing said, and no next look armed, once the shutdown began
        if self._first:
            self._first = False
            _warn_still_running(self.name, self.holds)
        else:
            p = _progress_of(self.name)
            if p is not None and p["idle_s"] >= SLOW_STEP_S:
                if p["stage"] == "aggregate":
                    # one statement over one shard's staging table: it reports nothing until it ends, so
                    # the honest wording is "waiting on it", not "stuck"
                    _LOG.warning(
                        "boot step %s has been in one shard's aggregate statement for %.0f s, which reports no "
                        "progress while it runs; %s waiting behind it (%s)",
                        self.name, p["idle_s"], self.holds, _progress_text(p),
                    )
                else:
                    _LOG.warning(
                        "boot step %s has made no progress for %.0f s; %s waiting behind it (%s)",
                        self.name, p["idle_s"], self.holds, _progress_text(p),
                    )
        if self.name not in _PROGRESS_STEPS:
            return  # nothing more it could ever report: one warning, as before
        with contextlib.suppress(RuntimeError):  # a machine too starved for a thread ends the watch quietly
            self._arm()

    def cancel(self) -> None:
        with self._lock:
            self._stopped = True
            timer = self._timer
        if timer is not None:
            timer.cancel()


def note_detail(name: str, detail: dict) -> None:
    """Say, in the step's row of ``snapshot()``, why it ended as it did: codes and numbers, never a message of the
    step's own (a step that raised passes the exception's class only). Cleared when the step starts."""
    with _LOCK:
        if name in _STEPS:
            _STEPS[name]["detail"] = dict(detail)


#: Row 1285: set by the shutdown. A step not yet started is skipped, the slow-step watch says nothing more, and no step's timing is
#: logged, so the sequence's daemon thread is not still writing its log while the interpreter finalises (a step the shutdown refused
#: the database is one INFO line, by ``log_failure``).
_STOP = threading.Event()


def stop() -> None:
    """The shutdown: run no further step (row 1285)."""
    _STOP.set()


def allow() -> None:
    """The app's start: a stop an earlier shutdown of this process set never reaches this start's sequence (row 1285)."""
    _STOP.clear()


def _timed(name: str, step: Callable[[], None], *, holds: str) -> None:
    if _STOP.is_set():
        with _LOCK:
            _STEPS[name].update(state="skipped", detail={"stopped_by": "shutdown"})
        return
    mono = time.monotonic()
    with _LOCK:
        _STEPS[name].update(state="running", started_at=time.time(), detail=None)
    state = "failed"  # until the step returns: a BaseException that ends it must not read as done
    # The warning is logged WHILE a step is still running, so one that never ends is on record too.
    slow = _SlowWatch(name, holds)
    try:
        # Inside the try: a machine too starved to start a thread must not leave the step "running"
        # for ever (that would hold every later step, and the map serve's heavy-step verdict, up).
        with contextlib.suppress(RuntimeError):
            slow.start()
        step()
        state = "done"
    except _Skipped as skipped:
        state = skipped.state
    except Exception as exc:  # noqa: BLE001 - a start-up step must never take the others down
        if _STOP.is_set():
            # Row 1285: a step that ends in a failure once the shutdown began (a refusal of the database, or a build that turned one
            # into its own "failed", as the rollup's first build does) is one INFO line naming the class, no traceback, and nothing
            # once the interpreter finalises: this thread may outlive the shutdown's wait.
            if not sys.is_finalizing():
                _LOG.info("boot step %s ended during the shutdown (%s)", name, type(exc).__name__)
        else:
            log_failure(_LOG, f"boot step {name} failed; the next step still runs", exc, level=logging.WARNING)
        with _LOCK:
            detail = _STEPS[name].get("detail") if name in _STEPS else None
        kept = dict(detail) if isinstance(detail, dict) else {}
        note_detail(name, {**kept, "error": type(exc).__name__})  # the class only: a step's own text can carry a path or a term
    finally:
        slow.cancel()
        took = time.monotonic() - mono
        with _LOCK:
            _STEPS[name].update(state=state, seconds=round(took, 1))
    if _STOP.is_set():
        return  # row 1285: nothing more said once the shutdown began
    if took >= SLOW_STEP_S:
        _LOG.warning("boot step %s took %.0f s; %s waited behind it", name, took, holds)
    else:
        _LOG.info("boot step %s took %.1f s", name, took)


class _Skipped(Exception):  # noqa: N818 - a signal, not an error
    """A step that ended without doing its work: recorded as ``skipped`` (nothing to do) or
    ``declined`` (it was refused, e.g. for memory), never as ``done`` and never as ``failed``."""

    def __init__(self, state: str = "skipped") -> None:
        super().__init__(state)
        self.state = state


def _verify_database() -> None:
    """The check after an unexpected stop, when ``verify.arm_at_boot`` armed one; otherwise nothing to do."""
    from src.database import verify

    if not verify.run_armed():
        raise _Skipped


def _repair_database() -> None:
    """The repair of a corpus file this boot's check confirmed damaged (database/repair.py): a task-manager job while the
    app is still offline, after the check and before anything else reads the file."""
    from src.database import repair

    outcome = repair.run_now_and_wait()
    if outcome in ("declined", "stopped"):
        raise _Skipped("declined")
    if outcome == "failed":
        raise RuntimeError("the repair of the damaged library file failed (see the repair_database block)")
    if outcome != "repaired":  # skipped: nothing was damaged
        raise _Skipped


def _article_indexes() -> None:
    """The two article-list indexes, when the store lacks them (database/article_indexes.py): built as a
    task-manager job while the app is still offline, after the check and before the warm-up."""
    from src.database import article_indexes

    outcome = article_indexes.run_now_and_wait()
    if outcome == "declined":
        raise _Skipped("declined")
    if outcome == "failed":
        raise RuntimeError("the article-list index build failed (see the article_indexes block)")
    if outcome != "built":  # present / skipped: nothing was built, so the step reads as skipped
        raise _Skipped


def _rollup_first_build() -> None:
    from src.analytics import rollup_serve

    if not rollup_serve.serve_enabled():
        raise _Skipped
    outcome = rollup_serve.build_now_and_wait()
    if outcome == "declined":
        # The boot row itself says why (2026-10-16: it read "declined" after 921 s and nothing else, and the reason
        # was in a block of another report that a later check had overwritten).
        note_detail("rollup", rollup_serve.decline_detail())
        raise _Skipped("declined")
    if outcome == "failed":
        note_detail("rollup", rollup_serve.decline_detail())  # reason build-failed + the exception class (R172), kept beside the step's own error class
        raise RuntimeError("the rollup's first build failed (see the rollup_serve block)")
    if outcome != "built":  # only a build that happened reads as done, whatever else comes back
        raise RuntimeError(f"the rollup's first build reported {outcome!r}, not a finished build")


def _queue_title_index() -> None:
    """Queue the instant title index's history backfill (src/database/fts_title.py), after the heavy steps.

    Independent of the re-index backlog: it runs whether or not one is pending. It only STARTS the
    budgeted background job (bounded steps, the writer gate taken and released per step) and does not
    wait for it. ``OO_TITLE_INDEX_AUTOBUILD=0`` declines it; the omnibar's "build it" row and
    ``POST /api/search/instant/build`` stay as the manual trigger. Never raises: a failure here must
    not take the re-index step down with it."""
    if os.getenv("OO_NO_SCHEDULER", "0") == "1" or os.getenv("OO_TITLE_INDEX_AUTOBUILD", "1").strip() == "0":
        return
    try:
        from src.api.search_instant import start_build_if_incomplete

        outcome = start_build_if_incomplete()
        _LOG.info("boot title-index backfill: %s", outcome)
    except Exception as exc:  # noqa: BLE001 - best effort, the omnibar's button is the fallback
        log_failure(_LOG, "boot title-index backfill not queued", exc, level=logging.INFO)


def _queue_day_counts() -> None:
    """Queue the build of the per-day keyword counts (src/analytics/day_counts.py, R625) when they are not
    current, after the heavy steps. Only STARTS the visible, stoppable job (one day per transaction under the
    writer gate); trending reads live until it finishes. ``OO_DAY_COUNTS_AUTOBUILD=0`` declines it; the idle
    maintenance asks again between passes. Never raises."""
    if os.getenv("OO_NO_SCHEDULER", "0") == "1" or os.getenv("OO_DAY_COUNTS_AUTOBUILD", "1").strip() == "0":
        return
    try:
        from src.analytics.day_counts import start_build_if_needed

        _LOG.info("boot daily keyword counts: %s", start_build_if_needed())
    except Exception as exc:  # noqa: BLE001 - best effort, the idle maintenance is the fallback
        log_failure(_LOG, "boot daily keyword counts not queued", exc, level=logging.INFO)


def _queue_keyword_index_heal() -> None:
    """Start the background rebuild of the keyword indexes an index window left dropped (R825, row 407), when
    the re-index drain is not about to: the drain adopts an open window and rebuilds it at its own end. Only
    STARTS the job (src/analytics/bulk_build.py ``start_heal``), never builds here; reads stay correct
    meanwhile, only slower. Never raises."""
    try:
        from src.analytics.bulk_build import start_heal

        outcome = start_heal()
        if outcome != "none":
            _LOG.info("boot keyword index rebuild: %s", outcome)
    except Exception as exc:  # noqa: BLE001 - the marker stays; the next start asks again
        log_failure(_LOG, "boot keyword index rebuild not queued", exc, level=logging.INFO)


def counters_owed_a_sweep() -> bool:
    """Whether the durable R22 counter-deferral marker is open with no article left to re-index: a run killed between an
    import that left its counter sweep to the drain (row 422 P6) and that drain's closing sweep. The drain is then started
    for the sweep alone, so the counters do not stay ``estimated`` until some later import. Never raises. A marker that
    cannot be read counts as open (``is_deferral_open``), so the drain is asked for, the harmless direction; a store
    that cannot be opened at all answers False, and the counters keep the disclosure the marker gives them."""
    try:
        from src.analytics.counter_deferral import is_deferral_open
        from src.database.session import session_scope

        with session_scope() as s:
            return is_deferral_open(s)
    except Exception as exc:  # noqa: BLE001 - the marker stays; the next start asks again
        log_failure(_LOG, "boot could not read the counter-deferral marker", exc, level=logging.INFO)
        return False


def _start_reindex() -> None:
    _queue_title_index()
    with _LOCK:
        pending = _STATE["reindex_pending"]
    if pending is None:
        _queue_keyword_index_heal()
        # Not while a re-index resumes: its drain bumps the corpus epoch every batch, so a build started now would end
        # "epoch-moved" and be thrown away. The idle maintenance starts it once the drain is over (it stands back while
        # a re-index runs, the same rule).
        _queue_day_counts()
        raise _Skipped
    if pending == 0:
        # Row 422 P6: the drain asked for with no article pending (an open counter marker) is a counter sweep only: it
        # re-indexes nothing and moves no epoch, so the two builds that stand back for a re-index are queued as usual.
        _queue_keyword_index_heal()
        _queue_day_counts()
    from src.backup.volume_job import start_reindex_drain

    started, detail = start_reindex_drain()
    _LOG.info(
        "boot re-index auto-resume: %s (%s article(s) pending)",
        "started" if started else f"not started ({detail})", pending,
    )
    if not started:
        _queue_keyword_index_heal()
        raise _Skipped("declined")


def set_step_state(name: str, state: str, *, seconds: float | None = None, started: bool = False) -> None:
    """For a step that runs on its own thread (the idle warm-up): its row's state, and when it began or how long it took."""
    with _LOCK:
        if name not in _STEPS:
            return
        row = _STEPS[name]
        row["state"] = state
        if started:
            row["started_at"] = time.time()
        if seconds is not None:
            row["seconds"] = round(seconds, 1)


def _start_idle_warmup() -> None:
    """Row 585: start the warm-up of the read surfaces' first-call work (src/api/idle_warmup.py) after the rollup, unless
    the re-index resume is about to start a drain (it would stop the warm-up at once). Never raises; never waited for."""
    try:
        from src.api import idle_warmup

        with _LOCK:
            pending = _STATE["reindex_pending"]
        if pending:  # a drain with articles to re-index starts next
            set_step_state("idle-warmup", "skipped", started=True, seconds=0.0)
            note_detail("idle-warmup", {"stopped_by": "drain"})
            return
        if not idle_warmup.start_after_boot():
            set_step_state("idle-warmup", "skipped", started=True, seconds=0.0)
            note_detail("idle-warmup", {"stopped_by": "off"})
    except Exception as exc:  # noqa: BLE001 - a warm-up must never hold the sequence up
        log_failure(_LOG, "the idle warm-up did not start", exc, level=logging.INFO)


def run(warm: Callable[[], None]) -> None:
    """The sequence, in the calling thread: the check after an unexpected stop, the article list's index build,
    warm-up, rollup first build, re-index resume."""
    with _LOCK:
        # "warm" covers the check too: a serve-kicked rollup declines (``warm_running``) from the sequence's
        # start, so nothing heavy competes with the check's reads.
        _STATE["warm"] = "running"
        _SEQUENCE["started_at"] = time.time()
    try:
        _timed(
            "verify-database", _verify_database,
            holds="the repair, the index build, the cache warm-up, the rollup build and the re-index",
        )
        _timed("repair-database", _repair_database, holds="the index build, the cache warm-up, the rollup build and the re-index")
        _timed("article-indexes", _article_indexes, holds="the cache warm-up, the rollup build and the re-index")
        _timed("warm-cache", warm, holds="the rollup build and the re-index")
    finally:
        with _LOCK:
            _STATE["warm"] = "done"
    _timed("rollup", _rollup_first_build, holds="the re-index")
    if _STOP.is_set():  # row 1285: no thread started after the shutdown began
        with _LOCK:
            if "idle-warmup" in _STEPS:
                _STEPS["idle-warmup"].update(state="skipped", detail={"stopped_by": "shutdown"})
    else:
        _start_idle_warmup()  # its own thread: it waits for quiet moments, and nothing later waits for it
    _timed("reindex-resume", _start_reindex, holds="nothing")
