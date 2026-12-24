"""Rows 1356, 1485 and 1494: an export holds a piece of the library at a time, never all of it, and one that cannot be finished is never taken for a whole file."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import random
import tracemalloc
from collections import defaultdict
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from src.api import article_export, export_slots, link_analysis
from src.catalog.normalize import registrable_domain
from src.database.models import Article, ArticleLink, Base, Source
from tests._app_engine import app_sqlite_engine
from tests.js_source_helper import function_body

ROOT = Path(__file__).resolve().parents[1]
N = 25


@pytest.fixture()
def factory(tmp_path):
    from src.database.country_form import stamp_new_store
    from src.database.fts import ensure_fts

    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    stamp_new_store(engine, had_tables=False)
    ensure_fts(engine)
    yield sessionmaker(bind=engine, future=True)
    engine.dispose()


def _fill(factory, n: int, content: str = "the harbour, \"quoted\"\nand a second line") -> None:
    with factory() as s:
        src = Source(name="Port", domain="port.example", rss_url="https://port.example/feed", language="en", enabled=True)
        s.add(src)
        s.flush()
        for i in range(n):
            s.add(Article(source_id=src.id, title=f"=news {i} é", content=content, url=f"https://port.example/{i}",
                          canonical_url=f"https://port.example/{i}", hash=f"h{i:05d}", language="en"))
        s.commit()


@pytest.fixture()
def client(factory, monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.main import app, get_db, limiter

    _fill(factory, N)
    monkeypatch.setattr(article_export, "PIECE_ROWS", 10)

    def _db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    limiter.reset()
    export_slots._reset_for_tests()
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    limiter.reset()


async def _ask(path: str, query: str, *, leave_after: int | None = None) -> list[dict]:
    """The app's own answer, message by message (a client would hide how it ended). ``leave_after``: the reader is gone after that many body messages."""
    from src.api.main import app

    got: list[dict] = []
    gone = asyncio.Event()
    asked = False

    async def receive() -> dict:
        nonlocal asked
        if not asked:
            asked = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        got.append(message)
        if leave_after is not None and sum(m["type"] == "http.response.body" for m in got) >= leave_after:
            gone.set()
            await asyncio.sleep(0.05)

    await app({"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "GET", "scheme": "http",
               "path": path, "raw_path": path.encode(), "query_string": query.encode(), "root_path": "", "headers": [(b"host", b"testserver")],
               "client": ("127.0.0.1", 1), "server": ("testserver", 80), "state": {}}, receive, send)
    return got


def _wait_for_the_slot() -> None:
    import time

    end = time.monotonic() + 10
    while export_slots.held(export_slots.ARTICLES):
        assert time.monotonic() < end, "the slot is still held"
        time.sleep(0.02)


# -- the file is the one it was ---------------------------------------------------------------------------------------


def test_the_file_holds_every_article_once_in_order_whatever_the_piece(client, monkeypatch):
    def ask() -> tuple[list[list[str]], dict]:
        rows = list(csv.reader(io.StringIO(client.get("/api/articles/export").content.decode("utf-8"), newline="")))
        body = client.get("/api/articles/export", params={"format": "json"}).json()
        return rows, {k: v for k, v in body.items() if k != "generated_at"}

    in_tens = ask()
    monkeypatch.setattr(article_export, "PIECE_ROWS", 10_000)
    assert ask() == in_tens
    rows, body = in_tens
    assert [int(r[0]) for r in rows[1:]] == list(range(N, 0, -1)) and rows[0][:3] == ["ID", "Title", "URL"]
    assert rows[1][1] == f"'=news {N - 1} é" and rows[1][7] == "the harbour, \"quoted\"\nand a second line" and rows[1][-1] == str(N)
    assert body["count"] == N == len(body["articles"]) and [a["id"] for a in body["articles"]] == list(range(N, 0, -1))
    assert {"export_schema", "kind", "app_version", "query", "count", "articles", "ordering"} == set(body)


def test_an_export_with_no_article_is_still_a_whole_file(client):
    r = client.get("/api/articles/export", params={"language": "fr"})
    assert r.status_code == 200 and len(r.text.splitlines()) == 1 and r.text.startswith("ID,Title,")
    body = client.get("/api/articles/export", params={"language": "fr", "format": "json"}).json()
    assert body["articles"] == [] and body["count"] == 0


def test_a_chosen_set_keeps_its_order_and_its_repeats_across_pieces(client, monkeypatch):
    monkeypatch.setattr(article_export, "PIECE_ROWS", 3)
    asked = [5, 2, 5, 9, 2, 1, 700]
    body = client.get("/api/articles/export", params={"ids": ",".join(map(str, asked)), "format": "json"}).json()
    assert [a["id"] for a in body["articles"]] == [5, 2, 5, 9, 2, 1] and body["count"] == 6


def test_an_article_deleted_while_the_file_is_made_is_in_neither_the_rows_nor_the_count(client, factory, monkeypatch):
    import src.api.main as m

    real, calls = m._load_articles_in_order, []

    def load(session, ids):
        calls.append(ids)
        if len(calls) == 2:
            with factory() as s:
                s.query(Article).filter(Article.id == ids[0]).delete()
                s.commit()
        return real(session, ids)

    monkeypatch.setattr(m, "_load_articles_in_order", load)
    body = client.get("/api/articles/export", params={"format": "json"}).json()
    assert body["count"] == N - 1 == len(body["articles"])
    assert [len(c) for c in calls] == [10, 10, 5]  # never more than a piece


# -- and it is never held whole ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_the_memory_an_export_takes_follows_the_piece_and_not_the_library(factory, monkeypatch, fmt):
    import src.api.main as m

    size, n = 200_000, 200
    _fill(factory, n, content="x" * size)  # 40 MB of text
    monkeypatch.setattr(article_export, "PIECE_ROWS", 5)  # 1 MB of it
    with factory() as s:
        ids = article_export.compact(i for (i,) in s.query(Article.id))
        s.expunge_all()
        rows = article_export.rows_in_pieces(s, ids, {}, m._load_articles_in_order, lambda: None)
        pieces = (article_export.csv_pieces(rows, ["ID", "Content"], lambda a: [a.id, a.content]) if fmt == "csv"
                  else article_export.json_pieces(rows, {"kind": "articles"}, lambda a: {"id": a.id, "content": a.content}, {}))
        tracemalloc.start()
        try:
            sent = sum(len(p) for p in pieces)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert sent > n * size
    assert peak < 12_000_000, f"{peak / 1e6:.0f} MB for a file of {sent / 1e6:.0f} MB"


def test_a_browse_export_asks_for_ids_and_not_for_rows(factory):
    """The list of what goes in the file is ids alone, eight bytes each: no article is read to make it."""
    from sqlalchemy import event

    import src.api.main as m

    _fill(factory, 3)
    said: list[str] = []
    with factory() as s:
        event.listen(s.get_bind(), "before_cursor_execute", lambda _c, _cur, sql, *_a: said.append(sql))
        got, total = m._query_articles(s, query=None, source=None, start_date=None, end_date=None, language=None, tags=None, limit=None, offset=0, ids_only=True)
    assert list(got) == [3, 2, 1] and total == 3 and got.itemsize == 8
    # (a count over the whole row selects none of its columns: SQLite counts the rows)
    assert said and [sql for sql in said if "articles.content" in sql and not sql.startswith("SELECT count(")] == []


# -- one that cannot be finished ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_a_failure_part_way_never_ends_the_file(client, monkeypatch, caplog, fmt):
    import src.api.main as m

    real, calls = m._load_articles_in_order, []

    def load(session, ids):
        calls.append(ids)
        if len(calls) == 2:
            raise RuntimeError("the disk went away")
        return real(session, ids)

    monkeypatch.setattr(m, "_load_articles_in_order", load)
    got = asyncio.run(_ask("/api/articles/export", f"format={fmt}"))
    assert got[0]["status"] == 200 and len(got) > 1
    assert all(m.get("more_body") for m in got[1:]), "the answer ended as if the file were whole"
    assert "the disk went away" in caplog.text
    _wait_for_the_slot()
    assert client.get("/api/articles/export").status_code == 200  # the slot and the connection came back


def test_a_failure_before_the_first_piece_is_an_error_with_its_status(client, monkeypatch):
    from fastapi import HTTPException

    import src.api.main as m

    def load(_session, _ids):
        raise HTTPException(status_code=503, detail=article_export.PART_NOT_READ)

    with monkeypatch.context() as mp:
        mp.setattr(m, "_load_articles_in_order", load)
        r = client.get("/api/articles/export")
        assert r.status_code == 503 and r.json()["detail"] == article_export.PART_NOT_READ
    assert not export_slots.held(export_slots.ARTICLES)
    assert client.get("/api/articles/export").status_code == 200


def test_a_part_of_the_library_that_cannot_be_read_ends_the_export(factory, monkeypatch):
    """Its articles were listed a moment ago: a file without them would look whole."""
    from fastapi import HTTPException

    from src.database import segment_search as ss

    def make(where: dict[int, int]) -> list:
        with factory() as s:
            return [a for some in article_export.rows_in_pieces(s, [1, 2], where, lambda _s, _i: [], lambda: None) for a in some]

    assert make({}) == []
    monkeypatch.setattr(ss, "active", lambda: None)
    with pytest.raises(HTTPException) as err:
        make({2: 1})
    assert err.value.status_code == 503
    monkeypatch.setattr(ss, "active", lambda: object())
    monkeypatch.setattr(ss, "load_rows", lambda *_a, **_k: ({}, [1]))
    with pytest.raises(HTTPException):
        make({2: 1})


def test_a_reader_who_leaves_ends_the_export_and_frees_its_slot(client, monkeypatch, caplog):
    import src.api.main as m

    real, calls = m._load_articles_in_order, []
    monkeypatch.setattr(article_export, "PIECE_ROWS", 1)
    monkeypatch.setattr(m, "_load_articles_in_order", lambda s, ids: calls.append(ids) or real(s, ids))
    got = asyncio.run(_ask("/api/articles/export", "", leave_after=2))
    _wait_for_the_slot()
    assert got[0]["status"] == 200 and len(calls) < N
    assert "article export cut" not in caplog.text  # nobody is there: not an error of the app


def test_the_maker_keeps_the_slot_until_it_has_stopped():
    slot = export_slots.claim(export_slots.ARTICLES)
    try:
        let_go = slot.hold()
        seen: list[bool] = []

        def pieces():
            try:
                yield b"a"
                yield b"b"
            finally:
                seen.append(export_slots.held(export_slots.ARTICLES))

        answer = export_slots.MadeInPieces(pieces(), export_slots.Reader(), let_go, media_type="text/csv")
        slot.release()
        assert export_slots.held(export_slots.ARTICLES)
        assert list(answer._maker) == [b"a", b"b"]
        assert seen == [True] and not export_slots.held(export_slots.ARTICLES)
    finally:
        export_slots._reset_for_tests()


# -- the page is told before it starts the download (row 1494) -----------------------------------------------------------


def test_the_page_can_ask_whether_an_export_would_be_made(client):
    assert client.get("/api/articles/export/ready").status_code == 204
    assert client.get("/api/articles/export/ready", params={"query": "(harbour"}).status_code == 400
    slot = export_slots.claim(export_slots.ARTICLES)
    try:
        assert client.get("/api/articles/export/ready").status_code == 429
    finally:
        slot.release()
    assert client.get("/api/articles/export/ready").status_code == 204  # asking keeps nothing


def test_the_page_asks_first_and_leaves_the_file_to_the_browser():
    body = function_body((ROOT / "src/static/app-analysis.js").read_text(encoding="utf-8"), "exportResults")
    assert body.index("/api/articles/export/ready") < body.index('a.href = "/api/articles/export?"')
    assert "window.open" not in body and ".blob()" not in body  # a file larger than the memory is never read into the page


# -- the citation graph (row 1485) ----------------------------------------------------------------------------------------


def _graph_as_it_was(db, *, min_citations: int, max_nodes: int) -> dict:
    """The graph from every pair at once, as the export made it before row 1485 (equal counts now by name)."""
    by_domain: dict[str, set[int]] = defaultdict(set)
    for url, aid in db.query(ArticleLink.normalized_url, ArticleLink.article_id).distinct():
        if d := registrable_domain(url):
            by_domain[d].add(aid)
    domains = {d: ids for d, ids in by_domain.items() if len(ids) >= min_citations}
    keep = sorted(domains, key=lambda d: (-len(domains[d]), d))[:max_nodes]
    ids = sorted({a for d in keep for a in domains[d]})[:max_nodes]
    return {"domains": keep, "articles": ids, "edges": [(a, d) for d in keep for a in sorted(domains[d]) if a in set(ids)]}


@pytest.mark.parametrize(("min_citations", "max_nodes"), [(1, 2000), (2, 2000), (1, 7), (3, 4), (99, 10)])
def test_the_citation_graph_is_the_one_it_was(factory, min_citations, max_nodes):
    _fill(factory, 40)
    rng = random.Random(7)
    with factory() as s:
        for _ in range(400):
            url = f"https://{rng.choice(['www.', ''])}site{int(rng.expovariate(0.15))}.example/{rng.randrange(5)}"
            s.add(ArticleLink(article_id=rng.randint(1, 40), url=url, normalized_url=rng.choice([url, "", "https://"]) if rng.random() < 0.05 else url))
        s.commit()
        want = _graph_as_it_was(s, min_citations=min_citations, max_nodes=max_nodes)
        got = link_analysis._citation_graph_compute(s, min_citations=min_citations, max_nodes=max_nodes)
    assert [n["label"] for n in got["nodes"] if n["kind"] == "domain"] == want["domains"]
    assert [n["id"] for n in got["nodes"] if n["kind"] == "article"] == [f"a:{a}" for a in want["articles"]]
    assert [(e["source"], e["target"]) for e in got["edges"]] == [(f"a:{a}", f"d:{d}") for a, d in want["edges"]]


def test_the_citation_graph_never_holds_every_link(factory):
    _fill(factory, 400)
    with factory() as s:
        s.bulk_insert_mappings(ArticleLink, [
            {"article_id": 1 + i % 400, "url": f"https://site{i % 50}.example/{i:0200d}", "normalized_url": f"https://site{i % 50}.example/{i:0200d}"}
            for i in range(40_000)])
        s.commit()
    with factory() as s:
        s.query(Article.id).count()
        tracemalloc.start()
        try:
            got = link_analysis._citation_graph_compute(s, max_nodes=20)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert len(got["nodes"]) == 40 and got["edges"]
    assert peak < 6_000_000, f"{peak / 1e6:.1f} MB"  # every pair at once took over 12 MB here


def test_the_export_says_the_same_number_in_both_forms(client):
    assert json.loads(client.get("/api/articles/export", params={"format": "json"}).content)["count"] == int(client.get("/api/articles/export").headers["X-OO-Matches-Total"])


def test_a_domain_is_read_once_per_site_and_is_the_same_as_read_from_the_whole_address():
    from src.api import link_analysis

    addresses = ["https://www.Port.example/a?b#c", "https://port.example:8080/x", "http://u:p@port.example", "//port.example/a", "port.example/a", "", "https://", "http:///x",
                 "https://port.example.?q", "ftp://port.example/a", " https://port.example/a ", "https://port.example\\a/b", "mailto:a@port.example", "https://port.example/http://other.example/"]
    assert [link_analysis._cited_domain(a) for a in addresses] == [link_analysis.registrable_domain(a) for a in addresses]
    link_analysis._domain_of.cache_clear()
    assert {link_analysis._cited_domain(f"https://port.example/{i}") for i in range(50)} == {"port.example"}
    assert link_analysis._domain_of.cache_info().misses == 1
