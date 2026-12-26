"""Manufactured emergence — zero-to-everywhere (manipulation-pattern card #3, ruling #13).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Names a STRUCTURE, never intent: a keyword with essentially NO prior history that
appears RECENTLY across MANY distinct sources at once — "born wide". On its own that
describes every genuine breaking story, so the card includes the maintainer's
ANCHOR GATE (spine #3, ruling Q7): it fires ONLY when the emergent articles cite NO
datable primary anchor (no recent mentioned date / no agenda event near the onset).
A real news event leaves a datable trace; an anchor-less wide-and-sudden appearance is
the shape worth a look. The FALSE-NEGATIVE honesty is stated too: a missing anchor may
just mean we did not ingest the trigger or the date extractor missed it.

HONESTY (enforced in code):
  * independence is measured by DISTINCT SOURCES (born-wide), never article count — a
    chatty single source can't manufacture an emergence;
  * the trigger is real measured COMPONENTS (prior count ~0, recent sources, recent
    articles), never a blended score;
  * the anchor gate is precision-biased: ANY datable anchor near the onset suppresses
    the card (bias toward staying silent);
  * the innocent twin + the FN caveat travel with every item; the scan is bounded.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import func

if TYPE_CHECKING:
    from src.analytics.window_pass import Tallies

EMERGENCE_CAVEAT = (
    "A term with almost no prior history appeared suddenly across many distinct sources, "
    "and the articles cite no datable event to anchor it. Genuine breaking news also "
    "appears wide and fast — but it usually has a datable trigger; an anchor-less one is "
    "the shape worth a look. A missing anchor may also just mean we didn't ingest the "
    "trigger or the date extractor missed it. The shape is 'new, wide, unanchored', never "
    "a claim it was coordinated. Read the sources and judge."
)


def find_manufactured_emergence(
    session,
    *,
    recent_days: int = 7,
    prior_days: int = 30,
    max_prior: int = 1,
    min_recent_articles: int = 4,
    min_sources: int = 3,
    anchor_lookback_days: int = 30,
    max_candidates: int = 80,
    max_items: int = 12,
    tallies: Tallies | None = None,
) -> dict:
    """New keywords that appeared wide-and-sudden with NO datable anchor.

    A candidate keyword has prior-period distinct-article count <= ``max_prior`` (≈0,
    truly new) AND recent distinct-article count >= ``min_recent_articles`` across
    >= ``min_sources`` distinct sources (born wide). It FIRES only if its recent
    articles cite no datable anchor (no ArticleMentionedDate within ``anchor_lookback_days``
    of the onset). Read-only; counts only; no score.

    ``tallies``: the five weeks as ``src.analytics.window_pass`` counted them for several pages at once (row 1535); without
    it this function counts for itself. Same answer either way.
    """
    from src.analytics.quarantine_scope import not_counted
    from src.database.derived_views import KeywordMentionRead
    from src.database.models import Article, ArticleMentionedDate, Keyword
    from src.database.outlet import OutletMap
    from src.database.stand_in import not_a_stand_in_article_id

    today = date.today()
    r_start = today - timedelta(days=recent_days)
    p_start = r_start - timedelta(days=prior_days)
    anchor_lo = r_start - timedelta(days=anchor_lookback_days)

    def _article_counts(lo, hi, keep):
        """``{keyword_id: distinct articles in [lo, hi)}`` for the keywords ``keep`` accepts.

        Read as many SHORT statements, one day of one key range each (``windowed_group_counts``), never one GROUP BY
        over the whole five weeks: on a field corpus that one statement was a reader open for minutes, and a running
        statement is a reader no WAL checkpoint can pass (field test 2026-11-14 row 58: this producer ran 1,239 s while
        the log grew to 2.81 GB). Counting ROWS per day is the distinct-article count: the mention table (``KeywordMentionRead``) holds one
        row per (keyword, article) (the unique ``ix_mention_keyword_article``), so a keyword's rows over the window are its
        distinct articles, each counted on the one day its row carries."""
        from src.database.query import windowed_group_counts

        kept, _groups = windowed_group_counts(
            session,
            key=KeywordMentionRead.keyword_id,
            day=KeywordMentionRead.observed_on,
            rowid=KeywordMentionRead.id,
            value=func.count(KeywordMentionRead.id),
            lo=lo,
            hi=hi,
            keep=keep,
            # the mentions kept for a lost article: a stand-in is no article, so it is neither a "recent article" of a keyword nor a source
            where=(not_a_stand_in_article_id(KeywordMentionRead.article_id), not_counted(KeywordMentionRead.article_id)),  # R831
        )
        return kept

    # Only what the candidate filter below reads: a keyword under the recent floor is
    # never a candidate, and a prior count is read only for a keyword over it. Both
    # windows used to come back whole, every keyword of the last five weeks at once.
    if tallies is not None:
        tallies.must_cover(today, recent_days=recent_days, prior_days=prior_days, emergence_min_recent=min_recent_articles)
    recent = tallies.emergence_recent if tallies is not None else _article_counts(
        r_start, today + timedelta(days=1),
        lambda _kid, rc: int(rc or 0) >= min_recent_articles,
    )
    prior = tallies.emergence_prior if tallies is not None else _article_counts(p_start, r_start, lambda kid, _pc: kid in recent)

    # Candidate = new (prior ~0) AND frequent-now, ordered by recent volume, bounded.
    cands = sorted(
        (
            (kid, int(rc or 0))
            for kid, rc in recent.items()
            if int(rc or 0) >= min_recent_articles and int(prior.get(kid, 0) or 0) <= max_prior
        ),
        key=lambda t: (-t[1], t[0]),
    )[:max_candidates]

    from src.analytics.queries import _hidden_predicate

    is_hidden = _hidden_predicate()
    outlets = OutletMap(session)
    items: list[dict] = []
    for kid, _rc in cands:
        kw = session.get(Keyword, kid)
        if kw is None or is_hidden(kw.normalized_term):
            continue
        # Born-wide: the distinct sources of this keyword's RECENT articles.
        rows = (
            session.query(Article.id, Article.source_id)
            .join(KeywordMentionRead, KeywordMentionRead.article_id == Article.id)
            .filter(
                KeywordMentionRead.keyword_id == kid,
                KeywordMentionRead.observed_on >= r_start,
                KeywordMentionRead.observed_on < today + timedelta(days=1),
                not_a_stand_in_article_id(KeywordMentionRead.article_id),
                not_counted(KeywordMentionRead.article_id),  # R831
            )
            .distinct()
            .all()
        )
        article_ids = sorted({r[0] for r in rows})
        sources = {outlets.key(r[1]) for r in rows if r[1] is not None}  # outlets: a site's feeds are one voice (R146)
        if len(sources) < min_sources:
            continue  # a chatty single/few source(s) can't manufacture an emergence

        # Anchor gate: ANY datable mention near the onset suppresses the card (genuine
        # news leaves a datable trace). Precision-biased -> bias toward staying silent.
        anchored = (
            session.query(ArticleMentionedDate.article_id)
            .filter(
                ArticleMentionedDate.article_id.in_(article_ids),
                ArticleMentionedDate.mentioned_on.isnot(None),
                ArticleMentionedDate.mentioned_on >= anchor_lo,
                ArticleMentionedDate.mentioned_on <= today,
                ArticleMentionedDate.status != "rejected",
            )
            .first()
            is not None
        )
        if anchored:
            continue  # has a datable primary anchor -> likely genuine news, stay silent

        items.append(
            {
                "term": kw.normalized_term,
                "keyword_id": kid,
                "recent_articles": len(article_ids),
                "recent_sources": len(sources),
                "prior_count": int(prior.get(kid, 0) or 0),
                "anchored": False,
                "article_ids": article_ids,
            }
        )

    # Most-widespread first (real measured breadth, not a score).
    items.sort(key=lambda x: (-x["recent_sources"], -x["recent_articles"]))
    items = items[:max_items]

    return {
        "items": items,
        "count": len(items),
        "recent_days": recent_days,
        "prior_days": prior_days,
        "min_sources": min_sources,
        "method": (
            "A keyword with <= {mp} distinct articles in the prior {pd} days (≈new) that "
            "appears in >= {mr} articles across >= {ms} distinct sources in the last {rd} "
            "days (born wide), AND whose recent articles cite NO datable mention within {al} "
            "days of the onset (the anchor gate). Bounded to {mc} candidates. Counts only, "
            "no score.".format(
                mp=max_prior, pd=prior_days, mr=min_recent_articles, ms=min_sources,
                rd=recent_days, al=anchor_lookback_days, mc=max_candidates,
            )
        ),
        "caveat": EMERGENCE_CAVEAT,
    }
