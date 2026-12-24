"""Row 1137 (R1080): a CSV export says on every row whether the search cap applied and, when it could be counted, the exact
number of matches, and a capped file says so in its name, so the file alone tells how much it holds of what matched (the
headers that said it are lost by a browser download). The file stays standard CSV: two columns after every earlier one."""

from __future__ import annotations

import csv
import io

import pytest
from sqlalchemy.orm import sessionmaker

from src.utils.url_utils import generate_content_hash
from tests._app_engine import app_sqlite_engine


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import src.api.main as m
    from src.api.main import app, get_db, limiter
    from src.config import kv_store
    from src.database import fts
    from src.database.country_form import stamp_new_store
    from src.database.fts import ensure_fts
    from src.database.models import Article, Base, Source

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 's.db'}")
    kv_store.kv_invalidate()
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    stamp_new_store(engine, had_tables=False)
    ensure_fts(engine)
    TS = sessionmaker(bind=engine, future=True)
    with TS() as s:
        src = Source(name="Port", domain="port.example", rss_url="https://port.example/feed", language="en", enabled=True)
        s.add(src)
        s.flush()
        for i in range(7):
            s.add(Article(source_id=src.id, title=f"harbour news {i}", content="harbour " * (i + 1), url=f"https://port.example/{i}", canonical_url=f"https://port.example/{i}",
                          hash=generate_content_hash("harbour " * (i + 1)), language="en"))
        s.add(Article(source_id=src.id, title="weather", content="rain", url="https://port.example/w", canonical_url="https://port.example/w", hash=generate_content_hash("rain"), language="en"))
        s.commit()
    monkeypatch.setattr(m, "_MAX_FTS_CANDIDATES", 3)
    monkeypatch.setattr(fts, "_MAX_CANDIDATES", 3)

    def _db():
        db = TS()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    limiter.reset()
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    limiter.reset()
    kv_store.kv_invalidate()
    engine.dispose()


def _rows(r) -> list[list[str]]:
    assert r.status_code == 200, r.text
    return list(csv.reader(io.StringIO(r.text)))


def test_a_capped_csv_says_so_on_every_row_with_the_exact_total_and_in_its_name(client):
    r = client.get("/api/articles/export", params={"query": "harbour", "format": "csv"})
    rows = _rows(r)
    assert rows[0][-3:] == ["Cap Applied", "Matches Total", "Hash Note"]
    assert len(rows) - 1 == 3  # the cap: the most relevant three
    assert {(row[-3], row[-2]) for row in rows[1:]} == {("true", "7")}  # all seven counted, uncapped
    assert "articles-capped.csv" in r.headers["Content-Disposition"]


def test_an_uncapped_csv_says_the_cap_did_not_apply_and_holds_every_match(client):
    r = client.get("/api/articles/export", params={"query": "weather", "format": "csv"})
    rows = _rows(r)
    assert [(row[-3], row[-2]) for row in rows[1:]] == [("false", "1")]
    assert "filename=articles.csv" in r.headers["Content-Disposition"]


def test_a_capped_csv_whose_count_cannot_be_made_leaves_the_total_empty(client, monkeypatch):
    import src.api.main as m

    monkeypatch.setattr(m, "_export_exact_total", lambda db, **kw: None)
    r = client.get("/api/articles/export", params={"query": "harbour", "format": "csv"})
    assert {(row[-3], row[-2]) for row in _rows(r)[1:]} == {("true", "")}  # never a guess
    assert (r.headers["X-OO-Cap-Applied"], r.headers["X-OO-Matches-Total"]) == ("true", "")  # row 1259: empty, like the column


def test_the_exact_count_gives_up_quietly_on_a_deadline(client, monkeypatch):
    import src.api.main as m
    from src.database.maintenance import StatementTimeout

    def slow(*_a, **kw):
        if kw.get("count_all"):
            raise StatementTimeout("past the deadline")
        return real(*_a, **kw)

    real = m._query_articles
    monkeypatch.setattr(m, "_query_articles", slow)
    rows = _rows(client.get("/api/articles/export", params={"query": "harbour", "format": "csv"}))
    assert {(row[-3], row[-2]) for row in rows[1:]} == {("true", "")}


def test_an_id_set_past_the_bound_says_the_cap_applied_and_states_no_total(client):
    ids = ",".join(str(i) for i in range(1, 1201))  # more than the export's bound of 1000
    r = client.get("/api/articles/export", params={"ids": ids, "format": "csv"})
    rows = _rows(r)
    assert rows[1:] and {(row[-3], row[-2]) for row in rows[1:]} == {("true", "")}
    assert "articles-capped.csv" in r.headers["Content-Disposition"]
    assert (r.headers["X-OO-Cap-Applied"], r.headers["X-OO-Matches-Total"]) == ("true", "")  # row 1259
    rows = _rows(client.get("/api/articles/export", params={"ids": "1,2,2,3", "format": "csv"}))
    # The same parse and cut as /api/articles: a repeated id stays, so the file holds the rows the list showed; the
    # total counts articles, so the repeat counts once.
    assert [(row[0], row[-3], row[-2]) for row in rows[1:]] == [("1", "false", "3"), ("2", "false", "3"), ("2", "false", "3"), ("3", "false", "3")]
    # 1,001 entries are cut like the list cuts them; when every entry past the bound repeats one already in, nothing of
    # the set is missing, so no cap applied.
    r = client.get("/api/articles/export", params={"ids": ",".join(["1"] * 1001), "format": "csv"})
    rows = _rows(r)
    assert len(rows) - 1 == 1000 and {(row[-3], row[-2]) for row in rows[1:]} == {("false", "1")}
    assert "filename=articles.csv" in r.headers["Content-Disposition"]


@pytest.mark.parametrize("where", ["open", "closed", "missed"])
def test_segment_files_leave_the_total_empty_without_claiming_a_cap(client, monkeypatch, where):
    """A segment file this path does not read (a set open, closed with files, or appearing during the read) means the file
    may miss articles: no cap applied, but the total is not stated either."""
    from src.analytics import corpus_files as cf
    from src.database import segment_search as ss

    if where == "open":
        monkeypatch.setattr(ss, "active", lambda: object())
    elif where == "closed":
        monkeypatch.setattr(cf, "segments_closed_with_files", lambda: True)
    else:
        monkeypatch.setattr(cf, "read_missed_segments", lambda before: True)
    rows = _rows(client.get("/api/articles/export", params={"ids": "1,2", "format": "csv"}))
    assert {(row[-3], row[-2]) for row in rows[1:]} == {("false", "")}
    if where == "missed":  # the uncapped search path checks the same thing
        rows = _rows(client.get("/api/articles/export", params={"query": "weather", "format": "csv"}))
        assert [(row[-3], row[-2]) for row in rows[1:]] == [("false", "")]


def test_a_capped_json_export_does_not_wait_for_a_count_it_does_not_carry(client, monkeypatch):
    import src.api.main as m

    calls: list[dict] = []
    monkeypatch.setattr(m, "_export_exact_total", lambda db, **kw: calls.append(kw) or 7)
    r = client.get("/api/articles/export", params={"query": "harbour", "format": "json"})
    assert r.status_code == 200, r.text
    assert calls == []
    client.get("/api/articles/export", params={"query": "harbour", "format": "csv"})
    assert len(calls) == 1


def test_a_store_refusal_during_the_count_is_raised_not_hidden(client, monkeypatch):
    """Only the deadline, the memory guard and an uncounted file leave the column empty; any other error reaches its own
    path (an erased data folder, a store switch, a damaged file), as on /api/articles/count."""
    import src.api.main as m

    class Boom(RuntimeError):
        pass

    real = m._query_articles

    def failing(*a, **kw):
        if kw.get("count_all"):
            raise Boom("store gone")
        return real(*a, **kw)

    monkeypatch.setattr(m, "_query_articles", failing)
    with pytest.raises(Boom):
        client.get("/api/articles/export", params={"query": "harbour", "format": "csv"})


def test_rows_stay_loaded_after_a_count_that_gives_up(client, monkeypatch):
    """A count that gives up rolls nothing back: the loaded rows are written as they are, not read again one by one."""
    from sqlalchemy import event

    import src.api.main as m
    from src.database.maintenance import StatementTimeout

    real = m._query_articles
    statements: list[str] = []
    binds: list = []

    def listener(*ev):
        statements.append(ev[2])

    def counting(db, *a, **kw):
        if kw.get("count_all"):
            binds.append(db.get_bind())
            event.listen(binds[-1], "before_cursor_execute", listener)
            raise StatementTimeout("past the deadline")
        return real(db, *a, **kw)

    monkeypatch.setattr(m, "_query_articles", counting)
    try:
        rows = _rows(client.get("/api/articles/export", params={"query": "harbour", "format": "csv"}))
    finally:
        for bind in binds:
            event.remove(bind, "before_cursor_execute", listener)
    assert len(rows) - 1 == 3
    assert not [q for q in statements if "FROM articles" in q and "WHERE articles.id =" in q], statements


def test_a_capped_search_is_never_called_whole_from_its_count(client, monkeypatch):
    """The count is a later read than the rows, so an equal number need not be the same articles: a capped search stays
    capped whatever the count says, and its headers and rows agree."""
    import src.api.main as m

    monkeypatch.setattr(m, "_export_exact_total", lambda db, **kw: 3)  # as many as the rows the cap keeps
    r = client.get("/api/articles/export", params={"query": "harbour", "format": "csv"})
    rows = _rows(r)
    assert len(rows) - 1 == 3 and {(row[-3], row[-2]) for row in rows[1:]} == {("true", "3")}
    assert "articles-capped.csv" in r.headers["Content-Disposition"] and r.headers.get("X-OO-Candidate-Cap")


def test_the_count_gets_the_exports_own_filters(client, monkeypatch):
    import src.api.main as m

    real = m._query_articles
    seen: list[dict] = []

    def spy(*a, **kw):
        if kw.get("count_all"):
            seen.append(kw)
        return real(*a, **kw)

    monkeypatch.setattr(m, "_query_articles", spy)
    params = {"query": "harbour", "format": "csv", "source": "Port", "language": "en", "start_date": "2000-01-01",
              "end_date": "2100-01-01"}
    client.get("/api/articles/export", params=params)
    client.get("/api/articles/export", params={"query": "harbour", "format": "csv"})
    assert len(seen) == 2  # every row passes these filters, so the filtered export reaches the cap and counts too
    kw = seen[0]
    for k in ("source", "language"):
        assert kw[k] == params[k], k
    assert str(kw["start_date"])[:10] == "2000-01-01" and str(kw["end_date"])[:10] == "2100-01-01"
    assert seen[1]["language"] is None


def test_every_way_an_article_is_shown_says_when_its_hash_is_not_its_texts(client):
    """Row 1313: the CSV and JSON exports and the reader page, for one article whose recorded hash belongs to another text."""
    from src.api.main import app, get_db
    from src.database.models import Article
    from src.utils.article_hash import MISMATCH_NOTE

    gen = app.dependency_overrides[get_db]()
    db = next(gen)
    art = db.query(Article).filter_by(title="weather").one()
    article_id = art.id
    reader = "/api/articles/%d/view" % article_id
    clean = client.get(reader).text
    art.hash = generate_content_hash("another text")
    db.commit()
    rows = _rows(client.get("/api/articles/export?format=csv&query=rain"))
    assert rows[0][-1] == "Hash Note" and rows[1][-1] == MISMATCH_NOTE
    assert MISMATCH_NOTE in client.get("/api/articles/export?format=json&query=rain").text
    shown = client.get(reader).text
    assert "not a hash of" in shown.lower() and "not a hash of" not in clean.lower()
    gen.close()


def test_a_capped_csv_that_a_filter_left_empty_still_says_capped(client):
    """Row 1259: the search reached its cap and a filter left none of the capped candidates. The file has no row to carry
    the columns, so its name and the response say it: capped, with the exact total (none match the filter)."""
    r = client.get("/api/articles/export", params={"query": "harbour", "language": "fr", "format": "csv"})
    rows = _rows(r)
    assert rows == [rows[0]] and rows[0][-3:-1] == ["Cap Applied", "Matches Total"]  # the header only
    assert "articles-capped.csv" in r.headers["Content-Disposition"]
    assert r.headers["X-OO-Cap-Applied"] == "true"
    assert r.headers["X-OO-Matches-Total"] == "0"  # counted: none of the matches is in French
    assert r.headers.get("X-OO-Candidate-Cap") == "3"


def test_every_csv_response_carries_the_columns_values(client):
    """The same two values on every CSV response, capped or not, so the headers never disagree with the rows."""
    for params, want in (({"query": "harbour"}, ("true", "7")), ({"query": "weather"}, ("false", "1"))):
        r = client.get("/api/articles/export", params={**params, "format": "csv"})
        rows = _rows(r)
        assert (r.headers["X-OO-Cap-Applied"], r.headers["X-OO-Matches-Total"]) == want
        assert {(row[-3], row[-2]) for row in rows[1:]} == {want}
