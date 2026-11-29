"""Row 499 (R861 d/e): a columnar-store file the watcher did not overwrite is never reported "wiped", and the note given when
the erase is SCHEDULED never says "destroyed" before it happened nor "encrypted" without the R820/R821 evidence."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from src.safety import uninstall as U

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="watcher uses POSIX detach + shells")


def _run(tmp_path, data, store):
    log = tmp_path / "uninstall-audit.log"
    plan = {"files": [], "venv": None, "app_folder": None, "wipe_data_dir": str(data), "wipe_store_dir": str(store),
            "passes": None, "enc_names": [], "app_only": U._app_only(None), "keys_spec": U._keys_spec(),
            "hf_token_files": list(U._hf_token_files()), "shaped_spec": U._shaped_spec({"broad": False}),
            "audit_log": str(log)}
    src = U._WATCHER_SRC.replace("__PID_PROBE__", "def pid_alive(p): return False")
    subprocess.run([sys.executable, "-I", "-c", src, "999999999", json.dumps(plan)], check=True, timeout=60, cwd=tmp_path)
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
    assert "will be overwritten" in low and "SSD" in note and "uninstall log" in low, note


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
