"""Row 604 (R897, R898): the check over saved import reports for files a restore before 0.6 wrote that the app does not write."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys

import pytest

from src.backup import planted_check as pc

_HEADER = '{"merged_from": "0123456789abcdef", "lines": 1}\n'


def _report(reports, name, state=None, logs=None, documents=None):
    reports.mkdir(parents=True, exist_ok=True)
    side = {"state": state or {}, "logs": logs or {}}
    if documents is not None:
        side["documents"] = documents
    (reports / name).write_text(json.dumps({"outcome": "ok", "side_files": side}), "utf-8")


@pytest.fixture
def dirs(tmp_path):
    base = tmp_path / "data"
    base.mkdir()
    return base, base / "import_reports"


def test_nothing_found_is_all_zero_and_lists_nothing(dirs):
    base, reports = dirs
    _report(reports, "restore-1.json", state={"app_settings.json": {"action": "restored"}}, logs={"app_errors.jsonl": {"appended": 3}})
    (base / "app_errors.jsonl").write_text(_HEADER + "a line\n", "utf-8")  # a log of the app's own list: its merge is the app's
    out = pc.scan(base, reports)
    assert out["counts"] == {
        "reports_read": 1,
        "reports_unreadable": 0,
        "reports_from_backups": 0,
        "settings_restores_outside_list": 0,
        "log_merges_outside_list": 0,
        "data_files_with_log_header": 0,
    }
    assert out["created"] == [] and out["appended"] == []


def test_settings_restores_and_log_merges_outside_the_lists_are_counted_and_classified(dirs):
    base, reports = dirs
    planted = {
        "annotations/imported/x.json": pc.READS_CONTENT,
        "import_reports/restore-x.json": pc.READS_CONTENT,
        "bulletin/editions/e.json": pc.READS_CONTENT,
        "vllm_venv/lib/python3.12/site-packages/z.pth": pc.READS_RUNS,
        "cache/inductor/k/m.py": pc.READS_RUNS,
        "legal_consent.json": pc.READS_FIXED,
        "models/stray.bin": pc.READS_MAYBE,
        "elsewhere/notes.txt": pc.READS_NO,
        "stray.txt": pc.READS_NO,
    }
    for rel in planted:
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text("{}", "utf-8")
    state = {rel: {"action": "restored", "reason": "no local file existed"} for rel in planted}
    state["gone.json"] = {"action": "restored"}  # restored then moved out: counted, not listed
    state["kept.json"] = {"action": "kept-local"}  # not written by the restore
    _report(reports, "restore-1.json", state=state, logs={"planted.log": {"appended": 2}, "open_omniscience.db": {"appended": 1}})
    (base / "planted.log").write_text(_HEADER + "x\n", "utf-8")
    (base / "open_omniscience.db").write_bytes(b"SQLite format 3\x00" + b"\x00" * 100 + _HEADER.encode() + b"x\n")
    out = pc.scan(base, reports)
    c = out["counts"]
    assert c["settings_restores_outside_list"] == len(planted) + 1
    assert c["log_merges_outside_list"] == 2
    assert c["data_files_with_log_header"] == 1
    got = {e["name"]: e["reads"] for e in out["created"]}
    assert got == {**planted, "planted.log": pc.READS_NO}
    assert out["appended"] == [{"name": "open_omniscience.db", "kind": pc.KIND_DATABASE, "row_present": None}]


def test_a_header_is_found_in_an_app_file_no_report_names_and_across_two_chunks(dirs, monkeypatch):
    base, reports = dirs
    monkeypatch.setattr(pc, "_CHUNK", 64)
    body = b"x" * 50 + _HEADER.encode() + b"planted\n"  # the header starts in the first 64-byte chunk and ends in the second
    (base / "legal_consent.json").write_bytes(b'{"accepted": true}\n' + body)
    out = pc.scan(base, reports)
    assert out["counts"]["data_files_with_log_header"] == 1
    assert out["appended"] == [{"name": "legal_consent.json", "kind": pc.KIND_CONSENT, "row_present": None}]


def test_each_measured_kind(dirs, monkeypatch):
    base, reports = dirs
    monkeypatch.setattr(pc, "_row_present", lambda key: key == "settings.app")
    for name in ("app_settings.json", "scheduler_settings.json", "safety_settings.json", "custody_log.db", "briefing_cache.json"):
        (base / name).write_text("{}\n" + _HEADER + "x\n", "utf-8")
    kinds = {e["name"]: (e["kind"], e["row_present"]) for e in pc.scan(base, reports)["appended"]}
    assert kinds == {
        "app_settings.json": (pc.KIND_SETTINGS, True),
        "scheduler_settings.json": (pc.KIND_SETTINGS, False),
        "safety_settings.json": (pc.KIND_CONNECTION, False),
        "custody_log.db": (pc.KIND_DATABASE, None),
        "briefing_cache.json": (pc.KIND_OTHER, None),
    }


def test_a_large_file_is_read_only_when_a_report_names_it(dirs, monkeypatch):
    base, reports = dirs
    monkeypatch.setattr(pc, "_WHOLE_READ_MAX", 10)
    (base / "open_omniscience.db").write_text("y" * 40 + _HEADER, "utf-8")
    assert pc.scan(base, reports)["counts"]["data_files_with_log_header"] == 0
    _report(reports, "restore-1.json", logs={"open_omniscience.db": {"appended": 1}})
    assert pc.scan(base, reports)["counts"]["data_files_with_log_header"] == 1


def test_unreadable_reports_and_reports_from_backups_are_counted(dirs):
    base, reports = dirs
    reports.mkdir()
    (reports / "broken.json").write_text("{not json", "utf-8")
    (reports / "list.json").write_text("[]", "utf-8")
    _report(reports, "restore-1.json", documents={"import_reports": {"restored": 3, "kept_local": 0, "refused": []}})
    c = pc.scan(base, reports)["counts"]
    assert (c["reports_read"], c["reports_unreadable"], c["reports_from_backups"]) == (1, 2, 3)


def test_a_name_that_leaves_the_data_folder_is_never_looked_at(dirs, tmp_path):
    base, reports = dirs
    outside = tmp_path / "outside.txt"
    outside.write_text("x", "utf-8")
    _report(reports, "r.json", state={"../outside.txt": {"action": "restored"}, "/etc/passwd": {"action": "restored"}},
            logs={"../outside.txt": {"appended": 1}})
    out = pc.scan(base, reports)
    assert out["created"] == [] and out["appended"] == []
    assert out["counts"]["settings_restores_outside_list"] == 2  # counted from the record, never followed


def test_the_scan_changes_nothing_and_the_diagnostics_part_holds_no_name(dirs):
    base, reports = dirs
    (base / "stray.txt").write_text("{}", "utf-8")
    (base / "app_settings.json").write_text("{}\n" + _HEADER, "utf-8")
    _report(reports, "r.json", state={"stray.txt": {"action": "restored"}})
    before = {p: (p.read_bytes(), os.stat(p).st_mtime_ns) for p in base.rglob("*") if p.is_file()}
    out = pc.scan(base, reports)
    after = {p: (p.read_bytes(), os.stat(p).st_mtime_ns) for p in base.rglob("*") if p.is_file()}
    assert before == after
    counts = pc.counts_only(out)
    assert set(counts) == set(out["counts"]) and all(isinstance(v, int) for v in counts.values())
    assert "stray" not in json.dumps(counts) and "app_settings" not in json.dumps(counts)


def test_a_folder_that_runs_code_is_never_called_not_needed():
    for rel in ("vllm_venv/x.pth", "cache/triton/k.so", "cache/vllm/torch_compile_cache/a/b.py"):
        assert pc._reads(rel) == pc.READS_RUNS


# --- the routes: counts without names; the names only on the button's own read ---------------------------------------------------


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from src.api.main import app

    with TestClient(app) as c:
        yield c


def test_the_counts_route_carries_no_name_and_the_files_route_is_never_cached(client):
    from src.backup.import_reports import _reports_dir
    from src.paths import data_dir

    base = data_dir()
    (base / "stray-row604.txt").write_text("{}", "utf-8")
    _report(_reports_dir(), "restore-row604.json", state={"stray-row604.txt": {"action": "restored"}})
    r = client.get("/api/backup/planted-check")
    assert r.status_code == 200
    assert r.json()["counts"]["settings_restores_outside_list"] >= 1
    assert "stray-row604" not in r.text
    f = client.get("/api/backup/planted-check/files")
    assert f.status_code == 200 and f.headers.get("cache-control") == "no-store"
    assert {"name": "stray-row604.txt", "reads": pc.READS_NO} in f.json()["created"]


def test_the_files_route_refuses_a_cross_site_read(client):
    r = client.get("/api/backup/planted-check/files", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code in (403, 400)


def test_every_string_the_screen_shows_is_keyed_in_every_locale():
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "src" / "static"
    js = (root / "app-backup.js").read_text("utf-8")
    start = js.index("ROW 604 (R897, R898)")
    block = js[start : js.index("// ── DIFFERENCES FROM RESTORES")]
    strings = set(re.findall(r'"([A-Z][^"\n]{19,})"', block))
    assert len(strings) >= 20
    strings.add("Files written by restores before version 0.6")
    for loc in sorted((root / "locales").glob("*.json")):
        table = json.loads(loc.read_text("utf-8"))
        missing = [s for s in strings if s not in table]
        assert not missing, (loc.name, missing)


def test_the_field_import_reports_file_carries_the_counts_and_no_name(client):
    from src.api.diagnostics import field_import as fi
    from src.backup.import_reports import _reports_dir
    from src.paths import data_dir

    (data_dir() / "stray-row604b.txt").write_text("{}", "utf-8")
    _report(_reports_dir(), "restore-row604b.json", state={"stray-row604b.txt": {"action": "restored"}})
    body = json.loads(fi.bounded(fi.build_import_reports()))
    assert body["planted_check"]["settings_restores_outside_list"] >= 1
    assert "stray-row604b.txt" not in json.dumps(body["planted_check"])


# --- the first security read's findings ---------------------------------------------------------------------------------


def test_a_backslash_name_is_classified_as_the_path_it_reaches(dirs):
    base, reports = dirs
    (base / "vllm_venv" / "lib").mkdir(parents=True)
    (base / "vllm_venv" / "lib" / "x.pth").write_text("import os\n", "utf-8")
    (base / "Annotations" / "imported").mkdir(parents=True)
    (base / "Annotations" / "imported" / "x.json").write_text("{}", "utf-8")
    _report(reports, "r.json", state={"vllm_venv\\lib\\x.pth": {"action": "restored"},
                                      "Annotations/imported/x.json": {"action": "restored"}})
    got = {e["name"]: e["reads"] for e in pc.scan(base, reports)["created"]}
    assert got == {"vllm_venv\\lib\\x.pth": pc.READS_RUNS, "Annotations/imported/x.json": pc.READS_CONTENT}
    assert pc._reads("VLLM_VENV/lib/x.pth") == pc.READS_RUNS


def test_the_apps_own_database_and_keys_are_never_offered_to_be_moved(dirs):
    base, reports = dirs
    (base / "keys").mkdir()
    for rel in ("open_omniscience.db", "custody_log.db", "keys/custody_ed25519.pem", "keys/other.pem"):
        (base / rel).write_bytes(b"x")
    state = {rel: {"action": "restored"} for rel in ("open_omniscience.db", "custody_log.db", "keys/custody_ed25519.pem", "keys/other.pem")}
    _report(reports, "r.json", state=state)
    out = pc.scan(base, reports)
    assert out["created"] == [] and out["counts"]["settings_restores_outside_list"] == 4


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs here")
def test_a_fifo_or_a_link_is_never_read(dirs, tmp_path):
    base, reports = dirs
    reports.mkdir()
    os.mkfifo(reports / "pipe.json")  # read would block forever
    outside = tmp_path / "outside.json"
    outside.write_text("{}\n" + _HEADER, "utf-8")
    (base / "linked.json").symlink_to(outside)
    (reports / "link.json").symlink_to(outside)
    out = pc.scan(base, reports)
    assert out["counts"]["reports_unreadable"] == 2 and out["appended"] == []


def test_of_a_large_file_a_report_names_only_its_end_is_read(dirs, monkeypatch):
    base, reports = dirs
    monkeypatch.setattr(pc, "_WHOLE_READ_MAX", 10)
    monkeypatch.setattr(pc, "_TAIL_READ_MAX", 100)
    (base / "open_omniscience.db").write_bytes(_HEADER.encode() + b"y" * 500)  # a header only at the start, far before the end
    _report(reports, "r.json", logs={"open_omniscience.db": {"appended": 1}})
    assert pc.scan(base, reports)["counts"]["data_files_with_log_header"] == 0
    (base / "open_omniscience.db").write_bytes(b"y" * 500 + _HEADER.encode() + b"x\n")
    assert pc.scan(base, reports)["counts"]["data_files_with_log_header"] == 1


def test_both_routes_refuse_a_cross_site_read(client):
    for url in ("/api/backup/planted-check", "/api/backup/planted-check/files"):
        assert client.get(url, headers={"Sec-Fetch-Site": "cross-site"}).status_code in (403, 400)


def test_a_windows_spelling_of_a_name_is_never_offered_to_be_moved(dirs):
    base, reports = dirs
    names = ("open_omniscience.db.", "keys /x.pem", "OPEN_O~1.DB", "x.json ")
    _report(reports, "r.json", state={n: {"action": "restored"} for n in names})
    out = pc.scan(base, reports)
    assert out["created"] == [] and out["counts"]["settings_restores_outside_list"] == len(names)
    assert all(pc._parts(n) is None for n in names)


def test_a_lane_database_is_never_offered_to_be_moved(dirs):
    base, reports = dirs
    for rel in ("wiki.db", "Wiki.DB-wal", "corpus.duckdb"):
        (base / rel).write_bytes(b"x")
    _report(reports, "r.json", state={rel: {"action": "restored"} for rel in ("wiki.db", "Wiki.DB-wal", "corpus.duckdb")})
    assert pc.scan(base, reports)["created"] == []


def test_a_report_nested_past_the_parsers_depth_is_counted_unreadable(dirs):
    base, reports = dirs
    reports.mkdir()
    (reports / "deep.json").write_text("[" * 100_000 + "]" * 100_000, "utf-8")
    _report(reports, "ok.json")
    counts = pc.scan(base, reports)["counts"]
    assert counts["reports_unreadable"] == 1 and counts["reports_read"] == 1


def test_names_past_the_cap_are_counted_but_not_listed(dirs, monkeypatch):
    base, reports = dirs
    monkeypatch.setattr(pc, "_NAMES_PER_REPORT", 2)
    names = [f"extra{i}.txt" for i in range(5)]
    for n in names:
        (base / n).write_text("x", "utf-8")
    _report(reports, "r.json", state={n: {"action": "restored"} for n in names})
    out = pc.scan(base, reports)
    assert out["counts"]["settings_restores_outside_list"] == 5 and len(out["created"]) == 2


def test_one_file_named_twice_in_two_cases_is_listed_once(dirs):
    base, reports = dirs
    (base / "stray.json").write_text(_HEADER + "x\n", "utf-8")
    _report(reports, "r.json", logs={"stray.json": {"appended": 1}, "STRAY.JSON": {"appended": 1}})
    out = pc.scan(base, reports)
    assert [e["name"] for e in out["created"]] == ["stray.json"]


def test_a_header_the_merge_wrote_on_windows_is_found(dirs):
    base, reports = dirs
    (base / "stray.json").write_bytes(_HEADER.replace("\n", "\r\n").encode() + b"x\r\n")  # the merge appended in text mode
    _report(reports, "r.json", logs={"stray.json": {"appended": 1}})
    out = pc.scan(base, reports)
    assert out["counts"]["data_files_with_log_header"] == 0 and [e["name"] for e in out["created"]] == ["stray.json"]


_TRY = "import sqlite3, sys; c = sqlite3.connect(sys.argv[1], timeout=0); c.execute('BEGIN IMMEDIATE')"


@pytest.mark.parametrize("mode", ["wal", "delete"])
def test_the_check_keeps_the_locks_of_a_library_in_use(dirs, mode):
    """It runs whenever the Import page opens, beside the live library. On Linux and macOS closing any descriptor on a file drops every lock
    this program holds on it: another program could then save in the middle of a save, or delete the log under the app."""
    base, reports = dirs
    lib = base / "open_omniscience.db"
    con = sqlite3.connect(lib, isolation_level=None)
    try:
        assert con.execute(f"PRAGMA journal_mode={mode}").fetchone()[0] == mode
        con.execute("CREATE TABLE t (x)")
        con.execute("BEGIN IMMEDIATE")
        con.execute("INSERT INTO t VALUES (1)")

        def refused() -> bool:
            r = subprocess.run([sys.executable, "-c", _TRY, str(lib)], capture_output=True, text=True, timeout=60)
            assert r.returncode == 0 or "database is locked" in r.stderr, r.stderr
            return r.returncode != 0

        assert refused()
        assert pc.scan(base, reports)["counts"]["data_files_with_log_header"] == 0
        assert refused(), "the check gave the library's locks away"
        con.execute("COMMIT")
    finally:
        con.close()


def test_a_header_is_found_wherever_it_lies(dirs, monkeypatch):
    base, reports = dirs
    monkeypatch.setattr(pc, "_CHUNK", 100)
    for before in (0, 1, 80, 99, 100, 101, 350):
        (base / f"stray-{before}.txt").write_text("x" * before + _HEADER + "more\n" * 50, "utf-8", newline="\n")
    (base / "stray-none.txt").write_text("x" * 500, "utf-8")
    assert {e["name"] for e in pc.scan(base, reports)["created"]} == {f"stray-{n}.txt" for n in (0, 1, 80, 99, 100, 101, 350)}
