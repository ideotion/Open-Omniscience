"""Tracked law texts leave the figures about days, and only those (R1179 ruling 4).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE PROPERTY: a library holding tracked laws answers trending, the timelines and the map over a period EXACTLY as the same library
without them, whichever of the three stores serves (the live read, the per-day counts, the DuckDB rollup), while the totals that are
not about days still count the laws. Each test builds the library twice and compares.
"""

from __future__ import annotations

import time
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import event, func
from sqlalchemy.orm import sessionmaker

from src.analytics import (
    columnar,
    conjunction,
    day_counts,
    law_slice,
    rollup_serve,
    supergroup_stats,
)
from src.analytics import queries as q
from src.analytics.extract import BaselineExtractor
from src.analytics.store import index_article
from src.database.models import Article, Base, Keyword, KeywordMention, LawDocument, Source
from src.law.corpus import sync_law_to_corpus
from tests._app_engine import app_sqlite_engine

NEWS = [
    "Climate policy and trade dominated the summit. Climate policy again.",
    "Trade talks stalled while the summit discussed energy prices and climate.",
    "Energy prices rose; the central bank discussed inflation and trade.",
    "Inflation and energy dominated the debate in parliament this week.",
]
LAW = "Trade in energy is regulated. The trade licence is granted by the federal ministry. Trade in energy and inflation. " * 6


def _law(s, i, country="fr"):
    doc = LawDocument(jurisdiction=country, country=country, title=f"Act {i}", url=f"https://law.test/{i}", language="en",
                      latest_text=LAW + f" Act number {i}.")
    s.add(doc)
    s.commit()
    assert sync_law_to_corpus(s, doc, extractor=BaselineExtractor())["status"] == "created"
    s.commit()


def _library(path, *, laws: int, news: int = 12):
    eng = app_sqlite_engine(path, future=True, connect_args={"check_same_thread": False})

    @event.listens_for(eng, "connect")
    def _fk(dbapi, _rec):
        dbapi.execute("PRAGMA foreign_keys = ON")

    Base.metadata.create_all(eng)
    with eng.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        day_counts.install(conn)
    s = sessionmaker(bind=eng, future=True)()
    # An official gazette the app collects like any other site: dated by its page, so it stays (only the synthetic law sources go).
    for i, (name, domain) in enumerate((("A", "a.test"), ("B", "b.test"), ("Gazette", "gazette.test"))):
        s.add(Source(id=i + 1, name=name, domain=domain, country="fr"))
    s.commit()
    ex = BaselineExtractor()
    now = datetime.now(UTC)
    for i in range(news):
        a = Article(
            url=f"https://a.test/{i}", canonical_url=f"https://a.test/{i}", source_id=1 + i % 3, title="T",
            content=NEWS[i % len(NEWS)], hash=f"h{i}", country="fr", language="en",
            published_at=now - timedelta(days=i % 5), created_at=now,
        )
        s.add(a)
        s.flush()
        index_article(s, a, extractor=ex, country="fr", city="Paris")
    for i in range(laws):
        _law(s, i)
    s.commit()
    return eng, s


@pytest.fixture()
def pair(tmp_path):
    a, b = _library(tmp_path / "with.db", laws=5), _library(tmp_path / "without.db", laws=0)
    yield a, b
    for eng, s in (a, b):
        s.close()
        eng.dispose()


@pytest.fixture(autouse=True)
def _no_rollup_left_over(monkeypatch):
    monkeypatch.setenv("OO_COLUMNAR_SERVE", "0")

    def _clear():
        if rollup_serve._BUILD_LOCK.acquire(timeout=30):
            rollup_serve._BUILD_LOCK.release()
        con = rollup_serve._STATE.get("con")
        if con is not None:
            con.close()
        rollup_serve._STATE.update({"con": None, "built_at": 0.0, "rows": 0, "bind": None, "persisted": False, "token": None,
                                    "pending": False, "checked_at": 0.0, "last_skip": None, "last_decline": None})
        rollup_serve._DECLINED_AT["t"] = None

    _clear()
    yield
    _clear()


def _rising(s, **kw):
    r = q.trending(s, window_days=7, baseline_days=30, limit=100, min_recent=1, **kw)
    return sorted((t["normalized"], t["recent"], t.get("prior")) for t in r["terms"]), r


def _names(s, counts):
    return {s.get(Keyword, kid).normalized_term: n for kid, n in counts.items()}


def test_the_library_really_holds_laws_that_would_have_surged(pair):
    (_, s), _ = pair
    assert law_slice.law_texts_left_out(s) == 5
    today = date.today()
    assert _names(s, {k: m for k, (m, _a) in law_slice.law_window_counts(s, lo=today, hi=today).items()})["trade"] > 50


def test_trending_reads_the_same_live(pair):
    (_, s), (_, bare) = pair
    got, r = _rising(s)
    assert got == _rising(bare)[0] and got
    assert "tracked law texts are left out" in r["method"]


def test_trending_reads_the_same_from_the_day_counts(pair):
    (ea, s), (eb, bare) = pair
    for eng in (ea, eb):
        assert day_counts.build(eng)["outcome"] == "built"
    lo, hi = date.today() - timedelta(days=7), date.today()
    mine, theirs = day_counts.windowed_counts(s, lo=lo, hi=hi), day_counts.windowed_counts(bare, lo=lo, hi=hi)
    assert mine and _names(s, mine) == _names(bare, theirs)
    got, r = _rising(s)
    assert r.get("basis"), "this read must have been served, or it proves nothing about the table"
    assert got == _rising(bare)[0]


def test_the_day_counts_serve_a_law_read_after_the_build(pair):
    (eng, s), (_, bare) = pair
    assert day_counts.build(eng)["outcome"] == "built"
    _law(s, "late", country="de")
    s.info.pop("keyword_day_counts", None)
    lo, hi = date.today() - timedelta(days=7), date.today()
    got = day_counts.windowed_counts(s, lo=lo, hi=hi)
    assert got is not None and _names(s, got) == _names(bare, q_live(bare, lo, hi))


def q_live(s, lo, hi):
    ids = [k for (k,) in s.query(Keyword.id)]
    return {k: v for k, v in supergroup_stats._per_id_mentions(s, ids, lo, hi + timedelta(days=1)).items() if v}


@pytest.mark.skipif(not columnar.duckdb_available(), reason="duckdb not installed (optional [columnar] extra)")
def test_the_rollup_serves_the_same(pair, monkeypatch):
    monkeypatch.setenv("OO_COLUMNAR_SERVE", "1")
    (_, s), (_, bare) = pair
    lo, hi = date.today() - timedelta(days=7), date.today()
    want_counts = _names(bare, q_live(bare, lo, hi))
    want_rows = sorted(
        (t["normalized"], t["mentions"]) for t in q.top_terms(bare, days=7, group=False, limit=200, end=hi + timedelta(days=1))["terms"]
    )
    con = columnar.connect(passphrase=None)
    columnar.build_keyword_daily(con, s)
    rollup_serve._STATE.update(con=con, bind=s.get_bind(), built_at=time.time())
    monkeypatch.setattr(rollup_serve, "_maybe_refresh", lambda _s: None)
    # A law read after this build is in the library and not in the rollup, so its share is not taken off twice.
    _law(s, 99)
    counts = rollup_serve.windowed_counts(s, lo=lo, hi=hi)
    assert counts and _names(s, counts) == want_counts
    rows = rollup_serve.windowed_rows(s, days=7, limit=200)
    assert rows and sorted((r["normalized"], r["mentions"]) for r in rows) == want_rows
    top = rollup_serve.windowed_rows(s, days=7, limit=3)
    assert len(top) == 3 and [r["mentions"] for r in top] == sorted((m for _, m in want_rows), reverse=True)[:3]


def test_a_timeline_leaves_the_laws_out_and_says_how_many(pair):
    (_, s), (_, bare) = pair
    mine, theirs = q.trend(s, "trade", bucket="day", undated=True), q.trend(bare, "trade", bucket="day", undated=True)
    assert mine["points"] == theirs["points"] and mine["points"]
    assert mine["law_texts_left_out"] == 5 and theirs["law_texts_left_out"] == 0
    assert mine["undated"]["n"] == theirs["undated"]["n"] == 0
    assert mine["total"] > sum(p["count"] for p in mine["points"]) == theirs["total"], "the word's total is not about days either"
    assert mine["articles"] == theirs["articles"] + 5, "the article count of the word is not about days and keeps the laws"
    day = mine["points"][-1]["date"]
    ids = q.trend_range_article_ids(s, "trade", start=date.fromisoformat(day), end=date.fromisoformat(day))["article_ids"]
    laws = {i for (i,) in s.execute(law_slice.law_ids_select())}
    assert ids and not laws & set(ids), "selecting bars opens what the bars count"


def test_the_map_leaves_them_out_over_a_period_and_keeps_them_over_all_time(pair):
    (_, s), (_, bare) = pair
    # A law's mentions carry no country today, so nothing is on the map to leave out; stamp one, so the exclusion itself is tested.
    laws = [i for (i,) in s.execute(law_slice.law_ids_select())]
    assert q.map_data(s, days=30)["law_texts_left_out"] == 0, "none was on the map, so none is said to be left out"
    s.query(KeywordMention).filter(KeywordMention.article_id.in_(laws)).update({"country": "fr", "city": "Paris"})
    s.query(Article).filter(Article.id.in_(laws)).update({"country": "fr"})
    s.commit()
    mine, theirs = q.map_data(s, days=30), q.map_data(bare, days=30)
    assert mine["countries"] == theirs["countries"] and mine["cities"] == theirs["cities"]
    assert mine["law_texts_left_out"] == 5
    everything = q.map_data(s, days=None)
    assert "law_texts_left_out" not in everything
    assert everything["countries"] != q.map_data(bare, days=None)["countries"]


def test_the_group_figures_and_the_set_timeline(pair):
    (_, s), (_, bare) = pair
    def ids(x):
        return {k for (k,) in x.query(Keyword.id).filter(Keyword.normalized_term.in_(["trade", "energy"]))}
    assert supergroup_stats.daily_series(s, ids(s), days=30) == supergroup_stats.daily_series(bare, ids(bare), days=30)
    arts = [i for (i,) in s.query(Article.id)]
    got = conjunction.conditional_trend(s, arts, undated=True)
    assert got["points"] == conjunction.conditional_trend(bare, [i for (i,) in bare.query(Article.id)])["points"]
    assert got["law_texts_left_out"] == 5


def test_an_official_site_collected_as_a_source_is_not_a_tracked_law(pair):
    _, (_, bare) = pair
    bare.add(Source(name="Ministry", domain="law.example.gov", country="fr"))
    bare.add(Source(name="Local paper", domain="lawrence.local", country="us"))
    bare.commit()
    assert list(bare.execute(law_slice.law_sources_select())) == []


def test_a_figure_with_no_law_in_the_library_costs_one_probe(pair):
    _, (eng, bare) = pair
    seen: list[str] = []
    event.listen(eng, "before_cursor_execute", lambda c, cur, st, *a: seen.append(st))
    assert law_slice.law_window_counts(bare, lo=date.today(), hi=date.today()) == {}
    assert len(seen) == 1


def test_a_kept_share_is_dropped_when_a_law_is_read(pair, monkeypatch):
    monkeypatch.setattr(law_slice, "MEMO_FROM_TEXTS", 1)
    law_slice.forget_window_counts()
    (_, s), _ = pair
    today = date.today()
    newest = s.query(func.max(KeywordMention.id)).scalar()
    first = law_slice.law_window_counts(s, lo=today, hi=today, max_mention_id=newest)
    with monkeypatch.context() as again:
        again.setattr(law_slice, "not_counted", lambda c: pytest.fail("read again"))
        assert law_slice.law_window_counts(s, lo=today, hi=today, max_mention_id=newest) == first
        assert law_slice.law_window_counts(s, lo=today, hi=today, max_mention_id=newest + 500) == first, "news that came since changes no law"
    assert not law_slice.law_window_counts(s, lo=today, hi=today, max_mention_id=1).keys() - first.keys()
    assert law_slice.law_window_counts(s, lo=today, hi=today, max_mention_id=0) == {}, "a store that has read none of them takes none off"
    _law(s, "more")
    assert sum(m for m, _ in law_slice.law_window_counts(s, lo=today, hi=today).values()) > sum(m for m, _ in first.values())
    law_slice.forget_window_counts()


def test_the_number_said_is_what_the_window_left_out(pair):
    (_, s), _ = pair
    laws = [i for (i,) in s.execute(law_slice.law_ids_select())]
    s.query(Article).filter(Article.id.in_(laws[:2])).update({"created_at": datetime.now(UTC) - timedelta(days=400)})
    s.commit()
    since = date.today() - timedelta(days=30)
    assert law_slice.law_texts_left_out(s, since=since) == 3 and law_slice.law_texts_left_out(s) == 5
    assert law_slice.law_texts_left_out(s, country="fr") == 0, "a law's words carry no country, so a country's list left none out"


def test_a_law_read_while_the_day_counts_are_read_takes_nothing_off(pair, monkeypatch):
    """The laws' share is read as far as the counts it is taken from, never further."""
    (eng, s), _ = pair
    assert day_counts.build(eng)["outcome"] == "built"
    lo, hi = date.today() - timedelta(days=7), date.today()
    before = _names(s, day_counts.windowed_counts(s, lo=lo, hi=hi))
    real = law_slice.law_window_counts

    def late(session, **kw):
        monkeypatch.setattr(law_slice, "law_window_counts", real)
        with sessionmaker(bind=eng)() as other:
            _law(other, "arrives meanwhile")
        return real(session, **kw)

    s.info.pop("keyword_day_counts", None)
    monkeypatch.setattr(law_slice, "law_window_counts", late)
    assert _names(s, day_counts.windowed_counts(s, lo=lo, hi=hi)) == before


def test_a_share_read_before_a_law_came_is_not_kept(pair, monkeypatch):
    monkeypatch.setattr(law_slice, "MEMO_FROM_TEXTS", 1)
    law_slice.forget_window_counts()
    (_, s), _ = pair
    real = law_slice.not_counted
    monkeypatch.setattr(law_slice, "not_counted", lambda c: (law_slice.forget_window_counts(), real(c))[1])
    law_slice.law_window_counts(s, lo=date.today(), hi=date.today())
    assert not law_slice._MEMO
