"""Row 602 (R895): the encrypted path writes the main database's page 1 only through a descriptor that is the very file the verdict
judged (main_pin). A plaintext SQLite file renamed over the store between the verdict and that write is never given only its first
page under an "encrypted" report: the state is not established and the file at the name is overwritten in full."""

from __future__ import annotations

import os
import sqlite3

import pytest

from src.database import connect
from src.safety import crypto_erase


def _plaintext_store(path) -> None:
    c = sqlite3.connect(path)
    c.execute("create table t(x)")
    c.execute("insert into t values ('SECRET-PLAINTEXT-MARKER')")
    c.commit()
    c.close()


def test_overwrite_refuses_a_file_that_is_not_the_pinned_one(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"A" * 8192)
    b.write_bytes(b"B" * 8192)
    st = os.stat(b)
    with pytest.raises(crypto_erase._NotThePinned):
        crypto_erase._overwrite(a, keyed=True, head_bytes=4096, pin=(st.st_dev, st.st_ino))
    assert a.read_bytes() == b"A" * 8192, "a byte went into a file that was not the pinned one"
    own = os.stat(a)
    assert crypto_erase._overwrite(a, keyed=True, head_bytes=4096, pin=(own.st_dev, own.st_ino)) is True
    assert a.read_bytes()[:4096] != b"A" * 4096


@pytest.mark.skipif(os.name != "posix", reason="renames over the store's name while the erase runs, and reads the body back")
def test_a_plaintext_store_renamed_over_the_name_after_the_verdict_is_overwritten_in_full(tmp_path, monkeypatch):
    data = tmp_path / "d"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    main.write_bytes(os.urandom(8192))  # an encrypted-looking store, with the keyed evidence: the verdict is "encrypted"
    swap = tmp_path / "plain.db"
    _plaintext_store(swap)
    keep = os.open(swap, os.O_RDONLY)  # the swapped-in file's inode, read back after the erase
    monkeypatch.setattr(connect, "opened_with_key", lambda ident: True)
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    real_head = crypto_erase._head_at_verdict

    def head_then_rename(path, pin):
        kind = real_head(path, pin)
        os.replace(swap, main)  # between the verdict and the page-1 write
        return kind

    monkeypatch.setattr(crypto_erase, "_head_at_verdict", head_then_rename)
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
        body = os.pread(keep, 1 << 20, 0)
    finally:
        os.close(keep)
    assert report["corpus_encryption"] != "encrypted" and report["encrypted_corpus"] is not True, report["corpus_encryption"]
    assert b"SECRET-PLAINTEXT-MARKER" not in body, "the swapped-in plaintext body was left with only its first page destroyed"


def test_the_pinned_store_keeps_the_encrypted_path(tmp_path, monkeypatch):
    """The other side: nothing moved, the page-1 write is on the pinned file and the store is still said encrypted."""
    data = tmp_path / "d"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    main.write_bytes(os.urandom(8192))
    monkeypatch.setattr(connect, "opened_with_key", lambda ident: True)
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["corpus_encryption"] == "encrypted" and report["encrypted_corpus"] is True, report["corpus_encryption"]


@pytest.mark.skipif(os.name != "posix", reason="renames over the store's name while the erase runs, and reads the body back")
def test_a_plaintext_store_renamed_over_the_name_after_page_one_is_overwritten_in_full(tmp_path, monkeypatch):
    """Both security reads of row 602: the window between the pinned page-1 write (pass 1) and pass 3's head write, which the -wal's
    whole rewrite makes long. A plaintext file renamed in there is never given only its head, and the state is not established."""
    data = tmp_path / "d"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    main.write_bytes(os.urandom(8192))
    swap = tmp_path / "plain.db"
    _plaintext_store(swap)
    keep = os.open(swap, os.O_RDONLY)
    monkeypatch.setattr(connect, "opened_with_key", lambda ident: True)
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    real_logs = crypto_erase._corpus_logs

    def logs_then_rename(*a, **k):
        os.replace(swap, main)  # after pass 1's pinned write, before pass 3
        return real_logs(*a, **k)

    monkeypatch.setattr(crypto_erase, "_corpus_logs", logs_then_rename)
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
        body = os.pread(keep, 1 << 20, 0)
    finally:
        os.close(keep)
    assert report["corpus_encryption"] != "encrypted" and report["encrypted_corpus"] is not True, report["corpus_encryption"]
    assert b"SECRET-PLAINTEXT-MARKER" not in body, "the swapped-in plaintext body was left with only its first page destroyed"
    assert not main.exists()
