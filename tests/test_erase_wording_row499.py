"""Row 499 (R861 d/e): a columnar-store file the watcher did not overwrite is never reported "wiped", and the note given when
the erase is SCHEDULED never says "destroyed" before it happened nor "encrypted" without the R820/R821 evidence."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from src.safety import uninstall as U
from tests._watcher_script import watcher_file

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="watcher uses POSIX detach + shells")


def _run(tmp_path, data, store):
    log = tmp_path / "uninstall-audit.log"
    plan = {"files": [], "venv": None, "app_folder": None, "wipe_data_dir": str(data), "wipe_store_dir": str(store),
            "passes": None, "enc_names": [], "app_only": U._app_only(None), "keys_spec": U._keys_spec(),
            "hf_token_files": list(U._hf_token_files()), "shaped_spec": U._shaped_spec({"broad": False}),
            "audit_log": str(log)}
    src = U._WATCHER_SRC.replace("__PID_PROBE__", "def pid_alive(p): return False")
    subprocess.run([sys.executable, "-I", watcher_file(src), "999999999"], input=(json.dumps(plan) + "\n").encode("ascii"), check=True, timeout=60, cwd=tmp_path)
    return log.read_text(encoding="utf-8")


def _store_line(text):
    return next(ln for ln in text.splitlines() if "columnar store" in ln)


@posix_only
def test_a_hard_linked_columnar_cache_is_counted_and_never_wiped(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "open_omniscience.db").write_bytes(b"S" * 8192)
    store = tmp_path / "columnar-cache"
    store.mkdir()
    cache = store / "analytics.duckdb"
    cache.write_bytes(b"D" * 8192)
    other = tmp_path / "elsewhere.bin"
    os.link(cache, other)  # a second name still holds the data
    line = _store_line(_run(tmp_path, data, store))
    assert "wiped columnar store" not in line, line
    assert "held by another name" in line and "THE ERASE IS NOT COMPLETE" in line, line
    assert other.read_bytes() == b"D" * 8192  # the other name is never written through


@posix_only
def test_a_plain_columnar_cache_is_still_wiped(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "open_omniscience.db").write_bytes(b"S" * 8192)
    store = tmp_path / "columnar-cache"
    store.mkdir()
    (store / "analytics.duckdb").write_bytes(b"D" * 8192)
    line = _store_line(_run(tmp_path, data, store))
    assert "wiped columnar store" in line and "INCOMPLETE" not in line, line


def _note(monkeypatch, tmp_path, header: bytes | None):
    db = tmp_path / "open_omniscience.db"
    if header is not None:
        db.write_bytes(header + b"\0" * 4096)
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_: db)
    return U._overwrite_note()


@pytest.mark.parametrize("header", [b"SQLite format 3\0", bytes(range(16)), None])
def test_the_scheduling_note_claims_nothing_not_yet_done(monkeypatch, tmp_path, header):
    note = _note(monkeypatch, tmp_path, header)
    low = note.lower()
    assert "destroyed" not in low and "encrypted at rest" not in low and "is now" not in low, note
    assert "will be overwritten" in low and "SSD" in note, note


def test_a_plaintext_corpus_is_worded_overwritten(monkeypatch, tmp_path):
    note = _note(monkeypatch, tmp_path, b"SQLite format 3\0")
    assert note.startswith("Your corpus is stored unencrypted") and "a copy may survive" in note, note
    other = _note(monkeypatch, tmp_path, bytes(range(16)))
    assert "unencrypted" not in other and "key material will be overwritten" in other, other


def test_no_reading_makes_no_claim(monkeypatch):
    def boom(**_):
        raise RuntimeError("no database")

    monkeypatch.setattr("src.api.unlock.main_db_path", boom)
    note = U._overwrite_note()
    assert "unencrypted" not in note and "destroyed" not in note.lower()


def _request(tmp_path, monkeypatch, **flags):
    from tests.test_uninstall import _fake_install

    app = _fake_install(tmp_path, monkeypatch)
    data = tmp_path / "data"
    data.mkdir()
    (data / "corpus.db").write_text("x", encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(data))  # never by patching src.paths.data_dir: a module imported under it keeps the lambda
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_: data / "open_omniscience.db")   # row 1499: the library is in it
    return U.request_uninstall(confirm=True, src_dir=app, _spawn=lambda plan, pid: None, _arm_shutdown=lambda: None, **flags)


def test_the_shown_note_says_what_will_be_done_in_keyed_sentences(tmp_path, monkeypatch):
    res = _request(tmp_path, monkeypatch, remove_folder=True, wipe_data=True)
    keys = [p["i18n"] for p in res["note_parts"]]
    # row 1289: this data folder is a shared one (wiped by the app's own names only, not looked through now), so the note says
    # that what turns out to sit on another disk is found and kept when the uninstall runs
    assert res["data_scope"]["broad"] and not res["boundary_checked"]
    assert keys == [U.NOTE_STOP_AND_FOLDER, U.NOTE_DATA_WILL_BE_OVERWRITTEN, U.NOTE_BOUNDARY_UNCHECKED, U.NOTE_LOG_PATH]
    assert res["note_parts"][-1]["vars"] == {"path": res["audit_log"]}
    assert "wiped" not in res["note"] and "destroyed" not in res["note"].lower()
    assert res["note"] == " ".join(k.format(**p.get("vars", {})) for k, p in zip(keys, res["note_parts"], strict=True))
    assert [p["i18n"] for p in res["overwrite_limit_parts"]] == [res["overwrite_limit"]]


def test_a_kept_corpus_note_is_keyed_too(tmp_path, monkeypatch):
    res = _request(tmp_path, monkeypatch)
    assert [p["i18n"] for p in res["note_parts"]] == [U.NOTE_STOP, U.NOTE_DATA_KEPT, U.NOTE_LOG_PATH]
    assert res["overwrite_limit"] is None and res["overwrite_limit_parts"] == []


def test_every_shown_sentence_is_translated_in_every_language():
    from pathlib import Path

    keys = [U.NOTE_NOTHING_TO_REMOVE, U.NOTE_STOP, U.NOTE_STOP_AND_FOLDER, U.NOTE_DATA_WILL_BE_OVERWRITTEN,
            U.NOTE_DATA_ERASED_EARLIER, U.NOTE_DATA_KEPT, U.NOTE_LOG_PATH, U.OVERWRITE_LIMIT_PLAINTEXT, U.OVERWRITE_LIMIT_KEYED,
            U.OVERWRITE_LIMIT_DATA_FOLDER]
    root = Path(__file__).resolve().parents[1]
    for p in sorted((root / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in keys:
            assert d.get(k), (p.name, k)
        assert "{path}" in d[U.NOTE_LOG_PATH], p.name


def test_the_page_renders_the_keyed_parts_and_the_advance_claim_is_gone():
    from pathlib import Path

    js = (Path(__file__).resolve().parents[1] / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    assert "r.note_parts" in js and "p.overwrite_limit_parts" in js
    assert "the key is destroyed" not in js and "your corpus was encrypted" not in js


def test_the_preview_endpoint_carries_the_keyed_limit(monkeypatch):
    from src.api import safety

    monkeypatch.setattr("src.safety.uninstall.plan_uninstall", lambda **_: {"wipe_data_dir": "/x", "audit_log": "/l"})
    monkeypatch.setattr("src.safety.uninstall._overwrite_note", lambda wipe_dir=None, broad=False: U.OVERWRITE_LIMIT_KEYED)
    out = safety.uninstall_plan(mode="secure")
    assert out["overwrite_limit_parts"] == [{"i18n": U.OVERWRITE_LIMIT_KEYED}]


@pytest.mark.parametrize("case", ["outside", "missing", "none"])
def test_no_local_main_database_gets_the_data_folder_wording(monkeypatch, tmp_path, case):
    """Second security read: a non-SQLite backend, a missing file or a database outside the wiped folder never reads as the
    corpus or its key being overwritten."""
    wipe = tmp_path / "data"
    wipe.mkdir()
    db = {"outside": tmp_path / "elsewhere.db", "missing": wipe / "gone.db", "none": None}[case]
    if case == "outside":
        db.write_bytes(bytes(range(16)) + b"\0" * 4096)
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_: db)
    assert U._overwrite_note(wipe) == U.OVERWRITE_LIMIT_DATA_FOLDER


def test_a_database_inside_the_wiped_folder_is_named(monkeypatch, tmp_path):
    wipe = tmp_path / "data"
    wipe.mkdir()
    db = wipe / "open_omniscience.db"
    db.write_bytes(b"SQLite format 3\0" + b"\0" * 4096)
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_: db)
    assert U._overwrite_note(wipe) == U.OVERWRITE_LIMIT_PLAINTEXT
    db.write_bytes(bytes(range(16)) + b"\0" * 4096)
    assert U._overwrite_note(wipe) == U.OVERWRITE_LIMIT_KEYED
