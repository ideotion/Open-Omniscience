"""Row 543 (R877): the PMI denominator is reused only while nothing it reads can have changed.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``associations()`` counted the distinct articles of the whole mention table on every call (3.0 s at 87M rows). The same query
now runs once and its answer is reused (src/analytics/pmi_total.py). These pin that a reuse happens, and that every committed
write that changes the count (an article indexed, deleted, quarantined, queued for screening), a lock or unlock, a library swap,
another engine, an open transaction, a thread holding the gate and a disabled gate each give a fresh count, equal to the live
one.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import event, func, text
from sqlalchemy.orm import sessionmaker

from src.analytics import pmi_total
from src.analytics import queries as q
from src.analytics.extract import BaselineExtractor
from src.analytics.store import index_article
from src.database.models import Article, Base, KeywordMention, Source
from tests._app_engine import app_sqlite_engine

TEXTS = [
    "The Senate debated sanctions on Russia over the federal budget crisis.",
    "Russia responded to the sanctions while the budget debate continued.",
    "Sanctions and the budget dominated the Senate session on Russia.",
]


def _engine(tmp_path, name="c.db"):
    engine = app_sqlite_engine(tmp_path / name, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return engine


def _add(s, i, text_="Climate policy entered the budget debate in the Senate."):
    a = Article(
        url=f"https://x.test/{i}", canonical_url=f"https://x.test/{i}", source_id=1, title="T", content=text_,
        hash=f"h{i}", language="en", published_at=datetime(2024, 3, 1, tzinfo=UTC), created_at=datetime.now(UTC),
    )
    s.add(a)
    s.commit()
    index_article(s, a, extractor=BaselineExtractor())
    s.commit()
    return a


@pytest.fixture()
def corpus(tmp_path):
    pmi_total.forget()
    engine = _engine(tmp_path)
    Session = sessionmaker(bind=engine, future=True)
    s = Session()
    s.add(Source(name="S", domain="x.test", country="fr"))
    s.commit()
    for i, t in enumerate(TEXTS):
        _add(s, i, t)
    s.close()
    counts: list[str] = []

    def _count(conn, cursor, statement, parameters, context, executemany):
        # The denominator alone: the distinct-article count over the mention table that names no keyword.
        low = statement.lower()
        if low.startswith("select count(distinct(keyword_mentions_all.article_id))") and "keyword_id" not in low:
            counts.append(statement)

    event.listen(engine, "before_cursor_execute", _count)
    yield engine, Session, counts
    event.remove(engine, "before_cursor_execute", _count)
    engine.dispose()
    pmi_total.forget()


def _live(s) -> int:
    return int(s.query(func.count(func.distinct(KeywordMention.article_id))).scalar() or 0)


def _total(Session) -> int:
    with Session() as s:
        return pmi_total.corpus_article_total(s)


def test_a_second_call_reuses_the_count(corpus):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    assert _total(Session) == 3
    assert len(counts) == 1, "the second call counted again"


def test_associations_reads_the_reused_count_and_says_the_live_one(corpus):
    engine, Session, counts = corpus
    with Session() as s:
        first = q.associations(s, "sanctions", min_cooccur=1)
        second = q.associations(s, "sanctions", min_cooccur=1)
        assert first == second
        assert first["corpus_articles"] == _live(s) == 3
    assert len(counts) == 1


def test_an_indexed_article_between_two_calls_changes_the_answer(corpus):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    with Session() as s:
        _add(s, 10)
    assert _total(Session) == 4
    with Session() as s:
        assert _live(s) == 4


def test_a_deleted_article_between_two_calls_changes_the_answer(corpus):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    with Session() as s:
        s.execute(text("DELETE FROM keyword_mentions WHERE article_id = 1"))
        s.commit()
    assert _total(Session) == 2


def test_a_quarantine_between_two_calls_changes_the_answer(corpus):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    with Session() as s:
        s.execute(text("UPDATE articles SET quarantined = 1 WHERE id = 2"))
        s.commit()
    assert _total(Session) == 2


def test_an_article_queued_for_screening_changes_the_answer(corpus):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    with Session() as s:
        s.execute(text("INSERT INTO screening_pending (article_id) VALUES (3)"))
        s.commit()
    assert _total(Session) == 2


def test_a_write_through_the_engine_without_a_session_changes_the_answer(corpus):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM keyword_mentions WHERE article_id = 3"))
    assert _total(Session) == 2


def test_a_disposal_drops_the_kept_count(corpus, monkeypatch):
    engine, Session, counts = corpus
    _total(Session)
    from src.database import session as app_session

    monkeypatch.setattr(app_session.engine, "dispose", lambda *a, **k: None)
    monkeypatch.setattr(app_session, "_close_segments", lambda: None)
    app_session.dispose_engine()
    _total(Session)
    assert len(counts) == 2


def test_a_library_swap_drops_the_kept_count(corpus, monkeypatch):
    engine, Session, counts = corpus
    from src.database import library_generation

    _total(Session)
    now = library_generation.current()
    monkeypatch.setattr(library_generation, "current", lambda: now + 1)
    _total(Session)
    assert len(counts) == 2


def test_another_engine_never_reads_this_engines_count(corpus, tmp_path):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    other = _engine(tmp_path, "other.db")
    try:
        with sessionmaker(bind=other, future=True)() as s:
            assert pmi_total.corpus_article_total(s) == 0
    finally:
        other.dispose()


def test_inside_an_open_transaction_it_counts_and_keeps_nothing(corpus):
    engine, Session, counts = corpus
    with Session() as s:
        s.execute(text("UPDATE sources SET country = 'de' WHERE id = 1"))  # a DML opens the driver's transaction
        assert pmi_total.corpus_article_total(s) == 3
        s.rollback()
    assert pmi_total._CACHE == {}
    assert len(counts) == 1


def test_a_thread_holding_the_gate_counts_afresh(corpus):
    engine, Session, counts = corpus
    from src.database.writer import write_lock

    _total(Session)
    with write_lock():
        _total(Session)
        _total(Session)
    assert len(counts) == 3


def test_a_disabled_gate_never_reuses(corpus, monkeypatch):
    engine, Session, counts = corpus
    monkeypatch.setenv("OO_WRITE_GATE", "0")
    _total(Session)
    _total(Session)
    assert len(counts) == 2


def test_a_date_window_is_kept_apart_from_the_corpus_wide_count(corpus):
    engine, Session, counts = corpus
    with Session() as s:
        assert pmi_total.corpus_article_total(s) == 3
        assert pmi_total.corpus_article_total(s, "2030-01-01", None) == 0
        assert pmi_total.corpus_article_total(s, "2030-01-01", None) == 0
        assert pmi_total.corpus_article_total(s) == 3
    assert len(counts) == 2


def test_the_end_of_a_gate_hold_moves_the_stamp():
    from src.database.writer import write_lock

    before = pmi_total._stamp()
    with write_lock():
        assert pmi_total._stamp() == before  # a hold that has not ended moves nothing yet
    assert pmi_total._stamp()[0] == before[0] + 1
