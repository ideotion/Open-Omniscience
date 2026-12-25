"""Row 490: the super-group sparklines' rate and daily series come from one read over the union of the groups' ids,
and each group's figures are the ones :func:`group_rate` and :func:`daily_series` give for it alone.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import random
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import event, insert
from sqlalchemy.orm import sessionmaker

from src.analytics import rollup_serve
from src.analytics import supergroup_stats as ss
from src.database.models import Article, Base, Keyword, KeywordMention, ScreeningPending, Source
from tests._app_engine import app_sqlite_engine
from tests.js_source_helper import python_function_source

_N_ART = 1200
_N_KW = 50


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(rollup_serve, "windowed_counts", lambda *_a, **_k: None)  # the live path, as without duckdb
    monkeypatch.setattr(rollup_serve, "windowed_total", lambda *_a, **_k: None)
    eng = app_sqlite_engine(":memory:")
    Base.metadata.create_all(eng)
    rng = random.Random(490)
    now = datetime.now(UTC).replace(microsecond=0)
    today = date.today()
    with eng.begin() as c:
        c.execute(insert(Source.__table__), [{"name": "d.example", "domain": "d.example"}])
        c.execute(insert(Article.__table__), [
            {"id": i, "source_id": 1, "url": f"https://d.example/{i}", "canonical_url": f"https://d.example/{i}",
             "title": f"t{i}", "content": "c", "hash": f"h{i}", "created_at": now, "published_at": now,
             "quarantined": rng.random() < 0.05}
            for i in range(1, _N_ART + 1)
        ])
        c.execute(insert(Keyword.__table__),
                  [{"id": k, "term": f"kw{k}", "normalized_term": f"kw{k}", "language": "en"} for k in range(1, _N_KW + 1)])
        ms, mid = [], 0
        for a in range(1, _N_ART + 1):
            # from 60 days back to 3 days ahead (a future-dated mention is in the series but not the recent window)
            obs = today + timedelta(days=rng.randint(-60, 3))
            for k in {rng.randint(1, _N_KW) for _ in range(4)}:
                mid += 1
                ms.append({"id": mid, "keyword_id": k, "article_id": a, "count": rng.randint(0, 3), "observed_on": obs})
        ms.append({"id": mid + 1, "keyword_id": 1, "article_id": 1, "count": 9, "observed_on": None})
        c.execute(insert(KeywordMention.__table__), [m for m in ms if (m["keyword_id"], m["article_id"]) != (1, 1)]
                  + [ms[-1]])
        c.execute(insert(ScreeningPending.__table__), [{"article_id": a} for a in range(5, 400, 9)])
    s = sessionmaker(bind=eng)()
    yield s
    s.close()


def _sets():
    rng = random.Random(9)
    sets = [set(rng.sample(range(1, _N_KW + 1), n)) for n in (1, 3, 6, 10, 2, 15, 4, 8, 5, 12)]
    sets.insert(3, set())
    sets.append({_N_KW + 99})
    sets.append(set(range(1, ss._IN_CHUNK + 30)))  # past one bound list: chunked, as the per-group reads chunk
    return sets


def _one_by_one(db, sets, w, b):
    return [(ss.group_rate(db, ids, window_days=w, baseline_days=b), ss.daily_series(db, ids, days=w)) for ids in sets]


@pytest.mark.parametrize("w,b", [(7, 30), (1, 1), (14, 90), (30, 7)])
def test_each_groups_figures_are_its_own(db, w, b):
    sets = _sets()
    got = ss.rates_and_series(db, sets, window_days=w, baseline_days=b)
    assert got == _one_by_one(db, sets, w, b)
    assert any(r["recent"] for r, _s in got) and any(r["prior"] for r, _s in got) and any(s for _r, s in got)


def test_twelve_groups_cost_one_read(db):
    sets = [set(range(1 + g, 5 + g)) for g in range(12)]
    seen: list[str] = []

    def count(_conn, _cur, statement, *_a):
        seen.append(statement)

    eng = db.get_bind()
    event.listen(eng, "before_cursor_execute", count)
    try:
        ss.rates_and_series(db, sets, window_days=7, baseline_days=30)
    finally:
        event.remove(eng, "before_cursor_execute", count)
    assert len(seen) == 1, seen


def test_when_the_rollup_answers_each_group_is_read_as_before(db, monkeypatch):
    served = {k: 2 * k for k in range(1, _N_KW + 1)}
    monkeypatch.setattr(rollup_serve, "windowed_counts", lambda *_a, **_k: served)
    monkeypatch.setattr(rollup_serve, "windowed_total", lambda *_a, **_k: sum(served.values()))
    sets = _sets()
    assert ss.rates_and_series(db, sets, window_days=7, baseline_days=30) == _one_by_one(db, sets, 7, 30)


def test_the_endpoint_reads_the_figures_through_the_one_read():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src" / "api" / "insights.py").read_text(encoding="utf-8")
    body = python_function_source(src, "list_supergroups")
    assert "rates_and_series(" in body and "group_rate(" not in body and "daily_series(" not in body
