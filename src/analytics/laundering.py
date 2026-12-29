"""Source-laundering detection (manipulation-pattern card #6, ruling #13).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Names a STRUCTURE, never intent or truth (the manipulation-card doctrine): when many
articles from MANY DISTINCT SOURCES all cite the SAME single external origin, the
apparent independent corroboration is an illusion — they are one source wearing many
hats (the anti-false-triangulation rule, surfaced proactively as a Home Lead). This is
the citation-graph sibling of the convergence/echo signals: it reads ``article_links``,
not text.

HONESTY (enforced in code, not just prose):
  * the independence measure is DISTINCT SOURCES, not article count (a chatty single
    source re-citing one URL can never trip it);
  * the surfacing gate is ``>= min_sources`` AND ``>= min_articles``;
  * social / platform / storefront origins are excluded (everyone links those for
    reasons that are not corroboration — they would only manufacture false positives);
  * NO score, NO verdict — the card carries the real counts + the exact article set and
    states the INNOCENT explanation beside the pattern (a widely-cited primary source —
    a study, a filing, a wire report — looks identical; the shape is "corroboration that
    is not independent", never a claim of manipulation).
"""

from __future__ import annotations

from sqlalchemy import func

from src.catalog.normalize import is_social, registrable_domain
from src.discovery.channels import is_commerce_domain, is_infrastructure_domain

LAUNDERING_CAVEAT = (
    "Several sources citing the same single origin are NOT independent corroboration — "
    "one source wearing many hats. That origin may be a perfectly legitimate primary "
    "source everyone cites (a study, a filing, a wire), OR a single-origin claim dressed "
    "as consensus. The shape is what's flagged, never intent — read the origin yourself."
)


def _noise_origin(url: str | None) -> bool:
    """True for an origin everyone links for non-corroboration reasons (social/store/
    infrastructure — CDNs, cookie/privacy-policy pages, share widgets, license footers)."""
    dom = registrable_domain(url)
    if not dom:
        return True  # unparseable -> not a usable origin
    return is_social(dom) or is_commerce_domain(dom) or is_infrastructure_domain(dom)


def _without_furniture(session, members: list, url: str, known: dict[int, set[str]]) -> list:
    """``members`` (article id, source id, ...) less the articles of every source whose share of articles carrying this
    origin makes it that source's page furniture (:func:`src.analytics.link_furniture.is_furniture`). ``members`` are
    every kept article citing the one origin, so a source's count among them is its ``carried`` figure."""
    from collections import Counter

    from src.analytics.link_furniture import (
        FURNITURE_MIN_ARTICLES,
        FURNITURE_SHARE,
        LATELY_MIN,
        is_furniture,
        lately_furniture,
        source_article_totals,
    )

    carried = Counter(m[1] for m in members if m[1] is not None)
    if not carried:
        return members
    totals = source_article_totals(session, carried)
    furniture = {sid for sid, c in carried.items() if is_furniture(c, totals.get(sid, 0))}
    # The share among a source's newest articles is only asked where enough of them can carry the link to reach it.
    for sid, c in carried.items():
        enough = c >= FURNITURE_SHARE * LATELY_MIN and totals.get(sid, 0) >= FURNITURE_MIN_ARTICLES
        if sid not in furniture and enough:
            if sid not in known:
                known[sid] = set(lately_furniture(session, sid))
            if url in known[sid]:
                furniture.add(sid)
    return [m for m in members if m[1] not in furniture] if furniture else members


def find_source_laundering(
    session,
    *,
    min_sources: int = 3,
    min_articles: int = 3,
    days: int | None = None,
    limit: int = 12,
) -> dict:
    """Origins cited by many DISTINCT sources — apparent corroboration that isn't.

    Groups ``article_links`` by ``normalized_url``, counts distinct citing ARTICLES and
    distinct citing SOURCES, keeps those over both gates, drops social/commerce noise,
    and returns the clusters newest-spread first with their exact article set. Read-only;
    counts only; no score.
    """
    from src.analytics.link_reading import tally
    from src.analytics.quarantine_scope import not_counted
    from src.database.models import Article, ArticleLink, Source
    from src.database.outlet import OutletMap, outlet_expr, outlets_unhealed
    from src.database.stand_in import not_a_stand_in_article_id
    from src.shared_text import said

    # The links a salvage copy kept for a lost article stay in the table: a stand-in is no article, and its placeholder source is no independent
    # outlet, so the kept links are left out of the counts AND of the member list (the condition is on the child row: no article row is read).
    kept = not_a_stand_in_article_id(ArticleLink.article_id) & not_counted(ArticleLink.article_id)  # R831: counts and members alike
    arts = func.count(func.distinct(ArticleLink.article_id))
    # Independence is counted in OUTLETS (a domain), not feeds: two feeds of one site citing one origin are one voice.
    srcs = func.count(func.distinct(outlet_expr(Article.source_id, Source.outlet_id, unhealed=outlets_unhealed(session))))
    q = (
        session.query(ArticleLink.normalized_url, arts.label("arts"), srcs.label("srcs"))
        .join(Article, Article.id == ArticleLink.article_id)
        .outerjoin(Source, Source.id == Article.source_id)
        .filter(ArticleLink.normalized_url.isnot(None), kept)
    )
    cutoff = None
    if days and days > 0:
        from datetime import UTC, datetime, timedelta

        cutoff = (datetime.now(UTC) - timedelta(days=days)).replace(tzinfo=None)
        q = q.filter(Article.published_at >= cutoff)
    rows = (
        q.group_by(ArticleLink.normalized_url)
        .having(srcs >= min_sources)
        .having(arts >= min_articles)
        .order_by(srcs.desc(), arts.desc())
        .all()
    )

    outlets = OutletMap(session)
    clusters = []
    seen_domains: set[str] = set()
    known: dict[int, set[str]] = {}  # the furniture of each source's newest articles, asked once
    for url, n_arts, n_srcs in rows:
        if _noise_origin(url):
            continue
        dom = registrable_domain(url)
        if dom is None or dom in seen_domains:
            # One card per registrable origin domain (row 2) — rows are already ordered
            # srcs desc, arts desc, so the first occurrence is the strongest cluster for
            # this domain; a second URL path on the same domain is not a distinct origin.
            continue
        seen_domains.add(dom)
        # The exact citing articles + the distinct source names (provenance the card shows).
        members = (
            session.query(Article.id, Article.source_id, Source.name, Source.domain, Article.published_at,
                          ArticleLink.classification)
            .join(ArticleLink, ArticleLink.article_id == Article.id)
            .outerjoin(Source, Source.id == Article.source_id)
            .filter(ArticleLink.normalized_url == url, kept)
            .all()
        )
        # Row 807 (e): an outlet's own page furniture (a footer link to a press-ethics code, the owner's page) is not a
        # citation. It is measured by the one rule the reader's "Sources this article cites" uses
        # (``link_furniture.is_furniture``: carried by at least half of the source's stored articles, from a source with
        # enough of them), and the citing articles of such a source leave the cluster; the gates are then re-read on
        # what is left. STATED LIMIT: a footer link on fewer than half of a source's stored articles, or from a source
        # under the rule's article floor, still counts.
        members = _without_furniture(session, members, url, known)
        if cutoff is not None:
            # the furniture share is read over ALL the source's stored articles (the rule's own denominator); the
            # cluster's counts, gates and article set are the window's, as the grouped query above is (review read)
            members = [m for m in members if m[4] is not None and m[4] >= cutoff]
        n_arts = len({m[0] for m in members})
        n_srcs = len({outlets.key(m[1]) for m in members if m[1] is not None})
        if n_srcs < min_sources or n_arts < min_articles:
            seen_domains.discard(dom)  # a later URL of this domain may still be a real cluster
            continue
        article_ids = sorted({m[0] for m in members})
        # one name per OUTLET (its oldest source's), so a list of sources never shows an outlet twice
        source_names = sorted({outlets.label(m[1], m[2], m[3]) for m in members if m[2]})
        clusters.append({
            "origin": url,
            "origin_domain": registrable_domain(url),
            "n_articles": int(n_arts),
            "distinct_sources": int(n_srcs),
            "source_names": source_names[:12],
            "article_ids": article_ids,
            "link_reading": tally((m[0], m[-1]) for m in members),
        })
        if len(clusters) >= limit:
            break

    return {
        "clusters": clusters,
        "count": len(clusters),
        "min_sources": min_sources,
        "min_articles": min_articles,
        **said(
            "method",
            "Outbound origins cited by >= {v1} distinct sources (and >= {v2} articles); "
            "social/storefront/infrastructure origins excluded (CDNs, cookie/privacy-policy "
            "pages, share widgets, license footers); at most one card per registrable origin "
            "domain. Independence = distinct OUTLETS (one site's several feeds count once), not article count.",
            v1=min_sources, v2=min_articles,
        ),
        "caveat": LAUNDERING_CAVEAT,
    }
