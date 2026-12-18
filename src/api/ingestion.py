"""
Ingestion API: trigger ethical scraping of a source feed or a single URL.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Endpoints are synchronous (`def`) so they run in Starlette's threadpool: fetching
is blocking, rate-limited I/O and must not block the event loop. A single module
level EthicalFetcher is shared so per-host rate-limit / robots state persists
across requests.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from src.api.body_media import MULTIPART, require_media_type
from src.database.models import Source
from src.database.session import get_db
from src.database.source_lookup import source_for_domain
from src.database.stand_in import not_a_stand_in_source
from src.ingest import EthicalFetcher  # noqa: F401 (kept for type/back-compat)
from src.ingest.email import (
    EMAIL_CANONICAL_HI,
    EMAIL_CANONICAL_LO,
    MailboxServerError,
    MailboxTlsRefusal,
    NewsletterRemovalStopped,
    attached_newsletter_clause,
    count_imported_newsletters,
    delete_imported_newsletters,
    fetch_imap,
    fetch_mailbox,
    ingest_emails,
)
from src.ingest.pipeline import ingest_source, ingest_url
from src.ingest.seed_sources import seed_default_sources
from src.jobs.background import BackgroundJob, register_job
from src.monitoring.secret_scrub import UNREADABLE_TEXT, http_detail, scrub_and_reraise
from src.safety.fetcher import following_fetcher

_LOG = logging.getLogger("api.ingestion")

router = APIRouter(prefix="/api", tags=["ingestion"])

# No module-level fetcher. One built at import time read the safety settings before an
# encrypted store was unlocked -- their defaults, i.e. direct -- and never saw protected
# mode afterwards. ``following_fetcher`` keeps one across requests (robots cache and
# per-host politeness) and rebuilds it when the transport setting changes.


def get_fetcher() -> EthicalFetcher:
    """Dependency returning the shared fetcher (overridable in tests)."""
    return following_fetcher("ingestion")


class IngestUrlRequest(BaseModel):
    source_id: int
    url: str


class BatchIngestRequest(BaseModel):
    source_ids: list[int]


class IngestEmailRequest(BaseModel):
    host: str
    user: str
    password: str
    folder: str = "INBOX"
    limit: int = 50
    use_ssl: bool = True


def _get_source(db: Session, source_id: int) -> Source:
    source = db.query(Source).filter_by(id=source_id).filter(not_a_stand_in_source()).first()  # a repair's stand-in is not a source
    if source is None:
        raise HTTPException(status_code=404, detail=f"Source id {source_id} not found.")
    return source


@router.post("/sources/seed-defaults")
def seed_defaults_endpoint(db: Session = Depends(get_db)) -> dict:
    """Register the curated starter sources (idempotent; nothing is fetched)."""
    result = seed_default_sources(db)
    return {"seeded": result}


@router.post("/sources/{source_id}/ingest")
def ingest_source_endpoint(
    source_id: int,
    db: Session = Depends(get_db),
    fetcher: EthicalFetcher = Depends(get_fetcher),
) -> dict:
    """Ingest a source's RSS/Atom feed through the ethical fetch path.

    Returns a tally of outcomes (stored / duplicate / blocked_robots / ...).
    """
    source = _get_source(db, source_id)
    if not source.rss_url:
        raise HTTPException(
            status_code=400,
            detail=f"Source '{source.name}' has no rss_url; use POST /api/ingest for single URLs.",
        )
    tally = ingest_source(db, source, fetcher=fetcher)
    return {"source_id": source_id, "source": source.name, "tally": tally}


@router.post("/sources/ingest-batch")
def ingest_batch_endpoint(
    req: BatchIngestRequest,
    db: Session = Depends(get_db),
    fetcher: EthicalFetcher = Depends(get_fetcher),
) -> dict:
    """Fetch the RSS/Atom feeds of many sources in one run (the batch picker).

    Best-effort: each selected source is fetched through the same ethical path
    (robots fail-closed, rate-limited) and reported individually — one bad feed
    never aborts the batch. Bounded to 50 sources per call so a click can't kick
    off an unbounded crawl; sources without a feed are skipped with a clear status.
    Synchronous (runs in the threadpool); a queued/background variant is a future
    step for very large batches.

    Airplane mode: a feed the kill switch refused still runs through the pipeline, so it counts in
    ``ingested`` and its tally is all zeros; what tells it apart is ``skipped_offline: 1`` in that tally,
    summed into ``aggregate`` (absent when nothing was refused). The picker reads it to say "not fetched".
    """
    ids = list(dict.fromkeys(req.source_ids))[:50]  # de-dup, cap
    if not ids:
        raise HTTPException(status_code=400, detail="No source_ids provided.")
    results: list[dict] = []
    aggregate: dict[str, int] = {}
    ingested = 0
    for sid in ids:
        source = db.query(Source).filter_by(id=sid).filter(not_a_stand_in_source()).first()
        if source is None:
            results.append({"source_id": sid, "status": "not_found"})
            continue
        if not source.rss_url:
            results.append({"source_id": sid, "source": source.name, "status": "no_feed"})
            continue
        try:
            tally = ingest_source(db, source, fetcher=fetcher)
            results.append(
                {"source_id": sid, "source": source.name, "status": "ok", "tally": tally}
            )
            ingested += 1
            for k, v in tally.items():
                if isinstance(v, int):
                    aggregate[k] = aggregate.get(k, 0) + v
        except Exception as exc:  # noqa: BLE001 - one bad feed must not abort the batch
            db.rollback()
            results.append(
                {"source_id": sid, "source": source.name, "status": "error", "detail": http_detail(exc)}
            )
    return {"requested": len(ids), "ingested": ingested, "aggregate": aggregate, "results": results}


@router.post("/sources/{source_id}/ingest-email")
def ingest_email_endpoint(
    source_id: int,
    req: IngestEmailRequest,
    db: Session = Depends(get_db),
) -> dict:
    """Fetch emails from an IMAP mailbox and fold them into the corpus.

    Credentials are used transiently (not stored). Emails become searchable
    Article rows under the given source. Single-user, loopback-only by design.
    """
    source = _get_source(db, source_id)
    # The mailbox password typed into this request is held by no net (it is not the store's passphrase), and a mail library's
    # exception is the server's own chatter, one line from echoing what it was sent: whatever leaves the block is a
    # ``RuntimeError`` carrying the class and the message with the password out of them (every shape), and the record of the
    # failure is written the same way. An ``HTTPException`` is the framework's own answer and passes as it is.
    with scrub_and_reraise(_LOG, "ingest-email fetch failed", req.password):
        try:
            raws = fetch_imap(
                req.host,
                req.user,
                req.password,
                folder=req.folder,
                limit=req.limit,
                use_ssl=req.use_ssl,
            )
        except RuntimeError as exc:  # the airplane-mode refusal (ruling #11 kill-switch gate)
            raise HTTPException(status_code=409, detail=http_detail(exc, "", req.password, withheld=UNREADABLE_TEXT)) from None
        except (MailboxTlsRefusal, MailboxServerError) as exc:
            # R650/R651: no checked TLS (a bad certificate, no STARTTLS); R653: the server's own error reply, in fixed words. Either
            # way the mail server's fault, not ours.
            raise HTTPException(status_code=502, detail=http_detail(exc, "", req.password, withheld=UNREADABLE_TEXT)) from None
    tally = ingest_emails(db, source, raws)
    return {
        "source_id": source_id,
        "source": source.name,
        "fetched": len(raws),
        "stopped_by_airplane_mode": bool(getattr(raws, "stopped", False)),  # R640
        "tally": tally,
    }


# A single dedicated, FILTERABLE provenance bucket for locally-imported .eml
# newsletters (email-vs-web stays separable, like the DDG-discovered class). It is
# DISABLED so the scheduler never touches it — these articles arrive ONLY by explicit
# local file import, never the network. (Per-publisher eTLD+1 source resolution — the
# S2 design — is a deliberate follow-up; v1 never fuzzy-merges, the conservative call.)
_NEWSLETTER_DOMAIN = "newsletters.import.local"
_NEWSLETTER_NAME = "Imported newsletters (.eml)"

# Content-provenance S1: the ingest channel is an ASSERTED FACT (this path IS the
# newsletter channel), so stamp it — never the Source.source_type default "news",
# which mislabelled every imported newsletter as news. A newsletter is a CHANNEL,
# not a credibility judgement. Both the .eml and the mailbox paths are this channel.
_IMPORT_SOURCE_TYPE = "newsletter"


def _ensure_import_source(db: Session, *, domain: str, name: str) -> Source:
    """Get-or-create a local import source, stamping the newsletter provenance and
    self-healing any pre-existing row that still carries the mislabelled default
    (deterministic, idempotent, no migration)."""
    src = source_for_domain(db, domain)
    if src is None:
        src = Source(
            name=name, domain=domain, enabled=False, source_type=_IMPORT_SOURCE_TYPE
        )
        db.add(src)
        db.commit()
        db.refresh(src)
    elif src.source_type != _IMPORT_SOURCE_TYPE:
        src.source_type = _IMPORT_SOURCE_TYPE  # backfill a source created before S1
        db.commit()
        db.refresh(src)
    return src


def _get_newsletter_source(db: Session) -> Source:
    return _ensure_import_source(db, domain=_NEWSLETTER_DOMAIN, name=_NEWSLETTER_NAME)


@router.get("/newsletters/publisher-preview")
def newsletter_publisher_preview(db: Session = Depends(get_db)) -> dict:
    """Which publisher each imported newsletter WOULD be filed under.

    A PREVIEW, not an action: the 2026-06-15 ruling pairs silent auto-attach with
    an import UI that announces it and an undo for the automated attaches, so the
    attach is not wired until those exist. This endpoint runs the real resolver
    over the newsletters already in the corpus so the decision can be reviewed
    against evidence rather than described -- and so the resolver has a caller
    that is not a test.

    Loopback and read-only: no write, no network (the Public Suffix List is a
    vendored snapshot). A plain ``def`` so the DB work runs in the threadpool
    rather than freezing the single event loop.
    """
    from src.ingest.newsletter_source import resolution_preview

    return resolution_preview(db)


@router.get("/newsletters/attach/summary")
def newsletter_attach_summary(db: Session = Depends(get_db)) -> dict:
    """What the auto-attach has ACTUALLY done to this corpus, so it can be reviewed and undone.

    The import screen announces a single run; this answers the question a user has a week
    later, on a page they did not have open at the time: where did my newsletters go, and can
    I put them back? Read-only, loopback, no network.

    Grouped by destination source, counts only. Sorted by size then name, so the answer is
    stable between calls rather than reordering under the reader.
    """
    from src.api.heavy import guarded_read

    def _not_counted(_exc: BaseException) -> dict:
        # Not a zero: the read ran out of time or the server was at its heavy-read limit. The page says "not counted".
        return {"attached": None, "counted": False, "groups": [], "method": _ATTACH_METHOD, "caveat": _ATTACH_CAVEAT}

    # Row 788: under the statement deadline the other heavy reads use (60 s unless configured), one at a time, so this read
    # can no longer hold a connection for minutes.
    return guarded_read(
        db, "newsletter-attach-summary", lambda: _attach_summary(db), on_timeout=_not_counted, on_busy=_not_counted
    )


#: Every article the newsletter import stores has ``canonical_url = "imap:<message id>"`` (``src.ingest.email``, since the
#: first version of that import, and a merge carries the column as it is), and that import is the only writer of
#: ``newsletter_attached_via``. So the attached articles are all inside this range of the EXISTING canonical-URL index.
#: Defined once, beside the import that writes it (row 797 reads the same range).
_EMAIL_CANONICAL_LO = EMAIL_CANONICAL_LO
_EMAIL_CANONICAL_HI = EMAIL_CANONICAL_HI


def _attached_rows(db: Session) -> list[tuple[int, str, int]]:
    """``(source_id, attached_via, articles)`` for the automatically filed newsletters.

    Row 788. ``newsletter_attached_via`` has no index, and the statement that filtered on it alone walked every article row,
    each carrying its text: field diagnostics measured 19.6 minutes for one call on a store of 33 GB and 5.4 s on one of
    1,300 articles, at every opening of Settings. No index can be added before the next schema change, so the read is bounded
    by an index that exists: the range of ``idx_article_canonical_url`` that holds the imported e-mails. Only those rows are
    visited (they are still whole article rows: the cost follows the number of imported newsletters, not the corpus).
    No ``GROUP BY`` in SQL: with one the planner may walk the whole source index for its order; the groups are counted here.

    LIMIT, stated: an article carrying ``newsletter_attached_via`` whose canonical URL does not start with ``imap:`` would
    not be counted. Nothing in the tree writes such a row (``tests/test_newsletter_attach_summary_row788.py`` holds the
    import to it).
    """
    from collections import Counter

    from src.database.models import Article

    counts: Counter = Counter()
    found = db.query(Article.source_id, Article.newsletter_attached_via).filter(
        Article.canonical_url >= _EMAIL_CANONICAL_LO,
        Article.canonical_url < _EMAIL_CANONICAL_HI,
        Article.newsletter_attached_via.isnot(None),
    )
    for sid, via in found.yield_per(5000):
        counts[(sid, via)] += 1
    return [(sid, via, n) for (sid, via), n in counts.items()]


def _attach_summary(db: Session) -> dict:
    rows = _attached_rows(db)
    if not rows:
        return {
            "attached": 0,
            "counted": True,
            "groups": [],
            "method": _ATTACH_METHOD,
            "caveat": _ATTACH_CAVEAT,
        }
    names = {
        int(s.id): (s.name, s.domain, bool(s.enabled))
        for s in db.query(Source).filter(Source.id.in_({int(r[0]) for r in rows if r[0]}))
    }
    groups = []
    for sid, via, n in rows:
        name, domain, enabled = names.get(int(sid), (None, None, None))
        action, _, basis = (via or "").partition(":")
        groups.append({
            "source_id": int(sid),
            "source_name": name,
            "source_domain": domain,
            "source_enabled": enabled,
            "action": action,
            "basis": basis or None,
            "articles": int(n),
        })
    groups.sort(key=lambda g: (-int(g["articles"] or 0), str(g["source_domain"] or "")))
    return {
        "attached": sum(g["articles"] for g in groups),
        "counted": True,
        "groups": groups,
        "method": _ATTACH_METHOD,
        "caveat": _ATTACH_CAVEAT,
    }


@router.post("/newsletters/attach/undo")
def newsletter_attach_undo(db: Session = Depends(get_db)) -> dict:
    """Put every AUTOMATICALLY attached newsletter back in the import bucket.

    THE RULED HALF OF THE ATTACH. The 2026-06-15 ruling pairs the silent auto-attach with an
    import UI that announces it and an undo for the automated attaches; this is that undo, and
    it is why the attach was allowed to ship at all.

    EXACT, AND NARROW BY CONSTRUCTION. It moves only rows carrying
    ``newsletter_attached_via`` -- the column nothing else in the tree writes -- so an article
    a person filed by hand is untouched, as is every newsletter the ladder refused (those
    never left the bucket). Restoring means BOTH halves: the article returns to the bucket AND
    the column is cleared, so a second undo is a no-op rather than a second move.

    A source this feature CREATED and that is now empty is deleted; one that existed before is
    never touched however empty it ends up, because deleting a source the operator configured
    would be a second, unasked-for change riding along with the undo. "Created by this
    feature" is READ, not guessed: the ladder records ``new-email-source`` only when it had to
    create the source, and ``attach-exact`` / ``attach-alias`` only when it matched one that
    was already there. So a source with even one exact/alias article demonstrably pre-existed,
    whatever its flags say -- which matters, because "disabled + newsletter + now empty" is a
    shape a user's own source can have, and a heuristic would have deleted theirs.

    Local-only and reversible in the sense that matters: re-importing the same .eml files
    re-runs the ladder and re-attaches them.

    SHARED FILE ONLY (row 409). The articles moved back are the shared file's. With corpus segment
    files registered, an attached article inside a segment is neither moved nor counted, so the
    restore is not exact then: ``segments_not_read`` says how many segment files were not read
    (0: the restore is exact; None: the registry could not be read). A created source is deleted
    only when no corpus file holds an article of it; one that is kept is listed in ``sources_kept``
    with why: "has_articles", or "unknown" -- not settled, so kept: a segment that could not be
    read, the shared file busy past the wait, a registry that changed, a segment lock that was
    lost, a delete already in progress for that source, a segment row other than an article
    that names it, or a failed write. All or nothing per undo: one failure (other than a delete
    in progress for one source, or a segment row naming one source) keeps every created source
    "unknown".
    """
    from src.database.models import Article
    from src.database.segment_delete import delete_sources_if_empty, segments_to_reach
    from src.database.writer import connection_first, write_lock

    bucket = _get_newsletter_source(db)
    try:
        segments_not_read: int | None = len(segments_to_reach(db))
    except Exception:  # noqa: BLE001 - not known: said as None, never as 0
        db.rollback()  # the failed read only: nothing was written
        segments_not_read = None
    # Row 797: the attached articles through the e-mail range of the canonical-URL index, not a walk of every article row on
    # the unindexed column (attached_newsletter_clause states the one limit). Which rows move is unchanged.
    rows = db.query(Article.id, Article.source_id, Article.newsletter_attached_via).filter(
        attached_newsletter_clause()
    ).all()
    if not rows:
        return {"restored": 0, "sources_emptied": 0, "sources_deleted": [], "sources_kept": [],
                "segments_not_read": segments_not_read, "bucket": bucket.domain}

    touched_source_ids = {int(sid) for _aid, sid, _via in rows if sid is not None}
    # A source is ours to delete only if EVERY article we are taking out of it got there by
    # the ladder's create rung. One exact/alias article proves the source was already there.
    ladder_created = {
        sid for sid in touched_source_ids
        if all(
            (via or "").startswith("new-email-source")
            for _aid, s, via in rows if s is not None and int(s) == sid
        )
    }
    art_ids = [int(aid) for aid, _sid, _via in rows]
    connection_first(db)  # the connection, then the gate (writer.connection_first)
    with write_lock():
        for lo in range(0, len(art_ids), 900):  # under SQLite's 999-variable cap
            chunk = art_ids[lo : lo + 900]
            db.query(Article).filter(Article.id.in_(chunk)).update(
                {"source_id": bucket.id, "newsletter_attached_via": None},
                synchronize_session=False,
            )
        db.commit()

    # Row 429: the "no article left" check and the delete run under ONE hold of the gate. Deleting a source cascades to its
    # articles and their keyword mentions without moving the keyword counters, so an import attaching an article between
    # an ungated check and the flush would have been deleted with the source and left the counters counting it.
    # Row 409 (5): "no article left" means none in ANY corpus file, read with every file locked (delete_sources_if_empty);
    # a file that cannot be read keeps the source. Every touched source is checked, so "emptied" counts only the ones
    # that are empty everywhere.
    others = touched_source_ids - {int(bucket.id)}
    domains = {int(i): d for i, d in db.query(Source.id, Source.domain).filter(Source.id.in_(sorted(others)))}

    def _ours(s: Source) -> bool:
        # enabled / source_type are belt-and-braces beside the recorded fact above: if either
        # ever disagrees with `new-email-source`, something else has edited the source and it
        # is no longer purely ours to remove. Read under the locks.
        return int(s.id) in ladder_created and not s.enabled and s.source_type == _IMPORT_SOURCE_TYPE

    found = delete_sources_if_empty(db, others, may_delete=_ours)
    deleted = [domains.get(sid, "") for sid in sorted(found) if found[sid] == "deleted"]
    kept = [{"id": sid, "reason": found[sid]} for sid in sorted(found)
            if sid in ladder_created and found[sid] in ("has_articles", "unknown")]

    # The bulk UPDATE bypassed index_article's per-source counter maintenance, so the
    # denormalised Source.article_count is now stale for both ends of every move.
    from src.analytics.store import reconcile_source_counters

    reconcile_source_counters(db)
    return {
        "restored": len(art_ids),
        "sources_emptied": sum(1 for r in found.values() if r in ("deleted", "empty")),
        "sources_deleted": deleted,
        "sources_kept": kept,
        "segments_not_read": segments_not_read,
        "bucket": bucket.domain,
    }


_ATTACH_METHOD = (
    "the ruled publisher ladder run at import time: a Public Suffix List eTLD+1 (with the "
    "platform inversion applied first) matched against your existing sources by exact domain, "
    "then by the alias map, else registered as a new DISABLED email source. Deterministic or "
    "refused -- no fuzzy matching, no string similarity, and a refusal leaves the newsletter "
    "in the import bucket"
)
_ATTACH_CAVEAT = (
    "this is a PLACEMENT, not a judgement about the publisher: it says a newsletter was sent "
    "from a domain your corpus already tracks, never that the two are equally reliable. Undo "
    "restores every automatic placement exactly, and touches nothing you filed yourself"
)


# Starlette's MultiPartParser defaults to max_files=1000, so a selection of ~1300
# .eml files returned HTTP 400 "Too many files" (maintainer field test 2026-06-20).
# We parse the form ourselves with a higher cap for this local, single-user upload.
# A TRULY huge set (20 GB+) is the server-side folder-import job's job; this upload
# path comfortably handles thousands.
_MAX_UPLOAD_FILES = 5000

# E4 (audit of 0.5.0, 2026-10-26): the upload used to read every .eml whole into one list before
# parsing any, so the request's memory was the sum of every file plus the parse of the largest.
# MEASURED (parse_email on one message with a base64 attachment, fresh process, peak RSS above the
# bytes already read): 1.3 MiB -> +10 MiB, 25.6 MiB -> +200 MiB, 50.9 MiB -> +397 MiB, 101.6 MiB
# -> +791 MiB, i.e. the parse holds about 7.8x the message on top of the message itself (synthetic
# messages shaped like a newsletter with one large attachment; no real mail corpus exists to measure).
#
# _MAX_EML_BYTES protects the single worker's memory while ONE message is parsed: 36 MiB is above
# the largest message the common providers carry (Gmail and Yahoo 25 MiB, Outlook.com about 34 MB,
# Exchange Online's default about 35 MB), and the parse of one at the cap holds about 281 MiB. A
# file over it is skipped without being read and counted in the tally (``skipped_oversize``, shown
# in the import result); folder import is the path for a message that size.
# _EML_BATCH_BYTES protects the same memory across files: messages are read and stored in rounds
# whose held bytes stay under it, so a thousand ordinary newsletters no longer sit in memory at once.
# Worst case for one round: 64 MiB held + the parse of a message at the cap (36 MiB x 7.8 = about
# 281 MiB) = about 345 MiB, plus up to 36 MiB for the next file's read before it is stored.
# That also answers the "total byte budget" the audit asked for: memory is bounded by this round
# size, not by the upload, so no cap on the upload's total is needed (a 1.5 GB import of 5,000
# ordinary newsletters is legitimate and is not refused). What the request body costs on disk
# (Starlette spools file parts to a temporary file) is outside this bound and is a stated limit.
_MAX_EML_BYTES = 36 * 1024 * 1024
_EML_BATCH_BYTES = 64 * 1024 * 1024

# The one body encoding the two uploads read (R663): every caller sends FormData.
_UPLOAD_MEDIA_TYPES = frozenset({MULTIPART})


def _upload_size(f: Any) -> int:
    """The spooled size of an uploaded file, without reading it."""
    size = getattr(f, "size", None)
    if isinstance(size, int):
        return size
    inner = f.file
    here = inner.tell()
    inner.seek(0, 2)
    end = inner.tell()
    inner.seek(here)
    return end


@router.post("/newsletters/import")
async def import_newsletters(request: Request, db: Session = Depends(get_db)) -> dict:
    """Import local ``.eml`` newsletter files into the unified corpus, ANONYMISED at
    ingest. **ZERO network**: each file is parsed, de-tracked and stored locally —
    nothing is ever fetched (tracker pixels / wrapped links are NEVER followed, so an
    import can never confirm an open or a click). The recipient is never stored; the
    returned tally reports exactly what anonymisation stripped (recipient echoes
    redacted, tracker query-params removed, server-side tracker wrappers flagged) so
    the user sees it honestly. Local-only, single-user, loopback by design.

    The form is parsed with ``max_files`` raised above Starlette's 1000 default so a
    large selection no longer 400s; a truly huge set should use the folder import.
    Anything but ``multipart/form-data`` (or no body) is a 415 before the form is read
    or the source row is created (R663).
    """
    require_media_type(request, _UPLOAD_MEDIA_TYPES)
    try:
        form = await request.form(max_files=_MAX_UPLOAD_FILES, max_fields=_MAX_UPLOAD_FILES + 100)
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Too many files in one upload (cap {_MAX_UPLOAD_FILES}). For a very large "
                f"set, import from a folder instead. ({http_detail(exc)})"
            ),
        ) from exc
    from starlette.datastructures import UploadFile

    # isinstance rather than hasattr("filename"): the same set of objects (only
    # UploadFile has that attribute), and it narrows the UploadFile | str union
    # for the .read() below.
    files = [v for v in form.getlist("files") if isinstance(v, UploadFile)]
    emls = []
    skipped_non_eml = 0
    for f in files:
        name = (getattr(f, "filename", "") or "").lower()
        if not name.endswith(".eml"):
            skipped_non_eml += 1
            continue
        emls.append(f)
    # Fail closed per file: a file over the cap is never read, parsed or stored, and is COUNTED
    # (tally["skipped_oversize"]) so the person is told; the rest of the upload still imports. Only
    # its NAME is ever in play, the body is not looked at or logged.
    skipped_oversize = 0
    keep = []
    for f in emls:
        if _upload_size(f) > _MAX_EML_BYTES:
            skipped_oversize += 1
        else:
            keep.append(f)
    emls = keep
    # Heavy sync work (parse + anonymise + index_article per message) runs OFF the
    # event loop -- this is an async def handler, so without this a multi-thousand-
    # message import freezes the single-worker server for its whole duration (the
    # same async-def-doing-sync-work family already fixed for unlock/restore-preview/
    # /api/articles; the sibling upload_pdfs handler already does this correctly).
    #
    # S3.6 (2026-09-07) closed the two SMALL uses the 2026-07-17 fix left behind. They
    # are one row each, which is why they read as harmless -- but get-or-create COMMITS,
    # and a commit on the event loop waits for the single-writer gate like any other:
    # under a held gate (measured at 6,236 s of wait in the field) it blocks every
    # request in the process, from a one-row insert. The rollback is the same call on
    # the error path. The rule this slice ships is the simple one a guard can hold the
    # line on -- the session is NEVER touched on the loop -- not "only the big ones".
    from starlette.concurrency import run_in_threadpool

    source = await run_in_threadpool(_get_newsletter_source, db)
    tally: dict[str, int] = {}

    async def _store(raws: list[bytes]) -> None:
        try:
            got = await run_in_threadpool(ingest_emails, db, source, raws)
        except Exception as exc:  # ingest_emails is total; never let storage escape as a raw 500
            await run_in_threadpool(db.rollback)
            raise HTTPException(
                status_code=500,
                detail=http_detail(exc, "Newsletter import failed while storing: "),
            ) from exc
        for key, count in got.items():
            tally[key] = tally.get(key, 0) + count

    pending: list[bytes] = []
    held = 0
    for f in emls:
        try:
            data = await f.read(_MAX_EML_BYTES + 1)
        except Exception:
            skipped_non_eml += 1
            continue
        if len(data) > _MAX_EML_BYTES:
            skipped_oversize += 1  # cannot happen after the size check above; counted, never parsed
            continue
        if pending and held + len(data) > _EML_BATCH_BYTES:
            await _store(pending)
            pending, held = [], 0
        pending.append(data)
        held += len(data)
    if pending or not tally:
        await _store(pending)
    tally["skipped_non_eml"] = skipped_non_eml
    tally["skipped_oversize"] = skipped_oversize
    return {
        "source": source.name,
        "source_id": source.id,
        "received": len(files),
        "max_eml_bytes": _MAX_EML_BYTES,
        "tally": tally,
    }


class RemoveNewslettersBody(BaseModel):
    confirm: bool = False


@router.get("/newsletters/imported-count")
def imported_newsletters_count(db: Session = Depends(get_db)) -> dict:
    """How many imported-newsletter articles the live corpus holds (drives the confirm
    preview + showing the maintenance button only when there is something to remove)."""
    return {"count": count_imported_newsletters(db)}


@router.post("/newsletters/remove-imported")
def remove_imported_newsletters(
    body: RemoveNewslettersBody, db: Session = Depends(get_db)
) -> dict:
    """Remove ALL imported-newsletter (.eml + mailbox) articles from the LIVE corpus.

    The "replace the faulty ones" loop: restore is additive-only, so excluding
    newsletters from a backup never purges the live corpus — this does. Deletes the
    newsletter-source articles AND every dependent row, leaving the (empty) source rows
    so a future clean re-import re-attaches. Reversible ONLY via a prior backup — the UI
    nudges "back up first" and requires an explicit confirm. Local-only, no network.

    A removal that fails partway answers 500 in the removal's own fixed words, naming how many articles are removed and how many
    are left (queue item 58), never a bare 500: the chunks before the failure are removed whole, the rest untouched.
    """
    if not body.confirm:
        raise HTTPException(status_code=400, detail="confirm:true is required")
    from src.ingest.email import NEWSLETTERS_IN_PARTS, newsletters_in_parts

    if newsletters_in_parts(db):  # row 1081 (R1040): never a removal that reaches the main part alone in silence
        raise HTTPException(status_code=409, detail=NEWSLETTERS_IN_PARTS)
    try:
        result = delete_imported_newsletters(db)
    except NewsletterRemovalStopped as stop:
        raise HTTPException(status_code=500, detail=http_detail(stop)) from None
    return {"removed": True, **result}


# --------------------------------------------------------------------------- #
# Local PDF-document import (mirrors the .eml importer): bring your own PDFs into
# the corpus as Articles. ZERO network — each file is extracted + stored locally.
# A scanned / encrypted / mis-decoded PDF is SKIPPED with an honest reason and
# stores NOTHING (never a fabricated body). Dedup by content hash ⇒ idempotent.
# --------------------------------------------------------------------------- #
_MAX_PDF_UPLOAD_FILES = 2000
_MAX_PDF_BYTES = 200 * 1024 * 1024  # per-file bound so one huge upload can't OOM the worker


@router.post("/documents/pdf/upload")
async def upload_pdfs(request: Request, db: Session = Depends(get_db)) -> dict:
    """Import local PDF files into the unified corpus. ZERO network: each PDF is
    parsed and its text extracted locally (nothing is ever fetched). A scanned /
    encrypted / mis-decoded PDF is SKIPPED with an honest reason and stores NOTHING.
    Dedup is by content hash, so re-importing the same document is idempotent.
    Anything but ``multipart/form-data`` (or no body) is a 415 before the form is read (R663)."""
    require_media_type(request, _UPLOAD_MEDIA_TYPES)
    from starlette.concurrency import run_in_threadpool
    from starlette.datastructures import UploadFile

    from src.ingest.pdf import looks_like_pdf
    from src.ingest.pdf_import import ingest_pdf_blobs

    try:
        form = await request.form(
            max_files=_MAX_PDF_UPLOAD_FILES, max_fields=_MAX_PDF_UPLOAD_FILES + 100
        )
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Too many files in one upload (cap {_MAX_PDF_UPLOAD_FILES}). For a very "
                f"large set, import from a folder instead. ({http_detail(exc)})"
            ),
        ) from exc
    blobs: list[tuple[str, bytes]] = []
    skipped_non_pdf = 0
    for f in form.getlist("files"):
        if not isinstance(f, UploadFile):
            continue
        name = f.filename or ""
        try:
            # Bounded read (cap+1): a file over the cap materialises only cap+1 bytes,
            # then is skipped — one huge upload can't balloon RAM on the single worker.
            data = await f.read(_MAX_PDF_BYTES + 1)
        except Exception:
            skipped_non_pdf += 1
            continue
        if len(data) > _MAX_PDF_BYTES:
            skipped_non_pdf += 1  # oversize — honest skip, never a crash
            continue
        if not name.lower().endswith(".pdf") and not looks_like_pdf(data):
            skipped_non_pdf += 1
            continue
        blobs.append((name, data))
    # Heavy sync work (extract + index_article per file) runs OFF the event loop so a
    # multi-PDF import never freezes the single-worker server.
    tally = await run_in_threadpool(ingest_pdf_blobs, db, blobs)
    tally["skipped_non_pdf"] = skipped_non_pdf
    return {"received": len(blobs) + skipped_non_pdf, "tally": tally}


@router.get("/documents/pdf/imported-count")
def imported_pdfs_count(db: Session = Depends(get_db)) -> dict:
    """How many imported-PDF articles the corpus holds (drives the UI)."""
    from src.ingest.pdf_import import count_imported_pdfs

    return {"count": count_imported_pdfs(db)}


class PdfFolderBody(BaseModel):
    folder: str


@router.post("/documents/pdf/import-folder")
def import_pdf_folder(body: PdfFolderBody, db: Session = Depends(get_db)) -> dict:
    """Import every PDF under a server-side folder path (bounded, best-effort).

    ZERO network (local disk read). Heavy work runs off the event loop. 400 on a
    folder that does not exist. A very large tree is the future folder-import JOB's
    job (pausable + task-manager-visible, the .eml pattern) — this bounded pass
    handles an operator-chosen directory now.

    S3.6: a plain ``def``, not ``async def`` + ``run_in_threadpool``. Its two siblings
    above MUST be async -- they await the upload stream -- but this one takes a JSON
    body, so it never needed the loop at all: the old shape started on the loop only to
    bounce straight back off it. Starlette runs a sync path operation in its threadpool,
    which is the same place the work ran before and one hop closer."""
    import os

    from src.ingest.pdf_import import ingest_pdf_directory

    folder = (body.folder or "").strip()
    if not folder or not os.path.isdir(folder):
        raise HTTPException(status_code=400, detail=f"Not a folder: {folder!r}")
    tally = ingest_pdf_directory(db, folder)
    return {"folder": folder, "tally": tally}


# --------------------------------------------------------------------------- #
# Server-side .eml FOLDER import as a pausable, task-manager-visible job (§2.B):
# the 20 GB+ case the small-file upload can't handle. Zero network (local disk).
# --------------------------------------------------------------------------- #
class FolderImportBody(BaseModel):
    folder: str


@router.post("/newsletters/import-folder")
def start_folder_import(body: FolderImportBody) -> dict:
    """Start importing every ``.eml`` under a server-side folder path as a background
    job (pausable, visible in the task manager). 400 on a bad folder; 409 if one runs."""
    from src.ingest.import_job import get_import_manager

    try:
        return get_import_manager().start(body.folder)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc


@router.get("/newsletters/import-folder/status")
def folder_import_status() -> dict:
    """Live state of the (single) folder-import job — for the UI + /api/jobs."""
    from src.ingest.import_job import get_import_manager

    return get_import_manager().status()


@router.post("/newsletters/import-folder/{action}")
def folder_import_action(action: str) -> dict:
    """Pause / resume / cancel the running folder import."""
    from src.ingest.import_job import get_import_manager

    mgr = get_import_manager()
    if action == "pause":
        mgr.pause()
    elif action == "resume":
        try:
            return mgr.resume()
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=http_detail(exc)) from exc
    elif action == "cancel":
        mgr.cancel()
    else:
        raise HTTPException(status_code=404, detail=f"unknown action {action}")
    return mgr.status()


# A dedicated, FILTERABLE provenance bucket for LIVE mailbox (IMAP/POP3) imports —
# DISTINCT from the file-.eml bucket so live-vs-file provenance stays separable (the
# ledger's email-vs-web separability principle). DISABLED: the scheduler never touches
# it; mail arrives only by explicit, consented pull.
_MAILBOX_DOMAIN = "mailbox.import.local"
_MAILBOX_NAME = "Imported mailbox (IMAP/POP3)"


def _get_mailbox_source(db: Session) -> Source:
    # A pulled mailbox is the same newsletter CHANNEL (content-provenance S1);
    # stamp + self-heal so it is never mislabelled "news".
    return _ensure_import_source(db, domain=_MAILBOX_DOMAIN, name=_MAILBOX_NAME)


class MailboxFetchRequest(BaseModel):
    protocol: str = "imap"  # "imap" | "pop3"
    host: str
    user: str
    password: str
    port: int = 0  # 0 = protocol default (993/995 SSL, 143/110 plain)
    folder: str = "INBOX"  # IMAP only
    limit: int = 50
    use_ssl: bool = True


_MAILBOX_DISCLOSURE = (
    "Pulled live from your mailbox over TLS (the server's certificate is checked; "
    "an API call that turns TLS-at-once off gets a STARTTLS upgrade, checked the "
    "same way, or a refusal, so your password is never sent unencrypted) and "
    "anonymised at ingest: the "
    "recipient is never stored, no raw message is retained, tracking links are "
    "de-toxed and never followed. Your IP is visible to the mail provider (not "
    "via Tor). Stored under a disabled, filterable 'mailbox' source."
)


def _mailbox_pull_worker(
    ctx,
    *,
    protocol: str,
    host: str,
    user: str,
    password: str,
    port: int,
    folder: str,
    limit: int,
    use_ssl: bool,
) -> dict:
    """Fetch + anonymise-at-ingest, off the request thread. Opens its OWN session."""
    from src.database.session import session_scope

    kwargs: dict = {"limit": limit, "use_ssl": use_ssl}
    if port:
        kwargs["port"] = port
    if protocol == "imap":
        kwargs["folder"] = folder
    ctx.set_progress(detail=f"connecting to {host} over {protocol.upper()}")
    try:
        raws = fetch_mailbox(protocol, host, user, password, **kwargs)
    except Exception as exc:
        # Never let the password reach a job status. ``BackgroundJob.status()`` does not expose the worker's kwargs, so the
        # credential itself stays on the thread, but it DOES expose ``error``, and a mail library's exception is the server's
        # own protocol chatter, which is one server bug away from echoing the line it was sent. ``/api/jobs`` is
        # unauthenticated (loopback-only, and that is the boundary, not an excuse), so the message is scrubbed at the point
        # it is captured, in every shape the password is written in, rather than trusted not to contain it.
        raise RuntimeError(
            "mailbox fetch failed: "
            + http_detail(exc, "", password)
        ) from None
    ctx.set_progress(done=0, total=len(raws), detail=f"anonymising {len(raws)} message(s)")
    with session_scope() as db:
        source = _get_mailbox_source(db)
        tally = ingest_emails(db, source, raws)
        out = {
            "source": source.name,
            "source_id": source.id,
            "protocol": protocol,
            "fetched": len(raws),
            # R640: airplane mode engaged during the pull. "fetched" is then what came before the Stop, never the mailbox's size.
            "stopped_by_airplane_mode": bool(getattr(raws, "stopped", False)),
            "tally": tally,
            "disclosure": _MAILBOX_DISCLOSURE,
        }
    ctx.set_progress(
        done=len(raws),
        total=len(raws),
        detail=("stopped: airplane mode was engaged during the pull; the messages fetched before it are kept"
                if getattr(raws, "stopped", False) else "done"),
    )
    return out


# A live mailbox pull is a NETWORK fetch of up to `limit` messages followed by a full
# anonymise-and-store pass -- minutes of work that ran synchronously in the request
# handler, so it froze the app and was invisible to /api/jobs: the operator could not
# see it, and the task manager's Stop could not reach it. It is a DB writer, so it
# joins the writer-arbitration set.
#
# cancellable=False is the HONEST setting, not a shortcut: nothing here checks
# ctx.stopping (`ingest_emails` loops internally without a ctx). What does stop the
# FETCH is airplane mode: `fetch_mailbox` reads the kill switch before every command
# and message (R640) and ends with what it had. Advertising a per-job Cancel button
# that cannot stop the work is the theater this module's own docstring rules out.
_MAILBOX_JOB = register_job(
    BackgroundJob("mailbox-pull", "Pulling newsletters from your mailbox", _mailbox_pull_worker,
                  is_writer=True)
)


@router.post("/newsletters/mailbox")
def import_mailbox(req: MailboxFetchRequest) -> dict:
    """Pull newsletters LIVE from a mailbox (IMAP/POP3), ANONYMISED at ingest (ruling #11).

    The maintainer reversed the local-.eml-only stance: this fetches messages directly so
    you do not have to export .eml files. Each message goes through the SAME anonymise-at-
    ingest core as the file import — the recipient is NEVER stored, no raw message is
    retained, and tracking links are de-toxed (pixels/wrapped links are NEVER followed, so
    a pull can never confirm an open/click). Credentials are used for this one fetch and
    NOT stored.

    NETWORK + HONESTY: this is a consented network action — it is REFUSED under airplane
    mode (409, no socket), named as the kill switch rather than reported as a mailbox
    problem. The connection egresses to your mail provider directly over TLS (like any
    email client), revealing your IP to that provider; it is NOT routed through Tor
    (IMAP/POP3 is not the HTTP guarded path). The tally reports exactly what anonymisation
    stripped, so you see it honestly.

    RUNS AS A BACKGROUND JOB. The network-free checks (protocol, host/user) still answer
    synchronously with a 422, and the airplane refusal still with a 409 before any socket;
    everything after that is polled from ``/newsletters/mailbox/status`` or watched in the
    task manager. A transport or auth failure is therefore a job ``error`` rather than the
    old inline 502 — the same trade the other background jobs already accepted, and the
    reason the pull no longer holds a threadpool token (and the single-writer gate) for
    its whole run.
    """
    from src.ingest import kill_switch_active
    from src.ingest.fetch_verdict import NETWORK_REFUSED

    proto = (req.protocol or "").strip().lower()
    if proto not in ("imap", "pop3"):
        raise HTTPException(
            status_code=422, detail=f"unknown mailbox protocol: {req.protocol!r} (use 'imap' or 'pop3')"
        )
    if not (req.host or "").strip() or not (req.user or "").strip():
        raise HTTPException(status_code=422, detail="host and user are required")
    if kill_switch_active():
        raise HTTPException(status_code=409, detail=f"{NETWORK_REFUSED} (kill switch)")
    started = {
        "protocol": proto,
        "host": req.host.strip(),
        "user": req.user.strip(),
        "password": req.password,
        "port": req.port,
        "folder": req.folder,
        "limit": req.limit,
        "use_ssl": req.use_ssl,
    }
    try:
        return {"started": True, "job": _MAILBOX_JOB.start(**started), "disclosure": _MAILBOX_DISCLOSURE}
    except RuntimeError:
        return {"started": False, "job": _MAILBOX_JOB.status(), "disclosure": _MAILBOX_DISCLOSURE}


@router.get("/newsletters/mailbox/status")
def import_mailbox_status() -> dict:
    """Live status of the background mailbox pull (never carries the credential)."""
    return _MAILBOX_JOB.status()


@router.post("/ingest")
def ingest_url_endpoint(
    req: IngestUrlRequest,
    db: Session = Depends(get_db),
    fetcher: EthicalFetcher = Depends(get_fetcher),
) -> dict:
    """Ingest a single article URL under the given source."""
    source = _get_source(db, req.source_id)
    outcome = ingest_url(db, source, req.url, fetcher=fetcher)
    return {
        "url": outcome.url,
        "result": outcome.result.value,
        "article_id": outcome.article_id,
        "detail": outcome.detail,
    }
