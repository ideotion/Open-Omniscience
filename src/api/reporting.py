"""
Reporting API: export signed, tamper-evident evidence bundles.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from src.database.fts import SearchQueryError, search_ids
from src.database.models import Article
from src.database.outlet import FEEDS_NOT_OUTLETS
from src.database.session import get_db
from src.database.stand_in import not_a_stand_in_article
from src.monitoring.secret_scrub import http_detail
from src.reporting.evidence import (
    BUNDLE_VERSION,
    ITEM_FIELDS,
    build_signed_bundle,
    load_or_create_signing_key,
    signing_key_state,
    verify_bundle,
)
from src.reporting.methods import METHODS_SCHEMA, build_methods_markdown

router = APIRouter(prefix="/api/reports", tags=["reporting"])


class EvidenceRequest(BaseModel):
    article_ids: list[int] | None = None
    query: str | None = None
    case_name: str | None = None
    # S08-01 S2: the dossier of one Wikidata item. Its joined articles are the items and the
    # dossier itself rides in the manifest (src.reporting.dossier_evidence).
    dossier_qid: str | None = Field(default=None, max_length=24)
    lang: str | None = Field(default=None, pattern=r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})?$")


def _dossier(req, db):
    """The dossier selection for ``req.dossier_qid``, or None when the request names no dossier."""
    if not req.dossier_qid:
        return None
    if req.article_ids or req.query:
        raise HTTPException(status_code=400, detail="Provide a dossier_qid, or article_ids or a query, not both.")
    from src.reporting.dossier_evidence import dossier_selection

    sel = dossier_selection(db, req.dossier_qid.strip().upper(), req.lang or "en")
    if sel is None:
        raise HTTPException(status_code=400, detail="dossier_qid is not a Wikidata item id (Q followed by digits).")
    return sel


@router.post("/evidence")
def export_evidence(req: EvidenceRequest, db: Session = Depends(get_db)) -> dict:
    """Export a signed evidence bundle for selected articles.

    Selection is by explicit ``article_ids`` or by a Boolean ``query``. The
    returned bundle is independently verifiable (offline) with scripts/verify_evidence.py.
    """
    # A repair's stand-in article is a place-holder for a lost row, never evidence: it is left out of every selection, by id or by query.
    from src.analytics.split_gate import refuse_when_split

    refuse_when_split()  # R1046 (row 1090): covers every part of the library or is not made
    dossier = _dossier(req, db)
    if dossier is not None:
        # A dossier with no joined article is still a dossier (its Places, lane pages and map
        # objects are the record), so it is exported with zero items rather than refused.
        articles = (
            db.query(Article).filter(Article.id.in_(dossier.article_ids)).order_by(Article.id).all()
            if dossier.article_ids else []
        )
    elif req.article_ids:
        articles = (
            db.query(Article)
            .filter(Article.id.in_(req.article_ids), not_a_stand_in_article())
            .all()
        )
    elif req.query:
        try:
            ids = search_ids(db, req.query, exclude_quarantined=True)
        except SearchQueryError as exc:
            raise HTTPException(
                status_code=400, detail=http_detail(exc, "Invalid query: ")
            ) from exc
        articles = (
            db.query(Article).filter(Article.id.in_(ids or []), not_a_stand_in_article()).all()
        )
    else:
        raise HTTPException(status_code=400, detail="Provide article_ids or query.")

    if not articles and dossier is None:
        raise HTTPException(status_code=404, detail="No matching articles to export.")

    try:
        key = load_or_create_signing_key()
    except (ValueError, OSError) as exc:
        # a key file that is there but unusable: say so, instead of a bare 500 (the review
        # screen names this state before the person gets here)
        raise HTTPException(
            status_code=409, detail=http_detail(exc, "The evidence signing key cannot be used: ")
        ) from exc
    return build_signed_bundle(
        articles, key, case_name=req.case_name, dossier=dossier.block if dossier is not None else None
    )


@router.post("/evidence/plan")
def plan_evidence(req: EvidenceRequest, db: Session = Depends(get_db)) -> dict:
    """What an evidence bundle for this selection would hold, before it is written.

    The review screen's numbers and lists: how many articles, from how many sources, which
    fields each item carries (the text is NOT one of them: only its SHA-256), and which key
    will sign. READ-ONLY: it never creates the signing key (that happens at export), makes no
    network call and writes nothing, so looking costs nothing.
    """
    from src.analytics.split_gate import refuse_when_split

    refuse_when_split()  # R1046 (row 1090): covers every part of the library or is not made
    dossier = _dossier(req, db)
    ids = dossier.article_ids if dossier is not None else _selected_ids(req, db)
    n_articles, n_sources = (
        db.query(func.count(Article.id), func.count(func.distinct(Article.source_id)))
        .filter(Article.id.in_(ids), not_a_stand_in_article())
        .one()
    )
    if not n_articles and dossier is None:
        raise HTTPException(status_code=404, detail="No matching articles to export.")
    state, pub = signing_key_state()
    extra = {}
    if dossier is not None:
        from src.reporting.dossier_evidence import plan_summary

        extra["dossier"] = plan_summary(dossier)
    return {
        **extra,
        "bundle_version": BUNDLE_VERSION,
        "articles": int(n_articles),
        "sources": int(n_sources),
        "sources_note": FEEDS_NOT_OUTLETS,
        "item_fields": list(ITEM_FIELDS),
        "text_included": False,
        "signer": {"exists": state != "none", "state": state, "ed25519_pub": pub},
    }


class VerifyRequest(BaseModel):
    bundle: dict
    trusted_public_key: str | None = None


@router.post("/evidence/verify")
def verify_evidence(req: VerifyRequest) -> dict:
    """Verify a previously-exported bundle (convenience; verification needs no DB).

    Pass ``trusted_public_key`` (the signer's known key) to prove provenance, not
    just integrity -- otherwise a valid signature only proves "signed by some key".
    """
    try:
        ok, reason = verify_bundle(req.bundle, trusted_public_key=req.trusted_public_key)
    except (AttributeError, KeyError, TypeError, ValueError):
        # a JSON file of another shape (a manifest that is a string, items that are not
        # objects) is "not a bundle", never a bare 500
        return {"verified": False, "reason": "malformed bundle: not the shape this app exports"}
    return {"verified": ok, "reason": reason}


class MethodsRequest(BaseModel):
    article_ids: list[int] | None = None
    query: str | None = None
    case_name: str | None = None
    notes: str | None = None
    include_bundle: bool = False


def _selected_ids(req, db) -> list[int]:
    """The ids ``_select_articles`` would load, without loading the rows (counts need no text)."""
    if req.article_ids:
        return list(req.article_ids)
    if req.query:
        try:
            return list(search_ids(db, req.query, exclude_quarantined=True) or [])
        except SearchQueryError as exc:
            raise HTTPException(
                status_code=400, detail=http_detail(exc, "Invalid query: ")
            ) from exc
    raise HTTPException(status_code=400, detail="Provide article_ids or query.")


def _select_articles(req, db) -> list:
    """Shared selection: explicit ids, or a Boolean FTS query (same as evidence)."""
    if req.article_ids:
        return (
            db.query(Article)
            .filter(Article.id.in_(req.article_ids), not_a_stand_in_article())
            .all()
        )
    if req.query:
        try:
            ids = search_ids(db, req.query, exclude_quarantined=True)
        except SearchQueryError as exc:
            raise HTTPException(
                status_code=400, detail=http_detail(exc, "Invalid query: ")
            ) from exc
        return db.query(Article).filter(Article.id.in_(ids or []), not_a_stand_in_article()).all()
    raise HTTPException(status_code=400, detail="Provide article_ids or query.")


@router.post("/methods")
def export_methods(req: MethodsRequest, db: Session = Depends(get_db)) -> dict:
    """Export a Markdown methods appendix for a selection (0.0.9 WP1 / RM-07).

    Records the *how* -- verbatim query, app version, counts, per-article
    provenance -- as a document. Computes nothing new, concludes nothing.
    With ``include_bundle`` the response also carries the signed evidence
    bundle for the same selection, so one response holds document + proof.
    """
    from src.analytics.split_gate import refuse_when_split

    refuse_when_split()  # R1046 (row 1090): covers every part of the library or is not made
    from sqlalchemy import func

    articles = _select_articles(req, db)
    if not articles:
        raise HTTPException(status_code=404, detail="No matching articles.")

    corpus_total = (
        db.query(func.count(Article.id)).filter(not_a_stand_in_article()).scalar() or 0
    )  # a stand-in is no article of the corpus
    row = db.query(func.min(Article.published_at), func.max(Article.published_at)).first()
    lo, hi = row if row is not None else (None, None)
    markdown = build_methods_markdown(
        articles,
        query=req.query,
        case_name=req.case_name,
        notes=req.notes,
        corpus_total=corpus_total,
        corpus_range=(
            lo.date().isoformat() if lo else None,
            hi.date().isoformat() if hi else None,
        ),
    )
    out: dict = {
        "schema": METHODS_SCHEMA,
        "case_name": req.case_name,
        "article_count": len(articles),
        "markdown": markdown,
    }
    if req.include_bundle:
        key = load_or_create_signing_key()
        out["bundle"] = build_signed_bundle(articles, key, case_name=req.case_name)
    return out
