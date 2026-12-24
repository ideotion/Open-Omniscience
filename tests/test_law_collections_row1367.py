"""Row 1367 (R1179): collecting a country's laws from the publisher's own list.

The list is an excerpt of the publisher's genuine file and the acts are genuine excerpts (``tests/fixtures/law/PROVENANCE.md``); the
site is a stand-in that serves them. Nothing here shows that the live site answers this way.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import io
import re
import subprocess
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from src.database.models import Article, Base, LawDocument, LawRevision
from src.ingest import (
    CrawlDelayDeferred,
    FetchFailed,
    FetchResult,
    RobotsDisallowed,
    activate_kill_switch,
    clear_kill_switch,
)
from src.law import collect
from src.law.lists import COLLECTIONS, ListRefusal, german_kind, parse_gii_toc
from src.versioned import store
from tests._app_engine import app_sqlite_engine

FIX = Path(__file__).parent / "fixtures" / "law"
TOC = (FIX / "lists" / "gii-toc_excerpt.xml").read_bytes()
KEY = "de-gii"
HOST = "https://www.gesetze-im-internet.de"
T0 = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


def _zip(xml: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("BJNR.xml", xml)
    return out.getvalue()


GG, BDSG = _zip((FIX / "gii" / "gg_excerpt.xml").read_bytes()), _zip((FIX / "gii" / "bdsg_2018_excerpt.xml").read_bytes())


class _Site:
    """The publisher: a list, some acts, and for every other act the same page ``other`` (or what it raises)."""

    def __init__(self, toc: bytes | Exception = TOC, other: bytes | Exception = b"<html><body>" + b"Wartungsarbeiten. " * 40 + b"</body></html>"):
        self.toc, self.other, self.acts, self.asked = toc, other, {"gg": GG, "bdsg_2018": BDSG}, []

    def fetch(self, url, *, require_html=True, keep_bytes=False, **_kw):
        self.asked.append(url)
        body = self.toc if url.endswith("/gii-toc.xml") else self.acts.get(url.split("/")[3], self.other)
        if isinstance(body, Exception):
            raise body
        kind = "application/zip" if body[:2] == b"PK" else "text/html" if body[:5] == b"<html" else "text/xml"
        return FetchResult(
            requested_url=url, final_url=url, status_code=200, content=body.decode("utf-8", "replace"), content_type=kind,
            fetched_at=datetime.now(UTC), raw_content=body if keep_bytes else None,
        )


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setattr("src.paths.data_dir", lambda: tmp_path)
    monkeypatch.setattr("src.ingest.pipeline._LAST_FEED_READ_AT", [])
    store.dispose_all()
    clear_kill_switch()
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, future=True)()
    clear_kill_switch()
    store.dispose_all()


def _block(db):
    return collect.report(db)["collections"][0]


# --------------------------------------------------------------------- the list


def test_the_genuine_list_is_read_and_its_addresses_are_upgraded_not_changed():
    parsed = parse_gii_toc(TOC)
    laws = {x.key: x for x in parsed.laws}
    assert len(parsed.laws) == 16 and parsed.unreadable == 0
    assert laws["gg"].title == "Grundgesetz für die Bundesrepublik Deutschland" and laws["gg"].url == f"{HOST}/gg/xml.zip"
    assert laws["bgb"].kind == "act" and laws["bimschv_1_2010"].kind == "regulation"


@pytest.mark.parametrize(
    ("title", "kind"),
    [
        ("Zivilprozessordnung", "act"), ("Bundeshaushaltsordnung", "act"), ("Grundstücksverkehrsordnung", "act"),
        ("Straßenverkehrs-Zulassungs-Ordnung", "regulation"), ("Geschäftsordnung des Bundesrates", "regulation"), ("Verordnung zur Durchführung des Gesetzes über X", "regulation"),
        ("Gesetz zu dem Abkommen vom 24. September 1997", "act"), ("Bekanntmachung über Bundesmünzen", "regulation"),
        ("Abkommen über Soziale Sicherheit", "treaty"), ("Proklamation des Bundespräsidenten", "other"),
    ],
)
def test_the_kind_is_read_from_the_first_word_that_says_it(title, kind):
    assert german_kind(title) == kind


def _item(link: str, title: str = "Ein Gesetz") -> bytes:
    return f"<item><title>{title}</title><link>{link}</link></item>".encode()


@pytest.mark.parametrize(
    "link",
    [
        "http://evil.test/gg/xml.zip", "http://www.gesetze-im-internet.de.evil.test/gg/xml.zip", "http://www.gesetze-im-internet.de/gg/../a/xml.zip",
        "http://www.gesetze-im-internet.de@evil.test/gg/xml.zip", "file:///etc/passwd", "http://www.gesetze-im-internet.de/gg/xml.zip?u=1",
        "http://www.gesetze-im-internet.de:8080/gg/xml.zip", "",
    ],
)
def test_an_address_that_is_not_an_act_on_the_publishers_host_is_counted_and_never_kept(link):
    parsed = parse_gii_toc(b"<items>" + _item(link) + _item("http://www.gesetze-im-internet.de/_ag/xml.zip") + b"</items>")
    assert [x.key for x in parsed.laws] == ["_ag"] and parsed.unreadable == 1


@pytest.mark.parametrize(
    "body",
    [
        b"<html><body>Wartung</body></html>", b"not xml", b"<items></items>", b"",
        b'<!DOCTYPE items [<!ENTITY a "aaaa">]><items><item><title>&a;</title><link>x</link></item></items>',
    ],
)
def test_what_is_not_the_list_is_refused(body):
    with pytest.raises(ListRefusal):
        parse_gii_toc(body)


# --------------------------------------------------------------------- reading it


def test_reading_the_list_reads_no_law_and_turns_nothing_on(db):
    site = _Site()
    assert _block(db)["listed"] is None, "nothing is counted before the list was read"
    got = collect.read_list(site, KEY, now=T0)
    assert (got["status"], got["listed"], got["added"]) == ("read", 16, 16) and site.asked == [f"{HOST}/gii-toc.xml"]
    block = _block(db)
    assert (block["listed"], block["held"], block["collecting"]) == (16, 0, False)
    assert collect.collect_due(db, site, now=T0) == {} and len(site.asked) == 1 and db.query(LawDocument).count() == 0


def test_a_list_in_airplane_mode_asks_nothing(db):
    activate_kill_switch()
    site = _Site()
    assert collect.read_list(site, KEY)["offline"] is True and site.asked == [] and not store.lane_exists("law")


def test_a_refused_list_says_why_and_waits(db):
    site = _Site(toc=RobotsDisallowed("robots.txt disallows it"))
    assert collect.read_list(site, KEY, now=T0)["status"] == "error"
    block = _block(db)
    assert "robots.txt" in block["list_error"] and block["paused_until"] and block["listed"] is None
    with pytest.raises(collect.CollectError):
        collect.start(KEY, "acts")


def test_a_list_cut_short_never_unlists_the_laws_until_a_second_one_agrees(db):
    collect.read_list(_Site(), KEY, now=T0)
    short = _Site(toc=b"<items>" + _item("http://www.gesetze-im-internet.de/gg/xml.zip") + b"</items>")
    assert collect.read_list(short, KEY, now=T0 + timedelta(days=7))["status"] == "held-back"
    assert _block(db)["listed"] == 16 and "second reading" in _block(db)["list_error"]
    got = collect.read_list(short, KEY, now=T0 + timedelta(days=8))
    assert (got["status"], got["no_longer_listed"]) == ("read", 15) and _block(db)["listed"] == 1
    assert collect.entries(db, KEY, state="unlisted")["total"] == 15, "kept, and said to be no longer listed"
    assert collect.read_list(_Site(), KEY, now=T0 + timedelta(days=15))["added"] == 0 and _block(db)["listed"] == 16


# --------------------------------------------------------------------- collecting


def _on(db, scope="acts", site=None):
    site = site or _Site()
    collect.read_list(site, KEY, now=T0)
    collect.start(KEY, scope, now=T0)
    site.asked.clear()
    return site


def test_a_pass_reads_acts_through_the_german_reader_and_counts_them_held(db):
    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)
    collect.pick(KEY, "bdsg_2018", True)
    assert collect.collect_due(db, site, now=T0) == {"asked": 2, "held": 2, "changed": 0, "failed": 0}
    assert sorted(site.asked) == [f"{HOST}/bdsg_2018/xml.zip", f"{HOST}/gg/xml.zip"]
    doc = db.query(LawDocument).filter(LawDocument.url == f"{HOST}/gg/xml.zip").one()
    assert (doc.country, doc.language, doc.watched, doc.official_url) == ("de", "de", False, f"{HOST}/gg/")
    assert doc.enacted_on and "Würde des Menschen" in doc.latest_text
    assert {a.title for a in db.query(Article).all()} == {"Grundgesetz für die Bundesrepublik Deutschland", "Bundesdatenschutzgesetz"}
    block = _block(db)
    assert (block["held"], block["waiting"], block["picked"]) == (2, 0, 2) and block["average_text_bytes"] > 0
    assert collect.collected_ids(db) == {d.id for d in db.query(LawDocument).all()}
    # nothing is due until the month is over, then the held laws are read again and an unchanged one is no change
    site.asked.clear()
    assert collect.collect_due(db, site, now=T0 + timedelta(days=5))["asked"] == 0 and site.asked == []
    for d in db.query(LawDocument).all():
        d.last_checked_at = T0 - timedelta(days=40)
    db.commit()
    assert collect.collect_due(db, site, now=T0 + timedelta(days=5)) == {"asked": 2, "held": 0, "changed": 0, "failed": 0}
    assert db.query(LawRevision).count() == 2


def test_a_web_page_is_never_stored_as_a_law_and_three_in_a_row_end_the_pass(db):
    site = _on(db, "all")
    site.acts = {}
    out = collect.collect_due(db, site, now=T0)
    assert out == {"asked": 3, "held": 0, "changed": 0, "failed": 3} and len(site.asked) == 3
    assert db.query(LawDocument).count() == 0 and db.query(Article).count() == 0, "a law that gave no text leaves nothing behind"
    block = _block(db)
    assert block["failures"] == {"not-the-law": 3} and "in a row" in block["pause_reason"]
    site.asked.clear()
    collect.collect_due(db, site, now=T0 + timedelta(minutes=30))
    assert site.asked == [], "the publisher is left alone for the pause"
    collect.collect_due(db, site, now=T0 + timedelta(hours=2))
    assert len(site.asked) == 3 and not {f"{HOST}/1-dm-goldm_nzg/xml.zip"} & set(site.asked), "the ones that failed wait a day, the next ones are asked"


@pytest.mark.parametrize(
    ("exc", "outcome", "asked", "hours"),
    [
        # A rule can name one address alone, so one refusal is that law's. Three in a row are the site's answer.
        (RobotsDisallowed(f"robots.txt disallows {HOST}/x"), "robots", 3, 24),
        (FetchFailed(f"cannot resolve host for {HOST}/x: [Errno -3] Temporary failure in name resolution"), "no-answer", 1, 1),
    ],
)
def test_a_refusal_or_silence_stops_the_pass(db, exc, outcome, asked, hours):
    site = _on(db, "acts")
    site.acts, site.other = {}, exc
    assert collect.collect_due(db, site, now=T0)["asked"] == asked and len(site.asked) == asked
    block = _block(db)
    assert block["failures"] == {outcome: asked}
    assert datetime.fromisoformat(block["paused_until"]) - T0 == timedelta(hours=hours)


def test_a_host_that_asks_us_to_wait_costs_no_law_its_turn(db):
    site = _on(db, "acts")
    site.acts, site.other = {}, CrawlDelayDeferred("Crawl-delay 30 s", netloc="www.gesetze-im-internet.de", delay_s=30.0, not_before=0.0)
    assert collect.collect_due(db, site, now=T0)["asked"] == 0
    assert _block(db)["failures"] == {} and _block(db)["paused_until"] is None


def test_airplane_mode_pressed_in_the_middle_ends_the_pass_and_blames_no_law(db):
    site = _on(db, "acts")

    class _Stop(_Site):
        def fetch(self, url, **kw):
            self.asked.append(url)
            activate_kill_switch()
            raise FetchFailed("connection reset")

    stop = _Stop()
    collect.collect_due(db, stop, now=T0)
    assert len(stop.asked) == 1 and _block(db)["failures"] == {} and db.query(LawDocument).count() == 0
    clear_kill_switch()
    assert collect.collect_due(db, site, now=T0)["asked"] >= 1


def test_the_scope_decides_and_stopping_stops(db):
    site = _on(db, "acts")
    assert _block(db)["waiting"] == _block(db)["kinds"]["act"]["listed"] < 16
    collect.start(KEY, "all", now=T0)
    assert _block(db)["waiting"] == 16
    collect.stop(KEY)
    assert collect.collect_due(db, site, now=T0) == {} and site.asked == []
    with pytest.raises(collect.CollectError):
        collect.start(KEY, "everything")
    with pytest.raises(collect.CollectError):
        collect.pick(KEY, "no-such-law", True)


def test_a_law_already_tracked_one_by_one_is_held_and_stays_the_daily_trackings(db):
    doc = LawDocument(jurisdiction="de", title="GG", url=f"{HOST}/gg/BJNR000010949.html", watched=True, baseline_text="x", baseline_hash="h")
    db.add(doc)
    db.commit()
    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)
    assert collect.collect_due(db, site, now=T0)["asked"] == 0
    assert _block(db)["held"] == 1 and collect.collected_ids(db) == set()


def test_the_list_is_read_again_after_a_week_not_before(db):
    site = _on(db, "picked")
    collect.collect_due(db, site, now=T0 + timedelta(days=6))
    assert site.asked == []
    assert collect.collect_due(db, site, now=T0 + timedelta(days=7))["list_read"] == 1 and site.asked == [f"{HOST}/gii-toc.xml"]


def test_collected_laws_are_left_out_of_the_news_figures(db):
    from src.analytics.law_slice import law_texts_among

    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)
    collect.collect_due(db, site, now=T0)
    assert law_texts_among(db, [a.id for a in db.query(Article).all()]) == 1


# --------------------------------------------------------------------- the routes and the screens' data


def test_the_routes_ask_for_consent_and_name_airplane_mode(db, monkeypatch):
    from fastapi import HTTPException

    from src.api import law_collections as api

    site = _Site()
    monkeypatch.setattr("src.safety.fetcher.make_fetcher", lambda *a, **k: site)
    for call in (
        lambda: api.read_law_list(KEY, api._ConsentBody(), db=db),
        lambda: api.start_law_collection(KEY, api._StartBody(scope="acts"), db=db),
    ):
        with pytest.raises(HTTPException) as err:
            call()
        assert err.value.status_code == 400 and site.asked == []
    with pytest.raises(HTTPException) as err:
        api.start_law_collection(KEY, api._StartBody(scope="acts", consent=True), db=db)
    assert err.value.status_code == 409, "the list comes first"
    activate_kill_switch()
    with pytest.raises(HTTPException) as err:
        api.read_law_list(KEY, api._ConsentBody(consent=True), db=db)
    assert err.value.status_code == 409 and site.asked == []
    clear_kill_switch()
    out = api.read_law_list(KEY, api._ConsentBody(consent=True), db=db)
    assert out["result"]["status"] == "read" and out["collections"][0]["listed"] == 16
    assert api.start_law_collection(KEY, api._StartBody(scope="picked", consent=True), db=db)["collections"][0]["collecting"] is True
    assert api.pick_law(KEY, api._PickBody(entry="gg"))["picked"] is True
    page = api.law_list_entries(KEY, q="grundgesetz", state="all", limit=50, offset=0, db=db)
    assert [e["key"] for e in page["entries"]] == ["gg"] and page["entries"][0]["picked"] is True
    assert api.stop_law_collection(KEY, db=db)["collections"][0]["collecting"] is False
    with pytest.raises(HTTPException) as err:
        api.stop_law_collection("fr-legi", db=db)
    assert err.value.status_code == 404


def test_the_list_of_single_laws_leaves_the_collected_ones_to_their_own_list(db, monkeypatch):
    import src.api.law as law_api
    from src.law.coverage import law_coverage_report

    site = _on(db, "picked")
    collect.pick(KEY, "gg", True)
    collect.collect_due(db, site, now=T0)
    db.add_all([LawDocument(jurisdiction="fr", title=f"L{i}", url=f"https://x.test/{i}", watched=i > 0) for i in range(3)])
    db.commit()
    out = law_api.law_documents(jurisdiction=None, db=db)
    assert (out["total"], out["collected"], len(out["documents"])) == (3, 1, 3)
    assert all(d["has_baseline"] is False for d in out["documents"])
    monkeypatch.setattr(law_api, "DOCUMENTS_SHOWN", 2)
    out = law_api.law_documents(jurisdiction=None, db=db)
    assert out["total"] == 3 and [d["title"] for d in out["documents"]] == ["L1", "L2"], "the tracked ones first, and the total said"
    rep = law_coverage_report(db, enumerations={})
    assert "de" in rep["floor"]["by_state"]["tracked"] and rep["baselined"] == 1


def test_a_restore_brings_neither_the_list_nor_the_choice(db):
    """Collecting is this machine's own network activity: a backup from another one never turns it on."""
    from src.backup import lane_merge

    assert not {"law_collections", "law_list_entries"} & lane_merge._READ_TABLES
    assert set(COLLECTIONS) == {"de-gii"}, "a country is added only with genuine files read for its list and its acts (R1179 (1))"


def test_a_law_named_by_what_was_typed_comes_before_one_that_mentions_it(db):
    collect.read_list(_Site(), KEY, now=T0)
    titles = [e["title"] for e in collect.entries(db, KEY, q="grundgesetz")["entries"]]
    assert titles[0] == "Grundgesetz für die Bundesrepublik Deutschland"


def test_the_screen_in_node():
    proc = subprocess.run(  # noqa: S603
        ["node", str(Path(__file__).with_name("law_collections_node_test.js"))],  # noqa: S607
        capture_output=True, text=True, encoding="utf-8", check=False, timeout=120,
    )
    assert proc.returncode == 0 and "OK" in proc.stdout, proc.stdout + proc.stderr


def test_the_screen_offers_the_countries_this_build_can_collect():
    """The coverage list's "collect its laws" link and the collections it leads to."""
    js = (Path(__file__).parents[1] / "src" / "static" / "app-living.js").read_text(encoding="utf-8")
    named = re.search(r"_LAW_COLLECT_COUNTRIES = new Set\(\[([^\]]*)\]\)", js)
    assert named and set(re.findall(r'"(\w+)"', named.group(1))) == {c.country for c in COLLECTIONS.values()}
