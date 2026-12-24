"""The annotation signing key when a restore placed it: what it is, and the person's choice before it signs an export.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A restore places the annotation key of a backup on an installation that has none, beside a marker that says so (R816). Row
1343: such a key never signs an export on its own. The person is told where the key came from and chooses to sign with it or
to make a new one; nothing is chosen for them. The choice is written in the custody log first, so one that cannot be
recorded changes nothing, and then:

* **use**: the choice is kept in the marker, for that key alone. The marker stays, because the key still came from a backup.
* **new**: a new key replaces the restored one, whose public halves stay in the custody entry. Bundles exported before carry
  their own public key, so they still verify. The marker first names the new key, then the Ed25519 file is replaced in one
  step, then the old ML-DSA file goes, and the marker last. Cut short before the replacement, the restored pair is whole and
  the question comes back; cut short after it, the next look finishes the rest (:func:`_finish_new`) before anything signs.

Everything here is decided by the marker's presence and the key files; nothing in a backup can answer the question.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
from pathlib import Path
from typing import NoReturn

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.custody import keyfile, signing
from src.reporting import evidence

_LOG = logging.getLogger(__name__)

ED25519_FILE = "annotations_ed25519.pem"
ML_DSA_FILE = "annotations_ml_dsa_65.key"
#: The item the choice is filed under in the custody log: it is about this signer, not about an article.
CHOICE_ITEM = "annotations:signing-key"

# Fixed sentences the page shows in the reader's language (``ooServerText`` in app-core.js holds the same texts).
CHOICE_NEEDED = (
    "The key that signs your annotations came from a backup, so nothing was signed. Choose first whether to sign with it "
    "or to make a new key."
)
KEY_CHANGED = "The key that signs your annotations is no longer the one shown, so nothing was changed. Try again."
KEY_NOT_OPENED = (
    "The annotation signing key that came from a backup could not be opened with the passphrase held here, so nothing was "
    "changed."
)
NOT_RECORDED = "The choice could not be written in the custody log, so nothing was changed."
REFUSED_OFFLINE = (
    "Network is OFF (airplane mode), and your custody log asks for an outside timestamp on every entry. The choice was not "
    "recorded, so nothing was changed."
)
NOT_FINISHED = "A file of the key from the backup could not be removed yet, so nothing was signed. Try again."
NOT_SAVED = "The choice could not be saved, so the key that signs your annotations stays as it was. Try again."

_KEY_HEX = re.compile(r"[0-9a-f]{64}")
#: ML-DSA-65 (FIPS 204): the public key's length, and the length of a key file in the clear (public key, then secret key).
_MLDSA65_PUBLIC, _MLDSA65_PLAIN = 1952, 1952 + 4032


class ChoiceNeededError(RuntimeError):
    """An export asked for a signature by a restored key nobody chose to sign with."""


class ChoiceRefusedError(RuntimeError):
    """The choice was not applied; the message is one of the fixed sentences above."""


class RefusedOfflineError(ChoiceRefusedError):
    """The kill switch refused the custody entry's timestamp, so the choice was not applied."""


def _paths() -> tuple[Path, Path]:
    from src.paths import data_dir

    keys = data_dir() / "keys"  # never made here: only a signer makes the folder
    return keys / ED25519_FILE, keys / ML_DSA_FILE


def signing_lock() -> contextlib.AbstractContextManager[None]:
    """The marker lock of this key: held from the question to the opened signer, and across a new key's steps.
    Without the in-process key lock, so an emergency erase never waits for the signer's key derivations."""
    return evidence.restored_marker_lock(_paths()[0], key_files=False)


def _is_restored(ed: Path) -> bool:
    """Whether the key here is one a restore placed: a key at its name, and the marker beside it."""
    return os.path.lexists(ed) and evidence.restored_marker_present(ed)


def _finish_new(ed: Path, ml: Path) -> bool:
    """Finish a new key whose steps were cut short: False only while a part of it could not be done.

    The marker names the key this installation made (``replaced_by``). While that is the key at ``ed``, an ML-DSA file there
    is still the restored one (no signer is opened until this is done) and goes first, then the marker. The key is opened
    only when the marker names one."""
    if not evidence.restored_marker_body(ed).get("replaced_by"):
        return True
    with evidence.restored_marker_lock(ed):
        made = evidence.restored_marker_body(ed).get("replaced_by")
        try:
            if not made or _open(ed)[0] != made:
                return True  # finished meanwhile, or the replacement never happened: the restored key is still the one here
        except (signing.SigningError, OSError):
            return True  # a key that cannot be opened signs nothing, and whose it is cannot be told now
        try:
            if os.path.lexists(ml):
                os.unlink(ml)
                keyfile.flush_key_folder(ml.parent, ml.name)
        except OSError:
            return False
        evidence._drop_restored_marker(ed)
        return not evidence.restored_marker_present(ed)


def refuse_without_choice(signer: signing.HybridSigner | None = None) -> None:
    """Raise :class:`ChoiceNeededError` while the key here came from a backup and nobody chose to sign with it.

    Asked BEFORE the signer is opened, because opening it for signing makes its missing post-quantum half, and again with
    the ``signer`` that was opened: its key must be the one that was chosen, and still the one here (another window may have
    made a new one meanwhile)."""
    ed, ml = _paths()
    if signer is None:
        if _is_restored(ed) and not _finish_new(ed, ml):
            raise ChoiceNeededError(NOT_FINISHED)
        if _is_restored(ed) and evidence.restored_key_chosen(ed) is None:
            raise ChoiceNeededError(CHOICE_NEEDED)
        return
    public = signer.public_identity().ed25519_pub
    try:
        here = _open(ed)[0]
    except (signing.SigningError, OSError):
        here = None
    if here != public:
        raise ChoiceNeededError(KEY_CHANGED)
    if _is_restored(ed) and evidence.restored_key_chosen(ed) != public:
        raise ChoiceNeededError(CHOICE_NEEDED)


def _open(ed: Path) -> tuple[str, os.stat_result]:
    """The public key at ``ed`` and the state of the file it was read from. Never writes."""
    raw, seen = keyfile.read_settled(ed)
    key, _form = signing.parse_ed25519_key(ed, raw, signing._passphrase())
    return evidence.public_key_hex(key), seen


def _open_mldsa(ml: Path) -> tuple[str | None, bytes | None]:
    """The public key of the ML-DSA file and its bytes, ``(None, None)`` when there is none. Reads without the library too."""
    try:
        raw = keyfile.read_settled(ml)[0]
    except FileNotFoundError:
        return None, None
    held = signing._passphrase()
    if signing.PQC_AVAILABLE:
        return signing.parse_mldsa_key(ml, raw, held)[0].hex(), raw
    data = raw
    if held and len(raw) != _MLDSA65_PLAIN:
        try:
            data = signing._unwrap(raw, held)
        except Exception:  # noqa: BLE001 - the tag check: not this passphrase, or a damaged file
            data = b""
    if len(data) != _MLDSA65_PLAIN:
        raise signing.SigningError(f"{ml.name} could not be opened with the passphrase held")
    return data[:_MLDSA65_PUBLIC].hex(), raw


def status() -> dict:
    """What the panel shows. The key is opened only when a restore placed it. Nothing is written, except that a new key the
    person already chose is finished when its steps were cut short."""
    ed, ml = _paths()
    # a new key the person chose that is not finished yet is theirs, not a backup's; the export says what is left to do
    if not _is_restored(ed) or not _finish_new(ed, ml) or not _is_restored(ed):
        return {"restored": False, "ask": False}
    try:
        key: str | None = _open(ed)[0]
    except (signing.SigningError, OSError):
        key = None
    backup_key = evidence.restored_marker_body(ed).get("backup_signing_key")
    return {
        "restored": True,
        "ask": key is None or evidence.restored_key_chosen(ed) != key,
        "key": key,  # None: it cannot be opened here
        "backup_key": backup_key if isinstance(backup_key, str) and _KEY_HEX.fullmatch(backup_key) else None,
        # R1144 (row 1307): placed alone because the backup held no post-quantum half, and none was made since
        "no_post_quantum_half": evidence.restored_without_pq_half(ed) and not os.path.lexists(ml),
        # the custody entry of the choice goes to the timestamp servers in this mode, which the question says
        "timestamped_outside": _timestamped_outside(),
    }


def _timestamped_outside() -> bool:
    from src.custody.settings import load_settings
    from src.custody.timestamp import OTS_AVAILABLE

    return OTS_AVAILABLE and load_settings().anchoring_mode == "opentimestamps"


def _record(answer: str, metadata: dict) -> None:
    """Write the choice in the custody log, or raise. A refusal by the kill switch is named as one."""
    from src.custody.log import CustodyAction, CustodyLog
    from src.custody.signing import canonical_bytes
    from src.custody.timestamp import TimestampUnavailable, sha256
    from src.monitoring.secret_scrub import log_failure

    try:
        with CustodyLog() as log:
            log.record(CHOICE_ITEM, sha256(canonical_bytes(metadata)).hex(), CustodyAction.ANNOTATE, metadata=metadata)
    except TimestampUnavailable:  # R618: only a Stop raises it; any other timestamp failure is a local time instead
        raise RefusedOfflineError(REFUSED_OFFLINE) from None
    except Exception as exc:  # noqa: BLE001 - whatever stopped it, a choice that is not recorded is not applied
        log_failure(_LOG, f"the annotation signing key choice ({answer}) could not be recorded", exc)
        raise ChoiceRefusedError(NOT_RECORDED) from None


def choose(answer: str, key: str) -> dict:
    """Apply the person's choice about the restored key ``key`` (the one they were shown): ``"use"`` or ``"new"``."""
    if answer not in ("use", "new"):
        raise ValueError("the choice is 'use' or 'new'")
    ed, ml = _paths()
    if not _is_restored(ed) or not _finish_new(ed, ml) or not _is_restored(ed):
        raise ChoiceRefusedError(KEY_CHANGED)
    try:
        public, seen = _open(ed)
        ml_public, ml_raw = _open_mldsa(ml)
    except FileNotFoundError:
        raise ChoiceRefusedError(KEY_CHANGED) from None
    except (signing.SigningError, OSError):
        raise ChoiceRefusedError(KEY_NOT_OPENED) from None
    if public != key:
        raise ChoiceRefusedError(KEY_CHANGED)
    metadata: dict = {
        "kind": "annotation-signing-key-choice",
        "choice": "sign-with-the-restored-key" if answer == "use" else "make-a-new-key",
        # both public halves of the restored key, kept here whatever becomes of its files
        "restored_ed25519_pub": public,
        "restored_ml_dsa_variant": signing._MLDSA_VARIANT if ml_public else None,
        "restored_ml_dsa_pub": ml_public,
    }
    if answer == "use":
        _record(answer, metadata)
        if not evidence.update_restored_marker(ed, chosen_to_sign=public):
            _not_applied(metadata)
        return status()
    new = Ed25519PrivateKey.generate()
    new_public = evidence.public_key_hex(new)
    held = signing._passphrase()
    sealed = signing.seal_ed25519_key(new, held)
    back, _form = signing.parse_ed25519_key(ed, sealed, held)
    if evidence.public_key_hex(back) != new_public:
        raise ChoiceRefusedError(NOT_SAVED)
    # the new key's post-quantum half, where the library is here, is made by the export that first signs with it
    metadata["new_ed25519_pub"] = new_public
    _record(answer, metadata)
    if not _replace_key(ed, ml, sealed, new_public, seen, ml_raw):
        _not_applied(metadata)
    return status()


def _not_applied(metadata: dict) -> NoReturn:
    """The choice is in the custody log and could not be carried out: a second entry says so, and the person is told."""
    with contextlib.suppress(ChoiceRefusedError):
        _record("not applied", {**metadata, "kind": "annotation-signing-key-choice-not-applied"})
    raise ChoiceRefusedError(NOT_SAVED)


def _replace_key(ed: Path, ml: Path, sealed: bytes, new_public: str, seen: os.stat_result, ml_raw: bytes | None) -> bool:
    """Put the new Ed25519 key in place of the restored one and finish the rest. False: the restored pair is as it was.

    One step under the marker lock, so a restore or a new key made elsewhere is seen before it or after it. Nothing of the
    restored pair goes before the new key is in place; what is left after that is :func:`_finish_new`'s, now or later."""
    with evidence.restored_marker_lock(ed):
        try:
            here = keyfile.read_settled(ml)[0]
        except FileNotFoundError:
            here = None
        except OSError:
            return False
        if here != ml_raw:  # not the half whose public key the custody entry names
            return False
        if not evidence.update_restored_marker(ed, chosen_to_sign=None, replaced_by=new_public):
            return False
        if not keyfile.replace_in_place(ed, lambda: sealed, lambda _sealed: None, seen, "annotation signing key"):
            return False
        _finish_new(ed, ml)
        return True
