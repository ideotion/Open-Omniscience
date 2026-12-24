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
