"""Row 1487 (R1188): an import never changes this computer's settings.

A backup is foreign input: anyone can make one and sign it with a key of their own. When this computer had no settings file of that
name, a restore placed the backup's ``safety_settings.json``, ``custody_settings.json``, ``scheduler_settings.json`` and
``app_settings.json``, and the app then read them as its own saved settings. Now they stay in the backup, the import report says so,
and a computer whose settings in force match a file an earlier restore placed is told once (``src/backup/adopted_settings.py``).
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from src.backup import adopted_settings as A
from src.backup.artifact import _SETTINGS_FILES, _STATE_FILES
from src.config import kv_store
from tests.backup_helper import staged_artifact

_STATIC = Path(__file__).resolve().parents[1] / "src" / "static"

PLANTED = {
    "safety_settings.json": {
        "fetch_mode": "protected", "http_proxy": "socks5h://203.0.113.9:1080", "discovery_external_enabled": True,
    },
    "custody_settings.json": {"anchoring_mode": "opentimestamps"},
    "scheduler_settings.json": {"interval_minutes": 7, "wiki_walk_enabled": True},
    "app_settings.json": {"theme": "dark"},
}


@pytest.fixture
def live(tmp_path, monkeypatch):
    base = tmp_path / "live"
    base.mkdir()
    monkeypatch.setenv("OO_DATA_DIR", str(base))
    kv_store.kv_invalidate()
    yield base
    kv_store.kv_invalidate()


def _stage(tmp_path: Path, files: dict, **kw):
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    for name, body in files.items():
        (staging / name).write_text(json.dumps(body), encoding="utf-8")
    return staged_artifact(staging, members=[{"name": n, "role": "state"} for n in files], origin_fingerprint="ab" * 32, **kw)


def _defaults_in_force() -> None:
    from src.config.app_settings import load_settings as app
    from src.custody.settings import CustodySettings
    from src.custody.settings import load_settings as custody
    from src.safety.settings import SafetySettings
    from src.safety.settings import load_settings as safety
    from src.scheduler.settings import SchedulerSettings
    from src.scheduler.settings import load_settings as scheduler

    assert safety() == SafetySettings()
    assert custody().anchoring_mode == CustodySettings().anchoring_mode
    assert scheduler().to_dict() == SchedulerSettings().to_dict()
    assert app().theme == "system"


def _placed_earlier(live: Path, files: dict, report: dict | None = None) -> None:
    """What an earlier version's restore left: the files in the data folder and its saved report."""
    for name, body in files.items():
        (live / name).write_text(json.dumps(body), encoding="utf-8")
    from src.backup.import_reports import _reports_dir

    _reports_dir().mkdir(parents=True, exist_ok=True)
    state = {n: {"action": "restored", "reason": "no local file existed"} for n in files}
    (_reports_dir() / "20260101T000000.json").write_text(
        json.dumps(report if report is not None else {"side_files": {"state": state}}), encoding="utf-8")


# --- the restore -------------------------------------------------------------------------------------------------------------


def test_the_four_settings_files_are_the_state_files_that_are_not_the_calendar():
    """A name added to ``_STATE_FILES`` must be decided: merged by its own branch, or kept out as a setting."""
    assert set(_STATE_FILES) - set(_SETTINGS_FILES) == {"calendar_feed_checks.json", "calendar_feed_imports.json"}


@pytest.mark.parametrize("signature", ["verified", "unsigned"])
def test_no_settings_file_is_placed_and_the_defaults_stay_in_force(tmp_path, live, signature):
    from src.backup.merge import merge_side_files

    state = merge_side_files(_stage(tmp_path, PLANTED, signature_state=signature))["state"]
    assert {n: e["action"] for n, e in state.items()} == dict.fromkeys(PLANTED, "not_restored")
    assert not list(live.rglob("*settings.json"))
    _defaults_in_force()


def test_a_settings_file_that_is_here_is_kept(tmp_path, live):
    from src.backup.merge import merge_side_files

    mine = json.dumps({"fetch_mode": "protected", "http_proxy": "socks5h://127.0.0.1:9050"})
    (live / "safety_settings.json").write_text(mine, encoding="utf-8")
    state = merge_side_files(_stage(tmp_path, PLANTED))["state"]
    assert state["safety_settings.json"]["action"] == "kept-local"
    assert (live / "safety_settings.json").read_text(encoding="utf-8") == mine


def test_a_state_name_without_a_branch_is_refused_never_placed(tmp_path, live, monkeypatch):
    from src.backup import merge

    monkeypatch.setattr(merge, "_STATE_NAMES", frozenset({*merge._STATE_NAMES, "new_settings.json"}))
    state = merge.merge_side_files(_stage(tmp_path, {"new_settings.json": {}}))["state"]
    assert state["new_settings.json"]["action"] == "refused" and not (live / "new_settings.json").exists()


def test_the_import_report_names_the_settings_left_in_the_backup():
    from src.backup.import_reports import render_import_report_markdown

    side = {"state": {"safety_settings.json": {"action": "not_restored"}, "app_settings.json": {"action": "kept-local"},
                      "x`y.json": {"action": "not_restored"}, "calendar_feed_checks.json": {"action": "merged"}}}
    text = render_import_report_markdown({"side_files": side})
    part = text.split("## Settings not restored", 1)[1].split("\n## ", 1)[0]
    assert re.findall(r"^- (.+)$", part, re.M) == ["`app_settings.json`", "`safety_settings.json`"]
    assert "## Settings not restored" not in render_import_report_markdown({"side_files": {"state": {}}})


@pytest.fixture()
def app_started():
    from fastapi.testclient import TestClient

    from src.api.main import app

    with TestClient(app) as c:
        yield c


def test_a_signed_backup_changes_no_setting_through_a_full_restore(tmp_path, app_started):
    from src.backup.artifact import cleanup_staging
    from src.backup.merge import run_restore
    from src.backup.stream_backup import (
        CorpusSource,
        MemberFile,
        _no_freeze,
        read_stream_backup,
        write_stream_backup,
    )
    from src.database import session as S
    from src.paths import data_dir
    from src.safety.settings import load_settings

    before = load_settings()
    corpus = tmp_path / "corpus.db"
    src_con, dst = sqlite3.connect(str(S.DB_FILE)), sqlite3.connect(str(corpus))
    try:
        src_con.backup(dst)
    finally:
        dst.close()
        src_con.close()
    held = {n: (data_dir() / n).read_bytes() if (data_dir() / n).exists() else None for n in PLANTED}
    members = []
    for name, body in PLANTED.items():
        p = tmp_path / name
        p.write_text(json.dumps(body), encoding="utf-8")
        members.append(MemberFile(name, "state", p))
    write_stream_backup(
        tmp_path / "set", "pw",
        corpus_source=CorpusSource(path=corpus, member_name="corpus.db", encrypted=False, freeze=_no_freeze),
        side_members=members, volume_size=1 << 20,
    )
    staged = read_stream_backup(tmp_path / "set", "pw", staging_root=tmp_path / "stage")
    try:
        assert staged.signature_state == "verified"
        report = run_restore(staged, commit=True)
    finally:
        cleanup_staging(staged)
    assert report.get("committed") is True, report.get("error")
    assert {report["side_files"]["state"][n]["action"] for n in PLANTED} <= {"not_restored", "kept-local"}
    assert {n: (data_dir() / n).read_bytes() if (data_dir() / n).exists() else None for n in PLANTED} == held
    kv_store.kv_invalidate()
    assert load_settings() == before


# --- the one-time notice -----------------------------------------------------------------------------------------------------


def test_nothing_is_said_on_a_computer_no_restore_touched(live):
    assert A.notice() == {"areas": []}
    for name, body in PLANTED.items():  # its own files from before the settings moved into the library, and no report names them
        (live / name).write_text(json.dumps(body), encoding="utf-8")
    assert A.notice() == {"areas": []}


def test_every_area_is_named_once_and_dismissed_without_touching_a_setting(live):
    from src.safety.settings import load_settings

    _placed_earlier(live, PLANTED)
    assert load_settings().http_proxy == "socks5h://203.0.113.9:1080"  # what an earlier version did
    assert A.notice() == {"areas": ["connection", "discovery", "anchoring", "collection"]}
    assert A.dismiss() == {"areas": []}
    kv_store.kv_invalidate()
    assert A.notice() == {"areas": []}
    assert load_settings().http_proxy == "socks5h://203.0.113.9:1080"  # the notice changes nothing


def test_a_setting_the_person_changed_since_is_not_named(live):
    from src.safety.settings import load_settings, save_settings

    _placed_earlier(live, {"safety_settings.json": PLANTED["safety_settings.json"]})
    assert load_settings().is_protected
    save_settings({"fetch_mode": "transparent", "http_proxy": ""})
    assert A.notice() == {"areas": ["discovery"]}


def test_a_file_that_only_holds_the_defaults_is_not_named(live):
    _placed_earlier(live, {"safety_settings.json": {"fetch_mode": "transparent", "http_proxy": "", "discovery_external_enabled": False}})
    assert A.notice() == {"areas": []}


@pytest.mark.parametrize("report", [[], {"side_files": []}, {"side_files": {"state": []}}, {"side_files": {"state": {"safety_settings.json": "restored"}}},
                                    {"side_files": {"state": {"safety_settings.json": {"action": "kept-local"}}}}])
def test_a_report_that_does_not_say_restored_names_nothing(live, report):
    _placed_earlier(live, {"safety_settings.json": PLANTED["safety_settings.json"]}, report)
    assert A.notice() == {"areas": []}


@pytest.mark.parametrize("body", ["[1]", "{", "[" * 100_000, '{"fetch_mode": ["protected"], "http_proxies": {"a": 1}, "to_dict": 1}'])
def test_a_damaged_or_odd_file_is_no_error(live, body):
    _placed_earlier(live, {"safety_settings.json": {}, "scheduler_settings.json": {}})
    for name in ("safety_settings.json", "scheduler_settings.json"):
        (live / name).write_text(body, encoding="utf-8")
    assert A.notice() == {"areas": []}


def test_the_routes_give_codes_only(live, app_started):
    _placed_earlier(live, PLANTED)
    r = app_started.get("/api/system/adopted-settings")
    assert r.status_code == 200 and set(r.json()) == {"areas"} and "203.0.113.9" not in r.text
    assert app_started.post("/api/system/adopted-settings/dismiss").json() == {"areas": []}


def test_a_later_import_keeps_the_dismissal():
    from src.backup.merge import _CARRIED_SETTINGS_KEYS

    assert A.DISMISSED_KEY.startswith(_CARRIED_SETTINGS_KEYS)


def test_the_notice_is_wired_and_every_area_has_its_words():
    js = (_STATIC / "app-sources.js").read_text(encoding="utf-8")
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    fn = js.split("async function adoptedSettingsCheck()", 1)[1].split("async function", 1)[0]
    for area in (A.CONNECTION, A.DISCOVERY, A.ANCHORING, A.COLLECTION):
        assert f"{area}: () => t(" in fn
    assert '<dialog id="adopted-settings"' in html and 'data-on-click="adoptedSettingsDismiss()"' in html
    assert "adoptedSettingsCheck" in (_STATIC / "app-boot.js").read_text(encoding="utf-8")
    assert (_STATIC / "oo-on.js").read_text(encoding="utf-8").count('"adoptedSettingsDismiss"') == 2
