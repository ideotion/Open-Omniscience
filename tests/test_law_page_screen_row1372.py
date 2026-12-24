"""Rows 1372, 1373, 1374, 1375: a page that is not the law, two laws on one official address, the "Changes" count, a site that
gave no answer.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import sessionmaker

from src.database.models import Article, Base, LawDocument, LawRevision
from src.ingest import FetchFailed, FetchResult, RobotsUnavailable
from src.ingest import pipeline as feed_pipeline
from src.law.page_screen import lost_most_of, notice_kind
from src.law.track import auto_track_due, track_document
from tests._app_engine import app_sqlite_engine

ACT = " ".join(f"Article {i}. Every person shall have the right numbered {i} to liberty and security." for i in range(1, 60))
COOKIES = (
    "Nous utilisons des cookies pour améliorer votre expérience sur ce site et mesurer son audience. Vous pouvez accepter ou refuser "
    "leur dépôt à tout moment. Pour en savoir plus, consultez notre politique de confidentialité et la liste de nos partenaires."
)
MAINTENANCE = (
    "The site is under maintenance. We are carrying out planned work on our servers this evening and the service will be back "
    "tomorrow morning. We apologise for the inconvenience. For urgent questions please write to the helpdesk of the ministry, thank you."
)
#: No wording list knows this one: a short page in a language and with words the screen does not hold.
UNKNOWN_SHORT = "Vefurinn er lokadur i dag vegna breytinga. " * 8


@pytest.fixture(autouse=True)
def _network_not_seen(monkeypatch):
    monkeypatch.setattr(feed_pipeline, "_LAST_FEED_READ_AT", [])


@pytest.fixture()
def db():
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, future=True)()


class _Site:
    """Serves one body per host, or raises what the host is set to raise; counts what it was asked."""

    def __init__(self, body=None):
        self.body, self.asked = body, []

    def fetch(self, url, **_kw):
        self.asked.append(url)
        body = self.body(url) if callable(self.body) else self.body
        if isinstance(body, Exception):
            raise body
        return FetchResult(
            requested_url=url, final_url=url, status_code=200, content=f"<html><body><main><p>{body}</p></main></body></html>",
            content_type="text/html", fetched_at=datetime.now(UTC),
        )


def _doc(db, url="https://gazette.test/act", **kw):
    d = LawDocument(jurisdiction=kw.pop("jurisdiction", "fr"), title=kw.pop("title", "An Act"), url=url, watched=True, **kw)
    db.add(d)
    db.commit()
    return d


# ---------------------------------------------------------------- 1372: the words


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        (COOKIES, "cookie"),
        (MAINTENANCE, "maintenance"),
        ("Just a moment... Checking your browser before accessing the site. " * 3, "bot check"),
        ("Die Seite wurde nicht gefunden. Bitte prüfen Sie die Adresse.", "page-not-found"),
        ("ただいまメンテナンス中です。しばらくお待ちください。", "maintenance"),
    ],
)
def test_a_page_that_says_what_it_is_is_named(text, kind):
    assert notice_kind(text) == kind


@pytest.mark.parametrize(
    "text",
    [
        ACT,
        # real law words about the very same things, short enough to be looked at
        "Section 6. Websites that use cookies. An operator who uses cookies shall ask before storing them: we use cookies is not consent.",
        "§ 4 Wartungsarbeiten an der Anlage sind dem Amt anzuzeigen.",
        "第三条 メンテナンス中の設備については、管理者が届け出なければならない。",
        "المادة 5 تسري أحكام هذا القانون على المعدات قيد الصيانة.",
        COOKIES + " x" * 2000,  # long: not looked at
        "",
    ],
)
def test_a_text_that_may_be_the_law_is_never_named(text):
    assert notice_kind(text) is None


def test_a_cookie_wall_is_never_the_first_text_of_a_law(db):
    doc = _doc(db)
    out = track_document(db, _Site(COOKIES), doc)
    assert out["status"] == "empty" and "cookie page, not the law" in doc.last_status
    assert doc.baseline_text is None and db.query(LawRevision).count() == 0 and db.query(Article).count() == 0
    assert track_document(db, _Site(ACT), doc)["status"] == "baseline"


def test_a_maintenance_page_is_never_an_amendment(db):
    doc = _doc(db)
    track_document(db, _Site(ACT), doc)
    assert track_document(db, _Site(MAINTENANCE), doc)["status"] == "empty"
    assert doc.latest_text.startswith("Article 1.") and db.query(LawRevision).count() == 1
    assert track_document(db, _Site(ACT), doc)["status"] == "unchanged"


# ---------------------------------------------------------------- 1372: the size, in any language


def test_a_page_that_lost_most_of_its_text_waits_for_a_second_reading(db):
    doc = _doc(db)
    track_document(db, _Site(ACT), doc)
    assert notice_kind(UNKNOWN_SHORT) is None and lost_most_of(UNKNOWN_SHORT, ACT)
    first = track_document(db, _Site(UNKNOWN_SHORT), doc)
    assert first["status"] == "empty" and "if the next check reads the same text" in doc.last_status and len(doc.last_status) <= 255
    assert db.query(LawRevision).count() == 1, "nothing is stored on one short answer"
    assert track_document(db, _Site(ACT), doc)["status"] == "unchanged", "the site came back: no trace of an amendment"
    # a law really cut down (a repeal note) reads the same on the next check and is recorded then
    track_document(db, _Site(UNKNOWN_SHORT), doc)
    assert track_document(db, _Site(UNKNOWN_SHORT), doc)["status"] == "changed"
    assert db.query(LawRevision).count() == 2
    # and back: a text already in the history needs no second look
    assert track_document(db, _Site(ACT), doc)["status"] in ("reverted", "changed")


def test_a_different_short_text_starts_the_wait_again(db):
    doc = _doc(db)
    track_document(db, _Site(ACT), doc)
    track_document(db, _Site(UNKNOWN_SHORT), doc)
    assert track_document(db, _Site(UNKNOWN_SHORT + " 14:02"), doc)["status"] == "empty"
    assert db.query(LawRevision).count() == 1


def test_a_normal_amendment_is_recorded_at_once(db):
    doc = _doc(db)
    track_document(db, _Site(ACT), doc)
    assert track_document(db, _Site(ACT + " Article 60. This article is new."), doc)["status"] == "changed"


def test_the_law_that_replaces_a_stored_notice_is_a_first_capture(db, monkeypatch):
    """A store from before the screen holds the cookie wall as the law. The act arriving is no amendment of it."""
    doc = _doc(db)
    monkeypatch.setattr("src.law.track.notice_kind", lambda text: None)
    assert track_document(db, _Site(COOKIES), doc)["status"] == "baseline"
    monkeypatch.undo()
    assert track_document(db, _Site(ACT), doc)["status"] == "baseline"
    old, new = db.query(LawRevision).order_by(LawRevision.id).all()
    assert (new.diff_basis, new.delta_bytes, new.flagged) == ("first", 0, False)
    assert doc.baseline_text == doc.latest_text and doc.baseline_text.startswith("Article 1.")
    assert old.full_text or old.content_hash, "the earlier row stays"
    assert "Article 1." in db.query(Article).one().content
    assert track_document(db, _Site(ACT), doc)["status"] == "unchanged"


# ---------------------------------------------------------------- 1373: two laws, one official address


def test_two_laws_on_one_official_address_are_two_articles(db):
    portal = "https://www.legifrance.test"
    a = _doc(db, url=f"{portal}/codes/civil", title="Code civil", official_url=portal)
    track_document(db, _Site(ACT), a)
    assert db.query(Article).one().canonical_url == portal, "alone on its official address, it keeps it as its key"
    b = _doc(db, url=f"{portal}/codes/penal", title="Code pénal", official_url=portal)
    track_document(db, _Site(ACT.replace("liberty", "a trial")), b)
    track_document(db, _Site(ACT + " Article 60. New."), a)
    arts = {x.title: x for x in db.query(Article).all()}
    assert set(arts) == {"Code civil", "Code pénal"}
    assert "a trial" in arts["Code pénal"].content and "Article 60" in arts["Code civil"].content
    assert arts["Code civil"].canonical_url == a.url and arts["Code pénal"].canonical_url == b.url


def test_the_copy_the_second_law_had_taken_over_goes_back_to_it_and_the_first_gets_its_own(db):
    """A store the fault already touched: one article under the shared address, titled after the last law tracked."""
    portal = "https://www.legifrance.test"
    a = _doc(db, url=f"{portal}/codes/civil", title="Code civil", official_url=portal)
    track_document(db, _Site(ACT), a)
    art = db.query(Article).one()
    art.title = "Code pénal"
    b = _doc(db, url=f"{portal}/codes/penal", title="Code pénal", official_url=portal)
    db.commit()
    track_document(db, _Site(ACT.replace("liberty", "a trial")), b)
    assert db.query(Article).one().id == art.id and art.canonical_url == b.url
    track_document(db, _Site(ACT), a)
    assert {x.title: x.canonical_url for x in db.query(Article).all()} == {"Code civil": a.url, "Code pénal": b.url}


def test_a_saved_page_that_becomes_the_law_copy_is_a_law_text(db):
    from src.analytics.law_slice import law_texts_among
    from src.database.models import KeywordMention, Source

    web = Source(name="Gazette", domain="gazette.test")
    db.add(web)
    db.flush()
    art = Article(url="https://gazette.test/act", canonical_url="https://gazette.test/act", source_id=web.id, title="t", content="old", hash="o")
    db.add(art)
    db.commit()
    track_document(db, _Site(ACT), _doc(db))
    assert db.query(Article).one().source.domain == "law.fr.local" and law_texts_among(db, [art.id])
    assert {m.source_id for m in db.query(KeywordMention).all()} == {art.source_id}


# ---------------------------------------------------------------- 1374: what the "Changes" column counts


def test_a_first_capture_is_not_a_change(db):
    from src.api.law import law_documents

    doc = _doc(db)
    never = _doc(db, url="https://gazette.test/never", title="Never fetched")
    track_document(db, _Site(ACT), doc)

    def row(d):
        return next(x for x in law_documents(db=db)["documents"] if x["id"] == d.id)

    assert (row(doc)["revisions"], row(doc)["changes"]) == (1, 0)
    assert (row(never)["revisions"], row(never)["changes"]) == (0, 0)
    track_document(db, _Site(ACT + " Article 60. New."), doc)
    assert (row(doc)["revisions"], row(doc)["changes"]) == (2, 1)
    # rows from before the column that says "first": the oldest one still is
    for r in db.query(LawRevision).all():
        r.diff_basis = None
    db.commit()
    assert row(doc)["changes"] == 1


# ---------------------------------------------------------------- 1375: a site that gave no answer


def _no_dns(url):
    from src.ingest.fetch_verdict import classify_fetch_failure

    text = f"cannot resolve host for {url}: [Errno -3] Temporary failure in name resolution"
    assert classify_fetch_failure(text) == "dns"
    return FetchFailed(text)


def _stale(db, n, host="gazette.test", **kw):
    return _doc(db, url=f"https://{host}/act{n}", title=f"Act {n}", last_checked_at=datetime.now(UTC) - timedelta(days=3), **kw)


def test_a_name_that_does_not_resolve_is_no_check(db):
    doc = _stale(db, 1)
    before = doc.last_checked_at
    out = track_document(db, _Site(_no_dns), doc)
    assert out["status"] == "error" and out["no_answer"] is True and "fetch error" in doc.last_status
    assert doc.last_checked_at == before


def test_the_day_of_every_law_is_not_spent_on_a_dead_network(db):
    for n in range(12):
        _stale(db, n, host=f"h{n}.test")
    for _ in range(4):
        auto_track_due(db, _Site(_no_dns), batch=5)
    back = auto_track_due(db, _Site(ACT), batch=20)
    assert back["due"] == 12 and back["baselines"] >= 1


def test_a_dead_site_is_that_sites_failure_while_the_network_works_and_never_blocks_the_others(db):
    dead = _stale(db, 1, host="gone.test")
    dead2 = _stale(db, 2, host="gone.test")
    live = _stale(db, 3, host="alive.test")
    site = _Site(lambda u: _no_dns(u) if "gone" in u else ACT)
    tally = auto_track_due(db, site, batch=1)
    assert tally["errors"] == 1, "asked first: nothing yet says the network works"
    assert dead.last_checked_at.date() < datetime.now(UTC).date()
    site.asked.clear()
    tally = auto_track_due(db, site, batch=2)
    assert "alive.test" in "".join(site.asked) and tally["baselines"] == 1, "a site that did not answer waits behind the others"
    assert live.baseline_text
    # the live site has just answered, so the dead one's failure is its own and takes its day
    auto_track_due(db, site, batch=5)
    days = [d.last_checked_at.date() for d in (dead, dead2)]
    assert datetime.now(UTC).date() in days


def test_a_robots_file_that_could_not_be_reached_is_no_check_and_keeps_its_name(db):
    doc = _stale(db, 1)
    before = doc.last_checked_at
    exc = RobotsUnavailable(f"robots.txt for {doc.url} could not be determined (unreachable); refusing to fetch")
    out = track_document(db, _Site(exc), doc)
    assert out["robots"] == "unread" and out["no_answer"] is True and doc.last_checked_at == before


@pytest.mark.parametrize("text", ["HTTP 503 for https://gazette.test/act1", "request error: ('Connection aborted.', BadStatusLine('x'))"])
def test_an_answer_is_a_check(db, text):
    doc = _stale(db, 1)
    before = doc.last_checked_at
    assert "no_answer" not in track_document(db, _Site(FetchFailed(text)), doc)
    assert doc.last_checked_at > before
