"""Row 529: a batched re-index window writes its keyword counters once, before it commits.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The counters must come out EXACTLY as the article-by-article path writes them (and equal to the live GROUP BY), on the
happy path, when one article of a window fails and its batch-mates are redone one at a time, and when the window's own
counter write or commit fails.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import sessionmaker

from src.analytics import store
from src.analytics.extract import BaselineExtractor
from src.analytics.store import index_article, reindex_articles
from src.database.models import Article, Base, Keyword, KeywordMention, Source
from tests._app_engine import app_sqlite_engine
from tests.test_keyword_counters import assert_counters_match_join

_TEXTS = [
    "Trade policy and climate policy shaped the talks in Paris. Trade trade trade.",
    "The minister said the budget for climate research grows. Paris welcomed the budget.",
    "Election results in Berlin: the vote count shows growth for the trade party.",
    "Water prices and energy prices rose; the court heard the energy case in Madrid.",
    "Border talks and peace talks: the president met the minister about aid.",
    "A report on health and water: the city budget pays for the water plant.",
]


def _db():
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    s.add(Source(name="S", domain="x.test", country="fr"))
    s.commit()
    for i, text in enumerate(_TEXTS * 3):
        s.add(Article(url=f"https://x.test/{i}", canonical_url=f"https://x.test/{i}", source_id=1, title=f"T{i}",
                      content=f"{text} Item {i}.", hash=f"{i:064x}", country="fr", language="en",
                      published_at=datetime(2024, 3, 1, tzinfo=UTC), created_at=datetime.now(UTC)))
    s.commit()
    return s


def _ids(s) -> list[int]:
    return [a.id for a in s.query(Article).order_by(Article.id)]


def _counters(s) -> dict[str, tuple[int, int]]:
    s.expire_all()
    return {k.normalized_term: (k.mention_count, k.article_count) for k in s.query(Keyword)}


def _mentions(s) -> list[tuple]:
    return sorted(
        (m.article_id, s.get(Keyword, m.keyword_id).normalized_term, m.count)
        for m in s.query(KeywordMention)
    )


def _reference() -> tuple[dict, list]:
    """The article-by-article result: one commit per article, each article's counters written as it is indexed."""
    s = _db()
    reindex_articles(s, extractor=BaselineExtractor(), article_ids=_ids(s), commit_batch=1, workers=1)
    return _counters(s), _mentions(s)


@pytest.fixture(scope="module")
def reference():
    return _reference()


def test_a_batched_window_writes_the_same_counters_as_article_by_article(reference, monkeypatch):
    writes: list[int] = []
    real = store._write_staged_counter_deltas
    monkeypatch.setattr(store, "_write_staged_counter_deltas", lambda s, st: writes.append(real(s, st)) or writes[-1])
    s = _db()
    out = reindex_articles(s, extractor=BaselineExtractor(), article_ids=_ids(s), commit_batch=7, workers=1)
    assert out["reindexed"] == len(_TEXTS) * 3 and out["failed"] == 0
    assert len(writes) == 3 and all(writes)  # 18 articles in windows of 7: three counter writes, one per commit
    assert (_counters(s), _mentions(s)) == reference
    assert_counters_match_join(s)
    # A second pass over the same articles changes nothing (the net delta is zero).
    reindex_articles(s, extractor=BaselineExtractor(), article_ids=_ids(s), commit_batch=7, workers=1)
    assert (_counters(s), _mentions(s)) == reference


def test_an_article_that_fails_mid_window_leaves_its_batch_mates_counted_once(reference, monkeypatch):
    """The window's staged counters roll away with it, and the per-article redo writes each survivor's own: nothing is
    counted twice and nothing is lost. The failing article is counted as failed and is not redone; the test indexes it
    alone afterwards."""
    s = _db()
    ids = _ids(s)
    real = store.index_article
    calls = {"n": 0}

    def flaky(session, article, **kw):
        if article.id == ids[4] and kw.get("staged_counters") is not None and calls["n"] == 0:
            calls["n"] += 1
            real(session, article, **kw)  # stages its deltas, then the window fails
            raise RuntimeError("boom")
        return real(session, article, **kw)

    monkeypatch.setattr(store, "index_article", flaky)
    out = reindex_articles(s, extractor=BaselineExtractor(), article_ids=ids, commit_batch=7, workers=1)
    assert calls["n"] == 1 and out["failed"] == 1
    # The failed article itself was not redone (it failed); index it alone, then the whole set equals the reference.
    monkeypatch.setattr(store, "index_article", real)
    index_article(s, s.get(Article, ids[4]), extractor=BaselineExtractor())
    assert (_counters(s), _mentions(s)) == reference
    assert_counters_match_join(s)


def test_a_window_whose_counter_write_fails_is_redone_article_by_article(reference, monkeypatch):
    s = _db()

    def broken(session, staged):
        raise RuntimeError("counter write failed")

    monkeypatch.setattr(store, "_write_staged_counter_deltas", broken)
    out = reindex_articles(s, extractor=BaselineExtractor(), article_ids=_ids(s), commit_batch=7, workers=1)
    assert out["reindexed"] == len(_TEXTS) * 3 and out["failed"] == 0
    assert (_counters(s), _mentions(s)) == reference
    assert_counters_match_join(s)


def test_the_counter_write_reads_no_attribute_of_an_expired_held_keyword():
    """After a commit every held keyword is expired; deciding which to expire from ``obj.id`` would refresh each one
    with a SELECT, and raise on a row deleted since. The identity key decides instead: no SELECT, no error."""
    from sqlalchemy import event

    s = _db()
    index_article(s, s.query(Article).first(), extractor=BaselineExtractor())
    held = s.query(Keyword).order_by(Keyword.id).all()
    gone_id, kept_id = held[0].id, held[1].id
    s.query(Keyword).filter(Keyword.id == gone_id).delete(synchronize_session=False)
    s.commit()  # expires everything this session holds, the deleted row's object included
    selects: list[str] = []
    conn = s.connection()
    event.listen(conn, "before_cursor_execute", lambda *a: selects.append(a[2]) if a[2].lstrip().upper().startswith("SELECT") else None)
    store._write_staged_counter_deltas(s, {kept_id: [2, 1], gone_id: [1, 1]})
    assert selects == []
    s.commit()
    s.expire_all()
    assert s.get(Keyword, kept_id) is not None and s.get(Keyword, gone_id) is None


def test_past_the_staging_cap_the_deltas_are_written_early_and_still_add_up(reference, monkeypatch):
    """A tiny cap forces early writes inside each batch: the counters still equal the article-by-article ones."""
    monkeypatch.setattr(store, "STAGED_COUNTER_CAP", 3)
    writes = {"n": 0, "max": 0}
    real = store._write_staged_counter_deltas

    def counting(session, staged):
        writes["n"] += 1
        writes["max"] = max(writes["max"], len(staged))
        return real(session, staged)

    monkeypatch.setattr(store, "_write_staged_counter_deltas", counting)
    s = _db()
    out = reindex_articles(s, extractor=BaselineExtractor(), article_ids=_ids(s), commit_batch=7, workers=1)
    assert out["failed"] == 0 and writes["n"] > 3  # more writes than the three batch commits
    assert (_counters(s), _mentions(s)) == reference
    assert_counters_match_join(s)


def test_deferred_counters_stage_nothing(monkeypatch):
    """An exclusive drain that defers the counters (R22) neither stages nor writes them."""
    staged: list = []
    monkeypatch.setattr(store, "_stage_keyword_counter_deltas", lambda *a: staged.append(a))
    s = _db()
    a = s.query(Article).first()
    index_article(s, a, extractor=BaselineExtractor(), commit=False, maintain_counters=False, staged_counters={})
    assert staged == []


def test_the_window_sum_is_the_per_article_arithmetic():
    staged: dict[int, list[int]] = {}
    store._stage_keyword_counter_deltas(staged, {1: 2, 2: 1}, {1: 3, 3: 4})  # 1 changes, 2 leaves, 3 arrives
    store._stage_keyword_counter_deltas(staged, {}, {1: 1, 3: 1})
    store._stage_keyword_counter_deltas(staged, {4: 1}, {4: 1})  # no change: not staged
    assert staged == {1: [2, 1], 2: [-1, -1], 3: [5, 2]}


def test_articles_with_no_mention_row_skip_their_read_and_the_others_read(reference, monkeypatch):
    """Row 529 (a): asked once per batch inside its hold, an article with no mention row skips its own read; an article that
    has rows (a re-index) reads them, and the result is the reference either way."""
    reads: list[int] = []
    real = store._read_mention_rows
    monkeypatch.setattr(store, "_read_mention_rows", lambda s, aid: reads.append(aid) or real(s, aid))
    s = _db()
    ids = _ids(s)
    for aid in ids[:5]:  # five already indexed, the rest new
        index_article(s, s.get(Article, aid), extractor=BaselineExtractor())
    reads.clear()
    reindex_articles(s, extractor=BaselineExtractor(), article_ids=ids, commit_batch=7, workers=1)
    assert reads == ids[:5]
    assert (_counters(s), _mentions(s)) == reference
    assert_counters_match_join(s)
    reads.clear()
    reindex_articles(s, extractor=BaselineExtractor(), article_ids=ids, commit_batch=7, workers=1)
    assert reads == ids  # every article has rows now
    assert (_counters(s), _mentions(s)) == reference


def test_an_article_listed_twice_in_one_batch_reads_its_rows_the_second_time(reference, monkeypatch):
    reads: list[int] = []
    real = store._read_mention_rows
    monkeypatch.setattr(store, "_read_mention_rows", lambda s, aid: reads.append(aid) or real(s, aid))
    s = _db()
    ids = _ids(s)
    out = reindex_articles(s, extractor=BaselineExtractor(), article_ids=[ids[0], ids[0], *ids[1:]], commit_batch=7,
                           workers=1)
    assert out["failed"] == 0 and reads == [ids[0]]
    assert (_counters(s), _mentions(s)) == reference
