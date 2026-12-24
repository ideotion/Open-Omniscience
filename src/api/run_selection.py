"""Row 1364: a local-model run over a search takes the articles the search lists.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

"Summarize all", "Translate all" and "Run extractor" sent the query with one source, one language and the publication dates.
Every other filter (languages, sources, countries, regions, collection dates, word counts, sentiment, mentioned dates, set-aside
items) and the way the search read its words (forms in other languages, exact mode, NEAR) were dropped, so a run could take more
or fewer articles than the list beside it. The page now sends both as ``scope``, in the form the signed exports use
(``SearchReading`` with its ``ScopeFilters``: an unknown filter is refused, never dropped), and :func:`scoped_search` turns it into
what ``_query_articles`` takes, so the run asks the question the list asked.
"""

from __future__ import annotations

from fastapi import HTTPException

from src.api.reporting import ScopeFilters, SearchReading, _search_reading, _shown_kind, advanced_from_filters, filter_dates_and_text

#: Filters that restrict nothing by themselves: a basis without languages, and the two that only widen or say "all".
_NOT_A_FILTER = frozenset({"lang_basis", "include_quarantined"})

NOTHING_SELECTED = "Provide article_ids or a query/filter."
TWO_FORMS = "Send the filters inside scope, or beside the query, not both."


def narrows(filters: dict | None) -> bool:
    """Whether a scope's filters choose articles at all; a run without a query or one of these would take the whole library."""
    for k, v in (filters or {}).items():
        if k in _NOT_A_FILTER or v is None or not str(v).strip(" ,"):
            continue
        if k == "provenance" and str(v).strip().lower() == "all":
            continue
        return True
    return False


def scope_selects(query: str | None, scope: dict | None) -> bool:
    """Whether ``query`` and ``scope`` (its stored form) choose articles."""
    return bool((query or "").strip()) or narrows((scope or {}).get("filters"))


def check_run_scope(req) -> None:
    """Refuse (400) a request whose ``scope`` chooses nothing, or that also carries filters beside it: one of the two would be
    applied and the other not, unsaid. An explicit id list takes no scope for the same reason."""
    scope = getattr(req, "scope", None)
    if scope is None:
        return
    if req.article_ids or any((req.source, req.language, req.start_date, req.end_date)):
        raise HTTPException(status_code=400, detail=TWO_FORMS)
    if not scope_selects(req.query, scope.model_dump()):
        raise HTTPException(status_code=400, detail=NOTHING_SELECTED)
    scoped_search(req)  # a filter that cannot be read is refused now, not when a queued run starts


class _Reading(SearchReading):
    query: str | None = None


def scoped_search(req) -> dict:
    """The keyword arguments :func:`src.api.selection_cut.resolve_search` takes for ``req`` (its query, its ``scope``)."""
    scope = req.scope
    read = _Reading(**scope.model_dump(), query=req.query)
    expander, near = _search_reading(read)
    f = scope.filters or ScopeFilters()
    plain = filter_dates_and_text(f)
    adv = advanced_from_filters(f, exact=scope.exact, near=near, include_quarantined=f.include_quarantined)
    return {"query": req.query, **plain, "provenance": _shown_kind(scope), "expand": expander, "adv": adv}
