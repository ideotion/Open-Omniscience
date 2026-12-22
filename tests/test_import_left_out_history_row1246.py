"""Row 1246: the backups an import left out (row 1231, R1114) stay named after the run.

A run that left backups out (a wrong passphrase, or one that could not be checked) named them only in the import window and
the queue's own state, which a clear or the next run replaces. The run now writes one import report of its own kind,
``leftout``, as it starts. Settings > Import history lists it with the names, the "Last import" line counts it, and the backup
export carries it like every other report. These tests pin what that report holds and what it never holds.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from src.backup.import_queue import ImportQueueManager

ROOT = Path(__file__).resolve().parents[1]


class _FakeVolumes:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def start_restore(self, path, passphrase, **kw):
        self.calls.append((path, passphrase, kw.get("corpus_passphrase")))
        return {}

    def status(self):
        return {"state": "done", "summary": {"report": {"plan": {}}}, "progress": {"phase": "done"}}

    def cancel(self):
        pass


@pytest.fixture()
def reports(tmp_path, monkeypatch):
    d = tmp_path / "import_reports"
    import src.backup.import_reports as IR

    monkeypatch.setattr(IR, "_reports_dir", lambda: d)
    return d


@pytest.fixture()
def queue(tmp_path, monkeypatch, reports):
    import src.backup.volume_job as VJ
    import src.scheduler.runner as R

    monkeypatch.setattr(R, "pause_for_exclusive_operation", lambda *a, **k: True)
    monkeypatch.setattr(R, "resume_after_exclusive_operation", lambda *a, **k: None)
    monkeypatch.setattr(VJ, "get_volume_manager", lambda: _FakeVolumes())
    mgr = ImportQueueManager(state_path=tmp_path / "q.json")
    mgr._checkpoint_k = 1
    return mgr


def _drain(mgr, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if mgr.status()["state"] != "running":
            return mgr.status()
        time.sleep(0.02)
    raise AssertionError("queue never finished")


def _wrong_except(keep: str):
    return lambda p, k: ("none", None) if p == keep else ("wrong", None)


def test_a_run_that_left_backups_out_writes_one_report_naming_them(queue, reports, monkeypatch, tmp_path):
    import src.backup.stream_backup as SB

    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(SB, "backup_passphrase_check", _wrong_except("/b/1"))
    queue.start([{"kind": "corpus", "path": "/b/1", "label": "one"},
                 {"kind": "corpus", "path": str(out), "label": "two", "place_hf_models": True},
                 {"kind": "blobs", "path": str(out), "label": "Large data"}], passphrase="words held by the run")
    _drain(queue)
    files = sorted(reports.glob("leftout-*.json"))
    assert len(files) == 1
    body = json.loads(files[0].read_text(encoding="utf-8"))
    assert body["kind"] == "leftout" and body["left_out_total"] == 1
    assert body["left_out"] == [{"label": "two", "why": "wrong", "reason": None, "with": ["large_data", "hf_models"]}]
    assert body["import_run"]["id"] == queue._run_id and files[0].name.endswith(f"-{queue._run_id}.json")
    raw = files[0].read_text(encoding="utf-8")
    assert "words held by the run" not in raw and str(out) not in raw  # no key, no folder path


def test_a_run_that_left_nothing_out_writes_no_such_report(queue, reports, monkeypatch):
    import src.backup.stream_backup as SB

    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: ("none", None))
    queue.start([{"kind": "corpus", "path": "/b/1"}], passphrase="w")
    _drain(queue)
    assert not (reports.exists() and list(reports.glob("leftout-*.json")))


def test_a_start_refused_because_every_backup_was_left_out_writes_none(queue, reports, monkeypatch):
    """Nothing ran, and the refusal itself says which backups and why: no history entry claims an import happened."""
    import src.backup.stream_backup as SB

    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: ("wrong", None))
    with pytest.raises(ValueError):
        queue.start([{"kind": "corpus", "path": "/b/1"}, {"kind": "corpus", "path": "/b/2"}], passphrase="w")
    assert not (reports.exists() and list(reports.glob("leftout-*.json")))


def test_a_report_that_cannot_be_written_never_costs_the_run(queue, reports, monkeypatch):
    import src.backup.import_reports as IR
    import src.backup.stream_backup as SB

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(IR, "persist_import_report", boom)
    monkeypatch.setattr(SB, "backup_passphrase_check", _wrong_except("/b/1"))
    queue.start([{"kind": "corpus", "path": "/b/1"}, {"kind": "corpus", "path": "/b/2", "label": "two"}], passphrase="w")
    assert _drain(queue)["state"] == "done"


def test_the_listing_names_them_through_the_queues_sanitiser(reports):
    """The file is read back as untrusted input: only the four fields, a known reason, known 'with' names, printable labels."""
    from src.backup.import_reports import list_import_reports

    reports.mkdir(parents=True)
    (reports / "leftout-20261222T000000Z-abc.json").write_text(json.dumps({
        "kind": "leftout", "outcome": "leftout", "import_run": {"id": "abc"},
        "left_out": [
            {"label": "a\nb", "why": "wrong", "with": ["large_data", "x"], "extra": "dropped"},
            {"label": "c", "why": "unchecked", "reason": "not-a-known-reason"},
            {"label": "d", "why": "other"},
        ],
        "articles": 5,
    }), encoding="utf-8")
    (row,) = list_import_reports()
    assert row["kind"] == "leftout" and row["run_id"] == "abc" and row["outcome"] == "leftout"
    assert row["left_out"] == [{"label": "a b", "why": "wrong", "reason": None, "with": ["large_data"]}]
    assert row["left_out_total"] == 1
    assert "articles" not in row  # a left-out backup added none, and a 0 would be a count


def test_the_listing_takes_a_held_passphrase_out_of_a_label(reports):
    from src.backup.import_reports import list_import_reports
    from src.monitoring.secret_scrub import holding

    reports.mkdir(parents=True)
    (reports / "leftout-20261222T000000Z-abc.json").write_text(json.dumps({
        "kind": "leftout", "left_out": [{"label": "made with hunter2-hunter2-hunter2", "why": "wrong"}],
    }), encoding="utf-8")
    with holding("hunter2-hunter2-hunter2"):
        (row,) = list_import_reports()
    assert row["left_out"] and "hunter2-hunter2-hunter2" not in json.dumps(row)


def test_the_markdown_says_what_was_left_out_and_nothing_imported(reports):
    from src.backup.import_reports import render_import_report_markdown

    md = render_import_report_markdown({
        "kind": "leftout",
        "left_out": [
            {"label": "two`\nthree", "why": "wrong", "with": ["large_data", "hf_models"]},
            {"label": "four", "why": "unchecked", "reason": "no-sidecar"},
        ],
    })
    assert md.startswith("# Import report (backups left out)")
    assert "Nothing from them was imported" in md and "Import them again with the right passphrase" in md
    assert "the large data in its folder" in md and "the Hugging Face models it carries" in md
    assert "\n- `two\\u0060 three`: the passphrase given does not open it." in md  # a name never breaks its line or its code span
    assert "did not complete" not in md and "articles" not in md


def test_the_markdown_reads_the_file_through_the_sanitiser():
    from src.backup.import_reports import render_import_report_markdown

    md = render_import_report_markdown({"kind": "leftout", "left_out": [{"label": "z", "why": "nope"}, "junk"]})
    assert "This report names no backup it can read." in md


def test_the_export_carries_the_report(reports):
    """Like every import report, it rides the backup export (artifact.py stages every *.json under import_reports)."""
    src = (ROOT / "src" / "backup" / "artifact.py").read_text(encoding="utf-8")
    assert 'reports.rglob("*.json")' in src and '_IMPORT_REPORTS_DIR = "import_reports"' in src


def test_the_history_and_last_import_line_node_suite():
    node = subprocess.run(["node", str(ROOT / "tests" / "import_stages_node_test.js")],
                          capture_output=True, text=True, timeout=120)
    assert node.returncode == 0, node.stdout + node.stderr


def test_the_field_data_file_never_names_a_left_out_backup(reports):
    """The Field data and Diagnostics copies of the reports keep counts and the app's own words, never a backup's name."""
    from src.api.diagnostics.field_import import (
        build_import_reports,
        import_queue_and_reports_for_bundle,
    )

    reports.mkdir(parents=True)
    (reports / "leftout-20261222T000000Z-abc.json").write_text(json.dumps({
        "kind": "leftout", "outcome": "leftout", "import_run": {"id": "abc", "items_total": 3}, "left_out_total": 1,
        "left_out": [{"label": "private-backup-name", "why": "wrong", "reason": None, "with": ["large_data"]}],
    }), encoding="utf-8")
    for got in (build_import_reports(), import_queue_and_reports_for_bundle()):
        text = json.dumps(got)
        assert "private-backup-name" not in text and "leftout" in text, text[:400]


def test_the_listing_counts_every_backup_the_run_left_out(reports, monkeypatch):
    """The queue's reload bound never cuts the report: the run named each backup it left out (R1108)."""
    import src.backup.import_queue as IQ
    from src.backup.import_reports import list_import_reports, render_import_report_markdown

    monkeypatch.setattr(IQ, "_LEFT_OUT_MAX", 2)
    entries = [{"label": f"b{i}", "why": "wrong"} for i in range(5)]
    reports.mkdir(parents=True)
    (reports / "leftout-20261222T000000Z-abc.json").write_text(json.dumps({"kind": "leftout", "left_out": entries}), encoding="utf-8")
    (row,) = list_import_reports()
    assert row["left_out_total"] == 5 and [lo["label"] for lo in row["left_out"]] == [f"b{i}" for i in range(5)]
    assert render_import_report_markdown({"kind": "leftout", "left_out": entries}).count("\n- `b") == 5


def test_a_huge_left_out_report_lists_a_bounded_set_of_names_and_the_whole_count(reports, monkeypatch):
    """Security read: a planted report from someone else's backup never makes one listing carry every name it holds."""
    import src.backup.import_reports as IR

    monkeypatch.setattr(IR, "_LEFT_OUT_LISTED_MAX", 3)
    reports.mkdir(parents=True)
    entries = [{"label": f"b{i}", "why": "wrong"} for i in range(10)]
    (reports / "leftout-20261222T000000Z-abc.json").write_text(json.dumps({"kind": "leftout", "left_out": entries}), encoding="utf-8")
    (row,) = IR.list_import_reports()
    assert row["left_out_total"] == 10 and [lo["label"] for lo in row["left_out"]] == ["b0", "b1", "b2"]
