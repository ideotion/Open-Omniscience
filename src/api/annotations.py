"""
Annotations API: author, sign/export, import, web-of-trust, transparent aggregation.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

All local — no server, no accounts. Export produces a signed, portable bundle; import
verifies a bundle before storing it (an invalid one is refused, loudly); aggregation
returns *who asserted what* for a source, never a consensus number.
"""

from __future__ import annotations

import re
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from src.annotations import restored_key, store
from src.monitoring.secret_scrub import http_detail
from src.safety.state_file import BUSY_DETAIL, StateFileUnavailable, set_aside_copies

router = APIRouter(prefix="/api/annotations", tags=["annotations"])


class NewAnnotation(BaseModel):
    target: str
    kind: str
    value: str
    note: str = ""


class AuthorName(BaseModel):
    name: str


class TrustUpdate(BaseModel):
    author_id: str
    trusted: bool = True


class ImportBody(BaseModel):
    bundle: dict
    trusted: bool = True


@router.get("/mine")
def get_mine() -> dict:
    """Your authored annotations, and any copy of an earlier annotations file that could not be read and was kept aside (row 1028): the panel
    names each one until you move or delete it. When the file cannot be read just now, it reads as empty for this request with ``unavailable``
    set, and is left as it is."""
    try:
        out = dict(store.load_mine())
    except StateFileUnavailable:
        out = {"author_name": "me", "annotations": [], "unavailable": True}
    out["set_aside"] = set_aside_copies("annotations")
    return out


@router.post("/mine")
def add_mine(body: NewAnnotation) -> dict:
    """Add one annotation to your authored set."""
    try:
        return store.add_annotation(body.target, body.kind, body.value, body.note)
    except StateFileUnavailable as exc:
        raise HTTPException(status_code=503, detail=BUSY_DETAIL) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc


@router.delete("/mine/{index}")
def remove_mine(index: int) -> dict:
    """Remove one of your annotations by index."""
    try:
        return store.remove_annotation(index)
    except StateFileUnavailable as exc:
        raise HTTPException(status_code=503, detail=BUSY_DETAIL) from exc


@router.put("/mine/author")
def set_author(body: AuthorName) -> dict:
    """Set the author name that ships in your exported bundles."""
    try:
        return store.set_author_name(body.name)
    except StateFileUnavailable as exc:
        raise HTTPException(status_code=503, detail=BUSY_DETAIL) from exc


@router.post("/export")
def export() -> dict:
    """A signed, portable bundle of your authored annotations.

    A POST (R278 P4, R694): signing the bundle creates the annotation signing key the first time, so the key is made by
    the person's own export, never by a GET another page could fire."""
    try:
        return store.export_bundle()
    except StateFileUnavailable as exc:
        raise HTTPException(status_code=503, detail=BUSY_DETAIL) from exc
    except restored_key.ChoiceNeededError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc


class SigningKeyChoice(BaseModel):
    choice: Literal["use", "new"]
    key: str  # the public key the person was shown: another one there now changes nothing


@router.get("/signing-key")
def signing_key() -> dict:
    """Row 1343: whether the key that signs your annotations came from a backup, and whether you still have to choose."""
    return restored_key.status()


@router.post("/signing-key")
def choose_signing_key(body: SigningKeyChoice) -> dict:
    """Row 1343: sign with the key that came from a backup (``use``), or make a new one (``new``). Recorded in the custody
    log first. One that cannot be recorded, or carried out once recorded, leaves the key as it was (409; 503 when it was the
    kill switch); in the second case a second custody entry says so."""
    try:
        return restored_key.choose(body.choice, body.key)
    except restored_key.RefusedOfflineError as exc:
        raise HTTPException(status_code=503, detail=http_detail(exc)) from exc
    except restored_key.ChoiceRefusedError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc


@router.post("/import")
def import_bundle(body: ImportBody) -> dict:
    """Verify and store an imported bundle (refused if the signature fails)."""
    try:
        return store.import_bundle(body.bundle, trusted=body.trusted)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc


@router.get("/authors")
def authors() -> dict:
    """Imported authors and their trust flags (the web-of-trust)."""
    return {"authors": store.list_authors()}


@router.put("/authors/trust")
def trust(body: TrustUpdate) -> dict:
    """Trust or untrust an imported author."""
    if not store.set_trusted(body.author_id, body.trusted):
        raise HTTPException(status_code=404, detail="author not found")
    return {"author_id": body.author_id, "trusted": body.trusted}


class WithheldTrustDecision(BaseModel):
    signer: str
    count: int
    apply: bool = False
    authors: list[str]  # the author ids shown: the set must still match (row 339), so it is required


@router.get("/withheld-trust")
def withheld_trust() -> dict:
    """R800 / row 339: trust decisions withheld from backups another installation signed, one group per key."""
    return {"groups": store.withheld_trust()}


@router.post("/withheld-trust")
def settle_withheld_trust(body: WithheldTrustDecision) -> dict:
    """Apply (``apply: true``) or decline the decisions withheld from one key. ``count`` is the number the person was
    shown; a different number now changes nothing (409). Declining leaves every author untrusted and the prompt gone."""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", body.signer or "") or body.count < 0:
        raise HTTPException(status_code=400, detail="not a signing key and a count")
    try:
        done = store.settle_withheld_trust(body.signer, apply=body.apply, expected_count=body.count, expected_authors=body.authors)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc
    return {"signer": body.signer.lower(), "applied" if body.apply else "declined": done}


class WithheldMineDecision(BaseModel):
    apply: bool = False
    count: int
    digest: str  # required (final-head security read): the answer names the held set, never only its size


@router.get("/withheld-mine")
def withheld_mine() -> dict:
    """Row 1079 (R1033): how many annotations a backup this installation did not sign would have added to yours, held for your choice."""
    try:
        return store.withheld_mine()
    except StateFileUnavailable as exc:
        raise HTTPException(status_code=503, detail=BUSY_DETAIL) from exc


@router.post("/withheld-mine")
def settle_withheld_mine(body: WithheldMineDecision) -> dict:
    """Row 1079: add the held annotations to yours, each marked imported (never signed as yours in an export), or let them go. ``count`` is the
    number the person was shown; a different number now changes nothing (409)."""
    if body.count < 0:
        raise HTTPException(status_code=400, detail="not a count")
    try:
        return store.settle_withheld_mine(apply=body.apply, expected_count=body.count, expected_digest=body.digest)
    except StateFileUnavailable as exc:
        raise HTTPException(status_code=503, detail=BUSY_DETAIL) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc


@router.delete("/authors/{author_id}")
def remove_author(author_id: str) -> dict:
    """Remove an imported author and all their annotations."""
    if not store.remove_author(author_id):
        raise HTTPException(status_code=404, detail="author not found")
    return {"removed": author_id}


@router.get("/for")
def for_target(target: str) -> dict:
    """Transparent aggregation of annotations about a source (who asserted what)."""
    return store.aggregate_for_target(target)
