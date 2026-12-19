"""Rows 1140/1141 (R1065; sweep row 1134 items 6-7): a run over a search covers every match, or says what it took.

A bulk summarize/translate run and an AI keyword or custom-prompt run over a SEARCH resolve their articles through
``_query_articles``, whose text search ranks at most ``_MAX_FTS_CANDIDATES`` (20,000) by relevance BEFORE the source, date and
language filters apply. The code said "uncapped", and a search matching more ran over what survived the filters among the best
20,000 with nothing said. :func:`resolve_search` now:

* runs over EVERY match when the exact count of the search with its filters fits the run's bound (one more unranked pass under
  the search count's own deadline and memory stop, the same gates as the list; the run stays bounded, as every article's text
  is held for it);
* otherwise keeps what it took and returns ``cut = {"cap": N, "matching": M, "taken": T}`` (M the exact count, ``None`` when it
  could not be counted; ``"listed": False`` when the matches fit the bound but could not be listed, as over corpus segment
  files): the runs put it on their start and done lines, the queue keeps it on its entry, and the page says it before the run
  and in the result, x12;
* refuses with :func:`cut_empty_refusal` (never "no matching articles") when the cut took nothing although articles match.

An explicit article id list is never cut. An explicit ``limit`` the run reached is the caller's bound. When filters pass fewer
than the limit among the ranked but every match can be listed within the cap, the limit is filled from the other matches (the
ranked ones first, then the newest) and nothing is called a cut, since the run's own limit is what stops it; a limit above the
cap, or matches that cannot all be counted or listed, is said as a cut.
"""

from __future__ import annotations

import logging
from typing import TypeGuard

from sqlalchemy.orm import Session

_LOG = logging.getLogger(__name__)

CUT_EMPTY = (
    "None of this search's most relevant matches passes its filters, though other matching articles do; "
    "narrow the search words so the run can reach them."
)
CUT_EMPTY_UNCOUNTED = (
    "None of this search's most relevant matches passes its filters, and the full count could not be made; "
    "narrow the search words so the run can reach every match."
)


def refuses_as_cut(cut: dict | None) -> TypeGuard[dict]:
    """A run left with nothing to do is refused as a cut (never "no matching articles") only when the cut took nothing."""
    if not cut:
        return False
    return int(cut.get("taken") or 0) == 0 and cut.get("matching") != 0


def cut_empty_refusal(cut: dict) -> str:
    """The refusal for a cut that left the run nothing (rows 1140/1141): never "no matching articles", which would be false."""
    return CUT_EMPTY_UNCOUNTED if cut.get("matching") is None else CUT_EMPTY


def resolve_search(db: Session, *, cap: int | None, **search) -> tuple[list, int, dict | None]:
    """``(articles, total, cut)`` for a run over ``search`` (query + filters); ``cut`` is ``None`` when nothing was left out.

    ``cap`` is the run's own explicit bound (``None``: none). The run's bound is the smaller of it and the text search's."""
    from src.analytics import corpus_files as _cf
    from src.api.main import _load_articles_in_order, _query_articles, _search_count_deadline_s
    from src.database.maintenance import statement_deadline

    capped: dict = {}
    arts, total = _query_articles(db, **search, tags=None, limit=cap, offset=0, capped=capped)
    articles = list(arts)
    ranked_cap = capped.get("cap")
    if not ranked_cap or (cap is not None and len(articles) >= cap):
        return articles, total, None  # nothing ranked away, or the caller's own bound was reached
    bound = int(ranked_cap) if cap is None else min(int(cap), int(ranked_cap))
    ids: list[int] = []
    matching: int | None
    try:
        # The same bounds as the search page's own exact count (time and memory): past them, said as not counted.
        seg_cov: dict = {}
        before = _cf.snapshot()
        with statement_deadline(db, seconds=_search_count_deadline_s()):
            _rows, matching = _query_articles(db, **search, tags=None, limit=None, offset=0, count_all=True, ids_out=ids,
                                              coverage=seg_cov)
        if not seg_cov and _cf.read_missed_segments(before):
            matching, ids = None, []  # segment files exist that this count did not read (row 409): not exact
    except Exception as exc:  # noqa: BLE001 - an exact count that cannot be made is said as not counted, never guessed
        from src.monitoring.secret_scrub import log_failure

        log_failure(_LOG, "the exact count of a cut run's search could not be made", exc, level=logging.DEBUG)
        matching = None
    if matching is not None and matching <= len(articles):
        return articles, total, None  # the ranked list already held every match
    if matching is not None and matching <= bound and len(ids) == matching:
        # Every match fits the run's bound: the run covers all of them (newest first; a run has no use for rank order).
        full = _load_articles_in_order(db, sorted(ids, reverse=True))
        if len(full) == matching:
            return full, matching, None
    if (cap is not None and matching is not None and bound == cap < matching <= int(ranked_cap)
            and len(ids) == matching):
        # The run's own explicit limit is what stops it, not the text search's cap, so no cut is said. The ranked
        # survivors stay first, in rank order; the rest of the limit comes from the other matches, highest id first.
        have = {a.id for a in articles}
        more = _load_articles_in_order(db, [i for i in sorted(ids, reverse=True) if i not in have][: cap - len(articles)])
        if len(articles) + len(more) == cap:
            return articles + list(more), matching, None
    cut = {"cap": int(ranked_cap), "matching": None if matching is None else int(matching), "taken": len(articles)}
    if matching is not None and matching <= bound:
        cut["listed"] = False
    return articles, total, cut
