"""Per-tag scraping coverage — an honest read of how far the rotating,
per-tag collection has reached, built ENTIRELY from real fetch timestamps.

The scheduler scrapes continuously, stratified by language and tag (a rotation,
never a fixed queue), so collection never "finishes". This module answers the
plain questions a user actually asks — *which tags have been scraped, how many
sources remain, at what percentage* — without inventing a number or a score.

The only signal used is what the collector already records: one
:class:`~src.database.models.FeedFetchState` row per RSS source, written on
every fetch (``last_checked_at`` / ``last_status`` / ``skip_until``). A source
with no state row has simply not been reached yet. Nothing here writes, and no
migration is needed.

Honesty notes carried into the payload:
  * ``reach`` = the headline (ever-fetched / total): the "how many remain" answer
    while a fresh catalog gets its first pass. ``fresh`` (within a STATED window)
    and ``backed_off`` (de-churn, NOT failure) sit alongside so steady-state is
    never misread as stalled.
  * A source with several tags counts under EACH of its tags (overlapping,
    stated) — this is coverage, not a partition.
  * CRAWL sources (no ``rss_url``) get no per-fetch state, so their reach is not
    tracked; they are counted separately and never silently dropped.
  * Counts and percentages only. No quality/priority score anywhere.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import Row, case, func
from sqlalchemy.orm import Session

from src.catalog.qualification import STATUS_QUALIFIED
from src.database.models import FeedFetchState, Source
from src.ingest import outcome_history
from src.ingest.pipeline import FEED_STATUS_NOT_READ

DEFAULT_FRESH_WINDOW_HOURS = 24
_UNTAGGED = "·untagged"


def _split_tags(raw: str | None) -> list[str]:
    """The catalog's comma-separated tag string → a clean list (order kept)."""
    return [t.strip() for t in (raw or "").split(",") if t.strip()]


def _status_bucket(status: int | None) -> str:
    if status is None:
        return "unknown"
    # The collector reads a feed only on a 200 or a 304 (``_record_feed_state``); the fetcher raises on every other
    # status, a 204 or a 3xx with no Location included, and since row 448 that failure is recorded with its status
    # (``_record_feed_failure``). So the stored status alone says which: 200 / 304 were read, anything else failed.
    if status == 304:
        return "unchanged"
    if status == 200:
        return "ok"
    return "error"


def _failure_class(status: int | None) -> str:
    """The reason class of a failed check (R848), from the one thing the record keeps: the HTTP status the failure named, or
    ``0`` when it named none (a network error, a refusal, or a robots refusal: ``src/ingest/pipeline.py:feed_failure_status``).
    A class, never the failure's text: the record holds no address to show."""
    if status is not None and 400 <= status < 500:
        return "http_4xx"
    if status is not None and 500 <= status < 600:
        return "http_5xx"
    if status == 0:
        return "no_http_status"
    if status == FEED_STATUS_NOT_READ:
        return "not_parsed"
    return "other"


def _newest_pass_deferred(newest: str | None) -> bool:
    """Whether a feed's newest recorded pass (the JSON SQLite cut out of ``recent_outcomes``) read the feed, deferred entries to
    the site's Crawl-delay and stored nothing (row 526's deferral pass, :func:`outcome_history.is_deferral_pass`). Anything
    unreadable is ``False``."""
    if not newest:
        return False
    return outcome_history.trailing_deferral_passes(f"[{newest}]") > 0


def _new_bucket() -> dict:
    return {
        "total": 0,  # enabled RSS sources carrying this tag
        "reached": 0,  # last check was READ: a 200 or a 304 (R848)
        "failed": 0,  # last check on record FAILED (an HTTP error, or no HTTP status)
        "failed_by_reason": {"http_4xx": 0, "http_5xx": 0, "no_http_status": 0, "not_parsed": 0, "other": 0},
        "fresh": 0,  # read within the window (a failed check is never fresh)
        "backed_off": 0,  # currently in de-churn backoff (not a failure)
        "deferred": 0,  # read, but its newest pass deferred entries to the site's Crawl-delay and stored nothing (row 532)
        "crawl": 0,  # crawl (non-RSS) sources — reach not tracked
        "_oldest": None,  # oldest last_checked_at among reached (datetime)
        "status": {"ok": 0, "unchanged": 0, "error": 0, "unknown": 0},
    }


def _finalize(bucket: dict, now: datetime) -> dict:
    total = bucket["total"]
    reached = bucket["reached"]
    oldest = bucket.pop("_oldest")
    # "Not read": no check on record that was either read or failed (R848: never counted as fresh or reached).
    bucket["not_read"] = total - reached - bucket["failed"]
    bucket["stale"] = reached - bucket["fresh"]
    bucket["reach_pct"] = round(reached / total, 4) if total else 0.0
    bucket["fresh_pct"] = round(bucket["fresh"] / total, 4) if total else 0.0
    bucket["oldest_reached_age_seconds"] = (
        int((now - oldest).total_seconds()) if oldest is not None else None
    )
    return bucket


def tag_coverage(
    session: Session, *, fresh_window_hours: int = DEFAULT_FRESH_WINDOW_HOURS
) -> dict:
    """Compute per-tag scraping coverage from real fetch state.

    ``fresh_window_hours`` defines what "fresh" means and is echoed in the
    payload so the window is always visible (never an implicit judgement).
    """
    now = datetime.now(UTC)
    window = timedelta(hours=max(1, int(fresh_window_hours)))

    # One row per RSS source that has ever been fetched.
    # The four columns the loop below reads, not the entity: the validators (etag, last_modified) are strings of up to 512 and 128
    # characters a row and this panel reads neither. 86,000 feed states, same seeded store and shipped statements: 1,216-1,312 ms and 152.5 MB of
    # Python allocation as entities against 548-571 ms and 47.9 MB as columns (keyword-lane/entity-load-sweep-part2-2026-10-27.md, re-measured).
    states: dict[int, Row] = {
        st.source_id: st
        for st in session.query(
            FeedFetchState.source_id,
            FeedFetchState.last_checked_at,
            FeedFetchState.skip_until,
            FeedFetchState.last_status,
            # Row 532: the NEWEST recorded pass only (about 40 bytes), cut out by SQLite, never the whole history; a value that is
            # not valid JSON reads as none rather than failing the panel.
            case(
                (func.json_valid(FeedFetchState.recent_outcomes) == 1,
                 func.json_extract(FeedFetchState.recent_outcomes, "$[#-1]")),
                else_=None,
            ).label("newest_pass"),
        )
    }

    tags: dict[str, dict] = {}
    totals = _new_bucket()
    crawl_total = 0

    def bucket_for(tag: str) -> dict:
        return tags.setdefault(tag, _new_bucket())

    # Q1114 = a: this panel's population is ENABLED sources, which is NOT the headline
    # `enabled AND qualified`. Since Q1101 a source is enabled well before it is admitted,
    # so some of the rows counted here are ones collection will never touch as they stand
    # -- counted separately and SAID, rather than left inside a total that reads as
    # "what we collect".
    rows = (
        session.query(Source.id, Source.tags, Source.rss_url, Source.status)
        .filter(Source.enabled.is_(True))
        .all()
    )
    not_collectable = sum(1 for *_, status in rows if status != STATUS_QUALIFIED)
    for sid, raw_tags, rss_url, _status in rows:
        tag_list = _split_tags(raw_tags) or [_UNTAGGED]

        if not rss_url:  # crawl source — reach not tracked, but counted honestly
            crawl_total += 1
            totals["crawl"] += 1
            for tag in tag_list:
                bucket_for(tag)["crawl"] += 1
            continue

        st = states.get(sid)
        checked = st.last_checked_at if st else None
        if checked is not None and checked.tzinfo is None:
            checked = checked.replace(tzinfo=UTC)
        sbucket = _status_bucket(st.last_status if st else None)
        # R848: only a check that was READ (200 / 304) counts as reached or fresh. A failed check is recorded since row 448
        # (pipeline._record_feed_failure) and counts as failed, with its reason class; a source with no check on record is
        # "not read". The time alone is never evidence of a read.
        read_ok = checked is not None and sbucket in ("ok", "unchanged")
        failed = checked is not None and sbucket == "error"
        reason = _failure_class(st.last_status) if failed and st is not None else None
        fresh = read_ok and checked is not None and (now - checked) <= window
        # Row 532: a feed READ whose newest recorded pass deferred entries to the site's own Crawl-delay and stored nothing
        # (row 526's deferral pass) is reached, and is also counted here, so a site whose wait outlasts every pass is seen.
        deferred = read_ok and st is not None and _newest_pass_deferred(st.newest_pass)
        skip_until = st.skip_until if st else None
        if skip_until is not None and skip_until.tzinfo is None:
            skip_until = skip_until.replace(tzinfo=UTC)
        # "Backed off" is the de-churn of a feed that was READ (the label says "not failures"): since row 454 a failing feed
        # is backed off too, and it is counted under "failed" with its reason, never here.
        backed_off = skip_until is not None and skip_until > now and not failed

        for target in (totals, *(bucket_for(t) for t in tag_list)):
            target["total"] += 1
            if failed and reason is not None:
                target["failed"] += 1
                target["failed_by_reason"][reason] += 1
            if read_ok:
                target["reached"] += 1
                oldest = target["_oldest"]
                if oldest is None or checked < oldest:
                    target["_oldest"] = checked
            if fresh:
                target["fresh"] += 1
            if backed_off:
                target["backed_off"] += 1
            if deferred:
                target["deferred"] += 1
            target["status"][sbucket] += 1

    out_tags = [
        {"tag": tag, **_finalize(bucket, now)}
        for tag, bucket in tags.items()
    ]
    # Least-reached first: the honest worklist of what still needs a pass.
    out_tags.sort(key=lambda b: (b["reach_pct"], -b["total"]))

    return {
        "as_of": now.isoformat(),
        "fresh_window_hours": int(fresh_window_hours),
        "method": (
            "Reach = RSS sources whose last check was read (HTTP 200 or 304) / total, "
            "per tag, from the collector's own fetch records. Failed = the last check "
            "failed, by reason class (HTTP 4xx, HTTP 5xx, no HTTP status: a network "
            "error or a refusal, or the feed answered and the app could not read it or "
            "stopped at its own time, memory or size limit). Not read = no check on record. Fresh = read within "
            "the window above; a failed check is never fresh. Deferred = read, but its newest pass "
            "deferred entries to the site's own Crawl-delay and stored nothing. A source counts under "
            "each of its tags. Counts only, no score. "
            "The population is ENABLED sources — not the headline 'enabled and "
            "qualified', so these totals are larger than what collection reaches."
        ),
        "caveat": (
            "Continuous scraping never finishes — this is reach and freshness, "
            "not completion. Backed-off feeds are a temporary de-churn, not "
            "failures. Crawl (non-RSS) sources have no per-fetch state, so their "
            "reach is not tracked (counted separately)."
        ),
        "totals": _finalize(totals, now),
        "crawl_sources": crawl_total,
        # Q1114's "the other predicates are labelled where they appear", as a NUMBER rather
        # than a sentence: how many of the enabled sources counted above collection will
        # not touch as they stand, because they carry no qualified verdict. Zero is a real
        # measurement here (every enabled source is admitted) and is published as one.
        "enabled_not_collectable": int(not_collectable),
        "not_collectable_note": (
            "Counted in the totals above because they are enabled, but collection will "
            "not touch them as they stand: they carry no qualified verdict. Judging "
            "admits a source automatically, so this number falls on its own as the "
            "backlog is worked through."
        ),
        "tags": out_tags,
    }
