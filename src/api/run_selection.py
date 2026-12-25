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

from datetime import date, timedelta

from fastapi import HTTPException

from src.analytics.quarantine_scope import quarantined_ids_select
from src.api.reporting import (
    ScopeFilters,
    SearchReading,
    _search_reading,
    _shown_kind,
    advanced_from_filters,
    filter_dates_and_text,
)
from src.database.fts import NEAR_MIN
from src.database.models import Article
from src.database.stand_in import not_a_stand_in_article_id

NOTHING_SELECTED = "Provide article_ids or a query/filter."
TWO_FORMS = "Send the filters inside scope, or beside the query, not both."
#: What an ``AdvancedSearch`` says beside its filters: how words are read, which language fact counts, and set-aside items too.
_NOT_A_FILTER = frozenset({"exact", "near", "lang_basis", "include_quarantined"})


def chooses(query: str | None, scope: SearchReading) -> bool:
    """Whether ``query`` and ``scope`` choose articles at all, asked of the filters as the search applies them (a blank one is
    none, and "at least 0 words" holds for every article): a run without one would take the whole library."""
    if (query or "").strip():
        return True
    f = scope.filters
    if f is None:
        return False
    adv = advanced_from_filters(f, exact=False, near=NEAR_MIN).to_dict()
    if not adv.get("words_min"):
        adv.pop("words_min", None)
    return bool(any(filter_dates_and_text(f).values()) or _shown_kind(scope) or set(adv) - _NOT_A_FILTER)


def check_run_scope(req) -> None:
    """Refuse (400) a request whose ``scope`` chooses nothing or cannot be read, before a run is queued or started; or that also
    carries filters beside it: one of the two would be applied and the other not, unsaid. An explicit id list takes no scope for
    the same reason. The reader's own NEAR distance is written into the scope, so a run that waits is not changed by Settings."""
    scope = getattr(req, "scope", None)
    if scope is None:
        return
    if req.article_ids or any((req.source, req.language, req.start_date, req.end_date)):
        raise HTTPException(status_code=400, detail=TWO_FORMS)
    if not chooses(req.query, scope):
        raise HTTPException(status_code=400, detail=NOTHING_SELECTED)
    search = scoped_search(req)
    try:
        for bound in (search["end_date"], search["adv"].collected_to):
            if bound:
                date.fromisoformat(bound[:10]) + timedelta(days=1)   # the searches stop before the day after
    except OverflowError as exc:
        raise HTTPException(status_code=400, detail="a filter date is out of range") from exc
    scope.near = search["adv"].near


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


def set_aside_among(db, ids) -> set[int]:
    """Row 1571: which of ``ids`` are set aside (quarantined): the list of a named set leaves them out, so a run over it does
    too, and says how many. The place-holder of a lost article is not one: it is no article."""
    return {i for (i,) in db.query(Article.id).filter(
        Article.id.in_(list(ids)), Article.id.in_(quarantined_ids_select()), not_a_stand_in_article_id(Article.id))}


def nothing_left_refusal(aside: int) -> str:
    """Row 1571: why a run over ids has nothing to do. The first sentence is a locale key (``{n} held back as quarantined``)."""
    return f"{aside} held back as quarantined" if aside else "No matching articles with content."
