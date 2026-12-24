"""Row 557: a corpus file a search could not read makes its total a lower bound, said as one.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``fan_out`` counts a segment whose call raised as not searched, and ``payload["segments"]`` carried that coverage, but
``total_exact`` was ``not capped`` alone: a search that missed a whole file of matches said its total as exact. Now the
total is exact only when it is not capped AND every corpus file was searched; ``segments_unread`` counts the files that
could not be read, and the search line, the analysis list and the synthesis pool say "At least N" with
"N of M corpus files could not be searched." beside it (M counts the main file too).
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import src.api.main as main_mod
from src.api.main import app, get_db, limiter
from src.database.models import Base
from tests._app_engine import app_sqlite_engine
from tests.js_source_helper import function_source, read_static
from tests.node_program import node_file

KEY = "{n} of {m} corpus files could not be searched."


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from src.config import kv_store
    from src.database.country_form import stamp_new_store
    from src.database.fts import ensure_fts

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 's.db'}")
    kv_store.kv_invalidate()
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    stamp_new_store(engine, had_tables=False)
    ensure_fts(engine)
    TS = sessionmaker(bind=engine, future=True)

    def _db():
        db = TS()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    limiter.reset()
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    limiter.reset()
    kv_store.kv_invalidate()
    engine.dispose()


def _answer(monkeypatch, client, coverage: dict, capped: dict | None = None) -> dict:
    """The endpoint's payload when the search filled ``coverage`` (and ``capped``) as given and matched 7 articles."""

    def fake(db, **kw):
        kw["coverage"].update(coverage)
        if capped:
            kw["capped"].update(capped)
        return [], 7

    monkeypatch.setattr(main_mod, "_query_articles", fake)
    r = client.get("/api/articles", params={"query": "harbour"})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_segment_that_could_not_be_read_makes_the_total_a_lower_bound(client, monkeypatch):
    # Before: total_exact was True (not capped), though one of three segment files was never searched.
    d = _answer(monkeypatch, client, {"searched": 2, "total": 3, "capped": False, "cap": 20000, "not_covered": 0})
    assert d["total_exact"] is False and d["segments_unread"] == 1
    assert "candidate_cap" not in d, "not capped: the lower bound is the unread file's, never the cap's"


def test_every_segment_read_keeps_the_total_exact(client, monkeypatch):
    d = _answer(monkeypatch, client, {"searched": 3, "total": 3, "capped": False, "cap": 20000, "not_covered": 0})
    assert d["total_exact"] is True and d["segments_unread"] == 0


def test_a_kind_of_search_that_does_not_reach_segments_is_inexact_but_not_unread(client, monkeypatch):
    d = _answer(monkeypatch, client, {"searched": 0, "total": 2, "capped": False, "cap": 20000, "not_covered": 2})
    assert d["total_exact"] is False and d["segments_unread"] == 0


def test_without_segment_files_nothing_changes(client, monkeypatch):
    d = _answer(monkeypatch, client, {})
    assert d["total_exact"] is True and "segments_unread" not in d and "segments" not in d


def test_a_failing_segment_is_logged_at_warning(caplog):
    from src.database import segment_search

    class _Set:
        segments = [type("S", (), {"seg_no": 1})()]

        def borrow(self, seg_no):
            import contextlib

            @contextlib.contextmanager
            def cm():
                yield type("C", (), {"rollback": lambda self: None})()

            return cm()

    def boom(seg_no, con):
        raise RuntimeError("disk I/O error")

    with caplog.at_level(logging.DEBUG, logger=segment_search._LOG.name):
        out, missed = segment_search.fan_out(_Set(), boom)
    assert out == {} and missed == [1]
    recs = [r for r in caplog.records if "could not be searched" in r.getMessage()]
    assert recs and all(r.levelno == logging.WARNING for r in recs)


def test_source_id_zero_is_kept_among_the_leaving_sources():
    import inspect

    from src.database import segment_search

    src = inspect.getsource(segment_search.search_everywhere)
    assert "if i is not None})" in src and "if i})" not in src


def _unread_text(d: dict) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    js = read_static("app-analysis.js")
    prog = (
        "const fmtNum = (x) => String(x);\n"
        + function_source(js, "_segUnreadText")
        + "\nconst tf = (s, v) => s.replace(/\\{(\\w+)\\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m));\n"
        + f"process.stdout.write(JSON.stringify(_segUnreadText({json.dumps(d)}, tf)));\n"
    )
    return json.loads(subprocess.run([node, node_file(prog)], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


def test_the_unread_line_counts_the_main_file_too():
    assert _unread_text({"segments_unread": 1, "segments": {"total": 3}}) == "1 of 4 corpus files could not be searched."
    assert _unread_text({"segments_unread": 0, "segments": {"total": 3}}) == ""
    assert _unread_text({"total": 5}) == ""


def test_the_search_line_says_the_unread_files_and_asks_no_count_it_cannot_make():
    js = read_static("app-analysis.js")
    body = function_source(js, "doSearch")
    assert "const _unread = _segUnreadText(data, stf);" in body
    assert 'id="search-unread"' in body
    # The exact count over segment files answers "segments" and can never fix an unread file: it is asked only at the cap.
    assert "if (_capped && !_unread) _fillExactTotal(" in body
    # A field-only browse that does not reach the segment files is a lower bound too, with its own reason on the line, and
    # the total's hover is left off when there is no cap to name (never an empty title).
    assert 'id="search-not-covered"' in body and "Number(data.segments.not_covered) > 0" in body
    assert '_capHover ? ` title="${esc(_capHover)}"` : ""' in body


def test_the_analysis_list_says_the_unread_files_beside_its_total():
    js = read_static("app-analysis.js")
    line = js[js.index('id="an-art-total"'):][:700]
    assert 'id="an-art-unread"' in line and "_segUnreadText(d, TFW)" in line


def test_the_synthesis_pool_says_the_unread_files_beside_matched():
    js = read_static("app-analysis.js")
    assert "unread: _segUnreadText(data, _tfn)" in js
    matched = js[js.index('t("Matched")'):][:500]
    assert 'id="synth-unread"' in matched and "c.unread" in matched


def test_the_line_is_translated_in_every_locale():
    from pathlib import Path

    for p in sorted((Path(__file__).resolve().parent.parent / "src/static/locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        assert "{n}" in d[KEY] and "{m}" in d[KEY], p.name
