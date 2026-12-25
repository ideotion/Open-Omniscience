"""Row 1339: one entry point gives the feed parser a plain, bounded input; ordinary feeds keep their links and dates.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import ast
import io
import uuid
from datetime import UTC, datetime
from pathlib import Path

import feedparser
import pytest
from feedparser.mixin import _FeedParserMixin

from src.database.models import Article, Source
from src.database.session import SessionLocal, init_db
from src.ingest import FetchResult, feed_text
from src.ingest.charset import choose_encoding
from src.ingest.feed_entry_date import entry_date
from src.ingest.feed_text import feed_bytes, parse_feed_text

_ROOT = Path(__file__).resolve().parents[1]


def _rss(title: str, extra: str = "") -> str:
    return (
        f'<rss version="2.0"><channel><title>{title}</title><item><title>{title}</title>'
        f"<link>https://example.org/a?x=1&amp;y=2</link><pubDate>Mon, 01 Jun 2026 10:00:00 GMT</pubDate>{extra}"
        "</item></channel></rss>"
    )


def _atom(title: str, extra: str = "") -> str:
    return (
        f'<feed xmlns="http://www.w3.org/2005/Atom"><title>{title}</title><entry><title>{title}</title>'
        f'<link href="https://example.org/a?x=1&amp;y=2"/><updated>2026-06-01T10:00:00Z</updated>{extra}</entry></feed>'
    )


def _read(parsed) -> list[tuple]:
    """What the collector takes from a feed: each entry's link and date."""
    return [(e.get("link"), entry_date(e)) for e in parsed.entries]


_WANT = [("https://example.org/a?x=1&y=2", datetime(2026, 6, 1, 10, 0))]


@pytest.mark.parametrize("shape", [_rss, _atom])
@pytest.mark.parametrize(
    ("title", "encoding"),
    [
        ("Zürich été", "utf-8"),
        ("Zürich été", "iso-8859-1"),
        ("Zürich été €", "windows-1252"),
        ("Żółć gęś", "iso-8859-2"),
        ("Новости дня", "windows-1251"),
        ("Новости дня", "koi8-r"),
        ("Νέα της ημέρας", "iso-8859-7"),
        ("أخبار اليوم", "windows-1256"),
        ("חדשות היום", "windows-1255"),
        ("新闻", "gb2312"),
        ("新闻", "gb18030"),
        ("新聞", "big5"),
        ("ニュース東京", "shift_jis"),
        ("ニュース東京", "euc-jp"),
        ("뉴스", "euc-kr"),
        ("ニュース東京", "utf-16"),
        ("Новости дня", "utf-16"),
    ],
)
def test_a_feed_reads_right_in_the_encoding_it_declares(shape, title, encoding):
    raw = (f'<?xml version="1.0" encoding="{encoding}"?>\n' + shape(title)).encode(encoding)
    text = raw.decode(choose_encoding(raw, encoding), errors="replace")  # what the fetcher does
    parsed = parse_feed_text(text)
    assert _read(parsed) == _WANT
    assert [e.title for e in parsed.entries] == [title]


@pytest.mark.parametrize(
    "before",
    [
        "",
        "\n\n  ",
        "<?xml version='1.0'?>",
        '\ufeff<?xml version="1.0"?>\n',
        '<?xml version="1.0"?>\n<?xml-stylesheet type="text/xsl" href="/feed.xsl"?>\n',
        '<?xml version="1.0"?><!-- made by <a tool> -->\n',
        '<!DOCTYPE rss PUBLIC "-//Netscape Communications//DTD RSS 0.91//EN" "https://example.org/rss.dtd">\n',
        "<!-- never closed <? nor this ",
        '<?php echo "hi" >\n',
        "<?xml version='1.0'>\n",
    ],
)
def test_what_comes_before_the_first_element_does_not_matter(before):
    assert _read(parse_feed_text(before + _rss("t"))) == _WANT
    # and an instruction later in the feed changes nothing either
    assert _read(parse_feed_text(before + _rss("t", "<description>x <?php y ?> z</description>"))) == _WANT


def test_the_entities_a_feed_defines_still_work():
    doctype = '<!DOCTYPE rss [\n<!ENTITY nbsp "&#160;">\n<!ENTITY site "The Site">\n<!ENTITY more "&site;&site;">\n<!ENTITY eur \'&#8364;\'>\n]>\n'
    body = feed_bytes('<?xml version="1.0"?>\n' + doctype + _rss("a&nbsp;b &site;"))
    assert b'<!ENTITY nbsp "&#160;">' in body
    assert b'<!ENTITY eur "&#8364;">' in body
    assert b"more" not in body  # an entity built on another is left out
    parsed = parse_feed_text('<?xml version="1.0"?>\n' + doctype + _rss("a&nbsp;b &site;"))
    assert parsed.entries[0].title == "a\u00a0b The Site"
    assert _read(parsed) == _WANT


@pytest.mark.parametrize("text", ["", "   ", "no markup at all", "<!-- only a comment -->", "<?xml version='1.0'?>"])
def test_a_body_without_an_element_has_no_entries(text):
    assert feed_bytes(text) == b""
    assert parse_feed_text(text).entries == []


def test_the_size_cap_holds_and_is_not_below_the_fetchers(monkeypatch):
    from src.ingest import EthicalFetcher

    assert EthicalFetcher().max_bytes <= feed_text.MAX_FEED_CHARS
    monkeypatch.setattr(feed_text, "MAX_FEED_CHARS", 100)
    assert len(feed_bytes("<rss>" + "x" * 1000)) < 200


_HTML = "&lt;p style=\"color:red\"&gt;Some &lt;b&gt;text&lt;/b&gt; &lt;a href='/x'&gt;more&lt;/a&gt;&lt;script&gt;1&lt;/script&gt;&lt;/p&gt;"


@pytest.mark.parametrize("shape", [_rss, _atom])
def test_links_and_dates_are_the_same_with_the_librarys_html_clean_up_off(shape):
    body = feed_bytes(shape("t", f'<description>{_HTML}</description><summary type="html">{_HTML}</summary>'))
    on = feedparser.parse(io.BytesIO(body), sanitize_html=True, resolve_relative_uris=True)
    off = feedparser.parse(io.BytesIO(body), sanitize_html=False, resolve_relative_uris=False)
    assert _read(on) == _read(off) == _WANT


def test_the_collector_takes_only_links_and_dates_from_a_feed():
    """The clean-up is off, so nothing else of a feed may reach the store. In the source: ``parsed`` is read for its
    entries, and an entry for its link and (through ``entry_date``) its dates."""
    tree = ast.parse((_ROOT / "src/ingest/pipeline.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "ingest_source")
    parsed = [n for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id == "parsed" and isinstance(n.ctx, ast.Load)]
    reads = [n for n in ast.walk(fn) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "parsed"]
    assert parsed and len(reads) == len(parsed)
    assert {n.attr for n in reads} == {"entries", "not_read"}


def test_no_text_of_a_feed_reaches_a_stored_article():
    from src.ingest.pipeline import ingest_source

    init_db()
    host = f"feed-{uuid.uuid4().hex[:10]}.example.org"
    marks = {k: f"feedmark{k}{uuid.uuid4().hex[:6]}" for k in ("title", "summary", "author", "tag")}
    feed = (
        f"<rss version='2.0'><channel><title>{marks['title']}</title><item><title>{marks['title']}</title>"
        f"<link>https://{host}/a</link><description>&lt;i&gt;{marks['summary']}&lt;/i&gt;</description>"
        f"<author>{marks['author']}</author><category>{marks['tag']}</category></item></channel></rss>"
    )
    para = "The council met on Monday to discuss the budget for the new library building in the town centre. "
    page = f"<html><head><title>Council meets</title></head><body><article><h1>Council meets</h1><p>{para * 12}{uuid.uuid4().hex}</p></article></body></html>"

    class _Fetcher:
        def fetch(self, url, **kwargs):
            is_feed = url.endswith("/feed.xml")
            return FetchResult(
                requested_url=url,
                final_url=url,
                status_code=200,
                content=feed if is_feed else page,
                content_type="application/rss+xml" if is_feed else "text/html",
                fetched_at=datetime.now(UTC),
            )

    with SessionLocal() as s:
        src = Source(name=host, domain=host, rss_url=f"https://{host}/feed.xml")
        s.add(src)
        s.commit()
        tally = ingest_source(s, src, fetcher=_Fetcher())
        assert tally["entries"] == 1
        stored = s.query(Article).filter(Article.source_id == src.id).all()
        assert len(stored) == 1
        row = " ".join(str(getattr(stored[0], c.key)) for c in Article.__mapper__.column_attrs)
    assert "council" in row.lower()
    assert [m for m in marks.values() if m in row] == []


def test_a_long_entity_is_left_out():
    doctype = '<!DOCTYPE rss [\n<!ENTITY ok "&#160;">\n<!ENTITY long "' + "x" * (feed_text.MAX_ENTITY_CHARS + 1) + '">\n]>\n'
    body = feed_bytes(doctype + _rss("t"))
    assert b"<!ENTITY ok" in body and b"<!ENTITY long" not in body


def test_the_parser_is_called_with_the_clean_up_off_and_a_stream(monkeypatch):
    seen = []
    monkeypatch.setattr(feedparser, "parse", lambda *a, **k: seen.append((a, k)))
    parse_feed_text(_rss("t"))
    ((source,), options), = seen
    assert isinstance(source, io.BytesIO)
    assert options == {"sanitize_html": False, "resolve_relative_uris": False}


def test_an_ordinary_author_and_its_tags_read_as_before():
    extra = "<author>jane@example.org (Jane Doe)</author><category>one</category><category>two</category>"
    entry = parse_feed_text(_rss("t", extra)).entries[0]
    assert entry.author_detail == {"name": "Jane Doe", "email": "jane@example.org"}
    assert [t.term for t in entry.tags] == ["one", "two"]


def test_the_bounds_on_one_item_are_in_force(monkeypatch):
    # The library still calls the two methods that carry the bounds; a version that renamed them would fail here.
    assert _FeedParserMixin._sync_author_detail is feed_text._bounded_sync_author_detail
    assert _FeedParserMixin._add_tag is feed_text._bounded_add_tag
    monkeypatch.setattr(feed_text, "MAX_AUTHOR_CHARS", 10)
    monkeypatch.setattr(feed_text, "MAX_TAGS", 3)
    extra = "<author>jane@example.org (Jane Doe)</author>" + "".join(f"<category>c{i}</category>" for i in range(9))
    entry = parse_feed_text(_rss("t", extra)).entries[0]
    assert entry.author == "jane@example.org (Jane Doe)"
    assert not entry.get("author_detail")
    assert [t.term for t in entry.tags] == ["c0", "c1", "c2"]
