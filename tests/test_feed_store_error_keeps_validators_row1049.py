"""Row 1049 (audit D3-6): an entry the feed gave us that OUR store then failed to write (the batch's redo counts it under
``errors`` and logs "re-fetched next pass") no longer lets the pass store the feed's new ETag / Last-Modified. Before, the
validator was stored, the next pass got a 304 and the entry waited for the feed's next change, against the log's words."""

from __future__ import annotations

import pytest

import src.ingest.pipeline as pipeline
from src.database.session import SessionLocal, init_db
from src.ingest.batch import ArticleBatch
from src.ingest.pipeline import IngestOutcome, IngestResult, ingest_source
from tests.test_feed_entries_held_row526 import _Fetcher, _source, _state


@pytest.fixture()
def db():
    init_db()
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _staged(monkeypatch, *, failed: int):
    """Every entry is read and staged in the batch; the batch's flush then stores all but ``failed`` of them, and counts
    those under ``errors``, as its redo does when our store refuses a row."""
    monkeypatch.setattr(pipeline, "ingest_url",
                        lambda session, source, link, **kw: IngestOutcome(link, IngestResult.STAGED))

    def flush(self):
        self.tally["errors"] += failed
        self.tally["stored"] += 2 - failed

    monkeypatch.setattr(ArticleBatch, "flush", flush)


def test_a_store_error_keeps_the_old_validators(db, monkeypatch):
    _staged(monkeypatch, failed=1)
    src = _source(db)
    tally = ingest_source(db, src, fetcher=_Fetcher({}, etag='"new"'))
    assert tally["errors"] == 1 and tally["stored"] == 1
    st = _state(db, src)
    assert st.etag == '"old"'  # the next pass reads the feed in full and gets the entry again
    assert st.last_status == 200  # the read itself is still recorded


def test_every_entry_stored_stores_the_validator_as_before(db, monkeypatch):
    _staged(monkeypatch, failed=0)
    src = _source(db)
    ingest_source(db, src, fetcher=_Fetcher({}, etag='"new"'))
    assert _state(db, src).etag == '"new"'


def test_the_next_pass_asks_for_the_feed_in_full_again(db, monkeypatch):
    _staged(monkeypatch, failed=2)
    src = _source(db, etag=None)
    ingest_source(db, src, fetcher=_Fetcher({}, etag='"v1"'))
    assert _state(db, src).etag is None
    second = _Fetcher({}, etag='"v1"')
    tally = ingest_source(db, src, fetcher=second)
    assert tally.get("not_modified", 0) == 0  # a 200, not a 304: the entries are walked again


def test_an_entry_that_never_stores_holds_the_validators_three_passes_at_most(db, monkeypatch):
    """The same cap as a no-answer entry (row 526): a store failure that repeats every pass must not freeze the feed's validators."""
    _staged(monkeypatch, failed=1)
    src = _source(db)
    for _ in range(pipeline.HELD_NO_ANSWER_PASSES):
        ingest_source(db, src, fetcher=_Fetcher({}, etag='"new"'))
        assert _state(db, src).etag == '"old"'
    ingest_source(db, src, fetcher=_Fetcher({}, etag='"new"'))
    assert _state(db, src).etag == '"new"'
