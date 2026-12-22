"""
Framing API: compare how different outlets cover the same event.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Honest, sourced signals only (see src/awareness/framing.py). Requires the
[analysis] extra (VADER); included defensively in main.py.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from src.analytics.quarantine_scope import count_not_screened, not_counted, split_not_screened
from src.api.search_refusal import search_query_http_error
from src.awareness.framing import compare_framing
from src.database.fts import MAX_CANDIDATES, SearchQueryError, matches_sql, search_ids
from src.database.maintenance import StatementTimeout, statement_deadline
from src.database.models import Article
from src.database.session import get_db
from src.monitoring.secret_scrub import http_detail

router = APIRouter(prefix="/api/framing", tags=["framing"])

# Framing is a COARSE signal (per-source tone via VADER + emphasised terms by
# frequency), not a verdict. Running VADER over the FULL text of every article —
# and the corpus includes long Wikipedia pages — made this the slowest endpoint
# (≈141 s on the field corpus). The lead of an article carries its tone and its
# emphasis, so we bound the text fed to the computation; typical news articles are
# well under this, so their result is unchanged, while a pathological long page no
# longer dominates. (The decrypt of the content column is inherent; this bounds the
# pure-Python VADER + concatenation + term-frequency work, which was the hot cost.)
_FRAMING_MAX_CHARS = 8000


@router.get("")
def framing(
    query: str | None = Query(None, description="Boolean FTS query selecting the event/topic"),
    limit: int = Query(200, ge=2, le=1000),
    db: Session = Depends(get_db),
) -> dict:
    """Compare framing across outlets for the articles matching ``query``.

    Without a query, the most recent articles are used. Articles are grouped by
    source; each source's tone (VADER), emphasised terms and headlines are returned.
    """
    # A statement DEADLINE bounds the heaviest part — fetching + SQLCipher-decrypting
    # up to ``limit`` article bodies — so a pathological corpus aborts with a typed
    # 503 instead of an unbounded "Loading…" (the field freeze, remark 8). The
    # progress handler interrupts SQLite work; the pure-Python VADER pass is already
    # bounded by ``limit`` × _FRAMING_MAX_CHARS, so it can't run away on its own.
    try:
        with statement_deadline(db):
            # Eager-load the source: ``a.source.name`` below otherwise fires one extra
            # decrypt-query PER article (an N+1 that, at limit=1000, is a large cost).
            # Quarantined articles are excluded from BOTH the rows and every count
            # below. Framing feeds the `framing_split` Lead, so a nav-soup page
            # (link lists, no prose) would otherwise contribute emphasised "terms"
            # and a tone reading to a published cross-outlet comparison.
            q = (
                db.query(Article)
                .options(joinedload(Article.source))
                .filter(not_counted(Article.id))
            )
            not_yet = 0
            if query:
                try:
                    ids = search_ids(db, query, exclude_quarantined=True)
                except SearchQueryError as exc:
                    raise search_query_http_error(exc, "Invalid query: ") from exc
                if not ids:
                    return {
                        "query": query,
                        "sources_compared": 0,
                        "total_articles": 0,
                        "framing": [],
                        "shared_terms": [],
                        "caveat": "",
                        "analyzed_n": 0,
                        "total_n": 0,
                        "capped": False,
                        # Present in every OTHER branch, so present here too: a field
                        # that appears in three shapes and vanishes in a fourth is how
                        # a consumer learns to write `|| 0` and stop noticing gaps.
                        "tone_measured_articles": 0,
                        "tone_unmeasured_articles": 0,
                        "not_counted_yet": 0,
                    }
                # R830 group D: a search-fed figure leaves queued results out and says how many.
                ids, not_yet = split_not_screened(db, ids)
                total_n = len(ids)  # the full match count that is counted
                if len(ids) + not_yet >= MAX_CANDIDATES:
                    # Row 1142 (R1077 (1)): the ranked list stops at the cap, so it is not the full match count: count
                    # every match in SQL, unranked and uncapped (R864 (2)), holding no id. The articles compared stay
                    # the ranked list's.
                    every = matches_sql(query, exclude_quarantined=True)
                    if every is not None:
                        total_n, not_yet = count_not_screened(db, *every)
                articles = q.filter(Article.id.in_(ids)).limit(limit).all()
            else:
                # The no-query path compares the most recent ``limit`` articles; total_n is
                # the whole-corpus count (an index-only aggregate, deadline-bounded) so the
                # slice is DISCLOSED, never presented as the whole corpus.
                total_n = int(
                    db.query(func.count(Article.id))
                    .filter(not_counted(Article.id))
                    .scalar()
                    or 0
                )
                articles = q.order_by(Article.id.desc()).limit(limit).all()

            by_source: dict[str, list[dict]] = {}
            for a in articles:
                source = a.source.display_name if a.source else "Unknown"
                by_source.setdefault(source, []).append(
                    {
                        "title": a.title,
                        "content": (a.content or "")[:_FRAMING_MAX_CHARS],
                        "url": a.url,
                        # LOAD-BEARING: compare_framing gates tone on this (VADER is an
                        # English lexicon). Asserted language first, deduced second -- the
                        # standing provenance order; both come off the row already loaded,
                        # so this costs no extra query.
                        "language": a.language or a.detected_language,
                        "published_at": a.published_at.isoformat() if a.published_at else None,
                    }
                )

            analyzed_n = len(articles)
            result = compare_framing(by_source)
            # S10: disclose the admission cap — never a silent truncation. When the match
            # exceeds ``limit`` only ``analyzed_n`` of ``total_n`` articles are compared (the
            # most recent by id for the no-query path); the 8000-char per-article cap still
            # bounds each one's text. Under the cap analyzed_n == total_n and capped is False,
            # so the existing framing/shared_terms/caveat output is unchanged.
            return {
                "query": query,
                **result,
                "analyzed_n": analyzed_n,
                "total_n": total_n,
                "capped": total_n > analyzed_n,
                "not_counted_yet": not_yet,
            }
    except StatementTimeout as exc:
        raise HTTPException(status_code=503, detail=http_detail(exc)) from exc
