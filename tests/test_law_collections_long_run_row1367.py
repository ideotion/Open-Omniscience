"""Collecting over weeks: laws that fail, laws tracked by hand, a list that breaks, Stop pressed meanwhile (row 1367, first review).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Before the review: one law nobody could read was asked for on every pass and kept every other law waiting for good; a page of one section
counted as the whole law; a broken address in the list ended every later pass without a word; Stop let up to 24 more requests through.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from datetime import timedelta

import pytest
from sqlalchemy import event

from src.database.models import Article, LawDocument, Source
from src.ingest import FetchFailed, RobotsDisallowed
from src.law import collect
from src.law.corpus import sync_law_to_corpus
from src.law.lists import parse_gii_toc
from src.versioned.store import create_lane, lane_session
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


# ---------------------------------------------------------------- the second review


def test_a_library_from_the_version_before_opens_the_page_and_starts_nothing(db):  # noqa: F811
    """Its law.db exists without the two tables: no error, no write, and reading the list adds them."""
    from sqlalchemy import inspect, text

    from src.api import law_collections as api
    from src.api.law import law_documents

    create_lane("law")
    with lane_session("law") as lane:
        for table in ("law_list_entries", "law_collections"):
            lane.execute(text(f"DROP TABLE {table}"))
    assert collect.report(db)["collections"][0]["listed"] is None
    assert law_documents(jurisdiction=None, db=db) is not None and collect.collected_ids(db) == set() and collect.entries(db, KEY)["total"] == 0
    site = _Site()
    assert collect.collect_due(db, site, now=T0) == {} and site.asked == []
    for call in (lambda: collect.start(KEY, "all"), lambda: collect.pick(KEY, "gg", True)):
        with pytest.raises(collect.CollectError):
            call()
    api.stop_law_collection(KEY, db=db)
    with lane_session("law") as lane:
        assert not inspect(lane.connection()).has_table("law_collections")
    assert collect.read_list(site, KEY, now=T0)["status"] == "read" and collect.report(db)["collections"][0]["listed"] == 16


def test_a_law_whose_library_copy_failed_gets_it_at_the_next_reading(db, monkeypatch):  # noqa: F811
    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)
    with monkeypatch.context() as broken:
        broken.setattr("src.law.corpus.sync_law_to_corpus", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database is locked")))
        collect.collect_due(db, site, now=T0)
    assert db.query(LawDocument).one().baseline_text and db.query(Article).count() == 0
    db.query(LawDocument).update({"last_checked_at": T0})
    db.commit()
    collect.collect_due(db, site, now=T0 + timedelta(days=31))
    assert db.query(Article).one().canonical_url == f"{HOST}/gg/"


def test_two_laws_of_one_title_at_one_address_keep_a_copy_each(db):  # noqa: F811
    from tests.test_law_page_screen_row1372 import ACT
    from tests.test_law_page_screen_row1372 import _Site as _Page

    a = LawDocument(jurisdiction="fr", title="Code civil", url="https://api.test/civil", official_url="https://gov.test/civil", watched=True)
    db.add(a)
    db.commit()
    one, two = _Page(ACT), _Page(ACT.replace("liberty", "a trial"))
    from src.law.track import track_document as collect_track

    collect_track(db, one, a)
    b = LawDocument(jurisdiction="fr", title="Code civil", url="https://gov.test/civil", watched=True)
    db.add(b)
    db.commit()
    for _ in range(3):
        collect_track(db, two, b)
        collect_track(db, one, a)
    held = {x.canonical_url: x.content for x in db.query(Article)}
    assert set(held) == {a.url, b.url} and "a trial" in held[b.url] and "a trial" not in held[a.url]


def test_an_article_the_reader_saved_at_the_publishers_page_is_left_as_it_is(db):  # noqa: F811
    web = Source(name="Site", domain="www.gesetze-im-internet.de")
    db.add(web)
    db.flush()
    db.add(Article(url=f"{HOST}/gg/", canonical_url=f"{HOST}/gg/", source_id=web.id, title="My page", content="kept text", hash="mine"))
    db.commit()
    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)
    for days in (0, 31, 62):
        collect.collect_due(db, site, now=T0 + timedelta(days=days))
        db.query(LawDocument).update({"last_checked_at": T0 + timedelta(days=days)})
        db.commit()
    arts = {x.canonical_url: x for x in db.query(Article)}
    assert set(arts) == {f"{HOST}/gg/", _law("gg")}
    assert (arts[f"{HOST}/gg/"].title, arts[f"{HOST}/gg/"].content, arts[f"{HOST}/gg/"].source_id) == ("My page", "kept text", web.id)


def test_a_section_added_by_hand_keeps_its_library_copy(db):  # noqa: F811
    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)
    title = next(e["title"] for e in collect.entries(db, KEY)["entries"] if e["key"] == "gg")
    text = "Art 1 only. " * 40
    db.add(LawDocument(jurisdiction="de", title=title, url=f"{HOST}/gg/art_1.html", official_url=f"{HOST}/gg/", watched=True,
                       baseline_text=text, latest_text=text, baseline_hash=hashlib.sha256(text.encode()).hexdigest()))
    db.commit()
    sync_law_to_corpus(db, db.query(LawDocument).one())
    collect.collect_due(db, site, now=T0)
    assert text in {x.content for x in db.query(Article)} and db.query(Article).count() == 2


def test_every_request_stays_on_the_publishers_own_host_over_https(db):  # noqa: F811
    from src.law.lane_models import LawListEntry

    site = _on(db, "picked")
    scopes = []
    real = site.fetch
    site.fetch = lambda url, *, redirect_scope, **kw: (scopes.append(redirect_scope), real(url, **kw))[1]
    collect.pick(KEY, "gg", True)
    collect.read_list(site, KEY, now=T0)
    collect.collect_due(db, site, now=T0)
    assert len(scopes) == 2 and not hasattr(LawListEntry, "url"), "no address is stored that a changed file could turn elsewhere"
    for allowed in scopes:
        assert allowed(f"{HOST}/gg/xml.zip")
        for other in ("https://other.example/gg/xml.zip", "http://www.gesetze-im-internet.de/gg/xml.zip", "https://x@www.gesetze-im-internet.de/", "nonsense"):
            assert not allowed(other)


@pytest.mark.parametrize("leftover", [True, False])
def test_what_a_crash_left_is_cleared_and_what_a_person_added_is_not(db, leftover):  # noqa: F811
    site = _on(db, "picked")
    collect.pick(KEY, "bgb", True)
    title = next(e["title"] for e in collect.entries(db, KEY)["entries"] if e["key"] == "bgb")
    db.add(LawDocument(jurisdiction="de", title=title, url=_law("bgb"), official_url=f"{HOST}/bgb/" if leftover else None,
                       consolidated=leftover, watched=False, last_checked_at=T0 if leftover else None))
    db.commit()
    collect.collect_due(db, site, now=T0)
    assert site.asked == [_law("bgb")] and db.query(LawDocument).count() == (0 if leftover else 1)


def test_laws_never_asked_for_come_before_the_ones_that_failed(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(collect, "FAILURES_IN_A_ROW", 99)
    site = _on(db, "all")
    collect.collect_due(db, site, now=T0, limit=12)
    first = list(site.asked)
    site.asked.clear()
    collect.collect_due(db, site, now=T0 + timedelta(days=2), limit=5)
    assert len(first) == 12 and not set(site.asked[:4]) & set(first) and site.asked[4] in first


def test_a_hostile_title_costs_no_time_and_hides_nothing():
    import time

    from src.law.lists import german_kind

    began = time.monotonic()
    assert german_kind("a" * 200_000) == "other"
    long = "b" * 60_000
    body = f"<items><item><title>Gesetz\u202e\u2066 über\u0085 {long}</title><link>{HOST}/x/xml.zip</link></item></items>"
    law = parse_gii_toc(body.encode()).laws[0]
    assert time.monotonic() - began < 5 and law.title.startswith("Gesetz über b") and len(law.title) <= 512 and law.kind == "act"


def test_the_near_identical_laws_card_and_the_ingest_report_leave_collected_laws_out(db):  # noqa: F811
    from src.briefing.producers import model_legislation
    from src.law.ingest_report import law_ingest_report

    text = " ".join(f"word{i} of the act" for i in range(200))
    for j in ("de", "fr"):
        db.add(LawDocument(jurisdiction=j, title=f"T {j}", url=f"https://{j}.test/a", watched=False, baseline_text=text, latest_text=text))
    db.commit()
    assert model_legislation(db) == []
    report = law_ingest_report(db)
    assert (report["documents"], report["not_watched"]) == (0, 2)
    db.query(LawDocument).update({"watched": True})
    db.commit()
    assert len(model_legislation(db)) == 1


# ---------------------------------------------------------------- the third review


def _daily(db, site, doc, n=1):  # noqa: F811
    from src.law.track import track_document

    return [track_document(db, site, doc) for _ in range(n)][-1]


def _broken_copy(monkeypatch):
    m = monkeypatch.context()
    broken = m.__enter__()
    broken.setattr("src.law.corpus.sync_law_to_corpus", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database is locked")))
    return m


def test_an_amendment_whose_library_copy_failed_reaches_it_at_the_next_reading(db, monkeypatch):  # noqa: F811
    from tests.test_law_page_screen_row1372 import ACT
    from tests.test_law_page_screen_row1372 import _Site as _Page

    doc = LawDocument(jurisdiction="fr", title="Act", url="https://gov.test/act", watched=True)
    db.add(doc)
    db.commit()
    _daily(db, _Page(ACT), doc)
    new = _Page(ACT + " Article 60. This article is new.")
    m = _broken_copy(monkeypatch)
    assert _daily(db, new, doc)["status"] == "changed"
    m.__exit__(None, None, None)
    assert "Article 60" not in db.query(Article).one().content
    assert _daily(db, new, doc)["status"] == "unchanged"
    assert "Article 60" in db.query(Article).one().content


def test_a_page_whose_date_moves_daily_gets_its_missing_copy_too(db, monkeypatch):  # noqa: F811
    from tests.test_law_page_screen_row1372 import ACT
    from tests.test_law_page_screen_row1372 import _Site as _Page

    line = " This Act is up to date with all changes known to be in force on or before {} December 2026. "
    doc = LawDocument(jurisdiction="uk", title="Act", url="https://gov.test/act", watched=True)
    db.add(doc)
    db.commit()
    m = _broken_copy(monkeypatch)
    _daily(db, _Page(line.format("01") + ACT), doc)
    m.__exit__(None, None, None)
    assert db.query(Article).count() == 0
    assert _daily(db, _Page(line.format("02") + ACT), doc).get("dated_furniture_only") is True
    assert "Article 1." in db.query(Article).one().content


def test_a_copy_follows_its_law_to_a_new_address_and_leaves_none_behind(db):  # noqa: F811
    from src.database.models import LawFormatChange

    text, later = "Alte Fassung. " * 40, "Neue Fassung. " * 40
    sha = lambda t: hashlib.sha256(t.encode()).hexdigest()  # noqa: E731
    web = Source(name="Site", domain="www.gesetze-im-internet.de")
    db.add(web)
    db.flush()
    db.add(Article(url=f"{HOST}/gg/", canonical_url=f"{HOST}/gg/", source_id=web.id, title="My page", content="kept", hash="mine"))
    old = f"{HOST}/gg/BJNR000010949.html"
    doc = LawDocument(jurisdiction="de", title="Grundgesetz", url=old, official_url=f"{HOST}/gg/", watched=True,
                      baseline_text=text, latest_text=text, baseline_hash=sha(text), last_hash=sha(text))
    db.add(doc)
    db.commit()
    sync_law_to_corpus(db, doc)
    assert db.query(Article).filter_by(title="Grundgesetz").one().canonical_url == old
    db.add(LawFormatChange(document_id=doc.id, from_url=old, to_url=_law("gg"), from_format="html", to_format="gii", from_hash=sha(text), to_hash=sha(later)))
    doc.url, doc.baseline_text, doc.latest_text, doc.baseline_hash, doc.last_hash = _law("gg"), later, later, sha(later), sha(later)
    db.commit()
    sync_law_to_corpus(db, doc)
    laws = db.query(Article).filter_by(title="Grundgesetz").all()
    assert [(a.canonical_url, a.content) for a in laws] == [(_law("gg"), later)] and db.query(Article).count() == 2


def test_two_laws_with_one_text_try_no_second_copy_at_every_reading(db):  # noqa: F811
    from src.law.corpus import library_copy_is_behind
    from tests.test_law_page_screen_row1372 import ACT
    from tests.test_law_page_screen_row1372 import _Site as _Page

    docs = [LawDocument(jurisdiction=j, title=f"Act {j}", url=f"https://{j}.test/act", watched=True) for j in ("fr", "de")]
    db.add_all(docs)
    db.commit()
    for d in docs:
        _daily(db, _Page(ACT), d, 2)
    assert db.query(Article).count() == 1 and not any(library_copy_is_behind(db, d) for d in docs)


def test_a_saved_page_an_earlier_version_filled_with_the_law_becomes_a_law_text(db):  # noqa: F811
    from tests.test_law_page_screen_row1372 import ACT
    from tests.test_law_page_screen_row1372 import _Site as _Page

    doc = LawDocument(jurisdiction="fr", title="Act", url="https://gov.test/act", watched=True)
    web = Source(name="Gov", domain="gov.test")
    db.add_all([doc, web])
    db.commit()
    _daily(db, _Page(ACT), doc)
    db.query(Article).update({"source_id": web.id})
    db.commit()
    _daily(db, _Page(ACT), doc)
    assert db.query(Article).one().source.domain == "law.fr.local"


def test_a_law_that_ends_the_app_is_not_the_first_one_asked_for_at_every_start(db):  # noqa: F811
    site = _on(db, "all")

    class _Killed(BaseException):
        pass

    real = site.fetch
    site.fetch = lambda url, **kw: (_ for _ in ()).throw(_Killed()) if not real(url, **kw) or True else None
    with pytest.raises(_Killed):
        collect.collect_due(db, site, now=T0)
    db.rollback()
    first = site.asked[-1]
    site.fetch = real
    site.asked.clear()
    collect.collect_due(db, site, now=T0 + timedelta(minutes=5))
    assert site.asked and first not in site.asked
    row = [e for e in collect.entries(db, KEY)["entries"] if collect.COLLECTIONS[KEY].law_url(e["key"]) == first]
    assert row[0]["outcome"] == "failed" and "has not ended" in row[0]["detail"]


@pytest.mark.parametrize("inner", [b"<P/>" * 7_000_000, b"<P " + b" ".join(b'a%d=""' % i for i in range(1_200_000)) + b"/>"])
def test_an_archive_of_millions_of_empty_tags_is_refused_before_it_is_parsed(inner):
    import io
    import time
    import zipfile

    from src.law.adapters import AdapterRefusal
    from src.law.adapters.gii import parse_gii

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("a.xml", b"<dokumente>" + inner + b"</dokumente>")
    began = time.monotonic()
    with pytest.raises(AdapterRefusal):
        parse_gii(buf.getvalue())
    assert time.monotonic() - began < 5


def test_a_title_that_shows_nothing_is_counted_as_unreadable():
    item = "<item><title>{}</title><link>" + HOST + "/{}/xml.zip</link></item>"
    parsed = parse_gii_toc(("<items>" + item.format("\u3164\u115f\u2800\ufe0f", "a") + item.format("Gesetz \u3164B", "b") + "</items>").encode())
    assert [(x.key, x.title) for x in parsed.laws] == [("b", "Gesetz B")] and parsed.unreadable == 1


def test_new_words_whose_indexing_failed_are_indexed_at_the_next_reading(db, monkeypatch):  # noqa: F811
    from src.database.models import Keyword, KeywordMention
    from tests.test_law_page_screen_row1372 import ACT
    from tests.test_law_page_screen_row1372 import _Site as _Page

    doc = LawDocument(jurisdiction="fr", title="Act", url="https://gov.test/act", watched=True)
    db.add(doc)
    db.commit()
    _daily(db, _Page(ACT), doc)
    new = _Page(ACT + " The zebracourt decides. " * 5)

    def words():
        return {w for (w,) in db.query(Keyword.normalized_term).join(KeywordMention, KeywordMention.keyword_id == Keyword.id)}

    with monkeypatch.context() as m:
        m.setattr("src.analytics.store.index_article", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database is locked")))
        assert _daily(db, new, doc)["status"] == "changed"
    assert "zebracourt" in db.query(Article).one().content and not any("zebracourt" in w for w in words())
    _daily(db, new, doc)
    assert any("zebracourt" in w for w in words())
    with monkeypatch.context() as m:
        m.setattr("src.analytics.store.index_article", lambda *a, **k: pytest.fail("indexed again with nothing changed"))
        _daily(db, new, doc, 2)


def test_airplane_mode_pressed_and_released_during_a_request_blames_no_law(db):  # noqa: F811
    from src.ingest import activate_kill_switch, clear_kill_switch

    site = _on(db, "all")

    def fetch(url, **kw):
        site.asked.append(url)
        activate_kill_switch()
        clear_kill_switch()
        raise FetchFailed("connection reset")

    site.fetch = fetch
    collect.collect_due(db, site, now=T0)
    assert len(site.asked) == 1 and collect.report(db)["collections"][0]["failures"] == {}
