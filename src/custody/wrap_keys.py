"""Encrypt the signing keys still stored in plain form, as part of "Encrypt this corpus" (row 1497).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A key is wrapped by itself the first time a signer loads it under a passphrase. A key nothing signs with after the encryption stayed in
the clear beside an encrypted library, with nobody told. :func:`wrap_all` wraps each key file that is there, by the same step
(:func:`src.custody.keyfile.replace_in_place`): the SAME key, opened with the passphrase and compared before it replaces anything, so
a failure keeps the original. It never makes a key.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from src.custody import keyfile, signing
from src.monitoring.secret_scrub import env_secret, passphrase_bytes

_LOG = logging.getLogger("custody.wrap_keys")

#: The ML-DSA-65 pair as it is written in the clear: public key + secret key.
MLDSA_PLAIN_LEN = 1952 + 4032

#: Said to the person when a key could not be encrypted (fixed words: no path, no key).
KEYS_LEFT = (
    "A signing key could not be encrypted and is still stored in plain form. It still works, and the app tries again at the next unlock."
)


def is_plain(name: str, raw: bytes) -> bool:
    """Whether the bytes of the key file ``name`` hold a key anyone can read. A PEM protected by its own password is not plain, but it
    is under a cheap key derivation (see :mod:`src.custody.signing`), so it is wrapped with the plain ones."""
    return b"-----BEGIN" in raw if name.endswith(".pem") else len(raw) == MLDSA_PLAIN_LEN


def _key_names() -> list[str]:
    from src.safety.data_scope import APP_KEY_NAMES

    return sorted(n for n in APP_KEY_NAMES if n.endswith((".pem", ".key")))


def _wrap_one(path: Path, passphrase: bytes) -> bool:
    """Whether ``path`` holds no plain key now. ``FileNotFoundError`` when there is no such key."""
    raw, seen = keyfile.read_settled(path)
    if not is_plain(path.name, raw):
        return True
    if path.name.endswith(".pem"):
        key, _form = signing.parse_ed25519_key(path, raw, passphrase)
        public = key.public_key().public_bytes_raw()

        def make() -> bytes:
            return signing.seal_ed25519_key(key, passphrase)

        def check(blob: bytes) -> None:
            back, form = signing.parse_ed25519_key(path, blob, passphrase)
            if form != "wrapped" or back.public_key().public_bytes_raw() != public:
                raise signing.SigningError("the wrapped copy does not hold the same key")
    else:

        def make() -> bytes:
            return signing._wrap(raw, passphrase)

        def check(blob: bytes) -> None:
            if signing._unwrap(blob, passphrase) != raw:
                raise signing.SigningError("the wrapped copy does not hold the same key")

    if keyfile.replace_in_place(path, make, check, seen, "signing key"):
        return True
    return not is_plain(path.name, keyfile.read_settled(path)[0])  # another caller may have wrapped it meanwhile


def _anyone_can_read(path: Path) -> bool:
    """Whether ``path`` holds a whole signing key in plain form. False for a file that cannot be read, or that holds no such key: the list
    of unencrypted files says those could not be checked."""
    try:
        raw, _seen = keyfile.read_settled(path)
        if path.name.endswith(".pem"):
            return signing.parse_ed25519_key(path, raw, None)[1] == "plaintext"
        return is_plain(path.name, raw)
    except Exception:  # noqa: BLE001 - not a readable plain key, which is the answer
        return False


def wrap_all(key: str) -> dict[str, list[str]]:
    """Wrap every plain key file in the keys folder: ``{"encrypted": [...], "left": [...]}``, by file name.

    The passphrase is ``OO_KEY_PASSPHRASE`` when it is set, else ``key``, the library's. Never the one the process holds: a script can hold
    an older one (``OO_DB_PASSPHRASE``, read at import), and a key wrapped under that would be lost with it.
    Never raises: a plain key that could not be wrapped is named in ``left`` and is as it was."""
    from src.paths import data_dir

    done: list[str] = []
    left: list[str] = []
    folder = data_dir() / "keys"
    for name in _key_names():
        path = folder / name
        if not os.path.lexists(path):
            continue
        try:
            before = is_plain(name, keyfile.read_settled(path)[0])
            ok = not before or _wrap_one(path, passphrase_bytes(env_secret("OO_KEY_PASSPHRASE") or key, error=signing.SigningError))
        except Exception as exc:  # noqa: BLE001 - one key's failure never hides that the library is encrypted; the file is as it was
            _LOG.warning("a signing key could not be encrypted; it is as it was (%s)", type(exc).__name__)  # an OS error's text names the path
            ok = before = False
        if not ok:
            if _anyone_can_read(path):  # a key protected by its own password that could not be replaced is not in plain form
                left.append(name)
        elif before:
            done.append(name)
    return {"encrypted": done, "left": left}
