"""The analysis window's trend counts the analysed set and the chosen dates, and names a partly counted week (row 1475)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from src.analytics import queries as q
from src.api import insights
from src.api.main import app
from src.database.fts import ensure_fts
from src.database.models import Article, Base, Keyword, KeywordMention, Source
from src.database.session import get_db
from tests._app_engine import app_sqlite_engine

_DATES = [date(2025, 1, 6), date(2025, 1, 8), date(2025, 2, 3), date(2025, 3, 5)]


@pytest.fixture()
def store(tmp_path):
    engine = app_sqlite_engine(str(tmp_path / "c.db"), future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    make = sessionmaker(bind=engine, future=True)
    with make() as s:
        src = Source(name="S", domain="s.example", country="fr")
        s.add(src)
        kw = Keyword(term="harbour", normalized_term="harbour", language="en")
        port = Keyword(term="port", normalized_term="port", language="fr")
        s.add_all([kw, port])
        s.flush()
        ids = []
        for i, day in enumerate(_DATES):
            a = Article(title=f"harbour {i}", content="harbour news " + ("strike" if i % 2 else "calm"), source_id=src.id,
                        url=f"https://s.example/{i}", canonical_url=f"https://s.example/{i}", hash=f"h{i}",
                        language="fr" if i % 2 else "en", published_at=datetime(day.year, day.month, day.day))
            s.add(a)
            s.flush()
            ids.append(a.id)
            s.add(KeywordMention(keyword_id=kw.id, article_id=a.id, count=i + 1, observed_on=day, source_id=src.id,
                                 country="fr"))
            if i == 1:
                s.add(KeywordMention(keyword_id=port.id, article_id=a.id, count=5, observed_on=day, source_id=src.id))
        s.commit()

    def _db():
        with make() as s:
            yield s

    app.dependency_overrides[get_db] = _db
    try:
        with TestClient(app) as c:
            yield c, ids
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def _trend(c, **params):
    r = c.get("/api/insights/trend", params={"term": "harbour", **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_without_a_set_it_is_the_whole_library(store):
    c, _ids = store
    out = _trend(c)
    assert out["total"] == 1 + 2 + 3 + 4 and out["articles"] == 4 and "scope" not in out


def test_a_search_with_filters_counts_its_own_articles(store):
    c, _ids = store
    out = _trend(c, query="harbour", language="fr")
    assert (out["scope"], out["set_size"], out["total"], out["articles"]) == ("set", 2, 2 + 4, 2)
    assert out["undated"]["n"] == 0
    assert _trend(c, query="strike")["total"] == 2 + 4
    # a filter with no words, and the advanced filters
    assert _trend(c, langs="fr")["set_size"] == 2
    # a search that matches nothing charts nothing, never the library
    none = _trend(c, query="harbour", language="de")
    assert (none["scope"], none["set_size"], none["points"], none["articles"]) == ("set", 0, [], 0)


def test_the_chosen_dates_bound_the_chart_and_a_cut_week_is_named(store):
    c, _ids = store
    out = _trend(c, query="harbour", start_date="2025-01-08", end_date="2025-02-09")
    assert [p["date"] for p in out["points"]] == ["2025-W02", "2025-W06"]
    assert out["points"][0]["count"] == 2  # Monday the 6th is outside the range
    assert out["part_counted"] == ["2025-W02"]  # 9 February is a Sunday: that week is whole


def test_a_week_cut_by_the_collection_dates_is_named_too(store):
    c, ids = store
    db = next(app.dependency_overrides[get_db]())
    for i, day in zip(ids, _DATES, strict=True):
        db.get(Article, i).created_at = datetime(day.year, day.month, day.day)
    db.commit()
    db.close()
    out = _trend(c, query="harbour", collected_from="2025-01-08", collected_to="2025-03-05")
    assert [p["date"] for p in out["points"]] == ["2025-W02", "2025-W06", "2025-W10"]
    assert out["part_counted"] == ["2025-W02", "2025-W10"]
    assert _trend(c, query="harbour", end_date="2025-03-05")["part_counted"] == ["2025-W10"]


@pytest.mark.parametrize("bucket", ["week", "month", "day"])
def test_the_last_dates_there_are_give_an_answer(store, bucket):
    c, _ids = store
    for params in ({"start_date": "9999-12-31"}, {"end_date": "9999-12-30"}, {"end_date": "9999-12-28"}, {"collected_from": "9999-12-31"}):
        _trend(c, query="harbour", bucket=bucket, **params)
    assert q._bucket_span(date(9999, 12, 30), "week") == (date(9999, 12, 27), date(9999, 12, 31))
    assert q._bucket_span(date(9999, 12, 30), "month") == (date(9999, 12, 1), date(9999, 12, 31))
    assert q._bucket_span(date(2024, 2, 10), "month") == (date(2024, 2, 1), date(2024, 2, 29))


def test_the_utc_day_and_the_readers_day_both_run(monkeypatch, store):
    """Just after midnight UTC on a Monday the reader may still be on the Sunday: both weeks are running."""
    c, _ids = store

    class _Day(date):
        @classmethod
        def today(cls):
            return date(2025, 2, 9)

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2025, 3, 5, tzinfo=tz)

    monkeypatch.setattr(insights, "date", _Day)
    monkeypatch.setattr(insights, "datetime", _Now)
    assert _trend(c)["part_counted"] == ["2025-W06", "2025-W10"]


def test_a_set_that_takes_too_long_to_list_is_the_library(store, monkeypatch):
    from src.database.maintenance import StatementTimeout

    def _slow(*_a, **_k):
        raise StatementTimeout("too long")

    c, _ids = store
    monkeypatch.setattr(insights, "_memoised_resolution", _slow)
    out = _trend(c, query="harbour")
    assert out["scope"] == "library" and out["total"] == 10


def test_the_undated_count_is_of_the_set_alone(store):
    c, ids = store
    db = next(app.dependency_overrides[get_db]())
    for i in ids[:2]:
        db.get(Article, i).published_at = None
    db.commit()
    db.close()
    assert _trend(c)["undated"]["n"] == 2 and _trend(c, article_ids=f"{ids[0]},{ids[3]}")["undated"]["n"] == 1


def test_an_exact_set_counts_only_its_articles(store):
    c, ids = store
    out = _trend(c, article_ids=f"{ids[0]},{ids[3]},{ids[3]},x")
    assert (out["scope"], out["set_size"], out["total"], out["articles"]) == ("set", 2, 1 + 4, 2)


def test_a_set_too_large_to_list_is_the_library_and_says_so(store, monkeypatch):
    c, ids = store
    monkeypatch.setattr(insights, "_TREND_SET_MAX", 1)
    for params in ({"query": "harbour"}, {"langs": "fr"}, {"article_ids": f"{ids[0]},{ids[1]}"}):
        out = _trend(c, **params)
        assert out["scope"] == "library" and "set_size" not in out and out["total"] == 10, params
    assert _trend(c, article_ids=str(ids[2]))["scope"] == "set"


def test_how_words_are_read_is_not_a_set(store):
    c, _ids = store
    assert "scope" not in _trend(c, near=3, exact=True)


def test_the_running_week_is_partly_counted():
    monday = date(2025, 1, 6)
    points = [{"date": "2025-W01", "count": 1}, {"date": "2025-W02", "count": 1}]
    for d in range(7):
        assert q.part_counted_buckets(points, bucket="week", today=[monday + timedelta(days=d)]) == ["2025-W02"]
    assert q.part_counted_buckets(points, bucket="week", today=[monday + timedelta(days=7)]) == []
    assert q.part_counted_buckets([{"date": "2025-01", "count": 1}], bucket="month", today=[monday]) == ["2025-01"]
    assert q.part_counted_buckets([{"date": "2025-01-06", "count": 1}], bucket="day", today=[monday]) == []


def test_a_concept_in_several_languages_is_kept_to_the_set(store, monkeypatch):
    _c, ids = store
    db = next(app.dependency_overrides[get_db]())
    kws = {k.normalized_term: k for k in db.query(Keyword)}
    concept = q.ConceptKeywords(concept=SimpleNamespace(expanded=True), keywords=list(kws.values()), primary=kws["harbour"],
                                by_language={"en": [kws["harbour"].id], "fr": [kws["port"].id]}, missing=[])
    monkeypatch.setattr(q, "concept_block", lambda _c: {})
    try:
        whole = q.trend(db, "harbour", concept=concept, undated=True)
        two = q.trend(db, "harbour", concept=concept, undated=True, article_ids=[ids[1], ids[2]])
        none = q.trend(db, "harbour", concept=concept, article_ids=[])
    finally:
        db.close()
    assert (whole["total"], whole["articles"]) == (15, 4)
    assert (two["total"], two["articles"]) == (2 + 5 + 3, 2)
    assert {k: (v["articles"], sum(p["count"] for p in v["points"])) for k, v in two["by_language"].items()} == {
        "en": (2, 5), "fr": (1, 5)}
    assert none["points"] == [] and none["articles"] == 0


def test_a_large_set_gives_the_figures_a_small_one_gives(store, monkeypatch):
    c, ids = store
    small = [_trend(c, query="strike"), _trend(c, article_ids=f"{ids[0]},{ids[2]}", bucket="day")]
    monkeypatch.setattr(q, "_SET_LOOKUP_MAX", 0)
    assert [_trend(c, query="strike"), _trend(c, article_ids=f"{ids[0]},{ids[2]}", bucket="day")] == small


def test_every_article_named_gives_the_library_figures(store):
    c, ids = store
    whole, named = _trend(c), _trend(c, article_ids=",".join(map(str, ids)))
    assert {k: named[k] for k in whole} == whole
    for country in ("fr", "de"):
        a, b = _trend(c, country=country), _trend(c, country=country, article_ids=",".join(map(str, ids)))
        assert a["points"] == b["points"] and bool(a["points"]) == (country == "fr")


def test_set_aside_articles_are_not_in_the_number(store):
    c, ids = store
    db = next(app.dependency_overrides[get_db]())
    db.get(Article, ids[3]).quarantined = True
    db.commit()
    db.close()
    out = _trend(c, query="harbour", include_quarantined=True)
    assert (out["set_size"], out["articles"], out["total"]) == (3, 3, 1 + 2 + 3)
    named = _trend(c, article_ids=f"{ids[0]},{ids[3]},987654")  # an id set too: neither the one set aside nor one there is not
    assert (named["set_size"], named["articles"]) == (1, 1)


def test_a_bad_date_or_id_is_refused_or_left_out(store):
    c, ids = store
    assert c.get("/api/insights/trend", params={"term": "harbour", "query": "x", "start_date": "2025-13-01"}).status_code == 400
    assert _trend(c, article_ids=f"{'9' * 5000},{ids[0]}")["set_size"] == 1
    r = c.get("/api/articles", params={"ids": f"{'9' * 5000},{ids[0]}"})
    assert r.status_code == 200 and r.json()["total"] == 1


def test_the_country_is_read_only_when_it_is_asked_for(store):
    """Without it the covering index answers alone; with it every mention row is read, slow over a large set."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    c, ids = store
    seen: list[str] = []

    def _keep(_conn, _cur, sql, *_a):
        if sql.startswith("SELECT") and "observed_on" in sql.split("FROM")[0]:
            seen.append(sql.split("FROM")[0])

    event.listen(Engine, "before_cursor_execute", _keep)
    try:
        _trend(c, article_ids=",".join(map(str, ids)))
        assert seen and not any("country" in s for s in seen), seen
        seen.clear()
        _trend(c, article_ids=",".join(map(str, ids)), country="fr")
        assert any("country" in s for s in seen), seen
    finally:
        event.remove(Engine, "before_cursor_execute", _keep)
