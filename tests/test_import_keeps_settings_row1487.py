"""Row 1487 (R1188): an import never changes this computer's settings.

A backup is foreign input: anyone can make one and sign it with a key of their own. When this computer had no settings file of that
name, a restore placed the backup's ``safety_settings.json``, ``custody_settings.json``, ``scheduler_settings.json`` and
``app_settings.json``, and the app then read them as its own saved settings. Now they stay in the backup, the import report says so,
and a library whose own record says an import took a settings file is asked about once (``src/backup/adopted_settings.py``).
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

TAKEN = {"action": "restored", "reason": "no local file existed"}
SAME = {"action": "kept-local", "differs": False}


@pytest.fixture
def library(live, monkeypatch):
    """A library of its own with an import record, and settings files an earlier version's import left."""
    from sqlalchemy import create_engine, text

    from src.database import session as S
    from src.database.models import MergeBatch

    eng = create_engine(f"sqlite:///{live / 'records.db'}")
    MergeBatch.__table__.create(eng)
    monkeypatch.setattr(S, "engine", eng)
    A._CACHE.clear()

    def record(state, *, body: str | None = None) -> None:
        report = body if body is not None else json.dumps({"side_files": {"state": state}})
        with eng.begin() as con:
            con.execute(MergeBatch.__table__.insert().values(artifact_kind="t", origin_fingerprint="x"))
            con.execute(text("UPDATE merge_batches SET report_json = :r WHERE id = (SELECT MAX(id) FROM merge_batches)"), {"r": report})

    yield record
    A._CACHE.clear()
    eng.dispose()


def _files(live: Path, files: dict) -> None:
    for name, body in files.items():
        (live / name).write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")


def _save_safety(**values) -> None:
    from src.safety.settings import save_settings

    save_settings(values)
    kv_store.kv_invalidate()


def test_nothing_is_said_where_no_import_took_a_settings_file(live, library):
    _files(live, PLANTED)  # the person's own files, from before the settings moved into the library
    assert A.notice() == {"areas": [], "batch": 0}
    library({})
    library({"safety_settings.json": {"action": "kept-local", "differs": True}, "app_settings.json": {"action": "refused"}})
    library({n: {"action": "not_restored"} for n in PLANTED})
    assert A.notice() == {"areas": [], "batch": 0}


def test_every_area_is_named_once_and_no_setting_is_touched(live, library):
    from src.safety.settings import load_settings

    _files(live, {**PLANTED, "custody_settings.json": {"anchoring_mode": "opentimestamps", "auto_log_on_ingest": False},
                  "app_settings.json": {"theme": "dark", "ai_background_enabled": True}})
    library(dict.fromkeys(PLANTED, TAKEN))
    assert load_settings().http_proxy == "socks5h://203.0.113.9:1080"  # what an earlier version did
    assert A.notice() == {"areas": list(A.AREAS), "batch": 1}
    A.dismiss(1)
    kv_store.kv_invalidate()
    assert A.notice() == {"areas": [], "batch": 0}
    assert load_settings().http_proxy == "socks5h://203.0.113.9:1080"


@pytest.mark.parametrize("padding", ["", " " * 5_000_000])
def test_how_the_backup_spelled_a_value_cannot_keep_the_notice_silent(live, library, padding):
    _files(live, {"scheduler_settings.json": json.dumps({"autostart": "true", "interval_minutes": "7"}) + padding})
    library({"scheduler_settings.json": TAKEN})
    assert A.notice()["areas"] == ["collection"]


@pytest.mark.parametrize(
    "state",
    [
        {"safety_settings.json": SAME},  # listed twice: placed by the first entry, reported by the second
        {"./safety_settings.json": TAKEN},
        {"SAFETY_SETTINGS.JSON": TAKEN},
        {".\\safety_settings.json. ": TAKEN},
    ],
)
def test_how_the_backup_spelled_a_name_cannot_keep_the_notice_silent(live, library, state):
    _files(live, {"safety_settings.json": PLANTED["safety_settings.json"]})
    library(state)
    assert A.notice()["areas"] == ["network", "discovery"]


@pytest.mark.parametrize("body", ['{"side_files": "safety_settings.json"', "[" * 100_000 + '"_settings.json"'])
def test_a_record_that_cannot_be_read_is_asked_about(live, library, body):
    _files(live, {"safety_settings.json": PLANTED["safety_settings.json"]})
    library({}, body=body)
    assert A.notice()["areas"] == ["network", "discovery"]


def test_a_record_too_long_to_parse_is_asked_about(live, library, monkeypatch):
    monkeypatch.setattr(A, "_RECORD_MAX", 60)
    _files(live, {"safety_settings.json": PLANTED["safety_settings.json"]})
    library({"safety_settings.json": {"action": "kept-local", "differs": True, "pad": "x" * 100}})
    assert A.notice()["areas"] == ["network", "discovery"]


@pytest.mark.parametrize("body", ["[]", '{"side_files": ["_settings.json"]}', '{"side_files": {"state": ["_settings.json"]}}',
                                  '{"side_files": {"state": {"safety_settings.json": "restored"}}}'])
def test_an_odd_record_is_no_error(live, library, body):
    _files(live, {"safety_settings.json": PLANTED["safety_settings.json"]})
    library({}, body=body)
    assert A.notice()["areas"] == []


def test_settings_back_at_the_defaults_are_not_named(live, library):
    _files(live, {"safety_settings.json": PLANTED["safety_settings.json"]})
    library({"safety_settings.json": TAKEN})
    _save_safety(fetch_mode="transparent", http_proxy="")
    assert A.notice()["areas"] == ["discovery"]
    _save_safety(discovery_external_enabled=False)
    assert A.notice() == {"areas": [], "batch": 0}


def test_got_it_answers_only_for_the_imports_the_notice_was_about(live, library):
    _files(live, {"safety_settings.json": PLANTED["safety_settings.json"]})
    library({"safety_settings.json": TAKEN})
    A.dismiss(99)  # an import nobody was told about
    assert A.notice()["batch"] == 1
    shown = A.notice()["batch"]
    library({"safety_settings.json": TAKEN})  # one more, by an earlier version, before the click
    A.dismiss(shown)
    assert A.notice() == {"areas": ["network", "discovery"], "batch": 2}
    A.dismiss(1)  # an old page's click takes nothing back
    A.dismiss(2)
    A.dismiss(1)
    assert A.notice()["areas"] == []


def test_a_store_that_cannot_be_read_asks_nothing(live, library, monkeypatch):
    _files(live, {"safety_settings.json": PLANTED["safety_settings.json"]})
    library({"safety_settings.json": TAKEN})
    assert A.notice()["areas"]

    def refuse(key):
        raise kv_store.KvReadError("locked")

    monkeypatch.setattr(kv_store, "kv_get_json_checked", refuse)
    assert A.notice() == {"areas": [], "batch": 0}


def test_the_records_are_read_once(live, library, monkeypatch):
    library({"safety_settings.json": TAKEN})
    A.notice()
    monkeypatch.setattr(A, "_files_taken", lambda record: pytest.fail("read again"))
    A.notice()


def test_the_routes_give_codes_only(app_started):
    r = app_started.get("/api/system/adopted-settings")
    assert r.status_code == 200 and set(r.json()) == {"areas", "batch"}
    assert set(app_started.post("/api/system/adopted-settings/dismiss", json={"batch": 0}).json()) == {"areas", "batch"}
    assert app_started.post("/api/system/adopted-settings/dismiss").status_code == 422


def test_an_import_brings_neither_a_record_nor_a_dismissal():
    from src.backup.merge import _CARRIED_SETTINGS_KEYS, _MERGE_IGNORED

    assert {"merge_batches", "app_state"} <= set(_MERGE_IGNORED)
    assert A.SEEN_KEY.startswith(_CARRIED_SETTINGS_KEYS)  # this library's own dismissal survives a later import


def test_the_notice_is_wired_and_every_area_has_its_words():
    js = (_STATIC / "app-sources.js").read_text(encoding="utf-8")
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    fn = js.split("async function adoptedSettingsCheck()", 1)[1].split("async function", 1)[0]
    for area in A.AREAS:
        assert f"{area}: () => t(" in fn
    assert '<dialog id="adopted-settings"' in html and 'data-on-click="adoptedSettingsDismiss()"' in html
    assert "adoptedSettingsCheck" in (_STATIC / "app-boot.js").read_text(encoding="utf-8")
    assert (_STATIC / "oo-on.js").read_text(encoding="utf-8").count('"adoptedSettingsDismiss"') == 2
