"""Rows 1140/1141 (R1065; sweep row 1134 items 6-7): a run over a search says when it took only the best matches.

A bulk summarize/translate run and an AI keyword or custom-prompt run over a SEARCH resolve their articles through
``_query_articles``, whose text search ranks at most ``_MAX_FTS_CANDIDATES`` (20,000) by relevance. The code said "uncapped",
and a search matching more ran over the best 20,000 with nothing said. The run stays bounded (every article's text is held
for the run), and now says so: :func:`cut_of` gives ``{"cap": N, "matching": M}`` (M the exact count of the same search and
filters, ``None`` when it could not be counted) when the cut applied, else ``None``; the runs put it on their start and done
lines, the queue keeps it on its entry, and the page says "the best N by relevance" before the run (on the run panel, from the
search it shows) and in the result, x12. An explicit article id list is never cut by this.
"""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session

_LOG = logging.getLogger(__name__)


def cut_of(db: Session, capped: dict, **search) -> dict | None:
    """``capped`` is the dict ``_query_articles`` filled for the run's selection; ``search`` the same query and filters."""
    cap = capped.get("cap") if isinstance(capped, dict) else None
    if not cap:
        return None
    from src.api.main import _query_articles

    matching: int | None
    try:
        _rows, matching = _query_articles(db, tags=None, limit=None, offset=0, count_all=True, **search)
    except Exception as exc:  # noqa: BLE001 - an exact count that cannot be made is said as not counted, never guessed
        from src.monitoring.secret_scrub import log_failure

        log_failure(_LOG, "the exact count of a cut run's search could not be made", exc, level=logging.DEBUG)
        matching = None
    return {"cap": int(cap), "matching": None if matching is None else int(matching)}
