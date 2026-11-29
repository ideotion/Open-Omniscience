"""Advanced-search sort by metadata (brief §2.D — "important", thinner corpus creation).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Orders articles by a chosen METADATA field (date|source|title|language) in both the
browse (no-query) and FTS (text-query) paths — an honest metadata ordering, never a
relevance/quality score. ``src.api.main`` needs the crypto extra, so these run in CI.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import sessionmaker

try:
    from src.api.main import _query_articles  # noqa: E402

    _HAVE_MAIN = True
except BaseException:  # noqa: BLE001  # pragma: no cover - crypto extra/native ext absent in the bare sandbox
    _HAVE_MAIN = False

from src.database.models import Article, Base, Source  # noqa: E402
from tests._app_engine import app_sqlite_engine

pytestmark = pytest.mark.skipif(not _HAVE_MAIN, reason="src.api.main needs the crypto extra (runs in CI)")


@pytest.fixture()
def db():
    engine = app_sqlite_engine(
        ":memory:", future=True, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    srcs = {
        "Zeta": Source(name="Zeta", domain="z.test"),
        "Alpha": Source(name="Alpha", domain="a.test"),
        "Mid": Source(name="Mid", domain="m.test"),
    }
    s.add_all(srcs.values())
    s.commit()
    rows = [
        ("Banana", "fr", "Zeta", "2024-01-01"),
        ("apple", "en", "Alpha", "2024-03-01"),
        ("Cherry", "de", "Mid", "2024-02-01"),
    ]
    for i, (title, lang, src, when) in enumerate(rows):
        s.add(
            Article(
                url=f"https://x.test/{i}",
                canonical_url=f"https://x.test/{i}",
                source_id=srcs[src].id,
                title=title,
                content="shared news content for the corpus",
                hash=f"h{i}".ljust(64, "0"),
                language=lang,
                published_at=datetime.fromisoformat(when).replace(tzinfo=UTC),
            )
        )
    s.commit()
    return s


def _titles(db, **kw):
    rows, _ = _query_articles(
        db, query=kw.pop("query", None), source=None, start_date=None, end_date=None,
        language=None, tags=None, limit=100, offset=0, **kw,
    )
    return [a.title for a in rows]


def test_browse_sort_by_title(db):
    assert _titles(db, sort_by="title", sort_dir="asc") == ["apple", "Banana", "Cherry"]
    assert _titles(db, sort_by="title", sort_dir="desc") == ["Cherry", "Banana", "apple"]


def test_browse_sort_by_date(db):
    assert _titles(db, sort_by="date", sort_dir="asc") == ["Banana", "Cherry", "apple"]
    # default direction is desc
    assert _titles(db, sort_by="date") == ["apple", "Cherry", "Banana"]


def test_browse_sort_by_source_and_language(db):
    assert _titles(db, sort_by="source", sort_dir="asc") == ["apple", "Cherry", "Banana"]  # Alpha,Mid,Zeta
    assert _titles(db, sort_by="language", sort_dir="asc") == ["Cherry", "apple", "Banana"]  # de,en,fr


def test_default_browse_is_recency(db):
    # No sort_by -> newest first (the prior behaviour, unchanged).
    assert _titles(db) == ["apple", "Cherry", "Banana"]


def test_fts_path_sort_overrides_relevance(db):
    from src.database.fts import ensure_fts

    ensure_fts(db.get_bind())
    db.execute(__import__("sqlalchemy").text("INSERT INTO article_fts(article_fts) VALUES ('rebuild')"))
    db.commit()
    # A text query normally orders by relevance; sort_by reorders by metadata.
    assert _titles(db, query="news", sort_by="title", sort_dir="asc") == ["apple", "Banana", "Cherry"]


def test_fts_path_sorts_by_source_both_ways(db):
    """Row 471: a text search sorted by source follows the source name, as browse does."""
    from src.database.fts import ensure_fts

    ensure_fts(db.get_bind())
    db.execute(__import__("sqlalchemy").text("INSERT INTO article_fts(article_fts) VALUES ('rebuild')"))
    db.commit()
    assert _titles(db, query="news", sort_by="source", sort_dir="asc") == ["apple", "Cherry", "Banana"]  # Alpha,Mid,Zeta
    assert _titles(db, query="news", sort_by="source", sort_dir="desc") == ["Banana", "Cherry", "apple"]
    assert _titles(db, query="news", sort_by="source", sort_dir="asc") == _titles(db, sort_by="source", sort_dir="asc")


def _add_alpha_twins(db):
    """Two more Alpha articles, so a source sort has ties to order."""
    alpha = db.query(Source).filter_by(name="Alpha").one()
    for i, title in ((10, "Delta"), (11, "Echo")):
        db.add(
            Article(
                url=f"https://x.test/{i}", canonical_url=f"https://x.test/{i}", source_id=alpha.id,
                title=title, content="shared news content for the corpus", hash=f"t{i}".ljust(64, "0"),
                language="en", published_at=datetime(2024, 1, 15, tzinfo=UTC),
            )
        )
    db.commit()


def _fts(db):
    from src.database.fts import ensure_fts

    ensure_fts(db.get_bind())
    db.execute(__import__("sqlalchemy").text("INSERT INTO article_fts(article_fts) VALUES ('rebuild')"))
    db.commit()


def test_fts_path_orders_ties_as_browse_does(db):
    """Row 480: a text search sorted by a column with ties orders the tied articles newest id
    first, as browse does, in both directions -- the same list, page for page."""
    _add_alpha_twins(db)
    _fts(db)
    for direction in ("asc", "desc"):
        for col in ("source", "language"):
            browse = _titles(db, sort_by=col, sort_dir=direction)
            assert _titles(db, query="news", sort_by=col, sort_dir=direction) == browse, (col, direction)
    # Alpha's three articles, newest id first inside the tie.
    assert _titles(db, query="news", sort_by="source", sort_dir="asc")[:3] == ["Echo", "Delta", "apple"]


def test_keyword_count_ties_are_newest_id_first(db):
    """Row 480: the keyword-count sort breaks ties the same way (no mentions: every count ties)."""
    _add_alpha_twins(db)
    _fts(db)
    rows, _ = _query_articles(
        db, query="news", source=None, start_date=None, end_date=None, language=None, tags=None,
        limit=100, offset=0, sort_by="keyword_count", sort_dir="desc", keyword_id=999_999,
    )
    ids = [a.id for a in rows]
    assert ids == sorted(ids, reverse=True)


_MIXED_NAMES = [None, "", "apple", "Apple", "APPLE", "Élan", "élan", "Zeta", "zeta", "ß", "SS", "ss",
                "日本", "Ωmega", "ωmega", "Ñandú", "naive", "Naïve", "Ä", "a", "b"]


def test_search_and_browse_agree_on_every_column_with_mixed_values():
    """Row 486: for every sortable column and both directions, a text search lists the same
    articles in the same order as a browse -- NULL as its own group (below every value), ""
    distinct from NULL, ASCII-only folding as COLLATE NOCASE does, non-Latin names by code
    point, and ties newest id first. Values are spread over ids by a seeded shuffle so that
    neither id order nor insertion order can stand in for the sort."""
    import random

    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    names = [n for n in _MIXED_NAMES if n]  # Source.name is NOT NULL
    srcs = [Source(name=n, domain=f"d{i}.test") for i, n in enumerate(names)]
    s.add_all(srcs)
    s.commit()
    rng = random.Random(486)
    langs = [None, "", "en", "EN", "fr", "zh", "ar"]
    rows = []
    for i in range(3 * len(_MIXED_NAMES)):
        rows.append({
            "title": _MIXED_NAMES[i % len(_MIXED_NAMES)],
            "source": srcs[rng.randrange(len(srcs))],
            "language": langs[rng.randrange(len(langs))],
            "word_count": rng.choice([None, 0, 5, 5, 100]),
            "sentiment_score": rng.choice([None, -0.5, 0.0, 0.0, 0.7]),
            "top_keyword_count": rng.choice([None, 0, 1, 1, 3]),
            "published_at": rng.choice([None, datetime(2024, 1, 1), datetime(2024, 1, 1), datetime(2025, 6, 1)]),
        })
    rng.shuffle(rows)
    for i, r in enumerate(rows):
        s.add(Article(
            url=f"https://m.test/{i}", canonical_url=f"https://m.test/{i}", source_id=r["source"].id,
            title=r["title"], content="shared news content for the corpus", hash=f"{i:064d}",
            language=r["language"], word_count=r["word_count"], sentiment_score=r["sentiment_score"],
            top_keyword_count=r["top_keyword_count"], published_at=r["published_at"],
        ))
    s.commit()
    _fts(s)

    def ids(**kw):
        got, _ = _query_articles(
            s, query=kw.pop("query", None), source=None, start_date=None, end_date=None,
            language=None, tags=None, limit=None, offset=0, **kw,
        )
        return [a.id for a in got]

    every = ids(query="news")
    assert len(every) == len(rows)
    for col in ("title", "source", "language", "date", "words", "sentiment", "top_keyword"):
        for direction in ("asc", "desc"):
            assert ids(query="news", sort_by=col, sort_dir=direction) == ids(
                sort_by=col, sort_dir=direction
            ), (col, direction)
