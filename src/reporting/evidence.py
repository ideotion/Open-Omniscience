"""
Defensible, tamper-evident evidence bundles (chain of custody).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Turns the "legal admissibility" claim into something real (PRODUCT_SYNTHESIS §8):
an exported bundle of selected articles, each with its provenance and content
hash, bound together by a Merkle root and an Ed25519 signature over a canonical
serialization. A third party can verify integrity offline with only the bundle
and the public key -- no trust in this tool required.

Ed25519 (via `cryptography`) is used rather than GPG so verification is fully
self-contained and reproducible (no external gpg binary / keyring needed). The
Merkle root reuses the audited src/crypto/merkle_tree implementation.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from src.crypto.merkle_tree import compute_merkle_root
from src.custody import keyfile, pem_bounds

BUNDLE_VERSION = "oo-evidence-1"


# --------------------------------------------------------------------------- #
# Signing keys (persistent under the data dir)
# --------------------------------------------------------------------------- #


def _default_key_path() -> Path:
    from src.paths import data_dir

    return data_dir() / "keys" / "evidence_ed25519.pem"


class EvidenceKeyError(ValueError):
    """The evidence signing key file is there but cannot be used to sign.

    A ``ValueError`` (every caller that already catches one keeps working), with its own type so a
    caller that wants to say WHY can. The words never carry the passphrase: they name the file and
    which of the few causes it is.
    """


def _wrap_passphrase() -> bytes | None:
    """The passphrase the evidence key is wrapped under, as bytes; ``None`` when none is held.

    The custody signer's own rule, imported and not copied (one secret, one helper): the
    ``OO_KEY_PASSPHRASE`` variable wins, else THE database passphrase the unlocked session holds.
    No passphrase held (a plaintext store, a tool run, a test) means the key is written and read
    unwrapped, exactly as before this existed.
    """
    from src.custody.signing import SigningError
    from src.custody.signing import _passphrase as held_key_passphrase
    from src.monitoring.secret_scrub import UNENCODABLE_PASSPHRASE

    try:
        return held_key_passphrase()
    except SigningError:
        # the passphrase cannot be written as UTF-8: fixed words, raised after the handler so the
        # chain carries nothing (the held exception's context names the character and the text)
        pass
    raise EvidenceKeyError(UNENCODABLE_PASSPHRASE)


_PEM_START = b"-----BEGIN"


def _parse_key(path: Path, raw: bytes, passphrase: bytes | None) -> tuple[Ed25519PrivateKey, bool]:
    """``(key, legacy_plaintext)`` from the bytes of the key file; never writes.

    Two forms are written. A plaintext PKCS8 PEM (no passphrase held, or a key from before this
    wrapped anything: ``legacy_plaintext`` is True when a passphrase IS held, and the caller that is
    allowed to may wrap it in place). Or, under a passphrase, the custody signer's wrap of the 32
    key bytes: ``salt || nonce || AES-256-GCM`` under a scrypt key, which is not a PEM. A wrapped
    file with no passphrase held, or one the held passphrase does not open, raises
    :class:`EvidenceKeyError` naming which; neither is ever a reason to generate another key.
    """
    if not raw.strip():
        raise EvidenceKeyError(
            f"{path} is empty (a creation that was cut short). Nothing is replaced for you: delete "
            "it and a new key is made the next time one is needed."
        )
    try:
        pem_bounds.check_size(raw)  # row 1293: before anything parses it, in any form
    except pem_bounds.KeyTooLarge:
        raise EvidenceKeyError(
            f"{path}: {pem_bounds.TOO_LARGE.format(cap=pem_bounds.ED25519_KEY_FILE_MAX)}. Nothing was replaced; move it "
            "aside to have a new key made."
        ) from None
    if _PEM_START in raw:
        # anywhere, not only first: OpenSSL writes a "Bag Attributes" preamble and an editor can
        # add a byte-order mark, and ``load_pem_private_key`` reads both. A wrapped blob is random
        # bytes, which hold these ten of them with a chance of about 2**-72.
        unreadable = False
        try:
            # load_pem_private_key returns whatever the FILE holds. This app only ever
            # writes Ed25519 here, but a foreign key placed at this path used to be
            # returned as-is and fail later, somewhere else, as a signing error.
            # row 1293: only the forms this app writes reach OpenSSL (src/custody/pem_bounds.py)
            pem_key = pem_bounds.load_pem_private_key_bounded(raw, password=None)
        except TypeError:
            pem_key = None  # a PEM that is itself password-protected
        except pem_bounds.NotEd25519:  # row 1293: refused before its parameters are read
            raise EvidenceKeyError(
                f"{path} does not hold an Ed25519 private key; evidence bundles are signed with Ed25519."
            ) from None
        except (ValueError, UnsupportedAlgorithm):
            # row 1199: a PKCS8 PEM naming an algorithm the library has no code for raises UnsupportedAlgorithm, which is
            # not a ValueError and used to escape every handler as a bare 500
            pem_key = None
            unreadable = True  # truncated, or a PEM of another kind (a public key, a certificate, an unknown algorithm)
        if unreadable:
            raise EvidenceKeyError(
                f"{path} is not a readable PEM private key (damaged, cut short, or another kind of "
                "key file). Nothing was replaced; move it aside to have a new key made."
            )
        if pem_key is None:
            raise EvidenceKeyError(
                f"{path} is a password-protected PEM file, which is not a form this app writes for "
                "the evidence key. Nothing was replaced; move it aside to have a new key made."
            )
        if not isinstance(pem_key, Ed25519PrivateKey):
            raise EvidenceKeyError(
                f"{path} does not hold an Ed25519 private key (found "
                f"{type(pem_key).__name__}); evidence bundles are signed with Ed25519."
            )
        return pem_key, passphrase is not None
    if passphrase is None:
        raise EvidenceKeyError(
            f"{path} is wrapped under the store passphrase and none is held, so nothing can be "
            "signed while the store is locked; unlock it and try again."
        )
    from src.custody.signing import _unwrap as held_unwrap

    key: Ed25519PrivateKey | None = None
    try:
        key = Ed25519PrivateKey.from_private_bytes(held_unwrap(raw, passphrase))
    except Exception:  # noqa: BLE001 - the tag check, a short blob and a wrong-length seed all end here
        # Nothing the exception says helps and none of it is passed on. A wrong passphrase and a
        # damaged file cannot be told apart from here.
        key = None
    if key is None:
        raise EvidenceKeyError(
            f"{path} is wrapped under a passphrase other than the one held (a backup restored from "
            "another install carries its key as that install wrapped it), or the file is damaged. "
            "Nothing was replaced; restore the passphrase it was wrapped under, or move the file "
            "aside to have a new key made (bundles signed by the old key stay verifiable against "
            "its public key)."
        )
    return key, False


def _seal(key: Ed25519PrivateKey, passphrase: bytes | None) -> bytes:
    """The bytes of the key file: the plaintext PEM with no passphrase, else the wrap of the key.

    The wrap is the custody signer's own (``_wrap``: scrypt with N = 2**15, then AES-256-GCM), not
    PKCS8's ``BestAvailableEncryption``: that one derives its key with PBKDF2-HMAC-SHA256 at 2048
    rounds, 0.3 ms a guess, which would make this file the cheapest way for whoever copied the data
    folder to test a guess at the database passphrase, which SQLCipher prices at 170 ms.
    """
    if passphrase:
        from src.custody.signing import _wrap as held_wrap

        seed = key.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        return held_wrap(seed, passphrase)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _wrap_in_place(
    path: Path, key: Ed25519PrivateKey, passphrase: bytes, seen: os.stat_result | None = None
) -> bool:
    """Replace a legacy plaintext key file by the SAME key wrapped under ``passphrase``.

    The key never changes (a new key would orphan every bundle already signed, whose public half is
    in shipped evidence). How the copy is made, checked and swapped in is
    :func:`src.custody.keyfile.replace_in_place`: the wrapped copy is read back with the passphrase
    and compared with the original public key BEFORE it replaces anything, and only lands if the
    file is still the one ``seen`` describes. Returns whether the file was replaced. Never raises:
    signing goes on with the key it holds, and the next load tries again.
    """

    def same_key(blob: bytes) -> None:
        back, _legacy = _parse_key(path, blob, passphrase)
        if public_key_hex(back) != public_key_hex(key):
            raise EvidenceKeyError("the wrapped copy does not hold the same key")

    return keyfile.replace_in_place(
        path, lambda: _seal(key, passphrase), same_key, seen, "evidence key"
    )


def load_or_create_signing_key(path: Path | None = None) -> Ed25519PrivateKey:
    """Load the persistent Ed25519 signing key, creating it on first use.

    On a store with a passphrase held the key file is WRAPPED under it (the custody signer's wrap
    of the raw key: scrypt, then AES-256-GCM; not PKCS8, see :func:`_seal`), so a copied data folder
    does not let its holder sign as this install. A legacy
    plaintext key is wrapped in place on its first load under a passphrase. With no passphrase
    held the file is plaintext, as before. A wrapped key that cannot be opened raises
    :class:`EvidenceKeyError`; nothing is ever regenerated over an existing file.
    """
    path = path or _default_key_path()
    passphrase = _wrap_passphrase()
    try:
        raw, seen = keyfile.read_settled(path)
    except FileNotFoundError:
        key = Ed25519PrivateKey.generate()
        sealed = _seal(key, passphrase)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            # R801: the key is made and the marker dropped under the marker lock (row 370: across processes too), the one
            # a restore looks for a key and writes its marker under, so a marker never lands on a key this installation
            # just made, whichever process on this data folder made it
            with restored_marker_lock(path):
                keyfile.create_new(path, sealed)
                _drop_restored_marker(path)  # this installation made its own key, so no restore placed this one
        except FileExistsError:
            # another caller created it between our look and our create: ONE key, theirs, judged like
            # any file found there (a caller with no passphrase may have made it plaintext)
            raw, seen = keyfile.read_settled(path)
        else:
            return key
    key, legacy_plaintext = _parse_key(path, raw, passphrase)
    if legacy_plaintext and passphrase is not None:
        _wrap_in_place(path, key, passphrase, seen)
    return key


def existing_public_key_hex(path: Path | None = None) -> str | None:
    """The public half of the signing key IF one exists already, else None.

    The review screen before an export needs to say which key WILL sign; it must not create
    one to say so (a review that changes the install is not a review), so this never writes
    (it does not even wrap a legacy plaintext key: that is the export's job). A wrapped key is
    read with the passphrase the session holds; an unreadable, foreign or unopenable key file
    reads as None here and fails loudly at export time, in ``load_or_create_signing_key``,
    where a person is waiting on the outcome.
    """
    path = path or _default_key_path()
    try:
        # read and parse only: ``load_or_create_signing_key`` would GENERATE a key if the file
        # vanished between an exists() check and its read, and a review must never do that; the read is
        # the key loader's own, bounded and non-blocking (row 341), so a FIFO or device here reads as None
        key, _legacy = _parse_key(path, keyfile.read_once(path)[0], _wrap_passphrase())
    except Exception:  # noqa: BLE001 - missing, unreadable, foreign or unopenable all read as "no key"
        return None
    return public_key_hex(key)


#: R801: the file beside the evidence key that says a restore placed it (``evidence_ed25519.pem.restored-from-backup``).
RESTORED_KEY_MARKER_SUFFIX = ".restored-from-backup"


def restored_key_marker(path: Path | None = None) -> Path:
    """The marker beside the evidence key ``path`` (R801): while it exists, that key counts as ANOTHER installation's."""
    path = path or _default_key_path()
    return path.with_name(path.name + RESTORED_KEY_MARKER_SUFFIX)


_MARKER_LOCKS_HELD = threading.local()


@contextlib.contextmanager
def restored_marker_lock(path: Path | None = None, *, key_files: bool = True) -> Iterator[None]:
    """Hold the R801 marker lock for the evidence key at ``path`` (row 370): in this process (``KEY_FILES_LOCK``) AND
    across processes on the same data folder (:func:`src.safety.file_lock.file_lock` on ``keys.lock`` beside the
    ``keys`` folder, never inside it, so the folder keeps holding only key files).

    A restore's look for a key and its marker write, and a new key's creation with its marker drop, run under it, so a
    second server on the same data folder (R176 allows one) can no longer make its own key between a restore's look and
    its marker: a marker never lands on a key this installation made, whichever process made it. It changes nothing
    about what the marker means. Re-entrant in a thread (the key's creation drops the marker under the lock it already
    holds). The cross-process lock is taken FIRST and ``KEY_FILES_LOCK`` only once it is held: nothing in this process
    waits on another process while holding the in-process lock, so a second server stopped inside its section never
    holds up this process's key changes or its emergency erase, which take ``KEY_FILES_LOCK`` alone (the security reads
    of row 370). The order is always the same, and no caller enters here holding ``KEY_FILES_LOCK``. Where the
    filesystem cannot lock, ``file_lock`` runs the section unlocked and names the file once, as everywhere.

    ``key_files=False`` leaves ``KEY_FILES_LOCK`` out, for a section that opens a key (an export, row 1343): every other
    user of this lock is still kept out, and the emergency erase, which takes ``KEY_FILES_LOCK`` alone, never waits on a
    key derivation."""
    from src.safety.file_lock import file_lock

    keys_dir = (path or _default_key_path()).parent
    held: set[str] = getattr(_MARKER_LOCKS_HELD, "paths", None) or set()
    _MARKER_LOCKS_HELD.paths = held
    key = os.path.realpath(keys_dir)
    if key in held:
        with keyfile.KEY_FILES_LOCK if key_files else contextlib.nullcontext():
            yield
        return
    with file_lock(keys_dir):
        held.add(key)
        try:
            with keyfile.KEY_FILES_LOCK if key_files else contextlib.nullcontext():
                yield
        finally:
            held.discard(key)


def _key_file_state(path: Path) -> str:
    """``"absent"``, ``"present"`` or ``"unreadable"`` for the key file at ``path`` (row 403); never writes.

    ``Path.exists()`` swallows only a missing path: a keys folder that cannot be searched (EACCES) raised out of the
    callers below, which promise an answer. Only "not there" is absent; any other failure to look is "unreadable", so a
    key whose state cannot be read is never counted as this installation's own and never as no key at all."""
    try:
        os.stat(path)  # follows a link, as the key read does (keyfile.read_once); the marker check is the one that uses lstat
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except (OSError, ValueError):
        return "unreadable"
    return "present"


def _nothing_at_the_name(path: Path) -> bool:
    """True only when the key's name is plainly free for export to create it (row 403): not a dangling link there (lstat
    finds it), not a path whose folder is a file (ENOTDIR), and not under a keys folder that is a link to nothing."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return False
    else:
        return False  # stat said absent, yet something is at the name: a link to nothing
    # export runs mkdir(parents=True) on the folder: the nearest thing that IS there above the name must be a real
    # folder (or a link to one), else that mkdir fails (a keys folder that is a link to nothing, or a file)
    for above in path.parents:
        try:
            os.lstat(above)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return False
        return os.path.isdir(above)
    return False


def _marker_present(marker: Path) -> bool:
    """True unless the marker is plainly absent: a link, a folder, an unreadable or odd file all count as present, and
    so does a check that fails (R801 (3)). Only its presence is read, never its content."""
    try:
        os.lstat(marker)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def mark_key_as_restored(
    path: Path | None = None, *, backup_key: object = None, no_pq_half: bool = False
) -> Path | None:
    """Write the R801 marker for the evidence key at ``path``; returns it when THIS call created it, else None.

    Called by a restore BEFORE it places the key, so there is never a restored key without its marker. Never replaces
    a marker that is there (any one, whatever it holds). ``OSError`` other than "already there" leaves, so the restore
    fails before it places a key it could not mark. ``no_pq_half`` (R1142) records that the backup held no post-quantum
    half for the key, which nothing beside the key could show later (:func:`restored_without_pq_half`). A marker left
    beside no key describes a key that is gone: it stays, so nothing here is ever unmarked, and what it says is brought up to
    date for the key about to be placed. A failure to do so costs a notice, never the marker; but one that still holds a
    person's answer about the key that is gone (row 1343) is refused (``OSError``): an answer is for one key."""
    marker = restored_key_marker(path)
    body: dict[str, object] = {"placed_by": "a restore", "backup_signing_key": _one_spelling(backup_key)}
    if no_pq_half:
        body["no_post_quantum_half"] = True
    marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        keyfile.create_new(marker, (json.dumps(body) + "\n").encode("utf-8"))
    except FileExistsError:
        key = path or _default_key_path()
        old = restored_marker_body(key)
        if not os.path.lexists(key) and old != body:
            done = keyfile.replace_in_place(
                marker, lambda: (json.dumps(body) + "\n").encode("utf-8"), lambda _sealed: None, None, "restored-key marker"
            )
            if not done and ("chosen_to_sign" in old or "replaced_by" in old):
                raise OSError("the restored-key marker still holds an answer about a key that is gone") from None
        return None
    return marker


def _one_spelling(key: object) -> str | None:
    """A public key as this app writes it (lower-case hex), or what was given when it is no hex at all."""
    if not key:
        return None
    try:
        return bytes.fromhex(str(key)).hex()
    except ValueError:
        return str(key)


def restored_without_pq_half(path: Path) -> bool:
    """R1142 (row 1304): whether the marker beside the key at ``path`` records a restore that placed it alone because the
    backup held no post-quantum half. False when there is no marker, or it cannot be read: only a notice hangs on this,
    never whose the key is (that asks whether the marker is there, whatever it holds)."""
    return restored_marker_body(path).get("no_post_quantum_half") is True


def restored_marker_body(path: Path) -> dict:
    """What the marker beside the key at ``path`` holds, or ``{}``: no marker, one that cannot be read, or no object."""
    try:
        body = json.loads(keyfile.read_settled(restored_key_marker(path))[0])
    except (OSError, ValueError, RecursionError):
        return {}
    return body if isinstance(body, dict) else {}


def restored_marker_present(path: Path) -> bool:
    """Whether a restored-key marker stands beside the key at ``path``, whatever it holds (R801 (3))."""
    return _marker_present(restored_key_marker(path))


def restored_key_chosen(path: Path) -> str | None:
    """Row 1343: the public key (hex) the person chose to sign with although a restore placed it, or None. The caller
    compares it with the key that is there: the choice is for that key alone. It never makes the key count as this
    installation's own (:func:`is_this_installations_key` asks only whether the marker is there)."""
    chosen = restored_marker_body(path).get("chosen_to_sign")
    return chosen if isinstance(chosen, str) else None


def _with_fields(body: dict, fields: dict[str, str | None]) -> dict:
    return {k: v for k, v in {**body, **fields}.items() if k not in fields or v is not None}


def update_restored_marker(path: Path, **fields: str | None) -> bool:
    """Row 1343: set ``fields`` in the marker beside ``path`` (None removes one); True when written. ``chosen_to_sign``: the
    public key the person chose to sign with. ``replaced_by``: the one this installation is putting in its place. The rest of
    the marker stays, and it is replaced whole, so there is no moment without it."""
    marker = restored_key_marker(path)
    with restored_marker_lock(path):
        if not _marker_present(marker):
            return False
        sealed = (json.dumps(_with_fields(restored_marker_body(path), fields)) + "\n").encode("utf-8")
        return keyfile.replace_in_place(marker, lambda: sealed, lambda _sealed: None, None, "restored-key marker")


def _drop_restored_marker(path: Path) -> None:
    """Remove the R801 marker: called right after a NEW key was made at ``path`` (by a signer that found none, or by the
    person's choice of one, row 1343), the one moment a marker is known to describe a key that is gone. Whatever is at that name goes (a link is removed, never
    followed); a marker that cannot be removed stays and keeps counting, which only costs a click."""
    marker = restored_key_marker(path)
    with restored_marker_lock(path):
        try:
            if os.path.isdir(marker) and not os.path.islink(marker):
                os.rmdir(marker)
            else:
                os.unlink(marker)
        except FileNotFoundError:
            return
        except OSError:
            return
        keyfile.flush_key_folder(marker.parent, marker.name)


def is_this_installations_key(public_key: object, path: Path | None = None, *, own: str | None = None) -> bool | None:
    """True when ``public_key`` (hex, any case or spacing) is the public half of THIS installation's signing key.

    False when it is another key (or not a key at all); None when this installation's own key could not be read, so the
    question has no answer. Like :func:`existing_public_key_hex` it never creates or rewrites a key. A signature checked
    against the key an artifact carries proves only that the artifact is unchanged since it was signed (R800); this is
    the question that says WHO signed it. R801: a key a restore placed counts as ANOTHER installation's while its
    marker exists (:func:`restored_key_marker`); every caller asks here and none compares keys itself."""
    path = path or _default_key_path()
    if own is None:  # ``own``: this installation's public key the caller already read (a list compares many keys)
        state = _key_file_state(path)
        if state == "absent":
            return False  # no key yet: nothing this installation signed can exist
        if state == "unreadable":
            return None  # row 403: a keys folder that cannot be opened is no answer, never "no key" and never "own"
        own = existing_public_key_hex(path)
        if own is None:
            return None
    try:
        same = bytes.fromhex(str(public_key)) == bytes.fromhex(own)
    except ValueError:
        return False
    # R801: a key a restore placed is another installation's until this one makes its own, whoever made the backup (an
    # import-only install has no key, so a crafted backup could otherwise plant the key its next backup is signed with).
    # A key a restore placed BEFORE this build wrote no marker and cannot be told apart: import reports travel in
    # backups, so one found in the data folder may describe another machine's restore (or be planted to demote this
    # installation's own key). Such a key keeps counting as this installation's own; the release note says so.
    if _marker_present(restored_key_marker(path)):
        return False
    return same


def signing_key_state(path: Path | None = None) -> tuple[str, str | None]:
    """``(state, public key hex)`` for the review screen; never writes.

    ``state`` is ``"none"`` (no key file yet: export creates one), ``"ok"`` (a readable
    Ed25519 key) or ``"unreadable"`` (a file is there but export cannot use it, so the review
    must not promise a key is created: it is not, and saving fails).
    """
    path = path or _default_key_path()
    state = _key_file_state(path)
    if state == "absent" and _nothing_at_the_name(path):
        return "none", None
    if state != "present":
        # row 403: "none" promises that export creates a key; a keys path under a FILE (ENOTDIR) or a link to nothing at
        # the key's name cannot hold that promise, so they read as unreadable here (they stay "not own" in the comparison)
        return "unreadable", None
    pub = existing_public_key_hex(path)
    return ("ok", pub) if pub is not None else ("unreadable", None)


def public_key_hex(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    return raw.hex()


# --------------------------------------------------------------------------- #
# Bundle construction
# --------------------------------------------------------------------------- #


#: The fields of one evidence item, in the order a reader sees them. The review screen
#: before an export lists THESE, so what it promises and what ``_article_item`` writes are
#: one list (tests/test_evidence_review.py asserts they agree). The article's TEXT is not
#: among them: the item carries the SHA-256 of the text, never the text.
ITEM_FIELDS = (
    "id",
    "url",
    "canonical_url",
    "source_id",
    "title",
    "published_at",
    "stored_hash",
    "content_sha256",
)


def _article_item(article) -> dict:
    """One evidence item: provenance + a content hash recomputed from the stored text."""
    content_sha256 = hashlib.sha256((article.content or "").encode("utf-8")).hexdigest()
    return {
        "id": article.id,
        "url": article.url,
        "canonical_url": article.canonical_url,
        "source_id": article.source_id,
        "title": article.title,
        "published_at": article.published_at.isoformat() if article.published_at else None,
        "stored_hash": article.hash,
        "content_sha256": content_sha256,
    }


def canonical_bytes(payload: dict) -> bytes:
    """Deterministic serialization used for hashing/signing (sorted keys, no spaces)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _leaf(item: dict) -> str:
    """Merkle leaf = hash of the ENTIRE canonical item, so every provenance field
    (url, canonical_url, source_id, published_at, stored_hash, content_sha256) is
    covered by the Merkle root -- not just the content hash."""
    return hashlib.sha256(canonical_bytes(item)).hexdigest()


class ScopeIncomplete(ValueError):
    """A search scope's stated match count is not the number of articles written (row 1135): refused, never signed."""


def build_manifest(
    articles,
    *,
    case_name: str | None = None,
    dossier: dict | None = None,
    scope: dict | None = None,
    listed: dict | None = None,
) -> dict:
    """Build the unsigned manifest (items + Merkle root + metadata).

    ``articles`` may be any iterable (row 1135 hands in a chunked reader, so the stored text of a large
    scope is never held at once; each article's text is hashed and let go).

    ``dossier`` (S08-01 S2) is written as ``manifest.dossier``. It is not a Merkle leaf: the
    signature is over the whole canonical manifest, so it is covered by the signature, and
    :func:`verify_bundle` checks it with no change. A bundle without it is byte-for-byte the
    bundle this function always wrote.

    ``scope`` (row 1135, R1078): for a selection made by a search, ``{"query": ..., "complete": True}``; the
    manifest records it with ``match_count``, the exact number of articles written, which the caller has
    made every match (``src.reporting.evidence_scope``). A given ``match_count`` that differs from the items
    written is refused here, and :func:`verify_bundle` checks the same equality.

    ``listed`` (row 1178, R1097): for an explicit id list or a dossier's joined articles (row 1188), ``{"count": n, "left_out": {...}}``: ``count`` is the number
    of listed articles the gate kept, which must be the number written (else refused, as for a scope), and
    ``left_out`` is recorded as ``manifest.left_out`` when any listed article was left out (quarantined, or from a
    source being deleted), so the file itself says what it does not hold and why."""
    items = [_article_item(a) for a in articles]
    if listed is not None and not _same_count(listed.get("count"), len(items)):
        raise ScopeIncomplete("refused: an evidence bundle holds exactly the listed articles the review showed")
    if scope is not None:
        scope = {**scope, "match_count": scope.get("match_count", len(items))}
        if scope.get("complete") is not True or not _same_count(scope["match_count"], len(items)):
            raise ScopeIncomplete("refused: an evidence bundle is built only from every article its scope matched")
    # Row 1263: the app's JSON boundary rewrites country codes to their wire form (alpha-3, src/api/country_wire.py) on
    # the way out. A bundle signed over the inside form ("fr") but sent in the wire form ("FRA") fails its own check, so
    # every part of the manifest is put in its wire form BEFORE it is hashed and signed; the boundary then finds nothing
    # to rewrite. Items carry no country field today; they go through too, so a future one cannot reopen this.
    from src.api.country_wire import to_wire

    items = [to_wire(it) for it in items]
    dossier = to_wire(dossier) if dossier is not None else None
    scope = to_wire(scope) if scope is not None else None
    leaves = [_leaf(it) for it in items]
    merkle_root = compute_merkle_root(leaves) if leaves else None
    manifest: dict = {
        "bundle_version": BUNDLE_VERSION,
        "case_name": case_name,
        "generated_at": datetime.now(UTC).isoformat(),
        "item_count": len(items),
        "merkle_root": merkle_root,
        "items": items,
    }
    if dossier is not None:
        manifest["dossier"] = dossier
    if scope is not None:
        manifest["scope"] = scope
    if listed is not None and any(int(v) for v in (listed.get("left_out") or {}).values()):
        manifest["left_out"] = {k: int(v) for k, v in listed["left_out"].items()}
    return manifest


def sign_manifest(manifest: dict, key: Ed25519PrivateKey) -> dict:
    """Return a signed bundle: {manifest, signature, public_key, algorithm}."""
    signature = key.sign(canonical_bytes(manifest)).hex()
    return {
        "manifest": manifest,
        "signature": signature,
        "public_key": public_key_hex(key),
        "algorithm": "ed25519",
    }


def build_signed_bundle(
    articles,
    key: Ed25519PrivateKey,
    *,
    case_name: str | None = None,
    dossier: dict | None = None,
    scope: dict | None = None,
    listed: dict | None = None,
) -> dict:
    return sign_manifest(
        build_manifest(articles, case_name=case_name, dossier=dossier, scope=scope, listed=listed), key
    )


# --------------------------------------------------------------------------- #
# Independent verification (no app/DB needed -- just the bundle + crypto)
# --------------------------------------------------------------------------- #


def _same_count(stated: object, actual: int) -> bool:
    """A stated count equals ``actual`` only as a whole number: ``True`` or ``1.0`` is not a count (bool is an int)."""
    return type(stated) is int and stated == actual


#: The verdict for a bundle written by a 0.6.0 build whose country codes were rewritten after signing (row 1263).
SIGNED_BEFORE_ROW_1263 = (
    "signature does not match as sent, but matches with its country codes in the form they were signed in: a known "
    "fault of 0.6.0 dossier exports (row 1263), not by itself a sign of tampering; re-export and verify on 0.7.0"
)


def _codes_as_signed_before_row1263(payload):
    """``payload`` with each wire-form country code (``FRA``) put back in the inside form a 0.6.0 build signed (``fr``).

    The inverse of :func:`src.api.country_wire.to_wire` on the same fields; a value that is not a recognised code is
    left as it is. Approximate: a code the wire form cannot give back (``uk`` sent as ``GBR``, ``int``) is read as the
    usual alpha-2, so such a bundle gets the plain verdict. Used only to NAME the row 1263 fault, never to pass a bundle.
    """
    from src.api.country_wire import CODE_FIELDS, CODE_KEYED_FIELDS, CODE_LIST_FIELDS
    from src.catalog.countries import country_payload_iso2

    def code(v):
        return (country_payload_iso2(v) or v) if isinstance(v, str) and len(v) == 3 and v.isascii() and v.isupper() else v

    if isinstance(payload, dict):
        out = {}
        for k, v in payload.items():
            if k in CODE_FIELDS and isinstance(v, str):
                out[k] = code(v)
            elif k in CODE_LIST_FIELDS and isinstance(v, list):
                out[k] = [code(x) if isinstance(x, str) else
                          ({**_codes_as_signed_before_row1263(x), "code": code(x["code"])} if isinstance(x, dict) and "code" in x
                           else _codes_as_signed_before_row1263(x)) for x in v]
            elif k in CODE_KEYED_FIELDS and isinstance(v, dict):
                out[k] = {code(kk): vv for kk, vv in v.items()}
            else:
                out[k] = _codes_as_signed_before_row1263(v)
        return out
    if isinstance(payload, list):
        return [_codes_as_signed_before_row1263(v) for v in payload]
    return payload


def verify_bundle(bundle: dict, *, trusted_public_key: str | None = None) -> tuple[bool, str]:
    """Verify a bundle's Merkle root and Ed25519 signature.

    Returns (ok, reason). Recomputes the Merkle root from the full items (detecting
    any tampered field) and checks the signature over the manifest.

    IMPORTANT (chain of custody): a valid signature only proves "signed by the key
    embedded in the bundle". An attacker can tamper, re-sign with their OWN key, and
    swap in their public key. To prove the bundle came from a specific signer, pass
    ``trusted_public_key`` (the signer's known/pinned public key); verification then
    requires the bundle's key to match it. Without it, the result note says the key
    is unpinned.
    """
    manifest = bundle.get("manifest")
    if not manifest:
        return False, "no manifest"

    bundle_key = bundle.get("public_key")
    if trusted_public_key is not None and bundle_key != trusted_public_key:
        return False, "signed by an untrusted key (does not match the pinned public key)"

    items = manifest.get("items", [])
    if not isinstance(items, list):
        return False, "malformed bundle: not the shape this app exports"

    # 1. Recompute the Merkle root from the full items as presented.
    leaves = [_leaf(it) for it in items]
    recomputed = compute_merkle_root(leaves) if leaves else None
    if recomputed != manifest.get("merkle_root"):
        return False, "merkle root mismatch (an item was altered/added/removed)"

    # 2. Verify the signature over the canonical manifest bytes.
    # A missing/non-string public key already reached the same verdict via the
    # TypeError that bytes.fromhex raises below; checking it here reports the same
    # thing without relying on an exception to classify it. Placed AFTER the Merkle
    # step so a bundle that is broken in both ways still reports the Merkle failure
    # first, exactly as before.
    if not isinstance(bundle_key, str):
        return False, "malformed signature or public key"
    try:
        pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(bundle_key))
        pub.verify(bytes.fromhex(bundle["signature"]), canonical_bytes(manifest))
    except (KeyError, ValueError, TypeError):
        return False, "malformed signature or public key"
    except InvalidSignature:
        # Row 1263 (R1119): a bundle signed before the fix was signed over its country codes' inside form ("fr") and
        # sent in their wire form ("FRA"). Checked again with the codes read back in the inside form; a match is named
        # as that known fault, never passed: the bytes as presented are still not the bytes that were signed.
        # Named only when the presented manifest is EXACTLY the wire form of what was signed: a code added beside its
        # other spelling, or anything else changed, folds differently and gets the plain verdict.
        mismatch = (False, "signature does not match (manifest altered or wrong key)")
        try:
            from src.api.country_wire import to_wire

            as_signed = _codes_as_signed_before_row1263(manifest)
            if to_wire(as_signed) != manifest:
                return mismatch
            pub.verify(bytes.fromhex(bundle["signature"]), canonical_bytes(as_signed))
        except ImportError:  # an offline checker without the app's web layer: the plain verdict, never a traceback
            return mismatch
        except (InvalidSignature, KeyError, ValueError, TypeError):
            return mismatch
        return False, SIGNED_BEFORE_ROW_1263

    # 3. Row 1135 (R1078): the counts the manifest states must describe the items it carries. ``item_count`` has
    # always been written as the number of items, so a bundle made before this check still passes it (an altered
    # item fails the Merkle step above first). ``scope`` (a search's query, its exact match count, and that the set
    # is complete) is only in bundles made since. What this proves is that the signed claim agrees with the items; it
    # does not prove the claim true (only the signer's library could), and an older bundle, which has no ``scope``,
    # cannot be told apart from a cut one: that is said wherever the result is shown.
    if "item_count" in manifest and not _same_count(manifest.get("item_count"), len(items)):
        return False, "item count mismatch (the manifest states a different number of items than it carries)"
    scope = manifest.get("scope")
    if scope is not None:
        if not isinstance(scope, dict) or scope.get("complete") is not True:
            return False, "scope is not marked complete (a bundle must hold every article its search matched)"
        if not _same_count(scope.get("match_count"), len(items)):
            return False, "scope count mismatch (the search matched a different number of articles than the bundle holds)"
    # Row 1178 (R1097): a list's left-out counts, when stated, are two whole numbers and nothing else.
    if "left_out" in manifest:
        lo = manifest.get("left_out")
        if (not isinstance(lo, dict) or set(lo) != {"quarantined", "source_being_deleted"}
                or any(type(v) is not int or v < 0 for v in lo.values())):
            return False, "left_out is malformed (the left-out counts must be two whole numbers)"

    if trusted_public_key is None:
        return (
            True,
            f"ok (signed by unpinned key {bundle_key[:16]}...; pin the key to prove provenance)",
        )
    return True, "ok (signature valid and key matches the pinned trusted key)"
