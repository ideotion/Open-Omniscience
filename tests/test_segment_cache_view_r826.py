"""R826 condition (1) (docket row 409, Plan's condition from #2514's Opus read): a payload cached over every corpus file is
never served once the files it read have changed here.

Creating a segment file (registered and opened in this process) or one becoming unreadable makes the next read fresh: the
segment view (``segment_open.view``) is in every such key, and it moves when a set is installed, replaced or closed, when a
segment cannot be opened, when one is taken out of the set and when a read in one fails. Without segments nothing changes:
the key part stays None and every cache key is the one of before."""

from __future__ import annotations

import pytest

from src.database import segment_open, segment_search
from tests import test_segment_insights_4f as _f

data, shared, session, _closed_after, corpus = _f.data, _f.shared, _f.session, _f._closed_after, _f.corpus
_route = _f._route


@pytest.fixture(autouse=True)
def _cache_on(monkeypatch):
    import src.api.insights as ins

    monkeypatch.setattr(ins, "_CACHE_TTL_S", 120)
    ins._read_cache.clear()
    ins._ids_memo_clear()
    yield
    ins._read_cache.clear()
    ins._ids_memo_clear()


def _sentiment(session):
    import src.api.insights as ins

    return _route(ins.insights_corpus_sentiment, session, query="harbour")


def _total(d) -> int:
    return d.get("total_matched", d.get("corpus_total"))


def test_without_segments_the_key_part_stays_none(data, session):
    import src.api.insights as ins

    before = segment_open.view()
    segment_open.bump_view()
    assert segment_open.view() == before + 1
    assert ins._segment_key() is None, "no segment file: every cache key is the one of before"


def test_a_segment_registered_here_makes_the_next_read_fresh(data, corpus, session):
    segment_open.close_all()  # the shared file alone, as before the first segment
    first = _sentiment(session)
    assert _total(first) == 1 and first["cached"] is False
    assert _sentiment(session)["cached"] is True, "the payload is cached"
    _f._open(data)
    fresh = _sentiment(session)
    assert fresh["cached"] is False and _total(fresh) == 4 and fresh["total_exact"] is True


def test_a_segment_taken_out_of_the_set_makes_the_next_read_fresh(corpus, session):
    exact = _sentiment(session)
    assert _total(exact) == 4 and exact["total_exact"] is True
    assert _sentiment(session)["cached"] is True
    segment_search.active().evict(2)
    after = _sentiment(session)
    assert after["cached"] is False, "the exact answer that read segment 2 is not served once it cannot be read"
    assert after.get("segments_not_read") and after["total_exact"] is False


def test_a_read_that_fails_in_a_segment_makes_the_next_read_fresh(corpus, session):
    assert _sentiment(session)["total_exact"] is True
    assert _sentiment(session)["cached"] is True
    sset = segment_search.active()

    def broken(_seg_no, _con):
        raise OSError("the disk went away")

    got, missed = segment_search.fan_out(sset, broken, [2])
    assert not got and missed == [2]
    assert _sentiment(session)["cached"] is False


def test_a_stop_the_deadline_made_is_not_a_change(corpus, session):
    sset = segment_search.active()

    class _Stopped:
        stopped = "deadline"

        @staticmethod
        def check():
            return 0

    before = segment_open.view()
    segment_search.fan_out(sset, lambda _s, _c: 1, watch=_Stopped())
    assert segment_open.view() == before


def test_a_segment_that_cannot_be_opened_moves_the_view(corpus, session, monkeypatch):
    sset = segment_search.active()
    seg = next(s for s in sset.segments if s.seg_no == 2)

    def unavailable(*_a, **_k):
        raise segment_open.SegmentUnavailable(2, "recovery_unavailable")

    monkeypatch.setattr(segment_open, "open_segment", unavailable)
    other = segment_open.SegmentSet(segments=[seg])
    before = segment_open.view()
    other._open_one(seg, None)
    assert segment_open.view() > before
    assert other.status()["unavailable"] == [{"segment": 2, "reason": "recovery_unavailable"}]


def test_closing_and_reopening_the_set_is_another_key(data, corpus, session):
    import src.api.insights as ins

    first = ins._segment_key()
    segment_open.close_all()
    _f._open(data)
    again = ins._segment_key()
    assert again is not None and again[1] == first[1], "the same files"
    assert again != first, "a set opened again is another key: one of its files may not have opened this time"

