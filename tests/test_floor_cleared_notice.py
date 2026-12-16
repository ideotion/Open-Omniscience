"""Row 1029 (coordinator ruling 2026-12-16): the kept record of the source values the old-store repair cleared.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The repair (src.database.migrate._floor_data_steps) writes each value it clears to ``maintenance.floor_cleared`` first. These
pin what the operator gets from it: counts for the one-time notice, the list as a sources CSV the catalog import reads back,
a dismissal that keeps the record, and the UI wiring (12 languages are pinned by the i18n gate).
"""

from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest

from src.api import system
from src.catalog.csv_io import parse_sources_csv
from src.config import kv_store
from src.database.migrate import FLOOR_CLEARED_KEY

_STATIC = Path(__file__).resolve().parents[1] / "src" / "static"

_RECORD = {
    "at": "2026-12-16T01:00:00+00:00",
    "from_stamp": "6ae5766d3136",
    "dismissed": False,
    "items": [
        {"source_id": 1, "domain": "old.example.com", "name": "Old S", "rss_url": "https://old.example.com/feed",
         "field": "country", "old": "USA", "new": None, "step": "a3b4c5d6e7f8"},
        {"source_id": 1, "domain": "old.example.com", "name": "Old S", "rss_url": "https://old.example.com/feed",
         "field": "reliability_score", "old": 5, "new": None, "step": "f4b5c6d7e8a9"},
        {"source_id": 2, "domain": "evil.example", "name": "=HYPERLINK(\"x\")", "rss_url": None,
         "field": "reliability_score", "old": 5, "new": None, "step": "f4b5c6d7e8a9"},
    ],
}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    kv_store.kv_invalidate()
    yield
    kv_store.kv_invalidate()


def test_a_store_that_never_needed_it_says_so():
    assert system.floor_cleared() == {"present": False}
    assert system.floor_cleared_dismiss() == {"present": False}
    with pytest.raises(system.HTTPException) as e:
        system.floor_cleared_csv()
    assert e.value.status_code == 404


def test_counts_only_then_dismissed_once_and_the_record_kept():
    kv_store.kv_set_json(FLOOR_CLEARED_KEY, _RECORD)
    got = system.floor_cleared()
    assert got == {"present": True, "at": _RECORD["at"], "dismissed": False, "reliability": 2, "country": 1}
    assert "items" not in got  # counts only: the list is the CSV
    assert system.floor_cleared_dismiss() == {"present": True, "dismissed": True}
    kv_store.kv_invalidate()
    assert system.floor_cleared()["dismissed"] is True
    assert kv_store.kv_get_json(FLOOR_CLEARED_KEY)["items"] == _RECORD["items"]  # dismissing deletes nothing


def test_the_list_reads_back_through_the_sources_import():
    kv_store.kv_set_json(FLOOR_CLEARED_KEY, _RECORD)
    import asyncio

    resp = system.floor_cleared_csv()

    async def _read():
        return "".join([c if isinstance(c, str) else c.decode() async for c in resp.body_iterator])

    text = asyncio.run(_read())
    rows = list(csv.DictReader(io.StringIO(text)))
    assert [(r["domain"], r["cleared_field"], r["country"], r["reliability_score"]) for r in rows] == [
        ("old.example.com", "country", "USA", ""),
        ("old.example.com", "reliability_score", "", "5"),
        ("evil.example", "reliability_score", "", "5"),
    ]
    assert rows[2]["name"].startswith("'=")  # a formula is neutralised (S-004)
    parsed, errors = parse_sources_csv(text)
    assert not errors
    assert parsed[0]["country"] == "us" and "reliability_score" not in parsed[0]
    assert parsed[1]["reliability_score"] == 5 and "country" not in parsed[1]


def test_the_notice_and_the_settings_line_are_wired():
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    js = (_STATIC / "app-sources.js").read_text(encoding="utf-8")
    boot = (_STATIC / "app-boot.js").read_text(encoding="utf-8")
    on = (_STATIC / "oo-on.js").read_text(encoding="utf-8")
    assert '<dialog id="floor-cleared"' in html and 'id="floor-cleared-line" hidden' in html
    assert html.count("ooOpenUrl('/api/system/floor-cleared.csv')") == 2  # the notice and the Settings line
    assert 'data-on-click="floorClearedDismiss()"' in html and on.count('"floorClearedDismiss"') == 2
    assert 'api("/api/system/floor-cleared")' in js and 'api("/api/system/floor-cleared/dismiss", {method: "POST"})' in js
    assert "if (d.dismissed" in js  # once dismissed, never shown again
    assert "floorClearedCheck" in boot
