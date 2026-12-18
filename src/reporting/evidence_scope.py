"""The articles a search scope holds, for a signed evidence bundle and a methods appendix (row 1135, R1078).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Before this, a query scope was ``search_ids(db, query)``, whose default limit is the search list's 20,000 best matches:
a broad search silently gave a bundle of the best 20,000, signed as if it were the whole scope. Now a query scope is
EVERY matching article or nothing:

* the exact number of matches is counted first (``search_total``: unranked, no cap, the same quarantine gate);
* past :data:`MAX_ARTICLES` the request is refused BEFORE anything is read or written, naming the exact count, so the
  person can narrow the search; a cut set is never signed;
* otherwise every matching id is read (unranked, no relevance cut) and the articles are loaded in chunks of
  :data:`CHUNK` with each chunk let go before the next, so the stored text of the whole scope is never held at once.

The bound on memory is :data:`MAX_ARTICLES` items: one evidence item is a few hundred bytes of metadata and two hashes,
never the text (measured: 100,000 items, encoded for the answer, peaked near 230 MB in one process).
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence

from fastapi import HTTPException
from sqlalchemy.orm import Session

from src.database.fts import SearchQueryError, search_ids, search_total
from src.database.models import Article
from src.database.stand_in import not_a_stand_in_article
from src.monitoring.secret_scrub import http_detail

#: Rows loaded per read while a bundle or an appendix is built.
CHUNK = 500


def _max_articles() -> int:
    """The most articles one bundle or appendix holds (``OO_EVIDENCE_MAX_ARTICLES``, default 100,000)."""
    try:
        value = int(os.environ.get("OO_EVIDENCE_MAX_ARTICLES", "100000"))
    except ValueError:
        return 100_000
    return value if value > 0 else 100_000


MAX_ARTICLES = _max_articles()

SCOPE_TOO_LARGE = "scope_too_large"


def too_large(matching: int, limit: int) -> HTTPException:
    """The refusal: the exact count, the limit, and that nothing was written. The UI shows its own words for it (x12)."""
    return HTTPException(
        status_code=413,
        detail={
            "reason": SCOPE_TOO_LARGE,
            "matching": int(matching),
            "limit": int(limit),
            "error": (
                f"This search matches {matching:,} articles; one evidence bundle or methods appendix holds at most "
                f"{limit:,}. Narrow the search (a date range, a source or more words) and try again. Nothing was written."
            ),
        },
    )


def query_scope_ids(db: Session, query: str, *, limit: int | None = None) -> list[int]:
    """Every article id the Boolean ``query`` matches, ascending, or a 413 refusal naming the exact count.

    Never a relevance cut: the count is taken first, and the ids are read unranked with no cap below the limit. A
    query with no text constraint matches nothing here, as before (``search_ids`` answered ``None``)."""
    cap = MAX_ARTICLES if limit is None else limit
    try:
        total = search_total(db, query, exclude_quarantined=True)
        if total is None:
            return []
        if total > cap:
            raise too_large(total, cap)
        # cap + 1: an article stored between the count and this read cannot slip a cut set past the check below
        ids = search_ids(db, query, limit=cap + 1, ranked=False, exclude_quarantined=True) or []
    except SearchQueryError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc, "Invalid query: ")) from exc
    if len(ids) > cap:
        raise too_large(len(ids), cap)
    return sorted(ids)


def explicit_ids(ids: Sequence[int], *, limit: int | None = None) -> list[int]:
    """An explicit id list, refused past the same limit (it is the caller's own set, so it is never cut either)."""
    cap = MAX_ARTICLES if limit is None else limit
    unique = sorted({int(i) for i in ids})
    if len(unique) > cap:
        raise too_large(len(unique), cap)
    return unique


def iter_articles(db: Session, ids: Sequence[int], *, chunk: int = CHUNK) -> Iterator[Article]:
    """The articles for ``ids`` in id order, read ``chunk`` at a time; each chunk leaves the session once consumed.

    Stand-in rows (a repair's placeholders) are left out, as every selection always did."""
    for start in range(0, len(ids), chunk):
        part = list(ids[start : start + chunk])
        rows = (
            db.query(Article)
            .filter(Article.id.in_(part), not_a_stand_in_article())
            .order_by(Article.id)
            .all()
        )
        yield from rows
        for row in rows:
            db.expunge(row)
        del rows
