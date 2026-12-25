"""
Custody API: record, query, verify, and anchor chain-of-custody entries.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Exposes the src/custody package over the loopback REST API. Verification needs no
DB (a posted bundle is checked in-process), matching the offline guarantee of the
standalone scripts/verify_custody.py.
"""

from __future__ import annotations

import os

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from src.api.unique_body import BodyRepeatsAField
from src.custody import signing
from src.custody.anchor import AnchorError, AnchorUnavailable, available_providers, get_provider
from src.custody.log import (
    ACCEPTED_UNENDORSED_NOTE,
    ROTATION_ITEM,
    CustodyAction,
    CustodyLog,
    describe_export,
    scope_note,
)
from src.custody.settings import (
    VALID_ANCHORING,
    CustodySettingsError,
    CustodySettingsUnreadable,
    availability,
    load_settings,
    save_settings,
)
from src.custody.signing import (
    HybridSigner,
    KeyLockedError,
    KeyNotOpenedError,
    PostQuantumUnavailable,
    SigningError,
)
from src.custody.timestamp import ENTRY_REFUSED_OFFLINE, TimestampUnavailable
from src.monitoring.secret_scrub import http_detail
from src.utils.unique_json import REPEATED_FIELD

router = APIRouter(prefix="/api/custody", tags=["custody"])


_PQC_UNAVAILABLE = ("post-quantum signing is on and this custody log's key has an ML-DSA half, but the post-quantum "
                    "library is not installed here, so nothing was signed: install the 'pqc' extra. Turning post-quantum "
                    "signing off instead is recorded unendorsed, since the old post-quantum key cannot vouch for it "
                    "without the library, and a pinned check then asks for that record to be accepted by name")
_KEY_UNREADABLE = ("the custody signing key could not be read, so no bundle was signed: unlock the app with its "
                   "passphrase, or check the key folder")


def _log() -> CustodyLog:
    """A fresh log handle bound to the current data dir (honours OO_DATA_DIR)."""
    return CustodyLog()


_NO_ENTRIES = "no custody entries for that item"


def _read_log() -> CustodyLog:
    """The log opened to READ it (R694): a GET never creates the log file or a signing key. No log yet answers 404, as an
    item with no entries does."""
    try:
        return CustodyLog(create=False)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=_NO_ENTRIES) from exc


class LogRequest(BaseModel):
    item_id: str
    item_hash: str
    action: str
    actor: str | None = None
    metadata: dict | None = None


@router.post("/log")
def log_action(req: LogRequest) -> dict:
    """Append a signed, chained custody entry for an item."""
    try:
        action = CustodyAction(req.action)
    except ValueError as exc:
        valid = ", ".join(a.value for a in CustodyAction if a is not CustodyAction.KEY_ROTATION)
        raise HTTPException(status_code=400, detail=f"unknown action; use one of: {valid}") from exc
    if action == CustodyAction.KEY_ROTATION or req.item_id == ROTATION_ITEM:
        # The log writes its own key-rotation records; one posted here would name keys of the caller's choosing and
        # leave every later export of the log refused.
        raise HTTPException(status_code=400, detail="key-rotation records are written by the custody log itself")
    log = _log()
    try:
        entry = log.record(
            req.item_id, req.item_hash, action, actor=req.actor, metadata=req.metadata
        )
        return entry.to_dict()
    except ValueError:
        # The one ValueError left after the checks above: a lone surrogate, which no signature can cover (row 46).
        raise HTTPException(status_code=400, detail="a text field holds a character with no UTF-8 form (a lone "
                            "surrogate), so no signature can cover it") from None
    except CustodySettingsUnreadable:
        # The custody settings could not be read: nothing is signed under guessed preferences (PQC off, local anchoring).
        raise HTTPException(status_code=503, detail="the custody settings could not be read, so no entry was signed "
                            "under guessed preferences: try again once the database can be read") from None
    except PostQuantumUnavailable:
        raise HTTPException(status_code=503, detail=_PQC_UNAVAILABLE) from None
    except TimestampUnavailable as exc:
        # R618: in OpenTimestamps mode a Stop refuses the entry rather than give it a permanent local-only proof. The refusal names
        # the kill switch, so it is answered in its own words (503, as an unavailable anchor provider is), never a bare 500.
        raise HTTPException(status_code=503, detail=http_detail(exc)) from exc
    finally:
        log.close()


@router.get("/providers")
def list_providers() -> dict:
    """List anchor providers and their honest availability status."""
    return {"providers": available_providers()}


@router.post("/export")
def export(item_id: str | None = None) -> dict:
    """Export an offline-verifiable custody bundle (optionally for one item).

    A POST (R278 F2, R694): the export signs its head, so the first one creates the signing key and the log file."""
    try:
        log = _log()
    except SigningError:
        raise HTTPException(status_code=503, detail=_KEY_UNREADABLE) from None
    try:
        return log.export(item_id=item_id)
    except CustodySettingsUnreadable:
        # The key changed and its rotation record is owed, but the settings could not be read: no permanent record is
        # written under guessed preferences.
        raise HTTPException(status_code=503, detail="the signing key changed and its key-rotation record is owed, but "
                            "the custody settings could not be read: export again once they can be") from None
    except PostQuantumUnavailable:
        raise HTTPException(status_code=503, detail=_PQC_UNAVAILABLE) from None
    except SigningError:
        # The key file cannot be read with what this process holds (wrapped under another passphrase, damaged): no
        # bundle is signed and nothing is written. The answer says what to do.
        raise HTTPException(status_code=503, detail=_KEY_UNREADABLE) from None
    finally:
        log.close()


def _settings_status(*, count_late: bool = True) -> dict:
    """Combine stored preferences with what the build can actually do.

    The response always exposes both the *requested* preference and the
    *effective* reality, so the GUI can never show a PQC/OTS toggle as "on" when
    the supporting library is not installed.
    """
    prefs = load_settings()
    avail = availability()
    # Load the signer the way the log would, to report the real identity that signs entries under the current preference. A read
    # never mints a key (R694): with none yet, the identity is absent and ``keys_created`` says so; the first entry makes them.
    # An ML-DSA pair not made yet is not claimed either: pqc_effective stays False until a signature has asked for it.
    # A key that is there but cannot be opened with what this process holds (wrapped under another passphrase, damaged) is
    # reported as unreadable, as the export answers it, never as a 500 with the parser's text.
    signer: HybridSigner | None
    unreadable = False
    key_problem: str | None = None
    try:
        signer = HybridSigner(use_pqc=prefs.pqc_enabled, create=False)
    except FileNotFoundError:
        signer = None
    except KeyLockedError:
        signer, unreadable, key_problem = None, True, "locked"
    except KeyNotOpenedError:
        signer, unreadable, key_problem = None, True, "not_opened"
    except (SigningError, OSError):
        # OSError: a key name holding a FIFO, a device or a file longer than any key (row 341), or one that cannot be opened
        signer, unreadable = None, True
        key_problem = "damaged" if _held_passphrase_is_usable() else None
    from src.paths import data_dir

    # The log can outlive its key (the keys folder lost or moved): then the next entry makes a NEW key and records the change
    # without the old key's endorsement, which the Custody tab says rather than "no key yet".
    log_exists = (data_dir() / "custody_log.db").exists()
    return {
        **prefs.to_dict(),
        "anchoring_modes": list(VALID_ANCHORING),
        "pqc_available": avail["pqc_available"],
        # Why, not just whether: a build with no [pqc] extra and one whose pqcrypto
        # cannot complete a sign/verify round trip both report False, and only one of
        # them is fixed by installing something.
        "pqc_reason": avail["pqc_reason"],
        "pqc_effective": bool(signer and signer.is_hybrid),  # signed as hybrid only if truly available
        "ots_available": avail["ots_available"],
        "ots_reason": avail["ots_reason"],
        "ots_effective": prefs.anchoring_mode == "opentimestamps" and avail["ots_available"],
        "keys_created": signer is not None or unreadable,
        "log_exists": log_exists,
        "key_protection": "unreadable" if unreadable else (signer.key_protection if signer else None),
        # Row 1556: which of three things "unreadable" is, each with its own sentence on the page: "locked" (encrypted, and no
        # passphrase is held), "not_opened" (the passphrase held does not open it: another one, or an altered file) or
        # "damaged" (no key file this app can read); None when the passphrase held is what cannot be used
        "key_problem": key_problem,
        "signer": signer.public_identity().to_dict() if signer else None,
        # R1142 (row 1304): a restore placed this key without a post-quantum half and none was made since; said beside it
        "restored_without_pq_half": signer is not None and _restored_without_pq_half(),
        # CUST-1 (2026-09-24): ingest entries a failure left owed, and those written late.
        # Shown beside the chain's own status, because a gap nobody reports is the defect.
        "late": _late_block(count_late=count_late),
    }


def _held_passphrase_is_usable() -> bool:
    """False when the passphrase held cannot be used at all (no UTF-8 form): that says nothing about the key file (row 1556)."""
    try:
        signing._passphrase()
    except SigningError:
        return False
    return True


def _restored_without_pq_half() -> bool:
    """R1142 (row 1304): a restore placed the custody key here alone, because the backup held no post-quantum half (its
    marker records that), and no ML-DSA key file has been made beside it since. No key is opened."""
    from src.paths import data_dir
    from src.reporting.evidence import restored_without_pq_half

    keys = data_dir() / "keys"
    return not os.path.lexists(keys / "custody_ml_dsa_65.key") and restored_without_pq_half(keys / "custody_ed25519.pem")


def _late_block(*, count_late: bool = True) -> dict:
    from src.custody.pending import late_reading, pending_or_none

    # ``count_late=False`` is for a reader that does not show the count (the network consent popup reads this route for
    # the anchoring mode only): it says the count was not asked for, which is not a failure to read it.
    if count_late:
        reading = late_reading()
    else:
        reading = {"count": None, "reason": "not requested", "computed_at": None}
    return {
        "pending": pending_or_none(),  # None: the queue file is there and could not be read, never "none waiting"
        "recorded_late": reading["count"],
        # Taken now, not cached: the moment is stated so a number is never taken for a standing fact; null when it was
        # unreadable or not asked for, and the reason says which.
        "recorded_late_computed_at": reading["computed_at"],
        "recorded_late_reason": reading["reason"],
        "method": (
            "an INGEST entry that could not be written when its article was stored is "
            "queued in data/custody_pending.jsonl and written later -- at the end of the next "
            "collection pass while auto-log is on, or from this tab -- marked late in its own "
            "signed metadata; nothing is back-dated"
        ),
    }


class ReconcileRequest(BaseModel):
    #: Also look for stored articles with no INGEST entry since the log's first one.
    scan: bool = False
    #: Queue what the scan found, to be recorded late. The operator's act, never automatic.
    record_gaps: bool = False


class SettingsUpdate(BaseModel):
    pqc_enabled: bool | None = None
    anchoring_mode: str | None = None
    auto_log_on_ingest: bool | None = None
    default_actor: str | None = None
    # Informed-consent gate for the ONE transition that starts a recurring, silent,
    # per-ingest network egress (P1 audit finding): turning anchoring_mode ON to
    # "opentimestamps". See src.custody.settings.save_settings.
    ots_consent: bool = False


@router.get("/settings")
def get_settings(late: bool = True) -> dict:
    """Return custody preferences plus their effective (availability-aware) state.

    ``late=false`` leaves out the late-entries count (a scan of the custody log); everything else is unchanged."""
    return _settings_status(count_late=late)


@router.put("/settings")
def put_settings(req: SettingsUpdate) -> dict:
    """Update custody preferences (partial). Returns the new effective state."""
    try:
        saved = save_settings(req.model_dump(exclude_unset=True), replace_damaged=True)
    except CustodySettingsError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    # A damaged stored value was replaced by this save: the fields it did not supply are back at their defaults, and say so.
    return {**_settings_status(), "reset": list(getattr(saved, "reset_fields", []) or [])}


#: How many owed entries one reconcile request writes. Each is a signed, committed
#: append, so a very large gap is written over several presses (or pass ends), and the
#: response's ``still_pending`` and the tab's count say what remains.
RECONCILE_DRAIN_MAX = 1000


@router.post("/reconcile")
def reconcile(req: ReconcileRequest) -> dict:
    """Write the owed INGEST entries (each marked late); optionally scan for older gaps,
    and -- only when asked -- queue what the scan found. Local, no network, except that in
    OpenTimestamps mode each entry written is anchored (calendar submissions).

    A drain the kill switch stopped (R618: OpenTimestamps mode, a Stop) is answered as ``/log`` answers it, 503 in the refusal's
    fixed words, whenever writing was what the request asked for: answered as a result, it read "Recorded 0 entries" (invariant
    #14e's corollary). Nothing after it is done, and the entries stay owed. A scan alone answers with the scan, and its drain's
    ``refused_offline`` says the same in the body. The 503 does not count the entries a drain wrote BEFORE the Stop (a body would be
    needed): those are written, each marked late, so the custody status's ``recorded_late`` (the ``late`` block, read again when the
    tab loads) includes them, while the gap button's next press counts only what that press writes."""
    from src.custody.pending import drain, gap_scan, queue_gaps

    def _drain() -> dict:
        drained = drain(limit=RECONCILE_DRAIN_MAX)
        if drained.get("refused_offline") and (req.record_gaps or not req.scan):
            raise HTTPException(status_code=503, detail=ENTRY_REFUSED_OFFLINE)  # fixed words, no exception's text
        return drained

    out: dict = {"drained": _drain()}
    if req.scan:
        scan = gap_scan()
        ids = scan.pop("missing_ids", [])
        out["scan"] = scan
        if req.record_gaps and ids:
            out["queued"] = queue_gaps(ids)
            out["drained_after_queue"] = _drain()
    out["late"] = _late_block()
    return out


@router.get("/{item_id}")
def entries(item_id: str) -> dict:
    log = _read_log()
    try:
        items = [e.to_dict() for e in log.entries_for(item_id)]
        if not items:
            raise HTTPException(status_code=404, detail=_NO_ENTRIES)
        return {"item_id": item_id, "entry_count": len(items), "entries": items}
    finally:
        log.close()


@router.get("/{item_id}/verify")
def verify_item(item_id: str) -> dict:
    """Verify the full custody chain in this store (the item must be present)."""
    log = _read_log()
    try:
        if not log.entries_for(item_id):
            raise HTTPException(status_code=404, detail=_NO_ENTRIES)
        # The chain's links and signatures, and its signing key followed through every key-rotation record. One read of
        # the log: what is said below about who signed it is about the entries verified here (row 382).
        all_entries = log.all_entries()
        report = log.verify_report(all_entries)
        # R716: an accepted unendorsed or unrecorded key change says so beside the verdict, as on POST /verify.
        report["accepted_unendorsed_note"] = ACCEPTED_UNENDORSED_NOTE if report.get("accepted_unendorsed") else None
        # Row 382 (R800): the chain is checked against the keys its entries carry, which proves only that it is unchanged
        # since they signed it. Who signed it is the one comparison the app can make, with its OWN custody key.
        report.update(_chain_signer(all_entries, item_id) if report.get("verified") else {"signed_by": None, "signer_key": None})
        return report
    finally:
        log.close()


def _chain_signer(entries: list, item_id: str) -> dict:
    """``{"signed_by", "signer_key"}`` for ``item_id`` in a verified log (row 382, R800): the rule POST /verify uses for a
    whole-log bundle (:func:`src.custody.log.item_signer`), held to this installation's custody identity as it signs now,
    read without creating anything (:func:`_local_identity`). A custody key a restore placed (its R801 marker beside the
    key file, asked through ``evidence.is_this_installations_key``) is never this installation's. What the chain is
    accepted as is unchanged."""
    from src.custody.log import item_signer
    from src.paths import data_dir
    from src.reporting.evidence import is_this_installations_key

    local = _local_identity()
    if local is not None and local.ed25519_pub:
        own = is_this_installations_key(local.ed25519_pub, data_dir() / "keys" / "custody_ed25519.pem", own=local.ed25519_pub)
        if own is not True:  # a restored key (or no answer): the comparison is with a key this installation did not make
            relation, key = item_signer(entries, item_id, None)
            return {"signed_by": "another-installation" if own is False and key else relation, "signer_key": key}
    held = _held_ml_dsa_pub() if local is not None and not local.ml_dsa_pub else None
    relation, key = item_signer(entries, item_id, local, held_ml=held)
    return {"signed_by": relation, "signer_key": key}


class VerifyBundleRequest(BaseModel):
    bundle: dict
    require_signer: bool = False
    #: Pass a key change whose record says the previous key was gone, on that record's word (see verify_export).
    accept_unendorsed_rotation: bool = False


def _held_ml_dsa_pub() -> str | None:
    """The ML-DSA public key this installation still holds in its keys folder, or ``None`` (no key file, no post-quantum
    library, or unreadable). Read while it signs without post-quantum, so that what it signed with both halves before
    stays its own, and an ML-DSA key it never held is never called its own. Opened as a reader: nothing is made."""
    try:
        return HybridSigner(use_pqc=True, create=False).public_identity().ml_dsa_pub
    except Exception:  # noqa: BLE001 - no key or no library: nothing signed with both halves is credited
        return None


def _custody_key_is_restored(local) -> bool:
    """R816 (R801): whether this installation's custody key reads as another installation's, asked through the one
    comparison point (``evidence.is_this_installations_key``): True while a restore's marker is beside the key, or when its
    state cannot be read (fail closed, never "yours")."""
    from src.paths import data_dir
    from src.reporting.evidence import is_this_installations_key

    if not local.ed25519_pub:
        return False
    own = is_this_installations_key(local.ed25519_pub, data_dir() / "keys" / "custody_ed25519.pem", own=local.ed25519_pub)
    return own is not True


def _local_identity():
    """This installation's custody signing identity, or ``None`` when it has none yet or it cannot
    be read (sealed keys with no passphrase). Creates no key, since a verify is a read: it answers
    ``None`` when the Ed25519 key file is absent, and it loads the post-quantum half only when that
    key file already exists and post-quantum signing is on. It is opened as a reader (``create=False``, R694): nothing is made, the keys
    folder included, and a legacy plaintext key file is left as it is."""
    # Its identity as it signs NOW: with post-quantum signing off it is the Ed25519 key alone, though an old ML-DSA key
    # file may still be in the folder, so the verdict is not held to a post-quantum key nothing signs with any more.
    try:
        settings = load_settings()
        # An unreadable store answers with defaults (post-quantum off) rather than raising: hold the verdict to every
        # key there is then, as when reading the settings fails outright.
        use_pqc = bool(settings.pqc_enabled) or bool(getattr(settings, "store_unreadable", False))
    except Exception:  # noqa: BLE001 - unreadable settings: hold the verdict to every key there is
        use_pqc = True
    if use_pqc and not signing.PQC_AVAILABLE:
        # Post-quantum signing on and its library missing: the ML-DSA key cannot be read, and an identity of the
        # Ed25519 key alone would call a forgery signed with that key alone this installation's. Say it is unread.
        return None
    try:
        return HybridSigner(use_pqc=use_pqc, create=False).public_identity()
    except FileNotFoundError:
        return None
    except Exception:  # noqa: BLE001 - unreadable keys: the verdict says so instead of guessing
        return None


@router.post("/verify")
def verify_bundle(req: VerifyBundleRequest, repeated: BodyRepeatsAField = False) -> dict:
    """Verify a posted custody bundle offline (no DB needed), and say by whom it is signed (R681):
    ``verified`` never travels without ``signed_by`` and a ``verdict`` that tells "verified against
    your keys" from "signatures valid, signer not yours"; every key rotation crossed is named in ``notes``."""
    local = _local_identity()
    out = describe_export(
        {} if repeated else req.bundle,  # row 1489: a file that gives a field twice is judged by neither of its two answers
        local=local,
        held_ml_dsa_pub=_held_ml_dsa_pub() if local is not None and not local.ml_dsa_pub else None,
        local_restored=local is not None and _custody_key_is_restored(local),
        require_signer=req.require_signer,
        accept_unendorsed_rotation=req.accept_unendorsed_rotation,
    )
    # What a "verified" covers, said with it: a one-item bundle's links run through entries it does not carry, and
    # every key rotation crossed is named in the notes.
    out["scope"] = scope_note(req.bundle, out["notes"]) if out["verified"] else None
    if repeated:
        out["issues"] = [REPEATED_FIELD]
    # R716: a verdict that accepted an unendorsed key change says so beside it, never as a plain "verified".
    out["accepted_unendorsed_note"] = ACCEPTED_UNENDORSED_NOTE if out["accepted_unendorsed"] else None
    return out


class AnchorRequest(BaseModel):
    merkle_root: str
    provider: str = "local"
    metadata: dict | None = None
    # Informed-consent gate (P1 audit finding, UI invariant #14/#14e): OpenTimestamps
    # is REAL, IP-revealing network egress to a third party, so the ENDPOINT -- not
    # just today's one "Anchor root" button -- must refuse to fire it without an
    # explicit, per-call yes. The frontend only ever sets this to True after
    # ensureOnline()'s consent flow has run; a caller that never went through the UI
    # (a script, a future surface, an MCP tool) gets the same honest 400 a
    # missing/unknown provider gets, never a silent submission. Scoped to
    # "opentimestamps" specifically, not every non-local name: the public-chain
    # stubs (ethereum/ipfs/arweave) never actually attempt egress -- they always
    # raise AnchorUnavailable/503 with their own "not implemented" reason -- and
    # gating consent ahead of that would swap an honest 503 for a misleading 400
    # about consent for an action that was never going to happen anyway.
    consent: bool = False


@router.post("/anchor")
def anchor(req: AnchorRequest) -> dict:
    """Anchor a Merkle root via a provider (default: local, offline).

    Non-local providers may require network and carry privacy implications; an
    unavailable provider returns 503 with a clear reason rather than a fake receipt.
    The "opentimestamps" provider also requires ``consent: true`` -- see
    :class:`AnchorRequest`.
    """
    try:
        provider = get_provider(req.provider)
    except AnchorError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    if req.provider == "opentimestamps" and not req.consent:
        raise HTTPException(
            status_code=400,
            detail=(
                f"The {req.provider!r} anchor provider requires network egress to a "
                "third party and reveals your IP and timing to it. Retry with "
                "consent: true after the operator has explicitly confirmed this "
                "specific submission."
            ),
        )
    try:
        receipt = provider.anchor(req.merkle_root, req.metadata)
        return receipt.to_dict()
    except AnchorUnavailable as exc:
        raise HTTPException(status_code=503, detail=http_detail(exc)) from exc
    except AnchorError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    finally:
        close = getattr(provider, "close", None)
        if close:
            close()
