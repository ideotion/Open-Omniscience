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
    assert r.status_code == 503 and r.json()["detail"] == said
    assert not key_path.exists()


def test_the_page_says_the_refusal_in_the_readers_language():
    js = (_ROOT / "src" / "static" / "app-evidence.js").read_text(encoding="utf-8")
    m = re.search(r'const _EV_COUNT_TIMEOUT = "([^"]+)";', js)
    assert m and m.group(1) == evidence_scope.SCOPE_COUNT_TIMEOUT
    assert "err.status === 503 && d === _EV_COUNT_TIMEOUT" in js
    for loc in sorted((_ROOT / "src" / "static" / "locales").glob("*.json")):
        text = json.loads(loc.read_text(encoding="utf-8")).get(evidence_scope.SCOPE_COUNT_TIMEOUT)
        assert text and "source:" in text, loc.name
