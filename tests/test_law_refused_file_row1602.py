"""Row 1602: a law file its reader refuses is reported as refused, with the reason, and nothing of it is stored as the law."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from src.api.law import _verdict_of
from src.database.models import Base, LawDocument, LawRevision
from src.ingest import FetchResult
from src.law import track as track_mod
from src.law.adapters.gii import first_element
from src.law.track import _document_text, page_text, track_document
from tests._app_engine import app_sqlite_engine

LAW = Path(__file__).parent / "fixtures" / "law"
CLML = (LAW / "example_act.clml.xml").read_text(encoding="utf-8")
MORE = CLML.replace("<P1para>", "<P1para><Text>" + "A person must keep a record of each thing measured. " * 12 + "</Text>", 1)
GII = (LAW / "gii" / "gg_excerpt.xml").read_text(encoding="utf-8")
URL = "https://laws.example/ukpga/2018/12/data.xml"


def _result(content, content_type="application/xml"):
    return FetchResult(requested_url=URL, final_url=URL, status_code=200, content=content, content_type=content_type,
                       fetched_at=datetime.now(UTC))


class _Fetcher:
    def __init__(self, content, content_type="application/xml"):
        self.answer = _result(content, content_type)

    def fetch(self, _url, **_kw):
        return self.answer


@pytest.fixture()
def session(tmp_path):
    engine = app_sqlite_engine(tmp_path / "live.db")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        yield s


def _law(session):
    doc = LawDocument(jurisdiction="gb", title="An Act", url=URL, watched=True)
    session.add(doc)
    session.commit()
    return doc


REFUSED = {
    "cut off on the way": MORE[: len(MORE) * 2 // 3],
    "a structure the reader does not know": MORE.replace("P1", "Zed"),
    "entities of its own": '<?xml version="1.0"?><!DOCTYPE Legislation [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]>' + MORE[MORE.index("<Legislation"):],
    "a prefix on every name": MORE[: len(MORE) // 2].replace("<Legislation xmlns=", "<leg:Legislation xmlns:leg="),
}


@pytest.mark.parametrize("why", REFUSED)
def test_a_refused_law_file_is_never_read_as_a_web_page(session, why):
    text, reason, parsed = _document_text(_result(REFUSED[why]))
    assert text is None and parsed is None and "UK law XML refused: " in reason
    doc = _law(session)
    assert track_document(session, _Fetcher(REFUSED[why]), doc)["status"] == "empty"
    assert doc.baseline_text is None and doc.latest_text is None and session.query(LawRevision).count() == 0
    assert "refused" in doc.last_status and _verdict_of(doc.last_status) == "empty"


def test_a_refused_answer_leaves_the_text_held_and_makes_no_change(session):
    doc = _law(session)
    assert track_document(session, _Fetcher(MORE), doc)["status"] == "baseline"
    held = doc.latest_text
    assert track_document(session, _Fetcher(REFUSED["cut off on the way"]), doc)["status"] == "empty"
    assert doc.latest_text == held and session.query(LawRevision).count() == 1
    assert track_document(session, _Fetcher(MORE), doc)["status"] == "unchanged"


def test_the_reader_is_asked_whatever_the_server_calls_the_file():
    for content, kind in ((MORE, "text/html"), ("\ufeff" + MORE, "application/xml"), (MORE, "text/plain")):
        assert _document_text(_result(content, kind))[1] == "clml"


@pytest.mark.parametrize("content,reader", [(MORE, "src.law.adapters.clml.parse_clml"), (GII, "src.law.adapters.gii.parse_gii")])
def test_a_reader_that_breaks_stores_nothing_either(monkeypatch, content, reader):
    def broken(*_a, **_k):
        raise RecursionError

    monkeypatch.setattr(reader, broken)
    text, reason, parsed = _document_text(_result(content))
    assert text is None and parsed is None and "could not be read" in reason


def test_a_page_or_another_kind_of_xml_is_read_as_before():
    page = '<?xml version="1.0"?><!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" "x.dtd"><html><body><p>The law.</p></body></html>'
    assert _document_text(_result(page, "application/xhtml+xml")) == ("The law.", "ok", None)
    named = page.replace('"x.dtd"', '"x.dtd" [<!ENTITY nbsp "&#160;">]')
    assert _document_text(_result(named, "application/xhtml+xml"))[1] == "ok"
    assert _document_text(_result("<?xml version='1.0'?><akomaNtoso><p>The law.</p></akomaNtoso>"))[1] == "ok"


@pytest.mark.parametrize("legacy", [False, True])
def test_a_law_stored_from_its_file_read_as_a_page_is_read_again_and_not_called_amended(session, legacy):
    """What 0.2.0 to 0.7.0 stored. The same file, now read by its own reader, is no amendment; a changed one still is."""
    doc = _law(session)
    doc.baseline_text = doc.latest_text = page_text(MORE, legacy=legacy)
    doc.baseline_hash = doc.last_hash = track_mod.hashlib.sha256(doc.latest_text.encode()).hexdigest()
    session.add(LawRevision(document_id=doc.id, observed_at=datetime(2026, 1, 1), content_hash=doc.last_hash, delta_bytes=0,
                            full_text=doc.latest_text, diff_basis="first"))
    session.commit()
    assert track_document(session, _Fetcher(MORE), doc)["status"] == "re-extracted"
    assert session.query(LawRevision).count() == 1 and _verdict_of(doc.last_status) == "re_extracted"
    assert doc.latest_text == _document_text(_result(MORE))[0]
    assert track_document(session, _Fetcher(MORE), doc)["status"] == "unchanged"
    amended = MORE.replace("must measure each thing", "need not measure any thing")
    assert track_document(session, _Fetcher(amended), doc)["status"] == "changed"


@pytest.mark.parametrize("head,name", [
    ("<Legislation>", "legislation"),
    ('<?xml version="1.0"?>\n<!-- a > b --><!---->\n<!DOCTYPE x SYSTEM "a"><a:Legislation xmlns:a="u">', "legislation"),
    ('<!DOCTYPE x [<!ENTITY a "b"> <!ENTITY c "d">]>\n<Legislation\t>', "legislation"),
    ("<dokumente/>", "dokumente"),
    ("text <Legislation>", None),
    ("<!DOCTYPE x [<!ENTITY", None),
    ("<Legislati", None),
    ("<?xml ", None),
    ("", None),
])
def test_the_first_element_is_found_behind_what_may_stand_before_it(head, name):
    assert first_element(head) == name
