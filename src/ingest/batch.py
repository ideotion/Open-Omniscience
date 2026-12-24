"""
Collector-path write batching (P1.8): N articles per gate window, zero loss.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Why this exists (field event 2026-07-09): across one 21.6-hour, 50-worker
collect pass the single-writer gate accrued 847,351 s of cumulative write-wait
(~22% of all worker time; 234,551 contentions, max single wait 438 s). The
per-article store paid THREE gate windows + fsyncs per stored article (article
commit, keyword-index commit, link commit). This module batches the collector's
stores so several articles share ONE write transaction — the long-deferred
strategy-P1.3 item, now with its live justification.

The two invariants that shape the design:

  * THE GATE IS NEVER HELD ACROSS A FETCH. Workers fetch + extract first (pure
    network/CPU, no DB writes), stage the extracted result — the raw HTML is
    dropped at stage time (links are pre-extracted), so a batch holds only
    extracted text — and the buffered batch is written in one short gate window
    at flush. A batch is bounded by count AND by staged-text bytes (this is the
    OOM session: buffering must never become its own accumulation).

  * ZERO LOSS. In-batch dedup keys on the ACTUAL unique column
    (``articles.hash`` — the email-import lesson), a flush re-checks the DB
    (another worker may have stored the same content since staging), and a
    batch commit that still collides/locks is ROLLED BACK AND REDONE ONE
    ARTICLE AT A TIME (the proven ``ingest_emails`` fallback), so a single
    collision never drops its batch-mates. The redo path reuses the existing
    per-article store semantics (retry on transient locks; a duplicate is
    counted, never raised).

``OO_COLLECT_COMMIT_BATCH`` sizes the batch (default 8, deliberately
conservative); ``0`` disables batching entirely — the byte-identical legacy
per-article path.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from src.ingest import flush_stats
from src.ingest.fetch_verdict import address_secrets, failure_url
from src.ingest.held_text import release_hash
from src.monitoring.secret_scrub import log_failure
from src.utils.url_utils import fetched_host as _fetched_host_of

if TYPE_CHECKING:  # pragma: no cover - typing only
    from src.database.models import Source

_LOG = logging.getLogger("ingest.batch")

# A batch is bounded by staged-text BYTES as well as count: this is the OOM
# session — the batching fix must never become its own memory accumulation.
_BATCH_MAX_TEXT_BYTES = 4 * 1024 * 1024
# C14 (2026-07-24 throughput brief, A4): under measured memory pressure the cap
# shrinks to this smaller value -- a worker's peak per-batch buffer footprint
# drops exactly when the bandwidth governor's own mem-low floor (collect_perf.py,
# _DEFAULT_MEM_FLOOR_MB) would otherwise be parking permits at ~2. Deliberately
# NOT zero/one-article-at-a-time: still batches a FEW articles per commit
# (avoiding a full reversion to the pre-P1.8 per-article gate-window cost) while
# using a quarter of the healthy-machine ceiling.
_BATCH_MAX_TEXT_BYTES_UNDER_PRESSURE = 1 * 1024 * 1024
# The SAME floor the governor reacts to (collect_perf._DEFAULT_MEM_FLOOR_MB) --
# both react to the identical pressure signal, at the same point, rather than
# inventing a second threshold that could disagree with the governor's own.
_MEM_PRESSURE_FLOOR_MB = 512.0


def collect_batch_size() -> int:
    """The collector commit-batch size (0 = batching disabled, legacy path)."""
    try:
        return max(0, int(os.getenv("OO_COLLECT_COMMIT_BATCH", "8")))
    except (TypeError, ValueError):
        return 8


def _pk(index: int) -> int:
    """The surrogate key for a staged article in one flush's derivative map.

    NEGATIVE by construction (C16): a staged row has no id until the flush, and
    ``reindex_parallel`` prints this key as "article %s" in its watchdog and
    error logs -- a positive surrogate would name an unrelated REAL article to a
    future session reading that log."""
    return -(index + 1)


def _available_mem_mb() -> float | None:
    """Best-effort available-RAM reading (MEASURED, never fabricated) --
    mirrors src.scheduler.memguard's own resilience: any failure (no psutil, a
    sandbox) returns None, so an unreadable machine never trips the shrink and
    never silently assumes pressure that was not actually measured."""
    try:
        import psutil

        return round(psutil.virtual_memory().available / (1024 * 1024), 1)
    except Exception:  # noqa: BLE001 - a reading is best-effort
        return None


def staged_text_cap_bytes(mem_avail_mb: float | None = None) -> int:
    """The staged-text byte cap for a batch -- the default (4 MiB) on a
    healthy machine OR when no reading is available at all (never assume
    pressure from silence), shrunk to ``_BATCH_MAX_TEXT_BYTES_UNDER_PRESSURE``
    when measured available RAM is below ``_MEM_PRESSURE_FLOOR_MB`` -- the
    SAME floor the bandwidth governor already backs off workers at. A smaller
    in-process buffer per worker means MORE of the machine's scarce headroom
    stays available for everything else, which is exactly the reading the
    governor itself is watching -- so shrinking this cap under pressure works
    WITH the governor's own signal instead of against it.

    ``mem_avail_mb`` is injectable (tests; also lets a caller reuse an
    already-fetched reading rather than a fresh psutil call per batch).
    """
    avail = mem_avail_mb if mem_avail_mb is not None else _available_mem_mb()
    if avail is not None and avail < _MEM_PRESSURE_FLOOR_MB:
        return _BATCH_MAX_TEXT_BYTES_UNDER_PRESSURE
    return _BATCH_MAX_TEXT_BYTES


@dataclass
class _StagedArticle:
    """One extracted article buffered for the next batched flush.

    Holds ONLY what the store needs — never the raw HTML (links are extracted
    at stage time, so the multi-MB page is released the moment we stage).
    """

    requested_url: str
    canonical_url: str
    content_hash: str
    title: str | None
    text: str
    published_at: datetime | None
    language: str | None
    author: str | None
    server_ip: str | None
    server_ip_reason: str | None
    fetched_at: datetime | None
    staged_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    links: list[dict] = field(default_factory=list)
    # The host the page was fetched from, after its redirects (queue item 61; src.utils.url_utils.fetched_host).
    fetched_host: str | None = None
    # The feed entry's own date, for a page with none of its own (row 457, R847; src.ingest.feed_entry_date).
    feed_entry_published_at: datetime | None = None


class ArticleBatch:
    """Per-source staging buffer: fetch/extract outside the gate, write in one.

    One instance per source ingest/crawl (per worker session). ``stage()`` is
    pure buffering (no DB writes, no gate); ``flush()`` writes every staged
    article + its keyword index + its links in ONE transaction, with the
    rollback-then-redo-per-article fallback so a collision never drops a
    batch-mate. The final tallies live in ``self.tally`` and are merged by the
    caller AFTER flush (a staged article's disposition is only known then).
    """

    def __init__(
        self,
        session: Session,
        source: Source,
        *,
        size: int | None = None,
        text_cap_bytes: int | None = None,
    ) -> None:
        self._session = session
        self._source = source
        self._size = collect_batch_size() if size is None else max(1, size)
        # C14 (2026-07-24 throughput brief, A4): a per-batch snapshot (this
        # object is short-lived -- one per source ingest/crawl), not a psutil
        # call per stage() -- shrinks under measured memory pressure, else the
        # byte-identical 4 MiB default.
        self._text_cap = (
            staged_text_cap_bytes() if text_cap_bytes is None else max(1, text_cap_bytes)
        )
        self._pending: list[_StagedArticle] = []
        self._pending_text_bytes = 0
        self._pending_hashes: set[str] = set()
        self._pending_canonicals: set[str] = set()
        self.tally: dict[str, int] = {"stored": 0, "duplicate": 0, "errors": 0}
        self._city = self._source_city(source)

    @staticmethod
    def _source_city(source) -> str | None:
        try:
            meta = source.source_metadata
            return meta.city if meta else None
        except Exception:  # noqa: BLE001 - metadata is optional
            return None

    def has_hash(self, content_hash: str) -> bool:
        return content_hash in self._pending_hashes

    def has_canonical(self, canonical: str) -> bool:
        return canonical in self._pending_canonicals

    def stage(
        self, fetched, doc, canonical: str, content_hash: str, *, feed_entry_published_at: datetime | None = None
    ) -> None:
        """Buffer one extracted article (links pre-extracted, HTML dropped)."""
        entry = _StagedArticle(
            requested_url=fetched.requested_url,
            canonical_url=canonical,
            content_hash=content_hash,
            title=doc.title,
            text=doc.text,
            published_at=doc.published_at,
            language=doc.language or self._source.language,
            author=doc.author,
            server_ip=getattr(fetched, "server_ip", None),
            server_ip_reason=getattr(fetched, "server_ip_reason", None),
            fetched_at=fetched.fetched_at,
            links=self._extract_links(fetched.content, fetched.final_url),
            fetched_host=_fetched_host_of(fetched.final_url),
            feed_entry_published_at=feed_entry_published_at,
        )
        self._pending.append(entry)
        self._pending_hashes.add(content_hash)
        self._pending_canonicals.add(canonical)
        self._pending_text_bytes += len(doc.text)
        if len(self._pending) >= self._size or self._pending_text_bytes >= self._text_cap:
            self.flush()

    @staticmethod
    def _extract_links(html: str | None, base_url: str) -> list[dict]:
        """Outbound-link extraction at STAGE time (pure CPU, no DB) so the raw
        HTML is released immediately. Mirrors pipeline._maybe_index_links's
        filter (external only, deduped, capped)."""
        if os.getenv("OO_NO_INDEX") == "1" or not html:
            return []
        try:
            from src.services.link_analyzer import LinkExtractor

            links = LinkExtractor().extract_links(html, base_url=base_url, article_id=0)
            seen: set[str] = set()
            out: list[dict] = []
            for ln in links:
                if ln.get("link_type") != "external":
                    continue
                nu = ln.get("normalized_url") or ln.get("url")
                if not nu or nu in seen:
                    continue
                seen.add(nu)
                out.append(ln)
                if len(out) >= 300:  # guard against pathological link-farm pages
                    break
            return out
        except Exception as exc:  # noqa: BLE001 - link analysis is auxiliary
            log_failure(_LOG, "link extraction at stage time failed", exc, level=logging.WARNING)
            return []

    # -- flush ------------------------------------------------------------- #

    def flush(self) -> None:
        """Write every staged article in ONE gate window; zero loss on failure.

        A failed batched commit rolls back and REDOES the batch one article at
        a time (the proven ``ingest_emails`` fallback) — a single conflict
        never drops its batch-mates. The catch is deliberately BROAD
        (skeptic-hardened): even a non-DB failure mid-flush (a MemoryError
        building rows — this IS the OOM session) must roll back (so
        flushed-uncommitted rows can never leak into a later bookkeeping
        commit unindexed and untallied) and hand every entry to the redo path.
        Never raises; every entry's disposition lands in the tally.
        """
        if not self._pending:
            return
        entries = self._pending
        self._pending = []
        self._pending_hashes = set()
        self._pending_canonicals = set()
        self._pending_text_bytes = 0
        try:
            self._flush_batched(entries)
        except Exception as exc:  # noqa: BLE001 - zero loss outranks tidiness
            self._session.rollback()
            log_failure(_LOG, f"batched collect commit failed; redoing {len(entries)} article(s) one at a time", exc, level=logging.WARNING)
            for e in entries:
                # Per-entry guard (skeptic finding): an unexpected error on ONE
                # redo (e.g. a pool-checkout timeout) must not abort the
                # remaining batch-mates. A skipped article is counted honestly
                # and re-fetched next pass (content-hash dedup keeps it single).
                try:
                    self._store_one(e)
                except Exception as exc:  # noqa: BLE001 - zero loss outranks tidiness
                    self.tally["errors"] += 1
                    # the URL masked, and its userinfo taken out of the error's words too (R621, the independent read's N1): a
                    # database error can quote the row's parameters, the URL among them
                    log_failure(
                        _LOG,
                        f"collect redo: unexpected error storing {failure_url(e.requested_url)}; recounted as an error, asked for again on the next passes (up to 3 in a row)",
                        exc,
                        *address_secrets(e.requested_url),
                        level=logging.WARNING,
                    )

    def _flush_batched(self, entries: list[_StagedArticle]) -> None:
        from src.database.models import Article
        from src.ingest.dedup_front import mark_stored
        from src.ingest.pipeline import _CustodyBatch, _exists, _maybe_record_custody

        # Row 446: the flush's phases for the pass's ``collector_flush`` block (src/ingest/flush_stats.py). Clock reads only.
        clock = time.monotonic
        phases: dict[str, float] = {}
        t = clock()
        to_store: list[tuple[_StagedArticle, Article]] = []
        dups = 0
        for e in entries:
            # Re-check the DB at flush time: another worker may have stored the
            # same content since this entry was staged (reads never gate).
            if _exists(self._session, hash=e.content_hash):
                dups += 1
                continue
            to_store.append((e, self._article_row(e)))
        phases["exists"] = clock() - t
        hold_s = 0.0
        if to_store:
            # C16 (2026-07-24 throughput brief, S-D): STAGE, then gate. Every
            # DB-FREE step of index_article -- keyword extraction, sentiment, and
            # the when/where/who EXTRACTION half -- runs HERE, before the gate
            # window opens, so the window holds only DML. Nothing about WHAT is
            # computed changes; only where. See _precompute.
            t = clock()
            derivs = self._precompute(to_store)
            for e, _ in to_store:
                release_hash(self._session, e.content_hash)
            for _, a in to_store:
                self._session.add(a)
            gate = clock()
            phases["precompute"] = gate - t
            # The ONE gate window for the whole batch opens at this flush (ids
            # are assigned here) and closes at the commit below.
            self._session.flush()
            t = clock()
            phases["insert"] = t - gate
            index_s = links_s = 0.0
            if os.getenv("OO_NO_INDEX") != "1":
                from src.analytics.extract import get_extractor
                from src.analytics.store import articles_with_stored_mentions

                extractor = get_extractor("baseline")
                # ONE statement for the batch, not one per article: an article the flush just inserted has no mention rows unless its id was handed
                # out AGAIN over rows a tool with foreign keys off left behind (index_article's docstring); those are indexed the old way.
                with_rows = articles_with_stored_mentions(self._session, [a.id for _, a in to_store])
                for i, (e, a) in enumerate(to_store):
                    self._index_one(a, extractor, content=e.text, deriv=derivs.get(_pk(i)), has_stored_rows=a.id in with_rows)
                    t_links = clock()
                    self._links_one(a.id, e.links)
                    links_s += clock() - t_links
                index_s = clock() - t - links_s
            phases["index"] = index_s
            phases["links"] = links_s
            t = clock()
            self._session.commit()
            end = clock()
            phases["commit"] = end - t
            hold_s = end - gate
        # Tally ONLY after the commit succeeded (skeptic finding D1): a failed
        # batch redoes EVERY entry, and a duplicate counted here would then be
        # recounted by the redo — 3 dispositions for 2 staged articles.
        self.tally["duplicate"] += dups
        self.tally["stored"] += len(to_store)
        # One custody log for the whole flush (opening one costs a key derivation, 163 ms of thread CPU); it lives for this
        # loop and is closed when the block ends, however it ends.
        with _CustodyBatch() as custody:
            for e, a in to_store:
                _maybe_record_custody(a, batch=custody)
                # C12: the store is now CONFIRMED committed -- populate the dedup
                # front so a near-future re-check of the same content (the
                # field-measured re-served-feed-item case) skips the DB entirely.
                mark_stored(canonical_url=e.canonical_url, content_hash=e.content_hash)
        if to_store:
            phases["after_commit"] = clock() - end
            flush_stats.record(phases, articles=len(to_store), hold_s=hold_s)

    def _precompute(self, to_store: list) -> dict:
        """The DB-free half of ``index_article`` for the whole batch, computed
        BEFORE the gate window opens (C16 / S-D).

        Returns ``{surrogate_key: ArticleDerivatives}``. Runs in THIS thread --
        the ``reindex_parallel`` PROCESS POOL is deliberately not wired here; see
        the note at the bottom of this docstring.

        Why it is safe to run before the flush: every input is read off the
        staged entry or the still-TRANSIENT ``Article`` row, so nothing touches
        the session (no query, hence no autoflush, hence no chance of handing the
        gate to a read -- the 2026-07-09 ETA/P1.8 lesson).

        BYTE-IDENTICAL BY CONSTRUCTION. Each argument is the same value
        ``index_article`` would have computed inline, from the same object:

          * ``_resolve_known_language(a, e.text)`` is the SAME function
            index_article calls, and it MUTATES ``a.detected_language`` -- which
            is why calling it here is not merely equivalent but better: the
            deduction now rides the INSERT instead of becoming an UPDATE inside
            the gate, and index_article's own second call short-circuits on the
            value this one stored. (When detection is INCONCLUSIVE nothing is
            stored, so that one case pays a second ``detect_language`` inside the
            gate; this mirrors ``reindex_articles``, which has the same shape.)
          * the extractor gets ``lang or "en"``; sentiment gets ``lang``.
          * ``extract_dates`` gets ``a.language`` -- the article's OWN column,
            exactly what ``datestore.store_for_article`` passes on the inline
            path. NOT ``lang``: feeding it the deduced language would raise
            recall (the tables are language-gated) and is therefore a BEHAVIOUR
            change, which this move must not smuggle in. Recorded as an open
            item instead.
          * ``extract_locations`` gets ``a.country`` (None on this path, as
            ``_article_row`` sets no country -- the same None the inline
            ``whostore.store_places_for_article`` reads off the article).
          * the anchor is ``a.published_at or a.created_at``, as
            ``store_for_article`` computes it; ``today`` stays the store's own
            default.

        THE SURROGATE KEY IS NEGATIVE. These rows have no id until the flush, so
        the derivative map is keyed by ``-(index + 1)``. Negative because a real
        article id is always positive: ``reindex_parallel``'s watchdog and error
        logs print the key as "article %s", and a positive surrogate would name
        an unrelated real row in a log a future session reads.

        THE PROCESS POOL IS A DELIBERATE OMISSION, not an oversight. Two measured
        reasons: (a) ``collect_batch_size()`` defaults to 8, below
        ``reindex_parallel._MIN_PARALLEL_BATCH`` (16), so ``precompute_batch``
        would take its serial path on every shipped configuration -- a dormant
        mechanism that still LOOKS wired; and (b) above that default the
        collector runs up to ``collect_parallelism`` (default 50) source workers
        concurrently, each of which would spawn its own pool of up to 8 worker
        processes with nothing arbitrating between them. ``reindex_parallel``'s
        pool is safe precisely because it has ONE caller at a time (an import or
        re-index that has taken the exclusive hold). The recoverable win here is
        the gate window, and that is recovered in full by running serially
        OUTSIDE it.
        """
        from src.analytics.extract import get_extractor
        from src.analytics.reindex_parallel import compute_derivatives_with_www
        from src.analytics.store import _resolve_known_language

        if os.getenv("OO_NO_INDEX") == "1":
            return {}
        extractor = get_extractor("baseline")
        out: dict = {}
        for i, (e, a) in enumerate(to_store):
            lang = _resolve_known_language(a, e.text)
            observed = a.published_at or a.created_at
            out[_pk(i)] = compute_derivatives_with_www(
                extractor,
                _pk(i),
                e.text,
                title=a.title or "",
                extraction_language=lang or "en",
                sentiment_language=lang,
                date_language=a.language,
                country=a.country,
                anchor_iso=observed.date().isoformat() if observed else None,
            )
        return out

    def _article_row(self, staged: _StagedArticle):
        from src.database.models import Article

        return Article(
            url=staged.requested_url,
            canonical_url=staged.canonical_url,
            source_id=self._source.id,
            title=staged.title,
            content=staged.text,
            published_at=staged.published_at,
            feed_entry_published_at=staged.feed_entry_published_at,
            language=staged.language,
            hash=staged.content_hash,
            author=staged.author,
            word_count=len(staged.text.split()),
            created_at=staged.staged_at,
            updated_at=staged.staged_at,
            server_ip=staged.server_ip,
            server_ip_reason=staged.server_ip_reason,
            ip_observed_at=staged.fetched_at,
            fetched_host=staged.fetched_host,
        )

    def _index_one(self, article, extractor, *, content=None, deriv=None, has_stored_rows: bool = True) -> None:
        """Keyword/WWW indexing inside the batch transaction, isolated by a
        SAVEPOINT: an extractor bug costs THAT article its indexing (as the
        legacy best-effort path does), never the batch. A transient lock is
        re-raised so the whole batch takes the rollback-and-redo path (where
        the retry lives).

        ``deriv`` (C16) carries the DB-free half already computed OUTSIDE the
        gate by :meth:`_precompute`, so only DML runs in this window. ``None``
        -- or a derivative whose own precompute FAILED -- means "not
        precomputed", which index_article reads as "compute it inline": correct
        and slower for that one article, never silently empty. This is the same
        three-way read ``reindex_articles._derived_args`` performs.

        ``has_stored_rows`` (default True: the article's mention rows are read, as before): False only when the caller asked, for the whole flush,
        which of these articles' ids already carry mention rows (``articles_with_stored_mentions``) and this one does not."""
        from src.analytics.store import index_article
        from src.database.write import is_locked_error

        terms = sentiment = www = None
        if deriv is not None and deriv.error is None:
            terms = deriv.terms
            sentiment = (deriv.sentiment_score, deriv.sentiment_label)
            www = deriv.www
        try:
            with self._session.begin_nested():
                index_article(
                    self._session,
                    article,
                    extractor=extractor,
                    country=self._source.country,
                    city=self._city,
                    commit=False,
                    content=content,
                    precomputed_terms=terms,
                    precomputed_sentiment=sentiment,
                    precomputed_www=www,
                    inserted_in_this_transaction=not has_stored_rows,  # the flush gave it its id and nothing stored carries that id: no rows to read
                )
        except Exception as exc:  # noqa: BLE001 - indexing is auxiliary per article
            if is_locked_error(exc):
                raise
            log_failure(_LOG, f"keyword indexing failed for article {article.id} (kept unindexed)", exc, level=logging.WARNING)

    def _links_one(self, article_id: int, links: list[dict]) -> None:
        from src.database.write import is_locked_error

        if not links:
            return
        try:
            with self._session.begin_nested():
                self._session.add_all(_link_rows(article_id, links))
        except Exception as exc:  # noqa: BLE001 - link analysis is auxiliary
            if is_locked_error(exc):
                raise
            log_failure(_LOG, f"link indexing failed for article {article_id}", exc, level=logging.WARNING)

    # -- the per-article redo path (zero loss) ------------------------------ #

    def _store_one(self, staged: _StagedArticle) -> None:
        """The safe per-article path used on a batch failure: exactly the
        legacy store semantics (retry transient locks; a duplicate is counted;
        an exhausted lock is logged + counted, never raised — no batch-mate is
        ever dropped because a sibling collided)."""
        from src.database.write import run_write_with_retry
        from src.ingest.dedup_front import mark_stored
        from src.ingest.pipeline import (
            _exists,
            _maybe_index_keywords,
            _maybe_record_custody,
        )

        if _exists(self._session, hash=staged.content_hash):
            self.tally["duplicate"] += 1
            return
        holder: dict = {}

        def _work() -> None:
            # Rebuilt each attempt: a rollback expunges pending objects.
            a = self._article_row(staged)
            release_hash(self._session, staged.content_hash)
            self._session.add(a)
            self._session.commit()
            holder["article"] = a

        try:
            run_write_with_retry(_work, session=self._session, label="collect batch redo")
        except IntegrityError:
            self._session.rollback()
            self.tally["duplicate"] += 1
            return
        except OperationalError:
            self._session.rollback()
            self.tally["errors"] += 1
            _LOG.warning(
                "collect redo: an article could not be stored (transient db "
                "error); skipped this pass, asked for again on the next passes (up to 3 in a row)"
            )
            return
        article = holder["article"]
        self.tally["stored"] += 1
        _maybe_record_custody(article)
        # C12: populate the dedup front now the redo commit is CONFIRMED.
        mark_stored(canonical_url=staged.canonical_url, content_hash=staged.content_hash)
        _maybe_index_keywords(self._session, article, self._source)
        self._store_links_committed(article.id, staged.links)

    def _store_links_committed(self, article_id: int, links: list[dict]) -> None:
        """Links on the redo path: own small committed write, best-effort."""
        from src.database.write import run_write_with_retry

        if not links or os.getenv("OO_NO_INDEX") == "1":
            return
        try:

            def _work() -> None:
                rows = _link_rows(article_id, links)
                if rows:
                    self._session.add_all(rows)
                self._session.commit()

            run_write_with_retry(_work, session=self._session, label=f"index_links[{article_id}]")
        except Exception as exc:  # noqa: BLE001 - link analysis is auxiliary
            self._session.rollback()
            log_failure(_LOG, "link indexing on redo failed", exc, level=logging.WARNING)


def _link_rows(article_id: int, links: list[dict]) -> list:
    """ArticleLink rows from pre-extracted link dicts (already filtered to
    external + deduped + capped at stage time)."""
    from src.database.models import ArticleLink

    out = []
    for ln in links:
        nu = ln.get("normalized_url") or ln.get("url")
        if not nu:
            continue
        ltext = ln.get("link_text") or None
        out.append(
            ArticleLink(
                article_id=article_id,
                url=(ln.get("url") or nu)[:1000],
                normalized_url=nu[:1000],
                link_text=ltext[:500] if ltext else None,
                position=ln.get("position"),
                link_type="external",
            )
        )
    return out
