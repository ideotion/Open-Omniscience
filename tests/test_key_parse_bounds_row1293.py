"""Row 1293: only the PEM forms this app writes reach OpenSSL. A key file bigger than any Ed25519 key file, another
algorithm's key (whose parameters OpenSSL would check, at a cost the file chooses), a password-protected key in a
scheme this app never wrote or asking for more rounds than it ever wrote: each is refused first, in fixed words that
carry no byte of the file; the restore refuses a carried key once per backup and names why.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.ed448 import Ed448PrivateKey
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.custody import pem_bounds, signing
from src.reporting import evidence as ev

MARK = "ROW1293MARKER"
PASS = b"row 1293 passphrase"


def _der(tag: int, body: bytes) -> bytes:
    n = len(body)
    if n < 0x80:
        return bytes([tag, n]) + body
    width = (n.bit_length() + 7) // 8
    return bytes([tag, 0x80 | width]) + n.to_bytes(width, "big") + body


def _int(v: int) -> bytes:
    return _der(0x02, v.to_bytes((v.bit_length() + 8) // 8, "big"))


def _oid(hexs: str) -> bytes:
    return _der(0x06, bytes.fromhex(hexs))


def _pem(label: str, der: bytes) -> bytes:
    return f"-----BEGIN {label}-----\n".encode() + base64.encodebytes(der) + f"-----END {label}-----\n".encode()


def _encrypted(rounds: int, kdf: str = "pbkdf2", prf: str = "2a864886f70d0209") -> bytes:
    """An EncryptedPrivateKeyInfo naming ``rounds`` (its ciphertext is never reached by a refusal)."""
    salt = _der(0x04, os.urandom(16))
    if kdf == "pbkdf2":
        params = salt + _int(rounds) + _der(0x30, _oid(prf) + b"\x05\x00")
        kdf_alg = _der(0x30, _oid("2a864886f70d01050c") + _der(0x30, params))
        enc = _der(0x30, _oid("60864801650304012a") + _der(0x04, os.urandom(16)))
        alg = _der(0x30, _oid("2a864886f70d01050d") + _der(0x30, kdf_alg + enc))
    elif kdf == "scrypt":
        kdf_alg = _der(0x30, _oid("2b06010401da47040b") + _der(0x30, salt + _int(1 << 20) + _int(8) + _int(1)))
        enc = _der(0x30, _oid("60864801650304012a") + _der(0x04, os.urandom(16)))
        alg = _der(0x30, _oid("2a864886f70d01050d") + _der(0x30, kdf_alg + enc))
    else:  # PKCS#12 pbeWithSHAAnd3-KeyTripleDES-CBC
        alg = _der(0x30, _oid("2a864886f70d010c0103") + _der(0x30, salt + _int(rounds)))
    return _pem("ENCRYPTED PRIVATE KEY", _der(0x30, alg + _der(0x04, os.urandom(64))))


def _dh_key() -> bytes:
    """A PKCS8 key of the finite-field DH algorithm, the kind whose parameters OpenSSL checks for primality (a large
    non-named prime costs it tens of seconds); this one is never handed to OpenSSL, so its numbers need not be real."""
    p = (1 << 4095) + 12345
    alg = _der(0x30, _oid("2a864886f70d010301") + _der(0x30, _int(p) + _int(2)))
    return _pem("PRIVATE KEY", _der(0x30, _int(0) + alg + _der(0x04, _int(7))))


def _plain(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def _protected(key, password: bytes) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.BestAvailableEncryption(password)
    )


def _big_rsa_pem() -> bytes:
    pem = _plain(rsa.generate_private_key(public_exponent=65537, key_size=4096))
    return f"Bag Attributes\n    friendlyName: {MARK}\n".encode() + pem


@pytest.fixture
def no_openssl_parse(monkeypatch):
    """Fails the test the moment anything is handed to OpenSSL's key parsers or a derivation runs."""

    def boom(*a, **k):
        raise AssertionError("handed to OpenSSL")

    monkeypatch.setattr(pem_bounds.serialization, "load_der_private_key", boom)
    monkeypatch.setattr(pem_bounds, "PBKDF2HMAC", boom)
    monkeypatch.setattr(serialization, "load_pem_private_key", boom)


def test_every_form_the_app_writes_passes_with_room_to_spare():
    key = Ed25519PrivateKey.generate()
    for raw in (_plain(key), _protected(key, b"x" * 64), signing.seal_ed25519_key(key, b"pass")):
        assert len(raw) * 3 < pem_bounds.ED25519_KEY_FILE_MAX, len(raw)
        pem_bounds.check_before_any_parse(raw)


def test_a_preamble_a_byte_order_mark_and_crlf_still_load(tmp_path):
    key = Ed25519PrivateKey.generate()
    want = key.public_key().public_bytes_raw()
    for body, pw in ((_plain(key), None), (_protected(key, PASS), PASS)):
        raw = b"\xef\xbb\xbfBag Attributes\r\n    localKeyID: 01 02\r\n" + body.replace(b"\n", b"\r\n")
        got, form = signing.parse_ed25519_key(tmp_path / "k.pem", raw, pw)
        assert got.public_key().public_bytes_raw() == want
        assert form == ("pkcs8" if pw else "plaintext")
        if pw is None:
            got2, _legacy = ev._parse_key(tmp_path / "k.pem", raw, None)
            assert got2.public_key().public_bytes_raw() == want


@pytest.mark.parametrize("which", ["evidence", "custody"])
def test_a_large_key_file_is_refused_before_any_parse(no_openssl_parse, tmp_path, which):
    raw = _big_rsa_pem()
    assert len(raw) > pem_bounds.ED25519_KEY_FILE_MAX
    if which == "evidence":
        with pytest.raises(ev.EvidenceKeyError) as got:
            ev._parse_key(tmp_path / "key.pem", raw, None)
    else:
        with pytest.raises(signing.SigningError) as got:
            signing.parse_ed25519_key(tmp_path / "key.pem", raw, PASS)
    text = str(got.value)
    assert "larger than any Ed25519 key file this app reads" in text and str(pem_bounds.ED25519_KEY_FILE_MAX) in text
    assert MARK not in text and "BEGIN" not in text


@pytest.mark.parametrize("make", ["dh", "rsa", "ec", "ed448"])
@pytest.mark.parametrize("which", ["evidence", "custody"])
def test_another_algorithm_is_refused_before_openssl_reads_its_parameters(no_openssl_parse, tmp_path, make, which):
    raw = {
        "dh": _dh_key,
        "rsa": lambda: _plain(rsa.generate_private_key(public_exponent=65537, key_size=1024)),
        "ec": lambda: _plain(ec.generate_private_key(ec.SECP256R1())),
        "ed448": lambda: _plain(Ed448PrivateKey.generate()),
    }[make]()
    assert len(raw) <= pem_bounds.ED25519_KEY_FILE_MAX
    if which == "evidence":
        with pytest.raises(ev.EvidenceKeyError, match="does not hold an Ed25519 private key"):
            ev._parse_key(tmp_path / "key.pem", raw, None)
    else:
        with pytest.raises(signing.SigningError, match="does not hold an Ed25519 private key"):
            signing.parse_ed25519_key(tmp_path / "key.pem", raw, PASS)


def test_a_traditional_block_headers_and_two_blocks_are_refused_unparsed(no_openssl_parse, tmp_path):
    rsa_trad = rsa.generate_private_key(public_exponent=65537, key_size=1024).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
    )
    with pytest.raises(signing.SigningError, match="does not hold an Ed25519"):
        signing.parse_ed25519_key(tmp_path / "k.pem", rsa_trad, None)
    headers = b"-----BEGIN PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\n\nAAAA\n-----END PRIVATE KEY-----\n"
    with pytest.raises(signing.SigningError, match="not a readable PEM private key"):
        signing.parse_ed25519_key(tmp_path / "k.pem", headers, None)
    two = _plain(Ed25519PrivateKey.generate()) + _dh_key()
    with pytest.raises(signing.SigningError, match="not a readable PEM private key"):
        signing.parse_ed25519_key(tmp_path / "k.pem", two, None)


@pytest.mark.parametrize("scheme", ["rounds", "scrypt", "pkcs12", "sha512"])
def test_a_password_protected_key_outside_the_one_scheme_is_refused_before_any_derivation(
    no_openssl_parse, tmp_path, scheme
):
    raw = {
        "rounds": lambda: _encrypted(pem_bounds.PEM_KDF_MAX_ITERATIONS + 1),
        "scrypt": lambda: _encrypted(0, "scrypt"),
        "pkcs12": lambda: _encrypted(2048, "pkcs12"),
        "sha512": lambda: _encrypted(2048, prf="2a864886f70d020b"),
    }[scheme]()
    with pytest.raises(signing.SigningError) as got:
        signing.parse_ed25519_key(tmp_path / "key.pem", raw, PASS)
    if scheme == "rounds":
        assert "asks for more key-derivation work than this app ever writes" in str(got.value)
    else:  # never named as too much work, nor as a wrong passphrase: it is a scheme this app never wrote
        assert "password-protected in a form this app never wrote" in str(got.value)
    # with no passphrase held, the form is still named first rather than "unlock the app"
    with pytest.raises(signing.SigningError) as unheld:
        signing.parse_ed25519_key(tmp_path / "key.pem", raw, None)
    assert str(unheld.value) == str(got.value)


def test_an_openssh_key_is_named_unreadable_never_another_algorithm(no_openssl_parse, tmp_path):
    raw = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption()
    )
    with pytest.raises(signing.SigningError, match="not a readable PEM private key"):
        signing.parse_ed25519_key(tmp_path / "k.pem", raw, None)
    with pytest.raises(ev.EvidenceKeyError, match="not a readable PEM private key"):
        ev._parse_key(tmp_path / "k.pem", raw, None)


def test_the_encrypted_form_within_the_bound_loads_and_a_wrong_passphrase_is_not_called_too_much_work(tmp_path):
    key = Ed25519PrivateKey.generate()
    raw = _protected(key, PASS)
    got, form = signing.parse_ed25519_key(tmp_path / "key.pem", raw, PASS)
    assert form == "pkcs8" and got.public_key().public_bytes_raw() == key.public_key().public_bytes_raw()
    with pytest.raises(signing.SigningError) as wrong:
        signing.parse_ed25519_key(tmp_path / "key.pem", raw, b"not it")
    assert "key-derivation" not in str(wrong.value)


def test_an_encrypted_key_of_another_algorithm_is_refused_after_opening_before_openssl(monkeypatch, tmp_path):
    raw = _protected(Ed448PrivateKey.generate(), PASS)

    def boom(*a, **k):
        raise AssertionError("handed to OpenSSL")

    monkeypatch.setattr(pem_bounds.serialization, "load_der_private_key", boom)
    with pytest.raises(signing.SigningError, match="does not hold an Ed25519"):
        signing.parse_ed25519_key(tmp_path / "key.pem", raw, PASS)


def test_a_carried_encrypted_key_of_another_algorithm_is_named_not_left_as_unopened(tmp_path):
    from src.backup import merge

    raw = _protected(Ed448PrivateKey.generate(), PASS)
    why = merge._reseal_key("ed25519", tmp_path / "ed.pem", raw, [b"held", b"other", PASS], b"held")
    assert why == merge._KEY_NOT_A_FORM_WRITTEN


def test_the_load_skips_rsa_checks_as_a_second_layer(monkeypatch, tmp_path):
    seen = []
    real = serialization.load_der_private_key

    def spy(data, password=None, **kw):
        seen.append(kw.get("unsafe_skip_rsa_key_validation"))
        return real(data, password=password, **kw)

    monkeypatch.setattr(pem_bounds.serialization, "load_der_private_key", spy)
    signing.parse_ed25519_key(tmp_path / "k.pem", _plain(Ed25519PrivateKey.generate()), None)
    assert seen == [True]


def test_every_private_key_parse_in_src_goes_through_the_bounds():
    """A new loader of a PEM or DER private key would reopen row 1293: the bounded module is the only one."""
    root = Path(__file__).resolve().parents[1] / "src"
    names = (
        "load_pem_private_key(",
        "load_der_private_key(",
        "load_ssh_private_key(",
        "load_key_and_certificates(",
        "load_pem_parameters(",
        "load_der_parameters(",
    )
    found = sorted(
        {(p.relative_to(root).as_posix(), n) for p in root.rglob("*.py") for n in names if n in p.read_text(encoding="utf-8")}
    )
    assert found == [("custody/pem_bounds.py", "load_der_private_key(")], found


@pytest.mark.parametrize("case", ["large", "kdf", "dh"])
def test_a_carried_key_is_refused_once_per_backup_and_named(no_openssl_parse, monkeypatch, tmp_path, case):
    """The restore tries each candidate passphrase on a carried key; the refusals no passphrase changes are made once,
    before any parse, and the key is left out with its own reason (never a silent skip)."""
    from src.backup import merge

    raw = {"large": _big_rsa_pem, "kdf": lambda: _encrypted(pem_bounds.PEM_KDF_MAX_ITERATIONS + 1), "dh": _dh_key}[case]()
    calls = []
    real = signing.parse_ed25519_key
    monkeypatch.setattr(signing, "parse_ed25519_key", lambda *a: calls.append(a) or real(*a))
    why = merge._reseal_key("ed25519", tmp_path / "ed.pem", raw, [None, b"one", b"two", b"three"], b"held")
    want = {"large": merge._KEY_TOO_LARGE_TO_PARSE, "kdf": merge._KEY_KDF_REFUSED, "dh": merge._KEY_NOT_A_FORM_WRITTEN}
    assert why == want[case]
    assert calls == []


@pytest.mark.parametrize("held", [None, b"held"])
def test_a_carried_plaintext_key_is_parsed_once_with_the_same_outcome(monkeypatch, tmp_path, held):
    from src.backup import merge

    key = Ed25519PrivateKey.generate()
    # a preamble saying ENCRYPTED does not make the restore try every passphrase: the block's label decides
    raw = b"Comment: ENCRYPTED\n" + _plain(key)
    calls = []
    real = signing.parse_ed25519_key
    monkeypatch.setattr(signing, "parse_ed25519_key", lambda *a: calls.append(a) or real(*a))
    got = merge._reseal_key("ed25519", tmp_path / "ed.pem", raw, [None, b"one", b"two"], held)
    assert not isinstance(got, str), got
    _bytes, how, public, opener = got
    assert (how, opener) == (("as_carried", 0) if held is None else ("resealed", 0))
    assert public == key.public_key().public_bytes_raw().hex()
    assert len(calls) == (1 if held is None else 2)  # the carried file once, then the resealed copy read back


def test_the_new_restore_reasons_are_translated_in_every_locale():
    import json

    from src.backup import merge

    root = Path(__file__).resolve().parents[1] / "src" / "static" / "locales"
    for p in sorted(root.glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in (merge._KEY_TOO_LARGE_TO_PARSE, merge._KEY_KDF_REFUSED, merge._KEY_NOT_A_FORM_WRITTEN):
            assert d.get(k), (p.name, k)
