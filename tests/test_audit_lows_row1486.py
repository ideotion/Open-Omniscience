"""Low findings of the 2026-12-24 audit in the app's pages and exports (row 1486)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def test_the_pages_do_what_the_audit_found_missing():
    proc = subprocess.run(["node", str(_ROOT / "tests" / "audit_lows_row1486_node_test.js")], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    assert proc.returncode == 0 and "audit_lows_row1486_node_test.js: OK" in proc.stdout, proc.stdout + proc.stderr


def test_a_json_export_is_saved_as_a_file_like_the_csv():
    from fastapi.testclient import TestClient

    from src.api.main import app

    with TestClient(app) as client:
        for fmt in ("json", "csv"):
            r = client.get("/api/articles/export", params={"format": fmt})
            assert r.status_code == 200
            assert r.headers["content-disposition"] == f"attachment; filename=articles.{fmt}"


def test_the_place_named_for_collecting_exists_in_every_language():
    for loc in sorted((_ROOT / "src/static/locales").glob("*.json")):
        d = json.loads(loc.read_text(encoding="utf-8"))
        arrow = "←" if loc.stem == "ar" else "→"
        place = f" {arrow} ".join(d[k] for k in ("Settings", "Advanced", "Collection"))
        named = [k for k in d if "Settings → Advanced → Collection" in k]
        assert len(named) >= 3 and all(place in d[k] for k in named), (loc.stem, place)
        assert not any("Settings → Collect." in k or "head to Collect" in k for k in d), loc.stem


def test_a_refused_update_is_forgotten_once_that_version_runs(tmp_path, monkeypatch):
    from src.maintenance import self_update

    monkeypatch.setattr("src.paths.data_dir", lambda: tmp_path)
    for status, ref, running, kept in (
        ("dependencies_changed", "v0.8.0", "0.7.0", True), ("dependencies_changed", "v0.8.0", "0.8.0", False),
        ("dependencies_changed", "v0.8.0", "0.10.0", False), ("dependencies_changed", None, "0.8.0", True),
        ("updated", "v0.8.0", "0.8.0", True)):
        (tmp_path / self_update.RESULT_FILE).write_text(json.dumps({"status": status, "ref": ref}), encoding="utf-8")
        monkeypatch.setattr(self_update, "current_version", lambda v=running: v)
        assert (self_update.last_result() is not None) is kept, (status, ref, running)


def test_a_damaged_result_file_is_no_result_or_is_shown_as_it_is(tmp_path, monkeypatch):
    from src.maintenance import self_update

    monkeypatch.setattr("src.paths.data_dir", lambda: tmp_path)
    f = tmp_path / self_update.RESULT_FILE
    for text, kept in (("[" * 200_000, False), ("\xff{", False), ('{"status": "x", "log": "' + "a" * 200_000 + '"}', False),
                       ('{"status": "dependencies_changed", "ref": "v' + "9" * 5000 + '.0.0"}', True)):
        f.write_text(text, encoding="latin-1")
        assert (self_update.last_result() is not None) is kept, text[:60]
    f.write_text('{"status": "\\ud800", "ref": ' + "[" * 900 + "]" * 900 + ', "at": NaN, "from": "abc"}', encoding="utf-8")
    assert self_update.last_result() == {"status": "?", "from": "abc"}
