"""Rows 824 and 825: a discarded checkpoint group is said as discarded everywhere, and nothing of it is left "passed".

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A field queue at K = 3 had every group's checkpoint refused: the queue marked the held items "discarded", but each item's
own run journal had already ended "ok" (merged into the working copy) and nothing ever told it otherwise, so the journal,
the run timeline and the diagnostics read "ok" for items none of which reached the corpus. And an item SKIPPED as already
merged because its twin was in the open group stayed "done" after that group was thrown away, so it would never be
imported again. Synthetic queue, fake restore manager, synthetic journal files: nothing here opens a store.
"""

from __future__ import annotations

import json

import pytest

from src.backup import import_queue as iq
from src.backup import runlog
from src.backup.import_queue import ImportQueueManager

_IDS = ["imp-20261202T091012Z-aaa111", "imp-20261202T130000Z-bbb222", "imp-20261202T190257Z-ccc333"]


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr("src.paths.data_dir", lambda: tmp_path)
    monkeypatch.setattr(iq, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(iq, "_MANAGER", None)
    (tmp_path / "run_logs").mkdir()
    return tmp_path


@pytest.fixture(autouse=True)
def thrown_away_stays(monkeypatch):
    """Row 1822 lets the backups of a thrown-away group come again by themselves (tests/test_import_same_backup_twice.py). What is said
    of them until then, and for good after a Stop, is asked here."""
    monkeypatch.setattr(ImportQueueManager, "_once_more", lambda self, ended: iter(()))


def _journal(data, rid: str, outcome: str) -> None:
    lines = [
        {"ev": "run_begin", "t": "2026-12-02T09:10:12+00:00", "kind": "import", "label": "x"},
        {"ev": "run_end", "t": "2026-12-02T13:40:00+00:00", "outcome": outcome, "wall_s": 1.0, "beats": 0},
    ]
    (data / "run_logs" / f"{rid}.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")


class _Mgr:
    def __init__(self, outcomes):
        self.outcomes, self.cur = list(outcomes), {}

    def start_restore(self, path, _passphrase, **kw):
        self.cur = self.outcomes.pop(0)

    def status(self):
        return self.cur

    def cancel(self):
        pass


def _held(digest: str, rid: str) -> dict:
    return {"state": "done", "summary": {"held": True, "source_digest": digest, "report": {"held": True},
                                         "journal_run_id": rid}}


def _twin(digest: str, rid: str) -> dict:
    return {"state": "done", "summary": {"skipped": "already-merged", "source_digest": digest,
                                         "in_open_checkpoint_group": True, "journal_run_id": rid}}


_REFUSED = {"state": "error", "error": "another job still held the corpus when the restore reached the swap"}
_COMMITTED = {"state": "done", "summary": {"held": False, "source_digest": "d9", "report": {"committed": True}}}


def _drive(data, monkeypatch, outcomes, n=3):
    import src.backup.volume_job as vj

    mgr = _Mgr(outcomes)
    monkeypatch.setattr(vj, "get_volume_manager", lambda: mgr)
    gdir = data / ".restore-group-t"
    monkeypatch.setattr(iq, "_new_group_dir", lambda: (gdir.mkdir(exist_ok=True), gdir)[1])
    monkeypatch.setattr(ImportQueueManager, "_another_item_will_merge", lambda self, idx: True)
    monkeypatch.setattr(ImportQueueManager, "_persist_held_report", lambda self, it, by: None)
    monkeypatch.setattr(ImportQueueManager, "_tune_after_run", lambda self: None)
    q = ImportQueueManager(state_path=data / "import_queue.json")
    # Row 1100: the queue under test IS the process's manager, as in the app (``get_import_queue``). A second one built while this
    # one drives -- by any thread that asks "does an import run?" (keyword fan-out, bulk build), a straggler of an earlier test
    # included -- loads the queue file as it stood mid-run, and the diagnostics then read that copy (seen on Windows CI).
    monkeypatch.setattr(iq, "_MANAGER", q)
    q._items = [
        {"id": f"{i}-corpus", "kind": "corpus", "path": f"/private/backup-{i}", "label": f"private-label-{i}",
         "state": "queued", "started_at": None, "ended_at": None, "error": None, "summary": None}
        for i in range(n)
    ]
    monkeypatch.setenv("OO_IMPORT_CHECKPOINT_K", "3")
    q._drive()
    return q


def test_a_refused_checkpoint_marks_every_item_of_its_group_discarded_in_the_queue_and_its_journal(data, monkeypatch):
    _journal(data, _IDS[0], "ok")
    _journal(data, _IDS[1], "ok")
    q = _drive(data, monkeypatch, [_held("d1", _IDS[0]), _held("d2", _IDS[1]), _REFUSED])

    assert [it["state"] for it in q._items] == ["discarded", "discarded", "error"]
    assert [it.get("discarded_cause") for it in q._items[:2]] == ["group-item-failed"] * 2
    runs = {r["run_id"]: r for r in runlog.list_runs()}
    for rid in _IDS[:2]:
        assert runs[rid]["outcome"] == "discarded", "a discarded item's journal never reads ok"
        assert runs[rid]["outcome_at_end"] == "ok", "the run's own ending is kept beside it"
        s = runlog.summarise(rid)
        assert s["outcome"] == "discarded" and s["outcome_at_end"] == "ok"
        assert s["discarded"]["cause"] == "group-item-failed"
        assert "reason" not in s["discarded"], "the free-text reason stays in the journal file only"
    # Once per journal: a second discard of the same run writes nothing more.
    assert runlog.mark_discarded(_IDS[0], why="x", reason="y") is False
    text = (data / "run_logs" / f"{_IDS[0]}.jsonl").read_text(encoding="utf-8")
    assert text.count('"settled_after_end"') == 1


def test_a_committed_group_leaves_every_journal_ok(data, monkeypatch):
    """The negative-space twin: a group that lands is never called discarded."""
    _journal(data, _IDS[0], "ok")
    _journal(data, _IDS[1], "skipped-already-merged")
    q = _drive(data, monkeypatch, [_held("d1", _IDS[0]), _twin("d1", _IDS[1]), _COMMITTED])
    assert [it["state"] for it in q._items] == ["done", "done", "done"]
    runs = {r["run_id"]: r for r in runlog.list_runs()}
    assert runs[_IDS[0]]["outcome"] == "ok"
    assert runs[_IDS[1]]["outcome"] == "skipped-already-merged"
    assert "outcome_at_end" not in runs[_IDS[0]]


def test_a_twin_skipped_because_of_the_open_group_is_discarded_with_it(data, monkeypatch):
    """Row 825: the twin's backup was only in the working copy; when the group goes, so does it, and it reads
    "discarded" (import it again), never "done"."""
    _journal(data, _IDS[0], "ok")
    _journal(data, _IDS[1], "skipped-already-merged")
    q = _drive(data, monkeypatch, [_held("d1", _IDS[0]), _twin("d1", _IDS[1]), _REFUSED])
    assert [it["state"] for it in q._items] == ["discarded", "discarded", "error"]
    assert q._items[1]["discarded_reason"] == q._items[0]["discarded_reason"]
    runs = {r["run_id"]: r for r in runlog.list_runs()}
    assert runs[_IDS[1]]["outcome"] == "discarded"
    assert runs[_IDS[1]]["outcome_at_end"] == "skipped-already-merged"


def test_a_twin_of_a_group_still_open_when_the_run_ends_is_discarded_too(data, monkeypatch):
    q = _drive(data, monkeypatch, [_held("d1", _IDS[0]), _twin("d1", _IDS[1])], n=2)
    assert [it["state"] for it in q._items] == ["discarded", "discarded"]
    assert {it["discarded_cause"] for it in q._items} == {"run-ended-before-checkpoint"}


def test_a_twin_answered_from_the_live_corpus_is_never_discarded(data, monkeypatch):
    """A skip answered by the CORPUS (already durable) has nothing to do with the open group."""
    live_skip = {"state": "done", "summary": {"skipped": "already-merged", "source_digest": "d1",
                                              "in_open_checkpoint_group": False}}
    q = _drive(data, monkeypatch, [_held("d1", _IDS[0]), live_skip, _REFUSED])
    assert [it["state"] for it in q._items] == ["discarded", "done", "error"]


def test_after_a_restart_staged_items_and_their_twins_read_interrupted_never_discarded(data):
    """Whether the swap landed cannot be told after a kill (the commit was not recorded), so neither the queue nor the
    journal claims a loss: both say "interrupted", the twin the same as the item that held its backup."""
    _journal(data, _IDS[0], "ok")
    _journal(data, _IDS[1], "skipped-already-merged")
    (data / "import_queue.json").write_text(json.dumps({
        "state": "running",
        "items": [
            {"id": "0-corpus", "kind": "corpus", "path": "/a", "label": "one", "state": "staged",
             **{"summary": _held("d1", _IDS[0])["summary"]}},
            {"id": "1-corpus", "kind": "corpus", "path": "/b", "label": "two", "state": "done",
             **{"summary": _twin("d1", _IDS[1])["summary"]}},
            {"id": "2-corpus", "kind": "corpus", "path": "/c", "label": "three", "state": "running"},
        ],
    }), encoding="utf-8")
    q = ImportQueueManager(state_path=data / "import_queue.json")
    assert [it["state"] for it in q._items] == ["interrupted", "interrupted", "interrupted"]
    assert q._items[1]["interrupted_reason"] == q._items[0]["interrupted_reason"]
    assert "cannot be told" in q._items[0]["interrupted_reason"]
    assert "discarded_reason" not in q._items[0] and "discarded_reason" not in q._items[1]
    runs = {r["run_id"]: r for r in runlog.list_runs()}
    assert runs[_IDS[0]]["outcome"] == runs[_IDS[1]]["outcome"] == "interrupted"
    assert runlog.summarise(_IDS[1])["outcome"] == "interrupted"


def test_a_twin_of_an_item_discarded_during_the_run_by_an_older_build_reads_discarded_after_a_restart(data):
    (data / "import_queue.json").write_text(json.dumps({
        "state": "error",
        "items": [
            {"id": "0-corpus", "kind": "corpus", "path": "/a", "label": "one", "state": "discarded",
             "discarded_reason": "the group was thrown away", "summary": _held("d1", _IDS[0])["summary"]},
            {"id": "1-corpus", "kind": "corpus", "path": "/b", "label": "two", "state": "done",
             "summary": _twin("d1", _IDS[1])["summary"]},
        ],
    }), encoding="utf-8")
    q = ImportQueueManager(state_path=data / "import_queue.json")
    assert [it["state"] for it in q._items] == ["discarded", "discarded"]
    assert q._items[1]["discarded_reason"] == "the group was thrown away"


def test_the_discard_reason_never_leaves_in_an_exported_form(data, monkeypatch):
    """Privacy read: the verification-refused reason names the backup's label. The journal FILE keeps it (it holds the
    label in run_begin already); the summary, the run list, the Field data run journal and the zip's queue section never."""
    from src.api.diagnostics.field_import import (
        build_run_journal,
        import_queue_and_reports_for_bundle,
    )

    label = "private-label-q7zx"
    _journal(data, _IDS[0], "ok")
    q = ImportQueueManager(state_path=data / "import_queue.json")
    q._items = [{"id": "0-corpus", "kind": "corpus", "path": "/p", "label": "one", "state": "staged",
                 "summary": _held("d1", _IDS[0])["summary"]},
                {"id": "1-corpus", "kind": "corpus", "path": "/p2", "label": label, "state": "done", "summary": {}}]
    q._group = iq._CheckpointGroup(dir=data / ".restore-group-p", item_ids=["0-corpus"])
    q._after_item(q._items[1], {"held": False, "report": {"committed": False, "refused": "verification"}})
    assert q._items[0]["state"] == "discarded"
    assert label in q._items[0]["discarded_reason"], "the reason does name the refusing backup"
    assert label in (data / "run_logs" / f"{_IDS[0]}.jsonl").read_text(encoding="utf-8"), "the journal file keeps it"
    assert runlog.summarise(_IDS[0])["discarded"]["cause"] == "verification-refused"
    exported = {
        "summarise": runlog.summarise(_IDS[0]),
        "list_runs": runlog.list_runs(),
        "field_run_journal": build_run_journal(),
        "zip_queue_section": import_queue_and_reports_for_bundle(),
    }
    for name, form in exported.items():
        assert label not in json.dumps(form), name


@pytest.mark.parametrize("n", [65, 300])
def test_a_long_queue_still_exports_its_newest_item_rows(data, n):
    from src.api.diagnostics.field_import import (
        BUNDLE_IMPORT_QUEUE_MAX_BYTES,
        import_queue_and_reports_for_bundle,
    )

    (data / "import_queue.json").write_text(json.dumps({
        "state": "done",
        "items": [{"id": f"{i}-corpus", "kind": "corpus", "path": f"/p/{i}", "label": f"l{i}", "state": "done",
                   "summary": {"report": {"committed": True, "articles_merged": i}}} for i in range(n)],
    }), encoding="utf-8")
    queue = import_queue_and_reports_for_bundle()["import_queue"]
    rows = queue["items"]
    assert isinstance(rows, list) and rows, "rows are exported, never only a length"
    assert all(isinstance(r, dict) and r.get("state") == "done" for r in rows)
    assert rows[-1]["position"] == n, "the newest item is kept"
    shown = min(n, iq._DIAG_ITEMS_MAX)
    assert len(rows) + queue["items_dropped_to_fit"] == shown
    assert queue["items_not_shown"] == n - shown
    assert queue["items_total"] == n
    assert len(json.dumps(rows, separators=(",", ":"))) <= BUNDLE_IMPORT_QUEUE_MAX_BYTES


def test_mark_discarded_opens_only_an_existing_journal_by_a_well_formed_id(data):
    assert runlog.mark_discarded("../../etc/passwd", why="c", reason="r") is False
    assert runlog.mark_discarded(_IDS[2], why="c", reason="r") is False, "no journal: nothing is created"
    assert not (data / "run_logs" / f"{_IDS[2]}.jsonl").exists()


def test_the_diagnostics_carry_the_queue_state_as_numbers_and_tokens_only(data, monkeypatch):
    from src.api.diagnostics.field_import import import_queue_and_reports_for_bundle
    from src.backup.import_queue import queue_state_for_diagnostics

    _journal(data, _IDS[0], "ok")
    q = _drive(data, monkeypatch, [_held("d1", _IDS[0]), _twin("d1", _IDS[1]), _REFUSED])
    del q
    st = queue_state_for_diagnostics()
    assert st["items_total"] == 3
    assert st["by_state"] == {"discarded": 2, "error": 1}
    assert [r["state"] for r in st["items"]] == ["discarded", "discarded", "error"]

    out = import_queue_and_reports_for_bundle()
    queue = out["import_queue"]
    assert [r["state"] for r in queue["items"]] == ["discarded", "discarded", "error"]
    assert [r["discarded_cause"] for r in queue["items"][:2]] == ["group-item-failed"] * 2
    assert queue["items"][0]["run_id"] == _IDS[0] and queue["items"][1]["skipped"] == "already-merged"
    assert queue["items"][2]["has_error"] is True
    assert "import_reports" in out and out["import_reports"]["kind"] == "import-reports"
    flat = json.dumps(out)
    for private in ("private-label", "/private/backup", "another job still held", "NOT written"):
        assert private not in flat, private


def test_a_thread_asking_mid_run_reads_the_running_queue_not_a_copy_of_its_file(data, monkeypatch):
    """Row 1100: another thread asking for the queue while it drives (the keyword fan-out and the bulk build ask whether an import
    runs) gets the driving manager itself, so the diagnostics read afterwards see each item's final state."""
    from src.backup.import_queue import get_import_queue, queue_state_for_diagnostics

    asked = []
    start = _Mgr.start_restore

    def asking(self, path, pw, **kw):
        asked.append(get_import_queue())
        return start(self, path, pw, **kw)

    monkeypatch.setattr(_Mgr, "start_restore", asking)
    _journal(data, _IDS[0], "ok")
    q = _drive(data, monkeypatch, [_held("d1", _IDS[0]), _twin("d1", _IDS[1]), _REFUSED])
    assert asked and all(m is q for m in asked)
    assert queue_state_for_diagnostics()["by_state"] == {"discarded": 2, "error": 1}


def test_a_bundle_taken_after_a_restart_settles_the_queue_before_it_reads_it(data, monkeypatch):
    """Correctness read: no manager exists yet in a fresh process, and the file still says "staged"/"done". The zip's
    section builds the manager first, so it reads the settled states and the journals are marked by then."""
    from src.backup.import_queue import queue_state_for_diagnostics

    _journal(data, _IDS[0], "ok")
    _journal(data, _IDS[1], "skipped-already-merged")
    (data / "import_queue.json").write_text(json.dumps({
        "state": "running",
        "items": [
            {"id": "0-corpus", "kind": "corpus", "path": "/a", "label": "one", "state": "staged",
             "summary": _held("d1", _IDS[0])["summary"]},
            {"id": "1-corpus", "kind": "corpus", "path": "/b", "label": "two", "state": "done",
             "summary": _twin("d1", _IDS[1])["summary"]},
        ],
    }), encoding="utf-8")
    # A thread an earlier test left running may have asked "does an import run?" since the fixture, which builds a manager from the
    # folder as it stood then (row 1100, seen on Windows CI). Taken away once the queue file is written: whoever builds the next one
    # reads that file.
    monkeypatch.setattr(iq, "_MANAGER", None)
    st = queue_state_for_diagnostics()
    assert [r["state"] for r in st["items"]] == ["interrupted", "interrupted"]
    assert st["by_state"] == {"interrupted": 2}
    runs = {r["run_id"]: r for r in runlog.list_runs()}
    assert runs[_IDS[0]]["outcome"] == runs[_IDS[1]]["outcome"] == "interrupted"


def test_the_boot_path_builds_the_import_queue_after_promoting_the_journals():
    import ast
    import inspect

    import src.api.main as m

    src = inspect.getsource(m)
    promote, build = src.find("promote_incomplete_runs()"), src.find("get_import_queue()\n    except")
    assert 0 < promote < build, "the queue is settled at boot, after the run journals are promoted"
    ast.parse(src)


def test_the_storage_events_record_of_a_discarded_run_says_so(data, monkeypatch):
    """The fourth view: the storage-events journal's record of each run. It keeps the run's own outcome and gains
    ``settled`` and a one-word ``settled_cause``; the run that was not in the group is left as it was."""
    from src.monitoring import storage_events as se

    monkeypatch.setattr(se, "_path", lambda: data / "storage_events.json")
    monkeypatch.setattr(se, "FLUSH_DELAY_S", 0.02)
    se.reset_for_tests()
    try:
        for rid, outcome in ((_IDS[0], "ok"), (_IDS[1], "skipped-already-merged"), (_IDS[2], "ok")):
            note = se.run_started("import", via="volume-set")
            if rid != _IDS[2]:
                se.run_settleable(note, rid)
            se.run_ended(note, outcome)
        _journal(data, _IDS[0], "ok")
        q = _drive(data, monkeypatch, [_held("d1", _IDS[0]), _twin("d1", _IDS[1]), _REFUSED])
        assert [it["state"] for it in q._items] == ["discarded", "discarded", "error"]
        events = se.diagnostics_member(10_000_000)["kinds"]["run_import"]["events"]
        assert [e.get("outcome") for e in events] == ["ok", "skipped-already-merged", "ok"]
        assert [e.get("settled") for e in events] == ["discarded", "discarded", None]
        assert [e.get("settled_cause") for e in events] == ["group-item-failed", "group-item-failed", None]
        assert se.run_settled(_IDS[0], "discarded", why="group-item-failed") is False, "once"
        assert se.run_settled("not-a-run", "discarded") is False
    finally:
        se.reset_for_tests()
