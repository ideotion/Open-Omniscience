"""
Merge-only restore: import a staged backup artifact WITHOUT replacing anything.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Design: docs/design/DB_RELIABILITY_02_DESIGN.md §3. The pipeline:

    staged artifact (src/backup/artifact.py -- already hash/signature checked)
      -> floor + schema checks, then `alembic upgrade` ON THE STAGED COPY (§D7)
      -> WORKING COPY = online-backup snapshot of the live DB
      -> domain-by-domain merge INTO THE COPY (one transaction; natural keys;
         FK remapping via temp maps; local always wins on conflict; every
         inserted row recorded in merged_rows -- provenance of merge)
      -> verification ON THE COPY (quick_check, foreign_key_check, count
         reconciliation, FTS rebuild + count, sampled content equality)
      -> preview: report + discard the copy        (the dry-run IS the same
         code path as the commit, so the preview can never lie)
      -> commit: pre-restore snapshot of live, additive side-file merges,
         custody-chain import, then ONE atomic swap of the working copy.

Failure anywhere before the swap leaves the live database byte-identical.
The side-file merges (settings/annotations/events/logs/keys) are additive and
idempotent BY CONSTRUCTION (local always wins; re-running converges), because
true atomicity across many files plus a database does not exist without a
cross-store journal -- stated here rather than pretended away.

Conflict policy (honesty by construction): a conflict is REPORTED with both
values and the local row is kept. Nothing is averaged, nothing silently
overwritten, imported custody chains are verified-not-trusted and NEVER
spliced into the local chain.
"""

from __future__ import annotations

import contextvars
import errno
import functools
import glob
import hashlib
import heapq
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import groupby, islice
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn

from src.backup.artifact import (
    _LOG_FILES,
    _SETTINGS_FILES,
    _STATE_FILES,
    StagedArtifact,
    member_segment_is_safe,
)
from src.backup.fetch_history import resolve_trust_fetch_history
from src.database import stmt_phases as _stmt_phases
from src.database.fts import index_articles, rebuild_index
from src.database.stand_in import ARTICLE_HASH_END, ARTICLE_HASH_PREFIX
from src.monitoring import live_stats, sentence
from src.monitoring.secret_scrub import (
    UNENCODABLE_PASSPHRASE,
    exception_text,
    is_driver_error,
    log_failure,
    passphrase_bytes,
    quotes_a_driver,
    record_text,
    scrubbed,
    unicode_note,
)
from src.paths import data_dir
from src.safety import data_scope as _data_scope
from src.utils.drive_flush import drive_flush
from src.utils.interrupts import kept

_LOG = logging.getLogger("backup.merge")

#: Oldest restorable schema (D7): the 0.0.8 baseline. Older artifacts carry no
#: alembic revision at all and are refused BY NAME of what they lack.
FLOOR_NOTE = "0.0.8 baseline (6ae5766d3136)"

_SAMPLE_LIMIT = 5
_SNAPSHOT_KEEP = 3

#: How long the swap may wait, at most, for the corpus to be free before it gives up and the finished merge is thrown away (row 819):
#: for the leases of batches in flight (``_SWAP_QUIESCE_S``) and for the write gate the checkpoint before the swap needs
#: (``_checkpoint_before_swap``). It was 180 s and 30 s. On a slow store an import that had merged for hours was refused three
#: times in a row because one writer held the gate for one commit of 20 to 107 minutes; the 30 s wait gave up and the copy was deleted.
#: THE COST IS ASYMMETRIC, and that sets the number: waiting never writes anything (the live corpus stays as it is, the exclusive window
#: keeps collection and the parked writers stopped), a Stop ends the wait at once, and giving up throws away hours of finished work.
#: Six hours is past the longest single hold the field reports measured (about 3 h) with room; it stays BOUNDED, because a holder that
#: never lets go (a stuck thread) must still end in an answer rather than a hang. Only for a restore that owns the machine and that a
#: Stop can end; the others keep 180 s and 60 s (``run_restore``). Keeping the finished copy for a retry on the next start
#: is the one design that never loses it, and it is a larger change that needs a ruling; this wait makes that case rare.
#:
#: ROW 833, "WAIT UNTIL STOP". Six hours still lost the field's work: the mass import's swap was refused six times (about 143 h of
#: merged work) while one job held the gate. So a restore that owns the machine and that a Stop can end now waits for a NAMED
#: holder (another thread that holds the write gate, a corpus lease of this process or of a live server on the same data folder)
#: until that holder lets go or the operator presses Stop, with no time limit; quitting the app ends it too (the import thread is a
#: daemon, and the live corpus is untouched until the replace). Every such holder ends by itself (the list is in
#: ``tests/test_swap_waits_until_stop_row833.py``); one that hangs is named in the import dialog, and Stop is the way out.
#: ``OO_SWAP_PATIENCE_S`` stays as an optional upper bound for an operator who wants one: set, it bounds every wait as before; unset
#: or 0, it is "until Stop". The six hours become the bound of the waits that name no holder, which waiting may never end: a log a
#: reader keeps pinned, a pool with no connection free, another machine's lease file that cannot be judged; and of the wait for
#: leases before the copy, where a refusal costs no merged work. A wait on itself (this thread holds the gate or a lease) keeps
#: the old short bounds.
_SWAP_PATIENCE_DEFAULT_S = 21600.0
#: The most ``OO_SWAP_PATIENCE_S`` may ask for: a day. Past it a wait is a hang in all but name.
_SWAP_PATIENCE_MAX_S = 86400.0


def _swap_patience_from(raw: str | None) -> float | None:
    """``OO_SWAP_PATIENCE_S`` read so that no value can break the import of this module or the swap: absent, empty, 0, not a
    number, not finite or not above zero is None, "until Stop" (row 833); above a day is a day."""
    try:
        value = float(raw) if raw not in (None, "") else 0.0
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return min(value, _SWAP_PATIENCE_MAX_S)


#: None: a restore a Stop can end waits for a named holder until Stop (row 833). A number: the operator's bound on every wait.
_SWAP_PATIENCE_S = _swap_patience_from(os.environ.get("OO_SWAP_PATIENCE_S"))


def _bounded_patience_s() -> float:
    """The bound of the waits that name no holder, and of the wait before the copy: the operator's, else the six hours (row 833)."""
    return _SWAP_PATIENCE_DEFAULT_S if _SWAP_PATIENCE_S is None else _SWAP_PATIENCE_S

#: How long the swap waits for another job's in-flight batch to finish before refusing.
#: Generous on purpose: a re-index batch is 300 articles, and the alternative to waiting
#: is throwing away an import that has already done hours of work. Row 819: a restore that owns the machine and can be
#: stopped waits for ``_SWAP_PATIENCE_S`` instead; this is the bound for the others (the single-file restore route).
_SWAP_QUIESCE_S = 180.0

# How long the swap waits for a lagging handle on the live corpus before giving up.
# engine.dispose() closes the pool's IDLE connections and leaves the CHECKED-OUT ones
# to close as they are returned -- so a swap can meet a handle that is about to go
# away on its own. On POSIX that never mattered: unlink works on an open file. Windows
# refuses, and the field saw the raw refusal
# ("[WinError 32] ... open_omniscience.db-wal") reach the operator as the whole
# explanation.
#
# 20s was the first value, chosen for a handle that is already on its way out -- a
# status poll, a background read finishing. It is too short for the other holder a
# Windows machine has: real-time antivirus, which opens a multi-gigabyte database
# the moment the merge finishes writing it and can hold it for minutes. The cost is
# asymmetric and that is what sets the number. Waiting longer can only ever delay a
# failure that was going to happen anyway; giving up early throws away an import that
# has already run for ten minutes. It stays BOUNDED, because a handle that never goes
# away must still end in an answer rather than a hang.
_SWAP_HANDLE_WAIT_S = float(os.environ.get("OO_SWAP_HANDLE_WAIT_S", "300") or 300)

# How long to let the pre-swap WAL checkpoint run before treating the corpus as busy.
_SWAP_CHECKPOINT_S = float(os.environ.get("OO_SWAP_CHECKPOINT_S", "60") or 60)

# How long the restore waits, before the settings carry, for the settings saves already in flight (``_carry_and_swap``). A save may be waiting for
# the single-writer gate behind a long writer, so the wait is bounded: a restore that cannot start its hold refuses with nothing written, and waiting
# for ever would trade a lost setting for a hang. ``0`` does not wait at all (it holds only if no save is in flight), unlike OO_CKPT_GATE_TIMEOUT_S, where 0 waits for ever.
_SWAP_SETTINGS_HOLD_S = float(os.environ.get("OO_SWAP_SETTINGS_HOLD_S", "60") or 60)


def _log_is_folded(record: Any, wal: Path | None) -> bool:
    """Does the checkpoint's answer show that EVERY frame the live log held is now in the database file? That is the one condition under
    which the log can be unlinked and nothing be lost, even if the replace then fails and the old file stays the library (the coordinator's
    check of E3 fold 3, item 8: this used to return True whenever the checkpoint THREAD ended, whatever the checkpoint answered).

    ``record`` is what :func:`checkpoint_wal` returned: ``busy`` 0 is a truncate that ran (the log is empty); ``busy`` 1 is a truncate a reader
    kept from running, which is still all right when ``checkpointed_frames`` reached ``log_frames`` (every frame is in the file; only the
    reset was blocked) and not otherwise; ``(-1, -1)`` is no log, or, with ``busy`` 1, a checkpoint lock another connection holds and
    nothing ran. ``{"skipped": ...}`` is a checkpoint that could not take the write gate. ``None`` is a checkpoint that was disabled, was for
    another kind of database or failed: nothing is known, so the log is accepted only if the file that would be unlinked is absent or empty."""
    if isinstance(record, dict) and "skipped" not in record:
        busy, logged, moved = record.get("busy"), record.get("log_frames"), record.get("checkpointed_frames")
        if isinstance(busy, int) and isinstance(logged, int) and isinstance(moved, int):
            if logged < 0 or moved < 0:
                return not busy
            return not busy or moved >= logged
        return False
    if record is not None:
        return False
    try:
        return wal is None or not wal.exists() or wal.stat().st_size == 0
    except OSError:
        return False


#: Why the checkpoint before the swap did not fold the log (what :func:`_checkpoint_before_swap` appends to its ``why`` list): the words of
#: the refusal differ, because only the first two are about a writer or a reader that is active.
_CKPT_TIMED_OUT = "timed-out"  # it did not finish within the budget
_CKPT_BLOCKED = "blocked"  # it answered that a reader, a writer or the checkpoint lock kept it from moving every frame
_CKPT_SWITCHED_OFF = "switched-off"  # OO_WAL_CHECKPOINT=0: nothing ran, and the log is not empty
_CKPT_NO_ANSWER = "no-answer"  # nothing answered (the checkpoint failed, or the database is not SQLite) and the log is not empty
_CKPT_STOPPED = "stopped"  # the operator's Stop ended the wait; the caller's abort point reports it as a stop (row 819)

#: The longest pause between two tries of the checkpoint before the swap (row 819). The pause doubles from one second up to this, so a
#: writer that holds the gate for an hour costs about a hundred skipped tries in the log, not thousands.
_SWAP_RETRY_PAUSE_MAX_S = 60.0
#: How often a try that met a busy gate is logged and journalled while the swap waits (row 819): the first try, then at most once in this
#: many seconds, and a summary when the wait ends (``storage_events``' notable ring keeps only a few events).
_SWAP_REPORT_EVERY_S = 600.0
#: A checkpoint that FAILED with one of these classes met a busy store, not a broken one (row 819): the pooled-connection wait
#: (``OO_DB_POOL_TIMEOUT``) timed out because every connection was checked out. Tried again like a busy gate.
_CKPT_BUSY_FAILURES = frozenset({"TimeoutError"})


#: Rows 1046/1048: the swap's refusal when the safety copy's record could not say "activated" first.
_ACTIVATION_UNRECORDED = (
    "nothing was written to your corpus: the record of its safety copy could not be updated, so the "
    "restore stopped before it replaced your corpus"
)


def _swap_refusal(why: str, waited_s: float | None = None) -> str:
    """The restore's refusal when the log could not be folded into the file, in the words that are TRUE for the reason. «May still hold»,
    where nothing answered: all that was seen is a log file that is not empty, and that is not the same as saves that are missing from the
    file. ``waited_s`` is the wait the swap really gave it (row 819); absent, the old fixed budget is named, as before."""
    nothing_written = "nothing was written to your corpus. "
    waited = _SWAP_CHECKPOINT_S if waited_s is None else waited_s
    if why == _CKPT_SWITCHED_OFF:
        return (
            "the write-ahead log of your corpus may still hold saves that are not in the file, and the step that moves them in "
            "is turned off on this computer (the OO_WAL_CHECKPOINT=0 setting) — " + nothing_written +
            "Remove that setting, restart the app and import again."
        )
    if why == _CKPT_NO_ANSWER:
        return (
            "the write-ahead log of your corpus may still hold saves that are not in the file, and the step that moves them in "
            "did not answer (the log says why) — " + nothing_written + "Import again."
        )
    if why == _CKPT_TIMED_OUT:
        return (
            f"the step that moves the write-ahead log of your corpus into the file did not finish within {waited:.0f}s, so "
            "the log may still hold saves that are not in the file — " + nothing_written +
            "Import again; if it is slow every time, let any running job finish first."
        )
    return (
        "your corpus is still being written to or read, so its write-ahead log "
        f"could not be moved into the file completely within {waited:.0f}s — " + nothing_written +
        "Let the running job finish, and import again."
    )


#: The clock and the pause of the swap's waits (row 833), module attributes so a test can run a wait of many hours on a simulated clock.
_swap_clock = time.monotonic
_swap_sleep = time.sleep
#: The name of the thread each checkpoint try runs on: the swap's own, never "another job" it waits for.
_SWAP_CKPT_THREAD = "oo-swap-checkpoint"


def _gate_held_by_another(*own: int | None) -> str | None:
    """The name of the thread that holds the write gate when it is neither this thread nor one of ``own`` (the swap's checkpoint try);
    None when the gate is free or held by the swap itself (row 833). Never raises: an unreadable gate names nobody."""
    try:
        from src.database.writer import write_gate_holder

        name, ident = write_gate_holder()
    except Exception:  # noqa: BLE001 - a name for the dialog and the journal, never a reason to refuse
        return None
    if ident is None or ident == threading.get_ident() or ident in own or name == _SWAP_CKPT_THREAD:
        return None  # free, or the swap's own thread or checkpoint try (one left over from an earlier round included)
    return name or "?"


def _checkpoint_before_swap(
    timeout_s: float | None = None,
    why: list[str] | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_busy: Callable[[], None] | None = None,
    until_stop: bool = False,
    fresh_s: float | None = None,
) -> bool:
    """Flush the live WAL into the database file. True only if the checkpoint COMPLETED and its answer shows every frame of the log in the
    file (:func:`_log_is_folded`): the swap unlinks the log, and a log that still holds frames would take the old library's last saves
    with it if the replace then failed. When it returns False and ``why`` is a list, the reason (one of the ``_CKPT_*`` names) is appended
    to it, for :func:`_swap_refusal`.

    IT TRIES AGAIN UNTIL ``timeout_s`` (row 819; default ``_SWAP_PATIENCE_S``) when the answer is a busy gate or a reader that kept frames
    in the log: both mean another job is active NOW, and waiting is what changes that. It gave up after one try before, so one commit
    of a background writer that held the gate for more than 30 s (``OO_CKPT_GATE_TIMEOUT_S``) cost the whole finished import. Each try
    queues on the gate behind the holder (the gate is first come, first served, so a writer that asks after it waits for it), and
    between tries it pauses one second, doubling up to ``_SWAP_RETRY_PAUSE_MAX_S``. A checkpoint that gave no answer, or one that is
    switched off, is refused at once as before: waiting changes neither. ``until_stop`` (row 833): while ANOTHER thread holds the gate
    (a try queued behind it, or the last answer was a busy gate) ``timeout_s`` does not end the wait; only a Stop does, or the holder
    letting go. ``timeout_s`` still bounds what names no holder (a reader that keeps the log pinned, a pool with no connection free),
    counted again from the moment such a holder lets go (``fresh_s``, default ``_SWAP_CHECKPOINT_S``; the swap passes the bounded
    patience), and in ``until_stop`` a try that is still running at the bound is let finish for at most ``fresh_s`` more, then
    refused as timed out (a Stop still ends the wait at once). ``should_stop`` ends the wait within a quarter second
    (``_CKPT_STOPPED``); the caller's abort point then reports the stop. When THIS thread holds the write gate, the checkpoint can never
    get it, so the wait is cut to the old ``_SWAP_CHECKPOINT_S`` rather than spent on itself.

    Bounded on purpose. ``checkpoint_wal`` takes the single-writer gate. That wait is bounded
    now (``OO_CKPT_GATE_TIMEOUT_S``, 30 s, ``0`` waits for ever), but the BACKFILL it then runs
    is not, so calling it straight could still turn a restore that currently fails fast into one
    that hangs behind a long checkpoint or another writer, which the swap barrier above already
    refuses to do for exactly this reason: that is why the thread and the budget below stay.

    A checkpoint that cannot finish MEANS a writer is active, which is the one
    condition the swap must not run under, so the caller aborts rather than
    proceeding. That is also why this must not simply give up and carry on: the
    worker would still hold a connection to the corpus, and on Windows that is a
    guaranteed lock on the files we are about to replace.

    Giving up leaves the checkpoint thread running, which is safe and is worth
    saying why: it is blocked on the write gate, and once it gets there it does
    ordinary maintenance the scheduler performs anyway. It also cannot collide
    with a later retry -- that retry runs THIS function first, and cannot succeed
    until the gate is free, which is only true once the stray one has finished.
    """
    from src.backup.sqlite_backup import live_db_path
    from src.database.writer import write_gate

    budget = _bounded_patience_s() if timeout_s is None else timeout_s
    if write_gate.held_by_current_thread():
        budget = min(budget, _SWAP_CHECKPOINT_S)  # the checkpoint thread would queue behind this very thread
        until_stop = False  # row 833: and it would wait on itself for ever
    deadline = _swap_clock() + max(0.0, budget)

    started = _swap_clock()
    tries = 0
    last_reported: float | None = None
    last_seen = ""
    cap_reported = False

    def _summary(outcome: str, failure_class: str | None) -> None:
        """Row 819: ONE record of a wait that took more than one try, in the log and in the storage journal, whatever its end."""
        if tries <= 1:
            return  # the single try reported itself
        waited = round(_swap_clock() - started, 1)
        _LOG.warning("checkpoint before the swap: %s after %d tries over %.0f s (last answer: %s)", outcome, tries, waited, last_seen)
        try:
            from src.monitoring import storage_events

            storage_events.note_checkpoint(
                "forced", outcome="done" if outcome == "folded" else "skipped", seconds=waited, error=failure_class,
                extra={"tries": tries, "swap_wait": outcome},
            )
        except Exception as exc:  # noqa: BLE001 - a record never changes the swap's answer
            log_failure(_LOG, "recording the swap's checkpoint wait failed", exc, level=logging.DEBUG)

    def _because(reason: str) -> bool:
        _summary(reason, "WriteGateBusy" if last_seen == "gate busy" else last_seen or None)
        if why is not None:
            why.append(reason)
        return False

    try_ident: list[int | None] = [None]

    def _stopped() -> bool:
        if on_busy is not None and (last_seen or _gate_held_by_another(try_ident[0])):
            # row 823: another job was seen holding the corpus, so the dialog may say the swap waits for it; row 833: from the
            # first try on, when another thread holds the gate it queues behind
            on_busy()
        return should_stop is not None and bool(should_stop())

    def _held_by_another_job() -> bool:
        """Row 833: may the wait go on past ``deadline``? Only in ``until_stop`` and only while another thread holds the gate."""
        return until_stop and (last_seen == "gate busy" or _gate_held_by_another(try_ident[0]) is not None)

    was_held = False
    pause = 1.0

    def _may_go_on(with_pause: bool) -> bool:
        """Is there time left for this try (``with_pause``: for the pause and the next try)? While another thread holds the gate in
        ``until_stop``, always. When that holder has just let go, the tries that follow get a FRESH ordinary budget from that
        moment (``fresh_s``) and the pause starts again from one second: the deadline was computed before an
        unbounded wait, and comparing it after the wait would refuse the first try that meets a pinned log or a busy pool
        right after the release, discarding the merged work this wait exists to keep (row 833, found under load)."""
        nonlocal deadline, pause, was_held
        if _held_by_another_job():
            was_held = True
            return True
        if was_held:
            was_held = False
            deadline = max(deadline, _swap_clock() + (_SWAP_CHECKPOINT_S if fresh_s is None else fresh_s))
            pause = 1.0
        return _swap_clock() + (pause if with_pause else 0.0) < deadline

    while True:
        done = threading.Event()
        answer: dict[str, Any] = {}
        # The first try reports a skip or a failure as before; later ones only every ten minutes or when the pause reaches its cap.
        now = _swap_clock()
        at_cap = pause >= _SWAP_RETRY_PAUSE_MAX_S and not cap_reported
        report_try = last_reported is None or now - last_reported >= _SWAP_REPORT_EVERY_S or at_cap
        if report_try:
            last_reported = now
            cap_reported = cap_reported or at_cap
        tries += 1

        def _run(done: threading.Event = done, answer: dict[str, Any] = answer, muted: bool = not report_try) -> None:
            try:
                from src.scheduler import hygiene

                with hygiene.reports_muted(muted):
                    answer["record"] = hygiene.checkpoint_wal(force=True)  # never raises, by its own contract
                answer["failure"] = hygiene.last_failure()
            finally:
                done.set()

        worker = threading.Thread(target=_run, name=_SWAP_CKPT_THREAD, daemon=True)
        worker.start()
        try_ident[0] = worker.ident
        # In slices, so a Stop is seen while a try waits on the gate; a try still running at the deadline is left to finish (see above).
        # Past the deadline (a wait that goes on for another job's hold, row 833) the slice stays a quarter second, never a spin.
        while not done.wait(min(0.25, max(0.0, deadline - _swap_clock())) or 0.25):
            if _stopped():
                return _because(_CKPT_STOPPED)
            # row 833: in ``until_stop`` a try still running at the bound is let finish, for at most the fresh ordinary bound past
            # it (it names no holder, and the bound may be what is left after hours spent on one): a fold that never returns is
            # refused then, as before this row. Asked anyway, so a release seen here restarts the budget.
            if not _may_go_on(with_pause=False) and (
                not until_stop or _swap_clock() >= deadline + (_SWAP_CHECKPOINT_S if fresh_s is None else fresh_s)
            ):
                return _because(_CKPT_TIMED_OUT)
        live = live_db_path()
        record = answer.get("record")
        if _log_is_folded(record, Path(str(live) + "-wal") if live else None):
            _summary("folded", None)
            return True
        if record is None and answer.get("failure") not in _CKPT_BUSY_FAILURES:
            # No answer at all: switched off, or it failed (the checkpoint never raises), and the log has content. Waiting changes
            # neither, so it is refused at once.
            from src.scheduler.hygiene import wal_checkpoint_enabled

            return _because(_CKPT_NO_ANSWER if wal_checkpoint_enabled() else _CKPT_SWITCHED_OFF)
        # A busy gate, a reader that kept frames in the log, or no pooled connection free in time: another job is active now. Try
        # again after a pause, while time is left.
        last_seen = (
            str(answer.get("failure")) if record is None
            else "gate busy" if isinstance(record, dict) and "skipped" in record else "log pinned"
        )
        if not _may_go_on(with_pause=True):
            return _because(_CKPT_BLOCKED)
        resume_at = _swap_clock() + pause
        while _swap_clock() < resume_at:
            if _stopped():
                return _because(_CKPT_STOPPED)
            _swap_sleep(min(0.25, max(0.0, resume_at - _swap_clock())))
        pause = min(pause * 2.0, _SWAP_RETRY_PAUSE_MAX_S)


#: Row 1678: the import's refusal while another program has the library open. Fixed words, keyed in every locale.
OPEN_ELSEWHERE_REFUSAL = (
    "another program has your library open (for example a second Open Omniscience on the same data folder), so the import cannot be put "
    "in place — nothing was written to your library. Close that program, and import again."
)


def _barrier_refusal(held: list[str], waited_s: float) -> str:
    """The restore's refusal when another job's leased batch did not end in time: the swap barrier's words since 2026-09-07, shared
    by the wait before the copy (row 819), so both say the same thing for the same cause."""
    from src.database.corpus_lease import foreign_note

    return (
        "another job is still writing to your corpus ("
        + ", ".join(held)
        + f") after waiting {waited_s:.0f}s — nothing was written to "
        "your corpus. Stop that job, or let it finish, and import again."
        + foreign_note(held)
    )


def _wait_for_leases_before_copy(should_stop: Callable[[], bool] | None = None, timeout_s: float | None = None) -> dict:
    """Wait, bounded, for every batch that holds a corpus lease to end BEFORE the working copy is taken (row 819), and say what was seen.

    ``confirmed`` True: nothing held a lease when the copy began, so every leased batch that had committed is in the copy. False:
    ``held`` names what was still held after ``timeout_s`` (default ``COLLECTOR_EXIT_WAIT_S``) or when a Stop ended the wait. The
    CALLER then refuses before the copy (``run_restore``): a batch that commits after the copy is deleted by the swap while the
    Wikipedia lane's own file says it is stored, and refusing here costs no merged work. Never raises: a wait that fails is reported
    as unconfirmed (``error``), and the caller refuses for it too."""
    from src.backup.collector_exit import COLLECTOR_EXIT_WAIT_S

    started = time.monotonic()
    try:
        from src.database.corpus_lease import wait_for_quiescence

        held = wait_for_quiescence(COLLECTOR_EXIT_WAIT_S if timeout_s is None else timeout_s, should_stop=should_stop)
    except Exception as exc:  # noqa: BLE001 - a courtesy wait never fails the restore; it says it could not confirm
        log_failure(_LOG, "the wait for corpus leases before the copy failed", exc, level=logging.WARNING)
        return {"confirmed": False, "held": [], "error": type(exc).__name__, "waited_s": round(time.monotonic() - started, 1)}
    return {"confirmed": not held, "held": list(held), "waited_s": round(time.monotonic() - started, 1)}


#: Row 833: how long one call of the lease barrier waits before the swap looks again at WHAT is held (whose bound applies) and names it.
_SWAP_LEASE_SLICE_S = 5.0


def _lease_wait_ends(held: list[str], began: float, named_ends: float, unnamed_ends: float, *, short: bool = False) -> float:
    """Until when the swap may wait for the leases in ``held`` (row 833), on the ``_swap_clock``. ``named_ends`` for leases that end by
    themselves (this process's other threads, a live server's), which is "until Stop" (infinity) for a restore that owns the machine
    and that a Stop can end; ``unnamed_ends`` for a lease file of another machine or an unreadable one (nothing here ends it); the old
    180 s barrier for a lease THIS thread holds, which would otherwise be waited for by its own holder for ever. ``short``: the first
    barrier of a restore that does not own the machine keeps its old 180 s too. Never raises: a scan that fails is the bounded case."""
    ends = named_ends
    try:
        from src.database.corpus_lease import held_by_current_thread, unjudgeable_leases
        from src.database.writer import write_gate

        names = set(held)
        if names and write_gate.held_by_current_thread():
            # a lease holder may be queued on the gate this thread holds: the old 180 s, never for ever
            ends = min(unnamed_ends, began + _SWAP_QUIESCE_S)
        elif names & set(held_by_current_thread()):
            ends = min(unnamed_ends, began + _SWAP_QUIESCE_S)
        elif names & set(unjudgeable_leases()):
            ends = min(ends, unnamed_ends)
    except Exception as exc:  # noqa: BLE001 - what cannot be judged is waited for with a bound, never for ever
        log_failure(_LOG, "the swap could not judge the leases it waits for", exc, level=logging.DEBUG)
        ends = min(ends, unnamed_ends)
    if short:
        ends = min(ends, began + _SWAP_QUIESCE_S)
    return ends


def _swap_bounds(long_swap: bool, began: float) -> tuple[float, float]:
    """``(named_ends, swap_ends)`` on the ``_swap_clock`` (row 833). For a restore that owns the machine and that a Stop can end:
    a named holder is waited for until Stop (infinity) unless ``OO_SWAP_PATIENCE_S`` is set, and what names no holder until the
    bounded patience. For any other: the old 180 s barrier plus 60 s checkpoint, for both."""
    if not long_swap:
        ends = began + _SWAP_QUIESCE_S + _SWAP_CHECKPOINT_S
        return ends, ends
    named = math.inf if _SWAP_PATIENCE_S is None else began + _SWAP_PATIENCE_S
    return named, began + _bounded_patience_s()


def _wait_for_leases_at_swap(
    began: float,
    named_ends: float,
    unnamed_ends: float,
    *,
    short: bool,
    stop_or_say: Callable[[], bool],
    abort_point: Callable[[], None],
    say: Callable[[str], None],
    renew_s: float | None = None,
    on_named: Callable[[], None] | None = None,
) -> list[str]:
    """The swap's lease barrier (row 819, row 833): wait in slices of ``_SWAP_LEASE_SLICE_S`` until no lease is held, the bound for
    WHAT is held (``_lease_wait_ends``) passes, or a Stop. ``stop_or_say`` is the barrier's ``should_stop`` (it also beats the
    dialog); ``abort_point`` is the restore's, called after every slice so a Stop raises as a stop at once; ``say`` gets the names
    held. Returns the names still held (the caller refuses), or [] (go on). After a slice spent on a named holder with no deadline,
    ``on_named`` is called and the bound of what names no holder is ``renew_s`` from then at the least: time spent on a named wait
    never shortens it (row 833)."""
    from src.database.corpus_lease import active_leases, wait_for_quiescence

    still_held = active_leases()
    lease_ends = _lease_wait_ends(still_held, began, named_ends, unnamed_ends, short=short)
    while True:  # the guard-clause form (src/utils/interrupts.py)
        if not still_held or _swap_clock() >= lease_ends:
            break
        say(", ".join(still_held))
        barrier_s = max(0.0, min(_SWAP_LEASE_SLICE_S, lease_ends - _swap_clock()))
        still_held = wait_for_quiescence(barrier_s, should_stop=stop_or_say)
        abort_point()
        if lease_ends == math.inf:
            if renew_s is not None:
                unnamed_ends = max(unnamed_ends, _swap_clock() + renew_s)
            if on_named is not None:
                on_named()
        lease_ends = _lease_wait_ends(still_held, began, named_ends, unnamed_ends, short=short)
    abort_point()
    return still_held


class _SwapWaitJournal:
    """Row 833: while the swap waits for another job, one ``swap_wait`` line in the run journal at the start of the wait and then
    every ``_SWAP_REPORT_EVERY_S``, with the seconds waited and what it waits for (a thread or lease name), so a wait of hours is
    visible in the diagnostics; and a ``swap_wait_end`` line when a wait that was written ends in the swap. One float and two ints:
    nothing grows while the swap waits, the journal by one short line every ten minutes."""

    def __init__(self, began: float) -> None:
        self._began = began
        self._last: float | None = None
        self.lines = 0

    def tick(self, holder: str | None) -> None:
        now = _swap_clock()
        if self._last is not None and now - self._last < _SWAP_REPORT_EVERY_S:
            return
        self._last = now
        self.lines += 1
        with suppress(Exception):  # a record never changes the swap's answer
            from src.backup import runlog

            runlog.milestone("swap_wait", waited_s=round(now - self._began, 1), holder=holder)

    def done(self) -> None:
        if not self.lines:
            return
        with suppress(Exception):
            from src.backup import runlog

            runlog.milestone("swap_wait_end", waited_s=round(_swap_clock() - self._began, 1), lines=self.lines)


def _file_is_locked(exc: BaseException) -> bool:
    """Is this the OS refusing because something else has the file open?

    Keyed on the WINDOWS ERROR CODE, never on the message: the field report
    arrived in French ("le fichier est utilise par un autre processus"), so any
    substring match would have missed the very report that produced this
    function. ERROR_SHARING_VIOLATION (32) and ERROR_LOCK_VIOLATION (33) are the
    two codes that mean "open somewhere else".

    ``errno`` is deliberately NOT consulted. Windows maps ERROR_SHARING_VIOLATION
    and ERROR_ACCESS_DENIED onto the SAME errno (EACCES), so an errno check reads
    a permissions failure as a busy file -- it would wait out the whole budget and
    then tell the operator to close a program that was never the problem. The
    precise code exists on exactly the platform that has this failure, so it is
    the only one that answers.

    POSIX is not covered because it has no case to cover: unlink succeeds on an
    open file there, which is why this was a Windows-only field failure. EACCES on
    POSIX means the directory is not writable -- an answer that will not change
    however long we wait. A mounted SMB share can surface a real sharing violation
    on Linux; it arrives with no ``winerror``, and is reported at once rather than
    guessed at.
    """
    return getattr(exc, "winerror", None) in (32, 33)


def _retry_while_locked(
    op: Callable[[], object],
    *,
    deadline: float,
    on_retry: Callable[[], object] | None = None,
    after_grace: Callable[[OSError], object] | None = None,
    grace_s: float = 0.0,
) -> None:
    """Run ``op``, waiting out a Windows file lock until ``deadline``.

    The deadline is ABSOLUTE (``time.monotonic()``) rather than a duration,
    because the callers have several steps facing the SAME holder: a duration
    would hand each step a fresh window, so a three-step swap would wait three
    times what its own message says it waited.

    Retries ONLY a lock. Any other error -- a read-only volume, a vanished
    directory, a permissions refusal -- raises at once, because no amount of
    waiting changes those answers and retrying them would just make the operator
    wait out the whole budget to reach an identical failure.

    Re-raises the ORIGINAL exception when the budget runs out, deliberately: it
    carries the OS's own reason and the path it refused, which is more than any
    message composed here would say.

    ``after_grace``, if given, is called ONCE with the refusal when the file has
    stayed locked for ``grace_s`` seconds; it may raise to end the wait early (the
    swap's own-holder check, :func:`_refuse_if_this_process_holds`). Returning
    keeps waiting until ``deadline`` as before.
    """
    attempt = 0
    first_refusal: float | None = None
    asked = False
    while True:
        try:
            op()
            return
        except OSError as exc:
            if not _file_is_locked(exc) or time.monotonic() >= deadline:
                raise
            now = time.monotonic()
            if first_refusal is None:
                first_refusal = now
            if after_grace is not None and not asked and now - first_refusal >= grace_s:
                asked = True
                after_grace(exc)
            attempt += 1
            if on_retry is not None and attempt % 8 == 0:
                # A pool that was disposed can be re-opened by anything in this
                # process that touches the database -- a scheduled snapshot, a
                # progress write -- and then WE are the holder, waiting for
                # ourselves. Re-disposing costs nothing when nothing reopened.
                try:
                    on_retry()
                except Exception as exc:  # noqa: BLE001 - a courtesy, never load-bearing
                    log_failure(_LOG, "re-dispose during a locked-file retry failed", exc, level=logging.DEBUG)
            time.sleep(0.25)


#: How long the swap lets a sharing violation stand before it asks whether THIS process is the holder (R741, row 145). A request that
#: is only reading gives its connection back within this; one queued on the write gate the swap holds never does.
_OWN_HOLDER_GRACE_S = float(os.environ.get("OO_SWAP_OWN_HOLDER_GRACE_S", "5") or 5)

#: The bound on that question. ``psutil``'s ``open_files`` walks the process's handles, which on Windows can be slow and can miss one,
#: so only a POSITIVE answer inside this bound counts; a slow, failed or empty answer is "cannot tell" and the 300 s wait goes on.
_OWN_HOLDER_PROBE_S = 2.0


#: How long one swap of a restore that comes back waits for another program's handle (row 1678): a Stop is looked at in between.
_SWAP_HANDLE_PIECE_S = 10.0


def _this_process_holds(path: Path, *, timeout_s: float = _OWN_HOLDER_PROBE_S) -> bool:
    """True only when ``psutil`` says, within ``timeout_s``, that this process has ``path`` open. Never raises; every other answer
    (no psutil, an error, a timeout, a list without the file) is False, which keeps the caller on its ordinary wait."""
    try:
        import psutil
    except Exception:  # noqa: BLE001 - absent or broken: cannot tell
        return False
    wanted = os.path.normcase(os.path.abspath(str(path)))
    answer: list[bool] = []

    def probe() -> None:
        try:
            answer.append(any(os.path.normcase(os.path.abspath(f.path)) == wanted for f in psutil.Process().open_files()))
        except Exception:  # noqa: BLE001 - a probe that fails is "cannot tell"
            answer.append(False)

    worker = threading.Thread(target=probe, name="swap-own-holder-probe", daemon=True)
    try:
        worker.start()
    except Exception:  # noqa: BLE001 - a thread that cannot start is "cannot tell", never a raise through the swap
        return False
    worker.join(timeout_s)
    return bool(answer) and answer[0]


#: The refusal a swap gives when this process itself holds the file: waiting could not help, since the swap holds what the holder waits on.
OWN_HOLDER_BUSY = (
    "a connection of this app was still using the library file, so it could not be switched; Windows cannot replace a file that is open"
)


def _refuse_if_this_process_holds(exc: OSError) -> None:
    """The swap's ``after_grace``: raise :class:`~src.database.library_generation.LibraryBusy` when the refused file is held by this
    process, and return (the wait goes on) for any other holder or when that cannot be told. The file asked about is the one refused:
    for ``os.replace(working, target)`` that is the DESTINATION, which the OS puts in ``filename2`` (``filename`` is the source); an
    unlink has only ``filename``."""
    name = getattr(exc, "filename2", None) or getattr(exc, "filename", None)
    if not name or not _this_process_holds(Path(name)):
        return
    from src.database.library_generation import LibraryBusy

    raise LibraryBusy(OWN_HOLDER_BUSY)


def _lock_holder_note(exc: BaseException) -> str:
    """Best-effort: is THIS app holding the file, or is something else?

    The two answers call for opposite responses -- one is a bug in the app, the
    other is a program the operator can close -- and the OS refusal names
    neither, so without this the operator is told to close a program that may
    never have been involved.

    ``psutil`` is an optional extra, so an install without it gets NO note
    rather than a guess. The probe only ever inspects our OWN process: naming
    the other holder would need privileges we do not ask for, so the honest
    answer there is "not us", never a name.
    """
    name = getattr(exc, "filename2", None) or getattr(exc, "filename", None)  # a replace is refused for its destination
    if not name:
        return ""
    try:
        import psutil
    except Exception:  # noqa: BLE001 - optional extra; absence is not an error
        return ""
    try:
        wanted = os.path.normcase(os.path.abspath(str(name)))
        ours = any(
            os.path.normcase(os.path.abspath(f.path)) == wanted
            for f in psutil.Process().open_files()
        )
    except Exception:  # noqa: BLE001 - a diagnostic must never replace the failure
        return ""
    if ours:
        return (
            " This app's own process still has that file open, so closing other "
            "programs will not help -- that is a bug in the app, and worth reporting."
        )
    return (
        " This app's own process does NOT have that file open, so the holder is "
        "another program -- on Windows that is usually real-time antivirus "
        "scanning the data folder, or a second copy of the app."
    )


def _clear_stale_side_files(target: Path, *, wait_s: float | None = None, before_try: Callable[[], None] | None = None) -> None:
    """Remove the live -wal/-shm so the incoming database is never opened beside them.

    Leaving them is not an option: SQLite would apply the OLD write-ahead log to the
    NEW database file, which is corruption rather than a failed restore.

    Nothing is lost if this raises: the WAL was checkpointed a moment ago, so the
    database file is complete on its own and the replace has not run.
    """
    from src.database.session import dispose_engine

    budget = _SWAP_HANDLE_WAIT_S if wait_s is None else wait_s
    # ONE deadline for both suffixes. -wal and -shm are held by the same process
    # for the same reason, so a per-file budget would spend twice what the caller
    # allotted -- and the caller then computes the REPLACE's budget from what is
    # left, so over-spending here silently leaves the step that matters with none.
    deadline = time.monotonic() + budget
    def remove(stale: Path) -> None:
        if before_try is not None:
            before_try()
        stale.unlink(missing_ok=True)

    for suffix in ("-wal", "-shm"):
        _retry_while_locked(
            functools.partial(remove, target.with_name(target.name + suffix)),
            deadline=deadline,
            on_retry=dispose_engine,
            after_grace=_refuse_if_this_process_holds,
            grace_s=_OWN_HOLDER_GRACE_S,
        )


def _foreign_log(target: Path) -> bool:
    """Whether a log with content lies beside ``target`` right before its replace (row 1678). The swap removed it a moment ago, so another
    program opened the old file since and wrote: that log would be read as the new file's. An empty one carries nothing."""
    try:
        return os.stat(str(target) + "-wal").st_size > 0
    except FileNotFoundError:
        return False
    except OSError:
        return True  # it cannot be told: nothing is replaced beside it


def swap_in_corpus(
    working: Path, target: Path, *, check: Callable[[], None] | None = None, handle_wait_s: float | None = None,
) -> None:
    """THE swap, for the restore and for the repair (``database/repair.py``): the library's name is moved onto ``working`` inside the
    one window of ``database/library_generation.py``, and nowhere else.

    WHY ONE HELPER. Both swaps had the same hazard, and the repair's read found it first (the deep read of E3, B1 and NEW-1): the pool's
    ``dispose_engine`` closes idle connections only, so a connection a request has checked out stays on the OLD inode and, in WAL mode,
    SQLite never notices that the name now points elsewhere; a connection OPENED between the removal of the live ``-wal``/``-shm`` and
    the replace binds the new file's log names to the old file. Inside the window nothing is being opened or can be, every connection
    made before it is refused from its first line (the generation moves FIRST), and a connection made after it opens the new file.
    ``check``, if given, runs inside the window after the generation moved and before anything is changed on disk: the repair compares
    the old file's data version there, so a save that landed in the old file can only have done so BEFORE the move, where the check
    sees it. A raise from ``check`` leaves the file the library, and the window gives the earlier connections their validity back; a
    replace that fails AFTER the live log names were removed does not (a pooled connection holds that log by an inode no name points at, so a
    save through it would land where no later connection reads): the earlier connections stay refused and the work is done again.
    ``library_generation.LibraryBusy`` is raised when a connection was still being opened after the wait, and (Windows) when a file step
    is refused because THIS process still holds the file after :data:`_OWN_HOLDER_GRACE_S` (R741, row 145): the holder is then a
    connection waiting on what the caller holds, so the 300 s wait could only end in the same refusal. Any other holder keeps that wait
    (``handle_wait_s``, for a caller that asks again itself).

    ANOTHER PROCESS (row 1678, R1261): the window says nothing to one, so ``shut_out.others_shut_out`` keeps every other process off the
    old file from before ``check`` until a minute after the replace. ``shut_out.LibraryOpenElsewhere`` (a ``LibraryBusy``) when it cannot:
    the file kept its name and everything in it."""
    from src.database import library_generation
    from src.database.session import dispose_engine
    from src.database.shut_out import LibraryOpenElsewhere, others_shut_out, seen_as, still_as

    with library_generation.swap_window(working):
        dispose_engine()  # before the lock: closing a connection of ours drops it
        with others_shut_out(target) as others:
            log = target.with_name(target.name + "-wal")
            library_was, log_was = seen_as(target), seen_as(log)  # before ``check``, so nothing written during it is missed
            if check is not None:
                check()
            others.again()  # ``check`` closes a connection of its own

            def before_removal() -> None:
                """Nobody saved since: neither into the file nor into the log that is about to go."""
                if not still_as(target, library_was) or (_foreign_log(target) and not still_as(log, log_was)):
                    raise LibraryOpenElsewhere

            def before_try() -> None:
                others.again()
                if _foreign_log(target) or not still_as(target, library_was):
                    raise LibraryOpenElsewhere

            # ONE budget for the whole swap, not one per file: -wal, -shm and the replace all face the same holder, so a per-step budget would
            # stall a doomed swap for three times as long while telling the operator it had waited once. Each step gets whatever is left.
            swap_deadline = time.monotonic() + (_SWAP_HANDLE_WAIT_S if handle_wait_s is None else handle_wait_s)
            library_generation.disk_changing()  # from here a failed replace does not give the earlier connections their validity back
            _clear_stale_side_files(target, wait_s=max(0.0, swap_deadline - time.monotonic()), before_try=before_removal)
            from src.database.at_rest_state import probes_held

            try:
                # Security reads (row 400): no at-rest probe (prove_corpus, the status) holds the library open while it is replaced: on
                # Windows an open probe refuses the replace (the same hold as encrypt_tool's swap, row 149).
                with probes_held():
                    _replace_live_corpus(
                        working, target, wait_s=max(0.0, swap_deadline - time.monotonic()), own_holder_check=True, before_try=before_try
                    )  # atomic on the same filesystem
            finally:
                # R828 (4): the file the record named is no longer the library (a replace that raised may still have happened, and
                # forgetting fails closed: the new file is recorded again at its next keyed read).
                from src.database import at_rest_state

                at_rest_state.forget("corpus", at_rest_state.library_name(target))


def _flush_live_corpus_parent(target: Path) -> None:
    """Flush the folder that holds the live corpus after the swap renamed the merged copy onto it (row 1073).

    The merged copy's data is on disk through SQLite's own commit and checkpoint syncs before the move, but the move is a change to the folder, and until the folder
    is flushed a power cut can bring the OLD corpus back under the name while the restore reported success. The swap
    has already happened when this runs, so a failure here is logged and the restore stands: undoing an atomic
    rename that worked to report a flush that did not would lose the merged corpus. A platform or filesystem that
    cannot flush a folder is named once by :func:`flush_folder` itself.
    """
    from src.safety.file_lock import flush_folder

    try:
        flush_folder(target.parent)
    except OSError as exc:
        log_failure(_LOG, "the corpus folder could not be flushed after the swap; a power cut now may bring the old corpus back", exc, level=logging.WARNING)


def _replace_live_corpus(working: Path, target: Path, *, wait_s: float | None = None, own_holder_check: bool = False,
                         before_try: Callable[[], None] | None = None) -> None:
    """Put the merged corpus in place, waiting out a lock on the DESTINATION.

    This is the operation the first cut of the lock fix left bare, and it is the
    one that matters. Windows ``MoveFileEx`` refuses to replace a file another
    process still holds open -- so guarding only the unlinks moved the failure from
    ``...db-wal`` to ``...db`` and changed nothing else. The unlinks above meet
    ERROR_SHARING_VIOLATION; the replace is refused with ERROR_ACCESS_DENIED, which
    ``shut_out.replace_unless_held`` turns into the first when the file is open.

    Retrying is free here. ``os.replace`` is atomic: it either happened or it did
    not, so a refusal leaves both files exactly as they were. And by this point the
    live corpus has been checkpointed and its side files removed, which costs it
    nothing -- the database file is complete on its own and SQLite recreates a WAL
    on the next open -- so even a permanent refusal leaves an intact corpus.
    """
    from src.api.served_cache import invalidate as invalidate_served_counts
    from src.database.connect import invalidate_header_cache
    from src.database.session import dispose_engine
    from src.database.shut_out import replace_unless_held

    budget = _SWAP_HANDLE_WAIT_S if wait_s is None else wait_s
    look = before_try or (lambda: None)

    def replace() -> None:
        look()
        replace_unless_held(lambda: os.replace(working, target), target, look)

    try:
        _retry_while_locked(
            replace,
            deadline=time.monotonic() + budget,
            on_retry=dispose_engine,
            # inside the swap only: there the holder may be this process, waiting on what the swap holds (R741, row 145)
            after_grace=_refuse_if_this_process_holds if own_holder_check else None,
            grace_s=_OWN_HOLDER_GRACE_S,
        )
    finally:
        # S3.6: the live store file has just been REPLACED, so any cached header
        # describes a file that no longer exists. In a `finally` because a
        # replace that raised may still have happened (os.replace is atomic, but
        # the retry wrapper can fail after a successful attempt on another path)
        # -- and re-reading a header is cheap while answering from a stale one
        # is a wrong lock verdict.
        invalidate_header_cache()
        # S3.2: the served COUNT(*) cache is keyed on the write gate's `grants`
        # counter, and this swap goes through raw connections that never touch
        # the gate -- so the probe is blind to precisely this path and would keep
        # serving the pre-restore counts. It is dropped by name for that reason,
        # never left to a probe that cannot see the write.
        invalidate_served_counts()
    _flush_live_corpus_parent(target)  # row 1073: the rename itself is a change to the folder
    # The swap happened: whatever the corpus latch said about the file that was live (database/damage.py)
    # was about a file that no longer is. The first failed read of the new one puts it back.
    from src.database import damage

    damage.registry.retry(reason="the corpus file was replaced", files=(damage.FILE_CORPUS,), file_replaced=True)
    damage.registry.verification_forget(damage.FILE_CORPUS)  # a verdict on the file that was live is not one on this


# 2026-07-26 hardware diagnostics W5: _prune_snapshots() (below) only fires as a
# side effect of a LATER restore -- a "keep 3" policy correctly retains all 3
# forever once no further restore ever happens, which is exactly the diagnosed
# 97.8 GB (three restores, then none for 36 hours, on one field instance). This
# is the time-driven backstop: 7 days is a judgment call (a safety-net snapshot's
# value decays with OPERATOR REVIEW TIME, not process lifetime -- unlike the
# .bak-build-*/.restore-* crash residue sweep_stale_backup_temps() ages out at
# 24h), operator-tunable via OO_PRE_RESTORE_SNAPSHOT_MAX_AGE_HOURS.
_SNAPSHOT_MAX_AGE_HOURS_DEFAULT = 168.0


class MergeError(RuntimeError):
    """Raised when a merge cannot proceed safely. The live DB is untouched."""


class RestoreAborted(RuntimeError):
    """The operator stopped this restore BEFORE the swap; nothing was applied.

    Distinct from :class:`MergeError` on purpose: a MergeError is the engine
    REFUSING an unsafe artifact (a failure the user must read), while this is
    the user's own Stop being honoured (a normal outcome the UI reports as
    "cancelled", never as an error).

    Field ruling 2026-07-29 item 15 -- "stop/abort is IMMEDIATE, losing the
    current import and everything related to it" -- is honest ONLY on the
    pre-swap side, and that is exactly where this is raised. Everything before
    ``swap`` runs on a disposable ``.restore-<hex>`` staging directory and a
    ``working.db`` copy, so abandoning it costs nothing and leaves the live
    corpus byte-identical. After ``os.replace`` there is no undo -- building
    one would be unsound (see the ruling's own analysis) -- so the swap is
    UNINTERRUPTIBLE by design and a Stop arriving later stops only the
    remaining post-swap work. The UI must say which of the two happened rather
    than implying an undo that does not exist."""


class RestoreRefused(RestoreAborted):
    """The engine REFUSED to swap because your corpus was still being written to.

    Nothing was applied -- exactly as for the operator's own Stop -- and that
    shared property is why this subclasses :class:`RestoreAborted`: every handler
    that already treats a RestoreAborted as "the live corpus is byte-identical,
    the staging dir is disposable" stays correct without learning a new class.

    What it does NOT share is the ACTOR. Both swap barriers (the quiescence wait
    and the pre-swap WAL checkpoint) raised a bare RestoreAborted, whose one
    handler labels the run ``cancelled`` and journals ``stopped-by-operator`` --
    so a restore that refused because another job held the corpus was reported
    as the operator's own cancellation. The operator then goes looking for a job
    they never started, and (because the cancelled branch clears ``_error``) the
    honest reason is dropped on the way to the UI. A refusal is the engine's, and
    the message it carries is the actionable half.

    Handled like :class:`MergeError` at every surface: a well-formed refusal the
    user must read, never a crash and never a cancellation. Recorded in the run
    journal as ``refused``."""


@functools.lru_cache(maxsize=1)
def _db_integrity_error_types() -> tuple[type, ...]:
    """The IntegrityError classes a UNIQUE/FK/NOT-NULL violation can surface as.

    ``sqlite3`` is stdlib (always present); ``sqlcipher3`` is the ENCRYPTED store's
    driver (the default) and defines its OWN ``IntegrityError`` class -- NOT a
    subclass of ``sqlite3.IntegrityError`` -- the exact cross-driver class
    divergence ``src/database/write.py``'s ``is_locked_error`` already had to fix
    for ``OperationalError`` (field log 2026-07-14, "297 fetched articles left
    unindexed"). Without this, ``isinstance(exc, sqlite3.IntegrityError)`` silently
    never fires for the encrypted store merge_corpus runs against, so a genuine
    data-merge collision falls through to the generic "could not restore this
    backup: ..." wording instead of the honest, more informative classification
    below (field bug 2026-07-16). Guarded: sqlcipher3 may be absent in a core
    install; cached since the imports are resolved once."""
    types: list[type] = [sqlite3.IntegrityError]
    try:
        from sqlcipher3.dbapi2 import IntegrityError as _SqlcipherIntegrityError

        types.append(_SqlcipherIntegrityError)
    except Exception:  # noqa: BLE001 - sqlcipher3 absent in a core install -> stdlib path only
        pass
    return tuple(types)


#: Row 1047 (audit D3-4): the OS codes and SQLite's own words for a full drive. SQLite's text is fixed English in every locale.
_DISK_FULL_ERRNOS = frozenset(x for x in (getattr(errno, "ENOSPC", None),) if x is not None)
#: A full disk QUOTA is its own sentence: the drive itself may have room (read B on 7432d1565).
_QUOTA_ERRNOS = frozenset(x for x in (getattr(errno, "EDQUOT", None),) if x is not None)
_QUOTA_WINERRORS = frozenset({1295})  # ERROR_DISK_QUOTA_EXCEEDED
_DISK_FULL_WINERRORS = frozenset({39, 112})  # ERROR_HANDLE_DISK_FULL, ERROR_DISK_FULL
_SQLITE_FULL = 13


def _space_cause(exc: BaseException) -> str | None:
    """``"quota"`` when a full disk quota is in ``exc``'s chain, ``"drive"`` for a full drive (an OS error by its code, or a
    database driver's SQLITE_FULL by its code or its fixed words), else None. The chain is what a traceback shows: every
    ``__cause__``, and ``__context__`` only where it was not suppressed. Bounded walk; never raises. The free space is not
    said: read after the failure, it is the room once the restore's partial files were removed (read B on 7432d1565). SQLITE_FULL also covers a full temp store or a database at its page limit,
    both rare here; those are said as a full drive too."""
    seen: set[int] = set()
    todo: list[BaseException | None] = [exc]
    found: str | None = None
    while todo and len(seen) < 32:
        link = todo.pop()
        if link is None or id(link) in seen:
            continue
        seen.add(id(link))
        try:
            if isinstance(link, OSError) and (
                link.errno in _QUOTA_ERRNOS or getattr(link, "winerror", None) in _QUOTA_WINERRORS
            ):
                return "quota"
            if (
                (isinstance(link, OSError) and (link.errno in _DISK_FULL_ERRNOS or getattr(link, "winerror", None) in _DISK_FULL_WINERRORS))
                or getattr(link, "sqlite_errorcode", None) == _SQLITE_FULL
                or (is_driver_error(link) and str(link).strip().lower() == "database or disk is full")  # whole text: names a backup carries can quote it
            ):
                found = "drive"
            todo.append(link.__cause__)
            if not link.__suppress_context__:
                todo.append(link.__context__)
        except Exception:  # noqa: BLE001 - an unreadable link is not evidence
            pass
    return found


def classify_restore_error(action: str, exc: Exception) -> str:
    """Classify an unexpected restore failure into an HONEST detail (P0-2).

    Shared by both restore entry points: the single-shot ``/api/backup/legacy/restore``
    endpoint (via ``_restore_error``, which wraps this in an HTTPException) and the
    background ``volume-restore`` job (``volume_job.py``, which stores the plain
    string as the job's ``error``) -- the classification must not depend on which
    surface a restore failure came through (field bug 2026-07-15: the volume-restore
    job stored the bare ``str(exc)``, e.g. an unqualified "UNIQUE constraint
    failed:", instead of this same honest classification).

    The old wording blamed an "incompatible version" for EVERY non-MergeError, so a
    plain database constraint clash (the merge UNIQUE collision the maintainer hit on
    their own backup) read as a version mismatch. Distinguish the real causes:
      * a constraint/integrity clash = a MERGE data conflict (a duplicate row), not a
        version problem;
      * a missing table/column = an actual schema/version gap (keep that wording);
      * anything else = an honest, non-speculative "could not <action>".

    A ``UnicodeError`` anywhere in the failure's chain names a character and its offset, which is a piece of a key that no
    scrub knows, so such a failure is recorded by its class and a fixed note and never by its words."""
    note = unicode_note(exc)
    if note is not None:
        return f"could not {action} this backup: {note}"
    msg = str(exc)
    low = msg.lower()
    # The classification above reads the real text; what is WRITTEN is the class only when the failure is a database driver's, whose words
    # can quote a fragment of a statement that no scrub finds (``secret_scrub.record_text``).
    shown = record_text(exc, typed=False) if (is_driver_error(exc) or quotes_a_driver(exc)) else msg
    # A real version/schema gap: a staged migration failed, or the corpus uses a
    # table/column this build doesn't know. "incompatible version" is accurate here.
    is_version = (
        "migration" in low
        or "incompatible" in low
        or "no such table" in low
        or "no such column" in low
        or "schema" in low
    )
    # Something else still has the corpus open. Windows refuses to unlink or replace
    # such a file; POSIX does not, which is why this surfaced only in the field and
    # only there. Worth its own sentence because the raw one says nothing an operator
    # can act on -- and because the reassurance is the important half: this is raised
    # BEFORE the swap, with the WAL already checkpointed, so the corpus is untouched
    # and complete.
    if _file_is_locked(exc):
        return (
            f"could not {action} this backup because another program still has your "
            f"corpus open, so its files could not be replaced. Nothing was changed — "
            f"your corpus is exactly as it was. Close any other window or copy of the "
            f"app (and anything reading data/open_omniscience.db), then import again."
            f"{_lock_holder_note(exc)} Waited {_SWAP_HANDLE_WAIT_S:.0f}s for it to be "
            f"released: {shown}"
        )
    # Row 1047 (audit D3-4): a drive that ran out of space is said as such, in plain words (no free-space figure, see
    # _space_cause); the driver's own words ("database or disk is full", an errno) said nothing a person could act on.
    space = _space_cause(exc)
    if space == "quota":
        return f"could not {action} this backup: a disk quota ran out. Free up space within your quota, then import again."
    if space == "drive":
        return f"could not {action} this backup: a drive ran out of space. Free up space, then import again."
    if isinstance(exc, _db_integrity_error_types()):
        return (
            f"the backup's data conflicts with your corpus on a database constraint "
            f"(e.g. a duplicate row) while merging — this is a data-merge issue, not a "
            f"version mismatch: {shown}"
        )
    if is_version:
        return f"could not {action} this backup (it may be from an incompatible version): {shown}"
    return f"could not {action} this backup: {shown}"


def restore_failure_text(action: str, failure: Exception, *secrets: str | None) -> str:
    """The sentence a restore that failed is answered with (the legacy route's 500 and the volume job's status): a refusal
    keeps its own message, anything else is classified (:func:`classify_restore_error`), and every secret handed in and every
    passphrase the process holds is taken out of the result. The ONE call both writers use, so neither makes the text by hand."""
    if isinstance(failure, MergeError):
        return exception_text(failure, *secrets, typed=False)
    return scrubbed(classify_restore_error(action, failure), *secrets)


@dataclass
class DomainResult:
    new: int = 0
    duplicate: int = 0
    conflict: int = 0
    # Rows the incoming corpus carried that this merge DELIBERATELY did not copy,
    # with the reason. Distinct from every other field here: new/duplicate/conflict
    # describe what the merge DID, `deferred` describes what it chose not to do and
    # who does it instead. Emitted only when set, so every existing report shape is
    # byte-unchanged (the same additive convention as `samples`/`conflicts`).
    deferred: int = 0
    note: str = ""
    auto_off: int = 0  # imported AI prompts that would have run by themselves here, now off (row 1512)
    samples: list[str] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    # Sources the merge added as a NEW FEED under an outlet this store already holds (R148), each with its reason.
    siblings_total: int = 0
    siblings: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        d: dict = {"new": self.new, "duplicate": self.duplicate, "conflict": self.conflict}
        if self.siblings_total:
            d["added_as_sibling"] = self.siblings_total
            d["siblings"] = self.siblings[:_SAMPLE_LIMIT]
        if self.deferred:
            d["deferred"] = self.deferred
        if self.note:
            d["note"] = self.note
        if self.auto_off:
            d["auto_off"] = self.auto_off
        if self.samples:
            d["samples"] = self.samples
        if self.conflicts:
            d["conflicts"] = self.conflicts[:_SAMPLE_LIMIT]
        return d


# --------------------------------------------------------------------------- #
#  Stage preparation (schema floor + upgrade on the staged copy)
# --------------------------------------------------------------------------- #
#: An incoming corpus at least this many times the machine's RAM is reported as
#: a scale note. Not a threshold with behaviour attached -- purely the point at
#: which the ratio is worth stating out loud.
_IMPORT_SCALE_NOTE_RATIO = 2.0


def _report_import_scale(corpus_path: Path) -> dict:
    """State the import's SCALE up front, in the run journal, before the first
    expensive stage.

    Field 2026-08-03: a ~35-42 GB corpus was merged into a 2.49 GB one on an
    8.3 GB machine. Every number needed to see that coming was already on disk
    when the run started -- the staged file's size, the machine's RAM, the free
    space -- and none of them was ever recorded. The operator spent 46 minutes on
    quick_check and then 15.9 hours in one merge step before there was anything
    to look at.

    REPORTS, NEVER REFUSES. A big import on a small machine is slow, not wrong,
    and the operator may have every reason to run it anyway; blocking it would be
    the app overruling a decision that is not its own. Every field degrades to
    absent rather than to a guess.
    """
    facts: dict = {}
    try:
        facts["staged_bytes"] = corpus_path.stat().st_size
    except OSError:
        pass
    try:
        total = _total_ram_mb()
        if total:
            facts["ram_total_mb"] = total
    except Exception:  # noqa: BLE001
        pass
    try:
        import shutil as _shutil

        facts["dest_free_bytes"] = int(_shutil.disk_usage(str(corpus_path.parent)).free)
    except Exception:  # noqa: BLE001
        pass
    staged_mb = facts.get("staged_bytes", 0) / (1024 * 1024)
    ram_mb = facts.get("ram_total_mb") or 0
    if staged_mb and ram_mb:
        ratio = staged_mb / ram_mb
        facts["staged_to_ram_ratio"] = round(ratio, 1)
        if ratio >= _IMPORT_SCALE_NOTE_RATIO:
            facts["note"] = (
                f"the incoming corpus is {ratio:.1f}x this machine's RAM; the merge "
                "streams it once, so expect it to be disk-bound and long. Nothing is "
                "wrong -- this is stated so a long run is not mistaken for a stall."
            )
    try:
        from src.backup import runlog

        runlog.milestone("import_scale", **facts)
    except Exception:  # noqa: BLE001 - reporting never breaks an import
        pass
    return facts


def _staged_keyed(path: Path) -> bool:
    """Whether the import keyed this staged file (R829 A): its readers then need the encrypting driver even on a
    plaintext install."""
    from src.backup.staged_key import is_keyed

    return is_keyed(path)


def _check_staged_schema_file(path: Path) -> None:
    """Refuse a staged corpus whose schema holds what the app does not make (``staged_key.check_staged_schema``), before
    any row of it is read, then drop its triggers and views (``staged_key.disarm_staged``, row 432). Raises
    :class:`MergeError` with fixed words."""
    from src.backup.staged_key import StagedKeyError, db_errors, disarm_staged

    try:
        # Row 432: checked, then every trigger and view of the backup's dropped from our copy before the upgrade or the
        # merge writes it (a no-op when the reader already did it on staging; this is the merge's own entry).
        disarm_staged(path)
    except StagedKeyError as exc:
        from src.monitoring.secret_scrub import record_text

        raise MergeError(record_text(exc)) from None  # fixed words of its own, scrubbed as every record is
    except db_errors():
        raise MergeError("the backup's corpus schema could not be read, so it was not merged") from None


def _sub_timer(timings: object):
    """A ``with _sub("name"):`` that records a sub-stage, or does nothing.

    Hoisted out of :func:`prepare_staged_corpus` when ``verify_copy`` needed the
    same thing. Duplicating it would have been the cheaper edit and the worse one:
    the no-phase-ping guarantee below is subtle, and two copies drift.

    Prefers ``StageTimings.sub()`` when the recorder has it -- same timing, but it
    ALSO emits a begin to the run journal, and that begin is what names the stage a
    KILLED run died in. Bare ``record()`` is end-only, so an interrupted sub-stage
    left no trace at all, which is precisely the case these exist for.

    RECORD, never STAGE: ``timings.stage()`` fires the phase-progress callback, and
    a sub-stage is not a phase. Pinging one would make the user-visible counter show
    a phase outside ``restore_stage_plan()``'s honest denominator.
    """
    _record = getattr(timings, "record", None)
    _sub_cm = getattr(timings, "sub", None)

    @contextmanager
    def _sub(name: str):
        if _sub_cm is not None:
            with _sub_cm(name):
                yield
            return
        if _record is None:
            yield
            return
        _t0 = time.monotonic()
        try:
            yield
        finally:
            # In a finally: time spent before a failure is real time the operator
            # waited, and a check that raises is exactly when knowing that helps.
            _record(name, time.monotonic() - _t0)

    return _sub


#: R834: set while the staged copy's integrity walk runs beside the merge. Called before any merge write to ``inc``, it
#: waits for the walk's verdict and refuses on a failed one, so the verdict always comes from a file nothing wrote to while
#: it was read. Unset (no walk beside), nothing waits. Since row 439 no step writes ``inc`` (the country-code step converts
#: in memory), so nothing waits on it; it stays for any write a later step brings.
_INC_WRITE_GATE: contextvars.ContextVar[Callable[[], None] | None] = contextvars.ContextVar("oo_inc_write_gate", default=None)


@contextmanager
def _quick_check_alongside(path: Path, timings: object = None) -> Iterator[None]:
    """Run the staged copy's ``PRAGMA quick_check`` on its own thread while the body (the merge) runs.

    R827 R3(a). The walk read every page of the staged copy BEFORE the merge, 32 minutes of the
    field's largest import, on the critical path. The merge only READS the staged copy (it is
    attached as ``inc`` and never written), so the two read it side by side: SQLite releases the
    GIL while a statement runs.

    Nothing reaches the live corpus without passing: on a normal exit the block WAITS for the walk
    and raises :class:`MergeError` with the validator's own fixed words when it failed -- the same
    refusal ``prepare_staged_corpus`` raised before, now raised before the verify stage and so
    before any swap, and the import queue discards the checkpoint group on it as it does for any
    raised failure. When the body raises instead, the walk is stopped (interrupted, and asked again
    until its thread ends) and the body's own exception goes on unchanged.

    Timed as two sub-stages, recorded on the caller's thread: ``merge:quick_check`` (the walk's own
    time) and ``merge:quick_check_wait`` (how long the merge then waited for it)."""
    from src.backup.sqlite_backup import BackupError, validate_sqlite_file

    stop = threading.Event()
    guard = threading.Lock()
    state: dict[str, object] = {"conn": None, "error": None, "seconds": None}

    def _connected(conn: Any) -> None:
        with guard:
            state["conn"] = conn
            if stop.is_set():
                conn.interrupt()

    def _walk() -> None:
        t0 = time.monotonic()
        try:
            validate_sqlite_file(path, connection_cb=_connected, should_stop=stop.is_set, alongside=True)
        except BackupError as exc:
            from src.monitoring.secret_scrub import record_text

            state["error"] = record_text(exc)  # the validator's own fixed words; a driver's text is withheld
        except BaseException:  # noqa: BLE001 - any other failure is a refusal too, never a pass
            state["error"] = "the integrity check could not run, so the backup was not merged"
        finally:
            state["seconds"] = time.monotonic() - t0
            with guard:
                state["conn"] = None

    walker = threading.Thread(target=_walk, name="oo-import-quick-check", daemon=True)
    gate_waited = {"seconds": 0.0, "used": False}

    def _before_inc_write() -> None:
        if not gate_waited["used"]:
            gate_waited["used"] = True
            t0 = time.monotonic()
            walker.join()
            gate_waited["seconds"] = time.monotonic() - t0
        if state["error"] is not None:
            raise MergeError(str(state["error"]))

    finished = False
    gate_token = _INC_WRITE_GATE.set(_before_inc_write)
    try:
        walker.start()  # inside the try: the finally below stops and joins whatever it started
        yield
        finished = True
    finally:
        _INC_WRITE_GATE.reset(gate_token)
        if not finished:
            stop.set()
        t_wait = time.monotonic()
        while walker.is_alive():
            if not finished:
                with guard:
                    conn = state["conn"]
                    if conn is not None:  # the stdlib's or sqlcipher3's connection (a keyed staged copy, R829 A)
                        with suppress(Exception):
                            conn.interrupt()  # type: ignore[attr-defined]
            walker.join(timeout=0.5)
        _record = getattr(timings, "record", None)
        if _record is not None:
            with suppress(Exception):
                _record("merge:quick_check_wait", time.monotonic() - t_wait)
                if gate_waited["used"]:
                    _record("merge:quick_check_wait_before_write", gate_waited["seconds"])
                if isinstance(state["seconds"], float):
                    _record("merge:quick_check", state["seconds"])
    if state["error"] is not None:
        raise MergeError(str(state["error"]))


#: R830: the words an import refused on a safety copy that did not read back as the corpus it was copied from.
_NET_NOT_VERIFIED = (
    "the safety copy of your corpus could not be verified against the corpus it was copied from, so the backup "
    "was not merged; your corpus was not changed"
)


@contextmanager
def _net_read_back_alongside(net: tuple[Path, dict] | None, timings: object = None) -> Iterator[None]:
    """R830 (amends R827 R5/R6): read the run's safety net back from disk and hash it on its own thread while the body
    (the merge) runs, and refuse before the swap when it does not match.

    :func:`_take_safety_net_with_the_copy` copies the live corpus with its sha256 taken from the bytes as they are
    read, flushes the copy and checks its size and that it opens under the key -- the cheap checks, on the critical
    path. The read-back of the whole copy, compared with that hash, is the part that costs a full read; it runs here
    beside the merge instead (the merge never reads or writes the net: it works on a clone of it).

    Nothing reaches the live corpus without passing: on a normal exit the block WAITS for the read-back, and a
    mismatch (or a read-back that could not run) removes the net, forgets it as the run's safety net and raises
    :class:`MergeError` -- before the verify stage and so before any swap, with the live corpus untouched. When the
    body raises instead, the read-back is stopped and the body's own exception goes on unchanged; a net whose
    read-back had not passed by then is removed and forgotten the same way, because nothing later in the run
    re-verifies the net it reuses. ``net`` None (no net taken in this call) does nothing.

    Timed as ``merge:net_read_back`` (its own time) and ``merge:net_read_back_wait`` (how long the merge waited)."""
    if net is None:
        yield
        return
    from src.database.connect import store_copy_reads_back

    path, facts = net
    stop = threading.Event()
    state: dict[str, object] = {"ok": False, "error": None, "seconds": None}

    def _read() -> None:
        t0 = time.monotonic()
        try:
            store_copy_reads_back(path, facts, should_stop=stop.is_set)
            state["ok"] = True
        except BaseException:  # noqa: BLE001 - a mismatch or a read that could not run is a refusal, never a pass
            state["error"] = _NET_NOT_VERIFIED
        finally:
            state["seconds"] = time.monotonic() - t0

    reader = threading.Thread(target=_read, name="oo-import-net-read-back", daemon=True)
    reader.start()
    finished = False
    try:
        yield
        finished = True
    finally:
        if not finished:
            stop.set()
        t_wait = time.monotonic()
        reader.join()
        _record = getattr(timings, "record", None)
        if _record is not None:
            with suppress(Exception):
                _record("merge:net_read_back_wait", time.monotonic() - t_wait)
                if isinstance(state["seconds"], float):
                    _record("merge:net_read_back", state["seconds"])
        if not state["ok"]:
            _drop_unverified_net(path)
    if not state["ok"]:
        raise MergeError(str(state["error"] or _NET_NOT_VERIFIED))
    facts["read_back"] = True
    _NET_READ_BACK[str(path)] = True  # R833: a copy that read back whole is a safety copy, settled as one
    # Only now is it the run's safety net: a later item of the run reuses it without reading it again, so it is
    # recorded as the run's net only once it has read back whole (security read of #2379).
    _remember_run_snapshot(path)


# --- R827 R7(a): the durable "unverified activation" record ------------------------------ #

#: Written before an intermediate checkpoint's swap (its check covered only the tables it wrote); removed once a
#: whole-file quick_check and foreign_key_check of the live corpus pass. Its presence at a start means the last
#: activation was never followed by that check (a stop, a failure, a killed process): the start runs it once.
_UNVERIFIED_ACTIVATION = "import-unverified-activation.json"


def _unverified_activation_path() -> Path:
    return data_dir() / _UNVERIFIED_ACTIVATION


def unverified_activation() -> dict | None:
    """The record, or None when the live corpus has had its whole-file check since its last activation."""
    try:
        raw = _unverified_activation_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return {"since": None, "safety_net": None, "unreadable": True}  # present but unreadable: still owed
    try:
        got = json.loads(raw)
    except ValueError:
        return {"since": None, "safety_net": None, "unreadable": True}
    return got if isinstance(got, dict) else {"since": None, "safety_net": None, "unreadable": True}


def _write_unverified_activation(record: dict) -> None:
    # The shared writer: a temp name of its own per write, flushed, moved over the record, the folder flushed.
    from src.safety.file_lock import atomic_replace

    atomic_replace(_unverified_activation_path(), json.dumps(record))


def _note_unverified_activation(safety_net: Path | None) -> None:
    """Write the record before the live corpus changes. The run's safety net (its start state) is kept from an
    earlier record of the same run, so the state to return to is the one before the run's FIRST activation."""
    from src.safety.file_lock import file_lock

    with file_lock(_unverified_activation_path()):  # the new record depends on the old one
        prior = unverified_activation() or {}
        net = prior.get("safety_net") if prior.get("safety_net") else (str(safety_net) if safety_net is not None else None)
        # A fresh token per activation: a check that read an older record never clears this one.
        _write_unverified_activation(
            {"since": prior.get("since") or datetime.now(UTC).isoformat(), "safety_net": net, "token": secrets.token_hex(8)}
        )


def _supersede_unverified_activation() -> None:
    """Give an existing record a new token, keeping what it says, so a check that read it stops short of every write
    (final-head re-read, 2026-11-24). Nothing when there is no record. Never raises: a record left as it was keeps its
    check owed, and the activation's own clear after the swap removes it."""
    from src.safety.file_lock import file_lock

    try:
        with file_lock(_unverified_activation_path()):
            prior = unverified_activation()
            if prior is not None:
                _write_unverified_activation({**prior, "token": secrets.token_hex(8)})
    except Exception:  # noqa: BLE001 - the record stays as it was (still owed) and the activation's own clear removes it
        return


def _net_owed_by_unverified_activation() -> str | None:
    """The file NAME of the safety net an unverified-activation record points at, so the snapshot pruners keep
    it: it is the state the report tells the operator to return to if the owed check fails. Never raises."""
    try:
        net = (unverified_activation() or {}).get("safety_net")
    except Exception:  # noqa: BLE001 - an unreadable record protects nothing, and prunes nothing extra
        return None
    return Path(net).name if isinstance(net, str) and net else None


def _clear_unverified_activation(*, owed: dict | None = None) -> bool:
    """Remove the record. With ``owed`` (the record a check read before it started), only if the record is still that
    one, under its lock: an activation noted while the check ran wrote a new token, and its check is still owed
    (security read, 2026-11-24). Returns whether the record is gone. Never raises (a record that stays is the safe
    side: the check runs again)."""
    from src.safety.file_lock import file_lock

    path = _unverified_activation_path()
    try:
        with file_lock(path):
            current = unverified_activation()
            if current is None:
                return True  # already gone: a passing whole-file check (this one's twin, or a full activation) removed it
            if owed is not None and current.get("token") != owed.get("token"):
                return False
            if owed is not None and "_ident" in owed and _live_file_identity() != owed["_ident"]:
                return False  # the file this check read is no longer the live one
            with suppress(FileNotFoundError):
                path.unlink()
    except OSError:
        return False
    return True


def check_live_after_scoped_activation(*, should_stop: Callable[[], bool] | None = None) -> dict:
    """The whole-file check owed after an activation checked only on the tables it wrote (R827 R7(a); R830's
    stop rules): ``PRAGMA quick_check`` and ``PRAGMA foreign_key_check`` of the LIVE corpus, read-only.

    Returns ``{"state": "none"}`` when nothing is owed; ``{"state": "ok"}`` (the record is removed); ``{"state":
    "failed", "safety_net": <path or None>, "findings": {"quick_check": ..., "foreign_key_violations": n}}`` (the record stays: the corpus is not called complete, and the run's
    safety net is the state to return to); or ``{"state": "unchecked", "reason": ...}`` when the check could not
    run or was stopped (the record stays, so the next start runs it). Never raises."""
    owed = unverified_activation()
    if owed is None:
        return {"state": "none"}
    from src.backup.sqlite_backup import live_db_path
    from src.database.connect import connect as db_connect

    net = owed.get("safety_net")
    stopper: threading.Thread | None = None
    done = threading.Event()
    # The file this check reads, by identity: a swap (scoped or whole-file) between here and the verdict replaces the file at
    # the live path, and nothing is then written, latched or cleared, whatever the record's token says (final-head re-read,
    # 2026-11-24: the token alone could not see a swap whose record was written before this check first read it).
    read_ident = _live_file_identity()
    try:
        con = db_connect(live_db_path(), check_same_thread=False, read_only=True)
    except Exception:  # noqa: BLE001 - not a verdict: the record stays and the next start tries again
        return {"state": "unchecked", "reason": "not-opened"}
    if read_ident is None or _live_file_identity() != read_ident:
        con.close()
        return {"state": "unchecked", "reason": "superseded"}
    owed = {**owed, "_ident": read_ident}
    try:
        if should_stop is not None:

            def _watch() -> None:
                while not done.wait(0.5):
                    if should_stop():
                        with suppress(Exception):
                            con.interrupt()
                        return

            stopper = threading.Thread(target=_watch, name="oo-import-live-check-stop", daemon=True)
            stopper.start()
        qc = con.execute("PRAGMA quick_check").fetchone()[0]
        fk = con.execute("PRAGMA foreign_key_check").fetchall()
    except Exception as exc:  # noqa: BLE001 - SQLITE_CORRUPT is a finding; stopped, busy or unread is not a verdict
        from src.database.damage import is_corruption

        if not is_corruption(exc):
            return {"state": "unchecked", "reason": "not-finished"}
        from src.database import damage

        # Latched only while the record is still the one this check read, under its lock: after a swap the live path names
        # another file, which this connection never read (final-head read, 2026-11-24).
        try:
            with _owed_record_held(owed) as still:
                if still:
                    damage.registry.note(damage.FILE_CORPUS, exc, statement="PRAGMA quick_check", path=live_db_path())
        except OSError:
            return {"state": "unchecked", "reason": "not-finished"}
        if not still:
            return {"state": "unchecked", "reason": "superseded"}
        qc, fk = "latched", []  # the registry has it already
    finally:
        done.set()
        if stopper is not None:
            stopper.join()
        con.close()
    if qc == "ok" and not fk:
        if not _clear_unverified_activation(owed=owed):
            # another activation was noted while this ran: what this read may not be the file now live
            return {"state": "unchecked", "reason": "superseded"}
        return {"state": "ok"}
    # Named findings with a count, in the record (so the next start, the status and Field data keep them) and in the
    # answer. Plan 2026-11-24: damage found here is the same fact as any other integrity finding, so it takes the damage
    # path (writers paused; the repair and restore offers). Rows that only break a foreign key are not damage to the file
    # and latch nothing, but they are never dropped: they are counted here, and the run's final whole-file check (which
    # always runs ``foreign_key_check`` over the whole file) counts them again.
    findings = {"quick_check": "ok" if qc == "ok" else ("damaged" if qc != "latched" else "latched"), "foreign_key_violations": len(fk)}
    latch = qc not in ("ok", "latched")
    # The per-table read that names the damage is slow, so it runs before the record's lock is taken; only the
    # token comparison, the record write and the latch itself run under it (final-head re-read, 2026-11-24).
    live = live_db_path()
    damaged = _name_live_damage(live) if latch else []

    def _record_and_latch() -> None:
        with suppress(OSError):  # a write that fails keeps the record as it was: still owed
            _write_unverified_activation(
                {**{k: v for k, v in owed.items() if k != "_ident"}, "failed_at": datetime.now(UTC).isoformat(), "findings": findings}
            )
        if latch:
            _latch_live_damage(live, damaged)

    # Both under the record's lock and only while it is still the one this check read: a newer activation means the file
    # read is not the one now live, so nothing is written or latched against it and the newer record stays owed.
    if not _under_owed_record(owed, _record_and_latch):
        return {"state": "unchecked", "reason": "superseded"}
    return {"state": "failed", "safety_net": net, "findings": findings}


def _live_file_identity() -> tuple[int, int] | None:
    """(st_dev, st_ino) of the file at the live corpus path, or None when it cannot be read. A swap replaces the file, so a
    different identity means a different file."""
    from src.backup.sqlite_backup import live_db_path

    try:
        st = os.stat(live_db_path())
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


@contextmanager
def _owed_record_held(owed: dict) -> Iterator[bool]:
    """Hold the record's lock and say whether the record is still the one a check read (same token); a scoped
    activation takes the same lock to write a new token, so none can land while this is held. False when the record
    is gone or newer. Raises ``OSError`` when the lock cannot be taken."""
    from src.safety.file_lock import file_lock

    with file_lock(_unverified_activation_path()):
        current = unverified_activation()
        yield (
            current is not None
            and current.get("token") == owed.get("token")
            and ("_ident" not in owed or _live_file_identity() == owed["_ident"])
        )


def _under_owed_record(owed: dict, action: Callable[[], None]) -> bool:
    """Run ``action`` under the record's lock, only if the record is still the one a check read. False, and nothing
    run, when the record is gone or newer, or the lock could not be taken (the record stays owed)."""
    try:
        with _owed_record_held(owed) as still:
            if still:
                action()
    except OSError:
        return False
    return still


def _name_live_damage(live: Path) -> list[str]:
    """Name the damaged tables by a per-table read of the live corpus (read-only); empty when none can be named.
    Never raises."""
    try:
        return _damaged_tables(live)
    except Exception:  # noqa: BLE001 - the tables could not be named: the whole file is latched as pages
        return []


def _latch_live_damage(live: Path, tables: list[str]) -> None:
    """Latch the corpus file through the damage registry, naming ``tables`` (from ``_name_live_damage``); ``(pages)``
    when no one table reads damaged."""
    from src.database import damage
    from src.database.verify import PAGES_ENTRY

    damage.registry.note_import_check_damage(damage.FILE_CORPUS, tables or [PAGES_ENTRY], path=live)


def _damaged_tables(live: Path) -> list[str]:
    from src.database.connect import connect as db_connect

    con = db_connect(live, check_same_thread=False, read_only=True)
    try:
        names = [str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()]
        return [t for t in names if not _table_reads_ok(con, t)]
    finally:
        con.close()


def _table_reads_ok(con, table: str) -> bool:
    from src.database.damage import is_corruption

    try:
        return con.execute(f"PRAGMA quick_check({_ident(table)})").fetchone()[0] == "ok"  # noqa: S608 - a name from sqlite_master
    except Exception as exc:  # noqa: BLE001 - only SQLITE_CORRUPT counts as damage; anything else is not a finding
        return not is_corruption(exc)


def _drop_unverified_net(path: Path) -> None:
    """Remove a safety net whose read-back did not pass (or never finished), so nothing later trusts it: forgotten as
    the run's net, its staging registration released, the file removed. The live corpus is not touched."""
    from src.backup.stream_backup import unregister_active_staging

    global _RUN_SNAPSHOT
    with _RUN_SNAPSHOT_LOCK:
        if _RUN_SNAPSHOT is not None and _RUN_SNAPSHOT[1] == path:
            _RUN_SNAPSHOT = None
    with suppress(Exception):
        unregister_active_staging(path)
    with suppress(OSError):
        path.unlink(missing_ok=True)
    _NET_READ_BACK.pop(str(path), None)
    with suppress(Exception):
        _own_net().forget(path)


def prepare_staged_corpus(
    staged: StagedArtifact,
    *,
    allow_unverified: bool = False,
    timings: object = None,
    defer_quick_check: bool = False,
) -> str:
    """Validate + upgrade the staged corpus to the running schema. Never touches
    the live DB; the staged copy is disposable. Returns the artifact's original
    schema revision.

    ``timings`` (optional): a StageTimings-like recorder. When supplied, the two
    genuinely expensive halves are recorded SEPARATELY -- ``prepare_staged:validate``
    (a quick_check that reads every page of a multi-GB file) and
    ``prepare_staged:upgrade`` (the alembic chain, which on an artifact several
    revisions behind runs real migrations over the whole corpus). Optional so every
    existing caller and test is untouched, and so a timing failure can never break a
    restore.

    ``defer_quick_check`` (R827 R3(a)): the open and the required-tables look still run here, before
    the upgrade, and the page walk is left to the caller, which runs it alongside the merge
    (:func:`_quick_check_alongside`) and refuses before the swap when it fails. Nothing reaches the
    live corpus without it."""
    from src.backup.sqlite_backup import BackupError, validate_sqlite_file
    from src.database.migrate import file_revision, known_revisions, upgrade_database_file

    if staged.hash_failures:
        raise MergeError(
            sentence.said(
                "artifact failed its own manifest hashes -- refusing to merge: {hash_failures}",
                hash_failures=sentence.joined("; ", staged.hash_failures),
            )
        )
    # Every SIGNED artifact format, not one literal. A bump that left this reading
    # `== "oo-backup-2"` would silently stop demanding a verified signature on the
    # newest format -- the gate failing OPEN on exactly the artifacts this build
    # writes. The legacy bare-SQLite / .ooenc kinds carry no manifest to sign and
    # are correctly outside it.
    from src.backup.artifact import ACCEPTED_BACKUP_SCHEMAS

    if (
        staged.kind in ACCEPTED_BACKUP_SCHEMAS
        and staged.signature_state != "verified"
        and not allow_unverified
    ):
        # R800: word what was checked. The signature can only show the manifest is unchanged
        # since a key signed it; a missing one shows nothing at all, a failing one shows the
        # manifest and its signature disagree.
        what = {
            "unsigned": "is not signed",
            "bad-signature": "signature does not match its content",
        }.get(staged.signature_state, f"signature state is {staged.signature_state}")
        raise MergeError(
            sentence.said(
                "artifact manifest {what}; pass allow_unverified to merge it anyway",
                what=sentence.judged(what),
            )
        )

    # RECORD, never STAGE. timings.stage() also fires stage_progress_cb, which
    # drives the user-visible phase counter -- and that counter's honest
    # denominator is restore_stage_plan(). A sub-stage is not a phase: pinging one
    # would make volume_job._phase_of return 0 ("not in this restore's plan", its
    # deliberate honest-unknown value) for work that is really part of
    # prepare_staged, so the UI would flash an unknown phase mid-import. The
    # stage_a:* sub-timings a few lines up are recorded rather than staged for the
    # same reason; this follows them.
    _sub = _sub_timer(timings)

    # The full memory refusal (with this backup's own row counts), AFTER the hash and signature
    # gates above (a tampered artifact is refused as tampered, never as "close other programs")
    # and BEFORE the validation reads every page and the working corpus is copied: see
    # check_memory_once_staged for what that order cost on the field instances.
    merge_rows = check_memory_once_staged(staged.corpus_path)

    _report_import_scale(staged.corpus_path)

    try:
        with _sub("prepare_staged:validate"):
            validate_sqlite_file(staged.corpus_path, quick_check=not defer_quick_check)
    except BackupError as exc:
        raise MergeError(str(exc)) from None  # BackupError: validate_sqlite_file's own fixed words, no driver text

    # The staged file is foreign input (R829 A1, R826 b): its schema is checked against the app's own before any row
    # of it is read -- the revision just below is the first row, and the upgrade after it runs SQL on the file.
    with _sub("prepare_staged:schema"):
        _check_staged_schema_file(staged.corpus_path)

    original_rev = file_revision(staged.corpus_path)
    if original_rev is None:
        raise MergeError(
            sentence.said(
                "artifact carries no schema revision (pre-{FLOOR_NOTE}); the supported restore floor is the 0.0.8 "
                "baseline",
                FLOOR_NOTE=sentence.judged(FLOOR_NOTE),
            )
        )
    if original_rev not in known_revisions():
        raise MergeError(
            sentence.said(
                "artifact schema revision {original_rev!r} is unknown to this build (made by a NEWER app or a "
                "foreign fork) -- upgrade the app, then restore",
                original_rev=original_rev,
            )
        )
    # Row 822: the upgrade's own memory, before it runs (refused only when it cannot fit even with swap).
    check_memory_for_staged_upgrade(staged.corpus_path, original_rev, merge_rows)
    try:
        with _sub("prepare_staged:upgrade"):
            upgrade_database_file(staged.corpus_path)  # no-op when already at head
    finally:
        _release_after_staged_upgrade()
    return original_rev


def _release_after_staged_upgrade() -> None:
    """Return freed heap to the OS after the staged upgrade, and log memory before and after (row 820, fix-list item 20).

    ``upgrade_database_file`` runs the migration chain on its own connection and closes it when it returns, so no
    SQLite connection or cache is kept across the merge. What may stay is the C allocator's: freed memory of the
    migrations (index builds sort every key in RAM; the keyed staged copy keeps ``temp_store`` MEMORY on purpose, a
    temp FILE would hold the sorted rows in the clear, see ``article_indexes``). On small machines the field saw about
    2.5 GB still resident when the merge's memory check ran, and the import was refused. This release MAY help that
    failure; it is unproven at field scale. Measured on synthetic keyed stores, the upgrade in a worker thread as
    imports run it: a 1.5 GB store (2.5 M links and mentions) 49 MiB before, 279 peak, then 191 or 108 on return in
    two identical runs (what glibc keeps varies), 94 after this release; a smaller one (600 k links and mentions) 73
    before, 151 peak, 105 on return, 97 after (glibc had already returned most of it). Item 20 stays open until a field
    log shows what this release does there: the log line gives RSS, available memory and swap before and after, numbers
    only.

    The same sequence as the memory guard's release (``scheduler.release``): ``gc.collect`` is skipped while this
    process has pages in swap or swap cannot be read (a heap walk would fault them back in), then ``malloc_trim``.
    Limits: the PEAK during the upgrade is not bounded by this; ``malloc_trim`` is glibc only. Runs after a failed
    upgrade too. Best-effort, never raises."""
    try:
        from src.monitoring.swap import process_swapping, swap_readings
        from src.scheduler.hygiene import _malloc_trim, _rss_mb
        from src.scheduler.release import _collect_garbage

        def reading() -> tuple:
            sw = swap_readings()
            return _rss_mb(), _available_ram_mb(), sw.get("swap_used_mb"), sw.get("proc_swap_mb")

        before = reading()
        gc_rec = _collect_garbage(process_swapping())
        trimmed = _malloc_trim()
        after = reading()
        _LOG.info(
            "staged upgrade: memory release: rss %s -> %s MiB, available %s -> %s MiB, swap used %s -> %s MiB, "
            "process swap %s -> %s MiB, gc %s, trim %s",
            before[0], after[0], before[1], after[1], before[2], after[2], before[3], after[3],
            "skipped" if "skipped" in gc_rec else "ran", trimmed,
        )
    except Exception:  # noqa: BLE001 - a release is an optimisation; it must never fail the import
        _LOG.debug("staged upgrade: memory release skipped", exc_info=False)


# --------------------------------------------------------------------------- #
#  SQL helpers (all operate on a connection whose main schema is the WORKING
#  COPY with the staged corpus ATTACHed as `inc`)
# --------------------------------------------------------------------------- #
def _q(con: sqlite3.Connection, sql: str, params: tuple = ()) -> list:
    return con.execute(sql, params).fetchall()


def _count(con: sqlite3.Connection, sql: str, params: tuple = ()) -> int:
    return con.execute(sql, params).fetchone()[0]


#: A legitimate SQLite table identifier as carried in a restore artifact. Names
#: failing this are REPORTED under ``_rejected_tables`` and never interpolated
#: into SQL (audit OO-01). Modelled on stream_backup.py's ``_SAFE_VOL_NAME``,
#: tightened to a plain SQL identifier (the app's own schema uses only these).
_SAFE_TABLE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _ident(name: str) -> str:
    """Quote a SQLite identifier: wrap in ``""`` and double any embedded ``"``
    (mirrors ``src/database/fts.py``'s ``_quote``). This is the primary defence
    for any identifier that must be interpolated; ``_SAFE_TABLE_NAME`` is the
    defence-in-depth allowlist layered on top of it."""
    return '"' + name.replace('"', '""') + '"'


#: Source BYTES per window in a windowed merge insert -- not rows.
#:
#: THE UNIT IS THE WHOLE POINT, and the first cut of this got it wrong. A
#: row-count window bounds rows; the cost is bytes. Measured on the shipped
#: engine (sqlcipher3, encrypted, FTS trigger live, 256 MiB cache), the SAME
#: 20,000 rows at three body sizes, each in a fresh process:
#:
#:     20,000 rows x  2 KB body  ->  178 MB   ( 9.1 KB/row)
#:     20,000 rows x  8 KB body  ->  393 MB   (20.1 KB/row)
#:     20,000 rows x 32 KB body  ->  947 MB   (48.5 KB/row)
#:
#: So a fixed 20,000-id window is ~180 MB on one corpus and ~950 MB on another.
#: On the 2026-08-05 field artifact (32.1 GB staged, ~1.43M articles = ~22 KB
#: each) it would have been ~800 MB -- five times what its own comment claimed.
#: Denominating in bytes is what makes the bound mean the same thing on every
#: corpus, and it is the same unit the backup already uses to size a volume
#: (512 MiB); the NUMBERS differ because they answer different constraints --
#: a volume is sized by the GF(2^8) parity ceiling and download granularity,
#: a window by what one machine can hold at once.
#:
#: WHY ANY OF IT IS NEEDED, measured the same way -- one INSERT..SELECT of N rows:
#:
#:     rows     temp_store=MEMORY (the sqlcipher3 default)   temp_store=FILE
#:     100,000  +663 MB                                      +0 MB
#:     200,000  +377 MB  (cumulative 1,138)                  +0 MB
#:     400,000  +735 MB  (cumulative 1,980)                  +0 MB
#:
#: ``cache_size`` does not bound it -- the 2026-08-03 cache lesson is about the
#: page cache; this is temp storage, a separate allocation. The field import put
#: 1,358,765 articles through one statement on a 5.5 GB machine.
#:
#: 64 MiB of source text costs roughly 100-200 MB of temp (the measurements
#: above put the multiplier near 1.5-2x once index and FTS churn are counted),
#: which is affordable even where temp storage is still RAM.
_MERGE_WINDOW_BYTES = 64 * 1024 * 1024

#: Floor and ceiling on the derived id window. The floor keeps a corpus of
#: enormous rows from degenerating into one statement per row (the per-statement
#: overhead would then dominate); the ceiling keeps a corpus of tiny rows from
#: producing a window so wide that stop latency and resume granularity get
#: coarse again -- the other two things a window buys.
_MERGE_WINDOW_MIN_IDS = 1_000
_MERGE_WINDOW_MAX_IDS = 200_000

#: The keyword step sorts each window by term (see _merge_keywords), so one window is one pass over the library's term
#: indexes, and what that pass reads and writes hardly depends on how many words it files: a wider window is a cheaper
#: step. A window wider than the ceiling above is taken only when the text its sorts hold, added up over the window itself
#: and not sampled, fits ``_MERGE_WINDOW_BYTES`` (:func:`_window_text_fits`): a backup whose long words sit where the
#: sample does not look gets the window it always got.
_WINDOW_CEILING_FACTOR: dict[str, int] = {"keywords": 3}
#: the columns a wide window's sorts hold, per table of the map above
_WINDOW_SORTED_TEXT: dict[str, tuple[str, ...]] = {"keywords": ("normalized_term", "language")}

#: Rows sampled to estimate the incoming table's average row size. Bounded and
#: tiny: at the field corpus's ~22 KB/article this reads ~4 MB through the codec
#: once per windowed step, against the tens of GB the step itself moves.
_MERGE_SAMPLE_ROWS = 200

#: WHERE THE MERGE'S TEMP STRUCTURES LIVE, and why it depends on the store.
#:
#: A PLAIN working copy keeps ``temp_store=FILE``: measured on the shipped engine, one
#: INSERT..SELECT costs ~5 KB of RAM per row inserted under MEMORY and none under FILE, with no
#: time penalty (the table above). An ENCRYPTED working copy cannot: SQLCipher encrypts what the
#: pager writes, and the SORTER does not write through the pager -- CREATE INDEX, ORDER BY,
#: GROUP BY, DISTINCT, UNION and IN-subqueries that cannot use an index spill to a temp file
#: through the VFS, below the codec, as plain text in the temp directory (a tmpfs on some
#: machines, the disk on others). Measured 2026-10-06 (WAL's reading, reproduced here): 300,000
#: rows, a 1 MiB cache, the spill file read through ``/proc/<pid>/fd`` during CREATE INDEX held
#: every row; under MEMORY no temp file was ever opened. So an encrypted copy holds its temp
#: structures in RAM, and what RAM that takes is bounded here instead of by the corpus.
#:
#: WHAT THAT COSTS, measured the same day on the production engine (an encrypted working copy,
#: ``merge_corpus`` end to end, peak RSS of the busiest step over its start, MEMORY against FILE):
#: 20,000 articles of 8 KB +62 MB, 6,000 of 32 KB +64 MB, 300,000 of 100 B (a 200,000-id window)
#: +41 MB. The WINDOWED steps are denominated in bytes, so their cost follows ``_MERGE_WINDOW_BYTES``
#: and not the corpus, and the gate asks for twice that.
_ENCRYPTED_TEMP_NEED_BYTES = 2 * _MERGE_WINDOW_BYTES
#: THREE STEPS ARE NOT WINDOWED AND DO GROW WITH THE CORPUS (the independent read of the first cut
#: found them; the first measurement used corpora with small keyword and link tables and missed
#: them): :func:`_materialise_rep` runs one whole-source ``GROUP BY`` per table, and the COALESCE
#: terms keep any index from serving it, so each is a temp b-tree that now lives in RAM. Measured
#: the same way on 3,000,000 incoming rows each, the whole step's peak rise under MEMORY:
#: keywords 72 B/row, article_source_relationships 67 B/row, article_links 89 B/row on 35-character
#: URLs and 147 B/row on 90-character ones (the sort key is the row's own text, so the cost follows
#: its length). The figures below round UP (links for a long URL), they include the id maps the
#: merge keeps to its end (~10 B/row, measured +72 MB over 6,900,000 keywords), and the steps run
#: one after another, so the gate takes the LARGEST of the three, not their sum. The incoming rows
#: are counted from the staged file, so the figure follows the backup being merged.
_ENCRYPTED_REP_BYTES_PER_ROW = {
    "keywords": 90,
    "article_links": 150,
    "article_source_relationships": 80,
}
#: Row 439: in-memory structures held for the WHOLE merge, sized per incoming row, so they are part of
#: the need on every path (like the id maps), never a choice between RAM and scratch. The country-code
#: plan copies ``law_documents``' key columns (row id, codes, url) and its unique index to the temp
#: schema, which is MEMORY on an encrypted merge: measured at 208 B per document on 100,000 rows with
#: 82-character urls, rounded up here for longer urls. It grows with the tracked law documents, never
#: with the articles.
_ENCRYPTED_RESIDENT_BYTES_PER_ROW = {
    "law_documents": 300,
}
#: Every table whose incoming rows the memory check counts.
_COUNTED_TABLES = (*_ENCRYPTED_REP_BYTES_PER_ROW, *_ENCRYPTED_RESIDENT_BYTES_PER_ROW)
#: Row 439: the country-code plan's copy of the alternates whose JSON can hold a code is resident too, and its size is the
#: JSON's own (a law summary's field set can be kilobytes), so it is counted in BYTES, read from the staged file, under this key
#: of the counts, and doubled for the copy's row and index overhead.
_ALTERNATES_COPY_BYTES = "metadata_alternates:copy_bytes"


def _alternates_copy_bytes(con: sqlite3.Connection, prefix: str) -> int:
    """The JSON bytes of the staged alternates :func:`country_codes.plan_staged_country_codes` copies (``prefix`` is ``'"cnt".'`` or
    ``''``); 0 when the file carries no such table."""
    from src.backup.country_codes import alternate_country_keys
    from src.backup.provenance import ALTERNATE_SPECS

    holders = sorted(t for t in ALTERNATE_SPECS if any(alternate_country_keys(t)))
    if not holders:
        return 0
    marks = ", ".join("?" for _ in holders)
    return int(
        con.execute(
            "SELECT COALESCE(SUM(COALESCE(length(identity), 0) + COALESCE(length(fields), 0)), 0)"  # noqa: S608  # nosec B608 # a fixed prefix, the names are bound
            f" FROM {prefix}metadata_alternates WHERE table_name IN ({marks})",
            holders,
        ).fetchone()[0]
    )


def _incoming_group_rows(con: sqlite3.Connection, staged_corpus: Path | str) -> dict[str, int]:
    """Rows the staged corpus holds in each table :data:`_COUNTED_TABLES` names.

    Counted through the merge's OWN connection and its own ``attach`` (the one the merge uses a
    moment later), under a throwaway alias that is detached again, so the count opens the file by
    exactly the path the merge will -- no second spelling of it, and no URI to build (a ``?``,
    ``#`` or ``%`` in the path, a Windows share or an extended-length Windows path each breaks a URI
    differently).
    A table the artifact does not carry counts as nothing: that is a measured zero. ANY other
    failure is a refusal, never a smaller need: a count that cannot be taken is not a reason to
    ask for less memory, and a file that cannot be read would fail the merge a moment later anyway.
    A missing file refuses too, and the message names only the exception's CLASS: the engine's own
    text can quote the path, and on a damaged encrypted page more than that."""
    from src.database.connect import attach

    out: dict[str, int] = {}
    failure: str | None = None
    try:
        if not Path(staged_corpus).is_file():
            # ATTACH would CREATE an empty database here and every COUNT would then say "no such
            # table": a missing file must not read as a staged corpus with nothing in it. Best effort
            # by design: the staging directory is private to this restore, so nothing replaces the
            # file between this look and the attach, and prepare_staged_corpus has already read it.
            raise FileNotFoundError("the staged file is missing")
        attach(con, staged_corpus, "cnt")
        try:
            for table in _COUNTED_TABLES:
                try:
                    out[table] = int(
                        con.execute(f'SELECT COUNT(*) FROM "cnt".{_ident(table)}').fetchone()[0]  # noqa: S608  # nosec B608 # fixed table names from this module's own map
                    )
                except Exception as exc:  # noqa: BLE001 - only the one message that names THIS table is a zero
                    # the names in _COUNTED_TABLES are lowercase, so the table name needs
                    # no folding; the engine's message is folded once
                    if str(exc).lower() != f"no such table: cnt.{table}":
                        raise
            # a file without the table, or an old one without its columns, copies nothing: a measured zero, asked first
            alt_columns = {str(r[1]) for r in con.execute("PRAGMA cnt.table_info(metadata_alternates)").fetchall()}
            out[_ALTERNATES_COPY_BYTES] = (
                _alternates_copy_bytes(con, '"cnt".') if {"table_name", "identity", "fields"} <= alt_columns else 0
            )
        finally:
            # A failed attach never reaches here (it is raised before the try); this covers a
            # DETACH that fails after a good attach, which must not mask the real outcome.
            with suppress(Exception):
                con.execute('DETACH DATABASE "cnt"')
    except Exception as exc:  # noqa: BLE001 - one plain refusal for every unreadable-file shape
        failure = type(exc).__name__
    if failure is not None:
        # Raised OUTSIDE the except block, from nothing: the engine's own text can quote the path
        # and, on a damaged encrypted page, more than that, so neither the message, the cause nor
        # the context may carry it. Only the exception class is named.
        raise MergeError(
            sentence.said(
                "Could not read the incoming file's row counts to size the memory this merge needs ({failure}). "
                "Nothing was written to your corpus.",
                failure=sentence.judged(failure),
            )
        )
    return out


def _temp_store_for(con: sqlite3.Connection) -> str:
    """``MEMORY`` for an encrypted working copy, ``FILE`` for a plain one (see above)."""
    from src.database.connect import _is_sqlcipher_conn

    return "MEMORY" if _is_sqlcipher_conn(con) else "FILE"


def check_memory_for_encrypted_merge(
    available_mb: float | None = None,
    floor_mb: float | None = None,
    incoming_rows: dict[str, int] | None = None,
    app_rss_mb: float | None = None,
) -> str:
    """Refuse, before any row moves, when this machine cannot hold an encrypted merge's temp memory;
    otherwise say WHERE the whole-source groupings run: ``"memory"`` or ``"scratch"``.

    The need is :data:`_ENCRYPTED_TEMP_NEED_BYTES` (the windowed steps), plus the id maps the merge
    keeps (~16 B per incoming row of the tables :data:`_ENCRYPTED_REP_BYTES_PER_ROW` names), plus what
    stays resident for the whole merge (:data:`_ENCRYPTED_RESIDENT_BYTES_PER_ROW`), plus the
    memory guard's own floor (``memory_guard.avail_floor_mb``), against the memory available now.
    The largest of the three whole-source grouping steps is NOT part of the refusal any more: when
    the memory does not hold it with :data:`_INRAM_GROUPING_HEADROOM` to spare, the groupings run in
    the encrypted scratch database instead (``"scratch"``, see :data:`_SCRATCH_SCHEMA`), whose RAM is
    its bounded page cache. A machine that cannot report its available memory is never refused and
    keeps the in-RAM path every merge ran before: an unreadable figure is not a shortage (the memory
    guard's own rule). The sentence is fixed in shape, so the page reads it back into a keyed frame
    (``ooServerText``), the same way as the free-space refusals; the server's English stays the log
    line and the API's answer.

    Row 823: when this app's own resident memory (``app_rss_mb``, read from the process when not given) is at least the
    shortfall, closing other programs is the wrong advice: the refusal names what the app holds and says to restart it
    (:func:`_refuse_for_memory`). An unreadable figure keeps the old sentence."""
    from src.database.maintenance import _available_mb_now

    avail = available_mb if available_mb is not None else _available_mb_now()
    if avail is None:
        return "memory"
    if floor_mb is None:
        try:
            from src.scheduler import memguard

            floor_mb = float(memguard.memory_guard.avail_floor_mb)
        except Exception:  # noqa: BLE001 - no guard, no floor: never a fabricated one
            floor_mb = 0.0
    need, need_scratch, grouping = _encrypted_merge_need(incoming_rows or {}, floor_mb)
    have = avail * 1024 * 1024
    if have < need_scratch:
        _refuse_for_memory(need_scratch, have, app_rss_mb)
    if have >= need + _INRAM_GROUPING_HEADROOM * grouping:
        return "memory"
    return "scratch"


def _encrypted_merge_need(rows: dict[str, int], floor_mb: float) -> tuple[int, int, int]:
    """(need on the in-RAM path, need on the scratch path, the largest grouping) of an encrypted merge, in bytes:
    the figures :func:`check_memory_for_encrypted_merge` compares, without the comparison."""
    grouping = max(
        (int(rows.get(t, 0)) * per_row for t, per_row in _ENCRYPTED_REP_BYTES_PER_ROW.items()),
        default=0,
    )
    maps = 16 * sum(int(rows.get(t, 0)) for t in _ENCRYPTED_REP_BYTES_PER_ROW)
    maps += sum(int(rows.get(t, 0)) * per_row for t, per_row in _ENCRYPTED_RESIDENT_BYTES_PER_ROW.items())
    maps += 2 * int(rows.get(_ALTERNATES_COPY_BYTES, 0))
    need = _ENCRYPTED_TEMP_NEED_BYTES + maps + int(max(0.0, floor_mb) * 1024 * 1024)
    need_scratch = need if grouping == 0 else need + _SCRATCH_CACHE_KIB * 1024
    return need, need_scratch, grouping


def _refuse_for_memory(need: float, have: float, app_rss_mb: float | None = None) -> NoReturn:
    """The one memory refusal of an encrypted import, whichever step asked (the page reads its shape back).

    Row 823: when this app's own resident memory (``app_rss_mb``, read from the process when not given) is at least
    the shortfall, the refusal names what the app holds and says to restart it instead of closing other programs.
    An unreadable figure keeps the old sentence."""
    from src.backup.folder_backup import human_bytes

    if app_rss_mb is None:
        from src.scheduler.hygiene import _rss_mb

        app_rss_mb = _rss_mb()
    held = int(app_rss_mb * 1024 * 1024) if app_rss_mb is not None and app_rss_mb > 0 else 0
    if held and held >= need - have:
        raise MergeError(
            sentence.said(
                "Not enough free memory to merge into an encrypted corpus: needs about {need}, only {have} "
                "available, and Open Omniscience itself holds {held} of this computer's memory. Restart the app and "
                "import again. Nothing was written to your corpus.",
                need=sentence.judged(human_bytes(int(need))),
                have=sentence.judged(human_bytes(int(have))),
                held=sentence.judged(human_bytes(held)),
            )
        )
    raise MergeError(
        sentence.said(
            "Not enough free memory to merge into an encrypted corpus: needs about {need}, only {have} "
            "available. Close other programs and import again. Nothing was written to your corpus.",
            need=sentence.judged(human_bytes(int(need))),
            have=sentence.judged(human_bytes(int(have))),
        )
    )


def check_memory_before_staging() -> None:
    """The same memory refusal, asked BEFORE a backup is staged rather than after.

    Staging is hours on a large import (verify, parity-recover, reassemble, extract, then a copy of
    the whole working corpus), and :func:`merge_corpus`'s own check runs only once all of it is
    done, so a machine that cannot hold an encrypted merge used to be told so at the end. Whether
    the corpus is encrypted is known up front, so the part of the need that does not depend on the
    backup's contents (the windowed steps and the guard's floor) is asked now; the part that does
    (the incoming rows of the three grouping steps) stays in the merge's own check, which still
    runs. A store whose state cannot be read is not refused: unknown is not a shortage."""
    try:
        from src.backup.sqlite_backup import live_db_path
        from src.database.connect import is_encrypted_file

        encrypted = is_encrypted_file(live_db_path())
    except Exception:  # noqa: BLE001 - unknown is not a refusal (the memory guard's own rule)
        return
    if encrypted:
        check_memory_for_encrypted_merge()


def _staged_group_rows_or_none(staged_corpus: Path | str) -> dict[str, int] | None:
    """The rows :func:`_incoming_group_rows` counts, read straight off the staged file, or None.

    For :func:`check_memory_once_staged`, which runs BEFORE the staged file is validated: a file
    that cannot be counted here answers None (no early verdict) rather than a refusal, because
    the validation a moment later is what names a damaged file, in its own words, and the
    merge's own count still runs after it. Read-only (keyed when the import sealed the file, R829 A),
    and ``mode=ro`` never writes the main file (a WAL-mode header can still leave ``-wal``/``-shm``
    side files in the private staging directory, which ``cleanup_staging`` removes with it). A
    schema the app does not make answers None too: no row of it is read here, and the validation
    refuses it in its own words."""
    from src.backup.staged_key import check_staged_schema, open_staged

    try:
        con = open_staged(staged_corpus)
    except Exception:  # noqa: BLE001 - not countable here: the validation names it
        return None
    try:
        try:
            check_staged_schema(con)
        except Exception:  # noqa: BLE001 - refused by the validation a moment later, in its own words
            return None
        present = {
            str(r[0]).lower()
            for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        out: dict[str, int] = {}
        for table in _COUNTED_TABLES:
            # a table the artifact does not carry is a measured zero, as in _incoming_group_rows
            out[table] = (
                int(con.execute(f"SELECT COUNT(*) FROM {_ident(table)}").fetchone()[0])  # noqa: S608  # nosec B608 # fixed table names from this module's own map
                if table in present
                else 0
            )
        columns = {str(r[1]) for r in con.execute("PRAGMA table_info(metadata_alternates)").fetchall()}
        out[_ALTERNATES_COPY_BYTES] = _alternates_copy_bytes(con, "") if {"table_name", "identity", "fields"} <= columns else 0
        return out
    except Exception:  # noqa: BLE001 - not countable here: the validation names it
        return None
    finally:
        with suppress(Exception):
            con.close()


def check_memory_once_staged(staged_corpus: Path | str) -> dict[str, int] | None:
    """The memory refusal WITH the backup's own row counts, asked as soon as the staged file exists.

    :func:`check_memory_before_staging` can only ask for the part of the need that does not depend
    on the backup; the part that does (the three whole-source grouping steps, sized by the
    incoming rows) used to be asked only inside :func:`merge_corpus`, AFTER the staged file had
    been validated (a read of every page) and the whole working corpus copied. Measured on two
    field instances (2026-11-03 to 11-07): seven imports refused for memory after 48 min to 9 h
    each, of which 0.3 to 1.8 h was that validation and up to 0.9 h the copy. The counts are
    cheap next to either, so they are taken here, before both. Best effort: a plain store is
    never gated, an unknown store state or an uncountable file gives no early verdict, and the
    merge's own check still runs with the exact figure. Returns the counts it asked with (None when it
    did not ask), for :func:`check_memory_for_staged_upgrade`."""
    try:
        from src.backup.sqlite_backup import live_db_path
        from src.database.connect import is_encrypted_file

        encrypted = is_encrypted_file(live_db_path())
    except Exception:  # noqa: BLE001 - unknown is not a refusal (the memory guard's own rule)
        return None
    if not encrypted:
        return None
    rows = _staged_group_rows_or_none(staged_corpus)
    if rows is None:
        return None
    check_memory_for_encrypted_merge(incoming_rows=rows)
    return rows


def _swap_free_mb() -> float | None:
    """Free swap in MiB (``SwapFree``, then psutil off Linux); None when it cannot be read."""
    got = _meminfo_mb("SwapFree").get("SwapFree")
    if got is not None:
        return float(got)
    try:
        import psutil

        return float(psutil.swap_memory().free) / (1024 * 1024)
    except Exception:  # noqa: BLE001 - psutil is an optional extra
        return None


def _swap_figure_is_definite() -> bool:
    """May free swap be read as a ceiling? Linux only: macOS and Windows grow swap on demand, so the free swap they
    report understates what the machine can still give, and the staged-upgrade gate does not refuse there."""
    return sys.platform.startswith("linux")


def check_memory_for_staged_upgrade(
    staged_corpus: Path | str,
    original_rev: str,
    merge_rows: dict[str, int] | None = None,
    app_rss_mb: float | None = None,
) -> None:
    """Row 822: refuse BEFORE the staged schema upgrade when its largest index build cannot fit in memory even with
    swap; let it run, with a warning in the log, when it may need swap.

    A keyed staged copy sorts every index build in RAM (``upgrade_memory``'s header says why and how it is sized),
    so the need is the largest build the migrations STILL TO RUN on this file will sort. Two figures are made from it:

    - the REFUSAL asks only for what the measurements support: the estimate with its fitted margin taken off
      (``ESTIMATE_MARGIN``: the estimate was 4 to 17 % above every measured build) plus what the upgrade itself loads,
      no guard floor, against available RAM plus free swap. On the field this step got through its peak in swap on a
      1 to 3 GB machine, and a refusal must never stop such a run: a padded figure could refuse a real 2,253 MiB peak
      with 2,648 MiB available.
    - the WARNING asks for the padded figure (estimate, base, the memory guard's floor), or the merge's own need when
      larger (:func:`check_memory_for_encrypted_merge`, from ``merge_rows``; the two run one after the other, never
      their sum), against available RAM.

    The refusal is the existing memory refusal, raised from ``prepare_staged_corpus`` before the upgrade: nothing is
    merged, the staged copy is left as it was staged and removed by the caller's cleanup like every refusal of that
    step. The merge's own check that follows the upgrade still asks for RAM, as before. A plain staged copy is never
    gated (its sorts spill to temp files, bounded by the page cache); an unreadable memory figure, an unreadable swap
    figure or a file that cannot be estimated is never a refusal (the memory guard's rule). Off Linux it never
    refuses either: macOS and Windows grow swap on demand, so the free swap they report understates what the
    machine can still give, and the safe side of that unknown is to let the upgrade run (with the warning).
    ``app_rss_mb`` is passed to :func:`_refuse_for_memory` (row 823: the restart sentence when the app holds the
    shortfall)."""
    from src.backup.staged_key import is_keyed
    from src.backup.upgrade_memory import ESTIMATE_MARGIN, UPGRADE_BASE_BYTES, estimate_file
    from src.database.maintenance import _available_mb_now
    from src.database.migrate import pending_revisions

    try:
        if not is_keyed(staged_corpus):
            return
        pending = pending_revisions(original_rev)
        if not pending:
            return
        est = estimate_file(staged_corpus, pending)
    except Exception:  # noqa: BLE001 - not estimable here: the upgrade runs as before
        _LOG.warning("staged upgrade: memory need not estimated", exc_info=False)
        return
    if est.bytes == 0:
        return
    try:
        from src.scheduler import memguard

        floor_mb = float(memguard.memory_guard.avail_floor_mb)
    except Exception:  # noqa: BLE001 - no guard, no floor: never a fabricated one
        floor_mb = 0.0
    refuse_need = int(est.bytes / ESTIMATE_MARGIN) + UPGRADE_BASE_BYTES
    padded = est.bytes + UPGRADE_BASE_BYTES + int(max(0.0, floor_mb) * 1024 * 1024)
    merge_need = _encrypted_merge_need(merge_rows, floor_mb)[1] if merge_rows is not None else 0
    warn_need = max(padded, merge_need)
    avail = _available_mb_now()
    swap = _swap_free_mb()
    mib = 1024 * 1024
    _LOG.info(
        "staged upgrade: memory need %d MiB, %d MiB padded (largest build %s: %d rows x %d B = %d MiB; merge %d MiB), "
        "available %s MiB, swap free %s MiB, %d migrations to run",
        refuse_need // mib, warn_need // mib, est.index, est.rows, est.per_row, est.bytes // mib, merge_need // mib,
        None if avail is None else int(avail), None if swap is None else int(swap), len(pending),
    )
    if avail is None or swap is None:
        return
    have_ram = avail * mib
    have_all = (avail + swap) * mib
    if refuse_need > have_all and _swap_figure_is_definite():
        _refuse_for_memory(refuse_need, have_all, app_rss_mb)
    if warn_need > have_ram:
        _LOG.warning(
            "staged upgrade: memory need %d MiB (padded) may need swap: available %d MiB, swap free %d MiB",
            warn_need // mib, int(avail), int(swap),
        )


#: Where a windowed insert's bound is spliced in. A caller that opts into
#: windowing and forgets the marker would run the WHOLE-corpus statement once
#: per window -- quadratic, and silent. So its absence is a hard error, never a
#: fallback to the unwindowed shape.
_WINDOW_MARK = "/*WINDOW*/"

#: A window key must be a plain identifier. Every caller passes a literal from
#: this module, so this can never fire on our own code -- which is the point of
#: keeping it: it is the guard that stays correct if a future caller ever
#: derives the name from something less fixed. Same discipline as
#: ``_SAFE_TABLE_NAME`` for the incoming table names.
_SAFE_KEY_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: WHY EACH WINDOWED STEP IS SAFE TO WINDOW -- and the reason this registry exists
#: rather than a comment per call site.
#:
#: MEASURED, not assumed: a ``NOT EXISTS`` against the target does NOT see rows the
#: SAME statement is inserting. So if the incoming corpus holds two rows sharing a
#: step's dedup key, the whole-corpus statement inserts BOTH and the windowed one
#: inserts ONE (the second window sees the first window's committed row). That is a
#: silent change to what lands in the user's corpus, and it is invisible to any test
#: whose fixture happens to have no internal duplicates.
#:
#: A step may therefore be windowed ONLY when a second candidate for one identity
#: cannot survive in the first place. Exactly three things establish that:
#:
#:   "unique"    the incoming dedup column is UNIQUE in the schema, so the corpus
#:               cannot contain a second row to collapse.
#:   "rep"       a ``_materialise_rep`` collapse reduces each identity group to one
#:               candidate BEFORE the insert, deterministically (lowest incoming id).
#:   "constraint" the TARGET carries a real PK/UNIQUE covering the dedup key and the
#:               insert is ``OR IGNORE``, so the constraint collapses the second
#:               candidate whether it arrives in the same statement or a later window.
#:
#: Steps deliberately NOT windowed are listed below with the reason, because
#: "absent" and "considered and refused" are not the same thing.
_WINDOWED_STEPS: dict[str, str] = {
    "articles": "unique",  # articles.hash is unique=True
    "keywords": "rep",  # rep_keywords, on (normalized_term, language)
    "article_links": "rep",  # rep_links, on (article_id, url, position)
    "article_source_relationships": "rep",  # rep_asr
    "article_keyword_association": "constraint",  # PK (article_id, keyword_id) + OR IGNORE
    "article_keywords": "constraint",  # PK (article_id, keyword_id) + OR IGNORE
    "article_mentioned_dates": "constraint",  # uq_amd_article_date + OR IGNORE
    "conflict_events": "constraint",  # uq_conflict_event (dataset, version, event_id) + OR IGNORE
}

#: The column each windowed step slices on (``_insert_tracked``'s ``src_key``). Two link tables have no ``id`` and slice on
#: ``article_id``. Kept beside :data:`_WINDOWED_STEPS` so the preflight below reads the same keys the windows use.
_WINDOW_KEYS: dict[str, str] = {
    step: ("article_id" if step in ("article_keyword_association", "article_keywords") else "id") for step in _WINDOWED_STEPS
}


_INT64_MIN = -(2**63)


def _window_table_columns(table: str) -> tuple[str, ...]:
    """The columns this build's model gives a windowed table, lower-cased (rows 1195 and 1200)."""
    from src.database.models import Base

    return tuple(str(c.name).lower() for c in Base.metadata.tables[table].columns)


#: Windowed tables whose step looks for them itself and merges nothing when the backup has none (row 1149,
#: ``_merge_conflict_events``): the preflight leaves their absence to that step and checks them only when present.
_WINDOW_TABLES_A_STEP_MAY_LACK = frozenset({"conflict_events"})


#: What SQLite's plan says of a statement that sorts its rows first.
_SORTS = "USE TEMP B-TREE"


def _key_walk(con: sqlite3.Connection, table: str, key: str) -> str | None:
    """Row 1552: the clause that makes a read of ``inc.<table>`` walk ``key`` in order (``NOT INDEXED``: the table itself, whose
    order is its row id's; ``INDEXED BY``: an index that starts with ``key``), or ``None`` when nothing holds that order.

    The structure decides, never the plan SQLite would choose for itself: that one also follows the sizes stored at the last
    ``ANALYZE`` (``sqlite_stat1``), and where two indexes of a table were measured at different times it reads another index
    whole and sorts it, although the key is there. A sound backup was refused for that, and each window would have sorted the
    whole table."""
    indexes = _q(con, f'PRAGMA inc.index_list("{table}")')
    # A key that is the row id has no index of its own. A WITHOUT ROWID table always lists one ("pk"), which is named below: SQLCipher's
    # SQLite reads its other indexes under NOT INDEXED all the same.
    if not any(origin == "pk" for _seq, _name, _unique, origin, _partial in indexes):
        plan = " ".join(
            str(r[3]) for r in _q(con, f'EXPLAIN QUERY PLAN SELECT "{key}" FROM inc."{table}" NOT INDEXED ORDER BY "{key}" LIMIT 1')  # noqa: S608  # nosec B608 # table and key from the app's own fixed map, never input
        )
        if _SORTS not in plan:
            return "NOT INDEXED"
    # A partial index holds some of the rows only; an index under another collation, or on an expression, has another order.
    for _seq, name, _unique, _origin, partial in indexes:
        quoted = str(name).replace('"', '""')
        columns = [] if partial else _q(con, f'PRAGMA inc.index_xinfo("{quoted}")')
        if columns and str(columns[0][2]).lower() == key and str(columns[0][4]).upper() == "BINARY":
            # Asked once more with the index named: a forged file can still make it useless (its column under another collation,
            # or the word "unordered" in the stored sizes, which SQLite obeys).
            walk = f'INDEXED BY "{quoted}"'
            plan = " ".join(
                str(r[3]) for r in _q(con, f'EXPLAIN QUERY PLAN SELECT "{key}" FROM inc."{table}" {walk} WHERE "{key}" > 0 ORDER BY "{key}" LIMIT 1')  # noqa: S608  # nosec B608 # as above; the index's own name is quoted
            )
            if _SORTS not in plan:
                return walk
    return None


def _refuse_unwindowable_keys(con: sqlite3.Connection) -> None:
    """Refuse, before the merge writes anything, a staged table whose window key holds a value that is not a whole number
    (row 1184).

    The windows slice the key's range in whole numbers: a text or a blob sorts above every number in SQLite, so the
    range read (``int(MAX(...))``) failed part-way through the merge with a driver's error, and a text that reads as a
    number would sit outside every window and never be carried. A real at either end of the range would make the range
    itself whatever size the file says, and the smallest whole number would put the window's floor below it. The app
    writes whole numbers only, from 1 up, so such a backup is not the app's: the whole import is refused, in fixed words
    naming the table and the column, and no row is skipped. A lone ``MIN`` or ``MAX`` reads one end of the key's own
    index (or of the table, for a rowid key), so the check costs two seeks per table, never a scan. A range of whole
    numbers that is merely sparse still passes: how many windows it takes is not this check's subject.
    """
    for table, key in _WINDOW_KEYS.items():
        # SQLite finds a table by its name ignoring ASCII case, as the steps' own statements do, so SQLite is asked.
        if not _q(con, "SELECT 1 FROM inc.sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE", (table,)):
            if table in _WINDOW_TABLES_A_STEP_MAY_LACK:
                continue  # its step reads the table's absence itself and carries nothing (row 1149's conflict tables)
            # Row 1195: the schema upgrade before the merge makes every table this build has, so a staged corpus still
            # without one is not the app's; the step would fail on it part-way with a driver's "no such table".
            raise MergeError(sentence.said(
                "the backup's corpus has no table {table}, which this app always makes; it was not read",
                table=table,
            ))
        # Rows 1195 and 1200: every column this build's model gives the table, which is every column the merge's steps
        # can read from it (the upgrade before the merge makes them all). A missing one failed part-way with a driver's
        # "no such column", and a missing key read as the text of its own name (SQLite's double-quoted string fallback).
        have = {str(c[1]).lower() for c in _q(con, f'PRAGMA inc.table_info("{table}")')}
        for column in _window_table_columns(table):
            if column not in have:
                raise MergeError(sentence.said(
                    "the backup's corpus table {table} has no column {column}, which this app always makes; it was not read",
                    table=table,
                    column=column,
                ))
        # The windows walk the key in order (``_keyset_hi``): without an index on it (a forged table that drops its
        # primary key) every window would scan and sort the whole table, quadratic in its rows.
        walk = _key_walk(con, table, key)
        if walk is None:
            raise MergeError(sentence.said(
                "the backup's corpus table {table} has no index on {column}, which this app always makes; it was not read",
                table=table,
                column=key,
            ))
        # One aggregate per statement: SQLite seeks for a lone MIN or MAX and scans the table for the two together. Both ends are read
        # where the windows will read (``walk``): a forged index can hold other values than its table.
        lo, lo_value = _q(con, f'SELECT typeof(MIN("{key}")), MIN("{key}") FROM inc."{table}" {walk}')[0]  # noqa: S608  # nosec B608 # table and key from the app's own fixed map above, never input
        hi = _q(con, f'SELECT typeof(MAX("{key}")) FROM inc."{table}" {walk}')[0][0]  # noqa: S608  # nosec B608 # table and key from the app's own fixed map above, never input
        # The smallest whole number is refused too: the window's exclusive floor (MIN - 1) would not be a whole number.
        if lo not in ("integer", "null") or hi not in ("integer", "null") or lo_value == _INT64_MIN:
            raise MergeError(sentence.said(
                "the backup's corpus table {table} holds a row whose {column} is not a whole number; it was not read",
                table=table,
                column=key,
            ))


#: Corpus-proportional steps left UNWINDOWED, and why. Each would need a
#: ``_materialise_rep`` collapse added first -- which is a change to dedup
#: semantics, not a bounding change, so it is not smuggled in under a performance
#: slice.
_NOT_WINDOWED: dict[str, str] = {
    "source_articles": (
        "dedups on url AND content_hash, neither unique, no rep collapse. Windowing "
        "would collapse incoming-internal duplicates the whole-corpus statement keeps. "
        "Not urgent either: it is populated by external-link resolution, which is "
        "largely dormant, so it is not corpus-proportional in practice."
    ),
    "article_analyses": (
        "dedups on (article_id, kind, model, prompt_version) with a plain NOT EXISTS "
        "and no constraint behind it."
    ),
    "ai_keyword": (
        "INSERT OR IGNORE, but ix_ai_keyword_article_kind and ix_ai_keyword_term are "
        "both NON-unique, so there is no constraint for OR IGNORE to fire on -- it "
        "reads as protection that is not there. The NOT EXISTS alone does the dedup, "
        "which puts this in the same class as article_analyses."
    ),
}

_WINDOW_JUSTIFICATIONS = frozenset({"unique", "rep", "constraint"})

#: The FTS5 insert trigger, suspended for the duration of the article step.
_FTS_INSERT_TRIGGER = "article_fts_ai"

#: The titles-only prefix index's insert trigger (src/database/fts_title.py), suspended with it. Measured
#: on a 100k + 100k merge: leaving it live cost +50% wall clock (21 s against 14 s), so the merge drops it
#: and records that the title index is behind; the budgeted background backfill catches up afterwards.
_FTS_TITLE_INSERT_TRIGGER = "article_fts_title_ai"

#: How many articles to index per bulk FTS statement. Same reasoning as the merge
#: window: bounded work per statement so stop latency and temp storage do not
#: scale with the corpus. Not byte-derived -- the FTS cost tracks TEXT volume,
#: which the row count tracks closely enough here, and the statement holds one
#: batch of tokenizer state rather than a materialised set.
_FTS_BULK_BATCH = 20_000


@contextmanager
def _fts_insert_suspended(con: sqlite3.Connection):
    """Drop the FTS5 AFTER INSERT trigger for the merge, restoring it after.

    WHY, measured on the operator's own field beat (imp-20260807T033245Z): 1,198
    of 1,223 beats in a five-hour merging phase had FTS5's internal segment-merge
    delete in flight -- 98% of the wall clock. ``article_fts_ai`` fires per
    inserted article and fts.py sets no automerge value, so FTS5 runs its default
    of 4 and merges b-tree segments continuously while hundreds of thousands of
    articles land in an index already holding hundreds of thousands more.

    THE TWO OBVIOUS FIXES ARE REFUTED, and are not to be re-tried: deferring
    ``automerge`` alone measured 0.93-0.97x (no help), and dropping the trigger to
    run ``'rebuild'`` afterwards measured 0.75x -- WORSE, because ``'rebuild'``
    re-indexes the whole corpus including the part already indexed. Indexing only
    the rows this merge actually added measured **1.36x faster overall**, with the
    article insert itself **23.7x** faster (38.11s -> 1.61s), against an identical
    index (same document count, same match count on identical content).

    ONLY the INSERT trigger is suspended. The merge's only write to ``articles``
    is one INSERT -- no UPDATE, no DELETE -- so the ``ad``/``au`` triggers have
    nothing to do here and are left alone, which keeps the blast radius to the one
    thing being replaced.

    The trigger is recreated from the SQL read out of ``sqlite_master``, not from
    a copy of fts.py's DDL: a second copy would drift, and this cannot. Restoration
    is in a ``finally``, so an exception mid-merge still puts it back -- and even
    if the process dies outright, the working copy is disposable and the live
    corpus never had its trigger touched. ``verify_copy`` additionally REFUSES to
    pass a working copy whose trigger is missing, so a copy that somehow lost it
    can never be swapped in.
    """
    ddl = _fts_insert_trigger_ddl(con)
    if not ddl:
        # No FTS on this corpus (or a build without the trigger): nothing to
        # suspend, and nothing to restore. Never fabricate a trigger we did not
        # find -- creating one here would add indexing to a corpus that had none.
        yield False
        return
    title_ddl = _fts_insert_trigger_ddl(con, _FTS_TITLE_INSERT_TRIGGER)
    con.execute(f"DROP TRIGGER main.{_FTS_INSERT_TRIGGER}")
    if title_ddl:
        con.execute(f"DROP TRIGGER main.{_FTS_TITLE_INSERT_TRIGGER}")
    finished = False
    try:
        yield True
        finished = True
    finally:
        # NOT sufficient on its own when the merge fails -- see
        # _restore_fts_insert_trigger, which merge_corpus calls AFTER its rollback.
        #
        # CREATE ONLY WHAT IS MISSING, AND NEVER OUTRANK THE FAILURE IN FLIGHT (2026-09-28
        # import walk). A Stop pressed while a small backup merged rolled the open
        # transaction back INSIDE this block, and SQLite's transactional DDL undid the DROP
        # with it -- so the trigger was back when this CREATE ran, which raised "trigger
        # article_fts_ai already exists" and REPLACED the stop's own RestoreAborted. The
        # backup then read "Failed" with a raw database error instead of "stopped --
        # nothing was written to your corpus". On success a failed restore still raises:
        # verify_copy would refuse the copy anyway, and it should be named here.
        pairs = [(_FTS_INSERT_TRIGGER, ddl)]
        if title_ddl:
            pairs.append((_FTS_TITLE_INSERT_TRIGGER, title_ddl))
        for name, trigger_sql in pairs:
            if finished:
                if not _fts_insert_trigger_ddl(con, name):
                    con.execute(trigger_sql)
            else:
                try:
                    if not _fts_insert_trigger_ddl(con, name):
                        con.execute(trigger_sql)
                except Exception as exc:  # noqa: BLE001 - the exception already in flight is the one to report
                    log_failure(_LOG, "could not restore the FTS insert trigger while a merge was failing", exc, level=logging.WARNING)


def _fts_insert_trigger_ddl(con, name: str = _FTS_INSERT_TRIGGER) -> str | None:
    """The CREATE statement for the named FTS insert trigger, or None if this corpus has none.

    Read from ``sqlite_master`` rather than from a copy of fts.py's DDL: a second copy
    would drift, and this cannot.
    """
    row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
        (name,),
    ).fetchone()
    return row[0] if row and row[0] else None


def _restore_fts_insert_trigger(con, ddl: str | None, name: str = _FTS_INSERT_TRIGGER) -> bool:
    """Put the FTS insert trigger back AFTER a failed merge has rolled back.

    THE BUG THIS EXISTS FOR. ``_suspend_fts_insert_trigger`` restores the trigger in a
    ``finally``, and for a long time that read as sufficient. It is not, and the 2026-08-07
    finding already recorded half of why: on a failed merge what actually put the trigger
    back was SQLite's TRANSACTIONAL DDL rolling the DROP away, not the finally -- the
    finally's CREATE runs while the transaction is still open, and the merge's own ROLLBACK
    then undoes it moments later. The two mechanisms happened to cover for each other.

    Windowing broke that. A windowed step COMMITs and reopens (B1/B5), so on any corpus
    large enough to window -- which is every real field corpus -- the DROP is already
    durable by the time a later step fails. The rollback can no longer undo it, and it
    undoes the finally's CREATE instead. Probed directly: force one id per window, fail a
    step, and the working copy comes back with no FTS insert trigger.

    It failed CLOSED, which is why it stayed hidden: the working copy is disposable, and
    ``verify_copy`` refuses to pass a copy whose trigger is missing, so a trigger-less copy
    could never be swapped in. The cost was wasted work and a confusing refusal, not data.

    Called after the ROLLBACK, where ``isolation_level = None`` puts the connection back in
    autocommit, so the CREATE is durable immediately. Idempotent: it re-reads first and
    does nothing when the rollback already restored the trigger (the small-corpus case,
    where nothing ever committed). Best-effort by construction -- a failure here must never
    replace the exception the operator actually needs to see, and cannot make anything
    worse than the state it was called to repair.

    Returns True only when it actually created the trigger.
    """
    if not ddl:
        return False
    try:
        if _fts_insert_trigger_ddl(con, name):
            return False  # the rollback restored it; nothing committed the DROP
        con.execute(ddl)
        return True
    except Exception as exc:  # noqa: BLE001 - never outrank the failure that brought us here
        log_failure(_LOG, "could not restore the FTS insert trigger after a failed merge", exc, level=logging.WARNING)
        return False


def _fts_hash_mb() -> int:
    """FTS5 pending-index budget for the bulk load, in MiB (OO_FTS_HASH_MB).

    This is a REAL allocation: FTS5 holds pending index data in memory and
    flushes a level-0 segment every time it exceeds this. It is therefore a
    deliberate, bounded number and not "as much as we can get" -- the merge
    already holds a page cache beside it, and the 2026-08-03 lesson is that a
    merge which sizes its memory by what the machine HAS is the one that dies on
    the machine that has least.
    """
    try:
        mb = int(os.getenv("OO_FTS_HASH_MB", "64"))
    except (TypeError, ValueError):
        mb = 64
    return max(1, min(mb, 512))


def _fts_index_merged_articles(
    con: sqlite3.Connection, batch_id: int, progress: dict | None = None
) -> int:
    """Index exactly the articles this batch inserted, in bounded batches.

    ``merged_rows`` is the provenance the merge already writes for every inserted
    row, so it is the exact set -- no watermark to get wrong, and correct even
    though merged article ids are not contiguous.

    THE STRATEGY, and what each piece is worth (measured 2026-08-08 on the
    production engine -- sqlcipher3 3.51.1, page_size 16384, auto_vacuum
    INCREMENTAL, cache 256 MiB, temp_store FILE -- over a base index that already
    held the same number of documents again; per-arm numbers in the PR):

    * ``hashsize`` -- NOTHING in this repo has ever set it, so FTS5 ran its
      default of **1 MiB**, flushing a new level-0 segment every megabyte of
      pending index data. A multi-GB index therefore arrives as thousands of tiny
      segments, and the crisis-merge cascade that collapses them is the cost.
      Raising it is the single cheapest lever available.
    * ``automerge = 0`` for the load, restored to 4 after. Kept from B6 -- and the
      restore is what makes the next point safe: ordinary ingest goes on merging
      segments incrementally, which is FTS5's designed behaviour and what this app
      did for its whole life before B6.
    * **NO post-load merge of any kind.** This is the change B6 got wrong.
      ``'optimize'`` merges the whole index into ONE b-tree, so its cost scales
      with the CORPUS and not with the import: measured 2.05 / 3.00 / 9.31 /
      13.81 s as the index grew 25k -> 50k -> 100k -> 150k documents, while the
      insert beside it stayed flat. With eighteen backups queued that is eighteen
      whole-index rewrites, each bigger than the last.

    WHAT THE QUERY SIDE COST, because dropping it is only defensible if search
    still works -- a faster import that quietly slows every later search is a
    transfer, not a win. Measured over six terms spanning the very common to the
    rare, bm25-ranked exactly as ``fts.search_ids`` runs them, on a reopened
    connection, at 100k+100k:

        b6 (automerge 0 + optimize)   build 29.10 s   median 74.6 ms   max 269.1 ms
        hashsize 64 + no merge        build 15.39 s   median 74.5 ms   max 262.6 ms
        hashsize 64 + bounded merge   build 17.85 s   median 72.7 ms   max 255.1 ms

    Query latency is the SAME (the middle row is marginally faster than the one
    that rewrote the whole index). A bounded incremental merge was written, and
    then deleted: it bought 2-3% on query -- inside this measurement's noise --
    for 16% more build. Raising ``hashsize`` already leaves the load with ~4
    segments, so there is very little left for a merge pass to collapse.

    Together: **1.89x faster** at 100k+100k (29.10 s -> 15.39 s), against an index
    verified identical -- same ``article_fts_docsize`` count, same MATCH row
    count, on identical content, and the pre-existing equivalence test against a
    trigger-built index still passes.

    WHAT IS STILL UNEXPLAINED, stated so nobody reads this as a solved problem:
    on the operator's own 2026-08-08 field run this step took **51,116 seconds
    and had not finished**, which is ~150x per document what any scale measured
    here predicts. That gap is NOT reproduced by this fixture and is NOT
    explained by these knobs. ``progress`` below is what will answer it: the next
    run reports how many articles it has indexed and how fast.
    """
    ids = [
        int(r[0]) for r in con.execute(
            "SELECT row_id FROM merged_rows WHERE batch_id = ? AND table_name = 'articles'"
            " ORDER BY row_id",
            (batch_id,),
        )
    ]
    if not ids:
        return 0
    if progress is not None:
        progress["total"] = len(ids)
        progress["done"] = 0
        progress["phase"] = "indexing"
    con.execute(
        "INSERT INTO main.article_fts(article_fts, rank) VALUES('hashsize', ?)",
        (_fts_hash_mb() * 1024 * 1024,),
    )
    con.execute("INSERT INTO main.article_fts(article_fts, rank) VALUES('automerge', 0)")
    try:
        for i in range(0, len(ids), _FTS_BULK_BATCH):
            chunk = ids[i:i + _FTS_BULK_BATCH]
            # Through the index transform (Q506/Q507): the same folding and segmentation
            # the insert trigger applies, and the mask recorded, so a later delete of a
            # merged article hands FTS5 exactly what was indexed.
            index_articles(con, chunk)
            if progress is None:  # a guard clause keeps the loop's back-edge inside the try (src/utils/interrupts.py)
                continue
            progress["done"] = min(i + len(chunk), len(ids))
    finally:
        # Restore the defaults whatever happened, so a corpus is never left with
        # automerge disabled or an outsized hash budget -- either would change
        # every later ingest silently.
        con.execute("INSERT INTO main.article_fts(article_fts, rank) VALUES('automerge', 4)")
        con.execute(
            "INSERT INTO main.article_fts(article_fts, rank) VALUES('hashsize', ?)",
            (1024 * 1024,),
        )
        if progress is not None:
            progress["phase"] = "done"
    return len(ids)


def _materialise_rep(con: sqlite3.Connection, name: str, group_sql: str) -> int:
    """Materialise "the winning incoming id per identity group" into a temp table.

    Several steps must keep exactly ONE incoming row per natural-identity group
    before inserting, because the corresponding table carries no unique
    constraint (deliberately -- near-duplicates are reconciled later at the
    family/ring layer, not at the schema layer). They express that as an inline
    ``JOIN (SELECT ..., MIN(id) AS rep_id ... GROUP BY ...) rep``.

    That inline form CANNOT be windowed: the aggregate covers the whole source,
    so it re-runs per window and turns a linear step quadratic -- silently,
    because the answer stays correct. MEASURED on 200k rows with a 10% duplicate
    rate: 0.295 s unwindowed, 1.125 s at 4 windows, 4.279 s at 16, 17.119 s at
    64. Against 0.019 s at every width once materialised, plus 0.307 s to build
    it once.

    The materialised form keeps only the winning IDS, and the join collapses to
    ``rep.rep_id = i.id``. That is EXACTLY equivalent, not merely close: an id
    appears in the set iff it is its group's ``MIN(id)``, and an id belongs to
    exactly one group, so the discarded ``rep.<group col> = i.<group col>``
    conditions are implied by the id match rather than narrowing it. Verified as
    a set equality, not a row count, before this was written.

    The table is a TEMP table, so it survives the ``COMMIT`` between windows (a
    temp table's lifetime is the connection, not the transaction) -- the same
    property the ``temp.map_*`` id maps have always relied on across the
    already-windowed articles step.
    """
    if not _SAFE_KEY_NAME.fullmatch(name):
        raise ValueError(sentence.said("unsafe temp table name {name!r}", name=sentence.judged(name)))
    con.execute(f"DROP TABLE IF EXISTS temp.{name}")  # noqa: S608  name is regex-validated above and comes from a module literal
    if _scratch_attached(con):
        return _materialise_rep_in_scratch(con, name, group_sql)
    con.execute(f"CREATE TEMP TABLE {name} (rep_id INTEGER PRIMARY KEY)")  # noqa: S608  name is regex-validated above and comes from a module literal
    cur = con.execute(f"INSERT INTO temp.{name} (rep_id) {group_sql}")  # noqa: S608  name is regex-validated above; group_sql is a module literal, never input
    n = cur.rowcount
    return int(n) if n is not None and n >= 0 else _count(con, f"SELECT COUNT(*) FROM temp.{name}")  # noqa: S608  # nosec B608 # name is regex-validated above and comes from a module literal


#: THE LOW-MEMORY PATH FOR AN ENCRYPTED MERGE (field 2026-11-08, two Qubes VMs of about 3 GB).
#:
#: An encrypted working copy keeps its temp structures in RAM (see _temp_store_for: the sorter's
#: spill file is written below the codec, in the clear), and the three whole-source groupings of
#: _materialise_rep are the part of that which grows with the backup: measured at 72 to 147 B per
#: incoming row. On a machine without that RAM the merge was refused, or, with a thin margin, ran
#: with swap full for days. The groupings do not need the SORTER: "the lowest id per identity
#: group" is also an UPSERT into a table keyed on the group, which lives in a PAGER-backed b-tree.
#: So when RAM is short the merge ATTACHes a scratch database next to the working copy, WITHOUT a
#: KEY clause: on a SQLCipher connection that makes it inherit the working copy's own key, so every
#: page it writes is encrypted exactly as the corpus is, and no new secret exists anywhere (none to
#: log, none in any statement's text). Its page cache is bounded below; its journal is OFF (the file
#: is thrown away whatever happens). Measured on 3,000,000 keywords (sqlcipher3, 2026-11-08): the
#: in-RAM grouping +206 MB of RSS in 6.8 s, the scratch one +48 MB in 35.4 s, identical groups
#: (count and id sum), the scratch file's header not a plaintext SQLite header, and no other file
#: opened. Slower on a fast disk, so it is chosen only when the RAM is not there; on the field
#: machines the in-RAM path ran 10,188 to 20,788 s for this one statement with swap full.
_SCRATCH_SCHEMA = "oo_scratch"
_SCRATCH_CACHE_KIB = 32 * 1024

#: The in-RAM grouping is chosen only with its own size again to spare. Both field imports that
#: passed the bare check (about 1.2x the computed need) then ran their keyword step with swap full.
_INRAM_GROUPING_HEADROOM = 2.0

_REP_GROUP_SQL = re.compile(
    r"SELECT MIN\(id\) FROM inc\.([A-Za-z_][A-Za-z0-9_]*)(?: NOT INDEXED)? GROUP BY (.+)", re.S
)


def _scratch_attached(con: sqlite3.Connection) -> bool:
    try:
        return any(r[1] == _SCRATCH_SCHEMA for r in con.execute("PRAGMA database_list").fetchall())
    except Exception:  # noqa: BLE001 - unknown is the in-RAM path, which every merge ran before
        return False


def _rep_schema(con: sqlite3.Connection) -> str:
    """Where :func:`_materialise_rep` put the winning ids: the scratch when attached, else temp."""
    return _SCRATCH_SCHEMA if _scratch_attached(con) else "temp"


def _split_group_keys(keys: str) -> list[str]:
    """Split a GROUP BY list at its top-level commas (``COALESCE(a,'en')`` stays one key)."""
    out: list[str] = []
    depth, quote = 0, False
    cur: list[str] = []
    for ch in keys:
        if ch == "'":
            quote = not quote
        elif not quote and ch == "(":
            depth += 1
        elif not quote and ch == ")":
            depth -= 1
        if ch == "," and depth == 0 and not quote:
            out.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    out.append("".join(cur).strip())
    if depth != 0 or quote or not all(out):
        raise ValueError("unbalanced GROUP BY list")
    return out


def _materialise_rep_in_scratch(con: sqlite3.Connection, name: str, group_sql: str) -> int:
    """:func:`_materialise_rep`'s answer, built in the encrypted scratch database (see above).

    The SAME ``group_sql`` is read for its source table and its keys, so the two paths cannot be
    handed different identities. Each key ``k`` becomes two columns, ``(k IS NULL, ifnull(k, 0))``:
    ``GROUP BY`` puts every NULL in one group, a primary key rejects NULL, and the flag keeps a real
    ``0`` apart from a NULL. The columns carry no type (no affinity), so values compare as the
    ``GROUP BY`` compares them. ``MIN(id)`` is the upsert's ``min(rep_id, excluded.rep_id)``, which
    does not depend on the order rows arrive in. The joins name the schema the result was built in
    (:func:`_rep_schema`), never an unqualified name: that would resolve through ``main`` before the
    scratch, and through the incoming backup (untrusted, and free to carry a ``rep_*`` table) if it
    were ever attached first. Collation: a key column the backup declares with a non-BINARY
    collation groups by BINARY here (``ifnull`` drops it), which is the identity ``main`` uses; the
    app's own schema declares none on these columns."""
    m = _REP_GROUP_SQL.fullmatch(group_sql.strip())
    if m is None:
        raise ValueError(sentence.said("{name}: not the lowest-id-per-group shape this path can rebuild", name=sentence.judged(name)))
    src, keys = m.group(1), _split_group_keys(m.group(2))
    cols = ", ".join(f"n{j}, v{j}" for j in range(len(keys)))
    sel = ", ".join(f"({k}) IS NULL, ifnull(({k}), 0)" for k in keys)
    # every statement names the oo_scratch schema literally (tests/test_merge_writes_name_main.py
    # reads them): nothing here may fall through to main or to the attached backup
    con.execute(f"DROP TABLE IF EXISTS oo_scratch.g_{name}")  # noqa: S608  name regex-validated by the caller
    con.execute(f"DROP TABLE IF EXISTS oo_scratch.{name}")  # noqa: S608  as above
    con.execute(
        f"CREATE TABLE oo_scratch.g_{name} ({cols}, rep_id INTEGER NOT NULL,"  # noqa: S608  as above
        f" PRIMARY KEY ({cols})) WITHOUT ROWID"
    )
    con.execute(
        f"INSERT INTO oo_scratch.g_{name} SELECT {sel}, id FROM inc.{_ident(src)} WHERE true"  # noqa: S608  # nosec B608 # src and keys come from the module-literal group_sql matched above, never input
        " ON CONFLICT DO UPDATE SET rep_id = min(rep_id, excluded.rep_id)"
    )
    con.execute(f"CREATE TABLE oo_scratch.{name} (rep_id INTEGER PRIMARY KEY)")  # noqa: S608  # nosec B608 # as above
    con.execute(f"INSERT INTO oo_scratch.{name} (rep_id) SELECT rep_id FROM oo_scratch.g_{name}")  # noqa: S608  # nosec B608 # as above
    con.execute(f"DROP TABLE oo_scratch.g_{name}")  # noqa: S608  # nosec B608 # as above
    return _count(con, f"SELECT COUNT(*) FROM oo_scratch.{name}")  # noqa: S608  # nosec B608 # as above


# Headroom on top of the groupings' own bytes: the file's header, page rounding and the per-page
# reserve SQLCipher keeps for its IV and HMAC.
_SCRATCH_DISK_SLACK_BYTES = 32 * 1024 * 1024


def _scratch_disk_bytes(incoming_rows: dict[str, int]) -> int:
    """Disk the scratch file can reach: the groupings' rows at the in-RAM bytes per row.

    MEASURED (500k rows each, random 4-20 letter terms, 20-80 letter URLs): the file reached 37.6
    bytes per keyword row and 80 more per link row, below the 90 and 150 the in-RAM figures carry.
    The figures are summed, not maxed: each grouping's id set stays in the file until the merge
    ends, and the pages a dropped grouping frees are reused rather than returned, so the file
    only grows."""
    return _SCRATCH_DISK_SLACK_BYTES + sum(
        max(0, int(incoming_rows.get(t, 0))) * b for t, b in _ENCRYPTED_REP_BYTES_PER_ROW.items()
    )


def _preflight_scratch_space(working_copy: Path | str, incoming_rows: dict[str, int]) -> None:
    """Refuse before any row moves when the working copy's drive cannot hold the scratch file,
    rather than an SQLITE_FULL part-way (the rollback would hold, but after the time was spent)."""
    from src.backup.folder_backup import free_bytes, human_bytes
    from src.database.shut_out import wait_for_space

    target = Path(working_copy).parent
    needed = _scratch_disk_bytes(incoming_rows)
    free = free_bytes(target)  # fails safe to 0 on an unreadable path, as every space preflight
    if needed > free:  # row 1678: a library replaced less than a minute ago may still have been held
        wait_for_space(target, needed - free)
        free = free_bytes(target)
    if needed > free:
        # artifact.preflight_free_space's sentence for "restore" (a keyed frame, _OO_SPACE_WHAT), in
        # the merge's own refusal class so callers report it beside the memory refusal
        raise MergeError(
            sentence.said(
                "Not enough free space for the restore: needs about {needed}, only {free} free at {target}. Free up "
                "space or choose another location.",  # row 1073: no volume-backup hint for a restore
                needed=sentence.judged(human_bytes(needed)),
                free=sentence.judged(human_bytes(free)),
                target=target,
            )
        )


def _attach_scratch(con: sqlite3.Connection, working_copy: Path | str) -> Path:
    """Attach the encrypted scratch database beside the working copy; returns its path.

    No KEY clause, deliberately (see above): the scratch inherits the working copy's key.

    A scratch left by an earlier merge into this same working copy (a killed process: its name
    carries that process's pid and thread, so no later merge would ever pick it up by name) is
    removed first. Only one merge at a time writes a given working copy, so every other scratch
    beside it is a leftover; the ``.restore-*`` janitor covers a working copy nobody merges into
    again."""
    wc = Path(working_copy)
    for stale in wc.parent.glob(f".{glob.escape(wc.name)}.oo-scratch-*"):
        with suppress(OSError):
            stale.unlink()
    path = wc.with_name(f".{wc.name}.oo-scratch-{os.getpid()}-{threading.get_ident()}")
    con.execute("ATTACH DATABASE ? AS oo_scratch", (str(path),))
    try:
        # the file is thrown away whatever happens: no rollback journal, no fsync, a bounded cache
        con.execute("PRAGMA oo_scratch.journal_mode=OFF")
        con.execute("PRAGMA oo_scratch.synchronous=OFF")
        con.execute(f"PRAGMA oo_scratch.cache_size=-{int(_SCRATCH_CACHE_KIB)}")
    except BaseException:
        # the caller has no path yet to clean up: the file the ATTACH created goes here
        with suppress(Exception):
            con.execute("DETACH DATABASE oo_scratch")
        _remove_scratch(path)
        raise
    return path


def _remove_scratch(path: Path) -> None:
    for p in (path, Path(f"{path}-journal"), Path(f"{path}-wal"), Path(f"{path}-shm")):
        with suppress(OSError):
            p.unlink()


def _avg_row_bytes(con: sqlite3.Connection, src: str, lo: int, hi: int, key: str = "id") -> float:
    """Average size of an incoming row, from a bounded sample. 0.0 if unknowable.

    Sampled from THREE blocks -- near the low end, the middle and the high end of
    the id range -- rather than one. A single ``LIMIT n`` takes the oldest rows,
    and a corpus's oldest articles are not its typical ones (early scraping is
    not later scraping); three blocks cost three index seeks and make a
    systematic drift across the corpus visible to the average instead of
    invisible to it.

    This is an ESTIMATE and is treated as one: it decides only how wide a window
    is, and the result is clamped, so a badly non-uniform corpus makes the window
    a poor fit rather than making it unsafe.
    """
    cols = [r[1] for r in _q(con, f'PRAGMA inc.table_info("{src}")')]  # noqa: S608  table name comes from the app's OWN fixed schema maps (design doc D3), never input
    if not cols:
        return 0.0
    # CAST to BLOB so LENGTH counts BYTES: on TEXT it would count characters, and
    # a corpus is not ASCII -- every non-Latin script would be under-counted, i.e.
    # the window would be widest exactly where rows are biggest.
    # the names are the backup's own (any column it carries, not only the model's): quoted, never pasted in
    expr = " + ".join(f"LENGTH(CAST(COALESCE({_ident(c)}, '') AS BLOB))" for c in cols)
    per = max(1, _MERGE_SAMPLE_ROWS // 3)
    span = max(1, hi - lo)
    total, seen = 0.0, 0
    for frac in (0.0, 0.5, 0.9):
        start = lo + int(span * frac)
        row = _q(
            con,
            f'SELECT SUM(n), COUNT(*) FROM (SELECT {expr} AS n FROM inc."{src}"'  # noqa: S608  # nosec B608 # table/column names come from the incoming schema, allowlist-validated upstream and quoted here; the sampled values are never interpolated
            f' WHERE "{key}" > ? ORDER BY "{key}" LIMIT {per})',
            (start,),
        )[0]
        total += float(row[0] or 0.0)
        seen += int(row[1] or 0)
    return total / seen if seen else 0.0


def _window_ids_for(con: sqlite3.Connection, src: str, lo: int, hi: int, key: str = "id") -> int:
    """How many ids a window may span, so it carries ~``_MERGE_WINDOW_BYTES``."""
    ceiling = _MERGE_WINDOW_MAX_IDS * _WINDOW_CEILING_FACTOR.get(src, 1)
    avg = _avg_row_bytes(con, src, lo, hi, key)
    if avg <= 0:
        return ceiling  # nothing to measure: rows are trivially small
    ids = int(_MERGE_WINDOW_BYTES / avg)
    return max(_MERGE_WINDOW_MIN_IDS, min(ceiling, ids))


def _window_text_fits(con: sqlite3.Connection, src: str, key: str, lo: int, hi: int, walk: str) -> bool:
    """Whether the text the step sorts for the window ``(lo, hi]`` of ``inc.<src>`` fits ``_MERGE_WINDOW_BYTES``, read off every
    row of it. The rows are the ones the window reads next, so on a disk this is the window's own read done early."""
    expr = " + ".join(f'LENGTH(CAST(COALESCE("{c}", \'\') AS BLOB))' for c in _WINDOW_SORTED_TEXT[src])
    held = _q(con, f'SELECT SUM({expr}) FROM inc."{src}" {walk} WHERE "{key}" > ? AND "{key}" <= ?', (lo, hi))[0][0]  # noqa: S608  # nosec B608 # table and column names from the app's OWN fixed maps, never input
    return (held or 0) <= _MERGE_WINDOW_BYTES


def _new_row_samples(
    con: sqlite3.Connection, batch_id: int, table: str, expr: str
) -> list[str]:
    """A few examples of the rows THIS batch actually inserted into ``table``.

    Read back from ``merged_rows`` -- the provenance :func:`_insert_window` writes for
    every inserted row -- and never by re-running the INSERT's own ``WHERE NOT EXISTS``
    predicate. Two reasons, and the first is a real defect this replaces (2026-09-07):

      * **Re-running the predicate after the INSERT always returns nothing.** The three
        callers each ran their sample query *after* ``_insert_tracked``, with the same
        ``NOT EXISTS`` the INSERT had just made false for exactly the rows it copied, so
        ``samples`` came back empty on every restore that has ever run. ``as_dict`` emits
        the key only when the list is non-empty, so the report simply had no examples
        block -- indistinguishable from "this merge added nothing", which is the
        omitted-field-vs-zero confusion the honesty rules exist to prevent.
      * **It cannot drift from the statement.** A sample query that restates the INSERT's
        predicate is a second copy of it: the ``articles`` INSERT additionally joins
        ``temp.map_sources``, so a restated predicate COULD name rows the INSERT then
        skipped. Stated as a hazard rather than an observation, because it is currently
        unreachable -- ``map_sources`` is built after the sources INSERT and
        ``Article.source_id`` is NOT NULL with an FK, so every incoming article maps in
        a schema-valid corpus. Provenance reports what LANDED, which is the claim the
        report makes, and it stays true if either statement changes.

    ``expr`` must be NON-NULLABLE over the target table aliased ``m``: the ``None``
    filter below runs *after* ``LIMIT``, so a nullable expression could drop five rows
    and report an empty list while real rows sat below the limit. It holds for all
    three callers (``sources.domain`` and both ``wiki_pages`` columns are NOT NULL, and
    the articles expression is a ``COALESCE``), which is what makes the filter a
    vestigial belt rather than something load-bearing. Both ``expr`` and ``table`` are
    module-local literals from the callers below, never input.
    """
    if not _SAFE_KEY_NAME.fullmatch(table):
        raise ValueError(sentence.said("unsafe sample table {table!r}", table=sentence.judged(table)))
    return [
        row[0]
        for row in _q(
            con,
            f"SELECT {expr} FROM merged_rows r"  # noqa: S608  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
            f' JOIN main."{table}" m ON m.rowid = r.row_id'
            " WHERE r.batch_id = ? AND r.table_name = ?"
            f" ORDER BY r.row_id LIMIT {_SAMPLE_LIMIT}",
            (batch_id, table),
        )
        if row[0] is not None
    ]


def _insert_window(
    con: sqlite3.Connection,
    batch_id: int,
    table: str,
    insert_sql: str,
    params: tuple = (),
    key_column: str | None = None,
) -> int:
    """One INSERT..SELECT + its merged_rows provenance. Returns rows inserted.

    ``key_column`` names the natural key of a table with NO integer key (places, Wikidata items):
    it is recorded in ``merged_rows.row_key`` beside the ``rowid``, because VACUUM may renumber
    a rowid and a provenance lookup through it could then name the wrong row. It is written only
    when this store's ``merged_rows`` has the column, so a working copy that predates it still
    restores (the arrival is then simply not resolvable for those rows, never mis-resolved).

    Uses a rowid watermark: we hold the copy exclusively, so rows with rowid >
    the pre-insert max are exactly the inserted ones.

    The count comes from the provenance INSERT's own ``rowcount`` (verified
    populated for ``INSERT..SELECT`` under sqlcipher3). It used to be a third
    pass -- ``SELECT COUNT(*) ... WHERE rowid > ?`` -- over the same btree
    range, which for ``articles`` means dragging every newly inserted article's
    full text back through the SQLCipher codec for a number we already hold.
    The COUNT survives only as a fallback for a driver that declines to report.
    """
    wm = con.execute(f'SELECT COALESCE(MAX(rowid), 0) FROM main."{table}"').fetchone()[0]  # noqa: S608  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
    con.execute(insert_sql, params)
    keyed = key_column is not None and any(
        c[1] == "row_key" for c in con.execute("PRAGMA main.table_info(merged_rows)")
    )
    if keyed:
        if not _SAFE_KEY_NAME.fullmatch(key_column or ""):
            raise ValueError(sentence.said("unsafe key column {key_column!r}", key_column=sentence.judged(key_column)))
        cur = con.execute(
            'INSERT INTO main.merged_rows (batch_id, table_name, row_id, row_key) '  # noqa: S608  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
            f'SELECT ?, ?, rowid, "{key_column}" FROM main."{table}" WHERE rowid > ?',
            (batch_id, table, wm),
        )
    else:
        cur = con.execute(
            f'INSERT INTO main.merged_rows (batch_id, table_name, row_id) '  # noqa: S608  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
            f'SELECT ?, ?, rowid FROM main."{table}" WHERE rowid > ?',
            (batch_id, table, wm),
        )
    n = cur.rowcount
    if n is None or n < 0:  # a driver that does not report -- pay for the scan
        return _count(con, f'SELECT COUNT(*) FROM main."{table}" WHERE rowid > ?', (wm,))  # noqa: S608  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
    return int(n)


def _keyset_hi(con: sqlite3.Connection, src: str, key: str, lo: int, hi_max: int, rows: int, walk: str) -> int | None:
    """Row 1193: the upper bound of a window that starts above ``lo`` and holds ``rows`` rows of ``inc.<src>``: the key of
    the ``rows``-th row past ``lo`` (KEYSET), so a gap in the keys costs nothing. ``None`` when fewer rows remain, i.e.
    one window to ``hi_max`` holds them all. The keys are whole numbers (``_refuse_unwindowable_keys``); a real between
    two of them is carried by rounding the bound up, and the bound always moves forward. One walk of ``rows`` entries in the
    key's own order, said in the statement by ``walk`` (:func:`_key_walk`, asked once per step); ``src`` and ``key`` come from the
    app's own fixed maps."""
    found = _q(
        con,
        f'SELECT "{key}" FROM inc."{src}" {walk} WHERE "{key}" > ? ORDER BY "{key}" LIMIT 1 OFFSET ?',  # noqa: S608  # nosec B608 # table/key names from the app's OWN fixed maps, never input; the index's own name is quoted
        (lo, rows - 1),
    )
    if not found:
        return None
    return min(hi_max, max(lo + 1, math.ceil(found[0][0])))


def _insert_tracked(
    con: sqlite3.Connection,
    batch_id: int,
    table: str,
    insert_sql: str,
    params: tuple = (),
    *,
    src: str | None = None,
    src_key: str = "id",
    key_column: str | None = None,
    before_window: Callable[[int, int], None] | None = None,
    after_window: Callable[[int, int], None] | None = None,
) -> int:
    """Run an INSERT..SELECT and record every new row in merged_rows (provenance).

    ``key_column`` is passed through to ``_insert_window`` (a table with no integer key).

    ``src`` opts this call into WINDOWED execution over the incoming table's
    primary key: the statement runs once per slice of ``i.<src_key>``, committing
    between slices, so memory and temp storage scale with the window instead of
    with the corpus. The incoming table MUST be aliased ``i`` (the house
    convention throughout this module) and ``insert_sql`` MUST carry
    ``_WINDOW_MARK`` where the bound belongs.

    ``src_key`` names the column to slice on, defaulting to the ``id`` surrogate
    key. Two link tables (``article_keyword_association``, ``article_keywords``)
    have a COMPOSITE primary key and no ``id`` at all, so they window on
    ``article_id`` instead. That is sound for the same reason ``id`` is: the
    windows partition the source exactly (every row has exactly one value, and
    the slices are contiguous and disjoint), which is the only property the
    window loop needs. It is NOT required to be unique -- a window simply carries
    all of an article's rows together, which is if anything the more natural
    grain.

    The slice is as many rows as fit ``_MERGE_WINDOW_BYTES`` of source data, from
    a sampled average row size -- NOT a fixed row count -- and it ends at the key of
    the last of those rows (keyset, row 1193), so a gap in the keys costs nothing. Rows differ in size by
    orders of magnitude (this corpus holds articles from 1 KB to 412 KB), and
    the cost is bytes, so a fixed row count means a bound that silently means
    something different on every corpus.

    Two properties make committing mid-step safe, and neither is incidental:

      * The merge's commit point has always been the ``os.replace`` of the
        DISPOSABLE working copy, not the enclosing ``BEGIN IMMEDIATE``. A
        failure part-way leaves a half-merged working copy, which is thrown
        away; the live corpus is byte-identical either way.
      * Every windowed statement's predicate is idempotent (``WHERE NOT EXISTS
        (... m.hash = i.hash)`` and its siblings), so re-running a window
        inserts nothing. Correctness does not depend on knowing where we
        stopped -- which is what will make a durable resume cursor a pure speed
        optimisation when it is built, rather than a new way to corrupt.

    ``before_window(lo, hi)`` and ``after_window(lo, hi)`` run around each window's
    insert, inside the same transaction, with that window's bounds (floor exclusive,
    end inclusive).

    A source smaller than one window runs EXACTLY the unwindowed statement, so
    opting a small table in is a no-op rather than a behaviour change.

    ⚠ NOT EVERY STEP CAN BE WINDOWED AS WRITTEN. A statement that contains an
    aggregate over the WHOLE source runs that aggregate once per window, which
    turns a linear step quadratic -- silently, since the result stays correct.
    Three steps carried that shape (``keywords``, ``article_links``,
    ``article_source_relationships``): a ``rep`` subquery GROUPing the entire
    source to pick one representative row per identity group. Each now calls
    ``_materialise_rep`` FIRST and joins the result on ``rep_id = i.id``, which
    is O(1) per row. Before opting a NEW step in, read its SQL for subqueries
    whose FROM is the source table rather than the target -- and if you find
    one, materialise it rather than accepting the quadratic.
    """
    if src is None:
        if key_column is None:
            return _insert_window(con, batch_id, table, insert_sql, params)
        return _insert_window(con, batch_id, table, insert_sql, params, key_column)
    if key_column is not None:
        raise ValueError("a windowed insert cannot record a natural key; key_column is for unwindowed steps")

    if _WINDOW_MARK not in insert_sql:
        raise ValueError(
            sentence.said(
                "windowed insert into {table!r} is missing {WINDOW_MARK} -- without it the whole-corpus statement "
                "would run once per window",
                table=sentence.judged(table),
                WINDOW_MARK=sentence.judged(_WINDOW_MARK),
            )
        )
    if params:
        raise ValueError("a windowed insert binds its own parameters; pass none")
    if not _SAFE_KEY_NAME.fullmatch(src_key):
        raise ValueError(sentence.said("unsafe window key {src_key!r}", src_key=sentence.judged(src_key)))
    # Windowing is only behaviour-preserving where a second candidate for one
    # identity cannot survive; see _WINDOWED_STEPS for what establishes that and
    # for the measurement behind it. Refusing here rather than in a test alone
    # means the property is enforced on the real path, not just on the paths a
    # test happens to drive.
    if _WINDOWED_STEPS.get(src) not in _WINDOW_JUSTIFICATIONS:
        raise ValueError(
            sentence.said(
                "{src!r} is not a registered windowed step. Windowing changes what lands when the incoming corpus "
                "holds two rows sharing the dedup key: the whole-corpus statement keeps both, a windowed one keeps "
                "the first. Add it to _WINDOWED_STEPS with its justification (unique/rep/constraint), or to "
                "_NOT_WINDOWED with the reason.",
                src=sentence.judged(src),
            )
        )

    if _WINDOW_KEYS.get(src) != src_key:  # the preflight (row 1184) checked the keys in _WINDOW_KEYS, and only those
        raise ValueError(sentence.said("{src!r} windows on a key the preflight does not check", src=sentence.judged(src)))
    sql = insert_sql.replace(_WINDOW_MARK, f' AND i."{src_key}" > ? AND i."{src_key}" <= ?')
    # MIN as well as MAX: SQLite rowids may be negative if a row was inserted
    # with an explicit id, and starting at 0 would silently skip every such row.
    # The floor is exclusive, hence -1.
    # One aggregate per statement (row 1184's reads): SQLite seeks for a lone MIN or MAX, and scans the table for the two together.
    walk = _key_walk(con, src, src_key) or ""  # never None here: the preflight refuses such a table
    lo_min = int(_q(con, f'SELECT COALESCE(MIN("{src_key}"), 1) - 1 FROM inc."{src}" {walk}')[0][0])  # noqa: S608  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input; src_key is regex-validated above
    hi_max = int(_q(con, f'SELECT COALESCE(MAX("{src_key}"), 0) FROM inc."{src}" {walk}')[0][0])  # noqa: S608  # nosec B608 # as above
    step = _window_ids_for(con, src, lo_min, hi_max, src_key)
    # Row 1193: a window ends at the key of the step-th row past its floor (KEYSET, ``_keyset_hi``), never at floor + step.
    # On a dense unique key the two are the same window; on a sparse one (a forged 1 and 2**62) the arithmetic span made
    # one empty window per step ids, an effectively endless loop, where the keyset makes one window per step ROWS.
    wide = step > _MERGE_WINDOW_MAX_IDS  # only a table of _WINDOW_CEILING_FACTOR: its window's text is added up first
    before_window = before_window or (lambda lo, hi: None)
    after_window = after_window or (lambda lo, hi: None)
    if (hi_max - lo_min <= step or _keyset_hi(con, src, src_key, lo_min, hi_max, step + 1, walk) is None) and (
        not wide or _window_text_fits(con, src, src_key, lo_min, hi_max, walk)
    ):
        live_stats.import_step(table, 0, hi_max - lo_min)
        before_window(lo_min, hi_max)
        total = _insert_window(con, batch_id, table, sql, (lo_min, hi_max))  # one window holds every row
        after_window(lo_min, hi_max)
        live_stats.import_batch(table, total, None)  # no speed: its commit is the caller's, with other work before it
        live_stats.import_step(None)
        return total

    gaps = live_stats.any_gap(lambda past: _keyset_hi(con, src, src_key, past, hi_max, 1, walk), lo_min, hi_max)
    live_stats.import_step(table, 0, hi_max - lo_min, gaps=gaps)
    total, lo = 0, lo_min
    while lo < hi_max:
        began = time.monotonic()
        hi = _keyset_hi(con, src, src_key, lo, hi_max, step, walk)
        hi = hi_max if hi is None else hi  # never ``or``: a bound of 0 is a bound
        size = step
        if wide and not _window_text_fits(con, src, src_key, lo, hi, walk):
            size = _MERGE_WINDOW_MAX_IDS
            hi = _keyset_hi(con, src, src_key, lo, hi_max, size, walk)
            hi = hi_max if hi is None else hi
        before_window(lo, hi)
        new = _insert_window(con, batch_id, table, sql, (lo, hi))
        after_window(lo, hi)
        total += new
        # Commit the window, then reopen. The step's progress-handler watcher
        # (see _step_watch) still owns stop-and-tick INSIDE each statement; this
        # is what bounds the work any one statement must hold.
        con.execute("COMMIT")
        con.execute("BEGIN IMMEDIATE")
        # The task manager's rows per minute (R1256). The commit is in the time: much of a batch's writing happens there.
        live_stats.import_batch(table, new, time.monotonic() - began)
        lo = hi
        _window_tick(table, lo - lo_min, hi_max - lo_min, total, size)
    return total


def _window_tick(table: str, done_ids: int, total_ids: int, rows: int, step: int = 0) -> None:
    """Publish windowed progress into the beat. Report-only, never raises.

    This is the first honest ROW-level progress the merge has had: the step
    watcher can only report elapsed seconds, because it counts VM operations,
    which bear no relation to rows remaining. A window boundary knows exactly
    how much of the source id space is behind it.
    """
    try:
        from src.backup import runlog

        live_stats.import_step(table, done_ids, total_ids, step)
        runlog.statement(f"merge {table}: {done_ids:,}/{total_ids:,} ids, {rows:,} rows in")
    except Exception:  # noqa: BLE001 - reporting must never break a merge
        pass


#: VDBE operations between progress-handler callbacks during a merge step.
#: MEASURED on the merge's own INSERT..SELECT shape (encrypted, page_size 16384):
#: 1,000 -> ~38 callbacks/s, 100 -> ~536/s. 1,000 gives a live signal several
#: times a second with no measurable cost; smaller only adds Python calls.
_STEP_WATCH_OPS = 1000

#: How often the watcher publishes a tick and re-reads should_stop. A merge step
#: that runs for hours needs to be observable, not chatty: this is a HEARTBEAT,
#: never a percentage.
_STEP_WATCH_INTERVAL_S = 2.0


class MergeStepStopped(RestoreAborted):
    """The operator's Stop, landed INSIDE a long merge step.

    Subclasses :class:`RestoreAborted` deliberately: every existing handler
    already treats that as a normal outcome rather than an error (the volume job
    reports "stopped-by-operator"; the live corpus is byte-identical either way),
    and a stop that arrives mid-statement is the same event as one that arrives
    between steps -- only more responsive. Nothing downstream needs to learn a
    new exception to keep behaving correctly."""


#: Longest SQL prefix kept as a statement's label. Enough to tell the six
#: statements of a merge step apart; short enough that a killed run's journal
#: stays readable.
_STMT_LABEL_CHARS = 120


def _stmt_label(sql: str) -> str:
    """A stable, short, whitespace-collapsed label for one SQL statement.

    The statement is checked for the held passphrase WHOLE, before the whitespace is collapsed and before the cut: the label goes to the
    beat files and the journal, and a cut through a key leaves its start, which no later check can know. (Nothing the merge runs holds a
    key today -- ``tests/test_sink_sweep_writer_gaps.py`` pins that -- so this is the net beneath that reading.)"""
    return " ".join(scrubbed(sql or "").split())[:_STMT_LABEL_CHARS]


@contextmanager
def _step_watch(con, index: int, total: int, name: str, should_stop, step_cb, stmt_cb=None,
                detail=None):
    """Make a long merge step observable AND interruptible from inside.

    SQLite's progress handler runs every ``_STEP_WATCH_OPS`` VDBE operations
    during a statement, and **returning non-zero aborts that statement** --
    verified directly, not assumed: the abort raises ``OperationalError:
    interrupted`` and the enclosing ``BEGIN IMMEDIATE`` rolls back to zero rows.
    That is the whole mechanism, and it buys two things the merge did not have:

    STOP THAT WORKS. Ruling 2026-07-29 item 15 says a Stop is immediate. It was
    not: ``should_stop`` was read only BETWEEN the 14 steps, so during the step
    that actually takes the time the button did nothing. Now the operator's Stop
    lands inside the statement.

    A COUNTER THAT MOVES. The run journal reported ``merge_step 2/19`` unchanged
    for sixteen hours because step 3 published nothing internally. The tick is a
    LIVENESS signal -- elapsed seconds in this step -- and deliberately NOT a
    percentage: the handler counts VM operations, which bear no honest relation
    to rows remaining, and inventing a fraction from them would be exactly the
    fabricated progress this project forbids.

    Report-only in both directions: a raising ``step_cb`` can never break a merge,
    and a raising ``should_stop`` is treated as "do not stop" (a broken stop
    predicate must not abort an hours-long import by accident).

    ``detail`` is an optional callable returning a short string appended to the
    step name. Elapsed seconds prove a step is EXECUTING; they cannot say how far
    it has got, and for most steps nothing honest can. The search-index step is
    the exception -- it walks a known list of article ids, so it knows exactly
    how much of that list is behind it -- and it is also the step that ran for
    14.2 hours in the field with the counter frozen. A raising ``detail`` is
    ignored, like every other reporting path here.
    """
    t0 = time.monotonic()
    last = [t0]
    stopped = [False]

    def _tick() -> int:
        # THE STOP CHECK IS NOT RATE-LIMITED. It is an Event.is_set() -- a lock
        # read -- so at ~38 ticks/s it costs nothing, and rate-limiting it would
        # add up to _STEP_WATCH_INTERVAL_S of latency to the one control the
        # operator is actively waiting on. Only the REPORTING is throttled: that
        # one crosses into the journal and the UI.
        if should_stop is not None:
            try:
                if should_stop():
                    stopped[0] = True
                    return 1  # aborts the running statement
            except Exception:  # noqa: BLE001 - a broken predicate never aborts a merge
                pass
        if step_cb is None:
            return 0
        now = time.monotonic()
        if now - last[0] < _STEP_WATCH_INTERVAL_S:
            return 0
        last[0] = now
        label = name
        if detail is not None:
            try:
                extra = detail()
                if extra:
                    label = f"{name} — {extra}"
            except Exception:  # noqa: BLE001 - reporting never breaks a merge
                pass
        try:
            step_cb(index, total, label, round(now - t0, 1))
        except Exception:  # noqa: BLE001 - reporting never breaks a merge
            pass
        return 0

    # ---- per-STATEMENT timing ------------------------------------------- #
    # A step-level tick proved step 3 was executing; it could not say WHICH of
    # its six statements was executing, so a 14 h step still left nothing to act
    # on. SQLite's trace callback fires once per statement START, so statement N
    # ends when N+1 begins -- per-statement timing for the whole merge from ONE
    # hook, with no call-site changes.
    #
    # WHAT THE CALLBACK MAY DO IS THE LOAD-BEARING PART, and the first version of
    # this got it wrong. The comment here used to read "no per-row cost -- these
    # are bulk statements, a handful per step, not one per article". That is true
    # of step 3's six statements and FALSE across all 19 steps, and it was written
    # without counting. The `begin` side then journalled a flushed line per
    # statement, which on a 24 h merge wrote 1.6 GB and left the app unable to
    # boot. So: `begin` must be a STORE (see runlog.statement) and only a
    # genuinely slow statement earns a durable line.
    #
    # Completion is still reported as each statement ENDS rather than at step
    # exit: the run this was built for was KILLED at hour 14 and never reached
    # any exit path. An exit-only breakdown would have produced exactly the
    # nothing we already had.
    cur: list = [None]  # [(label, t_start)] or [None]
    # Row 489: Python phases (src/database/stmt_phases.py) run since the statement in flight started. Their time is
    # reported under their own name and taken off that statement, so the two still add up to the old single entry.
    in_python = [0.0]

    def _close(prev, now: float) -> None:
        own = max((now - prev[1]) - in_python[0], 0.0)
        in_python[0] = 0.0
        stmt_cb(index, name, prev[0], round(own, 3), False)

    def _phase(label: str, seconds: float) -> None:
        in_python[0] += seconds
        if stmt_cb is not None:
            stmt_cb(index, name, f"python: {label}", round(seconds, 3), False)

    def _trace(sql) -> None:
        try:
            now = time.monotonic()
            prev = cur[0]
            if prev is not None and stmt_cb is not None:
                _close(prev, now)
            elif prev is None:
                # A phase before the first statement already has its own entry; nothing is in flight to take it off.
                in_python[0] = 0.0
            label = _stmt_label(sql if isinstance(sql, str) else str(sql))
            cur[0] = (label, now)
            if stmt_cb is not None:
                stmt_cb(index, name, label, 0.0, True)
        except Exception:  # noqa: BLE001 - tracing never breaks a merge
            pass

    traced = False
    try:
        con.set_progress_handler(_tick, _STEP_WATCH_OPS)
    except Exception:  # noqa: BLE001 - an old/exotic driver simply gets the old behaviour
        yield
        return
    try:
        con.set_trace_callback(_trace)
        traced = True
    except Exception:  # noqa: BLE001 - statement timing is a BONUS; its absence never costs the step
        traced = False
    outer_listener = _stmt_phases.listen(_phase) if traced else None
    try:
        yield
    except Exception:
        # Deliberately NOT `except sqlite3.OperationalError`. The merge connection
        # comes from the raw connect() factory, so on an encrypted store it is a
        # SQLCIPHER3 connection, and sqlcipher3 raises its OWN exception classes --
        # `sqlcipher3.dbapi2.OperationalError` is not `sqlite3.OperationalError`.
        # A class-based catch here would miss the interrupt on exactly the store
        # every real corpus uses (the same cross-driver trap that made the
        # "database is locked" retry net dead on encrypted stores, fixed 2026-07-14).
        # Our own flag is the authority: if WE asked for the abort, this is it,
        # whatever the driver called it.
        if stopped[0]:
            # The transaction rolls back in merge_corpus's except, leaving the
            # working copy disposable and the live corpus untouched.
            raise MergeStepStopped(
                sentence.said(
                    "stopped during the merge (inside the '{name}' step) — nothing was written to your corpus",
                    name=sentence.judged(name),
                )
            ) from None  # the cause is a driver interrupt: its words are not carried
        raise
    finally:
        # Close out the statement still in flight, so the LAST one in a step is
        # reported too (it has no successor to end it). Runs on the abort path
        # as well -- when a stop lands inside a statement, the one it landed in
        # is exactly the one worth naming.
        with suppress(Exception):
            prev = cur[0]
            if prev is not None and stmt_cb is not None:
                _close(prev, time.monotonic())
                # Clear the published in-flight slot (empty label == nothing in
                # flight). Without this a finished step leaves its last statement
                # showing in every later beat, which reads as a stall in a step
                # that already completed.
                stmt_cb(index, name, "", 0.0, True)
            cur[0] = None
        if traced:
            _stmt_phases.listen(outer_listener)
            with suppress(Exception):
                con.set_trace_callback(None)
        with suppress(Exception):
            con.set_progress_handler(None, 0)
        live_stats.import_step(None)


def _build_map(con: sqlite3.Connection, name: str, select_old_new: str) -> None:
    """Create temp mapping table ``name(old -> new)`` from a SELECT old, new."""
    con.execute(f'DROP TABLE IF EXISTS temp."{name}"')
    con.execute(f'CREATE TEMP TABLE "{name}" (old INTEGER PRIMARY KEY, new INTEGER NOT NULL)')
    try:
        con.execute(f'INSERT INTO temp."{name}" (old, new) {select_old_new}')  # noqa: S608
    except Exception:
        if not _q(con, f"SELECT old FROM (SELECT NULL AS old, NULL AS new UNION ALL {select_old_new}) GROUP BY old HAVING COUNT(*) > 1 LIMIT 1"):  # noqa: S608  # nosec B608 # as above
            raise
        # Every other map matches on a key both schemas keep unique, so this is a store whose unique index is gone, not a user's data.
        raise MergeError(
            sentence.said(
                "one row of the backup matches two rows here ({table}), so it cannot be said which it is; nothing was imported",
                table=sentence.judged(name.removeprefix("map_")),
            )
        ) from None


# --------------------------------------------------------------------------- #
#  The corpus merge (single transaction on the working copy)
# --------------------------------------------------------------------------- #
#: Row 827: the ``analysis_limit`` used when the operator's knob (``OO_FTS_ANALYSIS_LIMIT``, "the PRAGMA optimize analysis
#: bound after a bulk load") reads 0, which means no limit to SQLite. It caps how many entries per index key the analysis
#: SAMPLES for its estimates; it does NOT cap what is read: see _refresh_working_copy_stats for the cost.
_MERGE_STATS_ANALYSIS_LIMIT = 1000

#: ``PRAGMA optimize``'s mask: 0x02 = ANALYZE the tables that may benefit, 0x10000 = consider EVERY table, not only those the
#: current connection has already queried. The merge's connection is new, so without 0x10000 the pragma checks no table at
#: all (measured: on SQLite 3.46.1 and SQLCipher's 3.54.1 a plain ``PRAGMA optimize`` left a stale ``sqlite_stat1`` exactly
#: as it was). 0x10000 arrived in SQLite 3.46.0; an older library ignores the bit, so the refresh is skipped there and says so.
_MERGE_STATS_OPTIMIZE_MASK = 0x10002
_MERGE_STATS_MIN_SQLITE = (3, 46, 0)


def _refresh_working_copy_stats(con: Any, should_stop: Callable[[], bool] | None = None) -> dict:
    """Refresh the WORKING COPY's planner statistics before the merge's heavy queries (row 827).

    A working copy is a copy of the live file, and keeps its ``sqlite_stat1``; a K > 1 import group then merges into it item
    after item. On the maintainer's mass import the statistics said ``articles`` was small long after it was not, and a
    statement whose join order was the planner's choice scanned the local table per window (row 826 fixed that statement's
    order; this keeps the statistics every other statement reads true).

    WHAT IT COSTS, honestly. ``PRAGMA main.optimize`` re-analyses a table only when its statistics are missing or its row
    count has drifted about tenfold from what they say (SQLite's own rule); otherwise it reads nothing and takes
    milliseconds. When it does re-analyse a table, ANALYZE reads EVERY index of that table in full: ``analysis_limit``
    caps the per-key sampling, not the reading. So the cost is the full size of the stale tables' indexes. Measured by
    the coordinator on a 2 M-article / 6 M-mention store about 100x stale: 7.8-8.6 s warm, 56.8 s cold, 9.8 s keyed, 2.26 GB
    read, the same bytes at limit 100 and 1000. The journal's ``seconds`` is the real cost of each run.

    WHERE: ``merge_corpus`` calls it INSIDE the merge's own transaction, after the last check that can refuse a restore
    (step 1, the country-code plan, which writes nothing) and before the first step that writes, so a refused restore
    writes nothing, the statistics land with the merge's first commit, and a merge that fails before it rolls them back
    with everything else. ``main`` only (the staged copy and a scratch file are not analysed); the live corpus is never
    opened; no write gate is taken. Its own writes (the statistics rows) stay out of the working copy's recorded write set
    through the one named allowance, :func:`src.database.connect.planner_stats_refresh_unrecorded`.

    STOP: ``should_stop`` is polled through a progress handler for the refresh only. SQLite rolls an interrupted
    statement's WHOLE transaction back, so a Stop returns ``state = "stopped"`` and the caller stops the merge. A failure
    runs inside a savepoint and is rolled back to it, journalled, and the merge goes on with the statistics it had -- unless
    the failure took the merge's transaction with it, which is then raised: nothing of a merge may continue outside its
    transaction. Journalled as ``merge_stats_refresh`` with ``seconds`` as a number; reasons are codes, never sentences."""
    from src.database.connect import planner_stats_refresh_unrecorded

    out: dict[str, Any] = {}
    stopped = {"yes": False}

    def _stop_tick() -> int:
        try:
            if should_stop is not None and should_stop():
                stopped["yes"] = True
                return 1
        except Exception:  # noqa: BLE001 - a failing stop check never interrupts the refresh
            return 0
        return 0

    def _journal() -> None:
        out["seconds"] = round(time.monotonic() - t0, 3)
        if out["state"] != "failed":
            _LOG.info(f"merge: working copy planner statistics {out['state']} in {out['seconds']} s")
        with suppress(Exception):  # reporting never breaks a merge
            from src.backup import runlog

            runlog.milestone("merge_stats_refresh", **out)

    t0 = time.monotonic()
    held = bool(con.in_transaction)
    try:
        raw = str(con.execute("SELECT sqlite_version()").fetchone()[0])
        out["sqlite"] = raw
        version = tuple(int(p) for p in raw.split(".")[:3])
        if version < _MERGE_STATS_MIN_SQLITE:
            out["state"] = "skipped"
            out["reason"] = "sqlite_below_3_46"
        else:
            from src.config.power_profiles import fts_analysis_limit

            limit = fts_analysis_limit() or _MERGE_STATS_ANALYSIS_LIMIT
            con.execute("SAVEPOINT oo_stats_refresh")
            if should_stop is not None:
                con.set_progress_handler(_stop_tick, _STEP_WATCH_OPS)
            try:
                with planner_stats_refresh_unrecorded(con):
                    # nosec B608 # both are ints: a clamped int from power_profiles (or the module constant) and a module constant
                    con.execute(f"PRAGMA analysis_limit={int(limit)}")  # noqa: S608
                    con.execute(f"PRAGMA main.optimize({_MERGE_STATS_OPTIMIZE_MASK:#x})").fetchall()  # noqa: S608
            finally:
                if should_stop is not None:
                    with suppress(Exception):
                        con.set_progress_handler(None, 0)
            con.execute("RELEASE oo_stats_refresh")
            out["state"] = "refreshed"
            out["analysis_limit"] = int(limit)
    except Exception as exc:  # noqa: BLE001 - a statistics refresh must never fail a merge by itself
        out["state"] = "stopped" if stopped["yes"] else "failed"
        if not stopped["yes"]:
            out["error"] = type(exc).__name__
        if con.in_transaction:
            with suppress(Exception):
                con.execute("ROLLBACK TO oo_stats_refresh")
                con.execute("RELEASE oo_stats_refresh")
        if not stopped["yes"]:
            _LOG.warning(f"merge: the working copy's planner statistics were not refreshed ({type(exc).__name__})")
        if held and not stopped["yes"] and not con.in_transaction:
            _journal()
            raise  # the merge's transaction went with it: nothing of the merge may continue outside it
    _journal()
    return out


def _stopped_before_step(name: str) -> str:
    return f"stopped during the merge (before the '{name}' step) — nothing was written to your corpus"


def merge_corpus(
    staged_corpus: Path, working_copy: Path, batch_meta: dict, progress_cb=None,
    cache_mb: int | None = None, should_stop: Callable[[], bool] | None = None,
    step_cb: Callable[[int, int, str, float], None] | None = None,
    stmt_cb: Callable[[int, str, str, float, bool], None] | None = None,
    trust_fetch_history: bool = True,
    library_part: dict | None = None,
    sample_checked_carry: bool = False,
) -> tuple[dict, int]:
    """Merge the staged corpus into the working copy. Returns (per-domain counts,
    batch_id). The working copy is disposable; the live DB is never touched.

    ``progress_cb(step_done, step_total, step_name)`` is called after each table-merge
    step so a caller can show a determinate progress bar + ETA for the "merging" phase
    (field ask 2026-07-02). It is REPORT-ONLY — wrapped so a reporting error can never
    affect the merge — and its granularity is per table-step (steps are uneven, so the
    derived ETA is an estimate, stated as such in the UI).

    ``cache_mb`` (2026-07-24 field-feedback Session A §4, "import owns the machine"):
    this connection is opened via the raw :func:`~src.database.connect.connect`
    factory, NEVER the pooled app engine — so the app's own ``OO_SQLITE_CACHE_MB``
    tuning (``src/database/session.py``) never reaches it, and the whole 14-step
    merge otherwise runs at SQLite's tiny compiled-in default page cache. When
    given, an enlarged ``PRAGMA cache_size`` is applied to THIS connection only —
    a pure resource-usage tuning knob (never a behaviour/correctness change), so
    it is safe unconditionally and best-effort (a tuning-PRAGMA failure must
    never break a merge).

    ``should_stop`` (field ruling 2026-07-29 item 15): checked between the
    table-merge steps AND, via :func:`_step_watch`, inside each one. Aborting
    discards the DISPOSABLE working copy; the live corpus is untouched either
    way -- that has always been true, and it is the commit point that matters
    (the ``os.replace`` at the end), not the transaction shape below.

    TRANSACTION SHAPE (changed 2026-08-06): the merge no longer runs as ONE
    transaction. Windowed steps (see ``_insert_tracked``'s ``src=``) commit
    between windows so that no single statement has to hold a whole corpus'
    worth of temp storage. A failure part-way therefore leaves a HALF-MERGED
    working copy rather than an empty one -- which is why ``merge_batches``
    starts at status ``merging`` and is only stamped ``merged`` at the end: a
    half-merged copy must never satisfy the already-merged skip
    (``_STATUS_MERGED``), or a resumed import would strand the rows it had not
    reached yet."""
    from src.database.connect import attach
    from src.database.connect import connect as db_connect

    con = db_connect(working_copy, check_same_thread=False, sqlcipher_host=_staged_keyed(staged_corpus))
    con.isolation_level = None  # explicit BEGIN/COMMIT (auto-BEGIN would collide)
    # Where the temp structures live depends on whether the working copy is ENCRYPTED. See
    # _temp_store_for: a PLAIN copy keeps its temp storage on disk (RAM per inserted row is the
    # measured reason), an ENCRYPTED one holds it in memory because the sorter's spill file is
    # written in the clear. The memory an encrypted merge may then need is checked first, so a
    # machine without it is told so before any row moves rather than killed part-way.
    scratch: Path | None = None
    try:
        temp_store = _temp_store_for(con)
        if temp_store == "MEMORY":
            incoming = _incoming_group_rows(con, staged_corpus)
            grouping_in = check_memory_for_encrypted_merge(incoming_rows=incoming)
            if grouping_in == "scratch":
                _preflight_scratch_space(working_copy, incoming)
                scratch = _attach_scratch(con, working_copy)
                _LOG.info(
                    "merge: memory is short for the in-RAM groupings; they run in an encrypted"
                    " scratch file beside the working copy (bounded RAM, slower on a fast disk)"
                )
    except BaseException:
        con.close()
        if scratch is not None:
            _remove_scratch(scratch)
        raise
    try:
        con.execute(f"PRAGMA temp_store={temp_store}")
    except Exception:  # noqa: BLE001 - a tuning PRAGMA must never break a merge
        pass
    if cache_mb:
        try:
            con.execute(f"PRAGMA cache_size=-{int(cache_mb) * 1024}")  # negative = KiB
        except Exception:  # noqa: BLE001 - a tuning PRAGMA must never break a merge
            pass
    # Captured BEFORE the transaction opens, because the failure path needs it AFTER the
    # rollback -- by then the trigger may be gone from sqlite_master and its own DDL with
    # it. See _restore_fts_insert_trigger for why the finally alone does not cover this.
    fts_trigger_ddl = _fts_insert_trigger_ddl(con)
    fts_title_trigger_ddl = _fts_insert_trigger_ddl(con, _FTS_TITLE_INSERT_TRIGGER)
    try:
        con.execute("PRAGMA foreign_keys=OFF")  # order is FK-safe; checked at the end
        attach(con, staged_corpus, "inc")  # keyed when the import sealed it (R829 A), else a plaintext member
        if cache_mb and _staged_keyed(staged_corpus):
            # A keyed ``inc`` decrypts every page it reads again: with the default cache a read in index order costs up
            # to 8.5x the plaintext one (measured, row 410), and it costs nothing more once ``inc`` has its own cache.
            # An attached schema keeps the default unless it is told, whatever ``main`` has.
            with suppress(Exception):  # a tuning PRAGMA must never break a merge
                con.execute(f"PRAGMA inc.cache_size=-{int(cache_mb) * 1024}")
        # The source joins key on (domain, feed_key): ``_merge_sources`` registers the incoming keys as a SQL function
        # (``oo_inc_feed_key``, derived by the ONE feed normaliser) before its first statement.
        # Row 1184: a window key that is not a whole number refuses the import here, before the batch row or any step writes.
        _refuse_unwindowable_keys(con)
        con.execute("BEGIN IMMEDIATE")
        results: dict[str, DomainResult] = {}

        cur = con.execute(
            "INSERT INTO main.merge_batches (imported_at, artifact_kind, origin_fingerprint,"
            " app_version, alembic_rev, manifest_json, source_digest, status)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                datetime.now(UTC).isoformat(timespec="seconds"),
                batch_meta.get("artifact_kind") or "unknown",  # never a guessed format (schema audit F7)
                batch_meta.get("origin_fingerprint", "unsigned"),
                batch_meta.get("app_version"),
                batch_meta.get("alembic_rev"),
                json.dumps(batch_meta.get("manifest")) if batch_meta.get("manifest") else None,
                # The digest identifies the artifact for the already-merged skip.
                # It used to rely on the whole merge being one transaction: the row
                # existed if and only if the merge committed. Windowed steps commit
                # mid-merge, so that no longer holds -- and the guarantee moved to
                # the STATUS below, which stays `merging` until every step has run.
                # A half-merged artifact must never be recorded as done, or the skip
                # would strand the rows it never reached.
                batch_meta.get("source_digest"),
                _STATUS_MERGING,
            ),
        )
        batch_id = int(cur.lastrowid or 0)

        # The operator's answer to "trust the backup scrapping history?" (Q701 note),
        # handed to `_merge_fetch_history` through the per-connection options table.
        # Set here, ONCE, so the step cannot read it from two places and disagree.
        _set_merge_option(con, "trust_fetch_history", "1" if trust_fetch_history else "0")
        if library_part is not None:  # row 1084 (R1051): opt-in; the caller's dict receives the part-bound ids
            from src.backup import part_import

            _set_merge_option(con, part_import.OPTION, "1")
            _sinks: dict[str, Any] = results  # type: ignore[assignment]  # a step's plain-dict channel, as _derived_carry
            _sinks[part_import.SINK] = library_part
        if sample_checked_carry:  # row 1085 (R1041): opt-in, read by the carry plan
            from src.backup import sample_check

            _set_merge_option(con, sample_check.OPTION, "1")

        steps = _merge_steps()
        pre_merge_max_id = int(con.execute("SELECT COALESCE(max(id), 0) FROM main.articles").fetchone()[0])
        # The FTS insert trigger is suspended across the steps and the index is
        # built once, from merged_rows, at the end. See _fts_insert_suspended for
        # the field measurement that made this the single biggest win available,
        # and for the two cheaper fixes it refutes.
        with _fts_insert_suspended(con) as fts_suspended:
            # COUNT the search-index build as a step. It is not a tail: on the
            # operator's 2026-08-08 import it was 51,116 s of a 51,631 s merge,
            # i.e. 99% of it. Reporting it as `(total, total)` against a
            # denominator that excluded it made its tick publish `done = total-1`
            # -- the same number the LAST table step publishes on completion, so
            # "18/19" meant either "watches finished" or "the search index has
            # been running for fourteen hours" and the journal could not tell
            # them apart. One more in the denominator separates them.
            total = len(steps) + (1 if fts_suspended else 0)
            for i, (name, fn) in enumerate(steps, 1):
                if should_stop is not None and should_stop():
                    # The `except` below rolls this BEGIN IMMEDIATE back; the working
                    # copy is disposable and the live corpus was never opened.
                    raise RestoreAborted(_stopped_before_step(name))
                # INSIDE the step, not just between steps. A single step can run for
                # HOURS (field 2026-08-03: 15.9 h in 'articles' alone), and for that
                # whole time the between-steps checks above are unreachable -- so a
                # Stop was inert during the longest phase of an import, and the run
                # journal's counter could not move. See _step_watch.
                with _step_watch(con, i, total, name, should_stop, step_cb, stmt_cb):
                    fn(con, batch_id, results)
                if i == _LAST_REFUSING_STEP_AT and _refresh_working_copy_stats(con, should_stop).get("state") == "stopped":
                    # Row 827: after the last check that can refuse a restore, before the first step that writes. A Stop
                    # inside it has rolled the merge's transaction back; the merge stops here, as at any step boundary.
                    raise RestoreAborted(_stopped_before_step(steps[i][0] if i < len(steps) else "search index"))
                # the guard-clause form: a loop whose body ends in a bare ``if`` has its back-edge outside the exception table of the ``try``
                # around it on CPython 3.13, so an interrupt delivered there would skip the ``except`` that rolls the merge back (R163)
                if progress_cb is None:
                    continue
                try:
                    progress_cb(i, total, name)
                except Exception:  # noqa: BLE001 - progress reporting must never break a merge
                    pass

            # INSIDE the suspend: the bulk load must not fire the trigger it
            # replaces. Reported as its own step so the operator sees indexing
            # rather than an unexplained tail after step 19.
            if fts_suspended:
                # The one step that CAN say how far it has got: it walks a known
                # list of ids. Everything else here reports elapsed seconds only,
                # because a VDBE-operation tick bears no honest relation to rows
                # remaining -- but a position in a list does.
                fts_prog: dict[str, object] = {"done": 0, "total": 0, "phase": "reading ids"}

                def _fts_detail() -> str:
                    done, tot = fts_prog.get("done"), fts_prog.get("total")
                    phase = fts_prog.get("phase")
                    if isinstance(tot, int) and tot and isinstance(done, int):
                        return f"{done:,}/{tot:,} articles ({phase})"
                    return str(phase)

                with _step_watch(con, total, total, "search index", should_stop, step_cb,
                                 stmt_cb, detail=_fts_detail):
                    results["article_fts"] = DomainResult(
                        new=_fts_index_merged_articles(con, batch_id, progress=fts_prog)
                    )
                # The titles-only index was not fed by the (suspended) trigger: say so, in the same
                # transaction, so its background backfill covers exactly the ids this merge added.
                if fts_title_trigger_ddl:
                    from src.database.fts_title import mark_behind

                    mark_behind(con, pre_merge_max_id)

        # Underscore keys carry non-table diagnostic blocks (the same convention
        # `_unmerged_tables` below uses); they are plain dicts, not DomainResults.
        results.pop("_library_part_sink", None)  # row 1084: the part-bound ids go to the caller, never into the report
        counts: dict[str, object] = {
            k: (v.as_dict() if hasattr(v, "as_dict") else v) for k, v in results.items()
        }
        unmerged, rejected = _unmerged_tables(con)
        if unmerged:
            counts["_unmerged_tables"] = unmerged  # stated, never silent
        if rejected:
            # Incoming table names that are not plain SQL identifiers: surfaced
            # (never silently dropped) and never interpolated/counted (OO-01).
            counts["_rejected_tables"] = rejected

        # Every step has run: only now is this artifact "merged". Before the
        # windowed steps this stamp was implicit in the single transaction; it is
        # explicit because it is no longer implicit, not as belt-and-braces.
        #
        # R24: a batch whose EVERY inserted article had its derived rows carried owes the
        # re-index nothing, so it is complete now rather than a backlog entry of zero.
        # Measured against merged_rows, never inferred from the plan: one uncarried
        # article keeps the batch 'merged', and the backlog counts that one.
        status = _STATUS_MERGED
        _plan: object = results.get("_derived_carry")
        _done = _plan.get("carried") if isinstance(_plan, dict) else None
        # ``articles`` = carried COMPLETELY (keyword rows and places-and-entities, each under its own stamp, R415): one carried for a half owes the other.
        _carried = int(_done.get("articles") or 0) if isinstance(_done, dict) else 0
        if _carried:
            _inserted = _count(
                con,
                "SELECT COUNT(*) FROM merged_rows WHERE batch_id = ? AND table_name = 'articles'",
                (batch_id,),
            )
            if _inserted and _carried >= _inserted:
                status = _STATUS_REINDEXED
        con.execute(
            "UPDATE main.merge_batches SET counts_json = ?, status = ? WHERE id = ?",
            (json.dumps(counts), status, batch_id),
        )
        con.execute("COMMIT")
        return counts, batch_id
    except Exception:
        # suppress(Exception), NOT suppress(sqlite3.Error). On any real corpus this
        # connection is SQLCIPHER3, and `sqlcipher3.Error` is NOT a subclass of
        # `sqlite3.Error` (verified) -- so a class-scoped suppress does not catch
        # the driver's own exception, and a failed ROLLBACK inside this handler
        # would propagate and REPLACE the real failure the operator needs to see.
        #
        # And it does fail, routinely: an interrupted statement (the operator's
        # Stop, see _step_watch) leaves SQLite having already rolled back, so this
        # ROLLBACK raises "cannot rollback - no transaction is active". Before this
        # fix, a Stop on an encrypted store surfaced as that message instead of as
        # the abort. A best-effort cleanup must never outrank the cause.
        with suppress(Exception):
            con.execute("ROLLBACK")
        # AFTER the rollback, never before: the rollback is what undoes the finally's
        # own CREATE whenever a windowed step already committed the DROP. Idempotent and
        # best-effort -- it must never replace the failure above.
        _restore_fts_insert_trigger(con, fts_trigger_ddl)
        _restore_fts_insert_trigger(con, fts_title_trigger_ddl, _FTS_TITLE_INSERT_TRIGGER)
        raise
    finally:
        con.close()
        if scratch is not None:
            # disposable whatever happened. Not only ids: while it exists it holds the incoming
            # rows' group keys (terms, URLs), encrypted with the corpus key like the corpus itself
            _remove_scratch(scratch)


_MERGE_HANDLED = {
    "keyword_categories", "sources", "source_groups", "source_group_association",
    "source_metadata", "articles", "keywords", "article_keyword_association",
    "article_keywords", "keyword_mentions", "keyword_family_overrides",
    "keyword_supergroups", "keyword_supergroup_members", "external_sources",
    "source_articles", "article_links", "article_source_relationships",
    "article_analyses", "article_mentioned_dates", "wiki_pages", "wiki_revisions",
    "law_documents", "law_revisions", "commodity_prices", "market_extraction_rules",
    # 2026-11-19, R753: a law document's move from one published format to another.
    "law_format_changes",
    "link_classification_rules", "source_credibility_rules", "source_candidates",
    "source_qualification_attempts", "host_mismatch_confirmed",
    # 2026-11-28, row 463 (R852): feed addresses proposed from a crawled page, and the operator's accept or dismiss of each.
    "feed_proposals",
    # 2026-11-17, row 121 (G4): a person's keep / set-aside decision on a suggested IPCC prediction.
    "ipcc_predictions",
    # 2026-12-18, row 1149 (0.8 row A): UCDP's conflict events and which release of each dataset is live.
    "conflict_datasets", "conflict_events",
    # 2026-08-03, from the P0 validation on the operator's 16.5 GB corpus: these rode
    # inside every artifact and no handler copied them, so a FRESH-INSTALL restore
    # dropped them. Each has a unique constraint the schema itself defines, so its
    # cross-corpus identity is the schema's answer rather than one we invented.
    "stat_figures", "stat_subscriptions", "hazard_event_details", "keyword_tags",
    # 2026-08-03, the remaining five. These have NO unique constraint, so "the same row in
    # another corpus" was a DESIGN DECISION the schema could not answer -- each was left
    # unmerged with its question stated rather than guessed at. The maintainer ruled all
    # five that day; each handler's docstring records its identity and why.
    "watches", "watch_matches", "ai_custom_prompt", "ai_keyword", "law_revision_summaries",
    # 2026-09-16, Q404 🔒 = a (gate row K): the tentative LLM translation tier. Its
    # cross-corpus identity is the schema's own `uq_keyword_translation`, recorded in
    # `_merge_ai_layer`'s docstring beside the two it deliberately differs from.
    "keyword_translations",
    # 2026-09-16, the Q701 note: the per-feed fetch history, adopted only where this
    # corpus has no row of its own and only when the operator trusted it.
    "feed_fetch_state",
    # R24 (2026-09-24): CARRIED for an article whose engine stamp and inputs match this
    # corpus, and otherwise rebuilt by the post-swap re-index exactly as before -- see
    # `_plan_derived_carry`. The places and entities left _MERGE_NOT_CARRIED for it; the
    # stamps table is never copied, only WRITTEN, for the rows the carry itself wrote.
    "article_mentioned_places", "article_entities", "article_index_stamps",
    # R415: the places-and-entities stamp, the second of the two. Written (never copied) for the places and entities the carry itself wrote,
    # under the same rule as the keyword stamp; it left _MERGE_NOT_CARRIED for it.
    "article_www_stamps",
    # R824 (row 405): what each engine id is a hash of. READ by the carry plan to name the component an incoming stamp differs in, never
    # copied: a carried stamp names THIS machine's engine, whose row index_article writes here.
    "index_engines",
    # 2026-09-30, R61 (item 12): the ≈ titles are deduced metadata and ride the backup; they
    # left _MERGE_NOT_CARRIED for it. See `_merge_ai_layer`.
    "article_title_translations",
    # 2026-09-30, R71 (b) and Q823 = a (OSM data may leave the machine with OSM's credit and the
    # ODbL, which the attribution seam already adds to a backup that holds a place). The Places
    # and the Wikidata items they carry are deduced from a public source, not written by a person,
    # so they ride the backup under the same rule as every other deduced item: a restore ADDS
    # what this corpus lacks, and where it holds the same place or item with other values it
    # keeps the incoming ones beside its own. See `_merge_places`.
    "places", "wikidata_items",
    # 2026-09-30, R61 slice 3: the differences a backup was carrying travel with it.
    "metadata_alternates",
}
# Deliberately not merged: the other corpus's OWN import history + schema/FTS internals,
# plus ``app_state`` — per-machine settings/UI prefs (DB-reliability D1 / T10: local wins
# entirely, incoming values are never adopted by a merge).
#
# ``event_imports`` (Wave 4 J) stays here as a REASONED deliberate omission, NOT a "handler
# not built yet" TODO (Wave 5 L analysis). It is a DERIVED FULL-REPLACE MIRROR of the
# authoritative ``calendar_feed_imports.json`` side-file: ``event_store.sync_imports`` DELETEs
# the whole table and re-INSERTs the flattened JSON on every save, so the table has NO
# independent identity — it is a cache of the JSON. The events restore additively through the
# side-file UNION-merge (``merge_side_files`` -> ``merge_imported_store``), the merge target.
# A native ``_MERGE_HANDLED`` handler for the TABLE would be actively WRONG while the JSON is
# authoritative: (1) it would DOUBLE-ACCOUNT the same events in the restore report — once as
# table rows in ``plan``, once as JSON entries in ``side_files``; (2) its natural row
# ``local-wins`` semantics would DIVERGE from the side-file's ``union sources/uids`` semantics
# (which wins regardless, being the source of truth). So the table stays side-file-authoritative
# and the report stays clean (no ``_unmerged_tables`` entry), while ``run_restore``'s post-swap
# ``_refresh_event_mirror`` keeps the durable table CORRECT after a restore (the side-file merge
# runs with ``mirror=False`` PRE-swap — it must not touch the still-live OLD DB, torture T1/T7 —
# so without the refresh the mirror would stay stale until the next calendar write). The true
# native UNION-merge is the LARGER D1 follow-up that RETIRES the JSON as the merge target
# (making the table the source of truth); that is out of this slice's scope. Restore
# correctness is sacred — honest deferral beats a double-count bug.
_MERGE_IGNORED = {"merge_batches", "merged_rows", "alembic_version", "app_state", "event_imports"}

# THE THIRD STATE, made explicit (P0 validation on the 16.5 GB / 794k-article live corpus,
# 2026-08-03). A table in neither registry above falls through to ``_unmerged_tables``, where
# it is COUNTED in the restore report and COPIED BY NOTHING -- the "reported-but-not-merged"
# middle state that reads as intentional. That is the exact shape of the 2026-07-24
# ``source_qualification_attempts`` bug, whose recorded lesson asked for "a completeness check
# that a new table must join one set or the other". This registry IS that check's third set:
# it does not change merge behaviour at all, it just makes the debt nameable, so a NEWLY added
# table cannot land here silently (tests/test_merge_completeness.py fails until it is triaged).
#
# The live report showed only NINE of these, because ``_unmerged_tables`` skips empty tables --
# so the operator's own evidence UNDER-STATES the gap by five, and would under-state it
# differently on a corpus that used watches or the AI layer. Split by what a FRESH-INSTALL
# restore would actually lose (the P0.2 acceptance bar), which is the only case where any of
# this bites: a self-restore sees every row as a duplicate and hides the whole question.
_MERGE_NOT_CARRIED: dict[str, str] = {
    # (a) REBUILT by the post-swap re-index from the article text. EMPTY since R24: the
    # places and entities that lived here are now carried for a certified article and
    # rebuilt for every other one, so they moved to _MERGE_HANDLED. The reasoning they
    # carried is kept, because it still decides what may be left to a re-index:
    #
    # WHY THEIR SIBLING ``article_mentioned_dates`` IS MERGED UNCONDITIONALLY -- this
    # looked like an inconsistency (all three are written by the same index_article
    # pass) and it is NOT. ``article_mentioned_dates`` carries a ``status`` column:
    # datestore.set_status() is a human confirm/reject, and reads filter
    # ``status != 'rejected'``. A re-index recreates every date as a fresh
    # ``candidate``, so NOT merging dates would silently discard the operator's own
    # judgements. Places and entities have no such column -- purely derived, so a rebuild
    # is lossless. THE RULE, for whoever adds the next one: a derived table may be left
    # to the re-index only while it carries no human decision.
    # (b) PER-MACHINE or self-healing: losing them costs nothing durable.
    "derived_meta": "corpus epoch + derived bookkeeping, rebuilt on demand",
    # S05-01 S6 (Q605 = b): the did-you-mean deletion table is derived WHOLE from the
    # keyword vocabulary by its own job; a carried copy would point at another corpus'
    # keyword ids. The next build after a restore covers the merged vocabulary.
    "spell_deletes": "the did-you-mean table, derived from the keywords and rebuilt by its job",
    # R830 (row 408 PR 3): the incoming corpus's own unscreened articles. Every article a restore ADDS is queued here on this side
    # whatever the other corpus said, and one it already holds was screened here, so an incoming row says nothing true about this corpus.
    "screening_pending": "this corpus's own queue of articles the junk screening has not reached; a restore queues what it adds",
    # Row 1085 (R1041, R1054): this corpus's own record of the articles a restore carried by a sample. A restore writes its own marks for
    # what IT carries that way; an incoming article that was carried by a sample elsewhere is told by its stamp (carried_from_batch < 0)
    # and is re-analysed here, or sampled again when the option is on, never carried as analysed.
    "article_sample_checks": "this corpus's own marks of articles carried by a sample; a restore writes the marks for what it carries",
    # R625: the per-day keyword counts trending reads, derived WHOLE from the mentions by their own job, and
    # their stale-day marks and state. A carried copy would describe another corpus's mentions; the restore
    # bumps the corpus epoch, which rebuilds them over the merged corpus.
    "keyword_day_counts": "the per-day keyword counts, derived from the mentions and rebuilt by their job",
    "keyword_day_dirty": "the days of the per-day keyword counts to bring up to date, per machine",
    "keyword_day_state": "the build state of the per-day keyword counts, per machine",
    # `places` and `wikidata_items` LEFT THIS LIST on 2026-09-30 (R71 b, Q823 = a). They were
    # held back while the ODbL question was open; the maintainer answered it, and a restore
    # that dropped them would have cost a Wikidata re-read at one request per 10 seconds and
    # a re-materialise of every notable place. They now have a handler (`_merge_places`).
    # `feed_fetch_state` LEFT THIS LIST on 2026-09-16 (the Q701 note, gate row K). The
    # reading above -- per-machine, self-healing, re-learned next pass -- was correct
    # about the mechanism and was overturned as a POLICY: re-learning it costs a full
    # re-download of every feed on the first pass after a fresh-install restore, which
    # is exactly what the note forbids. It now has a handler (`_merge_fetch_history`)
    # whose adoption the operator's trust toggle gates.
    "stat_snapshots": "local hourly counters; recording resumes, history is machine-local",
    # R826 (row 409, stage 1): the split corpus's registry and id counter describe THIS machine's own files. Another
    # corpus's rows would name files that are not here and ranges this counter never gave out.
    "corpus_segments": "this machine's segment files and their id ranges (R826)",
    "corpus_id_counter": "this machine's article-id range counter (R826)",
    # Q1101 = a (2026-09-15). An admission event records that THIS instance's engine
    # enabled THIS instance's row, and its prior_enabled/prior_status describe that row
    # before the flip. Carrying another corpus's events would offer an undo that restores
    # a state this corpus never had -- a reversal to a fabricated prior. So it is not
    # carried, and it is here rather than in _MERGE_IGNORED precisely because an audit
    # trail's whole value is accountability: the restore report should SAY that N
    # admission records were left behind, not drop them silently.
    "source_admission_events": (
        "this instance's own admission decisions; prior_enabled/prior_status describe a "
        "row in THIS corpus, so an imported event's undo would restore a state that "
        "never existed here"
    ),
    # (c) GENUINELY OWED A HANDLER: not recomputable from the corpus, not per-machine, and
    # dropped by a fresh-install restore. The four with a unique constraint the SCHEMA
    # defines were built 2026-08-03 (stat_figures, stat_subscriptions, hazard_event_details,
    # keyword_tags) -- their cross-corpus identity was the schema's answer, not one we made up.
    #
    # The other five had NO unique constraint, so "the same row in another corpus" was a
    # DESIGN DECISION nothing in the database could answer, and inventing one silently is how
    # a merge starts duplicating or dropping. They were left here with their QUESTIONS stated
    # rather than guessed at; the maintainer ruled all five on 2026-08-03 and they now have
    # handlers, each recording its ruled identity and the reasoning in its own docstring.
    # This section is deliberately kept (empty of entries) as the place the next such table
    # goes: an unanswerable identity is a reason to state the question, never to guess.
}


# THE SAME COMPLETENESS CHECK, ONE GRANULARITY DOWN (2026-08-03).
#
# ``_MERGE_NOT_CARRIED`` above closed the TABLE-level hole. The identical defect exists per
# COLUMN and was still open: an ``INSERT INTO t (cols) SELECT ...`` allowlist silently drops
# every column added to the model AFTER the INSERT was written. Fourteen columns across
# seven tables had gone that way -- the deduced-language channel, the socket-observed source
# IPs, both versioned-source payloads, the law's own language, two provenance fields and the
# super-group RING marker -- each confirmed behaviourally through a real ``merge_corpus``.
#
# It is a worse failure mode than a missing table: a missing table is at least COUNTED in the
# restore report, whereas a dropped column produces a row that arrives, a column that is
# nullable, and a value that is a plausible NULL. Nothing errors and nothing is reported.
#
# So every model column of a merged table must now be either IN its INSERT or named here with
# the reason it must not be carried (tests/test_merge_carries_every_column.py enforces it).
# Anything else is an oversight by definition.
_MERGE_COLUMN_INTENTIONALLY_OMITTED: dict[str, str] = {
    # (a) DENORMALISED COUNTERS, reconciled after the merge from the rows themselves.
    # Copying an incoming count would ADD it to a local count over the same underlying rows
    # and double it; `_reconcile_source_counters` / `backfill_keyword_counters` recompute
    # them from truth instead. The reconciliation is the merge's own final step, so this is
    # a handover, not a gap.
    "sources.article_count": "denormalised counter; recomputed post-merge (copying it would double-count)",
    "sources.counter_reconciled_at": "the reconciliation's own stamp; set by the reconcile, never copied",
    "sources.outlet_id": "derived from domain and id by three triggers on sources (R177); an incoming id means nothing here, and the INSERT fires them",
    "keywords.article_count": "denormalised counter; recomputed post-merge (copying it would double-count)",
    "keywords.mention_count": "denormalised counter; recomputed post-merge (copying it would double-count)",
    "keywords.last_reconciled_at": "the reconciliation's own stamp; set by the reconcile, never copied",
    # (b) PER-MACHINE state. Meaningful only for the instance that observed it: the other
    # machine's crawl clock says nothing about when THIS one last crawled, and adopting it
    # would defer a crawl that is genuinely due.
    "sources.last_crawled_at": "per-machine crawl clock; the other instance's value is not a fact about this one",
    # articles.keyword_indexed_at is the same shape, and adopting it would do active harm
    # rather than merely be meaningless: it records when THIS instance last ran the keyword
    # pass, and the backfill queue orders by it NULLS FIRST. A merged-in article that this
    # instance has never indexed must sort at the FRONT of that queue; carrying the other
    # machine's stamp would sort it behind every genuinely-never-attempted article and
    # claim an examination that never happened here -- the exact inversion the column
    # exists to prevent. NULL is the true value, and the post-swap re-index sets it from
    # local evidence in the same pass that produces the mentions.
    "articles.keyword_indexed_at": "per-machine index clock; a NULL correctly means this instance has never indexed the article, and adopting a foreign stamp would sort it behind articles that have never been looked at",
    # (c) CARRIED ELSEWHERE, not by the INSERT -- so an AST reading of the INSERT alone
    # under-reports coverage here. `parent_id` is a SELF-referential FK, so it cannot be
    # resolved in the same statement that creates the rows it points at; `_merge_keyword_
    # categories` runs a dedicated remap UPDATE through temp.map_kwcat immediately after.
    # Listed rather than left undeclared precisely so the next reader does not "fix" a
    # column that is already handled.
    "keyword_categories.parent_id": "self-FK; remapped by a dedicated UPDATE after map_kwcat is built",
    # The same shape, one table over (Q917, 2026-09-18): a revision's diff anchor names
    # another row in `law_revisions`, so copying the incoming local id would point at
    # whatever row happens to hold it here. `_merge_law` runs a dedicated remap UPDATE
    # through temp.map_law_rev immediately after that map is built. Listed rather than
    # left undeclared precisely so the next reader does not "fix" a column that is
    # already handled -- the note the parent_id entry above earned.
    "law_revisions.diff_base_revision_id": (
        "self-reference; remapped by a dedicated UPDATE after map_law_rev is built"
    ),
    # (d) The article's own top keyword (rulings 23/38/39) used to be listed here, as
    # derived from mentions the merge does not copy. Since R24 it RIDES the article INSERT
    # -- set from the carry plan for an article whose rows are carried, NULL for every
    # other -- so it is carried where it can be exact and omitted where it cannot, by one
    # statement. See `_plan_derived_carry` for why it is computed from LOCAL keyword ids.
}


def _merge_steps() -> tuple[tuple[str, Callable[..., None]], ...]:
    """The ordered, FK-safe merge steps, named so a caller can report which is running.

    Hoisted out of ``merge_corpus`` 2026-08-03 so there is ONE source of truth: the
    per-step timing test used to hardcode "14", which meant adding a step reddened a test
    about instrumentation for a reason that had nothing to do with instrumentation. It now
    reads this tuple, so the guard is the PROPERTY (every declared step gets a named
    timing) rather than a number somebody has to remember to bump.

    The order is load-bearing and unchanged: parents before children, because the child
    handlers join the ``temp.map_*`` tables their parents build.
    """
    return (
        # FIRST, and the order is the whole point (Q310 = a): every handler below
        # that COPIES or ADOPTS a country value -- `_merge_sources`'s INSERT,
        # `_adopt_article_metadata`'s adoptable `country`
        # (`_ADOPTABLE_ARTICLE_COLUMNS`) -- must see the incoming corpus already in
        # the store's canonical form, or an old backup's `fr` lands beside a migrated
        # `FRA` and the two never dedupe. See `src/backup/country_codes.py` for which
        # columns are in scope, and for the two that deliberately are not.
        ("country codes", _normalise_country_codes),
        ("keyword categories", _merge_keyword_categories),
        ("sources", _merge_sources),
        # KEYWORDS BEFORE ARTICLES since R24 (2026-09-24). Nothing in the keyword step
        # reads an article; the carry plan needs the local keyword ids to resolve each
        # carried article's top keyword, and must run BEFORE the article INSERT so that
        # value rides the insert instead of a second write of every carried article row.
        ("keywords", _merge_keywords),
        ("derived-row carry plan", _plan_derived_carry),
        # Row 1084 (R1051): with the opt-in on, which new articles go into a new library part instead (each placed before
        # any article row is written). After the carry plan, whose verdicts it reads; before ``articles``, which leaves
        # them out. Off, it writes nothing.
        ("library part plan", _plan_library_part),
        ("articles", _merge_articles),
        ("article-keyword links", _merge_article_keyword_links),
        ("keyword mentions", _merge_keyword_mentions),
        ("curation", _merge_curation),
        ("link graph", _merge_external_link_graph),
        ("article derivations", _merge_article_derivations),
        ("wiki", _merge_wiki),
        ("law", _merge_law),
        ("markets", _merge_markets),
        ("rule tables", _merge_rule_tables),
        ("source candidates", _merge_source_candidates),
        # 2026-08-03: the tables the P0 validation caught riding inside every artifact
        # with no handler. After their parents, whose id maps they join.
        ("official statistics", _merge_statistics),
        ("hazard details", _merge_hazard_details),
        ("keyword tags", _merge_keyword_tags),
        # 2026-08-03, once their cross-corpus identities were ruled. `watches` has no FK
        # so it could sit anywhere; `ai_keyword` MUST follow the article step, whose
        # temp.map_articles it joins.
        ("watches", _merge_watches),
        # Row 121: no FK, keyed by the SPM catalog key and the sentence hash, so it needs no id map.
        ("IPCC predictions", _merge_ipcc_predictions),
        # Row 1149: no FK, keyed by (dataset, version, event_id), so it needs no id map.
        ("conflict events", _merge_conflict_events),
        ("AI layer", _merge_ai_layer),
        # 2026-09-30, R71 (b). After `articles`, whose temp.map_articles a place's body joins.
        ("places", _merge_places),
        # 2026-09-16, the Q701 note. After `sources`, whose temp.map_sources it joins.
        # ALWAYS a step, even when the operator untrusted the history: a restore that
        # adopted nothing because they said not to, and a restore that had nothing to
        # adopt, are different facts, and only a step that runs can report which.
        ("fetch history", _merge_fetch_history),
        # LAST (R61 slice 3): the alternates a backup carried re-attach to rows every step
        # above has by now inserted, so an item that arrived in this very restore is found.
        ("metadata alternates", _merge_metadata_alternates),
    )


#: ASCII-only case fold, as SQLite folds identifiers (``str.lower`` also folds non-ASCII).
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
#: Handled tables whose handler looks them up ignoring ASCII case (``_has_table_nocase``).
_NOCASE_HANDLED = frozenset({"conflict_datasets", "conflict_events"})


def _unmerged_tables(con: sqlite3.Connection) -> tuple[dict[str, int], list[str]]:
    """Tables present in the incoming corpus that no handler covered.

    Returns ``(unmerged, rejected)``. ``unmerged`` maps each such table to its
    row count so nothing is ever dropped silently. ``rejected`` lists incoming
    table names that fail the ``_SAFE_TABLE_NAME`` allowlist -- those are NOT a
    legitimate artifact (the app's own schema uses only plain identifiers), so
    they are surfaced (never silently dropped) but never interpolated into SQL
    or counted (audit OO-01: the incoming name is untrusted input, not our own
    fixed schema)."""
    out: dict[str, int] = {}
    rejected: list[str] = []
    for (name,) in _q(
        con,
        "SELECT name FROM inc.sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'article_fts%'",
    ):
        if name in _MERGE_HANDLED or name in _MERGE_IGNORED:
            continue
        # Row 1206: the conflict handler finds its tables as SQLite resolves names, ignoring
        # ASCII case, so a table stored as ``Conflict_Events`` is carried and must not also be
        # listed here. Only those two: every other handler checks for its table by exact case
        # and skips a differently-cased one, which therefore still belongs in this report.
        if name.translate(_ASCII_LOWER) in _NOCASE_HANDLED:
            continue
        if not _SAFE_TABLE_NAME.fullmatch(name):
            rejected.append(name)
            continue
        # The identifier is now allowlist-validated AND quoted -- two independent
        # defences against a hostile table name breaking out of the SQL string.
        n = _count(con, f"SELECT COUNT(*) FROM inc.{_ident(name)}")  # noqa: S608  # nosec B608 # identifier is allowlist-validated (_SAFE_TABLE_NAME) AND quoted (_ident); see audit OO-01
        if n:
            out[name] = n
    return out, rejected


#: The per-connection channel `merge_corpus` uses to hand a step an option the caller
#: chose. A `temp` table rather than a parameter because `_merge_steps()` is read and
#: monkeypatched as a zero-argument function in several suites, and a `sqlite3.Connection`
#: is a C type that accepts no attributes -- so this is the one place left that is
#: explicit, per-connection (never process-global) and readable by a test.
_MERGE_OPTIONS_DDL = "CREATE TEMP TABLE IF NOT EXISTS merge_options (key TEXT PRIMARY KEY, value TEXT)"


def _set_merge_option(con, key: str, value: str) -> None:
    con.execute(_MERGE_OPTIONS_DDL)
    con.execute("INSERT OR REPLACE INTO temp.merge_options (key, value) VALUES (?, ?)", (key, value))


def _merge_option(con, key: str, default: str) -> str:
    try:
        row = con.execute(
            "SELECT value FROM temp.merge_options WHERE key = ?", (key,)
        ).fetchone()
    except Exception:  # noqa: BLE001 - a missing options table means "nobody set one"
        return default
    return default if row is None else str(row[0])


def _merge_metadata_alternates(con, batch_id, results) -> None:
    """The differences a backup was carrying travel too (R61, item 12, slice 3).

    "Aggregate and accumulate": a value machine A's restore left beside machine B's must not be
    lost when B's backup is restored on C. Each incoming alternate is re-attached to THIS
    corpus's own row by its natural identity (never by the exporter's ids), and only when it
    still contradicts what this corpus holds -- an alternate whose value a local row already
    has is no difference here. It arrives ``pending``, under this batch. Its ``origin`` column
    stays the exporter's (the capture's de-duplication keys on it); its tag names this restore
    as the arrival and keeps the exporter's own tag whole under ``carried``.

    An alternate this corpus already keeps (same table, origin and field set) is not stored again: by identical identity, and for a law
    item also when it lands on the same local row, since the jurisdiction spelling an identity carries depends on what else its backup holds.

    An alternate whose item this corpus lacks, or that is not well-formed, is counted as
    deferred, never invented a home and never allowed to fail the restore (it happens when the
    item's own insert was refused, when the exporter deleted the item after capturing the
    difference, or when the file is damaged); it travels again with the next backup. A discarded alternate
    returns when an older backup that still carries it is restored, like any other row that
    restore adds; discarding it again is one click.

    A backup that predates the table has nothing to carry."""
    from src.backup.provenance import ALTERNATE_SPECS

    r = DomainResult()
    results["metadata_alternates"] = r
    if not _inc_has_table(con, "metadata_alternates") or not _local_has_table(
        con, "metadata_alternates"
    ):
        return
    now = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")
    here = _q(
        con, "SELECT origin_fingerprint, imported_at, app_version FROM merge_batches WHERE id = ?",
        (batch_id,),
    )
    here_origin, here_at, here_version = here[0] if here else ("unsigned", None, None)
    notnull: dict[str, set[str]] = {}
    on_main: dict[str, bool] = {}
    law_held: dict[str, set[tuple]] = {}
    from src.backup.country_codes import staged_alternates_sql

    alt_join, alt_identity, alt_fields = staged_alternates_sql(con, "i")
    incoming = _q(
        con,
        f"SELECT i.table_name, {alt_identity}, {alt_fields}, i.provenance, i.origin FROM inc.metadata_alternates i"  # noqa: S608  # nosec B608 # fixed names from country_codes, no value
        + alt_join + " ORDER BY i.id",
    )
    for table, identity_json, fields_json, prov_json, origin in incoming:
        spec = ALTERNATE_SPECS.get(table)
        identity = _alternate_object(identity_json, scalars=True)
        fields = _alternate_object(fields_json, scalars=True)
        prov = _alternate_object(prov_json, scalars=False)
        if spec is None or identity is None or fields is None or prov is None:
            # An incoming file is untrusted input: anything that is not a flat JSON object is
            # counted and left behind, never allowed to fail the whole restore.
            r.deferred += 1
            continue
        if _count(
            con,
            "SELECT COUNT(*) FROM metadata_alternates WHERE table_name = ? AND identity = ?"
            " AND origin = ? AND fields = ?",
            (table, identity_json, origin, fields_json),
        ):
            r.duplicate += 1
            continue
        if table not in on_main:
            on_main[table] = _local_has_table(con, table)
        if not on_main[table]:
            # Named for `main`, never the attached backup: an unqualified name would fall
            # through to the incoming file's table when this corpus lacks it.
            r.deferred += 1
            continue
        tbl = _ident(table)
        if table not in notnull:
            notnull[table] = {
                c[1] for c in _q(con, f"PRAGMA main.table_info({tbl})") if c[3]  # tbl is a key of ALTERNATE_SPECS
            }
        where, params = _alternate_local_match(con, spec, identity, notnull[table])
        if where is None:
            r.deferred += 1
            continue
        rows = _q(con, f"SELECT MIN(rowid) FROM main.{tbl} WHERE {where}", tuple(params))  # nosec B608 # table is a key of ALTERNATE_SPECS, column names are module literals, values are bound
        local_id = rows[0][0] if rows else None
        if local_id is None:
            r.deferred += 1
            continue
        if spec["scope"] == "law":
            # A law alternate keeps the jurisdiction spelling its document had when it was recorded (``convert_alternate_countries``
            # leaves it with a document that kept that spelling), so one record's identity TEXT differs from one backup to the next
            # (``gbr`` where the backup also holds ``gb``, ``gb`` where it does not). The same item is therefore the same LOCAL ROW:
            # the one this identity resolves to, which an alternate of this origin and field set is already kept for (the capture
            # earlier in this restore stores the same row id), whatever spelling either was recorded under. Two siblings (``gbr``
            # and ``gb``) are two rows, so an alternate recorded against each stays with each.
            if table not in law_held:
                law_held[table] = {
                    (o, f, rid)
                    for o, f, rid in _q(
                        con,
                        "SELECT origin, fields, local_row_id FROM main.metadata_alternates"
                        " WHERE table_name = ? AND local_row_id IS NOT NULL",
                        (table,),
                    )
                }
            if (origin, fields_json, local_id) in law_held[table]:
                r.duplicate += 1
                continue
        same = " AND ".join(f"{c} IS ?" for c in spec["differs"])
        if _count(
            con,
            f"SELECT COUNT(*) FROM main.{tbl} WHERE {where} AND {same}",  # nosec B608 # as above
            tuple(params) + tuple(fields.get(c) for c in spec["differs"]),
        ):
            r.duplicate += 1  # this corpus already holds that value: no difference here
            continue
        # The tag names THIS restore as the arrival (the design's rule (i): origin is the
        # immediate backup's fingerprint, and a batch id means a batch of this corpus); what the
        # exporter recorded rides beside it, untouched, under ``carried``.
        tag = {
            **{k: prov.get(k) for k in ("v", "kind", "producer", "version", "prompt_text", "produced_at")},
            "origin": here_origin,
            "arrived": {"batch": batch_id, "at": here_at, "app_version": here_version},
            "carried": prov,
        }
        con.execute(
            "INSERT INTO main.metadata_alternates (batch_id, table_name, identity, local_row_id,"
            " fields, provenance, origin, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
            (batch_id, table, identity_json, local_id, fields_json, json.dumps(tag), origin, now),
        )
        if spec["scope"] == "law":
            law_held[table].add((origin, fields_json, local_id))
        r.new += 1
    r.note = "carried with the backup; re-attached to this corpus's own rows by identity"


def _alternate_object(raw, *, scalars: bool) -> dict | None:
    """``raw`` parsed as a JSON object, or None. ``scalars`` also demands flat values (an
    identity or a field set is only ever text, numbers, booleans or null)."""
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    if scalars and not all(v is None or isinstance(v, (str, int, float, bool)) for v in obj.values()):
        return None
    return obj


def _country_in_form_of(con, code: str) -> str:
    """A country code from a recorded difference, in the form the working copy (``main``) holds its codes. A value that
    is not a code stays as it is."""
    from src.backup.country_codes import canonical_country, store_form_of

    out = canonical_country(code, store_form_of(con))
    return code if out is None else out


def _alternate_local_match(
    con, spec: dict, identity: dict, notnull: Iterable[str] = ()
) -> tuple[str | None, list]:
    """The WHERE clause (and bound values) that finds an alternate's item in THIS corpus, or
    ``(None, [])`` when the item's parent (its article or law revision) is not here.

    ``notnull`` names the table's NOT NULL columns: those are compared plainly so an index can
    serve the lookup, and only the nullable ones pay for ``COALESCE``."""
    where: list[str] = []
    params: list = []
    scope = spec["scope"]
    if scope == "article":
        rows = _q(con, "SELECT id FROM articles WHERE hash = ?", (identity.get("article_hash"),))
        if not rows:
            return None, []
        where.append("article_id = ?")
        params.append(rows[0][0])
    elif scope == "law":
        # An alternate recorded before the jurisdiction joined the identity has none (as the
        # resolver in alternates.py allows): the first matching revision is then the home.
        juris = identity.get("jurisdiction")
        juris = juris if isinstance(juris, str) and juris else None  # a number or a boolean is no spelling (and must not fail the restore)
        rows = _q(
            con,
            "SELECT r.id, d.jurisdiction, d.id FROM law_revisions r JOIN law_documents d ON d.id = r.document_id"
            " WHERE d.url = ? AND r.content_hash = ? ORDER BY r.id",
            (identity.get("document_url"), identity.get("revision_content_hash")),
        )
        if juris:
            # The same document under another spelling of its jurisdiction is the same document (``law_jurisdiction_key``); the
            # document spelled as the alternate RECORDED it comes first (the staged copy leaves an identity as recorded where its own
            # document kept that spelling: ``convert_alternate_countries(keep_with_unconverted_document=True)``), then the one spelled
            # in the store's form, then the oldest: the ordering of the row the app resolves later (``alternates._local_row_id``).
            # (The map in ``_merge_law`` gives a document the row spelled like it, else the oldest: it has no alternate to follow.)
            from src.backup.country_codes import law_jurisdiction_key

            want = _country_in_form_of(con, juris)
            key = law_jurisdiction_key(want)
            rows = sorted(
                ((rid, j, did) for rid, j, did in rows if j == juris or law_jurisdiction_key(j) == key),
                key=lambda row: (row[1] != juris, row[1] != want, row[2], row[0]),
            )
        rows = rows[:1]
        if not rows:
            return None, []
        where.append("revision_id = ?")
        params.append(rows[0][0])
    for name, column in spec["match"].items():
        if column in notnull:
            where.append(f"{column} = COALESCE(?, '')")
        else:
            where.append(f"COALESCE({column}, '') = COALESCE(?, '')")
        params.append(identity.get(name))
    return " AND ".join(where), params


def _merge_fetch_history(con, batch_id, results) -> None:
    """Adopt the incoming corpus's fetch history -- or say plainly that we did not.

    The Q701 note (gate row K): the history of everything the app downloads rides the
    backup so a fresh install restored from an old backup does not re-download the same
    pages, WITH the operator's choice to trust it or not. ``src/backup/fetch_history.py``
    is the registry and the reasoning; this is the merge half.

    THE ADOPTION RULE IS FILL-A-GAP, NEVER OVERWRITE. A local ``feed_fetch_state`` row
    is this machine's own observation of that feed; the other instance's is not a fact
    about this one. So a row is adopted only where the local source has none -- which is
    every row on the fresh-install restore the note is about, and no row on a machine
    that has been collecting. That is the same "fill a local NULL, never overwrite a
    local value" rule the qualification and article-metadata adoptions already use.
    """
    from src.backup.fetch_history import FEED_FETCH_STATE_CARRIED

    trusted = _merge_option(con, "trust_fetch_history", "1") == "1"
    r = DomainResult()
    available = _count(con, "SELECT COUNT(*) FROM inc.feed_fetch_state")
    if not trusted:
        # Nothing is copied, and the count of what was ON OFFER is published: an
        # operator who untrusted a history needs to see what they declined, and a
        # bare zero cannot tell "you said no" from "there was nothing there".
        results["_fetch_history"] = {
            "trusted": False,
            "available": available,
            "adopted": 0,
            "method": (
                "the operator did not trust this backup's scraping history, so no "
                "per-feed fetch state was adopted and every feed will be re-fetched "
                "from scratch on the next pass"
            ),
        }
        results["feed_fetch_state"] = r
        return

    cols = ", ".join(FEED_FETCH_STATE_CARRIED)
    icols = ", ".join(f"i.{c}" for c in FEED_FETCH_STATE_CARRIED)
    key = "t.source_id = ms.new"
    r.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.feed_fetch_state i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " JOIN temp.map_sources ms ON ms.old = i.source_id"
        f" WHERE EXISTS (SELECT 1 FROM feed_fetch_state t WHERE {key})",
    )
    # OR IGNORE for the reason the article-keyword links use it: map_sources can
    # collapse two incoming sources onto one local row, so two incoming rows can
    # target the same PK within THIS statement, which a NOT EXISTS guard (a check
    # against the PRE-statement table) cannot see.
    r.new = _insert_tracked(
        con, batch_id, "feed_fetch_state",
        f"INSERT OR IGNORE INTO main.feed_fetch_state (source_id, {cols})"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        f" SELECT ms.new, {icols}"
        " FROM inc.feed_fetch_state i JOIN temp.map_sources ms ON ms.old = i.source_id"
        f" WHERE NOT EXISTS (SELECT 1 FROM feed_fetch_state t WHERE {key})",
    )
    results["feed_fetch_state"] = r
    results["_fetch_history"] = {
        "trusted": True,
        "available": available,
        "adopted": r.new,
        "method": (
            "per-feed conditional-GET validators and backoff adopted for feeds this "
            "corpus had no state for; a local row always wins, and last_checked_at is "
            "left empty because it records which machine did the checking"
        ),
    }


def _cc(con, table: str, column: str, alias: str = "i") -> str:
    """Row 439: the SQL a step reads the staged ``alias.column`` of ``table`` through, a registered country column as step 1
    converted it (``country_codes.staged_country_sql``). Every read of such a column of ``inc`` goes through here."""
    from src.backup.country_codes import staged_country_sql

    return staged_country_sql(con, table, column, alias)


def _normalise_country_codes(con, batch_id, results) -> None:
    """Merge step 1 (Q310 = a): canonicalise the incoming corpus's country codes.

    Publishes its account under the underscore key ``_country_codes`` -- the same
    non-table diagnostic-block convention ``_unmerged_tables`` uses -- so a restore
    report states what was converted, what the converter refused and what collided,
    rather than the merge quietly rewriting values nobody is told about.
    """
    from src.backup.country_codes import (
        STAGED_KEYS_DIFFER,
        StagedKeysDiffer,
        plan_staged_country_codes,
    )

    # Row 439: decided here, applied by the steps that read the columns (``_cc``); ``inc`` is never written, so this step does
    # not wait for the staged copy's integrity walk (R834) and the walk stays off the critical path.
    try:
        results["_country_codes"] = plan_staged_country_codes(con, schema="inc")
    except StagedKeysDiffer:
        # The file's own words (its column and index names) are never repeated: the refusal is this module's fixed sentence.
        raise MergeError(STAGED_KEYS_DIFFER) from None


#: Row 827: the 1-based position in _merge_steps of the last step that can refuse a restore before any step writes (step 1,
#: the country-code plan, reads the staged copy and writes nothing); the working copy's statistics are refreshed right
#: after it. A position, not the function: a caller (or a test) that swaps the step's handler still gets the refresh at the
#: same point. tests/test_merge_working_stats_row827.py pins that the step at this position is the country-code plan.
_LAST_REFUSING_STEP_AT = 1


def _merge_keyword_categories(con, batch_id, results) -> None:
    r = DomainResult()
    r.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.keyword_categories i "
        "WHERE EXISTS (SELECT 1 FROM keyword_categories m WHERE m.name = i.name)",
    )
    r.new = _insert_tracked(
        con, batch_id, "keyword_categories",
        "INSERT INTO main.keyword_categories (name, description, color, is_active, created_at, updated_at)"
        " SELECT i.name, i.description, i.color, i.is_active, i.created_at, i.updated_at"
        " FROM inc.keyword_categories i"
        " WHERE NOT EXISTS (SELECT 1 FROM keyword_categories m WHERE m.name = i.name)",
    )
    _build_map(
        con, "map_kwcat",
        "SELECT i.id, m.id FROM inc.keyword_categories i"
        " JOIN keyword_categories m ON m.name = i.name",
    )
    # Parent links for freshly inserted categories (self-FK remap).
    con.execute(
        "UPDATE main.keyword_categories SET parent_id ="
        " (SELECT mp.new FROM inc.keyword_categories i"
        "   JOIN temp.map_kwcat mc ON mc.old = i.id"
        "   JOIN temp.map_kwcat mp ON mp.old = i.parent_id"
        "  WHERE mc.new = keyword_categories.id)"
        " WHERE parent_id IS NULL AND id IN"
        " (SELECT row_id FROM merged_rows WHERE batch_id = ? AND table_name = 'keyword_categories')",
        (batch_id,),
    )
    results["keyword_categories"] = r


def _qualification_tally(
    con, *, kept: int, disagreed: int, catalogue_kept: int = 0
) -> dict:
    """What this import contributed to source QUALIFICATION, read off temp.qual_landed.

    Counts only -- never a score, and never a percentage of anything. Every figure is
    exact: the landing table holds one row per source whose verdict this merge either
    INTRODUCED (a source the merge added, already carrying a verdict) or ADOPTED (a
    source that existed here but had never been judged, or carried only the shipped
    catalogue's own stamp and met a measured one).

    ``engines`` is the criteria version that produced each verdict
    (``Source.qualification_criteria_version``) -- the "by which engine" the field ask
    names. A verdict whose criteria version was never recorded is reported under
    ``unrecorded`` rather than being dropped or attributed to the current engine: which
    engine judged it is exactly what is unknown there.
    """
    landed: dict[str, dict[str, int]] = {}
    for mode, verdict, n in _q(
        con, "SELECT mode, verdict, COUNT(*) FROM temp.qual_landed GROUP BY mode, verdict"
    ):
        landed.setdefault(str(mode), {})[str(verdict)] = int(n)

    engines = {
        (str(row[0]) if row[0] else "unrecorded"): int(row[1])
        for row in _q(
            con, "SELECT engine, COUNT(*) FROM temp.qual_landed GROUP BY engine"
        )
    }
    _span = _q(con, "SELECT MIN(stamped_at), MAX(stamped_at) FROM temp.qual_landed")
    stamped_from, stamped_to = _span[0] if _span else (None, None)

    introduced = landed.get("introduced", {})
    adopted = landed.get("adopted", {})
    # A catalogue-stamped row that was ALREADY qualified and received a measured `qualified`
    # was collectable before and after: it gained a measurement, not a source, so it is not
    # counted among the qualified sources that "arrived".
    confirmed = landed.get("confirmed", {})
    return {
        "introduced_qualified": introduced.get("qualified", 0),
        "introduced_disqualified": introduced.get("disqualified", 0),
        "adopted_qualified": adopted.get("qualified", 0),
        "adopted_disqualified": adopted.get("disqualified", 0),
        "confirmed_qualified": confirmed.get("qualified", 0),
        # Local-wins: verdicts this instance already held beyond the shipped catalogue's own
        # stamp (reached here, or adopted from an earlier import), left untouched.
        "local_verdict_kept": int(kept),
        "local_verdict_disagreed": int(disagreed),
        # Rows that carry only the shipped catalogue's stamp and were left alone: nothing was
        # measured here, so these are not "verdicts reached on this machine".
        "catalogue_stamp_kept": int(catalogue_kept),
        "engines": engines,
        "qualified_at_min": str(stamped_from) if stamped_from else None,
        "qualified_at_max": str(stamped_to) if stamped_to else None,
    }


def _same_source(i: str = "i", m: str = "m") -> str:
    """SQL: incoming source ``i`` (from ``inc.sources``) is the local source ``m`` (row J, S05-10).

    A source is identified by ``(domain, feed_key)``, and the incoming row's key is the registered
    ``oo_inc_feed_key`` function's (:func:`_incoming_feed_keys`, computed by ``_merge_sources`` before any
    statement reads it) -- derived by the ONE normaliser from the incoming ``rss_url``, never read from the
    incoming row: an older backup carries no key of its own and a newer one must not be able to name a key
    that disagrees with its feed. FALLBACK, deliberately narrow: when the backup holds exactly ONE source of
    the domain and this store holds exactly ONE, they are the same source even if the feed differs (the
    catalogue corrected a feed URL since the backup, or the operator edited it) -- before the key moved this
    was simply ``m.domain = i.domain``, and restoring an old backup must not resurrect a stale feed as a
    second source of the outlet. Anywhere either side holds several, only the exact key matches, so an old
    backup carrying two feeds of one domain yields two sources and a domain-keyed backup never duplicates an
    existing feed-keyed one."""
    return (
        f"({m}.domain = {i}.domain AND ({m}.feed_key = oo_inc_feed_key({i}.id)"  # noqa: S608  # nosec B608 # only the caller's literal aliases (i, m) are interpolated
        f" OR ((SELECT COUNT(*) FROM inc.sources x WHERE x.domain = {i}.domain) = 1"
        f" AND (SELECT COUNT(*) FROM main.sources y WHERE y.domain = {i}.domain) = 1)))"
    )


def _refuse_feeds_a_legacy_store_cannot_hold(con) -> None:
    """A backup that carries several feeds of one domain cannot be merged into a store whose ``sources`` is still keyed
    on the domain alone (the rebuild was refused at boot): the INSERT below would break UNIQUE (domain) and roll the
    whole merge back as a raw integrity error. Refused here instead, in words, with the live store untouched."""
    legacy = False
    for name, unique in _q(con, "SELECT name, \"unique\" FROM pragma_index_list('sources')"):
        if unique and [c[0] for c in _q(con, f"SELECT name FROM pragma_index_info('{name}')")] == ["domain"]:  # nosec B608 # an index name read from sqlite_master
            legacy = True
    if not legacy:
        return
    several = _count(
        con,
        "SELECT COUNT(*) FROM (SELECT domain FROM inc.sources GROUP BY domain"
        " HAVING COUNT(DISTINCT oo_inc_feed_key(id)) > 1)",
    )
    if several:
        raise MergeError(
            sentence.said(
                "this backup holds {several} site(s) with several feeds, and this store still keys a source on its "
                "domain alone (the boot step that moves it to (domain, feed) did not complete: see the log); nothing "
                "was merged. Restart the app so the step can run, or contact the maintainers if it keeps refusing.",
                several=several,
            )
        )


def _plan_sibling_feeds(con, same: str, r: DomainResult) -> list[int]:
    """R148, narrowed by R153: an incoming source whose feed matches none of the feeds this store holds for its domain is
    ADDED as a new sibling feed under that outlet (never mapped onto the oldest local row, which would file its articles
    under the wrong feed). Two things follow from it, both done HERE, before anything reads the incoming stamps:

    * a verdict is handed on in the DISQUALIFIED direction only (R153): if ANY measured local feed of the outlet is
      ``disqualified`` (R150), the sibling's stamp becomes ``disqualified``, so a locally disqualified outlet is never
      laundered back into collection by a sibling another instance judged. A ``qualified`` outlet hands nothing on: the
      sibling keeps what its own incoming evidence says (an incoming ``disqualified`` feed stays disqualified, an
      unjudged one stays unjudged: on a catalogue domain the boot's curated stamp then applies to it, unless a feed of
      the outlet is disqualified). The qualification tally reads what actually lands (``temp.sib_verdict``, read
      through ``COALESCE``);
    * the report lists each one with its reason and the rule that decided it (``verdict_rule``), and counts it.

    Returns the incoming ids whose verdict was taken from the outlet, for the ``inherited`` attempt rows written after
    the id map exists."""
    rows = _q(
        con,
        "SELECT i.id, i.domain, i.rss_url, i.status,"
        " (SELECT o.name FROM main.sources o WHERE o.domain = i.domain ORDER BY o.id LIMIT 1),"
        # R150/R153: any measured local feed of the outlet that is disqualified decides; nothing else is handed on.
        " (SELECT o.id FROM main.sources o WHERE o.domain = i.domain AND o.status = 'disqualified'"
        "   ORDER BY o.id LIMIT 1)"
        " FROM inc.sources i"
        f" WHERE NOT EXISTS (SELECT 1 FROM sources m WHERE {same})"  # nosec B608 # constant-only text from the module's own predicate
        "   AND EXISTS (SELECT 1 FROM main.sources o WHERE o.domain = i.domain)"
        " ORDER BY i.id",
    )
    # The incoming copy is never written (the staged file is read-only by convention, and a write that names no
    # ``main.`` is what ``test_merge_writes_name_main`` forbids): the override rides in a temp table the INSERT and the
    # qualification tally read through ``COALESCE``.
    con.execute("DROP TABLE IF EXISTS temp.sib_verdict")
    con.execute("CREATE TEMP TABLE sib_verdict (old INTEGER PRIMARY KEY, status TEXT, qualified_at TEXT, criteria TEXT)")
    inherited: list[int] = []
    for inc_id, domain, feed, status, outlet, strict_src in rows:
        takes = False
        if strict_src is None:
            rule = "no feed of the outlet is disqualified (a qualified verdict is not handed on)"
        elif status == "disqualified":
            rule = "the incoming feed is disqualified on its own evidence (a measured feed of the outlet is disqualified too)"
        else:
            rule = "a measured feed of the outlet is disqualified"
        if strict_src is not None and status != "disqualified":
            con.execute(
                "INSERT INTO temp.sib_verdict (old, status, qualified_at, criteria) VALUES (?, 'disqualified', NULL, NULL)",
                (inc_id,),
            )
            inherited.append(inc_id)
            takes = True
        r.siblings_total += 1
        if len(r.siblings) < _SAMPLE_LIMIT:
            r.siblings.append({
                "domain": domain, "incoming_feed": _shown_feed(feed), "outlet": outlet, "verdict_inherited": takes,
                "verdict_rule": rule,
                "reason": (f"feed not present locally, added under outlet {outlet}" if feed
                           else f"entry without a feed, added beside the feeds of outlet {outlet}"),
            })
    return inherited


def _shown_feed(feed: str | None) -> str | None:
    """A feed URL as the restore report writes it: its userinfo masked by the fetcher's own ``failure_url`` (R621, R634: the report
    is stored and shown, and a sibling a backup brings back can be the credentialed half of a pair). The row keeps the URL as given."""
    if not feed:
        return feed
    from src.ingest.fetch_verdict import failure_url  # imported on use, as R621's readers do

    return failure_url(feed)


def _record_inherited_sibling_verdicts(con, batch_id: int, inc_ids: list[int]) -> None:
    """The ``inherited`` attempt row (the same one the shipped overlay writes) for each sibling that took the outlet's
    verdict, tracked in the batch so an undo of the restore takes it away with the source."""
    if not inc_ids:
        return
    from src.catalog.qualification import CRITERIA_VERSION, VERDICT_INHERITED

    con.execute("DROP TABLE IF EXISTS temp.sib_inherit")
    con.execute("CREATE TEMP TABLE sib_inherit (old INTEGER PRIMARY KEY)")
    con.executemany("INSERT INTO temp.sib_inherit (old) VALUES (?)", [(i,) for i in inc_ids])
    _insert_tracked(
        con, batch_id, "source_qualification_attempts",
        "INSERT INTO main.source_qualification_attempts (source_id, attempted_at, verdict, criteria_version)"
        " SELECT ms.new, ?, ?, ? FROM temp.map_sources ms JOIN temp.sib_inherit s ON s.old = ms.old",
        (datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds"), VERDICT_INHERITED, CRITERIA_VERSION),
    )
    con.execute("DROP TABLE IF EXISTS temp.sib_inherit")


_BATCH_LABEL = re.compile(r"^\[from merge batch \d+\] ")


def _merge_host_confirmations(con, batch_id: int) -> DomainResult:
    """The host-mismatch CONFIRMED pairs (R193), carried by a restore under R195.

    Operator data: a person decided that a source legitimately publishes on another site, and a restore
    must not lose that. ``source_id`` is REMAPPED through ``temp.map_sources``, never copied raw. A pair
    is (source, the article's registrable site), so the rule is per pair:

    * Only the incoming corpus has it: the row is INSERTED, tracked in ``merged_rows`` like every other
      carried row, so an undo of this restore removes it.
    * Both corpora have it, or two incoming sources collapse onto one local source: ONE row remains. The
      EARLIEST ``confirmed_at`` wins, and the notes are joined in ``confirmed_at`` order. A note that came
      from the incoming corpus is prefixed ``[from merge batch N]`` so the joined text still says whose
      words each part is; a note already on the local row is kept exactly as it was. A note that is the
      same text as one already present is not repeated, so restoring the same backup twice changes
      nothing. THE JOIN IS AN UPDATE OF A PRE-EXISTING ROW: an undo removes the rows the batch inserted
      and leaves that row, with its labelled note, in place.
    """
    d = DomainResult()
    if not _inc_has_table(con, "host_mismatch_confirmed"):
        return d  # a backup written before the table existed carries none: nothing to merge, no row owed
    rows = con.execute(
        "SELECT ms.new, i.article_site, i.confirmed_at, i.note FROM inc.host_mismatch_confirmed i"
        " JOIN temp.map_sources ms ON ms.old = i.source_id ORDER BY i.confirmed_at, i.id"
    ).fetchall()
    if not rows:
        return d
    label = f"[from merge batch {batch_id}] "
    local = {
        (sid, site): (at, note)
        for sid, site, at, note in con.execute(
            "SELECT source_id, article_site, confirmed_at, note FROM main.host_mismatch_confirmed"
        )
    }
    # (source, site) -> list of (confirmed_at, note-or-None, came_from_incoming), local entry first.
    groups: dict[tuple[int, str], list[tuple[str, str | None, bool]]] = {}
    for key, (at, note) in local.items():
        groups[key] = [(at, note, False)]
    touched: set[tuple[int, str]] = set()
    for sid, site, at, note in rows:
        groups.setdefault((sid, site), []).append((at, note, True))
        touched.add((sid, site))
    fresh: list[tuple[int, str, str, str | None]] = []
    for key in sorted(touched):
        entries = sorted(groups[key], key=lambda e: (e[0], e[2]))  # confirmed_at order; local first on a tie
        earliest = entries[0][0]
        parts: list[str] = []
        # Whole notes already on the local row, each line with any earlier batch label removed: an incoming
        # note equal to one of them is a re-restore. EQUALITY, never substring: a short local note ("wire")
        # inside a longer incoming one, or inside the label itself, is a different note and must survive.
        seen: set[str] = set()
        if key in local and local[key][1]:
            for line in str(local[key][1]).split("\n"):
                seen.add(_BATCH_LABEL.sub("", line))
        for _at, note, incoming in entries:
            if not note or not note.strip():
                continue
            if incoming:
                if note in seen:
                    continue  # the same words are already there (a re-restore, or two copies of one note)
                seen.add(note)
                parts.append(label + note)
            else:
                parts.append(note)  # a local note is never dropped
        joined = "\n".join(parts) if parts else None
        if key in local:
            d.duplicate += 1
            if (earliest, joined) != local[key]:
                con.execute(
                    "UPDATE main.host_mismatch_confirmed SET confirmed_at = ?, note = ?"
                    " WHERE source_id = ? AND article_site = ?",
                    (earliest, joined, key[0], key[1]),
                )
        else:
            fresh.append((key[0], key[1], earliest, joined))
    if fresh:
        con.execute("DROP TABLE IF EXISTS temp.host_conf_final")
        con.execute(
            "CREATE TEMP TABLE host_conf_final (source_id INTEGER, article_site TEXT,"
            " confirmed_at TEXT, note TEXT)"
        )
        con.executemany("INSERT INTO temp.host_conf_final VALUES (?, ?, ?, ?)", fresh)
        d.new = _insert_tracked(
            con, batch_id, "host_mismatch_confirmed",
            "INSERT INTO main.host_mismatch_confirmed (source_id, article_site, confirmed_at, note)"
            " SELECT f.source_id, f.article_site, f.confirmed_at, f.note FROM temp.host_conf_final f",
        )
        con.execute("DROP TABLE IF EXISTS temp.host_conf_final")
    return d


def _merge_feed_proposals(con, batch_id: int) -> DomainResult:
    """Feed proposals (row 463, R852), carried by a restore: each is an operator decision or awaits one. Above all an
    ACCEPTED one says the source's feed came from an untrusted page, and its entries are kept to the source's own site
    (``src.ingest.feed_proposals.entry_site_for``): dropped, the merged source's feed would read as one the operator typed and
    collect entries from anywhere. ``source_id`` is REMAPPED through ``temp.map_sources``; a pair (source, address) the local
    store already holds keeps the local row and status (local wins, as for every decision here). Undo removes what this
    batch inserted."""
    d = DomainResult()
    if not _inc_has_table(con, "feed_proposals"):
        return d  # a backup written before the table existed carries none
    from src.ingest.feed_proposals import _host, address_refusal

    # The backup is untrusted input: its host column is never taken as written (the panel's other-host warning reads it,
    # and a row naming the source's own site beside another party's url would hide that warning), and its url is checked
    # by the same rule as a page link -- a row the app would not have recorded is not carried.
    con.create_function("oo_fp_host", 1, lambda u: (_host(u) or "") if isinstance(u, str) else None, deterministic=True)
    con.create_function("oo_fp_refused", 1, lambda u: 1 if address_refusal(u) is not None else 0, deterministic=True)
    d.new = _insert_tracked(
        con, batch_id, "feed_proposals",
        "INSERT INTO main.feed_proposals (source_id, url, host, origin, status, found_at, decided_at)"
        # An ACCEPTED row stays accepted only where the merged source reads that very address; elsewhere (the local source
        # kept its own feed, or none) it is carried as a proposal again, so the panel never counts a feed the source does not
        # read and the entry restriction never lands on a feed the operator typed.
        " SELECT ms.new, i.url, oo_fp_host(i.url), i.origin,"
        " CASE WHEN i.status = 'accepted' AND (s.rss_url IS NULL OR s.rss_url <> i.url) THEN 'proposed'"
        " WHEN i.status IN ('proposed', 'accepted', 'dismissed') THEN i.status ELSE 'proposed' END,"
        " i.found_at,"
        " CASE WHEN i.status = 'dismissed' OR (i.status = 'accepted' AND s.rss_url = i.url) THEN i.decided_at END"
        " FROM inc.feed_proposals i"
        " JOIN temp.map_sources ms ON ms.old = i.source_id"
        " JOIN main.sources s ON s.id = ms.new"
        " WHERE i.origin = 'crawl_page' AND oo_fp_refused(i.url) = 0 AND NOT EXISTS (SELECT 1 FROM main.feed_proposals m2 WHERE m2.source_id = ms.new AND m2.url = i.url)"
        " GROUP BY ms.new, i.url",
    )
    d.duplicate = max(0, _count(con, "SELECT COUNT(*) FROM inc.feed_proposals i JOIN temp.map_sources ms ON ms.old = i.source_id"
                                      " WHERE i.origin = 'crawl_page' AND oo_fp_refused(i.url) = 0") - d.new)
    return d


def _incoming_feed_keys(con) -> dict[int, str]:
    """The key each incoming source is matched and written under (R628, R634, the R628 reads): ``feed_key`` of its ``rss_url``,
    except where a rule below applies. For a URL that carries a userinfo, first:

    1. this store still holds the URL's pre-R628 key (the same feed, stored before R628: kept beside its twin, or not yet
       rewritten): that key, so the incoming copy is that row;
    2. a local row of the domain has exactly this ``rss_url``: that row's key (the oldest such row), so the incoming copy is that
       row whatever it stores.

    Then, for every incoming source a rule above did not place, URLs with a userinfo first, then by id:

    2b. no local row of the domain stores today's key, and a local row that no incoming source took by rule 1 or 2 stores a key
        from before R628 that reads as today's key (``read_feed_key``: an unhealed legacy row of this feed, under another login or
        with one where the incoming URL has none): that row's key, so the copy is that row and never a sibling of it (Steward 3's
        item 2, independent S4); the first incoming source to read so takes the row, so of a backup's pair the credentialed
        half takes the credentialed row and the plain half lands as its own row, as R634 lands a pair beside that row;
    3. for a URL with a userinfo, another incoming source of the domain derives the same key today (the backup holds one feed
       twice, with and without a login or with two logins, as a build before R628 could store it): the URL's pre-R628 key, so the
       pair lands as the two rows it was and the INSERT never meets ``UNIQUE (domain, feed_key)`` (R634);
    4. else ``feed_key``: one feed with and without a login is one source (R628).

    Cost: ONE query for the store's keys that hold an "@" (no parameter), ONE on the domain's index of ``main.sources`` for each
    incoming URL with a userinfo, and one on ``(domain, feed_key)`` for each source rule 2b could place (its parameters the
    domain and today's key, which holds no login); every comparison with a stored URL or key is made in Python, so a login is
    never a parameter. Never reads an incoming row's own key (the reason in :func:`_same_source`)."""
    from collections import Counter

    from src.database.feed_key import feed_key as _feed_key
    from src.database.feed_key import legacy_feed_key, read_feed_key

    rows = [(int(sid), str(domain or ""), url) for sid, domain, url in _q(con, "SELECT id, domain, rss_url FROM inc.sources")]
    today = {sid: _feed_key(url) for sid, _domain, url in rows}
    derived = Counter((domain, today[sid]) for sid, domain, _url in rows)
    # rule 2b's candidates: the store's rows whose key from before R628 reads as another key today, by (domain, that key), oldest first
    reads: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for lid, domain, key, url in _q(
        con, "SELECT id, domain, feed_key, rss_url FROM main.sources WHERE instr(feed_key, '@') > 0 ORDER BY id"
    ):
        read = read_feed_key(key, url)
        if read != (key or ""):
            reads.setdefault((str(domain or ""), read), []).append((int(lid), key or ""))
    keys: dict[int, str] = {}
    taken: set[int] = set()
    rest: list[tuple[int, str, str]] = []
    for sid, domain, url in rows:
        key, old = today[sid], legacy_feed_key(url)
        if old != key:
            # the domain's rows, compared here: the URL's login is never a parameter of the query
            held = _q(con, "SELECT id, feed_key, rss_url FROM main.sources WHERE domain = ? ORDER BY id", (domain,))
            same_key = next((int(lid) for lid, k, _u in held if (k or "") == old), None)
            same_url = [(int(lid), k or "") for lid, k, u in held if u == url]
            if same_key is not None:
                keys[sid] = old
                taken.add(same_key)
                continue
            if same_url:
                keys[sid] = same_url[0][1]
                taken.add(same_url[0][0])
                continue
        rest.append((sid, domain, url))
    rest.sort(key=lambda r: (legacy_feed_key(r[2]) == today[r[0]], r[0]))  # URLs with a userinfo first, then by id
    for sid, domain, url in rest:
        key, old = today[sid], legacy_feed_key(url)
        free = [(lid, k) for lid, k in reads.get((domain, key), ()) if lid not in taken]
        if free and not _q(con, "SELECT 1 FROM main.sources WHERE domain = ? AND feed_key = ? LIMIT 1", (domain, key)):
            keys[sid] = free[0][1]
            taken.add(free[0][0])
            continue
        if old != key and derived[(domain, key)] > 1:
            key = old
        keys[sid] = key
    return keys


def _carry_floor_record(con, batch_id) -> None:
    """Row 1029 (R1034): carry the values a restored OLD backup had cleared into this store's kept record.

    A backup of a store below the data floor gets the skipped data steps on its staged copy (``upgrade_database_file`` aligns
    it first), and those steps write their record into the STAGED copy's ``app_state``, which a merge never reads. For a
    source this merge INSERTED (``merged_rows``), the cleared value is now this store's: its record line is appended to the
    live record under the new source id, marked ``from_backup``, and the one-time notice is shown again. A source that was
    already here kept its own values (local wins), so its line is not carried.

    The backup is UNTRUSTED (second security read of #2686): a line is rebuilt from known keys only, its source's id, domain,
    name and feed are this store's row the merge inserted, never the backup's words, its field must be one the steps clear and
    its values plain short ones, at most one line per (source, field), and at most :data:`_FLOOR_CARRY_MAX` lines. It runs in a
    SAVEPOINT: a failure undoes only the carry and is logged, and one that took the merge's transaction with it is raised."""
    import json
    from datetime import UTC, datetime

    from src.database.migrate import FLOOR_CLEARED_KEY

    def _plain(v):
        return v if v is None or (isinstance(v, int) and not isinstance(v, bool) and -1000 < v < 1000) or (
            isinstance(v, str) and len(v) <= 64) else None

    held = bool(con.in_transaction)
    try:
        has = con.execute("SELECT 1 FROM inc.sqlite_master WHERE type = 'table' AND name = 'app_state'").fetchone()
        row = con.execute("SELECT value FROM inc.app_state WHERE key = ?", (FLOOR_CLEARED_KEY,)).fetchone() if has else None
        if row is None:
            return
        con.execute("SAVEPOINT oo_floor_carry")
        staged = json.loads(row[0])
        _SAME = _same_source()
        carried: list[dict] = []
        seen: set[tuple[int, str]] = set()
        for item in (staged.get("items") or []) if isinstance(staged, dict) else []:
            if len(carried) >= _FLOOR_CARRY_MAX:
                break
            if not isinstance(item, dict) or type(item.get("source_id")) is not int:
                continue
            field = item.get("field")
            if field not in ("country", "reliability_score") or (item["source_id"], field) in seen:
                continue
            seen.add((item["source_id"], field))
            hit = con.execute(
                "SELECT m.id, m.domain, m.name FROM inc.sources i JOIN main.sources m ON " + _SAME +  # nosec B608 # {_SAME} is built by _same_source from this module's literal aliases
                " JOIN main.merged_rows r ON r.batch_id = ? AND r.table_name = 'sources' AND r.row_id = m.id"
                " WHERE i.id = ?",
                (batch_id, item["source_id"]),
            ).fetchone()
            if hit is None:
                continue
            step = item.get("step") if item.get("step") in ("a3b4c5d6e7f8", "f4b5c6d7e8a9") else None
            # No feed address here (R734): the list's CSV reads each source's feed from the store when it is asked for.
            carried.append({"source_id": int(hit[0]), "domain": hit[1], "name": hit[2], "rss_url": None, "field": field,
                            "old": _plain(item.get("old")), "new": _plain(item.get("new")), "step": step, "from_backup": True})
        if carried:
            live = con.execute("SELECT value FROM main.app_state WHERE key = ?", (FLOOR_CLEARED_KEY,)).fetchone()
            try:
                rec = json.loads(live[0]) if live is not None else None
            except ValueError:
                rec = None
            if not isinstance(rec, dict) or not isinstance(rec.get("items"), list):
                rec = {"from_stamp": None, "items": []}
            now = datetime.now(UTC).isoformat()
            rec["items"] = rec["items"] + carried
            rec["at"], rec["dismissed"] = now, False
            con.execute(
                "INSERT OR REPLACE INTO main.app_state (key, value, updated_at) VALUES (?, ?, ?)",
                (FLOOR_CLEARED_KEY, json.dumps(rec, ensure_ascii=False, sort_keys=True), now),
            )
        con.execute("RELEASE oo_floor_carry")
    except Exception as exc:  # noqa: BLE001 - the record is a courtesy on top of the merge's rows
        if con.in_transaction:
            with suppress(Exception):
                con.execute("ROLLBACK TO oo_floor_carry")
                con.execute("RELEASE oo_floor_carry")
        if held and not con.in_transaction:
            raise  # the merge's transaction went with it: nothing of the merge may continue outside it
        log_failure(_LOG, "carrying a restored backup's cleared-values record failed", exc, level=logging.WARNING)


#: At most this many record lines carried from one backup (two per source at most; a backup holding more is crafted).
_FLOOR_CARRY_MAX = 200_000


def _merge_sources(con, batch_id, results) -> None:
    keys = _incoming_feed_keys(con)
    con.create_function("oo_inc_feed_key", 1, keys.get, deterministic=True)
    _refuse_feeds_a_legacy_store_cannot_hold(con)
    r = DomainResult()
    _SAME = _same_source()
    r.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.sources i WHERE EXISTS"  # noqa: S608  # nosec B608 # {_SAME} is built by _same_source from this module's literal aliases
        f" (SELECT 1 FROM sources m WHERE {_SAME})",
    )
    # Local wins entirely: differing incoming fields are REPORTED, never applied.
    for row in _q(
        con,
        "SELECT i.domain, i.name, m.name FROM inc.sources i"  # nosec B608 # {_SAME} is built by _same_source from this module's literal aliases and {_SAMPLE_LIMIT} is a module integer, never input
        f" JOIN sources m ON {_SAME}"
        " WHERE COALESCE(i.name,'') <> COALESCE(m.name,'')"
        f" LIMIT {_SAMPLE_LIMIT}",
    ):
        r.conflicts.append({"domain": row[0], "incoming_name": row[1], "local_name": row[2]})
    r.conflict = _count(
        con,
        f"SELECT COUNT(*) FROM inc.sources i JOIN sources m ON {_SAME}"  # noqa: S608  # nosec B608 # {_SAME} is built by _same_source from this module's literal aliases
        " WHERE COALESCE(i.name,'') <> COALESCE(m.name,'')",
    )
    # The QUALIFICATION STAMP (status / qualified_at / qualification_criteria_version)
    # rides this INSERT. It was omitted until 2026-07-24, and the omission was not
    # cosmetic: `Source.status` carries server_default='unqualified', so every source a
    # restore introduced landed UNQUALIFIED regardless of what the incoming corpus had
    # judged it. Two consequences, both real:
    #   * `select_sources` (scheduler/runner.py) admits only status='qualified', so a
    #     merged-in source was excluded from collection until re-trialled over the
    #     network at `qualification_per_pass` (default 5) a pass — a large multi-instance
    #     merge therefore starved its own collector.
    #   * WORSE, and the reason this is a data-safety fix rather than a nicety: a source
    #     the incoming corpus had DISQUALIFIED arrived indistinguishable from
    #     never-judged, and `select_unqualified` selects exactly status='unqualified' —
    #     so a merge LAUNDERED a known-bad source back into the trial queue with its
    #     backoff ladder reset. Carrying the stamp is what stops that.
    # Cross-version safe by construction: `prepare_staged` runs the alembic chain on the
    # staged copy first (§D7), and migration 8249f1450472 adds all three columns, so
    # `inc.sources` always has them by merge time even from a pre-qualification backup.
    # The WHERE NOT EXISTS guard is UNCHANGED: this only stamps sources the merge itself
    # introduces. For a domain that already exists locally the local row still wins
    # untouched (the merge's standing policy) — the incoming EVIDENCE for it is carried
    # instead by the source_qualification_attempts merge below, which is what keeps the
    # re-qualification ladder honest without overwriting a local verdict.
    # ---- what THIS import contributes to qualification (field ask 2026-08-10) ----
    # Recorded in a temp table rather than derived afterwards, because both halves are
    # only knowable BEFORE the statements that change them: "introduced" needs the
    # NOT EXISTS predicate that stops being true the moment the INSERT below runs, and
    # "adopted" needs the local row to still read 'unqualified'.
    # WHICH LOCAL STAMPS GIVE WAY (2026-09-30, diagnostics rank 14). Local data never gives way
    # on its own, and a local row that is `unqualified` has no verdict to defend. A local row
    # stamped by the shipped CURATED catalogue (status 'qualified', criteria version
    # oo-curated-catalog-1) is the second case: nothing was measured on this instance, the
    # stamp is the catalogue's default, not the user's own verdict. `qualification_overlay`
    # already treats it that way (a measured verdict outranks curation, in either direction).
    # Without the same rule here the merge copied another instance's MEASURED disqualification
    # into the attempt history below while the live status stayed 'qualified' -- the exact
    # inversion the integrity check reported on two field instances (psx.com.pk, law.go.kr,
    # wiadomosci.onet.pl). A local MEASURED verdict still wins in both directions, and an
    # incoming CURATED stamp never replaces anything (every instance stamps its own catalogue).
    from src.catalog.qualification import CURATED_CRITERIA_VERSION

    _cur = CURATED_CRITERIA_VERSION.replace("'", "''")
    _local_curated = (
        f"(m.status = 'qualified' AND COALESCE(m.qualification_criteria_version, '') = '{_cur}')"
    )
    _incoming_measured = (
        f"(i.status <> 'unqualified' AND COALESCE(i.qualification_criteria_version, '') <> '{_cur}')"
    )
    # ...BUT ONLY WHEN THE INCOMING STAMP IS THE NEWEST JUDGING EVIDENCE either side holds for
    # the domain (found by the Opus review of this change, reproduced with merge_corpus): this
    # merge copies the incoming attempt history below unchanged, so adopting an incoming stamp
    # over a local history that already holds a NEWER judging attempt would manufacture the
    # opposite inversion ("live disqualified, last judged qualified"). The give-way is blocked
    # only by a local NEWEST judging attempt that is at least as new as the incoming evidence
    # (a tie counts: the attempts merge keeps the local row) AND disagrees with the incoming stamp: one that agrees leaves the adoption consistent, and is
    # exactly how an already-inverted instance heals. No incoming judging attempt at all
    # counts as older than any local one.
    _judging = "'qualified', 'disqualified'"
    _local_newer_judging = (
        "EXISTS (SELECT 1 FROM source_qualification_attempts la"  # nosec B608 # constant-only text
        f"       WHERE la.source_id = m.id AND la.verdict IN ({_judging})"
        "          AND la.verdict <> i.status"
        # the local NEWEST judging attempt, ordered exactly as the integrity check orders it
        "          AND la.id = (SELECT lb.id FROM source_qualification_attempts lb"
        f"                       WHERE lb.source_id = m.id AND lb.verdict IN ({_judging})"
        "                       ORDER BY lb.attempted_at DESC, lb.id DESC LIMIT 1)"
        # `>=`, not `>`: the attempts merge dedupes on (source_id, attempted_at), so an incoming
        # attempt at the SAME instant is dropped and the local one stays the newest
        "          AND la.attempted_at >= COALESCE("
        "            (SELECT MAX(ia.attempted_at) FROM inc.source_qualification_attempts ia"
        f"             WHERE ia.source_id = i.id AND ia.verdict IN ({_judging})), ''))"
    )
    _adopts = (
        "((m.status = 'unqualified' AND i.status <> 'unqualified')"
        f" OR ({_local_curated} AND {_incoming_measured} AND NOT {_local_newer_judging}))"
    )
    sibling_ids = _plan_sibling_feeds(con, _SAME, r)
    con.execute("DROP TABLE IF EXISTS temp.qual_landed")
    con.execute(
        "CREATE TEMP TABLE qual_landed"
        " (domain TEXT, verdict TEXT, engine TEXT, stamped_at TEXT, mode TEXT)"
    )
    con.execute(
        "INSERT INTO temp.qual_landed (domain, verdict, engine, stamped_at, mode)"  # noqa: S608  # nosec B608 # {_SAME} is built by _same_source from this module's literal aliases
        " SELECT i.domain, COALESCE(sv.status, i.status),"
        " CASE WHEN sv.old IS NULL THEN i.qualification_criteria_version ELSE sv.criteria END,"
        " CASE WHEN sv.old IS NULL THEN i.qualified_at ELSE sv.qualified_at END,"
        " 'introduced' FROM inc.sources i LEFT JOIN temp.sib_verdict sv ON sv.old = i.id"
        " WHERE COALESCE(sv.status, i.status) <> 'unqualified'"
        f"   AND NOT EXISTS (SELECT 1 FROM sources m WHERE {_SAME})"
    )
    # The domains about to ADOPT a verdict (they exist here and were never judged, or carry
    # only the catalogue's curated stamp), and the ones where local-wins will apply because a
    # verdict was reached here already.
    # All four figures are measured against the PRE-MERGE local state: a first draft
    # counted `kept` after the INSERT, and a source the merge had just introduced then
    # read as a pre-existing local verdict (caught by the tally test, not by review).
    con.execute(
        "INSERT INTO temp.qual_landed (domain, verdict, engine, stamped_at, mode)"
        " SELECT i.domain, i.status, i.qualification_criteria_version, i.qualified_at,"
        " CASE WHEN m.status = 'qualified' AND i.status = 'qualified'"
        "      THEN 'confirmed' ELSE 'adopted' END"
        f" FROM inc.sources i JOIN sources m ON {_SAME}"
        f" WHERE {_adopts}"  # nosec B608 # constant-only predicate built above, no input
    )
    _kept = _count(
        con,
        f"SELECT COUNT(*) FROM inc.sources i JOIN sources m ON {_SAME}"
        f" WHERE i.status <> 'unqualified' AND m.status <> 'unqualified' AND NOT {_adopts}"
        f"   AND (NOT {_local_curated} OR {_local_newer_judging})",  # nosec B608 # constant-only predicate built above, no input
    )
    _catalogue_kept = _count(
        con,
        f"SELECT COUNT(*) FROM inc.sources i JOIN sources m ON {_SAME}"
        f" WHERE i.status <> 'unqualified' AND NOT {_adopts}"
        f"   AND {_local_curated} AND NOT {_local_newer_judging}",  # nosec B608 # constant-only predicate built above, no input
    )
    _disagreed = _count(
        con,
        f"SELECT COUNT(*) FROM inc.sources i JOIN sources m ON {_SAME}"
        f" WHERE i.status <> 'unqualified' AND m.status <> 'unqualified' AND NOT {_adopts}"
        f"   AND (NOT {_local_curated} OR {_local_newer_judging}) AND i.status <> m.status",  # nosec B608 # constant-only predicate built above, no input
    )
    r.new = _insert_tracked(
        con, batch_id, "sources",
        "INSERT INTO main.sources (name, domain, rss_url, rate_limit_ms, enabled, priority, tags,"  # noqa: S608  # nosec B608 # only {_SAME}, built by _same_source from this module's literal aliases
        " reliability_score, language, region, country, source_type, update_frequency,"
        " cacheability, status, qualified_at, qualification_criteria_version,"
        " catalog_baseline, feed_key)"
        " SELECT i.name, i.domain, i.rss_url, i.rate_limit_ms, i.enabled, i.priority, i.tags,"
        f" i.reliability_score, i.language, i.region, {_cc(con, 'sources', 'country')}, i.source_type,"
        " i.update_frequency, i.cacheability, COALESCE(sv.status, i.status),"
        " CASE WHEN sv.old IS NULL THEN i.qualified_at ELSE sv.qualified_at END,"
        " CASE WHEN sv.old IS NULL THEN i.qualification_criteria_version ELSE sv.criteria END,"
        " i.catalog_baseline, oo_inc_feed_key(i.id)"
        " FROM inc.sources i LEFT JOIN temp.sib_verdict sv ON sv.old = i.id"
        f" WHERE NOT EXISTS (SELECT 1 FROM sources m WHERE {_SAME})",
    )
    r.samples = _new_row_samples(con, batch_id, "sources", "m.domain")
    _carry_floor_record(con, batch_id)

    # ---- ADOPTION: a never-judged local row takes the incoming verdict ----
    # Field report 2026-08-10: "Export and import should integrate source having been
    # qualified ... to allow backup imports to add new validated sources to their list.
    # Currently I don't see this working."
    #
    # It did not work, and the 2026-07-24 fix above is not what was missing: that fix
    # stamps sources the merge INTRODUCES. The maintainer runs many instances all seeded
    # from the SAME catalog, so essentially every domain in an incoming backup ALREADY
    # EXISTS locally -- the INSERT's `WHERE NOT EXISTS` skips it, and the standing
    # local-wins policy left the local row at its `server_default='unqualified'`.
    # Reproduced against this function before it was changed: two domains present in
    # both corpora, judged qualified/disqualified in the incoming one, both ending
    # status='unqualified' with a NULL stamp -- while their attempt history carried
    # correctly. So one instance's qualification work was invisible to every other.
    #
    # The defect is that local-wins was defending a NON-judgement. `status` is exactly
    # unqualified|qualified|disqualified, and 'unqualified' means "no verdict has been
    # reached here" -- there is nothing to overwrite. Adopting the incoming stamp there
    # is pure information gain, and it is the SAME trust basis the merge already applies
    # one line above to a brand-new source: a domain that happens to pre-exist locally
    # but was never judged should not be treated differently from one that does not.
    #
    # It is deliberately BOTH directions. Adopting 'disqualified' is the safety
    # direction the 2026-07-24 entry argues for (a known-bad source stays out of
    # collection instead of being laundered back into the trial queue); adopting
    # 'qualified' is the direction the field ask names. Neither can overwrite a local
    # verdict: the `_adopts` predicate (a local 'unqualified', or a local CURATED stamp
    # meeting a measured one) is what keeps local-wins intact wherever this instance actually
    # judged the source itself -- in particular a local 'disqualified' can never be laundered
    # to 'qualified' by an incoming corpus.
    _inc_of_local = _same_source("i", "sources")
    con.execute(
        "UPDATE main.sources SET"
        f"  status = (SELECT i.status FROM inc.sources i WHERE {_inc_of_local}),"
        "  qualified_at = (SELECT i.qualified_at FROM inc.sources i"
        f"                  WHERE {_inc_of_local}),"
        "  qualification_criteria_version = (SELECT i.qualification_criteria_version"
        "                                    FROM inc.sources i"
        f"                                    WHERE {_inc_of_local})"
        " WHERE EXISTS (SELECT 1 FROM inc.sources i JOIN sources m ON m.id = sources.id"
        f"               WHERE {_same_source('i', 'm')} AND {_adopts})"  # nosec B608 # constant-only predicate built above, no input
    )
    results["_source_qualification"] = _qualification_tally(
        con, kept=_kept, disagreed=_disagreed, catalogue_kept=_catalogue_kept
    )

    _build_map(
        con, "map_sources",
        f"SELECT i.id, m.id FROM inc.sources i JOIN sources m ON {_SAME}",  # noqa: S608  # nosec B608 # {_SAME} is built by _same_source from this module's literal aliases
    )
    _record_inherited_sibling_verdicts(con, batch_id, sibling_ids)
    con.execute("DROP TABLE IF EXISTS temp.sib_verdict")  # read by the INSERT and the tally above; nothing reads it later

    g = DomainResult()
    g.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.source_groups i WHERE EXISTS"
        " (SELECT 1 FROM source_groups m WHERE m.name = i.name)",
    )
    g.new = _insert_tracked(
        con, batch_id, "source_groups",
        "INSERT INTO main.source_groups (name, description, color, is_tag_based, tag_pattern,"
        " priority, rate_limit_ms, enabled, created_at, updated_at)"
        " SELECT i.name, i.description, i.color, i.is_tag_based, i.tag_pattern,"
        " i.priority, i.rate_limit_ms, i.enabled, i.created_at, i.updated_at"
        " FROM inc.source_groups i"
        " WHERE NOT EXISTS (SELECT 1 FROM source_groups m WHERE m.name = i.name)",
    )
    _build_map(
        con, "map_groups",
        "SELECT i.id, m.id FROM inc.source_groups i JOIN source_groups m ON m.name = i.name",
    )
    g.new += _insert_tracked(
        con, batch_id, "source_group_association",
        "INSERT INTO main.source_group_association (source_id, group_id, added_at)"
        " SELECT ms.new, mg.new, i.added_at FROM inc.source_group_association i"
        " JOIN temp.map_sources ms ON ms.old = i.source_id"
        " JOIN temp.map_groups mg ON mg.old = i.group_id"
        " WHERE NOT EXISTS (SELECT 1 FROM source_group_association a"
        "  WHERE a.source_id = ms.new AND a.group_id = mg.new)",
    )
    results["source_groups"] = g

    m = DomainResult()
    m.new = _insert_tracked(
        con, batch_id, "source_metadata",
        "INSERT INTO main.source_metadata (source_id, language, country, region, city, timezone,"  # nosec B608 # column names are this file's own; the country expression is built by country_codes from fixed names
        " robots_txt_url, robots_allowed, crawl_delay, sitemap_url, favicon_url, logo_url,"
        " contact_email, social_twitter, social_facebook, social_linkedin, alexa_rank,"
        " last_checked, notes)"
        f" SELECT ms.new, i.language, {_cc(con, 'source_metadata', 'country')}, i.region, i.city, i.timezone,"
        " i.robots_txt_url, i.robots_allowed, i.crawl_delay, i.sitemap_url, i.favicon_url,"
        " i.logo_url, i.contact_email, i.social_twitter, i.social_facebook, i.social_linkedin,"
        " i.alexa_rank, i.last_checked, i.notes"
        " FROM inc.source_metadata i JOIN temp.map_sources ms ON ms.old = i.source_id"
        " WHERE NOT EXISTS (SELECT 1 FROM source_metadata m2 WHERE m2.source_id = ms.new)",
    )
    m.duplicate = max(0, _count(con, "SELECT COUNT(*) FROM inc.source_metadata") - m.new)
    results["source_metadata"] = m

    # The qualification ATTEMPT HISTORY (append-only, the vintage convention). Until
    # 2026-07-24 this table had NO handler at all — it appeared in neither
    # _MERGE_HANDLED nor _MERGE_IGNORED, so it fell through to _unmerged_tables: its row
    # count was reported and not one row was carried. That dropped the history for EVERY
    # domain in the incoming corpus, including domains that already existed locally.
    #
    # It matters because this table is the SYSTEM OF RECORD for the re-qualification
    # backoff ladder: `consecutive_disqualifications` counts the trailing run of
    # 'disqualified' verdicts newest-first, so losing the history silently reset every
    # merged source's ladder to zero.
    #
    # Merging it is what makes the fix complete for sources that already exist locally,
    # where the Source stamp above deliberately does NOT overwrite the local verdict: the
    # local row keeps its own current status (standing local-wins policy), while the
    # incoming EVIDENCE accumulates into the shared history the ladder actually reads. So
    # a domain disqualified on another instance still moves that instance's evidence into
    # this corpus even though its current stamp is left alone.
    #
    # source_id is REMAPPED through temp.map_sources (built above from a domain join), the
    # same machinery source_metadata/articles use — ids differ between corpora, which is
    # precisely why this table was non-trivial to merge rather than a one-line omission.
    # Dedup is on (source_id, attempted_at): re-importing the SAME backup twice adds
    # nothing, while two DIFFERENT instances' attempts on the same domain are genuinely
    # distinct attempts at distinct times and both survive. That predicate is served by
    # the table's own idx_qual_attempt_source_time index.
    # Row 450: the failing criteria's NAMES travel with the attempt when the backup has the column and the main
    # store has it too (an older backup has none: those rows arrive NULL, "not recorded", never guessed). A value is
    # copied only when it is made of lower-case letters, underscores and commas and fits the column, so another
    # instance's file can put nothing but criterion names into this one.
    carry_failing = (_has_column(con, "inc", "source_qualification_attempts", "failing_criteria")
                     and _has_column(con, "main", "source_qualification_attempts", "failing_criteria"))
    head = (
        "INSERT INTO main.source_qualification_attempts"
        " (source_id, attempted_at, verdict, criteria_version, failing_criteria)"
        " SELECT ms.new, i.attempted_at, i.verdict, i.criteria_version, " + _FAILING_CRITERIA_COPY
    ) if carry_failing else (
        "INSERT INTO main.source_qualification_attempts"
        " (source_id, attempted_at, verdict, criteria_version)"
        " SELECT ms.new, i.attempted_at, i.verdict, i.criteria_version"
    )
    q = DomainResult()
    q.new = _insert_tracked(
        con, batch_id, "source_qualification_attempts",
        head  # nosec B608 # module-local literals only
        + " FROM inc.source_qualification_attempts i"
        " JOIN temp.map_sources ms ON ms.old = i.source_id"
        " WHERE NOT EXISTS ("
        "   SELECT 1 FROM source_qualification_attempts m2"
        "   WHERE m2.source_id = ms.new AND m2.attempted_at = i.attempted_at)",
    )
    q.duplicate = max(
        0, _count(con, "SELECT COUNT(*) FROM inc.source_qualification_attempts") - q.new
    )
    results["source_qualification_attempts"] = q
    results["host_mismatch_confirmed"] = _merge_host_confirmations(con, batch_id)
    results["feed_proposals"] = _merge_feed_proposals(con, batch_id)
    results["sources"] = r


#: Article COLUMNS a duplicate may ADOPT from the incoming corpus, grouped so that
#: columns which are only meaningful together move together. Each group is
#: ``(anchor, [columns])``: the anchor is the column whose NULL-ness decides the whole
#: group, so a pair can never end up half-filled (a sentiment label without its score,
#: an observation time without the IP it belongs to).
#:
#: The rule for membership is the one the qualification fix established one level up:
#: a local NULL here means "never measured on this machine", NOT "measured and found
#: nothing", so filling it is pure information gain and can never overwrite a local
#: measurement. Anything where NULL carries a different meaning is excluded below.
_ADOPTABLE_ARTICLE_COLUMNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("published_at", ("published_at",)),
    ("language", ("language",)),
    ("detected_language", ("detected_language",)),
    ("author", ("author",)),
    ("word_count", ("word_count",)),
    ("reading_time", ("reading_time",)),
    ("region", ("region",)),
    ("country", ("country",)),
    ("content_multihash", ("content_multihash",)),
    ("sentiment_score", ("sentiment_score", "sentiment_label")),
    ("server_ip", ("server_ip", "ip_observed_at", "server_ip_reason")),
    # THE VERSION ANCHOR (S4). Adoptable, and the safety argument is the dedup predicate
    # itself: a duplicate matches on HASH, so the incoming row's text is BYTE-IDENTICAL
    # to the local one, and a revision that produced this exact body is a true answer for
    # this body. A local NULL means "we never recorded which revision this text came
    # from", so filling it is pure information gain and can never overwrite a local
    # recording. It is unrecoverable any other way -- the text is amendable, so a
    # re-fetch reads a LATER revision and can never rebuild which one this body is.
    # HONEST LIMIT, stated because the field is a provenance claim: two different
    # revisions can strip to identical text (a template- or whitespace-only edit), so an
    # adopted value names a revision that produced this body, not necessarily the one
    # THIS instance fetched. That is the same standing the adopted server_ip has, and it
    # is exactly what the column claims -- "the revision this stored text came from" --
    # never "when this instance fetched it".
    ("source_revision", ("source_revision",)),
    # THE NEWSLETTER List-Id. Adoptable on the same argument as the version anchor, and
    # here the argument is even tighter: a duplicate matches on HASH, so the incoming
    # row is the SAME message body, and a List-Id is a property of the message that
    # produced it -- not of the machine that read it. A local NULL means "carried no
    # List-Id, or imported before the column existed", so filling it is pure
    # information gain and can never overwrite a local recording. Unrecoverable any
    # other way: the header lives in a .eml this app does not keep, so an instance that
    # lost it cannot re-derive it from anything it stored.
    ("newsletter_list_id", ("newsletter_list_id",)),
    # THE FEED ENTRY'S OWN DATE (row 457, R847). Adoptable on the same argument as published_at: a duplicate matches on
    # HASH, so it is the same item, and the date its feed gave it is a property of the item, not of the machine that read
    # it. It is kept only for an article with no date of its own, so it moves only when NEITHER side has one (the extra
    # guard in _ADOPTION_EXTRA_GUARD); a local article that holds a feed date and adopts its own date from the incoming row
    # keeps both, and src.ingest.feed_entry_date.article_date always prefers its own.
    ("feed_entry_published_at", ("feed_entry_published_at",)),
)

#: An extra condition a group must meet besides its anchor's NULL, for a group that is meaningful only in one state of
#: another column. Read with ``m`` = the local row and ``i`` = the incoming one, as the UPDATE below names them.
_ADOPTION_EXTRA_GUARD: dict[str, str] = {
    "feed_entry_published_at": 'm."published_at" IS NULL AND i."published_at" IS NULL',
}

#: Every other Article column, and why it is NOT adoptable. This exists because the
#: 2026-08-03 AST column diff found fourteen columns silently dropped by an explicit
#: allowlist that nobody had compared against the model since it was written. A bare
#: allowlist fails OPEN and in silence; a completeness test over BOTH sets is what makes
#: a column added later a loud choice rather than a quiet loss.
_NOT_ADOPTABLE_ARTICLE_COLUMNS: dict[str, str] = {
    "id": "primary key",
    "url": "identity, not metadata: two articles duplicate on HASH and may legitimately "
           "carry different URLs, so copying one over the other rewrites provenance",
    "canonical_url": "NOT NULL, so never absent; and same identity argument as url",
    # Queue item 61 (the independent read, must-fix 3): a hash twin is often the same wire copy stored by another source from
    # another address, and adopting its host would say this article's own URL was fetched from that other site, for good.
    "fetched_host": "where THIS row's URL was fetched from, so the url argument applies: a duplicate matches on HASH and may "
                    "be another source's copy fetched from another site",
    "source_id": "remapped through temp.map_sources, never copied raw",
    "title": "content, and content equality is the dedup predicate itself",
    "content": "content (see title)",
    "compressed_content": "content (see title)",
    "hash": "the dedup key",
    "canon_version": "describes how THIS machine canonicalised its own url",
    # THE AUTO-ATTACH RECORD (Q1151). Not adoptable, and unusually the reason is that a
    # local NULL is not a gap at all: it means "nothing automated moved THIS article in
    # THIS install", which is a true and complete answer. Adopting a remote value would
    # assert that the local app performed an attach it never performed -- and the undo
    # believes that column, so it would then move an article this install never placed,
    # to a bucket its source_id may have nothing to do with (source_id is remapped
    # through temp.map_sources and never copied raw, so the remote pair does not even
    # travel together). The INSERT path DOES carry it, because there the whole row --
    # placement and record together -- comes from the backup and stays consistent.
    "newsletter_attached_via": "a local NULL is a real answer (nothing automated moved "
                               "this article here), and the undo acts on this column",
    "created_at": "local bookkeeping: when this corpus first stored the row",
    "updated_at": "local bookkeeping",
    # The quarantine block is deliberately absent from the adoptable set. It is a
    # JUDGEMENT carrying its own criteria version, not a measurement, so it belongs to
    # the qualification family (adopt-if-never-judged, both verdict directions) rather
    # than the fill-a-NULL family -- a different rule with a different safety argument.
    # Folding it in here would silently apply the weaker one. Awaiting a ruling.
    "quarantined": "a judgement, not a measurement -- see the note above",
    "quarantine_reason": "a judgement (see quarantined)",
    "quarantine_criteria_version": "a judgement (see quarantined)",
    "quarantined_at": "a judgement (see quarantined)",
    # THE OWN-TOP-KEYWORD PRECOMPUTE (rulings 23/38/39). Not adoptable, and the reason is
    # NOT the usual "a local NULL here is a real judgement": a local NULL genuinely does
    # mean "never computed". It is that the incoming values cannot be READ here.
    #   * top_keyword_id is an id in the INCOMING corpus's keyword space. temp.map_keywords
    #     could translate it, but this runs in the articles step, before that map exists --
    #     and adopting the raw id would point a local article at whatever local keyword
    #     happens to hold that number, which is a fabricated attribution, not a gap.
    #   * all three are derived from keyword_mentions, which the merge deliberately does
    #     NOT copy (2026-07-29 option (a)): the post-swap re-index produces the mentions
    #     from the article text. Adopting the summary of rows that do not exist locally
    #     would state a top keyword with no evidence behind it.
    # The re-index that produces the mentions writes all three in the same pass, so the
    # NULL is filled from LOCAL evidence rather than adopted from a foreign id space.
    "top_keyword_id": "an id in the incoming corpus's keyword space, and map_keywords does not exist yet in the articles step; the post-swap re-index recomputes it locally",
    "top_keyword_count": "derived from keyword_mentions, which the merge deliberately does not copy; the post-swap re-index recomputes it locally",
    "top_keyword_tied_n": "derived from keyword_mentions, which the merge deliberately does not copy; the post-swap re-index recomputes it locally",
    # THE KEYWORD PASS'S ATTEMPT RECORD (PRH-01). Not adoptable, and for the strongest
    # reason in this table: the local NULL is not merely a real value, it is the ONLY
    # correct one. The column says when THIS instance last ran the keyword pass, and the
    # backfill queue orders by it NULLS FIRST, so a duplicate whose local twin has never
    # been indexed here must keep sorting at the front. Filling it from the incoming copy
    # would state an examination this machine never performed and push the article behind
    # every never-attempted one -- the wedge the column was added to remove, re-created
    # by the fill-a-local-NULL rule. The re-index fills it from local evidence.
    "keyword_indexed_at": "records when THIS instance last indexed the article; a foreign stamp would claim an examination that never happened here and sort the article behind never-attempted ones",
}


def _adopt_article_metadata(con) -> dict:
    """Fill metadata a DUPLICATE article never had here from the incoming copy.

    Field question 2026-08-10: "in the case I imported a backup with redundant
    articles, yet they would have more metadata (due for example to AI enrichment, or
    better metadata extraction engine), the importing process would disregard those
    redundant articles and dismiss also the enhanced metadata."

    Half right, and the half that was right is the half nothing can rebuild. The
    per-article CHILD tables already ride ``temp.map_articles``, which joins on HASH and
    therefore maps duplicates too -- so AI summaries/translations (article_analyses),
    AI-derived metadata (ai_keyword), extracted dates and links all attach to the local
    twin already. What was dropped is the article's own COLUMNS, because a duplicate
    takes the ``WHERE NOT EXISTS`` path and nothing ever updated the local row.

    Two of those columns are not recoverable any other way. ``server_ip`` /
    ``ip_observed_at`` is a SOCKET-TIME observation: the connection is gone, no
    re-index rebuilds it, and a re-fetch reaches a different CDN edge or nothing at all.
    ``published_at`` is the "better extraction engine" case exactly -- the date
    extractor gained CJK, Jalali and relative-date recall over time, so an older corpus
    holds NULLs a newer instance has since filled.

    Windowed over ``inc.articles.id`` on the same terms as the article INSERT: at a ~90%
    duplicate rate this join covers most of the incoming corpus, so an unwindowed
    statement would hold the whole thing. Only rows that would actually change are
    written -- without that guard every duplicate would be rewritten (and journalled) to
    write back the values it already had.

    ROW 826: BOUNDED, AND THE JOIN ORDER IS FIXED. Each window used to run two statements over the hash join, a
    ``SELECT SUM(...)`` for the tally and an ``UPDATE ... FROM inc.articles``, and left the join order to the planner. On one
    field import of a backup that largely duplicated a store of about 1.65 M articles (33 GB) the two ran about 23 h EACH.
    The planner reads the working copy's ``sqlite_stat1``, which is the live file's and can be far older than the corpus (a
    merged file keeps it); when it says ``articles`` is small and the staged copy has no statistics, the plan turns into
    ``SCAN m`` + ``SEARCH i USING INDEX idx_article_hash`` -- the WHOLE local table per window, and ``hash`` sits after
    ``content`` in the record, so each scanned row walks its text's overflow chain. That is windows x local rows: quadratic.
    (Reproduced with EXPLAIN QUERY PLAN on SQLite 3.46 and SQLCipher's 3.54; that the field run took this plan is inferred,
    its statistics are not in the diagnostics.) Even on the good plan every pair was read twice.
    Now each window is ONE pass with the order fixed by ``CROSS JOIN`` (the incoming rowid range outer, the local twin found
    through ``idx_article_hash``, whatever the statistics say), which keeps only the rows that will change in a small temp
    table (window-bounded; ``temp_store`` is left as the merge set it, RAM on a keyed copy). The tally is read from that
    table and each row is updated by its rowid, a plan that cannot become a scan. Same rows, same values, same counts:
    ``tests/test_merge_article_metadata_row826.py`` compares it with the old two statements and pins the plan.
    """
    sets, opens, flags, values = [], [], [], []
    for g, (anchor, cols) in enumerate(_ADOPTABLE_ARTICLE_COLUMNS):
        extra = _ADOPTION_EXTRA_GUARD.get(anchor)
        local_open = f'm."{anchor}" IS NULL' + (f" AND {extra}" if extra else "")
        # Read ONCE, before the row is written: each local row has exactly one twin (``hash`` is unique on both sides), so
        # nothing else changes it between this read and its UPDATE, and the CASE below sees what the old UPDATE saw.
        opens.append(f"({local_open})")
        flags.append(f'({local_open} AND i."{anchor}" IS NOT NULL)')  # the group adopts: the tally, and the row's guard
        for c in cols:
            # The anchor decides the whole group, so a pair moves together or not at all. A country is read as step 1 converted
            # it (row 439); the guards below only test it for NULL, which the conversion never changes.
            values.append(_cc(con, "articles", c) if c == "country" else f'i."{c}"')
            sets.append(f'CASE WHEN w.o{g} THEN w.v{len(values) - 1} ELSE m."{c}" END')
    n_groups, n_values = len(_ADOPTABLE_ARTICLE_COLUMNS), len(values)
    set_cols = [f'"{c}"' for _, cols in _ADOPTABLE_ARTICLE_COLUMNS for c in cols]
    win_cols = (
        ["mid INTEGER PRIMARY KEY"] + [f"o{g}" for g in range(n_groups)] + [f"f{g}" for g in range(n_groups)]
        + [f"v{k}" for k in range(n_values)]  # no declared type: no affinity, so a value lands exactly as it was read
    )
    # OR IGNORE + ORDER BY i.id: a backup whose ``articles`` lacks the UNIQUE on ``hash`` (the staged-schema check does not
    # require it) can carry two incoming twins of one local article. In one window the LOWEST incoming id among the twins with
    # something to adopt wins and the others are ignored (the old UPDATE ... FROM took one of those, unspecified which, and
    # would otherwise fail here on the window table's key, failing the merge); a twin in a later window is weighed
    # against the row as the earlier window left it, as before. The tally is read from this table, so it counts what is adopted.
    fill_sql = (
        "INSERT OR IGNORE INTO temp.oo_adopt_window SELECT m.id, "  # nosec B608 # every fragment is built from _ADOPTABLE_ARTICLE_COLUMNS, a module constant; the only inputs are bound window bounds
        + ", ".join(opens + flags + values)
        # CROSS JOIN is the ORDER, not a product: SQLite never moves a table across it, so the incoming range stays the outer loop.
        + " FROM inc.articles i CROSS JOIN main.articles m ON m.hash = i.hash"
        " WHERE i.id > ? AND i.id <= ? AND (" + " OR ".join(flags) + ") ORDER BY i.id"
    )
    count_sql = "SELECT " + ", ".join(f"SUM(f{g})" for g in range(n_groups)) + " FROM temp.oo_adopt_window"  # nosec B608 # generated column names, no input
    update_sql = (
        "UPDATE main.articles AS m SET (" + ", ".join(set_cols) + ") = (SELECT "  # nosec B608 # column names come from _ADOPTABLE_ARTICLE_COLUMNS, a module constant; the only input is a bound rowid
        + ", ".join(sets) + " FROM temp.oo_adopt_window w WHERE w.mid = ?1) WHERE m.id = ?1"
    )

    # Two statements: a lone MIN or MAX is an index seek, the two in one statement scan the whole table (row 1209).
    lo_min = int(_q(con, "SELECT COALESCE(MIN(id), 1) - 1 FROM inc.articles")[0][0])
    hi_max = int(_q(con, "SELECT COALESCE(MAX(id), 0) FROM inc.articles")[0][0])
    step = _window_ids_for(con, "articles", lo_min, hi_max)

    by_group: dict[str, int] = {}
    rows = 0
    con.execute("DROP TABLE IF EXISTS temp.oo_adopt_window")
    con.execute("CREATE TEMP TABLE oo_adopt_window (" + ", ".join(win_cols) + ")")  # nosec B608 # generated column names, no input

    def _one(lo: int, hi: int) -> None:
        nonlocal rows
        con.execute("DELETE FROM temp.oo_adopt_window")
        con.execute(fill_sql, (lo, hi))
        for (anchor, _), n in zip(_ADOPTABLE_ARTICLE_COLUMNS, _q(con, count_sql)[0], strict=True):
            if n:
                by_group[anchor] = by_group.get(anchor, 0) + int(n)
        # Only the rowids pass through Python (a window's worth of integers at most); the values stay in SQLite.
        mids = [(r[0],) for r in _q(con, "SELECT mid FROM temp.oo_adopt_window ORDER BY mid")]
        if mids:
            cur = con.executemany(update_sql, mids)
            rows += max(0, cur.rowcount or 0)

    # A source that fits in ONE window runs the statement once and COMMITS NOTHING,
    # exactly as _insert_tracked does.
    #
    # THIS USED TO BE LOAD-BEARING AND NO LONGER IS -- recorded rather than deleted,
    # because the reason it stopped being load-bearing is the interesting part. When this
    # pass was written, a failed merge got its FTS insert trigger back only from SQLite's
    # transactional DDL rolling the DROP away, so any COMMIT in between made the DROP
    # durable and the rollback undid the restoring CREATE instead. Committing here would
    # have left the working copy unable to index, and the short-circuit was the fix.
    #
    # That hole is now closed at its root: the merge captures the trigger's DDL before the
    # transaction opens and re-creates it AFTER the rollback, in autocommit, so the trigger
    # survives whether or not anything committed. MEASURED after that landed: removing the
    # short-circuit fails NOTHING -- test_a_failed_merge_leaves_the_working_copy_able_to_index
    # no longer discriminates for it, because the post-rollback restore repairs what the
    # mutation breaks. A guard written here that watched for the COMMIT directly was tried
    # and DELETED earlier for a different reason (its trace never saw the merge's own
    # connection), so nothing pins this line today.
    #
    # It stays because it is still free and still correct -- a single-window pass has no
    # reason to COMMIT/BEGIN at all -- not because anything depends on it. Anyone deleting
    # it should know they are trading a small saving, not breaking a contract.
    # The temp table is dropped on the way out; after a failure it is left for the connection's close (or the next call's
    # DROP) rather than dropped in a ``finally`` whose own error could mask the merge's.
    # Row 1193 (its security read): the same keyset windows as _insert_tracked, so a forged sparse id range (1 and 2**62)
    # takes one window per step rows here too, never one empty window per step ids.
    walk = _key_walk(con, "articles", "id") or ""
    if hi_max - lo_min <= step or _keyset_hi(con, "articles", "id", lo_min, hi_max, step + 1, walk) is None:
        _one(lo_min, hi_max)
    else:
        lo = lo_min
        while lo < hi_max:
            hi = _keyset_hi(con, "articles", "id", lo, hi_max, step, walk)
            hi = hi_max if hi is None else hi  # never ``or``: a bound of 0 is a bound
            _one(lo, hi)
            con.execute("COMMIT")
            con.execute("BEGIN IMMEDIATE")
            lo = hi
    con.execute("DROP TABLE IF EXISTS temp.oo_adopt_window")
    return {"articles_enriched": rows, "by_column": by_group}


#: What the article conflict breakdown counts (field 2026-11-15: many "conflicting" articles between backups
#: made by the operator's own instances). ``Article.hash`` is SHA-256 of the body with its whitespace collapsed
#: (``generate_content_hash``), so two rows sharing a hash with different bytes can differ in three ways only,
#: and each points somewhere different:
#:   * ``whitespace_only``: the bodies are the same text laid out differently (an extractor version that joins
#:     lines another way). Harmless; the local copy is kept as always.
#:   * ``local_changed`` / ``incoming_changed`` / ``both_changed``: that side's body no longer hashes to the
#:     stored hash, so it was rewritten after it was stored (an in-place cleanup or re-extraction).
#: ``unclassified`` is a pair the breakdown could not place (it is still a conflict). The labels assume one hash
#: recipe across versions; a pair from a version that hashed differently would read as ``*_changed``.
ARTICLE_CONFLICT_KINDS = ("whitespace_only", "local_changed", "incoming_changed", "both_changed", "unclassified")


def _tally_article_overlap(con, samples: list) -> tuple[int, int, dict]:
    """``(duplicates, conflicts, breakdown)`` for the incoming articles whose hash this corpus already holds.

    ONE pass over the hash join, as before (import-speed fix 2026-07-30: each pass drags every matched pair's
    full text through the SQLCipher codec). The equality test stays in SQL, so a duplicate pair hands Python
    one small integer; only a conflicting pair's two bodies come back, to be classified. The sample of
    conflicting hashes is taken in the same pass: it used to be a second join with ``LIMIT``, which on a backup
    with fewer conflicts than the limit read every matched pair's text a second time to find out."""
    from src.utils.url_utils import generate_content_hash

    kinds = dict.fromkeys(ARTICLE_CONFLICT_KINDS, 0)
    dup = conflict = 0
    # The comparison is made ONCE per pair (``LIMIT -1 OFFSET 0`` keeps SQLite from flattening the subquery, which would
    # copy the CASE into every output column -- checked with EXPLAIN), and a conflicting pair's values come back as BYTES: a body
    # stored as a BLOB, or text that is not valid UTF-8, must be counted, never abort the merge on a decode.
    cur = con.execute(
        "SELECT same,"
        "       CASE WHEN same = 0 THEN CAST(ahash AS BLOB) END, CASE WHEN same = 0 THEN CAST(title AS BLOB) END,"
        "       CASE WHEN same = 0 THEN CAST(local AS BLOB) END, CASE WHEN same = 0 THEN CAST(incoming AS BLOB) END"
        " FROM (SELECT CASE WHEN m.content = i.content THEN 1 WHEN m.content <> i.content THEN 0 END AS same,"
        "              i.hash AS ahash, i.title AS title, m.content AS local, i.content AS incoming"
        "       FROM inc.articles i JOIN articles m ON m.hash = i.hash LIMIT -1 OFFSET 0)"
    )

    def _text(v) -> str:
        return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else ("" if v is None else str(v))

    try:
        for same, ahash, title, local, incoming in cur:
            if same == 1:
                dup += 1
                continue
            if same is None:
                continue  # a NULL body (``content`` is NOT NULL in the schema): neither, as before
            conflict += 1
            try:
                h = _text(ahash)
                if len(samples) < _SAMPLE_LIMIT:
                    samples.append({"hash": h, "incoming_title": None if title is None else _text(title), "kept": "local"})
                loc, inc = _text(local), _text(incoming)
                if " ".join(loc.split()) == " ".join(inc.split()):
                    kinds["whitespace_only"] += 1
                    continue
                loc_ok = generate_content_hash(loc) == h
                inc_ok = generate_content_hash(inc) == h
                if loc_ok and inc_ok:
                    kinds["unclassified"] += 1  # both hash right yet differ beyond whitespace: cannot happen short of a collision
                elif not (loc_ok or inc_ok):
                    kinds["both_changed"] += 1
                else:
                    kinds["local_changed" if not loc_ok else "incoming_changed"] += 1
            except Exception:  # noqa: BLE001 - a diagnostic never aborts a merge; the conflict is still counted
                kinds["unclassified"] += 1
    finally:
        cur.close()
    return dup, conflict, kinds


def _plan_library_part(con, batch_id, results) -> None:
    from src.backup.part_import import plan_library_part

    plan_library_part(con, batch_id, results)


def _merge_articles(con, batch_id, results) -> None:
    r = DomainResult()
    _ensure_carry_tables(con)  # an empty plan when the plan step did not run: carry nothing
    from src.backup.part_import import ensure_plan_table

    ensure_plan_table(con)  # an empty plan when the part step did not run: every article lands here
    # Bit-level duplicate test: same hash AND same content bytes = duplicate; same hash,
    # different bytes = a collision or normalisation drift, i.e. a conflict (local kept,
    # surfaced with both ids).
    #
    # ONE PASS for both tallies (import-speed fix 2026-07-30). These were two separate
    # COUNT queries over the SAME hash join, and the predicate is the article CONTENT --
    # so on an encrypted corpus each one dragged every hash-matching pair's full article
    # text through the SQLCipher codec, and the pair was read TWICE. Duplicate rates on
    # re-imported backups are high by nature (that is what makes the restore additive),
    # so this is most of the incoming corpus, twice. Conditional aggregation reads each
    # pair once and is arithmetically identical, NULL content included: a NULL comparison
    # is neither TRUE nor FALSE, so it counted in neither COUNT before and takes the ELSE
    # in both CASEs now.
    r.duplicate, r.conflict, kinds = _tally_article_overlap(con, r.conflicts)
    results["_article_conflicts"] = kinds
    r.new = _insert_tracked(
        con, batch_id, "articles",
        "INSERT INTO main.articles (url, canonical_url, source_id, title, content,"  # nosec B608 # every fragment is a literal; _WINDOW_MARK is a module constant replaced by a bound-parameter clause, never input
        " compressed_content, published_at, language, hash, created_at, updated_at, region,"
        " country, author, word_count, reading_time, sentiment_score, sentiment_label,"
        # 2026-08-03 (the AST column diff): three groups added to the model AFTER this
        # INSERT was written, and therefore dropped by every merge since. Each arrived
        # as a plausible NULL, which is why no restore report ever showed it.
        #   * detected_language -- the ENTIRE deduced-language channel. It is a distinct,
        #     labelled class beside the source-asserted `language` (never overwriting it),
        #     so dropping it resets every merged article to "never detected" and the
        #     langdetect ride-along re-runs at model cost over work already done.
        #   * server_ip / ip_observed_at / server_ip_reason -- a SOCKET-TIME observation.
        #     The connection is gone: no re-index can rebuild it and no re-fetch can
        #     recover it (a later fetch observes a later CDN edge). Unrecoverable is the
        #     reason this one is not merely untidy.
        #   * content_multihash / canon_version -- the K1/K2 identity seams.
        " detected_language, server_ip, ip_observed_at, server_ip_reason,"
        " content_multihash, canon_version,"
        # S3.2 (2026-07-23 field-feedback workflow): the quarantine stamp is a
        # DEDUCED extraction-validity fact about this exact article -- it rides
        # additive-restore exactly like sentiment_score/sentiment_label above (a
        # quarantined article stays quarantined after a restore; never silently
        # un-quarantined by import, never dropped).
        " quarantined, quarantine_reason, quarantine_criteria_version, quarantined_at,"
        # S4 (2026-09-07): the VERSION ANCHOR -- which upstream revision an article's
        # stored TEXT came from. Unrecoverable like server_ip: the text is amendable,
        # so a re-fetch reads a LATER revision and can never rebuild which one this
        # body is, and the recorded 2026-08-03 lesson is exactly that a dropped column
        # arrives as a plausible NULL nothing reports.
        # Q1151: the AUTO-ATTACH record. A fresh-install restore inserts the article at
        # its backed-up source -- which, for an auto-attached newsletter, is the
        # publisher the ladder chose. Dropping the record would leave the article MOVED
        # with nothing saying the app moved it, so the undo could never put it back:
        # the placement survives the restore and its reversibility does not. That is the
        # 2026-08-03 lesson exactly -- a dropped column arrives as a plausible NULL that
        # nothing reports.
        " source_revision, newsletter_list_id, newsletter_attached_via,"
        # Row 457 (R847): the feed entry's own date, for an article whose page gave none. The feed entry is gone after
        # the fetch, so a merge that dropped it would lose it for good (the 2026-08-03 lesson).
        " feed_entry_published_at,"
        # R24: the article's own top keyword, for an article whose derived rows are
        # being CARRIED -- computed by `_plan_derived_carry` from the incoming mentions
        # over LOCAL keyword ids, exactly as index_article would. NULL for every other
        # article, which is what they have always arrived with: the post-swap re-index
        # computes theirs. Here rather than in an UPDATE afterwards, so a carried
        # article row is written once and not twice (the D45 cliff).
        " top_keyword_id, top_keyword_count, top_keyword_tied_n,"
        # Queue item 61: where the page was fetched from, after its redirects. A socket-time fact like server_ip: no re-index
        # rebuilds it and a re-fetch may end elsewhere, so a merge that dropped it would lose it for good.
        " fetched_host)"
        " SELECT i.url, i.canonical_url, ms.new, i.title, i.content,"
        " i.compressed_content, i.published_at, i.language, i.hash, i.created_at,"
        f" i.updated_at, i.region, {_cc(con, 'articles', 'country')}, i.author, i.word_count, i.reading_time,"
        " i.sentiment_score, i.sentiment_label,"
        " i.detected_language, i.server_ip, i.ip_observed_at, i.server_ip_reason,"
        " i.content_multihash, i.canon_version,"
        " i.quarantined, i.quarantine_reason, i.quarantine_criteria_version, i.quarantined_at,"
        " i.source_revision, i.newsletter_list_id, i.newsletter_attached_via,"
        " i.feed_entry_published_at,"
        " cp.top_keyword_id, cp.top_keyword_count, cp.top_keyword_tied_n,"
        " i.fetched_host"
        " FROM inc.articles i JOIN temp.map_sources ms ON ms.old = i.source_id"
        " LEFT JOIN temp.carry_plan cp ON cp.old = i.id"
        " WHERE NOT EXISTS (SELECT 1 FROM articles m WHERE m.hash = i.hash)"
        # Row 1084 (R1051): an article bound for a new library part is written there after the swap, never here.
        " AND NOT EXISTS (SELECT 1 FROM temp.part_bound pb WHERE pb.old = i.id)"
        # ... and one a part already holds is a duplicate, written nowhere.
        " AND NOT EXISTS (SELECT 1 FROM temp.part_skip ps WHERE ps.old = i.id)"
        + _WINDOW_MARK,
        src="articles",
    )
    # No article this merge INSERTED may start life with a stamp. A stamp outlives its
    # article only if the article was deleted with foreign keys OFF (this connection runs
    # that way; the app's own engine never does), and SQLite hands the highest rowid out
    # again after it is deleted -- so a leftover stamp could certify a NEW article's
    # absent rows, and the post-swap re-index skips a certified article. Cheap insurance:
    # two narrow tables, normally nothing to delete. The carry writes its own stamps after.
    # (The places-and-entities stamp is the same hazard in a second table, R415: a leftover www stamp at a reissued rowid would let the
    # re-index skip a NEW article's places and entities.)
    # (Row 1085: and a leftover sample mark, which would read a NEW article as "checked by sample", or refuse the mark the carry writes.)
    for stamps_table in ("article_index_stamps", "article_www_stamps", "article_sample_checks"):
        if _local_has_table(con, stamps_table):  # else an unqualified name reaches the backup's
            con.execute(
                f"DELETE FROM main.{stamps_table} WHERE article_id IN ("  # noqa: S608  # nosec B608 # two module-local literal table names
                " SELECT row_id FROM merged_rows WHERE batch_id = ? AND table_name = 'articles')",
                (batch_id,),
            )
    # R830 (row 408 PR 3): every article this merge ADDS is queued for the junk screening, in the working copy, so the corpus that goes
    # live already says which of its articles are unscreened; the aggregates leave them out until a background worker has judged them.
    # One that arrives already quarantined is judged. A store without the table (never migrated) queues nothing, and the restore then
    # screens in its own window as before.
    if _local_has_table(con, "screening_pending"):
        con.execute(
            "INSERT OR IGNORE INTO main.screening_pending (article_id, queued_at)"
            " SELECT row_id, ? FROM merged_rows WHERE batch_id = ? AND table_name = 'articles'"
            " AND row_id NOT IN (SELECT id FROM main.articles WHERE quarantined IS 1)",
            (datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds"), batch_id),
        )
    r.samples = _new_row_samples(
        con, batch_id, "articles", "COALESCE(NULLIF(m.title, ''), '(untitled)')"
    )
    _build_map(
        con, "map_articles",
        "SELECT i.id, m.id FROM inc.articles i JOIN articles m ON m.hash = i.hash",
    )
    # A duplicate article keeps its local row -- but a column this machine never filled
    # is not a local value to defend, it is an absence. See _adopt_article_metadata.
    results["_article_metadata"] = _adopt_article_metadata(con)
    results["articles"] = r


def _keyword_match_sql(con: sqlite3.Connection) -> str:
    """``FROM ... WHERE`` naming the library's keywords ``m`` with the identity (normalized_term, COALESCE(language,'en')) of the
    incoming row ``i``, answered from two indexes and never from the table.

    ``idx_keyword_normalized_term`` holds the term and the row id, not the language, so ``m.language`` cost one read of the
    table at a random place for every incoming word the library already has. ``idx_keyword_language`` holds (language, row
    id), is about a tenth of the table's size, and answers "has row N this language" by itself. A NULL language counts as 'en'
    on both sides, so 'en' asks for both. The ``typeof`` guard keeps a number apart from the same digits as text, as the plain
    comparison does. A library without that index, or with one that cannot answer both questions, reads the table, as before."""
    lang = "COALESCE(i.language,'en')"
    one = "EXISTS (SELECT 1 FROM main.keywords l INDEXED BY idx_keyword_language WHERE l.language {is_it} AND l.id = m.id)"
    term = "FROM main.keywords m WHERE m.normalized_term = i.normalized_term AND "
    match = term + (
        f"typeof(i.language) IN ('text','null','blob') AND ({one.format(is_it=f'= {lang}')}"
        f" OR ({lang} = 'en' AND {one.format(is_it='IS NULL')}))"
    )
    try:
        plan = " ".join(str(r[3]) for r in _q(con, f"EXPLAIN QUERY PLAN SELECT (SELECT 1 {match}) FROM inc.keywords i"))  # noqa: S608  # nosec B608 # this function's own text, never input
    except Exception:  # noqa: BLE001 - no such index, or not one that can answer this (the driver's class varies): read the table
        plan = ""
    if plan.count("COVERING INDEX idx_keyword_language (language=? AND rowid=?)") == 2:
        return match
    return f"{term}COALESCE(m.language,'en') = {lang}"


def _merge_keywords(con, batch_id, results) -> None:
    r = DomainResult()
    # Every row landing in exactly one window, and a row read back by its id being the row that was looked up, rest on ``id``
    # being the table's own row id, as the app always makes it. A forged table can keep its ids in a separate index instead,
    # and that index can name one row twice and another never: one word would be filed for another. Refused before the step writes.
    if _key_walk(con, "keywords", "id") != "NOT INDEXED":
        from src.backup.staged_key import _DEFINITION_UNKNOWN_KIND

        raise MergeError(_DEFINITION_UNKNOWN_KIND)
    # THE DUPLICATE COUNT IS READ OFF map_keywords BELOW, not from a pass of its own. It used to
    # be a separate `SELECT COUNT(*) FROM inc.keywords i WHERE EXISTS (... same key)`: one more probe
    # of the target per incoming keyword, for a number and nothing else. On two field imports
    # (2026-11-07, Qubes VMs of ~3 GB, swap full) that one statement ran 7,588 s and 11,555 s,
    # a third of the step. map_keywords already probes the same key for every incoming row and
    # keeps the LOWEST matching target id; every keyword this merge inserts gets an id above
    # the target's largest id before the insert (an INTEGER PRIMARY KEY, no id supplied), so
    # "matched a row that was already there" is exactly "maps to an id at or below that
    # bound". Same rows, same key, same answer; pinned by tests/test_merge_keyword_dup_count.py.
    pre_max = int(_count(con, "SELECT COALESCE(MAX(id), 0) FROM main.keywords"))
    # `keywords` carries NO unique constraint on (normalized_term, language) --
    # deliberately, so near-duplicate rows are reconciled later at the family/ring
    # layer, never at the schema layer. So an incoming corpus can genuinely hold TWO
    # rows for the same term+language (a historical gap, e.g. a race predating the
    # single-writer gate). The plain `NOT EXISTS` guard above only dedupes against
    # the TARGET; it does nothing to collapse duplicates WITHIN the incoming batch
    # itself, so both would insert as two SEPARATE new target rows -- defeating the
    # whole point of this function's natural-key matching and (worse) perpetuating
    # the same collapsible-duplicate shape into the target on every restore (field
    # bug 2026-07-16, the keyword_mentions crash this fixes downstream in
    # _merge_keyword_mentions/_merge_article_keyword_links). The `rep` join keeps
    # only ONE representative incoming row per (normalized_term, language) group --
    # deterministically the lowest incoming id, the SAME tie-break map_keywords
    # below already uses for the target side.
    #
    # Materialised ONCE rather than inlined, because this step is windowed: an
    # inline GROUP BY over the whole source re-runs per window (see
    # _materialise_rep for the measurement). `keywords` is the largest table the
    # merge still copies -- ~6.9M rows on the field corpus -- so this is the step
    # where that mattered most.
    #
    # NOT INDEXED: left to itself SQLite walks idx_keyword_normalized_term and fetches every row by
    # rowid in term order (it needs `language`, which that index does not hold), so the table is
    # read at random. Reading it straight through and sorting gives the same groups and the same
    # MIN(id). MEASURED on 7M keyword rows with the page cache dropped, memory held below the
    # file's size and reads throttled to 150 MB/s and 1,500 IOPS (the field ratio): 104.9 s by the
    # index, 20.0 s straight through, the same 6,592,573 ids; 10.8 s against 8.9 s fully cached.
    # (The field run, 2026-11-15: 91 s.) The scratch path below already reads the table in order.
    _materialise_rep(
        con, "rep_keywords",
        "SELECT MIN(id) FROM inc.keywords NOT INDEXED GROUP BY normalized_term, COALESCE(language,'en')",
    )
    # EACH WINDOW IS LOOKED UP, FILED AND MAPPED IN TERM ORDER, UNDER THE IDS IT WOULD HAVE HAD IN ID ORDER.
    #
    # Two of the target's indexes are ordered by the word itself, and a backup's keywords arrive in no order at all: in id
    # order every one of them is looked up, then filed, at a random leaf of both. That is nothing on an SSD and everything on
    # a hard disk. FIELD (2026-12-27, a 1.8M-article restore onto an external drive): this step's one insert ran 41 h with the
    # processor at 9 % of one core, then the map's one statement several hours more, the same random walk again. Sorted, a
    # window passes over the indexes in order. The sorts hold the word, its language and its id; the rows are read back
    # by id, a window's worth of neighbouring pages. ``LIMIT -1`` is what puts the sort BEFORE the lookups: without it SQLite
    # may fold the subquery into the outer statement (tests/test_merge_keywords_sorted_filing.py reads the plans).
    #
    # THE LIBRARY IS THE ONE THE UNSORTED INSERT GAVE, IDS INCLUDED. That insert supplied no id, so the new words were numbered
    # MAX(id) + 1, 2, ... in the backup's order, and that order is read elsewhere: among a carried article's equally frequent
    # words the lowest id is its top word, and the indexer takes a word's lowest row that accepts a language. So the numbers
    # are given out first, in the backup's order (``temp.kw_new``), and the rows filed under them in term order.
    #
    # The map may be read window by window because no later window adds a second row for a key an earlier one holds, and an
    # incoming double's kept row (its group's lowest id) is in its own window or an earlier one.
    match = _keyword_match_sql(con)
    in_term_order = (
        "(SELECT id, normalized_term, language FROM inc.keywords NOT INDEXED WHERE id > ? AND id <= ?"
        " ORDER BY normalized_term LIMIT -1) i"
    )
    for table, columns in (
        ("map_keywords", "old INTEGER PRIMARY KEY, new INTEGER NOT NULL"),
        ("kw_found", "old INTEGER PRIMARY KEY"),
        ("kw_new", "old INTEGER PRIMARY KEY, new INTEGER NOT NULL"),
    ):
        con.execute(f'DROP TABLE IF EXISTS temp."{table}"')
        con.execute(f'CREATE TEMP TABLE "{table}" ({columns})')

    def _number_new_words(lo: int, hi: int) -> None:
        con.execute("DELETE FROM temp.kw_found")
        con.execute("DELETE FROM temp.kw_new")
        con.execute(
            f"INSERT INTO temp.kw_found (old) SELECT i.id FROM {in_term_order}"  # noqa: S608  # nosec B608 # this module's own text, never input
            f" CROSS JOIN {_rep_schema(con)}.rep_keywords rep ON rep.rep_id = i.id WHERE NOT EXISTS (SELECT 1 {match})",
            (lo, hi),
        )
        con.execute(
            "INSERT INTO temp.kw_new (old, new) SELECT old,"
            " (SELECT COALESCE(MAX(id), 0) FROM main.keywords) + ROW_NUMBER() OVER (ORDER BY old) FROM temp.kw_found"
        )

    def _map_window(lo: int, hi: int) -> None:
        con.execute(
            'INSERT INTO temp."map_keywords" (old, new)'  # noqa: S608  # nosec B608 # as above
            f" SELECT i.id, (SELECT MIN(m.id) {match}) FROM {in_term_order}",
            (lo, hi),
        )

    r.new = _insert_tracked(
        con, batch_id, "keywords",
        "INSERT INTO main.keywords (id, term, normalized_term, language, frequency, category_id,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " is_ngram, ngram_size, is_entity, entity_type, relevance_score, extractor,"
        " created_at, updated_at)"
        " SELECT s.new, i.term, i.normalized_term, i.language, i.frequency, mc.new,"
        " i.is_ngram, i.ngram_size, i.is_entity, i.entity_type, i.relevance_score,"
        " i.extractor, i.created_at, i.updated_at"
        " FROM (SELECT n.old, n.new FROM temp.kw_new n CROSS JOIN inc.keywords i ON i.id = n.old WHERE true"
        + _WINDOW_MARK
        + " ORDER BY i.normalized_term LIMIT -1) s"
        " CROSS JOIN inc.keywords i ON i.id = s.old"
        " LEFT JOIN temp.map_kwcat mc ON mc.old = i.category_id",
        src="keywords",
        before_window=_number_new_words,
        after_window=_map_window,
    )
    for table in ("kw_found", "kw_new"):
        con.execute(f'DROP TABLE temp."{table}"')
    r.duplicate = _count(con, 'SELECT COUNT(*) FROM temp."map_keywords" WHERE new <= ?', (pre_max,))
    results["keywords"] = r


def _merge_article_keyword_links(con, batch_id, results) -> None:
    r = DomainResult()
    for table, cols in (
        ("article_keyword_association", "frequency, position, relevance_score, created_at"),
        ("article_keywords", "frequency, first_position, last_position, relevance_score, created_at"),
    ):
        icols = ", ".join("i." + c.strip() for c in cols.split(","))
        # INSERT OR IGNORE (field bug 2026-07-16, same class as the article_mentioned_dates
        # fix below): `keywords` has NO unique constraint on (normalized_term, language) --
        # deliberately, so near-duplicate keyword rows can be reconciled later at the
        # family/ring layer instead of the schema layer. So `map_keywords` (built by
        # `_merge_keywords`, matched on normalized_term+language) can be a COLLAPSING map:
        # two DISTINCT incoming keyword ids landing on the SAME local keyword id. If both
        # of those incoming ids have a link row for the same article, both candidate rows
        # here target the identical (article_id, keyword_id) pair -- the plain NOT EXISTS
        # guard only checks the pre-statement state of the target table, so it does not
        # stop a second candidate colliding with the first candidate's OWN insert within
        # this same statement, and the real PRIMARY KEY on (article_id, keyword_id) aborts
        # the whole merge. OR IGNORE keeps one, silently drops the other (an arbitrary but
        # harmless tie-break -- the two incoming rows describe the same article+concept).
        # Windowed on `article_id`, not `id`: both tables have a COMPOSITE primary
        # key and no surrogate. Safe to window (see _WINDOWED_STEPS) precisely
        # because of the OR IGNORE above -- the target's real PRIMARY KEY is what
        # collapses a second candidate for the same pair, so the whole-corpus and
        # windowed shapes cannot disagree.
        r.new += _insert_tracked(
            con, batch_id, table,
            f"INSERT OR IGNORE INTO main.{table} (article_id, keyword_id, {cols})"  # noqa: S608  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
            f" SELECT ma.new, mk.new, {icols} FROM inc.{table} i"
            " JOIN temp.map_articles ma ON ma.old = i.article_id"
            " JOIN temp.map_keywords mk ON mk.old = i.keyword_id"
            f" WHERE NOT EXISTS (SELECT 1 FROM {table} t"
            "  WHERE t.article_id = ma.new AND t.keyword_id = mk.new)"
            + _WINDOW_MARK,
            src=table,
            src_key="article_id",
        )
    r.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.article_keyword_association i"
        " JOIN temp.map_articles ma ON ma.old = i.article_id"
        " JOIN temp.map_keywords mk ON mk.old = i.keyword_id"
        " WHERE EXISTS (SELECT 1 FROM article_keyword_association t"
        "  WHERE t.article_id = ma.new AND t.keyword_id = mk.new)",
    )
    results["article_keyword_links"] = r


# --------------------------------------------------------------------------- #
#  R24: carrying a same-engine article's derived rows instead of re-extracting
# --------------------------------------------------------------------------- #
# The 2026-07-29 option-(a) ruling stopped the merge copying derived rows, because an
# incoming row may come from an older engine and so disagree with what this corpus would
# compute. R24 (2026-09-22) keeps that for a FOREIGN engine and lets an IDENTICAL one skip
# the re-extraction it does not need. "Identical" here is not a version string: it is the
# per-article stamp `index_article` writes (src/analytics/engine_identity.py), matched on
# BOTH halves --
#
#   * the ENGINE: code, data files, optional dictionaries and switches, hashed; and
#   * the INPUTS: text, title, languages, date, country and the source's self-name forms,
#     recomputed HERE from the incoming row and the LOCAL source it maps to.
#
# Three further guards cover what the stamp cannot see, each a way a local re-index would
# write something different even from identical engine and inputs:
#
#   * a keyword the local store would resolve differently. index_article resolves a term
#     by `normalized_term` alone, to the lowest id; the carry does the same, and refuses an
#     article whose term has no local row at all;
#   * an ENTITY UPGRADE. index_article upgrades a local term-keyword to an entity when the
#     article uses it as one. The carry writes mention rows only, so an article whose
#     incoming keyword is an entity where the local one is not is left to the re-index;
#   * a COLLISION: two incoming mentions that resolve to one local keyword would collide on
#     the unique (keyword_id, article_id) index a real pass never violates.
#
# EVERY REFUSAL IS A RE-EXTRACTION, NEVER A LOSS. A refused article is merged exactly as
# before and stays in the re-index backlog; the carry only ever removes work that would
# have reproduced the rows it writes. `OO_CARRY_DERIVED=0` turns the carry off entirely.
#
# What it cannot promise, stated rather than hidden: date extraction reads today's date
# (a year bound), so a re-index run later can admit a candidate date the exporter
# rejected as too far ahead. Dates are merged additively either way, and the carry keeps
# the exporter's.

#: Incoming articles verified per round trip. Each is read in full (the text must be
#: hashed), so this bounds memory, not correctness.
_CARRY_PLAN_CHUNK = 500

#: Carried articles written per window. ~92 mention rows each, so a window is ~180k
#: mention rows -- committed between windows, like every other windowed step.
_CARRY_WRITE_WINDOW = 2000


def _carry_enabled() -> bool:
    return os.getenv("OO_CARRY_DERIVED", "1") != "0"


#: Distinct terms per local lookup when resolving the carried keywords (SQLite's default
#: variable limit is far above it; the chunk only bounds one statement's size).
_CARRY_TERM_CHUNK = 500


def _language_resolution_moves(language: str | None, detected: str | None, text: str) -> bool:
    """Would ``store._resolve_known_language`` change this incoming article's language?

    The carry files mentions from the stored columns. index_article first clears a tag the
    text's own script refutes (R699) and detects a language for an article that has none;
    either moves the mentions to other keyword rows (R698) and rewrites the article's
    columns, which the carry does not do. Pure and offline, the same two calls the indexer
    makes, so a forged or stale backup cannot carry past them."""
    from src.analytics.langdetect import detect_language
    from src.analytics.script_check import script_refutes

    asserted = (language or "").strip()
    if asserted:
        return script_refutes(asserted, text)
    if (detected or "").strip():
        return False
    return detect_language(text) is not None


def _fill_carry_keywords(con: sqlite3.Connection) -> None:
    """``temp.carry_kw``: each (incoming keyword, article language) the carried mentions
    name, resolved to the local keyword row index_article would file the mention under.

    The rule is ``store.keyword_language_takes`` itself, applied in Python over the local
    rows of each term in id order, rather than a SQL copy of it: SQLite's ``trim`` and
    ``lower`` are ASCII-only, and a value like ``-en`` (a language that normalises to
    nothing) reads differently in each, so a SQL rendition could file a carried mention on
    a row a re-index would not choose. A pair with no eligible row gets NULL, which the
    ``keyword_unmapped`` guard refuses, exactly as a re-index would create a new row."""
    from src.analytics.store import keyword_language_takes

    # Staged in a temp table and resolved a page of terms at a time: a field backup names
    # millions of keywords, and holding every pair in Python at once is what this avoids.
    con.execute("DROP TABLE IF EXISTS temp.carry_kw_pairs")
    con.execute(
        "CREATE TEMP TABLE carry_kw_pairs (old INTEGER NOT NULL, lang TEXT NOT NULL,"
        " term TEXT, inc_entity INTEGER NOT NULL)"
    )
    con.execute(
        "INSERT INTO temp.carry_kw_pairs (old, lang, term, inc_entity)"
        " SELECT p.kid, p.lang, ik.normalized_term, COALESCE(ik.is_entity, 0)"
        " FROM (SELECT DISTINCT im.keyword_id AS kid, cp.key_lang AS lang"
        "  FROM temp.carry_plan cp"
        "  CROSS JOIN inc.keyword_mentions im ON im.article_id = cp.old WHERE cp.kw = 1) p"
        " JOIN inc.keywords ik ON ik.id = p.kid"
    )
    con.execute("CREATE INDEX temp.carry_kw_pairs_term ON carry_kw_pairs (term)")
    # NULL terms first (they resolve to nothing), then every term in order, a page at a time.
    con.executemany(
        "INSERT INTO temp.carry_kw (old, lang, new, inc_entity) VALUES (?, ?, NULL, ?)",
        _q(con, "SELECT old, lang, inc_entity FROM temp.carry_kw_pairs WHERE term IS NULL"),
    )
    after: str | None = None  # None = from the first term, so an empty-string term is not skipped
    while True:
        chunk = [r[0] for r in _q(
            con,
            "SELECT DISTINCT term FROM temp.carry_kw_pairs WHERE term IS NOT NULL"
            " AND (? IS NULL OR term > ?) ORDER BY term LIMIT ?",
            (after, after, _CARRY_TERM_CHUNK),
        )]
        if not chunk:
            break
        after = chunk[-1]
        marks = ",".join("?" * len(chunk))
        local: dict[str, list[tuple[int, str | None]]] = {}
        for term, kid, lang in _q(
            con,
            f"SELECT normalized_term, id, language FROM keywords WHERE normalized_term IN ({marks})"  # noqa: S608  # nosec B608 # only placeholders are interpolated
            " ORDER BY id",
            tuple(chunk),
        ):
            local.setdefault(term, []).append((int(kid), lang))
        rows = []
        for old, lang, term, entity in _q(
            con,
            f"SELECT old, lang, term, inc_entity FROM temp.carry_kw_pairs WHERE term IN ({marks})",  # noqa: S608  # nosec B608 # only placeholders are interpolated
            tuple(chunk),
        ):
            new = next(
                (kid for kid, row_lang in local.get(term, ()) if keyword_language_takes(row_lang, lang)),
                None,
            )
            rows.append((int(old), lang, new, int(entity)))
        con.executemany(
            "INSERT INTO temp.carry_kw (old, lang, new, inc_entity) VALUES (?, ?, ?, ?)", rows
        )
    con.execute("DROP TABLE IF EXISTS temp.carry_kw_pairs")


def _ensure_carry_tables(con: sqlite3.Connection) -> None:
    """The plan's temp tables, created empty if the plan step did not run -- so a caller
    that runs `_merge_articles` alone joins an empty plan and carries nothing."""
    # ``kw`` and ``www`` say WHICH stamp verified for the article (R415): the keyword stamp certifies the mentions, the www stamp the
    # places and entities, and an article may hold either without the other. ``inputs`` is the keyword stamp's digest and ``www_inputs``
    # the www stamp's; each is NULL for the part that did not verify.
    con.execute(
        "CREATE TEMP TABLE IF NOT EXISTS carry_plan ("
        " old INTEGER PRIMARY KEY, source_id INTEGER, inputs TEXT,"
        " observed_on TEXT, country TEXT, language TEXT,"
        " top_keyword_id INTEGER, top_keyword_count INTEGER, top_keyword_tied_n INTEGER,"
        " kw INTEGER NOT NULL DEFAULT 0, www INTEGER NOT NULL DEFAULT 0, www_inputs TEXT,"
        " key_lang TEXT NOT NULL DEFAULT '',"
        # Row 1085: the other engine whose stamp a passing SAMPLE let this half carry (NULL: carried the ordinary way), and the group.
        " kw_seen TEXT, www_seen TEXT, sample_lang TEXT,"
        # The mentions' city, from the local source's metadata (``country`` above is that source's too).
        " city TEXT)"
    )
    # Row 1085: the sample groups that passed, per half, with the counts each article's mark records.
    con.execute(
        "CREATE TEMP TABLE IF NOT EXISTS sample_groups (half TEXT NOT NULL, engine TEXT NOT NULL, lang TEXT NOT NULL,"
        " sampled INTEGER NOT NULL, articles INTEGER NOT NULL, PRIMARY KEY (half, engine, lang))"
    )
    con.execute(
        "CREATE TEMP TABLE IF NOT EXISTS carry_kw ("
        " old INTEGER NOT NULL, lang TEXT NOT NULL, new INTEGER, inc_entity INTEGER,"
        " PRIMARY KEY (old, lang))"
    )


#: How many words one INSERT of :func:`_fill_carry_hidden` binds (well under SQLite's variable limit).
_HIDDEN_CHUNK = 500


def _fill_carry_hidden(con: sqlite3.Connection) -> None:
    """``temp.carry_hidden``: the LOCAL ids of the keywords whose normalized term is on the shipped
    stoplist (``src.analytics.extract.global_stopwords``), the set
    ``stoplist_recompute.hidden_keyword_ids`` reads through the ORM, read here on the merge's own
    connection. Runs after the ``keywords`` step, so a word the backup brought is already here."""
    from src.analytics.extract import global_stopwords

    con.execute("DROP TABLE IF EXISTS temp.carry_hidden")
    con.execute("CREATE TEMP TABLE carry_hidden (new INTEGER PRIMARY KEY)")
    words = sorted(global_stopwords())
    for i in range(0, len(words), _HIDDEN_CHUNK):
        batch = words[i : i + _HIDDEN_CHUNK]
        marks = ",".join("?" * len(batch))
        con.execute(
            "INSERT OR IGNORE INTO temp.carry_hidden (new)"
            f" SELECT id FROM main.keywords WHERE normalized_term IN ({marks})",  # noqa: S608  # nosec B608 # only ? marks are interpolated
            batch,
        )


def _inc_has_table(con: sqlite3.Connection, name: str) -> bool:
    return bool(
        con.execute(
            "SELECT 1 FROM inc.sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
    )


#: What a merge copies of an incoming attempt's ``failing_criteria`` (row 450): the value only when it is made of
#: lower-case letters, underscores and commas and fits the column, else NULL ("not recorded"). SQLite's GLOB and a
#: TEXT ``length()`` both stop at the first NUL, so the size and the NUL are measured on the BYTES, and a value that
#: is not TEXT at all (a BLOB keeps its type in a TEXT column) is refused before either.
_FAILING_CRITERIA_COPY = (
    "CASE WHEN i.failing_criteria IS NULL OR typeof(i.failing_criteria) <> 'text'"
    " OR length(CAST(i.failing_criteria AS BLOB)) > 400"
    " OR instr(CAST(i.failing_criteria AS BLOB), x'00') > 0"
    " OR i.failing_criteria GLOB '*[^a-z_,]*' THEN NULL ELSE i.failing_criteria END"
)


def _has_column(con: sqlite3.Connection, schema: str, table: str, column: str) -> bool:
    """Does ``schema.table`` (``inc`` or ``main``) have ``column``? ``schema`` and ``table`` are always module literals, never input."""
    return any(r[1] == column for r in con.execute(f'PRAGMA {schema}.table_info("{table}")'))  # noqa: S608  # nosec B608 # module-local literals


def _inc_has_leading_index(con: sqlite3.Connection, table: str, column: str) -> bool:
    """Does the INCOMING table have a full (non-partial) index whose first column is
    ``column``? ``table`` is always a module literal below, never input; an index's NAME is the backup's own, so it is
    quoted, never pasted in (a name holding ``"`` would otherwise ask about another index, or fail)."""
    for row in con.execute(f"PRAGMA inc.index_list({_ident(table)})"):  # noqa: S608  module-local literal table names
        name, partial = row[1], row[4] if len(row) > 4 else 0
        if partial:
            continue
        cols = [r[2] for r in con.execute(f"PRAGMA inc.index_info({_ident(name)})")]  # noqa: S608  # nosec B608 # quoted by _ident
        if cols and cols[0] == column:
            return True
    return False


def _stored_text(content, compressed) -> str:
    """What `Article.get_content()` returns for a raw row: the decompressed body when one
    is stored compressed, else the content column. The SAME rule, so the digest agrees
    with the one index_article computed from the ORM object."""
    if compressed:
        from src.utils.compression import database_compressor

        return database_compressor.decompress_text_from_storage(compressed)
    return content or ""


def _carried_country(code: str | None, form: str, canonical) -> str | None:
    """``code`` (lowercase alpha-2, or None) in the form the store keeps. A value with no ISO meaning stays as it is (R100)."""
    if code is None:
        return None
    converted = canonical(code, form)
    return converted if converted is not None else code


def _stamp_pages(con, table: str, engines: tuple[str, ...], version: int | None = None) -> Iterator[tuple]:
    """``(article_id, inputs, engine, marked)`` of every incoming stamp in ``table`` that names one of ``engines`` (R758: the canonical id and the
    pre-R758 Windows id of the same engine), by ascending article id, one page of
    ``_CARRY_PLAN_CHUNK`` at a time. ``table`` is always a module literal below, never input. The walk is over the STAMPS and not over the
    articles, so a stamp whose article row the backup does not hold cannot end it; and each page is one seek on the stamp table's primary key,
    so the walk reads every stamp once (a UNION of the two tables with an ORDER BY and a LIMIT had to read the next row of BOTH sides for every
    row it returned, which the staged copy -- it has no planner statistics -- turned into a scan of the longer table per page)."""
    last = -(2**63)
    marks = ",".join("?" * len(engines))
    # R824 (row 405): when the backup records the stage version, a stamp is a candidate only if that version is this machine's or was never
    # recorded (a stamp written before the column, read through its engine id, which hashes the version). Anything else -- another number,
    # or a value that is not a number -- is not matching, and the article is re-extracted.
    by_version = "" if version is None else " AND (stage_version IS NULL OR stage_version = ?)"
    extra = () if version is None else (version,)
    # Row 1085: a stamp whose carried_from_batch is negative was carried by a SAMPLE on the machine that made the backup (Plan 12-17: the
    # stamp says so on its own). Read with the stamp, so the plan never carries such an article as analysed.
    marked = "(carried_from_batch < 0)" if _has_column(con, "inc", table, "carried_from_batch") else "0"
    while True:
        rows = _q(
            con,
            f"SELECT article_id, inputs, engine, {marked} FROM inc.{table} WHERE engine IN ({marks}){by_version} AND article_id > ? ORDER BY article_id LIMIT ?",  # noqa: S608  # nosec B608 # module-local literal table names and clause; one "?" per engine
            (*engines, *extra, last, _CARRY_PLAN_CHUNK),
        )
        yield from rows
        if len(rows) < _CARRY_PLAN_CHUNK:
            return
        last = int(rows[-1][0])


def _stamped_candidates(
    con, kw_engines: tuple[str, ...], www_engines: tuple[str, ...], versions: dict[str, int | None] | None = None
) -> Iterator[tuple]:
    """``(article_id, keyword_inputs, www_inputs, keyword_stamp, www_stamp)`` for every incoming article holding EITHER stamp from
    ``kw_engines`` / ``www_engines`` (this machine's, plus those a sample may carry: row 1085), once each, by ascending article id.
    ``keyword_inputs`` / ``www_inputs`` are None for the half the article does not hold; each ``*_stamp`` is ``(engine, marked)`` or None.
    The two stamp tables are read by one cursor each and merged here."""
    versions = versions or {}
    streams = [
        ((int(a), 0, i, (str(e), bool(m))) for a, i, e, m in _stamp_pages(con, "article_index_stamps", kw_engines, versions.get("kw")))
    ]
    if www_engines:
        streams.append(
            ((int(a), 1, i, (str(e), bool(m))) for a, i, e, m in _stamp_pages(con, "article_www_stamps", www_engines, versions.get("www")))
        )
    for aid, group in groupby(heapq.merge(*streams), key=lambda t: t[0]):
        by_half = {which: (inputs, stamp) for _a, which, inputs, stamp in group}
        kw, www = by_half.get(0, (None, None)), by_half.get(1, (None, None))
        yield aid, kw[0], www[0], kw[1], www[1]


#: How many distinct incoming engine stamps the carry report lists by name (the rest are summed).
_ENGINE_MIX_TOP = 10
#: The longest incoming stamp engine the carry plan reads as an id (R824): a real one is 35 characters and the column is String(40).
_ENGINE_ID_MAX_BYTES = 64
_ENGINE_ID_SHAPE = re.compile(r"[A-Za-z0-9._:-]{1,64}")


def _plain_engine_id(raw) -> str | None:
    """An incoming stamp's engine as a plain id, or None when it is not one (NULL, too long, not UTF-8, any other character)."""
    if raw is None:
        return None
    try:
        text = bytes(raw).decode("utf-8")
    except (TypeError, UnicodeDecodeError):
        return None
    return text if _ENGINE_ID_SHAPE.fullmatch(text) else None



def _engine_mix(con, plan: dict, key: str, table: str) -> None:
    """``plan[key]``: ``[[stamp, articles], ...]`` for the incoming ``table``, largest first, at most
    :data:`_ENGINE_MIX_TOP` named, the remainder in ``plan[key + "_other"]``. A stamp is an opaque hash of
    the engine, never text from an article. A table without an ``engine`` column leaves the key out."""
    cols = {r[1] for r in _q(con, f"PRAGMA inc.table_info({table})")}  # nosec B608 # two module-local literal table names
    if "engine" not in cols:
        return  # a stamps table without its engine column: nothing to name
    # No try: an error here (the operator's Stop included) is the merge's own, as for any other statement it runs. The engine is the
    # BACKUP's text, so it is read as bytes and only when it is short (a real id is 35 characters): text that is not UTF-8 once stopped
    # the restore here (row 405's delta read), and a long one was copied whole into the plan. Anything that is not a plain id is
    # counted as unreadable and never named.
    rows = _q(
        con,
        f"SELECT CASE WHEN length(CAST(engine AS BLOB)) <= {_ENGINE_ID_MAX_BYTES} THEN CAST(engine AS BLOB) END AS e,"  # noqa: S608  # nosec B608 # two module-local literal table names and an int constant
        f" COUNT(*) FROM inc.{table} GROUP BY e ORDER BY 2 DESC",
    )
    named: list[list] = []
    unreadable = 0
    for raw, n in rows:
        engine = _plain_engine_id(raw)
        if engine is None:
            unreadable += int(n)
        else:
            named.append([engine, int(n)])
    plan[key] = named[:_ENGINE_MIX_TOP]
    other = sum(n for _e, n in named[_ENGINE_MIX_TOP:])
    if other:
        plan[key + "_other"] = other
    if unreadable:
        plan[key + "_unreadable"] = unreadable


#: The largest ``index_engines.components`` text the carry plan reads (R824): a real record is under 1 KB. A longer one is not read
#: (it counts as could not be read), so a crafted backup cannot make the plan hold megabytes per engine.
_ENGINE_RECORD_MAX_BYTES = 16_384
#: The most distinct foreign engines the plan looks up a record for; the articles of the rest count as could not be read.
_ENGINE_RECORDS_MAX = 1_000


def _engine_differences(con, plan: dict, key: str, table: str, accepted: tuple[str, ...] | None, stage: str) -> None:
    """``plan[key]``: for the incoming stamps in ``table`` that do NOT name this machine's engine for ``stage``, which components differ,
    each by name with the number of articles whose stamp differs in it (R824, row 405; Plan: name every component, never guess one).

    The incoming store's ``index_engines`` row says what each id is a hash of; a row is believed only when it recomputes to its own id
    (``recorded_components``). A stamp with no such row -- a backup made before the record existed, a row that does not recompute, one
    that is not UTF-8 text or is over :data:`_ENGINE_RECORD_MAX_BYTES` -- counts under ``could_not_be_read``, never under a component.
    An article whose engine differs in two components counts under both, so the component counts do not add up to ``articles``. Counts
    and component names only: a component VALUE (a dictionary version, a digest) is never copied into the report.

    A DIAGNOSTIC: it decides nothing the carry does, so any failure here (a hostile or damaged backup table included, the operator's
    Stop excepted) leaves ``{"available": False}`` and the merge goes on."""
    # Only Python-side failures are caught (a value the parse or the comparison could not take): every SQL statement here reads
    # capped bytes from columns checked first, so a database error is the merge's own, as for any other statement, and the
    # operator's Stop -- which aborts the statement with a driver error, sqlcipher's own class on an encrypted store -- stays a Stop
    # (_step_watch decides that by its own flag, never by the error's words).
    try:
        _engine_differences_read(con, plan, key, table, accepted, stage)
    except (ValueError, TypeError, KeyError, IndexError, RecursionError) as exc:
        log_failure(_LOG, "could not name what differs in the incoming engines; carry unaffected", exc, level=logging.WARNING)
        plan[key] = {"available": False}


def _engine_differences_read(con, plan: dict, key: str, table: str, accepted: tuple[str, ...] | None, stage: str) -> None:
    from src.analytics.engine_identity import (
        STAMP_PREFIX,
        WWW_STAMP_PREFIX,
        component_differences,
        engine_record,
        recorded_components,
        www_engine_record,
    )

    plan[key] = {"available": False}
    if not any(r[1] == "engine" for r in _q(con, f"PRAGMA inc.table_info({table})")):  # nosec B608 # two module-local literal table names
        return
    own_id, own_blob = engine_record(extractor_name="baseline") if stage == "kw" else www_engine_record()
    own = json.loads(own_blob)
    prefix = STAMP_PREFIX if stage == "kw" else WWW_STAMP_PREFIX
    mine = set(accepted or (own_id,))
    # The engine read as bytes: a stamp's engine is the backup's text, and one that is not UTF-8 must not stop the read.
    # Only a short value is fetched at all (the rest group as one NULL, counted as could not be read), so a backup of a million distinct
    # megabyte-long engines costs one row here, not its size in memory.
    rows = _q(
        con,
        f"SELECT CASE WHEN length(CAST(engine AS BLOB)) <= {_ENGINE_ID_MAX_BYTES} THEN CAST(engine AS BLOB) END AS e,"  # noqa: S608  # nosec B608 # two module-local literal table names and an int constant
        f" COUNT(*) FROM inc.{table} GROUP BY e",
    )
    others: list[tuple[str | None, int]] = []
    for raw, n in rows:
        engine = _plain_engine_id(raw)
        if engine not in mine:
            others.append((engine, int(n)))
    out: dict = {"available": True, "articles": sum(n for _e, n in others), "components": {}, "could_not_be_read": 0}
    plan[key] = out
    named = [(e, n) for e, n in others if e is not None and e.startswith(prefix)]
    out["could_not_be_read"] += sum(n for e, n in others if e is None or not e.startswith(prefix))
    out["could_not_be_read"] += sum(n for _e, n in named[_ENGINE_RECORDS_MAX:])
    named = named[:_ENGINE_RECORDS_MAX]
    has_records = _inc_has_table(con, "index_engines") and all(
        _has_column(con, "inc", "index_engines", c) for c in ("engine", "components")
    )
    counts = out["components"]
    for i in range(0, len(named), 200):
        part = named[i:i + 200]
        records: dict[str, str] = {}
        if has_records:
            for e, blob in _q(
                con,
                "SELECT engine, CAST(components AS BLOB) FROM inc.index_engines"  # noqa: S608  # nosec B608 # one "?" per id
                f" WHERE engine IN ({','.join('?' * len(part))}) AND typeof(components) = 'text'"
                f" AND length(CAST(components AS BLOB)) <= {_ENGINE_RECORD_MAX_BYTES}",
                tuple(e for e, _n in part),
            ):
                try:
                    records[str(e)] = bytes(blob).decode("utf-8")
                except (TypeError, UnicodeDecodeError):
                    continue
        for engine, n in part:
            theirs = recorded_components(engine, records.get(engine))
            differing = component_differences(theirs, own) if theirs is not None else []
            if not differing:  # no record it can recompute, or equal components (an id this machine accepts): never a guess
                out["could_not_be_read"] += n
                continue
            for name in differing:
                counts[name] = counts.get(name, 0) + n
            if stage == "kw" and theirs is not None:
                _count_library_change(out, differing, theirs.get("extractor"), n)
    # Row 553 B: a library change is known, but some engines could not be read, so ``libraries.articles`` is not the count.
    if "libraries" in out and out["could_not_be_read"]:
        out["libraries"]["unread"] = out["could_not_be_read"]


def _count_library_change(out: dict, differing: list[str], extractor: object, n: int) -> None:
    """Row 553 B: of the incoming articles whose keyword engine differs, those that differ in a text-analysis library that feeds
    something for that engine's extractor (``engine_change.LIBRARY_FEEDS``), and which libraries. The names are THIS machine's (from
    ``component_differences``); no version from the backup is copied. ``out["libraries"]`` = ``{"articles", "names"}``."""
    from src.analytics.engine_change import feeds_for

    names = sorted(
        {d.partition(":")[2] for d in differing if d.startswith("distributions:") and feeds_for(d.partition(":")[2], extractor)}
        - {"unrecognised"}
    )
    if not names:
        return
    lib = out.setdefault("libraries", {"articles": 0, "names": []})
    lib["articles"] += n
    lib["names"] = sorted(set(lib["names"]) | set(names))


def _sample_scratch_rows(con, scratch, aid: int) -> dict:
    """Row 1085: both halves' canonical rows for incoming article ``aid`` as ``index_article`` writes them HERE, on the scratch database
    in memory. The article row is the backup's own, its country as the restore's conversion left it and its source this store's mapped
    one (the self-name forms come from it, as for the carry's inputs digest)."""
    from src.database.country_form import CountryCode

    to_python = CountryCode().process_result_value
    cur = con.execute(
        f"SELECT i.*, {_cc(con, 'articles', 'country')} AS oo_country, ms.new AS oo_source FROM inc.articles i"  # noqa: S608  # nosec B608 # the conversion expression is built from fixed names
        " JOIN temp.map_sources ms ON ms.old = i.source_id WHERE i.id = ?",
        (int(aid),),
    )
    names = [d[0] for d in cur.description]
    row = cur.fetchone()
    if row is None:
        raise LookupError("article")
    article = dict(zip(names, row, strict=True))
    article["country"] = to_python(article.pop("oo_country"), None)
    article["source_id"] = article.pop("oo_source")
    cur = con.execute("SELECT * FROM main.sources WHERE id = ?", (article["source_id"],))
    names = [d[0] for d in cur.description]
    srow = cur.fetchone()
    if srow is None:
        raise LookupError("source")
    source = dict(zip(names, srow, strict=True))
    if "country" in source:
        source["country"] = to_python(source["country"], None)
    return scratch.analyse(article, source)


def _sample_check_plan(con, plan: dict, accepted: tuple[str, ...], www_engine: str | None) -> tuple[bool, dict[str, set[str]]]:
    """Row 1085 (R1041, R1054-R1056), step 1 of 2: with the option on, which OTHER engines' stamps may go through the carry's own
    verification as sample candidates. Returns ``(enabled, {"kw": {engine, ...}, "www": {...}})``; ``(False, empty)`` when the option
    is off, in which case the plan and its report are exactly as before. ``enabled`` also lets this machine's own stamps that a sample
    carried before (``carried_from_batch < 0``) be sampled again; with it off they are refused (``sample_marked``).

    An engine is eligible only when its record (the incoming ``index_engines`` row) recomputes to its id and every component it
    differs in is one :data:`sample_check.SAMPLED` names. The sample itself is drawn LATER (:func:`_sample_check_draw`), from the
    articles that passed every other check of the carry, so what is sampled is what would be carried (security read, 12-17)."""
    from src.backup import sample_check as sc

    eligible: dict[str, set[str]] = {"kw": set(), "www": set()}
    if _merge_option(con, sc.OPTION, "0") != "1":
        return False, eligible
    report: dict[str, Any] = {"enabled": True, "per_group": sc.SAMPLE_PER_GROUP, "groups": [], "not_sampled": {}, "over_cap": 0}
    plan["sample_check"] = report
    if not _local_has_table(con, "article_sample_checks") or not all(
        _has_column(con, "main", t, c) for t in sc.HALVES.values() for c in ("stage_version", "carried_from_batch")
    ):
        report["reason"] = "no_mark_table"  # this corpus has no table to record a sample check in
        return False, eligible
    needed = [(t, c) for half in sc.HALVES for t in sc.TABLES[half] for c in sc.compared_columns(t)]
    needed += [("articles", c) for c in sc.article_compared_columns()]
    missing = sorted({f"{t}.{c}" for t, c in needed if not (_inc_has_table(con, t) and _has_column(con, "inc", t, c))})
    if missing:
        report["reason"] = "backup_lacks_columns"  # the backup lacks a column the comparison reads
        report["missing_columns"] = missing[:20]  # this app's own column names, never the backup's
        return False, eligible
    from src.analytics.engine_identity import (
        component_differences,
        engine_record,
        recorded_components,
        www_engine_record,
    )

    not_sampled: dict[str, int] = report["not_sampled"]

    def _skip(half: str, why: str, n: int) -> None:
        not_sampled[f"{half}:{why}"] = not_sampled.get(f"{half}:{why}", 0) + int(n)

    has_records = _inc_has_table(con, "index_engines") and all(
        _has_column(con, "inc", "index_engines", c) for c in ("engine", "components")
    )
    # The comparison reads one term per mention; the carry writes a mention once per incoming keyword row with its id. A keywords table
    # whose ids repeat (a staged file need not declare the key) would let the two differ, so the keyword half is not sampled at all.
    kw_ids_unique = _inc_has_table(con, "keywords") and not _q(con, "SELECT 1 FROM inc.keywords GROUP BY id HAVING COUNT(*) > 1 LIMIT 1")
    for half, table in sc.HALVES.items():
        local = set(accepted) if half == "kw" else ({www_engine} if www_engine else set())
        if not local or not _inc_has_table(con, table) or not _has_column(con, "inc", table, "engine"):
            continue
        own = json.loads((engine_record(extractor_name="baseline") if half == "kw" else www_engine_record())[1])
        foreign: list[tuple[str, int]] = []
        for raw, n in _q(
            con,
            f"SELECT CASE WHEN length(CAST(engine AS BLOB)) <= {_ENGINE_ID_MAX_BYTES} THEN CAST(engine AS BLOB) END AS e,"  # noqa: S608  # nosec B608 # module-local literal table names and an int constant
            f" COUNT(*) FROM inc.{table} GROUP BY e ORDER BY 2 DESC",
        ):
            engine = _plain_engine_id(raw)
            if engine is None:
                _skip(half, "engine_unreadable", n)
            elif engine not in local:
                foreign.append((engine, int(n)))
        if half == "kw" and not kw_ids_unique:
            for _e, n in foreign:
                _skip(half, "keyword_ids_repeat", n)
            report["kw_reason"] = "keyword_ids_repeat"
            continue
        for _e, n in foreign[_ENGINE_RECORDS_MAX:]:
            _skip(half, "too_many_engines", n)
        foreign = foreign[:_ENGINE_RECORDS_MAX]
        records: dict[str, str] = {}
        for i in range(0, len(foreign) if has_records else 0, 200):
            part = foreign[i:i + 200]
            for e, blob in _q(
                con,
                "SELECT engine, CAST(components AS BLOB) FROM inc.index_engines"  # noqa: S608  # nosec B608 # one "?" per id
                f" WHERE engine IN ({','.join('?' * len(part))}) AND typeof(components) = 'text'"
                f" AND length(CAST(components AS BLOB)) <= {_ENGINE_RECORD_MAX_BYTES}",
                tuple(e for e, _n in part),
            ):
                try:
                    records[str(e)] = bytes(blob).decode("utf-8")
                except (TypeError, UnicodeDecodeError):
                    continue
        for engine, n in foreign:
            theirs = recorded_components(engine, records.get(engine))
            why = "record_unreadable" if theirs is None else sc.judge(half, component_differences(theirs, own))
            if why is None:
                eligible[half].add(engine)
            else:
                _skip(half, why, n)
    if not kw_ids_unique:
        eligible["no_kw"] = {"keyword_ids_repeat"}  # not even this machine's own sample-marked stamps are sampled for the keyword half
    return True, eligible


def _sample_check_draw(con, plan: dict) -> None:
    """Row 1085, step 2 of 2: draw each (half, engine, language) group's sample from the PLANNED rows that a sample would carry (every
    other check of the carry passed: inputs digest, not already here, source mapped, language, the keyword guards), re-analyse each
    sampled article here on a scratch database in memory (:class:`sample_check.Scratch`), and compare it with the backup's rows
    (:func:`sample_check.canonical`). A group carries only when every sampled article matches; every other planned row that needed a
    sample is taken out of the plan (``sample_not_passed``), and so is every row of a group past the cap. The report entry
    ``plan["sample_check"]`` names each group, how many articles it holds and was sampled, whether it passed, and why not."""
    from src.backup import sample_check as sc

    report = plan["sample_check"]
    t0 = time.monotonic()
    rng = secrets.SystemRandom()
    draws: dict[str, dict] = {}
    for half in sc.HALVES:
        cur = con.execute(
            f"SELECT {half}_seen, old, sample_lang FROM temp.carry_plan WHERE {half} = 1 AND {half}_seen IS NOT NULL"  # noqa: S608  # nosec B608 # a module-local literal half name
        )
        groups, over = sc.draw_keyed(((str(e), int(a), str(k)) for e, a, k in cur), rng)
        report["over_cap"] += over
        draws[half] = groups
    from src.database.country_form import CountryCode

    to_python = CountryCode().process_result_value
    www_ids = {aid for g in draws["www"].values() for aid in g["ids"]}
    # An article drawn for both halves is analysed once: the keyword half keeps a digest per places-and-entities table (32 bytes each).
    cache: dict[int, dict[str, bytes]] = {}
    scratch = sc.Scratch() if any(draws.values()) else None

    def _check(half: str, aid: int) -> str | None:
        digests = cache.pop(aid, None) if half == "www" else None
        if digests is not None:
            theirs = sc.canonical(con, "inc", aid, half, country_sql=lambda t, c, a: _cc(con, t, c, a),
                                  to_country=lambda v: to_python(v, None))
            return next((t for t in sc.TABLES["www"] if sc.table_digest(theirs.get(t)) != digests[t]), None)
        try:
            rows = _sample_scratch_rows(con, scratch, aid)
        except sqlite3.Error:
            raise  # the merge's own connection (the operator's Stop included) stays the merge's
        except Exception as exc:  # noqa: BLE001 - a scratch pass that fails refuses its group; the re-index runs as today
            log_failure(_LOG, "a sampled article could not be re-analysed; its group is re-indexed", exc, level=logging.WARNING)
            return "error"
        mine = rows[half]
        if half == "kw" and aid in www_ids:
            cache[aid] = {t: sc.table_digest(rows["www"].get(t)) for t in sc.TABLES["www"]}
        theirs = sc.canonical(con, "inc", aid, half, country_sql=lambda t, c, a: _cc(con, t, c, a),
                              to_country=lambda v: to_python(v, None))
        return sc.differs(half, theirs, mine)

    try:
        for half in sc.HALVES:
            for entry in sc.run_groups(draws[half], half, functools.partial(_check, half)):
                report["groups"].append(entry)
                if not entry["passed"]:
                    continue
                con.execute(
                    "INSERT OR REPLACE INTO temp.sample_groups (half, engine, lang, sampled, articles) VALUES (?, ?, ?, ?, ?)",
                    (half, entry["engine"], entry["language"], entry["sampled"], entry["articles"]),
                )
    finally:
        cache.clear()
        if scratch is not None:
            scratch.close()
    refused = plan["refused"]
    for half, inputs in (("kw", "inputs"), ("www", "www_inputs")):
        cur = con.execute(
            f"UPDATE temp.carry_plan SET {half} = 0, {inputs} = NULL, {half}_seen = NULL"  # noqa: S608  # nosec B608 # module-local literal column names
            f" WHERE {half} = 1 AND {half}_seen IS NOT NULL AND NOT EXISTS (SELECT 1 FROM temp.sample_groups g"
            f" WHERE g.half = ? AND g.engine = carry_plan.{half}_seen AND g.lang = carry_plan.sample_lang)",
            (half,),
        )
        if cur.rowcount:
            key = ("" if half == "kw" else "www_") + "sample_not_passed"
            refused[key] = refused.get(key, 0) + int(cur.rowcount)
    con.execute("DELETE FROM temp.carry_plan WHERE kw = 0 AND www = 0")
    report["seconds"] = round(time.monotonic() - t0, 3)


def sample_mark_value(batch_id: object) -> int:
    """Row 1085: the ``carried_from_batch`` a sample-carried stamp gets, minus the batch id. Refuses a batch id that is not a positive
    integer (Plan 12-17): minus 0 is 0, and a marked stamp must never read as an ordinary carry."""
    if isinstance(batch_id, bool) or not isinstance(batch_id, int) or batch_id <= 0:
        raise ValueError("a sample carry needs a positive batch id")
    return -batch_id


def _write_sample_marks(con, batch_id: int, now: str) -> int:
    """Row 1085: one ``article_sample_checks`` row per half of each window article a sample carried, in the window that writes its rows and
    stamp. Returns how many."""
    n = 0
    for half, col in (("kw", "kw"), ("www", "www")):
        cur = con.execute(
            "INSERT INTO main.article_sample_checks (article_id, half, batch_id, engine_seen, language, sampled, group_articles, checked_at)"  # noqa: S608  # nosec B608 # two module-local literal column names
            f" SELECT w.new, ?, ?, w.{col}_seen, w.sample_lang, g.sampled, g.articles, ? FROM temp.carry_win w"
            f" JOIN temp.sample_groups g ON g.half = ? AND g.engine = w.{col}_seen AND g.lang = w.sample_lang"
            f" WHERE w.{col} = 1 AND w.{col}_seen IS NOT NULL",
            (half, int(batch_id), now, half),
        )
        n += int(cur.rowcount or 0)
    return n


def _plan_derived_carry(con, batch_id, results) -> None:
    """Decide which incoming articles' derived rows can be CARRIED (R24).

    Runs after `keywords` and before `articles`, and that position is the design: the
    local keyword ids exist (so each article's top keyword can be resolved the way a
    local pass would resolve it), and the article rows do not yet -- so the plan's top
    keyword rides the article INSERT and each carried article row is written ONCE. An
    UPDATE afterwards would rewrite every carried article, overflow pages and all (the
    D45 cliff), roughly doubling the write volume of the largest step on a machine the
    audit measured as write-bound.

    Writes only TEMP tables. The report entry `_derived_carry` says what was planned and
    why every stamped article that was not planned was refused."""
    _ensure_carry_tables(con)
    con.execute("DELETE FROM temp.carry_plan")
    con.execute("DELETE FROM temp.carry_kw")
    plan: dict = {
        # What the counters count (R415 changed three of them, so it is written down). ``stamped`` / ``verified`` / ``planned`` are the KEYWORD
        # half: stamps naming this machine's keyword engine, those recomputed from the incoming row, those that matched. ``www_stamped`` /
        # ``www_verified`` / ``www_planned`` are the same three for the places-and-entities half. ``candidates`` is the articles holding EITHER
        # stamp (one count each, whichever table they came from), so ``already_present`` and ``source_unmapped`` -- which are counted per
        # candidate -- do not reconcile against ``stamped`` alone. Every candidate is accounted for: its stamp names an article the backup does
        # not hold (``article_missing``, a backup taken with foreign keys off), or the article is already here, or its source is not mapped, or
        # it was verified for at least one half (and then planned or refused for it). ``carried.articles`` (filled by ``_carry_derived_rows``) means carried
        # COMPLETELY, both halves, and is what completes a batch; ``keyword_articles`` / ``www_articles`` are the halves.
        "engine": None, "stamped": 0, "verified": 0, "planned": 0,
        # R415: the places and entities ride their OWN stamp (``article_www_stamps``), so an article can be carried for the keywords, for the
        # places and entities, for both, or for neither. ``www_engine`` is None when that half cannot be carried at all (``www_reason``), and
        # is kept when it can but no incoming stamp names it (``www_stamped`` is then 0 and ``www_reason`` says so).
        "www_engine": None, "www_stamped": 0, "www_verified": 0, "www_planned": 0, "candidates": 0,
        "refused": {
            "already_present": 0, "source_unmapped": 0, "inputs_changed": 0,
            "keyword_unmapped": 0, "entity_upgrade": 0, "keyword_collision": 0,
            "www_inputs_changed": 0, "article_missing": 0, "language_unresolved": 0,
            # R824 (row 405): a stamp naming this engine whose recorded stage version is another one, or cannot be read as one.
            "stage_version": 0, "www_stage_version": 0,
        },
        "method": (
            "an incoming article's keywords are carried only when its keyword stamp names this engine AND its "
            "inputs, recomputed here from the incoming row and the local source, match; its places and entities "
            "only when its places-and-entities stamp names this machine's engine for them AND ITS inputs, "
            "recomputed here by the one function the index pass uses, match; "
            "every refusal is re-extracted exactly as before R24"
        ),
    }
    results["_derived_carry"] = plan
    if not _carry_enabled():
        plan["reason"] = "disabled (OO_CARRY_DERIVED=0)"
        return
    if not _inc_has_table(con, "article_index_stamps"):
        plan["reason"] = "the backup predates engine stamps"
        return
    if not _local_has_table(con, "article_index_stamps"):
        plan["reason"] = "this corpus has no stamps table to record a carry in"
        return
    try:
        from src.analytics.engine_identity import baseline_engine_ids

        # R758: the canonical id (written on every carried stamp) and the pre-R758 Windows id of the same engine (accepted, never written).
        accepted = baseline_engine_ids()
        local = accepted[0]
    except Exception as exc:  # noqa: BLE001 - no identity, no carry; the re-index still runs
        log_failure(_LOG, "could not compute the engine identity; carrying nothing", exc, level=logging.WARNING)
        plan["reason"] = "this machine's engine identity could not be computed"
        return
    plan["engine"] = local
    if len(accepted) > 1:
        plan["engine_also_accepted"] = list(accepted[1:])
    # Which engines the backup's articles were stamped by (field 2026-11-15: five stamps, none this machine's). Counts per
    # opaque stamp, the ten largest; read before any refusal below so every report that got this far says it.
    _engine_mix(con, plan, "incoming_engines", "article_index_stamps")
    if _inc_has_table(con, "article_www_stamps"):
        _engine_mix(con, plan, "incoming_www_engines", "article_www_stamps")
    # R824 (row 405): and for the stamps that are NOT this machine's, which part of the engine differs, by name and article count.
    _engine_differences(con, plan, "differences", "article_index_stamps", accepted, "kw")
    if _inc_has_table(con, "article_www_stamps"):
        _engine_differences(con, plan, "www_differences", "article_www_stamps", None, "www")
    # Every carry statement reaches the incoming rows of ONE article through an index led
    # by article_id (the join order is pinned; see the write loop). A backup without one
    # -- taken while a bulk build had its indexes dropped, or damaged -- would turn each
    # window into a scan of the whole incoming table. Declined rather than attempted, and
    # never "fixed" by writing an index into the staged copy the merge only reads.
    missing = [
        t for t in ("keyword_mentions", "article_mentioned_places", "article_entities")
        if not _inc_has_leading_index(con, t, "article_id")
    ]
    if missing:
        plan["reason"] = (
            "the backup has no index led by article_id on " + ", ".join(missing)
            + ", so carrying would re-read every incoming row once per window"
        )
        return
    plan["stamped"] = _count(
        con,
        f"SELECT COUNT(*) FROM inc.article_index_stamps WHERE engine IN ({','.join('?' * len(accepted))})",  # noqa: S608  # nosec B608 # one "?" per accepted id, never input
        accepted,
    )
    from src.analytics.engine_identity import STAGE_VERSIONS

    versions: dict[str, int | None] = {"kw": None, "www": None}
    if _has_column(con, "inc", "article_index_stamps", "stage_version"):
        versions["kw"] = STAGE_VERSIONS["kw"]
        plan["refused"]["stage_version"] = _count(
            con,
            f"SELECT COUNT(*) FROM inc.article_index_stamps WHERE engine IN ({','.join('?' * len(accepted))})"  # noqa: S608  # nosec B608 # one "?" per accepted id, never input
            " AND stage_version IS NOT NULL AND NOT (stage_version = ?)",
            (*accepted, versions["kw"]),
        )
    # The places and entities (R415). The carry needs both tables and a www identity this machine can compute; without any of them the
    # keywords still carry on their own stamp and the places and entities are left to the post-swap re-index, said in ``www_reason``.
    www_engine: str | None = None
    if not _inc_has_table(con, "article_www_stamps"):
        plan["www_reason"] = "the backup predates the places-and-entities stamp"
    elif not _local_has_table(con, "article_www_stamps"):
        plan["www_reason"] = "this corpus has no table to record a places-and-entities stamp in"
    else:
        try:
            from src.analytics.engine_identity import www_engine_id

            www_engine = www_engine_id()
        except Exception as exc:  # noqa: BLE001 - no www identity, no www carry; the keywords still carry and the re-index still runs
            log_failure(_LOG, "could not compute the places-and-entities engine identity; carrying none", exc, level=logging.WARNING)
            plan["www_reason"] = "this machine's places-and-entities engine identity could not be computed"
    if www_engine is not None:
        plan["www_engine"] = www_engine
        plan["www_stamped"] = _count(
            con, "SELECT COUNT(*) FROM inc.article_www_stamps WHERE engine = ?", (www_engine,)
        )
        if not plan["www_stamped"]:
            plan["www_reason"] = "no incoming article has a places-and-entities stamp from this engine"
        elif _has_column(con, "inc", "article_www_stamps", "stage_version"):
            versions["www"] = STAGE_VERSIONS["www"]
            plan["refused"]["www_stage_version"] = _count(
                con,
                "SELECT COUNT(*) FROM inc.article_www_stamps WHERE engine = ?"
                " AND stage_version IS NOT NULL AND NOT (stage_version = ?)",
                (www_engine, versions["www"]),
            )
    # Row 1085 (R1041, opt-in): the other engines' groups a sample may carry. Nothing at all when the option is off.
    sampling, eligible = _sample_check_plan(con, plan, accepted, www_engine)
    if sampling and versions["www"] is None and _has_column(con, "inc", "article_www_stamps", "stage_version"):
        versions["www"] = STAGE_VERSIONS["www"]
    if not plan["stamped"] and not plan["www_stamped"] and not sampling:
        plan["reason"] = "no incoming article is stamped by this engine"
        return

    from types import SimpleNamespace

    from src.analytics.engine_identity import date_part, index_inputs_digest, www_inputs_digest
    from src.analytics.managed import normalize_lang
    from src.analytics.store import _self_name_forms, city_text, mention_country
    from src.backup.country_codes import canonical_country, store_form_of
    from src.database.country_form import CountryCode

    # The staged articles are read in this store's form (the step before the carry decided it, ``_cc``). The stamp's
    # inputs were digested from what the ORM hands the engine -- lowercase alpha-2 whatever the file holds --
    # so the digest reads the value back through the column type, and a carried mention is written in the form
    # the file keeps, as a re-index through the same type would write it.
    form = store_form_of(con)
    to_python = CountryCode().process_result_value
    country_sql = _cc(con, "articles", "country")  # as step 1 converted it (row 439): the staged file itself is not rewritten
    refused = plan["refused"]
    # An article is a candidate when it holds EITHER stamp from this machine's engines (``_stamped_candidates``: each stamp table read once, by
    # its own cursor). Candidates are verified in slices of ``_CARRY_PLAN_CHUNK``; a stamp whose article row the backup does not hold is
    # skipped in the slice, and cannot end the walk because the walk is over the stamps and not over the articles.
    from src.backup import sample_check as _sc

    def _verify_slice(cands: list) -> None:
        ids = tuple(c[0] for c in cands)
        stamps = {int(c[0]): (c[3], c[4]) for c in cands}
        by_id = {
            int(r[0]): r
            for r in _q(
                con,
                "SELECT i.id, i.source_id, i.title, i.content, i.compressed_content, i.language, i.detected_language,"  # noqa: S608  # nosec B608 # only placeholders and country_sql (fixed names) are interpolated
                f" i.published_at, i.created_at, {country_sql}, i.hash FROM inc.articles i"
                f" WHERE i.id IN ({','.join('?' * len(ids))})",
                ids,
            )
        }
        rows = [
            (aid, kw_inputs, www_inputs, *by_id[aid][1:])
            for aid, kw_inputs, www_inputs, *_stamps in cands
            if aid in by_id
        ]
        refused["article_missing"] += len(cands) - len(rows)
        if not rows:
            return
        marks = ",".join("?" * len(rows))
        present = {
            r[0] for r in _q(con, f"SELECT hash FROM articles WHERE hash IN ({marks})",  # noqa: S608  # nosec B608 # only placeholders are interpolated
                             tuple(r[12] for r in rows))
        }
        src_ids = tuple({int(r[3]) for r in rows if r[3] is not None})
        local_src: dict[int, tuple] = {}  # incoming source id -> (local id, name, domain, country as stored, city)
        if src_ids:
            smarks = ",".join("?" * len(src_ids))
            for old, new, name, domain, src_country, city in _q(
                con,
                # The country and the city as bytes: a stored value that is not UTF-8 would stop the whole import where it is read.
                "SELECT ms.old, m.id, m.name, m.domain,"  # noqa: S608  # nosec B608 # only placeholders are interpolated
                " CASE WHEN typeof(m.country) = 'text' THEN CAST(m.country AS BLOB) END,"
                " (SELECT CAST(sm.city AS BLOB) FROM main.source_metadata sm WHERE sm.source_id = m.id AND typeof(sm.city) = 'text')"
                " FROM temp.map_sources ms"
                f" JOIN main.sources m ON m.id = ms.new WHERE ms.old IN ({smarks})",
                src_ids,
            ):
                local_src[int(old)] = (int(new), name, domain, _utf8_or_none(src_country), city_text(_utf8_or_none(city)))
        planned = []
        for (aid, kw_inputs, www_inputs, sid, title, content, compressed, lang, detected,
             published, created, country, ahash) in rows:
            if ahash in present:
                # Already in this corpus: nothing is inserted, and the local article keeps
                # its own rows. Not a refusal of the stamp -- there is nothing to carry INTO.
                refused["already_present"] += 1
                continue
            src = local_src.get(int(sid)) if sid is not None else None
            if src is None:
                refused["source_unmapped"] += 1
                continue
            country = to_python(country, None)
            kw_ok = False
            if kw_inputs is not None:
                text = _stored_text(content, compressed)
                forms = _self_name_forms(SimpleNamespace(name=src[1], domain=src[2]))
                digest = index_inputs_digest(
                    text=text, raw_content=content, title=title, language=lang,
                    detected_language=detected, observed=date_part(published or created),
                    country=country, self_forms=forms,
                )
                plan["verified"] += 1
                if digest != kw_inputs:
                    refused["inputs_changed"] += 1
                else:
                    kw_ok = True
            # The places and entities: the digest comes from the ONE function the index pass stamps with, called on the incoming row
            # (the column as stored, not decompressed; the country as the column type hands it), never recomputed here.
            www_ok = False
            if www_inputs is not None:
                plan["www_verified"] += 1
                if www_inputs_digest(raw_content=content, country=country) != www_inputs:
                    refused["www_inputs_changed"] += 1
                else:
                    www_ok = True
            # Row 1085: a half whose stamp names another engine, or was itself carried by a sample (a negative carried_from_batch),
            # stays in the plan only as a sample candidate (the option on): ``_sample_check_draw`` keeps it when its group's sample
            # passes, and such a half is marked. Otherwise it is re-analysed, and an incoming sample-carried stamp is never read as
            # analysed (Plan's guard, 12-17).
            kw_seen = www_seen = sample_lang = None
            kw_stamp, www_stamp = stamps[int(aid)]
            for half, stamp, ok, local_ids in (("kw", kw_stamp, kw_ok, accepted), ("www", www_stamp, www_ok, (www_engine,))):
                if not ok or stamp is None or not (stamp[1] or stamp[0] not in local_ids):
                    continue
                group = _sc.language_key(lang, detected)
                if sampling and (stamp[0] in eligible[half] or (stamp[0] in local_ids and not (half == "kw" and eligible.get("no_kw")))):
                    sample_lang = group
                    if half == "kw":
                        kw_seen = stamp[0]
                    else:
                        www_seen = stamp[0]
                    continue
                key = ("" if half == "kw" else "www_") + ("sample_marked" if stamp[1] else "sample_not_eligible")
                refused[key] = refused.get(key, 0) + 1
                if half == "kw":
                    kw_ok = False
                else:
                    www_ok = False
            if kw_ok and _language_resolution_moves(lang, detected, text):
                # index_article resolves the language before it files a single mention
                # (store._resolve_known_language): a tag its own script refutes is cleared
                # (R699) and an untagged article is detected. Either changes which keyword
                # row a mention takes (R698), and the article's own columns, so the carry
                # cannot reproduce it from the stored values: the keyword half re-indexes.
                # The www half may still carry: places and entities never read the
                # language (src/timemap/whostore.py), which is why its digest has none.
                refused["language_unresolved"] += 1
                kw_ok = False
            if not kw_ok and not www_ok:
                continue
            known = (lang or "").strip() or (detected or "").strip() or None
            planned.append((
                int(aid), src[0], kw_inputs if kw_ok else None, date_part(published or created),
                # What a re-index here writes (src.analytics.store.index_article): the LOCAL source's country (the
                # article's own when it has none) and city, never the exporter's own mention rows.
                _carried_country(mention_country(to_python(src[3], None), country), form, canonical_country),
                normalize_lang(known) or None,
                int(kw_ok), int(www_ok), www_inputs if www_ok else None,
                # The value index_article hands the keyword resolution (known_lang): the
                # stripped tag or detection, NOT its normalised form -- "-en" normalises to
                # "" yet is a language, and keyword_language_takes treats the two apart.
                known or "",
                kw_seen if kw_ok else None, www_seen if www_ok else None, sample_lang, src[4],
            ))
        con.executemany(
            "INSERT INTO temp.carry_plan (old, source_id, inputs, observed_on, country, language, kw, www, www_inputs, key_lang,"
            " kw_seen, www_seen, sample_lang, city) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            planned,
        )

    slice_: list = []
    kw_engines = tuple(accepted) + tuple(sorted(e for e in eligible["kw"] if e not in accepted))
    www_engines = ((www_engine,) + tuple(sorted(e for e in eligible["www"] if e != www_engine))) if www_engine is not None else ()
    for cand in _stamped_candidates(con, kw_engines, www_engines, versions):
        plan["candidates"] += 1
        slice_.append(cand)
        if len(slice_) >= _CARRY_PLAN_CHUNK:
            _verify_slice(slice_)
            slice_ = []
    if slice_:
        _verify_slice(slice_)
    if not _count(con, "SELECT COUNT(*) FROM temp.carry_plan"):
        plan["reason"] = "no stamped article passed verification"
        return

    # Resolve each incoming keyword the carried mentions name, the way index_article
    # resolves a term (_prefetch_keywords): by normalized_term, lowest id, among the rows
    # that may take a mention in the article's language (R698 = RN2 (a),
    # store.keyword_language_takes, called here in Python so the two cannot drift). The
    # resolution is per (incoming keyword, article language), and every join below
    # matches on both. Only the articles whose KEYWORDS are carried (kw = 1): an article
    # carried for its places and entities alone names no keyword.
    _fill_carry_keywords(con)

    def _refuse(key: str, sql: str) -> None:
        # The three guards below are about the KEYWORDS, so a refusal takes the keyword half of the article's plan and leaves its places and
        # entities (whose own stamp verified) where they are: they depend on no keyword row, and a re-index would write the same ones.
        cur = con.execute(
            f"UPDATE temp.carry_plan SET kw = 0, inputs = NULL, kw_seen = NULL WHERE kw = 1 AND old IN ({sql})"  # noqa: S608  # nosec B608 # module-local literal subqueries only
        )
        refused[key] += int(cur.rowcount or 0)

    # A mention naming a keyword with no local row -- or no incoming row at all.
    _refuse(
        "keyword_unmapped",
        "SELECT im.article_id FROM temp.carry_plan cp"
        " CROSS JOIN inc.keyword_mentions im ON im.article_id = cp.old"
        " LEFT JOIN temp.carry_kw ck ON ck.old = im.keyword_id AND ck.lang = cp.key_lang WHERE cp.kw = 1 AND ck.new IS NULL",
    )
    _refuse(
        "entity_upgrade",
        "SELECT im.article_id FROM temp.carry_plan cp"
        " CROSS JOIN inc.keyword_mentions im ON im.article_id = cp.old"
        " CROSS JOIN temp.carry_kw ck ON ck.old = im.keyword_id AND ck.lang = cp.key_lang"
        " CROSS JOIN keywords k ON k.id = ck.new"
        " WHERE cp.kw = 1 AND ck.inc_entity = 1 AND COALESCE(k.is_entity, 0) = 0",
    )
    _refuse(
        "keyword_collision",
        "SELECT im.article_id FROM temp.carry_plan cp"
        " CROSS JOIN inc.keyword_mentions im ON im.article_id = cp.old"
        " CROSS JOIN temp.carry_kw ck ON ck.old = im.keyword_id AND ck.lang = cp.key_lang"
        " WHERE cp.kw = 1"
        " GROUP BY im.article_id, ck.new HAVING COUNT(*) > 1",
    )
    con.execute("DELETE FROM temp.carry_plan WHERE kw = 0 AND www = 0")
    if sampling:
        # Row 1085: the sample is drawn only now, from what would be carried.
        _sample_check_draw(con, plan)

    # The article's own top keyword, exactly as src.analytics.store.top_keyword_of
    # computes it from the rows a pass writes: positive counts only; the highest count;
    # how many keywords reach it; the LOWEST LOCAL id among them as the representative.
    # Local ids, because the tie-break is over this corpus's ids, not the exporter's.
    #
    # And WITHOUT the shipped stoplist's words, as every local writer of these columns computes them
    # (R111 step T3: ``keyword_fold``, the stoplist pass, ``index_article``): a carried article whose
    # most frequent word is one this corpus hides would otherwise arrive with that word as its top.
    # Every planned mention has a ``carry_kw`` row (the ``keyword_unmapped`` refusal above), so the
    # join drops nothing but the hidden words. An article whose every word is hidden gets no top,
    # which is what ``top_keyword_of`` answers for an empty map.
    _fill_carry_hidden(con)
    con.execute(
        "UPDATE temp.carry_plan SET top_keyword_count = ("
        " SELECT MAX(im.count) FROM inc.keyword_mentions im"
        " CROSS JOIN temp.carry_kw ck ON ck.old = im.keyword_id AND ck.lang = carry_plan.key_lang"
        " WHERE im.article_id = carry_plan.old AND im.count > 0"
        " AND ck.new NOT IN (SELECT new FROM temp.carry_hidden)) WHERE kw = 1"
    )
    con.execute(
        "UPDATE temp.carry_plan SET"
        " top_keyword_tied_n = (SELECT COUNT(*) FROM inc.keyword_mentions im"
        "  CROSS JOIN temp.carry_kw ck ON ck.old = im.keyword_id AND ck.lang = carry_plan.key_lang"
        "  WHERE im.article_id = carry_plan.old AND im.count = carry_plan.top_keyword_count"
        "  AND ck.new NOT IN (SELECT new FROM temp.carry_hidden)),"
        " top_keyword_id = (SELECT MIN(ck.new) FROM inc.keyword_mentions im"
        "  CROSS JOIN temp.carry_kw ck ON ck.old = im.keyword_id AND ck.lang = carry_plan.key_lang"
        "  WHERE im.article_id = carry_plan.old AND im.count = carry_plan.top_keyword_count"
        "  AND ck.new NOT IN (SELECT new FROM temp.carry_hidden))"
        " WHERE kw = 1 AND top_keyword_count IS NOT NULL"
    )
    plan["planned"] = _count(con, "SELECT COUNT(*) FROM temp.carry_plan WHERE kw = 1")
    plan["www_planned"] = _count(con, "SELECT COUNT(*) FROM temp.carry_plan WHERE www = 1")
    if not plan["planned"] and not plan["www_planned"]:
        plan["reason"] = (
            "sample_not_passed" if refused.get("sample_not_passed") or refused.get("www_sample_not_passed")
            else "every verified article was refused by a keyword guard"
        )


def _record_local_engines(con, engine: str, www_engine: str | None) -> None:
    """The carried stamps name this machine's engines, so this store's ``index_engines`` gets their records (R824, row 405): a later
    restore of a backup of THIS store can then name what differs, even when no pass has run here yet. Insert-or-ignore, only for the
    record whose id IS the stamped one, and only when the table exists (an old-schema working copy is left as it is)."""
    if not _has_column(con, "main", "index_engines", "components"):
        return
    from datetime import UTC, datetime

    from src.analytics.engine_identity import engine_record, www_engine_record

    now = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ")
    rows: list[tuple[str, str, str]] = []
    try:  # computing the records is Python only (no statement runs here), so nothing caught can be the operator's Stop
        for stage, stamped, record in (("kw", engine, lambda: engine_record(extractor_name="baseline")), ("www", www_engine, www_engine_record)):
            if stamped:
                own_id, blob = record()
                if own_id == stamped:
                    rows.append((own_id, stage, blob))
    except (OSError, ValueError, TypeError) as exc:  # a record for a later diagnostic never decides whether the carry runs
        log_failure(_LOG, "could not record this machine's engines; carry unaffected", exc, level=logging.WARNING)
        return
    for own_id, stage, blob in rows:
        con.execute(
            "INSERT OR IGNORE INTO main.index_engines (engine, stage, components, recorded_at) VALUES (?, ?, ?, ?)",
            (own_id, stage, blob, now),
        )


def _carry_derived_rows(con, batch_id, results) -> dict:
    """Write the planned articles' derived rows, stamps and counter deltas (R24).

    Runs after `articles`, so `temp.map_articles` names each planned article's new local
    id; only ids THIS merge inserted are carried (checked against merged_rows, not
    assumed from the plan). Windowed and committed per window like every large step,
    and NOT recorded in merged_rows: a carried row's provenance is its article's, which
    IS recorded, and ~92 provenance rows per article would cost more than the rows they
    describe.

    The stamp is written in the same window as the rows it certifies, so a crash between
    windows can leave rows without a stamp (re-extracted -- slow, correct) but never a
    stamp without its rows (skipped by the re-index -- silently keywordless). The working
    copy is disposable until the swap in any case."""
    # ``articles`` counts the articles carried COMPLETELY -- the keyword rows AND the places and entities, each under its own verified stamp --
    # because those are the ones that owe the re-index nothing (the batch is complete when they are all of it). ``keyword_articles`` and
    # ``www_articles`` count each half on its own, so an article carried for one of them is reported for that one and still owes the other.
    out = {"articles": 0, "keyword_articles": 0, "www_articles": 0, "mentions": 0, "places": 0, "entities": 0}
    _ensure_carry_tables(con)
    plan = results.get("_derived_carry") or {}
    engine = plan.get("engine")
    www_engine = plan.get("www_engine")
    if not engine or not _count(con, "SELECT COUNT(*) FROM temp.carry_plan"):
        return out
    from src.analytics.engine_identity import STAGE_VERSIONS

    def _has_provenance(table: str) -> bool:
        return _has_column(con, "main", table, "stage_version") and _has_column(con, "main", table, "carried_from_batch")

    # Each INSERT below is a LITERAL in both forms, so the column guard (tests/test_merge_carries_every_column.py) reads its column list.
    kw_prov = _has_provenance("article_index_stamps")
    www_prov = _has_provenance("article_www_stamps")
    # Row 1085: the sample plan ran only where both stamps have the provenance columns and the mark table exists (_sample_check_plan).
    sampling = bool(_count(con, "SELECT COUNT(*) FROM temp.carry_plan WHERE kw_seen IS NOT NULL OR www_seen IS NOT NULL"))
    if sampling:
        if not (kw_prov and www_prov and _local_has_table(con, "article_sample_checks")):
            raise RuntimeError("a sample-carried article reached a store that cannot mark it")
        out["sample_marked"] = 0
    marked_batch = sample_mark_value(int(batch_id)) if sampling else 0
    _record_local_engines(con, engine, www_engine)
    # Every temp table below is declared with its key, never built with CREATE TABLE AS:
    # a CTAS table has NO index, and each is probed per row -- carry_win by range once per
    # window, carry_delta once per touched keyword by the counter UPDATE. Unindexed, the
    # counter update alone is quadratic in the distinct keywords of a window (~50k at a
    # 2,000-article window on the field corpus, so ~10^9 probes per window).
    con.execute("DROP TABLE IF EXISTS temp.carry_ids")
    con.execute(
        "CREATE TEMP TABLE carry_ids (old INTEGER PRIMARY KEY, new INTEGER NOT NULL,"
        " source_id INTEGER, inputs TEXT, observed_on TEXT, country TEXT,"
        " language TEXT, kw INTEGER NOT NULL, www INTEGER NOT NULL, www_inputs TEXT,"
        " key_lang TEXT NOT NULL, kw_seen TEXT, www_seen TEXT, sample_lang TEXT, city TEXT)"
    )
    con.execute(
        "INSERT INTO temp.carry_ids (old, new, source_id, inputs, observed_on, country, language, kw, www, www_inputs, key_lang,"
        " kw_seen, www_seen, sample_lang, city)"
        " SELECT cp.old, ma.new, cp.source_id, cp.inputs, cp.observed_on, cp.country,"
        " cp.language, cp.kw, cp.www, cp.www_inputs, cp.key_lang, cp.kw_seen, cp.www_seen, cp.sample_lang, cp.city FROM temp.carry_plan cp"
        " JOIN temp.map_articles ma ON ma.old = cp.old"
        " JOIN merged_rows r ON r.batch_id = ? AND r.table_name = 'articles' AND r.row_id = ma.new",
        (batch_id,),
    )
    ids = [int(r[0]) for r in _q(con, "SELECT old FROM temp.carry_ids ORDER BY old")]
    if ids:
        # R111 step T3 (src/analytics/stoplist_recompute.py): the carry plan computes each carried
        # article's top keyword without the hidden words (``_fill_carry_hidden``). Forgetting the
        # finished stoplist run stays as the second net, at the cost of one walk of the hidden words
        # in the next maintenance window after a merge that carried articles. The working copy
        # becomes the live corpus at the swap, so this is atomic with the tops it answers for.
        from src.analytics.stoplist_recompute import CURSOR_KEY, DONE_KEY

        # Both keys: a cursor left in the working copy would resume a pass in flight past the carried
        # articles. (No `suppress(sqlite3.OperationalError)`: sqlcipher3 raises its own class, so it
        # would suppress nothing there and everything on a plaintext file, a full disk included.)
        # `main.` is explicit: an unqualified name falls through to an ATTACHED schema, so a working
        # copy without the table would otherwise delete from the INCOMING backup's own table.
        if _local_has_table(con, "derived_meta"):
            con.execute(
                "DELETE FROM main.derived_meta WHERE key IN (?, ?)", (DONE_KEY, CURSOR_KEY)
            )
    # The ORM's own storage form for a DateTime column -- naive UTC, space-separated,
    # microseconds -- so a carried row's timestamp is indistinguishable in shape from one
    # index_article wrote. (The first draft used isoformat(), whose "+00:00" suffix put a
    # second format into columns every reader expects to hold one.)
    now = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")
    total = len(ids)
    for start in range(0, total, _CARRY_WRITE_WINDOW):
        window = ids[start : start + _CARRY_WRITE_WINDOW]
        lo, hi = window[0], window[-1]
        con.execute("DROP TABLE IF EXISTS temp.carry_win")
        con.execute(
            "CREATE TEMP TABLE carry_win (old INTEGER PRIMARY KEY, new INTEGER NOT NULL,"
            " source_id INTEGER, inputs TEXT, observed_on TEXT, country TEXT,"
            " language TEXT, kw INTEGER NOT NULL, www INTEGER NOT NULL, www_inputs TEXT,"
            " key_lang TEXT NOT NULL, kw_seen TEXT, www_seen TEXT, sample_lang TEXT, city TEXT)"
        )
        con.execute(
            "INSERT INTO temp.carry_win SELECT * FROM temp.carry_ids WHERE old >= ? AND old <= ?",
            (lo, hi),
        )
        # CROSS JOIN before EVERY table, here and in every statement that joins the plan or a
        # window to the incoming mentions and carry_kw: SQLite's spelling for "keep this join
        # order". The temp tables have no planner statistics, and the staged copy usually DOES
        # (a backup is a copy of a library that has run ``ANALYZE``), so the planner prices the
        # two sides on different terms, and either gap, left unpinned, has been seen to go wrong:
        #   * window -> mentions unpinned: it SCANNED the mention table and probed the
        #     window, a full pass over every incoming mention PER WINDOW;
        #   * mentions -> carry_kw unpinned (row 1381): for each article it walked EVERY
        #     incoming keyword of the article's language and probed the mentions by
        #     (keyword, article), so an import cost articles x keywords.
        # The order is window -> its articles' mentions, by the index on article_id -> each
        # mention's keyword, by carry_kw's key. The rows are the same in any order
        # (tests/test_carry_join_order_row1381.py pins the plans with statistics present).
        # "Sorted bulk" (R24's words): keyword-major order, so the unique
        # (keyword_id, article_id) index takes runs of neighbouring entries instead of a
        # scatter across the whole B-tree.
        cur = con.execute(
            "INSERT INTO main.keyword_mentions (keyword_id, article_id, count, first_offset,"
            " observed_on, country, city, language, source_id, extractor, created_at)"
            " SELECT ck.new, w.new, im.count, im.first_offset, w.observed_on, w.country,"
            " w.city, w.language, w.source_id, 'baseline', ?"
            " FROM temp.carry_win w CROSS JOIN inc.keyword_mentions im ON im.article_id = w.old"
            " CROSS JOIN temp.carry_kw ck ON ck.old = im.keyword_id AND ck.lang = w.key_lang"
            " WHERE w.kw = 1"
            " ORDER BY ck.new, w.new",
            (now,),
        )
        out["mentions"] += int(cur.rowcount or 0)
        cur = con.execute(
            "INSERT INTO main.article_mentioned_places (article_id, name, country, kind,"  # nosec B608 # column names are this file's own; the country expression is built by country_codes from fixed names
            " mentions, snippet, lat, lon, note, extractor, created_at)"
            f" SELECT w.new, p.name, {_cc(con, 'article_mentioned_places', 'country', 'p')}, p.kind, p.mentions, p.snippet, p.lat, p.lon,"
            " p.note, p.extractor, ?"
            " FROM temp.carry_win w"
            " CROSS JOIN inc.article_mentioned_places p ON p.article_id = w.old WHERE w.www = 1",
            (now,),
        )
        out["places"] += int(cur.rowcount or 0)
        cur = con.execute(
            "INSERT INTO main.article_entities (article_id, name, entity_class, mentions,"
            " snippet, note, extractor, created_at)"
            " SELECT w.new, e.name, e.entity_class, e.mentions, e.snippet, e.note,"
            " e.extractor, ?"
            " FROM temp.carry_win w CROSS JOIN inc.article_entities e ON e.article_id = w.old WHERE w.www = 1",
            (now,),
        )
        out["entities"] += int(cur.rowcount or 0)
        # The counters move by exactly what index_article's own delta would move them by
        # for an article with no prior mentions: +occurrences, +1 article per keyword.
        con.execute("DROP TABLE IF EXISTS temp.carry_delta")
        con.execute(
            "CREATE TEMP TABLE carry_delta (kid INTEGER PRIMARY KEY, m INTEGER NOT NULL,"
            " a INTEGER NOT NULL)"
        )
        con.execute(
            "INSERT INTO temp.carry_delta (kid, m, a) SELECT ck.new, SUM(im.count), COUNT(*)"
            " FROM temp.carry_win w"
            " CROSS JOIN inc.keyword_mentions im ON im.article_id = w.old"
            " CROSS JOIN temp.carry_kw ck ON ck.old = im.keyword_id AND ck.lang = w.key_lang WHERE w.kw = 1"
            # R101: an article that arrives already quarantined adds nothing to the counters. Answered from
            # idx_article_quarantined (one covering range read per window), never by reading the article rows.
            " AND w.new NOT IN (SELECT id FROM main.articles WHERE quarantined IS 1)"
            " GROUP BY ck.new"
        )
        con.execute(
            "UPDATE main.keywords SET"
            " mention_count = mention_count"
            "  + (SELECT d.m FROM temp.carry_delta d WHERE d.kid = keywords.id),"
            " article_count = article_count"
            "  + (SELECT d.a FROM temp.carry_delta d WHERE d.kid = keywords.id)"
            " WHERE id IN (SELECT kid FROM temp.carry_delta)"
        )
        # R824 (row 405): a carried stamp records this machine's stage version and the batch that carried it, so no surface counts the
        # rows as extracted here; a later re-index here rewrites both. A store without the columns (never migrated) gets the stamp alone.
        # Row 1085: a half carried by a SAMPLE gets minus the batch id, so the stamp says on its own that its rows were not analysed by
        # this engine, on this machine or the one that made the backup (Plan 12-17), and its mark below says which engine and sample.
        if kw_prov:
            con.execute(
                "INSERT INTO main.article_index_stamps (article_id, engine, inputs, stamped_at, stage_version, carried_from_batch)"
                " SELECT w.new, ?, w.inputs, ?, ?, CASE WHEN w.kw_seen IS NULL THEN ? ELSE ? END FROM temp.carry_win w WHERE w.kw = 1",
                (engine, now, STAGE_VERSIONS["kw"], int(batch_id), marked_batch),
            )
        else:
            con.execute(
                "INSERT INTO main.article_index_stamps (article_id, engine, inputs, stamped_at)"
                " SELECT w.new, ?, w.inputs, ? FROM temp.carry_win w WHERE w.kw = 1",
                (engine, now),
            )
        if www_engine:
            # The places-and-entities stamp, in the SAME window as the rows it certifies and with the incoming row's own digest (the one the
            # plan verified), exactly as the keyword stamp above.
            if www_prov:
                con.execute(
                    "INSERT INTO main.article_www_stamps (article_id, engine, inputs, stamped_at, stage_version, carried_from_batch)"
                    " SELECT w.new, ?, w.www_inputs, ?, ?, CASE WHEN w.www_seen IS NULL THEN ? ELSE ? END"
                    " FROM temp.carry_win w WHERE w.www = 1",
                    (www_engine, now, STAGE_VERSIONS["www"], int(batch_id), marked_batch),
                )
            else:
                con.execute(
                    "INSERT INTO main.article_www_stamps (article_id, engine, inputs, stamped_at)"
                    " SELECT w.new, ?, w.www_inputs, ? FROM temp.carry_win w WHERE w.www = 1",
                    (www_engine, now),
                )
        if sampling:
            _write_sample_marks(con, int(batch_id), now)
            out["sample_marked"] += _count(
                con, "SELECT COUNT(*) FROM temp.carry_win WHERE (kw = 1 AND kw_seen IS NOT NULL) OR (www = 1 AND www_seen IS NOT NULL)"
            )
        n_kw, n_www, n_both = con.execute(
            "SELECT COALESCE(SUM(kw), 0), COALESCE(SUM(www), 0), COALESCE(SUM(kw AND www), 0) FROM temp.carry_win"
        ).fetchone()
        out["keyword_articles"] += int(n_kw)
        out["www_articles"] += int(n_www)
        out["articles"] += int(n_both)
        con.execute("COMMIT")
        con.execute("BEGIN IMMEDIATE")
        _window_tick("derived rows", start + len(window), total, out["mentions"])
    plan.update({"carried": dict(out)})
    return out


def _merge_keyword_mentions(con, batch_id, results) -> None:
    """DELIBERATELY DOES NOT COPY the incoming mentions (maintainer ruling 2026-07-29,
    option (a)) -- the post-swap re-index PRODUCES them from the article text instead.

    Ruling 2 asked that articles not yet re-indexed stay out of analytics. Its premise
    was refuted: this step used to copy the incoming corpus's mentions straight in, so a
    merged article was ALREADY fully in analytics before any re-index -- the re-index was
    a refresh, not an admission gate. The chosen fix is structural rather than a flag:
    with the derived rows never copied, "not yet re-indexed" simply MEANS "has no
    mentions", which every analytics path already honours by construction (no gate, no
    per-article flag, no join added to the fifteen mention-aggregating paths, and none of
    the documented SQLCipher codec trap that join would have walked into).

    Three things fall out of it, all wanted:
      * the merge stops writing the largest table in the artifact (~10M rows for a
        50k-article backup), which is the single biggest write in a large import;
      * the re-index stops rewriting rows it was about to replace anyway;
      * the keyword-counter drift is fixed BY CONSTRUCTION -- counters could never absorb
        a merged corpus (the INSERT omitted the counter columns under a NOT EXISTS that
        never updated), and the re-index then read `old_contrib` from the live rows, which
        after a merge WERE the imported rows, so it subtracted a contribution never added.

    THE COST, stated honestly and guarded: an imported article now has NO keywords rather
    than STALE keywords until the re-index reaches it. That trades a bounded staleness for
    an UNBOUNDED invisibility if the re-index can be lost, which is why the batch carries a
    durable re-index state (see ``mark_reindex_complete`` / ``pending_reindex_batches``) and
    the backlog is surfaced rather than forgotten.

    The count of what was NOT copied is reported, so the deferral is quantified in the
    restore report rather than merely asserted -- a domain silently reporting 0/0/0 would
    be indistinguishable from an empty artifact.
    """
    r = DomainResult()
    # One bare table count (no join): the previous three heavy join queries + the 10M-row
    # INSERT are exactly what this step no longer does, so paying for them to describe the
    # skip would defeat its purpose.
    total = _count(con, "SELECT COUNT(*) FROM inc.keyword_mentions")
    # R24 (2026-09-22): the ONE exception. An article whose engine stamp and inputs match
    # this corpus has its rows carried by `_carry_derived_rows` -- untracked, and never
    # for an article the plan did not verify.
    carried = _carry_derived_rows(con, batch_id, results)
    r.new = carried["mentions"]
    r.deferred = max(0, total - carried["mentions"])
    base_note = (
        "not copied by design: the post-swap re-index recomputes these from the article "
        "text with the CURRENT extraction engine (maintainer ruling 2026-07-29). Until it "
        "reaches an article, that article has no keywords and is absent from keyword "
        "analytics -- see the restore report's reindex section for the backlog."
    )
    if carried["keyword_articles"]:
        r.note = (
            f"carried for {carried['keyword_articles']} article(s) whose engine stamp and inputs "
            "match this corpus, so a re-index would reproduce them exactly (R24); the rest "
            + base_note
        )
    else:
        r.note = base_note
    results["keyword_mentions"] = r
    for table, key in (("article_mentioned_places", "places"), ("article_entities", "entities")):
        d = DomainResult()
        d.new = carried[key]
        d.deferred = max(0, _count(con, f"SELECT COUNT(*) FROM inc.{table}") - carried[key])  # noqa: S608  # nosec B608 # module-local literal table names
        if carried["www_articles"]:
            d.note = (
                f"carried for {carried['www_articles']} article(s) whose places-and-entities stamp names this machine's engine for them "
                "and whose inputs match (R24, R415); the rest are rebuilt by the post-swap re-index, like the mentions"
            )
        else:
            d.note = (
                "none carried (the carry report says why: reason, www_reason or its refusals); the post-swap re-index rebuilds "
                "these from the article text, like the mentions"
            )
        results[table] = d


def _merge_curation(con, batch_id, results) -> None:
    """User curation: local ALWAYS wins; incoming-new inserted."""
    r = DomainResult()
    r.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.keyword_family_overrides i WHERE EXISTS"
        " (SELECT 1 FROM keyword_family_overrides m WHERE m.normalized_term = i.normalized_term)",
    )
    r.new = _insert_tracked(
        con, batch_id, "keyword_family_overrides",
        "INSERT INTO main.keyword_family_overrides (normalized_term, family_key, canonical_label,"
        " kind, created_at)"
        " SELECT i.normalized_term, i.family_key, i.canonical_label, i.kind, i.created_at"
        " FROM inc.keyword_family_overrides i"
        " WHERE NOT EXISTS (SELECT 1 FROM keyword_family_overrides m"
        "  WHERE m.normalized_term = i.normalized_term)",
    )
    results["keyword_family_overrides"] = r

    s = DomainResult()
    s.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.keyword_supergroups i WHERE EXISTS"
        " (SELECT 1 FROM keyword_supergroups m WHERE m.name = i.name)",
    )
    s.new = _insert_tracked(
        con, batch_id, "keyword_supergroups",
        "INSERT INTO main.keyword_supergroups (name, color, created_at)"
        " SELECT i.name, i.color, i.created_at FROM inc.keyword_supergroups i"
        " WHERE NOT EXISTS (SELECT 1 FROM keyword_supergroups m WHERE m.name = i.name)",
    )
    _build_map(
        con, "map_sg",
        "SELECT i.id, m.id FROM inc.keyword_supergroups i"
        " JOIN keyword_supergroups m ON m.name = i.name",
    )
    s.new += _insert_tracked(
        con, batch_id, "keyword_supergroup_members",
        # `ring_id` added 2026-08-03 (the AST column diff), and it is the subtlest of the
        # fourteen: it is not data ABOUT the member, it is the marker of WHICH KIND of
        # member this is. Its own migration records "NULL ring_id = a plain family member"
        # as the pre-existing meaning, so a dropped ring id does not arrive as missing --
        # it arrives as a different, entirely legal member kind. `_supergroup_totals` then
        # takes the family branch and the super-group silently stops spanning languages,
        # which is the one capability the super-ring model exists to provide.
        "INSERT INTO main.keyword_supergroup_members (supergroup_id, normalized_term, ring_id,"
        " created_at)"
        " SELECT mg.new, i.normalized_term, i.ring_id, i.created_at"
        " FROM inc.keyword_supergroup_members i JOIN temp.map_sg mg ON mg.old = i.supergroup_id"
        " WHERE NOT EXISTS (SELECT 1 FROM keyword_supergroup_members m"
        "  WHERE m.supergroup_id = mg.new AND m.normalized_term = i.normalized_term)",
    )
    results["keyword_supergroups"] = s


def _merge_external_link_graph(con, batch_id, results) -> None:
    r = DomainResult()
    r.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.external_sources i WHERE EXISTS"
        " (SELECT 1 FROM external_sources m WHERE m.domain = i.domain)",
    )
    r.new = _insert_tracked(
        con, batch_id, "external_sources",
        "INSERT INTO main.external_sources (domain, name, url, source_type, credibility_score,"  # nosec B608 # column names are this file's own; the country expression is built by country_codes from fixed names
        " political_bias, country, language, description, founded_year, alexa_rank,"
        " social_media_followers, is_verified, last_verified_at, created_at, updated_at,"
        # 2026-08-03 (the AST column diff): `discovered_via` IS the Q4a ruling -- which
        # channel found this domain. It ended the table's dormancy, and a merged row with
        # it NULL is indistinguishable from one nothing ever discovered.
        " discovered_via)"
        " SELECT i.domain, i.name, i.url, i.source_type, i.credibility_score,"
        f" i.political_bias, {_cc(con, 'external_sources', 'country')}, i.language, i.description, i.founded_year,"
        " i.alexa_rank, i.social_media_followers, i.is_verified, i.last_verified_at,"
        " i.created_at, i.updated_at, i.discovered_via FROM inc.external_sources i"
        " WHERE NOT EXISTS (SELECT 1 FROM external_sources m WHERE m.domain = i.domain)",
    )
    _build_map(
        con, "map_ext",
        "SELECT i.id, m.id FROM inc.external_sources i"
        " JOIN external_sources m ON m.domain = i.domain",
    )
    results["external_sources"] = r

    sa = DomainResult()
    sa.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.source_articles i WHERE EXISTS"
        " (SELECT 1 FROM source_articles m WHERE m.url = i.url)",
    )
    sa.new = _insert_tracked(
        con, batch_id, "source_articles",
        "INSERT INTO main.source_articles (source_id, url, title, published_at, author, summary,"
        " content_hash, word_count, sentiment_score, is_accessible, last_accessed_at,"
        " created_at, updated_at)"
        " SELECT me.new, i.url, i.title, i.published_at, i.author, i.summary,"
        " i.content_hash, i.word_count, i.sentiment_score, i.is_accessible,"
        " i.last_accessed_at, i.created_at, i.updated_at"
        " FROM inc.source_articles i LEFT JOIN temp.map_ext me ON me.old = i.source_id"
        " WHERE NOT EXISTS (SELECT 1 FROM source_articles m WHERE m.url = i.url)"
        " AND NOT EXISTS (SELECT 1 FROM source_articles m2 WHERE m2.content_hash = i.content_hash)",
    )
    _build_map(
        con, "map_srcart",
        "SELECT i.id, m.id FROM inc.source_articles i JOIN source_articles m ON m.url = i.url",
    )
    results["source_articles"] = sa

    li = DomainResult()
    link_key = (
        "t.article_id = ma.new AND t.url = i.url"
        " AND COALESCE(t.position,-1) = COALESCE(i.position,-1)"
    )
    li.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.article_links i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " JOIN temp.map_articles ma ON ma.old = i.article_id"
        f" WHERE EXISTS (SELECT 1 FROM article_links t WHERE {link_key})",
    )
    # `article_links` carries NO unique constraint at all (a URL can legitimately
    # repeat at different positions in the same article, so a hard schema
    # constraint isn't the right fix here -- unlike keywords/commodity_prices,
    # there is no single "real" identity to enforce). The merge's own dedup key
    # above IS the intended identity for restore purposes though, so an incoming
    # corpus carrying two rows for the exact same (article, url, position) would
    # otherwise insert both (audit 2026-07-16, following the keyword_mentions
    # collapse fix). The `rep` join keeps only the lowest incoming id per group.
    # Materialised once (see _materialise_rep): this step is windowed, and
    # article_links is corpus-proportional -- roughly one row per outbound link
    # per article, so millions on any real corpus.
    _materialise_rep(
        con, "rep_links",
        "SELECT MIN(id) FROM inc.article_links"
        " GROUP BY article_id, url, COALESCE(position,-1)",
    )
    li.new = _insert_tracked(
        con, batch_id, "article_links",
        "INSERT INTO main.article_links (article_id, url, normalized_url, link_text, position,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " link_type, classification, external_source_id, source_article_id, is_followable,"
        " is_working, last_checked_at, redirect_url, http_status, created_at, updated_at)"
        " SELECT ma.new, i.url, i.normalized_url, i.link_text, i.position,"
        " i.link_type, i.classification, me.new, msa.new, i.is_followable,"
        " i.is_working, i.last_checked_at, i.redirect_url, i.http_status, i.created_at,"
        " i.updated_at"
        " FROM inc.article_links i"
        " JOIN temp.map_articles ma ON ma.old = i.article_id"
        " LEFT JOIN temp.map_ext me ON me.old = i.external_source_id"
        " LEFT JOIN temp.map_srcart msa ON msa.old = i.source_article_id"
        f" JOIN {_rep_schema(con)}.rep_links rep ON rep.rep_id = i.id"
        f" WHERE NOT EXISTS (SELECT 1 FROM article_links t WHERE {link_key})"
        + _WINDOW_MARK,
        src="article_links",
    )
    results["article_links"] = li

    rel = DomainResult()
    rel_key = (
        "t.article_id = ma.new AND COALESCE(t.source_id,-1) = COALESCE(me.new,-1)"
        " AND COALESCE(t.relationship_type,'') = COALESCE(i.relationship_type,'')"
    )
    rel.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.article_source_relationships i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " JOIN temp.map_articles ma ON ma.old = i.article_id"
        " LEFT JOIN temp.map_ext me ON me.old = i.source_id"
        f" WHERE EXISTS (SELECT 1 FROM article_source_relationships t WHERE {rel_key})",
    )
    # Same rationale as article_links above: no schema-level uniqueness, so collapse
    # incoming-internal duplicates on the merge's own identity key before inserting.
    # Materialised once, for the same reason -- this step is windowed too.
    _materialise_rep(
        con, "rep_asr",
        "SELECT MIN(id) FROM inc.article_source_relationships"
        " GROUP BY article_id, COALESCE(source_id,-1), COALESCE(relationship_type,'')",
    )
    rel.new = _insert_tracked(
        con, batch_id, "article_source_relationships",
        "INSERT INTO main.article_source_relationships (article_id, source_id, source_article_id,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " link_id, relationship_type, time_delta_days, is_temporal_anomaly, confidence_score,"
        " notes, created_at, updated_at)"
        " SELECT ma.new, me.new, msa.new, NULL, i.relationship_type, i.time_delta_days,"
        " i.is_temporal_anomaly, i.confidence_score, i.notes, i.created_at, i.updated_at"
        " FROM inc.article_source_relationships i"
        " JOIN temp.map_articles ma ON ma.old = i.article_id"
        " LEFT JOIN temp.map_ext me ON me.old = i.source_id"
        " LEFT JOIN temp.map_srcart msa ON msa.old = i.source_article_id"
        f" JOIN {_rep_schema(con)}.rep_asr rep ON rep.rep_id = i.id"
        f" WHERE NOT EXISTS (SELECT 1 FROM article_source_relationships t WHERE {rel_key})"
        + _WINDOW_MARK,
        src="article_source_relationships",
    )
    results["article_source_relationships"] = rel


def _capture_alternates(
    con: sqlite3.Connection, batch_id: int, table: str, *, joins: str, key: str,
    identity: list[tuple[str, str]], differs: list[str], shown: list[str],
) -> int:
    """Keep the OTHER value when a restore brings a different one for a deduced item (R61).

    Runs BEFORE the table's own INSERT, over the incoming rows whose item this corpus already
    has (``key``, a condition over the incoming row ``i`` and a local row ``t``) and for which
    no local row holds the same ``differs`` values. The local rows are left exactly as they
    are; the imported values go to ``metadata_alternates`` with an ``oo.prov/1`` tag.

    Returns how many incoming rows contradict a local item, recorded now or on an earlier
    restore of the same backup. The caller reports that as ``conflict`` and takes it out of
    ``duplicate``, so the two stay disjoint like every other domain's.

    ``identity`` names the item by its natural key so the pointer survives a later restore (an
    article by its hash, never its local id). ``fields`` stores every ``shown`` field of the
    imported row; only ``differs`` decides whether a row is a contradiction at all -- two
    machines that extracted the same date with a different snippet do not contradict, one that
    confirmed it and one that did not, do. A re-import of the same backup records nothing new."""
    from src.backup.provenance import ALTERNATE_SPECS, producer_tag_sql

    if not _local_has_table(con, "metadata_alternates") or not _local_has_table(con, table):
        return 0
    arrived = _q(
        con, "SELECT origin_fingerprint, imported_at, app_version FROM merge_batches WHERE id = ?",
        (batch_id,),
    )
    origin, at, version = arrived[0] if arrived else ("unsigned", None, None)
    from src.backup.country_codes import COUNTRY_COLUMNS

    def _col(n: str) -> str:  # a country column is read as step 1 converted it (row 439)
        return _cc(con, table, n) if n in COUNTRY_COLUMNS.get(table, ()) else f"i.{n}"

    ident = ", ".join(f"'{n}', {expr}" for n, expr in identity)
    fields = ", ".join(f"'{n}', {_col(n)}" for n in shown)
    tag = producer_tag_sql(
        table, "i", origin=":origin", batch=":batch", at=":at", app_version=":version"
    )
    same = " AND ".join(f"t.{c} IS {_col(c)}" for c in differs)
    tbl = _ident(table)
    # A contradiction is "this corpus has the item, and NONE of its rows says what the backup
    # says". Some of these tables have no unique constraint and a local pass appends a row on
    # every run, so "some local row differs" would report the backup's value as foreign when
    # the corpus already holds it in a sibling row.
    where = (
        f" FROM inc.{tbl} i {joins}"  # nosec B608 # joins/key/differs are module literals from this file's own callers and tbl is _ident-quoted; no request, user or file value reaches them
        f" WHERE EXISTS (SELECT 1 FROM main.{tbl} t WHERE {key})"
        f" AND NOT EXISTS (SELECT 1 FROM main.{tbl} t WHERE {key} AND {same})"
    )
    contradicting = int(_q(con, "SELECT COUNT(*)" + where)[0][0])  # nosec B608 # identifiers come from the app's OWN fixed schema maps, never input
    if not contradicting:
        return 0
    # The same record is kept already when its identity text is the same one -- and, for a law item, when an alternate of this origin and
    # field set is kept for the very row this one contradicts: a carried law alternate keeps the jurisdiction spelling its document had
    # when it was recorded (``_merge_metadata_alternates``), the capture writes the store's own, so the text of one record differs
    # between the two and only the row is common to both.
    kept_for_row = ""
    is_law = ALTERNATE_SPECS.get(table, {}).get("scope") == "law"
    # Row 345: a batch with no verified key is stored "unsigned" (before row 345, also for a signature
    # that did not match) or "bad-signature" (since). For the "already recorded" checks the two are one
    # origin, so re-importing a backup merged before row 345 does not capture its differences again.
    # They are never grouped with a real key: the match below is on these two literals only.
    def _same_origin(alias: str) -> str:
        if origin in ("unsigned", "bad-signature"):
            return f"{alias}.origin IN ('unsigned', 'bad-signature')"
        return f"{alias}.origin = :origin"

    try:
        if is_law:
            # The kept ones are copied once to an indexed temp table, so a restore does not scan every kept alternate per incoming row.
            con.execute("DROP TABLE IF EXISTS temp.alt_kept")
            con.execute("CREATE TEMP TABLE alt_kept (origin TEXT, fields TEXT, local_row_id INTEGER)")
            con.execute(
                "INSERT INTO temp.alt_kept SELECT origin, fields, local_row_id FROM main.metadata_alternates"
                " WHERE table_name = ? AND local_row_id IS NOT NULL",
                (table,),
            )
            con.execute("CREATE INDEX temp.alt_kept_row ON alt_kept (local_row_id)")
            kept_for_row = (
                " AND NOT EXISTS (SELECT 1 FROM temp.alt_kept k"  # nosec B608 # as above
                f"  WHERE k.local_row_id = (SELECT MIN(t.rowid) FROM main.{tbl} t WHERE {key})"
                f"  AND {_same_origin('k')} AND k.fields = json_object({fields}))"
            )
        # GROUP BY the recorded identity: two incoming rows can collapse onto one local item
        # (map_articles), and NOT EXISTS below cannot see rows this same statement inserts.
        con.execute(
            "INSERT INTO main.metadata_alternates (batch_id, table_name, identity, local_row_id, fields,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps, never input
            " provenance, origin, status, created_at)"
            f" SELECT :batch, :table, json_object({ident}),"
            f" (SELECT MIN(t.rowid) FROM main.{tbl} t WHERE {key}), json_object({fields}), {tag},"
            " :origin, 'pending', :now"
            f"{where}"
            " AND NOT EXISTS (SELECT 1 FROM metadata_alternates x"
            f"  WHERE x.table_name = :table AND {_same_origin('x')}"
            f"  AND x.identity = json_object({ident}) AND x.fields = json_object({fields}))"
            f"{kept_for_row}"
            f" GROUP BY json_object({ident}), json_object({fields})",
            {
                "batch": batch_id, "table": table, "origin": origin, "at": at, "version": version,
                "now": datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds"),
            },
        )
    finally:
        if is_law:
            con.execute("DROP TABLE IF EXISTS temp.alt_kept")
    return contradicting


def _alt_fields(table: str) -> dict:
    from src.backup.provenance import ALTERNATE_SPECS

    spec = ALTERNATE_SPECS[table]
    return {"differs": spec["differs"], "shown": spec["shown"]}


def _queued_for_screening(session: Any, batches: list[int]) -> set[int] | None:
    """The ids of the articles these batches added that are queued for the background screening (R830), or None when the
    corpus has no queue (a store never migrated), in which case the restore screens them in its own window as before. Never
    raises into the restore: an unreadable queue is None too, so the old path runs."""
    from sqlalchemy import bindparam
    from sqlalchemy import text as _text

    try:
        return {
            int(r[0])
            for r in session.execute(
                _text(
                    "SELECT article_id FROM screening_pending WHERE article_id IN"
                    " (SELECT row_id FROM merged_rows WHERE batch_id IN :bs AND table_name = 'articles')"
                ).bindparams(bindparam("bs", expanding=True)),
                {"bs": batches},
            )
        }
    except Exception:  # noqa: BLE001 - no queue: the restore screens in its own window
        session.rollback()
        return None


def _not_stamped(ids: list[int], session: Any) -> list[int]:
    """Those of ``ids`` not already quarantined (the ones an import stamps on the way in need no screening)."""
    from sqlalchemy import bindparam
    from sqlalchemy import text as _text

    if not ids:
        return []
    stamped: set[int] = set()
    for i in range(0, len(ids), 900):
        stamped.update(
            int(r[0])
            for r in session.execute(
                _text("SELECT id FROM articles WHERE quarantined IS 1 AND id IN :ids").bindparams(
                    bindparam("ids", expanding=True)
                ),
                {"ids": ids[i : i + 900]},
            )
        )
    return [i for i in ids if i not in stamped]


def _local_has_table(con: sqlite3.Connection, name: str) -> bool:
    return bool(
        con.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
    )


def _merge_article_derivations(con, batch_id, results) -> None:
    an = DomainResult()
    an_key = (
        "t.article_id = ma.new AND t.kind = i.kind AND t.model = i.model"
        " AND COALESCE(t.prompt_version,'') = COALESCE(i.prompt_version,'')"
    )
    an.conflict = _capture_alternates(
        con, batch_id, "article_analyses", key=an_key,
        joins=" JOIN temp.map_articles ma ON ma.old = i.article_id JOIN articles a ON a.id = ma.new",
        identity=[("article_hash", "a.hash"), ("kind", "i.kind"), ("model", "i.model"),
                  ("prompt_version", "i.prompt_version")],
        **_alt_fields("article_analyses"),
    )
    an.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.article_analyses i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " JOIN temp.map_articles ma ON ma.old = i.article_id"
        f" WHERE EXISTS (SELECT 1 FROM article_analyses t WHERE {an_key})",
    )
    an.new = _insert_tracked(
        con, batch_id, "article_analyses",
        # `prompt_text` added 2026-08-03 (the AST column diff): the verbatim prompt is the
        # provenance of an AI output. `prompt_version` alone is a label -- it says which
        # revision, not what was actually asked -- so no AI text should be shown without it.
        "INSERT INTO main.article_analyses (article_id, kind, result, model, prompt_version,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " prompt_text, created_at)"
        " SELECT ma.new, i.kind, i.result, i.model, i.prompt_version, i.prompt_text,"
        " i.created_at"
        " FROM inc.article_analyses i JOIN temp.map_articles ma ON ma.old = i.article_id"
        f" WHERE NOT EXISTS (SELECT 1 FROM article_analyses t WHERE {an_key})",
    )
    an.duplicate = max(0, an.duplicate - an.conflict)
    results["article_analyses"] = an

    md = DomainResult()
    # The dedup key MUST match the real UNIQUE constraint
    # (uq_amd_article_date = article_id, mentioned_on, precision). The old key used
    # `snippet` instead of `precision`, so an incoming row with the same date+precision
    # but a different snippet passed this NOT-EXISTS guard and then violated the unique
    # constraint -> "UNIQUE constraint failed: article_mentioned_dates.article_id,
    # mentioned_on, precision" on restore (P0-2, field test 2026-06-22; the maintainer's
    # own backup failed to preview). Match the constraint exactly.
    md_key = (
        "t.article_id = ma.new AND t.mentioned_on = i.mentioned_on"
        " AND t.precision = i.precision"
    )
    md.conflict = _capture_alternates(
        con, batch_id, "article_mentioned_dates", key=md_key,
        joins=" JOIN temp.map_articles ma ON ma.old = i.article_id JOIN articles a ON a.id = ma.new",
        identity=[("article_hash", "a.hash"), ("mentioned_on", "i.mentioned_on"),
                  ("precision", "i.precision")],
        **_alt_fields("article_mentioned_dates"),
    )
    md.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.article_mentioned_dates i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " JOIN temp.map_articles ma ON ma.old = i.article_id"
        f" WHERE EXISTS (SELECT 1 FROM article_mentioned_dates t WHERE {md_key})",
    )
    # INSERT OR IGNORE is belt-and-braces: even if the INCOMING corpus itself carries
    # duplicate (article, date, precision) rows (an old backup predating the unique
    # constraint), or two map to the same local id, the second is silently skipped
    # rather than aborting the whole restore. _insert_tracked counts only rows that
    # actually landed (rowid watermark), so an ignored row is correctly not counted.
    md.new = _insert_tracked(
        con, batch_id, "article_mentioned_dates",
        "INSERT OR IGNORE INTO main.article_mentioned_dates (article_id, mentioned_on, precision,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " snippet, confidence, extractor, status, created_at)"
        " SELECT ma.new, i.mentioned_on, i.precision, i.snippet, i.confidence, i.extractor,"
        " i.status, i.created_at"
        " FROM inc.article_mentioned_dates i JOIN temp.map_articles ma ON ma.old = i.article_id"
        f" WHERE NOT EXISTS (SELECT 1 FROM article_mentioned_dates t WHERE {md_key})"
        + _WINDOW_MARK,
        src="article_mentioned_dates",
    )
    md.duplicate = max(0, md.duplicate - md.conflict)
    results["article_mentioned_dates"] = md


def _merge_wiki(con, batch_id, results) -> None:
    r = DomainResult()
    r.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.wiki_pages i WHERE EXISTS"
        " (SELECT 1 FROM wiki_pages m WHERE m.wiki = i.wiki AND m.title = i.title)",
    )
    r.new = _insert_tracked(
        con, batch_id, "wiki_pages",
        "INSERT INTO main.wiki_pages (wiki, title, pageid, watched, category, baseline_revid,"
        " baseline_text, last_revid, last_checked_at, missing, wiki_categories, created_at,"
        # 2026-08-03 (the AST column diff): the living-source payload. `baseline_text` is
        # the FIRST version seen; `latest_text` is the one the reader actually shows (the
        # maintainer's "the article shown is ALWAYS the LATEST version" ruling). Dropping
        # it silently reverted every merged page to its baseline.
        " latest_text, latest_text_revid)"
        " SELECT i.wiki, i.title, i.pageid, i.watched, i.category, i.baseline_revid,"
        " i.baseline_text, i.last_revid, i.last_checked_at, i.missing, i.wiki_categories,"
        " i.created_at, i.latest_text, i.latest_text_revid FROM inc.wiki_pages i"
        " WHERE NOT EXISTS (SELECT 1 FROM wiki_pages m WHERE m.wiki = i.wiki AND m.title = i.title)",
    )
    r.samples = _new_row_samples(con, batch_id, "wiki_pages", "m.wiki || ':' || m.title")
    _build_map(
        con, "map_wiki",
        "SELECT i.id, m.id FROM inc.wiki_pages i"
        " JOIN wiki_pages m ON m.wiki = i.wiki AND m.title = i.title",
    )
    rev = DomainResult()
    rev.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.wiki_revisions i"
        " JOIN temp.map_wiki mw ON mw.old = i.page_id"
        " WHERE EXISTS (SELECT 1 FROM wiki_revisions t"
        "  WHERE t.page_id = mw.new AND t.revid = i.revid)",
    )
    rev.new = _insert_tracked(
        con, batch_id, "wiki_revisions",
        "INSERT INTO main.wiki_revisions (page_id, revid, parent_revid, timestamp, editor,"
        " editor_anon, comment, size, delta_bytes, tags, minor, bot, diff, ores_damaging,"
        " ores_goodfaith, ores_provenance, flagged, flag_reasons, created_at,"
        # 2026-08-03 (the AST column diff): the maintainer ruled per-revision FULL TEXT
        # stored (2026-06-12) precisely BECAUSE the truncated `diff` summary cannot
        # materialise a past version locally. Dropping it on merge reinstated the exact
        # gap that ruling closed, leaving the tracked-changes history unreadable.
        " full_text)"
        " SELECT mw.new, i.revid, i.parent_revid, i.timestamp, i.editor,"
        " i.editor_anon, i.comment, i.size, i.delta_bytes, i.tags, i.minor, i.bot, i.diff,"
        " i.ores_damaging, i.ores_goodfaith, i.ores_provenance, i.flagged, i.flag_reasons,"
        " i.created_at, i.full_text"
        " FROM inc.wiki_revisions i JOIN temp.map_wiki mw ON mw.old = i.page_id"
        " WHERE NOT EXISTS (SELECT 1 FROM wiki_revisions t"
        "  WHERE t.page_id = mw.new AND t.revid = i.revid)",
    )
    results["wiki_pages"] = r
    results["wiki_revisions"] = rev


#: Law documents read from a database at a time while they are keyed (``_key_law_documents``): the rows are three short strings, so this bounds
#: the Python-side list, not the work.
_LAW_KEY_CHUNK = 5000


def _key_law_documents(con, side: str, schema: str) -> None:
    """``temp.law_key_<side>(id, jurisdiction, key, url, sib)``: every law document of ``schema`` with its jurisdiction read as a KEY
    (``law_jurisdiction_key``), indexed on (key, url); on the staged side ``sib`` marks the documents that share their identity with
    another staged document.

    The match of the law step is on the document's identity, a jurisdiction and a url, and the jurisdiction must be compared in ONE
    spelling: an install that pasted a document under ``gbr`` and one that holds the catalogue's ``uk`` (or an old backup of either)
    are the same document. SQLite cannot do that comparison with an index, so the keys are computed once, here, in Python, for both
    sides, and the statements below join them. The key is for comparing only: the INSERT copies the staged spelling (``ki.jurisdiction``, as step 1 converted it)."""
    from src.backup.country_codes import law_jurisdiction_key

    table = f"law_key_{side}"
    con.execute(f"DROP TABLE IF EXISTS temp.{table}")  # noqa: S608  `side` is a module literal ("main" or "inc")
    con.execute(f"CREATE TEMP TABLE {table} (id INTEGER PRIMARY KEY, jurisdiction TEXT, key TEXT, url TEXT, sib INTEGER NOT NULL DEFAULT 0)")  # noqa: S608  as above
    # The staged side's jurisdiction as step 1 converted it (row 439): every staged spelling below is read from here.
    juris = _cc(con, "law_documents", "jurisdiction", "d") if schema == "inc" else "d.jurisdiction"
    cur = con.execute(f"SELECT d.id, {juris}, d.url FROM {schema}.law_documents d")  # noqa: S608  # nosec B608 # `schema` is a module literal ("main" or "inc"); `juris` is fixed names
    while True:
        rows = cur.fetchmany(_LAW_KEY_CHUNK)
        if not rows:
            break
        con.executemany(
            f"INSERT INTO temp.{table} (id, jurisdiction, key, url) VALUES (?, ?, ?, ?)",  # noqa: S608  # nosec B608 # as above
            [(i, j, law_jurisdiction_key(j), u) for i, j, u in rows],
        )
    con.execute(f"CREATE INDEX temp.{table}_key_url ON {table} (key, url)")  # noqa: S608  # nosec B608 # as above
    # R753: every address a document has been tracked at. A document that moved format (its HTML
    # page to its own XML) keeps its old address in `law_format_changes.from_url`, and a backup
    # taken on either side of the move must find it there, or a restore would bring the other
    # address back as a second copy of the same act.
    alias = f"law_alias_{side}"
    con.execute(f"DROP TABLE IF EXISTS temp.{alias}")  # noqa: S608  # `side` is a module literal
    con.execute(f"CREATE TEMP TABLE {alias} (id INTEGER NOT NULL, key TEXT, url TEXT)")  # noqa: S608  # as above
    con.execute(f"INSERT INTO temp.{alias} (id, key, url) SELECT id, key, url FROM temp.{table}")  # noqa: S608  # nosec B608 # as above
    if con.execute(
        f"SELECT 1 FROM {schema}.sqlite_master WHERE type = 'table' AND name = 'law_format_changes'"  # noqa: S608  # nosec B608 # as above
    ).fetchone():
        # An address a document moved FROM is an alias only when the catalogue names that very
        # move. A backup is data from elsewhere: a history row it carries is otherwise a claim
        # that some other address is this act, and a false one would file a later, legitimate
        # restore of that other act under this one, for good. The working copy's OWN rows are
        # trusted as they stand (local wins): each was made here, by the tracker or by a merge
        # that checked it, so a pre-move backup still finds its act when the catalogue cannot be
        # read today.
        moves = _catalogue_law_moves() if side == "inc" else set()
        rows = con.execute(
            f"SELECT f.document_id, k.key, k.jurisdiction, f.from_url, f.to_url"  # noqa: S608  # nosec B608 # as above
            f" FROM {schema}.law_format_changes f JOIN temp.{table} k ON k.id = f.document_id"
        ).fetchall()
        con.executemany(
            f"INSERT INTO temp.{alias} (id, key, url) VALUES (?, ?, ?)",  # noqa: S608  # nosec B608 # as above
            [(i, key, frm) for i, key, juris, frm, to in rows if side == "main" or _is_catalogue_move(moves, juris, frm, to)],
        )
    con.execute(f"CREATE INDEX temp.{alias}_key_url ON {alias} (key, url)")  # noqa: S608  # nosec B608 # as above
    if side == "inc":
        # A SIBLING: a staged document whose identity another staged document shares (the backup itself holds one document under two
        # spellings). Such rows are matched as they always were, by the exact spelling, so that two staged rows are never mapped onto one
        # working-copy row: the children that follow a document (revisions, summaries) are unique per (document, hash) and (revision,
        # model), and two documents' worth of them cannot land on one.
        con.execute(
            "UPDATE temp.law_key_inc SET sib = 1 WHERE EXISTS (SELECT 1 FROM temp.law_key_inc o"
            " WHERE o.key = temp.law_key_inc.key AND o.url = temp.law_key_inc.url AND o.id <> temp.law_key_inc.id)"
        )


#: "The working copy already holds staged law document ``i``" (``ki`` is its row in ``temp.law_key_inc``): by the KEY of its jurisdiction, so an
#: old backup's ``gbr`` finds a pasted ``uk``; and, for a staged document that shares its identity with another staged one (a backup that
#: holds one document under two spellings), by the exact spelling, as it always was.
#: R753: a staged document is ALSO held when one of its addresses (its url, or an address it moved from) meets one of a working-copy
#: document's addresses, and no other staged document claims that working-copy document the same way. Two claimants map nowhere by
#: this route (each falls back to the exact match above, or is inserted), because two documents' children must never meet on one row.
#: The competitors are EVERY staged document that reaches that working-copy row by any route: another address claimant, and any staged
#: document that matches it by key and url (a sibling included, which ``law_alias_pair`` leaves out).
_LAW_MOVED_UNIQUE_P = (
    "NOT EXISTS (SELECT 1 FROM temp.law_alias_pair q WHERE q.main_id = p.main_id AND q.inc_id <> p.inc_id)"
    " AND NOT EXISTS (SELECT 1 FROM temp.law_key_inc k2 JOIN temp.law_key_main km2 ON km2.key = k2.key AND km2.url = k2.url"
    "  WHERE km2.id = p.main_id AND k2.id <> p.inc_id)"
)
_LAW_MOVED_UNIQUE = "EXISTS (SELECT 1 FROM temp.law_alias_pair p WHERE p.inc_id = i.id AND " + _LAW_MOVED_UNIQUE_P + ")"  # nosec B608 # module literals only: fixed table names, no request, user or file value


def _catalogue_law_moves() -> set[tuple[str, str, str]]:
    """``(jurisdiction, from_url, to_url)`` for every move the law catalogue names (R753). Empty -- no move is trusted -- when it
    cannot be read: the merge then maps and copies exactly as it did before moves existed."""
    try:
        from src.law.catalog import format_move_targets, load_legal_catalog

        return {(j, frm, to) for (j, frm), to in format_move_targets(load_legal_catalog()).items()}
    except Exception as exc:  # noqa: BLE001 - a catalogue problem must never break a restore
        log_failure(_LOG, "merge: law catalogue unreadable; no format move is trusted", exc, level=logging.WARNING)
        return set()


def _is_catalogue_move(moves: set[tuple[str, str, str]], jurisdiction, from_url, to_url) -> bool:
    from src.law.catalog import law_jurisdiction

    return (law_jurisdiction(jurisdiction), from_url, to_url) in moves


_LAW_HELD = (
    "((ki.sib = 0 AND (EXISTS (SELECT 1 FROM temp.law_key_main km WHERE km.key = ki.key AND km.url = i.url) OR " + _LAW_MOVED_UNIQUE + "))"  # nosec B608 # module literals only: fixed table names, no request, user or file value
    " OR (ki.sib = 1 AND EXISTS (SELECT 1 FROM main.law_documents m WHERE m.jurisdiction = ki.jurisdiction AND m.url = i.url)))"
)


def _pair_law_addresses(con) -> None:
    """``temp.law_alias_pair(inc_id, main_id)``: a staged document and a working-copy document that share an address (R753).

    Built from the two ``temp.law_alias_<side>`` tables :func:`_key_law_documents` leaves behind; sibling staged documents (see
    there) are left out, because they are matched by their exact spelling only."""
    con.execute("DROP TABLE IF EXISTS temp.law_alias_pair")
    con.execute("CREATE TEMP TABLE law_alias_pair (inc_id INTEGER NOT NULL, main_id INTEGER NOT NULL)")
    con.execute(
        "INSERT INTO temp.law_alias_pair (inc_id, main_id) SELECT DISTINCT ai.id, am.id"
        " FROM temp.law_alias_inc ai JOIN temp.law_alias_main am ON am.key = ai.key AND am.url = ai.url"
        " JOIN temp.law_key_inc ki ON ki.id = ai.id WHERE ki.sib = 0"
    )
    con.execute("CREATE INDEX temp.law_alias_pair_inc ON law_alias_pair (inc_id)")
    con.execute("CREATE INDEX temp.law_alias_pair_main ON law_alias_pair (main_id)")


def _merge_law(con, batch_id, results) -> None:
    r = DomainResult()
    _key_law_documents(con, "main", "main")
    _key_law_documents(con, "inc", "inc")
    _pair_law_addresses(con)
    r.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.law_documents i JOIN temp.law_key_inc ki ON ki.id = i.id WHERE " + _LAW_HELD,  # nosec B608 # _LAW_HELD is a module constant (a WHERE fragment of this file's own table names); no request, user or file value reaches the statement
    )
    r.new = _insert_tracked(
        con, batch_id, "law_documents",
        "INSERT INTO main.law_documents (jurisdiction, title, url, official_url, category,"  # nosec B608 # as above: _LAW_HELD is a module constant, the columns are this file's own
        " consolidated, watched, baseline_text, baseline_hash, last_hash, last_size,"
        " last_checked_at, last_status, created_at,"
        # 2026-08-03 (the AST column diff). `language` is the LANGUAGE OF THE LAW, which
        # is not the country's spoken language -- Cambodian law published in French is
        # the case the law-sources acquisition contract was written around. It reaches
        # `index_article`, so dropping it hands French text to the keyword engine as
        # unknown-language and the stoplist/segmenter path degrades with no error.
        # `latest_text` is the law side of the same living-source payload as wiki above.
        # 2026-09-18 (Q917, the law L0 dates): `enacted_on` is when the legislature made
        # the document, read from the document itself. Dropping it on a merge would hand
        # the reader back the defect Q917 was ruled to close -- a statute whose only date
        # is the day somebody's instance captured it.
        # 2026-09-18 (brief S04-10 S2): `lane_key` is the STABLE link to this document's
        # row in `law.db` -- its identity group, its translation provenance and its
        # licence. It is carried VERBATIM, which is the whole reason it is a minted
        # string rather than a row id: this very INSERT renumbers `law_documents`, so an
        # integer link would arrive pointing at whatever row inherited its number, and
        # the reader would show one law's licence under another law's title.
        " country, language, latest_text, latest_text_revid, enacted_on, lane_key)"
        " SELECT ki.jurisdiction, i.title, i.url, i.official_url, i.category,"
        " i.consolidated, i.watched, i.baseline_text, i.baseline_hash, i.last_hash,"
        " i.last_size, i.last_checked_at, i.last_status, i.created_at,"
        + _cc(con, "law_documents", "country") + ", i.language, i.latest_text, i.latest_text_revid, i.enacted_on,"
        " i.lane_key"
        " FROM inc.law_documents i JOIN temp.law_key_inc ki ON ki.id = i.id"
        " WHERE NOT " + _LAW_HELD,
    )
    # The documents just inserted are on the working copy now: key it again, so the map finds them too. A staged document is
    # mapped to the working copy's row for the same identity; where that copy holds the identity under two spellings (a row an
    # old route stored and the catalogue's, which the unique index lets sit side by side), the one spelled as the staged
    # document is, and otherwise the oldest, is the home: the same row an exact match found, whenever one existed. A SIBLING (see
    # ``_key_law_documents``) always has a row spelled exactly like it by now (held by the exact match, or inserted just above), so it
    # goes there, and the map stays one-to-one: no two staged documents share a home, and no two documents' children meet on one row.
    # Written as the exact spelling's lowest id, else the key's lowest id, and NOT as ``ORDER BY <exact> DESC, id LIMIT 1``: SQLite 3.45.1
    # (Ubuntu 24.04, what CI runs) answers "no such column" for an outer column named in a subquery's ORDER BY, and 3.53 accepts it.
    _key_law_documents(con, "main", "main")
    _pair_law_addresses(con)
    # The third choice is R753's: a document met through an address it (or the working copy's document) moved from, claimed by no
    # other staged document -- the same test ``_LAW_HELD`` used, so a document counted as held always has a home here.
    _build_map(
        con, "map_law",
        "SELECT id, home FROM ("  # nosec B608 # module literals only: fixed table names, no request, user or file value
        " SELECT i.id AS id, COALESCE("
        "  (SELECT MIN(km.id) FROM temp.law_key_main km"
        "   WHERE km.key = ki.key AND km.url = i.url AND km.jurisdiction = ki.jurisdiction),"
        "  (SELECT MIN(km.id) FROM temp.law_key_main km WHERE km.key = ki.key AND km.url = i.url),"
        "  CASE WHEN ki.sib = 0 THEN (SELECT MIN(p.main_id) FROM temp.law_alias_pair p WHERE p.inc_id = i.id"
        "   AND " + _LAW_MOVED_UNIQUE_P + ") END) AS home"
        " FROM inc.law_documents i JOIN temp.law_key_inc ki ON ki.id = i.id) WHERE home IS NOT NULL",
    )
    rev = DomainResult()
    rev.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.law_revisions i JOIN temp.map_law ml ON ml.old = i.document_id"
        " WHERE EXISTS (SELECT 1 FROM law_revisions t"
        "  WHERE t.document_id = ml.new AND t.content_hash = i.content_hash)",
    )
    rev.new = _insert_tracked(
        con, batch_id, "law_revisions",
        "INSERT INTO main.law_revisions (document_id, observed_at, content_hash, size, delta_bytes,"
        " diff, flagged, flag_reasons, created_at,"
        # 2026-08-03 (the AST column diff): as wiki_revisions above -- the stored full
        # text is what makes a past version of a law readable at all.
        # 2026-09-18 (Q917): `valid_on` is the point in time this version's text
        # represents, and `diff_basis` says which anchor its `diff`/`delta_bytes` were
        # measured against. Dropping the basis is the worse half: the figures arrive
        # looking exactly like the neighbouring rows' while meaning a different thing,
        # which is the one-key-two-meanings defect the column exists to prevent.
        # `diff_base_revision_id` is a LOCAL id and is remapped by its own UPDATE below --
        # copying it verbatim would point at whatever row happens to hold that id here.
        # 2026-09-18 (brief S04-10 S2): `valid_on_dating` says HOW `valid_on` was
        # determined, and travels with it for the same reason it lives on this table
        # rather than in `law.db` -- a date that arrives without its method is a capture
        # date a reader will take for a consolidation date. `lane_key` is the stable link
        # to this version's provisions, carried verbatim like the document's.
        " full_text, valid_on, diff_basis, valid_on_dating, lane_key)"
        " SELECT ml.new, i.observed_at, i.content_hash, i.size, i.delta_bytes, i.diff,"
        " i.flagged, i.flag_reasons, i.created_at, i.full_text, i.valid_on, i.diff_basis,"
        " i.valid_on_dating, i.lane_key"
        " FROM inc.law_revisions i JOIN temp.map_law ml ON ml.old = i.document_id"
        " WHERE NOT EXISTS (SELECT 1 FROM law_revisions t"
        "  WHERE t.document_id = ml.new AND t.content_hash = i.content_hash)",
    )
    results["law_documents"] = r
    results["law_revisions"] = rev

    # The AI summaries hang off a revision, so they need the revision's own id map --
    # built on the SAME key the dedup above uses, which is the only key that identifies
    # a revision across corpora (its local id certainly does not).
    _build_map(
        con, "map_law_rev",
        "SELECT i.id, t.id FROM inc.law_revisions i"
        " JOIN temp.map_law ml ON ml.old = i.document_id"
        " JOIN law_revisions t ON t.document_id = ml.new AND t.content_hash = i.content_hash",
    )
    # Row 1502: the update below asks the map by its LOCAL id, once per revision of the library; without this it read the whole map each time.
    con.execute("CREATE INDEX temp.map_law_rev_new ON map_law_rev (new)")
    # `diff_base_revision_id` is a self-reference within this table, so it is remapped
    # here rather than copied -- the same shape as `keyword_categories.parent_id`, and for
    # the same reason: an incoming local id names whatever row happens to hold it locally.
    #
    # A ROW THE MAP CANNOT RESOLVE KEEPS A NULL POINTER, AND THAT IS A STATE, NOT A GAP.
    # `map_law_rev` covers every revision the incoming corpus HELD, so a miss means the
    # incoming pointer was already dangling there. The result -- `diff_basis = 'previous'`
    # with a NULL `diff_base_revision_id` -- cannot be produced by the tracker, which sets
    # the id whenever it sets that basis, so it is unambiguously "measured against the
    # previous version, which is not in this corpus" rather than one of the other three
    # things a NULL pointer means under the other bases.
    con.execute(
        # No B608 nosec marker here, deliberately: every neighbouring marker in this file sits
        # on a statement built with an f-string, and this one is adjacent string LITERALS
        # that the parser folds into a single constant with nothing interpolated. A marker
        # bandit never reports is silently inert and prints "nosec encountered, but no
        # failed test" — clutter that teaches the next reader the wrong rule.
        "UPDATE main.law_revisions SET diff_base_revision_id = ("
        "  SELECT mr.new FROM temp.map_law_rev mr"
        "  JOIN inc.law_revisions ir ON ir.diff_base_revision_id = mr.old"
        "  JOIN temp.map_law_rev self ON self.old = ir.id"
        "  WHERE self.new = law_revisions.id"
        ") WHERE diff_base_revision_id IS NULL AND diff_basis = 'previous'"
        "  AND EXISTS (SELECT 1 FROM temp.map_law_rev s WHERE s.new = law_revisions.id)"
    )

    summ = DomainResult()
    # IDENTITY RULED 2026-08-03 (maintainer): (revision, model) -- one summary per model,
    # so two models' readings of the same legal change sit SIDE BY SIDE rather than one
    # replacing the other. Comparing two readings of one change is the point; the table is
    # small, so keeping both costs nothing. prompt_version is deliberately NOT in the key:
    # re-running the same model under a tuned prompt updates in place instead of doubling.
    summ_key = "t.revision_id = mr.new AND t.model = i.model"
    summ.conflict = _capture_alternates(
        con, batch_id, "law_revision_summaries", key=summ_key,
        joins=(" JOIN temp.map_law_rev mr ON mr.old = i.revision_id"
               " JOIN law_revisions lr ON lr.id = mr.new"
               " JOIN law_documents ld ON ld.id = lr.document_id"),
        identity=[("jurisdiction", "ld.jurisdiction"), ("document_url", "ld.url"),
                  ("revision_content_hash", "lr.content_hash"), ("model", "i.model")],
        **_alt_fields("law_revision_summaries"),
    )
    summ.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.law_revision_summaries i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " JOIN temp.map_law_rev mr ON mr.old = i.revision_id"
        f" WHERE EXISTS (SELECT 1 FROM law_revision_summaries t WHERE {summ_key})",
    )
    summ.new = _insert_tracked(
        con, batch_id, "law_revision_summaries",
        "INSERT INTO main.law_revision_summaries (revision_id, summary, model, prompt_version,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " prompt_text, created_at)"
        " SELECT mr.new, i.summary, i.model, i.prompt_version, i.prompt_text, i.created_at"
        " FROM inc.law_revision_summaries i"
        " JOIN temp.map_law_rev mr ON mr.old = i.revision_id"
        f" WHERE NOT EXISTS (SELECT 1 FROM law_revision_summaries t WHERE {summ_key})",
    )
    summ.duplicate = max(0, summ.duplicate - summ.conflict)
    results["law_revision_summaries"] = summ
    if _inc_has_table(con, "law_format_changes"):
        results["law_format_changes"] = _merge_law_format_changes(con, batch_id)


def _merge_law_format_changes(con, batch_id) -> DomainResult:
    """R753's history rows: a staged document's move from one published format to another.

    ADDITIVE, AND THE WORKING COPY'S OWN STATE DECIDES. A row is copied only when the document it
    lands on has made that same move here (its address IS the row's ``to_url``), and only once per
    (document, from_url, to_url). A row whose document is still at its old address here is
    REPORTED and not applied: applying it would record a move this copy never made, and the
    tracker would then read that row as a move made once and undone, and never make it at all.
    The document moves on its own next poll, under the same rule, and records its own row.

    ``from_latest_text_revid`` is a LOCAL revision id, so it is remapped through
    ``temp.map_law_rev`` and left NULL where the revision is not in this corpus."""
    fc = DomainResult()
    same = (
        "SELECT 1 FROM main.law_format_changes t"
        " WHERE t.document_id = ml.new AND t.from_url = i.from_url AND t.to_url = i.to_url"
    )
    base = (
        " FROM inc.law_format_changes i JOIN temp.map_law ml ON ml.old = i.document_id"  # nosec B608 # fixed table names
        " JOIN main.law_documents m ON m.id = ml.new"
    )
    fc.duplicate = _count(con, "SELECT COUNT(*)" + base + " WHERE EXISTS (" + same + ")")  # nosec B608 # module literals only
    # The same move recorded on both sides with a different XML reading: the local entry stands
    # (local wins) and the incoming one is REPORTED, never counted as a plain duplicate.
    differing = con.execute(
        "SELECT m.jurisdiction, i.from_url, i.to_url, m.url" + base  # nosec B608 # module literals only
        + " WHERE EXISTS (" + same + ") AND NOT EXISTS (" + same + " AND t.to_hash = i.to_hash) ORDER BY m.id, i.id"
    ).fetchall()
    fc.duplicate -= len(differing)
    # A move the catalogue does not name is never applied either (see ``_key_law_documents``): it is
    # reported beside the moves this copy has not made, with its own reason.
    moves = _catalogue_law_moves()
    unnamed = [
        row_id for row_id, juris, frm, to in con.execute(
            "SELECT i.id, m.jurisdiction, i.from_url, i.to_url" + base + " WHERE NOT EXISTS (" + same + ")"  # nosec B608 # module literals only
        ).fetchall()
        if not _is_catalogue_move(moves, juris, frm, to)
    ]
    con.execute("DROP TABLE IF EXISTS temp.law_fmt_unnamed")
    con.execute("CREATE TEMP TABLE law_fmt_unnamed (id INTEGER PRIMARY KEY)")
    con.executemany("INSERT INTO temp.law_fmt_unnamed (id) VALUES (?)", [(i,) for i in unnamed])
    conflicts = con.execute(
        "SELECT m.jurisdiction, i.from_url, i.to_url, m.url,"  # nosec B608 # module literals only
        " EXISTS (SELECT 1 FROM temp.law_fmt_unnamed u WHERE u.id = i.id)" + base
        + " WHERE (m.url <> i.to_url OR EXISTS (SELECT 1 FROM temp.law_fmt_unnamed u WHERE u.id = i.id))"
        " AND NOT EXISTS (" + same + ") ORDER BY m.id, i.id"
    ).fetchall()
    fc.conflict = len(conflicts) + len(differing)
    for juris, from_url, to_url, here in differing[:_SAMPLE_LIMIT]:
        fc.conflicts.append({
            "jurisdiction": juris, "from_url": from_url, "to_url": to_url, "address_here": here,
            "outcome": "not applied: this copy recorded the same move with a different text; its own entry is kept",
        })
    for juris, from_url, to_url, here, is_unnamed in conflicts[: max(0, _SAMPLE_LIMIT - len(fc.conflicts))]:
        fc.conflicts.append({
            "jurisdiction": juris, "from_url": from_url, "to_url": to_url, "address_here": here,
            "outcome": (
                "not applied: the law catalogue names no such move" if is_unnamed
                else "not applied: this copy has not made the move; it is made by its own next poll"
            ),
        })
    fc.new = _insert_tracked(
        con, batch_id, "law_format_changes",
        "INSERT INTO main.law_format_changes (document_id, changed_at, from_url, to_url, from_format, to_format,"  # nosec B608 # module literals only
        " from_hash, to_hash, from_baseline_hash, from_baseline_text, from_latest_text, from_latest_text_revid, reason)"
        " SELECT ml.new, i.changed_at, i.from_url, i.to_url, i.from_format, i.to_format, i.from_hash, i.to_hash,"
        " i.from_baseline_hash, i.from_baseline_text, i.from_latest_text,"
        " (SELECT mr.new FROM temp.map_law_rev mr WHERE mr.old = i.from_latest_text_revid), i.reason"
        + base + " WHERE m.url = i.to_url AND NOT EXISTS (" + same + ")"
        " AND NOT EXISTS (SELECT 1 FROM temp.law_fmt_unnamed u WHERE u.id = i.id)",
    )
    if fc.conflict:
        fc.note = "a move this copy has not made, or recorded differently, is reported, never applied (R753)"
    return fc


#: More watches than this in one backup were not made by a person: refused by name, before their keys are held in memory.
_WATCHES_MAX = 100_000


def _refuse_unreadable_watches(con) -> None:
    held, ids, whole = con.execute(
        "SELECT COUNT(*), COUNT(DISTINCT id), COALESCE(SUM(typeof(id) = 'integer'), 0) FROM inc.watches"
    ).fetchone()
    if held > _WATCHES_MAX:
        raise MergeError(sentence.said("the backup lists {n} watches, more than this app reads from one backup", n=sentence.judged(int(held))))
    if ids != held or whole != held:
        raise MergeError("the backup's watches do not each have a number of their own, so their history cannot be placed")


def _watch_keys(con, schema: str) -> dict[bytes, list[tuple]]:
    """Every watch of one side by name, each as (id, then its keys from the narrowest to the widest). Digests, never the texts: a backup
    is not trusted, so neither the size of what it wrote there nor bytes that are no text may stop the import."""
    def mark(*parts) -> bytes:
        h = hashlib.blake2b(digest_size=16)
        for part in parts:
            h.update(b"-" if part is None else b"%d:" % len(part) + part)
        return h.digest()

    out: dict[bytes, list[tuple]] = {}
    for wid, name, query, filters, made, threshold, window, saved_only in con.execute(
        "SELECT id, CAST(name AS BLOB), CAST(COALESCE(query,'') AS BLOB), CAST(NULLIF(filters,'') AS BLOB), CAST(created_at AS BLOB),"  # noqa: S608  # nosec B608 # ``schema`` is one of two literals
        " CAST(CAST(threshold AS NUMERIC) AS BLOB), CAST(CAST(window_days AS NUMERIC) AS BLOB), CAST(threshold AS NUMERIC) <= 0"
        f" FROM {schema}.watches ORDER BY id"
    ):
        same = (query, filters, b"saved" if saved_only else b"fires")
        out.setdefault(mark(name), []).append((wid, mark(*same, made), mark(*same, threshold, window), mark(*same)))
    return out


def _watch_homes(con) -> dict[int, int | None]:
    """Which watch here each incoming watch IS, or None when it becomes a new one. Never two incoming watches to one, never one to two.

    The name decides (the 2026-08-03 ruling below) while one watch on each side holds it. Nothing makes a name unique, though (every
    search saved with filters only is first called "Filtered search"): once either library holds SEVERAL watches of a name, the name no
    longer says which one is meant. An incoming one is then the watch of that name with its own query and filters, and one no watch here
    equals in those is a watch of its own; a saved search (threshold 0, it never fires) is never a watch that fires. Among several that
    qualify: the one made at the same time, then the one with the same threshold and window, then any not taken yet, in id order."""
    here = _watch_keys(con, "main")
    homes: dict[int, int | None] = {}
    for name, rows in _watch_keys(con, "inc").items():
        local = here.get(name, [])
        homes.update((r[0], None) for r in rows)
        if len(rows) == 1 and len(local) == 1:
            homes[rows[0][0]] = local[0][0]
            continue
        taken: set[int] = set()
        for key in (1, 2, 3):
            free: dict[bytes, list[int]] = {}
            for m in reversed(local):
                if m[0] not in taken:
                    free.setdefault(m[key], []).append(m[0])
            for r in rows:
                if homes[r[0]] is None and free.get(r[key]):
                    home = free[r[key]].pop()
                    homes[r[0]] = home
                    taken.add(home)
    return homes


def _merge_watches(con, batch_id, results) -> None:
    """The user's saved watch conditions and the history of when they fired.

    IDENTITY RULED 2026-08-03 (maintainer): a watch is identified by its NAME.

    The alternative was the condition tuple (query + threshold + window). Name won because
    a watch's name is the thing the user typed and the way they recognise it in the list,
    so the failure mode is visible and one click from fixed: rename a watch on one machine
    and a merge gives you two rows you can see and delete. Keying on the condition instead
    makes a mere window tweak produce two IDENTICAL-LOOKING rows with no way to tell them
    apart, which is the worse of the two errors.

    These are hand-authored content -- a saved condition is something the user wrote, not
    something the app can recompute -- and a fresh-install restore dropped them entirely.
    """
    _refuse_unreadable_watches(con)
    homes = _watch_homes(con)
    con.execute("DROP TABLE IF EXISTS temp.map_watches")
    con.execute('CREATE TEMP TABLE "map_watches" (old INTEGER PRIMARY KEY, new INTEGER NOT NULL)')
    con.executemany("INSERT INTO temp.map_watches (old, new) VALUES (?, ?)", [(o, n) for o, n in homes.items() if n is not None])
    w = DomainResult()
    w.duplicate = _count(con, "SELECT COUNT(*) FROM temp.map_watches")
    # Local wins, the merge's standing policy: a watch that already exists here keeps ITS
    # query/filters/threshold/window. A difference in what it searches, or in whether it fires at all, is reported rather than
    # applied; another threshold or window alone is not reported.
    other_kind = "(CAST(i.threshold AS NUMERIC) <= 0) IS NOT (m.threshold <= 0)"   # a saved search against a watch that fires
    other_filters = "COALESCE(i.filters,'') <> COALESCE(m.filters,'')"
    differs = (
        " FROM inc.watches i JOIN temp.map_watches mw ON mw.old = i.id JOIN watches m ON m.id = mw.new"
        f" WHERE COALESCE(i.query,'') <> COALESCE(m.query,'') OR {other_filters} OR {other_kind}"
    )
    for row in _q(con, "SELECT CAST(i.name AS BLOB), CAST(i.query AS BLOB), CAST(m.query AS BLOB),"  # noqa: S608  # nosec B608 # module literals only
                       f" {other_filters}, {other_kind}{differs} LIMIT {_SAMPLE_LIMIT}"):
        name, theirs, ours = (None if t is None else bytes(t).decode("utf-8", "replace") for t in row[:3])
        w.conflicts.append({"name": name, "incoming_query": theirs, "local_query": ours,
                            **{k: True for k, on in (("filters_differ", row[3]), ("kind_differs", row[4])) if on}})
    w.conflict = _count(con, "SELECT COUNT(*)" + differs)
    before = con.execute("SELECT COALESCE(MAX(id), 0) FROM main.watches").fetchone()[0]
    w.new = _insert_tracked(
        con, batch_id, "watches",
        "INSERT INTO main.watches (name, query, threshold, window_days, enabled, created_at,"
        " last_evaluated_at, last_matched_at, last_seen_ids, filters)"
        " SELECT i.name, i.query, i.threshold, i.window_days, i.enabled, i.created_at,"
        # last_seen_ids holds the INCOMING corpus's article ids and its highest is the watch's "new since" mark (row
        # 1146): meaningless against this corpus's ids, so a merged watch starts with none and counts all it matches
        " i.last_evaluated_at, i.last_matched_at, NULL, i.filters"
        " FROM inc.watches i"
        " WHERE i.id NOT IN (SELECT old FROM temp.map_watches) ORDER BY i.id",
    )
    results["watches"] = w
    # The ones just added, in the order they were added: each new row is the home of the incoming watch it came from.
    added = [r[0] for r in _q(con, f"SELECT id FROM main.watches WHERE id > {int(before)} ORDER BY id")]  # noqa: S608  # nosec B608 # an integer
    con.executemany("INSERT INTO temp.map_watches (old, new) VALUES (?, ?)",
                    list(zip(sorted(o for o, n in homes.items() if n is None), added, strict=True)))

    # Follows the watch ruling with no separate decision: once a watch has a stable
    # cross-corpus identity, a firing is identified by (that watch, when it fired).
    # ``matched_at`` is a real event timestamp, so two genuine firings of one watch are
    # never the same row, and re-importing the same backup collapses correctly.
    wm = DomainResult()
    wm_key = "t.watch_id = mw.new AND t.matched_at IS i.matched_at"
    wm.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.watch_matches i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " JOIN temp.map_watches mw ON mw.old = i.watch_id"
        f" WHERE EXISTS (SELECT 1 FROM watch_matches t WHERE {wm_key})",
    )
    wm.new = _insert_tracked(
        con, batch_id, "watch_matches",
        "INSERT INTO main.watch_matches (watch_id, matched_at, n_articles, new_articles, article_ids)"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " SELECT mw.new, i.matched_at, i.n_articles, i.new_articles, i.article_ids"
        " FROM inc.watch_matches i JOIN temp.map_watches mw ON mw.old = i.watch_id"
        f" WHERE NOT EXISTS (SELECT 1 FROM watch_matches t WHERE {wm_key})",
    )
    # NOTE on article_ids: it is a JSON list of the INCOMING corpus's article ids, carried
    # verbatim and NOT remapped. Remapping would need a per-id lookup through map_articles
    # for every historical firing, and the ids of articles the incoming corpus had but this
    # one does not cannot be resolved at all. So the count columns stay exactly true while
    # the id list is a record of what fired THERE -- which is why the UI reads the counts
    # and treats the id list as best-effort.
    results["watch_matches"] = wm


def _merge_ipcc_predictions(con, batch_id, results) -> None:
    """A person's decisions on suggested IPCC predictions (row 121, G4): carried, local wins.

    Identity is the schema's own ``uq_ipcc_prediction_sentence``, (SPM catalog key, sentence hash), the same on every
    install, so no id map is joined. A decision only the incoming corpus holds is INSERTED and recorded in ``merged_rows``
    (the restore's provenance). Where both hold the sentence, the local decision stays, as everywhere else in
    the merge; a different incoming decision is COUNTED as a conflict and sampled, never applied.
    """
    d = DomainResult()
    if not _inc_has_table(con, "ipcc_predictions"):
        results["ipcc_predictions"] = d  # a backup written before the table existed carries none
        return
    key = "m.spm_key = i.spm_key AND m.sentence_hash = i.sentence_hash"
    d.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.ipcc_predictions i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        f" WHERE EXISTS (SELECT 1 FROM ipcc_predictions m WHERE {key})",
    )
    d.conflict = _count(
        con,
        "SELECT COUNT(*) FROM inc.ipcc_predictions i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        f" JOIN ipcc_predictions m ON {key} WHERE m.decision <> i.decision",
    )
    for row in _q(
        con,
        "SELECT i.spm_key, i.sentence_hash, i.decision, m.decision FROM inc.ipcc_predictions i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        f" JOIN ipcc_predictions m ON {key} WHERE m.decision <> i.decision ORDER BY i.spm_key, i.sentence_hash"
        f" LIMIT {_SAMPLE_LIMIT}",
    ):
        d.conflicts.append(
            {"spm": row[0], "sentence_hash": row[1], "incoming_decision": row[2], "local_decision": row[3]}
        )
    d.new = _insert_tracked(
        con, batch_id, "ipcc_predictions",
        "INSERT INTO main.ipcc_predictions (spm_key, sentence_hash, sentence, decision, method_version, decided_at)"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " SELECT i.spm_key, i.sentence_hash, i.sentence, i.decision, i.method_version, i.decided_at"
        " FROM inc.ipcc_predictions i"
        f" WHERE NOT EXISTS (SELECT 1 FROM ipcc_predictions m WHERE {key})",
    )
    results["ipcc_predictions"] = d


#: Row 1149: the shape of a UCDP version string PER DATASET, checked on the incoming row before it is compared or carried. A
#: load pairs GED with yy.1 and Candidate with yy.0.m (``files.release_of``); a backup pairing them the other way (a Candidate
#: release stamped 26.1) would outrank every real Candidate release of that year, so it is refused, never carried.
_UCDP_VERSION = {"ged": re.compile(r"[0-9]{2}\.1"), "candidate": re.compile(r"[0-9]{2}\.0\.([1-9]|1[0-2])")}

#: A literal (no interpolated name or column), so the merge column guard reads it: every column but the key is carried.
_CONFLICT_EVENT_INSERT = (
    "INSERT OR IGNORE INTO main.conflict_events ("
    "dataset, version, event_id, violence_type, conflict_id, conflict_name, dyad_name, side_a, "
    "side_b, country, country_gw, iso2, region, adm_1, adm_2, where_description, where_prec, "
    "event_clarity, date_start, date_end, date_prec, latitude, longitude, deaths_low, deaths_best, "
    "deaths_high, deaths_a, deaths_b, deaths_civilians, deaths_unknown, number_of_sources, "
    "source_original"
    ") SELECT "
    "i.dataset, i.version, i.event_id, i.violence_type, i.conflict_id, i.conflict_name, i.dyad_name, "
    "i.side_a, i.side_b, i.country, i.country_gw, i.iso2, i.region, i.adm_1, i.adm_2, "
    "i.where_description, i.where_prec, i.event_clarity, i.date_start, i.date_end, i.date_prec, "
    "i.latitude, i.longitude, i.deaths_low, i.deaths_best, i.deaths_high, i.deaths_a, i.deaths_b, "
    "i.deaths_civilians, i.deaths_unknown, i.number_of_sources, i.source_original"
    # NOT INDEXED: an index in the staged file stores its own copy of an expression's value, and SQLite may read that copy
    # rather than compute the filter again, so a forged index could carry a row past it. The table itself is always read.
    " FROM inc.conflict_events i NOT INDEXED"
)


#: The bounds the load path holds an event to (src/conflict/store.py, src/conflict/ucdp.py): an incoming row outside them is
#: not carried, so a forged backup cannot plant what a load would never write. A literal; appended after the WHERE.
_CONFLICT_EVENT_VALID = (
    # SQLite is dynamically typed and sorts any text or blob above every number, so each value's TYPE is checked first; a
    # comparison alone would let 'abc' or x'ff' pass ">= 0". Text is checked for an embedded NUL, which length() and GLOB
    # stop at; integers are held to the range a load writes (src/conflict/ucdp.py MAX_COUNT); dates must be real days.
    # iso2 is not carried at all: it is derived again from the number and the date (_CONFLICT_ISO2_FROM_GW). Every text
    # comparison says COLLATE BINARY: a staged column's own collation (NOCASE, RTRIM) would otherwise decide what "=" means.
    " AND typeof(i.event_id) = 'integer' AND i.event_id BETWEEN 1 AND 1000000000000"
    " AND (i.violence_type IS NULL OR (typeof(i.violence_type) = 'integer' AND i.violence_type IN (1, 2, 3)))"
    " AND (i.conflict_id IS NULL OR (typeof(i.conflict_id) = 'integer' AND i.conflict_id BETWEEN 0 AND 1000000000000))"
    " AND (i.country_gw IS NULL OR (typeof(i.country_gw) = 'integer' AND i.country_gw BETWEEN 0 AND 1000000000000))"
    " AND (i.where_prec IS NULL OR (typeof(i.where_prec) = 'integer' AND i.where_prec BETWEEN 0 AND 1000000000000))"
    " AND (i.event_clarity IS NULL OR (typeof(i.event_clarity) = 'integer' AND i.event_clarity BETWEEN 0 AND 1000000000000))"
    " AND (i.date_prec IS NULL OR (typeof(i.date_prec) = 'integer' AND i.date_prec BETWEEN 0 AND 1000000000000))"
    " AND (i.number_of_sources IS NULL OR (typeof(i.number_of_sources) = 'integer' AND i.number_of_sources BETWEEN 0 AND 1000000000000))"
    " AND (i.deaths_low IS NULL OR (typeof(i.deaths_low) = 'integer' AND i.deaths_low BETWEEN 0 AND 1000000000000))"
    " AND (i.deaths_best IS NULL OR (typeof(i.deaths_best) = 'integer' AND i.deaths_best BETWEEN 0 AND 1000000000000))"
    " AND (i.deaths_high IS NULL OR (typeof(i.deaths_high) = 'integer' AND i.deaths_high BETWEEN 0 AND 1000000000000))"
    " AND (i.deaths_a IS NULL OR (typeof(i.deaths_a) = 'integer' AND i.deaths_a BETWEEN 0 AND 1000000000000))"
    " AND (i.deaths_b IS NULL OR (typeof(i.deaths_b) = 'integer' AND i.deaths_b BETWEEN 0 AND 1000000000000))"
    " AND (i.deaths_civilians IS NULL OR (typeof(i.deaths_civilians) = 'integer' AND i.deaths_civilians BETWEEN 0 AND 1000000000000))"
    " AND (i.deaths_unknown IS NULL OR (typeof(i.deaths_unknown) = 'integer' AND i.deaths_unknown BETWEEN 0 AND 1000000000000))"
    " AND ((i.latitude IS NULL) = (i.longitude IS NULL))"
    " AND (i.latitude IS NULL OR (typeof(i.latitude) IN ('real', 'integer') AND i.latitude BETWEEN -90 AND 90))"
    " AND (i.longitude IS NULL OR (typeof(i.longitude) IN ('real', 'integer') AND i.longitude BETWEEN -180 AND 180))"
    " AND (i.conflict_name IS NULL OR (typeof(i.conflict_name) = 'text' AND oo_utf8(CAST(i.conflict_name AS BLOB)) AND instr(i.conflict_name, char(0)) = 0 AND length(i.conflict_name) <= 300))"
    " AND (i.dyad_name IS NULL OR (typeof(i.dyad_name) = 'text' AND oo_utf8(CAST(i.dyad_name AS BLOB)) AND instr(i.dyad_name, char(0)) = 0 AND length(i.dyad_name) <= 300))"
    " AND (i.side_a IS NULL OR (typeof(i.side_a) = 'text' AND oo_utf8(CAST(i.side_a AS BLOB)) AND instr(i.side_a, char(0)) = 0 AND length(i.side_a) <= 300))"
    " AND (i.side_b IS NULL OR (typeof(i.side_b) = 'text' AND oo_utf8(CAST(i.side_b AS BLOB)) AND instr(i.side_b, char(0)) = 0 AND length(i.side_b) <= 300))"
    " AND (i.country IS NULL OR (typeof(i.country) = 'text' AND oo_utf8(CAST(i.country AS BLOB)) AND instr(i.country, char(0)) = 0 AND length(i.country) <= 120))"
    " AND (i.region IS NULL OR (typeof(i.region) = 'text' AND oo_utf8(CAST(i.region AS BLOB)) AND instr(i.region, char(0)) = 0 AND length(i.region) <= 60))"
    " AND (i.adm_1 IS NULL OR (typeof(i.adm_1) = 'text' AND oo_utf8(CAST(i.adm_1 AS BLOB)) AND instr(i.adm_1, char(0)) = 0 AND length(i.adm_1) <= 200))"
    " AND (i.adm_2 IS NULL OR (typeof(i.adm_2) = 'text' AND oo_utf8(CAST(i.adm_2 AS BLOB)) AND instr(i.adm_2, char(0)) = 0 AND length(i.adm_2) <= 200))"
    " AND (i.where_description IS NULL OR (typeof(i.where_description) = 'text' AND oo_utf8(CAST(i.where_description AS BLOB)) AND instr(i.where_description, char(0)) = 0 AND length(i.where_description) <= 500))"
    " AND (i.source_original IS NULL OR (typeof(i.source_original) = 'text' AND oo_utf8(CAST(i.source_original AS BLOB)) AND instr(i.source_original, char(0)) = 0 AND length(i.source_original) <= 500))"
    " AND (i.date_start IS NULL OR (typeof(i.date_start) = 'text' AND oo_utf8(CAST(i.date_start AS BLOB)) AND instr(i.date_start, char(0)) = 0 AND length(CAST(i.date_start AS BLOB)) = 10"
    " AND date(i.date_start) = i.date_start COLLATE BINARY AND i.date_start >= '0001-01-01' COLLATE BINARY))"
    " AND (i.date_end IS NULL OR (typeof(i.date_end) = 'text' AND oo_utf8(CAST(i.date_end AS BLOB)) AND instr(i.date_end, char(0)) = 0 AND length(CAST(i.date_end AS BLOB)) = 10"
    " AND date(i.date_end) = i.date_end COLLATE BINARY AND i.date_end >= '0001-01-01' COLLATE BINARY))"
)


#: The one load-time shape this app writes (SQLAlchemy's SQLite DateTime text): anything else is carried as NULL.
_LOADED_AT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?")


def _utf8_or_none(value):
    """Bytes read from the incoming file, as text when they are UTF-8, else None (a None never matches a check below)."""
    if not isinstance(value, bytes):
        return value
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _is_utf8_text(value) -> int:
    """SQLite helper for the event filter: 1 when a value read as bytes is UTF-8 (a forged one would break later reads).

    Only the bytes the filter hands it (``CAST(... AS BLOB)``) or NULL are judged; any other argument, which only an
    expression in a staged schema could pass, is 0, so the function never allocates on a caller's number or raises.
    """
    if value is None:
        return 1
    if not isinstance(value, bytes):
        return 0
    try:
        value.decode("utf-8")
    except UnicodeDecodeError:
        return 0
    return 1


def _latest_ucdp_year() -> int:
    from src.conflict.files import _latest_year

    return _latest_year()


def _conflict_iso2_sql() -> str:
    """One UPDATE setting each carried event's country code from its Gleditsch-Ward number and date, as a load does
    (src/conflict/gw.py iso2_for). Built from the app's own fixed tables: integers, two capital letters and regex-checked dates, never input."""
    from src.conflict.gw import GW_TO_ISO2, PREDECESSOR_UNTIL

    whens = " ".join(f"WHEN {int(gw)} THEN '{code}'" for gw, code in sorted(GW_TO_ISO2.items())
                     if len(code) == 2 and code.isascii() and code.isalpha() and code.isupper())
    before = " OR ".join(f"(country_gw = {int(gw)} AND (date_start IS NULL OR date_start < '{until}'))"
                         for gw, until in sorted(PREDECESSOR_UNTIL.items()) if re.fullmatch(r"[0-9-]{10}", until))
    return (f"UPDATE main.conflict_events SET iso2 = CASE WHEN {before} THEN NULL ELSE CASE country_gw {whens} END END"  # noqa: S608  # nosec B608 # built from the app's own fixed table, checked above
            " WHERE dataset = ? AND version = ?")


def _iso_or_none(value):
    """An incoming load time in the exact form a load writes, or NULL: a forged one (or one SQLite would store as a number)
    would break every later read of the dataset row."""
    from datetime import datetime as _dt

    if not isinstance(value, str) or not _LOADED_AT.fullmatch(value):
        return None
    try:
        _dt.fromisoformat(value)
    except ValueError:
        return None
    return value


def _tally_or_none(value):
    """An incoming parse tally only when it is the counts a load writes (ParseTally's own keys, each 0..MAX_COUNT); else NULL."""
    from src.conflict.ucdp import MAX_COUNT, ParseTally

    if not isinstance(value, str) or len(value) > 4096:
        return None
    try:
        got = json.loads(value)
    except ValueError:
        return None
    keys = set(ParseTally().as_dict())
    if not isinstance(got, dict) or not set(got) <= keys:
        return None
    return value if all(type(v) is int and 0 <= v <= MAX_COUNT for v in got.values()) else None


def _has_table_nocase(con: sqlite3.Connection, schema: str, name: str) -> bool:
    """Whether ``schema`` holds table ``name`` as SQLite resolves it, ASCII case ignored (row 1206); schema is a literal."""
    if schema not in ("main", "inc"):
        raise ValueError("a conflict table is looked up in the main or the incoming schema only")
    return bool(con.execute(
        f"SELECT 1 FROM {schema}.sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE", (name,)  # noqa: S608  # nosec B608 # schema checked against two literals
    ).fetchone())


def _merge_conflict_events(con, batch_id, results) -> None:
    """UCDP's conflict events (row 1149, 0.8 row A): each dataset's LIVE release is carried when this library holds none.

    One release per dataset is live here (``conflict_datasets``), so a restore never blends two: where this library holds no
    release of a dataset, the incoming LIVE release is carried whole (its dataset row and its rows of that version; rows of any
    other version are a load the other library never finished and are left behind). Where both hold the same release, its
    rows are duplicates. Where they hold different releases, the local one stays, as everywhere else in the merge, and the
    difference is COUNTED as a conflict and named, never applied: the newer release is one fetch or one file import away.
    The licence line is written from the release itself, never copied from the incoming row.
    """
    from src.conflict.store import attribution

    d = DomainResult()
    notes: dict[str, int] = {}  # row 1186: every reason reaches the report once, with how often it came; never only the last one

    def note(reason: str) -> None:  # bounded by the fixed reasons, however many rows a forged table repeats
        notes[reason] = notes.get(reason, 0) + 1
    # Row 1206: looked up as SQLite resolves a name (ASCII case ignored), so a table stored as "Conflict_Events" is read,
    # never skipped; and a backup holding only one of the two tables is named in the report, never passed over in silence.
    inc_has = [_has_table_nocase(con, "inc", t) for t in ("conflict_datasets", "conflict_events")]
    local_has = [_has_table_nocase(con, "main", t) for t in ("conflict_datasets", "conflict_events")]
    if not any(inc_has):
        results["conflict_events"] = d  # a backup written before the tables existed carries none
        return
    if not all(inc_has) or not all(local_has):
        d.deferred += 1
        d.note = ("incoming conflict events were not carried: the backup holds only one of the two conflict tables"
                  if not all(inc_has) else "incoming conflict events were not carried: this library lacks a conflict table")
        results["conflict_events"] = d
        return
    local = {r[0]: r[1] for r in _q(con, "SELECT dataset, version FROM main.conflict_datasets")}
    # Text read as bytes and decoded strictly here: a value that is not UTF-8 would otherwise abort the whole restore.
    con.create_function("oo_utf8", 1, _is_utf8_text, deterministic=True)
    seen: set[str] = set()
    for raw in _q(
        con,
        "SELECT CAST(dataset AS BLOB), CAST(version AS BLOB), CAST(origin AS BLOB), CAST(loaded_at AS BLOB), events,"
        " CAST(tally_json AS BLOB) FROM inc.conflict_datasets ORDER BY CAST(dataset AS BLOB)",
    ):
        ds, version, origin, loaded_at, _events, tally = (_utf8_or_none(v) if i != 4 else v for i, v in enumerate(raw))
        if ds in seen:  # a forged table without its key: one release per dataset, the first one read
            d.deferred += 1
            note("an incoming conflict dataset listed twice: only the first row read was considered")
            continue
        if isinstance(ds, str):
            seen.add(ds)
        if (ds not in _UCDP_VERSION or not isinstance(version, str) or not _UCDP_VERSION[ds].fullmatch(version)
                or int(version[:2]) > _latest_ucdp_year()):
            d.deferred += 1
            note("an incoming conflict release that is not a UCDP GED or Candidate version was not carried")
            continue
        n = _count(con, "SELECT COUNT(*) FROM inc.conflict_events i NOT INDEXED WHERE i.dataset = ? COLLATE BINARY AND i.version = ? COLLATE BINARY" + _CONFLICT_EVENT_VALID,  # nosec B608 # two literals joined; the values are bound
                   (ds, version))
        if ds in local:
            # Events, not rows: a backup that repeats an event id does not count it twice.
            n_ids = _count(
                con, "SELECT COUNT(DISTINCT i.event_id) FROM inc.conflict_events i NOT INDEXED WHERE i.dataset = ? COLLATE BINARY"  # nosec B608 # literals joined; values bound
                " AND i.version = ? COLLATE BINARY" + _CONFLICT_EVENT_VALID, (ds, version),
            )
            left = _count(
                con, "SELECT COUNT(*) FROM inc.conflict_events NOT INDEXED WHERE dataset = ? COLLATE BINARY AND version = ? COLLATE BINARY",
                (ds, version),
            ) - n_ids
            if left:  # rows outside the bounds a load writes, or repeats of an id: named, as on the carrying path
                d.deferred += left
                note(f"{ds}: incoming conflict events not carried (outside the bounds a load writes, or an id repeated): {left}")
            if local[ds] == version:
                d.duplicate += n_ids
            else:
                d.conflict += n_ids
                d.conflicts.append({"dataset": ds, "incoming_version": version, "local_version": local[ds]})
            continue
        if n == 0:
            # A pointer with no readable rows behind it would claim a release this library does not hold.
            d.deferred += 1
            note(f"{ds}: an incoming conflict release with no readable events was not carried")
            continue
        con.execute("DELETE FROM main.conflict_events WHERE dataset = ?", (ds,))  # leftovers of an unfinished local load
        inserted = _insert_tracked(
            con, batch_id, "conflict_events",
            _CONFLICT_EVENT_INSERT  # noqa: S608  # nosec B608 # a literal; the WHERE values are checked against a fixed shape above
            + f" WHERE i.dataset = '{ds}' COLLATE BINARY AND i.version = '{version}' COLLATE BINARY"
            + _CONFLICT_EVENT_VALID
            + _WINDOW_MARK,
            src="conflict_events",
        )
        if inserted:  # else nothing the windows reached passed (a forged id column): no pointer claims a release not held
            _insert_tracked(
                con, batch_id, "conflict_datasets",
                "INSERT INTO main.conflict_datasets (dataset, version, origin, loaded_at, events, tally_json, replaced_version,"
                " replaced_events, attribution) SELECT ?, ?, ?, ?, ?, ?, NULL, NULL, ?",
                (ds, version, origin if origin in ("fetch", "file") else "file", _iso_or_none(loaded_at), n, _tally_or_none(tally),
                 attribution(ds, version)),
                key_column="dataset",
            )
        d.new += inserted
        # The country code is derived again from UCDP's number and the event's date, never taken from the backup.
        con.execute(_conflict_iso2_sql(), (ds, version))
        # Counted against what was INSERTED, so a row the window never reached is named too, never silently left behind.
        not_carried = _count(
            con, "SELECT COUNT(*) FROM inc.conflict_events NOT INDEXED WHERE dataset = ? COLLATE BINARY AND version = ? COLLATE BINARY",
            (ds, version),
        ) - inserted
        if not inserted:  # one release not carried, counted as one, like the path with no readable events
            d.deferred += 1
            note(f"{ds}: an incoming conflict release none of whose {not_carried} events could be carried was not carried")
        elif not_carried:
            d.deferred += not_carried
            note(f"{ds}: incoming conflict events not carried (outside the bounds a load writes, or an id repeated): {not_carried}")
        # The count is what was carried (a backup that repeats an event id carries it once), never the incoming claim.
        con.execute("UPDATE main.conflict_datasets SET events = ? WHERE dataset = ?", (inserted, ds))
    if notes:
        d.note = "; ".join(f"{reason} (x{n})" if n > 1 else reason for reason, n in notes.items())
    results["conflict_events"] = d


def _merge_ai_layer(con, batch_id, results) -> None:
    """The user's custom extractors and the AI-derived metadata they produce.

    Both are the labelled "AI-derived - unreliable" lens, never the trusted index, and
    neither is recomputable without re-running a model over the whole corpus.

    IDENTITY RULED 2026-08-03 (maintainer), for each in turn:

    ``ai_custom_prompt`` -> (output_kind, prompt_text). The alternative was the LABEL, and
    the maintainer chose text deliberately: with label-identity plus the standing
    local-wins policy, a prompt improved on a secondary machine would never travel -- the
    local row would win and the better text would be silently discarded. Keying on the
    text means an edit arrives as a second row: visible, comparable, and the user picks.
    ``output_kind`` joins the key because it is the metadata TYPE the prompt produces, so
    the same text under two kinds really is two different extractors.

    ``ai_keyword`` -> (article, kind, term, model). Two DIFFERENT models reading the same
    article both survive, because two independent models agreeing is itself the evidence
    worth keeping. ``prompt_version`` is deliberately excluded: including it would double
    every term in the corpus on each prompt re-tune, and this is the largest of the five
    tables. What that loses is which prompt revision said it -- the least load-bearing part
    of the record, and the honest trade for not multiplying the table.

    ``keyword_translations`` (Q404 🔒 = a, 2026-09-15) -> the FULL tuple
    (term, source_lang, target_lang, model, prompt_version), which is the SCHEMA's own
    answer: ``uq_keyword_translation``. Note this is the OPPOSITE choice to
    ``ai_keyword``'s above, and deliberately so. There, ``prompt_version`` is dropped
    because including it would multiply the corpus's largest table on every re-tune;
    here the table is a few thousand terms and the prompt version is half the
    provenance of a value the UI must label "≈" -- a translation is shown to a reader
    AS text, so which prompt produced it is what makes the label checkable. Keying on
    the full tuple also makes the insert a pure dedupe: it can add a row, and it can
    never replace a local one.
    """
    p = DomainResult()
    p_key = "m.output_kind = i.output_kind AND m.prompt_text = i.prompt_text"
    p.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.ai_custom_prompt i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        f" WHERE EXISTS (SELECT 1 FROM ai_custom_prompt m WHERE {p_key})",
    )
    # Row 1512: "run automatically on new articles" is a permission this computer's user gives, so a backup never carries it in.
    p.auto_off = _count(
        con,
        "SELECT COUNT(*) FROM inc.ai_custom_prompt i WHERE i.run_on_ingest IS 1 AND i.enabled IS 1"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        f" AND NOT EXISTS (SELECT 1 FROM ai_custom_prompt m WHERE {p_key})",
    )
    p.new = _insert_tracked(
        con, batch_id, "ai_custom_prompt",
        "INSERT INTO main.ai_custom_prompt (label, output_kind, prompt_text, run_on_ingest,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " enabled, created_at)"
        " SELECT i.label, i.output_kind, i.prompt_text, 0, i.enabled,"
        " i.created_at FROM inc.ai_custom_prompt i"
        f" WHERE NOT EXISTS (SELECT 1 FROM ai_custom_prompt m WHERE {p_key})",
    )
    results["ai_custom_prompt"] = p

    k = DomainResult()
    # COALESCE on language is NOT part of the key -- the key is exactly what was ruled.
    k_key = "t.article_id = ma.new AND t.kind = i.kind AND t.term = i.term AND t.model = i.model"
    k.conflict = _capture_alternates(
        con, batch_id, "ai_keyword", key=k_key,
        joins=" JOIN temp.map_articles ma ON ma.old = i.article_id JOIN articles a ON a.id = ma.new",
        identity=[("article_hash", "a.hash"), ("kind", "i.kind"), ("term", "i.term"),
                  ("model", "i.model")],
        **_alt_fields("ai_keyword"),
    )
    k.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.ai_keyword i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " JOIN temp.map_articles ma ON ma.old = i.article_id"
        f" WHERE EXISTS (SELECT 1 FROM ai_keyword t WHERE {k_key})",
    )
    # OR IGNORE for the same reason the article-keyword links use it: map_articles can
    # collapse two incoming articles onto one local row, so two incoming ai_keyword rows
    # can target an identical key within THIS statement, which the NOT EXISTS guard (a
    # check against the pre-statement table) cannot see.
    k.new = _insert_tracked(
        con, batch_id, "ai_keyword",
        "INSERT OR IGNORE INTO main.ai_keyword (article_id, term, kind, language, model,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " prompt_version, confirmed, evidence, created_at)"
        " SELECT ma.new, i.term, i.kind, i.language, i.model, i.prompt_version,"
        " i.confirmed, i.evidence, i.created_at"
        " FROM inc.ai_keyword i JOIN temp.map_articles ma ON ma.old = i.article_id"
        f" WHERE NOT EXISTS (SELECT 1 FROM ai_keyword t WHERE {k_key})",
    )
    k.duplicate = max(0, k.duplicate - k.conflict)
    results["ai_keyword"] = k

    # The tentative translation tier (Q404). No FK and no id map: the identity is the
    # value tuple, so it needs no parent step. COALESCE on the two NULLABLE members of
    # the key, because `x = NULL` is NULL in SQL and an un-COALESCEd comparison would
    # make every row with a NULL model read as "not present" and re-insert on every
    # restore -- the duplicate this whole slice exists to prevent, one table over.
    tr = DomainResult()
    tr_key = (
        "t.term = i.term AND t.source_lang = i.source_lang AND t.target_lang = i.target_lang"
        " AND COALESCE(t.model,'') = COALESCE(i.model,'')"
        " AND COALESCE(t.prompt_version,'') = COALESCE(i.prompt_version,'')"
    )
    tr.conflict = _capture_alternates(
        con, batch_id, "keyword_translations", key=tr_key, joins="",
        identity=[("term", "i.term"), ("source_lang", "i.source_lang"),
                  ("target_lang", "i.target_lang"), ("model", "i.model"),
                  ("prompt_version", "i.prompt_version")],
        **_alt_fields("keyword_translations"),
    )
    tr.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.keyword_translations i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        f" WHERE EXISTS (SELECT 1 FROM keyword_translations t WHERE {tr_key})",
    )
    tr.new = _insert_tracked(
        con, batch_id, "keyword_translations",
        "INSERT OR IGNORE INTO main.keyword_translations (term, source_lang, target_lang,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " text, model, prompt_version, created_at)"
        " SELECT i.term, i.source_lang, i.target_lang, i.text, i.model, i.prompt_version,"
        " i.created_at FROM inc.keyword_translations i"
        f" WHERE NOT EXISTS (SELECT 1 FROM keyword_translations t WHERE {tr_key})",
    )
    tr.duplicate = max(0, tr.duplicate - tr.conflict)
    results["keyword_translations"] = tr

    # The ≈ titles and one-line summaries (R61, item 12: deduced metadata rides the backup).
    # Identity is the schema's own `uq_article_title_translation`; a different model or prompt
    # is a different measurement and arrives as its own row. A backup that predates the table
    # has nothing to carry, and says so by not reporting the domain.
    if _inc_has_table(con, "article_title_translations") and _local_has_table(
        con, "article_title_translations"
    ):
        tt = DomainResult()
        tt_key = (
            "t.article_id = ma.new AND t.target_lang = i.target_lang AND t.model = i.model"
            " AND t.prompt_version = i.prompt_version"
        )
        tt_joins = " JOIN temp.map_articles ma ON ma.old = i.article_id"
        tt.conflict = _capture_alternates(
            con, batch_id, "article_title_translations", key=tt_key,
            joins=tt_joins + " JOIN articles a ON a.id = ma.new",
            identity=[("article_hash", "a.hash"), ("target_lang", "i.target_lang"),
                      ("model", "i.model"), ("prompt_version", "i.prompt_version")],
            **_alt_fields("article_title_translations"),
        )
        tt.duplicate = _count(
            con,
            "SELECT COUNT(*) FROM inc.article_title_translations i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
            f"{tt_joins} WHERE EXISTS (SELECT 1 FROM article_title_translations t WHERE {tt_key})",
        )
        tt.new = _insert_tracked(
            con, batch_id, "article_title_translations",
            "INSERT OR IGNORE INTO main.article_title_translations (article_id, source_lang,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
            " target_lang, title, summary, model, prompt_version, created_at)"
            " SELECT ma.new, i.source_lang, i.target_lang, i.title, i.summary, i.model,"
            " i.prompt_version, i.created_at FROM inc.article_title_translations i"
            f"{tt_joins} WHERE NOT EXISTS (SELECT 1 FROM article_title_translations t WHERE {tt_key})",
        )
        tt.duplicate = max(0, tt.duplicate - tt.conflict)
        results["article_title_translations"] = tt


def _merge_places(con, batch_id, results) -> None:
    """The Wikidata items and the Places, carried by a restore (R71 b; Q823 = a; R61).

    Neither table has an integer id: a Place is keyed on its OpenStreetMap object
    (``node/240109189``) and an item on its QID, and both are the SAME thing in every corpus --
    which is the cross-corpus identity, so no id map is needed. ``merged_rows`` records them by
    SQLite ``rowid`` like every other table (`_insert_window` reads ``rowid``, and a text-keyed
    table still has one) AND by their natural key in ``merged_rows.row_key``: VACUUM may
    renumber a rowid, so the provenance lookup for these two tables goes through the key.

    THE RULING, applied as it was for the ≈ titles: this corpus's own row is never changed. A
    place or item the corpus lacks is ADDED (with the ``oo.prov/1`` tag on its way in, via
    ``merged_rows``); one it already holds with other values keeps its own, and the backup's
    values go to ``metadata_alternates`` for the operator to keep or discard. What counts as
    "other values" is `ALTERNATE_SPECS`' ``differs``; a place that differs only in its
    coordinates or its vintage is the same place measured twice, not a contradiction.

    ``article_id`` (the Place's body Article, once row D indexes one) goes through
    ``temp.map_articles`` like every other article pointer, and is NULL when the article did not
    come across -- a place is never left pointing at another corpus's id. ``geometry_ref`` is
    carried as written: it names where the geometry lives on the machine that made the row, and
    the Place card already says "the lane does not hold it" when this machine's OSM lane does
    not (`_osm_facts`), so a carried reference never claims geometry this machine lacks.

    Items first: a Place's ``qid`` is a soft reference to them (no foreign key), but the order
    keeps the report reading the way the data depends. A backup that predates either table has
    nothing to carry and says so by not reporting the domain.
    """
    if _inc_has_table(con, "wikidata_items") and _local_has_table(con, "wikidata_items"):
        wd = DomainResult()
        wd_key = "t.qid = i.qid"
        wd.conflict = _capture_alternates(
            con, batch_id, "wikidata_items", key=wd_key, joins="",
            identity=[("qid", "i.qid")],
            **_alt_fields("wikidata_items"),
        )
        wd.duplicate = _count(
            con,
            "SELECT COUNT(*) FROM inc.wikidata_items i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
            f" WHERE EXISTS (SELECT 1 FROM wikidata_items t WHERE {wd_key})",
        )
        wd.new = _insert_tracked(
            con, batch_id, "wikidata_items",
            "INSERT OR IGNORE INTO main.wikidata_items (qid, status, resolved_qid, labels_json,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
            " descriptions_json, claims_json, lastrevid, fetched_at)"
            " SELECT i.qid, i.status, i.resolved_qid, i.labels_json, i.descriptions_json,"
            " i.claims_json, i.lastrevid, i.fetched_at FROM inc.wikidata_items i"
            f" WHERE NOT EXISTS (SELECT 1 FROM wikidata_items t WHERE {wd_key})",
            key_column="qid",
        )
        wd.duplicate = max(0, wd.duplicate - wd.conflict)
        results["wikidata_items"] = wd

    if _inc_has_table(con, "places") and _local_has_table(con, "places"):
        pl = DomainResult()
        pl_key = "t.id = i.id"
        pl.conflict = _capture_alternates(
            con, batch_id, "places", key=pl_key, joins="",
            identity=[("place_id", "i.id")],
            **_alt_fields("places"),
        )
        pl.duplicate = _count(
            con,
            "SELECT COUNT(*) FROM inc.places i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
            f" WHERE EXISTS (SELECT 1 FROM places t WHERE {pl_key})",
        )
        pl.new = _insert_tracked(
            con, batch_id, "places",
            "INSERT OR IGNORE INTO main.places (id, qid, kind, name, names_json, country,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
            " country_alpha3, admin_path_json, geometry_ref, lat, lon, population,"
            " gazetteer_vintage, article_id, as_of)"
            f" SELECT i.id, i.qid, i.kind, i.name, i.names_json, {_cc(con, 'places', 'country')}, i.country_alpha3,"
            " i.admin_path_json, i.geometry_ref, i.lat, i.lon, i.population,"
            " i.gazetteer_vintage, ma.new, i.as_of FROM inc.places i"
            " LEFT JOIN temp.map_articles ma ON ma.old = i.article_id"
            f" WHERE NOT EXISTS (SELECT 1 FROM places t WHERE {pl_key})",
            key_column="id",
        )
        pl.duplicate = max(0, pl.duplicate - pl.conflict)
        results["places"] = pl


def _merge_statistics(con, batch_id, results) -> None:
    """Official-statistics figures + the user's auto-refresh subscriptions.

    These rode inside every artifact and no handler copied them, so a FRESH-INSTALL
    restore silently dropped them (P0 validation 2026-08-03: 35,000 figures on the
    operator's own corpus). A self-restore could never reveal it -- every row reads as
    a duplicate -- which is why it survived the field run that found it.

    A figure is NOT recomputable: it is a networked observation from a documented
    endpoint, and its VINTAGES are the point (a re-fetch at a later ``extracted_at`` is
    a NEW row, never an overwrite -- revisions are evidence). So the dedup key is the
    table's own unique constraint INCLUDING ``extracted_at``: two vintages of the same
    (agency, series, area, period) are two rows here exactly as they are in the live
    store, and merging must not collapse them into one.
    """
    fig = DomainResult()
    fig_key = (
        "t.agency = i.agency AND t.series_id = i.series_id AND t.ref_area = i.ref_area"
        " AND t.time_period = i.time_period AND t.extracted_at = i.extracted_at"
    )
    fig.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.stat_figures i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        f" WHERE EXISTS (SELECT 1 FROM stat_figures t WHERE {fig_key})",
    )
    fig.new = _insert_tracked(
        con, batch_id, "stat_figures",
        "INSERT OR IGNORE INTO main.stat_figures (agency, series_id, ref_area, time_period,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " value, unit, methodology_ref, adjustment, base_year, extracted_at, created_at)"
        " SELECT i.agency, i.series_id, i.ref_area, i.time_period, i.value, i.unit,"
        " i.methodology_ref, i.adjustment, i.base_year, i.extracted_at, i.created_at"
        " FROM inc.stat_figures i"
        f" WHERE NOT EXISTS (SELECT 1 FROM stat_figures t WHERE {fig_key})",
    )
    results["stat_figures"] = fig

    # A subscription is the user's own tracking choice. Local wins on collision: the
    # local ``enabled`` / ``interval_days`` / ``last_fetched_at`` describe THIS machine's
    # schedule, and adopting an incoming corpus's cadence would silently retune it.
    sub = DomainResult()
    sub_key = (
        "t.source = i.source AND t.indicator = i.indicator"
        # CASE-FOLDED, and only here in the COMPARISON -- the stored value is never
        # rewritten, because it is the World Bank API's own parameter, replayed verbatim
        # on the next fetch (Q311 keeps external contracts as they are, which is why
        # `stat_subscriptions.country` is exempt from the restore normaliser). But the
        # value reaches this column through a free-text box (`#statfig-country`,
        # placeholder "FR or all") that neither trims case nor converts form, so two
        # installs typing "FR" and "fr" hold the SAME subscription in two spellings.
        # Measured before this fold: merging them produced two rows and reported
        # `duplicate: 0`. Folding the comparison collapses them and keeps whichever
        # spelling the local machine already had. The literal "all" folds to itself.
        " AND COALESCE(UPPER(t.country),'') = COALESCE(UPPER(i.country),'')"
        " AND COALESCE(t.dataset,'') = COALESCE(i.dataset,'')"
        " AND COALESCE(t.params_json,'') = COALESCE(i.params_json,'')"
        " AND COALESCE(t.agency,'') = COALESCE(i.agency,'')"
    )
    sub.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.stat_subscriptions i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        f" WHERE EXISTS (SELECT 1 FROM stat_subscriptions t WHERE {sub_key})",
    )
    sub.new = _insert_tracked(
        con, batch_id, "stat_subscriptions",
        "INSERT OR IGNORE INTO main.stat_subscriptions (source, indicator, country, dataset,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " params_json, agency, interval_days, enabled, created_at, last_fetched_at, last_status)"
        " SELECT i.source, i.indicator, i.country, i.dataset, i.params_json, i.agency,"
        " i.interval_days, i.enabled, i.created_at, i.last_fetched_at, i.last_status"
        " FROM inc.stat_subscriptions i"
        f" WHERE NOT EXISTS (SELECT 1 FROM stat_subscriptions t WHERE {sub_key})",
    )
    results["stat_subscriptions"] = sub


def _merge_hazard_details(con, batch_id, results) -> None:
    """Provider-asserted hazard metadata (magnitude / coords / event time).

    NOT recomputable: it is a snapshot of an ephemeral GDACS/USGS feed, so once the
    provider drops the event the only copy is the one in the corpus.

    Two unique constraints have to be honoured at once -- ``(provider, event_id)`` and
    ``(article_id)`` -- so the guard tests BOTH. Skipping the article_id check would let
    a row whose provider/event_id is new but whose mapped article already carries a
    detail pass the NOT-EXISTS and then violate the constraint on insert, which is the
    exact failure the article_mentioned_dates key bug caused in the field (2026-06-22).
    """
    r = DomainResult()
    key = (
        "(t.provider = i.provider AND t.event_id = i.event_id) OR t.article_id = ma.new"
    )
    r.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.hazard_event_details i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " JOIN temp.map_articles ma ON ma.old = i.article_id"
        f" WHERE EXISTS (SELECT 1 FROM hazard_event_details t WHERE {key})",
    )
    r.new = _insert_tracked(
        con, batch_id, "hazard_event_details",
        "INSERT OR IGNORE INTO main.hazard_event_details (article_id, provider, event_id,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " event_type, severity, magnitude, lat, lon, place, event_time, source_url,"
        " created_at, updated_at)"
        " SELECT ma.new, i.provider, i.event_id, i.event_type, i.severity, i.magnitude,"
        " i.lat, i.lon, i.place, i.event_time, i.source_url, i.created_at, i.updated_at"
        " FROM inc.hazard_event_details i JOIN temp.map_articles ma ON ma.old = i.article_id"
        f" WHERE NOT EXISTS (SELECT 1 FROM hazard_event_details t WHERE {key})",
    )
    results["hazard_event_details"] = r


def _merge_keyword_tags(con, batch_id, results) -> None:
    """Per-keyword tag assignments (the Item-AC two-axis taxonomy).

    Partly config-seeded and partly grown by the analyzer + the operator's own review,
    and the reviewed half is not reconstructable -- re-seeding restores the baseline and
    nothing else. Keyed on the table's own unique constraint, with ``source`` in the key
    so a curated assignment and an analyzer-proposed one for the same tag stay distinct
    rows rather than one silently standing in for the other.
    """
    r = DomainResult()
    key = (
        "t.keyword_id = mk.new AND t.axis = i.axis AND t.tag = i.tag"
        " AND COALESCE(t.source,'') = COALESCE(i.source,'')"
    )
    r.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.keyword_tags i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " JOIN temp.map_keywords mk ON mk.old = i.keyword_id"
        f" WHERE EXISTS (SELECT 1 FROM keyword_tags t WHERE {key})",
    )
    r.new = _insert_tracked(
        con, batch_id, "keyword_tags",
        "INSERT OR IGNORE INTO main.keyword_tags (keyword_id, axis, tag, source, created_at)"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " SELECT mk.new, i.axis, i.tag, i.source, i.created_at"
        " FROM inc.keyword_tags i JOIN temp.map_keywords mk ON mk.old = i.keyword_id"
        f" WHERE NOT EXISTS (SELECT 1 FROM keyword_tags t WHERE {key})",
    )
    results["keyword_tags"] = r


def _merge_markets(con, batch_id, results) -> None:
    r = DomainResult()
    key = (
        "t.symbol = i.symbol AND COALESCE(t.market,'') = COALESCE(i.market,'')"
        " AND t.observed_on = i.observed_on AND COALESCE(t.source,'') = COALESCE(i.source,'')"
        " AND t.currency = i.currency AND t.unit = i.unit"
    )
    r.duplicate = _count(
        con,
        f"SELECT COUNT(*) FROM inc.commodity_prices i WHERE EXISTS"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        f" (SELECT 1 FROM commodity_prices t WHERE {key} AND t.price = i.price)",
    )
    # Same observation key, different price: a DISAGREEMENT between corpora.
    # Local kept; both values surfaced -- never averaged, never silently replaced.
    r.conflict = _count(
        con,
        f"SELECT COUNT(*) FROM inc.commodity_prices i WHERE EXISTS"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        f" (SELECT 1 FROM commodity_prices t WHERE {key} AND t.price <> i.price)",
    )
    for row in _q(
        con,
        f"SELECT i.symbol, i.observed_on, i.price,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        f" (SELECT t.price FROM commodity_prices t WHERE {key} AND t.price <> i.price LIMIT 1)"
        f" FROM inc.commodity_prices i WHERE EXISTS"
        f" (SELECT 1 FROM commodity_prices t WHERE {key} AND t.price <> i.price)"
        f" LIMIT {_SAMPLE_LIMIT}",
    ):
        r.conflicts.append(
            {"symbol": row[0], "observed_on": row[1], "incoming": row[2], "local": row[3]}
        )
    # `commodity_prices` carries NO unique constraint at the schema level (unlike
    # `keywords`, this is not a deliberate design choice -- just never added). The
    # merge's OWN dedup key above already treats (symbol, market, observed_on,
    # source, currency, unit) as the identity of one observation (a mismatched
    # price at the same key is reported as a CONFLICT, never silently accepted) --
    # so an INCOMING corpus carrying two rows for that same identity (audit
    # 2026-07-16, following the keyword_mentions collapse fix) would insert BOTH
    # as separate new rows instead of collapsing them, quietly perpetuating a
    # duplicate-looking observation. The `rep` join keeps only the lowest incoming
    # id per identity group, same tie-break convention as `_merge_keywords`.
    r.new = _insert_tracked(
        con, batch_id, "commodity_prices",
        "INSERT INTO main.commodity_prices (symbol, market, observed_on, price, currency, unit,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " source, created_at)"
        " SELECT i.symbol, i.market, i.observed_on, i.price, i.currency, i.unit, i.source,"
        " i.created_at FROM inc.commodity_prices i"
        " JOIN (SELECT symbol, COALESCE(market,'') AS mkt, observed_on,"
        "       COALESCE(source,'') AS src, currency, unit, MIN(id) AS rep_id"
        "       FROM inc.commodity_prices"
        "       GROUP BY symbol, COALESCE(market,''), observed_on, COALESCE(source,''),"
        "                currency, unit) rep"
        "  ON rep.symbol = i.symbol AND rep.mkt = COALESCE(i.market,'')"
        "  AND rep.observed_on = i.observed_on AND rep.src = COALESCE(i.source,'')"
        "  AND rep.currency = i.currency AND rep.unit = i.unit AND rep.rep_id = i.id"
        f" WHERE NOT EXISTS (SELECT 1 FROM commodity_prices t WHERE {key})",
    )
    results["commodity_prices"] = r

    er = DomainResult()
    er_key = "t.source_id = ms.new AND t.symbol = i.symbol AND t.url = i.url"
    er.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.market_extraction_rules i"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " JOIN temp.map_sources ms ON ms.old = i.source_id"
        f" WHERE EXISTS (SELECT 1 FROM market_extraction_rules t WHERE {er_key})",
    )
    er.new = _insert_tracked(
        con, batch_id, "market_extraction_rules",
        "INSERT INTO main.market_extraction_rules (source_id, category, symbol, label, url,"  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
        " selector, attribute, value_regex, currency, unit, market, enabled, last_run_at,"
        " last_status, created_at, updated_at)"
        " SELECT ms.new, i.category, i.symbol, i.label, i.url, i.selector, i.attribute,"
        " i.value_regex, i.currency, i.unit, i.market, i.enabled, i.last_run_at,"
        " i.last_status, i.created_at, i.updated_at"
        " FROM inc.market_extraction_rules i JOIN temp.map_sources ms ON ms.old = i.source_id"
        f" WHERE NOT EXISTS (SELECT 1 FROM market_extraction_rules t WHERE {er_key})",
    )
    results["market_extraction_rules"] = er


def _merge_rule_tables(con, batch_id, results) -> None:
    r = DomainResult()
    r.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.link_classification_rules i WHERE EXISTS"
        " (SELECT 1 FROM link_classification_rules m WHERE m.rule_name = i.rule_name)",
    )
    r.new = _insert_tracked(
        con, batch_id, "link_classification_rules",
        "INSERT INTO main.link_classification_rules (rule_name, pattern, classification_type,"
        " priority, is_active, created_at, updated_at)"
        " SELECT i.rule_name, i.pattern, i.classification_type, i.priority, i.is_active,"
        " i.created_at, i.updated_at FROM inc.link_classification_rules i"
        " WHERE NOT EXISTS (SELECT 1 FROM link_classification_rules m"
        "  WHERE m.rule_name = i.rule_name)",
    )
    r.duplicate += _count(
        con,
        "SELECT COUNT(*) FROM inc.source_credibility_rules i WHERE EXISTS"
        " (SELECT 1 FROM source_credibility_rules m WHERE m.rule_name = i.rule_name)",
    )
    r.new += _insert_tracked(
        con, batch_id, "source_credibility_rules",
        "INSERT INTO main.source_credibility_rules (rule_name, factor, weight, min_value,"
        " max_value, is_inverse, is_active, created_at, updated_at)"
        " SELECT i.rule_name, i.factor, i.weight, i.min_value, i.max_value, i.is_inverse,"
        " i.is_active, i.created_at, i.updated_at FROM inc.source_credibility_rules i"
        " WHERE NOT EXISTS (SELECT 1 FROM source_credibility_rules m"
        "  WHERE m.rule_name = i.rule_name)",
    )
    results["rule_tables"] = r


def _merge_source_candidates(con, batch_id, results) -> None:
    r = DomainResult()
    r.duplicate = _count(
        con,
        "SELECT COUNT(*) FROM inc.source_candidates i WHERE EXISTS"
        " (SELECT 1 FROM source_candidates m WHERE m.domain = i.domain)",
    )
    r.new = _insert_tracked(
        con, batch_id, "source_candidates",
        "INSERT INTO main.source_candidates (domain, suggested_name, channel, evidence, status,"
        " first_seen, last_seen)"
        " SELECT i.domain, i.suggested_name, i.channel, i.evidence, i.status,"
        " i.first_seen, i.last_seen FROM inc.source_candidates i"
        " WHERE NOT EXISTS (SELECT 1 FROM source_candidates m WHERE m.domain = i.domain)",
    )
    results["source_candidates"] = r


_RUN_SNAPSHOT_LOCK = threading.Lock()
#: (exclusive-window token, snapshot path) — the pre-restore safety net already taken
#: for the CURRENT import run. Process-local by design: it is an optimisation about
#: work already done in THIS process, and a restart legitimately re-takes one.
_RUN_SNAPSHOT: tuple[int, Path] | None = None


def _run_scoped_snapshot() -> Path | None:
    """The pre-restore safety net already taken for this import run, if any.

    ONE SAFETY NET PER RUN, not one per item (import-speed fix 2026-07-30). Each item
    of a queue used to write a full copy of the whole live corpus as its safety net --
    on a 130 GB corpus a 16-item run meant ~2 TB written and ~390 GB of disk held at a
    time. It was also NOT giving what it appeared to: ``_SNAPSHOT_KEEP`` is 3, so the
    run's earliest (and only genuinely useful) snapshot was pruned away by item 4 --
    a defect this project's own ledger already records. The run-start copy is what an
    operator would actually want to return to ("undo this import"), and keeping exactly
    that one is both cheaper AND more useful than keeping the last three mid-run states.

    Scoped by :func:`~src.scheduler.runner.exclusive_window_token`, so:
      * a lone restore (no window; token 0) ALWAYS takes its own — unchanged behaviour;
      * every item of one queue run shares the first item's;
      * a LATER run gets a new token and therefore a new snapshot.

    Re-verifies the file still exists before reusing it: a snapshot someone deleted must
    be re-taken, never silently reported as still standing.

    AT A CHECKPOINT INTERVAL K > 1 the first copy is written at the first CHECKPOINT
    rather than at the first item, because a HELD item skips this stage entirely. Its
    CONTENT is unchanged by that: nothing writes the live corpus between the run's start
    and its first swap, so the file still holds the run-start state an operator would
    want back. And a run stopped before any checkpoint needs no safety net at all —
    nothing was written to the corpus to return from."""
    from src.scheduler.runner import exclusive_window_token

    token = exclusive_window_token()
    if not token:
        return None
    with _RUN_SNAPSHOT_LOCK:
        prior = _RUN_SNAPSHOT
    if prior is None or prior[0] != token:
        return None
    return prior[1] if prior[1].exists() else None


def _run_token() -> int:
    """This import run's exclusive-window token (0 for a lone restore)."""
    from src.scheduler.runner import exclusive_window_token

    return int(exclusive_window_token() or 0)


def _remember_run_snapshot(path: Path) -> None:
    """Record a freshly-written safety net as THIS run's, so later items reuse it."""
    from src.scheduler.runner import exclusive_window_token

    token = exclusive_window_token()
    if not token:
        return
    global _RUN_SNAPSHOT
    with _RUN_SNAPSHOT_LOCK:
        _RUN_SNAPSHOT = (token, path)


#: The safety net THIS thread's run_restore took and has not yet handed to its commit (R830; security read of #2379).
_NET_PENDING = threading.local()
#: R833: the safety copies that read back whole in this process (path -> True); an unverified one is no safety copy.
_NET_READ_BACK: dict[str, bool] = {}


def _own_net():
    from src.backup import own_net

    return own_net


def _settle_own_net(net: Path) -> dict:
    """R833 (row 426): remove the safety copy THIS run made when the run never reached its swap and the live corpus is
    confirmed unchanged; else keep it and say why. Its staging registration is released either way, and a removed copy is
    forgotten as the run's net. Never raises."""
    from src.backup.stream_backup import unregister_active_staging

    try:
        out = _own_net().remove_if_refused_before_activation(net)
    except Exception:  # noqa: BLE001 - unconfirmed = kept
        out = {"removed": False, "name": Path(net).name, "bytes": None, "message": "kept: the copy could not be checked"}
    with suppress(Exception):
        unregister_active_staging(net)
    if out.get("removed"):
        global _RUN_SNAPSHOT
        with _RUN_SNAPSHOT_LOCK:
            if _RUN_SNAPSHOT is not None and _RUN_SNAPSHOT[1] == net:
                _RUN_SNAPSHOT = None
        _NET_READ_BACK.pop(str(net), None)
        _LOG.info("%s (%s)", out.get("message"), Path(net).name)
    return out


def settle_run_safety_copy() -> dict:
    """At the end of an import run, before anything else writes to the corpus: the run's own safety copy, removed when
    no item of the run reached its swap (R833), and the safety copies left in the data folder by count and total size.
    ``{"safety_copy": <the removal's answer, or None when this run made none>, "leftovers": {...}}``. Never raises."""
    net = None
    with suppress(Exception):
        net = _run_scoped_snapshot()
    settled = None
    if net is not None and _own_net().is_own(net):
        settled = _settle_own_net(net)
    left: dict = {"count": None, "bytes": None, "names": []}
    with suppress(Exception):
        left = _own_net().leftovers()
    return {"safety_copy": settled, "leftovers": left}


def _release_pending_net(net: Path) -> None:
    """A run_restore that took a safety net ended without its commit taking it (a refusal, a preview, a held item, an
    exception): nothing was done to the live corpus with it. A net this run recorded as its own (read back whole, an
    import run that will reuse it) is kept and only its staging registration released, so the ordinary snapshot
    pruning sees it; any other (not read back, or a lone restore that will not reuse it) is removed."""
    try:
        kept = _run_scoped_snapshot() == net
    except Exception:  # noqa: BLE001 - in a finally: never replace the restore's own outcome; unknown means remove
        kept = False
    if kept:
        from src.backup.stream_backup import unregister_active_staging

        with suppress(Exception):
            unregister_active_staging(net)
        return
    if _NET_READ_BACK.get(str(net)) and _own_net().is_own(net):
        # R833: a verified copy a lone restore made and never activated goes only after the live corpus is confirmed
        # unchanged; otherwise it stays and is listed (src/backup/own_net.py).
        _settle_own_net(net)
        return
    _drop_unverified_net(net)


def _settle_pending_net(fn: Any) -> Any:
    """Wrap :func:`run_restore` so that every way out of it settles the safety net it took (see
    :func:`_release_pending_net`); one place, instead of one per return and per exception path."""

    @functools.wraps(fn)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        _NET_PENDING.net = None
        try:
            return fn(*args, **kwargs)
        finally:
            net = getattr(_NET_PENDING, "net", None)
            _NET_PENDING.net = None
            if net is not None:
                _release_pending_net(net)

    return _wrapped


def _holding_drain_starts(fn: Any) -> Any:
    """Wrap :func:`run_restore` so that a COMMITTING restore holds the starts of the jobs it stops for itself (row 383).

    The re-index drain could be started by the boot's last step, the Resume button or a hand-off after the restore's last writer
    check: it then took its lease batch after batch, the swap's barrier waited the whole ``_SWAP_QUIESCE_S`` for it and the import was
    refused with "import again". The hold opens before the first check (so a drain already running is stopped by it, R659) and closes
    on every way out, after the safety net is settled; a start asked for in between is then made, unless an exclusive window is open
    (an import run starts the drain once, when it ends; another window's owner leaves it to the drain's own Resume, the rule
    :func:`start_jobs_stopped_for_restore` already follows) or the app began shutting down since. A restore that does not commit holds
    nothing."""

    @functools.wraps(fn)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        if not kwargs.get("commit"):
            return fn(*args, **kwargs)
        from src.jobs.background import (
            hold_starts_for_restore,
            release_restore_hold,
            start_held_jobs,
        )

        opened = False
        try:
            hold_starts_for_restore()
            opened = True
            return fn(*args, **kwargs)
        finally:
            held = release_restore_hold() if opened else {}
            if held:
                with suppress(Exception):  # a held start that is not made keeps its own Resume
                    from src.scheduler.runner import exclusive_window_open

                    if not exclusive_window_open():
                        start_held_jobs(held)

    return _wrapped


def _take_safety_net_with_the_copy(working: Path, timings: object = None) -> tuple[Path, dict] | None:
    """R827 R5/R6(a): the run's pre-restore safety net, taken BEFORE the merge, from which the working copy is cloned.

    The import used to copy the whole live corpus twice: the working copy here, and the safety net at the commit
    (``pre_restore_snapshot``). Now the safety net is copied from the live corpus once, verified WHOLE (its size and
    sha256 against the source's, taken under the same write-gate hold: :func:`verified_store_copy`), and the working
    copy is cloned from it (extents shared where the filesystem can, so on Btrfs/XFS/APFS-class storage the second
    copy is nearly free; on ext4/NTFS it is still a full copy). The safety net is never written to; the commit
    reuses it instead of copying the live corpus a second time.

    Free space for both copies is checked first, before anything is written. Every failure leaves the live corpus
    byte-identical: nothing here writes to it. Returns ``(path, {"bytes", "sha256"})``, or None when the verified
    byte copy cannot be made (a plaintext store, the write gate off, a busy checkpoint): the caller then copies the
    way it did before."""
    from src.backup.artifact import preflight_free_space
    from src.backup.sqlite_backup import live_db_path
    from src.backup.stream_backup import register_active_staging, unregister_active_staging
    from src.database.connect import is_encrypted_file, verified_store_copy
    from src.database.writer import gate_enabled

    live = live_db_path()
    if not live.is_file() or not is_encrypted_file(live) or not gate_enabled():
        return None  # the verified byte copy is for the encrypted store under the write gate; else the old path
    need = live.stat().st_size
    with suppress(OSError):
        need += live.with_name(live.name + "-wal").stat().st_size
    net_dir = data_dir()
    working.parent.mkdir(parents=True, exist_ok=True)
    same_device = net_dir.stat().st_dev == working.parent.stat().st_dev
    preflight_free_space(net_dir, need * (2 if same_device else 1), what="restore", suggest_volume=False)
    if not same_device:
        preflight_free_space(working.parent, need, what="restore", suggest_volume=False)
    net = net_dir / f"pre-restore-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.db"
    if net.exists() or net.is_symlink():
        return None  # never replace a snapshot already there (same second): the old path names its own
    register_active_staging(net)  # the age sweep never takes it; released by the commit tail's guard
    try:
        with _sub_timer(timings)("snapshot_working_copy:safety_net"):
            facts = verified_store_copy(live, net, read_back=False)  # R830: the read-back runs beside the merge
    except BaseException:
        unregister_active_staging(net)
        raise
    if facts is None:
        unregister_active_staging(net)
        return None
    # R833 (row 426): recorded as a copy THIS run made, with the live corpus's state as the copy ended, so a run refused
    # before its swap can remove it, and only it (src/backup/own_net.py).
    _own_net().note_made(net)
    # NOT yet the run's net: that is recorded by _net_read_back_alongside once the copy has read back whole. Until the
    # commit takes it as its safety net, a run_restore that ends any other way removes or releases it
    # (:func:`_settle_pending_net`).
    _NET_PENDING.net = net
    return net, facts


def _verify_fts(con, has_fts: bool, articles: int) -> dict:
    """Check that the FTS index covers every article, rebuilding ONLY if it does not.

    THE P0.4 FIX, APPLIED TO THE RESTORE PATH. ``verify_copy`` used to run an
    unconditional ``INSERT INTO article_fts(article_fts) VALUES('rebuild')`` here --
    the exact corpus-scaled operation ``ensure_fts`` was fixed to stop doing on every
    boot (``src/database/fts.py``, which records the measured cost on the field's own
    130 GB corpus: 981-1645 s PER RUN). On the boot path that cost recurred once per
    unlock; here it recurs once per IMPORTED BACKUP, so a 16-backup queue paid it
    sixteen times over a corpus that grows with every item -- hours of single-threaded
    codec work, on the largest and most repetitive import a user will ever run.

    It was also redundant AND the check it fed was tautological:
      * REDUNDANT -- ``_merge_articles`` inserts through ``INSERT INTO articles ...
        SELECT``, and the ``article_fts_ai`` trigger fires on those rows exactly as it
        does on ordinary ingest, so the merged articles are already indexed when this
        runs. (The working copy is a snapshot of the live corpus, so it carries the
        FTS table AND its triggers.)
      * TAUTOLOGICAL -- ``COUNT(*) FROM article_fts`` on an EXTERNAL-CONTENT FTS5 table
        reads the CONTENT table (``articles``), never the index (fts.py's own
        "external-content gotcha"), so the old ``fts_rows == articles`` compared
        ``COUNT(*) FROM articles`` against itself. It could not fail, which is why the
        rebuild's removal costs no real coverage: there was none to lose.

    The population probe that DOES mean something is the ``article_fts_docsize`` shadow
    table (one row per indexed document). Comparing it to the article count is a REAL
    check -- it detects a partial or empty index, which the old one could not -- and it
    is what decides the rebuild, so a genuinely incomplete index is still repaired here
    (the restore keeps its "the swapped-in corpus has a complete index" property; it
    just stops paying for it when it already holds).

    A build without the docsize shadow (``columnsize=0``) cannot be probed cheaply:
    fts.py's own precedent applies -- trust the triggers and SKIP rather than risk a
    corpus-scaled rebuild on a false negative -- and the unprovable state is reported
    rather than asserted as a pass."""
    if not has_fts:
        return {"fts_matches_articles": True}
    try:
        indexed = _count(con, "SELECT COUNT(*) FROM article_fts_docsize")
    except Exception:  # noqa: BLE001 - a columnsize=0 build has no docsize shadow
        return {
            "fts_matches_articles": True,
            "fts_indexed": None,
            "fts_rebuilt": False,
            "fts_note": "index population not probeable on this FTS5 build; "
            "the sync triggers are trusted (never rebuilt on a false negative)",
        }
    rebuilt = False
    if indexed != articles:
        # Never FTS5's own 'rebuild': it indexes the stored text raw, which the triggers'
        # delete side would not reproduce for an Arabic, Chinese or Japanese article.
        rebuild_index(con)
        con.commit()
        indexed = _count(con, "SELECT COUNT(*) FROM article_fts_docsize")
        rebuilt = True
    return {
        "fts_indexed": indexed,
        "fts_rebuilt": rebuilt,
        "fts_matches_articles": indexed == articles,
    }


# --------------------------------------------------------------------------- #
#  Verification on the working copy (design §3: the merge gate)
# --------------------------------------------------------------------------- #
def _scoped_check_tables(con, written: set[str]) -> tuple[list[str], list[str]] | None:
    """R827 R7(a): ``(tables to quick_check, tables to foreign_key_check)`` for a write set.

    Quick-checked: every written ordinary table (its indexes come with it), the shadow tables of a written
    virtual table (``<name>_%``), and ``sqlite_master`` always (below). FK-checked: every written
    table, plus every table whose foreign key points at a written one (a deleted parent row leaves its children
    dangling in a table the merge never wrote). None when the set names a table the schema does not hold (it
    was renamed or dropped after the write): the scope is then unknown, and the caller checks the whole file.

    Row 834: ``sqlite_master`` is quick-checked written or not: a partial ``quick_check`` walks the freelist only when
    the schema table is among its trees. And None (the whole file) on every store whose ``auto_vacuum`` is not
    INCREMENTAL, the mode the app creates. Under FULL every commit moves pages of ANY table to the freed slots, so a
    write to one table changes pages of tables it never wrote. Under NONE there is no pointer map, and the pointer map
    is what lets a partial check see a page claimed twice: a page referenced from two trees, or from the freelist and a
    tree, passes ``quick_check(<table>)`` and ``quick_check(sqlite_master)`` alike there (measured; only the whole-file
    walk counts every page's references). Under INCREMENTAL a tree's child or a freelist entry whose pointer-map entry
    names another parent is caught by the partial check that walks it."""
    if int(con.execute("PRAGMA auto_vacuum").fetchone()[0]) != 2:  # 2 = INCREMENTAL
        return None
    rows = con.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()
    ordinary = {str(n) for n, sql in rows if not str(sql or "").lstrip().upper().startswith("CREATE VIRTUAL")}
    virtual = {str(n) for n, sql in rows if str(sql or "").lstrip().upper().startswith("CREATE VIRTUAL")}
    if any(t not in ordinary and t not in virtual and t not in ("sqlite_master", "sqlite_schema") for t in written):
        return None
    check = {t for t in written if t in ordinary}
    for vt in virtual & written:
        check |= {t for t in ordinary if t.startswith(vt + "_")}
    check.add("sqlite_master")  # row 834: the schema AND the freelist (see above)
    # SQLite's own bookkeeping tables are written beside a row with no write the authorizer reports (AUTOINCREMENT's
    # sqlite_sequence, ANALYZE's statistics): always in scope when present, and they are small (security read).
    check |= {t for t in ordinary if t in ("sqlite_sequence", "sqlite_stat1", "sqlite_stat4")}
    fk = {t for t in check if t in ordinary and not t.startswith("sqlite_")}
    for t in sorted(ordinary):
        refs = {str(r[2]) for r in con.execute(f"PRAGMA foreign_key_list({_ident(t)})").fetchall()}  # noqa: S608 - a name from sqlite_master
        if refs & check:
            fk.add(t)
    return sorted(check), sorted(fk)


def _tables_left_out(con, checked: list[str]) -> int:
    """How many of the file's tables with pages a scoped check did not quick-check (row 834). A virtual table has no
    pages of its own (its shadow tables are counted instead), so it is not counted. A function of its own (R163)."""
    rows = con.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()
    paged = {str(n) for n, sql in rows if not str(sql or "").lstrip().upper().startswith("CREATE VIRTUAL")}
    return len(paged - set(checked))


def _quick_check_each(con, tables: list[str]) -> int:
    """How many of ``tables`` fail ``PRAGMA quick_check(<table>)``. A loop of its own, outside the caller's ``try`` (R163)."""
    bad = 0
    for t in tables:
        if con.execute(f"PRAGMA quick_check({_ident(t)})").fetchone()[0] != "ok":  # noqa: S608 - a name from sqlite_master
            bad += 1
    return bad


def _foreign_key_check_each(con, tables: list[str]) -> list:
    """The ``PRAGMA foreign_key_check(<table>)`` rows of every one of ``tables`` (R163: outside the caller's ``try``)."""
    rows: list = []
    for t in tables:
        rows.extend(con.execute(f"PRAGMA foreign_key_check({_ident(t)})").fetchall())  # noqa: S608 - a name from sqlite_master
    return rows


def verify_file(
    working_copy: Path, *, timings: object = None, write_set: set[str] | None = None, full: bool = True
) -> dict:
    """The whole-FILE structural checks: ``quick_check`` + ``foreign_key_check``.

    R827 R7(a): with ``full=False`` and a KNOWN ``write_set`` (from :func:`src.database.connect.watch_writes`),
    an intermediate checkpoint checks only the tables the import wrote (:func:`_scoped_check_tables`):
    ``quick_check(<table>)`` and ``foreign_key_check(<table>)``. The rest of the file is the run's safety net's
    bytes, unchanged, and the whole-file walk runs before the run's final activation. An unknown write set
    (None, or one that holds ``"*"``) is always the whole-file walk. ``file_check`` says which ran.

    SPLIT OUT of :func:`verify_copy` for the import checkpoint (2026-09-07). These
    two ask nothing about any particular merge -- they ask whether the FILE is
    structurally sound, so they cover every merge the file carries, and running them
    once per file is exactly as strong as running them once per merge into it. That
    is what makes a checkpoint interval K > 1 possible without weakening the gate:
    the per-merge checks (:func:`verify_merge`) still run for every item, and this
    walk runs once for the working copy they all landed in.

    ``quick_check`` is a page walk of the entire file (and the working copy PRESERVES
    the live at-rest state, so on an encrypted corpus every one of those pages is
    decrypted); ``foreign_key_check`` is index-driven and, measured, barely feels the
    codec at all. See ``docs/design/IMPORT_PERFORMANCE_2026-08-08.md`` §5 for both
    numbers.
    """
    from src.database.connect import connect as db_connect

    _sub = _sub_timer(timings)
    con = db_connect(working_copy, check_same_thread=False)
    try:
        v: dict = {}
        # The size the page walk below actually traverses. Recorded because a
        # duration alone is not portable between machines or corpus sizes: with
        # this, "2414 s" becomes "17 MB/s", which is the form that can be compared
        # against another box, against the standalone probe, or against itself
        # after the corpus doubles.
        with suppress(OSError):
            v["working_copy_bytes"] = working_copy.stat().st_size
        from src.database.connect import WRITE_SET_UNKNOWN

        scope = (
            _scoped_check_tables(con, write_set)
            if not full and write_set is not None and WRITE_SET_UNKNOWN not in write_set
            else None
        )
        if scope is not None:
            qc_tables, fk_tables = scope
            v["file_check"] = "scoped"
            # row 834: what the scoped check left out, counted (the whole-file walk owed later covers it)
            v["file_check_tables"] = {
                "quick_check": len(qc_tables), "foreign_key_check": len(fk_tables),
                "not_quick_checked": _tables_left_out(con, qc_tables),
            }
            with _sub("verify:quick_check"):
                bad = _quick_check_each(con, qc_tables)
            v["quick_check"] = "ok" if not bad else f"not ok in {bad} table(s)"
            with _sub("verify:foreign_key_check"):
                fk = _foreign_key_check_each(con, fk_tables)
        else:
            v["file_check"] = "full"
            with _sub("verify:quick_check"):
                v["quick_check"] = con.execute("PRAGMA quick_check").fetchone()[0]
            with _sub("verify:foreign_key_check"):
                fk = con.execute("PRAGMA foreign_key_check").fetchall()
        v["foreign_key_violations"] = len(fk)
        v["file_ok"] = v["quick_check"] == "ok" and v["foreign_key_violations"] == 0
        return v
    finally:
        con.close()


def verify_merge(
    working_copy: Path, staged_corpus: Path, batch_id: int, *, timings: object = None
) -> dict:
    """The checks about THIS MERGE: counts, the search index, and the sampled
    content comparison against the artifact this batch came from.

    Every one of these needs ``staged_corpus`` still on disk, which is why they run
    per item rather than at a checkpoint -- an artifact's staging tree is cleaned as
    soon as its item finishes, so deferring the content sample would mean dropping
    it. Split out of :func:`verify_copy` (2026-09-07) with no change to what any of
    them does.
    """
    from src.database.connect import attach
    from src.database.connect import connect as db_connect

    _sub = _sub_timer(timings)
    con = db_connect(working_copy, check_same_thread=False, sqlcipher_host=_staged_keyed(staged_corpus))
    try:
        v: dict = {}
        has_fts = bool(
            con.execute(
                "SELECT 1 FROM sqlite_master WHERE name='article_fts' LIMIT 1"
            ).fetchone()
        )
        with _sub("verify:counts"):
            v["articles"] = _count(con, "SELECT COUNT(*) FROM articles")
            v.update(_verify_fts(con, has_fts, v["articles"]))

        # The merge SUSPENDS the FTS insert trigger and restores it in a finally
        # (see _fts_insert_suspended). This is the net beneath that: a working copy
        # whose trigger is missing must never become the live corpus, because the
        # damage would be SILENT and open-ended -- search would simply stop
        # indexing new articles, with nothing failing and nothing to notice. The
        # index being complete right now (checked above) says nothing about
        # whether the NEXT article will be indexed, so it needs its own check.
        v["fts_trigger_present"] = (not has_fts) or bool(
            con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?",
                (_FTS_INSERT_TRIGGER,),
            ).fetchone()
        )

        # Sampled transfer-integrity check: merged articles' content must equal
        # the staged source's content byte-for-byte (joined on the content hash).
        with _sub("verify:content_sample"):
            attach(con, staged_corpus, "inc")
            bad = _count(
                con,
                "SELECT COUNT(*) FROM ("
                " SELECT m.id FROM merged_rows r"
                " JOIN articles m ON m.id = r.row_id"
                " JOIN inc.articles i ON i.hash = m.hash"
                " WHERE r.batch_id = ? AND r.table_name = 'articles'"
                " AND i.content <> m.content"
                " LIMIT 32)",
                (batch_id,),
            )
        v["sampled_content_mismatches"] = bad
        v["merge_ok"] = (
            v["fts_matches_articles"] and v["fts_trigger_present"] and bad == 0
        )
        return v
    finally:
        con.close()


def verify_copy(
    working_copy: Path,
    staged_corpus: Path,
    batch_id: int,
    *,
    timings: object = None,
    write_set: set[str] | None = None,
    full: bool = True,
) -> dict:
    """Post-merge verification, all on the copy. Any failure aborts the restore
    BEFORE the swap -- the live DB never sees an unverified merge.

    Both halves, composed: :func:`verify_merge` (this batch) and :func:`verify_file`
    (the whole file). Kept as ONE function with its original signature and its
    original output keys so every existing caller, test and persisted report is
    untouched; ``merge_ok`` and ``file_ok`` are additive, and ``ok`` is still the
    conjunction of everything.

    ``timings`` (optional): a StageTimings-like recorder. SPLIT for the same reason
    ``prepare_staged`` is, and with more urgency: this stage runs once per queued
    backup over the WHOLE working copy, so on an 18-backup import it walks a
    growing multi-GB file eighteen times -- and it had never once been observed at
    field scale, because no run had survived long enough to reach it. The aggregate
    alone would not say which half to act on, and the halves are unrelated work:
    ``quick_check`` is a page walk of the entire file (and the working copy
    PRESERVES the live at-rest state, so on an encrypted corpus every one of those
    pages is decrypted), ``foreign_key_check`` is index-driven, and the content
    sample is a bounded join. Optional, so every existing caller and test is
    untouched and a timing failure can never break a restore.
    """
    v = verify_file(working_copy, timings=timings, write_set=write_set, full=full)
    v.update(verify_merge(working_copy, staged_corpus, batch_id, timings=timings))
    v["ok"] = bool(v["file_ok"] and v["merge_ok"])
    return v


# --------------------------------------------------------------------------- #
#  Side files (additive + idempotent; local always wins) and custody chains
# --------------------------------------------------------------------------- #
def _merge_side_files_and_custody(staged: StagedArtifact, report: dict) -> None:
    """The body of the ``side_files_and_custody`` stage.

    Extracted (2026-09-07) because the checkpoint-group path runs it for a HELD item
    too: side files and custody chains merge into ``data_dir()``, not into the
    corpus, so they are neither carried by the working copy nor undone by discarding
    it, and deferring them to the checkpoint would mean dropping them (an item's
    staging tree is gone by then). One body, two call sites — a second copy would be
    the drift this project's ledger records over and over.
    """
    report["side_files"] = merge_side_files(staged)
    if staged.custody_path is not None:
        report["custody"] = merge_custody(staged.custody_path, staged.origin_fingerprint)
    elif getattr(staged, "custody_refused", None):
        # Row 432: refused for its schema when it was staged, in merge_custody's own words and shape.
        report["custody"] = {"entries": 0, "imported": 0, "duplicate": 0, "chains": [], "refused": staged.custody_refused}


def _owed_in_order(ordered: list[int], skip: set[int]) -> list[int]:
    """``ordered`` without the ids in ``skip``, order kept (row 423; ``merged_rows``' primary key means no id repeats). A function of its
    own, not a comprehension in ``reindex_imported_articles``: the list is long (a corpus), so a call per item would cost, and a
    comprehension in a caller's frame leaves its back-edge outside the caller's ``try`` (src/utils/interrupts.py)."""
    return [i for i in ordered if i not in skip]


def _ids_after(all_ids: list[int], after: int) -> list[int]:
    """The ids above ``after``: the id watermark of the ascending fallback order (row 423). A function of its own for the reason above."""
    return [i for i in all_ids if i > after]


#: Row 423: the order the post-import drain analyses a batch in. Newest publication date first, so the recent weeks a reader looks at
#: first are ready first; an undated article after every dated one; the id breaks ties, newest inserted first. The date is the article's
#: own column (R775), read once at the start of the batch. Driven by ``idx_article_published_at`` (a covering scan of the index plus a
#: sort), never by a lookup into each article's row: ``published_at`` sits after ``content`` in the table, so reaching it row by row
#: walks every article's overflow pages (measured, 100k articles of 8 KB, cold: 0.64 s through the rows, 0.15 s through the index).
_BATCH_NEWEST_FIRST_SQL = (
    "SELECT a.id FROM articles a INDEXED BY idx_article_published_at"
    " WHERE a.id IN (SELECT row_id FROM merged_rows WHERE batch_id = :b AND table_name = 'articles')"
    " ORDER BY a.published_at IS NULL, a.published_at DESC, a.id DESC"
)
#: The same order for a store without that index (it reads each article's row: slower, never wrong).
_BATCH_NEWEST_FIRST_NO_INDEX_SQL = (
    "SELECT a.id FROM merged_rows m JOIN articles a ON a.id = m.row_id"
    " WHERE m.batch_id = :b AND m.table_name = 'articles'"
    " ORDER BY a.published_at IS NULL, a.published_at DESC, a.id DESC"
)
#: The batch's ids that name no article any more (an imported article deleted since: ``merged_rows`` has no cascade). They go last; the
#: pass counts them out as absent, which is what lets such a batch be stamped done. A rowid probe each, no article row read.
_BATCH_ABSENT_SQL = (
    "SELECT m.row_id FROM merged_rows m WHERE m.batch_id = :b AND m.table_name = 'articles'"
    " AND NOT EXISTS (SELECT 1 FROM articles a WHERE a.id = m.row_id) ORDER BY m.row_id DESC"
)
#: The fallback order (row 423): ascending id, the order whose id watermark is an exact cursor. Used when the stamps cannot be the cursor.
_BATCH_BY_ID_SQL = "SELECT row_id FROM merged_rows WHERE batch_id = :b AND table_name = 'articles' ORDER BY row_id"


def _batch_in_drain_order(session, batch_id: int, *, newest_first: bool) -> list[int]:
    """The batch's article ids in the order the drain analyses them (row 423): newest first, then the absent ids; or ascending id."""
    from sqlalchemy import text

    if not newest_first:
        return [int(r[0]) for r in session.execute(text(_BATCH_BY_ID_SQL), {"b": batch_id}).fetchall()]
    has_index = session.execute(
        # The app's own index (models.py): on articles, not partial. Any other index under that name gets the read through the rows.
        text(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_article_published_at' AND tbl_name = 'articles'"
            " AND upper(sql) NOT LIKE '% WHERE %'"
        )
    ).fetchone()
    sql = _BATCH_NEWEST_FIRST_SQL if has_index else _BATCH_NEWEST_FIRST_NO_INDEX_SQL
    ordered = [int(r[0]) for r in session.execute(text(sql), {"b": batch_id}).fetchall()]
    ordered.extend(int(r[0]) for r in session.execute(text(_BATCH_ABSENT_SQL), {"b": batch_id}).fetchall())
    return ordered


def _write_batch_report(working: Path, batch_id: int, report: dict) -> None:
    """The body of the ``report_json_write`` stage — extracted for the same reason
    as :func:`_merge_side_files_and_custody`, and used by both paths."""
    from src.database.connect import connect as db_connect

    body = json.dumps({k: v for k, v in report.items() if k != "plan"})  # before the connection: a comprehension under the try is the shape this avoids
    con = db_connect(working, check_same_thread=False)
    try:
        con.execute(
            "UPDATE main.merge_batches SET report_json = ? WHERE id = ?",
            (body, batch_id),
        )
        con.commit()
    finally:
        con.close()


#: The ``app_state`` keys that ARE settings, carried by ``_carry_live_settings``: the ``settings.*`` namespaces, the agenda
#: preferences and the interface language; plus the search history, which that module names (``is_history_key``) so that no
#: other module does. Every other key stays as the snapshot has it: the records ABOUT CORPUS TABLES (the spell-index build note,
#: the qualification repair records and the recheck marker) go the way those tables go, so a note and its table stay together.
_CARRIED_SETTINGS_KEYS = ("settings.", "agenda.", "ui.")


def _carry_live_settings(working: Path) -> dict:
    """Bring the LIVE corpus's settings (the ``app_state`` rows named in ``_CARRIED_SETTINGS_KEYS``, and the one row the search-history
    module names through ``is_history_key``) into the working copy, as late as the swap allows.

    The swap makes the working copy the live corpus, and ``app_state`` is not merged (local wins entirely, ``_MERGE_IGNORED``),
    so the settings that came out of a restore were whatever the SNAPSHOT held. Anything written to the live file after the
    snapshot was thrown away by the swap: a legacy ``app_settings.json`` migrated into the row by a settings read, a setting
    saved from the Settings page during a long import, and in a checkpoint group (a CARRIED working copy that takes no snapshot
    of its own) all of it since the first item's snapshot. Local data never gives way on import (R100), so the rows are read
    from the live file now and written over the working copy's.

    UPSERT ONLY: a key the live file no longer has stays as the snapshot had it (nothing deletes a key today). The keys that are
    not settings are left as the snapshot has them and named in ``left_as_snapshot`` when they differ. A failure changes nothing,
    is reported by CLASS ONLY (and logged as a warning), and the swap goes on exactly as it did before this existed.

    The history predicate is imported lazily from ``src.api.search_advanced``, which outside the API pulls in fastapi and registers
    its background job at import; the import is inside the try for that reason, and a failure leaves the history as the snapshot has it.

    THE GAP THIS DOES NOT CLOSE BY ITSELF: a settings save that commits after this read and before the file is replaced would be
    lost (settings writers hold neither the corpus lease nor a guard of the swap window). It is closed by the CALLER:
    :func:`_carry_and_swap` holds settings writes (``kv_store.hold_writes``) from before this read to the replace, so such a save
    waits and lands in the new file. Called without that hold, the gap is open again."""
    from src.backup.sqlite_backup import live_db_path
    from src.database.connect import connect as db_connect

    try:
        live = live_db_path()
        if not Path(live).exists():
            return {"carried": 0, "of": 0, "why": "no live corpus file"}
        src_con = db_connect(live, check_same_thread=False, read_only=True)
        try:
            has = src_con.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'app_state'"
            ).fetchone()
            rows = (
                [tuple(r) for r in src_con.execute("SELECT key, value, updated_at FROM app_state")]
                if has
                else []
            )
        finally:
            src_con.close()
        try:
            from src.api.search_advanced import is_history_key
        except Exception as exc:  # noqa: BLE001 - the settings still travel; only the history stays as the snapshot has it
            _LOG.warning("settings carry cannot ask the history module for its key (%s)", type(exc).__name__)

            def is_history_key(key: str) -> bool:  # noqa: ARG001
                return False

        settings = kept(rows, lambda r: str(r[0]).startswith(_CARRIED_SETTINGS_KEYS) or is_history_key(str(r[0])))
        others = kept(rows, lambda r: r not in settings)
        if not rows:
            return {"carried": 0, "of": 0}
        dst = db_connect(working, check_same_thread=False)
        try:
            dst.execute(
                "CREATE TABLE IF NOT EXISTS app_state "
                "(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT)"
            )
            have = {r[0]: r[1] for r in dst.execute("SELECT key, value FROM app_state")}
            changed = kept(settings, lambda r: have.get(r[0]) != r[1])
            for key, value, updated_at in changed:
                dst.execute(
                    "INSERT INTO main.app_state (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (key, value, updated_at),
                )
            dst.commit()
        finally:
            dst.close()
        out: dict = {"carried": len(changed), "of": len(settings)}
        left = sorted(str(r[0]) for r in others if have.get(r[0]) != r[1])
        if left:
            out["left_as_snapshot"] = left
        return out
    except Exception as exc:  # noqa: BLE001 - the swap must go on as before; the class says why, the engine's words stay out
        _LOG.warning("settings carry skipped before the swap (%s)", type(exc).__name__)
        return {"carried": 0, "skipped": type(exc).__name__}


#: Row 833: the piece of the settings hold's budget a long swap asks for at a time, so a Stop is seen between pieces.
_SWAP_HOLD_PIECE_S = 1.0


def _waited_for_a_named_gate_holder(
    stop_point: Callable[[], None] | None = None, on_busy: Callable[[], None] | None = None
) -> bool:
    """After the hold of settings writes could not start (:class:`KvWriteBusy`): may it be tried again? Row 833: only in a long swap
    (``stop_point`` given) and only while ANOTHER thread holds the write gate (the save in flight is queued behind it). Then this
    waits, outside the hold so settings saves go on meanwhile, in quarter seconds until that thread lets go (``stop_point`` raises
    at a Stop, ``on_busy`` says what it waits for) and answers True: the hold is tried again with its bound counted afresh. False
    (refused as before) when nothing names a holder: the gate is free, or this thread or the swap's checkpoint holds it. Nothing
    grows while it waits."""
    if stop_point is None or _gate_held_by_another() is None:
        return False
    while True:  # the guard-clause form (src/utils/interrupts.py)
        stop_point()
        if _gate_held_by_another() is None:
            break
        if on_busy is not None:
            on_busy()
        _swap_sleep(0.25)
    return True


def _carry_and_swap(
    working: Path,
    target: Path,
    report: dict,
    *,
    stop_point: Callable[[], None] | None = None,
    on_busy: Callable[[], None] | None = None,
    comes_back: bool = False,
    check: Callable[[], None] | None = None,
) -> None:
    """The settings carry and the replace, under ONE hold of settings writes, then the settings cache emptied.

    A settings save (``kv_set_json``) holds neither the corpus lease nor a guard of the swap window, and reads its file through a raw
    connection, so without a hold one that commits between :func:`_carry_live_settings`' read and the replace is lost: it returns
    success, the in-process cache serves it, and the value reverts at the next start. ``kv_store.hold_writes`` closes that: a save
    that starts meanwhile WAITS (``OO_KV_WRITE_WAIT_S``) and lands in the new file, or is refused with nothing written (the API
    answers a 503 whose detail the UI shows); the ones already in flight are waited for first. The cache is emptied before the hold
    ends, and a reader that began before the replace cannot re-fill it afterwards (the cache's epoch).

    WHY NOT THE SINGLE-WRITER GATE. The first build held ``write_lock()`` here and the independent read measured what that costs: the
    file steps of ``swap_in_corpus`` wait (up to ``_SWAP_HANDLE_WAIT_S``) for every handle on the live file to close, and some threads
    check a connection out first and only then wait for the gate (an ORM session that reads before it writes, ``hold_write_window``,
    ``checkpoint_wal``). With the gate held they keep the handle while they wait for it, so the restore waits for a thread that waits
    for the restore, every writer in the app stands still, and the swap fails with the sharing violation it would have got past
    (a Windows lock, measured). The settings hold takes NO lock the gate or the corpus knows about, so those threads still get the free
    gate, are refused as stale and let go, exactly as before; and it works with ``OO_WRITE_GATE=0``.

    WHERE THE HOLD STARTS. After :func:`_checkpoint_before_swap` returned (it holds nothing now, but a settings save is not what it
    waits for either way). A restore that cannot start the hold within ``_SWAP_SETTINGS_HOLD_S`` (a save is in flight, perhaps queued
    behind a long writer for the gate) refuses and nothing was written to the corpus; ``0`` does not wait at all. Row 833: unless
    ``stop_point`` is given and another thread holds the gate: then it waits for that thread until it lets go or a Stop
    (:func:`_waited_for_a_named_gate_holder`).

    ANOTHER PROGRAM ON THE FILE (row 1678): ``LibraryOpenElsewhere``, never swapped under. ``comes_back``: the caller waits for that
    program and calls again, so Windows' own refusal (it does not say who holds the file) is waited for in short pieces between which the
    caller sees a Stop, and raised the same way."""
    from src.config.kv_store import (
        KvHoldTaken,
        KvLockStuck,
        KvWriteBusy,
        hold_writes,
        kv_invalidate,
    )
    from src.database.library_generation import LibraryBusy
    from src.database.shut_out import LibraryOpenElsewhere

    with ExitStack() as hold:
        try:
            # Row 833: a long swap (``stop_point``) asks for the hold in pieces of about a second inside the same budget, so a Stop
            # pressed while a save is still in flight is seen within a second, not at the end of the budget.
            held = False
            hold_ends = _swap_clock() + _SWAP_SETTINGS_HOLD_S
            while True:  # the guard-clause form (src/utils/interrupts.py)
                if held:
                    break
                if stop_point is not None:
                    stop_point()
                piece = _SWAP_SETTINGS_HOLD_S if stop_point is None else max(0.0, min(_SWAP_HOLD_PIECE_S, hold_ends - _swap_clock()))
                try:
                    hold.enter_context(hold_writes(piece))
                    held = True
                except KvWriteBusy:
                    if stop_point is None or _swap_clock() >= hold_ends:
                        if not _waited_for_a_named_gate_holder(stop_point, on_busy):
                            raise
                        hold_ends = _swap_clock() + _SWAP_SETTINGS_HOLD_S
        except KvWriteBusy:
            raise RestoreRefused(
                sentence.said(
                    "a setting was still being saved after {SWAP_SETTINGS_HOLD_S:.0f}s (your corpus is being written to) "
                    "— nothing was written to your corpus. Let the running job finish, and import again.",
                    SWAP_SETTINGS_HOLD_S=sentence.judged(_SWAP_SETTINGS_HOLD_S),
                )
            ) from None
        except KvHoldTaken:
            # A second restore reached the switch while the first was holding settings writes (audit 0.5.0, item 13): the same refusal as its
            # neighbours (another writer is active), not a bare RuntimeError that the API reported as "restore failed". Nothing was written yet.
            raise RestoreRefused(
                "another restore is already switching your corpus — nothing was written to your corpus. Wait for it to finish, then import again."
            ) from None
        except KvLockStuck:
            # The settings lock was left held by an operation that ended without letting it go (R144(b)): nothing waits it out, and the
            # words are fixed (the lock's own text names an operation, a kind of thread and a time, none of which a restore repeats). Without this
            # the restore ended as a failure.
            raise RestoreRefused(
                "the settings lock was left held by an operation that has ended, so settings writes cannot be held for the switch — nothing "
                "was written to your corpus. Restart Open Omniscience, then import again."
            ) from None
        # Carry the settings the live file holds NOW into the copy that is about to become it, as late as the swap allows: under the
        # hold nothing can be saved to the live file between this read and the replace.
        before = report.get("settings_carry") or {}
        carry = report["settings_carry"] = _carry_live_settings(working)
        if before.get("carried"):  # a round that had to wait for another program brought these over already
            carry["carried"] = min(carry["carried"] + before["carried"], carry.get("of", before.get("of", before["carried"])))
        try:
            # The engine is disposed, the live log names cleared and the file replaced inside ONE window (swap_in_corpus), in
            # which no connection is being opened and every connection made before it is refused: a save that waited out the
            # restore fails loudly instead of committing into a file nobody reads (the deep read of E3, B1 and NEW-1).
            swap_in_corpus(working, target, check=check, handle_wait_s=_SWAP_HANDLE_PIECE_S if comes_back else None)
        except LibraryOpenElsewhere:
            raise
        except LibraryBusy:
            raise RestoreRefused(
                "a connection to your corpus was still being opened or used when the file was to be switched, so nothing was "
                "switched — nothing was written to your corpus. Import again."
            ) from None
        except OSError as exc:
            if not comes_back or not _file_is_locked(exc):
                raise
            raise LibraryOpenElsewhere from None
        finally:
            kv_invalidate()  # whatever the old file held is no longer the file: the next read goes to the one that is live


def _log_lines(path: Path) -> tuple[list[str], list[int]]:
    """The lines of a log (a backup's member, or the live file) that are text, and the byte size of each line that is NOT valid UTF-8 (withheld).

    A log with bytes that are not text (one a crash cut in the middle of a multi-byte character, or one an older build wrote in another encoding) must
    not end the restore (``UnicodeDecodeError``) and must not lose every line it still holds. A line that is not text CANNOT BE CHECKED for the
    passphrase, so it is withheld whole, never repaired: the export side does the same (``scrubbed_copy``), and a repair that turns the bad bytes into
    U+FFFD can leave most of a key that no longer matches the scrub in a log that the next backup carries out. The caller writes a sentence per
    withheld line (:func:`_withheld_sentence`). A log that is all text is read exactly as before; the unreadable case splits on the same line
    boundaries (the bytes are decoded with ``surrogateescape`` first, so a bad byte becomes a lone surrogate in ITS line only). The size counts the
    line WITHOUT its ending (the export's sentence counts the ending: the same line reads one byte smaller here). Raises ``OSError`` as
    ``read_text`` does."""
    try:
        return path.read_text("utf-8").splitlines(), []
    except UnicodeDecodeError:
        pass
    lines: list[str] = []
    withheld: list[int] = []
    for line in path.read_bytes().decode("utf-8", "surrogateescape").splitlines():
        try:
            line.encode("utf-8")
        except UnicodeEncodeError:  # a lone surrogate: a byte that was not UTF-8
            withheld.append(len(line.encode("utf-8", "surrogateescape")))
        else:
            lines.append(line)
    return lines, withheld


def _withheld_sentence(size: int) -> str:
    """What a restore writes in the live log in place of a line it could not check (a fixed sentence: the size, never any of the line)."""
    return f"[a line of {size:,} bytes is not merged: it is not valid UTF-8, so it cannot be checked for the passphrase]"


#: Row 603: the only names a "state" or "logs" member may have, from the SAME tuples the writers read
#: (``artifact._STATE_FILES``/``_LOG_FILES``, which never lose an entry): a backup's manifest is foreign input, and a member of
#: either role is written into the data folder, so its role must never carry it anywhere else. Every other name is refused,
#: reported as not restored, and stays in the backup; keys and annotations are placed only by their own handlers.
_STATE_NAMES = frozenset(_STATE_FILES)
_LOG_NAMES = frozenset(f"logs/{n}" for n in _LOG_FILES)
#: The fixed code a refused member is reported with (the import report says it in words: ``import_reports``).
_SIDE_NOT_APP = "not_an_app_file"
#: The fixed code of a settings file an import leaves in the backup because this computer has none (row 1487, R1188).
_SIDE_SETTINGS_STAY = "settings_stay_local"


def merge_side_files(staged: StagedArtifact) -> dict:
    report: dict = {}
    base = data_dir()

    state: dict = {}
    for name, path in staged.member_paths("state"):
        if name in state:
            continue  # listed twice (the single-file path allows it): merged once, and its entry says what that one did
        if name not in _STATE_NAMES:
            state[name] = {"action": "refused", "reason": _SIDE_NOT_APP}
            continue
        local = base / name
        if name in ("calendar_feed_imports.json", "calendar_feed_checks.json"):
            try:
                incoming = json.loads(path.read_text("utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                # A store an earlier crash cut in the middle of a multi-byte character is carried into a backup as it is, and reading it raises
                # ``UnicodeDecodeError`` (a ``ValueError``, neither of the other two): it ended the whole import here, before the live corpus was
                # touched. A cut document is not a document, so there is nothing to merge: skipped and reported, as ``events.feeds._load_json``
                # has read the live store since R397.
                state[name] = {"action": "skipped", "reason": "unreadable in artifact"}
                continue
            from src.events.feeds import merge_imported_store

            state[name] = merge_imported_store(name, incoming)
        elif name not in _SETTINGS_FILES:
            state[name] = {"action": "refused", "reason": _SIDE_NOT_APP}  # a name added to _STATE_FILES needs a branch of its own
        elif not local.exists():
            # Row 1487 (R1188): never placed, whoever signed the backup. The app reads such a file as saved settings, so placing it
            # changed the connection, the proxy and the consent choices of a computer that had not saved its own.
            state[name] = {"action": "not_restored", "reason": _SIDE_SETTINGS_STAY}
        else:
            try:
                same = local.read_bytes() == path.read_bytes()
            except OSError:
                same = False
            state[name] = {
                "action": "kept-local",
                "differs": not same,
                "note": "settings are never overwritten by a merge; adopt manually if wanted",
            }
    report["state"] = state

    ann: dict = {"imported_authors": 0, "kept_local": 0, "errors": []}
    # R800 / row 339: the artifact's signature is checked against the key the artifact carries, which proves only that
    # its bytes are unchanged since they were signed, never who signed them. The trust flags of imported authors are
    # the user's web-of-trust decisions, so they are applied automatically ONLY from an artifact this installation
    # signed. From any other key they are withheld, counted and named with the signer's key; one click (default no)
    # applies them later. Everything else in the artifact imports as before.
    signed_here = False
    if staged.signature_state == "verified":
        from src.reporting.evidence import is_this_installations_key

        signed_here = is_this_installations_key(staged.origin_fingerprint) is True
    withheld_authors: list[str] = []
    for raw_name, path in staged.member_paths("annotations"):
        # Route on the name as the staging join reads it (member_path drops "." segments and doubled "/"): routed on its
        # spelling, "annotations/./imported/x.json" missed the imported-record branch below and its bytes (trust flag
        # included) were written as they came, past the R800 gate and the author_id check. Only what this app writes as an
        # annotations member is restored (the store writes annotations/mine.json and annotations/imported/<id>.json); any
        # other name is refused and reported, never written.
        parts = PurePosixPath(raw_name).parts
        name = "/".join(parts)
        is_record = len(parts) == 3 and parts[:2] == ("annotations", "imported") and name.endswith(".json")
        if not is_record and name != "annotations/mine.json":
            ann["errors"].append(f"{raw_name!r}: refused, not an annotations file (nothing was written)")
            continue
        local = base / name
        if not is_record:
            # Row 1052 (R1024): your own annotations MERGE with the backup's, by annotation (when made, about what, which kind, which value):
            # yours win on a conflict, nothing of yours is removed, and the counts are reported. Before, a local file of any size (even one
            # a damaged read had just emptied, row 1028) was kept whole and every annotation in the backup was dropped without a word.
            try:
                from src.annotations.store import merge_mine

                # R800's rule for authored assertions: only a backup this installation signed adds to a set that already holds annotations
                # (they would go out signed as yours); from any other, what it would add is counted as withheld and named in the report.
                counts = merge_mine(json.loads(path.read_text("utf-8")), signed_here=signed_here)
            except (OSError, ValueError, UnicodeDecodeError, RecursionError) as exc:
                # StateFileUnavailable is an OSError: the local file could not be read just now, so nothing was merged into it.
                ann["errors"].append(f"{name}: not merged ({record_text(exc)})")
                continue
            ann["mine"] = counts
            if counts["added"]:
                ann["restored_mine"] = True
            continue
        if local.exists():
            ann["kept_local"] += 1
            continue
        if is_record:
            # The member is an imported-author RECORD, not a signed bundle: it was
            # written by import_bundle AFTER verification, so its manifest+signature
            # were stripped and it CANNOT be re-verified (its signature was checked at the
            # original import, provenance kept in verify_reason). Re-passing it to
            # import_bundle rejected it as malformed -> every imported author silently
            # failed to restore. Adopt the verified record directly instead, mirroring
            # how mine.json restores; the artifact's own signature vouches for the
            # payload, and local always wins (only adopted when no local record exists).
            try:
                from src.annotations.store import adopt_imported_record

                record = json.loads(path.read_text("utf-8"))
                # Honour the record's own trust flag ONLY for an artifact THIS
                # installation signed (signed_here above, R800). Any other artifact's
                # imported authors are adopted UNtrusted with the decision withheld
                # (a verified other key: offered to the user as one click). The
                # author_id is validated inside adopt_imported_record (path-traversal
                # guard), so a crafted id is reported here, never written.
                res = adopt_imported_record(
                    record,
                    allow_trusted=signed_here,
                    withheld_signer=staged.origin_fingerprint if staged.signature_state == "verified" else None,
                )
                if res.get("trust_withheld"):
                    withheld_authors.append(str(res.get("author_id")))
                if res.get("adopted"):
                    ann["imported_authors"] += 1
                else:
                    ann["kept_local"] += 1
            except Exception as exc:  # noqa: BLE001 - each author independent, reported
                ann["errors"].append(f"{name}: {record_text(exc)}")
    if withheld_authors:
        offered = staged.signature_state == "verified"
        ann["trust_withheld"] = {
            "count": len(withheld_authors),
            "authors": withheld_authors,
            "signer": staged.origin_fingerprint if offered else None,
            "reason": (
                "this backup was signed with a key this installation did not make, so its trust decisions are not applied "
                "without a click"
                if offered
                else "this backup's signature was not verified, so its trust decisions are not applied"
            ),
            "offered": offered,  # one click in the web-of-trust list applies them; an unverified backup gets no offer
        }
    report["annotations"] = ann

    logs: dict = {}
    logs_refused: dict[str, str] = {}
    for name, path in staged.member_paths("logs"):
        if name not in _LOG_NAMES:
            # kept apart from ``logs``, which is keyed by the log's file name: "app_errors.jsonl" refused must never take the
            # entry of "logs/app_errors.jsonl" merged, nor the other way round
            logs_refused[name] = _SIDE_NOT_APP
            continue
        fname = Path(name).name
        if fname in logs:
            continue  # listed twice: appended once, and its entry says what that one did
        if not member_segment_is_safe(fname):  # on Windows "C:x" joined to the data dir is a path on drive C:, outside it
            logs[fname] = {"refused": "unsafe member name"}
            continue
        local = base / fname
        try:
            incoming_lines, withheld = _log_lines(path)
        except OSError as exc:
            # said, not skipped in silence: a restore report with no entry for a log reads as "there was no such log". Never read, so there
            # is no duplicate count (null, not 0); the words are never empty (an empty text would read as success), the class names it then
            logs[fname] = {"appended": 0, "duplicate": None, "read_failed": exception_text(exc, typed=False) or type(exc).__name__}
            continue
        existing: set[str] = set()
        if local.exists():
            try:
                existing = set(_log_lines(local)[0])
            except OSError:
                existing = set()
        # a restored backup's lines are scrubbed WHOLE before they join the live log (a backup an older build made can hold a key)
        incoming_lines = [scrubbed(ln) for ln in incoming_lines]
        # dedupe the incoming lines too: when the held passphrases cannot be read every line comes out as the same withheld sentence
        fresh = list(dict.fromkeys(ln for ln in incoming_lines if ln and ln not in existing))
        # one sentence per line this restore could not check, written whatever the log already holds: they are not lines to dedupe or to
        # count as duplicates, they are this restore saying what it left out
        sentences = [_withheld_sentence(size) for size in withheld]
        write_failed: str | None = None
        if fresh or sentences:
            try:
                with open(local, "a", encoding="utf-8") as fh:
                    fh.write(
                        f'{{"merged_from": "{staged.origin_fingerprint[:16]}",'
                        f' "lines": {len(fresh) + len(sentences)}}}\n'
                    )
                    fh.write("\n".join(fresh + sentences) + "\n")
            except OSError as exc:
                # A log is diagnostics, not the corpus: one that cannot be appended to (a file that cannot be opened for writing, a full disk)
                # is REPORTED and the stage goes on, as the documents and rings below do. What reached the file before the failure is not
                # known, so nothing is called appended and the words say what failed (never empty: an empty text would read as success).
                write_failed = exception_text(exc, typed=False) or type(exc).__name__
        logs[fname] = {"appended": 0 if write_failed else len(fresh), "duplicate": len(incoming_lines) - len(fresh)}
        if write_failed:
            logs[fname]["write_failed"] = write_failed
        if withheld:
            logs[fname]["undecodable_lines_withheld"] = len(withheld)  # not in appended or duplicate: each is a sentence in the log instead
    report["logs"] = logs
    if logs_refused:
        report["logs_refused"] = logs_refused

    # Generated, non-reconstructable JSON documents: persisted Bulletin editions and
    # the persisted import reports. Both are collected into the artifact by
    # artifact._collect_members; until now only the collection side existed for
    # import_reports, so every restore carried them and silently dropped them on the
    # floor. A member exported with no handler is worse than one not exported: the
    # manifest says it travelled, and nothing says it did not land.
    #
    # ADDITIVE, never overwrite. Both filenames embed a timestamp plus a random id,
    # so a same-name collision means the same file; and a local document is the
    # user's own record — a merge that replaced it would rewrite history to import
    # history, which is the one thing an additive restore must never do.
    docs: dict = {}
    for role, subdir in (("bulletin", "bulletin/editions"), ("import_reports", "import_reports")):
        restored = 0
        kept_local = 0
        refused: list[str] = []
        for name, path in staged.member_paths(role):
            # Member names become filesystem paths, so they are guarded here even
            # though verify already checked them: EVERY name-to-path field runs
            # through a guard, not only the ones that motivated the rule.
            rel = Path(name)
            # compared by parts: the name is spelled with "/" (member_paths), str() of it on Windows is spelled with "\\", which no
            # subdir matched (row 109); and parts never let "bulletin/editionsX" pass for "bulletin/editions"
            want = tuple(subdir.split("/"))
            # row 603 sweep: both stores write flat "<name>.json" files, so exactly one segment below the folder, a .json one
            if (
                rel.is_absolute()
                or ".." in rel.parts
                or rel.parts[: len(want)] != want
                or len(rel.parts) != len(want) + 1
                or not rel.name.endswith(".json")
            ):
                refused.append(name)
                continue
            local = base / rel
            if local.exists():
                kept_local += 1
                continue
            try:
                local.parent.mkdir(parents=True, exist_ok=True)
                _replace_file_bytes(local, path.read_bytes())
                restored += 1
            except OSError as exc:
                refused.append(f"{name}: {exception_text(exc, typed=False)}")
        docs[role] = {"restored": restored, "kept_local": kept_local, "refused": refused}
    report["documents"] = docs

    report["keys"] = _restore_key_members(staged, base)

    report["rings"] = _restore_ring_members(staged, base)
    return report


#: The key files a restore can read, by the end of their name: the evidence key (``keys/evidence_ed25519.pem``) and the
#: custody and annotation signers' PAIRS (``keys/<who>_ed25519.pem`` with ``keys/<who>_ml_dsa_65.key``).
_KEY_FORMS = (("_ed25519.pem", "ed25519"), ("_ml_dsa_65.key", "ml_dsa"))

_KEY_NOT_OPENED = (
    "no passphrase this restore had opens it (this install's own, and any given for the backup or its corpus): it was "
    "wrapped under another one, such as OO_KEY_PASSPHRASE, or the file is damaged or of a kind this app does not write; "
    "it is not written and stays in the backup"
)
_KEY_NO_PQC = (
    "an ML-DSA key no passphrase this restore had opens, and it is not the length of a plaintext ML-DSA-65 key, so "
    "without the post-quantum library here it cannot be read; it is not written and stays in the backup"
)
#: The length of a PLAINTEXT ML-DSA-65 key file (public key + secret key, FIPS 204: 1952 + 4032 bytes). Only the
#: restore on an install WITHOUT the post-quantum library uses it, to tell a plaintext key from a wrapped one no
#: passphrase opens (a wrap is 44 bytes longer); the signer reads the length from the library itself, and the PQC lane
#: pins this constant against it (tests/test_custody_signing.py).
_MLDSA65_PLAIN_LEN = 1952 + 4032
_KEY_PAIR_RACED = (
    "another caller made the other half of its key pair while the restore ran, and a pair is placed whole or not "
    "at all; it is not written and stays in the backup"
)


def _raced_half(name: str) -> dict:
    """The not-placed entry for a half of a pair another caller raced (both places a restore can find that say it the same way)."""
    return {"name": name, "reason": _KEY_PAIR_RACED}


_KEY_NOT_SAME = "the copy wrapped for this install did not read back as the same key; it is not written"
_KEY_HELD_UNUSABLE = (
    f"{UNENCODABLE_PASSPHRASE}, so no key can be wrapped under this install's passphrase; it is not written and "
    "stays in the backup"
)
_KEY_PAIR_HALF = (
    "the other half of its key pair is not placed, and a pair is placed whole or not at all (half of one would sign "
    "as neither install); it is not written and stays in the backup"
)
_KEY_UNSAFE_NAME = "the name is not a file directly in keys/; it is not written"
_KEY_EVIDENCE_PKCS8 = (
    "a password-protected PEM, a form the evidence signer never reads, and this install holds no passphrase to wrap "
    "it under in a form it does read; it is not written and stays in the backup"
)
_EVIDENCE_KEY_FILE = "evidence_ed25519.pem"
#: The key files this app writes: another spelling of one of them (case, a trailing dot or space) is refused, since on a
#: filesystem that ignores those it IS that file (R801).
#: R808 (row 379): ONE list with the erase, ``src.safety.data_scope.APP_KEY_NAMES`` (R806/R807), less the restored-key
#: markers beside the signers' Ed25519 keys, which only this installation writes (R801, R816).
_APP_KEY_FILES = frozenset(n for n in _data_scope.APP_KEY_NAMES if n.endswith(tuple(suffix for suffix, _kind in _KEY_FORMS)))
#: R808 (row 379): a restore places ONLY these names in keys/, the same exact names an erase treats as the app's own
#: (``src.safety.data_scope.APP_KEY_NAMES``, R806/R807: a keys folder holding anything else is kept as not the app's);
#: everything else the backup's keys folder carries is not written, is counted, and stays in the backup.
_KEY_NOT_APP = "not a key this app creates; it is not written and stays in the backup"
#: How many of those are listed by name (each name made printable and cut); the count covers every one.
_KEY_NOT_APP_LISTED = 50
_KEY_NAME_SHOWN_MAX = 120
#: R811: the kinds of key file each signer of this app writes (two for custody and annotations, Ed25519 alone for the
#: evidence signer), from the same names; a signer's files are placed all together or not at all.
_KEY_KINDS: dict[str, frozenset[str]] = {
    who: frozenset(kind for name in _APP_KEY_FILES for suffix, kind in _KEY_FORMS if name == f"{who}{suffix}")
    for who in {name[: -len(suffix)] for name in _APP_KEY_FILES for suffix, _kind in _KEY_FORMS if name.endswith(suffix)}
}
#: Row 384: a member at an app key name that is not a regular file (a folder, a pipe, a device, a link) or is larger than
#: any key file is never read past that check: refused, and the import goes on
_KEY_UNREADABLE = (
    "not a regular file, or larger than any key file, so it was not read; it is not written and stays in the backup"
)
#: Row 1293: a carried Ed25519 key file refused before it is parsed (src/custody/pem_bounds.py), once per backup, since
#: no passphrase changes the answer
_KEY_TOO_LARGE_TO_PARSE = (
    "larger than any Ed25519 key file this app reads, so it was not read; it is not written and stays in the backup"
)
_KEY_KDF_REFUSED = (
    "a password-protected key that asks for more key-derivation work than this app ever writes, so it was not read; it "
    "is not written and stays in the backup"
)
_KEY_NOT_A_FORM_WRITTEN = (
    "not one Ed25519 private key in a form this app writes (another kind of key, several in one file, a password "
    "protection this app never used, or a damaged file), so it was not read; it is not written and stays in the backup"
)
_KEY_PAIR_LONE = "only one half of this key pair was in the backup; it is not written and stays in the backup"
#: R811 (a security read of row 386): a manifest may list one name twice; no copy of it is placed, nor the rest of its pair
_KEY_LISTED_TWICE = "the backup lists this key file more than once; no copy is written, and it stays in the backup"
_KEY_PAIR_MISMATCH = "the two halves of this key pair do not match; neither is written, and they stay in the backup"
#: R811 (3), with the R800 label; {name} is always the app's own file name, never one from the backup
_KEY_NONE_HERE = (
    'This installation has no key named {name}, and the one in the backup was not placed, so records signed by it '
    'will show as "Signed by another installation".'
)
#: R1142 (row 1304): the same note for the custody key. What is unknown is whose the records are: no key was restored to
#: compare them with, so the sentence never says another installation signed them.
_CUSTODY_KEY_NONE_HERE = (
    "This installation has no key named {name}, and none was restored from the backup. Whether custody records signed by "
    "the backup's key are your own cannot be checked here: key not restored."
)
#: The signers whose Ed25519 key a restore places alone when the backup's install never had the other half (R1142).
_ED25519_ALONE_OK = frozenset({"custody"})
#: One restore of key files at a time in this process (R801): two at once could let one take back the marker the
#: other relies on before it places a key.
_KEY_RESTORE_LOCK = threading.Lock()
_KEY_MARKER_CARRIED = (
    "this installation writes this marker itself when a restore places a key here; a marker carried in a backup is never "
    "written"
)
#: R816 (2): the restored-key marker beside a signer's key could not be written, so its pair is not placed (fail closed)
_KEY_MARKER_UNWRITTEN = (
    "the note that marks this key as restored from a backup could not be written beside it, and a restored key without "
    "that note would be counted as this installation's own; it is not written and stays in the backup"
)
#: How a carried key that is placed was written (:func:`_reseal_key`).
_KEY_PLACED_HOW = ("as_carried", "resealed", "still_encrypted")


def _key_slot(file_name: str) -> tuple[str, str] | None:
    """``(who, kind)`` for a key file name this app writes (``custody_ed25519.pem`` -> ``("custody", "ed25519")``)."""
    for suffix, kind in _KEY_FORMS:
        if file_name.endswith(suffix) and len(file_name) > len(suffix):
            return file_name[: -len(suffix)], kind
    return None


def _ed25519_public(key: object) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)  # type: ignore[attr-defined]


def _reseal_key(
    kind: str, local: Path, raw: bytes, candidates: list[bytes | None], held: bytes | None
) -> tuple[bytes, str, str | None, int] | str:
    """``(bytes to place, how, public key, opener)`` for one carried key file; or, for a key that is not to be
    written, why (fixed words that hold no secret and no key byte). ``opener`` is the index in ``candidates`` of the
    passphrase that opened it (an index, so no secret travels further than this function).

    ``how`` is one of :data:`_KEY_PLACED_HOW`: ``as_carried`` (already in the form this install writes: wrapped
    under ``held``, or plaintext when nothing is held), ``resealed`` (the SAME key sealed under ``held``, read back
    with ``held`` and compared with the key BEFORE anything is written, as
    :func:`src.custody.keyfile.replace_in_place` does for a key wrapped in place), or ``still_encrypted``: an
    install that holds no passphrase never gets a carried ENCRYPTED key written in the clear (R613); the bytes are
    placed exactly as carried and the import report says how to unlock them; except an evidence key that is a
    password-protected PEM, which the evidence signer never reads under any passphrase, so it is not written. The
    public key is the Ed25519 one as hex (the value an evidence bundle carries), ``None`` for an ML-DSA file.

    Each candidate passphrase is tried in turn (a wrong one costs one scrypt). Never raises for a file it cannot read
    (a wrong passphrase, a damaged file, a PEM of an algorithm the library does not know: the import goes on and the
    key is reported), and never logs.
    """
    from src.custody import signing

    if kind == "ml_dsa" and not signing.PQC_AVAILABLE:
        return _move_wrapped_mldsa(raw, candidates, held)
    if kind == "ed25519":
        from src.custody import pem_bounds

        # row 1293: the refusals no passphrase changes are made once, before any parse; and a PEM that is not
        # password-protected reads the same under every candidate, so it is parsed once
        try:
            pem_bounds.check_before_any_parse(raw)
        except pem_bounds.KeyTooLarge:
            return _KEY_TOO_LARGE_TO_PARSE
        except pem_bounds.KdfRefused:
            return _KEY_KDF_REFUSED
        except pem_bounds.Refused:  # another algorithm, several blocks, a scheme this app never wrote, or damaged
            return _KEY_NOT_A_FORM_WRITTEN
        if signing._PEM_START in raw and not pem_bounds.needs_a_passphrase(raw):
            candidates = candidates[:1]
    for i, cand in enumerate(candidates):
        try:
            if kind == "ed25519":
                key, form = signing.parse_ed25519_key(local, raw, cand)
                public: str | None = _ed25519_public(key).hex()
            else:
                pk, sk, form = signing.parse_mldsa_key(local, raw, cand)
                public = None
        except signing.NotEd25519KeyError:  # row 1293: opened, and of another algorithm (never "no passphrase opened it")
            return _KEY_NOT_A_FORM_WRITTEN
        except Exception:  # noqa: BLE001 - SigningError, and what the library raises for a file it cannot read: not this passphrase
            continue
        if kind == "ml_dsa" and not _mldsa_halves_match(pk, sk):
            return _KEY_PAIR_MISMATCH  # R811 (1): its public key is not the one its secret key signs for
        if (form == "wrapped" and cand == held) or (form == "plaintext" and held is None):
            return raw, "as_carried", public, i
        if held is None:  # R613: never decrypted to disk on an install that holds no passphrase
            if form == "pkcs8" and local.name == _EVIDENCE_KEY_FILE:
                return _KEY_EVIDENCE_PKCS8
            return raw, "still_encrypted", public, i
        try:
            if kind == "ed25519":
                sealed = signing.seal_ed25519_key(key, held)
                back, _form = signing.parse_ed25519_key(local, sealed, held)
                same = _ed25519_public(back) == _ed25519_public(key)
            else:
                sealed = signing.seal_mldsa_key(pk, sk, held)
                pk2, sk2, _form = signing.parse_mldsa_key(local, sealed, held)
                same = (pk2, sk2) == (pk, sk)
        except Exception:  # noqa: BLE001 - the sealed copy does not read back: nothing is written
            return _KEY_NOT_SAME
        return (sealed, "resealed", public, i) if same else _KEY_NOT_SAME
    return _KEY_NOT_OPENED


def _mldsa_halves_match(pk: bytes, sk: bytes) -> bool:
    """R811 (1): an ML-DSA key file's public key is the one its secret key signs for (one sign-and-verify round trip
    over fixed bytes, through the verifier the app itself uses). Only called where the post-quantum library is here."""
    from src.custody import signing

    probe = b"open-omniscience restore: does this ML-DSA public key belong to this secret key"
    try:
        return signing._mldsa_verify(signing._mldsa, pk, probe, signing._mldsa.sign(sk, probe))
    except Exception:  # noqa: BLE001 - a secret key the library will not sign with matches nothing
        return False


#: FIPS 204 ML-DSA-65: the public key's length, and where the secret key keeps tr = SHAKE256(public key) (64 bytes)
_MLDSA65_PK_LEN = 1952
_MLDSA65_TR = slice(_MLDSA65_PK_LEN + 64, _MLDSA65_PK_LEN + 128)


def _mldsa65_tr_matches(data: bytes) -> bool:
    """R811 (1) without the post-quantum library (a security read of row 386): an ML-DSA-65 key file (public key then
    secret key) whose secret key does not carry the hash of its public key (FIPS 204 keeps tr = SHAKE256(pk) inside the
    secret key) holds a public key from another pair. Plain hashlib, so it runs where the library is absent; it catches
    a foreign or swapped public key, not a secret key altered elsewhere (the round trip where the library is here does)."""
    import hashlib

    if len(data) != _MLDSA65_PLAIN_LEN:
        return False
    return hashlib.shake_256(data[:_MLDSA65_PK_LEN]).digest(64) == data[_MLDSA65_TR]


def _move_wrapped_mldsa(raw: bytes, candidates: list[bytes | None], held: bytes | None) -> tuple[bytes, str, None, int] | str:
    """The ML-DSA key file of a pair, on an install WITHOUT the post-quantum library (the optional extra).

    Its wrap is the custody signer's own AES-256-GCM over the public and secret key, which needs no ML-DSA code to
    open or to make again, so a WRAPPED key is moved under this install's passphrase as it is (byte for byte through
    the read-back) and its pair is restored whole; on an install that holds no passphrase it is placed as carried,
    still encrypted (R613). A file no candidate opens is a PLAINTEXT key when it is exactly the plaintext length
    (:data:`_MLDSA65_PLAIN_LEN`, the rule the signer applies with the library): it is placed as carried where nothing
    is held, and wrapped under the held passphrase (and read back) where one is. Any other file is refused. The opener
    index of a plaintext key is 0 and is never read (only a still-encrypted key's opener is reported).
    """
    from src.custody import signing

    for i, cand in enumerate(candidates):
        if not cand:
            continue
        try:
            data = signing._unwrap(raw, cand)
        except Exception:  # noqa: BLE001 - the GCM tag check: not this passphrase
            continue
        if not _mldsa65_tr_matches(data):
            return _KEY_PAIR_MISMATCH
        if cand == held:
            return raw, "as_carried", None, i
        if not held:
            return raw, "still_encrypted", None, i  # R613: never decrypted to disk on an install that holds no passphrase
        sealed = signing.seal_mldsa_key(data, b"", held)  # the wrap of public + secret key as one run of bytes
        try:
            back = signing._unwrap(sealed, held)
        except Exception:  # noqa: BLE001 - the sealed copy does not read back: nothing is written
            return _KEY_NOT_SAME
        return (sealed, "resealed", None, i) if back == data else _KEY_NOT_SAME
    if len(raw) != _MLDSA65_PLAIN_LEN:
        return _KEY_NO_PQC
    if not _mldsa65_tr_matches(raw):
        return _KEY_PAIR_MISMATCH
    if not held:
        return raw, "as_carried", None, 0  # a plaintext key on an install that writes plaintext: as carried
    sealed = signing.seal_mldsa_key(raw, b"", held)
    try:
        back = signing._unwrap(sealed, held)
    except Exception:  # noqa: BLE001 - the sealed copy does not read back: nothing is written
        return _KEY_NOT_SAME
    return (sealed, "resealed", None, 0) if back == raw else _KEY_NOT_SAME


def _restore_key_members(staged: StagedArtifact, base: Path) -> dict:
    """One at a time (``_KEY_RESTORE_LOCK``, R801); see :func:`_restore_key_members_now`."""
    with _KEY_RESTORE_LOCK:
        return _restore_key_members_now(staged, base)


def _restore_key_members_now(staged: StagedArtifact, base: Path) -> dict:
    """Place the artifact's key files (role ``keys``) that this install does not have, wrapped under THIS install's
    passphrase (R448).

    The existing identity ALWAYS wins: a key this install already has is kept, and the placement itself refuses to
    replace one (:func:`src.custody.keyfile.create_new`: a private copy, then a hard link into place), so a key that
    an export or a signer created while the restore ran is never overwritten (it used to be checked with
    ``exists()`` and then replaced with ``os.replace``, which lost a key created in between). A signer's two files
    are ONE identity, so a pair is placed whole or not at all, and not at all when this install has either half:
    half of one grafted onto the other half would sign as neither install. A custody key made with post-quantum
    signing off (the default), or without its library, never had a second half (R1142, row 1304): it is placed, with its restored-key marker, and listed
    in ``no_post_quantum_half``; one the backup's log shows signing with both halves has LOST one, and is refused as before.

    A carried key is wrapped under the passphrase of the install that wrote the backup. Placed as it was, it blocked
    every export and backup here until someone moved it aside. So each one is opened with the passphrases this
    restore has (this install's held one, its live database passphrase when ``OO_KEY_PASSPHRASE`` is what is held,
    then the source corpus's and the backup's, see :attr:`StagedArtifact.key_passphrases`) and written the way this
    install writes its own: wrapped under its passphrase. An install that holds NO passphrase never gets a carried
    encrypted key written in the clear (R613): the bytes are placed exactly as carried, still encrypted, and listed
    in ``still_encrypted`` with the passphrase that opened them BY ROLE (the backup's, the corpus's), so the import
    report can say how to unlock them (set ``OO_KEY_PASSPHRASE`` to it and restart); a carried plaintext key is
    placed as carried there too. One that none of the passphrases opens is NOT written, and
    is reported by name with the reason: it stays in the backup, and a key placed where it cannot be opened is worse
    than none (the next export makes a new key; the import report says so). Every Ed25519 key placed is listed in
    ``identities`` with its public key, because this install now signs as the backup's identity.

    A stated limit: the two files of a pair are placed one after the other, so a signer that starts in between can
    still meet one placed half and make the missing one itself. It makes it with the same refusing create, so neither
    overwrites the other: the restore names the half it lost as ``kept_local`` and places no more of that pair. An
    ``OSError`` writing a key leaves the stage, as it always did, so the import fails before the live corpus is
    touched; the halves of that pair this call already placed are taken back first (only while each is still the file
    this call made), so a full disk never leaves half an identity for the next signer to complete with a key of its own.
    """
    from src.custody import keyfile
    from src.custody.signing import SigningError
    from src.custody.signing import _passphrase as held_key_passphrase
    from src.database.connect import get_passphrase
    from src.reporting.evidence import RESTORED_KEY_MARKER_SUFFIX as _RESTORED_MARKER_SUFFIX
    from src.reporting.evidence import mark_key_as_restored, restored_marker_lock
    from src.shared_text import said

    out: dict = {
        "restored": [],
        "resealed": [],
        "still_encrypted": [],
        "identities": [],
        "no_post_quantum_half": [],
        "kept_local": [],
        "not_placed": [],
        "written_as": "",
        "method": (
            "a key this install has is kept, and a signer's key pair is placed whole or not at all (a custody key made "
            "without a post-quantum half is whole on its own, and no_post_quantum_half names it); a carried key is "
            "opened with the passphrases this restore has and written the way this install writes its own; resealed "
            "names the ones written in another form than they were carried; still_encrypted names the ones placed "
            "exactly as carried, still encrypted, because this install holds no passphrase to wrap them under, with "
            "the passphrase that opens them by what it was given as (never the passphrase); "
            "identities gives the public key of each Ed25519 key placed; not_placed are not written and stay in the "
            "backup; only the key files this app creates are ever placed, and not_app_keys counts the other files the "
            "backup's keys folder carried (the first ones are listed in not_placed)"
        ),
    }
    members = staged.member_paths("keys", keep_links=True)  # row 384: a broken link is listed as not read, never dropped
    if not members:
        return out
    held: bytes | None = None
    held_unusable = False
    try:
        held = held_key_passphrase()
    except SigningError:
        held_unusable = True  # this install's passphrase cannot be written as UTF-8: nothing can be wrapped under it
    out["written_as"] = (
        "nothing (this install's passphrase cannot be used to wrap a key)"
        if held_unusable
        else "wrapped under this install's passphrase"
        if held
        else (
            "as carried: this install holds no passphrase, so an encrypted key stays encrypted (never written in the "
            "clear) and a plaintext one stays plaintext"
        )
    )
    candidates: list[bytes | None] = [held] if held else []
    roles: list[str] = ["this install's"] if held else []  # what each candidate is, by name: never the passphrase
    # a reader that sets no roles (or fewer) leaves the rest named "given": the list is at least as long as the passphrases
    given_roles = [*staged.key_passphrase_roles, *(["given"] * len(staged.key_passphrases))]
    for given, role in ((get_passphrase(), "this install's database"), *zip(staged.key_passphrases, given_roles, strict=False)):
        if not given:
            continue
        try:
            p = passphrase_bytes(given)
        except ValueError:
            continue  # it cannot be written as UTF-8, so no key was ever wrapped under it
        if p not in candidates:
            candidates.append(p)
            roles.append(role)
    if not candidates:
        candidates.append(None)  # nothing held, nothing given: only a plaintext key can be read
        roles.append("none")

    keys_dir = base / "keys"
    # R801: while this install has no evidence key, ANY key file this restore places could land on that name (another
    # case, a trailing dot, a short name), so the marker is written BEFORE the first one is placed and settled at the
    # end by which file sits at the evidence key's name (_settle_restore_marker): never a restored key without it
    made_marker: tuple[Path, tuple[int, int, int, int]] | None = None
    placed_names: list[str] = []  # every key file this restore placed, by name (the marker is settled on whether any was)
    # the look and the write under the marker lock, the one load_or_create_signing_key makes its key and drops the
    # marker under (row 370: across processes on this data folder too): a key an export makes, in this process or
    # another, is either seen here (no marker) or made after (and drops this marker)
    with restored_marker_lock(keys_dir / _EVIDENCE_KEY_FILE):
        if not os.path.lexists(keys_dir / _EVIDENCE_KEY_FILE):
            marker = mark_key_as_restored(keys_dir / _EVIDENCE_KEY_FILE, backup_key=staged.origin_fingerprint)
            if marker is not None:
                with suppress(OSError):
                    made_marker = (marker, keyfile.identity(os.lstat(marker)))

    pairs: dict[str, list[tuple[str, Path, str]]] = {}
    not_app = 0
    respelled: set[str] = set()  # the app key names the backup carried under another spelling (each refused)

    def refuse(name: str, reason: dict) -> None:
        # R808: every member refused by its name (not a key this app creates, a marker, an unsafe spelling) is counted,
        # and only the first few are listed, under a name made printable and cut, since whoever made the backup chose it
        nonlocal not_app
        not_app += 1
        if not_app <= _KEY_NOT_APP_LISTED:
            out["not_placed"].append({"name": _shown_key_name(name), **reason})

    for name, path in members:
        rel = Path(name)
        canon = rel.name.casefold().rstrip(" .")
        if rel.parent == Path("keys") and canon.endswith(_RESTORED_MARKER_SUFFIX.casefold()):
            # R801: the restored-key marker, or any other spelling of a name beside the evidence key, is this install's
            # own: a backup never places, replaces or removes one
            refuse(name, said("reason", _KEY_MARKER_CARRIED))
            continue
        # another spelling of a key file this app writes (case, trailing dot or space) is refused like an unsafe name:
        # on a filesystem that ignores them it IS that key, placed past every check made by name; so is a name that
        # is not written the one way a path is ("keys/./x", "keys//x"), which reaches the same file by another spelling
        if (
            rel.is_absolute()
            or ".." in rel.parts
            or rel.parent != Path("keys")
            or rel.as_posix() != name
            or (canon != rel.name and canon in _APP_KEY_FILES)
        ):
            if canon in _APP_KEY_FILES:
                respelled.add(canon)
            refuse(name, {"reason": _KEY_UNSAFE_NAME})
            continue
        slot = _key_slot(rel.name) if rel.name in _APP_KEY_FILES else None
        if slot is None:
            # R808: not a key this app creates (another name, or a file that is no key at all): never placed, so the
            # keys folder an erase finds holds only the app's own names
            refuse(name, said("reason", _KEY_NOT_APP))
            continue
        pairs.setdefault(slot[0], []).append((name, path, slot[1]))

    lone = 0
    for who, halves in sorted(pairs.items()):
        names = [name for name, _path, _kind in halves]
        has_local = any(
            (keys_dir / f"{who}{suffix}").exists() or (keys_dir / f"{who}{suffix}").is_symlink()
            for suffix, _kind in _KEY_FORMS
        )
        if len({name for name, _path, _kind in halves}) != len(halves):
            # a name listed twice (literally, or once with "\\"): which copy is meant cannot be told, so none is placed
            for name in sorted(set(names)):
                why = _KEY_LISTED_TWICE if names.count(name) > 1 else _KEY_PAIR_HALF
                out["not_placed"].append({"name": name, **said("reason", why)} if why == _KEY_LISTED_TWICE else {"name": name, "reason": why})
            _say_no_key_here(out, who, keys_dir)
            continue
        kinds = {kind for _name, _path, kind in halves}
        # R1142 (row 1304): an install with post-quantum signing off (the default), or without its library, makes the
        # Ed25519 key alone. That is its whole
        # identity, not half of one, so it is placed like a pair (marker first, under the lock) and marked in the report.
        # Not when the backup held the other half under a refused spelling, nor beside an ML-DSA file alone here.
        ml_dsa_file = f"{who}_ml_dsa_65.key"
        ed25519_alone = (
            who in _ED25519_ALONE_OK
            and kinds == {"ed25519"}
            and ml_dsa_file not in respelled
            and (os.path.lexists(keys_dir / f"{who}_ed25519.pem") or not os.path.lexists(keys_dir / ml_dsa_file))
        )
        if kinds != _KEY_KINDS[who] and not ed25519_alone:
            # R811: one half of a signer's pair is never placed on its own (the existing key here, if any, is untouched)
            lone += len(names)
            for name in names:
                out["not_placed"].append({"name": name, **said("reason", _KEY_PAIR_LONE)})
            _say_no_key_here(out, who, keys_dir)
            continue
        if has_local:
            out["kept_local"].extend(names)  # the existing identity ALWAYS wins, both halves of it
            continue
        placeable: list[tuple[str, bytes, str, str | None, int]] = []
        refused: dict[str, str] = {}
        for name, path, kind in halves:
            raw = _read_key_member(path)
            if raw is None:
                refused[name] = _KEY_UNREADABLE  # row 384: neither raised nor read to its end
                continue
            sealed = _KEY_HELD_UNUSABLE if held_unusable else _reseal_key(kind, base / name, raw, candidates, held)
            if isinstance(sealed, str):
                refused[name] = sealed
            else:
                placeable.append((name, *sealed))
        if ed25519_alone and not refused and _custody_key_had_pq_half(staged, placeable[0][3]):
            # R811 still: this key signed with both halves, so the backup holds one half of it
            lone += 1
            refused[names[0]] = _KEY_PAIR_LONE
        if refused:
            if _KEY_PAIR_MISMATCH in refused.values():
                # R811 (1): neither half is placed; the mismatch is said on the ML-DSA file it is in, and the other half
                # keeps its own reason, or the pair's
                for name in names:
                    own = refused.get(name, _KEY_PAIR_HALF)
                    out["not_placed"].append({"name": name, **said("reason", own)} if own == _KEY_PAIR_MISMATCH else {"name": name, "reason": own})
            else:
                for name in names:
                    out["not_placed"].append({"name": name, "reason": refused.get(name, _KEY_PAIR_HALF)})
            _say_no_key_here(out, who, keys_dir)
            continue
        # R811 (2): a pair is placed whole or not at all; what this call placed is reported only once all of it is
        made: list[tuple[Path, tuple[int, int, int, int]]] = []  # the halves THIS call created, and which file each is
        done: list[tuple[str, str, str | None, int]] = []
        raced: str | None = None
        marker_made: tuple[Path, tuple[int, int, int, int]] | None = None  # the marker THIS call wrote beside the pair
        # R816 (R801 for every signing key a restore places): the custody and annotation pairs get the marker beside their
        # Ed25519 key, written BEFORE the pair is placed and under the lock the signer makes its own key under, so the
        # look for a key here, the marker and the pair are one step. A marker that cannot be written places no pair (a key
        # here without its marker would read as this installation's own); the evidence key's marker is written above.
        with restored_marker_lock(keys_dir / f"{who}_ed25519.pem") if who != "evidence" else nullcontext():
            if who != "evidence":
                here = kept(names, lambda name: os.path.lexists(base / name))
                if here:
                    # a signer made a key of its own since the look above: theirs wins, and no half of this pair goes beside it
                    out["kept_local"].extend(here)
                    for name in names:
                        if name in here:
                            continue  # the guard-clause form (src/utils/interrupts.py): the loop's back-edge stays inside the lock
                        out["not_placed"].append(_raced_half(name))
                    continue
                try:
                    pair_marker = mark_key_as_restored(
                        keys_dir / f"{who}_ed25519.pem", backup_key=staged.origin_fingerprint, no_pq_half=ed25519_alone
                    )
                except OSError:
                    for name in names:
                        out["not_placed"].append({"name": name, **said("reason", _KEY_MARKER_UNWRITTEN)})
                    _say_no_key_here(out, who, keys_dir)
                    continue
                if pair_marker is not None:
                    # one that cannot be looked at stays: a marker left over costs a click, never a trust decision
                    with suppress(OSError):
                        marker_made = (pair_marker, keyfile.identity(os.lstat(pair_marker)))

            for name, data, how, public, opener in placeable:
                local = base / name
                try:
                    placed = _place_key_file(local, data)
                except BaseException:
                    # a full disk, an I/O error, an interrupt: no half identity is left behind for the next signer
                    _take_back_pair(made, marker_made, keys_dir / f"{who}_ed25519.pem")
                    raise
                if not placed:
                    raced = name
                    break
                try:
                    made.append((local, keyfile.identity(os.lstat(local))))
                except FileNotFoundError:
                    pass  # gone already (or placed under another spelling of the name): nothing at this name to take back
                except OSError:
                    # the file just made is there but cannot be looked at, so it could not be taken back later: stop here,
                    # as for a write error (a security read of row 386)
                    _take_back_pair(made, marker_made, keys_dir / f"{who}_ed25519.pem")
                    raise
                done.append((name, how, public, opener))
            if raced is not None:
                _take_back_pair(made, marker_made, keys_dir / f"{who}_ed25519.pem")  # still under the lock
        if raced is not None:
            # another caller made this key while the restore ran: theirs wins, and the halves this call had already
            # placed are taken back above (only while each is still the file this call made), so no pair is left half ours
            out["kept_local"].append(raced)
            for name in names:
                if name != raced:
                    out["not_placed"].append(_raced_half(name))
            continue
        for name, how, public, opener in done:
            placed_names.append(name)
            out["restored"].append(name)
            if how == "resealed":
                out["resealed"].append(name)
            elif how == "still_encrypted":
                out["still_encrypted"].append({"name": name, "opened_with": roles[opener]})
            if public is not None:
                out["identities"].append({"name": name, "ed25519_public_key": public})
            if ed25519_alone:
                out["no_post_quantum_half"].append(name)
    out["lone_halves"] = lone
    out["not_app_keys"] = {"count": not_app, "listed": min(not_app, _KEY_NOT_APP_LISTED)}
    _settle_restore_marker(keys_dir / _EVIDENCE_KEY_FILE, made_marker, bool(placed_names))
    return out


def _read_key_member(path: Path) -> bytes | None:
    """Row 384: a key member's bytes, or ``None`` when the name is not a regular file (a folder, a pipe, a device, a
    link: refused without blocking and without following it, :func:`src.backup.regular_file.open_regular`) or holds
    more than any key file (:data:`src.custody.keyfile.MAX_KEY_FILE_BYTES`, read at most one byte past it, as row
    341 reads a key). Never raises for what the backup holds at that name."""
    from src.backup.regular_file import open_regular
    from src.custody.keyfile import MAX_KEY_FILE_BYTES

    try:
        with open_regular(path) as f:
            raw = f.read(MAX_KEY_FILE_BYTES + 1)
    except OSError:
        return None
    return None if len(raw) > MAX_KEY_FILE_BYTES else raw


def _shown_key_name(name: str) -> str:
    """A member name from the backup as the report may show it: every non-printing character escaped (a newline, a
    bidi override) and cut to :data:`_KEY_NAME_SHOWN_MAX` characters, saying how much was left out."""
    from src.reporting.console_text import console_safe

    text = console_safe(name)
    if len(text) <= _KEY_NAME_SHOWN_MAX:
        return text
    return text[:_KEY_NAME_SHOWN_MAX] + f" ... (+{len(text) - _KEY_NAME_SHOWN_MAX} more characters)"


def _say_no_key_here(out: dict, who: str, keys_dir: Path) -> None:
    """R811 (3): when a signer's key from the backup is not placed and this installation has no Ed25519 key of that
    signer (the one records show the signer by), say what it means; the restore never makes a key itself."""
    from src.shared_text import said

    if not os.path.lexists(keys_dir / f"{who}_ed25519.pem"):
        if who == "custody":
            out.setdefault("notes", []).append(said("note", _CUSTODY_KEY_NONE_HERE, name=f"{who}_ed25519.pem"))
        else:
            out.setdefault("notes", []).append(said("note", _KEY_NONE_HERE, name=f"{who}_ed25519.pem"))


def _hybrid_entry_of(src, table: str, public: str) -> bool:
    """Whether ``table`` of a staged custody log is there and holds an entry ``public`` signed together with an ML-DSA key."""
    if not src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (table,)).fetchone():
        return False
    found = src.execute(
        f"SELECT 1 FROM {table} WHERE instr(signature_json, ?) > 0"  # noqa: S608  # nosec B608 # one of two literal names
        " AND instr(signature_json, '\"hybrid\"') > 0 LIMIT 1",
        (public,),
    ).fetchone()
    return found is not None


def _custody_key_had_pq_half(staged: StagedArtifact, public: str | None) -> bool:
    """R1142 (row 1304): whether the backup's custody log holds an entry, its own or imported, this Ed25519 key signed
    together with an ML-DSA key: then the key is half of an identity whose other half the backup lost. True too when the log was refused or
    cannot be read: a key that may have lost its other half is not placed. A backup with no log, or an empty one, says
    nothing, and the key is taken as whole. The text is matched, not parsed: one pass, no row brought into memory. It
    decides only whether the key is placed, never whose it is (a placed key counts as another installation's, R816)."""
    from src.backup.staged_key import StagedKeyError, check_staged_schema, db_errors, open_staged

    if getattr(staged, "custody_refused", None) or not public:
        return True
    # both drivers' errors: a staged log is sealed, and sqlcipher3's share no base class with sqlite3's
    unreadable: tuple[type[BaseException], ...] = (*db_errors(), StagedKeyError, OSError)
    if staged.custody_path is None:
        return False
    try:
        src = open_staged(staged.custody_path)
        try:
            check_staged_schema(src)
            # the second holds the key's older entries when the backup's install had itself restored the key
            return any(_hybrid_entry_of(src, table, public) for table in ("custody_entries", "custody_imported_entries"))
        finally:
            src.close()
    except unreadable:
        return True


def _settle_restore_marker(
    evidence: Path, made_marker: tuple[Path, tuple[int, int, int, int]] | None, placed_any: bool
) -> None:
    """R801: the marker this restore wrote stays whenever an evidence key now exists and this restore placed any key
    file at all: which file that is cannot be told by the name it was carried under (on a filesystem that ignores
    case, or Windows' trailing dots and short names, another spelling lands on the same file), nor safely by the file
    (an export may rewrite a key in place meanwhile). It goes again (only while it is still the one this call wrote)
    when no evidence key exists, or when this restore placed nothing, so an export's own key made meanwhile keeps no
    marker. A key of this install's own that an export made while the restore placed another key keeps it: that costs
    a click, never a trust decision."""
    from src.reporting.evidence import restored_marker_lock

    if made_marker is None:
        return
    with restored_marker_lock(evidence):  # row 370: the look at the key and the take-back as one step, across processes
        if not placed_any or not os.path.lexists(evidence):
            _take_back_key_files([made_marker])


def _take_back_pair(
    made: list[tuple[Path, tuple[int, int, int, int]]],
    marker: tuple[Path, tuple[int, int, int, int]] | None,
    ed25519: Path,
) -> None:
    """R816: take back the key halves this restore placed, then the restored-key marker it wrote, and the marker only once
    no Ed25519 key is left at ``ed25519``: a half that stays (another caller rewrapped it meanwhile, or its removal failed)
    keeps its marker, so it never reads as this installation's own. The marker outlives the key, as it precedes it."""
    _take_back_key_files(made)
    if marker is None:
        return
    try:
        os.lstat(ed25519)
    except FileNotFoundError:
        _take_back_key_files([marker])
    except OSError:
        pass  # not known to be gone: the key may still be there, so its marker stays (fail closed)


def _take_back_key_files(made: list[tuple[Path, tuple[int, int, int, int]]]) -> None:
    """Remove the key files this restore created, each only while it is still the file the restore made (device,
    inode, size and modification time, :func:`src.custody.keyfile.identity`): one that another caller has since
    replaced or rewritten is theirs and stays. Never raises, so the error that called this is the one the stage
    leaves with."""
    from src.custody import keyfile

    # Under the key-file lock, like every other change to a key file's name, and the removal flushed to its folder:
    # a power cut could otherwise bring back half a pair, which the next signer would complete with a key of its own.
    for path, ident in made:
        with suppress(OSError), keyfile.KEY_FILES_LOCK:
            if keyfile.identity(os.lstat(path)) == ident:
                path.unlink()
                keyfile.flush_key_folder(path.parent, path.name)


def _place_key_file(local: Path, data: bytes) -> bool:
    """Create ``local`` holding ``data`` unless a file is there; ``False`` when one is (it is never replaced).

    Only that refusal is an answer: any other ``OSError`` (a full disk, a ``keys`` that is a file) leaves the stage."""
    from src.custody import keyfile

    local.parent.mkdir(parents=True, exist_ok=True)
    try:
        keyfile.create_new(local, data)
    except FileExistsError:
        return False
    return True


def _restore_ring_members(staged: StagedArtifact, base: Path) -> dict:
    """Place the artifact's LOCAL rings; carry its SHIPPED rings without placing them.

    Q409 = b puts every ring in the backup. They come back by two opposite rules,
    because they are two different kinds of thing:

    * A **local** ring file is the operator's own (``S04-06``'s auto-loaded Wikidata
      rings, and anything a future session adds). It is restored into
      ``<data dir>/rings/`` under the standing additive rule -- never over an existing
      local file, temp-then-rename so an interrupted placement leaves nothing
      half-written for the loader to parse.
    * A **shipped** ring file belongs to a RELEASE, and the release you are running is
      the one whose rings are correct for it. Placing an old backup's copy would be the
      exact regression the gate's design note names ("a restored backup's shipped rings
      must never override a newer release's shipped rings"), so it is carried, counted
      and reported -- an old artifact still RECORDS the vocabulary that produced its
      groupings, which is what makes its groupings readable years later -- and never
      written anywhere. Reported rather than silently skipped, because "we chose not to
      place this" and "there was nothing to place" are different facts.

    The member NAME is a filesystem path here, so it passes the same
    ``_require_safe_manifest_names`` guard every other member does, on the verify path
    AND the restore path -- one guard, not a second one written for this member.
    ``_safe_ring_target`` re-checks containment anyway, because a guard reached from
    somewhere else is not a guard on this function.
    """
    from src.backup.artifact import _RINGS_LOCAL_PREFIX, _RINGS_SHIPPED_PREFIX

    out: dict = {
        "restored": [],
        "kept_local": [],
        "carried_not_placed": [],
        "refused": [],
        "method": (
            "local rings are placed additively into <data dir>/rings/; shipped rings "
            "are carried as a record and never override the running release's own"
        ),
    }
    placed_any = False
    for name, path in staged.member_paths("rings"):
        if name.startswith(_RINGS_SHIPPED_PREFIX):
            out["carried_not_placed"].append(name)
            continue
        if not name.startswith(_RINGS_LOCAL_PREFIX):
            # An unknown ring-member shape: refused BY NAME rather than guessed at.
            out["refused"].append({"name": name, "reason": "unknown ring member prefix"})
            continue
        # row 603 sweep: the app writes ONE local ring file, so only that name is placed (any other stays in the backup)
        target = _safe_ring_target(base, name[len(_RINGS_LOCAL_PREFIX):]) if name == _ring_local_member() else None
        if target is None:
            out["refused"].append({"name": name, "reason": "unsafe ring member name"})
            continue
        if target.exists():
            out["kept_local"].append(name)
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _replace_file_bytes(target, path.read_bytes())
        except OSError as exc:
            out["refused"].append({"name": name, "reason": f"write failed: {exception_text(exc, typed=False)}"})
            continue
        out["restored"].append(name)
        placed_any = True

    if placed_any:
        # A ring file changed under three lru_cache(maxsize=1) loaders that have never
        # had a runtime invalidation, because nothing could change one while the app
        # ran. Clearing only load_rings() would leave _index/_multi_index serving the
        # old set, so a term would resolve on one surface and not another.
        try:
            from src.analytics.equivalence import invalidate_ring_caches

            invalidate_ring_caches()
            out["caches_invalidated"] = True
        except Exception as exc:  # noqa: BLE001 - a cache clear must never undo a committed restore
            log_failure(_LOG, "ring cache invalidation after restore failed", exc, level=logging.WARNING)
            out["caches_invalidated"] = False
    return out


def _ring_local_member() -> str:
    """The one local ring member name the backup writers produce (``artifact._ring_members``)."""
    from src.analytics.equivalence import local_rings_path
    from src.backup.artifact import _RINGS_LOCAL_PREFIX

    return f"{_RINGS_LOCAL_PREFIX}{local_rings_path().name}"


def _safe_ring_target(base: Path, rel: str) -> Path | None:
    """``<data dir>/rings/<rel>`` when ``rel`` really stays inside it, else ``None``.

    Containment by ``is_relative_to``, never a string prefix: a sibling directory
    shares one (``…/rings-old`` starts with ``…/rings``), which is the recorded
    containment trap."""
    root = (base / "rings").resolve()
    if not rel or rel.startswith("/") or "\\" in rel:
        return None
    candidate = (root / rel).resolve()
    if not candidate.is_relative_to(root):
        return None
    return candidate


def _touched_source_ids(session, batch_ids: int | list[int] | None) -> list[int] | None:
    """The sources whose ``Source.article_count`` these batches could have changed (ruling R25).

    ONE BATCH OR SEVERAL. A lone import brings one batch into the live corpus; the checkpoint
    of a held group (K > 1) brings every held item's batch in with its own, in one swap, and
    each of them can have moved a counter -- :func:`_swap_group` says which. Scoping to the
    checkpoint's own batch alone left the held items' sources stale and reported as exact
    (2026-09-27: a counter reading 2 over 5 articles). ``None`` in means the group could not
    be derived, and comes straight back out as ``None``, the caller's cue to reconcile
    everything -- the same widening an underivable scope gets below.

    WHY THIS IS DERIVED AND NOT CARRIED. The obvious source is the merge's own
    ``temp.map_sources``, and PR 3 recorded that as the blocker: it is a TEMP table on the
    merge connection, gone by the time this post-swap session runs, so scoping "meant
    threading several thousand lines through the restore path". **It does not.**
    ``merged_rows`` is DURABLE provenance the merge already writes for every row it inserts,
    it survives the atomic swap, and the post-swap re-index already reads it to find this
    batch's articles. So the touched set is one query against a table that is already there,
    with nothing threaded and no potentially-86,470-element list carried through a
    serialised report.

    TWO POPULATIONS, and the second is not redundant:

    * sources that GAINED articles -- the additive merge inserted articles onto existing
      sources mapped by domain, without touching their counter (finding S6);
    * sources the merge INSERTED -- a brand-new source whose articles all turned out to be
      duplicates still arrives with a NULL counter that needs its first value.

    RETURNS ``None`` WHEN THE SET CANNOT BE DERIVED, and the caller must read that as
    "reconcile everything", never "reconcile nothing". The asymmetry is the whole reason
    this function has a third return value: an unscoped reconcile is slow, while a silently
    empty scope leaves ``Source.article_count`` stale-LOW and, being non-NULL, the read
    fallback never fires -- a wrong count displayed as exact, which is the precise defect S6
    was raised about. Slow and right beats fast and wrong. An empty LIST is different again
    and means what it says: this batch touched nothing, so there is nothing to verify.
    """
    if batch_ids is None:
        return None
    ids = [batch_ids] if isinstance(batch_ids, int) else [int(b) for b in batch_ids]
    if not ids:
        return None  # no batch named is not "nothing touched": widen
    try:
        from sqlalchemy import select

        from src.database.models import Article, MergedRow

        gained = select(Article.source_id).join(
            MergedRow, MergedRow.row_id == Article.id
        ).where(
            MergedRow.batch_id.in_(ids),
            MergedRow.table_name == "articles",
        ).distinct()
        # No `source_id IS NOT NULL` predicate: the column is NOT NULL, so the filter would
        # be an unreachable branch implying a case the schema forbids. Pinned by
        # tests/test_import_source_counter_scope.py, which fails if that ever changes and the
        # guard becomes necessary again.
        inserted = select(MergedRow.row_id).where(
            MergedRow.batch_id.in_(ids),
            MergedRow.table_name == "sources",
        )
        touched = {int(r[0]) for r in session.execute(gained) if r[0] is not None}
        touched |= {int(r[0]) for r in session.execute(inserted) if r[0] is not None}
        return sorted(touched)
    except Exception as exc:  # noqa: BLE001 - an underivable scope must widen, never narrow
        log_failure(_LOG, "could not derive the batch's touched sources; reconciling ALL source counters", exc, level=logging.WARNING)
        return None


def _swap_group(working: Path, batch_id: int) -> list[int] | None:
    """Every batch this swap brings into the live corpus, read BEFORE the swap.

    A lone import brings one: its own. The checkpoint of a held group (K > 1) brings every
    held item's batch too -- they merged into this same working copy and left their post-swap
    work (source counters, the quarantine scan, the event mirror) to the swap that makes them
    live, which is this one. Measured before this existed (2026-09-27, K = 2): the held item's
    source counter read 2 over 5 articles and was reported as exact, and the quarantine scan
    screened 1 of the group's 4 new articles.

    The answer is the ``merge_batches`` rows the working copy carries and the live corpus does
    not, compared as ``(id, imported_at)`` so a live batch that happened to reuse an id could
    never hide a carried one. Read before the swap because after it the two are the same file.

    RETURNS ``None`` WHEN IT CANNOT SAY, including when this item's own batch is not in the
    answer (then the two sets are not what this function thinks). Every caller WIDENS on None,
    each its own way, and never narrows: the counters reconcile everything, the quarantine scan
    screens this item and says what it could not, and the event mirror refreshes."""
    try:
        from sqlalchemy import text

        from src.database.connect import connect as db_connect
        from src.database.session import session_scope

        with session_scope() as s:
            live = {
                (int(r[0]), str(r[1]))
                for r in s.execute(text("SELECT id, imported_at FROM merge_batches"))
            }
        con = db_connect(working, check_same_thread=False)
        try:
            carried = {
                (int(r[0]), str(r[1]))
                for r in con.execute("SELECT id, imported_at FROM merge_batches").fetchall()
            }
        finally:
            con.close()
        group = sorted(bid for bid, _at in carried - live)
        if batch_id not in group:
            _LOG.warning(
                "the swap's batch %s is not among the batches its working copy adds (%s); "
                "the post-swap stages widen instead of trusting either", batch_id, group,
            )
            return None
        return group
    except Exception as exc:  # noqa: BLE001 - an underivable group must widen, never narrow
        log_failure(_LOG, "could not derive the batches this swap brings in; the post-swap stages widen", exc, level=logging.WARNING)
        return None


def _calendar_merged(side_files: dict | None) -> bool:
    """Whether one batch's side-file merge changed the calendar imports (the event mirror's
    trigger), read from that batch's ``report["side_files"]``."""
    cal = (side_files or {}).get("state", {}).get("calendar_feed_imports.json", {})
    return isinstance(cal, dict) and cal.get("action") == "merged"


def _group_merged_calendar(swap_batches: list[int] | None, batch_id: int) -> bool:
    """Whether an EARLIER batch of this swap's group changed the calendar imports.

    A held item merges its side files into ``data_dir()`` when it runs, so the calendar JSON
    already holds its events; only the durable mirror waits for the swap. Its report, with its
    ``side_files``, sits in ``merge_batches.report_json``, which is where this reads it --
    after the swap, from the corpus that now holds the whole group. True on any doubt: the
    refresh is a guarded full replace from the authoritative JSON, so an unneeded one costs
    milliseconds, while a skipped one leaves the mirror stale until the next calendar write."""
    if swap_batches is None:
        return True
    others = [b for b in swap_batches if b != batch_id]
    if not others:
        return False
    try:
        from sqlalchemy import bindparam, text

        from src.database.session import session_scope

        with session_scope() as s:
            rows = s.execute(
                text("SELECT report_json FROM merge_batches WHERE id IN :ids").bindparams(
                    bindparam("ids", expanding=True)
                ),
                {"ids": others},
            ).fetchall()
        for (raw,) in rows:
            try:
                if _calendar_merged((json.loads(raw) if raw else {}).get("side_files")):
                    return True
            except (TypeError, ValueError, AttributeError):
                return True
        return len(rows) != len(others)  # a held batch without its report: refresh
    except Exception as exc:  # noqa: BLE001 - a doubt refreshes, it never skips
        log_failure(_LOG, "could not read the group's reports; refreshing the event mirror", exc, level=logging.WARNING)
        return True


def _refresh_event_mirror(side_files: dict, *, force: bool = False) -> dict | None:
    """After the atomic swap, refresh the durable ``event_imports`` mirror so it reflects the
    just-restored calendar events (DB-reliability D1 follow-up, Wave 5 L).

    ``merge_side_files`` unions ``calendar_feed_imports.json`` with ``mirror=False`` because it
    runs PRE-swap, when the live DB is still the OLD corpus that must stay byte-identical
    (torture T1/T7). So without this step the durable, encrypted, backup-carried table would
    stay STALE after a restore until the next normal calendar write re-synced it — defeating
    D1's whole point (the table, not the cleartext JSON, is the durable home of imported
    events). Now the live DB IS the merged corpus, so we FULL-REPLACE the mirror from the
    authoritative merged JSON via the same primitive normal writes use.

    Honest by construction: a full replace from the authoritative JSON CONVERGES (table == JSON)
    and can never double-count; ``sync_imports`` never raises (the JSON stays authoritative on
    any DB hiccup); and a JSON read hiccup must NEVER empty an already-populated table. Returns
    the sync status, or ``None`` when the restore carried no calendar side-file to merge (so the
    report only grows the field when it actually applies). ``force`` refreshes regardless: the
    checkpoint of a held group passes it when an EARLIER item of the group merged the calendar
    (:func:`_group_merged_calendar`), since this item's own ``side_files`` cannot say so."""
    if not force and not _calendar_merged(side_files):
        return None
    try:
        from src.events.event_store import count as _ev_count
        from src.events.event_store import sync_imports
        from src.events.feeds import load_imports

        merged = load_imports()
        if not merged and _ev_count() > 0:
            # A read hiccup returned {} while the table already holds rows: refusing to
            # DELETE them (the JSON stays authoritative; the mirror re-syncs on next write).
            return {"synced": False, "reason": "empty read guarded"}
        return sync_imports(merged)
    except Exception as exc:  # noqa: BLE001 - the mirror refresh must never undo a committed restore
        log_failure(_LOG, "event_imports mirror refresh after restore failed; the JSON side-file is "
            "authoritative and the mirror re-syncs on the next calendar write", exc, level=logging.WARNING)
        return {"synced": False, "reason": "refresh error"}


_CUSTODY_COLS = (
    "seq, item_id, item_hash, action, actor, metadata_json,"
    " prev_entry_hash, entry_hash, signature_json, timestamp_json"
)


#: Rows read from the staged custody file per fetch. Both passes over a chain walk it in
#: slices of this size, so the import holds one slice rather than the chain.
_CUSTODY_FETCH_ROWS = 5000
#: Issues kept per chain; the rest are counted (see ``verify_entries``' ``max_issues``).
_CUSTODY_MAX_ISSUES = 50


def _custody_rows(src: sqlite3.Connection, sql: str, params: tuple) -> Iterator[tuple]:
    """Yield a chain's rows one fetch-slice at a time, never the whole chain."""
    cur = src.execute(sql, params)
    while True:
        batch = cur.fetchmany(_CUSTODY_FETCH_ROWS)
        if not batch:
            return
        yield from batch


def _verify_chain_rows(rows: Iterable[tuple]) -> tuple[bool, list[str], int]:
    """Verify a chain from its rows, walked once. Returns ``(ok, issues, entries)``."""
    from src.custody.log import CustodyEntry, verify_entries

    n = 0

    def _entries() -> Iterator[CustodyEntry]:
        nonlocal n
        for r in rows:
            n += 1
            yield CustodyEntry.from_row(r)

    ok, problems = verify_entries(_entries(), max_issues=_CUSTODY_MAX_ISSUES)
    return ok, problems, n


def _signed_by(staged: StagedArtifact) -> str:
    """R800: the signer stated the one way the app can state it (``artifact.SIGNER_RELATIONS``).
    Here the live state is known, so an unverified artifact is ``unsigned`` or ``bad-signature``."""
    from src.backup.artifact import signer_relation, this_installation_key

    if staged.signature_state != "verified":
        return "bad-signature" if staged.signature_state == "bad-signature" else "unsigned"
    return signer_relation(staged.origin_fingerprint, this_installation_key())


def _stored_signer(staged: StagedArtifact) -> str:
    """What ``merge_batches.origin_fingerprint`` records: the verified key, ``bad-signature`` for a
    signature that did not match (row 345), else the artifact's own value ("unsigned")."""
    if getattr(staged, "signature_state", None) == "bad-signature":
        return "bad-signature"
    return staged.origin_fingerprint


def _custody_chain_id(origin_fingerprint: str) -> str:
    """The chain id an imported custody chain is filed under: the verified signing key, else
    ``unknown-origin``. The two stored states that are not a key -- "unsigned", and "bad-signature"
    (row 345) -- file under ``unknown-origin``, so a failed signature is never a chain of its own beside genuine
    signers and never shares one with them."""
    # A key is kept exactly as written: an earlier import of the same chain filed it under it.
    if not origin_fingerprint or origin_fingerprint in ("unsigned", "bad-signature"):
        return "unknown-origin"
    return origin_fingerprint


def merge_custody(staged_custody: Path, origin_fingerprint: str) -> dict:
    """Import foreign custody chains into custody_imported_entries: original seqs
    preserved (they are inside the signed core), every chain VERIFIED with the
    keys embedded in its entries, chains NEVER spliced into the local one.
    A failed verification still imports -- marked verified=0 with the reason,
    because the failure itself is evidence.

    Chains the foreign corpus had itself imported (its custody_imported_entries)
    propagate TRANSITIVELY under their original chain ids: an heir corpus keeps
    the whole evidence lineage, each chain standing on its own signatures.

    STREAMED, in two passes per chain (field 2026-09-27): each chain is read in slices
    of ``_CUSTODY_FETCH_ROWS`` once to verify it and once to insert it, because the
    verdict is stored on every row and so must be known before the first insert. This
    used to ``fetchall()`` every chain and then build a second list of parsed entries
    beside it. Custody grows by one entry per ingested article and every heir carries
    its ancestors' chains, so on a 1-million-article backup that was gigabytes: two
    imports on a 7 GB machine were killed in this stage at 5.6 and 6.0 GB, after hours
    of merging, before the swap."""
    from src.backup.staged_key import (
        StagedKeyError,
        StagedSchemaRefused,
        check_staged_schema,
        open_staged,
    )

    src = open_staged(staged_custody)  # keyed when the import sealed it (R829 A3)
    try:
        try:
            check_staged_schema(src)  # foreign input: no row of it is read past an object the app does not make
        except StagedSchemaRefused:
            from src.backup.staged_key import CUSTODY_REFUSED

            # Row 1196: in words that name the custody log, never the corpus (the store the refusal sentences name).
            return {"entries": 0, "imported": 0, "duplicate": 0, "chains": [], "refused": CUSTODY_REFUSED}  # fixed words
        except StagedKeyError as exc:
            from src.monitoring.secret_scrub import record_text

            return {"entries": 0, "imported": 0, "duplicate": 0, "chains": [], "refused": record_text(exc)}  # fixed words
        src_tables = {
            r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        # (chain id, the query that walks it in seq order, its parameters)
        sources: list[tuple[str, str, tuple]] = []
        if "custody_entries" in src_tables:
            their_chain = _custody_chain_id(origin_fingerprint)
            sources.append((
                their_chain,
                f"SELECT {_CUSTODY_COLS} FROM custody_entries ORDER BY seq ASC",  # noqa: S608  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
                (),
            ))
        if "custody_imported_entries" in src_tables:
            for (cid,) in src.execute(
                "SELECT DISTINCT chain_id FROM custody_imported_entries"
            ).fetchall():
                sources.append((
                    cid,
                    f"SELECT {_CUSTODY_COLS} FROM custody_imported_entries"  # noqa: S608  # nosec B608 # table/column names come from the app's OWN fixed schema maps (design doc D3), never input
                    " WHERE chain_id = ? ORDER BY seq ASC",
                    (cid,),
                ))

        # Pass 1: verify every chain, holding only its verdict. An empty chain is
        # skipped, as it always was.
        chains: list[tuple[str, str, tuple, bool, list[str], int]] = []
        for chain_id, sql, params in sources:
            ok, problems, n = _verify_chain_rows(_custody_rows(src, sql, params))
            # the guard-clause form, as in merge_corpus below (R163): the loop's back-edge stays inside the ``try`` that closes ``src``
            if not n:
                continue
            chains.append((chain_id, sql, params, ok, problems, n))
        if not chains:
            return {"entries": 0, "imported": 0, "duplicate": 0, "chains": []}

        from src.database.connect import connect as db_connect

        dest = db_connect(data_dir() / "custody_log.db", check_same_thread=False)
        try:
            dest.execute(
                """
                CREATE TABLE IF NOT EXISTS custody_imported_entries (
                    chain_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    item_id TEXT NOT NULL,
                    item_hash TEXT NOT NULL,
                    action TEXT NOT NULL,
                    actor TEXT,
                    metadata_json TEXT NOT NULL,
                    prev_entry_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    signature_json TEXT NOT NULL,
                    timestamp_json TEXT NOT NULL,
                    verified INTEGER NOT NULL,
                    verify_note TEXT,
                    imported_at TEXT NOT NULL,
                    PRIMARY KEY (chain_id, seq)
                )
                """
            )
            now = datetime.now(UTC).isoformat(timespec="seconds")
            total = imported = 0
            chain_reports = []
            all_ok = True
            problems_acc: list[str] = []
            insert = (
                "INSERT OR IGNORE INTO main.custody_imported_entries"
                " (chain_id, seq, item_id, item_hash, action, actor, metadata_json,"
                "  prev_entry_hash, entry_hash, signature_json, timestamp_json,"
                "  verified, verify_note, imported_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            # Pass 2: insert each chain slice by slice, with the verdict pass 1 found.
            for chain_id, sql, params, ok, problems, n in chains:
                all_ok = all_ok and ok
                problems_acc.extend(problems[:3])
                note = None if ok else "; ".join(problems)[:500]
                verified = 1 if ok else 0
                before = dest.total_changes
                rows = _custody_rows(src, sql, params)
                # ``while True: if not <cond>: break``, not ``while <cond>:``: the back-edge of the second sits outside the exception table of the
                # ``try`` on CPython 3.13, so an interrupt delivered there would skip the ``finally`` that closes ``dest`` (R161/R163)
                while True:
                    batch = list(islice(rows, _CUSTODY_FETCH_ROWS))
                    if not batch:
                        break
                    dest.executemany(
                        insert, [(chain_id, *r, verified, note, now) for r in batch]
                    )
                chain_new = dest.total_changes - before
                total += n
                imported += chain_new
                chain_reports.append(
                    {"chain_id": chain_id[:16], "entries": n, "new": chain_new,
                     "verified": ok}
                )
            dest.commit()
        finally:
            dest.close()
    finally:
        src.close()
    return {
        "entries": total,
        "imported": imported,
        "duplicate": total - imported,
        "chains": chain_reports,
        "verified": all_ok,
        "problems": problems_acc[:5],
    }


# --------------------------------------------------------------------------- #
#  Orchestration
# --------------------------------------------------------------------------- #
def _prune_snapshots(keep: int = _SNAPSHOT_KEEP, *, overwrite: bool = False, report: dict[str, list[str]] | None = None) -> list[str]:
    """Keep the ``keep`` newest pre-restore copies. Row 1497: a restore leaves one not proven encrypted to the idle pass, which calls
    this with ``overwrite`` (and ``report``, as :func:`prune_pre_restore_snapshots_by_age`)."""
    from src.backup.stream_backup import is_active_staging

    # the app's own names only: a planted one would take a kept copy's place
    snaps = sorted((p for p in data_dir().glob("pre-restore-*.db") if _SNAPSHOT_TS_RE.fullmatch(p.name)), key=lambda p: p.name, reverse=True)
    removed = []
    owed = _net_owed_by_unverified_activation()
    for p in snaps[keep:]:
        if p.name == owed:
            continue  # R827 R7(a): the state to return to until the owed whole-file check passes
        if is_active_staging(p):
            # Skeptic fix (2026-07-27, race-concurrency lens): NEVER delete
            # another IN-FLIGHT restore's own snapshot. LIVE-REPRODUCED: this
            # function runs unconditionally on EVERY commit (not just the
            # committer's own), so a THIRD (or fourth...) concurrently
            # committing restore's own call could previously delete an
            # EARLIER restore's still-active snapshot the moment enough newer
            # snapshots pushed it past ``keep`` -- there is no lock preventing
            # two REST restore-commit requests from running truly
            # concurrently. It simply survives an extra round past ``keep``
            # here; it becomes fair game again the instant its own restore
            # releases the guard.
            continue
        # Row 1497: never one made since the last clean import; one not proven encrypted waits for the idle pass, which overwrites it
        done = _own_net().sweep_copy(p.name, overwrite=overwrite)
        if done in ("removed", "partial"):
            removed.append(p.name)
        if report is not None and p.name not in report.setdefault(done, []):
            report[done].append(p.name)
    return removed


def _snapshot_max_age_hours() -> float:
    """``OO_PRE_RESTORE_SNAPSHOT_MAX_AGE_HOURS`` -- the same env-var idiom as
    ``_incremental_vacuum_hours()``/``_maint_interval_s()`` elsewhere in this
    codebase: ``float(os.getenv(NAME, default))``, degrading to the default on
    an unparseable value rather than raising into a background safety net."""
    try:
        return float(
            os.getenv(
                "OO_PRE_RESTORE_SNAPSHOT_MAX_AGE_HOURS", str(_SNAPSHOT_MAX_AGE_HOURS_DEFAULT)
            )
        )
    except ValueError:
        return _SNAPSHOT_MAX_AGE_HOURS_DEFAULT


_SNAPSHOT_TS_RE = re.compile(r"^pre-restore-(\d{8}T\d{6}Z)\.db$")


def prune_pre_restore_snapshots_by_age(
    max_age_hours: float | None = None, *, overwrite: bool = True, report: dict[str, list[str]] | None = None
) -> list[str]:
    """Remove ``pre-restore-<ts>.db`` safety-net snapshots older than
    ``max_age_hours``.

    Complements :func:`_prune_snapshots`'s count-based policy, which only fires
    as a side effect of a LATER restore -- this is the time-driven backstop for
    the case where no further restore ever happens (the diagnosed 97.8 GB: three
    restores in a burst, then none, so ``keep 3`` correctly retained all three
    forever). Age is read from the file's OWN embedded timestamp, never
    filesystem mtime (mtime can be touched by an unrelated copy/backup tool). A
    snapshot currently registered via :func:`src.backup.stream_backup.
    is_active_staging` -- an in-flight restore's own, still-running commit tail
    -- is NEVER touched regardless of its age; the count-based policy above is
    unconditional and untouched by this function. Only files matching the exact
    self-generated ``pre-restore-<ISO8601Z>.db`` shape are ever considered --
    an unrecognized name is never guessed at, never touched.

    ROW 1497 (coordinator, 2026-12-24). One made since the last import that completed with a clean check is NEVER taken, whatever its
    age: it may be the only good copy. One not proven encrypted is overwritten before it is removed; ``overwrite=False`` (a start)
    leaves it for the idle pass. ``report`` collects the names by outcome (:func:`src.backup.own_net.sweep_copy`)."""
    from src.backup.stream_backup import is_active_staging

    hours = max_age_hours if max_age_hours is not None else _snapshot_max_age_hours()
    try:
        if math.isnan(hours):
            # NaN must be routed to the SAME "fall back to the documented
            # default" path as inf/1e300 below -- NOT silently absorbed by
            # the negative-value clamp. max(0.0, nan) evaluates to 0.0 (a
            # genuinely surprising CPython quirk: max() keeps its FIRST
            # argument as the running "best" and only replaces it when the
            # NEXT one compares strictly greater, and nan > 0.0 is False) --
            # so without this explicit check, a nan input would silently
            # sweep EVERYTHING (as if max_age_hours=0) instead of degrading
            # to the safe 168h default like every other non-finite value.
            raise ValueError("hours is NaN")
        # Skeptic fix (2026-07-27, config-abuse lens): a NEGATIVE ``hours``
        # (e.g. an explicit caller, or a future Settings knob with no lower
        # bound -- the env-var path's own float() parse never rejects "-5")
        # would otherwise produce a cutoff in the FUTURE, over-sweeping
        # EVERYTHING regardless of age. Clamp to "sweep everything created
        # before this instant" at worst -- never "sweep something created
        # after this instant."
        cutoff = datetime.now(UTC) - timedelta(hours=max(0.0, hours))
    except (OverflowError, ValueError):
        # A non-finite (inf/-inf/nan) or absurdly large ``hours`` value --
        # whether passed explicitly or read from a malformed/fat-fingered env
        # var -- can slip PAST _snapshot_max_age_hours()'s float() parse
        # (float("inf")/float("nan")/float("1e300") all parse cleanly, so its
        # bare ``except ValueError`` never fires for these) and then raise
        # HERE instead, one level down, while constructing/subtracting the
        # timedelta. Falling back to the documented default rather than
        # letting this raise keeps the sweep from crashing on EVERY future
        # call -- a misconfigured env var must never permanently and
        # silently disable the very safety net it exists to provide.
        cutoff = datetime.now(UTC) - timedelta(hours=_SNAPSHOT_MAX_AGE_HOURS_DEFAULT)
    removed: list[str] = []
    owed = _net_owed_by_unverified_activation()
    for p in data_dir().glob("pre-restore-*.db"):
        m = _SNAPSHOT_TS_RE.match(p.name)
        if not m:
            continue  # unrecognized shape -- never guess, never touch
        try:
            created = datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        except ValueError:
            continue
        if created >= cutoff:
            continue
        if p.name == owed:
            continue  # R827 R7(a): kept while an activation's whole-file check is owed
        if is_active_staging(p):
            continue  # an in-flight restore's own snapshot -- never touched
        done = _own_net().sweep_copy(p.name, overwrite=overwrite)
        if done in ("removed", "partial"):
            removed.append(p.name)
        if report is not None and p.name not in report.setdefault(done, []):
            report[done].append(p.name)
    return removed


def default_reindex_commit_batch() -> int:
    """``OO_REINDEX_COMMIT_BATCH`` -- the SAME env var the standalone "re-index the
    whole corpus" job already reads (src/analytics/reindex_job.py), so one knob tunes
    fsync batching for both the background job AND a restore's post-merge re-index.

    PUBLIC since 2026-09-21, for one reason: a caller that REPORTS the width it ran at
    must be able to resolve ``commit_batch=None`` to the number that will actually be
    used. The audit's own operator step sets ``OO_REINDEX_COMMIT_BATCH=200``, so a
    reporter that assumed the default's default would publish "1" for a run that
    committed in batches of 200 -- a fabricated figure in a measurement, which is the
    one thing a measurement may never contain."""
    try:
        return max(1, int(os.getenv("OO_REINDEX_COMMIT_BATCH", "1") or "1"))
    except ValueError:
        return 1


#: Back-compat alias -- the private name this had for a year.
_default_reindex_commit_batch = default_reindex_commit_batch


def _corpus_snapshot(session) -> dict:
    """A near-free snapshot of the corpus: COUNT/DISTINCT/MIN/MAX aggregates over
    INDEXED columns only -- never a whole-table content scan. Taken once on the live
    corpus right before a commit-restore's atomic swap and once right after, so the
    UI can render the post-import CORPUS-DELTA view (maintainer field report
    2026-07-20: "I'm sure it doesn't contain 5 million articles" -- the old headline
    summed every merged TABLE, not articles) as a plain before -> after per
    dimension, with no post-merge re-scan of the corpus needed."""
    from sqlalchemy import func

    from src.database.models import Article, Keyword, Source

    date_min, date_max = session.query(
        func.min(Article.published_at), func.max(Article.published_at)
    ).one()
    return {
        "articles": int(session.query(func.count(Article.id)).scalar() or 0),
        "sources": int(session.query(func.count(Source.id)).scalar() or 0),
        "languages": int(
            session.query(func.count(func.distinct(Article.language)))
            .filter(Article.language.isnot(None))
            .scalar()
            or 0
        ),
        "countries": int(
            session.query(func.count(func.distinct(Article.country)))
            .filter(Article.country.isnot(None))
            .scalar()
            or 0
        ),
        "keywords": int(session.query(func.count(Keyword.id)).scalar() or 0),
        "date_min": date_min.isoformat() if date_min else None,
        "date_max": date_max.isoformat() if date_max else None,
    }


# --------------------------------------------------------------------------- #
#  Durable re-index state (the guard the 2026-07-29 option-(a) ruling requires)
# --------------------------------------------------------------------------- #
# Since the merge no longer copies the incoming keyword_mentions, an imported article
# carries NO keywords until the re-index reaches it. That is only safe if the work can
# never be silently lost, so it is tracked in TWO places with different jobs:
#
#   * merge_batches.status -- DURABLE, in the corpus itself, survives anything the
#     corpus survives. 'merged' means the rows landed but the re-index is not confirmed
#     finished; 'reindexed' means it is. This is the source of truth for "is there a
#     backlog", and it is what makes the work impossible to forget.
#   * a small marker file -- the WATERMARK, for resuming mid-batch without redoing work.
#     Its loss costs time, never correctness: the re-index is idempotent (it
#     rewrites the difference), so a lost watermark just redoes a batch already known to be
#     pending from the DB. It is deliberately NOT the source of truth.
#
# The asymmetry is the point: the cheap, losable thing is the optimisation, and the
# durable thing is the guarantee.
_REINDEX_STATE_FILE = "reindex_backlog.json"

#: A merge that has begun but not finished. It exists because windowed steps
#: COMMIT mid-merge (see _insert_tracked), so a killed import can leave a
#: half-merged working copy carrying a batch row. Stamped `merged` only once
#: every step has run -- so the already-merged skip below, which matches
#: `status IN ('merged', 'reindexed')`, can never mistake a partial import for a
#: complete one and strand the rows it never reached.
_STATUS_MERGING = "merging"
_STATUS_MERGED = "merged"
_STATUS_REINDEXED = "reindexed"


def artifact_source_digest(src: str | os.PathLike[str]) -> str | None:
    """The identity of the BYTES in a backup folder, or None if it has none.

    Reads only the container manifest -- one small JSON file -- so this is
    answerable in milliseconds, BEFORE verify, parity-recovery, reassembly and
    staging. That is the whole point: on the field's largest run those stages cost
    2.96 h and the merge that followed them changed nothing.

    Returns None rather than raising for every reason a digest might be absent (no
    manifest, a legacy container, an unreadable folder). None means "cannot tell",
    which callers MUST treat as "do the work" -- never as "already done".

    TWO MANIFEST SHAPES (the 2026-09-26 click-through's leftovers, W12). The whole-
    archive ``plaintext_sha256`` is written only by the oo-volumes-1 writer. The
    streaming writer every export has used since 2026-07-09 (oo-volumes-2) records a
    ``plaintext_sha256`` per MEMBER instead and none at the top -- so this returned
    None for every current backup, and the skip below it never fired: re-importing a
    folder already merged ran the whole restore again (0 new / 1,200 deduplicated)
    and filed another empty report. For that shape the identity is the members
    themselves: every member's name and plaintext digest, sorted, hashed once. Two
    folders get the same identity only when every member holds the same bytes, and a
    member without a well-formed digest makes the whole answer None, never a guess.
    """
    try:
        from src.backup.volumes import load_manifest

        manifest = load_manifest(src)
    except Exception:  # noqa: BLE001 - an unreadable manifest is an unknown, not an error
        return None
    digest = manifest.get("plaintext_sha256")
    if digest is None and "members" in manifest:
        return _members_digest(manifest.get("members"))
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    return digest


def _members_digest(members: object) -> str | None:
    """The oo-volumes-2 identity: a sha256 over each member's ``name`` and
    ``plaintext_sha256``, in name order. None when there is no member, or when any
    member lacks a name or a 64-hex digest -- a partial list is not an identity."""
    import hashlib

    if not isinstance(members, list) or not members:
        return None
    pairs: list[tuple[str, str]] = []
    for m in members:
        if not isinstance(m, dict):
            return None
        name, sha = m.get("name"), m.get("plaintext_sha256")
        if not isinstance(name, str) or not name:
            return None
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            return None
        pairs.append((name, sha))
    h = hashlib.sha256(b"oo-volumes-2 members\n")
    for name, sha in sorted(pairs):
        h.update(name.encode("utf-8") + b"\0" + sha.encode("ascii") + b"\n")
    return h.hexdigest()


def find_completed_import(digest: str | None) -> dict | None:
    """The batch that already merged this exact artifact, or None.

    Only a COMMITTED batch counts. The merge writes its row inside the same
    transaction as the data, so a row existing is proof the merge reached COMMIT;
    an aborted or crashed restore leaves nothing behind and is correctly retried.

    Both 'merged' and 'reindexed' count as done for THIS purpose: the distinction
    between them is whether the post-swap re-index finished, and re-importing the
    artifact would not advance that -- the re-index backlog is its own resumable
    job. Skipping here never hides a re-index backlog, which reindex_backlog()
    reports independently.
    """
    if not digest:
        return None
    from sqlalchemy import text

    from src.database.session import session_scope

    try:
        with session_scope() as session:
            row = session.execute(
                text(
                    "SELECT id, imported_at, artifact_kind, status FROM merge_batches"
                    " WHERE source_digest = :d AND status IN ('merged', 'reindexed')"
                    " ORDER BY id LIMIT 1"
                ),
                {"d": digest},
            ).fetchone()
    except Exception as exc:  # noqa: BLE001 - a store we cannot read must not veto an import
        log_failure(_LOG, "could not check whether this artifact was already merged", exc, level=logging.WARNING)
        return None
    if row is None:
        return None
    return {
        "batch_id": int(row[0]),
        "imported_at": row[1],
        "artifact_kind": row[2],
        "status": row[3],
    }


def _replace_file_bytes(target: Path, data: bytes, *, drive: bool = True) -> None:
    """Replace ``target`` with ``data`` through a temp file of its own and a rename (audit recheck P16).

    The temp name is unique per write, so two writers never share one ``<name>.tmp``, and a write
    that fails takes its temp file with it instead of leaving it beside the target."""
    import secrets

    tmp = target.with_name(f"{target.name}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
            if drive:
                drive_flush(fh.fileno())  # row 1074: on macOS, the drive's own cache too
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _reindex_state_path() -> Path:
    return data_dir() / _REINDEX_STATE_FILE


def _save_reindex_cursor(batch_id: int, *, last_id: int, done: int, total: int, order: str = "id") -> None:
    """Best-effort watermark write. Never raises: a resilience sidecar that can itself
    break the operation it exists to protect is worse than no sidecar (the project's
    recorded crash-journal lesson)."""
    try:
        path = _reindex_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _replace_file_bytes(  # atomic: a torn read can never yield a bogus watermark
            path,
            json.dumps(
                {"batch_id": batch_id, "last_id": last_id, "done": done, "total": total, "order": order},
                sort_keys=True,
            ).encode("utf-8"),
            drive=False,  # row 1074: per batch, and an optimisation: no macOS drive-cache flush
        )
    except Exception as exc:  # noqa: BLE001 - the watermark is an optimisation, never a guarantee
        log_failure(_LOG, "could not persist the re-index watermark", exc, level=logging.DEBUG)


def peek_reindex_cursor() -> dict | None:
    """The cursor file's RAW contents, whoever it belongs to.

    :func:`_load_reindex_cursor` deliberately answers ``None`` both when no
    cursor exists and when one exists for a DIFFERENT batch -- correct for
    resuming, and a conflation for diagnosing: "never checkpointed" and
    "checkpoint discarded as foreign" are different answers to "did this resume
    or restart?". The journal records this instead of the boolean.
    """
    try:
        raw = json.loads(_reindex_state_path().read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except Exception:  # noqa: BLE001 - absent/torn cursor is a real, reportable state
        return None


def _load_reindex_cursor(batch_id: int, *, order: str = "id") -> int | None:
    """The last completed article id for THIS batch, or None. A cursor belonging to a
    different batch is ignored rather than trusted -- resuming batch B from batch A's
    watermark would skip real work and leave articles permanently keyword-less. So is one
    written in another ORDER (row 423): an id watermark is a cursor only over the ascending
    order it was written in, and a cursor with no order named was written in that one."""
    try:
        raw = json.loads(_reindex_state_path().read_text(encoding="utf-8"))
        if int(raw.get("batch_id", -1)) != int(batch_id):
            return None
        if str(raw.get("order", "id")) != order:
            return None
        last = raw.get("last_id")
        return int(last) if last is not None else None
    except Exception:  # noqa: BLE001 - absent/torn/foreign cursor => start from the top
        return None


def clear_reindex_cursor() -> None:
    try:
        _reindex_state_path().unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001
        log_failure(_LOG, "could not clear the re-index watermark", exc, level=logging.DEBUG)


def mark_reindex_complete(batch_id: int) -> None:
    """Record that ``batch_id``'s imported articles are fully re-indexed.

    Called ONLY when the re-index actually finished the batch. A partially-completed
    re-index deliberately leaves the batch 'merged', so the backlog survives a crash,
    a cancel, or a power loss -- that is the whole guarantee.
    """
    from sqlalchemy import text

    from src.database.session import session_scope

    try:
        with session_scope() as session:
            session.execute(
                text("UPDATE main.merge_batches SET status = :s WHERE id = :b"),
                {"s": _STATUS_REINDEXED, "b": int(batch_id)},
            )
        clear_reindex_cursor()
    except Exception as exc:  # noqa: BLE001 - never undo a committed, additive restore
        log_failure(_LOG, f"could not stamp batch {batch_id} as re-indexed", exc, level=logging.WARNING)


#: The backlog read, shared by :func:`pending_reindex_batches` and
#: :func:`reindex_backlog` so the two can never drift apart again.
#:
#: ``imported_at`` is MergeBatch's own timestamp column. It was written as
#: ``created_at`` in both copies of this query until 2026-08-02, which made every
#: call raise ``no such column: b.imported_at`` on every store that ever existed:
#: ``reindex_backlog()`` degraded to ``available: false`` and
#: ``pending_reindex_batches()`` swallowed it into ``[]`` -- i.e. the ONE instrument
#: the option-(a) ruling calls its mandatory guard reported "nothing pending" while
#: a real backlog sat behind it. Field bundle 2026-08-02: 686,317 of 785,481
#: articles carried no keyword mentions and nothing said so.
#:
#: ``certified`` (R24, 2026-09-24; R415, 2026-11-04): of a batch's articles, how many already hold rows
#: stamped by the engines a re-index would run -- carried at import, or re-indexed by an
#: earlier run that was interrupted before it could stamp the batch complete. Those owe
#: nothing, so the backlog is ``n - certified``. "Owes nothing" is BOTH stamps: the keyword stamp (``:engine``)
#: AND the places-and-entities stamp (``:www_engine``), the second joined THROUGH the first so an article counts once and only when it holds
#: both; an article with one of them still owes the other half. The join is on three narrow tables
#: (merged_rows, article_index_stamps, article_www_stamps) and never touches an article row (the stand-in question below reads the
#: article hash index only: a covering range, no row page).
#:
#: R824 (row 405): the per-stage columns after ``certified`` -- keyword stamps current, of them carried at an import (``carried_from_batch``
#: set), and the same two for the places-and-entities stamp -- give the three counts per stage (carried, extracted here, awaiting). For that
#: the www stamp is joined on the article itself rather than through the keyword stamp, and ``certified`` (both stamps) is counted from the
#: two joins. A current stamp with no recorded ``stage_version`` was written before stamps recorded where they came from (an import or a
#: pass of an older build): it is counted apart as ``not_recorded``, never claimed as "extracted on this computer".
_BACKLOG_SQL = (
    "SELECT b.id, b.imported_at, COUNT(m.row_id) AS n,"
    " COUNT(CASE WHEN st.article_id IS NOT NULL AND ws.article_id IS NOT NULL THEN 1 END) AS certified,"
    " COUNT(st.article_id) AS kw_current, COUNT(st.carried_from_batch) AS kw_carried,"
    " COUNT(ws.article_id) AS www_current, COUNT(ws.carried_from_batch) AS www_carried,"
    " COUNT(CASE WHEN st.article_id IS NOT NULL AND st.stage_version IS NULL THEN 1 END) AS kw_not_recorded,"
    " COUNT(CASE WHEN ws.article_id IS NOT NULL AND ws.stage_version IS NULL THEN 1 END) AS www_not_recorded"
    " FROM merge_batches b"
    " LEFT JOIN merged_rows m"
    "   ON m.batch_id = b.id AND m.table_name = 'articles'"
    " LEFT JOIN article_index_stamps st"
    "   ON st.article_id = m.row_id AND st.engine IN (:engine, :kw_legacy)"
    " LEFT JOIN article_www_stamps ws"
    "   ON ws.article_id = m.row_id AND ws.engine = :www_engine"
    " WHERE b.status = :s"
    " GROUP BY b.id, b.imported_at"
    " HAVING COUNT(m.row_id) > 0"
    " ORDER BY b.id"
)

#: ``lost``: of a batch's articles that are not certified, how many are stand-ins (the place-holder a salvage copy writes at a lost id, which a
#: backup of that copy carries). A stand-in is never re-indexed, so it never owes one, and the owed count leaves it out. Asked from the STAND-IN
#: side: the hash index names them (stand_in.py: a covering range, no article row), and each is looked up in ``merged_rows`` by
#: (table_name, row_id), so the cost follows the number of stand-ins and not the number of pending articles. (Asked from the pending side, as
#: ``m.row_id IN (<the range>)`` tested for every pending row, it cost 1.5 to 2.3 times the whole read at a million pending articles.)
#:
#: ``CROSS JOIN`` is the ORDER, not a product: SQLite never reorders a table across it, so ``articles`` is the outer loop whatever the planner
#: knows. With statistics (``ANALYZE``) it chooses that order unforced; WITHOUT them (a salvage copy is a fresh file, and ``optimize_at_boot``
#: only seeds them at the next boot; a merged file keeps the live file's old ones) it chose ``merged_rows`` first and fetched an article row
#: for every pending row to test its hash: about 270 ms more than the read without the question at a million pending articles (481 and 507 ms
#: against 216 and 214), and on a real store each of those fetches reads the article's page. ``tests/test_stand_in_rows.py`` asserts the plan with and without statistics.
_BACKLOG_LOST_SQL = (
    "SELECT m.batch_id, COUNT(*) FROM articles a"
    " CROSS JOIN merged_rows m ON m.table_name = 'articles' AND m.row_id = a.id"
    " LEFT JOIN article_index_stamps st ON st.article_id = m.row_id AND st.engine IN (:engine, :kw_legacy)"
    " LEFT JOIN article_www_stamps ws ON ws.article_id = st.article_id AND ws.engine = :www_engine"
    " WHERE a.hash >= '" + ARTICLE_HASH_PREFIX + "' AND a.hash < '" + ARTICLE_HASH_END + "' AND ws.article_id IS NULL"  # noqa: S608  # nosec B608 # two constants of src/database/stand_in.py, never input
    " GROUP BY m.batch_id"
)


def _backlog_engine() -> str:
    """The identity a re-index would stamp now (the canonical one, R758), or ``<unknown>``: :func:`_backlog_engines`' first."""
    return _backlog_engines()[0]


def _backlog_engines() -> tuple[str, str]:
    """The identity a re-index would stamp now, and the pre-R758 Windows id of the same engine that a stamp may still name (R758; the
    same id twice when they agree), for ``:engine`` and ``:kw_legacy``. If it cannot be computed, a value no stamp can equal -- so
    every article counts as owed. "Cannot tell" overstates the backlog; it must never hide one."""
    try:
        from src.analytics.engine_identity import baseline_engine_ids

        ids = baseline_engine_ids()
        return ids[0], ids[-1]
    except Exception as exc:  # noqa: BLE001 - an unknown engine certifies nothing
        # no exc_info and no log_failure: its traceback ends with the engine's own words, and rides the diagnostics bundle
        said = record_text(exc, typed=True)
        _LOG.warning("could not compute the engine identity for the backlog: %s", said)
        return "<unknown>", "<unknown>"


def _backlog_www_engine() -> str:
    """The identity a re-index would stamp the places and entities with now (R415): the other half of "owes nothing". The same rule as
    :func:`_backlog_engine` -- one that cannot be computed is a value no stamp can equal, so the backlog is overstated and never hidden."""
    try:
        from src.analytics.engine_identity import www_engine_id

        return www_engine_id()
    except Exception as exc:  # noqa: BLE001 - an unknown engine certifies nothing
        # no exc_info and no log_failure, for the reason in _backlog_engine
        said = record_text(exc, typed=True)
        _LOG.warning("could not compute the places-and-entities engine identity for the backlog: %s", said)
        return "<unknown>"


def _backlog_rows(session) -> list[tuple]:
    """The backlog read for :func:`pending_reindex_batches` and :func:`reindex_backlog`: one row per pending batch,
    ``(id, imported_at, articles, certified, lost)`` -- the two statements above, so the two callers cannot drift apart. ``lost`` is the
    stand-ins the batch lists that are not certified (:data:`_BACKLOG_LOST_SQL`); the owed count is ``articles - certified - lost``."""
    from sqlalchemy import text

    engine_id, engine_legacy = _backlog_engines()
    www_engine = _backlog_www_engine()
    ids = {"engine": engine_id, "kw_legacy": engine_legacy, "www_engine": www_engine}
    rows = session.execute(text(_BACKLOG_SQL), {"s": _STATUS_MERGED, **ids}).fetchall()
    if not rows:
        return []
    lost = {int(r[0]): int(r[1]) for r in session.execute(text(_BACKLOG_LOST_SQL), ids)}
    # The two statements share no snapshot, so ``lost`` is held to what the first one says the batch can owe (``articles - certified``): a race
    # between them can make a batch owe less than it does for one poll, never a negative number. The one race found is a stamp deleted between
    # the reads (a stand-in is never stamped and a merged batch gets no new rows): the first statement counted that article as certified, the
    # second counts it as unstamped, and the raw figure would take it off the owed count twice.
    out = []
    for r in rows:
        held = min(lost.get(int(r[0]), 0), max(0, int(r[2]) - int(r[3])))
        out.append((*r[:4], held, _stage_counts(r, held)))
    return out


def _stage_counts(row, lost: int = 0) -> dict:
    """The counts per stage for one backlog row (R824, row 405): ``carried`` at an import, ``extracted_here`` (a current stamp a pass on
    this machine wrote and recorded), ``not_recorded`` (a current stamp written before stamps recorded where they came from: carried or
    extracted, nobody can now say which) and ``awaiting`` (no current stamp for that stage). Measured from the stamps, never estimated;
    ``lost`` (the batch's stand-ins, never stamped and never re-indexed) is left out of ``awaiting`` as it is out of the owed count."""
    n = int(row[2])
    out = {}
    for stage, current, carried, unknown in (("kw", row[4], row[5], row[8]), ("www", row[6], row[7], row[9])):
        cur, car, unk = int(current or 0), int(carried or 0), int(unknown or 0)
        out[stage] = {
            "carried": car,
            "extracted_here": max(0, cur - car - unk),
            "not_recorded": unk,
            "awaiting": max(0, n - cur - int(lost or 0)),
        }
    return out


def pending_reindex_batches() -> list[dict]:
    """Imports whose articles are merged but not confirmed re-indexed.

    Each entry carries the real article count from ``merged_rows``, so the number shown
    is measured, never estimated.

    Returns [] BOTH when there is genuinely nothing pending and when the read failed --
    which is why callers should use :func:`reindex_backlog` instead, whose payload keeps
    those two apart. (An earlier docstring here claimed callers "report the degrade
    rather than the emptiness"; they could not, because this shape gives them nothing to
    tell the two apart with. That is the project's own degrade-sentinel lesson, and the
    wrapper below is the fix.)
    """
    from src.database.session import session_scope

    try:
        with session_scope() as session:
            rows = _backlog_rows(session)
        return [
            {"batch_id": int(r[0]), "created_at": r[1], "articles": int(r[2]) - int(r[3]) - int(r[4]),
             "certified": int(r[3])}
            for r in rows
        ]
    except Exception as exc:  # noqa: BLE001
        # no exc_info and no log_failure: its traceback ends with the engine's own words, and rides the diagnostics bundle
        said = record_text(exc, typed=True)
        _LOG.warning("could not read the re-index backlog: %s", said)
        return []


def reindex_backlog() -> dict:
    """The re-index backlog, with "measured nothing" kept distinct from "could not read".

    THE MANDATORY GUARD that travels with the option-(a) ruling (2026-07-29): the merge
    no longer copies the incoming corpus's derived rows, so "not yet re-indexed" means
    "has no keywords" -- which every analytics path honours structurally, at the price of
    trading a BOUNDED staleness for an UNBOUNDED invisibility if the re-index is ever
    lost. The durable cursor is what makes it resumable; THIS is what makes it visible,
    so a backlog can never sit unseen.

    ``available: false`` means the backlog could not be read (a locked or missing store),
    NOT that it is empty -- reporting the two the same way would be the exact
    fabricated-reassurance this guard exists to prevent."""
    from src.database.session import session_scope

    try:
        with session_scope() as session:
            rows = _backlog_rows(session)
    except Exception as exc:  # noqa: BLE001 - a diagnostic must degrade, never 500
        # the reason is copied into a drain's result and from there into diagnostics; no exc_info,
        # because the root error handler writes the traceback, which ends with the engine's own words
        reason = record_text(exc)
        said = record_text(exc, typed=True)
        _LOG.warning("could not read the re-index backlog: %s", said)
        return {"available": False, "reason": reason}
    owed = [int(r[2]) - int(r[3]) - int(r[4]) for r in rows]
    certified = [int(r[3]) for r in rows]
    batches = [
        {"batch_id": int(r[0]), "created_at": str(r[1]) if r[1] is not None else None,
         "articles": o, "certified": c, "stages": r[5]}
        for r, o, c in zip(rows, owed, certified, strict=True)
    ]
    stages = {
        stage: {k: sum(int(r[5][stage][k]) for r in rows) for k in ("carried", "extracted_here", "not_recorded", "awaiting")}
        for stage in ("kw", "www")
    }
    return {
        "available": True,
        # Every 'merged' batch stays listed, a zero-owed one included, so the drain still
        # visits it and stamps it complete; only the COUNTS exclude what owes nothing.
        "batches": batches,
        "batches_pending": sum(1 for o in owed if o > 0),
        "articles_pending": sum(owed),
        "articles_certified": sum(certified),
        # R824 (row 405): per stage (kw = keywords and dates, www = places and entities), the imported articles whose rows were carried
        # from the backup, extracted on this machine, and still awaiting extraction. Over every listed import, finished or not.
        "stages": stages,
        "method": (
            "imports whose articles were merged but whose re-index has not been "
            "confirmed complete; counts read from merged_rows, never estimated. An "
            "article already holding rows stamped by the current engine -- carried at "
            "import (R24) or re-indexed by an interrupted run -- is not counted as owed"
        ),
    }


#: Row 553 (ruling point 3): the keyword stamps of pending imports' articles that name an engine this machine no longer runs, per engine.
#: A carry stamps with the engine current AT THE IMPORT, so a library change before the drain turns those carried articles back into
#: owed work; this is what boot reads to say so. The same joins as :data:`_BACKLOG_SQL`, so its cost follows the pending articles too.
_BACKLOG_OLD_ENGINES_SQL = (
    "SELECT st.engine, COUNT(*) FROM merge_batches b"
    " JOIN merged_rows m ON m.batch_id = b.id AND m.table_name = 'articles'"
    " JOIN article_index_stamps st ON st.article_id = m.row_id"
    " WHERE b.status = :s AND st.engine NOT IN (:engine, :kw_legacy)"
    " GROUP BY st.engine"
)


def pending_library_change() -> dict:
    """Of the pending imports' articles, how many the drain will extract again because the text-analysis libraries changed since they
    were carried, and which libraries (``engine_change.classify``). ``{"available": False}`` when it cannot be read. Reads only."""
    from sqlalchemy import text

    from src.analytics.engine_change import library_change_for
    from src.database.session import session_scope

    try:
        engine_id, engine_legacy = _backlog_engines()
        with session_scope() as session:
            rows = session.execute(
                text(_BACKLOG_OLD_ENGINES_SQL), {"s": _STATUS_MERGED, "engine": engine_id, "kw_legacy": engine_legacy}
            ).fetchall()
            out = library_change_for(session, [(r[0] if isinstance(r[0], str) else None, int(r[1])) for r in rows])
    except Exception as exc:  # noqa: BLE001 - a statement must degrade, never block the drain
        from src.monitoring.secret_scrub import log_failure

        log_failure(_LOG, "could not read whether the pending imports owe work to a library change", exc, level=logging.WARNING)
        return {"available": False}
    return {"available": True, **out}


def reindex_imported_articles(
    batch_id: int,
    *,
    commit_batch: int | None = None,
    workers: int | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    stats: dict | None = None,
    should_stop: Callable[[], bool] | None = None,
    bump_epoch: bool = True,
    defer_counters: bool = False,
    should_flush: Callable[[int, float], bool] | None = None,
) -> dict:
    """Recompute CORE-ENGINE metadata for the articles imported by ``batch_id``.

    Maintainer ruling 2026-06-19 (P0-4): a backup may have been produced by an OLDER
    extraction engine, so its merged-in keyword/date/place/entity rows can be
    misaligned with the current engine. Run AFTER the atomic swap, so the ORM points
    at the merged live DB and ``merged_rows`` (carried in from the working copy) names
    the imported article rowids = their live ids (articles.id == rowid). ``index_article``
    overwrites those derived rows with current-engine output; AI artifacts
    (article_analyses summaries/translations, ai_keyword) are left verbatim.

    ``commit_batch`` / ``workers`` / ``progress_cb`` (restore-merge re-index perf,
    2026-07-19 -- field report: this used to be an entirely silent, single-core,
    per-article-fsync phase that a large restore could spend HOURS in while the
    caller's UI stayed frozen on the prior "merging" step's last progress) are
    threaded straight through to :func:`src.analytics.store.reindex_articles` -- see
    there for the batching/parallel-precompute contract. ``commit_batch=None``
    (default) reads the env var above; ``workers=None`` uses
    :func:`src.analytics.reindex_parallel.worker_count`'s own default.

    ``bump_epoch`` (2026-09-21) is passed straight through to
    :func:`~src.analytics.store.reindex_articles`. A caller that drains SEVERAL import
    batches in one run passes False and takes the two bumps itself -- see there for why
    a start bump alone is not enough."""
    from sqlalchemy import text

    from src.analytics.extract import get_extractor
    from src.analytics.store import reindex_articles
    from src.database.session import session_scope
    from src.database.stand_in import stand_in_article_ids

    if commit_batch is None:
        commit_batch = _default_reindex_commit_batch()
    if stats is None:
        stats = {}  # the count of ids that named no article comes back through it (below)

    with session_scope() as session:
        kw_ids = _backlog_engines()
        www_id = _backlog_www_engine()
        # Row 423: newest first (see _BATCH_NEWEST_FIRST_SQL), so a large import's recent news is analysed first rather than last. That
        # order needs the stamps as its resume cursor; when an engine identity cannot be computed nothing is ever stamped, so the batch
        # falls back to ascending id order and its exact id watermark (a stamp-less resume would otherwise start again from the top).
        newest_first = "<unknown>" not in (kw_ids[0], www_id)
        ordered = _batch_in_drain_order(session, batch_id, newest_first=newest_first)
        # R24: an article whose rows are already stamped by the engine this re-index would
        # run -- carried at import, or finished by an earlier interrupted run -- would be
        # re-indexed into exactly the rows it already has. Skipped. Read from
        # the narrow stamps tables, never from the article rows. R415: BOTH stamps -- an article with only the keyword
        # stamp still owes its places and entities, and one with only the www stamp still owes its keywords.
        certified = {
            int(r[0])
            for r in session.execute(
                text(
                    "SELECT m.row_id FROM merged_rows m"
                    " JOIN article_index_stamps st ON st.article_id = m.row_id"
                    " JOIN article_www_stamps ws ON ws.article_id = m.row_id"
                    " WHERE m.batch_id = :b AND m.table_name = 'articles'"
                    " AND st.engine IN (:e, :el) AND ws.engine = :w"
                ),
                {"b": batch_id, "e": kw_ids[0], "el": kw_ids[1], "w": www_id},
            ).fetchall()
        }
        # A stand-in (the place-holder a salvage copy writes at a lost id, which a backup of that copy carries and the merge records here) is
        # never re-indexed: asked for, it would leave the batch one short of its total for ever and the batch would never be stamped done.
        all_ids = _owed_in_order(ordered, certified | stand_in_article_ids(session))
        batch_total = len(ordered)
        del ordered  # a corpus-long list: not held through the pass
        if not all_ids:
            mark_reindex_complete(batch_id)
            out0: dict = {"reindexed": 0, "failed": 0}
            if certified:
                out0["already_certified"] = len(certified)
            return out0

        # RESUME (row 423). Newest first, the stamps are the exact cursor: ``index_article`` writes both in the same transaction as the
        # article's rows, so after a crash "owed = batch - certified - stand-ins" above is exactly what remains, in any order. An article
        # the pass finished without stamping (its places-and-entities savepoint failed) is owed again and redone on a resume -- slower,
        # never a skip. The cursor file then serves the progress line and the journal, its ``last_id`` diagnostic only. In the ascending
        # fallback order the id watermark is exact, as before: every id at or below it is finished; a missing, foreign or other-order
        # watermark starts from the top -- correct, only slower.
        order = "newest" if newest_first else "id"
        resume_after = _load_reindex_cursor(batch_id, order=order)
        ids = _ids_after(all_ids, resume_after) if resume_after is not None and not newest_first else all_ids
        already = len(all_ids) - len(ids)

        # "Did this resume or start over?" -- answered from the artefact, with the
        # raw cursor so a FOREIGN checkpoint (a different batch's, correctly
        # ignored) is distinguishable from no checkpoint at all.
        from src.backup import runlog as _runlog

        _raw = peek_reindex_cursor()
        _runlog.milestone(
            "reindex_resume",
            batch_id=batch_id,
            cursor_on_disk=_raw,
            cursor_batch_id=(_raw or {}).get("batch_id"),
            # Newest first (row 423) a diagnostic only: the last article the previous run finished. In the id order, the cursor.
            resumed_after_id=resume_after,
            drain_order=order,
            # Row 423: what the stamps say is done (carried at import or finished by an earlier run) plus, in the id order, what the
            # watermark skips: what this resume does not redo.
            already_done=len(certified) + already,
            # BOTH denominators, named. `remaining` is what this invocation will
            # walk; `batch_total` is the batch. "3000/686896" meant different
            # things in different lines before they were both stated.
            remaining=len(ids),
            batch_total=batch_total,
        )

        if not ids:
            mark_reindex_complete(batch_id)
            out: dict = {"reindexed": 0, "failed": 0}
            if already:
                out["resumed_already_done"] = already
            return out

        total = len(ids)

        def _tracked(done: int, _total: int) -> None:
            # Persist the progress as the re-index advances: in the id order the resume cursor, newest first (row 423) the progress line
            # and a diagnostic, the stamps saying what a resume skips. `done` counts the articles FINALISED (reindexed
            # or failed), in list order, so ids[done-1] is the last one that completed --
            # EXACTLY when every id of the list names an article. An id that names none (an
            # imported article deleted since: ``merged_rows`` has no cascade) is not counted
            # by the pass until the batch has ended, so after one `done` lags the list and
            # ids[done-1] is an EARLIER id than the last that completed. That is the safe
            # direction: a resume redoes the articles between (the re-index is idempotent)
            # and can never skip one, which counting the absent id here, before the articles
            # that precede it in the list are done, would (a crash would resume past them).
            if 0 < done <= total:
                _save_reindex_cursor(
                    batch_id, last_id=ids[done - 1], done=already + done, total=len(all_ids), order=order
                )
            if progress_cb is not None:
                progress_cb(already + done, len(all_ids))

        result = reindex_articles(
            session,
            extractor=get_extractor("baseline"),
            article_ids=ids,
            commit_batch=commit_batch,
            workers=workers,
            progress_cb=_tracked,
            stats=stats,
            should_stop=should_stop,
            bump_epoch=bump_epoch,
            # R22: passed through, never decided here. Whether the machine is exclusive
            # is the DRAIN's fact (the collector may start between batches), and the
            # marker's lifecycle spans every batch of a run -- so one caller up owns
            # both, exactly as it already owns the exclusive commit_batch.
            defer_counters=defer_counters,
            # Passed through, never decided here: whether a writer may be waiting is the CALLER's fact. The backlog drain and the
            # restore's own re-index hand the hold policy; a caller that passes none gets the count rule.
            should_flush=should_flush,
        )
        # Only a batch that reached the end is stamped done. Anything short of that
        # deliberately stays 'merged', so the backlog survives the interruption -- the
        # whole point of not merging the derived rows in the first place.
        # An id that named no article when its window was loaded (an imported article deleted before its batch drained: ``merged_rows`` has no
        # cascade) is finished too: there is nothing to index, and counting it out is what lets such a batch ever be stamped done.
        finalised = int(result.get("reindexed", 0)) + int(result.get("failed", 0))
        if finalised + int(stats.get("absent", 0)) >= total:
            mark_reindex_complete(batch_id)
            if finalised < total and progress_cb is not None:
                # The pass never counts an id that named no article, so its last report ended short of the batch: say that the batch is done, so
                # the bar a caller draws from it ends full. (Report-only, like the pass's own: it must never undo a stamp.)
                try:
                    progress_cb(len(all_ids), len(all_ids))
                except Exception as exc:  # noqa: BLE001
                    # The TYPE only, no exc_info: the callback is the caller's job-state writer, so what it raises is not ours, and a traceback
                    # (and the error it was raised from) ends in the engine's own words.
                    _LOG.debug("could not report the finished batch's progress (%s)", type(exc).__name__)
        if already:
            result["resumed_already_done"] = already
        if certified:
            result["already_certified"] = len(certified)
        return result


def _meminfo_mb(*keys: str) -> dict[str, int]:
    """Read the named ``/proc/meminfo`` fields, in MiB.

    ``/proc/meminfo`` rather than ``psutil`` for the same reason
    ``vllm_lifecycle._total_ram_bytes`` does: psutil is an optional extra
    ([analysis]) and a core install must not silently lose the measurement.

    A key absent from the result means "could not be read" -- an honest unknown,
    never a fabricated number, and the caller falls back to the fixed default."""
    want = set(keys)
    out: dict[str, int] = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                name, _, rest = line.partition(":")
                if name not in want:  # guard clauses keep the loop's back-edge inside the ``with`` (src/utils/interrupts.py)
                    continue
                # "MemAvailable:   10261176 kB"
                out[name] = int(rest.split()[0]) // 1024
                if len(out) < len(want):
                    continue
                break
    except (OSError, ValueError, IndexError):
        return {}
    return out


def _bounded_by_cgroup(machine_mb: int | None, key: str) -> int | None:
    """``machine_mb`` bounded by the cgroup memory limit this process runs under (R302), through the one helper every memory verdict
    uses (``src.config.cgroup_memory.effective_memory``). ``/proc/meminfo`` is the HOST's figure: inside a container the kernel kills
    at the cgroup limit, so an import cache sized from the host could outgrow the container. Unreadable stays the machine's figure."""
    try:
        from src.config.cgroup_memory import effective_memory

        if key == "total_mb":
            got = effective_memory(machine_mb, None, read_machine=False)
        else:
            got = effective_memory(None, machine_mb, read_machine=False)
    except Exception:  # noqa: BLE001 - an unreadable cgroup leaves the machine's figure
        return machine_mb
    fig = got.get(key)
    return int(fig) if fig is not None else machine_mb


def _available_ram_mb() -> int | None:
    """Currently AVAILABLE RAM in MiB (``MemAvailable``) -- the kernel's own
    estimate of what a new allocation can get without swapping -- bounded by any cgroup limit."""
    return _bounded_by_cgroup(_meminfo_mb("MemAvailable").get("MemAvailable"), "available_mb")


def _total_ram_mb() -> int | None:
    """TOTAL physical RAM in MiB (``MemTotal``), bounded by the smallest cgroup limit."""
    return _bounded_by_cgroup(_meminfo_mb("MemTotal").get("MemTotal"), "total_mb")


#: Share of AVAILABLE RAM an owning import may claim for the merge page cache.
_IMPORT_CACHE_RAM_SHARE = 0.25
#: Share of TOTAL RAM it may claim, whatever happens to be free right now.
#:
#: These two shares now only ever scale the budget DOWN on a small machine. The
#: ceiling below is what actually decides it on anything bigger, and the reason
#: is a measurement that refuted this comment's own previous reasoning.
#:
#: WHAT THE PREVIOUS VERSION CLAIMED, AND WHY IT WAS WRONG (field 2026-08-03):
#: it argued that because the whole 14-step merge runs inside ONE
#: ``BEGIN IMMEDIATE``, "pages dirtied early cannot be evicted until the final
#: COMMIT", so a page cache handed to a long transaction is "closer to a floor
#: on residency than a ceiling" -- and concluded that a bigger machine should
#: therefore get a bigger cache.
#:
#: SQLite does not behave that way. It SPILLS dirty pages to the database file
#: as the cache fills, keeping the transaction atomic via the rollback journal /
#: WAL. Memory during an open transaction is bounded by ``cache_size``, NOT by
#: transaction size. Measured directly (encrypted, WAL, page_size 16384, a 1 GB
#: incoming corpus, the merge's own INSERT..SELECT-with-NOT-EXISTS shape):
#:
#:     cache_size    RSS held during the open transaction    spilled to the file
#:      2048 MiB                  2042 MiB                        --
#:       989 MiB                  2026 MiB                        96 MB
#:       512 MiB                  1545 MiB                       ...
#:       256 MiB                  1286 MiB                       765 MB
#:        64 MiB                  1093 MiB                       941 MB
#:        32 MiB                  1060 MiB                       984 MB
#:
#: So the cache was never a throughput lever here -- it was a residency dial,
#: and the old rule turned it up on exactly the machines least able to pay. The
#: field cost: a ~35-42 GB corpus merging into a 2.49 GB one on an 8.3 GB box
#: got a 989 MiB cache, drove RSS to 6.4 GB, pinned all 1 GB of swap 55 minutes
#: in, and spent 15.9 HOURS inside merge step 3 without finishing it. The same
#: code merged 20k-45k-article backups in 17-91 SECONDS.
#:
#: WHY A BIGGER CACHE CANNOT HELP THIS WORKLOAD: the merge's dominant step is a
#: bulk INSERT..SELECT over the whole incoming corpus. Its working set is the
#: incoming corpus -- tens of GB, always vastly larger than any cache this would
#: hand out -- so the hit rate is ~0 whatever the size. The pages are touched
#: once. Cache exists to serve re-reads, and there are none.
#:
#: NOT CLAIMED: a specific speedup. The sandbox these numbers come from has too
#: much I/O noise to state a factor, and the field scale is 35x the probe's. The
#: RSS relationship above is monotonic and reproducible; the timing relationship
#: is not, beyond "the largest cache was never the fastest".
_IMPORT_CACHE_TOTAL_SHARE = 0.125
#: Small enough that a merge cannot squeeze the OS out of the page cache it
#: needs to stream a multi-GB staged corpus; large enough to stay well clear of
#: the region where SQLite's own defaults start to hurt.
_IMPORT_CACHE_FLOOR_MB = 32
#: MEASURED (see the table above): past this the cache buys no throughput on the
#: merge's dominant shape and only adds resident bytes. This is the bound that
#: decides the budget on any machine with more than ~2 GB of RAM.
_IMPORT_CACHE_CEIL_MB = 256


def import_cache_mb() -> int:
    """Enlarged SQLite page-cache MiB for the import merge connection
    specifically (field-feedback Session A §4, "import owns the machine") --
    SEPARATE from the app's general ``OO_SQLITE_CACHE_MB``
    (``src/config/power_profiles.py``), which never reaches this connection
    (opened via the raw ``connect()`` factory, not the pooled app engine).

    SCALES DOWN ONLY. The budget is the smaller of a quarter of what is
    available right now and an eighth of the machine's total, clamped to
    [32, 256] MiB -- so a small machine gets less, and no machine gets more.

    THE CEILING IS THE POINT, and it replaces a rule that scaled UP with RAM.
    That rule was built on the belief that an open transaction pins its dirty
    pages in memory until COMMIT; SQLite actually spills them to the file as the
    cache fills, so the cache is a residency dial and not a throughput lever for
    this workload. :data:`_IMPORT_CACHE_TOTAL_SHARE` carries the measurements and
    the field failure that produced them (15.9 hours in one merge step on an
    8.3 GB box that had been handed a 989 MiB cache).

    Because the merge's dominant step streams the whole incoming corpus exactly
    once, its working set is always far larger than any cache worth handing out
    and the hit rate is ~0 at every size. Bigger simply costs more resident bytes
    that the OS then cannot use to buffer the staged file.

    ``OO_IMPORT_CACHE_MB`` still overrides absolutely -- an operator's explicit
    number is never second-guessed, in either direction, and it remains the
    escape hatch in both directions. A machine whose RAM cannot be read falls
    back to the ceiling (the measured value), never to a guess.

    A resource-usage tuning knob only, never a behaviour change: the merge's
    results are byte-identical at any cache size."""
    raw = os.getenv("OO_IMPORT_CACHE_MB", "").strip()
    if raw:
        try:
            return max(2, int(raw))
        except ValueError:
            pass
    budgets = [
        int(v * share)
        for v, share in (
            (_available_ram_mb(), _IMPORT_CACHE_RAM_SHARE),
            (_total_ram_mb(), _IMPORT_CACHE_TOTAL_SHARE),
        )
        if v and v > 0
    ]
    if not budgets:
        # Unreadable RAM falls back to the MEASURED value, not to a guess and not
        # to the floor: the ceiling is what the measurement endorses, and the
        # shares exist only to come down from it on a small machine.
        return _IMPORT_CACHE_CEIL_MB
    return max(_IMPORT_CACHE_FLOOR_MB, min(_IMPORT_CACHE_CEIL_MB, min(budgets)))


# The canonical stage sequence a restore walks, in order. Kept BESIDE the
# ``timings.stage(...)`` calls in run_restore that produce it -- a drift here shows
# up immediately as a wrong "phase N of M", and tests/test_restore_stage_plan.py
# pins the two lists against each other by reading this module's own source.
_RESTORE_STAGES_ALWAYS: tuple[str, ...] = (
    "prepare_staged",
    "snapshot_working_copy",
    "merge",
    "verify",
)
# The HELD tail (checkpoint interval K, 2026-09-07): an item merged into a working
# copy the caller is carrying stops here. Its two stages are the ones that cannot
# wait for the checkpoint -- see the held branch in run_restore for why.
_RESTORE_STAGES_HELD: tuple[str, ...] = (
    "side_files_and_custody",
    "report_json_write",
)
# Everything after the dry-run early return (``if not commit``) -- i.e. only a
# COMMITTING restore reaches these. ``corpus_delta_before`` belongs HERE and not in
# _ALWAYS: a preview returns above it, so counting it made a preview's denominator
# one larger than the number of stages it walks (fixed 2026-09-07).
_RESTORE_STAGES_COMMIT: tuple[str, ...] = (
    "corpus_delta_before",
    "pre_restore_snapshot",
    "side_files_and_custody",
    "report_json_write",
    "swap",
    "corpus_delta_after",
    "corpus_epoch_bump",
    "event_mirror_refresh",
    "reindex",
    "keyword_counter_reconcile",
    "quarantine_scan",
    "work_induced_tally",
    "prune_snapshots",
)


def restore_stage_plan(
    *, commit: bool, reindex_imported: bool = True, hold_after_merge: bool = False
) -> tuple[str, ...]:
    """The stages THIS restore will actually walk, in order.

    Exists so a caller can show an honest "phase N of M" (field ruling 2026-07-29
    item 17: the number of remaining phases must be visible). M is NOT a constant --
    a dry run stops before ``corpus_delta_before``, a HELD item (checkpoint interval
    K) stops after its own report row, and a restore with ``reindex_imported=False``
    never runs the ``reindex`` stage -- so a hardcoded denominator would be a
    fabricated number, exactly the thing this project's honesty rules forbid. Pure +
    total, so it is trivially testable and can never itself fail a restore."""
    if not commit:
        return _RESTORE_STAGES_ALWAYS
    if hold_after_merge:
        return _RESTORE_STAGES_ALWAYS + _RESTORE_STAGES_HELD
    tail = tuple(s for s in _RESTORE_STAGES_COMMIT if s != "reindex" or reindex_imported)
    return _RESTORE_STAGES_ALWAYS + tail


def import_reindex_commit_batch() -> int:
    """Commit batch for the post-merge re-index when the import owns the machine
    (field report 2026-07-29: a 50,000-article import quoted a multi-hour re-index).

    WHY THIS EXISTS SEPARATELY from :func:`_default_reindex_commit_batch`: that one
    reads ``OO_REINDEX_COMMIT_BATCH``, whose default is ``1`` -- ONE COMMIT, hence one
    fsync through the SQLCipher codec, PER ARTICLE. That default is the right
    conservative choice for the BACKGROUND corpus re-index, which must interleave with
    a live scrape and therefore must not hold the single-writer gate across a long
    batch. A restore's re-index is the opposite situation: background collection is
    paused for its duration, so nothing is waiting on the gate and a wide batch is
    pure win (fewer fsyncs, fewer gate acquisitions).

    ``OO_IMPORT_REINDEX_COMMIT_BATCH`` overrides; default 200 (maintainer-ruled
    2026-07-29). NO DATA LOSS at any batch width: ``reindex_articles``' batched path
    keeps the proven rollback-then-redo-per-article fallback, so a collision or a bad
    article never drops its batch-mates -- the batch size trades fsyncs for the SIZE
    of the redo on failure, never for correctness.

    Used ONLY when the caller confirmed exclusivity (``was_paused``); otherwise the
    caller passes None and the conservative env default applies."""
    raw = os.getenv("OO_IMPORT_REINDEX_COMMIT_BATCH", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return 200


#: How long ONE batch of the backlog drain may hold the single-writer gate before it commits and lets whoever is waiting in. It
#: protects the writer that ARRIVES while the drain runs on a wide batch: a UI save, a settings write, the Wikipedia drain. Every
#: one of them waits behind the whole batch, and ``commit_batch=200`` is 36 s of gate at the 333 articles a minute the field
#: measured on 27 Sep and 60 to 175 s on the machine that crashed on 30 Sep (the watchdog logged holds of 60.3 to 73.3 s, which
#: are the first sample past its 60 s threshold, not the lengths). Ten seconds is what a person waits for a save to land before
#: they try it again. The question is asked between articles, so a hold is the target plus the article in flight plus the commit,
#: and it is a ceiling on the wait, not a rate target: wherever batches finish under it and nobody queues, the drain keeps the wide
#: width. A writer that is queued ends the batch sooner, once it has held the gate for ``REINDEX_QUEUED_WRITER_MIN_HOLD_S``; the
#: gate is first in first out and a grant always stages one article, so both sides make progress. ``OO_REINDEX_HOLD_TARGET_S``
#: overrides; 0 is the count-only rule this replaced.
REINDEX_HOLD_TARGET_S = 10.0

#: The least a batch holds the gate before a QUEUED WRITER may end it. It protects the drain's apply cost under a writer that is
#: always queued and that the idle test does not see (the Wikipedia drain): without it every article that finds someone waiting
#: commits alone, and a commit is about 0.1 s on the measured machine, so width 10 already cost 17 to 39 % more apply time and one
#: commit per article would cost far more. A second is long enough to batch tens of articles at the measured 27 articles/s (a few
#: at the field's 5.5) and short enough that a person's save waits about a second, not ten. The age target above is not affected:
#: a batch that has held the gate for the target commits whatever the queue says.
REINDEX_QUEUED_WRITER_MIN_HOLD_S = 1.0


def reindex_hold_target_s() -> float:
    """``OO_REINDEX_HOLD_TARGET_S`` or :data:`REINDEX_HOLD_TARGET_S`; 0 switches the early commit off.

    A value that is not a finite number of seconds at or above zero falls back to the default rather than to "off": an
    unreadable override is a typo, and a typo that silently removed the bound would put the 200-article holds back."""
    raw = os.getenv("OO_REINDEX_HOLD_TARGET_S", "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return REINDEX_HOLD_TARGET_S
        if math.isfinite(value) and value >= 0:
            return value if value > 0 else 0.0  # "-0" parses to -0.0, which the drain would publish as the target in force
    return REINDEX_HOLD_TARGET_S


#: R724 (2026-11-15): the hold target for the backlog drain's batches WHILE THE COLLECTOR IS RUNNING. Until then a drain that
#: shared the machine committed one article at a time (R21), which the field's live re-index rate measured as the slowest part of
#: a multi-day run; it now takes the import's wide width, bounded by this target, and the collector still wins the gate the way
#: every writer does: once it is queued, the batch ends after :data:`REINDEX_QUEUED_WRITER_MIN_HOLD_S`. Two seconds, so a batch
#: that nobody queues behind still gives the gate back often. ``OO_REINDEX_COLLECTING_HOLD_TARGET_S`` overrides; 0 is the old
#: one-article-per-commit rule while collecting.
REINDEX_COLLECTING_HOLD_TARGET_S = 2.0


def reindex_collecting_hold_target_s() -> float:
    """The drain's hold target while the collector runs (R724): ``OO_REINDEX_COLLECTING_HOLD_TARGET_S`` or
    :data:`REINDEX_COLLECTING_HOLD_TARGET_S`, never above :func:`reindex_hold_target_s`, and 0 whenever that one is 0.

    0 means the wide batch is not used while collecting. The general target being 0 is the operator saying "count-only", and a
    wide count-only batch with the collector waiting is the 36 s hold the target exists to prevent, so it switches this off too.
    An unreadable override falls back to the default, for :func:`reindex_hold_target_s`'s reason."""
    general = reindex_hold_target_s()
    if general <= 0:
        return 0.0
    value = REINDEX_COLLECTING_HOLD_TARGET_S
    raw = os.getenv("OO_REINDEX_COLLECTING_HOLD_TARGET_S", "").strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = REINDEX_COLLECTING_HOLD_TARGET_S
        if math.isfinite(parsed) and parsed >= 0:
            value = parsed if parsed > 0 else 0.0
    return min(value, general)


#: Row 446 (R852's P1, 2026-11-28): the hold target while nothing else should be writing, that is while an import owns the machine
#: (the exclusive window) or while the backlog drain runs with the collector stopped and no window open. Measured on a 150k encrypted
#: store (16 KiB pages): a commit writes about 3.6 MB of WAL per article, because the article's mention rows land at random places in
#: ten indexes, so fewer and wider commits are the lever; batches of 500 instead of about 160 cut commit time by 51 % and writer time
#: by 15 %. WHY 30 AND NOT MORE: a hold is the target, plus the article in flight, plus the commit (about 7 s at width 500 there, and
#: the longest hold seen was 37.8 s), so 30 s keeps the worst case near 41 s, well under the write-gate watchdog's 60 s. The queued
#: writer's 1 s rule is unchanged, so a UI save still waits about a second. ``OO_REINDEX_OWNED_HOLD_TARGET_S`` may LOWER it, never
#: raise it past this cap; an explicit ``OO_REINDEX_HOLD_TARGET_S`` is the operator's word and applies here too.
REINDEX_OWNED_HOLD_TARGET_S = 30.0

#: Row 446: the batch width while the machine is owned (see above). The re-index's precompute window is 500 articles and a window's
#: end always commits, so 500 lets the window be the batch. ``OO_IMPORT_REINDEX_COMMIT_BATCH``, when set, is the operator's width
#: and wins; the owned width is never narrower than :func:`import_reindex_commit_batch`.
REINDEX_OWNED_COMMIT_BATCH = 500


def reindex_owned_hold_target_s() -> float:
    """The hold target while the machine is owned (row 446): :data:`REINDEX_OWNED_HOLD_TARGET_S`, lowered by
    ``OO_REINDEX_OWNED_HOLD_TARGET_S`` (never raised past the cap), and the general target whenever the operator set
    ``OO_REINDEX_HOLD_TARGET_S`` (0 there is count-only everywhere). An unreadable override falls back to the cap's default, for
    :func:`reindex_hold_target_s`'s reason; an override of 0 means "no owned target", that is the general one."""
    general = reindex_hold_target_s()
    if general <= 0 or os.getenv("OO_REINDEX_HOLD_TARGET_S", "").strip():
        return general
    value = REINDEX_OWNED_HOLD_TARGET_S
    raw = os.getenv("OO_REINDEX_OWNED_HOLD_TARGET_S", "").strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = REINDEX_OWNED_HOLD_TARGET_S
        if math.isfinite(parsed) and parsed >= 0:
            value = parsed if parsed > 0 else general
    return min(value, REINDEX_OWNED_HOLD_TARGET_S)


def reindex_owned_commit_batch() -> int:
    """The batch width while the machine is owned (row 446): ``OO_IMPORT_REINDEX_COMMIT_BATCH`` when the operator set it, else
    :data:`REINDEX_OWNED_COMMIT_BATCH`, never narrower than :func:`import_reindex_commit_batch`."""
    base = import_reindex_commit_batch()
    if os.getenv("OO_IMPORT_REINDEX_COMMIT_BATCH", "").strip():
        return base
    return max(base, REINDEX_OWNED_COMMIT_BATCH)


def reindex_flush_policy(
    target_s: float | None = None,
    *,
    owned_target_s: float | None = None,
    owned: Callable[[], bool] | None = None,
) -> Callable[[int, float], bool] | None:
    """The drain's early-commit policy for :func:`~src.analytics.store.reindex_articles`' ``should_flush``.

    A batch commits at the next article after it has held the gate for ``target_s`` seconds, OR once it has held it for at least
    :data:`REINDEX_QUEUED_WRITER_MIN_HOLD_S` and another writer is queued behind it, whichever comes first; ``commit_batch`` stays
    the ceiling on its size. The question is only asked of a batch holding at least one article, so the floor is one article and a
    pass always makes progress however slow a single article is.

    Row 446: with ``owned_target_s`` and ``owned``, the target is ``owned_target_s`` while ``owned()`` answers True, read again AT
    EVERY QUESTION, so the batch falls back to ``target_s`` the moment the window ends or the collector starts (a collector that
    starts is also a queued writer, under the same 1 s rule). An ``owned()`` that raises answers False: unknown ownership is never
    assumed ownership.

    ``None`` when the target is 0 (the operator's way back to the count-only rule): the caller then passes no policy at all."""
    target = reindex_hold_target_s() if target_s is None else target_s
    if target <= 0:
        return None
    from src.database.writer import write_gate_waiters

    wide = owned_target_s if owned is not None and owned_target_s is not None and owned_target_s > target else None

    def _owned_now() -> bool:
        try:
            return bool(owned())  # type: ignore[misc]
        except Exception:  # noqa: BLE001 - unknown ownership is never ownership
            return False

    def _should_flush(staged: int, held_s: float) -> bool:
        if held_s >= REINDEX_QUEUED_WRITER_MIN_HOLD_S and write_gate_waiters() > 0:
            return True
        if held_s < target:
            return False
        if wide is None or held_s >= wide:
            return True
        return not _owned_now()

    return _should_flush


def _restore_reindex_policy(stats: dict) -> Callable[[int, float], bool] | None:
    """The early-commit policy for the re-index that ends a restore, with the target in force published beside the seconds it produced.

    The restore's width is :func:`import_reindex_commit_batch` (200) when the import owns the machine, and 200 articles are 36 s of
    the single-writer gate at the field's rate: nothing is collecting, but a save from the UI still waits behind the whole batch.
    The same policy the backlog drain hands its batches ends one at the hold target or when a writer queues. ``None`` when
    ``OO_REINDEX_HOLD_TARGET_S`` is 0 (the count-only rule); ``stats["hold_target_s"]`` says which rule ran."""
    target = reindex_hold_target_s()
    stats["hold_target_s"] = target
    owned_target = reindex_owned_hold_target_s()
    if owned_target > target and _import_owns_the_machine():
        # Row 446: the higher target while the import owns the machine, re-read at every question.
        stats["owned_hold_target_s"] = owned_target
        return reindex_flush_policy(target, owned_target_s=owned_target, owned=_import_owns_the_machine)
    return reindex_flush_policy(target)


def _import_owns_the_machine() -> bool:
    from src.shared import import_owns_the_machine

    return import_owns_the_machine()


class WriterJobsRefused(RestoreRefused):
    """R659's refusal: a registered background job is writing to the corpus. A :class:`RestoreRefused`, so every caller that already
    reports a refusal reports this one; its own class only so the run journal can say which refusal it was."""


#: The refusal's fixed words (R659). The page turns them into the operator's language (``ooServerText`` in app-core.js), so a change
#: here is a change there too (tests/test_restore_refuses_writer_jobs.py pins both).
_WRITER_JOBS_REFUSAL = (
    "a background job is writing to your corpus ({jobs}) — nothing was imported, and nothing was written to your corpus. What it "
    "writes during an import would be lost when your corpus is switched. Let it finish, or stop it if it can be stopped, then import again."
)
#: R712: a restore refused while a backup export runs (R701's one export job). Its own sentence, because the export does not
#: WRITE to the corpus -- it reads it -- and the writer sentence above would say otherwise. The page reads it back in the operator's
#: language (``ooServerText`` in app-core.js; tests/test_export_job.py pins both).
_EXPORT_RUNNING_REFUSAL = (
    "a backup export is running ({job}) — nothing was imported, and nothing was written to your corpus. An import would switch the "
    "corpus the export is reading. Let the export finish, or pause it, then import again."
)
#: How long a committing restore waits for the jobs it may stop (``stops_for_restore``) to reach their next safe point.
_STOP_FOR_RESTORE_S = 30.0


def refuse_while_writer_jobs_run(*, may_wait: bool = True) -> None:
    """Refuse a committing restore while a registered background job that commits to the corpus is running (R659, queue item 21, option B
    reduced).

    Everything such a job commits between the working copy and the swap is discarded by the swap, so the restore refuses rather than lose it.
    The list is the registry's own ``is_writer`` flags (:func:`src.jobs.background.running_writer_jobs`), never a second hand-kept list. A
    job flagged ``stops_for_restore`` (the re-index drain: it resumes from its watermark, and the import, or the import queue once its run
    has ended, starts it again) is stopped first, with one bounded wait, and named only if it is still running after it; when the restore
    refuses anyway (another writer runs), the jobs it stopped are started again before it raises. Called before the backup is staged (the volume restore, the
    single-file restore), before ``run_restore`` prepares anything, and again at the working copy.

    STATED LIMITS: a job started AFTER the working copy is not caught (the swap's own barrier waits only for a lease holder), except a
    job flagged ``stops_for_restore``, whose start :func:`run_restore` holds while it commits (row 383); writers that are
    not registry jobs (the collection pass, the housekeeping lane, the Wikipedia drain, API write routes) are outside this list, as are
    writers left unflagged on purpose (``tests/test_job_writer_flags.py``). A writer the restore does not stop or pause for itself refuses a
    restore asked for directly until it ends or the operator stops it (where it can be stopped); inside an import run it is waited for
    (row 1110). The jobs the app starts by itself and resumes (``resume_after_import``: the title index, the daily counts, the heal, the
    Insights backlog, the scheduler's language detection) are paused instead (row 1110). In a checkpoint group a
    refusal at a later item discards the merges the group was still holding, as any refusal there does: the operator imports again."""
    from src.backup import writer_wait

    # Row 1110: inside the import queue's run the restore WAITS for what blocks it (a job the operator started, an export, an app job
    # that did not reach its safe point in time) and goes on by itself when it ends; only the run's Stop, a shutdown or a wipe ends the
    # wait. Outside a run (a restore asked for directly) nothing waits: the refusal below stands, as before.
    # ``may_wait=False``: a restore merging into a CARRIED working copy (a checkpoint group's later item) or checking again after its
    # lease checks never waits: the copy was taken before what it would wait for wrote, so the swap would throw those writes away. It
    # refuses, as R659 did, and the group is discarded (the operator's work stays in the live file).
    # A job parked for the import's own window (the summary and translation queue) is never waited for: it refuses by name.
    run_stop = writer_wait.wait_policy()
    should_stop = run_stop if may_wait else None
    blocking = _writer_check_once(should_stop, run_stop)
    while blocking is not None:
        # (``should_stop`` is never None here: a check that may not wait raised its refusal instead of answering)
        if should_stop is None or not writer_wait.wait_a_moment(should_stop, blocking):
            raise WaitStopped(writer_wait.STOPPED_WHILE_WAITING)
        blocking = _writer_check_once(should_stop, run_stop)
    writer_wait.clear()


def refuse_for_parked_writers() -> None:
    """Row 1110: raise the R659 refusal, naming them, while a writer job is parked for an exclusive window (the summary and translation
    queue): an import holds its window for its whole run, so waiting for such a job could never end. The job goes on when the window
    closes; the operator can stop it and import again."""
    from src.jobs.background import parked_writer_labels

    parked = parked_writer_labels()
    if parked:
        _raise_writer_jobs_refused(parked, ParkedWriterRefused)


class ParkedWriterRefused(WriterJobsRefused):
    """Row 1110: refused for a job parked for the import's own window: it parks for the whole run, so the queue ends the run on it
    instead of failing every item in turn."""


def _raise_writer_jobs_refused(labels: list[str], cls: type[WriterJobsRefused] = WriterJobsRefused) -> NoReturn:
    """Raise the R659 refusal naming ``labels`` (ONE place the sentence is built)."""
    raise cls(sentence.said(_WRITER_JOBS_REFUSAL, jobs=sentence.judged("; ".join(labels))))


class WaitStopped(WriterJobsRefused):
    """Row 1110: an import's wait for other work was ended by its Stop, a shutdown or a wipe. A :class:`WriterJobsRefused`, so every caller
    reports it as the refusal it is (nothing imported by it); its own class so the queue ends the run on it instead of the next item."""


def _writer_check_once(should_stop: Callable[[], bool] | None, run_stop: Callable[[], bool] | None = None) -> list[str] | None:
    """One pass of :func:`refuse_while_writer_jobs_run`: None when nothing blocks the restore any more; the labels of what still blocks
    it when the import may wait (``should_stop`` given); otherwise raises the refusal, as R659 did. A job it stopped and a job it paused
    stay stopped while it waits (the import starts them again when it ends, whichever way it ends). ``run_stop``: the import run's Stop
    (also for a check that may not wait): the joins watch it, and the asks stand, since the run's end starts the jobs again."""
    from src.backup import writer_wait
    from src.jobs.background import (
        pause_jobs_for_import,
        running_writer_jobs,
        stop_jobs_for_restore,
    )

    waiting = should_stop is not None
    if waiting:
        refuse_for_parked_writers()
    said = writer_jobs_refusal()
    if said:
        if not waiting:
            raise WriterJobsRefused(said)
        return _blocking_labels()
    # Row 1110: the jobs the app started by itself step aside at their next safe point; the re-index drain stops as R659 made it. A run
    # that waits joins them for one poll at a time, watching its Stop, and its ask stands while it waits (the loop asks again anyway).
    patience = writer_wait.POLL_S if waiting else _STOP_FOR_RESTORE_S
    deadline = time.monotonic() + patience  # ONE deadline for both (a refusing restore waits its patience once, never twice)
    pause_jobs_for_import(patience, should_stop=run_stop)
    _remember_stopped(stop_jobs_for_restore(max(0.0, deadline - time.monotonic()), should_stop=run_stop))
    running = running_writer_jobs()
    if not running:
        return None
    if waiting:
        return [label for _kind, label in running]
    # Nothing is imported, so nothing else would start the stopped drain again. The jobs paused for the import are left to the caller,
    # whose end resumes them in every case (the volume restore once its own hold is released, the single-file restore in its finally).
    start_jobs_stopped_for_restore(resume_paused=False)
    _raise_writer_jobs_refused([label for _kind, label in running])


def _blocking_labels() -> list[str]:
    """The labels of what :func:`writer_jobs_refusal` refuses for now: a running export, then the writers the restore may not stop."""
    from src.backup.export_job import running_export_label
    from src.jobs.background import running_writer_jobs

    labels: list[str] = []
    export = running_export_label()
    if export:
        labels.append(export)
    labels.extend(label for _kind, label in running_writer_jobs(include_stoppable=False))
    return labels


def writer_jobs_refusal() -> str | None:
    """The refusal :func:`refuse_while_writer_jobs_run` raises before it stops anything, or None; it stops nothing itself.

    A running backup export (R712), then a running writer the restore may not stop. A job it may stop (the re-index drain) is
    not named here: the restore stops it when it runs. The import queue asked this at its start (row 328) until row 1110;
    it now waits while this answers. Raises only what the registry raises."""
    from src.jobs.background import running_writer_jobs

    # R712: a running backup export refuses the restore and is named, before anything is stopped. It is not a writer (it reads the
    # corpus), so it is not in the registry's writer list; the volume job already refuses a second volume job, but the export's
    # large-data phase leaves that manager idle, and the single-file restore never asked it.
    exporting = export_refusal()
    if exporting:
        return exporting
    # The writers it may not stop FIRST: a restore that will refuse anyway stops nothing (security and correctness reads of a18a7d01).
    blocking = running_writer_jobs(include_stoppable=False)
    if blocking:
        return _WRITER_JOBS_REFUSAL.format(jobs="; ".join(label for _kind, label in blocking))
    return None


def window_parking_refusal() -> str | None:
    """Row 1110: the refusal an import queue start raises while a writer runs that itself waits for an import's window (the summary and
    translation queue), naming it; None when none runs. Never raises."""
    from src.jobs.background import window_parking_writer_labels

    labels = window_parking_writer_labels()
    return _WRITER_JOBS_REFUSAL.format(jobs="; ".join(labels)) if labels else None


def export_refusal() -> str | None:
    """The refusal a committing restore raises while a backup export runs (R712), naming it; None when none runs. Never raises."""
    from src.backup.export_job import running_export_label

    label = running_export_label()
    return _EXPORT_RUNNING_REFUSAL.format(job=label) if label else None


#: The kinds a committing restore stopped (``stops_for_restore``) and has not yet started again (R659).
_STOPPED_FOR_RESTORE: set[str] = set()
_STOPPED_LOCK = threading.Lock()


def _remember_stopped(kinds: list[str]) -> None:
    with _STOPPED_LOCK:
        _STOPPED_FOR_RESTORE.update(kinds)


def start_jobs_stopped_for_restore(*, resume_paused: bool = True) -> list[str]:
    """Start again the jobs a committing restore stopped, whatever its outcome (R659): called where a restore ends (the volume restore's
    and the single-file restore's ``finally``) and by a refusal. A successful import with its re-index deferred has already started the
    drain (``hand_off_reindex``; this start then finds it running and does nothing); a refused, failed or stopped restore, or one that
    re-indexed inline, has not, and nothing else would. Inside an import run's window it starts nothing and forgets the kinds: the run starts
    the drain once, when it ends. A job the operator cancelled since is never started. Never raises; returns the kinds started."""
    try:
        from src.scheduler.runner import exclusive_window_open

        with _STOPPED_LOCK:
            kinds = sorted(_STOPPED_FOR_RESTORE)
            _STOPPED_FOR_RESTORE.clear()  # also inside a window: left there, a later restore would start a drain the operator has cancelled
        from src.jobs.background import resume_jobs_after_import, start_jobs_after_refusal

        if exclusive_window_open():
            # Inside an import run, the run starts the drain once, when it ends. Row 1110: a restore asked for directly inside another
            # holder's window still closes its own pause (a pause an import queue run owns is left alone: no owner given here), unless
            # the caller resumes it itself after its own hold (``resume_paused=False``).
            if resume_paused:
                resume_jobs_after_import()
            return []
        started = start_jobs_after_refusal(kinds)
        # Row 1110: a restore asked for directly ends here whichever way it ended: the jobs the app started and it paused, or whose start
        # it held, start again now, AFTER the drain's start (the daily counts and the heal defer to a running drain). Not when the
        # caller still holds the machine (``resume_paused=False``: the volume restore, whose collection pause is released just after
        # this): started under it, the Insights indexing would decline and not be asked again, so that caller resumes them itself once
        # its hold is released.
        if resume_paused:
            resume_jobs_after_import()
        # R825: a store swapped in with an open index window (the working copy carries the drain's marker) gets
        # its keyword indexes back: by the drain started again (it adopts the marker), else by the background
        # heal, which declines while the drain runs and finds nothing to do without a marker.
        from src.analytics.bulk_build import start_heal

        start_heal()
        return started
    except Exception:  # noqa: BLE001 - a job left stopped keeps its durable mark and its own Resume
        return []


class HalfMigratedStoreRefused(RestoreRefused):
    """R788's refusal: the live store is half way through a country-code migration, or its journal cannot be read. A
    :class:`RestoreRefused`, so every caller reports it as a refusal the operator must read (never a crash, never "an
    incompatible backup"); its own class so the run journal can say which refusal it was."""


def refuse_half_migrated_store() -> None:
    """A committing restore refuses a live store that a country migration left in both forms (R788, row 309).

    The restore copies and merges through raw connections, which the corpus engine's connect-time refusal never sees,
    and it takes the store's form from the marker alone, which still says alpha-2 while a cut run has turned some rows
    into alpha-3. Rows merged in then would change a table's row count, and the migration's resume could never finish.
    Asked like the writer-jobs check: before the backup is staged (the volume restore, the single-file restore: row 325, so a
    refusal costs no staging), before preparing and again at the working copy. The journal is read from
    the FILE each time, never from this process's cache, which is exactly what may be stale after a run it did not see. A
    journal that cannot be read refuses too: unreadable is not "no run". The words are fixed sentences, never an error's."""
    from src.config.kv_store import KvReadError, kv_get_json_checked, kv_invalidate
    from src.database.country_form import (
        JOURNAL_KEY,
        UNFINISHED_STATES,
        held_message,
        unfinished_message,
    )

    kv_invalidate(JOURNAL_KEY)
    try:
        journal = kv_get_json_checked(JOURNAL_KEY)
    except KvReadError as exc:
        if exc.held:
            raise HalfMigratedStoreRefused(sentence.said(
                "nothing was restored: {held_message}",
                held_message=sentence.judged(held_message()),
            )) from None
        raise HalfMigratedStoreRefused(
            "nothing was restored: the country migration journal of your corpus could not be read, so whether a migration "
            "was cut half way is not known. Your corpus is exactly as it was."
        ) from None
    if isinstance(journal, dict) and journal.get("state") in UNFINISHED_STATES:
        backup = journal.get("backup")
        path = backup.get("path") if isinstance(backup, dict) else None
        raise HalfMigratedStoreRefused(sentence.said(
            "nothing was restored: {unfinished_message}",
            unfinished_message=sentence.judged(unfinished_message(journal.get('state'), path)),
        ))


def _leave_counters_to_drain() -> str | None:
    """Open the R22 counter-deferral marker and COMMIT it, for a commit that leaves its counter sweep to the drain.

    Returns the marker's timestamp, or None when it could not be opened: the caller then runs the sweep as before,
    because a skipped sweep without the marker would let the counters read ``exact`` while unreconciled -- the one
    failure R22 forbids. An already-open marker keeps its earlier timestamp (``open_deferral``). Never raises."""
    try:
        from src.analytics.counter_deferral import open_deferral
        from src.database.session import session_scope

        with session_scope() as _s:
            return open_deferral(_s, reason="restore-counter-sweep-left-to-drain")
    except Exception as exc:  # noqa: BLE001 - not opened: the caller reconciles here instead
        log_failure(_LOG, "counter-deferral marker not opened; reconciling in the restore", exc, level=logging.WARNING)
        return None


@_holding_drain_starts  # OUTSIDE the net's settlement: a held drain started first could change the live store the settlement compares
@_settle_pending_net
def run_restore(
    staged: StagedArtifact,
    *,
    commit: bool,
    allow_unverified: bool = False,
    reindex_imported: bool = True,
    progress_cb=None,
    reindex_commit_batch: int | None = None,
    reindex_workers: int | None = None,
    reindex_progress_cb: Callable[[int, int], None] | None = None,
    merge_cache_mb: int | None = None,
    stage_progress_cb: Callable[[str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    exclusive: bool = False,
    source_digest: str | None = None,
    working_copy: Path | None = None,
    hold_after_merge: bool = False,
    trust_fetch_history: bool | None = None,
    final_activation: bool = True,
    counters_left_to_drain: bool = False,
    into_library_part: bool = False,
    sample_checked_carry: bool = False,
) -> dict:
    """Preview (commit=False) or perform (commit=True) a merge-restore.

    ``sample_checked_carry`` (row 1085, R1041 design C; default False, opt-in): an incoming article whose stamp names ANOTHER engine
    may still be carried when a random sample of its group (half, language, engine) re-analysed here matches row for row
    (:mod:`src.backup.sample_check`); every article carried that way is marked. The report's ``_derived_carry.sample_check`` says
    which groups were sampled and why each was carried or not.

    ``into_library_part`` (row 1084, R1040 design B, R1051, R1053; default False, opt-in): new articles whose analysis is
    carried and that name no shared row are written into new library parts after the swap (:mod:`src.backup.part_import`);
    every other article merges into the main file as before. The report's ``library_part`` says how many went where.

    ``counters_left_to_drain`` (row 422 P6, default False): True only from a caller that starts the deferred re-index
    drain after this import (the volume job when ``defer_reindex()``: its hand-off, or the queue's end). The commit then
    skips the per-item whole-corpus counter sweep, after opening the durable R22 deferral marker
    (:func:`_leave_counters_to_drain`), so the counters read ``estimated`` until the drain's closing sweep reconciles them
    in full and closes the marker. A marker that cannot be opened runs the sweep exactly as before. If the process
    stops before that sweep, the next start asks for the drain; with ``OO_NO_SCHEDULER=1`` or
    ``OO_REINDEX_AUTORESUME=0`` it does not, and the counters stay ``estimated`` (never ``exact``) until a drain runs.

    ``final_activation`` (R827 R7(a), default True): False only for an import queue's INTERMEDIATE checkpoint,
    one after which another backup of the run will merge. Such a commit checks the tables the import wrote
    (a known write set) instead of walking the whole file, and leaves a durable "unverified activation" record
    until a whole-file check of the live corpus passes (:func:`check_live_after_scoped_activation`): the run's
    final activation, the queue's own check when it ends early, or the next start's.

    ``reindex_imported`` (default True): after the swap, recompute core-engine
    metadata for the imported articles (P0-4). The MERGE-ENGINE correctness suite
    (commutativity/idempotency/crash-safety) passes False to test the engine in
    isolation — the re-index is a one-directional post-step (it makes the FULL
    restore direction-dependent in DERIVED data by design) with its own test.

    ``reindex_commit_batch`` / ``reindex_workers`` / ``reindex_progress_cb``
    (2026-07-19): passed straight through to :func:`reindex_imported_articles` for
    that post-swap re-index. Kept as a SEPARATE callback from ``progress_cb`` (which
    reports the 14-step table-merge above via a ``(step_done, step_total, step_name)``
    signature): the re-index reports a plain ``(done, total)`` over a different unit
    of work (articles, not table-merge steps), so a caller distinguishes the two
    phases explicitly instead of guessing from a shared callback's arity.

    ``merge_cache_mb`` (2026-07-24, "import owns the machine"): forwarded to
    :func:`merge_corpus`'s ``cache_mb`` — a resource-usage tuning knob only.

    Preview and commit run THE SAME merge code against a disposable working
    copy, so the preview's numbers are exactly what a commit would do to the
    then-current corpus.

    PER-STAGE TIMING (2026-07-24 field-feedback Session A §4, "instrument
    first"): every distinct stage's wall-clock time is recorded into
    ``report["timings"]`` (via :class:`~src.backup.timing.StageTimings`) —
    MEASUREMENT ONLY, the timer's own exception-safety property guarantees it
    never changes control flow or swallows a failure (see
    ``tests/test_backup_timing.py``). Attached before every return so even a
    refused/preview-only report carries the stages that actually ran.

    ``stage_progress_cb`` ("progress everywhere", §4 item 2): fired with just
    the stage NAME the instant each stage BEGINS — a coarse "now doing: swap"
    ping for the stages (B/D/E/G) that have no callback of their own (unlike
    the fine-grained 14-step ``progress_cb`` or the per-article
    ``reindex_progress_cb``). Report-only, never load-bearing.

    The contract stays ONE argument on purpose. An earlier cut of the 2026-07-29
    "phase N of M" work widened it to ``(name, index, total)``, which is a SILENT
    breaking change: ``StageTimings`` wraps ``on_start`` in its own try/except, so
    a caller still passing a 1-argument callable stopped receiving pings entirely,
    with no error anywhere. A caller that wants the position derives it from
    :func:`restore_stage_plan` — which is public, pure and drift-guarded for
    exactly that purpose.

    ``should_stop`` (field ruling 2026-07-29 item 15, "stop/abort is IMMEDIATE,
    losing the current import"): polled at every PRE-SWAP stage boundary and
    between the 14 merge steps. Every one of those stages works on the
    disposable ``.restore-<hex>`` staging dir and the ``working.db`` copy, so
    aborting there raises :class:`RestoreAborted` with the live corpus
    byte-identical -- a genuinely free, genuinely complete abort.

    The LAST poll is immediately before ``swap``. From ``os.replace`` onward
    there is deliberately NO abort hook: the swap is atomic and there is no
    sound undo for it (a ``merged_rows`` delete leaves dangling ids, hash-joined
    rows legitimately attach to PRE-EXISTING articles, and nothing repairs the
    counters afterward), so offering one would be fabricated capability. The
    post-swap tail (re-index, counters, tallies) is resumable work that a Stop
    simply leaves for later, which the caller reports as such rather than as an
    undo.

    ``exclusive`` (import-speed fix 2026-07-30): the caller asserts that this restore
    OWNS the machine -- background collection is paused. WHAT THAT PAUSE IS (R360): the
    exclusive window stops the collection loop (a bounded join) and refuses the next
    "Run now"; a restore that owns the machine then waits, bounded, for the loop and for
    a pass already in flight to be gone before it takes the working copy
    (:mod:`src.backup.collector_exit`), and records what it found as
    ``report["collector_exit"]``. WHAT IT IS NOT: a lock on the corpus. The housekeeping
    lane, AI sweeps, boot upkeep and every API write route are not
    stopped (the Wikipedia lane's drain waits at its next drain since row 819, holds a corpus lease while it
    writes, and the restore waits for leased batches before its copy: ``_wait_for_leases_before_copy``). A registered background job that commits to the corpus is not stopped either, but a
    committing restore REFUSES while one runs (R659, :func:`refuse_while_writer_jobs_run`), before it
    prepares anything and again at the working copy; before R659 none of them was looked at (tags backfill, language
    detection, the governments jobs, bulk source qualification, the mailbox import: the
    job registry has no exclusive-hold check; two registered jobs look at the window in
    their own workers: the re-index drain stops inside its article loop and the queue
    restarts it after the run, and the preflight check declines to start). A few
    workers that are not registry jobs do park at their next batch boundary and resume
    after the import (keyword fold, quarantine, FTS re-index, newsletter import,
    off-peak maintenance), so a batch already in flight can still commit. And the collection loop itself can be started again while the window
    is open (``BackgroundScheduler.start`` does not check the hold: the Collection
    switch, the Start button, the network toggle and the unattended start all call it).
    Anything they commit between the working copy and the swap is discarded by the swap
    (only ``settings.``/``agenda.``/``ui.`` keys and the search history are carried). The
    import dialog says so in the same terms. It is passed to the two whole-corpus
    snapshots below as ``allow_file_copy``, which lets them copy the corpus's bytes instead of
    re-encrypting it row by row through the SQLCipher codec. Purely a resource decision
    with no behavioural difference: the fast path itself refuses unless it can PROVE the
    copy is complete (see :func:`~src.database.connect._quiesced_file_copy`), so passing
    it wrongly costs correctness nothing. Default False keeps every existing caller
    byte-for-byte on the old path.

    ``working_copy`` / ``hold_after_merge`` (the import CHECKPOINT INTERVAL K,
    2026-09-07 — the 2026-08-08 queue entry's item (b)). Both default to the
    behaviour every existing caller already had, and neither does anything unless
    the caller supplies them:

      * ``working_copy`` says WHERE to build or find the disposable copy the merge
        writes into. Default (None) is ``staged.staging_dir/working.db``, created
        fresh from the live corpus exactly as before. When the caller passes a path
        that ALREADY EXISTS, that copy is reused as-is and no snapshot is taken —
        which is the whole saving: an 18-backup queue otherwise copies the entire
        (growing) corpus eighteen times, once per item.
      * ``hold_after_merge`` stops after the merge, this batch's own verification
        and its side files, WITHOUT verifying the whole file, snapshotting,
        swapping or re-indexing. The report comes back ``held=True``,
        ``committed=False``, and the working copy is left for the caller to carry
        into the next item. It is meaningful only with ``commit=True``: a preview
        returns above the held branch and its report carries no ``held`` key at
        all, which is what a caller reads, so the combination costs nothing and
        claims nothing.

    THE COST, and it is the caller's to accept: nothing is durable until a swap, so
    every item held is an item that a kill, a Stop or a failure discards along with
    the rest of its group. The gate is NOT weakened — every per-merge check still
    runs for every item, and the whole-file walk (:func:`verify_file`) covers every
    merge in the file it walks — but the WINDOW in which a crash costs work grows
    with K. :func:`~src.backup.import_queue.import_checkpoint_k` owns that choice
    and states the range."""
    from src.backup.sqlite_backup import live_db_path
    from src.backup.timing import StageTimings
    from src.database.session import init_db
    from src.scheduler.runner import owns_the_machine

    # The journal sink is separate from on_start on purpose: on_start drives the
    # user-visible phase counter (whose denominator is restore_stage_plan()), the
    # sink is the durable record. Sub-stages reach the second and not the first.
    def _journal_stage(kind: str, name: str, seconds: float | None) -> None:
        from src.backup import runlog

        if kind == "begin":
            runlog.milestone("stage_begin", name=name)
        else:
            runlog.milestone("stage_end", name=name, seconds=seconds)

    timings = StageTimings(on_start=stage_progress_cb, sink=_journal_stage)

    # OWNERSHIP-DERIVED DEFAULTS (field report 2026-07-30). Two callers -- the legacy
    # single-archive restore and the queue's own legacy items -- pass none of the throughput
    # knobs and never pause anything, so their re-index ran at ONE COMMIT PER ARTICLE
    # even when nothing else was touching the machine. Derived here rather than at each
    # call site so there is one answer to "does this restore own the machine", and so a
    # future caller cannot forget. An explicit argument always wins: a caller that says
    # what it wants is never second-guessed.
    _owned = exclusive or owns_the_machine()
    if _owned:
        if reindex_commit_batch is None:
            # Row 446: the owned width (500, the precompute window), bounded by the owned hold target's policy below.
            reindex_commit_batch = reindex_owned_commit_batch()
        if reindex_workers is None:
            from src.analytics.reindex_parallel import all_cores_worker_count

            reindex_workers = all_cores_worker_count()
        if merge_cache_mb is None:
            merge_cache_mb = import_cache_mb()
    exclusive = exclusive or _owned

    def _abort_point(before: str) -> None:
        """Honour a Stop at a PRE-SWAP boundary (ruling item 15). Never called
        after the swap -- see this function's docstring for why that is a design
        decision rather than an omission."""
        if should_stop is not None and should_stop():
            raise RestoreAborted(
                sentence.said(
                    "stopped before '{before}' — nothing was written to your corpus",
                    before=before,
                )
            )

    # Fold in stage-A (decrypt/reassemble) timing, already measured by whichever
    # producer (read_artifact / read_stream_backup / read_volume_backup) built
    # this StagedArtifact — run_restore itself never touches stage A (it only
    # ever receives an already-staged artifact), so this is the one place all
    # 7 lettered stages (A-G) converge into ONE report.
    for _name, _seconds in (staged.stage_a_timings or {}).items():
        timings.record(f"stage_a:{_name}", _seconds)
    with suppress(Exception):  # its steps ran one after another, before this recorder existed
        timings.started_earlier(sum(float(v) for v in (staged.stage_a_timings or {}).values()))

    if commit:
        # The half-migrated ask first: the writer check stops jobs and restarts them only on its own refusal (row 325). Then the writer
        # check, before preparing and merging (R659); the callers that stage a backup also ask before staging, and those are the asks
        # that wait inside an import run (row 1110). Here the backup is already staged (its members can be plaintext on disk), so this
        # one never waits: it refuses, as R659 did.
        refuse_half_migrated_store()
        refuse_while_writer_jobs_run(may_wait=False)
    _abort_point("prepare_staged")
    with timings.stage("prepare_staged"):
        # SPLIT, because the aggregate cannot be acted on. On the field's largest
        # import this ONE number was 5773 s -- 54% of the entire run, more than the
        # merge and verification combined -- and it covers two unrelated things: a
        # PRAGMA quick_check that reads every page of a multi-GB file, and an
        # alembic upgrade chain over a 700k-article corpus (report #15's artifact
        # was several revisions behind). Optimising either without knowing which is
        # the guessing that already cost a night on this import.
        original_rev = prepare_staged_corpus(
            staged, allow_unverified=allow_unverified, timings=timings,
            defer_quick_check=True,  # R827 R3(a): the page walk runs alongside the merge below
        )

    working = Path(working_copy) if working_copy is not None else staged.staging_dir / "working.db"
    # CARRIED, not created: a caller running a checkpoint group hands the SAME path
    # to every item, and from the second item on the file is already there with the
    # previous merges in it. Only a caller-supplied path can be carried -- the
    # default staging path is per-item and is unlinked exactly as before, so a
    # left-over from an earlier attempt in the same staging dir can never be
    # mistaken for a group's copy.
    carried = working_copy is not None and working.exists()
    # The working copy PRESERVES the live at-rest state: merging on an
    # encrypted corpus must never yield a plaintext live file at the swap. That is
    # also why a carried copy left behind by a killed run is not the at-rest hole a
    # plaintext staging tree would be: it is encrypted whenever the live corpus is,
    # and it is swept by the ordinary ``.restore-*`` janitor.
    from src.database.connect import snapshot_preserving

    # THE COLLECTOR MUST BE OFF THE CORPUS BEFORE IT IS COPIED. The exclusive window stops the collector with
    # a bounded join, so a pass deep in a write can still be committing (and a "Run now" pass that began
    # before the window was never touched). Everything it commits after the copy below is discarded by the
    # swap. Waiting here lands a pass that finishes inside the bound in the copy; one that does not is named
    # in the report and the restore goes on (the pause is a courtesy). Only a restore that will swap
    # (``commit``) and takes the copy itself (a CARRIED copy was taken by the group's first item) has a
    # copy to protect; a restore that does not own the machine claimed no pause to confirm.
    collector_exit: dict | None = None
    leases_before_copy: dict | None = None
    if commit and _owned and not carried:
        from src.backup import runlog
        from src.backup.collector_exit import wait_for_collector_exit

        # A SUB-stage, not a phase (a phase would break restore_stage_plan()'s denominator): it is timed, it is in
        # the timings table, and the journal gets its begin, so a run killed or hung inside the wait names it. The
        # dialog says the same while it waits (``collector_exit.wait_state``).
        with _sub_timer(timings)("snapshot_working_copy:wait_for_collector"):
            collector_exit = wait_for_collector_exit(should_stop=should_stop)
        runlog.milestone("collector_exit", **collector_exit)
        # ROW 819: THE SAME WAIT FOR A BATCH THAT HOLDS A CORPUS LEASE. The writers that stand aside for the window (the Wikipedia lane's
        # drain, the re-index, the quarantine scan) do so at their next batch: one already in flight commits to the live file, and a
        # commit that lands after the copy below is thrown away by the swap (the Wikipedia lane then holds a record in its own file that
        # the page is stored, so it would never store it again). Waiting here lands that batch in the copy, and costs no merged work:
        # a restore a Stop can end waits for the swap's whole patience, another for the collector's 600 s. A batch STILL held then is
        # refused here, before anything is merged, with the swap barrier's words: copying under it would lose its commit silently.
        with _sub_timer(timings)("snapshot_working_copy:wait_for_leases"):
            leases_before_copy = _wait_for_leases_before_copy(
                should_stop, _bounded_patience_s() if should_stop is not None else None
            )
        runlog.milestone("leases_before_copy", **leases_before_copy)
        _abort_point("snapshot_working_copy")
        if not leases_before_copy["confirmed"]:
            raise RestoreRefused(_barrier_refusal(leases_before_copy["held"] or ["unknown"], leases_before_copy["waited_s"]))

    _abort_point("snapshot_working_copy")
    if commit and not (should_stop is not None and _owned):
        # Row 1678: this restore cannot wait at its end for another program to close the library, so it says so before the work, not after
        # it. One that can (the import queue's) goes on, and its dialog says from the start what it will wait for.
        from src.database.shut_out import still_used_by_another_process

        if still_used_by_another_process(live_db_path()):
            raise RestoreRefused(OPEN_ELSEWHERE_REFUSAL)
    if commit:
        refuse_half_migrated_store()
        refuse_while_writer_jobs_run(may_wait=False)  # again at the copy: a job started while the backup was being prepared (R659)
    # The Q701-note trust answer, resolved ONCE per restore (the per-import override
    # if the operator made one for this import, else their first-launch answer) and
    # recorded in `meta` so the import report says which choice produced the result.
    # Resolved here rather than inside the merge step so a preview and its commit
    # cannot answer differently. It is resolved BEFORE the snapshot, never after it:
    # the settings read can migrate a legacy ``app_settings.json`` into the live
    # ``app_state`` row (a write on the live file), and a write made after the
    # snapshot is thrown away by the swap. Before it, the migration lands in the
    # live file and the snapshot carries it into the working copy. A write that lands
    # after the snapshot, or in a CARRIED working copy that takes none, is carried
    # forward by ``_carry_live_settings`` just before the swap.
    _trust_history = resolve_trust_fetch_history(trust_fetch_history)
    # R827 R5/R6(a): the run's safety net is taken HERE, verified whole, and the working copy is cloned from it, so
    # the commit below reuses it instead of copying the live corpus a second time. Only where the commit will need one
    # (a committing restore on a machine it owns, with no net yet this run) and where a later commit can find it (a
    # held item's commit comes in a later call, through the run's token).
    _net_here: tuple[Path, dict] | None = None
    with timings.stage("snapshot_working_copy"):
        if not carried:
            if working.exists():
                working.unlink()
            working.parent.mkdir(parents=True, exist_ok=True)
            if commit and exclusive and _run_scoped_snapshot() is None and (
                not hold_after_merge or _run_token()
            ):
                _net_here = _take_safety_net_with_the_copy(working, timings)
            if _net_here is not None:
                from src.database.connect import clone_file

                with _sub_timer(timings)("snapshot_working_copy:clone"):
                    clone_file(_net_here[0], working)
            else:
                snapshot_preserving(live_db_path(), working, allow_file_copy=exclusive)
            # R827 R7(a): from here every connection this process opens to the working copy records the tables it
            # writes (a carried copy keeps the set its group's first item started).
            from src.database.connect import unwatch_writes, watch_writes

            unwatch_writes(working)
            watch_writes(working)

    meta = {
        "artifact_kind": staged.kind,
        # Row 345 (R800): a signature that was present but did not match is recorded as such,
        # never folded into "unsigned". Earlier rows are not rewritten (R755).
        "origin_fingerprint": _stored_signer(staged),
        "app_version": (staged.manifest or {}).get("app_version"),
        "alembic_rev": original_rev,
        "manifest": staged.manifest,
        # Identity of the source BYTES, supplied by the caller that read the
        # container manifest. None when the caller could not tell -- recorded as
        # NULL, which never matches, so an unknown can only ever cost a redundant
        # import, never a skipped one.
        "source_digest": source_digest,
    }
    meta["trust_fetch_history"] = _trust_history  # resolved above, before the snapshot
    # Wrap the caller's own progress_cb so EACH of the 14 merge steps also gets
    # its own per-step timing (into "merge_step:<name>"), with NO change to
    # merge_corpus's internals — it already wraps every progress_cb call in its
    # own try/except ("progress reporting must never break a merge"), so this
    # wrapper inherits that same safety for free; it never raises itself.
    _step_clock: dict[str, float | None] = {"t": None}

    def _timed_progress_cb(done: int, total: int, name: str) -> None:
        now = time.monotonic()
        if _step_clock["t"] is not None:
            timings.record(f"merge_step:{name}", now - _step_clock["t"])
        _step_clock["t"] = now
        if progress_cb is not None:
            progress_cb(done, total, name)

    def _step_tick(index: int, total: int, name: str, elapsed_s: float) -> None:
        """Liveness from INSIDE a running merge step (see _step_watch).

        Elapsed seconds only. NOT a percentage and NOT an ETA: the tick comes
        from a VDBE operation counter, which bears no honest relation to rows
        remaining, and a fraction derived from it would be invented. What it
        proves is that the step is executing -- which is precisely the question
        sixteen hours of an unchanging "2/19" could not answer.
        """
        from src.backup import runlog

        runlog.milestone(
            "merge_step_tick", durable=False,
            step=index, steps=total, label=name, step_elapsed_s=elapsed_s,
        )
        if progress_cb is not None:
            progress_cb(index - 1, total, f"{name} ({elapsed_s:.0f}s)")

    #: Statements slower than this get their own durable journal line. Below it a
    #: merge step's setup statements would bury the one that matters; the per-step
    #: rollup still carries every statement's total regardless.
    _STMT_DURABLE_S = 30.0
    _stmt_totals: dict[str, dict[str, float]] = {}

    def _stmt_tick(step: int, step_name: str, label: str, seconds: float, begin: bool) -> None:
        """Per-STATEMENT timing inside a merge step (see _step_watch).

        Emitted as each statement ENDS, not batched to the end of the step: the
        field import this was built for was killed at hour 14 and never reached
        any exit path, so anything held until then would have been lost with it.
        """
        from src.backup import runlog

        try:
            if begin:
                # A STORE, not a write. This published a journal line per statement
                # in its first version, on the mistaken belief that `durable=False`
                # meant ring-buffered; it means only "skip the fsync", so every one
                # of them was appended and flushed to the untrimmed milestone
                # stream. A 24 h merge wrote 1.6 GB and the app could no longer
                # boot, because `promote_incomplete_runs` reads that directory
                # before the unlock screen. The beat carries it now: capped,
                # already sampled every 15 s, and free per statement.
                runlog.statement(label)
                return
            agg = _stmt_totals.setdefault(label, {"seconds": 0.0, "n": 0})
            agg["seconds"] = round(agg["seconds"] + seconds, 3)
            agg["n"] += 1
            if seconds >= _STMT_DURABLE_S:
                runlog.milestone(
                    "merge_statement", durable=True,
                    step=step, label=step_name, sql=label, seconds=seconds,
                )
        except Exception:  # noqa: BLE001 - reporting never breaks a merge
            pass

    _abort_point("merge")
    # Row 1084: phase 1's part-bound ids, read after the swap. Only for a restore that swaps its own working copy: a held
    # checkpoint or a carried working copy (an import queue's items) would leave earlier items' part-bound articles in
    # neither file, so there every article merges into the main file as before.
    _part_sink: dict | None = (
        {} if into_library_part and not hold_after_merge and working_copy is None else None
    )
    # R827 R3(a): the staged copy's quick_check runs beside the merge and is waited for at its end;
    # a failure raises here, before the verify stage and any swap.
    # R830: the safety net's read-back runs beside it too, and is waited for there; a mismatch refuses before the swap.
    with (
        timings.stage("merge"),
        _quick_check_alongside(staged.corpus_path, timings),
        _net_read_back_alongside(_net_here, timings),
    ):
        _step_clock["t"] = time.monotonic()
        counts, batch_id = merge_corpus(
            staged.corpus_path, working, meta,
            progress_cb=_timed_progress_cb, cache_mb=merge_cache_mb,
            should_stop=should_stop, step_cb=_step_tick, stmt_cb=_stmt_tick,
            trust_fetch_history=_trust_history,
            library_part=_part_sink,
            sample_checked_carry=sample_checked_carry,
        )
    # Per-statement rollup into the import report: the SUM per statement, so a
    # step whose cost is spread over several executions is still attributable.
    # Slow individual statements were already journalled durably as they ended,
    # so a killed run keeps its evidence and this is the complete picture for a
    # run that finished.
    for _sql, _agg in sorted(
        _stmt_totals.items(), key=lambda kv: kv[1]["seconds"], reverse=True
    )[:40]:
        with suppress(Exception):
            timings.record(f"merge_sql:{_sql}", float(_agg["seconds"]))
    _abort_point("verify")
    with timings.stage("verify"):
        if hold_after_merge:
            # The per-merge half only. The whole-FILE walk is not skipped, it is
            # DEFERRED to the checkpoint that swaps this copy in -- and it covers
            # every merge in the file by construction, so the gate is as strong
            # there as it would have been here. Said in the payload rather than
            # left to be inferred: an `ok` that means "this batch's own checks
            # passed" must not read as "this copy is cleared for the live corpus".
            verification = verify_merge(
                working, staged.corpus_path, batch_id, timings=timings
            )
            verification["ok"] = bool(verification["merge_ok"])
            verification["file_checks_deferred"] = (
                "quick_check and foreign_key_check run once, on the checkpoint that "
                "swaps this working copy in; they cover every merge it carries"
            )
        else:
            from src.database.connect import watched_writes

            verification = verify_copy(
                working, staged.corpus_path, batch_id, timings=timings,
                write_set=watched_writes(working), full=final_activation or not commit,
            )

    report: dict = {
        "artifact_kind": staged.kind,
        "signature_state": staged.signature_state,
        # what this batch records (row 345: "bad-signature" for a signature that did not match)
        "origin_fingerprint": _stored_signer(staged),
        # R800: whose key signed, compared with this installation's own key; never "origin".
        "signed_by": _signed_by(staged),
        "artifact_schema_rev": original_rev,
        # Honest encryption verdict (field test 2026-06-19 P0-2): True when the
        # uploaded artifact was AES-256-GCM (OOENC1) at rest and we had to decrypt
        # it. Lets the preview UI confirm a backup is genuinely encrypted.
        "encrypted": staged.encrypted,
        "plan": counts,
        "verification": verification,
        "committed": False,
    }
    seg_report = getattr(staged, "segment_report", None)
    if isinstance(seg_report, dict):
        # R873 / R887: what became of each corpus segment file of the backup; a segment not restored makes the restore
        # incomplete and is named with its article count, and the rows left out for a pending delete are counted.
        from src.backup.segment_restore import notes as _segment_notes

        report["corpus_segments"] = {**seg_report, "notes": _segment_notes(seg_report)}
        if seg_report.get("complete") is False:
            report["incomplete"] = True  # said by the server, so every reader of the report sees it (R778)
    if collector_exit is not None:
        # What the wait before the copy found. ``confirmed`` False means a collection pass was still running when
        # the corpus was copied: what it saved to the live corpus after that is not in the restored one.
        report["collector_exit"] = collector_exit
    if leases_before_copy is not None:
        # Row 819: the same for a batch that held a corpus lease (``_wait_for_leases_before_copy``).
        report["leases_before_copy"] = leases_before_copy

    if not verification["ok"]:
        report["refused"] = "post-merge verification failed; live database untouched"
        report["timings"] = timings.report()
        return report
    if not commit:
        report["timings"] = timings.report()
        return report

    # ---- held path (checkpoint interval K) -------------------------------- #
    # The merge landed in the working copy and passed its own checks; the caller is
    # carrying that copy into the next item, so everything from here to the swap is
    # the CHECKPOINT's work and is not done per item.
    #
    # Two things still are, and both are deliberate. The side files and custody
    # chains merge into ``data_dir()`` rather than into the corpus, and this item's
    # staging tree is deleted the moment it returns — deferring them would drop
    # them, so they run now (additive, idempotent and local-wins, so a group that is
    # later discarded leaves nothing a re-import does not simply redo). And the
    # per-batch report row is written into the working copy it describes, which is
    # exactly where the checkpoint will carry it.
    if hold_after_merge:
        _abort_point("side_files_and_custody")
        with timings.stage("side_files_and_custody"):
            _merge_side_files_and_custody(staged, report)
        _abort_point("report_json_write")
        with timings.stage("report_json_write"):
            report["timings"] = timings.report()
            _write_batch_report(working, batch_id, report)
        report["held"] = True
        report["batch_id"] = batch_id
        report["working_copy"] = str(working)
        report["held_note"] = (
            "merged into the import's working copy and verified, but NOT yet written "
            "to your corpus — it is committed by the checkpoint at the end of this "
            "group of backups"
        )
        report["timings"] = timings.report()
        return report

    # ---- commit path ------------------------------------------------------ #
    # Corpus-delta "before": the live corpus is still byte-identical at this point
    # (the merge above only touched the disposable working copy) -- so this is the
    # true pre-import state. Best-effort: a snapshot hiccup must never abort an
    # otherwise-good restore; absence just means the UI shows no delta view.
    _abort_point("corpus_delta_before")
    with timings.stage("corpus_delta_before"):
        try:
            from src.database.session import session_scope

            with session_scope() as _before_sess:
                report["corpus_delta"] = {"before": _corpus_snapshot(_before_sess)}
        except Exception as exc:  # noqa: BLE001 - a snapshot failure must never block a commit
            log_failure(_LOG, "pre-restore corpus snapshot failed", exc, level=logging.WARNING)

    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    snapshot = data_dir() / f"pre-restore-{ts}.db"
    for _ in range(3):  # never overwrite a snapshot of the same second (the pruner reads only this exact name shape)
        if not (snapshot.exists() or snapshot.is_symlink()):
            break
        time.sleep(1.0)
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        snapshot = data_dir() / f"pre-restore-{ts}.db"
    # W5 (2026-07-26 hardware diagnostics) + skeptic fix (2026-07-27): register
    # this snapshot as an ACTIVE staging path BEFORE writing it starts, not
    # after -- a data-loss-lens LIVE repro (real snapshot_preserving() against
    # a real multi-hundred-MB corpus) proved the destination file is
    # glob-visible-but-incomplete for the ENTIRE write duration, and the
    # ~110us gap between the old (post-write) registration and the write
    # returning was enough for a concurrent off-peak sweep
    # (prune_pre_restore_snapshots_by_age -- the ordinary REST commit path
    # does NOT pause the scheduler for it, unlike the separate volume-restore
    # job path) to see the file as unregistered-and-old-enough and unlink()
    # it mid-write or the instant the write finished. The WHOLE commit tail
    # below is now wrapped in try/finally so the guard releases on EVERY exit
    # path -- a race-lens LIVE repro proved several of these stages
    # (side_files_and_custody / report_json_write / swap) have no try/except
    # of their own by design, and an uncaught exception there used to leak the
    # registration for the rest of the process's life (the guard was
    # previously closed only inside prune_snapshots' own finally, unreachable
    # from an earlier raise).
    from contextlib import ExitStack

    from src.backup.stream_backup import active_staging

    _reuse = _net_here[0] if _net_here is not None else _run_scoped_snapshot()
    # From here the net is the commit's safety net, released by the guard below: the run's cleanup never touches it.
    _NET_PENDING.net = None
    _snapshot_guard = ExitStack()
    # Registered whether it is being WRITTEN now or REUSED from an earlier item of this
    # run: the age-based sweep never touches a registered path, so the run's one safety
    # net is protected for every item's commit tail exactly as the writer's own is.
    # (The sweep's two callers -- boot and the scheduler's idle pass -- cannot fire
    # mid-run anyway, the latter because collection is paused for the window; this makes
    # the protection explicit rather than a consequence of that.)
    _snapshot_guard.enter_context(active_staging(_reuse if _reuse is not None else snapshot))
    try:
        _abort_point("pre_restore_snapshot")
        with timings.stage("pre_restore_snapshot"):
            if _reuse is None:
                snapshot_preserving(live_db_path(), snapshot, allow_file_copy=exclusive)
                _own_net().note_made(snapshot)  # R833: this run's own copy, until its swap
                from src.database import at_rest_state

                # R823: named in the record only when the live corpus is proven keyed and the copy carries its very salt; else
                # an erase rewrites it whole (a corpus-sized write), never head-only on a guess
                at_rest_state.record_copy(snapshot, live_db_path(), "corpus")
                _remember_run_snapshot(snapshot)
                report["pre_restore_snapshot"] = str(snapshot)
            elif _net_here is not None:
                report["pre_restore_snapshot"] = str(_reuse)
                report["pre_restore_snapshot_verified"] = {
                    "bytes": _net_here[1]["bytes"],
                    "sha256": _net_here[1]["sha256"],
                    "note": (
                        "taken before the merge, from the corpus as it was, and checked whole against it "
                        "(size and sha256); the merge worked on a copy of it, never on it"
                    ),
                }
            else:
                report["pre_restore_snapshot"] = str(_reuse)
                report["pre_restore_snapshot_reused"] = (
                    "one safety net for the whole import run — this is the corpus as it "
                    "was BEFORE the run started, which is the state an operator would "
                    "actually want to return to"
                )

        _abort_point("side_files_and_custody")
        with timings.stage("side_files_and_custody"):
            _merge_side_files_and_custody(staged, report)

        # Persist the final report inside the copy BEFORE it becomes the live DB.
        # (The timings captured up to this instant are what gets written; every
        # LATER stage below is necessarily missing from THIS particular copy —
        # honest by construction, since the swap/reindex/post-steps haven't
        # happened yet at the moment this row is written.)
        _abort_point("report_json_write")
        with timings.stage("report_json_write"):
            report["timings"] = timings.report()
            _write_batch_report(working, batch_id, report)

        # WHICH BATCHES THIS SWAP MAKES LIVE: this item's, and at the checkpoint of a held
        # group every held item's too. Read now, while the live corpus is still the old one;
        # the post-swap stages below scope to it and widen when it is None (_swap_group).
        swap_batches = _swap_group(working, batch_id)
        report["swap_group"] = {
            "batch_ids": swap_batches if swap_batches is not None else [batch_id],
            "derived": swap_batches is not None,
        }

        # The atomic swap itself: kept as close to bare as possible (the highest
        # crash-sensitivity moment in the whole engine) -- the timer adds only two
        # cheap time.monotonic() calls around the UNCHANGED block, never a new
        # exception path (a raise here still propagates exactly as before).
        # THE LAST ABORT POINT. Past os.replace there is no undo, so no
        # further poll exists -- by design, not by omission.
        _abort_point("swap")
        with timings.stage("swap"):
            # THE SWAP BARRIER (2026-08-11). os.replace has never been covered by the
            # single-writer gate -- pause_for_exclusive_operation's own docstring says
            # so -- and the gate cannot cover it: a re-index batch holds a connection
            # through its whole read-and-extract phase while holding no gate at all, so
            # a swap landing there sends its later flush to the old, now-unlinked inode.
            # Lost silently, and worse than lost: a durable cursor has already moved past
            # those articles, so nothing goes back for them.
            #
            # The exclusive window stops any new batch from STARTING; this waits out the
            # one that had already begun. On timeout the restore ABORTS -- here, at the
            # last point where aborting is free and the live corpus is byte-identical --
            # naming who was holding it. Waiting forever would trade a data-loss window
            # for a hang; swapping anyway would BE the data loss.
            #
            # The wait honours a Stop and then RE-CHECKS the abort point, in that order:
            # this wait sits past `_abort_point("swap")` above, so without both halves a
            # Stop pressed during it would be ignored for the full timeout and the swap
            # would commit anyway -- ruling item 15 says a pre-swap Stop aborts NOW. The
            # re-check must come BEFORE the still_held refusal, or a user who stopped is
            # told "another job is writing", which is the wrong cause.
            from src.database.corpus_lease import active_leases

            # ROW 819. The long patience is only for a restore that OWNS the machine (its window keeps collection and the parked writers
            # off the corpus) and that a Stop can end: the single-file restore route passes no Stop and opens no window, and keeps the
            # old 180 s barrier and 60 s checkpoint. ONE deadline for the barrier and the checkpoint below: what one spent, the other does
            # not get again. And a LOOP: a long checkpoint wait leaves a gap in which a leased batch can begin (the window stops new
            # batches of parked writers only at their next look); once the log is folded, the leases are looked at again, and a batch
            # found there is waited out and the log folded once more, within the same deadline, so none is swapped under.
            # ROW 833: for such a restore the wait for a NAMED holder (a lease of this process or of a live server, another thread
            # holding the gate) has no deadline unless the operator set ``OO_SWAP_PATIENCE_S``: it ends when the holder lets go or at a
            # Stop. ``swap_ends`` is the bound of everything else (``_bounded_patience_s``); a lease this thread holds itself keeps the
            # old 180 s (``_lease_wait_ends``), as a gate it holds keeps the old 60 s (``_checkpoint_before_swap``).
            long_swap = should_stop is not None and _owned
            swap_began = _swap_clock()  # a refusal names the time actually waited since here, never the time left
            named_ends, swap_ends = _swap_bounds(long_swap, swap_began)
            # Row 823: the dialog says the swap waits for another job, while it does (``swap_wait``: a heartbeat, so a wait
            # that ends by any path stops being said within seconds). The barrier asks this only while a lease is held. Row 833: with
            # what it waits for, and a line in the run journal every ten minutes (``_SwapWaitJournal``).
            from src.backup import swap_wait
            from src.database.shut_out import (
                LibraryOpenElsewhere,
                still_used_by_another_process,
                used_by_another_process,
            )

            swap_began_wall = time.time()
            waited_on: list[str | None] = [None]  # the lease names or the gate holder last seen
            # Row 833: when a named holder was last waited for with no deadline. What names no holder (a pinned log, a busy pool, a
            # slow fold, a settings save) gets the ordinary bounded patience counted from THEN, never what was left before that wait.
            last_named: list[float | None] = [None]
            journal = _SwapWaitJournal(swap_began)

            def _named_seen() -> None:
                last_named[0] = _swap_clock()

            def _say_waiting() -> None:
                gate_holder = _gate_held_by_another()
                if gate_holder is not None:
                    waited_on[0] = gate_holder
                    _named_seen()
                swap_wait.beat(swap_began_wall, waited_on[0])
                journal.tick(waited_on[0])

            def _stop_or_say_waiting() -> bool:
                swap_wait.beat(swap_began_wall, waited_on[0])
                journal.tick(waited_on[0])
                return should_stop is not None and bool(should_stop())

            def _say_leases(names: str) -> None:
                waited_on[0] = names

            target = live_db_path()

            def _another_program_waited_out() -> bool:
                """Row 1678: another process has the library open. A restore that waits for named holders waits for it too, until it is
                closed or a Stop, and answers True (go round again); any other refuses. False: no process is seen there."""
                seen = False
                while True:  # the guard-clause form (src/utils/interrupts.py)
                    if not used_by_another_process(target):
                        break
                    if not long_swap and _swap_clock() < named_ends and not still_used_by_another_process(target):
                        return True  # it only looked
                    if not long_swap or _swap_clock() >= named_ends:
                        raise RestoreRefused(OPEN_ELSEWHERE_REFUSAL)
                    seen = True
                    waited_on[0] = swap_wait.OTHER_PROGRAM
                    _named_seen()
                    if _stop_or_say_waiting():
                        _abort_point("swap")
                    _swap_sleep(0.25)
                if waited_on[0] == swap_wait.OTHER_PROGRAM:
                    waited_on[0] = None  # it is gone: a later wait is not said to be for it
                return seen

            activated = False

            def _activate() -> None:
                """The swap's ``check``: it runs with every other program shut out and nothing changed yet, so a swap refused for one leaves
                the safety copy as it was (row 1678)."""
                nonlocal activated
                if activated:  # written once, however often the swap goes round again
                    return
                # R833 (row 426): from here the safety copy is the state to return to, never removed as "refused before any
                # change"; written down before the live corpus changes (a record that could not be written reads the same).
                if _own_net().note_activation(_run_scoped_snapshot() or _reuse or snapshot) is False:
                    # Rows 1046/1048 (security reads): a copy whose record still says "made" may later be offered for deletion
                    # as one its restore never used, so the corpus is not replaced unless "activated" is on the disk first.
                    raise RestoreRefused(_ACTIVATION_UNRECORDED)
                # R827 R7(a): an activation checked only on the tables it wrote is written down, durably, BEFORE the
                # live corpus changes; a whole-file check passing on the corpus is what clears it.
                if _scoped:
                    _note_unverified_activation(_run_scoped_snapshot() or _reuse or snapshot)
                else:
                    # A whole-file-checked activation also gives the record a new token before the swap, so an owed check
                    # still reading the file this replaces never writes, latches or clears against the new one.
                    _supersede_unverified_activation()
                activated = True

            # Seconds spent on swaps refused for a program no look could see, and on the pauses after them. A wait for this app's own work is
            # left out: it neither uses this patience up nor starts it again (it can come back for ever). A program that was seen ends the count.
            unseen_s = 0.0
            _scoped = verification.get("file_check") == "scoped"
            first_round = True
            while True:
                if not first_round and named_ends == math.inf:
                    # Row 833: a round after a wait without a deadline gets the ordinary budgets again from now, never a bound
                    # computed before that wait (which would refuse at once what names no holder)
                    swap_ends = max(swap_ends, _swap_clock() + _SWAP_QUIESCE_S + _SWAP_CHECKPOINT_S)
                # In slices, so the bound follows WHAT is held (row 833: a named lease, one of this thread, one nobody can judge).
                still_held = _wait_for_leases_at_swap(
                    swap_began, named_ends, swap_ends, short=first_round and not long_swap,
                    stop_or_say=_stop_or_say_waiting, abort_point=lambda: _abort_point("swap"), say=_say_leases,
                    renew_s=_bounded_patience_s() if named_ends == math.inf else None, on_named=_named_seen,
                )
                if still_held:
                    raise RestoreRefused(_barrier_refusal(still_held, _swap_clock() - swap_began))
                if named_ends == math.inf and last_named[0] is not None:
                    swap_ends = max(swap_ends, last_named[0] + _bounded_patience_s())
                if _another_program_waited_out():  # it may also be what keeps the log from being folded below
                    first_round = False
                    unseen_s = 0.0  # it was seen and is gone: the patience for one no look can see starts again
                    continue
                # Empty the live WAL BEFORE letting go of the engine. Two reasons, and
                # the second is the data-safety one:
                #   * a checkpointed WAL is usually removed by SQLite's own clean close,
                #     so there is frequently nothing left to unlink at all;
                #   * committed transactions live in the WAL until a checkpoint moves
                #     them into the database file. Unlinking a NON-empty WAL and then
                #     failing to finish the replace would lose exactly those. Checkpoint
                #     first and the abort below is free at every point: the database file
                #     is complete on its own and nothing has been written to it.
                # RestoreRefused, deliberately, to match the quiesce barrier just above:
                # both refuse for the same reason (another writer is active) and an
                # operator who meets one should not be told a different story from the
                # other. Both said "cancelled" until the slice that changes them BOTH
                # (2026-09-07) gave the refusal its own class -- the operator cancelled
                # nothing, and the honest reason is the actionable half of the message.
                # Row 819: it waits, and tries again, while another job holds the gate, for what is left of the deadline (the first
                # round never less than the old 60 s budget); a Stop during that wait reads as a stop (the abort point), never as a
                # busy writer. Row 833: while another thread holds the gate, until that thread lets go or a Stop (``until_stop``).
                why: list[str] = []
                ckpt_wait_s = max(_SWAP_CHECKPOINT_S if first_round or named_ends == math.inf else 1.0, swap_ends - _swap_clock())
                until_stop = named_ends == math.inf
                fresh_s = _bounded_patience_s() if until_stop else None
                if not _checkpoint_before_swap(ckpt_wait_s, why=why, until_stop=until_stop, fresh_s=fresh_s, should_stop=should_stop, on_busy=_say_waiting):
                    _abort_point("swap")
                    if _another_program_waited_out():
                        first_round = False
                        unseen_s = 0.0
                        continue
                    raise RestoreRefused(_swap_refusal(why[0] if why else _CKPT_BLOCKED, _swap_clock() - swap_began))
                if active_leases():
                    first_round = False  # a batch began in the gap: wait it out and fold its log too
                    if named_ends == math.inf and last_named[0] is not None:
                        swap_ends = max(swap_ends, last_named[0] + _bounded_patience_s())
                    continue
                # folded, and no batch began while the checkpoint waited
                swap_stop_point = (lambda: _abort_point("swap")) if named_ends == math.inf else None
                # A Stop pressed during the last try is honoured here, while the live corpus is still untouched (row 819).
                _abort_point("swap")
                # The carry and the replace under one hold of settings writes, so a settings save in between waits for the new file.
                # Row 833: a long swap waits there too while another thread holds the gate a settings save is queued behind.
                swap_wait.clear()
                try_began = _swap_clock()
                try:
                    _carry_and_swap(working, target, report, stop_point=swap_stop_point, on_busy=_say_waiting,
                                    comes_back=long_swap, check=_activate)
                except LibraryOpenElsewhere:
                    pass
                else:
                    break
                # Row 1678: another program had the file, so it kept its name and its content. Waited for while it is seen there; one no
                # look can see (Windows does not always say who) gets the patience of what names no holder, then the refusal.
                first_round = False
                if _another_program_waited_out():
                    unseen_s = 0.0
                    continue
                unseen_s += _swap_clock() - max(try_began, last_named[0] or try_began)  # it may have waited for our own writer first
                if not long_swap or _swap_clock() >= named_ends or unseen_s >= _bounded_patience_s():
                    raise RestoreRefused(OPEN_ELSEWHERE_REFUSAL)
                swap_wait.beat(swap_began_wall, swap_wait.OTHER_PROGRAM)
                _swap_sleep(2.0)  # saves and new connections get their turn between two tries
                unseen_s += 2.0
            journal.done()
            init_db()
            if not _scoped:
                _clear_unverified_activation()  # the corpus now in place passed the whole-file walk

        report["committed"] = True
        report["batch_id"] = batch_id

        # Row 1084 (R1051, R1053): the articles phase 1 left out of the main file, written into new library parts now that
        # the live main file holds every shared row they name. A failure abandons the part being loaded whole and is
        # stated; the import stays committed (it is additive: importing the backup again adds what is missing).
        # Timed as a record, not a stage: it runs only with the opt-in on, and the stage plan lists what every commit walks.
        if _part_sink is not None:
            from src.backup.part_import import load_library_parts

            _part_began = time.monotonic()
            _part_plan = counts.get("_library_part") if isinstance(counts, dict) else None
            try:
                _part_load = load_library_parts(staged.corpus_path, _part_sink, batch_id=int(batch_id))
            except Exception as exc:  # noqa: BLE001 - never undo a committed, additive restore; the owed record stays
                log_failure(_LOG, "the import into new library parts did not run", exc, level=logging.WARNING)
                _part_load = {"loaded": 0, "not_imported": len(_part_sink.get("ids") or []), "error": type(exc).__name__,
                              "not_imported_reason": "the import into a new library part did not run; import the backup again"}
            report["library_part"] = {"plan": _part_plan, "load": _part_load}
            with suppress(Exception):
                timings.record("library_parts", time.monotonic() - _part_began)

        # Corpus-delta "after": same cheap aggregates, now against the just-swapped-in
        # merged corpus. Only set alongside "before" (both best-effort; a partial pair
        # is dropped rather than shown as a false delta).
        with timings.stage("corpus_delta_after"):
            if "corpus_delta" in report:
                try:
                    from src.database.session import session_scope as _session_scope_after

                    with _session_scope_after() as _after_sess:
                        report["corpus_delta"]["after"] = _corpus_snapshot(_after_sess)
                except Exception as exc:  # noqa: BLE001 - never undo a committed, additive restore
                    log_failure(_LOG, "post-restore corpus snapshot failed", exc, level=logging.WARNING)
                    report.pop("corpus_delta", None)

        # DB-7 (corpus-epoch → restore-merge): a committed merge is a bulk mutation of the live
        # corpus, and the restore is "the one residual mutator" not yet wired to the corpus
        # epoch. Bump it once, unconditionally, so the disposable derived rollups (the
        # keyword_daily / source_coverage serves) FULL-rebuild after the restore instead of
        # trusting an incremental id-watermark merge across it. The post-swap re-index below
        # ALSO bumps when it runs, but this explicit bump covers reindex_imported=False (the
        # merge-engine + torture path), an empty import set, and a re-index that hiccups after
        # the additive merge already committed. Over-bumping is harmless (it only forces a
        # correct rebuild); best-effort so a coordination write never undoes a committed restore.
        with timings.stage("corpus_epoch_bump"):
            try:
                from src.analytics.corpus_epoch import bump_corpus_epoch
                from src.database.session import session_scope

                with session_scope() as _epoch_sess:
                    report["corpus_epoch"] = bump_corpus_epoch(_epoch_sess, reason="restore_merge")
                    # S6: the additive merge inserted articles onto existing sources (mapped by
                    # domain) WITHOUT touching Source.article_count, so it is now stale-low and, being
                    # non-NULL, the read fallback would never fire -> a wrong count shown as exact
                    # (skeptic finding). Reconcile it authoritatively.
                    #
                    # THE COMMENT HERE USED TO END "(cheap; sources are few)". THERE ARE 86,470 AND
                    # IT TOOK 32 MINUTES (finding F6) -- the same aged claim the function's own
                    # docstring carried, in a second place, which is why the number now appears
                    # beside it rather than an adjective.
                    #
                    # SCOPED per ruling R25: only the sources this batch touched can have drifted
                    # from it. `_touched_source_ids` returns None when it cannot derive the set, and
                    # None is exactly `reconcile_source_counters`' UNSCOPED whole-corpus repair --
                    # so an underivable scope degrades to slow-and-correct rather than to a silent
                    # no-op that would leave the counters stale-low and reported as exact.
                    #
                    # EVERY BATCH THE SWAP BROUGHT IN, not this item's alone: at a checkpoint
                    # the held items' sources moved too (2026-09-27, K = 2: a counter read 2
                    # over 5 articles, as exact). An underivable group is None, which
                    # `_touched_source_ids` hands back as None -- the whole-corpus repair.
                    from src.analytics.store import reconcile_source_counters

                    report["source_counters"] = reconcile_source_counters(
                        _epoch_sess,
                        source_ids=_touched_source_ids(_epoch_sess, swap_batches),
                    )
            except Exception as exc:  # noqa: BLE001 - a coordination bump must never undo a committed restore
                log_failure(_LOG, "corpus-epoch bump after restore-merge failed", exc, level=logging.WARNING)

        # DB-reliability D1 follow-up (Wave 5 L): refresh the durable ``event_imports`` mirror
        # from the merged side-file now that the live DB IS the restored corpus. merge_side_files
        # unioned the JSON with mirror=False PRE-swap (the OLD live DB had to stay untouched), so
        # the durable table would otherwise stay stale until the next calendar write. Best-effort
        # + guarded (see _refresh_event_mirror): a full replace from the authoritative JSON, never
        # a double-count, never undoes a committed restore.
        with timings.stage("event_mirror_refresh"):
            # Forced when an EARLIER item of the swap's group merged the calendar: this
            # item's own side_files cannot say so, and the mirror would stay stale.
            ev_mirror = _refresh_event_mirror(
                report.get("side_files") or {},
                force=_group_merged_calendar(swap_batches, batch_id),
            )
            if ev_mirror is not None:
                report["event_mirror"] = ev_mirror
        # P0-4 (maintainer ruling 2026-06-19): recompute the CORE-ENGINE derived metadata
        # for the newly-imported articles so an OLD backup aligns with the CURRENT engine
        # (keywords, date/place/entity extraction, sentiment); AI artifacts are left
        # verbatim. Best-effort: the restore is already committed AND additive, so a
        # re-index hiccup must never undo it.
        if reindex_imported:
            with timings.stage("reindex"):
                try:
                    # A SIBLING report key, deliberately not a StageTimings entry:
                    # StageTimings is float-seconds-only and the frontend formats every
                    # one of its values as a duration, so a rate parked there would
                    # render as "1200.0 s" AND displace the real slowest stage in the
                    # "how long did this take?" table.
                    _rx_stats: dict = {}
                    report["reindex_rates"] = _rx_stats
                    report["reindexed"] = reindex_imported_articles(
                        batch_id,
                        commit_batch=reindex_commit_batch,
                        workers=reindex_workers,
                        progress_cb=reindex_progress_cb,
                        stats=_rx_stats,
                        # POST-SWAP stop (ruling item 15): the corpus is already
                        # committed and additive, so this is not an abort -- it
                        # leaves the batch marked 'merged' with its durable cursor
                        # intact, and the backlog resumes later exactly here.
                        should_stop=should_stop,
                        # The writer that arrives (write-gate holds): the width is the ceiling on a batch, the policy ends one early.
                        should_flush=_restore_reindex_policy(_rx_stats),
                    )
                    _rx_stats["commit_batch"] = reindex_commit_batch
                    # R3: the EFFECTIVE knobs, not the requested ones. The field
                    # report that produced this fix was "~2 articles/sec", noticed by
                    # watching a progress bar -- there was no way to see that the
                    # commit batch had silently reverted to 1 and the cache to its
                    # compiled-in default. Now the report says so.
                    _rx_stats["owned_the_machine"] = _owned
                    _rx_stats["workers"] = reindex_workers
                    _rx_stats["merge_cache_mb"] = merge_cache_mb
                except Exception as exc:  # noqa: BLE001 - never undo a committed, additive restore
                    log_failure(_LOG, "post-restore re-index of imported articles failed", exc, level=logging.WARNING)
                    # The whole batch failed before touching a single article, so NONE of the
                    # imported articles got re-indexed -- "failed" must be the true imported
                    # count (from the already-known plan), not 0. Reporting 0 here would read
                    # as "nothing needed re-indexing", which is the fabricated-signal the rest
                    # of this feature is built to avoid (see reindex_imported_articles above).
                    _imported = int((counts.get("articles") or {}).get("new") or 0)
                    report["reindexed"] = {"reindexed": 0, "failed": _imported, "skipped": "see server log"}

        # Keyword counters after a merge (bug found + reproduced 2026-07-29,
        # tests/test_restore_counter_drift.py). TWO independent halves left them wrong:
        #   (1) _merge_keywords' INSERT column list omits mention_count/article_count, so a
        #       merged keyword lands at the column default 0, and an ALREADY-PRESENT keyword
        #       is matched by WHERE NOT EXISTS and never updated -- while
        #       _merge_keyword_mentions copies the real mention rows straight in.
        #   (2) the re-index above then reads ``old_contrib`` from the LIVE mention rows --
        #       which after a merge ARE the imported rows -- so its ``new - old`` delta nets
        #       to ~0 and CEMENTS the drift instead of repairing it.
        # maybe_reconcile_counters would eventually fix this, but only from the scheduler's
        # idle pass, i.e. only if the app goes ONLINE with the collector idle -- so an
        # airplane-first user who imports and browses offline would sit on drifted counters
        # indefinitely, undisclosed. Repair it HERE, authoritatively.
        #
        # UNCONDITIONAL (outside the reindex_imported branch above): the drift comes from the
        # MERGE, so it exists whether or not the re-index ran, and it must also be repaired on
        # the re-index's own failure path. Idempotent, so running it after a successful
        # re-index is free. Best-effort + timed, exactly like the reconcile of
        # Source.article_count a few stages above -- which exists for this same class of
        # stale-but-non-NULL counter ("a wrong count shown as exact").
        #
        # SINCE THE 2026-07-29 OPTION-(a) RULING this is INSURANCE, not the load-bearing
        # repair: half (1) above cannot arise any more, because the merge no longer copies
        # the mention rows at all and the re-index is what creates them (with correct
        # counter deltas). It is deliberately KEPT because it still repairs drift already
        # sitting in corpora imported BEFORE that ruling -- real, on this maintainer's own
        # store -- and because a reconcile that runs only sometimes is the kind of
        # conditional an operator cannot reason about.
        #
        # IMPORT-SPEED FIX (field report 2026-07-30): it used to call the UNBOUNDED
        # `backfill_keyword_counters`, a whole-corpus GROUP BY over keyword_mentions plus
        # a rewrite of EVERY keyword row -- paid in full on EVERY item of an import queue,
        # over a corpus that grows with each one. It now runs the BOUNDED, RESUMABLE
        # sweep the scheduler's idle maintenance already uses: same authoritative repair,
        # same zero-then-set arithmetic, but walked in id-ordered slices under a soft
        # deadline with a DURABLE cursor (`counter_reconcile_cursor`) that survives across
        # items -- so a queue amortises ONE sweep across its items instead of redoing a
        # whole-corpus one per item. Nothing is hidden by the change: only the keywords a
        # pass actually verified get stamped, so `counter_envelope` keeps disclosing the
        # counters as `estimated` until a whole sweep lands -- a half-reconciled corpus can
        # never masquerade as exact. Still a NAMED, TIMED stage, so the real number shows up
        # in report["timings"] on the operator's hardware rather than being guessed at.
        #
        # SCOPED TO THE IMPORT FIRST (row 424, 2026-11-25). The sweep above cost every item of a queue its whole budget
        # (18.3 s of a 72 s import on lane O's bench; 30 s, 14 %, of lane S's 212 s restore) to re-verify keywords this
        # import never touched. The merge moves the counters only through the articles it brings in, so the stage now
        # reconciles exactly the keywords those articles mention (every batch the swap brought in, as the quarantine scan
        # below reads them), with the sweep's own arithmetic and stamp. The insurance sweep still runs, from the same
        # durable cursor and inside what is left of the same budget, unless the counters are exact afterwards AND a whole
        # sweep landed within the freshness window (the envelope cannot see a keyword stored at 0 over real mentions,
        # which only a whole sweep reaches): the first import after the window pays it, an import into a corpus swept
        # recently does not, and the envelope discloses `estimated` until a sweep lands either way. The stage sweeps as it always did when the group
        # cannot be derived (the scope would miss the earlier held items' articles) and for an import over a quarter of
        # the corpus, where the sweep is the faster of the two.
        #
        # ROW 422 P6: when the deferred drain follows this import, its closing sweep reconciles EVERY counter in full
        # (``finish_deferral``: restart, no budget) and closes the R22 marker. The scoped pass and its insurance sweep are then paid twice
        # for one answer, so it is left to the drain -- but only after the marker is durably open, so nothing reads
        # ``exact`` meanwhile, a crash included (the next drain, at boot or after the next import, finishes it).
        with timings.stage("keyword_counter_reconcile"):
            try:
                from sqlalchemy import bindparam as _bindparam
                from sqlalchemy import text as _text

                from src.analytics.store import reconcile_counters_after_import
                from src.database.session import session_scope

                left_since = _leave_counters_to_drain() if counters_left_to_drain else None
                if left_since is not None:
                    report["keyword_counters"] = {
                        "reconciled": False,
                        "left_to_drain": True,
                        "estimated_since": left_since,
                    }
                else:
                    with session_scope() as _cnt_sess:
                        _rc_ids = (
                            [
                                int(r[0])
                                for r in _cnt_sess.execute(
                                    _text(
                                        "SELECT row_id FROM merged_rows "
                                        "WHERE batch_id IN :bs AND table_name = 'articles'"
                                    ).bindparams(_bindparam("bs", expanding=True)),
                                    {"bs": swap_batches},
                                ).fetchall()
                            ]
                            if swap_batches is not None
                            else None
                        )
                        report["keyword_counters"] = reconcile_counters_after_import(_cnt_sess, _rc_ids)
            except Exception as exc:  # noqa: BLE001 - never undo a committed, additive restore
                log_failure(_LOG, "keyword-counter reconcile after restore-merge failed", exc, level=logging.WARNING)
                report["keyword_counters"] = {"reconciled": False, "error": "see server log"}

        # S3.3 (2026-07-23 field-feedback workflow, import-time screening): scan the
        # NEWLY-MERGED articles (the exact batch_id's rows in merged_rows -- the same set
        # reindex_imported_articles above uses) for already-known non-article junk (the
        # #659 URL-shape rules + the NAV-SOUP prose gate), stamping any detected candidate
        # via the REVERSIBLE S3.2 quarantine flag -- never a delete. Best-effort: a
        # quarantine-scan hiccup must never undo a committed, additive restore.
        #
        # EVERY BATCH THE SWAP BROUGHT IN (_swap_group): at a checkpoint the held items'
        # articles are new to the live corpus too, and this scan is the only one they get
        # (2026-09-27, K = 2: 1 of the group's 4 new articles screened). When the group
        # cannot be derived it screens THIS item's batch and says what it could not reach --
        # never a whole-corpus scan in the import's window, and never a silent narrowing.
        with timings.stage("quarantine_scan"):
            try:
                from sqlalchemy import bindparam as _bindparam
                from sqlalchemy import text as _text

                from src.analytics.quarantine_job import default_quarantine_candidates_batch
                from src.database.session import session_scope as _quarantine_session_scope

                q_batches = swap_batches if swap_batches is not None else [batch_id]
                if swap_batches is None:
                    report["quarantine_scope"] = (
                        "this item's batch only: the batches this swap brought in could not "
                        "be derived, so articles merged by earlier held items of this group "
                        "were not screened here"
                    )
                with _quarantine_session_scope() as _q_sess:
                    new_article_ids = [
                        int(r[0])
                        for r in _q_sess.execute(
                            _text(
                                "SELECT row_id FROM merged_rows "
                                "WHERE batch_id IN :bs AND table_name = 'articles'"
                            ).bindparams(_bindparam("bs", expanding=True)),
                            {"bs": q_batches},
                        ).fetchall()
                    ]
                    queued = _queued_for_screening(_q_sess, q_batches) if new_article_ids else None
                    if queued is not None:
                        # R830 (row 408 PR 3): the merge queued them before the swap; a background worker judges them once the
                        # run lets go of the machine, so this window no longer waits for it. The report says how many wait.
                        from src.analytics.quarantine_scope import not_counted_tally
                        from src.analytics.screening_drain import kick_if_allowed

                        # An article this swap brought in that is neither queued nor stamped (a working copy that had no queue
                        # when it merged, say) would otherwise never be judged: it is screened here, as before.
                        unqueued = _not_stamped(kept(new_article_ids, lambda i: i not in queued), _q_sess)
                        if unqueued:
                            report["quarantine_summary"] = default_quarantine_candidates_batch(
                                _q_sess, article_ids=unqueued, write=True
                            )
                            report["quarantine_summary"]["batches"] = q_batches
                        # Each figure names its scope (Plan, 2026-11-25): this run's queue beside the corpus-wide count.
                        _corpus_tally = not_counted_tally(_q_sess)
                        report["screening"] = {"queued_from_this_import": len(queued), "batches": q_batches}
                        if "not_screened" in _corpus_tally:  # unread is absent, never 0
                            report["screening"]["not_screened_in_your_corpus"] = _corpus_tally["not_screened"]
                        kick_if_allowed()
                    elif new_article_ids:
                        report["quarantine_summary"] = default_quarantine_candidates_batch(
                            _q_sess, article_ids=new_article_ids, write=True
                        )
                        report["quarantine_summary"]["batches"] = q_batches
            except Exception as exc:  # noqa: BLE001 - never undo a committed, additive restore
                log_failure(_LOG, "post-restore quarantine scan failed", exc, level=logging.WARNING)

        # S3.5 (field-feedback A1): the "work induced" queue -- corpus-wide totals (not
        # scoped to just this import; no cheap before/after delta exists for these
        # counters yet, stated explicitly in the persisted report's own rendering).
        # Best-effort; never blocks a committed restore.
        with timings.stage("work_induced_tally"):
            # R832 / R830 Q3 (row 421): the import report says how many articles of the corpus the re-index has not
            # finished, read fresh after the swap (a cached count predates this import). Unread is said, never 0.
            try:
                from src.analytics.quarantine_scope import not_analysed_count
                from src.database.session import session_scope as _na_session_scope

                with _na_session_scope() as _na_sess:
                    report["analysis"] = {"not_analysed_in_your_corpus": not_analysed_count(_na_sess, fresh=True)}
            except Exception as exc:  # noqa: BLE001 - never undo a committed, additive restore
                report["analysis"] = {"not_analysed_unread": True}
                log_failure(_LOG, "post-restore not-analysed tally failed", exc, level=logging.WARNING)
            try:
                from sqlalchemy import func as _func

                from src.catalog.qualification import STATUS_QUALIFIED
                from src.database.models import Source
                from src.database.session import session_scope as _work_session_scope

                with _work_session_scope() as _w_sess:
                    report["work_induced"] = {
                        "sources_pending": int(
                            _w_sess.query(_func.count(Source.id))
                            .filter(Source.enabled.is_(True), Source.status != STATUS_QUALIFIED)
                            .scalar()
                            or 0
                        ),
                        "sources_candidates": int(
                            _w_sess.query(_func.count(Source.id)).filter(Source.enabled.is_(False)).scalar()
                            or 0
                        ),
                    }
            except Exception as exc:  # noqa: BLE001 - never undo a committed, additive restore
                log_failure(_LOG, "post-restore work-induced tally failed", exc, level=logging.WARNING)

        # S3.5 (field-feedback A1): persist a standalone, downloadable JSON report (the
        # restore-merge report ALSO already lives inside merge_batches.report_json, but
        # that column is not directly downloadable/human-readable, and does not ride an
        # export unless separately wired -- see src/backup/import_reports.py). Best-effort.
        #
        # The FINAL, COMPLETE timings (every stage through work_induced_tally) are
        # attached HERE -- distinct from the earlier, necessarily-partial snapshot
        # written into merge_batches.report_json mid-function (before the swap
        # even happened). This is the honest evidence base A4's own step 4
        # (optimise the measured biggest stage) needs.
        # Best-effort, same convention as every other post-commit step above (never undo
        # or abort a committed, additive restore) -- a skeptic-pass finding (2026-07-24):
        # this call is UNGUARDED history predating this stage-timing rework, and this
        # rework moved it BEFORE persist_import_report() below (it used to run last).
        # Without a try/except here, a prune failure would propagate past this point and
        # skip persist_import_report() entirely, silently regressing the S3.5 downloadable
        # report feature in exactly the case it is meant to survive.
        with timings.stage("prune_snapshots"):
            try:
                report["pruned_snapshots"] = _prune_snapshots()
            except Exception as exc:  # noqa: BLE001 - never undo a committed, additive restore
                log_failure(_LOG, "post-restore snapshot pruning failed", exc, level=logging.WARNING)
    finally:
        # W5 + skeptic fix: release the active-staging guard on EVERY exit
        # path (success or exception) -- from this point on, THIS commit's
        # own snapshot is fair game for the age sweep like any other, on its
        # own future merits (age + not-currently-active).
        _snapshot_guard.close()
    report["timings"] = timings.report()  # include prune_snapshots' own duration too

    try:
        from src.backup.import_reports import persist_import_report

        report["persisted_report_path"] = str(
            persist_import_report("restore", report, run_id=str(batch_id))
        )
    except Exception as exc:  # noqa: BLE001 - never undo a committed, additive restore
        log_failure(_LOG, "persisting the standalone import report failed", exc, level=logging.WARNING)

    _LOG.info("merge-restore committed: batch=%s plan=%s", batch_id, counts)
    return report
