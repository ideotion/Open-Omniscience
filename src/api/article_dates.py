"""Article date-tag API: extracted, human-confirmable dates mentioned in article text.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The dates a story is *about* (not its publication date) become per-article tags: a
high-precision extractor proposes candidates with provenance; the user confirms or
rejects; and the corpus can be filtered by a mentioned date. Read/write, offline, local.
"""

from __future__ import annotations

from datetime import date as _date

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from src.database.models import Article, ArticleMentionedDate
from src.database.session import get_db
from src.database.stand_in import is_a_stand_in_article, not_a_stand_in_article
from src.timemap import datestore

router = APIRouter(prefix="/api/article-dates", tags=["article-dates"])

_CAVEAT = (
    "Dates mentioned in the article's text, extracted high-precision: explicit "
    "dates plus relative ones (yesterday, weekdays, a day and month with no year) "
    "resolved against the publication date — never bare years. Each is a candidate "
    "with its matched snippet; you confirm or reject. The date is when the story "
    "refers to, not when it was published."
)


@router.get("/article/{article_id}")
def list_for_article(article_id: int, db: Session = Depends(get_db)) -> dict:
    """The date tags already stored for one article. A stand-in article (the place-holder a salvage copy writes at a lost id) is not found."""
    if is_a_stand_in_article(db, article_id):
        raise HTTPException(status_code=404, detail="Article not found")
    return {
        "article_id": article_id,
        "tags": datestore.for_article(db, article_id),
        "caveat": _CAVEAT,
    }


@router.post("/article/{article_id}")
def extract_for_article(article_id: int, db: Session = Depends(get_db)) -> dict:
    """Extract dates from one article's text now and store any new candidates."""
    art = db.query(Article).filter_by(id=article_id).filter(not_a_stand_in_article()).first()
    if art is None:
        raise HTTPException(status_code=404, detail="Article not found")
    added = datestore.store_for_article(db, art)
    return {
        "article_id": article_id,
        "added": added,
        "tags": datestore.for_article(db, article_id),
        "caveat": _CAVEAT,
    }


@router.post("/index")
def index(
    days: int | None = Query(None, ge=1, le=36500),
    limit: int = Query(500, ge=1, le=5000),
    db: Session = Depends(get_db),
) -> dict:
    """Batch-extract date tags for recent articles (mirrors Insights corpus indexing)."""
    return datestore.index_recent(db, days=days, limit=limit)


@router.post("/{tag_id}/confirm")
def confirm(tag_id: int, db: Session = Depends(get_db)) -> dict:
    row = datestore.set_status(db, tag_id, "confirmed")
    if row is None:
        raise HTTPException(status_code=404, detail="Tag not found")
    return row


@router.post("/{tag_id}/reject")
def reject(tag_id: int, db: Session = Depends(get_db)) -> dict:
    row = datestore.set_status(db, tag_id, "rejected")
    if row is None:
        raise HTTPException(status_code=404, detail="Tag not found")
    return row


@router.post("/{tag_id}/reset")
def reset(tag_id: int, db: Session = Depends(get_db)) -> dict:
    """Put a date tag back to ``candidate``: the Agenda's undo after a confirm or a reject. Only that tag changes."""
    row = datestore.set_status(db, tag_id, "candidate")
    if row is None:
        raise HTTPException(status_code=404, detail="Tag not found")
    return row


def _count_for_date(db: Session, *, date_str: str, precision: str | None, status: str | None) -> int:
    """Row 503: how many mentions ``datestore.articles_for_date`` would list with no limit -- the same join and the same
    filters (tests/test_agenda_mentions_total_row503.py pins the two together). It lives here, not in datestore, so the
    indexer engine files (scripts/indexer_pin.py) are not touched by a read-side count."""
    try:
        on = _date.fromisoformat(date_str)
    except (TypeError, ValueError):
        return 0
    q = (
        db.query(ArticleMentionedDate.id)
        .join(Article, Article.id == ArticleMentionedDate.article_id)
        .filter(ArticleMentionedDate.mentioned_on == on, not_a_stand_in_article())
    )
    if precision:
        q = q.filter(ArticleMentionedDate.precision == precision)
    if status:
        q = q.filter(ArticleMentionedDate.status == status)
    return int(q.count())


@router.get("/by-date")
def by_date(
    date: str = Query(..., description="ISO date, e.g. 2001-09-11"),
    precision: str | None = Query(None, description="day|month"),
    status: str | None = Query(None, description="candidate|confirmed|rejected"),
    limit: int = Query(100, ge=1, le=1000),
    db: Session = Depends(get_db),
) -> dict:
    """Articles that mention a given date — filter the corpus by a date tag.

    ``count`` is how many are listed (at most ``limit``); ``total`` is how many there are (row 503). The extra COUNT
    runs only when the list is full, since a shorter list is already the whole set."""
    items = datestore.articles_for_date(
        db, date_str=date, precision=precision, status=status, limit=limit
    )
    total = (
        _count_for_date(db, date_str=date, precision=precision, status=status)
        if len(items) >= limit else len(items)
    )
    return {"date": date, "count": len(items), "total": max(total, len(items)), "articles": items}
