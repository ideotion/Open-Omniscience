"""
Reporting API: export signed, tamper-evident evidence bundles.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from src.analytics.quarantine_scope import NOT_LEAVING_SQL, gate_listed_article_ids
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

# Row 1178 (R1097): a listed article that is set aside (quarantined) or from a source whose delete is open is never
# signed or listed, as a search leaves it out; how many were left out and why is shown before saving and recorded.
_NOT_LEAVING = NOT_LEAVING_SQL
LISTED_ALL_LEFT_OUT = "listed_all_left_out"
LIST_CHANGED = (
    "refused: the library changed while this was being made (a listed article was removed, set aside or brought back), "
    "so the file would not hold what the review showed. Nothing was written; try again."
)
_CHUNK = 500


def _gate_listed_ids(db, ids) -> tuple[list[int], dict[str, int]]:
    """Row 1178: the listed ids a bundle or appendix may hold and the left-out counts (``gate_listed_article_ids``)."""
    return gate_listed_article_ids(db, ids, chunk=_CHUNK)


def _listed_selection(req, db) -> tuple[list[int], dict[str, int]]:
    """Row 1178: the gated ids of an explicit list and its left-out counts. A list with every stored article left out is
    refused (422, nothing written); a save that sends back what the review showed (``expected``) is refused (409) when
    the list no longer gives exactly that."""
    ids, left_out = _gate_listed_ids(db, req.article_ids)
    if not ids and any(left_out.values()):
        raise HTTPException(status_code=422, detail={
            "reason": LISTED_ALL_LEFT_OUT, **left_out,
            "error": "Every listed article is set aside (quarantined) or from a source being deleted, so nothing is left "
                     "to sign. Nothing was written.",
        })
    _check_expected(req, ids, left_out)
    return ids, left_out


def _query_selection(req, db) -> tuple[list[int], dict[str, int]]:
    """Row 1197 (R1097): the ids a search selects, through the same gate as a list, so an article from a source whose
    delete is open is left out (counted, recorded, shown before saving) as the search page leaves it out; an article
    set aside since the search is counted too. A save that sends back what the review showed is checked (409)."""
    try:
        found = search_ids(db, req.query, exclude_quarantined=True)
    except SearchQueryError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc, "Invalid query: ")) from exc
    ids, left_out = _gate_listed_ids(db, found or [])
    _check_expected(req, ids, left_out)
    return ids, left_out


def _check_expected(req, ids, left_out) -> None:
    """Row 1178: a save that sends back what the review showed (``expected``) is refused (409) when the selection no
    longer gives exactly that. An explicit list, a dossier (row 1188) and a search (row 1197) send it; a request without
    it is not checked. The counts are compared, not the ids: a set that changed while keeping the same counts is not
    caught here (a stated limit; the review shows counts only)."""
    exp = getattr(req, "expected", None)
    if exp is not None and (exp.articles != len(ids) or exp.left_out.model_dump() != dict(left_out or {})):
        raise HTTPException(status_code=409, detail=LIST_CHANGED)


def _load_listed(db, ids: list[int]) -> list:
    """The rows of gated ids, each gated again as it is read: one set aside or leaving since refuses (409) rather than
    signing a set the review did not show."""
    rows: list = []
    for start in range(0, len(ids), _CHUNK):
        part = ids[start : start + _CHUNK]
        rows.extend(db.query(Article).filter(Article.id.in_(part), not_a_stand_in_article(),
                                             Article.quarantined.isnot(True), text(_NOT_LEAVING)).order_by(Article.id).all())
    if len(rows) != len(ids):
        raise HTTPException(status_code=409, detail=LIST_CHANGED)
    return rows


class EvidenceLeftOut(BaseModel):
    quarantined: int = Field(ge=0)
    source_being_deleted: int = Field(ge=0)


class EvidenceExpected(BaseModel):
    """Row 1178: what the review showed for an explicit list, sent back with the save."""

    articles: int = Field(ge=0)
    left_out: EvidenceLeftOut


class EvidenceRequest(BaseModel):
    article_ids: list[int] | None = None
    query: str | None = None
    case_name: str | None = None
    # S08-01 S2: the dossier of one Wikidata item. Its joined articles are the items and the
    # dossier itself rides in the manifest (src.reporting.dossier_evidence).
    dossier_qid: str | None = Field(default=None, max_length=24)
    lang: str | None = Field(default=None, pattern=r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})?$")
    expected: EvidenceExpected | None = None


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
    dossier = _dossier(req, db)
    left_out = None
    if dossier is not None:
        # A dossier with no joined article is still a dossier (its Places, lane pages and map
        # objects are the record), so it is exported with zero items rather than refused.
        # row 1178: each joined article gated again as it is read; one set aside or leaving since refuses (409)
        left_out = dossier.left_out
        # the dossier's save is checked against its review, as a list's is
        _check_expected(req, dossier.article_ids, left_out or {"quarantined": 0, "source_being_deleted": 0})
        articles = _load_listed(db, dossier.article_ids)
    elif req.article_ids:
        ids, left_out = _listed_selection(req, db)
        articles = _load_listed(db, ids)
    elif req.query:
        # row 1197: a search's matches pass the same gate and the same read as a list's
        ids, left_out = _query_selection(req, db)
        articles = _load_listed(db, ids)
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
        articles, key, case_name=req.case_name, dossier=dossier.block if dossier is not None else None, left_out=left_out
    )


@router.post("/evidence/plan")
def plan_evidence(req: EvidenceRequest, db: Session = Depends(get_db)) -> dict:
    """What an evidence bundle for this selection would hold, before it is written.

    The review screen's numbers and lists: how many articles, from how many sources, which
    fields each item carries (the text is NOT one of them: only its SHA-256), and which key
    will sign. READ-ONLY: it never creates the signing key (that happens at export), makes no
    network call and writes nothing, so looking costs nothing.
    """
    dossier = _dossier(req, db)
    left_out = None
    if dossier is not None:
        ids = dossier.article_ids
        left_out = dossier.left_out
    elif req.article_ids:
        ids, left_out = _listed_selection(req, db)
    elif req.query:
        ids, left_out = _query_selection(req, db)  # row 1197
    else:
        raise HTTPException(status_code=400, detail="Provide article_ids or query.")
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
        # row 1178: listed articles left out (quarantined, or from a source being deleted), shown before signing
        "left_out": left_out or {"quarantined": 0, "source_being_deleted": 0},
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


def _select_articles(req, db) -> tuple[list, dict[str, int] | None]:
    """Shared selection: explicit ids (gated, row 1178), or a Boolean FTS query (same as evidence, gated the same way,
    row 1197); with the left-out counts."""
    if req.article_ids:
        ids, left_out = _listed_selection(req, db)
        return _load_listed(db, ids), left_out
    if req.query:
        ids, left_out = _query_selection(req, db)  # row 1197
        return _load_listed(db, ids), left_out
    raise HTTPException(status_code=400, detail="Provide article_ids or query.")


@router.post("/methods")
def export_methods(req: MethodsRequest, db: Session = Depends(get_db)) -> dict:
    """Export a Markdown methods appendix for a selection (0.0.9 WP1 / RM-07).

    Records the *how* -- verbatim query, app version, counts, per-article
    provenance -- as a document. Computes nothing new, concludes nothing.
    With ``include_bundle`` the response also carries the signed evidence
    bundle for the same selection, so one response holds document + proof.
    """
    from sqlalchemy import func

    articles, left_out = _select_articles(req, db)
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
        left_out=left_out,
        searched=bool(req.query) and not req.article_ids,  # row 1197: an id list wins over a query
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
        out["bundle"] = build_signed_bundle(articles, key, case_name=req.case_name, left_out=left_out)
    return out
