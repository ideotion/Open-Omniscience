"""
Between-pass hygiene: release per-pass memory so a marathon run stays flat.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Why this exists (P0.3, field event 2026-07-09): the app died by kernel OOM at
RSS 10,599 MB on a ~10,237 MB VM, 21.6 hours into ONE continuous crawl pass.
Memory accumulates ACROSS a pass — extractor/library caches, allocator arenas
fragmented by 50 worker threads churning multi-MB HTML strings, per-pass host
state — and nothing ever handed it back. Pass recycling (src/scheduler/runner)
bounds how long a pass may accumulate; THIS module is the release step that
runs between passes:

  * ``trafilatura``'s documented ``reset_caches()`` — the library's own lever
    for long-running processes (clears its internal LRU caches).
  * ``gc.collect()`` — collect reference cycles the pass created.
  * glibc ``malloc_trim(0)`` (Linux only, env-gated) — return freed arena
    memory to the OS. With many worker threads, per-thread arenas hold freed
    pages indefinitely; trim is the documented way to give them back.

Every step is measured (RSS before/after via psutil) and logged — never a
guessed effect — and everything is best-effort: a hygiene fault must never
break the pass that just succeeded. ``OO_PASS_HYGIENE=0`` disables the whole
step; ``OO_PASS_MALLOC_TRIM=0`` disables just the trim.
"""

from __future__ import annotations

import contextvars
import gc
import logging
import os
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

# Module level, not lazy inside checkpoint_wal: an ``except WriteGateBusy``
# clause is evaluated when an exception propagates, so a name bound by an import
# INSIDE the try would be unbound for any failure raised before that line --
# turning a real error into a NameError from the handler.
from src.database.writer import WriteGateBusy
from src.monitoring import storage_events
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger("scheduler.hygiene")


def hygiene_enabled() -> bool:
    return os.getenv("OO_PASS_HYGIENE", "1") != "0"


def _rss_mb() -> float | None:
    """Process RSS in MiB via psutil, or None (never a fabricated number)."""
    try:
        import psutil

        return round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
    except Exception:  # noqa: BLE001 - instrumentation is best-effort
        return None


def _is_glibc() -> bool:
    """Whether this process runs on glibc, the one allocator ``malloc_trim`` belongs to (row 1114): musl and the others
    have no such call, and loading ``libc.so.6`` there is not this process's allocator. ``confstr`` answers only on glibc
    and reads nothing from disk."""
    try:
        return bool(os.confstr("CS_GNU_LIBC_VERSION"))
    except (AttributeError, ValueError, OSError):
        return False


def _trim_possible() -> bool:
    """Whether ``malloc_trim`` can be called here: Linux on glibc, not turned off by ``OO_PASS_MALLOC_TRIM=0``."""
    if os.getenv("OO_PASS_MALLOC_TRIM", "1") == "0":
        return False
    return sys.platform.startswith("linux") and _is_glibc()


def _malloc_trim() -> bool:
    """glibc malloc_trim(0): return freed arena memory to the OS (Linux only).

    Returns True when the call was made (its own return value only says whether
    any memory was released; we log the measured RSS delta instead).
    """
    if not _trim_possible():
        return False
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
        return True
    except Exception:  # noqa: BLE001 - trim is an optimisation, never required
        return False


#: Row 1114: whether a burst's trim is running, and the burst that ended while it ran. No timer and no extra thread: a
#: burst that ends while another burst's trim runs leaves a note, and the running trim walks the arenas once more when it
#: is done, so what the later burst freed is given back too. Bursts last seconds to minutes; one trim runs at a time, so trims cannot pile up.
_burst_trim_lock = threading.Lock()
_burst_trim: dict[str, Any] = {"running": False, "again": None}


def _trim_measured(what: str) -> dict | None:
    rss_before = _rss_mb()
    if not _malloc_trim():
        return None
    rss_after = _rss_mb()
    freed = round(rss_before - rss_after, 1) if rss_before is not None and rss_after is not None else None
    _LOG.info("memory given back after %s: rss %s -> %s MB", what, rss_before, rss_after)
    return {"after": what, "rss_mb_before": rss_before, "rss_mb_after": rss_after, "freed_mb": freed}


def release_after_burst(what: str) -> dict | None:
    """Give the memory a burst freed back to the system (row 1114), after a briefing refresh, the alert strip's refresh, a
    bulk qualification run or the all-diagnostics archive build. Call it once the burst's locks and session are let go.
    The briefing callers call it only after a refresh that ran and the alert strip only after a refresh that ran its
    convergence scan; the qualification and diagnostics workers call it however their work ended.

    Field evidence (12-16 diagnostics, glibc 2.41, 2 arenas): RSS stayed at 3.6 GB after a burst while the Python block
    count fell from 36 M to 9 M; ``malloc_trim`` ran only after collect passes and merges. This is the trim alone, no
    ``gc.collect`` (the burst's objects are freed by their counts when its frames return; a full collection of a large
    heap would cost more than the trim). Linux on glibc only; ``OO_PASS_HYGIENE=0`` or ``OO_PASS_MALLOC_TRIM=0`` turn it
    off. One trim runs at a time: a burst that ends while one runs is covered by one more walk of that trim. Returns the
    measured record of the trim this call ran, or None. Never raises an Exception."""
    try:
        if not hygiene_enabled() or not _trim_possible():
            return None
        with _burst_trim_lock:
            if _burst_trim["running"]:
                _burst_trim["again"] = what
                return None
            _burst_trim["running"] = True
    except Exception as exc:  # noqa: BLE001 - a trim is an optimisation, never required
        log_failure(_LOG, "memory release after a burst failed", exc, level=logging.DEBUG)
        return None
    first: dict | None = None
    try:
        while True:
            try:
                rec = _trim_measured(what)
            except Exception as exc:  # noqa: BLE001 - one failed walk does not end the loop or drop a waiting note
                log_failure(_LOG, "memory release after a burst failed", exc, level=logging.DEBUG)
                rec = None
            first = first if first is not None else rec
            with _burst_trim_lock:
                again = _burst_trim["again"]
                _burst_trim["again"] = None
                if again is None:
                    _burst_trim["running"] = False
                    return first
            what = again
    except BaseException:
        # An interrupt ended the walk: no trim stays marked running (else every later burst would only leave a note and
        # trims would stop for the life of the process), and a note left during it is dropped. Only on this path: the
        # normal return hands the flag back under the lock itself, and clearing it again here could unmark the trim of a
        # burst that started in between.
        with _burst_trim_lock:
            _burst_trim["running"], _burst_trim["again"] = False, None
        raise


def release_pass_state() -> dict | None:
    """Release per-pass memory at a pass boundary. Measured, logged, best-effort.

    Returns the measured record (rides the run report / soak report), or None
    when disabled. Never raises.
    """
    if not hygiene_enabled():
        return None
    t0 = time.monotonic()
    rss_before = _rss_mb()

    caches_reset = False
    try:
        # trafilatura's own documented lever for long-running processes.
        from trafilatura.meta import reset_caches

        reset_caches()
        caches_reset = True
    except Exception as exc:  # noqa: BLE001 - the library may be absent or change API
        log_failure(_LOG, "trafilatura reset_caches unavailable", exc, level=logging.DEBUG)

    gc_collected = None
    with suppress(Exception):
        gc_collected = gc.collect()

    trimmed = _malloc_trim()
    rss_after = _rss_mb()

    out = {
        "rss_mb_before": rss_before,
        "rss_mb_after": rss_after,
        "freed_mb": (
            round(rss_before - rss_after, 1)
            if rss_before is not None and rss_after is not None
            else None
        ),
        "caches_reset": caches_reset,
        "gc_collected": gc_collected,
        "malloc_trimmed": trimmed,
        "duration_ms": round((time.monotonic() - t0) * 1000.0, 1),
    }
    _LOG.info(
        "pass hygiene: rss %s -> %s MB (caches_reset=%s gc=%s trim=%s, %.0f ms)",
        rss_before,
        rss_after,
        caches_reset,
        gc_collected,
        trimmed,
        out["duration_ms"],
    )
    return out


# --------------------------------------------------------------------------- #
# WAL checkpoint hygiene (P0.3 E4): under multi-day continuous writes the -wal
# file can grow without bound (a runaway -wal is a named suspect in the field's
# unexplained ~120 GB data folder). Between passes — NEVER mid-worker — run
# ``PRAGMA wal_checkpoint(TRUNCATE)`` through ``write_lock()`` so it can never
# run concurrently with a gated writer, and report the MEASURED effect.
# --------------------------------------------------------------------------- #

_CKPT_STATE_LOCK = threading.Lock()
_LAST_CKPT_MONO: float | None = None


def wal_checkpoint_enabled() -> bool:
    return os.getenv("OO_WAL_CHECKPOINT", "1") != "0"


def _ckpt_min_interval_s() -> float:
    try:
        return max(0.0, float(os.getenv("OO_WAL_CHECKPOINT_MIN_S", "") or 300.0))
    except (TypeError, ValueError):
        return 300.0


#: Row 819: the restore's checkpoint before the swap tries again and again while another job holds the gate (for hours, at worst), and
#: each try that could not run would log a warning and add a ``checkpoint_notable`` event, flooding the log and pushing every other
#: event out of that small ring. Inside :func:`reports_muted` the skipped or failed try is still RETURNED as before, but neither
#: logged nor journalled; the restore reports the first try, then at most one every ten minutes, and a summary at the end.
_REPORTS_MUTED: contextvars.ContextVar[bool] = contextvars.ContextVar("oo_ckpt_reports_muted", default=False)
#: The exception CLASS of the last checkpoint on this thread that failed for a reason other than a busy gate (row 819): the restore
#: reads it to tell a pooled-connection wait that timed out (try again) from a checkpoint that cannot answer (refuse at once), with no
#: change to :func:`checkpoint_wal`'s signature, which test doubles of it share.
_LAST_FAILURE: contextvars.ContextVar[str | None] = contextvars.ContextVar("oo_ckpt_last_failure", default=None)


@contextmanager
def reports_muted(muted: bool = True) -> Iterator[None]:
    """Checkpoints made inside this block on this thread do not log or journal a skip or a failure when ``muted`` (row 819)."""
    token = _REPORTS_MUTED.set(muted)
    try:
        yield
    finally:
        _REPORTS_MUTED.reset(token)


def last_failure() -> str | None:
    """The exception class name of the last checkpoint on this thread that failed (not a busy gate), or None (row 819)."""
    return _LAST_FAILURE.get()


def _ckpt_gate_timeout_s() -> float:
    # S2.5: the checkpoint takes the single-writer gate, and until this bound
    # existed it waited on an unbounded Condition -- so a long writer held the
    # whole pass tail, and record_run (BELOW it) was never reached, which is why
    # a stalled pass left no run record at all. 30 s bounds the wait; giving up
    # records an honest skip and the checkpoint is retried next pass boundary.
    # <=0 restores the unbounded wait (an escape hatch, not a default).
    try:
        return max(0.0, float(os.getenv("OO_CKPT_GATE_TIMEOUT_S", "") or 30.0))
    except (TypeError, ValueError):
        return 30.0


def _ckpt_busy_timeout_ms() -> int:
    # S4.1: ZERO by default -- never wait. Measured against a WAL pinned by a
    # reader with an unexhausted cursor (4.1 MB WAL, 423 frames):
    #
    #   TRUNCATE busy_timeout=5000 -> 5012.4 ms, busy=1, wal UNCHANGED
    #   PASSIVE  busy_timeout=5000 ->    0.0 ms, busy=0, 423/423 backfilled
    #   TRUNCATE busy_timeout=0    ->    0.0 ms, busy=1, wal UNCHANGED
    #   (reader closed) TRUNCATE   ->    0.8 ms, busy=0, wal 0
    #
    # So the whole hold WAS the busy handler, and waiting bought nothing: the
    # pinned attempt returns the same busy=1 instantly. What actually bounds the
    # WAL while a reader is pinning it is the PASSIVE backfill below, which is
    # free and needs no wait at all. The cost of not waiting is that a lock held
    # only momentarily is no longer waited out -- and a reader that would clear
    # inside half a second is also gone by the next boundary, 300 s later.
    # OO_WAL_CHECKPOINT_BUSY_MS restores an allowance for anyone who wants one.
    try:
        return max(0, int(os.getenv("OO_WAL_CHECKPOINT_BUSY_MS", "") or 0))
    except (TypeError, ValueError):
        return 0


def _reader_snapshot() -> dict:
    """The oldest live connection checkout, or an honest "nobody is watching".

    A busy checkpoint says the WAL is pinned and cannot say by whom; pool_watch
    (S2.6 b) can. An UNATTACHED pool_watch returns the same empty list as a
    genuinely idle pool, so the attached-ness is reported rather than inferred --
    otherwise a checkpoint diagnosis would read "no reader is pinning this"
    from an instrument that is not running.
    """
    try:
        from src.database import pool_watch
        from src.scheduler.storage_guard import PIN_HOLDERS_MAX

        if not pool_watch.is_registered():
            return {"instrument": "unattached"}
        rows = pool_watch.checked_out()
        return {
            "n": len(rows),
            "oldest_age_s": rows[0]["age_s"] if rows else None,
            "oldest_thread": rows[0]["thread"] if rows else None,
            "oldest_endpoint": rows[0].get("endpoint") if rows else None,
            # The oldest checkouts, oldest first, not the oldest alone (rank 6, 2026-09-30):
            # the oldest is often not the pinner, and a record that names one row cannot be
            # checked against the stack a later bundle captures for the same thread. Capped
            # at PIN_HOLDERS_MAX because this record rides every pass summary (the cap bounds
            # the payload, not the truth; ``n`` above is the full count).
            "holders": [
                {"thread": r["thread"], "endpoint": r.get("endpoint"), "age_s": r["age_s"]}
                for r in rows[:PIN_HOLDERS_MAX]
            ],
        }
    except Exception:  # noqa: BLE001 - an instrument must never break the tail
        return {"instrument": "unreadable"}


def _passive_step(cur) -> tuple[int | None, Any]:
    """``(page_size, row)``: the page size (it turns the pin's frame count into bytes, a frame being a page plus a 24-byte header; a failed
    read leaves it absent, never a guessed 4096) and the answer of ``PRAGMA wal_checkpoint(PASSIVE)`` -- ``(busy, log frames, copied
    frames)``. PASSIVE never waits and copies every frame up to the oldest reader's mark."""
    page_size: int | None = None
    with suppress(Exception):
        size_row = cur.execute("PRAGMA page_size").fetchone()
        page_size = int(size_row[0]) if size_row else None
    return page_size, cur.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()


def _passive_dict(row: Any) -> dict[str, int | None]:
    """The passive step's row as the record keeps it; a row that cannot be read is three absent figures, never zeros."""
    try:
        return {"busy": int(row[0]), "log_frames": int(row[1]), "checkpointed_frames": int(row[2])}
    except (TypeError, ValueError, IndexError):
        return {"busy": None, "log_frames": None, "checkpointed_frames": None}


def checkpoint_wal(
    *,
    engine=None,
    force: bool = False,
    busy_timeout_ms: int | None = None,
    gate_timeout_s: float | None = None,
    errors: list[str] | None = None,
    passive_without_gate: bool = False,
) -> dict | None:
    """Run ``PRAGMA wal_checkpoint(TRUNCATE)`` at a pass boundary, measured.

    Every checkpoint that ran, was refused or failed is also kept in the storage-events journal (``storage_events.note_checkpoint``),
    under who asked: ``boundary`` for the scheduler's pass boundary, ``guard`` when the storage guard's drain wrapped the call in
    ``storage_events.checkpoint_trigger("guard")``, and ``forced`` for any other ``force=True`` call (the restore's checkpoint before
    the swap is the one in the app). A context, not a parameter, so every caller and every test double of this function keeps its
    signature.

    Serialised through ``write_lock()`` (the same gate every writer takes), so
    it can NEVER run beside a gated writer — it queues behind one instead.
    S2.5: that queue is now BOUNDED (``OO_CKPT_GATE_TIMEOUT_S``, 30 s; a caller
    that must not wait on the operator's setting passes ``gate_timeout_s``, which
    wins over it, ``0`` meaning wait for ever like the setting: the storage guard's own
    drain passes one, so a ``0`` in the setting cannot leave the guard's sampler waiting on a
    long writer; ``errors``, when a list is given, receives the exception type's name when the
    checkpoint failed for any reason but a busy gate, for example a pooled-connection wait that
    timed out: the return is None either way, and a caller that must tell "failed" from "not due"
    reads it there). It used
    to be an unbounded wait, and ``record_run`` sits BELOW this call in the pass
    tail — so a long writer did not merely delay the checkpoint, it meant a
    stalled pass left no run record of itself at all.
    ``passive_without_gate`` (the storage guard's drain passes it, nothing else does) runs the PASSIVE step first and WITHOUT the
    gate: it never blocks a writer or a reader (busy timeout as set, no write lock) and backfills every frame up to the oldest
    reader's mark, so a gate that a long writer holds no longer costs the drain that step too. TRUNCATE then asks for the gate
    exactly as before, bounded the same way. When the gate stays busy the record says ``skipped`` AND carries the passive step
    (``passive``, ``page_size``), and the journal gets ``passive-only``. It does not shrink the file (only TRUNCATE does), does
    not free a log a reader pins, and leaves the frames of a transaction still open where they are. The pass-boundary caller keeps
    both steps inside the gate.

    Rate-limited by ``OO_WAL_CHECKPOINT_MIN_S`` (default 300 s) so fast
    recycled passes don't churn; ``force=True`` bypasses the cadence (tests /
    explicit maintenance). Returns the measured record — busy flag, frames,
    wal bytes before/after, duration — or ``{'skipped': 'gate busy', ...}`` when
    the bound expired (its OWN outcome: a checkpoint that could not run and one
    that was never due are opposite facts), or None (disabled / not due /
    non-SQLite / error). Never raises. NOTE the cadence stamp is taken before
    the gate is attempted, so a gate-busy skip consumes that budget and the
    retry is at the NEXT boundary past the interval — matching every other
    failure path here, and visible in the returned record rather than silent.
    """
    global _LAST_CKPT_MONO
    trigger = storage_events.current_trigger()
    if force and trigger == "boundary":
        trigger = "forced"
    gate_timeout = _ckpt_gate_timeout_s() if gate_timeout_s is None else gate_timeout_s
    if not wal_checkpoint_enabled():
        return None
    page_size: int | None = None
    passive_row: Any = None
    try:
        if engine is None:
            from src.database.session import engine as _global_engine

            engine = _global_engine
        if engine.url.get_backend_name() != "sqlite":
            return None  # WAL checkpointing is a SQLite concern only
        with _CKPT_STATE_LOCK:
            now = time.monotonic()
            if (
                not force
                and _LAST_CKPT_MONO is not None
                and (now - _LAST_CKPT_MONO) < _ckpt_min_interval_s()
            ):
                return None
            _LAST_CKPT_MONO = now

        db_path = engine.url.database
        wal = Path(str(db_path) + "-wal") if db_path and db_path != ":memory:" else None
        bytes_before = wal.stat().st_size if wal and wal.exists() else 0
        busy_ms = _ckpt_busy_timeout_ms() if busy_timeout_ms is None else busy_timeout_ms

        from src.database.damage import guard_raw_driver
        from src.database.log_scrub import STORE_FILE, scrub_before_emptying
        from src.database.writer import write_lock

        t0 = time.monotonic()
        raw = engine.raw_connection()
        try:
            cur = raw.cursor()
            try:
                # The checkpoint runs on the driver's own cursor, which the engine's damage observer never
                # sees: the guard discards a poisoned connection before it goes back to the pool and names
                # the file for a damaged log or page.
                if passive_without_gate:
                    # The passive step needs no write lock, so a gate a long writer holds does not cost this step too (and it
                    # never calls the busy handler, so the busy timeout below is not needed for it). The connection is already
                    # out of the pool: the pool first, then the gate, as everywhere.
                    with guard_raw_driver(raw, engine=engine):
                        page_size, passive_row = _passive_step(cur)
                with write_lock(timeout=gate_timeout or None), guard_raw_driver(raw, engine=engine):
                    # PRAGMAs are not DML, so pysqlite opens no implicit
                    # transaction here — the checkpoint runs outside any BEGIN.
                    cur.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
                    # S4.1: PASSIVE first. It never blocks and never waits, and
                    # it backfills every frame up to the oldest reader's mark --
                    # so on a pinned WAL it is the step that actually bounds
                    # growth, while TRUNCATE can only reset the FILE, which no
                    # reader will allow. Then TRUNCATE, which at busy_timeout=0
                    # is free whichever way it goes.
                    #
                    # REFUTED, and recorded so it is not re-attempted: gating the
                    # TRUNCATE on `log_frames == checkpointed_frames` after the
                    # passive step does NOT mean "nothing is pinned". Measured, a
                    # reader whose snapshot is at the current end of the WAL
                    # satisfies it exactly (423 == 423) while still pinning the
                    # file. There is nothing to predict: not waiting is the fix.
                    if not passive_without_gate:
                        page_size, passive_row = _passive_step(cur)
                    # Row 1579: the log's old copies of the store's first page are overwritten before their blocks go back.
                    scrub_before_emptying(cur, raw.info.get(STORE_FILE))
                    row = cur.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            finally:
                # ALWAYS restore before the connection returns to the pool
                # (skeptic finding: a raise between the two PRAGMAs would
                # otherwise hand later writers a silently shrunken lock
                # allowance — the exact 'database is locked' family the 30 s
                # default was shipped to prevent).
                with suppress(Exception):
                    cur.execute("PRAGMA busy_timeout=30000")
                    cur.close()
        finally:
            raw.close()
        duration_ms = round((time.monotonic() - t0) * 1000.0, 1)
        bytes_after = wal.stat().st_size if wal and wal.exists() else 0
        busy, log_frames, ckpt_frames = (
            (int(row[0]), int(row[1]), int(row[2])) if row else (None, None, None)
        )
        p_busy, p_log, p_ckpt = (
            (int(passive_row[0]), int(passive_row[1]), int(passive_row[2]))
            if passive_row
            else (None, None, None)
        )
        out = {
            "busy": busy,  # 1 = an active reader pinned the WAL: honest partial
            "log_frames": log_frames,
            "checkpointed_frames": ckpt_frames,
            "wal_bytes_before": bytes_before,
            "wal_bytes_after": bytes_after,
            "page_size": page_size,
            "duration_ms": duration_ms,
            # S4.1: the passive step's own result. Separate keys, because a
            # busy TRUNCATE over a successful backfill and a busy TRUNCATE that
            # moved nothing are different outcomes, and the old record could not
            # tell them apart.
            "passive": {
                "busy": p_busy,
                "log_frames": p_log,
                "checkpointed_frames": p_ckpt,
            },
            # S4.1 + S2.6(b): when TRUNCATE comes back busy, this names the
            # candidate. Absent rather than zeroed when the instrument is not
            # attached -- see pool_watch.is_registered.
            "readers": _reader_snapshot(),
        }
        _LOG.info("wal checkpoint(TRUNCATE): %s", out)
        if _REPORTS_MUTED.get() and (busy or ckpt_frames is None or (log_frames or 0) > (ckpt_frames or 0)):
            return out  # row 819: a try a reader kept from folding the log is not journalled while muted (the restore reports it)
        storage_events.note_checkpoint(
            trigger,
            passive=(p_busy, p_log, p_ckpt) if passive_row else None,
            truncate=(busy, log_frames, ckpt_frames) if row else None,
            seconds=duration_ms / 1000.0,
            wal_before=bytes_before,
            wal_after=bytes_after,
            readers=out["readers"],
        )
        return out
    except WriteGateBusy as exc:
        # S2.5: NOT a failure -- another writer holds the gate, so the WAL stays
        # where it is and the next pass boundary tries again. Reported as its own
        # outcome rather than folded into None (which the run report reads as
        # "disabled / not due"): a checkpoint that could not run and one that was
        # never asked to run are opposite facts.
        muted = _REPORTS_MUTED.get()
        if not muted:
            log_failure(_LOG, "wal checkpoint skipped", exc, level=logging.WARNING)
        skipped = {
            "skipped": "gate busy",
            "detail": type(exc).__name__,
            "waited_s": gate_timeout,
        }
        if passive_row:
            # The passive step ran without the gate before the wait: its result is a measurement, and the pin report reads it.
            skipped["passive"] = _passive_dict(passive_row)
            skipped["page_size"] = page_size
        if not muted:
            storage_events.note_checkpoint(
                trigger,
                passive=passive_row if passive_row else None,
                outcome="passive-only" if passive_row else "skipped",
                seconds=gate_timeout,
                error=type(exc).__name__,
            )
        return skipped
    except Exception as exc:  # noqa: BLE001 - hygiene must never break the run loop
        _LAST_FAILURE.set(type(exc).__name__)
        if not _REPORTS_MUTED.get():
            log_failure(_LOG, "wal checkpoint failed; run loop continues", exc, level=logging.WARNING)
            storage_events.note_checkpoint(trigger, outcome="failed", error=type(exc).__name__)
        if errors is not None:
            errors.append(type(exc).__name__)
        return None


def run_pass_hygiene() -> dict | None:
    """The composed between-pass hygiene step (called from the scheduler's
    run boundary, never mid-worker): memory release + WAL checkpoint.
    Best-effort; never raises."""
    try:
        out = release_pass_state() or {}
        # Always present so the run report shows whether a checkpoint ran
        # (None = disabled / not due / error; a dict with "skipped" = it was
        # REFUSED and by what — never a silent omission, and never the same
        # value for "could not run" and "was never asked to").
        out["wal_checkpoint"] = checkpoint_wal()
        return out
    except Exception as exc:  # noqa: BLE001 - hygiene must never break the run loop
        log_failure(_LOG, "pass hygiene failed; run loop continues", exc, level=logging.WARNING)
        return None
