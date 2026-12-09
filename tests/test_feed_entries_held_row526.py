"""Row 526 (R869): a feed read with a 200 whose entries were not all got keeps its old validators, and a crawl-supplement
outlet whose step raised still rotates.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A. Before, a 200 stored its new ETag / Last-Modified and advanced the "quiet" back-off whenever nothing was stored, even when
entries were deferred by the host's Crawl-delay or got no answer at all. The next pass then sent the new validator, got a 304,
and the entries that were never fetched were not asked for again until the feed changed. Now:

  * any entry deferred or unanswered -> the old validators stay (the read itself, status and time, is still recorded);
  * only deferrals -> the back-off is left as it was (not quiet, and not rushed: the Crawl-delay paces the entries);
  * any unanswered entry -> the failure back-off climbs as before, so a host that is down is never asked again sooner;
  * an entry the host answered (a 404) -> unchanged: the validator is stored, the quiet back-off advances.

B. ``_lane_step_crawl`` left an outlet whose step raised unstamped, so it stayed first in the rotation and took a slot of every
pass. It is now stamped and counted as failed by its exception's class name; a Stop still leaves it unstamped.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from src.database.models import FeedFetchState, Source
from src.database.session import SessionLocal, init_db
from src.ingest import CrawlDelayDeferred, FetchFailed, FetchResult, RobotsUnavailable
from src.ingest.pipeline import ingest_source

_FEED = "https://feed.example/rss"
_RSS = (
    '<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
    '<item><title>a</title><link>https://feed.example/a</link></item>'
    '<item><title>b</title><link>https://feed.example/b</link></item></channel></rss>'
)


def _feed(status: int, etag: str) -> FetchResult:
    return FetchResult(
        requested_url=_FEED, final_url=_FEED, status_code=status, content=_RSS if status == 200 else "",
        content_type="application/rss+xml", fetched_at=datetime.now(UTC), etag=etag,
    )


def _deferred(url: str) -> CrawlDelayDeferred:
    return CrawlDelayDeferred(f"Crawl-delay defers {url}", netloc="feed.example", delay_s=600.0, not_before=time.time() + 600)


def _unanswered(url: str) -> FetchFailed:
    return FetchFailed(f"request error for {url}: ConnectionError")  # the fetcher's own words for a request that got nothing back


def _unresolved(url: str) -> FetchFailed:
    return FetchFailed("cannot resolve host 'feed.example': gaierror")


def _non_public(url: str) -> FetchFailed:
    return FetchFailed(f"refusing to fetch {url!r}: it resolves to a non-public address (10.0.0.1)")


def _robots_refused(url: str) -> RobotsUnavailable:
    return RobotsUnavailable("robots.txt for https://feed.example could not be determined (refused); refusing to fetch", cause="refused")


def _robots_unreachable(url: str) -> RobotsUnavailable:
    return RobotsUnavailable("robots.txt for https://feed.example could not be determined (unreachable); refusing to fetch",
                             cause="unreachable")


def _http_404(url: str) -> FetchFailed:
    return FetchFailed(f"HTTP 404 for {url}")


class _Fetcher:
    """The feed answers 200 with ``etag`` (a 304 when the stored validator is sent back); each entry raises what ``entries`` maps
    it to."""

    def __init__(self, entries: dict, *, etag: str):
        self._entries = entries
        self._etag = etag
        self.calls: list[tuple[str, dict | None]] = []

    def fetch(self, url, *, require_html=True, extra_headers=None, **_kw):
        self.calls.append((url, extra_headers))
        if url == _FEED:
            sent = (extra_headers or {}).get("If-None-Match")
            return _feed(304 if sent == self._etag else 200, self._etag)
        raise self._entries[url](url)


@pytest.fixture()
def db():
    init_db()
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _source(s, *, etag: str | None = '"old"', unchanged: int = 0, skip_until: datetime | None = None) -> Source:
    # Row 811 (b): the database is the worker's own, shared with every file it ran before, and four of them store sources
    # with the same feed URL under ``f-<6 hex>.example`` too. Six hex digits are 24 bits: a domain already taken there
    # broke UNIQUE(domain, feed_key) here once. The whole uuid cannot meet another.
    src = Source(name=f"F {uuid.uuid4().hex[:6]}", domain=f"f-{uuid.uuid4().hex}.example", rss_url=_FEED, language="en",
                 enabled=True, status="qualified")
    s.add(src)
    s.commit()
    if etag is not None:
        s.add(FeedFetchState(source_id=src.id, etag=etag, last_status=200, last_checked_at=datetime.now(UTC) - timedelta(hours=1),
                             consecutive_unchanged=unchanged, skip_until=skip_until))
        s.commit()
    return src


def _state(s, src) -> FeedFetchState:
    s.expire_all()
    return s.get(FeedFetchState, src.id)


def test_some_entries_deferred_keeps_the_old_validator_and_leaves_the_backoff(db):
    """One entry deferred by Crawl-delay, the other a 404: ANY deferral holds the validator, and the back-off does not move."""
    earlier = datetime.now(UTC) + timedelta(minutes=3)
    src = _source(db, unchanged=2, skip_until=earlier)
    tally = ingest_source(db, src, fetcher=_Fetcher({"https://feed.example/a": _deferred, "https://feed.example/b": _http_404},
                                                    etag='"new"'))
    assert tally["crawl_delay_deferred"] == 1 and tally["fetch_failed"] == 1
    st = _state(db, src)
    assert st.etag == '"old"'  # held: the deferred entry stays visible to the next pass
    assert st.last_status == 200 and st.last_checked_at > datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
    assert st.consecutive_unchanged == 2  # not quiet: the de-churn count did not advance
    assert st.skip_until.replace(tzinfo=UTC) == earlier  # not reset, not pushed out either


def test_all_entries_unanswered_keeps_the_old_validator_and_the_failure_backoff_climbs(db):
    """Every entry got no answer: the validator is held, and the back-off climbs exactly as it did, never faster."""
    src = _source(db, unchanged=1)
    tally = ingest_source(db, src, fetcher=_Fetcher(
        {"https://feed.example/a": _unanswered, "https://feed.example/b": _unanswered}, etag='"new"'))
    assert tally["fetch_failed"] == 2
    st = _state(db, src)
    assert st.etag == '"old"'
    assert st.consecutive_unchanged == 2
    assert st.skip_until is not None and st.skip_until.replace(tzinfo=UTC) > datetime.now(UTC)


def test_one_deferred_and_one_unanswered_still_climbs_the_failure_backoff(db):
    """Mixed: the unanswered entry decides the back-off (it climbs, as before), the deferral alone would have left it."""
    src = _source(db, unchanged=3)
    ingest_source(db, src, fetcher=_Fetcher({"https://feed.example/a": _deferred, "https://feed.example/b": _unresolved},
                                            etag='"new"'))
    st = _state(db, src)
    assert st.etag == '"old"'
    assert st.consecutive_unchanged == 4


@pytest.mark.parametrize("failure", [_non_public, _robots_refused], ids=["refused-before-any-request", "robots-refused"])
def test_a_failure_that_repeats_every_pass_does_not_freeze_the_validators(db, failure):
    """A non-public address is refused before any request, and a robots.txt answered 401/403 is the host's answer: both fail the
    same way next pass, so holding the validator for them would freeze it for as long as the entry stays in the feed."""
    src = _source(db)
    ingest_source(db, src, fetcher=_Fetcher({"https://feed.example/a": failure, "https://feed.example/b": failure}, etag='"new"'))
    assert _state(db, src).etag == '"new"'


def test_an_unreachable_robots_txt_holds_the_validators(db):
    src = _source(db)
    tally = ingest_source(db, src, fetcher=_Fetcher(
        {"https://feed.example/a": _robots_unreachable, "https://feed.example/b": _http_404}, etag='"new"'))
    assert tally["robots_unavailable"] == 1
    assert _state(db, src).etag == '"old"'


def test_a_held_validator_makes_the_next_pass_ask_for_the_entries_again(db):
    """End to end: with no prior state, the pass that was deferred stores no validator, so the next pass is a full read that walks
    the entries again instead of a 304 that walks none."""
    src = _source(db, etag=None)
    entries = {"https://feed.example/a": _deferred, "https://feed.example/b": _deferred}
    ingest_source(db, src, fetcher=_Fetcher(entries, etag='"v1"'))
    assert _state(db, src).etag is None
    second = _Fetcher(entries, etag='"v1"')
    tally = ingest_source(db, src, fetcher=second)
    assert tally["not_modified"] == 0 and tally["crawl_delay_deferred"] == 2
    assert [u for u, _ in second.calls] == [_FEED, "https://feed.example/a", "https://feed.example/b"]


def test_entries_the_host_answered_store_the_validator_as_before(db):
    """A 404 is the entry's own answer: the validator is stored and the quiet back-off advances, unchanged by row 526."""
    src = _source(db, unchanged=0)
    ingest_source(db, src, fetcher=_Fetcher({"https://feed.example/a": _http_404, "https://feed.example/b": _http_404},
                                            etag='"new"'))
    st = _state(db, src)
    assert st.etag == '"new"'
    assert st.consecutive_unchanged == 1 and st.skip_until is not None


# --------------------------------------------------------------------------- #
# B. The crawl supplement: a step that raises still rotates
# --------------------------------------------------------------------------- #


def _crawl_session():
    from sqlalchemy.orm import sessionmaker

    from src.database.models import Base
    from tests._app_engine import app_sqlite_engine

    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, future=True)()


def _crawl_source(session, domain, *, last_crawled_at=None, rss_url=None):
    from src.catalog.qualification import STATUS_QUALIFIED

    s = Source(name=f"{domain} {rss_url or ''}", domain=domain, rss_url=rss_url, enabled=True, status=STATUS_QUALIFIED,
               last_crawled_at=last_crawled_at)
    session.add(s)
    session.commit()
    return s


def _no_sitemap(monkeypatch):
    from src.ingest.sitemap import SitemapDiscoveryReport

    monkeypatch.setattr("src.ingest.sitemap.discover_sitemap_urls",
                        lambda fetcher, host, max_urls=None, **_kw: SitemapDiscoveryReport(source_host=host))


def test_an_outlet_whose_step_raised_is_stamped_and_rotates(monkeypatch):
    from src.scheduler.runner import _lane_step_crawl, _select_crawl_candidates
    from src.scheduler.settings import SchedulerSettings

    session = _crawl_session()
    long_ago = datetime(2020, 1, 1, tzinfo=UTC)
    bad = _crawl_source(session, "bad.example")
    bad_sibling = _crawl_source(session, "bad.example", rss_url="https://bad.example/rss", last_crawled_at=long_ago)
    _crawl_source(session, "good.example", last_crawled_at=long_ago)
    _no_sitemap(monkeypatch)

    def _raises(session_, source, *, fetcher, config, start_url=None):
        raise RuntimeError("simulated failure carrying https://bad.example/secret-path")

    monkeypatch.setattr("src.ingest.crawl.crawl_source", _raises)
    settings = SchedulerSettings(crawl_per_pass=1)
    assert [s.domain for s in _select_crawl_candidates(session, settings, 1)] == ["bad.example"]

    result = _lane_step_crawl(session, object(), settings)
    assert result["sources_crawled"] == 0
    assert result["sources_failed"] == 1
    assert result["failed_kinds"] == {"RuntimeError": 1}  # the class name only: the words (an address) are never carried
    session.expire_all()
    assert bad.last_crawled_at is not None and bad_sibling.last_crawled_at.replace(tzinfo=UTC) > long_ago
    # The next pass starts with the other outlet: the failed one no longer holds the front.
    assert [s.domain for s in _select_crawl_candidates(session, settings, 1)] == ["good.example"]


def test_an_outlet_stopped_inside_a_step_that_raised_keeps_its_place(monkeypatch):
    from src.ingest import activate_kill_switch, clear_kill_switch
    from src.scheduler.runner import _lane_step_crawl
    from src.scheduler.settings import SchedulerSettings

    session = _crawl_session()
    stopped = _crawl_source(session, "stopped.example")
    _no_sitemap(monkeypatch)

    def _stop_then_raise(session_, source, *, fetcher, config, start_url=None):
        activate_kill_switch()
        raise RuntimeError("cut by the Stop")

    monkeypatch.setattr("src.ingest.crawl.crawl_source", _stop_then_raise)
    try:
        result = _lane_step_crawl(session, object(), SchedulerSettings(crawl_per_pass=1))
    finally:
        clear_kill_switch()
    assert "sources_failed" not in result  # a Stop is not the outlet's outcome: not counted as a failure either
    session.expire_all()
    assert stopped.last_crawled_at is None  # a Stop is the person's setting: the outlet keeps the front of the rotation


# --------------------------------------------------------------------------- #
# Deferral-only passes: not rushed (three in a row advance the quiet back-off), and recorded as deferrals
# --------------------------------------------------------------------------- #


def _deferral_pass(db, src):
    st = _state(db, src)
    st.skip_until = None  # the next pass is due now; the test reads how the pass moved the back-off
    db.commit()
    return ingest_source(db, src, fetcher=_Fetcher({"https://feed.example/a": _deferred, "https://feed.example/b": _deferred},
                                                   etag='"new"'))


def test_three_deferral_passes_in_a_row_advance_the_quiet_backoff(db):
    from src.ingest import outcome_history

    src = _source(db, unchanged=0)
    _deferral_pass(db, src)
    _deferral_pass(db, src)
    st = _state(db, src)
    assert st.consecutive_unchanged == 0 and st.skip_until is None  # two in a row: left as it was
    _deferral_pass(db, src)
    st = _state(db, src)
    assert st.consecutive_unchanged == 1 and st.skip_until is not None  # the third advances it
    _deferral_pass(db, src)
    assert _state(db, src).consecutive_unchanged == 2  # and every one after it, while the run lasts
    assert _state(db, src).etag == '"old"'  # the validators stay kept throughout
    # Each pass is recorded as the feed READ with its entries DEFERRED, the export's own reason, never quiet or failed.
    passes = outcome_history.parse(_state(db, src).recent_outcomes)
    deferred_at = 1 + outcome_history.ENTRY_OUTCOMES.index("deferred")
    assert [p[0] for p in passes] == [outcome_history.FEED_OUTCOMES.index("read")] * 4
    assert all(p[deferred_at] == 2 for p in passes)
    assert outcome_history.main_outcome(_state(db, src).recent_outcomes) == "deferred"


def test_a_404_beside_a_deferral_every_pass_does_not_keep_the_feed_from_slowing(db):
    """A deferral and an entry the host answers 404 every pass (final review of 42431613d): the deferral keeps the validators,
    and the 404 must not keep the quiet back-off frozen with them, or the feed is read in full at full cadence for as long as both
    stay in it. The third such pass advances it, as with deferrals alone."""
    src = _source(db, unchanged=0)
    entries = {"https://feed.example/a": _deferred, "https://feed.example/b": _http_404}
    for n in range(4):
        st = _state(db, src)
        st.skip_until = None
        db.commit()
        ingest_source(db, src, fetcher=_Fetcher(entries, etag='"new"'))
        assert _state(db, src).consecutive_unchanged == max(0, n - 1)
    assert _state(db, src).etag == '"old"'


def test_trailing_deferral_passes_counts_only_the_newest_run():
    from src.ingest import outcome_history as oh

    deferred = [0] * len(oh.ENTRY_OUTCOMES)
    deferred[oh.ENTRY_OUTCOMES.index("deferred")] = 3
    stored = list(deferred)
    stored[oh.ENTRY_OUTCOMES.index("stored")] = 1
    raw = oh.appended(None, "read", deferred)
    raw = oh.appended(raw, "read", stored)
    raw = oh.appended(raw, "read", deferred)
    raw = oh.appended(raw, "read", deferred)
    assert oh.trailing_deferral_passes(raw) == 2
    assert oh.trailing_deferral_passes(oh.appended(raw, "not_modified")) == 0
    assert oh.trailing_deferral_passes(None) == 0
    # A host-answered failure beside the deferral keeps the pass in the run; a store error of our own ends it, as a store does.
    failed = list(deferred)
    failed[oh.ENTRY_OUTCOMES.index("http_4xx")] = 1
    failed[oh.ENTRY_OUTCOMES.index("non_article")] = 1
    assert oh.trailing_deferral_passes(oh.appended(raw, "read", failed)) == 3
    store_error = list(deferred)
    store_error[oh.ENTRY_OUTCOMES.index("store_error")] = 1
    assert oh.trailing_deferral_passes(oh.appended(raw, "read", store_error)) == 0
    assert not oh.is_deferral_pass([0] * len(oh.ENTRY_OUTCOMES))


def _tls_refused(url: str) -> FetchFailed:
    return FetchFailed(f"request error for {url}: HTTPSConnectionPool(host='x', port=443): Max retries exceeded "
                       "(Caused by SSLError(SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED]')))")


def test_a_certificate_refusal_does_not_hold_the_validators(db):
    """Classified ``connect`` by its words, but the same refusal every pass: never held."""
    src = _source(db)
    ingest_source(db, src, fetcher=_Fetcher({"https://feed.example/a": _tls_refused, "https://feed.example/b": _tls_refused},
                                            etag='"new"'))
    assert _state(db, src).etag == '"new"'


def test_no_answer_entries_hold_the_validators_for_three_passes_at_most(db):
    """A failure the words cannot tell from a passing one would otherwise freeze the validators: held three passes in a row,
    stored on the fourth (as before row 526), so the entry comes back with the feed's next change."""
    src = _source(db)
    entries = {"https://feed.example/a": _unanswered, "https://feed.example/b": _unanswered}
    for _ in range(3):
        st = _state(db, src)
        st.skip_until = None
        db.commit()
        ingest_source(db, src, fetcher=_Fetcher(entries, etag='"new"'))
        assert _state(db, src).etag == '"old"'
    st = _state(db, src)
    st.skip_until = None
    db.commit()
    ingest_source(db, src, fetcher=_Fetcher(entries, etag='"new"'))
    assert _state(db, src).etag == '"new"'


def test_the_unreachable_robots_words_are_the_fetchers_own():
    """``_ROBOTS_UNREACHABLE`` is matched against the refusal's text: pinned to what the real fetcher writes when the robots.txt
    read gets no answer, so a change of wording there cannot silently switch the hold off."""
    import requests

    from src.ingest import EthicalFetcher
    from src.ingest.pipeline import _ROBOTS_UNREACHABLE
    from src.monitoring.secret_scrub import record_text

    class _NoAnswer:
        headers: dict = {}

        def get(self, url, **_kw):
            raise requests.ConnectionError("no answer")

    fetcher = EthicalFetcher(min_interval_s=0.0, retry_backoff_s=0.0, session=_NoAnswer())
    with pytest.raises(RobotsUnavailable) as caught:
        fetcher.fetch("https://unreachable.example/a", require_html=True)
    assert caught.value.cause == "unreachable"
    assert _ROBOTS_UNREACHABLE in record_text(caught.value, typed=False)


def test_a_feed_with_a_repeating_refusal_still_holds_a_new_no_answer(db):
    """Mixed feed: entry a is refused by its certificate every pass, entry b answers 404, for three passes; then b gets no answer
    for the first time. That first no-answer pass is held: the run counts only what each pass saw, never the coarse counts."""
    src = _source(db)
    steady = {"https://feed.example/a": _tls_refused, "https://feed.example/b": _http_404}
    for i in range(3):
        st = _state(db, src)
        st.skip_until = None
        db.commit()
        ingest_source(db, src, fetcher=_Fetcher(steady, etag=f'"v{i}"'))
    assert _state(db, src).etag == '"v2"'
    st = _state(db, src)
    st.skip_until = None
    db.commit()
    ingest_source(db, src, fetcher=_Fetcher({"https://feed.example/a": _tls_refused, "https://feed.example/b": _unanswered},
                                            etag='"v3"'))
    assert _state(db, src).etag == '"v2"'  # held: b is asked for again next pass


def test_a_robots_refused_entry_does_not_keep_a_deferral_run_from_counting(db):
    """Deferrals plus a robots refusal: the refused page was never asked for, so the pass is still a deferral pass and the third
    such pass advances the quiet back-off."""
    src = _source(db, unchanged=0)
    entries = {"https://feed.example/a": _deferred, "https://feed.example/b": _robots_refused}
    for _ in range(3):
        st = _state(db, src)
        st.skip_until = None
        db.commit()
        ingest_source(db, src, fetcher=_Fetcher(entries, etag='"new"'))
    assert _state(db, src).consecutive_unchanged == 1


def test_a_pass_with_every_entry_answered_ends_the_no_answer_run(db):
    """Three held passes, one pass where everything answered, then no answer again: the run started over, so it is held."""
    src = _source(db)
    down = {"https://feed.example/a": _unanswered, "https://feed.example/b": _unanswered}
    up = {"https://feed.example/a": _http_404, "https://feed.example/b": _http_404}
    for entries, etag in ((down, '"v1"'), (down, '"v2"'), (down, '"v3"'), (up, '"v4"'), (down, '"v5"')):
        st = _state(db, src)
        st.skip_until = None
        db.commit()
        ingest_source(db, src, fetcher=_Fetcher(entries, etag=etag))
    assert _state(db, src).etag == '"v4"'  # the last pass was held, as the first of a new run


def test_a_not_modified_answer_ends_the_no_answer_run(db):
    """Released after three held passes, then the feed answers 304 for a while: a 304 is a read pass with nothing unanswered, so
    the next outage starts a new run and is held."""
    src = _source(db)
    down = {"https://feed.example/a": _unanswered, "https://feed.example/b": _unanswered}
    for _ in range(4):
        st = _state(db, src)
        st.skip_until = None
        db.commit()
        ingest_source(db, src, fetcher=_Fetcher(down, etag='"v1"'))
    assert _state(db, src).etag == '"v1"'  # released on the fourth
    st = _state(db, src)
    st.skip_until = None
    db.commit()
    assert ingest_source(db, src, fetcher=_Fetcher(down, etag='"v1"'))["not_modified"] == 1
    st = _state(db, src)
    st.skip_until = None
    db.commit()
    ingest_source(db, src, fetcher=_Fetcher(down, etag='"v2"'))
    assert _state(db, src).etag == '"v1"'  # held again: a new run
