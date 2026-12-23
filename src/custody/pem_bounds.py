"""The one place a PEM private-key file is parsed, and only in the forms this app writes (row 1293).

Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A key file sits in the data folder, and a backup carries its own, so whoever can write that folder or hand the user a
backup chooses its bytes. Handed to OpenSSL as they are, some of those bytes cost a request or an import minutes
before the app refused the key: an RSA key's primes are checked (a 16384-bit key took 39 s), a finite-field DH key's
parameters are checked (a 6000-bit prime, 1.1 KB, took 15 s), and a password-protected PKCS8 key names its own
key-derivation work (a 300-byte file can ask for 2**31 PBKDF2 rounds).

Every PEM key this app parses is an Ed25519 key, in one of the forms it writes or wrote: a plaintext PKCS8
``PRIVATE KEY`` (119 bytes) or, before the custody wrap existed, a PKCS8 ``ENCRYPTED PRIVATE KEY`` under
``BestAvailableEncryption`` (302 bytes: PBES2, PBKDF2 with HMAC-SHA256 at 2048 rounds, AES-256-CBC). So, before
anything reaches OpenSSL, a file is refused unless it is at most :data:`ED25519_KEY_FILE_MAX` bytes and holds exactly
one PEM block that is one of those: a plaintext block must name the Ed25519 algorithm, and a password-protected one
must use PBES2 with PBKDF2 (HMAC-SHA1 or -SHA256, at most :data:`PEM_KDF_MAX_ITERATIONS` rounds) and AES-CBC. That
encrypted form is opened here, with the library's primitives, and its contents must name Ed25519 too. Only then is
the key handed to OpenSSL, with RSA's checks skipped as a second layer (safe because nothing but Ed25519 gets there,
and every caller still refuses any other key right after). Refusals are fixed words: no byte of the file is in one.
"""

from __future__ import annotations

import base64
import re

from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

#: The largest key file read at all. The forms written: 119, 302, and the wrap of the raw key, 76 bytes; 2 KiB leaves
#: room for an OpenSSL "Bag Attributes" preamble, a byte-order mark and CRLF line endings.
ED25519_KEY_FILE_MAX = 2048

#: The most PBKDF2 rounds a password-protected key may ask for. This app wrote 2048, as OpenSSL does by default;
#: 100,000 HMAC-SHA256 rounds take about 20 ms here, so a restore that tries several passphrases stays quick.
PEM_KDF_MAX_ITERATIONS = 100_000

TOO_LARGE = "it is larger than any Ed25519 key file this app reads ({cap} bytes at most), so it was not read"
KDF_REFUSED = (
    "it is a password-protected key that asks for more key-derivation work than this app ever writes, so it was not read"
)


class Refused(ValueError):
    """A key file refused before OpenSSL parses it. A ``ValueError``, like every unreadable key the loaders name; the
    subclass says which refusal, so a caller says it in its own words without reading the exception."""


class KeyTooLarge(Refused):
    """Bigger than any Ed25519 key file."""


class KdfRefused(Refused):
    """A password-protected key asking for more derivation rounds than :data:`PEM_KDF_MAX_ITERATIONS`."""


class NotEd25519(Refused):
    """A private key of another algorithm (RSA, EC, DSA, DH, Ed448, ...), refused before its parameters are read."""


class NotOurForm(Refused):
    """Not one PEM private-key block in a form this app writes: damaged, several blocks, a public key or certificate,
    PEM headers, or a password protection scheme this app never used."""


_ED25519 = bytes.fromhex("2b6570")  # 1.3.101.112
_PBES2 = bytes.fromhex("2a864886f70d01050d")  # 1.2.840.113549.1.5.13
_PBKDF2 = bytes.fromhex("2a864886f70d01050c")  # 1.2.840.113549.1.5.12
_PRF: dict[bytes, type[hashes.SHA1] | type[hashes.SHA256]] = {
    bytes.fromhex("2a864886f70d0207"): hashes.SHA1,  # hmacWithSHA1, PBKDF2's default when no PRF is named
    bytes.fromhex("2a864886f70d0209"): hashes.SHA256,  # hmacWithSHA256
}
_AES_CBC = {
    bytes.fromhex("608648016503040102"): 16,  # aes-128-cbc
    bytes.fromhex("608648016503040116"): 24,  # aes-192-cbc
    bytes.fromhex("60864801650304012a"): 32,  # aes-256-cbc
}
_BLOCK = re.compile(rb"-----BEGIN ([A-Z0-9 ]+)-----(.*?)-----END ([A-Z0-9 ]+)-----", re.DOTALL)
_ENCRYPTED = b"ENCRYPTED PRIVATE KEY"
_PLAIN = b"PRIVATE KEY"


def _tlv(buf: bytes, at: int) -> tuple[int, bytes, int]:
    """``(tag, contents, next offset)`` of the DER element at ``at``: definite lengths only, never past ``buf``."""
    if at + 2 > len(buf):
        raise NotOurForm
    tag = buf[at]
    n = buf[at + 1]
    at += 2
    if n & 0x80:
        width = n & 0x7F
        if width == 0 or width > 2 or at + width > len(buf):
            raise NotOurForm
        n = int.from_bytes(buf[at : at + width], "big")
        at += width
    if at + n > len(buf):
        raise NotOurForm
    return tag, buf[at : at + n], at + n


def _seq(contents: bytes) -> list[tuple[int, bytes]]:
    out: list[tuple[int, bytes]] = []
    at = 0
    while at < len(contents):
        tag, body, at = _tlv(contents, at)
        out.append((tag, body))
        if len(out) > 8:
            raise NotOurForm
    return out


def _whole(der: bytes, tag: int) -> bytes:
    """The contents of ``der``, which must be exactly one element with ``tag``."""
    got, body, end = _tlv(der, 0)
    if got != tag or end != len(der):
        raise NotOurForm
    return body


def _int(body: bytes) -> int:
    if not body or len(body) > 8 or body[0] & 0x80:
        raise NotOurForm
    return int.from_bytes(body, "big")


def _one_block(raw: bytes) -> tuple[bytes, bytes]:
    """``(label, DER)`` of the file's one PEM block. Text before or after it (an OpenSSL preamble) is allowed."""
    if raw.count(b"-----BEGIN") != 1 or raw.count(b"-----END") != 1:
        raise NotOurForm
    m = _BLOCK.search(raw)
    if not m or m.group(1) != m.group(3):
        raise NotOurForm
    label, body = m.group(1), m.group(2)
    if label not in (_PLAIN, _ENCRYPTED):
        # another algorithm's own label; anything else (an OpenSSH key, which may well be Ed25519) is a form not read
        raise NotEd25519 if label in (b"RSA PRIVATE KEY", b"EC PRIVATE KEY", b"DSA PRIVATE KEY") else NotOurForm
    if b":" in body:  # PEM headers ("Proc-Type: 4,ENCRYPTED", ...): a form this app never wrote
        raise NotOurForm
    try:
        der = base64.b64decode(b"".join(body.split()), validate=True)
    except ValueError:
        raise NotOurForm from None
    return label, der


def _require_ed25519(pkcs8: bytes) -> None:
    """A PKCS8 ``PrivateKeyInfo`` naming Ed25519 with a 32-byte key; :class:`NotEd25519` for another algorithm."""
    items = _seq(_whole(pkcs8, 0x30))
    if len(items) < 3 or items[0][0] != 0x02 or items[1][0] != 0x30 or items[2][0] != 0x04:
        raise NotOurForm
    alg = _seq(items[1][1])
    if not alg or alg[0][0] != 0x06:
        raise NotOurForm
    if alg[0][1] != _ED25519:
        raise NotEd25519
    if len(alg) != 1 or len(_whole(items[2][1], 0x04)) != 32:
        raise NotOurForm


def _pbes2(der: bytes) -> tuple[type[hashes.SHA1] | type[hashes.SHA256], bytes, int, int, bytes, bytes]:
    """``(prf, salt, rounds, key length, iv, ciphertext)`` of an ``EncryptedPrivateKeyInfo`` in the one scheme allowed."""
    items = _seq(_whole(der, 0x30))
    if len(items) != 2 or items[0][0] != 0x30 or items[1][0] != 0x04:
        raise NotOurForm
    alg = _seq(items[0][1])
    if len(alg) != 2 or alg[0] != (0x06, _PBES2) or alg[1][0] != 0x30:
        raise NotOurForm
    parts = _seq(alg[1][1])
    if len(parts) != 2 or parts[0][0] != 0x30 or parts[1][0] != 0x30:
        raise NotOurForm
    kdf = _seq(parts[0][1])
    if len(kdf) != 2 or kdf[0] != (0x06, _PBKDF2) or kdf[1][0] != 0x30:
        raise NotOurForm
    kp = _seq(kdf[1][1])
    if len(kp) < 2 or kp[0][0] != 0x04 or kp[1][0] != 0x02:
        raise NotOurForm
    salt, rounds, rest = kp[0][1], _int(kp[1][1]), kp[2:]
    key_len: int | None = None
    if rest and rest[0][0] == 0x02:
        key_len, rest = _int(rest[0][1]), rest[1:]
    prf: type[hashes.SHA1] | type[hashes.SHA256] = hashes.SHA1
    if rest:
        pa = _seq(rest[0][1]) if rest[0][0] == 0x30 else []
        if len(rest) != 1 or not pa or pa[0][0] != 0x06 or pa[0][1] not in _PRF or pa[1:] not in ([], [(0x05, b"")]):
            raise NotOurForm
        prf = _PRF[pa[0][1]]
    enc = _seq(parts[1][1])
    if len(enc) != 2 or enc[0][0] != 0x06 or enc[0][1] not in _AES_CBC or enc[1][0] != 0x04 or len(enc[1][1]) != 16:
        raise NotOurForm
    size = _AES_CBC[enc[0][1]]
    if (key_len is not None and key_len != size) or rounds < 1:
        raise NotOurForm
    if rounds > PEM_KDF_MAX_ITERATIONS:
        raise KdfRefused
    return prf, salt, rounds, size, enc[1][1], items[1][1]


def check_size(raw: bytes) -> None:
    """:class:`KeyTooLarge` for a file bigger than any Ed25519 key file (any form: PEM or the wrap)."""
    if len(raw) > ED25519_KEY_FILE_MAX:
        raise KeyTooLarge


def check_before_any_parse(raw: bytes) -> None:
    """Every refusal no passphrase changes, for a caller about to try several: the size, and for a PEM its form (one
    block, an Ed25519 plaintext key or the one protection scheme within its round bound). Parses nothing costly."""
    check_size(raw)
    if b"-----BEGIN" not in raw:
        return  # the wrap: fixed scrypt parameters, opened by its own code
    label, der = _one_block(raw)
    if label == _PLAIN:
        _require_ed25519(der)
    else:
        _pbes2(der)


def needs_a_passphrase(raw: bytes) -> bool:
    """Whether reading this PEM can depend on a passphrase: its one block is a password-protected key."""
    try:
        return _one_block(raw)[0] == _ENCRYPTED
    except Refused:
        return False


def load_pem_private_key_bounded(raw: bytes, password: bytes | None) -> object:
    """The key in a PEM file this app could have written, or a :class:`Refused` subclass before OpenSSL sees it.

    Like ``serialization.load_pem_private_key``: ``TypeError`` for a password-protected file read without a password,
    ``ValueError`` when the password does not open it (or the file is damaged). The caller MUST still refuse every key
    that is not an Ed25519 private key: RSA's checks are skipped on the strength of that."""
    check_size(raw)
    label, der = _one_block(raw)
    if label == _PLAIN:
        _require_ed25519(der)
        return serialization.load_der_private_key(der, password=None, unsafe_skip_rsa_key_validation=True)
    if password is None:  # as the library does, before any derivation: the caller decides what an unopened file means
        raise TypeError("the key file is password-protected and no password was given")
    prf, salt, rounds, size, iv, ct = _pbes2(der)
    if not ct or len(ct) % 16:
        raise NotOurForm
    key = PBKDF2HMAC(algorithm=prf(), length=size, salt=salt, iterations=rounds).derive(password)
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = dec.update(ct) + dec.finalize()
    unpad = padding.PKCS7(128).unpadder()
    inner = unpad.update(padded) + unpad.finalize()  # ValueError: a wrong password, or a damaged file
    _require_ed25519(inner)
    return serialization.load_der_private_key(inner, password=None, unsafe_skip_rsa_key_validation=True)
