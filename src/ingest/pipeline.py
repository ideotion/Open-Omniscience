"""
Ingestion pipeline: ethical fetch -> extract -> dedup -> store with provenance.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

This is the spine of the product: it turns a source (an RSS feed or a single URL)
into deduplicated, provenance-tagged Article rows in the unified store. Every step
either succeeds explicitly or reports a typed failure -- there is no double-fetch,
no raw-requests bypass, and no silently-stored junk.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from sqlalchemy import Row
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.database.models import Article, FeedFetchState, Source
from src.ingest.dedup_front import (
    answered_today,
    mark_stored,
    note_answered,
    seen_canonical_url,
    seen_content_hash,
)
from src.monitoring.secret_scrub import log_failure, record_text

if TYPE_CHECKING:
    from src.custody.log import CustodyLog


# --------------------------------------------------------------------------- #
# Per-feed de-churn backoff (field log finding F, 2026-06-13)
# --------------------------------------------------------------------------- #
# Some servers IGNORE conditional-GET headers (ETag / If-Modified-Since) and
# return a full 200 every pass even when nothing changed (~93% duplicate rate at
# 1-minute intervals). When a 200 fetch yields ZERO new articles we delay this
# ONE feed's next re-check by a CAPPED, TEMPORARY, SELF-RESETTING amount.
#
# This is a transport DE-CHURN, never an exclusion (maintainer: "no source
# starved, no selection made; ordering != exclusion"). The cap guarantees the
# feed is ALWAYS re-checked within ``BACKOFF_CAP_S`` (~6 h); ANY new article, a
# 304 (the server says unchanged honestly), or the first read after failed checks
# resets the counter and clears the skip deadline immediately. A FAILED fetch
# advances it like a quiet 200 (row 454): a feed that fails every pass is asked
# again on the same capped schedule, never dropped and never hammered. The state is stored (never hidden)
# so the task manager / diagnostics can show "backed off until T".
#
# delay = min(BACKOFF_BASE_S * 2 ** (consecutive_unchanged - 1), BACKOFF_CAP_S)
# so the 1st no-new-content 200 waits BASE, then 2*BASE, 4*BASE, ... up to CAP.
#
# Both bounds are overridable by env so an operator can widen, narrow, or disable
# the backoff. Default ON. Set OO_FEED_BACKOFF=0 to disable (no skip deadline is
# ever written; the counter still records for diagnostics).
def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.getenv(name, ""))
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


# Base delay after the FIRST all-duplicate 200 (5 min): well above the 1-minute
# hammering the field log saw, small enough that a feed that just went quiet is
# rechecked soon.
BACKOFF_BASE_S: float = _env_float("OO_FEED_BACKOFF_BASE_S", 300.0)
# Hard ceiling (~6 h): a feed is NEVER skipped longer than this, so it can never
# be starved. The exponential growth is clamped here.
BACKOFF_CAP_S: float = _env_float("OO_FEED_BACKOFF_CAP_S", 6 * 3600.0)
# Cap the exponent so 2 ** consecutive_unchanged can't overflow before the min().
_BACKOFF_MAX_EXP = 20


def _backoff_enabled() -> bool:
    return os.getenv("OO_FEED_BACKOFF", "1") != "0"
from src.ingest import (
    CrawlDelayDeferred,
    EthicalFetcher,
    FetchError,
    RobotsDisallowed,
    RobotsUnavailable,
    fetch_mode_changed_since,
    kill_switch_active,
    kill_switch_engaged_since,
    kill_switch_epoch,
    outcome_history,
    transport_stopped,
)
from src.ingest.extract import extract_article
from src.ingest.feed_entry_date import entry_date
from src.ingest.feed_reader import read_feed
from src.ingest.fetch_verdict import (
    KILL_SWITCH_REFUSAL,
    classify_fetch_failure,
    failure_url,
    fetch_reason_key,
)
from src.ingest.furniture import (
    door_paywall_verdict,
    strip_closing_tail,
    strip_furniture,
    trim_closing_tail_enabled,
)
from src.ingest.host_mismatch import check_host
from src.ingest.non_article import (
    _ARTICLE_MIN_WORDS,
    NonArticleVerdict,
    classify_non_article,
    effective_word_count,
    skip_non_articles_enabled,
)
from src.ingest.page_notices import PHP_ERROR_ONLY, is_code_title, strip_leading_nav, strip_notices
from src.ingest.publish_zone import place_naive_publish_time
from src.ingest.title_site_name import declared_site_names, site_names, strip_site_name
from src.utils.url_utils import (
    canonicalize_url,
    fetched_host,
    generate_content_hash,
    is_equivalent_domain,
    normalize_domain,
    url_v1_canonical,
)

# The floor extract_article holds a body to (its _MIN_BODY_CHARS; kept apart because only extract_article may be
# imported from that module): what is left after the notices and a menu run go must still clear it.
MIN_BODY_CHARS = 200


class IngestResult(str, Enum):
    STORED = "stored"
    DUPLICATE = "duplicate"
    BLOCKED_ROBOTS = "blocked_robots"
    ROBOTS_UNAVAILABLE = "robots_unavailable"
    FETCH_FAILED = "fetch_failed"
    # S04-13 S2 (Q1013 = a). The host declared a Crawl-delay whose next allowed
    # moment is further out than we will wait inline. ITS OWN BUCKET, deliberately
    # not folded into FETCH_FAILED: nothing failed and nothing is wrong with the
    # source -- it asked to be left alone for a while and we agreed. Counting a
    # deferral as a failure would feed the source-quality auditor and the
    # qualification ladder a verdict about a host that was never judged, which is
    # the recorded "we could not decide is not a decision" defect.
    CRAWL_DELAY_DEFERRED = "crawl_delay_deferred"
    EXTRACT_FAILED = "extract_failed"
    # Skipped by the non-article filter (nav/index/tag/tool/wall page) — a distinct, counted
    # outcome (never a silent drop), reversible via OO_SKIP_NON_ARTICLES. See ingest/non_article.py.
    NON_ARTICLE = "non_article"
    # P1.8 collector write batching: buffered for the next batched commit —
    # a TRANSIENT state, never a final tally line (the batch's flush resolves
    # it to stored/duplicate/errors, which the caller merges).
    STAGED = "staged"


@dataclass
class IngestOutcome:
    url: str
    result: IngestResult
    article_id: int | None = None
    detail: str | None = None


def ingest_url(
    session: Session,
    source: Source,
    url: str,
    *,
    fetcher: EthicalFetcher,
    batch=None,
    feed_entry_date: datetime | None = None,
) -> IngestOutcome:
    """Fetch, extract, dedup and store a single article URL.

    Deduplication is by canonical URL (cheap, pre-fetch) and by content hash
    (post-extract, catches the same article served at different URLs).
    ``batch`` (an :class:`~src.ingest.batch.ArticleBatch`, P1.8) buffers the
    store for a batched commit instead of committing per article.
    ``feed_entry_date`` (row 457, R847) is the date the feed entry gave this item, kept only if the page has none of its own.
    """
    canonical = canonicalize_url(url)

    if _canonical_stored(session, url, canonical) or (
        batch is not None and batch.has_canonical(canonical)
    ):
        return IngestOutcome(url, IngestResult.DUPLICATE, detail="canonical url already stored")
    if answered_today(canonical):
        return IngestOutcome(url, IngestResult.DUPLICATE, detail="this address led to a stored article earlier today")

    try:
        fetched = fetcher.fetch(url, require_html=True)
    except RobotsDisallowed as exc:
        return IngestOutcome(url, IngestResult.BLOCKED_ROBOTS, detail=record_text(exc, typed=False))
    except RobotsUnavailable as exc:
        return IngestOutcome(url, IngestResult.ROBOTS_UNAVAILABLE, detail=record_text(exc, typed=False))
    # BEFORE the generic FetchError below, which is its base class -- ordering is the
    # whole mechanism here, and reversing it would silently re-file every deferral as
    # a source failure with nothing to show it had happened.
    except CrawlDelayDeferred as exc:
        return IngestOutcome(url, IngestResult.CRAWL_DELAY_DEFERRED, detail=record_text(exc, typed=False))
    except FetchError as exc:
        return IngestOutcome(url, IngestResult.FETCH_FAILED, detail=record_text(exc, typed=False))

    return store_fetched(session, source, fetched, batch=batch, feed_entry_date=feed_entry_date)


def store_fetched(
    session: Session, source: Source, fetched, *, batch=None, feed_entry_date: datetime | None = None
) -> IngestOutcome:
    """Extract, dedup and store an already-fetched page.

    Split out of :func:`ingest_url` so callers that have *already* fetched a page
    (notably the recursive crawler, which harvests links from the same bytes) can
    store it without a second network round-trip -- preserving the "one fetch per
    URL" invariant. ``fetched`` is an :class:`~src.ingest.FetchResult`.

    ``batch`` (P1.8 collector write batching): when given, the extracted
    article is STAGED for the batch's next batched commit instead of paying
    three gate windows here — the outcome is :attr:`IngestResult.STAGED` and
    the final disposition (stored/duplicate) lands in ``batch.tally`` at
    flush. ``None`` (every non-collector caller) keeps the legacy per-article
    path byte-identical.

    ``feed_entry_date`` (row 457, R847): the date the feed entry that listed this page gave it. Kept, in its own column, only
    when the page has no date of its own; it never becomes ``published_at``.
    """
    doc = extract_article(fetched.content, url=fetched.final_url)
    if doc is None:
        detail = _extract_failed_detail(fetched)
        # trafilatura's own "discarding data" line carries no URL, so ours does (F11, 2026-11-07): without it a run of
        # failures on one site cannot be told from a run of listing pages.
        # No query string or fragment: a query can carry a token.
        logging.getLogger(__name__).info("extract failed for %s: %s", _url_without_query(fetched.final_url), detail)
        return IngestOutcome(fetched.requested_url, IngestResult.EXTRACT_FAILED, detail=detail)

    # Row 803: a site name glued to the title ("Headline | Outlet") goes, only when it equals a name the site provably has.
    # A leading name is cut only when the catalogue or the page declares it, never from the host alone.
    source_name, page_site_name = getattr(source, "name", None), getattr(doc, "site_name", None)
    doc.title = strip_site_name(
        doc.title,
        site_names(source_name=source_name, site_name=page_site_name, url=fetched.final_url,
                   domain=getattr(source, "domain", None)),
        leading=declared_site_names(source_name=source_name, site_name=page_site_name),
    )
    # Row 804: a publication time the page wrote without an offset is read in the source's zone when that zone is certain;
    # otherwise, or when that reading would be after the fetch, it stays as written and is read as UTC (no field marks its
    # zone as unknown).
    if getattr(doc, "published_without_offset", False):
        doc.published_at = place_naive_publish_time(
            doc.published_at, getattr(source, "country", None), fetched_at=getattr(fetched, "fetched_at", None),
        )

    # Drop ad-placeholder and app-banner LINES before judging and hashing, so the stored body (and
    # its content hash, which fixity re-computes from the stored text) is the article, not the page
    # furniture. Only matched lines go; no-op when none. Off with OO_SKIP_NON_ARTICLES=0.
    if skip_non_articles_enabled():
        doc.text, _ = strip_furniture(doc.text)
        if not doc.text.strip():
            return IngestOutcome(
                fetched.requested_url, IngestResult.EXTRACT_FAILED, detail="body was only page furniture"
            )
        # Server error dumps, "requires JavaScript" and Flash player notices (field report 2026-11-14,
        # row 66): their LINES go, and a page that was little else is not an article. A counted
        # outcome with its reason, like every other non-article skip.
        stripped, notices = strip_notices(doc.text)
        body = doc.text.strip()
        if notices and len(stripped) < MIN_BODY_CHARS and len(body) - len(stripped) >= len(stripped):
            # The notices were most of the page and what is left is no body: not an article.
            kinds = ", ".join(f"{kind} x{n}" for kind, n in sorted(notices.items()))
            logging.getLogger(__name__).info(
                "skipping non-article (page_notice) from %s: %s", source.domain, failure_url(fetched.final_url)
            )
            return IngestOutcome(
                fetched.requested_url, IngestResult.NON_ARTICLE,
                detail=f"body was only page notices ({kinds}), not article text",
            )
        # In an article, only a server's error dump goes: "Gmail now requires JavaScript to load." reads
        # exactly like a notice, so JavaScript and Flash lines are judged only as the whole page above.
        stripped, notices = strip_notices(doc.text, kinds=PHP_ERROR_ONLY)
        if notices and len(stripped) >= MIN_BODY_CHARS:
            logging.getLogger(__name__).info(
                "removed a server error dump (%d lines) from %s: %s",
                sum(notices.values()), source.domain, failure_url(fetched.final_url),
            )
            doc.text = stripped
        doc.text, nav_entries = strip_leading_nav(doc.text, keep_min_chars=MIN_BODY_CHARS)
        if nav_entries:
            logging.getLogger(__name__).info(
                "removed a leading menu run (%d entries) from %s: %s",
                nav_entries, source.domain, failure_url(fetched.final_url),
            )
        if is_code_title(doc.title):
            # A title that is JavaScript is no title: store none rather than code. The body is judged as usual.
            logging.getLogger(__name__).info(
                "dropped a code title from %s: %s", source.domain, failure_url(fetched.final_url)
            )
            doc.title = None

    # Stop non-articles (nav / index / tag / tool / consent-wall pages) at the door — the
    # source-quality recall-gap fix. High-precision + reversible (OO_SKIP_NON_ARTICLES=0 disables);
    # a skip is a distinct COUNTED outcome + a log line, never a silent drop. Runs before dedup/
    # stage so it applies to both the batch and the direct path.
    if skip_non_articles_enabled():
        words = effective_word_count(doc.text)
        verdict = classify_non_article(
            fetched.final_url, title=doc.title, text=doc.text, word_count=words,
            language=doc.language or source.language, door=True,
        )
        if verdict is None and words < _ARTICLE_MIN_WORDS:
            # Row 806 (docket row 453, the maintainer's decision of 2026-12-06): a THIN body that is a
            # subscriber prompt with no sentence of article text is refused here, counted as a
            # non-article with the stub rule's reason ("paywall_stub" in the log). The prompt needs a
            # listed phrase on a line of at most the phrase plus 2 words, and no sentence beside it (a
            # 4+ word line ending in a full stop, 6+ words of other text). Words are counted per script
            # (row 805). Menu pages are NOT refused here (real short articles read as menus; the
            # opt-in quarantine job keeps that rule). New pages only.
            stub = door_paywall_verdict(doc.text)
            if stub is not None:
                verdict = NonArticleVerdict(*stub)
        if verdict is not None:
            logging.getLogger(__name__).info(
                "skipping non-article (%s) from %s: %s",
                verdict.signal, source.domain, failure_url(fetched.final_url),  # its login masked (the R628 reads, nit d)
            )
            return IngestOutcome(
                fetched.requested_url, IngestResult.NON_ARTICLE, detail=verdict.reason
            )

    # Row 815: closing call lines ("Follow us on WhatsApp") at the END of the body go AFTER the
    # door's verdict (judged on the body as extracted) and before the hash; only when an article with a sentence line and
    # MIN_BODY_CHARS remains. New pages only. Off with OO_TRIM_CLOSING_TAIL=0 (or with the whole door, OO_SKIP_NON_ARTICLES=0).
    if skip_non_articles_enabled() and trim_closing_tail_enabled():
        doc.text, tail_lines = strip_closing_tail(doc.text, keep_min_chars=MIN_BODY_CHARS)
        if tail_lines:
            logging.getLogger(__name__).info(
                "removed a closing tail (%d lines) from %s: %s",
                tail_lines, source.domain, failure_url(fetched.final_url),
            )

    content_hash = generate_content_hash(doc.text)
    # In-batch dedup FIRST, on the actual unique column (the email-import
    # lesson: two pages serving the same body in ONE uncommitted batch would
    # collide at flush on UNIQUE articles.hash).
    if batch is not None and batch.has_hash(content_hash):
        return IngestOutcome(
            fetched.requested_url, IngestResult.DUPLICATE, detail="content hash already staged"
        )
    # Prefer the page's declared canonical link when it can name this page (row 808); else the final fetched URL.
    canonical_final = canonicalize_url(canonical_naming_page(doc.canonical_url, fetched.final_url))
    if _exists(session, hash=content_hash):
        if _exists(session, canonical_url=canonical_final):  # equal text alone may be a notice many addresses show for an hour
            note_answered(canonicalize_url(fetched.requested_url), canonical_final)
        return IngestOutcome(
            fetched.requested_url, IngestResult.DUPLICATE, detail="content hash already stored"
        )

    # The feed's date for this item, only for a page that gave none of its own (R847: a fallback, never a second opinion).
    feed_date = feed_entry_date if doc.published_at is None else None
    if batch is not None:
        batch.stage(fetched, doc, canonical_final, content_hash, feed_entry_published_at=feed_date)
        return IngestOutcome(
            fetched.requested_url, IngestResult.STAGED, detail="buffered for a batched commit"
        )
    now = datetime.now(UTC)
    article = Article(
        url=fetched.requested_url,
        canonical_url=canonical_final,
        source_id=source.id,
        title=doc.title,
        content=doc.text,
        published_at=doc.published_at,
        feed_entry_published_at=feed_date,
        language=doc.language or source.language,
        hash=content_hash,
        author=doc.author,
        word_count=len(doc.text.split()),
        created_at=now,
        updated_at=now,
        # Source IP provenance (Slice 6a): the server we connected to (clearnet) or an
        # honest "unavailable (proxy/Tor)" reason. Our vantage point, not the origin.
        server_ip=getattr(fetched, "server_ip", None),
        server_ip_reason=getattr(fetched, "server_ip_reason", None),
        ip_observed_at=fetched.fetched_at,
        # Where the page came from, after its redirects (queue item 61): a feed item's link may have led to another site.
        fetched_host=fetched_host(fetched.final_url),
    )
    session.add(article)
    try:
        session.commit()
    except IntegrityError:
        # Another entry in the same loop (or a concurrent writer) inserted the same
        # content hash between the _exists check and here. Roll back so the loop
        # continues, and report the duplicate rather than aborting the batch.
        session.rollback()
        return IngestOutcome(
            fetched.requested_url,
            IngestResult.DUPLICATE,
            detail="content hash already stored (race)",
        )
    # C12: populate the dedup front now that the store is CONFIRMED -- a
    # near-future re-check of the same URL/hash (the field-measured
    # re-served-feed-item case) becomes an instant front hit.
    mark_stored(canonical_url=canonical_final, content_hash=content_hash)
    note_answered(canonicalize_url(fetched.requested_url), canonical_final)
    _maybe_record_custody(article)
    _maybe_index_keywords(session, article, source)
    _maybe_index_links(session, article, fetched.content, fetched.final_url)
    return IngestOutcome(fetched.requested_url, IngestResult.STORED, article_id=article.id)


def _maybe_index_keywords(session: Session, article: Article, source: Source) -> None:
    """Best-effort keyword/entity indexing on ingest (fast baseline extractor).

    Fail-open and isolated: indexing must never break ingestion, so any error is
    swallowed (and logged) and the already-committed article is untouched. Disable
    with OO_NO_INDEX=1. City is taken from the source's metadata when known
    (the reliable "source-based" location signal).
    """
    import os

    if os.getenv("OO_NO_INDEX") == "1":
        return
    try:
        from src.analytics.extract import get_extractor
        from src.analytics.store import index_article, source_city
        from src.database.write import run_write_with_retry

        city = source_city(source)

        # The single-writer gate (keystone #1) serialises writers so a lock should
        # never occur; this retry is belt-and-braces for a transient lock (gate
        # disabled, a restore's FTS rebuild racing the live engine, etc.) so the
        # already-fetched article never loses its keyword/when/where/who indexing
        # to a dropped transaction (field log 2026-06-17: 62 such losses, pre-gate).
        # index_article is idempotent (it rewrites the difference), so a rollback + re-run
        # reproduces the full result.
        extractor = get_extractor("baseline")
        run_write_with_retry(
            lambda: index_article(
                session, article, extractor=extractor, country=source.country, city=city
            ),
            session=session,
            label=f"index_article[{article.id}]",
        )
    except Exception as exc:  # noqa: BLE001 - analytics is auxiliary; never fail ingestion
        session.rollback()
        import logging

        log_failure(logging.getLogger(__name__), "keyword indexing on ingest failed", exc, level=logging.WARNING)


def _maybe_index_links(session: Session, article: Article, html: str | None, base_url: str) -> None:
    """Best-effort extraction of outbound EXTERNAL links into ``article_links``.

    Powers co-citation analysis ("which articles cite the same source", "most-cited
    links") — see docs/DESIGN.md. Fail-open and isolated like
    keyword indexing: never breaks ingestion. Only genuine *external* links are kept
    — internal navigation, images, ads, social and trackers are excluded, in line
    with docs/ROADMAP.md. De-duplicated per article and capped. Disable with
    OO_NO_INDEX=1.
    """
    import os

    if os.getenv("OO_NO_INDEX") == "1" or not html:
        return
    try:
        from src.database.models import ArticleLink
        from src.database.write import run_write_with_retry
        from src.services.link_analyzer import LinkExtractor

        links = LinkExtractor().extract_links(html, base_url=base_url, article_id=article.id)

        def _build_rows() -> list[ArticleLink]:
            # Rebuilt inside the retry's work callable: a rollback on a transient
            # lock expunges pending objects, so the rows must be fresh each attempt.
            seen: set[str] = set()
            out: list[ArticleLink] = []
            for ln in links:
                if ln.get("link_type") != "external":
                    continue
                nu = ln.get("normalized_url") or ln.get("url")
                if not nu or nu in seen:
                    continue
                seen.add(nu)
                ltext = ln.get("link_text") or None
                out.append(
                    ArticleLink(
                        article_id=article.id,
                        url=(ln.get("url") or nu)[:1000],
                        normalized_url=nu[:1000],
                        link_text=ltext[:500] if ltext else None,
                        position=ln.get("position"),
                        link_type="external",
                    )
                )
                if len(out) >= 300:  # guard against pathological link-farm pages
                    break
            return out

        def _work() -> None:
            rows = _build_rows()
            if rows:
                session.add_all(rows)
                session.commit()

        # Belt-and-braces retry (the single-writer gate makes a lock unlikely, but
        # a dropped transaction here lost link indexing 87× in the 2026-06-17 field
        # log). A lock fails the commit atomically (nothing persisted), so a
        # rollback + rebuild is collision-free.
        run_write_with_retry(_work, session=session, label=f"index_links[{article.id}]")
    except Exception as exc:  # noqa: BLE001 - link analysis is auxiliary; never fail ingestion
        session.rollback()
        import logging

        log_failure(logging.getLogger(__name__), "link indexing on ingest failed", exc, level=logging.WARNING)


class _CustodyBatch:
    """The custody log of ONE flush: opened when the first entry is written, closed when the ``with`` block ends.

    A custody log is a keyed connection to ``custody_log.db``, and opening one costs a key derivation (163 ms of thread CPU,
    median of 20 on one pinned core, range 158-208 ms, measured with a script that is in the project files and not in the repo); a flush stores up to
    ``collect_batch_size()`` articles one after another on one thread, and before this each of them opened its own. THE
    LIFETIME IS THE BLOCK: no module state, no attribute of another object, and the key and the signer die with the block
    instead of living for a thread. A log fixes three things when it is opened, so each entry compares them with what it is
    about to be written under (the custody settings it was just read with: the anchoring mode and the PQC flag, and
    whether the process still has a passphrase) and a log opened under different ones is dropped first: an operator who
    withdraws OpenTimestamps consent, or a crypto-erase that clears the passphrase, mid-flush takes effect at the next
    entry, as it did when every entry opened its own. A write that failed leaves the connection in an unknown state, so
    :meth:`drop` closes it and the next entry opens a fresh one. A batch belongs to the thread that made it.
    """

    def __init__(self) -> None:
        self._log: CustodyLog | None = None
        self._opened_under: tuple | None = None
        self.opened = 0  # logs this batch has opened (a reading, for the tests)
        self.refused_offline = 0  # entries the kill switch refused (R618): owed, and logged ONCE when the block ends
        self.settings_unreadable = 0  # entries owed because the custody settings could not be read: logged ONCE too
        self.pqc_unavailable = 0  # entries owed because post-quantum signing is on and its library is missing: ONCE too

    @staticmethod
    def _under(prefs) -> tuple:
        from src.database.connect import get_passphrase

        return (prefs.anchoring_mode, bool(prefs.pqc_enabled), get_passphrase() is not None)

    def log(self, prefs) -> CustodyLog:
        """The batch's log for an entry written under ``prefs`` (the custody settings read for it): opened now if it is not
        open, or if it was opened under other settings. Raises what opening it raises; the caller owns the failure."""
        under = self._under(prefs)
        if self._log is not None and (under != self._opened_under or self._log.replaced()):
            # Other settings, another key, or (row 148) the log's file was replaced since it was opened (it was encrypted): the
            # old connection would be refused, so a fresh one is opened. A swap that falls after this check is refused at the
            # write instead, and that entry is owed, as any refused entry is.
            self.drop()
        if self._log is None:
            from src.custody.log import CustodyLog

            self._log = CustodyLog()
            self._opened_under = under
            self.opened += 1
        return self._log

    def drop(self) -> None:
        """Close the log and forget it; the next :meth:`log` opens another. Never raises."""
        log, self._log, self._opened_under = self._log, None, None
        if log is not None:
            with contextlib.suppress(Exception):  # a close that fails leaves nothing to keep
                log.close()

    def __enter__(self) -> _CustodyBatch:
        return self

    def __exit__(self, *exc) -> None:
        self.drop()
        if self.refused_offline:
            # R618: one line for the flush, not one per article (a Stop refuses every entry after it the same way).
            logging.getLogger(__name__).info(
                "custody: %d ingest entr(ies) of this flush were refused by the network kill switch (OpenTimestamps); "
                "they are owed and written later, marked late", self.refused_offline,
            )
        if self.settings_unreadable:
            logging.getLogger(__name__).warning(
                "custody: %d ingest entr(ies) of this flush are owed because the custody settings could not be read; "
                "they are written, marked late, once the settings read as auto-log ON again", self.settings_unreadable,
            )
        if self.pqc_unavailable:
            logging.getLogger(__name__).warning(
                "custody: %d ingest entr(ies) of this flush are owed because post-quantum signing is on and the "
                "post-quantum library is not installed; install the 'pqc' extra", self.pqc_unavailable,
            )


def _maybe_record_custody(article: Article, *, batch: _CustodyBatch | None = None) -> None:
    """Opt-in: append a signed custody entry for a freshly stored article.

    ``batch`` is the flush's :class:`_CustodyBatch`: the entry is written through the log it holds (re-opened if the
    settings or the passphrase changed since it was opened), and a failure drops that log so the next article opens a
    fresh one. Without it the entry gets a log of its own, closed when it is written.

    An entry the kill switch refused (``TimestampRefusedOffline``, R618: OpenTimestamps mode, a Stop) is told apart by its
    type. Nothing was written (the refusal comes before the insert), so the batch keeps its log and counts the entry, and
    the batch logs once, at INFO, when it ends; the entry is queued as owed like any other.

    Best-effort and fail-open: custody logging must never break ingestion, so any
    error here is swallowed (and logged). Controlled by the GUI-editable custody
    setting ``auto_log_on_ingest`` (which defaults to the legacy
    OO_CUSTODY_ON_INGEST flag until a preference is saved). The item_hash is the
    article's content hash, so the custody entry binds to exactly the bytes that
    were stored.
    """
    article_id: int | None = None
    log_touched = False
    try:
        from src.custody.settings import CustodySettingsUnreadable, load_settings

        prefs = load_settings()
        if not prefs.auto_log_on_ingest and not prefs.store_unreadable:
            return
        # The id WITHOUT a database read (CUST-1): after the commit every column is
        # expired, and reading ``article.id`` reloads the row -- which is exactly the call
        # that failed on four field machines with every pooled connection busy. The
        # identity map still knows the primary key, so a failure below can at least
        # say WHICH article's entry is owed.
        try:
            from sqlalchemy import inspect as sa_inspect

            ident = getattr(sa_inspect(article), "identity", None)
            article_id = int(ident[0]) if ident else None
        except Exception:  # noqa: BLE001 - not an ORM instance: no id to queue, the write still runs
            article_id = None
        if prefs.store_unreadable:
            # Whether the operator wants this entry cannot be read right now (queue:1255): it is owed, not written under a
            # guessed setting, and paid at the end of a pass only once the setting reads as ON again.
            raise CustodySettingsUnreadable("custody settings could not be read; the entry waits")
        from src.custody.log import CustodyAction, CustodyLog

        # Everything the entry carries is read BEFORE the log is touched: a read that fails (the pool is exhausted and the
        # article's expired columns cannot be reloaded) is not the log's failure, and must neither cost a batch its healthy
        # log nor open one for nothing.
        item_id = f"article:{article.id}"
        item_hash = article.hash
        actor = prefs.default_actor or "ingest-pipeline"
        metadata = {
            "url": article.url,
            "canonical_url": article.canonical_url,
            "source_id": article.source_id,
        }
        log_touched = True
        if batch is None:
            with CustodyLog() as log:
                log.record(item_id, item_hash, CustodyAction.INGEST, actor=actor, metadata=metadata)
        else:
            batch.log(prefs).record(item_id, item_hash, CustodyAction.INGEST, actor=actor, metadata=metadata)
    except Exception as exc:  # noqa: BLE001 - custody is auxiliary; never fail ingestion
        from src.custody.settings import CustodySettingsUnreadable as _Unreadable
        from src.custody.signing import PostQuantumUnavailable
        from src.custody.timestamp import TimestampRefusedOffline

        if isinstance(exc, _Unreadable):
            # Not a failure of the log: one line per flush (or one plain line unbatched), never a traceback per article.
            if batch is not None:
                batch.settings_unreadable += 1
                if log_touched:
                    # The batch's log opened on settings it could not read (the read here was fine): it would refuse every
                    # later entry too, so the next article opens a fresh one, which reads them again.
                    batch.drop()
            else:
                logging.getLogger(__name__).warning("custody entry on ingest owed: the custody settings could not be read")
        elif isinstance(exc, PostQuantumUnavailable):
            # Refused before anything is signed: the log is sound and would refuse the next entry the same way, so the
            # batch keeps it (a fresh one costs a key derivation) and the flush logs once.
            if batch is not None:
                batch.pqc_unavailable += 1
            else:
                logging.getLogger(__name__).warning("custody entry on ingest owed: post-quantum signing is on and the "
                                                    "post-quantum library is not installed")
        elif isinstance(exc, TimestampRefusedOffline):
            # R618: the switch's refusal, raised before the insert: the connection is clean, so the batch keeps its log (a
            # fresh one costs a key derivation) and the flush logs once; an unbatched entry logs its own line, at INFO.
            if batch is not None:
                batch.refused_offline += 1
            else:
                log_failure(logging.getLogger(__name__), "custody entry on ingest owed: refused by the network kill switch", exc,
                            level=logging.INFO)
        else:
            if batch is not None and log_touched:
                batch.drop()  # the next article opens a fresh log, as every article did before batches

            log_failure(logging.getLogger(__name__), "custody logging on ingest failed", exc, level=logging.WARNING)
        # ...but the entry is OWED, not forgotten: queued in a file (no database), and
        # written later, marked late, at the end of the next collection pass or from the
        # Chain of custody tab. NEVER repaid here: the read a repayment needs competes for
        # the very pool whose exhaustion created the debt, and one ingest must never wait
        # out a pool timeout to pay for another's (src/custody/pending.py, drain_owed).
        if article_id is not None:
            from src.custody.pending import note_failed

            note_failed(article_id, error=record_text(exc, typed=True))


#: The reasons ``classify_fetch_failure`` gives for something a Stop cannot produce: the kill switch acts at name resolution and connect, so a
#: response that already arrived (its Content-Type, its declared or counted length, its slow body, a redirect chain, a URL we refuse) is the
#: host's, whatever the switch says afterwards. ``http_*`` joins them by prefix. ``dns``, ``connect`` and ``other`` are what a cut connection
#: looks like (or what we cannot tell), so those are the ones a Stop reclaims.
_RESPONSE_ANSWERS = frozenset({"not_html", "too_large", "slow_body", "bad_url"})


#: Lowercase fragments that mark a page which is not the article: a consent wall, a bot check, a script-only shell. Looked for in the whole
#: page (it is already in memory), and REPORTED, never acted on: a match is a hint for whoever reads the failure, not a verdict
#: (a real article can mention "captcha"), so the outcome stays extract_failed either way.
_PAGE_MARKERS = (
    ("consent", ("consent", "cookie-banner", "cookiebanner", "gdpr")),
    ("bot_check", ("just a moment", "cf-browser-verification", "captcha", "access denied", "are you a robot")),
    ("needs_js", ("enable javascript", "requires javascript", "<noscript")),
    ("paywall", ("paywall", "subscribe to continue", "abonnez-vous", "réservé aux abonnés")),
)


def _url_without_query(url: str) -> str:
    """``url`` cut at its first ``?`` or ``#`` (a query or fragment can carry a token), its login masked as ``***@`` (the R628
    reads, nit d: ``failure_url``, as every URL the fetcher writes); never raises."""
    return failure_url(str(url).split("?", 1)[0].split("#", 1)[0])


def _extract_failed_detail(fetched) -> str:
    """Why-it-might-be words for an extract_failed outcome: the status, the decoded length, the content-type and any marker
    in the page head. Numbers and fixed labels only, never page text, so nothing the page said can reach a log or a report.
    The leading sentence is unchanged ("no article body extracted") for anything that matches on it."""
    try:
        head = (fetched.content or "").lower()
        found = [name for name, needles in _PAGE_MARKERS if any(n in head for n in needles)]
        ctype = (fetched.content_type or "unknown").split(";")[0].strip().lower()[:60] or "unknown"
        return (
            f"no article body extracted (status {int(fetched.status_code)}, {len(fetched.content or '')} chars, "
            f"content-type {ctype}, markers {','.join(found) if found else 'none'})"
        )
    except Exception:  # noqa: BLE001 - a diagnostic must never turn a failed extraction into a raise
        return "no article body extracted"


def _failure_reason(detail: str | None, *, since: int | None = None) -> str:
    """``fetch_verdict.classify_fetch_failure`` plus the switch read AFTER the failure (R320): a failure while the kill switch is engaged is
    the switch's, whatever shape the error took. A Stop that lands inside the LAST request of a fetch (the retries having run out, or none
    left) can arrive as a raw requests error that is not OUR sentence at the start (an ``HTTPSConnectionPool(...)`` whose cause is not the
    guard's refused connect: a reset, a timeout), so the anchored match in ``classify_fetch_failure`` rightly refuses it (R298) and the
    failure was filed as the host's (``ff:connect``). (The guard's refusal in urllib3's own words IS read from the text alone: direct, R616,
    and through a loopback HTTP proxy, ``request error for <url>: ('Connection aborted.', AirplaneModeError(...))``, since R620; and the fetcher now finds
    the guard's refusal by TYPE before it writes either, and raises the switch's own sentence instead, R620.) A response that arrived (an HTTP status, a content-type
    or length verdict, a slow body, a redirect or URL verdict) is kept as the host's: a Stop cuts a connection and can never produce one. The
    cost, stated: a genuine transport failure coinciding with a Stop reads offline.

    ``since`` is the engagement epoch captured before the request (R614): a Stop pressed and cleared again inside that request's flight
    is a Stop too, as when the switch is still engaged. Without it, the switch as it is now (the R320 read)."""
    reason = classify_fetch_failure(detail)
    stopped = kill_switch_active() if since is None else kill_switch_engaged_since(since)
    if reason != "offline" and not reason.startswith("http_") and reason not in _RESPONSE_ANSWERS and stopped:
        return "offline"
    return reason


def ingest_source(
    session: Session,
    source: Source,
    *,
    fetcher: EthicalFetcher,
    max_items: int = 50,
    entry_site: str | None = None,
    feed_url: str | None = None,
) -> dict[str, int]:
    """Ingest a source's RSS/Atom feed (the feed is fetched through the ethical path).

    ``feed_url`` reads that feed instead of the source's own ``rss_url``, which stays as it is: a candidate's trial of a feed
    it may not keep.

    ``entry_site`` (R773 (3), a candidate's qualification trial on a feed its own page named): only entries whose
    address is on that site (the same host, `www.` ignored, the crawler's rule: a subdomain is another site) are fetched; the others are counted in ``off_site_entries``
    and never asked for, so a trial reaches the candidate and nothing else. None (every collection pass) changes
    nothing, except for a feed the operator accepted from a crawl-page proposal (row 463), which is always kept to the
    source's own site (:func:`src.ingest.feed_proposals.entry_site_for`).

    Returns a tally keyed by IngestResult value, plus the feed entry count. ``skipped_offline: 1``
    is present ONLY when the kill switch (airplane mode) refused the feed fetch, so an all-zero tally
    that means "nothing was fetched" is told apart from one that means "the feed had nothing new".
    The key is absent otherwise (no permanent zero line) and every other key is unchanged. ``stopped_unwalked`` is present ONLY when a Stop
    ended the walk of the feed's entries: how many entries were left, never asked for. ``feed_not_read: 1`` is present ONLY when the feed
    answered and was not read (row 1341).
    """
    # STAGED is transient by contract (resolved at flush) — it must never
    # appear as a permanent zero line in a user-facing tally.
    tally = {r.value: 0 for r in IngestResult if r is not IngestResult.STAGED}
    tally["entries"] = 0
    tally["not_modified"] = 0  # feeds answered 304 Not Modified (skipped cheaply)

    feed_url = feed_url or source.rss_url
    if not feed_url:
        return tally

    # Conditional GET: reuse the stored ETag / Last-Modified so an UNCHANGED feed
    # comes back as a cheap 304 instead of a full re-download + re-parse (field
    # log 2026-06-13: ~93% duplicate rate at 1-minute intervals). Best-effort:
    # any bookkeeping hiccup degrades to a normal fetch, never blocks collection.
    extra_headers = _feed_conditional_headers(session, source.id)

    # The engagement epoch (R614), captured before the feed's request: the pass's window runs from here to the bookkeeping at the end, the
    # host lock, Crawl-delay and retry waits included, so a Stop pressed and cleared again anywhere inside it records nothing, as when the
    # switch is still engaged.
    pass_epoch = kill_switch_epoch()
    try:
        feed_resp = fetcher.fetch(
            feed_url, require_html=False, extra_headers=extra_headers or None
        )
    except FetchError as exc:
        # Feed itself blocked/unavailable: nothing to ingest, but not an article
        # failure. A failure advances the backoff (row 454, below): the cap keeps
        # the feed asked again within 6 h, and its first read resets the count.
        #
        # A STOP is neither: the person's own setting says nothing about the feed, so while the switch is engaged the backoff history is
        # left as it was (a refusal used to erase a quiet feed's climb, so its next checks came back at the normal cadence). The decision is
        # the switch read after the failure (R320), a Stop cleared again inside the request counts (R614), and so does the fetcher's own
        # refusal BY NAME: it is written before any request, so a switch engaged before the epoch was taken and cleared before this read
        # is still the person's (never a host's words: the whole sentence at the start, as every writer raises it).
        refused_by_name = record_text(exc, typed=False).startswith(KILL_SWITCH_REFUSAL)
        # A Crawl-delay deferral is not a check at all: no request was sent (Q1013 = a, CrawlDelayDeferred's own
        # docstring), so it records nothing and the last real answer stands; the back-off does not move either (row 454), and
        # it is not one of the feed's passes in the rolling counter (row 465).
        if not (kill_switch_engaged_since(pass_epoch) or refused_by_name or isinstance(exc, CrawlDelayDeferred)):
            # The failure is the feed's own answer, so it is RECORDED (field analysis 2026-11, finding 3): until
            # then a failing feed wrote no state at all, so Coverage's "error" count could never fill and every
            # export read a feed that failed every pass as "never checked".
            _record_feed_failure(session, source.id, feed_failure_status(
                record_text(exc, typed=False), robots=isinstance(exc, (RobotsDisallowed, RobotsUnavailable))))
            # A failure ADVANCES the back-off (row 454): a feed that fails every pass is asked again after 5 min, 10, 20 ...
            # up to the same 6 h cap as a quiet feed, never dropped. It used to RESET it, so a dead feed was asked at the full
            # cadence forever. The first read (a 200 or a 304) resets it again.
            # A failure that never reached the host (``dns``/``connect``/``other``: no answer arrived) can be THIS machine's
            # network as well as the feed's: Wi-Fi or a Tor circuit down fails every feed alike, and climbing them all would hold the
            # whole catalogue back for up to 6 h after the network returns. So such a failure advances only when another feed was
            # READ recently (``_network_seen_working``), the evidence that the network itself was up; otherwise the history is left
            # as it was, the pre-row-454 cadence. An answer from the host (an HTTP status, a content verdict, a robots disallow) is
            # the feed's own and always advances.
            if _failure_answered_by_host(record_text(exc, typed=False), robots_disallowed=isinstance(exc, RobotsDisallowed),
                                         since=pass_epoch) or _network_seen_working():
                _update_feed_backoff(session, source.id, reset=False)
            # Row 465: the pass's outcome for the rolling counter. Never for a Stop or the switch's own refusal: nothing was asked.
            robots = isinstance(exc, (RobotsDisallowed, RobotsUnavailable))
            _record_outcomes(session, source.id, "robots" if robots else outcome_history.feed_outcome_of_status(
                feed_failure_status(record_text(exc, typed=False))))
        _commit_feed_bookkeeping(session)
        # A refusal by the kill switch is the person's own setting, not the feed's behaviour:
        # say so (invariant #14e's corollary), by the same classifier the per-article
        # ``ff:offline`` count uses. The scheduler sums this key like any other int.
        if not isinstance(exc, RobotsDisallowed) and _failure_reason(record_text(exc, typed=False), since=pass_epoch) == "offline":  # a disallow is the host's answer
            tally["skipped_offline"] = 1
            if fetch_mode_changed_since(pass_epoch):
                tally["fetch_mode_changed"] = 1  # not airplane mode: the screen says which (row 1349)
        return tally

    if feed_resp.status_code in FEED_READ_STATUSES:
        _note_feed_read()
    if feed_resp.status_code == 304:
        # Unchanged since last pass — nothing new to parse or ingest. The server
        # answered honestly, so this is NOT penalised: clear any backoff. No
        # article fetches follow, so writing the bookkeeping here is safe.
        _record_feed_state(session, source.id, feed_resp)
        tally["not_modified"] = 1
        _no_answer_run(source.id, 0)  # a read pass with no entry that got no answer: the no-answer run (row 526) ends here too
        _update_feed_backoff(session, source.id, reset=True)
        _record_outcomes(session, source.id, "not_modified")
        _commit_feed_bookkeeping(session)
        return tally

    parsed = read_feed(feed_resp.content)
    if parsed.not_read:
        # Row 1341: the body arrived and this app did not read it, within its limits or at all. A failed read of the feed, never
        # a verdict on its source: recorded with its own status, backed off as a failure is, validators kept so the next check
        # gets the body again. A Stop is the person's own doing and records nothing, as above. A reader that could not be run
        # is this app's fault, so the feed's back-off is left as it was.
        if parsed.not_read == "stopped" or kill_switch_engaged_since(pass_epoch):
            tally["skipped_offline"] = 1
        else:
            _record_feed_failure(session, source.id, FEED_STATUS_NOT_READ)
            if parsed.not_read != "start":
                _update_feed_backoff(session, source.id, reset=False)
            _record_outcomes(session, source.id, outcome_history.feed_outcome_of_status(FEED_STATUS_NOT_READ))
            tally["feed_not_read"] = 1
        _commit_feed_bookkeeping(session)
        return tally
    links = [e["link"] for e in parsed.entries if e["link"]]
    # Each item's own date in the feed (row 457, R847), by link; the first entry wins when a feed lists a link twice, as
    # the first is the one the walk below reaches. Kept only for a page that turns out to have no date of its own.
    read_at = datetime.now(UTC)
    entry_dates: dict[str, datetime | None] = {}
    for e in parsed.entries:
        if e["link"]:
            entry_dates.setdefault(e["link"], entry_date(e, read_at=read_at))
    if entry_site is None:
        # Row 463: a feed accepted from a crawl-page proposal keeps its entries to the source's own site.
        from src.ingest.feed_proposals import entry_site_for

        entry_site = entry_site_for(session, source)
    if entry_site:
        from src.ingest.feed_find import same_site

        kept = [link for link in links if same_site(link, entry_site)]
        if len(kept) < len(links):
            tally["off_site_entries"] = len(links) - len(kept)
        links = kept
    links = links[:max_items]
    tally["entries"] = len(links)

    # P1.8 collector write batching: buffer stores across this feed's items so
    # several articles share ONE gate window/fsync (the field pass measured
    # 847 K s of cumulative write-wait at per-article commits). Fetches still
    # happen OUTSIDE any gate; OO_COLLECT_COMMIT_BATCH=0 restores the legacy
    # per-article path exactly.
    from src.ingest.batch import ArticleBatch, collect_batch_size

    batch = ArticleBatch(session, source) if collect_batch_size() > 0 else None
    stopped = False  # latched: the batch flush below can wait seconds on the writer gate, and a Stop cleared in that wait must not undo it
    # Row 526 (R869): entries this pass did not get, though the feed was read. ``deferred``: a Crawl-delay deferral, nothing asked.
    # ``unanswered``: a request that got no answer (``_entry_unanswered``) or a robots.txt that could not be read for the same reason.
    # Either keeps the feed's old validators below, so the next pass reads the feed in full and asks for them again.
    deferred_entries = 0
    unanswered_entries = 0
    try:
        for done, link in enumerate(links):
            entry_epoch = kill_switch_epoch()  # this entry's own window, for the reason of a failure (R614); before the check, as below it
            mode_changed = transport_stopped(fetcher)
            if kill_switch_active() or mode_changed:
                stopped = True
                # a Stop mid-feed: the rest were never asked for, so they are not walked through a refusal one by one, but they are COUNTED, so
                # the stop stays visible in the tally. NOT under ``skipped_offline``: that key counts FEEDS the Stop refused (the Sources UI
                # reads it as "nothing was fetched"), and some of these entries would have been answered as duplicates without a request.
                tally["stopped_unwalked"] = len(links) - done
                if mode_changed:
                    tally["fetch_mode_changed"] = 1  # not the Stop button: the screen says which (row 1349)
                break
            outcome = ingest_url(
                session, source, link, fetcher=fetcher, batch=batch, feed_entry_date=entry_dates.get(link)
            )
            if outcome.result is IngestResult.STAGED:
                continue  # resolved at flush; merged from batch.tally below
            tally[outcome.result.value] += 1
            # Break the raw fetch_failed count down by WHY (Tor-403 vs DNS vs connect
            # vs …) so a report isn't a mystery number. Flat int keys ("ff:<reason>")
            # so the scheduler's scalar tally-aggregation sums them for free; the
            # per-reason counts always sum to fetch_failed (unknown -> "other").
            if outcome.result is IngestResult.FETCH_FAILED:
                rk = fetch_reason_key(_failure_reason(outcome.detail, since=entry_epoch))
                tally[rk] = tally.get(rk, 0) + 1
                if _entry_unanswered(outcome.detail, since=entry_epoch):
                    unanswered_entries += 1
            elif outcome.result is IngestResult.ROBOTS_UNAVAILABLE:
                if _ROBOTS_UNREACHABLE in (outcome.detail or ""):
                    unanswered_entries += 1
            elif outcome.result is IngestResult.CRAWL_DELAY_DEFERRED:
                deferred_entries += 1
    finally:
        # ZERO LOSS: staged entries always get their write attempt, even if a
        # mid-feed error aborts the loop — and the backoff decision below then
        # sees the true stored count.
        if batch is not None:
            batch.flush()
            for k, v in batch.tally.items():
                if v:
                    tally[k] = tally.get(k, 0) + v

    # Feed bookkeeping runs AFTER the article loop, DELIBERATELY (P1.8 skeptic
    # finding, reproduced empirically): validators/backoff written BEFORE the
    # loop leave the session DIRTY, and the loop's first dedup SELECT then
    # AUTOFLUSHES them — acquiring the single-writer gate and holding it ACROSS
    # the article fetch (a slow fetch + politeness while holding the gate = the
    # field log's 438 s max single write-wait; the batched path would have held
    # it across the WHOLE feed). Down here the loop runs on a CLEAN session —
    # no autoflush, no gate — and the de-churn backoff (a 200 that stored ZERO
    # new articles delays this feed's next re-check, capped, self-resetting)
    # reads the true post-flush stored count.
    if stopped or kill_switch_engaged_since(pass_epoch):
        # STOPPED, not finished: entries after the Stop were never asked for, so recording this pass would store the validator (the next pass
        # then gets a 304 and never asks for them) and climb the backoff. The row stays as it was; the next pass reads the feed again with
        # the OLD validator, and the dedup step skips what was already stored. The Stop seen by the loop is latched; a Stop pressed after the
        # loop (during the flush) is read here, and so is a Stop pressed and cleared again anywhere in the pass (the epoch, R614): an entry
        # that Stop cut was never stored, and a stored validator would hide it from the next pass.
        # The rolling counter (row 465) is not written either: a Stop is the person's own setting, not the feed's answer, and
        # a stopped pass never creates or changes the feed's row (R614's rule).
        _commit_feed_bookkeeping(session)
        return tally
    after_failure = _last_check_failed(session, source.id)
    # Row 526 (R869): a validator stored over entries this pass did not get would turn the next pass into a 304, and those entries
    # would not be asked for until the feed changed (the Stop path above keeps the old validator for the same reason). A host-answered
    # entry failure (an HTTP 404, a page that is not HTML) is the entry's own answer and changes nothing here.
    # An entry that keeps getting no answer is held for HELD_NO_ANSWER_PASSES passes in a row at most: a failure the text alone
    # cannot tell from a passing one (a TLS refusal, a port that always refuses, a robots.txt redirect that is blocked) would
    # otherwise freeze the validators for as long as the entry stays in the feed. After that the validator is stored, as
    # before row 526, and the entry comes back with the feed's next change.
    unanswered_held = unanswered_entries if _no_answer_run(source.id, unanswered_entries) <= HELD_NO_ANSWER_PASSES else 0
    # Row 1049 (audit D3-6): an entry OUR store failed to write (the batch redo's "errors") was read but not kept. A validator
    # stored now would make the next pass a 304 and the entry would wait for the feed's next change, while the log says it is
    # "re-fetched next pass"; the old validators are kept, so it is.
    # Held for HELD_NO_ANSWER_PASSES passes in a row at most, as a no-answer entry is: an entry that fails to store the same way on
    # every pass would otherwise freeze the validators for as long as it stays in the feed (Opus read of #2695).
    store_errors = tally.get("errors", 0)
    errors_held = store_errors if _store_error_run(source.id, store_errors) <= HELD_NO_ANSWER_PASSES else 0
    held = deferred_entries + unanswered_held + errors_held > 0
    _record_feed_state(session, source.id, feed_resp, keep_validators=held)
    if after_failure:
        # The first READ after a run of failures (row 454): the failures' climb ends here, so a quiet 200 starts the
        # de-churn count again from one instead of carrying the failures' count on.
        _update_feed_backoff(session, source.id, reset=True)
    if tally[IngestResult.STORED.value] > 0 or tally.get("errors", 0) > 0:
        # New content stored — or OUR store errored (skeptic finding D2): a
        # store failure is NOT a "feed is quiet" signal, and a prompt re-fetch
        # is exactly the loss-recovery path. Same rule as the fetch-error case.
        _update_feed_backoff(session, source.id, reset=True)
    elif unanswered_entries:
        # Entries the host did not answer (R869): the failure back-off goes on climbing as it did, so a host that is down is never asked
        # again sooner than before; the feed was read just now, so the network was up (row 454's condition).
        _update_feed_backoff(session, source.id, reset=False)
    elif deferred_entries:
        # Crawl-delay deferrals and no answer missing (R869): the feed is not quiet, so the de-churn count does not advance, and the
        # host's own Crawl-delay (persisted by the fetcher) still paces every entry. Not rushed either: once DEFERRAL_PASSES
        # passes in a row deferred an entry and stored nothing (this one included), the quiet back-off advances again, so a host whose
        # Crawl-delay outlasts every pass is not re-read in full more often than before, even beside an entry that fails the same way
        # every pass (a 404). The kept validators still bring the entries once the host lets us; an entry stored breaks the run.
        if outcome_history.is_deferral_pass(outcome_history.entry_counts(tally)) and (
            _trailing_deferral_passes(session, source.id) + 1 >= DEFERRAL_PASSES
        ):
            _update_feed_backoff(session, source.id, reset=False)
    else:
        _update_feed_backoff(session, source.id, reset=False)
    _record_outcomes(session, source.id, "read", outcome_history.entry_counts(tally))
    _commit_feed_bookkeeping(session)

    return tally


def _commit_feed_bookkeeping(session: Session) -> None:
    """Commit the per-feed validators/backoff rows so ``ingest_source`` always
    RETURNS WITH A CLEAN SESSION.

    Best-effort: the bookkeeping is an optimisation (conditional GET /
    de-churn), so a failed commit rolls back and is logged, never raised — but
    it must never stay PENDING: a dirty session hands the single-writer gate
    to the NEXT source's dedup query via autoflush, and the gate is then held
    across that source's network fetches (the P1.8 skeptic finding — the
    sequential pass shares one session across every source).
    """
    try:
        session.commit()
    except Exception as exc:  # noqa: BLE001 - bookkeeping is auxiliary, never fatal
        session.rollback()
        import logging

        log_failure(logging.getLogger(__name__), "feed bookkeeping commit failed", exc, level=logging.DEBUG)


def _record_outcomes(session: Session, source_id: int, feed: str, counts: list[int] | None = None) -> None:
    """Append this pass to the feed's rolling outcome counter (row 465, :mod:`src.ingest.outcome_history`): ``feed`` is how
    the feed answered, ``counts`` how its entries ended. Best-effort, as the rest of the feed bookkeeping is: a counter never
    breaks ingestion. The row is created on demand (a failing feed may have none yet)."""
    try:
        state = session.get(FeedFetchState, source_id)
        if state is None:
            state = FeedFetchState(source_id=source_id)
            session.add(state)
            session.flush()
        state.recent_outcomes = outcome_history.appended(state.recent_outcomes, feed, counts)
    except Exception as exc:  # noqa: BLE001 - never let feed bookkeeping break ingestion
        log_failure(logging.getLogger(__name__), "recording the feed's pass outcomes failed", exc, level=logging.DEBUG)


def _feed_conditional_headers(session: Session, source_id: int) -> dict[str, str]:
    """Build If-None-Match / If-Modified-Since from the stored feed validators.

    Best-effort: returns ``{}`` on any error (a fresh DB, a missing row) so a
    bookkeeping problem can never stop a feed from being fetched normally.
    """
    headers: dict[str, str] = {}
    try:
        state = session.get(FeedFetchState, source_id)
        if state is not None:
            if state.etag:
                headers["If-None-Match"] = state.etag
            if state.last_modified:
                headers["If-Modified-Since"] = state.last_modified
    except Exception as exc:  # noqa: BLE001 - conditional GET is an optimisation, never required
        import logging

        log_failure(logging.getLogger(__name__), "feed conditional-GET lookup failed", exc, level=logging.DEBUG)
    return headers


def _record_feed_state(session: Session, source_id: int, resp, *, keep_validators: bool = False) -> None:
    """Persist the feed's latest HTTP validators + status for the next pass.

    On a 304 the server may omit the ETag; the existing validator is then kept
    (only non-None values overwrite). ``keep_validators`` (row 526, R869) keeps the stored ones whatever the answer
    carried: the read is recorded (status, time) but a validator that would hide unfetched entries from the next pass is
    not. Best-effort and isolated from ingestion.
    """
    try:
        state = session.get(FeedFetchState, source_id)
        if state is None:
            state = FeedFetchState(source_id=source_id)
            session.add(state)
            # Flush so a same-call _update_feed_backoff() sees THIS row via
            # session.get and reuses it (a second add() would duplicate the PK).
            session.flush()
        if not keep_validators:
            if resp.etag is not None:
                state.etag = resp.etag
            if resp.last_modified is not None:
                state.last_modified = resp.last_modified
        state.last_status = resp.status_code
        state.last_checked_at = datetime.now(UTC)
    except Exception as exc:  # noqa: BLE001 - never let feed bookkeeping break ingestion
        import logging

        log_failure(logging.getLogger(__name__), "recording feed fetch state failed", exc, level=logging.DEBUG)


#: The HTTP status a fetch failure names: the fetcher raises ``FetchFailed("HTTP 403 for <url>")`` for a non-200 answer
#: (``src/ingest/__init__.py``), and every other failure (DNS, connect, TLS, timeout, a size or type refusal) names none.
_FAILURE_HTTP_STATUS = re.compile(r"HTTP (\d{3}) for ")


#: The ``FeedFetchState.last_status`` of a feed that answered and that this app could not read, or stopped reading at one of its
#: own limits (row 1341). Below zero, so it is never taken for an HTTP status or for ``0`` ("no HTTP status").
FEED_STATUS_NOT_READ = -1


def feed_failure_status(failure_text: str, *, robots: bool = False) -> int:
    """The ``FeedFetchState.last_status`` a failed feed fetch records: the HTTP status the failure's (scrubbed) text
    names, else ``0``.

    ``0`` is the value the exports already document as "checked, no HTTP status" (a network error or a refusal,
    ``src/api/diagnostics/source_samples.py``). A robots refusal or an unreadable robots.txt (``robots=True``) is not
    the FEED's answer, so it reads ``0`` even when the robots read itself got an HTTP status. The caller passes
    ``record_text(exc)``, never the exception. Pure; never raises."""
    if robots:
        return 0
    # Anchored at the start, where the fetcher writes it: a status quoted later in another failure's words (a host's
    # message, an address) is not the feed's answer.
    match = _FAILURE_HTTP_STATUS.match(failure_text or "")
    return int(match.group(1)) if match else 0


def _record_feed_failure(session: Session, source_id: int, status: int) -> None:
    """Record that the feed was checked and FAILED: ``last_checked_at`` now, ``last_status`` = ``status``
    (:func:`feed_failure_status`). The validators (``etag`` / ``last_modified``) are kept: they belong to the last
    answer that carried them. Best-effort, as :func:`_record_feed_state` is: bookkeeping never breaks ingestion."""
    try:
        state = session.get(FeedFetchState, source_id)
        if state is None:
            state = FeedFetchState(source_id=source_id)
            session.add(state)
            session.flush()  # the backoff reset right after reuses THIS row (session.get), never a second add
        state.last_status = status
        state.last_checked_at = datetime.now(UTC)
    except Exception as exc:  # noqa: BLE001 - never let feed bookkeeping break ingestion
        log_failure(logging.getLogger(__name__), "recording a feed fetch failure failed", exc, level=logging.DEBUG)


#: The statuses a feed is READ on: the collector parses a 200 and honours a 304; every other status is a failed check
#: (``_record_feed_failure``), and ``0`` means the failure named none. The same split as Coverage's (R848).
FEED_READ_STATUSES = frozenset({200, 304})

# Row 454: how recently another feed must have been READ for a no-answer failure (dns/connect/other) to count as the feed's own.
# Process memory only, never stored: after a restart the first no-answer failures leave the back-off as it was until a read lands.
NETWORK_SEEN_WORKING_S: float = _env_float("OO_FEED_NETWORK_SEEN_WORKING_S", 900.0)
_LAST_FEED_READ_AT: list[float] = []  # monotonic time of the last 200/304 feed read, one slot (a list so tests can reset it)


def _note_feed_read() -> None:
    """Remember that a feed was just read (a 200 or a 304): the network was up a moment ago."""
    import time

    _LAST_FEED_READ_AT[:] = [time.monotonic()]


def _network_seen_working() -> bool:
    """True when some feed was read within :data:`NETWORK_SEEN_WORKING_S` (row 454)."""
    import time

    return bool(_LAST_FEED_READ_AT) and time.monotonic() - _LAST_FEED_READ_AT[0] <= NETWORK_SEEN_WORKING_S


def _failure_answered_by_host(detail: str, *, robots_disallowed: bool, since: int | None) -> bool:
    """A failure carrying the HOST's answer (an HTTP status, a content or URL verdict, a robots disallow), as against one where
    nothing came back (``dns``, ``connect``, ``other``), which this machine's own network can cause as well as the feed."""
    if robots_disallowed:  # the host's robots.txt answered
        # A robots.txt that COULD NOT BE DETERMINED (unreachable, refused, a server error, or a cached back-off that sent no request)
        # classifies as ``other`` and so waits for a recent read like a connect failure: the cautious side, never a faster climb.
        return True
    reason = _failure_reason(detail, since=since)
    return reason.startswith("http_") or reason in _RESPONSE_ANSWERS


#: Row 526 (R869): the one ``RobotsUnavailable`` cause that is no answer at all (``cause="unreachable"``), as the fetcher writes it
#: into the refusal. A 401/403 or a 5xx there is the host's answer, and holds nothing.
_ROBOTS_UNREACHABLE = "could not be determined (unreachable)"

#: Row 526 (R869): the entry failures that are NO ANSWER, which a later pass can get: the name did not resolve, or the request got
#: nothing back. Deliberately narrower than "not answered by the host" (``_failure_answered_by_host``): an address refused before
#: any request (a non-public one, an unreadable one, all in ``other``) fails the same way on every pass, and counting it would keep
#: the feed's validators frozen for as long as that entry stays in the feed.
_ENTRY_NO_ANSWER_REASONS = frozenset({"dns", "connect"})


#: Row 526 (R869): consecutive passes that deferred an entry and stored nothing, after which the quiet back-off advances again.
DEFERRAL_PASSES = 3
#: Row 526: consecutive passes with entries that got no answer for which the feed's old validators are kept.
HELD_NO_ANSWER_PASSES = 3


def _trailing_deferral_passes(session: Session, source_id: int) -> int:
    """The feed's recorded run of deferral passes before this one (:func:`outcome_history.trailing_deferral_passes`).
    Best-effort: an unreadable row reads as 0, which leaves the back-off as it was."""
    try:
        state = session.get(FeedFetchState, source_id)
        return outcome_history.trailing_deferral_passes(state.recent_outcomes) if state is not None else 0
    except Exception as exc:  # noqa: BLE001 - bookkeeping is auxiliary, never fatal
        log_failure(logging.getLogger(__name__), "reading the feed's deferral run failed", exc, level=logging.DEBUG)
        return 0


#: Row 526: the run of READ passes in a row that had entries with no answer, per feed. Process memory only, as row 454's is: it is
#: counted from exactly what each pass saw (the pass history's counts cannot tell a no-answer entry from a refused one), and after
#: a restart a run starts again, so a feed is held at most three more passes.
_NO_ANSWER_RUNS: dict[int, int] = {}


def _no_answer_run(source_id: int, unanswered: int) -> int:
    """This pass's place in the feed's run of no-answer passes (1 for the first), or 0 when this pass had none (the run ends)."""
    if not unanswered:
        _NO_ANSWER_RUNS.pop(source_id, None)
        return 0
    run = _NO_ANSWER_RUNS.get(source_id, 0) + 1
    _NO_ANSWER_RUNS[source_id] = run
    return run


#: Row 1049: the run of READ passes in a row where our store failed to write an entry, per feed (process memory, as above).
_STORE_ERROR_RUNS: dict[int, int] = {}


def _store_error_run(source_id: int, errors: int) -> int:
    """This pass's place in the feed's run of passes with a store error (1 for the first), or 0 when this pass had none."""
    if not errors:
        _STORE_ERROR_RUNS.pop(source_id, None)
        return 0
    run = _STORE_ERROR_RUNS.get(source_id, 0) + 1
    _STORE_ERROR_RUNS[source_id] = run
    return run


#: A ``connect`` failure that is a certificate refusal: the same answer on every pass, never a held entry (row 526).
_TLS_REFUSAL_MARKERS = ("SSLError", "CERTIFICATE_VERIFY_FAILED", "SSLCertVerificationError")


def _entry_unanswered(detail: str | None, *, since: int | None) -> bool:
    """Whether a feed entry's fetch failure got no answer (row 526): ``dns`` or ``connect``, not a TLS refusal. Pure; never
    raises."""
    text = detail or ""
    if any(m in text for m in _TLS_REFUSAL_MARKERS):
        return False
    return _failure_reason(text, since=since) in _ENTRY_NO_ANSWER_REASONS


def feed_check_was_read(state: FeedFetchState | Row | None) -> bool:
    """Whether ``state`` records a check on which the feed was READ (a 200 or a 304). ``False`` with no state, no
    check time, or a failed check: a check time alone is not evidence of a read (R848). Pure."""
    if state is None or getattr(state, "last_checked_at", None) is None:
        return False
    return getattr(state, "last_status", None) in FEED_READ_STATUSES


def _last_check_failed(session: Session, source_id: int) -> bool:
    """Whether the feed's last check on record FAILED (a status that is neither 200 nor 304, ``0`` included). Best-effort:
    an unreadable row reads as "not failed", which leaves the de-churn count as it was."""
    try:
        state = session.get(FeedFetchState, source_id)
        if state is None or state.last_checked_at is None or state.last_status is None:
            return False
        return state.last_status not in FEED_READ_STATUSES
    except Exception as exc:  # noqa: BLE001 - bookkeeping is auxiliary, never fatal
        log_failure(logging.getLogger(__name__), "reading the feed's last check failed", exc, level=logging.DEBUG)
        return False


def _update_feed_backoff(session: Session, source_id: int, *, reset: bool) -> None:
    """Advance or clear the per-feed de-churn backoff (field log finding F).

    ``reset=True`` (new article stored, a 304, our own store error, or the first read after failures): zero the
    counter and clear the skip deadline — the feed is behaving / changing.

    ``reset=False`` (a 200 that yielded zero new articles, or a failed fetch, row 454): increment the
    consecutive-unchanged counter and push the skip deadline out exponentially,
    CLAMPED to :data:`BACKOFF_CAP_S` so the feed is always re-checked soon
    enough — never starved. When the backoff is disabled (``OO_FEED_BACKOFF=0``)
    the counter still advances for diagnostics but no skip deadline is written.

    Best-effort and isolated: any error degrades to "no backoff", never blocks
    ingestion. The row is created on demand so a feed fetched before any state
    existed still gets bookkeeping.
    """
    try:
        state = session.get(FeedFetchState, source_id)
        if state is None:
            if reset:
                # Nothing to clear and no penalty to record — avoid a useless row.
                return
            state = FeedFetchState(source_id=source_id)
            session.add(state)
        if reset:
            state.consecutive_unchanged = 0
            state.skip_until = None
            return
        count = (state.consecutive_unchanged or 0) + 1
        state.consecutive_unchanged = count
        if _backoff_enabled():
            exp = min(count, _BACKOFF_MAX_EXP)
            delay_s = min(BACKOFF_BASE_S * (2 ** (exp - 1)), BACKOFF_CAP_S)
            state.skip_until = datetime.now(UTC) + timedelta(seconds=delay_s)
        else:
            state.skip_until = None
    except Exception as exc:  # noqa: BLE001 - backoff is an optimisation, never required
        import logging

        log_failure(logging.getLogger(__name__), "feed backoff update failed", exc, level=logging.DEBUG)


def feed_is_due(state: FeedFetchState | Row | None, *, now: datetime | None = None) -> bool:
    """Return whether a feed should be re-checked THIS pass.

    A feed is due unless it carries a ``skip_until`` deadline in the FUTURE (it
    was backed off after an all-duplicate 200). The cap on ``skip_until`` (see
    :data:`BACKOFF_CAP_S`) guarantees the feed becomes due again soon — this is a
    de-churn, never an exclusion. ``None`` state (never fetched) is always due.

    Pure and side-effect free so the collect loop can pre-filter cheaply; ``now``
    is injectable for deterministic tests.
    """
    if state is None or state.skip_until is None:
        return True
    deadline = state.skip_until
    if deadline.tzinfo is None:
        # Stored naive (SQLite DateTime) — interpret as UTC, the only thing we write.
        deadline = deadline.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) >= deadline


#: The paths that name a site's home page (compared without case): no path, ``/``, and the usual index file names.
_SITE_ROOT_PATHS = frozenset({"", "/", "/index.html", "/index.htm", "/index.php"})


def _is_site_root(path: str) -> bool:
    return path.lower() in _SITE_ROOT_PATHS


def canonical_naming_page(declared: str | None, final_url: str) -> str:
    """The address an article is identified by: the page's declared canonical when it can name this page, else ``final_url``.

    Row 808: some sites declare their HOME page as the canonical (``rel=canonical`` or ``og:url``) on every article. Taken
    as given, every such article is stored under the homepage, and the pre-fetch dedup (which looks up the canonical form
    of the address listed in the feed) never finds it again, so the page is fetched anew on every pass that lists it, and
    any reader keyed on ``canonical_url`` sees the homepage. A declared canonical is therefore used only when
    - it is an absolute ``http(s)`` address with a host;
    - its host is the fetched page's own site: the same host, or the same registrable domain (``www.``/``m.``/``amp.``
      and other subdomains, :func:`src.ingest.host_mismatch.check_host`), or two domains :data:`DOMAIN_ALIASES` names as
      one; where the site cannot be read (an IP address, a top-level domain the list has no rule for), only the same host;
    - it is not the site's root (no path, or only ``/index.html``, ``/index.htm`` or ``/index.php``, and no query) while
      the fetched address is not the root itself.
    Real canonicals keep working: an AMP or print version pointing at its article, a URL with tracking parameters, a
    subdomain pointing at the main host. Limits: a section index declared as canonical (``/news``) is not detected (an
    AMP page's canonical is also a prefix of its own path, so a path rule would refuse real ones); a site on a shared
    platform suffix (``*.blogspot.com``) is compared as the platform. Forward-only: stored rows are not rewritten, so an
    article already stored under a homepage canonical is still found only by its content hash, after the fetch."""
    if not declared:
        return final_url
    try:
        dec, fin = urlparse(declared.strip()), urlparse(final_url)
        dec_host, fin_host = dec.hostname, fin.hostname
    except ValueError:
        return final_url
    if dec.scheme not in ("http", "https") or not dec_host or not fin_host:
        return final_url
    if _is_site_root(dec.path) and not dec.query and (not _is_site_root(fin.path) or fin.query):
        return final_url
    dec_host, fin_host = dec_host.rstrip("."), fin_host.rstrip(".")
    if normalize_domain(dec_host) == normalize_domain(fin_host):
        return declared
    check = check_host(dec_host, fin_host)
    if check.state == "same" or (
        check.state == "mismatch" and is_equivalent_domain(check.article_site or "", check.source_site or "")
    ):
        return declared
    return final_url


def _canonical_stored(session: Session, url: str, canonical: str) -> bool:
    """The pre-fetch dedup: is an article with ``canonical`` (``url``'s canonical form) already stored?

    :func:`_exists` on it, then, only for a URL whose authority holds a userinfo, on the form ``url-v1`` gave it (R628): an
    article stored before R628 from ``https://alice:pw@a.example/x`` holds that canonical_url with the userinfo, and without
    this the page would be fetched again on every pass that lists it (the content hash then names it a duplicate, after the
    request). That second read goes to the database directly and marks nothing in the dedup front, whose entries stay exactly
    the canonical forms stored. Costs nothing for a URL without an ``@`` in its authority.

    The url-v1 form keeps the URL's login, and it is this read's one parameter: an error on it names the statement and not its
    values because every engine the app builds hides them (``hide_parameters=True``, the independent read's S1 on R637, which
    replaced the hiding this function did on its own error, Steward 3's R628 read item 5)."""
    if _exists(session, canonical_url=canonical):
        return True
    legacy = url_v1_canonical(url)
    return legacy is not None and session.query(Article.id).filter_by(canonical_url=legacy).first() is not None


def _exists(session: Session, **filters) -> bool:
    """Existence check for a dedup filter (``canonical_url=`` or ``hash=``).

    C12 (2026-07-24 throughput brief, A2): consults the in-memory dedup front
    FIRST when the filter is EXACTLY one of the two known dedup keyspaces. A
    front HIT is unconditionally trustworthy (an exact set -- see
    ``src.ingest.dedup_front``'s module docstring) and skips the
    codec-decrypting DB read entirely -- the field-measured ~90% duplicate
    case. A MISS is NEVER trusted alone (bounded LRU eviction is this
    structure's only imprecision, and it is false-negative-ONLY) -- it always
    falls through to the real query below, and a genuine hit there re-warms
    the front for next time. Any other filter shape (an unrecognised kwarg, or
    more than one) bypasses the front entirely and runs the authoritative
    query unchanged.
    """
    if len(filters) == 1:
        canonical_url = filters.get("canonical_url")
        if canonical_url and canonical_url in seen_canonical_url():
            return True
        content_hash = filters.get("hash")
        if content_hash and content_hash in seen_content_hash():
            return True
    found = session.query(Article.id).filter_by(**filters).first() is not None
    if found and len(filters) == 1:
        mark_stored(canonical_url=filters.get("canonical_url"), content_hash=filters.get("hash"))
    return found
