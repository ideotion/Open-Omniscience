"""Row 498 (R861 d): an import item whose own job was paused or stopped from outside the queue is never "done".

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The task manager's folder-backup row (and Settings' folder controls) pause the large-data restore, and the newsletter row
pauses a newsletter import, while the queue waits on them. ``_await`` returns on "paused", so the queue used to record the
item "done" with a partial result and go on. Now: the item reads "stopped", its summary says it ended part way and is
incomplete, the queue stops at it, and nothing retries it (only that job's own Resume continues it).
"""

from __future__ import annotations

import pytest

from src.backup.import_queue import ImportQueueManager


class _FakeJob:
    def __init__(self, state: str, **extra):
        self._st = {"state": state, **extra}
        self.started: list = []

    def start(self, *a, **kw):
        self.started.append((a, kw))
        return self._st

    def status(self):
        return dict(self._st)

    def cancel(self):
        pass


@pytest.mark.parametrize("state", ["paused", "cancelled"])
def test_a_restore_paused_from_its_own_row_reads_part_way(tmp_path, monkeypatch, state):
    job = _FakeJob(state, progress={"restored": 3, "skipped": 0})
    monkeypatch.setattr("src.backup.folder_backup.get_folder_manager", lambda: job)
    mgr = ImportQueueManager(state_path=tmp_path / "q.json")
    out = mgr._run_blobs({"path": str(tmp_path), "categories": []})
    assert out["paused_part_way"] is True and out["sub_state"] == state
    assert out["incomplete"] is True
    assert out["restored"] == 3


def test_a_restore_that_finished_is_not_part_way(tmp_path, monkeypatch):
    """NEGATIVE SPACE: a completed restore keeps today's summary."""
    job = _FakeJob("done", progress={"restored": 3, "skipped": 0, "incomplete": False})
    monkeypatch.setattr("src.backup.folder_backup.get_folder_manager", lambda: job)
    mgr = ImportQueueManager(state_path=tmp_path / "q.json")
    out = mgr._run_blobs({"path": str(tmp_path), "categories": []})
    assert out["paused_part_way"] is False and out["incomplete"] is False


def test_a_newsletter_import_paused_from_its_own_row_reads_part_way(tmp_path, monkeypatch):
    job = _FakeJob("paused", tally={"stored": 2})
    monkeypatch.setattr("src.ingest.import_job.get_import_manager", lambda: job)
    mgr = ImportQueueManager(state_path=tmp_path / "q.json")
    out = mgr._run_newsletters({"path": str(tmp_path)})
    assert out == {"tally": {"stored": 2}, "sub_state": "paused", "paused_part_way": True}
    job2 = _FakeJob("done", tally={"stored": 2})
    monkeypatch.setattr("src.ingest.import_job.get_import_manager", lambda: job2)
    assert mgr._run_newsletters({"path": str(tmp_path)})["paused_part_way"] is False


def _run_queue(tmp_path, monkeypatch, summaries):
    # The data folder through the environment, never by patching src.paths.data_dir: a module first imported while the patch
    # is on (src.backup.artifact, by the run) binds the lambda for good and later tests read this test's folder.
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    import src.backup.volume_job as vj

    monkeypatch.setattr(vj, "start_reindex_drain", lambda: (False, "stubbed in test"))
    calls: list[str] = []

    def _fake_run_item(self, item, *, hold=False):
        calls.append(item["path"])
        return summaries[len(calls) - 1]

    monkeypatch.setattr(ImportQueueManager, "_run_item", _fake_run_item)
    mgr = ImportQueueManager(state_path=tmp_path / "q.json")
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    mgr.start([{"kind": "blobs", "path": str(a)}, {"kind": "blobs", "path": str(b)}], passphrase="")
    mgr._thread.join(timeout=30)
    assert not mgr._thread.is_alive()
    return mgr.status(), calls


def test_the_queue_stops_at_a_part_way_item_and_never_reads_done(tmp_path, monkeypatch):
    st, calls = _run_queue(tmp_path, monkeypatch, [
        {"restored": 3, "paused_part_way": True, "sub_state": "paused", "incomplete": True},
        {"restored": 9, "paused_part_way": False, "sub_state": "done"},
    ])
    assert len(calls) == 1, "the queue stops at the part-way item; the next one never runs"
    states = [it["state"] for it in st["items"]]
    assert states[0] == "stopped" and states[1] == "cancelled"
    assert st["state"] == "stopped"


def test_a_queue_whose_items_all_finished_still_reads_done(tmp_path, monkeypatch):
    """NEGATIVE SPACE: the flag must not stop a run whose sub-jobs all finished."""
    st, calls = _run_queue(tmp_path, monkeypatch, [
        {"restored": 3, "paused_part_way": False, "sub_state": "done"},
        {"restored": 9, "paused_part_way": False, "sub_state": "done"},
    ])
    assert len(calls) == 2
    assert [it["state"] for it in st["items"]] == ["done", "done"]
    assert st["state"] == "done"


def test_the_import_summary_says_part_way_for_both_kinds_in_every_language():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    js = (root / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    later = " The items after it were not imported; add them to the queue again."
    paused = "Paused before it finished, so only part of it was imported. Resume this part from its row in the task manager."
    stopped = "Stopped before it finished, so only part of it was imported; import this part again."
    keys = (paused + later, stopped + later, paused, stopped)
    for key in keys:
        assert js.count(f't("{key}")') == 1, key
    # only a paused sub-job has a Resume on its row: the resume clause rides on that state alone
    assert 'sm.sub_state === "paused"' in js
    # the later-items sentence only when an item came after it (for the last item it would be false)
    assert "function _uxImHasLater(items, it)" in js
    assert js.count("_uxPartWayLines(sm, t, _uxImHasLater(st.items, it))") == 2, "the blobs and newsletter summaries"
    # R861 c: the item's own row says it, and the Simple view keeps that row
    assert "_uxPartWayLines(it.summary, t, _uxImHasLater(items, it))" in js
    assert "const alertRow = !!(err || partWay ||" in js and "${err}${partWay}" in js
    old = "The import stopped here; resume this part from its row in the task manager."
    for p in sorted((root / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for key in keys:
            assert d.get(key), (p.name, key)
        assert not any(old in k for k in d), p.name
