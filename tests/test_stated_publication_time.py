"""The publication time a page states wins over a date in its web address (audit A13a-15).

The table below is the before/after measurement: ``was`` is what htmldate alone gives (still the case where a page states
nothing), ``now`` is what is stored. Every page is a whole extraction, not a call to the reader alone.
"""

from __future__ import annotations

import json
import time
from datetime import datetime

import pytest

from src.ingest import extract as extract_mod
from src.ingest.extract import extract_article
from src.ingest.stated_time import stated_publication

DATED = "https://news.example/2026/12/20/a-story"
SLUG = "https://news.example/budget-2024-03-15-figures"
PLAIN = "https://news.example/a-story"
UTC_TIME = "2026-12-21 04:30"  # 23:30 on the 20th at -05:00
STATED = "2026-12-20T23:30:00-05:00"


def _ld(node) -> str:
    return f'<script type="application/ld+json">{json.dumps(node)}</script>'


def _page(head: str = "", body: str = "") -> str:
    text = "The council voted on the budget after a long debate in the chamber. " * 12
    return f"<html><head><title>A story</title>{head}</head><body><article><h1>A story</h1>{body}<p>{text}</p></article></body></html>"


META = _page(f'<meta property="article:published_time" content="{STATED}">')
LD = _page(_ld({"@type": "NewsArticle", "datePublished": STATED}))
TIME = _page(body=f'<time datetime="{STATED}">20 December</time>')
MARKED = _page(body=f'<time itemprop="datePublished" datetime="{STATED}">20 December</time>')
TIMES = _page(body=f'<time datetime="{STATED}">20 December</time>') + '<aside><time datetime="2024-02-01T09:00:00Z">1 February</time></aside>'
DAY = _page('<meta property="article:published_time" content="2026-12-20">')
MODIFIED = _page('<meta property="article:modified_time" content="2026-12-23T09:00:00+00:00">')
NOTHING = _page()

#: (name, page, address, before, now)
TABLE = [
    ("meta time, dated address", META, DATED, "2026-12-20 00:00", UTC_TIME),
    ("meta time, a date in the slug", META, SLUG, "2024-03-15 00:00", UTC_TIME),
    ("meta time, plain address", META, PLAIN, UTC_TIME, UTC_TIME),
    ("JSON-LD time, dated address", LD, DATED, "2026-12-20 00:00", UTC_TIME),
    ("JSON-LD time, a date in the slug", LD, SLUG, "2024-03-15 00:00", UTC_TIME),
    ("JSON-LD time, plain address", LD, PLAIN, "2026-12-20 00:00", UTC_TIME),
    ("plain <time>, dated address", TIME, DATED, "2026-12-20 00:00", "2026-12-20 00:00"),
    ("plain <time>, plain address", TIME, PLAIN, "2026-12-20 00:00", "2026-12-20 00:00"),
    ("plain <time>, then an older related one", TIMES, PLAIN, "2026-12-20 00:00", "2026-12-20 00:00"),
    ("<time datePublished>, dated address", MARKED, DATED, "2026-12-20 00:00", "2026-12-20 00:00"),
    ("<time datePublished>, a date in the slug", MARKED, SLUG, "2024-03-15 00:00", "2024-03-15 00:00"),
    ("only a day stated, dated address", DAY, DATED, "2026-12-20 00:00", "2026-12-20 00:00"),
    ("only a day stated, a date in the slug", DAY, SLUG, "2024-03-15 00:00", "2026-12-20 00:00"),
    ("only a modified time, dated address", MODIFIED, DATED, "2026-12-20 00:00", "2026-12-20 00:00"),
    ("nothing stated, dated address", NOTHING, DATED, "2026-12-20 00:00", "2026-12-20 00:00"),
]


def _stored(page: str, url: str) -> str:
    doc = extract_article(page, url=url)
    assert doc is not None and doc.published_at is not None
    return doc.published_at.strftime("%Y-%m-%d %H:%M")


@pytest.mark.parametrize("name,page,url,was,now", TABLE, ids=[r[0] for r in TABLE])
def test_before_and_after(monkeypatch, name, page, url, was, now):
    assert _stored(page, url) == now
    monkeypatch.setattr(extract_mod, "_with_stated_time", lambda doc, *_a: doc)
    assert _stored(page, url) == was


def test_a_fault_in_the_reader_keeps_the_article_and_its_date(monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("no")

    monkeypatch.setattr(extract_mod, "stated_publication", _boom)
    assert _stored(META, DATED) == "2026-12-20 00:00"


def _moment(page, **kw):
    found = stated_publication(page, **kw)
    return None if found is None else found.moment


@pytest.mark.parametrize("value,expected", [
    ("2026-12-20T10:00:00Z", datetime(2026, 12, 20, 10)),
    ("2026-12-20 10:00", datetime(2026, 12, 20, 10)),
    ("2026-12-20T10:00:00.123+0530", datetime(2026, 12, 20, 4, 30)),
    ("Sun, 20 Dec 2026 10:00:00 GMT", datetime(2026, 12, 20, 10)),
    ("03/04/2026", None), ("20 December 2026", None), ("", None), ("1970-01-01T00:00:00Z", None),
    ("2999-01-01T10:00:00Z", None), ("2026-13-45", None), ("2026-12-20T99:00:00Z", None),
])
def test_only_an_unambiguous_plausible_value_is_read(value, expected):
    assert _moment(f'<meta name="pubdate" content="{value}">') == expected


@pytest.mark.parametrize("zone", ["", "Z", "+01:00", "-05:00"])
def test_midnight_as_written_is_a_day_not_a_time(zone):
    midnight = f'<meta name="pubdate" content="2026-12-20T00:00:00{zone}">'
    found = stated_publication(midnight)
    assert found.moment == datetime(2026, 12, 20) and not found.has_time
    # The statement that has a time completes the one that has none.
    assert _moment(midnight + _ld({"@type": "Article", "datePublished": "2026-12-20T08:15:00"})) == datetime(2026, 12, 20, 8, 15)


def test_a_time_with_its_offset_wins_over_the_same_time_without():
    page = '<meta name="pubdate" content="2026-12-20T10:00:00">' + _ld({"@type": "Article", "datePublished": "2026-12-20T10:00:00+05:30"})
    assert _moment(page) == datetime(2026, 12, 20, 4, 30)


def test_a_stated_day_never_replaces_a_time_already_read_for_it():
    page = _page('<meta name="sailthru.date" content="2026-12-20T09:15:00Z">' + _ld({"@type": "Article", "datePublished": "2026-12-20"}))
    assert _stored(page, PLAIN) == "2026-12-20 09:15"


_LATER, _OTHER = "2026-12-23T18:00:00Z", "2026-11-02T08:00:00Z"


@pytest.mark.parametrize("body", [
    f'<div itemscope itemtype="https://schema.org/Comment"><time itemprop="datePublished" datetime="{_LATER}">x</time></div>',
    '<div itemscope itemtype="https://schema.org/Comment"><time itemprop="datePublished" datetime="2026-12-20T18:00:00Z">x</time></div>',
    f'<aside itemscope itemtype="https://schema.org/NewsArticle"><meta itemprop="datePublished" content="{_OTHER}"></aside>',
    f'<time itemprop="datePublished" datetime="{_OTHER}">x</time><time itemprop="datePublished" datetime="2026-12-20T09:00:00Z">y</time>',
    '<time itemprop="dateModified" datetime="2026-12-20T18:00:00Z">updated</time>',
    '<time class="updated" datetime="2026-12-20T18:00:00Z">updated</time>',
    _ld({"@type": "NewsArticle", "url": "https://news.example/other", "datePublished": _OTHER}),
    _ld([{"@type": "NewsArticle", "url": DATED, "datePublished": "December 20, 2026"},
         {"@type": "NewsArticle", "url": "https://news.example/other", "datePublished": "2026-12-20T08:00:00Z"}]),
    _ld([{"@type": "NewsArticle", "url": DATED}, {"@type": "NewsArticle", "datePublished": _OTHER}]),
], ids=["a comment's day", "a comment's time", "a related card", "two marked times", "modified", "updated", "another page",
        "own date unreadable", "own date missing"])
def test_a_date_that_may_be_about_something_else_changes_nothing(body):
    assert _stored(_page(body=body), DATED) == "2026-12-20 00:00"


@pytest.mark.parametrize("own", ['<meta name="pubdate" content="2026-12-20T10:00:00">', '<meta name="sailthru.date" content="2026-12-20T10:00:00">'])
@pytest.mark.parametrize("near", [
    _ld({"@type": "NewsArticle", "url": "https://news.example/other", "datePublished": "2026-12-21T08:00:00Z"}),
    '<aside itemscope itemtype="https://schema.org/NewsArticle"><meta itemprop="datePublished" content="2026-12-19T08:00:00Z"></aside>',
    '<li itemprop="comment"><time itemprop="datePublished" datetime="2026-12-20T18:00:00Z">x</time></li>',
])
def test_a_nearby_storys_time_never_replaces_the_pages_own(own, near):
    assert _stored(_page(own + near), PLAIN) == "2026-12-20 10:00"


def test_two_own_times_that_differ_keep_the_first():
    page = '<meta name="pubdate" content="2026-12-20T10:00:00">' + _ld({"@type": "NewsArticle", "datePublished": "2026-12-21T09:00:00Z"})
    assert _moment(page) == datetime(2026, 12, 20, 10)


def test_the_same_article_written_twice_is_one_time():
    def two(a, b):
        return _moment(_ld([{"@type": "NewsArticle", "datePublished": a}, {"@type": "NewsArticle", "datePublished": b}]))

    assert two("2026-12-20T10:00:00", "2026-12-20T10:00:00+01:00") == datetime(2026, 12, 20, 9)
    assert two("2026-12-20T23:30:00-05:00", "2026-12-21T04:30:00Z") == datetime(2026, 12, 21, 4, 30)
    assert two("2026-12-20", "2026-12-20T10:00:00Z") == datetime(2026, 12, 20, 10)
    assert two("2026-12-20T10:00:00Z", "2026-12-20T10:00:00+01:00") is None


def test_the_web_pages_day_is_completed_by_the_article_and_not_overruled():
    def graph(day):
        return _ld([{"@type": "WebPage", "url": DATED, "datePublished": "2026-12-20"}, {"@type": "NewsArticle", "datePublished": day}])

    assert _moment(graph("2026-12-20T09:00:00Z"), url=DATED) == datetime(2026, 12, 20, 9)
    assert _moment(graph("2026-11-02T09:00:00Z"), url=DATED) is None  # they contradict each other
    timed_page = [{"@type": "WebPage", "url": DATED, "datePublished": "2026-12-20T09:00:00Z"}, {"@type": "NewsArticle", "datePublished": "2026-12-20"}]
    assert _moment(_ld(timed_page), url=DATED) == datetime(2026, 12, 20, 9)


def test_an_address_is_the_same_page_however_it_is_escaped():
    ld = _ld({"@type": "NewsArticle", "url": "https://news.example/\u0438\u0442\u043e\u0433", "datePublished": "2026-12-20T09:00:00Z"})
    assert _moment(ld, url="https://news.example/%d0%b8%D1%82%D0%BE%D0%B3") == datetime(2026, 12, 20, 9)


@pytest.mark.parametrize("here,there,same", [
    ("https://n.example/s.php?id=5", "https://n.example/s.php?id=6", False), ("https://n.example/s.php?id=5&utm_source=x", "https://n.example/s.php?id=5", True),
    ("https://n.example/%F1%F2", "https://n.example/%E0%E1", False), ("https://n.example/%F1%F2", "https://n.example/%f1%f2", True),
])
def test_which_addresses_are_the_same_page(here, there, same):
    ld = _ld({"@type": "NewsArticle", "url": there, "datePublished": "2026-12-20T09:00:00Z"})
    assert (_moment(ld, url=here) is not None) is same


def test_a_stated_day_keeps_a_time_that_falls_on_the_next_utc_day():
    page = _page('<meta name="sailthru.date" content="2026-12-20T03:00:00+05:30">' + _ld({"@type": "Article", "datePublished": "2026-12-20"}))
    assert _stored(page, PLAIN) == "2026-12-19 21:30"


def test_the_canonical_page_and_a_web_page_node_without_a_date():
    ld = _ld({"@type": "NewsArticle", "url": "https://news.example/other", "datePublished": _OTHER})
    assert _moment('<link rel="canonical" href="https://www.news.example/other/">' + ld, url=DATED) == datetime(2026, 11, 2, 8)
    graph = {"@graph": [{"@type": "WebPage", "url": DATED}, {"@type": "NewsArticle", "datePublished": STATED}]}
    assert _moment(_ld(graph), url=DATED) == datetime(2026, 12, 21, 4, 30)


_FAKE = "<meta property='article:published_time' content='2019-01-02T03:04:05Z'>"


@pytest.mark.parametrize("carrier", [
    f"<script>var state = {json.dumps({'comment': _FAKE})};</script>", f'<img alt="{_FAKE}">', f"<textarea>{_FAKE}</textarea>",
    f"<template>{_FAKE}</template>", f"<noscript>{_FAKE}</noscript>", f"<!-- {_FAKE} -->", f"<title>{_FAKE}</title>",
    _ld({"@type": "NewsArticle", "articleBody": _FAKE, "datePublished": "2026-12-20T10:00:00Z"}),
    f"<script>var s = '</\u017fcript>{_FAKE}</scr\u0131pt></script\u00a0>{_FAKE.replace(chr(39), chr(34))}';</script>",
    f'<!x "{_FAKE[1:-1]}">', f"</3 {_FAKE}", f"<style href=/a/>{_FAKE}</style>", f'</p title="{_FAKE}">', f"<svg><![CDATA[{_FAKE}]]></svg>",
    "<textarea>" + _ld({"@type": "NewsArticle", "datePublished": "2019-01-02T03:04:05Z"}) + "</textarea>",
])
def test_text_that_only_looks_like_a_tag_states_nothing(carrier):
    real = _ld({"@type": "NewsArticle", "datePublished": "2026-12-20T10:00:00Z"})
    assert _moment(carrier + real) == datetime(2026, 12, 20, 10)
    assert _moment(real + carrier) == datetime(2026, 12, 20, 10)


def test_another_articles_date_is_never_taken():
    two = [{"@type": "NewsArticle", "url": "https://news.example/other", "datePublished": "2026-12-01T08:00:00Z"},
           {"@type": "NewsArticle", "url": PLAIN, "datePublished": "2026-12-20T09:00:00Z"}]
    assert _moment(_ld(two), url=PLAIN) == datetime(2026, 12, 20, 9)
    assert _moment(_ld(two), url="https://news.example/third") is None  # neither names this page
    listed = {"@type": "ItemList", "itemListElement": [{"@type": "NewsArticle", "datePublished": "2026-12-01T08:00:00Z"}]}
    assert _moment(_ld(listed)) is None
    assert _moment(_ld({"@type": "VideoObject", "datePublished": "2026-12-01T08:00:00Z"})) is None
    assert _moment(_ld({"@type": "NewsArticle", "comment": {"@type": "Comment", "datePublished": "2026-12-01T08:00:00Z"}})) is None


def test_a_title_inside_a_drawing_does_not_swallow_the_page():
    assert _moment("<svg><title/></svg>" + _ld({"@type": "Article", "datePublished": "2026-12-20T10:00:00Z"})) == datetime(2026, 12, 20, 10)


def test_one_bad_value_costs_only_itself():
    page = '<meta name="pubdate" content="&#%s">' % ("9" * 5000) + '<meta name="pubdate" content="2026-12-20T10:00:00Z">'
    assert _moment(page) == datetime(2026, 12, 20, 10)


@pytest.mark.parametrize("page", [
    "<meta " * 200_000, "<!--" * 200_000, "<time datetime=" * 100_000, '<meta a="' * 100_000,
    '<script type="application/ld+json">' * 20_000 + "datePublished",
    '<script type="application/ld+json">' + "[" * 200_000 + '"datePublished"</script>', "\u0130<meta>" * 100_000,
    "<meta <script <time a a a a a a a a>" * 50_000, "<meta " + "a " * 2_000_000 + ">", "<a =\"" * 500_000, "<a='" * 500_000 + "\"",
    "<!-- -->" * 500_000, "</script <script>" * 200_000, "<a>" * 1_000_000,
])
def test_a_hostile_page_costs_little_and_raises_nothing(page):
    started = time.perf_counter()
    assert stated_publication(page, url=PLAIN) is None
    assert time.perf_counter() - started < 5
