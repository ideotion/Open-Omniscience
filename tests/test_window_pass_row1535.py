"""One pass over the last weeks' mentions answers what five pages each read for themselves (row 1535).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

SAME ANSWER is the whole contract: each page runs twice on random libraries, once counting for itself and once on the pass's
counts, and the two answers must be equal in full, order included. The libraries hold what each page leaves out or treats
apart: a page judged not an article, a mention kept for a lost article, two feeds of one site, a mention with no source, a
day after today, a word the settings hide, and areas with no name.
"""

from __future__ import annotations

import random
import sys
from datetime import UTC, date, datetime, timedelta

import pytest
import sqlalchemy as sa

from src.analytics import window_pass
from src.analytics.concentration import find_buried_topics, find_flooded_topics
from src.analytics.emergence import find_manufactured_emergence
from src.analytics.queries import map_data
from src.analytics.story_propagation import find_story_propagation
from src.analytics.window_pass import Stopped, Windows, read_window
from src.database.stand_in import ARTICLE_HASH_PREFIX, ARTICLE_REASON
from tests.test_concentration_bounded_reads import (  # noqa: F401 - the fixture and the libraries
    _random_corpus,
    db,
)

TODAY = date.today()

# Floors low enough for every page to have something to say on a small library.
LOW = Windows(
    bury_min_articles=4, bury_min_sources=2, bury_max_topics=40, emergence_min_recent=2, flood_min_recent=2,
    propagation_min_sources=2, propagation_max_terms=70, map_top=3,
)


@pytest.fixture(autouse=True)
def _today_is_now(monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "TODAY", date.today())
    monkeypatch.setattr(sys.modules["tests.test_concentration_bounded_reads"], "TODAY", date.today())


def _library(s, seed: int) -> None:
    _random_corpus(s, seed)
    rng = random.Random(seed + 1000)
    places = [("fr", "Paris"), ("fr", "Lyon"), ("us", "Paris"), ("us", None), ("de", "Berlin"), (None, "Atlantis"), (None, None)]
    ids = [r[0] for r in s.execute(sa.text("SELECT id FROM articles"))]
    for aid in ids:
        country, city = rng.choice(places)
        s.execute(sa.text("UPDATE keyword_mentions SET country=:c, city=:t WHERE article_id=:a"), {"c": country, "t": city, "a": aid})
    for aid in rng.sample(ids, 60):
        s.execute(sa.text("UPDATE articles SET quarantined=1 WHERE id=:a"), {"a": aid})
    for aid in rng.sample(ids, 60):
        s.execute(sa.text("UPDATE articles SET hash=:h, quarantine_reason=:r WHERE id=:a"),
                  {"h": f"{ARTICLE_HASH_PREFIX}{aid}", "r": ARTICLE_REASON, "a": aid})
    for aid in rng.sample(ids, 25):
        s.execute(sa.text("UPDATE keyword_mentions SET source_id=NULL WHERE article_id=:a"), {"a": aid})
    for aid in rng.sample(ids, 25):
        s.execute(sa.text("UPDATE keyword_mentions SET observed_on=:d WHERE article_id=:a"),
                  {"d": (TODAY + timedelta(days=rng.randint(1, 9))).isoformat(), "a": aid})
    for kid in range(1, 6):  # among the commonest words: one the settings hide
        if kid % 2:
            s.execute(sa.text("UPDATE keywords SET normalized_term=:t WHERE id=:k"), {"t": str(1000 + kid), "k": kid})
    # An article's mentions carry the day of its own date ...
    s.execute(sa.text("UPDATE articles SET created_at='2020-01-01 00:00:00', published_at="
                      "(SELECT observed_on || ' 23:59:00' FROM keyword_mentions m WHERE m.article_id=articles.id LIMIT 1)"))
    # ... or, when it had none, of its first storing: a restore can fill the date in later without analysing it again.
    for aid in rng.sample(ids, 200):
        s.execute(sa.text("UPDATE articles SET created_at=published_at, published_at='2019-05-05 00:00:00' WHERE id=:a"), {"a": aid})
    s.execute(sa.text("UPDATE sources SET domain='s1.test', feed_key=id, outlet_id=1 WHERE id IN (1, 2, 3)"))
    s.commit()


def _answers(s, t=None) -> dict:
    # the windows are each page's own defaults; only the floors differ, for a small library
    return {
        "bury": find_buried_topics(s, min_source_articles=5, min_corpus_articles=4, min_corpus_sources=2, min_corpus_share=0.005,
                                   z_min=0.2, fdr_q=0.9, max_topics=40, max_items=10_000, tallies=t),
        "flood": find_flooded_topics(s, min_recent_articles=3, min_prior_articles=3, min_share=0.1, z_min=0.3, min_recent_count=2,
                                     max_items=10_000, tallies=t),
        "emergence": find_manufactured_emergence(s, min_recent_articles=2, min_sources=2, max_items=10_000, tallies=t),
        "propagation": find_story_propagation(s, min_sources=2, max_terms=70, max_items=10_000, tallies=t),
        "map": map_data(s, days=30, top_per_area=3, tallies=t),
    }


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("at_once", [300, 1_000_000])
def test_every_page_says_the_same_from_the_pass(db, monkeypatch, seed, at_once):  # noqa: F811
    monkeypatch.setattr(window_pass, "ROWS_AT_ONCE", at_once)
    monkeypatch.setattr(window_pass, "RANGES_AT_ONCE", 3)
    monkeypatch.setattr(window_pass, "ARTICLES_AT_ONCE", 97)
    _library(db, seed)
    if seed % 2:  # the form of every library the app creates now; the one above is an older library's
        for two, three in (("fr", "FRA"), ("us", "USA"), ("de", "DEU")):
            db.execute(sa.text("UPDATE keyword_mentions SET country=:n WHERE country=:o"), {"n": three, "o": two})
        db.commit()
    own = _answers(db)
    assert {c["code"] for c in own["map"]["countries"]} == {"de", "fr", "us"}
    # ... and every page had something to compare, or an equality would prove nothing
    assert own["bury"]["items"] and own["flood"]["items"] and own["emergence"]["items"] and own["propagation"]["items"]
    assert len(own["map"]["countries"]) == 3 and len(own["map"]["cities"]) == 5
    passed = _answers(db, read_window(db, windows=LOW))
    for page, answer in own.items():
        assert passed[page] == answer, page


def test_counts_of_another_window_or_floor_are_refused(db):  # noqa: F811
    _library(db, 1)
    t = read_window(db)
    find_buried_topics(db, tallies=t)
    find_flooded_topics(db, tallies=t)
    find_manufactured_emergence(db, tallies=t)
    find_story_propagation(db, tallies=t)
    map_data(db, tallies=t)
    for ask in (
        lambda: find_buried_topics(db, window_days=31, tallies=t),
        lambda: find_flooded_topics(db, min_recent_count=4, tallies=t),
        lambda: find_manufactured_emergence(db, prior_days=31, tallies=t),
        lambda: find_story_propagation(db, today=datetime.now(UTC).date() - timedelta(days=1), tallies=t),
        lambda: map_data(db, days=31, tallies=t),
        lambda: map_data(db, kind="person", tallies=t),
        lambda: map_data(db, days=None, tallies=t),
    ):
        with pytest.raises(ValueError, match="these counts are of"):
            ask()


def test_an_empty_library_and_a_stop(db):  # noqa: F811
    assert read_window(db).rows == 0
    assert _answers(db, read_window(db, windows=LOW)) == _answers(db)
    _library(db, 2)
    with pytest.raises(Stopped):
        read_window(db, should_stop=lambda: True)


@pytest.mark.parametrize("apart", [20_000, 10], ids=["the articles left out are taken off", "too many of them: each mention is asked"])
def test_the_map_coverage_leaves_the_same_articles_out(db, monkeypatch, apart):  # noqa: F811
    from src.analytics import queries

    _library(db, 3)
    # a country with none but left-out articles must not stay in the answer with a zero
    db.execute(sa.text("UPDATE keyword_mentions SET country='zz' WHERE article_id = (SELECT min(id) FROM articles WHERE quarantined = 1)"))
    db.commit()
    one_by_one = dict(db.execute(sa.text(
        "SELECT country, COUNT(*) FROM keyword_mentions WHERE article_id NOT IN (SELECT id FROM articles WHERE quarantined = 1) GROUP BY country")).all())
    everything = dict(db.execute(sa.text("SELECT country, COUNT(*) FROM keyword_mentions GROUP BY country")).all())
    assert "zz" in everything and "zz" not in one_by_one and None in one_by_one and one_by_one["fr"] < everything["fr"]
    monkeypatch.setattr(queries, "_LEFT_OUT_APART_MAX", apart)
    assert dict(queries._mentions_by_country(db)) == one_by_one

    def shown() -> dict:
        return {c["country"]: c["keywords"] for c in queries.source_country_counts(db)["by_country"]}

    db.execute(sa.text("UPDATE sources SET country='fr' WHERE id = (SELECT min(id) FROM sources)"))
    db.commit()
    before = shown()
    db.execute(sa.text("UPDATE keyword_mentions SET country='FRA' WHERE country='fr' AND article_id % 2 = 0"))
    db.commit()
    assert shown() == before and before["fr"], "one country in two stored forms is counted whole"
