"""Row 1234 (R1110): a diagnostics file says a watch fired, never what the person called it or searched for.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The diagnostics archive is made to be sent to someone. Home's cached cards ride in three of its files, and a fired watch's card
names the watch and quotes its query. The counts stay; the person's words do not.
"""
from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from src.briefing import service
from src.briefing.typed_text import (
    FILES_STILL_NAME,
    NAME_LEFT_OUT,
    QUERY_LEFT_OUT,
    without_typed_text,
)
from src.database.models import Article, Base, Source
from tests._app_engine import app_sqlite_engine

NAME, QUERY, SEARCH, BROKEN = "zqwatchname", "zqwatchquery", "zqtypedsearch", "zqbrokensearch"


@pytest.fixture
def client(tmp_path, monkeypatch):
    from src.api.main import app
    from src.database.fts import ensure_fts
    from src.database.session import get_db

    monkeypatch.setattr(service, "_cache_path", lambda: tmp_path / "briefing_cache.json")
    engine = app_sqlite_engine(tmp_path / "w.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    sessions = sessionmaker(bind=engine, future=True)

    def _db():
        d = sessions()
        try:
            yield d
        finally:
            d.close()

    app.dependency_overrides[get_db] = _db
    try:
        with TestClient(app) as c:
            yield c, sessions
    finally:
        app.dependency_overrides.clear()


def _fire(c, sessions) -> None:
    with sessions() as s:
        s.add(Source(id=1, name="S", domain="x.test"))
        s.flush()
        now = datetime.now(UTC)
        for h in ("a1", "a2", "a3"):
            s.add(Article(url=f"https://x.test/{h}", canonical_url=f"https://x.test/{h}", source_id=1, title="T",
                          content="a flood hit the region", hash=h, language="en", published_at=now, created_at=now))
        s.commit()
    body = {"name": f"My {NAME}", "query": f"flood OR {QUERY}", "threshold": 3}
    assert c.post("/api/watches", json=body).status_code == 200
    assert c.post("/api/watches/evaluate").json()["count"] == 1


def test_no_file_of_the_archive_carries_the_watch_or_a_search(client):
    c, sessions = client
    _fire(c, sessions)
    for q in (SEARCH, f"{BROKEN} OR -coal"):
        assert c.get("/api/articles", params={"query": q}).status_code in (200, 400, 422), "a route that reads what was typed"
        assert c.get("/api/search/omni", params={"q": q}).status_code in (200, 400, 422), "a route that reads what was typed"
    with sessions() as s:
        service.refresh_briefing(s)
    home = c.get("/api/briefing").text
    assert NAME in home and QUERY in home, "Home itself still says both"
    got = c.post("/api/diagnostics/all")
    assert got.status_code == 200
    with zipfile.ZipFile(io.BytesIO(got.content)) as z:
        members = {n: z.read(n).decode("utf-8", "replace") for n in z.namelist()}
    found = {n: [w for w in (NAME, QUERY, SEARCH, BROKEN) if w in text.casefold()] for n, text in members.items()}
    assert not {n: w for n, w in found.items() if w}
    for name in ("home-cards.json", "leads-quality.json", "card-audit.json"):
        assert NAME_LEFT_OUT in members[name], f"{name} still reports the watch's card"
    card = next(x for x in json.loads(members["home-cards.json"])["cards"] if x["type"] == "watch_match")
    assert card["n"] == 3 and card["signal"]["value"] == 3 and card["signal"]["query"] == QUERY_LEFT_OUT


def test_the_field_data_cards_file_leaves_them_out(client):
    c, sessions = client
    _fire(c, sessions)
    with sessions() as s:
        service.refresh_briefing(s)
    got = c.post("/api/diagnostics/field-cards")
    assert got.status_code == 200
    with zipfile.ZipFile(io.BytesIO(got.content)) as z:
        members = {n: z.read(n).decode("utf-8", "replace") for n in z.namelist()}
    assert not {n for n, text in members.items() if NAME in text or QUERY in text}
    card = next(x for x in json.loads(members["feed.json"])["cards"] if x["type"] == "watch_match")
    assert NAME_LEFT_OUT in card["title"] and card["signal"]["value"] == 3


@pytest.mark.parametrize("cadence", ["daily", "weekly"])
def test_the_bulletin_preview_leaves_them_out_and_the_bulletin_keeps_them(client, cadence):
    from src.bulletin.facts import layer_a
    from src.bulletin.period import resolve_period

    c, sessions = client
    _fire(c, sessions)
    with sessions() as s:
        own = json.dumps(layer_a(s, resolve_period(cadence)), default=str)
    assert NAME in own and QUERY in own, "the user's own Bulletin still says both"
    got = c.get("/api/diagnostics/bulletin-preview", params={"cadence": cadence})
    assert got.status_code == 200 and got.json()["available"]
    assert NAME not in got.text and QUERY not in got.text
    cards = next(x for x in got.json()["sections"] if x["section"] == "cards")
    row = next(t for t in cards["types"] if t["type"] == "watch_match")["cards"][0]
    assert row["n"] == 3 and row["signal"]["value"] == 3 and QUERY_LEFT_OUT in row["signal_line"]


def test_two_watches_are_not_reported_as_twins_because_their_names_were_left_out():
    from src.briefing import card_quality
    from src.briefing.card_quality import check_feed

    assert card_quality.NAME_LEFT_OUT == NAME_LEFT_OUT

    def fired(n, name, query):
        return {"id": f"w{n}", "type": "watch_match", "title": f"Watch “{name}” matched", "summary": query,
                "signal": {"query": query, "value": 5}, "article_ids": list(range(n, n + 20))}

    real = [fired(0, "river levels upstream", "flood dam"), fired(1, "harvest prices abroad", "grain export port")]
    found = [f["check"] for f in check_feed([without_typed_text(c) for c in real])]
    assert found == [f["check"] for f in check_feed(real)] == ["same_articles"]


OWN, ADDED = "zqtheme", "zqmember"


def _theme_card(name, driver):
    from src.briefing.card import frame, frames_text

    title, summary = [frame("“{name}” is rising in your corpus", name=name)], [frame("“{name}” driven by “{driver}”.", name=name, driver=driver)]
    return {"type": "supergroup_rising", "title": frames_text(title), "summary": frames_text(summary), "n": 40,
            "i18n": {"title": title, "summary": summary}, "signal": {"value": 3.1, "driven_by": driver},
            "trigger": {"plain": "p", "math": [{"label": "Driven by", "value": f"“{driver}” (70% of the recent total)"}]}}


def test_a_theme_of_their_own_is_left_out_of_the_archive(client):
    from src.database.models import KeywordSuperGroup, KeywordSuperGroupMember

    c, sessions = client
    with sessions() as s:
        s.add(KeywordSuperGroup(name=f"My {OWN}", members=[KeywordSuperGroupMember(normalized_term=ADDED)]))
        s.add(KeywordSuperGroup(name="State & government", members=[
            KeywordSuperGroupMember(normalized_term="president", ring_id="president"), KeywordSuperGroupMember(normalized_term=ADDED)]))
        s.commit()
    got = c.post("/api/diagnostics/all")
    with zipfile.ZipFile(io.BytesIO(got.content)) as z:
        members = {n: z.read(n).decode("utf-8", "replace") for n in z.namelist()}
    assert not [n for n, text in members.items() if OWN in text or ADDED in text]
    text = c.get("/api/diagnostics/keywords").text
    assert OWN not in text and ADDED not in text
    themes = json.loads(text)["data"]["supergroups"]
    assert {"name": NAME_LEFT_OUT, "members": [], "members_left_out": 1} in themes
    assert {"name": "State & government", "members": ["president"], "members_left_out": 1} in themes
    assert json.loads(members["manifest.json"])["still_names"] == FILES_STILL_NAME


def test_a_rising_theme_s_card_keeps_a_shipped_name_and_no_other():
    shipped = _theme_card("State & government", "president")
    assert without_typed_text(shipped) is shipped
    own = without_typed_text(_theme_card(OWN, ADDED))
    assert OWN not in json.dumps(own) and ADDED not in json.dumps(own) and own["n"] == 40 and own["signal"]["value"] == 3.1
    added = without_typed_text(_theme_card("State & government", ADDED))
    assert "State & government" in added["title"] and ADDED not in json.dumps(added)
    old = {"type": "supergroup_rising", "title": f"“{OWN}” is rising", "summary": OWN, "signal": {"driven_by": ADDED}}
    assert OWN not in json.dumps(without_typed_text(old)) and ADDED not in json.dumps(without_typed_text(old))


def test_a_theme_card_kept_without_its_frames_or_oddly_shaped():
    row = {k: v for k, v in _theme_card("State & government", "president").items() if k != "i18n"}
    assert without_typed_text(row) is row   # a Bulletin row and the Leads report hold no frames: the title names the theme
    added = without_typed_text({**row, "signal": {"driven_by": ADDED}, "summary": ADDED})
    assert "State & government" in added["title"] and ADDED not in json.dumps(added)
    # seeded by 0.2.0 and no longer in the shipped file: still not the person's word
    old = _theme_card("Money & banking", "deficiency")
    assert without_typed_text(old) is old
    for odd in ({"signal": [OWN]}, {"signal": {"driven_by": [OWN]}}, {"i18n": {"title": OWN, "summary": [None]}}, {"trigger": OWN}):
        got = without_typed_text({**_theme_card(OWN, ADDED), **odd})
        assert got["title"] in (f"“{NAME_LEFT_OUT}” is rising in your corpus", "A theme (name left out) is rising")


def test_a_theme_card_that_opens_a_search_is_reported_without_its_words(client):
    c, _sessions = client
    service._write_cache({"version": service.CACHE_VERSION, "cards": [{**_theme_card(OWN, ADDED), "article_ids": []}]})
    text = c.get("/api/diagnostics/home-cards").text
    assert OWN not in text and ADDED not in text and QUERY_LEFT_OUT in text


def test_the_bulletin_language_report_quotes_no_watch_and_no_own_theme(client, monkeypatch):
    from src.bulletin import store
    from src.monitoring.bulletin_language import sample_edition

    query = f"{OWN} AND {ADDED}"
    cards = [{"title": f"Watch “{OWN}” matched", "summary": f"Your watch for “{query}” now matches 3 articles.", "signal": {}, "n": 3}]
    themes = [{"title": f"“{OWN}” is rising in your corpus", "summary": f"“{OWN}” now makes up 3%", "signal": {"driven_by": ADDED}, "signal_line": ADDED, "n": 4}]
    section = {"section": "cards", "types": [{"type": "watch_match", "cards_found": 1, "cards_shown": 1, "cards": cards},
                                             {"type": "supergroup_rising", "cards_found": 1, "cards_shown": 1, "cards": themes}]}
    edition = sample_edition()
    edition = {**edition, "sections": [s for s in edition["sections"] if s.get("section") != "cards"] + [section]}
    monkeypatch.setattr(store, "list_editions", lambda: [{"filename": "e.json"}])
    monkeypatch.setattr(store, "read_edition", lambda name: edition)
    got = client[0].get("/api/diagnostics/bulletin-language")
    assert got.status_code == 200 and got.json()["measured"].startswith("newest persisted edition")
    assert "left out of this file" in got.text and OWN not in got.text and ADDED not in got.text
    assert OWN in json.dumps(edition)   # the saved edition itself is not touched


def test_the_backup_check_s_plan_says_how_many_watches_differ_and_not_which(client, tmp_path, monkeypatch):
    from src.monitoring import p0_validation

    differs = [{"name": OWN, "incoming_query": ADDED, "local_query": f"{ADDED} OR x"}]
    plan = {"watches": {"new": 0, "duplicate": 1, "conflict": 1, "conflicts": differs}, "articles": {"new": 2, "duplicate": 3, "conflict": 0}}
    saved = {"checks": {"p0_2_restore": {"verdict": "pass", "measurements": {"plan": plan}}}}   # as written before the fix
    (tmp_path / "oo-p0-validation-20261224-000000.json").write_text(json.dumps(saved), encoding="utf-8")
    monkeypatch.setattr(p0_validation, "_report_dir", lambda: tmp_path)
    got = client[0].get("/api/diagnostics/p0-validation/last")
    assert got.json()["available"] is True and OWN not in got.text and ADDED not in got.text
    kept = got.json()["checks"]["p0_2_restore"]["measurements"]["plan"]
    assert kept["watches"] == {"new": 0, "duplicate": 1, "conflict": 1, "conflicts": [], "conflicts_left_out": 1}
    assert kept["articles"] == plan["articles"]


def test_a_theme_card_whose_signal_does_not_name_its_driver_is_read_from_its_frames():
    card = {**_theme_card("State & government", ADDED), "signal": None}
    assert ADDED not in json.dumps(without_typed_text(card))
    for frames in card["i18n"].values():
        for fr in frames:
            fr["v"].pop("driver", None)
    alone = without_typed_text({**card, "title": "t", "summary": "s"})   # only the trigger's row names it
    assert ADDED not in json.dumps(alone) and "State & government" in alone["title"]


def test_the_page_says_what_the_files_still_name():
    page = (Path(__file__).resolve().parents[1] / "src/static/index.html").read_text(encoding="utf-8")
    assert f'id="shared-files-note" class="small card-caveat" style="margin:4px 0 0">{FILES_STILL_NAME}</p>' in page


def test_every_other_card_is_handed_back_as_it_is():
    card = {"type": "rising_now", "title": "query", "signal": {"query": "the app's own"}}
    assert without_typed_text(card) is card


def test_the_alert_card_keeps_its_hazards_and_leaves_the_watch_name_out():
    hazard = {"title": "Watch: high water on the river", "url": "https://hazards.example/1", "source": "GDACS"}
    card = {"type": "severity_alert", "n": 2, "evidence": [hazard, {"title": f"Watch: {NAME}", "url": "/#home", "source": None}]}
    out = without_typed_text(card)
    assert out["evidence"] == [hazard, {"title": f"Watch: {NAME_LEFT_OUT}", "url": "/#home", "source": None}] and out["n"] == 2


def test_an_older_cached_card_without_frames_loses_its_words_too():
    old = {"type": "watch_match", "title": f"Watch “{NAME}” matched", "summary": QUERY, "signal": {"query": QUERY, "value": 4}}
    out = without_typed_text(old)
    assert NAME not in json.dumps(out) and QUERY not in json.dumps(out) and out["signal"]["value"] == 4
    assert old["summary"] == QUERY, "Home's own copy is not changed"
