"""Row 1663: an import's steps move inside one big backup, never go back, and no time is shown that nobody measured."""

from __future__ import annotations

import json
import os

import pytest

from src.backup import import_progress as ip
from src.backup import runlog
from src.backup.import_queue import ImportQueueManager

UNITS = ip.plan_units()
P = len(UNITS) - sum(u.startswith("merge_step:") for u in UNITS) + 1
MERGE_AT = next(i for i, u in enumerate(UNITS) if u.startswith("merge_step:")) + 1
MERGE_N = sum(u.startswith("merge_step:") for u in UNITS)


def _p(index, **kw):
    return {"phase": "x", "phase_index": index, "phase_total": P, **kw}


def _merging(step, **kw):
    return _p(MERGE_AT, merge_step=step, merge_steps=MERGE_N, **kw) | {"phase": "merging"}


def test_the_units_are_the_restores_own_plan():
    from src.backup.merge import _merge_steps, restore_stage_plan
    from src.backup.volume_job import _RESTORE_MANAGER_PHASES, defer_reindex

    plan = restore_stage_plan(commit=True, reindex_imported=not defer_reindex())
    assert len(_RESTORE_MANAGER_PHASES) + len(plan) == P
    assert len(_merge_steps()) + 1 == MERGE_N  # and the search index, as merge_corpus counts it
    held = restore_stage_plan(commit=True, hold_after_merge=True)
    assert ip.plan_units(len(_RESTORE_MANAGER_PHASES) + len(held))[-1] == held[-1]


def test_every_step_of_a_backup_moves_the_count_by_one_and_only_up():
    walk = [_p(i) for i in range(1, MERGE_AT)] + [_merging(s) for s in range(MERGE_N + 1)]
    walk += [_p(i) for i in range(MERGE_AT + 1, P + 1)]
    got = [ip.position(p)[0] for p in walk]
    assert got[0] == 0 and got[-1] == len(UNITS) - 1
    # the end of the last table step and the start of the next phase are one place
    assert got == sorted(got) and sorted(set(got)) == list(range(len(UNITS)))


def test_one_big_backup_in_its_fourth_table_step_is_not_at_zero():
    """The field report: stage 5 of 18, table step 3 of 28 finished, circle at 0 %."""
    item = {"kind": "corpus", "state": "running"}
    ip.note(item, _merging(3))
    done, total = ip.run_steps([item], False)
    assert (done, total) == (MERGE_AT - 1 + 3, len(UNITS) + 1)
    assert 0 < done < total


def test_a_late_or_empty_reading_never_lowers_it():
    item = {"kind": "corpus", "state": "running"}
    ip.note(item, _merging(9))
    before = ip.run_steps([item], False)
    for p in ({}, {"phase": "merging", "phase_total": P}, _p(1), _p(0), _merging(2), {"phase": "cancelled"}, _p(P + 5)):
        ip.note(item, p)
        assert ip.run_steps([item], False) == before
    item["state"] = "error"
    assert ip.run_steps([item], False) == before


def test_the_total_never_moves_and_a_finished_run_is_whole():
    items = [{"kind": "corpus", "state": "queued"}, {"kind": "blobs", "state": "queued"}, {"kind": "corpus", "state": "queued"}]
    seen = [ip.run_steps(items, False)]
    for it in items:
        it["state"] = "running"
        if it["kind"] == "corpus":
            for i in range(1, P + 1):
                ip.note(it, _p(i))
                seen.append(ip.run_steps(items, False))
        it["state"] = "done"
        seen.append(ip.run_steps(items, False))
    seen.append(ip.run_steps(items, True))
    assert len({t for _d, t in seen}) == 1
    assert [d for d, _t in seen] == sorted(d for d, _t in seen)
    assert seen[-1][0] == seen[-1][1] and seen[-2][0] == seen[-2][1] - 1


def test_a_held_backups_shorter_plan_fills_its_own_share():
    from src.backup.merge import restore_stage_plan

    total = 2 + len(restore_stage_plan(commit=True, hold_after_merge=True))
    item = {"kind": "corpus", "state": "running"}
    ip.note(item, {"phase_index": total, "phase_total": total})
    done, of = ip.run_steps([item], False)
    assert 0.9 * of < done <= of - 2  # near its end: its last step is open, and the search index


# -- the comparison ---------------------------------------------------------- #
def _journal(d, name, *, size=1000, outcome="ok", end=500.0, extra=()):
    recs = [
        {"ev": "run_begin", "t": "2026-12-16T10:07:24+00:00", "el_s": 0.0, "run_id": name},
        {"ev": "import_scale", "el_s": 5.0, "staged_bytes": size},
        {"ev": "stage_end", "name": "prepare_staged", "el_s": 9.0, "seconds": 4.0},
        {"ev": "merge_step_tick", "el_s": 50.0},
        {"ev": "stage_end", "name": "merge_step:keywords", "el_s": 100.0, "seconds": 90.0},
        {"ev": "stage_end", "name": "report_json_write", "el_s": 470.0, "seconds": 1.0},
        {"ev": "stage_end", "name": "swap", "el_s": 480.0, "seconds": 1.0},
        *([{"ev": "run_end", "el_s": end, "outcome": outcome}] if outcome else []),
        *extra,
    ]
    (d / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")


@pytest.fixture
def logs(tmp_path, monkeypatch):
    d = tmp_path / "run_logs"
    d.mkdir()
    monkeypatch.setattr(runlog, "run_logs_dir", lambda: d)
    return d


def test_the_comparison_is_the_finished_import_nearest_in_size(logs):
    _journal(logs, "imp-20261201T000000Z-aaaaaa", size=100)
    _journal(logs, "imp-20261202T000000Z-bbbbbb", size=900, end=700.0)
    _journal(logs, "imp-20261203T000000Z-cccccc", size=1000, outcome="error")
    _journal(logs, "imp-20261204T000000Z-dddddd", size=1000, outcome=None)
    _journal(logs, "imp-20261205T000000Z-eeeeee", size=1000, extra=[{"ev": "settled_after_end", "outcome": "discarded"}])
    (logs / "imp-20261206T000000Z-ffffff.jsonl").write_bytes(b"\xff\xfe not a journal")
    past = ip.nearest_past_import(1000)
    assert past["bytes"] == 900 and past["after"]["merge_step:keywords"] == 600.0
    assert ip.nearest_past_import(None) is None


def test_a_held_import_is_compared_with_held_ones_only(logs):
    """At K = 3 most backups end before the swap: their short ending says nothing about a full one."""
    _journal(logs, "imp-20261201T000000Z-aaaaaa", size=5000)
    _journal(logs, "imp-20261202T000000Z-bbbbbb", size=1000)
    held = logs / "imp-20261202T000000Z-bbbbbb.jsonl"
    held.write_text("".join(ln + "\n" for ln in held.read_text(encoding="utf-8").splitlines() if '"swap"' not in ln), encoding="utf-8")
    assert ip.nearest_past_import(1000)["bytes"] == 5000
    assert ip.nearest_past_import(1000, held=True)["bytes"] == 1000
    # refused at its check: its run ends "ok" too, but it never reached the library
    held.write_text("".join(ln + "\n" for ln in held.read_text(encoding="utf-8").splitlines() if '"report_json_write"' not in ln), encoding="utf-8")
    assert ip.nearest_past_import(1000, held=True) is None
    from src.backup.merge import restore_stage_plan

    n = 2 + len(restore_stage_plan(commit=True, hold_after_merge=True))
    assert ip.is_held({"phase_index": 5, "phase_total": n}) and not ip.is_held(_merging(1)) and not ip.is_held({})


@pytest.mark.parametrize("bad", [
    {"ev": "run_end", "el_s": float("inf"), "outcome": "ok"},
    {"ev": "run_end", "el_s": float("nan"), "outcome": "ok"},
    {"ev": "run_end", "el_s": 1.7e308, "outcome": "ok"},
    {"ev": "run_begin", "t": "2026-12-16T10:07:24+00:00 and more", "el_s": 0},
    {"ev": "run_begin", "t": "not a date", "el_s": 0},
    {"ev": "run_begin", "t": "2026-W51-3", "el_s": 0},
    {"ev": "import_scale", "el_s": 1, "staged_bytes": 10**400},
    {"ev": "import_scale", "el_s": 1, "staged_bytes": True},
])
def test_a_damaged_journal_hides_only_itself(logs, bad):
    _journal(logs, "imp-20261201T000000Z-aaaaaa", size=10)
    _journal(logs, "imp-20261202T000000Z-bbbbbb", size=1000, extra=[bad])
    past = ip.nearest_past_import(1000)
    assert past["bytes"] == 10 and past["started_at"].startswith("2026-12-16")
    with open(logs / "imp-20261203T000000Z-cccccc.jsonl", "w", encoding="utf-8") as fh:
        fh.write("[" * 60_000)  # too deep to parse, inside the tail that is read first
    assert ip.nearest_past_import(1000)["bytes"] == 10


def test_a_bounded_number_of_journals_is_read(logs, monkeypatch):
    for i in range(12):
        _journal(logs, f"imp-202612{i + 1:02d}T000000Z-aaaaaa", size=1000)
    reads = []
    monkeypatch.setattr(ip, "_read_past", lambda p: reads.append(p.name))
    assert ip.nearest_past_import(1000) is None
    assert len(reads) == ip._PAST_RUNS and reads[0].startswith("imp-20261212")


def test_what_is_not_a_journal_of_the_app_is_never_opened(logs, monkeypatch):
    """A named pipe would hold the import queue for ever, and a file of gigabytes would fill the memory."""
    _journal(logs, "imp-20261201T000000Z-aaaaaa", size=100)
    _journal(logs, "imp-20261202T000000Z-bbbbbb", size=1000)
    big = logs / "imp-20261202T000000Z-bbbbbb.jsonl"
    monkeypatch.setattr(ip, "_MAX_JOURNAL_BYTES", big.stat().st_size - 1)
    if hasattr(os, "mkfifo"):
        os.mkfifo(logs / "imp-20261203T000000Z-cccccc.jsonl")
    (logs / "imp-20261204T000000Z-dddddd.jsonl").mkdir()
    opened = []
    monkeypatch.setattr(runlog, "ended_ok", lambda p, _real=runlog.ended_ok: opened.append(p.name[-12:-6]) or _real(p))
    assert ip.nearest_past_import(1000)["bytes"] == 100 and opened == ["aaaaaa"]


def test_no_finished_import_means_no_comparison(logs):
    assert ip.nearest_past_import(1000) is None
    _journal(logs, "imp-20261203T000000Z-cccccc", outcome="error")
    assert ip.nearest_past_import(1000) is None


def test_the_time_is_the_measured_step_and_a_past_fact_only(logs, monkeypatch):
    from src.monitoring import live_stats

    _journal(logs, "imp-20261202T000000Z-bbbbbb", size=900)
    past = ip.nearest_past_import(1000)
    step = {"label": "Filing keywords", "done": 4, "total": 10, "eta_seconds": 60.0}
    monkeypatch.setattr(live_stats, "step_now", lambda: step)
    at = UNITS.index("merge_step:keywords") - (MERGE_AT - 1)
    got = ip.time_left(_merging(at), past, 1000)
    assert got == {"step": step, "past": {"started_at": "2026-12-16T10:07:24+00:00", "bytes": 900, "seconds": 400.0, "this_bytes": 1000}}
    # a step the earlier import did not record, and a place that is not known: nothing to compare
    assert ip.time_left(_merging(at + 1), past, 1000)["past"] is None
    assert ip.time_left({"phase": "merging"}, past, 1000)["past"] is None
    # outside the merge the live step belongs to nothing
    assert ip.time_left(_p(P), past, 1000)["step"] is None


# -- the queue ----------------------------------------------------------------- #
def test_the_status_carries_the_steps_and_the_time(tmp_path, monkeypatch, logs):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    q = ImportQueueManager()
    assert (q.status()["steps_done"], q.status()["time_left"]) == (0, None)
    q._items = [{"id": "a", "kind": "corpus", "path": "/x", "label": "x", "state": "running"}]
    q._state, q._cursor = "running", 0
    q._live = live = {"state": "running", "progress": _merging(3)}
    q._note_stage(live)
    st = q.status()
    assert st["steps_done"] == MERGE_AT + 2 and st["steps_total"] == len(UNITS) + 1
    assert st["time_left"] == {"step": None, "past": None}
    # the figures of the run before (another size) are not shown beside this one
    q._past_import = ("imp-other", 5, {"started_at": "t", "bytes": 5, "after": dict.fromkeys(UNITS, 1.0)})
    assert q.status()["time_left"]["past"] is None
    q._live = {"state": "cancelled", "progress": {"phase": "cancelled"}}
    q._note_stage(q._live)
    assert q.status()["steps_done"] == MERGE_AT + 2


def test_a_discarded_group_does_not_take_the_count_back(tmp_path, monkeypatch):
    """K = 3: one held, its twin skipped, one refused at the swap. The group is thrown away; the circle stays."""
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    q = ImportQueueManager()
    q._items = [{"id": c, "kind": "corpus", "path": "/x", "label": c, "state": s}
                for c, s in zip("abcd", ("staged", "staged", "running", "queued"), strict=True)]
    q._state, q._cursor, q._run_id = "running", 2, "r1"
    before = q.status()["steps_done"]
    assert before == 2 * len(UNITS)
    for it in q._items[:3]:
        it["state"] = "discarded"
    assert q.status()["steps_done"] == before
    q._tuning_done, q._state, q._cursor = True, "done", -1
    st = q.status()
    assert before <= st["steps_done"] < st["steps_total"]  # and a run that lost backups is never whole
    q._run_id, q._items, q._tuning_done = "r2", [{"id": "a", "kind": "corpus", "state": "queued"}], False
    assert q.status()["steps_done"] == 0


def test_a_backup_that_has_not_ended_keeps_its_last_step_open():
    item = {"kind": "corpus", "state": "running", "steps_reached": 1.0}
    assert ip.run_steps([item], False) == (len(UNITS) - 1, len(UNITS) + 1)
    for bad in ("abc", float("nan"), [1], 1e308, True, -1):
        assert ip.run_steps([{"kind": "corpus", "state": "error", "steps_reached": bad}], False)[0] == 0


def test_the_queues_own_wait_records_the_steps_and_reads_the_comparison(monkeypatch, tmp_path):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    q, seen = ImportQueueManager(), []
    q._items, q._cursor = [{"id": "a", "kind": "corpus", "state": "running"}], 0
    monkeypatch.setattr(q, "_note_past", lambda st: seen.append(st))
    states = iter([{"state": "running", "progress": _merging(3)}, {"state": "done", "progress": {"phase": "done"}}])
    q._await(lambda: next(states), lambda: None, poll=0)
    assert len(seen) == 2 and ip.run_steps(q._items, False)[0] == MERGE_AT + 2


def test_the_earlier_imports_are_read_once_per_backup(monkeypatch, tmp_path):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    q, reads = ImportQueueManager(), []

    class Run:
        run_id, staged_bytes = "imp-1", None

    run = Run()
    monkeypatch.setattr(runlog, "active", lambda: run)
    monkeypatch.setattr(ip, "nearest_past_import", lambda size, held=False: reads.append(size))
    q._note_past({"progress": _merging(0)})
    assert reads == []  # the size is not known yet
    run.staged_bytes = 7
    q._note_past({"progress": _p(1)})
    for _ in range(3):
        q._note_past({"progress": _merging(1)})
    assert reads == [7]
    run = Run()
    run.run_id, run.staged_bytes = "imp-2", 9
    q._note_past({"progress": _merging(1)})
    assert reads == [7, 9]


def test_the_journal_remembers_the_size_it_was_told(monkeypatch, tmp_path):
    monkeypatch.setattr(runlog, "run_logs_dir", lambda: tmp_path)
    rl = runlog.begin("import", label="x")
    try:
        assert rl.staged_bytes is None
        runlog.milestone("import_scale", staged_bytes=123)
        assert rl.staged_bytes == 123
    finally:
        runlog.end("ok")


def test_a_running_import_never_reads_100_percent(monkeypatch):
    """45 backups are 2,026 steps: the last one, the search index, must not round away."""
    import src.api.jobs as jobs
    import src.backup.import_queue as iq

    class _Q:
        def status(self):
            return {"state": "running", "items_total": 45, "items_done": 45, "steps_done": 2025, "steps_total": 2026}

    monkeypatch.setattr(iq, "get_import_queue", lambda: _Q())
    (row,) = jobs._import_queue_jobs()
    assert row["progress"]["percent"] == 99.0
