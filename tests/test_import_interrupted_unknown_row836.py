"""Row 836: an import item killed while RUNNING its own swap path reads back as undecided after a restart.

The swap is an atomic, durable rename (``merge._replace_live_corpus``) and the queue file is not saved again until
the item returns, so a kill after the rename reads back as "running", exactly like a kill before it. Nothing in the
queue file tells the two apart, so such an item is said as undecided (cause ``app-stopped-before-commit-recorded``,
the same approved sentence as row 832's staged item). What the code CAN tell is a HELD item (checkpoint K > 1): its
restore returns before the commit path, so a kill cannot have changed the corpus, and it stays a plain interruption.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import threading

import pytest

from src.backup.import_queue import ImportQueueManager
from tests.wallclock_helpers import HANG_GUARD_S, wait_until

UNDECIDED = "app-stopped-before-commit-recorded"


def _killed_run(tmp_path, item: dict) -> dict:
    base = {
        "id": "0-x",
        "path": "/b/1",
        "label": "one",
        "state": "running",
        "started_at": 1.0,
        "ended_at": None,
        "error": None,
        "summary": None,
    }
    (tmp_path / "q.json").write_text(
        json.dumps({"state": "running", "cursor": 0, "items": [{**base, **item}]}), encoding="utf-8"
    )
    return ImportQueueManager(state_path=tmp_path / "q.json").status()


def test_a_committing_item_killed_mid_run_is_undecided(tmp_path):
    st = _killed_run(tmp_path, {"kind": "corpus", "commits_itself": True})
    it = st["items"][0]
    assert st["state"] == "interrupted"
    assert it["state"] == "interrupted"
    assert it["discarded_cause"] == UNDECIDED
    assert "cannot be told" in it["interrupted_reason"]
    assert not it.get("error")


def test_a_held_item_killed_mid_merge_stays_a_plain_interruption(tmp_path):
    """Killed where the swap cannot have started: a held merge never reaches the commit path."""
    it = _killed_run(tmp_path, {"kind": "corpus", "commits_itself": False})["items"][0]
    assert it["state"] == "interrupted"
    assert "discarded_cause" not in it and "interrupted_reason" not in it


def test_a_file_written_before_the_flag_is_undecided(tmp_path):
    """No flag: whether the item would have swapped is unknown, so the save is too (K = 1 is the common case)."""
    it = _killed_run(tmp_path, {"kind": "legacy"})["items"][0]
    assert it["discarded_cause"] == UNDECIDED


@pytest.mark.parametrize("kind", ["blobs", "newsletters"])
def test_kinds_with_no_swap_keep_their_plain_interruption(tmp_path, kind):
    it = _killed_run(tmp_path, {"kind": kind})["items"][0]
    assert it["state"] == "interrupted" and "discarded_cause" not in it


@pytest.fixture()
def queue(tmp_path, monkeypatch):
    import src.scheduler.runner as R

    monkeypatch.setattr(R, "pause_for_exclusive_operation", lambda *a, **k: True)
    monkeypatch.setattr(R, "resume_after_exclusive_operation", lambda *a, **k: None)
    return ImportQueueManager(state_path=tmp_path / "q.json")


@pytest.mark.parametrize("hold", [False, True])
def test_the_flag_is_saved_with_the_running_state(queue, tmp_path, monkeypatch, hold):
    """The flag must be on disk BEFORE the item's work starts, or a kill could not read it."""
    gate = threading.Event()
    seen: dict = {}

    def _run(item, *, hold=False):
        seen.update(json.loads((tmp_path / "q.json").read_text(encoding="utf-8"))["items"][0])
        gate.wait(timeout=HANG_GUARD_S)
        return {"report": {"plan": {}}}

    monkeypatch.setattr(queue, "_decide_hold", lambda idx, item: hold)
    monkeypatch.setattr(queue, "_run_corpus", _run)
    queue.start([{"kind": "corpus", "path": "/b/0"}])
    assert wait_until(lambda: bool(seen)), "the item never started"
    gate.set()
    assert wait_until(lambda: queue.status()["state"] != "running")
    assert seen["state"] == "running"
    assert seen["commits_itself"] is (not hold)
