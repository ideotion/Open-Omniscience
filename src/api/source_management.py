"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism

Copyright (C) 2026 Ideotion

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program.  If not, see <http://www.gnu.org/licenses/>.

For inquiries, contact: open-omniscience@ideotion.com
"""

"""
Source Management API Endpoints for Open Omniscience

This module provides FastAPI endpoints for comprehensive source management,
including groups, metadata, and discovery functionality.

Author: Ideotion
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

# Import database models and SourceManager
from src.database.session import get_db
from src.database.source_manager import SourceManager
from src.monitoring.secret_scrub import http_detail, log_failure
from src.paths import repo_root
from src.utils.log_typed_text import body_said, text_said

# Import logging config
from src.utils.logging_config import setup_logging

logger = setup_logging("source_management_api")

# Create router
router = APIRouter(prefix="/api/sources", tags=["Source Management"])

# Rate limiter
from src.api.ratelimit import limiter


def _shown(url: str | None) -> str | None:
    """A source's ``rss_url`` (or a discovered feed URL) as an ANSWER shows it (R637; a log line takes ``reported_url``, R734): its login masked as ``***@``
    by the fetcher's own ``failure_url``. The stored value, the fetch and the exports keep the URL as written. Imported on use, as
    every reader of the mask imports it (``src.ingest`` is heavy)."""
    from src.ingest.fetch_verdict import shown_url

    return shown_url(url)


def _reported_data(data: Any) -> Any:
    """A request body as a LOG LINE writes it (R734): a dict's ``rss_url`` through ``reported_url`` (login, every query value but a
    harmless one, and the fragment masked), everything else as sent. Never :func:`_shown`: a log line is a report, not an answer
    a form sends back (the second security read on R734)."""
    if isinstance(data, dict) and isinstance(data.get("rss_url"), str):
        from src.ingest.fetch_verdict import reported_url

        return {**data, "rss_url": reported_url(data["rss_url"])}
    return data


def _shown_found(row: Any) -> Any:
    """A discovery result as the answer shows it: its ``url``, ``rss_url`` and each of its ``rss_urls`` through :func:`_shown`.
    ``/discover/rss`` hands back a listed source's stored ``rss_url`` as both ``url`` and ``rss_url``."""
    if not isinstance(row, dict):
        return row
    out = dict(row)
    for key in ("url", "rss_url"):
        if isinstance(out.get(key), str):
            out[key] = _shown(out[key])
    if isinstance(out.get("rss_urls"), list):
        out["rss_urls"] = [_shown(u) if isinstance(u, str) else u for u in out["rss_urls"]]
    return out


def _to_store(sent: Any, stored: str | None) -> Any:
    """The ``rss_url`` a write from the UI stores (R637): the answers show a login as ``***@``, so the masked form sent back for a
    row means that row's stored URL; ``fetch_verdict.url_to_store`` holds the rule (a login never goes to another host)."""
    from src.ingest.fetch_verdict import url_to_store

    return url_to_store(sent, stored)


# ==================== DISCOVERY CANDIDATES (WP5 / RM-19) ====================
# Machine-suggested sources, staged for the operator's decision. Transparent by
# construction: evidence travels with every candidate; promotion creates a
# DISABLED Source the operator must still enable; dismissal is remembered.


@router.get("/candidates", response_model=dict)
@limiter.limit("100/hour")
def list_source_candidates(
    request: Request,
    status: str = Query("candidate", pattern="^(candidate|promoted|dismissed|all)$"),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """List discovery candidates with their channel + evidence."""
    import json as _json

    from src.database.models import SourceCandidate

    q = db.query(SourceCandidate)
    if status != "all":
        q = q.filter(SourceCandidate.status == status)
    rows = q.order_by(SourceCandidate.first_seen.desc()).limit(limit).all()
    return {
        "count": len(rows),
        "candidates": [
            {
                "id": c.id,
                "domain": c.domain,
                "suggested_name": c.suggested_name,
                "channel": c.channel,
                "evidence": _json.loads(c.evidence) if c.evidence else {},
                "status": c.status,
                "first_seen": c.first_seen.isoformat() if c.first_seen else None,
            }
            for c in rows
        ],
    }


@router.post("/candidates/{candidate_id}/promote", response_model=dict)
@limiter.limit("100/hour")
def promote_source_candidate(
    request: Request, candidate_id: int, db: Session = Depends(get_db)
):
    """Promote a candidate into a DISABLED Source (the operator enables it)."""
    from src.database.models import Source, SourceCandidate

    cand = db.query(SourceCandidate).filter_by(id=candidate_id).first()
    if cand is None:
        raise HTTPException(status_code=404, detail="Candidate not found")
    if cand.status != "candidate":
        raise HTTPException(status_code=409, detail=f"Candidate is already {cand.status}")
    existing = source_for_domain(db, cand.domain)
    if existing is None:
        db.add(
            Source(
                name=cand.suggested_name or cand.domain,
                domain=cand.domain,
                enabled=False,  # the operator's deliberate act stays required
                source_type="news",
            )
        )
    cand.status = "promoted"
    db.commit()
    return {
        "promoted": cand.domain,
        "enabled": False,
        "note": "Created disabled -- review and enable it in the source list.",
    }


@router.post("/candidates/{candidate_id}/dismiss", response_model=dict)
@limiter.limit("100/hour")
def dismiss_source_candidate(
    request: Request, candidate_id: int, db: Session = Depends(get_db)
):
    """Dismiss a candidate (remembered; the channels never re-suggest it)."""
    from src.database.models import SourceCandidate

    cand = db.query(SourceCandidate).filter_by(id=candidate_id).first()
    if cand is None:
        raise HTTPException(status_code=404, detail="Candidate not found")
    cand.status = "dismissed"
    db.commit()
    return {"dismissed": cand.domain}


# ==================== FEED PROPOSALS (row 463, R852) ====================
# A feed address proposed for a feed-less source, found without a request of its own: a feed link on a start page the crawl
# supplement already read. Nothing is fetched until the operator
# accepts ONE proposal with a click; accepting sets the source's feed address and the next collection reads it.


def _feed_proposal_row(db: Session, p) -> dict:
    from src.database.models import Source
    from src.ingest.feed_proposals import _host, _site

    src = db.get(Source, p.source_id)
    domain = src.domain if src is not None else None
    host = _host(p.url) or ""  # read from the address itself, never from a stored column a restore could have written
    return {
        "id": p.id,
        "source_id": p.source_id,
        "source_name": src.name if src is not None else None,
        "source_domain": domain,
        "url": p.url,
        "host": host,
        # a feed on another host is another party (R761): said in words, never left to the reader to spot
        "other_host": bool(domain) and _site(host) != _site(domain),
        "origin": p.origin,
        "status": p.status,
        "found_at": p.found_at.isoformat() if p.found_at else None,
    }


@router.get("/feed-proposals", response_model=dict)
@limiter.limit("100/hour")
def list_feed_proposals(
    request: Request,
    status: str = Query("proposed", pattern="^(proposed|accepted|dismissed|all)$"),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """Feed proposals with their origin, and the counts by status (kept apart from sources and candidates, R773)."""
    from src.database.models import FeedProposal
    from src.ingest.feed_proposals import counts

    q = db.query(FeedProposal)
    if status != "all":
        q = q.filter(FeedProposal.status == status)
    rows = q.order_by(FeedProposal.found_at.desc(), FeedProposal.id.desc()).limit(limit).all()
    return {"counts": counts(db), "proposals": [_feed_proposal_row(db, p) for p in rows]}


@router.post("/feed-proposals/{proposal_id}/accept", response_model=dict)
@limiter.limit("100/hour")
def accept_feed_proposal(request: Request, proposal_id: int, db: Session = Depends(get_db)):
    """Set ONE source's feed address to the proposed one. Nothing is fetched here: the next collection reads it, under the
    consent and transport in force, through the fetcher's full address guard."""
    from src.ingest.feed_proposals import Refusal, accept

    p = accept(db, proposal_id)
    if isinstance(p, Refusal):
        raise HTTPException(status_code=p.code, detail=p.message)
    try:
        db.commit()
    except IntegrityError:
        # The (domain, feed) index refused it: another row of this domain stores that feed by now. Answered as the refusal
        # it is, never the driver's text.
        db.rollback()
        raise HTTPException(status_code=409, detail="another source on this site already reads this feed") from None
    from src.database.models import Source

    src = db.get(Source, p.source_id)
    return {"accepted": p.id, "source_id": p.source_id,
            "source_name": src.name if src is not None else None,
            "source_domain": src.domain if src is not None else None,
            "note": "The feed address is set. Nothing was fetched; it is read when this source is next collected."}


@router.post("/feed-proposals/{proposal_id}/dismiss", response_model=dict)
@limiter.limit("100/hour")
def dismiss_feed_proposal(request: Request, proposal_id: int, db: Session = Depends(get_db)):
    """Dismiss a proposal (remembered: the same address is never proposed again for this source)."""
    from src.ingest.feed_proposals import Refusal, dismiss

    p = dismiss(db, proposal_id)
    if isinstance(p, Refusal):
        raise HTTPException(status_code=p.code, detail=p.message)
    db.commit()
    return {"dismissed": p.id}


@router.post("/preflight", response_model=dict)
@limiter.limit("10/hour")
def run_source_preflight(
    request: Request, limit: int = Query(50, ge=1, le=500), db: Session = Depends(get_db)
):
    """Test enabled sources NOW (reachability + robots.txt) and update their
    scraper settings. Appends every verdict to data/source_preflight.jsonl --
    hand that file back when reporting source issues."""
    from src.monitoring.preflight import preflight_sources

    summary = preflight_sources(db, limit=limit)
    # All-or-nothing, as the first-run job does: an incomplete sweep (airplane mode refused it) leaves no metadata edit behind.
    if summary.get("complete"):
        db.commit()
    else:
        db.rollback()
    return summary


@router.get("/unmanaged-languages", response_model=dict)
def unmanaged_language_sources(db: Session = Depends(get_db)):
    """How many ENABLED sources publish in a language the keyword engine cannot yet
    manage (no stoplist, or unsegmented like zh/ja). These pollute analytics with
    function-word junk and inflate the corpus. Read-only: counts + per-language
    breakdown, plus the managed-language list for transparency. The operator
    decides whether to disable them (POST /disable-unmanaged-languages)."""
    from src.analytics.managed import MANAGED_LANGUAGES, is_unmanaged, normalize_lang
    from src.database.models import Source

    by_language: dict[str, int] = {}
    for (lang,) in db.query(Source.language).filter(Source.enabled.is_(True)).all():
        if is_unmanaged(lang):
            code = normalize_lang(lang)
            by_language[code] = by_language.get(code, 0) + 1
    return {
        "enabled_unmanaged": sum(by_language.values()),
        "by_language": dict(sorted(by_language.items(), key=lambda kv: -kv[1])),
        "managed_languages": sorted(MANAGED_LANGUAGES),
        "method": (
            "Enabled sources whose language has no stoplist or is unsegmented (zh/ja) — "
            "the keyword engine cannot analyse them yet, so scraping them adds junk. "
            "Kept and re-enablable; disabling is the operator's choice."
        ),
    }


@router.post("/disable-unmanaged-languages", response_model=dict)
def disable_unmanaged_language_sources(db: Session = Depends(get_db)):
    """DISABLE (never delete) every enabled source in an unmanaged language so the
    app stops accumulating un-analysable junk. Reversible: the sources stay in the
    catalogue, filterable, and re-enablable once a stoplist for their language lands.
    Returns the count + per-language breakdown of what was disabled."""
    from src.analytics.managed import is_unmanaged, normalize_lang
    from src.database.models import Source

    by_language: dict[str, int] = {}
    for src in db.query(Source).filter(Source.enabled.is_(True)).all():
        if is_unmanaged(src.language):
            src.enabled = False
            code = normalize_lang(src.language)
            by_language[code] = by_language.get(code, 0) + 1
    db.commit()
    return {
        "disabled": sum(by_language.values()),
        "by_language": dict(sorted(by_language.items(), key=lambda kv: -kv[1])),
        "note": "Sources kept and re-enablable; re-enable them when their language gains a stoplist.",
    }


@router.post("/promote-cited", response_model=dict)
@limiter.limit("30/hour")
def promote_cited_sources_endpoint(
    request: Request,
    min_source_citers: int | None = Query(None, ge=1, le=100),
    cap: int = Query(200, ge=1, le=2000),
    dry_run: bool = Query(False),
    db: Session = Depends(get_db),
):
    """Auto-integrate in-article SECONDARY sources: register a domain cited by enough
    DISTINCT sources as a new DISABLED ``cited`` source (metadata only -- never fetched
    until you enable it). Independence is measured by distinct SOURCES, not article
    count; commerce/social storefronts are excluded and existing outlets are alias-
    deduped. ``cited`` is a DESCRIPTIVE provenance class, never a quality score.
    ``dry_run=true`` previews the candidates without creating anything.
    """
    from src.discovery.cited_sources import promote_cited_sources

    result = promote_cited_sources(db, min_source_citers=min_source_citers, cap=cap, dry_run=dry_run)
    if not dry_run:
        db.commit()
    return result


# ==================== DISCOVERY TRAIL / QUALIFIED-CITATIONS TALLY (L5) ====================
# Per-source provenance panel + citation tally, per the 2026-07-20 ruling: where a
# source was discovered (with the citing trail so a user can check "the source's
# source"), and how many of its OWN cited domains are qualified/disqualified --
# descriptive counts only, never a score/grade.


# --------------------------------------------------------------------------- #
# THE SHIPPED-VERDICT EDITOR (Q1106 = a)
#
# THESE THREE MUST STAY ABOVE EVERY `/{source_id}` ROUTE ON THIS ROUTER, and the reason is
# not style. FastAPI matches in REGISTRATION order, and `GET /api/sources/{source_id}`
# matches any single segment -- so with these defined further down, `/api/sources/overlay`
# reached the by-id handler, which answered 422 "Input should be a valid integer, unable to
# parse string as an integer". The panel rendered that sentence where its counts belong.
#
# Found by the Chromium walk, not by the suite: every test of this feature called
# `overlay_status(db)` directly, and a handler exercised as a function is not a tested
# ROUTE. `tests/test_overlay_editor.py` now drives all three through the real app, which is
# what will catch the next reordering.
# --------------------------------------------------------------------------- #
@router.get("/overlay")
def overlay_editor_state(db: Session = Depends(get_db)) -> dict:
    """What the shipped qualification overlay contains, what this install took from it,
    and what adopting now would change (Q1106 = a, the editor's read half).

    Read-only and local: no network, no writes, nothing judged. The preview figures are
    published BEFORE the buttons because adopting is a write to the operator's own
    corpus, and the one direction a reader would not think to ask about -- a shipped
    ``disqualified`` verdict taking a source OUT of collection -- is the one that has to
    be on the screen first.
    """
    from src.catalog.qualification_overlay import overlay_status

    return overlay_status(db)


@router.post("/overlay/adopt", response_model=dict)
def overlay_adopt(db: Session = Depends(get_db)) -> dict:
    """Adopt the shipped verdicts now, and resume adopting them at startup.

    Turning the preference back on is HALF THE OPERATION, not a side effect: adoption is
    idempotent and only ever touches rows this install has never judged, so a run that
    left the preference off would be undone by the operator's next revert-shaped question
    -- "why did my sources come back" in reverse. Local only; no network, so no consent
    gate (invariant #14 covers egress, and this reaches nothing outside the database).
    """
    from src.catalog.qualification_overlay import apply_overlay

    try:
        from src.config.app_settings import save_settings

        save_settings({"adopt_shipped_verdicts": True})
        preference_held = True
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed into a clean result
        log_failure(logger, "adopted the overlay but could not persist the preference", exc, level=logging.WARNING)
        preference_held = False
    tally = dict(apply_overlay(db))
    tally["preference_held"] = preference_held
    return tally


@router.post("/overlay/revert", response_model=dict)
def overlay_revert(db: Session = Depends(get_db)) -> dict:
    """Put back every row the shipped overlay stamped here, and stop adopting at startup.

    The rows go back to "no verdict has been reached here", which is what they actually
    said before adoption touched them. Rows this install has since judged for itself are
    left alone and counted, as are rows with a newer verdict a backup merge brought in
    (``imported_since``) and rows the overlay stamped over a curated catalogue stamp --
    reverting those would invent a state rather than restore one. Local only.
    """
    from src.catalog.qualification_overlay import revert_overlay

    return revert_overlay(db, now=datetime.now(UTC))

@router.get("/official-instruments")
def official_instruments_observable(
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    headlines_per_source: Annotated[int, Query(ge=5, le=500)] = 60,
    db: Session = Depends(get_db),
) -> dict:
    """The `primary_source` axis as an OBSERVABLE (Q1110 = a) — a PROPOSAL SURFACE, never a
    gate and never a verdict.

    The institutions review deferred rather than rejected the judgement axis and asked for it
    to be rewritten as something checkable: *does this feed publish dated official
    instruments?* That is answerable from the headlines this install already stored, and it
    does not require a model to hold opinions about which countries' institutions are real —
    which is the whole point, because a model calibrated on Western administrative norms
    under-admits small-language and global-South bodies while looking like a quality filter.

    THREE OUTCOMES, and the last two are kept apart on purpose: `observed`, `none_observed`
    (headlines were read and none carried the shape) and `no_evidence` (there were none to
    read). Collapsing them records "we could not tell" as "no", which is the shape the robots
    ruling already rejected and which this ruling exists to stop repeating.

    It writes nothing, decides nothing and gates nothing. Whether the observable ever becomes
    a splice gate is explicitly not this slice's to decide, so no caller is offered an
    `apply`. Read-only and local: no network. Must stay ABOVE `/{source_id}` — see the note
    on the overlay routes.
    """
    from src.catalog.official_instruments import (
        NO_EVIDENCE,
        OBSERVED,
        lexicon_coverage,
        observe_headlines,
    )
    from src.database.models import Article, Source
    from src.database.stand_in import not_a_stand_in_source

    rows: list[dict] = []
    tally = {OBSERVED: 0, "none_observed": 0, NO_EVIDENCE: 0}
    for source in db.query(Source).filter(not_a_stand_in_source()).order_by(Source.id.asc()).limit(limit).all():
        titles = [
            t for (t,) in db.query(Article.title)
            .filter(Article.source_id == source.id, Article.quarantined.isnot(True))
            .order_by(Article.id.desc())
            .limit(headlines_per_source)
        ]
        seen = observe_headlines(titles)
        tally[seen["outcome"]] = tally.get(seen["outcome"], 0) + 1
        rows.append({
            "source_id": source.id, "domain": source.domain,
            "language": source.language, **seen,
        })

    return {
        "sources": rows,
        "counts": {**tally, "examined": len(rows)},
        "headlines_per_source": headlines_per_source,
        "lexicon": lexicon_coverage(),
        "method": (
            "A headline counts when it names an instrument (decision, tender, regulation or "
            "statistics release) AND carries a date or reference number. The date half is "
            "script-independent and understands non-Gregorian calendars; the instrument half "
            "is a lexicon that is deliberately incomplete and publishes its own coverage."
        ),
        "caveat": (
            "This is an observation, not a verdict and not a gate. `none_observed` means the "
            "rule found no dated instrument in the headlines available — never that the "
            "source publishes none, and never a judgement about whether the body behind it "
            "is a real institution. Nothing here is applied to any source."
        ),
    }


@router.get("/country-domain-audit")
def country_domain_audit(
    limit: Annotated[int, Query(ge=1, le=5000)] = 1000,
    db: Session = Depends(get_db),
) -> dict:
    """Rows whose stored COUNTRY contradicts their own DOMAIN — PROPOSALS for review, never
    an automatic ccTLD rule (Q1115 = a).

    Institutions C7 found `cityofvancouver.us` carrying `country: ca`, and said in the same
    breath what the fix must not be: a naive ccTLD check is not the audit, because `.uk`
    against `gb` and `.eu` for European bodies are both legitimate. A rule that rewrote
    `country` from the ccTLD would fix the one row and break those two whole classes, with
    the damage invisible at the moment it ran.

    So nothing is applied and no `apply` exists. The payload carries what was NOT proposed
    and why, in as much detail as what was: a diagnostic that publishes only its hits cannot
    be checked for over-reach or for quietly examining almost nothing.

    Read-only and local — no network. Must stay ABOVE `/{source_id}`.
    """
    from src.catalog.country_domain_audit import audit_rows
    from src.database.models import Source
    from src.database.stand_in import not_a_stand_in_source

    rows = (
        db.query(Source.id, Source.domain, Source.country)
        .filter(not_a_stand_in_source())
        .order_by(Source.id.asc())
        .limit(limit)
        .all()
    )
    out = audit_rows((sid, dom, country) for sid, dom, country in rows)
    out["limit"] = limit
    return out


@router.post("/resolve-qid-names", response_model=dict)
def resolve_qid_names(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    db: Session = Depends(get_db),
) -> dict:
    """Resolve sources whose NAME is a bare Wikidata Q-id, at the polite rate (Q1116 = a).

    Institutions C8: 26 of 267 verified rows carry a bare Q-id where their name should be,
    so splicing them as they stand would put ``Q133293483`` in the catalogue. The ruling
    takes both halves — resolve the label, **or decline to admit the row** — and the second
    is not a fallback: an unresolved row is never admitted under its identifier and never
    under a guess.

    EGRESSES to ``www.wikidata.org`` at most once per 10 seconds (R8), under ONE consent for
    the whole batch, and REFUSES up front under airplane mode with a 409 that NAMES the kill
    switch — never a generic failure that would send an operator looking at Wikidata for
    their own setting (invariant #14e's corollary).

    It renames nothing on its own: the resolved labels come back for review beside the
    declines, because a name is an identity field and identity fields are evidence, not fact.
    A lookup Wikidata answered with a redirect to an address the client does not follow is refused, not followed, and
    comes back as its own decline reason (``redirect_refused``) with a count
    (``lookups_refused``) and the class name (``refusal``), never an address.
    A protected fetch mode with no usable proxy declines the row and the rest as ``transport_unavailable``: the lookup was never sent.
    """
    from src.catalog.qid_labels import (
        AirplaneRefusal,
        admit_or_decline,
        bare_qid_rows,
        resolve_labels,
    )
    from src.database.models import Source
    from src.ingest import kill_switch_active
    from src.ingest.fetch_verdict import NETWORK_REFUSED

    if kill_switch_active():
        # Named as the kill switch, before anything is built.
        raise HTTPException(
            status_code=409,
            detail=(
                f"{NETWORK_REFUSED}, so Wikidata labels cannot be "
                "resolved. Nothing was fetched and no row was declined for it."
            ),
        )

    rows = [(sid, name) for sid, name in db.query(Source.id, Source.name).all()]
    targets = bare_qid_rows(rows)[:limit]
    if not targets:
        return {
            "examined": len(rows), "bare_qid_rows": 0, "labels": {}, "declined": {},
            "note": "No source carries a bare Wikidata identifier as its name.",
        }

    def _fetch(url: str) -> dict:
        # The SAME guarded getter the other Wikidata caller uses (`wikidata_apply`): the
        # kill switch and the protected-mode proxy live inside it, and a per-URL isolation
        # token asks Tor for a separate circuit for each lookup. Separate circuits, not
        # unlinkable lookups: the User-Agent and the timing still tie them together (R656).
        from src.catalog.wikidata_apply import _default_getter

        return _default_getter(url).json()

    try:
        out = resolve_labels([q for _rid, q in targets], fetch=_fetch)
    except AirplaneRefusal as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc

    applied = admit_or_decline(targets, out["labels"], out["declined"])
    return {
        "examined": len(rows),
        "bare_qid_rows": len(targets),
        **out,
        "proposed_names": [a for a in applied["admitted"] if a["renamed_from"]],
        "declined_rows": applied["declined"],
        "applied": False,
        "note": (
            "Nothing was renamed. A name is an identity field and identity fields are "
            "evidence, not fact, so the resolved labels are returned for review."
        ),
    }


@router.get("/{source_id}/provenance", response_model=dict)
@limiter.limit("100/hour")
def get_source_provenance(request: Request, source_id: int, db: Session = Depends(get_db)):
    """Discovery provenance for one source: the channel it entered through (a
    promoted candidate / catalog via:* tag / the cited auto-integration channel /
    external-source registry) plus, when discovered via citation, the FIRST citing
    article and its source (recomputed from article_links every call)."""
    from src.discovery.source_trail import source_provenance

    result = source_provenance(db, source_id)
    if not result.get("found"):
        raise HTTPException(status_code=404, detail=f"Source with ID {source_id} not found")
    return result


@router.get("/{source_id}/citation-tally", response_model=dict)
@limiter.limit("100/hour")
def get_source_citation_tally(request: Request, source_id: int, db: Session = Depends(get_db)):
    """Qualified-citations tally for one source's own articles: how many distinct
    cited domains are qualified / disqualified / pending, vs never entering the
    qualification funnel (commerce/social/infrastructure, tallied separately).
    Each class is a domain LIST -- the clickable drill, both directions -- with a
    caveat: descriptive only, never guilt-by-citation or an endorsement."""
    from src.discovery.source_trail import source_citation_tally

    result = source_citation_tally(db, source_id)
    if not result.get("found"):
        raise HTTPException(status_code=404, detail=f"Source with ID {source_id} not found")
    return result


@router.get("/preflight/log", response_model=dict)
@limiter.limit("100/hour")
async def source_preflight_log(request: Request, limit: int = Query(200, ge=1, le=1000)):
    """Latest preflight verdict per domain (newest first), from the JSONL log."""
    from src.monitoring.preflight import recent_results

    rows = recent_results(limit=limit)
    return {"count": len(rows), "results": rows}


# ==================== BULK QUALIFICATION (2026-07-23 field-feedback S1.2) ====================
# The steady-state ride-along qualifies 5 candidates per online collection pass — far too
# slow to drain a Wikidata-discovery-scale backlog (measured: 90+ days for 42.6k-66.7k
# candidates). This is the manual, task-manager-visible background job that runs the SAME
# qualification.run_qualification_pass in batches until the backlog is drained or the run
# is stopped/paused (airplane / memory guard / cancel). See src/catalog/qualify_job.py.

from src.catalog.countries import country_query_forms
from src.database.source_lookup import source_for_domain
from src.jobs.background import BackgroundJob, register_job


def _bulk_qualification_worker(ctx, *, batch_size=None):
    from src.catalog.qualify_job import run_bulk_qualification
    from src.config.power_profiles import qualification_batch_size

    # 2026-07-24 throughput brief C5: an explicit batch_size (from the caller/endpoint)
    # always wins; omitting it resolves to the active power profile (Optimized == the
    # prior hard-coded 20, byte-identical) so a capable box can digest more per batch.
    resolved = batch_size if batch_size is not None else qualification_batch_size()
    try:
        return run_bulk_qualification(ctx, batch_size=resolved)
    finally:
        # Row 1114: the run's working set is freed by now, however it ended; give the pages back.
        try:
            from src.scheduler.hygiene import release_after_burst

            release_after_burst("a bulk qualification run")
        except Exception:  # noqa: BLE001 - the trim (and its import) never replaces this work's outcome
            pass


_BULK_QUALIFICATION_JOB = register_job(
    BackgroundJob(
        "qualify-sources-bulk",
        "Qualifying candidate sources (bulk)",
        _bulk_qualification_worker,
        is_writer=True,
        cancellable=True,  # the worker checks ctx.stopping between batches
    )
)


@router.post("/qualify-bulk", response_model=dict)
@limiter.limit("20/hour")
async def qualify_sources_bulk(
    request: Request,
    batch_size: int | None = Query(
        None, ge=1, le=200,
        description="candidates judged per internal batch (default: hardware-aware, "
        "per the active power profile)",
    ),
):
    """Drain the source-qualification backlog as a BACKGROUND JOB — the manual
    catch-up for the steady-state ride-along (5 candidates per online collection
    pass), which cannot honestly clear a Wikidata-discovery-scale backlog in
    reasonable time. Runs the SAME trial-fetch + judge machinery, batch after
    batch, through the guarded transport (airplane mode refuses up front; a
    completed batch's trial fetches still ride the standing online-consent
    envelope, exactly like the steady-state ride-along). Cancellable from the
    task manager; pauses honestly (never silently) under airplane mode or the
    memory guard, and stops honestly after a run of batches that judge nothing.
    No score anywhere — every candidate ends up qualified, disqualified, or
    left unqualified for a later retry.

    ``batch_size`` omitted resolves to the active power profile (2026-07-24
    throughput brief C5) — a capable box digests more candidates per batch;
    Optimized stays byte-identical to the prior fixed default of 20. An
    explicit value always wins over the profile."""
    from src.config.power_profiles import qualification_batch_size
    from src.ingest import kill_switch_active
    from src.ingest.fetch_verdict import NETWORK_REFUSED

    if kill_switch_active():
        raise HTTPException(status_code=409, detail=NETWORK_REFUSED)
    resolved = batch_size if batch_size is not None else qualification_batch_size()
    try:
        return {"started": True, "job": _BULK_QUALIFICATION_JOB.start(batch_size=resolved)}
    except RuntimeError:
        return {"started": False, "job": _BULK_QUALIFICATION_JOB.status()}


@router.get("/qualify-bulk/status", response_model=dict)
@limiter.limit("200/hour")
def qualify_sources_bulk_status(request: Request, db: Session = Depends(get_db)):
    """Live status of the bulk qualification job + a fresh backlog estimate (so the
    panel can show remaining work even while the job is idle) + the memory floor's
    verdict, because below it every qualification pass declines (FD03 = a, recorded
    2026-09-24: the floor stays, and the Sources surface SAYS it declines, with the
    switch that lifts it -- 82,805 candidates waited on one field machine with
    nothing on screen saying why)."""
    from src.catalog.qualification import cohort_plan
    from src.catalog.qualify_job import initial_backlog_estimate
    from src.config.machine_floor import machine_floor

    floor = machine_floor()
    plan = cohort_plan(db)
    return {
        **_BULK_QUALIFICATION_JOB.status(),
        "backlog": initial_backlog_estimate(db),
        # FD03 b (2026-09-29): what a pass will judge against HERE. The floor below still
        # reports the machine; `cohort.mode` is what decides whether anything is judged --
        # `sample` below the floor, `declined` only when even the sample does not fit.
        "cohort": {k: plan.get(k) for k in ("mode", "sample_articles", "sample_need_mb",
                                            "available_mb")},
        # `reason_i18n` / `reason_vars` carry the reason as its keyed frame, so the panel
        # writes it in the UI language instead of an English parenthesis (re-walk S-5).
        "floor": {k: floor.get(k) for k in ("declines", "below", "overridden", "reason",
                                             "reason_i18n", "reason_vars",
                                             "available_mb", "total_mb", "override_env")},
    }


@router.post("/qualify-bulk/cancel", response_model=dict)
@limiter.limit("20/hour")
async def qualify_sources_bulk_cancel(request: Request):
    """Ask the bulk qualification job to stop at the next batch boundary (progress
    is saved in each source's status — starting it again resumes). Also reachable
    via the task manager's cancel."""
    _BULK_QUALIFICATION_JOB.cancel()
    return _BULK_QUALIFICATION_JOB.status()


# ==================== SOURCE ENDPOINTS ====================


@router.get("/", response_model=list[dict])
@limiter.limit("100/hour")
def list_sources(
    request: Request,
    enabled: bool | None = None,
    priority: int | None = None,
    tags: str | None = None,
    tag_mode: str = "any",
    languages: str | None = None,
    countries: str | None = None,
    types: str | None = None,
    q: str | None = None,
    group_id: int | None = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = 0,
    db: Session = Depends(get_db),
):
    """
    List all sources with optional filters.

    Multi-select filters (field test 2026-06-22, #23): ``languages``/``countries``/
    ``types``/``tags`` are comma-separated. Semantics are EXPLICIT — WITHIN a filter
    the values are OR'd (French OR English), ACROSS filters they are AND'd (French/
    English AND tagged news). ``tag_mode`` toggles tags between ``any`` (OR, default)
    and ``all`` (AND — a source must carry every selected tag). ``q`` is a free-text
    substring over name/domain. Filtering happens in SQL BEFORE pagination (so a filter
    spans the whole catalogue, not just the first page).

    Parameters:
    - enabled: Filter by enabled status
    - priority: Filter by priority level
    - tags / tag_mode: tags (comma-separated) with any|all combination
    - languages / countries / types: comma-separated, OR within each
    - q: free-text name/domain substring
    - group_id: Filter by group ID
    - limit / offset: pagination
    """
    logger.info(
        "List sources: enabled=%s tags=%s langs=%s countries=%s types=%s q=%s",
        enabled, text_said(tags), text_said(languages), text_said(countries), text_said(types), text_said(q),
    )

    from sqlalchemy import and_, or_

    from src.database.models import Article, Source

    def _vals(raw: str | None) -> list[str]:
        return [v.strip() for v in (raw or "").split(",") if v.strip()]

    with SourceManager(session=db) as manager:
        if group_id:
            # Legacy group filter keeps its existing path (in-memory, group sizes are small).
            sources = manager.get_sources_by_group(group_id)
            if enabled is not None:
                sources = [s for s in sources if s.enabled == enabled]
            if priority is not None:
                sources = [s for s in sources if s.priority == priority]
        else:
            from src.database.stand_in import not_a_stand_in_source

            query = db.query(Source).filter(not_a_stand_in_source())  # a repair's stand-in source is never listed
            if enabled is not None:
                query = query.filter(Source.enabled.is_(enabled))
            if priority is not None:
                query = query.filter(Source.priority == priority)
            langs, ctrys, tps = _vals(languages), _vals(countries), _vals(types)
            if langs:
                query = query.filter(Source.language.in_(langs))          # OR within
            if ctrys:
                # Q301 step 1: the parameter accepts BOTH forms. `country_query_forms`
                # WIDENS -- it adds the alpha-3 and the alpha-2 beside whatever was
                # typed and never replaces it, so a filter that worked yesterday works
                # today and `FRA` now matches a column holding `fr`. The naive repair
                # (normalise the needle) is the recorded one-sided-normalisation
                # defect: it would make `uk` stop matching a column full of `uk`.
                _forms = sorted({f for c in ctrys for f in country_query_forms(c)})
                query = query.filter(Source.country.in_(_forms))          # OR within
            if tps:
                query = query.filter(Source.source_type.in_(tps))         # OR within
            tag_list = _vals(tags)
            if tag_list:
                conds = [Source.tags.ilike(f"%{t}%") for t in tag_list]
                query = query.filter(and_(*conds) if tag_mode == "all" else or_(*conds))
            if q:
                like = f"%{q.strip()}%"
                query = query.filter(or_(Source.name.ilike(like), Source.domain.ilike(like)))
            query = query.order_by(Source.priority.asc(), Source.id.asc())
            sources = query.offset(offset).limit(limit).all()

        # article_count via the maintained counter (source_io.py's already-shipped pattern,
        # migration d2f8a9df7168) — never len(s.articles), which forces SQLAlchemy to load
        # every Article row (including the encrypted content/compressed_content columns) just
        # to count them. Batched live COUNT(*) fallback for any row whose counter is still
        # NULL (never reconciled) — ONE grouped query for the whole page, never one per source.
        null_ids = [s.id for s in sources if s.article_count is None]
        live: dict = {}
        if null_ids:
            for sid, cnt in (
                db.query(Article.source_id, func.count(Article.id))
                .filter(Article.source_id.in_(null_ids))
                .group_by(Article.source_id)
                .all()
            ):
                live[sid] = cnt

        from src.database.segment_delete import pending_deletions

        pending = pending_deletions(db)  # R826 stage 4b: a source whose delete is pending has no count to show (R775)

        def _count(s) -> int | None:
            if int(s.id) in pending:
                return None
            return int(s.article_count) if s.article_count is not None else int(live.get(s.id, 0))

        # Row 793: the page's group names and metadata flags in ONE query each, the batched shape of the count above.
        # ``Source.groups`` is ``lazy="dynamic"`` and ``Source.source_metadata`` loads lazily, so reading them per row
        # cost two round trips for every source returned (a page of 1,000 made about 2,000 extra queries). Names are
        # ordered by group id, which the per-row read did not promise; ids go in slices so no statement carries more
        # than 500 parameters.
        from src.database.models import SourceGroup, SourceMetadata, source_group_association

        page_ids = [s.id for s in sources]
        group_names: dict = {}
        with_metadata: set = set()
        for at in range(0, len(page_ids), 500):
            ids = page_ids[at : at + 500]
            for sid, gname in (
                db.query(source_group_association.c.source_id, SourceGroup.name)
                .join(SourceGroup, SourceGroup.id == source_group_association.c.group_id)
                .filter(source_group_association.c.source_id.in_(ids))
                .order_by(source_group_association.c.source_id, SourceGroup.id)
                .all()
            ):
                group_names.setdefault(sid, []).append(gname)
            with_metadata.update(
                sid for (sid,) in db.query(SourceMetadata.source_id).filter(SourceMetadata.source_id.in_(ids)).all()
            )

        _now = datetime.now(UTC)

        def _basis(s) -> str:
            # Honesty envelope, same vocabulary as source_io.py's list_catalog_sources:
            # "live" = counted now (NULL counter); "exact" = maintained + fresh (reconciled
            # within 24h); "estimated" = maintained but stale (never presented as exact);
            # "not_read" = a delete is pending (stage 4b), the count is not shown.
            if int(s.id) in pending:
                return "not_read"
            if s.article_count is None:
                return "live"
            ra = s.counter_reconciled_at
            if ra is None:
                return "estimated"
            aware = ra if ra.tzinfo is not None else ra.replace(tzinfo=UTC)
            return "exact" if (_now - aware) < timedelta(hours=24) else "estimated"

        # Format results
        results = [
            {
                "id": s.id,
                "name": s.name,
                "domain": s.domain,
                "rss_url": _shown(s.rss_url),
                "rate_limit_ms": s.rate_limit_ms,
                "enabled": s.enabled,
                "priority": s.priority,
                "tags": [t.strip() for t in (s.tags or "").split(",") if t.strip()],
                "article_count": _count(s),
                "count_basis": _basis(s),  # exact (fresh) | estimated (stale) | live (NULL) | not_read (delete pending)
                "groups": group_names.get(s.id, []),
                "has_metadata": s.id in with_metadata,
                # Geo/type metadata — powers the batch-ingest source picker's filters.
                "language": s.language,
                "country": s.country,
                "region": s.region,
                "source_type": s.source_type,
            }
            for s in sources
        ]

        return results


@router.get("/facets", response_model=dict)
@limiter.limit("120/hour")
def source_facets(
    request: Request,
    enabled_only: bool = False,
    db: Session = Depends(get_db),
):
    """Distinct catalog values (with real counts) for the Sources multi-select filters
    (field test 2026-06-22, #23): languages · countries · types · tags. ONE column-
    projected query over the small (~3.2k-row) sources table — never the N+1 article/
    group loads list_sources does — so it is cheap on the encrypted store. Counts only,
    no score. `enabled_only` restricts to the active set (the default shows everything so
    a user can find a disabled source to enable)."""
    from src.database.models import Source
    from src.database.stand_in import not_a_stand_in_source

    q = db.query(Source.language, Source.country, Source.source_type, Source.tags).filter(not_a_stand_in_source())
    if enabled_only:
        q = q.filter(Source.enabled.is_(True))
    lang_n: dict[str, int] = {}
    country_n: dict[str, int] = {}
    type_n: dict[str, int] = {}
    tag_n: dict[str, int] = {}
    for language, country, source_type, tags in q:
        if language:
            lang_n[language] = lang_n.get(language, 0) + 1
        if country:
            country_n[country] = country_n.get(country, 0) + 1
        if source_type:
            type_n[source_type] = type_n.get(source_type, 0) + 1
        for t in (tags or "").split(","):
            t = t.strip()
            if t:
                tag_n[t] = tag_n.get(t, 0) + 1

    def _facet(counts: dict[str, int]) -> list[dict]:
        # Most-common first, then alphabetical — a stable, honest ordering (no score).
        return [{"key": k, "n": n} for k, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]

    return {
        "languages": _facet(lang_n),
        "countries": _facet(country_n),
        "types": _facet(type_n),
        "tags": _facet(tag_n),
        "enabled_only": enabled_only,
    }


# ``{source_id:int}``, not ``{source_id}``, on all three routes of the bare id path (get, put, delete): a bare parameter matches ANY one
# segment, so the literal paths declared further down (``/export``, ``/stats``, ``/search``) were shadowed by it for as long as it was declared
# above them, and answered 422 to every call. A path converter that only matches digits cannot shadow a literal, whatever the declaration
# order, and a segment that is no id is never taken for one: on a name that is no route at all it answers 404 for every method, and on the
# literal names (``/export``, ``/stats``, ``/search``) a method the literal does not declare answers 405, as any route does for a method it lacks.
@router.get("/{source_id:int}", response_model=dict)
@limiter.limit("100/hour")
def get_source(request: Request, source_id: int, db: Session = Depends(get_db)):
    """
    Get a specific source by ID.
    """
    logger.info(f"Get source request: source_id={source_id}")

    from src.database.models import Article

    with SourceManager(session=db) as manager:
        source = manager.get_source_by_id(source_id)
        if not source:
            raise HTTPException(status_code=404, detail=f"Source with ID {source_id} not found")

        # Get groups for this source
        groups = manager.get_source_groups(source_id)

        # Get metadata
        metadata = manager.get_metadata(source_id)

        # article_count via the maintained counter (source_io.py's already-shipped pattern,
        # migration d2f8a9df7168) — never len(source.articles), which forces a full load
        # (and, on this SQLCipher-encrypted store, a real decrypt) of every Article row's
        # content just to count them. A single-row live COUNT(*) fallback covers a source
        # whose counter is still NULL (never reconciled) — this endpoint handles one source
        # at a time, so there's no batching concern here, unlike list_sources.
        article_count: int | None
        if source.article_count is not None:
            article_count = int(source.article_count)
            count_basis = "estimated"
            ra = source.counter_reconciled_at
            if ra is not None:
                aware = ra if ra.tzinfo is not None else ra.replace(tzinfo=UTC)
                if (datetime.now(UTC) - aware) < timedelta(hours=24):
                    count_basis = "exact"
        else:
            article_count = int(
                db.query(func.count(Article.id)).filter(Article.source_id == source.id).scalar() or 0
            )
            count_basis = "live"
        from src.database.segment_delete import pending_deletions

        if int(source.id) in pending_deletions(db):  # R826 stage 4b: a delete is pending, so no count is shown (R775)
            article_count, count_basis = None, "not_read"

        result = {
            "id": source.id,
            "name": source.name,
            "domain": source.domain,
            "rss_url": _shown(source.rss_url),
            "rate_limit_ms": source.rate_limit_ms,
            "enabled": source.enabled,
            "priority": source.priority,
            "tags": [t.strip() for t in (source.tags or "").split(",") if t.strip()],
            "article_count": article_count,
            "count_basis": count_basis,  # exact (fresh) | estimated (stale) | live (NULL)
            "groups": [
                {"id": g.id, "name": g.name, "color": g.color, "description": g.description}
                for g in groups
            ],
            "metadata": {
                "language": metadata.language if metadata else None,
                "country": metadata.country if metadata else None,
                "region": metadata.region if metadata else None,
                "city": metadata.city if metadata else None,
                "timezone": metadata.timezone if metadata else None,
                "robots_allowed": metadata.robots_allowed if metadata else True,
                "crawl_delay": metadata.crawl_delay if metadata else None,
                "robots_txt_url": metadata.robots_txt_url if metadata else None,
                "sitemap_url": metadata.sitemap_url if metadata else None,
                "favicon_url": metadata.favicon_url if metadata else None,
                "logo_url": metadata.logo_url if metadata else None,
                "contact_email": metadata.contact_email if metadata else None,
                "social_twitter": metadata.social_twitter if metadata else None,
                "social_facebook": metadata.social_facebook if metadata else None,
                "social_linkedin": metadata.social_linkedin if metadata else None,
                "alexa_rank": metadata.alexa_rank if metadata else None,
                "notes": metadata.notes if metadata else None,
            },
        }

        return result


@router.get("/{source_id}/observed-ips", response_model=dict)
@limiter.limit("100/hour")
def get_source_observed_ips(request: Request, source_id: int, db: Session = Depends(get_db)):
    """Per-source aggregated view of the already-captured server IPs (SOURCE IPs
    ruling, 2026-07-20, ask 2): distinct observed IPs + first/last seen + each IP's
    geolocated country. An aggregation over the existing ``Article.server_ip`` /
    ``ip_observed_at`` columns -- no new capture. A source legitimately carries
    MULTIPLE IPs over time (CDN edges, rotation); the caveat travels with the data.
    """
    from src.analytics.queries import source_observed_ips

    with SourceManager(session=db) as manager:
        source = manager.get_source_by_id(source_id)
        if not source:
            raise HTTPException(status_code=404, detail=f"Source with ID {source_id} not found")

    return source_observed_ips(db, source_id)


@router.post("/", response_model=dict)
@limiter.limit("50/hour")
def create_source(request: Request, source_data: dict, db: Session = Depends(get_db)):
    """
    Create a new source.
    """
    logger.info(f"Create source request: {body_said(source_data)}")

    required_fields = ["name", "domain"]
    for field in required_fields:
        if field not in source_data:
            raise HTTPException(status_code=400, detail=f"Missing required field: {field}")
        # Reject blank/whitespace-only values, which would otherwise create a junk
        # source (e.g. an empty domain). Keep the existing 400 status for consistency.
        if not isinstance(source_data[field], str) or not source_data[field].strip():
            raise HTTPException(
                status_code=400, detail=f"Field '{field}' must be a non-empty string"
            )

    with SourceManager(session=db) as manager:
        source = manager.create_source(
            name=source_data["name"],
            domain=source_data["domain"],
            rss_url=_to_store(source_data.get("rss_url"), None),  # a new row has no login to keep: a sent ***@ is dropped (R637)
            rate_limit_ms=source_data.get("rate_limit_ms", 2000),
            enabled=source_data.get("enabled", True),
            priority=source_data.get("priority", 2),
            tags=source_data.get("tags", ""),
        )

        return {
            "id": source.id,
            "name": source.name,
            "domain": source.domain,
            "message": "Source created successfully",
        }


# Fixed allowlist of fields a PUT body may set on a source, each with its expected
# type -- mass-assignment fix (audit P2). `id` is deliberately absent: it must never
# be settable through this route, regardless of what the request body contains.
# Mirrors the fields create_source (above) already accepts explicitly by name rather
# than forwarding the raw dict. A field not in this set is silently dropped rather
# than rejected (lower-risk default: it can't reject a legitimate client sending an
# extra field it doesn't need) -- consistent with create_source's own handling of
# fields beyond its required_fields, and with the Pydantic-model PATCH precedent in
# src/api/watches.py (extras ignored by default).
_SOURCE_UPDATE_FIELD_TYPES: dict[str, type | tuple[type, ...]] = {
    "name": str,
    "domain": str,
    "rss_url": (str, type(None)),
    "rate_limit_ms": int,
    "enabled": bool,
    "priority": int,
    "tags": str,
}


@router.put("/{source_id:int}", response_model=dict)
@limiter.limit("50/hour")
def update_source(
    request: Request, source_id: int, source_data: dict, db: Session = Depends(get_db)
):
    """
    Update a source.

    Only the fixed allowlist in _SOURCE_UPDATE_FIELD_TYPES may be set -- a body
    field outside it (including "id") is dropped, never applied. A present
    allowlisted field with the wrong type is a clean 400, not the generic 500 a bad
    value used to surface as at commit() time.
    """
    logger.info(f"Update source request: source_id={source_id}, data={body_said(source_data)}")

    updates: dict[str, Any] = {}
    for field, expected_type in _SOURCE_UPDATE_FIELD_TYPES.items():
        if field not in source_data:
            continue
        value = source_data[field]
        # bool is a subclass of int in Python: without this, a stray True/False
        # would silently pass the `int` check for rate_limit_ms/priority.
        if expected_type is int and (isinstance(value, bool) or not isinstance(value, int)):
            raise HTTPException(status_code=400, detail=f"Field '{field}' must be an integer")
        if not isinstance(value, expected_type):
            type_name = (
                "string" if expected_type is str
                else "boolean" if expected_type is bool
                else "string or null"
            )
            raise HTTPException(status_code=400, detail=f"Field '{field}' must be a {type_name}")
        updates[field] = value

    with SourceManager(session=db) as manager:
        current = manager.get_source_by_id(source_id) if ("rss_url" in updates or "domain" in updates) else None
        if current is not None and "rss_url" in updates:
            # The form shows the stored URL masked (R637): sent back unchanged, it keeps the stored login, and the login never goes to another host.
            updates["rss_url"] = _to_store(updates["rss_url"], current.rss_url)
        from src.database.source_lookup import FEED_HELD, feed_held_by_another, url_held_by_another

        domain = updates.get("domain", current.domain) if current is not None else None
        url = updates.get("rss_url", current.rss_url) if current is not None else None
        moving = current if current is not None and (domain, url) != (current.domain, current.rss_url) else None
        if moving is not None and url_held_by_another(db, moving, domain, url) is not None:
            # The plain row of a pair edited to its twin's exact URL (the R628 reads, nit c): the twin keeps its own key, so the
            # unique index cannot see it. Refused before the write, in the words an add uses.
            raise HTTPException(status_code=409, detail=FEED_HELD.format(domain=domain))
        try:
            source = manager.update_source(source_id, **updates)
        except IntegrityError:
            # The unique (domain, feed) index refused the edit (independent S2: a new login on the kept row of a plain+login pair
            # derives the plain row's key). Answered as the twin refusal it is, in the add's words, never the driver's text, and
            # only when another row of the domain does store that feed, read back from the store rather than from the error.
            db.rollback()
            if moving is not None and feed_held_by_another(db, moving, domain, url) is not None:
                raise HTTPException(status_code=409, detail=FEED_HELD.format(domain=domain)) from None
            # Any other refusal goes on as the error it is. Its text names the UPDATE and not the values bound to it, the stored
            # address with its login among them: every engine the app builds hides them (the independent read's S1 on R637).
            raise
        if not source:
            raise HTTPException(status_code=404, detail=f"Source with ID {source_id} not found")

        return {
            "id": source.id,
            "name": source.name,
            "domain": source.domain,
            "message": "Source updated successfully",
        }


@router.delete("/{source_id:int}", response_model=dict)
@limiter.limit("20/hour")
def delete_source(
    request: Request,
    source_id: int,
    confirm: bool = Query(False, description="must be true: deleting a source deletes its articles"),
    db: Session = Depends(get_db),
):
    """
    Delete a source AND every article it collected (the relationship cascades).

    Refuses without ``confirm=true``, as every route that destroys collected data in bulk does
    (audit 0.5.0 follow-on to the gesture gate): a request that merely names the id never erases a corpus.
    """
    if not confirm:
        raise HTTPException(
            status_code=400,
            detail="confirm=true is required: deleting a source also deletes its stored articles.",
        )
    logger.info(f"Delete source request: source_id={source_id}")

    from src.database.segment_delete import SourceDeletePending, SourceDeleteRefused

    with SourceManager(session=db) as manager:
        try:
            success = manager.delete_source(source_id)
        except SourceDeleteRefused as e:
            # R826 stage 4b: nothing was changed anywhere. A code and the segment number, the words are the UI's (x12).
            raise HTTPException(
                status_code=409,
                detail={"code": "segment_unavailable", "seg_no": e.seg_no,
                        "message": f"Not deleted: segment {e.seg_no} is unavailable. Nothing was changed."},
            ) from None
        except SourceDeletePending as e:
            raise HTTPException(
                status_code=409,
                detail={"code": "deletion_pending", "seg_no": e.seg_no,
                        "message": "Deletion pending: it finishes when every segment can be read."},
            ) from None
        if not success:
            raise HTTPException(status_code=404, detail=f"Source with ID {source_id} not found")

        return {"message": f"Source {source_id} deleted successfully"}


@router.post("/{source_id:int}/deletion/dismiss", response_model=dict)
@limiter.limit("60/hour")
def dismiss_pending_deletion(request: Request, source_id: int, db: Session = Depends(get_db)):
    """R856 (2): set aside the prompt for a deletion this copy of the corpus did not start (another copy's, or one found in a
    file that was put back). Nothing is deleted and nothing comes back: the source is shown "partly deleted" with what
    remains, its articles stay out of search and every count, and only its Delete button finishes it."""
    from src.database.segment_delete import dismiss_pending

    if not dismiss_pending(db, source_id):
        raise HTTPException(
            status_code=409,
            detail={"code": "not_dismissable",
                    "message": "Nothing to dismiss: no deletion of this source waits for you."},
        )
    return {"dismissed": True, "source_id": source_id}


# ==================== BATCH SOURCE OPERATIONS ====================


@router.post("/batch/enable", response_model=dict)
@limiter.limit("50/hour")
def batch_enable_sources(
    request: Request, source_ids: list[int], db: Session = Depends(get_db)
):
    """
    Enable multiple sources.
    """
    logger.info(f"Batch enable sources: {source_ids}")

    with SourceManager(session=db) as manager:
        count = manager.enable_sources(source_ids)
        return {"message": f"Enabled {count} sources"}


@router.post("/batch/disable", response_model=dict)
@limiter.limit("50/hour")
def batch_disable_sources(
    request: Request, source_ids: list[int], db: Session = Depends(get_db)
):
    """
    Disable multiple sources.
    """
    logger.info(f"Batch disable sources: {source_ids}")

    with SourceManager(session=db) as manager:
        count = manager.disable_sources(source_ids)
        return {"message": f"Disabled {count} sources"}


@router.post("/batch/priority", response_model=dict)
@limiter.limit("50/hour")
def batch_set_priority(
    request: Request,
    source_ids: list[int],
    priority: int = Query(..., ge=1, le=3),
    db: Session = Depends(get_db),
):
    """
    Set priority for multiple sources.
    """
    logger.info(f"Batch set priority: {source_ids} to {priority}")

    with SourceManager(session=db) as manager:
        count = manager.set_source_priority(source_ids, priority)
        return {"message": f"Set priority {priority} for {count} sources"}


@router.post("/batch/rate-limit", response_model=dict)
@limiter.limit("50/hour")
def batch_set_rate_limit(
    request: Request,
    source_ids: list[int],
    rate_limit_ms: int = Query(..., ge=100, le=60000),
    db: Session = Depends(get_db),
):
    """
    Set rate limit for multiple sources.
    """
    logger.info(f"Batch set rate limit: {source_ids} to {rate_limit_ms}ms")

    with SourceManager(session=db) as manager:
        count = manager.set_source_rate_limit(source_ids, rate_limit_ms)
        return {"message": f"Set rate limit {rate_limit_ms}ms for {count} sources"}


@router.post("/batch/tags/add", response_model=dict)
@limiter.limit("50/hour")
def batch_add_tags(
    request: Request, source_ids: list[int], tags: list[str], db: Session = Depends(get_db)
):
    """
    Add tags to multiple sources.
    """
    logger.info(f"Batch add tags: {text_said(tags)} to {source_ids}")

    with SourceManager(session=db) as manager:
        count = manager.add_tags_to_sources(source_ids, tags)
        return {"message": f"Added tags {tags} to {count} sources"}


@router.post("/batch/tags/remove", response_model=dict)
@limiter.limit("50/hour")
def batch_remove_tags(
    request: Request, source_ids: list[int], tags: list[str], db: Session = Depends(get_db)
):
    """
    Remove tags from multiple sources.
    """
    logger.info(f"Batch remove tags: {text_said(tags)} from {source_ids}")

    with SourceManager(session=db) as manager:
        count = manager.remove_tags_from_sources(source_ids, tags)
        return {"message": f"Removed tags {tags} from {count} sources"}


# ==================== GROUP ENDPOINTS ====================


@router.get("/groups/", response_model=list[dict])
@limiter.limit("100/hour")
def list_groups(
    request: Request, tag_based: bool | None = None, db: Session = Depends(get_db)
):
    """
    List all source groups.
    """
    logger.info(f"List groups request: tag_based={tag_based}")

    from src.database.stand_in import not_a_stand_in_source

    with SourceManager(session=db) as manager:
        groups = manager.get_all_groups()

        if tag_based is not None:
            groups = [g for g in groups if g.is_tag_based == tag_based]

        results = [
            {
                "id": g.id,
                "name": g.name,
                "description": g.description,
                "color": g.color,
                "is_tag_based": g.is_tag_based,
                "tag_pattern": g.tag_pattern,
                "priority": g.priority,
                "rate_limit_ms": g.rate_limit_ms,
                "enabled": g.enabled,
                "source_count": g.sources.filter(not_a_stand_in_source()).count() if g.sources else 0,  # a stand-in source is no member
                "created_at": g.created_at.isoformat() if g.created_at else None,
                "updated_at": g.updated_at.isoformat() if g.updated_at else None,
            }
            for g in groups
        ]

        return results


@router.get("/groups/{group_id}", response_model=dict)
@limiter.limit("100/hour")
def get_group(request: Request, group_id: int, db: Session = Depends(get_db)):
    """
    Get a specific group by ID.
    """
    logger.info(f"Get group request: group_id={group_id}")

    from src.database.stand_in import not_a_stand_in_source

    with SourceManager(session=db) as manager:
        group = manager.get_group_by_id(group_id)
        if not group:
            raise HTTPException(status_code=404, detail=f"Group with ID {group_id} not found")

        sources = group.sources.filter(not_a_stand_in_source()).all() if group.sources else []

        result = {
            "id": group.id,
            "name": group.name,
            "description": group.description,
            "color": group.color,
            "is_tag_based": group.is_tag_based,
            "tag_pattern": group.tag_pattern,
            "priority": group.priority,
            "rate_limit_ms": group.rate_limit_ms,
            "enabled": group.enabled,
            "sources": [
                {
                    "id": s.id,
                    "name": s.name,
                    "domain": s.domain,
                    "rss_url": _shown(s.rss_url),
                    "enabled": s.enabled,
                    "priority": s.priority,
                    "tags": [t.strip() for t in (s.tags or "").split(",") if t.strip()],
                }
                for s in sources
            ],
            "source_count": len(sources),
            "created_at": group.created_at.isoformat() if group.created_at else None,
            "updated_at": group.updated_at.isoformat() if group.updated_at else None,
        }

        return result


@router.post("/groups/", response_model=dict)
@limiter.limit("50/hour")
def create_group(request: Request, group_data: dict, db: Session = Depends(get_db)):
    """
    Create a new source group.
    """
    logger.info(f"Create group request: {body_said(group_data)}")

    required_fields = ["name"]
    for field in required_fields:
        if field not in group_data:
            raise HTTPException(status_code=400, detail=f"Missing required field: {field}")

    with SourceManager(session=db) as manager:
        group = manager.create_group(
            name=group_data["name"],
            description=group_data.get("description", ""),
            color=group_data.get("color", "#666666"),
            is_tag_based=group_data.get("is_tag_based", False),
            tag_pattern=group_data.get("tag_pattern", ""),
            priority=group_data.get("priority", 2),
            rate_limit_ms=group_data.get("rate_limit_ms", 2000),
            enabled=group_data.get("enabled", True),
        )

        return {"id": group.id, "name": group.name, "message": "Group created successfully"}


@router.put("/groups/{group_id}", response_model=dict)
@limiter.limit("50/hour")
def update_group(
    request: Request, group_id: int, group_data: dict, db: Session = Depends(get_db)
):
    """
    Update a source group.
    """
    logger.info(f"Update group request: group_id={group_id}, data={body_said(group_data)}")

    with SourceManager(session=db) as manager:
        group = manager.update_group(group_id, **group_data)
        if not group:
            raise HTTPException(status_code=404, detail=f"Group with ID {group_id} not found")

        return {"id": group.id, "name": group.name, "message": "Group updated successfully"}


@router.delete("/groups/{group_id}", response_model=dict)
@limiter.limit("20/hour")
def delete_group(request: Request, group_id: int, db: Session = Depends(get_db)):
    """
    Delete a source group.
    """
    logger.info(f"Delete group request: group_id={group_id}")

    with SourceManager(session=db) as manager:
        success = manager.delete_group(group_id)
        if not success:
            raise HTTPException(status_code=404, detail=f"Group with ID {group_id} not found")

        return {"message": f"Group {group_id} deleted successfully"}


# ==================== GROUP-SOURCE ASSOCIATION ENDPOINTS ====================


@router.post("/groups/{group_id}/sources", response_model=dict)
@limiter.limit("50/hour")
def add_sources_to_group(
    request: Request, group_id: int, source_ids: list[int], db: Session = Depends(get_db)
):
    """
    Add sources to a group.
    """
    logger.info(f"Add sources to group: {source_ids} to group {group_id}")

    with SourceManager(session=db) as manager:
        count = manager.add_sources_to_group(group_id, source_ids)
        return {"message": f"Added {count} sources to group {group_id}"}


@router.delete("/groups/{group_id}/sources", response_model=dict)
@limiter.limit("50/hour")
def remove_sources_from_group(
    request: Request, group_id: int, source_ids: list[int], db: Session = Depends(get_db)
):
    """
    Remove sources from a group.
    """
    logger.info(f"Remove sources from group: {source_ids} from group {group_id}")

    with SourceManager(session=db) as manager:
        count = manager.remove_sources_from_group(group_id, source_ids)
        return {"message": f"Removed {count} sources from group {group_id}"}


@router.post("/{source_id}/groups", response_model=dict)
@limiter.limit("50/hour")
def add_source_to_groups(
    request: Request, source_id: int, group_ids: list[int], db: Session = Depends(get_db)
):
    """
    Add a source to multiple groups.
    """
    logger.info(f"Add source to groups: source {source_id} to groups {group_ids}")

    with SourceManager(session=db) as manager:
        if manager.get_source_by_id(source_id) is None:  # a repair's stand-in source is none
            raise HTTPException(status_code=404, detail=f"Source with ID {source_id} not found")
        count = manager.add_source_to_groups(source_id, group_ids)
        return {"message": f"Added source {source_id} to {count} groups"}


@router.delete("/{source_id}/groups", response_model=dict)
@limiter.limit("50/hour")
def remove_source_from_groups(
    request: Request, source_id: int, group_ids: list[int], db: Session = Depends(get_db)
):
    """
    Remove a source from multiple groups.
    """
    logger.info(f"Remove source from groups: source {source_id} from groups {group_ids}")

    with SourceManager(session=db) as manager:
        if manager.get_source_by_id(source_id) is None:  # a repair's stand-in source is none
            raise HTTPException(status_code=404, detail=f"Source with ID {source_id} not found")
        count = manager.remove_source_from_groups(source_id, group_ids)
        return {"message": f"Removed source {source_id} from {count} groups"}


# ==================== TAG-BASED GROUP ENDPOINTS ====================


@router.post("/groups/tag-based", response_model=dict)
@limiter.limit("50/hour")
def create_tag_based_group(
    request: Request, name: str, tag_pattern: str, db: Session = Depends(get_db)
):
    """
    Create a tag-based group.
    """
    logger.info(f"Create tag-based group: name {text_said(name)} with pattern {text_said(tag_pattern)}")

    with SourceManager(session=db) as manager:
        group = manager.create_tag_based_group(name, tag_pattern)
        return {
            "id": group.id,
            "name": group.name,
            "tag_pattern": group.tag_pattern,
            "message": "Tag-based group created successfully",
        }


@router.post("/groups/{group_id}/refresh", response_model=dict)
@limiter.limit("20/hour")
def refresh_tag_based_group(request: Request, group_id: int, db: Session = Depends(get_db)):
    """
    Refresh a tag-based group to update its source membership.
    """
    logger.info(f"Refresh tag-based group: {group_id}")

    with SourceManager(session=db) as manager:
        # First get the group to get its tag_pattern
        group = manager.get_group_by_id(group_id)
        if not group:
            raise HTTPException(status_code=404, detail=f"Group with ID {group_id} not found")

        # Update the tag-based group
        updated_group = manager.update_tag_based_group(
            group_id, group.tag_pattern if hasattr(group, "tag_pattern") else ""
        )
        if not updated_group:
            raise HTTPException(status_code=404, detail=f"Failed to refresh group {group_id}")

        return {"message": f"Refreshed tag-based group {group_id}"}


@router.post("/groups/refresh-all", response_model=dict)
@limiter.limit("10/hour")
def refresh_all_tag_based_groups(request: Request, db: Session = Depends(get_db)):
    """
    Refresh all tag-based groups.
    """
    logger.info("Refresh all tag-based groups")

    with SourceManager(session=db) as manager:
        count = manager.refresh_tag_based_groups()
        return {"message": f"Refreshed {count} tag-based groups"}


# ==================== METADATA ENDPOINTS ====================


@router.get("/{source_id}/metadata", response_model=dict)
@limiter.limit("100/hour")
def get_metadata(request: Request, source_id: int, db: Session = Depends(get_db)):
    """
    Get metadata for a source.
    """
    logger.info(f"Get metadata request: source_id={source_id}")

    with SourceManager(session=db) as manager:
        metadata = manager.get_metadata(source_id)
        if not metadata:
            raise HTTPException(
                status_code=404, detail=f"Metadata for source {source_id} not found"
            )

        return {
            "source_id": metadata.source_id,
            "language": metadata.language,
            "country": metadata.country,
            "region": metadata.region,
            "city": metadata.city,
            "timezone": metadata.timezone,
            "robots_txt_url": metadata.robots_txt_url,
            "robots_allowed": metadata.robots_allowed,
            "crawl_delay": metadata.crawl_delay,
            "sitemap_url": metadata.sitemap_url,
            "favicon_url": metadata.favicon_url,
            "logo_url": metadata.logo_url,
            "contact_email": metadata.contact_email,
            "social_twitter": metadata.social_twitter,
            "social_facebook": metadata.social_facebook,
            "social_linkedin": metadata.social_linkedin,
            "alexa_rank": metadata.alexa_rank,
            "last_checked": metadata.last_checked.isoformat() if metadata.last_checked else None,
            "notes": metadata.notes,
        }


@router.post("/{source_id}/metadata", response_model=dict)
@limiter.limit("50/hour")
def create_metadata(
    request: Request, source_id: int, metadata_data: dict, db: Session = Depends(get_db)
):
    """
    Create metadata for a source.
    """
    logger.info(f"Create metadata request: source_id={source_id}, data={body_said(metadata_data)}")

    with SourceManager(session=db) as manager:
        metadata = manager.create_metadata(source_id, **metadata_data)
        if metadata is None:
            raise HTTPException(status_code=404, detail=f"Source with ID {source_id} not found")
        return {"source_id": metadata.source_id, "message": "Metadata created successfully"}


@router.put("/{source_id}/metadata", response_model=dict)
@limiter.limit("50/hour")
def update_metadata(
    request: Request, source_id: int, metadata_data: dict, db: Session = Depends(get_db)
):
    """
    Update metadata for a source.
    """
    logger.info(f"Update metadata request: source_id={source_id}, data={body_said(metadata_data)}")

    with SourceManager(session=db) as manager:
        metadata = manager.update_metadata(source_id, **metadata_data)
        if not metadata:
            raise HTTPException(
                status_code=404, detail=f"Metadata for source {source_id} not found"
            )

        return {"source_id": metadata.source_id, "message": "Metadata updated successfully"}


@router.delete("/{source_id}/metadata", response_model=dict)
@limiter.limit("20/hour")
def delete_metadata(request: Request, source_id: int, db: Session = Depends(get_db)):
    """
    Delete metadata for a source.
    """
    logger.info(f"Delete metadata request: source_id={source_id}")

    with SourceManager(session=db) as manager:
        success = manager.delete_metadata(source_id)
        if not success:
            raise HTTPException(
                status_code=404, detail=f"Metadata for source {source_id} not found"
            )

        return {"message": f"Metadata for source {source_id} deleted successfully"}


# ==================== BATCH GROUP OPERATIONS ====================


@router.post("/groups/batch/enable", response_model=dict)
@limiter.limit("50/hour")
def batch_enable_groups(
    request: Request, group_ids: list[int], db: Session = Depends(get_db)
):
    """
    Enable all sources in multiple groups.
    """
    logger.info(f"Batch enable groups: {group_ids}")

    with SourceManager(session=db) as manager:
        count = manager.enable_groups(group_ids)
        return {"message": f"Enabled {count} sources in {len(group_ids)} groups"}


@router.post("/groups/batch/disable", response_model=dict)
@limiter.limit("50/hour")
def batch_disable_groups(
    request: Request, group_ids: list[int], db: Session = Depends(get_db)
):
    """
    Disable all sources in multiple groups.
    """
    logger.info(f"Batch disable groups: {group_ids}")

    with SourceManager(session=db) as manager:
        count = manager.disable_groups(group_ids)
        return {"message": f"Disabled {count} sources in {len(group_ids)} groups"}


@router.post("/groups/batch/priority", response_model=dict)
@limiter.limit("50/hour")
def batch_set_group_priority(
    request: Request,
    group_ids: list[int],
    priority: int = Query(..., ge=1, le=3),
    db: Session = Depends(get_db),
):
    """
    Set priority for all sources in multiple groups.
    """
    logger.info(f"Batch set group priority: {group_ids} to {priority}")

    with SourceManager(session=db) as manager:
        count = manager.set_group_priority(group_ids, priority)
        return {
            "message": f"Set priority {priority} for {count} sources in {len(group_ids)} groups"
        }


@router.post("/groups/batch/rate-limit", response_model=dict)
@limiter.limit("50/hour")
def batch_set_group_rate_limit(
    request: Request,
    group_ids: list[int],
    rate_limit_ms: int = Query(..., ge=100, le=60000),
    db: Session = Depends(get_db),
):
    """
    Set rate limit for all sources in multiple groups.
    """
    logger.info(f"Batch set group rate limit: {group_ids} to {rate_limit_ms}ms")

    with SourceManager(session=db) as manager:
        count = manager.set_group_rate_limit(group_ids, rate_limit_ms)
        return {
            "message": f"Set rate limit {rate_limit_ms}ms for {count} sources in {len(group_ids)} groups"
        }


# ==================== SOURCE DISCOVERY ENDPOINTS ====================


#: Said when DuckDuckGo's robots.txt refuses the search (SearchRefusedByRobots), by reason. The search page is a page, not a
#: published API, so robots.txt applies and fails closed (SECURITY.md, Transport); nothing works around it.
_DISCOVERY_ROBOTS = {
    "disallowed": (
        "DuckDuckGo's robots.txt does not allow its search page to be fetched, so nothing was searched. This app follows "
        "robots.txt and does not work around it, so topic discovery cannot run while that is so."
    ),
    "unavailable": (
        "DuckDuckGo's robots.txt could not be read, so nothing was searched: the app searches only when robots.txt can be "
        "read and allows it. After a failed read the app waits before asking again, so a search soon after this one is refused "
        "the same way."
    ),
}

_DISCOVERY_OFFLINE = (
    "The network kill switch (airplane mode) is engaged: nothing was asked, so this is not a finding that there is nothing to find. "
    "Turn the network on and run it again."
)
_DISCOVERY_MODE_CHANGED = (
    "The fetch mode was changed or the safety settings could not be read while this ran: the rest was not asked. Run it again."
)


@router.post("/discover/rss", response_model=dict)
@limiter.limit("20/hour")
def discover_rss_feeds(
    request: Request,
    source_ids: list[int] | None = None,
    timeout: int = 10,
    db: Session = Depends(get_db),
):
    """
    Discover RSS feeds for sources that don't have them.

    Parameters:
    - source_ids: Optional list of source IDs to check. If None, checks all sources without RSS URLs.
    - timeout: Request timeout in seconds
    """
    from src.ingest import fetch_mode_changed_since, kill_switch_active, kill_switch_epoch

    logger.info(f"Discover RSS feeds request: source_ids={source_ids}")

    with SourceManager(session=db) as manager:
        if kill_switch_active():
            # Airplane mode: nobody was asked, so no source "has no feed" (it used to answer 200 "0 sources" for sources it never
            # asked about). ``skipped_offline`` is present only when the kill switch caused it (R296/R313).
            not_asked = len(manager.rss_discovery_candidates(source_ids))
            return {
                "total_checked": 0,
                "with_rss_found": 0,
                "results": [],
                **({"skipped_offline": not_asked} if not_asked else {}),  # the verify_due_feeds idiom: only when non-zero
                "message": _DISCOVERY_OFFLINE,
            }
        epoch = kill_switch_epoch()
        results = manager.discover_rss_feeds(source_ids, timeout=timeout)

        # Count how many got RSS feeds
        with_rss = len([r for r in results if r.get("rss_url")])

        out: dict[str, Any] = {
            "total_checked": len(results),
            "with_rss_found": with_rss,
            "results": [_shown_found(r) for r in results],
            "message": f"Discovered RSS feeds for {with_rss} sources",
        }
        if kill_switch_active():
            # Engaged DURING the run (the Stop button): the sources after that point were refused, not found to have no feed.
            out["stopped_by_kill_switch"] = True
            out["message"] += f". {_DISCOVERY_OFFLINE}"
        elif fetch_mode_changed_since(epoch):
            out["fetch_mode_changed"] = True
            out["message"] += f". {_DISCOVERY_MODE_CHANGED}"
        return out


@router.post("/discover/topic", response_model=dict)
@limiter.limit("20/hour")
def discover_sources_by_topic(
    request: Request,
    topic: str,
    max_sources: int = 20,
    region: str = "wt-wt",
    db: Session = Depends(get_db),
):
    """
    Discover new sources for a specific topic.

    This is the ONE feature that contacts an external service (DuckDuckGo) —
    the topic query leaves the machine — and then each site the search returns
    (``discover_rss_feeds``: robots.txt, the page, the feed links it names and
    ``FEED_PROBE_PATHS``), all through the ethical fetcher (R761). Gated OFF by default behind
    Settings → Safety → "External topic discovery" (audit finding ETH-02 /
    roadmap RM-03); refuses honestly when disabled.

    Parameters:
    - topic: The topic to search for
    - max_sources: Maximum number of sources to return
    - region: Region code for localized results
    """
    from src.safety.settings import load_settings as load_safety_settings

    if not load_safety_settings().discovery_external_enabled:
        raise HTTPException(
            status_code=403,
            detail=(
                "External topic discovery is disabled (the default). It sends your "
                "topic query to DuckDuckGo, an external service, then visits each site "
                "the search returns to look for a feed. Enable it knowingly "
                "in Settings → Safety → External topic discovery."
            ),
        )

    from src.ingest import fetch_mode_changed_since, kill_switch_active, kill_switch_epoch

    logger.info(f"Discover sources by topic: {text_said(topic)}")

    if kill_switch_active():
        # The search was refused, not empty: the DuckDuckGo wrapper swallows the refusal into [] and this used to answer 200
        # "Discovered 0 sources". ``skipped_offline`` is present only when the kill switch caused it (R296/R313).
        return {
            "topic": topic,
            "max_sources": max_sources,
            "region": region,
            "sources": [],
            "count": 0,
            "skipped_offline": 1,
            "message": _DISCOVERY_OFFLINE,
        }

    from src.services.duckduckgo import SearchDisallowedByRobots, SearchRefusedByRobots

    with SourceManager(session=db) as manager:
        epoch = kill_switch_epoch()
        try:
            sources = manager.discover_sources_by_topic(topic, max_sources, region=region)
        except SearchRefusedByRobots as refused:
            # Refused, not empty: present only when robots.txt caused it, beside the reason, so it never reads as "0 found".
            # The reason is the CLASS's, read by isinstance: the exception's words are never served.
            reason = "disallowed" if isinstance(refused, SearchDisallowedByRobots) else "unavailable"
            return {
                "topic": topic,
                "max_sources": max_sources,
                "region": region,
                "sources": [],
                "count": 0,
                "refused_by_robots": reason,
                "message": _DISCOVERY_ROBOTS[reason],
            }

        out: dict[str, Any] = {
            "topic": topic,
            "max_sources": max_sources,
            "region": region,
            "sources": [_shown_found(r) for r in sources],
            "count": len(sources),
            "message": f"Discovered {len(sources)} sources for topic '{topic}'",
        }
        if kill_switch_active():
            out["stopped_by_kill_switch"] = True
            out["message"] += f". {_DISCOVERY_OFFLINE}"
        elif fetch_mode_changed_since(epoch):
            out["fetch_mode_changed"] = True
            out["message"] += f". {_DISCOVERY_MODE_CHANGED}"
        return out


@router.post("/discover/add", response_model=dict)
@limiter.limit("20/hour")
def add_discovered_sources(
    request: Request,
    sources: list[dict],
    group_name: str | None = None,
    db: Session = Depends(get_db),
):
    """
    Add discovered sources to the database.

    Parameters:
    - sources: List of discovered source dictionaries
    - group_name: Optional group name to add sources to
    """
    logger.info(f"Add discovered sources: {len(sources)} sources, group={text_said(group_name)}")

    # A discovery answer shows each URL masked (R637), and a discovered source is new or gains a feed it had none of: a sent ***@ is dropped.
    sources = [{**d, "rss_url": _to_store(d["rss_url"], None)} if isinstance(d, dict) and "rss_url" in d else d for d in sources]
    with SourceManager(session=db) as manager:
        created_sources = manager.add_discovered_sources(sources, group_name)

        return {
            "added": len(created_sources),
            "group_name": group_name,
            "sources": [
                {"id": s.id, "name": s.name, "domain": s.domain, "rss_url": _shown(s.rss_url)}
                for s in created_sources
            ],
            "message": f"Added {len(created_sources)} discovered sources",
        }


# ==================== IMPORT/EXPORT ENDPOINTS ====================


@router.post("/import", response_model=dict)
@limiter.limit("10/hour")
def import_sources(request: Request, db: Session = Depends(get_db)):
    """
    Import sources from YAML configuration.
    """
    logger.info("Import sources from YAML")

    # For now, use the existing sources.yml file. ``configs/`` is a SIBLING of the ``src`` package (the repo root in a checkout, site-packages in a
    # wheel: pyproject ships it as a top-level package), so the root is ``repo_root()`` (``src/paths.py``). The route used to climb four directories
    # from ``src/api/``, which lands ABOVE the repo root, and answered 500 (FileNotFoundError) on every install.
    yaml_path = repo_root() / "configs" / "sources.yml"

    with SourceManager(session=db) as manager:
        result = manager.import_sources_from_yaml(str(yaml_path))

        return {
            "added": result["added"],
            "updated": result["updated"],
            "skipped": result["skipped"],
            "message": f"Imported {result['added']} sources, updated {result['updated']}, skipped {result['skipped']}",
        }


@router.get("/export", response_model=dict)
@limiter.limit("10/hour")
def export_sources(
    request: Request, group_id: int | None = None, db: Session = Depends(get_db)
):
    """
    Export sources to YAML format.

    Parameters:
    - group_id: Optional group ID to export only sources from that group
    """
    logger.info(f"Export sources: group_id={group_id}")

    with SourceManager(session=db) as manager:
        # For now, return the data as JSON (YAML export would be a file download)
        if group_id:
            sources = manager.get_sources_by_group(group_id)
        else:
            sources = manager.get_all_sources()

        sources_data = [
            {
                "name": s.name,
                "domain": s.domain,
                "rss_url": s.rss_url,
                "rate_limit_ms": s.rate_limit_ms,
                "enabled": s.enabled,
                "priority": s.priority,
                "tags": [t.strip() for t in (s.tags or "").split(",") if t.strip()],
            }
            for s in sources
        ]

        return {
            "project_name": "OpenOmniscience",
            "description": "Global Intelligence Platform for Investigative Journalism",
            "version": "0.2.0",
            "date_created": datetime.now().isoformat(),
            "sources": sources_data,
            "count": len(sources_data),
        }


# ==================== STATISTICS ENDPOINTS ====================


@router.get("/stats", response_model=dict)
@limiter.limit("100/hour")
def get_source_statistics(request: Request, db: Session = Depends(get_db)):
    """
    Get statistics about sources, groups, and metadata.
    """
    logger.info("Get source statistics")

    with SourceManager(session=db) as manager:
        stats = manager.get_source_statistics()

        return {
            "sources": {
                "total": stats["total_sources"],
                "enabled": stats["enabled_sources"],
                "disabled": stats["disabled_sources"],
                "priority_distribution": stats["priority_counts"],
                "tag_counts": stats["tag_counts"],
                "with_rss": stats["with_rss"],
                "without_rss": stats["without_rss"],
            },
            "groups": {"total": stats["total_groups"], "tag_based": stats["tag_based_groups"]},
            "metadata": {
                "with_metadata": stats["with_metadata"],
                "with_country": stats["with_country"],
                "with_language": stats["with_language"],
            },
        }


# ==================== SEARCH AND DISCOVERY ENDPOINTS ====================


@router.get("/search", response_model=dict)
@limiter.limit("50/hour")
def search_sources(
    request: Request,
    query: str,
    limit: int = Query(20, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """
    Search for sources by name, domain, or tags.

    Parameters:
    - query: Search query (matches against name, domain, and tags)
    - limit: Maximum number of results (1 to 500)
    - offset: Offset for pagination (0 or more)

    ``total`` is every source the query matched; ``count`` is how many of them this page carries.
    """
    logger.info(f"Search sources: query={text_said(query)}")

    with SourceManager(session=db) as manager:
        # Search by name, domain, or tags
        query_lower = query.lower()

        # Get all sources and filter in memory (for simplicity)
        all_sources = manager.get_all_sources()

        matches = []
        for source in all_sources:
            if (
                query_lower in source.name.lower()
                or query_lower in source.domain.lower()
                or (source.tags and query_lower in source.tags.lower())
            ):
                matches.append(source)

        # Apply pagination; the total is what matched, never the page's own length
        results = matches[offset : offset + limit]

        formatted_results = [
            {
                "id": s.id,
                "name": s.name,
                "domain": s.domain,
                "rss_url": _shown(s.rss_url),
                "enabled": s.enabled,
                "priority": s.priority,
                "tags": [t.strip() for t in (s.tags or "").split(",") if t.strip()],
            }
            for s in results
        ]

        return {
            "query": query,
            "results": formatted_results,
            "count": len(formatted_results),
            "total": len(matches),
        }


# --------------------------------------------------------------------------- #
#  The qualification engine's own configuration surface
# --------------------------------------------------------------------------- #
#: A reader's name for each ``source_audit.CRITERIA`` id. Kept beside the payload that
#: declares them rather than in the audit module, whose ids are the engine's own; a
#: criterion added there without a name here fails loudly at the payload (KeyError) and
#: in tests/test_clickthrough_b14_fixes.py, never silently as a raw id on screen.
_CRITERION_LABELS: dict[str, str] = {
    "outlier_rate": "Keyword-statistics outliers",
    "pathology_rate": "Repeated page furniture",
    "link_density_rate": "Link-dense articles",
    "furniture_share": "Cross-source furniture keywords",
    "language_mismatch_rate": "Language mismatch",
    "short_article_rate": "Short articles",
}

#: Why a criterion that has no absolute floor has none. One sentence, one key.
_NO_FLOOR_NOTE = (
    "No absolute floor: nobody has measured what fraction of a source's "
    "articles being link-dense amounts to a broken scrape, so this "
    "criterion fires only from its own cohort's tail. Copying the other "
    "criterion's number here would be a threshold nobody measured."
)


def _floor_note_parts(criterion: dict, floor_status: dict) -> list[str]:
    """The floor note of one criterion as whole sentences, each a translation key.

    Empty for a criterion that cannot disqualify (it has no floor to explain).
    """
    if not criterion["extraction_failure"]:
        return []
    if criterion.get("abs_floor") is not None:
        return [floor_status["measured"], floor_status["kept_because"]]
    return [_NO_FLOOR_NOTE]


@router.get("/qualification/queue")
def qualification_queue_view(db: Session = Depends(get_db)) -> dict:
    """The qualification QUEUE (R94, 2026-09-29): new candidates first, then due re-checks,
    in the order the pass takes them. Read-only; counts and domains, never a score."""
    from src.catalog.backlog import discovery_gate, judging_pace
    from src.catalog.qualification import effective_qualification_budgets, qualification_queue
    from src.scheduler.settings import load_settings

    settings = load_settings()
    new_n, rech_n = effective_qualification_budgets(settings)
    per_pass = {"new": new_n, "rechecks": rech_n,
                "configured_new": int(settings.qualification_per_pass),
                "auto": bool(settings.qualification_budget_auto)}
    queue = qualification_queue(db, recheck_per_pass=per_pass["rechecks"])
    # R773 (2) and (4), row 249: whether world discovery is waiting for this line, by the same numbers the
    # ride-along reads, and how fast the line has actually been moving (measured, never assumed).
    gate = discovery_gate(db, bound=int(settings.world_discovery_backlog_bound),
                          country_bound=int(settings.world_discovery_country_backlog_bound))
    gate["ride_along_on"] = int(settings.world_discovery_per_pass) > 0
    return {
        **queue,
        "per_pass": per_pass,
        "discovery": gate,
        "pace": judging_pace(db, backlog=int(gate["backlog"])),
    }


@router.get("/qualification/config")
def qualification_config(db: Session = Depends(get_db)) -> dict:
    """Everything the Advanced -> Qualification panel needs, declared by the BACKEND.

    The panel renders this rather than restating the vocabulary in HTML. That is not a
    style preference: a criterion described in two places drifts, and then the UI explains
    a gate the engine no longer applies. So the criteria come from ``source_audit.CRITERIA``
    and the tunables from ``catalog.gates``, each carrying its own unit, impact and
    floor_reason.

    Read-only. Writing happens through ``PUT /api/scheduler/config`` (one settings path),
    so this endpoint cannot change a verdict or a setting by being called.
    """
    from src.analytics.source_audit import (
        _MIN_PATHOLOGY_ARTICLES,
        CRITERIA,
        MIN_SOURCE_ARTICLES,
        PATHOLOGY_ABS_FLOOR,
        SOURCE_COHORT_FLOOR,
        TAIL_P,
    )
    from src.analytics.source_audit import (
        PATHOLOGY_ABS_FLOOR_STATUS as FLOOR_STATUS,
    )
    from src.catalog.gates import (
        ARTICLE_GATE_TUNABLES,
        SOURCE_GATE_TUNABLES,
        tunable_payload,
    )
    from src.catalog.qualification import (
        QUALIFIED_RECHECK_MONTHS,
        STATUS_DISQUALIFIED,
        STATUS_QUALIFIED,
        STATUS_UNQUALIFIED,
    )
    from src.database.models import Source
    from src.scheduler.settings import load_settings, retired_settings_disclosures

    settings = load_settings()
    from src.catalog.qualification import effective_qualification_budgets

    eff_new, eff_rech = effective_qualification_budgets(settings)
    current = {
        "qualification_per_pass": settings.qualification_per_pass,
        "qualification_recheck_per_pass": settings.qualification_recheck_per_pass,
        "qualification_budget_auto": settings.qualification_budget_auto,
        "qualification_effective_per_pass": eff_new,
        "qualification_effective_recheck_per_pass": eff_rech,
        "world_discovery_backlog_bound": settings.world_discovery_backlog_bound,
        "world_discovery_country_backlog_bound": settings.world_discovery_country_backlog_bound,
        "min_source_articles": MIN_SOURCE_ARTICLES,
        "source_cohort_floor": SOURCE_COHORT_FLOOR,
        "tail_p": TAIL_P,
        "pathology_abs_floor": PATHOLOGY_ABS_FLOOR,
        "min_pathology_articles": _MIN_PATHOLOGY_ARTICLES,
    }

    # Q1114 = a (2026-09-15): `enabled AND qualified` is THE headline count, and every
    # OTHER predicate is LABELLED WHERE IT APPEARS. These are the other predicates, so
    # each one says what it counts -- a bare `qualified: 4812` beside a headline of 2600
    # reads as a contradiction rather than as two different questions.
    counts = {"qualified": 0, "disqualified": 0, "unqualified": 0, "enabled": 0}
    collecting = 0
    from src.database.stand_in import not_a_stand_in_source

    for status, enabled, n in (
        db.query(Source.status, Source.enabled, func.count())
        .filter(not_a_stand_in_source())  # a repair's stand-in source is not a source the user saved
        .group_by(Source.status, Source.enabled)
        .all()
    ):
        key = str(status or STATUS_UNQUALIFIED)
        if key in counts:
            counts[key] += int(n)
        if enabled:
            counts["enabled"] += int(n)
            if key == STATUS_QUALIFIED:
                collecting += int(n)
    # THE headline figure, computed here rather than left to a reader's subtraction: it is
    # the one predicate `select_sources` admits, and it is what every other number on this
    # panel is a different question about.
    counts["collecting"] = collecting
    counts_labels = {
        "collecting": (
            "enabled AND qualified — what collection actually reaches. This is the "
            "headline figure; every other count below answers a different question."
        ),
        "qualified": "qualified, whether or not enabled — a verdict, not a collection state",
        "disqualified": "judged and found wanting, whether or not enabled",
        "unqualified": "not yet judged, whether or not enabled",
        "enabled": (
            "enabled, whatever the verdict — includes sources awaiting a verdict, which "
            "collection does not reach"
        ),
    }

    return {
        "gates": [
            {
                "id": "article",
                "question": "Is this an article?",
                "verdict": "quarantined (reversible)",
                "note": (
                    "Screens each ITEM at ingest: a nav/index page, a consent wall or a "
                    "list of headlines is not an article. A quarantined article is kept "
                    "and excluded from search and analytics, never deleted."
                ),
                "tunables": tunable_payload(ARTICLE_GATE_TUNABLES, current),
            },
            {
                "id": "source",
                "question": "Is this source's extraction valid?",
                "verdict": "qualified / disqualified (categorical, never a score)",
                "note": (
                    "Judges a SOURCE on whether what we extract from it looks like "
                    "articles at all — never on editorial merit. Its inputs are "
                    "article-level measurements, so the first gate feeds this one: an "
                    "article the first gate quarantined is excluded from its source's "
                    "verdict."
                ),
                "tunables": tunable_payload(SOURCE_GATE_TUNABLES, current),
            },
        ],
        # Straight from source_audit.CRITERIA so the panel can never describe a criterion
        # the engine does not apply. `extraction_failure` marks the ones that can
        # disqualify -- a reader cannot tell that from the list otherwise. Since B6 there
        # are TWO, so each carries its own floor rather than the panel implying one shared
        # number.
        "criteria": [
            {
                "name": c["name"],
                # The criterion's NAME for a reader, beside its id. The panel printed the
                # id (`outlier_rate`) as the heading in every language (click-through B14,
                # Z5); each label is a key in all twelve locales.
                "label": _CRITERION_LABELS[c["name"]],
                "bad_direction": c["bad"],
                # R844: a corroborating-only criterion never disqualifies on its own, so it
                # is not marked as one that can; the panel says it corroborates instead.
                "can_disqualify": bool(c["extraction_failure"]) and not c.get("corroborates_only"),
                "corroborates_only": bool(c.get("corroborates_only")),
                "desc": c["desc"],
                # Per-criterion, and NULL is a real answer: `link_density_rate` has no
                # absolute floor because none has been measured for it.
                "absolute_floor": c.get("abs_floor"),
                "absolute_floor_note": (
                    " ".join(_floor_note_parts(c, FLOOR_STATUS)) or None
                ),
                # The same note as its SENTENCES, so the page translates each one: the
                # joined string is not a key and never could be, since it is two keys
                # welded together.
                "absolute_floor_note_parts": _floor_note_parts(c, FLOOR_STATUS),
            }
            for c in CRITERIA
        ],
        # Q1107 = a: the floor is KEPT and RECORDED AS UNREACHABLE, where an operator
        # looking at the number can see that it has never fired rather than reading it as a
        # live threshold.
        "pathology_floor_status": {
            **FLOOR_STATUS,
            "label": (
                "Kept as a rare-catastrophe detector. It has never fired in the field — "
                "every source the audit has called failing was flagged by its cohort, far "
                "below this number — so the measured criteria are what decide in practice."
            ),
        },
        "scope": {
            "scrape_app_provided_only": bool(settings.scrape_app_provided_only),
            "note": (
                "Collection reaches a source when it is ENABLED and QUALIFIED. Passing "
                "qualification now enables a source automatically, so admission and "
                "collection scope are one decision — see the admission audit, where "
                "every automatic admission can be undone."
            ),
            # Named rather than merely absent: an operator who used the retired hatch
            # needs to know it is gone and why, not to discover that collection narrowed.
            "retired": retired_settings_disclosures(),
        },
        "ladder": {
            "months": [1, 2, 4, 6],
            "note": (
                "A disqualified source is re-checked on a lengthening ladder, reset by a "
                "qualified verdict. The cap is what guarantees the re-check happens at all."
            ),
        },
        # The panel renders the backend's description rather than restating it in HTML,
        # so this block is what stops the UI explaining a gate the engine no longer
        # applies -- and until 2026-09-04 the engine applied no re-verification at all.
        "recheck": {
            "qualified_months": QUALIFIED_RECHECK_MONTHS,
            "per_pass": eff_rech,
            "note": (
                "A QUALIFIED verdict is re-checked on a flat clock, never the disqualified "
                "ladder's doubling. Re-checks draw on their OWN per-pass budget: while they "
                "shared one with new candidates, a backlog of unexamined sources spent it "
                "before a single re-check was reached. 0 turns re-verification off."
            ),
            "scope_note": (
                "A re-check judges a source on its whole stored history, so it sees a source "
                "that is broadly broken and NOT one that degraded recently against years of "
                "good articles. Its value is judging a source admitted on one or two articles "
                "against a cohort baseline that did not exist when it was admitted."
            ),
        },
        "counts": counts,
        # Q1114's "the other predicates are labelled where they appear", carried IN the
        # payload so a surface cannot render a count without its predicate being available
        # beside it. Keyed by the same keys as `counts`, so a renderer that adds a figure
        # and forgets the label has an obvious hole rather than a plausible number.
        "counts_labels": counts_labels,
        "statuses": [STATUS_QUALIFIED, STATUS_DISQUALIFIED, STATUS_UNQUALIFIED],
    }


# --------------------------------------------------------------------------- #
#  The admission audit trail (Q1101 = a, 2026-09-15) -- the safety valve
# --------------------------------------------------------------------------- #
@router.get("/admission/audit")
def admission_audit_view(
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    include_undone: Annotated[bool, Query()] = True,
    db: Session = Depends(get_db),
) -> dict:
    """Every automatic ``enabled`` flip this instance has made, newest first.

    Q1101 makes a ``qualified`` verdict admit a source for collection without anyone
    clicking anything. This is the surface that makes that decision visible and, through
    the sibling undo endpoint, reversible -- the ruling names the undo as the safety valve
    the flip rests on, so the two ship together or neither does.

    Read-only. Counts are taken over the whole table; ``limit`` bounds the LIST only.
    """
    from src.catalog.qualification import admission_audit

    return admission_audit(db, limit=limit, include_undone=include_undone)


@router.post("/admission/{event_id}/undo", response_model=dict)
def admission_undo(event_id: int, db: Session = Depends(get_db)) -> dict:
    """Reverse ONE automatic admission, restoring the source's prior enabled AND status.

    Local only -- no network, so no consent gate: this writes two columns of the operator's
    own database and reaches nothing outside it.
    """
    from src.catalog.qualification import AdmissionUndoRefused, undo_admission

    try:
        return undo_admission(db, event_id, now=datetime.now(UTC).replace(tzinfo=None))
    except AdmissionUndoRefused as exc:
        # 409, not 404: the event id is a real address and the refusal is about STATE
        # (already undone, or a source that has since been deleted). A 404 would send an
        # operator looking for a row that is sitting right there in the audit list.
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc
