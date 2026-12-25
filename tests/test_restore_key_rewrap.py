"""A restore places a carried key wrapped under THIS install's passphrase, and never over a key that is there (R448).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE TWO DEFECTS. (1) A backup carries the signing keys (``keys/``: the evidence key, the custody signer's two, the
annotation signer's two) as the install that wrote it wrapped them, under ITS passphrase. The restore placed the
bytes as they were, so on an install with another passphrase every export and backup failed on the evidence key
until someone moved the file aside. (2) The placement checked ``exists()`` and then ``os.replace``-d the carried
bytes into place: a key an export created between the two was overwritten, and the bundles already signed with it
lost their signer.

WHAT THE RESTORE DOES NOW (``merge._restore_key_members``). A key this install has is kept. A carried key is opened
with the passphrases the restore has (this install's, the source corpus's, the backup's) and written the way this
install writes its own, checked by reading it back before anything is written. One that none of them opens is not
written and is reported by name. The placement is ``keyfile.create_new``, which refuses to replace a file.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.backup import merge
from src.custody import signing
from tests.backup_helper import staged_artifact

SOURCE = "marker-source-passphrase-5d2e81"  # the passphrase of the install that wrote the backup
BACKUP = "marker-backup-passphrase-a03c47"  # the passphrase the backup itself is encrypted under
HERE = "marker-this-install-passphrase-c9b1"  # the passphrase this install holds
EVIDENCE = "keys/evidence_ed25519.pem"
CUSTODY_ED = "keys/custody_ed25519.pem"
CUSTODY_ML = "keys/custody_ml_dsa_65.key"

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")


class _FakeMldsa:
    """Stands in for the post-quantum backend, so the ML-DSA key file's restore is tested without the library. Its keys
    have the ML-DSA-65 sizes and keep tr = SHAKE256(public key) where FIPS 204 does (bytes 64..128 of the secret key),
    since the restore checks that where the library is absent (R811)."""

    PUBLIC_KEY_SIZE = 1952

    @staticmethod
    def _public(sk: bytes) -> bytes:
        return hashlib.shake_256(b"fake-mldsa-public" + sk[:64]).digest(1952)

    @classmethod
    def generate_keypair(cls):
        seed = os.urandom(64)
        pk = cls._public(seed)
        sk = seed + hashlib.shake_256(pk).digest(64) + os.urandom(4032 - 128)
        return pk, sk

    # R811 (1): the restore checks a carried pair with one sign-and-verify round trip, so the stand-in signs too: the
    # public key it derives from the secret key, then the bytes (a public key from another pair does not verify)
    @classmethod
    def sign(cls, sk: bytes, data: bytes) -> bytes:
        return cls._public(sk) + data

    @staticmethod
    def verify(pk: bytes, data: bytes, sig: bytes) -> bool:
        return sig == pk + data


def _ml_blob() -> bytes:
    """An ML-DSA-65 key file's bytes (public key + secret key) whose halves belong together."""
    pk, sk = _FakeMldsa.generate_keypair()
    return pk + sk


@pytest.fixture(autouse=True)
def _nothing_held_unless_a_test_holds_one(tmp_path, monkeypatch):
    from src.database import connect

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "live"))
    monkeypatch.delenv("OO_KEY_PASSPHRASE", raising=False)
    monkeypatch.setattr(connect, "_passphrase", None)


def _hold(monkeypatch, passphrase: str) -> None:
    monkeypatch.setenv("OO_KEY_PASSPHRASE", passphrase)


def _seed(key: Ed25519PrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )


def _pub(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _plain_pem(key: Ed25519PrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


def _wrapped(key: Ed25519PrivateKey, passphrase: str) -> bytes:
    """Built from the custody wrap directly, not through the code under test."""
    return signing._wrap(_seed(key), passphrase.encode())


def _opens_with(path: Path, passphrase: str) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(signing._unwrap(path.read_bytes(), passphrase.encode()))


def _stage(tmp_path: Path, members: dict[str, bytes], *given: str):
    """A real ``StagedArtifact`` carrying ``members`` (role ``keys``) and the passphrases the restore was given."""
    staging = tmp_path / "staging"
    for name, body in members.items():
        p = staging / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
    live = tmp_path / "live"
    live.mkdir(exist_ok=True)
    staged = staged_artifact(staging, members=[{"name": n, "role": "keys"} for n in members])
    staged.key_passphrases = tuple(given)
    return staged, live


def test_a_key_wrapped_under_the_source_install_is_placed_wrapped_under_this_one(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    key = Ed25519PrivateKey.generate()
    staged, live = _stage(tmp_path, {EVIDENCE: _wrapped(key, SOURCE)}, SOURCE, BACKUP)
    out = merge.merge_side_files(staged)["keys"]
    assert out["restored"] == [EVIDENCE] and out["resealed"] == [EVIDENCE], out
    assert out["not_placed"] == [] and out["kept_local"] == []
    placed = live / EVIDENCE
    assert _pub(_opens_with(placed, HERE)) == _pub(key), "the SAME key, now opened by this install's passphrase"
    with pytest.raises(Exception):  # noqa: B017 - the GCM tag check: the source's passphrase no longer opens it
        _opens_with(placed, SOURCE)


def test_the_backup_passphrase_opens_a_key_the_corpus_passphrase_does_not(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    key = Ed25519PrivateKey.generate()
    staged, live = _stage(tmp_path, {EVIDENCE: _wrapped(key, BACKUP)}, SOURCE, BACKUP)  # Ed25519 alone: the evidence key
    out = merge.merge_side_files(staged)["keys"]
    assert out["resealed"] == [EVIDENCE], out
    assert _pub(_opens_with(live / EVIDENCE, HERE)) == _pub(key)


def test_a_key_already_wrapped_under_this_install_is_placed_as_carried(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    raw = _wrapped(Ed25519PrivateKey.generate(), HERE)
    staged, live = _stage(tmp_path, {EVIDENCE: raw}, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    assert out["restored"] == [EVIDENCE] and out["resealed"] == [], out
    assert (live / EVIDENCE).read_bytes() == raw


def test_a_key_none_of_the_passphrases_opens_is_not_written_and_is_named(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    raw = _wrapped(Ed25519PrivateKey.generate(), "a-passphrase-nobody-gave-the-restore")
    staged, live = _stage(tmp_path, {EVIDENCE: raw}, SOURCE, BACKUP)
    report = merge.merge_side_files(staged)
    out = report["keys"]
    assert out["restored"] == [] and [e["name"] for e in out["not_placed"]] == [EVIDENCE], out
    assert "not written" in out["not_placed"][0]["reason"]
    assert not (live / EVIDENCE).exists(), "a key this install cannot open blocked every export: it is not placed"
    assert not (live / "keys" / ".pending").exists()
    text = json.dumps(report, default=str)
    for secret in (SOURCE, BACKUP, HERE):
        assert secret not in text


def test_the_key_this_install_has_is_kept_byte_for_byte(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {EVIDENCE: _wrapped(Ed25519PrivateKey.generate(), SOURCE)}, SOURCE)
    mine = _wrapped(Ed25519PrivateKey.generate(), HERE)
    (live / "keys").mkdir()
    (live / EVIDENCE).write_bytes(mine)
    out = merge.merge_side_files(staged)["keys"]
    assert out["kept_local"] == [EVIDENCE] and out["restored"] == [], out
    assert (live / EVIDENCE).read_bytes() == mine


def test_a_key_made_while_the_restore_ran_is_never_overwritten(tmp_path, monkeypatch):
    """The race: the key is absent when the restore looks and present when it places. It used to be replaced."""
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {EVIDENCE: _wrapped(Ed25519PrivateKey.generate(), SOURCE)}, SOURCE)
    theirs = _wrapped(Ed25519PrivateKey.generate(), HERE)
    real = merge._reseal_key

    def an_export_makes_its_key_meanwhile(kind, local, raw, candidates, held):
        out = real(kind, local, raw, candidates, held)
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(theirs)
        return out

    monkeypatch.setattr(merge, "_reseal_key", an_export_makes_its_key_meanwhile)
    out = merge.merge_side_files(staged)["keys"]
    assert (live / EVIDENCE).read_bytes() == theirs, "the key an export made in between is the one that stays"
    assert out["kept_local"] == [EVIDENCE] and out["restored"] == [], out
    assert not (live / "keys" / ".pending").exists()


def test_a_sealed_copy_that_does_not_read_back_as_the_same_key_is_not_written(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {EVIDENCE: _wrapped(Ed25519PrivateKey.generate(), SOURCE)}, SOURCE)
    other = Ed25519PrivateKey.generate()
    real_seal = signing.seal_ed25519_key
    monkeypatch.setattr(signing, "seal_ed25519_key", lambda _key, passphrase: real_seal(other, passphrase))
    out = merge.merge_side_files(staged)["keys"]
    assert [e["name"] for e in out["not_placed"]] == [EVIDENCE], out
    assert "did not read back as the same key" in out["not_placed"][0]["reason"]
    assert not (live / EVIDENCE).exists()


def test_a_plaintext_key_is_wrapped_as_it_is_placed(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    key = Ed25519PrivateKey.generate()
    staged, live = _stage(tmp_path, {EVIDENCE: _plain_pem(key)}, BACKUP)
    out = merge.merge_side_files(staged)["keys"]
    assert out["resealed"] == [EVIDENCE], out
    assert b"-----BEGIN" not in (live / EVIDENCE).read_bytes()
    assert _pub(_opens_with(live / EVIDENCE, HERE)) == _pub(key)


@posix_only
def test_an_install_that_holds_no_passphrase_gets_the_carried_key_still_encrypted_never_in_the_clear(tmp_path):
    """R613: the restore could open it with the backup's passphrase, and still writes nothing in the clear: the bytes are
    placed as carried, and the import report says how to unlock them."""
    from src.backup.import_reports import render_import_report_markdown

    key = Ed25519PrivateKey.generate()
    carried = _wrapped(key, BACKUP)
    staged, live = _stage(tmp_path, {EVIDENCE: carried}, BACKUP)
    staged.key_passphrase_roles = ("backup",)
    keys = merge.merge_side_files(staged)["keys"]
    assert keys["still_encrypted"] == [{"name": EVIDENCE, "opened_with": "backup"}], keys
    assert keys["resealed"] == [] and keys["restored"] == [EVIDENCE], keys
    placed = live / EVIDENCE
    assert placed.read_bytes() == carried, "placed exactly as carried"
    assert _pub(_opens_with(placed, BACKUP)) == _pub(key), "and it is the same key, under the backup's passphrase"
    assert stat.S_IMODE(placed.stat().st_mode) == 0o600
    md = render_import_report_markdown({"outcome": "ok", "side_files": {"keys": keys}})
    section = md[md.index("## Signing keys still encrypted") :]
    assert "set OO_KEY_PASSPHRASE to that passphrase and restart" in section
    assert f"- `{EVIDENCE}`: opens with the backup's passphrase" in section
    first = section.splitlines()[2]
    assert first.startswith("**Backups cannot be exported until the evidence key is unlocked.**"), section
    assert "every backup is signed" in first.lower(), "the backup export, the operator's safety net, is said first"
    assert "pending queue" not in section, "the custody wording is for the custody key"


def test_the_restored_evidence_key_signs_on_this_install(tmp_path, monkeypatch):
    """The defect as an operator met it: after the restore, the evidence key loads under this install's passphrase."""
    from src.reporting import evidence as ev

    _hold(monkeypatch, HERE)
    key = Ed25519PrivateKey.generate()
    staged, live = _stage(tmp_path, {EVIDENCE: _wrapped(key, SOURCE)}, SOURCE)
    merge.merge_side_files(staged)
    assert ev.public_key_hex(ev.load_or_create_signing_key(live / EVIDENCE)) == _pub(key).hex()


def test_an_mldsa_key_is_resealed_as_the_same_pair(tmp_path, monkeypatch):
    monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", True)
    _hold(monkeypatch, HERE)
    pk, sk = _FakeMldsa.generate_keypair()
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode())}, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    assert out["resealed"] == [CUSTODY_ED, CUSTODY_ML], out
    raw = (live / CUSTODY_ML).read_bytes()
    assert signing.parse_mldsa_key(live / CUSTODY_ML, raw, HERE.encode()) == (pk, sk, "wrapped")


def test_an_mldsa_key_is_not_placed_where_the_library_cannot_read_it(tmp_path, monkeypatch):
    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: os.urandom(200)}, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    why = {e["name"]: e["reason"] for e in out["not_placed"]}
    assert set(why) == {CUSTODY_ED, CUSTODY_ML}, out  # a pair is placed whole or not at all
    assert "post-quantum" in why[CUSTODY_ML] and why[CUSTODY_ED] == merge._KEY_PAIR_HALF
    assert not (live / CUSTODY_ML).exists() and not (live / CUSTODY_ED).exists()


def test_a_file_that_is_not_a_key_this_app_writes_is_not_placed_and_said_so(tmp_path, monkeypatch):
    """R808 (row 379): it stays in the backup, so the keys folder holds only the app's own names."""
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {"keys/notes.txt": b"something an operator kept here"}, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    assert out["restored"] == [] and out["not_app_keys"] == {"count": 1, "listed": 1}, out
    assert out["not_placed"] == [{"name": "keys/notes.txt", "reason": merge._KEY_NOT_APP, "reason_i18n": out["not_placed"][0]["reason_i18n"]}]
    assert not (live / "keys" / "notes.txt").exists()


def test_a_member_name_outside_the_keys_folder_is_refused(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {"keys/deeper/notes.txt": b"x"}, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    assert [e["name"] for e in out["not_placed"]] == ["keys/deeper/notes.txt"], out
    assert not (live / "keys" / "deeper").exists()


def test_the_passphrases_never_show_in_the_staged_artifact_repr(tmp_path):
    staged, _live = _stage(tmp_path, {}, SOURCE, BACKUP)
    assert SOURCE not in repr(staged) and BACKUP not in repr(staged)


def test_key_passphrases_for_gives_each_passphrase_once_the_corpus_first():
    from src.backup.artifact import key_passphrases_for

    assert key_passphrases_for(SOURCE, BACKUP) == (SOURCE, BACKUP)
    assert key_passphrases_for(None, BACKUP) == (BACKUP,)
    assert key_passphrases_for(BACKUP, BACKUP) == (BACKUP,)
    assert key_passphrases_for(None, None) == ()


@pytest.mark.parametrize(
    ("corpus", "backup", "roles"),
    [
        (SOURCE, BACKUP, ("corpus", "backup")),
        (None, BACKUP, ("backup",)),
        (SOURCE, None, ("corpus",)),
        (BACKUP, BACKUP, ("backup and corpus",)),
        (None, None, ()),
    ],
)
def test_each_passphrase_given_is_named_by_what_it_was_given_as(tmp_path, corpus, backup, roles):
    """The import report says which passphrase unlocks a key still encrypted by its ROLE, so the restore keeps the
    role beside each passphrase (and never the other way round: no role is ever a passphrase)."""
    from src.backup.artifact import give_key_passphrases, key_passphrases_for

    staged, _live = _stage(tmp_path, {})
    give_key_passphrases(staged, corpus, backup)
    assert staged.key_passphrases == key_passphrases_for(corpus, backup)
    assert staged.key_passphrase_roles == roles
    assert SOURCE not in repr(staged) and BACKUP not in repr(staged)


def test_a_backup_written_on_another_install_restores_a_key_that_signs_here(tmp_path, monkeypatch):
    """End to end through the real writer and reader: the evidence key made by the export on install A (holding
    SOURCE) comes back on install B (holding HERE) under B's passphrase, opened with the corpus passphrase given."""
    from src.backup.export_folder import allocate_export_folder
    from src.backup.stream_backup import (
        CorpusSource,
        _no_freeze,
        read_stream_backup,
        write_stream_backup,
    )
    from src.reporting import evidence as ev
    from tests.test_evidence_key_wrap import _corpus

    a = tmp_path / "install-a"
    monkeypatch.setenv("OO_DATA_DIR", str(a))
    _hold(monkeypatch, SOURCE)
    dest = allocate_export_folder(tmp_path / "drive")
    src = CorpusSource(path=_corpus(tmp_path), member_name="corpus.db", encrypted=False, freeze=_no_freeze)
    summary = write_stream_backup(dest, BACKUP, corpus_source=src, volume_size=128 * 1024)
    signer = summary["envelope"]["public_key"]

    b = tmp_path / "install-b"
    b.mkdir()
    monkeypatch.setenv("OO_DATA_DIR", str(b))
    _hold(monkeypatch, HERE)
    staged = read_stream_backup(dest, BACKUP, b / "staging-root", corpus_passphrase=SOURCE)
    assert staged.key_passphrases == (SOURCE, BACKUP)
    assert staged.key_passphrase_roles == ("corpus", "backup")
    out = merge.merge_side_files(staged)["keys"]
    assert EVIDENCE in out["resealed"], out
    assert ev.public_key_hex(ev.load_or_create_signing_key(b / EVIDENCE)) == signer


# --------------------------------------------------------------------------- #
#  The independent read's findings (2026-11-08): pairs, parse failures, the
#  operator's report, and the claims that had no test of their own.
# --------------------------------------------------------------------------- #
def _unknown_algorithm_pem() -> bytes:
    """A PKCS8 PEM whose algorithm OID (1.2.3.4) the library does not know: it raises UnsupportedAlgorithm, not SigningError."""
    import base64

    der = bytes.fromhex("302e020100300506032a0304042204 20".replace(" ", "")) + os.urandom(32)
    return b"-----BEGIN PRIVATE KEY-----\n" + base64.encodebytes(der) + b"-----END PRIVATE KEY-----\n"


def test_a_plaintext_key_is_placed_when_nothing_is_held_or_given(tmp_path):
    raw = _plain_pem(Ed25519PrivateKey.generate())
    staged, live = _stage(tmp_path, {EVIDENCE: raw})
    out = merge.merge_side_files(staged)["keys"]
    assert out["restored"] == [EVIDENCE] and out["resealed"] == [], out
    assert (live / EVIDENCE).read_bytes() == raw and out["still_encrypted"] == []
    assert out["written_as"].startswith("as carried"), out["written_as"]


def test_a_passphrase_this_install_cannot_encode_writes_no_key(tmp_path, monkeypatch):
    """Nothing can be wrapped under it, so a key is not written at all: never written plaintext on an encrypted install."""
    from src.database import connect

    monkeypatch.setattr(connect, "_passphrase", "lone-\ud800-surrogate")
    staged, live = _stage(tmp_path, {EVIDENCE: _wrapped(Ed25519PrivateKey.generate(), BACKUP)}, BACKUP)
    out = merge.merge_side_files(staged)["keys"]
    assert [e["name"] for e in out["not_placed"]] == [EVIDENCE], out
    assert "not written" in out["not_placed"][0]["reason"]
    assert not (live / EVIDENCE).exists()


def test_the_live_database_passphrase_is_tried_when_another_one_is_held(tmp_path, monkeypatch):
    from src.database import connect

    monkeypatch.setattr(connect, "_passphrase", "marker-live-db-passphrase-71e0")
    _hold(monkeypatch, HERE)  # OO_KEY_PASSPHRASE: the key passphrase this install holds
    key = Ed25519PrivateKey.generate()
    staged, live = _stage(tmp_path, {EVIDENCE: _wrapped(key, "marker-live-db-passphrase-71e0")})
    out = merge.merge_side_files(staged)["keys"]
    assert out["resealed"] == [EVIDENCE], out
    assert _pub(_opens_with(live / EVIDENCE, HERE)) == _pub(key)


def test_an_mldsa_copy_that_does_not_read_back_as_the_same_pair_is_not_written(tmp_path, monkeypatch):
    monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", True)
    _hold(monkeypatch, HERE)
    pk, sk = _FakeMldsa.generate_keypair()
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode())}, SOURCE)
    real_seal = signing.seal_mldsa_key
    other_pk, other_sk = _FakeMldsa.generate_keypair()
    monkeypatch.setattr(signing, "seal_mldsa_key", lambda _pk, _sk, passphrase: real_seal(other_pk, other_sk, passphrase))
    out = merge.merge_side_files(staged)["keys"]
    why = {e["name"]: e["reason"] for e in out["not_placed"]}
    assert set(why) == {CUSTODY_ED, CUSTODY_ML}, out
    assert "did not read back as the same key" in why[CUSTODY_ML]
    assert not (live / CUSTODY_ML).exists() and not (live / CUSTODY_ED).exists()


def test_a_key_file_the_library_cannot_parse_is_reported_and_the_import_goes_on(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    # the annotation key cannot be read and sorts before the evidence key, so the evidence key being placed shows the
    # step went on past it (a second security read of row 379: a file judged by its name proves nothing here)
    staged, live = _stage(
        tmp_path,
        {"keys/annotations_ed25519.pem": _unknown_algorithm_pem(), EVIDENCE: _wrapped(Ed25519PrivateKey.generate(), HERE)},
        SOURCE,
    )
    out = merge.merge_side_files(staged)["keys"]
    assert [e["name"] for e in out["not_placed"]] == ["keys/annotations_ed25519.pem"], out
    assert out["restored"] == [EVIDENCE], "the step went on past the file it could not read"
    assert not (live / "keys" / "annotations_ed25519.pem").exists()


def test_a_write_failure_placing_a_key_fails_the_stage(tmp_path, monkeypatch):
    """An OSError other than "a file is there" is not a kept key: the import fails before the live corpus is touched."""
    from src.custody import keyfile

    _hold(monkeypatch, HERE)
    staged, _live = _stage(tmp_path, {EVIDENCE: _wrapped(Ed25519PrivateKey.generate(), HERE)}, SOURCE)

    def disk_full(path, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(keyfile, "create_new", disk_full)
    with pytest.raises(OSError, match="No space left"):
        merge.merge_side_files(staged)


def test_a_keys_path_that_is_a_file_fails_the_stage_and_is_not_called_kept(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {EVIDENCE: _wrapped(Ed25519PrivateKey.generate(), HERE)}, SOURCE)
    (live / "keys").write_bytes(b"not a folder")
    with pytest.raises(OSError):
        merge.merge_side_files(staged)


def test_half_a_pair_is_never_grafted_onto_the_half_this_install_has(tmp_path, monkeypatch):
    monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", True)
    _hold(monkeypatch, HERE)
    pk, sk = _FakeMldsa.generate_keypair()
    carried = {
        CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE),
        CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode()),
    }
    staged, live = _stage(tmp_path, carried, SOURCE)
    mine = _wrapped(Ed25519PrivateKey.generate(), HERE)
    (live / "keys").mkdir()
    (live / CUSTODY_ED).write_bytes(mine)
    out = merge.merge_side_files(staged)["keys"]
    assert sorted(out["kept_local"]) == [CUSTODY_ED, CUSTODY_ML] and out["restored"] == [], out
    assert (live / CUSTODY_ED).read_bytes() == mine
    assert not (live / CUSTODY_ML).exists(), "the source's ML-DSA key would have signed beside this install's Ed25519 key"


def test_a_pair_is_placed_whole_or_not_at_all(tmp_path, monkeypatch):
    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)
    _hold(monkeypatch, HERE)
    carried = {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: os.urandom(200)}
    staged, live = _stage(tmp_path, carried, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    reasons = {e["name"]: e["reason"] for e in out["not_placed"]}
    assert set(reasons) == {CUSTODY_ED, CUSTODY_ML}, out
    assert "post-quantum" in reasons[CUSTODY_ML] and "pair" in reasons[CUSTODY_ED]
    assert not (live / CUSTODY_ED).exists() and not (live / CUSTODY_ML).exists()


def test_a_pair_both_halves_of_which_open_is_placed_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", True)
    _hold(monkeypatch, HERE)
    ed = Ed25519PrivateKey.generate()
    pk, sk = _FakeMldsa.generate_keypair()
    carried = {CUSTODY_ED: _wrapped(ed, SOURCE), CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode())}
    staged, live = _stage(tmp_path, carried, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    assert sorted(out["resealed"]) == [CUSTODY_ED, CUSTODY_ML], out
    assert _pub(_opens_with(live / CUSTODY_ED, HERE)) == _pub(ed)
    assert signing.parse_mldsa_key(live / CUSTODY_ML, (live / CUSTODY_ML).read_bytes(), HERE.encode())[:2] == (pk, sk)


def test_the_import_report_names_a_key_that_was_not_restored():
    from src.backup.import_reports import render_import_report_markdown

    md = render_import_report_markdown(
        {"outcome": "ok", "side_files": {"keys": {"not_placed": [{"name": EVIDENCE, "reason": "a fixed reason"}]}}}
    )
    assert "## Signing keys not restored" in md
    assert f"`{EVIDENCE}`: a fixed reason" in md
    quiet = render_import_report_markdown({"outcome": "ok", "side_files": {"keys": {"not_placed": [], "restored": [EVIDENCE]}}})
    assert "Signing keys" not in quiet


def test_the_single_file_reader_hands_the_restore_its_backup_passphrase(tmp_path, monkeypatch):
    from src.backup.artifact import cleanup_staging, read_artifact, write_backup_v2
    from src.database.session import init_db

    _hold(monkeypatch, SOURCE)
    init_db()
    dest = tmp_path / "one.oobak"
    write_backup_v2(dest, passphrase=BACKUP)
    staged = read_artifact(dest.read_bytes(), BACKUP, staging_root=tmp_path)
    try:
        assert staged.key_passphrases == (BACKUP,)
        assert staged.key_passphrase_roles == ("backup",)
    finally:
        cleanup_staging(staged)


def test_the_legacy_volume_reader_hands_the_restore_both_passphrases(tmp_path, monkeypatch):
    from src.backup.artifact import cleanup_staging, read_volume_backup, write_backup_v2
    from src.backup.volumes import write_volume_set
    from src.database.session import init_db

    init_db()
    inner = tmp_path / "inner.zip"
    write_backup_v2(inner)  # an oo-backup-2 zip, the payload a legacy oo-volumes-1 set carries
    vols = tmp_path / "vols"
    write_volume_set(inner, vols, BACKUP)
    staged = read_volume_backup(vols, BACKUP, tmp_path, corpus_passphrase=SOURCE)
    try:
        assert staged.key_passphrases == (SOURCE, BACKUP)
        assert staged.key_passphrase_roles == ("corpus", "backup")
    finally:
        cleanup_staging(staged)


# --------------------------------------------------------------------------- #
#  The delta read's findings (2026-11-08).
# --------------------------------------------------------------------------- #
def test_without_the_post_quantum_library_a_wrapped_pair_is_still_restored_whole(tmp_path, monkeypatch):
    """The ML-DSA wrap is AES-GCM over the key bytes: it moves under this install's passphrase with no ML-DSA code."""
    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)
    _hold(monkeypatch, HERE)
    ed = Ed25519PrivateKey.generate()
    ml = _ml_blob()  # public + secret key bytes, as the signer stores them
    carried = {CUSTODY_ED: _wrapped(ed, SOURCE), CUSTODY_ML: signing.seal_mldsa_key(ml, b"", SOURCE.encode())}
    staged, live = _stage(tmp_path, carried, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    assert sorted(out["resealed"]) == [CUSTODY_ED, CUSTODY_ML] and out["not_placed"] == [], out
    assert _pub(_opens_with(live / CUSTODY_ED, HERE)) == _pub(ed)
    assert signing._unwrap((live / CUSTODY_ML).read_bytes(), HERE.encode()) == ml


def test_without_the_library_an_mldsa_key_already_wrapped_here_is_placed_as_carried(tmp_path, monkeypatch):
    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)
    _hold(monkeypatch, HERE)
    raw = signing.seal_mldsa_key(_ml_blob(), b"", HERE.encode())
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), HERE), CUSTODY_ML: raw}, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    assert out["restored"] == [CUSTODY_ED, CUSTODY_ML] and out["resealed"] == [], out
    assert (live / CUSTODY_ML).read_bytes() == raw


def test_without_the_library_and_nothing_held_a_wrapped_mldsa_key_is_placed_still_encrypted(tmp_path, monkeypatch):
    """R613 on the move without the post-quantum library: opened to know it is a key, never written in the clear."""
    from src.backup.import_reports import render_import_report_markdown

    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)
    ml = _ml_blob()
    carried = signing.seal_mldsa_key(ml, b"", BACKUP.encode())
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), BACKUP), CUSTODY_ML: carried}, SOURCE, BACKUP)
    staged.key_passphrase_roles = ("corpus", "backup")
    keys = merge.merge_side_files(staged)["keys"]
    assert keys["still_encrypted"] == [
        {"name": CUSTODY_ED, "opened_with": "backup"},
        {"name": CUSTODY_ML, "opened_with": "backup"},
    ], keys
    assert keys["resealed"] == [], keys
    assert (live / CUSTODY_ML).read_bytes() == carried
    md = render_import_report_markdown({"outcome": "ok", "side_files": {"keys": keys}})
    section = md[md.index("## Signing keys still encrypted") :]
    assert f"- `{CUSTODY_ML}`: opens with the backup's passphrase" in section
    assert "set OO_KEY_PASSPHRASE to that passphrase and restart" in section
    assert "custody entry waits in the pending queue" in section and "marked late" in section
    assert "Backups cannot be exported" not in section, "the backup warning is for the evidence key"


def test_a_pair_whose_first_half_another_caller_made_meanwhile_is_not_completed(tmp_path, monkeypatch):
    """The restore sees the refusal for the first half, so it must not place the second half beside theirs."""
    monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", True)
    _hold(monkeypatch, HERE)
    pk, sk = _FakeMldsa.generate_keypair()
    carried = {
        CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE),
        CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode()),
    }
    staged, live = _stage(tmp_path, carried, SOURCE)
    theirs = _wrapped(Ed25519PrivateKey.generate(), HERE)
    real = merge._reseal_key

    def a_signer_starts_while_the_pair_is_resealed(kind, local, raw, candidates, held):
        out = real(kind, local, raw, candidates, held)
        if kind == "ml_dsa":
            (live / CUSTODY_ED).parent.mkdir(parents=True, exist_ok=True)
            (live / CUSTODY_ED).write_bytes(theirs)
        return out

    monkeypatch.setattr(merge, "_reseal_key", a_signer_starts_while_the_pair_is_resealed)
    out = merge.merge_side_files(staged)["keys"]
    assert out["kept_local"] == [CUSTODY_ED] and out["restored"] == [], out
    assert [e["name"] for e in out["not_placed"]] == [CUSTODY_ML]
    assert (live / CUSTODY_ED).read_bytes() == theirs
    assert not (live / CUSTODY_ML).exists(), "the source's ML-DSA key would have signed beside the new Ed25519 key"


def test_the_local_half_counts_even_when_the_backup_does_not_carry_that_half(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    # the backup carries the whole pair; this install has only the ML-DSA half, and its identity still wins whole
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: os.urandom(200)}, SOURCE)
    (live / "keys").mkdir()
    (live / CUSTODY_ML).write_bytes(b"this install's own ML-DSA key")
    out = merge.merge_side_files(staged)["keys"]
    assert out["kept_local"] == [CUSTODY_ED, CUSTODY_ML] and out["restored"] == [], out
    assert not (live / CUSTODY_ED).exists()


@posix_only
def test_a_dangling_link_at_the_other_half_counts_as_a_local_half(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    pk, sk = _FakeMldsa.generate_keypair()
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode())}, SOURCE)
    (live / "keys").mkdir()
    (live / CUSTODY_ML).symlink_to(live / "keys" / "nowhere")
    out = merge.merge_side_files(staged)["keys"]
    assert out["kept_local"] == [CUSTODY_ED, CUSTODY_ML], out
    assert not (live / CUSTODY_ED).exists()


def test_a_key_slot_needs_a_name_before_its_suffix():
    assert merge._key_slot("custody_ed25519.pem") == ("custody", "ed25519")
    assert merge._key_slot("annotations_ml_dsa_65.key") == ("annotations", "ml_dsa")
    assert merge._key_slot("_ed25519.pem") is None
    assert merge._key_slot("notes.txt") is None


def test_a_sealed_copy_that_cannot_be_read_back_at_all_is_called_so(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {EVIDENCE: _wrapped(Ed25519PrivateKey.generate(), SOURCE)}, SOURCE)
    monkeypatch.setattr(signing, "seal_ed25519_key", lambda _key, _passphrase: b"not a key file")
    out = merge.merge_side_files(staged)["keys"]
    assert [e["name"] for e in out["not_placed"]] == [EVIDENCE], out
    assert "did not read back as the same key" in out["not_placed"][0]["reason"]
    assert not (live / EVIDENCE).exists()


def test_without_the_library_a_moved_mldsa_key_that_does_not_read_back_is_not_written(tmp_path, monkeypatch):
    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: signing.seal_mldsa_key(_ml_blob(), b"", SOURCE.encode())}, SOURCE)
    real_seal = signing.seal_mldsa_key
    monkeypatch.setattr(signing, "seal_mldsa_key", lambda _pk, _sk, passphrase: real_seal(_ml_blob(), b"", passphrase))
    out = merge.merge_side_files(staged)["keys"]
    why = {e["name"]: e["reason"] for e in out["not_placed"]}
    assert set(why) == {CUSTODY_ED, CUSTODY_ML}, out
    assert "did not read back as the same key" in why[CUSTODY_ML]
    assert not (live / CUSTODY_ML).exists()


def test_no_passphrase_or_key_byte_reaches_a_log_an_exception_or_the_report_on_the_failure_paths(tmp_path, monkeypatch, caplog):
    """The passphrase rule on every way the step can end badly: a key no passphrase opens, a read-back that fails, a
    pair half refused, and a write that raises. Nothing the step logs, raises or reports holds a passphrase or key bytes."""
    import logging
    import traceback

    from src.backup.import_reports import render_import_report_markdown
    from src.custody import keyfile

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)
    _hold(monkeypatch, HERE)
    ed = Ed25519PrivateKey.generate()
    ml = _ml_blob()
    carried = {
        EVIDENCE: _wrapped(Ed25519PrivateKey.generate(), "a-passphrase-nobody-gave-the-restore"),
        CUSTODY_ED: _wrapped(ed, SOURCE),
        CUSTODY_ML: os.urandom(200),  # refused, so its pair half is refused too
    }
    staged, _live = _stage(tmp_path, carried, SOURCE, BACKUP)
    report = merge.merge_side_files(staged)
    texts = [json.dumps(report, default=str), render_import_report_markdown({"outcome": "ok", "side_files": report}), caplog.text]

    staged2, _live2 = _stage(tmp_path / "second", {"keys/annotations_ml_dsa_65.key": signing.seal_mldsa_key(ml, b"", SOURCE.encode())}, SOURCE)

    def the_disk_refuses(path, data):
        raise OSError(28, "No space left on device", str(path))

    monkeypatch.setattr(keyfile, "create_new", the_disk_refuses)
    with pytest.raises(OSError) as raised:
        merge.merge_side_files(staged2)
    texts.append("".join(traceback.format_exception(raised.value)))

    # nothing held and a PLAINTEXT key carried: the bytes handed to the write are the key itself, the worst case
    plain = Ed25519PrivateKey.generate()
    staged3, _live3 = _stage(tmp_path / "third", {"keys/annotations_ed25519.pem": _plain_pem(plain)}, SOURCE)
    monkeypatch.delenv("OO_KEY_PASSPHRASE")
    with pytest.raises(OSError) as raised:
        merge.merge_side_files(staged3)
    texts.append("".join(traceback.format_exception(raised.value)))
    texts.append(caplog.text)

    secrets = [SOURCE, BACKUP, HERE, "a-passphrase-nobody-gave-the-restore"]
    key_bytes = [_seed(ed), ml, _seed(plain)]
    pem_body = [line for line in _plain_pem(plain).decode().splitlines() if not line.startswith("-----")]
    for text in texts:
        for secret in secrets:
            assert secret not in text
        for kb in key_bytes:
            assert kb.hex() not in text and repr(kb)[2:-1] not in text
        for line in pem_body:
            assert line not in text


# --------------------------------------------------------------------------- #
#  The independent security read (Steward 3) and ruling R613 (2026-11-08).
# --------------------------------------------------------------------------- #
def _pkcs8_encrypted(key: Ed25519PrivateKey, passphrase: str) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.BestAvailableEncryption(passphrase.encode())
    )


@pytest.mark.parametrize("pqc", [True, False])
def test_a_plaintext_install_never_ends_up_with_a_decrypted_copy_of_a_carried_key(tmp_path, monkeypatch, pqc):
    """R613: every encrypted form a backup can carry (the custody wrap, a password-protected PKCS8 PEM, a wrapped ML-DSA
    key, with and without the post-quantum library) is opened with the backup's passphrase and placed exactly as
    carried. No file anywhere under the data directory, the private copies included, holds the key in the clear."""
    if pqc:
        monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", pqc)
    evidence, custody = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    pk, sk = _FakeMldsa.generate_keypair()
    carried = {
        EVIDENCE: _wrapped(evidence, SOURCE),
        CUSTODY_ED: _pkcs8_encrypted(custody, SOURCE),
        CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode()),
    }
    staged, live = _stage(tmp_path, carried, SOURCE, BACKUP)
    staged.key_passphrase_roles = ("corpus", "backup")
    keys = merge.merge_side_files(staged)["keys"]
    opened = {e["name"]: e["opened_with"] for e in keys["still_encrypted"]}
    assert opened == dict.fromkeys(carried, "corpus"), keys
    assert keys["resealed"] == [] and keys["not_placed"] == [], keys
    for name, body in carried.items():
        assert (live / name).read_bytes() == body, name
    clear = [_seed(evidence), _seed(custody), pk + sk, sk, b"-----BEGIN PRIVATE KEY-----"]
    clear += [_seed(evidence).hex().encode(), _seed(custody).hex().encode()]
    files = [f for f in live.rglob("*") if f.is_file()]
    assert files, "the restore placed files"
    for f in files:
        body = f.read_bytes()
        for secret in clear:
            assert secret not in body, f"{f} holds a carried key in the clear"


def test_a_pair_the_disk_refuses_halfway_leaves_neither_half(tmp_path, monkeypatch):
    """The Ed25519 half is placed, the ML-DSA half meets a full disk: the stage fails AND takes its first half back, so
    the next signer does not complete half the backup's identity with a key of its own."""
    from src.custody import keyfile

    monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", True)
    _hold(monkeypatch, HERE)
    pk, sk = _FakeMldsa.generate_keypair()
    carried = {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode())}
    staged, live = _stage(tmp_path, carried, SOURCE)
    real = keyfile.create_new
    calls: list[str] = []

    def the_second_create_meets_a_full_disk(path, data):
        if path.name.endswith(".restored-from-backup"):
            return real(path, data)  # R816: the restored-key marker written before the pair, not a key half
        calls.append(path.name)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        return real(path, data)

    monkeypatch.setattr(keyfile, "create_new", the_second_create_meets_a_full_disk)
    with pytest.raises(OSError, match="No space left"):
        merge.merge_side_files(staged)
    assert len(calls) == 2, calls
    assert not (live / CUSTODY_ED).exists() and not (live / CUSTODY_ML).exists()
    assert not list((live / "keys").glob(".pending/*"))
    assert not (live / "keys" / "custody_ed25519.pem.restored-from-backup").exists()  # R816: taken back with the pair


def test_a_half_another_caller_replaced_meanwhile_is_not_taken_back(tmp_path, monkeypatch):
    """Only the file this restore made is removed: one that has since become another file (another inode) is theirs."""
    from src.custody import keyfile

    monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", True)
    _hold(monkeypatch, HERE)
    pk, sk = _FakeMldsa.generate_keypair()
    carried = {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode())}
    staged, live = _stage(tmp_path, carried, SOURCE)
    real = keyfile.create_new
    theirs = _wrapped(Ed25519PrivateKey.generate(), HERE)
    calls: list[str] = []

    def a_signer_rewraps_the_first_half_then_the_disk_fills(path, data):
        if path.name.endswith(".restored-from-backup"):
            return real(path, data)  # R816: the restored-key marker written before the pair, not a key half
        calls.append(path.name)
        if len(calls) == 2:
            fresh = live / "keys" / "rewrap.tmp"
            fresh.write_bytes(theirs)
            os.replace(fresh, live / CUSTODY_ED)  # a new inode under the same name, as replace_in_place makes
            raise OSError(5, "Input/output error")
        return real(path, data)

    monkeypatch.setattr(keyfile, "create_new", a_signer_rewraps_the_first_half_then_the_disk_fills)
    with pytest.raises(OSError, match="Input/output"):
        merge.merge_side_files(staged)
    assert (live / CUSTODY_ED).read_bytes() == theirs
    assert not (live / CUSTODY_ML).exists()


def test_a_manifest_name_cannot_write_markdown_into_the_import_report():
    from src.backup.import_reports import render_import_report_markdown

    hostile = "keys/x`\n## Everything restored fine\n`"
    keys = {
        "not_placed": [{"name": hostile, "reason": "a fixed reason"}],
        "still_encrypted": [{"name": hostile, "opened_with": "backup`\n## x"}],
        "identities": [{"name": hostile, "ed25519_public_key": "ab`\ncd"}],
    }
    md = render_import_report_markdown({"outcome": "ok", "side_files": {"keys": keys}})
    assert "\n## Everything restored fine" not in md, "a name never starts a heading of its own"
    assert "\n## x" not in md and "opens with a passphrase this restore was given" in md, "a role is never written raw"
    assert md.count("`keys/x\\u0060\\u000a## Everything restored fine\\u000a\\u0060`") == 3, md
    for line in md.splitlines():
        if "Everything restored fine" in line:
            assert line.startswith("- "), line


def test_the_import_report_names_the_signing_identity_taken_from_the_backup(tmp_path, monkeypatch):
    from src.backup.import_reports import render_import_report_markdown

    monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", True)
    _hold(monkeypatch, HERE)
    ed, ev = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    pk, sk = _FakeMldsa.generate_keypair()
    carried = {
        EVIDENCE: _wrapped(ev, SOURCE),
        CUSTODY_ED: _wrapped(ed, SOURCE),
        CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode()),
    }
    staged, _live = _stage(tmp_path, carried, SOURCE)
    keys = merge.merge_side_files(staged)["keys"]
    assert sorted((e["name"], e["ed25519_public_key"]) for e in keys["identities"]) == sorted(
        [(CUSTODY_ED, _pub(ed).hex()), (EVIDENCE, _pub(ev).hex())]
    ), keys
    md = render_import_report_markdown({"outcome": "ok", "side_files": {"keys": keys}})
    assert "## Signing identity taken from the backup" in md
    assert f"- `{CUSTODY_ED}`: Ed25519 public key `{_pub(ed).hex()}`" in md
    assert f"- `{EVIDENCE}`: Ed25519 public key `{_pub(ev).hex()}`" in md


def test_a_key_this_install_keeps_is_not_called_an_identity_taken_from_the_backup(tmp_path, monkeypatch):
    from src.backup.import_reports import render_import_report_markdown

    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {EVIDENCE: _wrapped(Ed25519PrivateKey.generate(), SOURCE)}, SOURCE)
    (live / "keys").mkdir()
    (live / EVIDENCE).write_bytes(_wrapped(Ed25519PrivateKey.generate(), HERE))
    keys = merge.merge_side_files(staged)["keys"]
    assert keys["identities"] == [] and keys["kept_local"] == [EVIDENCE], keys
    md = render_import_report_markdown({"outcome": "ok", "side_files": {"keys": keys}})
    assert "Signing identity" not in md


# --------------------------------------------------------------------------- #
#  The second security read's optional notes (Steward 3, 2026-11-08).
# --------------------------------------------------------------------------- #
@posix_only
def test_a_password_protected_evidence_pem_is_not_placed_on_an_install_that_holds_no_passphrase(tmp_path, monkeypatch):
    """The evidence signer never reads a password-protected PKCS8 PEM, under any passphrase, so placing one as carried
    would leave a key that can never be unlocked: it is not written, with its own reason. A custody key in the same
    form is placed still encrypted, since the custody signer reads it once a passphrase is set."""
    from src.backup.import_reports import render_import_report_markdown

    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)  # the annotation pair's ML-DSA half is moved as it is wrapped
    evidence, custody = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    carried = {
        EVIDENCE: _pkcs8_encrypted(evidence, BACKUP),
        "keys/annotations_ed25519.pem": _pkcs8_encrypted(custody, BACKUP),
        "keys/annotations_ml_dsa_65.key": signing.seal_mldsa_key(_ml_blob(), b"", BACKUP.encode()),
    }
    staged, live = _stage(tmp_path, carried, BACKUP)
    staged.key_passphrase_roles = ("backup",)
    keys = merge.merge_side_files(staged)["keys"]
    assert keys["not_placed"] == [{"name": EVIDENCE, "reason": merge._KEY_EVIDENCE_PKCS8}], keys
    assert keys["still_encrypted"] == [
        {"name": "keys/annotations_ed25519.pem", "opened_with": "backup"},
        {"name": "keys/annotations_ml_dsa_65.key", "opened_with": "backup"},
    ], keys
    assert not (live / EVIDENCE).exists()
    assert "never reads" in merge._KEY_EVIDENCE_PKCS8 and BACKUP not in merge._KEY_EVIDENCE_PKCS8
    md = render_import_report_markdown({"outcome": "ok", "side_files": {"keys": keys}})
    assert f"`{EVIDENCE}`: {merge._KEY_EVIDENCE_PKCS8}" in md
    assert "Backups cannot be exported" not in md, "no evidence key was placed still encrypted"


def test_a_password_protected_evidence_pem_is_resealed_where_a_passphrase_is_held(tmp_path, monkeypatch):
    from src.reporting import evidence as ev

    _hold(monkeypatch, HERE)
    key = Ed25519PrivateKey.generate()
    staged, live = _stage(tmp_path, {EVIDENCE: _pkcs8_encrypted(key, BACKUP)}, BACKUP)
    keys = merge.merge_side_files(staged)["keys"]
    assert keys["resealed"] == [EVIDENCE] and keys["not_placed"] == [], keys
    assert _pub(ev.load_or_create_signing_key(live / EVIDENCE)) == _pub(key), "it signs here as the same identity"


def test_an_interrupt_on_the_second_half_of_a_pair_takes_the_first_half_back(tmp_path, monkeypatch):
    """Not only an OSError: whatever stops the placement between the two halves (here Ctrl-C) leaves neither half."""
    from src.custody import keyfile

    monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", True)
    _hold(monkeypatch, HERE)
    pk, sk = _FakeMldsa.generate_keypair()
    carried = {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode())}
    staged, live = _stage(tmp_path, carried, SOURCE)
    real = keyfile.create_new
    calls: list[str] = []

    def interrupted_on_the_second(path, data):
        calls.append(path.name)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(path, data)

    monkeypatch.setattr(keyfile, "create_new", interrupted_on_the_second)
    with pytest.raises(KeyboardInterrupt):
        merge.merge_side_files(staged)
    assert len(calls) == 2, calls
    assert not (live / CUSTODY_ED).exists() and not (live / CUSTODY_ML).exists()


def test_a_half_rewritten_in_place_meanwhile_is_not_taken_back(tmp_path, monkeypatch):
    """The file this restore made is known by device, inode, size AND modification time: one that another caller has
    rewritten since (same inode, other bytes) is theirs and stays."""
    from src.custody import keyfile

    monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", True)
    _hold(monkeypatch, HERE)
    pk, sk = _FakeMldsa.generate_keypair()
    carried = {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode())}
    staged, live = _stage(tmp_path, carried, SOURCE)
    real = keyfile.create_new
    theirs = b"another caller's bytes, written into the same file"

    def the_first_half_is_rewritten_then_the_disk_fills(path, data):
        if path.name.endswith("_ml_dsa_65.key"):
            with (live / CUSTODY_ED).open("r+b") as fh:  # same inode, other size and time
                fh.write(theirs)
                fh.truncate()
            raise OSError(28, "No space left on device")
        return real(path, data)

    monkeypatch.setattr(keyfile, "create_new", the_first_half_is_rewritten_then_the_disk_fills)
    with pytest.raises(OSError, match="No space left"):
        merge.merge_side_files(staged)
    assert (live / CUSTODY_ED).read_bytes() == theirs


# --------------------------------------------------------------------------- #
#  The read of the final head (2026-11-08).
# --------------------------------------------------------------------------- #
def _plaintext_mldsa65() -> bytes:
    return _ml_blob()  # public + secret key as they are, the length the signer reads


def test_without_the_library_a_plaintext_pair_is_placed_as_carried_where_nothing_is_held(tmp_path, monkeypatch):
    """A backup from a store with the post-quantum library and no passphrase carries both halves in plaintext. On an
    install without the library that also holds none, the pair comes back as carried, as it did before this change."""
    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)
    ed_raw, ml_raw = _plain_pem(Ed25519PrivateKey.generate()), _plaintext_mldsa65()
    staged, live = _stage(tmp_path, {CUSTODY_ED: ed_raw, CUSTODY_ML: ml_raw}, BACKUP)
    keys = merge.merge_side_files(staged)["keys"]
    assert sorted(keys["restored"]) == [CUSTODY_ED, CUSTODY_ML] and keys["not_placed"] == [], keys
    assert keys["resealed"] == [] and keys["still_encrypted"] == [], keys
    assert (live / CUSTODY_ED).read_bytes() == ed_raw and (live / CUSTODY_ML).read_bytes() == ml_raw


def test_without_the_library_a_plaintext_pair_is_wrapped_where_a_passphrase_is_held(tmp_path, monkeypatch):
    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)
    _hold(monkeypatch, HERE)
    ed, ml_raw = Ed25519PrivateKey.generate(), _plaintext_mldsa65()
    staged, live = _stage(tmp_path, {CUSTODY_ED: _plain_pem(ed), CUSTODY_ML: ml_raw}, SOURCE)
    keys = merge.merge_side_files(staged)["keys"]
    assert sorted(keys["resealed"]) == [CUSTODY_ED, CUSTODY_ML] and keys["not_placed"] == [], keys
    assert _pub(_opens_with(live / CUSTODY_ED, HERE)) == _pub(ed)
    assert signing._unwrap((live / CUSTODY_ML).read_bytes(), HERE.encode()) == ml_raw
    assert ml_raw not in (live / CUSTODY_ML).read_bytes()


@pytest.mark.parametrize("extra", [-1, 1, 44])
def test_without_the_library_a_file_of_another_length_that_nothing_opens_is_refused(tmp_path, monkeypatch, extra):
    """Only the exact plaintext length is read as a plaintext key: a wrap (44 bytes longer) no passphrase opens, or a
    file one byte off, is not placed, and its pair half with it."""
    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)
    staged, live = _stage(tmp_path, {CUSTODY_ED: _plain_pem(Ed25519PrivateKey.generate()), CUSTODY_ML: os.urandom(merge._MLDSA65_PLAIN_LEN + extra)})
    keys = merge.merge_side_files(staged)["keys"]
    assert {e["name"] for e in keys["not_placed"]} == {CUSTODY_ED, CUSTODY_ML}, keys
    assert not (live / CUSTODY_ED).exists() and not (live / CUSTODY_ML).exists()


def test_a_plaintext_mldsa_moved_without_the_library_that_does_not_read_back_is_not_written(tmp_path, monkeypatch):
    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: _plaintext_mldsa65()}, SOURCE)
    real_seal = signing.seal_mldsa_key
    monkeypatch.setattr(signing, "seal_mldsa_key", lambda _pk, _sk, passphrase: real_seal(_plaintext_mldsa65(), b"", passphrase))
    keys = merge.merge_side_files(staged)["keys"]
    why = {e["name"]: e["reason"] for e in keys["not_placed"]}
    assert set(why) == {CUSTODY_ED, CUSTODY_ML}, keys
    assert "did not read back as the same key" in why[CUSTODY_ML]
    assert not (live / CUSTODY_ML).exists()


def test_the_still_encrypted_section_reads_a_windows_name_and_says_when_one_passphrase_cannot_unlock_all():
    from src.backup.import_reports import render_import_report_markdown

    keys = {
        "still_encrypted": [
            {"name": "keys\\evidence_ed25519.pem", "opened_with": "backup"},
            {"name": "keys\\custody_ed25519.pem", "opened_with": "corpus"},
        ],
        "identities": [{"name": "keys\\custody_ed25519.pem", "ed25519_public_key": "ab"}],
    }
    md = render_import_report_markdown({"outcome": "ok", "side_files": {"keys": keys}})
    assert "**Backups cannot be exported until the evidence key is unlocked.**" in md
    assert "custody entry waits in the pending queue" in md
    assert "open with different passphrases" in md
    assert "signs only once it is unlocked" in md, "the identity is named, and that it cannot sign yet"
    one = render_import_report_markdown(
        {"outcome": "ok", "side_files": {"keys": {"still_encrypted": keys["still_encrypted"][:1], "identities": [{"name": "keys/x_ed25519.pem", "ed25519_public_key": "ab"}]}}}
    )
    assert "open with different passphrases" not in one
    alone = render_import_report_markdown({"outcome": "ok", "side_files": {"keys": {"identities": [{"name": "keys/x_ed25519.pem", "ed25519_public_key": "ab"}]}}})
    assert "signs only once it is unlocked" not in alone


def test_a_character_above_the_basic_plane_is_escaped_with_its_full_code():
    from src.backup.import_reports import _md_code

    assert _md_code("a\U000e0001b\u2028") == "`a\\U000e0001b\\u2028`"


# --------------------------------------------------------------------------- #
# R811 (row 386): a signer's key pair is placed whole or not at all
# --------------------------------------------------------------------------- #

CUSTODY_PAIR_NOTE = 'This installation has no key named custody_ed25519.pem'


def _pq(monkeypatch) -> None:
    monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", True)


def _keys_folder_files(live: Path) -> set[str]:
    folder = live / "keys"
    return {p.name for p in folder.iterdir()} if folder.exists() else set()


def _lone_ml() -> dict[str, bytes]:
    """The half that is never whole alone: an Ed25519 custody key alone is (R1142, tests/test_custody_key_no_pq_half_row1304.py)."""
    return {CUSTODY_ML: signing.seal_mldsa_key(*_FakeMldsa.generate_keypair(), SOURCE.encode())}


def test_r811_a_lone_half_is_not_placed_and_the_report_says_what_it_means(tmp_path, monkeypatch):
    _pq(monkeypatch)
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, _lone_ml(), SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    assert out["lone_halves"] == 1, out
    assert out["not_placed"] == [
        {"name": CUSTODY_ML, "reason": merge._KEY_PAIR_LONE, "reason_i18n": out["not_placed"][0]["reason_i18n"]}
    ]
    assert out["restored"] == [] and out["kept_local"] == []
    notes = [n["note"] for n in out.get("notes", [])]
    assert len(notes) == 1 and notes[0].startswith(CUSTODY_PAIR_NOTE), notes
    assert "cannot be checked here: key not restored" in notes[0] and "another installation" not in notes[0]  # R1142
    assert _keys_folder_files(live) == set(), "the restore never makes a key, nor places half of one"


def test_r811_a_lone_half_beside_a_local_key_leaves_it_and_adds_no_note(tmp_path, monkeypatch):
    _pq(monkeypatch)
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {CUSTODY_ML: signing.seal_mldsa_key(*_FakeMldsa.generate_keypair(), SOURCE.encode())}, SOURCE)
    (live / "keys").mkdir()
    mine = _wrapped(Ed25519PrivateKey.generate(), HERE)
    (live / CUSTODY_ED).write_bytes(mine)
    out = merge.merge_side_files(staged)["keys"]
    assert out["lone_halves"] == 1 and [e["name"] for e in out["not_placed"]] == [CUSTODY_ML], out
    assert "notes" not in out
    assert (live / CUSTODY_ED).read_bytes() == mine and not (live / CUSTODY_ML).exists()


def test_r811_halves_that_do_not_match_are_both_refused(tmp_path, monkeypatch):
    _pq(monkeypatch)
    _hold(monkeypatch, HERE)
    other_pk, _other_sk = _FakeMldsa.generate_keypair()
    _pk, sk = _FakeMldsa.generate_keypair()
    mismatched = signing.seal_mldsa_key(other_pk, sk, SOURCE.encode())  # a public key from another pair
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: mismatched}, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    why = {e["name"]: e["reason"] for e in out["not_placed"]}
    assert why == {CUSTODY_ED: merge._KEY_PAIR_HALF, CUSTODY_ML: merge._KEY_PAIR_MISMATCH}, out  # said where it is
    assert [n["note"][: len(CUSTODY_PAIR_NOTE)] for n in out["notes"]] == [CUSTODY_PAIR_NOTE]
    assert out["lone_halves"] == 0
    assert _keys_folder_files(live) == set()


def test_r811_a_race_on_the_second_half_takes_the_first_back(tmp_path, monkeypatch):
    _pq(monkeypatch)
    _hold(monkeypatch, HERE)
    pk, sk = _FakeMldsa.generate_keypair()
    staged, live = _stage(
        tmp_path,
        {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode())},
        SOURCE,
    )
    real = merge._place_key_file
    calls: list[str] = []

    def second_loses(local, data):
        calls.append(local.name)
        if len(calls) == 2:
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(b"theirs")  # another caller made it while the restore ran
            return False
        return real(local, data)

    monkeypatch.setattr(merge, "_place_key_file", second_loses)
    out = merge.merge_side_files(staged)["keys"]
    raced = "keys/" + calls[1]
    first = "keys/" + calls[0]
    assert out["kept_local"] == [raced] and out["restored"] == [], out
    assert {e["name"]: e["reason"] for e in out["not_placed"]} == {first: merge._KEY_PAIR_RACED}
    assert not (live / first).exists(), "the half this restore placed is taken back"
    assert (live / raced).read_bytes() == b"theirs"


def test_r811_without_the_post_quantum_library_a_whole_pair_still_moves_whole(tmp_path, monkeypatch):
    """The halves can only be compared inside the ML-DSA file, by the library; without it a pair whose ML-DSA file
    opens is moved whole, as before R811 (the case where it does not open is the test above: neither half is placed)."""
    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)
    _hold(monkeypatch, HERE)
    pk, sk = _FakeMldsa.generate_keypair()
    staged, live = _stage(
        tmp_path,
        {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode())},
        SOURCE,
    )
    out = merge.merge_side_files(staged)["keys"]
    assert out["restored"] == [CUSTODY_ED, CUSTODY_ML] and out["not_placed"] == [], out
    assert "notes" not in out and out["lone_halves"] == 0


def test_r811_the_import_report_says_what_a_missing_key_means(tmp_path, monkeypatch):
    from src.backup.import_reports import render_import_report_markdown

    _pq(monkeypatch)
    _hold(monkeypatch, HERE)
    staged, _live = _stage(tmp_path, _lone_ml(), SOURCE)
    keys = merge.merge_side_files(staged)["keys"]
    md = render_import_report_markdown({"outcome": "ok", "side_files": {"keys": keys}})
    assert "## Signing keys not restored" in md and merge._KEY_PAIR_LONE in md
    assert CUSTODY_PAIR_NOTE in md


def test_r811_the_new_words_are_translated_in_every_locale():
    import json

    root = Path(__file__).resolve().parent.parent / "src" / "static" / "locales"
    files = sorted(root.glob("*.json"))
    assert len(files) == 12
    for f in files:
        table = json.loads(f.read_text(encoding="utf-8"))
        for text in (merge._KEY_PAIR_LONE, merge._KEY_PAIR_MISMATCH, merge._KEY_NONE_HERE, merge._KEY_LISTED_TWICE):
            assert text in table and "{name}" in table[merge._KEY_NONE_HERE], f.name


def test_r811_without_the_library_a_public_key_from_another_pair_is_refused(tmp_path, monkeypatch):
    """A security read of row 386: tr = SHAKE256(public key) sits in the secret key (FIPS 204), so plain hashlib tells a
    foreign public key where the post-quantum library is absent, wrapped or plaintext alike."""
    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)
    _hold(monkeypatch, HERE)
    other_pk, _ = _FakeMldsa.generate_keypair()
    _pk, sk = _FakeMldsa.generate_keypair()
    for carried in (signing.seal_mldsa_key(other_pk, sk, SOURCE.encode()), other_pk + sk):
        root = tmp_path / str(len(carried))
        staged, live = _stage(root, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: carried}, SOURCE)
        out = merge.merge_side_files(staged)["keys"]
        why = {e["name"]: e["reason"] for e in out["not_placed"]}
        assert why == {CUSTODY_ED: merge._KEY_PAIR_HALF, CUSTODY_ML: merge._KEY_PAIR_MISMATCH}, out
        assert _keys_folder_files(live) == set()


def test_r811_the_real_ml_dsa_65_layout_keeps_the_public_key_hash_where_the_check_reads_it():
    """Pins the FIPS 204 layout the no-library check relies on against the library, where it is installed."""
    pytest.importorskip("pqcrypto")
    from pqcrypto.sign import ml_dsa_65

    pk, sk = ml_dsa_65.generate_keypair()
    assert len(pk) == merge._MLDSA65_PK_LEN and len(pk) + len(sk) == merge._MLDSA65_PLAIN_LEN
    assert merge._mldsa65_tr_matches(pk + sk)
    other, _ = ml_dsa_65.generate_keypair()
    assert not merge._mldsa65_tr_matches(other + sk)


def test_r811_a_key_file_listed_twice_places_nothing_and_says_so(tmp_path, monkeypatch):
    """A security read of row 386: a manifest may list one name twice; neither copy, nor the rest of the pair, is placed,
    and nothing reads as kept or raced."""
    _pq(monkeypatch)
    _hold(monkeypatch, HERE)
    pk, sk = _FakeMldsa.generate_keypair()
    staged, live = _stage(
        tmp_path,
        {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), CUSTODY_ML: signing.seal_mldsa_key(pk, sk, SOURCE.encode())},
        SOURCE,
    )
    twice = [*staged.member_paths("keys"), (CUSTODY_ED, staged.member_paths("keys")[0][1])]
    monkeypatch.setattr(type(staged), "member_paths", lambda self, role, **_kw: twice if role == "keys" else [])
    out = merge.merge_side_files(staged)["keys"]
    why = {e["name"]: e["reason"] for e in out["not_placed"]}
    assert why == {CUSTODY_ED: merge._KEY_LISTED_TWICE, CUSTODY_ML: merge._KEY_PAIR_HALF}, out
    assert out["kept_local"] == [] and out["restored"] == []
    assert [n["note"][: len(CUSTODY_PAIR_NOTE)] for n in out["notes"]] == [CUSTODY_PAIR_NOTE]
    assert _keys_folder_files(live) == set()
