"""Row 422 P1: the next corpus backup is staged while the one before it merges.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

What may not regress:
  * the staging is the restore's own reader, started only once the item in flight is past its own staging (the two
    never compete for the disk), handed to the next item's restore, and removed on every path where it is not used;
  * the free-space preflight counts the merge in flight (its working copy and safety copy), and a staging that does
    not fit is DECLINED with the preflight's own words naming the space short; the item then stages at its own turn;
  * nothing about it can fail an import: a failed or declined staging leaves the item to stage as before;
  * a backup that would be skipped as already merged is not staged ahead; ``OO_IMPORT_PRESTAGE=0`` turns it off;
  * the stream reader stops between volumes when asked, and the restore job removes a staging it was handed and
    did not use.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.backup.import_queue import PRESTAGE_WHAT, ImportQueueManager


class _MergingVolumes:
    """A volume manager whose restore reports a few polls of 'merging' before it ends."""

    def __init__(self, polls: int = 6) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._polls = polls
        self._left = 0

    def start_restore(self, path, passphrase, **kw):
        self.calls.append((path, kw))
        self._left = self._polls
        return {}

    def status(self):
        if self._left > 0:
            self._left -= 1
            return {"state": "running", "progress": {"phase": "merging", "merge_step": 1}}
        return {"state": "done", "summary": {"report": {"plan": {}}}, "progress": {"phase": "done"}}

    def cancel(self):
        self._left = 0


@pytest.fixture()
def env(tmp_path, monkeypatch):
    import src.backup.artifact as A
    import src.backup.merge as M
    import src.backup.stream_backup as SB
    import src.backup.volume_job as VJ
    import src.backup.volumes as V
    import src.scheduler.runner as R

    monkeypatch.setattr(R, "pause_for_exclusive_operation", lambda *a, **k: True)
    monkeypatch.setattr(R, "resume_after_exclusive_operation", lambda *a, **k: None)
    vols = _MergingVolumes()
    monkeypatch.setattr(VJ, "get_volume_manager", lambda: vols)
    # Row 838: the run's end starts the app's re-index drain, a background job of its own that would outlive the test;
    # nothing here is about the drain (tests/test_restore_collector_exit.py stands it in the same way).
    monkeypatch.setattr(VJ, "start_reindex_drain", lambda: (False, "test"))
    monkeypatch.setattr(V, "load_manifest", lambda p: {"kind": SB.STREAM_KIND})
    monkeypatch.setattr(M, "artifact_source_digest", lambda p: f"digest-of-{Path(p).name}")
    monkeypatch.setattr(M, "find_completed_import", lambda d: None)
    reads: list[dict] = []
    cleaned: list[Path] = []

    def _read(src, pw, **kw):
        d = tmp_path / f"staged-{Path(src).name}"
        d.mkdir(exist_ok=True)
        reads.append({"src": Path(src).as_posix(), **kw})
        return SimpleNamespace(staging_dir=d, stage_a_timings={})

    monkeypatch.setattr(A, "read_volume_backup", _read)
    monkeypatch.setattr(A, "cleanup_staging", lambda staged: cleaned.append(Path(staged.staging_dir)))
    monkeypatch.setattr(ImportQueueManager, "_merge_in_flight_reserve", staticmethod(lambda src: 123 << 20))
    keys_seen: list[str] = []

    def _opens(src, key):
        keys_seen.append(key)
        return bool(key)

    monkeypatch.setattr(SB, "backup_key_opens", _opens)
    mgr = ImportQueueManager(state_path=tmp_path / "q.json")
    mgr._checkpoint_k = 1
    yield SimpleNamespace(mgr=mgr, vols=vols, reads=reads, cleaned=cleaned, tmp=tmp_path, keys_seen=keys_seen)
    _end_the_queue_thread(mgr)


#: Row 1010: the bound for a hang, never the expected duration. Three tests here take 7.2 to 9.7 s on an idle Linux
#: machine and the old 10 s clock failed them on a loaded macOS runner ("queue never finished"). The wait below ends on
#: the run's own completion, so a healthy run costs nothing extra; this only decides how long a genuine hang is given.
_DRAIN_BOUND_S = 120.0


def _end_the_queue_thread(mgr) -> None:
    """Row 838: the run's ``import-queue`` thread is this test's, and it ends here, under the test's patches. ``_drain`` returns
    when the state leaves "running", which the run reaches before its thread has finished (the window closes, the drain
    hand-off and the claim's release follow), so without this join the thread runs on into the next test in the worker.
    A run the test left going (a failure mid-way) is stopped first; a thread still alive after that fails the test."""
    t = mgr._thread
    if t is None:
        return
    t.join(timeout=_DRAIN_BOUND_S)  # row 1010: the bound for a hang, not the run's expected length
    if t.is_alive():
        mgr.stop()
        t.join(timeout=_DRAIN_BOUND_S)
    assert not t.is_alive(), "the import-queue thread outlived its test"




def _drain(mgr, timeout=_DRAIN_BOUND_S):
    """Wait for the run to leave "running", on the run itself rather than on a clock.

    The manager exposes no state-change event, so the run's ``import-queue`` thread is the completion signal: each
    turn joins it briefly, and the state is read again. A thread that ended while the state still says "running" is
    a run that will never finish, and fails at once instead of waiting out the bound."""
    end = time.monotonic() + timeout
    while (status := mgr.status())["state"] == "running":
        t = mgr._thread
        if t is not None and not t.is_alive() and mgr.status()["state"] == "running":
            raise AssertionError("the import-queue thread ended while the queue still reads running")
        if time.monotonic() >= end:
            raise AssertionError(f"queue never finished within {timeout:.0f} s (the bound for a hang, row 1010)")
        if t is not None:
            t.join(0.05)
        else:
            time.sleep(0.02)
    return status


def _items(*names: str) -> list[dict]:
    return [{"kind": "corpus", "path": f"/b/{n}"} for n in names]


def test_the_next_backup_is_staged_under_the_merge_and_handed_to_its_restore(env):
    env.mgr.start(_items("1", "2", "3"), passphrase="pw")
    assert _drain(env.mgr)["state"] == "done"
    assert [c[0] for c in env.vols.calls] == ["/b/1", "/b/2", "/b/3"]
    assert "prestaged" not in env.vols.calls[0][1], "the first item stages itself"
    for path, kw in env.vols.calls[1:]:
        assert Path(kw["prestaged"].staging_dir).name == f"staged-{Path(path).name}"
    assert [r["src"] for r in env.reads] == ["/b/2", "/b/3"]
    for r in env.reads:
        assert r["reserve_bytes"] == 123 << 20 and r["reserve_what"] == PRESTAGE_WHAT
    notes = [it["summary"].get("prestage") for it in env.mgr._items]
    assert notes[0] is None and notes[1]["used"] is True and notes[2]["used"] is True
    assert env.cleaned == [], "a staging handed over is the restore's to remove"


def test_a_staging_that_does_not_fit_is_declined_with_the_space_named(env, monkeypatch):
    import src.backup.artifact as A

    def _short(src, pw, **kw):
        raise A.BackupSpaceError(
            f"Not enough free space for the {kw['reserve_what']}: needs about 9 GB, only 4 GB free at /data."
        )

    monkeypatch.setattr(A, "read_volume_backup", _short)
    env.mgr.start(_items("1", "2"), passphrase="pw")
    assert _drain(env.mgr)["state"] == "done"
    assert "prestaged" not in env.vols.calls[1][1], "declined: the item stages at its own turn"
    note = env.mgr._items[1]["summary"]["prestage"]
    assert note["used"] is False and note["reason"] == "space"
    assert "needs about 9 GB, only 4 GB free" in note["detail"] and PRESTAGE_WHAT in note["detail"]


def test_a_failed_staging_costs_nothing_and_names_no_detail(env, monkeypatch):
    import src.backup.artifact as A

    def _boom(src, pw, **kw):
        raise OSError(f"volume unreadable, passphrase {pw}")

    monkeypatch.setattr(A, "read_volume_backup", _boom)
    env.mgr.start(_items("1", "2"), passphrase="secret words")
    assert _drain(env.mgr)["state"] == "done"
    assert [c[0] for c in env.vols.calls] == ["/b/1", "/b/2"]
    note = env.mgr._items[1]["summary"]["prestage"]
    assert note == {"used": False, "reason": "failed"}
    assert "secret words" not in Path(env.tmp / "q.json").read_text(encoding="utf-8")


def test_a_stop_removes_a_staging_no_item_took(env):
    env.vols._polls = 10_000  # the first item merges until stopped
    env.mgr.start(_items("1", "2"), passphrase="pw")
    end = time.time() + 5
    while not env.reads and time.time() < end:
        time.sleep(0.02)
    assert env.reads, "the second backup was staged while the first merged"
    time.sleep(0.1)
    env.mgr.stop()
    _drain(env.mgr)
    assert [c[0] for c in env.vols.calls] == ["/b/1"]
    assert [p.name for p in env.cleaned] == ["staged-2"]
    from src.backup.stream_backup import _ACTIVE_STAGING

    assert not any("staged-2" in s for s in _ACTIVE_STAGING), "removed, it leaves the sweep's registry"


def test_an_already_merged_or_duplicate_backup_is_not_staged_ahead(env, monkeypatch):
    import src.backup.merge as M

    monkeypatch.setattr(M, "artifact_source_digest", lambda p: "same-digest")
    env.mgr.start(_items("1", "2"), passphrase="pw")
    _drain(env.mgr)
    assert env.reads == []
    assert env.mgr._items[1]["summary"]["prestage"] == {"used": False, "reason": "already-merged"}

    monkeypatch.setattr(M, "artifact_source_digest", lambda p: f"d-{p}")
    monkeypatch.setattr(M, "find_completed_import", lambda d: {"batch_id": 1})
    env.mgr.start(_items("3", "4"), passphrase="pw")
    _drain(env.mgr)
    assert env.reads == []


def test_the_switch_turns_it_off(env, monkeypatch):
    monkeypatch.setenv("OO_IMPORT_PRESTAGE", "0")
    env.mgr.start(_items("1", "2"), passphrase="pw")
    _drain(env.mgr)
    assert env.reads == [] and all("prestaged" not in kw for _p, kw in env.vols.calls)
    assert "prestage" not in env.mgr._items[1]["summary"]


@pytest.mark.parametrize("before", [{"phase": "reassembling"}, {"phase": "merging"}, {"phase": "prepare_staged"}])
def test_nothing_is_staged_before_the_item_in_flight_is_inside_its_merge(env, before):
    phase = {"now": before}

    def _status():
        if phase["now"] == "done":
            return {"state": "done", "summary": {"report": {}}, "progress": {"phase": "done"}}
        return {"state": "running", "progress": dict(phase["now"])}

    env.vols.status = _status  # type: ignore[method-assign]
    env.mgr.start(_items("1", "2"), passphrase="pw")
    time.sleep(0.6)
    assert env.reads == []
    phase["now"] = "done"
    _drain(env.mgr)


def test_only_a_corpus_item_next_in_line_is_staged(env):
    env.mgr.start(
        [{"kind": "corpus", "path": "/b/1"}, {"kind": "legacy", "path": "/b/x.oobak"},
         {"kind": "corpus", "path": "/b/2", "include_newsletters": False}],
        passphrase="pw",
    )
    _drain(env.mgr)
    assert env.reads == []


# --------------------------------------------------------------------------- #
# The reader and the restore job
# --------------------------------------------------------------------------- #
def _tiny_set(tmp: Path) -> Path:
    from src.backup.stream_backup import CorpusSource, MemberFile, _no_freeze, write_stream_backup

    corpus = tmp / "corpus.db"
    con = sqlite3.connect(corpus)
    con.execute("CREATE TABLE articles(id INTEGER PRIMARY KEY, content TEXT)")
    con.executemany("INSERT INTO articles(content) VALUES(?)", [("x" * 3000,) for _ in range(300)])
    con.commit()
    con.close()
    side = tmp / "app_settings.json"
    side.write_text("{}", encoding="utf-8")
    dest = tmp / "dest"
    write_stream_backup(
        dest, "pw",
        corpus_source=CorpusSource(path=corpus, member_name="corpus.db", encrypted=False, freeze=_no_freeze),
        side_members=[MemberFile("app_settings.json", "state", side)], volume_size=65536,
    )
    return dest


def test_the_reader_stops_between_volumes_and_leaves_no_staging(tmp_path):
    from src.backup.stream_backup import read_stream_backup
    from src.backup.volumes import VolumeStopped

    dest = _tiny_set(tmp_path)
    root = tmp_path / "st"
    root.mkdir()
    with pytest.raises(VolumeStopped):
        read_stream_backup(dest, "pw", staging_root=root, include_merge_budget=False, should_stop=lambda: True)
    assert not any(root.iterdir())


def test_the_preflight_counts_the_reserve_and_names_it(tmp_path, monkeypatch):
    import src.backup.folder_backup as FB
    from src.backup.artifact import BackupSpaceError
    from src.backup.stream_backup import read_stream_backup

    dest = _tiny_set(tmp_path)
    root = tmp_path / "st"
    root.mkdir()
    monkeypatch.setattr(FB, "free_bytes", lambda p: 200 * 1024 * 1024)
    staged = read_stream_backup(dest, "pw", staging_root=root, include_merge_budget=False)  # fits on its own
    from src.backup.artifact import cleanup_staging

    cleanup_staging(staged)
    with pytest.raises(BackupSpaceError) as ei:
        read_stream_backup(
            dest, "pw", staging_root=root, include_merge_budget=False,
            reserve_bytes=1 << 30, reserve_what=PRESTAGE_WHAT,
        )
    assert PRESTAGE_WHAT in str(ei.value) and "free" in str(ei.value)


def test_the_restore_job_removes_a_staging_it_was_handed_and_did_not_use(tmp_path, monkeypatch):
    import src.backup.artifact as A
    from src.backup.volume_job import VolumeBackupManager

    removed: list[object] = []
    monkeypatch.setattr(A, "cleanup_staging", lambda s: removed.append(s))
    staged = SimpleNamespace(staging_dir=tmp_path / "pre")
    src = tmp_path / "set"
    src.mkdir()
    mgr = VolumeBackupManager()
    mgr.start_restore(str(src), "pw", prestaged=staged, _restore_fn=lambda p, pw: {"ok": True})
    # The handed-in staging goes in the run's ``finally``, AFTER the state left "running": wait for the thread itself,
    # or the read below can land between the two (seen on CI as ``[] == [staged]``). Row 1010: the join is the
    # completion signal, bounded only for a hang, and a thread still alive at the bound fails here, never later.
    assert mgr._thread is not None
    mgr._thread.join(timeout=_DRAIN_BOUND_S)
    assert not mgr._thread.is_alive(), "the restore thread outlived the hang bound"
    assert removed == [staged]


def test_the_reserve_is_the_safety_copy_and_the_merges_growth(tmp_path, monkeypatch):
    import src.backup.sqlite_backup as SQ
    import src.backup.volumes as V

    live = tmp_path / "live.db"
    live.write_bytes(b"\0" * 4096)
    monkeypatch.setattr(SQ, "live_db_path", lambda: live)
    monkeypatch.setattr(V, "load_manifest", lambda p: {"members": [
        {"role": "corpus", "plaintext_bytes": 10_000}, {"role": "state", "plaintext_bytes": 7},
        {"role": "file", "plaintext_bytes": 50_000}, {"role": "lane", "plaintext_bytes": 300}]})
    # the safety copy, everything the backup brings (large files and living-source stores included), and a quarter
    # of its corpus again for the scratch file and the journal (both security reads, 2026-11-25)
    assert ImportQueueManager._merge_in_flight_reserve(tmp_path) == 4096 + 10_000 + 7 + 50_000 + 300 + 2_500

    monkeypatch.setattr(V, "load_manifest", lambda p: {"members": []})
    assert ImportQueueManager._merge_in_flight_reserve(tmp_path) >= 1 << 60, "no corpus size known: nothing ahead"

    def _boom():
        raise OSError("unreadable")

    monkeypatch.setattr(SQ, "live_db_path", _boom)
    assert ImportQueueManager._merge_in_flight_reserve(tmp_path) >= 1 << 60, "an unknown size stages nothing ahead"


# --- Plan's two conditions on P1 (2026-11-25) ------------------------------------------------------------------------


def test_nothing_is_staged_for_a_backup_whose_passphrase_this_run_does_not_hold(env, monkeypatch):
    """Passphrases are never stored: the next backup is staged ahead only with a key the run holds in memory for it, and
    only once that key opens its first volume. Without one, no staging file is made; the item stages at its own turn."""
    items = _items("1", "2")
    items[0]["passphrase"] = "only-for-the-first"
    env.mgr.start(items)
    assert _drain(env.mgr)["state"] == "done"
    assert env.reads == [], "no read of the second backup before its turn"
    assert not list(env.tmp.glob("staged-*")), "no staging file"
    assert env.mgr._items[1]["summary"]["prestage"] == {"used": False, "reason": "no-passphrase"}
    assert "prestaged" not in env.vols.calls[1][1]


def test_a_key_that_does_not_open_the_next_backup_stages_nothing(env, monkeypatch):
    import src.backup.stream_backup as SB

    monkeypatch.setattr(SB, "backup_key_opens", lambda src, key: False)
    env.mgr.start(_items("1", "2"), passphrase="pw")
    assert _drain(env.mgr)["state"] == "done"
    assert env.reads == [] and not list(env.tmp.glob("staged-*"))
    assert env.mgr._items[1]["summary"]["prestage"]["reason"] == "no-passphrase"


def test_the_key_check_reads_nothing_without_a_key_and_writes_nothing(tmp_path):
    from src.backup.stream_backup import backup_key_opens

    src = _tiny_set(tmp_path)
    before = sorted((p.name, p.stat().st_size) for p in src.iterdir())
    assert backup_key_opens(src, "") is False
    assert backup_key_opens(src, "not the passphrase") is False
    assert backup_key_opens(src, "pw") is True
    assert sorted((p.name, p.stat().st_size) for p in src.iterdir()) == before
    assert backup_key_opens(tmp_path / "no-such-set", "pw") is False


def _real_cleanup(monkeypatch, env):
    """Staging folders really removed, so the test can look at the disk rather than at a list."""
    import shutil

    import src.backup.artifact as A

    def _rm(staged):
        env.cleaned.append(Path(staged.staging_dir))
        shutil.rmtree(staged.staging_dir, ignore_errors=True)

    monkeypatch.setattr(A, "cleanup_staging", _rm)


def test_a_queue_stopped_while_the_next_backup_is_being_staged_leaves_no_staging(env, monkeypatch):
    import shutil

    import src.backup.artifact as A
    from src.backup.volumes import VolumeStopped

    _real_cleanup(monkeypatch, env)
    started = __import__("threading").Event()

    def _slow(src, pw, **kw):
        d = env.tmp / f"staged-{Path(src).name}"
        d.mkdir()
        (d / "partial.vol").write_bytes(b"x" * 4096)
        started.set()
        while not kw["should_stop"]():
            time.sleep(0.01)
        shutil.rmtree(d)  # what the real reader does when it stops between volumes (tested below on a real set)
        raise VolumeStopped("stopped")

    monkeypatch.setattr(A, "read_volume_backup", _slow)
    env.vols._polls = 10_000
    env.mgr.start(_items("1", "2"), passphrase="pw")
    assert started.wait(5)
    t_stop = time.time()
    env.mgr.stop()
    _drain(env.mgr)
    assert time.time() - t_stop < 5, "a Stop never waits for a staging taken ahead"
    end = time.time() + 5
    while list(env.tmp.glob("staged-*")) and time.time() < end:
        time.sleep(0.02)
    assert not list(env.tmp.glob("staged-*")), "the worker removed its own folder once let go"
    from src.backup.stream_backup import _ACTIVE_STAGING

    assert not any("staged-" in s for s in _ACTIVE_STAGING)


def test_a_refused_item_leaves_no_staging_behind(env, monkeypatch):
    """The next item is refused at its own start: the staging taken for it is removed, on disk and in the registry."""
    _real_cleanup(monkeypatch, env)
    real_start = env.vols.start_restore

    def _start(path, passphrase, **kw):
        if path == "/b/2":
            env.vols.calls.append((path, kw))
            raise ValueError("refused: the live store cannot take a restore now")
        return real_start(path, passphrase, **kw)

    monkeypatch.setattr(env.vols, "start_restore", _start)
    env.mgr.start(_items("1", "2"), passphrase="pw")
    _drain(env.mgr)
    assert [c[0] for c in env.vols.calls] == ["/b/1", "/b/2"]
    assert "prestaged" in env.vols.calls[1][1], "it was staged ahead and handed over"
    assert [p.name for p in env.cleaned] == ["staged-2"]
    assert not list(env.tmp.glob("staged-*"))
    from src.backup.stream_backup import _ACTIVE_STAGING

    assert not any("staged-" in s for s in _ACTIVE_STAGING)


def test_an_item_in_flight_that_is_refused_never_strands_the_next_staging(env, monkeypatch):
    """The item merging is refused by its restore: whatever the run then does, the staging taken for the next one is
    handed to it or removed. Never left on disk."""
    _real_cleanup(monkeypatch, env)
    polls = {"n": 0}
    real_status = env.vols.status

    def _status():
        st = real_status()
        if st["state"] == "done" and not polls["n"]:
            polls["n"] = 1
            return {"state": "done", "summary": {"report": {"refused": "the backup's corpus is damaged"}},
                    "progress": {"phase": "done"}}
        return st

    monkeypatch.setattr(env.vols, "status", _status)
    env.mgr.start(_items("1", "2"), passphrase="pw")
    _drain(env.mgr)
    handed = [kw["prestaged"] for _p, kw in env.vols.calls if kw.get("prestaged") is not None]
    on_disk = list(env.tmp.glob("staged-*"))
    assert len(handed) + len(env.cleaned) == 1
    assert on_disk == [Path(h.staging_dir) for h in handed], "only a staging an item took may remain (its restore owns it)"


# --- the two security reads (2026-11-25) ------------------------------------------------------------------------------


def test_a_stop_while_a_staging_step_runs_long_does_not_wait_for_it(env, monkeypatch):
    """The export or seal of the next backup can take minutes with no stop point inside it: the run ends at once and
    the worker removes its staging when the step returns."""
    import threading

    import src.backup.artifact as A

    _real_cleanup(monkeypatch, env)
    release = threading.Event()
    entered = threading.Event()

    def _long_step(src, pw, **kw):
        d = env.tmp / f"staged-{Path(src).name}"
        d.mkdir()
        entered.set()
        release.wait(30)  # a step that never asks should_stop
        return SimpleNamespace(staging_dir=d, stage_a_timings={})

    monkeypatch.setattr(A, "read_volume_backup", _long_step)
    env.vols._polls = 10_000
    env.mgr.start(_items("1", "2"), passphrase="pw")
    assert entered.wait(5)
    t0 = time.time()
    env.mgr.stop()
    st = _drain(env.mgr)
    assert time.time() - t0 < 5 and st["state"] != "running"
    assert list(env.tmp.glob("staged-*")), "still being made"
    release.set()
    end = time.time() + 5
    while list(env.tmp.glob("staged-*")) and time.time() < end:
        time.sleep(0.02)
    assert not list(env.tmp.glob("staged-*")), "removed by its worker once the step returned"
    from src.backup.stream_backup import _ACTIVE_STAGING

    assert not any("staged-" in s for s in _ACTIVE_STAGING)


def test_a_thread_that_cannot_start_costs_the_next_item_nothing(env, monkeypatch):
    import threading

    real_start = threading.Thread.start

    def _start(self):
        if self.name == "import-prestage":
            raise RuntimeError("can't start new thread")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _start)
    env.mgr.start(_items("1", "2", "3"), passphrase="pw")
    st = _drain(env.mgr)
    assert st["state"] == "done"
    assert [c[0] for c in env.vols.calls] == ["/b/1", "/b/2", "/b/3"]
    assert all(it.get("state") == "done" for it in env.mgr._items)
    assert env.reads == []


def test_a_folder_changed_since_it_was_staged_is_staged_again_at_its_turn(env, monkeypatch):
    import src.backup.merge as M

    _real_cleanup(monkeypatch, env)
    import threading

    def _digest(p):
        # the staging records what its worker read; at the hand-over (another thread) the folder answers another
        if Path(p).name == "2" and threading.current_thread().name != "import-prestage":
            return "digest-2-replaced"
        return f"digest-{Path(p).name}"

    monkeypatch.setattr(M, "artifact_source_digest", _digest)
    env.mgr.start(_items("1", "2"), passphrase="pw")
    _drain(env.mgr)
    assert env.reads, "it was staged ahead"
    assert "prestaged" not in env.vols.calls[1][1], "not handed over: the folder changed"
    assert env.mgr._items[1]["summary"]["prestage"] == {"used": False, "reason": "changed-since-staged"}
    assert not list(env.tmp.glob("staged-*"))


def test_a_damaged_next_backup_is_not_repaired_under_the_merge(env, monkeypatch):
    import src.backup.artifact as A
    from src.backup.stream_backup import NeedsRepair

    seen = {}

    def _damaged(src, pw, **kw):
        seen.update(kw)
        raise NeedsRepair("a volume of this backup is damaged or missing; it is repaired at its own turn")

    monkeypatch.setattr(A, "read_volume_backup", _damaged)
    env.mgr.start(_items("1", "2"), passphrase="pw")
    _drain(env.mgr)
    assert seen["repair"] is False
    assert env.mgr._items[1]["summary"]["prestage"] == {"used": False, "reason": "needs-repair"}


def test_short_memory_beside_the_merge_stages_nothing(env, monkeypatch):
    import src.backup.merge as M

    def _short():
        raise M.MergeError("not enough memory")

    monkeypatch.setattr(M, "check_memory_before_staging", _short)
    env.mgr.start(_items("1", "2"), passphrase="pw")
    _drain(env.mgr)
    assert env.reads == []
    assert env.mgr._items[1]["summary"]["prestage"] == {"used": False, "reason": "memory"}


def test_the_reader_asks_the_free_space_again_before_every_volume_under_a_reserve(tmp_path, monkeypatch):
    import src.backup.artifact as A
    from src.backup.stream_backup import read_stream_backup

    src = _tiny_set(tmp_path)
    asked: list[int] = []
    real = A.preflight_free_space

    def _spy(target, needed, *, what, **_kw):
        asked.append(needed)
        if len(asked) > 2:  # the merge in flight took the space after the staging began
            raise A.BackupSpaceError(f"Not enough free space for the {what}: needs about 2 GB, only 1 GB free at /d.")
        return real(target, needed, what=what)

    monkeypatch.setattr(A, "preflight_free_space", _spy)
    staging_root = tmp_path / "stage-root"
    staging_root.mkdir()
    with pytest.raises(A.BackupSpaceError):
        read_stream_backup(src, "pw", staging_root, include_merge_budget=False, reserve_bytes=1024, reserve_what=PRESTAGE_WHAT)
    assert len(asked) >= 3
    assert not [p for p in staging_root.iterdir() if p.name.startswith(".restore-")], "the partial staging went with it"


def test_a_standalone_restore_stopped_during_its_staging_reads_cancelled():
    import inspect

    from src.backup import volume_job

    src = inspect.getsource(volume_job.VolumeBackupManager._run_restore)
    assert "except VolumeStopped:" in src and 'raise RestoreAborted("the import was stopped while its backup' in src
