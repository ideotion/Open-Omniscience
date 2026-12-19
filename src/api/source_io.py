"""
Source-catalog CSV import / export API.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Mounted under /api/catalog (not /api/sources) so it never collides with the
``/api/sources/{source_id}`` integer route. Export streams the whole catalog as
CSV; import upserts by domain and returns an honest summary (created / updated /
skipped + per-row errors).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import Row, func
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement
from starlette.concurrency import run_in_threadpool

from src.catalog.countries import country_payload
from src.catalog.csv_io import (
    EXPORT_COLUMNS,
    parse_sources_csv,
    template_csv,
    unreadable_country_rows,
    upsert_sources,
    write_csv,
)
from src.database.models import Article, Source
from src.database.session import get_db
from src.database.stand_in import not_a_stand_in_source

router = APIRouter(prefix="/api/catalog", tags=["catalog"])

# Columns the source list can be sorted by (maps label -> SQL expression below).
_SORTABLE = {"name", "domain", "source_type", "country", "language", "priority", "articles"}

# Cap the upload size defensively (a catalog of a few thousand rows is well under this).
_MAX_IMPORT_BYTES = 64 * 1024 * 1024


def _display_name(country: str | None) -> str | None:
    """Full name for a stored code (None stays None; junk comes back as-is)."""
    if not country:
        return None
    from src.catalog.countries import country_display_name

    return country_display_name(country)


#: The Source columns :func:`_source_to_row` reads, in its order. The export asks the database for exactly these columns (``GET /export.csv``), never the
#: whole entity: the catalogue is 86,000 rows on the field corpus and the row has 24 columns of which the CSV carries 12
#: (tests/test_source_export_columns.py pins the names to what the builder reads).
_EXPORT_COLUMNS = (
    Source.name, Source.domain, Source.rss_url, Source.source_type, Source.country, Source.language,
    Source.region, Source.tags, Source.priority, Source.rate_limit_ms, Source.enabled, Source.reliability_score,
)
_EXPORT_ATTRS = tuple(c.key for c in _EXPORT_COLUMNS)


def _source_to_row(s: Source | Row) -> dict:  # a Source, or a row of the _EXPORT_COLUMNS: only attributes are read
    return {
        "name": s.name,
        "domain": s.domain,
        # As written, a login included (R637): the export is a file the person keeps and imports back, and a masked URL would come
        # back without its login. Every ANSWER the UI shows masks it (list_sources below); the Sources tab says so beside the button.
        "rss_url": s.rss_url,
        "source_type": s.source_type,
        # Q313 (S05-02 S2): the export has ONE country column, alpha-3. It is not a JSON
        # response, so the wire layer never sees it and the form is chosen here.
        "country": country_payload(s.country),
        "language": s.language,
        "region": s.region,
        "tags": s.tags,
        "priority": s.priority,
        "rate_limit_ms": s.rate_limit_ms,
        "enabled": s.enabled,
        # Operator-asserted provenance metadata (1-10), NEVER computed/derived by the
        # app (intentional exemption to the no-composite-score rule; see ETHICS.md and
        # test_reliability_score_is_operator_set_never_computed). The UI labels it
        # "operator-set, not computed" wherever it is shown.
        "reliability_score": s.reliability_score,
    }


@router.get("/sources")
def list_sources(
    q: str | None = None,
    country: str | None = None,
    language: str | None = None,
    source_type: str | None = None,
    tag: str | None = None,
    tag_mode: str = "any",
    enabled: bool | None = None,
    sort: str = Query("name"),
    order: str = Query("asc", pattern="^(asc|desc)$"),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    """Filterable, sortable source list with per-source article counts.

    Powers the Sources tab's quick filters + sortable columns. Filters: free-text
    (name/domain), country, language, source_type, tag, enabled. Sort by any of:
    name, domain, source_type, country, language, priority, articles.

    MULTI-SELECT (field test 2026-06-22, #23): country/language/source_type/tag accept
    COMMA-SEPARATED values — WITHIN a filter the values are OR'd (French OR English),
    ACROSS filters they are AND'd (French/English AND tagged news). ``tag_mode`` toggles
    tags between ``any`` (OR, default) and ``all`` (a source must carry EVERY tag). A
    single value still works exactly as before (backward compatible).
    """
    from sqlalchemy import and_, or_

    def _vals(raw: str | None) -> list[str]:
        return [v.strip() for v in (raw or "").split(",") if v.strip()]

    # S6: read the MAINTAINED per-source counter instead of an O(articles) join.
    base = db.query(Source).filter(not_a_stand_in_source())  # a repair's stand-in source is not a source the user saved

    # The list mixes BinaryExpression, BooleanClauseList and ColumnElement -- every
    # SQLAlchemy filter shape. ColumnElement[bool] is their common supertype; the
    # bare list inferred whichever landed first.
    filters: list[ColumnElement[bool]] = []
    if q:
        like = f"%{q.strip()}%"
        filters.append(
            func.lower(Source.name).like(func.lower(like))
            | func.lower(Source.domain).like(func.lower(like))
        )
    countries = _vals(country)
    if countries:
        # Forgiving filter through the one conversion layer: ?country=France,
        # ?country=FR and ?country=fr all match the canonical stored code. OR within.
        # The column's own type converts each spelling to the store's form, so no `lower()` wraps it: a function
        # over the column would hide it from the type and compare alpha-2 text with an alpha-3 store.
        from src.catalog.countries import country_query_forms

        # Both cases of every spelling, because the `lower()` that made this filter case-blind is gone and a
        # source file may still hold `FR`.
        ccs = sorted({v for c in countries for f in country_query_forms(c) for v in (f, f.lower(), f.upper())})
        filters.append(Source.country.in_(ccs))
    langs = _vals(language)
    if langs:
        filters.append(func.lower(Source.language).in_([x.lower() for x in langs]))
    types = _vals(source_type)
    if types:
        filters.append(func.lower(Source.source_type).in_([x.lower() for x in types]))
    tag_list = _vals(tag)
    if tag_list:
        conds = [Source.tags.ilike(f"%{t}%") for t in tag_list]
        filters.append(and_(*conds) if tag_mode == "all" else or_(*conds))
    if enabled is not None:
        filters.append(Source.enabled.is_(enabled))
    for f in filters:
        base = base.filter(f)

    total = db.query(func.count(Source.id)).filter(not_a_stand_in_source())  # the same rows the list above holds
    for f in filters:
        total = total.filter(f)
    total_n = total.scalar() or 0
    # Row 71: how many of those rows are discovery candidates (enabled=False, awaiting review), so the headline count
    # says what it holds -- 13k to 31k of the field's 20k to 37k "sources" were Wikidata candidates with no article.
    candidates_n = (
        total_n if enabled is False else 0 if enabled is True
        else int(total.filter(Source.enabled.is_(False)).scalar() or 0)
    )

    from datetime import UTC, datetime, timedelta

    sort_key = sort if sort in _SORTABLE else "name"
    # Sort on the maintained counter for "articles". COALESCE NULL->0 so a not-yet-reconciled
    # source never sorts as SQLite's lowest value while its row shows a live count (the boot
    # self-heal backfill makes NULLs rare; count_basis discloses any that remain). No join.
    col = func.coalesce(Source.article_count, 0) if sort_key == "articles" else getattr(Source, sort_key)
    if sort_key == "country":
        # In the Python side's alpha-2 whatever the store holds, so the same rows come back in the same order.
        from src.database.country_form import alpha2_order

        col = alpha2_order(Source.country)
    base = base.order_by(col.desc() if order == "desc" else col.asc(), Source.id)
    sources = base.limit(limit).offset(offset).all()

    # Batched live fallback for any source whose counter is NULL (never reconciled) — ONE
    # grouped query for the whole page, so the endpoint never does a per-source COUNT. After a
    # reconcile/self-heal there are no NULLs, so this is skipped entirely (the perf win).
    null_ids = [s.id for s in sources if s.article_count is None]
    live: dict = {}
    if null_ids:
        live = {
            sid: cnt
            for sid, cnt in db.query(Article.source_id, func.count(Article.id))
            .filter(Article.source_id.in_(null_ids))
            .group_by(Article.source_id)
            .all()
        }

    def _count(s) -> int:
        return int(s.article_count) if s.article_count is not None else int(live.get(s.id, 0))

    _now = datetime.now(UTC)

    def _basis(s) -> str:
        # Honesty envelope: "live" = counted now (NULL counter); "exact" = maintained + fresh;
        # "estimated" = maintained but STALE (never presented as exact — the skeptic's finding).
        if s.article_count is None:
            return "live"
        ra = s.counter_reconciled_at
        if ra is None:
            return "estimated"
        aware = ra if ra.tzinfo is not None else ra.replace(tzinfo=UTC)
        return "exact" if (_now - aware) < timedelta(hours=24) else "estimated"

    # R728 A: a held source shows its hold, with the two sites, IN THE ROW (visible by default, never behind a toggle),
    # and a source with operator-confirmed pairs shows them so a confirmation can be withdrawn.
    from src.catalog.off_site import held_payloads

    # The list shows a feed's login as ***@ (R637); the CSV export below keeps the URL as written, so it imports back unchanged.
    from src.catalog.qid_labels import source_label
    from src.database.models import HostMismatchConfirmed
    from src.ingest.fetch_verdict import shown_url

    holds = held_payloads(db, sources)
    # R826 stage 4b: a source whose delete started and has not finished (a segment unavailable, an interrupted run, or an
    # intent from another copy of the corpus). It looks neither deleted nor intact: the row says so, and its count is not
    # read (R775), since some of its articles may already be gone from some segments.
    from src.database.segment_delete import pending_deletions

    pending = pending_deletions(db)
    # R856 (2): what remains of each pending source on this page. The shared file's articles are counted now; the segments'
    # are what the intent recorded when the delete started, less the segments it noted finished (an upper bound).
    shared_left: dict[int, int] = {}
    here = [int(s.id) for s in sources if int(s.id) in pending]
    if here:
        for sid, n in db.query(Article.source_id, func.count(Article.id)).filter(Article.source_id.in_(here)).group_by(Article.source_id):
            shared_left[int(sid)] = int(n)

    def _pending_payload(sid: int) -> dict:
        p = pending[sid]
        seg_left = p.seg_remaining
        here_now = shared_left.get(sid, 0)
        own = p.reason in ("interrupted", "unavailable")
        return {
            "seg_no": p.seg_no,
            "reason": p.reason,
            "not_reached": p.not_reached,
            "dismissed": p.dismissed,
            "readable": p.readable,
            # This copy's own delete: its segment counts were read here, under the segments' locks (an upper bound once an
            # attempt has run). Exact when nothing of it is in a segment.
            "remaining": here_now + seg_left if own and seg_left is not None else None,
            "remaining_exact": own and seg_left == 0,
            # Not this copy's own: only the main file's articles are counted here; the segment counts are what the copy
            # that started it recorded, never a count of the parts on this computer (R775, security read 1).
            "main_file_remaining": here_now,
            "recorded_in_parts": None if own else seg_left,
        }

    pairs: dict[int, list[str]] = {}
    page_ids = [int(s.id) for s in sources]
    if page_ids:
        for sid, site in (
            db.query(HostMismatchConfirmed.source_id, HostMismatchConfirmed.article_site)
            .filter(HostMismatchConfirmed.source_id.in_(page_ids))
            .order_by(HostMismatchConfirmed.article_site)
        ):
            pairs.setdefault(int(sid), []).append(str(site))

    return {
        "total": int(total_n),
        "candidates": int(candidates_n),
        "limit": limit,
        "offset": offset,
        "sort": sort_key,
        "order": order,
        "sources": [
            {
                "id": s.id,
                "name": s.name,
                "display_name": source_label(s.name, s.domain),
                "domain": s.domain,
                "rss_url": shown_url(s.rss_url),
                "enabled": s.enabled,
                "priority": s.priority,
                "source_type": s.source_type,
                "country": country_payload(s.country),
                "country_name": _display_name(s.country),
                "language": s.language,
                "article_count": None if int(s.id) in pending else _count(s),
                # exact (fresh) | estimated (stale) | live (NULL) | not_read (a delete is pending)
                "count_basis": "not_read" if int(s.id) in pending else _basis(s),
                "deletion_pending": _pending_payload(int(s.id)) if int(s.id) in pending else None,
                "tags": [t.strip() for t in (s.tags or "").split(",") if t.strip()],
                "hold": holds.get(int(s.id)),
                "confirmed_sites": pairs.get(int(s.id), []),
            }
            for s in sources
        ],
    }


@router.get("/columns")
def columns() -> dict:
    """The defined CSV columns (name + domain required; the rest optional)."""
    return {"columns": EXPORT_COLUMNS, "required": ["name", "domain"]}


@router.get("/export.csv")
def export_csv(db: Session = Depends(get_db)) -> StreamingResponse:
    """Download the entire source catalog as CSV (round-trips with import)."""
    # Columns, not entities: the same twelve values per row, no ORM instance built for 86,000 sources to write twelve of their 24 columns.
    rows = [_source_to_row(s) for s in db.query(*_EXPORT_COLUMNS).filter(not_a_stand_in_source()).order_by(Source.name, Source.id).all()]
    csv_text = write_csv(rows)
    return StreamingResponse(
        iter([csv_text]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=open-omniscience-sources.csv"},
    )


@router.get("/template.csv")
def export_template() -> StreamingResponse:
    """Download a CSV template (header + documented example rows)."""
    return StreamingResponse(
        iter([template_csv()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=sources-template.csv"},
    )


@router.post("/import")
async def import_csv(file: UploadFile, db: Session = Depends(get_db)) -> dict:
    """Upsert sources from an uploaded CSV (create new, update existing by domain).

    Returns created/updated/skipped counts plus per-row parse and write errors, so
    nothing fails silently.
    """
    # Bounded read (cap + 1): a file over the cap materialises only cap + 1 bytes and is refused (row 1036, the A-019 shape)
    raw = await file.read(_MAX_IMPORT_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="uploaded file is empty")
    if len(raw) > _MAX_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail="CSV file is too large")
    text = raw.decode("utf-8", errors="replace")
    rows, parse_errors = parse_sources_csv(text)
    if not rows and parse_errors:
        raise HTTPException(status_code=400, detail="; ".join(parse_errors[:5]))

    # S3.6: this handler MUST stay `async def` -- it awaits the upload stream -- so the
    # synchronous upsert would run ON the single event loop, freezing every other request
    # for its duration. A source CSV can carry thousands of rows and each one is a
    # read-then-write through the SQLCipher codec. Same shape, same fix, as the
    # `ingestion.py` uploaders: await the stream here, do the writing off the loop.
    result = await run_in_threadpool(upsert_sources, db, rows)
    # Surface parse errors alongside write errors for a complete picture.
    result["parse_errors"] = parse_errors[:50]
    result["skipped"] += len(parse_errors)
    result["received_rows"] = len(rows)
    # A country that is not a code or a name is kept as typed; say so, with the count, rather than let it pass unseen.
    result["unreadable_country"] = unreadable_country_rows(rows)
    return result
