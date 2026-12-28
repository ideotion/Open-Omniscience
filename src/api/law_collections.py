"""Collecting a country's laws from the publisher's own list: the routes (row 1367, R1179). The work is in ``src/law/collect.py``.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Two routes lead to a request to the publisher, and both refuse without ``consent: true``: reading its list (which happens at once) and
turning collecting on (which makes every later collection pass ask for a few laws). Airplane mode refuses the first by name.
Picking a law asks for nothing itself; while collecting is on, a later pass reads it under the consent given for this publisher.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from src.database.session import get_db
from src.monitoring.secret_scrub import record_text

router = APIRouter(prefix="/api/law/collections", tags=["law"])


class _ConsentBody(BaseModel):
    consent: bool = False


class _StartBody(_ConsentBody):
    scope: str = Field("acts", max_length=16)


class _PickBody(BaseModel):
    entry: str = Field(..., min_length=1, max_length=200)
    picked: bool = True


def _known(key: str) -> None:
    from src.law.lists import COLLECTIONS

    if key not in COLLECTIONS:
        raise HTTPException(status_code=404, detail="This build has no reader for that publisher's list.")


@router.get("")
def law_collections(db: Session = Depends(get_db)) -> dict:
    """The publishers this build can collect from, what each list named and what is held. Local: nothing is asked of anyone."""
    from src.law.collect import report

    return report(db)


@router.post("/{key}/list")
def read_law_list(key: str, body: _ConsentBody, db: Session = Depends(get_db)) -> dict:
    """Ask the publisher for its list of laws, once (EGRESSES). No law is read by it."""
    from src.ingest import kill_switch_active
    from src.ingest.fetch_verdict import NETWORK_REFUSED
    from src.law.collect import read_list, report
    from src.safety.fetcher import make_fetcher

    _known(key)
    if kill_switch_active():
        raise HTTPException(status_code=409, detail=NETWORK_REFUSED)
    if not body.consent:
        raise HTTPException(status_code=400, detail="consent required: this sends a request to the publisher")
    return {"result": read_list(make_fetcher(), key), **report(db)}


@router.post("/{key}/start")
def start_law_collection(key: str, body: _StartBody, db: Session = Depends(get_db)) -> dict:
    """Turn collecting on: later collection passes read a few of these laws each, and the list again every week."""
    from src.law.collect import CollectError, report, start

    _known(key)
    if not body.consent:
        raise HTTPException(status_code=400, detail="consent required: collection passes will send requests to the publisher")
    try:
        start(key, body.scope)
    except CollectError as exc:
        raise HTTPException(status_code=409, detail=record_text(exc)) from None
    return report(db)


@router.post("/{key}/stop")
def stop_law_collection(key: str, db: Session = Depends(get_db)) -> dict:
    """Turn collecting off. The laws already collected stay in the library."""
    from src.law.collect import report, stop

    _known(key)
    stop(key)
    return report(db)


@router.get("/{key}/entries")
def law_list_entries(
    key: str,
    q: str = Query("", max_length=200),
    state: str = Query("all", pattern="^(all|held|missing|failed|unlisted)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    """One page of what the publisher's list names, each law with whether it is held. Local."""
    from src.law.collect import entries

    _known(key)
    return entries(db, key, q=q, state=state, limit=limit, offset=offset)


@router.post("/{key}/pick")
def pick_law(key: str, body: _PickBody) -> dict:
    """Pick one listed law, or take the pick back. Local: it is read by a later pass, once collecting is on (or already on: that consent named this publisher
    and the choice made then)."""
    from src.law.collect import CollectError, pick

    _known(key)
    try:
        pick(key, body.entry, body.picked)
    except CollectError as exc:
        raise HTTPException(status_code=409, detail=record_text(exc)) from None
    return {"entry": body.entry, "picked": body.picked}
