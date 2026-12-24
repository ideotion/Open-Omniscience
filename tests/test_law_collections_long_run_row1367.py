"""Collecting over weeks: laws that fail, laws tracked by hand, a list that breaks, Stop pressed meanwhile (row 1367, first review).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Before the review: one law nobody could read was asked for on every pass and kept every other law waiting for good; a page of one section
counted as the whole law; a broken address in the list ended every later pass without a word; Stop let up to 24 more requests through.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

import pytest
from sqlalchemy import event

from src.database.models import Article, LawDocument
from src.ingest import FetchFailed, RobotsDisallowed
from src.law import collect
from src.law.corpus import sync_law_to_corpus
from src.law.lists import parse_gii_toc
from tests.test_law_collections_row1367 import BDSG, GG, HOST, KEY, T0, _on, _Site, db  # noqa: F401 - db is the fixture


def _days(db, site, n, *, start=T0):  # noqa: F811
    for d in range(n):
        for hour in (0, 2, 4):
            collect.collect_due(db, site, now=start + timedelta(days=d, hours=hour))


def _law(entry: str) -> str:
    return f"{HOST}/{entry}/xml.zip"


@pytest.mark.parametrize("answer", [RobotsDisallowed("robots.txt disallows it"), b"<html><body>" + b"nichts " * 60 + b"</body></html>"])
def test_laws_nobody_can_read_do_not_keep_the_others_waiting(db, answer):  # noqa: F811
    """14 of the 16 listed laws can never be read. The two that can are read again monthly, and the others less and less often."""
    site = _on(db, "all")
    site.other = answer
    _days(db, site, 100)
    asked = Counter(site.asked)
    held = collect.held_documents(db, collect.COLLECTIONS[KEY])
    assert set(held) == {"gg", "bdsg_2018"}
    assert asked[_law("gg")] >= 3 and asked[_law("bdsg_2018")] >= 3, "read, and read again twice in 100 days"
    others = [n for url, n in asked.items() if url.endswith("xml.zip") and url not in (_law("gg"), _law("bdsg_2018"))]
    assert len(others) == 14 and max(others) <= 9, "each wait is twice the last, up to a month"


def test_a_failed_second_reading_is_tried_again_after_a_day_and_said(db):  # noqa: F811
    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)
    collect.collect_due(db, site, now=T0)
    # the tracker stamps its checks with the real clock: put this one where the test's clock is
    db.query(LawDocument).update({"last_checked_at": T0})
    db.commit()
    site.acts["gg"] = FetchFailed("server returned HTTP 503")
    collect.collect_due(db, site, now=T0 + timedelta(days=31))
    block = collect.report(db)["collections"][0]
    assert (block["held"], block["waiting"], sum(block["failures"].values())) == (1, 0, 1), "held, and its last reading failed"
    row = collect.entries(db, KEY, state="failed")["entries"][0]
    assert row["key"] == "gg" and row["document_id"] and row["outcome"]
    n = len(site.asked)
    site.acts["gg"] = GG
    collect.collect_due(db, site, now=T0 + timedelta(days=31, hours=20))
    assert _law("gg") not in site.asked[n:]
    collect.collect_due(db, site, now=T0 + timedelta(days=32, hours=1))
    assert _law("gg") in site.asked[n:]
    assert collect.report(db)["collections"][0]["failures"] == {}


@pytest.mark.parametrize(
    ("page", "watched", "held"),
    [("gg/__1.html", True, False), ("gg/", True, False), ("gg/BJNR000010949.html", True, True), ("gg/BJNR000010949.html", False, False)],
)
def test_a_page_of_a_law_is_not_the_law_unless_it_carries_all_of_it(db, page, watched, held):  # noqa: F811
    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)
    db.add(LawDocument(jurisdiction="de", title="GG", url=f"{HOST}/{page}", watched=watched, baseline_text="Art 1", latest_text="Art 1"))
    db.commit()
    assert ("gg" in collect.held_documents(db, collect.COLLECTIONS[KEY])) is held
    collect.collect_due(db, site, now=T0)
    assert (_law("gg") in site.asked) is not held


def test_a_broken_address_in_the_list_is_counted_and_the_rest_is_read():
    parsed = parse_gii_toc(
        b"<items><item><title>A</title><link>http://[bad/xml.zip</link></item>"
        b"<item><title>B</title><link>http://www.gesetze-im-internet.de/b/xml.zip</link></item></items>"
    )
    assert [x.key for x in parsed.laws] == ["b"] and parsed.unreadable == 1


@pytest.mark.parametrize("toc", [b'<?xml version="1.0" encoding="no-such-code"?><items/>', OSError("cut in the middle of the answer")])
def test_a_list_that_breaks_is_recorded_and_not_asked_for_on_every_pass(db, toc):  # noqa: F811
    site = _on(db, "all")
    site.toc = toc
    before = len(site.asked)
    for hours in (0, 1, 2, 3):
        collect.collect_due(db, site, now=T0 + timedelta(days=8, hours=hours))
    assert site.asked[before:].count(f"{HOST}/gii-toc.xml") == 1
    assert collect.report(db)["collections"][0]["list_error"]
    assert any(u.endswith("xml.zip") for u in site.asked[before:]), "the laws already listed are still read"


def test_stop_ends_the_pass_it_is_pressed_in(db):  # noqa: F811
    site = _on(db, "all")
    real = site.fetch

    def fetch(url, **kw):
        out = real(url, **kw)
        if len(site.asked) - before == 1:
            collect.stop(KEY)
        return out

    before, site.fetch, site.other = len(site.asked), fetch, BDSG
    collect.collect_due(db, site, now=T0)
    assert len(site.asked) - before == 1


def test_a_document_added_by_hand_is_not_removed_by_a_failed_reading(db):  # noqa: F811
    site = _on(db, "picked")
    collect.pick(KEY, "bgb", True)
    db.add(LawDocument(jurisdiction="de", title="mine", url=_law("bgb"), watched=False, last_checked_at=T0))
    db.commit()
    collect.collect_due(db, site, now=T0)
    assert site.asked == [_law("bgb")] and [d.title for d in db.query(LawDocument)] == ["mine"]


def test_a_law_added_at_another_laws_official_page_does_not_take_its_library_copy(db):  # noqa: F811
    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)
    collect.collect_due(db, site, now=T0)
    gg = db.query(LawDocument).one()
    db.query(Article).filter_by(title=gg.title).one()
    page = LawDocument(jurisdiction="de", title="Inhaltsübersicht", url=gg.official_url, watched=True, baseline_text="Inhalt " * 60)
    db.add(page)
    db.commit()
    sync_law_to_corpus(db, page)
    texts = {a.title: (a.canonical_url, a.content) for a in db.query(Article)}
    assert texts[gg.title][0] == gg.url and "Würde des Menschen" in texts[gg.title][1]
    assert texts["Inhaltsübersicht"][0] == gg.official_url and len(texts) == 2


def test_starting_with_thousands_of_collected_laws_reads_none_of_their_texts(db):  # noqa: F811
    from src.law.catalog import register_documents

    register_documents(db)
    db.add_all([
        LawDocument(jurisdiction="de", title=f"L{i}", url=_law(f"x{i}"), watched=False, baseline_text="Text " * 500) for i in range(300)
    ])
    db.commit()
    db.expunge_all()
    loaded: list = []

    @event.listens_for(LawDocument, "load")
    def _seen(target, _context):
        loaded.append(target.url)

    try:
        assert register_documents(db)["created"] == 0
    finally:
        event.remove(LawDocument, "load", _seen)
    assert loaded and not [u for u in loaded if u.startswith(f"{HOST}/x")]
