"""Row 1458: a feed link that leads to a stored article under another address is not downloaded again on every pass, only once a day."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from src.database.models import Article, Base, Source
from src.ingest import dedup_front
from src.ingest.batch import ArticleBatch
from src.ingest.pipeline import IngestResult, ingest_url
from tests._app_engine import app_sqlite_engine

_LINK = "https://paper.example/?p=4004"
_PAGE = "https://paper.example/news/harbour"


def _html(words: str, canonical: str = "") -> str:
    link = f'<link rel="canonical" href="{canonical}">' if canonical else ""
    return f"<html><head><title>{words}</title>{link}</head><body><article><h1>{words}</h1><p>{(words + ' was said today. ') * 30}</p></article></body></html>"


class _Fetcher:
    """``{address: (where it leads, page)}``; the addresses asked for are in ``asked``."""

    def __init__(self, pages):
        self.pages, self.asked = pages, []

    def fetch(self, url, **_kwargs):
        self.asked.append(url)
        final, content = self.pages[url]
        return SimpleNamespace(
            requested_url=url, final_url=final, content=content, server_ip=None, server_ip_reason=None, fetched_at=datetime.now(UTC)
        )


@pytest.fixture
def db(tmp_path):
    engine = app_sqlite_engine(tmp_path / "t.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, future=True)()
    source = Source(name="Paper", domain="paper.example")
    session.add(source)
    session.commit()
    yield session, source
    session.close()
    engine.dispose()


def _pass(db, fetcher, urls, batched):
    session, source = db
    batch = ArticleBatch(session, source) if batched else None
    results = [ingest_url(session, source, url, fetcher=fetcher, batch=batch).result for url in urls]
    if batch is not None:
        batch.flush()
    return results


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("page", [(_PAGE, _html("Harbour")), (_LINK, _html("Harbour", _PAGE))], ids=["redirected", "declared"])
def test_it_is_downloaded_once(db, page, batched):
    fetcher = _Fetcher({_LINK: page})
    for _ in range(3):
        results = _pass(db, fetcher, [_LINK], batched)
    assert fetcher.asked == [_LINK] and results == [IngestResult.DUPLICATE]
    assert [a.canonical_url for a in db[0].query(Article)] == [_PAGE]


def test_a_second_link_to_the_same_article_is_downloaded_once(db):
    other = "https://go.example/x1"
    fetcher = _Fetcher({_PAGE: (_PAGE, _html("Harbour")), other: (_PAGE, _html("Harbour"))})
    for _ in range(3):
        _pass(db, fetcher, [_PAGE, other], False)
    assert fetcher.asked == [_PAGE, other]


def test_the_next_day_the_link_is_followed_again_and_a_new_article_there_is_kept(db, monkeypatch):
    fetcher = _Fetcher({_LINK: (_PAGE, _html("Harbour"))})
    _pass(db, fetcher, [_LINK], False)
    fetcher.pages[_LINK] = ("https://paper.example/news/bridge", _html("Bridge"))
    now = dedup_front.time.time()
    monkeypatch.setattr(dedup_front, "time", SimpleNamespace(time=lambda: now + 86400))
    assert _pass(db, fetcher, [_LINK], False) == [IngestResult.STORED]


@pytest.mark.parametrize("batched", [False, True])
def test_a_notice_shown_at_many_addresses_hides_none_of_their_articles(db, batched):
    links = [f"https://paper.example/news/{n}" for n in range(4)]
    fetcher = _Fetcher({url: (url, _html("Back soon")) for url in links})
    _pass(db, fetcher, links, batched)
    _pass(db, fetcher, links, batched)
    fetcher.pages = {url: (url, _html(f"Story {n}")) for n, url in enumerate(links)}
    _pass(db, fetcher, links, batched)
    assert {a.title for a in db[0].query(Article)} == {"Back soon", "Story 1", "Story 2", "Story 3"}


@pytest.mark.parametrize("batched", [False, True])
def test_one_notice_page_that_many_links_lead_to_hides_none_of_their_articles(db, batched):
    links = [f"https://paper.example/news/{n}" for n in range(6)]
    fetcher = _Fetcher({url: ("https://paper.example/maintenance", _html("Back soon")) for url in links})
    _pass(db, fetcher, links, batched)
    _pass(db, fetcher, links, batched)
    fetcher.asked.clear()
    fetcher.pages = {url: (url, _html(f"Story {n}")) for n, url in enumerate(links)}
    assert _pass(db, fetcher, links, batched) == [IngestResult.STAGED if batched else IngestResult.STORED] * 6
    assert fetcher.asked == links and db[0].query(Article).count() == 7


def test_an_article_stored_one_at_a_time_after_a_failed_batch_is_remembered_too(db, monkeypatch):
    def fail(self, entries):
        raise RuntimeError("the batch could not be written")

    monkeypatch.setattr(ArticleBatch, "_flush_batched", fail)
    fetcher = _Fetcher({_LINK: (_PAGE, _html("Harbour"))})
    for _ in range(2):
        _pass(db, fetcher, [_LINK], True)
    assert fetcher.asked == [_LINK]


def test_a_page_that_was_not_stored_is_asked_for_again(db):
    fetcher = _Fetcher({_LINK: (_PAGE, "<html><body></body></html>")})
    for _ in range(2):
        _pass(db, fetcher, [_LINK], False)
    assert fetcher.asked == [_LINK, _LINK] and not db[0].query(Article).count()
