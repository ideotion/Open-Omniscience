"""Row 790: diagnostics that hid the thing they were asked about (field read of 2026-12-06).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

(a) ``run-journal.json`` of 13.25 MB was LEFT OUT of a bundle by the 12 MB per-member cap, on the one machine that had run a mass
    import. It is thinned to fit now, oldest run first, and says what went.
(b) An import that was RUNNING when the bundle was taken read "incomplete, died_in_stage merge", and its staging folder "orphaned".
    The process that answers knows its own open run and its own registered staging, and says so.

(c) and (d) of the row are tested beside their modules (``test_qualification_export.py``, ``test_storage_composition.py``).
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from src.api.diagnostics import bundle
from src.backup import runlog, stream_backup
from src.monitoring import forensics, run_timeline

# ------------------------------------------------------------------ (a) the member degrades, it does not vanish


def _run(n_ticks: int, n_beats: int, *, pad: int = 200) -> dict:
    """One run's raw lines as ``raw_runs`` returns them: a begin, a merge with ``n_ticks`` tick lines, one error, an end."""
    milestones = [{"ev": "run_begin", "t": "2026-12-01T00:00:00Z", "kind": "import"}]
    milestones.append({"ev": "stage_begin", "name": "merge"})
    milestones += [{"ev": "merge_step", "step": i, "steps": n_ticks, "label": "x" * pad} for i in range(n_ticks)]
    milestones.append({"ev": "error", "cls": "MergeError", "msg": "refused"})
    milestones.append({"ev": "stage_end", "name": "merge", "seconds": 1.0})
    milestones.append({"ev": "run_end", "outcome": "error"})
    return {"milestones": milestones, "beats": [{"t": i, "el_s": i * 15, "pad": "y" * pad} for i in range(n_beats)]}


def _member(runs: dict) -> dict:
    return {"runs": [{"run_id": r} for r in runs], "detail": [{"run_id": r} for r in runs], "raw": runs, "complete": True}


def _size(value) -> int:
    return len(bundle._member_bytes(value))


def test_thinning_keeps_the_ends_of_a_repeated_kind_and_every_rare_line():
    entry = _run(1000, 1000)
    dropped = bundle._thin_run_raw(entry)
    kept = entry["milestones"]
    steps = [m["step"] for m in kept if m["ev"] == "merge_step"]
    assert steps == list(range(10)) + list(range(960, 1000)), "the first 10 and the last 40 ticks, in order"
    assert [m["ev"] for m in kept if m["ev"] != "merge_step"] == ["run_begin", "stage_begin", "error", "stage_end", "run_end"]
    assert dropped["milestones_dropped"] == 950 and dropped["milestones_dropped_by_kind"] == {"merge_step": 950}
    assert dropped["milestones_kept"] == len(kept)
    beats = [b["t"] for b in entry["beats"]]
    assert beats[-240:] == list(range(760, 1000)), "the newest 240 beats whole"
    assert len(beats) == 480 and beats == sorted(beats) and beats[0] == 0
    assert dropped["beats_dropped"] == 520 and dropped["beats_kept"] == 480


def test_stage_lines_are_counted_by_the_part_of_their_name_before_the_colon():
    entry = {"milestones": [{"ev": "stage_end", "name": f"merge_step:{i}"} for i in range(80)]
             + [{"ev": "stage_end", "name": "merge"}], "beats": []}
    dropped = bundle._thin_run_raw(entry)
    assert dropped["milestones_dropped_by_kind"] == {"stage_end merge_step:*": 30}
    assert entry["milestones"][-1] == {"ev": "stage_end", "name": "merge"}


def test_a_small_run_is_not_touched():
    entry = _run(20, 20)
    before = json.dumps(entry)
    assert bundle._thin_run_raw(entry) is None and json.dumps(entry) == before


def test_a_member_under_the_cap_is_left_exactly_as_it_is():
    out = _member({"new": _run(100, 100), "old": _run(100, 100)})
    before = json.dumps(out)
    bundle._fit_run_journal_member(out, 12 * 1024 * 1024)
    assert json.dumps(out) == before and "thinned_to_fit" not in out


def test_the_oldest_run_is_thinned_first_and_the_newest_stays_whole():
    # raw_runs lists the newest run first
    out = _member({"new": _run(600, 100), "mid": _run(600, 100), "old": _run(3000, 100)})
    whole = _size(out)
    cap = int(whole * 0.6)  # the old run's ticks are most of the member: thinning it alone is enough
    bundle._fit_run_journal_member(out, cap)
    note = out["thinned_to_fit"]
    assert note["runs"] == {"old": "thinned"} and note["runs_left_whole"] == ["new", "mid"]
    assert note["bytes_before"] == whole and note["bytes_after"] == _size({k: v for k, v in out.items() if k != "thinned_to_fit"})
    assert note["bytes_after"] <= cap and _size(out) <= cap
    assert len([m for m in out["raw"]["new"]["milestones"] if m["ev"] == "merge_step"]) == 600
    assert out["raw"]["old"]["thinned"]["milestones_dropped"] == 2950
    assert "OO_DIAG_MEMBER_MAX_MB" in note["how_to_get_it"]


def test_the_newest_run_is_thinned_too_when_the_older_ones_were_not_enough():
    out = _member({"new": _run(3000, 100), "old": _run(3000, 100)})
    cap = int(_size(out) * 0.3)
    bundle._fit_run_journal_member(out, cap)
    assert out["thinned_to_fit"]["runs"] == {"old": "thinned", "new": "thinned"}
    assert _size(out) <= cap
    assert out["raw"]["new"]["milestones"][0]["ev"] == "run_begin" and out["raw"]["new"]["milestones"][-1]["ev"] == "run_end"
    assert out["detail"] == [{"run_id": "new"}, {"run_id": "old"}], "the summaries are never cut"


def test_a_run_that_does_not_fit_even_thinned_loses_its_raw_lines_and_says_so():
    out = _member({"new": _run(40, 60, pad=4000), "old": _run(40, 60, pad=4000)})  # nothing repeats enough to thin
    cap = int(_size(out) * 0.6)
    bundle._fit_run_journal_member(out, cap)
    assert out["thinned_to_fit"]["runs"] == {"old": "raw lines dropped"}
    old = out["raw"]["old"]
    assert old["raw_lines_dropped"] is True and old["milestones_dropped"] == 45 and old["beats_dropped"] == 60
    assert len(out["raw"]["new"]["milestones"]) == 45
    assert _size(out) <= cap


def test_a_run_thinned_and_then_dropped_counts_every_line_it_lost():
    # 5,000 milestone lines (4,995 ticks and five rare lines) and 600 beats, against a 5,000-byte cap: thinning keeps 55 lines and
    # 480 beats, which still do not fit, so the raw lines go too. The counts are of the run's lines, not of what thinning had left.
    out = _member({"only": _run(4995, 600)})
    assert len(out["raw"]["only"]["milestones"]) == 5000
    bundle._fit_run_journal_member(out, 5000)
    only = out["raw"]["only"]
    assert out["thinned_to_fit"]["runs"] == {"only": "raw lines dropped"}
    assert only["raw_lines_dropped"] is True
    assert only["milestones_dropped"] == 5000 and only["beats_dropped"] == 600
    assert only["thinned_first"]["milestones_dropped"] == 4945 and only["thinned_first"]["beats_dropped"] == 120


def test_a_dropped_run_keeps_what_the_journal_reader_had_already_left_out():
    """The reader keeps at most so many beats and says how many it left out; dropping the raw lines must not lose that."""
    out = _member({"only": _run(4995, 600)})
    out["raw"]["only"]["beats_omitted"] = 6000
    out["raw"]["only"]["beats_note"] = "the oldest 6000 beat(s) of this run are not included here"
    out["raw"]["only"]["milestones_not_read"] = {"torn": 1}
    bundle._fit_run_journal_member(out, 5000)
    only = out["raw"]["only"]
    assert only["raw_lines_dropped"] is True and only["beats_dropped"] == 600
    assert only["beats_omitted"] == 6000 and "6000" in only["beats_note"] and only["milestones_not_read"] == {"torn": 1}


def test_the_cap_switched_off_thins_nothing():
    out = _member({"new": _run(3000, 3000)})
    bundle._fit_run_journal_member(out, 0)
    assert "thinned_to_fit" not in out and len(out["raw"]["new"]["beats"]) == 3000


@pytest.fixture()
def journals(tmp_path, monkeypatch):
    monkeypatch.setattr(runlog, "run_logs_dir", lambda: tmp_path / "run_logs")
    monkeypatch.setenv("OO_RUN_JOURNAL", "1")
    monkeypatch.setattr(runlog, "_BEAT_INTERVAL_S", 3600.0)
    runlog._CURRENT = None
    yield tmp_path / "run_logs"
    cur = runlog._CURRENT
    if cur is not None:
        cur.end("test-teardown")
    runlog._CURRENT = None


def _journal_with_ticks(n: int, label: str) -> str:
    rl = runlog.begin("import", label=label)
    for i in range(n):
        runlog.milestone("merge_step", durable=False, step=i, steps=n, label="p" * 300)
    runlog.end("ok")
    return rl.run_id


def test_the_member_built_from_real_journals_is_written_to_the_archive_not_left_out(journals, monkeypatch):
    """The whole path: journals on disk, the member's own builder, the archive's writer and its cap. Before row 790 this wrote
    ``run-journal.json.omitted.json`` and no journal at all."""
    first = _journal_with_ticks(1500, "older")
    second = _journal_with_ticks(1500, "newer")
    monkeypatch.setenv("OO_DIAG_MEMBER_MAX_MB", "0")
    whole = _size(bundle._run_journal_member())
    monkeypatch.setenv("OO_DIAG_MEMBER_MAX_MB", str(whole * 0.7 / 2**20))
    cap = bundle._all_diag_member_max_bytes()
    assert 0 < cap < whole

    member = bundle._scrubbed_member_value(bundle._run_journal_member())
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        written = bundle._write_member(zf, "run-journal.json", member)
    with zipfile.ZipFile(buf) as zf:
        assert zf.namelist() == ["run-journal.json"], "the member itself, not an omission record"
        got = json.loads(zf.read("run-journal.json"))
    assert written <= cap
    assert set(got["thinned_to_fit"]["runs"].values()) == {"thinned"}
    assert {r["run_id"] for r in got["runs"]} == {first, second} and len(got["detail"]) == 2
    for rid in got["thinned_to_fit"]["runs"]:
        assert got["raw"][rid]["thinned"]["milestones_dropped_by_kind"] == {"merge_step": 1450}
        evs = [m["ev"] for m in got["raw"][rid]["milestones"]]
        assert evs[0] == "run_begin" and evs[-1] == "run_end"


def test_every_run_on_disk_is_listed_and_the_limit_bounds_the_detail_only(journals):
    """A restore queue made 59 runs; the storage journal keeps 10 and this member listed its limit. One line a run is cheap."""
    from src.api.diagnostics.evals import run_journal

    ids = [_journal_with_ticks(1, f"r{i}") for i in range(5)]
    payload = json.loads(run_journal(download=False, limit=2).body)
    assert {r["run_id"] for r in payload["runs"]} == set(ids)
    assert len(payload["detail"]) == 2
    assert "5" in payload["detail_note"] and "2" in payload["detail_note"]


# ------------------------------------------------------------------ (b) a run that is running reads as running


def test_the_run_open_in_this_process_reads_running_not_died(journals):
    rl = runlog.begin("import", label="x")
    runlog.milestone("stage_begin", name="merge")
    info = runlog.summarise(rl.run_id)
    assert info["outcome"] == "running" and info["running"] is True and info["complete"] is False
    assert info["in_stage"] == "merge"
    assert "died_in_stage" not in info and "died_after_stage" not in info
    assert "killed" not in info["note"]
    assert [r["outcome"] for r in runlog.list_runs()] == ["running"]

    info["last_beat"] = {"el_s": 30.0}  # the sampler is parked in this fixture; the timeline reads the elapsed time off a beat
    line = run_timeline.analyse_run(info)
    assert line["outcome"] == "running" and line["running"] is True and line["in_stage"] == "merge"
    assert line["died_in_stage"] is None
    assert "still in it" in line["unaccounted_note"] and "never" not in line["unaccounted_note"]


def test_a_running_run_between_stages_names_the_last_stage_that_ended(journals):
    rl = runlog.begin("import", label="x")
    with runlog.stage("prepare_staged"):
        pass
    info = runlog.summarise(rl.run_id)
    assert info["outcome"] == "running" and info["in_stage"] is None and info["after_stage"] == "prepare_staged"


def test_a_journal_with_no_end_that_is_not_this_processs_open_run_still_reads_incomplete(journals):
    """The other side: the process that wrote it is gone (here: the ambient run is dropped without an end, as a kill leaves it)."""
    rl = runlog.begin("import", label="x")
    runlog.milestone("stage_begin", name="merge")
    rl._stop.set()
    runlog._CURRENT = None
    info = runlog.summarise(rl.run_id)
    assert info["outcome"] == "incomplete" and info["died_in_stage"] == "merge" and "running" not in info
    assert [r["outcome"] for r in runlog.list_runs()] == ["incomplete"]


def test_another_processs_open_run_is_not_called_running(journals, monkeypatch):
    rl = runlog.begin("import", label="x")
    monkeypatch.setattr(rl, "_pid", rl._pid + 1)  # as a forked child sees its parent's run
    assert runlog.is_running_here(rl.run_id) is False
    assert runlog.summarise(rl.run_id)["outcome"] == "incomplete"
    monkeypatch.undo()


def test_an_ended_run_keeps_its_outcome(journals):
    rl = runlog.begin("import", label="x")
    runlog.end("ok")
    assert runlog.is_running_here(rl.run_id) is False
    assert runlog.summarise(rl.run_id)["outcome"] == "ok"


def test_the_field_cut_keeps_the_running_stage_words():
    from src.api.diagnostics.field_import import projected

    kept = projected({"outcome": "running", "running": True, "in_stage": "merge_step:country codes", "after_stage": "merge"})
    assert kept == {"outcome": "running", "running": True, "in_stage": "merge_step:country codes", "after_stage": "merge"}


@pytest.fixture()
def dd(monkeypatch, tmp_path):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    return tmp_path


def test_a_live_jobs_staging_is_listed_as_in_use_not_orphaned(dd):
    live = dd / ".restore-live0001"
    live.mkdir()
    (live / "corpus.db").write_bytes(b"p" * 7000)
    dead = dd / ".restore-dead0002"
    dead.mkdir()
    (dead / "part").write_bytes(b"q" * 300)

    with stream_backup.active_staging(live):
        inv = forensics.data_dir_inventory()
        foot = forensics.storage_footprint()
    t = inv["totals"]
    assert [s["name"] for s in inv["live_staging"]] == [".restore-live0001"]
    assert inv["live_staging"][0]["plaintext_snapshot"] is True, "what it holds is still said"
    assert [s["name"] for s in inv["suspect_staging"]] == [".restore-dead0002"]
    assert t["live_staging_bytes"] == 7000 and t["orphaned_staging_bytes"] == 300
    assert t["other_bytes"] == 0, "the live staging is not moved into the unexplained remainder"
    line = next(c for c in foot["components"] if c["kind"] == "staging")
    assert line["bytes"] == 7300
    assert "7000 bytes in use" in line["detail"] and "300 bytes orphaned" in line["detail"]

    # the job ended (or the process died and another answers): the same folder is an orphan again
    after = forensics.data_dir_inventory()
    assert after["live_staging"] == [] and after["totals"]["orphaned_staging_bytes"] == 7300


def test_only_live_staging_reads_in_use_and_none_reads_as_before(dd):
    live = dd / ".bak-build-live0003"
    live.mkdir()
    (live / "x").write_bytes(b"p" * 50)
    with stream_backup.active_staging(live):
        line = next(c for c in forensics.storage_footprint()["components"] if c["kind"] == "staging")
    assert line["bytes"] == 50 and line["detail"].startswith("in use") and "orphaned" not in line["detail"]
    line = next(c for c in forensics.storage_footprint()["components"] if c["kind"] == "staging")
    assert line["detail"].startswith("orphaned = a crashed backup/restore left it")
