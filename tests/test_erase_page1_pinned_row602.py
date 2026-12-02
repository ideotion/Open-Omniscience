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


@pytest.mark.skipif(os.name != "posix", reason="the panic wipe keeps descriptors only on POSIX")
def test_the_panic_wipe_never_holds_a_file_renamed_in_for_a_late_head_write(tmp_path, monkeypatch):
    """Opus read of #2555: pass 3's hold opened the main database by name and kept it as a "head" entry; a plaintext file renamed in
    after pass 1 then had its first page randomised by the late rewrite. With the store outside the data folder, nothing else is
    meant to touch that file: it is left exactly as it was, never head-only written, and the state is not established."""
    data = tmp_path / "d"
    data.mkdir()
    elsewhere = tmp_path / "e"
    elsewhere.mkdir()
    main = elsewhere / crypto_erase._MAIN_DB
    main.write_bytes(os.urandom(8192))
    swap = tmp_path / "plain.db"
    _plaintext_store(swap)
    before = swap.read_bytes()
    keep = os.open(swap, os.O_RDONLY)
    monkeypatch.setattr(connect, "opened_with_key", lambda ident: True)
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    real_logs = crypto_erase._corpus_logs

    def logs_then_rename(*a, **k):
        os.replace(swap, main)  # after pass 1's pinned write, before pass 3's hold
        return real_logs(*a, **k)

    monkeypatch.setattr(crypto_erase, "_corpus_logs", logs_then_rename)
    generation = crypto_erase.new_hold_generation()
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data, hold_for_rescrub=True, hold_generation=generation,
                                                 settle=False)
        crypto_erase.rescrub_held(close=False, generation=generation)
        head = os.pread(keep, 4096, 0)
    finally:
        crypto_erase.rescrub_held(close=True, generation=generation)
        os.close(keep)
    assert report["corpus_encryption"] != "encrypted" and report["encrypted_corpus"] is not True, report["corpus_encryption"]
    assert head == before[:4096], "a file the verdict never judged had its first page written"


@pytest.mark.skipif(os.name != "posix", reason="renames over the store's name while the erase runs")
def test_the_name_is_unlinked_only_while_it_still_names_the_pinned_file(tmp_path, monkeypatch):
    """Opus read of #2555: after the pinned head write, the name was unlinked by name; a file renamed in between lost its name
    without being written, and the report still said encrypted. Now that file is neither unlinked nor counted, and _shred refuses."""
    a = tmp_path / "a"
    a.write_bytes(os.urandom(8192))
    st = os.stat(a)
    other = tmp_path / "other"
    _plaintext_store(other)
    real_overwrite = crypto_erase._overwrite

    def write_then_rename(*args, **kw):
        ok = real_overwrite(*args, **kw)
        os.replace(other, a)  # between the pinned write and the unlink
        return ok

    monkeypatch.setattr(crypto_erase, "_overwrite", write_then_rename)
    with pytest.raises(crypto_erase._NotThePinned):
        crypto_erase._shred(a, keyed=True, head_bytes=4096, pin=(st.st_dev, st.st_ino))
    assert a.exists() and a.read_bytes().startswith(b"SQLite format 3\x00"), "the renamed-in file lost its name unwritten"
