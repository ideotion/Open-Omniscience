"""Row 1137 (R1080): a CSV export says on every row whether the search cap applied and, when it could be counted, the exact
number of matches, and a capped file says so in its name, so the file alone tells how much it holds of what matched (the
headers that said it are lost by a browser download). The file stays standard CSV: two columns after every earlier one."""

from __future__ import annotations

import csv
import io

import pytest
from sqlalchemy.orm import sessionmaker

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
                          hash=f"h{i:04d}", language="en"))
        s.add(Article(source_id=src.id, title="weather", content="rain", url="https://port.example/w", canonical_url="https://port.example/w", hash="hw", language="en"))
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
    assert rows[0][-2:] == ["Cap Applied", "Matches Total"]
    assert len(rows) - 1 == 3  # the cap: the most relevant three
    assert {(row[-2], row[-1]) for row in rows[1:]} == {("true", "7")}  # all seven counted, uncapped
    assert "articles-capped.csv" in r.headers["Content-Disposition"]


def test_an_uncapped_csv_says_the_cap_did_not_apply_and_holds_every_match(client):
    r = client.get("/api/articles/export", params={"query": "weather", "format": "csv"})
    rows = _rows(r)
    assert [(row[-2], row[-1]) for row in rows[1:]] == [("false", "1")]
    assert "filename=articles.csv" in r.headers["Content-Disposition"]


def test_a_capped_csv_whose_count_cannot_be_made_leaves_the_total_empty(client, monkeypatch):
    import src.api.main as m

    monkeypatch.setattr(m, "_export_exact_total", lambda db, **kw: None)
    rows = _rows(client.get("/api/articles/export", params={"query": "harbour", "format": "csv"}))
    assert {(row[-2], row[-1]) for row in rows[1:]} == {("true", "")}  # never a guess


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
    assert {(row[-2], row[-1]) for row in rows[1:]} == {("true", "")}


def test_an_id_set_past_the_bound_says_the_cap_applied_and_states_no_total(client, monkeypatch):

    ids = ",".join(str(i) for i in range(1, 1201))  # more than the export's bound of 1000
    r = client.get("/api/articles/export", params={"ids": ids, "format": "csv"})
    rows = _rows(r)
    assert rows[1:] and {(row[-2], row[-1]) for row in rows[1:]} == {("true", "")}
    assert "articles-capped.csv" in r.headers["Content-Disposition"]
    rows = _rows(client.get("/api/articles/export", params={"ids": "1,2,2,3", "format": "csv"}))
    assert {(row[-2], row[-1]) for row in rows[1:]} == {("false", "3")}  # the set asked for, whole (a repeat counted once)


def test_rows_stay_loaded_after_a_count_that_gives_up(client, monkeypatch):
    """A count that gives up rolls nothing back: the loaded rows are written as they are, not read again one by one."""
    from sqlalchemy import event

    import src.api.main as m
    from src.database.maintenance import StatementTimeout

    real = m._query_articles
    statements: list[str] = []

    def counting(db, *a, **kw):
        if kw.get("count_all"):
            event.listen(db.get_bind(), "before_cursor_execute", lambda *ev: statements.append(ev[2]))
            raise StatementTimeout("past the deadline")
        return real(db, *a, **kw)

    monkeypatch.setattr(m, "_query_articles", counting)
    rows = _rows(client.get("/api/articles/export", params={"query": "harbour", "format": "csv"}))
    assert len(rows) - 1 == 3
    assert not [q for q in statements if "FROM articles" in q and "WHERE articles.id =" in q], statements
