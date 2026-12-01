"""Row 578: the term mind map's co-occurrence read, without the work that changes nothing.

Lane F's healed 300k-article store profiled the two-hop term mind map at about 1.5-1.9 s a term (row 577). Three costs
inside ``associations()`` do not shape the answer:

* the co-occurrence ``count(DISTINCT article_id)`` per keyword. ``ix_mention_keyword_article`` is UNIQUE on
  (keyword_id, article_id), so grouped by keyword it equals ``count(*)``, and the DISTINCT built a second B-tree
  (28% of the statement on a 20k store);
* a whole ``Keyword`` entity per co-occurring keyword, where the loop reads six columns (12% at 300k);
* the keyword-filter settings and stoplist, read again on every call of a request that makes up to nine.

The answer is unchanged. A 40-term digest of associations (plain, grouped, windowed), the layered graph and the hover
matched on a 20k store, and the tests below pin the three shapes plus the constraint the first one stands on.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, func
from sqlalchemy.orm import sessionmaker

from src.analytics import queries as q
from src.analytics.extract import BaselineExtractor
from src.analytics.store import index_article
from src.database.models import Article, Base, Keyword, KeywordMention, Source
from tests._app_engine import app_sqlite_engine

_TEXTS = [
    "The Senate debated sanctions on Russia over the federal budget crisis.",
    "Russia responded to the sanctions while the budget debate continued.",
    "Sanctions and the budget dominated the Senate session on Russia.",
    "Climate policy entered the budget debate in the Senate.",
    "The Senate budget vote followed weeks of sanctions talks with Russia.",
]


@pytest.fixture()
def db():
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    s.add(Source(name="S", domain="x.test", country="fr"))
    s.commit()
    ex = BaselineExtractor()
    for i, t in enumerate(_TEXTS):
        a = Article(url=f"https://x.test/{i}", canonical_url=f"https://x.test/{i}", source_id=1, title="T", content=t,
                    hash=f"h{i}", language="en", published_at=datetime(2024, 3, 1, tzinfo=UTC), created_at=datetime.now(UTC))
        s.add(a)
        s.commit()
        index_article(s, a, extractor=ex)
    yield s
    s.close()
    engine.dispose()


def test_the_mention_table_declares_one_row_per_keyword_and_article():
    """The constraint ``count(*)`` stands on. If it is ever relaxed, the co-occurrence count must go back to DISTINCT."""
    uniq = [ix for ix in KeywordMention.__table__.indexes if ix.unique]
    assert any([c.name for c in ix.columns] == ["keyword_id", "article_id"] for ix in uniq), uniq
    from src.analytics.bulk_build import droppable_indexes

    assert "ix_mention_keyword_article" not in droppable_indexes(), "the bulk window must never drop the constraint"


def _statements(db):
    seen: list[str] = []
    conn = db.connection()

    def hook(c, cur, st, params, ctx, many):  # noqa: ANN001
        seen.append(st)

    event.listen(conn, "before_cursor_execute", hook)
    return seen, lambda: event.remove(conn, "before_cursor_execute", hook)


@pytest.mark.parametrize("days", [None, 3650])
def test_the_co_occurrence_reads_count_rows_not_distinct_articles(db, days):
    seen, stop = _statements(db)
    try:
        res = q.associations(db, "sanctions", days=days)
    finally:
        stop()
    assert res["pairs"]
    grouped = [st for st in seen if "keyword_mentions_all" in st and "GROUP BY keyword_mentions_all.keyword_id" in st]
    assert grouped, seen
    assert not [st for st in grouped if "distinct" in st.lower()], "a grouped co-occurrence read still counts DISTINCT"


@pytest.mark.parametrize("days", [None, 3650])
def test_the_counts_are_the_distinct_article_counts(db, days):
    """``cooccur`` is the number of distinct shared articles, recomputed the old way."""
    res = q.associations(db, "sanctions", days=days)
    seed = db.query(Keyword).filter_by(normalized_term=res["resolved"]["normalized"]).one()
    seed_articles = {a for (a,) in db.query(KeywordMention.article_id).filter(KeywordMention.keyword_id == seed.id)}
    for p in res["pairs"]:
        kid = db.query(Keyword.id).filter_by(normalized_term=p["normalized"]).scalar()
        live = db.query(func.count(func.distinct(KeywordMention.article_id))).filter(
            KeywordMention.keyword_id == kid, KeywordMention.article_id.in_(seed_articles)).scalar()
        assert p["cooccur"] == live, p
        assert p["pmi"] == round(math.log2((p["cooccur"] * res["corpus_articles"]) / (res["n_articles_with_term"] * p["n_b"])), 3)


def test_no_keyword_entity_is_loaded_for_a_neighbour(db):
    loaded: set[str] = set()

    def on_load(target, ctx):  # noqa: ANN001
        loaded.add(target.normalized_term)

    db.expunge_all()
    event.listen(Keyword, "load", on_load)
    try:
        res = q.associations(db, "sanctions")
    finally:
        event.remove(Keyword, "load", on_load)
    assert res["pairs"]
    neighbours = {p["normalized"] for p in res["pairs"]}
    assert not (loaded & neighbours), f"Keyword entities loaded for neighbours: {sorted(loaded & neighbours)}"


def test_the_term_graph_reads_the_filter_settings_once(db, monkeypatch):
    import src.analytics.filters as F

    calls = {"n": 0}
    real = F.hidden_set

    def counting():
        calls["n"] += 1
        return real()

    monkeypatch.setattr(F, "hidden_set", counting)
    g = q.layered_graph(db, level="keyword", term="sanctions", hops=2)
    assert len(g["nodes"]) > 2, "the fixture gives a two-hop graph"
    assert calls["n"] == 1, f"hidden_set read {calls['n']} times for one graph"
