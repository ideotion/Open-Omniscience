"""
Source & article quality diagnostic — a TEMPORARY, removable EXPORT-ONLY triage bundle.

The live corpus contains items that are NOT articles (paywall stubs, nav/index pages, consent
walls, or one nav element like "Share Now" repeated with little text between). This produces the
evidence an external analyst needs to decide, PER SOURCE, whether to EXCLUDE it (a bad source),
OPTIMIZE the extractor (a real article the scraper mangled), or KEEP it (a genuine edge). It
detects non-articles THREE independent ways whose blind spots don't overlap — per-article
keyword-stat outliers (Layer A), a text sample from three independent selectors (Layer B), and
per-source keyword fingerprints (Layer C) — then hands the analyst a text sample + fingerprints.

BINDING honesty + safety (mirrors src/ai_layer/triage.py's EXPORT-ONLY precedent):
  * READ-ONLY. No writes to ANY table (never the trusted keyword index). No network. EXPORT-ONLY.
  * NO COMPOSITE SCORE anywhere. Every flag carries its raw value + the cohort baseline + n. Flags
    are DEDUCED candidates, never verdicts.
  * COUNT-ONLY over the whole corpus; Article.content is decrypted ONLY for the bounded text heads
    of the SAMPLED articles (the SQLCipher codec column-order trap: content sits before word_count
    in column order, so a per-row read of a late column drags content — we read the small columns
    in ONE pass, like article_length_report, and pull content only for the ≤N sampled ids).
  * ROBUST statistics only (median + MAD + percentiles) — keyword distributions are heavy-tailed,
    so mean/σ would lie. A cohort below a floor gets NO baseline, said honestly.
  * The pure core takes ``generated_at`` injected (never calls datetime.now itself) so it is
    deterministic and testable; the endpoint stamps the time.

The three-way design's POINT is the non-overlapping blind spots: a stats selector only finds what
its stats measure, so a fake with normal stats is invisible to it — the random control catches
those. The README spells out the recall-gap analysis this enables.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import contextlib
import io
import itertools
import json
import logging
import random
import re
import zipfile
from array import array
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import IO, Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from src.analytics import queries as q
from src.analytics.link_reading import as_before
from src.analytics.managed import UNSEGMENTED
from src.analytics.quarantine_scope import not_counted
from src.catalog.provenance import HAZARD, LAW, NEWSLETTER, STATISTICS, WIKIPEDIA, provenance_of
from src.database.derived_views import KeywordMentionRead
from src.database.feed_key import shown_feed_key
from src.database.models import Article, ArticleLink, Source
from src.database.outlet import OutletMap
from src.ingest.email import NEWSLETTER_SOURCE_DOMAINS
from src.ingest.non_article import classify_index_page as _classify_index_page

# Provenance classes a keyword-RATIO audit cannot meaningfully judge (F4, 2026-08-03). These are
# not scrapes: a hazard record is a provider's own event line, a law document is a statute, a wiki
# page is an encyclopedia article, a newsletter is an email. Their ratios are legitimately unlike
# journalism, so measuring them against a news cohort describes the channel, not the extraction.
# Reused from PROVENANCE_CLASSES rather than re-listed, so a new class must be triaged here.
# `cited` and `web` are deliberately absent -- both ARE scraped web articles.
_AUDIT_EXEMPT_CLASSES = frozenset({HAZARD, LAW, WIKIPEDIA, NEWSLETTER, STATISTICS})

SCHEMA = "oo-source-quality-2"  # v2: unsegmented languages are NOT-ASSESSED (all 4 metrics N/A)

# --- Tunables (all disclosed in the manifest; propose, never auto-apply) ------------------- #
DEFAULT_SEED = 20260713          # fixed so the random-per-source control is reproducible
COHORT_FLOOR = 30                # a cohort below this n gets no baseline (said honestly)
TAIL_HIGH_P = 90                 # a value >= cohort p90 is a high-tail outlier
TAIL_LOW_P = 10                  # a value <= cohort p10 is a low-tail outlier
TEXT_HEAD_CHARS = 1500           # bounded content head for a sampled article
OUTLIER_CAP_PER_DIM_PER_SOURCE = 3   # so a noisy source can't flood the sample
FINGERPRINT_CAP_PER_SOURCE = 3
TOP_KEYWORDS = 12                # the per-source fingerprint size
# A source's fingerprint is computed over at most this many of its articles (seeded sample). Keeps
# the corpus_keywords IN(...) clause safely under SQLite's variable limit (999 on some SQLCipher
# builds); a top-12 furniture fingerprint is stable over a sample of this size. Disclosed per source.
FINGERPRINT_SAMPLE_CAP = 800
_IN_CHUNK = 800                  # chunk size for id IN(...) queries (stay under the 999-var floor)
# A keyword is "furniture" (cross-source ubiquitous) if it tops this fraction of sources...
FURNITURE_UBIQUITY_FRAC = 0.30
FURNITURE_MIN_SOURCES = 5        # ...but never below this absolute count (small corpus guard).
FURNITURE_SHARE_THRESHOLD = 0.34  # a source is flagged if >= this share of its top-12 is furniture
# The metadata-only pre-label thresholds, named ONCE so `_pre_label` and the `cheap_signal`
# selector cannot drift apart (F3, 2026-08-03 — the selector exists precisely because these two
# signals out-measured the expensive machinery, so a selector picking on a different bar than the
# label reports would make the enrichment figure meaningless).
_HIGH_LINK_DENSITY = 0.05        # external links per word
_VERY_SHORT_WORDS = 40
CHEAP_SIGNAL_CAP_PER_SOURCE = 3  # so one link-heavy source cannot flood the sample
# Selectors that pick articles BY the pre-label signals. Their hit rate against a pre-label
# proxy is circular, so `selector_enrichment` publishes the rate and refuses the ratio.
_SELF_SELECTING_ON_PRE_LABEL = frozenset({"cheap_signal"})

# The 4 count-only dimensions and which tail is the suspicious one (for the "Share Now" pathology).
# high mention_density + low type_token + high single_kw_dominance TOGETHER = furniture repetition.
_METRICS = ("mention_density", "type_token", "vocab_sparsity", "single_kw_dominance")

# Cheap boilerplate phrases for the heuristic PRE-LABEL (a hint for the analyst, never a verdict).
_BOILERPLATE_PHRASES = (
    "subscribe to continue", "subscribe now", "enable javascript", "please enable",
    "page not found", "404 not found", "error 404", "access denied", "sign in to", "log in to", "create an account",
    "accept all cookies", "cookie policy", "we use cookies", "consent", "share now", "read more",
    "continue reading", "you have reached your", "for full access", "register to read",
    # Paywall walls in the languages the 8-instance field test (2026-11-14, report 5.1) found them
    # in, English-only until then: Amedia's Norwegian "Allerede abonnent?" on 56 sources, the
    # Finnish "Vain tilaajille" on 20. The others are the same "for subscribers only" wall in the
    # app's other catalogue languages; the short "already a subscriber" forms are left out, because
    # ordinary prose says them too. Every phrase is matched as whole words.
    "allerede abonnent", "kun for abonnenter",                          # no / da
    "endast för prenumeranter",                                         # sv
    "vain tilaajille",                                                  # fi
    "nur für abonnenten",                                               # de
    "réservé aux abonnés",                                              # fr
    "solo para suscriptores",                                           # es
    "riservato agli abbonati",                                          # it
    "exclusivo para assinantes",                                        # pt
    "alleen voor abonnees",                                             # nl
)


def _base_lang(lang: str | None) -> str:
    # "zh_TW" and " zh" are the same language as "zh-TW" (the shape normalize_lang reads too).
    return ((lang or "").strip().replace("_", "-").split("-")[0].lower()) or "unknown"


def _cohort_lang(stated: str | None, deduced: str | None) -> str | None:
    """The language an article is judged with: the one its page or source STATED, else the one the
    offline detector deduced at indexing (``Article.detected_language``), else none. Field report
    2026-11-14 (row 66) counted 7,016 articles in the "unknown" cohort, where only the stated tag was
    read and a language the detector had deduced was never used."""
    return (stated or "").strip() or (deduced or "").strip() or None


def _chunks(seq: list[int], n: int = _IN_CHUNK):
    for i in range(0, len(seq), n):
        yield seq[i : i + n]


# --------------------------------------------------------------------------- #
# Layer A — per-article count-only keyword-stat metrics + robust cohort baselines
# --------------------------------------------------------------------------- #

@dataclass
class ArticleStat:
    article_id: int
    source_id: int | None
    language: str
    word_count: int | None
    total_mentions: int
    distinct_keywords: int
    max_single_kw: int
    unsegmented: bool
    metrics: dict[str, float | None] = field(default_factory=dict)
    # The stored URL, read in the SAME row as word_count/language/source_id, so it costs no
    # extra I/O. Optional (defaulted) so every existing constructor stays valid; it exists so
    # the report can count listing-shaped URLs per source without a second corpus scan.
    url: str | None = None


def compute_metrics(
    *, word_count: int | None, total_mentions: int, distinct_keywords: int, max_single_kw: int,
    unsegmented: bool,
) -> dict[str, float | None]:
    """The 4 count-only ratios, or ``None`` where they cannot be trusted — never a fabricated 0.

    For an UNSEGMENTED language (zh/ja/th) ALL FOUR are ``None``: word_count is meaningless
    (``len(text.split())``), AND — the v2 correction — keyword extraction itself is degenerate
    without a segmenter (few/giant tokens), so type_token and single_kw_dominance are unreliable
    too. So an unsegmented article has no assessable metric and is never an outlier; its LANGUAGE
    is flagged as not-assessed instead. (v1 marked only the two word_count metrics N/A, which let
    the whole unsegmented cohort read as 100% flagged.)"""
    if unsegmented:
        return dict.fromkeys(_METRICS, None)

    def _ratio(num: float, den: float | None) -> float | None:
        if den is None or den <= 0:
            return None
        return round(num / den, 5)

    return {
        "mention_density": _ratio(total_mentions, word_count),      # mentions per word (furniture ↑)
        "type_token": _ratio(distinct_keywords, total_mentions),    # distinct/total (repetition ↓)
        "vocab_sparsity": _ratio(distinct_keywords, word_count),    # distinct per word
        "single_kw_dominance": _ratio(max_single_kw, total_mentions),  # one keyword's share (↑)
    }


def audited_source_ids(sources: Mapping[int, Any]) -> tuple[set[int], dict[str, int]]:
    """Split sources into the ones a keyword-ratio audit can meaningfully judge, and the ones
    it cannot. Returns ``(audited_ids, excluded_counts_by_class)``.

    F4, 2026-08-03. The 100%-outlier-rate cohort in both field exports was led by the app's
    OWN synthetic sources: 194 articles from ``hazard.usgs.local`` (a hazard "article" is
    "M 5.0 - Kermadec Islands region" -- word_count None, language unknown), plus the
    ``law.*.local`` documents. Nothing here is a scrape at all, so "does this source's
    extraction look valid?" is not a question the ratios can answer about them.

    The cost was never a wrong verdict -- those sources carry ZERO pathological articles, so
    nothing would have auto-demoted them, and this fix does not change any status. The cost is
    that 194 non-prose records sat inside the ``unknown`` language cohort (n=3,698) shaping
    everyone ELSE's p10/p90 baseline, and that the report described them as pathological-looking
    sources.

    The exemption is BY PROVENANCE CLASS -- an asserted fact about the ingest channel -- never
    by "looks unusual". A legitimately terse real news source stays fully audited, which is the
    property that keeps this from becoming a way to excuse bad scrapes.
    """
    audited: set[int] = set()
    excluded: dict[str, int] = {}
    for sid, src in sources.items():
        cls = provenance_of(src.domain if src else None, src.source_type if src else None)
        if cls in _AUDIT_EXEMPT_CLASSES:
            excluded[cls] = excluded.get(cls, 0) + 1
        else:
            audited.add(int(sid))
    return audited, excluded


class ScanPaused(Exception):
    """The whole-corpus scan gave up because the machine asked it to (S5.2).

    A TYPED exception, not a bare return, for one reason: a caller must never be able to
    read a partial scan as a complete one. Nothing is stamped from a paused scan -- the
    job records ``paused`` and the candidates keep whatever status they already had, which
    for a never-judged one is ``unqualified`` and is the truth.
    """


# How often the cooperative pause callback is consulted, in rows. The memory guard polls
# only BETWEEN batches, so a whole-corpus scan inside a batch was unguarded -- and it is
# the single largest transient in a qualification pass. Rate-limited because the callback
# reads /proc; the check itself is what must not be rate-limited away entirely (a pause an
# operator is waiting on should not take a second scan to arrive).
_PAUSE_CHECK_EVERY = 5_000


def collect_article_stats(
    session: Session, *, audited_ids: set[int] | None = None,
    source_ids: set[int] | None = None,
    should_pause: Callable[[], bool] | None = None,
    since: datetime | None = None,
    recent_limit: int | None = None,
    per_source_recent: int | None = None,
) -> list[ArticleStat]:
    """Whole-corpus, COUNT-ONLY. One pass over the small article columns (word_count, language,
    source_id — the article_length_report pattern; the codec decrypts each page once, the
    documented diagnostic cost) joined in Python with per-article keyword aggregates from the
    mention tables (SUM(count), COUNT distinct keywords, MAX(count)) — Article.content is NEVER
    read here.

    QUARANTINED ARTICLES ARE EXCLUDED (F4, 2026-08-03). The article gate and the source gate
    were two independent passes over the same articles, and this one applied no quarantine
    filter at all -- so an article the article gate had already condemned as a non-article
    still counted toward its SOURCE's verdict, and toward the cohort baseline every other
    source is judged against. ``_query_articles`` has always applied this filter; the auditor
    simply never did.

    ``audited_ids``, when given, restricts the pass to sources a ratio audit can judge (see
    ``audited_source_ids``). ``None`` keeps every source, so a caller that has not resolved
    provenance still gets the old behaviour rather than an empty report. It filters in PYTHON,
    after every row is fetched, which is right for a report that wants the whole corpus read
    once and is useless for bounding COST.

    ``source_ids`` (S5.1) is the different thing: a SQL-scoped pass, for a caller that wants
    only a handful of sources judged against a cohort someone else already computed. It scopes
    BOTH queries -- the article pass on the indexed ``source_id``, and the mention aggregate by
    the resulting article ids in chunks. Scoping only the article pass would leave the mention
    GROUP BY reading every mention in the corpus, which is where the time actually goes. The
    two paths are deliberately separate rather than one generalised query: the unscoped one is
    byte-identical to what it has always been, so a report cannot change because a job needed
    a cheaper scan.

    ``should_pause`` (S5.2) is consulted every ``_PAUSE_CHECK_EVERY`` rows of BOTH loops and
    raises :class:`ScanPaused`. The raise is ours, not the callback's, so a caller cannot
    accidentally provide a "pause" that returns a partial list.

    ``since`` (RC06, 2026-09-15) bounds the pass to articles INGESTED on or after that
    instant -- the recency window the re-verification reads. It filters on
    ``Article.created_at``, deliberately, and not on ``published_at``: the question a
    re-check asks is whether THIS INSTALL'S EXTRACTION of a source still works, so the axis
    is when we fetched and parsed the page, not when the publisher dated it. ``created_at``
    is also always set, where ``published_at`` is frequently NULL -- and an article silently
    dropped from a window for having no publication date would shrink the very population
    the window is supposed to measure. ``None`` is the whole history, byte-identical to
    before this parameter existed.

    ``recent_limit`` (FD03 option b, 2026-09-29) bounds the pass to the N most recently
    STORED articles (highest ids), and takes the scoped path for the mention aggregate, so
    its memory is set by N and not by the size of the corpus. It exists for the one caller
    that needs a cohort BASELINE on a machine the floor forbids a whole-corpus scan
    (``source_audit.frozen_cohort(sample_articles=...)``): a percentile over the newest
    20,000 articles is a baseline, and the whole history was never needed for one. ``None``
    is byte-identical to before.

    ``per_source_recent`` (2026-09-30, the adaptive-budget follow-up to R93) bounds a SCOPED
    pass to each source's N newest stored articles. It exists for the candidates' own read:
    one long-lived source can hold hundreds of thousands of articles, and a pass that judges
    many candidates at once would materialise them all. Only meaningful with ``source_ids``
    (without a scope it is ignored: there is no per-source read to bound). ``None`` is
    byte-identical to before.
    """
    if source_ids is not None and not source_ids:
        return []  # an empty scope is an empty answer, never the whole corpus
    if per_source_recent is not None and per_source_recent <= 0:
        return []  # a history of nothing is nothing, never the whole history
    if recent_limit is not None and recent_limit <= 0:
        return []  # a sample of nothing is nothing, never the whole corpus
    scope: list[int] | None = sorted(source_ids) if source_ids else None

    seen = 0

    def _tick() -> None:
        nonlocal seen
        seen += 1
        if should_pause is not None and seen % _PAUSE_CHECK_EVERY == 0 and should_pause():
            raise ScanPaused(f"paused after {seen} rows")

    # The article pass first when scoped: its ids are what bound the mention aggregate.
    art_q = session.query(
        Article.id, Article.word_count, Article.language, Article.source_id, Article.url,
        Article.detected_language,
    ).filter(not_counted(Article.id))
    if since is not None:
        art_q = art_q.filter(Article.created_at >= since)
    if scope is not None:
        art_q = art_q.filter(Article.source_id.in_(scope))
    if recent_limit is not None:
        art_q = art_q.order_by(Article.id.desc()).limit(int(recent_limit))
    art_rows: list[Any] | None
    if scope is not None and per_source_recent is not None:
        # One bounded query per candidate (there are a handful per pass), newest first: each
        # is an indexed source_id range read, and none can return more than the cap.
        art_rows = []
        for sid_ in scope:
            if should_pause is not None and should_pause():
                raise ScanPaused(f"paused before the read of source {sid_}")
            art_rows.extend(
                art_q.filter(Article.source_id == sid_)
                .order_by(Article.id.desc())
                .limit(int(per_source_recent))
            )
    else:
        art_rows = list(art_q) if (scope is not None or recent_limit is not None) else None

    # per-article keyword aggregates (one indexed group-by over keyword_mentions; no content).
    agg: dict[int, tuple[int, int, int]] = {}
    if art_rows is not None:
        aids = [int(r[0]) for r in art_rows]
        for chunk in _chunks(aids):
            for aid, total, distinct, mx in (
                session.query(
                    KeywordMentionRead.article_id,
                    func.coalesce(func.sum(KeywordMentionRead.count), 0),
                    func.count(),
                    func.coalesce(func.max(KeywordMentionRead.count), 0),
                )
                .filter(KeywordMentionRead.article_id.in_(chunk))
                .group_by(KeywordMentionRead.article_id)
            ):
                agg[int(aid)] = (int(total or 0), int(distinct or 0), int(mx or 0))
                _tick()
    else:
        for aid, total, distinct, mx in (
            session.query(
                KeywordMentionRead.article_id,
                func.coalesce(func.sum(KeywordMentionRead.count), 0),
                func.count(),
                func.coalesce(func.max(KeywordMentionRead.count), 0),
            ).group_by(KeywordMentionRead.article_id)
        ):
            agg[int(aid)] = (int(total or 0), int(distinct or 0), int(mx or 0))
            _tick()

    stats: list[ArticleStat] = []
    for aid, wc, lang, sid, url, deduced in (art_rows if art_rows is not None else art_q):
        _tick()
        if audited_ids is not None and (sid is None or int(sid) not in audited_ids):
            continue
        stats.append(_article_stat(aid, wc, lang, sid, url, deduced, agg.get(int(aid), (0, 0, 0))))
    return stats


def _article_stat(
    aid: Any, wc: Any, lang: str | None, sid: Any, url: str | None, deduced: str | None,
    counts: tuple[int, int, int],
) -> ArticleStat:
    """One article's stat from its row and its keyword counts ``(total, distinct, max)``. The one place it is
    built, so the list (:func:`collect_article_stats`) and the stream (:func:`iter_article_stats`) cannot differ."""
    total, distinct, mx = counts
    base = _base_lang(_cohort_lang(lang, deduced))
    unseg = base in UNSEGMENTED
    return ArticleStat(
        article_id=int(aid),
        source_id=int(sid) if sid is not None else None,
        language=base,
        word_count=int(wc) if wc is not None else None,
        total_mentions=total,
        distinct_keywords=distinct,
        max_single_kw=mx,
        unsegmented=unseg,
        url=url,
        metrics=compute_metrics(
            word_count=int(wc) if wc is not None else None,
            total_mentions=total, distinct_keywords=distinct, max_single_kw=mx,
            unsegmented=unseg,
        ),
    )


# Rows per read of a streamed whole-corpus pass (row 786). Also the length of the id list of the
# keyword and link counts read for those rows, so it stays under SQLite's 999-variable floor.
_STREAM_ROWS = _IN_CHUNK


def _pages(query: Any, size: int = _STREAM_ROWS, *, key: Any = None) -> Iterator[list[Any]]:
    """The rows of ``query``, ``size`` at a time, without holding the result set.

    An ORM query iterated plainly fetches EVERY row before it hands over the first. Two ways round it:

    * ``key`` (the id column, the query's first): :func:`src.database.query.keyset_scan`, one short
      statement per page in id order, so no read stays open across the pass (a checkpoint can pass
      between pages). For a statement that already came back in id order: a scan of ``articles`` that
      reads columns no index holds walks the table, which is id order.
    * no ``key``: the same statement, streamed with ``yield_per``. For a statement whose order is the
      planner's and matters (the per-source id lists, read through whichever index covers them): the
      statement and its order are untouched. It stays open while its rows are read, as long as its
      fetch took before."""
    if key is not None:
        from src.database.query import keyset_scan

        rows = keyset_scan(query, key, chunk=size)
    else:
        rows = iter(query.yield_per(size))
    try:
        while True:
            page = list(itertools.islice(rows, size))
            if not page:
                return
            yield page
    finally:
        close = getattr(rows, "close", None)
        if close is not None:
            close()  # a pass that stops part way gives its cursor back


def iter_article_stats(
    session: Session, *, audited_ids: set[int] | None = None,
    check: Callable[[], None] | None = None,
) -> Iterator[ArticleStat]:
    """The unscoped :func:`collect_article_stats` as a STREAM: the same articles, in the same order, with the
    same values, one at a time (row 786).

    WHY. The list form holds, for every article of the corpus at once, the fetched row, a keyword-count
    entry and an ``ArticleStat`` with its metrics dict: measured on a synthetic plaintext store, about
    3 KB of Python objects per article for the export that used it (181 MB at 60,000 articles), which
    on a machine of 1 to 2.5 GB is the whole machine at a few hundred thousand articles. Here the
    articles are read ``_STREAM_ROWS`` at a time in id order (the order the one statement gave: it reads
    columns no index holds, so it walked the table), and the keyword counts are read for those rows only
    (the scoped path's statement, through the covering index), so what is held is one page of rows
    whatever the corpus holds. Like the list form's two statements, the pages are separate reads: an
    article stored or re-indexed during the pass is seen in whichever state its page found.

    ``check`` is called once per read; it stops the pass by raising (the export passes the app's
    memory stop). Quarantined, not yet screened and being-deleted articles are left out, and
    ``audited_ids`` filters, exactly as in the list form."""
    art_q = session.query(
        Article.id, Article.word_count, Article.language, Article.source_id, Article.url,
        Article.detected_language,
    ).filter(not_counted(Article.id))
    for page in _pages(art_q, key=Article.id):
        if check is not None:
            check()
        if audited_ids is not None:
            page = [r for r in page if r[3] is not None and int(r[3]) in audited_ids]
        if not page:
            continue
        agg: dict[int, tuple[int, int, int]] = {}
        for aid, total, distinct, mx in (
            session.query(
                KeywordMentionRead.article_id,
                func.coalesce(func.sum(KeywordMentionRead.count), 0),
                func.count(),
                func.coalesce(func.max(KeywordMentionRead.count), 0),
            )
            .filter(KeywordMentionRead.article_id.in_([int(r[0]) for r in page]))
            .group_by(KeywordMentionRead.article_id)
        ):
            agg[int(aid)] = (int(total or 0), int(distinct or 0), int(mx or 0))
        for aid, wc, lang, sid, url, deduced in page:
            yield _article_stat(aid, wc, lang, sid, url, deduced, agg.get(int(aid), (0, 0, 0)))


_NO_INT = -(2 ** 62)  # stands for None in an integer column of _StatColumns (no id or count is this value)


class _StatColumns:
    """Every audited article's stat, held as flat arrays: 52 bytes an article, where a list of
    ``ArticleStat`` holds about 1.3 KB (row 786).

    The export needs every article's ratios more than once (the language baselines, then the flags
    against them, then each source's distributions), and the percentiles are exact, so the values
    cannot be thrown away after one read. What is kept is what the ratios are MADE from (word count
    and the three keyword counts): ``compute_metrics`` makes the same ratios from them each time
    they are asked for, so nothing read from here can differ from the list it replaces. The URL is not kept
    (its one use, the listing-shape tally, is taken while the pass runs): a stat read back has ``url=None``.

    STILL GROWS WITH THE CORPUS, by these 52 bytes an article plus 8 for the per-source index: about
    22 MB at 364,000 articles, held for the whole export. Exact medians need every value. On top of it,
    for a time: ``build_baselines`` holds the four ratios of every article as doubles (32 bytes an
    article, all cohorts together, until the baselines are made), and ``robust_stats`` sorts one
    metric of one cohort at a time into a list and a list of deviations, about 80 bytes a value (some
    30 MB while the largest cohort is 364,000 articles). A flat memory would need the values on a
    drive, which this export does not use."""

    def __init__(self) -> None:
        self._aid = array("q")
        self._sid = array("q")
        self._wc = array("q")
        self._total = array("q")
        self._distinct = array("q")
        self._max = array("q")
        self._lang = array("I")
        self._langs: list[str] = []
        self._lang_no: dict[str, int] = {}
        self._of_source: dict[int, array[int]] = {}

    def __len__(self) -> int:
        return len(self._aid)

    def append(self, s: ArticleStat) -> None:
        no = self._lang_no.get(s.language)
        if no is None:
            no = self._lang_no[s.language] = len(self._langs)
            self._langs.append(s.language)
        if s.source_id is not None:
            self._of_source.setdefault(s.source_id, array("q")).append(len(self._aid))
        self._aid.append(s.article_id)
        self._sid.append(_NO_INT if s.source_id is None else s.source_id)
        self._wc.append(_NO_INT if s.word_count is None else s.word_count)
        self._total.append(s.total_mentions)
        self._distinct.append(s.distinct_keywords)
        self._max.append(s.max_single_kw)
        self._lang.append(no)

    def _metrics(self, i: int) -> dict[str, float | None]:
        lang = self._langs[self._lang[i]]
        wc = self._wc[i]
        return compute_metrics(
            word_count=None if wc == _NO_INT else wc, total_mentions=self._total[i],
            distinct_keywords=self._distinct[i], max_single_kw=self._max[i],
            unsegmented=lang in UNSEGMENTED,
        )

    def __iter__(self) -> Iterator[ArticleStat]:
        for i in range(len(self._aid)):
            lang = self._langs[self._lang[i]]
            sid, wc = self._sid[i], self._wc[i]
            yield ArticleStat(
                article_id=self._aid[i], source_id=None if sid == _NO_INT else sid, language=lang,
                word_count=None if wc == _NO_INT else wc, total_mentions=self._total[i],
                distinct_keywords=self._distinct[i], max_single_kw=self._max[i],
                unsegmented=lang in UNSEGMENTED, metrics=self._metrics(i),
            )

    def source_distributions(self, source_id: int) -> dict:
        """``source_metric_distributions`` for one source: the same four ``robust_stats``, from the columns
        (``robust_stats`` drops a not-applicable value itself, so leaving it out here changes nothing).
        ``{}`` for a source with no audited article, as a source absent from that function's result reads."""
        rows = self._of_source.get(source_id)
        if rows is None:
            return {}
        values = {m: array("d") for m in _METRICS}
        for i in rows:
            for m, v in self._metrics(i).items():
                if v is not None:
                    values[m].append(v)
        return {m: robust_stats(values[m]) for m in _METRICS}


def collect_article_columns(
    session: Session, *, should_pause: Callable[[], bool] | None = None,
) -> _StatColumns:
    """The unscoped :func:`collect_article_stats` held as :class:`_StatColumns` (row 1115).

    WHY. The qualification cohort (``source_audit.frozen_cohort``) read the whole corpus as a list of
    ``ArticleStat``, about 640 bytes an article with its metrics dict, URL and row: some 1.2 GB at the
    1.88 M articles of the 2026-12-16 field diagnostics, on a machine of 1 to 4.8 GB that was killed
    out of memory. Here the articles are streamed (:func:`iter_article_stats`) and kept as 52 bytes
    an article, and the keyword counts are read a page at a time rather than as one dict for the
    whole corpus. Read back, every stat is the one the list held, in the same order, except
    ``url`` (``None``), which no cohort statistic reads.

    WHOLE HISTORY ONLY. A ``since`` window is not offered: the list form's windowed statement is
    answered through ``idx_article_created_at``, so its rows come in ``created_at`` order, and a
    stream in id order could break a per-source language tie the other way (read B on #2717,
    reproduced on a store whose ``created_at`` does not rise with id, as a merged backup leaves it).

    ``should_pause`` keeps the list form's contract: consulted every ``_PAUSE_CHECK_EVERY``
    articles, and :class:`ScanPaused` is raised here, never a partial result returned."""
    out = _StatColumns()
    for seen, st in enumerate(iter_article_stats(session), start=1):
        if should_pause is not None and seen % _PAUSE_CHECK_EVERY == 0 and should_pause():
            raise ScanPaused(f"paused after {seen} rows")
        out.append(st)
    return out


def robust_stats(values: Sequence[float | None]) -> dict:
    """Median + MAD + p10/p50/p90/p99 + n over the non-None values. Robust (heavy-tailed
    distributions) — never mean/σ. Empty -> honest zeros with n=0."""
    vals = sorted(v for v in values if v is not None)
    n = len(vals)
    if n == 0:
        return {"n": 0, "median": None, "mad": None, "p10": None, "p50": None, "p90": None, "p99": None}

    def _pct(p: float) -> float:
        k = max(0, min(n - 1, int(round((p / 100.0) * (n - 1)))))
        return round(vals[k], 5)

    median = _pct(50)
    devs = sorted(abs(v - median) for v in vals)
    mad = round(devs[len(devs) // 2] if len(devs) % 2 else (devs[len(devs) // 2 - 1] + devs[len(devs) // 2]) / 2.0, 5)
    return {"n": n, "median": median, "mad": mad, "p10": _pct(10), "p50": median, "p90": _pct(90), "p99": _pct(99)}


def pathology_rate_by_source(
    outliers: Sequence[dict], source_to_articles: Mapping[int, Sequence[int]],
) -> dict[int, float]:
    """Per source, the fraction of its articles carrying the furniture-repetition conjunction.

    The export emitted only the per-ARTICLE boolean, so the quantity the admission gate
    actually decides on could not be read off the report at all -- you could see that 24
    articles were pathological without being able to see whether any SOURCE was anywhere
    near the floor that would disqualify it. This is that distribution.

    A source with no pathological article is included at 0.0 on purpose: the shape of the
    distribution is the finding, and dropping the zeros would make a corpus where nothing
    is wrong look identical to one that was never measured.
    """
    counts: dict[int, int] = {}
    for rec in outliers:
        if rec["pathology_furniture_repetition"] and rec["source_id"] is not None:
            sid = int(rec["source_id"])
            counts[sid] = counts.get(sid, 0) + 1
    return {
        sid: round(counts.get(sid, 0) / len(ids), 6)
        for sid, ids in source_to_articles.items() if ids
    }


def build_observed(
    *, cross_df: dict[str, int], furniture_ubiquity_cut: int, outliers: Sequence[dict],
    source_to_articles: Mapping[int, Sequence[int]], n_sources_with_fingerprint: int = 0, unit: str = "sources",
) -> dict:
    """The range each threshold was meant to cut, printed beside the threshold.

    Pure and injected-input only, so it is testable without a corpus. Every entry answers
    one question a reader of the old report could not answer: is this threshold reachable
    by anything in this corpus at all?
    """
    df_values = sorted(cross_df.values())
    df_stats = robust_stats([float(v) for v in df_values])
    df_max = float(df_values[-1]) if df_values else 0.0

    rates = pathology_rate_by_source(outliers, source_to_articles)
    rate_values = sorted(rates.values())
    rate_stats = robust_stats(rate_values)
    rate_max = rate_values[-1] if rate_values else 0.0
    worst = sorted(rates.items(), key=lambda kv: (-kv[1], kv[0]))[:10]

    return {
        "cross_source_df": {
            "max": df_max, "p90": df_stats["p90"], "p99": df_stats["p99"],
            "n_terms": df_stats["n"],
            "unit": unit,  # what df, the threshold and n_sources_with_fingerprint count: "outlets" or source rows
            "threshold": furniture_ubiquity_cut,
            "reachable": bool(df_values) and df_max >= furniture_ubiquity_cut,
            # WHY it was unreachable, which `reachable: false` alone cannot say. DF counts the
            # sources whose top-12 holds a term, so it can never exceed the number of sources
            # that HAVE a top-12 -- while the cut is a fraction of every AUDITED source, empty
            # fingerprints included. When the keyword index is sparse those two populations
            # diverge and the cut sits above the maximum the corpus could produce whatever the
            # data said. On the 2026-08-11 export: 241 fingerprinted against a cut of 667, so
            # `reachable: false` was a fact about the denominator, not about the terms.
            "n_sources_with_fingerprint": n_sources_with_fingerprint,
            "max_attainable": n_sources_with_fingerprint,
            "unreachable_by_construction": (
                n_sources_with_fingerprint > 0
                and furniture_ubiquity_cut > n_sources_with_fingerprint
            ),
            "source_flag": "retired",
            "note": (
                "the DF-ubiquity SOURCE FLAG is RETIRED (2026-08-03): it cannot discriminate at "
                "this corpus shape. The cut sat above every observation in both field exports, "
                "and lowering it does not find more broken sources -- at a cut of 20-25 the "
                "'furniture' set becomes world/data/public/state/government/media, i.e. ordinary "
                "journalism, because DF-ubiquity cannot separate publishing furniture from "
                "generic content words. The DF numbers below are still real evidence an analyst "
                "can read; what is withdrawn is the verdict drawn from them. `reachable` says "
                "whether the cut was inside the observed range at all -- and when "
                "`unreachable_by_construction` is true it was not even inside the range the "
                "corpus COULD produce, because the cut is a fraction of every audited source "
                "while DF can only be drawn from the ones carrying a fingerprint. Read "
                "`max_attainable` before reading anything into a zero here."
            ),
        },
        "pathology_rate_per_source": {
            "max": rate_max, "p90": rate_stats["p90"], "p99": rate_stats["p99"],
            "n_sources": rate_stats["n"],
            "worst_sources": [{"source_id": sid, "pathology_rate": v} for sid, v in worst if v > 0],
            "note": (
                "the per-source fraction of articles with the furniture-repetition conjunction. "
                "This is the ONLY quantity that can disqualify a source, so its observed range "
                "against the audit's absolute floor is what says whether the admission gate can "
                "act on this corpus at all. Zeros are included -- an all-zero distribution is a "
                "finding, not an absence of data."
            ),
        },
    }


def build_baselines(stats: Iterable[ArticleStat], *, floor: int = COHORT_FLOOR) -> dict:
    """Robust baselines per LANGUAGE cohort (the primary cohort — word_count's meaning and the
    keyword-stat shape vary by script/language). The finer ``[, source_type]`` cohort is optional
    and not split here (the corpus thins out fast); source_type rides per_source_summary instead.
    Each metric's baseline is over the cohort's non-None values; a cohort with n < floor is marked
    ``insufficient`` (no baseline, said honestly). Returns ``{language: {metric: robust_stats}}``."""
    # doubles in arrays (8 bytes a value, where a list of floats holds 32): the same values, row 786
    by_cohort: dict[str, dict[str, array[float]]] = {}
    for s in stats:
        key = s.language
        c = by_cohort.setdefault(key, {m: array("d") for m in _METRICS})
        for m in _METRICS:
            v = s.metrics.get(m)
            if v is not None:
                c[m].append(v)
    out: dict[str, dict] = {}
    for key, metrics in by_cohort.items():
        cohort: dict[str, Any] = {"cohort": key}
        for m in _METRICS:
            rs = robust_stats(metrics[m])
            rs["insufficient"] = rs["n"] < floor
            cohort[m] = rs
        out[key] = cohort
    return out


def flag_outliers(
    stats: Iterable[ArticleStat], baselines: dict, *, floor: int = COHORT_FLOOR,
) -> list[dict]:
    """One record per REALLY-flagged article: the dimension(s) whose value sits in its cohort's
    tail, each with value + baseline (median/p10/p90/p99/mad) + n + direction. An article is
    emitted ONLY when it has a real flagged dimension — an article whose metrics are all
    not-applicable (an unsegmented-language article, all four None) produces NO record, so it is
    never counted as "flagged" (the v1 defect: N/A-only records were counted as flags, inflating
    every unsegmented cohort to 100%). The not-applicable status is reported at the LANGUAGE level
    (per_language_health), not per article. The "Share Now ×30" pathology (high mention_density +
    low type_token + high single_kw_dominance) is labelled when all three fire together. No score."""
    return list(iter_outliers(stats, baselines, floor=floor))


def iter_outliers(
    stats: Iterable[ArticleStat], baselines: dict, *, floor: int = COHORT_FLOOR,
) -> Iterator[dict]:
    """:func:`flag_outliers`, one record at a time, in the same order. A record is about 1.5 KB of dicts and
    two articles in five get one (a tail of at least one of four ratios), so the export writes each as it
    comes and keeps tallies, never the list (row 786)."""
    for s in stats:
        base = baselines.get(s.language)
        if base is None:
            continue
        flagged: list[dict] = []
        dirs: dict[str, str] = {}
        for m in _METRICS:
            v = s.metrics.get(m)
            if v is None:  # not assessable (0-denominator, or an unsegmented language -> all None)
                continue
            bl = base[m]
            if bl["insufficient"] or bl["p90"] is None:
                continue
            # STRICT tail: a value AT the common percentile is not an outlier — so a zero-spread
            # cohort (p90==p10) flags NOTHING, while a genuine value beyond the bulk still flags.
            direction = None
            if v > bl["p90"]:
                direction = "high"
            elif v < bl["p10"]:
                direction = "low"
            if direction:
                dirs[m] = direction
                flagged.append({
                    "dimension": m, "value": v, "direction": direction,
                    "baseline": {"median": bl["median"], "p10": bl["p10"], "p90": bl["p90"],
                                 "p99": bl["p99"], "mad": bl["mad"], "n": bl["n"]},
                })
        if not flagged:
            continue
        pathology = (
            dirs.get("mention_density") == "high"
            and dirs.get("type_token") == "low"
            and dirs.get("single_kw_dominance") == "high"
        )
        yield {
            "article_id": s.article_id, "source_id": s.source_id, "language": s.language,
            "unsegmented": s.unsegmented, "flagged_dimensions": flagged,
            "pathology_furniture_repetition": bool(pathology),
        }


# --------------------------------------------------------------------------- #
# Layer B — the text sample from three INDEPENDENT, labelled selectors
# --------------------------------------------------------------------------- #

def select_random_per_source(
    source_to_articles: Mapping[int, Sequence[int]], *, seed: int = DEFAULT_SEED,
) -> tuple[dict[int, int], int]:
    """ONE FIXED-SEED random article per source — the unbiased CONTROL (NOT median: median avoids
    the weird ones, which is the opposite of what we want). Skips 0-article sources and counts
    them. Deterministic: sources and their ids are sorted, and one seeded RNG drives all picks."""
    rng = random.Random(seed)
    picked: dict[int, int] = {}
    skipped = 0
    for sid in sorted(source_to_articles):
        ids = sorted(source_to_articles[sid])
        if not ids:
            skipped += 1
            continue
        picked[sid] = rng.choice(ids)
    return picked, skipped


def select_keyword_outliers(
    outlier_records: list[dict], *, cap: int = OUTLIER_CAP_PER_DIM_PER_SOURCE,
) -> set[int]:
    """The Layer-A flagged articles, capped at ``cap`` per flagged dimension per source (by how far
    into the tail the value sits) so one noisy source can't flood the zip."""
    buckets: dict[tuple[int | None, str], list[tuple[float, int]]] = {}
    for rec in outlier_records:
        for f in rec["flagged_dimensions"]:
            key = (rec["source_id"], f["dimension"])
            # distance from median (robust), guarding a zero/None mad.
            mad = f["baseline"]["mad"] or 0.0
            med = f["baseline"]["median"] or 0.0
            dist = abs(f["value"] - med) / mad if mad > 0 else abs(f["value"] - med)
            buckets.setdefault(key, []).append((dist, rec["article_id"]))
    chosen: set[int] = set()
    for items in buckets.values():
        for _dist, aid in sorted(items, key=lambda x: (-x[0], x[1]))[:cap]:
            chosen.add(aid)
    return chosen


class _OutlierPicks:
    """:func:`select_keyword_outliers` fed one record at a time: the same ids, without the list of records.

    Each (source, dimension) bucket keeps only what can still be chosen. The order is the function's own,
    furthest from the median first and the lower article id on a tie, which is a total order, so cutting a
    bucket back to its first ``cap`` entries as it grows never drops one the full sort would have kept."""

    def __init__(self, cap: int = OUTLIER_CAP_PER_DIM_PER_SOURCE) -> None:
        self._cap = cap
        self._buckets: dict[tuple[int | None, str], list[tuple[float, int]]] = {}

    def add(self, rec: dict) -> None:
        for f in rec["flagged_dimensions"]:
            mad = f["baseline"]["mad"] or 0.0
            med = f["baseline"]["median"] or 0.0
            dist = abs(f["value"] - med) / mad if mad > 0 else abs(f["value"] - med)
            items = self._buckets.setdefault((rec["source_id"], f["dimension"]), [])
            items.append((-dist, rec["article_id"]))
            if len(items) > self._cap:
                items.sort()
                del items[self._cap:]

    def chosen(self) -> set[int]:
        chosen: set[int] = set()
        for items in self._buckets.values():
            chosen.update(aid for _neg, aid in sorted(items)[: self._cap])
        return chosen


def select_source_fingerprint(
    flagged_source_ids: set[int], source_to_articles: Mapping[int, Sequence[int]], *,
    cap: int = FINGERPRINT_CAP_PER_SOURCE, seed: int = DEFAULT_SEED,
) -> set[int]:
    """Articles from Layer-C-flagged sources (``cap`` per source, fixed-seed sample for
    reproducibility) — so the analyst sees the text behind a source flagged as furniture-heavy."""
    rng = random.Random(seed + 1)
    chosen: set[int] = set()
    for sid in sorted(flagged_source_ids):
        ids = sorted(source_to_articles.get(sid, []))
        if not ids:
            continue
        rng.shuffle(ids)
        chosen.update(ids[:cap])
    return chosen


def link_dense_article_ids(
    session: Session, *, source_ids: set[int] | None = None,
    since: datetime | None = None,
    article_ids: set[int] | None = None,
) -> set[int]:
    """Articles whose OUTBOUND-LINK DENSITY crosses ``_HIGH_LINK_DENSITY`` — the raw signal
    behind the source audit's second extraction-failure criterion (B6, 2026-09-15).

    IT IS THE SAME THRESHOLD ``_pre_label`` AND ``select_cheap_signals`` USE, read from the
    same constant rather than restated: three surfaces disagreeing about what "link-dense"
    means is how a criterion comes to flag sources its own sampler never showed anybody.

    WHY THIS SIGNAL AND NOT ANOTHER. The 2026-08-03 field measurement put 415 of 675
    pre-label hits on ``high_link_density`` — most of the discriminating power in the whole
    export — and it costs no content decrypt and no keyword join: ``external_link_count`` and
    ``word_count`` alone. B6 promotes it from a sampling hint to a criterion because it is
    the one cheap signal that has already been shown to find broken extraction.

    QUARANTINED ARTICLES ARE EXCLUDED, exactly as ``collect_article_stats`` excludes them: an
    article the article gate already condemned must not count toward its SOURCE's verdict.
    ONLY THE LINKS THE OLD WAY OF READING FINDS ARE COUNTED (``link_reading.as_before``, R1265), here and in the three
    counts beside it: the threshold was set on such counts, and a source must not be judged differently because its
    articles were stored after 0.7.2.
    An article with no word count, or a word count of zero, yields no ratio and is skipped —
    never counted as dense on a division it cannot do.

    ``article_ids`` (FD03 option b, 2026-09-29) scopes BOTH reads to those articles, in
    chunks: the link aggregate below otherwise groups every external link in the corpus,
    which is the whole-corpus read a bounded cohort sample exists to avoid. A SCOPED call
    (``source_ids``) resolves its sources' article ids first and takes the same path, so a
    handful of candidates no longer pays for the corpus's link table either. The answer is
    identical; only what is read changes.
    """
    if article_ids is None and source_ids is not None:
        if not source_ids:
            return set()
        id_q = session.query(Article.id).filter(Article.source_id.in_(sorted(source_ids)))
        if since is not None:
            id_q = id_q.filter(Article.created_at >= since)
        article_ids = {int(a) for (a,) in id_q}
    counts: dict[int, int] = {}
    if article_ids is not None:
        if not article_ids:
            return set()
        for chunk in _chunks(sorted(article_ids)):
            for aid, cnt in (
                session.query(ArticleLink.article_id, func.count())
                .filter(ArticleLink.link_type == "external", as_before())
                .filter(ArticleLink.article_id.in_(chunk))
                .group_by(ArticleLink.article_id)
            ):
                counts[int(aid)] = int(cnt)
    else:
        link_q = (
            session.query(ArticleLink.article_id, func.count())
            .filter(ArticleLink.link_type == "external", as_before())
            .group_by(ArticleLink.article_id)
        )
        for aid, cnt in link_q:
            counts[int(aid)] = int(cnt)
    if not counts:
        return set()
    if article_ids is not None:
        # Only the articles that HAVE external links can be dense; reading the word counts
        # of the rest would be the same unbounded read one table over.
        dense: set[int] = set()
        linked = sorted(counts)
        for chunk in _chunks(linked):
            for aid, wc, sid, lang, deduced in (
                session.query(Article.id, Article.word_count, Article.source_id, Article.language,
                              Article.detected_language)
                .filter(not_counted(Article.id))
                .filter(Article.id.in_(chunk))
            ):
                if sid is None or not _word_signals_apply(_cohort_lang(lang, deduced)):
                    continue
                wc_i = int(wc) if wc is not None else None
                if wc_i is None or wc_i <= 0:
                    continue
                if (counts[int(aid)] / wc_i) >= _HIGH_LINK_DENSITY:
                    dense.add(int(aid))
        return dense

    art_q = session.query(
        Article.id, Article.word_count, Article.source_id, Article.language, Article.detected_language
    ).filter(Article.quarantined.isnot(True))
    if since is not None:
        # The SAME window and the SAME column collect_article_stats uses. Two criteria
        # measured over different populations would make one verdict's n a lie about the
        # other's.
        art_q = art_q.filter(Article.created_at >= since)
    if source_ids is not None:
        art_q = art_q.filter(Article.source_id.in_(sorted(source_ids)))
    dense = set()
    for aid, wc, sid, lang, deduced in art_q:
        # The label and the selector do not assess link density for an unsegmented language (its
        # word count is not a count of words), so the criterion does not either. The language is the
        # cohort one: stated, else deduced (row 110), the same one the sample record reports.
        if sid is None or not _word_signals_apply(_cohort_lang(lang, deduced)):
            continue
        links = counts.get(int(aid), 0)
        if not links:
            continue
        wc_i = int(wc) if wc is not None else None
        if wc_i is None or wc_i <= 0:
            continue
        if (links / wc_i) >= _HIGH_LINK_DENSITY:
            dense.add(int(aid))
    return dense


def select_cheap_signals(
    session: Session, audited_ids: set[int], *, cap_per_source: int = CHEAP_SIGNAL_CAP_PER_SOURCE,
    check: Callable[[], None] | None = None,
) -> set[int]:
    """Articles picked by the METADATA-ONLY signals, promoted to a first-class selector.

    F3, 2026-08-03. Measured against the unbiased ``random_per_source`` control that ships in
    the same export:

        keyword_outlier     3,276 sampled   562 with a pre-label   17.2%
        random_per_source     457 sampled    48 with a pre-label   10.5%

    1.64x enrichment for 90% of the human review budget. And the pre-labels doing the
    discriminating -- ``high_link_density`` (415 of 675 label hits) and ``very_short`` (138) --
    are computed from ``external_link_count / word_count`` and ``word_count`` ALONE: no content
    decrypt, no keyword join. They are nearly free and they out-perform the machinery that costs
    the most.

    So this selects on them DIRECTLY rather than hoping the expensive selector happens to
    surface them. It ADDS a selector; ``keyword_outlier`` is kept (it is the sampling frame for
    the ratios and it does beat chance).

    Thresholds mirror ``_pre_label`` exactly so the selector and the label can never disagree.
    Capped per source so one link-heavy source cannot flood the sample.

    ``check`` is called once per page of articles and stops the pass by raising (row 786).
    """
    # Row 786: the articles are read a page at a time and the external-link counts for those rows only
    # (the index on ``article_links.article_id``). Before, one statement counted the links of every
    # article into a dict (and SQLite grouped them in an in-memory temporary b-tree), and the article
    # rows were all fetched before the first was looked at. The ids chosen are the same: the ``cap``
    # lowest ids of each source that carry a signal, whatever order the rows come in.
    per_source: dict[int, list[int]] = {}
    art_q = session.query(
        Article.id, Article.word_count, Article.source_id, Article.quarantined, Article.language,
        Article.detected_language,
    ).filter(Article.quarantined.isnot(True))
    for page in _pages(art_q, key=Article.id):
        if check is not None:
            check()
        page = [
            r for r in page
            if not r[3] and r[2] is not None and int(r[2]) in audited_ids
            and _word_signals_apply(_cohort_lang(r[4], r[5]))  # else the label would not fire, so no pick
        ]
        if not page:
            continue
        counts: dict[int, int] = {}
        for aid, cnt in (
            session.query(ArticleLink.article_id, func.count())
            .filter(ArticleLink.link_type == "external", as_before())
            .filter(ArticleLink.article_id.in_([int(r[0]) for r in page]))
            .group_by(ArticleLink.article_id)
        ):
            counts[int(aid)] = int(cnt)
        for aid, wc, sid, _quarantined, _lang, _deduced in page:
            wc_i = int(wc) if wc is not None else None
            links = counts.get(int(aid), 0)
            short = wc_i is not None and wc_i < _VERY_SHORT_WORDS
            dense = wc_i is not None and wc_i > 0 and (links / wc_i) >= _HIGH_LINK_DENSITY
            if short or dense:
                ids = per_source.setdefault(int(sid), [])
                ids.append(int(aid))
                if len(ids) > cap_per_source:
                    ids.sort()
                    del ids[cap_per_source:]

    chosen: set[int] = set()
    for sid in sorted(per_source):
        chosen.update(sorted(per_source[sid])[:cap_per_source])
    return chosen


def selector_enrichment(
    sample_records: Iterable[dict], control: str = "random_per_source",
) -> dict[str, dict]:
    """Each selector's own hit-rate against the unbiased control, computed from the export
    the selectors produced.

    The point is that the next export MEASURES its selectors instead of assuming them: a
    selector that costs most of the review budget and barely beats chance should have to say so
    in the artifact that ships it. "Hit" = the article carried at least one heuristic pre-label,
    which is a cheap proxy for "worth a human's attention", never a verdict.

    ⚠ A SELECTOR THAT SELECTS ON THE HIT CRITERION HAS NO ENRICHMENT TO REPORT, and reporting
    one anyway is the same defect this whole report was cleaned up to remove. Caught on the
    operator's five 2026-08-03 exports: ``cheap_signal`` picks articles BECAUSE they are
    ``very_short`` or ``high_link_density``, and ``_pre_label`` labels exactly those, so its
    rate came back 1.0 in all five runs and its "enrichment" read 7.8x-20x over the control.
    That is not a measurement of anything -- it is the selector's own definition restated as a
    score, and unlike the percentile finding it FLATTERS, which makes it likelier to be
    believed. So a self-selecting selector reports its rate (still a true fact about the sample)
    with ``enrichment_over_control: None`` and the reason beside it, exactly as the control
    itself already did.

    A selector with no sampled articles is ABSENT from this map rather than present at 0% --
    an unmeasured selector must not read as one that looked and found nothing.
    """
    per: dict[str, dict] = {}
    for rec in sample_records:
        hit = bool(rec.get("pre_label"))
        for method in rec.get("selection_method", []):
            d = per.setdefault(method, {"n": 0, "with_pre_label": 0})
            d["n"] += 1
            d["with_pre_label"] += int(hit)
    for d in per.values():
        d["rate"] = round(d["with_pre_label"] / d["n"], 4) if d["n"] else None
    base = per.get(control, {}).get("rate")
    for name, d in per.items():
        if name == control:
            d["enrichment_over_control"] = None
            d["no_enrichment_reason"] = "this is the control; it cannot be enriched over itself"
        elif name in _SELF_SELECTING_ON_PRE_LABEL:
            d["enrichment_over_control"] = None
            d["no_enrichment_reason"] = (
                "this selector picks articles BY the pre-label signals, so its hit rate is its "
                "own definition rather than a measurement -- an enrichment ratio here would "
                "flatter it without evidence"
            )
        elif not base or d["rate"] is None:
            d["enrichment_over_control"] = None
            d["no_enrichment_reason"] = "the control found nothing, so a ratio would be fabricated"
        else:
            d["enrichment_over_control"] = round(d["rate"] / base, 3)
    return per


def build_sample_union(
    random_pick: dict[int, int], outlier_ids: set[int], fingerprint_ids: set[int],
    cheap_ids: set[int] | None = None,
) -> dict[int, list[str]]:
    """Union of the selectors → ``{article_id: [selection_method, ...]}`` (an article can be
    picked by more than one selector — the whole point of independent selectors)."""
    methods: dict[int, list[str]] = {}
    for aid in random_pick.values():
        methods.setdefault(aid, []).append("random_per_source")
    for aid in outlier_ids:
        methods.setdefault(aid, []).append("keyword_outlier")
    for aid in fingerprint_ids:
        methods.setdefault(aid, []).append("source_fingerprint")
    for aid in sorted(cheap_ids or ()):
        methods.setdefault(aid, []).append("cheap_signal")
    return methods


def _phrase_hit(phrase: str, low: str) -> bool:
    """Whole words only: "al abonnee" must not fire inside "normaal abonnee", nor "404" inside 2404."""
    return phrase in low and re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", low) is not None


def _word_signals_apply(language: str | None) -> bool:
    """The two word-count signals mean nothing for an UNSEGMENTED language (zh/ja/th), whose word
    count is not a count of words -- the same reason its four metrics are NOT-ASSESSED. The field
    test (2026-11-14, report 5.1) measured 34-46 ``very_short`` false positives per instance on
    complete Chinese and Japanese articles."""
    return _base_lang(language) not in UNSEGMENTED


def _pre_label(text_head: str | None, *, word_count: int | None, external_links: int,
               language: str | None = None) -> list[str]:
    """A cheap heuristic pre-label (hints, never verdicts): boilerplate phrase hits, a high
    outbound-link density, and a very-short body. Works on metadata alone when the text is gated.
    The two word-count signals are not assessed for an unsegmented language."""
    labels: list[str] = []
    if text_head:
        low = text_head.lower()
        hits = [p for p in _BOILERPLATE_PHRASES if _phrase_hit(p, low)]
        if hits:
            labels.append("boilerplate_phrase:" + "|".join(sorted(set(hits))[:5]))
    if not _word_signals_apply(language):
        return labels
    if (word_count is not None and word_count > 0
            and (external_links / word_count) >= _HIGH_LINK_DENSITY):
        labels.append(f"high_link_density:{round(external_links / word_count, 3)}")
    if word_count is not None and word_count < _VERY_SHORT_WORDS:
        labels.append(f"very_short:{word_count}")
    return labels


def build_sample_records(
    session: Session, sample_methods: dict[int, list[str]], newsletter_source_ids: set[int], *,
    include_newsletter_text: bool, max_chars: int = TEXT_HEAD_CHARS,
) -> list[dict]:
    """Per sampled article: metadata + external_link_count + heuristic pre-label + a bounded
    text_head. NEWSLETTER GUARDRAIL: for a private .eml/mailbox source the body is gated behind
    ``include_newsletter_text`` (default off → counts+metadata only, no body leaves); web + wiki
    export normally. Article.content is decrypted ONLY here, only for these ≤N sampled ids."""
    return list(iter_sample_records(
        session, sample_methods, newsletter_source_ids,
        include_newsletter_text=include_newsletter_text, max_chars=max_chars,
    ))


# Sampled articles loaded per statement. An article row carries its whole body (and the compressed copy when
# there is one), so this is how many bodies are held at once: before row 786 it was the whole sample.
_SAMPLE_BODIES_PER_READ = 50


def iter_sample_records(
    session: Session, sample_methods: dict[int, list[str]], newsletter_source_ids: set[int], *,
    include_newsletter_text: bool, max_chars: int = TEXT_HEAD_CHARS,
    check: Callable[[], None] | None = None,
) -> Iterator[dict]:
    """:func:`build_sample_records`, one record at a time, in the same order (ascending article id).

    Row 786: the list form loaded EVERY sampled article as an ORM row, whole body included, into one list
    before making the first record (a few thousand bodies on a field store, to keep 1,500 characters of
    each), and returned every record with its text head. Here ``_SAMPLE_BODIES_PER_READ`` articles are
    loaded at a time and let go. ``check`` is called once per read and stops the pass by raising."""
    ids = sorted(sample_methods)
    for chunk in _chunks(ids, _SAMPLE_BODIES_PER_READ):
        if check is not None:
            check()
        # external outbound-link counts (count-only, no content) for these articles
        link_counts: dict[int, int] = {}
        for aid, cnt in (
            session.query(ArticleLink.article_id, func.count())
            .filter(ArticleLink.article_id.in_(chunk), ArticleLink.link_type == "external", as_before())
            .group_by(ArticleLink.article_id)
        ):
            link_counts[int(aid)] = int(cnt)
        for art in session.query(Article).filter(Article.id.in_(chunk)).order_by(Article.id):
            # PER-ARTICLE, not per-source, since the write-path auto-attach (Q1151): a newsletter
            # filed under its publisher's own source is still a private .eml body, and a
            # source-only test would have exported exactly the bodies this gate exists to hold
            # back. `newsletter_attached_via` is written by nothing else in the tree.
            is_newsletter = (
                art.source_id in newsletter_source_ids or bool(art.newsletter_attached_via)
            )
            gated = is_newsletter and not include_newsletter_text
            text_head = None if gated else (art.get_content() or "")[:max_chars]
            ext_links = link_counts.get(int(art.id), 0)
            yield {
                "article_id": int(art.id),
                "source_id": int(art.source_id) if art.source_id is not None else None,
                "url": art.url,
                "title": art.title,
                "word_count": int(art.word_count) if art.word_count is not None else None,
                "language": _base_lang(_cohort_lang(art.language, art.detected_language)),
                # True when no page or source stated it and the offline detector deduced it (field report
                # 2026-11-14 row 66): the deduced language is never written over the stated one.
                "language_deduced": not (art.language or "").strip() and bool((art.detected_language or "").strip()),
                "external_link_count": ext_links,
                "selection_method": sorted(sample_methods[int(art.id)]),
                "is_newsletter": is_newsletter,
                "text_head_gated": gated,
                "pre_label": _pre_label(text_head, word_count=art.word_count, external_links=ext_links,
                                        language=_cohort_lang(art.language, art.detected_language)),
                "text_head": text_head,
            }
        # The session keeps a loaded row only while something else holds it; nothing does past this point.


# --------------------------------------------------------------------------- #
# Layer C — per-source keyword analytics (the per-source verdict view)
# --------------------------------------------------------------------------- #

def compute_cross_source_df(
    per_source_top: dict[int, list[str]], outlet_of: Callable[[int], str] | None = None,
) -> dict[str, int]:
    """Cross-source document frequency of each top keyword = in how many DISTINCT sources it is a
    top keyword. This is the ``generic_terms`` DF-ubiquity method applied at SOURCE granularity: a
    topical keyword tops a FEW related sources (low DF), furniture ("share now"/"read more") tops
    MANY unrelated sources (high DF) — no hand-denylist, self-normalising.

    With ``outlet_of`` (``source_id -> outlet key``) a term counts once per OUTLET: the feeds of one site
    share its template, so counting them separately made one publisher's furniture look ubiquitous across
    "unrelated sources" (row J, R146). Without it the count is per source row, as before."""
    if outlet_of is None:
        df: dict[str, int] = {}
        for terms in per_source_top.values():
            for term in set(terms):
                df[term] = df.get(term, 0) + 1
        return df
    holders: dict[str, set[str]] = {}
    for sid, terms in per_source_top.items():
        outlet = outlet_of(sid)
        for term in set(terms):
            holders.setdefault(term, set()).add(outlet)
    return {term: len(outlets) for term, outlets in holders.items()}


def count_outlets(source_ids: Iterable[int], outlet_of: Callable[[int], str] | None = None) -> int:
    """How many distinct outlets the given source rows belong to (the row count when ``outlet_of`` is None):
    the denominator that goes with a ``compute_cross_source_df`` taken per outlet."""
    ids = list(source_ids)
    return len(ids) if outlet_of is None else len({outlet_of(i) for i in ids})


def flag_furniture_sources(
    per_source_top: dict[int, list[str]], cross_source_df: dict[str, int], n_sources: int, *,
    ubiquity_frac: float = FURNITURE_UBIQUITY_FRAC, min_sources: int = FURNITURE_MIN_SOURCES,
    share_threshold: float = FURNITURE_SHARE_THRESHOLD,
) -> tuple[set[int], dict[int, float]]:
    """The cross-source DF-ubiquity share per source. THE SOURCE FLAG IS RETIRED (F2, 2026-08-03)
    — the share is still computed and reported as descriptive evidence, but it no longer flags.

    WHY, and why lowering the cut was the wrong fix. The detector never fired: the cut is
    ``max(min_sources, ubiquity_frac·n_sources)`` = 137 / 142 on the two field corpora, against a
    maximum observed ``cross_source_df`` of 71 / 80 over ~5,500 fingerprint entries. So
    ``furniture_flagged_sources`` was 0 in both runs and this selector had never once selected.

    The tempting fix is to lower the cut. Here is the actual top of the DF distribution::

        71 world   64 data   54 public   48 state   44 government   39 media
        38 company 31 president 31 research 30 down  28 trump      26 global

    At a cut of 20–25 the "furniture" set becomes *world, data, public, state, government, media,
    company, president, research* — ordinary journalism. That is the recorded open-class lesson
    (2026-07-01 #530): DF-ubiquity cannot separate publishing furniture from generic content
    words, because BOTH are ubiquitous. A lower cut would not find more broken sources, it would
    manufacture a furniture verdict over normal reporting.

    The obvious alternative — require corroboration from the closed-class publishing-boilerplate
    channel — was MEASURED before being rejected, and it fails harder than expected: every term in
    ``PLATFORM_STOPWORDS`` and ``PUBLISHING_BOILERPLATE_SCOPED`` is ALREADY a stopword, so none of
    them can ever be extracted as a keyword, so none can ever appear in a source's top-12
    fingerprint. That variant would flag nothing BY CONSTRUCTION rather than merely in practice —
    an inert mechanism that still looks like a working detector, which is worse than no detector.

    So the honest reading is that this signal cannot discriminate at this corpus shape, and the
    report says so (``observed.cross_source_df.reachable``) instead of publishing a zero that
    reads like a clean bill of health. The DF numbers stay in the export because they are real and
    an analyst can use them; what is withdrawn is the verdict drawn from them.

    Returns ``(flagged_source_ids, furniture_share_per_source)`` — the first is always empty.
    """
    ubiquity_cut = max(min_sources, int(round(ubiquity_frac * n_sources)))
    furniture_terms = {t for t, dfc in cross_source_df.items() if dfc >= ubiquity_cut}
    shares: dict[int, float] = {}
    for sid, terms in per_source_top.items():
        if not terms:
            shares[sid] = 0.0
            continue
        shares[sid] = round(sum(1 for t in terms if t in furniture_terms) / len(terms), 4)
    return set(), shares


def source_metric_distributions(stats_by_source: dict[int, list[ArticleStat]]) -> dict[int, dict]:
    """Per source: the median + spread (robust_stats) of each of the 4 Layer-A ratios over the
    source's articles. Count-only; no score."""
    out: dict[int, dict] = {}
    for sid, arts in stats_by_source.items():
        out[sid] = {m: robust_stats([a.metrics.get(m) for a in arts]) for m in _METRICS}
    return out


# --------------------------------------------------------------------------- #
# The ZIP assembler (the single deliverable)
# --------------------------------------------------------------------------- #

def _jsonl(rows: list[dict]) -> bytes:
    return ("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else "")).encode("utf-8")


def _json(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")


def _readme() -> bytes:
    return (
        "# Source & article quality — analyst bundle (TEMPORARY diagnostic)\n\n"
        "Read-only, EXPORT-ONLY, no-score. Every flag is a DEDUCED candidate with its raw value + "
        "the cohort baseline + n — never a verdict. Coverage: whole-corpus COUNT-ONLY; text heads "
        "only for the sampled subset.\n\n"
        "## Files\n"
        "- `manifest.json` — generated_at, corpus totals, sources sampled vs skipped, config flags, "
        "method per metric, provenance (deduced · not a verdict), and `observed`.\n\n"
        "### Read `pct_articles_keyword_indexed` FIRST\n"
        "Every Layer-A ratio is computed over the keyword tables, so that number is the fraction "
        "of the corpus this analysis can see at all. If it is low, the rest of the bundle is "
        "measuring a small, non-random slice: a cohort's `mention_density` and `vocab_sparsity` "
        "p90 both fall to 0.0, 'above p90' degenerates into 'has any keyword at all', and each "
        "language's `pct_flagged` becomes a restatement of its `pct_indexed` rather than a "
        "statement about article quality. Compare those two columns per language before reading "
        "anything into a flag rate — where they agree, the flag is reporting index coverage. No "
        "threshold in `observed` can be calibrated while that is true.\n\n"
        "### Read `pathological_articles`, not `outlier_sampling_frame`\n"
        "`pathological_articles` is the finding: the CONJUNCTION (high mention_density AND low "
        "type_token AND high single_kw_dominance) — the nav-DOM 'Share Now ×30' signature, and the "
        "only article-level quantity that feeds an extraction-failure verdict.\n\n"
        "`outlier_sampling_frame` counts articles in the tail of at least ONE of the 4 ratios at "
        "p10/p90. That is ~10% of the corpus per tail BY THE DEFINITION OF A PERCENTILE, so it lands "
        "near the same fraction in every language regardless of quality — it cannot vary with the "
        "data, and it is not a measurement of anything. It is the FRAME the review sample is drawn "
        "from, which is a real and useful job. It was called `flagged_articles` until 2026-08-03, "
        "which read as a finding.\n\n"
        "`observed` prints the range each threshold was meant to cut, beside the threshold: if "
        "`cross_source_df.reachable` is false, no term in this corpus can be classified furniture, "
        "so a zero furniture count means the detector never ran rather than that nothing is wrong. "
        "`pathology_rate_per_source` is the distribution the admission gate actually decides on.\n"
        "- `per_language_health.json` — per language: n, `pct_indexed` (keyword-index coverage), "
        "the 4 metric distributions, % flagged, and "
        "whether the language was `assessed`. UNSEGMENTED languages (zh/ja/th) are NOT ASSESSED "
        "(`pct_flagged: null`) — all four keyword-stat metrics are unreliable without a segmenter, "
        "so no article there is flagged (never read that as 'clean'). Doubles as keyword-engine QA "
        "(which languages have broken stats / stoplist gaps).\n"
        "- `per_source_keywords.jsonl` — READ THIS FIRST. Per source: top-12 keywords (the "
        "fingerprint — 'share now / read more / subscribe / cookies' = broken; 'election / "
        "inflation / court' = healthy), source-level stat distributions, furniture share, flagged?\n"
        "- `per_source_summary.jsonl` — per source: article count, outlier rate + dominant outlier "
        "kind, source_type/country/language, the sampled article refs + which selectors fired, "
        "`pct_indexed` (how much of this source the ratios above could see), `listing_url_rate` "
        "(the share of its stored articles whose URL is a section front / tag archive / homepage "
        "— absolute and language-agnostic, so it still works on a source with no keyword index), "
        "and the QUALIFICATION STAMP (`qualification_status`/`qualified_at`/"
        "`qualification_criteria_version`) so the article gate's and the source gate's outputs "
        "can finally be joined in one file.\n"
        "- `keyword_outliers.jsonl` — one record per Layer-A flagged article: ids, source, language, "
        "flagged dimension(s) with value + baseline + n.\n"
        "- `sample_articles.jsonl` — the Layer-B UNION: metadata + heuristic pre-label + text_head "
        "(newsletter bodies gated) + selection_method LIST. `language` is the stated one, else the "
        "language the offline detector deduced (`language_deduced: true`); every per-language cohort "
        "reads it the same way.\n\n"
        "## The selectors (their blind spots don't overlap)\n"
        "1. `random_per_source` — one fixed-seed random article per source = the unbiased CONTROL.\n"
        "2. `keyword_outlier` — the Layer-A stat outliers (finds only what its stats measure).\n"
        "3. `cheap_signal` — high outbound-link density or a very short body. METADATA ONLY: no "
        "content decrypt, no keyword join. On the 2026-08-03 field corpus these signals carried "
        "most of the discriminating power (`high_link_density` 415 of 675 label hits) while the "
        "expensive selector returned 17.2% against the control's 10.5%.\n"
        "4. `source_fingerprint` — RETIRED (see `observed.cross_source_df.source_flag`). It "
        "selected nothing in the field runs because the DF cut sat above every observation, and "
        "lowering it would classify `government`/`world`/`state` as furniture. Because it selects "
        "nothing it is ABSENT from `selector_enrichment` rather than present at 0% — absent means "
        "'never ran', which is the honest reading; `observed.cross_source_df` is where its "
        "retirement is recorded.\n\n"
        "`selector_enrichment` reports each selector's hit-rate against the control, so a "
        "selector that costs the review budget and barely beats chance has to say so here. "
        "`cheap_signal` reports a rate but NO enrichment: it selects on the very signals the "
        "pre-label records, so a ratio would restate its own definition as a score.\n\n"
        "## The analysis this enables\n"
        "- **Base rate**: read the `random_per_source` articles — what fraction are non-articles? "
        "That is the corpus's true bad-item rate (unbiased).\n"
        "- **Detector precision**: of the `keyword_outlier` articles, what fraction are truly bad? "
        "(false positives = real articles the detector wrongly flagged).\n"
        "- **The RECALL GAP (the new signal)**: bad articles in the RANDOM set that were NOT flagged "
        "as outliers = the detector's blind spot = a new signal to add. This is the whole point of "
        "the random control.\n\n"
        "The 4 metrics (count-only, per article): mention_density = total_keyword_mentions / "
        "word_count; type_token = distinct_keywords / total_mentions; vocab_sparsity = "
        "distinct_keywords / word_count; single_kw_dominance = max_single_keyword_mentions / "
        "total_mentions. The 'Share Now ×30' pathology = HIGH mention_density + LOW type_token + "
        "HIGH single_kw_dominance together. For unsegmented languages (zh/ja/th) ALL FOUR metrics "
        "are not-applicable (word_count is meaningless AND keyword extraction is degenerate without "
        "a segmenter), so those articles are never flagged — the LANGUAGE is marked not-assessed.\n"
    ).encode()


#: The bundle's members, in the order :func:`build_quality_report_files` lists them.
REPORT_MEMBERS = (
    "manifest.json", "per_language_health.json", "per_source_keywords.jsonl",
    "per_source_summary.jsonl", "keyword_outliers.jsonl", "sample_articles.jsonl", "README.md",
)

#: The order the members are WRITTEN in, which is the order of the streamed zip: each as soon as it
#: can be made, the manifest last, because it carries the totals of everything before it and, when the
#: export stops early, says what is missing. Nothing reads the zip by position (the Field data button
#: saves it whole; no script under ``scripts/`` opens it), and a zip is read by member name.
ZIP_MEMBER_ORDER = (
    "keyword_outliers.jsonl", "sample_articles.jsonl", "per_source_keywords.jsonl",
    "per_source_summary.jsonl", "per_language_health.json", "README.md", "manifest.json",
)

# Records written between two calls of the memory check in the writing loops (the scans call it once
# per read of rows). The check re-reads available memory at most four times a second whatever this is.
_CHECK_EVERY = 2_000

#: The zip's archive comment when the export STOPPED before the end (memory or an error): the last bytes of
#: the file, not compressed, so a reader of the file's tail can tell a stopped bundle from a whole one (whose
#: comment is empty) without unpacking it. The Field data button reads it. The manifest says the rest.
ZIP_STOPPED_COMMENT = b"oo-stopped"

_LOG = logging.getLogger(__name__)


class ExportAbandoned(Exception):
    """Raised by the caller's ``check`` when nobody is reading the export any more: the work ends at once
    and nothing is finished or written for it (it is never turned into a stopped manifest)."""


#: Bytes of finished zip output held before they are handed to the caller of
#: :func:`iter_quality_report_zip` (the last piece is whatever is left).
ZIP_PIECE_BYTES = 64 * 1024


class _Outbox:
    """What the zip writer writes into: a write-only, NOT seekable holder of the bytes not yet handed
    on. ``zipfile`` writes a stream to such an object (sizes after each member, in a data descriptor),
    so no part of the archive is ever gone back to, and :meth:`take` empties it."""

    def __init__(self) -> None:
        self._pieces: list[bytes] = []
        self.size = 0

    def write(self, data: bytes, /) -> int:
        piece = bytes(data)
        self._pieces.append(piece)
        self.size += len(piece)
        return len(piece)

    def flush(self) -> None:
        return None

    def close(self) -> None:  # the writer's protocol asks for it; zipfile does not close a file it was handed
        return None

    def take(self) -> bytes:
        out = b"".join(self._pieces)
        self._pieces.clear()
        self.size = 0
        return out


class _Parts:
    """Where the bundle's members are written as they are produced (row 786): straight into the zip
    being streamed (``archive``), or, with no archive, into memory (the bytes-returning form the tests
    read). Nothing is written to a drive in either form.

    One member is open at a time (a zip stream has one place to write). ``done`` lists the members
    closed whole, in the order written; ``cut_short`` the one that was open when the export stopped:
    in a stream its first bytes have already left, so it cannot be taken back, and it is closed where
    it stands (after a whole line: every write is one line) and NAMED."""

    def __init__(self, archive: zipfile.ZipFile | None) -> None:
        self._archive = archive
        self._name: str | None = None
        self._handle: IO[bytes] | None = None
        self.done: list[str] = []
        self.cut_short: list[str] = []
        self.held: dict[str, bytes] = {}

    def open(self, name: str) -> IO[bytes]:
        if self._handle is not None:
            raise RuntimeError(f"{self._name} is still open")
        self._name = name
        self._handle = io.BytesIO() if self._archive is None else self._archive.open(name, "w")
        return self._handle

    def _shut(self) -> str:
        handle, name = self._handle, self._name
        if handle is None or name is None:
            raise RuntimeError("no member is open")
        if isinstance(handle, io.BytesIO):
            self.held[name] = handle.getvalue()
        self._handle = self._name = None
        handle.close()
        return name

    def close(self, name: str) -> None:
        if name != self._name:
            raise RuntimeError(f"{name} is not the open member")
        self.done.append(self._shut())

    def put(self, name: str, data: bytes) -> None:
        self.open(name).write(data)
        self.close(name)

    def cut_unfinished(self) -> None:
        if self._handle is not None:
            self.cut_short.append(self._shut())

    @property
    def writing(self) -> str | None:
        return self._name

    def mark_stopped(self) -> None:
        if self._archive is not None:
            self._archive.comment = ZIP_STOPPED_COMMENT


def iter_quality_report_zip(
    session: Session, *, generated_at: str, seed: int = DEFAULT_SEED,
    include_newsletter_text: bool = False, floor: int = COHORT_FLOOR,
    check: Callable[[], None] | None = None, piece_bytes: int | None = None,
) -> Iterator[bytes]:
    """The bundle of :func:`build_quality_report_files` as the bytes of ONE zip, in pieces, as it is
    made (row 786). Nothing the export reads from the corpus is written to a drive, on any store: the
    article text heads and the keyword data go from the rows to the compressor to the caller, and what
    is held is the flat arrays, the tallies and at most about ``piece_bytes`` (``ZIP_PIECE_BYTES``) of finished output.

    ``check`` is the caller's check, called between the parts of the work and once per read of rows
    and every ``_CHECK_EVERY`` records written. When it raises ``MemoryShort``, or when ANY other
    ``Exception`` is raised by the work (a failed read, a member over the writer's limit), the export
    STOPS BUT THE ZIP IS FINISHED: the member being written is closed where it stands, ``README.md``
    and ``manifest.json`` are written, the manifest with a ``stopped`` block in place of the corpus
    figures (``reason``: ``memory`` or ``error``; ``detail``: the memory stop's own sentence with its
    numbers, or the error's CLASS, its words and traceback going to this machine's log only; the part of
    the work it was in; the members complete, cut short and absent), and the archive comment is
    ``ZIP_STOPPED_COMMENT``. So the archive opens and says what it is.

    WHY AN ERROR IS FINISHED AND NOT RAISED: the status line and headers have left when the first piece
    does, and behind this app's middleware an exception raised after that reaches the reader as a
    response that ends normally: a clean 200 and a zip with no directory, saved as if whole. Only two
    things still raise from here: ``ExportAbandoned`` (the check's word for "nobody is reading"), and a
    failure of the finishing itself (then the bytes handed on have no end-of-archive record, which is
    what the Field data button checks before it saves).

    READS: every scan of the article table by id is a page of rows per statement and no statement
    stays open between two pieces, so no read mark is held across the export (one statement, the
    article ids per source over an index, is read as a stream from start to end: seconds, not the
    export's minutes). The cost is the one ``keyset_scan`` states: the passes are separate reads, so
    an article added, removed or quarantined while the export runs can be counted by one pass and not
    by another. The figures are those of a corpus in use, not of one instant. Closing this generator
    early (the caller went away) stops the reads at the piece it had reached.

    A member is limited to zipfile's 2 GiB for a stream of unknown length (``force_zip64`` is not
    set, for the unpackers that cannot read it): the largest, the outlier records, is about 185 bytes
    an article, so that is a corpus of some ten million articles; past it the writer refuses the member
    and the export ends as an error stop, that member absent.

    NOT BOUNDED HERE: how many exports run at once. Each holds what is described above, and nothing
    stops two presses or two tabs from running two (as before row 786)."""
    limit = ZIP_PIECE_BYTES if piece_bytes is None else piece_bytes
    out = _Outbox()
    archive = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9)
    parts = _Parts(archive)
    finished = False
    try:
        for _written in _write_report(
            session, parts, generated_at=generated_at, seed=seed,
            include_newsletter_text=include_newsletter_text, floor=floor, check=check, finish_on_error=True,
        ):
            if out.size >= limit:
                yield out.take()
        archive.close()
        finished = True
        yield out.take()
    finally:
        if not finished:  # left early: end the writer without leaving a member open behind it
            try:
                parts.cut_unfinished()
                archive.close()
            except Exception:  # noqa: BLE001 - nothing is read from an abandoned archive
                pass
            out.take()


def build_quality_report_files(
    session: Session, *, generated_at: str, seed: int = DEFAULT_SEED,
    include_newsletter_text: bool = False, floor: int = COHORT_FLOOR,
) -> dict[str, bytes]:
    """Assemble the whole bundle → ``{filename: bytes}``. Pure of wall-clock (``generated_at`` is
    injected). Read-only, count-only over the corpus, content decrypted only for the sample.

    The bytes-in-memory form, for a caller that wants the members in hand (the tests). The export
    route uses :func:`iter_quality_report_zip`: the same members from the same code, as a zip stream."""
    parts = _Parts(None)
    for _written in _write_report(
        session, parts, generated_at=generated_at, seed=seed,
        include_newsletter_text=include_newsletter_text, floor=floor, check=None,
    ):
        pass
    return {name: parts.held[name] for name in REPORT_MEMBERS if name in parts.done}


def _write_report(
    session: Session, parts: _Parts, *, generated_at: str, seed: int, include_newsletter_text: bool,
    floor: int, check: Callable[[], None] | None, finish_on_error: bool = False,
) -> Iterator[None]:
    """Write the members into ``parts``, yielding after each write so the caller can hand on what is
    ready. A memory stop ends it with the stopped manifest; with ``finish_on_error`` so does any other
    ``Exception`` except :class:`ExportAbandoned` (see :func:`iter_quality_report_zip`)."""
    from src.database.maintenance import MemoryShort

    stage = ["sources"]
    try:
        yield from _write_report_members(
            session, parts, stage, generated_at=generated_at, seed=seed,
            include_newsletter_text=include_newsletter_text, floor=floor, check=check,
        )
    except ExportAbandoned:
        raise
    except MemoryShort as exc:
        from src.monitoring.secret_scrub import record_text

        # the memory stop's own sentence, with the reading and the floor it was judged against
        _write_stopped(parts, generated_at, "memory", stage[0], record_text(exc))
        yield
    except Exception as exc:
        if not finish_on_error or "manifest.json" in parts.done or parts.writing == "manifest.json":
            raise  # nothing truthful can be added once the manifest itself has been begun
        from src.monitoring.secret_scrub import log_failure

        log_failure(_LOG, f"source-quality export stopped by an error during {stage[0]}", exc)
        # The CLASS only: an exception's words can quote a row or a path, and this file is sent away. The
        # words, scrubbed, and the traceback are in this machine's log (the line above).
        _write_stopped(parts, generated_at, "error", stage[0], type(exc).__qualname__)
        yield


def _write_stopped(parts: _Parts, generated_at: str, reason: str, during: str, detail: str) -> None:
    """End a stopped export so that what was sent is a zip that opens and says what it is: close the
    member being written where it stands, mark the archive (``ZIP_STOPPED_COMMENT``), write the README
    if it is not there, and the manifest, last, with the ``stopped`` block in place of the figures."""
    with contextlib.suppress(Exception):  # a member that cannot be closed is not in the archive's list: it reads as absent
        parts.cut_unfinished()
    parts.mark_stopped()
    data_members = [n for n in ZIP_MEMBER_ORDER if n not in ("manifest.json", "README.md")]
    stopped = {
        "reason": reason,
        "during": during,
        "detail": detail,
        "members_complete": [n for n in data_members if n in parts.done],
        # written up to the stop and closed there, after a whole line: present, and NOT the whole member
        "members_incomplete": list(parts.cut_short),
        "members_absent": [n for n in data_members if n not in parts.done and n not in parts.cut_short],
    }
    if "README.md" not in parts.done:
        parts.put("README.md", _readme())
    parts.put("manifest.json", _json({
        "schema": SCHEMA,
        "library_covers": _covers(),  # R1046 (row 1082): what the articles read here cover
        "generated_at": generated_at,
        "temporary": True,
        "provenance": "deduced · not a verdict · propose, never auto-apply · EXPORT-ONLY, no writes",
        "stopped": stopped,
    }))


def _write_report_members(
    session: Session, parts: _Parts, stage: list[str], *, generated_at: str, seed: int,
    include_newsletter_text: bool, floor: int, check: Callable[[], None] | None,
) -> Iterator[None]:
    """The export's work, as a generator that yields after each write into a member (the caller hands on
    what is ready; nothing is yielded during the scans, which write nothing). WHAT IT HOLDS (row 786), for
    the whole export: per ARTICLE, 60 bytes of flat arrays for the ratios and 8 for its id (the exact
    percentiles and the seeded picks need them); per SOURCE WITH ARTICLES, its twelve fingerprint terms,
    its tallies and the bookkeeping of its sampled articles (about 20 KB); per source row, an id and
    the outlet map's entry. FOR A TIME, on top: the four ratios of every article as doubles while the
    baselines are made (32 bytes an article), and the sort of one metric of one cohort (about 80 bytes
    a value: some 30 MB for a cohort of 364,000 articles); see ``_StatColumns``. No result set, no list
    of records and no member is held: rows are read a page at a time, every record goes to the
    compressor as it is made, and nothing is written to a drive.

    MEASURED on synthetic plaintext stores (90 articles a source, bodies of about 3 KB, memory mapping off,
    a 16 MiB page cache), the whole route with its response consumed piece by piece, memory above the
    process's own before it: 46 MB at 20,000 articles, 52 MB at 60,000 and 85 MB at 200,000 (before:
    90, 234 and 688 MB), so about 0.2 KB per added article where it was 3.4 to 3.6 KB; Python allocations alone
    (tracemalloc) 26 MB and 30 MB at 20,000 and 60,000 (before: 66 MB and 181 MB). NOT measured: an encrypted store, a field store (real bodies and
    keyword counts), or a machine that is short of memory. The memory stop is what answers for those."""

    def at(name: str) -> None:
        stage[0] = name
        if check is not None:
            check()

    from src.monitoring.shared_file_mask import SharedFileMask

    mask = SharedFileMask.of(session)   # row 1370: newsletter senders and subjects, and paths under a home folder, are left out

    def tick() -> None:
        if check is not None:
            check()

    at("sources")
    # source metadata (count-only) + newsletter ids
    # F4 (2026-08-03): the audit's scope, resolved once and applied to EVERY collector below,
    # so the exemption and the quarantine filter cannot drift between layers.
    # Three columns a page at a time (row 786): on a field store nine source rows in ten hold no article,
    # and loading every row as an ORM object, twice, held them all. In id order, which is the order the
    # whole-row read gave, so the classes are counted in the order they were.
    audited_ids: set[int] = set()
    excluded_by_class: dict[str, int] = {}
    for page in _pages(session.query(Source.id, Source.domain, Source.source_type), key=Source.id):
        got, excluded = audited_source_ids({int(r[0]): r for r in page})
        audited_ids |= got
        for cls, n in excluded.items():
            excluded_by_class[cls] = excluded_by_class.get(cls, 0) + n
    newsletter_ids = {
        int(sid) for (sid,) in session.query(Source.id).filter(
            Source.domain.in_(NEWSLETTER_SOURCE_DOMAINS)
        )
    }

    # article ids per source (count-only group-by, no content). Quarantined articles are
    # excluded for the same reason as in collect_article_stats: an article the article gate
    # condemned must not count toward its source's verdict, nor seed the review sample.
    #
    # Exempt-class sources STAY in this map on purpose. The exemption is from the RATIO
    # COHORTS -- the thing that was measurably distorted -- not from the bundle: the review
    # sample is how an analyst sees what each channel actually looks like, and the random
    # control is only a control if it can reach everything. What changes is that these
    # sources are no longer JUDGED by ratios built for journalism.
    #
    # The ids are 8-byte integers in an array per source, in the order the statement gives them
    # (row 786: a list held 36 bytes an id, and the rows were all fetched before the first was read).
    # The SAME statement, streamed: its order is the planner's (an index covers these three columns) and
    # the seeded fingerprint sample of a source over the cap depends on it.
    source_to_articles: dict[int, array[int]] = {}
    quarantined_excluded = 0
    for page in _pages(session.query(Article.id, Article.source_id, Article.quarantined)):
        tick()
        for aid, sid, quarantined in page:
            if quarantined:
                quarantined_excluded += 1
                continue
            if sid is not None:
                source_to_articles.setdefault(int(sid), array("q")).append(int(aid))
    audited_to_articles = {
        sid: ids for sid, ids in source_to_articles.items() if sid in audited_ids
    }

    # Layer A — the ratio cohorts, over audited sources only.
    #
    # Per-source and per-language tallies are taken while the pass runs -- no extra query, no decrypt.
    # `src_listing` uses classify_index_page, which reports only shapes classify_non_article
    # already recognises, so it can never widen what this project treats as a non-article.
    at("article_stats")
    stats = _StatColumns()
    src_indexed: dict[int, int] = {}
    src_listing: dict[int, int] = {}
    lang_n: dict[str, int] = {}
    lang_indexed: dict[str, int] = {}
    n_indexed = n_listing = 0
    for st in iter_article_stats(session, audited_ids=audited_ids, check=check):
        stats.append(st)
        indexed = st.total_mentions > 0
        listing = bool(st.url and _classify_index_page(st.url) is not None)
        lang_n[st.language] = lang_n.get(st.language, 0) + 1
        if indexed:
            n_indexed += 1
            lang_indexed[st.language] = lang_indexed.get(st.language, 0) + 1
        if listing:
            n_listing += 1
        if st.source_id is None:
            continue
        if indexed:
            src_indexed[st.source_id] = src_indexed.get(st.source_id, 0) + 1
        if listing:
            src_listing[st.source_id] = src_listing.get(st.source_id, 0) + 1
    tick()
    baselines = build_baselines(stats, floor=floor)

    # One record per flagged article, written as it is made. What the rest of the report reads from
    # the records is tallied here: per source the count and the flagged dimensions (in first-seen
    # order, which decides `dominant_outlier_kind` on a tie), the pathology counts, the flagged count
    # per language, and the selector's picks.
    at("keyword_outliers")
    picks = _OutlierPicks()
    outlier_count: dict[int | None, int] = {}
    outlier_dims: dict[int | None, dict[str, int]] = {}
    pathology_by_source: dict[int, int] = {}
    lang_flagged: dict[str, int] = {}
    n_outliers = n_pathological = 0
    member = parts.open("keyword_outliers.jsonl")
    for rec in iter_outliers(stats, baselines, floor=floor):
        member.write(json.dumps(mask.row(rec), ensure_ascii=False).encode("utf-8") + b"\n")
        yield
        n_outliers += 1
        if n_outliers % _CHECK_EVERY == 0:
            tick()
        sid_ = rec["source_id"]
        outlier_count[sid_] = outlier_count.get(sid_, 0) + 1
        dims = outlier_dims.setdefault(sid_, {})
        for f in rec["flagged_dimensions"]:
            dims[f["dimension"]] = dims.get(f["dimension"], 0) + 1
        if rec["pathology_furniture_repetition"]:
            n_pathological += 1
            if sid_ is not None:
                pathology_by_source[int(sid_)] = pathology_by_source.get(int(sid_), 0) + 1
        lang_flagged[rec["language"]] = lang_flagged.get(rec["language"], 0) + 1
        picks.add(rec)
    parts.close("keyword_outliers.jsonl")
    yield

    # Layer C — per-source top-12 fingerprints (corpus_keywords, count-only), furniture detection.
    # The IN(...) is bounded by a seeded per-source sample (a top-12 furniture fingerprint is stable
    # over FINGERPRINT_SAMPLE_CAP articles) so a source with tens of thousands of articles can't blow
    # SQLite's variable limit; whether a source was sampled is disclosed per source.
    at("source_fingerprints")
    per_source_top: dict[int, list[str]] = {}
    # (term, normalized, articles, mentions) per fingerprint term: the four fields the member prints
    per_source_top_full: dict[int, list[tuple[Any, Any, Any, Any]]] = {}
    fingerprint_sampled: dict[int, bool] = {}
    # Audited sources only: a hazard feed's top keywords are legitimately "earthquake,
    # magnitude, region" every time, so letting it into the cross-source DF would teach the
    # furniture detector that real vocabulary is furniture.
    for sid, ids in audited_to_articles.items():
        tick()
        if len(ids) > FINGERPRINT_SAMPLE_CAP:
            fp_ids = sorted(random.Random(seed + sid).sample(list(ids), FINGERPRINT_SAMPLE_CAP))
            fingerprint_sampled[sid] = True
        else:
            fp_ids = list(ids)
            fingerprint_sampled[sid] = False
        ck = q.corpus_keywords(session, article_ids=fp_ids, limit=TOP_KEYWORDS)
        terms = ck.get("terms", [])
        per_source_top[sid] = [t["normalized"] for t in terms]
        per_source_top_full[sid] = [(t["term"], t["normalized"], t["articles"], t["mentions"]) for t in terms]
    # ``corpus_keywords`` hands the session's connection back between slices, so the sources' fields the
    # report prints are read here, after it, once: the ten columns it prints, for the sources that hold an
    # article (row 786: every source row was loaded whole). A source deleted since reads as unknown
    # (``src is None``). The corpus total counts every source row, as it did.
    n_sources = int(session.query(func.count(Source.id)).scalar() or 0)
    sources: dict[int, Any] = {}
    for chunk in _chunks(sorted(source_to_articles)):
        for row in session.query(
            Source.id, Source.domain, Source.feed_key, Source.source_type, Source.country, Source.language,
            Source.enabled, Source.status, Source.qualified_at, Source.qualification_criteria_version,
        ).filter(Source.id.in_(chunk)):
            sources[int(row.id)] = row
    # The cross-source document frequency and the cut that goes with it count OUTLETS: two feeds of one site are one
    # voice (R146), and a per-feed count made one publisher's template read as furniture across "unrelated sources".
    outlet_of = OutletMap(session).key
    cross_df = compute_cross_source_df(per_source_top, outlet_of)
    n_audited_outlets = count_outlets(per_source_top, outlet_of)
    furniture_ubiquity_cut = max(
        FURNITURE_MIN_SOURCES, int(round(FURNITURE_UBIQUITY_FRAC * n_audited_outlets))
    )
    flagged_sources, furniture_shares = flag_furniture_sources(
        per_source_top, cross_df, n_sources=n_audited_outlets
    )

    # Layer B — the three selectors + the union + the text sample
    at("sample")
    random_pick, skipped = select_random_per_source(source_to_articles, seed=seed)
    outlier_ids = picks.chosen()
    # `flagged_sources` is now always empty (the DF source flag is retired, F2), so this
    # contributes nothing. It is kept rather than deleted so the retirement is visible in the
    # sample's own vocabulary: `source_fingerprint` appearing with n=0 in the enrichment table
    # is the honest record of a selector that never selected.
    fingerprint_ids = select_source_fingerprint(flagged_sources, source_to_articles, seed=seed)
    cheap_ids = select_cheap_signals(session, audited_ids, check=check)
    sample_methods = build_sample_union(random_pick, outlier_ids, fingerprint_ids, cheap_ids)
    # Each record goes to the member as it is made; what the summary and the enrichment table read
    # of it (ids, selectors, whether it carried a pre-label) is kept, the text head is not.
    sampled_by_source: dict[int, list[tuple[int, list[str]]]] = {}
    sample_marks: list[tuple[list[str], bool]] = []
    member = parts.open("sample_articles.jsonl")
    for rec in iter_sample_records(
        session, sample_methods, newsletter_ids, include_newsletter_text=include_newsletter_text, check=check,
    ):
        member.write(json.dumps(mask.row(rec), ensure_ascii=False).encode("utf-8") + b"\n")
        yield
        sample_marks.append((rec["selection_method"], bool(rec["pre_label"])))
        if rec["source_id"] is not None:
            sampled_by_source.setdefault(rec["source_id"], []).append((rec["article_id"], rec["selection_method"]))
    parts.close("sample_articles.jsonl")
    yield

    # --- assemble the files ---
    at("per_source")
    observed = build_observed(
        cross_df=cross_df,
        furniture_ubiquity_cut=furniture_ubiquity_cut,
        # the pathological records only, as the two fields the rate reads (it counts them per source)
        outliers=[
            {"pathology_furniture_repetition": True, "source_id": sid}
            for sid, n in pathology_by_source.items() for _ in range(n)
        ],
        # The rate distribution is over AUDITED sources: an exempt source's 0.0 would pad the
        # distribution with sources that were never eligible to score anything else.
        source_to_articles=audited_to_articles,
        n_sources_with_fingerprint=count_outlets((sid for sid, t in per_source_top.items() if t), outlet_of),
        unit="outlets",
    )

    # One member at a time (a zip stream has one place to write): the sources are walked twice, in the
    # same order, once for each of the two per-source members.
    keywords_member = parts.open("per_source_keywords.jsonl")
    for done, sid in enumerate(sorted(source_to_articles), 1):
        if done % _CHECK_EVERY == 0:
            tick()
        src = sources.get(sid)
        keywords_member.write(json.dumps(mask.row({
            "source_id": sid,
            "domain": src.domain if src is not None else None,
            # ids above the shipped catalogue differ between instances; domain + feed_key joins them (a kept
            # pre-R628 key can hold a login: written masked, as every report writes it)
            "feed_key": shown_feed_key(src.feed_key) if src is not None else None,
            "source_type": src.source_type if src is not None else None,
            "top_keywords": [
                {"term": term, "normalized": normalized, "articles": articles,
                 "mentions": mentions,
                 "cross_source_df": cross_df.get(normalized, 0)}
                for term, normalized, articles, mentions in per_source_top_full.get(sid, [])
            ],
            "metric_distributions": stats.source_distributions(sid),
            "furniture_share": furniture_shares.get(sid, 0.0),
            "flagged_furniture": sid in flagged_sources,
            "fingerprint_sampled": fingerprint_sampled.get(sid, False),
        }), ensure_ascii=False).encode("utf-8") + b"\n")
        yield
    parts.close("per_source_keywords.jsonl")
    yield

    summary_member = parts.open("per_source_summary.jsonl")
    for done, (sid, ids) in enumerate(sorted(source_to_articles.items()), 1):
        if done % _CHECK_EVERY == 0:
            tick()
        src = sources.get(sid)
        n_src_outliers = outlier_count.get(sid, 0)
        # dominant outlier kind = the most common flagged dimension for this source
        dim_counts = outlier_dims.get(sid, {})
        dominant = max(dim_counts, key=lambda k: dim_counts[k]) if dim_counts else None
        summary_member.write(json.dumps(mask.row({
            "source_id": sid,
            "domain": src.domain if src is not None else None,
            # ids above the shipped catalogue differ between instances; domain + feed_key joins them (a kept
            # pre-R628 key can hold a login: written masked, as every report writes it)
            "feed_key": shown_feed_key(src.feed_key) if src is not None else None,
            "source_type": src.source_type if src is not None else None,
            "country": src.country if src is not None else None,
            "language": src.language if src is not None else None,
            "enabled": bool(src.enabled) if src is not None and src.enabled is not None else None,
            "is_newsletter": sid in newsletter_ids,
            "article_count": len(ids),
            # F4: an exempt source is REPORTED but not ratio-judged, and says which it is.
            # A zero outlier_rate that means "not measured" must not read like a clean bill
            # of health -- that is the same missing-vs-zero confusion the exemption exists to
            # end, so the counts are null rather than 0 when nothing was assessed.
            "ratio_audited": sid in audited_ids,
            "provenance_class": provenance_of(
                src.domain if src is not None else None, src.source_type if src is not None else None
            ),
            "outlier_count": n_src_outliers if sid in audited_ids else None,
            "outlier_rate": (
                round(n_src_outliers / len(ids), 4) if (ids and sid in audited_ids) else None
            ),
            "dominant_outlier_kind": dominant,
            # KEYWORD-INDEX COVERAGE for this source. Every ratio above is computed over the
            # keyword tables, so a source whose articles carry no mentions has an outlier_rate
            # that describes the INDEX, not the source -- and reads as 0.0, i.e. clean.
            "n_indexed": src_indexed.get(sid, 0),
            "pct_indexed": (round(100.0 * src_indexed.get(sid, 0) / len(ids), 2) if ids else 0.0),
            # LISTING-SHAPED URLs (2026-08-11). Absolute, language-agnostic, and computed from a
            # column the pass already reads -- so it works on the sources with no keyword index at
            # all, which is where every ratio above goes silent. A rate, not a verdict: it is the
            # per-source view the export previously could not give, because one random article per
            # source cannot measure a per-source rate.
            "listing_url_count": src_listing.get(sid, 0),
            "listing_url_rate": (round(src_listing.get(sid, 0) / len(ids), 4) if ids else 0.0),
            # The QUALIFICATION STAMP, so the two gates' outputs finally meet in one file: an
            # analyst can ask whether qualified sources actually produce better articles than
            # unqualified ones. Descriptive columns copied verbatim -- this export never writes.
            "qualification_status": src.status if src is not None else None,
            "qualified_at": (
                src.qualified_at.isoformat()
                if src is not None and src.qualified_at is not None else None
            ),
            "qualification_criteria_version": (
                src.qualification_criteria_version if src is not None else None
            ),
            "sampled_articles": [
                {"article_id": aid_, "selection_method": methods}
                for aid_, methods in sampled_by_source.get(sid, [])
            ],
        }), ensure_ascii=False).encode("utf-8") + b"\n")
        yield
    parts.close("per_source_summary.jsonl")
    yield

    # per-language health (doubles as keyword-engine QA)
    at("manifest")
    per_language_health: dict[str, dict] = {}
    for lang, n in sorted(lang_n.items()):
        flagged_here = lang_flagged.get(lang, 0)
        unseg = lang in UNSEGMENTED
        indexed_here = lang_indexed.get(lang, 0)
        per_language_health[lang] = {
            "n": n,
            "n_indexed": indexed_here,
            # KEYWORD-INDEX COVERAGE — read this BEFORE pct_flagged. All four metrics are
            # ratios over the keyword tables, so an article with no mentions contributes a
            # structural zero, not a measurement. When coverage is low the cohort's
            # mention_density/vocab_sparsity p90 are BOTH 0.0, and "above p90" degenerates
            # into "has any keyword at all" -- so pct_flagged stops being a statement about
            # article quality and becomes a restatement of this column. On the 2026-08-11
            # field export the two agreed to two decimals in every assessed language except
            # `unknown`, the only cohort whose p90 was non-zero. Publishing coverage beside
            # the flag rate is what lets a reader tell those two readings apart at a glance
            # instead of inferring it from the n's of two different distributions.
            "pct_indexed": round(100.0 * indexed_here / n, 2) if n else 0.0,
            "unsegmented": unseg,
            "assessed": not unseg,
            # NOT-ASSESSED for an unsegmented language: pct_flagged is null (not 0% and not 100%) —
            # all four keyword-stat metrics are unreliable without a segmenter, so no article here
            # is flagged. This is honest "we can't measure it", never "it's clean" or "it's broken".
            "pct_flagged": None if unseg else (round(100.0 * flagged_here / n, 2) if n else 0.0),
            "metric_distributions": baselines.get(lang, {}),
            "note": ("NOT ASSESSED — all four keyword-stat metrics are unreliable for an "
                     "unsegmented language (word_count is meaningless AND keyword extraction is "
                     "degenerate without a segmenter). Flags are suppressed here; use a segmenter "
                     "to assess zh/ja/th." if unseg else None),
        }

    from src.briefing.typed_text import (
        FILES_STILL_NAME,  # here: src.briefing's package imports the analytics
    )

    manifest = {
        "schema": SCHEMA,
        "still_names": FILES_STILL_NAME,
        **mask.manifest(),
        "generated_at": generated_at,
        "temporary": True,
        "provenance": "deduced · not a verdict · propose, never auto-apply · EXPORT-ONLY, no writes",
        "corpus_totals": {
            "sources": n_sources,
            "sources_with_articles": len(source_to_articles),
            "sources_sampled_random": len(random_pick),
            "sources_skipped_zero_articles": skipped,
            # `articles` stays the corpus total a reader expects; the ratio audit's own
            # denominator is reported beside it rather than substituted for it. Printing only
            # the audited count under the name "articles" would be the same missing-vs-zero
            # confusion the exemption exists to end -- the reader could not tell a smaller
            # corpus from a narrower audit.
            "articles": sum(len(ids) for ids in source_to_articles.values()),
            "articles_ratio_audited": len(stats),
            # KEYWORD-INDEX COVERAGE, corpus-wide. Read this FIRST: every ratio in this bundle
            # is computed over the keyword tables, so this is the fraction of the corpus the
            # whole Layer-A analysis can actually see. When it is low, a cohort's
            # mention_density/vocab_sparsity p90 are both 0.0 and "above p90" degenerates into
            # "has any keyword at all" -- the flag rate then restates coverage instead of
            # measuring quality, and no threshold in `observed` can be calibrated on it.
            "articles_keyword_indexed": n_indexed,
            "pct_articles_keyword_indexed": (
                round(100.0 * n_indexed / len(stats), 2) if len(stats) else 0.0
            ),
            # Articles whose URL is listing-shaped ABOVE the ingest gate's body guard -- the
            # population classify_index_page reports. A LOWER BOUND (see its own caveat).
            "articles_listing_shaped_url": n_listing,
            # THE FINDING. The conjunction (high mention_density AND low type_token AND high
            # single_kw_dominance) is the actual nav-DOM "Share Now x30" signature, and it is
            # the ONLY article-level quantity that feeds an extraction-failure verdict. On the
            # operator's 2026-08-03 corpus it was 24 of 34,263 -- and it was buried inside the
            # number below rather than reported.
            "pathological_articles": n_pathological,
            # RENAMED 2026-08-03 from `flagged_articles`, which read as a finding and is not one.
            # It counts articles in the tail of at least one of 4 ratios, at p10/p90 -- so ~10%
            # of the corpus per tail BY THE DEFINITION OF A PERCENTILE. Measured across both
            # field exports, all eight buckets landed within 2% of each other and the rate was
            # ~42% in EVERY language from n=270 to n=21,343. A real quality signal varies with
            # the data; this cannot, because it is a restatement of "10% of things are in the
            # top decile". The number is not wrong, it is EMPTY -- and it is genuinely useful
            # as what it actually is: the frame the review sample is drawn from.
            "outlier_sampling_frame": n_outliers,
            "furniture_flagged_sources": len(flagged_sources),
            "sampled_articles": len(sample_marks),
        },
        # WHAT THIS AUDIT DELIBERATELY DID NOT JUDGE (F4, 2026-08-03). Counted rather than
        # silently dropped: an exemption nobody can see is indistinguishable from a gap.
        "excluded_from_audit": {
            "sources_by_provenance_class": excluded_by_class,
            "quarantined_articles": quarantined_excluded,
            "note": (
                "sources whose provenance class is not a scraped web article (hazard, law, "
                "wikipedia, newsletter, statistics) are exempt from the keyword-ratio cohorts: "
                "their ratios are legitimately unlike journalism, so measuring them against a "
                "news cohort describes the CHANNEL rather than the extraction, and it distorts "
                "the baseline every other source is judged against. Quarantined articles are "
                "excluded because the article gate already condemned them -- counting them "
                "toward their source's verdict would let one gate's finding bias the other's. "
                "Neither exclusion changes any source's status."
            ),
        },
        # WHAT THE DATA ACTUALLY RANGED OVER (2026-08-03). Every threshold in `config` was
        # printed without the distribution it was meant to cut, so a reader could not tell that
        # `furniture_ubiquity_cut: 137` sits above every observation in the corpus without
        # recomputing it from a 5,484-line file. A threshold no observation can reach should say
        # so in the artifact that reports it -- that is what turns the next export into a
        # measurement rather than a re-run.
        "observed": observed,
        # F3: each selector's own hit-rate against the unbiased control, so the next export
        # MEASURES its selectors instead of assuming them. `keyword_outlier` costs ~90% of the
        # review budget for 1.64x chance on the field corpus; `cheap_signal` selects on the
        # metadata that measurably out-performed it, at no decrypt cost.
        "selector_enrichment": selector_enrichment(
            {"selection_method": methods, "pre_label": labelled} for methods, labelled in sample_marks
        ),
        "config": {
            "seed": seed, "cohort_floor": floor, "tail_high_p": TAIL_HIGH_P, "tail_low_p": TAIL_LOW_P,
            "text_head_chars": TEXT_HEAD_CHARS, "top_keywords": TOP_KEYWORDS,
            "outlier_cap_per_dim_per_source": OUTLIER_CAP_PER_DIM_PER_SOURCE,
            "include_newsletter_text": include_newsletter_text,
            "furniture_ubiquity_frac": FURNITURE_UBIQUITY_FRAC,
            "furniture_min_sources": FURNITURE_MIN_SOURCES,
            "furniture_unit": "outlets",  # the cut and the DF count distinct outlets, not feed rows
            "furniture_ubiquity_cut": furniture_ubiquity_cut,  # a term topping >= this many outlets
            "furniture_share_threshold": FURNITURE_SHARE_THRESHOLD,
            "fingerprint_sample_cap": FINGERPRINT_SAMPLE_CAP,
        },
        "method": {
            "mention_density": "total_keyword_mentions / word_count (count-only)",
            "type_token": "distinct_keywords / total_mentions",
            "vocab_sparsity": "distinct_keywords / word_count",
            "single_kw_dominance": "max_single_keyword_mentions / total_mentions",
            "baselines": "robust median + MAD + p10/p50/p90/p99 per language cohort (n>=floor)",
            "furniture": "cross-source DF-ubiquity of top keywords (no hand-denylist)",
            "sample": "union of random_per_source (control) + keyword_outlier + source_fingerprint",
        },
    }

    parts.put("per_language_health.json", _json(per_language_health))
    parts.put("README.md", _readme())
    parts.put("manifest.json", _json(manifest))  # last: see ZIP_MEMBER_ORDER
    yield


def _covers() -> str:
    """R1046 (row 1082): ``library_covers`` for a file built from the articles (imported here, when a file is made)."""
    from src.analytics.split_gate import covers

    return covers()
