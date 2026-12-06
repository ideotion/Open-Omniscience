"""Row 793: the paginated sources route reads a page's groups and metadata flags in a fixed number of queries.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``GET /api/sources/`` built each row's ``groups`` from ``s.groups.all()`` (a ``lazy="dynamic"`` relationship) and its
``has_metadata`` from the lazily loaded ``s.source_metadata``: two round trips for every source on the page. The test counts
the statements the route issues for a page of 5 and a page of 40 and asks for the same number, and checks that the batched
answer is the one the per-row read gave.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from src.api.main import app
from src.api.ratelimit import limiter
from src.database.models import Base, Source, SourceGroup, SourceMetadata
from src.database.session import get_db
from tests._app_engine import app_sqlite_engine

_N = 40


@pytest.fixture()
def served(tmp_path):
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Sess = sessionmaker(bind=engine, future=True)
    db = Sess()
    news, wires = SourceGroup(name="news"), SourceGroup(name="wires")
    db.add_all([news, wires])
    for i in range(_N):
        src = Source(name=f"Source {i:02d}", domain=f"s{i}.example", rss_url=f"https://s{i}.example/feed.xml",
                     enabled=True, priority=0, article_count=0)
        if i % 2 == 0:
            src.groups.append(news)
        if i % 3 == 0:
            src.groups.append(wires)
        db.add(src)
        db.flush()
        if i % 4 == 0:
            db.add(SourceMetadata(source_id=src.id))
    db.commit()
    db.close()

    def _db():
        s = Sess()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    limiter.reset()
    with TestClient(app) as client:
        yield client, engine
    app.dependency_overrides.clear()
    limiter.reset()


def _selects_during(engine, call) -> tuple[int, object]:
    seen: list[str] = []

    def _rec(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        if statement.lstrip().upper().startswith("SELECT"):
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", _rec)
    try:
        out = call()
    finally:
        event.remove(engine, "before_cursor_execute", _rec)
    return len(seen), out


def test_the_query_count_does_not_grow_with_the_page(served):
    client, engine = served
    small_n, small = _selects_during(engine, lambda: client.get("/api/sources/?limit=5"))
    large_n, large = _selects_during(engine, lambda: client.get(f"/api/sources/?limit={_N}"))
    assert small.status_code == 200 and large.status_code == 200
    assert len(small.json()) == 5 and len(large.json()) == _N
    print(f"\nrow 793 query count: limit=5 -> {small_n} SELECTs, limit={_N} -> {large_n} SELECTs")
    # Before the fix: two more SELECTs for each row (its groups, its metadata), so 35 more rows cost 70 more.
    assert large_n == small_n, f"a page of {_N} issued {large_n} SELECTs, a page of 5 issued {small_n}: a per-row read is back"


def test_the_batched_groups_and_metadata_are_the_per_row_answer(served):
    client, _engine = served
    rows = client.get(f"/api/sources/?limit={_N}").json()
    by_name = {r["name"]: r for r in rows}
    for i in range(_N):
        row = by_name[f"Source {i:02d}"]
        want = (["news"] if i % 2 == 0 else []) + (["wires"] if i % 3 == 0 else [])
        assert row["groups"] == want, (i, row["groups"])
        assert row["has_metadata"] is (i % 4 == 0), i


def test_the_group_filter_path_is_batched_too(served):
    client, engine = served
    gid = next(g["id"] for g in client.get("/api/sources/groups/").json() if g["name"] == "news")
    n, resp = _selects_during(engine, lambda: client.get(f"/api/sources/?group_id={gid}"))
    rows = resp.json()
    assert len(rows) == _N // 2 and all("news" in r["groups"] for r in rows)
    assert n < 10, f"the group-filtered page of {len(rows)} issued {n} SELECTs"
