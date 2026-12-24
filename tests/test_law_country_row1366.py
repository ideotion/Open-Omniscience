"""Row 1366: a law added by its address is counted for the country the reader says it is from.

``POST /api/law/documents`` always accepted a ``country``; the add form never sent one, so every law added by hand was in the
coverage report's ``unplaced_documents`` and credited to no country. These tests hold: the form's payload credits the country, a
re-add fills a missing country and never replaces a stated one, the reader can state a country for a law stored without one, and
the three refusals of that route (unknown document, unplaceable code, a document the catalogue already states). No network.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.database.models import Base, LawDocument
from src.law import catalog as law_catalog
from src.law.coverage import _tracked_countries
from tests._app_engine import app_sqlite_engine


@pytest.fixture()
def store():
    engine = app_sqlite_engine(connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@pytest.fixture()
def api(store, monkeypatch):
    from fastapi import FastAPI

    import src.law.track as track
    from src.api.country_wire import CountryWireResponse
    from src.api.law import router
    from src.database.session import get_db

    monkeypatch.setattr(track, "track_document", lambda db, fetcher, doc: {"status": "stubbed"})
    app = FastAPI(default_response_class=CountryWireResponse)
    app.include_router(router)

    def _db():
        with store() as s:
            yield s

    app.dependency_overrides[get_db] = _db
    return TestClient(app)


def _add(api, **over):
    return api.post("/api/law/documents", json={
        "jurisdiction": "FRA", "country": "FRA", "language": "fr", "title": "Code civil",
        "url": "https://law.example/civil", "official_url": None, **over,
    })


def _held(store):
    with store() as s:
        return [(d.jurisdiction, d.country, d.language) for d in s.query(LawDocument).order_by(LawDocument.id)]


def _credited(store):
    """(countries credited, unplaced documents) as the coverage report counts them, once the text has been read."""
    with store() as s:
        docs = [SimpleNamespace(jurisdiction=d.jurisdiction, country=d.country, language=d.language, category=d.category,
                                baseline_text="x" * 500, latest_text="x" * 500) for d in s.query(LawDocument)]
    tracked, unplaced, _non_law, _langs = _tracked_countries(docs)
    return tracked, unplaced


def test_the_forms_payload_credits_the_country(api, store):
    assert _add(api).status_code == 200
    assert _held(store) == [("fr", "fr", "fr")]
    assert _credited(store) == ({"fr"}, {})


def test_without_the_country_the_same_law_is_credited_to_none(api, store):
    """The defect itself: what the form used to send."""
    assert _add(api, country=None).status_code == 200
    assert _credited(store) == (set(), {"fr": 1})


@pytest.mark.parametrize("code, kept", [("EUU", "eu"), ("INT", "int")])
def test_a_law_of_no_single_country_can_be_added(api, store, code, kept):
    assert _add(api, jurisdiction=code, country=code).status_code == 200
    assert _held(store) == [(kept, kept, "fr")]


def test_a_re_add_fills_what_is_missing_and_replaces_nothing(api, store):
    doc_id = _add(api, country=None, language=None).json()["id"]
    api.delete(f"/api/law/documents/{doc_id}")
    assert _add(api).status_code == 200
    assert _held(store) == [("fr", "fr", "fr")]
    api.delete(f"/api/law/documents/{doc_id}")
    assert _add(api, country="BEL", language="nl").status_code == 200
    assert _held(store) == [("fr", "fr", "fr")]  # stated already: a re-add is not a correction


def test_the_reader_states_the_country_of_a_law_stored_without_one(api, store):
    doc_id = _add(api, country=None).json()["id"]
    row = api.get("/api/law/documents").json()["documents"][0]
    assert (row["country"], row["country_editable"]) == (None, True)
    r = api.put(f"/api/law/documents/{doc_id}/country", json={"country": "FRA"})
    assert r.status_code == 200, r.text
    assert r.json()["country"] == "FRA"
    assert _credited(store) == ({"fr"}, {})


def test_a_wrong_pick_can_be_corrected(api, store):
    doc_id = _add(api, country="BEL").json()["id"]
    assert api.put(f"/api/law/documents/{doc_id}/country", json={"country": "FRA"}).status_code == 200
    assert _credited(store) == ({"fr"}, {})


@pytest.mark.parametrize("country", ["zz", "ZZZ", "Congo", "France"])
def test_a_code_nothing_can_place_is_refused_and_nothing_changes(api, store, country):
    """A name is refused too: ``Congo`` would silently become one of two countries."""
    doc_id = _add(api, country=None).json()["id"]
    assert api.put(f"/api/law/documents/{doc_id}/country", json={"country": country}).status_code == 422
    assert _held(store) == [("fr", None, "fr")]


def test_an_unknown_document_is_a_404(api):
    assert api.put("/api/law/documents/999/country", json={"country": "FRA"}).status_code == 404


def test_a_catalogue_documents_country_is_the_catalogues(api, store):
    """Under its current address and under one it used to have (the German rows moved to XML)."""
    shipped = law_catalog.catalogue_document_countries()
    german = [url for (juris, url), country in shipped.items() if juris == "de"]
    assert any(u.endswith("/xml.zip") for u in german) and any(u.endswith(".html") for u in german), german
    for url in german:
        with store() as s:
            doc = LawDocument(jurisdiction="de", title="x", url=url, category="legislation", country=None)
            s.add(doc)
            s.commit()
            doc_id = doc.id
        assert api.put(f"/api/law/documents/{doc_id}/country", json={"country": "FRA"}).status_code == 409
    assert not any(d["country_editable"] for d in api.get("/api/law/documents").json()["documents"])


def test_an_unreadable_catalogue_still_lists_the_laws(api, monkeypatch):
    _add(api)

    def broken(*a, **k):
        raise law_catalog.LawCatalogUnreadable("broken")

    monkeypatch.setattr(law_catalog, "load_legal_catalog", broken)
    assert len(api.get("/api/law/documents").json()["documents"]) == 1
