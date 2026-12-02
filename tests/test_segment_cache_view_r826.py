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


def test_without_segments_the_key_part_stays_none(data, session, monkeypatch):
    import src.api.insights as ins

    monkeypatch.setattr(segment_open, "_LAST_HAD_SEGMENTS", False)  # as after a registry read that found none

    before = segment_open.view()
    segment_open.bump_view()
    assert segment_open.view() == before + 1
    assert ins._segment_key() is None, "no segment file: every cache key is the one of before"


def test_a_segment_registered_here_makes_the_next_read_fresh(data, corpus, session, monkeypatch):
    segment_open.close_all()  # the shared file alone, as before the first segment
    # ... and a registry read that found none (closed segments instead make a lower bound, never cached: row 409)
    monkeypatch.setattr(segment_open, "_LAST_HAD_SEGMENTS", False)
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


class _Watch:
    """A watch whose stop fires while a segment is being read (shared by every fan-out thread, as the real one is)."""

    stopped = None

    @staticmethod
    def check():
        return 0


def test_a_stop_the_deadline_made_is_not_a_change(corpus, session):
    import sqlite3

    sset = segment_search.active()
    w = _Watch()

    def interrupted(_seg_no, _con):
        w.stopped = "deadline"
        raise sqlite3.OperationalError("interrupted")

    before = segment_open.view()
    segment_search.fan_out(sset, interrupted, [2], watch=w)
    assert segment_open.view() == before


def test_a_real_error_while_the_watch_stopped_elsewhere_is_still_a_change(corpus, session):
    """Opus read (#2554): the watch is shared, so a stop on another segment must not hide this segment's disk error."""
    sset = segment_search.active()
    w = _Watch()

    def disk_error(_seg_no, _con):
        w.stopped = "deadline"
        raise OSError("the disk went away")

    before = segment_open.view()
    segment_search.fan_out(sset, disk_error, [2], watch=w)
    assert segment_open.view() > before


def test_a_segment_that_cannot_be_opened_makes_the_next_read_fresh(corpus, session, monkeypatch):
    assert _sentiment(session)["total_exact"] is True
    assert _sentiment(session)["cached"] is True
    sset = segment_search.active()
    seg = next(s for s in sset.segments if s.seg_no == 2)

    def unavailable(*_a, **_k):
        raise segment_open.SegmentUnavailable(2, "recovery_unavailable")

    monkeypatch.setattr(segment_open, "open_segment", unavailable)
    sset._open_one(seg, None)
    assert sset.status()["unavailable"] == [{"segment": 2, "reason": "recovery_unavailable"}]
    assert _sentiment(session)["cached"] is False


def test_an_answer_from_before_the_segments_is_not_served_while_their_files_are_held(data, corpus, session):
    """Opus read (#2554): while a restore, encrypt or rewrite holds the files no set is open, and the key must not fall
    back to the one of a corpus without segments."""
    segment_open.close_all()
    assert _total(_sentiment(session)) == 1  # stored under the key of a corpus without segments
    _f._open(data)
    assert _total(_sentiment(session)) == 4
    with segment_open.exclusive_files(reopen=False):
        held = _sentiment(session)
    assert held["cached"] is False, "the shared-file-only answer of before is not served for a corpus that has segments"


def test_an_unread_registry_is_not_a_corpus_without_segments(corpus, session, monkeypatch):
    import src.api.insights as ins

    segment_open.close_all()
    monkeypatch.setattr(segment_open, "_LAST_HAD_SEGMENTS", False)
    assert ins._segment_key() is None
    monkeypatch.setattr(segment_open, "_REGISTRY_UNREAD", True)
    key = ins._segment_key()
    assert key is not None and key[1] == "closed"


def test_a_closed_set_not_yet_opened_again_is_not_a_corpus_without_segments(data, corpus, session, monkeypatch):
    """Delta read (#2554): between a close (a lock, the files released after a restore or encrypt) and the next registry
    read, no set is open and the files are not held: the key still says "closed"."""
    import src.api.insights as ins

    seen: list = []
    real = segment_open.sweep_recovery_leftovers
    monkeypatch.setattr(segment_open, "sweep_recovery_leftovers", lambda: (seen.append(ins._segment_key()), real())[1])
    with segment_open.exclusive_files(reopen=False):
        pass
    _f._open(data)  # the reopen after the files are released (as ``exclusive_files`` does), through the same start
    assert seen and seen[0] is not None and seen[0][1] == "closed"
    assert ins._segment_key()[1] != "closed", "opened again: the files' own key"
    segment_open.close_all()
    assert ins._segment_key()[1] == "closed"


def test_a_sqlcipher_interrupt_is_a_stop_too(corpus, session):
    """Delta read (#2554): SQLCipher's OperationalError is its own class, not a subclass of the stdlib one."""

    class OperationalError(Exception):
        pass

    sset = segment_search.active()
    w = _Watch()

    def interrupted(_seg_no, _con):
        w.stopped = "memory"
        raise OperationalError("interrupted")

    before = segment_open.view()
    segment_search.fan_out(sset, interrupted, [2], watch=w)
    assert segment_open.view() == before
