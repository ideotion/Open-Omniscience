"""Row 571: Home's feed counts the articles held back by an unqualified source from an index, not from every article row.

``feed._held_back`` counted them with a join to ``sources`` that the planner served from ``idx_article_source_sentiment`` and
then read each article ROW for its ``quarantined`` flag: the whole table through the codec on every first page, 9.9 s per call
at 300k encrypted articles (row 565's scorecard, lane F's healed store). It now counts per source from
``idx_article_feed_scan (quarantined, source_id, id)`` alone and folds the counts onto the sources, as #2030 did for Latest.
Every figure is the one the join gave, which the reference below recomputes on the old shape.
"""

from __future__ import annotations

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from src.api.feed import _held_back
from src.database.models import Article, Base, Source
from src.database.stand_in import ARTICLE_HASH_PREFIX, ARTICLE_REASON
from tests._app_engine import app_sqlite_engine

#: (source id, status) -- NULL status is refused by the schema, so the three-valued case is a status the join's != excludes
_SOURCES = [(1, "qualified"), (2, "unqualified"), (3, "rejected"), (4, "unqualified"), (5, "qualified"), (6, "pending")]


@pytest.fixture
def db(tmp_path):
    eng = app_sqlite_engine(tmp_path / "h.db")
    Base.metadata.create_all(eng)
    s = Session(eng)
    for sid, status in _SOURCES:
        s.execute(text("INSERT INTO sources (id, name, domain, status) VALUES (:i, :n, :d, :s)"),
                  {"i": sid, "n": f"s{sid}", "d": f"s{sid}.test", "s": status})
    aid = 0
    for sid, _ in _SOURCES:
        for j in range(12):
            aid += 1
            quarantined = (None, False, True)[j % 3]
            s.add(Article(id=aid, source_id=sid, title=f"t{aid}", url=f"https://x.test/{aid}",
                          canonical_url=f"https://x.test/{aid}", content="c", hash=f"{aid:064d}",
                          quarantined=quarantined, quarantine_reason="nav_soup" if quarantined else None))
    # a stand-in article (quarantined, not counted as quarantined) under an unqualified source
    aid += 1
    s.add(Article(id=aid, source_id=2, title="lost", url=f"https://x.test/{aid}", canonical_url=f"https://x.test/{aid}",
                  content="c", hash=f"{ARTICLE_HASH_PREFIX}{aid})", quarantined=True, quarantine_reason=ARTICLE_REASON))
    s.commit()
    # articles queued for screening: the feed's count has always included them
    for a in (2, 14, 15, 26):
        s.execute(text("INSERT INTO screening_pending (article_id) VALUES (:a)"), {"a": a})
    # a source whose delete has started (R856 (4)): its articles are left out
    s.execute(text("INSERT INTO derived_meta (key, value) VALUES ('segment_delete.source.4', '1')"))
    s.commit()
    yield s
    s.close()
    eng.dispose()


def _reference(s: Session) -> dict:
    """The old shape: the join to sources, and the quarantined count with the stand-ins left out."""
    q = s.execute(text("SELECT count(*) FROM articles WHERE quarantined IS 1 AND quarantine_reason IS NOT :r"),
                  {"r": ARTICLE_REASON}).scalar()
    u = s.execute(text(
        "SELECT count(*) FROM articles a JOIN sources s ON a.source_id = s.id WHERE s.status != 'qualified'"
        " AND a.quarantined IS NOT 1 AND a.source_id NOT IN (SELECT CAST(substr(key, 23) AS INTEGER) FROM derived_meta"
        " WHERE key > 'segment_delete.source.' AND key < 'segment_delete.source/')")).scalar()
    return {"quarantined": int(q), "source_not_qualified": int(u)}


def test_the_counts_are_the_joins_counts(db):
    want = _reference(db)
    assert want == {"quarantined": 24, "source_not_qualified": 24}, "the fixture's premise"
    assert _held_back(db, Article, Source) == want


def test_a_store_without_the_feed_index_counts_the_same(db):
    db.execute(text("DROP INDEX idx_article_feed_scan"))
    db.commit()
    assert _held_back(db, Article, Source) == _reference(db)


def test_a_change_of_status_moves_the_count(db):
    db.execute(text("UPDATE sources SET status = 'qualified' WHERE id IN (2, 3, 6)"))
    db.commit()
    assert _held_back(db, Article, Source) == _reference(db) == {"quarantined": 24, "source_not_qualified": 0}


#: sqlite_stat1 as ANALYZE wrote it on a generated 20k-article store (200 sources, one status each): with these the planner
#: drove the old join from sources and read each article row for ``quarantined``; on an unanalysed store it happened not to.
_STATS = [
    ("articles", None, "20000"),
    ("articles", "idx_article_feed_scan", "20000 1001 101 1"),
    ("articles", "idx_article_source_sentiment", "20000 101 101"),
    ("articles", "idx_article_source_id", "20000 101"),
    ("articles", "idx_article_quarantined", "20000 1001"),
    ("articles", "idx_article_source_published", "20000 101 1"),
    ("sources", None, "200"),
    ("sources", "idx_source_status", "200 200"),
]


def test_no_statement_reads_the_article_rows_for_the_unqualified_count(db):
    """Every step over ``articles`` is index-only, except the quarantined count's search, which reads the reason of the
    quarantined rows alone (to leave the stand-ins out). Planned under a real store's statistics."""
    db.execute(text("ANALYZE"))
    db.execute(text("DELETE FROM sqlite_stat1 WHERE tbl IN ('articles', 'sources')"))
    for tbl, idx, stat in _STATS:
        db.execute(text("INSERT INTO sqlite_stat1 (tbl, idx, stat) VALUES (:t, :i, :s)"), {"t": tbl, "i": idx, "s": stat})
    db.execute(text("ANALYZE sqlite_schema"))  # reloads the statistics into this connection's planner
    db.commit()
    conn = db.connection()
    seen: list[tuple[str, object]] = []

    def hook(c, cur, st, params, ctx, many):  # noqa: ANN001
        if "articles" in st:
            seen.append((st, params))

    event.listen(conn, "before_cursor_execute", hook)
    try:
        _held_back(db, Article, Source)
    finally:
        event.remove(conn, "before_cursor_execute", hook)
    assert seen
    for st, params in seen:
        steps = [r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + st, params).all()]
        for step in steps:
            if " articles " not in f" {step} ":
                continue
            ok = "COVERING INDEX" in step or step.endswith("(quarantined=?)")
            assert ok, f"a step reads article rows: {step!r}\n{st}"
