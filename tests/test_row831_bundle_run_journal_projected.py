"""Row 831: the Diagnostics zip carries the run journals through the Field data projection, never raw.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``run-journal.json`` carried the journals' lines verbatim: a backup's label (``run_begin`` and ``runs[].label``), the folder it
was written to, an error's message and traceback, and the free-text reason of the discard line (#2628). The zip is the file the
user may share. These tests plant such values in real journals, build the archive through its own writer with the members that
read the journals, and scan the bytes of EVERY member for them, while the diagnosis (event kinds, outcomes, causes, counts,
stage seconds, beats) is still there.
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from src.api.diagnostics import bundle
from src.backup import runlog

LABEL = "smith-family-photos-2026"
FOLDER = "/home/jsmith/Backups/smith-family-photos-2026"
ERROR_PATH = "/media/jsmith/EXT-HDD/oo-staging/part-0007.db"
FAKE_PASS = "correct-horse-battery-staple-7731"
#: A beat's statement label is the merge's own SQL text (``merge._stmt_label``; a path is a bound parameter, never in the text).
#: ``merge-diag.json`` carries it on purpose (which statement owned the time is its whole answer); ``run-journal.json`` does not.
SQL_LABEL = "INSERT INTO main.articles SELECT * FROM inc.articles WHERE id > ?"
PLANTED = (LABEL, FOLDER, ERROR_PATH, FAKE_PASS, "jsmith", "EXT-HDD", "part-0007")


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


def _planted_runs(d) -> tuple[str, str]:
    """Two journals written by the real writer: a discarded import and an import that failed, each carrying the planted values
    where the app puts such things; and a hand-written beat file with the shape of a stall."""
    rl = runlog.begin("import", label=LABEL, dest=FOLDER, source_name=LABEL)
    assert rl is not None
    first = rl.run_id
    with runlog.stage("prepare_staged"):
        pass
    runlog.milestone("knobs", workers=4, mode="auto", folder=FOLDER)
    runlog.end("ok")
    assert runlog.mark_discarded(
        first, why="group-discarded", reason=f"refused while restoring {LABEL} from {FOLDER} ({FAKE_PASS})"
    )

    rl = runlog.begin("import", label=f"{LABEL} again", dest=FOLDER)
    assert rl is not None
    second = rl.run_id
    runlog.milestone(
        "error",
        cls="OSError",
        msg=f"[Errno 28] No space left on device: '{ERROR_PATH}' passphrase={FAKE_PASS}",
        traceback=f'File "{ERROR_PATH}", line 1\nOSError: {FAKE_PASS}',
    )
    runlog.end("error", title=f"article title of {LABEL}")
    beats = [
        {"t": f"2026-12-08T10:{i:02d}:00Z", "el_s": 15.0 * i, "phase": "merge", "counter": "merge", "done": 3, "total": 19,
         "d_done": 0, "moving": False, "cpu_s": 10.0 + i, "d_cpu_s": 1.0, "rss_mb": 512.0, "swap_used_mb": 100.0 + i,
         "gate": {"held": True, "waiters": 2, "max_wait_s": 30.0}, "sql": SQL_LABEL,
         "unmeasured": [f"disk_free: {ERROR_PATH}"]}
        for i in range(12)
    ]
    (d / f"{second}.beat.jsonl").write_text("".join(json.dumps(b) + "\n" for b in beats), encoding="utf-8")
    return first, second


def _journal_members() -> list[tuple[str, object]]:
    """Every member of the real list that reads the run journals, as the archive builds them (merge-diag without its probe,
    which writes 50 MB and reads no journal)."""
    from src.api.diagnostics.evals import merge_diag

    real = dict(bundle._all_diagnostics_members(None))
    assert {"run-journal.json", "run-timeline.json", "merge-diag.json"} <= set(real)
    return [
        ("run-journal.json", real["run-journal.json"]),
        ("run-timeline.json", real["run-timeline.json"]),
        ("merge-diag.json", lambda: merge_diag(download=False, probe=False)),
    ]


def _archive(members) -> dict[str, bytes]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        bundle._write_all_diagnostics_zip(members, zf)
    with zipfile.ZipFile(buf) as zf:
        return {n: zf.read(n) for n in zf.namelist()}


def test_no_label_folder_path_message_or_key_reaches_any_member_of_the_archive(journals):
    first, second = _planted_runs(journals)
    raw_disk = b"".join(p.read_bytes() for p in journals.iterdir())
    assert LABEL.encode() in raw_disk and ERROR_PATH.encode() in raw_disk, "the journals on disk carry them (the premise)"

    files = _archive(_journal_members())
    assert "run-journal.json" in files and "run-timeline.json" in files
    for name, data in files.items():
        for planted in PLANTED:
            assert planted.encode() not in data, (name, planted)
            assert json.dumps(planted)[1:-1].encode() not in data, (name, planted)

    got = json.loads(files["run-journal.json"])
    # What diagnosis needs is still there: the runs, their outcomes, the discard's cause, the stage, the error's class, the beats.
    runs = {r["run_id"]: r for r in got["runs"]}
    assert set(runs) == {first, second}
    assert runs[first]["outcome"] == "discarded" and runs[first]["discarded_cause"] == "group-discarded"
    assert runs[first]["outcome_at_end"] == "ok" and runs[first]["kind"] == "import"
    assert runs[first]["label"] is None and runs[second]["outcome"] == "error"
    detail = {r["run_id"]: r for r in got["detail"]}
    assert "prepare_staged" in detail[first]["stages"]
    assert detail[second]["errors"][0]["cls"] == "OSError" and detail[second]["errors"][0]["msg"] is None
    assert detail[second]["last_phase"] == "merge" and detail[second]["beats"] == 12

    evs_first = [m["ev"] for m in got["raw"][first]["milestones"]]
    assert evs_first == ["run_begin", "stage_begin", "stage_end", "knobs", "run_end", "settled_after_end"]
    settled = got["raw"][first]["milestones"][-1]
    assert settled["outcome"] == "discarded" and settled["cause"] == "group-discarded" and settled["reason"] is None
    stage_end = got["raw"][first]["milestones"][2]
    assert stage_end["name"] == "prepare_staged" and isinstance(stage_end["seconds"], int | float)
    knobs = got["raw"][first]["milestones"][3]
    assert knobs["workers"] == 4 and knobs["folder"] is None
    begin = got["raw"][first]["milestones"][0]
    assert begin["run_id"] == first and begin["label"] is None and begin["dest"] is None

    beats = got["raw"][second]["beats"]
    assert len(beats) == 12, "each beat is kept, the stall's shape is a series"
    assert beats[-1]["counter"] == "merge" and beats[-1]["done"] == 3 and beats[-1]["moving"] is False
    assert beats[-1]["gate"] == {"held": True, "waiters": 2, "max_wait_s": 30.0} and beats[-1]["swap_used_mb"] == 111.0
    assert beats[-1]["sql"] is None and SQL_LABEL.encode() not in files["run-journal.json"]
    assert got["withheld"]["strings"] > 0 and "projection" in got


def test_the_member_stays_under_the_cap_and_thins_projected_lines(journals, monkeypatch):
    """The per-member cap still applies after the projection (row 790 a), and what it thins is the projected lines."""
    rl = runlog.begin("import", label=LABEL)
    assert rl is not None
    for i in range(1500):
        runlog.milestone("merge_step", durable=False, step=i, steps=1500, label=f"{LABEL} {FOLDER}")
    runlog.end("ok")
    monkeypatch.setenv("OO_DIAG_MEMBER_MAX_MB", "0")
    whole = len(bundle._member_bytes(bundle._run_journal_member()))
    monkeypatch.setenv("OO_DIAG_MEMBER_MAX_MB", str(whole * 0.5 / 2**20))
    cap = bundle._all_diag_member_max_bytes()
    member = bundle._run_journal_member()
    data = bundle._member_bytes(member)
    assert len(data) <= cap
    assert LABEL.encode() not in data and FOLDER.encode() not in data
    assert member["raw"][rl.run_id]["thinned"]["milestones_dropped_by_kind"] == {"merge_step": 1450}


def test_a_run_under_a_key_that_is_not_a_run_id_is_withheld_and_counted():
    from src.api.diagnostics.field_import import run_journal_lines_projected

    counts: dict[str, int] = {}
    out = run_journal_lines_projected(
        {LABEL: {"milestones": [{"ev": "run_begin"}]}, "imp-20261208T101500Z-a1b2c3": {"milestones": [{"ev": "run_end"}]}},
        counts,
    )
    assert list(out) == ["imp-20261208T101500Z-a1b2c3"] and counts["keys"] == 1


def test_the_raw_lines_unreadable_say_their_class_not_their_words(journals, monkeypatch):
    def _boom():
        raise FileNotFoundError(2, "No such file or directory", ERROR_PATH)

    monkeypatch.setattr(bundle, "_run_journal_raw", _boom)
    member = bundle._run_journal_member()
    assert member["raw"] == {"error": "FileNotFoundError"} and member["complete"] is False
    assert ERROR_PATH.encode() not in bundle._member_bytes(member)
