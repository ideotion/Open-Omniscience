"""Row 505: the analysis tabs resolve their article set as ids, never as 900 full rows.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``_resolve_corpus`` (``src/api/insights.py``) is the one resolver every Explore Overview call goes through. It called
``_query_articles(limit=cap)``, which loaded up to 900 FULL article rows, bodies decrypted, only to return their ids:
1,311 of 1,441 ms of an Overview keywords call at 1M (row 492's report, hot spot H3). ``ids_only=True`` returns the
page's ids without loading the rows. These tests pin that the ids, their order and the total are exactly what the
row-loading call gives, over every sort, the filters, the quarantine gate, a stand-in row and both the search and the
browse paths, and that the resolver no longer loads a row.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy.orm import sessionmaker

import src.api.main as main_mod
from src.api.insights import _resolve_corpus
from src.api.main import _query_articles
from src.api.search_filters import AdvancedSearch
from src.database.fts import ensure_fts
from src.database.models import Article, Base, Source
from src.database.stand_in import ARTICLE_REASON
from tests._app_engine import app_sqlite_engine

_WORDS = ["energy", "policy", "harbour", "election", "drought"]
_LANGS = ["en", "fr", "de", None]


@pytest.fixture()
def db(tmp_path):
    engine = app_sqlite_engine(tmp_path / "r505.db", future=True)
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    session = sessionmaker(bind=engine, future=True)()
    sources = [Source(name=n, domain=f"{n.lower()}.example") for n in ("Alpha", "beta", "Gamma")]
    session.add_all(sources)
    session.flush()
    base = datetime(2026, 1, 1)
    for i in range(1, 61):
        words = " ".join(_WORDS[j] for j in range(len(_WORDS)) if (i >> j) & 1) or "nothing here"
        session.add(
            Article(
                id=i,
                url=f"https://x.example/{i}",
                canonical_url=f"https://x.example/{i}",
                source_id=sources[i % 3].id,
                title=f"{'Zeta' if i % 4 == 0 else 'apple'} {i % 7}",  # ties on purpose
                content=f"{words} body {i}",
                hash=f"{i:064d}",
                language=_LANGS[i % 4],
                published_at=None
                if i % 11 == 0
                else base + timedelta(days=i % 9),  # ties and NULLs
                word_count=None if i % 13 == 0 else (i * 7) % 5,
                sentiment_score=None if i % 5 == 0 else ((i % 6) - 3) / 3,
                top_keyword_count=i % 3,
                quarantined=(True if i % 10 == 0 else (None if i % 17 == 0 else False)),
            )
        )
    # A stand-in: the place-holder a salvage copy writes at a lost id (quarantined, its own reason).
    session.add(
        Article(
            id=61,
            url="(lost articles 61)",
            canonical_url="(lost articles 61)",
            source_id=sources[0].id,
            content="energy policy",
            hash="(lost articles 61)",
            quarantined=True,
            quarantine_reason=ARTICLE_REASON,
        )
    )
    session.commit()
    yield session
    session.close()
    engine.dispose()


_SORTS = [None, "date", "source", "title", "language", "top_keyword", "words", "sentiment"]
_QUERIES = [None, "energy", "energy OR drought", "harb*", "policy NOT election", "nomatchanywhere"]


def _both(db, **kw):
    rows, total = _query_articles(db, **kw)
    ids, ids_total = _query_articles(db, ids_only=True, **kw)
    return [a.id for a in rows], total, ids, ids_total


@pytest.mark.parametrize("query", _QUERIES)
@pytest.mark.parametrize("sort_by", _SORTS)
@pytest.mark.parametrize("sort_dir", ["desc", "asc"])
def test_ids_only_gives_the_same_ids_in_the_same_order_and_the_same_total(
    db, query, sort_by, sort_dir
):
    for limit, offset in ((900, 0), (7, 3), (None, 0)):
        want, want_total, got, got_total = _both(
            db,
            query=query,
            source=None,
            start_date=None,
            end_date=None,
            language=None,
            tags=None,
            limit=limit,
            offset=offset,
            sort_by=sort_by,
            sort_dir=sort_dir,
            shared_only=True,
        )
        assert list(got) == want and got_total == want_total, (limit, offset)
        assert all(isinstance(i, int) for i in got)


@pytest.mark.parametrize("query", [None, "energy", "energy OR policy"])
@pytest.mark.parametrize(
    "filters",
    [
        {"language": "fr"},
        {"source": "beta"},
        {"start_date": "2026-01-03", "end_date": "2026-01-06"},
        {"tags": "world"},
    ],
)
def test_ids_only_matches_under_the_structured_filters(db, query, filters):
    kw = {
        "source": None,
        "start_date": None,
        "end_date": None,
        "language": None,
        "tags": None,
    } | filters
    want, want_total, got, got_total = _both(
        db, query=query, limit=900, offset=0, shared_only=True, **kw
    )
    assert got == want and got_total == want_total


@pytest.mark.parametrize("query", [None, "policy"])
def test_ids_only_matches_when_quarantined_items_are_included(db, query):
    adv = AdvancedSearch(include_quarantined=True)
    want, want_total, got, got_total = _both(
        db,
        query=query,
        source=None,
        start_date=None,
        end_date=None,
        language=None,
        tags=None,
        limit=900,
        offset=0,
        adv=adv,
        shared_only=True,
    )
    assert got == want and got_total == want_total
    assert any(i % 10 == 0 for i in got)  # the quarantined rows really are in this set


def test_the_default_set_still_leaves_quarantined_rows_and_the_stand_in_out(db):
    ids, total = _query_articles(
        db,
        query="energy",
        source=None,
        start_date=None,
        end_date=None,
        language=None,
        tags=None,
        limit=900,
        offset=0,
        shared_only=True,
        ids_only=True,
    )
    assert ids and 61 not in ids and not any(i % 10 == 0 for i in ids)
    assert 17 in ids  # 17 matches "energy" and its flag was never set (NULL): it is kept, as before
    assert total == len(ids)


@pytest.mark.parametrize("query", [None, "energy", "harb*"])
def test_resolve_corpus_reads_no_article_row_and_returns_what_it_returned_before(
    db, query, monkeypatch
):
    before_rows, before_total = _query_articles(
        db,
        query=query,
        source=None,
        start_date=None,
        end_date=None,
        language=None,
        tags=None,
        limit=900,
        offset=0,
        shared_only=True,
    )

    def _no_rows(*_a, **_k):
        raise AssertionError("the analysis set loaded full article rows")

    monkeypatch.setattr(main_mod, "_load_articles_in_order", _no_rows)
    ids, total = _resolve_corpus(
        db,
        None,
        query=query,
        source=None,
        start_date=None,
        end_date=None,
        language=None,
        tags=None,
        cap=900,
    )
    assert ids == [a.id for a in before_rows] and total == before_total
