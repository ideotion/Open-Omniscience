"""Row 819: the swap never throws a finished import away because a writer is busy, and the Wikipedia lane stands aside.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Two field findings, on synthetic stores here:

1. An import that had merged for hours was refused at the swap and its working copy deleted, because the checkpoint before the swap
   waited 30 s for the write gate (``OO_CKPT_GATE_TIMEOUT_S``) and one commit of a background writer held it for 20 to 107 minutes.
   ``_checkpoint_before_swap`` now tries again, with pauses, for the swap's whole patience, and a Stop still ends the wait at once.
2. The Wikipedia lane kept writing to the LIVE corpus while an import ran. The swap puts the merged copy in place of the live file,
   so those writes were lost (the end-to-end test below shows that any write after the copy is), while the lane's own file said the
   pages were stored. The lane's drain now waits while an import holds the machine, holds a corpus lease while it writes, and the
   import waits for leased batches before it takes its copy.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from src.backup import merge
from src.database.corpus_lease import active_leases, corpus_lease
from src.database.writer import WriteGateBusy, write_lock
from tests.test_wiki_runner import _filled_adapter, _runner, lane  # noqa: F401 - ``lane`` is a fixture used by name

_REPO = Path(__file__).resolve().parents[1]
_GUARD_S = 20.0


# --------------------------------------------------------------------------- #
#  1. The checkpoint before the swap waits out a writer instead of giving up
# --------------------------------------------------------------------------- #
def _gate_bounded_checkpoint(try_s: float):
    """A stand-in for ``checkpoint_wal(force=True)`` with the real gate and a short bound per try: a folded log when it gets the gate,
    the real ``{"skipped": "gate busy"}`` answer when it does not (the shape ``hygiene.checkpoint_wal`` returns)."""
    tries: list[float] = []

    def checkpoint(force=False):
        tries.append(time.monotonic())
        try:
            with write_lock(timeout=try_s):
                return {"busy": 0, "log_frames": 3, "checkpointed_frames": 3}
        except WriteGateBusy:
            return {"skipped": "gate busy", "detail": "WriteGateBusy", "waited_s": try_s}

    return checkpoint, tries


def _hold_gate_for(seconds: float) -> tuple[threading.Thread, threading.Event, threading.Event]:
    taken, release = threading.Event(), threading.Event()

    def holder():
        with write_lock():
            taken.set()
            release.wait(seconds)

    t = threading.Thread(target=holder, name="row819-long-writer", daemon=True)
    t.start()
    assert taken.wait(_GUARD_S), "the fixture never took the write gate"
    return t, taken, release


def test_a_writer_that_holds_the_gate_longer_than_one_try_is_waited_out_and_the_swap_may_go_on(monkeypatch, tmp_path):
    """THE FIELD CASE, scaled down: the holder keeps the gate for several tries (each try here gives up after 0.3 s, as the real one
    gives up after 30 s). One try and a refusal threw the finished import away; now the checkpoint gets the gate once the holder lets
    go, and folds the log."""
    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene

    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: tmp_path / "live.db")
    checkpoint, tries = _gate_bounded_checkpoint(0.3)
    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    holder, _taken, release = _hold_gate_for(2.5)  # lets go by itself after 2.5 s
    why: list[str] = []
    try:
        assert merge._checkpoint_before_swap(_GUARD_S, why=why) is True, why
    finally:
        release.set()
        holder.join(_GUARD_S)
    assert why == []
    assert len(tries) >= 2, "anti-vacuity: the first try must have met the busy gate"


def test_a_stop_ends_the_wait_at_once_and_is_named_as_a_stop(monkeypatch, tmp_path):
    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene

    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: tmp_path / "live.db")
    checkpoint, _tries = _gate_bounded_checkpoint(0.3)
    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    holder, _taken, release = _hold_gate_for(3 * _GUARD_S)
    stop_at = time.monotonic() + 1.0
    why: list[str] = []
    t0 = time.monotonic()
    try:
        assert merge._checkpoint_before_swap(10 * _GUARD_S, why=why, should_stop=lambda: time.monotonic() >= stop_at) is False
    finally:
        release.set()
        holder.join(_GUARD_S)
    assert why == [merge._CKPT_STOPPED]
    assert time.monotonic() - t0 < 1.0 + 2.0, "a Stop must not sit behind the remaining patience"


def test_a_holder_that_never_lets_go_still_ends_in_a_refusal_at_the_bound(monkeypatch, tmp_path):
    """Bounded: a stuck holder ends in an answer (blocked), never a hang; nothing was written to the corpus by trying."""
    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene

    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: tmp_path / "live.db")
    checkpoint, tries = _gate_bounded_checkpoint(0.2)
    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    holder, _taken, release = _hold_gate_for(3 * _GUARD_S)
    why: list[str] = []
    t0 = time.monotonic()
    try:
        assert merge._checkpoint_before_swap(2.5, why=why) is False
    finally:
        release.set()
        holder.join(_GUARD_S)
    assert why == [merge._CKPT_BLOCKED]
    assert len(tries) >= 2 and time.monotonic() - t0 < 2.5 + 1.0


def test_a_checkpoint_that_gave_no_answer_is_still_refused_at_once(monkeypatch, tmp_path):
    """Waiting changes nothing when the checkpoint did not answer: no retry loop there."""
    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene

    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: tmp_path / "live.db")
    (tmp_path / "live.db-wal").write_bytes(b"frames" * 100)
    calls: list[int] = []
    monkeypatch.setattr(hygiene, "checkpoint_wal", lambda force=False: calls.append(1))
    t0 = time.monotonic()
    why: list[str] = []
    assert merge._checkpoint_before_swap(30.0, why=why) is False
    assert calls == [1] and time.monotonic() - t0 < 5.0
    assert why in (["no-answer"], ["switched-off"])


def test_when_this_thread_holds_the_gate_the_wait_is_not_spent_on_itself(monkeypatch, tmp_path):
    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene

    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: tmp_path / "live.db")
    monkeypatch.setattr(merge, "_SWAP_CHECKPOINT_S", 1.0)
    checkpoint, _tries = _gate_bounded_checkpoint(0.2)
    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    t0 = time.monotonic()
    with write_lock():
        assert merge._checkpoint_before_swap(10 * _GUARD_S) is False
    assert time.monotonic() - t0 < 1.0 + 2.0


def test_the_swap_gives_the_checkpoint_the_patience_and_reads_a_stop_as_a_stop():
    """The call site: the checkpoint gets what is left of one deadline shared with the lease barrier, the stop callable, and a refusal
    is preceded by the abort point. The long patience is ONLY for a restore that owns the machine and that a Stop can end; any other
    (the single-file restore route passes no Stop and opens no window) keeps the old 180 s barrier and 60 s checkpoint."""
    import inspect

    src = inspect.getsource(merge.run_restore)
    call = src.index("if not _checkpoint_before_swap(")
    tail = src[call : call + 400]
    assert "should_stop=should_stop" in tail
    assert tail.index('_abort_point("swap")') < tail.index("raise RestoreRefused(")
    assert "long_swap = should_stop is not None and _owned" in src
    # Row 833: the long swap waits for a named holder until Stop unless the operator set a bound; the short path is unchanged.
    assert "named_ends, swap_ends = _swap_bounds(long_swap, swap_began)" in src  # row 833: the bounds' values are pinned in-process
    assert "short=first_round and not long_swap" in src
    assert src.index("long_swap = ") < src.index("_wait_for_leases_at_swap(")
    assert merge._bounded_patience_s() >= 3 * 3600, "shorter than the longest single hold the field measured"
    assert merge._SWAP_QUIESCE_S == 180.0 and merge._SWAP_CHECKPOINT_S == 60.0, "the short path keeps the old bounds"


def test_the_single_file_restore_route_passes_no_stop_so_it_keeps_the_short_bounds():
    """The anchor of the short path: the plain endpoint's wrapper calls restore_legacy_path without a Stop."""
    import inspect

    from src.api import backup_v2

    wrapper = inspect.getsource(backup_v2)
    call = wrapper.index("return restore_legacy_path(")
    assert "should_stop" not in wrapper[call : wrapper.index(")", call)], "the single-file route now passes a Stop: re-check row 819"
    assert inspect.signature(backup_v2.restore_legacy_path).parameters["should_stop"].default is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Row 833: unset, 0 and every value that is not a usable number mean "until Stop" (None); a number is the operator's bound.
        (None, None), ("", None), ("abc", None), ("nan", None), ("inf", None), ("-inf", None),
        ("0", None), ("-5", None), ("3600", 3600.0), ("1e12", 86400.0), ("86400", 86400.0),
    ],
)
def test_the_patience_setting_can_never_be_a_bad_number(raw, expected):
    assert merge._swap_patience_from(raw) == expected


@pytest.mark.parametrize("raw", ["abc", "nan", "-1", "1e999", ""])
def test_a_bad_patience_setting_does_not_break_importing_the_module(raw):
    out = subprocess.run(
        [sys.executable, "-c", "import src.backup.merge as m; print(m._SWAP_PATIENCE_S)"],
        capture_output=True, text=True, timeout=120, cwd=str(_REPO),
        env={**os.environ, "PYTHONPATH": str(_REPO), "OO_SWAP_PATIENCE_S": raw},
    )
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().splitlines()[-1] == "None"  # row 833: until Stop


# --------------------------------------------------------------------------- #
#  2. The import waits for a leased batch before it takes its copy
# --------------------------------------------------------------------------- #
def test_a_leased_batch_in_flight_is_waited_for_before_the_copy():
    release = threading.Event()
    held = threading.Event()

    def batch():
        with corpus_lease("wiki-lane-drain"):
            held.set()
            release.wait(_GUARD_S)

    t = threading.Thread(target=batch, daemon=True)
    t.start()
    assert held.wait(_GUARD_S)
    threading.Timer(0.8, release.set).start()
    out = merge._wait_for_leases_before_copy()
    t.join(_GUARD_S)
    assert out["confirmed"] is True and out["held"] == [] and out["waited_s"] >= 0.5, out


def test_a_stop_during_the_wait_before_the_copy_names_what_was_held():
    release = threading.Event()
    held = threading.Event()

    def batch():
        with corpus_lease("wiki-lane-drain"):
            held.set()
            release.wait(_GUARD_S)

    t = threading.Thread(target=batch, daemon=True)
    t.start()
    assert held.wait(_GUARD_S)
    try:
        out = merge._wait_for_leases_before_copy(should_stop=lambda: True)
    finally:
        release.set()
        t.join(_GUARD_S)
    assert out["confirmed"] is False and out["held"] == ["wiki-lane-drain"], out


def test_the_wait_for_leases_comes_before_the_copy_and_lands_in_the_report():
    import inspect

    src = inspect.getsource(merge.run_restore)
    wait = src.index("_wait_for_leases_before_copy(")
    assert wait < src.index("snapshot_preserving(live_db_path(), working")
    assert 'report["leases_before_copy"] = leases_before_copy' in src
    # Not confirmed: refused before the copy (and the merge), never copied under a batch that is still writing.
    refusal = src.index('if not leases_before_copy["confirmed"]:', wait)
    assert "raise RestoreRefused(_barrier_refusal(" in src[refusal : refusal + 200]
    assert refusal < src.index("snapshot_preserving(live_db_path(), working")


# --------------------------------------------------------------------------- #
#  3. The Wikipedia lane's drain stands aside while an import holds the machine
# --------------------------------------------------------------------------- #
def test_the_drain_waits_while_an_import_holds_the_machine_and_says_why(lane, monkeypatch):  # noqa: F811 - the fixture
    import src.scheduler.runner as sched
    from src.wiki import runner as wiki_runner

    monkeypatch.setattr(sched, "_EXCL_WINDOW", True)  # the real predicate: an import run's window is open
    runner = _runner(_filled_adapter(), {"value": "running"})
    drained: list[int] = []
    runner.drain = lambda: drained.append(1)  # type: ignore[method-assign]
    assert runner.run_until_stopped(max_drains=1) == 0
    assert drained == [], "the drain wrote while an import held the machine"
    assert runner.paused_reason == wiki_runner.IMPORTING
    assert runner.drain_status()["paused"] == wiki_runner.IMPORTING

    monkeypatch.setattr(sched, "_EXCL_WINDOW", False)  # the import ended: the lane carries on by itself
    monkeypatch.setattr(wiki_runner, "_an_import_holds_the_corpus", lambda: False)
    assert runner.run_until_stopped(max_drains=1) == 1
    assert drained == [1] and runner.paused_reason is None


def test_the_drain_holds_a_corpus_lease_while_it_writes(lane, monkeypatch):  # noqa: F811 - the fixture
    from src.wiki import runner as wiki_runner

    monkeypatch.setattr(wiki_runner, "_an_import_holds_the_corpus", lambda: False)
    runner = _runner(_filled_adapter(), {"value": "running"})
    seen: list[list[str]] = []
    runner.drain = lambda: seen.append(active_leases())  # type: ignore[method-assign]
    assert runner.run_until_stopped(max_drains=1) == 1
    assert seen == [[wiki_runner.CORPUS_LEASE]]
    assert wiki_runner.CORPUS_LEASE not in active_leases(), "the lease outlived the drain"


# --------------------------------------------------------------------------- #
#  4. End to end, on synthetic stores: what the swap keeps and what it loses
# --------------------------------------------------------------------------- #
_SCRIPT = r'''
import json, sys, threading, time
sys.path.insert(0, %(repo)r)
import src.backup.merge as M
from src.backup.artifact import read_artifact
from src.backup.merge import run_restore
from src.database.corpus_lease import active_leases, corpus_lease
from src.database.models import Article
from src.database.session import init_db, session_scope
from src.wiki.corpus import upsert_wiki_corpus_article, wiki_article_url

mode, artifact, passphrase = sys.argv[1], sys.argv[2], sys.argv[3]
init_db()
TITLE = "Row819 probe page"
stages, ckpt_calls, at_swap, gap_released = [], [], [], []

def write_page():
    with session_scope() as s:
        upsert_wiki_corpus_article(s, wiki="en", title=TITLE, plain="a synthetic page body for the swap test")

go = threading.Event()

def leased_batch():
    with corpus_lease("wiki-lane-drain"):
        go.wait(60)
        time.sleep(3.0)  # still writing when the copy would otherwise be taken
        write_page()

def stuck_batch():
    with corpus_lease("stuck-batch"):
        time.sleep(600)

def on_stage(name):
    stages.append(name)
    if mode == "after-copy" and name == "swap":
        write_page()  # a write to the live corpus between the copy and the swap
    if name == "prepare_staged":
        go.set()

if mode == "lease-in-gap":
    # A leased batch begins while the checkpoint before the swap is running (the gap a long gate wait leaves).
    orig_ckpt, orig_swap = M._checkpoint_before_swap, M._carry_and_swap

    def ckpt(*a, **k):
        ckpt_calls.append(time.monotonic())
        if len(ckpt_calls) == 1:
            began = threading.Event()

            def gap_batch():
                with corpus_lease("gap-batch"):
                    began.set()
                    time.sleep(2.0)
                gap_released.append(time.monotonic())

            threading.Thread(target=gap_batch, daemon=True).start()
            began.wait(10)
        return orig_ckpt(*a, **k)

    def swap(*a, **k):
        at_swap.append(active_leases())
        return orig_swap(*a, **k)

    M._checkpoint_before_swap, M._carry_and_swap = ckpt, swap

stopped = []
if mode == "stop-on-last-try":
    # The operator presses Stop while the checkpoint's last try runs; the try folds the log all the same.
    orig_last = M._checkpoint_before_swap

    def last_try(*a, **k):
        stopped.append(True)
        return orig_last(*a, **k)

    M._checkpoint_before_swap = last_try

if mode == "leased-in-flight":
    threading.Thread(target=leased_batch, daemon=True).start()
stop = lambda: bool(stopped)  # a restore a Stop can end, as the import queue and the volume job run it
if mode == "lease-never-ends":
    import src.backup.collector_exit as ce
    ce.COLLECTOR_EXIT_WAIT_S = 1.0  # the short bound, scaled down
    threading.Thread(target=stuck_batch, daemon=True).start()
    time.sleep(0.2)
    stop = None
staged = read_artifact(open(artifact, "rb").read(), passphrase=passphrase)
refused = None
report = {}
try:
    report = run_restore(staged, commit=True, reindex_imported=False, exclusive=True, stage_progress_cb=on_stage, should_stop=stop)
except M.RestoreRefused as exc:
    refused = str(exc)
except M.RestoreAborted as exc:
    refused = "aborted: " + str(exc)
with session_scope() as s:
    probe = s.query(Article).filter(Article.canonical_url == wiki_article_url("en", TITLE)).count()
    imported = s.query(Article).filter(Article.canonical_url == "https://wire.example/B").count()
print(json.dumps({"committed": report.get("committed"), "probe": probe, "imported": imported, "refused": refused,
                  "stages": stages, "ckpt_calls": len(ckpt_calls), "at_swap": at_swap,
                  "swap_after_gap_release": bool(gap_released) and bool(at_swap),
                  "leases": report.get("leases_before_copy")}), flush=True)
'''


def _env(d: Path, **extra: str) -> dict:
    e = {**os.environ, "OO_DATA_DIR": str(d), "OO_DB_PLAINTEXT": "1", "OO_NO_SCHEDULER": "1", "PYTHONPATH": str(_REPO), **extra}
    return e


def _run_scenario(tmp_path: Path, mode: str) -> dict:
    helper = str(_REPO / "tests" / "torture_helper.py")
    src_dir, data = tmp_path / "src", tmp_path / "data"
    src_dir.mkdir()
    data.mkdir()
    art = tmp_path / "incoming.oobak.ooenc"
    build = subprocess.run(
        [sys.executable, helper, "build", "B", "--artifact", str(art), "--passphrase", "row819-pw"],
        capture_output=True, text=True, env=_env(src_dir), timeout=300,
    )
    assert build.returncode == 0, build.stderr[-2000:]
    seed = subprocess.run([sys.executable, helper, "build", "A"], capture_output=True, text=True, env=_env(data), timeout=300)
    assert seed.returncode == 0, seed.stderr[-2000:]
    script = tmp_path / "scenario.py"
    script.write_text(_SCRIPT % {"repo": str(_REPO)}, encoding="utf-8")
    run = subprocess.run(
        [sys.executable, str(script), mode, str(art), "row819-pw"],
        capture_output=True, text=True, env=_env(data), timeout=300,
    )
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(sys.platform == "win32", reason="the subprocess store harness is POSIX-shaped")
def test_a_write_to_the_live_corpus_after_the_copy_is_lost_by_the_swap(tmp_path):
    """WHAT THE SWAP DOES, shown rather than read: a page stored in the live corpus between the copy and the swap (what the
    Wikipedia lane did during the field imports) is not in the corpus afterwards. Only the settings rows are carried. This is why the
    lane must not write during an import, and why the import waits for a leased batch before its copy."""
    out = _run_scenario(tmp_path, "after-copy")
    assert out["committed"] is True and out["imported"] == 1, out  # anti-vacuity: the import itself landed
    assert out["probe"] == 0, f"the swap kept a write made after the copy, so the premise of row 819 (b) changed: {out}"


@pytest.mark.skipif(sys.platform == "win32", reason="the subprocess store harness is POSIX-shaped")
def test_a_leased_batch_still_writing_when_the_import_starts_lands_in_the_copy(tmp_path):
    """A drain that was already writing when the import began commits three seconds into the import; the import waits for its
    lease before it copies, so the page is in the corpus the swap puts in place."""
    out = _run_scenario(tmp_path, "leased-in-flight")
    assert out["committed"] is True and out["imported"] == 1, out
    assert out["leases"] and out["leases"]["confirmed"] is True and out["leases"]["waited_s"] >= 1.0, out
    assert out["probe"] == 1, f"the leased batch's page was lost by the swap: {out}"


@pytest.mark.skipif(sys.platform == "win32", reason="the subprocess store harness is POSIX-shaped")
def test_a_leased_batch_that_begins_during_the_checkpoint_is_waited_out_and_its_log_folded_again(tmp_path):
    """Once the log is folded the leases are looked at again: a batch that began in the gap is waited for, the checkpoint runs again,
    and the swap is made with no lease held (never under a connection that would go on writing to the replaced file)."""
    out = _run_scenario(tmp_path, "lease-in-gap")
    assert out["committed"] is True and out["imported"] == 1, out
    assert out["ckpt_calls"] == 2, out
    assert out["at_swap"] == [[]], out


@pytest.mark.skipif(sys.platform == "win32", reason="the subprocess store harness is POSIX-shaped")
def test_a_batch_still_held_before_the_copy_refuses_the_import_before_anything_is_merged(tmp_path):
    """Copying under a batch that is still writing would lose its commit at the swap, silently. Refusing here costs no merged work:
    nothing was copied or merged, the corpus is unchanged, and the refusal names the batch in the swap barrier's words."""
    out = _run_scenario(tmp_path, "lease-never-ends")
    assert out["refused"] and "stuck-batch" in out["refused"] and "nothing was written to your corpus" in out["refused"], out
    assert "snapshot_working_copy" not in out["stages"] and "merge" not in out["stages"], out
    assert out["imported"] == 0 and out["committed"] is None, out


# --------------------------------------------------------------------------- #
#  5. While the swap waits: no flood in the log or the storage journal; a pool wait that timed out is busy, not broken
# --------------------------------------------------------------------------- #
def _wal_store(tmp_path: Path):
    from tests._app_engine import app_sqlite_engine

    path = tmp_path / "live.db"
    eng = app_sqlite_engine(path)
    with eng.begin() as con:
        con.exec_driver_sql("PRAGMA journal_mode=WAL")
        con.exec_driver_sql("CREATE TABLE t (x INTEGER)")
        con.exec_driver_sql("INSERT INTO t VALUES (1), (2), (3)")
    return eng, path


def test_a_long_gate_wait_reports_its_first_try_and_a_summary_not_every_try(monkeypatch, tmp_path, caplog):
    import logging

    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene
    from src.monitoring import storage_events

    eng, path = _wal_store(tmp_path)
    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: path)
    real = hygiene.checkpoint_wal
    tries: list[int] = []

    def checkpoint(force=False):
        tries.append(1)
        return real(engine=eng, force=True, gate_timeout_s=0.2)

    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    notes: list[dict] = []
    monkeypatch.setattr(storage_events, "note_checkpoint", lambda trigger, **kw: notes.append({"trigger": trigger, **kw}))
    holder, _taken, release = _hold_gate_for(4.5)  # lets go by itself after 4.5 s: tries at about 0, 1.2, 3.4 meet it
    try:
        with caplog.at_level(logging.WARNING):
            assert merge._checkpoint_before_swap(_GUARD_S) is True
    finally:
        release.set()
        holder.join(_GUARD_S)
        eng.dispose()
    assert len(tries) >= 3, "anti-vacuity: several tries met the busy gate"
    skipped_notes = [n for n in notes if n.get("outcome") in ("skipped", "passive-only") and not n.get("extra")]
    assert len(skipped_notes) == 1, notes  # the first try only
    skip_lines = [r for r in caplog.records if r.getMessage().startswith("wal checkpoint skipped")]
    assert len(skip_lines) == 1, [r.getMessage() for r in caplog.records]
    summary = [n for n in notes if (n.get("extra") or {}).get("swap_wait")]
    assert len(summary) == 1 and summary[0]["extra"]["tries"] == len(tries) and summary[0]["outcome"] == "done", notes


class _PoolTimesOut:
    """An engine whose pool hands out no connection for its first ``n`` asks (the pool's own TimeoutError), then behaves."""

    def __init__(self, eng, n: int, exc: BaseException) -> None:
        self._eng, self._n, self._exc = eng, n, exc

    def __getattr__(self, name):
        return getattr(self._eng, name)

    def raw_connection(self):
        if self._n > 0:
            self._n -= 1
            raise self._exc
        return self._eng.raw_connection()


def test_a_pooled_connection_wait_that_timed_out_is_tried_again_like_a_busy_gate(monkeypatch, tmp_path):
    import sqlalchemy.exc as sa_exc

    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene

    eng, path = _wal_store(tmp_path)
    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: path)
    busy = _PoolTimesOut(eng, 2, sa_exc.TimeoutError("QueuePool limit reached, connection timed out"))
    real = hygiene.checkpoint_wal
    tries: list[int] = []

    def checkpoint(force=False):
        tries.append(1)
        return real(engine=busy, force=True)

    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    why: list[str] = []
    try:
        assert merge._checkpoint_before_swap(_GUARD_S, why=why) is True, why
    finally:
        eng.dispose()
    assert len(tries) == 3 and why == []


def test_a_checkpoint_that_failed_for_another_reason_is_still_refused_at_once(monkeypatch, tmp_path):
    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene

    eng, path = _wal_store(tmp_path)
    other = tmp_path / "other.db"
    (tmp_path / "other.db-wal").write_bytes(b"frames" * 100)
    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: other)
    broken = _PoolTimesOut(eng, 99, RuntimeError("not a busy store"))
    real = hygiene.checkpoint_wal
    tries: list[int] = []

    def checkpoint(force=False):
        tries.append(1)
        return real(engine=broken, force=True)

    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    why: list[str] = []
    t0 = time.monotonic()
    try:
        assert merge._checkpoint_before_swap(_GUARD_S, why=why) is False
    finally:
        eng.dispose()
    assert tries == [1] and why == ["no-answer"] and time.monotonic() - t0 < 5.0


# --------------------------------------------------------------------------- #
#  7. The other readers of corpus leases, while the drain holds its lease
# --------------------------------------------------------------------------- #
def _drain_lease_held(seconds: float) -> tuple[threading.Thread, threading.Event]:
    from src.wiki.runner import CORPUS_LEASE

    held, release = threading.Event(), threading.Event()

    def drain():
        with corpus_lease(CORPUS_LEASE):
            held.set()
            release.wait(seconds)

    t = threading.Thread(target=drain, daemon=True)
    t.start()
    assert held.wait(_GUARD_S)
    return t, release


def test_maintenance_and_the_offline_timer_hold_off_while_a_drain_writes_and_run_after(monkeypatch):
    """The backlog slice and the offline maintenance window skip a tick while any lease is held (their existing rule): a drain is one
    batch, so they run at the next tick."""
    from types import SimpleNamespace

    import src.scheduler.runner as sched
    from src.scheduler import maintenance, offline_maintenance

    monkeypatch.setattr(sched, "owns_the_machine", lambda: False)
    idle = SimpleNamespace(is_running=lambda: False)
    t, release = _drain_lease_held(3 * _GUARD_S)
    try:
        assert maintenance._backlog_busy_reason() == "corpus_lease_held"
        assert offline_maintenance.yield_reason(idle) == "offline_corpus_lease_held"
    finally:
        release.set()
        t.join(_GUARD_S)
    assert maintenance._backlog_busy_reason() != "corpus_lease_held"
    assert offline_maintenance.yield_reason(idle) != "offline_corpus_lease_held"


@pytest.mark.parametrize("which", ["rebuild", "repair", "unlock"])
def test_rebuild_repair_and_encryption_wait_for_a_drain_then_go_on_or_refuse_by_name(monkeypatch, which):
    """Each waits for leases in flight (its existing wait) and then goes on; one still held at its bound is refused by name with its
    existing words, before anything is touched. Before row 819 the drain took no lease and they did not wait for it at all."""
    import contextlib

    import src.scheduler.runner as sched
    from src.database import rebuild, repair
    from src.wiki.runner import CORPUS_LEASE

    monkeypatch.setattr(sched, "exclusive_window", lambda *a, **k: contextlib.nullcontext(False))
    repair._CANCEL.clear()

    def call(bound: float) -> None:
        if which == "rebuild":
            monkeypatch.setattr(rebuild, "QUIESCE_S", bound)
            rebuild._quiet(lambda: False)
        elif which == "repair":
            repair._quiet(bound)
        else:
            from src.api import unlock

            monkeypatch.setattr(unlock, "ENCRYPT_QUIESCE_S", bound)
            with unlock._alone_with_the_library():
                pass

    t, release = _drain_lease_held(3 * _GUARD_S)
    threading.Timer(0.5, release.set).start()
    call(_GUARD_S)  # waits out the drain, then goes on
    t.join(_GUARD_S)

    t, release = _drain_lease_held(3 * _GUARD_S)
    try:
        with pytest.raises(Exception) as refused:
            call(0.3)
    finally:
        release.set()
        t.join(_GUARD_S)
    said = str(getattr(refused.value, "detail", None) or refused.value)
    assert CORPUS_LEASE in said and "still writing to the library" in said, said


def test_finishing_the_other_stores_leaves_them_pending_while_a_drain_writes():
    """``at_rest_state`` waits ``FINISH_QUIESCE_S`` for leases and, when one is still held, changes nothing and leaves every store
    pending for the next unlock (its existing answer); read from the source, as driving it needs encrypted stores."""
    import inspect

    from src.database import at_rest_state

    src = inspect.getsource(at_rest_state)
    wait = src.index("held = wait_for_quiescence(FINISH_QUIESCE_S)")
    branch = src[wait : wait + 400]
    assert 'return {"finished": [], "still_pending": list(st["pending"])}' in branch
    assert branch.index("if held:") < branch.index("with write_lock():")


def test_an_exclusive_operation_finds_the_lane_parked_and_its_lease_free_after_the_drain_in_flight(lane, monkeypatch):  # noqa: F811
    """The scope of the lease: one drain (the unit that holds the corpus session), never the loop, the tiers or the sleep. A drain in
    flight when a window opens ends, the lane parks, and the waiting operation sees no lease."""
    import src.scheduler.runner as sched
    from src.database.corpus_lease import wait_for_quiescence
    from src.testing.wiki_stream_fixture import FixtureStreamSession
    from src.versioned.store import lane_session
    from src.wiki.runner import CORPUS_LEASE, WikiLaneRunner
    from src.wiki.stream import WikiEventStream

    state = {"value": "running"}
    runner = WikiLaneRunner(
        adapter=_filled_adapter(),
        stream=WikiEventStream(session=FixtureStreamSession(), editions=("oo",), sleep=lambda _s: None),
        lane_session=lambda: lane_session("wiki"),
        state_of=lambda: state["value"],
        hot_sets=lambda: {},  # never read: the drain and the idle windows are replaced below
        budget=lambda: None,
        sleep=lambda s: time.sleep(min(s, 0.05)),
        drain_interval_s=0.1,
    )
    in_drain, finish = threading.Event(), threading.Event()

    def slow_drain():
        in_drain.set()
        finish.wait(_GUARD_S)

    runner.drain = slow_drain  # type: ignore[method-assign]
    runner.idle = lambda seconds: time.sleep(0.05)  # type: ignore[method-assign]
    loop = threading.Thread(target=runner.run_until_stopped, daemon=True)
    loop.start()
    try:
        assert in_drain.wait(_GUARD_S)
        assert CORPUS_LEASE in active_leases()
        monkeypatch.setattr(sched, "_EXCL_WINDOW", True)  # an import (or a rebuild, a repair, an encryption) opens its window
        threading.Timer(0.5, finish.set).start()
        assert wait_for_quiescence(_GUARD_S) == [], "the drain's lease outlived the drain"
        parked_by = time.monotonic() + _GUARD_S
        while runner.paused_reason != "import-in-progress" and time.monotonic() < parked_by:
            time.sleep(0.05)
        assert runner.paused_reason == "import-in-progress" and active_leases() == []
    finally:
        finish.set()
        state["value"] = "stopped"
        loop.join(_GUARD_S)


@pytest.mark.skipif(sys.platform == "win32", reason="the subprocess store harness is POSIX-shaped")
def test_a_stop_pressed_during_the_last_try_is_honoured_before_the_swap(tmp_path):
    """The last try folded the log, but the operator had pressed Stop meanwhile: the abort point after the loop ends the restore as
    a stop, with the corpus unchanged, instead of swapping."""
    out = _run_scenario(tmp_path, "stop-on-last-try")
    assert out["refused"] and out["refused"].startswith("aborted: stopped before 'swap'"), out
    assert out["imported"] == 0 and out["committed"] is None, out


def test_a_refusal_at_the_swap_names_the_time_actually_waited():
    """Never the time left (which reads "after waiting 0s" on a later round): the time since the swap's wait began."""
    import inspect

    src = inspect.getsource(merge.run_restore)
    assert "swap_began = _swap_clock()" in src
    assert "RestoreRefused(_barrier_refusal(still_held, _swap_clock() - swap_began))" in src
    assert "RestoreRefused(_swap_refusal(why[0] if why else _CKPT_BLOCKED, _swap_clock() - swap_began))" in src
    loop_end = src.index("# folded, and no batch began")
    # row 1678: the activation is written by the swap's own check, inside the swap, so after this abort point too
    assert src.index('_abort_point("swap")', loop_end) < src.index("check=_activate", loop_end)
