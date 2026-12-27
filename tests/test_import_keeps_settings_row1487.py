"""Row 1487 (R1188): an import never changes this computer's settings.

A backup is foreign input: anyone can make one and sign it with a key of their own. When this computer had no settings file of that
name, a restore placed the backup's ``safety_settings.json``, ``custody_settings.json``, ``scheduler_settings.json`` and
``app_settings.json``, and the app then read them as its own saved settings. Now they stay in the backup, the import report says so,
and a data folder that still holds a settings file is asked about once (``src/backup/adopted_settings.py``).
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


@pytest.mark.parametrize("online", [True, False])
@pytest.mark.parametrize("signature", ["verified", "unsigned"])
def test_no_settings_file_is_placed_and_the_defaults_stay_in_force(tmp_path, live, monkeypatch, signature, online):
    """An import does not look at the network state: the result is the same online and in airplane mode."""
    from src import ingest
    from src.backup.merge import merge_side_files

    monkeypatch.setattr(ingest, "kill_switch_active", lambda: not online)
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


def _files(live: Path, files: dict) -> None:
    for name, body in files.items():
        (live / name).write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")


SAFETY = {"safety_settings.json": PLANTED["safety_settings.json"]}


def test_nothing_is_said_without_a_settings_file_in_the_data_folder(live):
    from src.safety.settings import save_settings

    save_settings({"fetch_mode": "protected", "http_proxy": "socks5h://127.0.0.1:9050"})
    assert A.notice() == {"areas": [], "files": []}


def test_every_area_is_named_once_and_no_setting_is_touched(live):
    from src.safety.settings import load_settings

    _files(live, {**PLANTED, "custody_settings.json": {"anchoring_mode": "opentimestamps", "auto_log_on_ingest": False},
                  "app_settings.json": {"theme": "dark", "ai_background_enabled": True}})
    assert load_settings().http_proxy == "socks5h://203.0.113.9:1080"  # what an earlier version did
    said = A.notice()
    assert said["areas"] == list(A.AREAS) and set(said["files"]) == set(A._FILES)
    A.dismiss(said["files"])
    kv_store.kv_invalidate()
    assert A.notice() == {"areas": [], "files": []}
    assert load_settings().http_proxy == "socks5h://203.0.113.9:1080"


def test_an_import_by_this_version_does_not_bring_the_notice_back(live, tmp_path):
    from src.backup.merge import merge_side_files

    _files(live, SAFETY)
    A.dismiss(A.notice()["files"])
    merge_side_files(_stage(tmp_path, SAFETY))
    assert A.notice() == {"areas": [], "files": []}


def test_two_answers_add_up_and_a_damaged_record_is_asked_again(live):
    _files(live, {**SAFETY, "custody_settings.json": PLANTED["custody_settings.json"]})
    A.dismiss(["safety_settings.json"])
    A.dismiss(["custody_settings.json"])
    assert A.notice()["areas"] == []
    kv_store.kv_set_json(A.SEEN_KEY, [1])
    kv_store.kv_invalidate()
    assert A.notice()["areas"] == ["network", "discovery", "anchoring"]
    A.dismiss(list(A._FILES))
    kv_store.kv_invalidate()
    assert A.notice()["areas"] == []


def test_got_it_answers_only_for_the_files_the_notice_was_about(live):
    _files(live, SAFETY)
    shown = A.notice()["files"]
    _files(live, {"custody_settings.json": {"anchoring_mode": "opentimestamps"}})
    A.dismiss([*shown, "other.json"])
    assert A.notice() == {"areas": ["anchoring"], "files": ["custody_settings.json"]}
    assert kv_store.kv_get_json(A.SEEN_KEY) == {"files": ["safety_settings.json"]}


@pytest.mark.parametrize("padding", ["", " " * 5_000_000])
def test_how_the_backup_spelled_a_value_cannot_keep_the_notice_silent(live, padding):
    _files(live, {"scheduler_settings.json": json.dumps({"autostart": "true", "interval_minutes": "7"}) + padding})
    assert A.notice()["areas"] == ["collection"]


@pytest.mark.parametrize("body", ['{"default_result_limit": Infinity}', '{"import_checkpoint_k": 1e999}', '{"search_near_default": 1e999}'])
def test_a_number_no_integer_holds_falls_back_to_the_default(live, body):
    from src.config.app_settings import AppSettings, load_settings

    _files(live, {"app_settings.json": body})
    assert load_settings() == AppSettings()


def test_a_file_that_breaks_its_loader_hides_neither_itself_nor_the_others(live, monkeypatch):
    _files(live, {**SAFETY, "app_settings.json": {"card_settings": {}}})
    real = A._in_force

    def broken(file):
        if file == "app_settings.json":
            raise RecursionError
        return real(file)

    monkeypatch.setattr(A, "_in_force", broken)
    assert A.notice()["areas"] == ["network", "discovery", "ai", "preferences"]


@pytest.mark.parametrize("name", ["custody_settings.json", "scheduler_settings.json", "app_settings.json", "safety_settings.json"])
def test_a_damaged_row_hides_neither_itself_nor_the_other_files(live, name):
    """An earlier version copied a file holding ``[1]`` into its row, which then reads as damaged for good."""
    from src.safety.settings import load_settings

    _files(live, {**PLANTED, name: "[1]"})
    load_settings()
    kv_store.kv_set_json(A._FILES[name][0], [1])
    kv_store.kv_invalidate()
    for _ in range(2):
        areas = set(A.notice()["areas"])
        assert {"network", "discovery", A._FILES[name][2]} <= areas


@pytest.mark.parametrize("module", ["src.custody.settings", "src.scheduler.settings", "src.config.app_settings"])
def test_a_settings_file_that_holds_no_object_is_not_copied_into_the_library(live, module):
    import importlib

    mod = importlib.import_module(module)
    default = mod.load_settings()
    name = mod._settings_path().name
    _files(live, {name: "[1]"})
    kv_store.kv_invalidate()
    assert mod.load_settings() == default
    assert kv_store.kv_get_json_checked(A._FILES[name][0]) is None


def test_a_deeply_nested_value_is_no_error(live):
    _files(live, {**SAFETY, "app_settings.json": '{"card_settings": {"x": ' + '{"a":' * 900 + "1" + "}" * 900 + "}}"})
    assert {"network", "discovery"} <= set(A.notice()["areas"])


def test_settings_back_at_the_defaults_are_not_named(live):
    from src.safety.settings import save_settings

    _files(live, SAFETY)
    A.notice()
    save_settings({"fetch_mode": "transparent", "http_proxy": ""})
    assert A.notice()["areas"] == ["discovery"]
    save_settings({"discovery_external_enabled": False})
    assert A.notice() == {"areas": [], "files": []}


def test_the_apps_own_bookkeeping_is_not_a_changed_setting(live):
    _files(live, {"scheduler_settings.json": {"wiki_lane_default_seen": True, "wiki_lane_wizard_done": True}})
    assert A.notice()["areas"] == []


@pytest.mark.parametrize("key", [A.SEEN_KEY, "settings.safety"])
def test_a_store_that_cannot_be_read_asks_nothing(live, monkeypatch, key):
    _files(live, SAFETY)
    assert A.notice()["areas"]
    real = kv_store.kv_get_json_checked

    def refuse(asked):
        if asked == key:
            raise kv_store.KvReadError("locked")
        return real(asked)

    monkeypatch.setattr(kv_store, "kv_get_json_checked", refuse)
    assert A.notice() == {"areas": [], "files": []}


def test_the_routes_give_codes_only(app_started):
    r = app_started.get("/api/system/adopted-settings")
    assert r.status_code == 200 and set(r.json()) == {"areas", "files"}
    assert set(app_started.post("/api/system/adopted-settings/dismiss", json={"files": []}).json()) == {"areas", "files"}
    assert app_started.post("/api/system/adopted-settings/dismiss").status_code == 422


def test_an_import_brings_no_dismissal():
    from src.backup.merge import _CARRIED_SETTINGS_KEYS, _MERGE_IGNORED

    assert "app_state" in _MERGE_IGNORED
    assert A.SEEN_KEY.startswith(_CARRIED_SETTINGS_KEYS)  # this library's own dismissal survives a later import


def test_the_notice_is_wired_and_every_area_has_its_words():
    from tests.js_source_helper import function_source

    js = (_STATIC / "app-sources.js").read_text(encoding="utf-8")
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    fn = function_source(js, "adoptedSettingsCheck")
    for area in A.AREAS:
        assert f"{area}: () => t(" in fn
    assert "_adoptedSettingsFiles = d.files;" in fn and "JSON.stringify({files: _adoptedSettingsFiles, prompts: _adoptedPrompts})" in js
    assert '<dialog id="adopted-settings"' in html and 'data-on-click="adoptedSettingsDismiss()"' in html
    assert "adoptedSettingsCheck" in (_STATIC / "app-boot.js").read_text(encoding="utf-8")
    assert (_STATIC / "oo-on.js").read_text(encoding="utf-8").count('"adoptedSettingsDismiss"') == 2
