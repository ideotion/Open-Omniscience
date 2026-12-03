"""Row 409 (R826 condition (1) follow-up): an answer computed while the segment set is closed says it is a lower bound.

While segment files may exist but no set is open here (the files held by a restore or encrypt, the window before they are
opened again, a registry that could not be read: ``segment_open.segments_closed``), an analysis corpus is read from the
shared file alone. The segments' articles are in no figure, so the payload says the figures are a lower bound
(``segments_not_read``, ``total_exact: false``), on every route that reads all files. With the set open, or without any
segment, nothing changes."""

from __future__ import annotations

import pytest

from src.database import segment_open
from tests import test_segment_insights_4f as _f

data, shared, session, _closed_after, corpus = _f.data, _f.shared, _f.session, _f._closed_after, _f.corpus
_route = _f._route


@pytest.fixture(autouse=True)
def _fresh_caches(monkeypatch):
    import src.api.insights as ins

    monkeypatch.setattr(ins, "_CACHE_TTL_S", 120)
    # what the last registry read found is process state that ``close_all`` keeps; each test starts from "none"
    monkeypatch.setattr(segment_open, "_LAST_HAD_SEGMENTS", False)
    monkeypatch.setattr(segment_open, "_REGISTRY_UNREAD", False)
    monkeypatch.setattr(segment_open, "_REGISTRY_EVER_READ", False)
    ins._read_cache.clear()
    ins._ids_memo_clear()
    yield
    ins._read_cache.clear()
    ins._ids_memo_clear()


def _routes():
    import src.api.insights as ins
    from src.api.link_analysis import corpus_links
    from src.api.medical import medical_corpus_papers

    return {
        "keywords": ins.insights_corpus_keywords,
        "www": ins.insights_corpus_www,
        "sentiment": ins.insights_corpus_sentiment,
        "sources": ins.insights_corpus_sources,
        "source_language_facets": ins.insights_corpus_source_language_facets,
        "coordination": ins.insights_corpus_coordination,
        "facet_articles": ins.insights_corpus_facet_articles,
        "links": corpus_links,
        "medical": medical_corpus_papers,
    }


_NAMES = ["keywords", "www", "sentiment", "sources", "source_language_facets", "coordination", "facet_articles", "links",
          "medical"]


def _call(name: str, session, **kw):
    if name == "facet_articles":
        kw = {**kw, "facet": "source", "value": "7"}
    return _route(_routes()[name], session, **kw)


def _says_lower_bound(d: dict) -> None:
    assert d["total_exact"] is False, "read from the shared file alone while segment files exist: a lower bound"
    assert d["segments_not_read"] >= 1


def _says_exact(d: dict) -> None:
    assert d["total_exact"] is True
    assert "segments_not_read" not in d and "segments_not_covered" not in d


@pytest.mark.parametrize("name", _NAMES)
def test_while_the_files_are_held_every_route_says_lower_bound(corpus, session, name):
    with segment_open.exclusive_files(reopen=False):
        assert segment_open.segments_closed()
        _says_lower_bound(_call(name, session, query="harbour"))


@pytest.mark.parametrize("name", _NAMES)
def test_in_the_reopen_window_every_route_says_lower_bound(corpus, session, name):
    """Closed (a lock, the files released after a restore or encrypt) and not yet opened again: no set, files not held."""
    segment_open.close_all()
    assert segment_open.segments_closed()
    _says_lower_bound(_call(name, session, query="harbour"))


@pytest.mark.parametrize("name", _NAMES)
def test_with_the_registry_unread_every_route_says_lower_bound(corpus, session, monkeypatch, name):
    segment_open.close_all()
    monkeypatch.setattr(segment_open, "_LAST_HAD_SEGMENTS", False)
    monkeypatch.setattr(segment_open, "_REGISTRY_UNREAD", True)
    assert segment_open.segments_closed()
    _says_lower_bound(_call(name, session, query="harbour"))


@pytest.mark.parametrize("name", _NAMES)
def test_an_explicit_set_read_while_closed_says_lower_bound(corpus, session, name):
    main_id, one, two = corpus
    segment_open.close_all()
    _says_lower_bound(_call(name, session, article_ids=",".join(map(str, [main_id, *one, *two]))))


@pytest.mark.parametrize("name", _NAMES)
def test_with_the_set_open_the_payload_is_unchanged(corpus, session, name):
    assert not segment_open.segments_closed()
    _says_exact(_call(name, session, query="harbour"))


def test_the_mind_map_says_lower_bound_while_closed(corpus, session):
    import src.api.insights as ins

    segment_open.close_all()
    g = _route(ins.insights_graph, session, query="harbour")
    assert g.get("segments_not_read", 0) >= 1


def test_a_lower_bound_from_a_closed_set_is_not_served_once_it_opens(corpus, session, data):
    import src.api.insights as ins

    segment_open.close_all()
    closed = _route(ins.insights_corpus_sentiment, session, query="harbour")
    assert closed["total_exact"] is False and closed["cached"] is False
    _f._open(data)
    opened = _route(ins.insights_corpus_sentiment, session, query="harbour")
    assert opened["total_exact"] is True and opened["total_matched"] == 4 and opened["cached"] is False


def test_without_segments_nothing_is_flagged(session, shared):
    import src.api.insights as ins

    _f._shared_article(session, 7, "Harbour report", "harbour figures")
    assert not segment_open.segments_closed()
    d = _route(ins.insights_corpus_sentiment, session, query="harbour")
    assert d["total_matched"] == 1
    _says_exact(d)


# --- the flag is narrowed to stores that have segment files (review of the first commit) -------------------------------


def _sentiment(session):
    import src.api.insights as ins

    return _route(ins.insights_corpus_sentiment, session, query="harbour")


def test_an_unread_registry_without_any_segment_file_stays_exact_and_cached(session, shared, monkeypatch):
    _f._shared_article(session, 7, "Harbour report", "harbour figures")
    segment_open.close_all()
    monkeypatch.setattr(segment_open, "_REGISTRY_UNREAD", True)
    assert segment_open.segments_closed() and not any(segment_open.corpus_folder().glob("seg-*.db"))
    first = _sentiment(session)
    _says_exact(first)
    assert first["cached"] is False
    assert _sentiment(session)["cached"] is True, "a store with no segment is cached as before"


def test_an_unread_registry_with_a_segment_file_present_is_a_lower_bound(corpus, session, monkeypatch):
    segment_open.close_all()
    monkeypatch.setattr(segment_open, "_LAST_HAD_SEGMENTS", False)
    monkeypatch.setattr(segment_open, "_REGISTRY_UNREAD", True)
    assert any(segment_open.corpus_folder().glob("seg-*.db"))
    _says_lower_bound(_sentiment(session))


def test_files_held_on_a_store_without_segments_stay_exact_and_cached(session, shared):
    _f._shared_article(session, 7, "Harbour report", "harbour figures")
    with segment_open.exclusive_files(reopen=False):
        assert segment_open.segments_closed()
        first = _sentiment(session)
        _says_exact(first)
        assert _sentiment(session)["cached"] is True


def test_an_explicit_set_whose_segment_set_opens_during_the_read_is_a_lower_bound(corpus, session, monkeypatch):
    """The lookup finds no set, and one is open when the flag is decided: the read used the shared file alone."""
    from src.database import segment_search

    main_id, one, two = corpus
    real = segment_search.active
    calls = {"n": 0}

    def opening_late():
        calls["n"] += 1
        return None if calls["n"] <= 2 else real()  # the snapshot and the lookup see none; the set is open after

    monkeypatch.setattr(segment_search, "active", opening_late)
    capped: dict = {}
    _ids, _total, files = _f._resolve(session, ids=[main_id, *one, *two], capped=capped)
    assert files is None, "the read used no segment set"
    assert capped.get("segments_not_read", 0) >= 1


# --- row 721: before this process has read the segment registry once ---------------------------------------------------


@pytest.fixture()
def unopened(session, shared):
    """A store with one shared article and two segment files, in a process that has not read the registry yet: the files
    are written and nothing here opens them (no ``start_background_open``)."""
    from tests import test_segment_search as _s

    _f._shared_article(session, 7, "Harbour report", "harbour figures")
    _s._two_segments(shared)
    assert any(segment_open.corpus_folder().glob("seg-*.db"))
    assert not segment_open._REGISTRY_EVER_READ and segment_open.current_set() is None


@pytest.mark.parametrize("name", _NAMES)
def test_before_the_first_registry_read_every_route_says_lower_bound(unopened, session, name):
    _says_lower_bound(_call(name, session, query="harbour"))


def test_before_the_first_registry_read_a_store_without_segment_files_stays_exact_and_cached(session, shared):
    _f._shared_article(session, 7, "Harbour report", "harbour figures")
    assert not segment_open._REGISTRY_EVER_READ and not any(segment_open.corpus_folder().glob("seg-*.db"))
    first = _sentiment(session)
    _says_exact(first)
    assert first["cached"] is False
    assert _sentiment(session)["cached"] is True, "a store with no segment is cached as before"


def test_after_a_registry_read_that_found_none_the_folder_is_not_listed(session, shared, data, monkeypatch):
    import sqlite3

    _f._shared_article(session, 7, "Harbour report", "harbour figures")
    path = data / "open_omniscience.db"
    assert segment_open.start_background_open(lambda: sqlite3.connect(path, check_same_thread=False)) is None
    assert segment_open._REGISTRY_EVER_READ and not segment_open.segments_closed()

    def listed() -> bool:
        raise AssertionError("the registry was read and found none: the folder is not looked at")

    monkeypatch.setattr(segment_open, "segment_files_present", listed)
    _says_exact(_sentiment(session))


def test_a_lower_bound_from_before_the_first_read_is_not_served_once_the_set_opens(unopened, session, data):
    before = _sentiment(session)
    assert before["total_exact"] is False and before["total_matched"] == 1
    _f._open(data)
    assert segment_open._REGISTRY_EVER_READ
    opened = _sentiment(session)
    assert opened["total_exact"] is True and opened["total_matched"] == 4 and opened["cached"] is False


def test_a_lock_after_a_failed_first_read_still_says_lower_bound(unopened, session):
    """The first registry read failed, then the set was closed (a lock): ``close_all`` forgets the failed read, and no read
    here has yet said whether segments are registered, so the files in the folder still decide."""

    def broken():
        raise OSError("no registry")

    assert segment_open.start_background_open(broken) is None
    assert segment_open._REGISTRY_UNREAD and not segment_open._REGISTRY_EVER_READ
    segment_open.close_all()
    assert not segment_open._REGISTRY_UNREAD
    _says_lower_bound(_sentiment(session))
