"""Row 474: the super-group sparklines' undated marks come from one windowed read over the union of the groups' ids,
and each block is the block :func:`undated_block` gives for that group alone.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import random
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import event, insert
from sqlalchemy.orm import sessionmaker

from src.analytics import supergroup_stats as ss
from src.analytics import undated as u
from src.database.maintenance import StatementTimeout
from src.database.models import Article, Base, Keyword, KeywordMention, ScreeningPending, Source
from tests._app_engine import app_sqlite_engine
from tests.js_source_helper import python_function_source

_N_ART = 1500
_N_KW = 60


@pytest.fixture
def db():
    eng = app_sqlite_engine(":memory:")
    Base.metadata.create_all(eng)
    rng = random.Random(474)
    now = datetime.now(UTC).replace(microsecond=0)
    today = date.today()
    with eng.begin() as c:
        c.execute(insert(Source.__table__), [{"name": "d.example", "domain": "d.example"}])
        arts = []
        for i in range(1, _N_ART + 1):
            created = now - timedelta(days=rng.randint(0, 20))
            undated = rng.random() < 0.4
            arts.append({
                "id": i, "source_id": 1, "url": f"https://d.example/{i}", "canonical_url": f"https://d.example/{i}",
                "title": f"t{i}", "content": "c", "hash": f"h{i}", "created_at": created,
                "published_at": None if undated else created,
                "feed_entry_published_at": created if undated and rng.random() < 0.5 else None,
                "quarantined": rng.random() < 0.05,
            })
        c.execute(insert(Article.__table__), arts)
        c.execute(insert(Keyword.__table__),
                  [{"id": k, "term": f"kw{k}", "normalized_term": f"kw{k}", "language": "en"} for k in range(1, _N_KW + 1)])
        ms, mid = [], 0
        for a in range(1, _N_ART + 1):
            obs = today - timedelta(days=rng.randint(0, 20))
            for k in {rng.randint(1, _N_KW) for _ in range(4)}:
                mid += 1
                ms.append({"id": mid, "keyword_id": k, "article_id": a, "count": 1, "observed_on": obs})
        # A mention with no day, articles still queued for screening (R830), and mentions whose article is gone.
        ms.append({"id": mid + 1, "keyword_id": 1, "article_id": 2, "count": 1, "observed_on": None})
        c.execute(insert(KeywordMention.__table__), ms)
        c.execute(insert(ScreeningPending.__table__), [{"article_id": a} for a in range(3, 300, 7)])
    with eng.connect() as c:
        c.exec_driver_sql("PRAGMA foreign_keys=OFF")
        c.commit()
        c.execute(insert(KeywordMention.__table__), [
            {"id": mid + 2 + j, "keyword_id": 1 + j % 5, "article_id": _N_ART + 1 + j, "count": 1, "observed_on": today}
            for j in range(5)
        ])
        c.commit()
        c.exec_driver_sql("PRAGMA foreign_keys=ON")
        c.commit()
    s = sessionmaker(bind=eng)()
    yield s
    s.close()


def _sets():
    rng = random.Random(7)
    sets = [set(rng.sample(range(1, _N_KW + 1), n)) for n in (1, 3, 5, 8, 12, 2, 20, 4)]
    sets.insert(2, set())  # an empty group: 0, as before
    sets.insert(5, set(range(1, ss._IN_CHUNK + 2)))  # past one bound list: "not counted", as before
    sets.append({_N_KW + 50})  # a keyword nothing mentions
    return sets


def _one_by_one(db, sets, days):
    return [ss.undated_block(db, ids, days=days) for ids in sets]


@pytest.mark.parametrize("days", [1, 7, 30])
def test_each_block_is_the_block_its_group_gets_alone(db, days):
    sets = _sets()
    got = ss.undated_blocks(db, sets, days=days)
    assert got == _one_by_one(db, sets, days)
    assert any(b["n"] for b in got) and any(b["feed_dated"] for b in got)


def test_a_group_past_the_feed_cap_says_over_cap_as_before(db, monkeypatch):
    monkeypatch.setattr(u, "FEED_COUNT_CAP", 40)
    sets = _sets()
    got = ss.undated_blocks(db, sets, days=7)
    assert got == _one_by_one(db, sets, 7)
    assert any(b["feed_dated_reason"] == "over_cap" for b in got)
    assert any(b["feed_dated_reason"] is None and b["n"] for b in got)


def test_a_failed_read_counts_each_group_on_its_own(db):
    sets = _sets()
    expected = _one_by_one(db, sets, 7)

    def refuse(_conn, _cur, statement, *_a):
        if "sg_keywords" in statement:
            raise RuntimeError("unreadable")

    eng = db.get_bind()
    event.listen(eng, "before_cursor_execute", refuse)
    try:
        assert ss.undated_blocks(db, sets, days=7) == expected
    finally:
        event.remove(eng, "before_cursor_execute", refuse)


def test_many_groups_past_one_bound_list_still_one_read(db):
    # 12 groups of up to 600 ids each: 7,200 (group, keyword) pairs, past SQLite's old 999 bound-variable limit.
    sets = [set(range(1 + g, ss._IN_CHUNK + 1 + g)) for g in range(12)]
    assert ss.undated_blocks(db, sets, days=30) == _one_by_one(db, sets, 30)


def test_twelve_groups_cost_two_reads(db):
    sets = [set(range(1 + g, 4 + g)) for g in range(12)]
    seen: list[str] = []

    def count(_conn, _cur, statement, *_a):
        seen.append(statement)

    eng = db.get_bind()
    event.listen(eng, "before_cursor_execute", count)
    try:
        ss.undated_blocks(db, sets, days=7)
    finally:
        event.remove(eng, "before_cursor_execute", count)
    assert len(seen) == 2, seen  # the undated counts, then the feed dates of the groups within the cap


def test_the_endpoint_reads_the_marks_through_the_one_read():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src" / "api" / "insights.py").read_text(encoding="utf-8")
    body = python_function_source(src, "list_supergroups")
    assert "undated_blocks(" in body and "undated_block(" not in body


def test_past_the_feed_cap_no_feed_date_is_read(db, monkeypatch):
    monkeypatch.setattr(u, "FEED_COUNT_CAP", 0)
    sets = [set(range(1 + g, 4 + g)) for g in range(12)]
    seen: list[str] = []

    def count(_conn, _cur, statement, *_a):
        seen.append(statement)

    eng = db.get_bind()
    event.listen(eng, "before_cursor_execute", count)
    try:
        got = ss.undated_blocks(db, sets, days=7)
    finally:
        event.remove(eng, "before_cursor_execute", count)
    assert len(seen) == 1 and "feed_entry_published_at" not in seen[0], seen
    assert all(b["feed_dated_reason"] == "over_cap" for b in got if b["n"])


def test_a_deadline_is_the_callers_never_a_fallback(db, monkeypatch):
    def deadline(_conn, _cur, statement, *_a):
        if "sg_keywords" in statement:
            raise StatementTimeout("deadline")

    eng = db.get_bind()
    event.listen(eng, "before_cursor_execute", deadline)
    try:
        with pytest.raises(StatementTimeout):
            ss.undated_blocks(db, _sets(), days=7)
    finally:
        event.remove(eng, "before_cursor_execute", deadline)
