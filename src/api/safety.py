"""
Safety API: fetch-mode/proxy settings, encrypted backup/restore, panic wipe.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

All local, loopback-only, and (for the destructive/state-changing routes) protected by the
app's cross-origin refusal middleware. Each response states the honest limit of the
protection it provides — we never imply anonymity or at-rest secrecy we cannot deliver.
"""

from __future__ import annotations

import io
import logging
import threading

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from src.api import control_lane
from src.api.action_token import require_this_page
from src.monitoring.secret_scrub import UNREADABLE_TEXT, http_detail, scrub_and_reraise
from src.safety import settings as safety_settings
from src.safety.proxy_address import pool_problem, problem_text

_LOG = logging.getLogger("api.safety")

router = APIRouter(prefix="/api/safety", tags=["safety"])

# Phase 2 (the free-space overwrite) is offered only AFTER phase 1 in THIS process: a request to
# it with no panic behind it would fill the live corpus volume to the brim for nothing (audit
# A-011). The gate is at the route, not in ``full_secure_erase``, so the function and the
# uninstall flow that calls it directly are untouched. Held in memory on purpose: the app is
# restarted after a wipe, and a restarted app has nothing to scrub that a fresh panic could not
# name. ``_ERASE_LOCK`` keeps two overwrites from running at once on one volume.
_PANIC_DONE = threading.Event()
_ERASE_LOCK = threading.Lock()
#: How the last overwrite of this process ended, for a page whose request was cut off (None: none ended yet), and how many were started,
#: so that the page never takes an earlier one's answer for its own.
_LAST_OVERWRITE: dict | None = None
_OVERWRITES = 0


def overwrite_running() -> bool:
    return _ERASE_LOCK.locked()


def why_not_stopped_now() -> str | None:
    """Row 1627: what a stop of the app would cut short, as a sentence the pages translate (a locale key), or None. An overwrite cut short leaves
    its fill file on a nearly full disk; an erase cut short leaves data."""
    if overwrite_running():
        return "The free disk space is still being overwritten. Shut down the app when that has finished."
    if _PANIC_RUNNING.is_set():
        return "The app is erasing data or overwriting free disk space. Stop it when that has finished."
    return None


#: Set while a panic wipe runs (row 428: a safety copy is never deleted beside an erase).
_PANIC_RUNNING = threading.Event()

_PROXY_NOTE = (
    "Protected mode routes the app's web fetches through your proxy and sends a generic User-Agent, "
    "except in its API and dump requests to Wikimedia's servers: Wikimedia's API policy asks each tool "
    "to name itself, so those still name this one. The newsletter mailbox pull, OpenTimestamps "
    "anchoring and the local-AI downloads connect directly. "
    "We use and verify the proxy is set; we cannot guarantee anonymity — run and trust "
    "the proxy (e.g. Tor) yourself. SOCKS proxies such as Tor need nothing extra installed."
)


class SettingsUpdate(BaseModel):
    fetch_mode: str | None = None
    http_proxy: str | None = None
    # ETH-02/RM-03: opt-in for the one external-service call in the app
    # (DuckDuckGo topic discovery). Off by default; the UI states plainly that
    # the query leaves the machine.
    discovery_external_enabled: bool | None = None


class PassphraseBody(BaseModel):
    passphrase: str


class PanicBody(BaseModel):
    confirm: bool = False


class SecureEraseBody(BaseModel):
    confirm: bool = False
    # The free-space overwrite AFTER the panic erase (Single/Triple/Octuple pass; three are recommended, row 1627).
    passes: int = 1
    # Row 1627: a large disk takes longer than a browser waits for an answer. True asks only whether an overwrite is running and how the last one of
    # this process ended; it starts nothing.
    result: bool = False


class UninstallBody(BaseModel):
    confirm: bool = False
    # minimal (venv+launchers) | full (+app folder) | secure (+wipe data&keys) | custom.
    mode: str = "minimal"
    # Only consulted when mode == "custom"; each off by default (data dies only on opt-in).
    remove_folder: bool = False
    wipe_data: bool = False
    # R1208: the box for a library kept outside the data folder, off by default: the path the page showed for it. Erased only with
    # the data, and only when that is still the library's path; any other text erases nothing there.
    wipe_library: str = ""
    # Optional free-space scrub (Single/Triple/Octuple pass), on top of
    # the crypto-erase, run by the watcher AFTER the data dir is wiped. Only meaningful
    # when data is actually wiped (secure/custom+wipe_data); ignored otherwise. Parity
    # with /api/safety/secure-erase's post-panic offer -- a Secure uninstall should get
    # the same optional pass count, not just Panic wipe.
    passes: int | None = None


def _uninstall_flags(body: UninstallBody) -> tuple[bool, bool]:
    """Resolve (remove_folder, wipe_data) from the chosen mode. Data is destroyed ONLY
    in 'secure' (or an explicit 'custom' opt-in) — never in minimal/full."""
    mode = (body.mode or "minimal").lower()
    if mode == "minimal":
        return False, False
    if mode == "full":
        return True, False
    if mode == "secure":
        return True, True
    if mode == "custom":
        return bool(body.remove_folder), bool(body.wipe_data)
    raise HTTPException(status_code=400, detail=f"unknown uninstall mode: {body.mode!r}")


def _settings_payload(s: safety_settings.SafetySettings) -> dict:
    """The stored fields, the proxy note, ``transport``: how a fetch actually leaves, read
    through the fetch path's own reader (the consent popup's lane lines), and
    ``proxies_in_use``: the proxy address as protected mode uses it, beside the stored one, and
    ``proxy_problem``: why the one (or the first of the pool) protected mode would use cannot be, or null."""
    from src.safety.fetcher import proxies_in_use, transport_summary

    return {**s.to_dict(), "note": _PROXY_NOTE, "transport": transport_summary(s), "proxies_in_use": proxies_in_use(s),
            "read_failed": bool(s.read_failed), "proxy_problem": pool_problem(s.http_proxies or [s.http_proxy])}


@router.get("/settings")
def get_settings() -> dict:
    return _settings_payload(safety_settings.load_settings())


@router.put("/settings")
def update_settings(body: SettingsUpdate) -> dict:
    try:
        s = safety_settings.save_settings(body.model_dump(exclude_unset=True))
    except safety_settings.ProxyAddressError:
        # One of the fixed sentences, whole: a scrub would take a password that is an ordinary word out of it.
        raise HTTPException(status_code=400, detail=problem_text((body.http_proxy or "").strip())) from None
    except safety_settings.SafetySettingsError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    # A damaged stored value was replaced by this save: the fields it did not supply are back at their defaults, and say so.
    # The settings shown are read again: ``s`` is what was stored, and an ``OO_FETCH_MODE`` or ``OO_HTTP_PROXY`` override decides
    # what is used (as ``GET`` answers).
    return {
        **_settings_payload(safety_settings.load_settings()),
        "reset": list(getattr(s, "reset_fields", []) or []),
        # R765: the AI-install steps this switch to protected mode stopped (kinds only), so the page can say so.
        "stopped_ai_installs": list(getattr(s, "stopped_ai_installs", []) or []),
    }


@router.post("/backup/encrypted")
def encrypted_backup(body: PassphraseBody) -> StreamingResponse:
    """Download a passphrase-encrypted snapshot of the corpus (AES-256-GCM + scrypt)."""
    from src.analytics.split_gate import refuse_when_split

    refuse_when_split(backup=True)  # R1046 (row 1090): covers every part of the library or is not made
    from src.backup.sqlite_backup import BackupError
    from src.safety import make_encrypted_backup
    from src.safety.crypto import EncryptionError

    if not body.passphrase:
        raise HTTPException(status_code=400, detail="a passphrase is required")
    # The passphrase typed into this request is not held by the process, so the nets that read what it holds cannot know it, and
    # an engine's error can quote the statement that carried it: what escapes the block is converted.
    with scrub_and_reraise(_LOG, "encrypted backup failed", body.passphrase):
        try:
            blob = make_encrypted_backup(body.passphrase)
        except (EncryptionError, BackupError) as exc:
            # BackupError includes the encrypted-store refusal (an encrypted corpus
            # must use the streaming encrypted backup, not this decrypt-to-plaintext
            # path) — surface it as a clean 400, never an ungraceful 500.
            raise HTTPException(status_code=400, detail=http_detail(exc, "", body.passphrase, withheld=UNREADABLE_TEXT)) from None
    return StreamingResponse(
        io.BytesIO(blob),
        media_type="application/octet-stream",
        headers={"Content-Disposition": "attachment; filename=open-omniscience-backup.ooenc"},
    )


# NOTE: POST /api/safety/restore/encrypted (decrypt + REPLACE the live corpus)
# was REMOVED on 2026-06-13 (maintainer ruling: restore is additive-only).
# Restoring goes exclusively through the merge engine (the oo-backup-2 artifact +
# POST /api/backup/import-queue/start or /api/backup/legacy/restore), which never
# overwrites the corpus. Encrypted
# backup CREATION (POST /api/safety/backup/encrypted) stays.


#: R813 row 389: said after S7 when the app closes itself after the panic result.
APP_CLOSING_SENTENCE = "The app is closing itself now, so that the key leaves its memory. Open the app again to go on."


@router.post("/panic", dependencies=[Depends(require_this_page)])
async def panic_route(body: PanicBody) -> dict:
    """The emergency wipe, never behind another request (row 1337). Once the page, the token and the confirmation are checked, the app goes offline HERE, before the
    erase starts, and it stays offline whatever the erase answers. Every child process is ended beside the erase, which waits for none of them."""
    if not body.confirm:
        raise HTTPException(status_code=400, detail=_PANIC_UNCONFIRMED)
    from src.ingest import end_what_the_switch_stops, engage_kill_switch
    from src.safety.children import end_every_child, start_no_more

    engage_kill_switch()
    start_no_more()
    control_lane.at_once(end_what_the_switch_stops)
    control_lane.at_once(end_every_child)
    return await control_lane.wipe(lambda: _panic_and_end_once_more(body))


def _panic_and_end_once_more(body: PanicBody) -> dict:
    """The wipe, then the children once more: a re-index may have been starting its workers. With the wipe itself, not its request, which may be gone by then."""
    from src.safety.children import end_every_child

    try:
        return panic(body)
    finally:
        control_lane.start(end_every_child)


_PANIC_UNCONFIRMED = "set confirm=true to wipe (irreversible)"


def panic(body: PanicBody) -> dict:
    """Irreversibly crypto-erase the local data dir (DB, keys, caches). Requires
    confirm=true, sent from the app's own page (row 1034, R1032: this server's Origin and the per-start token,
    :mod:`src.api.action_token`). Answers while the store is locked too: a locked app can be wiped without its passphrase.

    Phase 1 of the two-phase wipe (audit OO-02): destroys the SQLCipher salt page, so that without the
    passphrase nothing in the encrypted corpus can be read, then removes the data dir —
    fast enough to complete even under seizure. Someone holding the disk and the passphrase may still find a copy
    of that page in freed blocks (row 1579), so the caller offers the full pass below, and recommends it. The response
    reports whether the corpus was encrypted (``encrypted_corpus``). The app must be restarted afterwards. See the honest limit in the
    response.
    """
    if not body.confirm:
        raise HTTPException(status_code=400, detail=_PANIC_UNCONFIRMED)
    from src.safety import panic_wipe

    _PANIC_RUNNING.set()
    try:
        report = panic_wipe(confirm=True)
    finally:
        _PANIC_RUNNING.clear()
    from src.ingest import kill_switch_active

    report["offline"] = kill_switch_active()
    _PANIC_DONE.set()
    if report.get("drive_key_in_memory") is True:
        # R813 row 389: the key to the drive's data stays in this process until it ends, so it ends now, once this answer is sent.
        from src.safety.panic import exit_after_panic

        exit_after_panic()
        report["app_closing"] = True
        # S7 keeps the cost and drops "close the app now": the app is closing itself, said right after it.
        from src.safety.crypto_erase import _DRIVE_KEY_IN_MEMORY_SENTENCE as S7

        limit = str(report.get("limit") or "").replace(S7, S7.split(": ")[0] + ".")
        report["limit"] = f"{limit} {APP_CLOSING_SENTENCE}".strip()
    from src.safety.crypto_erase import answerable

    return answerable(report)


@router.post("/secure-erase", dependencies=[Depends(require_this_page)])
def secure_erase(body: SecureEraseBody) -> dict:
    """Phase 2: a full free-space overwrite of the corpus volume after /panic, ``passes`` times (1/3/8; three are recommended).
    Requires confirm=true, sent from the app's own page (row 1627, R1242: as the wipe itself, :mod:`src.api.action_token`), and a
    panic wipe in this process. Answers while the store is locked, which is what this process is once an encrypted library is erased.

    It is the step against someone who has the disk and the passphrase (row 1579). It waits until the wipe has let go of the files
    it deleted, whose blocks are not free before that. Honest limit: a byte overwrite does not guarantee erasure on SSD/flash/CoW media.

    ``result=true`` starts nothing: ``{"running": bool, "run": how many were started, "result": the last one's answer or null}``."""
    global _LAST_OVERWRITE, _OVERWRITES
    if body.result:
        return {"running": overwrite_running(), "run": _OVERWRITES, "result": _LAST_OVERWRITE}
    if not body.confirm:
        raise HTTPException(status_code=400, detail="set confirm=true to run the full overwrite")
    if not _PANIC_DONE.is_set():
        raise HTTPException(
            status_code=400,
            detail="the full overwrite follows a panic wipe: run /api/safety/panic first",
        )
    from src.safety.crypto_erase import full_secure_erase

    if not _ERASE_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="a full overwrite is already running")
    try:
        _LAST_OVERWRITE, _OVERWRITES = None, _OVERWRITES + 1
        _LAST_OVERWRITE = full_secure_erase(body.passes)
        return _LAST_OVERWRITE
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    finally:
        _ERASE_LOCK.release()


@router.get("/uninstall/plan")
def uninstall_plan(mode: str = "minimal", remove_folder: bool = False,
                   wipe_data: bool = False, wipe_library: bool = False) -> dict:
    """Preview exactly what a given uninstall mode would remove — deletes NOTHING.

    The UI calls this before confirming so the user sees the precise paths (informed
    consent). Data is only ever in the plan for 'secure' or an explicit 'custom' opt-in."""
    body = UninstallBody(mode=mode, remove_folder=remove_folder, wipe_data=wipe_data)
    rf, wd = _uninstall_flags(body)
    from src.safety.uninstall import overwrite_limit_fields, plan_uninstall

    plan = plan_uninstall(remove_folder=rf, wipe_data=wd, wipe_library=wipe_library)
    # Row 499 (R861 e): the preview's caveat is the same keyed limit the scheduled note carries, never a claim made in advance.
    return {**plan, **(overwrite_limit_fields(plan["wipe_data_dir"], bool((plan.get("data_scope") or {}).get("broad"))) if plan.get("wipe_data_dir") else {})}


@router.post("/uninstall", dependencies=[Depends(require_this_page)])
def uninstall(body: UninstallBody) -> dict:
    """Uninstall per the chosen mode, then stop the server. Requires confirm=true, sent from the app's own page (row 1034,
    R1032: :mod:`src.api.action_token`). Answers while the store is locked too.

    Modes (data dies only in 'secure'/'custom' opt-in): minimal = venv + launchers;
    full = + the app folder; secure = + wipe data & keys via the same crypto-erase as
    /api/safety/panic (destroys the SQLCipher salt page + keys, at any
    size). ``passes`` (1/3/8) optionally adds the same free-space
    scrub /api/safety/secure-erase offers after a panic wipe. Deletion happens in a
    detached watcher after the server exits — so the response returns first and the
    app shuts down cleanly."""
    if not body.confirm:
        raise HTTPException(status_code=400, detail="set confirm=true to uninstall")
    if (busy := why_not_stopped_now()) is not None:  # it stops the app too
        raise HTTPException(status_code=409, detail=busy)
    if body.passes is not None and body.passes not in (1, 3, 8):
        raise HTTPException(status_code=400, detail="passes must be one of (1, 3, 8)")
    rf, wd = _uninstall_flags(body)
    from src.safety.uninstall import request_uninstall

    return request_uninstall(confirm=True, remove_folder=rf, wipe_data=wd, wipe_library=body.wipe_library, passes=body.passes)
