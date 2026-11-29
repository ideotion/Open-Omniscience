"""Row 489: Python work a merge step does between two statements is reported as its own entry, ``python: <label>``,
instead of being charged to the statement before it, and every total is unchanged.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import sqlite3
import time

from src.backup import merge as m
from src.database import fts
from src.database import fts_norm as fn
from src.database import stmt_phases as sp


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class _Con:
    """Stands in for the merge connection: keeps the trace callback the watch installs, so the test drives it."""

    def __init__(self) -> None:
        self.trace = None

    def set_progress_handler(self, _fn, _n) -> None:
        pass

    def set_trace_callback(self, fn) -> None:
        self.trace = fn


def _ended(seen):
    return lambda _i, _n, label, seconds, begin: None if begin else seen.append((label, seconds))


def test_a_phase_is_its_own_entry_and_the_read_keeps_only_its_own_time(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(m.time, "monotonic", clock)
    monkeypatch.setattr(sp.time, "monotonic", clock)
    con = _Con()
    seen: list[tuple[str, float]] = []
    read = "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='article_fts_ad'"
    ins = "INSERT INTO main.article_fts(rowid, title, content) VALUES (?, ?, ?)"
    with m._step_watch(con, 1, 1, "index", None, None, _ended(seen)):
        con.trace(read)
        clock.t += 0.004  # the read itself
        with sp.phase("search index transform"):
            clock.t += 2.5
        con.trace(ins)
        clock.t += 1.25
    assert seen == [
        ("python: search index transform", 2.5),
        (m._stmt_label(read), 0.004),
        (m._stmt_label(ins), 1.25),
    ]
    assert round(sum(s for _l, s in seen), 3) == 3.754  # what the two entries used to say together


def test_with_no_watch_a_phase_reports_nothing_and_a_nested_watch_restores_the_outer_one(monkeypatch):
    with sp.phase("x"):
        pass  # no listener: nothing to call
    outer: list[tuple[str, float]] = []
    inner: list[tuple[str, float]] = []
    con1, con2 = _Con(), _Con()
    with m._step_watch(con1, 1, 1, "a", None, None, _ended(outer)):
        con1.trace("SELECT 1")
        with m._step_watch(con2, 1, 1, "b", None, None, _ended(inner)):
            con2.trace("SELECT 2")
            with sp.phase("inner"):
                pass
        with sp.phase("outer"):
            pass
    assert [lbl for lbl, _s in inner if lbl.startswith("python:")] == ["python: inner"]
    assert [lbl for lbl, _s in outer if lbl.startswith("python:")] == ["python: outer"]
    assert sp.listen(None) is None  # cleared after the outer watch


def test_the_search_index_transform_is_a_named_phase_on_a_real_connection(monkeypatch):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, content TEXT)")
    con.execute("CREATE VIRTUAL TABLE article_fts USING fts5(title, content)")
    con.execute("CREATE TABLE article_fts_norm (article_id INTEGER PRIMARY KEY, mask INT, title TEXT, content TEXT)")
    con.executemany("INSERT INTO articles VALUES (?, ?, ?)", [(i, f"t{i}", "body " * 50) for i in range(1, 51)])
    real_entry = fn.index_entry

    def slow_entry(*a, **k):
        time.sleep(0.004)
        return real_entry(*a, **k)

    monkeypatch.setattr(fn, "index_entry", slow_entry)
    seen: list[tuple[str, float]] = []
    with m._step_watch(con, 1, 1, "index", None, None, _ended(seen)):
        fts._index_rows(con, con.execute("SELECT id, title, content FROM articles").fetchall(), 1)
    by = dict(seen)
    assert by["python: search index transform"] >= 0.15, seen


def test_a_phase_before_the_first_statement_is_not_taken_off_that_statement(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(m.time, "monotonic", clock)
    monkeypatch.setattr(sp.time, "monotonic", clock)
    con = _Con()
    seen: list[tuple[str, float]] = []
    ins = "INSERT INTO main.article_fts(rowid, title, content) VALUES (?, ?, ?)"
    with m._step_watch(con, 1, 1, "index", None, None, _ended(seen)):
        with sp.phase("search index transform"):
            clock.t += 2.0
        con.trace(ins)
        clock.t += 0.5
    assert seen == [("python: search index transform", 2.0), (m._stmt_label(ins), 0.5)]
