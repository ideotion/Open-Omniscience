"""Row 807: Home cards as seen in the field (fix list item 14).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Synthetic corpora only, shaped like what field stores showed: a rising term with nothing before it, lane documents
(encyclopedia, law, hazard feeds) carrying a term, month words, a footer link on every article of several outlets.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import sessionmaker

from src.analytics.extract import BaselineExtractor
from src.analytics.store import index_article
from src.briefing import producers
from src.database.models import Article, Base, Source
from tests._app_engine import app_sqlite_engine


def _session(monkeypatch, tmp_path, sources: list[Source]):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    s.add_all(sources)
    s.commit()
    return s


def _web_sources() -> list[Source]:
    return [Source(name="Alpha", domain="alpha.test", country="fr"),
            Source(name="Beta", domain="beta.test", country="us"),
            Source(name="Gamma", domain="gamma.test", country="de")]


def _add(s, n: int, sid: int, word: str, *, ago: int = 0, text: str | None = None) -> Article:
    now = datetime.now(UTC)
    a = Article(url=f"https://t.test/{n}", canonical_url=f"https://t.test/{n}", source_id=sid,
                title=f"Story {n}", hash=f"h{n}", language="en",
                content=text or f"The {word} {word} {word} report said {word} again today.",
                published_at=now - timedelta(days=ago), created_at=now)
    s.add(a)
    s.commit()
    index_article(s, a, extractor=BaselineExtractor(), country="fr")
    return a


# --------------------------------------------------------------------------- (a)
def test_a_rising_term_with_nothing_before_it_is_not_stated_as_a_multiple(monkeypatch, tmp_path):
    s = _session(monkeypatch, tmp_path, _web_sources())
    for n, sid in enumerate([1, 2, 3], start=1):
        _add(s, n, sid, "pipeline", ago=n % 3)
    card = next(c for c in producers.rising_now(s) if c.type == "rising" and "pipeline" in c.title)
    assert card.signal["prior"] == 0
    assert "×" not in card.summary, "a count with nothing before it is not a multiple"
    assert f"{card.signal['recent']} mentions" in card.summary
    first = card.i18n["summary"][0]
    assert first["t"] == "{n} mentions — new in this period, nothing prior to compare"
    assert card.signal["metric"] == "recent_mentions" and card.signal["growth_is_ratio"] is False


def test_a_thin_prior_names_both_counts_and_no_multiple(monkeypatch, tmp_path):
    s = _session(monkeypatch, tmp_path, _web_sources())
    for n, sid in enumerate((1, 2, 3, 1, 2, 3), start=1):
        _add(s, n, sid, "pipeline", ago=n % 3)
    _add(s, 99, 1, "pipeline", ago=20, text="The pipeline report.")  # one mention in the prior 30 days
    card = next(c for c in producers.rising_now(s) if c.type == "rising" and "pipeline" in c.title)
    assert card.signal["prior"] == 1
    assert "×" not in card.summary
    assert card.signal["growth_is_ratio"] is False
    first = card.i18n["summary"][0]
    assert first["t"].endswith("too thin a baseline to divide by")
    assert first["v"]["window"] == "prior period" and first["tr"] == ["window"]


# --------------------------------------------------------------------------- (b)
def _lanes() -> list[Source]:
    return [Source(name="Wikipedia (xx)", domain="xx.wikipedia.org", country=None),
            Source(name="Law (xx)", domain="law.xx.local", country=None, source_type="legal"),
            Source(name="Hazard (feed)", domain="hazard.feed.local", country=None)]


def test_lane_documents_are_neither_articles_nor_outlets_of_the_rising_floor(monkeypatch, tmp_path):
    # ids 4, 5, 6 are the lanes; a term carried only by them (three outlets, six documents) is held, never rising
    s = _session(monkeypatch, tmp_path, _web_sources() + _lanes())
    for n, sid in enumerate([4, 4, 5, 5, 6, 6], start=1):
        _add(s, n, sid, "vignette", ago=n % 3)
    cards = producers.rising_now(s)
    assert not [c for c in cards if c.type == "rising" and "vignette" in c.title]
    held = next(c for c in cards if c.type == "rising_held")
    term = next(t for t in held.signal["terms"] if t["term"] == "vignette")
    assert (term["articles"], term["outlets"]) == (0, 0)


def test_news_coverage_beside_a_lane_still_rises_and_counts_only_the_news(monkeypatch, tmp_path):
    s = _session(monkeypatch, tmp_path, _web_sources() + _lanes())
    for n, sid in enumerate([1, 2, 3, 4, 5], start=1):
        _add(s, n, sid, "pipeline", ago=n % 3)
    card = next(c for c in producers.rising_now(s) if c.type == "rising" and "pipeline" in c.title)
    assert (card.signal["articles"], card.signal["outlets"]) == (3, 3)


def test_the_lane_set_is_the_provenance_class(monkeypatch, tmp_path):
    s = _session(monkeypatch, tmp_path, _web_sources() + _lanes()
                 + [Source(name="Stats", domain="stats.test", source_type="statistics"),
                    Source(name="Wiki-ish news", domain="wikipedia.org.news.test")])
    assert producers._lane_source_ids(s) == {4, 5, 6, 7}


# --------------------------------------------------------------------------- (c)
def test_month_words_outside_the_stoplist_are_never_a_rising_lead(monkeypatch, tmp_path):
    from src.analytics.extract import global_stopwords

    assert "noiembrie" not in global_stopwords(), "the premise: the stoplist does not ban this month name"
    s = _session(monkeypatch, tmp_path, _web_sources())
    n = 0
    for word in ("noiembrie", "pipeline"):
        for sid in (1, 2, 3):
            n += 1
            _add(s, n, sid, word, ago=n % 3)
    cards = producers.rising_now(s)
    assert any(c.type == "rising" and "pipeline" in c.title for c in cards)
    assert not [c for c in cards if "noiembrie" in (c.title or "") or "noiembrie" in str(c.signal)]


def test_month_words_are_never_a_flooded_topic(monkeypatch):
    from src.analytics import concentration

    def item(term, sid):
        return {"term": term, "source": f"S{sid}", "source_id": sid, "share_now": 0.5, "baseline_share": 0.01,
                "recent_articles": 10, "recent_total": 20, "share_zscore": 12.0, "article_ids": [1, 2]}

    found = {"items": [item("kasım", 1), item("نوفمبر", 2), item("marraskuuta", 3), item("pipeline", 4)],
             "method": "m"}
    monkeypatch.setattr(concentration, "find_flooded_topics", lambda *a, **k: found)
    cards = producers.flooded_topic(object())
    assert [c.key for c in cards] == ["flood:4:pipeline"]


def test_the_month_test_reads_the_date_extractor_tables():
    for word in ("noiembrie", "kasım", "نوفمبر", "marraskuuta", "নভেম্বর", "नवंबर", "Listopada"):
        assert producers._is_month_word(word), word
    for word in ("pipeline", "paris", "", None):
        assert not producers._is_month_word(word), word


# --------------------------------------------------------------------------- (d)
def _rising_like(*, outlets: int | None, n: int = 120, evidence_outlets: int = 4):
    from src.briefing.card import Card

    signal = {"metric": "growth_ratio", "value": 3.0}
    if outlets is not None:
        signal["outlets"] = outlets
    return Card(type="rising", title="t", summary="s", method="m", caveat="c", bucket="rising", n=n, key="k",
                signal=signal,
                evidence=[{"title": f"e{i}", "url": f"https://o{i}.test/", "source": f"O{i}", "outlet": f"o{i}.test"}
                          for i in range(evidence_outlets)])


def test_major_reads_the_measured_outlets_when_the_evidence_is_only_examples():
    from src.briefing.leads import is_major

    m = is_major(_rising_like(outlets=16))
    assert m["major"] is True and m["sources"] == 16 and m["sources_from"] == "signal"
    short = is_major(_rising_like(outlets=3))
    assert short["major"] is False and short["sources"] == 4 and short["sources_from"] == "evidence"
    none = is_major(_rising_like(outlets=None))
    assert none["major"] is False and none["sources_from"] == "evidence"


def test_the_cached_card_dict_carries_its_signal_into_the_leads_view():
    from src.briefing.leads import assemble_leads_view

    d = _rising_like(outlets=16).to_dict()
    view = assemble_leads_view([d], now=datetime.now(UTC))
    assert view["leads"][0]["major"]["major"] is True


def test_a_rising_card_evidence_alone_can_never_reach_the_floor_of_five(monkeypatch, tmp_path):
    # the premise of (d): the rising card's evidence holds at most four examples, whatever the spread
    s = _session(monkeypatch, tmp_path, _web_sources() + [Source(name=f"N{i}", domain=f"n{i}.test") for i in range(4)])
    for n, sid in enumerate([1, 2, 3, 4, 5, 6, 7], start=1):
        _add(s, n, sid, "pipeline", ago=n % 3)
    card = next(c for c in producers.rising_now(s) if c.type == "rising" and "pipeline" in c.title)
    assert len(card.evidence) <= 4 and card.signal["outlets"] == 7


# --------------------------------------------------------------------------- (e) law_change
def test_a_flagged_law_revision_older_than_the_window_is_not_recent(monkeypatch, tmp_path):
    from src.database.models import LawDocument, LawRevision

    s = _session(monkeypatch, tmp_path, [])
    old = LawDocument(jurisdiction="de", title="Old act", url="https://law.test/old")
    new = LawDocument(jurisdiction="fr", title="New act", url="https://law.test/new")
    s.add_all([old, new])
    s.commit()
    now = datetime.now(UTC)
    for doc, ago, h in ((old, producers._LAW_DAYS + 5, "o1"), (new, 2, "n1")):
        s.add(LawRevision(document_id=doc.id, observed_at=now - timedelta(days=ago), content_hash=h, size=9000,
                          delta_bytes=4707, flagged=True, flag_reasons="large_addition"))
    s.commit()
    cards = producers.law_change(s)
    assert [c.title_vars["title"] for c in cards] == ["New act"]


# --------------------------------------------------------------------------- (e) supply_chain_ripple
def test_a_strong_co_movement_has_a_p_value_not_zero():
    from src.analytics.supply_chain_ripple import _fisher_pvalue

    p = _fisher_pvalue(0.777, 91)
    assert p is not None and 0.0 < p < 1e-10, p
    assert f"{float(f'{p:.3g}'):.3g}" != "0", "the card prints three significant digits, never p=0"
    assert abs(_fisher_pvalue(0.3, 50) - 0.03384) < 0.0001, "an ordinary p is unchanged"


# --------------------------------------------------------------------------- (e) source_laundering
def test_an_outlet_footer_link_is_furniture_not_laundering(monkeypatch, tmp_path):
    from src.analytics.laundering import find_source_laundering
    from src.analytics.link_furniture import FURNITURE_MIN_ARTICLES
    from src.database.models import ArticleLink

    s = _session(monkeypatch, tmp_path, [Source(id=i, name=f"S{i}", domain=f"s{i}.test") for i in (1, 2, 3, 4)])
    footer, origin = "https://press-code.example/ethics", "https://origin.example/claim"
    aid = 0
    for sid in (1, 2, 3):  # every stored article of three outlets carries the same footer link
        for _ in range(FURNITURE_MIN_ARTICLES):
            aid += 1
            s.add(Article(id=aid, url=f"https://x/{aid}", canonical_url=f"https://x/{aid}", source_id=sid,
                          title="T", content="c", hash=f"h{aid}", language="en"))
            s.add(ArticleLink(article_id=aid, url=footer, normalized_url=footer, link_type="external"))
    for sid in (1, 2, 4):  # one article each of three outlets cites a real origin
        aid += 1
        s.add(Article(id=aid, url=f"https://x/{aid}", canonical_url=f"https://x/{aid}", source_id=sid,
                      title="T", content="c", hash=f"h{aid}", language="en"))
        s.add(ArticleLink(article_id=aid, url=origin, normalized_url=origin, link_type="external"))
    s.commit()
    out = find_source_laundering(s, min_sources=3, min_articles=3)
    assert [c["origin"] for c in out["clusters"]] == [origin]
    assert out["clusters"][0]["distinct_sources"] == 3


# --------------------------------------------------------------------------- (f)
def _plain(s, n: int, sid: int, *, ago: int = 0) -> Article:
    now = datetime.now(UTC)
    a = Article(url=f"https://p.test/{n}", canonical_url=f"https://p.test/{n}", source_id=sid, title=f"P {n}",
                hash=f"p{n}", language="en", content="Plain text.", published_at=now - timedelta(days=ago),
                created_at=now - timedelta(days=ago))
    s.add(a)
    s.commit()
    return a


def test_lanes_are_not_in_the_reading_diet(monkeypatch, tmp_path):
    s = _session(monkeypatch, tmp_path, _web_sources() + _lanes())
    n = 0
    for sid, k in ((1, 4), (2, 3), (3, 3), (4, 40), (6, 20)):  # the Wikipedia (4) and hazard (6) lanes dominate
        for _ in range(k):
            n += 1
            _plain(s, n, sid)
    (card,) = producers.diet_self_audit(s)
    shown = card.summary + str(card.signal)
    assert "Wikipedia" not in shown and "Hazard" not in shown
    lane_ids = {a.id for a in s.query(Article).filter(Article.source_id.in_([4, 6]))}
    assert not lane_ids & set(card.article_ids), "the click opens the set the diet counted"


def test_a_lane_document_is_never_a_lonely_signal(monkeypatch, tmp_path):
    from src.integrity import collapse

    s = _session(monkeypatch, tmp_path, _web_sources() + _lanes())
    wiki = _plain(s, 1, 4)
    web = _plain(s, 2, 1)
    stories = [{"voices_raw": 1, "representative": str(wiki.id), "sources": ["Wikipedia (xx)"], "title": "Italia"},
               {"voices_raw": 1, "representative": str(web.id), "sources": ["Alpha"], "title": "A scoop"}]
    monkeypatch.setattr(collapse, "story_prominence", lambda *a, **k: {"stories": stories})
    cards = producers.lonely_signal(s)
    assert [c.article_ids for c in cards] == [[web.id]]


# --------------------------------------------------------------------------- review read
def test_laundering_with_days_counts_only_the_window(monkeypatch, tmp_path):
    from src.analytics.laundering import find_source_laundering
    from src.database.models import ArticleLink

    s = _session(monkeypatch, tmp_path, [Source(id=i, name=f"S{i}", domain=f"s{i}.test") for i in (1, 2, 3, 4)])
    origin = "https://origin.example/claim"
    now = datetime.now(UTC)
    # three recent citers, two old ones from a 4th outlet
    for aid, (sid, ago) in enumerate(((1, 1), (2, 1), (3, 1), (4, 60), (4, 61)), start=1):
        s.add(Article(id=aid, url=f"https://x/{aid}", canonical_url=f"https://x/{aid}", source_id=sid, title="T",
                      content="c", hash=f"h{aid}", language="en", published_at=now - timedelta(days=ago)))
        s.add(ArticleLink(article_id=aid, url=origin, normalized_url=origin, link_type="external"))
    s.commit()
    (c,) = find_source_laundering(s, min_sources=3, min_articles=3, days=7)["clusters"]
    assert (c["n_articles"], c["distinct_sources"], c["article_ids"]) == (3, 3, [1, 2, 3])


def test_a_month_named_entity_is_kept():
    assert producers._is_month_word("mai")
    assert not producers._is_month_word("mai", is_entity=True)


def test_a_flooded_month_entity_is_kept(monkeypatch, tmp_path):
    from src.analytics import concentration
    from src.database.models import Keyword

    s = _session(monkeypatch, tmp_path, [])
    s.add_all([Keyword(id=1, term="Mai", normalized_term="mai", is_entity=True),
               Keyword(id=2, term="kasım", normalized_term="kasım", is_entity=False)])
    s.commit()

    def item(term, kid):
        return {"term": term, "keyword_id": kid, "source": "S", "source_id": kid, "share_now": 0.5,
                "baseline_share": 0.01, "recent_articles": 10, "recent_total": 20, "share_zscore": 12.0,
                "article_ids": [1]}

    monkeypatch.setattr(concentration, "find_flooded_topics",
                        lambda *a, **k: {"items": [item("mai", 1), item("kasım", 2)], "method": "m"})
    assert [c.key for c in producers.flooded_topic(s)] == ["flood:1:mai"]


def test_p_and_q_are_never_zero_at_the_clamp():
    from src.analytics.supply_chain_ripple import _fisher_pvalue

    p = _fisher_pvalue(0.999999, 5000)
    assert p is not None and p > 0.0
    assert float(f"{1.234e-7:.3g}") > 0.0, "the q rounding keeps a small q nonzero"


def test_the_rising_card_opens_no_lane_article(monkeypatch, tmp_path):
    s = _session(monkeypatch, tmp_path, _web_sources() + _lanes())
    for n, sid in enumerate([1, 2, 3, 4, 4, 5], start=1):
        _add(s, n, sid, "pipeline", ago=n % 3)
    card = next(c for c in producers.rising_now(s) if c.type == "rising" and "pipeline" in c.title)
    assert set(card.article_ids) == {1, 2, 3}
    assert all(e["outlet"] in {"alpha.test", "beta.test", "gamma.test"} for e in card.evidence)
