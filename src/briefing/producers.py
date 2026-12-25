"""
The "now"-status card producers — Briefing v0.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Each producer composes data that *already returns real numbers* (the Insights
analytics, the framing/tone signal, the honest commodity correlation, the wiki
flagging, the market-rule outcomes) plus the new pure ``concentration`` primitive.
No producer fabricates: when its inputs or optional ``[analysis]`` dependencies are
missing it returns ``[]`` and logs why (loud degradation), never a fake card.

Build order is deliberately *de-risked* (FUTURE_DEVELOPMENTS §4 "Build order"):
ship the cheap, honest cards first so the idea→draft loop is proven before the
harder "new" analysis (echo/synchrony, lineage, novelty) is attempted.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, true

from src.analytics.law_slice import not_a_law_text
from src.analytics.quarantine_scope import not_counted
from src.analytics.queries import resolve_keyword
from src.briefing.card import Card, frame, frames_text, numeric_frames
from src.briefing.typed_text import WATCH_EVIDENCE, WATCH_EVIDENCE_URL
from src.database.derived_views import KeywordMentionRead
from src.database.models import (
    Article,
    CommodityPrice,
    MarketExtractionRule,
    Source,
    WikiPage,
    WikiRevision,
)
from src.database.outlet import OutletMap, outlet_key
from src.database.stand_in import not_a_stand_in_article_id
from src.monitoring.secret_scrub import log_failure
from src.utils.publish_day import order_note

_LOG = logging.getLogger(__name__)

# Bounds — the same discipline as the bounded crawler: never an unbounded scan.
_MAX_RISING = 5
#: R732 (field test 2026-11-14 row 64): a term is a "rising" Lead only when its recent-window mentions come from at least
#: this many articles in at least this many outlets. Every rising lead on eight field instances was one outlet's own
#: wording (Tetum function words at n~7,370, a site's "category" label) or one article repeating a name 404 times. The
#: ratio still counts mentions; these floors decide only whether a term is shown at all, and are never relaxed for a
#: small corpus (nothing rising is said so instead).
RISING_MIN_ARTICLES = 3
RISING_MIN_OUTLETS = 2
#: How many trending terms are read so that the floors can pass over the narrow ones and still find _MAX_RISING.
_RISING_CANDIDATES = _MAX_RISING * 4
_MAX_WIKI = 5
_MAX_SYMBOLS = 5
_FRAMING_ARTICLE_CAP = 40
_DIET_DAYS = 30
# S4.4 (row 16, 2026-07-18 field export): "leans on a few sources" at a top-3 share of
# 14% over 2,117 sources contradicted its own number -- a diverse diet, not a
# concentrated one. The wording must follow the number: at/above this share it
# genuinely leans on a few; below, the diet is broad.
_DIET_CONCENTRATED_MIN_SHARE = 0.30
_STALE_DAYS = 7

# --- Young-corpus adaptation (maintainer-flagged: cards must appear sooner) -- #
# A fresh install has a tiny corpus for days; with mature-corpus minimums the
# Home feed stays empty exactly when a new operator is judging the app. Below
# this size the producers lower their volume gates AND say so on the card
# (honest small-n caveat) — the numbers shown are always real counts.
_YOUNG_CORPUS_ARTICLES = 200


def _corpus_articles(session) -> int:
    """The articles the cards count (R831): quarantined ones and those still queued for screening are left out, so a young
    corpus is judged by its articles, not by pages the screening has not reached."""
    return int(session.query(func.count(Article.id)).filter(not_counted(Article.id)).scalar() or 0)


def _is_young(session, *, article_count: int | None = None) -> bool:
    """``article_count`` lets a caller that has ALREADY counted pass the number in
    rather than paying for the same COUNT again (D4). Default None = count it here, so
    every existing caller is byte-identical."""
    n = _corpus_articles(session) if article_count is None else article_count
    return n < _YOUNG_CORPUS_ARTICLES


def _growth_math_row(term: dict, *, prefix: str = "") -> tuple[str, str]:
    """The math row for a rising term's ``growth`` -- named for what it actually is.

    ``queries._growth_of`` substitutes the recent COUNT into ``growth`` when the prior
    rate scaled to the window comes to less than one mention. This row printed the
    substitution as ``x{growth}`` under the label "Growth = recent rate / earlier rate",
    and its own worked division did not produce the number beside it: at 5,701 recent
    against 3 prior it showed ``(5701 / 7) / (3 / 30) = x5701`` when that division is
    8144.3. A math row that shows its work and gets it wrong is worse than one that shows
    none, because the reader can check it.

    The branch used to be on ``prior`` being truthy, which is the wrong question: the
    sentinel fires on ``expected < 1``, i.e. on any prior of 4 or fewer at 7-vs-30 days,
    so a prior of 3 took the ratio branch and claimed a division it had not done.
    """
    from src.analytics.queries import _growth_of

    recent, prior = term["recent"], term["prior"]
    expected = (prior / 30) * 7
    _, is_ratio = _growth_of(recent, expected)
    if is_ratio:
        return (
            f"{prefix}Growth = recent rate ÷ earlier rate",
            f"({recent} ÷ 7) ÷ ({prior} ÷ 30) = ×{term['growth']}",
        )
    if not prior:
        return (
            "Brand-new term — no earlier mentions to compare against",
            f"{recent} mentions, nothing prior to divide by",
        )
    return (
        "Too thin a baseline to divide by — this is the count, not a multiple",
        f"{recent} mentions, against {prior} in the 30 days before "
        f"(≈{round(expected, 2)} expected — under one mention)",
    )


def _small_corpus_note(session) -> str:
    return " " + frames_text(_small_corpus_note_frames(session))


def _small_corpus_note_frames(session) -> list[dict]:
    """The young-corpus note as ONE keyed frame, reused by every producer that adds it."""
    return [
        frame(
            "Early-corpus note: only {n} article(s) collected so far — read this as a "
            "first hint from a small sample, not an established pattern.",
            n=_corpus_articles(session),
        )
    ]


def _fx(**fields: list[dict]) -> dict:
    """Card kwargs for keyed text (click-through re-walk L-1/L-2/N-8, 2026-09-27).

    Each field's English is BUILT from its frames and the frames ride beside it in
    ``Card.i18n``, so the sentence Home translates and the English fallback cannot say
    different things. Words a reader should read in their language go in the template;
    names, terms, titles, dates and numbers go in the vars and stay as they are."""
    return {**{name: frames_text(frames) for name, frames in fields.items()}, "i18n": fields}


# --- Corpus maturity tier (evidence-tier header, ruled 2026-06-15) ---------- #
# A DESCRIPTIVE stage (never a score, never a composite) so a Home reader can
# calibrate how much weight to give the evidence cards. Derived only from REAL
# corpus facts: the article COUNT and the corpus AGE (first->last article span).
# The "early" boundary REUSES the existing young-corpus definition
# (_YOUNG_CORPUS_ARTICLES / _is_young) rather than inventing a second one, so the
# whole app agrees on what "young" means. The other constants are named here and
# surfaced verbatim in the UI hover (informed consent: the thresholds are shown).
#
#   early       -> a young corpus by article count (_is_young, < 200) OR a span
#                  shorter than _TIER_MIN_SPAN_DAYS: the cards rest on thin
#                  evidence, read with care.
#   established -> at least _TIER_ESTABLISHED_ARTICLES articles AND at least
#                  _TIER_ESTABLISHED_DAYS days of span: enough breadth and time
#                  for patterns to be more than a first hint.
#   developing  -> everything in between.
_TIER_MIN_SPAN_DAYS = 14
_TIER_ESTABLISHED_ARTICLES = 1000
_TIER_ESTABLISHED_DAYS = 90


def _corpus_age_days(session) -> int:
    """Days spanned by the corpus (oldest -> newest article), 0 if undated.

    Uses ``published_at`` when present, falling back to ``created_at`` (the ingest
    time) so an undated feed still yields an honest span. Cheap: one min/max query.
    """
    earliest = func.min(func.coalesce(Article.published_at, Article.created_at))
    latest = func.max(func.coalesce(Article.published_at, Article.created_at))
    lo, hi = session.query(earliest, latest).one()
    if lo is None or hi is None:
        return 0
    return max(0, (hi - lo).days)


def corpus_tier(session, *, article_count: int | None = None) -> dict:
    """The corpus maturity STAGE plus the real numbers + thresholds behind it.

    Pure (read-only); returns a plain dict — NO score field, NO composite. The UI
    shows the stage word beside the real ``articles``/``age_days`` and explains the
    thresholds (carried here) in the hover.
    """
    # D4 (field diagnostics 2026-09-11): this ran `SELECT count(Article.id)` TWICE --
    # once here and once inside `_is_young` -- and `/api/briefing` then paid for a third
    # in `_is_cache_stale`. Three identical counts over a 1.34M-row table, per request,
    # on a route measured at p95 60,113.8 ms. Counted once, threaded through; the
    # optional parameter keeps every other caller byte-identical.
    articles = _corpus_articles(session) if article_count is None else article_count
    age_days = _corpus_age_days(session)
    if _is_young(session, article_count=articles) or age_days < _TIER_MIN_SPAN_DAYS:
        tier = "early"
    elif articles >= _TIER_ESTABLISHED_ARTICLES and age_days >= _TIER_ESTABLISHED_DAYS:
        tier = "established"
    else:
        tier = "developing"
    return {
        "tier": tier,
        "articles": articles,
        "age_days": age_days,
        "thresholds": {
            "young_articles": _YOUNG_CORPUS_ARTICLES,
            "min_span_days": _TIER_MIN_SPAN_DAYS,
            "established_articles": _TIER_ESTABLISHED_ARTICLES,
            "established_days": _TIER_ESTABLISHED_DAYS,
        },
    }


# --- "Why am I seeing this?" (evidence-tiered cards, ruled 2026-06-10) ------- #
# Every trigger carries (a) ONE constant plain-language sentence per card type —
# constant so the exact-match i18n engine translates it into all 12 languages —
# and (b) math rows whose labels are constant (translated the same way) and
# whose values are numbers/symbols only (language-neutral). The specifics (term,
# source names) already live in the card title/summary; the plain sentence must
# stay generic or translation breaks.


def _trigger(plain: str, math_rows: Sequence[tuple[str, ...]]) -> dict:
    """A card's "Why am I seeing this?" trail. A math row is ``(label, value)``, or ``(label, value, hint)`` where ``hint`` is a
    constant sentence (translated like the label) shown as the label's hover: what the figure counts and what it leaves out."""
    rows = []
    for row in math_rows:
        if len(row) not in (2, 3):
            raise ValueError(f"a math row is (label, value) or (label, value, hint), got {len(row)} items")
        lb, v, *rest = row
        rows.append({"label": lb, "value": v, **({"hint": rest[0]} if rest else {})})
    return {"plain": plain, "math": rows}


#: Row 1248 (R1117): the hover on a watch card's "New since the watch last fired". Since row 1146 "new" means added to the library
#: after the watch last fired; an article revised in place keeps its place, so a revision alone does not fire it again. A watch with
#: no mark (never fired, its query or filters edited, or merged in from a backup, which keeps its firing history) counts every
#: match as new (watches.py ``_evaluate_each``).
WATCH_NEW_HINT = (
    "Counts articles added to your library since the watch last fired. Once it has fired, an article updated in place (a "
    "Wikipedia page, a law, a hazard or a statistics series that changed) keeps its place and is not counted as new, so a "
    "revision alone does not fire it again. Before its first firing, after its query or filters are edited, or when it came "
    "from a merged backup, every match counts as new."
)


def _articles_for_term(
    session, keyword_id: int, *, days: int, limit: int, end=None, exclude_sources: set[int] | frozenset[int] = frozenset()
):
    """Recent ``(Article, source_name)`` rows mentioning a keyword, newest first.

    Quarantined articles are excluded. Every caller of this helper turns the rows into
    a surfaced Lead card or its evidence list, so a page the screening judged
    not-an-article would otherwise become published evidence -- and a card's evidence
    is the one thing a reader clicks through to check.

    ``end`` (EXCLUSIVE upper bound) anchors the window to a CLOSED period instead of
    to today, so a producer asked for a bulletin's period returns the evidence that
    period saw rather than whatever has arrived since. Half-open ``[end - days,
    end)``, matching ``top_terms``/``trending``'s own ``end`` and the Bulletin's
    period tiling -- ``_window_filter``'s inclusive convention would double-count the
    boundary day across consecutive editions.

    ``end=None`` is BYTE-IDENTICAL to the previous behaviour, including the open
    upper bound: Home passes nothing and must keep exactly the cards it had.
    """
    from src.analytics.quarantine_scope import deleting_sources_select

    anchor = end or date.today()
    cutoff = anchor - timedelta(days=days)
    q = (
        session.query(Article, Source.name)
        .join(KeywordMentionRead, KeywordMentionRead.article_id == Article.id)
        .outerjoin(Source, Source.id == Article.source_id)
        .filter(KeywordMentionRead.keyword_id == keyword_id)
        .filter(KeywordMentionRead.observed_on >= cutoff)
        .filter(Article.quarantined.isnot(True))
        .filter(Article.source_id.not_in(deleting_sources_select()))  # R856 (4)
        .filter(not_a_law_text(KeywordMentionRead.article_id))  # R1179: a window by day, so what a figure left out is no evidence for it
    )
    if end is not None:
        q = q.filter(KeywordMentionRead.observed_on < end)
    if exclude_sources:  # row 807: the rising card opens the articles its floor counted, never a lane's
        q = q.filter(Article.source_id.not_in(sorted(exclude_sources)))
    return q.order_by(KeywordMentionRead.observed_on.desc(), Article.id.desc()).limit(limit).all()


def _evidence_from_articles(rows, *, limit: int = 4) -> list[dict]:
    out: list[dict] = []
    seen: set[int] = set()
    for article, source_name in rows:
        if article.id in seen:
            continue
        seen.add(article.id)
        out.append(
            {
                "title": article.title,
                "url": article.url,
                "source": source_name,
                # The OUTLET the article's source belongs to (row J, R146): a lead's independent-source count reads this,
                # never the feed label above, so two feeds of one site are one voice.
                "outlet": outlet_key(article.source_id, article.source.domain if article.source is not None else None),
                "published_at": article.published_at.isoformat() if article.published_at else None,
                "article_id": article.id,
            }
        )
        if len(out) >= limit:
            break
    return out


def _is_month_word(term: str | None, *, is_entity: bool = False) -> bool:
    """Row 807 (c): a month name the date extractor knows (its language-agnostic table and its language-gated one,
    ``month_occupancy.month_vocabulary``) is a dateline, not a topic. The keyword stoplist bans only some languages'
    month names (Romanian, Turkish, Arabic, Finnish, Bengali and Hindi ones reached Home as "rising" and "flooding"
    terms); adding them there changes what indexing writes, which is held, so Home leaves them out at read time.
    STATED LIMITS: only names in the extractor's tables (several three-letter abbreviations are not there), and the
    Thai and Jalali tables are not used (Jalali month names are also common Persian words). An ENTITY is never a
    dateline word here: "Mars" the planet or "May" the person keeps its card (review read)."""
    if not term or is_entity:
        return False
    from src.analytics.month_occupancy import month_vocabulary

    where = month_vocabulary().get(term.strip().lower()) or ()
    return "global" in where or "gated" in where


def _flood_month_word(session, item: dict) -> bool:
    """``_is_month_word`` for a flooded-topic item, whose keyword's entity flag is read only when its term IS a month
    name (one primary-key read for those few items, none for the rest)."""
    if not _is_month_word(item.get("term")):
        return False
    from src.database.models import Keyword

    kid = item.get("keyword_id")
    is_entity = bool(kid is not None and session.query(Keyword.is_entity).filter(Keyword.id == kid).scalar())
    return not is_entity


def _lane_source_ids(session) -> set[int]:
    """Row 807: the sources that are an import LANE, not a news outlet -- a Wikipedia edition, a tracked-law or hazard
    feed, an official-statistics producer (``src.catalog.provenance``, the channel class every other surface reads).
    Their documents are not coverage: a legal code repeats its own function words thousands of times and an encyclopedia
    edition its image and category markup, and none of them is an outlet reporting a story.

    The SQL pre-filter is the one ``provenance.ensure_channel_tags`` uses (a bounded set, never the whole sources table);
    ``provenance_of`` then decides, so the two definitions cannot drift."""
    from sqlalchemy import or_

    from src.catalog.provenance import HAZARD, LAW, STATISTICS, WIKIPEDIA, provenance_of

    lanes = {WIKIPEDIA, LAW, HAZARD, STATISTICS}
    rows = (
        session.query(Source.id, Source.domain, Source.source_type)
        .filter(
            or_(
                Source.domain.like("%.wikipedia.org"),
                Source.domain == "wikipedia.org",
                Source.domain.like("law.%.local"),
                Source.domain.like("hazard.%.local"),
                Source.source_type.in_(["law", "legal", "ip", "statistics", "hazard"]),
            )
        )
        .all()
    )
    return {int(sid) for sid, dom, st in rows if provenance_of(dom, st) in lanes}


# --------------------------------------------------------------------------- #
#  Rising now — trending keywords/entities (composes /api/insights/trending)
# --------------------------------------------------------------------------- #
def _recent_spread(
    session,
    keyword_id: int,
    *,
    window_days: int,
    end: date | None,
    outlets: OutletMap,
    lane_sources: set[int] | frozenset[int] = frozenset(),
) -> tuple[set[int], int]:
    """``(article ids, outlets)`` carrying a keyword in the recent window ``trending`` compares, quarantined articles (R101)
    and lost-article stand-ins left out. The window is ``trending``'s own: ``[end - window_days, end)``, ``end`` defaulting
    to the end of today.

    It reads the mention's own denormalised ``source_id`` and never joins ``articles``: that join drags whole article rows
    through the codec (the trap ``models.py`` measures), once per candidate term. Only a mention written before
    ``source_id`` existed (NULL) is looked up on its article, by primary key."""
    from src.analytics.law_slice import dated_by_day

    w_end = (date.today() + timedelta(days=1)) if end is None else end
    rows = (
        session.query(KeywordMentionRead.article_id, KeywordMentionRead.source_id)
        .filter(KeywordMentionRead.keyword_id == keyword_id)
        .filter(KeywordMentionRead.observed_on >= w_end - timedelta(days=window_days))
        .filter(KeywordMentionRead.observed_on < w_end)
        .filter(dated_by_day(KeywordMentionRead.article_id))  # R101
        .filter(not_a_stand_in_article_id(KeywordMentionRead.article_id))
        .distinct()
        .all()
    )
    by_article: dict[int, int | None] = {}
    for aid, sid in rows:
        if aid is None:
            continue
        if sid is not None or aid not in by_article:
            by_article[aid] = sid
    missing = [aid for aid, sid in by_article.items() if sid is None]
    if missing:
        for aid, sid in session.query(Article.id, Article.source_id).filter(Article.id.in_(missing)):
            by_article[aid] = sid
    if lane_sources:  # row 807: a lane document is neither an article nor an outlet of the floor
        by_article = {aid: sid for aid, sid in by_article.items() if sid not in lane_sources}
    return set(by_article), len({outlets.key(sid) for sid in by_article.values() if sid is not None})


def rising_now(session, *, as_of: date | None = None) -> list[Card]:
    """``as_of`` (EXCLUSIVE) anchors every window here to a CLOSED period.

    Both halves have to take it or the card is anchored in name only: the trending
    arithmetic AND the evidence rows. Passing it to one and not the other would
    produce a card whose numbers are the period's and whose examples are this
    morning's -- which reads as a period card and is not one.
    """
    from src.analytics import queries as q
    from src.signals.intervals import rate_ratio_interval

    young = _is_young(session)
    min_recent = 2 if young else 3
    data = q.trending(session, limit=_RISING_CANDIDATES, min_recent=min_recent, end=as_of)
    note = _small_corpus_note_frames(session) if young else []
    scanned = data.get("scanned", 0)
    outlets = OutletMap(session)
    # Row 807 (b): R732's floor passed on field stores for a legal code's function words and an encyclopedia's markup
    # words, because the law and Wikipedia lanes counted as articles in outlets. They count for neither now. The ratio
    # and the mention counts are still trending's, over the whole corpus (a stated limit: the card's "recent" can include
    # a lane's mentions of a term that ALSO passed the floor in news).
    lane_sources = _lane_source_ids(session)
    cards: list[Card] = []
    held: list[tuple[dict, int, set[int], int]] = []
    for term in data.get("terms", []):
        if len(cards) >= _MAX_RISING:
            break
        if _is_month_word(term.get("normalized") or term["term"], is_entity=term.get("kind", "term") != "term"):
            continue  # row 807 (c): a dateline word, not a rising topic
        kw = resolve_keyword(session, term["term"])
        if kw is None:
            continue
        recent_ids, n_outlets = _recent_spread(
            session, kw.id, window_days=7, end=as_of, outlets=outlets, lane_sources=lane_sources
        )
        n_articles = len(recent_ids)
        if n_articles < RISING_MIN_ARTICLES or n_outlets < RISING_MIN_OUTLETS:
            held.append((term, kw.id, recent_ids, n_outlets))
            continue
        rows = _articles_for_term(session, kw.id, days=14, limit=6, end=as_of, exclude_sources=lane_sources)
        ci = rate_ratio_interval(
            term["recent"], term["prior"], window_days=7, baseline_days=30
        )
        math_rows = [
            ("Mentions in the last 7 days", str(term["recent"])),
            ("Mentions in the 30 days before that", str(term["prior"])),
            _growth_math_row(term),
            (
                "How sure can we be? (95% interval)"
                if ci
                else "Too few mentions for a confidence interval",
                f"×{round(ci.low, 2)} – ×{round(ci.high, 2)}" if ci else "—",
            ),
            ("Minimum recent mentions required", f"≥ {min_recent} ✓"),
            ("Articles carrying it in the last 7 days", f"{n_articles} (≥ {RISING_MIN_ARTICLES} ✓)"),
            ("Outlets carrying it in the last 7 days", f"{n_outlets} (≥ {RISING_MIN_OUTLETS} ✓)"),
            ("Terms scanned to pick the top few", f"{scanned} → {_MAX_RISING}"),
        ]
        # Row 807 (a): ``growth`` is the recent COUNT, not a multiple, whenever the prior rate scaled to the window comes to
        # under one mention (``queries._growth_of``). The math row already said so; the summary printed that count as
        # "~2553×". The two existing keyed sentences the bulletin and the Keywords page use for the same case say the
        # counts instead, and the signal names what its value is.
        is_ratio = bool(term.get("growth_is_ratio", True))
        if is_ratio:
            headline = frame(
                "Mentions of “{term}” are running ~{growth}× the prior-period "
                "rate ({recent} recent vs {prior} before).",
                term=term["term"], growth=term["growth"],
                recent=term["recent"], prior=term["prior"],
            )
        elif not term["prior"]:
            headline = frame("{n} mentions — new in this period, nothing prior to compare", n=term["recent"])
        else:
            headline = frame(
                "{n} mentions, against {prior} in the {window} — too thin a baseline to divide by",
                n=term["recent"], prior=term["prior"], window="prior period", tr=("window",),
            )
        cards.append(
            Card(
                type="rising",
                title=f"“{term['term']}” is rising",
                # S4.5 reference producer: a TRANSLATABLE title — the frame is a fixed
                # keyable template ×12, the keyword term stays DATA (never translated).
                title_i18n="“{term}” is rising",
                title_vars={"term": term["term"]},
                **_fx(
                    summary=[
                        headline,
                        frame(
                            "They come from {articles} articles in {outlets} outlets.",
                            articles=n_articles, outlets=n_outlets,
                        ),
                    ],
                    caveat=[
                        frame(
                            "A rising count reflects your source set, not the world; a ratio "
                            "is not a significance test, and small samples are noisy."
                        ),
                        *note,
                    ],
                    method=[
                        frame(data.get(
                            "method", "recent volume vs prior-period rate (a ratio, not a significance test)"
                        )),
                        _rising_floor_frame(),
                    ],
                ),
                bucket="rising",
                signal={
                    "metric": "growth_ratio" if is_ratio else "recent_mentions",
                    "growth_is_ratio": is_ratio,
                    "value": term["growth"],
                    "recent": term["recent"],
                    "prior": term["prior"],
                    "kind": term["kind"],
                    "ci95": [round(ci.low, 4), round(ci.high, 4)] if ci else None,
                    "scanned": scanned,
                    "articles": n_articles,
                    "outlets": n_outlets,
                },
                trigger=_trigger(
                    "This word or name suddenly appears much more often in the articles "
                    "you collected than it did before. A jump like that usually means a "
                    "story is moving.",
                    math_rows,
                ),
                evidence=_evidence_from_articles(rows),
                n=term["recent"],
                key=term["normalized"],
                article_ids=sorted({a.id for a, _ in rows}),  # F1: carry the exact set so the click opens it
            )
        )
    if not cards and held:
        cards.append(_rising_held_card(session, held, scanned=scanned, note=note, as_of=as_of))
    return cards


def _rising_floor_frame() -> dict:
    """The method sentence that states R732's floor, keyed so it reads in the UI language."""
    return frame(
        "A term is shown only when its mentions in the last 7 days come from at least {articles} articles in at "
        "least {outlets} outlets; the ratio itself counts mentions.",
        articles=RISING_MIN_ARTICLES, outlets=RISING_MIN_OUTLETS,
    )


def _rising_held_card(
    session, held: list[tuple[dict, int, set[int], int]], *, scanned: int, note: list[dict], as_of: date | None
) -> Card:
    """R732's honest state: terms DID rise, but each in too few articles or outlets to be shown as rising. Never a
    relaxed threshold. It opens the recent articles those terms came from, so the reader can see what the narrow ones
    were; ``n`` is that article set, so the card never links more articles than its ``n``."""
    shown = held[:_MAX_RISING]
    ids = sorted({aid for _, _, recent, _ in held for aid in recent})
    rows: list = []
    for _, kw_id, _, _ in shown:  # evidence rows only for the terms the card names, read once the card is certain
        rows.extend(_articles_for_term(session, kw_id, days=7, limit=2, end=as_of))
    math_rows = [
        ("Terms that rose but stayed below the floor", str(len(held))),
        ("Floor: articles / outlets in the last 7 days", f"≥ {RISING_MIN_ARTICLES} / ≥ {RISING_MIN_OUTLETS}"),
        ("Terms scanned to pick the top few", f"{scanned} → {_MAX_RISING}"),
        (
            "Narrow terms (recent mentions · articles / outlets)",
            "; ".join(f"“{term['term']}” {term['recent']} · {len(recent)} / {outs}" for term, _, recent, outs in shown),
        ),
    ]
    return Card(
        type="rising_held",
        **_fx(
            title=[frame("Nothing is rising across outlets yet")],
            summary=[
                frame(
                    "Terms that rose: {n}. Each came from fewer than {articles} articles or {outlets} outlets, so "
                    "none is shown as rising.",
                    n=len(held), articles=RISING_MIN_ARTICLES, outlets=RISING_MIN_OUTLETS,
                )
            ],
            caveat=[
                frame(
                    "A word that rises in one outlet is usually that outlet's own wording; it becomes a rising lead "
                    "once it spreads."
                ),
                *note,
            ],
            method=[
                frame("recent volume vs prior-period rate (a ratio, not a significance test)"),
                _rising_floor_frame(),
            ],
        ),
        bucket="rising",  # the Rising family's own honest empty state, where a reader looks for rising terms
        signal={
            "metric": "rising_below_floor",
            "value": len(held),
            "min_articles": RISING_MIN_ARTICLES,
            "min_outlets": RISING_MIN_OUTLETS,
            "terms": [
                {"term": term["term"], "recent": term["recent"], "articles": len(recent), "outlets": outs}
                for term, _, recent, outs in held
            ],
        },
        trigger=_trigger(
            "Some words did rise in your collection, but each one in too few articles or outlets to count as a "
            "story moving.",
        math_rows,
        ),
        evidence=_evidence_from_articles(rows[:6]),
        n=len(ids),
        # the held terms name the state, so dismissing one "nothing rising" never hides the next, different one
        key="rising-held:" + ",".join(sorted(term["normalized"] for term, _, _, _ in held)),
        article_ids=ids,
    )


# --------------------------------------------------------------------------- #
#  Framing split — same topic, divergent tone per source (needs [analysis])
# --------------------------------------------------------------------------- #
def framing_split(session, *, as_of: date | None = None) -> list[Card]:
    """``as_of`` anchors the trending pick AND the article rows it reads tone over."""
    try:
        from src.analytics import queries as q
        from src.awareness.framing import compare_framing
    except ImportError:
        _LOG.info("framing_split skipped: the [analysis] extra (VADER) is not installed.")
        return []

    young = _is_young(session)
    trending = q.trending(
        session, limit=3, min_recent=2 if young else 3, end=as_of
    ).get("terms", [])
    outlets = OutletMap(session)
    lane_sources = _lane_source_ids(session)  # row 807 (f): an encyclopedia or law lane is not an outlet framing a term
    for term in trending:
        kw = resolve_keyword(session, term["term"])
        if kw is None:
            continue
        rows = _articles_for_term(
            session, kw.id, days=21, limit=_FRAMING_ARTICLE_CAP, end=as_of
        )
        by_source: dict[str, list[dict]] = {}
        for article, source_name in rows:
            if not source_name or article.source_id in lane_sources:
                continue
            # an OUTLET, not a feed: one site's two feeds are not two outlets framing a term differently (row J, R146)
            by_source.setdefault(outlets.label(article.source_id, source_name), []).append(
                {
                    "title": article.title,
                    "content": article.get_content(),
                    "url": article.url,
                    # LOAD-BEARING: framing gates tone on this (VADER is English-only).
                    "language": article.language or article.detected_language,
                    "published_at": article.published_at.isoformat()
                    if article.published_at
                    else None,
                }
            )
        if len(by_source) < 2:
            continue
        result = compare_framing(by_source)
        framings = result.get("framing", [])
        # Only MEASURED outlets can take part in a tone comparison. An outlet whose
        # coverage VADER cannot read has avg_tone None: it is not a third, "neutral"
        # position, and sorting on it would raise. Excluding it makes the card's own
        # denominators honest -- the split is among the outlets we could actually measure.
        measured = [f for f in framings if f.get("avg_tone") is not None]
        if len(measured) < 2:
            continue
        labels = {f["tone_label"] for f in measured}
        # A split = at least one source reads positive and another negative on the
        # SAME topic. We surface the divergence; we never call either one biased.
        if not ({"positive", "negative"} <= labels):
            continue
        framings_sorted = sorted(measured, key=lambda f: f["avg_tone"])
        low, high = framings_sorted[0], framings_sorted[-1]
        evidence = []
        for f in (high, low):
            for hd in f.get("headlines", [])[:2]:
                evidence.append(
                    {
                        "title": hd.get("title"),
                        "url": hd.get("url"),
                        "source": f["source"],
                        "published_at": hd.get("published_at"),
                    }
                )
        spread = round(high["avg_tone"] - low["avg_tone"], 2)
        math_rows = [
            ("Most-positive outlet's tone (VADER, −1…+1)", f"{high['avg_tone']:+.2f}"),
            ("Most-negative outlet's tone (VADER, −1…+1)", f"{low['avg_tone']:+.2f}"),
            ("Tone spread = positive − negative", f"{spread:+.2f}"),
            ("Outlets compared on this topic", str(len(by_source))),
            # VADER is English-only, so state the tone denominators rather than letting
            # the spread read as though every outlet/piece had been measured.
            ("Outlets whose tone was measurable (English only)", str(len(measured))),
            ("Pieces of coverage analysed", str(result.get("total_articles") or 0)),
            (
                "Pieces whose tone was measurable (English only)",
                str(result.get("tone_measured_articles") or 0),
            ),
        ]
        return [
            Card(
                type="framing_split",
                # F1 follow-up (2026-07-01): hard-link the exact articles the framing
                # comparison analysed so the click opens them, not a broad term search.
                article_ids=sorted({a.id for a, _ in rows}),
                trigger=_trigger(
                    "Two of your sources cover the same topic but in opposite emotional "
                    "registers — one reads positive, another negative. That divergence is "
                    "worth a closer look; it never means either outlet is biased.",
                    math_rows,
                ),
                **_fx(
                    title=[frame("“{keyword}”: outlets frame it differently", keyword=term["term"])],
                    summary=[
                        # The split gate above needs a positive AND a negative outlet, so
                        # the highest tone reads positive and the lowest negative: the two
                        # words live in the keyed sentence, where a translator can agree them.
                        frame(
                            "On “{keyword}”, {high_source} reads positive (tone {high_value}) "
                            "while {low_source} reads negative (tone {low_value}).",
                            keyword=term["term"],
                            high_source=high["source"], high_value=f"{high['avg_tone']:+.2f}",
                            low_source=low["source"], low_value=f"{low['avg_tone']:+.2f}",
                        )
                        if (high["tone_label"], low["tone_label"]) == ("positive", "negative")
                        else frame(
                            "On “{keyword}”, {high_source} reads {high_tone} (tone {high_value}) "
                            "while {low_source} reads {low_tone} (tone {low_value}).",
                            keyword=term["term"],
                            high_source=high["source"], high_tone=high["tone_label"],
                            high_value=f"{high['avg_tone']:+.2f}",
                            low_source=low["source"], low_tone=low["tone_label"],
                            low_value=f"{low['avg_tone']:+.2f}",
                        )
                    ],
                    caveat=[
                        *numeric_frames(result.get("caveat", "")),
                        frame(
                            "Tone is valence, not stance: negative tone may be alarm, grief OR "
                            "skepticism. This is a signal to read, never a label that an outlet "
                            "is biased."
                        ),
                    ],
                ),
                bucket="debunk",
                signal={
                    "metric": "tone_spread",
                    "value": round(high["avg_tone"] - low["avg_tone"], 4),
                    "high": {"source": high["source"], "tone": high["avg_tone"]},
                    "low": {"source": low["source"], "tone": low["avg_tone"]},
                },
                method="VADER compound sentiment of each outlet's coverage of the term",
                evidence=evidence,
                n=result.get("total_articles"),
                key=term["normalized"],
            )
        ]
    return []


# --------------------------------------------------------------------------- #
#  Record reshaped — large/flagged Wikipedia edits (composes the wiki flagging)
# --------------------------------------------------------------------------- #
def record_reshaped(session) -> list[Card]:
    rows = (
        session.query(WikiRevision, WikiPage)
        .join(WikiPage, WikiPage.id == WikiRevision.page_id)
        .filter(WikiRevision.flagged.is_(True))
        .order_by(WikiRevision.timestamp.desc(), WikiRevision.id.desc())
        .limit(_MAX_WIKI)
        .all()
    )
    cards: list[Card] = []
    for rev, page in rows:
        reasons = (rev.flag_reasons or "").replace(",", ", ")
        reason_count = len([r for r in (rev.flag_reasons or "").split(",") if r])
        url = f"https://{page.wiki}.wikipedia.org/wiki/{page.title.replace(' ', '_')}?diff={rev.revid}"
        math_rows = [
            ("Size change of this edit (bytes)", f"{rev.delta_bytes:+}"),
            ("Flag reasons raised on it", str(reason_count)),
            ("Made by an anonymous editor", "✓" if rev.editor_anon else "—"),
            ("Revision id (anchors the diff)", str(rev.revid)),
        ]
        cards.append(
            Card(
                type="record_reshaped",
                trigger=_trigger(
                    "An edit to a tracked Wikipedia page tripped one of the honest "
                    "large-edit flags — by its size or its pattern. The flag only means "
                    "a human should open the diff and judge; it is never a verdict of vandalism.",
                    math_rows,
                ),
                **_fx(
                    title=[
                        frame("Wikipedia ({wiki}): “{title}” reshaped", wiki=page.wiki, title=page.title)
                    ],
                    summary=[
                        frame(
                            "A flagged edit changed “{title}” by {delta} bytes — {reasons}.",
                            title=page.title, delta=f"{rev.delta_bytes:+}", reasons=reasons,
                        )
                        if reasons
                        else frame(
                            "A flagged edit changed “{title}” by {delta} bytes.",
                            title=page.title, delta=f"{rev.delta_bytes:+}",
                        )
                    ],
                ),
                bucket="watch",
                signal={
                    "metric": "delta_bytes",
                    "value": rev.delta_bytes,
                    "flag_reasons": (rev.flag_reasons or "").split(",") if rev.flag_reasons else [],
                    "editor_anon": bool(rev.editor_anon),
                },
                method="Honest large-edit flagging at ingest (size delta, revert/blank tags, anon/burst, optional ORES).",
                caveat=(
                    "A flag marks an edit worth a human look — size or pattern — not a judgement that "
                    "it is vandalism or revisionism. Open the diff and decide."
                ),
                evidence=[
                    {
                        "title": f"{page.title} (diff {rev.revid})",
                        "url": url,
                        "source": f"{page.wiki}.wikipedia.org",
                        "published_at": rev.timestamp.isoformat() if rev.timestamp else None,
                    }
                ],
                n=1,
                key=f"{page.wiki}:{page.title}:{rev.revid}",
            )
        )
    return cards


# --------------------------------------------------------------------------- #
#  Price ↔ narrative — honest commodity correlation (needs [analysis] / scipy)
# --------------------------------------------------------------------------- #
# S2.4 (row 14, 2026-07-18 field export): a null result (CORN r=0.17 p=0.721; COFFEE
# p=0.712; BRENT p=0.514) is not a Lead -- it stays visible in the markets exploration
# surface, it just never claims a Home slot. A Lead needs BOTH a stated significance
# level AND a real, non-trivial effect size.
_PRICE_NARRATIVE_R_MIN = 0.3


def price_narrative(session) -> list[Card]:
    try:
        from src.commodity.correlation import correlate_price_with_news
    except ImportError:
        _LOG.info("price_narrative skipped: the [analysis] extra (scipy) is not installed.")
        return []

    symbols = [
        s for (s,) in session.query(CommodityPrice.symbol).distinct().limit(_MAX_SYMBOLS * 3)
    ]
    cards: list[Card] = []
    for symbol in symbols:
        if len(cards) >= _MAX_SYMBOLS:
            break
        points = [
            (d, float(p))
            for d, p in session.query(CommodityPrice.observed_on, CommodityPrice.price)
            .filter(CommodityPrice.symbol == symbol)
            .order_by(CommodityPrice.observed_on.asc())
            .all()
        ]
        if len(points) < 4:
            continue
        rule = session.query(MarketExtractionRule).filter_by(symbol=symbol).first()
        label = rule.label if rule and rule.label else symbol
        # EXACT resolution only, on BOTH attempts -- audit §4.1 (P0), second site.
        # The audit named the trend endpoint; this producer has the identical defect
        # and a worse consequence, because it does not merely LABEL a chart with the
        # commodity's name, it runs a significance test against whatever keyword the
        # fuzzy `LIKE %term%` fallback landed on and publishes the result as a Lead.
        # Measured on the live corpus 2026-09-09, BEFORE this line changed: all three
        # symbols carrying prices resolved to unrelated words -- Dy -> "already",
        # Nd -> "indiqué", Pr -> "proposed" (36, 28 and 37 dated mentions
        # respectively). What that corpus did NOT do is publish a card from them:
        # correlate_price_with_news returned insufficient_data with n=0 for all
        # three, because the price dates and those keywords' article dates did not
        # overlap. So on this corpus the defect is LATENT, and saying otherwise
        # would be inventing the very kind of number this guard exists to prevent.
        #
        # It is still a P0 and the guard still belongs here, at the resolution step,
        # because the thing standing between a wrong pairing and a published Lead is
        # a date overlap -- an accident of corpus size, not a check. "already" is one
        # of the most common words in an English corpus; on a larger one it WILL
        # share dates with a price series. So the overlap was CONSTRUCTED rather than
        # waited for (tests/test_price_narrative_exact_resolution.py), and this is
        # verbatim what the pre-fix code then published to Home:
        #
        #     Dy: price moves vs coverage
        #     Daily price change and news volume for Dy correlate +0.97
        #     (p=0.00522, n=5).
        #     Why am I seeing this? On the days where you have both a price for this
        #     commodity and coverage about it, the price moves and the volume of
        #     coverage tend to rise and fall together.
        #
        # card.key == "already". A significance-tested correspondence, with its
        # arithmetic shown, between dysprosium's price and an English adverb.
        #
        # The label attempt is still tried first and the symbol second, unchanged --
        # a commodity's keyword is its NAME ("crude oil"), not its ticker ("CL=F").
        # What changes is that a name with no keyword of its own now resolves to
        # NOTHING and the commodity is skipped, which is the honest answer its
        # sibling lenses already give ("No keywords yet").
        kw = (
            resolve_keyword(session, label, exact=True)
            or resolve_keyword(session, symbol, exact=True)
        )
        if kw is None:
            continue
        mentions = (
            session.query(KeywordMentionRead.article_id, KeywordMentionRead.observed_on)
            .filter(
                KeywordMentionRead.keyword_id == kw.id,
                KeywordMentionRead.observed_on.isnot(None),
                # the mentions kept for a lost article: a stand-in is no article, and its date would feed the significance test that promotes the Lead
                not_a_stand_in_article_id(KeywordMentionRead.article_id),
                not_a_law_text(KeywordMentionRead.article_id),  # R1179: a law's day is the day the app read it, no coverage of a price
            )
            .all()
        )
        article_dates = [d for _, d in mentions]
        result = correlate_price_with_news(points, article_dates)
        if result.insufficient_data or result.coefficient is None:
            continue
        if result.significant is not True or abs(result.coefficient) < _PRICE_NARRATIVE_R_MIN:
            continue  # a null/borderline result is not a Lead -- see it in /#markets instead
        math_rows = [
            ("Correlation r (−1…+1)", f"{result.coefficient:+.2f}"),
            ("p-value (how likely by chance)", f"{result.p_value:.3g}"),
            ("Overlapping days compared (n)", str(result.n)),
            (
                "Significant at p < 0.05",
                ("✓" if result.significant else "—") if result.significant is not None else "—",
            ),
        ]
        cards.append(
            Card(
                type="price_narrative",
                trigger=_trigger(
                    "On the days where you have both a price for this commodity and "
                    "coverage about it, the price moves and the volume of coverage tend "
                    "to rise and fall together. Moving together is not proof one causes the other.",
                    math_rows,
                ),
                **_fx(
                    title=[frame("{label}: price moves vs coverage", label=label)],
                    summary=[
                        frame(
                            "Daily price change and news volume for {label} correlate {r} "
                            "(p={p}, n={n}).",
                            label=label, r=f"{result.coefficient:+.2f}",
                            p=f"{result.p_value:.3g}", n=result.n,
                        )
                    ],
                ),
                bucket="context",
                signal={
                    "metric": f"{result.method}_r",
                    "value": round(result.coefficient, 4),
                    "p_value": result.p_value,
                    "significant": result.significant,
                    "symbol": symbol,
                },
                method=(
                    f"{result.method} correlation of daily price change vs daily article count "
                    f"on shared dates. Only surfaced as a Lead when significant (p < 0.05) AND "
                    f"|r| >= {_PRICE_NARRATIVE_R_MIN} — a null or borderline result stays visible "
                    f"in the markets exploration view, it never claims a Home slot."
                ),
                caveat=result.caveat,
                evidence=[
                    {
                        "title": f"{label} price series & coverage",
                        "url": "/#markets",
                        "source": (rule.market if rule and rule.market else None),
                    }
                ],
                # The actual analyzed set: the articles carrying the RESOLVED keyword
                # (kw.normalized_term may differ from the raw commodity symbol/ticker --
                # e.g. "crude oil" vs "CL=F" -- so the key must be the term that was
                # really searched, never the ticker, or a click re-runs a search for a
                # string the keyword index never indexed and finds nothing).
                article_ids=sorted({a for a, _ in mentions})[:2000],
                n=result.n,
                key=kw.normalized_term,
            )
        )
    return cards


# --------------------------------------------------------------------------- #
#  Stale data — feeds gone cold / extraction rules that stopped matching
# --------------------------------------------------------------------------- #
def stale_data(session) -> list[Card]:
    rules = session.query(MarketExtractionRule).filter_by(enabled=True).all()
    if not rules:
        return []
    now = datetime.now(UTC)
    stale: list[MarketExtractionRule] = []
    for r in rules:
        last = r.last_run_at
        if last is not None and last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        cold = last is None or (now - last) > timedelta(days=_STALE_DAYS)
        failed = bool(r.last_status) and any(
            w in r.last_status.lower() for w in ("fail", "no match", "error", "missing")
        )
        if cold or failed:
            stale.append(r)
    if not stale:
        return []
    sample = ", ".join(f"{r.label or r.symbol}" for r in stale[:5])
    math_rows = [
        ("Price feeds you have enabled", str(len(rules))),
        ("Of which, silent or failing", str(len(stale))),
        ("A feed counts as cold after this many days", f"> {_STALE_DAYS}"),
    ]
    return [
        Card(
            type="stale_data",
            trigger=_trigger(
                "Some of the price feeds you rely on have stopped delivering fresh "
                "numbers, or reported an error on their last run. The figures they "
                "show may be out of date until they run again.",
                math_rows,
            ),
            **_fx(
                title=[frame("{n} price feed(s) need attention", n=len(stale))],
                summary=[
                    frame(
                        "{n} enabled extraction rule(s) are cold (>{days}d) or last reported a "
                        "problem — e.g. {sample}.",
                        n=len(stale), days=_STALE_DAYS, sample=sample,
                    )
                ],
            ),
            bucket="trust",
            signal={
                "metric": "stale_rules",
                "value": len(stale),
                "rules": [
                    {
                        "symbol": r.symbol,
                        "label": r.label,
                        "last_status": r.last_status,
                        "last_run_at": r.last_run_at.isoformat() if r.last_run_at else None,
                    }
                    for r in stale[:20]
                ],
            },
            method=f"Extraction rules whose last_run_at is older than {_STALE_DAYS} days or whose last_status reports a failure.",
            caveat="A stale feed means the *number* may be old or its selector broke — not that the price moved. Re-run or fix the rule.",
            evidence=[{"title": "Markets — extraction rules", "url": "/#markets", "source": None}],
            n=len(stale),
            key="stale-feeds",
        )
    ]


# --------------------------------------------------------------------------- #
#  Diet self-audit — concentration of *your* corpus over its sources
# --------------------------------------------------------------------------- #
def diet_self_audit(session) -> list[Card]:
    from src.signals import concentration

    cutoff = datetime.now(UTC) - timedelta(days=_DIET_DAYS)
    rows = (
        session.query(Source.id, Source.name, func.count(Article.id))
        .join(Article, Article.source_id == Source.id)
        .filter(Article.created_at >= cutoff, not_counted(Article.id))  # R831
        .group_by(Source.id)
        .all()
    )
    # Row 807 (f): a reading diet is the outlets you read; a Wikipedia edition or a hazard feed is a lane, and was the
    # diet's "top source" on field stores.
    lane_sources = _lane_source_ids(session)
    counts = {name or "(unknown)": int(c) for sid, name, c in rows if c and sid not in lane_sources}
    total = sum(counts.values())
    # Young-corpus gate: 5 articles over >=2 sources is enough to STATE the split
    # honestly (it is a real count) — the small-n caveat says how early it is.
    if total < 5 or len(counts) < 2:
        return []  # too little to say anything honest about a "diet"
    note = _small_corpus_note_frames(session) if total < 20 else []
    result = concentration(counts, top_n=3)
    if result.top_share is None:
        return []
    top_labels = ", ".join(s["label"] for s in result.shares[:3])
    pct = round(result.top_share * 100)
    from src.signals.intervals import wilson_interval

    top3_count = round(result.top_share * total)
    ci = wilson_interval(top3_count, total)
    # The exact analyzed set for a click-through: every article the concentration stat
    # was computed over (bounded, most-recent-first -- a whole-corpus aggregate has no
    # single narrower topic, so this IS the honest set, never a synthetic "diet" text
    # search that would re-run an unrelated literal-word query on click).
    article_ids = [
        r[0]
        for r in session.query(Article.id)
        .filter(Article.created_at >= cutoff)
        .filter(Article.source_id.not_in(sorted(lane_sources)) if lane_sources else true())  # row 807 (f): the set counted
        .order_by(Article.created_at.desc())
        .limit(2000)
        .all()
    ]
    math_rows = [
        (f"Articles collected in the last {_DIET_DAYS} days", str(total)),
        ("Of which, from your top 3 sources", str(top3_count)),
        ("Top-3 share = top-3 articles ÷ all articles", f"{top3_count} ÷ {total} = {pct}%"),
        (
            "How sure can we be? (95% interval)",
            f"{round(ci.low * 100)}% – {round(ci.high * 100)}%" if ci else "—",
        ),
        ("Minimum required: 5 articles across 2 sources", f"{total} · {len(counts)} ✓"),
    ]
    concentrated = result.top_share >= _DIET_CONCENTRATED_MIN_SHARE
    diet_vars = {
        "days": _DIET_DAYS, "n": result.n, "pct": pct,
        "gini": f"{result.gini:.2f}", "top": top_labels,
    }
    if concentrated:
        title = frame("Your reading diet leans on a few sources")
        trigger_plain = (
            "Most of what you've collected recently comes from just a few sources. "
            "This Lead shows you that share, so you can decide whether your reading "
            "mix is what you want it to be."
        )
        summary = frame(
            "Over the last {days} days, the top 3 of {n} sources account for ~{pct}% of what "
            "you collected (Gini {gini}). Top: {top}.",
            **diet_vars,
        )
    else:
        title = frame("Your reading diet is broad")
        trigger_plain = (
            "Your recent collection is NOT concentrated in a few sources — even your "
            "busiest three account for a small share of the total. This Lead shows you "
            "that spread."
        )
        summary = frame(
            "Over the last {days} days, your top 3 of {n} sources account for only ~{pct}% of "
            "what you collected (Gini {gini}) — a broad spread, not a concentrated diet. "
            "Top: {top}.",
            **diet_vars,
        )
    return [
        Card(
            type="diet_self_audit",
            trigger=_trigger(trigger_plain, math_rows),
            **_fx(
                title=[title],
                summary=[summary],
                method=[
                    *numeric_frames(result.method),
                    frame(
                        "'Leans on a few' vs 'broad' is decided by the top-3 share against a "
                        "stated {threshold} threshold — the wording always follows the number.",
                        threshold=f"{_DIET_CONCENTRATED_MIN_SHARE:.0%}",
                    ),
                ],
                caveat=[
                    *numeric_frames(result.caveat),
                    frame(
                        "This groups by source, not owner: several sources may share one owner, "
                        "so true concentration may be higher. Selection is yours — this is a "
                        "prompt, not a cap."
                    ),
                    *note,
                ],
            ),
            bucket="context",
            signal={
                "metric": "top3_share",
                "value": result.top_share,
                "gini": result.gini,
                "sources": result.n,
                "shares": result.shares[:10],
            },
            evidence=[
                {"title": "Sources — manage your coverage", "url": "/#sources", "source": None}
            ],
            article_ids=article_ids,
            n=result.n,
            key="diet",
        )
    ]


# --------------------------------------------------------------------------- #
#  Echo chamber — one story carried across N coordinated sources (§6/§1)
# --------------------------------------------------------------------------- #
# NOTE (PR-7): echo_chamber's own thresholds moved to src/briefing/catalog.py so
# the operator can tune them; _ECHO_DAYS stays because lonely_signal shares it.
_ECHO_DAYS = 14


def _articles_by_id(session, ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    int_ids = [int(i) for i in ids if str(i).isdigit()]
    rows = (
        session.query(Article, Source.name, Source.domain)
        .outerjoin(Source, Source.id == Article.source_id)
        .filter(Article.id.in_(int_ids))
        .all()
    )
    return {
        str(a.id): {
            "title": a.title,
            "url": a.url,
            "source": name,
            "outlet": outlet_key(a.source_id, domain),   # the site, so two feeds of one outlet count once
            "published_at": a.published_at.isoformat() if a.published_at else None,
        }
        for a, name, domain in rows
    }


def echo_chamber(session) -> list[Card]:
    """Surface coordinated near-duplicate floods — annotated by default (§6 'equal but
    aware'); the card invites the user to *apply* a collapse, never auto-applied."""
    # PR-7: the thresholds are the operator's now (Settings -> Cards -> Overtold).
    # settings_for() returns the shipped defaults when nothing is stored, so the
    # untouched behaviour is byte-identical to the old module constants.
    from src.briefing.catalog import settings_for
    from src.integrity.actors import corpus_actors
    from src.integrity.collapse import EARLIER_METHOD_NOTE, applied_with_earlier_method, is_applied

    cfg = settings_for("echo_chamber")
    earlier = applied_with_earlier_method()
    min_sources, max_cards = cfg["min_sources"], cfg["max_cards"]
    result = corpus_actors(session, days=cfg["days"])
    cards: list[Card] = []
    for actor in result.actors:
        if len(actor.sources) < min_sources:
            continue
        if len(cards) >= max_cards:
            break
        sig = actor.signature
        applied = bool(sig and is_applied(sig))
        # The FULL coordinated set (deduped, order-preserving) for exact analysis-window
        # seeding; the evidence is a 4-item sample of the same.
        all_ids = list(dict.fromkeys(ev.representative for ev in actor.events))
        rep_ids = all_ids[:4]
        ev_lookup = _articles_by_id(session, rep_ids)
        evidence = [ev_lookup[i] for i in rep_ids if i in ev_lookup]
        n = len(actor.sources)
        summary = [
            frame(
                "{n} sources published near-identical text on {stories} story(ies).",
                n=n, stories=actor.shared_stories,
            ),
            frame("You have collapsed this into one actor.")
            if applied
            else frame("Apply a collapse to count it as one voice, or expand to inspect."),
        ]
        if applied and sig in earlier:
            summary.append(frame(EARLIER_METHOD_NOTE))
        math_rows = [
            ("Sources that published near-identical text", str(n)),
            ("Stories they shared", str(actor.shared_stories)),
            ("Minimum sources for this Lead", f"≥ {min_sources} ✓"),
            (
                "Hours between the first and the median copy",
                str(actor.median_span_hours) if actor.median_span_hours is not None else "—",
            ),
        ]
        cards.append(
            Card(
                type="echo_chamber",
                trigger=_trigger(
                    "Several of your sources published almost exactly the same text on "
                    "the same story. That can be a shared newswire — or coordination. "
                    "Either way, those voices may count as one, not many.",
                    math_rows,
                ),
                **_fx(
                    title=[
                        frame("{n} sources moving in lockstep", n=n)
                        if not applied
                        else frame("Coordinated actor ({n} sources) — collapsed", n=n)
                    ],
                    summary=summary,
                    caveat=[frame(result.caveat)]
                    + ([frame(actor.order_note["template"], **actor.order_note["vars"])] if actor.order_note else []),
                ),
                bucket="overtold",
                signal={
                    "metric": "coordinated_sources",
                    "value": n,
                    "shared_stories": actor.shared_stories,
                    "signature": sig,
                    "sources": actor.sources,
                    "median_span_hours": actor.median_span_hours,
                    "collapse_applied": applied,
                },
                method=result.method,
                evidence=evidence,
                # The EXACT coordinated article set, so the card opens the analysis
                # window over precisely these articles (the actor's near-duplicates).
                article_ids=all_ids,
                n=n,
                key=sig or ",".join(actor.sources),
            )
        )
    return cards


# --------------------------------------------------------------------------- #
#  Lonely signal — a substantive single-source story that did not echo (§4)
# --------------------------------------------------------------------------- #
_MAX_LONELY = 3
# S4.1 (row 6, 2026-07-18 field export): "three cards, all GIGAZINE" -- single-source is
# the NORM at real scale (most articles have exactly one source by construction), so
# above this many articles a lonely-signal is only a Lead when it intersects something
# currently trending -- otherwise it stays available in exploration, never a card.
_LONELY_LARGE_CORPUS_ARTICLES = 50_000


def lonely_signal(session) -> list[Card]:
    """Recent single-source stories that did NOT echo — candidate undertold items.

    This states *only* that one source carried it and nobody near-duplicated it: it may
    be a genuine exclusive or simply minor. The human decides (strong caveat).

    S4.1: at most ONE card per source per refresh (a prolific single-source publisher
    must not claim every lonely-signal slot), and at large corpus scale a candidate is
    surfaced only when it intersects a currently-trending term (single-source coverage
    is the base rate at that scale, not a signal on its own)."""
    from src.integrity.collapse import story_prominence

    data = story_prominence(session, days=_ECHO_DAYS)
    singles = [s for s in data["stories"] if s["voices_raw"] == 1]
    # Most-recent first: representative id is the article id (higher = newer).
    singles.sort(key=lambda s: -int(s["representative"]))

    large_corpus = _corpus_articles(session) >= _LONELY_LARGE_CORPUS_ARTICLES
    trending_terms: set[str] = set()
    if large_corpus and singles:
        from src.analytics import queries as q

        trending_terms = {
            t["normalized"]
            for t in q.trending(session, limit=50, min_recent=2 if _is_young(session) else 3).get("terms", [])
        }

    cards: list[Card] = []
    seen_sources: set[str] = set()
    lane_sources = _lane_source_ids(session)
    for story in singles:
        if len(cards) >= _MAX_LONELY:
            break
        src_name = story["sources"][0] if story["sources"] else None
        if src_name is not None and src_name in seen_sources:
            continue  # at most one card per source per refresh (row 6)
        if lane_sources and (
            session.query(Article.source_id).filter(Article.id == int(story["representative"])).scalar()
            in lane_sources
        ):
            continue  # row 807 (f): an encyclopedia page or a law text is single-source by nature, not an undertold story
        if large_corpus:
            from src.database.models import Keyword

            aid = int(story["representative"])
            hit_terms = {
                n
                for (n,) in session.query(Keyword.normalized_term)
                .join(KeywordMentionRead, KeywordMentionRead.keyword_id == Keyword.id)
                .filter(KeywordMentionRead.article_id == aid)
                .distinct()
            }
            if not (hit_terms & trending_terms):
                continue  # single-source is the norm at this scale — not a Lead alone
        if src_name is not None:
            seen_sources.add(src_name)
        ev = _articles_by_id(session, [story["representative"]])
        evidence = list(ev.values())
        cards.append(
            Card(
                type="lonely_signal",
                article_ids=[int(story["representative"])],  # F1: carry the exact article so the click opens it
                trigger=_trigger(
                    "Only one of your sources carried this story, and nobody else "
                    "repeated it. That can mean an exclusive worth a look — or just a "
                    "minor item. The Lead makes no judgement; you decide.",
                    [
                        ("Sources that carried this story", "1"),
                        ("Sources that repeated it (near-identical text)", "0"),
                        ("Window scanned (days)", str(_ECHO_DAYS)),
                    ],
                ),
                title=f"Single-source: “{story['title'][:80]}”",
                # A keyable frame (M14); the story's own title is data, never translated.
                title_i18n="Single-source: “{title}”",
                title_vars={"title": story["title"][:80]},
                **_fx(
                    summary=[
                        frame(
                            "Only {source} carried this; no other source published near-identical "
                            "text. It could be an exclusive — or minor.",
                            source=story["sources"][0],
                        )
                        if story["sources"]
                        else frame(
                            "Only one source carried this; no other source published "
                            "near-identical text. It could be an exclusive — or minor."
                        )
                    ],
                ),
                bucket="undertold",
                signal={
                    "metric": "voices",
                    "value": 1,
                    "source": story["sources"][0] if story["sources"] else None,
                },
                method=(
                    "A near-duplicate story cluster of size 1 (one source, no echo) over the recent "
                    "window; at most one per source per refresh. Single-source is the norm at "
                    f"{_LONELY_LARGE_CORPUS_ARTICLES:,}+ articles, so above that scale a candidate "
                    "also needs to intersect a currently-trending term to claim a Lead slot."
                ),
                caveat=(
                    "‘Single-source, did not echo’ is the ONLY claim — not that it is important, true, or "
                    "suppressed. Many minor items are single-source, especially at scale. Read it and judge."
                ),
                evidence=evidence,
                n=1,
                key=f"lonely:{story['representative']}",
            )
        )
    return cards


# --------------------------------------------------------------------------- #
#  Capacity implausible — output rate far above the corpus norm (§6 B)
# --------------------------------------------------------------------------- #
_CAPACITY_DAYS = 14
_CAPACITY_MIN_PER_DAY = 20  # absolute floor before we even ask the question
_CAPACITY_FACTOR = 8.0  # and well above the corpus median


def capacity_implausible(session) -> list[Card]:
    """Sources whose article rate is implausibly high vs the corpus — a question, never
    a verdict of automation (a wire agency or big newsroom can be legitimately prolific).

    Internal-channel exemption (S1.3, row 7): this is a question about a PUBLISHER's
    output rate, so a source that is not a plain web publisher (the user's own
    newsletter import, a law tracker, a wiki edition) is excluded — both from the
    flagged candidates AND from the corpus-median baseline it's compared against.
    """
    from src.catalog.provenance import WEB, provenance_of

    cutoff = datetime.now(UTC) - timedelta(days=_CAPACITY_DAYS)
    raw_rows = (
        session.query(Source.id, Source.name, Source.domain, Source.source_type, func.count(Article.id))
        .join(Article, Article.source_id == Source.id)
        .filter(func.coalesce(Article.published_at, Article.created_at) >= cutoff, not_counted(Article.id))  # R831
        .group_by(Source.id)
        .all()
    )
    rows = [
        (sid, name, c)
        for sid, name, dom, st, c in raw_rows
        if provenance_of(dom, st) == WEB
    ]
    if len(rows) < 3:
        return []
    id_by_name = {(name or "(unknown)"): sid for sid, name, _ in rows}
    rates = {(name or "(unknown)"): c / _CAPACITY_DAYS for _, name, c in rows}
    ordered = sorted(rates.values())
    median = ordered[len(ordered) // 2]
    flagged = [
        {"source": name, "per_day": round(rate, 2)}
        for name, rate in sorted(rates.items(), key=lambda kv: -kv[1])
        if rate >= _CAPACITY_MIN_PER_DAY and (median == 0 or rate >= median * _CAPACITY_FACTOR)
    ]
    if not flagged:
        return []
    top = flagged[0]
    # The exact analyzed set for a click-through: the flagged (fastest) source's own
    # articles in the window -- the actual subject of the headline, never a synthetic
    # "capacity" text search that would re-run an unrelated literal-word query on click.
    top_source_id = id_by_name.get(top["source"])
    article_ids = (
        [
            r[0]
            for r in session.query(Article.id)
            .filter(
                Article.source_id == top_source_id,
                func.coalesce(Article.published_at, Article.created_at) >= cutoff,
            )
            .limit(2000)
            .all()
        ]
        if top_source_id is not None
        else []
    )
    math_rows = [
        (f"Fastest source: articles per day (last {_CAPACITY_DAYS} days)", str(top["per_day"])),
        ("Typical source in your corpus (median per day)", str(round(median, 2))),
        ("Absolute floor before this Lead can appear", f"≥ {_CAPACITY_MIN_PER_DAY} ✓"),
        (
            "Must also be many times the typical rate",
            f"{top['per_day']} ≥ {_CAPACITY_FACTOR:.0f} × {round(median, 2)} ✓",
        ),
    ]
    return [
        Card(
            type="capacity_implausible",
            trigger=_trigger(
                "One of your sources is publishing far faster than the others — so fast "
                "that it's worth asking how. Big newsrooms and wire agencies can be this "
                "fast legitimately; this Lead only raises the question.",
                math_rows,
            ),
            **_fx(
                title=[frame("{n} source(s) publishing unusually fast", n=len(flagged))],
                summary=[
                    frame(
                        "{source} averaged ~{per_day}/day over {days}d — ≥{factor}× the corpus "
                        "median ({median}/day).",
                        source=top["source"], per_day=top["per_day"], days=_CAPACITY_DAYS,
                        factor=f"{_CAPACITY_FACTOR:.0f}", median=round(median, 2),
                    )
                ],
            ),
            bucket="investigate",
            signal={
                "metric": "max_articles_per_day",
                "value": top["per_day"],
                "corpus_median_per_day": round(median, 2),
                "flagged": flagged[:20],
            },
            method=(
                f"Web-publisher sources only (a newsletter import / law tracker / wiki edition is "
                f"not a publisher and is excluded from both the candidates and the median) whose "
                f"articles/day over {_CAPACITY_DAYS}d is ≥ {_CAPACITY_MIN_PER_DAY} and "
                f"≥ {_CAPACITY_FACTOR:.0f}× the corpus median per-source rate."
            ),
            caveat=(
                "High output is often legitimate (wire agencies, large newsrooms, aggregators). This "
                "is a capacity *question* for a human, never a determination that a source is automated."
            ),
            evidence=[{"title": "Sources — review output", "url": "/#sources", "source": None}],
            article_ids=article_ids,
            n=len(flagged),
            key="capacity",
        )
    ]


# --------------------------------------------------------------------------- #
#  Emotion profile — emotion categories around a trending term (§4; new lexicon)
# --------------------------------------------------------------------------- #
def emotion_profile_card(session) -> list[Card]:
    """Emotion-category word-pattern around the top trending term (degrades loudly if
    no lexicon). A pattern to read, never a label that an outlet is 'fearmongering'."""
    from src.analytics import queries as q
    from src.awareness.emotion import emotion_profile

    trending = q.trending(
        session, limit=1, min_recent=2 if _is_young(session) else 3
    ).get("terms", [])
    if not trending:
        return []
    term = trending[0]
    ctx = q.context(session, term["term"], limit=20, laws=False)  # R1179: the trending pick left them out
    snippets = [m.get("snippet", "") for m in ctx.get("mentions", []) if m.get("snippet")]
    if not snippets:
        return []
    prof = emotion_profile(snippets)
    if not prof["total_hits"] or not prof["dominant"]:
        return []
    kw = resolve_keyword(session, term["term"])  # resolve once (F-009)
    rows = _articles_for_term(session, kw.id, days=21, limit=4) if kw else []
    dom_hits = prof["categories"][prof["dominant"]]
    dom_share = round(dom_hits / prof["total_hits"] * 100) if prof["total_hits"] else 0
    math_rows = [
        ("Context windows scanned around the term", str(prof["n_snippets"])),
        ("Emotion-associated words found in them", str(prof["total_hits"])),
        (f"Of which in the leading category ({prof['dominant']})", str(dom_hits)),
        (
            "Leading category's share = its hits ÷ all hits",
            f"{dom_hits} ÷ {prof['total_hits']} = {dom_share}%",
        ),
    ]
    return [
        Card(
            type="emotion_profile",
            # F1 follow-up (2026-07-01): hard-link the mention articles the emotion
            # profile was computed over, so the click opens that exact corpus.
            article_ids=sorted({m["article_id"] for m in ctx.get("mentions", []) if m.get("article_id")}),
            trigger=_trigger(
                "The words used around this topic lean toward one emotional category "
                "more than the others. That is a pattern in the wording to read, never "
                "a label that an outlet is fearmongering.",
                math_rows,
            ),
            # The category is a lexicon WORD ("fear"), keyed like a label, so it reads in
            # the UI language; the term stays data.
            **_fx(
                title=[
                    frame(
                        "“{keyword}”: coverage skews {emotion}",
                        tr=("emotion",), keyword=term["term"], emotion=prof["dominant"],
                    )
                ],
                summary=[
                    frame(
                        "Across {n} context windows around “{keyword}”, {emotion}-associated "
                        "words are the most frequent ({hits} of {total} hits).",
                        tr=("emotion",), n=prof["n_snippets"], keyword=term["term"],
                        emotion=prof["dominant"], hits=prof["categories"][prof["dominant"]],
                        total=prof["total_hits"],
                    )
                ],
            ),
            bucket="context",
            signal={
                "metric": "dominant_emotion",
                "value": prof["dominant"],
                # Category names travel as VALUES, never as dict KEYS (2026-08-13, from a
                # field bundle: this card had failed 20 times in one session and could NEVER
                # have been emitted). `assert_no_score_keys` bans a bare `trust` key — which
                # is correct, a trust SCORE is exactly what this schema forbids — and "trust"
                # is also one of the eight Plutchik/NRC emotion categories the lexicon ships.
                # `_counts` seeds every category at 0, so the banned key was present on every
                # single call regardless of the text. Same shape as the source-auditor fix:
                # a categorical NAME belongs in a value slot, where no key-walker can mistake
                # it for a composite score. Ordered by hits so the leading category reads first.
                "categories": [
                    {"category": name, "hits": hits}
                    for name, hits in sorted(
                        prof["categories"].items(), key=lambda kv: (-kv[1], kv[0])
                    )
                ],
                "lexicon": prof["lexicon_source"],
            },
            method=prof["method"],
            caveat=prof["caveat"],
            evidence=_evidence_from_articles(rows),
            n=prof["total_hits"],
            key=f"emotion:{term['normalized']}",
        )
    ]


# --------------------------------------------------------------------------- #
#  IP / legal news cards (§4) — thin: trends + deal verbs over the NEWS corpus
# --------------------------------------------------------------------------- #
_IP_TERMS = {
    "patent",
    "patents",
    "lawsuit",
    "lawsuits",
    "injunction",
    "infringement",
    "licensing",
    "antitrust",
    "copyright",
    "trademark",
    "litigation",
    "settlement",
}
_DEAL_RE = re.compile(
    r"\b(acquir\w+|merg\w+|takeover|buyout|divest\w+|sold to|sells? to|"
    r"acquisition|stake in|controlling stake)\b",
    re.IGNORECASE,
)
_MAX_DEAL = 4
_IP_DAYS = 30


def ip_litigation_pulse(session, *, as_of: date | None = None) -> list[Card]:
    """Surface rising IP/legal terms in the news (a pulse, not a verdict).

    ``as_of`` anchors both the rising pick and the evidence rows to a closed period.
    """
    from src.analytics import queries as q

    rising = q.trending(
        session, limit=50, min_recent=2 if _is_young(session) else 3, end=as_of
    ).get("terms", [])
    hits = [t for t in rising if t["normalized"] in _IP_TERMS]
    if not hits:
        return []
    from src.signals.intervals import rate_ratio_interval

    top = max(hits, key=lambda t: t["growth"])
    kw = resolve_keyword(session, top["term"])
    rows = _articles_for_term(session, kw.id, days=_IP_DAYS, limit=6, end=as_of) if kw else []
    names = ", ".join(sorted({t["term"] for t in hits}))
    ci = rate_ratio_interval(top["recent"], top["prior"], window_days=7, baseline_days=30)
    math_rows = [
        ("IP/legal terms rising in your corpus", str(len(hits))),
        ("Fastest of them: mentions in the last 7 days", str(top["recent"])),
        ("Its mentions in the 30 days before that", str(top["prior"])),
        _growth_math_row(top, prefix="Its "),
        (
            "How sure can we be? (95% interval)" if ci else "Too few mentions for a confidence interval",
            f"×{round(ci.low, 2)} – ×{round(ci.high, 2)}" if ci else "—",
        ),
    ]
    return [
        Card(
            type="ip_litigation_pulse",
            trigger=_trigger(
                "Words about patents, lawsuits and other legal disputes are showing up "
                "in your collection more than before. This tracks how much such language "
                "is being reported — never the merits of any actual case.",
                math_rows,
            ),
            **_fx(
                title=[frame("IP / legal terms are rising")],
                summary=[
                    frame(
                        "IP/legal vocabulary is trending in your corpus ({terms}); “{top}” is up "
                        "~{growth}× vs the prior period.",
                        terms=names, top=top["term"], growth=top["growth"],
                    )
                ],
            ),
            bucket="context",
            signal={
                "metric": "ip_terms_rising",
                "value": len(hits),
                "terms": [t["term"] for t in hits],
                "top": top["term"],
            },
            method="trending IP/legal terms (recent-vs-prior ratio) over the news corpus",
            caveat=(
                "Measures *coverage* of IP/legal language, not the merits of any case. The tool "
                "sees reporting about filings, not the filings themselves."
            ),
            evidence=_evidence_from_articles(rows),
            n=len(hits),
            key="ip-pulse",
        )
    ]


def ownership_change(session) -> list[Card]:
    """Candidate ownership-change stories — articles whose text reports a deal (§4 IP/legal).

    States only that deal language appears; it never asserts the deal happened or that IP
    was 'stripped' — the tool reads reporting, not filings. The human confirms.

    S3.2 (row 11, 2026-07-18 field export): the deal-verb regex is ENGLISH ONLY (e.g.
    ``merg\\w+`` for "merger"/"merging" false-cognate-matched Romanian "merge" = "goes",
    as in a Romanian election piece "Israelul merge la urne" = "Israel goes to the
    polls"). Gated on ``language == "en"`` until per-language verb lists exist as
    reviewed data — never guess at a translation.
    """
    cutoff = datetime.now(UTC) - timedelta(days=_IP_DAYS)
    rows = (
        session.query(Article, Source.name, Source.domain)
        .outerjoin(Source, Source.id == Article.source_id)
        .filter(
            func.coalesce(Article.published_at, Article.created_at) >= cutoff,
            Article.language == "en",
        )
        .order_by(Article.id.desc())
        .limit(400)
        .all()
    )
    matches = []
    for article, source_name, source_domain in rows:
        text = (article.title or "") + " " + (article.get_content() or "")[:1200]
        if _DEAL_RE.search(text):
            matches.append((article, source_name, source_domain))
        if len(matches) >= _MAX_DEAL:
            break
    if not matches:
        return []
    evidence = [
        {
            "title": a.title,
            "url": a.url,
            "source": name,
            "outlet": outlet_key(a.source_id, domain),
            "published_at": a.published_at.isoformat() if a.published_at else None,
        }
        for a, name, domain in matches
    ]
    lead = matches[0][0].title or "(untitled)"
    math_rows = [
        ("Recent articles scanned for deal language", str(len(rows))),
        ("Of which match an acquisition/merger/divestiture verb", str(len(matches))),
        ("Recency window scanned (days)", str(_IP_DAYS)),
        ("Most this Lead surfaces at once", str(_MAX_DEAL)),
    ]
    return [
        Card(
            type="ownership_change",
            article_ids=[m[0].id for m in matches],  # F1: carry the deal-report articles so the click opens them
            trigger=_trigger(
                "Some recent articles use the language of corporate deals — acquired, "
                "merged, divested. This flags the wording for you to verify against the "
                "primary filing; it never asserts a deal actually happened.",
                math_rows,
            ),
            **_fx(
                title=[frame("{n} possible ownership-change report(s)", n=len(matches))],
                summary=[
                    frame(
                        "Recent articles use deal language (acquired / merger / divested), e.g. "
                        "“{lead}”. Candidate corporate-control stories to verify.",
                        lead=lead[:80],
                    )
                ],
            ),
            bucket="investigate",
            signal={"metric": "deal_reports", "value": len(matches)},
            method=(
                "recent ENGLISH-LANGUAGE articles (the deal-verb list is English only) "
                "whose text matches acquisition/merger/divestiture verbs"
            ),
            caveat=(
                "Matches *reporting language*, not confirmed deals — and never asserts IP was "
                "transferred or stripped. Foreground the primary filing; the human confirms."
            ),
            evidence=evidence,
            n=len(matches),
            key="ownership-change",
        )
    ]


# --------------------------------------------------------------------------- #
#  World-law (§5) — change watch + cross-jurisdiction model-legislation near-dup
# --------------------------------------------------------------------------- #
_MAX_LAW = 4
#: Row 807 (e): how far back a flagged law revision is still "recent". The card had no window, so the same four flagged
#: revisions headed Home for weeks on every store that tracked the document (observed: one revision on ten stores).
_LAW_DAYS = 30


def law_change(session) -> list[Card]:
    """Recently flagged changes to tracked legal documents (a watch signal, never a verdict)."""
    from src.catalog.countries import country_display_code
    from src.database.models import LawDocument
    from src.law.changes import RETURN, change_events, newest_return_only
    from src.law.track import (
        MOVED_REASON,
        REORDER_ONLY_DIFF,
        REORDERED_REASON,
        law_flag_reasons,
        law_reorder_kind,
    )

    # The columns the card shows, never the rows whole (row 1483): a law holds two full texts and a revision a third.
    events = change_events()
    rows = (
        session.query(
            events.c.delta_bytes, events.c.flag_reasons, events.c.content_hash, events.c.reorder_only, events.c.kind, events.c.text_of,
            LawDocument.id, LawDocument.title, LawDocument.jurisdiction, LawDocument.category,
            LawDocument.official_url, LawDocument.url,
        )
        .join(LawDocument, LawDocument.id == events.c.document_id)
        .filter(events.c.flagged)  # R1136: a reorder-only revision is flagged too
        .filter(events.c.observed_at >= datetime.now(UTC) - timedelta(days=_LAW_DAYS))
        .filter(newest_return_only(events, flagged_only=True))  # row 1531: a page going between two texts is one card, not ten
        .order_by(events.c.observed_at.desc(), events.c.kind.asc(), events.c.event_id.desc())
        .limit(_MAX_LAW)
        .all()
    )
    cards: list[Card] = []
    for doc in rows:
        diff = REORDER_ONLY_DIFF if doc.reorder_only else None
        reason_codes = law_flag_reasons(doc.flag_reasons, diff)
        kind = law_reorder_kind(doc.flag_reasons, diff)
        reasons = ", ".join(reason_codes)
        reason_count = len(reason_codes)
        # The jurisdiction as every surface shows it (Q301 step 1): `FRA`, `GBR` for the
        # law `uk`, `EUU` -- the card printed the stored `fr`, on Home and, through the
        # signal, in the bulletin (L6). The title is a keyed frame so it translates, the
        # document title staying data.
        jur = country_display_code(doc.jurisdiction) or "—"
        doc_title = doc.title[:70]
        back = doc.kind == RETURN
        went_back_to = f"{doc.text_of:%Y-%m-%d}" if back and doc.text_of else "—"
        math_rows = [
            ("Size change (bytes)" if back else "Size change of this revision (bytes)", f"{doc.delta_bytes:+}"),
            ("Flag reasons raised on it", str(reason_count)),
        ]
        if not back:
            math_rows.append(("Compared against", "the stored baseline text"))
        cards.append(
            Card(
                type="law_change",
                trigger=_trigger(
                    "A legal document you track reads again as a text it had before, and the change was "
                    "large, or only moved lines. The flag only means a human should read it — it is never "
                    "a judgement about the law.",
                    math_rows,
                )
                if back
                else _trigger(
                    "A legal document you track changed compared with the version stored "
                    "before: its lines were only reordered, so no line was added or removed, "
                    "and the order was not compared. The flag only means a human should read "
                    "it — it is never a judgement about the law.",
                    math_rows,
                )
                if kind == REORDERED_REASON
                else _trigger(
                    "A legal document you track changed compared with the version stored "
                    "before: its lines were only moved, so no line was added or removed; the "
                    "stored diff shows each moved line as removed and added. The flag only "
                    "means a human should read it — it is never a judgement about the law.",
                    math_rows,
                )
                if kind == MOVED_REASON
                else _trigger(
                    "A legal document you track changed compared with the version stored "
                    "before, and the size of the change tripped a flag. The flag only means "
                    "a human should read the diff — it is never a judgement about the law.",
                    math_rows,
                ),
                title=f"Law changed ({jur}): {doc_title}",
                title_i18n="Law changed ({jurisdiction}): {title}",
                title_vars={"jurisdiction": jur, "title": doc_title},
                **_fx(
                    summary=[
                        frame(
                            "A tracked legal document went back to a text it had before, first read on "
                            "{date}. Size change in bytes: {delta}.",
                            date=went_back_to, delta=f"{doc.delta_bytes:+}",
                        )
                        if back
                        # R1136: a text that was only reordered has a 0 byte delta; the card
                        # says what happened instead of "changed by +0 bytes".
                        else frame(
                            "A tracked legal document was only reordered: no line was added or "
                            "removed, and the order was not compared."
                        )
                        if kind == REORDERED_REASON
                        else frame(
                            "A tracked legal document's lines were only moved: no line was added "
                            "or removed."
                        )
                        if kind == MOVED_REASON
                        else frame(
                            "A tracked legal document changed by {delta} bytes vs its baseline "
                            "— {reasons}.",
                            delta=f"{doc.delta_bytes:+}", reasons=reasons,
                        )
                        if reasons
                        else frame(
                            "A tracked legal document changed by {delta} bytes vs its baseline.",
                            delta=f"{doc.delta_bytes:+}",
                        )
                    ],
                ),
                bucket="watch",
                signal={
                    "metric": "delta_bytes",
                    "value": doc.delta_bytes,
                    "jurisdiction": jur,
                    "category": doc.category,
                    "flag_reasons": reason_codes,
                },
                method="Baseline → normalised-text diff on re-fetch; large-change flag (reused wiki thresholds).",
                caveat=(
                    "A research mirror, NOT the authoritative source and not legal advice. A flag marks "
                    "a change worth a human look — not a judgement of the law. Open the official source."
                ),
                evidence=[
                    {
                        "title": f"{doc.title} (official)",
                        "url": doc.official_url or doc.url,
                        "source": jur,
                    }
                ],
                n=1,
                # A page going between two texts gives two keys at most, so a card a person dismissed stays dismissed.
                key=f"law:{doc.id}:{doc.content_hash[:12]}" + (":back" if back else ""),
            )
        )
    return cards


def _host_of(url: str) -> str | None:
    """The host of a stored address; None where it cannot be read as one (a law's address is what somebody typed)."""
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


#: Row 1478: the days a stored change stays on the plain card.
_LAW_NEW_DAYS = 7


def law_new_text(session) -> list[Card]:
    """Row 1478: how many laws have a new text, whatever its size, in one card with links to them.

    :func:`law_change` shows only changes of 1,000 bytes and more, so a term cut from ten years to three never reached Home.
    This one counts and links, and judges nothing: a small change is not called important, and it is not left out either."""
    from src.catalog.countries import country_display_code
    from src.database.models import LawDocument
    from src.law.changes import RETURN, change_events
    from src.law.collect import collected_ids

    now = datetime.now(UTC)
    events = change_events()
    rows = (
        session.query(events.c.kind, events.c.event_id, events.c.revision_id, events.c.observed_at, LawDocument.id.label("doc_id"), LawDocument.title,
                      LawDocument.jurisdiction, LawDocument.watched, LawDocument.official_url, LawDocument.url)
        .join(LawDocument, LawDocument.id == events.c.document_id)
        .filter(events.c.observed_at >= now - timedelta(days=_LAW_NEW_DAYS), events.c.observed_at <= now)
        .order_by(events.c.observed_at.desc(), events.c.kind.asc(), events.c.event_id.desc())
        .all()
    )
    collected: set[int] = set()
    if any(not r.watched for r in rows):
        try:
            collected = collected_ids(session)
        except Exception as exc:  # noqa: BLE001 - law.db cannot be opened: the laws the reader follows are still news
            log_failure(_LOG, "law_new_text: the publishers' lists could not be read", exc, level=logging.WARNING)
    rows = [r for r in rows if r.watched or r.doc_id in collected]  # a law neither followed nor collected any more is not news
    if not rows:
        return []
    newest: dict[int, Any] = {}
    for r in rows:
        newest.setdefault(r.doc_id, r)  # newest first, so the first row of a law is its latest change
    followed = [r for r in newest.values() if r.watched]
    others = [r for r in newest.values() if not r.watched]
    summary = []
    if followed:
        summary.append(frame("Laws you follow with a new text in the last {days} days: {n}.", days=_LAW_NEW_DAYS, n=len(followed)))
    if others:
        summary.append(frame("Collected laws with a new text in the last {days} days: {n}.", days=_LAW_NEW_DAYS, n=len(others)))
    returned = [r for r in newest.values() if r.kind == RETURN]  # row 1531: the text is not new here, and the card says so
    if returned:
        summary.append(frame("Of these, now back to a text they had before: {n}.", n=len(returned)))
    return [
        Card(
            type="law_new_text",
            trigger=_trigger(
                "The app read a law again and its text was not the same as before. Every change counts here, however "
                "small, because one word can matter in a law. It does not say that the change is important.",
                [
                    ("Laws you follow with a new text", str(len(followed))),
                    ("Collected laws with a new text", str(len(others))),
                    ("New versions stored", str(sum(1 for r in rows if r.kind != RETURN))),
                    ("Times a law went back to an earlier text", str(sum(1 for r in rows if r.kind == RETURN))),
                    ("Days looked at", str(_LAW_NEW_DAYS)),
                ],
            ),
            **_fx(title=[frame("Laws with a new text: {n}", n=len(newest))], summary=summary),
            bucket="watch",
            signal={"metric": "laws_with_a_new_text", "value": len(newest), "followed": len(followed), "collected": len(others)},
            method=(
                "New versions stored in the window, counted once for each law. A law's first copy is not a change. "
                "A law that went back to a text it had before counts as a change on that day."
            ),
            caveat=(
                "A change is seen only when the app reads the law again. A date or a menu that changed on the page around the law can count too, so read what changed. This is a copy for research, not the official text and not legal advice."
            ),
            evidence=[
                {
                    "title": r.title,
                    "url": f"/api/law/documents/{r.doc_id}/view",
                    "source": country_display_code(r.jurisdiction) or "—",
                    # The publisher is the outlet: two laws of one site are one source in the feed's order, not two countries.
                    "outlet": outlet_key(None, _host_of(r.official_url or r.url)),
                }
                for r in (followed + others)[:3]  # what a card shows
            ],
            n=len(newest),
            # A dismissed card comes back when a law the reader FOLLOWS changes again. A collection is read all day long, so a
            # card that is only about collected laws comes back once a day at most.
            # A page going back and forth between two texts comes back twice at most.
            key=(
                f"law-new:back:{followed[0].doc_id}:{followed[0].revision_id}" if followed[0].kind == RETURN
                else f"law-new:{followed[0].event_id}"
            )
            if followed
            else f"law-new:collected:{others[0].observed_at:%Y-%m-%d}",
        )
    ]


#: The texts :func:`model_legislation` compares at once, in characters (row 1483): it holds them all, so a library that follows
#: thousands of laws would otherwise need more memory than a small computer has, and minutes of work (about 50 s for this many the
#: first time, from 0.8 s measured for 300,000 characters). What is left out is counted in the method.
_MODEL_LAW_CHARS = 20_000_000


def model_legislation(session) -> list[Card]:
    """Near-identical legal text across jurisdictions — measurable model-legislation/diffusion."""
    from src.database.models import LawDocument
    from src.signals.near_dup import near_duplicate_clusters

    # The laws tracked one by one: a country's collected laws are thousands of full texts, too many to hold and compare here.
    # Only the first text is read (each law stores two), a few laws at a time, up to the bound above.
    stored = session.query(LawDocument.id).filter(LawDocument.baseline_text.isnot(None))
    ids = [i for (i,) in stored.filter(LawDocument.watched.is_(True)).order_by(LawDocument.id)]
    if len(ids) < 2:
        return []
    texts: dict[str, str] = {}
    chars = 0
    for doc_id in ids:
        text = session.query(LawDocument.baseline_text).filter(LawDocument.id == doc_id).scalar() or ""
        chars += len(text)
        if chars > _MODEL_LAW_CHARS and len(texts) >= 2:
            break
        if text:
            texts[str(doc_id)] = text
    scope = []
    if other := stored.count() - len(ids):
        scope.append(frame("Compares the laws tracked one by one; {n} other stored laws are not compared.", n=other))
    if chars > _MODEL_LAW_CHARS and (cut := len(ids) - len(texts)):
        scope.append(frame("{n} laws tracked one by one are left out: together the texts are too long to compare at once.", n=cut))
    by_id = {
        str(d.id): d
        for d in session.query(LawDocument.id, LawDocument.title, LawDocument.jurisdiction, LawDocument.official_url, LawDocument.url)
        .filter(LawDocument.watched.is_(True), LawDocument.baseline_text.isnot(None))
    }
    result = near_duplicate_clusters(texts, threshold=0.5)
    cards: list[Card] = []
    for cluster in result.clusters:
        jurs = sorted({by_id[m].jurisdiction for m in cluster.members})
        if len(jurs) < 2:
            continue  # same-jurisdiction near-dup is not cross-border model legislation
        if len(cards) >= _MAX_LAW:
            break
        titles = [by_id[m] for m in cluster.members]
        math_rows = [
            ("Distinct jurisdictions sharing the text", str(len(jurs))),
            ("Documents in this near-identical cluster", str(len(cluster.members))),
            ("Average text similarity (Jaccard, 0…1)", f"{cluster.avg_similarity:.2f}"),
            ("Minimum similarity to cluster", f"≥ {result.threshold:.2f}"),
        ]
        cards.append(
            Card(
                type="model_legislation",
                trigger=_trigger(
                    "Legal texts in different places are nearly word-for-word the same. "
                    "That is a measurable diffusion pattern worth a look — shared templates "
                    "and treaties also share text, so it is never proof of coordinated lobbying.",
                    math_rows,
                ),
                **_fx(
                    title=[frame("Near-identical law across {n} jurisdictions", n=len(jurs))],
                    summary=[
                        frame(
                            "Legal text is near-duplicate across {jurisdictions} (e.g. “{title}”) "
                            "— possible model legislation / diffusion.",
                            jurisdictions=", ".join(jurs), title=titles[0].title[:60],
                        )
                    ],
                    method=[*numeric_frames(result.method), *scope],
                ),
                bucket="investigate",
                signal={
                    "metric": "jurisdictions",
                    "value": len(jurs),
                    "jurisdictions": jurs,
                    "avg_similarity": cluster.avg_similarity,
                },
                caveat=(
                    "Shared *text* across jurisdictions — a measurable diffusion pattern, not proof of "
                    "coordinated lobbying. Common templates and treaties also share text. Read the sources."
                ),
                evidence=[
                    {
                        "title": f"{by_id[m].title} ({by_id[m].jurisdiction})",
                        "url": by_id[m].official_url or by_id[m].url,
                        "source": by_id[m].jurisdiction,
                    }
                    for m in cluster.members[:5]
                ],
                n=len(cluster.members),
                key=f"model:{','.join(sorted(cluster.members))}",
            )
        )
    return cards


# --------------------------------------------------------------------------- #
#  Story lineage — trace an echoed story toward its primal source (§2, Theme 4)
# --------------------------------------------------------------------------- #
_LINEAGE_DAYS = 14
_LINEAGE_MIN_SOURCES = 3


def story_lineage(session) -> list[Card]:
    """For the most-echoed recent story, show primary → first report → echoes."""
    from src.signals.lineage import trace_lineage
    from src.signals.near_dup import near_duplicate_clusters

    cutoff = datetime.now(UTC) - timedelta(days=_LINEAGE_DAYS)
    rows = (
        session.query(Article.id, Source.name, Article.title, Article.content, Article.published_at,
                      Article.source_id, Source.domain, Article.url, Article.canonical_url)
        .outerjoin(Source, Source.id == Article.source_id)
        .filter(func.coalesce(Article.published_at, Article.created_at) >= cutoff, not_counted(Article.id))
        .order_by(Article.id.desc())
        .limit(2000)
        .all()
    )
    by_id = {}
    texts = {}
    for aid, name, title, content, pub, source_id, domain, url, canonical in rows:
        text = content or title or ""
        if len(text) < 200:
            continue
        sid = str(aid)
        texts[sid] = text
        by_id[sid] = {"id": sid, "source": name, "outlet": outlet_key(source_id, domain), "text": text,
                      "published_at": pub, "addresses": (url, canonical)}
    if len(texts) < _LINEAGE_MIN_SOURCES:
        return []
    nd = near_duplicate_clusters(texts, threshold=0.6)
    for cluster in nd.clusters:
        docs = [by_id[m] for m in cluster.members]
        # OUTLETS, not feed labels: three feeds of one site are one voice, and the card says "N sources".
        sources = {d["outlet"] for d in docs if d["source"]}
        if len(sources) < _LINEAGE_MIN_SOURCES:
            continue
        lin = trace_lineage(docs)
        # Copies that share the earliest day and cannot be ordered within it (one gives no time): the sentence then names them
        # all and no first. Two of them from ONE outlet still say which outlet was first.
        tied: list[str] = []
        first = lin.primary
        if first is None and lin.firsts:
            first = lin.firsts[0]
            if len({by_id[i.doc_id]["outlet"] for i in lin.firsts}) > 1:
                tied = sorted({i.source for i in lin.firsts if i.source}) or ["?"]
        if first is None:
            continue
        note = order_note([(d["published_at"], d["addresses"]) for d in docs])
        ev = _articles_by_id(session, [i.doc_id for i in lin.chain[:5]])
        evidence = [ev[i.doc_id] for i in lin.chain[:5] if i.doc_id in ev]
        # The four shapes of the lineage sentence as whole keyed frames: dated or not
        # (see the honesty note below), attributed to a wire or not. A missing source
        # name is the keyed phrase "an unknown source", not data.
        lineage_vars = {
            "n": len(sources),
            "source": first.source or "an unknown source",
        }
        lineage_tr = () if first.source else ("source",)
        if lin.wire_origin:
            lineage_vars["wire"] = lin.wire_origin
        if tied:
            lineage_vars = {k: v for k, v in lineage_vars.items() if k != "source"}
            lineage_vars["names"] = ", ".join(tied[:5]) + (", …" if len(tied) > 5 else "")
            lineage_tr = ()
            lineage_template = (
                "A story echoed across {n} sources, attributed to the wire **{wire}**. Its earliest copies share a day and "
                "their order is not known: {names}."
                if lin.wire_origin
                else "A story echoed across {n} sources. Its earliest copies share a day and their order is not known: {names}."
            )
        elif first.published_at is not None:
            lineage_template = (
                "A story echoed across {n} sources traces earliest to {source}, attributed to "
                "the wire **{wire}**."
                if lin.wire_origin
                else "A story echoed across {n} sources traces earliest to {source}."
            )
        else:
            # No document in the traced chain carries a known publish date, so
            # `lin.primary` is an arbitrary pick, not a genuinely earliest one — say that
            # plainly rather than implying a chronology that was never established
            # (src/signals/lineage.py's own honesty bar).
            lineage_template = (
                "A story echoed across {n} sources — {source} among them — but no publish "
                "dates are available to say which ran first, attributed to the wire **{wire}**."
                if lin.wire_origin
                else "A story echoed across {n} sources — {source} among them — but no "
                "publish dates are available to say which ran first."
            )
        math_rows = [
            ("Outlets carrying near-identical text", str(len(sources))),
            ("Documents in the traced chain", str(len(cluster.members))),
            ("Average text similarity (Jaccard, 0…1)", f"{cluster.avg_similarity:.2f}"),
            ("Minimum similarity to cluster", f"≥ {nd.threshold:.2f}"),
            ("Attributed to a named wire agency", "✓" if lin.wire_origin else "—"),
        ]
        if tied:
            math_rows.append(("Copies that may be the earliest", str(len(lin.firsts))))
        return [
            Card(
                type="story_lineage",
                article_ids=[int(m) for m in cluster.members],  # F1: carry the echoed cluster so the click opens it
                trigger=_trigger(
                    "Many of your outlets ran near-identical text on one story. Several copies share the earliest day and "
                    "their order within it is not known, so no single earliest copy is named."
                    if tied else
                    "Many of your outlets ran near-identical text on one story. Ordering the "
                    "copies by publication time points back toward the earliest one — a "
                    "candidate origin to foreground, not a proven first source.",
                    math_rows,
                ),
                **_fx(
                    title=[frame("One story, {n} outlets — tracing the source", n=len(sources))],
                    summary=[
                        frame(lineage_template, tr=lineage_tr, **lineage_vars),
                        frame("Foreground the original; weigh the echoes."),
                    ],
                    caveat=[frame(lin.caveat)] + ([frame(note["template"], **note["vars"])] if note else []),
                ),
                bucket="context",
                signal={
                    "metric": "echoing_sources",
                    "value": len(sources),
                    "primary_source": None if tied else first.source,
                    "wire_origin": lin.wire_origin,
                    "chain": [i.to_dict() for i in lin.chain[:20]],
                },
                method=lin.method,
                evidence=evidence,
                n=len(sources),
                key=f"lineage:{first.doc_id}",
            )
        ]
    return []


# --------------------------------------------------------------------------- #
#  Coverage advisor — gentle, overridable diet guidance (§1/§3, Theme 4)
# --------------------------------------------------------------------------- #
_COVERAGE_DAYS = 30
_COVERAGE_DOMINANCE = 0.6  # one country/language ≥ 60% of recent collection


def coverage_advisor(session) -> list[Card]:
    """Surface geographic/linguistic skew in *your* recent collection — suggestive, never enforced."""
    from src.signals import concentration

    cutoff = datetime.now(UTC) - timedelta(days=_COVERAGE_DAYS)

    # ONE grouped scan of the window serves both shares and the audit-trail total (it was three scans of the same rows:
    # one per column, then a recount; 35 s on the 2026-11-07 bundle's corpus, F8). The per-column counts are the sums of
    # the cells whose column is set, which is exactly what each separate ``col IS NOT NULL`` query counted.
    cells = (
        session.query(Source.country, Source.language, func.count(Article.id))
        .join(Article, Article.source_id == Source.id)
        .filter(Article.created_at >= cutoff, not_counted(Article.id))  # R831
        .group_by(Source.country, Source.language)
        .all()
    )

    def _counts(idx: int) -> dict[str, int]:
        out: dict[str, int] = {}
        for row in cells:
            key, c = row[idx], row[2]
            if key is not None and c:
                out[str(key)] = out.get(str(key), 0) + int(c)
        return out

    def _share(counts: dict[str, int]):
        if sum(counts.values()) < 5:
            return None  # too little collected to say anything honest
        res = concentration(counts, top_n=1)
        if res.top_share is None or not res.shares:
            return None
        # A single bucket (100% one country/language) is the strongest skew — surface it.
        return res.shares[0]["label"], res.top_share, res.n

    country_counts = _counts(0)
    lang_counts = _counts(1)
    country = _share(country_counts)
    lang = _share(lang_counts)
    flagged = []
    if country and country[1] >= _COVERAGE_DOMINANCE:
        flagged.append(("country", *country))
    if lang and lang[1] >= _COVERAGE_DOMINANCE:
        flagged.append(("language", *lang))
    if not flagged:
        return []
    kind, label, share, n = flagged[0]
    pct = round(share * 100)
    note = _small_corpus_note_frames(session) if _is_young(session) else []
    from src.signals.intervals import wilson_interval

    # Recompute the bucket totals for the audit trail (real counts, by design).
    total_arts = sum((country_counts if kind == "country" else lang_counts).values())
    top_count = round(share * total_arts)
    ci = wilson_interval(top_count, total_arts) if total_arts else None
    math_rows = [
        (f"Articles collected in the last {_COVERAGE_DAYS} days", str(total_arts)),
        ("Of which, from the single biggest origin", str(top_count)),
        ("Its share = its articles ÷ all articles", f"{top_count} ÷ {total_arts} = {pct}%"),
        (
            "How sure can we be? (95% interval)",
            f"{round(ci.low * 100)}% – {round(ci.high * 100)}%" if ci else "—",
        ),
        ("Threshold for this Lead: one origin at or above 60%", f"{pct}% ≥ 60% ✓"),
    ]
    return [
        Card(
            type="coverage_advisor",
            trigger=_trigger(
                "More than half of your recent collection comes from one single country "
                "or language. That can quietly narrow what you see — this Lead points it "
                "out so you can balance your sources if you want to.",
                math_rows,
            ),
            # One whole sentence per kind: "country" and "language" are words the reader
            # reads, and a translator cannot inflect a noun spliced into a frame.
            **_fx(
                title=[
                    frame("Your recent collection leans on one country")
                    if kind == "country"
                    else frame("Your recent collection leans on one language")
                ],
                summary=[
                    frame(
                        "~{pct}% of what you collected in {days} days is from country "
                        "“{label}” (of {n}). Consider adding under-represented countries — a "
                        "fuller picture is harder to skew. This is a suggestion you can ignore.",
                        pct=pct, days=_COVERAGE_DAYS, label=label, n=n,
                    )
                    if kind == "country"
                    else frame(
                        "~{pct}% of what you collected in {days} days is from language "
                        "“{label}” (of {n}). Consider adding under-represented languages — a "
                        "fuller picture is harder to skew. This is a suggestion you can ignore.",
                        pct=pct, days=_COVERAGE_DAYS, label=label, n=n,
                    )
                ],
                caveat=[
                    frame(
                        "Selection is yours: this surfaces a coverage fact, it never filters or "
                        "caps anything. A skewed corpus skews every downstream signal — see your "
                        "World coverage view to balance it."
                    ),
                    *note,
                ],
            ),
            bucket="context",
            signal={
                "metric": f"top_{kind}_share",
                "value": share,
                "label": label,
                "n": n,
                "all": flagged,
            },
            method=f"concentration (top share) of recent articles by source {kind}",
            evidence=[{"title": "Sources — World coverage", "url": "/#sources", "source": None}],
            n=n,
            key=f"coverage:{kind}",
        )
    ]


# --------------------------------------------------------------------------- #
#  Weather corroboration — "if this, then SUGGEST user to fetch" (2026-06-12)
# --------------------------------------------------------------------------- #
def weather_corroboration(session) -> list[Card]:
    """Clusters of climate-event terms × deduced places => an OFFER to check
    independent weather data. The producer itself NEVER touches the network:
    the bounded Open-Meteo fetch happens only from the card's button, behind
    the one consent popup (informed consent, maintainer-ruled 2026-06-12)."""
    try:
        from src.analytics.corroboration import find_weather_opportunities

        found = find_weather_opportunities(session)
    except Exception as exc:  # noqa: BLE001 - a scan problem must never blank the feed
        log_failure(_LOG, "weather corroboration scan failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    for op in found.get("opportunities", []):
        ev_rows = (
            session.query(Article.id, Article.title, Article.url, Article.published_at)
            .filter(Article.id.in_(op["article_ids"][:4]))
            .all()
        )
        evidence = [
            {
                "article_id": aid,
                "title": title or url,
                "url": url,
                "published_at": pub.isoformat() if pub else None,
            }
            for aid, title, url, pub in ev_rows
        ]
        place_label = op["place"] + (f" ({op['place_country'].upper()})" if op["place_country"] else "")
        cards.append(
            Card(
                type="weather_corroboration",
                article_ids=[int(x) for x in op["article_ids"]],  # F1: carry the cluster so the click opens it
                **_fx(
                    title=[
                        frame(
                            "{rule} near {place}: independent weather check available",
                            rule=op["rule_label"], place=op["place"],
                        )
                    ],
                    summary=[
                        frame(
                            "{n} articles mention {terms} together with {place} between {start} "
                            "and {end}. Open-Meteo reanalysis for that place and window can "
                            "corroborate or challenge the narrative — it is fetched only if you ask.",
                            n=op["n_articles"], terms=", ".join(op["terms_matched"]),
                            place=place_label, start=op["window_start"], end=op["window_end"],
                        )
                    ],
                    caveat=[
                        frame(
                            "Word–place co-occurrence is not a confirmed event: articles may "
                            "discuss past, forecast or figurative weather. The window is built "
                            "from article publication dates, not the event's own dates. "
                            "Reanalysis is a model estimate, not a station record; corroboration "
                            "is never proof."
                        ),
                        frame("Place precision: {precision}.", precision=op["geocode"]),
                    ],
                ),
                bucket="investigate",
                method=(
                    "exact lexical match of the curated multilingual climate-event vocabulary "
                    "(configs/corroboration_rules.yml) against indexed keywords, joined to "
                    "deduced place mentions (lexical-v1) and article dates; computed locally — "
                    "this Lead made no network call"
                ),
                signal={
                    "metric": "articles_in_cluster",
                    "value": op["n_articles"],
                    "rule": op["rule"],
                    "rule_label": op["rule_label"],
                    "place": op["place"],
                    "place_country": op["place_country"],
                    "lat": op["lat"],
                    "lon": op["lon"],
                    "geocode": op["geocode"],
                    "window_start": op["window_start"],
                    "window_end": op["window_end"],
                    "variables": ",".join(op["variables"]),
                    "languages": ",".join(op["languages"]),
                    "clusters_total": found.get("clusters_total", 0),
                    "excluded_non_articles": op.get("excluded_non_articles", 0),
                },
                evidence=evidence,
                n=op["n_articles"],
                key=f"{op['rule']}|{op['place_country'] or ''}|{op['place']}|{op['window_start']}",
                trigger=_trigger(
                    "Several collected articles mention the same weather-event word and the "
                    "same place inside one time window.",
                    [
                        ("Articles in the cluster", str(op["n_articles"])),
                        ("Matched terms", ", ".join(op["terms_matched"])),
                        ("Place (as deduced)", place_label),
                        ("Window (article dates ± 3 days)",
                         f"{op['window_start']} → {op['window_end']}"),
                    ],
                ),
            )
        )
    return cards


# --------------------------------------------------------------------------- #
#  Space-time convergence — the 0.0.9 flagship, slice 1 (read-only).
#  Articles converging on the SAME PLACE within the SAME TIME WINDOW, gated by
#  DISTINCT-SOURCE independence (anti-false-triangulation). Co-occurrence is
#  NEVER causation; a single chatty source cannot manufacture a convergence.
# --------------------------------------------------------------------------- #
_MAX_CONVERGENCE = 4


def space_time_convergence(session) -> list[Card]:
    """Surface clusters of articles converging on one place within one window.

    A NEW producer over the persisted When×Where×Who substrate (places + event
    dates). The honest measure is DISTINCT-SOURCE spread (not raw article count):
    articles sharing one origin are one source wearing many hats. The surfacing
    gate (≥3 articles AND ≥2 distinct sources) makes a single source unable to
    fabricate a convergence; the shared-outbound-link flag exposes when even
    distinct sources lean on one common citation. No causation, ever.
    """
    try:
        from src.analytics.convergence import (
            CONVERGENCE_CAVEAT,
            find_convergences,
        )

        found = find_convergences(session)
    except Exception as exc:  # noqa: BLE001 - a scan problem must never blank the feed
        log_failure(_LOG, "space-time convergence scan failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    for c in found.get("clusters", [])[:_MAX_CONVERGENCE]:
        ev_rows = (
            session.query(Article.id, Article.title, Article.url, Article.published_at)
            .filter(Article.id.in_(c["article_ids"][:4]))
            .all()
        )
        # Map article -> source name for honest per-evidence attribution.
        src_lookup = {
            aid: (name, outlet_key(sid, domain))
            for aid, name, sid, domain in session.query(Article.id, Source.name, Article.source_id, Source.domain)
            .outerjoin(Source, Source.id == Article.source_id)
            .filter(Article.id.in_(c["article_ids"][:4]))
            .all()
        }
        evidence = [
            {
                "article_id": aid,
                "title": title or url,
                "url": url,
                "source": src_lookup.get(aid, (None, None))[0],
                "outlet": src_lookup.get(aid, (None, None))[1],
                "published_at": pub.isoformat() if pub else None,
            }
            for aid, title, url, pub in ev_rows
        ]
        place_label = c["place"] + (
            f" ({c['place_country'].upper()})" if c["place_country"] else ""
        )
        shared = c["shared_origin_links"]
        math_rows = [
            ("Articles converging on this place + window", str(c["n_articles"])),
            ("Distinct sources (the independence measure)", str(c["distinct_sources"])),
            ("Minimum distinct sources for this Lead", f"≥ {found['min_sources']} ✓"),
            ("Minimum articles for this Lead", f"≥ {found['min_articles']} ✓"),
            ("Time window (deduced event dates)", f"{c['window_start']} → {c['window_end']}"),
            (
                "Outbound links shared by >1 member (false-triangulation flag)",
                str(shared),
            ),
        ]
        furniture_shared = int(c.get("shared_origin_furniture_links") or 0)
        if furniture_shared:
            # Row 99: links shared only because one outlet carries them on most of its pages; counted apart, not hidden.
            math_rows.append(
                ("Outbound links shared only as one outlet's page furniture (not counted)", str(furniture_shared))
            )
        cards.append(
            Card(
                type="space_time_convergence",
                **_fx(
                    title=[
                        frame(
                            "{n} sources converge on {place}",
                            n=c["distinct_sources"], place=place_label,
                        )
                    ],
                    summary=[
                        frame(
                            "{n} articles from {sources} distinct sources mention {place} around "
                            "{start}–{end}.",
                            n=c["n_articles"], sources=c["distinct_sources"], place=place_label,
                            start=c["window_start"], end=c["window_end"],
                        )
                        if c["window_end"] != c["window_start"]
                        else frame(
                            "{n} articles from {sources} distinct sources mention {place} around "
                            "{start}.",
                            n=c["n_articles"], sources=c["distinct_sources"], place=place_label,
                            start=c["window_start"],
                        ),
                        frame(
                            "{shared} outbound link(s) are shared across members — read those as "
                            "one possible common origin, not independent confirmation.",
                            shared=shared,
                        )
                        if shared
                        else frame("No shared outbound links among them in your corpus."),
                    ],
                ),
                bucket="investigate",
                signal={
                    "metric": "distinct_sources",
                    "value": c["distinct_sources"],
                    "n_articles": c["n_articles"],
                    "place": c["place"],
                    "place_country": c["place_country"],
                    "place_kind": c["place_kind"],
                    "lat": c["lat"],
                    "lon": c["lon"],
                    "window_start": c["window_start"],
                    "window_end": c["window_end"],
                    "shared_origin_links": shared,
                    "shared_origin_examples": c["shared_origin_examples"],
                    "shared_origin_furniture_links": furniture_shared,
                    "source_names": c["source_names"],
                    "clusters_total": found.get("clusters_total", 0),
                },
                method=c["method"],
                caveat=CONVERGENCE_CAVEAT,
                evidence=evidence,
                # The EXACT converging article set, so clicking the card opens the
                # analysis window over precisely these articles (not a re-run search).
                article_ids=list(c.get("article_ids", [])),
                n=c["n_articles"],
                key=f"{c['place_country'] or ''}|{c['place']}|{c['window_start']}",
                trigger=_trigger(
                    "Several of your sources mention the same place inside the same time "
                    "window. Things lining up in space and time is worth a look — but it "
                    "is never proof that one thing caused another.",
                    math_rows,
                ),
            )
        )
    return cards


_WATCH_CAVEAT = (
    "A watch is a saved search reaching your own threshold — a prompt to "
    "read, never a verdict that something happened or is important."
)


def watch_matches(session) -> list[Card]:
    """Surface watches that recently FIRED as "watch" Lead cards (ruling #3, ON by default).

    A watch is a saved local condition (an FTS query + threshold + window) the user
    asked the engine to keep an eye on. When the corpus gained enough NEW matching
    articles, the engine fired and recorded it; this turns each recent firing into ONE
    Lead card whose exact article set the user can open. Counts only — the card states
    the real count + the user's own threshold, never a fabricated urgency or score.
    There are NO escalation tiers beyond this card (the ruling).
    """
    try:
        from src.analytics import watches as _watches
        from src.analytics.watches import recent_fired_watches

        fired = recent_fired_watches(session)
    except Exception as exc:  # noqa: BLE001 - a watch problem must never blank the feed
        log_failure(_LOG, "watch-engine card pass failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    for f in fired:
        n, new = f["n_articles"], f["new_articles"]
        ids = list(f.get("article_ids", []))
        rows = [
            ("Articles matching the watch in its window", str(n)),
            ("New since the watch last fired", str(new), WATCH_NEW_HINT),
        ]
        # Row 1138: n counts every match in the window; a firing keeps the latest-ingested 5,000 (_MAX_FIRING_IDS) ids, so past that the
        # card opens fewer than it counts, and says so. Only that cap is excused: any other gap between n and the ids
        # stays for the card audit to show.
        capped = _watches._ids_capped(n, ids)
        if capped:
            rows.append(("Articles the card opens (the latest ingested)", str(len(ids))))
        # Past the cap the caveat beside the open action says what the set holds, not only the math; the number rides
        # as a number, so each language writes it its own way. It is named {opened}: an interface that opens fewer
        # (simple mode, 500 per request) puts its own count there.
        caveat_fx = {"caveat": [frame(_WATCH_CAVEAT)] + (
            [frame("It counts every match in its window and opens the latest {opened} ingested.", opened=len(ids))] if capped else []
        )}
        cards.append(
            Card(
                type="watch_match",
                **_fx(
                    title=[frame("Watch “{name}” matched", name=f["name"])],
                    summary=[
                        frame(
                            "Your watch for “{query}” now matches {n} article(s) in its window "
                            "({new} new since it last fired). You asked to keep an eye on this — "
                            "open the set to read it.",
                            query=f["query"], n=n, new=new,
                        )
                    ],
                    **caveat_fx,
                ),
                bucket="watch",
                signal={
                    "metric": "matching_articles",
                    "value": n,
                    "new_articles": new,
                    "query": f["query"],
                    "watch_id": f["id"],
                    **({"ids_capped": True} if capped else {}),
                },
                method=(
                    "A saved local watch fired: the count of articles matching your "
                    "query in its recent window crossed the threshold you set, with new "
                    "evidence since it last fired. No score, no network."
                ),
                # The firing set (its latest-ingested 5,000 past that size), so the card opens the analysis window over it.
                article_ids=ids,
                n=n,
                key=str(f["id"]),
                trigger=_trigger(
                    "You saved a watch for this. The engine fires it when enough new "
                    "articles match the condition you set — it is your reminder to look, "
                    "nothing more.",
                    rows,
                ),
            )
        )
    return cards




def source_laundering(session) -> list[Card]:
    """Surface origins cited by many DISTINCT sources — apparent corroboration that
    isn't (manipulation-pattern card #6, ruling #13).

    Names a STRUCTURE, never intent: several sources citing one external origin are not
    independent confirmation (the anti-false-triangulation rule, surfaced proactively).
    Independence is measured by DISTINCT SOURCES (a chatty single source can't trip it);
    social/storefront origins are excluded; the innocent explanation (a widely-cited
    primary source looks identical) is stated beside the pattern. No score.
    """
    try:
        from src.analytics.laundering import LAUNDERING_CAVEAT, find_source_laundering
        from src.briefing.catalog import settings_for

        cfg = settings_for("source_laundering")
        found = find_source_laundering(
            session, min_sources=cfg["min_sources"], min_articles=cfg["min_articles"]
        )
    except Exception as exc:  # noqa: BLE001 - a scan problem must never blank the feed
        log_failure(_LOG, "source-laundering scan failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    for c in found.get("clusters", [])[: cfg["max_cards"]]:
        dom = c["origin_domain"] or c["origin"]
        names = ", ".join(c["source_names"][:4]) + ("…" if len(c["source_names"]) > 4 else "")
        cards.append(
            Card(
                type="source_laundering",
                # Keyed frames (re-walk L-1): the source names and the origin are data.
                **_fx(
                    title=[
                        frame(
                            "{n} sources, one origin: {origin}",
                            n=c["distinct_sources"], origin=dom,
                        )
                    ],
                    summary=[
                        frame(
                            "{n} articles from {sources} distinct sources ({names}) all cite the "
                            "same origin — apparent corroboration that traces to ONE source. It "
                            "may be a legitimate primary source, or a single-origin claim dressed "
                            "as consensus. Read the origin yourself.",
                            n=c["n_articles"], sources=c["distinct_sources"], names=names,
                        )
                    ],
                ),
                bucket="overtold",
                signal={
                    "metric": "distinct_sources",
                    "value": c["distinct_sources"],
                    "n_articles": c["n_articles"],
                    "origin": c["origin"],
                    "origin_domain": c["origin_domain"],
                    "source_names": c["source_names"],
                },
                method=found.get("method", ""),
                caveat=LAUNDERING_CAVEAT,
                # The exact citing-article set, so the card opens the analysis window over it.
                article_ids=list(c.get("article_ids", [])),
                n=c["n_articles"],
                key=c["origin"],
                trigger=_trigger(
                    "Several of your sources cite the very same origin for this. Lots of "
                    "coverage that all leans on one source is not independent confirmation — "
                    "it could be a perfectly good primary source, or one claim wearing many "
                    "hats. Read the origin and judge.",
                    [
                        ("Articles citing this origin", str(c["n_articles"])),
                        ("Distinct sources (the independence measure)", str(c["distinct_sources"])),
                        ("Minimum distinct sources for this Lead", f"≥ {found['min_sources']} ✓"),
                    ],
                ),
            )
        )
    return cards


_MAX_RECYCLED = 4


def recycled_claim(session) -> list[Card]:
    """Surface recent text that near-duplicates a much OLDER article — a claim
    resurfacing after dormancy (manipulation-pattern card, ruling #13).

    Names a STRUCTURE, never intent: the same text reappearing long after it first ran.
    The trigger is a measured time GAP (days), never a score; a single source recycling
    its own evergreen is flagged ``single_source``; the innocent explanations (anniversary
    piece, evergreen re-run, wire re-publish) are stated beside the pattern.
    """
    try:
        from src.analytics.recycled_claim import RECYCLED_CAVEAT, find_recycled_claims

        found = find_recycled_claims(session)
    except Exception as exc:  # noqa: BLE001 - a scan problem must never blank the feed
        log_failure(_LOG, "recycled-claim scan failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    for c in found.get("clusters", [])[:_MAX_RECYCLED]:
        title = c["recent_title"] or c["original_title"] or "(untitled)"
        if len(title) > 70:
            title = title[:67] + "…"
        recycled_vars = {
            "first": c["first_seen"], "resurfaced": c["resurfaced"], "days": c["gap_days"],
        }
        recycled_summary = (
            frame(
                "Near-identical text first seen {first} reappeared {resurfaced} (by the same "
                "source) — a {days}-day gap. It may be an anniversary piece or an evergreen "
                "re-run, or old content recycled as new. Read both and judge.",
                **recycled_vars,
            )
            if c["single_source"]
            else frame(
                "Near-identical text first seen {first} reappeared {resurfaced} (across "
                "{sources} sources) — a {days}-day gap. It may be an anniversary piece or an "
                "evergreen re-run, or old content recycled as new. Read both and judge.",
                sources=c["distinct_sources"], **recycled_vars,
            )
        )
        cards.append(
            Card(
                type="recycled_claim",
                title=f"Resurfaced after {c['gap_days']} days: {title}",
                title_i18n="Resurfaced after {days} days: {title}",
                title_vars={"days": c["gap_days"], "title": title},
                **_fx(summary=[recycled_summary]),
                bucket="watch",
                signal={
                    "metric": "gap_days",
                    "value": c["gap_days"],
                    "n_articles": c["n_articles"],
                    "distinct_sources": c["distinct_sources"],
                    "single_source": c["single_source"],
                    "first_seen": c["first_seen"],
                    "resurfaced": c["resurfaced"],
                    "sources": c["sources"],
                },
                method=found.get("method", ""),
                caveat=RECYCLED_CAVEAT,
                # The exact article set (old + recent), so the card opens the window over it.
                article_ids=list(c.get("article_ids", [])),
                n=c["n_articles"],
                key=f"recycled:{c['first_seen']}:{title}",
                trigger=_trigger(
                    "This reads almost word-for-word like something published much earlier. "
                    "Old text coming back is often innocent — an anniversary, an evergreen "
                    "re-run — but it can also be recycled to look like fresh news. Read both "
                    "and judge.",
                    [
                        ("Dormancy gap", f"{c['gap_days']} days"),
                        ("Articles in the cluster", str(c["n_articles"])),
                        (
                            "Spread",
                            "same source"
                            if c["single_source"]
                            else f"{c['distinct_sources']} distinct sources",
                        ),
                        ("Minimum gap for this Lead", f">= {found['min_gap_days']} days ✓"),
                    ],
                ),
            )
        )
    return cards


_MAX_HEADLINE_BODY = 4


def headline_body_mismatch(session) -> list[Card]:
    """Surface a RECENT article whose headline leads with content the body does not
    substantiate (manipulation-pattern card #7, ruling #13).

    Names a STRUCTURE, never intent: lexical divergence d_lex (headline content words
    vs the body's top words — language-agnostic) and, for English only, a headline-vs-
    body sentiment gap. The signal carries its COMPONENTS, never a clickbait score; the
    innocent twin (a summarising / metaphorical headline) is stated beside the pattern.
    """
    try:
        from src.analytics.headline_body import (
            HEADLINE_BODY_CAVEAT,
            find_headline_body_mismatch,
        )

        found = find_headline_body_mismatch(session)
    except Exception as exc:  # noqa: BLE001 - a scan problem must never blank the feed
        log_failure(_LOG, "headline-body-mismatch scan failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    for it in found.get("items", [])[:_MAX_HEADLINE_BODY]:
        title = it["title"] or "(untitled)"
        if len(title) > 70:
            title = title[:67] + "…"
        absent = it.get("absent_terms", [])
        absent_str = ", ".join(absent[:4]) + ("…" if len(absent) > 4 else "")
        hb_summary = [
            frame(
                "The headline leads with terms the article body barely covers ({absent}) — "
                "lexical divergence {div}.",
                absent=absent_str, div=str(it["lexical_div"]),
            )
            if absent_str
            else frame(
                "The headline leads with terms the article body barely covers — lexical "
                "divergence {div}.",
                div=str(it["lexical_div"]),
            )
        ]
        if (
            it.get("sentiment_gap") is not None
            and it["sentiment_gap"] >= found["sentiment_gap_min"]
        ):
            hb_summary.append(
                frame(
                    "Its tone also diverges (sentiment gap {gap}).",
                    gap=str(it["sentiment_gap"]),
                )
            )
        hb_summary.append(
            frame(
                "A summarising or metaphorical headline does this innocently. Read both and judge."
            )
        )
        cards.append(
            Card(
                type="headline_body_mismatch",
                **_fx(
                    title=[frame("Headline ≠ body: {title}", title=title)],
                    summary=hb_summary,
                ),
                bucket="debunk",
                signal={
                    "metric": "lexical_div",
                    "value": it["lexical_div"],
                    "sentiment_gap": it.get("sentiment_gap"),
                    "lang": it.get("lang"),
                    "absent_terms": absent,
                    "n_absent": len(absent),
                },
                method=found.get("method", ""),
                caveat=HEADLINE_BODY_CAVEAT,
                # article = corpus of 1: the card opens the analysis window over it.
                article_ids=[it["article_id"]],
                n=1,
                key=f"hbmismatch:{it['article_id']}",
                trigger=_trigger(
                    "The headline names things the article itself barely discusses. A "
                    "summarising or metaphorical headline does this innocently — but it is "
                    "also how a misleading headline works. Read both and judge.",
                    [
                        ("Lexical divergence", f"{it['lexical_div']} (>= {found['d_min']} fires)"),
                        (
                            "Sentiment gap (English only)",
                            str(it["sentiment_gap"]) if it.get("sentiment_gap") is not None else "—",
                        ),
                        ("Headline terms absent from the body", absent_str or "—"),
                        ("Language", it.get("lang") or "unknown"),
                    ],
                ),
            )
        )
    return cards


_MAX_EMERGENCE = 4


def manufactured_emergence(session) -> list[Card]:
    """Surface a NEW keyword that appeared wide-and-sudden across many sources with NO
    datable anchor (manipulation-pattern card #3, ruling #13; the full anchor-gated form).

    Names a STRUCTURE, never intent: born-wide independence is distinct SOURCES (a chatty
    source can't manufacture it); the anchor gate suppresses genuine breaking news (which
    leaves a datable trace); the innocent twin + the false-negative caveat are stated.
    """
    try:
        from src.analytics.emergence import EMERGENCE_CAVEAT, find_manufactured_emergence

        found = find_manufactured_emergence(session)
    except Exception as exc:  # noqa: BLE001 - a scan problem must never blank the feed
        log_failure(_LOG, "manufactured-emergence scan failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    for it in found.get("items", [])[:_MAX_EMERGENCE]:
        term = it["term"]
        cards.append(
            Card(
                type="manufactured_emergence",
                **_fx(
                    title=[frame("Appeared everywhere at once: “{keyword}”", keyword=term)],
                    summary=[
                        frame(
                            "“{keyword}” has almost no prior history yet showed up in {n} "
                            "articles across {sources} distinct sources at once, and the articles "
                            "cite no datable event to anchor it. Breaking news also appears wide "
                            "and fast — but usually with a datable trigger. Read the sources and "
                            "judge.",
                            keyword=term, n=it["recent_articles"], sources=it["recent_sources"],
                        )
                    ],
                ),
                bucket="rising",
                signal={
                    "metric": "recent_sources",
                    "value": it["recent_sources"],
                    "recent_articles": it["recent_articles"],
                    "prior_count": it["prior_count"],
                    "anchored": it["anchored"],
                },
                method=found.get("method", ""),
                caveat=EMERGENCE_CAVEAT,
                article_ids=list(it.get("article_ids", [])),
                n=it["recent_articles"],
                key=f"emergence:{term}",
                trigger=_trigger(
                    "A term with almost no past suddenly turned up across many separate "
                    "sources, and none of the articles points to a datable event behind it. "
                    "Real breaking news does this too — but it usually has a datable trigger; "
                    "an anchor-less one is worth a look. Read the sources and judge.",
                    [
                        ("Distinct sources (born wide)", str(it["recent_sources"])),
                        ("Recent articles", str(it["recent_articles"])),
                        ("Prior-period mentions", f"{it['prior_count']} (≈ new)"),
                        ("Datable anchor near onset", "none found"),
                        ("Minimum sources to surface", f">= {found['min_sources']} ✓"),
                    ],
                ),
            )
        )
    return cards




def flooded_topic(session) -> list[Card]:
    """Surface a SOURCE flooding a single topic far above its OWN history
    (manipulation-pattern card #4, ruling #13 + Q8 — the flood half).

    Names a STRUCTURE, never intent: the comparison is the source's own prior share
    (a two-proportion z-test), so a source that always covers a beat heavily does not
    flag; the innocent twin (volume is not importance) is stated; no score.
    """
    try:
        from src.analytics.concentration import FLOOD_CAVEAT, find_flooded_topics
        from src.briefing.catalog import settings_for

        cfg = settings_for("flooded_topic")
        found = find_flooded_topics(
            session,
            recent_days=cfg["recent_days"],
            baseline_days=cfg["baseline_days"],
            min_recent_articles=cfg["min_recent_articles"],
            min_share=cfg["min_share"],
            z_min=cfg["z_min"],
        )
    except Exception as exc:  # noqa: BLE001 - a scan problem must never blank the feed
        log_failure(_LOG, "flood scan failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    items = [it for it in found.get("items", []) if not _flood_month_word(session, it)]  # row 807 (c): datelines
    for it in items[: cfg["max_cards"]]:
        pct_now = round(100 * it["share_now"])
        pct_base = round(100 * it["baseline_share"])
        cards.append(
            Card(
                type="flooded_topic",
                **_fx(
                    title=[
                        frame(
                            "{source} is flooding “{keyword}”",
                            source=it["source"], keyword=it["term"],
                        )
                    ],
                    summary=[
                        frame(
                            "{source} gave {pct_now}% of its recent coverage to “{keyword}” "
                            "({recent} of {total} articles), vs {pct_base}% historically. Volume "
                            "isn't importance — a big story legitimately dominates — so read it "
                            "and judge.",
                            source=it["source"], pct_now=pct_now, keyword=it["term"],
                            recent=it["recent_articles"], total=it["recent_total"],
                            pct_base=pct_base,
                        )
                    ],
                ),
                bucket="overtold",
                signal={
                    "metric": "share_zscore",
                    "value": it["share_zscore"],
                    "share_now": it["share_now"],
                    "baseline_share": it["baseline_share"],
                    "recent_articles": it["recent_articles"],
                    "recent_total": it["recent_total"],
                    "source": it["source"],
                },
                method=found.get("method", ""),
                caveat=FLOOD_CAVEAT,
                article_ids=list(it.get("article_ids", [])),
                n=it["recent_articles"],
                key=f"flood:{it['source_id']}:{it['term']}",
                trigger=_trigger(
                    "One source is giving an unusually large slice of its recent coverage to "
                    "a single topic, far above its own past. A genuinely big story does this "
                    "too — volume is not importance — so read it and judge.",
                    [
                        ("Recent share of this source's coverage", f"{pct_now}%"),
                        ("Its historical share", f"{pct_base}%"),
                        ("Jump (two-proportion z)", str(it["share_zscore"])),
                        ("Recent articles on the topic", f"{it['recent_articles']} of {it['recent_total']}"),
                    ],
                ),
            )
        )
    return cards




def copypasta(session) -> list[Card]:
    """Surface verbatim text copied across many DISTINCT sources in articles that are NOT
    whole duplicates — a coordinated talking point / copypasta (manipulation-pattern card).

    Names a STRUCTURE, never intent: independence is distinct SOURCES (not article count);
    spans whose whole articles are near-dups across that many sources are EXCLUDED as wire
    republish (that is echo_chamber's job); the innocent twin (a shared quote / press-release
    line / boilerplate) is stated beside the pattern. No score.
    """
    try:
        from src.analytics.copypasta import COPYPASTA_CAVEAT, find_copypasta
        from src.briefing.catalog import settings_for

        cfg = settings_for("copypasta")
        found = find_copypasta(
            session,
            recent_days=cfg["recent_days"],
            k=cfg["k"],
            min_sources=cfg["min_sources"],
        )
    except Exception as exc:  # noqa: BLE001 - a scan problem must never blank the feed
        log_failure(_LOG, "copypasta scan failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    for it in found.get("items", [])[: cfg["max_cards"]]:
        phrase = it["phrase"]
        shown = phrase if len(phrase) <= 80 else phrase[:77] + "…"
        cards.append(
            Card(
                type="copypasta",
                **_fx(
                    title=[
                        frame(
                            "Identical wording in {n} sources: “{phrase}”",
                            n=it["distinct_sources"], phrase=shown,
                        )
                    ],
                    summary=[
                        frame(
                            "The verbatim phrase “{phrase}” appears in {n} articles across "
                            "{sources} distinct sources whose full articles are not duplicates of "
                            "one another. A shared quote, press-release line or boilerplate does "
                            "this innocently — read them and judge.",
                            phrase=shown, n=it["n_articles"], sources=it["distinct_sources"],
                        )
                    ],
                ),
                bucket="overtold",
                signal={
                    "metric": "distinct_sources",
                    "value": it["distinct_sources"],
                    "n_articles": it["n_articles"],
                    "n_words": it["n_words"],
                    "sources": it["sources"],
                },
                method=found.get("method", ""),
                caveat=COPYPASTA_CAVEAT,
                article_ids=list(it.get("article_ids", [])),
                n=it["n_articles"],
                key=f"copypasta:{phrase[:60]}",
                trigger=_trigger(
                    "The exact same sentence turns up word-for-word across several separate "
                    "sources, in articles that are otherwise different. A shared quote, a "
                    "press-release line or common boilerplate explains most of these — but it "
                    "is also how a coordinated talking point spreads. Read them and judge.",
                    [
                        ("Distinct sources sharing the phrase", str(it["distinct_sources"])),
                        ("Articles", str(it["n_articles"])),
                        ("Phrase length", f"{it['n_words']} words"),
                        ("Whole-article wire republish", "excluded ✓"),
                    ],
                ),
            )
        )
    return cards


_MAX_BURY = 4


def buried_topic(session) -> list[Card]:
    """Surface a SOURCE under-covering a topic that is big across the rest of the corpus
    (manipulation-pattern card #4 — the BURY half, the inverse of flooded_topic).

    Names a STRUCTURE, never intent: a two-proportion z-test of the source's share of the
    topic vs the rest-of-corpus share, over a family of (source, topic) pairs corrected with
    Benjamini-Hochberg FDR (so the many comparisons cannot manufacture a finding). The
    overwhelming innocent explanation — specialization (a different beat/region/language) —
    is stated; no score.
    """
    try:
        from src.analytics.concentration import BURY_CAVEAT, find_buried_topics

        found = find_buried_topics(session)
    except Exception as exc:  # noqa: BLE001 - a scan problem must never blank the feed
        log_failure(_LOG, "bury scan failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    for it in found.get("items", [])[:_MAX_BURY]:
        pct_src = round(100 * it["source_share"], 1)
        pct_corpus = round(100 * it["corpus_share"], 1)
        cards.append(
            Card(
                type="buried_topic",
                **_fx(
                    title=[
                        frame(
                            "{source} under-covers “{keyword}”",
                            source=it["source"], keyword=it["term"],
                        )
                    ],
                    summary=[
                        frame(
                            "{source} gave {pct_source}% of its coverage to “{keyword}” "
                            "({on_topic} of {total} articles), vs {pct_corpus}% across the rest "
                            "of the corpus. A different beat, region or language usually explains "
                            "a low share — read it and judge.",
                            source=it["source"], pct_source=pct_src, keyword=it["term"],
                            on_topic=it["source_articles_on_topic"], total=it["source_total"],
                            pct_corpus=pct_corpus,
                        )
                    ],
                ),
                bucket="investigate",
                signal={
                    "metric": "gap_zscore",
                    "value": it["gap_zscore"],
                    "source_share": it["source_share"],
                    "corpus_share": it["corpus_share"],
                    "source_articles_on_topic": it["source_articles_on_topic"],
                    "source_total": it["source_total"],
                    "corpus_articles_on_topic": it["corpus_articles_on_topic"],
                    "fdr_qvalue": it["fdr_qvalue"],
                    "source": it["source"],
                },
                method=found.get("method", ""),
                caveat=BURY_CAVEAT,
                article_ids=list(it.get("article_ids", [])),
                n=it["source_total"],
                key=f"bury:{it['source_id']}:{it['term']}",
                trigger=_trigger(
                    "One source covered a widely-covered topic far below where the rest of the "
                    "corpus sits. Specialization — a different beat, region or language — "
                    "explains most low shares, so this is a shape to look at, never a claim it "
                    "was deliberate. It survived multiple-testing correction. Read it and judge.",
                    [
                        ("This source's share of the topic", f"{pct_src}%"),
                        ("The rest of the corpus's share", f"{pct_corpus}%"),
                        ("Gap (two-proportion z, below)", str(it["gap_zscore"])),
                        ("On the topic", f"{it['source_articles_on_topic']} of {it['source_total']}"),
                        ("FDR-adjusted q-value", str(it["fdr_qvalue"])),
                    ],
                ),
            )
        )
    return cards


# --------------------------------------------------------------------------- #
#  Severity-tiered LOCAL alert layer (info / watch / urgent) — Cards batch E.
#  A transparent rule over real, locally-cached signals: hazard records (the
#  provider's OWN severity), fired local watches, recent space-time convergences.
#  NO network, NO notifications, NO fabricated urgency (src/analytics/alerts.py).
# --------------------------------------------------------------------------- #
_TIER_LABELS = {"urgent": "Urgent", "watch": "Watch", "info": "Info"}
_TIER_PLAIN = {
    "urgent": (
        "A hazard provider itself declared a RED alert here. That is the provider's own "
        "top severity — this layer never invents urgency. Read it and judge."
    ),
    "watch": (
        "Signals worth keeping an eye on: a hazard provider's ORANGE alert, or a watch you "
        "saved that crossed the threshold YOU set. Not urgent — a prompt to look."
    ),
    "info": (
        "Informational signals: a hazard provider's GREEN alert, a relayed observation, or "
        "a recent space-time convergence in your corpus (a co-occurrence prompt, not proof)."
    ),
}


def severity_alerts(session) -> list[Card]:
    """Info/watch/urgent Home banner from LOCAL alert signals — one card per active tier.

    Aggregates hazard records (from the local snapshot — never the network), fired local
    watches, and recent space-time convergences into transparent severity tiers. 'Urgent'
    is ONLY ever a provider-declared red hazard alert; nothing is a fabricated urgency, and
    no figure is a score. Degrades to [] when there is nothing to show."""
    try:
        from src.analytics.alerts import _ANALYSIS_OPENS, ALERT_CAVEAT, ALERT_METHOD, compute_alerts

        alerts = compute_alerts(session)
    except Exception as exc:  # noqa: BLE001 - an alert-scan problem must never blank the feed
        log_failure(_LOG, "severity-alert scan failed", exc, level=logging.WARNING)
        return []

    tiers = alerts.get("tiers", {})
    cards: list[Card] = []
    for tier in ("urgent", "watch", "info"):  # most severe first
        data = tiers.get(tier) or {}
        count = int(data.get("count", 0))
        if not count:
            continue
        hazards = data.get("hazards", [])
        watches = data.get("watches", [])
        convergences = data.get("convergences", [])
        tier_ids = list(data.get("article_ids", []))
        # Row 502: the convergence count is the scan's total; the list beside it is capped.
        n_haz, n_watch = len(hazards), len(watches)
        n_conv = max(int(data.get("convergences_total") or 0), len(convergences))
        # S4.5 (row 17, 2026-07-18 field export): the "info" tier's convergences are
        # the SAME space_time_convergence cards already surfaced elsewhere in the feed
        # -- when info's ENTIRE content is just those (no hazard, no fired watch), this
        # meta-card would only re-count cards already shown two slots earlier. Suppress
        # it in that case; provider-declared urgent/watch tiers are never suppressed.
        if tier == "info" and n_haz == 0 and n_watch == 0 and n_conv > 0:
            continue
        evidence: list[dict] = []
        for h in hazards[:4]:
            evidence.append(
                {
                    "title": h.get("title") or h.get("type") or "hazard alert",
                    "url": h.get("url"),
                    "source": (str(h.get("source") or "").upper() or None),
                    "published_at": h.get("time"),
                }
            )
        for w in watches[:4]:
            evidence.append({"title": f"{WATCH_EVIDENCE}{w.get('name')}", "url": WATCH_EVIDENCE_URL, "source": None})
        for c in convergences[:4]:
            place = c.get("place") or "a place"
            evidence.append(
                {"title": f"Convergence: {place} ({c.get('window_start')})", "url": None, "source": None}
            )
        # One keyed sentence names all three counts, a zero included: a list that drops
        # its empty parts cannot be one translatable frame, and a stated zero is a fact.
        # The tier word is keyed like a label.
        alert_summary = [
            frame(
                "{tier}: {hazards} hazard alert(s), {watches} fired watch(es), {convergences} "
                "space-time convergence(s) in view.",
                tr=("tier",), tier=_TIER_LABELS[tier],
                hazards=n_haz, watches=n_watch, convergences=n_conv,
            )
        ]
        if alerts.get("hazards_stale"):
            alert_summary.append(frame("Hazard records are a cached relay and may be stale."))
        cards.append(
            Card(
                type="severity_alert",
                **_fx(
                    caveat=[frame(ALERT_CAVEAT)] + (
                        [frame("It opens the latest {opened} ingested of the articles behind this tier.", opened=_ANALYSIS_OPENS)]
                        if len(tier_ids) > _ANALYSIS_OPENS else []
                    ),
                    title=[
                        frame(
                            "{tier}: {n} alert signal(s)",
                            tr=("tier",), tier=_TIER_LABELS[tier], n=count,
                        )
                    ],
                    summary=alert_summary,
                ),
                bucket="watch",
                signal={
                    "metric": "signals_in_tier",
                    "value": count,
                    "tier": tier,
                    "hazards": n_haz,
                    "watches": n_watch,
                    "convergences": n_conv,
                    "hazards_stale": bool(alerts.get("hazards_stale")),
                    "hazards_as_of": alerts.get("hazards_as_of"),
                },
                method=ALERT_METHOD,
                evidence=evidence,
                # The corpus article ids behind the tier's watch/convergence evidence
                # (hazard records are external feed items, not corpus articles), newest first and as many as the
                # analysis window opens; past that the caveat says so (row 1138).
                article_ids=tier_ids[:_ANALYSIS_OPENS],
                n=count,
                key=f"alert:{tier}",
                trigger=_trigger(
                    _TIER_PLAIN[tier],
                    [
                        ("Signals in this tier", str(count)),
                        ("From hazard provider alerts", str(n_haz)),
                        ("From watches you saved", str(n_watch)),
                        ("From space-time convergences", str(n_conv)),
                    ],
                ),
            )
        )
    return cards


_MAX_DISPUTED = 4


def disputed_chronology(session) -> list[Card]:
    """Surface a near-identical STORY dated differently across DISTINCT sources
    (Cards batch E). Names a SHAPE — sources disagree on WHEN — never a verdict; the
    innocent twins (date-extraction ambiguity, a timeline piece, an update date) ride the
    caveat, and independence is measured by distinct sources. Dates are deduced, never
    confirmed. No score."""
    try:
        from src.analytics.disputed_chronology import (
            DISPUTED_CAVEAT,
            find_disputed_chronology,
        )

        found = find_disputed_chronology(session)
    except Exception as exc:  # noqa: BLE001 - a scan problem must never blank the feed
        log_failure(_LOG, "disputed-chronology scan failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    for it in found.get("items", [])[:_MAX_DISPUTED]:
        dates = it["disputed_dates"]
        cards.append(
            Card(
                type="disputed_chronology",
                **_fx(
                    title=[
                        frame(
                            "Same story, {n} conflicting event dates", n=it["distinct_dates"]
                        )
                    ],
                    summary=[
                        frame(
                            "{n} sources tell a near-identical story but date the event "
                            "differently ({dates}) — the conflicting dates span {days} days. "
                            "Date-extraction quirks or a timeline piece can explain it; read "
                            "both and judge.",
                            n=it["distinct_sources"], dates=", ".join(dates), days=it["span_days"],
                        )
                    ],
                ),
                bucket="debunk",
                signal={
                    "metric": "disputed_dates",
                    "value": it["distinct_dates"],
                    "span_days": it["span_days"],
                    "distinct_sources": it["distinct_sources"],
                    "dates": dates,
                    "sources": it["sources"],
                    "dates_by_source": it["dates_by_source"],
                },
                method=found.get("method", ""),
                caveat=DISPUTED_CAVEAT,
                article_ids=list(it.get("article_ids", [])),
                n=it["n_articles"],
                key=f"disputed:{'|'.join(dates)}:{it['article_ids'][0] if it['article_ids'] else ''}",
                trigger=_trigger(
                    "Several of your sources tell what is clearly the same story but put the "
                    "event on different dates. That is worth a look — though a date-extraction "
                    "quirk, a timeline article, or an update date can all explain it. Read "
                    "both and judge.",
                    [
                        ("Conflicting event dates", ", ".join(dates)),
                        ("Distinct sources disagreeing", str(it["distinct_sources"])),
                        ("Span of the conflicting dates", f"{it['span_days']} days"),
                        ("Story text similarity (Jaccard)", f"{it['avg_similarity']:.2f}"),
                    ],
                ),
            )
        )
    return cards


_MAX_PROPAGATION = 4


def story_propagation(session) -> list[Card]:
    """Surface the TEMPORAL cascade of a topic across DISTINCT sources (Cards batch E).
    Names a SHAPE — who carried it first, then the sequence over time — never an origin or
    a cause (a shared wire or independent coverage look identical). Efficient: reads the
    denormalised keyword_mentions only. No score."""
    try:
        from src.analytics.story_propagation import (
            STORY_PROPAGATION_CAVEAT,
            find_story_propagation,
        )

        found = find_story_propagation(session)
    except Exception as exc:  # noqa: BLE001 - a scan problem must never blank the feed
        log_failure(_LOG, "story-propagation scan failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    for it in found.get("items", [])[:_MAX_PROPAGATION]:
        cascade = it["cascade"]
        firsts, note = it["first_sources"], it["order_note"]
        first_names = ", ".join(firsts[:5]) + (", …" if len(firsts) > 5 else "")
        cards.append(
            Card(
                type="story_propagation",
                title=f"“{it['term']}” spread across {it['distinct_sources']} sources",
                # The rising card's treatment (Q411, M7/M14): a keyable frame with the term
                # as data, so the serve-time pass can also show the term's translation.
                title_i18n="“{term}” spread across {n} sources",
                title_vars={"term": it["term"], "n": it["distinct_sources"]},
                **_fx(
                    summary=[
                        frame(
                            "Coverage of “{term}” propagated across {n} sources over {days} days, "
                            "first carried by {source} on {date}. A shared wire or independent "
                            "coverage can look the same — a shape to read, never a cause.",
                            term=it["term"], n=it["distinct_sources"], days=it["span_days"],
                            source=it["first_source"], date=it["first_seen"],
                        )
                        if it["first_source"] is not None
                        else frame(
                            "Coverage of “{term}” propagated across {n} sources over {days} days. The first to carry it "
                            "share one day, {date}, and their order is not known: {names}. A shared wire or independent "
                            "coverage can look the same — a shape to read, never a cause.",
                            term=it["term"], n=it["distinct_sources"], days=it["span_days"],
                            names=first_names, date=it["first_seen"],
                        )
                    ],
                    caveat=[frame(STORY_PROPAGATION_CAVEAT)] + ([frame(note["template"], **note["vars"])] if note else []),
                ),
                bucket="context",
                signal={
                    "metric": "distinct_sources",
                    "value": it["distinct_sources"],
                    "span_days": it["span_days"],
                    "first_source": it["first_source"],
                    "first_sources": firsts,
                    "first_seen": it["first_seen"],
                    "cascade": cascade,
                },
                method=found.get("method", ""),
                article_ids=list(it.get("article_ids", [])),
                n=it["n_articles"],
                key=f"propagation:{it['keyword_id']}:{it['first_seen']}",
                trigger=_trigger(
                    "A topic showed up in several sources on one day, then rippled out to others over "
                    "the following days. That spread is a shape to read — a shared newswire or "
                    "independent coverage both look like this, and it is never proof of a cause."
                    if it["first_source"] is None else
                    "A topic showed up in one source first, then rippled out to others over "
                    "the following days. That spread is a shape to read — a shared newswire or "
                    "independent coverage both look like this, and it is never proof of a cause.",
                    [
                        ("Distinct sources reached", str(it["distinct_sources"])),
                        ("Days from first to last source", str(it["span_days"])),
                        ("First carried by", f"{first_names} ({it['first_seen']})"),
                        ("Sources in the cascade", str(len(cascade))),
                    ],
                ),
            )
        )
    return cards


_MAX_RIPPLE = 4


def supply_chain_ripple(session) -> list[Card]:
    """Surface a commodity/keyword coverage CO-MOVEMENT (Cards batch E). Names a SHAPE —
    two topics whose daily coverage rises and falls together — CO-OCCURRENCE, NEVER
    causation. The pair family is FDR-corrected so many comparisons cannot manufacture it;
    the signal carries its components (r, p, adjusted q, n), never a score."""
    try:
        from src.analytics.supply_chain_ripple import (
            SUPPLY_CHAIN_CAVEAT,
            find_supply_chain_ripples,
        )

        found = find_supply_chain_ripples(session)
    except Exception as exc:  # noqa: BLE001 - a scan problem must never blank the feed
        log_failure(_LOG, "supply-chain-ripple scan failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    for it in found.get("items", [])[:_MAX_RIPPLE]:
        cards.append(
            Card(
                type="supply_chain_ripple",
                **_fx(
                    title=[
                        frame(
                            "{commodity} coverage co-moves with “{keyword}”",
                            commodity=it["commodity"], keyword=it["keyword"],
                        )
                    ],
                    summary=[
                        frame(
                            "Daily coverage of {commodity} and “{keyword}” rise and fall together "
                            "(r={r}, p={p}, over {n} days) — a co-movement to investigate, never "
                            "proof one drives the other.",
                            commodity=it["commodity"], keyword=it["keyword"],
                            r=f"{it['correlation']:+.2f}", p=f"{it['p_value']:.3g}",
                            n=it["n_days"],
                        )
                    ],
                ),
                bucket="context",
                signal={
                    "metric": "coverage_correlation",
                    "value": it["correlation"],
                    "p_value": it["p_value"],
                    "fdr_qvalue": it["fdr_qvalue"],
                    "n_days": it["n_days"],
                    "commodity": it["commodity"],
                    "keyword": it["keyword"],
                },
                method=found.get("method", ""),
                caveat=SUPPLY_CHAIN_CAVEAT,
                article_ids=list(it.get("article_ids", [])),
                n=it["n_articles"],
                key=f"ripple:{it['commodity_keyword_id']}:{it['keyword_id']}",
                trigger=_trigger(
                    "When this commodity is in the news more, another topic tends to be too, "
                    "and when one quiets down so does the other. That co-movement is worth a "
                    "look — but coverage moving together is never proof one causes the other.",
                    [
                        ("Correlation of daily coverage (r)", f"{it['correlation']:+.2f}"),
                        ("How likely by chance (p, before FDR)", f"{it['p_value']:.3g}"),
                        ("FDR-adjusted q-value", str(it["fdr_qvalue"])),
                        ("Days of coverage compared", str(it["n_days"])),
                    ],
                ),
            )
        )
    return cards


_MAX_RISING_SUPERGROUP = 4


def supergroup_rising(session) -> list[Card]:
    """Surface a super-group whose recent SHARE of corpus mention volume rose
    against its own baseline (supergroups brief S2). Scale-aware from birth: a
    count floor before a group even enters the test family, Benjamini-Hochberg FDR
    across every tracked group, and a rise driven by a generic/ubiquitous member
    is never a Lead at all — never a score, a two-proportion z-test on SHARE, not
    raw counts."""
    try:
        from src.analytics.supergroup_rising import RISING_CAVEAT, find_rising_supergroups

        found = find_rising_supergroups(session)
    except Exception as exc:  # noqa: BLE001 - a scan problem must never blank the feed
        log_failure(_LOG, "supergroup-rising scan failed", exc, level=logging.WARNING)
        return []

    cards: list[Card] = []
    for it in found.get("items", [])[:_MAX_RISING_SUPERGROUP]:
        share_vars = {
            "name": it["name"], "now": f"{it['share_now']:.2%}", "prior": f"{it['share_prior']:.2%}",
        }
        sg_summary = (
            frame(
                "“{name}” now makes up {now} of your corpus's daily coverage, up from {prior} in "
                "its own baseline period — driven almost entirely by “{driver}”. A share shift, "
                "not a verdict — read the coverage and judge.",
                driver=it["driven_by"], **share_vars,
            )
            if it["driven_share"] >= 0.6
            else frame(
                "“{name}” now makes up {now} of your corpus's daily coverage, up from {prior} in "
                "its own baseline period. A share shift, not a verdict — read the coverage and "
                "judge.",
                **share_vars,
            )
        )
        cards.append(
            Card(
                type="supergroup_rising",
                **_fx(
                    title=[frame("“{name}” is rising in your corpus", name=it["name"])],
                    summary=[sg_summary],
                ),
                bucket="watch",
                signal={
                    "metric": "share_zscore",
                    "value": it["z"],
                    "share_now": it["share_now"],
                    "share_prior": it["share_prior"],
                    "recent_mentions": it["recent_mentions"],
                    "prior_mentions": it["prior_mentions"],
                    "driven_by": it["driven_by"],
                    "driven_share": it["driven_share"],
                    "distinct_sources": it["distinct_sources"],
                },
                method=found.get("method", ""),
                caveat=RISING_CAVEAT,
                article_ids=list(it.get("article_ids", [])),
                n=it["recent_mentions"],
                key=f"supergroup-rising:{it['sg_id']}",
                trigger=_trigger(
                    "This theme is taking up a bigger share of your corpus's daily coverage "
                    "than its own recent history — worth a look, never proof of importance.",
                    [
                        ("Share now vs baseline", f"{it['share_now']:.2%} vs {it['share_prior']:.2%}"),
                        ("z-score (vs its own baseline)", f"{it['z']:+.2f}"),
                        ("Distinct sources (recent window)", str(it["distinct_sources"])),
                        (
                            "Driven by",
                            f"“{it['driven_by']}” ({it['driven_share']:.0%} of the recent total)",
                        ),
                    ],
                ),
            )
        )
    return cards


# --------------------------------------------------------------------------- #
#  S6.4 — the two attention producers the board was missing.
# --------------------------------------------------------------------------- #
def on_the_horizon(
    session, *, today: date | None = None, events=None, as_of: date | None = None
) -> list[Card]:
    """Upcoming agenda dates that touch a topic currently MOVING in the corpus — a heads-up,
    never a forecast. An agenda event (scheduled or deduced) whose title/tags contain a
    currently-trending keyword. Counts only, no score; the link is lexical (the keyword
    appears in the event), never causal. Bucket ``watch`` — NEVER an urgent alert.

    ``today`` / ``events`` are injectable for deterministic tests; by default it reads the
    real agenda catalog for today.

    ``as_of`` is the Bulletin's EXCLUSIVE period end, and it maps onto this producer's
    clock DIRECTLY: ``end`` is the first instant after the period, so looking forward
    from it is exactly "what was on the horizon when this period closed". An explicit
    ``today`` still wins — it is the more specific instruction, and a derived clock
    silently overriding a named one is the two-notions-of-one-thing defect."""
    from datetime import date, timedelta

    from src.analytics import queries as q
    from src.events import catalog

    today = today or as_of or date.today()
    horizon = (today + timedelta(days=45)).isoformat()
    all_events = catalog.agenda(today=today) if events is None else events
    events = [
        e
        for e in all_events
        if e.get("next_occurrence") and e["next_occurrence"] <= horizon
    ]
    if not events:
        return []
    terms = {
        t["term"].lower(): t
        for t in q.trending(session, limit=30, end=as_of).get("terms", [])
        if len(t.get("term", "")) >= 4
    }
    if not terms:
        return []
    cards: list[Card] = []
    seen: set[str] = set()
    for e in events:
        hay = ((e.get("title") or "") + " " + " ".join(e.get("tags") or [])).lower()
        hit = next((t for term_l, t in terms.items() if term_l in hay), None)
        if hit is None:
            continue
        key = (e.get("title") or "")[:80]
        if not key or key in seen:
            continue
        seen.add(key)
        days = (date.fromisoformat(e["next_occurrence"]) - today).days
        cards.append(
            Card(
                type="on_the_horizon",
                **_fx(
                    title=[frame("On the horizon: {event}", event=e["title"])],
                    summary=[
                        frame(
                            "“{keyword}” — moving in your corpus now — has an agenda date on "
                            "{date} ({days} days away): {event}.",
                            keyword=hit["term"], date=e["next_occurrence"], days=days,
                            event=e["title"],
                        )
                    ],
                ),
                bucket="watch",
                signal={
                    "metric": "days_until",
                    "value": days,
                    "term": hit["term"],
                    "recent": hit.get("recent"),
                },
                trigger=_trigger(
                    "An upcoming date in your agenda touches a topic that is currently moving "
                    "in the articles you collected — a prompt to prepare, never a prediction "
                    "that anything will happen.",
                    [
                        ("Event date", e["next_occurrence"]),
                        ("Days away", str(days)),
                        ("Matched trending term", f"“{hit['term']}”"),
                    ],
                ),
                method=(
                    "An agenda event whose title/tags contain a currently-trending corpus "
                    "keyword (a lexical match). Counts only, no score."
                ),
                caveat=(
                    "An agenda date is scheduled or deduced, never a forecast; the link is "
                    "that the keyword appears in the event, not that one causes the other."
                ),
                n=len(events),
                key=hit.get("normalized") or hit["term"],
            )
        )
        if len(cards) >= 4:
            break
    return cards


def through_time(
    session, *, today: date | None = None, as_of: date | None = None
) -> list[Card]:
    """An anniversary LENS: articles the corpus holds that were published on TODAY's calendar
    date in earlier years — a way to revisit how a day was covered over time. Counts only, no
    score; cross-time recall is SACRED, so this is a lens, NEVER a reweighting of the corpus
    toward the past. A shared calendar date is a coincidence, not a connection. ``today`` is
    injectable for deterministic tests.

    ``as_of`` is the Bulletin's EXCLUSIVE period end, and it does NOT map onto this
    producer's clock directly: the anniversary is a CALENDAR DATE, and ``end`` is the
    first day the period does not cover. Anchoring on it would pick the day AFTER the
    edition's last, so the lens is taken on ``end - 1 day`` — the period's own last
    covered day. Recorded here because the two are one day apart and nothing about a
    passing test would say which one shipped."""
    from datetime import date, timedelta

    from sqlalchemy import func

    if today is None and as_of is not None:
        today = as_of - timedelta(days=1)
    today = today or date.today()
    md = f"{today.month:02d}-{today.day:02d}"
    # A background-refresh producer (not a hot request path): the month-day match is a
    # strftime scan. Bounded by the limit; past years only (never the current year).
    rows = (
        session.query(Article, Source.name)
        .outerjoin(Source, Source.id == Article.source_id)
        .filter(Article.published_at.isnot(None))
        .filter(func.strftime("%m-%d", Article.published_at) == md)
        .filter(func.strftime("%Y", Article.published_at) < str(today.year))
        .order_by(Article.published_at.desc())
        .limit(40)
        .all()
    )
    if len(rows) < 3:  # honest floor — too few for an anniversary lens
        return []
    years = sorted({a.published_at.year for a, _ in rows}, reverse=True)
    ids = [a.id for a, _ in rows]
    return [
        Card(
            type="through_time",
            # The month-day travels as MM-DD and the UI writes it in the reader's language
            # (it read "September 27" in every locale); the years are strings, never
            # thousands-grouped.
            **_fx(
                title=[frame("Through time: this day in past years")],
                summary=[
                    frame(
                        "{n} articles in your corpus were published on {day} in earlier years "
                        "({first}–{last}).",
                        md=("day",), n=len(rows), day=md,
                        first=str(years[-1]), last=str(years[0]),
                    )
                ],
            ),
            bucket="context",
            signal={"metric": "articles_on_this_day", "value": len(rows), "years": years},
            article_ids=ids,
            trigger=_trigger(
                "Articles you collected that were published on today's calendar date in "
                "earlier years — a way to revisit how a day was covered. A calendar "
                "coincidence, never a claim the stories are related.",
                [
                    ("Today", today.isoformat()),
                    ("Matching articles", str(len(rows))),
                    ("Years spanned", f"{years[-1]}–{years[0]}"),
                ],
            ),
            method=(
                "Articles whose publication date falls on today's month-and-day in a prior "
                "year. Counts only, no score."
            ),
            caveat=(
                "Publication dates can be imprecise or missing, and a shared calendar date is "
                "a coincidence, not a connection. Cross-time recall is sacred: this is a lens, "
                "never a reweighting."
            ),
            n=len(rows),
            key=md,
            evidence=_evidence_from_articles(rows),
        )
    ]


# --------------------------------------------------------------------------- #
#  OpenStreetMap tag completeness (0.5 row D, S05-04 S5; Q815 · 1, Q817)       #
# --------------------------------------------------------------------------- #
def osm_tag_completeness(session) -> list[Card]:
    """Analytic 1 as a Home card, one per country the OSM lane holds complete (Q817: «the
    aggregates surface as cards»). The four keys side by side, never blended into one figure.

    LANE-ONLY (``registry.LANE_ONLY_PRODUCERS``): Q823 = a (2026-09-29) lets OSM data leave
    the machine with OSM's credit. A bulletin carries this card with a ``card:osm_tag_completeness``
    attribution signal (the bulletin carrier, row K), so its credit and ODbL line are written
    against exactly the cards the edition shows. A lead report or a card audit has no attribution
    block, so ``run_all_bounded`` skips this card for them unless the caller asks for the lane's
    cards: Home's refresh and the bulletin do.
    """
    from src.osm import completeness

    out: list[Card] = []
    for c in completeness.countries():
        if c.get("status") != "complete":
            continue
        got = completeness.tag_completeness(c["alpha3"])
        n = got.get("n")
        if got.get("status") != "complete" or not n:
            continue
        present = {k["key"]: k["present"] for k in got["keys"]}
        name = c.get("name") or c["alpha3"]
        vintage = (c.get("vintage") or "")[:10] or None
        math_rows = [("Places with metadata", str(n))] + [
            (label, str(present[key]))
            for key, label in (
                ("opening_hours", "Listing opening hours"),
                ("website", "Listing a website"),
                ("email", "Listing an e-mail address"),
                ("phone", "Listing a phone number"),
            )
        ]
        out.append(
            Card(
                type="osm_tag_completeness",
                trigger=_trigger(
                    "You read this country's OpenStreetMap data. This card counts how many of its "
                    "places list four facts a visitor looks for, each on its own.",
                    math_rows,
                ),
                **_fx(
                    title=[frame("OpenStreetMap tag completeness: {country}", country=name)],
                    summary=[
                        frame(
                            "Of {n} places with metadata, {opening_hours} list opening hours, {website} a "
                            "website, {email} an e-mail address and {phone} a phone number.",
                            n=n, **present,
                        )
                    ],
                ),
                bucket="context",
                signal={
                    "metric": "osm_places_with_metadata",
                    "value": n,
                    "country": c["alpha3"],
                    "vintage": vintage,
                    "present": present,
                },
                method=completeness.METHOD,
                caveat=completeness.CAVEAT,
                evidence=[{"title": "World map — OpenStreetMap tag completeness", "url": "/#timemap", "source": None}],
                n=n,
                key=f"osm-completeness-{c['alpha3']}",
            )
        )
    return out


_DEFAULT_PRODUCERS = (
    ("rising_now", rising_now),
    ("framing_split", framing_split),
    ("record_reshaped", record_reshaped),
    ("price_narrative", price_narrative),
    ("stale_data", stale_data),
    ("diet_self_audit", diet_self_audit),
    ("echo_chamber", echo_chamber),
    ("lonely_signal", lonely_signal),
    ("capacity_implausible", capacity_implausible),
    ("emotion_profile", emotion_profile_card),
    ("ip_litigation_pulse", ip_litigation_pulse),
    ("ownership_change", ownership_change),
    ("law_new_text", law_new_text),  # first of the two: at equal rank the card that counts every change leads
    ("law_change", law_change),
    ("model_legislation", model_legislation),
    ("story_lineage", story_lineage),
    ("coverage_advisor", coverage_advisor),
    # Registered last (fail-safe order): the newest producer must never cost
    # the operator the established feed.
    ("weather_corroboration", weather_corroboration),
    ("space_time_convergence", space_time_convergence),
    ("watch_matches", watch_matches),
    ("source_laundering", source_laundering),
    ("recycled_claim", recycled_claim),
    ("headline_body_mismatch", headline_body_mismatch),
    ("manufactured_emergence", manufactured_emergence),
    ("flooded_topic", flooded_topic),
    ("buried_topic", buried_topic),
    ("copypasta", copypasta),
    # Cards batch E (registered last — fail-safe order): a new producer must never
    # cost the operator the established feed if it misbehaves.
    ("severity_alerts", severity_alerts),
    ("disputed_chronology", disputed_chronology),
    ("story_propagation", story_propagation),
    ("supply_chain_ripple", supply_chain_ripple),
    # S6.4 — attention producers (registered last, fail-safe): a heads-up + an anniversary
    # lens. Buckets watch/context; NEVER promoted into an urgent alert (the ruled boundary).
    ("on_the_horizon", on_the_horizon),
    ("through_time", through_time),
    # Supergroups brief S2 (registered last, fail-safe): a theme rising against its
    # own baseline. Bucket watch; NEVER promoted into an urgent alert.
    ("supergroup_rising", supergroup_rising),
    # 0.5 row D (registered last, fail-safe). LANE-ONLY: Home's refresh asks for it and no
    # other caller does, because Q823 keeps OSM-derived figures out of every bulletin.
    ("osm_tag_completeness", osm_tag_completeness),
)


def register_default_producers() -> None:
    """Register the Briefing v0 producers (idempotent).

    FAIL-SAFE BY ORDER (CLAUDE.md: Home must never go blank): the core
    producers register FIRST; the recipe pack is additive and any problem in it
    must never cost the operator the whole briefing.
    """
    from src.briefing.registry import register

    for name, producer in _DEFAULT_PRODUCERS:
        register(name, producer)
    try:
        # Investigation-recipe producers (0.0.8 WP8 / RM-20) -- space-time
        # scenario cards with a one-click /investigate deep-link.
        from src.briefing.recipes import RECIPE_PRODUCERS

        for name, producer in RECIPE_PRODUCERS:
            register(name, producer)
    except Exception as exc:  # noqa: BLE001 - additive pack must not kill the core feed
        import logging

        log_failure(logging.getLogger(__name__), "recipe producers failed to register; core briefing continues", exc, level=logging.WARNING)
