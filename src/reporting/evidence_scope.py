"""The articles a search scope holds, for a signed evidence bundle and a methods appendix (row 1135, R1078).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Before this, a query scope was ``search_ids(db, query)``, whose default limit is the search list's 20,000 best matches:
a broad search silently gave a bundle of the best 20,000, signed as if it were the whole scope. Now a query scope is
EVERY matching article or nothing:

* the exact number of matches is counted first (``search_total``: unranked, no cap, the same quarantine gate);
* past :data:`MAX_ARTICLES` the request is refused BEFORE anything is read or written, naming the exact count, so the
  person can narrow the search; a cut set is never signed;
* otherwise every matching id is read (unranked, no relevance cut) and the articles are loaded in chunks of
  :data:`CHUNK` with each chunk let go before the next, so the stored text of the whole scope is never held at once.

The bound on memory is :data:`MAX_ARTICLES` items: one evidence item is a few hundred bytes of metadata and two hashes,
never the text (measured on a 1,050,000-article synthetic library: a 100,000-item bundle peaked at 145 MB of Python
allocations, by tracemalloc, in scripts/evidence_scope_memory.py).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Iterator, Sequence

from fastapi import HTTPException
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from src.analytics.quarantine_scope import _DELETING_SOURCES_SQL
from src.api.search_refusal import search_query_http_error
from src.database.fts import (
    NEAR_DEFAULT,
    ExpandTerms,
    SearchQueryError,
    field_only_where,
    search_ids,
    search_total,
)
from src.database.maintenance import (
    MemoryShort,
    StatementTimeout,
    _deadline_seconds,
    deadline_expired,
    deadline_left_s,
    statement_deadline,
)
from src.database.models import Article
from src.database.stand_in import not_a_stand_in_article
from src.monitoring.secret_scrub import http_detail

#: R856 (4)'s half of the search gate in the form ``fts._user_gate`` writes it (an article with no source is kept).
# Row 1178 (lane R's read): filtered on the row's own source_id, so each chunk reads only the (tiny) open-delete intent
# keys, never the articles of a source being deleted again; the same set as search's id subquery (an article with no
# source is kept by both).
_NOT_LEAVING = f"(articles.source_id IS NULL OR articles.source_id NOT IN ({_DELETING_SOURCES_SQL}))"  # nosec B608 # module constants only

#: Rows loaded per read while a bundle or an appendix is built.
CHUNK = 500

#: Row 1223: matched ids kept per filter statement (ids only, bound as one JSON value, so no row is loaded).
FILTER_CHUNK = 50_000


def _max_articles() -> int:
    """The most articles one bundle or appendix holds (``OO_EVIDENCE_MAX_ARTICLES``, default 100,000)."""
    try:
        value = int(os.environ.get("OO_EVIDENCE_MAX_ARTICLES", "100000"))
    except ValueError:
        return 100_000
    return value if value > 0 else 100_000


MAX_ARTICLES = _max_articles()

SCOPE_TOO_LARGE = "scope_too_large"


def too_large(matching: int, limit: int, *, kind: str = "query") -> HTTPException:
    """The refusal: the exact count, the limit, and that nothing was written. The UI shows its own words for it (x12).

    ``kind`` says what was counted: ``"query"`` (a search's matches) or ``"ids"`` (an explicit list, where no search
    ran), so neither is described as the other."""
    if kind == "ids":
        what = f"This selection holds {matching:,} articles"
        how = "Select fewer articles and try again."
    else:
        what = f"This search matches {matching:,} articles"
        how = "Narrow the search (more words, or source: for one source) and try again."
    return HTTPException(
        status_code=413,
        detail={
            "reason": SCOPE_TOO_LARGE,
            "kind": kind,
            "matching": int(matching),
            "limit": int(limit),
            "error": f"{what}; one evidence bundle or methods appendix holds at most {limit:,}. {how} Nothing was written.",
        },
    )


SCOPE_CHANGED = (
    "refused: the library changed while this was being made (an article of the selection was removed or set aside), "
    "so it would not hold every article the search matched. Nothing was written; try again."
)


SEARCH_CHANGED_SINCE_REVIEW = (
    "refused: the library changed since the review (the search now matches another set of articles), "
    "so the file would not hold what the review showed. Nothing was written; try again."
)

#: Row 1314: the same query, read another way than the review showed (a new NEAR default, other added forms).
SEARCH_READING_CHANGED = (
    "refused: how the search is read changed since the review (its NEAR distance, or the forms in other languages it "
    "adds), so the file would not say what the review showed. Nothing was written; try again."
)

#: Row 1319: an item's dossier (its names, totals, places, map objects, pages) is signed too, not only its articles.
DOSSIER_CHANGED = (
    "refused: the item's dossier changed since the review, so the file would not hold what the review showed. "
    "Nothing was written; try again."
)

#: The review names the key that will sign; a key put there since (a restore, a moved file) is not the one shown.
SIGNER_CHANGED = (
    "refused: the evidence signing key changed since the review, so another key than the one shown would sign. "
    "Nothing was written; try again."
)

#: Row 1321: half of a surrogate pair is not text: it cannot be written as UTF-8, so it can be neither signed nor sent.
NOT_TEXT = (
    "refused: the search, the case name or the notes hold a character that cannot be written as text (half of a split "
    "emoji or symbol). Nothing was written; retype it and try again."
)


def refuse_not_text(*values: object) -> None:
    """Row 1321: a 422 naming the reason when any given text holds an unpaired surrogate, before anything is read."""
    for value in values:
        if isinstance(value, str) and any("\ud800" <= ch <= "\udfff" for ch in value):
            raise HTTPException(status_code=422, detail=NOT_TEXT)


SCOPE_COUNT_TIMEOUT = (
    "Counting the articles this search matches took too long, so nothing was written. "
    "Narrow the search (more words, or source: for one source) and try again."
)


def _count_limit_s(db: Session) -> float:
    """The statement limit, but never past an enclosing one (row 1525: a file's whole read): the inner block replaces it while
    it runs. 0 (the statement limit is off) leaves the enclosing one in force."""
    own, left = _deadline_seconds(), deadline_left_s(db)
    if left is None or own <= 0:
        return own
    if left <= 0:
        raise StatementTimeout("the read of a signed file ran past its limit")
    return min(own, left) if math.isfinite(own) else left


def _scope_deadline_refusal(exc: StatementTimeout, said: str = SCOPE_COUNT_TIMEOUT) -> HTTPException:
    """Row 1179: a scope count stopped by the statement deadline (or the memory stop) is a 503 that says so; nothing is
    written, as for every other refusal before the key. ``said``: the sentence for the time limit (row 1525 has its own)."""
    if isinstance(exc, MemoryShort):
        # its message is our own text (the reason and the memory figures, no query, no SQL), but http_detail reduces
        # it to the class name when the stop came mid-read, because the driver's interrupt is chained under it: an
        # unchained copy keeps the words and still passes the scrub
        return HTTPException(status_code=503, detail=http_detail(MemoryShort(f"{exc}. Nothing was written.")))
    return HTTPException(status_code=503, detail=said)


def query_scope_ids(
    db: Session,
    query: str,
    *,
    limit: int | None = None,
    expand: ExpandTerms | None = None,
    near_default: int = NEAR_DEFAULT,
    exact: bool = False,
    conditions: Sequence | None = None,
) -> list[int]:
    """Every article id the Boolean ``query`` matches, ascending, or a 413 refusal naming the exact count.

    Never a relevance cut: the count is taken first, and the ids are read unranked with no cap below the limit. A
    query with no text constraint matches nothing here, as before (``search_ids`` answered ``None``). Row 1214 (R1101):
    ``expand``, ``near_default`` and ``exact`` are the reading Search used (its cross-language hook, its NEAR distance,
    its exact mode), so the scope is the article set Search showed for the query; the count, the read and the recount
    all use the same reading, so they describe one set.

    Row 1223 (R1091): ``conditions`` are the filters Search or the analysis window applied beside the query (source,
    language, publication dates and the advanced set), as SQLAlchemy conditions over ``Article`` built exactly as the
    search builds them. With them the scope is every article the query matches that every condition keeps: the matches
    are read unranked and in full, then kept in chunks, and the count and the refusal are of the kept set.

    Row 1179: every one of these reads runs under the statement deadline (``OO_STATEMENT_TIMEOUT_S``) and the memory
    stop; past either, a 503 refusal, never a hung request."""
    cap = MAX_ARTICLES if limit is None else limit
    conds = list(conditions or ())
    try:
        # row 1214 (read A): a query of field filters with no positive text part (``source:x NOT climate``) is a browse
        # with one more condition in Search (``field_only_where``), never ``search_total``'s None: the same set here
        fo = field_only_where(query, near_default=near_default, exact=exact)
    except SearchQueryError as exc:  # row 1198: the same named refusal as the search below
        raise search_query_http_error(exc, "Invalid query: ") from exc
    if fo is not None or conds:
        try:
            with statement_deadline(db, seconds=_count_limit_s(db)):
                if fo is not None:
                    return _field_only_scope_ids(db, fo, cap, conds)
                return _filtered_scope_ids(db, query, cap, conds, expand=expand, near_default=near_default, exact=exact)
        except StatementTimeout as exc:
            raise _scope_deadline_refusal(exc) from exc
    try:
        with statement_deadline(db, seconds=_count_limit_s(db)):
            total = search_total(db, query, exclude_quarantined=True, expand=expand, near_default=near_default,
                                 exact=exact)
            if total is None:
                return []
            if total > cap:
                raise too_large(total, cap)
            # cap + 1: an article stored between the count and this read cannot slip a cut set past the check below
            ids = search_ids(db, query, limit=cap + 1, ranked=False, exclude_quarantined=True, expand=expand,
                             near_default=near_default, exact=exact) or []
    except SearchQueryError as exc:  # row 1198: too long / too deep is the named 422, as on every search route
        raise search_query_http_error(exc, "Invalid query: ") from exc
    except StatementTimeout as exc:
        raise _scope_deadline_refusal(exc) from exc
    if len(ids) > cap:
        # articles were stored between the count and the read: count again, so the refusal names the exact number
        try:
            with statement_deadline(db, seconds=_count_limit_s(db)):
                recount = search_total(db, query, exclude_quarantined=True, expand=expand, near_default=near_default,
                                       exact=exact)
        except SearchQueryError:  # pragma: no cover - the same query parsed a moment ago
            recount = None
        except StatementTimeout as exc:
            # the recount ran past the deadline: cap + 1 is only a lower bound, and the 413 promises the exact count
            raise _scope_deadline_refusal(exc) from exc
        raise too_large(max(recount or 0, len(ids)), cap)
    return sorted(ids)


def _filtered_scope_ids(
    db: Session,
    query: str,
    cap: int,
    conds: list,
    *,
    expand: ExpandTerms | None,
    near_default: int,
    exact: bool,
) -> list[int]:
    """Row 1223 (R1091): every article ``query`` matches that every one of ``conds`` keeps, ascending, or the 413
    refusal naming the exact number kept. Every match is read (unranked, no limit: ids only), then kept chunk by chunk
    with the same conditions the search applies, so no relevance cut and no candidate cap decides the set."""
    try:
        matched = search_ids(db, query, limit=-1, ranked=False, exclude_quarantined=True, expand=expand,
                             near_default=near_default, exact=exact)
    except SearchQueryError as exc:  # row 1198: too long / too deep is the named 422, as on every search route
        raise search_query_http_error(exc, "Invalid query: ") from exc
    if not matched:
        return []
    # sorted in place, no copy: the matches are held once (ids only, about 36 MB per million) and kept chunk by chunk
    matched.sort()
    ordered = matched
    kept: list[int] = []
    # each chunk's ids are ONE bound JSON value read by json_each: an expanding IN of thousands of ids is compiled per
    # statement, which cost seconds per million matches (row 1223 read o2), and a JSON value has no bind-count limit
    for start in range(0, len(ordered), FILTER_CHUNK):
        part = ordered[start : start + FILTER_CHUNK]
        in_part = text("articles.id IN (SELECT value FROM json_each(:scope_ids))").bindparams(scope_ids=json.dumps(part))
        kept.extend(r[0] for r in db.query(Article.id).filter(in_part, *conds))
    if len(kept) > cap:
        raise too_large(len(kept), cap)
    return sorted(kept)


def _field_only_scope_ids(db: Session, fo: tuple[str, dict], cap: int, conds: Sequence = ()) -> list[int]:
    """Every article a field-only query selects, as Search's browse selects it (its WHERE, the quarantine gate and the
    open-delete gate), ascending; counted first and refused past ``cap`` with the exact count, as a text query is.
    Row 1223: ``conds`` are the filters applied beside the query, ANDed in as the browse ANDs them."""
    flt = (text(fo[0]).bindparams(**fo[1]), Article.quarantined.isnot(True), text(_NOT_LEAVING), *conds)
    total = db.query(func.count(Article.id)).filter(*flt).scalar() or 0
    if total > cap:
        raise too_large(total, cap)
    ids = [r[0] for r in db.query(Article.id).filter(*flt).order_by(Article.id).limit(cap + 1)]
    if len(ids) > cap:
        raise too_large(max(db.query(func.count(Article.id)).filter(*flt).scalar() or 0, len(ids)), cap)
    return ids


def explicit_ids(ids: Sequence[int], *, limit: int | None = None) -> list[int]:
    """An explicit id list, refused past the same limit (it is the caller's own set, so it is never cut either)."""
    cap = MAX_ARTICLES if limit is None else limit
    unique = sorted({int(i) for i in ids})
    if len(unique) > cap:
        raise too_large(len(unique), cap, kind="ids")
    return unique


def ids_sha256(ids: Sequence[int]) -> str:
    """Row 1202: the digest of a selection's ids, ascending, comma-joined: what the review showed, as the save checks it."""
    return hashlib.sha256(",".join(str(int(i)) for i in sorted(ids)).encode("ascii")).hexdigest()


def reading_sha256(query: str, reading: dict) -> str:
    """Row 1314: the digest of a search scope's query and how it was read (the manifest's ``reading`` record: NEAR
    distances, added forms, parts searched as typed), as the review showed it and as the save checks it."""
    text = json.dumps({"query": query, "reading": reading}, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def dossier_sha256(block: dict) -> str:
    """Row 1319: the digest of a dossier's block as it is selected (before the manifest writes its country codes in their wire form),
    taken the same way for the review and for the save, so the save signs the dossier reviewed."""
    text = json.dumps(block, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


LISTED_ALL_LEFT_OUT = "listed_all_left_out"

LIST_CHANGED = (
    "refused: the library changed while this was being made (a listed article was removed, set aside or brought back), "
    "so the file would not hold what the review showed. Nothing was written; try again."
)


def gate_listed_ids(db: Session, ids: Sequence[int], *, chunk: int = CHUNK) -> tuple[list[int], dict[str, int]]:
    """Row 1178 (R1097): the listed ids a bundle or appendix may hold, and how many were left out and why.

    A listed article that is set aside (quarantined) or from a source whose delete is open (R856 (4)) is never signed
    or listed: the same gate a search applies. Returns ``(kept, left_out)``; ``left_out`` counts each left-out
    article once, under ``"quarantined"`` first, else ``"source_being_deleted"``. Ids that are not stored articles
    (or are stand-ins) are neither kept nor counted here, as before. Read in chunks; no row is loaded."""
    kept: list[int] = []
    quarantined = leaving = 0
    for start in range(0, len(ids), chunk):
        part = list(ids[start : start + chunk])
        stored = db.query(Article.id, Article.quarantined).filter(Article.id.in_(part), not_a_stand_in_article()).all()
        if not stored:
            continue
        open_q = {i for i, q in stored if q is not True}
        quarantined += len(stored) - len(open_q)
        if open_q:
            ok = {r[0] for r in db.query(Article.id).filter(Article.id.in_(sorted(open_q)), text(_NOT_LEAVING))}
            leaving += len(open_q) - len(ok)
            kept.extend(ok)
    return sorted(kept), {"quarantined": quarantined, "source_being_deleted": leaving}


def listed_all_left_out(left_out: dict[str, int]) -> HTTPException:
    """The refusal when every stored listed article was left out: nothing is signed, and the person is told why."""
    return HTTPException(
        status_code=422,
        detail={
            "reason": LISTED_ALL_LEFT_OUT,
            "quarantined": int(left_out.get("quarantined", 0)),
            "source_being_deleted": int(left_out.get("source_being_deleted", 0)),
            "error": "Every listed article is set aside (quarantined) or from a source being deleted, so nothing is "
                     "left to sign. Nothing was written.",
        },
    )


def iter_articles(
    db: Session, ids: Sequence[int], *, chunk: int = CHUNK, regate: bool = False
) -> Iterator[Article]:
    """The articles for ``ids`` in id order, read ``chunk`` at a time; each chunk leaves the session once consumed.

    Stand-in rows (a repair's placeholders) are left out, as every selection always did. ``regate`` (a
    search's scope, and since row 1178 a listed one) applies both halves of the search's own gate again (``fts._user_gate``: not quarantined, and not of a
    source whose delete is open, R856 (4)), so an article set aside or leaving after the ids were read is not written as
    a match; the caller then sees fewer articles than ids and refuses (:data:`SCOPE_CHANGED`)."""
    for start in range(0, len(ids), chunk):
        if deadline_expired(db):  # row 1525: SQLite is not interrupted between short statements
            raise StatementTimeout("the read of the chosen articles ran past its limit")
        part = list(ids[start : start + chunk])
        q = db.query(Article).filter(Article.id.in_(part), not_a_stand_in_article())
        if regate:
            q = q.filter(Article.quarantined.isnot(True), text(_NOT_LEAVING))
        rows = q.order_by(Article.id).all()
        yield from rows
        for row in rows:
            db.expunge(row)
        del rows


def any_stored(db: Session, ids: Sequence[int], *, chunk: int = CHUNK) -> bool:
    """Whether any of ``ids`` is a stored article (stand-ins left out): one indexed probe per chunk, stopping at the
    first hit, so an empty selection is refused with 404 before a key is made, without reading or counting the rest."""
    for start in range(0, len(ids), chunk):
        part = list(ids[start : start + chunk])
        if db.query(Article.id).filter(Article.id.in_(part), not_a_stand_in_article()).first() is not None:
            return True
    return False
