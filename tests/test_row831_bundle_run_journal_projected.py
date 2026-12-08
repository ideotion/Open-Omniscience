"""Row 831: the Diagnostics zip carries the run journals through the Field data projection, never raw.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``run-journal.json`` carried the journals' lines verbatim: a backup's label (``run_begin`` and ``runs[].label``), the folder it
was written to, an error's message and traceback, and the free-text reason of the discard line (#2628). The zip is the file the
user may share, and it is also the maintainer's main diagnosis tool, so the texts diagnosis leans on (an error's message and
traceback, a reason, a beat's SQL label) are kept SCRUBBED rather than dropped. These tests plant private values in real
journals, including inside an error's message and traceback, build the archive through its own writer with the members that
read the journals, and scan the bytes of EVERY member for them, while the diagnosis is still there.
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from src.api.diagnostics import bundle
from src.api.diagnostics.field_import import (
    run_journal_lines_projected,
    run_journal_text_scrubbed,
    run_journal_traceback_reduced,
)
from src.backup import runlog

LABEL = "smith-family-photos-2026"
FOLDER = "/home/jsmith/Backups/smith-family-photos-2026"
ERROR_PATH = "/media/jsmith/EXT-HDD/oo-staging/part-0007.db"
FAKE_PASS = "correct-horse-battery-staple-7731"
#: A beat's statement label is the merge's own SQL text (``merge._stmt_label``; a path is a bound parameter, never in the text).
SQL_LABEL = "INSERT INTO main.articles SELECT * FROM inc.articles WHERE id > ?"
PLANTED = (LABEL, FOLDER, ERROR_PATH, FAKE_PASS, "jsmith", "EXT-HDD", "part-0007", "Backups")
MESSAGE = f"[Errno 28] No space left on device: '{ERROR_PATH}' while writing {LABEL} to {FOLDER} passphrase={FAKE_PASS}"
TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/home/jsmith/oo/src/backup/merge.py", line 2931, in _copy_table\n'
    f"    con.execute(sql)  # {LABEL}\n"
    '  File "/home/jsmith/.venv/lib/python3.13/site-packages/sqlcipher3/dbapi2.py", line 88, in execute\n'
    "    raise\n"
    f'  File "{FOLDER}/hook.py", line 3, in run_{LABEL.replace("-", "_")}\n'
    f"OSError: {MESSAGE}"
)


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
    runlog.milestone("knobs", workers=4, mode="auto", spill="scratch", profile=LABEL, folder=FOLDER, cache_mb=512.5)
    runlog.end("ok")
    assert runlog.mark_discarded(
        first, why="group-discarded", reason=f"refused while restoring {LABEL} from {FOLDER} (passphrase: {FAKE_PASS})"
    )

    rl = runlog.begin("import", label=f"{LABEL} again", dest=FOLDER)
    assert rl is not None
    second = rl.run_id
    runlog.milestone("error", cls="OSError", msg=MESSAGE, traceback=TRACEBACK)
    runlog.end("error", title=f"article title of {LABEL}")
    beats = [
        {"t": f"2026-12-08T10:{i:02d}:00Z", "el_s": 15.0 * i, "phase": "merge", "counter": "merge", "done": 3, "total": 19,
         "d_done": 0, "moving": False, "cpu_s": 10.0 + i, "d_cpu_s": 1.0, "rss_mb": 512.0, "swap_used_mb": 100.0 + i,
         "gate": {"held": True, "waiters": 2, "max_wait_s": 30.0}, "sql": SQL_LABEL, "sql_s": 15.0 * i,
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
    for planted in (LABEL, ERROR_PATH, FAKE_PASS):
        assert planted.encode() in raw_disk, f"the journals on disk carry {planted} (the premise)"

    files = _archive(_journal_members())
    assert "run-journal.json" in files and "run-timeline.json" in files
    for name, data in files.items():
        for planted in PLANTED:
            assert planted.encode() not in data, (name, planted)
            assert json.dumps(planted)[1:-1].encode() not in data, (name, planted)

    got = json.loads(files["run-journal.json"])
    # What diagnosis needs is still there: the runs, their outcomes, the discard's cause, the stage, the error, the beats.
    runs = {r["run_id"]: r for r in got["runs"]}
    assert set(runs) == {first, second}
    assert runs[first]["outcome"] == "discarded" and runs[first]["discarded_cause"] == "group-discarded"
    assert runs[first]["outcome_at_end"] == "ok" and runs[first]["kind"] == "import"
    assert runs[first]["label"] is None and runs[second]["outcome"] == "error"
    detail = {r["run_id"]: r for r in got["detail"]}
    assert "prepare_staged" in detail[first]["stages"]
    err = detail[second]["errors"][0]
    assert err["cls"] == "OSError"
    assert err["msg"] == "[Errno 28] No space left on device: '<path>' while writing <label> to <path> passphrase=<secret>"
    assert detail[second]["last_phase"] == "merge" and detail[second]["beats"] == 12
    hw = detail[first]["hardware"]
    assert hw["os_family"] in ("linux", "windows", "macos", "darwin", "freebsd", "openbsd", "netbsd")
    assert isinstance(hw["cpu_logical_cores"], int) and isinstance(hw["ram_total_bytes"], int)
    assert hw["cpu_model"] is None and hw["os"] is None and hw["kernel"] is None

    evs_first = [m["ev"] for m in got["raw"][first]["milestones"]]
    assert evs_first == ["run_begin", "stage_begin", "stage_end", "knobs", "run_end", "settled_after_end"]
    settled = got["raw"][first]["milestones"][-1]
    assert settled["outcome"] == "discarded" and settled["cause"] == "group-discarded"
    assert settled["reason"] == "refused while restoring <label> from <path> (passphrase: <secret>)"
    stage_end = got["raw"][first]["milestones"][2]
    assert stage_end["name"] == "prepare_staged" and isinstance(stage_end["seconds"], int | float)
    knobs = got["raw"][first]["milestones"][3]
    assert knobs["workers"] == 4 and knobs["cache_mb"] == 512.5
    assert knobs["mode"] == "auto" and knobs["spill"] == "scratch"
    assert knobs["profile"] is None and knobs["folder"] is None
    begin = got["raw"][first]["milestones"][0]
    assert begin["run_id"] == first and begin["label"] is None and begin["dest"] is None

    error_line = next(m for m in got["raw"][second]["milestones"] if m["ev"] == "error")
    assert error_line["msg"] == err["msg"]
    assert error_line["traceback"].splitlines() == [
        "src.backup.merge:_copy_table:2931",
        "sqlcipher3.dbapi2:execute:88",
        "<file>:<function>:3",
        "OSError: " + err["msg"],
    ]

    beats = got["raw"][second]["beats"]
    assert len(beats) == 12, "each beat is kept, the stall's shape is a series"
    assert beats[-1]["counter"] == "merge" and beats[-1]["done"] == 3 and beats[-1]["moving"] is False
    assert beats[-1]["gate"] == {"held": True, "waiters": 2, "max_wait_s": 30.0} and beats[-1]["swap_used_mb"] == 111.0
    assert beats[-1]["sql"] == SQL_LABEL and beats[-1]["sql_s"] == 165.0
    assert beats[-1]["unmeasured"] == [None]
    assert got["withheld"]["strings"] > 0 and "projection" in got


def test_the_scrubbed_text_keeps_its_words_and_loses_paths_labels_and_secrets():
    labels = (LABEL, "ab")  # a label under three characters is not replaced: it would eat ordinary words
    text = (
        f"merge 3/19 of {LABEL}: I/O error at C:\\Users\\Jane Doe\\oo\\data\\x.db and D:/b/c, "
        f"\\\\nas\\share\\backups and ~/oo/x and file:///srv/oo/y; token={FAKE_PASS} api_key: 'abc' ids/s about"
    )
    got = run_journal_text_scrubbed(text, labels)
    assert got == (
        "merge 3/19 of <label>: I/O error at <path> and <path>, "
        "<path> and <path> and file:<path>; token=<secret> api_key: <secret> ids/s about"
    )
    assert run_journal_text_scrubbed("x" * 5000, ()) == "x" * 2000


def test_the_home_and_data_folders_go_whole_even_with_a_space_in_them(monkeypatch, tmp_path):
    from src.api.diagnostics import field_import

    home = tmp_path / "Jane Doe"
    monkeypatch.setattr(field_import, "_rj_local_roots", lambda: [str(home)])
    got = run_journal_text_scrubbed(f"cannot open {home}/run_logs/x.jsonl now", ())
    assert got == "cannot open <path> now" and "Doe" not in got


def test_a_held_passphrase_in_a_message_is_taken_out(monkeypatch):
    from src.database import connect
    from src.monitoring import secret_scrub

    held = "Tr0ub4dor-held-passphrase-93"
    monkeypatch.setattr(connect, "_passphrase", held)
    secret_scrub.forget_held()
    try:
        got = run_journal_text_scrubbed(f"unlock failed with {held} near the end", ())
    finally:
        monkeypatch.undo()
        secret_scrub.forget_held()
    assert held not in got and "unlock failed with" in got


def test_a_traceback_that_is_not_one_keeps_only_its_scrubbed_last_line():
    assert run_journal_traceback_reduced(f"boom at {ERROR_PATH}\nsecond line {LABEL}", (LABEL,)) == "second line <label>"
    assert run_journal_traceback_reduced("", ()) == ""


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
    counts: dict[str, int] = {}
    out = run_journal_lines_projected(
        {LABEL: {"milestones": [{"ev": "run_begin"}]}, "imp-20261208T101500Z-a1b2c3": {"milestones": [{"ev": "run_end"}]}},
        counts,
    )
    assert list(out) == ["imp-20261208T101500Z-a1b2c3"] and counts["keys"] == 1


def test_the_raw_lines_unreadable_say_their_class_and_scrubbed_words(journals, monkeypatch):
    rl = runlog.begin("import", label=LABEL)
    assert rl is not None
    runlog.end("ok")

    def _boom():
        raise FileNotFoundError(2, f"No such file or directory ({LABEL})", ERROR_PATH)

    monkeypatch.setattr(bundle, "_run_journal_raw", _boom)
    member = bundle._run_journal_member()
    assert member["raw"]["error"] == "FileNotFoundError" and member["complete"] is False
    assert "No such file or directory (<label>)" in member["raw"]["msg"] and "<path>" in member["raw"]["msg"]
    data = bundle._member_bytes(member)
    assert ERROR_PATH.encode() not in data and LABEL.encode() not in data
