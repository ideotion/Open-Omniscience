"""The Claim Workspace's one read (gate row K, brief ``S05-11`` S1).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``GET /api/claims/workspace?claim=…`` walks the workspace over the local corpus
(:func:`src.analytics.claim_workspace.build_workspace`) and returns the trail: the related
articles, the paths they group into and what joined each one, the trail in publication
order, the corroboration offers (each naming the host it would ask; nothing is fetched
here), and what the corpus holds that the trail is silent on. A trail, never a verdict:
nothing in the payload scores, rates or grades the claim.

``POST /api/claims/trail-bundle`` (step ⑥) walks the SAME trail again on the server and
returns it as a ZIP signed with the custody key (:mod:`src.analytics.claim_bundle`). It
never signs a trail a caller posts: what the signature vouches for is what this install
computed. ``POST /api/claims/trail-bundle/verify`` checks a bundle, offline.

Loopback, no network. Plain ``def`` handlers, so the codec-bound content reads run on the
threadpool, never on the event loop.
"""

from __future__ import annotations

import base64

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from src.analytics.claim_workspace import DEFAULT_TRAIL, MAX_CLAIM_CHARS, MAX_TRAIL, build_workspace
from src.api.search_refusal import search_query_http_error
from src.database.fts import SearchQueryError
from src.database.session import get_db
from src.monitoring.secret_scrub import http_detail
from src.reporting.signed_read import signed_read

router = APIRouter(prefix="/api/claims", tags=["claims"])


@router.get("/workspace")
def claim_workspace(
    claim: str = Query(..., min_length=1, max_length=MAX_CLAIM_CHARS),
    query: str | None = Query(None, max_length=2000),
    limit: int = Query(DEFAULT_TRAIL, ge=1, le=MAX_TRAIL),
    expand: bool = True,
    ui_lang: str | None = Query(None, max_length=10),
    db: Session = Depends(get_db),
) -> dict:
    """The claim's evidence trail: ① related articles (the Search tab's index and grammar;
    a query derived from the claim's words when ``query`` is blank, and the payload says
    which), ② the independence paths with the join that made each, ③ who said what, when,
    ④ the corroboration offers, ⑤ what is missing."""
    try:
        return build_workspace(db, claim, query=query, limit=limit, expand=expand, ui_lang=ui_lang)
    except SearchQueryError as exc:  # row 1198: too deep, a named 422; row 1121's exclusion shapes, a named 400
        raise search_query_http_error(exc, "") from exc
    except ValueError as exc:  # an empty claim, or a query the grammar rejects
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc


class TrailBundleRequest(BaseModel):
    claim: str = Field(..., min_length=1, max_length=MAX_CLAIM_CHARS)
    query: str | None = Field(None, max_length=2000)
    limit: int = Field(DEFAULT_TRAIL, ge=1, le=MAX_TRAIL)
    expand: bool = True
    ui_lang: str | None = Field(None, max_length=10)
    #: Carry each article's stored text (on by default: a recipient can then check the
    #: SHA-256 against the words). Off, each article file carries metadata and the hash.
    full_text: bool = True


#: The largest bundle the verify endpoint reads (bytes). A trail is bounded to MAX_TRAIL
#: articles; this is far above any honest one and keeps a stray upload from filling memory.
MAX_VERIFY_BYTES = 256 * 1024 * 1024

#: The body types the verify endpoint reads (R315, OPEN_QUEUE item 14, option 1). Anything else,
#: and a POST with no Content-Type, answers 415 before the body is read: ``text/plain``,
#: ``application/x-www-form-urlencoded`` and ``multipart/form-data`` are the types a browser sends
#: cross-site without a preflight, so they never reach the ZIP parser. The Claim tab sends
#: ``application/zip``; ``application/octet-stream`` is what a generic client sends for a file.
VERIFY_CONTENT_TYPES = frozenset({"application/zip", "application/octet-stream"})


@router.post("/trail-bundle")
def claim_trail_bundle(req: TrailBundleRequest, db: Session = Depends(get_db)) -> dict:
    """Step ⑥: the trail as a signed ZIP (base64 in ``zip_base64``) and what it holds.

    An OSM-derived row rides with OpenStreetMap's credit and the ODbL line (Q823 = a);
    the 409 that refused such a bundle before the ruling is gone."""
    from src.analytics.split_gate import refuse_when_split

    refuse_when_split()  # R1046 (row 1090): covers every part of the library or is not made
    from src.analytics.claim_bundle import build_trail_bundle

    try:
        with signed_read(db) as read:  # row 1525: the trail and its articles are one state of the library
            ws = build_workspace(read.db, req.claim, query=req.query, limit=req.limit,
                                 expand=req.expand, ui_lang=req.ui_lang)
            read.check()
            data, report = build_trail_bundle(read.db, ws, full_text=req.full_text, library_read=read.record(), before_signing=read.check)
    except SearchQueryError as exc:  # row 1198 / row 1121, as above
        raise search_query_http_error(exc, "") from exc
    except ValueError as exc:  # an empty claim or trail, or a query the grammar rejects
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    return {**report, "zip_base64": base64.b64encode(data).decode("ascii")}


@router.post("/trail-bundle/verify")
async def verify_claim_trail_bundle(request: Request) -> dict:
    """Check a trail bundle posted as the raw ZIP body. Needs no database; the signature is
    checked against the key the bundle carries (``key_checked`` says so). The body must be
    sent as ``application/zip`` or ``application/octet-stream`` (415 otherwise)."""
    from starlette.concurrency import run_in_threadpool

    from src.analytics.claim_bundle import verify_trail_bundle

    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type not in VERIFY_CONTENT_TYPES:
        raise HTTPException(
            status_code=415,
            detail="send the bundle as application/zip or application/octet-stream",
        )
    too_large = HTTPException(status_code=413, detail="the file is larger than any trail bundle")
    # Row 1033: the cap holds while the body is read, not after it is all in memory. A
    # declared length past it is refused before a byte is read; a body that grows past it
    # (no length, or a length that lies) is refused at the chunk that crosses it.
    declared = request.headers.get("content-length", "").strip()
    if declared.isascii() and declared.isdigit() and (len(declared) > 12 or int(declared) > MAX_VERIFY_BYTES):
        raise too_large
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_VERIFY_BYTES:
            raise too_large
        body += chunk
    data = bytes(body)
    del body
    if not data:
        raise HTTPException(status_code=400, detail="no file was sent")
    return await run_in_threadpool(verify_trail_bundle, data)
