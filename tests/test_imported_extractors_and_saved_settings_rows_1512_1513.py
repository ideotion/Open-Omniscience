"""Rows 1512 and 1513: imported AI extractors wait to be switched on here, and settings are read from the store."""

from __future__ import annotations

import importlib
import json
import sqlite3
import subprocess

import pytest

from src.backup import adopted_settings as A
from src.backup.import_reports import render_import_report_markdown
from src.config import kv_store as kv
from tests.js_source_helper import app_js, function_source
from tests.node_program import node_file

_MODULES = {
    "src.config.app_settings": ("settings.app", "app_settings.json"),
    "src.scheduler.settings": ("settings.scheduler", "scheduler_settings.json"),
    "src.custody.settings": ("settings.custody", "custody_settings.json"),
}


@pytest.fixture
def live(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    kv.kv_invalidate()
    kv.clear_failures()
    yield tmp_path
    kv.kv_invalidate()
    kv.clear_failures()


def _stored(path, key):
    with sqlite3.connect(path / "open_omniscience.db") as con:
        row = con.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


# ---- row 1513 ----


@pytest.mark.parametrize("modname", list(_MODULES))
@pytest.mark.parametrize("failure", [
    sqlite3.OperationalError("database is locked"),
    sqlite3.OperationalError("disk I/O error"),
    sqlite3.OperationalError("unable to open database file"),
    sqlite3.DatabaseError("file is not a database"),
    PermissionError("denied"),
    RuntimeError("no key"),
])  # fmt: skip
def test_an_unanswered_read_gives_the_defaults_and_keeps_the_row(live, monkeypatch, modname, failure):
    mod = importlib.import_module(modname)
    key, name = _MODULES[modname]
    kv.kv_set_json(key, {"mine": 1})
    (live / name).write_text(json.dumps({"old": 1}), encoding="utf-8")
    kv.kv_invalidate()
    real = kv._read_value

    def fail(*a, **k):
        raise failure

    monkeypatch.setattr(kv, "_read_value", fail)
    assert mod._read_raw() is None
    mod.load_settings()  # the defaults for this call, never an error
    monkeypatch.setattr(kv, "_read_value", real)
    kv.clear_failures()
    assert json.loads(_stored(live, key)) == {"mine": 1}
    assert mod._read_raw() == {"mine": 1}


@pytest.mark.parametrize("modname", list(_MODULES))
@pytest.mark.parametrize("value", ["{not json", "[1]"])
def test_a_damaged_row_stays(live, modname, value):
    mod = importlib.import_module(modname)
    key, name = _MODULES[modname]
    kv.kv_set_json(key, {"mine": 1})
    with sqlite3.connect(live / "open_omniscience.db") as con:
        con.execute("UPDATE app_state SET value = ? WHERE key = ?", (value, key))
    kv.kv_invalidate()
    (live / name).write_text(json.dumps({"old": 1}), encoding="utf-8")
    assert mod._read_raw() is None
    assert _stored(live, key) == value


@pytest.mark.parametrize("modname", list(_MODULES))
def test_an_upgrade_from_before_0_2_still_takes_the_file_once(live, modname):
    mod = importlib.import_module(modname)
    key, name = _MODULES[modname]
    (live / name).write_text(json.dumps({"old": 1}), encoding="utf-8")
    assert mod._read_raw() == {"old": 1}
    assert json.loads(_stored(live, key)) == {"old": 1}


@pytest.mark.parametrize("modname", [*_MODULES, "src.safety.settings"])
@pytest.mark.parametrize("read", ["_read_raw", "_read_raw_strict"])
def test_a_choice_saved_while_the_old_file_is_read_stays(live, monkeypatch, modname, read):
    mod = importlib.import_module(modname)
    key, name = {**_MODULES, "src.safety.settings": ("settings.safety", "safety_settings.json")}[modname]
    (live / name).write_text(json.dumps({"old": 1}), encoding="utf-8")
    real = mod._read_json_file

    def saved_meanwhile():
        kv.kv_set_json(key, {"mine": 1})
        return real()

    monkeypatch.setattr(mod, "_read_json_file", saved_meanwhile)
    assert getattr(mod, read)() == {"mine": 1}
    assert json.loads(_stored(live, key)) == {"mine": 1} and kv.kv_get_json(key) == {"mine": 1}


@pytest.mark.parametrize("fails", ["write", "read back"])
@pytest.mark.parametrize("modname", [*_MODULES, "src.safety.settings"])
@pytest.mark.parametrize("read", ["_read_raw", "_read_raw_strict"])
def test_what_was_saved_meanwhile_stays_the_answer(live, monkeypatch, modname, read, fails):
    mod = importlib.import_module(modname)
    key, name = {**_MODULES, "src.safety.settings": ("settings.safety", "safety_settings.json")}[modname]
    (live / name).write_text(json.dumps({"old": 1}), encoding="utf-8")
    real, reads = mod._read_json_file, (kv._read_value, kv._open)

    def busy(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    def saved_meanwhile():
        kv.kv_set_json(key, {"mine": 1})
        if fails == "write":
            monkeypatch.setattr(kv, "kv_set_json", busy)
        else:
            kv.kv_invalidate()
            monkeypatch.setattr(kv, "kv_set_json", lambda *a, **k: None)
            monkeypatch.setattr(kv, "_read_value", busy)
            monkeypatch.setattr(kv, "_open", busy)
        return real()

    monkeypatch.setattr(mod, "_read_json_file", saved_meanwhile)
    if fails == "write":
        assert getattr(mod, read)() == {"mine": 1}
    elif read == "_read_raw" and modname in _MODULES:
        assert mod._read_raw() is None
    else:
        with pytest.raises((kv.KvReadError, RuntimeError, ValueError)):
            getattr(mod, read)()
    monkeypatch.setattr(kv, "_read_value", reads[0])
    monkeypatch.setattr(kv, "_open", reads[1])
    assert json.loads(_stored(live, key)) == {"mine": 1}


def test_the_connection_settings_stay_closed_on_a_failed_read(live, monkeypatch):
    from src.safety import settings as safety

    kv.kv_set_json("settings.safety", {"fetch_mode": "protected"})
    (live / "safety_settings.json").write_text(json.dumps({"fetch_mode": "transparent"}), encoding="utf-8")
    kv.kv_invalidate()

    def fail(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(kv, "_read_value", fail)
    with pytest.raises(kv.KvReadError):
        safety._read_raw()
    assert json.loads(_stored(live, "settings.safety")) == {"fetch_mode": "protected"}


# ---- row 1512 ----


def _prompts(live, *rows):
    """``rows``: (label, run_on_ingest, enabled, imported)."""
    kv.kv_set_json("x", {})
    with sqlite3.connect(live / "open_omniscience.db") as con:
        con.execute("CREATE TABLE ai_custom_prompt (id INTEGER PRIMARY KEY, label, run_on_ingest, enabled)")
        con.execute("CREATE TABLE merged_rows (batch_id, table_name, row_id)")
        for i, (label, auto, enabled, imported) in enumerate(rows, 1):
            con.execute("INSERT INTO ai_custom_prompt VALUES (?, ?, ?, ?)", (i, label, auto, enabled))
            con.execute("INSERT INTO merged_rows VALUES (1, 'watches', ?)", (i,))
            if imported:
                con.execute("INSERT INTO merged_rows VALUES (1, 'ai_custom_prompt', ?)", (i,))


def test_the_notice_lists_only_imported_prompts_that_run_by_themselves_and_once(live):
    _prompts(live, ("mine", 1, 1, 0), ("off", 0, 1, 1), ("disabled", 1, 0, 1), ("x" * 500, 1, 1, 1))
    n = A.notice()
    assert n["prompts"] == ["x" * 80] and n["prompts_more"] == 0 and n["areas"] == []
    A.dismiss([])  # an answer that did not see them leaves the question open
    assert A.notice()["prompts"]
    A.dismiss([], True)
    assert "prompts" not in A.notice()
    A.dismiss(["app_settings.json"])
    assert kv.kv_get_json(A.SEEN_KEY) == {"files": ["app_settings.json"], "prompts": True}
    with sqlite3.connect(live / "open_omniscience.db") as con:
        assert con.execute("SELECT SUM(run_on_ingest) FROM ai_custom_prompt").fetchone() == (3,), "nothing was switched off"


def test_an_unreadable_label_or_an_odd_value_hides_nothing(live):
    """The runner takes only the value 1, so the notice does too, and a label that is no text is still listed."""
    _prompts(live, ("evil", 1, 1, 1), ("decoy", 2, 1, 1), ("decoy", 1, 2, 1), (" ", 1, 1, 1))
    with sqlite3.connect(live / "open_omniscience.db") as con:
        con.execute("UPDATE ai_custom_prompt SET label = CAST(x'ff61' AS TEXT) WHERE id IN (2, 3)")
        con.execute("INSERT INTO ai_custom_prompt VALUES (9, CAST(x'ff62' AS TEXT), 1, 1)")
        con.execute("INSERT INTO merged_rows VALUES (1, 'ai_custom_prompt', 9)")
    assert A.notice()["prompts"] == ["evil", "?", "\ufffdb"]


def test_a_first_look_that_finds_none_closes_the_question(live, monkeypatch):
    """One the person switches on later is their own choice, never asked about."""
    _prompts(live, ("arrived off", 0, 1, 1))
    assert "prompts" not in A.notice()
    with sqlite3.connect(live / "open_omniscience.db") as con:
        con.execute("UPDATE ai_custom_prompt SET run_on_ingest = 1")
    monkeypatch.setattr(A, "_imported_auto_prompts", lambda: pytest.fail("asked again"))
    assert "prompts" not in A.notice()


def test_a_library_that_could_not_be_asked_leaves_the_question_open(live, monkeypatch):
    kv.kv_set_json("x", {})  # a library without the tables yet
    assert "prompts" not in A.notice() and kv.kv_get_json(A.SEEN_KEY) is None
    _prompts(live, ("off", 0, 1, 1))
    monkeypatch.setattr(kv, "kv_set_json", lambda *a, **k: (_ for _ in ()).throw(kv.KvWriteRefused("busy")))
    assert A.notice() == {"areas": [], "files": []}, "a refused record is no error"


def test_a_page_load_never_waits_to_record_that_there_are_none(live, monkeypatch):
    """A restore's hold, another writer, or a library switched meanwhile: nothing is recorded, a later load does it."""
    import threading

    from src.database.writer import write_gate

    _prompts(live, ("off", 0, 1, 1))
    monkeypatch.setattr(kv, "KV_WRITE_WAIT_S", 20)
    saves, real = [], kv.kv_set_json
    monkeypatch.setattr(kv, "kv_set_json", lambda *a, **k: (saves.append(a), real(*a, **k)))
    for hold in (write_gate.acquire, None):
        done, up = threading.Event(), threading.Event()

        def other(hold=hold, done=done, up=up):
            if hold:
                hold()
                up.set()
                done.wait(30)
                write_gate.release()
            else:
                with kv.hold_writes(1):
                    up.set()
                    done.wait(30)

        t = threading.Thread(target=other)
        t.start()
        assert up.wait(10)
        try:
            assert A.notice() == {"areas": [], "files": []} and not saves
        finally:
            done.set()
            t.join()
    look = A._imported_auto_prompts
    monkeypatch.setattr(A, "_imported_auto_prompts", lambda: (look(), kv.kv_invalidate())[0])  # the file is switched after the look
    A.notice()
    assert kv.kv_get_json(A.SEEN_KEY) is None
    monkeypatch.setattr(A, "_imported_auto_prompts", look)
    A.notice()
    assert kv.kv_get_json(A.SEEN_KEY) == {"files": [], "prompts": True}


def test_a_long_list_says_how_many_it_leaves_out(live):
    _prompts(live, *[(f"p{i}", 1, 1, 1) for i in range(53)])
    n = A.notice()
    assert len(n["prompts"]) == 50 and n["prompts_more"] == 3


def test_a_store_without_the_tables_has_no_prompts(live):
    assert "prompts" not in A.notice()
    kv.kv_set_json("x", {})
    assert "prompts" not in A.notice()


def test_the_report_says_how_many_were_switched_off():
    md = render_import_report_markdown({"plan": {"ai_custom_prompt": {"new": 3, "auto_off": 2}}})
    assert "The backup had 2 set to run by themselves on new articles." in md
    for plan in ({"ai_custom_prompt": {"new": 3}}, {"ai_custom_prompt": {"auto_off": "2"}}, {"ai_custom_prompt": 7}, {}):
        assert "run by themselves" not in render_import_report_markdown({"plan": plan})


_DIALOG = """
const els = {}, calls = [];
const $ = (id) => (els[id] = els[id] || { hidden: null, html: "", showModal() { this.open = true; }, close() { this.open = false; } });
const window = {}, esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;"), fmtNum = (n) => String(n);
const ooLiveHtml = (el, fn) => { el.html = fn(); }, toast = () => {}, _failMsg = () => "";
const api = async (url, o) => { calls.push([url, o ? JSON.parse(o.body) : null]); return ANSWER; };
let _adoptedPrompts = false, _adoptedSettingsFiles = [];
"""


@pytest.mark.parametrize("answer, opened", [
    ({"areas": [], "files": [], "prompts": ["<b>x</b>", "y"], "prompts_more": 3}, True),
    ({"areas": ["ai"], "files": ["app_settings.json"]}, True),
    ({"areas": [], "files": []}, False),
])  # fmt: skip
def test_the_dialog_shows_what_there_is_and_got_it_answers_for_it(answer, opened):
    js = app_js()
    prog = (f"const ANSWER = {json.dumps(answer)};" + _DIALOG + "async " + function_source(js, "adoptedSettingsCheck") + "\nasync "
            + function_source(js, "adoptedSettingsDismiss") + """
(async () => { await adoptedSettingsCheck(); const open = !!els["adopted-settings"].open; await adoptedSettingsDismiss();
process.stdout.write(JSON.stringify({ open, els, sent: calls.at(-1) })); })();""")
    out = subprocess.run(["node", str(node_file(prog))], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert out.returncode == 0, out.stderr[-1500:]
    got = json.loads(out.stdout)
    prompts = answer.get("prompts", [])
    assert got["open"] is opened
    assert got["sent"] == ["/api/system/adopted-settings/dismiss", {"files": answer["files"], "prompts": bool(prompts)}]
    if not opened:
        return
    for part, there in (("adopted-settings", answer["areas"]), ("adopted-prompts", prompts)):
        assert got["els"][f"{part}-p"]["hidden"] is (not there) and got["els"][f"{part}-list"]["hidden"] is (not there)
    said = got["els"]["adopted-prompts-list"]["html"]
    assert said == ("<li><bdi>&lt;b>x&lt;/b></bdi></li><li><bdi>y</bdi></li><li>and 3 more</li>" if prompts else "")


def test_the_dismiss_route_passes_the_answer_about_the_extractors(monkeypatch):
    from src.api import system

    seen = []
    monkeypatch.setattr(A, "dismiss", lambda *a: seen.append(a))
    monkeypatch.setattr(A, "notice", lambda: {})
    system.adopted_settings_dismiss(system.AdoptedSettingsSeen(files=[], prompts=True))
    system.adopted_settings_dismiss(system.AdoptedSettingsSeen(files=["app_settings.json"]))
    assert seen == [([], True), (["app_settings.json"], False)]


@pytest.mark.parametrize("plan, said", [
    ({"ai_custom_prompt": {"new": 2, "auto_off": 2}}, True),
    ({"ai_custom_prompt": {"new": 2}}, False),
    ({}, False),
])  # fmt: skip
def test_the_page_says_it_under_the_import_table(plan, said):
    prog = ("const window = {}; const esc = (s) => String(s), fmtNum = (n) => String(n);\n" + function_source(app_js(), "_v2PlanTable")
            + f"\nprocess.stdout.write(_v2PlanTable({json.dumps(plan)}));")
    out = subprocess.run(["node", str(node_file(prog))], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert out.returncode == 0, out.stderr[-1500:]
    assert ("no longer run by themselves on new articles: 2." in out.stdout) is said
