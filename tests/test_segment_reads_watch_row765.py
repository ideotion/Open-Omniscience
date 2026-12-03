"""Docket row 765: the segment reads that took no deadline or memory watch.

``segment_search.keyword_counts`` takes the watch as ``load_rows`` does (row 725): a deadline or memory stop raises the
session's own typed error, and a cancel gives no count at all, never the counts of the segments that had answered. The
two page loads in ``src/api/main.py`` (the text search's and the browse's) and the keyword-count sort pass the watch of
the session's enclosing ``statement_deadline`` when the route has one, and none when it has none."""

from __future__ import annotations

import threading
import time

import pytest

from src.database import maintenance, segment_search
from tests import test_segment_search as _s

# The search tests' fixtures and helpers, shared rather than copied.
data, shared, session, _closed_after = _s.data, _s.shared, _s.session, _s._closed_after
_open, _search, _shared_article, _two_segments = _s._open, _s._search, _s._shared_article, _s._two_segments


@pytest.fixture()
def corpus(data, session, shared):
    one, two = _two_segments(shared)
    return _open(data), one, two


def _every_step(monkeypatch) -> None:
    monkeypatch.setattr(segment_search, "PROGRESS_STEPS", 1)


def test_keyword_counts_past_the_deadline_stop_with_the_session_s_own_error(corpus, monkeypatch):
    sset, one, two = corpus
    _every_step(monkeypatch)
    ids = [one[0], two[0]]
    with pytest.raises(maintenance.StatementTimeout) as got:
        segment_search.keyword_counts(sset, 3, ids, watch=maintenance.OtherConnectionWatch(time.monotonic() - 1, None))
    assert not isinstance(got.value, maintenance.MemoryShort)
    missed: list[int] = []
    assert segment_search.keyword_counts(sset, 3, ids, missed=missed) == {one[0]: 3, two[0]: 1}
    assert missed == [], "no handler is left on a segment's connection after the stop"


def test_keyword_counts_short_of_memory_stop_with_the_memory_error(corpus, monkeypatch):
    sset, one, _two = corpus
    _every_step(monkeypatch)
    monkeypatch.setattr(maintenance, "_available_mb", lambda: 10.0)
    watch = maintenance.OtherConnectionWatch(time.monotonic() + 600, 100.0)
    with pytest.raises(maintenance.MemoryShort):
        segment_search.keyword_counts(sset, 3, [one[0]], watch=watch)


def test_keyword_counts_under_a_watch_that_does_not_stop_read_every_count(corpus, monkeypatch):
    sset, one, two = corpus
    _every_step(monkeypatch)
    watch = maintenance.OtherConnectionWatch(time.monotonic() + 600, None)
    missed: list[int] = []
    assert segment_search.keyword_counts(sset, 3, [one[0], two[0]], missed=missed, watch=watch) == {one[0]: 3, two[0]: 1}
    assert missed == [] and watch.stopped is None


def test_cancelled_keyword_counts_raise_nothing_and_give_no_partial_count(corpus, monkeypatch):
    """One segment had answered when the cancel stopped the other: its counts are not returned as the answer."""
    sset, one, two = corpus
    cancel = threading.Event()
    watch = maintenance.OtherConnectionWatch(time.monotonic() + 600, None, cancel)
    real = segment_search.fan_out

    def one_answered(seg_set, fn, segs=None, *, watch=None):
        got, _none = real(seg_set, fn, segs=segs)
        got.pop(1)
        cancel.set()
        assert watch.check() == 1  # as a statement on segment 1 would have asked
        return got, [1]

    monkeypatch.setattr(segment_search, "fan_out", one_answered)
    missed: list[int] = []
    assert segment_search.keyword_counts(sset, 3, [one[0], two[0]], missed=missed, watch=watch) == {}
    assert missed == [2, 1] and watch.stopped == "cancelled"


def _spy(monkeypatch) -> dict[str, list]:
    seen: dict[str, list] = {"load_rows": [], "keyword_counts": []}
    real_load, real_counts = segment_search.load_rows, segment_search.keyword_counts

    def load_rows(*a, **k):
        seen["load_rows"].append(k.get("watch"))
        return real_load(*a, **k)

    def keyword_counts(*a, **k):
        seen["keyword_counts"].append(k.get("watch"))
        return real_counts(*a, **k)

    monkeypatch.setattr(segment_search, "load_rows", load_rows)
    monkeypatch.setattr(segment_search, "keyword_counts", keyword_counts)
    return seen


@pytest.mark.parametrize("query", ["harbour", None], ids=["text", "browse"])
def test_the_page_load_takes_the_watch_of_the_route_s_deadline_and_none_without_one(corpus, session, monkeypatch, query):
    _sset, one, two = corpus
    seen = _spy(monkeypatch)
    rows, _total, _cov = _search(session, query)
    assert {one[0], two[0]} <= {r.id for r in rows}
    assert seen["load_rows"] == [None], "no deadline around the route: nothing is bounded, as on the session"
    seen["load_rows"].clear()
    with maintenance.statement_deadline(session, 600):
        rows, _total, _cov = _search(session, query)
    assert {one[0], two[0]} <= {r.id for r in rows}
    assert len(seen["load_rows"]) == 1 and isinstance(seen["load_rows"][0], maintenance.OtherConnectionWatch)


def test_the_keyword_count_sort_and_the_page_counts_take_the_deadline_s_watch(corpus, session, monkeypatch):
    from src.api.main import _keyword_counts

    _sset, one, two = corpus
    seen = _spy(monkeypatch)
    _search(session, "harbour", sort_by="keyword_count", keyword_id=3)
    assert _keyword_counts(session, 3, [one[0], two[0]]) == {one[0]: 3, two[0]: 1}
    assert seen["keyword_counts"] == [None, None]
    seen["keyword_counts"].clear()
    with maintenance.statement_deadline(session, 600):
        rows, _total, _cov = _search(session, "harbour", sort_by="keyword_count", keyword_id=3)
        assert rows[0].id == one[0]
        assert _keyword_counts(session, 3, [one[0], two[0]]) == {one[0]: 3, two[0]: 1}
    assert len(seen["keyword_counts"]) == 2
    assert all(isinstance(w, maintenance.OtherConnectionWatch) for w in seen["keyword_counts"])


@pytest.mark.parametrize("query", ["harbour", None], ids=["text", "browse"])
def test_a_page_load_past_the_route_s_deadline_stops_with_the_session_s_own_error(corpus, session, monkeypatch, query):
    """The page is not made from the segments that answered: the route's typed error is raised."""
    _every_step(monkeypatch)
    real = segment_search.load_rows

    def past_the_deadline(*a, **k):
        assert isinstance(k.get("watch"), maintenance.OtherConnectionWatch)
        k["watch"]._at = time.monotonic() - 1  # the deadline passes as the page rows are about to load
        return real(*a, **k)

    monkeypatch.setattr(segment_search, "load_rows", past_the_deadline)
    with maintenance.statement_deadline(session, 600), pytest.raises(maintenance.StatementTimeout):
        _search(session, query)
