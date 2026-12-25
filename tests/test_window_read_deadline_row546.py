"""Row 546 (R879): while the re-index window is open, a keyword view reads for at most 5 s.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

* With the marker set, a keyword read that does not finish in its window deadline answers a 503 whose detail says
  ``not_read`` with the note: never partial figures, zeros or an earlier answer. A partial payload and a busy refusal
  answer the same way (a 429 is retried by the page on its own).
* The stopped read's transaction is ended before the answer goes: no snapshot is left pinning the write-ahead log.
* ``read_now=1`` (the page's one button) reads under the ordinary deadline, and identical clicks share one read.
* With the marker cleared nothing changes: no clamp, and ``read_now`` makes no difference to the answer.
"""

from __future__ import annotations

import threading
import time

import pytest
from sqlalchemy import text

import src.api.insights as insights_mod
from src.analytics import queries as q
from src.analytics import window_note
from src.api import heavy
from src.api.heavy import HeavyBusy
from src.api.main import app
from src.database.session import get_db
from tests import test_window_note_row534 as _row534
from tests.test_window_note_row534 import ROUTES, _drain, _set_marker

env = _row534.env  # the fixture, shared with row 534's tests

STATS = "/api/insights/keyword-stats?term=budget"
#: A read that runs far past any deadline this file sets (a counting CTE: many VM opcodes, no table).
SLOW_SQL = (
    "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 50000000) SELECT count(i) FROM n"
)


_TREND = {"window_days": 7, "baseline_days": 30, "recent": 0, "prior": 0, "recent_per_day": 0.0,
          "prior_per_day": 0.0, "expected": 0.0, "growth": 0.0, "growth_is_ratio": False}


def _payload(term: str, mentions: int) -> dict:
    return {"term": term, "mentions": mentions, "articles": 1, "trend": _TREND, "cooccurrences": [], "method": "m",
            "caveat": "c"}


def _slow_stats(seen: list):
    def fake(db, term, **_k):
        seen.append(window_note.read_mode())
        db.execute(text("SELECT count(id) FROM articles")).scalar()  # opens the read transaction first
        db.execute(text(SLOW_SQL)).scalar()
        return _payload(term, 1)

    return fake


def _as_of_set_aside(payload, path: str = "", seen: list | None = None):
    """``payload`` with every ``as_of`` value replaced by a mark, and the paths where one stood (row 810).

    An ``as_of`` is the instant the figures were read (``now_iso``, to the second, e.g. /top's ``counts``), so two reads
    a moment apart can straddle a second and differ there and nowhere else. The key itself stays: an answer that
    gained or lost an ``as_of`` is still a difference."""
    seen = [] if seen is None else seen
    if isinstance(payload, dict):
        out = {}
        for k, v in payload.items():
            if k == "as_of" and isinstance(v, str):
                seen.append(f"{path}.as_of")
                out[k] = "<as_of>"
            else:
                out[k] = _as_of_set_aside(v, f"{path}.{k}", seen)[0]
        return out, seen
    if isinstance(payload, list):
        return [_as_of_set_aside(v, f"{path}[{i}]", seen)[0] for i, v in enumerate(payload)], seen
    return payload, seen


@pytest.mark.parametrize("route", ROUTES)
def test_marker_cleared_read_now_changes_nothing(env, route):
    c, TS = env
    _set_marker(TS, False)
    plain = c.get(route)
    sep = "&" if "?" in route else "?"
    clicked = c.get(route + sep + "read_now=1")
    assert plain.status_code == clicked.status_code == 200
    # Row 810: the two reads can fall on different seconds; everything but the reading instant must be the same.
    assert _as_of_set_aside(plain.json()) == _as_of_set_aside(clicked.json())
    assert not plain.json().get("rebuilding")


def test_the_comparison_sets_aside_only_the_reading_instant():
    """The helper above is what keeps that test meaningful: a figure that differs still differs."""
    a = {"terms": [{"t": "x", "n": 3}], "counts": {"value": 23, "as_of": "2026-12-08T12:00:01+00:00"}}
    b = {"terms": [{"t": "x", "n": 3}], "counts": {"value": 23, "as_of": "2026-12-08T12:00:02+00:00"}}
    assert _as_of_set_aside(a) == _as_of_set_aside(b)
    assert _as_of_set_aside(a) != _as_of_set_aside({**b, "counts": {"value": 24, "as_of": b["counts"]["as_of"]}})
    assert _as_of_set_aside(a) != _as_of_set_aside({**b, "counts": {"value": 23}}), "an as_of gained or lost still counts"
    assert _as_of_set_aside(a)[1] == [".counts.as_of"]


def test_marker_cleared_the_read_is_not_a_window_read(env, monkeypatch):
    c, TS = env
    _set_marker(TS, False)
    seen: list = []
    monkeypatch.setattr(q, "keyword_stats", lambda db, term, **k: seen.append(window_note.read_mode()) or _payload(term, 1))
    assert c.get(STATS).status_code == 200
    assert seen == [None]
    assert window_note.deadline_seconds(None) is None, "outside the window the caller's deadline stands"


def test_a_read_past_the_window_deadline_is_not_read_and_releases_its_snapshot(env, monkeypatch):
    c, TS = env
    _set_marker(TS, True)
    _drain(monkeypatch, running=True, done=7, total=70)
    monkeypatch.setattr(window_note, "WINDOW_READ_DEADLINE_S", 0.05)
    seen: list = []
    monkeypatch.setattr(q, "keyword_stats", _slow_stats(seen))
    # The session is NOT closed by the dependency here, so only the endpoint itself can end the read transaction.
    kept = []

    def _db():
        db = TS()
        kept.append(db)
        yield db

    app.dependency_overrides[get_db] = _db
    t0 = time.monotonic()
    r = c.get(STATS)
    assert time.monotonic() - t0 < 5
    assert r.status_code == 503, r.text
    d = r.json()["detail"]
    assert d == {"error": "These figures were not read yet.", "not_read": True, "rebuilding": {"done": 7, "total": 70}}
    assert seen == ["window"]
    assert kept and not kept[0].in_transaction(), "the stopped read still holds its transaction (and its snapshot)"
    # No reader pins the log: a full checkpoint from another connection moves every frame.
    with TS() as w:
        w.execute(text("CREATE TABLE IF NOT EXISTS t546 (x)"))
        w.execute(text("INSERT INTO t546 VALUES (1)"))
        w.commit()
    with TS() as s:
        busy, _log, _done = s.execute(text("PRAGMA wal_checkpoint(TRUNCATE)")).one()
    assert busy == 0
    for db in kept:
        db.close()


def test_the_button_reads_past_the_window_deadline(env, monkeypatch):
    c, TS = env
    _set_marker(TS, True)
    _drain(monkeypatch, running=False)
    monkeypatch.setattr(window_note, "WINDOW_READ_DEADLINE_S", 0.0001)
    seen: list = []

    def fake(db, term, **_k):
        seen.append((window_note.read_mode(), window_note.deadline_seconds(None)))
        db.execute(text(SLOW_SQL.replace("50000000", "300000"))).scalar()
        return _payload(term, 3)

    monkeypatch.setattr(q, "keyword_stats", fake)
    r = c.get(STATS + "&read_now=1")
    assert r.status_code == 200, r.text
    assert r.json()["mentions"] == 3 and "done" not in r.json()["rebuilding"]  # row 567: {"waiting": ...} when nothing rebuilds
    assert seen[0][0] == "now" and seen[0][1] is None, "the clicked read runs under the ordinary deadline"


def test_concurrent_clicks_give_one_read(env, monkeypatch):
    c, TS = env
    _set_marker(TS, True)
    _drain(monkeypatch, running=False)
    calls: list = []
    joined = threading.Semaphore(0)

    def fake(db, term, **_k):
        calls.append(1)
        until = time.monotonic() + 20
        for _ in range(2):  # answer only once both other clicks wait on this read: a later one rightly reads again
            joined.acquire(timeout=max(0.0, until - time.monotonic()))
        return _payload(term, 2)

    def follower_wait() -> float:  # asked by a click that found a read of the same thing running
        joined.release()
        return 30.0  # longer than the read above can take, so the first to wait does not give up on the last to arrive

    monkeypatch.setattr(heavy, "_follower_wait_s", follower_wait)
    monkeypatch.setattr(q, "keyword_stats", fake)
    out: list = []
    ts = [threading.Thread(target=lambda: out.append(c.get(STATS + "&read_now=1"))) for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(40)
    assert [r.status_code for r in out] == [200, 200, 200]
    assert len(calls) == 1


def test_a_partial_answer_inside_the_window_is_not_read(env, monkeypatch):
    c, TS = env
    _set_marker(TS, True)
    _drain(monkeypatch, running=False)
    monkeypatch.setattr(insights_mod.rm, "trending_windows",
                        lambda *a, **k: {"windows": [{"label": "24h", "terms": [{"term": "x"}]}], "partial": True})
    monkeypatch.setattr(insights_mod, "_degraded_get",
                        lambda *a, **k: pytest.fail("inside the window no earlier outcome is replayed"))
    r = c.get("/api/insights/trending-windows")
    assert r.status_code == 503 and r.json()["detail"]["not_read"] is True
    assert "windows" not in r.json()["detail"]


def test_a_busy_refusal_inside_the_window_is_not_read_never_a_429(env, monkeypatch):
    c, TS = env
    _set_marker(TS, True)
    _drain(monkeypatch, running=False)

    def busy(key, compute):
        raise HeavyBusy("server busy")

    monkeypatch.setattr(insights_mod, "run_heavy", busy)
    r = c.get(STATS)
    assert r.status_code == 503 and r.json()["detail"]["not_read"] is True
    assert "Retry-After" not in r.headers


def test_the_trending_budget_is_bounded_by_the_window_read():
    assert insights_mod._trending_live_budget_s() == 20.0
    with window_note.window_read(False):
        assert insights_mod._trending_live_budget_s() == window_note.WINDOW_READ_DEADLINE_S
        assert window_note.deadline_seconds(None) == window_note.WINDOW_READ_DEADLINE_S
        assert window_note.deadline_seconds(0) == window_note.WINDOW_READ_DEADLINE_S
    with window_note.window_read(True):
        assert insights_mod._trending_live_budget_s() == 20.0
        assert window_note.deadline_seconds(None) is None
    assert window_note.read_mode() is None


def test_every_keyword_view_offers_the_button_parameter():
    from fastapi.routing import APIRoute

    names = {r.path for r in insights_mod.router.routes if isinstance(r, APIRoute)
             and any(p.name == "read_now" for p in r.dependant.query_params)}
    for route in ROUTES:
        assert route.split("?")[0] in names, route
