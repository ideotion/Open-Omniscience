"""Row 1198: one mapping from a search-parse error to the HTTP refusal every search route gives.

A query too long or nested too deep (:class:`src.database.fts.QueryTooComplexError`) is a named 422 whose text is a
translation key (x12); an exclusion no search can run (row 1121) keeps its named 400; any other parse error keeps the old
400 with its prefix. The bounds also hold in the parser itself, so a route that never calls this still refuses rather
than failing with a 500."""

from __future__ import annotations

from fastapi import HTTPException

from src.database.fts import (
    EXCLUSION_SHAPE_CODE,
    QUERY_LIMIT_CODE,
    ExclusionShapeError,
    QueryTooComplexError,
    SearchQueryError,
    check_query_limits,
)
from src.monitoring.secret_scrub import http_detail


def search_query_http_error(exc: SearchQueryError, prefix: str = "Invalid search query: ") -> HTTPException:
    """The refusal for ``exc``; raise it ``from exc`` (or ``from None``)."""
    if isinstance(exc, QueryTooComplexError):
        return HTTPException(status_code=422, detail={"error": http_detail(exc), "code": QUERY_LIMIT_CODE, "i18n": True})
    if isinstance(exc, ExclusionShapeError):
        return HTTPException(status_code=400, detail={"error": http_detail(exc), "code": EXCLUSION_SHAPE_CODE, "i18n": True})
    return HTTPException(status_code=400, detail=http_detail(exc, prefix))


def refuse_query_limits(query: str | None) -> None:
    """Row 1198, the API layer's own check: a query past either bound is refused (422) before any work starts."""
    try:
        check_query_limits(query)
    except QueryTooComplexError as exc:
        raise search_query_http_error(exc) from None
