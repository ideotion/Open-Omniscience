"""Row 1138 (R1081): a watch's recency window is applied inside the search, before any cap.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The watch matcher asked full-text search for the best ``MAX_CANDIDATES`` (20,000) matches by relevance and applied the
window to those, so a broad watch whose recent matches ranked lower counted only the recent ones among the best 20,000:
it under-counted, or never fired. The cap is patched down to a handful here, so a small corpus crosses it.

Pinned: a broad watch whose recent matches all rank below the cap fires with the exact count (fails before the fix);
the exact date rule still decides (published date first, then ingest date, an undated article counts as recent); the
quarantine gate holds; a field-only watch is windowed the same way; the window is read from the date indexes alone and
the search stays a plain MATCH; a firing's id list is bounded while its count is not; a store without a date index gives
the same answer.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from src.analytics import watches as W
from src.database import fts
from src.database.models import Article, Base, Source
from tests._app_engine import app_sqlite_engine

CAP = 5


@pytest.fixture()
def db(tmp_path, monkeypatch):
    from src.database.fts_norm import install_pool_hook

    install_pool_hook()
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    fts.ensure_fts(engine)
    # search_ids' default limit is MAX_CANDIDATES; lowered so a small corpus crosses it
    import inspect

    defaults = list(fts.search_ids.__defaults__)
    defaults[0] = CAP
    monkeypatch.setattr(fts.search_ids, "__defaults__", tuple(defaults))
    assert inspect.signature(fts.search_ids).parameters["limit"].default == CAP
    s = sessionmaker(bind=engine, future=True)()
    s.add(Source(id=1, name="S", domain="x.test", ))
    s.commit()
    try:
        yield s
    finally:
        s.close()
        engine.dispose()


_n = [0]


def _art(db, *, strong: bool, days_ago: float | None, created_days_ago: float | None = None, author: str | None = None):
    _n[0] += 1
    h = f"h{_n[0]}"
    when = None if days_ago is None else (datetime.now(UTC) - timedelta(days=days_ago)).replace(tzinfo=None)
    created = when if created_days_ago is None else (datetime.now(UTC) - timedelta(days=created_days_ago)).replace(tzinfo=None)
    title = "flood flood flood" if strong else "report"
    body = ("flood " * 20) if strong else ("a long report of the day " * 40 + "flood")
    a = Article(url=f"https://x.test/{h}", canonical_url=f"https://x.test/{h}", source_id=1, title=title,
                content=body, hash=h, language="en", published_at=when, created_at=created, author=author)
    db.add(a)
    db.commit()
    return a.id


def _fire(db, query, *, threshold, window_days=7):
    W.create_watch(db, name="W", query=query, threshold=threshold, window_days=window_days)
    db.commit()
    fired = W.evaluate_watches(db)
    db.commit()
    return fired


def test_recent_matches_ranked_below_the_cap_still_fire_with_the_exact_count(db):
    for _ in range(CAP + 3):
        _art(db, strong=True, days_ago=60)  # old, and the best matches by relevance
    recent = {_art(db, strong=False, days_ago=1) for _ in range(4)}
    assert not recent & set(fts.search_ids(db, "flood", exclude_quarantined=True))  # all below the cap
    fired = _fire(db, "flood", threshold=3)
    assert len(fired) == 1, fired
    assert fired[0]["n_articles"] == 4 and set(fired[0]["article_ids"]) == recent


def test_the_exact_date_rule_still_decides(db):
    for _ in range(CAP + 1):
        _art(db, strong=True, days_ago=60)
    keep = {
        _art(db, strong=False, days_ago=2),  # published in the window
        _art(db, strong=False, days_ago=None, created_days_ago=1),  # no published date: ingested in the window
    }
    _art(db, strong=False, days_ago=40, created_days_ago=1)  # published long ago, ingested recently: not recent
    fired = _fire(db, "flood", threshold=1)
    assert len(fired) == 1 and set(fired[0]["article_ids"]) == keep, fired


def test_a_field_only_watch_is_windowed_too(db):
    for _ in range(CAP + 2):
        _art(db, strong=True, days_ago=0.5, author="ana")  # the newest: a field-only query lists newest first
    old = {_art(db, strong=False, days_ago=90, author="ana") for _ in range(2)}
    fired = _fire(db, "author:ana", threshold=1, window_days=7)
    assert len(fired) == 1 and fired[0]["n_articles"] == CAP + 2 and not old & set(fired[0]["article_ids"])


def test_the_window_is_read_from_the_date_indexes_and_the_search_is_a_plain_match(db):
    for _ in range(3):
        _art(db, strong=False, days_ago=1)
    seen: list[tuple[str, object]] = []

    def grab(_conn, _cursor, statement, parameters, _context, _many):
        if "INDEXED BY idx_article_" in statement or "MATCH" in statement:
            seen.append((statement, parameters))

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", grab)
    try:
        assert len(_fire(db, "flood", threshold=1)) == 1
    finally:
        event.remove(engine, "before_cursor_execute", grab)
    window = [x for x in seen if "INDEXED BY" in x[0]]
    search = [x for x in seen if "MATCH" in x[0]]
    assert len(window) == 6 and search, seen
    raw = engine.raw_connection()
    try:
        for statement, params in window + search:
            plan = [r[3] for r in raw.cursor().execute("EXPLAIN QUERY PLAN " + statement, params).fetchall()]
            assert not any(p.startswith("SCAN articles") for p in plan), " | ".join(plan)
            if statement in {w[0] for w in window}:
                assert all("COVERING INDEX" in p for p in plan), " | ".join(plan)
            # the search is driven by the MATCH, never by an id list pushed into FTS5 (``0:=M``)
            assert not any(":=M" in p for p in plan), " | ".join(plan)
    finally:
        raw.close()


def test_an_undated_article_counts_and_quarantined_or_leaving_ones_never_do(db):
    from sqlalchemy import text

    keep = _art(db, strong=False, days_ago=None)
    db.execute(text("UPDATE articles SET published_at = NULL, created_at = NULL WHERE id = :i"), {"i": keep})
    hidden = _art(db, strong=False, days_ago=1)
    db.execute(text("UPDATE articles SET quarantined = 1 WHERE id = :i"), {"i": hidden})
    db.commit()
    fired = _fire(db, "flood", threshold=1)
    assert len(fired) == 1 and fired[0]["article_ids"] == [keep], fired


def test_a_firing_counts_every_match_but_keeps_a_bounded_id_list(db, monkeypatch):
    monkeypatch.setattr(W, "_MAX_FIRING_IDS", 3)
    recent = sorted(_art(db, strong=False, days_ago=1) for _ in range(7))
    fired = _fire(db, "flood", threshold=1)
    assert fired[0]["n_articles"] == 7 and fired[0]["article_ids"] == recent[-3:], fired
    latest = W.recent_fired_watches(db)[0]
    assert latest["n_articles"] == 7 and latest["article_ids"] == recent[-3:]


def test_a_store_without_a_date_index_gives_the_same_answer(db):
    from sqlalchemy import text

    db.execute(text("DROP INDEX idx_article_published_at"))
    db.commit()
    for _ in range(CAP + 3):
        _art(db, strong=True, days_ago=60)
    recent = {_art(db, strong=False, days_ago=1) for _ in range(3)}
    fired = _fire(db, "flood", threshold=3)
    assert len(fired) == 1 and set(fired[0]["article_ids"]) == recent, fired
