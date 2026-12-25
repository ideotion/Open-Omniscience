"""What the last five independent reads of the law collection found, each as the case that showed it (rows 1366, 1367, 1375, 1478).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from src.analytics import columnar, law_slice, rollup_serve
from src.analytics import queries as q
from src.analytics.extract import BaselineExtractor
from src.analytics.store import index_article
from src.briefing import producers
from src.database.models import Article, LawDocument, LawRevision
from src.ingest import (
    FetchFailed,
    RobotsDisallowed,
    RobotsUnavailable,
    TransportChanged,
    activate_kill_switch,
    clear_kill_switch,
)
from src.law import collect
from src.law.adapters import AdapterRefusal
from src.law.adapters.gii import parse_gii
from src.law.corpus import sync_law_to_corpus
from src.law.lists import ListRefusal, parse_gii_toc
from src.law.track import REORDER_ONLY_DIFF, _document_text, auto_track_due
from src.law.xml_read import safe_xml_root
from src.versioned.store import create_lane, lane_session
from tests.test_law_collections_row1367 import GG, HOST, KEY, T0, TOC, _on, _Site, _zip, db  # noqa: F401 - db is the fixture
from tests.test_law_slice_r1179 import _library, _no_rollup_left_over  # noqa: F401 - the second is a fixture used by every test here

ROOT = Path(__file__).resolve().parent.parent


def _block(db):  # noqa: F811
    return collect.report(db)["collections"][0]


def _wait(db) -> timedelta | None:  # noqa: F811
    until = _block(db)["paused_until"]
    return None if until is None else datetime.fromisoformat(until) - T0


# ---------------------------------------------------------------------------------------------- the publisher's files as hostile input
_MANY = b" ".join(b'a%d CDATA "v"' % i for i in range(1000))
_ITEM = b"<item><title>Gesetz A</title><link>http://www.gesetze-im-internet.de/a/xml.zip</link></item>"


def _act(head: bytes, on: bytes, many: bytes) -> bytes:
    return _zip(b"<!DOCTYPE dokumente" + head + b"><dokumente" + on + b"><norm><metadaten><langue>T</langue></metadaten></norm><norm><metadaten>"
                b"<enbez>1</enbez></metadaten><textdaten><text><Content>" + b"word " * 100 + many + b"</Content></text></textdaten></norm></dokumente>")


@pytest.mark.parametrize(("head", "on", "many"), [
    (b" [<!ATTLIST a " + _MANY + b">]", b"", b"<a/>" * 50_000),  # 700 MB and minutes when each element got a thousand attributes
    (b"", b' xmlns:p="' + b"u" * 1_000_000 + b'"', b"".join(b"<p:a%d/>" % i for i in range(300))),  # 600 MB when each name held the address
], ids=["declared attributes", "a namespace address of a megabyte"])
def test_a_small_file_made_to_fill_the_memory_is_refused(head, on, many):
    from src.law.adapters.clml import parse_clml

    began = time.monotonic()
    with pytest.raises(ValueError, match="declares attributes|namespace address"):
        safe_xml_root(b"<!DOCTYPE r" + head + b"><r" + on + b">" + many + b"</r>")
    for read, data in ((parse_gii, _act(head, on, many)), (parse_gii_toc, b"<!DOCTYPE items" + head + b"><items" + on + b">" + _ITEM + many + b"</items>"),
                       (parse_clml, b"<!DOCTYPE Legislation" + head + b"><Legislation" + on + b">" + many + b"</Legislation>")):
        with pytest.raises((AdapterRefusal, ListRefusal), match="declares attributes|namespace address|could not be read as XML"):
            read(data)
    assert time.monotonic() - began < 10


def test_the_same_files_without_the_trick_are_read():
    assert "word word" in parse_gii(_act(b"", b' xmlns:p="http://example.org/n"', b"<p:a/>" * 50)).text
    assert safe_xml_root(b"<r xmlns='http://www.legislation.gov.uk/namespaces/legislation' own='1'/>").attrib == {"own": "1"}


def test_a_list_of_more_tags_than_any_list_has_is_refused_unread():
    with pytest.raises(ListRefusal, match="too many tags"):
        parse_gii_toc(b"<items>" + _ITEM + b"<a/>" * 500_001 + b"</items>")
    with pytest.raises(ListRefusal, match="too many tags"):
        parse_gii_toc(b"<items>" + _ITEM + b"<a " + b" ".join(b'a%d=""' % i for i in range(500_000)) + b"/></items>")
    assert parse_gii_toc(TOC).laws


def test_a_page_sent_in_place_of_the_file_is_refused_before_it_is_read(monkeypatch):
    from src.ingest import FetchResult
    from src.law import track

    monkeypatch.setattr(track, "BeautifulSoup", None, raising=False)  # reading it as a page would need this
    html = "<html><body>" + "Wartung. " * 100 + "</body></html>"
    page = FetchResult(requested_url="u", final_url="u", status_code=200, content=html, content_type="text/html",
                       fetched_at=datetime.now(UTC), raw_content=html.encode())
    text, said, _ = _document_text(page, only_format="gii")
    assert text is None and "did not answer with this law's gii file" in said


def test_an_act_of_one_short_paragraph_is_held(db):  # noqa: F811
    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)
    site.acts["gg"] = _zip(
        b"<dokumente><norm><metadaten><langue>Kurzgesetz</langue></metadaten></norm><norm><metadaten><enbez>\xc2\xa7 1</enbez></metadaten>"
        b"<textdaten><text><Content><P>Dieses Gesetz tritt am Tag nach der Verk\xc3\xbcndung in Kraft.</P></Content></text></textdaten></norm></dokumente>"
    )
    collect.collect_due(db, site, now=T0)
    assert (_block(db)["held"], _block(db)["failures"], _block(db)["read_from_file"]) == (1, {}, True)


# ---------------------------------------------------------------------------------------------- waits, and whose failure it was
@pytest.mark.parametrize("what", ["law", "list"])
@pytest.mark.parametrize(
    ("refusal", "wait"),
    [
        (RobotsUnavailable(f"robots.txt for {HOST} could not be determined (unreachable); refusing to fetch"), collect.PAUSE_NO_ANSWER),
        (RobotsDisallowed("robots.txt disallows it"), collect.PAUSE_ROBOTS),
    ],
)
def test_a_proxy_that_is_down_for_a_moment_costs_an_hour_and_a_refusal_a_day(db, what, refusal, wait):  # noqa: F811
    site = _on(db, "all")
    if what == "list":
        site.toc = refusal
        collect.read_list(site, KEY, now=T0)
    else:
        site.acts, site.other = {}, refusal
        collect.collect_due(db, site, now=T0)
    assert _wait(db) == wait


@pytest.mark.parametrize("how", ["fetch mode", "airplane mode, pressed and released"])
def test_the_readers_own_switch_is_not_the_publishers_failure_to_give_its_list(db, how):  # noqa: F811
    site = _on(db, "all")
    real = site.fetch

    def fetch(url, **kw):
        if how == "fetch mode":
            raise TransportChanged("the fetch mode changed")
        activate_kill_switch()
        clear_kill_switch()
        raise FetchFailed("connection reset")

    site.fetch = fetch
    got = collect.read_list(site, KEY, now=T0)
    # The page names the real cause: a changed mode, or airplane mode that is no longer on (the node test reads the words).
    assert (got["offline"], got.get("fetch_mode_changed", False), got.get("released", False)) == (True, how == "fetch mode", how != "fetch mode")
    block = _block(db)
    assert (block["list_error"], block["paused_until"], block["pause_reason"]) == (None, None, None)
    site.fetch = real
    site.asked.clear()
    collect.collect_due(db, site, now=T0 + timedelta(minutes=5))
    assert site.asked, "the next pass goes on"


def test_a_law_being_read_now_is_not_called_a_failure_and_one_a_crash_ended_is(db, monkeypatch):  # noqa: F811
    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)
    seen = []
    real = site.fetch

    def fetch(url, **kw):
        seen.append((_block(db)["failures"], collect.entries(db, KEY, state="failed")["total"]))
        monkeypatch.setattr(collect, "_now", lambda: datetime.now(UTC) + timedelta(hours=1))
        seen.append((_block(db)["failures"], collect.entries(db, KEY, state="failed")["total"]))
        return real(url, **kw)

    site.fetch = fetch
    collect.collect_due(db, site)
    assert seen == [({}, 0), ({"failed": 1}, 1)]


def test_a_dead_site_is_asked_once_in_a_pass_even_right_after_another_site_answered(db):  # noqa: F811
    from src.ingest.pipeline import _note_feed_read

    _note_feed_read()
    old = datetime.now(UTC) - timedelta(days=3)
    for n in range(4):
        db.add(LawDocument(jurisdiction="fr", title=f"Act {n}", url=f"https://gone.test/{n}", watched=True, last_checked_at=old))
    db.commit()
    site = _Site()

    def fetch(url, **kw):
        site.asked.append(url)
        raise FetchFailed(f"cannot resolve host for {url}: [Errno -3] Temporary failure in name resolution")

    site.fetch = fetch
    auto_track_due(db, site, batch=10)
    assert len(site.asked) == 1


def test_a_collection_asks_a_dead_site_once_in_a_pass_and_blames_no_law(db):  # noqa: F811
    from src.ingest.pipeline import _note_feed_read

    site = _on(db, "all")
    _note_feed_read()  # another site answered a moment ago, as in any working pass
    site.acts, site.other = {}, FetchFailed(f"cannot resolve host for https://{HOST}/x: [Errno -3] Temporary failure in name resolution")
    site.asked.clear()
    for hour in range(4):
        collect.collect_due(db, site, now=T0 + timedelta(hours=hour, minutes=hour))
    assert len(site.asked) == 4
    assert _block(db)["pause_reason"] and "failed" not in _block(db)["failures"]


def test_a_long_heading_is_not_kept_once_for_each_section_under_it(db):  # noqa: F811
    import tracemalloc

    from src.law.adapters import Provision
    from src.law.model import provisions_for, store_provisions

    create_lane("law")
    heading = "x" * 1_000_000
    made = (Provision(path=(heading,), number=f"§ {i}", heading=None, text=f"word {i}") for i in range(200))
    with lane_session("law") as lane:
        tracemalloc.start()
        assert store_provisions(lane, document_lane_key="d", revision_lane_key="r", provisions=made) == 200, "refused whole before: one cut address"
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        kept = [p.address for p in provisions_for(lane, "r")]
        assert len(set(kept)) == 200 and max(map(len, kept)) == 512
        store_provisions(lane, document_lane_key="d", revision_lane_key="one", provisions=[Provision("§ 1", None, "t", (heading,))])
        assert provisions_for(lane, "one")[0].address == "x" * 512, "an address no other shares stays as it was stored before"
        lane.rollback()
    assert peak < 60_000_000, "200 MB when each section's address was kept whole"


def test_a_law_a_person_follows_during_its_first_reading_is_not_removed_when_that_fails(db):  # noqa: F811
    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)

    def fetch(url, **kw):
        db.query(LawDocument).filter(LawDocument.url == url).update({"watched": True})
        db.commit()
        raise FetchFailed("server returned HTTP 503")

    site.fetch = fetch
    collect.collect_due(db, site, now=T0)
    assert db.query(LawDocument).count() == 1


def test_no_law_is_named_in_the_log(db, monkeypatch):  # noqa: F811
    said = []
    monkeypatch.setattr(collect, "log_failure", lambda _log, text, *_a, **_k: said.append(text))
    monkeypatch.setattr(collect, "_collect_one", lambda *_a, **_k: 1 / 0)
    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)
    collect.collect_due(db, site, now=T0)
    assert said and not any("gg" in s.split() or "gg " in s for s in said)


# ---------------------------------------------------------------------------------------------- what the screens say
def test_the_first_reading_warning_waits_for_the_publishers_file_and_not_for_a_page(db):  # noqa: F811
    site = _on(db, "picked")
    db.add(LawDocument(jurisdiction="de", title="GG", url=f"{HOST}/gg/BJNR000010949.html", watched=True, baseline_text="Art 1", latest_text="Art 1"))
    db.commit()
    assert (_block(db)["held"], _block(db)["read_from_file"]) == (1, False)
    collect.pick(KEY, "bdsg_2018", True)
    collect.collect_due(db, site, now=T0)
    assert _block(db)["read_from_file"] is True
    assert "if (!b.read_from_file) parts.push(" in (ROOT / "src/static/app-gov-law.js").read_text(encoding="utf-8")


def test_the_laws_are_listed_when_law_db_cannot_be_opened(db, monkeypatch):  # noqa: F811
    from src.api.law import law_documents

    doc = LawDocument(jurisdiction="fr", title="Act", url="https://law.test/1", watched=True, baseline_text="x", latest_text="x")
    db.add(doc)
    db.flush()
    db.add(LawRevision(document_id=doc.id, observed_at=datetime.now(UTC), content_hash="c", size=1, delta_bytes=0, diff="-a\n+b"))
    other = LawDocument(jurisdiction="de", title="Collected", url="https://law.test/2", watched=False, baseline_text="x", latest_text="x")
    db.add(other)
    db.flush()
    db.add(LawRevision(document_id=other.id, observed_at=datetime.now(UTC), content_hash="d", size=1, delta_bytes=0, diff="-a\n+b"))
    db.commit()

    def broken(_session):
        raise OSError("file is not a database")

    monkeypatch.setattr(collect, "collected_ids", broken)
    out = law_documents(db=db)
    assert (len(out["documents"]), out["collected"], out["collected_unread"]) == (2, 0, True)
    assert producers.law_new_text(db)[0].signal["followed"] == 1


def test_the_flagged_total_counts_what_the_flagged_list_shows(db):  # noqa: F811
    from src.api.law import law_changes

    doc = LawDocument(jurisdiction="fr", title="Act", url="https://law.test/1", watched=True, baseline_text="x", latest_text="x")
    db.add(doc)
    db.flush()
    for n in range(3):  # stored before the flag for a reordered text existed
        db.add(LawRevision(document_id=doc.id, observed_at=datetime.now(UTC), content_hash=f"c{n}", size=1, delta_bytes=0, diff=REORDER_ONLY_DIFF))
    db.commit()
    out = law_changes(flagged_only=True, limit=2, db=db)
    assert (len(out["changes"]), out["total"]) == (2, 3)


def test_deleting_the_shelf_of_law_copies_says_that_followed_laws_come_back():
    js = (ROOT / "src/static/app-sources.js").read_text(encoding="utf-8")
    assert js.count("${_isLawLane(s)})") == 2 and "A law you still follow or collect puts its copy back" in js


# ---------------------------------------------------------------------------------------------- the figures about days, and their evidence
@pytest.fixture()
def library(tmp_path):
    eng, s = _library(tmp_path / "x.db", laws=0)
    now, ex = datetime.now(UTC), BaselineExtractor()
    for i in range(6):
        a = Article(url=f"https://b.test/p{i}", canonical_url=f"https://b.test/p{i}", source_id=1 + i % 2, title=f"News {i}", hash=f"p{i}", language="en",
                    content="The patent lawsuit about a patent went to court. Patent owners reacted.", published_at=now - timedelta(days=2), created_at=now)
        s.add(a)
        s.flush()
        index_article(s, a, extractor=ex)
    for i in range(25):
        doc = LawDocument(jurisdiction="de", country="de", title=f"Patent act {i}", url=f"https://law.test/pat{i}", language="en", watched=False,
                          latest_text=f"Every patent is granted by the office. Patent {i} protection. The patent owner {i}.")
        s.add(doc)
        s.commit()
        sync_law_to_corpus(s, doc, extractor=ex)
    s.commit()
    yield s
    s.close()
    eng.dispose()


def test_a_card_whose_figure_leaves_the_laws_out_shows_none_as_its_evidence(library):
    kw = q.resolve_keyword(library, "patent", exact=True)
    rows = producers._articles_for_term(library, kw.id, days=21, limit=40)
    assert len(rows) == 6 and all(a.title.startswith("News") for a, _source in rows)
    said = q.context(library, "patent", limit=20, laws=False)["mentions"]
    assert len(said) == 6 and all(m["title"].startswith("News") for m in said)
    assert len(q.context(library, "patent", limit=20)["mentions"]) == 20, "the keyword's own page still shows every article"
    source = (ROOT / "src/briefing/producers.py").read_text(encoding="utf-8")
    assert 'q.context(session, term["term"], limit=20, laws=False)' in source


@pytest.mark.skipif(not columnar.duckdb_available(), reason="duckdb not installed (optional [columnar] extra)")
def test_the_ranking_asks_for_a_few_rows_first_and_is_the_same(library, monkeypatch):
    monkeypatch.setenv("OO_COLUMNAR_SERVE", "1")
    con = columnar.connect(passphrase=None)
    columnar.build_keyword_daily(con, library)
    rollup_serve._STATE.update(con=con, bind=library.get_bind(), built_at=time.time())
    monkeypatch.setattr(rollup_serve, "_maybe_refresh", lambda _s: None)
    lo = date.today() - timedelta(days=7)
    assert len(law_slice.law_window_counts(library, lo=lo, hi=date.max)) > 5, "the premise"
    asked = []
    real = columnar.windowed_top_terms_raw

    def spy(con, **kw):
        asked.append(kw["limit"])
        return real(con, **kw)

    monkeypatch.setattr(columnar, "windowed_top_terms_raw", spy)
    every = rollup_serve.windowed_rows(library, days=7, limit=500)
    for n in (1, 2, 3, 5, 8):
        asked.clear()
        got = rollup_serve.windowed_rows(library, days=7, limit=n)
        assert [r["mentions"] for r in got] == [r["mentions"] for r in every[:n]], n
        assert asked[0] <= n * 4


def test_each_window_counts_the_laws_of_its_own_days(library):
    old = date.today() - timedelta(days=100)
    from src.database.models import Source

    laws = library.query(Article).join(Source, Source.id == Article.source_id).filter(Source.domain.like("%law%")).all()
    assert len(laws) == 25
    for a in laws[:2]:
        a.created_at, a.published_at = datetime(old.year, old.month, old.day, tzinfo=UTC), None
    library.commit()
    out = {"windows": [{"window_days": 7, "baseline_days": 30}, {"window_days": 30, "baseline_days": 90}]}
    q.annotate_trending_undated(library, out)
    assert [w["law_texts_left_out"] for w in out["windows"]] == [23, 25]
    assert out["law_texts_left_out"] == 25, "a view of every window says the longest one's"


def test_the_observatory_says_how_many_laws_its_trends_leave_out(library):
    from src.analytics.observatory import observatory_payload

    assert observatory_payload(library)["law_texts_left_out"] == 25


def test_one_section_named_twice_is_stored_as_it_was(db):  # noqa: F811
    from src.law.adapters import Provision
    from src.law.model import provisions_for, store_provisions

    create_lane("law")
    long, twice = "x" * 600, "y" * 512
    with lane_session("law") as lane:
        store_provisions(lane, document_lane_key="d", revision_lane_key="r", provisions=[Provision("1", None, "t", (long,))] * 2)
        assert [p.address for p in provisions_for(lane, "r")] == ["x" * 512]
        made = [Provision(twice, None, "a"), Provision("1", None, "b", (twice,))]  # one is the whole beginning of the other
        assert store_provisions(lane, document_lane_key="d", revision_lane_key="s", provisions=made) == 2
        lane.rollback()


def test_every_view_of_one_window_shows_that_windows_count():
    for name, owner in (("app-home.js", "wk"), ("app-corpus.js", "w"), ("simple/simple.js", "w")):
        text = (Path(__file__).resolve().parent.parent / "src" / "static" / name).read_text(encoding="utf-8")
        assert f"{owner}.law_texts_left_out" in text, name
    assert "ooLawsLeftOutText(w.law_texts_left_out)" in text
