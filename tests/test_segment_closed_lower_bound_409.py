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
