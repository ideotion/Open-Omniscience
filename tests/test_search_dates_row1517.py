"""A search date that is not one, or has no day after it, is refused (400) by every GET route that searches (row 1517)."""

from __future__ import annotations

import inspect

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from src.api import insights, link_analysis
from src.api import main as api_main
from src.database.fts import ensure_fts
from src.database.models import Base
from src.database.session import get_db
from tests._app_engine import app_sqlite_engine


_NEEDED = {"term": "harbour", "facet": "entity", "value": "x", "kind": "x"}


def _routes():
    """Every GET route of the search surfaces with a ``start_date`` and an ``end_date`` beside a ``query``."""
    out = []
    for router in (insights.router, link_analysis.router):
        for r in router.routes:
            args = inspect.signature(r.endpoint).parameters
            if "GET" in r.methods and {"query", "start_date", "end_date"} <= set(args):
                need = {p.alias: _NEEDED[p.alias] for p in r.dependant.query_params if p.field_info.is_required()}
                out.append((r.path, need))
    return [*out, ("/api/articles", {})]


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    path = tmp_path_factory.mktemp("d") / "c.db"
    engine = app_sqlite_engine(str(path), future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    make = sessionmaker(bind=engine, future=True)

    def _db():
        with make() as s:
            yield s

    api_main.app.dependency_overrides[get_db] = _db
    try:
        with TestClient(api_main.app, raise_server_exceptions=False) as c:
            yield c
    finally:
        api_main.app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def test_the_list_of_routes_is_not_empty():
    assert len(_routes()) >= 8


@pytest.mark.parametrize("query", [{}, {"query": "harbour"}])
@pytest.mark.parametrize("bad", [{"start_date": "junk"}, {"end_date": "2025-13-01"}, {"end_date": "9999-12-31"},
                                 {"collected_to": "9999-12-31"}])
@pytest.mark.parametrize("path,need", _routes(), ids=lambda v: v if isinstance(v, str) else "")
def test_a_bad_date_is_a_400(client, path, need, bad, query):
    url = path if path.startswith("/api/") else "/api/insights" + path
    r = client.get(url, params={**need, **query, **bad})
    assert r.status_code == 400, (url, r.status_code, r.text[:200])


@pytest.mark.parametrize("name", ["words_min", "words_max"])
def test_a_word_count_no_database_can_hold_is_a_400(client, name):
    r = client.get("/api/articles", params={name: str(10**30)})
    assert r.status_code == 400, (r.status_code, r.text[:200])
    assert client.get("/api/articles", params={name: "5"}).status_code == 200


def test_a_collection_date_in_the_short_iso_form_is_read(client):
    for value in ("20250601", "20250601T000000", "2025-06-01T10:00"):
        assert client.get("/api/articles", params={"collected_to": value, "query": "harbour"}).status_code == 200, value
