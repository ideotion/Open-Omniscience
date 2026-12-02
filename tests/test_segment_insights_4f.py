"""R826 stage 4f part 3 (docket row 409): the analysis tabs read every corpus segment file.

Each article lives in one file (an id a segment holds is the segment's), so each aggregate runs per file over that file's
ids and the partial results add up exactly; keyword and source rows come from the shared file by id. A segment that cannot
be read is in no figure and the payload says the figure is a lower bound (``segments_not_read``). Without segments every
route runs exactly as before."""

from __future__ import annotations

import inspect
import os
from datetime import date, datetime

import pytest

from src.analytics import corpus_files
from src.analytics import queries as q
from src.database import segment_search, segment_write
from tests import test_segment_search as _s

data, shared, session, _closed_after = _s.data, _s.shared, _s.session, _s._closed_after
_open, _shared_article, _seg_rows = _s._open, _s._shared_article, _s._seg_rows


@pytest.fixture()
def corpus(data, session, shared):
    """One shared article (source 7, en), a segment of two (7, en, 3 mentions each), a segment of two (8, fr)."""
    from src.database.models import ArticleEntity, ArticleMentionedDate, ArticleMentionedPlace

    main_id = _shared_article(session, 7, "Harbour report", "harbour figures")
    session.add(ArticleEntity(article_id=main_id, name="Ana", entity_class="person", mentions=2))
    session.add(ArticleMentionedPlace(article_id=main_id, name="Lyon", country="fr", kind="city", mentions=1, lat=45.7, lon=4.8))
    session.add(ArticleMentionedDate(article_id=main_id, mentioned_on=date(2024, 5, 1), precision="day", status="candidate"))
    session.commit()
    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        one = _seg_rows(t, 7, [("Harbour cranes", "harbour harbour harbour cranes"), ("Rail news", "rail only")], count=3)
        t.add_rows("article_entities", [{"article_id": one[0], "name": "Ana", "entity_class": "person", "mentions": 1},
                                         {"article_id": one[1], "name": "Bo", "entity_class": "person", "mentions": 5}])
        t.add_rows("article_mentioned_dates", [{"article_id": one[0], "mentioned_on": date(2024, 2, 1), "precision": "day",
                                                "status": "candidate"}])
    w = segment_write.rollover(w)
    with w.transaction() as t:
        two = t.add_articles([
            {"url": (u := f"https://8.test/{os.urandom(4).hex()}"), "canonical_url": u, "source_id": 8, "title": title,
             "content": content, "hash": os.urandom(8).hex(), "language": "fr", "sentiment_score": score,
             "sentiment_label": label, "published_at": when}
            for title, content, score, label, when in (
                ("Harbour pilots", "the harbour pilots", 0.5, "positive", datetime(2025, 1, 2)),
                ("Harbour fees", "harbour fees rise", -0.25, "negative", datetime(2025, 3, 4)),
            )
        ])
        t.add_rows("keyword_mentions", [{"keyword_id": 3, "article_id": i, "source_id": 8, "count": 1} for i in two])
        t.add_rows("article_mentioned_places", [{"article_id": two[0], "name": "Lyon", "country": "fr", "kind": "city",
                                                 "mentions": 4, "lat": 45.8, "lon": None}])
        t.add_rows("article_mentioned_dates", [{"article_id": i, "mentioned_on": date(2023, 1, 1), "precision": "day",
                                                "status": "candidate"} for i in two])
    w.close()
    _open(data)
    return main_id, one, two


def _resolve(session, *, ids=None, query=None, capped=None):
    from src.api.insights import _resolve_corpus

    files: list = []
    got, total = _resolve_corpus(
        session, ",".join(map(str, ids)) if ids is not None else None, query=query, source=None, start_date=None,
        end_date=None, language=None, tags=None, cap=900, capped=capped, files_out=files,
    )
    return got, total, (files[0] if files else None)


def test_the_corpus_knows_which_file_each_article_lives_in(corpus, session):
    main_id, one, two = corpus
    ids, total, files = _resolve(session, ids=[main_id, *one, *two])
    assert total == 5 and files is not None and not files.missed
    assert files.groups(ids) == {None: [main_id], 1: one, 2: two}


def test_a_query_corpus_is_resolved_over_every_file(corpus, session):
    main_id, one, two = corpus
    capped: dict = {}
    ids, total, files = _resolve(session, query="harbour", capped=capped)
    assert set(ids) == {main_id, one[0], *two} and total == 4
    assert files is not None and files.where == {one[0]: 1, two[0]: 2, two[1]: 2}
    assert "segments_not_read" not in capped


def test_keywords_are_summed_in_every_file(corpus, session):
    main_id, one, two = corpus
    ids, _t, files = _resolve(session, ids=[main_id, *one, *two])
    res = q.corpus_keywords(session, article_ids=ids, files=files)
    (term,) = res["terms"]
    assert term["normalized"] == "harbour" and term["mentions"] == 1 + 3 + 3 + 1 + 1 and term["articles"] == 5
    assert res["n_articles"] == 5


def test_a_keyword_kind_is_read_from_the_shared_file(corpus, session):
    main_id, one, two = corpus
    session.execute(__import__("sqlalchemy").text("UPDATE keywords SET is_entity = 0 WHERE id = 3"))
    session.commit()
    ids, _t, files = _resolve(session, ids=[main_id, *one, *two])
    assert [t["normalized"] for t in q.corpus_keywords(session, article_ids=ids, kind="term", files=files)["terms"]] == ["harbour"]
    assert q.corpus_keywords(session, article_ids=ids, kind="entity", files=files)["terms"] == []


def test_people_places_and_years_are_counted_in_every_file(corpus, session):
    main_id, one, two = corpus
    ids, _t, files = _resolve(session, ids=[main_id, *one, *two])
    who = q.corpus_who(session, article_ids=ids, files=files)
    assert who["entities"] == [
        {"name": "Ana", "class": "person", "articles": 2, "mentions": 3},
        {"name": "Bo", "class": "person", "articles": 1, "mentions": 5},
    ] and who["total"] == 2
    where = q.corpus_where(session, article_ids=ids, files=files)
    assert where["places"] == [{"name": "Lyon", "country": "fr", "kind": "city", "lat": 45.8, "lon": 4.8, "articles": 2,
                                "mentions": 5}]
    when = q.corpus_when(session, article_ids=ids, files=files)
    assert [(y["year"], y["articles"]) for y in when["years"]] == [("2024", 2), ("2023", 2)]  # ties: latest year first, as the single statement orders
    assert q.corpus_who(session, article_ids=ids, limit=1, files=files)["truncated"] is True


def test_a_facet_drill_reads_each_article_in_its_own_file(corpus, session):
    main_id, one, two = corpus
    ids, _t, files = _resolve(session, ids=[main_id, *one, *two])
    assert q.corpus_facet_article_ids(session, article_ids=ids, facet="entity", value="Ana", files=files) == [main_id, one[0]]
    assert q.corpus_facet_article_ids(session, article_ids=ids, facet="place", value="Lyon", files=files) == [main_id, two[0]]
    assert q.corpus_facet_article_ids(session, article_ids=ids, facet="when", value="2023", files=files) == two
    assert q.corpus_facet_article_ids(session, article_ids=ids, facet="source", value="8", files=files) == two
    assert q.corpus_facet_article_ids(session, article_ids=ids, facet="language", value="en", files=files) == [main_id, *one]
    assert q.corpus_facet_article_ids(session, article_ids=ids, facet="source", value="x", files=files) == []


def test_sources_languages_tone_and_spans_come_from_every_file(corpus, session):
    main_id, one, two = corpus
    ids, _t, files = _resolve(session, ids=[main_id, *one, *two])
    facets = q.corpus_source_language_facets(session, article_ids=ids, files=files)
    assert [(s["source_id"], s["name"], s["n"]) for s in facets["sources"]] == [(7, "Seven", 3), (8, "eight", 2)]
    assert facets["languages"] == [{"language": "en", "n": 3}, {"language": "fr", "n": 2}]
    tone = q.corpus_sentiment(session, article_ids=ids, files=files)
    assert tone["n_scored"] == 2 and tone["mean_score"] == 0.125 and tone["labels"] == {"positive": 1, "negative": 1}
    src = q.corpus_sources(session, article_ids=ids, files=files)
    assert [(s["name"], s["articles"], s["mean_tone"]) for s in src["sources"]] == [("Seven", 3, None), ("eight", 2, 0.125)]
    assert src["sources_total"] == 2 and src["corpus_first"] == datetime(2025, 1, 2).isoformat()
    assert src["corpus_last"] == datetime(2025, 3, 4).isoformat()
    assert q.corpus_sources(session, article_ids=ids, limit=1, files=files)["truncated"] is True


def test_an_id_both_files_hold_is_the_segments_alone(corpus, session):
    """A shared-file row at a segment's id (a copy inside its range) is not the corpus's article: its mentions stay out."""
    from src.database.models import Article, KeywordMention

    main_id, one, two = corpus
    u = "https://7.test/copy"
    session.add(Article(id=two[0], url=u, canonical_url=u, source_id=7, title="copy", content="c", hash="copyhash",
                        language="en"))
    session.flush()
    session.add(KeywordMention(keyword_id=3, article_id=two[0], source_id=7, count=50))
    session.commit()
    ids, _t, files = _resolve(session, ids=[main_id, two[0]])
    assert files is not None and files.where == {two[0]: 2}
    (term,) = q.corpus_keywords(session, article_ids=ids, files=files)["terms"]
    assert term["mentions"] == 2 and term["articles"] == 2


def test_an_unreadable_segment_is_in_no_figure_and_the_total_says_so(corpus, session, monkeypatch):
    from src.api.insights import corpus_files_flags, total_flags

    main_id, one, two = corpus
    real = segment_search.fan_out

    def without_two(seg_set, fn, segs=None, *, watch=None):
        got, missed = real(seg_set, fn, segs=[s for s in (segs or [1, 2]) if s != 2], watch=watch)
        return got, sorted({*missed, *([2] if segs is None or 2 in segs else [])}, reverse=True)

    monkeypatch.setattr(segment_search, "fan_out", without_two)
    capped: dict = {}
    ids, total, files = _resolve(session, ids=[main_id, *one, *two], capped=capped)
    assert files is not None and files.missed == {2} and capped["segments_not_read"] == 1
    (term,) = q.corpus_keywords(session, article_ids=ids, files=files)["terms"]
    assert term["mentions"] == 1 + 3 + 3 and term["articles"] == 3
    corpus_files_flags([files], capped)
    assert total_flags(capped) == {"total_exact": False, "segments_not_read": 1}


def test_a_segment_failing_during_an_aggregate_is_counted_as_not_read(corpus, session, monkeypatch):
    from src.api.insights import corpus_files_flags

    main_id, one, two = corpus
    ids, _t, files = _resolve(session, ids=[main_id, *one, *two])
    real = corpus_files.per_file

    def failing(session_, files_, ids_, fn):
        def bad(conn, part, seg_no):
            if seg_no == 1:
                raise RuntimeError("boom")
            return fn(conn, part, seg_no)

        return real(session_, files_, ids_, bad)

    monkeypatch.setattr(corpus_files, "per_file", failing)
    res = q.corpus_sentiment(session, article_ids=ids, files=files)
    assert res["n_scored"] == 2 and files.missed == {1}
    capped: dict = {}
    corpus_files_flags([files], capped)
    assert capped == {"segments_not_read": 1}


def test_a_deadline_reaches_the_segments(corpus, session, monkeypatch):
    from src.database import maintenance
    from src.database.maintenance import OtherConnectionWatch, StatementTimeout

    main_id, one, two = corpus
    ids, _t, files = _resolve(session, ids=[main_id, *one, *two])
    monkeypatch.setattr(segment_search, "PROGRESS_STEPS", 1)
    monkeypatch.setattr(maintenance, "other_connection_watch", lambda *_a, **_k: OtherConnectionWatch(0.0, None))
    with pytest.raises(StatementTimeout):
        q.corpus_who(session, article_ids=ids, files=files)


def test_without_segments_nothing_changes(session, shared, monkeypatch):
    main_id = _shared_article(session, 7, "Harbour report", "harbour figures")
    for name in ("per_file", "locate"):
        monkeypatch.setattr(corpus_files, name, lambda *a, **k: pytest.fail("no segment: never reached"))
    ids, total, files = _resolve(session, query="harbour")
    assert ids == [main_id] and total == 1 and files is None
    assert q.corpus_keywords(session, article_ids=ids, files=files)["terms"][0]["mentions"] == 1


def test_a_corpus_in_the_shared_file_alone_takes_the_single_file_path(corpus, session, monkeypatch):
    main_id, _one, _two = corpus
    ids, _t, files = _resolve(session, ids=[main_id])
    assert files is not None and not files.spans_segments(ids)
    monkeypatch.setattr(corpus_files, "per_file", lambda *a, **k: pytest.fail("one file: the single statement answers"))
    assert q.corpus_who(session, article_ids=ids, files=files)["entities"][0]["name"] == "Ana"


def _route(fn, session, **kw):
    from src.api.search_filters import AdvancedSearch

    args = {}
    for name, p in inspect.signature(fn).parameters.items():
        if name in kw:
            args[name] = kw[name]
        elif name == "db":
            args[name] = session
        elif name == "adv":
            args[name] = AdvancedSearch()
        else:
            d = p.default
            args[name] = getattr(d, "default", d)
    return fn(**args)


@pytest.mark.parametrize("route", [
    "insights_corpus_keywords", "insights_corpus_www", "insights_corpus_sentiment", "insights_corpus_sources",
    "insights_corpus_source_language_facets",
])
def test_the_routes_read_every_file_and_stay_exact(corpus, session, route):
    import src.api.insights as ins

    ins._read_cache.clear()
    d = _route(getattr(ins, route), session, query="harbour")
    total = d.get("total_matched", d.get("corpus_total"))
    assert total == 4 and d["total_exact"] is True
    assert "segments_not_covered" not in d and "segments_not_read" not in d


def test_a_new_segment_file_is_another_payload(corpus, session, monkeypatch):
    import src.api.insights as ins

    ins._read_cache.clear()
    first = ins._segment_key()
    assert first is not None and sorted(k[0] for k in first[1]) == [1, 2]
    keys: list[str] = []
    monkeypatch.setattr(ins, "_bind_key", lambda db, key: keys.append(key) or key)
    _route(ins.insights_corpus_sentiment, session, query="harbour")
    assert keys and keys[-1].endswith(f"|segments={first}")


def test_a_shared_copy_the_search_listed_is_counted_as_the_list_shows_it(corpus, session):
    """A shared-file row at a segment's id that alone matched is listed as the shared file's; the figures count that row."""
    from src.api.main import _query_articles
    from src.database.models import Article

    _main_id, _one, two = corpus
    u = "https://7.test/copy"
    session.add(Article(id=two[1], url=u, canonical_url=u, source_id=7, title="zebra copy", content="zebra zebra",
                        hash="copyhash", language="en"))
    session.commit()
    ids, _t, files = _resolve(session, query="zebra")
    rows, _n = _query_articles(session, query="zebra", source=None, start_date=None, end_date=None, language=None,
                               tags=None, limit=50, offset=0)
    assert ids == [two[1]] and [r.source_id for r in rows] == [7]
    assert files is not None and files.where == {}
    srcs = q.corpus_source_language_facets(session, article_ids=ids, files=files)["sources"]
    assert [s["source_id"] for s in srcs] == [7]


def test_a_stand_in_is_recognised_in_its_own_file(corpus, session, data):
    import sqlite3

    from src.database.stand_in import ARTICLE_HASH_PREFIX

    main_id, one, _two = corpus
    # the segment's second article becomes a stand-in (a salvage place-holder): out of an explicit set, like a shared one
    con = sqlite3.connect(next(data.rglob("seg-1.db")))
    con.execute("UPDATE articles SET hash = ? WHERE id = ?", (ARTICLE_HASH_PREFIX + "12)", one[1]))
    con.commit()
    con.close()
    ids, total, files = _resolve(session, ids=[main_id, *one])
    assert ids == [main_id, one[0]] and total == 2 and files is not None and files.stand_ins == {one[1]}


def test_the_shared_file_routes_keep_their_warm_keys(corpus, session, monkeypatch):
    import src.api.insights as ins

    seen: list = []
    monkeypatch.setattr(ins, "_cached", lambda bkey, fn, **k: seen.append(bkey) or {"ok": 1})
    monkeypatch.setattr(ins, "_bind_key", lambda db, key: key)
    k = ins.top_key(days=None, country=None, kind=None, limit=20, group=True, tl=None)
    ins._deadlined(session, k, lambda: {})
    assert seen == [k], "a route that reads the shared file alone keeps the key its warmer stores under"


def test_a_lower_bound_from_an_unreadable_segment_is_not_cached(corpus, session, monkeypatch):
    import src.api.insights as ins

    ins._read_cache.clear()
    real = segment_search.fan_out

    def without_two(seg_set, fn, segs=None, *, watch=None):
        got, missed = real(seg_set, fn, segs=[s for s in (segs if segs is not None else [1, 2]) if s != 2], watch=watch)
        return got, sorted({*missed, *([2] if segs is None or 2 in segs else [])}, reverse=True)

    monkeypatch.setattr(segment_search, "fan_out", without_two)
    first = _route(ins.insights_corpus_sentiment, session, query="harbour")
    assert first["total_exact"] is False and first["segments_not_read"] >= 1 and first["cached"] is False
    monkeypatch.setattr(segment_search, "fan_out", real)
    again = _route(ins.insights_corpus_sentiment, session, query="harbour")
    assert again["total_exact"] is True and again["cached"] is False and again["total_matched"] == 4


def test_a_segment_set_closing_after_the_search_leaves_its_ids_out_and_says_so(corpus, session, monkeypatch):
    """The set closes between the search and the figures: the ids the list read in a segment are in no figure (never the
    shared-file row at the same id), and the payload says the figures are a lower bound."""
    import src.api.insights as ins
    from src.database.models import Article, KeywordMention

    main_id, one, two = corpus
    u = "https://7.test/copy"
    session.add(Article(id=two[0], url=u, canonical_url=u, source_id=7, title="copy", content="c", hash="copyhash",
                        language="en"))
    session.flush()
    session.add(KeywordMention(keyword_id=3, article_id=two[0], source_id=7, count=50))
    session.commit()
    real_active = segment_search.active
    closed = {"v": False}
    monkeypatch.setattr(segment_search, "active", lambda: None if closed["v"] else real_active())
    real_memo = ins._memoised_resolution

    def memo(db, key, resolve):
        out = real_memo(db, key, resolve)
        closed["v"] = True
        return out

    monkeypatch.setattr(ins, "_memoised_resolution", memo)
    capped: dict = {}
    ids, _total, files = _resolve(session, query="harbour", capped=capped)
    assert files is not None and files.missed and capped["segments_not_read"] == len(files.missed)
    (term,) = q.corpus_keywords(session, article_ids=ids, files=files)["terms"]
    assert term["mentions"] == 1 and term["articles"] == 1, "only the shared file's own match is counted"
