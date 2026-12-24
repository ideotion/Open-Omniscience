"""A generic run-to-completion, cancellable, task-manager-visible background job (Item 8 P1).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE FASTAPI-FREEZE LESSON (field test 2026-07-08, Item 8 P1): several heavy button actions
ran their whole multi-minute body SYNCHRONOUSLY in the request handler — governments
load-standard (2.9 min), enrich-source-types (8.5 min), keyword-tags backfill (1 min).
Even a plain ``def`` handler holds a threadpool token for the whole run AND (for a DB
writer) can hold the single-writer gate across the whole operation, so the button "freezes
the app" and blocks collection.

This is the lightweight background-job manager they should use. It differs from the
persisted, resumable managers (``ReindexJobManager`` / ``NewsletterImportManager``) on
purpose: these are BOUNDED one-shot operations, so there is no persisted cursor — a crash
just means re-run, never a lost corpus. What it provides:

  * a worker on a daemon thread, so the request returns immediately;
  * cooperative CANCEL (a stop Event the worker checks between units);
  * live PROGRESS (done/total/detail the worker reports, surfaced in /api/jobs);
  * honest terminal states (done / cancelled / error), the error message captured;
  * a registry so /api/jobs can enumerate every background job with no shadow state.

DB-writer workers open their OWN ``session_scope`` and commit per unit, so the writer gate
is taken+released per unit (never held across a network fetch or the whole run) — they join
the writer-arbitration set in /api/jobs. Network workers are still airplane-gated by their
endpoint up front. No score, local only.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from src.monitoring.secret_scrub import log_failure, record_text
from src.utils.interrupts import kept

_LOG = logging.getLogger("jobs.background")


class Framed(str):
    """An English progress line that also carries its keyed FRAME and values.

    Everywhere a plain ``str`` goes it IS one -- the English sentence, unchanged -- so a
    caller, a log line or a test double that reads ``detail`` sees exactly what it saw
    before. ``set_progress`` also publishes the frame (``detail_i18n`` / ``detail_vars``
    in the status), which the task managers write in the UI language by the ``label_i18n``
    conventions of src/api/jobs.py: a number is formatted there, a value that is itself
    ``{"i18n": key, "vars": {...}}`` is written in the UI language too, and any other
    value is data (click-through B19, Q5/Q12). It rides INSIDE the string on purpose:
    ``set_progress``'s signature is pinned by the test doubles of a dozen workers, and a
    new keyword there would make each of them a context that cannot exist.
    """

    i18n: str
    vars: dict

    def __new__(cls, text: str, frame: str, **values: Any) -> Framed:
        s = super().__new__(cls, text)
        s.i18n = frame
        s.vars = values
        return s


class JobContext:
    """Handed to the worker: cooperative stop + progress reporting (thread-safe)."""

    def __init__(self, job: BackgroundJob) -> None:
        self._job = job

    @property
    def yielding(self) -> bool:
        """True once a committing restore asked this job to step aside (R659): the worker stops at its next safe point and reports a yield,
        not a cancel. Only a ``stops_for_restore`` job is ever asked."""
        return self._job._yield.is_set()

    @property
    def stopping(self) -> bool:
        """True once cancel() was called — the worker should stop at the next safe point. For a job that pauses for an import
        (``resume_after_import``, row 1110) also once an import asked it to step aside: its worker stops at the same safe point it
        stops at for a cancel, and the job ends ``paused``, never ``cancelled`` (:meth:`BackgroundJob._run`)."""
        job = self._job
        return job._stop.is_set() or (job.pauses_for_import and job._yield.is_set())

    @property
    def pausing_for_import(self) -> bool:
        """Row 1110: stopping because an import asked this app-started run to step aside (not the operator's Cancel)."""
        job = self._job
        return bool(job.pauses_for_import and job._yield.is_set() and not job._stop.is_set())

    @contextmanager
    def parked_while_held(self) -> Iterator[None]:
        """Row 1110: mark this job as parked while an exclusive window holds the machine. Enter it only after reading that a window holds
        the machine, and write nothing inside it; the mark is cleared on the way out, before the worker writes again."""
        try:
            self._job._parked.set()
            yield
        finally:
            self._job._parked.clear()

    def set_progress(
        self, *, done: int | None = None, total: int | None = None, detail: str | None = None
    ) -> None:
        with self._job._lock:
            if done is not None:
                self._job._done = int(done)
            if total is not None:
                self._job._total = int(total)
            if detail is not None:
                self._job._detail = str(detail)
                # A new line replaces its frame too: a frame left from the previous line
                # would write the OLD sentence in every language but English.
                self._job._detail_frame = (
                    {"i18n": detail.i18n, "vars": dict(detail.vars)}
                    if isinstance(detail, Framed) else None
                )

    def set_metrics(self, metrics: dict | None) -> None:
        """Publish the worker's own MEASUREMENTS into the live status (2026-09-21, F3).

        ``done``/``total``/``detail`` answer *how far*; this answers *what it is
        spending the time on* -- the phase split a long writer job already computes
        internally and, until now, could only report in its final ``result``. A drain
        that runs for days is exactly the job whose measurements are worthless at the
        end and decisive while it runs.

        REPORT-ONLY, and never load-bearing: a replaced dict (not merged), copied on
        the way in so a worker that keeps mutating its own accumulator cannot publish a
        half-updated read, and ``None`` clears it. Nothing here may change the worker's
        control flow.
        """
        with self._job._lock:
            self._job._metrics = dict(metrics) if metrics else None


def _job_secrets(kwargs: dict[str, Any]) -> tuple[str, ...]:
    """The strings a job was started with that are secrets, found by the NAME they are passed under: the convention of
    ``src/safety/scrub.py`` (a key that holds ``passphrase``, ``password``, ``secret``, ``token``, ``api_key`` and the rest of
    ``SECRET_KEY_FRAGMENTS``), which is how a route hands one over (``passphrase=body.passphrase``, ``**body.model_dump()``,
    a mailbox's ``password``). The held passphrases are not among them: ``scrubbed`` and ``log_failure`` take those out
    themselves. Only the top level is read, and only a string is a secret here.

    Imported when a job fails: ``src.safety`` pulls the whole backup stack in, and a module every job imports stays light."""
    from src.safety.scrub import SECRET_KEY_FRAGMENTS

    return tuple(
        dict.fromkeys(
            value
            for key, value in kwargs.items()
            if isinstance(key, str) and isinstance(value, str) and value and any(f in key.lower() for f in SECRET_KEY_FRAGMENTS)
        )
    )


def _swapping_words(exc: BaseException) -> str | None:
    """Row 264: the fixed words when ``exc`` is, or was raised from, a separate store's switch for its rebuilt copy
    (``versioned.store.LaneSwapping``), else None. The chain is walked by ``__cause__``/``__context__`` only, at most eight links, and no
    text is read. Never raises.

    STATED TRADE-OFF: a ``__context__`` link counts (a worker that re-raises its own error while handling the refusal is still a
    refusal), so a worker that caught the refusal, fell back, and then failed INSIDE that ``except`` for an unrelated reason is recorded
    as the switch too. ``raise ... from None`` opts out, as it does for a printed traceback."""
    try:
        from src.versioned.store import SWAPPING_WORDS, LaneSwapping

        cur: BaseException | None = exc
        for _ in range(8):
            if cur is None:
                return None
            if isinstance(cur, LaneSwapping):
                return SWAPPING_WORDS
            # Python's own rule for a traceback: ``__context__`` only when not suppressed (``raise ... from None``)
            cur = cur.__cause__ if cur.__cause__ is not None else (None if cur.__suppress_context__ else cur.__context__)
    except Exception:  # noqa: BLE001 - not known to be a switch: the ordinary record
        return None
    return None


class BackgroundJob:
    """One named background job kind (a process-lifetime singleton per kind)."""

    def __init__(
        self,
        kind: str,
        label: str,
        worker: Callable[..., Any],
        *,
        is_writer: bool = False,
        cancellable: bool = False,
        stops_for_restore: bool = False,
        resume_after_import: Callable[[], Any] | None = None,
        parks_for_window: bool = False,
        paused_detail: str | None = None,
    ) -> None:
        self.kind = kind
        self.label = label
        self._worker = worker
        self.is_writer = is_writer
        # ``stops_for_restore`` (R659): stopping this job loses nothing (it resumes from a durable mark), so a committing restore STOPS it
        # (``stop_jobs_for_restore``) instead of refusing; one still running when the bounded wait ends is named like any other writer. A
        # restore that then refuses starts it again at once (``start_jobs_after_refusal``), and one that goes ahead leaves it to the import's
        # own hand-off. Requires ``cancellable=True``, and a job that starts with no arguments (it is started again with none).
        self.stops_for_restore = stops_for_restore and cancellable
        # HONESTY (no theater): only advertise a Cancel affordance when the worker actually
        # checks ctx.stopping and stops early. A worker that wraps an OPAQUE library call
        # (apply_source_types / backfill_baseline_tags loop internally, take no ctx) cannot
        # be interrupted mid-pass — for those cancellable=False, so /api/jobs offers no
        # cancel button and a completed run is NEVER mislabelled 'cancelled'.
        self.cancellable = cancellable
        # ``resume_after_import`` (row 1110): a job the APP starts by itself that resumes from a durable mark. An import asks it to
        # stop at its next safe point (``pause_jobs_for_import``; its worker reads ``ctx.stopping``, also when the operator has no
        # Cancel for it), holds its starts while it runs, and when it ends calls this, the job's own idempotent start-if-needed,
        # once. A run the OPERATOR started (``start_for_operator``) is never paused: the import waits for it. Exclusive with
        # ``stops_for_restore`` (the re-index drain, which the import restarts itself).
        self.resume_after_import = resume_after_import if not self.stops_for_restore else None
        # ``parks_for_window`` (row 1110): a writer that itself waits while an exclusive window holds the machine (the summary and
        # translation queue). An import holds that window for its whole run, so it never waits for such a job: one running when the
        # import is asked for refuses the start by name, before anything runs (``window_parking_writer_labels``).
        self.parks_for_window = bool(parks_for_window and is_writer)
        # The keyed line a run paused for an import shows (row 1110): by default it starts again when the import ends.
        self.paused_detail = paused_detail or PAUSED_FOR_IMPORT
        #: Row 1110: whether the run in flight is the operator's own (set by ``_start`` from its argument).
        self._by_operator = False
        self._lock = threading.RLock()
        self._stop = threading.Event()
        # Set by a committing restore (``stop_jobs_for_restore``, R659) on a ``stops_for_restore`` job: a request to step aside for the
        # import, NOT the operator's cancel, so the run ends as a yield ('done', the worker says it paused for the import), never as
        # 'cancelled'. Read by the worker through ``ctx.yielding``.
        self._yield = threading.Event()
        # Row 1110: set by the worker (``ctx.parked_while_held``) only AFTER it saw an exclusive window hold the machine and while it waits
        # for that window to close; cleared before it goes on. An import never WAITS for a parked job (it waits for the import's own
        # window): it refuses for it by name, as R659 did (``parked_writer_labels``).
        self._parked = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = "idle"  # idle | running | done | cancelled | paused (row 1110) | error
        self._error: str | None = None
        self._result: Any = None
        self._done = 0
        self._total = 0
        self._detail = ""
        self._detail_frame: dict | None = None
        self._metrics: dict | None = None
        self._started_at: float | None = None
        self._ended_at: float | None = None

    def _alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def pauses_for_import(self) -> bool:
        """An app-started run an import pauses and starts again (row 1110); False for a run the operator started."""
        return self.resume_after_import is not None and not self._by_operator

    def start_for_operator(self, **kwargs: Any) -> dict:
        """:meth:`start` for a button the operator pressed (row 1110): this run is never paused by an import (the import waits for it
        instead), and it is not held while an import runs."""
        return self._start_as(kwargs, by_operator=True)

    def start(self, **kwargs: Any) -> dict:
        """Spawn the worker on a daemon thread and return the initial status immediately.

        Raises RuntimeError if a run is already in flight (the caller maps it to 409 or
        returns the current status — a single job of a kind runs at a time)."""
        return self._start_as(kwargs, by_operator=False)

    def _start_as(self, kwargs: dict, *, by_operator: bool) -> dict:
        """:meth:`start`, told whose start it is (row 1110: an argument, never state on the shared job, so two starts on two threads
        cannot take each other's answer)."""
        refused: list[str] = []
        try:
            if self.resume_after_import is not None and not by_operator:
                # Row 1110: while an import runs, the boot's, the idle maintenance's and the retry loops' starts are held and made when
                # it ends. The check and the start under ONE hold of the import pause's lock, so a start that got in first is running
                # when the pause opens, and the pause then asks it to stop.
                stale: dict[str, tuple[int, bool]] = {}
                try:
                    with _IMPORT_PAUSE_LOCK:
                        resuming = _RESUMING.get()
                        if resuming is not None and (
                            stop_all_count() != resuming[0] or (self._stop.is_set() and not resuming[1])
                        ):
                            raise RuntimeError(f"the {self.kind} job is not started again: a shutdown, a wipe or a Cancel came since")
                        if _IMPORT_PAUSE["open"]:
                            if _an_import_holds():
                                _IMPORT_PAUSE["kinds"].setdefault(self.kind, _pause_mark(self))
                                raise StartHeldForRestore(f"an import is running; the {self.kind} job starts when it ends")
                            stale = _close_stale_pause_locked()
                        return self._start(kwargs, refused, by_operator=by_operator)
                finally:
                    if stale:
                        _resume_in_background(stale, but=self.kind)
            if not self.stops_for_restore:
                return self._start(kwargs, refused, by_operator=by_operator)
            # Row 383: a committing restore holds these starts from its first writer check to its end, so a drain started by the boot,
            # the Resume button or a hand-off cannot begin after the restore's last check and keep the swap waiting on its lease. The
            # check and the start under ONE hold of the restore's lock: a start that got in first is running when the restore opens its
            # hold, and the restore's own stop (``stop_jobs_for_restore``) then catches it.
            with _RESTORE_HOLD_LOCK:
                if _RESTORE_HOLDS[0]:
                    _DEFERRED_FOR_RESTORE.setdefault(self.kind, stop_all_count())
                    raise StartHeldForRestore(f"an import is being committed; the {self.kind} job starts when it ends")
                return self._start(kwargs, refused, by_operator=by_operator)
        except Exception:
            if refused:
                # A thread that could not be made: written once, here, for every caller of every kind, and after the job's lock is
                # released (a log handler can block, and ``status()`` readers wait on that lock). It carries the job's own ``error``
                # text, the class and a fixed note, and nothing of the exception's words: ``kwargs`` can hold a passphrase or a mailbox
                # password and this point has not read the job's secrets (``_job_secrets``). An interrupt (a ``BaseException``) and the
                # "already running" refusal leave ``refused`` empty and log nothing.
                with contextlib.suppress(Exception):
                    _LOG.warning("background job %s did not start: %s", self.kind, refused[0])
            raise

    def _start(self, kwargs: dict, refused: list[str], *, by_operator: bool = False) -> dict:
        with self._lock:
            if self._alive():
                raise RuntimeError(f"a {self.kind} job is already running")
            self._stop.clear()
            self._yield.clear()
            self._by_operator = bool(by_operator)  # row 1110: whose run this is
            self._state = "running"
            self._error = None
            self._result = None
            self._done = 0
            self._total = 0
            self._detail = ""
            self._detail_frame = None
            self._metrics = None
            self._started_at = time.time()
            self._ended_at = None
            ctx = JobContext(self)
            t = threading.Thread(
                target=self._run, args=(ctx, kwargs), name=f"bgjob-{self.kind}", daemon=True
            )
            self._thread = t
            try:
                t.start()
            except Exception as exc:
                # The worker never ran: leave no phantom "running" job (it would hold ``db_writers_busy`` for the life
                # of the process, and a caller that joins it would raise). Only an ``Exception`` says so: CPython catches
                # nothing else around the thread's creation, and an interrupt (a ``BaseException``) that lands while
                # ``start()`` waits for the new thread to report in leaves the OS thread created and about to run the
                # worker, with ``is_alive()`` still False. Marking that job "error" would let a second ``start()`` run a
                # second worker of the same kind beside it, so the job stays "running" and the interrupt propagates.
                self._thread = None
                self._state = "error"
                self._error = f"{type(exc).__name__}: could not start the worker thread"[:300]
                self._ended_at = time.time()
                refused.append(self._error)
                raise
        return self.status()

    def _run(self, ctx: JobContext, kwargs: dict) -> None:
        failure: Exception | None = None
        secrets: tuple[str, ...] | None = ()
        try:
            result = self._worker(ctx, **kwargs)
            with self._lock:
                self._result = result
                # Only a COOPERATIVELY-cancellable worker can end 'cancelled' (it broke on
                # ctx.stopping). An opaque worker always runs to completion -> 'done', so a
                # late cancel() never mislabels a finished-with-full-result run.
                if self.cancellable and self._stop.is_set():
                    self._state = "cancelled"
                elif self.pauses_for_import and self._yield.is_set():
                    # Row 1110: stopped at a safe point for an import, not by the operator; the import starts it again when it ends.
                    self._state = "paused"
                    self._detail = self.paused_detail
                    self._detail_frame = {"i18n": self.paused_detail, "vars": {}}
                else:
                    self._state = "done"
        except Exception as exc:  # noqa: BLE001 - a worker crash must not take the app down
            failure = exc
            # The error is shown in the task manager and /api/jobs, and an engine's error can quote the statement that held
            # the key: the text is scrubbed of every passphrase the process holds (``scrubbed`` takes those out itself) AND of
            # the secrets the job was started with (``_job_secrets``: a backup's passphrase, a mailbox's password), BEFORE the
            # cut, and withheld when it cannot be.
            name = type(exc).__name__
            swapping = _swapping_words(exc)
            try:
                secrets = _job_secrets(kwargs)
                # ``exception_text``: scrubbed, then cut, and the class and a fixed note when a ``UnicodeError`` is in the chain
                # or group (its text names a character and its offset, a piece of a key that no scrub knows).
                error = swapping or record_text(exc, *secrets, limit=300, typed=True)
            except Exception:  # noqa: BLE001 - the text could not be made or scrubbed: the class says what failed
                secrets = None
                error = f"{name}: its text is withheld"
            with self._lock:
                self._error = error
                self._state = "error"
        except BaseException as exc:
            # ``SystemExit`` (a library calling ``sys.exit``) or an interrupt ended the worker: the handler above does not see it, and a job
            # left "running" shows in the task manager as active, holds ``db_writers_busy`` for a writer, and is never finished. The class
            # only, never its words: a ``SystemExit`` carries the caller's own text, and the job's kwargs can carry a passphrase. Then it
            # goes on up, as it did.
            with self._lock:
                self._error = f"{type(exc).__name__}: its text is withheld"
                self._state = "error"
            _LOG.warning("background job %s ended by %s", self.kind, type(exc).__name__)
            raise
        finally:
            with self._lock:
                self._ended_at = time.time()
        if failure is not None and _swapping_words(failure):
            # Row 264: a refusal, not a crash: one line, no traceback (the job's error already says what happened).
            _LOG.info("background job %s met a store switch and stopped (%s)", self.kind, type(failure).__name__)
        elif failure is not None:
            # Written AFTER the handler, so that a record that cannot be written raises with no exception to chain: the thread's
            # excepthook prints what is raised and the exception it was raised while handling, as it made its message.
            self._log_failure(failure, secrets)

    def _log_failure(self, failure: Exception, secrets: tuple[str, ...] | None) -> None:
        """The failure as a WARNING with the secrets out of it, or, when they could not be read or the record could not be written,
        the exception's class and none of its words. Never raises: the job has already ended as an error."""
        try:
            if secrets is not None:
                log_failure(_LOG, f"background job {self.kind} failed", failure, *secrets, level=logging.WARNING)
                return
        except Exception:  # noqa: BLE001 - what is written instead is the class
            pass
        with contextlib.suppress(Exception):
            _LOG.warning(
                "background job %s failed (%s): its text is withheld, the scrub could not run",
                self.kind,
                type(failure).__name__,
            )

    def join(self, timeout: float | None = None) -> bool:
        """Wait for the worker thread to end (a caller that runs in a sequence needs the result before
        it goes on). ``True`` once no run is in flight, also when none ever started; ``False`` when
        ``timeout`` ran out first."""
        with self._lock:
            t = self._thread
        if t is None:
            return True
        t.join(timeout)
        return not t.is_alive()

    def cancel(self) -> None:
        """Ask the worker to stop at its next safe point (cooperative; never kills a thread).

        Under the job's lock, so a restart that checks for a Cancel and then starts (``_start_again``, R659) sees it or comes after it:
        ``_start`` clears this flag, and a Cancel landing between that check and that clear would otherwise be undone."""
        with self._lock:
            self._stop.set()

    def stop_requested(self) -> bool:
        """True once :meth:`cancel` was called on the run in flight (what its worker reads as ``ctx.stopping``)."""
        return self._stop.is_set()

    def status(self) -> dict:
        with self._lock:
            total = self._total
            done = self._done
            state = self._state
            prog = (
                {
                    "done": done,
                    "total": total,
                    "unit": "items",
                    "percent": round(100.0 * done / total, 1) if total else 0.0,
                }
                if total
                else None
            )
            return {
                "kind": self.kind,
                "label": self.label,
                "state": state,
                "running": state == "running",
                "cancellable": self.cancellable,
                "done": done,
                "total": total,
                "detail": self._detail or None,
                # ADDITIVE (click-through B19): the detail's keyed frame when the worker
                # published a Framed line, else None -- `detail` above is unchanged.
                "detail_i18n": self._detail_frame["i18n"] if (self._detail and self._detail_frame) else None,
                "detail_vars": dict(self._detail_frame["vars"]) if (self._detail and self._detail_frame) else None,
                # ADDITIVE (2026-09-21): the worker's own live measurements, or None.
                # Every key above and below is unchanged, so an existing reader of this
                # payload sees exactly what it saw before.
                "metrics": dict(self._metrics) if self._metrics else None,
                "progress": prog,
                "error": self._error,
                "result": self._result,
                "is_writer": self.is_writer,
                "started_at": self._started_at,
                "ended_at": self._ended_at,
            }


# ---- registry (so /api/jobs enumerates every background job, no shadow state) ---------- #

_REGISTRY: dict[str, BackgroundJob] = {}
_REG_LOCK = threading.Lock()


def register_job(job: BackgroundJob) -> BackgroundJob:
    """Register (or replace) a job kind and return it (call at module import)."""
    with _REG_LOCK:
        _REGISTRY[job.kind] = job
    return job


def get_job(kind: str) -> BackgroundJob | None:
    with _REG_LOCK:
        return _REGISTRY.get(kind)


def all_job_statuses() -> list[dict]:
    """Every registered background job's live status (for /api/jobs)."""
    with _REG_LOCK:
        jobs = list(_REGISTRY.values())
    return [j.status() for j in jobs]


#: How many times :func:`stop_all_jobs` has begun (each is a shutdown). A deferred start (the summary queue's kick retry) notes it
#: when it is scheduled and gives up when it moved, so it never starts a writer the shutdown's stop did not see (R689). A count,
#: not a flag, so an app started again in the same process (the tests' lifespans) needs no reset.
_STOP_ALL_SEQ = 0


def stop_all_count() -> int:
    """How many shutdowns have asked every job to stop so far."""
    return _STOP_ALL_SEQ


def stop_all_jobs(timeout: float) -> list[str]:
    """Ask every registered job that is running to stop, and wait for them all against ONE deadline (audit A-029).

    For the app's shutdown, which disposes the database engine next: a job still writing then holds a connection the disposal cannot
    close, so the log is not written back, and the process exit ends its unit (rolled back, never torn: every worker commits per unit).
    A cancellable job is asked to stop at its next safe point; a job that cannot be interrupted (``cancellable=False``) is NOT asked,
    since the flag would only make a late finish read as 'cancelled' (``_run`` keeps it 'done' anyway), and it is waited for within the
    same deadline. ``timeout`` is the whole wait, shared by every job, never ``timeout`` per job.

    Returns the KINDS still running when the deadline passed (empty when every job ended), in registry order. Kinds only: a job's
    kwargs can carry a passphrase. Never raises: a shutdown step must not stop the steps after it."""
    global _STOP_ALL_SEQ
    _STOP_ALL_SEQ += 1
    try:
        with _REG_LOCK:
            jobs = list(_REGISTRY.values())
        running = []
        for job in jobs:
            try:
                if job._alive():
                    running.append(job)
                    if job.cancellable:
                        job.cancel()
            except Exception:  # noqa: BLE001 - one job's state never hides the others
                running.append(job)
        deadline = time.monotonic() + max(0.0, float(timeout))
        left: list[str] = []
        for job in running:
            try:
                if not job.join(max(0.0, deadline - time.monotonic())):
                    left.append(job.kind)
            except Exception:  # noqa: BLE001 - a job that cannot be joined is reported as still running
                left.append(job.kind)
        return left
    except Exception:  # noqa: BLE001 - never raises; an unreadable registry stops nothing and says so in the log
        with contextlib.suppress(Exception):
            _LOG.warning("background jobs: could not ask the running jobs to stop")
        return []


def running_writer_jobs(*, include_stoppable: bool = True) -> list[tuple[str, str]]:
    """The registered jobs that commit to the corpus (``is_writer``) and are running now, as ``(kind, label)`` in registry order (R659).

    THE ONE LIST: derived from the registry's own flags, never kept by hand, so a new writer kind is named the moment it registers. A job is
    named while its thread is alive, whatever window is open: only a job that has actually ended is left out. Kinds and labels only (a job's
    kwargs can hold a passphrase). A job whose state cannot be read is named: naming a job that was idle costs a retry, leaving out one
    that writes costs its rows. ``include_stoppable=False`` leaves out the jobs a restore stops for itself (``stops_for_restore``, and
    the app-started jobs an import pauses, ``pauses_for_import``, row 1110): what the
    restore would still refuse for, read without stopping anything (the import page's question before it starts)."""
    with _REG_LOCK:
        # kept(): a filtered comprehension under the lock is a loop whose back-edge an interrupt can land on (src/utils/interrupts.py)
        jobs = kept(
            list(_REGISTRY.values()),
            lambda j: include_stoppable or not (getattr(j, "stops_for_restore", False) or getattr(j, "pauses_for_import", False)),
        )
    return [pair for pair in (_writer_pair(job) for job in jobs) if pair is not None]


def _writer_pair(job: BackgroundJob) -> tuple[str, str] | None:
    try:
        if not job.is_writer or not job._alive():
            return None
    except Exception:  # noqa: BLE001 - unreadable state: named, see running_writer_jobs
        pass
    return (str(job.kind), str(job.label))


def stop_jobs_for_restore(timeout: float, *, should_stop: Callable[[], bool] | None = None) -> list[str]:
    """Ask every running job flagged ``stops_for_restore`` to stop, and wait for them against ONE deadline (R659). Returns EVERY kind asked.

    For a committing restore, before it decides whether to refuse: such a job resumes from its own durable mark and the restore path starts
    it again afterwards, so stopping it costs a pause, where refusing would cost the operator the import. A job still running when the wait
    ends has its ask WITHDRAWN (the restore then names it and refuses): left standing, the ask would stop it at its next safe point for an
    import that never happens, and nothing would start it again. It is returned all the same, because it may have reached its safe point
    between the wait and the withdrawal; starting it again is a no-op while it still runs. Never raises."""
    asked: list[BackgroundJob] = []
    try:
        # kept() and the guard-clause loop below: a loop that ends in a bare ``if`` inside a ``with``/``try`` leaves its back-edge where an
        # interrupt skips the cleanup (src/utils/interrupts.py); this is reachable from a main-thread release check
        with _REG_LOCK:
            jobs = kept(list(_REGISTRY.values()), lambda j: j.stops_for_restore and j.is_writer)
        asked = kept(jobs, _ask_to_stop)
        with _REG_LOCK:
            for j in asked:  # the shutdown count when the restore stopped it: a later shutdown is never undone by a restart
                _STOPS_SEEN_AT_YIELD[j.kind] = stop_all_count()
        deadline = time.monotonic() + max(0.0, float(timeout))
        for j in asked:  # row 1110: an import run's join watches its Stop, and its ask stands while the run is there to restart it
            if _joined(j, deadline, should_stop) or should_stop is not None:
                continue
            j._yield.clear()
    except Exception:  # noqa: BLE001 - the restore then names whatever still runs
        pass
    return [j.kind for j in asked]


def start_jobs_after_refusal(kinds: list[str]) -> list[str]:
    """Start again the jobs a restore stopped (``stop_jobs_for_restore``) when that restore then refused (R659): nothing else would, and the
    task manager would show a stop the operator never asked for. With no arguments, as a ``stops_for_restore`` job is started. Returns the
    kinds started; never raises (one that cannot start stays stopped, its durable mark intact, and its own Resume still works)."""
    started: list[str] = []
    for kind in kinds:
        if _start_again(kind):
            started.append(kind)
    return started


#: For each kind a restore stopped, :func:`stop_all_count` at that moment (read by :func:`_start_again`).
_STOPS_SEEN_AT_YIELD: dict[str, int] = {}
#: How long a restart waits for a stopped job's thread to finish its own way out (its ``finally``) before deciding it still runs.
_RESTART_JOIN_S = 2.0


def _start_again(kind: str) -> bool:
    try:
        with _REG_LOCK:
            job = _REGISTRY.get(kind)
            seen = _STOPS_SEEN_AT_YIELD.pop(kind, None)
        if job is None or not job.stops_for_restore:
            return False
        # A job that met the yield late may still be in its own ``finally``: give it a moment, or the start below would find it
        # alive, be refused as "already running", and leave it ended as paused for an import that never happened.
        if job._alive():
            job.join(_RESTART_JOIN_S)
        refused: list[str] = []
        # The restore hold's lock first, then the job's (the order ``start()`` takes them): a committing restore that holds these starts
        # (row 383) also holds this restart, so one restore ending cannot start the drain under another that is past its last check.
        with _RESTORE_HOLD_LOCK, job._lock:  # the check and the start under ONE hold, so a Cancel pressed in between is never overridden
            if job._state == "cancelled" or job._stop.is_set():  # a Cancel pressed after the yield ended leaves the state 'done'
                return False
            if seen is None or stop_all_count() != seen:  # the app began shutting down since the stop: never start a writer then
                return False
            if job._alive():  # still running (it never yielded): nothing to start
                return False
            if _RESTORE_HOLDS[0]:  # made when that restore ends, as a start asked for during it is
                _DEFERRED_FOR_RESTORE.setdefault(kind, seen)
                return False
            try:
                job._start({}, refused)
            except Exception:  # noqa: BLE001 - the thread could not be made; logged below, after the lock, as start() does
                pass
            else:
                return True
        if refused:
            with contextlib.suppress(Exception):
                _LOG.warning("background job %s did not start: %s", job.kind, refused[0])
        return False
    except Exception:  # noqa: BLE001 - never raised
        return False


class StartHeldForRestore(RuntimeError):
    """A ``stops_for_restore`` job asked to start while a committing restore holds such starts (row 383). A ``RuntimeError``, as the
    "already running" refusal is, so every caller that treats a refused start as "not started now" keeps doing so. The start is not
    lost: the restore starts the job when it ends (:func:`release_restore_hold`)."""


#: Row 383: how many committing restores hold the starts of ``stops_for_restore`` jobs (a one-item list, so the lock guards a value
#: and not a rebinding), and for each kind whose start was held, :func:`stop_all_count` at that moment.
_RESTORE_HOLD_LOCK = threading.Lock()
_RESTORE_HOLDS: list[int] = [0]
_DEFERRED_FOR_RESTORE: dict[str, int] = {}


def hold_starts_for_restore() -> None:
    """Open a committing restore's hold (row 383): until :func:`release_restore_hold`, ``start()`` on a ``stops_for_restore`` job does
    not start it and remembers the ask. Opened BEFORE the restore's first writer check, so a drain started earlier is running and is
    stopped by that check, and one asked for later waits for the restore instead of holding its lease through the swap."""
    with _RESTORE_HOLD_LOCK:
        _RESTORE_HOLDS[0] += 1


def restore_hold_open() -> bool:
    """Is a committing restore's hold open now (row 383)? For a writer that is not ``stops_for_restore`` and must still stay out
    of a restore's way (row 567's keyword-index retry). Never raises."""
    try:
        with _RESTORE_HOLD_LOCK:
            return bool(_RESTORE_HOLDS[0])
    except Exception:  # noqa: BLE001
        return True


def start_unless_restore_held(job: BackgroundJob, *, stop_seq: int | None = None, **kwargs: Any) -> str:
    """Start ``job`` unless a committing restore's hold is open or a shutdown asked every job to stop since ``stop_seq``: the check
    and the start under ONE hold of the restore's lock, so a restore cannot open its hold between them (row 567, lane D's read).
    Returns ``started``, ``restore`` or ``stopped``; a refusal of ``start`` itself raises as ``start`` does. Only for a job that
    is not ``stops_for_restore``: that one's own ``start`` takes the same lock, and holds itself."""
    if job.stops_for_restore:
        raise ValueError(f"{job.kind} holds itself for a restore; call start()")
    with _RESTORE_HOLD_LOCK:
        if _RESTORE_HOLDS[0]:
            return "restore"
        if stop_seq is not None and stop_all_count() != stop_seq:
            return "stopped"
        job.start(**kwargs)
        return "started"


def release_restore_hold() -> dict[str, int]:
    """Close one committing restore's hold. When it was the last, returns the kinds whose start it held, each with the shutdown count
    when it was asked (and forgets them), for :func:`start_held_jobs` or for dropping; otherwise an empty dict. Never raises."""
    try:
        with _RESTORE_HOLD_LOCK:
            _RESTORE_HOLDS[0] = max(0, _RESTORE_HOLDS[0] - 1)
            if _RESTORE_HOLDS[0]:
                return {}
            held = dict(_DEFERRED_FOR_RESTORE)
            _DEFERRED_FOR_RESTORE.clear()
        return held
    except Exception:  # noqa: BLE001 - never raises; a held start that is lost keeps its own Resume
        return {}


def start_held_jobs(held: dict[str, int]) -> list[str]:
    """Start the jobs whose start a committing restore held (row 383), once its hold is released. Unlike a restart after a yield, a held
    start is a fresh ask (nothing was running to cancel), so an earlier cancel does not drop it; a shutdown begun since the ask does,
    and a job already running is left alone. Goes through ``start()``, so a hold another restore has opened since holds it again.
    Returns the kinds started; never raises."""
    started: list[str] = []
    for kind in sorted(held):
        try:
            with _REG_LOCK:
                job = _REGISTRY.get(kind)
            if job is None or stop_all_count() != held[kind]:
                continue
            job.start()
        except Exception:  # noqa: BLE001 - already running, held again, or no thread: its own Resume still works
            continue
        started.append(kind)
    return started


# ---- the import pause (row 1110) ---------------------------------------------------------------------------------------- #
#
# The user's ask (2026-12-18): an import must not fail because background work runs; the background work steps aside and comes back.
# The jobs the APP starts by itself and that resume from a durable mark (``resume_after_import``) are asked to stop at their next safe
# point when a committing restore checks for writers (``src.backup.merge.refuse_while_writer_jobs_run``); while the import runs, their
# starts are held; when it ends -- done, refused, failed, stopped -- each is started again by its own start-if-needed, once.
#
# A FLAG WITH AN OWNER, NOT A COUNT: restores into one data folder never overlap (R907). An import queue run owns the pause for its whole
# run and only its own end closes it (a run that starts while the previous one still leaves its window takes it over, so the old run's
# end closes nothing of the new one's); a restore asked for directly closes it in its own ``finally`` unless a run owns it. Process
# memory only: a crash or a restart forgets it, and the boot starts these jobs again as it always did.

#: The detail a paused job shows in the task manager (a locale key, translated x12).
PAUSED_FOR_IMPORT = "Paused while an import runs; it starts again when the import ends."
#: Row 1110: the line for a job the import does not start again itself (the AI language detection: its next collection pass does).
PAUSED_UNTIL_NEXT_PASS = "Paused while an import runs; it starts again with the next collection pass after the import."

_IMPORT_PAUSE_LOCK = threading.Lock()
#: Row 1110: set while ``_resume_one`` calls a job's start-if-needed: the pause's mark, read again at the start itself.
_RESUMING: contextvars.ContextVar[tuple[int, bool] | None] = contextvars.ContextVar("oo_resuming_after_import", default=None)
#: ``open``: an import's pause stands. ``owner``: the import queue run's thread that owns it (None: a restore asked for directly).
#: ``kinds``: every kind it paused or whose start it held, with its mark (:func:`_pause_mark`).
_IMPORT_PAUSE: dict[str, Any] = {"open": False, "owner": None, "released": False, "kinds": {}}


def _pause_mark(job: BackgroundJob) -> tuple[int, bool]:
    """What a pause records for a kind: :func:`stop_all_count` now, and whether the job's Cancel was already set (an old Cancel then
    never drops the start the import held; only a Cancel pressed while the import ran does)."""
    try:
        cancelled = bool(job._stop.is_set())
    except Exception:  # noqa: BLE001
        cancelled = False
    return (stop_all_count(), cancelled)


def parked_writer_labels() -> list[str]:
    """Row 1110: the labels of the running writer jobs parked while an exclusive window holds the machine (``ctx.parked_while_held``: the
    summary and translation queue). Such a job waits for the window, which an import holds for its whole run, so the import must never
    wait for it: it refuses for it by name, as R659 did, and the job goes on when the window closes. Never raises."""
    try:
        with _REG_LOCK:
            jobs = list(_REGISTRY.values())
        return [str(j.label) for j in kept(jobs, _is_parked_writer)]
    except Exception:  # noqa: BLE001 - unreadable: every writer is named, so the import refuses rather than waits for ever
        return ["a background job"]


def window_parking_writer_labels() -> list[str]:
    """Row 1110: the labels of the running writer jobs that park while an exclusive window holds the machine (``parks_for_window``),
    parked yet or not: an import asked for now would open that window and then refuse for them by name mid-run, so it refuses its
    start instead. Never raises; unreadable names every such job kind."""
    try:
        with _REG_LOCK:
            jobs = list(_REGISTRY.values())
        return [str(j.label) for j in kept(jobs, _runs_and_parks_for_window)]
    except Exception:  # noqa: BLE001 - unreadable: refuse the start rather than fail mid-run
        return ["a background job"]


def _runs_and_parks_for_window(job: BackgroundJob) -> bool:
    try:
        return bool(job.parks_for_window and job._alive())
    except Exception:  # noqa: BLE001 - unreadable reads as running: a refusal at the start, never a failure mid-run
        return bool(getattr(job, "parks_for_window", False))


def _is_parked_writer(job: BackgroundJob) -> bool:
    try:
        return bool(job.is_writer and job._alive() and job._parked.is_set())
    except Exception:  # noqa: BLE001 - unreadable reads as parked: a refusal, never a wait that cannot end
        return True


def _an_import_holds() -> bool:
    """Does an import still hold this data folder: the live thread of the queue run that owns the pause, the restore claim (R907, every
    committing restore takes it) or an exclusive window? Unreadable reads as held. The safety net under the import's own end (row 1110):
    a pause whose import is gone, by a path that never reached its ``finally``, is closed by the next start that meets it instead of
    holding these jobs for the life of the process. Callers hold ``_IMPORT_PAUSE_LOCK``."""
    try:
        owner = _IMPORT_PAUSE.get("owner")
        if owner is not None and owner.is_alive():
            return True
        from src.backup import restore_claim
        from src.scheduler.runner import exclusive_window_open

        return bool(restore_claim.held() or exclusive_window_open())
    except Exception:  # noqa: BLE001
        return True


def an_import_holds() -> bool:
    """``_an_import_holds`` for a job that asks while it runs, or before it starts (it must not go on beside an import)."""
    with _IMPORT_PAUSE_LOCK:
        return _an_import_holds()


def _close_stale_pause_locked() -> dict[str, tuple[int, bool]]:
    """Under ``_IMPORT_PAUSE_LOCK``: close a pause whose import is gone and hand back what it paused or held."""
    kinds = dict(_IMPORT_PAUSE["kinds"])
    _IMPORT_PAUSE["open"] = False
    _IMPORT_PAUSE["owner"] = None
    _IMPORT_PAUSE["released"] = False
    _IMPORT_PAUSE["kinds"].clear()
    with contextlib.suppress(Exception):
        _LOG.warning("an import pause outlived its import; the jobs it held start again now")
    return kinds


def _resume_in_background(kinds: dict[str, tuple[int, bool]], *, but: str = "") -> None:
    """Start again, on a thread of their own, the kinds a stale pause held (never in the caller's start, which holds a job's lock)."""

    def _go() -> None:
        for kind in sorted(kinds):
            if kind != but:
                _resume_one(kind, kinds[kind])

    with contextlib.suppress(Exception):
        threading.Thread(target=_go, name="bgjob-resume-after-import", daemon=True).start()


def import_pause_open() -> bool:
    """Is an import's pause standing now (row 1110)? Never raises (unreadable reads as open: a start then waits, never a writer on a
    guess)."""
    try:
        with _IMPORT_PAUSE_LOCK:
            return bool(_IMPORT_PAUSE["open"])
    except Exception:  # noqa: BLE001
        return True


def note_stood_aside_for_import(kind: str) -> None:
    """A ``pauses_for_import`` job ended ON ITS OWN because an import holds the machine (row 1110): while the import's pause stands,
    its kind is recorded, so the import's end starts it again with the ones it asked. Outside a pause, nothing. Never raises."""
    with contextlib.suppress(Exception), _IMPORT_PAUSE_LOCK:
        if _IMPORT_PAUSE["open"]:
            _IMPORT_PAUSE["kinds"].setdefault(kind, (stop_all_count(), False))


def pause_jobs_for_import(
    timeout: float, *, owner: threading.Thread | None = None, should_stop: Callable[[], bool] | None = None
) -> list[str]:
    """Open the import pause and ask every running ``pauses_for_import`` job to stop at its next safe point; wait for them against ONE
    deadline. Returns the kinds asked. Never kills, never raises.

    ``owner``: the import queue run's thread, which then owns the pause (only its own end closes it; a run that starts while an earlier
    one is still leaving its window takes the pause over). A restore asked for directly passes none and leaves a run's ownership alone.
    ``should_stop`` (a run that waits): the wait ends early when it answers True, and the ask of a job still running STANDS, so the job
    stops at its next safe point while the run waits for it. Without it (a restore that will refuse), a job still running when the wait
    ends has its ask WITHDRAWN, so it is never left to stop later for an import that went away; its kind stays recorded, so the end of
    the import makes its start-if-needed, which finds it running and does nothing."""
    asked: list[BackgroundJob] = []
    try:
        with _REG_LOCK:
            jobs = kept(list(_REGISTRY.values()), lambda j: j.resume_after_import is not None)
        with _IMPORT_PAUSE_LOCK:  # opened BEFORE the asks: a start between two asks is held, not run under the import
            if owner is not None or _IMPORT_PAUSE.get("released"):
                # A run takes the pause; so does a restore that comes after a run gave back its claim (the run's end then closes
                # nothing of it, and the restore's own end closes it).
                _IMPORT_PAUSE["owner"] = owner
                _IMPORT_PAUSE["released"] = False
            _IMPORT_PAUSE["open"] = True
            # Whose run it is read here, under the pause's lock that every app start takes: a start that got in first is asked.
            asked = kept(jobs, _ask_app_run_to_stop)
            for j in asked:
                _IMPORT_PAUSE["kinds"].setdefault(j.kind, _pause_mark(j))
        deadline = time.monotonic() + max(0.0, float(timeout))
        for j in asked:  # guard-clause form: the last statement is not a bare ``if`` (src/utils/interrupts.py)
            if _joined(j, deadline, should_stop) or should_stop is not None:
                continue
            j._yield.clear()
    except Exception:  # noqa: BLE001 - the caller then names whatever still runs
        pass
    return [j.kind for j in asked]


def release_import_pause(owner: threading.Thread) -> None:
    """Row 1110: the queue run ``owner`` gave back its restore claim (its last restore is over). The pause stays open until the run's end
    (the jobs start again after the re-index drain's start), but a restore that comes in the meantime takes it over. Never raises."""
    with contextlib.suppress(Exception), _IMPORT_PAUSE_LOCK:
        if _IMPORT_PAUSE.get("owner") is owner:
            _IMPORT_PAUSE["released"] = True


def resume_jobs_after_import(owner: threading.Thread | None = None) -> list[str]:
    """Close the import pause and start again every kind it paused or held, through the job's own start-if-needed (row 1110). A kind is
    skipped when a shutdown (or a wipe: ``stop_all_jobs``) began since, or when the operator cancelled the job since. Returns the kinds
    whose start-if-needed was called. Idempotent (a closed pause does nothing); never raises: a job that cannot start stays stopped,
    its durable mark intact, and the boot or the idle maintenance starts it later.

    ``owner``: closes only the pause that run owns. Without one (a restore asked for directly) a pause a queue run owns is left alone:
    that run's end closes it."""
    try:
        with _IMPORT_PAUSE_LOCK:
            if not _IMPORT_PAUSE["open"] and not _IMPORT_PAUSE["kinds"]:
                if owner is not None and _IMPORT_PAUSE.get("owner") is owner:
                    _IMPORT_PAUSE["owner"] = None
                    _IMPORT_PAUSE["released"] = False
                return []
            if _IMPORT_PAUSE.get("owner") is not owner:
                return []
            _IMPORT_PAUSE["open"] = False
            _IMPORT_PAUSE["owner"] = None
            _IMPORT_PAUSE["released"] = False
            kinds = dict(_IMPORT_PAUSE["kinds"])
            _IMPORT_PAUSE["kinds"].clear()
    except Exception:  # noqa: BLE001
        return []
    resumed: list[str] = []
    for kind in sorted(kinds):
        if _resume_one(kind, kinds[kind]):
            resumed.append(kind)
    return resumed


def _resume_one(kind: str, mark: tuple[int, bool]) -> bool:
    try:
        seq, cancelled_then = mark
        with _REG_LOCK:
            job = _REGISTRY.get(kind)
        if job is None or job.resume_after_import is None or stop_all_count() != seq:
            return False
        if job._stop.is_set() and not cancelled_then:  # the operator's Cancel while the import ran: their decision stands
            return False
        if job._alive() and job._by_operator:
            # The operator started it during the import (never paused, never asked): it runs on, nothing to start; never joined (it
            # is not about to end) and never restarted after (their Cancel, if any, stands).
            return False
        if job._alive():
            # Still running: its ask is withdrawn, so a job that had not reached its safe point goes on; one that met the ask late and
            # is in its own ``finally`` is let end first, or the start below would find it running.
            job._yield.clear()
            job.join(_RESTART_JOIN_S)
        # Asked again at the start itself, under the pause's lock (``_start_as``): a shutdown, a wipe or a Cancel since is never undone.
        token = _RESUMING.set(mark)
        try:
            job.resume_after_import()
        finally:
            _RESUMING.reset(token)
        return True
    except Exception as exc:  # noqa: BLE001 - never raised: the boot or the idle maintenance starts it later
        with contextlib.suppress(Exception):
            _LOG.warning("background job %s was not started again after the import (%s)", kind, type(exc).__name__)
        return False


def _ask_app_run_to_stop(job: BackgroundJob) -> bool:
    try:
        return bool(job.pauses_for_import) and _ask_to_stop(job)
    except Exception:  # noqa: BLE001 - not asked: named by the writer check if it runs
        return False


def _ask_to_stop(job: BackgroundJob) -> bool:
    try:
        if job._alive():
            job._yield.set()  # a yield for the import, never the operator's cancel (the task manager would show a stop nobody asked for)
            return True
    except Exception:  # noqa: BLE001 - not asked: named by the refusal if it runs
        pass
    return False


def _joined(job: BackgroundJob, deadline: float, should_stop: Callable[[], bool] | None = None) -> bool:
    """Wait for ``job`` until ``deadline``, in short steps when ``should_stop`` is given (a Stop, a shutdown or a wipe then ends the wait
    at once). True when it ended."""
    try:
        if should_stop is None:
            return job.join(max(0.0, deadline - time.monotonic()))
        ended = over = False
        while not (ended or over):  # the last statement is an assignment, never a bare ``if`` (src/utils/interrupts.py)
            left = deadline - time.monotonic()
            ended = job.join(max(0.0, min(left, _JOIN_STEP_S)))
            over = left <= _JOIN_STEP_S or _stop_asked(should_stop)
        return ended
    except Exception:  # noqa: BLE001 - not known to have stopped
        return False


def _stop_asked(should_stop: Callable[[], bool]) -> bool:
    try:
        return bool(should_stop())
    except Exception:  # noqa: BLE001 - an unreadable Stop ends the wait
        return True


#: Row 1110: how often a waiting import's join looks at its Stop.
_JOIN_STEP_S = 0.25


def running_job_threads() -> list[tuple[threading.Thread, str]]:
    """The threads of the registered jobs still running, each with its kind (never its kwargs: they can carry a passphrase).

    For the shutdown: the jobs :func:`stop_all_jobs` gave up on are named to the database's refusal
    (:mod:`src.database.after_shutdown`, R689), so they cannot write after the engine is disposed. Never raises."""
    out: list[tuple[threading.Thread, str]] = []
    try:
        with _REG_LOCK:
            jobs = list(_REGISTRY.values())
        for job in jobs:
            t = job._thread
            if t is not None and t.is_alive():
                out.append((t, job.kind))
    except Exception:  # noqa: BLE001 - a shutdown step never raises
        return out
    return out


def _reset_registry_for_tests() -> None:
    with _REG_LOCK:
        _REGISTRY.clear()
        _STOPS_SEEN_AT_YIELD.clear()
    with _RESTORE_HOLD_LOCK:
        _RESTORE_HOLDS[0] = 0
        _DEFERRED_FOR_RESTORE.clear()
    with _IMPORT_PAUSE_LOCK:
        _IMPORT_PAUSE["open"] = False
        _IMPORT_PAUSE["owner"] = None
        _IMPORT_PAUSE["released"] = False
        _IMPORT_PAUSE["kinds"].clear()
