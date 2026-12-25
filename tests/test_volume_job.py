"""Volume backup/restore job manager (src/backup/volume_job.py), slice 1c.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Drives the manager's threading + state machine through an injected backup/restore fn
(no live corpus), pinning: a backup runs to ``done`` (and the secret envelope is stripped
from the summary), a cancel stops it and CLEANS the partial volume set, an error is
surfaced not crashed, only one job runs at a time, an empty passphrase is refused, and a
restore runs to ``done``.
"""

import json
import threading
import time
from pathlib import Path

import pytest

from src.backup.volume_job import VolumeBackupManager
from src.backup.volumes import VolumeStopped
from tests.backup_helper import staged_artifact as _staged


def _wait(mgr: VolumeBackupManager, timeout: float = 5.0) -> dict:
    t0 = time.time()
    while mgr.status()["running"] and time.time() - t0 < timeout:
        time.sleep(0.01)
    return mgr.status()


def _own_the_machine(monkeypatch, owned: bool) -> None:
    """Make ``runner.owns_the_machine()`` answer deterministically, WITHOUT
    replacing the predicate itself.

    The own-the-machine knobs used to be gated on ``pause_for_exclusive_operation``'s
    return -- a LIVENESS answer ("did I stop a running loop?") -- and these tests
    mocked that function to control them. Since 2026-07-30 they are gated on
    OWNERSHIP instead, which is the fact they always meant (see
    ``runner.owns_the_machine``): a fresh install and every queued import item stop
    nothing, yet own the machine completely.

    So the seam moves one level down -- the scheduler singleton, whose state is the
    predicate's real input -- and the predicate's own logic still runs for real from
    the call site. Substituting ``owns_the_machine`` itself would prove only that
    the test double was consulted (the standing "a test double injected via a
    parameter bypasses the production path" lesson). The predicate's own four-state
    behaviour is pinned separately in tests/test_reindex_throughput.py."""
    import src.scheduler.runner as sched_mod

    class _FakeScheduler:
        def holds_exclusive(self) -> bool:
            return owned

    monkeypatch.setattr(sched_mod, "get_scheduler", lambda: _FakeScheduler())
    monkeypatch.setattr(sched_mod, "exclusive_window_open", lambda: False)


def test_backup_runs_to_done_and_strips_envelope(tmp_path):
    def fake(
        dest, pw, *, include_newsletters, parity_fraction, should_stop, progress_cb, include_blobs
    ):
        # S6.2 default, asserted where the job actually passes it: a backup nobody asked
        # to carry the large public files must ask the engine for none of them, so the
        # artifact this build writes is the one it wrote before the option existed.
        assert include_blobs is None
        progress_cb({"phase": "volumes", "volumes_written": 2})
        return {"volumes": 2, "parity_available": True, "dest": str(dest), "envelope": {"k": 1}}

    mgr = VolumeBackupManager()
    mgr.start_backup(str(tmp_path / "d"), "pw", _backup_fn=fake)
    st = _wait(mgr)
    assert st["state"] == "done"
    assert st["summary"]["volumes"] == 2
    assert "envelope" not in st["summary"]  # the signing-key envelope is never leaked to status


def _cancelled_while_running(d: Path, write) -> dict:
    """A backup into ``d`` that has done ``write(d)`` and is cancelled then; the status it ends with."""
    started = threading.Event()

    def fake(dest, pw, *, should_stop, progress_cb, **k):
        Path(dest).mkdir(parents=True, exist_ok=True)
        write(Path(dest))
        started.set()
        while not should_stop():
            time.sleep(0.01)
        raise VolumeStopped("stopped")

    mgr = VolumeBackupManager()
    mgr.start_backup(str(d), "pw", _backup_fn=fake)
    assert started.wait(2)
    mgr.cancel()
    return _wait(mgr)


def test_cancel_stops_and_cleans_the_partial_set(tmp_path):
    """What a build writes before it is finished: its log with its mark, volumes with that mark in their names, one of them
    half written, and no manifest."""
    from src.backup.stream_backup import _BUILDING_KIND, BUILDING_NAME, _vol_name

    def write(dest: Path) -> None:
        (dest / BUILDING_NAME).write_text(
            json.dumps({"kind": _BUILDING_KIND, "volumes": [], "written_tokens": ["a1b2c3"], "written_parity": []}), encoding="utf-8")
        (dest / _vol_name("corpus.db", 0, "a1b2c3")).write_bytes(b"partial")
        (dest / (_vol_name("corpus.db", 1, "a1b2c3") + ".oopart")).write_bytes(b"half")

    d = tmp_path / "d"
    st = _cancelled_while_running(d, write)
    assert st["state"] == "cancelled"
    assert list(d.iterdir()) == []


def test_cancel_leaves_files_that_no_record_names(tmp_path):
    def write(dest: Path) -> None:
        (dest / "vol-00001.ooenc").write_bytes(b"a set of another version")
        (dest / "volumes.json").write_text("{}", encoding="utf-8")

    d = tmp_path / "d"
    st = _cancelled_while_running(d, write)
    assert st["state"] == "cancelled"
    assert sorted(p.name for p in d.iterdir()) == ["vol-00001.ooenc", "volumes.json"]


def test_error_is_surfaced(tmp_path):
    def fake(dest, pw, **k):
        raise RuntimeError("boom")

    mgr = VolumeBackupManager()
    mgr.start_backup(str(tmp_path / "d"), "pw", _backup_fn=fake)
    st = _wait(mgr)
    assert st["state"] == "error" and "boom" in (st["error"] or "")


def test_only_one_job_at_a_time(tmp_path):
    release, started = threading.Event(), threading.Event()

    def fake(dest, pw, *, should_stop, progress_cb, **k):
        started.set()
        release.wait(3)
        return {"volumes": 1, "dest": str(dest), "envelope": {}}

    mgr = VolumeBackupManager()
    mgr.start_backup(str(tmp_path / "d"), "pw", _backup_fn=fake)
    assert started.wait(2)
    with pytest.raises(RuntimeError):
        mgr.start_backup(str(tmp_path / "e"), "pw", _backup_fn=fake)
    release.set()
    _wait(mgr)


def test_empty_passphrase_refused(tmp_path):
    mgr = VolumeBackupManager()
    with pytest.raises(ValueError):
        mgr.start_backup(str(tmp_path / "d"), "")


def test_restore_runs_to_done(tmp_path):
    src = tmp_path / "src"
    src.mkdir()

    def fake_restore(s, pw):
        return {"report": {"ok": True}}

    mgr = VolumeBackupManager()
    mgr.start_restore(str(src), "pw", _restore_fn=fake_restore)
    st = _wait(mgr)
    assert st["state"] == "done" and st["summary"]["report"]["ok"] is True


def test_restore_failure_gets_the_honest_classified_detail(tmp_path):
    """Field bug (2026-07-15): a real data-merge conflict (a UNIQUE constraint hit
    merging a large backup) used to surface as the bare str(exc) -- e.g. an
    unqualified "UNIQUE constraint failed:" -- instead of the same honest
    classification /api/backup/legacy/restore's single-shot path already applies
    (_restore_error / classify_restore_error, P0-2). The job's error must go
    through the same classifier regardless of which restore surface hit it."""
    import sqlite3

    src = tmp_path / "src"
    src.mkdir()

    def fake_restore(s, pw):
        raise sqlite3.IntegrityError("UNIQUE constraint failed: law_revisions.document_id, law_revisions.content_hash")

    mgr = VolumeBackupManager()
    mgr.start_restore(str(src), "pw", _restore_fn=fake_restore)
    st = _wait(mgr)
    assert st["state"] == "error"
    # The classified, honest detail -- not the bare exception string.
    assert "data-merge issue, not a version mismatch" in st["error"]
    assert "UNIQUE constraint failed" not in st["error"]  # a driver's words are never recorded
    assert "IntegrityError (a database driver's text is withheld)" in st["error"]


def test_restore_merge_error_keeps_its_own_message(tmp_path):
    """A MergeError is an intentional, well-formed refusal (the live DB stays
    untouched) -- it must surface as-is, not run through the generic classifier
    (which would misdescribe a deliberate refusal as a data conflict)."""
    from src.backup.merge import MergeError

    src = tmp_path / "src"
    src.mkdir()

    def fake_restore(s, pw):
        raise MergeError("refusing: an unverified backup requires allow_unverified")

    mgr = VolumeBackupManager()
    mgr.start_restore(str(src), "pw", _restore_fn=fake_restore)
    st = _wait(mgr)
    assert st["state"] == "error"
    assert st["error"] == "refusing: an unverified backup requires allow_unverified"


def test_sequential_restores_do_not_collide(tmp_path):
    # Field report 2026-07-02: importing several archives one after another hit "A
    # volume backup/restore is already running". Each restore is awaited to "done"
    # before the next; back-to-back starts must all succeed.
    src = tmp_path / "src"
    src.mkdir()
    calls: list[str] = []

    def fake_restore(s, pw):
        calls.append(str(s))
        return {"report": {"ok": True}}

    mgr = VolumeBackupManager()
    for _ in range(3):
        mgr.start_restore(str(src), "pw", _restore_fn=fake_restore)
        assert _wait(mgr)["state"] == "done"
    assert len(calls) == 3


def test_reap_allows_next_after_a_lingering_finished_thread(tmp_path):
    # The race directly: a finished job whose thread object still lingers (state is
    # terminal) must NOT block the next start — _reap_or_reject reaps it. A genuinely
    # running job (alive + state "running") still rejects.
    import threading

    mgr = VolumeBackupManager()
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    mgr._thread, mgr._state = dead, "done"  # simulate the teardown window
    src = tmp_path / "s"
    src.mkdir()
    mgr.start_restore(str(src), "pw", _restore_fn=lambda s, pw: {"report": {"ok": True}})
    assert _wait(mgr)["state"] == "done"


def test_restore_reports_a_distinct_reindexing_phase(tmp_path, monkeypatch):
    """Field report 2026-07-19: the post-merge per-article re-index used to run
    silently AFTER the 14-step merge, leaving the UI frozen on the merge's LAST
    reported step ("14/14") for however long that (previously single-core,
    unbatched) phase took -- sometimes hours on a large restore, reading as a hang.
    The job must now report a DISTINCT "reindexing" phase with real done/total, via
    its OWN callback -- never conflated with the 14-step merge's progress dict."""
    import src.backup.artifact as artifact_mod
    import src.backup.merge as merge_mod
    import src.scheduler.runner as sched_mod

    captured = {}

    def fake_run_restore(
        staged, *, commit, allow_unverified, progress_cb=None, reindex_progress_cb=None,
        reindex_workers=None, merge_cache_mb=None, **_ignored,
    ):
        captured["reindex_progress_cb"] = reindex_progress_cb
        # "Import owns the machine" (Session A §4): applied ONLY when the machine
        # is genuinely OWNED (_own_the_machine below) -- a concurrency-skeptic
        # MEDIUM fix (2026-07-24): these used to be unconditional, so this test's
        # own assertion was silently riding whatever state the REAL, process-wide
        # scheduler singleton happened to be in (fragile); controlling that
        # singleton here makes it deterministic regardless of any other test's
        # side effects on it.
        assert reindex_workers is not None and reindex_workers >= 1
        assert merge_cache_mb is not None and merge_cache_mb > 0
        assert progress_cb is not None
        progress_cb(1, 14, "keyword categories")  # the merge phase still reports too
        assert reindex_progress_cb is not None
        reindex_progress_cb(3, 10)
        reindex_progress_cb(10, 10)
        return {"committed": True}

    monkeypatch.setattr(sched_mod, "pause_for_exclusive_operation", lambda timeout=10.0, **_kw: True)
    monkeypatch.setattr(sched_mod, "resume_after_exclusive_operation", lambda was_paused, **_kw: None)
    _own_the_machine(monkeypatch, True)
    monkeypatch.setattr(merge_mod, "run_restore", fake_run_restore)
    monkeypatch.setattr(artifact_mod, "read_volume_backup", lambda *a, **k: _staged())
    monkeypatch.setattr(artifact_mod, "cleanup_staging", lambda staged: None)

    src = tmp_path / "src"
    src.mkdir()
    mgr = VolumeBackupManager()
    snapshots: list[dict] = []
    real_on_prog = mgr._on_prog
    mgr._on_prog = lambda p: (snapshots.append(dict(p)), real_on_prog(p))

    mgr.start_restore(str(src), "pw")
    st = _wait(mgr)
    assert st["state"] == "done"

    merge_steps = [p for p in snapshots if p.get("phase") == "merging"]
    reindex_steps = [p for p in snapshots if p.get("phase") == "reindexing"]
    assert merge_steps and merge_steps[-1]["merge_step"] == 1 and merge_steps[-1]["merge_steps"] == 14
    assert len(reindex_steps) == 2
    # "own_the_machine" now rides every own-the-machine-mode progress dict
    # (Session A §4) -- assert on the fields this test actually cares about
    # rather than exact dict equality, so it doesn't churn on that addition.
    assert reindex_steps[0]["reindex_done"] == 3 and reindex_steps[0]["reindex_total"] == 10
    assert reindex_steps[-1]["reindex_done"] == 10 and reindex_steps[-1]["reindex_total"] == 10
    assert all(p.get("own_the_machine") is True for p in reindex_steps + merge_steps)


def test_restore_pauses_collection_around_the_whole_operation_and_resumes(tmp_path, monkeypatch):
    """'Import owns the machine' (field-feedback Session A §4, ruled): a real
    volume restore pauses background collection BEFORE reassembly starts and
    resumes it only AFTER the whole operation (reassemble+merge+reindex+
    cleanup) finishes -- proven by call ORDER, not just presence."""
    import src.backup.artifact as artifact_mod
    import src.backup.merge as merge_mod
    import src.scheduler.runner as sched_mod

    events: list[str] = []

    def _fake_pause(timeout=10.0, **_kw):
        events.append("pause")
        return True

    def _fake_resume(was_paused, **_kw):
        assert was_paused is True
        events.append("resume")

    def fake_run_restore(staged, *, commit, allow_unverified, **kw):
        events.append("restore")
        return {"committed": True}

    monkeypatch.setattr(sched_mod, "pause_for_exclusive_operation", _fake_pause)
    monkeypatch.setattr(sched_mod, "resume_after_exclusive_operation", _fake_resume)
    monkeypatch.setattr(merge_mod, "run_restore", fake_run_restore)
    monkeypatch.setattr(
        artifact_mod, "read_volume_backup",
        lambda *a, **k: (events.append("reassemble"), _staged())[1],
    )
    monkeypatch.setattr(artifact_mod, "cleanup_staging", lambda staged: events.append("cleanup"))

    src = tmp_path / "src"
    src.mkdir()
    mgr = VolumeBackupManager()
    mgr.start_restore(str(src), "pw")
    st = _wait(mgr)
    assert st["state"] == "done"
    assert events == ["pause", "reassemble", "restore", "cleanup", "resume"]


def test_restore_resumes_collection_even_when_the_restore_itself_fails(tmp_path, monkeypatch):
    """The resume is a finally-block guarantee: a genuine restore failure must
    still resume collection, never leave it paused forever."""
    import src.backup.artifact as artifact_mod
    import src.backup.merge as merge_mod
    import src.scheduler.runner as sched_mod

    events: list[str] = []
    monkeypatch.setattr(
        sched_mod, "pause_for_exclusive_operation",
        lambda timeout=10.0, **_kw: (events.append("pause"), True)[1],
    )
    monkeypatch.setattr(
        sched_mod, "resume_after_exclusive_operation",
        lambda was_paused, **_kw: events.append("resume"),
    )
    monkeypatch.setattr(artifact_mod, "read_volume_backup", lambda *a, **k: _staged())
    monkeypatch.setattr(artifact_mod, "cleanup_staging", lambda staged: None)

    def _boom(*a, **k):
        raise RuntimeError("simulated merge failure")

    monkeypatch.setattr(merge_mod, "run_restore", _boom)

    src = tmp_path / "src"
    src.mkdir()
    mgr = VolumeBackupManager()
    mgr.start_restore(str(src), "pw")
    st = _wait(mgr)
    assert st["state"] == "error"
    assert "simulated merge failure" in st["error"]
    assert events == ["pause", "resume"]  # resumed despite the failure


def test_an_artifact_carrying_large_files_places_them_after_the_merge_commits(
    tmp_path, monkeypatch
):
    """S6.2. The placement lives HERE rather than in the merge because it is not a
    database operation and must not be undone by a merge abort -- so this is the one
    place that proves an artifact carrying files actually puts them back.

    It also pins the ORDER: after the commit, because a restore that failed should leave
    the machine as it found it, and a placement is not rolled back by a transaction."""
    import src.backup.artifact as artifact_mod
    import src.backup.folder_backup as fb_mod
    import src.backup.merge as merge_mod
    import src.scheduler.runner as sched_mod

    order: list[str] = []
    staged = _staged(tmp_path / "staging")
    staged.file_members = [{"name": "blobs/wiki_dumps/x", "category": "wiki_dumps", "rel": "x"}]

    monkeypatch.setattr(sched_mod, "pause_for_exclusive_operation", lambda timeout=10.0, **_kw: True)
    monkeypatch.setattr(sched_mod, "resume_after_exclusive_operation", lambda was_paused, **_kw: None)
    monkeypatch.setattr(artifact_mod, "read_volume_backup", lambda *a, **k: staged)
    monkeypatch.setattr(artifact_mod, "cleanup_staging", lambda s: None)
    monkeypatch.setattr(
        merge_mod, "run_restore",
        lambda *a, **k: (order.append("merge"), {"committed": True})[1],
    )

    def fake_place(staging_dir, file_members, **kw):
        order.append("place")
        assert Path(staging_dir) == tmp_path / "staging"
        assert list(file_members) == staged.file_members
        return {"placed": 1, "skipped": 0}

    monkeypatch.setattr(fb_mod, "place_artifact_file_members", fake_place)

    src = tmp_path / "src"
    src.mkdir()
    mgr = VolumeBackupManager()
    mgr.start_restore(str(src), "pw")
    st = _wait(mgr)
    assert st["state"] == "done"
    assert order == ["merge", "place"], "placed only once the corpus merge has committed"
    assert st["summary"]["report"]["file_members"] == {"placed": 1, "skipped": 0}


def test_a_failed_placement_never_costs_the_restore_that_already_committed(
    tmp_path, monkeypatch
):
    """The negative twin, and the reason it is best-effort: the corpus is the thing that
    must not be lost, and a wiki dump that did not land is re-downloadable. So a raising
    placement leaves the run DONE -- and says so in the report, because a silent partial
    placement is exactly the failure the folder restore's own caveat exists to prevent."""
    import src.backup.artifact as artifact_mod
    import src.backup.folder_backup as fb_mod
    import src.backup.merge as merge_mod
    import src.scheduler.runner as sched_mod

    staged = _staged(tmp_path / "staging")
    staged.file_members = [{"name": "blobs/wiki_dumps/x", "category": "wiki_dumps", "rel": "x"}]
    monkeypatch.setattr(sched_mod, "pause_for_exclusive_operation", lambda timeout=10.0, **_kw: True)
    monkeypatch.setattr(sched_mod, "resume_after_exclusive_operation", lambda was_paused, **_kw: None)
    monkeypatch.setattr(artifact_mod, "read_volume_backup", lambda *a, **k: staged)
    monkeypatch.setattr(artifact_mod, "cleanup_staging", lambda s: None)
    monkeypatch.setattr(merge_mod, "run_restore", lambda *a, **k: {"committed": True})

    def _boom(*a, **k):
        raise OSError("the external drive went away")

    monkeypatch.setattr(fb_mod, "place_artifact_file_members", _boom)

    src = tmp_path / "src"
    src.mkdir()
    mgr = VolumeBackupManager()
    mgr.start_restore(str(src), "pw")
    st = _wait(mgr)
    assert st["state"] == "done", "a good merge is not thrown away over a file copy"
    fmr = st["summary"]["report"]["file_members"]
    assert fmr["placed"] == 0 and "the external drive went away" in fmr["error"]


def test_an_artifact_carrying_nothing_does_not_reach_the_placement(tmp_path, monkeypatch):
    """Every artifact written before S6.2, and every one written since without the option:
    the placement must not run at all, so a restore of an ordinary backup is byte for byte
    the operation it was."""
    import src.backup.artifact as artifact_mod
    import src.backup.folder_backup as fb_mod
    import src.backup.merge as merge_mod
    import src.scheduler.runner as sched_mod

    monkeypatch.setattr(sched_mod, "pause_for_exclusive_operation", lambda timeout=10.0, **_kw: True)
    monkeypatch.setattr(sched_mod, "resume_after_exclusive_operation", lambda was_paused, **_kw: None)
    monkeypatch.setattr(artifact_mod, "read_volume_backup", lambda *a, **k: _staged(tmp_path))
    monkeypatch.setattr(artifact_mod, "cleanup_staging", lambda s: None)
    monkeypatch.setattr(merge_mod, "run_restore", lambda *a, **k: {"committed": True})

    def _never(*a, **k):
        raise AssertionError("the placement must not run for an artifact carrying nothing")

    monkeypatch.setattr(fb_mod, "place_artifact_file_members", _never)

    src = tmp_path / "src"
    src.mkdir()
    mgr = VolumeBackupManager()
    mgr.start_restore(str(src), "pw")
    st = _wait(mgr)
    assert st["state"] == "done"
    assert "file_members" not in st["summary"]["report"]


def test_a_pause_hiccup_never_aborts_the_restore(tmp_path, monkeypatch):
    """Best-effort, never load-bearing: if pausing collection itself raises,
    the restore must still proceed to completion. ALSO proves the
    concurrency-skeptic fix (2026-07-24, MEDIUM): when the pause raised, the
    scheduler's real state is UNKNOWN -- it may still be running -- so nothing
    ever claimed ownership, and the restore must fall back to the conservative,
    pre-existing defaults (reindex_workers=None, merge_cache_mb=None) rather
    than still claiming all cores + an enlarged cache on the unverified
    premise that nothing else is competing for them.

    (2026-07-30: the knobs now read OWNERSHIP rather than the pause's return, so
    the unowned state is pinned explicitly instead of relying on whatever the
    process-global scheduler happened to hold -- the direction that protects a
    live scrape is exactly the one that must not be left to chance.)"""
    import src.backup.artifact as artifact_mod
    import src.backup.merge as merge_mod
    import src.scheduler.runner as sched_mod

    def _boom_pause(*_a, **_k):  # the pause takes claim= since R383: a stub without it raised TypeError, not this fault
        raise RuntimeError("scheduler singleton is in a weird state")

    captured = {}

    def fake_run_restore(staged, *, commit, allow_unverified, reindex_workers=None, merge_cache_mb=None, **kw):
        captured["reindex_workers"] = reindex_workers
        captured["merge_cache_mb"] = merge_cache_mb
        return {"committed": True}

    monkeypatch.setattr(sched_mod, "pause_for_exclusive_operation", _boom_pause)
    monkeypatch.setattr(sched_mod, "resume_after_exclusive_operation", lambda was_paused, **_kw: None)
    _own_the_machine(monkeypatch, False)
    monkeypatch.setattr(artifact_mod, "read_volume_backup", lambda *a, **k: _staged())
    monkeypatch.setattr(artifact_mod, "cleanup_staging", lambda staged: None)
    monkeypatch.setattr(merge_mod, "run_restore", fake_run_restore)

    src = tmp_path / "src"
    src.mkdir()
    mgr = VolumeBackupManager()
    mgr.start_restore(str(src), "pw")
    st = _wait(mgr)
    assert st["state"] == "done"  # the restore completed despite the pause hiccup
    assert captured["reindex_workers"] is None, "no all-cores claim when exclusivity was never confirmed"
    assert captured["merge_cache_mb"] is None, "no enlarged cache when exclusivity was never confirmed"


@pytest.mark.parametrize("exclusive", [True, False])
def test_restore_passes_a_wide_reindex_commit_batch_only_when_it_owns_the_machine(
    tmp_path, monkeypatch, exclusive
):
    """Field report 2026-07-29: a 50,000-article import quoted a multi-hour re-index.

    ``reindex_commit_batch`` was the ONE own-the-machine knob this call site never
    passed, so ``merge.run_restore`` fell back to ``OO_REINDEX_COMMIT_BATCH``'s default
    of 1 -- one commit, hence one fsync through the SQLCipher codec, PER ARTICLE, for
    every merged article.

    Pinned in BOTH directions, because the conservative side is the one that protects a
    live scrape: a wide batch holds the single-writer gate across the batch, which is
    free only when this process OWNS the machine. When nothing owns it the call must
    pass None and let the conservative env default apply -- exactly like its two
    siblings (``reindex_workers`` / ``merge_cache_mb``).

    2026-07-30: the parameter is OWNERSHIP, not the pause's return value. Gating on
    the latter was a second, independent defect behind the same field report -- it is
    False on a fresh install (nothing was running to stop) and False for every item of
    an import queue (the queue's window already paused collection), so on exactly the
    two paths a large import actually takes, all three knobs silently reverted to
    their conservative defaults, ``reindex_commit_batch`` to 1 among them.
    """
    import src.backup.artifact as artifact_mod
    import src.backup.merge as merge_mod
    import src.scheduler.runner as sched_mod

    captured = {}

    def fake_run_restore(
        staged, *, commit, allow_unverified, reindex_commit_batch=None,
        reindex_workers=None, merge_cache_mb=None, **kw,
    ):
        captured["reindex_commit_batch"] = reindex_commit_batch
        captured["reindex_workers"] = reindex_workers
        return {"committed": True}

    # The pause deliberately returns False in BOTH cases -- the fresh-install /
    # queued-item shape, where nothing was running to stop. Ownership is the fact
    # under test, and it must decide the knobs on its own.
    monkeypatch.setattr(sched_mod, "pause_for_exclusive_operation", lambda timeout=10.0, **_kw: False)
    monkeypatch.setattr(sched_mod, "resume_after_exclusive_operation", lambda was_paused, **_kw: None)
    _own_the_machine(monkeypatch, exclusive)
    monkeypatch.setattr(merge_mod, "run_restore", fake_run_restore)
    monkeypatch.setattr(artifact_mod, "read_volume_backup", lambda *a, **k: _staged())
    monkeypatch.setattr(artifact_mod, "cleanup_staging", lambda staged: None)

    src = tmp_path / "src"
    src.mkdir()
    mgr = VolumeBackupManager()
    mgr.start_restore(str(src), "pw")
    assert _wait(mgr)["state"] == "done"

    if exclusive:
        batch = captured["reindex_commit_batch"]
        assert batch is not None and batch > 1, (
            "an exclusive import must batch its re-index commits, not fsync per article"
        )
        assert batch == merge_mod.import_reindex_commit_batch()
    else:
        assert captured["reindex_commit_batch"] is None, (
            "never hold the write gate across a wide batch while a pass may still be running"
        )


def test_import_reindex_commit_batch_is_wide_by_default_and_env_overridable(monkeypatch):
    """The knob itself: a sane wide default, an env override, and never below 1
    (a 0/negative override would be a division-by-zero-shaped footgun downstream)."""
    from src.backup.merge import import_reindex_commit_batch

    monkeypatch.delenv("OO_IMPORT_REINDEX_COMMIT_BATCH", raising=False)
    assert import_reindex_commit_batch() == 200

    monkeypatch.setenv("OO_IMPORT_REINDEX_COMMIT_BATCH", "50")
    assert import_reindex_commit_batch() == 50

    monkeypatch.setenv("OO_IMPORT_REINDEX_COMMIT_BATCH", "0")
    assert import_reindex_commit_batch() == 1

    monkeypatch.setenv("OO_IMPORT_REINDEX_COMMIT_BATCH", "not-a-number")
    assert import_reindex_commit_batch() == 200, "a junk override degrades to the default"
