"""Row 1117 (crash bundle 2026-12-16): the pass-end "source-counters" phase ran 37 to 52 minutes.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``catch_up_source_counters`` finds the sources that gained articles in two halves: ids above the watermark, and articles
created since the last count. The second half was planned as ``SCAN articles USING INDEX idx_article_source_id``, a
read of every article row (``created_at`` sits after ``content``), at every pass end. It is now read through
``idx_article_created_at``, so its cost follows the articles added since the last count.

Pinned: no statement the catch-up runs scans the articles table; the counters it leaves match a full recount after
additions, reused ids and imports that keep an old ``created_at``; a store without the date index gives the same answer.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

from sqlalchemy import event, func, text
from sqlalchemy.orm import sessionmaker

from src.analytics.store import catch_up_source_counters, reconcile_source_counters
from src.database.models import Article, Base, Source
from tests._app_engine import app_sqlite_engine

_seq = [0]


def _session(tmp_path):
    eng = app_sqlite_engine(tmp_path / "store.db")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, future=True)()


def _art(s, src_id, n, *, at=None):
    for _ in range(n):
        _seq[0] += 1
        k = _seq[0]
        s.add(Article(url=f"u{k}", canonical_url=f"u{k}", source_id=src_id, title="t", content="body " * 50,
                      hash=f"h{k}", language="en", created_at=at or datetime.now(UTC)))
    s.flush()


def _full_recount(s) -> dict[int, int]:
    live = dict(s.query(Article.source_id, func.count(Article.id)).group_by(Article.source_id).all())
    return {int(sid): int(live.get(sid, 0)) for (sid,) in s.query(Source.id)}


def _counters(s) -> dict[int, int]:
    s.expire_all()
    return {int(sid): n for sid, n in s.query(Source.id, Source.article_count)}


def _statements_of_a_catch_up(s) -> list[tuple[str, object]]:
    seen: list[tuple[str, object]] = []

    def grab(_conn, _cursor, statement, parameters, _context, _many):
        seen.append((statement, parameters))

    engine = s.get_bind()
    event.listen(engine, "before_cursor_execute", grab)
    try:
        out = catch_up_source_counters(s)
    finally:
        event.remove(engine, "before_cursor_execute", grab)
    assert "skipped" not in out, out
    return seen


def _sources(s, n):
    srcs = [Source(name=f"s{i}", domain=f"s{i}.test") for i in range(n)]
    s.add_all(srcs)
    s.flush()
    return [x.id for x in srcs]


def test_no_statement_of_the_catch_up_scans_the_articles_table(tmp_path):
    """Fails on the old ORM read, which SQLite planned as SCAN articles USING INDEX idx_article_source_id."""
    s = _session(tmp_path)
    ids = _sources(s, 20)
    old = datetime.now(UTC) - timedelta(days=3)
    for sid in ids:
        _art(s, sid, 30, at=old)
    s.commit()
    reconcile_source_counters(s)
    _art(s, ids[0], 3)
    _art(s, ids[5], 2)
    s.commit()
    raw = s.get_bind().raw_connection()
    try:
        plans = []
        for statement, params in _statements_of_a_catch_up(s):
            if "articles" not in statement or not statement.lstrip().upper().startswith("SELECT"):
                continue
            rows = raw.cursor().execute("EXPLAIN QUERY PLAN " + statement, params or ()).fetchall()
            plans.append((statement, [r[3] for r in rows]))
    finally:
        raw.close()
    for statement, plan in plans:
        for step in plan:
            assert not step.startswith("SCAN articles"), (statement, plan)
    assert any("idx_article_created_at" in " ".join(p) for _st, p in plans), plans


def test_the_counters_match_a_full_recount_after_every_kind_of_addition(tmp_path):
    s = _session(tmp_path)
    rng = random.Random(1117)
    ids = _sources(s, 40)
    long_ago = datetime.now(UTC) - timedelta(days=30)
    for sid in ids:
        _art(s, sid, rng.randint(0, 6), at=long_ago)
    s.commit()
    reconcile_source_counters(s)
    assert _counters(s) == _full_recount(s)
    for round_no in range(12):
        kind = round_no % 3
        if kind == 0:  # the stream adds articles to a few sources
            for sid in rng.sample(ids, 5):
                _art(s, sid, rng.randint(1, 4))
        elif kind == 1:  # an import keeps the articles' old created_at, with fresh ids
            for sid in rng.sample(ids, 4):
                _art(s, sid, rng.randint(1, 3), at=long_ago - timedelta(days=rng.randint(1, 300)))
        else:  # the newest rows are deleted and the same sources get the freed ids back (no AUTOINCREMENT)
            newest = s.query(Article).order_by(Article.id.desc()).limit(3).all()
            back = [a.source_id for a in newest]
            for a in newest:
                s.delete(a)
            s.flush()
            for sid in back:
                _art(s, sid, 1)
        s.commit()
        out = catch_up_source_counters(s)
        assert "skipped" not in out, out
        assert _counters(s) == _full_recount(s), (round_no, out)


def test_a_store_without_the_date_index_gives_the_same_answer(tmp_path):
    s = _session(tmp_path)
    ids = _sources(s, 10)
    old = datetime.now(UTC) - timedelta(days=2)
    for sid in ids:
        _art(s, sid, 4, at=old)
    s.commit()
    reconcile_source_counters(s)
    s.execute(text("DROP INDEX idx_article_created_at"))
    s.commit()
    _art(s, ids[2], 3)
    _art(s, ids[7], 1)
    s.commit()
    out = catch_up_source_counters(s)
    assert out["sources"] == 2, out
    assert _counters(s) == _full_recount(s)
