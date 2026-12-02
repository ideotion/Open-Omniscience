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
from pathlib import Path

import pytest

from src.database import connect
from src.safety import crypto_erase
from tests.os_scope import scope_os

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
    real_path_unlink = Path.unlink

    def unlink(path, *a, **k):
        if os.fspath(path) in (main.name, os.fspath(main)):
            raise _Stop
        return real_unlink(path, *a, **k)

    def path_unlink(self, *a, **k):  # the erase's by-name route (no directory descriptor, as on Windows)
        if os.fspath(self) == os.fspath(main):
            raise _Stop
        return real_path_unlink(self, *a, **k)

    with monkeypatch.context() as m:
        scope_os(m, crypto_erase, unlink=unlink)  # R351: only the module under test sees it, never the test runner
        m.setattr(Path, "unlink", path_unlink)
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
    assert crypto_erase._body_offsets(main.stat().st_size), "no body to sample: this case is not covered"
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


def test_a_read_error_is_never_keyed(tmp_path, monkeypatch):
    p = tmp_path / "f"
    p.write_bytes(os.urandom(8 * 4096))
    with open(p, "rb") as f:
        assert crypto_erase._body_looks_keyed(f.fileno()) is True  # the control: the same file, read

        def boom(fd, n, off):
            raise OSError("read failed")

        monkeypatch.setattr(crypto_erase, "_read_at", boom)
        assert crypto_erase._body_looks_keyed(f.fileno()) is False
    assert crypto_erase._body_looks_keyed(-1) is False


def test_a_short_read_is_never_keyed(tmp_path, monkeypatch):
    p = tmp_path / "f"
    p.write_bytes(os.urandom(8 * 4096))
    real = crypto_erase._read_at
    monkeypatch.setattr(crypto_erase, "_read_at", lambda fd, n, off: real(fd, n, off)[:-1])
    with open(p, "rb") as f:
        assert crypto_erase._body_looks_keyed(f.fileno()) is False


def test_a_store_of_page1_alone_is_never_keyed(tmp_path, monkeypatch):
    """Plan's read: no window after page 1 never passes vacuously (its full overwrite costs nothing)."""
    data = tmp_path / "d"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    main.write_bytes(os.urandom(crypto_erase._SQLCIPHER_PAGE1))
    assert crypto_erase._body_offsets(main.stat().st_size) == []
    with open(main, "rb") as f:
        assert crypto_erase._body_looks_keyed(f.fileno()) is False
    _point_at(main, monkeypatch)
    monkeypatch.setattr(connect, "opened_with_key", lambda ident: True)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["encrypted_corpus"] is not True and report["corpus_encryption"] != "encrypted"


def _wal_store_with_holes(path, page_size: int):
    """Security read B's measured case: a live SQLCipher store in WAL mode, an index on random text, a reader holding a snapshot
    while more rows commit, then a PASSIVE checkpoint (what autocheckpoint runs): it skips the pages the reader still needs but
    writes higher ones, so the main file has zero-filled pages inside it until a full checkpoint."""
    sqlcipher3 = pytest.importorskip("sqlcipher3")
    c = sqlcipher3.connect(str(path))
    c.execute("PRAGMA key = 'row-617-test-passphrase'")
    c.execute(f"PRAGMA cipher_page_size = {page_size}")
    c.execute("PRAGMA journal_mode = WAL")
    c.execute("PRAGMA wal_autocheckpoint = 0")
    c.execute("create table t(x text)")
    c.execute("create index ix on t(x)")
    c.executemany("insert into t values (?)", [(os.urandom(24).hex(),) for _ in range(20000)])
    c.commit()
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    c.executemany("insert into t values (?)", [(os.urandom(24).hex(),) for _ in range(1000)])
    c.commit()
    r = sqlcipher3.connect(str(path))
    r.execute("PRAGMA key = 'row-617-test-passphrase'")
    r.execute(f"PRAGMA cipher_page_size = {page_size}")
    r.execute("begin")
    r.execute("select count(*) from t").fetchone()  # the snapshot an app pool reader holds
    c.executemany("insert into t values (?)", [(os.urandom(24).hex(),) for _ in range(1000)])
    c.commit()
    c.execute("PRAGMA wal_checkpoint(PASSIVE)")
    return c, r


@pytest.mark.parametrize("page_size", [4096, 16384, 65536])
def test_a_live_wal_store_with_checkpoint_holes_keeps_the_encrypted_path(tmp_path, page_size):
    """R905 as amended again: a window of zeros only is neutral and replaced by another draw. A live SQLCipher WAL store whose
    passive checkpoint a reader held back has zero-filled pages inside it (measured: up to 20 at 4096, 3 at 16384); it stays keyed in
    every trial, at every page size."""
    for trial in range(3):
        main = tmp_path / f"s{trial}.db"
        c, r = _wal_store_with_holes(main, page_size)
        try:
            raw = main.read_bytes()
            zero = [o for o, n in crypto_erase._body_offsets(len(raw)) if raw[o:o + n].count(0) == n]
            with open(main, "rb") as f:
                assert crypto_erase._body_looks_keyed(f.fileno()) is True, f"trial {trial}: {len(zero)} zero windows sampled"
        finally:
            r.close()
            c.close()


@pytest.mark.parametrize("page_size", [1024, 65536])
def test_other_page_sizes_keep_the_encrypted_path(tmp_path, page_size):
    sqlcipher3 = pytest.importorskip("sqlcipher3")
    main = tmp_path / "s.db"
    c = sqlcipher3.connect(str(main))
    c.execute("PRAGMA key = 'row-617-test-passphrase'")
    c.execute(f"PRAGMA cipher_page_size = {page_size}")
    c.execute("create table t(x)")
    c.executemany("insert into t values (?)", [(MARKER.decode() + str(i),) for i in range(3000)])
    c.commit()
    c.close()
    with open(main, "rb") as f:
        assert crypto_erase._body_looks_keyed(f.fileno()) is True


def test_the_lock_byte_page_is_never_sampled_and_the_sample_is_cheap_at_any_size():
    for full in range(262_140, 262_170):  # stores ending just past 1 GiB: the last windows would land on it
        assert not any((1 << 30) <= o < (1 << 30) + 65536 for o, _n in crypto_erase._body_offsets(full * 4096))
    import tracemalloc
    tracemalloc.start()
    try:
        offs = crypto_erase._body_offsets(100 * (1 << 30))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(offs) == 96 and peak < 1 << 20, peak  # never a list of every window (it was over a gigabyte at 100 GiB)


def test_only_zero_windows_never_pass(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(os.urandom(4096) + bytes(8 * 4096))
    with open(p, "rb") as f:
        assert crypto_erase._body_looks_keyed(f.fileno()) is False


def test_a_body_mostly_of_holes_never_passes(tmp_path):
    """Security read B: a sparse file with page 1 and one window random and holes elsewhere passed with "one non-zero window"."""
    p = tmp_path / "f"
    with open(p, "wb") as f:
        f.write(os.urandom(2 * 4096))
        f.truncate(400 * 4096)
    with open(p, "rb") as f:
        assert crypto_erase._body_looks_keyed(f.fileno()) is False


def test_a_small_body_mostly_of_holes_never_passes(tmp_path):
    """A store of up to 96 windows is examined whole and needs half of them non-zero and passing: one random window among holes
    is not enough."""
    p = tmp_path / "f"
    with open(p, "wb") as f:
        f.write(os.urandom(2 * 4096))
        f.truncate(50 * 4096)
    with open(p, "rb") as f:
        assert crypto_erase._body_looks_keyed(f.fileno()) is False


def test_zero_windows_are_replaced_by_more_draws(tmp_path):
    """A large body whose every other window is a hole still reaches 64 non-zero windows, all ciphertext, within the budget."""
    p = tmp_path / "f"
    with open(p, "wb") as f:
        for i in range(2000):
            f.write(os.urandom(4096) if i % 2 == 0 else bytes(4096))
    with open(p, "rb") as f:
        assert crypto_erase._body_looks_keyed(f.fileno()) is True


def test_one_plaintext_page_inside_a_zero_window_fails(tmp_path):
    """Page granularity: a 512-byte plaintext page (a b-tree leaf header and one cell) inside an otherwise zero 4 KiB window makes
    the window non-zero, and it fails as plaintext; so does a mostly-zero 64 KiB page with a few plaintext bytes."""
    for page in (512, 65536):
        p = tmp_path / f"f{page}"
        body = bytearray(os.urandom(40 * 4096))
        leaf = bytearray(page)
        leaf[0:8] = bytes([13, 0, 0, 0, 1, 1, 0xF0, 0])
        leaf[-16:] = b"plain cell text!"
        body[8 * 4096:8 * 4096 + page] = leaf
        p.write_bytes(bytes(body))
        with open(p, "rb") as f:
            assert crypto_erase._body_looks_keyed(f.fileno()) is False, page


def test_the_budget_bounds_the_reads(tmp_path, monkeypatch):
    """No more than 384 windows are ever read, however many are holes: a large sparse file is refused within the budget."""
    p = tmp_path / "f"
    with open(p, "wb") as f:
        f.write(os.urandom(4096 * 2))
        f.truncate(100_000 * 4096)
    reads = []
    real = crypto_erase._read_at
    monkeypatch.setattr(crypto_erase, "_read_at", lambda fd, n, off: reads.append(off) or real(fd, n, off))
    with open(p, "rb") as f:
        assert crypto_erase._body_looks_keyed(f.fileno()) is False
    assert len(reads) <= crypto_erase._BODY_BUDGET and len(set(reads)) == len(reads)
