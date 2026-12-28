"""
World-law API: tracked legal documents, change feed, and on-demand tracking.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Read endpoints list tracked documents (coverage by jurisdiction) and the flagged-change
feed; ``track`` fetches watched documents now through the ethical fetcher. A research
mirror, never legal advice — every record links back to its official source.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func
from sqlalchemy.orm import Session, defer

from src.backup.country_codes import LAW_JURISDICTION_CODE, law_jurisdiction_key
from src.catalog.countries import config_country, country_query_forms, normalize_country
from src.database.country_form import order_key
from src.database.models import LawDocument, LawRevision, LawRevisionSummary
from src.database.session import get_db
from src.ingest.pdf import is_not_fully_read
from src.law.changes import (
    NEW_TEXT,
    RETURN,
    change_events,
    newest_return_only,
    return_dict,
    return_diff,
    returns_of,
)
from src.law.track import (
    MOVED_REASON,
    REORDERED_REASON,
    law_flag_reasons,
    law_is_flagged,
)
from src.monitoring.secret_scrub import http_detail, log_failure

router = APIRouter(prefix="/api/law", tags=["law"])

#: The most laws the list of single laws shows at once (row 1367); the answer states the total beside them.
DOCUMENTS_SHOWN = 500

_CAVEAT = (
    "A research mirror, not the authoritative source and not legal advice. Every "
    "document links back to its official gazette; changes are surfaced, never judged."
)


def _verdict_of(last_status: str | None) -> str:
    """Classify the free-text ``last_status`` track.py already writes into a
    small, honest, named set the UI can badge/colour -- never a NEW guess, just
    a label over the real message (which stays visible verbatim on hover).
    Order matters: check the more specific substrings before the generic ones.
    """
    if not last_status:
        return "never_checked"
    s = last_status.lower()
    if s.startswith("deferred"):
        # The host's own Crawl-delay put this check off (R406, Q1013 = a): nothing failed and the document itself was not
        # requested. First, so no word inside the stored reason can turn it into a verdict about the document.
        # A row stored BEFORE R406 says "fetch error: Crawl-delay <n> s: not before <time>" and is deliberately NOT read as a
        # deferral: builds before #1541 (v0.5.0 included) wrote the same text when a request had FAILED and its retry met a long
        # Crawl-delay, so the text cannot tell the two apart, and calling a failed request "deferred" would hide it. It keeps
        # reading as an error until the document is checked again and the row is rewritten.
        return "deferred"
    if s.startswith("unchanged; "):
        # R753: "unchanged; stays on its HTML address: <why>". The document was read and has
        # not changed; only the move to the catalogue's XML address was not made, for the reason
        # given. Judged before the substring checks below: a reason quoting the XML address's
        # own robots refusal is not a verdict on the document that was read.
        return "unchanged"
    if s.startswith("no usable text"):
        # The document was read. The reason that follows can quote a word of the file itself, which is no verdict on the fetch.
        return "empty"
    if "robots.txt disallows" in s:
        # The host's own rule, read and applied. Judged first, so an address that happens to
        # carry the words below cannot turn a disallow into the other case.
        return "robots_blocked"
    if "robots" in s and "could not be determined" in s:
        # The fail-closed refusal when robots.txt could not be READ (the host's 401/403, a
        # 5xx, or no answer at all: a DNS failure on the operator's own machine reads the
        # same). Not the host's rule: called "robots-blocked" it told the operator the
        # publisher forbids this document, which nothing measured (field test 2026-11-14,
        # row 72: laws-lois.justice.gc.ca's robots.txt "unreachable" counted as blocked).
        # The fetch is still refused either way; only the name of the reason changes, and
        # the stored message (with its cause) stays the hover.
        return "robots_unread"
    if "robots" in s:
        return "robots_blocked"
    if s.startswith("fetch error") or s.startswith("error:"):
        return "error"
    if is_not_fully_read(s):
        # Row 1276 (R1126): the latest fetch could not be FULLY read. No revision and no diff
        # were made from it; the last good revision stays current, and the badge says so.
        return "not_fully_read"
    if "no usable text" in s or "too short" in s or s.startswith("empty") or "scanned" in s:
        return "empty"
    if s.startswith("re-read with") or s.startswith("re-read from"):
        # The strip stage re-read this document's own baseline: the extractor changed,
        # the law did not. Without this it fell through to "other" -- so the one outcome
        # that means ruling 35 SUCCEEDED read as the one that means we do not know what
        # happened, on exactly the surface built to show whether it had.
        return "re_extracted"
    if s.startswith("changed ("):
        return "changed"
    if "reverted" in s:
        return "reverted"
    if "baseline" in s:
        return "baselined"
    if s == "unchanged":
        return "unchanged"
    return "other"


def _robots_hop_host(last_status: str | None) -> str | None:
    """Row 290: the HOST whose robots.txt refused a redirect hop, read from the stored refusal; ``None`` otherwise.

    A redirect can carry a document to another site, and that site's robots.txt can refuse it; "blocked by the site's
    robots.txt" then names the wrong site. The fetcher's own sentence says which address it refused and ends with
    "(reached by a redirect)" (``src.ingest._REDIRECT_HOP_NOTE``), so the host is read back from it: the host only, never the
    full address (R734), and only for a hop, since a direct refusal's site is the document's own. A label over the stored text,
    like :func:`_verdict_of`; nothing is fetched, and a sentence it cannot read gives ``None`` (the generic words stay)."""
    from urllib.parse import urlsplit

    from src.ingest import _REDIRECT_HOP_NOTE

    if not last_status or f"({_REDIRECT_HOP_NOTE})" not in last_status:
        return None
    if _verdict_of(last_status) not in ("robots_blocked", "robots_unread"):
        return None
    for head in ("robots.txt disallows ", "robots.txt for "):
        at = last_status.find(head)
        if at != -1:
            token = last_status[at + len(head):].split(None, 1)[0] if last_status[at + len(head):].strip() else ""
            try:
                host = urlsplit(token).hostname
            except ValueError:
                return None
            return host or None
    return None


def _latest_summaries_by_revision(
    db: Session, revision_ids: list[int]
) -> dict[int, LawRevisionSummary]:
    """The MOST RECENT AI change-summary per revision id, batched (never N+1 across
    a list of revisions). A revision may be re-summarized (a later, better prompt)
    -- the highest id per revision is the latest; history isn't lost, just not the
    default view (mirrors ArticleAnalysis's "latest wins" convention)."""
    if not revision_ids:
        return {}
    rows = (
        db.query(LawRevisionSummary)
        .filter(LawRevisionSummary.revision_id.in_(revision_ids))
        .order_by(LawRevisionSummary.revision_id, LawRevisionSummary.id.desc())
        .all()
    )
    out: dict[int, LawRevisionSummary] = {}
    for row in rows:
        out.setdefault(row.revision_id, row)  # first hit per id, at desc order = latest
    return out


def _summary_dict(row: LawRevisionSummary | None) -> dict | None:
    """None when no summary exists yet -- never a fabricated placeholder. Rendered
    "AI-derived · unreliable" by the caller (the established third class)."""
    if row is None:
        return None
    return {
        "summary": row.summary,
        "model": row.model,
        "prompt_version": row.prompt_version,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def _doc_dict(doc: LawDocument, *, revisions: int = 0, flagged: int = 0, held: bool | None = None) -> dict:
    """``held``: whether a text is stored, when the caller already knows (a list must not read every law to say so)."""
    return {
        "id": doc.id,
        "jurisdiction": doc.jurisdiction,
        "title": doc.title,
        "url": doc.url,
        "official_url": doc.official_url,
        "category": doc.category,
        "consolidated": bool(doc.consolidated),
        "watched": bool(doc.watched),
        # S4b (the Cambodia fix): the catalog's own asserted language/country, when
        # stated -- never guessed. Absent for most pre-S4b rows (honestly None).
        "language": doc.language,
        "country": doc.country,
        # `jurisdiction` (the legal system: `uk`, `eu`, `int`) and `country` (the
        # catalogue's own assertion about where it comes from) are two different claims
        # that can differ on one row; the wire layer (src/api/country_wire.py) turns both
        # into their alpha-3 (Q303: `uk` reads GBR), so there is no `*_iso3` beside them.
        "has_baseline": doc.baseline_text is not None if held is None else held,
        "last_checked_at": doc.last_checked_at.isoformat() if doc.last_checked_at else None,
        "last_status": doc.last_status,
        "verdict": _verdict_of(doc.last_status),
        # Row 290: the refusing host when a redirect hop's robots.txt refused it (host only, R734); absent otherwise.
        "robots_host": _robots_hop_host(doc.last_status),
        "revisions": revisions,
        "flagged": flagged,
    }


def _catalogue_country(doc: LawDocument) -> str | None:
    """The country the shipped catalogue states for this document, or None (a document the user added). Matched the way
    ``register_documents`` matches: the jurisdiction in the catalogue's spelling, and the address or one it used to have."""
    from src.law.catalog import catalogue_document_countries

    return catalogue_document_countries().get((law_jurisdiction_key(doc.jurisdiction) or "", doc.url))


@router.get("/status")
def law_status(db: Session = Depends(get_db)) -> dict:
    """Coverage overview: documents per jurisdiction + change/flag totals."""
    events = change_events()
    by_jur: dict[str, int] = {
        jur: n
        for jur, n in db.query(LawDocument.jurisdiction, func.count(LawDocument.id))
        .group_by(LawDocument.jurisdiction)
        .all()
    }
    last_checked = db.query(func.max(LawDocument.last_checked_at)).scalar()
    return {
        "documents": db.query(func.count(LawDocument.id)).scalar() or 0,
        "jurisdictions": {k: int(v) for k, v in sorted(by_jur.items())},
        "tracked": db.query(func.count(LawDocument.id))
        .filter(LawDocument.baseline_text.isnot(None))
        .scalar()
        or 0,
        # R1136: a text that was only reordered is a change, and flagged, with a 0 delta.
        # Row 1531: and so is a law that went back to an earlier text.
        "changes": db.query(func.count()).select_from(events).scalar() or 0,
        "flagged": db.query(func.count()).select_from(events).filter(events.c.flagged).scalar() or 0,
        # Field report 2026-07-17 (the law-vertical brief, S2): a working tracker with
        # no *flagged* amendments yet renders a bare "no changes" that reads identically
        # to a tracker that never ran. Surface the last pass so the two are distinguishable.
        "last_checked_at": last_checked.isoformat() if last_checked else None,
        "caveat": _CAVEAT,
    }


@router.get("/documents")
def law_documents(
    jurisdiction: str | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """List the laws tracked one by one (optionally by jurisdiction), at most ``DOCUMENTS_SHOWN``, the ones being tracked first.

    Row 1367: the laws a collection keeps are counted (``collected``) and left to their own list, which has pages and a search
    (``/api/law/collections/{key}/entries``). No law's text is read here: a store with thousands of laws answers as fast."""
    from src.law.collect import collected_ids

    q = db.query(LawDocument).options(defer(LawDocument.baseline_text), defer(LawDocument.latest_text))
    if jurisdiction:
        # BOTH forms, and this is the case that makes the widening necessary rather
        # than tidy: Q303 displays `GBR` for a row stored as `uk`, so an operator can
        # read the code off the screen, paste it here, and must not get an empty list.
        q = q.filter(LawDocument.jurisdiction.in_(country_query_forms(jurisdiction)))
    with_text = {i for (i,) in db.query(LawDocument.id).filter(LawDocument.baseline_text.isnot(None))}
    collected_unread = False
    try:
        collected = collected_ids(db)
    except Exception as exc:  # noqa: BLE001 - law.db cannot be opened: the laws themselves are in the library, and are still listed
        log_failure(_LOG, "law documents: the publishers' lists could not be read", exc, level=logging.WARNING)
        collected, collected_unread = set(), True
    kept = [d for d in q.all() if d.id not in collected or d.watched]
    total = len(kept)
    if total > DOCUMENTS_SHOWN:  # said in the answer (total > shown), never a silent cut
        kept = sorted(kept, key=lambda d: (not d.watched, d.id))[:DOCUMENTS_SHOWN]
    docs = sorted(kept, key=lambda d: order_key(d.jurisdiction, d.id))  # in Python: the stored form (alpha-3) would order differently
    rev_counts: dict[int, int] = {
        doc_id: n
        for doc_id, n in db.query(LawRevision.document_id, func.count(LawRevision.id))
        .group_by(LawRevision.document_id)
        .all()
    }
    # Row 1374: the first capture is a version, not a change. Row 1531: going back to an earlier text is one.
    events = change_events()
    counted = db.query(events.c.document_id, func.count(), func.sum(events.c.flagged)).group_by(events.c.document_id)
    change_counts: dict[int, int] = {}
    flag_counts: dict[int, int] = {}
    for doc_id, n, n_flagged in counted:
        change_counts[doc_id], flag_counts[doc_id] = n, int(n_flagged or 0)
    from src.law.catalog import catalogue_document_countries

    shipped = catalogue_document_countries()
    return {
        "caveat": _CAVEAT,
        "total": total,
        "collected": len(collected),
        "collected_unread": collected_unread,
        "documents": [
            {
                **_doc_dict(d, revisions=rev_counts.get(d.id, 0), flagged=flag_counts.get(d.id, 0), held=d.id in with_text),
                # Row 1366: may the reader say which country this law belongs to? Not where the shipped catalogue already does.
                "changes": change_counts.get(d.id, 0),
                "country_editable": (law_jurisdiction_key(d.jurisdiction), d.url) not in shipped,
            }
            for d in docs
        ],
    }


@router.get("/changes")
def law_changes(
    flagged_only: bool = False,
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
) -> dict:
    """Recent tracked legal changes (ALL real changes by default, newest first).

    Field report 2026-07-17 (the law-vertical brief, S2): consolidated statutes
    rarely trip the flagging heuristics, so a perfectly-working tracker with
    real (unflagged) byte-level changes rendered "no changes yet" forever under
    the old flagged_only=True default. Flagging stays available as an opt-IN
    toggle (``flagged_only=true``), never the default.
    """
    events = change_events()
    q = db.query(events)
    total_q = db.query(func.count()).select_from(events)
    if flagged_only:
        q, total_q = q.filter(events.c.flagged), total_q.filter(events.c.flagged)
    rows = (
        q.filter(newest_return_only(events, flagged_only=flagged_only))
        .order_by(events.c.observed_at.desc(), events.c.kind.asc(), events.c.event_id.desc())
        .limit(limit)
        .all()
    )
    doc_ids = {r.document_id for r in rows}
    docs = {d.id: d for d in db.query(LawDocument).options(defer(LawDocument.baseline_text), defer(LawDocument.latest_text))
            .filter(LawDocument.id.in_(doc_ids))}
    new_ids = [r.event_id for r in rows if r.kind == NEW_TEXT]
    diffs = {i: d for i, d in db.query(LawRevision.id, LawRevision.diff).filter(LawRevision.id.in_(new_ids))}
    by_rev = _latest_summaries_by_revision(db, new_ids)
    back_ids = [r.document_id for r in rows if r.kind == RETURN]
    times_q = db.query(events.c.document_id, func.count()).filter(events.c.kind == RETURN, events.c.document_id.in_(back_ids))
    if flagged_only:
        times_q = times_q.filter(events.c.flagged)
    times = {i: int(n) for i, n in times_q.group_by(events.c.document_id)} if back_ids else {}
    changes: list[dict] = []
    for r in rows:
        doc = docs.get(r.document_id)
        if doc is None:  # removed between the two reads
            continue
        diff = (diffs.get(r.event_id) or "") if r.kind == NEW_TEXT else ""
        changes.append(
            {
                "kind": r.kind,
                "id": r.event_id,
                "document_id": doc.id,
                "jurisdiction": doc.jurisdiction,
                "title": doc.title,
                "official_url": doc.official_url or doc.url,
                "category": doc.category,
                "observed_at": r.observed_at.isoformat() if r.observed_at else None,
                "delta_bytes": r.delta_bytes,
                "flagged": bool(r.flagged),
                "flag_reasons": law_flag_reasons(r.flag_reasons, diff),
                "diff": diff,
                # Row 1531: the text a law went back to, the day it was first read, and how often the law went back in all.
                # Its words are worked out when asked for (/returns/{id}); a new text's are stored.
                "text_of": r.text_of.isoformat() if r.text_of else None,
                "times": times.get(r.document_id, 1) if r.kind == RETURN else 1,
                # AI-derived, unreliable (S3, ruled): auto-populated for UI-language
                # jurisdictions, else null until the on-demand button is clicked.
                "ai_summary": _summary_dict(by_rev.get(r.event_id)) if r.kind == NEW_TEXT else None,
            }
        )
    return {
        "caveat": _CAVEAT,
        "total": total_q.scalar() or 0,
        "shown": sum(c["times"] for c in changes),
        "changes": changes,
    }


@router.get("/returns/{return_id}")
def law_return(return_id: int, db: Session = Depends(get_db)) -> dict:
    """The words a law lost and gained when it went back to an earlier text (row 1531), worked out from the two stored texts."""
    out = return_diff(db, return_id)
    if out is None:
        raise HTTPException(status_code=404, detail="Change not found.")
    return out


@router.post("/track")
def law_track(
    limit: int = Query(25, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict:
    """Fetch all watched legal documents now (through the ethical fetcher)."""
    from src.ingest import kill_switch_epoch, stopped_by_field
    from src.law.track import track_watched
    from src.safety.fetcher import make_fetcher

    fetcher = make_fetcher()
    epoch = kill_switch_epoch()
    return {**track_watched(db, fetcher, limit_documents=limit), **stopped_by_field(epoch)}


@router.post("/seed")
def law_seed(db: Session = Depends(get_db)) -> dict:
    """(Re)seed the worldwide legal catalog + register trackable documents (idempotent)."""
    from src.law.catalog import LawCatalogUnreadable, register_documents, seed_legal_sources

    try:
        sources = seed_legal_sources(db)
        documents = register_documents(db)
    except LawCatalogUnreadable as exc:
        # Named, not a bare 500 and not an empty seed: the file is there and could not be read.
        raise HTTPException(status_code=503, detail=http_detail(exc)) from None
    return {"sources": sources, "documents": documents}


class _AddDocumentBody(BaseModel):
    """S3 of the law-vertical brief (2026-07-17): add-a-document-by-URL — the
    missing workflow (editing configs/legal_sources.yml + re-seeding was the only
    way before this)."""

    jurisdiction: str = Field(..., min_length=1, max_length=8)
    title: str = Field(..., min_length=1, max_length=512)
    url: str = Field(..., min_length=1, max_length=1000)
    official_url: str | None = Field(default=None, max_length=1000)
    category: str = Field(default="legislation", max_length=40)
    language: str | None = Field(default=None, max_length=8)
    country: str | None = Field(default=None, max_length=8)

    @field_validator("url", "official_url")
    @classmethod
    def _must_be_http(cls, v: str | None) -> str | None:
        if v and not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("must be an http(s) URL")
        return v


def _document_country(value: str | None) -> str | None:
    """A typed country in the form the rows hold; a code nothing can place, or a word, stays as typed."""
    return config_country(value) if LAW_JURISDICTION_CODE.fullmatch((value or "").strip()) else value


class _DocumentCountryBody(BaseModel):
    """Which country a tracked law belongs to, as the reader states it (row 1366). Never derived from the jurisdiction."""

    country: str = Field(..., min_length=2, max_length=8)


@router.put("/documents/{document_id}/country")
def set_law_document_country(document_id: int, body: _DocumentCountryBody, db: Session = Depends(get_db)) -> dict:
    """State which country a tracked law belongs to, so the coverage counts can credit it. Local only: nothing is fetched.

    A document that states no country is counted for none, and the add form did not ask for one before row 1366. A code this
    app cannot place is refused (422) rather than stored, because it would count for no country while reading as settled. A
    document whose country the shipped catalogue states is refused (409): the catalogue is the record for it."""
    doc = db.query(LawDocument).filter_by(id=document_id).first()
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found.")
    typed = body.country.strip()
    code = normalize_country(typed) if LAW_JURISDICTION_CODE.fullmatch(typed) else None  # a code only: a name is never guessed into one
    if code is None:
        raise HTTPException(status_code=422, detail="This is not a recognised country code.")
    if _catalogue_country(doc) is not None:
        raise HTTPException(status_code=409, detail="The law catalogue already states this document's country.")
    doc.country = code
    db.commit()
    return _doc_dict(doc)


@router.post("/documents")
def add_law_document(body: _AddDocumentBody, db: Session = Depends(get_db)) -> dict:
    """Track a new document by pasting its URL (S3): deduped on
    ``(jurisdiction, url)`` — a 409 on a duplicate, never a silent second row.
    Fetched through the ethical fetcher immediately (the SAME path ``/track``
    uses) so the maintainer sees a real verdict right away; a robots-blocked or
    unreachable URL is still STORED (so it can be retried later) but its honest
    ``last_status`` is returned — never silently dropped, never fabricated."""
    # A typed CODE is put in the form the rows hold (`FRA`/`fra`/`FR` -> `fr`, `gbr`/`gb`/`uk` -> `uk`, a code nothing can place stays as typed,
    # lowercased), the same call the catalogue's loader makes, so a document pasted here and the same document read from the catalogue are
    # one string to a later restore's merge. The column's bind then writes the store's own form. A word is stored as typed (see LAW_JURISDICTION_CODE).
    typed = body.jurisdiction.strip().lower()
    jurisdiction = law_jurisdiction_key(typed)
    # Matched through EVERY spelling of the jurisdiction (`gbr`, `GBR`, `uk`): a payload
    # shows GBR for a row stored as `uk`, an operator re-adds what they read, and an
    # exact-spelling match would file a second row for the same document. That includes
    # rows an earlier version of this route stored as typed (`fra`, `gb`).
    dup = (
        db.query(LawDocument)
        .filter(
            LawDocument.jurisdiction.in_(country_query_forms(jurisdiction) or [jurisdiction]),
            LawDocument.url == body.url,
        )
        .first()
    )
    if dup is not None:
        if dup.watched:
            raise HTTPException(status_code=409, detail="This document is already tracked.")
        # Previously unwatched (via DELETE below) -- re-adding the same URL
        # reactivates it rather than erroring or creating a second row.
        dup.watched = True
        # Row 1366: a row stored before the form asked for a country is credited to none, so the answer given now is
        # kept. Only what is missing is filled: a re-add never replaces a country or a language already stated.
        if not (dup.country or "").strip() and (body.country or "").strip():
            dup.country = _document_country(body.country)
        if not (dup.language or "").strip() and (body.language or "").strip():
            dup.language = body.language
        db.commit()
        doc = dup
    else:
        doc = LawDocument(
            jurisdiction=jurisdiction,
            title=body.title.strip(),
            url=body.url,
            official_url=body.official_url,
            category=body.category,
            consolidated=False,
            watched=True,
            language=body.language,
            country=_document_country(body.country),
        )
        db.add(doc)
        db.commit()

    from src.law.track import track_document
    from src.safety.fetcher import make_fetcher

    result = track_document(db, make_fetcher(), doc)
    return {**_doc_dict(doc), "track_result": result, "caveat": _CAVEAT}


@router.delete("/documents/{document_id}")
def remove_law_document(document_id: int, db: Session = Depends(get_db)) -> dict:
    """Stop tracking a document (S3's DELETE/unwatch). NEVER deletes the corpus
    Article or the already-captured revisions — what was already learned stays
    searchable; only FUTURE tracking passes skip it. Re-adding the same URL
    re-activates it (watched=True) rather than a fresh duplicate row."""
    doc = db.query(LawDocument).filter_by(id=document_id).first()
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found.")
    doc.watched = False
    db.commit()
    return {"id": doc.id, "watched": False}


def _format_changes(db: Session, document_id: int) -> list:
    from src.database.models import LawFormatChange

    return (
        db.query(LawFormatChange)
        .filter_by(document_id=document_id)
        .order_by(LawFormatChange.changed_at.desc(), LawFormatChange.id.desc())
        .all()
    )


def _format_change_dict(c) -> dict:
    return {
        "changed_at": c.changed_at.isoformat() if c.changed_at else None,
        "from_url": c.from_url,
        "to_url": c.to_url,
        "from_format": c.from_format,
        "to_format": c.to_format,
        "from_hash": c.from_hash,
        "to_hash": c.to_hash,
        "previous_reading_kept": c.from_baseline_text is not None or c.from_latest_text is not None,
        "reason": c.reason,
    }


@router.get("/documents/{document_id}")
def law_document(document_id: int, db: Session = Depends(get_db)) -> dict:
    """One document with its change history (diffs)."""
    doc = db.query(LawDocument).filter_by(id=document_id).first()
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found.")
    revs = (
        db.query(LawRevision)
        .options(defer(LawRevision.full_text))  # the history shows what changed, not each version whole
        .filter_by(document_id=doc.id)
        .order_by(LawRevision.observed_at.desc())
        .all()
    )
    by_rev = _latest_summaries_by_revision(db, [r.id for r in revs])
    return {
        **_doc_dict(doc, revisions=len(revs)),
        "caveat": _CAVEAT,
        # R753: moves between published formats. Not amendments, never counted among the
        # revisions above, and listed beside them so the history says the reading changed.
        "format_changes": [_format_change_dict(c) for c in _format_changes(db, doc.id)],
        "revisions": [
            {
                "id": r.id,
                "observed_at": r.observed_at.isoformat() if r.observed_at else None,
                "delta_bytes": r.delta_bytes,
                "flagged": law_is_flagged(r.flagged, r.diff),
                "flag_reasons": law_flag_reasons(r.flag_reasons, r.diff),
                "diff": r.diff or "",
                "ai_summary": _summary_dict(by_rev.get(r.id)),
            }
            for r in revs
        ],
        # Row 1531: the days the law read again as one of the texts above.
        "returns": [return_dict(r) for r in returns_of(db, doc.id)],
    }


@router.post("/revisions/{revision_id}/summarize")
def summarize_law_revision(revision_id: int, db: Session = Depends(get_db)) -> dict:
    """On-demand AI change summary (S3, ruled). The AUTO ride-along only fires for
    documents whose asserted language is a UI language; this endpoint covers every
    OTHER jurisdiction (or lets a user re-request one sooner). Loopback local
    inference through the active Ollama backend — airplane-safe since the §7 gate
    split, so no network-consent gate here; a down/unavailable model degrades
    honestly (``status="unavailable"``), never a fabricated summary. A revision
    with no recorded diff (a baseline, not a change) is a 422 — there is nothing
    to summarize."""
    rev = db.query(LawRevision).filter_by(id=revision_id).first()
    if rev is None:
        raise HTTPException(status_code=404, detail="Revision not found.")
    doc = db.query(LawDocument).filter_by(id=rev.document_id).first()
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found.")

    from src.law.summarize import summarize_revision

    result = summarize_revision(db, doc, rev)
    if result.get("status") == "no_diff":
        raise HTTPException(status_code=422, detail=result.get("detail"))
    ai_summary = None
    if result.get("status") == "ok":
        row = db.query(LawRevisionSummary).filter_by(id=result["summary_id"]).first()
        ai_summary = _summary_dict(row)
    return {"status": result.get("status"), "detail": result.get("detail"), "ai_summary": ai_summary}


def _diff_to_html(diff: str | None, _esc) -> str:
    """Colourise a stored unified diff (+ added / - removed) for the reader."""
    from src.law.track import COUNTED_NOTES

    rows = []
    for ln in (diff or "").splitlines():
        if ln in COUNTED_NOTES:
            # The app's own note on a counted diff (row 1278): this page is English, and the note
            # is marked as such so a screen reader reads it in English (the Law tab translates it).
            rows.append(f"<div class='dl note' lang='en' dir='ltr'>{_esc(ln[2:])}</div>")
            continue
        cls = "add" if ln[:1] == "+" else ("del" if ln[:1] == "-" else "ctx")
        rows.append(f"<div class='dl {cls}'>{_esc(ln)}</div>")
    return "".join(rows) or "<div class='muted'>(no textual diff recorded)</div>"


#: How each stored ``diff_basis`` reads to a human. The NULL case is deliberately not
#: "baseline": a row recorded before the basis was tracked happens to be baseline-anchored,
#: and saying so as though somebody had decided it would turn an absence into a claim.
_LOG = logging.getLogger(__name__)

_BASIS_WORDS = {
    "first": "the first captured snapshot — there is nothing earlier to measure it against",
    "previous": "measured against the previous version",
    "previous-text": "measured against the text this document held before the change",
    "baseline": "measured against the first captured snapshot",
}
#: The reader page's words for the flag reason codes it shows (R1136: never the bare code
#: for a reorder, which has a 0 byte delta and must not read as "no change").
_FLAG_WORDS = {
    REORDERED_REASON: "reordered; order not compared",
    MOVED_REASON: "lines moved; none added or removed",
    "large_removal": "large removal",
    "large_addition": "large addition",
}
_BASIS_UNRECORDED = "recorded before the comparison's anchor was stored — the figures are against the first captured snapshot"


def _selected_version(doc, revs, version: int | None) -> tuple[object | None, str | None, str | None]:
    """The revision to display, its text, and an honest note when there is no text.

    Returns ``(revision_or_None, text_or_None, note_or_None)``. ``revision`` is ``None``
    for the document's current text, which is the default and is what ``latest_text``
    holds. A requested version that does not exist is a 404 — silently showing the
    current text under a URL that names another version is the wrong-version-under-the-
    right-date defect the endpoint docstring describes.
    """
    if version is not None:
        rev = next((r for r in revs if r.id == version), None)
        if rev is None:
            raise HTTPException(status_code=404, detail="Version not found for this document.")
        if rev.full_text is not None:
            return rev, rev.full_text, None
        # A revision from before per-version text was stored. Refuse BY NAME: the diff for
        # this version is still shown below, so the reader loses the full text and keeps
        # the evidence, rather than being handed a neighbouring version's words.
        return rev, None, (
            "This version was recorded before the full text of each version was stored, so "
            "its text is not held locally. Its change is still shown in the amendment "
            "history below."
        )
    text = doc.latest_text if doc.latest_text is not None else doc.baseline_text
    if text is None:
        return None, None, "No text captured yet — track this document to store a snapshot."
    return None, text, None


#: How Q905's dating label reads on screen. Q905 = a's second clause: an observed
#: snapshot without official dating becomes a version dated by observation "and labelled
#: so". The label is the whole point -- a date shown without it is a capture date wearing
#: a consolidation date's clothes -- so an UNLABELLED row says that too, rather than
#: silently borrowing the official wording.
_DATING_WORDS = {
    "official": "as the document states it",
    "observed": "dated by observation — this instance saw the text on this day; the "
    "source stated no date of its own",
}
#: Q927's redistribution states, in words. THREE, never a boolean: "we did not record
#: the terms" and "the terms forbid it" are different facts, and a bool would have to
#: fold one into the other -- folding to permitted redistributes terms nobody read.
_REDISTRIBUTION_WORDS = {
    "permitted": "This licence permits redistribution",
    "forbidden": "This licence forbids redistribution — the text is not exported",
    "unknown": "The terms are not recorded; this app makes no claim about redistribution",
}

_DATING_UNRECORDED = "recorded before this app tracked how the date was determined"


@dataclass(frozen=True, slots=True)
class _LaneMeta:
    """What ``law.db`` knows about the document on screen, read once, never raising.

    A frozen record rather than a dict so the template cannot ask for a key that was
    never set and render an empty string where a fact belongs.
    """

    licence_name: str
    licence_url: str | None
    redistribution: str
    provenance: str
    provenance_body: str | None
    identity: str
    #: ``(language, title, url)`` per OTHER tracked language version of the same law.
    siblings: tuple[tuple[str, str, str], ...]
    #: R1000: the subnational jurisdiction (``model.Subdivision``) for a subnational law, else ``None``.
    subdivision: object | None = None


def _lane_meta(doc) -> _LaneMeta | None:
    """Read the law's identity group, licence and provenance from ``law.db``.

    Returns ``None`` when there is nothing to show — no lane key, no lane file, no row,
    or a lane that will not open. The reader then renders the rows it has, which is the
    honest outcome: this metadata is an ADDITION to the document, and a page that 500s
    because a second database is absent would make the text unreachable over a fact
    about its licence.
    """
    lane_key = getattr(doc, "lane_key", None)
    if not lane_key:
        return None
    try:
        from src.law.lane_models import LawDocumentMeta
        from src.law.model import (
            identity_group,
            licence_of,
            provenance_of,
            redistribution_state,
            subdivision_of,
        )
        from src.versioned.store import lane_session

        with lane_session("law") as session:
            meta = session.query(LawDocumentMeta).filter_by(lane_key=lane_key).first()
            if meta is None:
                return None
            licence = licence_of(meta)
            phrase, body = provenance_of(meta)
            group = identity_group(session, meta.identity_id)
            siblings: list[tuple[str, str, str]] = []
            identity = ""
            subdivision = None
            if group is not None:
                subdivision = subdivision_of(group.identity)
                identity = (
                    f"{group.identity.identity_scheme}:{group.identity.jurisdiction_alpha3}:"
                    f"{group.identity.document_identity}"
                )
                siblings = [
                    (m.language, m.title or "", m.source_url or "")
                    for m in group.members
                    if m.lane_key != lane_key
                ]
            return _LaneMeta(
                licence_name=licence.name,
                licence_url=licence.url,
                redistribution=redistribution_state(meta),
                provenance=phrase,
                provenance_body=body,
                identity=identity,
                siblings=tuple(siblings),
                subdivision=subdivision,
            )
    except Exception as exc:  # noqa: BLE001 - the lane is an addition; the text is the document
        log_failure(_LOG, f"law reader: lane metadata unavailable for document {doc.id}", exc, level=logging.DEBUG)
        return None


def _subdivision_cell(sub) -> str | None:
    """The reader's Subdivision cell: ``DE-BY · DEU``, or the OSM fallback named as such. ``None`` off subnational."""
    import html as _html

    if sub is None:
        return None
    parent = f" · <span>{_html.escape(sub.parent_alpha3)}</span>"
    if sub.is_fallback:
        return (
            f"<span>OSM relation</span> <code>{_html.escape(sub.key)}</code> · "
            f"<span>no ISO 3166-2 code in OpenStreetMap</span>{parent}"
        )
    return f"<code>{_html.escape(sub.key)}</code>{parent}"


def _valid_on(shown, revs) -> str | None:
    """The point in time the version ON SCREEN represents, or ``None``.

    For the current text that is the newest revision's ``valid_on`` — the same row
    ``latest_text`` came from — because the date belongs to the version, not to the
    document. ``None`` where the document never stated one: there is no fallback to the
    capture date, which is the collapse the adapter's date discipline exists to prevent.
    """
    rev = shown if shown is not None else (revs[0] if revs else None)
    return getattr(rev, "valid_on", None) if rev is not None else None


def _valid_on_dating(shown, revs) -> str | None:
    """How the date ``_valid_on`` returned was determined (Q905). Never inferred.

    Read from the SAME revision, so the date and its method cannot come from two
    different versions. ``None`` where the row predates the label.
    """
    rev = shown if shown is not None else (revs[0] if revs else None)
    return getattr(rev, "valid_on_dating", None) if rev is not None else None


def _in_force_cell(shown, revs, _esc, again=None) -> str | None:
    """The version's point in time, with Q905's dating label BESIDE it.

    Three outcomes, and the middle one is the ruling:

    * the source stated a date -> the date, plainly;
    * the source stated none   -> the day this instance OBSERVED the text, carrying the
      "dated by observation" label in its own element, because Q905 = a says such a
      version is "dated by observation and labelled so" and a date without that label is
      a capture date being read as a consolidation date;
    * neither, or a row recorded before the label existed -> no row at all, rather than
      a date with an unexplained provenance.

    The label is a SEPARATE element from the date, which is what lets the i18n walker
    translate it: a text node containing both would match no key in any locale.
    """
    rev = shown if shown is not None else (revs[0] if revs else None)
    if rev is None:
        return None
    if shown is None and again is not None:
        # The day the version list gives; "saw the text on this day" is said only where it is that day.
        seen_then = again.observed_at.strftime("%Y-%m-%d") == again.valid_from
        return f"<span>{_esc(again.valid_from)}</span>" + (
            f" <span class='muted'>{_esc(_DATING_WORDS['observed'])}</span>" if seen_then else "")
    dating = getattr(rev, "valid_on_dating", None)
    stated = getattr(rev, "valid_on", None)
    if stated:
        cell = f"<span>{_esc(stated)}</span>"
        if dating and dating != "official":
            cell += f" <span class='muted'>{_esc(_DATING_WORDS.get(dating, _DATING_UNRECORDED))}</span>"
        return cell
    if dating == "observed":
        observed = getattr(rev, "observed_at", None)
        if observed is None:
            return None
        return (
            f"<span>{_esc(observed.strftime('%Y-%m-%d'))}</span> "
            f"<span class='muted'>{_esc(_DATING_WORDS['observed'])}</span>"
        )
    return None


def _retrieved_on(doc, shown, revs) -> str | None:
    """When THIS instance captured the version on screen — the adapter's third date.

    It gets no column of its own. ``LawRevision.observed_at`` and the ``retrieved_on``
    handed to the parser are set from the same ``now`` inside one call of
    ``track_document``, so a second column would be two records of one fact, which is the
    shape that produced the S04-13 per-host-stamp defect. For the current text the answer
    is the newest revision's ``observed_at``; ``None`` where no revision carries one,
    because a date we cannot read is absent, never today's.
    """
    rev = shown if shown is not None else (revs[0] if revs else None)
    if rev is None or rev.observed_at is None:
        return None
    return rev.observed_at.strftime("%Y-%m-%d")


def _version_label(doc, rev) -> tuple[str, str]:
    """One version, as ``(phrase, data)`` — never one welded string.

    The i18n DOM walker matches a text node EXACTLY, so "2026-01-02 14:00 — +42 bytes"
    can never be a key: the numbers vary and no locale file can hold every corpus. The
    PHRASE is fixed and keyable; the DATA (a timestamp, a signed byte count) is data and
    renders the same in every language. The caller puts them in separate elements, which
    is the only arrangement the walker can translate half of.
    """
    if rev is None:
        return "Current text (as last captured)", ""
    when = rev.observed_at.strftime("%Y-%m-%d %H:%M") if rev.observed_at else ""
    if not rev.diff and not (rev.delta_bytes or 0):
        return "first captured snapshot", when
    delta = rev.delta_bytes or 0
    return "an amendment", f"{when} · {delta:+d} bytes"


def _shown_cell(doc, shown, _esc) -> str:
    """The "Showing" row's value: the same phrase/data split the picker uses.

    Two elements, because the i18n DOM walker matches a text node exactly — a phrase
    welded to a timestamp is a string no locale file can hold.
    """
    phrase, data = _version_label(doc, shown)
    out = f"<span class='vp'>{_esc(phrase)}</span>"
    return out + (f" <span class='vd'>{_esc(data)}</span>" if data else "")


def _version_picker(doc, revs, shown, _esc) -> str:
    """The version selector. A plain ``<form>`` of links, so it needs no JavaScript.

    The reader page is served standalone (its own document, not the SPA), and a control
    that needs script to work is a control that does not work when script is blocked — on
    a page whose whole job is to show a legal text. Each entry is a link carrying
    ``?version=``; the current text is the link with no parameter.

    A version with no stored text is still LISTED and still selectable, marked as such:
    hiding it would make the amendment history and the selector disagree about how many
    versions exist, and the entry's own page says why its text is missing.
    """
    if not revs:
        return ""
    items = []
    here = f"/api/law/documents/{doc.id}/view"

    def _entry(href: str, rev, selected: bool) -> str:
        phrase, data = _version_label(doc, rev)
        # Two elements, always: the walker translates the phrase and leaves the data
        # alone. One element carrying both could never match a key.
        body = f"<span class='vp'>{_esc(phrase)}</span>"
        if data:
            body += f" <span class='vd'>{_esc(data)}</span>"
        missing = (
            ""
            if rev is None or rev.full_text is not None
            else " <span class='muted'>text not stored</span>"
        )
        tag = " <span class='now'>shown</span>" if selected else ""
        return (
            f"<li><a class='vsel{' on' if selected else ''}' href='{_esc(href)}'>{body}</a>"
            f"{missing}{tag}</li>"
        )

    items.append(_entry(here, None, shown is None))
    for r in revs:
        items.append(_entry(f"{here}?version={r.id}", r, shown is not None and r.id == shown.id))
    return (
        "<nav class='versions'><h2>Versions</h2><ol>"
        + "".join(items)
        + "</ol><p class='muted vnote'>Every version this instance captured. The current "
        "text is the newest capture, not a live consolidation.</p></nav>"
    )


@router.get("/documents/{document_id}/provision-timeline")
def law_provision_timeline(document_id: int, db: Session = Depends(get_db)) -> dict:
    """Analytic 1 (Q914 = a): which PROVISIONS of this document changed, and when.

    READ-ONLY and LOCAL: it opens no network path and creates nothing — a document whose
    lane row does not exist gets an honest refusal rather than a lane brought into being
    by a GET.

    The version ORDER is supplied from ``corpus.db``, oldest first, because the lane holds
    no ordering of its own: ordering by the lane's own row timestamps would order by when
    this app wrote the rows, which is not when the versions happened.
    """
    return _provision_timeline_payload(db, _document_or_404(db, document_id))


#: The two refusals the timeline can give, worded for the reader page as well as the JSON (both are locale keys).
_TIMELINE_NO_ROW = (
    "this document has no law-model row yet; it is recorded on the next "
    "tracking pass, and until then there are no provisions to compare"
)
_TIMELINE_LANE_UNREADABLE = "the law lane could not be read on this install"


def _provision_timeline_payload(db: Session, doc: LawDocument) -> dict:
    """Analytic 1's payload for one document, shared by the JSON route and the reader page.

    ``versions`` (oldest first) dates every stored version that has a law-model row (whether or not it held provisions to compare) from ``law_revisions`` -- the capture
    time this instance recorded, which is when the version was SEEN here, not when it was enacted
    -- and names the stored revision it is, so every event can link to the version's own text.
    """
    lane_key = getattr(doc, "lane_key", None)
    if not lane_key:
        return {"available": False, "reason": _TIMELINE_NO_ROW}
    rows = (
        db.query(LawRevision.lane_key, LawRevision.id, LawRevision.observed_at)
        .filter(LawRevision.document_id == doc.id, LawRevision.lane_key.isnot(None))
        .order_by(LawRevision.observed_at.asc(), LawRevision.id.asc())
        .all()
    )
    order = [key for key, _id, _at in rows if key is not None]  # the filter excludes None; this narrows the type
    try:
        from src.law.analytics import provision_timeline
        from src.versioned.store import lane_session

        with lane_session("law") as lane:
            payload = provision_timeline(lane, lane_key, revision_order=order)
    except Exception as exc:  # noqa: BLE001 - the lane is an addition; a GET must not 500 on it
        log_failure(_LOG, f"law provision timeline unavailable for {doc.id}", exc, level=logging.DEBUG)
        return {"available": False, "reason": _TIMELINE_LANE_UNREADABLE}
    payload["available"] = True
    payload["versions"] = [
        {"version": key, "revision_id": rid, "observed_at": at.isoformat() if at else None}
        for key, rid, at in rows
        if key is not None
    ]
    return payload


def _provision_timeline_html(payload: dict, esc) -> str:
    """The reader's "Provisions that changed" fold: the finding in the summary, the per-version list,
    method and caveat inside the fold (one click away). Words and data are separate elements, because
    the i18n walker translates a text node only when it matches a key exactly."""
    from src.law.analytics import CAVEAT_SHORT_TIMELINE

    # The short caveat sits IN the summary, beside the count, so it is visible with the fold closed.
    # The count is DISTINCT provisions (one changed in five versions counts once), matching the label.
    def head(count: str) -> str:
        return (
            f"<summary><span>Provisions that changed</span> <span class='count'>{count}</span> "
            f"<span class='caveat'>{esc(CAVEAT_SHORT_TIMELINE)}</span></summary>"
        )

    if not payload.get("available"):
        return (
            "<details class='versions provisions'>" + head("—")
            + f"<p class='muted'>{esc(payload.get('reason') or '')}</p></details>"
        )
    dated = {v["version"]: v for v in payload.get("versions") or []}
    by_version: dict[str, list[dict]] = {}
    for e in payload.get("events") or []:
        by_version.setdefault(e["version"], []).append(e)
    items = []
    for key, events in by_version.items():
        v = dated.get(key) or {}
        when = (v.get("observed_at") or "")[:16].replace("T", " ") or "—"
        rid = v.get("revision_id")
        stamp = f"<a href='?version={int(rid)}'>{esc(when)}</a>" if rid is not None else f"<span>{esc(when)}</span>"
        rows = "".join(
            f"<li><code>{esc(e['address'])}</code> <span>{esc(e['change'])}</span></li>" for e in events
        )
        items.append(f"<li>{stamp}<ul>{rows}</ul></li>")
    body = (
        f"<ol>{''.join(items)}</ol>"
        if items
        else "<p class='muted'>No provision changed between the stored versions.</p>"
    )
    unplaced = payload.get("versions_without_a_known_position") or []
    extra = (
        f"<p class='muted'><span>Versions that could not be placed in order</span> <b>{len(unplaced)}</b></p>"
        if unplaced
        else ""
    )
    return (
        "<details class='versions provisions'>" + head(str(len(payload.get("changes_per_provision") or {})))
        + body + extra
        + f"<p class='muted'>{esc(payload.get('method') or '')}</p>"
        + f"<p class='muted'>{esc(payload.get('caveat') or '')}</p></details>"
    )


@router.get("/amendment-velocity")
def law_amendment_velocity(
    period: Annotated[str, Query(pattern="^(month|year)$")] = "month",
    db: Session = Depends(get_db),
) -> dict:
    """Analytic 2 (Q914 = a): captured versions per jurisdiction per period.

    NOT a legislative rate, and the payload says so: the caveat travels with the numbers
    and ``tracked_documents`` is returned per jurisdiction as the denominator a reader
    would need — which this endpoint deliberately does not divide by.
    """
    from src.law.analytics import amendment_velocity

    return amendment_velocity(db, period=period)


def _document_or_404(db: Session, document_id: int) -> LawDocument:
    doc = db.query(LawDocument).filter_by(id=document_id).first()
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found.")
    return doc


@router.get("/documents/{document_id}/versions")
def law_document_versions(document_id: int, db: Session = Depends(get_db)) -> dict:
    """The shared version reader's payload for one law (Q918 + its note; Q905; Q908).

    The same keys ``/api/wiki/pages/{id}/versions`` returns, so ``ooversions.js`` draws
    one set of controls and disclosures for both. Read-only and local.
    """
    from src.law.versions import reader_payload

    return reader_payload(db, _document_or_404(db, document_id))


@router.get("/documents/{document_id}/compare")
def law_document_compare(
    document_id: int,
    a: Annotated[int, Query(alias="from", description="The older version (a LawRevision id).")],
    b: Annotated[int, Query(alias="to", description="The newer version (a LawRevision id).")],
    part: Annotated[str | None, Query(max_length=512, description="A provision address to scope to.")] = None,
    db: Session = Depends(get_db),
) -> dict:
    """Two versions side by side, computed here from their stored texts, with the
    provision navigation between them. A version whose text was never stored refuses by
    name (``method: text-not-held``) rather than being compared as its neighbour."""
    from src.law.versions import compare_payload

    doc = _document_or_404(db, document_id)
    try:
        return compare_payload(db, doc, a, b, part=part)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=http_detail(exc)) from exc


@router.get("/versions/search")
def law_versions_search(
    q: Annotated[str, Query(min_length=1, max_length=300)],
    on: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$", description="In force on this day.")] = None,
    lang: Annotated[str | None, Query(max_length=16)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    db: Session = Depends(get_db),
) -> dict:
    """Point-in-time search (Q916 = a): the versions containing the words that were in
    force on ``on`` among the versions this instance holds. No Article per version."""
    from src.law.pit_search import search

    return search(db, q, on=on, language=lang, limit=limit)


@router.get("/topics")
def law_topics(
    q: Annotated[str, Query(min_length=1, max_length=300)],
    db: Session = Depends(get_db),
) -> dict:
    """Analytic 3 (Q914): a topic's reach across jurisdictions — counts, never a ratio."""
    from src.law.analytics import topic_by_jurisdiction

    return topic_by_jurisdiction(db, q)


@router.get("/thesauri")
def law_thesauri() -> dict:
    """The topic thesauri built on this computer (R737): each one's state and reason, read from the data directory.

    Only a file whose format and SHA-256 hold (``ok``) is ever used; any other state is said with its reason. Local
    reads only: no connection, no database."""
    from src.catalog.thesaurus_store import statuses

    return {"thesauri": statuses()}


@router.get("/amendment-map")
def law_amendment_map(
    days: Annotated[int, Query(ge=1, le=3660)] = 365,
    db: Session = Depends(get_db),
) -> dict:
    """Analytic 4 (Q914): captured amendments per country over a window, with its vintage."""
    from src.law.analytics import amendment_map

    return amendment_map(db, days=days)


@router.get("/this-week")
def law_this_week(
    days: Annotated[int, Query(ge=1, le=90)] = 7,
    db: Session = Depends(get_db),
) -> dict:
    """Analytic 5 (Q914): what changed in the laws I follow over the last ``days``."""
    from src.law.analytics import changed_this_week

    return changed_this_week(db, days=days)


@router.get("/documents/{document_id}/view", response_class=HTMLResponse)
def view_law_document(
    document_id: int,
    version: Annotated[int | None, Query(description="A LawRevision id to display instead of the current text.")] = None,
    db: Session = Depends(get_db),
):
    """Render the locally-stored copy of a tracked law as a clean reading page.

    Shows the CURRENT text with a version selector, plus the full amendment timeline
    (each change as a coloured diff), and links back to the official gazette as an
    explicit, confirmed external action. A research mirror, never the authoritative
    source — nothing here is legal advice, and the text is whatever we captured, not a
    live consolidation unless ``consolidated`` says so.

    L0 DEFECT 1 (Q917), AND WHY IT WAS WORTH A RULING. This page rendered
    ``doc.baseline_text`` — the FIRST snapshot ever taken — under a heading carrying the
    document's title, with every later amendment shown only as a diff underneath. So a
    reader of a much-amended Act was shown the superseded text as *the law*, and the
    materialised current text (``latest_text``, written by the tracker since the
    versioned-sources ruling) was read by nothing. The failure direction is the bad one:
    an out-of-date statute is plausible, complete and wrong, where an empty page would at
    least have announced itself.

    ``?version=<revision id>`` shows one stored past version instead. A revision that
    carries no stored text REFUSES by name rather than falling through to another
    version's text — showing the wrong version's words under the right version's date is
    the same defect this endpoint is being fixed for, one level down.
    """
    import html as _html

    from src.utils.security import safe_href

    doc = db.query(LawDocument).filter_by(id=document_id).first()
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found.")

    revs = (
        db.query(LawRevision)
        .filter_by(document_id=doc.id)
        .order_by(LawRevision.observed_at.desc(), LawRevision.id.desc())
        .all()
    )

    # The current text's own revision first: not the newest one, where the law went back to an earlier text (row 1531).
    held_first = sorted(revs, key=lambda r: r.id != doc.latest_text_revid)
    # Row 1531: a text the law went back to holds from the day it was seen again, not from its first day.
    from src.law.versions import effective_versions

    backs = returns_of(db, doc.id)
    last = effective_versions(revs, backs)[-1] if revs and backs else None
    again = last if last is not None and last.returned and last.revision_id == doc.latest_text_revid else None
    shown, text, shown_note = _selected_version(doc, revs, version)
    # _selected_version is untyped (a revision or None); the id is read once, here.
    shown_id: int | None = getattr(shown, "id", None)
    paras = (
        "".join(f"<p>{_html.escape(line)}</p>" for line in (text or "").split("\n") if line.strip())
        or f"<p class='muted'>{_html.escape(shown_note or 'No text captured yet — track this document to store a snapshot.')}</p>"
    )
    # Read ONCE, before anything that renders it: two reads could return two answers
    # if a concurrent pass rewrote the row between them, and a page showing one
    # document's licence beside another's language group is the failure this whole
    # model is shaped to avoid.
    lane = _lane_meta(doc)
    version_picker = _version_picker(doc, revs, shown, _html.escape)
    from src.law.versions import AI_LABEL, _lane_facts, _latest_summaries

    summaries = _latest_summaries(db, [r.id for r in revs])
    facts = _lane_facts(db, doc)
    # S05-07 S1: the ONE version reader, the same component the Wikipedia panel mounts
    # (Q918's note). It mounts itself from these attributes -- no inline script -- and
    # the no-script selector above stays, so the page still works with script blocked.
    compare_html = (
        f'<section class="versions compare"><h2>Compare versions</h2>'
        f'<div data-ov-base="/api/law/documents/{doc.id}"'
        + (f' data-ov-to="{shown_id}"' if shown_id is not None else "")
        + '></div></section><script src="/static/ooversions.js" defer></script>'
    )
    rev_items = []
    for r in revs:
        when = r.observed_at.strftime("%Y-%m-%d %H:%M") if r.observed_at else "—"
        # The first capture is the BASELINE, not an amendment: a 0-byte row
        # labelled as a change confused the live test — say what it is.
        if not r.diff and not (r.delta_bytes or 0):
            rev_items.append(
                f"<details class='rev'><summary>{when} · <span>baseline captured "
                f"(the reference text — amendments are measured against it)</span></summary>"
                f"<div class='basis'>{_html.escape(_BASIS_WORDS.get(r.diff_basis or '', _BASIS_UNRECORDED))}</div>"
                f"<div class='diff'><div class='muted'>No change: this is the first "
                f"snapshot.</div></div></details>"
            )
            continue
        delta = f"{'+' if (r.delta_bytes or 0) > 0 else ''}{r.delta_bytes or 0} bytes"
        reasons = law_flag_reasons(r.flag_reasons, r.diff)
        flags = (
            f" · <span class='flag'>{_html.escape(', '.join(_FLAG_WORDS.get(c, c) for c in reasons) or 'flagged')}</span>"
            if law_is_flagged(r.flagged, r.diff)
            else ""
        )
        # The anchor the byte figure and the diff were measured against. A history that
        # mixes baseline-anchored rows (recorded before Q917) with previous-anchored ones
        # is showing two quantities under one heading, so every row says which it is.
        basis = _BASIS_WORDS.get(r.diff_basis or "", _BASIS_UNRECORDED)
        # Q920 = a: a summary is AI-derived, labelled so beside it, and ABSENT when there
        # is none -- never an empty labelled box. The label and the words are separate
        # elements so the walker translates the label and leaves the model's text alone.
        summary = summaries.get(r.id)
        ai_html = (
            f"<div class='ai'><span class='ai-label'>{_html.escape(AI_LABEL)}</span> "
            f"<span class='ai-text'>“{_html.escape(summary.summary)}”</span> "
            f"<span class='muted'>— {_html.escape(summary.model)}</span></div>"
            if summary is not None
            else ""
        )
        rev_items.append(
            f"<details class='rev'><summary>{when} · {delta}{flags}</summary>"
            f"<div class='basis'>{_html.escape(basis)}</div>{ai_html}"
            f"<div class='diff'>{_diff_to_html(r.diff, _html.escape)}</div></details>"
        )
    # Q908 = a: one document identity, N language versions "aligned by identity". This is
    # the LINK half of it. The reader's language SWITCH is 0.5 (S05-07), so this lists the
    # other versions and says what they are rather than pretending to be a switcher.
    #
    # Each entry is three separate elements -- the language tag, the title, the kind --
    # because the walker translates a text node only when it matches a key exactly, and a
    # line reading "fr · Loi … · official translation" matches nothing in any locale.
    siblings_html = ""
    others = [x for x in facts["languages"] if not x["current"]]
    if others:
        # Q908 = a: the reader's language SWITCH (0.5). Each other language version this
        # instance tracks opens in THIS reader; one it does not track is listed and says
        # so, rather than sending the reader to a live page as though it were a copy.
        items = "".join(
            f"<li><span class='lang'>{_html.escape(x['language'])}</span> "
            + (
                f"<a href='/api/law/documents/{int(x['id'])}/view'>{_html.escape(x['title'] or x['language'])}</a>"
                if x["id"] is not None
                else f"<span>{_html.escape(x['title'] or '')}</span> "
                "<span class='muted'>not tracked on this machine</span>"
            )
            + "</li>"
            for x in others
        )
        current = next((x for x in facts["languages"] if x["current"]), None)
        siblings_html = (
            "<section class='versions langs'><h2>Other language versions</h2>"
            + (
                f"<p class='muted'><span>Reading</span> <span class='lang'>{_html.escape(current['language'])}</span></p>"
                if current
                else ""
            )
            + f"<ul>{items}</ul>"
            "<p class='muted'>Each language version is tracked as its own document, with "
            "its own history. They are the same law, aligned by identity.</p></section>"
        )
    elif lane is not None and lane.siblings:
        items = "".join(
            f"<li><span class='lang'>{_html.escape(language)}</span> "
            + (
                f"<a href='{_html.escape(safe_href(url) or '')}' class='ext'>{_html.escape(title or url)}</a>"
                if url
                else f"<span>{_html.escape(title)}</span>"
            )
            + "</li>"
            for language, title, url in lane.siblings
        )
        siblings_html = (
            "<section class='versions langs'><h2>Other language versions</h2>"
            f"<ul>{items}</ul>"
            "<p class='muted'>Each language version is tracked as its own document, with "
            "its own history. They are the same law, aligned by identity.</p></section>"
        )

    provisions_html = _provision_timeline_html(_provision_timeline_payload(db, doc), _html.escape)
    # R753 condition 1: a move between published formats is a permanent, visible entry in this
    # history, placed by its date among the amendments and never counted as one. Label and value
    # are separate elements throughout, so the walker translates the words and leaves the
    # addresses and hashes alone.
    dated = [((r.observed_at or datetime.min), item) for r, item in zip(revs, rev_items, strict=True)]
    for c in _format_changes(db, doc.id):
        when = c.changed_at.strftime("%Y-%m-%d %H:%M") if c.changed_at else "—"
        from_href = safe_href(c.from_url) or ""
        to_href = safe_href(c.to_url) or ""
        dated.append((
            c.changed_at or datetime.min,
            f"<details class='rev fmt'><summary>{when} · <span>format change: now read from the publisher's own XML</span>"
            f"</summary><div class='basis'><span>Not an amendment: the page read in the same pass matched the stored "
            f"text, so the act did not change, only how it is read.</span></div>"
            f"<div class='mrow'><span>Previous address</span> <a class='ext' href='{_html.escape(from_href)}'>"
            f"{_html.escape(c.from_url)}</a></div>"
            f"<div class='mrow'><span>New address</span> <a class='ext' href='{_html.escape(to_href)}'>"
            f"{_html.escape(c.to_url)}</a></div>"
            f"<div class='mrow'><span>Text hash before</span> <code>{_html.escape(c.from_hash or '')}</code></div>"
            f"<div class='mrow'><span>Text hash after</span> <code>{_html.escape(c.to_hash or '')}</code></div>"
            + (
                "<div class='muted'><span>The previous reading is kept with this entry.</span></div>"
                if (c.from_baseline_text is not None or c.from_latest_text is not None)
                else ""
            )
            + "</details>",
        ))
    left_days = {r.id: r.observed_at.strftime("%Y-%m-%d %H:%M") for r in revs if r.observed_at}
    # Row 1531: the days the law read again as a text it had before, among the changes by date. The text itself is one click away.
    for b in backs:
        reasons = [r for r in (b.flag_reasons or "").split(",") if r]
        size = f" · {b.delta_bytes:+d} bytes" if b.delta_bytes is not None else ""
        flags = f" · <span class='flag'>{_html.escape(', '.join(_FLAG_WORDS.get(c, c) for c in reasons))}</span>" if reasons else ""
        left = (
            f"<div class='mrow'><span>The text it left</span> <a href='?version={int(b.from_revision_id)}'>"
            f"{_html.escape(left_days.get(b.from_revision_id) or '—')}</a></div>"
            if b.from_revision_id is not None
            else ""
        )
        first_read = b.text_of.strftime("%Y-%m-%d %H:%M") if b.text_of else "—"
        dated.append((
            b.observed_at,
            f"<details class='rev back'><summary>{b.observed_at.strftime('%Y-%m-%d %H:%M')} · <span>went back to a text this law "
            f"had before</span>{size}{flags}</summary>"
            f"<div class='mrow'><span>That text, first read on</span> <a href='?version={int(b.revision_id)}'>{first_read}</a></div>"
            f"{left}<div class='muted'><span>To see the words that differ, compare the two versions on this page.</span></div>"
            "</details>",
        ))
    if len(dated) > len(rev_items):
        rev_items = [item for _when, item in sorted(dated, key=lambda t: t[0].replace(tzinfo=None), reverse=True)]
    revs_html = (
        ("<section class='history'><h2>Amendment history</h2>" + "".join(rev_items) + "</section>")
        if rev_items
        else ""
    )

    def _row(label: str, value: str | None) -> str:
        return f"<div class='mrow'><span>{label}</span><b>{value}</b></div>" if value else ""

    official = safe_href(doc.official_url or doc.url)
    meta_rows = "".join(
        [
            _row("Jurisdiction", _html.escape((doc.jurisdiction or "").upper())),
            _row("Category", _html.escape(doc.category or "")),
            # The Chromium click-through of this block (2026-09-18, en/fr/de/ar) caught
            # three of its labels rendering in English under every locale. Two were simply
            # unkeyed; this one ALSO could not safely become a key, because the i18n walker
            # matches a text node EXACTLY and a bare "Text" would then translate every
            # element anywhere in the app whose whole content is that word. The label is
            # renamed to what the row actually says -- which KIND of text is stored -- so it
            # is both unambiguous to a reader and safe as a key. Its two values are phrases
            # this page itself emits (not stored data), so they are keyed as well; `_row`
            # puts label and value in separate elements, which is what lets each translate.
            _row(
                "Text kind",
                "point-in-time consolidation" if doc.consolidated else "raw captured fetch",
            ),
            _row(
                "Last checked",
                _html.escape(doc.last_checked_at.strftime("%Y-%m-%d %H:%M"))
                if doc.last_checked_at
                else None,
            ),
            _row("Last status", _html.escape(doc.last_status) if doc.last_status else None),
            # Every list of changes counts the same: the first capture is not one (row 1374), going back to an earlier text is.
            _row("Changes recorded", str(sum(1 for r in revs if r.diff is not None or r.delta_bytes) + len(backs)) if revs else None),
            # L0 defect 3 (Q917): the adapter's three dates, each shown only where it is
            # known, and each labelled with what it MEANS. "Published 2026-07-31" for a
            # 2018 Act was the maintainer's original complaint, and it came from one field
            # standing in for three. `retrieved_on` is composed from the revision's own
            # `observed_at` rather than stored twice — the label says so.
            _row("Enacted", _html.escape(doc.enacted_on) if doc.enacted_on else None),
            _row("This text is in force from", _in_force_cell(shown, held_first, _html.escape, again=again)),
            _row(
                "Captured by this instance",
                _html.escape(_retrieved_on(doc, shown, held_first) or "") or None,
            ),
            _row("Showing", _shown_cell(doc, shown, _html.escape)),
            # The law model's block (Q927's licence, Q901's provenance, Q908's identity).
            # Absent rather than empty when `law.db` has nothing for this document: a row
            # reading "Licence: —" states that we looked and found none, which is a
            # different fact from never having recorded one.
            _row(
                "Licence",
                (
                    f"<a class='ext' href='{_html.escape(lane.licence_url)}' "
                    f"rel='noopener noreferrer'>{_html.escape(lane.licence_name)}</a>"
                    if (lane is not None and lane.licence_url)
                    else (_html.escape(lane.licence_name) if lane is not None else None)
                ),
            ),
            _row(
                "Redistribution",
                _html.escape(_REDISTRIBUTION_WORDS.get(lane.redistribution, lane.redistribution))
                if lane is not None
                else None,
            ),
            # The phrase and the body are SEPARATE elements: the walker translates a text
            # node only when it matches a key exactly, so a body name inside the sentence
            # would freeze the whole line in English.
            _row(
                "Provenance",
                (
                    f"<span>{_html.escape(lane.provenance)}</span>"
                    + (f" <span class='muted'>({_html.escape(lane.provenance_body)})</span>"
                       if lane.provenance_body else "")
                )
                if lane is not None
                else None,
            ),
            _row("Identity", _html.escape(lane.identity) if (lane and lane.identity) else None),
            # R1000 (Q314 = a, R6): the subnational jurisdiction with its parent country's alpha-3. An OSM relation key
            # says so beside it, in the map's own words, so a fallback identity is never read as an ISO code.
            _row("Subdivision", _subdivision_cell(lane.subdivision if lane is not None else None)),
            # Q918: the ELI / CELEX permalink, built from the identifier by rule (never
            # looked up, never a model's), and this instance's own permalink for the
            # version on screen.
            _row(
                "ELI / CELEX permalink",
                (
                    f"<a class='ext' href='{_html.escape(facts['identifier']['url'])}' "
                    f"rel='noopener noreferrer'>{_html.escape(facts['identifier']['url'])}</a>"
                )
                if (facts["identifier"] and facts["identifier"]["url"])
                else None,
            ),
            _row(
                "Permalink",
                "<code>"
                + _html.escape(
                    f"/api/law/documents/{doc.id}/view"
                    + (f"?version={shown_id}" if shown_id is not None else "")
                )
                + "</code>",
            ),
        ]
    )
    # The footer used to read "Captured snapshot — it does not change if the official text
    # is later amended", which was true of the baseline this page used to show and became
    # FALSE the moment it started showing the current text. A sentence about what the
    # reader is looking at has to be derived from what is on screen, or it is a fabricated
    # caveat pointing the wrong way.
    footer_line = (
        "This is the newest text this instance captured — not a live consolidation. It "
        "moves when a later capture finds the official text amended (each change is shown "
        "above)."
        if shown is None
        else "A stored past version. The current captured text is the first entry in the "
        "version list above."
    )
    title = _html.escape(doc.title or "(untitled)")
    official_html = (
        f"<a class='ext src-link' href='{_html.escape(official)}' rel='noopener noreferrer'>Open the official gazette ↗</a>"
        if official
        else "<span class='muted'>No official (http/https) URL recorded.</span>"
    )

    doc_html = f"""<!DOCTYPE html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><style>
  :root {{ color-scheme: light dark; --paper:#0e1116; --fg:#e7e9ee; --mut:#8b93a1; --line:#222833;
    --accent:#5ea0ff; --card:#141923; --add:#2ea043; --del:#f85149; --warn:#f0a23a; }}
  @media (prefers-color-scheme: light) {{ :root {{ --paper:#faf8f4; --fg:#1a1d22; --mut:#6b7280;
    --line:#e4e0d8; --card:#fff; --accent:#2b6cd4; }} }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--paper); color:var(--fg); font:17px/1.7 Georgia,'Times New Roman',serif; }}
  .wrap {{ max-width:820px; margin:0 auto; padding:28px 22px 80px; }}
  .crumb {{ font:12px/1.4 system-ui,sans-serif; color:var(--mut); margin-bottom:16px; }}
  h1 {{ font-size:27px; line-height:1.25; margin:0 0 14px; }}
  .meta {{ font:13px/1.6 system-ui,sans-serif; background:var(--card); border:1px solid var(--line);
    border-radius:10px; padding:10px 14px; margin:0 0 22px; }}
  .mrow {{ display:flex; justify-content:space-between; gap:14px; padding:3px 0; border-top:1px solid var(--line); }}
  .mrow:first-child {{ border-top:0; }} .mrow span {{ color:var(--mut); }} .mrow b {{ font-weight:600; text-align:right; }}
  article p {{ margin:0 0 1.05em; }} .muted {{ color:var(--mut); }}
  .history, .versions {{ margin-top:30px; }}
  .versions ol {{ list-style:none; margin:0; padding:0; font:13px/1.9 system-ui,sans-serif; }}
  .versions li {{ border-top:1px solid var(--line); padding:4px 0; }}
  .versions li:first-child {{ border-top:0; }}
  a.vsel.on {{ font-weight:700; }}
  .now {{ font:11px system-ui,sans-serif; color:var(--mut); }}
  .vnote {{ font:12px/1.6 system-ui,sans-serif; margin:8px 0 0; }}
  .provisions summary {{ font:14px/1.6 system-ui,sans-serif; cursor:pointer; }}
  .provisions .count {{ font-weight:700; }} .provisions .caveat {{ display:block; font-size:12px; color:var(--mut); }}
  .provisions ul {{ list-style:none; margin:0; padding:0 0 0 14px; }} .provisions p {{ font:12px/1.6 system-ui,sans-serif; }}
  .basis {{ font:12px/1.5 system-ui,sans-serif; color:var(--mut); padding:2px 12px 6px; }}
  .history h2, .versions h2, .src-h {{ font:600 14px system-ui,sans-serif; color:var(--mut); text-transform:uppercase;
    letter-spacing:.04em; margin:0 0 10px; }}
  details.rev {{ border:1px solid var(--line); border-radius:8px; margin-bottom:7px; background:var(--card); }}
  details.rev summary {{ cursor:pointer; padding:8px 12px; font:13px system-ui,sans-serif; }}
  .flag {{ color:var(--warn); font-weight:600; }}
  .diff {{ font:12px/1.5 ui-monospace,Menlo,Consolas,monospace; padding:6px 0; border-top:1px solid var(--line); overflow:auto; }}
  .dl {{ padding:0 12px; white-space:pre-wrap; }}
  .dl.add {{ background:color-mix(in srgb,var(--add) 16%,transparent); }}
  .dl.del {{ background:color-mix(in srgb,var(--del) 16%,transparent); }}
  .dl.ctx {{ color:var(--mut); }}
  .dl.note {{ color:var(--mut); font-style:italic; }}
  a {{ color:var(--accent); }}
  footer {{ margin-top:34px; padding-top:18px; border-top:1px solid var(--line);
    font:13px/1.6 system-ui,sans-serif; color:var(--mut); }}
  .src-link {{ display:inline-block; margin-top:6px; font-weight:600; }}
  .vp {{ }} .vd {{ color:var(--mut); font-variant-numeric:tabular-nums; }}
  .ai {{ font:13px/1.5 system-ui,sans-serif; border-inline-start:3px solid var(--warn); padding:4px 12px; margin:0 12px 6px; }}
  .ai-label {{ font-weight:600; color:var(--warn); }}
  .compare {{ font-size:13px; }}
</style>
<!-- The i18n engine, as the ARTICLE reader already loads it. This page is served
     standalone (its own browser tab, not the SPA), and until 2026-09-18 it loaded
     nothing, so every word on it was English whatever the operator's UI language —
     on a surface whose whole job is a legal text. The walker matches a text node
     EXACTLY, which is why every phrase this page emits is in its own element with
     the dates and byte counts beside it as data. -->
<script src="/static/oo-token.js"></script>
<script src="/static/i18n.js" defer></script>
<script src="/static/ext-confirm.js" defer></script>
</head><body data-ext-confirm="law">
<div class="wrap">
  <div class="crumb">Open Omniscience · World law · offline stored copy — a research mirror, not legal advice</div>
  <article><h1>{title}</h1><div class="meta">{meta_rows}</div>{paras}</article>
  {version_picker}
  {compare_html}
  {siblings_html}
  {provisions_html}
  {revs_html}
  <footer>
    {footer_line}
    <div style="margin-top:8px">{official_html}</div>
    <div style="font-size:12px">Opening the gazette makes a live request from your machine; you'll be asked to confirm.</div>
  </footer>
</div>
</body></html>"""
    return HTMLResponse(content=doc_html)
