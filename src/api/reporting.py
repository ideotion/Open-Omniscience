"""
Reporting API: export signed, tamper-evident evidence bundles.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import re
from typing import Annotated

from cryptography.exceptions import UnsupportedAlgorithm
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from src.api.unique_body import BodyRepeatsAField
from src.database.fts import NEAR_MAX, NEAR_MIN
from src.database.models import Article
from src.database.outlet import FEEDS_NOT_OUTLETS
from src.database.session import get_db
from src.database.stand_in import not_a_stand_in_article
from src.monitoring.secret_scrub import http_detail
from src.reporting.evidence import (
    BUNDLE_VERSION,
    ITEM_FIELDS,
    ScopeIncomplete,
    SigningKeyThere,
    build_manifest,
    load_or_create_signing_key,
    public_key_hex,
    sign_manifest,
    signing_key_state,
    verify_bundle,
)
from src.reporting.evidence_scope import (
    CHUNK,
    DOSSIER_CHANGED,
    LIST_CHANGED,
    SCOPE_CHANGED,
    SEARCH_CHANGED_SINCE_REVIEW,
    SEARCH_READING_CHANGED,
    SIGNER_CHANGED,
    any_stored,
    dossier_sha256,
    explicit_ids,
    gate_listed_ids,
    ids_sha256,
    iter_articles,
    listed_all_left_out,
    query_scope_ids,
    reading_sha256,
    refuse_not_text,
)
from src.reporting.methods import METHODS_SCHEMA, build_methods_markdown
from src.reporting.signed_read import SignedRead, signed_read
from src.utils.unique_json import REPEATED_FIELD

router = APIRouter(prefix="/api/reports", tags=["reporting"])


#: Row 1189: an article id is a signed 64-bit SQLite integer; one outside that range is refused (422) at the door,
#: where it used to reach the driver and come back as a 500.
ArticleId = Annotated[int, Field(ge=-(2**63), le=2**63 - 1)]


class EvidenceLeftOut(BaseModel):
    quarantined: int = Field(ge=0)
    source_being_deleted: int = Field(ge=0)


class EvidenceExpected(BaseModel):
    """Row 1178 (R1097): what the review showed for an explicit list, sent back with the save so the file holds exactly
    that or is refused (409), never a set the reader did not see."""

    articles: int = Field(ge=0)
    left_out: EvidenceLeftOut
    # row 1202: the SHA-256 of the reviewed ids (``ids_sha256`` of the plan); a set that changed while its counts did not
    # is refused too. Optional, so a caller that sends counts only is checked on counts.
    ids_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # row 1314: the SHA-256 of a search's query and reading (``reading_sha256`` of the plan); a search read another way since
    # the review (a new NEAR default, other added forms) is refused even when it matches the same articles. Optional, as above
    reading_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # row 1319: the SHA-256 of an item's dossier block (``dossier_sha256`` of the plan), which is signed beside its articles
    dossier_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # row 1332: the key the review said would sign: its public half, "none" when it said one would be made at the save, or
    # "unreadable" when it said the key file there cannot be used
    signer: str | None = Field(default=None, pattern=r"^(none|unreadable|[0-9a-f]{64})$")



SenseChoice = Annotated[str, Field(max_length=200)]


#: Row 1223 (R1091): the refusal for a scope that would include items the app set aside as not articles. A bundle or an
#: appendix never holds them (row 1178), so a file made under that filter would hold fewer articles than the view showed.
QUARANTINED_NOT_EXPORTED = "quarantined_not_exported"

_CSV = Annotated[str, Field(max_length=20_000)]
_DAY = Annotated[str, Field(max_length=40)]


class ScopeFilters(BaseModel):
    """Row 1223 (R1091): the filters Search or the analysis window applied beside the query, in the form their requests
    carry them (``/api/articles``' own parameters), so an export of a search holds the set the reader looked at and the
    manifest says which filters made it. An unknown filter is refused (422), never dropped: a dropped filter would sign a
    wider set than the one shown."""

    model_config = {"extra": "forbid"}

    source: Annotated[str, Field(max_length=500)] | None = None
    language: Annotated[str, Field(max_length=40)] | None = None
    start_date: _DAY | None = None
    end_date: _DAY | None = None
    langs: _CSV | None = None
    lang_basis: Annotated[str, Field(max_length=20)] | None = None
    sources: _CSV | None = None
    countries: _CSV | None = None
    regions: _CSV | None = None
    collected_from: _DAY | None = None
    collected_to: _DAY | None = None
    words_min: Annotated[int, Field(ge=0, le=2**31)] | None = None
    words_max: Annotated[int, Field(ge=0, le=2**31)] | None = None
    sentiment: Annotated[str, Field(max_length=200)] | None = None
    mentions_from: _DAY | None = None
    mentions_to: _DAY | None = None
    include_quarantined: bool = False
    # row 1335: the "Show" choice above the analysis window's list (web, wikipedia, newsletter, ...)
    provenance: Annotated[str, Field(max_length=20)] | None = None


class SearchReading(BaseModel):
    """Row 1214 (R1101): how Search read the query, so a search scope is the article set Search showed. The defaults are
    Search's own: cross-language expansion on, the 40-form cap on, the reader's NEAR default, folded case."""

    expand: bool = True
    literal_cap: bool = True
    ui_lang: str | None = Field(default=None, pattern=r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8}){0,3}$")
    sense: list[SenseChoice] | None = Field(default=None, max_length=64)
    exact: bool = False
    near: int | None = Field(default=None, ge=NEAR_MIN, le=NEAR_MAX)
    # row 1223 (R1091): the filters applied beside the query (Search's, or the analysis window's)
    filters: ScopeFilters | None = None


class EvidenceRequest(SearchReading):
    article_ids: list[ArticleId] | None = None
    query: str | None = None
    case_name: str | None = None
    # S08-01 S2: the dossier of one Wikidata item. Its joined articles are the items and the
    # dossier itself rides in the manifest (src.reporting.dossier_evidence).
    dossier_qid: str | None = Field(default=None, max_length=24)
    lang: str | None = Field(default=None, pattern=r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})?$")
    expected: EvidenceExpected | None = None


def _dossier(req, read: SignedRead):
    """The dossier selection for ``req.dossier_qid``, or None when the request names no dossier."""
    if not req.dossier_qid:
        return None
    if req.article_ids or req.query or req.filters is not None:
        raise HTTPException(status_code=400, detail="Provide a dossier_qid, or article_ids or a query, not both.")
    from src.reporting.dossier_evidence import dossier_selection, read_separately

    sel = dossier_selection(read.db, req.dossier_qid.strip().upper(), req.lang or "en")
    if sel is None:
        raise HTTPException(status_code=400, detail="dossier_qid is not a Wikidata item id (Q followed by digits).")
    read.separately = read_separately(sel.block)  # row 1525: a lane's own store is another file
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
    _refuse_not_text(req)
    with signed_read(db, mentions_view=bool(req.dossier_qid)) as read:  # row 1525: one state of the library for every read below
        dossier = _dossier(req, read)
        # A dossier with no joined article is still a dossier (its Places, lane pages and map
        # objects are the record), so it is exported with zero items rather than refused.
        if dossier is None:
            # Row 1135 (R1078): every article of the scope or a refusal naming the exact count, never the best 20,000;
            # read in chunks, so the scope's stored text is never held at once.
            ids, scope, listed = _selection(req, read.db)
            if not any_stored(read.db, ids):
                raise HTTPException(status_code=404, detail="No matching articles to export.")

        if dossier is not None:
            # row 1188: the dossier's save is checked against its review, as a list's is
            _check_expected(req, dossier.article_ids, dossier.left_out or {"quarantined": 0, "source_being_deleted": 0})
            # row 1319: and so is the dossier itself, whose names, totals and places can change while its articles do not
            if req.expected is not None and req.expected.dossier_sha256 not in (None, dossier_sha256(dossier.block)):
                raise HTTPException(status_code=409, detail=DOSSIER_CHANGED)
            # row 1188: each joined article gated again as it is read; one set aside or leaving since the selection would
            # leave the file short of it, so that is refused (409), never signed
            listed = {"count": len(dossier.article_ids), "left_out": dossier.left_out or {}}
            try:
                return _sign(iter_articles(read.db, dossier.article_ids, regate=True), case_name=req.case_name,
                             dossier=dossier.block, listed=listed, expected=req.expected, read=read)
            except ScopeIncomplete as exc:
                raise HTTPException(status_code=409, detail=LIST_CHANGED) from exc
        return _signed_scope(read, ids, scope, req.case_name, listed=listed, expected=req.expected)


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
    _refuse_not_text(req)
    with signed_read(db, mentions_view=bool(req.dossier_qid)) as read:  # row 1525: the counts below are of the very set named
        dossier = _dossier(req, read)
        scope = listed = None
        if dossier is not None:
            ids = dossier.article_ids
            listed = {"count": len(ids), "left_out": dossier.left_out or {}}  # row 1188
        else:
            ids, scope, listed = _selection(req, read.db)
        n_articles, n_sources = _count_articles_and_sources(read.db, list(ids))
        if not n_articles and dossier is None:
            raise HTTPException(status_code=404, detail="No matching articles to export.")
        read.check()
    state, pub = signing_key_state()
    extra: dict = {}
    if dossier is not None:
        from src.reporting.dossier_evidence import plan_summary

        extra["dossier"] = plan_summary(dossier)
        extra["dossier_sha256"] = dossier_sha256(dossier.block)  # row 1319
    return {
        **extra,
        "bundle_version": BUNDLE_VERSION,
        "articles": int(n_articles),
        # row 1135: a search scope is every match, so the review can say the bundle holds all of them
        "scope_complete": scope is not None,
        # row 1178: listed articles left out (quarantined, or from a source being deleted), shown before signing
        "left_out": (listed or {}).get("left_out") or {"quarantined": 0, "source_being_deleted": 0},
        # row 1202: the reviewed set itself, for a list or a dossier, so the save is checked against it and not only its counts
        # row 1214: and for a search, whose set can change between the review and the save as a list's can
        **({"ids_sha256": ids_sha256(ids)} if listed is not None or scope is not None else {}),
        # row 1214 (R1101): how the query was read (cross-language expansion and its added forms), as the manifest records it
        # row 1314: and its digest, so the save signs that reading or is refused
        **({"reading": scope["reading"], "reading_sha256": reading_sha256(scope["query"], scope["reading"])}
           if scope is not None else {}),
        # row 1223 (R1091): the filters that narrowed the search, as the manifest records them (absent when none did)
        # row 1335: or that narrowed a listed set (the "Show" choice)
        **({"filters": f} if (f := (scope or listed or {}).get("filters")) else {}),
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
def verify_evidence(req: VerifyRequest, repeated: BodyRepeatsAField = False) -> dict:
    """Verify a previously-exported bundle (convenience; verification needs no DB).

    Pass ``trusted_public_key`` (the signer's known key) to prove provenance, not
    just integrity -- otherwise a valid signature only proves "signed by some key".
    """
    if repeated:  # row 1489: what was read is one of two answers the file gives
        return {"verified": False, "reason": REPEATED_FIELD}
    try:
        ok, reason = verify_bundle(req.bundle, trusted_public_key=req.trusted_public_key)
    except (AttributeError, KeyError, TypeError, ValueError):
        # a JSON file of another shape (a manifest that is a string, items that are not
        # objects) is "not a bundle", never a bare 500
        return {"verified": False, "reason": "malformed bundle: not the shape this app exports"}
    return {"verified": ok, "reason": reason}


class MethodsRequest(SearchReading):
    article_ids: list[ArticleId] | None = None
    expected: EvidenceExpected | None = None
    query: str | None = None
    case_name: str | None = None
    notes: str | None = None
    include_bundle: bool = False


def _search_reading(req):
    """Row 1214 (R1101): ``(expander, near)`` for a search scope: Search's cross-language hook built from the request
    exactly as ``/api/articles`` builds it, and the NEAR distance it used."""
    from src.api.main import _query_expander
    from src.api.search_filters import _near_preference

    expander = _query_expander(req.query, enabled=req.expand and not req.exact, ui_lang=req.ui_lang, senses=req.sense,
                               cap=-1 if req.literal_cap else None)
    near = int(req.near) if req.near is not None else _near_preference()
    return expander, near


def _reading_record(req, expander, near: int, *, field_only: bool = False) -> dict:
    """The manifest's and the appendix's record of how the query was read (row 1214): whether cross-language expansion
    ran, and for each expanded term the forms added and their languages; a term left unexpanded because it has several
    senses is named too, as Search names it."""
    from src.analytics.equivalence import CONCEPT_LITERAL_CAP, DECLINE_SEVERAL_SENSES

    disclosure = expander.disclosure() if expander is not None else None
    expanded: list[dict] = []
    declined: list[str] = []
    applied: list[str] = []
    missed: list[str] = []
    too_short: list[str] = []
    for t in (disclosure or {}).get("terms") or []:
        # read B / sec1: only the sense choices that were applied are recorded as such; one naming a concept the term
        # does not belong to is recorded apart, as Search says it (never as a reading that was used)
        if t.get("pinned_ring"):
            (applied if t.get("pin_applied") else missed).append(f"{t.get('term')}:{t.get('pinned_ring')}")
        if t.get("expanded"):
            added = [str(x) for x in t.get("added_terms") or []]
            langs = {str(lang): [f for f in forms if f in added]
                     for lang, forms in (t.get("by_language") or {}).items()}
            expanded.append({"term": str(t.get("term")), "concept": t.get("concept"), "added_terms": added,
                             "languages": {k: v for k, v in sorted(langs.items()) if v}})
        elif t.get("declined") == DECLINE_SEVERAL_SENSES:
            declined.append(str(t.get("term")))
        elif t.get("declined"):  # read B: a lone letter is not widened (Search says nothing of it): its own record
            too_short.append(str(t.get("term")))
    # rounds 2 A/sec: a query of field filters with no positive text part is a browse in Search, which widens no word
    # (its exclusion included): recorded as not expanded, with that reason, never as "no word has forms"
    return {
        "expand": bool(req.expand and not req.exact and not field_only),
        "field_only": bool(field_only),
        "exact": bool(req.exact),
        "near": near,
        "literal_cap": bool(req.literal_cap),
        "forms_per_term": CONCEPT_LITERAL_CAP if req.literal_cap else None,
        "ui_lang": req.ui_lang,
        "senses": sorted(applied),
        "senses_not_applied": sorted(missed),
        "expanded_terms": expanded,
        "not_expanded_several_senses": declined,
        "not_expanded_single_letter": too_short,
        # rows 1256/1257: what expansion never widens (a phrase's words, a prefix, a NEAR group's items), so neither
        # the review nor the appendix says no word has forms in other languages, and each NEAR distance the query names
        **_query_shapes(req.query, {t["term"] for t in expanded} | set(declined)),
    }


def _query_shapes(query: str | None, looked_up: set) -> dict:
    """Rows 1256/1257: ``not_widened`` (phrases, prefixes, NEAR groups and field filters as typed; a phrase expansion did look up and
    widen or decline is left out, as it is named above) and ``near_in_query`` (each ``NEAR(..., n)`` distance)."""
    from src.database.fts import unwidened_parts

    parts = unwidened_parts(query)
    return {"not_widened": {"phrases": [p for p in parts["phrases"] if p not in looked_up],
                            "prefixes": parts["prefixes"], "near_groups": parts["near_groups"],
                            "field_filters": parts["field_filters"]},
            "near_in_query": parts["near_distances"]}


def _is_field_only(query: str, near: int, exact: bool) -> bool:
    """Whether Search reads ``query`` as a browse of field filters (``field_only_where``), as the scope read it."""
    from src.database.fts import SearchQueryError, field_only_where

    try:
        return field_only_where(query, near_default=near, exact=exact) is not None
    except SearchQueryError:  # pragma: no cover - the same query was read a moment ago
        return False


def _check_expected(req, ids, left_out, *, refused: str = LIST_CHANGED) -> None:
    """Row 1178: a save that sends back what the review showed (``expected``) is refused (409) when the selection no
    longer gives exactly that: the library changed between the review and the save, and the file would hold a set the
    reader did not see. An explicit list and a dossier both send it; a request without it is not checked. With
    ``ids_sha256`` (row 1202) the set itself is compared, so a swap that keeps the counts is refused too."""
    exp = getattr(req, "expected", None)
    if exp is None:
        return
    if exp.articles != len(ids) or exp.left_out.model_dump() != dict(left_out or {}):
        raise HTTPException(status_code=409, detail=refused)
    if exp.ids_sha256 is not None and exp.ids_sha256 != ids_sha256(ids):  # row 1202: same counts, another set
        raise HTTPException(status_code=409, detail=refused)


def _shown_kind(req) -> str | None:
    """Row 1335: the content class the view showed (``ScopeFilters.provenance``), None for all; an unknown one is a 400."""
    f = getattr(req, "filters", None)
    kind = ((f.provenance if f is not None else None) or "").strip().lower()
    if not kind or kind == "all":
        return None
    from src.catalog.provenance import PROVENANCE_CLASSES

    if kind not in PROVENANCE_CLASSES:
        raise HTTPException(status_code=400, detail=f"provenance must be one of {sorted(PROVENANCE_CLASSES)}")
    return kind


def _keep_shown_kind(db, ids: list[int], kind: str) -> list[int]:
    """The ids of ``ids`` that are stored articles whose source is of the class ``kind`` (Search's own classes).

    Compared here rather than in SQL: with no planner statistics yet, SQLite looked every source up for every id
    (100 s for 100,000 ids over 10,000 cited sources)."""
    from src.api.main import _provenance_sources
    from src.catalog.provenance import WEB

    sources = set(_provenance_sources(db, kind))
    out: list[int] = []
    for start in range(0, len(ids), CHUNK):
        part = ids[start : start + CHUNK]
        rows = db.query(Article.id, Article.source_id).filter(Article.id.in_(part))
        out.extend(aid for aid, sid in rows if (sid in sources) != (kind == WEB))
    return sorted(out)


def _scope_filters(req, db) -> tuple[list, dict | None]:
    """Row 1223 (R1091): ``(conditions, record)`` for the filters a search scope carries: the SQLAlchemy conditions,
    built by the very functions ``/api/articles`` builds them with (``_structured_filters`` for source, language and the
    publication dates; the advanced set's own ``conditions``), and the record the manifest and the appendix state, in
    the normalised form those functions read. ``([], None)`` when no filter narrows the search.

    Include-quarantined is refused (400): the file never holds an item set aside as not an article, so it would hold
    fewer than the view showed, which no file may do silently."""
    f = getattr(req, "filters", None)
    if f is None:
        return [], None
    if f.include_quarantined:
        raise HTTPException(status_code=400, detail={
            "reason": QUARANTINED_NOT_EXPORTED,
            "error": "refused: an evidence bundle or a methods appendix never holds items set aside as not articles "
                     "(quarantined), so this view cannot be exported as shown. Turn off \"Include quarantined items\" "
                     "and try again. Nothing was written.",
        })
    from src.api.main import _structured_filters, _validate_date
    from src.api.search_filters import advanced_search_params

    def _s(v):
        v = (v or "").strip()
        return v or None

    if any(not re.fullmatch(r"-?[0-9]+", v.strip()) for v in (_s(f.sources) or "").split(",") if v.strip()):
        # Search skips a source id that is no number; a file would then hold more than its caller asked, unsaid
        raise HTTPException(status_code=400, detail="sources must be article-source ids")
    _validate_date(_s(f.start_date), "start_date")
    _validate_date(_s(f.end_date), "end_date")
    try:
        conds = _structured_filters(db, source=_s(f.source), start_date=_s(f.start_date), end_date=_s(f.end_date),
                                    language=_s(f.language), tags=None, provenance=_shown_kind(req))
    except OverflowError as exc:   # "up to" 9999-12-31 has no next day to stop before
        raise HTTPException(status_code=400, detail="a filter date is out of range") from exc
    adv = advanced_search_params(
        langs=_s(f.langs), lang_basis=_s(f.lang_basis) or "any", sources=_s(f.sources), countries=_s(f.countries),
        regions=_s(f.regions), collected_from=_s(f.collected_from), collected_to=_s(f.collected_to),
        words_min=f.words_min, words_max=f.words_max, sentiment=_s(f.sentiment), mentions_from=_s(f.mentions_from),
        mentions_to=_s(f.mentions_to), include_quarantined=False, exact=bool(req.exact), near=req.near,
    )
    try:
        conds = list(conds) + list(adv.conditions(db))
    except OverflowError as exc:
        raise HTTPException(status_code=400, detail="a filter date is out of range") from exc
    record = {k: v for k, v in (("source", _s(f.source)), ("language", _s(f.language)),
                                 ("start_date", _s(f.start_date)), ("end_date", _s(f.end_date)),
                                 ("provenance", _shown_kind(req))) if v}
    # the advanced set as it was applied (its own normalised form); exact and NEAR are the reading's, recorded there
    record.update({k: v for k, v in adv.to_dict().items() if k not in ("exact", "near")})
    if not record.get("langs"):
        record.pop("lang_basis", None)  # a basis without languages restricts nothing, so it is no filter (read o1)
    if record.get("countries"):
        # the app's JSON boundary sends a country code as its alpha-3 (country_wire, Q304): recorded in that form
        # before signing, so the signed manifest leaves byte-identical (a code rewritten after signing broke the
        # signature) and the file, the review and the appendix name the countries alike
        from src.api.country_wire import wire_code

        record["countries"] = [wire_code(c) for c in record["countries"]]
    if not conds and not record:
        return [], None
    return conds, record


def _selection(req, db) -> tuple[list[int], dict | None, dict | None]:
    """The ids a request selects, ascending; the manifest ``scope`` for a search (row 1135, R1078); and for an explicit
    list, ``listed`` = ``{"count", "left_out"}`` (row 1178, R1097).

    A query selects EVERY article it matches (exact count first, refused past the limit with that count, never a
    relevance cut); explicit ids are the caller's own set, refused past the same limit rather than cut. A listed article
    that is quarantined or from a source being deleted is left out (never signed or listed) and counted; a list left
    with nothing to hold for that reason is refused (422), so nothing is written. A save that sends back what the review
    showed (``expected``) is refused (409) when the list no longer gives exactly that."""
    if req.article_ids:
        kind = _shown_kind(req)
        if getattr(req, "filters", None) is not None and (kind is None or req.filters.model_fields_set - {"provenance"}):
            # row 1223: a listed set is exported as listed; a filter beside it would be stated and not applied
            raise HTTPException(status_code=400, detail="Filters narrow a search: provide a query with them, or article_ids alone.")
        given = explicit_ids(req.article_ids)
        if kind is not None:
            # row 1335: but the "Show" choice narrows a listed set too, as the list does; the file states it
            given = _keep_shown_kind(db, given, kind)
        ids, left_out = gate_listed_ids(db, given)
        if not ids and any(left_out.values()):
            raise listed_all_left_out(left_out)
        _check_expected(req, ids, left_out)
        return ids, None, {"count": len(ids), "left_out": left_out,
                           **({"filters": {"provenance": kind}, "shown": len(given)} if kind is not None else {})}
    if req.query:
        # row 1214 (R1101): the query read as Search read it (cross-language expansion, NEAR, exact), recorded in the scope
        expander, near = _search_reading(req)
        # row 1223 (R1091): and the filters applied beside it, so the file holds the set the reader looked at
        conds, filters = _scope_filters(req, db)
        ids = query_scope_ids(db, req.query, expand=expander, near_default=near, exact=req.exact, conditions=conds)
        reading = _reading_record(req, expander, near, field_only=_is_field_only(req.query, near, req.exact))
        # row 1314: how the query was read is signed too, so it is checked first: a changed NEAR default or changed forms
        # are named as that, never as a library that changed
        exp = req.expected
        if exp is not None and exp.reading_sha256 not in (None, reading_sha256(req.query, reading)):
            raise HTTPException(status_code=409, detail=SEARCH_READING_CHANGED)
        # row 1214: the save is checked against what the review showed, as a list's is (the search's set, not its count)
        _check_expected(req, ids, {"quarantined": 0, "source_being_deleted": 0}, refused=SEARCH_CHANGED_SINCE_REVIEW)
        scope = {"query": req.query, "complete": True, "match_count": len(ids), "reading": reading}
        if filters:
            scope["filters"] = filters  # row 1223: the signer's statement of the filters that made the set
        return ids, scope, None
    if getattr(req, "filters", None) is not None:
        raise HTTPException(status_code=400, detail="Filters narrow a search: provide a query with them.")
    raise HTTPException(status_code=400, detail="Provide article_ids or query.")


def _count_articles_and_sources(db, ids: list[int]) -> tuple[int, int]:
    """How many of ``ids`` are stored articles (stand-ins left out) and from how many sources, read in chunks: a
    scope may hold more ids than one statement can bind, and no row is loaded."""
    total = 0
    sources: set[int] = set()
    for start in range(0, len(ids), CHUNK):
        part = ids[start : start + CHUNK]
        flt = (Article.id.in_(part), not_a_stand_in_article())
        total += db.query(func.count(Article.id)).filter(*flt).scalar() or 0
        sources.update(r[0] for r in db.query(Article.source_id).filter(*flt).distinct() if r[0] is not None)
    return total, len(sources)


#: Row 1199: the lead of the 409 an unusable evidence key answers with. Fixed words, so the page can put them in the reader's
#: language (app-evidence.js ``evidenceScopeRefusal``); the cause that follows is the key loader's own sentence.
KEY_UNUSABLE = "refused: the evidence signing key could not be used, so nothing was signed and no new key was made: "


def _signing_key(*, only_new: bool = False):
    """This install's evidence key, or a 409 naming why it cannot be used (never a bare 500).

    Raised before anything is signed or written, and the loader never makes a key over a file that is there (row 1199)."""
    try:
        return load_or_create_signing_key(only_new=only_new)
    except (ValueError, OSError, UnsupportedAlgorithm) as exc:
        # a key file that is there but unusable: say so, instead of a bare 500 (the review
        # screen names this state before the person gets here)
        raise HTTPException(status_code=409, detail=http_detail(exc, KEY_UNUSABLE)) from exc


def _refuse_not_text(req, *more) -> None:
    """Row 1321: the request's own text, checked before anything is read, signed or answered (a sense choice is refused by its
    field's own check)."""
    refuse_not_text(req.query, req.case_name, *more)


def _sign(articles, *, case_name: str | None, dossier: dict | None = None, scope: dict | None = None,
          listed: dict | None = None, expected: EvidenceExpected | None = None, read: SignedRead) -> dict:
    """The signed bundle, by the key the review named (``expected.signer``) or not at all. Row 1320: the articles are read, and checked a last time, before an install's FIRST key is made,
    so a save refused there leaves no key file; a key file that is there is loaded first, so an unusable one is named
    before a large scope is read."""
    key = _signing_key() if signing_key_state()[0] != "none" else None
    named = expected.signer if expected is not None else None
    if named is not None and named != ("none" if key is None else public_key_hex(key)):
        raise HTTPException(status_code=409, detail=SIGNER_CHANGED)
    manifest = build_manifest(articles, case_name=case_name, dossier=dossier, scope=scope, listed=listed, library_read=read.record())
    read.check()  # row 1525: past the limit nothing is signed and no key is made
    if key is None:
        try:
            key = _signing_key(only_new=named == "none")  # one put there while the articles were read is not the one named
        except SigningKeyThere:
            raise HTTPException(status_code=409, detail=SIGNER_CHANGED) from None
    return sign_manifest(manifest, key)


def _signed_scope(read: SignedRead, ids: list[int], scope: dict | None, case_name: str | None, *, listed: dict | None = None,
                  expected: EvidenceExpected | None = None) -> dict:
    """Sign the selection, read in chunks: each article's text is hashed and let go before the next chunk is read.

    For a search, ``scope.match_count`` is the number of ids the search matched; an article removed or set aside
    between that read and its chunk would leave the file short of it, so that is refused (409), never signed."""
    articles = iter_articles(read.db, ids, regate=True)
    if scope is None:
        # row 1178: the listed articles the gate kept, each gated again as it is read; one set aside or leaving since
        # the review would leave the file short of what it showed, so that is refused (409), never signed
        try:
            return _sign(articles, case_name=case_name, listed=listed, expected=expected, read=read)
        except ScopeIncomplete as exc:
            raise HTTPException(status_code=409, detail=LIST_CHANGED) from exc
    try:
        return _sign(articles, case_name=case_name, scope=scope, expected=expected, read=read)
    except ScopeIncomplete as exc:  # only the scope's own check: any other error stays what it is
        raise HTTPException(status_code=409, detail=SCOPE_CHANGED) from exc


class _Counted:
    """An iterable that counts what passed through it (the appendix's rows, without a second read)."""

    def __init__(self, it) -> None:
        self._it = it
        self.n = 0

    def __iter__(self):
        for item in self._it:
            self.n += 1
            yield item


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

    _refuse_not_text(req, req.notes)

    with signed_read(db) as read:  # row 1525: the appendix and its bundle are read from one state of the library
        # Row 1135/1136 (R1078/R1079): the same selection as the evidence bundle, every match or a refusal naming the
        # exact count; read in chunks, so the appendix never holds the scope's stored text at once.
        ids, scope, listed = _selection(req, read.db)
        if not any_stored(read.db, ids):
            raise HTTPException(status_code=404, detail="No matching articles.")

        corpus_total = (
            read.db.query(func.count(Article.id)).filter(not_a_stand_in_article()).scalar() or 0
        )  # a stand-in is no article of the corpus
        row = read.db.query(func.min(Article.published_at), func.max(Article.published_at)).first()
        lo, hi = row if row is not None else (None, None)
        counted = _Counted(iter_articles(read.db, ids, regate=True))
        markdown = build_methods_markdown(
            counted,
            query=req.query if scope is not None else None,
            case_name=req.case_name,
            notes=req.notes,
            corpus_total=corpus_total,
            corpus_range=(
                lo.date().isoformat() if lo else None,
                hi.date().isoformat() if hi else None,
            ),
            ids_given=None if scope is not None else len(set(req.article_ids or [])),
            left_out=(listed or {}).get("left_out"),
            reading=(scope or {}).get("reading"),
            filters=(scope or listed or {}).get("filters"),
            shown=(listed or {}).get("shown"),
            library_read=read.record(),
        )
        if counted.n != len(ids):
            raise HTTPException(status_code=409, detail=SCOPE_CHANGED if scope is not None else LIST_CHANGED)
        out: dict = {
            "schema": METHODS_SCHEMA,
            "case_name": req.case_name,
            "article_count": counted.n,
            "markdown": markdown,
        }
        if req.include_bundle:
            out["bundle"] = _signed_scope(read, ids, scope, req.case_name, listed=listed, expected=req.expected)
    return out
