"""Persist extracted article dates as human-confirmable date *tags*.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Bridges the pure extractor (:mod:`src.timemap.dateextract`) to the
``article_mentioned_dates`` table. Every extracted date is stored as a ``candidate``
tag with its provenance snippet and a confidence; the user confirms or rejects it. The
store is the source of truth for "what dates does this article mention" — searchable,
filterable, and a per-article tag set. Idempotent: re-indexing never duplicates a tag
nor clobbers a human decision.
"""

from __future__ import annotations

from datetime import date
from typing import cast

from sqlalchemy import Table, delete, insert, select, update
from sqlalchemy.orm import Session

from src.database.models import Article, ArticleMentionedDate
from src.database.outlet import FEEDS_NOT_OUTLETS
from src.database.stand_in import not_a_stand_in_article
from src.timemap.dateextract import extract_dates

VALID_STATUS = ("candidate", "confirmed", "rejected")
#: Ids per statement, far under SQLite's bound-variable limit (999 on older builds).
_ID_CHUNK = 500
_CONFIDENCE = {"day": 0.9, "month": 0.7}  # regex extractor: explicit day is firmer than month
#: R697: a tag found with no article language used only the language-neutral patterns (ISO,
#: unambiguous numeric, ungated month names). The row says so in its provenance, so "language
#: unknown" is recorded rather than read later as an English extraction.
EXTRACTOR_KNOWN_LANGUAGE = "dateextract"
EXTRACTOR_NO_LANGUAGE = "dateextract:no-language"
_OWN_EXTRACTORS = frozenset({EXTRACTOR_KNOWN_LANGUAGE, EXTRACTOR_NO_LANGUAGE})


def _to_row(tag: ArticleMentionedDate) -> dict:
    return {
        "id": tag.id,
        "article_id": tag.article_id,
        "date": tag.mentioned_on.isoformat() if tag.mentioned_on else None,
        "precision": tag.precision,
        "snippet": tag.snippet,
        "confidence": tag.confidence,
        "status": tag.status,
    }


def store_for_article(
    db: Session,
    article: Article,
    *,
    today: date | None = None,
    precomputed: list[dict] | None = None,
) -> int:
    """Extract dates from one article's text and store new candidate tags. Returns the count added.

    Idempotent: an existing (article, date, precision) tag is left untouched — so a human's
    confirm/reject decision is preserved across re-runs.

    A re-extraction is also the truth for the tags NOBODY has judged (R697 follow-up, row 31):
    an extractor-made ``candidate`` the text no longer yields is removed, and one it yields again
    takes the current provenance label. That is how a date the pooled re-index once read under
    an English guess (``03/04/2024`` as 4 March in an untagged article) leaves on the next
    re-index, the way a keyword mention does. A confirmed or rejected tag is a human decision and
    is never touched, and neither is a tag another extractor made.
    """
    if article is None or not (article.content or "").strip():
        return 0
    article_id = article.id
    # Row 418: plain rows, not ORM objects -- the diff below writes through statements, so nothing needs tracking.
    _amd = ArticleMentionedDate
    tags = db.execute(
        select(_amd.id, _amd.mentioned_on, _amd.precision, _amd.status, _amd.extractor).where(_amd.article_id == article_id)
    ).all()
    existing = {(t.mentioned_on.isoformat(), t.precision) for t in tags}
    # Feed the extractor the article's OWN date + language so it can resolve the
    # commonest news forms it otherwise skips: day+month with no year ("11
    # September"), relative words ("yesterday"), bare weekdays ("on Tuesday"), and
    # language-ambiguous numeric dates (11/06 is DMY in fr, MDY in en). Both
    # signals live on the article; passing them is what makes ingest-time
    # extraction complete rather than explicit-dates-only (the reader and temporal
    # map already passed them — this aligns the source-of-truth store with them).
    observed = article.published_at or article.created_at
    anchor = observed.date() if observed else None
    # ``precomputed`` is the SAME list ``extract_dates`` returns, computed in a worker
    # process (the re-index's pooled precompute, 2026-07-30 -- date extraction measured
    # ~280 ms on a 50 KB body, which is what capped a field import at ~2 articles/sec
    # while seven worker processes sat idle). None means "not precomputed", which must
    # extract inline: it is NOT the same fact as "this article has no dates", and
    # treating it as such would silently drop every date on every non-pooled path.
    found = precomputed if precomputed is not None else extract_dates(
        article.content, today=today, anchor=anchor, language=article.language
    )
    extractor = EXTRACTOR_KNOWN_LANGUAGE if (article.language or "").strip() else EXTRACTOR_NO_LANGUAGE
    found_keys = {(c["date"], c["precision"]) for c in found}
    gone: list[int] = []
    relabel: list[int] = []
    for t in tags:
        if t.status != "candidate" or t.extractor not in _OWN_EXTRACTORS:
            continue
        key = (t.mentioned_on.isoformat(), t.precision)
        if key not in found_keys:
            gone.append(t.id)
            existing.discard(key)
        elif t.extractor != extractor:
            relabel.append(t.id)
    rows: list[dict] = []
    for c in found:
        key = (c["date"], c["precision"])
        if key in existing:
            continue
        rows.append(
            {
                "article_id": article_id,
                "mentioned_on": date.fromisoformat(c["date"]),
                "precision": c["precision"],
                "snippet": c["text"][:300],
                "confidence": _CONFIDENCE.get(c["precision"], 0.5),
                "extractor": extractor,
                "status": "candidate",
            }
        )
        existing.add(key)
    added = len(rows)
    changed = bool(gone or relabel)
    # Row 418: the same three writes the unit of work made from db.add / attribute set / db.delete, in ITS order --
    # updates and inserts before deletes -- so the new rows take the very ids the flush gave them (SQLite hands out
    # max(rowid) + 1, and the rows about to go still count). Chunked like every id list in this code base.
    for i in range(0, len(relabel), _ID_CHUNK):
        db.execute(update(_amd).where(_amd.id.in_(relabel[i : i + _ID_CHUNK])).values(extractor=extractor))
    if rows:
        db.execute(insert(cast(Table, _amd.__table__)), rows)
    for i in range(0, len(gone), _ID_CHUNK):
        db.execute(delete(_amd).where(_amd.id.in_(gone[i : i + _ID_CHUNK])))
    if added or changed:
        # SAVEPOINT-AWARE (CI red 2026-07-17, root cause of the #691 regression):
        # index_article's when/where/who pass runs this inside its own
        # session.begin_nested() savepoint. A commit() here closes that caller's
        # nested-transaction context, so the very NEXT statement (the places
        # delete in whostore) raises "Can't operate on closed transaction inside
        # context manager" — which the WWW pass swallows by design, silently
        # costing every article WITH an extracted date its places/entities.
        # Inside a caller-owned savepoint, flush so the rows join it and let the
        # caller commit; standalone callers (the /api/articles/{id}/dates
        # endpoint, index_recent) keep the direct commit unchanged.
        if db.in_nested_transaction():
            db.flush()
        else:
            db.commit()
    return added


def index_recent(
    db: Session, *, days: int | None = None, limit: int = 500, today: date | None = None
) -> dict:
    """Extract+store date tags for recent articles. Returns scan/coverage counts."""
    from datetime import datetime, timedelta

    q = db.query(Article).filter(Article.published_at.isnot(None))
    if days:
        q = q.filter(Article.published_at >= datetime.utcnow() - timedelta(days=days))
    scanned = with_dates = new_tags = 0
    for art in q.order_by(Article.published_at.desc()).limit(limit).all():
        scanned += 1
        added = store_for_article(db, art, today=today)
        if added:
            new_tags += added
        # count articles that now carry at least one tag (cheap: any added, or pre-existing)
        if (
            added
            or db.query(ArticleMentionedDate.id)
            .filter(ArticleMentionedDate.article_id == art.id)
            .first()
        ):
            with_dates += 1
    return {"scanned": scanned, "articles_with_dates": with_dates, "new_tags": new_tags}


def for_article(db: Session, article_id: int) -> list[dict]:
    """All date tags on an article, soonest-first."""
    rows = (
        db.query(ArticleMentionedDate)
        .filter(ArticleMentionedDate.article_id == article_id)
        .order_by(ArticleMentionedDate.mentioned_on.asc())
        .all()
    )
    return [_to_row(t) for t in rows]


def set_status(db: Session, tag_id: int, status: str) -> dict | None:
    """Confirm / reject / reset a date tag. Returns the updated row, or None if absent."""
    if status not in VALID_STATUS:
        raise ValueError(f"status must be one of {VALID_STATUS}")
    tag = db.get(ArticleMentionedDate, tag_id)
    if tag is None:
        return None
    tag.status = status
    db.commit()
    return _to_row(tag)


def _date_tags_query(db: Session, *, on: date, precision: str | None, status: str | None):
    q = (
        db.query(ArticleMentionedDate, Article)
        .join(Article, Article.id == ArticleMentionedDate.article_id)
        .filter(ArticleMentionedDate.mentioned_on == on, not_a_stand_in_article())
    )
    if precision:
        q = q.filter(ArticleMentionedDate.precision == precision)
    if status:
        q = q.filter(ArticleMentionedDate.status == status)
    return q


def count_articles_for_date(
    db: Session, *, date_str: str, precision: str | None = None, status: str | None = None
) -> int:
    """Row 503: how many mentions ``articles_for_date`` would list with no limit (same join and filters)."""
    try:
        on = date.fromisoformat(date_str)
    except (TypeError, ValueError):
        return 0
    return int(_date_tags_query(db, on=on, precision=precision, status=status).count())


def articles_for_date(
    db: Session,
    *,
    date_str: str,
    precision: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> list[dict]:
    """Articles that mention a given date — the corpus-filter payoff of date tags."""
    try:
        on = date.fromisoformat(date_str)
    except (TypeError, ValueError):
        return []
    q = _date_tags_query(db, on=on, precision=precision, status=status)
    out = []
    for tag, art in q.limit(limit).all():
        out.append(
            {
                "id": tag.id,
                "article_id": art.id,
                "title": art.title,
                "url": art.url,
                "published_at": art.published_at.isoformat() if art.published_at else None,
                "precision": tag.precision,
                "status": tag.status,
                "snippet": tag.snippet,
            }
        )
    return out


DEDUCED_INLINE_IDS = 200
"""Ids carried inline per deduced date on every agenda load (row 399: the payload
stays small; a date with more fetches its own set with ``deduced_date_article_ids``)."""
DEDUCED_OPEN_IDS = 5000
"""The most ids one date opens with -- the analysis window's own cap
(``openAnalysisForIds`` slices to 5000), so what opens is what is counted up to it."""


def _deduced_ids_query(db: Session, dates):
    return (
        db.query(ArticleMentionedDate.mentioned_on, ArticleMentionedDate.article_id)
        .join(Article, Article.id == ArticleMentionedDate.article_id)
        .filter(
            ArticleMentionedDate.mentioned_on.in_(dates),
            ArticleMentionedDate.status != "rejected",
            not_a_stand_in_article(),
        )
        .distinct()
        .order_by(ArticleMentionedDate.mentioned_on, ArticleMentionedDate.article_id)
    )


def deduced_date_article_ids(db: Session, on: date, *, cap: int = DEDUCED_OPEN_IDS) -> dict:
    """Every article id behind ONE deduced date, up to ``cap`` (row 399).

    The same rows ``upcoming_deduced`` counts (rejected tags and stand-ins out), so the
    agenda opens the exact set its title counts. ``total`` is the full count and
    ``complete`` says whether ``article_ids`` holds all of it."""
    from sqlalchemy import func

    total = (
        db.query(func.count(func.distinct(ArticleMentionedDate.article_id)))
        .join(Article, Article.id == ArticleMentionedDate.article_id)
        .filter(
            ArticleMentionedDate.mentioned_on == on,
            ArticleMentionedDate.status != "rejected",
            not_a_stand_in_article(),
        )
        .scalar()
        or 0
    )
    ids = [a for _, a in _deduced_ids_query(db, [on]).limit(cap).all()]
    return {"date": on.isoformat(), "article_ids": ids, "total": int(total), "complete": len(ids) >= total}


def upcoming_deduced(
    db: Session,
    *,
    days_ahead: int = 120,
    min_articles: int = 2,
    limit: int | None = None,
    today: date | None = None,
) -> dict:
    """Future dates DEDUCED from article text — the agenda's article-extracted
    events layer.

    Groups ``article_mentioned_dates`` whose date falls in ``[today, today +
    days_ahead]``, counting DISTINCT articles + DISTINCT sources per date. A
    surfacing gate (``>= min_articles``) keeps single-mention noise out; rejected
    tags are excluded. Each event carries the article-id set so the agenda can open
    that exact corpus. Counts only — NO score. Deduced from text, never a confirmed
    event (a date an article MENTIONS, not proof anything will happen).

    Row 399: ``limit`` defaults to every date the window can hold, so the list is never
    cut inside it (it was 80 against a 121-date window: later weeks read as empty);
    ``truncated`` says when a caller's smaller ``limit`` cut it. Each date carries at
    most ``DEDUCED_INLINE_IDS`` ids inline, and ``ids_complete`` says whether that is
    all of them -- the agenda fetches the rest before it opens the date."""
    from datetime import timedelta

    from sqlalchemy import func

    t0 = today or date.today()
    horizon = t0 + timedelta(days=days_ahead)
    cap = days_ahead + 1 if limit is None else limit
    grouped = (
        db.query(
            ArticleMentionedDate.mentioned_on,
            func.count(func.distinct(ArticleMentionedDate.article_id)),
            func.count(func.distinct(Article.source_id)),
        )
        .join(Article, Article.id == ArticleMentionedDate.article_id)
        .filter(
            ArticleMentionedDate.mentioned_on >= t0,
            ArticleMentionedDate.mentioned_on <= horizon,
            ArticleMentionedDate.status != "rejected",
            not_a_stand_in_article(),
        )
        .group_by(ArticleMentionedDate.mentioned_on)
        .having(func.count(func.distinct(ArticleMentionedDate.article_id)) >= min_articles)
        .order_by(ArticleMentionedDate.mentioned_on)
    )
    rows = grouped.limit(cap + 1).all()
    truncated = len(rows) > cap
    rows = rows[:cap]
    # One query for every date's ids (it was one query per date), at most
    # DEDUCED_INLINE_IDS per date, numbered in SQL so a busy window is never read whole.
    by_date: dict = {}
    if rows:
        pairs = _deduced_ids_query(db, [r[0] for r in rows]).order_by(None).subquery()
        rn = (
            func.row_number()
            .over(partition_by=pairs.c.mentioned_on, order_by=pairs.c.article_id)
            .label("rn")
        )
        numbered = db.query(pairs.c.mentioned_on, pairs.c.article_id, rn).subquery()
        for on, aid in (
            db.query(numbered.c.mentioned_on, numbered.c.article_id)
            .filter(numbered.c.rn <= DEDUCED_INLINE_IDS)
            .order_by(numbered.c.mentioned_on, numbered.c.article_id)
            .all()
        ):
            by_date.setdefault(on, []).append(aid)
    events = []
    for on, n_arts, n_srcs in rows:
        aids = by_date.get(on, [])
        events.append(
            {
                "date": on.isoformat(),
                "n_articles": int(n_arts),
                "n_sources": int(n_srcs),
                "article_ids": aids,
                "ids_complete": len(aids) >= int(n_arts),
            }
        )
    return {
        "events": events,
        "count": len(events),
        "truncated": truncated,
        "method": (
            "Future dates MENTIONED in your articles, grouped by date (distinct "
            f"articles + distinct sources); surfacing gate ≥ {min_articles} articles. " + FEEDS_NOT_OUTLETS
        ),
        "caveat": (
            "Deduced from article text, never confirmed — a date an article mentions, "
            "not proof an event will happen. Rejected tags excluded."
        ),
    }
