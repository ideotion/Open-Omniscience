"""Tracked law texts leave the figures that say WHEN words appeared (R1179 ruling 4, row 1367).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A law the app tracks is stored as one article under the synthetic source ``law.<jurisdiction>.local``
(``src/law/corpus.py``), and that article has no publication date: none is known, and a poll date is not one. The keyword
index dates an article ``(published_at or created_at)``, so every word of an act of 1949 is dated the day the app first read
it. Measured 2026-12-24 on 30 synthetic acts: all 2,400 mentions fell on one day and "deutsch" and "grundgesetz" came back
from ``trending`` as new surges. Nothing surged; a document was collected.

So a law text is left out of every figure whose subject is the day: trending words, the timelines, the map over a period, the
rising groups. It stays in what is not about a day: search, a keyword's total and article counts, the co-occurrences, the
reader. (The country map reads the country stamped on a mention, and a law text has none today, so the map's own exclusion
changes no figure yet; it holds if one is ever stamped.) Nothing stored changes, so an update rebuilds nothing.

ONLY tracked law documents. An article collected from an official gazette's or ministry's own site is dated by its page like any
other and is not touched, which is why this reads the synthetic domain and not the wider ``provenance.LAW`` class.

Two ways to apply it, one definition (:func:`law_ids_select`):

* :func:`dated_by_day` is the condition a live reader puts where it had ``not_counted``: that slice, less the law texts.
* :func:`law_window_counts` is what the two stores built WITH the law texts (the per-day counts, the DuckDB rollup) take off as they
  serve. Rebuilding them without the laws would be the library-wide rebuild an update must not force.
"""

from __future__ import annotations

import logging
import threading
import time
from array import array
from collections import OrderedDict
from datetime import date
from typing import Any

from sqlalchemy import Date, func, select

from src.analytics.quarantine_scope import not_counted
from src.database.models import Article, LawRevision, Source

logger = logging.getLogger(__name__)

#: The synthetic domains, as an index range on ``sources.domain`` ("/" sorts right after ".") plus the suffix.
_LO, _HI, _SUFFIX = "law.", "law/", "%.local"

_CHUNK = 900

#: From this many law texts on, a window's share is kept in memory for a while. Measured 2026-12-24 on 10,000 synthetic laws of 200
#: words: 2.4 s a window, and one Home read asks for six; below it the read is not worth a cache that could be wrong.
MEMO_FROM_TEXTS = 500
#: What is kept: the least recently read window goes first, past this many windows or this many words in all (20 bytes a word: 6,155
#: synthetic laws put about 200,000 words in a window). Two minutes, because a re-analysis of the library rewrites the laws' words without saying so here.
_MEMO_WINDOWS = 12
_MEMO_WORDS = 1_500_000
_MEMO_S = 120.0
_MEMO: OrderedDict[tuple, tuple[float, tuple[array, array, array]]] = OrderedDict()
_TOP: dict[tuple, tuple[float, int]] = {}
_MEMO_LOCK = threading.Lock()
_GENERATION = 0


def forget_window_counts() -> None:
    """A law text was just indexed: no kept share is current any more, nor one a read that began before this is about to keep."""
    global _GENERATION
    with _MEMO_LOCK:
        _GENERATION += 1
        _MEMO.clear()
        _TOP.clear()


def law_sources_select():
    """The ids of the synthetic sources tracked laws are filed under."""
    return select(Source.id).where(Source.domain >= _LO, Source.domain < _HI, Source.domain.like(_SUFFIX))


def law_ids_select():
    """``SELECT id FROM articles WHERE source_id IN (<the law sources>)``: answered from the ``source_id`` index alone."""
    return select(Article.id).where(Article.source_id.in_(law_sources_select()))


def not_a_law_text(article_id_column: Any):
    """The condition that keeps a row whose article is not a tracked law text."""
    return article_id_column.not_in(law_ids_select())


def dated_by_day(article_id_column: Any):
    """What a figure about WHEN words appeared counts: ``not_counted``'s slice, less the tracked law texts."""
    return not_counted(article_id_column) & not_a_law_text(article_id_column)


def _newest_law_mention(session, base: tuple, ids: list[int], deadline: float | None) -> int:
    """The newest mention id of the law texts, kept as long as the windows are. A store built past it holds every law mention, so its
    share is the same whatever ordinary articles arrive afterwards."""
    from src.database.derived_views import KeywordMentionRead
    from src.database.query import ReadBudgetExceeded

    generation = _GENERATION
    with _MEMO_LOCK:
        kept = _TOP.get(base)
    if kept is not None and time.monotonic() - kept[0] < _MEMO_S:
        return kept[1]
    top = 0
    for i in range(0, len(ids), _CHUNK):
        if deadline is not None and time.monotonic() >= deadline:
            raise ReadBudgetExceeded("the newest law mention was not read inside the budget")
        found = session.query(func.max(KeywordMentionRead.id)).filter(KeywordMentionRead.article_id.in_(ids[i : i + _CHUNK])).scalar()
        top = max(top, int(found or 0))
    with _MEMO_LOCK:
        if generation == _GENERATION:
            _TOP.clear()
            _TOP[base] = (time.monotonic(), top)
    return top


def law_window_counts(
    session, *, lo: date, hi: date, max_mention_id: int | None = None, deadline: float | None = None
) -> dict[int, tuple[int, int]]:
    """``{keyword_id: (mentions, articles)}`` the law texts put in the INCLUSIVE day range ``[lo, hi]``.

    Read article by article through the mentions' ``article_id`` index, never by scanning the window's days: the law texts are few
    beside a news library. With none it is one index probe. ``max_mention_id`` leaves out the mentions a store built up to
    that id does not hold. ``deadline`` (``time.monotonic()``) raises :class:`src.database.query.ReadBudgetExceeded`."""
    from src.analytics.corpus_epoch import get_corpus_epoch
    from src.database.derived_views import KeywordMentionRead
    from src.database.query import ReadBudgetExceeded

    generation = _GENERATION
    ids = [int(i) for (i,) in session.execute(law_ids_select())]
    key = None
    if len(ids) >= MEMO_FROM_TEXTS:
        base = (str(session.get_bind().url), get_corpus_epoch(session), len(ids), max(ids), session.execute(select(func.max(LawRevision.id))).scalar())
        if max_mention_id is not None and max_mention_id >= _newest_law_mention(session, base, ids, deadline):
            max_mention_id = None  # nothing to leave out
        key = (*base, lo, hi, max_mention_id)
        with _MEMO_LOCK:
            kept = _MEMO.get(key)
            if kept is not None:
                _MEMO.move_to_end(key)
        if kept is not None and time.monotonic() - kept[0] < _MEMO_S:
            kids, mentions_of, articles_of = kept[1]
            return dict(zip(kids, zip(mentions_of, articles_of, strict=True), strict=True))
    out: dict[int, tuple[int, int]] = {}
    # coalesce(x, x) keeps the planner from walking the DATE index instead: every other article's mentions are on those days.
    day = func.coalesce(KeywordMentionRead.observed_on, KeywordMentionRead.observed_on, type_=Date)
    for i in range(0, len(ids), _CHUNK):
        if deadline is not None and time.monotonic() >= deadline:
            raise ReadBudgetExceeded("the law texts' share of the window was not read inside the budget")
        q = (
            session.query(KeywordMentionRead.keyword_id, func.sum(KeywordMentionRead.count), func.count(KeywordMentionRead.article_id))
            .filter(KeywordMentionRead.article_id.in_(ids[i : i + _CHUNK]), day >= lo, day <= hi)
            .filter(not_counted(KeywordMentionRead.article_id))
        )
        if max_mention_id is not None:
            q = q.filter(KeywordMentionRead.id <= max_mention_id)
        for kid, mentions, articles in q.group_by(KeywordMentionRead.keyword_id):
            held = out.get(int(kid), (0, 0))
            out[int(kid)] = (held[0] + int(mentions or 0), held[1] + int(articles or 0))
    if key is not None:
        packed = array("q", out), array("q", (m for m, _ in out.values())), array("i", (a for _, a in out.values()))
        with _MEMO_LOCK:
            if generation == _GENERATION:
                _MEMO[key] = (time.monotonic(), packed)
            while len(_MEMO) > _MEMO_WINDOWS or (len(_MEMO) > 1 and sum(len(v[1][0]) for v in _MEMO.values()) > _MEMO_WORDS):
                _MEMO.popitem(last=False)
    return out


def law_texts_left_out(
    session, keyword_ids=None, *, country: str | None = None, since: date | None = None, placed: bool = False
) -> int | None:
    """How many tracked law texts a figure leaves out, for the line under it: the ones that use these keywords, or every one in the
    figure's own reach when no keyword is named (read from ``since`` on; ``country``: of that country; ``placed``: of any, for a
    map). ``None`` when it could not be counted (the page then says nothing of a number)."""
    from src.database.derived_views import KeywordMentionRead
    from src.database.maintenance import StatementTimeout
    from src.monitoring.secret_scrub import log_failure

    try:
        if keyword_ids is None:
            found = select(func.count(Article.id)).where(Article.source_id.in_(law_sources_select()), not_counted(Article.id))
            if since is not None:
                found = found.where(func.date(func.coalesce(Article.published_at, Article.created_at)) >= since.isoformat())
            if country:  # a mention carries its article's country, so this is the same filter
                found = found.where(func.lower(Article.country) == country.lower())
            elif placed:
                found = found.where(Article.country.isnot(None))
            return int(session.execute(found).scalar() or 0)
        seen: set[int] = set()
        ids = [int(i) for i in keyword_ids]
        for i in range(0, len(ids), _CHUNK):
            q = session.query(KeywordMentionRead.article_id).filter(
                KeywordMentionRead.keyword_id.in_(ids[i : i + _CHUNK]),
                KeywordMentionRead.article_id.in_(law_ids_select()),
                not_counted(KeywordMentionRead.article_id),
            )
            if country:
                q = q.filter(KeywordMentionRead.country == country.lower())
            seen.update(int(a) for (a,) in q.distinct())
        return len(seen)
    except StatementTimeout:  # the request's deadline is the caller's to handle
        raise
    except Exception as exc:  # noqa: BLE001 - a line under a figure never breaks the figure
        log_failure(logger, "the count of law texts left out failed", exc, level=logging.WARNING)
        return None


def law_mentions(session, keyword_ids, *, country: str | None = None) -> int:
    """The mentions of these keywords in tracked law texts, which a word's TOTAL keeps while its timeline leaves them out."""
    from src.database.derived_views import KeywordMentionRead

    if session.execute(law_ids_select().limit(1)).first() is None:
        return 0
    n = 0
    ids = [int(i) for i in keyword_ids]
    for i in range(0, len(ids), _CHUNK):
        q = session.query(func.sum(KeywordMentionRead.count)).filter(
            KeywordMentionRead.keyword_id.in_(ids[i : i + _CHUNK]),
            KeywordMentionRead.observed_on.isnot(None),
            KeywordMentionRead.article_id.in_(law_ids_select()),
            not_counted(KeywordMentionRead.article_id),
        )
        if country:
            q = q.filter(KeywordMentionRead.country == country.lower())
        n += int(q.scalar() or 0)
    return n


def law_texts_among(session, article_ids) -> int:
    """How many of these articles are tracked law texts (an analysis drawn from a list of articles)."""
    ids = sorted({int(i) for i in article_ids})
    n = 0
    for i in range(0, len(ids), _CHUNK):
        n += int(
            session.query(func.count(Article.id)).filter(Article.id.in_(ids[i : i + _CHUNK]), Article.id.in_(law_ids_select())).scalar() or 0
        )
    return n
