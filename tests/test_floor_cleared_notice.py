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


class _FakeQuery:
    def __init__(self, rows):
        self._rows = rows

    def filter(self, *_a):
        return self

    def __iter__(self):
        return iter(self._rows)


class _FakeSession:
    def __init__(self, rows):
        self._rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def query(self, *_a):
        return _FakeQuery(self._rows)


def _store_rows(monkeypatch, rows):
    import src.database.session as session_mod

    monkeypatch.setattr(session_mod, "SessionLocal", lambda: _FakeSession(rows))


def test_the_list_reads_back_through_the_sources_import(monkeypatch):
    _store_rows(monkeypatch, [])  # no source of the record is still here: the recorded names are used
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


def test_a_restored_old_backup_carries_its_cleared_values_for_the_sources_it_added(tmp_path):
    """Both review reads of #2686: a backup of an old store has its values cleared on the STAGED copy, whose app_state a merge
    never reads. ``_carry_floor_record`` appends the lines of the sources the merge inserted to this store's record (new
    ids, marked from_backup) and shows the notice again; a source already here kept its own values, so its line is not carried."""
    import json
    import sqlite3
    import warnings

    from src.backup.merge import _carry_floor_record, _incoming_feed_keys
    from tests.test_alembic_stamp_align import _BELOW_FLOOR, _align, _healed_engine

    inc_dir, live_dir = tmp_path / "inc", tmp_path / "live"
    inc_dir.mkdir(), live_dir.mkdir()
    inc = _healed_engine(inc_dir, stamp=_BELOW_FLOOR)
    from sqlalchemy import text

    with inc.begin() as c:
        for dom in ("new.example.com", "kept.example.com"):
            c.execute(text("INSERT INTO sources (name, domain, reliability_score, country) VALUES (:n, :d, 5, 'USA')"),
                      {"n": dom, "d": dom})
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert _align(inc)["action"] == "advanced"
    with inc.begin() as c:  # a crafted backup: a planted domain, an unknown field, a duplicate, a foreign key
        rec = json.loads(c.execute(text("SELECT value FROM app_state WHERE key = :k"), {"k": FLOOR_CLEARED_KEY}).scalar())
        nid = next(i["source_id"] for i in rec["items"] if i["domain"] == "new.example.com")
        rec["items"] += [
            {"source_id": nid, "domain": "victim.com", "field": "reliability_score", "old": 1, "extra": "x"},
            {"source_id": nid, "domain": "victim.com", "field": "enabled", "old": 0},
            {"source_id": True, "field": "country", "old": "us"},
        ]
        rec["dismissed"] = True
        c.execute(text("UPDATE app_state SET value = :v WHERE key = :k"), {"v": json.dumps(rec), "k": FLOOR_CLEARED_KEY})
    inc.dispose()
    live = _healed_engine(live_dir, stamp=None)
    with live.begin() as c:
        c.execute(text("INSERT INTO sources (name, domain, reliability_score) VALUES ('Kept', 'kept.example.com', 9)"))
        c.execute(text("INSERT INTO sources (name, domain) VALUES ('New', 'new.example.com')"))
        new_id = c.execute(text("SELECT id FROM sources WHERE domain = 'new.example.com'")).scalar()
        c.execute(text("INSERT INTO merge_batches (id, artifact_kind, origin_fingerprint, status) VALUES (7, 'unknown', 'unsigned', 'done')"))
        c.execute(text("INSERT INTO merged_rows (batch_id, table_name, row_id) VALUES (7, 'sources', :i)"), {"i": new_id})
    live.dispose()
    con = sqlite3.connect(live_dir / "oo.db")
    con.execute("ATTACH DATABASE ? AS inc", (str(inc_dir / "oo.db"),))
    keys = _incoming_feed_keys(con)
    con.create_function("oo_inc_feed_key", 1, keys.get, deterministic=True)
    _carry_floor_record(con, 7)
    con.commit()
    rec = json.loads(con.execute("SELECT value FROM app_state WHERE key = ?", (FLOOR_CLEARED_KEY,)).fetchone()[0])
    con.close()
    assert rec["dismissed"] is False
    assert sorted((i["domain"], i["field"], i["source_id"], i["from_backup"]) for i in rec["items"]) == [
        ("new.example.com", "country", new_id, True),
        ("new.example.com", "reliability_score", new_id, True),
    ]
    assert all(set(i) == {"source_id", "domain", "name", "rss_url", "field", "old", "new", "step", "from_backup"} for i in rec["items"])
    assert all(i["rss_url"] is None for i in rec["items"])  # R734: the carry writes no feed address
    assert [i["old"] for i in rec["items"] if i["field"] == "reliability_score"] == [5]  # the first line per (source, field)


def test_the_list_names_each_source_as_the_store_has_it_now(monkeypatch):
    """A rename since the clear is not undone by a re-import, and a domain written in the record (a crafted backup's) never
    reaches the CSV for a source still here (second security read of #2686)."""
    import asyncio

    _store_rows(monkeypatch, [(1, "old.example.com", "Renamed", "https://old.example.com/rss"), (2, "real.example", "Real", None)])
    kv_store.kv_set_json(FLOOR_CLEARED_KEY, _RECORD)
    resp = system.floor_cleared_csv()

    async def _read():
        return "".join([c if isinstance(c, str) else c.decode() async for c in resp.body_iterator])

    rows = list(csv.DictReader(io.StringIO(asyncio.run(_read()))))
    assert [(r["domain"], r["name"], r["rss_url"]) for r in rows] == [
        ("old.example.com", "Renamed", "https://old.example.com/rss"),
        ("old.example.com", "Renamed", "https://old.example.com/rss"),
        ("real.example", "Real", ""),
    ]
