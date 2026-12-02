"""Row 600 (R892), lane I's red test, red on main 31fef68f9 (lane I, for row 598 / R892): keyed-read evidence (opened_with_key True, as the Windows probe can
answer when SOME process holds a same-identity plaintext file) plus a plaintext SQLite header must end in a full overwrite,
never "encrypted" with only page 1 destroyed. Measured: report corpus_encryption "encrypted", the body still holds the marker."""

from __future__ import annotations

import os
import sqlite3

import pytest

from src.database import connect
from src.safety import crypto_erase


@pytest.mark.skipif(os.name != "posix", reason="reads the unlinked body back through a kept descriptor")
def test_keyed_evidence_never_outvotes_a_plaintext_header(tmp_path, monkeypatch):
    data = tmp_path / "d"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    c = sqlite3.connect(main)
    c.execute("create table t(x)")
    c.execute("insert into t values ('SECRET-PLAINTEXT-MARKER')")
    c.commit()
    c.close()
    keep = os.open(main, os.O_RDONLY)  # the same inode after the unlink
    monkeypatch.setattr(connect, "opened_with_key", lambda ident: True)
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
        body = os.pread(keep, 1 << 20, 0)
    finally:
        os.close(keep)
    assert b"SECRET-PLAINTEXT-MARKER" not in body, "the plaintext body was left: keyed evidence outvoted the SQLite header"
    assert report["corpus_encryption"] != "encrypted", report["corpus_encryption"]


def test_on_every_platform_a_plaintext_header_at_the_verdict_is_never_encrypted(tmp_path, monkeypatch):
    """The Windows twin (lane I's security read of #2540): there the keyed answer is taken, the pool disposed and nothing pins the
    file until the verdict's lstat, so a plaintext file put in the same slot (FAT/exFAT) could match it. Standing in for that window:
    the keyed evidence says yes for whatever is at the pin, and the file there is a plaintext SQLite store. The report must not say
    encrypted, on Windows as on POSIX."""
    data = tmp_path / "d"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    c = sqlite3.connect(main)
    c.execute("create table t(x)")
    c.execute("insert into t values ('SECRET-PLAINTEXT-MARKER')")
    c.commit()
    c.close()
    monkeypatch.setattr(connect, "opened_with_key", lambda ident: True)
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["corpus_encryption"] != "encrypted" and report["encrypted_corpus"] is not True, report["corpus_encryption"]


def test_an_unreadable_head_at_the_verdict_is_never_encrypted(tmp_path, monkeypatch):
    """R891: evidence that cannot be confirmed is not established. A head the verdict cannot read takes the plaintext path."""
    data = tmp_path / "d"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    main.write_bytes(os.urandom(8192))
    monkeypatch.setattr(connect, "opened_with_key", lambda ident: True)
    monkeypatch.setattr(crypto_erase, "_head_at_verdict", lambda path, pin: None)
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["encrypted_corpus"] is not True


def test_an_encrypted_looking_head_with_keyed_evidence_keeps_the_encrypted_path(tmp_path, monkeypatch):
    """The other side: a head that is not SQLite's, with the keyed evidence, is still the encrypted path (salt page only)."""
    data = tmp_path / "d"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    main.write_bytes(os.urandom(8192))
    monkeypatch.setattr(connect, "opened_with_key", lambda ident: True)
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["encrypted_corpus"] is True


def test_the_panic_wipe_branch_asks_the_header_too(tmp_path, monkeypatch):
    """The branch that still asks opened_with_key at the verdict (the panic wipe: the erase does not close the pool, so it takes no
    evidence of its own beforehand, security read of row 600): a plaintext SQLite header there vetoes the keyed answer as well."""
    data = tmp_path / "d"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    c = sqlite3.connect(main)
    c.execute("create table t(x)")
    c.execute("insert into t values ('SECRET-PLAINTEXT-MARKER')")
    c.commit()
    c.close()
    asked: list[tuple] = []
    monkeypatch.setattr(connect, "opened_with_key", lambda ident: asked.append(ident) or True)
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    generation = crypto_erase.new_hold_generation()
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data, hold_for_rescrub=True, hold_generation=generation,
                                                 settle=False)
    finally:
        crypto_erase.rescrub_held(close=True, generation=generation)
    assert asked, "the panic branch no longer asks opened_with_key: this test no longer covers it"
    assert report["corpus_encryption"] != "encrypted" and report["encrypted_corpus"] is not True, report["corpus_encryption"]
