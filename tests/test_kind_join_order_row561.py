"""Row 561: the keyword list's kind path loops the mentions first, whatever the statistics say.

With a kind filter and a large IN list of article ids, SQLite's planner can flip to the keywords side: every keyword of
the kind through ``idx_keyword_is_entity``, then one probe of ``ix_mention_covering`` per keyword per id. Measured at
1M (row 545, ab545_shape): 18 s at 2,000 ids a slice became 21 min at 10,000. ``_mentions_then_keywords`` pins the
order with SQLite's ``CROSS JOIN``. The statistics planted here are a real store's own (the 20k bench store's
``sqlite_stat1``, on which the plain join flips at 5,000 ids), so the test tempts exactly the flip it guards against.
"""

from __future__ import annotations

import pytest
from sqlalchemy import event, func, select

from src.analytics import queries as q
from src.database.models import Keyword
from tests.test_corpus_keyword_shape_row544 import _compare, _slices
from tests.test_windowed_group_counts import ARTICLES, _build, _corpus_keywords_reference

KM = q.KeywordMentionRead

# The 20k bench store's own ANALYZE result for the two tables (200,000 keywords, 1,560,000 mentions).
_REAL_STATS = [
    ("keyword_mentions", "ix_mention_article", "1560000 77"),
    ("keyword_mentions", "ix_mention_article_count", "1560000 77 16 1"),
    ("keyword_mentions", "ix_mention_country", "1560000 1001"),
    ("keyword_mentions", "ix_keyword_mentions_source_id", "1560000 1001"),
    ("keyword_mentions", "ix_mention_date_keyword", "1560000 143 1 1"),
    ("keyword_mentions", "ix_mention_keyword_date", "1560000 1001 6"),
    ("keyword_mentions", "ix_mention_covering", "1560000 1001 1 1 1"),
    ("keyword_mentions", "ix_mention_created_id", "1560000 4 1"),
    ("keyword_mentions", "ix_mention_keyword_article", "1560000 1001 1"),
    ("keyword_mentions", "ix_keyword_mentions_observed_on", "1560000 143"),
    ("keywords", "idx_keyword_is_entity", "200000 1001"),
    ("keywords", "idx_keyword_language", "200000 1001"),
    ("keywords", "idx_keyword_term", "200000 1"),
    ("keywords", "idx_keyword_normalized_term", "200000 1"),
]


@pytest.fixture
def corpus(tmp_path):
    engine, Sess, path = _build(tmp_path)
    yield engine, Sess, path
    engine.dispose()


def _plant_stats(engine) -> None:
    with engine.connect() as conn:
        conn.exec_driver_sql("ANALYZE")
        conn.exec_driver_sql("DELETE FROM sqlite_stat1 WHERE tbl IN ('keyword_mentions', 'keywords')")
        for tbl, idx, stat in _REAL_STATS:
            conn.exec_driver_sql("INSERT INTO sqlite_stat1 (tbl, idx, stat) VALUES (?, ?, ?)", (tbl, idx, stat))
        conn.commit()
    engine.dispose()  # every new connection loads the planted statistics


def _plan(conn, stmt) -> list[str]:
    compiled = stmt.compile(conn, compile_kwargs={"literal_binds": True})
    return [r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + str(compiled)).fetchall()]


def _kind_statement(kind, ids, *, pinned: bool):
    stmt = select(KM.keyword_id, func.sum(KM.count), func.count())
    if pinned:
        stmt = stmt.select_from(q._mentions_then_keywords())
    else:
        stmt = stmt.join(Keyword, Keyword.id == KM.keyword_id)
    return q._apply_kind(stmt, kind).where(KM.article_id.in_(ids)).group_by(KM.keyword_id)


def _outer_loop(plan: list[str]) -> str:
    return next(step for step in plan if step.startswith(("SCAN", "SEARCH")))


@pytest.mark.parametrize("kind", ["term", "entity"])
@pytest.mark.parametrize("n", [100, 5000])
def test_the_kind_path_loops_the_mentions_first_under_stats_that_tempt_the_flip(corpus, kind, n):
    engine, _Sess, _ = corpus
    _plant_stats(engine)
    ids = list(range(1, n + 1))
    with engine.connect() as conn:
        pinned = _outer_loop(_plan(conn, _kind_statement(kind, ids, pinned=True)))
        plain = _outer_loop(_plan(conn, _kind_statement(kind, ids, pinned=False)))
    # the outer loop is the mentions side; which mentions index SQLite names may differ between versions
    assert pinned.startswith("SEARCH keyword_mentions "), pinned
    if n == 5000:
        # the statistics really do tempt the flip: the unpinned join drives from the keywords side
        assert plain.startswith("SEARCH keywords"), plain


def test_the_compiled_statement_says_cross_join_on_sqlite_only(corpus):
    from sqlalchemy.dialects import postgresql

    engine, _Sess, _ = corpus
    stmt = _kind_statement("term", [1, 2], pinned=True)
    with engine.connect() as conn:
        assert " CROSS JOIN keywords ON " in str(stmt.compile(conn))
    other = str(stmt.compile(dialect=postgresql.dialect()))
    assert "CROSS JOIN" not in other and " JOIN keywords ON " in other


def test_the_function_runs_the_pinned_statement(corpus):
    engine, Sess, _ = corpus
    seen: list[str] = []

    def stmt(conn, cur, st, params, ctx, many):  # noqa: ANN001
        if "GROUP BY" in st and "keyword_mentions" in st:
            seen.append(" ".join(st.split()))

    event.listen(engine, "before_cursor_execute", stmt)
    with Sess() as s:
        _slices(s, list(range(1, 11)), "term", 5)
    assert seen and all("CROSS JOIN keywords" in st for st in seen), seen


@pytest.mark.parametrize("slice_size", [1, 100])
def test_rows_are_the_single_statement_under_the_planted_stats(corpus, monkeypatch, slice_size):
    engine, Sess, _ = corpus
    _plant_stats(engine)
    monkeypatch.setattr(q, "CORPUS_KEYWORD_SLICE", slice_size)
    _compare(Sess, kinds=("term", "entity", "non_term", "person", None))
    with Sess() as s:
        ids = list(range(1, ARTICLES + 1))
        assert _slices(s, ids, "term", 400) == _corpus_keywords_reference(s, ids, "term", 400)
