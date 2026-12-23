"""Row 1293: a key file is refused before it is parsed when it is bigger than any Ed25519 key file or asks for more
key-derivation work than this app writes; RSA's prime checks are skipped only because every key that is not Ed25519 is
refused right after; no refusal carries a byte of the file.
"""

from __future__ import annotations

import base64
import os

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.custody import pem_bounds, signing
from src.reporting import evidence as ev

MARK = "ROW1293MARKER"


def _der(tag: int, body: bytes) -> bytes:
    n = len(body)
    if n < 0x80:
        return bytes([tag, n]) + body
    width = (n.bit_length() + 7) // 8
    return bytes([tag, 0x80 | width]) + n.to_bytes(width, "big") + body


def _int(v: int) -> bytes:
    raw = v.to_bytes((v.bit_length() + 8) // 8, "big")
    return _der(0x02, raw)


def _oid(hexs: str) -> bytes:
    return _der(0x06, bytes.fromhex(hexs))


def _encrypted_pem(rounds: int, kdf: str = "pbkdf2") -> bytes:
    """An EncryptedPrivateKeyInfo naming ``rounds`` PBKDF2 rounds (or scrypt); the ciphertext is never reached."""
    if kdf == "pbkdf2":
        kdf_alg = _der(0x30, _oid("2a864886f70d01050c") + _der(0x30, _der(0x04, os.urandom(16)) + _int(rounds)))
    else:  # scrypt: 1.3.6.1.4.1.11591.4.11
        kdf_alg = _der(0x30, _oid("2b06010401da47040b") + _der(0x30, _der(0x04, os.urandom(16)) + _int(1 << 20) + _int(8) + _int(1)))
    enc_alg = _der(0x30, _oid("60864801650304012a") + _der(0x04, os.urandom(16)))  # aes-256-cbc
    pbes2 = _der(0x30, _oid("2a864886f70d01050d") + _der(0x30, kdf_alg + enc_alg))
    der = _der(0x30, pbes2 + _der(0x04, os.urandom(64)))
    b64 = base64.encodebytes(der)
    return b"-----BEGIN ENCRYPTED PRIVATE KEY-----\n" + b64 + b"-----END ENCRYPTED PRIVATE KEY-----\n"


def _big_rsa_pem() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return f"Bag Attributes\n    friendlyName: {MARK}\n".encode() + pem


def _never_parsed(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the file was parsed")

    monkeypatch.setattr(pem_bounds.serialization, "load_pem_private_key", boom)


def test_the_cap_holds_every_form_the_app_writes():
    key = Ed25519PrivateKey.generate()
    forms = [
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.BestAvailableEncryption(b"x" * 64)
        ),
        signing.seal_ed25519_key(key, b"pass"),
    ]
    for raw in forms:
        assert len(raw) * 3 < pem_bounds.ED25519_KEY_FILE_MAX, len(raw)  # room for a preamble and CRLF endings
        assert pem_bounds.refusal_before_parse(raw) is None


@pytest.mark.parametrize("which", ["evidence", "custody"])
def test_a_large_key_file_is_refused_before_any_parse(monkeypatch, tmp_path, which):
    raw = _big_rsa_pem()
    assert len(raw) > pem_bounds.ED25519_KEY_FILE_MAX
    _never_parsed(monkeypatch)
    path = tmp_path / "key.pem"
    if which == "evidence":
        with pytest.raises(ev.EvidenceKeyError) as got:
            ev._parse_key(path, raw, None)
    else:
        with pytest.raises(signing.SigningError) as got:
            signing.parse_ed25519_key(path, raw, b"pass")
    text = str(got.value)
    assert "larger than any Ed25519 key file this app reads" in text and str(pem_bounds.ED25519_KEY_FILE_MAX) in text
    assert MARK not in text and "BEGIN" not in text


@pytest.mark.parametrize("kdf", ["pbkdf2", "scrypt"])
def test_a_password_protected_key_asking_for_too_much_work_is_refused_before_any_parse(monkeypatch, tmp_path, kdf):
    raw = _encrypted_pem(pem_bounds.PEM_KDF_MAX_ITERATIONS + 1, kdf)
    assert len(raw) < pem_bounds.ED25519_KEY_FILE_MAX
    # the first parse (no password) only learns that the file is password-protected, which costs no derivation
    real = serialization.load_pem_private_key
    calls = []

    def spy(data, password=None, **kw):
        calls.append(password)
        if password is not None:
            raise AssertionError("the derivation was run")
        return real(data, password=None, **kw)

    monkeypatch.setattr(pem_bounds.serialization, "load_pem_private_key", spy)
    with pytest.raises(signing.SigningError) as got:
        signing.parse_ed25519_key(tmp_path / "key.pem", raw, b"pass")
    assert "asks for more key-derivation work than this app ever writes" in str(got.value)
    assert calls == [None]


def test_a_password_protected_key_within_the_bound_still_loads(tmp_path):
    key = Ed25519PrivateKey.generate()
    raw = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.BestAvailableEncryption(b"pass")
    )
    got, form = signing.parse_ed25519_key(tmp_path / "key.pem", raw, b"pass")
    assert form == "pkcs8"
    assert got.public_key().public_bytes_raw() == key.public_key().public_bytes_raw()


def test_the_bounded_load_skips_rsa_checks_and_every_caller_refuses_a_key_that_is_not_ed25519(monkeypatch, tmp_path):
    seen = []
    real = serialization.load_pem_private_key

    def spy(data, password=None, **kw):
        seen.append(kw.get("unsafe_skip_rsa_key_validation"))
        return real(data, password=password, **kw)

    monkeypatch.setattr(pem_bounds.serialization, "load_pem_private_key", spy)
    small_rsa = rsa.generate_private_key(public_exponent=65537, key_size=1024).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    assert len(small_rsa) < pem_bounds.ED25519_KEY_FILE_MAX
    with pytest.raises(ev.EvidenceKeyError):
        ev._parse_key(tmp_path / "key.pem", small_rsa, None)
    with pytest.raises(signing.SigningError) as got:
        signing.parse_ed25519_key(tmp_path / "key.pem", small_rsa, None)
    assert "does not hold an Ed25519 private key" in str(got.value)
    assert seen and all(flag is True for flag in seen)


def test_every_pem_private_key_parse_in_src_goes_through_the_bounds():
    """A new loader of a PEM or DER private key would reopen row 1293: the only call is the bounded one."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "src"
    found = []
    for p in root.rglob("*.py"):
        text = p.read_text(encoding="utf-8")
        for name in ("load_pem_private_key(", "load_der_private_key(", "load_ssh_private_key(", "load_key_and_certificates("):
            if name in text:
                found.append((p.relative_to(root).as_posix(), name))
    assert found == [("custody/pem_bounds.py", "load_pem_private_key(")], found


@pytest.mark.parametrize("case", ["large", "kdf"])
def test_a_carried_key_is_refused_once_per_backup_and_named(monkeypatch, tmp_path, case):
    """The restore tries each candidate passphrase on a carried key; the refusals no passphrase changes are made once,
    before any parse, and the key is left out with its own reason (never a silent skip)."""
    from src.backup import merge

    raw = _big_rsa_pem() if case == "large" else _encrypted_pem(pem_bounds.PEM_KDF_MAX_ITERATIONS + 1)
    _never_parsed(monkeypatch)
    calls = []
    real = signing.parse_ed25519_key
    monkeypatch.setattr(signing, "parse_ed25519_key", lambda *a: calls.append(a) or real(*a))
    why = merge._reseal_key("ed25519", tmp_path / "ed.pem", raw, [None, b"one", b"two", b"three"], b"held")
    assert why == (merge._KEY_TOO_LARGE_TO_PARSE if case == "large" else merge._KEY_KDF_REFUSED)
    assert calls == []


def test_a_carried_plaintext_pem_is_parsed_once_not_once_per_passphrase(monkeypatch, tmp_path):
    from src.backup import merge

    raw = rsa.generate_private_key(public_exponent=65537, key_size=1024).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    calls = []
    real = signing.parse_ed25519_key
    monkeypatch.setattr(signing, "parse_ed25519_key", lambda *a: calls.append(a) or real(*a))
    why = merge._reseal_key("ed25519", tmp_path / "ed.pem", raw, [None, b"one", b"two"], b"held")
    assert isinstance(why, str) and len(calls) == 1


def test_the_new_restore_reasons_are_translated_in_every_locale():
    import json
    from pathlib import Path

    from src.backup import merge

    root = Path(__file__).resolve().parents[1] / "src" / "static" / "locales"
    for p in sorted(root.glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in (merge._KEY_TOO_LARGE_TO_PARSE, merge._KEY_KDF_REFUSED):
            assert d.get(k), (p.name, k)
