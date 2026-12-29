"""
Local link preview — what THIS app already knows about an outbound URL.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Invariant #6 EXTENDED (maintainer-ruled 2026-06-10, first target the Home
cards): no bare "source ↗" shortcut — before leaving the machine the user
sees the database extraction for the link (known source, local copy,
how many of their own articles cite it, tracked law/wiki matches, keywords)
and the outbound anchor whose visible text IS the full URL. This endpoint is
the extraction; it reads the LOCAL database only and never fetches anything.
"""

from __future__ import annotations

from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from src.analytics.link_reading import tally
from src.database.derived_views import KeywordMentionRead
from src.database.models import (
    Article,
    ArticleLink,
    Keyword,
    LawDocument,
    Source,
    WikiPage,
)
from src.database.session import get_db
from src.database.stand_in import not_a_stand_in_article_id

router = APIRouter(prefix="/api/links", tags=["links"])


def _normalized(url: str) -> str:
    from src.services.link_analyzer.extractor import LinkExtractor

    return LinkExtractor().normalize_url(url)


def _local_keywords(db, article_id: int, limit: int = 6) -> list[str]:
    """The article's top keywords by count, minus the ones the stoplist hides (R111 step T2).

    Reads more than ``limit`` and keeps the first ``limit`` that are shown, so a stoplisted word
    never uses a slot."""
    from src.analytics.queries import _hidden_predicate

    is_hidden = _hidden_predicate()
    rows = (
        db.query(Keyword.term, Keyword.normalized_term)
        .join(KeywordMentionRead, KeywordMentionRead.keyword_id == Keyword.id)
        .filter(KeywordMentionRead.article_id == article_id)
        .order_by(KeywordMentionRead.count.desc(), Keyword.id)
        .limit(limit * 10)
        .all()
    )
    return [t for t, norm in rows if not is_hidden(norm)][:limit]


@router.get("/preview")
def link_preview(url: str, db: Session = Depends(get_db)) -> dict:
    """The database extraction for one URL — local reads only, zero network."""
    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=422, detail="an absolute http(s) URL is required")
    host = (parsed.hostname or "").lower()
    bare_host = host.removeprefix("www.")
    norm = _normalized(url) or url

    # A stored local copy of this exact page? (Local reader first — invariant #6.)
    local = (
        db.query(Article.id, Article.title)
        .filter(or_(Article.url == url, Article.canonical_url == url))
        .first()
    )

    # The source catalog's view of the domain.
    src_row = (
        db.query(Source.id, Source.name, Source.domain, Source.country)
        .filter(or_(Source.domain == host, Source.domain == bare_host))
        .order_by(Source.id)
        .first()
    )

    # How much of the user's own corpus cites this URL (the citation substrate).
    cite_q = db.query(ArticleLink.article_id, ArticleLink.classification).filter(
        or_(ArticleLink.normalized_url == norm, ArticleLink.url == url),
        not_a_stand_in_article_id(ArticleLink.article_id),  # the links kept for a lost article cite nothing: a stand-in is no article
    )
    word_of = [(int(aid), word) for aid, word in cite_q.all()]
    citing_ids = sorted({aid for aid, _word in word_of})
    # Row 99: an article whose own outlet carries this link on most of its pages (a footer, an app badge) is not citing
    # it. Those are counted apart with the reader's one measure (link_furniture.furniture_pairs), never dropped.
    furniture_ids: list[int] = []
    furniture_sources = 0
    if citing_ids:
        from src.analytics.link_furniture import furniture_pairs

        source_of: dict[int, int | None] = {}
        for i in range(0, len(citing_ids), 500):
            for aid, sid in db.query(Article.id, Article.source_id).filter(Article.id.in_(citing_ids[i : i + 500])).all():
                source_of[int(aid)] = sid
        furniture = furniture_pairs(db, {(sid, norm) for sid in source_of.values()})
        furniture_ids = [a for a in citing_ids if (source_of.get(a), norm) in furniture]
        furniture_sources = len({sid for sid, _ in furniture})
        if furniture_ids:
            gone = set(furniture_ids)
            citing_ids = [a for a in citing_ids if a not in gone]
    counted = set(citing_ids)
    citing = []
    if citing_ids:
        rows = (
            db.query(Article.id, Article.title)
            .filter(Article.id.in_(citing_ids[:3]))
            .all()
        )
        citing = [{"article_id": a, "title": t} for a, t in rows]

    law = (
        db.query(LawDocument.id, LawDocument.title, LawDocument.jurisdiction)
        .filter(or_(LawDocument.url == url, LawDocument.official_url == url))
        .first()
    )
    wiki = None
    if bare_host.endswith("wikipedia.org") and "/wiki/" in (parsed.path or ""):
        title = parsed.path.split("/wiki/", 1)[1].replace("_", " ")
        wiki_code = host.split(".", 1)[0]
        w = (
            db.query(WikiPage.id, WikiPage.title, WikiPage.wiki)
            .filter(func.lower(WikiPage.title) == title.lower(), WikiPage.wiki == wiki_code)
            .first()
        )
        if w:
            wiki = {"page_id": w[0], "title": w[1], "wiki": w[2]}

    # Keywords of the local copy, when one exists (small columns only).
    keywords: list[str] = _local_keywords(db, local[0]) if local else []

    return {
        "url": url,
        "domain": host,
        "local_article": (
            {"article_id": local[0], "title": local[1], "reader_url": f"/api/articles/{local[0]}/view"}
            if local
            else None
        ),
        "known_source": (
            {"source_id": src_row[0], "name": src_row[1], "domain": src_row[2],
             "country": src_row[3]}
            if src_row
            else None
        ),
        "cited_by_articles": len(citing_ids),
        "link_reading": tally(p for p in word_of if p[0] in counted),
        "furniture_articles": len(furniture_ids),
        "furniture_sources": furniture_sources,
        "citing_examples": citing,
        "law_document": (
            {"document_id": law[0], "title": law[1], "jurisdiction": law[2]} if law else None
        ),
        "wiki_page": wiki,
        "keywords": keywords,
        "method": "local database reads only — building this preview made no network call",
    }
