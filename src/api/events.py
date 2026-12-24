"""World-events agenda API (P0): read-only, offline, honest.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Serves the curated events catalog. Fixed-date civic observances get a real
``next_occurrence``; movable summits carry ``confirmed: false`` and link to the
official source for the precise date. No fabricated dates. The catalog itself
is offline; the ONLY network here is the operator-initiated feed verify/import
below, which goes through the ethical fetcher (fail-closed, kill-switch aware).
"""

from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException, Query

from src.monitoring.secret_scrub import http_detail

router = APIRouter(prefix="/api/events", tags=["events"])


# i18n note (fixes a stale-key regression, not a missing translation): this whole
# string is rendered into ONE DOM text node client-side, and OOI18N's DOM walker
# only ever does an EXACT, whole-node match against a locale key (src/static/
# i18n.js's `tr()`) — so every locale file needs a key that is byte-for-byte this
# value, not a paraphrase of it. "Agenda" (not "calendar") is the term the rest of
# the app has used since the tab's rename — the STATIC caveat hardcoded at the top
# of the Agenda tab in index.html already reads "Agenda — major world events" two
# lines above its own caveat, and that header's own wording confirms "calendar" is
# the pre-rename term, not this one. So the fix here is NOT to revert the wording:
# it is built as the same four whole-sentence pieces that index.html's own
# already-translated caveat uses (each of "Fixed civic dates are confirmed.",
# "Summit/meeting dates move each year — follow the official source for the exact
# date." and "Nothing here is fabricated." is an existing, fully-translated ×12
# locale key today) — joined with periods rather than a semicolon so the sentence
# boundaries line up with those keys exactly. Only the first sentence's noun
# actually changed ("calendar" -> "agenda"), which is the one fragment a locale
# agent must newly translate; the other three are copy-paste-ready. See
# `newStrings`/`notFixed` in this fix's report for the precise old/new strings the
# locale agent needs to re-key.
_CAVEAT = (
    "A forward-looking agenda of major recurring events. Fixed civic dates are "
    "confirmed. Summit/meeting dates move each year — follow the official source "
    "for the exact date. Nothing here is fabricated."
)


@router.get("/calendars")
def list_calendars() -> dict:
    """Subscribable calendars (with event counts) + the available filter facets."""
    from src.events.catalog import facets

    return facets()


@router.get("")
def list_events(
    category: str | None = Query(None, description="civic|political|economic|technology"),
    calendar: str | None = Query(None, description="a calendar key, e.g. un_days"),
    country: str | None = Query(None, description="ISO country code, e.g. FR"),
    tag: str | None = Query(None, description="a single tag, e.g. press-freedom"),
    dedup: bool = Query(True, description="collapse the same event seen in several calendars"),
) -> dict:
    """Curated world events matching the given facets, soonest fixed-date first.

    Facets (calendar / country / category / tag) are AND-combined; omit any for a
    wildcard. With ``dedup`` (default), an event appearing in several calendars is
    collapsed into one row that lists its sources (``sources`` / ``also_in``) and flags
    any date disagreement (``date_variants``) rather than hiding it. Subscription itself
    is a client preference (which calendars to show).
    """
    from src.events.catalog import agenda, catalogue_state, load_calendars
    from src.events.dedup import dedup as dedup_events

    items = agenda(category=category, calendar=calendar, country=country, tag=tag)
    if dedup:
        cal_names = {c["key"]: c["name"] for c in load_calendars()}
        items = dedup_events(items, cal_names)
    return {
        "count": len(items),
        "confirmed": sum(1 for e in items if e["confirmed"]),
        "caveat": _CAVEAT,
        # Row 273: whether the curated catalogue was read at all (present / absent / empty / unreadable), so the
        # Agenda can say "not read" instead of drawing an empty month as if nothing were scheduled.
        "catalogue": catalogue_state(),
        "events": items,
    }


# --------------------------------------------------------------------------- #
#  Calendar feed directory (maintainer-supplied aggregation, 2026-06-10):
#  bundled candidates -> explicit verify/import through the ethical fetcher.
#  Families SHOW duplicate providers; nothing is fetched without a click.
# --------------------------------------------------------------------------- #
@router.get("/feeds")
def feed_directory() -> dict:
    """The bundled calendar-feed directory with per-feed verdicts and imports."""
    from src.events.feeds import directory_status

    return directory_status()


@router.post("/feeds/{feed_id}/verify")
def feed_verify(feed_id: str) -> dict:
    """Fetch ONE feed now and record an honest verdict (operator-initiated). A fetch the kill switch refused stores nothing."""
    from src.events.feeds import feed_by_id, verify_feed
    from src.ingest import kill_switch_epoch, stopped_by_field
    from src.safety.fetcher import make_fetcher

    if feed_by_id(feed_id) is None:
        raise HTTPException(status_code=404, detail=f"Unknown feed: {feed_id}")
    epoch = kill_switch_epoch()
    verdict = verify_feed(make_fetcher(), feed_id)
    body: dict = {"feed": feed_id, "verdict": verdict}
    if verdict.get("status") == "skipped_offline":
        body["skipped_offline"] = 1  # the kill switch refused it: no verdict was stored (present ONLY then)
        body.update(stopped_by_field(epoch))  # ... or the fetch mode changed (row 1349)
    return body


@router.post("/feeds/{feed_id}/import")
def feed_import(feed_id: str) -> dict:
    """Fetch ONE feed and import its events under its family (deduplicated
    within the family; every source stays listed)."""
    from src.events.feeds import feed_by_id, import_feed
    from src.safety.fetcher import make_fetcher

    if feed_by_id(feed_id) is None:
        raise HTTPException(status_code=404, detail=f"Unknown feed: {feed_id}")
    try:
        return import_feed(make_fetcher(), feed_id)
    except Exception as exc:  # noqa: BLE001 - surface the refusal honestly
        raise HTTPException(status_code=502, detail=http_detail(exc, limit=300)) from exc


@router.post("/feeds/import-ics")
def feed_import_ics(payload: dict = Body(...)) -> dict:
    """Import a .ics file the user UPLOADED (NO network). The events join the agenda
    (deduped) as a user-owned, removable, excludable calendar. The raw file is parsed
    and discarded — only event title + date (+ uid) are stored."""
    name = str(payload.get("name") or "").strip()
    ics = str(payload.get("ics") or "")
    if not ics.strip():
        raise HTTPException(status_code=400, detail="No .ics content provided.")
    from src.events.feeds import import_ics_text

    try:
        return import_ics_text(name, ics)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc, limit=300)) from exc


@router.post("/feeds/import-url")
def feed_import_url(payload: dict = Body(...)) -> dict:
    """Add a calendar by URL (NETWORK — gated by the UI's ONE consent popup). Fetched
    through the ethical fetcher (robots fail-closed / kill switch / politeness / proxy),
    then imported like an uploaded .ics (deduped, user-owned, removable)."""
    url = str(payload.get("url") or "").strip()
    name = str(payload.get("name") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="No URL provided.")
    from src.events.feeds import import_ics_url
    from src.safety.fetcher import make_fetcher

    try:
        return import_ics_url(make_fetcher(), url, name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc, limit=300)) from exc
    except Exception as exc:  # noqa: BLE001 - surface the fetch refusal honestly
        raise HTTPException(status_code=502, detail=http_detail(exc, limit=300)) from exc


@router.get("/feeds/user")
def feed_list_user() -> dict:
    """The user's own uploaded calendars (removable)."""
    from src.events.feeds import list_user_feeds

    return {"feeds": list_user_feeds()}


@router.delete("/feeds/user/{key}")
def feed_remove_user(key: str) -> dict:
    """Remove a user-uploaded calendar (reversible: re-import the .ics)."""
    from src.events.feeds import remove_user_feed

    try:
        return remove_user_feed(key)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=http_detail(exc)) from exc


@router.get("/imported")
def imported_events(
    family: str | None = Query(None, description="one family key, e.g. holidays-fr"),
    frm: str | None = Query(None, alias="from", description="ISO date lower bound"),
) -> dict:
    """Events imported from verified feeds, soonest first (per-machine data).

    Cross-feed duplicates are collapsed into one row each (the same holiday carried
    by many feeds shows once, listing every source); ``count`` is the collapsed row
    count and ``occurrences`` the raw pre-collapse total, so the merge is transparent.
    """
    from src.events.feeds import imported_agenda

    items = imported_agenda(family=family, frm=frm)
    occurrences = len(imported_agenda(family=family, frm=frm, collapse=False))
    return {"count": len(items), "occurrences": occurrences, "events": items}


@router.get("/deduced")
def deduced_events(
    days_ahead: int = Query(120, ge=1, le=3650),
    min_articles: int = Query(2, ge=1, le=50),
    limit: int | None = Query(
        None, ge=1, le=3651,
        description="at most this many dates; default every date the window holds (row 399)",
    ),
) -> dict:
    """Upcoming dates DEDUCED from article text — the agenda's article-extracted
    events layer. Groups future mentioned-dates with distinct article + source
    counts + the article-id set (so the agenda can open that exact corpus). A
    surfacing gate (``min_articles``) drops single-mention noise; rejected tags are
    excluded. Deduced from text, NEVER a confirmed event; counts only, no score."""
    from src.database.session import session_scope
    from src.timemap import datestore

    with session_scope() as db:
        out = datestore.upcoming_deduced(
            db, days_ahead=days_ahead, min_articles=min_articles, limit=limit
        )
    # R831: these counts are read in src/timemap/datestore.py, which the import hold keeps unchanged, so they cannot take
    # the aggregate slice yet: each event says so (correction proposed for after the hold, docs/ledger row 415).
    for ev in out.get("events") or []:
        ev["may_include_unscreened"] = True
    return out


@router.get("/deduced/ids")
def deduced_event_ids(date: str = Query(..., description="YYYY-MM-DD")) -> dict:
    """Every article id behind ONE deduced date, up to the analysis window's own cap
    (5000), so the agenda opens the exact set its title counts (row 399, invariant 13b).
    Read-only and local: the same rows ``/deduced`` counts."""
    from datetime import date as _date

    from src.database.session import session_scope
    from src.timemap import datestore

    try:
        on = _date.fromisoformat(date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD") from exc
    with session_scope() as db:
        return datestore.deduced_date_article_ids(db, on)


@router.post("/feeds/verify-batch")
def feed_verify_batch(limit: int = Query(25, ge=1, le=100)) -> dict:
    """Verify the next ``limit`` UNCHECKED feeds (operator-initiated, bounded).

    Repeating clicks walk the whole directory politely; verdicts accumulate in
    the per-machine store and the shareable network diagnostics log."""
    from src.events.feeds import load_families, load_verdicts, verify_feed
    from src.ingest import kill_switch_epoch, stopped_by_field
    from src.safety.fetcher import make_fetcher

    verdicts = load_verdicts()
    pending = [
        fd["id"]
        for fam in load_families()
        for fd in fam["feeds"]
        if fd["id"] not in verdicts
    ][:limit]
    fetcher = make_fetcher()
    epoch = kill_switch_epoch()
    results = {fid: verify_feed(fetcher, fid) for fid in pending}
    # A feed the kill switch refused has no verdict (none was stored) and stays unchecked: it is counted apart, not as a result.
    out = {fid: v for fid, v in results.items() if v.get("status") != "skipped_offline"}
    ok = sum(1 for v in out.values() if v.get("status") == "ok")
    body = {"checked": len(out), "ok": ok, "remaining_unchecked": max(
        0, sum(len(f["feeds"]) for f in load_families()) - len(load_verdicts())
    ), "verdicts": out}
    if len(results) != len(out):
        body["skipped_offline"] = len(results) - len(out)  # present ONLY when the kill switch caused it
        body.update(stopped_by_field(epoch))
    return body


@router.get("/astronomy")
def astronomy(year: int = Query(..., ge=1900, le=2200)) -> dict:
    """Lunar phases for the agenda year — computed locally (Meeus ch. 49),
    zero network, with method + accuracy carried on the result (the agenda
    renders them via the hover convention)."""
    from src.events.astronomy import phases_for_year, seasons_for_year

    out = phases_for_year(year)
    seasons = seasons_for_year(year)
    out["seasons"] = seasons["seasons"]
    out["seasons_naming"] = seasons["naming"]
    # The seasons' OWN method and accuracy (the 2026-09-26 leftovers, Y11). The top-level
    # `method` is the MOON's (ch. 49); the agenda's season hover read it for want of any
    # other, so an equinox cited the lunar-phase computation.
    out["seasons_method"] = seasons["method"]
    out["seasons_accuracy"] = seasons["accuracy"]
    return out


@router.get("/climate")
def climate_events() -> dict:
    """Historical climate phenomena (El Niño episodes) from the bundled,
    provenance-carrying dataset. HONESTY: the per-file verification_status
    travels with the data — entries drafted from training knowledge stay
    flagged until the clearnet check against the NOAA CPC ONI table; nothing
    is presented as verified before it is."""
    from pathlib import Path

    import yaml

    path = Path(__file__).resolve().parents[2] / "configs" / "climate_events.yml"
    if not path.exists():
        raise HTTPException(status_code=404, detail="climate dataset not bundled")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    episodes = data.get("el_nino_episodes", [])
    for ep in episodes:
        try:
            sy, sm = (int(x) for x in ep["start"].split("-"))
            ey, em = (int(x) for x in ep["end"].split("-"))
            ep["length_months"] = (ey - sy) * 12 + (em - sm) + 1
        except Exception:  # noqa: BLE001 - a malformed row shows without the derived field
            ep["length_months"] = None
    return {
        "as_of": data.get("as_of"),
        "source": data.get("source"),
        "method": data.get("method"),
        "verification_status": data.get("verification_status"),
        "el_nino_episodes": episodes,
        "count": len(episodes),
    }


@router.get("/astronomy/lunar-series")
def lunar_series(start: str, end: str) -> dict:
    """Daily lunar-phase series (age, illuminated fraction, waxing flag) for
    correlation studies — method + the correlation≠causation caveat ride the
    payload. Bounded to 100 years per request."""
    from datetime import date as _date

    from src.events.astronomy import lunar_phase_series

    try:
        d0, d1 = _date.fromisoformat(start), _date.fromisoformat(end)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc, "bad date: ")) from exc
    if abs((d1 - d0).days) > 36525:
        raise HTTPException(status_code=400, detail="window exceeds 100 years")
    return lunar_phase_series(start, end)
