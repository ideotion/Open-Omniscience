"""
Regression test — WAL/checkpoint starvation under a long-lived shared session.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Diagnosed root cause (docs/design/AUTONOMOUS_SESSION_BRIEF_2026-07-26_
HARDWARE_DIAGNOSTICS_COMPARISON.md §1 "WAL/checkpoint starvation";
docs/design/AUTONOMOUS_SESSION_BRIEF_2026-07-26_EXECUTION_PLAN.md Phase 3,
PR-D (W1)): ``src/briefing/registry.py``'s ``run_all()`` runs every
registered producer on ONE shared session, and before PR-D nothing in its
loop committed or closed that session between producers. A read taken by
any producer therefore kept a WAL read snapshot pinned for
``run_all()``'s ENTIRE duration — so ``PRAGMA wal_checkpoint(TRUNCATE)`` can
never reclaim space while it runs, no matter how many times it is
attempted, and the ``-wal`` file grows without bound past
``journal_size_limit`` in the meantime. PR-D (c008e0347, 2026-07-27) added the
commit between producers (``_release_transaction`` in
``src/briefing/registry.py``); this test now guards that fix.

This mirrors the SAME field-diagnosed mechanism the brief names for
``src/analytics/columnar.py``'s ``build_keyword_daily`` (a ``session.
execute(SELECT ...)`` held open across a ``fetchmany`` loop while the WAL
keeps growing from ongoing writes) — but ``columnar.py`` needs a live
``duckdb`` connection to even call, and ``duckdb`` is unavailable in this
sandbox (``ModuleNotFoundError: No module named 'duckdb'``, the project's
own documented "columnar/duckdb paths are CI-only" pattern). ``run_all()``
is the SAME class of long-lived-shared-session reader — explicitly named as
one of PR-D's own three fix targets ("commit-between-producers … changes
atomicity") — and is fully reproducible here without duckdb, so this test
drives it directly instead of a synthetic stand-in.

WHAT IT PROVES, and what a red run means. Without a commit between
producers, EVERY checkpoint attempted while ``run_all()`` executes reports
``busy=1`` (the shared session's read snapshot is pinned for the whole
pass), so a checkpoint attempted mid-pass never once succeeds; that was the
code before PR-D, where this test failed. It asserts the FIXED guarantee:
at least one checkpoint attempted during a ``run_all()`` pass succeeds.
PR-D's commit between producers is on main and the test passes there, so a
red run means that commit was removed or stopped ending the read snapshot,
not that the fix was never made. (The test's name describes the defect it
was written to catch, kept so its history and the CI cost table stay
linked.)

Why the window is WRITE-GATED, not time-boxed
---------------------------------------------
The reader's window closes once the writer has committed ``_TARGET_WRITES``
times — it is NOT a fixed wall-clock duration. This matters because the two
assertions below are in direct tension:

* (b), the discriminating guard, proves checkpoints now SUCCEED mid-pass;
* a successful checkpoint TRUNCATES the ``-wal`` to 0 bytes;
* so (a), the "the WAL really did grow" precondition, gets harder to
  satisfy exactly as the fix works better.

Originally the window was ``12 x 0.1s`` of wall clock, which made how much
WAL accumulated depend entirely on how many writes a given runner happened
to fit into that fixed time. Three CI lanes failed on this — Linux
core-only at 815,792 B, macOS at 1,087,712 B and 1,631,552 B, all under the
2 MiB bar — while the same code passed locally, purely because the local
writer was faster. Gating on writes observed makes the accumulated volume
deterministic (``_TARGET_WRITES x _WRITER_BLOB_BYTES``); a slow machine
simply takes longer, and ``_WINDOW_CAP_S`` fails loudly rather than
silently measuring less. Measured constant at ~5.2 MB across a 150x
writer-speed sweep, against a 2.1 MB bar.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from src.briefing import registry
from src.monitoring.storage import storage_composition
from src.scheduler import hygiene
from src.scheduler.hygiene import checkpoint_wal
from tests._app_engine import app_sqlite_engine

_JOURNAL_SIZE_LIMIT_MB = 1
_JOURNAL_SIZE_LIMIT_BYTES = _JOURNAL_SIZE_LIMIT_MB * 1024 * 1024
_WRITER_BLOB_BYTES = 1024 * 1024  # per-write payload. 2 MiB was tried and
# REJECTED: it clears (a) more easily but starves the checkpointer (measured
# 0/8 successful attempts at one speed), which would break assertion (b) -- the
# discriminating one. 1 MiB satisfies both, so this is NOT the lever to reach
# for when (a) comes up short; _TARGET_WRITES below is.
# The in-scan release throttle (registry._WAL_GUARD_MIN_RELEASE_INTERVAL_S)
# is 30 s in production, sized for a scan that "can run for MINUTES" so that
# such a scan gets several release windows. THIS scan is compressed to a few
# seconds, so at 30 s every release after the unconditional first one
# (``_last_release_mono is None``) is throttled out and the whole assertion
# below hangs on whether a checkpoint attempt happens to land inside that ONE
# momentary window -- thread-scheduling luck.
#
# Measured here on a 4-core box under 3x CPU oversubscription (which is what a
# shared runner executing two full suites concurrently looks like): 6 passes /
# 4 failures in 10 at the production 30 s, and the failure reproduced on CI as
# a red pull_request lane while the push lane passed on the IDENTICAL commit.
#
# This is the same defect, and the same fix, already shipped for the sibling
# round in tests/test_wal_starvation_soak.py (see its _TEST_RELEASE_INTERVAL_S
# block). Compressing the throttle to match the compressed scan CANNOT weaken
# the assertion: an unpatched build releases ZERO times at ANY interval.
# Production's 30 s is untouched.
_TEST_RELEASE_INTERVAL_S = 0.05
# ...and the floor that stops a silent regression to the single-window shape
# if the monkeypatch below is ever dropped: asserted, never assumed. Without
# the compression this scan produces exactly 1 in-scan release.
_MIN_IN_SCAN_RELEASES = 3

# ...and the COMPANION floor, on the other quantity assertion (b) samples
# (added 2026-09-09 from a Linux core-only CI failure reporting exactly ONE
# in-window attempt). The window closes on WRITES, which makes the WAL volume
# runner-speed-independent -- but it left the CHECKPOINT sample count entirely
# at the mercy of thread scheduling, and assertion (b) needs several attempts
# to mean anything: releases happen at most every _TEST_RELEASE_INTERVAL_S, so
# a lone attempt can legitimately miss every one of them and report busy=1 on
# FIXED code. The test's own comments had already been round this loop once,
# cutting the checkpointer's sleep 0.05 -> 0.02 because "at 0.05s left only 2
# attempts"; a loaded runner then produced 1. Twice the release floor, so an
# attempt cannot miss every release window by scheduling luck alone. The window
# now waits for this many samples the same way it waits for writes, and falls
# short LOUDLY rather than letting (b) become the coin flip the release-floor
# assertion above already warns about.
_MIN_CKPT_ATTEMPTS_IN_WINDOW = 2 * _MIN_IN_SCAN_RELEASES

_TARGET_WRITES = 12  # the reader's window closes once the writer has committed
# this many times -- NOT after a fixed wall-clock duration. This is what makes
# assertion (a) runner-speed-INDEPENDENT; see the "why the window is
# write-gated" section of the module docstring.
#
# WHY 12 AND NOT 4 (macOS observation lane, 2026-08-02). At 4 this test failed
# on macOS with 2,006,504 bytes against a 2,097,152 bar -- 96% of the way there,
# i.e. calibrated so tightly that a platform yielding slightly less measured
# growth per commit tips it over. It is not runner SPEED (the window is
# write-gated precisely so speed cannot matter); macOS simply accounts ~45% of
# the cumulative growth per commit that the Linux runners do. Measured here,
# same box, same commit:
#
#     writes:   4        8        12        16
#     growth:   4.46 MB  9.33 MB  13.06 MB  16.91 MB   (Linux)
#     ratio:    2.13x    4.45x    6.23x     8.06x      (of the 2 MiB bar)
#     window:   0.22s    0.55s    0.85s     1.05s
#
# Scaling macOS's observed 0.50 MB/commit, 12 writes puts it at ~2.8x -- back to
# the ~2.5x margin this file was designed around, on the WEAKEST platform seen
# rather than the strongest. The assertion THRESHOLD is deliberately untouched:
# more writes is more WAL pressure, so this strengthens the reproduction rather
# than lowering the bar it has to clear. It also helps assertion (b), whose own
# failure message names raising _TARGET_WRITES as the remedy for a window too
# short to observe a checkpoint attempt in. Cost is under a second either way,
# nowhere near _WINDOW_CAP_S.
_HANDSHAKE_CAP_S = 1.0  # the longest one release waits for a successful
# checkpoint attempt started after it (see the release handshake in the test).
# Far above an attempt's 50 ms busy timeout. Each in-scan release can spend up to
# this long inside the producer's window, so a starved checkpointer (or a release
# that no longer frees the read-mark) shows up as the window-cap assertion or as
# assertion (b), never as a silent pass.
_WINDOW_CAP_S = 30.0  # safety cap so a hung/failing writer can never hang the
# suite. Exceeding it fails LOUDLY below rather than silently measuring less.
_SEED_ROWS = 200  # empirically: enough that the fetchmany() scan below never
# exhausts mid-run (a short seed lets the reader's cursor finish naturally
# and release its snapshot early, defeating the reproduction — verified
# while designing this test: 20 seed rows let SOME mid-pass checkpoints
# through non-deterministically; 200 reproduces 100% of the time).


def _wal_engine(tmp_path, name="wal_starve.db", seed_rows=_SEED_ROWS):
    """A REAL file-backed WAL database, isolated from the shared store.

    Opened through ``tests/_app_engine.py::app_sqlite_engine``, which wires the app's OWN connect-time
    pragmas (``src.database.session._sqlite_pragmas``), so ``journal_size_limit`` honours
    ``OO_WAL_SIZE_LIMIT_MB`` and growth "past N times" that limit is worth asserting.
    """
    db = tmp_path / name
    eng = app_sqlite_engine(db, future=True)
    with eng.connect() as c:
        c.exec_driver_sql("CREATE TABLE t(x)")
        for _ in range(seed_rows):
            c.exec_driver_sql("INSERT INTO t VALUES (randomblob(4096))")
        c.commit()
    return eng, db


def _fresh_cadence(monkeypatch):
    """Reset the module's min-interval memory so each test decides for itself."""
    monkeypatch.setattr(hygiene, "_LAST_CKPT_MONO", None)


def test_run_all_starves_every_checkpoint_for_its_whole_duration(tmp_path, monkeypatch):
    """
    Reproduces the diagnosed WAL-checkpoint-starvation mechanism through the
    REAL ``src.briefing.registry.run_all()`` code path (one of PR-D's named
    fix targets), with a small ``journal_size_limit`` so growth past it is
    fast to observe.

    A generator-shaped producer mimics ``build_keyword_daily``: it calls
    ``session.execute(SELECT ...)`` ONCE and holds the resulting cursor open
    across a ``fetchmany()`` loop (simulating a slow multi-minute scan,
    scaled down for a fast test). A second thread does many small commits on
    a SEPARATE connection throughout the run (simulating ongoing article
    ingest — this is what actually grows the WAL). A third thread repeatedly
    attempts a checkpoint, standing in for the project's real ~300 s cadence
    at a scale where the RATIO of attempts landing during the open reader is
    observable in a fast test.

    The producer advances ONE ``fetchmany()`` per write it observes, so the
    window is bounded by WRITES rather than wall clock — see the module
    docstring's "why the window is write-gated" section for the three CI
    failures that motivated it. A fourth thread samples the ``-wal`` to
    accumulate its total GROWTH, which a mid-window truncation cannot erase.
    """
    monkeypatch.setenv("OO_WAL_SIZE_LIMIT_MB", str(_JOURNAL_SIZE_LIMIT_MB))
    _fresh_cadence(monkeypatch)
    eng, db = _wal_engine(tmp_path)
    wal_path = Path(str(db) + "-wal")

    # Isolate the module-global producer registry for this test only (other
    # tests / production import-time registrations must never run here, and
    # monkeypatch restores the real registry when this test ends).
    monkeypatch.setattr(registry, "_REGISTRY", [])

    # See _TEST_RELEASE_INTERVAL_S: give this compressed scan the several
    # in-scan release windows the production constant was sized to produce.
    monkeypatch.setattr(
        registry, "_WAL_GUARD_MIN_RELEASE_INTERVAL_S", _TEST_RELEASE_INTERVAL_S
    )
    # Count the releases rather than trusting that the patch above took effect
    # (a module-global lookup at call time -- if the wrapper is ever changed to
    # bind the constant at import, this counter is what notices).
    releases: list[float] = []
    _real_release = registry._release_transaction

    # THE RELEASE HANDSHAKE (docket row 1011, 2026-12-10). A release opens a
    # window that lasts only until the producer's next fetchmany() re-opens the
    # cursor -- a few milliseconds. Whether a checkpoint attempt happened to
    # land inside one was left to thread scheduling: on a loaded Windows shard
    # (timer granularity ~15.6 ms against this file's 0.02 s sleeps) every
    # attempt missed every window twice running -- 6/6 and then 16/16 busy on
    # FIXED code (run 48552274082) -- while the same file passed alone and in
    # main's own full shard. So each release now waits, bounded by
    # _HANDSHAKE_CAP_S, until a checkpoint attempt that STARTED after it has
    # finished, with the writer paused meanwhile so the attempt meets neither
    # a reader nor a writer. This cannot make unpatched code pass: with the
    # in-scan release gone there is no release inside the producer's window to
    # wait on (the between-producer one comes after window_close_mono), so
    # every in-window attempt still meets the pinned snapshot.
    handshake = threading.Event()

    def _counting_release(session):
        out = _real_release(session)
        released_at = time.monotonic()
        releases.append(released_at)
        handshake.set()
        try:
            deadline = released_at + _HANDSHAKE_CAP_S
            while time.monotonic() < deadline:
                # Wait for a SUCCESSFUL one: a writer that checked the event
                # just before it was set can still commit during the first
                # attempt. Unpatched code never gets one and runs to the cap.
                if any(
                    rec["_start"] >= released_at and rec["busy"] == 0
                    for rec in list(ckpt_results)
                ):
                    break
                time.sleep(0.002)
        finally:
            handshake.clear()
        return out

    monkeypatch.setattr(registry, "_release_transaction", _counting_release)

    # Signalled once per committed write, so the reader below can gate its
    # window on WRITES OBSERVED rather than on wall-clock time.
    write_ticks = threading.Semaphore(0)
    writes_committed = 0
    window_timed_out = False
    timeout_unmet = ""
    timeout_detail = ""
    window_open_mono = 0.0
    window_close_mono = 0.0

    def _slow_scan_producer(session):
        # Mimics build_keyword_daily's shape exactly: ONE session.execute()
        # SELECT, held open across a fetchmany() loop -- the SAME cursor
        # stays alive (unfetched rows remaining) for the whole simulated
        # scan, never dereferenced until it completes.
        #
        # One fetchmany() per OBSERVED WRITE, instead of a fixed iteration
        # count with a fixed sleep. See the module docstring: this is what
        # decouples how much WAL accumulates from how fast the runner is.
        nonlocal window_timed_out, window_open_mono, window_close_mono
        nonlocal timeout_unmet, timeout_detail
        result = session.execute(text("SELECT x FROM t"))
        window_open_mono = time.monotonic()
        deadline = window_open_mono + _WINDOW_CAP_S
        seen = 0
        # Attempts already recorded before the window opened do not count
        # toward the sample floor -- only ones made while this cursor is held.
        ckpt_at_open = len(ckpt_results)
        while True:
            if time.monotonic() > deadline:
                window_timed_out = True
                # WHICH gate was still unmet, recorded here because the caller
                # cannot reconstruct it: the window now waits on two conditions,
                # and blaming the writer for a sample-count timeout produced a
                # self-contradictory message ("before the writer committed 12
                # times (only 33 landed)") the first time this was tried.
                timeout_unmet = (
                    ("writes" if seen < _TARGET_WRITES else "")
                    + ("+" if seen < _TARGET_WRITES and
                       len(ckpt_results) - ckpt_at_open < _MIN_CKPT_ATTEMPTS_IN_WINDOW
                       else "")
                    + ("checkpoint samples"
                       if len(ckpt_results) - ckpt_at_open < _MIN_CKPT_ATTEMPTS_IN_WINDOW
                       else "")
                )
                timeout_detail = (
                    f"{seen}/{_TARGET_WRITES} writes observed, "
                    f"{len(ckpt_results) - ckpt_at_open}/"
                    f"{_MIN_CKPT_ATTEMPTS_IN_WINDOW} in-window checkpoint attempts"
                )
                break
            enough_writes = seen >= _TARGET_WRITES
            enough_samples = (
                len(ckpt_results) - ckpt_at_open >= _MIN_CKPT_ATTEMPTS_IN_WINDOW
            )
            if enough_writes and enough_samples:
                break
            if enough_writes:
                # WAL volume is already fixed at _TARGET_WRITES fetchmany rounds;
                # consuming more write ticks here would re-couple it to runner
                # speed, which is the whole thing the write gate prevents. So
                # hold the cursor open and wait ONLY for checkpoint samples.
                time.sleep(0.005)
                continue
            if not write_ticks.acquire(timeout=0.25):
                continue  # writer is slow -- keep the cursor open and wait
            seen += 1
            chunk = result.fetchmany(3)
            if not chunk:
                break  # cursor exhausted (cannot happen: _SEED_ROWS >> reads)
        # Stamped BEFORE returning, i.e. while the cursor is still open. Any
        # checkpoint attempt after this instant is OUTSIDE the window under
        # test -- run_all() releases the snapshot on the way out, so a late
        # attempt succeeds even on unpatched code and would make assertion
        # (b) pass spuriously. Measured: that race made the unpatched run
        # pass 1 time in 3 before this filter existed.
        window_close_mono = time.monotonic()
        return []

    registry.register("fake_slow_scan_producer", _slow_scan_producer)

    # Writer thread: many small commits on a SEPARATE connection throughout
    # run_all()'s execution (simulating ongoing article ingest).
    stop_writer = threading.Event()
    write_errors: list[str] = []

    def _writer():
        nonlocal writes_committed
        while not stop_writer.is_set():
            if handshake.is_set():
                # A release is waiting for a checkpoint attempt: stay out of
                # its way (see the release handshake above). WAL volume is
                # unchanged -- the producer's window is gated on writes.
                time.sleep(0.002)
                continue
            try:
                with eng.connect() as c:
                    c.exec_driver_sql(f"INSERT INTO t VALUES (randomblob({_WRITER_BLOB_BYTES}))")
                    c.commit()
                writes_committed += 1
                write_ticks.release()
            except Exception as exc:  # noqa: BLE001 - captured, asserted below
                write_errors.append(str(exc))
            time.sleep(0.02)

    writer_thread = threading.Thread(target=_writer)
    writer_thread.start()

    # Checkpointer thread: periodically attempts a checkpoint -- roughly the
    # project's real ~300 s cadence, scaled to a fast interval so the ratio
    # of attempts landing during the open reader is observable here.
    stop_checkpointer = threading.Event()
    ckpt_results: list[dict] = []

    def _checkpointer():
        while not stop_checkpointer.is_set():
            started = time.monotonic()
            rec = checkpoint_wal(engine=eng, force=True, busy_timeout_ms=50)
            if rec is not None:
                ckpt_results.append({**rec, "_start": started, "_mono": time.monotonic()})
            # 0.02s, not 0.05s: on a FAST runner the write-gated window can be
            # ~0.1s, which at 0.05s left only 2 attempts. This raises the
            # sample count without coupling WAL VOLUME to wall clock (that
            # stays write-gated) -- the checkpointer just needs enough tries.
            time.sleep(0.02)

    checkpointer_thread = threading.Thread(target=_checkpointer)
    checkpointer_thread.start()

    # Sampler thread: track CUMULATIVE WAL growth across the window -- the sum
    # of every positive size delta, so a truncation subtracts nothing.
    #
    # WHY CUMULATIVE AND NOT A TRAILING stat(), NOR EVEN A PEAK (root-caused
    # 2026-07-28 from three CI failures): a SUCCESSFUL checkpoint TRUNCATES
    # the -wal to 0 bytes (empirically confirmed by sampling right after each
    # busy=0 attempt). Once PR-D's fix landed, checkpoints DO succeed
    # mid-window -- that is exactly what assertion (b) proves -- so:
    #
    #   * a trailing stat() measures only what the writer re-accumulated
    #     since the LAST truncation. Observed in CI: 815,792 B (Linux
    #     core-only), 1,087,712 B and 1,631,552 B (macOS) -- all under the
    #     2 MiB bar, for reasons unrelated to the behaviour under test.
    #   * a tracked PEAK is better but STILL insufficient: measured here
    #     across a writer-speed sweep, the peak plateaus at 2,010,592 B once
    #     the writer is slow enough that only two writes land between
    #     truncations -- just UNDER the 2,097,152 B bar. A peak-only fix
    #     would have kept this lane red.
    #
    # Assertions (a) and (b) are in direct TENSION: the better the fix works,
    # the more the WAL is reclaimed, and the harder an instantaneous-size
    # assertion is to satisfy. Cumulative growth removes that tension --
    # truncation cannot erase it -- so (a) becomes a genuine, fix-INVARIANT
    # precondition ("the scenario really did put the WAL under sustained
    # pressure") while (b) stays the discriminating regression guard.
    wal_growth_bytes = 0

    def _sample_wal_growth():
        nonlocal wal_growth_bytes
        previous = 0
        while not stop_checkpointer.is_set():
            try:
                current = wal_path.stat().st_size if wal_path.exists() else 0
            except OSError:  # raced a truncation/unlink -- treat as 0, never crash
                current = 0
            if current > previous:
                wal_growth_bytes += current - previous
            previous = current
            time.sleep(0.005)

    sampler_thread = threading.Thread(target=_sample_wal_growth)
    sampler_thread.start()

    # Drive the REAL registry.run_all() -- its shared, never-committed
    # session is exactly the mechanism named in the brief.
    Session = sessionmaker(bind=eng, future=True)
    reader_session = Session()
    try:
        registry.run_all(reader_session)
    finally:
        stop_writer.set()
        stop_checkpointer.set()
        writer_thread.join(5.0)
        checkpointer_thread.join(5.0)
        sampler_thread.join(5.0)
        reader_session.close()

    assert not write_errors, f"writer thread hit unexpected errors: {write_errors}"
    assert not window_timed_out, (
        f"the reader's window hit its {_WINDOW_CAP_S}s safety cap with "
        f"{timeout_unmet} still unmet ({timeout_detail}; {writes_committed} writes "
        "committed overall) -- the runner is far slower than any measured here, "
        "the writer thread is wedged, or the checkpointer thread is being starved "
        "of scheduling. Failing loudly rather than silently measuring a shorter "
        "window."
    )
    assert len(ckpt_results) > 0, (
        "no checkpoint attempts landed during run_all()'s window -- widen "
        "the simulated scan (raise _TARGET_WRITES) so the ratio is observable"
    )

    # (a) PRECONDITION: the WAL genuinely accumulated past 2x
    # journal_size_limit while the simulated reader held its read open --
    # proving this reproduces real sustained pressure, not a trivial edge
    # case. Asserted against CUMULATIVE growth, never an instantaneous size:
    # see _sample_wal_growth above for why both a trailing stat() and a
    # tracked peak raced the fix's own truncations.
    #
    # Measured stability of this figure across a 150x writer-speed sweep
    # (0.02s -> 3.0s per write), which is what makes it runner-independent:
    #   trailing stat(): 1,062,992 -> 0          (fails below ~0.5s/write)
    #   tracked peak:    2,125,952 -> 2,010,592  (fails below ~1.0s/write)
    #   cumulative:      5,203,688 -> 5,203,688  (constant; ~2.5x the bar)
    assert wal_growth_bytes > 2 * _JOURNAL_SIZE_LIMIT_BYTES, (
        f"expected the WAL to accumulate more than 2x the "
        f"{_JOURNAL_SIZE_LIMIT_BYTES}-byte journal_size_limit while "
        f"run_all()'s shared session held its read open; total growth was "
        f"only {wal_growth_bytes} bytes across {writes_committed} writes -- "
        "the starvation scenario did not reproduce (raise _TARGET_WRITES or "
        "_WRITER_BLOB_BYTES)"
    )

    # Cross-check via the app's own diagnostic (storage_composition, the
    # WAL-visibility surface S3 §Phase-A shipped for operators): the operator
    # surface genuinely reports the WAL. NOT asserted against a size
    # threshold -- this runs AFTER the window, by which point a successful
    # checkpoint may legitimately have truncated the file to 0, so any
    # threshold here would race the very fix under test (the same defect
    # assertion (a) above was fixed for).
    diag_session = Session()
    try:
        composition = storage_composition(diag_session)
    finally:
        diag_session.close()
    assert isinstance(composition.get("wal_bytes"), int), (
        "storage_composition must surface wal_bytes for operators"
    )

    # (b) THE REGRESSION (the discriminating assertion): with NO commit
    # anywhere in run_all()'s producer loop (the code before PR-D), the FIRST
    # producer's read pins the WAL snapshot for the WHOLE pass -- so *every*
    # checkpoint attempted while run_all() is still running reports busy=1,
    # never once succeeding. PR-D's commit between producers (on main since
    # 2026-07-27) opens a genuine transaction boundary mid-pass, so at least
    # one checkpoint attempted during the window succeeds.
    #
    # Restricted to attempts that landed STRICTLY INSIDE the producer's
    # held-cursor window. run_all() releases the read snapshot on its way out
    # (the between-producer commit, and the WAL-guard context's exit cleanup),
    # so an attempt landing in the gap between run_all() returning and the
    # checkpointer thread observing its stop flag succeeds even on UNPATCHED
    # code. Measured before this filter existed: the unpatched run passed 1
    # time in 3 on that race alone -- i.e. the guard silently stopped
    # discriminating a third of the time.
    # ANTI-VACUITY: prove the compression above actually took effect, BEFORE
    # the discriminating assertion (b) below runs. A dropped monkeypatch
    # reddens HERE, by name, instead of turning the round back into a lottery
    # that fails somewhere else one run in three.
    #
    # MEASURED on this box, 3 runs per condition, deterministic every time --
    # in-scan releases (total releases in brackets). These figures PREDATE the
    # release handshake (row 1011): each handshake now outlasts the 0.05 s
    # interval, so nearly every fetchmany() releases on fixed code and the
    # passing count is higher; the two failing rows are unchanged:
    #
    #     compressed, as shipped:                6  (8)   -> passes
    #     compression dropped (monkeypatch gone): 1  (3)   -> fires
    #     in-scan release removed from registry: 0  (2)   -> fires
    #
    # so the floor sits between the passing population and BOTH failing ones,
    # with 2x margin above. Note the second and third rows: this floor CANNOT
    # tell those two causes apart, so its message must name both. Blaming the
    # test's own throttle when the production mechanism is what regressed
    # would send a reader hunting the wrong defect -- and that regression is
    # the entire reason this file exists.
    in_scan_releases = [t for t in releases if window_open_mono <= t <= window_close_mono]
    assert len(in_scan_releases) >= _MIN_IN_SCAN_RELEASES, (
        f"only {len(in_scan_releases)} in-scan release(s) landed inside the "
        f"producer's window ({len(releases)} total) -- expected at least "
        f"{_MIN_IN_SCAN_RELEASES}. TWO causes produce this and the count "
        "cannot tell them apart, so check BOTH: (1) the production fix is "
        "gone or weakened -- _WalGuardResult.fetchmany no longer releases "
        "mid-scan, which is the very regression this file exists to catch "
        "(measured: 0 in-scan, 2 total); or (2) this test's own "
        "release-interval compression did not take effect -- the monkeypatch "
        "above was dropped, or _WalGuardResult now binds the constant at "
        "import instead of reading it per call (measured: 1 in-scan, 3 "
        "total), which would leave assertion (b) below a coin flip rather "
        "than a guard. See _TEST_RELEASE_INTERVAL_S."
    )

    in_window = [
        rec for rec in ckpt_results
        if window_open_mono <= rec["_mono"] <= window_close_mono
    ]
    assert in_window, (
        f"no checkpoint attempt landed inside the producer's held-cursor "
        f"window ({window_close_mono - window_open_mono:.3f}s, "
        f"{len(ckpt_results)} attempts total) -- the window is too short to "
        "observe anything; raise _TARGET_WRITES."
    )
    assert len(in_window) >= _MIN_CKPT_ATTEMPTS_IN_WINDOW, (
        f"only {len(in_window)} checkpoint attempt(s) landed inside the "
        f"{window_close_mono - window_open_mono:.3f}s window, below the floor of "
        f"{_MIN_CKPT_ATTEMPTS_IN_WINDOW}. The window is now gated on this count, "
        "so reaching here means _WINDOW_CAP_S expired first -- the checkpointer "
        "thread is being starved of scheduling. Assertion (b) below is NOT "
        "meaningful at this sample size (releases happen every "
        f"{_TEST_RELEASE_INTERVAL_S}s, so a lone attempt can miss all of them on "
        "FIXED code), so this fails as an honest 'could not measure' rather than "
        "reporting a starvation regression that was never observed."
    )
    assert any(rec["busy"] == 0 for rec in in_window), (
        f"every one of the {len(in_window)} checkpoint attempts made while "
        "run_all()'s producer held its cursor open reported busy=1 (none "
        "ever succeeded) -- run_all()'s shared session, never committed "
        "between producers, starves the checkpoint for its ENTIRE duration. "
        "This is the diagnosed root cause (PR-D / W1): fix run_all() to "
        "commit between producers so a checkpoint attempted mid-pass can "
        "eventually succeed."
    )

    eng.dispose()
