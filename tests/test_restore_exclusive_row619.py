"""Row 619 (R907): restores into one data folder are mutually exclusive, in one process and across processes.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Before: each restore path kept only its own job to one at a time, so a folder restore and a volume restore ran together in one
process, and two app processes on one data folder could each run one. These pin the refusal, the queue's items running under the
queue's own claim, that a holder killed outright leaves nothing that refuses the next restore (the lock file's existence means
nothing), and that erase and uninstall never take the claim.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from src.backup import folder_backup as fb
from src.backup import restore_claim as rc
from src.backup.volume_job import VolumeBackupManager

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clean_claim():
    rc._reset_for_tests()
    yield
    rc._reset_for_tests()


@pytest.fixture(autouse=True)
def _no_reindex_drain(monkeypatch):
    """A queue run that ends starts the re-index drain, a background writer job; left running, it refuses the NEXT test's
    restore ("a background job is writing to your corpus"). Windows CI met exactly that in tests/test_volume_job.py."""
    import src.backup.volume_job as vj

    monkeypatch.setattr(vj, "start_reindex_drain", lambda *a, **k: (False, "not in these tests"))


def _blocking_folder_restore(monkeypatch, tmp_path):
    """A folder restore whose worker holds until ``gate`` is set, started on a fresh manager."""
    gate = threading.Event()
    entered = threading.Event()

    def _restore(*_a, **_k):
        entered.set()
        gate.wait(10)
        return {"stopped": False, "restored": 0, "skipped": 0}

    monkeypatch.setattr(fb, "restore_folder_backup", _restore)
    mgr = fb.FolderBackupManager()
    src = tmp_path / "bk"
    src.mkdir(parents=True, exist_ok=True)
    mgr.start(str(src), [], mode="restore")
    assert entered.wait(5)
    return mgr, gate


def _wait_idle(mgr) -> None:
    t = mgr._thread
    if t is not None:
        t.join(10)


def test_a_volume_restore_is_refused_while_a_folder_restore_runs(monkeypatch, tmp_path):
    mgr, gate = _blocking_folder_restore(monkeypatch, tmp_path)
    try:
        vol = VolumeBackupManager()
        (tmp_path / "vol").mkdir()
        with pytest.raises(RuntimeError) as got:
            vol.start_restore(str(tmp_path / "vol"), "pw", _restore_fn=lambda *a, **k: {})
        assert str(got.value) == rc.BUSY
        assert vol._thread is None and vol._state != "running"
    finally:
        gate.set()
        _wait_idle(mgr)
    assert not rc.held(), "the folder restore's worker gives the claim back when it ends"


def test_a_single_file_restore_is_refused_while_a_folder_restore_runs(monkeypatch, tmp_path):
    from fastapi import HTTPException

    from src.api.backup_v2 import restore_legacy_path

    mgr, gate = _blocking_folder_restore(monkeypatch, tmp_path)
    try:
        with pytest.raises(HTTPException) as got:
            restore_legacy_path(str(tmp_path / "missing.oo"), None)
        assert got.value.status_code == 409 and got.value.detail == rc.BUSY
    finally:
        gate.set()
        _wait_idle(mgr)


def test_an_import_queue_is_refused_while_a_folder_restore_runs(monkeypatch, tmp_path):
    from src.backup import import_queue as iq

    mgr, gate = _blocking_folder_restore(monkeypatch, tmp_path)
    try:
        q = iq.ImportQueueManager()
        for name in ("_refuse_a_store_no_restore_may_enter", "_refuse_unreadable_backup_manifests"):
            monkeypatch.setattr(q, name, lambda *a, **k: None)
        monkeypatch.setattr(q, "_leave_out_wrong_backup_passphrases", lambda items, *a, **k: (items, []))
        with pytest.raises(RuntimeError) as got:
            q.start([{"kind": "blobs", "path": str(tmp_path / "bk")}])
        assert str(got.value) == rc.BUSY
        assert q._thread is None
    finally:
        gate.set()
        _wait_idle(mgr)


def test_a_second_folder_restore_after_the_first_ends_is_not_refused(monkeypatch, tmp_path):
    mgr, gate = _blocking_folder_restore(monkeypatch, tmp_path)
    gate.set()
    _wait_idle(mgr)
    mgr2, gate2 = _blocking_folder_restore(monkeypatch, tmp_path / "again")
    gate2.set()
    _wait_idle(mgr2)


def test_the_queue_items_run_under_the_queue_claim_and_nothing_else_does(monkeypatch, tmp_path):
    gate = threading.Event()
    monkeypatch.setattr(fb, "restore_folder_backup", lambda *a, **k: (gate.wait(10), {"stopped": False})[1])
    (tmp_path / "bk").mkdir()
    queue = rc.claim("queue")
    try:
        mgr = fb.FolderBackupManager()
        with rc.acting_under(queue):
            mgr.start(str(tmp_path / "bk"), [], mode="restore")  # the queue's item: not refused
        other = fb.FolderBackupManager()
        with pytest.raises(RuntimeError) as got:  # anyone else, while the queue holds it
            other.start(str(tmp_path / "bk"), [], mode="restore")
        assert str(got.value) == rc.BUSY
        gate.set()
        _wait_idle(mgr)
        assert rc.held(), "an item ending never gives back the queue's claim"
    finally:
        gate.set()
        queue.release()
    assert not rc.held()


_HOLDER = """
import sys, time
from src.backup import restore_claim as rc
c = rc.claim("other process")
print("held" if c.locked else "unlocked", flush=True)
time.sleep(60)
"""


@pytest.mark.skipif(os.name == "nt", reason="the kill below is SIGKILL")
def test_another_process_on_the_same_data_folder_is_kept_out_and_its_kill_frees_it(monkeypatch, tmp_path):
    env = dict(os.environ)
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER], cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "held"
        (tmp_path / "bk").mkdir()
        monkeypatch.setattr(fb, "restore_folder_backup", lambda *a, **k: {"stopped": False})
        mgr = fb.FolderBackupManager()
        with pytest.raises(RuntimeError) as got:
            mgr.start(str(tmp_path / "bk"), [], mode="restore")
        assert str(got.value) == rc.BUSY
        assert not rc.held(), "a refused start holds nothing"
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(10)
        assert rc.lock_path().exists(), "the killed holder's lock file is left behind"
        mgr.start(str(tmp_path / "bk"), [], mode="restore")  # and means nothing: the kernel let the lock go
        _wait_idle(mgr)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(10)


def test_a_process_on_another_data_folder_is_not_kept_out(tmp_path):
    code = (
        "from src.backup import restore_claim as rc\n"
        "c = rc.claim('elsewhere'); print('held' if c.locked else 'unlocked'); c.release()\n"
    )
    held_here = rc.claim("here")
    try:
        env = dict(os.environ, OO_DATA_DIR=str(tmp_path / "other-data"))
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr[-2000:]
        assert out.stdout.strip() == "held"
    finally:
        held_here.release()


def test_erase_and_uninstall_never_take_or_wait_on_the_claim():
    """No module under src/safety (the erase, the panic, the uninstall), nor the model uninstall, imports the claim, so none can take it or wait on it."""
    import ast

    for path in [*sorted((ROOT / "src" / "safety").glob("*.py")), ROOT / "src" / "llm" / "uninstall.py"]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            else:
                continue
            assert not any(n.endswith("restore_claim") for n in names), (
                f"{path.name}:{node.lineno} must never take or wait on the restore claim (R907 (4))"
            )


def test_a_claim_given_back_twice_gives_nothing_back_the_second_time():
    a = rc.claim("a")
    a.release()
    b = rc.claim("b")
    try:
        a.release()  # a stale holder's second release must not free the next restore's claim
        with pytest.raises(rc.RestoreBusy):
            rc.claim("c")
    finally:
        b.release()
    assert not rc.held()


def test_a_worker_that_cannot_start_gives_the_claim_back(monkeypatch, tmp_path):
    (tmp_path / "bk").mkdir()
    monkeypatch.setattr(fb, "restore_folder_backup", lambda *a, **k: {"stopped": False})
    mgr = fb.FolderBackupManager()

    def _no_thread(self):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as m:
        m.setattr(threading.Thread, "start", _no_thread)
        with pytest.raises(RuntimeError):
            mgr.start(str(tmp_path / "bk"), [], mode="restore")
    assert not rc.held(), "no worker will run, so nothing else would give it back"
    rc.claim("next").release()


def test_after_an_erase_latch_a_start_is_refused_and_holds_nothing(monkeypatch):
    from src.paths import DataFolderErased

    def _erased():
        raise DataFolderErased()

    monkeypatch.setattr(rc, "lock_path", _erased)
    with pytest.raises(DataFolderErased):
        rc.claim("after erase")
    assert not rc.held()


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="no O_NOFOLLOW on this system")
def test_a_link_planted_at_the_lock_name_is_never_followed(monkeypatch, tmp_path):
    target = tmp_path / "elsewhere" / "planted"
    target.parent.mkdir()
    link = tmp_path / "restore.lock"
    link.symlink_to(target)
    monkeypatch.setattr(rc, "lock_path", lambda: link)
    c = rc.claim("linked")
    try:
        assert not c.locked, "the link is refused, so only this process's half holds"
        assert not target.exists(), "nothing was created where the link points"
    finally:
        c.release()


def test_a_queue_start_is_told_busy_before_its_backups_are_read(monkeypatch, tmp_path):
    from src.backup import import_queue as iq

    mgr, gate = _blocking_folder_restore(monkeypatch, tmp_path)
    try:
        q = iq.ImportQueueManager()

        def _wrong(*_a, **_k):
            raise ValueError("wrong passphrase")

        for name in ("_refuse_a_store_no_restore_may_enter", "_refuse_unreadable_backup_manifests", "_leave_out_wrong_backup_passphrases"):
            monkeypatch.setattr(q, name, _wrong)
        with pytest.raises(RuntimeError) as got:
            q.start([{"kind": "blobs", "path": str(tmp_path / "bk")}], passphrase="x")
        assert str(got.value) == rc.BUSY
    finally:
        gate.set()
        _wait_idle(mgr)


def test_the_queue_gives_the_claim_back_when_it_says_it_ended_not_when_collection_resumes(monkeypatch, tmp_path):
    """Security read B of the final head: the window's close resumes collection and may retry for minutes while a pass winds
    down. A run that reads "done" must not keep refusing every restore through that."""
    import src.scheduler.runner as R
    from src.backup import import_queue as iq

    resuming = threading.Event()
    gate = threading.Event()

    def _slow_resume(*_a, **_k):
        resuming.set()
        gate.wait(10)

    monkeypatch.setattr(R, "pause_for_exclusive_operation", lambda *a, **k: True)
    monkeypatch.setattr(R, "resume_after_exclusive_operation", _slow_resume)
    q = iq.ImportQueueManager(state_path=tmp_path / "q.json")
    monkeypatch.setattr(q, "_run_corpus", lambda item, *, hold=False: {})
    monkeypatch.setattr(q, "_tune_after_run", lambda: None)
    try:
        q.start([{"kind": "corpus", "path": "/b/one"}])
        assert resuming.wait(10), "the run reached the window's close"
        assert q.status()["state"] != "running"
        assert not rc.held(), "a run that says it ended holds no claim"
        rc.claim("the next restore").release()
    finally:
        gate.set()
        if q._thread is not None:
            q._thread.join(10)
    assert not rc.held()


def test_a_run_ending_late_never_gives_back_the_next_runs_claim(monkeypatch, tmp_path):
    """Security reads A and B of f5c804ec8: run 1 gives its claim back when it says it ended, then sits in the window's close; a
    second start on the SAME manager begins (after its 5 s join); run 1's ``finally`` must not then free run 2's claim."""
    import src.scheduler.runner as R
    from src.backup import import_queue as iq

    first_tail = threading.Event()
    release_first = threading.Event()
    second_in = threading.Event()
    release_second = threading.Event()
    calls = {"resume": 0}

    def _resume(*_a, **_k):
        calls["resume"] += 1
        if calls["resume"] == 1:
            first_tail.set()
            release_first.wait(20)

    monkeypatch.setattr(R, "pause_for_exclusive_operation", lambda *a, **k: True)
    monkeypatch.setattr(R, "resume_after_exclusive_operation", _resume)
    q = iq.ImportQueueManager(state_path=tmp_path / "q.json")
    runs = {"n": 0}

    def _item(item, *, hold=False):
        runs["n"] += 1
        if runs["n"] == 2:
            second_in.set()
            release_second.wait(20)
        return {}

    monkeypatch.setattr(q, "_run_corpus", _item)
    monkeypatch.setattr(q, "_tune_after_run", lambda: None)
    first = None
    try:
        q.start([{"kind": "corpus", "path": "/b/one"}])
        first = q._thread
        assert first_tail.wait(10), "run 1 is parked in the window's close"
        q.start([{"kind": "corpus", "path": "/b/two"}])  # joins run 1 for 5 s, then goes ahead
        assert second_in.wait(10), "run 2 is restoring"
        release_first.set()
        first.join(10)
        assert not first.is_alive()
        assert rc.held(), "run 1's end left run 2's claim in place"
        with pytest.raises(rc.RestoreBusy):
            rc.claim("anyone else")
    finally:
        release_first.set()
        release_second.set()
        if q._thread is not None:
            q._thread.join(10)
    assert not rc.held()


def test_a_real_queue_runs_its_folder_item_under_its_own_claim(monkeypatch, tmp_path):
    """The Opus read of f5c804ec8: nothing drove a real ``_run`` with a real sub-manager, so removing ``acting_under`` went
    unseen. Here a queue's folder item starts the real FolderBackupManager while the queue holds the claim, and must end done."""
    import src.scheduler.runner as R
    from src.backup import import_queue as iq

    seen: dict = {}

    def _restore(*_a, **_k):
        seen["held"] = rc.held()
        return {"stopped": False, "restored": 0, "skipped": 0}

    monkeypatch.setattr(R, "pause_for_exclusive_operation", lambda *a, **k: True)
    monkeypatch.setattr(R, "resume_after_exclusive_operation", lambda *a, **k: None)
    monkeypatch.setattr(fb, "restore_folder_backup", _restore)
    mgr = fb.FolderBackupManager()
    monkeypatch.setattr(fb, "get_folder_manager", lambda: mgr)
    (tmp_path / "bk").mkdir()
    q = iq.ImportQueueManager(state_path=tmp_path / "q.json")
    for name in ("_refuse_a_store_no_restore_may_enter", "_refuse_unreadable_backup_manifests"):
        monkeypatch.setattr(q, name, lambda *a, **k: None)
    monkeypatch.setattr(q, "_leave_out_wrong_backup_passphrases", lambda items, *a, **k: (items, []))
    monkeypatch.setattr(q, "_tune_after_run", lambda: None)
    q.start([{"kind": "blobs", "path": str(tmp_path / "bk")}])
    q._thread.join(20)
    st = q.status()
    assert seen.get("held") is True, "the item ran, under the queue's claim"
    assert [it["state"] for it in st["items"]] == ["done"], st["items"]
    assert not rc.held(), "the run's end gave the claim back"
