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
    """The call site: the checkpoint gets what is left of one patience shared with the lease barrier, the stop callable, and a refusal
    is preceded by the abort point; the patience is hours, not seconds."""
    import inspect

    src = inspect.getsource(merge.run_restore)
    call = src.index("if not _checkpoint_before_swap(")
    tail = src[call : call + 400]
    assert "should_stop=should_stop" in tail
    assert tail.index('_abort_point("swap")') < tail.index("raise RestoreRefused(")
    assert src.index("swap_patience_ends = time.monotonic() + _SWAP_PATIENCE_S") < src.index("wait_for_quiescence(_SWAP_QUIESCE_S")
    assert merge._SWAP_PATIENCE_S >= 3 * 3600, "shorter than the longest single hold the field measured"
    assert merge._SWAP_QUIESCE_S == merge._SWAP_PATIENCE_S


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
    assert src.index("_wait_for_leases_before_copy(should_stop)") < src.index("snapshot_preserving(live_db_path(), working")
    assert 'report["leases_before_copy"] = leases_before_copy' in src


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
from src.backup.artifact import read_artifact
from src.backup.merge import run_restore
from src.database.models import Article
from src.database.session import init_db, session_scope
from src.wiki.corpus import upsert_wiki_corpus_article, wiki_article_url

mode, artifact, passphrase = sys.argv[1], sys.argv[2], sys.argv[3]
init_db()
TITLE = "Row819 probe page"

def write_page():
    with session_scope() as s:
        upsert_wiki_corpus_article(s, wiki="en", title=TITLE, plain="a synthetic page body for the swap test")

go = threading.Event()
done = threading.Event()

def leased_batch():
    from src.database.corpus_lease import corpus_lease
    with corpus_lease("wiki-lane-drain"):
        go.wait(60)
        time.sleep(3.0)  # still writing when the copy would otherwise be taken
        write_page()
    done.set()

def on_stage(name):
    if mode == "after-copy" and name == "swap":
        write_page()  # a write to the live corpus between the copy and the swap
    if name == "prepare_staged":
        go.set()

if mode == "leased-in-flight":
    threading.Thread(target=leased_batch, daemon=True).start()
staged = read_artifact(open(artifact, "rb").read(), passphrase=passphrase)
report = run_restore(staged, commit=True, reindex_imported=False, exclusive=True, stage_progress_cb=on_stage)
with session_scope() as s:
    probe = s.query(Article).filter(Article.canonical_url == wiki_article_url("en", TITLE)).count()
    imported = s.query(Article).filter(Article.canonical_url == "https://wire.example/B").count()
print(json.dumps({"committed": report.get("committed"), "probe": probe, "imported": imported,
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
    assert out["leases"] and out["leases"]["confirmed"] is True, out
    assert out["probe"] == 1, f"the leased batch's page was lost by the swap: {out}"
