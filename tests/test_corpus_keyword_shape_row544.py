"""Row 544: the statement shape of ``queries._corpus_keyword_rows``, output identical.

Two changes, each pinned here against the single statement it must still equal
(``_corpus_keywords_reference`` in tests/test_windowed_group_counts.py, which joins ``keywords`` and counts
DISTINCT articles):

* with no ``kind`` the ``keywords`` join is left out; the ranking skips a keyword id with no row, so a
  mention whose keyword is gone (an orphan) is still left out, as the join left it out;
* ``count(*)`` stands in for ``count(DISTINCT article_id)`` only while SQLite says the unique
  (keyword_id, article_id) index stands and the view is the model's own. The probe is never assumed: a
  dropped index, a partial one, a changed view or another backend all fall back to DISTINCT.
"""

from __future__ import annotations

import random

import pytest
from sqlalchemy import event, text

from src.analytics import bulk_build as bb
from src.analytics import queries as q
from src.database.models import KeywordMention
from tests.test_windowed_group_counts import ARTICLES, _build, _corpus_keywords_reference


def _slices(session, ids, kind, take):
    return [(k.id, m, a) for k, m, a in q._corpus_keyword_rows(session, ids, kind, take)]


@pytest.fixture
def corpus(tmp_path):
    engine, Sess, path = _build(tmp_path)
    yield engine, Sess, path
    engine.dispose()


def _group_statements(engine):
    seen: list[str] = []

    def stmt(conn, cur, st, params, ctx, many):  # noqa: ANN001
        if "GROUP BY" in st and "keyword_mentions" in st:
            seen.append(" ".join(st.split()))

    event.listen(engine, "before_cursor_execute", stmt)
    return seen


def _raw(engine, sql: str, *params) -> None:
    """A write with foreign keys OFF on its own connection (the app turns them on): the only way to plant the
    orphan and duplicate rows the shortcuts must not be fooled by."""
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.exec_driver_sql(sql, params)
        conn.commit()
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")


def _compare(Sess, kinds=(None, "term", "entity", "non_term", "person"), seed=11):
    rng = random.Random(seed)
    with Sess() as s:
        for kind in kinds:
            for n in (1, 7, 60, ARTICLES):
                ids = rng.sample(range(1, ARTICLES + 1), n)
                for take in (1, 5, 400):
                    assert _slices(s, ids, kind, take) == _corpus_keywords_reference(s, ids, kind, take), (kind, n, take)


def test_the_unique_index_is_pinned_and_the_probe_finds_it(corpus):
    idx = {i.name: i for i in KeywordMention.__table__.indexes}["ix_mention_keyword_article"]
    assert idx.unique and [c.name for c in idx.columns] == ["keyword_id", "article_id"]
    _engine, Sess, _ = corpus
    with Sess() as s:
        assert q._mention_pair_unique(s) is True


@pytest.mark.parametrize("slice_size", [1, 3, 100])
def test_the_new_shape_is_the_single_statement_for_every_kind(corpus, monkeypatch, slice_size):
    monkeypatch.setattr(q, "CORPUS_KEYWORD_SLICE", slice_size)
    _engine, Sess, _ = corpus
    _compare(Sess)


def test_no_kind_reads_without_the_join_and_counts_rows_and_a_kind_keeps_the_join(corpus):
    engine, Sess, _ = corpus
    seen = _group_statements(engine)
    with Sess() as s:
        _slices(s, list(range(1, 11)), None, 5)
        plain = list(seen)
        seen.clear()
        _slices(s, list(range(1, 11)), "term", 5)
        kinded = list(seen)
    assert plain and all("JOIN" not in st.upper() and "count(*)" in st and "DISTINCT" not in st.upper() for st in plain), plain
    assert kinded and all("JOIN keywords" in st and "count(*)" in st for st in kinded), kinded


def test_an_orphan_mention_is_left_out_as_the_join_left_it_out(corpus):
    """A keyword id no ``keywords`` row has, mentioned by EVERY article, so it would top the list: the join
    dropped it before ranking; the walk must drop it too and still return ``take`` rows."""
    engine, Sess, _ = corpus
    for aid in range(1, ARTICLES + 1):
        _raw(engine, "INSERT INTO keyword_mentions (keyword_id, article_id, count) VALUES (?, ?, ?)", 999_999, aid, 9)
    with Sess() as s:
        assert s.execute(text("SELECT count(*) FROM keywords WHERE id = 999999")).scalar_one() == 0
        top = _slices(s, list(range(1, ARTICLES + 1)), None, 5)
    assert len(top) == 5 and 999_999 not in [k for k, _m, _a in top]
    _compare(Sess)


def test_many_orphans_ahead_of_the_take_are_walked_past(corpus):
    """More orphans than ``take`` at the top: the walk reads further down the order until it has ``take``."""
    engine, Sess, _ = corpus
    for kid in range(900_000, 900_012):
        for aid in range(1, ARTICLES + 1):
            _raw(engine, "INSERT INTO keyword_mentions (keyword_id, article_id, count) VALUES (?, ?, ?)", kid, aid, 3)
    _compare(Sess, kinds=(None,))


def test_without_the_unique_index_distinct_is_counted_and_a_duplicate_pair_counts_once(corpus):
    """The shortcut's whole premise is the index: drop it, plant a second row for one (keyword, article) pair,
    and the answer must still be DISTINCT's (a ``count(*)`` would say two articles)."""
    engine, Sess, _ = corpus
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_mention_keyword_article")
        kid, aid = conn.exec_driver_sql("SELECT keyword_id, article_id FROM keyword_mentions LIMIT 1").one()
    _raw(engine, "INSERT INTO keyword_mentions (keyword_id, article_id, count) VALUES (?, ?, ?)", kid, aid, 1)
    seen = _group_statements(engine)
    with Sess() as s:
        assert q._mention_pair_unique(s) is False
    _compare(Sess)
    assert seen and all("DISTINCT" in st.upper() for st in seen)


def test_the_answer_is_cached_per_connection_and_a_schema_change_is_seen(corpus):
    engine, Sess, _ = corpus
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA schema_version").scalar()
    with Sess() as s:
        assert q._mention_pair_unique(s) is True
        info = s.connection().info[q._PAIR_UNIQUE_INFO_KEY]
        assert info[1] is True
        # the same connection, its index dropped: the schema version moves, the probe runs again
        s.connection().exec_driver_sql("DROP INDEX ix_mention_keyword_article")
        assert q._mention_pair_unique(s) is False
        s.rollback()


@pytest.mark.parametrize(
    "ddl",
    [
        # a unique index on the pair that covers only some rows proves nothing about the others
        "CREATE UNIQUE INDEX ix_part ON keyword_mentions (keyword_id, article_id) WHERE count > 1",
        # unique on more columns than the pair: two rows of one pair can differ in the third
        "CREATE UNIQUE INDEX ix_wide ON keyword_mentions (keyword_id, article_id, count)",
    ],
)
def test_a_partial_or_wider_unique_index_is_not_taken_for_the_pair(corpus, ddl):
    engine, Sess, _ = corpus
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_mention_keyword_article")
        conn.exec_driver_sql(ddl)
    with Sess() as s:
        assert q._mention_pair_unique(s) is False


def test_a_view_that_is_not_the_models_own_is_not_trusted(corpus):
    """If ``keyword_mentions_all`` ever reads more than the one table (a union over segments, say), the
    table's index says nothing about the view's rows."""
    engine, Sess, _ = corpus
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP VIEW keyword_mentions_all")
        conn.exec_driver_sql(
            "CREATE VIEW keyword_mentions_all AS SELECT id, keyword_id, article_id, count, first_offset, observed_on, "
            "country, city, language, source_id, extractor, created_at FROM keyword_mentions UNION ALL "
            "SELECT id, keyword_id, article_id, count, first_offset, observed_on, country, city, language, source_id, "
            "extractor, created_at FROM keyword_mentions"
        )
    with Sess() as s:
        assert q._mention_pair_unique(s) is False
    _compare(Sess, kinds=(None, "term"))


def test_a_failing_probe_counts_distinct(corpus, monkeypatch):
    _engine, Sess, _ = corpus
    with Sess() as s:

        def broken():
            raise RuntimeError("no connection")

        monkeypatch.setattr(s, "connection", broken)
        assert q._mention_pair_unique(s) is False


def test_rows_are_identical_while_the_row_407_index_window_is_open(corpus):
    """The post-import drain's window drops the droppable mention indexes (the covering index this read
    seeks on among them) but never the unique ones (row 527): inside it the probe still says True and the
    rows are still the single statement's."""
    _engine, Sess, _ = corpus
    with Sess() as s:
        before = _slices(s, list(range(1, ARTICLES + 1)), None, 50)
        with bb.bulk_index_window(s, keep={bb.ARTICLE_DELETE_INDEX}, reason="row 544 test") as dropped:
            assert dropped, "the window dropped nothing: the test would prove nothing"
            assert "ix_mention_keyword_article" not in dropped
            present = {r[1] for r in s.connection().exec_driver_sql("PRAGMA index_list(keyword_mentions)").fetchall()}
            assert "ix_mention_keyword_article" in present and "ix_mention_article_count" not in present
            assert q._mention_pair_unique(s) is True
            rng = random.Random(3)
            for kind in (None, "term", "entity"):
                for n in (5, 60, ARTICLES):
                    ids = rng.sample(range(1, ARTICLES + 1), n)
                    assert _slices(s, ids, kind, 40) == _corpus_keywords_reference(s, ids, kind, 40), (kind, n)
            inside = _slices(s, list(range(1, ARTICLES + 1)), None, 50)
        after = _slices(s, list(range(1, ARTICLES + 1)), None, 50)
    assert before == inside == after


def test_an_autoflush_session_counts_its_pending_rows_as_the_orm_query_did(corpus):
    """The ORM query this replaced autoflushed; the Core read flushes first when the session asks for it."""
    from sqlalchemy.orm import Session

    from src.database.models import Keyword

    engine, _Sess, _ = corpus
    with Session(engine, autoflush=True) as s:
        s.add(Keyword(id=777_777, term="pending", normalized_term="pending", language="en", is_entity=False))
        for aid in range(1, 91):
            s.add(KeywordMention(keyword_id=777_777, article_id=aid, count=99))
        ids = list(range(1, ARTICLES + 1))
        assert _slices(s, ids, None, 5) == _corpus_keywords_reference(s, ids, None, 5)
        assert _slices(s, ids, None, 5)[0][0] == 777_777
        s.rollback()


def test_an_expression_unique_index_is_not_the_pair_index_and_the_probe_still_answers(corpus):
    engine, Sess, _ = corpus
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_mention_keyword_article")
        conn.exec_driver_sql("CREATE UNIQUE INDEX ix_expr ON keyword_mentions (keyword_id, article_id + 0)")
    with Sess() as s:
        assert q._mention_pair_unique(s) is False
        assert s.connection().info[q._PAIR_UNIQUE_INFO_KEY][1] is False  # answered and cached, not an exception


def test_duplicate_and_empty_id_lists(corpus):
    _engine, Sess, _ = corpus
    with Sess() as s:
        assert _slices(s, [], None, 5) == []
        ids = [3, 3, 1, 2, 1]
        assert _slices(s, ids, None, 50) == _corpus_keywords_reference(s, [1, 2, 3], None, 50)
        assert _slices(s, ids, "term", 50) == _corpus_keywords_reference(s, [1, 2, 3], "term", 50)


@pytest.mark.parametrize("slice_size", [1, 7, 100])
def test_the_rows_do_not_depend_on_the_order_of_the_ids(corpus, monkeypatch, slice_size):
    """Row 545: the ids are read in ascending order; any order of the same set (and any repeats) gives the same rows."""
    monkeypatch.setattr(q, "CORPUS_KEYWORD_SLICE", slice_size)
    _engine, Sess, _ = corpus
    rng = random.Random(545)
    with Sess() as s:
        for kind in (None, "term", "entity"):
            base = rng.sample(range(1, ARTICLES + 1), 60)
            want = _slices(s, sorted(base), kind, 40)
            assert want == _corpus_keywords_reference(s, base, kind, 40)
            for _ in range(3):
                shuffled = base + rng.sample(base, 10)
                rng.shuffle(shuffled)
                assert _slices(s, shuffled, kind, 40) == want, kind
            assert _slices(s, list(reversed(base)), kind, 40) == want
