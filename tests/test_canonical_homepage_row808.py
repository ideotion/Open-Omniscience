"""Row 808: a page's declared canonical that is its site's home page, or another site, is not the article's identity.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Some sites declare their home page as the canonical of every article. Taken as given, each article was stored under the
home page, and the pre-fetch dedup (the listed address's canonical form against the stored ones) never found it again, so
the page was fetched anew on every pass that listed it. Pinned here: such a canonical (and one on another site, or not an
http address) gives way to the fetched address; real canonicals (an AMP or print page, tracking parameters, a subdomain)
are still used; and, end to end through the real fetcher and ``ingest_url``, the second listing of such an article is a
duplicate found BEFORE any request. Synthetic names on real top-level domains (the site comparison reads the Public
Suffix List, which has no rule for ``.example``); nothing here touches the network.
"""

from __future__ import annotations

import threading

import pytest
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.database.models import Article, Base, Source
from src.ingest import EthicalFetcher
from src.ingest.batch import ArticleBatch
from src.ingest.dedup_front import _reset_for_tests as reset_dedup_front
from src.ingest.pipeline import IngestResult, canonical_naming_page, ingest_url
from tests._app_engine import app_sqlite_engine

SITE = "https://goodnews.org"


@pytest.mark.parametrize(
    ("declared", "final", "expected"),
    [
        # the home page declared for an article: the fetched address wins
        (f"{SITE}/", f"{SITE}/2026/12/a-story", f"{SITE}/2026/12/a-story"),
        (SITE, f"{SITE}/a-story", f"{SITE}/a-story"),
        ("https://www.goodnews.org/", f"{SITE}/a-story", f"{SITE}/a-story"),
        (f"{SITE}/", f"{SITE}/?p=123", f"{SITE}/?p=123"),  # a query-addressed article is not the home page either
        # the home page named by its index file (any case, no query)
        (f"{SITE}/index.html", f"{SITE}/a-story", f"{SITE}/a-story"),
        (f"{SITE}/index.htm", f"{SITE}/a-story", f"{SITE}/a-story"),
        (f"{SITE}/INDEX.PHP", f"{SITE}/a-story", f"{SITE}/a-story"),
        (f"{SITE}/index.php?id=5", f"{SITE}/a-story", f"{SITE}/index.php?id=5"),  # a query names a page, not the root
        (f"{SITE}/news/index.html", f"{SITE}/a-story", f"{SITE}/news/index.html"),  # only the root's index file
        (f"{SITE}/index.html", f"{SITE}/", f"{SITE}/index.html"),  # the home page fetched as itself
        # the home page fetched as itself: its canonical stays
        (f"{SITE}/", f"{SITE}/", f"{SITE}/"),
        # another site, or not an http address, or no host
        ("https://othersite.net/a-story", f"{SITE}/a-story", f"{SITE}/a-story"),
        ("ftp://goodnews.org/a-story", f"{SITE}/a-story", f"{SITE}/a-story"),
        ("/a-story-relative", f"{SITE}/a-story", f"{SITE}/a-story"),
        ("https://[not-closed/x", f"{SITE}/a-story", f"{SITE}/a-story"),
        (None, f"{SITE}/a-story", f"{SITE}/a-story"),
        ("", f"{SITE}/a-story", f"{SITE}/a-story"),
        # real canonicals: kept
        (f"{SITE}/a-story", f"{SITE}/a-story/amp", f"{SITE}/a-story"),
        (f"{SITE}/a-story", "https://amp.goodnews.org/a-story", f"{SITE}/a-story"),
        ("https://www.goodnews.org/a-story", "https://m.goodnews.org/a-story", "https://www.goodnews.org/a-story"),
        (f"{SITE}/a-story", f"{SITE}/a-story?utm_source=feed", f"{SITE}/a-story"),
        (f"{SITE}/a-story", f"{SITE}/print/a-story", f"{SITE}/a-story"),
        ("https://bbc.co.uk/news/a-story", "https://bbc.com/news/a-story", "https://bbc.co.uk/news/a-story"),  # an alias
        # an IP address: only the same host is the same site
        ("http://192.0.2.7/a-story", "http://192.0.2.7/a-story/amp", "http://192.0.2.7/a-story"),
        ("http://192.0.2.8/a-story", "http://192.0.2.7/a-story", "http://192.0.2.7/a-story"),
    ],
)
def test_which_declared_canonical_names_the_article(declared, final, expected):
    assert canonical_naming_page(declared, final) == expected


# --- end to end: the real fetcher (in-memory session) and ingest_url ------------------------------------------------------------


def _html(title: str, canonical: str) -> str:
    body = ("A plain report on a plain subject, written out at some length for the extractor. " * 30).strip()
    return (
        f'<html><head><title>{title}</title><link rel="canonical" href="{canonical}">'
        f'<meta property="og:url" content="{canonical}"></head>'
        f"<body><article><h1>{title}</h1><p>{title}. {body}</p></article></body></html>"
    )


class _Resp:
    def __init__(self, status_code, text, url):
        self.status_code = status_code
        self.text = text
        self.content = text.encode("utf-8")
        self.headers = {"Content-Type": "text/html" if status_code == 200 else "text/plain"}
        self.url = url

    def close(self):
        pass


class _Session:
    def __init__(self):
        self.headers: dict = {}
        self.routes: dict[str, str] = {}
        self.fetched: list[str] = []

    def get(self, url, timeout=None, allow_redirects=True, **kwargs):
        self.fetched.append(url)
        if url in self.routes:
            return _Resp(200, self.routes[url], url)
        return _Resp(404, "not found", url)  # robots.txt included: allows everything


def _bounded(fn, seconds: float = 20.0):
    box: dict = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - handed back to the test as raised
            box["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    assert not t.is_alive(), "the call did not finish"
    if "error" in box:
        raise box["error"]
    return box.get("value")


@pytest.fixture()
def db():
    reset_dedup_front()
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    s.add(Source(name="Good News", domain="goodnews.org", language="en", enabled=True))
    s.commit()
    yield s
    s.close()
    reset_dedup_front()


def _fetcher(tmp_path, session) -> EthicalFetcher:
    return EthicalFetcher(
        min_interval_s=0.0, session=session, robots_cache_path=tmp_path / "robots_cache.json", retry_backoff_s=0,
        max_retries=0,
    )


def _page_fetches(session: _Session) -> list[str]:
    return [u for u in session.fetched if not u.endswith("/robots.txt")]


@pytest.mark.parametrize("batched", [False, True])
def test_an_article_declaring_the_home_page_is_stored_under_its_own_address_and_not_fetched_again(db, tmp_path, batched):
    source = db.query(Source).one()
    s = _Session()
    stories = [f"{SITE}/2026/12/first-story", f"{SITE}/2026/12/second-story"]
    for i, url in enumerate(stories):
        s.routes[url] = _html(f"Story number {i} about the harbour", f"{SITE}/")
    f = _fetcher(tmp_path, s)
    batch = ArticleBatch(db, source, size=10) if batched else None
    for url in stories:
        out = _bounded(lambda url=url: ingest_url(db, source, url, fetcher=f, batch=batch))
        assert out.result in (IngestResult.STORED, IngestResult.STAGED), out
    if batch is not None:
        batch.flush()
    assert sorted(a.canonical_url for a in db.query(Article)) == sorted(stories)  # not twice the home page
    before = len(_page_fetches(s))
    for url in stories:  # the next pass lists them again
        out = _bounded(lambda url=url: ingest_url(db, source, url, fetcher=f))
        assert out.result is IngestResult.DUPLICATE and out.detail == "canonical url already stored", out
    assert len(_page_fetches(s)) == before  # found before any request


def test_an_amp_page_is_still_stored_under_its_declared_article(db, tmp_path):
    source = db.query(Source).one()
    s = _Session()
    s.routes[f"{SITE}/a-story/amp"] = _html("The amp copy of a story", f"{SITE}/a-story")
    out = _bounded(lambda: ingest_url(db, source, f"{SITE}/a-story/amp", fetcher=_fetcher(tmp_path, s)))
    assert out.result is IngestResult.STORED, out
    assert db.query(Article).one().canonical_url == f"{SITE}/a-story"
