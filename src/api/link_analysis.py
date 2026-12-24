"""
Read-only link / co-citation analysis over ``article_links``.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Honest aggregation only — counts of who cites what, nothing scored or judged. This
answers "which articles cite the same source" and "what links are most-cited"
(see docs/DESIGN.md). It is NOT the quarantined, fabricated
"credibility/relationship" link analyzer (see docs/HISTORY.md); it surfaces
structure for the user, who decides.

Outbound external links are populated on ingest (see
``src/ingest/pipeline.py:_maybe_index_links``). Empty until articles with links
are ingested.
"""

from __future__ import annotations

import heapq
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from itertools import groupby
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import desc, func
from sqlalchemy.orm import Session

from src.analytics.link_furniture import METHOD as FURNITURE_METHOD
from src.analytics.link_furniture import furniture_pairs
from src.api.search_filters import AdvancedSearch, advanced_search_params
from src.catalog.normalize import registrable_domain
from src.database.models import Article, ArticleLink, Source
from src.database.outlet import OutletMap, outlet_expr, outlets_unhealed
from src.database.session import get_db
from src.database.source_names import shown_source_name
from src.database.stand_in import not_a_stand_in_article_id, stand_in_article_ids

router = APIRouter(prefix="/api/links", tags=["links"])


def _cutoff(days: int | None) -> datetime | None:
    return datetime.now(UTC) - timedelta(days=days) if days else None


@router.get("/stats")
def stats(db: Session = Depends(get_db)) -> dict:
    """Corpus-wide link totals (all real COUNT(*) — nothing estimated).

    S2.4 guard: three COUNT/COUNT(DISTINCT) over the whole ArticleLink table — at
    scale each is a corpus-scaled scan, so it runs under the admission cap +
    statement deadline (never a frozen worker; a runaway aborts to 503)."""
    from src.analytics.quarantine_scope import not_counted
    from src.api.heavy import guarded_read

    counted = not_counted(ArticleLink.article_id)  # R831: two index-only subqueries per scan
    return guarded_read(db, "links-stats", lambda: {
        "external_links": db.query(func.count(ArticleLink.id)).filter(counted).scalar() or 0,
        "distinct_links": db.query(func.count(func.distinct(ArticleLink.normalized_url))).filter(counted).scalar()
        or 0,
        "articles_with_links": db.query(func.count(func.distinct(ArticleLink.article_id))).filter(counted).scalar()
        or 0,
    })


@router.get("/top-cited")
def top_cited(
    by: str = Query("url", pattern="^(url|domain)$"),
    window_days: int | None = Query(None, ge=1, le=3650),
    min_citations: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
) -> dict:
    """Most-cited external links (``by=url``) or domains (``by=domain``).

    "Citations" = number of *distinct articles* in the corpus that link to it — a
    citation-graph trend signal grounded in what reporters actually reference.
    """
    # S2.4 guard: the by=domain path reads the WHOLE ArticleLink table, in id-ordered
    # chunks (it materialised all of it into Python until 2026-09-26, an OOM risk at
    # scale); the by=url path is a corpus-scaled GROUP BY. guarded_read caps concurrency,
    # and its statement deadline interrupts a runaway scan, on time or on memory.
    from src.analytics.quarantine_scope import not_counted
    from src.api.heavy import guarded_read

    key = f"top-cited|{by}|{window_days}|{min_citations}|{limit}"

    def _compute() -> dict:
        cutoff = _cutoff(window_days)
        if by == "url":
            q = db.query(
                ArticleLink.normalized_url.label("nu"),
                func.count(func.distinct(ArticleLink.article_id)).label("citations"),
                func.max(ArticleLink.url).label("sample_url"),
                func.max(ArticleLink.link_text).label("sample_text"),
            ).filter(not_counted(ArticleLink.article_id))  # R831
            if cutoff is not None:
                q = q.join(Article, ArticleLink.article_id == Article.id).filter(
                    func.coalesce(Article.published_at, Article.created_at) >= cutoff
                )
            q = (
                q.group_by(ArticleLink.normalized_url)
                .having(func.count(func.distinct(ArticleLink.article_id)) >= min_citations)
                .order_by(desc("citations"))
                .limit(limit)
            )
            items = [
                {
                    "normalized_url": r.nu,
                    "sample_url": r.sample_url,
                    "link_text": r.sample_text,
                    "domain": registrable_domain(r.nu),
                    "citations": r.citations,
                }
                for r in q.all()
            ]
            return {"by": "url", "window_days": window_days, "items": items}

        # by == "domain": parse the registrable domain in Python (portable across SQLite).
        # Read in id-ordered chunks, never one ``.all()`` of every (url, article) pair.
        # The per-domain SETS are what count distinct articles, so the SQL DISTINCT the
        # whole-table read used is not needed for the answer: a repeated pair adds an
        # article id that is already there.
        from src.database.query import keyset_scan

        pairs = db.query(ArticleLink.id, ArticleLink.normalized_url, ArticleLink.article_id).filter(
            not_counted(ArticleLink.article_id)  # R831
        )
        if cutoff is not None:
            pairs = pairs.join(Article, ArticleLink.article_id == Article.id).filter(
                func.coalesce(Article.published_at, Article.created_at) >= cutoff
            )
        by_domain: dict[str, set[int]] = defaultdict(set)
        for _link_id, nu, aid in keyset_scan(pairs, ArticleLink.id):
            dom = registrable_domain(nu)
            if dom:
                by_domain[dom].add(aid)
        rows: list[dict[str, Any]] = [
            {"domain": d, "citations": len(ids)}
            for d, ids in by_domain.items()
            if len(ids) >= min_citations
        ]
        # Ties by name, so the cut at ``limit`` does not depend on scan order.
        items = sorted(rows, key=lambda x: (-x["citations"], x["domain"]))[:limit]
        return {"by": "domain", "window_days": window_days, "items": items}

    return guarded_read(db, key, _compute)


@router.get("/corpus")
def corpus_links(
    query: str | None = None,
    source: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    language: str | None = None,
    tags: str | None = None,
    article_ids: str | None = Query(None, description="explicit article-id set (exact card corpus)"),
    min_citations: int = Query(2, ge=1, le=100),
    limit: int = Query(40, ge=1, le=200),
    cap: int = Query(1000, ge=1, le=5000),
    adv: AdvancedSearch = Depends(advanced_search_params),
    db: Session = Depends(get_db),
) -> dict:
    """Outbound links SHARED across the analysis corpus (an explicit article-id set or
    the search) — the Links tab. Surfaces shared-ORIGIN structure: a URL cited by
    several of the articles. Convergence corroborates ONLY when the paths are
    independent -- several articles citing the SAME origin are one source wearing
    several hats, NOT independent confirmation. Counts only; bounded to ``cap``
    (disclosed via ``total_matched``/``capped``)."""
    from src.api.insights import _resolve_corpus, corpus_files_flags, total_flags

    _capped: dict = {}  # R864, row 511
    _files: list = []  # R826 stage 4f part 3b: the corpus is resolved over every file, each article's source read in its own
    ids, total = _resolve_corpus(
        db, article_ids, capped=_capped, query=query, source=source, start_date=start_date,
        end_date=end_date, language=language, tags=tags, cap=cap, adv=adv, files_out=_files)
    from src.analytics.quarantine_scope import split_not_screened

    resolved = len(ids)
    ids, not_yet = split_not_screened(db, ids)  # R830 group D: the figure leaves queued results out, says how many
    items: list[dict] = []
    furniture_items: list[dict] = []
    totals = {"items": 0, "furniture": 0}
    files = _files[0] if _files else None
    if ids:
        items, furniture_items = _shared_links(db, ids, min_citations=min_citations, limit=limit, totals=totals,
                                               files=files)
        if files is not None and files.missed:
            ids = files.readable(ids)  # an article whose source could not be read is in no count (``_shared_links``)
    corpus_files_flags(_files, _capped)
    return {
        "n_articles": len(ids),
        # Row 404: the lists are cut at ``limit``; these say how many there are in all.
        "items_total": totals["items"],
        "furniture_total": totals["furniture"],
        "truncated": totals["items"] > len(items) or totals["furniture"] > len(furniture_items),
        "total_matched": total,
        **total_flags(_capped),  # R864, row 511: "At least N" past the candidate cap
        "capped": total > resolved,
        "not_counted_yet": not_yet,
        "min_citations": min_citations,
        "items": items,
        # Row 99: a link an outlet carries on most of its pages is its footer, not a citation; listed apart, never dropped.
        "furniture_items": furniture_items,
        "furniture_method": FURNITURE_METHOD,
        "method": (
            "Outbound URLs cited by at least min_citations of the matched articles, "
            "with the distinct-article and distinct-source counts side by side."
        ),
        "caveat": (
            "Shared-origin structure, counts only. Several articles citing the SAME "
            "link are not independent confirmation -- one origin, several echoes. "
            "Citing sources is the count that bounds how many independent paths there "
            "could be; even distinct outlets may still share an upstream origin this "
            "view cannot see."
        ),
    }


def _shared_links(
    db: Session, ids: list[int], *, min_citations: int, limit: int, totals: dict | None = None, files: Any = None
) -> tuple[list[dict], list[dict]]:
    """The Links tab's rows, with each outlet's page furniture taken out of the counts and listed apart (row 99).

    A link counts as cited by an article only when that article's source does not carry it as furniture
    (``link_furniture.furniture_pairs``, the reader's own measure). A URL that falls under ``min_citations`` once its
    furniture carriers are left out goes to the second list, with both counts, so nothing disappears unexplained.
    """
    if files is not None and files.spans_segments(ids):
        # R826 stage 4f part 3b, R906: an article's links and its source are read in its own file, so an article of a
        # segment that cannot be read is left out of every count.
        owners = _owners_in_every_file(db, files, ids)
        ids = [i for i in ids if i in owners]
        if not ids:
            return [], []
        pairs = _link_pairs_in_every_file(db, files, ids)
        if files.missed:  # a segment that failed while its links were read: its articles are in no count
            ids = files.readable(ids)
            kept_ids = set(ids)
            pairs = {nu: aids & kept_ids for nu, aids in pairs.items()}
        # The cut at ``min_citations`` is made on the distinct articles of EVERY file together, never per file: a URL cited
        # once in each of two files is cited twice (an article lives in one file, so the sets are disjoint).
        candidates = [nu for nu, aids in pairs.items() if len(aids) >= min_citations]
        if not candidates:
            return [], []
    else:
        owners = None
        pairs = None
        cit = func.count(func.distinct(ArticleLink.article_id))
        # The candidate URLs: cited by at least min_citations of the set before anything is left out. The cut at
        # ``limit`` is applied only AFTER the furniture is taken out, so a footer link cannot push a real citation off.
        candidates = [
            str(u)
            for (u,) in db.query(ArticleLink.normalized_url)
            .filter(ArticleLink.article_id.in_(ids), ArticleLink.normalized_url.isnot(None))
            .group_by(ArticleLink.normalized_url)
            .having(cit >= min_citations)
            .all()
            if u
        ]
        if not candidates:
            return [], []
    # DISTINCT CITING SOURCES, alongside distinct citing ARTICLES. The two counts
    # are what separate echo from corroboration, and only the pair can say which:
    # five articles from one outlet citing a page is one voice; five articles from
    # five outlets is five paths that merely happen to share this origin.
    # OUTLETS, not feeds: two feeds of one site are one voice (row J, R146).
    outlet = outlet_expr(Article.source_id, Source.outlet_id, unhealed=outlets_unhealed(db))
    owner: dict[int, tuple[int | None, Any]] = dict(owners or {})
    for i in range(0, len(ids) if owners is None else 0, 500):
        for aid, sid, out_key in (
            db.query(Article.id, Article.source_id, outlet)
            .outerjoin(Source, Source.id == Article.source_id)
            .filter(Article.id.in_(ids[i : i + 500]))
            .all()
        ):
            owner[int(aid)] = (sid, out_key)
    wanted = set(candidates)
    carriers: dict[str, set[int]] = {}
    if pairs is not None:
        carriers = {nu: aids for nu, aids in pairs.items() if nu in wanted}
    # Read from the ARTICLE side, two narrow columns through the covering (article_id, normalized_url) index, and keep
    # only the candidate URLs: going in by URL instead reads every link of every popular URL in the whole corpus.
    for i in range(0, len(ids) if pairs is None else 0, 500):
        for nu, aid in (
            db.query(ArticleLink.normalized_url, ArticleLink.article_id)
            .filter(ArticleLink.article_id.in_(ids[i : i + 500]), ArticleLink.normalized_url.isnot(None))
            .all()
        ):
            if nu in wanted:
                carriers.setdefault(str(nu), set()).add(int(aid))
    furniture = furniture_pairs(db, ((owner.get(a, (None, None))[0], nu) for nu, aids in carriers.items() for a in aids))
    kept: list[dict] = []
    apart: list[dict] = []
    for nu, aids in carriers.items():
        citing = [a for a in aids if (owner.get(a, (None, None))[0], nu) not in furniture]
        n_all, n_cit = len(aids), len(citing)
        n_src = len({owner.get(a, (None, None))[1] for a in citing})
        base = {"normalized_url": nu, "domain": registrable_domain(nu)}
        if n_cit >= min_citations:
            kept.append(
                {
                    **base,
                    "citations": n_cit,
                    "citing_sources": n_src,
                    "furniture_carriers": n_all - n_cit,
                    # A MACHINE-READABLE verdict, never prose: the caller renders it in the
                    # reader's own language. "distinct_sources" holds ONLY when every citing
                    # article comes from a different outlet -- one outlet citing a page twice
                    # makes the count of articles overstate the count of independent paths,
                    # so that case reads as single_origin, exactly like a lone outlet does.
                    "independence": "distinct_sources" if n_src > 1 and n_cit == n_src else "single_origin",
                }
            )
        else:
            apart.append({**base, "carried_by": n_all, "furniture_carriers": n_all - n_cit, "citations": n_cit,
                          "furniture_outlets": len({owner.get(a, (None, None))[1] for a in aids if a not in citing})})
    # Row 404 (anti-capping): how many of each list there are before the cut at ``limit``.
    if totals is not None:
        totals["items"], totals["furniture"] = len(kept), len(apart)
    # Ties by URL, so the cut at ``limit`` does not depend on scan order.
    kept = sorted(kept, key=lambda x: (-x["citations"], x["normalized_url"]))[:limit]
    apart = sorted(apart, key=lambda x: (-x["carried_by"], x["normalized_url"]))[:limit]
    # The sample address and link text, read only for the rows shown -- the same max() the grouped query took before.
    shown = [r["normalized_url"] for r in kept + apart]
    samples: dict[str, tuple[Any, Any]] = {}
    if pairs is not None:
        samples = _link_samples_in_every_file(db, files, ids, shown)
    for i in range(0, len(shown) if pairs is None else 0, 500):
        for nu, raw, text in (
            db.query(ArticleLink.normalized_url, func.max(ArticleLink.url), func.max(ArticleLink.link_text))
            .filter(ArticleLink.article_id.in_(ids), ArticleLink.normalized_url.in_(shown[i : i + 500]))
            .group_by(ArticleLink.normalized_url)
            .all()
        ):
            samples[str(nu)] = (raw, text)
    for r in kept + apart:
        r["sample_url"], r["link_text"] = samples.get(r["normalized_url"], (None, None))
    return kept, apart


def _owners_in_every_file(db: Session, files: Any, ids: list[int]) -> dict[int, tuple[int | None, Any]]:
    """``{article_id: (source_id, outlet key)}`` for every readable article: the source id from the article's own file, the
    outlet from the shared ``sources`` (the same ``outlet_expr`` the single-file join reads; a source row that is gone is its
    own outlet, as there)."""
    from src.analytics.corpus_files import article_source_ids

    sid_of = article_source_ids(db, files, ids)
    sids = sorted({s for s in sid_of.values() if s is not None})
    outlet = outlet_expr(Source.id, Source.outlet_id, unhealed=outlets_unhealed(db))
    key_of: dict[int, Any] = {}
    for i in range(0, len(sids), 500):
        for sid, out_key in db.query(Source.id, outlet).filter(Source.id.in_(sids[i : i + 500])).all():
            key_of[int(sid)] = out_key
    return {a: (s, (key_of.get(s, s) if s is not None else None)) for a, s in sid_of.items()}


def _link_pairs_in_every_file(db: Session, files: Any, ids: list[int]) -> dict[str, set[int]]:
    """``{normalized_url: {article ids citing it}}`` over ``ids``, each article's links read in its own file (R906: a
    segment article's links are in its segment's ``article_links``). The same covering ``(article_id, normalized_url)``
    read as the single-file path, once per file; a segment that fails is added to ``files.missed`` and gives none."""
    from sqlalchemy import select

    from src.analytics.corpus_files import per_file

    t = ArticleLink.__table__

    def fn(conn: Any, part_ids: list[int], _seg: int | None) -> list[tuple]:
        rows: list[tuple] = []
        for i in range(0, len(part_ids), 500):
            q = select(t.c.normalized_url, t.c.article_id).where(
                t.c.article_id.in_(part_ids[i : i + 500]), t.c.normalized_url.isnot(None))
            rows.extend(tuple(r) for r in conn.execute(q).fetchall())
        return rows

    out: dict[str, set[int]] = {}
    for rows in per_file(db, files, ids, fn):
        for nu, aid in rows:
            if nu:
                out.setdefault(str(nu), set()).add(int(aid))
    return out


def _link_samples_in_every_file(db: Session, files: Any, ids: list[int], shown: list[str]) -> dict[str, tuple[Any, Any]]:
    """``{normalized_url: (max url, max link text)}`` for the rows shown, over every file: the max of each file's max, as
    the single statement takes it (a file with no value gives none)."""
    from sqlalchemy import select

    from src.analytics.corpus_files import per_file

    t = ArticleLink.__table__

    def fn(conn: Any, part_ids: list[int], _seg: int | None) -> list[tuple]:
        rows: list[tuple] = []
        for i in range(0, len(part_ids), 500):
            for j in range(0, len(shown), 500):
                q = (
                    select(t.c.normalized_url, func.max(t.c.url), func.max(t.c.link_text))
                    .where(t.c.article_id.in_(part_ids[i : i + 500]), t.c.normalized_url.in_(shown[j : j + 500]))
                    .group_by(t.c.normalized_url)
                )
                rows.extend(tuple(r) for r in conn.execute(q).fetchall())
        return rows

    def _max(a: Any, b: Any) -> Any:
        return b if a is None else (a if b is None else max(a, b))

    # The counts were read in full before this: a segment failing here gives no sample text (None, or another file's), and
    # is NOT added to ``files.missed``, so no count and no "not read" changes for a sample (a copy takes the failure).
    from src.analytics.corpus_files import CorpusFiles

    mine = CorpusFiles(files.seg_set, where=files.where, missed=set(files.missed), stand_ins=files.stand_ins)
    out: dict[str, tuple[Any, Any]] = {}
    for rows in per_file(db, mine, ids, fn):
        for nu, raw, text in rows:
            cur = out.get(str(nu), (None, None))
            out[str(nu)] = (_max(cur[0], raw), _max(cur[1], text))
    return out


_OPEN_IDS_CAP = 5000
"""The analysis window's own cap (``openAnalysisForIds`` slices to 5000)."""


@router.get("/articles-by-link")
def articles_by_link(
    url: str | None = Query(None, description="a cited link (raw or normalized)"),
    domain: str | None = Query(None, description="a cited domain, e.g. reuters.com"),
    limit: int = Query(200, ge=1, le=1000),
    db: Session = Depends(get_db),
) -> dict:
    """Every article in the corpus that cites a given link (or domain).

    This is "assemble all articles talking about the same link" — the basis for
    spotting echo and tracing toward an original source. The user reads and judges.
    """
    if not url and not domain:
        raise HTTPException(status_code=400, detail="Provide ?url= or ?domain=")

    # S2.4 guard: the domain path materializes ArticleLink rows matching a LIKE
    # scan into Python (an OOM risk at scale). guarded_read's statement deadline
    # interrupts a runaway scan + the cap stops concurrent calls stacking.
    from src.api.heavy import guarded_read

    key = f"articles-by-link|{url or ''}|{domain or ''}|{limit}"

    def _compute() -> dict:
        if url:
            try:
                from src.services.link_analyzer import LinkExtractor

                norm = LinkExtractor().normalize_url(url)
            except Exception:  # noqa: BLE001 - normalisation is best-effort
                norm = url
            match = {"url": url, "normalized_url": norm}
            ids = [
                a
                for (a,) in db.query(ArticleLink.article_id)
                .filter(
                    (ArticleLink.normalized_url == norm)
                    | (ArticleLink.normalized_url == url)
                    | (ArticleLink.url == url)
                )
                .distinct()
                .all()
            ]
        else:
            # The endpoint refuses "neither url nor domain" above, so reaching the
            # else branch means `domain` is set. Stated with a cast (zero runtime)
            # rather than an assert, which `python -O` strips: the guarantee comes
            # from the guard outside this closure, not from a check repeated here.
            dom = cast(str, domain).strip().lower()
            match = {"domain": dom}
            # LIKE pre-filter, then exact registrable-domain check (avoids false hits).
            ids = sorted(
                {
                    aid
                    for (aid, nu) in db.query(ArticleLink.article_id, ArticleLink.normalized_url)
                    .filter(ArticleLink.normalized_url.like(f"%{dom}%"))
                    .all()
                    if registrable_domain(nu) == dom
                }
            )

        # The links a salvage copy kept for a lost article stay in the table, so the stand-in (the place-holder it writes at that id) would be
        # listed as an article that cites the link: it is no article, and the count and the list both leave it out.
        lost = stand_in_article_ids(db)
        if lost:
            ids = [i for i in ids if i not in lost]
        # R906: a segment article's links are in its own file. One indexed probe per segment finds its citing articles
        # (with their dates, read there); a segment that cannot be read is in no figure and the payload says so.
        seg_rows, seg_missed = _citing_in_segments(db, url=url, norm=match.get("normalized_url"), domain=match.get("domain"))
        if seg_rows is not None:
            in_seg = {aid for aid, _pub, _seg in seg_rows}
            # An id a segment holds is the segment's (``corpus_files``), whether or not its copy cites the link: a
            # shared-file hit at such an id is a shadow row and goes. A hit in the range of a segment that could not be
            # read cannot be placed, so it is left out too and that segment counts as not read (a lower bound).
            ids = _shared_hits_kept(db, ids, seg_missed) + sorted(in_seg)
        total = len(ids)
        # Row 404: newest FIRST, by the article's own published date, then the cut. It took
        # the lowest ids and dated them after, so past ``limit`` the list was the oldest
        # stored, not the newest. Undated articles go last; ties break by id, newest first.
        ordered: list[tuple[Any, int]] = []
        shared_ids = [i for i in ids if seg_rows is None or i not in in_seg]
        for i in range(0, len(shared_ids), 500):
            ordered.extend(
                (pub, int(aid))
                for aid, pub in db.query(Article.id, Article.published_at)
                .filter(Article.id.in_(shared_ids[i : i + 500]))
                .all()
            )
        ordered.extend((pub, aid) for aid, pub, _seg in seg_rows or ())
        dated = sorted((r for r in ordered if r[0] is not None), key=lambda r: (r[0], r[1]), reverse=True)
        undated = sorted((r for r in ordered if r[0] is None), key=lambda r: r[1], reverse=True)
        ids = [aid for _, aid in dated + undated]
        articles = []
        if ids:
            shown = ids[:limit]
            rank = {aid: k for k, aid in enumerate(shown)}
            seg_of = {aid: seg for aid, _pub, seg in seg_rows or ()}
            rows = [
                *db.query(Article, Source.name, Source.domain)
                .outerjoin(Source, Article.source_id == Source.id)
                .filter(Article.id.in_([a for a in shown if a not in seg_of]))
                .all(),
                *_segment_article_rows(db, {a: seg_of[a] for a in shown if a in seg_of}, seg_missed),
            ]
            rows = sorted(rows, key=lambda r: rank[r[0].id])
            for art, source_name, source_domain in rows:
                articles.append(
                    {
                        "id": art.id,
                        "title": art.title,
                        "url": art.url,
                        "source": shown_source_name(source_name, source_domain),
                        "language": art.language,
                        "published_at": art.published_at.isoformat() if art.published_at else None,
                    }
                )
        # The whole citing set as ids (ints only, newest first) up to the analysis window's
        # own cap, so a branch opens every citing article, not the ``limit`` listed (row 404).
        open_ids = ids[:_OPEN_IDS_CAP]
        out = {
            "match": match,
            "count": total,
            "articles": articles,
            "article_ids": open_ids,
            # R906: with a file not read the citing set is not whole, whatever the cap
            "ids_complete": len(open_ids) >= total and not seg_missed,
        }
        if seg_rows is not None:
            from src.api.insights import total_flags

            # R906: with segments the count is exact only when every segment was read ("At least N" otherwise).
            out.update(total_flags({"segments_not_read": len(seg_missed)} if seg_missed else {}))
        return out

    return guarded_read(db, key, _compute)


def _citing_in_segments(
    db: Session, *, url: str | None, norm: str | None, domain: str | None
) -> tuple[list[tuple[int, Any, int]] | None, set[int]]:
    """``([(article id, published_at, segment)], segments not read)`` of the segment articles citing ``url`` (or a link of
    ``domain``), each segment asked through its own ``article_links`` indexes, its stand-ins left out as the shared file's
    are. ``(None, set())`` when no segment is registered: the path before segments, untouched."""
    from sqlalchemy import or_, select

    from src.database import segment_search
    from src.database.maintenance import other_connection_watch
    from src.database.stand_in import not_a_stand_in_article_id

    seg_set = segment_search.active()
    if seg_set is None:
        return None, set()
    a, link = Article.__table__, ArticleLink.__table__
    if url:
        cond = or_(link.c.normalized_url == norm, link.c.normalized_url == url, link.c.url == url)
    else:
        cond = link.c.normalized_url.like(f"%{domain}%")
    q = (
        select(link.c.article_id, link.c.normalized_url, a.c.published_at)
        .join(a, a.c.id == link.c.article_id)
        .where(cond, not_a_stand_in_article_id(link.c.article_id))
    )
    watch = other_connection_watch(db)

    def run(seg_no: int, con: Any) -> list[tuple]:
        with segment_search.bound(seg_set, con) as c:
            segment_search._go_on(seg_set, con)
            return [tuple(r) for r in c.execute(q).fetchall()]

    got, missed = segment_search.fan_out(seg_set, run, watch=watch)
    if watch is not None:
        watch.raise_if_stopped()
    out: dict[int, tuple[int, Any, int]] = {}
    for seg_no, rows in got.items():
        for aid, nu, pub in rows:
            if domain and not url and registrable_domain(nu) != domain:
                continue  # the LIKE is a pre-filter; the registrable domain decides, as in the shared file
            out[int(aid)] = (int(aid), pub, seg_no)
    return list(out.values()), set(missed)


def _shared_hits_kept(db: Session, ids: list[int], missed: set[int]) -> list[int]:
    """The shared-file hits that are the shared file's own articles: an id a segment holds, or one in the range of a segment
    that could not be read (``missed`` gains it), is not. Read through ``corpus_files.locate`` under the route's deadline."""
    from src.analytics.corpus_files import locate
    from src.database import segment_search
    from src.database.maintenance import other_connection_watch

    seg_set = segment_search.active()
    if seg_set is None or not ids:
        return list(ids)
    files = locate(seg_set, ids, watch=other_connection_watch(db))
    missed.update(files.missed)
    return [i for i in ids if i not in files.where]


def _segment_article_rows(db: Session, seg_of: dict[int, int], missed: set[int]) -> list[tuple]:
    """``(article row, source name, source domain)`` for segment articles, each row read in its own file (read-only stand-in
    rows, ``segment_search.SegmentArticle``); a segment that fails now adds to ``missed`` and its rows are not listed.
    Read under the route's deadline and memory stop, as the reads beside it (docket row 725)."""
    from src.database import segment_search
    from src.database.maintenance import other_connection_watch

    seg_set = segment_search.active()
    if not seg_of or seg_set is None:
        return []
    by_seg: dict[int, list[int]] = {}
    for aid, seg in seg_of.items():
        by_seg.setdefault(seg, []).append(aid)
    rows, not_read = segment_search.load_rows(db, seg_set, by_seg, watch=other_connection_watch(db))
    missed.update(not_read)
    out: list[tuple] = []
    for r in rows.values():
        src = getattr(r, "source", None)  # the shared file's row, set on the read-only stand-in (None: no source)
        out.append((r, getattr(src, "name", None), getattr(src, "domain", None)))
    return out


# --------------------------------------------------------------------------- #
#  Provenance-preserving graph export (0.0.8 part 2, WP2 / RM-15)
# --------------------------------------------------------------------------- #

_GRAPH_CAVEAT = (
    "Who-cites-whom citation graph: edges are real link counts from stored articles "
    "to external registrable domains. Counts only; no inferred credibility, no scores."
)


def _citation_graph(db, *, min_citations: int = 1, max_nodes: int = 2000) -> dict:
    """Build the article->domain citation graph from stored links (counts only).

    S2.4 guard: it reads the WHOLE ArticleLink table, twice (row 1485: never all of it in
    memory). guarded_read's statement deadline interrupts a runaway scan mid-query, and the
    cap/single-flight stops concurrent exports from stacking."""
    from src.api.heavy import guarded_read

    key = f"citation-graph|{min_citations}|{max_nodes}"
    return guarded_read(db, key, lambda: _citation_graph_compute(
        db, min_citations=min_citations, max_nodes=max_nodes
    ))


@lru_cache(maxsize=65_536)
def _domain_of(start: str) -> str | None:
    return registrable_domain(start)


#: The part of an address its domain is read from: up to the first ``/``, ``?``, ``#`` or ``\\`` after the ``//``.
_ADDRESS_START = re.compile(r"https?://[^/?#\\\s\[\]]+(?=[/?#]|$)")


def _cited_domain(url: str) -> str | None:
    """:func:`registrable_domain`, read once per site instead of once per link: a large library has millions of links, to thousands of sites."""
    start = _ADDRESS_START.match(url) if url else None
    return _domain_of(start.group()) if start else registrable_domain(url)


def _domains_by_article(db) -> Iterator[tuple[int, set[str]]]:
    """``(article, the domains it links to)``, by article id. The links are read in that order from the index on ``article_id``, a few thousand at a time."""
    q = (
        db.query(ArticleLink.article_id, ArticleLink.normalized_url)
        .filter(not_a_stand_in_article_id(ArticleLink.article_id))
        .order_by(ArticleLink.article_id)
        .yield_per(5000)
    )
    for aid, links in groupby(q, key=lambda r: r[0]):
        cited = {d for d in (_cited_domain(url) for _a, url in links) if d}
        if cited:
            yield aid, cited


def _citation_graph_compute(db, *, min_citations: int = 1, max_nodes: int = 2000) -> dict:
    # The links kept for a lost article stay in the table; the condition is on the child row (a join to ``articles`` would read whole article
    # rows), so a stand-in neither takes a node nor counts toward ``min_citations``.
    # Row 1485: read twice, one article at a time, and only what is asked for is kept: a count per domain, then the links of the articles the
    # graph holds. Every (address, article) pair at once took more memory than a large library leaves.
    per_domain: Counter[str] = Counter()
    for _aid, cited in _domains_by_article(db):
        per_domain.update(cited)
    # bound the export: keep the most-cited domains first (equal counts by name, so the same library gives the same file)
    keep = heapq.nsmallest(
        max_nodes, (d for d, n in per_domain.items() if n >= min_citations), key=lambda d: (-per_domain[d], d)
    )
    per_domain.clear()
    domains: dict[str, list[int]] = {d: [] for d in keep}
    article_ids: list[int] = []  # ascending, as the articles are read
    for aid, cited in _domains_by_article(db):
        if len(article_ids) >= max_nodes:
            break
        kept = [d for d in cited if d in domains]
        if kept:
            article_ids.append(aid)
            for d in kept:
                domains[d].append(aid)
    titles = dict(
        db.query(Article.id, Article.title).filter(Article.id.in_(article_ids)).all()
    )
    nodes = [{"id": f"d:{d}", "kind": "domain", "label": d} for d in keep] + [
        {"id": f"a:{aid}", "kind": "article", "label": titles.get(aid) or f"article {aid}"}
        for aid in article_ids
    ]
    edges = [
        {"source": f"a:{aid}", "target": f"d:{d}"}
        for d in keep
        for aid in domains[d]
    ]
    return {"caveat": _GRAPH_CAVEAT, "nodes": nodes, "edges": edges}


@router.get("/export.json")
def export_graph_json(
    min_citations: int = Query(1, ge=1),
    db: Session = Depends(get_db),
) -> dict:
    """The citation graph as JSON, wrapped in the versioned export envelope."""
    from src.analytics.split_gate import refuse_when_split

    refuse_when_split()  # R1046 (row 1090): covers every part of the library or is not made
    from src.utils.export_envelope import envelope

    g = _citation_graph(db, min_citations=min_citations)
    return envelope(
        kind="citation-graph",
        query={"min_citations": min_citations},
        count=len(g["edges"]),
        payload=g,
    )


@router.get("/export.graphml")
def export_graph_graphml(
    min_citations: int = Query(1, ge=1),
    db: Session = Depends(get_db),
):
    """The citation graph as GraphML (stdlib XML; opens in Gephi/yEd/NetworkX)."""
    from src.analytics.split_gate import refuse_when_split

    refuse_when_split()  # R1046 (row 1090): covers every part of the library or is not made
    import xml.etree.ElementTree as ET

    from fastapi.responses import Response

    g = _citation_graph(db, min_citations=min_citations)
    NS = "http://graphml.graphdrawing.org/xmlns"
    ET.register_namespace("", NS)
    root = ET.Element(f"{{{NS}}}graphml")
    root.append(ET.Comment(f" {_GRAPH_CAVEAT} "))
    for key_id, attr in (("label", "label"), ("kind", "kind")):
        k = ET.SubElement(root, f"{{{NS}}}key", id=key_id)
        k.set("for", "node")
        k.set("attr.name", attr)
        k.set("attr.type", "string")
    graph = ET.SubElement(root, f"{{{NS}}}graph", edgedefault="directed")
    for n in g["nodes"]:
        el = ET.SubElement(graph, f"{{{NS}}}node", id=n["id"])
        for key_id in ("label", "kind"):
            d = ET.SubElement(el, f"{{{NS}}}data", key=key_id)
            d.text = str(n[key_id])
    for i, e in enumerate(g["edges"]):
        ET.SubElement(graph, f"{{{NS}}}edge", id=f"e{i}", source=e["source"], target=e["target"])
    xml = ET.tostring(root, encoding="unicode", xml_declaration=True)
    return Response(
        content=xml,
        media_type="application/graphml+xml",
        headers={"Content-Disposition": "attachment; filename=citation-graph.graphml"},
    )


@router.get("/shared")
def shared_links(
    term: str,
    limit: int = Query(30, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict:
    """The corpus LINKS view (T10): which member articles SHARE outbound links.

    METHODOLOGICAL RULING (anti-false-triangulation, 2026-06-12): convergence
    counts as corroboration ONLY when the paths are independent — three
    articles citing the same single origin are ONE source wearing three hats.
    This endpoint surfaces exactly that shared-origin structure: for the
    articles mentioning ``term``, the outbound URLs cited by MORE THAN ONE
    member, with which members cite them — counts and structure, never a
    credibility verdict.
    """
    from sqlalchemy import func

    from src.analytics import queries as q
    from src.database.derived_views import KeywordMentionRead
    from src.database.models import Article, ArticleLink

    # EXACT resolution -- audit §4.1 (P0), THIRD site, and the one that shows what
    # an incomplete fix costs. `term` here was never typed by a human: it was `_corpusTerm`,
    # a keyword the app chose when the corpus window opened (window deleted in #2317).
    # With the fuzzy default, a window opened on the commodity `Dy` answered
    # `resolved: null` on Trend, Context and Keywords -- honestly empty, because
    # those callers were fixed first -- while THIS endpoint returned 36 articles
    # about the English word "already" (measured live 2026-09-09; Nd -> "indiqué"
    # 28, Pr -> "proposed" 37). The partial fix did not merely leave a hole, it made
    # the hole more convincing, because every surface around it had started telling
    # the truth.
    kw = q.resolve_keyword(db, term, exact=True)
    if kw is None:
        return {"resolved": None, "shared": [], "members": 0}
    member_ids = [
        r[0]
        for r in db.query(KeywordMentionRead.article_id)
        .filter_by(keyword_id=kw.id)
        # the mentions kept for a lost article: a stand-in is no member, no citer, and its placeholder source no "citing source"
        .filter(not_a_stand_in_article_id(KeywordMentionRead.article_id))
        .all()
    ]
    if not member_ids:
        return {"resolved": {"term": kw.term}, "shared": [], "members": 0}

    rows = (
        db.query(
            ArticleLink.normalized_url,
            func.count(func.distinct(ArticleLink.article_id)).label("n"),
        )
        .filter(ArticleLink.article_id.in_(member_ids))
        .filter(ArticleLink.normalized_url.isnot(None))
        .group_by(ArticleLink.normalized_url)
        .having(func.count(func.distinct(ArticleLink.article_id)) > 1)
        .order_by(func.count(func.distinct(ArticleLink.article_id)).desc())
        .limit(limit)
        .all()
    )
    shared = []
    outlets = OutletMap(db)
    for url, n in rows:
        citers = (
            db.query(Article.id, Article.title, Article.source_id)
            .join(ArticleLink, ArticleLink.article_id == Article.id)
            .filter(ArticleLink.normalized_url == url, Article.id.in_(member_ids))
            .limit(12)
            .all()
        )
        distinct_sources = len({outlets.key(c[2]) for c in citers})  # one outlet however many of its feeds cite it
        shared.append(
            {
                "url": url,
                "cited_by_articles": int(n),
                "citing_sources": distinct_sources,
                "citers": [{"article_id": c[0], "title": c[1]} for c in citers],
                # The independence note, per shared link (informed consent):
                "note": (
                    "shared origin: these member articles cite the SAME page — "
                    "their agreement is one path, not independent confirmation"
                )
                if distinct_sources <= 1 or int(n) > distinct_sources
                else "cited across distinct sources — paths may still share an upstream origin",
            }
        )
    return {
        "resolved": {"term": kw.term},
        "members": len(member_ids),
        "shared": shared,
        "method": (
            "Outbound links cited by >1 member article (normalized URLs), with "
            "the citing members and distinct-source counts. Structure and counts "
            "only — citation counts are NEVER independent confirmation when the "
            "paths share an origin (the Links view exists to make that visible)."
        ),
    }
