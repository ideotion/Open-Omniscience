"""
oo-backup-2 endpoints: the import QUEUE, the persisted import reports, and the
legacy single-file restore. The size-capped single-file CREATE was retired
(2026-07-01) — backups are made by the unified volume/folder export.

ONE IMPORT PATH (Q214 = a, 2026-09-16). ``/v2/restore/preview``,
``/v2/restore/commit`` and ``DELETE /v2/restore/preview/{token}`` are GONE. They
were an upload-based preview→commit two-step for a single artifact, with no caller
anywhere in ``src/static/`` or ``src/``; ``import-queue/*`` is the path the app
takes, and on a loopback-only, local-first app any file a browser could have
uploaded is already a server-side path the queue accepts. The two options only
those routes could express -- ``allow_unverified`` and ``include_newsletters`` --
moved onto ``ImportQueueItem`` rather than being dropped. The dry-run plan they
also offered stays available in the library (``run_restore(commit=False)``), which
is what the queue's own preflight and the merge tests use.

The legacy single-file RESTORE stays forever, as ``read_artifact``'s docstring
commits and Q215 ⛔ = a re-affirms.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Design: docs/design/DB_RELIABILITY_02_DESIGN.md §2-3. The legacy endpoints
(/api/database/backup|restore, /api/safety/*) stay for compatibility; these are
the mandate's surface: one artifact carrying EVERYTHING, restore that merges
and can refuse, never replaces.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel

from src.api.cross_site import refuse_cross_site_get
from src.backup import restore_marker
from src.backup.artifact import ArtifactError, StagedArtifact, cleanup_staging, read_artifact
from src.backup.merge import (
    HalfMigratedStoreRefused,
    MergeError,
    RestoreAborted,
    RestoreRefused,
    WriterJobsRefused,
    check_memory_before_staging,
    refuse_half_migrated_store,
    refuse_while_writer_jobs_run,
    run_restore,
    start_jobs_stopped_for_restore,
)
from src.jobs.background import BackgroundJob, Framed, register_job
from src.monitoring import storage_events
from src.monitoring.secret_scrub import UNREADABLE_TEXT, http_detail, log_failure, scrub_and_reraise
from src.scheduler.runner import exclusive_window_open

_LOG = logging.getLogger("api.backup_v2")


def _restore_error(action: str, exc: Exception, *secrets: str | None) -> HTTPException:
    """Wrap ``classify_restore_error``'s honest detail (P0-2) in a 500, with the secrets the route holds taken out of it (and
    the ones the process holds: ``scrubbed``). The detail is the caller's own response text and a typed key does not come back
    in it; the error journal records the response's status, method and path and never its text (``note_http_error``).

    Always JSON {detail} (the SPA reads res.json(); never a plain-text 500)."""
    from src.backup import runlog
    from src.backup.merge import restore_failure_text

    return HTTPException(status_code=500, detail=restore_failure_text(action, exc, *secrets)[: runlog.FAILURE_MSG_KEEP])


router = APIRouter(prefix="/api/backup", tags=["backup-v2"])

# The read/RAM cap for the legacy single-file restore path (``_stage_upload`` reads
# the whole archive into memory before decrypting it). Aligned EXACTLY to the AES-GCM limit
# (2**31-1 = src.safety.crypto._GCM_MAX_BYTES, a fixed cryptographic constant) so an
# encrypted blob that passes this guard can't then overflow AES-GCM on decrypt — the old
# 2*1024**3 (=2**31) was one byte too generous. Above this, use the streaming volume restore.
_MAX_RESTORE_BYTES = 2**31 - 1


@router.get("/inventory")
def backup_inventory_endpoint() -> dict:
    """What is available to back up + sizes — drives the unified Export checklist.

    The Corpus is one atomic encrypted item (articles, sources, dates, agenda, law,
    markets, annotations, settings…) with a breakdown; models/maps/wiki dumps are the
    separately-selectable file blobs. Read-only; the actual backup reuses the
    always-works streaming engines (volumes+parity for the corpus, folder stream for
    the blobs)."""
    from src.backup.inventory import backup_inventory
    from src.database.session import session_scope

    with session_scope() as session:
        return backup_inventory(session)


@router.get("/import-reports")
def import_reports_list() -> dict:
    """List the persisted, downloadable import/restore reports (S3.5, field-feedback
    A1) -- read-only, newest first. An empty/missing directory is honestly an empty
    list (never an error)."""
    from src.backup.import_reports import list_import_reports

    return {"reports": list_import_reports()}


@router.get("/planted-check", dependencies=[Depends(refuse_cross_site_get)])
def planted_check_counts() -> dict:
    """Row 604 (R897): the counts of files a restore before 0.6 wrote that the app does not write, read from the saved import
    reports and the data folder. Counts only: no name and no path. Changes nothing."""
    from src.backup.planted_check import counts_only, scan

    return {"counts": counts_only(scan())}


@router.get("/planted-check/files", dependencies=[Depends(refuse_cross_site_get)])
def planted_check_files() -> Response:
    """The same check with the files named, for the "Show which files" button only: shown on this screen, never written to
    diagnostics, an export or a log, and never cached by the browser."""
    from src.backup.planted_check import scan

    out = scan()
    body = json.dumps({"counts": out["counts"], "created": out["created"], "appended": out["appended"]})
    return Response(body, media_type="application/json", headers={"Cache-Control": "no-store"})


@router.get("/import-reports/{filename}")
def import_reports_download(filename: str, format: str = Query("json")) -> Response:
    """Download one persisted import/restore report by its exact filename.

    ``format=json`` (default) returns the raw stored JSON; ``format=md`` renders the
    same report through the pure Markdown formatter. 404 on an unknown or
    traversal-attempting filename (never a 500, never another file's contents)."""
    from src.backup.import_reports import read_import_report, render_import_report_markdown

    try:
        report = read_import_report(filename)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="report not found") from exc
    except ValueError as exc:  # a report that is not valid JSON (a torn write, or a copy that was damaged)
        raise HTTPException(status_code=422, detail="report is not readable as JSON") from exc
    # A report an older build wrote (or a backup of one, restored) can hold a passphrase an engine quoted: checked as it is served.
    from src.monitoring.secret_scrub import scrubbed_value

    report = scrubbed_value(report)
    if not isinstance(report, dict):
        raise HTTPException(status_code=422, detail="report could not be checked for the passphrase, so it is not served")
    if format == "md":
        return Response(
            render_import_report_markdown(report),
            media_type="text/markdown; charset=utf-8",
        )
    if format != "json":
        raise HTTPException(status_code=400, detail="format must be 'json' or 'md'")
    import json as _json

    return Response(_json.dumps(report, indent=2, default=str), media_type="application/json")


@router.get("/import-scan", dependencies=[Depends(refuse_cross_site_get)])
def import_scan_endpoint(path: str) -> dict:
    """Classify a folder's importable contents — drives the unified Import checklist.

    Read-only discovery: reports the kinds present (our encrypted corpus volume set,
    large-data blobs, loose .eml newsletters, a source CSV, a legacy single-file
    backup). 400 if the path is not a folder."""
    from src.backup.import_scan import scan_import_folder

    try:
        out = scan_import_folder(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    found = out.get("found", {})
    corpus = found.get("corpus") or []
    # R787: an encrypted artifact that carries Hugging Face models gets the same look at this computer's folder.
    if "hf_models" in (found.get("blobs") or {}) or any(isinstance(c, dict) and c.get("hf_models") for c in corpus):
        # R784: the folder the Hugging Face models would be restored to ON THIS COMPUTER (or why they
        # cannot be), shown on the checklist before the person chooses. A local look, no network.
        from src.backup.folder_backup import hf_restore_target

        out["found"]["hf_target"] = hf_restore_target()
    return out


class RemoveLeftoverPlaintextRequest(BaseModel):
    path: str
    names: list[str]
    # the operator's yes, sent only after the page's confirm() listed the files (R692); absent means no
    confirm: bool = False


@router.post("/import-scan/remove-leftover-plaintext")
def remove_leftover_plaintext_endpoint(req: RemoveLeftoverPlaintextRequest) -> dict:
    """Remove the unencrypted volume copies an interrupted import left in a backup folder, ONLY when the operator
    asks (R686): nothing of ours deletes from a backup drive on its own. Only names the folder's own manifest
    explains as such a copy are removed; any other name is ignored. Answers ``{"removed", "failed"}`` by file name."""
    from pathlib import Path

    from src.backup.volumes import remove_leftover_plaintext

    if not req.confirm:
        raise HTTPException(status_code=400, detail="confirm is required: nothing is removed without the operator's yes")
    if not Path(req.path).is_dir():
        raise HTTPException(status_code=400, detail="not a folder")
    return remove_leftover_plaintext(req.path, list(req.names))


def _stage_upload(data: bytes, passphrase: str | None) -> StagedArtifact:
    from src.safety.crypto import EncryptionError

    if len(data) > _MAX_RESTORE_BYTES:
        raise HTTPException(status_code=413, detail="upload exceeds the 2 GiB restore cap")
    try:
        return read_artifact(data, passphrase=passphrase)
    except EncryptionError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc, "decryption failed: ", passphrase)) from None
    except ArtifactError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc, "", passphrase)) from None


def _apply_restore_selection(staged: StagedArtifact, *, include_newsletters: bool) -> None:
    """Selective restore (maintainer 2026-06-21): drop a category from the STAGED
    plaintext corpus copy BEFORE the merge reads it. Reuses the backup-side,
    stdlib-tested filter. Only newsletters are filterable in the main artifact today
    (maps/wiki/models are separate/excluded).

    Reachable ONLY on the legacy single-file path, which is the only one that stages
    a single artifact this filter can edit. The import queue therefore REFUSES
    ``include_newsletters=false`` for a volume corpus backup by name rather than
    accepting it and doing nothing (:meth:`ImportQueueManager._run_corpus`)."""
    if include_newsletters or staged.hash_failures:
        return  # a refused artifact is never written to: the restore refuses it in a moment (row 432)
    from src.backup.artifact import _drop_newsletter_articles

    try:
        _drop_newsletter_articles(staged.corpus_path, foreign=True)
    except Exception as exc:  # noqa: BLE001 - never block a restore on the optional filter
        log_failure(_LOG, "restore: newsletter filter on the staged corpus failed", exc, level=logging.WARNING)


class LegacyRestoreBody(BaseModel):
    path: str  # server-side path to a legacy single-file backup (oo-backup-2 / .db)
    passphrase: str = ""
    allow_unverified: bool = False
    include_newsletters: bool = True


@router.post("/legacy/restore")
def legacy_restore(body: LegacyRestoreBody) -> dict:
    """Restore ONE legacy single-file backup found on disk (a SERVER-SIDE path),
    additively — the unified Import dialog's path for legacy archives it discovered in
    a scanned folder (a folder may hold several; the caller merges each in turn). Reuses
    same staging + additive merge helpers the import queue's own legacy items take
    (``restore_legacy_path`` below is the one implementation; this is its thin
    wrapper), so a legacy archive nested in a subfolder is a first-class importable
    item. The 2 GiB legacy-format cap still applies (these single files were always
    ≤2 GiB — the volume set is the large path)."""
    return restore_legacy_path(
        body.path,
        body.passphrase or None,
        include_newsletters=body.include_newsletters,
        allow_unverified=body.allow_unverified,
    )


def _one_restore_at_a_time(fn):  # noqa: ANN001, ANN202
    """Row 619 (R907): the single-file restore takes the restore claim for its whole run, and is refused (409) while another
    restore holds it, in this process or another on the same data folder. Called by the import queue for its items, it runs
    under the queue's own claim. Outermost, so a refusal is recorded as what it is and never as the net's "not-a-file"."""
    import functools

    from src.backup import restore_claim

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        try:
            claimed = restore_claim.claim("single-file")
        except restore_claim.RestoreBusy:
            storage_events.run_refused("import", "restore-running", via="single-file")
            raise HTTPException(status_code=409, detail=restore_claim.BUSY) from None
        try:
            return fn(*args, **kwargs)
        finally:
            claimed.release()

    return wrapper


def _whole_file(p: Path) -> bytes:
    """The content of ``p``. The path is the caller's, so it can lead to the library in use: read so that it keeps its locks (row 1721)."""
    # Imported here: importing the app must not import the store's module (the boot takes the key first)
    from src.database.connect import store_file

    with store_file(p) as whole:
        return whole.read()


@_one_restore_at_a_time
@storage_events.run_refusals_net("import", via="single-file", refused_as=((HTTPException, "not-a-file"),))
@restore_marker.marked  # R712: an export refuses to start or resume while this runs (src/backup/restore_marker.py)
def restore_legacy_path(
    path: str,
    passphrase: str | None,
    *,
    include_newsletters: bool = True,
    allow_unverified: bool = False,
    trust_fetch_history: bool | None = None,
    should_stop=None,
    sample_checked_carry: bool = False,
) -> dict:
    """The legacy single-file restore, callable WITHOUT a request.

    Extracted from the endpoint above (2026-07-29) so the server-side import queue
    runs the IDENTICAL path -- staging, selection filter, additive merge, staging
    cleanup and the same honest error classification -- rather than a second
    implementation that could drift from it. The endpoint is now a thin wrapper, so
    there is exactly one legacy-restore code path in the app."""
    from pathlib import Path as _Path

    p = _Path(path)
    if not p.is_file():
        raise HTTPException(status_code=400, detail=f"{p} is not a file to restore.")
    # The passphrase handed in is not held by the process (a backup's own), so the nets that read what it holds cannot know it,
    # and an engine's error can quote the statement that carried it: what escapes the block is converted.
    with scrub_and_reraise(_LOG, "legacy restore failed", passphrase), storage_events.run_open(
        "import", via="single-file"
    ) as note:
        # Before a byte is read or staged: an encrypted corpus that this machine cannot hold a merge
        # for is told so now, not after the staging (see check_memory_before_staging).
        try:
            check_memory_before_staging()
        except MergeError as exc:
            storage_events.run_ended(note, "refused", failure=type(exc).__name__, reason="memory")
            raise HTTPException(status_code=400, detail=http_detail(exc, "", passphrase)) from None
        # The cap is checked on the size the file system reports BEFORE a byte is read: read_bytes() of a larger file would hold all of it in memory first and
        # _stage_upload's own check would only refuse it afterwards (audit 0.5.0 A-016). WHAT THE CAP PROTECTS: this process's memory (one AES-GCM call takes
        # at most 2 GiB, which is also what the legacy single-file format ever held).
        try:
            size = p.stat().st_size
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"could not read {p}: {http_detail(exc, "", passphrase)}") from None
        if size > _MAX_RESTORE_BYTES:
            raise HTTPException(status_code=413, detail="the file exceeds the 2 GiB legacy restore cap; restore it as a volume set")
        try:
            data = _whole_file(p)
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"could not read {p}: {http_detail(exc, "", passphrase)}") from None
        # Before a byte is decrypted (R788, row 325): a corpus a country migration left half done refuses now. Asked BEFORE the writer
        # check, which stops the jobs it may stop and starts them again only when it refuses itself.
        try:
            refuse_half_migrated_store()
        except HalfMigratedStoreRefused as exc:
            storage_events.run_ended(note, "refused", failure=type(exc).__name__, reason="half-migrated")
            raise HTTPException(status_code=400, detail=http_detail(exc, "", passphrase)) from None
        # Before a byte is decrypted (R659): a restore that would refuse at its working copy because a corpus writer runs says so now.
        # Row 1110: never waits here (the file is in memory and its memory check is behind it): inside an import run the queue waited
        # just before this item, so work started since refuses by name.
        try:
            refuse_while_writer_jobs_run(may_wait=False)
        except RestoreRefused as exc:
            start_jobs_stopped_for_restore()  # row 1110: the jobs the check paused start again (it leaves them to its caller)
            storage_events.run_ended(note, "refused", failure=type(exc).__name__, reason="writer-jobs")
            raise HTTPException(status_code=400, detail=http_detail(exc, "", passphrase)) from None
        try:
            staged = _stage_upload(data, passphrase or None)
            _apply_restore_selection(staged, include_newsletters=include_newsletters)
        except BaseException:
            start_jobs_stopped_for_restore()  # a file that cannot be staged ends the restore: the jobs it stopped (R659) go again
            raise
        from src.backup import runlog
        from src.backup.volume_job import defer_reindex, hand_off_reindex

        try:
            with runlog.run(
                "import", label=p.name, dest=str(p), secrets=(passphrase,), legacy_single_file=True
            ):
                report = run_restore(
                    staged,
                    commit=True,
                    allow_unverified=allow_unverified,
                    # The Q701-note answer for THIS import; None falls back to the stored
                    # first-launch choice inside run_restore, so the endpoint wrapper that
                    # sends nothing is byte-identical to today.
                    trust_fetch_history=trust_fetch_history,
                    should_stop=should_stop,
                    sample_checked_carry=sample_checked_carry is True,
                    # The import queue holds ONE exclusive window across the whole run, so
                    # a restore driven from it owns the machine: the whole-corpus snapshots
                    # may take the byte-copy fast path instead of re-encrypting the corpus
                    # row by row. Read live rather than passed in, so the plain endpoint
                    # wrapper (a user-facing request that must NOT stall the app) keeps the
                    # default.
                    exclusive=exclusive_window_open(),
                    # Deferred from the same switch as every other committing path -- this
                    # one is queue-driven, so a folder of mixed volume and legacy backups
                    # would otherwise defer for some items and block for hours on others
                    # inside a single run.
                    reindex_imported=not defer_reindex(),
                    # Row 422 P6: as on the volume path, the drain hand_off_reindex starts closes the counter sweep.
                    counters_left_to_drain=defer_reindex(),
                )
                if report.get("keyword_counters", {}).get("left_to_drain") or defer_reindex():
                    hand_off_reindex(report)
                from src.backup import own_net

                own_net.note_restore_checked(report, stopped=should_stop is not None and bool(should_stop()))
                storage_events.run_ended(
                    note, "ok", articles_merged=report.get("articles_merged"), reindexed=report.get("reindexed")
                )
                return report
        except WriterJobsRefused as exc:
            # R659's refusal, raised inside run_restore (a writer started while the backup was being staged): its own journal reason.
            storage_events.run_ended(note, "refused", failure=type(exc).__name__, reason="writer-jobs")
            raise HTTPException(status_code=400, detail=http_detail(exc, "", passphrase)) from None
        except HalfMigratedStoreRefused as exc:
            # R788's refusal, raised inside run_restore (a migration was cut while the backup was being staged): its own journal reason.
            storage_events.run_ended(note, "refused", failure=type(exc).__name__, reason="half-migrated")
            raise HTTPException(status_code=400, detail=http_detail(exc, "", passphrase)) from None
        except (MergeError, RestoreRefused) as exc:
            # See restore_commit above: a refusal keeps its own message.
            storage_events.run_ended(note, "refused", failure=type(exc).__name__)
            raise HTTPException(status_code=400, detail=http_detail(exc, "", passphrase)) from None
        except HTTPException:
            raise
        except Exception as exc:  # JSON, never a plain-text 500 (P0-3).
            # The passphrase is in scope: the record is written with it taken out of the exception's line and of its
            # traceback (``_LOG.exception`` writes the exception as it made its message). The response below is built from
            # the scrubbed text, and the recorders that keep a response text scrub it again where they make the record.
            log_failure(_LOG, "legacy restore failed", exc, passphrase)
            # The operator's own Stop is not a failure (the volume restore keeps the two apart too); anything else is an error.
            # Asked of the CLASS: this function holds a passphrase, and a guard test (test_p0_validation) allows a caught exception to
            # reach only a scrub or ``type(exc)``, so a bare ``isinstance(exc, ...)`` is refused there although it makes no text.
            storage_events.run_ended(
                note,
                "stopped-by-operator" if issubclass(type(exc), RestoreAborted) else "error",
                failure=type(exc).__name__,
            )
            raise _restore_error("restore", exc, passphrase) from None
        finally:
            cleanup_staging(staged)
            start_jobs_stopped_for_restore()  # the jobs this restore stopped (R659), whatever its outcome; never raises


@router.get("/v2/batches")
def merge_batches(limit: int = 20) -> dict:
    """Import history: every merge batch with its counts + verification report."""
    import json as _json

    from src.database.session import get_session

    s = get_session()
    try:
        from src.database.models import MergeBatch

        rows = (
            s.query(MergeBatch).order_by(MergeBatch.id.desc()).limit(max(1, min(limit, 100))).all()
        )
        from src.backup.artifact import signer_relation, this_installation_key

        local_key = this_installation_key()
        return {
            "batches": [
                {
                    "id": b.id,
                    "imported_at": b.imported_at.isoformat() if b.imported_at else None,
                    "artifact_kind": b.artifact_kind,
                    "origin_fingerprint": b.origin_fingerprint,
                    # R800: the stored key, compared now with this installation's own
                    "signed_by": signer_relation(b.origin_fingerprint, local_key),
                    "app_version": b.app_version,
                    "alembic_rev": b.alembic_rev,
                    "status": b.status,
                    "counts": _json.loads(b.counts_json) if b.counts_json else None,
                }
                for b in rows
            ]
        }
    finally:
        s.close()


# --------------------------------------------------------------------------- #
# Differences from restores (R61, item 12): the other value a restore brought for a deduced
# item this corpus already had. Local values are never touched by a restore; these routes are
# the operator's explicit choices about them. See src/backup/alternates.py.
# --------------------------------------------------------------------------- #
def _alt_call(fn, *args, **kwargs) -> dict:
    from src.backup.alternates import AlternateError
    from src.database.session import get_session

    s = get_session()
    try:
        return fn(s, *args, **kwargs)
    except AlternateError as exc:
        raise HTTPException(status_code=exc.status, detail=http_detail(exc)) from exc
    finally:
        s.close()


@router.get("/alternates")
def alternates_list(
    status: str = Query("pending", pattern="^(pending|kept|all)$"),
    limit: int = 50,
    offset: int = 0,
) -> dict:
    from src.backup.alternates import list_alternates

    return _alt_call(list_alternates, status=status, limit=limit, offset=offset)


@router.post("/alternates/batch/{batch_id}/discard")
def alternates_discard_batch(batch_id: int) -> dict:
    from src.backup.alternates import discard_batch

    return _alt_call(discard_batch, batch_id)


@router.post("/alternates/{alt_id}/keep")
def alternates_keep(alt_id: int) -> dict:
    from src.backup.alternates import keep

    return _alt_call(keep, alt_id)


@router.post("/alternates/{alt_id}/discard")
def alternates_discard(alt_id: int, confirm: bool = False) -> dict:
    from src.backup.alternates import discard

    return _alt_call(discard, alt_id, confirm=confirm)


@router.post("/alternates/{alt_id}/swap")
def alternates_swap(alt_id: int) -> dict:
    from src.backup.alternates import swap

    return _alt_call(swap, alt_id)


# --------------------------------------------------------------------------- #
# Large-data "copy to a folder/drive" backup (brief §2.A) — wiki dumps + OSM
# maps + Ollama models streamed SERVER-SIDE into a user-chosen directory. These
# public, re-downloadable blobs are copied as-is (the encrypted corpus stays in
# oo-backup-2); the copy is a pausable, task-manager-visible job.
# --------------------------------------------------------------------------- #
_FOLDER_CATEGORIES = ("wiki_dumps", "osm_regions", "models", "hf_models")


class FolderBackupBody(BaseModel):
    dest: str
    categories: list[str] | None = None  # None = all three


class FolderRestoreBody(BaseModel):
    src: str
    categories: list[str] | None = None


def _folder_categories(cats: list[str] | None) -> list[str]:
    return [c for c in (cats or _FOLDER_CATEGORIES) if c in _FOLDER_CATEGORIES]


@router.get("/folder/status")
def folder_backup_status() -> dict:
    """Live state of the (single) folder backup/restore job — for the UI + /api/jobs."""
    from src.backup.folder_backup import get_folder_manager

    return get_folder_manager().status()


@router.post("/folder/plan")
def folder_backup_plan(body: FolderBackupBody) -> dict:
    """Preflight WITHOUT starting: validate the destination, enumerate the completed
    dumps/maps/models, and report the size to copy vs free space at the destination —
    so the UI shows an honest 'needs X, Y free' before the user commits."""
    from src.backup.folder_backup import (
        collect_items,
        free_bytes,
        human_bytes,
        needed_bytes,
        validate_dest,
    )

    cats = _folder_categories(body.categories)
    try:
        destp = validate_dest(body.dest)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    items = collect_items(
        include_wiki="wiki_dumps" in cats,
        include_osm="osm_regions" in cats,
        include_models="models" in cats,
        include_hf="hf_models" in cats,
    )
    per_cat: dict[str, dict] = {}
    for c in cats:
        ci = [it for it in items if it.category == c]
        per_cat[c] = {"files": len(ci), "bytes": sum(it.size for it in ci)}
    need = needed_bytes(destp, items)
    free = free_bytes(destp)
    return {
        "dest": str(destp),
        "categories": cats,
        "files": len(items),
        "total_bytes": sum(it.size for it in items),
        "needed_bytes": need,
        "needed_human": human_bytes(need),
        "free_bytes": free,
        "free_human": human_bytes(free),
        "enough_space": need <= free,
        "by_category": per_cat,
    }


@router.post("/folder/start")
def folder_backup_start(body: FolderBackupBody) -> dict:
    """Start (or restart/resume) the folder backup. 400 on a bad destination or
    insufficient free space; 409 if one is already running."""
    from src.backup.folder_backup import get_folder_manager

    try:
        return get_folder_manager().start(body.dest, _folder_categories(body.categories))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc


@router.post("/folder/restore")
def folder_backup_restore(body: FolderRestoreBody) -> dict:
    """Restore a folder backup ADDITIVELY back into the live locations (skip-if-present,
    never overwriting a differing local dump/blob). It removes no stored row and no file the
    person has; the one removal (row 731, R950) is of old temporary files with the app's
    ``.oopart`` ending in the folders it copies into, older than 24 hours, under the restore lock.

    CONTENT-VERIFIED WHILE COPYING: each file is hashed as it streams and checked against
    the sha256 the backup recorded when it wrote those bytes; a mismatch is discarded with
    its temp file, so a member that rotted on the drive never reaches the live data
    directory. The result carries ``corrupt_refused`` (with the named ``corrupt`` members)
    and ``restored_unverified`` -- the latter counting files a backup written before the
    checksums existed could not be checked against. Both ride ``/folder/status``."""
    from src.backup.folder_backup import get_folder_manager

    try:
        return get_folder_manager().start(
            # R787 reads: a restore that names no category never places Hugging Face models.
            body.src, _folder_categories(body.categories) if body.categories else [c for c in _FOLDER_CATEGORIES if c != "hf_models"],
            mode="restore"
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc


@router.post("/folder/verify")
def folder_backup_verify(body: FolderRestoreBody) -> dict:
    """Verify a folder backup at ``src`` against its manifest — the standalone integrity check
    the volumes backup already has (``/v2/volumes/verify``) but the folder backup lacked.

    Read-only. Every manifest-listed file must be present with the exact recorded size and,
    where the backup recorded one, matching the sha256 it wrote (2026-09-07 — before that
    wiki dumps and OSM extracts were size-verified only, and an older backup still is: those
    files are counted in ``size_only`` rather than silently called sound). The
    content-addressed Ollama model blobs (``blobs/sha256-<hex>``) are checked against the
    hash in their own filename as well. The manifest itself is signed, and its state
    (``signed`` / ``unsigned`` / ``bad-signature``) rides the verdict: ``signed`` means the manifest is
    unchanged since the key it carries signed it, never where the backup came from (R800). Runs as the (single) folder job, so it
    surfaces in /api/jobs + /folder/status and is cancellable; the verdict rides
    ``status()['verify']`` (schema ``oo-folder-verify-1``: ok, files_checked, files_checksummed,
    summary{ok,size_only,missing,size_mismatch,checksum_mismatch,traversal_refused,link_not_checked,unreadable},
    signature_state, problems).
    400 on a bad path; 409 if a folder job is already running."""
    from src.backup.folder_backup import get_folder_manager

    try:
        return get_folder_manager().start(
            body.src, _folder_categories(body.categories), mode="verify"
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc


@router.post("/folder/{action}")
def folder_backup_action(action: str) -> dict:
    """Pause / resume / cancel the running folder job (routed to the owner)."""
    from src.backup.folder_backup import get_folder_manager

    mgr = get_folder_manager()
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


# --------------------------------------------------------------------------- #
#  Large ENCRYPTED backup as a volume set + parity (field test 2026-06-24).
#  No 2 GiB cap, never the whole archive in RAM; a corrupt/lost volume is rebuilt
#  from Reed-Solomon parity. Written to a server-side directory, run as a job.
# --------------------------------------------------------------------------- #
class VolumeBackupBody(BaseModel):
    dest: str
    passphrase: str
    include_newsletters: bool = True
    parity_fraction: float = 0.1
    # S6.2: large public categories to carry INSIDE the artifact rather than copied
    # alongside it. Empty = the behaviour that shipped, byte for byte.
    include_blobs: list[str] = []
    # Q218 = a: re-read every volume after writing and check its checksum. Default ON,
    # here as well as in the manager, so a caller that never went through the dialog
    # gets the ruled behaviour rather than the cheaper one.
    verify_after_write: bool = True


class VolumeRestoreBody(BaseModel):
    src: str
    passphrase: str
    allow_unverified: bool = False
    # An oo-volumes-2 backup carries the corpus as its at-rest SQLCipher bytes
    # (never decrypted at backup time); restoring it needs the corpus's OWN
    # passphrase. Empty = try the live unlocked key, then the backup passphrase
    # (they are usually the same operator secret) — a wrong key fails loudly.
    corpus_passphrase: str = ""


class VolumeVerifyBody(BaseModel):
    src: str
    passphrase: str = ""  # empty = checksums/signature only (nothing decrypted)


@router.get("/v2/volumes/status")
def volume_backup_status() -> dict:
    """Live state of the (single) volume backup/restore job — for the UI + /api/jobs."""
    from src.backup.volume_job import get_volume_manager

    return get_volume_manager().status()


#: Row 1057 (security read A): the only names an unfinished build of this app leaves in its folder.
_BUILD_OWN_SUFFIXES = (".ooenc", ".oopar", ".oopart")


def _only_an_unfinished_build(p: Path, also: frozenset[str] = frozenset()) -> bool:
    """Whether the folder ``p`` holds nothing but this app's own unfinished volume build: a building log that reads (never
    through a link) as one, no finished manifest, no name a build does not write, and no volume its log does not name
    (:func:`_volumes_all_logged`). A folder that lost its ``volumes.json`` but keeps a finished set's volumes beside a stale
    log is therefore NOT one: resuming there would collect those volumes as orphans."""
    from src.backup.manifest_file import read_manifest_json
    from src.backup.stream_backup import _BUILDING_KIND, BUILDING_NAME, VOLUMES_MANIFEST_MAX_BYTES

    log = read_manifest_json(p / BUILDING_NAME, max_bytes=VOLUMES_MANIFEST_MAX_BYTES)
    if not isinstance(log, dict) or log.get("kind") != _BUILDING_KIND or not _volumes_all_logged(p, log):
        return False
    for entry in p.iterdir():
        name = entry.name
        if name == BUILDING_NAME or (name in also and entry.is_file() and not entry.is_symlink()):
            continue
        if name.startswith(".bak-build-"):
            if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)() or not entry.is_dir():
                return False
            continue
        if not (name.endswith(_BUILD_OWN_SUFFIXES) and entry.is_file() and not entry.is_symlink()):
            return False
    return True


def _this_exports_own_folder(p: Path) -> bool:
    """Whether ``p`` is a dated export folder (``POST /api/backup/export-folder``, made by an exclusive mkdir for ONE export)
    that holds no volume set yet: nothing but its request record, or that plus this export's own unfinished build (the
    volumes phase runs first, so the large-data copy's files are never there before it). An older, finished export (its
    summary, copied data, a ``volumes.json``) is never one: the new backup gets a fresh subfolder (Q213 = c, final Opus read)."""
    from src.backup.export_folder import REQUEST_NAME, is_export_folder_name

    if not is_export_folder_name(p.name):
        return False
    rec = p / REQUEST_NAME
    if not (rec.is_file() and not rec.is_symlink()):
        return False
    others = [e for e in p.iterdir() if e.name != REQUEST_NAME]
    return not others or _only_an_unfinished_build(p, also=frozenset({REQUEST_NAME}))


def _volumes_all_logged(p: Path, log: dict) -> bool:
    """R1043 (final-delta read B): the volumes in ``p`` are this build's own only when its log names them. A finished set's
    volumes beside a stale log that names fewer (its ``volumes.json`` lost) would be collected as orphans once a resumed run
    finishes, so the folder is resumed only when the log is not one written as its set was being finished (a stop between
    the manifest and the log's removal), every ``.ooenc`` there is named in the log, save at most one volume-named file (a
    build stopped between placing a volume and writing its log), and no parity file is there. Temporary ``.oopart`` files
    are a build's own."""
    import re

    entries = log.get("volumes")
    if log.get("finalizing") or not isinstance(entries, list):
        return False  # a log written as its set was being finished, or one no build of this app writes
    logged = set()
    for e in entries:
        if not (isinstance(e, dict) and isinstance(e.get("name"), str)):
            return False
        logged.add(e["name"])
    unlogged = 0
    for entry in p.iterdir():
        name = entry.name
        if name.endswith(".oopar"):
            return False
        if name.endswith(".ooenc") and name not in logged:
            unlogged += 1
            if unlogged > 1 or not re.fullmatch(r"vol-[0-9a-f]{12}-[0-9]{5}-[0-9A-Za-z_-]+\.ooenc", name):
                return False
    return True


def _made_here(p: Path) -> tuple[Path, tuple[int, int]] | None:
    """The folder this call just made, with its device and file number read without following a link, so a refused start
    removes that very folder and nothing put at its name since (R1043)."""
    import os
    import stat as _stat

    try:
        st = os.lstat(p)
    except OSError:
        return None
    return (p, (st.st_dev, st.st_ino)) if _stat.S_ISDIR(st.st_mode) else None


def _volume_backup_target(dest: str) -> tuple[str, tuple[Path, tuple[int, int]] | None]:
    """Row 1057 (R1027): where a volume backup started from this route is written, and the folder this call made for it (to
    remove again, while still empty, if the start is refused). An existing backup is never removed or written over: a folder
    that already holds anything gets the new backup in a FRESH dated subfolder (``YYYYMMDDHHMM_OpenOmniscience_Backup``, the
    export's own naming), so neither the set already there nor any other file is touched. Written in place only when the
    folder is new (made here, so a folder another program made meanwhile is not taken as new) or empty, when it holds
    nothing but this app's own unfinished build (:func:`_only_an_unfinished_build`), which the run resumes, or when it is
    this export's own dated folder with no volume set yet (:func:`_this_exports_own_folder`)."""
    from src.backup.export_folder import allocate_export_folder

    p = Path(dest)
    try:
        if not p.exists() and not p.is_symlink():
            try:
                p.mkdir(parents=True)  # never exist_ok: a folder that appeared since the check is not "new"
                return dest, _made_here(p)
            except FileExistsError:
                pass
        if p.is_dir() and not p.is_symlink():
            if not any(p.iterdir()):
                return dest, None
            if _only_an_unfinished_build(p) or _this_exports_own_folder(p):
                return dest, None
    except OSError:
        pass  # unreadable: the new backup goes in a fresh subfolder, or the allocation below says why it cannot
    made = allocate_export_folder(p)  # ExportFolderError: the route answers 400 with its words
    return str(made), _made_here(made)


def _remove_if_still_empty(made: tuple[Path, tuple[int, int]] | None) -> None:
    """A folder this call made for a backup the start then refused: removed while still empty and still that very folder (its
    device and file number, read without following a link, R1043), so retries leave no litter and nothing else is touched."""
    if made is None:
        return
    import contextlib
    import os
    import stat as _stat

    path, ident = made
    with contextlib.suppress(OSError):
        st = os.lstat(path)
        if _stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == ident:
            path.rmdir()  # only ever removes an empty folder


@router.post("/v2/volumes/start")
def volume_backup_start(body: VolumeBackupBody) -> dict:
    """Start the LARGE encrypted backup (volumes + parity) into a server-side directory,
    as a cancellable background job. 400 on a bad destination / missing passphrase;
    409 if a volume backup/restore is already running. Row 1057 (R1027): a destination
    that already holds anything gets the backup in a fresh dated subfolder
    (:func:`_volume_backup_target`); the status names the folder written."""
    from src.backup.export_folder import ExportFolderError
    from src.backup.volume_job import get_volume_manager

    # The passphrase typed into this request is not held by the process: what escapes the block is converted (and the two
    # answers below are written with it out of them).
    with scrub_and_reraise(_LOG, "volume backup start failed", body.passphrase):
        made: tuple[Path, tuple[int, int]] | None = None
        try:
            target, made = _volume_backup_target(body.dest)
            return get_volume_manager().start_backup(
                target,
                body.passphrase,
                include_newsletters=body.include_newsletters,
                parity_fraction=body.parity_fraction,
                include_blobs=body.include_blobs,
                verify_after_write=body.verify_after_write,
            )
        except (ValueError, ExportFolderError) as exc:  # row 1057: no fresh folder could be made: a destination problem
            _remove_if_still_empty(made)
            raise HTTPException(status_code=400, detail=http_detail(exc, "", body.passphrase)) from None
        except RuntimeError as exc:
            # 409, another job runs: a folder named by the request itself may be the one that job just took as new, so
            # only a fresh dated subfolder (unique to this call) is removed
            _remove_if_still_empty(made if made is not None and made[0] != Path(body.dest) else None)
            raise HTTPException(status_code=409, detail=http_detail(exc, "", body.passphrase)) from None


@router.post("/v2/volumes/restore")
def volume_backup_restore(body: VolumeRestoreBody) -> dict:
    """Restore a volume-set backup from a server-side directory: verify + parity-recover
    + reassemble, then merge ADDITIVELY into the live corpus (the standard merge)."""
    from src.backup.volume_job import get_volume_manager

    # Both keys typed into this request are the block's secrets: neither is held by the process.
    with scrub_and_reraise(_LOG, "volume restore start failed", body.passphrase, body.corpus_passphrase):
        try:
            return get_volume_manager().start_restore(
                body.src,
                body.passphrase,
                allow_unverified=body.allow_unverified,
                corpus_passphrase=body.corpus_passphrase or None,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=http_detail(exc, "", body.passphrase, body.corpus_passphrase)
            ) from None
        except RuntimeError as exc:
            raise HTTPException(
                status_code=409, detail=http_detail(exc, "", body.passphrase, body.corpus_passphrase)
            ) from None


@router.post("/v2/volumes/verify")
def volume_backup_verify(body: VolumeVerifyBody) -> dict:
    """VERIFY a volume-set backup end to end as a background job (P0.1): manifest
    signature + every data/parity volume checksum + structure; with the passphrase
    every volume is additionally stream-decrypted into a hash sink (nothing
    written, the live corpus untouched). The report (naming exactly which volumes
    are bad and whether parity can recover them) lands in the job summary."""
    from src.backup.volume_job import get_volume_manager

    with scrub_and_reraise(_LOG, "volume verify start failed", body.passphrase):
        try:
            return get_volume_manager().start_verify(body.src, body.passphrase or None)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=http_detail(exc, "", body.passphrase)) from None
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=http_detail(exc, "", body.passphrase)) from None


@router.post("/v2/volumes/cancel")
def volume_backup_cancel() -> dict:
    """Cancel a running volume BUILD — stops between volumes; a cancelled FIRST
    build's partial set is removed (never mistakable for a good backup) while a
    cancelled incremental REFRESH keeps the previous complete set restorable.
    A restore mid-merge is atomic and not interruptible."""
    from src.backup.volume_job import get_volume_manager

    mgr = get_volume_manager()
    mgr.cancel()
    return mgr.status()


@router.post("/v2/volumes/pause")
def volume_backup_pause() -> dict:
    """PAUSE a running volume BUILD keeping the finished volumes + the resume
    log — starting the same backup again continues where it left off (P0.1
    resumable). No effect on a restore/verify."""
    from src.backup.volume_job import get_volume_manager

    mgr = get_volume_manager()
    mgr.pause()
    return mgr.status()


# --------------------------------------------------------------------------- #
#  Server-side IMPORT QUEUE (field remarks 2026-07-29 remark 2, rulings 10/13/15/16).
#  A multi-backup folder is ONE import: the sequencing, the identity of each item,
#  the single exclusive collection window and the Stop all live here rather than in
#  the browser, so a page reload no longer decapitates a running import.
# --------------------------------------------------------------------------- #
class ExportFolderBody(BaseModel):
    """The PARENT the operator chose; the dated folder is allocated under it.

    The other three fields are what the export was ASKED to hold (J-1), recorded in
    the folder so a reopened dialog can tell a finished export from one whose
    large-data copy never ran. Optional: a caller that sends none of them gets the
    folder and no record, exactly as before -- and an unknown request, never an
    empty one.
    """

    parent: str
    corpus: bool | None = None
    categories: list[str] | None = None
    inside: bool = False


class ExportSummaryBody(BaseModel):
    dir: str


@router.post("/export-folder")
def export_folder_allocate(body: ExportFolderBody) -> dict:
    """Create the dated export folder for ONE export and return its path (R5; Q210–Q213).

    Called once per export, BEFORE either phase starts, so the encrypted volumes and
    the copied large-data files land in the same folder. Computing the name in each
    phase instead would give two folders whenever an export crosses a minute boundary,
    and neither of them would be the one the panel names.

    The allocation is an exclusive ``mkdir``: this can only ever return a directory
    that did not exist a moment ago, so it can never adopt a folder that already holds
    somebody's backup (Q213 = c, no reuse of a previous export, is a property of the
    folder rather than a flag anyone has to remember to pass).
    """
    from src.backup.export_folder import (
        ExportFolderError,
        allocate_export_folder,
        write_export_request,
    )

    try:
        d = allocate_export_folder(body.parent)
    except ExportFolderError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    recorded = None
    if body.corpus is not None or body.categories is not None:
        recorded = write_export_request(
            d,
            corpus=bool(body.corpus),
            categories=list(body.categories or []),
            inside=body.inside,
        )
    return {
        "dir": str(d),
        "name": d.name,
        "parent": str(d.parent),
        "request_recorded": recorded is not None,
    }


def _export_summary_facts(dirname: str) -> dict:
    from src.backup.export_summary import export_facts
    from src.backup.volume_job import get_volume_manager

    # THIS folder's completed backup, not the manager's last job: a restore or a verify
    # run since the export would otherwise stand in for it and be refused, and the
    # folder read back as holding no corpus (J1).
    return export_facts(dirname, volume_status=get_volume_manager().backup_status_for(dirname))


def _is_export_destination(dirname: str) -> bool:
    """Whether a backup job actually wrote to this folder in this process.

    The write below is refused for anything else. Not a security boundary (the app is
    loopback-only and every other endpoint here takes a server-side path), but a
    correctness one: a summary file describes the export that made a folder, so
    writing one into a folder no export wrote to would produce a document whose
    every fact is about something else.
    """
    from pathlib import Path

    from src.backup.folder_backup import get_folder_manager
    from src.backup.volume_job import get_volume_manager

    try:
        target = Path(dirname).resolve()
    except OSError:
        return False
    from src.backup.export_job import get_export_manager

    for st in (get_export_manager().status(), get_volume_manager().status(), get_folder_manager().status()):
        if st.get("mode") != "backup" or not st.get("dest"):
            continue
        try:
            if Path(str(st["dest"])).resolve() == target:
                return True
        except OSError:
            continue
    return False


@router.get("/export-summary", dependencies=[Depends(refuse_cross_site_get)])
def export_summary_read(folder: str = Query(..., alias="dir")) -> dict:
    """The completion panel's facts for an export folder — READ ONLY (R4; Q208 = a).

    The same :func:`~src.backup.export_summary.export_facts` the written file renders
    from, so a reopened dialog and the file on the drive cannot disagree.

    ``summary_path`` says whether ``BACKUP_SUMMARY.md`` is actually beside the backup
    (``None`` when it is not), so a reopened panel can name the file -- or its absence
    -- instead of implying one (J2).
    """
    from pathlib import Path

    from src.backup.export_summary import SUMMARY_NAME

    facts = _export_summary_facts(folder)
    p = Path(folder) / SUMMARY_NAME
    facts["summary_path"] = str(p) if p.is_file() else None
    return facts


@router.post("/export-summary")
def export_summary_write(body: ExportSummaryBody) -> dict:
    """Write ``BACKUP_SUMMARY.md`` beside ``volumes.json`` and return the facts (Q209 = a).

    Called LAST, after both phases and after the verify-after-write pass, which is
    what lets the file carry the verify verdict rather than promising one. Each export
    phase now writes the file itself when it completes (J2), so this is an idempotent
    rewrite from the same facts -- and the way a reopened dialog recovers a file the
    job could not write.
    """
    from src.backup.export_summary import SUMMARY_NAME, write_backup_summary

    if not _is_export_destination(body.dir):
        raise HTTPException(
            status_code=400,
            detail=(
                f"{body.dir} is not the destination of a backup this app ran — "
                "refusing to write a summary describing an export that did not happen."
            ),
        )
    facts = _export_summary_facts(body.dir)
    try:
        path = write_backup_summary(body.dir, facts)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc, f"Cannot write {SUMMARY_NAME}: ")) from exc
    return {"summary_path": str(path), "facts": facts}


# --------------------------------------------------------------------------- #
#  R701: the export as ONE server-side job (src/backup/export_job.py). The page
#  starts it and reads its status; a reload re-attaches to it. The older phase
#  routes above (/v2/volumes/start, /folder/start) stay for the advanced panel
#  only, with the guards they have today (R713).
# --------------------------------------------------------------------------- #
class ExportStartBody(BaseModel):
    parent: str
    corpus: bool = True
    categories: list[str] = []
    inside: bool = False
    passphrase: str = ""
    # Q218 = a: default ON here too, so a caller that never went through the dialog gets
    # the ruled behaviour.
    verify_after_write: bool = True
    # R729: carry the living-source stores (Wikipedia lane first) inside the corpus artifact.
    lanes: bool = False


class ExportResumeBody(BaseModel):
    # The dated folder to resume (after a restart the page names it); empty = the
    # export this process last ran.
    dir: str = ""
    # Only for a resume of the corpus phase; the large-data copy needs none.
    passphrase: str = ""
    verify_after_write: bool | None = None


@router.post("/export/start")
def export_job_start(body: ExportStartBody) -> dict:
    """Start ONE export: allocate the dated folder, record the request, run the corpus
    volumes, check they are a finished backup of THIS folder, then copy the large-data
    files into it -- all server-side (R701). 400 on a request that cannot run; 409 while
    an export already runs."""
    from src.backup.export_job import get_export_manager

    # The passphrase typed into this request is not held by the process: what escapes the block is converted.
    with scrub_and_reraise(_LOG, "backup export start failed", body.passphrase):
        try:
            return get_export_manager().start(
                body.parent,
                corpus=body.corpus,
                categories=body.categories,
                inside=body.inside,
                passphrase=body.passphrase,
                verify_after_write=body.verify_after_write,
                lanes=body.lanes,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=http_detail(exc, "", body.passphrase, withheld=UNREADABLE_TEXT)) from None
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=http_detail(exc, "", body.passphrase, withheld=UNREADABLE_TEXT)) from None


@router.get("/export/status")
def export_job_status() -> dict:
    """The export job's phase, its counts and its folder (R701) -- never a secret."""
    from src.backup.export_job import get_export_manager

    return get_export_manager().status()


@router.post("/export/pause")
def export_job_pause() -> dict:
    """Pause the running phase; Resume continues it in the same dated folder."""
    from src.backup.export_job import get_export_manager

    return get_export_manager().pause()


class ExportCancelBody(BaseModel):
    # The dated folder of a paused or failed export to cancel from its record (after a
    # restart the page names it); empty = the export this process runs or last ran.
    dir: str = ""


@router.post("/export/cancel")
def export_job_cancel(body: ExportCancelBody | None = None) -> dict:
    """Cancel the running phase (a cancelled corpus phase removes its partial volume set),
    or a paused or failed export at once, from its record, so it stops offering a resume."""
    from src.backup.export_job import get_export_manager

    return get_export_manager().cancel((body.dir if body else "") or None)


@router.post("/export/resume")
def export_job_resume(body: ExportResumeBody) -> dict:
    """Resume a paused or unfinished export in ITS OWN folder, from the phase its request
    record names (R701). Never allocates a second folder. 400 when the corpus phase is to
    be resumed without the passphrase, or the folder is not an export; 409 when one runs
    or nothing is left to do."""
    from src.backup.export_job import get_export_manager

    with scrub_and_reraise(_LOG, "backup export resume failed", body.passphrase):
        try:
            return get_export_manager().resume(
                body.dir or None, passphrase=body.passphrase, verify_after_write=body.verify_after_write
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=http_detail(exc, "", body.passphrase, withheld=UNREADABLE_TEXT)) from None
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=http_detail(exc, "", body.passphrase, withheld=UNREADABLE_TEXT)) from None


class ImportQueueItem(BaseModel):
    kind: str
    path: str
    label: str | None = None
    categories: list[str] = []
    # MOVED HERE FROM /v2/restore/* (Q214 = a, 2026-09-16). Those two routes were the
    # only surface that could express either option, so deleting them without these
    # would have retired a capability nobody decided to drop. Both are DECLARED here
    # -- a settings key that exists in the store and the writer but not in the request
    # model is accepted with a 200 and silently discarded, which is the defect the
    # 2026-09-16 `auto_track_signals` lesson records.
    allow_unverified: bool = False
    include_newsletters: bool = True
    # "Trust the backup scrapping history" for THIS import (the Q701 note). Declared
    # for the same reason as the two above, and NULLABLE rather than defaulted: None
    # means "this import did not choose", which resolves to the operator's stored
    # first-launch answer. A `bool = True` default here would make every caller that
    # omits the field assert a choice it never made.
    trust_fetch_history: bool | None = None
    # Row 1085 (R1041, design C): opt-in per import, only an explicit True. Another engine's analysis is carried where a sample of
    # each group, re-analysed here, matches; those articles are marked.
    sample_checked_carry: bool = False
    # THIS backup's own keys, when they differ from the run's (below). Empty means "use the run's". Held in memory by the
    # queue for the run and never stored with the item.
    passphrase: str = ""
    corpus_passphrase: str = ""


class ImportQueueBody(BaseModel):
    items: list[ImportQueueItem]
    # The run's default keys, typed once for a folder of backups that share them: the backups' passphrase, and the
    # store passphrase of the instance that made them (only when it differs from this instance's and the backup's).
    passphrase: str = ""
    corpus_passphrase: str = ""

    def secrets(self) -> tuple[str, ...]:
        """Every key this request carries, for the scrub of anything it says back."""
        keys = [self.passphrase, self.corpus_passphrase]
        for item in self.items:
            keys.extend((item.passphrase, item.corpus_passphrase))
        return tuple(k for k in keys if k)


@router.post("/import-queue/start")
def import_queue_start(body: ImportQueueBody) -> dict:
    """Queue an import run and begin it. 409 if one is already in flight."""
    from src.backup.import_queue import get_import_queue

    with scrub_and_reraise(_LOG, "import queue start failed", *body.secrets()):
        try:
            return get_import_queue().start(
                [i.model_dump() for i in body.items],
                passphrase=body.passphrase,
                corpus_passphrase=body.corpus_passphrase,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=http_detail(exc, "", *body.secrets())) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=http_detail(exc, "", *body.secrets())) from None


@router.get("/import-queue/status")
def import_queue_status() -> dict:
    """The whole run: per-item identity + outcome, the live sub-job progress, real
    elapsed times. Safe to poll; also how the dialog recovers its own state after a
    reload (ruling item 16)."""
    from src.backup.import_queue import get_import_queue

    return get_import_queue().status()


@router.post("/import-queue/stop")
def import_queue_stop() -> dict:
    """Stop the run IMMEDIATELY (ruling item 15). Before a restore's atomic swap the
    abort is free and complete — the live corpus is byte-identical. After it, the
    swap has already landed (there is no sound undo) and this stops the remaining
    work, whose durable cursor resumes it later. Items still queued are cancelled."""
    from src.backup.import_queue import get_import_queue

    mgr = get_import_queue()
    mgr.stop()
    return mgr.status()


@router.post("/import-queue/clear")
def import_queue_clear() -> dict:
    """Forget a FINISHED run so the dialog starts clean. 409 while one is running."""
    from src.backup.import_queue import get_import_queue

    try:
        return get_import_queue().clear()
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc


@router.get("/reindex-backlog")
def reindex_backlog_status() -> dict:
    """Imports whose articles are merged but not yet confirmed re-indexed.

    The mandatory guard on the 2026-07-29 option-(a) ruling: the merge no longer copies
    the incoming corpus's derived rows, so an un-re-indexed import has NO keywords. That
    is honoured structurally by every analytics path, but it trades a bounded staleness
    for an unbounded invisibility if the backlog is ever lost — so it has to be
    readable. ``available: false`` means the backlog could not be read, never that it is
    empty."""
    from src.backup.merge import reindex_backlog

    return reindex_backlog()


def _accumulate(
    run: dict,
    st: dict,
    *,
    commit_batch: int | None,
    idle: bool,
    hold_target_s: float | None = None,
    workers: int | None = None,
) -> None:
    """Fold ONE batch's ``reindex_articles`` stats into the run-level accumulator.

    FULL PRECISION IN, ROUNDING ONLY ON THE WAY OUT (:func:`_drain_metrics`) -- the
    lesson ``ReindexJobManager`` already carries: rounding each batch and summing those
    floors every sub-second batch to zero, and over the thousands of batches a
    million-article drain walks, a real cost reports as none at all.

    Tolerates an EMPTY ``st``: a batch whose articles were all already re-indexed
    returns before ``reindex_articles`` runs, so it genuinely has nothing to report,
    and inventing zeros for it would put a fabricated sample in the mean.
    """
    if not st:
        return
    for k in ("wall_s", "load_s", "precompute_s", "apply_s", "apply_index_s", "apply_commit_s"):
        v = st.get(k)
        if v is not None:
            run[k] = float(run.get(k, 0.0)) + float(v)
    for k in ("articles", "mentions_written", "mentions_kept", "mentions_updated",
              "mentions_removed", "mentions_added"):
        run[k] = int(run.get(k, 0)) + int(st.get(k, 0) or 0)
    # The seconds inside index_article by part, summed at full precision like the rest.
    split = st.get("apply_split")
    if isinstance(split, dict):
        acc_split = dict(run.get("apply_split") or {})
        for name, secs in split.items():
            acc_split[str(name)] = float(acc_split.get(str(name), 0.0)) + float(secs or 0.0)
        run["apply_split"] = acc_split
    # WHICH SETTINGS PRODUCED THESE SECONDS. Without this the split is uninterpretable
    # across a run that went online half-way through: the same apply_s means different
    # things at commit batch 1 and at 200, and that comparison is the whole point of
    # letting the drain use the import's settings at all.
    run["exclusive_articles" if idle else "shared_articles"] = int(
        run.get("exclusive_articles" if idle else "shared_articles", 0)
    ) + int(st.get("articles", 0) or 0)
    widths = set(run.get("commit_batch_seen") or ())
    if commit_batch:
        widths.add(int(commit_batch))
    run["commit_batch_seen"] = sorted(widths)
    # HOW THE BATCHES ENDED (write-gate holds). `longest_batch_s` is a MAX, never a sum: it is the worst hold of the run, and a sum
    # of holds says nothing about how long any one writer waited. Absent from a batch that reached no commit, so it is not
    # averaged in as a zero.
    for k in ("batch_commits", "early_batch_commits"):
        run[k] = int(run.get(k, 0)) + int(st.get(k, 0) or 0)
    if st.get("longest_batch_s") is not None:
        run["longest_batch_s"] = max(float(run.get("longest_batch_s", 0.0)), float(st["longest_batch_s"]))
    if workers is not None:
        # R723: which worker counts produced these seconds, like the widths and targets. A precompute window smaller than the
        # pool's floor still runs serially, which precompute_by_path says.
        seen = set(run.get("workers_seen") or ())
        seen.add(int(workers))
        run["workers_seen"] = sorted(seen)
    if hold_target_s is not None:
        targets = set(run.get("hold_target_seen") or ())
        targets.add(float(hold_target_s))
        run["hold_target_seen"] = sorted(targets)
    # WHICH precompute path ran, summed across batches. "pool" versus "serial" is the
    # difference between every core and one, and a pool that quietly fell back is the
    # exact degradation the split exists to expose rather than average away.
    pre = st.get("precompute")
    by_path = (pre or {}).get("by_path") if isinstance(pre, dict) else None
    if isinstance(by_path, dict):
        acc = dict(run.get("precompute_by_path") or {})
        for path, n in by_path.items():
            acc[str(path)] = int(acc.get(str(path), 0)) + int(n or 0)
        run["precompute_by_path"] = acc


def _drain_metrics(run: dict) -> dict | None:
    """The published, rounded view of the drain's accumulated split; None when empty.

    ``None`` rather than a dict of zeros: a drain that has not yet finished a batch has
    measured nothing, and a zeroed split reads as "instant", which is a different
    claim. Same rule for the rate -- it is reported only when both sides of the
    division are real, never fabricated and never infinite.
    """
    if not run.get("articles"):
        return None
    # Annotated because the values are deliberately HETEROGENEOUS -- rounded seconds,
    # counts, a list of widths, a path histogram, and a rate that may be None. Without
    # it the comprehension below fixes the value type at float and every later
    # assignment is a type error.
    out: dict[str, object] = {
        k: round(float(run[k]), 3)
        for k in ("wall_s", "load_s", "precompute_s", "apply_s", "apply_index_s", "apply_commit_s")
        if run.get(k) is not None
    }
    out["articles"] = int(run.get("articles", 0))
    out["mentions_written"] = int(run.get("mentions_written", 0))
    for k in ("mentions_kept", "mentions_updated", "mentions_removed", "mentions_added"):
        out[k] = int(run.get(k, 0))
    if run.get("apply_split"):
        out["apply_split"] = {k: round(float(v), 3) for k, v in run["apply_split"].items()}
    out["exclusive_articles"] = int(run.get("exclusive_articles", 0))
    out["shared_articles"] = int(run.get("shared_articles", 0))
    out["commit_batch_seen"] = list(run.get("commit_batch_seen") or [])
    out["batch_commits"] = int(run.get("batch_commits", 0))
    out["early_batch_commits"] = int(run.get("early_batch_commits", 0))
    if run.get("longest_batch_s") is not None:
        out["longest_batch_s"] = round(float(run["longest_batch_s"]), 3)
    if run.get("hold_target_seen"):
        out["hold_target_seen"] = list(run["hold_target_seen"])
    if run.get("workers_seen"):
        out["workers_seen"] = list(run["workers_seen"])
    if run.get("precompute_by_path"):
        out["precompute_by_path"] = dict(run["precompute_by_path"])
    wall = float(run.get("wall_s") or 0.0)
    articles = int(run.get("articles", 0))
    out["articles_per_second"] = round(articles / wall, 2) if articles and wall > 0 else None
    by_size = _rate_by_store_gb(run)
    if by_size:
        out["rate_by_store_gb"] = by_size
    if run.get("rate_buckets_dropped_s"):
        out["rate_buckets_dropped_s"] = round(float(run["rate_buckets_dropped_s"]), 1)
    return out


# THE DRAIN'S RATE AGAINST THE SIZE OF THE STORE IT WRITES INTO (row 414, 2026-11-24). Row 412 found the likeliest home of most of a
# week-long import in a drain that slows as the corpus grows -- 11.6 articles/s into a nearly empty store on 2026-11-15 against
# 2.1/s on a 41 GB one (src/analytics/store.py) -- with two points and nothing between them. This measures the curve on every
# drain: inside each call, every few seconds, the articles finished since the last sample and the seconds they took are added
# to the bucket of the main file's size, in whole GiB, when the interval began. One stat of one file, no read of the corpus.
# The seconds are only those inside a call (a wait for the storage guard or between batches is never counted), so a bucket's
# rate is the drain's own. The size is the main file's alone: the write-ahead log is not the corpus.
_RATE_SAMPLE_S = 5.0
_RATE_BUCKET_BYTES = 1 << 30
#: Buckets kept: one per GiB up to this many distinct sizes. Time that would open a new one past it is counted, never folded
#: into a neighbour, so no bucket's rate is altered by it.
_RATE_BUCKETS_MAX = 512


def _corpus_file_bytes() -> int | None:
    try:
        from src.database.repair import corpus_path

        p = corpus_path()
        return p.stat().st_size if p is not None else None
    except Exception:  # noqa: BLE001 - no size, no sample; the drain itself never depends on it
        return None


class _StoreRateSampler:
    """One per call of the re-index: the first observation sets the baseline, so nothing outside the call is counted."""

    def __init__(self, run: dict, *, clock: Callable[[], float] = time.monotonic,
                 size: Callable[[], int | None] = _corpus_file_bytes) -> None:
        self._run = run
        self._clock = clock
        self._size = size
        self._last: tuple[float, int, int] | None = None

    def observe(self, done: int) -> None:
        try:
            now = self._clock()
            last = self._last
            if last is not None and now - last[0] < _RATE_SAMPLE_S:
                return
            size = self._size()
            if size is None:
                self._last = None
                return
            if last is not None and done >= last[1]:
                buckets = self._run.setdefault("rate_by_store_gb", {})
                gb = int(last[2] // _RATE_BUCKET_BYTES)
                if gb in buckets or len(buckets) < _RATE_BUCKETS_MAX:
                    b = buckets.setdefault(gb, [0, 0.0])
                    b[0] += done - last[1]
                    b[1] += now - last[0]
                else:
                    self._run["rate_buckets_dropped_s"] = float(self._run.get("rate_buckets_dropped_s", 0.0)) + (now - last[0])
            self._last = (now, done, size)
        except Exception:  # noqa: BLE001 - a measurement never breaks the drain
            self._last = None


def _rate_by_store_gb(run: dict) -> list[dict]:
    out = []
    for gb, (articles, seconds) in sorted((run.get("rate_by_store_gb") or {}).items()):
        out.append({
            "store_gib": gb,
            "articles": int(articles),
            "seconds": round(float(seconds), 1),
            "articles_per_second": round(articles / seconds, 2) if articles and seconds > 0 else None,
        })
    return out


def _reindex_resume_worker(ctx, **_kw) -> dict:
    """Finish the re-index for every batch still stamped ``merged``.

    Nothing new is computed here: :func:`reindex_imported_articles` already owns the
    durable watermark, the batching and the parallel precompute, and is idempotent, so
    this is only the CALLER the backlog never had. Before this, the re-index ran solely
    inside the import; an import interrupted during it (a clean shutdown is enough --
    field bundle 2026-08-02, ``died_in_stage: reindex`` after 6.5 h) left the batch
    stamped ``merged`` forever with no way to pick it up again, and under the option-(a)
    ruling those articles carry NO keywords at all.

    Cooperative: it stops at the next BATCH boundary, and the watermark inside the batch
    means a stop mid-batch is resumed exactly, never redone from the top.
    """
    from src.analytics.corpus_epoch import bump_corpus_epoch
    from src.analytics.counter_deferral import is_deferral_open, open_deferral
    from src.analytics.reindex_parallel import all_cores_worker_count, worker_count
    from src.analytics.store import finish_deferral
    from src.backup.merge import (
        default_reindex_commit_batch,
        import_reindex_commit_batch,
        reindex_backlog,
        reindex_collecting_hold_target_s,
        reindex_flush_policy,
        reindex_hold_target_s,
        reindex_imported_articles,
        reindex_owned_commit_batch,
        reindex_owned_hold_target_s,
    )
    from src.database.corpus_lease import corpus_lease
    from src.database.session import session_scope

    bk = reindex_backlog()
    if not bk.get("available"):
        # Never "0 pending" for a read we could not make -- the whole point of the guard.
        raise RuntimeError(f"could not read the re-index backlog: {bk.get('reason')}")

    batches = bk.get("batches") or []
    # The same job's first line, keyed too (I-6's class): "starting" matched no key, so it
    # printed in English wherever the task manager looked it up.
    shown: dict[str, str | None] = {"line": None}  # the line the row carries when nothing stands aside, put back after a wait (B1, below)
    shown["line"] = Framed("starting…", "starting…")
    ctx.set_progress(done=0, total=int(bk.get("articles_pending") or 0), detail=shown["line"])
    out: dict = {"batches": [], "articles_reindexed": 0, "articles_failed": 0, "stopped": False}
    walked = 0
    first_total: dict[int, int] = {}  # per batch, the total its first pass reported (row 534, below)
    high_water: dict[int, int] = {}  # per batch, the highest position the bar has shown (row 534, below)
    # The measured split, accumulated ACROSS batches and republished after each one, so a
    # drain that runs for days says what it is spending the time on WHILE it runs rather
    # than only in the result nobody waits for (F3, 2026-09-21 audit docs/audit/15). The
    # numbers are reindex_articles' own out-parameter -- load / precompute / apply, and
    # apply split into staging versus commit -- which this entry point simply never asked
    # for, so the one job that most needed them was the one job running blind.
    run: dict[str, float] = {}

    # YIELD TO AN IMPORT (field report 2026-08-11). An import run claims the machine --
    # all cores, an enlarged page cache, collection paused -- and this drain is the one
    # heavy writer that was never told. ``ReindexJobManager`` grew ``_yield_to_exclusive``
    # for exactly this and THIS job is a different entry point, added later: the standing
    # lesson is that the entry points added AFTER a "gate every entry point" ruling are
    # the ones that will be missing, and here it was.
    #
    # STOP rather than park, because ``should_stop`` is polled inside the article loop
    # while a park could only happen BETWEEN batches -- and a single import is a single
    # batch, so parking would never fire on the one shape that matters. Stopping is free:
    # the per-article watermark resumes exactly where it left off, and the import queue
    # restarts the drain at the end of every run, so the work is deferred, never lost.
    def _yield_to_import() -> bool:
        # A committing restore outside a window asks the same thing (R659). Read through getattr: a
        # context without the flag (an older caller, a test double) simply never yields for it.
        return exclusive_window_open() or bool(getattr(ctx, "yielding", False))

    # STAND ASIDE WHILE THE STORAGE GUARD IS ENGAGED (R398, B1; diagnostics 2026-10-31). The guard pauses collection, the housekeeping
    # lane and the heavy reads while its log or drive latch holds, and this drain never asked: with a reader pinning the write-ahead
    # log it went on appending (one commit after another, nothing able to give the log back), and the file reached 80 and 220 GB
    # in the field. So it waits, and it waits only where it holds NOTHING: before each batch, at the top of the loop below, where the
    # worker holds no session and no corpus lease. A call that is already running is not waited in: at a window boundary (the commit
    # that ended the last window has ended its transaction) it is ASKED TO RETURN when a latch holds, like any other stop, the
    # batch stays unstamped with its cursor exactly where it stopped, and the loop below puts the same batch back in front, waits
    # at the top and runs it again from the cursor. Waiting INSIDE the call would have parked the drain holding ``corpus_lease``,
    # which a restore's swap waits on (``wait_for_quiescence``): a restore that had spent hours would have been refused for a
    # holder that does no work for as long as the latch lasts. It also keeps the pause out of the call's wall time and rate.
    # A WAIT, NOT A STOP: a stop leaves the backlog until the next boot or the end of an import run, and this one ends by itself
    # when its cause does; the wait also ends on a stop or on an import claiming the machine, and the checks that follow it read
    # those and end the run as they always did. It follows the LATCH (both of them, the log and the drive), not the operator's
    # "Resume anyway", which forces COLLECTION on and is not a licence to rewrite the keywords.
    #
    # WHAT IT DOES NOT COVER, said where it stands: the first window of a call, which runs even if the latch engages in that instant
    # (the first poll comes before the call has committed anything and its session holds a checkout; one window is the bound, and
    # every call runs its first window), the last window's commit boundary (the run's end is a boundary of its own, and
    # nothing is written after it by this loop), and the whole-corpus counter sweep in the ``finally`` below, which is another
    # writer with its own slices.
    from src.scheduler.storage_guard import stand_aside_detail, storage_guard

    def _stopping_or_yielding() -> bool:
        return ctx.stopping or _yield_to_import()

    def _stand_aside() -> None:
        try:
            waited = storage_guard.wait_if_engaged(
                should_stop=_stopping_or_yielding,
                on_wait=lambda kind: ctx.set_progress(detail=stand_aside_detail(kind)),
            )
            if waited and shown["line"] is not None:
                ctx.set_progress(detail=shown["line"])
        except Exception as exc:  # noqa: BLE001 - a wait is never a reason to end, or to fail, the drain
            log_failure(_LOG, "the re-index drain could not consult the storage guard", exc, level=logging.WARNING)

    def _guard_engaged_now() -> bool:
        try:
            return storage_guard.engaged_now()
        except Exception as exc:  # noqa: BLE001 - a guard that cannot be read is not a reason to end, or to fail, the drain
            log_failure(_LOG, "the re-index drain could not consult the storage guard", exc, level=logging.WARNING)
            return False

    def _batch_should_stop(guard_stopped: dict[str, bool]) -> Callable[[], bool]:
        """The ``should_stop`` of ONE call to :func:`reindex_imported_articles`: the stop and the yield as ever, and from its
        second poll on a latch that holds, which ends the call at that window boundary and says so in ``guard_stopped`` (the caller
        waits outside the call and runs the batch again from its cursor). The second poll comes after the first window's commit;
        the first comes before any, so every call runs at least its first window before it can stand aside."""
        polls = 0

        def _should_stop() -> bool:
            nonlocal polls
            polls += 1
            if _stopping_or_yielding():
                return True
            if polls > 1 and _guard_engaged_now():
                guard_stopped["stopped"] = True
                return True
            return False

        return _should_stop

    # THE DRAIN MAY RUN LIKE THE IMPORT WHEN NOTHING IS COLLECTING (R21, maintainer
    # 2026-09-22, default accepted; F3 in docs/audit/15). Identical work -- the same
    # index_article over the same articles -- ran at ONE COMMIT PER ARTICLE here and at
    # 200 inside an import, for no reason but the entry point. OO_REINDEX_COMMIT_BATCH's
    # default of 1 is the right conservative answer only while a live scrape needs the
    # single-writer gate back between articles; with the collector stopped, nothing is
    # waiting on that gate and every fsync through the SQLCipher codec is pure cost.
    #
    # "IDLE" IS DELIBERATELY THE STRICT READING: the scheduler LOOP is not alive. Not
    # "no pass is active this instant" -- a live loop can start a pass between two
    # articles, and a wide batch holds the gate across its whole commit, so the moment
    # the collector woke it would wait on us. Airplane mode stops the loop
    # (src/api/system.py), which makes this exactly the operator step the audit asks
    # for: collection off, then drain. Unknown is never idle: any failure to read the
    # scheduler answers False and the conservative default applies.
    #
    # WORKERS (R723, 2026-11-15, amending R21 for this drain only). They were left alone while the worker count was an open A/B
    # question (audit §9.1 step 3); the field's live re-index rate answered it: the precompute, not the write, was most of each
    # window. So an idle collector gets every core, as the restore's own re-index already does when it owns the machine, and a
    # running one gets today's default. OO_REINDEX_WORKERS still outranks both (worker_count reads it first).
    def _collector_idle() -> bool:
        try:
            from src.scheduler.runner import get_scheduler

            if get_scheduler().is_running():
                return False
        except Exception:  # noqa: BLE001 - an unreadable scheduler is never "idle"
            return False
        return not exclusive_window_open()

    # ONE corpus-epoch bump per RUN, at the START and again at the END (F3). Every
    # article this drain touches has its mention rows rewritten (changed rows updated in
    # place, gone ones deleted, new ones inserted; unchanged ones left alone), so a rollup built before
    # the run must be invalidated (the start bump) and so must one snapshotted while
    # it ran (the end bump) -- the second is not a nicety: bumping per batch used to
    # close that window by accident, and a start-only bump would silently stop
    # closing it. Best-effort by bump_corpus_epoch's own contract, and each in its own
    # short session because this worker holds none (reindex_imported_articles opens
    # its own) -- a cache-coordination write may never break, or mask, the drain.
    def _bump(reason: str) -> None:
        try:
            with session_scope() as _s:
                bump_corpus_epoch(_s, reason=reason)
        except Exception as exc:  # noqa: BLE001 - never let the epoch bump break the drain
            log_failure(_LOG, f"corpus-epoch bump failed ({reason})", exc, level=logging.WARNING)

    # R22 -- the counters stop being maintained per article while the machine is ours,
    # and the disclosure says so until the drain's own reconcile lands.
    #
    # OPENED ONCE FOR THE RUN, NOT PER BATCH, and closed in the finally below. Per batch
    # would make each one reconcile the whole corpus at its own end -- ten batches, ten
    # whole-corpus GROUP BYs over 11 M keywords -- which is slower than never deferring.
    # Opened LAZILY, at the first batch that actually turns out to be exclusive, because
    # `idle` is re-read per batch and a run that never gets the machine should never
    # publish an `estimated` it did not earn.
    deferring = False

    def _open_deferral_once() -> bool:
        nonlocal deferring
        if deferring:
            return True
        try:
            with session_scope() as _s:
                open_deferral(_s, reason="reindex-resume")
            deferring = True
        except Exception as exc:  # noqa: BLE001 - no marker, no deferral; the drain still runs
            log_failure(_LOG, "could not open the counter-deferral marker; counters stay maintained", exc, level=logging.WARNING)
        return deferring

    # THE INDEX WINDOW (R825, row 407: D46 (a) on R23's window). One exclusive run of this drain may drop the
    # mention and when/where/who indexes a re-index pays per row, and rebuild each ONCE at its end. Opened only
    # here, only when the collector is idle at the start, and only when bulk_build.drain_window_plan says the
    # backlog is past the measured break-even AND the rebuild's in-memory sort fits (never a temporary file:
    # SQLCipher leaves an index sort's spill in the clear). A marker an earlier run left open (it yielded to an
    # import, see the finally) is ADOPTED whatever the backlog, so its indexes are rebuilt at this run's end.
    # Reads stay correct meanwhile: the unique indexes and ix_mention_article are never dropped.
    from src.analytics import bulk_build as _bb

    ix_window: dict = {"open": False}
    try:
        with session_scope() as _s:
            _marker = _bb.read_state(_s)
            if _marker is not None and _marker["planned"]:
                ix_window.update(open=True, adopted=True)
            elif _marker is None and batches and not ctx.stopping and not _yield_to_import() and _collector_idle():
                plan = _bb.drain_window_plan(_s, int(bk.get("articles_pending") or 0))
                ix_window["plan"] = {k: v for k, v in plan.items() if k != "preflight"}
                if plan["open"]:
                    with corpus_lease("reindex-resume"):
                        ix_window["dropped"] = _bb.open_window(_s, keep=_bb.DRAIN_KEEP, reason="post_import_reindex_drain")
                    ix_window["open"] = True
                else:
                    _LOG.info("re-index drain: index window not opened (%s)", plan["reason"])
    except Exception as exc:  # noqa: BLE001 - a window that could not open leaves the live indexes; the marker covers a half-open one
        # The marker may have been committed before the failure: the finally asks the store again.
        log_failure(_LOG, "re-index drain: could not open the index window", exc, level=logging.WARNING)

    if batches:
        _bump("reindex-resume:start")
    clean_end = False  # every batch walked, nothing raised, nothing stopped the run
    # The batches still to walk. A call the storage guard ended at a window boundary puts its batch back in front (B1, above), so the
    # same batch is run again, from its cursor, once the wait at the top of the loop is over.
    queue = list(batches)
    try:
        while queue:
            b = queue.pop(0)
            # B1: stand aside while the storage guard is engaged, here, where this worker holds no session and no lease. It returns at
            # once when nothing is engaged, and when a stop or an import ends the wait; the check that follows reads which.
            _stand_aside()
            # Read `stopping` ONCE: re-reading it for the reason would let a cancel that
            # landed in between relabel a yield as a cancel, or the reverse.
            stopping = ctx.stopping
            if stopping or _yield_to_import():
                out["stopped"] = True
                out["paused_for_import"] = not stopping
                break
            bid = int(b["batch_id"])
            # A keyed FRAME beside the English (2026-09-27 re-walk, I-6): a plain str left
            # detail_i18n null, so the task manager printed "import 2 (1200 article(s))"
            # in every language with its count ungrouped. The count is its own one/many
            # phrase (the task manager formats the number); the batch id is data.
            n_art = int(b["articles"])
            shown["line"] = Framed(
                f"import {bid} ({n_art} article(s))", "import {batch} ({articles})",
                batch=str(bid),
                articles={"i18n": "{n} article" if n_art == 1 else "{n} articles",
                          "vars": {"n": n_art}},
            )
            ctx.set_progress(detail=shown["line"])

            sampler = _StoreRateSampler(run)

            # The call reports its position over the articles still OWED when it started (newest first, row 423, the stamps are the
            # cursor), so a batch the storage guard ended and ran again restarted that count from 1, and the bar fell back (row 534,
            # measured: "2,000 of 10,000" read "500 of 10,000" again after each pass). The first total a batch reports is what it
            # owed; a later pass's smaller total says how many its earlier passes finished, added back, so the bar counts each
            # article once. A failed article is counted by the pass that tried it but never stamped, so the next pass owes it again
            # and the sum could step back by the failures: the bar keeps its high-water mark per batch, so it never moves backwards.
            # A batch's first pass reads exactly as before.
            def _progress(
                done: int, _total: int, _base: int = walked, _bid: int = bid, _sampler: _StoreRateSampler = sampler
            ) -> None:
                first = first_total.setdefault(_bid, int(_total))
                shown_done = max(high_water.get(_bid, 0), _base + max(0, first - int(_total)) + done)
                high_water[_bid] = shown_done
                ctx.set_progress(done=shown_done)
                _sampler.observe(done)

            # Re-read per batch, never once at the top: a drain measured in days must follow
            # the machine it is actually on, and the operator may go online mid-run. The
            # value used is PUBLISHED beside the numbers it produced, so a slow batch can be
            # read against the settings it ran under instead of guessed at.
            idle = _collector_idle()
            # RESOLVED, never left as None. Passing None would behave identically
            # (reindex_imported_articles reads the same env var), but the width is
            # PUBLISHED beside the seconds it produced, and the audit's own operator
            # step sets OO_REINDEX_COMMIT_BATCH=200 -- so a reporter that assumed the
            # default's default would print "1" for a run committing in 200s.
            # R724 (2026-11-15, amending R21 for this drain only): a running collector no longer means one article per commit. The
            # batch takes the import's width too, bounded by a shorter hold target (2 s), and the collector still wins the gate: a
            # queued writer ends the batch after 1 s, as for every writer. A collecting target of 0 (or a general one of 0) is
            # the old rule, width from OO_REINDEX_COMMIT_BATCH and no policy. The wider of the two widths, so an operator who set
            # OO_REINDEX_COMMIT_BATCH above 200 is never narrowed.
            # Row 446 (P1): with nothing else writing, the drain takes the owned width (500, the precompute window) under the
            # owned hold target (30 s), re-read at EVERY flush question through _collector_idle, so the batch falls back to the
            # general 10 s the moment the collector starts or a window opens; a collector that starts is a queued writer too and
            # ends the batch after 1 s. The published target is the one in force while idle.
            owned_target: float | None = None
            if idle:
                hold_target = reindex_hold_target_s()
                owned_target = reindex_owned_hold_target_s()
                commit_batch = reindex_owned_commit_batch() if owned_target > hold_target else import_reindex_commit_batch()
            else:
                hold_target = reindex_collecting_hold_target_s()
                commit_batch = (
                    max(import_reindex_commit_batch(), default_reindex_commit_batch())
                    if hold_target > 0 else default_reindex_commit_batch()
                )
            workers = all_cores_worker_count() if idle else None
            # Deferral rides the SAME exclusivity signal as the commit width: a batch
            # that is not exclusive keeps maintaining its counters inline, and the marker
            # (if an earlier batch opened one) simply stays open until the final
            # reconcile -- a mixed run is still honest, just less deferred.
            defer = _open_deferral_once() if idle else False
            # THE WRITER THAT ARRIVES (write-gate holds). The width above is the CEILING on a batch; a batch also commits once it
            # has held the gate for the hold target or another writer is queued behind it, so a save from the UI never waits for
            # 200 articles. Resolved here, per batch, beside the width, for the same reason: the operator may change the knob
            # between batches, and the value used is PUBLISHED with the seconds it produced.
            flush_policy = (
                reindex_flush_policy(hold_target, owned_target_s=owned_target, owned=_collector_idle)
                if owned_target is not None and owned_target > hold_target
                else reindex_flush_policy(hold_target)
            )
            st: dict = {}
            guard_stopped = {"stopped": False}
            with corpus_lease("reindex-resume"):
                res = reindex_imported_articles(
                    bid,
                    commit_batch=commit_batch,
                    workers=workers,
                    defer_counters=defer,
                    should_flush=flush_policy,
                    stats=st,
                    # ONE epoch bump per RUN (below), not one per batch: the bump takes the
                    # single-writer gate and commits, and a backlog of many imports is ONE
                    # logical mutation of the derived rows.
                    bump_epoch=False,
                    progress_cb=_progress,
                    # The stop and the yield as ever, and from the call's second poll on a latch that holds (B1; see _batch_should_stop).
                    should_stop=_batch_should_stop(guard_stopped),
                )
            # The batch's articles count toward the bar once, when the batch is over; a call the guard ended is one pass of it.
            if not guard_stopped["stopped"]:
                walked += int(b["articles"])
            out["batches"].append(
                {
                    "batch_id": bid,
                    "exclusive_settings": idle,
                    # Published beside the seconds it produced, for the same reason
                    # exclusive_settings is: a batch's numbers cannot be read without
                    # knowing which regime produced them.
                    "counters_deferred": defer,
                    # This pass ended at a window boundary because a storage latch held; the batch is run again, from its cursor.
                    **({"ended_for_storage_guard": True} if guard_stopped["stopped"] else {}),
                    **res,
                }
            )
            out["articles_reindexed"] += int(res.get("reindexed") or 0)
            out["articles_failed"] += int(res.get("failed") or 0)
            _accumulate(
                run, st, commit_batch=commit_batch, idle=idle,
                hold_target_s=owned_target if owned_target is not None and owned_target > hold_target else hold_target,
                # The count that RAN, resolved the way precompute_batch resolves it (the env var first), never the request.
                workers=worker_count(workers),
            )
            ctx.set_metrics(_drain_metrics(run))
            if guard_stopped["stopped"]:
                queue.insert(0, b)
        clean_end = not out["stopped"]
    finally:
        # R825: the window's indexes are rebuilt here, FIRST (the counter reconcile below reads the covering
        # index), under the corpus lease so a swap waits for the rebuild rather than landing under it. EXCEPT
        # when an import claims the machine: the restore waits only _STOP_FOR_RESTORE_S for this job, and a
        # rebuild over a corpus is longer, so the marker is LEFT OPEN. The working copy carries it, and the
        # drain the import starts again adopts it and rebuilds at its end; a process that dies meanwhile is
        # healed by the background heal at the next start (bulk_build.start_heal). Never silently missing.
        if not ix_window.get("open"):
            # Ask the store again: a marker that appeared during the run (the background heal declines while this
            # drain runs) is this run's to finish too, never left for a next start.
            try:
                with session_scope() as _s:
                    _marker = _bb.read_state(_s)
                    # An unreadable marker reads as open (``read_state``) but names nothing to rebuild: the
                    # heal and the disclosure keep it; this run takes no lease for it.
                    if _marker is not None and _marker["planned"]:
                        ix_window.update(open=True, adopted=True)
            except Exception as exc:  # noqa: BLE001 - the next start's heal asks again
                log_failure(_LOG, "re-index drain: could not read the index-window marker", exc, level=logging.INFO)
        if ix_window.get("open"):
            if _yield_to_import():
                ix_window["left_open_for_import"] = True
            elif _guard_engaged_now():
                # R398: the rebuild writes every index through the write-ahead log; while the storage guard holds it
                # waits, the marker kept, for the next drain run or the heal at the next start.
                ix_window["left_open_for_storage_guard"] = True
            else:
                def _rebuilding(done: int, total: int) -> None:
                    n = min(done + 1, total)
                    ctx.set_progress(detail=Framed(_bb.FRAME_REBUILDING.format(index=n, total=total), _bb.FRAME_REBUILDING, index=n, total=total))

                try:
                    with corpus_lease("reindex-resume"), session_scope() as _s:
                        ix_window.update(_bb.finish_window(_s, on_progress=_rebuilding))
                    if ix_window.get("waiting"):
                        ctx.set_progress(detail=_bb.waiting_line(ix_window["waiting"]))
                except Exception as exc:  # noqa: BLE001 - the marker stays; the heal finishes it
                    log_failure(_LOG, "re-index drain: index rebuild failed; the marker stays for the heal", exc, level=logging.WARNING)
            out["index_window"] = {k: v for k, v in ix_window.items() if k != "waiting"}
            if not ix_window.get("complete"):
                # Row 567: a window this run leaves open (an import, the guard, short room, a failed rebuild) is asked about
                # again while the process runs, not only at the next start. The loop starts nothing while this job runs.
                _bb.ensure_heal_retry()
        # In a finally for the same reason as the bump below, and BEFORE it: whatever
        # ended the run -- a cancel, a crash on the last batch -- the counters it stopped
        # maintaining must be reconciled and the disclosure lifted. A run that ends early
        # still reconciles: the articles it DID re-index are committed, so their counters
        # are drifted whether or not the drain finished. finish_deferral never raises, and
        # leaves the marker open if it could not finish, so an interrupted drain degrades to
        # an honest `estimated` rather than to a silent `exact`.
        #
        # EXCEPT WHILE AN IMPORT OWNS THE MACHINE (2026-09-27). The reconcile is an
        # unbounded whole-corpus sweep committing slice by slice on the LIVE file, and an
        # import that made this drain yield is about to snapshot that file, merge into the
        # copy and swap it in. Run beside it, the sweep straddled the swap: slices it
        # reconciled after the snapshot were discarded with the old file, it carried on
        # against the new one, completed, and closed the marker there -- `exact` over
        # counters it never reconciled. Reproduced with the app's own finish_deferral,
        # snapshot and swap on 300,000 keywords, snapshot at 30% of the sweep and swap at
        # 60%: the new file had no marker, read `exact`, and held 27,143 drifted keywords,
        # exactly the slices reconciled between the two (0 when the sweep ended first).
        # So on a yield the marker is LEFT OPEN, counters read `estimated`, and the drain
        # the import queue restarts after its run closes it. The sweep that does run holds
        # a corpus lease, so a swap waits for it rather than landing under it, and stops at
        # its next slice if an import claims the machine meanwhile.
        #
        # A marker an EARLIER run left open that way is this run's to close when it ends
        # cleanly, even if this run never deferred (a restarted drain that finds the
        # collector running has no marker of its own, and would otherwise leave that one
        # open for good).
        #
        # THE EPOCH BUMP COMES FIRST, then again after a reconcile that finished. The sweep
        # below runs for minutes on a large corpus (86-104 s a pass on 3 million keywords), and
        # a run killed inside it never reaches a bump placed after it: the next run finds no
        # batch left, walks none, and never bumps, so a rollup built from the middle of this
        # run would keep the old numbers of rows changed in place under their old ids. The first
        # bump covers the mention rows (the sweep touches counters, not rows); the second covers
        # the counters the rollup's keyword table copies, so a rollup built between the two is
        # rebuilt once the sweep has ended. An extra bump is only ever an extra, correct rebuild.
        #
        # THE REMAINING BOUND, and the condition it stands on. A lost end bump leaves the next
        # run with no batch to walk and so no bump of its own. It is lost by a hard kill between
        # the last batch's completion stamp and this line, and equally by a bump that FAILS
        # (``_bump`` and ``bump_corpus_epoch`` swallow their errors, by design: a coordination
        # write may not break the drain). A second window mirrors it: ``finish_deferral``
        # (store.py) calls ``close_deferral`` (counter_deferral.py), which closes the marker a
        # moment before the reconciled bump below.
        # What is exposed is a rollup built from the middle of the run, and not only to counts:
        # an attribution change (country, language, source, extractor), a deleted row and a row
        # missing from the snapshot the build read are all invisible to an id-tail refresh.
        # Today that is bounded by the serving layers' backstop rebuilds
        # (``rollup_serve._BACKSTOP_S`` and ``map_serve._BACKSTOP_S``, one hour each), which
        # rebuild regardless of the token. THAT HOLDS ONLY FOR THE IN-MEMORY SERVE: with the
        # persisted store active, ``_refresh_persisted_build`` merges only the tail while the
        # epoch is unchanged, so a lost bump would be UNBOUNDED there. The persisted store is off
        # today only because the httpfs pins in ``configs/external_artifacts.yml`` are blank
        # (``tests/test_reindex_drain_settings.py`` fails the day they are filled, pointing
        # here). A persisted "bump owed" marker is the fix that day, not before: it would add a
        # second place that says whether the corpus changed, which is the thing the epoch is.
        if batches:
            _bump("reindex-resume:end")
        window = _yield_to_import()
        leftover = False
        if not deferring and clean_end and not ctx.stopping and not window:
            try:
                with session_scope() as _s:
                    leftover = is_deferral_open(_s)
            except Exception as exc:  # noqa: BLE001 - unreadable: the next run looks again
                log_failure(_LOG, "could not read the counter-deferral marker", exc, level=logging.WARNING)
        if (deferring or leftover) and window:
            out["counter_reconcile"] = {
                "reconciled": False, "closed": False, "complete": False,
                "deferred": (
                    "an import has claimed the machine, so the whole-corpus counter sweep "
                    "does not run beside it; the counters stay disclosed as estimated until "
                    "the drain the import queue restarts after its run completes the sweep"
                ),
            }
        elif deferring or leftover:
            try:
                with corpus_lease("reindex-resume"), session_scope() as _s:
                    out["counter_reconcile"] = finish_deferral(_s, should_stop=_yield_to_import)
                if leftover:
                    out["counter_reconcile"]["left_by_an_earlier_run"] = True
            except Exception as exc:  # noqa: BLE001 - never let it mask what ended the run
                log_failure(_LOG, "deferred-counter reconcile failed", exc, level=logging.WARNING)
        # Every run that reconciled counters bumps again here, with or without a batch of its
        # own: a resumed run with nothing pending can still close a sweep an earlier run left
        # open (killed inside it, or stopped for an import), and a rollup built since keeps the
        # keyword table it copied before that reconcile until an epoch change.
        if out.get("counter_reconcile", {}).get("reconciled"):
            _bump("reindex-resume:reconciled")
    # A cancel during the LAST batch leaves the loop normally, so the top-of-loop check
    # never sees it -- without this, a partial run would report stopped:false and read as
    # a completed drain. reindex_imported_articles takes should_stop, so it genuinely can
    # return early on the final batch. The same holds for an import window opening
    # mid-batch, and the two are reported apart: a cancel is the operator's decision, a
    # yield is ours, and only the second one restarts itself.
    if ctx.stopping:
        out["stopped"] = True
    elif _yield_to_import():
        out["stopped"] = True
        out["paused_for_import"] = True
    # Re-read rather than infer: a batch only leaves the backlog when it was stamped
    # complete, so this reports what is actually LEFT, not what we believe we did.
    after = reindex_backlog()
    out["remaining"] = after.get("articles_pending") if after.get("available") else None
    out["remaining_unreadable_reason"] = None if after.get("available") else after.get("reason")
    # The same split the job published live, banked in the result so a finished run is
    # still readable after the live channel is cleared by the next start.
    out["stats"] = _drain_metrics(run)
    return out


_REINDEX_RESUME_JOB = register_job(
    BackgroundJob(
        "reindex-resume",
        "finishing the re-index of imported articles",
        _reindex_resume_worker,
        is_writer=True,
        cancellable=True,
        # Stopping it loses nothing: the per-article watermark resumes where it stopped. So a committing restore stops it rather than
        # refusing because of it (R659); the import starts it again when it ends (hand_off_reindex, or the queue at the end of its run,
        # when the re-index is deferred, the default), and a restore that refuses after stopping it starts it again at once.
        stops_for_restore=True,
    )
)


@router.post("/reindex-backlog/resume")
def reindex_backlog_resume() -> dict:
    """Finish the pending re-index as a visible, cancellable background job.

    The half the guard was missing: the backlog was reported and then nobody could act
    on it from the app. Idempotent and resumable -- safe to start, stop and start again.
    An already-running job returns its status with ``started: false`` rather than 409,
    so a double-click can never look like an error. Pressed while an import is being committed, it is held (row 383) and the job
    starts when the import ends: ``started: false`` with ``held_for_import: true``."""
    from src.jobs.background import StartHeldForRestore

    held = False
    try:
        st = _REINDEX_RESUME_JOB.start()
        st["started"] = True
    except RuntimeError as exc:
        held = isinstance(exc, StartHeldForRestore)
        st = _REINDEX_RESUME_JOB.status()
        st["started"] = False
    if held:
        st["held_for_import"] = True
    return st


@router.get("/reindex-backlog/resume/status")
def reindex_backlog_resume_status() -> dict:
    """Live status of the re-index resume job, plus the BACKLOG it drains.

    ADDITIVE (2026-09-16, Q204 = a): every key the job already published is
    unchanged; ``backlog`` is new. It is here rather than behind a second poll
    because stage 4 of the import lifecycle needs both facts to say anything true --
    the job answers *is a drain running and how far has it got*, the backlog answers
    *how much is left*, and an idle job's ``total`` is a stale number from whenever
    it last ran, which on its own reads as "nothing to do". ``backlog.available:
    false`` still means the backlog could not be READ, never that it is empty.

    One poll chain, one read (Q206): the import dialog's stage-4 row polls this and
    nothing else.

    WHAT THE BACKLOG READ COSTS, measured rather than assumed before it was put on a
    polled route. ``_BACKLOG_SQL`` is an index-only seek per PENDING batch over the
    ``merged_rows`` primary key, so it is LINEAR IN THE PENDING ARTICLE COUNT and
    free once the backlog is empty. On a fresh PLAINTEXT SQLite fixture (3 pending
    batches, five times as many non-article rows beside them, ANALYZE run, five
    repetitions, median): **0.97 ms at 10,000 pending articles, 10.5 ms at 100,000,
    101.9 ms at 1,000,000.** That is a floor -- the encrypted store pays the codec on
    top -- and 102 ms is far too much for a one-second poll, which is why the client
    paces THIS read at 5 s inside its single chain while the queue status keeps the
    1 s cadence. The figure moves on the scale of minutes, so nothing is lost.

    R415 (2026-11-07): "owes nothing" is TWO stamps (keyword and places-and-entities), so ``_BACKLOG_SQL`` joins
    ``article_www_stamps`` through the keyword stamp, one more primary-key probe per stamped pending article. The
    same fixture at 1,000,000 pending articles on this machine (the median of five; only comparable with itself),
    the statement before / after, in ms: no stamps 99.7 / 129.7, a keyword stamp on every article 123.9 / 144.1,
    both stamps on every article 162.2 / 180.7. That is 20 to 30 ms more at a million pending articles and
    nothing when none are pending; the 5 s pacing above stands.

    THE STAND-IN QUESTION (E3, 2026-10-12). The owed count leaves out the stand-ins a salvage copy wrote
    (they are never re-indexed), which the second statement, ``_BACKLOG_LOST_SQL``, asks from the stand-in
    side: the hash index names them (a covering range, no article row) and each is looked up in
    ``merged_rows``, so its cost follows the number of stand-ins, not the number of pending articles. THE
    ORDER IS FORCED (``CROSS JOIN``): SQLite chooses it unforced only once the store has statistics, and a
    salvage copy is a fresh file that has none until the next boot's optimize; on a store never analysed the
    unforced statement started from ``merged_rows`` and fetched an article row for every pending row.
    Measured the same way as above (the same fixture, the median of five; this machine's figures are not the
    ones above, only comparable with each other; two runs, so a range where they differ, and the spread
    from run to run on this machine is about 50 ms), at 1,000,000 pending articles, in ms. Columns: the read
    with no stand-in question / the first version of the question, ``m.row_id IN (the hash range)`` tested
    for every pending row / the two statements with the order left to the planner / the two statements as
    they are:

        a store never analysed, no stand-in:      216 / 322 / 481 / 217
        a store never analysed, 1,000 stand-ins:  214 / 500 / 507 / 219
        after ANALYZE, no stand-in:               216-237 / 359-369 / 228-231 / 218-271
        after ANALYZE, 1,000 stand-ins:           236-246 / 481-528 / 223-250 / 222-247
        after ANALYZE, 100,000 stand-ins:         221 / 616 / 342 / 344

    (The two never-analysed rows are the first case of a run, the only one on a freshly built file. The
    probe's later no-statistics cases reused the file and deleted the statistics rows on a connection that had
    already loaded them, so they ran with the previous case's statistics and the unforced statement was fast
    there (212 to 342 ms); a connection opened after the rows were deleted chooses the slow order again, so
    only the forced order is safe. The first version of the question is the one that was replaced.) At 100,000 pending articles (one run), same columns: never analysed, no stand-in: 24 / 33 / 52 /
    23; after ANALYZE, no stand-in: 22 / 32 / 23 / 24; after ANALYZE, 10,000 stand-ins: 22 / 52 / 32 / 32. The
    statements return the same counts: the probe compared them row for row before the first version was
    dropped.
    """
    from src.analytics.engine_change import boot_library_change
    from src.api.jobs import reindex_backlog_cached

    st = _REINDEX_RESUME_JOB.status()
    # Row 787: the figures above did not hold on a large encrypted store during an import (2.08 s mean, 13.1 s at most, read
    # 43,266 times in 71 h by this poll), so the polled route takes the reading the task manager already shares
    # (``jobs.reindex_backlog_cached``: one read at a time, re-read when the pending imports or this job change, otherwise at
    # most every 30 s or ten times its own duration, and marked with its age). ``GET /reindex-backlog`` stays the uncached read.
    st["backlog"] = reindex_backlog_cached()
    # Row 553 (ruling point 3): what boot found before it asked for this drain -- carried articles whose libraries changed since --
    # held for the process, so the drain's first statement says it however late the screen opens. None when boot found none.
    st["library_change"] = boot_library_change()
    return st


@router.post("/reindex-backlog/resume/cancel")
def reindex_backlog_resume_cancel() -> dict:
    """Stop at the next batch boundary. The durable watermark resumes exactly."""
    _REINDEX_RESUME_JOB.cancel()
    return _REINDEX_RESUME_JOB.status()


# --------------------------------------------------------------------------------------------------------------------------
# Row 428 (R835 (b)): the safety copies, and one deleted by hand per click.
# --------------------------------------------------------------------------------------------------------------------------


def _safety_copy_busy() -> list[str]:
    """What is running that a safety copy is never deleted beside: an import, a restore, a backup, a snapshot or an erase. A
    source that cannot say is named as running, never as idle."""
    busy: list[str] = []

    def ask(label: str, probe: Callable[[], bool]) -> None:
        try:
            running = bool(probe())
        except Exception:  # noqa: BLE001 - unreadable = running
            running = True
        if running and label not in busy:
            busy.append(label)

    def _import_running() -> bool:
        from src.backup.import_queue import get_import_queue

        return get_import_queue().status().get("state") == "running"

    def _export_running() -> bool:
        from src.backup.export_job import running_export_label

        return running_export_label() is not None

    def _folder_running() -> bool:
        from src.backup.folder_backup import get_folder_manager

        return bool(get_folder_manager().status().get("running"))

    def _volume_running() -> bool:
        from src.backup.volume_job import get_volume_manager

        return bool(get_volume_manager().status().get("running"))

    def _staging() -> bool:
        from src.backup.stream_backup import any_active_staging

        return any_active_staging()

    def _erase() -> bool:
        from src.api import safety

        # an erase running (the panic wipe or the full overwrite), or one that ran: the app must be restarted after it (R805)
        return safety._PANIC_RUNNING.is_set() or safety._ERASE_LOCK.locked() or safety._PANIC_DONE.is_set()

    ask("an import", _import_running)
    ask("an import or restore", exclusive_window_open)
    ask("a restore", restore_marker.restore_in_progress)
    ask("a backup", _export_running)
    ask("a backup", _folder_running)
    ask("a backup or restore", _volume_running)
    ask("a backup, restore or snapshot", _staging)
    ask("an erase", _erase)
    return busy


@router.get("/safety-copies")
def safety_copies_list() -> dict:
    """The safety copies in the data folder (row 428): each one the app recorded when it made it, with its size, the date it
    was made and whether it can be deleted now; the others counted only. ``busy`` names what is running, if anything, during
    which none can be deleted. File names only, never the folder's path."""
    from src.backup import own_net
    from src.database import enc_leftover

    out = own_net.list_copies()
    out["busy"] = _safety_copy_busy()
    # Row 1048 (R1036, R1039): the encrypted copies an interrupted encryption left beside the stores, offered beside the safety
    # copies with the same Delete button; what each is comes from its own first bytes, never its name.
    out["leftovers"] = enc_leftover.list_leftovers()
    return out


class SafetyCopyDeleteBody(BaseModel):
    name: str
    confirm: bool = False


@router.post("/safety-copies/delete")
def safety_copy_delete(body: SafetyCopyDeleteBody) -> dict:
    """Delete ONE safety copy (row 428, R835 (b)). POST only, through the Origin check every state-changing request passes,
    and only with ``confirm: true`` (the page's confirmation names the copy, its size and date). Never a bulk delete."""
    if not body.confirm:
        raise HTTPException(status_code=400, detail="confirm=true is required: this deletes a safety copy of your corpus.")
    from src.backup import own_net

    # the function itself: asked first, and again under the delete's own lock just before the file is opened
    return own_net.remove_copy(body.name, busy=_safety_copy_busy)


@router.post("/leftover-copies/delete")
def leftover_copy_delete(body: SafetyCopyDeleteBody) -> dict:
    """Delete ONE ``<store>.enc-<time>`` copy an interrupted encryption left (row 1048; R1036, R1039). POST only, through the
    Origin check every state-changing request passes, and only with ``confirm: true`` (the page's confirmation names the file, its
    size and what its first bytes say it is). Refused while an encryption or another listed job runs, or when the file is one of
    the stores in use. A plaintext or unread one is overwritten first. Never a bulk delete."""
    if not body.confirm:
        raise HTTPException(status_code=400, detail="confirm=true is required: this deletes a copy of one of your stores.")
    from src.database import enc_leftover

    return enc_leftover.remove_leftover(body.name, busy=_safety_copy_busy)


# --------------------------------------------------------------------------------------------------------------------------
# Row 1497: the unencrypted files "Encrypt this corpus" leaves behind, listed, and one erased by hand per click.
# --------------------------------------------------------------------------------------------------------------------------


@router.get("/unencrypted-files")
def unencrypted_files() -> dict:
    """What the passphrase does not cover among the app's own copies, the anchor book and the signing keys
    (:mod:`src.safety.leftovers`). File names only, never a folder's path. Read only."""
    from src.safety import leftovers

    return {**leftovers.find(), "busy": _safety_copy_busy()}


class UnencryptedEraseBody(BaseModel):
    place: str
    name: str
    id: str
    confirm: bool = False


@router.post("/unencrypted-files/erase")
def unencrypted_file_erase(body: UnencryptedEraseBody) -> dict:
    """Erase ONE listed file: overwritten, then deleted. Only with ``confirm: true`` (the page's confirmation names it), only the very
    file that was listed (``id``), and only when the list offers it: never the anchor book, a signing key, or a copy of a database
    that does not open or does not pass its check. Never a bulk erase."""
    if not body.confirm:
        raise HTTPException(status_code=400, detail="confirm=true is required: this erases a copy of one of your databases.")
    from src.safety import leftovers

    return leftovers.erase(body.place, body.name, body.id, _safety_copy_busy)


@router.post("/unencrypted-files/encrypt")
def unencrypted_file_encrypt(body: UnencryptedEraseBody) -> dict:
    """Encrypt ONE listed copy of a database where it is, with the passphrase the library is open with. Only with ``confirm: true``, only
    the very file that was listed (``id``). The encrypted file is checked before the unencrypted one goes; on any failure it stays."""
    if not body.confirm:
        raise HTTPException(status_code=400, detail="confirm=true is required: this replaces an unencrypted copy by an encrypted one.")
    from src.safety import leftovers

    return leftovers.encrypt(body.place, body.name, body.id, _safety_copy_busy)
