"""Bounds on the one costly thing a key file can make this app do: parse a PEM private key (row 1293).

Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A key file sits in the data folder, so whoever can write that folder (or a backup restored into it) chooses its
bytes. Two of those choices used to cost a request minutes before the app refused the file:

* an RSA private key: ``load_pem_private_key`` checks its primes before handing it back, and a 16384-bit key
  (12.6 KB, under the shared 64 KiB key-file cap) took 39 s; a larger one, still under that cap, far longer;
* a password-protected PKCS8 key: the file names its own key-derivation work, and a 300-byte file can ask for
  2**31 PBKDF2 rounds (20 million already took 3.7 s here).

Every PEM key this app parses is an Ed25519 key, and every other kind is refused right after the parse. So the
parse is refused first when the file is bigger than any Ed25519 key file, or asks for more derivation work than
any this app (or OpenSSL's default) writes; and RSA's prime checks are skipped, which is safe only because a
non-Ed25519 key is refused by every caller right after (tests/test_key_parse_bounds_row1293.py pins both).
The refusals are fixed words: no byte of the file is ever put in one.
"""

from __future__ import annotations

import base64
import re

from cryptography.hazmat.primitives import serialization

#: The largest key file a PEM parse is attempted on. The forms this app writes: the plaintext PKCS8 PEM (119 bytes),
#: the wrap of the raw key (76 bytes) and, before the wrap existed, a PKCS8 PEM under ``BestAvailableEncryption``
#: (302 bytes). 2 KiB leaves room for an OpenSSL "Bag Attributes" preamble, a byte-order mark and CRLF line endings.
ED25519_KEY_FILE_MAX = 2048

#: The most key-derivation rounds a password-protected PKCS8 key may ask for. This app wrote 2048 (cryptography's
#: ``BestAvailableEncryption``), as does OpenSSL by default; a million is about 0.2 s here.
PEM_KDF_MAX_ITERATIONS = 1_000_000

TOO_LARGE = "it is larger than any Ed25519 key file this app reads ({cap} bytes at most), so it was not read"
KDF_REFUSED = "it is a password-protected key that asks for more key-derivation work than this app ever writes, so it was not read"


class KeyFileRefused(ValueError):
    """A key file refused before it is parsed. A ``ValueError``, like every unreadable key the loaders name.

    ``why`` is ``"too_large"`` or ``"kdf"``, so a caller with its own words (the restore's report) need not read the text."""

    def __init__(self, text: str, why: str) -> None:
        super().__init__(text)
        self.why = why


_ENCRYPTED_BLOCK = re.compile(
    rb"-----BEGIN ENCRYPTED PRIVATE KEY-----(.*?)-----END ENCRYPTED PRIVATE KEY-----", re.DOTALL
)

# OIDs, DER-encoded contents (no tag or length)
_PBES2 = bytes.fromhex("2a864886f70d01050d")  # 1.2.840.113549.1.5.13
_PBKDF2 = bytes.fromhex("2a864886f70d01050c")  # 1.2.840.113549.1.5.12
_PBES1_PREFIX = bytes.fromhex("2a864886f70d0105")  # 1.2.840.113549.1.5.{1,3,4,6,10,11}: PBES1 (salt, iterations)
_PKCS12_PBE_PREFIX = bytes.fromhex("2a864886f70d010c01")  # 1.2.840.113549.1.12.1.x: PKCS#12 PBE (salt, iterations)


class _Bad(Exception):
    pass


def _tlv(buf: bytes, at: int) -> tuple[int, bytes, int]:
    """``(tag, contents, next offset)`` of the DER element at ``at``; definite lengths only, never past ``buf``."""
    if at + 2 > len(buf):
        raise _Bad
    tag = buf[at]
    n = buf[at + 1]
    at += 2
    if n & 0x80:
        width = n & 0x7F
        if width == 0 or width > 2 or at + width > len(buf):
            raise _Bad
        n = int.from_bytes(buf[at : at + width], "big")
        at += width
    if at + n > len(buf):
        raise _Bad
    return tag, buf[at : at + n], at + n


def _seq(contents: bytes) -> list[tuple[int, bytes]]:
    out = []
    at = 0
    while at < len(contents):
        tag, body, at = _tlv(contents, at)
        out.append((tag, body))
        if len(out) > 8:
            raise _Bad
    return out


def _iterations(params: bytes) -> int:
    """The iteration count of a ``(salt OCTET STRING, iterationCount INTEGER, ...)`` parameter sequence."""
    items = _seq(params)
    if len(items) < 2 or items[0][0] != 0x04 or items[1][0] != 0x02:
        raise _Bad
    raw = items[1][1]
    if not raw or len(raw) > 8 or raw[0] & 0x80:
        raise _Bad
    return int.from_bytes(raw, "big")


def _kdf_rounds(der: bytes) -> int:
    """The derivation rounds an ``EncryptedPrivateKeyInfo`` asks for; :class:`_Bad` for any scheme not counted in rounds."""
    tag, top, _ = _tlv(der, 0)
    if tag != 0x30:
        raise _Bad
    items = _seq(top)
    if len(items) != 2 or items[0][0] != 0x30:
        raise _Bad
    alg = _seq(items[0][1])
    if len(alg) != 2 or alg[0][0] != 0x06 or alg[1][0] != 0x30:
        raise _Bad
    oid, params = alg[0][1], alg[1][1]
    if oid == _PBES2:
        parts = _seq(params)
        if len(parts) != 2 or parts[0][0] != 0x30:
            raise _Bad
        kdf = _seq(parts[0][1])
        # scrypt, or any other derivation, is refused: this app never wrote one, and scrypt's cost is memory too
        if len(kdf) != 2 or kdf[0] != (0x06, _PBKDF2) or kdf[1][0] != 0x30:
            raise _Bad
        return _iterations(kdf[1][1])
    if oid.startswith(_PKCS12_PBE_PREFIX) or (oid.startswith(_PBES1_PREFIX) and len(oid) == len(_PBES1_PREFIX) + 1):
        return _iterations(params)
    raise _Bad


def _kdf_refused(raw: bytes) -> bool:
    """Whether a password-protected PKCS8 block asks for a derivation this module does not run."""
    for body in _ENCRYPTED_BLOCK.findall(raw):  # none: an unencrypted PEM, or "Proc-Type: 4,ENCRYPTED" (one MD5 round)
        try:
            rounds = _kdf_rounds(base64.b64decode(b"".join(body.split()), validate=True))
        except (_Bad, ValueError):
            return True
        if rounds > PEM_KDF_MAX_ITERATIONS:
            return True
    return False


def refusal_before_parse(raw: bytes, *, kdf: bool = True) -> str | None:
    """``"too_large"``, ``"kdf"`` or ``None``: the refusals no passphrase changes, as a reason code, so a caller says
    it in its own words (``kdf=False`` checks the size alone)."""
    if len(raw) > ED25519_KEY_FILE_MAX:
        return "too_large"
    if kdf and _kdf_refused(raw):
        return "kdf"
    return None


def refusal_text(why: str) -> str:
    """The fixed words for a reason code from :func:`refusal_before_parse`."""
    return TOO_LARGE.format(cap=ED25519_KEY_FILE_MAX) if why == "too_large" else KDF_REFUSED


def needs_a_passphrase(raw: bytes) -> bool:
    """Whether reading this PEM can depend on a passphrase at all (PKCS8 ``ENCRYPTED PRIVATE KEY``, or the traditional
    ``Proc-Type: 4,ENCRYPTED`` header). A wrapped file (not a PEM) is not asked here."""
    return b"ENCRYPTED" in raw


def load_pem_private_key_bounded(raw: bytes, password: bytes | None) -> object:
    """``serialization.load_pem_private_key`` behind this module's two refusals, with RSA's prime checks skipped.

    The caller MUST refuse every key that is not an Ed25519 private key right after: that is what makes skipping the
    checks safe (a key whose primes are wrong is never used)."""
    why = refusal_before_parse(raw, kdf=password is not None)
    if why:
        raise KeyFileRefused(refusal_text(why), why)
    return serialization.load_pem_private_key(raw, password=password, unsafe_skip_rsa_key_validation=True)
