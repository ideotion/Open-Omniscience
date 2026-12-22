"""
Commodity (rare-earth) market intelligence API.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Stores commodity price time-series in the unified DB and correlates price
movement with news volume using a REAL statistical test (see
src/commodity/correlation.py) -- never a fabricated p-value.
"""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from src.api.fts_resolve import INDEX_FORM_MIN_IDS, INDEX_FORM_RATIO, _have_index
from src.api.search_refusal import search_query_http_error
from src.commodity.correlation import correlate_price_with_counts
from src.commodity.csv_import import parse_price_csv
from src.commodity.units import UnitError, convert_price
from src.database.fts import SearchQueryError, matches_sql, search_total
from src.database.maintenance import StatementTimeout, statement_deadline
from src.database.models import CommodityPrice
from src.database.session import get_db
from src.monitoring.secret_scrub import http_detail

#: Row 1139: rows fetched at a time from the streamed pass over every match of a query.
_STREAM_ROWS = 10_000


def _many_for_the_store(db: Session, n_matches: int) -> bool:
    """Row 1139: walk the published_at index rather than read each match's row (``fts_resolve.use_index_form``'s rule)."""
    if n_matches < INDEX_FORM_MIN_IDS or db.get_bind().dialect.name != "sqlite":
        return False
    store_rows = int(db.execute(text("SELECT coalesce(max(id), 0) FROM articles")).scalar() or 0)
    return n_matches >= store_rows // INDEX_FORM_RATIO and _have_index(db, "idx_article_published_at")


router = APIRouter(prefix="/api/commodities", tags=["commodities"])


class PricePoint(BaseModel):
    observed_on: date
    price: float
    currency: str = "USD"
    unit: str = "kg"
    market: str | None = None


class ImportPricesRequest(BaseModel):
    points: list[PricePoint]
    source: str | None = None


@router.post("/{symbol}/prices")
def import_prices(symbol: str, req: ImportPricesRequest, db: Session = Depends(get_db)) -> dict:
    """Import price points for a commodity symbol (e.g. 'Nd')."""
    if not req.points:
        raise HTTPException(status_code=400, detail="No price points supplied.")
    for p in req.points:
        db.add(
            CommodityPrice(
                symbol=symbol,
                market=p.market,
                observed_on=p.observed_on,
                price=p.price,
                currency=p.currency,
                unit=p.unit,
                source=req.source,
            )
        )
    db.commit()
    return {"symbol": symbol, "imported": len(req.points)}


def _store_price_rows(
    db: Session, symbol: str, points: list[dict], filename: str | None
) -> None:
    """The synchronous write half of :func:`import_prices_csv`, extracted so the async
    handler can hand it to the threadpool. Same statements, same commit, same order --
    only the thread it runs on changes."""
    for p in points:
        db.add(
            CommodityPrice(
                symbol=symbol,
                market=p.get("market"),
                observed_on=p["observed_on"],
                price=p["price"],
                currency=p.get("currency", "USD"),
                unit=p.get("unit", "kg"),
                source=f"csv:{filename}",
            )
        )
    db.commit()


# MEASURED (parse_price_csv, fresh process, peak RSS above the bytes already read, synthetic daily rows with
# currency, unit and market): 0.41 MiB / 13,000 points +7 MiB, 4.09 MiB / 130,000 +71 MiB, 40.9 MiB / 1.3 M +713 MiB,
# i.e. about 17.4 times the file, and 44 s of parse at 1.3 M rows. _MAX_PRICE_CSV_BYTES protects the worker's memory
# while one file is parsed: 16 MiB (about 520,000 rows, a year of one-minute bars) holds the parse near 285 MiB, and is
# 40 times the realistic file (a daily index since 1971 is about 13,000 rows, 0.4 MiB).
_MAX_PRICE_CSV_BYTES = 16 * 1024 * 1024


@router.post("/{symbol}/prices/import-csv")
async def import_prices_csv(symbol: str, file: UploadFile, db: Session = Depends(get_db)) -> dict:
    """Bulk-import price points for a symbol from an uploaded CSV.

    Required columns: a date column (date/observed_on/day) and a price column
    (price/value/close). Optional: currency, unit, market. Malformed rows are
    reported rather than silently dropped.
    """
    # Bounded read (cap + 1): a file over the cap materialises only cap + 1 bytes and is refused, so one
    # upload cannot balloon the worker (audit 0.5.0 A-019; the sibling PDF and .eml uploads are bounded
    # the same way).
    raw = await file.read(_MAX_PRICE_CSV_BYTES + 1)
    if len(raw) > _MAX_PRICE_CSV_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                f"The CSV is larger than {_MAX_PRICE_CSV_BYTES // (1024 * 1024)} MiB; the parse holds about "
                f"17 times its size in memory, so that limit keeps it under about "
                f"{17 * _MAX_PRICE_CSV_BYTES // (1024 * 1024)} MiB. Nothing was imported; split the file."
            ),
        )
    # The parse is pure CPU and measured at about 44 s for 1.3 M rows (about 14 s at the cap): it runs OFF the event loop,
    # like the DB half below, or every other request waits for it (audit 0.5.0 A-038, found while measuring A-019).
    parsed = await run_in_threadpool(lambda: parse_price_csv(raw.decode("utf-8", errors="replace")))
    if not parsed.points and parsed.errors:
        raise HTTPException(status_code=400, detail="; ".join(parsed.errors[:5]))
    # S3.6: this handler MUST stay `async def` -- it awaits the upload stream -- so its
    # synchronous DB half runs ON the single event loop unless it is moved off. A CSV of
    # a daily index since 1971 is ~13k rows through the SQLCipher codec, and every other
    # request (the task manager included) waits for it. Same shape, same fix, as the
    # `ingestion.py` uploaders next door: await the stream here, do the writing there.
    await run_in_threadpool(_store_price_rows, db, symbol, parsed.points, file.filename)
    return {
        "symbol": symbol,
        "imported": len(parsed.points),
        "skipped": len(parsed.errors),
        "errors": parsed.errors[:20],
    }


@router.get("/{symbol}/prices")
def list_prices(
    symbol: str,
    unit: str | None = Query(None, description="Convert all prices to this mass unit"),
    db: Session = Depends(get_db),
) -> dict:
    """List stored price points for a symbol, optionally normalized to one unit."""
    # Column tuples, NOT full ORM objects: a long-history series (e.g. a daily
    # FRED index since 1971 ≈ 13k points) was materialising thousands of ORM
    # entities per chart load — the slowest reads in the 2026-06-17 perf report
    # (N225 6.6s, NASDAQCOM 5.3s). Selecting only the 5 needed columns skips the
    # ORM instrumentation overhead (same technique that took insights_map
    # ~550→215ms). Uses the (symbol, observed_on) composite index for filter+sort.
    rows = (
        db.query(
            CommodityPrice.observed_on,
            CommodityPrice.price,
            CommodityPrice.unit,
            CommodityPrice.currency,
            CommodityPrice.market,
        )
        .filter_by(symbol=symbol)
        .order_by(CommodityPrice.observed_on)
        .all()
    )
    out = []
    for observed_on, price, u, currency, market in rows:
        if unit and unit != u:
            try:
                price = convert_price(price, u, unit)
                u = unit
            except UnitError as exc:
                raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
        out.append(
            {
                "observed_on": observed_on.isoformat(),
                "price": price,
                "currency": currency,
                "unit": u,
                "market": market,
            }
        )
    return {"symbol": symbol, "count": len(out), "prices": out}


@router.get("/{symbol}/correlation")
def correlation(
    symbol: str,
    query: str | None = Query(None, description="Boolean FTS query selecting relevant articles"),
    method: str = Query("pearson", pattern="^(pearson|spearman)$"),
    db: Session = Depends(get_db),
) -> dict:
    """Correlate daily price change for ``symbol`` with daily article volume.

    If ``query`` is given, only matching articles count toward news volume;
    otherwise all articles with a publish date are used.
    """
    price_rows = db.query(CommodityPrice).filter_by(symbol=symbol).all()
    if not price_rows:
        raise HTTPException(status_code=404, detail=f"No prices stored for {symbol!r}.")
    price_points = [(r.observed_on, r.price) for r in price_rows]

    # Grouped in SQL (S9): the per-day article COUNT via an index-only scan of
    # idx_article_published_at, fed straight into the count-input correlation entry point —
    # O(days) rows instead of materialising one published_at per matching article.
    # substr(published_at, 1, 10) == Python datetime.date() on the stored ISO string, so the
    # counts (and every coefficient/p-value) are byte-identical to the prior per-row loop.
    base = (
        "SELECT substr(published_at, 1, 10) AS d, COUNT(*) AS c FROM articles"
        " WHERE published_at IS NOT NULL"
    )
    # R830/R831: a count drawn against the price curve is a figure, so quarantined articles and
    # articles still queued for screening are left out of it, and the query path says how many.
    not_yet: int | None = None  # the whole-corpus series says nothing it did not measure (the Home breakdown says it)
    if query:
        try:
            # These ids become the article-count series drawn against the price
            # curve, so a quarantined page would show up as coverage that never
            # existed. Counts on a chart are figures, not a list of results.
            # Row 1139 (R1077 (1)): EVERY match, unranked and uncapped (R864 (2)), counted by day in one streamed pass:
            # the best 20k ids alone under-counted a broad query's days with no mark, and holding every id (or sorting
            # them in SQLite's memory) would cost memory (row 1111).
            every = matches_sql(query, exclude_quarantined=True)
        except SearchQueryError as exc:
            raise search_query_http_error(exc, "Invalid query: ") from exc
        article_counts: dict[date, int] = {}
        not_yet = 0
        undated_found: list[int] = []
        undated_n = 0
        by_day: dict[str, int] = {}
        if every is not None:
            from src.analytics.undated import FEED_COUNT_CAP

            id_sql, params = every
            # One streamed pass over every match (no id list, no in-memory sort of a million rows): the day of each
            # counted article, the undated ones (Row 459) and the ones still queued for screening (R830), bounded by the
            # statement deadline as framing's count is (a broad query on a slow disk ends with a 503). Two plans, the
            # same rows, chosen as the search's own resolve chooses (``fts_resolve.use_index_form``): MANY matches for
            # the size of the store walk the published_at index, which holds the id and the date, and keep an entry
            # whose id is a match, so no article row is read; FEW matches read each match's row by its primary key,
            # since the index walk costs in proportion to the store. On an encrypted store with 8.4 KB bodies, 40,000
            # matches took 0.03 s through the index and 1.04 s through the rows (published_at sits after content, so
            # each row read walks its overflow pages); 20 matches in 1M took 62 ms through the index and 0.1 ms
            # through the rows. 1M synthetic plaintext matches, warm: index plan 2.0 s and +44 MiB anon (the match set
            # SQLite holds). A missing index takes the row plan (``INDEXED BY`` would fail the statement).
            try:
                with statement_deadline(db):
                    if _many_for_the_store(db, search_total(db, query, exclude_quarantined=True) or 0):
                        plan = (  # id_sql from fts.matches_sql: literals and bound params only; the rest is fixed SQL
                            "SELECT a.id, substr(a.published_at, 1, 10), sp.article_id IS NOT NULL"  # nosec B608 # see above
                            " FROM articles a INDEXED BY idx_article_published_at"
                            f" LEFT JOIN screening_pending sp ON sp.article_id = a.id WHERE a.id IN ({id_sql})"  # nosec B608
                        )
                    else:
                        plan = (
                            f"SELECT a.id, substr(a.published_at, 1, 10), sp.article_id IS NOT NULL FROM ({id_sql}) m"  # nosec B608 # see above
                            " JOIN articles a ON a.id = m.id LEFT JOIN screening_pending sp ON sp.article_id = m.id"
                        )
                    for article_id, d, queued in db.execute(text(plan), params).yield_per(_STREAM_ROWS):
                        if queued:
                            not_yet += 1
                        elif d is None:
                            undated_n += 1
                            if undated_n <= FEED_COUNT_CAP:
                                undated_found.append(int(article_id))
                        else:
                            by_day[d] = by_day.get(d, 0) + 1
            except StatementTimeout as exc:
                raise HTTPException(status_code=503, detail=http_detail(exc)) from exc
            article_counts = {date.fromisoformat(d): c for d, c in by_day.items()}
    else:
        from src.analytics.quarantine_scope import _DELETING_SOURCES_SQL

        article_counts = {
            date.fromisoformat(d): int(c)
            for d, c in db.execute(text(
                f"{base} AND id NOT IN (SELECT id FROM articles WHERE quarantined IS 1)"  # nosec B608 # a module constant and fixed SQL, never input
                " AND id NOT IN (SELECT article_id FROM screening_pending)"
                f" AND source_id NOT IN ({_DELETING_SOURCES_SQL})"  # R856 (4); a module constant
                " GROUP BY substr(published_at, 1, 10)"
            ))
        }

    result = correlate_price_with_counts(price_points, article_counts, method=method)
    out = {"symbol": symbol, "query": query, **result.to_dict()}
    # Row 459 (R853): the daily counts read published_at alone, so an article whose page gave no date is not in them; say
    # how many, over exactly the articles those counts would otherwise have drawn on.
    from sqlalchemy import select

    from src.analytics.quarantine_scope import not_counted
    from src.analytics.undated import KIND_LEFT_OUT_FIGURE, undated_from_found, undated_in_select
    from src.database.models import Article

    if query:
        out["undated"] = undated_from_found(db, undated_found, undated_n, kind=KIND_LEFT_OUT_FIGURE)
    else:
        out["undated"] = undated_in_select(db, select(Article.id).where(not_counted(Article.id)), kind=KIND_LEFT_OUT_FIGURE)
    if not_yet is not None:
        out["not_counted_yet"] = not_yet
    return out
