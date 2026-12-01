"""Row 584: the omnibar's Wikipedia membership check reads source ids, then the covering source index, not article rows.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The check used to join each FTS hit to its source to ask "is this a Wikipedia edition?", which looked every hit up in
the articles table by rowid (up to 2,000 whole article rows, cold, per omnibar call). It now reads the Wikipedia source
ids from the sources table first and filters the hits on ``source_id`` and ``id``. These tests pin that the answer is
the old join's answer, hit for hit and in rank order, and that the new statements are the cheap ones.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime

import pytest
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from src.api import search_omni as SO
from src.database.models import Article, Base, Source
from tests._app_engine import app_sqlite_engine

_DOMAINS = [
    "en.wikipedia.org", "fr.wikipedia.org", "de.wikipedia.org",  # editions
    "notwikipedia.org",  # matches the LIKE pattern in both forms: the predicate is kept, not improved
    "example.com", "wikipedia.org.evil.test", "news.example",  # not editions
]


@pytest.fixture()
def db(monkeypatch):
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    rnd = random.Random(584)
    for i, dom in enumerate(_DOMAINS):
        s.add(Source(name=f"S{i}", domain=dom))
    s.commit()
    sids = [x.id for x in s.query(Source).order_by(Source.id)]
    for i in range(300):
        s.add(Article(url=f"https://x.test/{i}", canonical_url=f"https://x.test/{i}", source_id=rnd.choice(sids),
                      title=f"T{i}", content="c", hash=f"h{i:063d}", language="en",
                      published_at=datetime(2024, 3, 1, tzinfo=UTC)))
    s.commit()
    # the dump and lane sub-searches read their own files; they are not what this row changed
    monkeypatch.setattr(SO, "_dump_hits", lambda q: ([], False, False))
    monkeypatch.setattr(SO, "_lane_hits", lambda q: {"available": False, "items": [], "total": None})
    yield s
    s.close()


def _old_membership(db, window):
    """The join this row replaced, verbatim."""
    wiki_set = set()
    for i in range(0, len(window), 900):
        chunk = window[i : i + 900]
        for (aid,) in (
            db.query(Article.id)
            .join(Source, Article.source_id == Source.id)
            .filter(Article.id.in_(chunk), Source.domain.like(SO._WIKI_DOMAIN_LIKE))
            .all()
        ):
            wiki_set.add(aid)
    return [a for a in window if a in wiki_set]


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_the_wiki_hits_are_the_joins_hits_in_rank_order(db, seed):
    ids = [a.id for a in db.query(Article.id)]
    random.Random(seed).shuffle(ids)  # FTS rank order is not id order
    window = ids[: SO._WIKI_SCAN_CAP]
    expected = _old_membership(db, window)
    assert expected, "the fixture should hold Wikipedia hits"
    got = SO._wiki_group(db, "q", hits=(ids, "q", False))
    assert got["total"] == len(expected)
    assert [it["article_id"] for it in got["items"] if "article_id" in it] == expected[: SO._PER_GROUP]


def test_a_window_past_one_chunk_is_answered_whole(db):
    ids = [a.id for a in db.query(Article.id)] * 4  # 1,200 hits: two chunks of the 900 bound
    window = ids[: SO._WIKI_SCAN_CAP]
    got = SO._wiki_group(db, "q", hits=(ids, "q", False))
    assert got["total"] == len(_old_membership(db, window))


def _statements(db, fn):
    seen = []
    eng = db.get_bind()

    def _b(conn, cur, st, params, ctx, many):  # noqa: ANN001
        seen.append(st)

    event.listen(eng, "before_cursor_execute", _b)
    try:
        fn()
    finally:
        event.remove(eng, "before_cursor_execute", _b)
    return seen


def test_the_membership_reads_no_article_row_through_a_join(db):
    ids = [a.id for a in db.query(Article.id)]
    sts = _statements(db, lambda: SO._wiki_group(db, "q", hits=(ids, "q", False)))
    on_articles = [s for s in sts if "FROM articles" in s and "articles.id IN" in s]
    membership = [s for s in on_articles if "articles.source_id IN" in s]
    assert membership, sts
    assert all("JOIN sources" not in s for s in membership)


def test_no_wikipedia_source_means_no_article_is_read_for_membership(db):
    for src in db.query(Source).filter(Source.domain.like(SO._WIKI_DOMAIN_LIKE)).all():
        src.domain = f"plain{src.id}.example"
    db.commit()
    ids = [a.id for a in db.query(Article.id)]
    assert _old_membership(db, ids[: SO._WIKI_SCAN_CAP]) == []
    sts = _statements(db, lambda: SO._wiki_group(db, "q", hits=(ids, "q", False)))
    assert not [s for s in sts if "FROM articles" in s], sts  # nothing to ask the articles table
    got = SO._wiki_group(db, "q", hits=(ids, "q", False))
    assert not [it for it in got["items"] if "article_id" in it]
