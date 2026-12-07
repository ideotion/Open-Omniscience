"""Row 814: three law-lane defects field data showed, each pinned with the legitimate case that must survive.

(a) A document that holds no text (every fetch refused, or no usable text) credited its country as "tracked here".
(b) A portal's dated status line ("... up to date ... on or before 23 November 2026.") changed the hash on every poll, so
    an unamended act gained a "revision" a day. A real amendment must still be one, banner and all.
(c) Six shipped documents stated no country, so their country stayed off the floor.

All offline: synthetic pages through a stub fetcher, crafted floors, the committed catalogue.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

pytest.importorskip("bs4", reason="the HTML reading runs through bs4")

from src.database.models import Base, LawDocument, LawRevision  # noqa: E402
from src.ingest import FetchResult  # noqa: E402
from src.law.coverage import (  # noqa: E402
    FLOOR_TRACKED,
    FLOOR_UNVERIFIED,
    FLOOR_VERIFIED_UNTRACKED,
    floor_report,
    world_report,
)
from src.law.track import track_document  # noqa: E402
from tests._app_engine import app_sqlite_engine  # noqa: E402

# --- (a) a document holding no text credits no country -----------------------------------------------------------------


def _floor(*ccs):
    return {
        "as_of": "2026-01-01",
        "verification_status": "drafted for a test",
        "languages": {"xx": {"name": "xx", "source": "test", "countries": [{"cc": c, "basis": "official"} for c in ccs]}},
        "countries": sorted(ccs),
        "invalid": [],
        "contested": [],
    }


def _doc(jurisdiction, country, *, text="Article 1. Text of the law.", category="legislation", language=None):
    return SimpleNamespace(jurisdiction=jurisdiction, country=country, language=language, category=category,
                           baseline_text=text)


def _states(report):
    return {cc: st for st, ccs in report["by_state"].items() for cc in (ccs or [])}


def test_a_document_that_holds_no_text_does_not_make_its_country_tracked():
    catalog = {"sources": [{"domain": "aa.example", "country": "aa", "source_type": "legal",
                            "verification": {"status": "fetched"}},
                           {"domain": "bb.example", "country": "bb", "source_type": "legal"}]}
    rep = floor_report([_doc("aa", "aa", text=None), _doc("bb", "bb", text=None)], catalog, _floor("aa", "bb"))
    assert _states(rep) == {"aa": FLOOR_VERIFIED_UNTRACKED, "bb": FLOOR_UNVERIFIED}
    assert rep["documents_without_text"] == {"aa": 1, "bb": 1}
    assert rep["unplaced_documents"] == {}
    assert rep["languages"][0]["documents"] == 0


def test_a_country_with_one_held_document_stays_tracked_beside_an_empty_one():
    rep = floor_report([_doc("aa", "aa", text=None), _doc("aa", "aa")], {"sources": []}, _floor("aa"))
    assert _states(rep) == {"aa": FLOOR_TRACKED}
    assert rep["documents_without_text"] == {"aa": 1}


def test_a_short_held_text_still_counts():
    """Holding text is the test, not its length: a short act or a brief schedule is still held."""
    rep = floor_report([_doc("aa", "aa", text="Art. 1")], {"sources": []}, _floor("aa"))
    assert _states(rep) == {"aa": FLOOR_TRACKED}
    assert rep["documents_without_text"] == {}


def test_a_non_law_document_without_text_stays_in_its_own_count():
    rep = floor_report([_doc("aa", "aa", text=None, category="ip")], {"sources": []}, _floor("aa"))
    assert rep["non_law_documents"] == {"ip": 1} and rep["documents_without_text"] == {}


def test_the_world_block_reads_held_text_the_same_way():
    catalog = {"sources": [{"domain": "zz.example", "country": "zw", "source_type": "legal"}]}
    rep = world_report([_doc("zw", "zw", text=None)], catalog, _floor("aa"))
    assert "zw" in rep["by_state"][FLOOR_UNVERIFIED] and "zw" not in rep["by_state"][FLOOR_TRACKED]
    rep = world_report([_doc("zw", "zw")], catalog, _floor("aa"))
    assert "zw" in rep["by_state"][FLOOR_TRACKED]


# --- (b) a dated status line is not a revision --------------------------------------------------------------------------

_SECTIONS = "".join(
    f"<p>Section {i}. Every person shall have the right to respect for private and family life, item {i}.</p>"
    for i in range(1, 25)
)


def _page(date: str, body: str = _SECTIONS, *, rest: str = "There are changes that may be brought into force at a future date.") -> str:
    return (
        "<html><head><title>Act</title></head><body><main>"
        f"<p>Example Act 1998 is up to date with all changes known to be in force on or before {date}. {rest}</p>"
        f"{body}</main></body></html>"
    )


def _page_with_lone_date(date: str, *, bom: bool, body: str = _SECTIONS) -> str:
    mark = "﻿" if bom else ""
    return f"<html><body><main><p>Current to</p><p>{mark}{date}</p>{body}</main></body></html>"


class StubFetcher:
    def __init__(self, page: str):
        self.page = page

    def fetch(self, url: str, *, require_html: bool = True, **_kw) -> FetchResult:
        return FetchResult(requested_url=url, final_url=url, status_code=200, content=self.page,
                           content_type="text/html", fetched_at=datetime.now(UTC))


@pytest.fixture()
def db():
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, future=True)()


def _tracked(db) -> LawDocument:
    d = LawDocument(jurisdiction="uk", title="Example Act 1998", url="https://law.test/act", watched=True)
    db.add(d)
    db.commit()
    return d


def _revisions(db, doc) -> int:
    return db.query(LawRevision).filter_by(document_id=doc.id).count()


def test_a_status_line_date_that_moves_daily_and_back_records_no_revision(db):
    doc = _tracked(db)
    assert track_document(db, StubFetcher(_page("21 November 2026")), doc)["status"] == "baseline"
    stored = doc.latest_text
    for date in ("22 November 2026", "23 November 2026", "22 November 2026", "21 November 2026"):
        res = track_document(db, StubFetcher(_page(date)), doc)
        assert res["status"] == "unchanged", (date, res)
    assert _revisions(db, doc) == 1, "the baseline only"
    assert doc.latest_text == stored and doc.last_status == "unchanged"


def test_a_real_amendment_on_the_same_day_as_a_new_banner_date_is_a_revision(db):
    doc = _tracked(db)
    track_document(db, StubFetcher(_page("21 November 2026")), doc)
    amended = _SECTIONS.replace("item 7.", "item 7, save where Parliament provides otherwise.")
    res = track_document(db, StubFetcher(_page("22 November 2026", amended)), doc)
    assert res["status"] == "changed" and _revisions(db, doc) == 2
    assert "save where Parliament provides otherwise" in doc.latest_text and "22 November 2026" in doc.latest_text


def test_a_one_word_amendment_with_an_unchanged_banner_is_a_revision(db):
    doc = _tracked(db)
    track_document(db, StubFetcher(_page("21 November 2026")), doc)
    res = track_document(db, StubFetcher(_page("21 November 2026", _SECTIONS.replace("item 3.", "item 3a."))), doc)
    assert res["status"] == "changed"


def test_a_change_in_the_rest_of_the_status_line_is_still_a_revision(db):
    """Only the date is furniture: the sentence beside it says whether changes are outstanding, which is not."""
    doc = _tracked(db)
    track_document(db, StubFetcher(_page("21 November 2026")), doc)
    page = _page("22 November 2026", rest="There are currently no known outstanding effects.")
    assert track_document(db, StubFetcher(page), doc)["status"] == "changed"


def test_a_non_month_word_in_the_date_place_is_a_revision(db):
    """Only a real date is furniture: any other word where the month stands is text that changed."""
    doc = _tracked(db)
    track_document(db, StubFetcher(_page("21 November 2026")), doc)
    assert track_document(db, StubFetcher(_page("21 Schedule 2026")), doc)["status"] == "changed"


def test_a_byte_order_mark_date_line_is_furniture(db):
    doc = _tracked(db)
    track_document(db, StubFetcher(_page_with_lone_date("2026-11-02", bom=True)), doc)
    res = track_document(db, StubFetcher(_page_with_lone_date("2026-11-26", bom=True)), doc)
    assert res["status"] == "unchanged" and _revisions(db, doc) == 1


def test_a_lone_date_line_without_the_mark_is_the_laws_own_and_stays_a_revision(db):
    """A schedule or an in-force line can be a bare date; a change there is a change in the law's text."""
    doc = _tracked(db)
    track_document(db, StubFetcher(_page_with_lone_date("2026-11-02", bom=False)), doc)
    res = track_document(db, StubFetcher(_page_with_lone_date("2026-11-26", bom=False)), doc)
    assert res["status"] == "changed" and _revisions(db, doc) == 2


def test_the_same_dates_inside_the_laws_own_sentences_are_not_furniture(db):
    """The status-line phrase is matched whole: a section that merely names a date changes like any other words."""
    doc = _tracked(db)
    body = "<p>Section 30. This Act comes into force on 1 January 2027.</p>" + _SECTIONS
    track_document(db, StubFetcher(_page("21 November 2026", body)), doc)
    res = track_document(db, StubFetcher(_page("21 November 2026", body.replace("1 January 2027", "1 March 2027"))), doc)
    assert res["status"] == "changed"


# --- (c) the shipped catalogue states a country for every registrable document -----------------------------------------


def test_every_registrable_document_states_a_country():
    from src.law.catalog import load_legal_catalog, registrable_documents

    docs = registrable_documents(load_legal_catalog())
    assert docs, "the shipped catalogue registers documents"
    missing = [(d["jurisdiction"], d.get("title")) for d in docs if not d.get("country")]
    assert missing == [], "a document that states no country credits none on the floor"
    assert {d["country"] for d in docs if d["jurisdiction"] == "tl"} == {"tl"}
