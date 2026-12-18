"""Row 1082 (R1040): while the library is stored in several parts, a page whose figures read the main part alone says so,
with the number of articles left out (or no number when a part could not be counted, never a smaller one)."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from src.analytics import split_gate


def _set(counts: dict[int, int | None]):
    cons = {}
    for n, c in counts.items():
        if c is None:
            cons[n] = None
            continue
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY)")
        con.executemany("INSERT INTO articles VALUES (?)", [(i,) for i in range(c)])
        cons[n] = con

    @contextmanager
    def borrow(n):
        yield cons[n]

    return SimpleNamespace(segments=[SimpleNamespace(seg_no=n) for n in counts], borrow=borrow)


def _split(monkeypatch, counts):
    from src.database import segment_search

    split_gate._COUNT_CACHE.clear()
    monkeypatch.setattr(split_gate, "library_is_split", lambda: True)
    monkeypatch.setattr(segment_search, "active", lambda: _set(counts))


def test_one_file_library_says_nothing(monkeypatch):
    split_gate._COUNT_CACHE.clear()
    monkeypatch.setattr(split_gate, "library_is_split", lambda: False)
    assert split_gate.articles_in_parts() == (False, 0)


def test_split_library_counts_every_part(monkeypatch):
    _split(monkeypatch, {1: 3, 2: 4})
    assert split_gate.articles_in_parts() == (True, 7)


def test_a_part_not_open_gives_no_number_never_a_smaller_one(monkeypatch):
    _split(monkeypatch, {1: 3, 2: None})
    assert split_gate.articles_in_parts() == (True, None)


def test_the_route(monkeypatch):
    from src.api import database as api

    _split(monkeypatch, {1: 2})
    assert api.parts_note() == {"split": True, "articles_in_parts": 2}


def test_the_pages_show_the_note_and_explore_does_not():
    js = (Path(__file__).resolve().parents[1] / "src/static/app-shell.js").read_text(encoding="utf-8")
    assert "/api/database/parts-note" in js and "_partsNote(name);" in js
    tabs = js.split("_PARTS_NOTE_TABS = new Set([", 1)[1].split("])", 1)[0]
    for name in ("home", "insights", "observatory", "agenda"):
        assert f'"{name}"' in tabs
    assert '"explore"' not in tabs and '"library"' not in tabs
    assert split_gate.PARTS_NOTE in js and split_gate.PARTS_NOTE_UNCOUNTED in js
