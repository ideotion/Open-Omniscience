"""Row 1497, second part: "Encrypt this corpus" also encrypts the local anchor book and the signing keys.

Before, ``anchors.db`` stayed in the clear for ever beside an encrypted library, and a signing key did until something signed with it.
Pinned: every anchor and every key is there and works after the encryption; each is opened with the passphrase before its plain original
goes; a failure keeps the original, is named, and is tried again at the next unlock; no key is ever made by it; and the page says all
this before the person confirms. Real SQLite and SQLCipher files, real keys, through the product's own ``encrypt_all``.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    PrivateFormat,
)

import src.api.unlock as unlock_mod
from src.custody import keyfile, wrap_keys
from src.custody.anchor import AnchorReceipt, LocalAnchorProvider
from src.custody.signing import PQC_AVAILABLE, HybridSigner, parse_ed25519_key, verify
from src.database import at_rest_state, encrypt_tool
from src.database.connect import connect, is_encrypted_file, set_passphrase
from src.database.writer import write_gate
from src.reporting import evidence

ROOT = Path(__file__).resolve().parents[1]
_KEY = "a-long-enough-passphrase-for-r1497-4Tz"
_SAID = "This also encrypts the custody log's local anchor book and the app's signing keys."


@pytest.fixture(autouse=True)
def _clean():
    write_gate._reset_for_tests()
    at_rest_state._probed.clear()
    yield
    set_passphrase(None)
    at_rest_state._probed.clear()
    write_gate._reset_for_tests()


@pytest.fixture()
def data(tmp_path, monkeypatch):
    """A plaintext data folder with a library, an anchor book of 25 roots and every signing key."""
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    monkeypatch.delenv("OO_KEY_PASSPHRASE", raising=False)
    monkeypatch.delenv("OO_DB_PASSPHRASE", raising=False)
    main = tmp_path / "open_omniscience.db"
    c = sqlite3.connect(str(main))
    c.execute("CREATE TABLE notes(x TEXT)")
    c.execute("INSERT INTO notes VALUES ('saved')")
    c.commit()
    c.close()
    monkeypatch.setattr(unlock_mod, "main_db_path", lambda: main)
    book = LocalAnchorProvider()
    for i in range(25):
        book.anchor(f"{i:064x}", {"note": f"n{i}"})
    book.close()
    HybridSigner()
    keys = tmp_path / "keys"
    HybridSigner(keys / "annotations_ed25519.pem", keys / "annotations_ml_dsa_65.key")
    evidence.load_or_create_signing_key()
    return tmp_path


def _roots(path: Path, key: str | None) -> list[tuple]:
    c = connect(path, key=key) if key else sqlite3.connect(str(path))
    try:
        return [tuple(r) for r in c.execute("SELECT merkle_root, created_at, metadata_json FROM anchors ORDER BY merkle_root")]
    finally:
        c.close()


def _encrypt() -> dict:
    return encrypt_tool.encrypt_all(_KEY, on_library_encrypted=lambda: set_passphrase(_KEY))


def _key_files(data: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in (data / "keys").iterdir() if p.suffix in (".pem", ".key")}


def test_the_anchors_and_the_keys_are_encrypted_and_still_work(data):
    roots = _roots(data / "anchors.db", None)
    before = HybridSigner().public_identity()
    ev = evidence.existing_public_key_hex()
    signed = HybridSigner().sign(b"made before")
    held = HybridSigner()  # a signer the app keeps open across the encryption
    plain = _key_files(data)
    assert len(roots) == 25 and all(wrap_keys.is_plain(n, b) for n, b in plain.items()) and len(plain) == (5 if PQC_AVAILABLE else 3)

    reports = _encrypt()

    assert is_encrypted_file(data / "anchors.db") is True and _roots(data / "anchors.db", _KEY) == roots
    after = _key_files(data)
    assert reports["signing keys"] == {"encrypted": sorted(plain), "left": []}
    assert after.keys() == plain.keys() and not any(wrap_keys.is_plain(n, b) for n, b in after.items())
    signer = HybridSigner()
    assert signer.public_identity() == before and signer.key_protection == "aes256gcm-scrypt" and evidence.existing_public_key_hex() == ev
    assert verify(signer.sign(b"made after"), b"made after") and verify(signed, b"made before") and verify(held.sign(b"x"), b"x")
    book = LocalAnchorProvider()
    try:
        got = book.anchor("f" * 64)
        assert book.verify(got)[0] and book.verify(AnchorReceipt("local", f"{3:064x}", "", None, ""))[0]
    finally:
        book.close()
    assert at_rest_state.status()["complete"] is True


def test_an_anchor_book_left_open_writes_into_the_encrypted_file(data):
    book = LocalAnchorProvider()
    try:
        try:
            _encrypt()
        except encrypt_tool.EncryptPartial as held:  # Windows refuses to replace a file that is held open: the book stays as it was
            assert held.pending == ["anchors"] and len(_roots(data / "anchors.db", None)) == 25
            return
        book.anchor("e" * 64)
    finally:
        book.close()
    assert ("e" * 64) in [r[0] for r in _roots(data / "anchors.db", _KEY)]


def test_a_key_that_cannot_be_encrypted_is_kept_named_and_done_at_the_next_unlock(data, monkeypatch):
    plain = _key_files(data)
    real = keyfile.replace_in_place

    def refuse_custody(path, *a, **k):
        return False if path.name == "custody_ed25519.pem" else real(path, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(keyfile, "replace_in_place", refuse_custody)
        reports = _encrypt()
    assert reports["signing keys"]["left"] == ["custody_ed25519.pem"]
    assert _key_files(data)["custody_ed25519.pem"] == plain["custody_ed25519.pem"]

    at_rest_state.finish_pending(_KEY)
    assert not wrap_keys.is_plain("custody_ed25519.pem", _key_files(data)["custody_ed25519.pem"])


def test_a_wrapped_copy_that_does_not_open_never_replaces_the_key(data, monkeypatch):
    plain = _key_files(data)
    monkeypatch.setattr("src.custody.signing._wrap", lambda raw, pp: b"\0" * 60)
    assert wrap_keys.wrap_all(_KEY) == {"encrypted": [], "left": sorted(plain)}
    assert _key_files(data) == plain


def test_a_book_that_cannot_be_encrypted_is_kept_and_done_at_the_next_unlock(data, monkeypatch):
    real = encrypt_tool.encrypt_database

    def fail_anchors(path, *a, **k):
        if Path(path).name == "anchors.db":
            raise OSError("no")
        return real(path, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(encrypt_tool, "encrypt_database", fail_anchors)
        with pytest.raises(encrypt_tool.EncryptPartial) as left:
            _encrypt()
    assert left.value.pending == ["anchors"] and len(_roots(data / "anchors.db", None)) == 25
    st = at_rest_state.status()
    assert st["pending"] == ["anchors"] and st["complete"] is False

    assert at_rest_state.finish_pending(_KEY)["finished"] == ["anchors"]
    assert len(_roots(data / "anchors.db", _KEY)) == 25


def test_the_reason_says_a_key_was_left_beside_the_stores_that_were(data, monkeypatch):
    monkeypatch.setattr(keyfile, "replace_in_place", lambda *a, **k: False)
    monkeypatch.setattr(encrypt_tool, "_encrypt_the_rest", lambda *a, **k: ["custody"])
    with pytest.raises(encrypt_tool.EncryptPartial) as left:
        _encrypt()
    assert left.value.reasons == [wrap_keys.KEYS_LEFT]


def test_no_key_and_no_book_are_made_by_an_encryption(data):
    for p in (data / "keys").iterdir():
        p.unlink()
    (data / "anchors.db").unlink()
    reports = _encrypt()
    assert reports["signing keys"] == {"encrypted": [], "left": []}
    assert not list((data / "keys").iterdir()) and not (data / "anchors.db").exists()


def test_a_key_under_another_passphrase_is_left_alone_and_not_called_plain(data, monkeypatch):
    monkeypatch.setenv("OO_KEY_PASSPHRASE", "quite-another-passphrase-8Lm")
    wrap_keys.wrap_all(_KEY)
    wrapped = _key_files(data)
    HybridSigner()  # opens under the key passphrase, which wins over the database's
    monkeypatch.delenv("OO_KEY_PASSPHRASE")
    assert wrap_keys.wrap_all(_KEY) == {"encrypted": [], "left": []} and _key_files(data) == wrapped


def test_an_older_passphrase_held_by_a_script_is_never_the_one_the_keys_get(data):
    """scripts/encrypt_db.py hands nothing over after the library, so the process still holds what it read from the environment."""
    set_passphrase("an-older-passphrase-from-the-environment")
    encrypt_tool.encrypt_all(_KEY)
    raw = (data / "keys" / "custody_ed25519.pem").read_bytes()
    assert parse_ed25519_key(data / "keys" / "custody_ed25519.pem", raw, _KEY.encode())[1] == "wrapped"


def test_only_a_whole_plain_key_is_said_to_be_left_and_no_path_is_logged(data, caplog):
    pem = data / "keys" / "custody_ed25519.pem"
    pem.write_bytes(b"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n")
    other = data / "keys" / "annotations_ed25519.pem"
    other.write_bytes(Ed25519PrivateKey.generate().private_bytes(
        Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(b"another password")))
    assert wrap_keys.wrap_all(_KEY)["left"] == []
    assert b"AAAA" in pem.read_bytes() and b"ENCRYPTED" in other.read_bytes()
    said = [r.getMessage() for r in caplog.records if r.name == "custody.wrap_keys"]
    assert len(said) == 2 and not any(str(data) in m for m in said)


def test_a_key_protected_by_its_own_password_that_cannot_be_replaced_is_not_called_plain(data, monkeypatch):
    pem = data / "keys" / "custody_ed25519.pem"
    pem.write_bytes(Ed25519PrivateKey.generate().private_bytes(
        Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(_KEY.encode())))
    monkeypatch.setattr(keyfile, "replace_in_place", lambda *a, **k: False)
    assert "custody_ed25519.pem" not in wrap_keys.wrap_all(_KEY)["left"]


def test_the_panic_erase_reaches_the_copy_beside_a_linked_anchor_book(data, tmp_path_factory):
    from src.safety.crypto_erase import quick_crypto_erase

    ext = tmp_path_factory.mktemp("ext")
    (data / "anchors.db").rename(ext / "anchors.db")
    try:
        (data / "anchors.db").symlink_to(ext / "anchors.db")
    except OSError:
        pytest.skip("no links here")
    _encrypt()
    stopped = ext / "anchors.db.replaced-20260101T000000Z"
    stopped.write_bytes(b"SQLite format 3\0" + b"n1" * 4000)
    (ext / "mine.db").write_bytes(b"mine")
    assert list(ext.glob("pre-encrypt-*-anchors.db"))
    assert data.is_relative_to(tmp_path_factory.getbasetemp())
    quick_crypto_erase(True, data_dir=data)
    assert not list(ext.glob("pre-encrypt-*")) and not stopped.exists() and (ext / "mine.db").read_bytes() == b"mine"


def test_it_is_said_before_the_person_confirms_in_every_language():
    index = (ROOT / "src/static/index.html").read_text(encoding="utf-8")
    start = (ROOT / "src/static/unlock.html").read_text(encoding="utf-8")
    assert index.index('id="atrest-encrypt"') < index.index(_SAID) < index.index('id="atrest-consent"')
    assert start.index('id="view-at-start"') < start.index(_SAID) < start.index('id="as-consent"')
    for f in (ROOT / "src/static/locales").glob("*.json"):
        words = json.loads(f.read_text(encoding="utf-8"))
        assert _SAID in words and wrap_keys.KEYS_LEFT in words and "Anchor book" in words, f.name
    for page in ("app-core.js", "app-backup.js", "unlock.js"):
        assert wrap_keys.KEYS_LEFT in (ROOT / "src/static" / page).read_text(encoding="utf-8"), page
