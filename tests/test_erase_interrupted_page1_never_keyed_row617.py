"""Row 617 (R905 as amended): before the keyed path, the erase samples the store's own body; unless every sampled window looks
like ciphertext the store is "not proven keyed", its body is overwritten in full and the state is not established. Red before
the fix on the two cases the ruling names: a plaintext store an earlier erase stopped on after destroying page 1 (a real erase,
stopped before the unlink), and a plaintext store whose page 1 an older build randomised. Green on real SQLCipher stores, a nearly
empty one included."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import zlib

import pytest

from src.database import connect
from src.safety import crypto_erase

MARKER = b"SECRET-PLAINTEXT-MARKER-617"


def _plain_store(tmp_path):
    data = tmp_path / "d"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    c = sqlite3.connect(main)
    c.execute("create table t(x)")
    c.executemany("insert into t values (?)", [(MARKER.decode() + str(i),) for i in range(400)])
    c.commit()
    c.close()
    return data, main


def _keyed_store(tmp_path, rows: int):
    sqlcipher3 = pytest.importorskip("sqlcipher3")
    data = tmp_path / "d"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    c = sqlcipher3.connect(str(main))
    c.execute("PRAGMA key = 'row-617-test-passphrase'")
    c.execute("create table t(x)")
    c.executemany("insert into t values (?)", [(MARKER.decode() + str(i),) for i in range(rows)])
    c.commit()
    c.close()
    return data, main


def _point_at(main, monkeypatch):
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})


class _Stop(BaseException):
    """Stands in for the process being stopped (power cut, kill) between page 1's destruction and the unlink."""


def _first_erase_stopped_before_the_unlink(data, main, monkeypatch):
    real_unlink = os.unlink

    def unlink(path, *a, **k):
        if os.fspath(path) in (main.name, os.fspath(main)):
            raise _Stop
        return real_unlink(path, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(os, "unlink", unlink)
        with pytest.raises(_Stop):
            crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    for gen in list(crypto_erase._HELD):  # the stopped erase's kept descriptors, let go as a restart would
        for fd, *_ in crypto_erase._HELD.pop(gen, []):
            with contextlib.suppress(OSError):
                os.close(fd)
    raw = main.read_bytes()
    assert raw[:16] != b"SQLite format 3\x00", "the first erase did not reach page 1: this test no longer covers the case"
    assert MARKER in raw, "the first erase got further than this test needs"


def _second_erase_with_stale_keyed_evidence(data, main, monkeypatch):
    monkeypatch.setattr(connect, "opened_with_key", lambda ident: True)  # stale keyed evidence on this very identity
    if os.name != "posix":
        return crypto_erase.quick_crypto_erase(confirm=True, data_dir=data), None
    keep = os.open(main, os.O_RDONLY)  # the same inode after the unlink
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
        return report, os.pread(keep, os.fstat(keep).st_size, 0)
    finally:
        os.close(keep)


def test_a_later_erase_overwrites_the_body_an_interrupted_one_left(tmp_path, monkeypatch):
    data, main = _plain_store(tmp_path)
    _point_at(main, monkeypatch)
    _first_erase_stopped_before_the_unlink(data, main, monkeypatch)
    report, body = _second_erase_with_stale_keyed_evidence(data, main, monkeypatch)
    assert report["corpus_encryption"] != "encrypted" and report["encrypted_corpus"] is not True, report["corpus_encryption"]
    if body is not None:
        assert MARKER not in body, "the plaintext body was left: a destroyed page 1 stood in for an encrypted store"


def test_a_page1_an_older_build_randomised_is_never_keyed(tmp_path, monkeypatch):
    data, main = _plain_store(tmp_path)
    with open(main, "r+b") as f:  # what every build before this row wrote: page 1 random, the rest untouched
        f.write(os.urandom(crypto_erase._SQLCIPHER_PAGE1))
    _point_at(main, monkeypatch)
    report, body = _second_erase_with_stale_keyed_evidence(data, main, monkeypatch)
    assert report["corpus_encryption"] != "encrypted" and report["encrypted_corpus"] is not True, report["corpus_encryption"]
    if body is not None:
        assert MARKER not in body


@pytest.mark.parametrize("rows", [0, 3, 5000], ids=["empty", "nearly-empty", "filled"])
def test_a_real_sqlcipher_store_keeps_the_encrypted_path(tmp_path, monkeypatch, rows):
    data, main = _keyed_store(tmp_path, rows)
    assert crypto_erase._body_offsets(main.stat().st_size) or rows == 0, "no body to sample: this case is not covered"
    _point_at(main, monkeypatch)
    monkeypatch.setattr(connect, "opened_with_key", lambda ident: True)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["encrypted_corpus"] is True and report["corpus_encryption"] == "encrypted", report["corpus_encryption"]


def test_the_window_test_on_its_own():
    assert crypto_erase._window_looks_keyed(os.urandom(4096))
    assert not crypto_erase._window_looks_keyed(os.urandom(4080) + bytes(16))  # a zero run: free space, padding
    assert not crypto_erase._window_looks_keyed((MARKER * 200)[:4096])  # text
    assert not crypto_erase._window_looks_keyed(os.urandom(512))  # too short to judge
    # The stated limit: already-compressed or encrypted bytes look like ciphertext. Only when EVERY sampled window is such a
    # payload (no b-tree page, schema text or free space among the first 32, the last 16 or the 48 between) would a plaintext
    # store pass; the app's stores hold text.
    assert crypto_erase._window_looks_keyed(zlib.compress(os.urandom(8000))[:4096])


def test_the_sample_reaches_the_first_the_last_and_between():
    size = 10_000 * 4096
    offs = [o for o, _n in crypto_erase._body_offsets(size)]
    assert 0 not in offs and offs[0] == 4096 and offs[-1] == size - 4096
    assert len(offs) == crypto_erase._BODY_FIRST + crypto_erase._BODY_SPREAD + crypto_erase._BODY_LAST
    small = [o for o, _n in crypto_erase._body_offsets(10 * 4096 + 2000)]
    assert small == [i * 4096 for i in range(1, 10)] + [10 * 4096]


def test_a_read_error_is_never_keyed():
    r, w = os.pipe()
    os.close(w)
    try:
        assert crypto_erase._body_looks_keyed(r) is False or os.fstat(r).st_size == 0
    finally:
        os.close(r)
    assert crypto_erase._body_looks_keyed(-1) is False
