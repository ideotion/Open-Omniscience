"""Row 1198: one mapping from a search-parse error to the HTTP refusal every search route gives.

A query too long or nested too deep (:class:`src.database.fts.QueryTooComplexError`) is a named 422 whose text is a
translation key (x12); an exclusion no search can run (row 1121) keeps its named 400; any other parse error keeps the old
400 with its prefix. The bounds also hold in the parser itself, so a route that never calls this still refuses rather
than failing with a 500."""

from __future__ import annotations

from fastapi import HTTPException

from src.database.fts import (
    EXCLUSION_SHAPE_CODE,
    EXCLUSIONS_ONLY_CODE,
    EXCLUSIONS_ONLY_NOTICE,
    QUERY_LIMIT_CODE,
    ExclusionShapeError,
    QueryTooComplexError,
    SearchQueryError,
    build_match,
    build_negative_match,
    check_query_limits,
    is_exclusions_only,
    parse_query,
)
from src.monitoring.secret_scrub import http_detail


def search_query_http_error(exc: SearchQueryError, prefix: str = "Invalid search query: ") -> HTTPException:
    """The refusal for ``exc``; raise it ``from exc`` (or ``from None``)."""
    if isinstance(exc, QueryTooComplexError):
        return HTTPException(status_code=422, detail={"error": http_detail(exc), "code": QUERY_LIMIT_CODE, "i18n": True})
    if isinstance(exc, ExclusionShapeError):
        return HTTPException(status_code=400, detail={"error": http_detail(exc), "code": EXCLUSION_SHAPE_CODE, "i18n": True})
    return HTTPException(status_code=400, detail=http_detail(exc, prefix))


def refuse_exclusions_only(query: str | None) -> None:
    """Row 1030 (audit D4-1): exclusions alone name nothing to look for. Refused, in the list and the export alike, with the omnibar's own words --
    never answered with every article, the excluded ones included. Row 1122 (G-2): marked a translation key, so every surface (simple mode, the
    analysis subtabs) shows it in the reader's language, not only the main list that knows the code."""
    if is_exclusions_only(query):
        raise HTTPException(status_code=400, detail={"error": EXCLUSIONS_ONLY_NOTICE, "code": EXCLUSIONS_ONLY_CODE, "i18n": True})


def refuse_unsearchable(query: str | None) -> None:
    """Row 1557: the refusals a search or an export gives for the text of ``query`` alone, without reading the library: a query that is too long, does
    not parse or cannot be written for the index, and one made only of exclusions. Pure and bounded by the query limits, so an async route may call it."""
    if not query:
        return
    refuse_query_limits(query)
    try:
        build_match(query, grammar=True)
        build_negative_match(parse_query(query, grammar=True))
    except SearchQueryError as exc:
        raise search_query_http_error(exc) from exc
    refuse_exclusions_only(query)


def refuse_query_limits(query: str | None) -> None:
    """Row 1198, the API layer's own check: a query past either bound is refused (422) before any work starts."""
    try:
        check_query_limits(query)
    except QueryTooComplexError as exc:
        raise search_query_http_error(exc) from None
