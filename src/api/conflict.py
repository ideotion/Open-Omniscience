"""The conflict lane's API: what the library holds, the one consented fetch, and the offline import (row 1149, 0.8 row A).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

ONE route egresses, and it is gated: ``POST /fetch`` downloads this app's fixed UCDP release for one dataset from ucdp.uu.se
(``src/conflict/fetch.py``). It refuses with a 409 that NAMES airplane mode before any request (invariant #14e's corollary) and
with a 400 unless the caller says ``consent: true`` (invariant #14f): the UI passes the ONE network consent first. ``POST
/import`` reads a release file the person downloaded themselves through the same checks, and sends nothing, so it works in
airplane mode. Both run as the one background job, so the task manager shows the load and one load at a time is a fact of the
job kind; Stop on the job ends it once a download has arrived (airplane mode ends the download itself) or, while reading, within
10,000 rows read (skipped rows included) or at the next batch written, and the release held before stays live (``src/conflict/store.py``).
"""

from __future__ import annotations

import contextlib
import re
import threading
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from src.jobs.background import BackgroundJob, register_job

router = APIRouter(prefix="/api/conflict", tags=["conflict"])

#: The outcome of the last load in this process, for the status line and the diagnostics: a fixed token, never an error text.
_LAST: dict = {}
_LAST_LOCK = threading.Lock()
#: One imported file waiting for the job (bytes held in memory, never written to a temporary file).
_PENDING: dict[str, tuple[bytes, str]] = {}


def last_outcome() -> dict:
    with _LAST_LOCK:
        return dict(_LAST)


def _note(dataset: str | None, origin: str, ok: bool, reason: str | None, result: dict | None = None) -> None:
    with _LAST_LOCK:
        _LAST.clear()
        _LAST.update({"at": datetime.now(UTC).isoformat(timespec="seconds"), "dataset": dataset, "origin": origin,
                      "ok": ok, "reason": reason, "state": (result or {}).get("state")})


def _record_for_k13(dataset: str | None, origin: str, ok: bool, reason: str | None, result: dict | None = None) -> None:
    """K13's conflict block (row 1151): fixed tokens, the release version and its event count; never a name or a text."""
    with contextlib.suppress(Exception):  # a diagnostic never fails the load
        from src.monitoring.kpi import record_conflict_load

        r = result or {}
        record_conflict_load({"dataset": r.get("dataset") or dataset, "at": datetime.now(UTC).isoformat(), "origin": origin,
                              "ok": ok, "reason": reason, "state": r.get("state"), "version": r.get("version"),
                              "events": r.get("events")})


def _remove_worker(ctx, dataset: str, version: str | None, events: int | None) -> dict:
    """Row 1152 (R1098): the person's explicit removal of one held release (or, with no version, the clearing of rows a
    stopped removal left), as the same writer job as a load."""
    from src.conflict.store import remove_release
    from src.database.session import SessionLocal

    ctx.set_progress(done=0, total=1, detail="removing")
    try:
        result = remove_release(SessionLocal, dataset, version=version, events=events, stopping=lambda: ctx.stopping)
    except BaseException:
        # remove_release raises only before or at the pointer's guarded DELETE, so nothing was removed; after it, it reports
        # (only an interrupt at shutdown, KeyboardInterrupt or SystemExit, could pass after it).
        _note(dataset, "remove", False, "other")
        raise
    ctx.set_progress(done=1, total=1, detail="done")
    _note(dataset, "remove", True, None, result)
    if result.get("state") == "removed":  # not "held_again": a restore made a release held again, so none stayed removed
        _record_for_k13(dataset, "remove", True, None, result)
    return result


def _load_worker(ctx, *, origin: str, dataset: str | None = None, ticket: str | None = None, version: str | None = None,
                 events: int | None = None, held: dict | None = None) -> dict:
    if origin == "remove":
        return _remove_worker(ctx, dataset or "", version, events)
    if held is None or (dataset is not None and dataset not in held):
        # Every fetch and import names what its confirm showed: refused before any download or read, never let replace unchecked.
        _PENDING.pop(ticket or "", None)
        _note(dataset, origin, False, "other")
        raise ValueError("the release the confirm named as held is required")
    from src.conflict import fetch as F
    from src.conflict.files import ReleaseRefused, check_release
    from src.conflict.store import load_release
    from src.conflict.ucdp import ParseTally, UcdpFormatError, parse_ged_csv
    from src.database.session import SessionLocal

    try:
        if origin == "fetch":
            ctx.set_progress(done=0, total=3, detail="downloading")
            data, name = F.download(dataset or "")
            if ctx.stopping:
                raise InterruptedError("stopped")
            release = check_release(data, name)
            want = F.RELEASES[dataset or ""]["version"]
            if (release.dataset, release.version) != (dataset, want):
                raise F.FetchRefused("wrong_version", f"the file is {release.dataset} {release.version}, not {dataset} {want}; nothing was stored")
        else:
            data, name = _PENDING.pop(ticket or "", (b"", ""))
            release = check_release(data, name)
        del data
        ctx.set_progress(done=1, total=3, detail="reading")
        tally = ParseTally()
        with release.open() as stream:
            parsed = parse_ged_csv(
                stream, dataset=release.dataset, version=release.version, tally=tally, stopping=lambda: ctx.stopping
            )
            result = load_release(
                SessionLocal, parsed, dataset=release.dataset, version=release.version, origin=origin, tally=tally,
                stopping=lambda: ctx.stopping, progress=lambda n: ctx.set_progress(done=1, total=3, detail=f"{n} events read"),
                **_held_check(held, release.dataset),
            )
    except UcdpFormatError as exc:
        _note(dataset, origin, False, "not_a_release")
        _record_for_k13(dataset, origin, False, "not_a_release")
        raise ReleaseRefused(str(exc)) from None
    except BaseException as exc:
        from src.conflict.fetch import failure_reason

        why = failure_reason(exc, origin)
        _note(dataset, origin, False, why)
        _record_for_k13(dataset, origin, False, why)
        raise
    ctx.set_progress(done=3, total=3, detail="done")
    _note(release.dataset, origin, True, None, result)
    if result.get("state") != "held_changed":  # nothing happened: the person is asked again
        _record_for_k13(release.dataset, origin, True, None, result)
    return result


def _held_check(held: dict | None, dataset: str) -> dict:
    """R1098: what the person's confirm named as held for ``dataset`` (``{"ged": "26.1:300" | "none", ...}``), as
    ``load_release``'s check."""
    if held is None or dataset not in held:
        # Every fetch and import names what its confirm showed; a caller that does not is refused, never let replace unchecked.
        raise ValueError("the release the confirm named as held is required")
    return {"check_held": True, "expect_held": _parse_held(held[dataset])}


#: The confirm's own words for what is held: "none", or "<UCDP version>:<event count>".
#: The version is compared as given with the pointer's (a library restored before the shape check may hold any short version).
_HELD_REF = re.compile(r"none|([0-9][0-9.]{0,15}):([0-9]{1,9})")


def _parse_held(ref: str) -> tuple[str, int] | None:
    m = _HELD_REF.fullmatch(ref or "")
    if m is None:
        raise HTTPException(status_code=422, detail="held must be none or <version>:<events>")
    return None if ref == "none" else (m.group(1), int(m.group(2)))


#: A WRITER (the maintenance hold-off must see it). Cancellable: the load checks Stop every 10,000 rows read and between batches, and a stopped load
#: leaves the release held before live, so the Cancel button does what it says. A removal (row 1152) runs as this job too: its
#: pointer goes first, so a Stop between its batches leaves the release removed and rows no reader sees, which the next load clears.
_LOAD_JOB = register_job(
    BackgroundJob("conflict-load", "Loading UCDP conflict events", _load_worker, is_writer=True, cancellable=True)
)


class _FetchBody(BaseModel):
    dataset: str
    consent: bool = False
    #: R1098: what the consent named as held for this dataset ("none" or "<version>:<events>"); the load replaces only that.
    held: str | None = Field(default=None, max_length=32)


class _RemoveBody(BaseModel):
    dataset: str = Field(max_length=16)
    #: The release the confirm named; None asks to clear the rows a stopped removal left (no release is held then).
    #: The same shape the held reference accepts: a release held under an older shape can still be removed.
    version: str | None = Field(default=None, max_length=16, pattern=r"^[0-9][0-9.]{0,15}$")
    events: int | None = Field(default=None, ge=0, le=100_000_000)
    confirm: bool = False


@router.get("/status")
def conflict_status() -> dict:
    """What the library holds per dataset, the releases this app can fetch, and the last load's outcome. Local only."""
    from src.conflict.fetch import RELEASES, UCDP_HOST
    from src.conflict.files import MAX_FILE_BYTES
    from src.conflict.store import status
    from src.database.session import session_scope

    with session_scope() as db:
        held = status(db)
    return held | {
        "releases": {k: {"version": v["version"], "approx_bytes": v["approx_bytes"]} for k, v in RELEASES.items()},
        "host": UCDP_HOST, "max_file_bytes": MAX_FILE_BYTES, "last": last_outcome(),
    }


@router.post("/fetch")
def conflict_fetch(body: _FetchBody) -> dict:
    """Download this app's release for one dataset from ucdp.uu.se (EGRESSES) and make it the live one."""
    from src.conflict.fetch import RELEASES
    from src.ingest import kill_switch_active
    from src.ingest.fetch_verdict import NETWORK_REFUSED

    if body.dataset not in RELEASES:
        raise HTTPException(status_code=422, detail="unknown UCDP dataset")
    if kill_switch_active():
        raise HTTPException(status_code=409, detail=NETWORK_REFUSED)
    if not body.consent:
        raise HTTPException(status_code=400, detail="consent required: this downloads a file from ucdp.uu.se")
    if body.held is None:
        raise HTTPException(status_code=422, detail="held required: the release the consent named as held, or none")
    _parse_held(body.held)
    return _start(origin="fetch", dataset=body.dataset, held={body.dataset: body.held})


@router.post("/remove")
def conflict_remove(body: _RemoveBody) -> dict:
    """Remove the held release of one dataset, on the person's explicit request (row 1152, R1098). Sends nothing.

    The caller names the release it confirmed (version and event count) and says ``confirm: true``; a release that moved since
    (another load or a restore) is left alone and answered as ``moved``. Runs as the one conflict job, so it never overlaps a
    load and the maintenance hold-off sees it. With no version (none is held), it clears the rows a stopped removal left."""
    from src.conflict.store import DATASETS

    if body.dataset not in DATASETS:
        raise HTTPException(status_code=422, detail="unknown UCDP dataset")
    if not body.confirm:
        raise HTTPException(status_code=400, detail="confirm required: this removes a release and its events from this library")
    if body.version is not None and body.events is None:
        raise HTTPException(status_code=422, detail="the confirmed event count is required with a version")
    return _start(origin="remove", dataset=body.dataset, version=body.version, events=body.events)


def _start(**kw) -> dict:
    """Start the one conflict job unless a committing restore holds starts (row 383's hold, opened before the restore's first
    writer check): so a load or a removal never runs across a restore's swap."""
    from src.jobs.background import start_unless_restore_held

    try:
        said = start_unless_restore_held(_LOAD_JOB, **kw)
    except RuntimeError:
        return {"started": False, "job": _LOAD_JOB.status()}
    if said != "started":
        return {"started": False, "restore": True, "job": _LOAD_JOB.status()}
    return {"started": True, "job": _LOAD_JOB.status()}


#: The body types the import reads (the R315 pattern of the trail-bundle check): anything else, or none, answers 415 first.
IMPORT_CONTENT_TYPES = frozenset({"application/octet-stream", "application/zip"})


@router.post("/import")
async def conflict_import(request: Request) -> dict:
    """Load a UCDP release file the person downloaded themselves (a ZIP or a CSV). Sends nothing: works in airplane mode.

    The body is the file itself (``application/octet-stream``), its name in the ``name`` query parameter; it is read to at most
    the release bound and refused past it, before any check."""
    from starlette.concurrency import run_in_threadpool

    from src.conflict.files import MAX_FILE_BYTES, ReleaseRefused, check_release

    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type not in IMPORT_CONTENT_TYPES:
        # A browser sends text/plain, form and multipart bodies cross-site without a preflight (R315): never read them.
        raise HTTPException(status_code=415, detail="send the file as application/octet-stream or application/zip")
    name = (request.query_params.get("name") or "")[:200]
    # R1098: what the confirm named as held, per dataset; the file's own dataset is checked when the load replaces anything.
    held = {ds: (request.query_params.get(ds) or "")[:32] for ds in ("ged", "candidate")}
    for ref in held.values():
        _parse_held(ref)
    declared = (request.headers.get("content-length") or "").strip()
    if declared.isascii() and declared.isdigit() and (len(declared) > 12 or int(declared) > MAX_FILE_BYTES):
        raise HTTPException(status_code=413, detail=f"the file is larger than the {MAX_FILE_BYTES} bytes a UCDP release can be here")
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > MAX_FILE_BYTES:
            raise HTTPException(status_code=413, detail=f"the file is larger than the {MAX_FILE_BYTES} bytes a UCDP release can be here")
    data = bytes(buf)
    del buf
    try:
        # Off the event loop: the ZIP's directory and the CSV's first line are read here.
        release = await run_in_threadpool(check_release, data, name)
    except ReleaseRefused as exc:
        raise HTTPException(status_code=413 if exc.reason == "too_large" else 422, detail=str(exc)) from None
    if _LOAD_JOB.status().get("state") == "running":
        return {"started": False, "job": _LOAD_JOB.status()}
    ticket = f"{release.dataset}-{release.version}"
    _PENDING.clear()
    _PENDING[ticket] = (data, name)
    out = _start(origin="file", dataset=release.dataset, ticket=ticket, held=held)
    if not out["started"]:
        _PENDING.pop(ticket, None)
        return out
    return out | {"dataset": release.dataset, "version": release.version}


@router.get("/load/status")
def conflict_load_status() -> dict:
    """Live status of the load job (state, progress, result, error)."""
    return _LOAD_JOB.status()
