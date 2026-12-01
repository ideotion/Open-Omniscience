"""Row 567 (R886): an open keyword-index window is asked again while the process runs, and says why it waits.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Until row 567 the only retry of a window the drain left open (storage guard, short memory or disk, a failed rebuild) was
the next process start, and once the cause cleared the task manager said nothing. Plan's conditions, pinned here:

  1. whenever the window is open and nothing rebuilds, the task-manager line and the keyword views' note say
     "waiting: <reason>", never "being rebuilt" and never nothing;
  2. the field diagnostics carry the retry as counts and one-word tokens only, no paths, and opening it reads no database;
  3. the new strings ship in all 12 languages.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

import src.analytics.bulk_build as bb
from src.analytics.bulk_build import DRAIN_KEEP, open_window, read_state
from src.database.models import Base
from tests._app_engine import app_sqlite_engine

ROOT = Path(__file__).resolve().parents[1]
LANGS = ("en", "fr", "de", "es", "id", "pt", "ru", "ar", "hi", "bn", "ja", "zh")

NOTES = {
    "import": "Keyword figures are not rebuilt yet: they wait for the running import to finish. This view may take longer until then.",
    "guard": "Keyword figures are not rebuilt yet: writing to the database is paused because its storage needs attention. This view may take longer until then.",
    "room": "Keyword figures are not rebuilt yet: there is not enough free memory or disk space to rebuild them. This view may take longer until then.",
    "failed": "Keyword figures are not rebuilt yet: the last rebuild did not finish; the app tries again within a few minutes. This view may take longer until then.",
    "retry": "Keyword figures are not rebuilt yet: the app starts rebuilding them within a few minutes. This view may take longer until then.",
}


@pytest.fixture(autouse=True)
def _no_loop(monkeypatch):
    """No test here leaves a retry thread behind; the loop itself is driven by hand where it is tested."""
    monkeypatch.setattr(bb, "ensure_heal_retry", lambda: False)
    monkeypatch.setitem(bb._LAST_WAIT, "reason", None)
    bb._RETRY_STOP.clear()  # an app shutdown earlier in the same process (a lifespan test) leaves the stop set
    yield
    bb._RETRY_STOP.clear()


@pytest.fixture()
def roomy(monkeypatch):
    monkeypatch.setattr("src.database.article_indexes._available_ram_bytes", lambda: 64 * 10**9)
    monkeypatch.setattr("src.database.article_indexes._free", lambda _p: 10**12)
    monkeypatch.setattr("src.database.article_indexes._floor_bytes", lambda: 10**6)


@pytest.fixture()
def nothing_runs(monkeypatch):
    monkeypatch.setattr(bb, "_running_rebuilder", lambda: None)
    monkeypatch.setattr(bb, "_import_running", lambda **k: False)
    monkeypatch.setattr(bb, "_storage_guard_engaged", lambda: False)
    monkeypatch.setattr(bb, "_guard_holds", lambda: False)
    # an erase test earlier in the same process leaves its latch (R802): these passes are about the store, not the folder
    monkeypatch.setattr("src.paths.erased_folder_of", lambda p: False)


def _open(tmp_path):
    eng = app_sqlite_engine(tmp_path / "c.db")
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng, future=True)()
    open_window(s, keep=DRAIN_KEEP, reason="test")
    s.close()
    return eng


# --- one pass ---------------------------------------------------------------------------------------------- #
def test_a_pass_with_no_marker_answers_closed(tmp_path, nothing_runs):
    eng = app_sqlite_engine(tmp_path / "c.db")
    Base.metadata.create_all(eng)
    assert bb.retry_once(eng) == "closed"
    eng.dispose()


def test_a_pass_starts_the_heal_when_nothing_holds_it(tmp_path, roomy, nothing_runs, monkeypatch):
    eng = _open(tmp_path)
    calls: list[object] = []
    monkeypatch.setattr(bb, "_start_heal", lambda e=None, **k: calls.append(e) or "started")
    assert bb.retry_once(eng) == "started" and calls == [eng]
    eng.dispose()


def test_a_pass_never_starts_a_second_rebuild(tmp_path, roomy, nothing_runs, monkeypatch):
    eng = _open(tmp_path)
    monkeypatch.setattr(bb, "_running_rebuilder", lambda: "drain")
    monkeypatch.setattr(bb, "_start_heal", lambda e=None, **k: pytest.fail("a rebuild already runs"))
    assert bb.retry_once(eng) == "rebuilding"
    eng.dispose()


def test_a_pass_waits_while_the_guard_holds(tmp_path, roomy, nothing_runs, monkeypatch):
    eng = _open(tmp_path)
    monkeypatch.setattr(bb, "_storage_guard_engaged", lambda: True)
    monkeypatch.setattr(bb, "_start_heal", lambda e=None, **k: pytest.fail("the guard holds writes"))
    assert bb.retry_once(eng) == "guard"
    eng.dispose()


def test_a_pass_waits_when_memory_is_short_and_records_why(tmp_path, nothing_runs, monkeypatch):
    eng = _open(tmp_path)
    monkeypatch.setattr(bb, "rebuild_preflight", lambda s, rows: {"sufficient": False, "ram_short": True})
    monkeypatch.setattr(bb, "_room_reason", lambda room: "memory")
    monkeypatch.setattr(bb, "_start_heal", lambda e=None, **k: pytest.fail("room is short"))
    assert bb.retry_once(eng) == "waiting"
    assert bb.waiting_reason() == "memory"
    eng.dispose()


def test_an_unreadable_marker_starts_nothing(tmp_path, nothing_runs, monkeypatch):
    eng = _open(tmp_path)
    monkeypatch.setattr(bb, "read_state", lambda s: {"since": "unknown", "planned": []})
    monkeypatch.setattr(bb, "_start_heal", lambda e=None, **k: pytest.fail("never a rebuild on a guess"))
    assert bb.retry_once(eng) == "unreadable"
    eng.dispose()


def test_a_pass_never_raises(nothing_runs, monkeypatch):
    class _Boom:
        def connect(self, *a, **k):
            raise RuntimeError("swapped")

    monkeypatch.setattr(bb, "read_state", lambda s: (_ for _ in ()).throw(RuntimeError("x")))
    assert bb.retry_once(_Boom()) == "unreadable"


# --- the loop ---------------------------------------------------------------------------------------------- #
def test_the_loop_ends_once_the_window_closes(monkeypatch):
    outcomes = iter(["guard", "waiting", "closed", "started"])
    monkeypatch.setattr(bb, "HEAL_RETRY_S", 0.0)
    monkeypatch.setattr(bb, "retry_once", lambda engine=None, **k: next(outcomes))
    monkeypatch.setitem(bb._RETRY, "running", True)
    monkeypatch.setitem(bb._RETRY, "passes", 0)
    bb._RETRY_STOP.clear()
    t = threading.Thread(target=bb._retry_loop, daemon=True)
    t.start()
    t.join(10)
    assert not t.is_alive()
    st = bb.retry_state()
    assert st["passes"] == 3 and st["last_outcome"] == "closed" and st["running"] is False
    assert next(outcomes) == "started", "no pass after the window closed"


# --- lane D's read: restore, shutdown, erase, interval, unusable marker -------------------------------------- #
def test_a_pass_never_starts_the_heal_while_a_restore_holds(tmp_path, monkeypatch):
    """Red/green: the real ``_import_running`` and the real restore hold, the heal's start replaced by a recorder."""
    from src.jobs import background

    eng = _open(tmp_path)
    monkeypatch.setattr("src.paths.erased_folder_of", lambda p: False)
    monkeypatch.setattr("src.database.article_indexes._available_ram_bytes", lambda: 64 * 10**9)
    monkeypatch.setattr("src.database.article_indexes._free", lambda _p: 10**12)
    monkeypatch.setattr("src.database.article_indexes._floor_bytes", lambda: 10**6)
    monkeypatch.setattr(bb, "_running_rebuilder", lambda: None)
    monkeypatch.setattr(bb, "_storage_guard_engaged", lambda: False)
    started: list[str] = []
    monkeypatch.setattr(bb.HEAL_JOB, "start", lambda **k: started.append("heal") or {})
    background.hold_starts_for_restore()
    try:
        assert bb.retry_once(eng) == "import" and started == []
        assert bb.waiting_reason() == "import"
    finally:
        background.release_restore_hold()
    assert bb.retry_once(eng) == "started" and started == ["heal"]
    eng.dispose()


def test_the_start_itself_is_gated_by_the_restore_lock(monkeypatch):
    """A restore that opens its hold after the pass's own check is still seen at the start, under the restore's lock."""
    from src.jobs import background

    started: list[str] = []

    class _Job:
        stops_for_restore = False
        kind = "x"

        def start(self, **k):
            started.append("x")

    background.hold_starts_for_restore()
    try:
        assert background.start_unless_restore_held(_Job()) == "restore" and started == []
    finally:
        background.release_restore_hold()
    seq = background.stop_all_count()
    monkeypatch.setattr(background, "_STOP_ALL_SEQ", seq + 1)
    assert background.start_unless_restore_held(_Job(), stop_seq=seq) == "stopped" and started == []
    assert background.start_unless_restore_held(_Job(), stop_seq=seq + 1) == "started" and started == ["x"]


def test_an_unreadable_import_check_reads_as_running_for_the_gate_only(monkeypatch):
    from src.backup import import_queue
    from src.scheduler import runner

    monkeypatch.setattr(import_queue, "get_import_queue", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(runner, "exclusive_window_open", lambda: False)
    assert bb._import_running() is False
    assert bb._import_running(unreadable=True) is True


def test_shutdown_ends_the_loop_and_a_pass_after_it_reads_nothing(monkeypatch):
    from src.jobs import background

    seq = background.stop_all_count()
    monkeypatch.setattr(background, "_STOP_ALL_SEQ", seq + 1)
    monkeypatch.setattr("src.database.session.engine", None)
    assert bb.retry_once(object(), stop_seq=seq) == "stopped"
    assert "stopped" in bb.RETRY_FINAL


def test_stop_heal_retry_ends_a_waiting_loop(monkeypatch):
    import importlib

    real = importlib.import_module("src.analytics.bulk_build")
    monkeypatch.setattr(real, "HEAL_RETRY_S", 3600.0)
    monkeypatch.setattr(real, "retry_once", lambda engine=None, **k: pytest.fail("no pass after the stop"))
    monkeypatch.setitem(real._RETRY, "running", False)
    real._RETRY_STOP.clear()
    t = threading.Thread(target=real._retry_loop, daemon=True)
    real._RETRY_THREAD[0] = t
    real._RETRY["running"] = True
    t.start()
    assert real.stop_heal_retry(5.0) is True and not t.is_alive()
    assert real.retry_state()["running"] is False
    real._RETRY_STOP.clear()


def test_a_drain_ending_after_the_shutdown_starts_no_new_loop(monkeypatch):
    """Lane D's re-read: the stop is sticky until the next app start."""
    import importlib

    real = importlib.import_module("src.analytics.bulk_build")
    monkeypatch.setitem(real._RETRY, "running", False)
    saved = real._RETRY_THREAD[0]
    real._RETRY_THREAD[0] = None
    started: list[object] = []
    monkeypatch.setattr(real.threading, "Thread", lambda **k: started.append(k) or pytest.fail("a loop after the shutdown"))
    try:
        assert real.stop_heal_retry(0.1) is True
        assert real.ensure_heal_retry() is False and started == []
    finally:
        real.allow_heal_retry()
        real._RETRY_STOP.clear()
        real._RETRY_THREAD[0] = saved
    src = (ROOT / "src/api/main.py").read_text(encoding="utf-8")
    assert "allow_heal_retry()" in src


def test_the_shutdown_stops_the_retry_before_the_jobs():
    src = (ROOT / "src/api/main.py").read_text(encoding="utf-8")
    assert src.index("stop_heal_retry(2.0)") < src.index("jobs_left = stop_all_jobs(5.0)")


def test_an_erased_data_folder_ends_the_loop(monkeypatch):
    monkeypatch.setattr("src.paths.erased_folder_of", lambda p: True)
    monkeypatch.setattr("src.database.session.engine", None)
    assert bb.retry_once(object()) == "erased"
    assert "erased" in bb.RETRY_FINAL


def test_a_marker_that_names_nothing_settles_once(tmp_path, nothing_runs, monkeypatch):
    eng = _open(tmp_path)
    monkeypatch.setattr(bb, "read_state", lambda s: {"since": "2026-11-30T00:00:00+00:00", "planned": []})
    monkeypatch.setattr(bb, "_start_heal", lambda e=None, **k: pytest.fail("a heal could only find it unusable again"))
    assert bb.retry_once(eng) == "unusable" and "unusable" in bb.RETRY_FINAL
    eng.dispose()


@pytest.mark.parametrize(("raw", "want"), [(None, 600.0), ("", 600.0), ("0", 600.0), ("-5", 600.0), ("nan", 600.0),
                                           ("inf", 600.0), ("abc", 600.0), ("5", 60.0), ("900", 900.0)])
def test_the_interval_is_clamped(raw, want):
    assert bb._retry_interval(raw) == want


def test_the_drain_starts_the_loop_when_it_leaves_the_window_open():
    src = (ROOT / "src/api/backup_v2.py").read_text(encoding="utf-8")
    assert 'if not ix_window.get("complete"):' in src and "_bb.ensure_heal_retry()" in src


# --- 1. never "being rebuilt" while nothing rebuilds ------------------------------------------------------- #
@pytest.mark.parametrize(
    ("reason", "frame"),
    [("import", "FRAME_WAITING_IMPORT"), ("failed", "FRAME_WAITING_FAILED"), ("retry", "FRAME_WAITING_RETRY")],
)
def test_the_task_manager_line_names_the_reason(tmp_path, roomy, nothing_runs, monkeypatch, reason, frame):
    eng = _open(tmp_path)
    monkeypatch.setattr(bb, "waiting_reason", lambda: reason)
    line = bb.owed_waiting_line(eng)
    assert getattr(line, "i18n", None) == getattr(bb, frame)
    assert "rebuilding" not in str(line).lower() or reason == "retry"
    eng.dispose()


def test_the_waiting_reason_follows_the_live_checks(monkeypatch):
    monkeypatch.setattr(bb, "_import_running", lambda: True)
    monkeypatch.setattr(bb, "_guard_holds", lambda: True)
    assert bb.waiting_reason() == "import"
    monkeypatch.setattr(bb, "_import_running", lambda **k: False)
    assert bb.waiting_reason() == "guard"
    monkeypatch.setattr(bb, "_guard_holds", lambda: False)
    assert bb.waiting_reason() == "retry"
    bb.note_wait("failed")
    assert bb.waiting_reason() == "failed"
    assert set(bb.WAIT_REASONS) >= {"import", "guard", "memory", "disk", "memory_and_disk", "failed", "retry"}


def test_an_import_is_read_from_the_queue_and_the_exclusive_window(monkeypatch):
    """The live check reads the real modules (a wrong import path would read as "no import" for ever)."""
    from src.backup import import_queue
    from src.scheduler import runner

    class _Q:
        def __init__(self, state):
            self.state = state

        def status(self):
            return {"state": self.state}

    monkeypatch.setattr(import_queue, "get_import_queue", lambda: _Q("idle"))
    monkeypatch.setattr(runner, "exclusive_window_open", lambda: False)
    assert bb._import_running() is False
    monkeypatch.setattr(runner, "exclusive_window_open", lambda: True)
    assert bb._import_running() is True
    monkeypatch.setattr(runner, "exclusive_window_open", lambda: False)
    monkeypatch.setattr(import_queue, "get_import_queue", lambda: _Q("running"))
    assert bb._import_running() is True


def test_window_status_is_counts_and_a_reason(tmp_path, nothing_runs, monkeypatch):
    eng = _open(tmp_path)
    monkeypatch.setattr(bb, "waiting_reason", lambda: "retry")
    s = sessionmaker(bind=eng, future=True)()
    st = bb.window_status(s)
    s.close()
    assert set(st) == {"since", "planned", "absent", "rebuilding", "waiting"}
    assert isinstance(st["planned"], int) and isinstance(st["absent"], int)
    assert st["rebuilding"] is None and st["waiting"] == "retry"
    eng.dispose()


def test_the_client_maps_every_reason_and_never_says_being_rebuilt():
    core = (ROOT / "src/static/app-core.js").read_text(encoding="utf-8")
    body = core.split("function ooWindowNoteText(rb)", 1)[1].split("\n    }\n", 1)[0]
    head = body.split("let s = t(", 1)[0]
    for note in NOTES.values():
        assert note in head, note
    assert "being rebuilt" not in head
    for reason in ("import", "guard", "memory", "disk", "memory_and_disk", "failed"):
        assert f'"{reason}"' in head


@pytest.mark.parametrize(("path", "fn"), [("src/static/simple/simple.js", "windowWaitText"), ("src/static/reader.js", "_kwWindowWait")])
def test_the_simple_view_and_the_reader_hover_name_the_reason_too(path, fn):
    js = (ROOT / path).read_text(encoding="utf-8")
    body = js.split(f"function {fn}(w)", 1)[1].split("\n  }\n", 1)[0]
    for note in NOTES.values():
        assert note in body, note
    assert f"{fn}(rb.waiting)" in js


# --- 2. the diagnostics block: counts and tokens, no database ---------------------------------------------- #
def test_the_diagnostics_block_reads_no_database_and_keeps_only_tokens(monkeypatch):
    from src.api.diagnostics import field_import

    monkeypatch.setattr(bb, "_running_rebuilder", lambda: None)
    monkeypatch.setattr(bb, "waiting_reason", lambda: "memory_and_disk")
    monkeypatch.setitem(bb._RETRY, "running", True)
    monkeypatch.setitem(bb._RETRY, "passes", 4)
    monkeypatch.setitem(bb._RETRY, "last_pass_at", "2026-11-30T20:00:00+00:00")
    monkeypatch.setitem(bb._RETRY, "last_outcome", "waiting")
    monkeypatch.setattr("src.database.session.engine", None)  # any database read would fail loudly below
    payload = field_import.build_drain_status()
    kw = payload["keyword_index_window"]
    assert kw == {
        "running": True, "passes": 4, "interval_s": bb.HEAL_RETRY_S, "at": "2026-11-30T20:00:00+00:00",
        "outcome": "waiting", "state": "waiting", "reason": "memory and disk",
    }
    assert "/" not in json.dumps(kw), "no path"


# --- 3. the strings ship ×12 ------------------------------------------------------------------------------- #
@pytest.mark.parametrize("lang", LANGS)
def test_the_new_strings_ship_in_every_language(lang):
    d = json.loads((ROOT / f"src/static/locales/{lang}.json").read_text(encoding="utf-8"))
    for key in (*NOTES.values(), bb.FRAME_WAITING_IMPORT, bb.FRAME_WAITING_FAILED, bb.FRAME_WAITING_RETRY, *bb.FRAMES_WAITING):
        assert d.get(key), f"{lang}: missing {key[:60]}"
        if lang != "en":
            assert d[key] != key, f"{lang}: untranslated {key[:60]}"
    simple = json.loads((ROOT / f"src/static/simple/locales/{lang}.json").read_text(encoding="utf-8"))["strings"]
    for key in NOTES.values():
        assert simple.get(key) == d[key], f"{lang}: the simple view's note differs"
    for key in bb.FRAMES_WAITING:
        for slot in ("{free}", "{needed}", "{ram_free}", "{ram_needed}", "{disk_free}", "{disk_needed}"):
            if slot in key:
                assert slot in d[key], f"{lang}: {slot} lost"


def test_read_state_is_unchanged_by_the_loop(tmp_path):
    eng = _open(tmp_path)
    s = sessionmaker(bind=eng, future=True)()
    assert read_state(s) is not None
    assert s.execute(text("SELECT COUNT(*) FROM derived_meta")).scalar() >= 1
    s.close()
    eng.dispose()
