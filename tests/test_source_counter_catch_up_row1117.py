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
        else:  # source A's two newest rows (the store's newest) are deleted; the freed ids go one to A, one to B
            a, b = rng.sample(ids, 2)
            _art(s, a, 2)
            s.commit()
            catch_up_source_counters(s)  # counted, and the mark moves past them
            top = s.query(func.max(Article.id)).scalar()
            for row in s.query(Article).order_by(Article.id.desc()).limit(2).all():
                assert row.source_id == a
                s.delete(row)
            s.flush()
            _art(s, a, 1)
            _art(s, b, 1)
            assert s.query(func.max(Article.id)).scalar() == top  # both new ids are reused, at or below the mark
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
    top = s.query(func.max(Article.id)).scalar()
    newest = s.query(Article).filter(Article.source_id == ids[9]).order_by(Article.id.desc()).limit(1).one()
    s.delete(newest)
    s.flush()
    _art(s, ids[2], 1)  # takes the freed id: only the created_at half can see it
    s.commit()
    assert s.query(func.max(Article.id)).scalar() == top
    statements = _statements_of_a_catch_up(s)
    assert not any("INDEXED BY" in st for st, _p in statements), statements
    s.expire_all()
    assert s.get(Source, ids[2]).article_count == 5
    assert s.get(Source, ids[9]).article_count == 4  # a deletion alone is left to the whole-corpus reconcile (stated)


def test_the_full_recount_test_needs_the_created_at_half(tmp_path, monkeypatch):
    """The reused-id rounds above are caught only by the created_at half: without it the counters drift."""
    import src.analytics.store as store

    monkeypatch.setattr(store, "_sources_created_since", lambda *_a, **_k: set())
    s = _session(tmp_path)
    ids = _sources(s, 4)
    old = datetime.now(UTC) - timedelta(days=2)
    for sid in ids:
        _art(s, sid, 3, at=old)
    s.commit()
    reconcile_source_counters(s)
    newest = s.query(Article).order_by(Article.id.desc()).limit(1).one()
    assert newest.source_id == ids[3]
    s.delete(newest)
    s.flush()
    _art(s, ids[1], 1)  # takes the freed id, at the mark
    s.commit()
    catch_up_source_counters(s)
    assert _counters(s)[ids[1]] != _full_recount(s)[ids[1]]


def test_the_first_catch_up_of_a_store_reads_its_starting_id_from_the_date_index(tmp_path):
    s = _session(tmp_path)
    ids = _sources(s, 5)
    stamp = datetime.now(UTC) - timedelta(hours=6)
    for sid in ids:
        _art(s, sid, 3, at=stamp - timedelta(hours=1))
    s.commit()
    for sid in ids:
        row = s.get(Source, sid)
        row.article_count, row.counter_reconciled_at = 3, stamp
    s.commit()
    _art(s, ids[3], 2)
    s.commit()
    raw = s.get_bind().raw_connection()
    try:
        statements = _statements_of_a_catch_up(s)
        for statement, params in statements:
            if "created_at" in statement and statement.lstrip().upper().startswith("SELECT"):
                plan = [r[3] for r in raw.cursor().execute("EXPLAIN QUERY PLAN " + statement, params or ()).fetchall()]
                # the ORM's first-run read plans as a bare "SEARCH articles": a rowid walk decoding whole records
                assert all("idx_article_created_at" in p or p.startswith("USE TEMP") for p in plan), (statement, plan)
    finally:
        raw.close()
    assert _counters(s) == _full_recount(s)


def _first_run_store(tmp_path, *, drop_index: bool):
    """A store with counters from an old idle count and no watermark, then an old-dated import above the true mark."""
    s = _session(tmp_path)
    ids = _sources(s, 4)
    stamp = datetime.now(UTC) - timedelta(hours=6)
    for sid in ids:
        _art(s, sid, 3, at=stamp - timedelta(hours=1))
    s.commit()
    for sid in ids:
        row = s.get(Source, sid)
        row.article_count, row.counter_reconciled_at = 3, stamp
    s.commit()
    if drop_index:
        s.execute(text("DROP INDEX idx_article_created_at"))
        s.commit()
    _art(s, ids[1], 2)  # collected after the stamp: the true mark sits below them
    s.commit()
    since = (stamp - timedelta(minutes=15)).replace(tzinfo=None)
    true_mark = s.query(func.max(Article.id)).filter(Article.created_at <= since).scalar()
    return s, ids, true_mark


def test_the_first_catch_up_starts_from_the_true_mark(tmp_path):
    s, ids, true_mark = _first_run_store(tmp_path, drop_index=False)
    assert true_mark < s.query(func.max(Article.id)).scalar()
    out = catch_up_source_counters(s)
    assert out["start"] == "oldest-stamp" and out["after_id"] == true_mark and out["sources"] == 1, out
    assert _counters(s) == _full_recount(s)


def test_a_first_catch_up_without_the_date_index_runs_the_old_statements(tmp_path):
    s, ids, true_mark = _first_run_store(tmp_path, drop_index=True)
    seen: list[str] = []

    def grab(_conn, _cursor, statement, _parameters, _context, _many):
        seen.append(statement)

    event.listen(s.get_bind(), "before_cursor_execute", grab)
    try:
        out = catch_up_source_counters(s)
    finally:
        event.remove(s.get_bind(), "before_cursor_execute", grab)
    assert out["start"] == "oldest-stamp" and out["after_id"] == true_mark and out["sources"] == 1, out
    assert not any("INDEXED BY" in st for st in seen), seen
    assert _counters(s) == _full_recount(s)
