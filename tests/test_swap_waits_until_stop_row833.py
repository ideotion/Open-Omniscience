"""Row 833, "wait until Stop": the swap of an import that owns the machine waits for a named holder until it lets go or the user stops.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The field: a mass import's final swap was refused six times (about 143 h of merged work discarded) because another job held the write
gate longer than the swap would wait. Row 819 raised the wait to 6 h; this makes it "until the holder lets go or Stop" for a holder
that is named (another thread holding the gate, a lease of this process or of a live server). What still bounds a wait:

* Stop, at every wait point within about a second (the lease barrier polls every 0.25 s, the checkpoint wait in 0.25 s slices);
* quitting the app (the import thread is a daemon, and nothing is written before the replace);
* ``OO_SWAP_PATIENCE_S`` when the operator sets it (unset or 0: until Stop);
* the old six hours for what names no holder (a reader that keeps the log pinned, a pool with no connection free, another
  machine's lease file that cannot be judged) and for the wait before the copy;
* the old short bounds when the swap would wait on itself (this thread holds the gate: 60 s; this thread holds a lease: 180 s).

WHO CAN HOLD WHAT THE SWAP WAITS FOR, AND WHY EACH ENDS (the deadlock read; the guards below pin the parts a later change could break):

* the write gate: an ORM flush or a ``write_lock()`` block of any thread; it is held across one statement batch and its commit, and
  nothing that holds it waits for the import's window, its restore claim (``restore_claim.claim`` raises, it never blocks) or the
  import thread. The import thread itself holds no gate at the swap (and if it did, the old 60 s bound applies); a checkpoint try of
  the swap that is still running is the swap's own thread and never counts as "another job" (``_SWAP_CKPT_THREAD``).
* the corpus leases (16 sites in ``src``): each wraps one bounded unit of work, and every writer that stands aside for an import
  parks OUTSIDE its lease (``_park`` / its wait loop runs before the ``with corpus_lease``) or, inside it, yields and returns
  (screening, the storage-guard drain, the language pass, the off-peak window, the re-index drain's ``should_stop``). So none waits
  for the import while it holds a lease (pinned below by an AST walk over ``src``).
* two imports cannot wait on each other: one restore at a time per data folder, across processes (``restore_claim``, R907), and a
  restore holds no lease and no gate while it waits.
* a holder that never ends (a hung job, a reader pinned for ever): the dialog names it (``swap_wait``'s holder, when it is a lease name
  the code gives or an ``oo-`` thread; any other name in the run journal only), the run journal has a numeric line every ten minutes,
  and Stop ends the wait; the unnamed cases keep the six hours.
* second read (2026-12-09): time spent on a named wait never shortens the bound of what names no holder (it is counted again from the
  end of that wait, and a fold already running is let finish); and the hold of settings writes after the waits waits, outside the
  hold, for a named gate holder a settings save is queued behind, instead of refusing after 60 s. The window exit (60 s) names
  no gate or lease holder (it waits only for connection opens and another swap of the library). The file-handle exit (Windows) CAN
  be caused by a gate holder of this process that keeps a connection checked out: refused after the 5 s own-holder grace (R741).
  A follow-up, unchanged here.
* final read: the hold is asked for in pieces of about a second (a Stop is seen between them), and a fold let finish past its bound
  gets at most the fresh ordinary bound more, then is refused: no unbounded wait without a named holder.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from src.backup import merge, swap_wait
from src.database import corpus_lease as cl
from src.database.writer import write_gate_holder, write_lock

_REPO = Path(__file__).resolve().parents[1]
_GUARD_S = 20.0
_HOURS = 3600.0
_FOLDED = {"busy": 0, "log_frames": 3, "checkpointed_frames": 3}
_GATE_BUSY = {"skipped": "gate busy", "detail": "WriteGateBusy", "waited_s": 30.0}
_PINNED = {"busy": 1, "log_frames": 9, "checkpointed_frames": 2}


# --------------------------------------------------------------------------- #
#  a simulated clock for the swap's waits
# --------------------------------------------------------------------------- #
class _Clock:
    """``merge._swap_clock`` / ``merge._swap_sleep`` on simulated time: a pause advances it, nothing really sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.lock = threading.Lock()

    def __call__(self) -> float:
        with self.lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self.lock:
            self.now += max(seconds, 0.0)


@pytest.fixture
def clock(monkeypatch, tmp_path):
    import src.backup.sqlite_backup as sqlite_backup

    c = _Clock()
    monkeypatch.setattr(merge, "_swap_clock", c)
    monkeypatch.setattr(merge, "_swap_sleep", c.sleep)
    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: tmp_path / "live.db")
    return c


def _answers_until(monkeypatch, clock: _Clock, busy: dict, free_after_s: float) -> list[float]:
    """``checkpoint_wal`` answering ``busy`` until ``free_after_s`` of simulated time have passed, then a folded log."""
    import src.scheduler.hygiene as hygiene

    t0 = clock()
    tries: list[float] = []

    def checkpoint(force=False):
        tries.append(clock() - t0)
        return dict(busy) if clock() - t0 < free_after_s else dict(_FOLDED)

    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    return tries


# --------------------------------------------------------------------------- #
#  1. the gate: past the old six hours, until the holder lets go
# --------------------------------------------------------------------------- #
def test_a_gate_held_past_the_old_six_hours_is_waited_out_and_the_swap_may_go_on(monkeypatch, clock):
    tries = _answers_until(monkeypatch, clock, _GATE_BUSY, free_after_s=9 * _HOURS)
    beats: list[float] = []
    why: list[str] = []
    assert merge._checkpoint_before_swap(
        6 * _HOURS, why=why, until_stop=True, should_stop=lambda: False, on_busy=lambda: beats.append(clock())
    ) is True, why
    assert why == []
    assert tries[-1] >= 9 * _HOURS and len(tries) >= 9 * 60, "anti-vacuity: it tried past nine simulated hours, a minute apart at most"
    assert max(b - a for a, b in zip(beats, beats[1:], strict=False)) <= 0.25 + 1e-9, "said waiting for the whole wait"


def test_the_operators_bound_still_refuses_as_before(monkeypatch, clock):
    """``until_stop`` off (``OO_SWAP_PATIENCE_S`` set, or a restore that does not own the machine): refused at the bound."""
    _answers_until(monkeypatch, clock, _GATE_BUSY, free_after_s=9 * _HOURS)
    why: list[str] = []
    t0 = clock()
    assert merge._checkpoint_before_swap(2 * _HOURS, why=why, until_stop=False, should_stop=lambda: False) is False
    assert why == [merge._CKPT_BLOCKED] and clock() - t0 <= 2 * _HOURS


def test_a_stop_during_a_wait_of_hours_ends_it_at_once_and_is_named_as_a_stop(monkeypatch, clock):
    _answers_until(monkeypatch, clock, _GATE_BUSY, free_after_s=1000 * _HOURS)
    t0 = clock()
    stop_at = t0 + 10 * _HOURS
    why: list[str] = []
    began = time.monotonic()
    assert merge._checkpoint_before_swap(
        6 * _HOURS, why=why, until_stop=True, should_stop=lambda: clock() >= stop_at
    ) is False
    assert why == [merge._CKPT_STOPPED]
    assert stop_at <= clock() <= stop_at + 0.25 + 1e-9, "seen within one quarter-second slice of the press"
    assert time.monotonic() - began < _GUARD_S


def test_a_log_a_reader_keeps_pinned_names_no_holder_and_keeps_the_bound(monkeypatch, clock):
    """No thread holds the gate: waiting may never end, so ``until_stop`` does not apply and the six hours (here 2 h) refuse."""
    _answers_until(monkeypatch, clock, _PINNED, free_after_s=1000 * _HOURS)
    why: list[str] = []
    assert merge._checkpoint_before_swap(2 * _HOURS, why=why, until_stop=True, should_stop=lambda: False) is False
    assert why == [merge._CKPT_BLOCKED]


def test_a_real_holder_is_waited_for_past_the_bound_and_named(monkeypatch, tmp_path):
    """On the real gate and the real clock: the bound (1 s) passes while another thread holds the gate; the try queued behind it
    waits on, gets the gate when the holder lets go, and the beats name the holder."""
    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene
    from tests.test_swap_keeps_finished_import_row819 import (
        _gate_bounded_checkpoint,
        _hold_gate_for,
    )

    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: tmp_path / "live.db")
    checkpoint, tries = _gate_bounded_checkpoint(0.4)
    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    names: list[str | None] = []
    holder, _taken, release = _hold_gate_for(3.0)  # "row819-long-writer", lets go after 3 s
    t0 = time.monotonic()
    try:
        assert merge._checkpoint_before_swap(
            1.0, until_stop=True, should_stop=lambda: False, on_busy=lambda: names.append(merge._gate_held_by_another())
        ) is True
    finally:
        release.set()
        holder.join(_GUARD_S)
    assert time.monotonic() - t0 >= 2.0, "anti-vacuity: it waited past its 1 s bound"
    assert len(tries) >= 2 and "row819-long-writer" in names


def _answers_in_order(monkeypatch, clock: _Clock, plan: list[tuple[float, dict | None, str | None]]) -> list[float]:
    """``checkpoint_wal`` answering by simulated time: ``plan`` is ``(until_s, record, failure)`` rows, the last one for ever."""
    import src.scheduler.hygiene as hygiene

    t0 = clock()
    tries: list[float] = []
    failure: list[str | None] = [None]

    def checkpoint(force=False):
        at = clock() - t0
        tries.append(at)
        for until, record, fail in plan:
            if at < until:
                failure[0] = fail
                return dict(record) if record is not None else None
        failure[0] = None
        return dict(_FOLDED)

    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    monkeypatch.setattr(hygiene, "last_failure", lambda: failure[0])
    return tries


@pytest.mark.parametrize(
    ("after", "failure"),
    [(_PINNED, None), (None, "TimeoutError")],
    ids=["log-pinned-after-release", "pool-busy-after-release"],
)
def test_the_try_right_after_the_holder_lets_go_gets_a_fresh_budget(monkeypatch, clock, tmp_path, after, failure):
    """THE BUG THE LOAD RUN FOUND (12 h gate wait, refused at 44,151 s just after the release): once the holder let go, the next
    try met a pinned log (or a busy pool) while nobody held the gate, the deadline computed BEFORE the wait had long passed, and it
    refused at once, discarding the merged work. The tries after a release now get a fresh ordinary budget from that moment."""
    (tmp_path / "live.db-wal").write_bytes(b"frames" * 100)  # a log with content: a pool that gave no answer has not folded it
    tries = _answers_in_order(monkeypatch, clock, [(12 * _HOURS, _GATE_BUSY, None), (12 * _HOURS + 20.0, after, failure)])
    why: list[str] = []
    assert merge._checkpoint_before_swap(6 * _HOURS, why=why, until_stop=True, should_stop=lambda: False) is True, why
    assert any(12 * _HOURS <= t < 12 * _HOURS + 20.0 for t in tries), "anti-vacuity: a try met the post-release answer"


def test_after_a_release_a_log_that_stays_pinned_is_still_refused_within_the_fresh_budget(monkeypatch, clock):
    _answers_in_order(monkeypatch, clock, [(12 * _HOURS, _GATE_BUSY, None), (1000 * _HOURS, _PINNED, None)])
    why: list[str] = []
    assert merge._checkpoint_before_swap(6 * _HOURS, why=why, until_stop=True, should_stop=lambda: False) is False
    assert why == [merge._CKPT_BLOCKED]
    assert clock() - 1000.0 <= 12 * _HOURS + 2 * merge._SWAP_CHECKPOINT_S + merge._SWAP_RETRY_PAUSE_MAX_S


def test_the_bounds_of_the_swap(monkeypatch):
    """In-process: a named holder is waited for without a deadline (killing a cap at six hours); the operator's bound and the
    short path as before."""
    monkeypatch.setattr(merge, "_SWAP_PATIENCE_S", None)
    assert merge._swap_bounds(True, 100.0) == (float("inf"), 100.0 + 6 * _HOURS)
    assert merge._swap_bounds(False, 100.0) == (100.0 + 240.0, 100.0 + 240.0)
    monkeypatch.setattr(merge, "_SWAP_PATIENCE_S", 1800.0)
    assert merge._swap_bounds(True, 100.0) == (1900.0, 1900.0)


class _Leases:
    """``active_leases`` / ``wait_for_quiescence`` on the simulated clock: ``held`` until ``free_at`` (simulated seconds)."""

    def __init__(self, clock: _Clock, names: list[str], free_at: float) -> None:
        self.clock, self.names, self.free_at, self.t0 = clock, names, free_at, clock()
        self.calls_after_stop = 0

    def held(self) -> list[str]:
        return [] if self.clock() - self.t0 >= self.free_at else list(self.names)

    def wait(self, timeout: float, *, should_stop=None, poll: float = 0.25) -> list[str]:
        end = self.clock() + timeout
        while True:
            held = self.held()
            if not held:
                return []
            if should_stop is not None and should_stop():
                self.calls_after_stop += 1
                assert self.calls_after_stop <= 2, "the lease barrier went on waiting after a Stop"
                return held
            if self.clock() >= end:
                return held
            self.clock.sleep(poll)


def _barrier(monkeypatch, clock: _Clock, leases: _Leases, named_ends: float, unnamed_ends: float, stop_at: float | None = None):
    monkeypatch.setattr(cl, "active_leases", leases.held)
    monkeypatch.setattr(cl, "wait_for_quiescence", leases.wait)
    said: list[str] = []

    def stop() -> bool:
        return stop_at is not None and clock() >= stop_at

    def abort_point() -> None:
        if stop():
            raise merge.RestoreAborted("stopped before 'swap' — nothing was written to your corpus")

    return merge._wait_for_leases_at_swap(
        clock(), named_ends, unnamed_ends, short=False, stop_or_say=stop, abort_point=abort_point, say=said.append
    ), said


def test_the_lease_barrier_waits_past_six_hours_for_a_named_lease(monkeypatch, clock):
    leases = _Leases(clock, ["row833-batch"], free_at=9 * _HOURS)
    out, said = _barrier(monkeypatch, clock, leases, float("inf"), clock() + 6 * _HOURS)
    assert out == [] and clock() - leases.t0 >= 9 * _HOURS
    assert said and said[0] == "row833-batch"


def test_a_stop_in_the_lease_barrier_raises_as_a_stop_at_once(monkeypatch, clock):
    """The press lands in the middle of a 5 s slice (1.3 s past a slice boundary), so a barrier that does not hand the Stop to its wait
    (``should_stop``) only sees it at the slice's end, 3.7 s late, and fails here; one that does not call the abort point after the
    slice that saw it waits again and fails in the fake."""
    leases = _Leases(clock, ["row833-batch"], free_at=1000 * _HOURS)
    stop_at = clock() + 7 * _HOURS + 1.3
    with pytest.raises(merge.RestoreAborted):
        _barrier(monkeypatch, clock, leases, float("inf"), clock() + 6 * _HOURS, stop_at=stop_at)
    assert stop_at <= clock() <= stop_at + 0.25 + 1e-9, "seen within one poll of the press, not at the end of the slice"
    assert leases.calls_after_stop >= 1, "the wait itself saw the Stop"


class _LeasesInTurn(_Leases):
    """A named lease until ``named_until``, then one nobody can judge until ``free_at``."""

    def __init__(self, clock: _Clock, named_until: float, free_at: float) -> None:
        super().__init__(clock, ["row833-batch"], free_at)
        self.named_until = named_until

    def held(self) -> list[str]:
        at = self.clock() - self.t0
        return [] if at >= self.free_at else ["row833-batch"] if at < self.named_until else ["row833-foreign"]


def test_after_a_named_lease_held_for_hours_what_names_no_holder_gets_its_bound_again(monkeypatch, clock):
    """Row 833, second read (A): after nine hours on a named lease, a lease nobody can judge met next has the ordinary bound counted
    from the end of that wait. The bound computed before it (six hours from the start, long past) refused it at once."""
    monkeypatch.setattr(cl, "unjudgeable_leases", lambda: ["row833-foreign"])
    leases = _LeasesInTurn(clock, named_until=9 * _HOURS, free_at=10 * _HOURS)
    monkeypatch.setattr(cl, "active_leases", leases.held)
    monkeypatch.setattr(cl, "wait_for_quiescence", leases.wait)
    named: list[float] = []
    out = merge._wait_for_leases_at_swap(
        clock(), float("inf"), clock() + 6 * _HOURS, short=False, stop_or_say=lambda: False, abort_point=lambda: None,
        say=lambda names: None, renew_s=6 * _HOURS, on_named=lambda: named.append(clock()),
    )
    assert out == [] and clock() - leases.t0 >= 10 * _HOURS, out
    assert named and named[-1] - leases.t0 >= 9 * _HOURS - merge._SWAP_LEASE_SLICE_S, "the end of the named wait was reported"
    leases2 = _LeasesInTurn(clock, named_until=9 * _HOURS, free_at=1000 * _HOURS)
    monkeypatch.setattr(cl, "active_leases", leases2.held)
    monkeypatch.setattr(cl, "wait_for_quiescence", leases2.wait)
    out = merge._wait_for_leases_at_swap(
        clock(), float("inf"), clock() + 6 * _HOURS, short=False, stop_or_say=lambda: False, abort_point=lambda: None,
        say=lambda names: None, renew_s=6 * _HOURS,
    )
    assert out == ["row833-foreign"] and clock() - leases2.t0 <= 15 * _HOURS + merge._SWAP_LEASE_SLICE_S, "still bounded"


def test_a_fold_slower_than_the_bound_left_after_a_long_wait_is_let_finish(monkeypatch, clock):
    """Row 833, second read (A, probe P1): nobody holds the gate, the try takes 90 s and the bound left is 60 s. ``until_stop``: the
    try is let finish (it names no holder, and the bound may be all that was left after hours on one). Without it: refused as before."""
    import src.scheduler.hygiene as hygiene

    def checkpoint(force=False):
        clock.sleep(90.0)  # the fold takes 90 simulated seconds
        time.sleep(0.6)  # and the wait sees the bound pass while it runs
        return dict(_FOLDED)

    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    why: list[str] = []
    assert merge._checkpoint_before_swap(60.0, why=why, until_stop=True, should_stop=lambda: False) is True, why
    assert merge._checkpoint_before_swap(60.0, why=why, until_stop=False, should_stop=lambda: False) is False
    assert why == [merge._CKPT_TIMED_OUT]


def test_a_fold_that_never_returns_is_refused_at_the_fresh_bound_past_the_deadline(monkeypatch, clock):
    """Final read (2): nobody holds the gate and the fold never returns. "Let finish" lasts at most the fresh ordinary bound past the
    deadline (here 60 s + 2 h), then the swap is refused as timed out, as before this row: no unbounded wait without a named holder.
    A safety Stop at 30 simulated hours makes a wait without that limit fail here by assertion instead of hanging."""
    import src.scheduler.hygiene as hygiene

    release = threading.Event()

    def checkpoint(force=False):
        while not release.is_set():
            clock.sleep(60.0)  # a simulated minute per few real milliseconds
            time.sleep(0.005)
        return dict(_FOLDED)

    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    t0 = clock()
    why: list[str] = []
    try:
        ok = merge._checkpoint_before_swap(
            60.0, why=why, until_stop=True, fresh_s=2 * _HOURS, should_stop=lambda: clock() - t0 >= 30 * _HOURS
        )
    finally:
        release.set()
    assert ok is False and why == [merge._CKPT_TIMED_OUT], why
    assert 60.0 + 2 * _HOURS <= clock() - t0 < 60.0 + 3 * _HOURS


def test_after_a_gate_holder_lets_go_a_pinned_log_gets_the_fresh_budget_the_swap_passes(monkeypatch, clock):
    """``fresh_s``: the swap passes the bounded patience, so a log pinned for an hour after a release of twelve is waited out."""
    _answers_in_order(monkeypatch, clock, [(12 * _HOURS, _GATE_BUSY, None), (13 * _HOURS, _PINNED, None)])
    why: list[str] = []
    assert merge._checkpoint_before_swap(
        6 * _HOURS, why=why, until_stop=True, should_stop=lambda: False, fresh_s=6 * _HOURS
    ) is True, why


def test_a_lease_nobody_can_judge_is_refused_at_the_bound_in_the_barrier(monkeypatch, clock):
    monkeypatch.setattr(cl, "unjudgeable_leases", lambda: ["row833-foreign"])
    leases = _Leases(clock, ["row833-foreign"], free_at=1000 * _HOURS)
    out, _said = _barrier(monkeypatch, clock, leases, float("inf"), clock() + 6 * _HOURS)
    assert out == ["row833-foreign"] and clock() - leases.t0 <= 6 * _HOURS + 0.25


def test_the_lease_barrier_never_waits_for_ever_while_this_thread_holds_the_gate():
    """A lease holder can queue on the gate the swap's thread holds: then the barrier keeps the old 180 s (the swap's own thread
    holds no gate there: the checkpoint asks ``held_by_current_thread`` and so does this)."""
    with write_lock():
        assert merge._lease_wait_ends(["row833-other"], 100.0, float("inf"), 100.0 + 6 * _HOURS) == 100.0 + merge._SWAP_QUIESCE_S
    assert merge._lease_wait_ends(["row833-other"], 100.0, float("inf"), 100.0 + 6 * _HOURS) == float("inf")


# --------------------------------------------------------------------------- #
#  2. no self-deadlock: what the swap would wait on itself keeps a short bound
# --------------------------------------------------------------------------- #
def test_when_this_thread_holds_the_gate_until_stop_does_not_apply(monkeypatch, tmp_path):
    """Run on a thread of its own with a late safety Stop, so a removed guard fails HERE by assertion within seconds (the answer
    would be a stop at 8 s, not a refusal at the 1 s bound) instead of hanging the run."""
    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene
    from tests.test_swap_keeps_finished_import_row819 import _gate_bounded_checkpoint

    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: tmp_path / "live.db")
    monkeypatch.setattr(merge, "_SWAP_CHECKPOINT_S", 1.0)
    checkpoint, _tries = _gate_bounded_checkpoint(0.2)
    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    t0 = time.monotonic()
    out: dict = {}

    def run() -> None:
        why: list[str] = []
        with write_lock():
            out["ok"] = merge._checkpoint_before_swap(
                10 * _GUARD_S, why=why, until_stop=True, should_stop=lambda: time.monotonic() - t0 > 8.0
            )
        out["why"], out["took"] = why, time.monotonic() - t0

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(_GUARD_S)
    assert not t.is_alive(), "the swap waited on its own gate"
    assert out["ok"] is False and out["why"] != [merge._CKPT_STOPPED], out
    assert out["took"] < 1.0 + 2.0, out


def test_the_swaps_own_checkpoint_try_is_never_another_job():
    """A try left running by an earlier round (it is named ``_SWAP_CKPT_THREAD``) holds the gate: not a holder to wait on for ever."""
    for name, expected in ((merge._SWAP_CKPT_THREAD, None), ("row833-other-writer", "row833-other-writer")):
        taken, release = threading.Event(), threading.Event()

        def hold(taken: threading.Event = taken, release: threading.Event = release) -> None:
            with write_lock():
                taken.set()
                release.wait(_GUARD_S)

        t = threading.Thread(target=hold, name=name, daemon=True)
        t.start()
        try:
            assert taken.wait(_GUARD_S)
            assert merge._gate_held_by_another() == expected
            assert write_gate_holder()[0] == name
        finally:
            release.set()
            t.join(_GUARD_S)
    with write_lock():
        assert merge._gate_held_by_another() is None, "this thread is never 'another job'"
    assert write_gate_holder() == (None, None)


def test_a_lease_this_thread_holds_keeps_the_old_barrier_and_others_are_until_stop():
    began, inf, unnamed = 100.0, float("inf"), 100.0 + 6 * _HOURS
    seen_in_thread: list[list[str]] = []
    with cl.corpus_lease("row833-own"):
        with cl.corpus_lease("row833-own"):
            assert cl.held_by_current_thread() == ["row833-own"]
        assert cl.held_by_current_thread() == ["row833-own"], "nesting is counted"
        assert merge._lease_wait_ends(["row833-own"], began, inf, unnamed) == began + merge._SWAP_QUIESCE_S
        t = threading.Thread(target=lambda: seen_in_thread.append(cl.held_by_current_thread()))
        t.start()
        t.join(_GUARD_S)
    assert seen_in_thread == [[]], "another thread does not hold this thread's lease"
    assert cl.held_by_current_thread() == []
    assert merge._lease_wait_ends(["row833-other"], began, inf, unnamed) == inf
    assert merge._lease_wait_ends(["row833-other"], began, inf, unnamed, short=True) == began + merge._SWAP_QUIESCE_S


def test_a_lease_file_nobody_here_can_judge_keeps_the_six_hours(monkeypatch):
    monkeypatch.setattr(cl, "unjudgeable_leases", lambda: ["row833-foreign"])
    assert merge._lease_wait_ends(["row833-foreign"], 0.0, float("inf"), 6 * _HOURS) == 6 * _HOURS
    monkeypatch.setattr(cl, "unjudgeable_leases", lambda: (_ for _ in ()).throw(OSError("unreadable folder")))
    assert merge._lease_wait_ends(["row833-x"], 0.0, float("inf"), 6 * _HOURS) == 6 * _HOURS, "what cannot be judged is bounded"


_PARK_PREDICATES = frozenset(
    {"_import_owns_the_machine", "owns_the_machine", "exclusive_window_open", "holds_exclusive", "_an_import_holds_the_corpus"}
)
_PARK_CALLS = frozenset({"_park", "exclusive_window", "pause_for_exclusive_operation", "wait_for_quiescence"})


def _called(node: ast.AST) -> set[str]:
    return {
        getattr(c.func, "id", None) or getattr(c.func, "attr", None) or ""
        for c in ast.walk(node)
        if isinstance(c, ast.Call)
    }


def _held_blocks(tree: ast.AST) -> list[ast.With]:
    """Every ``with`` that takes a corpus lease or the write gate."""
    return [
        w for w in ast.walk(tree)
        if isinstance(w, ast.With | ast.AsyncWith)
        and any(isinstance(i.context_expr, ast.Call) and _called(i.context_expr) & {"corpus_lease", "write_lock"} for i in w.items)
    ]


def test_no_writer_waits_for_the_import_while_it_holds_a_lease_or_the_gate():
    """THE DEADLOCK GUARD over ``src``: inside a ``with corpus_lease(...)`` or ``with write_lock()`` no loop waits while an import
    holds the machine, and no call parks, opens an exclusive window or waits for leases. A writer that stands aside does it before it
    takes its lease (or yields and returns inside it), so whatever the swap waits for always ends by itself."""
    offenders: list[str] = []
    scanned = 0
    for path in sorted((_REPO / "src").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for block in _held_blocks(tree):
            scanned += 1
            body = ast.Module(body=block.body, type_ignores=[])
            for loop in (n for n in ast.walk(body) if isinstance(n, ast.While)):
                if _called(loop.test) & _PARK_PREDICATES:
                    offenders.append(f"{path.relative_to(_REPO)}:{loop.lineno} waits for the import inside a lease or the gate")
            for name in sorted(_called(body) & _PARK_CALLS):
                offenders.append(f"{path.relative_to(_REPO)}:{block.lineno} calls {name} inside a lease or the gate")
    assert scanned >= 20, f"anti-vacuity: only {scanned} lease/gate blocks found"
    assert offenders == [], offenders


@pytest.mark.parametrize(
    ("path", "park"),
    [
        ("src/database/fts_reindex.py", "self._park()"),
        ("src/analytics/keyword_fold.py", "self._park()"),
        ("src/analytics/quarantine_job.py", "while not self._stop.is_set() and _import_owns_the_machine():"),
        ("src/wiki/runner.py", "if _an_import_holds_the_corpus():"),
    ],
)
def test_each_parking_writer_parks_before_it_takes_its_lease(path, park):
    """The writers the import parks (search re-index, keyword fold, quarantine, the Wikipedia drain) look at the window BEFORE
    their lease, so a parked writer holds nothing the swap waits for."""
    src = (_REPO / path).read_text(encoding="utf-8")
    at = src.index(park)
    assert at < src.index("with corpus_lease(", at), f"{path}: the park is not before the lease"


# --------------------------------------------------------------------------- #
#  3. what the wait says: the run journal and the status
# --------------------------------------------------------------------------- #
def test_the_run_journal_gets_a_numeric_line_every_ten_minutes_and_one_at_the_end(monkeypatch, clock):
    from src.backup import runlog

    lines: list[tuple[str, dict]] = []
    monkeypatch.setattr(runlog, "milestone", lambda ev, **kw: lines.append((ev, kw)))
    journal = merge._SwapWaitJournal(clock())
    for _ in range(int(3 * _HOURS / 0.25)):  # three simulated hours of beats, one every quarter second
        journal.tick("row833-long-writer")
        clock.sleep(0.25)
    journal.done()
    waits = [kw for ev, kw in lines if ev == "swap_wait"]
    assert len(waits) == 3 * _HOURS / merge._SWAP_REPORT_EVERY_S, len(waits)
    assert [w["waited_s"] for w in waits[:3]] == [0.0, 600.0, 1200.0]
    assert all(w["holder"] == "row833-long-writer" for w in waits)
    assert lines[-1][0] == "swap_wait_end" and lines[-1][1]["waited_s"] == 3 * _HOURS and lines[-1][1]["lines"] == len(waits)


def test_a_swap_that_never_waited_writes_no_journal_line(monkeypatch, clock):
    from src.backup import runlog

    lines: list[str] = []
    monkeypatch.setattr(runlog, "milestone", lambda ev, **kw: lines.append(ev))
    merge._SwapWaitJournal(clock()).done()
    assert lines == []


@pytest.fixture
def wait_clocks(monkeypatch):
    now = {"mono": 1000.0, "wall": 5000.0}
    monkeypatch.setattr(swap_wait, "_mono", lambda: now["mono"])
    monkeypatch.setattr(swap_wait, "_wall", lambda: now["wall"])
    swap_wait.clear()
    yield now
    swap_wait.clear()


def test_the_status_names_what_the_swap_waits_for_and_a_new_wait_forgets_it(wait_clocks):
    swap_wait.beat(4900.0)
    assert swap_wait.wait_state() == {"since": 4900.0}, "no name before one is known"
    swap_wait.beat(4900.0, "wiki-lane-drain")
    swap_wait.beat(4900.0)
    assert swap_wait.wait_state() == {"since": 4900.0, "holder_labels": ["Wikipedia live stream"]}, "a beat without a name keeps it"
    wait_clocks["mono"] += swap_wait.STALE_S + 1
    swap_wait.beat(4999.0)
    assert swap_wait.wait_state() == {"since": 4999.0}, "an old wait's name is not the new wait's"


def test_the_queue_status_serves_job_labels_and_never_a_raw_name(tmp_path):
    """Row 833 (wording approved 2026-12-09): the dialog gets job labels the app already shows (locale keys); a holder with no
    label gets nothing beyond the approved sentence, and its raw name is nowhere in the payload (the run journal keeps it)."""
    from tests.test_restore_collector_exit import _running_queue

    swap_wait.clear()
    q = _running_queue(tmp_path)
    try:
        for holder, labels in (
            ("oo-wiki-drain", ["Wikipedia live stream"]),
            ("wiki-lane-drain", ["Wikipedia live stream"]),
            ("reindex", ["Re-indexing the corpus"]),
            ("keyword-fold, reindex", ["Folding keyword forms into their base form", "Re-indexing the corpus"]),
        ):
            swap_wait.clear()
            swap_wait.beat(time.time() - 5.0, holder)
            got = q.status()["swap_wait"]
            assert got is not None and got.get("holder_labels") == labels, (holder, got)
        for raw in ("row833-long-writer", "oo-row833-long-writer", "screening", "reindex, row833-foreign"):
            swap_wait.clear()
            swap_wait.beat(time.time() - 5.0, raw)
            got = q.status()["swap_wait"]
            assert got is not None and "holder_labels" not in got and "holder" not in got, (raw, got)
            assert "row833" not in json.dumps(got) and "screening" not in json.dumps(got), got
    finally:
        swap_wait.clear()


def test_every_holder_label_is_a_job_label_keyed_in_all_twelve_locales_and_shown_elsewhere():
    """No new label: each is a locale key in the twelve files AND a string the app already shows somewhere other than this map."""
    shown_elsewhere = "".join(
        p.read_text(encoding="utf-8")
        for p in [*(_REPO / "src" / "static").glob("*.js"), _REPO / "src" / "static" / "index.html", *(_REPO / "src" / "api").glob("*.py"),
                  _REPO / "src" / "analytics" / "bulk_build.py"]
    )
    for lang in ("ar", "bn", "de", "en", "es", "fr", "hi", "id", "ja", "pt", "ru", "zh"):
        data = json.loads((_REPO / "src" / "static" / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
        for name, label in swap_wait.HOLDER_LABELS.items():
            assert label in data and data[label], f"{lang}: no translation for {label!r} ({name})"
        value = data["It is waiting for: {holder}."]
        assert value.count("{holder}") == 1, f"{lang}: the placeholder is not intact"
    for label in set(swap_wait.HOLDER_LABELS.values()) - {swap_wait.HOLDER_LABELS[swap_wait.OTHER_PROGRAM]}:  # row 1678: no job of this app
        assert f'"{label}"' in shown_elsewhere, f"{label!r} is not a label the app already shows"
    assert set(swap_wait.HOLDER_LABELS) - set(swap_wait.FIXED_LEASES) <= {"oo-wiki-drain", "oo-wiki-stream", swap_wait.OTHER_PROGRAM}


def test_the_fixed_lease_names_are_the_ones_src_gives():
    """Every ``corpus_lease(...)`` in src is a literal or one of three named constants, and the list is exactly their names."""
    import re

    from src.analytics.bulk_build import HEAL_JOB_KIND
    from src.scheduler.offline_maintenance import _LEASE
    from src.wiki.runner import CORPUS_LEASE

    constants = {"CORPUS_LEASE": CORPUS_LEASE, "HEAL_JOB_KIND": HEAL_JOB_KIND, "_LEASE": _LEASE}
    names: set[str] = set()
    for path in (_REPO / "src").rglob("*.py"):
        for arg in re.findall(r"\bcorpus_lease\(\s*([^)]*?)\s*\)", path.read_text(encoding="utf-8")):
            if arg.startswith('"'):
                names.add(arg.strip('"'))
            elif arg in constants:
                names.add(constants[arg])
            else:
                assert path.name == "corpus_lease.py" and arg == "name: str", (path, arg)
    assert names == set(swap_wait.FIXED_LEASES), sorted(names ^ set(swap_wait.FIXED_LEASES))


_RENDER = r"""
const fs = require("fs");
const js = fs.readFileSync(process.argv[2], "utf8");
const map = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const start = js.indexOf("const swapWait = running ? st.swap_wait : null;");
const end = js.indexOf("const bodyHtml", start);
const body = js.slice(start, end) + "\nreturn swapWaitLine;";
const t = (s) => (map[s] != null ? map[s] : s);
const tf = (s, vars) => t(s).replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null ? String(vars[k]) : m));
const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;");
const _uxImDur = (s) => `${s}s`;
const render = new Function("running", "st", "t", "tf", "esc", "_uxImDur", body);
for (const sw of JSON.parse(process.argv[4])) console.log(render(true, { swap_wait: sw }, t, tf, esc, _uxImDur));
"""


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
@pytest.mark.parametrize("lang", ["en", "fr"])
def test_the_dialog_says_what_it_waits_for_with_the_mapped_label_and_nothing_for_an_unmapped_holder(tmp_path, lang):
    """The dialog's own line, run in node with the locale file: the approved sentence, then "It is waiting for: {holder}." with the
    translated label for the Wikipedia drain and the re-index; for a holder with no label, the approved sentence alone."""
    locale = json.loads((_REPO / "src" / "static" / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
    script = tmp_path / "render.js"
    script.write_text(_RENDER, encoding="utf-8")
    waits = [
        {"elapsed_s": 5, "holder_labels": ["Wikipedia live stream"]},
        {"elapsed_s": 5, "holder_labels": ["Re-indexing the corpus"]},
        {"elapsed_s": 5},
    ]
    (tmp_path / "map.json").write_text(json.dumps(locale), encoding="utf-8")
    out = subprocess.run(
        ["node", str(script), str(_REPO / "src" / "static" / "app-backup.js"), str(tmp_path / "map.json"), json.dumps(waits)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,  # node writes UTF-8; Windows would decode with its code page
    )
    assert out.returncode == 0, out.stderr
    wiki, reindex, alone = out.stdout.strip().splitlines()
    approved = locale["Waiting for another job to finish writing before the import is put in place. You can stop the import at any time."]
    frame = locale["It is waiting for: {holder}."]
    for line, label in ((wiki, "Wikipedia live stream"), (reindex, "Re-indexing the corpus")):
        assert approved in line and frame.replace("{holder}", locale[label]) in line, line
    assert approved in alone and frame.split("{holder}")[0] not in alone, alone


def test_the_dialog_adds_only_the_approved_holder_sentence():
    js = (_REPO / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    line = js.index('t("Waiting for another job to finish writing before the import is put in place. You can stop the import at any time.")')
    tail = js[line : line + 900]
    assert tail.count('t("') == 1 and tail.count('tf("It is waiting for: {holder}."') == 1, "only the approved sentence is added"
    assert "swapWait.holder_labels.map((l) => t(String(l)))" in tail and "swapWait.holder)" not in tail


# --------------------------------------------------------------------------- #
#  3b. the settings hold after the waits (second read, B; probe P5)
# --------------------------------------------------------------------------- #
def _settings_save_queued_behind(holder_name: str, hold_s: float):
    """A thread named ``holder_name`` holds the real gate for ``hold_s``; a settings save is queued on the gate behind it."""
    from src.config import kv_store

    taken, release, saved = threading.Event(), threading.Event(), threading.Event()

    def holder() -> None:
        with write_lock():
            taken.set()
            release.wait(hold_s)

    def save() -> None:
        try:
            kv_store.kv_set_json("row833.settings-hold", {"saved": True})
        finally:
            saved.set()

    h = threading.Thread(target=holder, name=holder_name, daemon=True)
    h.start()
    assert taken.wait(5)
    threading.Thread(target=save, name="row833-save", daemon=True).start()
    time.sleep(0.3)  # the save is in flight, queued on the gate
    return h, release, saved


def _carry_without_files(monkeypatch) -> list[str]:
    done: list[str] = []
    monkeypatch.setattr(merge, "_carry_live_settings", lambda working: done.append("carry") or {})
    monkeypatch.setattr(merge, "swap_in_corpus", lambda working, target, **_kw: done.append("swap"))
    monkeypatch.setattr(merge, "_SWAP_SETTINGS_HOLD_S", 0.3)
    return done


def test_a_long_swap_waits_for_a_named_gate_holder_a_settings_save_is_queued_behind(monkeypatch, tmp_path):
    """THE EXIT AFTER THE WAITS: the hold of settings writes could not start within its 60 s (here 0.3 s) because the save in flight
    waited for the gate a named thread held, and the restore was refused with the merged work discarded. A long swap now waits for
    that thread (outside the hold, so the save lands meanwhile) and swaps; a short one is refused as before."""
    done = _carry_without_files(monkeypatch)
    said: list[str | None] = []
    h, release, saved = _settings_save_queued_behind("oo-row833-holder", 30.0)
    threading.Timer(1.5, release.set).start()
    t0 = time.monotonic()
    try:
        merge._carry_and_swap(
            tmp_path / "w.db", tmp_path / "live.db", {}, stop_point=lambda: None,
            on_busy=lambda: said.append(merge._gate_held_by_another()),
        )
    finally:
        release.set()
        h.join(_GUARD_S)
    assert done == ["carry", "swap"] and saved.is_set()
    assert time.monotonic() - t0 >= 1.0 and "oo-row833-holder" in said, "anti-vacuity: it waited for the named holder"


def test_without_a_stop_point_the_settings_hold_is_refused_as_before(monkeypatch, tmp_path):
    done = _carry_without_files(monkeypatch)
    h, release, saved = _settings_save_queued_behind("oo-row833-holder", 30.0)
    try:
        with pytest.raises(merge.RestoreRefused, match="a setting was still being saved"):
            merge._carry_and_swap(tmp_path / "w.db", tmp_path / "live.db", {})
    finally:
        release.set()
        h.join(_GUARD_S)
        saved.wait(_GUARD_S)
    assert done == []


def test_a_stop_while_the_settings_hold_waits_for_a_holder_is_a_stop(monkeypatch, tmp_path):
    done = _carry_without_files(monkeypatch)
    h, release, saved = _settings_save_queued_behind("oo-row833-holder", 30.0)
    t0 = time.monotonic()

    def stop_point() -> None:
        if time.monotonic() - t0 > 1.0:
            raise merge.RestoreAborted("stopped before 'swap' — nothing was written to your corpus")

    try:
        with pytest.raises(merge.RestoreAborted):
            merge._carry_and_swap(tmp_path / "w.db", tmp_path / "live.db", {}, stop_point=stop_point)
        assert time.monotonic() - t0 < 3.0
    finally:
        release.set()
        h.join(_GUARD_S)
        saved.wait(_GUARD_S)
    assert done == []


def test_a_stop_pressed_during_a_settings_hold_attempt_is_seen_within_a_second(monkeypatch, tmp_path):
    """Final read (1): the hold is asked for in pieces of about a second inside its budget (here 8 s), so a Stop pressed while a save is
    still in flight ends the restore as a Stop within ~1.5 s, not at the end of the budget (60 s in production)."""
    done = _carry_without_files(monkeypatch)
    monkeypatch.setattr(merge, "_SWAP_SETTINGS_HOLD_S", 8.0)
    h, release, saved = _settings_save_queued_behind("oo-row833-holder", 30.0)
    pressed: list[float] = []
    press = threading.Timer(1.2, lambda: pressed.append(time.monotonic()))  # the press, whatever the swap is doing then
    press.start()

    def stop_point() -> None:
        if pressed:
            raise merge.RestoreAborted("stopped before 'swap' — nothing was written to your corpus")

    try:
        with pytest.raises(merge.RestoreAborted):
            merge._carry_and_swap(tmp_path / "w.db", tmp_path / "live.db", {}, stop_point=stop_point)
        assert pressed and time.monotonic() - pressed[0] < 1.5, "the Stop waited for the end of a hold attempt"
    finally:
        press.cancel()
        release.set()
        h.join(_GUARD_S)
        saved.wait(_GUARD_S)
    assert done == []


def test_the_settings_hold_never_waits_on_this_thread(monkeypatch, tmp_path):
    """The own-thread guard: with the gate held by the swap's own thread nothing names a holder, so it is refused at the bound."""
    from src.config import kv_store

    done = _carry_without_files(monkeypatch)

    class _Busy:
        def __init__(self, *a, **k) -> None:
            pass

        def __enter__(self):
            raise kv_store.KvWriteBusy("a settings save was still in flight")

        def __exit__(self, *exc) -> bool:
            return False

    monkeypatch.setattr(kv_store, "hold_writes", _Busy)
    with write_lock(), pytest.raises(merge.RestoreRefused, match="a setting was still being saved"):
        merge._carry_and_swap(tmp_path / "w.db", tmp_path / "live.db", {}, stop_point=lambda: None)
    assert done == []


def test_the_patience_defaults_to_until_stop_and_the_six_hours_bound_what_names_no_holder(monkeypatch):
    assert merge._swap_patience_from(None) is None and merge._swap_patience_from("0") is None
    monkeypatch.setattr(merge, "_SWAP_PATIENCE_S", None)
    assert merge._bounded_patience_s() == 6 * _HOURS
    monkeypatch.setattr(merge, "_SWAP_PATIENCE_S", 1800.0)
    assert merge._bounded_patience_s() == 1800.0


# --------------------------------------------------------------------------- #
#  4. end to end on synthetic stores, the swap's own loop on a simulated clock (three hours per real second)
# --------------------------------------------------------------------------- #
_SCRIPT = r'''
import json, sys, threading, time
sys.path.insert(0, %(repo)r)
import src.backup.merge as M
from src.backup import runlog, swap_wait
from src.backup.artifact import read_artifact
from src.backup.merge import run_restore
from src.database.corpus_lease import corpus_lease
from src.database.models import Article
from src.database.session import init_db, session_scope
from src.database.writer import write_lock

mode, artifact, passphrase = sys.argv[1], sys.argv[2], sys.argv[3]
hold_s = float(sys.argv[4])
init_db()
T0 = []
real = time.monotonic
M._swap_clock = lambda: real() + (max(0.0, real() - T0[0]) * 10800.0 if T0 else 0.0)  # three simulated hours per real second
journal, seen, stopped, pressed = [], [], [], []
runlog.milestone = lambda ev, **kw: journal.append(dict(kw, ev=ev))
held = threading.Event()

def holder():
    if mode == "gate":
        with write_lock():
            held.set()
            time.sleep(hold_s)
    else:
        with corpus_lease("row833-batch"):
            held.set()
            time.sleep(hold_s)

def sample():
    while True:
        seen.append(swap_wait.wait_state())
        time.sleep(0.05)

def stop_later():
    time.sleep(2.5)
    pressed.append(real())
    stopped.append(True)

def on_stage(name):
    if name == "swap":
        threading.Thread(target=holder, name="oo-row833-long-writer", daemon=True).start()
        held.wait(10)
        T0.append(real())
        if mode == "lease-pinned":
            # a reader keeps the log pinned for two simulated hours after the lease is let go: what names no holder
            import src.scheduler.hygiene as H
            real_ckpt, first = H.checkpoint_wal, []
            def ckpt(force=False):
                if not first:
                    first.append(M._swap_clock())
                if M._swap_clock() - first[0] < 7200.0:
                    return {"busy": 1, "log_frames": 9, "checkpointed_frames": 2}
                return real_ckpt(force=force)
            H.checkpoint_wal = ckpt
        threading.Thread(target=sample, daemon=True).start()
        if mode.endswith("-stop"):
            threading.Thread(target=stop_later, daemon=True).start()

staged = read_artifact(open(artifact, "rb").read(), passphrase=passphrase)
refused = None
report = {}
try:
    report = run_restore(staged, commit=True, reindex_imported=False, exclusive=True, stage_progress_cb=on_stage,
                         should_stop=lambda: bool(stopped))
except M.RestoreRefused as exc:
    refused = str(exc)
except M.RestoreAborted as exc:
    refused = "aborted: " + str(exc)
ended = real()
with session_scope() as s:
    imported = s.query(Article).filter(Article.canonical_url == "https://wire.example/B").count()
holders = sorted({l for s in seen if s for l in (s.get("holder_labels") or [])})
raw_in_status = any("row833" in json.dumps(s) for s in seen if s)
print(json.dumps({"committed": report.get("committed"), "imported": imported, "refused": refused,
                  "journal": [j for j in journal if j["ev"].startswith("swap_wait")], "holders": holders,
                  "shown": len([s for s in seen if s]), "raw_in_status": raw_in_status, "stop_took_s": (ended - pressed[0]) if pressed else None}), flush=True)
'''


def _scenario(tmp_path: Path, mode: str, hold_s: float, **env: str) -> dict:
    from tests.test_swap_keeps_finished_import_row819 import _env

    helper = str(_REPO / "tests" / "torture_helper.py")
    src_dir, data = tmp_path / "src", tmp_path / "data"
    src_dir.mkdir()
    data.mkdir()
    art = tmp_path / "incoming.oobak.ooenc"
    build = subprocess.run(
        [sys.executable, helper, "build", "B", "--artifact", str(art), "--passphrase", "row833-pw"],
        capture_output=True, text=True, env=_env(src_dir), timeout=300,
    )
    assert build.returncode == 0, build.stderr[-2000:]
    seed = subprocess.run([sys.executable, helper, "build", "A"], capture_output=True, text=True, env=_env(data), timeout=300)
    assert seed.returncode == 0, seed.stderr[-2000:]
    script = tmp_path / "scenario.py"
    script.write_text(_SCRIPT % {"repo": str(_REPO)}, encoding="utf-8")
    run = subprocess.run(
        [sys.executable, str(script), mode, str(art), "row833-pw", str(hold_s)],
        capture_output=True, text=True, env={**_env(data), **env}, timeout=300,
    )
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="the subprocess store harness is POSIX-shaped")


@_POSIX
@pytest.mark.parametrize("mode", ["lease", "gate"])
def test_the_swap_waits_past_the_old_six_hours_for_a_named_holder_and_lands_when_it_lets_go(tmp_path, mode):
    """Four real seconds, twelve simulated hours: the old code refused at six. The import lands, the dialog named the holder for the
    wait, and the journal has its numeric lines."""
    out = _scenario(tmp_path, mode, 4.0, OO_SWAP_PATIENCE_S="")
    assert out["refused"] is None and out["committed"] is True and out["imported"] == 1, out
    end = [j for j in out["journal"] if j["ev"] == "swap_wait_end"]
    assert end and end[0]["waited_s"] > 6 * _HOURS, f"anti-vacuity: the wait passed the old six hours: {out}"
    lines = [j for j in out["journal"] if j["ev"] == "swap_wait"]
    assert len(lines) >= 2 and all(isinstance(j["waited_s"], float | int) for j in lines), out
    expected = "row833-batch" if mode == "lease" else "oo-row833-long-writer"
    assert any(j["holder"] == expected for j in lines), out
    # the dialog names a holder only by a job label the app already shows; these test holders have none, so their raw names stay
    # in the run journal only and the status carries the approved sentence's wait alone
    assert out["holders"] == [] and out["raw_in_status"] is False and out["shown"] > 0, out


@_POSIX
def test_after_twelve_hours_on_a_named_lease_a_pinned_log_gets_the_ordinary_bound_again(tmp_path):
    """Second read (A), through ``run_restore``: twelve simulated hours on a lease, then a log pinned for two hours (nobody holds the
    gate). The checkpoint got the 60 s left of a bound computed before the wait and the finished import was refused; it now gets the
    ordinary bound counted from the end of the named wait, and lands."""
    out = _scenario(tmp_path, "lease-pinned", 4.0, OO_SWAP_PATIENCE_S="")
    assert out["refused"] is None and out["committed"] is True and out["imported"] == 1, out


@_POSIX
@pytest.mark.parametrize("mode", ["lease-stop", "gate-stop"])
def test_a_stop_during_the_wait_aborts_cleanly_with_nothing_written(tmp_path, mode):
    """Stop pressed seven and a half simulated hours into a wait for a holder that would hold for days: the restore ends as a Stop
    ends it today (``RestoreAborted`` at the swap's abort point, the corpus unchanged), within a second or two of the press."""
    out = _scenario(tmp_path, mode, 60.0, OO_SWAP_PATIENCE_S="")
    assert out["refused"] and out["refused"].startswith("aborted: stopped before 'swap'"), out
    assert out["imported"] == 0 and out["committed"] is None, out
    assert out["stop_took_s"] is not None and out["stop_took_s"] < 2.0, out


@_POSIX
def test_the_operators_bound_still_refuses_the_swap_as_before(tmp_path):
    """``OO_SWAP_PATIENCE_S`` set (one hour, a third of a real second here): refused with the barrier's words, nothing written."""
    out = _scenario(tmp_path, "lease", 6.0, OO_SWAP_PATIENCE_S="3600")
    assert out["refused"] and "row833-batch" in out["refused"] and "nothing was written to your corpus" in out["refused"], out
    assert out["imported"] == 0 and out["committed"] is None, out


def test_reading_the_patience_never_breaks_importing_the_module():
    out = subprocess.run(
        [sys.executable, "-c", "import src.backup.merge as m; print(m._SWAP_PATIENCE_S, m._bounded_patience_s())"],
        capture_output=True, text=True, timeout=120, cwd=str(_REPO),
        env={**os.environ, "PYTHONPATH": str(_REPO), "OO_SWAP_PATIENCE_S": "0"},
    )
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.split() == ["None", "21600.0"]
