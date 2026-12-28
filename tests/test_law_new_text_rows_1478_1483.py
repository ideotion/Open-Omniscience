"""Rows 1478 and 1483: a small change of a law reaches Home, and lists of laws read no law's text.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from src.briefing import producers
from src.database.models import Base, CompressedText, LawDocument, LawRevision
from src.law import collect
from tests._app_engine import app_sqlite_engine
from tests.js_source_helper import function_body

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime.now(UTC)


@pytest.fixture()
def s(monkeypatch, tmp_path):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, future=True)()


def _law(s, n: int, *, delta: int = 0, basis: str | None = "previous", ago: float = 1, watched: bool = True, jur: str = "de",
         diff: str | None = "-three\n+seven") -> LawDocument:
    """A law with its first capture and, a while later, one change, stored the way the tracker stores them."""
    doc = LawDocument(jurisdiction=jur, title=f"Act {n}", url=f"https://law.test/{n}", watched=watched,
                      baseline_text=f"BODY {n} three years", latest_text=f"BODY {n} seven years")
    s.add(doc)
    s.flush()
    s.add(LawRevision(document_id=doc.id, observed_at=NOW - timedelta(days=400), content_hash=f"a{n}", size=20, delta_bytes=0,
                      diff_basis="first", full_text=doc.baseline_text))
    s.add(LawRevision(document_id=doc.id, observed_at=NOW - timedelta(days=ago), content_hash=f"b{n}", size=20, delta_bytes=delta,
                      diff_basis=basis, diff=diff, full_text=doc.latest_text))
    s.commit()
    return doc


@pytest.fixture()
def texts_read(monkeypatch):
    """Every stored text that is unpacked while a test runs."""
    read: list[str] = []
    real = CompressedText.process_result_value

    def seen(self, value, dialect):
        out = real(self, value, dialect)
        if out is not None:
            read.append(out)
        return out

    monkeypatch.setattr(CompressedText, "process_result_value", seen)
    return read


# ---------------------------------------------------------------------------------------------------------------- row 1478
def test_a_change_that_moves_no_byte_still_reaches_home(s):
    doc = _law(s, 1, delta=0)
    assert producers.law_change(s) == [], "the premise: the card for large changes stays silent"
    (card,) = producers.law_new_text(s)
    assert card.title == "Laws with a new text: 1"
    assert card.signal["followed"] == 1 and card.n == 1
    assert card.evidence == [{"title": "Act 1", "url": f"/api/law/documents/{doc.id}/view", "source": "DEU",
                              "outlet": "law.test"}]
    assert "important" in card.trigger["plain"], "it says that a change is not a verdict"


def test_a_first_capture_and_an_old_change_are_not_news(s):
    _law(s, 1, basis="first", diff=None)
    _law(s, 2, delta=40, ago=8)
    assert producers.law_new_text(s) == []


def test_a_row_older_than_the_basis_column_is_a_change_when_it_has_a_difference(s):
    _law(s, 1, basis=None, diff=None)
    assert producers.law_new_text(s) == [], "a first capture from before the column"
    _law(s, 2, basis=None, delta=0)
    _law(s, 3, basis=None, delta=12)
    assert producers.law_new_text(s)[0].n == 2, "an amendment from before it, whether its length moved or not"


def test_the_count_of_changes_does_not_read_through_the_texts():
    from sqlalchemy.dialects import sqlite

    from src.law.track import law_change_clause

    said = str(law_change_clause().compile(dialect=sqlite.dialect()))
    assert "diff IS NOT NULL" in said and "diff_basis" not in said, "a column stored after the texts makes SQLite read them"


def test_an_address_that_cannot_be_read_costs_the_card_nothing(s):
    doc = _law(s, 1)
    doc.official_url = "https://[broken/x"
    s.commit()
    assert producers.law_new_text(s)[0].n == 1


def test_a_law_changed_twice_is_one_law_and_a_new_change_brings_a_dismissed_card_back(s):
    doc = _law(s, 1, delta=3)
    first = producers.law_new_text(s)[0]
    s.add(LawRevision(document_id=doc.id, observed_at=NOW - timedelta(hours=1), content_hash="c1", size=20, delta_bytes=0,
                      diff_basis="previous", diff="-seven\n+eight"))
    s.commit()
    second = producers.law_new_text(s)[0]
    assert (second.n, {m["label"]: m["value"] for m in second.trigger["math"]}["New versions stored"]) == (1, "2")
    assert first.id != second.id


def test_collected_laws_are_counted_apart_and_a_law_no_longer_followed_is_not_counted(s, monkeypatch):
    _law(s, 1, delta=5)
    kept = _law(s, 2, delta=5, watched=False)
    _law(s, 3, delta=5, watched=False)  # neither followed nor collected
    monkeypatch.setattr(collect, "collected_ids", lambda _s: {kept.id})
    (card,) = producers.law_new_text(s)
    assert (card.signal["followed"], card.signal["collected"], card.n) == (1, 1, 2)
    assert card.summary == ("Laws you follow with a new text in the last 7 days: 1. "
                            "Collected laws with a new text in the last 7 days: 1.")
    assert [e["title"] for e in card.evidence] == ["Act 1", "Act 2"], "the laws the reader follows come first"


def test_a_card_only_about_collected_laws_does_not_come_back_all_day(s, monkeypatch):
    kept = [_law(s, n, delta=5, watched=False, ago=0.0001) for n in (1, 2)]
    monkeypatch.setattr(collect, "collected_ids", lambda _s: {kept[0].id})
    one = producers.law_new_text(s)[0]
    monkeypatch.setattr(collect, "collected_ids", lambda _s: {d.id for d in kept})
    two = producers.law_new_text(s)[0]
    assert one.n == 1 and two.n == 2 and one.id == two.id


def test_the_lists_and_counts_of_changes_agree_on_an_amendment_of_the_same_length(s):
    from src.api.law import law_changes, law_status
    from src.law.analytics import changed_this_week

    _law(s, 1, delta=0)
    assert len(law_changes(flagged_only=False, limit=50, db=s)["changes"]) == 1
    assert law_status(db=s)["changes"] == 1
    assert changed_this_week(s)["n"] == 1
    _law(s, 2, delta=4)
    cut = law_changes(flagged_only=False, limit=1, db=s)
    assert (len(cut["changes"]), cut["total"]) == (1, 2), "a cut list says how many there are"
    assert law_changes(flagged_only=True, limit=1, db=s)["total"] == 0


def test_both_views_open_the_list_of_changes_and_not_a_text_search():
    from src.briefing.card_diagnostics import _OPENS_ELSEWHERE

    home = (ROOT / "src/static/app-home.js").read_text(encoding="utf-8")
    simple = (ROOT / "src/static/simple/simple.js").read_text(encoding="utf-8")
    allowed = (ROOT / "src/static/oo-on.js").read_text(encoding="utf-8")
    assert 'data-on-click="openLawChanges()"' in home and allowed.count('"openLawChanges"') == 2
    assert 'peekFull("law", window.openLawChanges)' in simple
    assert 'x.card.type === "law_new_text"' in simple, "Today shows it even when six other leads come first"
    law = (ROOT / "src/static/app-gov-law.js").read_text(encoding="utf-8")
    opens = function_body(law, "openLawChanges")
    assert "box.checked = false" in opens, "a box left ticked would hide the small changes the card is about"
    for kind in ("law_change", "law_new_text"):
        assert f'c.type === "{kind}"' in home and f'c.type === "{kind}"' in simple and kind in _OPENS_ELSEWHERE


# ---------------------------------------------------------------------------------------------------------------- row 1483
def test_the_lists_and_the_home_cards_unpack_no_law_text(s, texts_read):
    from src.api.law import law_changes, law_document, law_documents, law_status
    from src.api.search_omni import _law_group
    from src.law.analytics import changed_this_week

    ids = [_law(s, n, delta=2000 + n).id for n in range(1, 6)]
    s.query(LawRevision).filter(LawRevision.delta_bytes > 0).update({"flagged": True, "flag_reasons": "large_addition"})
    s.commit()
    s.expunge_all()
    texts_read.clear()  # the update above read the rows it changed
    for name, read in {
        "the Law tab": lambda: law_documents(jurisdiction=None, db=s)["documents"],
        "the figures above it": lambda: law_status(db=s)["documents"],
        "what changed this week": lambda: changed_this_week(s)["items"],
        "the card for large changes": lambda: producers.law_change(s),
        "the card for every change": lambda: producers.law_new_text(s),
        "the quick search": lambda: _law_group(s, "Act")["items"],
    }.items():
        assert read(), name
        assert texts_read == [], name
        s.expunge_all()
    assert len(law_changes(flagged_only=False, limit=50, db=s)["changes"]) == 5
    assert not [t for t in texts_read if "BODY" in t], "the list of changes reads the differences and no whole text"
    s.expunge_all()
    texts_read.clear()
    law_document(ids[0], db=s)
    assert len([t for t in texts_read if "BODY" in t]) <= 2, "one law reads its own row, not each version whole"


def test_this_week_asks_the_store_for_the_window(s):
    from src.law.analytics import changed_this_week

    inside = _law(s, 1, delta=9, ago=2)
    _law(s, 2, delta=9, ago=9)
    out = changed_this_week(s)
    assert [(i["document_id"], i["changes"]) for i in out["items"]] == [(inside.id, 1)]
    assert out["items"][0]["newest"].endswith("+00:00")
    assert changed_this_week(s, now=NOW - timedelta(days=8))["n"] == 1, "and a change after the window is outside it"


def test_the_near_identical_card_reads_one_text_a_law_and_stops_at_its_bound(s, texts_read, monkeypatch):
    clause = "Every operator of a regulated platform shall maintain a public register of automated decisions and review them. " * 6
    for n, jur in enumerate(("de", "fr", "es", "it"), start=1):
        s.add(LawDocument(jurisdiction=jur, title=f"Act {n}", url=f"https://law.test/{n}", watched=True,
                          baseline_text=clause, latest_text=clause + "LATEST"))
    s.commit()
    s.expunge_all()
    (card,) = producers.model_legislation(s)
    assert card.n == 4 and "not compared" not in card.method
    assert len(texts_read) == 4 and not [t for t in texts_read if "LATEST" in t]
    monkeypatch.setattr(producers, "_MODEL_LAW_CHARS", len(clause) * 2)
    (card,) = producers.model_legislation(s)
    assert card.n == 2 and "2 laws tracked one by one are left out" in card.method


def test_the_ingest_report_reads_one_text_a_law(s, texts_read):
    from src.law.ingest_report import law_ingest_report

    _law(s, 1, delta=9)
    s.expunge_all()
    texts_read.clear()
    out = law_ingest_report(s)
    assert out["per_document"][0]["chars_stored"] == len("BODY 1 seven years")
    assert [t for t in texts_read if "BODY" in t] == ["BODY 1 seven years"], "the newest text, not both"
