"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1312: "Start automatically on launch" was saved and did nothing (the app always starts in airplane mode with
collection off), so the box is gone; the saved field still loads and is still accepted, and starts nothing. "Interval
(minutes)" is shown only while continuous collection is off, the one state in which it is used.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import app
from src.scheduler import settings as st

_ROOT = Path(__file__).resolve().parent.parent
_STATIC = _ROOT / "src" / "static"


def test_the_box_and_its_words_are_gone():
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    assert "sch-autostart" not in html + (_STATIC / "app-sources.js").read_text(encoding="utf-8")
    for f in sorted((_STATIC / "locales").glob("*.json")):
        assert "Start automatically on launch" not in json.loads(f.read_text(encoding="utf-8")), f.name


def test_the_interval_is_shown_only_when_it_is_used():
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    js = (_STATIC / "app-sources.js").read_text(encoding="utf-8")
    css = (_STATIC / "app.css").read_text(encoding="utf-8")
    assert '<div class="row" id="sch-interval-row" hidden>' in html
    assert '$("sch-interval-row").hidden = c.continuous !== false;' in js
    assert '$("sch-interval-row").hidden ? undefined : Number(' in js, "a hidden field is never saved"
    # an author `display` beats the browser's [hidden], so the row needs a rule of its own
    assert re.search(r"#sch-interval-row\[hidden\]\s*\{\s*display:\s*none;", css)


def test_an_old_file_with_the_field_loads_and_the_api_still_accepts_it(tmp_path, monkeypatch):
    path = tmp_path / "scheduler_settings.json"
    path.write_text('{"autostart": true, "interval_minutes": 30}', encoding="utf-8")
    monkeypatch.setattr(st, "_settings_path", lambda: path)
    with TestClient(app) as client:
        old = client.get("/api/scheduler/config").json()
        assert old["autostart"] is True and old["interval_minutes"] == 30, "an old settings file loads"
        got = client.put("/api/scheduler/config", json={"autostart": True, "interval_minutes": 45, "continuous": False})
        assert got.status_code == 200, got.text
        assert got.json()["autostart"] is True and got.json()["interval_minutes"] == 45
        assert client.get("/api/scheduler/config").json()["autostart"] is True
        assert client.get("/api/scheduler/status").json()["running"] is False, "saved, and nothing started"
        assert json.loads(path.read_text(encoding="utf-8"))["autostart"] is True


def test_no_code_starts_anything_from_the_field():
    """The one place the retired preference may be read is the settings module that keeps it."""
    for p in sorted((_ROOT / "src").rglob("*.py")):
        text = p.read_text(encoding="utf-8")
        if p.name == "settings.py" and p.parent.name == "scheduler":
            continue
        assert not re.search(r"\.autostart\b|[\"']autostart[\"']", text), p
    assert st.SchedulerSettings().autostart is False
