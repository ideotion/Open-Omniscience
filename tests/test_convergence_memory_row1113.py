"""Row 1113: the convergence scan streams its place rows and loads only the dates it can use; the result is unchanged.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Field evidence (the 12-16 diagnostics of a 1.88 M-article store): ``find_convergences`` held every place row of the corpus
as a Python tuple, then every date of every article with a place, and applied the lookback only after both loads. It was
at the top of the memory snapshots before the OOM kills (the alert strip's refresh, the Home briefing producers).

The GOLDEN test runs the scan as it was before the change (kept below, verbatim but for its docstring) and the scan as it
is now over the same seeded corpora, for several windows and lookbacks, and asserts the two answers are EQUAL: the same
spans in the same order, the same counts, the same baseline shares and denominators, the same names and coordinates. The
corpora are built to reach the places where a careless rewrite would differ: several spellings of one country, a city
whose first row has no coordinates, a name whose case differs between rows, two place rows of one article under one
identity, rejected and future dates, dates before the lookback, a stand-in and a quarantined article.
"""

from __future__ import annotations

import random
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy.orm import sessionmaker

from src.analytics import convergence
from src.analytics.convergence import (
    CONVERGENCE_CAVEAT,
    CONVERGENCE_METHOD,
    ConvergenceCluster,
    _chunks,
    _drop_country_spans_explained_by_a_city,
    _empty,
    _greedy_windows,
    _merge_contiguous_windows,
    find_convergences,
    shared_origin_detail,
)
from src.analytics.link_reading import of_articles
from src.analytics.quarantine_scope import not_counted
from src.database.models import (
    Article,
    ArticleLink,
    ArticleMentionedDate,
    ArticleMentionedPlace,
    Base,
    Source,
)
from src.database.stand_in import ARTICLE_HASH_PREFIX, not_a_stand_in_article_id
from tests._app_engine import app_sqlite_engine

TODAY = date(2026, 12, 1)

def _ref_window_dates_for_articles(
    session, article_ids: list[int]
) -> dict[int, list[date]]:
    """Map article_id -> its non-rejected mentioned event dates (deduced)."""
    out: dict[int, list[date]] = defaultdict(list)
    for chunk in _chunks(article_ids):
        rows = (
            session.query(
                ArticleMentionedDate.article_id, ArticleMentionedDate.mentioned_on
            )
            .filter(
                ArticleMentionedDate.article_id.in_(chunk),
                ArticleMentionedDate.mentioned_on.isnot(None),
                ArticleMentionedDate.status != "rejected",
            )
            .all()
        )
        for aid, on in rows:
            if on is not None:
                out[aid].append(on)
    return out


def _reference_find_convergences(
    session,
    *,
    window_days: int = 7,
    lookback_days: int | None = None,
    min_articles: int = 3,
    min_sources: int = 2,
    limit: int = 12,
    today: date | None = None,
) -> dict:
    """The scan as it was before row 1113, kept verbatim but for its docstring."""
    today = today or date.today()
    from src.analytics.place_identity import place_identity

    # 1) Pull the deduced place rows (small columns only — the SQLCipher lesson:
    #    never drag whole article rows through the codec for an aggregate).
    place_rows = session.query(
        ArticleMentionedPlace.article_id,
        ArticleMentionedPlace.name,
        ArticleMentionedPlace.country,
        ArticleMentionedPlace.kind,
        ArticleMentionedPlace.lat,
        ArticleMentionedPlace.lon,
    ).filter(
        # The place rows a salvage copy kept for a lost article stay in the table: the stand-in is no article and its placeholder source is no
        # independent outlet, so it never reaches the independence gate (it would have passed one real source plus a stand-in).
        not_a_stand_in_article_id(ArticleMentionedPlace.article_id),
        not_counted(ArticleMentionedPlace.article_id),  # R831
    ).all()
    if not place_rows:
        return _empty(window_days, min_articles, min_sources)

    # Place identity (C2): country-level mentions key on the resolved country CODE
    # (never the free-text name); a city keeps its own identity under its country.
    place_articles: dict[str, set[int]] = defaultdict(set)
    place_meta: dict[str, dict] = {}
    for aid, name, country, kind, lat, lon in place_rows:
        pkey, display = place_identity(name, country, kind)
        if not display or display == "?":
            continue
        place_articles[pkey].add(aid)
        meta = place_meta.setdefault(
            pkey,
            {"name": display, "country": (country or "").lower() or None,
             "kind": kind, "lat": None, "lon": None},
        )
        if meta["lat"] is None and lat is not None and lon is not None:
            meta["lat"], meta["lon"] = lat, lon
            meta["kind"] = kind or meta["kind"]

    # 2) Event dates for the candidate articles (deduced; rejected excluded).
    all_article_ids = sorted({a for ids in place_articles.values() for a in ids})
    dates_by_article = _ref_window_dates_for_articles(session, all_article_ids)
    if not dates_by_article:
        return _empty(window_days, min_articles, min_sources, scanned=len(place_articles))

    cutoff = today - timedelta(days=lookback_days) if lookback_days else None

    # 3) For each place, window its dated articles (UNFILTERED by size), then merge
    #    contiguous windows into SPANS (C3) — the min_articles/min_sources gate is
    #    applied to the SPAN's union set below, not to an individual slice.
    candidate_spans: list[tuple[str, list[tuple[date, date, set[int]]]]] = []
    for key, article_ids in place_articles.items():
        items: list[tuple[int, date]] = []
        for aid in article_ids:
            for d in dates_by_article.get(aid, ()):
                if cutoff is not None and d < cutoff:
                    continue
                items.append((aid, d))
        windows = _greedy_windows(items, window_days=window_days)
        for span_steps in _merge_contiguous_windows(windows, merge_gap_days=window_days):
            candidate_spans.append((key, span_steps))

    if not candidate_spans:
        return _empty(window_days, min_articles, min_sources, scanned=len(place_articles))

    # 4) Resolve source identity for the independence measure (small columns).
    need_ids = sorted({a for _, steps in candidate_spans for _, _, ids in steps for a in ids})
    # The independence unit is the OUTLET (row J, R146): a source is keyed on (domain, feed), and two feeds of one site
    # are one voice. ``src_of`` carries the outlet's oldest source id, ``src_name`` its oldest source's name.
    from src.database.outlet import OutletMap

    outlets = OutletMap(session)
    src_of: dict[int, int | None] = {}
    src_name: dict[int, str | None] = {}
    src_country: dict[int, str | None] = {}
    for chunk in _chunks(need_ids):
        for aid, sid, sname, sdomain, scountry in (
            session.query(Article.id, Article.source_id, Source.name, Source.domain, Source.country)
            .outerjoin(Source, Source.id == Article.source_id)
            .filter(Article.id.in_(chunk))
            .all()
        ):
            src_of[aid] = outlets.primary_id(sid) if sid is not None else None
            src_name[aid] = outlets.label(sid, sname, sdomain) if sname else None
            src_country[aid] = (scountry or "").lower() or None

    clusters: list[ConvergenceCluster] = []
    for key, span_steps in candidate_spans:
        union_ids: set[int] = set()
        for _, _, ids in span_steps:
            union_ids |= ids
        ids_sorted = sorted(union_ids)
        source_ids = {src_of.get(a) for a in ids_sorted}
        source_ids.discard(None)
        distinct_sources = len(source_ids)
        if distinct_sources < min_sources or len(ids_sorted) < min_articles:
            continue  # the independence + volume gates, applied to the SPAN
        names = sorted({n for a in ids_sorted if (n := src_name.get(a))})
        countries: dict[str, int] = {}
        for cc in {src_country.get(a) for a in ids_sorted}:
            if cc:
                countries[cc] = len({a for a in ids_sorted if src_country.get(a) == cc})
        shared = shared_origin_detail(session, ids_sorted)
        shared_n, shared_examples = shared["count"], shared["examples"]
        meta = place_meta[key]

        steps_out = [
            {
                "window_start": wmin.isoformat(),
                "window_end": wmax.isoformat(),
                "article_ids": sorted(ids),
                "n_articles": len(ids),
                "distinct_sources": len({src_of.get(a) for a in ids if src_of.get(a) is not None}),
            }
            for wmin, wmax, ids in span_steps
        ]
        step_sizes = [len(ids) for _, _, ids in span_steps]
        peak_idx = step_sizes.index(max(step_sizes))
        full_start = min(wmin for wmin, _, _ in span_steps)
        full_end = max(wmax for _, wmax, _ in span_steps)

        place_total = len(place_articles[key])
        baseline_share = round(len(ids_sorted) / place_total, 4) if place_total else 0.0

        clusters.append(
            ConvergenceCluster(
                place=meta["name"],
                place_country=meta["country"],
                place_kind=meta["kind"],
                lat=meta["lat"],
                lon=meta["lon"],
                window_start=full_start.isoformat(),
                window_end=full_end.isoformat(),
                n_articles=len(ids_sorted),
                distinct_sources=distinct_sources,
                source_names=names,
                source_countries=countries,
                article_ids=ids_sorted,
                shared_origin_links=shared_n,
                shared_origin_examples=shared_examples,
                shared_origin_furniture_links=shared["furniture_count"],
                steps=steps_out,
                peak_step_index=peak_idx,
                includes_future_mentions=full_end > today,
                baseline_share=baseline_share,
                place_total_mentions=place_total,
            )
        )

    clusters = _drop_country_spans_explained_by_a_city(clusters)

    # Order by deviation from each place's own baseline share (C4) — a
    # suddenly-converged-upon place outranks a hub country at its normal
    # saturation; ties break on independence, then volume. Full recall: nothing
    # is gated out by this ordering, only by the structural bars above.
    clusters.sort(key=lambda c: (-c.baseline_share, -c.distinct_sources, -c.n_articles))
    return {
        "clusters": [{**c.to_dict(), "link_reading": of_articles(session, c.article_ids)} for c in clusters[:limit]],
        "clusters_total": len(clusters),
        "scanned_places": len(place_articles),
        "window_days": window_days,
        "min_articles": min_articles,
        "min_sources": min_sources,
        "method": CONVERGENCE_METHOD,
        "caveat": CONVERGENCE_CAVEAT,
    }




_PLACES = [
    ("United States", "us", "country", None, None),
    ("USA", "us", "country", 38.0, -97.0),
    ("America", "us", "country", 39.0, -98.0),
    ("Allemagne", "de", "country", None, None),
    ("Deutschland", "de", "country", 51.0, 10.0),
    ("Paris", "fr", "city", None, None),
    ("PARIS", "fr", "city", 48.85, 2.35),
    ("Paris", "us", "city", 33.66, -95.55),
    ("Gaza", "ps", "city", 31.5, 34.45),
    ("Berlin", "de", None, 52.5, 13.4),
    ("Lyon", "fr", "city", 45.76, None),
    ("?", None, None, None, None),
    ("", None, "city", None, None),
]


def _seed(s, seed: int) -> None:
    rnd = random.Random(seed)
    sources = [Source(id=i, name=f"S{i}", domain=f"s{i % 5}.test", country=rnd.choice(["fr", "us", "de", None]),
                      rss_url=f"https://s{i % 5}.test/feed{i}") for i in range(1, 9)]
    s.add_all(sources)
    s.flush()
    n = 260
    for aid in range(1, n + 1):
        hash_ = f"h{aid:06d}"
        s.add(Article(id=aid, url=f"https://x.test/{aid}", canonical_url=f"https://x.test/{aid}",
                      source_id=rnd.randint(1, 8), title=f"T{aid}", content="body", hash=hash_, language="en",
                      published_at=datetime(2026, 1, 1, tzinfo=UTC), created_at=datetime(2026, 1, 1, tzinfo=UTC),
                      quarantined=(aid % 97 == 0)))
    s.flush()
    rows = []
    for aid in range(1, n + 1):
        for name, country, kind, lat, lon in rnd.sample(_PLACES, rnd.randint(1, 4)):
            rows.append((aid, name, country, kind, lat, lon))
    rnd.shuffle(rows)  # the row order decides which row names a place first; the two scans must agree on it
    seen = set()
    for aid, name, country, kind, lat, lon in rows:
        if (aid, name) in seen:
            continue
        seen.add((aid, name))
        s.add(ArticleMentionedPlace(article_id=aid, name=name, country=country, kind=kind, mentions=1, lat=lat, lon=lon,
                                    extractor="lexical-v1"))
    for aid in range(1, n + 1):
        days = set()
        for _ in range(rnd.randint(0, 4)):
            # Clustered around a few event days, some in the future, some long before any lookback.
            anchor = rnd.choice([TODAY - timedelta(days=d) for d in (2, 9, 20, 40, 300, 4000)] + [TODAY + timedelta(days=5)])
            on = anchor + timedelta(days=rnd.randint(-6, 6))
            if on in days:
                continue
            days.add(on)
            s.add(ArticleMentionedDate(article_id=aid, mentioned_on=on, precision="day", extractor="dateextract",
                                       status=rnd.choice(["candidate", "candidate", "confirmed", "rejected"])))
    for aid in range(1, n + 1, 3):
        for u in rnd.sample(range(12), 2):
            s.add(ArticleLink(article_id=aid, url=f"https://o.test/{u}", normalized_url=f"https://o.test/{u}"))
    s.commit()


@pytest.fixture()
def session():
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, future=True)()


@pytest.mark.parametrize("seed", [1, 2, 3])
@pytest.mark.parametrize(
    "kw",
    [
        {},
        {"lookback_days": 45},
        {"lookback_days": 15, "window_days": 3},
        {"lookback_days": 400, "min_articles": 2, "min_sources": 1, "limit": 100},
        {"window_days": 14, "limit": 100},
    ],
    ids=["briefing-default", "alert-strip", "short", "loose", "wide"],
)
@pytest.mark.parametrize("page", [5000, 7, 1], ids=["one-page", "many-pages", "row-per-page"])
def test_the_scan_answers_exactly_what_it_answered_before(session, monkeypatch, seed, kw, page):
    """``page`` is the size of one place-row statement: the seeded corpus fits one page at the shipped size, so small
    pages make the keyset paging itself (every boundary, the last short page) answer the same."""
    monkeypatch.setattr(convergence, "_PLACE_BATCH", page)
    _seed(session, seed)
    before = _reference_find_convergences(session, today=TODAY, **kw)
    after = find_convergences(session, today=TODAY, **kw)
    assert after == before
    assert before["clusters"], "the corpus produced spans to compare"


def test_a_stand_in_and_a_quarantined_article_stay_out(session):
    """Two twins of a member article, with its source, places and dates: an ordinary one, which joins the member's
    spans, and a stand-in (the salvage hash, NOT quarantined, so only the stand-in filter can leave it out)."""
    _seed(session, 4)
    gates = {"today": TODAY, "min_articles": 1, "min_sources": 1, "limit": 10_000}
    out = find_convergences(session, **gates)
    members = {a for c in out["clusters"] for a in c["article_ids"]}
    assert members and not {a for a in members if a % 97 == 0}, "a quarantined article is never a member"
    model = min(members)
    src = session.get(Article, model).source_id
    places = session.query(ArticleMentionedPlace).filter_by(article_id=model).all()
    dates = session.query(ArticleMentionedDate).filter_by(article_id=model).all()
    for twin, hash_ in ((9001, "h-twin"), (9002, ARTICLE_HASH_PREFIX + "1)")):
        session.add(Article(id=twin, url=f"https://x.test/{twin}", canonical_url=f"https://x.test/{twin}", source_id=src,
                            title="T", content="body", hash=hash_, language="en",
                            published_at=datetime(2026, 1, 1, tzinfo=UTC), created_at=datetime(2026, 1, 1, tzinfo=UTC)))
        session.flush()
        for p in places:
            session.add(ArticleMentionedPlace(article_id=twin, name=p.name, country=p.country, kind=p.kind, mentions=1,
                                              lat=p.lat, lon=p.lon, extractor="lexical-v1"))
        for d in dates:
            session.add(ArticleMentionedDate(article_id=twin, mentioned_on=d.mentioned_on, precision=d.precision,
                                             extractor="dateextract", status=d.status))
    session.commit()
    out = find_convergences(session, **gates)
    members = {a for c in out["clusters"] for a in c["article_ids"]}
    assert 9001 in members, "the ordinary twin joins the member's spans"
    assert 9002 not in members, "a stand-in is never a member"
    assert out == _reference_find_convergences(session, **gates)


def test_the_date_read_leaves_out_what_the_lookback_cannot_use(session, monkeypatch):
    """The lookback is applied in SQL: no date before it reaches Python."""
    _seed(session, 5)
    seen: list = []
    real = convergence._window_dates_for_articles

    def spy(sess, ids, **kw):
        got = real(sess, ids, **kw)
        seen.append((kw.get("since"), [d for a in ids for d in got.get(a, ())]))
        return got

    monkeypatch.setattr(convergence, "_window_dates_for_articles", spy)
    find_convergences(session, today=TODAY, lookback_days=45)
    (since, dates), = seen
    assert since == TODAY - timedelta(days=45)
    assert dates and min(dates) >= since


def _seed_many(s, n_articles: int) -> None:
    """A corpus with many place rows and few dates in the lookback: the shape of a large store's alert-strip scan."""
    rnd = random.Random(7)
    con = s.connection()
    con.exec_driver_sql("INSERT INTO sources (id, name, domain) VALUES (1, 'A', 'a.test'), (2, 'B', 'b.test')")
    con.exec_driver_sql(
        "INSERT INTO articles (id, url, canonical_url, source_id, title, content, hash, language) VALUES (?,?,?,?,?,?,?,?)",
        [(a, f"https://x.test/{a}", f"https://x.test/{a}", 1 + (a // 50) % 2, "t", "b", f"h{a:08d}", "en")
         for a in range(1, n_articles + 1)],
    )
    names = [f"Town{i}" for i in range(400)]
    con.exec_driver_sql(
        "INSERT INTO article_mentioned_places (article_id, name, country, kind, mentions, lat, lon) VALUES (?,?,?,?,?,?,?)",
        [(a, n, "fr", "city", 1, 1.0, 2.0) for a in range(1, n_articles + 1) for n in rnd.sample(names, 4)],
    )
    con.exec_driver_sql(
        "INSERT INTO article_mentioned_dates (article_id, mentioned_on, precision, status) VALUES (?,?,?,?)",
        [(a, (TODAY - timedelta(days=(3 + d if a % 50 == 0 else 2000 + d))).isoformat(), "day", "candidate")
         for a in range(1, n_articles + 1) for d in range(3)],
    )
    s.commit()


def test_the_scan_holds_far_less_memory_than_before(session):
    """Measured with tracemalloc on the same corpus: the old scan's peak, then the new one's. The new scan does not hold
    every place row as a tuple, nor the dates the lookback cannot use."""
    import gc
    import tracemalloc

    _seed_many(session, 20_000)

    def peak(fn) -> tuple[int, dict]:
        gc.collect()
        tracemalloc.start()
        try:
            out = fn(session, today=TODAY, lookback_days=45)
            return tracemalloc.get_traced_memory()[1], out
        finally:
            tracemalloc.stop()

    before, old = peak(_reference_find_convergences)
    after, new = peak(find_convergences)
    assert new == old
    assert after < before / 2, (before, after)


def test_under_the_alert_refresh_read_hook_each_page_is_its_own_statement(session, monkeypatch):
    """The alert strip's refresh runs every statement through the row 789 hook, which fetches a statement's whole result
    before handing it on: the place rows must arrive as several bounded statements there, not as one streamed cursor,
    and the answer must be the one the plain scan gives."""
    from src.analytics.poll_cache import _one_bounded_read_at_a_time

    monkeypatch.setattr(convergence, "_PLACE_BATCH", 50)
    _seed(session, 6)
    plain = find_convergences(session, today=TODAY, lookback_days=45)
    place_reads: list[str] = []

    def count(state):  # type: ignore[no-untyped-def]
        sql = str(state.statement)
        if "article_mentioned_places" in sql and "LIMIT" in sql:
            place_reads.append(sql)

    from sqlalchemy import event

    event.listen(session, "do_orm_execute", count)
    try:
        with _one_bounded_read_at_a_time(session):
            hooked = find_convergences(session, today=TODAY, lookback_days=45)
    finally:
        event.remove(session, "do_orm_execute", count)
    assert hooked == plain
    n_rows = session.query(ArticleMentionedPlace).count()
    assert len(place_reads) >= n_rows // 50 > 1, (len(place_reads), n_rows)
