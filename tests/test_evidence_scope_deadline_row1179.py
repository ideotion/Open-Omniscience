"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1179: a signed evidence bundle or methods appendix made from a search first counts every match
(``search_total``) and then reads every id (``search_ids``). Neither ran under the statement deadline, so a very
broad search on a large library could hold the request (and its database connection) for as long as SQLite took.
Now the count and the read run under the statement deadline and the memory stop; past either, every route refuses
with a 503 that says so, before any key is made.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.database import maintenance
from src.database.session import SessionLocal, init_db
from src.reporting import evidence as ev
from src.reporting import evidence_scope

_ROUTES = ("/api/reports/evidence/plan", "/api/reports/evidence", "/api/reports/methods")
_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def key_path(tmp_path, monkeypatch) -> Path:
    p = tmp_path / "keys" / "evidence_ed25519.pem"
    monkeypatch.setattr(ev, "_default_key_path", lambda: p)
    monkeypatch.setenv("OO_READ_MEMORY_STOP", "0")  # read: a nearly full machine must not turn a route test's 503 into the memory stop
    return p


def test_the_count_and_the_read_run_under_the_statement_deadline(monkeypatch):
    monkeypatch.setenv("OO_STATEMENT_TIMEOUT_S", "60")   # 0 would turn the deadline off
    monkeypatch.setenv("OO_READ_MEMORY_STOP", "0")        # a nearly full machine must not fail this test
    seen: list[tuple[str, float | None]] = []

    def total(db, query, **_k):
        seen.append(("total", maintenance.deadline_left_s(db)))
        return 2

    def ids(db, query, **_k):
        seen.append(("ids", maintenance.deadline_left_s(db)))
        return [7, 3]

    monkeypatch.setattr(evidence_scope, "search_total", total)
    monkeypatch.setattr(evidence_scope, "search_ids", ids)
    init_db()
    with SessionLocal() as db:
        assert evidence_scope.query_scope_ids(db, "anything") == [3, 7]
        assert maintenance.deadline_left_s(db) is None, "the deadline ends with the scope read"
    assert [k for k, _ in seen] == ["total", "ids"]
    assert all(left is not None and left > 0 for _, left in seen), seen


@pytest.mark.parametrize("where", ["total", "ids"])
def test_a_scope_read_past_the_deadline_is_refused_on_every_route_and_writes_nothing(key_path, monkeypatch, where):
    def slow(*_a, **_k):
        raise maintenance.StatementTimeout("statement exceeded the 60s deadline and was aborted")

    if where == "total":
        monkeypatch.setattr(evidence_scope, "search_total", slow)
    else:
        monkeypatch.setattr(evidence_scope, "search_total", lambda *_a, **_k: 3)
        monkeypatch.setattr(evidence_scope, "search_ids", slow)
    with TestClient(app) as client:
        for path in _ROUTES:
            r = client.post(path, json={"query": "anything"})
            assert r.status_code == 503, (path, r.text)
            assert r.json()["detail"] == evidence_scope.SCOPE_COUNT_TIMEOUT, (path, r.text)
        r = client.post("/api/reports/methods", json={"query": "anything", "include_bundle": True})
        assert r.status_code == 503
    assert not key_path.exists(), "a refused export must not create the signing key"


def test_the_memory_stop_keeps_its_own_words(key_path, monkeypatch):
    said = "memory stop: the read was stopped because the machine was nearly out of memory"

    def short(*_a, **_k):
        raise maintenance.MemoryShort(said)

    monkeypatch.setattr(evidence_scope, "search_total", short)
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"query": "anything"})
    assert r.status_code == 503 and r.json()["detail"] == said + ". Nothing was written."
    assert not key_path.exists()


def test_a_memory_stop_mid_read_keeps_its_own_words_too(key_path, monkeypatch):
    """read 2 (sec): the stop raised mid-read chains the driver's interrupt under it; its own words still reach the
    page (http_detail would have reduced them to the class name)."""
    import sqlite3

    said = "memory stop: stopped a read after 2.0 s (300 MB available, floor 400 MB)"

    def short(*_a, **_k):
        try:
            raise sqlite3.OperationalError("interrupted")
        except sqlite3.OperationalError as cause:
            raise maintenance.MemoryShort(said) from cause

    monkeypatch.setattr(evidence_scope, "search_total", short)
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"query": "anything"})
    assert r.status_code == 503 and r.json()["detail"] == said + ". Nothing was written."
    assert not key_path.exists()


def test_a_field_only_scope_past_the_deadline_is_refused(key_path, monkeypatch):
    """read 2 (B): the field-only browse path (no positive text part) runs under the same deadline."""
    seen: list[float | None] = []

    def slow(db, fo, cap, conds):
        seen.append(maintenance.deadline_left_s(db))
        raise maintenance.StatementTimeout("statement exceeded the 60s deadline and was aborted")

    monkeypatch.setenv("OO_STATEMENT_TIMEOUT_S", "60")
    monkeypatch.setenv("OO_READ_MEMORY_STOP", "0")
    monkeypatch.setattr(evidence_scope, "_field_only_scope_ids", slow)
    with TestClient(app) as client:
        for path in _ROUTES:
            r = client.post(path, json={"query": "source:example.org NOT climate"})
            assert r.status_code == 503, (path, r.text)
            assert r.json()["detail"] == evidence_scope.SCOPE_COUNT_TIMEOUT, (path, r.text)
    assert seen and all(left is not None and left > 0 for left in seen), seen
    assert not key_path.exists()


def test_a_filtered_scope_past_the_deadline_is_refused(key_path, monkeypatch):
    """Row 1223 beside row 1179: a search narrowed by filters reads every match first, and that read has the same limit."""
    seen: list[float | None] = []

    def slow(db, *_a, **_k):
        seen.append(maintenance.deadline_left_s(db))
        raise maintenance.StatementTimeout("statement exceeded the 60s deadline and was aborted")

    monkeypatch.setenv("OO_STATEMENT_TIMEOUT_S", "60")
    monkeypatch.setenv("OO_READ_MEMORY_STOP", "0")
    monkeypatch.setattr(evidence_scope, "search_ids", slow)
    monkeypatch.setattr(evidence_scope, "search_total", lambda *_a, **_k: pytest.fail("a filtered scope counts what it kept"))
    with TestClient(app) as client:
        for path in _ROUTES:
            r = client.post(path, json={"query": "anything", "filters": {"language": "fr"}})
            assert r.status_code == 503, (path, r.text)
            assert r.json()["detail"] == evidence_scope.SCOPE_COUNT_TIMEOUT, (path, r.text)
    assert seen and all(left is not None and left > 0 for left in seen), seen
    assert not key_path.exists()


def test_a_recount_past_the_deadline_never_names_a_lower_bound_as_the_count(monkeypatch):
    """read 2 (A, B): articles stored between the count and the read make the read return cap + 1; if the recount
    then runs past the deadline, cap + 1 is only a lower bound, so the answer is the 503, never a 413 stating it."""
    monkeypatch.setenv("OO_READ_MEMORY_STOP", "0")
    calls = {"n": 0}

    def total(db, query, **_k):
        calls["n"] += 1
        if calls["n"] == 1:
            return 3
        raise maintenance.StatementTimeout("statement exceeded the 60s deadline and was aborted")

    monkeypatch.setattr(evidence_scope, "search_total", total)
    monkeypatch.setattr(evidence_scope, "search_ids", lambda *_a, **_k: [1, 2, 3, 4])
    init_db()
    with SessionLocal() as db, pytest.raises(evidence_scope.HTTPException) as caught:
        evidence_scope.query_scope_ids(db, "anything", limit=3)
    assert caught.value.status_code == 503 and caught.value.detail == evidence_scope.SCOPE_COUNT_TIMEOUT


def test_the_page_says_the_refusal_in_the_readers_language():
    js = (_ROOT / "src" / "static" / "app-evidence.js").read_text(encoding="utf-8")
    m = re.search(r'const _EV_COUNT_TIMEOUT = "([^"]+)";', js)
    assert m and m.group(1) == evidence_scope.SCOPE_COUNT_TIMEOUT
    assert "err.status === 503 && (d === _EV_COUNT_TIMEOUT || d === _EV_READ_TIMEOUT)" in js
    for loc in sorted((_ROOT / "src" / "static" / "locales").glob("*.json")):
        text = json.loads(loc.read_text(encoding="utf-8")).get(evidence_scope.SCOPE_COUNT_TIMEOUT)
        assert text and "source:" in text, loc.name
