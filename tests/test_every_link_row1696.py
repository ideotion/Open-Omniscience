"""Row 1696 (R1265): the links of a new article are all read, and a figure says when some were not.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The app looked for each link's HTML, written again by the parser, in the page's own text, and dropped the link when the two
differed by a quote or an attribute's place. These small pages are written after the shapes that did it on 181 saved news
pages (65 % of the outbound links missed); none of their text is copied here.
"""

from __future__ import annotations

import random
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.orm import sessionmaker

from src.analytics.link_reading import MISSED, READ_BY_BOTH, READ_ONLY_NOW, note, of_articles, tally
from src.database.models import Article, ArticleLink, Base, Source
from src.services.link_analyzer import LinkExtractor
from tests._app_engine import app_sqlite_engine
from tests.js_source_helper import app_js, function_source
from tests.node_program import node_file

BASE = "https://paper.example/2026/story.html"

#: One link in each shape the old way missed: (the HTML, the address, the text).
MISSED_SHAPES = [
    ("<a href='https://a.example/quote'>single quotes</a>", "https://a.example/quote", "single quotes"),
    ('<A HREF="https://a.example/upper">capitals</A>', "https://a.example/upper", "capitals"),
    ('<a class="x"  href="https://a.example/space">two spaces</a>', "https://a.example/space", "two spaces"),
    ("<a href=https://a.example/bare>no quotes</a>", "https://a.example/bare", "no quotes"),
    ('<a href="https://a.example/q?x=1&y=2">a raw &</a>', "https://a.example/q?x=1&y=2", "a raw &"),
    ('<a href="https://a.example/entity">caf&eacute;&nbsp;bar</a>', "https://a.example/entity", "café\xa0bar"),
    ('<a href="https://a.example/break">line<br>break</a>', "https://a.example/break", "linebreak"),
    ('<a href="https://a.example/image"><img src="/i.png" alt="i">seen</a>', "https://a.example/image", "seen"),
    ('<a target=_blank href="https://a.example/blank">blank</a>', "https://a.example/blank", "blank"),
    ('<a data-x href="https://a.example/empty">empty attribute</a>', "https://a.example/empty", "empty attribute"),
    ('<a href="https://a.example/unclosed"><b>never closed', "https://a.example/unclosed", "never closed"),
]

#: Nothing here may ever be kept as an outbound link, whichever way it is written.
KEPT_OUT = """
<nav><a href='/section'>Section</a><a href='https://www.paper.example/about'>About</a></nav>
<a href='https://PAPER.example:443/other'>same site</a>
<img src='https://img.example/a.jpg'><a href='https://img.example/large.png'>photo</a>
<a href='https://facebook.com/paper'>f</a><a href='https://x.com/paper'>x</a>
<a href='https://googleads.g.doubleclick.net/c'>ad</a><a href='https://stats.google-analytics.com/r'>t</a>
<script src='https://cdn.example/a.js'></script><iframe src='https://video.example/e'></iframe>
<a href='https://files.example/report.pdf'>pdf</a><a href='mailto:desk@paper.example'>mail</a><a href='#top'>top</a>
<a href='javascript:void(0)'>menu</a><a href='whatsapp://send?text=x'>share</a><a href='http://[::1'>broken</a>
<link rel='preconnect' href='https://fonts.example'><link rel='stylesheet' href='https://fonts.example/css2?f=A'>
"""


def _page(body: str) -> str:
    return f"<html><body>\n{body}\n</body></html>"


def _old_way(html: str) -> list[dict]:
    """What the app kept before 0.7.2: ``extract_links``, external, each address once, at most 300."""
    seen: dict[str, dict] = {}
    for link in LinkExtractor().extract_links(html, base_url=BASE):
        address = link["normalized_url"] or link["url"]
        if link["link_type"] == "external" and address not in seen and len(seen) < 300:
            seen[address] = link
    return list(seen.values())


@pytest.mark.parametrize(("html", "url", "text"), MISSED_SHAPES, ids=[s[1].rsplit("/", 1)[1] for s in MISSED_SHAPES])
def test_a_link_written_in_any_way_is_read(html, url, text):
    page = _page("<p>é before\n<i>on two lines</i> " + html + "</p>")
    assert _old_way(page) == [], "the old way misses this one: the shape is worth its place here"
    [link] = LinkExtractor().outbound_links(page, BASE)
    assert (link["url"], link["link_text"], link["classification"]) == (url, text, READ_ONLY_NOW)
    assert page[link["position"]:].startswith(html), "the position is the link's place in the page"


def test_what_is_no_outbound_link_stays_out():
    assert LinkExtractor().outbound_links(_page(KEPT_OUT), BASE) == []
    assert _old_way(_page(KEPT_OUT)) == []


def test_the_old_ways_links_are_all_there_and_marked():
    body = (
        '<a href="https://b.example/1">one</a><a href=\'https://b.example/2\'>two</a><a href="https://b.example/3">three</a>'
        '<link href="https://hub.example/feed" rel="hub"/>'  # the old way kept it: it stays
        # The same address twice: only the second is written as the parser writes it.
        "<a href='https://b.example/4'>first</a><a href=\"https://b.example/4\">second</a>"
        "<a href='https://b.example/4/'>third</a><img src='x'><a href=\"https://b.example/5\">five</a>"
    )
    old = _old_way(_page(body))
    now = LinkExtractor().outbound_links(_page(body), BASE)
    both = [x for x in now if x["classification"] == READ_BY_BOTH]
    keys = ("url", "normalized_url", "link_text", "position")
    assert [[x[k] for k in keys] for x in both] == [[x[k] for k in keys] for x in old]
    assert [x["link_text"] for x in now] == ["one", "two", "three", "", "second", "five"], "each address once, in page order"
    assert [x["link_text"] for x in now if x["classification"] == READ_ONLY_NOW] == ["two"]


def test_the_old_ways_links_are_the_same_on_odd_pages():
    """Random pages from pieces that move the old way's search about: repeats, tags in comments and scripts, broken tags."""
    a = '<a href="https://b.example/1">'
    pieces = [
        a + "w</a>", a + "&lt</a>", a, "</a>", f"<!-- {a}w</a> -->", f"<script>'{a}w</a>'</script>", "<img src='x'/>",
        '<img src="x"/>', '<!-- <img src="x"/> -->', '<img src=x>', "<a href='https://b.example/2'>w</a>", "\r\n", "\n", "<b>", "</b>",
        '<a href="https://b.example/2">w</a>', '<a href="https://b.example/3" title="&lt;a&gt;">w</a>', "é", "<", ">",
        '<a href="/in">w</a>', '<!-- <a href="https://b.example/3" title="&lt;a&gt;">w</a> -->', '<link href="https://b.example/4"/>',
    ]
    rnd, seen, moved = random.Random(1696), 0, 0
    keys = ("url", "normalized_url", "link_text", "position")
    for _ in range(1500):
        page = "".join(rnd.choices(pieces, k=12))
        now = LinkExtractor().outbound_links(page, BASE)
        old = sorted(_old_way(page), key=lambda x: x["position"])
        assert [[x[k] for k in keys] for x in now if x["classification"] == READ_BY_BOTH] == [[x[k] for k in keys] for x in old], page
        assert all(page.startswith("<a", x["position"]) for x in now if x["classification"] == READ_ONLY_NOW), page
        seen, moved = seen + len(old), moved + (len(now) > len(old))
    assert seen > 1000 and moved > 100, "the pages hold both kinds"


def test_past_the_limit_the_old_ways_links_come_first():
    found = "".join(f'<a href="https://c.example/old{i}">o</a>' for i in range(200))
    missed = "".join(f"<a href='https://c.example/new{i}'>n</a>" for i in range(200))
    now = LinkExtractor().outbound_links(_page(missed + found), BASE)
    assert len(now) == 300
    assert sum(x["classification"] == READ_BY_BOTH for x in now) == 200
    assert [x["url"] for x in now[:2]] == ["https://c.example/new0", "https://c.example/new1"]
    many = LinkExtractor().outbound_links(_page("".join(f'<a href="https://c.example/{i}">o</a>' for i in range(400))), BASE)
    assert [x["url"][18:] for x in many] == [str(i) for i in range(300)]


def test_a_link_left_open_does_not_keep_the_rest_of_the_page():
    page = _page('<a href="https://c.example/1">word ' + "x" * 5000)
    [link] = LinkExtractor().outbound_links(page, BASE)
    assert link["link_text"] == ("word " + "x" * 5000)[:500]


def test_a_page_the_parser_cannot_read_gives_what_the_old_way_gives(monkeypatch):
    import src.services.link_analyzer.extractor as ex

    def _no(*_a, **_k):
        raise RuntimeError("no")

    monkeypatch.setattr(ex, "BeautifulSoup", _no)
    [link] = LinkExtractor().outbound_links(_page('<a href="https://d.example/">d</a>'), BASE)
    assert (link["url"], link["classification"]) == ("https://d.example/", READ_BY_BOTH)
    assert LinkExtractor().outbound_links("", BASE) == LinkExtractor().outbound_links(None, BASE) == []


def test_a_page_of_many_links_takes_time_by_its_length():
    import time

    def took(n: int) -> float:
        page = _page("".join(f"<p><a href='https://e.example/{i}'>same words</a></p>" for i in range(n)))
        t = time.process_time()
        LinkExtractor().outbound_links(page, BASE)
        return time.process_time() - t

    took(200)
    small, large = min(took(2000) for _ in range(3)), min(took(8000) for _ in range(3))
    assert large < small * 10, (small, large)


def test_a_link_after_many_equal_tags_is_still_the_old_ways():
    a = '<a href="https://e.example/">'
    page = _page(f"{a}&lt</a>" * 250 + f"{a}w</a>")
    [old] = _old_way(page)
    [now] = [x for x in LinkExtractor().outbound_links(page, BASE) if x["classification"] == READ_BY_BOTH]
    assert (now["position"], now["link_text"]) == (old["position"], old["link_text"])


def test_one_tag_repeated_is_no_slower_than_the_plain_search():
    import time

    a = '<a href="https://e.example/">'
    page = _page(f"<!-- {(a + 'w</a>') * 6000} -->" + f"{a}&lt</a>" * 6000)
    t = time.process_time()
    old = _old_way(page)
    before, t = time.process_time() - t, time.process_time()
    now = LinkExtractor().outbound_links(page, BASE)
    assert (len(old), [x["classification"] for x in now]) == (0, [READ_ONLY_NOW])
    assert time.process_time() - t < before * 2.5 + 0.3


# -- stored --------------------------------------------------------------- #


@pytest.fixture
def maker(tmp_path):
    engine = app_sqlite_engine(tmp_path / "e.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, future=True)
    engine.dispose()


def _source(s, name: str) -> int:
    src = Source(name=name, domain=f"{name}.example")
    s.add(src)
    s.flush()
    return int(src.id)


def _article(s, sid: int, n: int, links: dict[str, str | None], **kw) -> int:
    """Article ``n`` with ``{address: the word on the link}``."""
    now = datetime.now(UTC)
    a = Article(url=f"https://s{sid}.example/{n}", canonical_url=f"https://s{sid}.example/{n}", source_id=sid, title=f"T{n}",
                content="x", hash=f"{sid}-{n}", created_at=now, published_at=now - timedelta(hours=1), **kw)
    s.add(a)
    s.flush()
    for i, (url, word) in enumerate(links.items()):
        s.add(ArticleLink(article_id=a.id, url=url, normalized_url=url, position=i, link_type="external", classification=word or "NULL"))
    s.flush()
    s.execute(text("UPDATE article_links SET classification = NULL WHERE classification = 'NULL'"))  # the default would fill a None
    return int(a.id)


def test_both_ways_of_storing_an_article_keep_the_same_links(maker, monkeypatch):
    from src.ingest.batch import ArticleBatch, _link_rows
    from src.ingest.pipeline import _maybe_index_links

    monkeypatch.delenv("OO_NO_INDEX", raising=False)
    page = _page("".join(s[0] for s in MISSED_SHAPES) + "</b></a>" + KEPT_OUT + '<a href="https://z.example/">z</a>')
    with maker() as s:
        aid = _article(s, _source(s, "one"), 1, {})
        s.commit()
        _maybe_index_links(s, s.get(Article, aid), page, BASE)
        rows = s.query(ArticleLink).order_by(ArticleLink.position).all()
        batch = _link_rows(aid, ArticleBatch._extract_links(page, BASE))
        keys = ("article_id", "url", "normalized_url", "link_text", "position", "link_type", "classification")
        assert [[getattr(r, k) for k in keys] for r in rows] == [[getattr(r, k) for k in keys] for r in batch]
        assert {r.classification for r in rows} == {READ_BY_BOTH, READ_ONLY_NOW}
        assert len(rows) == len(MISSED_SHAPES) + 1


def test_a_newsletters_links_are_marked_as_read_in_full():
    from src.ingest.email import _email_link_rows
    from src.privacy.link_sanitizer import SanitizedLink

    [row] = _email_link_rows([SanitizedLink("https://n.example/a", "https://n.example/a", text="a", position=3, tracker_wrapped=False)])
    assert row["classification"] == READ_BY_BOTH


# -- a fixed limit asks the same of an old and a new article ---------------- #


def test_a_limit_counts_what_the_old_way_finds(maker):
    from src.analytics.article_length import article_length_report
    from src.analytics.latest import latest_articles
    from src.analytics.source_quality import (
        iter_sample_records,
        link_dense_article_ids,
        select_cheap_signals,
    )

    old = {f"https://l.example/{i}": w for i, w in enumerate(["other", None])}
    now = {"https://l.example/0": READ_BY_BOTH, "https://l.example/1": READ_BY_BOTH}
    more = {f"https://l.example/more{i}": READ_ONLY_NOW for i in range(30)}
    with maker() as s:
        sid = _source(s, "limits")
        a = _article(s, sid, 1, old, word_count=100, language="en")
        b = _article(s, sid, 2, now | more, word_count=100, language="en")
        c = _article(s, sid, 3, more, word_count=100, language="en")
        s.commit()
        assert link_dense_article_ids(s) == link_dense_article_ids(s, article_ids={a, b, c}) == set()
        assert select_cheap_signals(s, {sid}, cap_per_source=9) == set()
        recs = iter_sample_records(s, {a: ["x"], b: ["x"], c: ["x"]}, set(), include_newsletter_text=True)
        assert [r["external_link_count"] for r in recs] == [2, 2, 0]
        shown = latest_articles(s, min_words=0, min_sources=2)["articles"]
        assert {x["id"]: x["cited_sources"] for x in shown} == {a: 2, b: 2 + len(more)}, "one gate, and every link shown"
        assert {x["id"]: x["links_read_before"] for x in shown} == {a: True, b: False}
        none = _article(s, sid, 4, {}, word_count=100, language="en")
        assert [x["links_read_before"] for x in latest_articles(s, min_words=0, min_sources=0)["articles"] if x["id"] == none] == [True]
        s.execute(text("DELETE FROM article_links WHERE article_id = :a"), {"a": a})
        assert [x["links_read_before"] for x in latest_articles(s, min_words=0, min_sources=0)["articles"] if x["id"] == none] == [False]
        s.rollback()
        assert article_length_report(s)["cited_sources"]["max"] == 2


# -- a figure that uses every link says how many articles were read the old way ---- #


def test_the_count_of_articles_read_the_old_way(maker):
    with maker() as s:
        sid = _source(s, "counts")
        ids = [
            _article(s, sid, 1, {"https://k.example/a": "other"}),
            _article(s, sid, 2, {"https://k.example/a": None}),
            _article(s, sid, 3, {"https://k.example/a": READ_BY_BOTH}),
            _article(s, sid, 4, {"https://k.example/b": READ_ONLY_NOW}),
            _article(s, sid, 5, {}),
            # A copy read the old way, then completed by a newer backup.
            _article(s, sid, 6, {"https://k.example/a": "other", "https://k.example/c": READ_ONLY_NOW}),
            # And one read the present way, to which an older backup added its own row.
            _article(s, sid, 7, {"https://k.example/a": READ_BY_BOTH, "https://k.example/d": "other"}),
        ]
        s.commit()
        plans: list[str] = []

        def _see(conn, _cur, statement, params, _ctx, _many):
            if "article_links" in statement:
                plans.extend(r[3] for r in conn.connection.execute("EXPLAIN QUERY PLAN " + statement, params).fetchall())

        event.listen(s.get_bind(), "before_cursor_execute", _see)
        got = of_articles(s, ids)
        event.remove(s.get_bind(), "before_cursor_execute", _see)
        assert got == {"articles": 7, "read_before": 2, "no_link": 1, "say": True}
        assert any("idx_article_link_article_id" in p for p in plans), plans
        assert not any(p.startswith("SCAN") and "article_links" in p for p in plans), plans
        assert not any("TEMP B-TREE" in p for p in plans), "one row per article, never all its links sorted"
        assert "2 of these 7 articles. With no link recorded: 1. " + MISSED in note(got)
        assert note({"articles": 3, "read_before": 0, "no_link": 1, "say": False}) == note(None) == ""
        # An article without a link: worth a word only where some were read the old way.
        assert of_articles(s, [ids[2], ids[4]]) == {"articles": 2, "read_before": 0, "no_link": 1, "say": True}
        for left in ("other", None):
            s.execute(text("DELETE FROM article_links WHERE classification = 'other'"))
            assert of_articles(s, [ids[4]])["say"] is (left == "other"), "a link with no word at all is an old one"
            s.execute(text("DELETE FROM article_links WHERE classification IS NULL"))
        s.rollback()
    assert tally([(1, "other"), (1, READ_ONLY_NOW), (2, None)]) == {"articles": 2, "read_before": 1, "no_link": 0, "say": True}


@pytest.fixture
def client(maker):
    from src.api.main import app
    from src.database.session import get_db

    def _db():
        d = maker()
        try:
            yield d
        finally:
            d.close()

    app.dependency_overrides[get_db] = _db
    yield TestClient(app)
    app.dependency_overrides.pop(get_db, None)


REPORT = "https://agency.example/report"


def _four_outlets(maker, words: tuple[str, ...] = ("other", "other", None, READ_ONLY_NOW)) -> list[int]:
    with maker() as s:
        ids = [_article(s, _source(s, f"outlet{i}"), i, {REPORT: w}) for i, w in enumerate(words)]
        s.commit()
    return ids


def test_every_figure_over_links_says_so(maker, client):
    ids = _four_outlets(maker)
    three = {"articles": 4, "read_before": 3, "no_link": 0, "say": True}
    got = client.get("/api/links/corpus", params={"article_ids": ",".join(map(str, ids))}).json()
    assert got["items"][0]["citations"] == 4 and got["link_reading"] == three
    for by in ("url", "domain"):
        [row] = client.get("/api/links/top-cited", params={"by": by}).json()["items"]
        assert (row["citations"], row["read_before"]) == (4, 3)
    got = client.get("/api/links/preview", params={"url": REPORT}).json()
    assert got["cited_by_articles"] == 4 and got["link_reading"] == three
    [origin] = client.get("/api/insights/source-laundering").json()["clusters"]
    assert origin["link_reading"] == three
    stats = client.get("/api/links/stats").json()
    assert (stats["articles_with_links"], stats["articles_read_in_full"]) == (4, 1)
    graph = client.get("/api/links/export.json").json()
    assert MISSED in str(graph) and "'read_before': 3" in str(graph)
    assert "3 of these 4 articles" in client.get("/api/links/export.graphml").text
    with maker() as s:  # an article that is not in the file is not in its count
        _article(s, 1, 50, {"https://elsewhere.example/": "other"})
        s.commit()
    assert "'read_before': 3" in str(client.get("/api/links/export.json", params={"min_citations": 2}).json())
    page = client.get(f"/api/articles/{ids[0]}/view").text
    assert "<span class='shared' data-old='3' data-n='4'>also cited by 3" in page and MISSED in page
    got = client.get("/api/medical/corpus-papers", params={"article_ids": ",".join(map(str, ids))}).json()
    assert got["link_reading"] == three
    assert client.post("/api/sources/promote-cited?dry_run=true").json()["link_reading"] == three
    assert client.get("/api/sources/2/citation-tally").json()["link_reading"]["read_before"] == 1
    from src.discovery.channels import citation_candidates

    with maker() as s:
        [found] = [d for d in citation_candidates(s, cap=9)["decisions"] if d["domain"] == "agency.example"]
        assert found["evidence"]["link_reading"] == three


def test_a_corpus_read_in_full_has_no_such_line(maker, client):
    ids = _four_outlets(maker, (READ_BY_BOTH,) * 4)
    assert MISSED not in client.get(f"/api/articles/{ids[0]}/view").text
    assert client.get("/api/links/corpus", params={"article_ids": ",".join(map(str, ids))}).json()["link_reading"]["say"] is False
    assert "of these 4 articles" not in client.get("/api/links/export.graphml").text


def test_a_footer_is_in_none_of_the_previews_counts(maker, client):
    _four_outlets(maker)
    with maker() as s:
        sid = _source(s, "footers")
        for i in range(20):
            _article(s, sid, i, {REPORT: "other"})
        s.commit()
    got = client.get("/api/links/preview", params={"url": REPORT}).json()
    assert (got["furniture_articles"], got["cited_by_articles"], got["link_reading"]["read_before"]) == (20, 4, 3)


def test_the_first_article_that_cited_a_source_may_be_one_among_older_ones(maker):
    from src.discovery.source_trail import source_provenance

    with maker() as s:
        cited = _source(s, "agency")
        _article(s, _source(s, "one"), 1, {REPORT: READ_BY_BOTH})
        s.commit()
        assert source_provenance(s, cited)["citing_trail"] and source_provenance(s, cited)["older_may_cite"] is False
        _article(s, _source(s, "two"), 1, {"https://k.example/": "other"})
        s.commit()
        assert source_provenance(s, cited)["older_may_cite"] is True


def test_the_cards_and_the_claim_trail_say_so(maker, tmp_path):
    from src.analytics.claim_workspace import build_workspace
    from src.briefing.producers import _links_read_before, source_laundering
    from tests.test_claim_workspace import make_corpus

    _four_outlets(maker)
    with maker() as s:
        [card] = source_laundering(s)
        unknown = {"articles": 5, "read_before": 0, "no_link": 5, "say": True}
        assert [f["t"] for f in _links_read_before(unknown)][1:] == [MISSED] and _links_read_before({**unknown, "say": False}) == []
    assert "Stored before the app read every link of a page: 3 of the 4 counted." in card.summary and MISSED in card.summary
    TS, _ids = make_corpus(tmp_path)
    with TS() as s:
        ws = build_workspace(s, "The melt of glaciers in the Alps has doubled")
    got = ws["independence"]["link_reading"]
    assert got["read_before"] == 2 and got["articles"] == ws["independence"]["n_articles"]


def test_a_cards_own_check_says_so(maker):
    from types import SimpleNamespace

    from src.briefing.card_audit import _independence

    ids = _four_outlets(maker)
    with maker() as s:
        got = _independence(s, SimpleNamespace(evidence=[]), ids, max_articles=9)["shared_origins"]
    assert (got["shared_origin_urls"], got["link_reading"]["read_before"]) == (1, 3)


# -- a footer link that is only found now ------------------------------------ #

FOOTER = "https://apps.example/badge"


@pytest.mark.parametrize(("newly", "carrying", "furniture"), [(10, 5, True), (9, 9, False), (10, 4, False)])
def test_a_footer_found_only_now_is_furniture_after_ten_articles(maker, newly, carrying, furniture):
    from src.analytics.laundering import find_source_laundering
    from src.analytics.link_furniture import furniture_pairs, outlet_link_shares

    with maker() as s:
        sid = _source(s, "big")
        for i in range(60):
            _article(s, sid, i, {"https://f.example/x": "other"})
        for i in range(newly):
            _article(s, sid, 100 + i, {FOOTER: READ_ONLY_NOW} if i < carrying else {f"https://f.example/{i}": READ_ONLY_NOW})
        # Newer articles of the old kind, as an older backup brings them: 90 of them leave the ten in the newest hundred.
        for i in range(90):
            _article(s, sid, 300 + i, {"https://f.example/x": "other"})
        others = [_article(s, _source(s, f"small{i}"), 1, {FOOTER: "other"}) for i in range(3)]
        s.commit()
        assert furniture_pairs(s, [(sid, FOOTER)]) == ({(sid, FOOTER): (carrying, newly)} if furniture else {})
        got = outlet_link_shares(s, sid, [FOOTER])
        assert got["lately"] == ({FOOTER: (carrying, newly)} if furniture else {})
        assert (FOOTER in got["furniture"]) is furniture
        [origin] = [c for c in find_source_laundering(s)["clusters"] if c["origin"] == FOOTER]
        assert origin["n_articles"] == len(others) + (0 if furniture else carrying)
        for i in range(20):  # and with these, none of the ten is left among the newest hundred
            _article(s, sid, 400 + i, {"https://f.example/x": "other"})
        assert furniture_pairs(s, [(sid, FOOTER)]) == {}


def test_a_report_cited_by_an_outlet_that_rarely_links_is_no_footer(maker):
    from src.analytics.laundering import find_source_laundering
    from src.analytics.link_furniture import furniture_pairs

    with maker() as s:
        sid = _source(s, "quiet")
        for i in range(100):  # one in ten has a link, and half of those the report
            links = {REPORT if i % 20 == 0 else f"https://o.example/{i}": READ_ONLY_NOW} if i % 10 == 0 else {}
            _article(s, sid, i, links)
        for i in range(2):
            _article(s, _source(s, f"other{i}"), 1, {REPORT: READ_BY_BOTH})
        s.commit()
        assert furniture_pairs(s, [(sid, REPORT)]) == {}
        [origin] = find_source_laundering(s)["clusters"]
        assert (origin["origin"], origin["n_articles"]) == (REPORT, 7)


def test_only_what_is_a_sources_footer_leaves_its_citations(maker):
    """Forty old articles without a link say nothing of how they were read; of the ten after them, all carry a footer and five a report."""
    from src.analytics.laundering import find_source_laundering
    from src.analytics.link_furniture import furniture_pairs

    with maker() as s:
        sid = _source(s, "both")
        for i in range(40):
            _article(s, sid, i, {})
        for i in range(9):
            _article(s, sid, 40 + i, {FOOTER: READ_ONLY_NOW} | ({REPORT: READ_ONLY_NOW} if i < 5 else {}))
        _article(s, sid, 60, {})
        for i in range(2):
            _article(s, _source(s, f"other{i}"), 1, {REPORT: READ_BY_BOTH})
        s.flush()
        assert furniture_pairs(s, [(sid, FOOTER)]) == {}, "nine read the present way are too few, an article without a link does not help"
        _article(s, sid, 61, {FOOTER: READ_ONLY_NOW})
        s.commit()
        assert furniture_pairs(s, [(sid, FOOTER), (sid, REPORT)]) == {(sid, FOOTER): (10, 11)}
        [origin] = find_source_laundering(s)["clusters"]
        assert (origin["origin"], origin["n_articles"]) == (REPORT, 7)


# -- an older copy and a newer one ------------------------------------------- #


def test_backups_of_before_and_after_join(tmp_path):
    """A backup made before says "other" and stays so; the one address in both copies is kept once."""
    from src.backup.merge import merge_corpus
    from tests.test_merge_incoming_collapse import _BATCH_META, _add_article, _corpus

    before = {("https://m.example/a", 10): "other"}
    moved = {("https://m.example/a", 12): "other"}  # the same page, fetched with another banner above the text
    after = {("https://m.example/a", 10): READ_BY_BOTH, ("https://m.example/b", 20): READ_ONLY_NOW}

    def _store(path, links):
        make = _corpus(path)
        with make() as s:
            aid = _add_article(s)
            for (url, at), word in links.items():
                s.add(ArticleLink(article_id=aid, url=url, normalized_url=url, position=at, classification=word))
            s.commit()
        return make

    for name, mine, theirs, words, read_before in [
        ("older-in", after, before, {READ_BY_BOTH, READ_ONLY_NOW}, 0),
        ("newer-in", before, after, {"other", READ_ONLY_NOW}, 0),
        ("moved-in", after, moved, {"other", READ_BY_BOTH, READ_ONLY_NOW}, 0),
    ]:
        (tmp_path / name).mkdir()
        here, there = tmp_path / name / "here.db", tmp_path / name / "there.db"
        make = _store(here, mine)
        _store(there, theirs)
        merge_corpus(there, here, _BATCH_META)
        with make() as s:
            got = [(r.url, r.classification) for r in s.query(ArticleLink)]
            assert sorted({u for u, _ in got}) == ["https://m.example/a", "https://m.example/b"], name
            assert {w for _, w in got} == words, name
            assert of_articles(s, [1])["read_before"] == read_before, name


# -- the line in the app ------------------------------------------------------ #


def test_the_line_in_the_app():
    script = (
        "const window = {}; const fmtNum = (x) => String(x);"
        "const _tfn = (s, v) => s.replace(/\\{(\\w+)\\}/g, (m, k) => v[k]);"
        + function_source(app_js(), "ooLinkReadingText") + "\nconst f = ooLinkReadingText;"
        "const out = [f(null), f({articles: 3, read_before: 0, no_link: 1, say: false}), f(undefined),"
        " f({articles: 9, read_before: 4, no_link: 2, say: true}), f({articles: 9, read_before: 4, no_link: 0, say: true}, true),"
        " f({articles: 3, read_before: 0, no_link: 3, say: true})]; console.log(JSON.stringify(out));"
    )
    import json

    out = json.loads(subprocess.run(["node", node_file(script)], capture_output=True, text=True, check=True).stdout)  # noqa: S607
    assert out[:3] == ["", "", ""]
    assert out[3] == "Stored before the app read every link of a page: 4 of these 9 articles. With no link recorded: 2. " + MISSED
    assert "Stored before the app read every link of a page: 4 of the 9 counted. " + MISSED in out[4]
    assert "0 of these 3 articles. With no link recorded: 3." in out[5]


@pytest.mark.parametrize("name", [
    "_anLinksHtml", "_anRelatedHtml", "loadCitedSources", "loadConvergences", "promoteCitedSources", "openLinkPreview", "loadCandidates",
    "claimIndependenceHtml", "_srcTrailHtml", "renderAnPapers", "patternListHtml",
])
def test_every_place_that_shows_such_a_figure_draws_the_line(name):
    assert "ooLinkReading" in function_source(app_js(), name)


def test_the_reader_says_nothing_beside_a_count_without_old_articles():
    from src.api.link_analysis import __file__ as here

    reader = (Path(here).parent.parent / "static" / "reader.js").read_text("utf-8")
    assert """querySelectorAll(".shared[data-old]:not([data-old='0'])")""" in function_source(reader, "paintLinkReading")
