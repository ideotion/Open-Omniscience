"""
OO-02 regression: the two-phase secure wipe (crypto-erase + optional full scrub).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The old panic wipe overwrote only the first 4 MiB of every file before deleting it,
so most of a multi-GB corpus survived, forensically recoverable. These tests prove:
  * the salt page of an encrypted DB is destroyed -> the correct passphrase can no
    longer open it (true crypto-erase, the real guarantee);
  * a full overwrite now covers the WHOLE file, not just the first 4 MiB;
  * quick_crypto_erase destroys keys, clears the in-memory passphrase (default store
    only), and removes the data dir;
  * full_secure_erase validates passes and cleans up its fill files;
  * the uninstall watcher's embedded, import-free copy runs the same crypto-erase.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.database import at_rest_state
from src.database.connect import (
    WrongPassphraseError,
    connect,
    get_passphrase,
    have_driver,
    is_encrypted_file,
    read_at,
    set_passphrase,
)
from src.safety import crypto_erase
from tests._watcher_script import watcher_file
from tests.os_scope import scope_os

sqlcipher_only = pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed")

_PW = "correct horse battery staple"


# --------------------------------------------------------------------------- #
#  The crypto-erase primitive: destroying page 1 kills the key.
# --------------------------------------------------------------------------- #
@sqlcipher_only
def test_salt_page_overwrite_makes_encrypted_db_unopenable(tmp_path):
    db = tmp_path / "corpus.db"
    con = connect(db, key=_PW)
    con.execute("CREATE TABLE t(x)")
    con.execute("INSERT INTO t VALUES (42)")
    con.commit()
    con.close()
    assert is_encrypted_file(db) is True
    # Sanity: the correct key opens it now.
    ok = connect(db, key=_PW)
    assert ok.execute("SELECT x FROM t").fetchone()[0] == 42
    ok.close()

    head_before = db.read_bytes()[:crypto_erase._SQLCIPHER_PAGE1]
    crypto_erase._overwrite(db, keyed=True, head_bytes=crypto_erase._SQLCIPHER_PAGE1)  # the quick-pass move
    head_after = db.read_bytes()[:crypto_erase._SQLCIPHER_PAGE1]
    assert head_after != head_before, "the salt page must be overwritten"

    # Salt gone -> the PBKDF2 key can never be re-derived: the correct passphrase fails.
    with pytest.raises(WrongPassphraseError, match="does not open"):
        bad = connect(db, key=_PW)
        bad.execute("SELECT x FROM t").fetchone()


def test_full_overwrite_covers_entire_file_not_just_4mib(tmp_path):
    """The core OO-02 fix: a full overwrite must rewrite the WHOLE file. The old code
    capped at 4 MiB, so bytes past 4 MiB survived."""
    f = tmp_path / "big.bin"
    f.write_bytes(b"\x00" * (6 * 1024 * 1024))  # 6 MiB of zeros
    crypto_erase._overwrite(f, keyed=False)  # head_bytes=None -> full length
    data = f.read_bytes()
    cap = 4 * 1024 * 1024
    # A 4 KiB window starting past the old 4 MiB cap cannot be all-zero after a random
    # overwrite (probability ~2^-32768) -> proves the tail was actually rewritten.
    assert data[cap : cap + 4096] != b"\x00" * 4096


def test_shred_overwrites_then_unlinks(tmp_path):
    f = tmp_path / "anchors.db"
    f.write_bytes(b"SECRET" * 1000)
    seen, overwritten, unlinked = crypto_erase._shred(f, keyed=False)
    assert seen and overwritten and unlinked
    assert not f.exists()
    # A missing file is neither seen, overwritten, nor unlinked.
    assert crypto_erase._shred(tmp_path / "gone.db", keyed=False) == (False, False, False)


def test_shred_does_not_report_overwrite_success_when_write_fails(tmp_path, monkeypatch):
    """Regression: a failed overwrite (e.g. ENOSPC mid-write on a CoW filesystem) must
    never be reported as destroyed just because the subsequent unlink succeeded --
    that would be exactly the false-confidence bug OO-02 exists to eliminate."""
    f = tmp_path / "corpus.db"
    f.write_bytes(b"SECRET" * 1000)

    def _boom(fd):
        raise OSError("ENOSPC (simulated)")

    scope_os(monkeypatch, crypto_erase, fsync=_boom)
    seen, overwritten, unlinked = crypto_erase._shred(f, keyed=False)
    # The unlink still succeeds (directory-entry removal needs no new block), but the
    # overwrite must be reported as failed -- not folded into "destroyed".
    assert seen is True
    assert overwritten is False
    assert unlinked is True
    assert not f.exists()


# --------------------------------------------------------------------------- #
#  quick_crypto_erase orchestration.
# --------------------------------------------------------------------------- #
def test_quick_crypto_erase_requires_confirm(tmp_path):
    with pytest.raises(PermissionError):
        crypto_erase.quick_crypto_erase(data_dir=tmp_path)
    with pytest.raises(PermissionError):
        crypto_erase.quick_crypto_erase(confirm=False, data_dir=tmp_path)


def _owned_folder_with_two_keyed_stores(tmp_path: Path) -> Path:
    data = tmp_path / "OOS data"  # a folder the app chose (R711), so a file it does not know goes with it
    data.mkdir()
    for name in ("open_omniscience.db", "custody_log.db"):
        con = connect(data / name, key=_PW)
        con.execute("CREATE TABLE t(x)")
        con.execute("INSERT INTO t VALUES (1)")
        con.commit()
        con.close()
    keys = data / "keys"
    keys.mkdir()
    (keys / "custody_ed25519.pem").write_bytes(b"PRIVATE" * 100)
    (keys / "custody_ml_dsa_65.key").write_bytes(b"MLDSA" * 100)
    (data / "anchors.db").write_bytes(b"plaintext-anchors" * 100)
    (data / "analytics.duckdb").write_bytes(b"DUCK" * 2000)
    (data / "settings.json").write_text("{}", encoding="utf-8")
    return data


@sqlcipher_only
def test_quick_crypto_erase_destroys_dbs_keys_and_removes_dir(tmp_path, monkeypatch):
    """Row 627: nothing holds the databases when they are deleted, on any platform (see :func:`_keyed_and_free`)."""
    tmp_path = _owned_folder_with_two_keyed_stores(tmp_path)
    for name in ("open_omniscience.db", "custody_log.db"):
        _keyed_and_free(tmp_path / name, monkeypatch)

    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=tmp_path)

    assert report["encrypted_corpus"] is True
    assert "open_omniscience.db" in report["headers_destroyed"]
    assert "custody_log.db" in report["headers_destroyed"]
    assert set(report["keys_destroyed"]) == {"custody_ed25519.pem", "custody_ml_dsa_65.key"}
    assert report["files_wiped"] >= 6
    assert report["removed"] is True
    assert not tmp_path.exists()
    # An explicit override dir must NOT mutate the live process passphrase.
    assert report["passphrase_cleared"] is False


@sqlcipher_only
def test_databases_that_cannot_be_deleted_lose_their_salt_and_are_said_as_left(tmp_path, monkeypatch):
    """Row 627, the other half: both databases are held open across the erase and cannot be deleted (Windows: a real connection;
    POSIX: the refusal is put in their place, see :func:`_held_and_undeletable`). Their salt pages and every key are destroyed all
    the same; the two files keep their names, are never counted as wiped, and the result says the folder was not removed."""
    data = _owned_folder_with_two_keyed_stores(tmp_path)
    names = ("open_omniscience.db", "custody_log.db")
    salts = {name: (data / name).read_bytes()[:16] for name in names}
    _held_and_undeletable(monkeypatch, *(data / name for name in names))

    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)

    assert report["encrypted_corpus"] is True and report["corpus_encryption"] == "encrypted"
    assert {"open_omniscience.db", "custody_log.db"} <= set(report["headers_destroyed"])
    assert set(report["keys_destroyed"]) == {"custody_ed25519.pem", "custody_ml_dsa_65.key"}
    assert report["overwrite_failures"] == []
    # what could not be deleted is still there, said as that, and never counted as wiped
    assert sorted(p.name for p in data.iterdir()) == ["custody_log.db", "open_omniscience.db"]
    assert report["removed"] is False and report["removed_at_rmtree"] is False
    assert crypto_erase._NOT_REMOVED_SENTENCE in report["limit"]
    assert report["files_seen"] - report["files_wiped"] == 2 and report["files_wiped"] >= 4
    assert report["passphrase_cleared"] is False
    # and what was destroyed is destroyed: the salt is gone from each file left, so the right passphrase no longer opens it
    for name in names:
        _salt_is_gone_from_the_file_left(data / name, salts[name], tmp_path)


_READ_BACK: list = []


@pytest.fixture(autouse=True)
def _close_read_backs():
    yield
    while _READ_BACK:
        with contextlib.suppress(Exception):
            _READ_BACK.pop().close()


def _read_back(path: Path) -> None:
    """R819 (1): the app reads its store under its key, and its pool keeps the connection open, before an erase can call it
    encrypted from what the process holds; a store only ever created in this process, or no longer held open, is not evidence."""
    _READ_BACK.append(connect(path, key=_PW, check_same_thread=False))


def _evidence(monkeypatch) -> None:
    """For a stand-in store made of raw bytes: the in-process evidence that it is encrypted (R819 (1)), so the encrypted path runs."""
    import src.database.connect as connect_module

    monkeypatch.setattr(connect_module, "opened_with_key", lambda ident: True)


def _keyed_and_free(path: Path, monkeypatch) -> None:
    """Rows 624/627: a store this process read under its key, with nothing that stops its delete when the erase gets to it. POSIX:
    the real thing, a keyed connection held open across the erase (an open file can be unlinked there). Windows: an open handle
    stops the delete, and the erase the app runs has closed its pool by then (R805 (a): after the evidence is taken), so the
    connection is closed here and the evidence stands in for the one taken before that close. A database held open that cannot
    be deleted is its own case: :func:`_held_and_undeletable`."""
    if os.name == "nt":
        _evidence(monkeypatch)
    else:
        _read_back(path)


def _salt_is_gone_from_the_file_left(left: Path, salt: bytes, tmp_path: Path) -> None:
    """What was destroyed in a database the erase could not delete: its salt is in the file no more, so the right passphrase no
    longer opens it. Opened as a copy outside the erased folder (nothing is opened in that folder again in this process, R802)."""
    data = left.read_bytes()
    assert len(salt) == 16 and data[:16] != salt and _salt_hits(data, salt) == [], left.name
    copy = tmp_path / ("left-" + left.name)
    copy.write_bytes(data)
    with pytest.raises(WrongPassphraseError, match="does not open"):
        bad = connect(copy, key=_PW)
        bad.execute("SELECT x FROM t").fetchone()


def _held_and_undeletable(monkeypatch, *paths: Path) -> None:
    """Rows 624/627: stores this process read under its key and holds open across the erase, which cannot be deleted while held.
    Windows: the keyed connections alone do that. POSIX deletes an open file, so every unlink of these names is refused as Windows
    refuses it, by path and through a folder's handle; nothing else of the erase is changed."""
    for path in paths:
        _read_back(path)
    if os.name == "nt":
        return
    refused = {path.name for path in paths}
    real_path_unlink, real_os_unlink = Path.unlink, os.unlink

    def path_unlink(self, *a, **k):
        if self.name in refused:
            raise PermissionError(errno.EACCES, "held open", str(self))
        return real_path_unlink(self, *a, **k)

    def os_unlink(target, *a, **k):
        if os.path.basename(os.fspath(target)) in refused:
            raise PermissionError(errno.EACCES, "held open", str(target))
        return real_os_unlink(target, *a, **k)

    monkeypatch.setattr(Path, "unlink", path_unlink)
    scope_os(monkeypatch, crypto_erase, unlink=os_unlink, supports_dir_fd=os.supports_dir_fd | {os_unlink})



class _Kept:
    """A file read back after the erase through a descriptor kept open on it, never through a second name: a log or index with
    another name is never written (R839/R840, security reads of row 438), so a hard link would change what is measured."""

    def __init__(self, p: Path) -> None:
        self.fd = os.open(p, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        self.name = "kept-" + p.name

    def read_bytes(self) -> bytes:
        return read_at(self.fd, os.fstat(self.fd).st_size, 0)

    def __del__(self) -> None:
        with contextlib.suppress(OSError):
            os.close(self.fd)

    def __lt__(self, other: object) -> bool:
        return self.name < getattr(other, "name", "")

def _salt_hits(data: bytes, salt: bytes) -> list[int]:
    hits, i = [], data.find(salt)
    while i != -1:
        hits.append(i)
        i = data.find(salt, i + 1)
    return hits


@sqlcipher_only
@pytest.mark.skipif(sys.platform == "win32", reason="reads an open, unlinked WAL through a hard link (POSIX semantics)")
def test_quick_crypto_erase_destroys_every_copy_of_the_salt_in_the_write_ahead_log(tmp_path):
    """R708. SQLCipher keeps the salt in plaintext at the start of page 1, and every commit that touches page 1 leaves a
    copy of that page in a WAL frame, far past the WAL's first 4 KiB. The old erase overwrote only those 4 KiB, so the
    salt stayed readable in the frames behind them. The connection stays OPEN (as the running app's does: closing it
    would checkpoint and delete the WAL), and a hard link outside the data dir keeps the WAL's inode readable after the
    erase unlinks it, so what is read back is exactly the bytes a seized disk would hold."""
    data = tmp_path / "OOS data"
    data.mkdir()
    db = data / "open_omniscience.db"
    con = connect(db, key=_PW)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA wal_autocheckpoint=0")
        con.execute("CREATE TABLE t(x)")
        con.commit()
        _read_back(db)
        for _ in range(20):
            con.execute("CREATE TABLE IF NOT EXISTS u(x)")  # schema churn rewrites page 1 on every commit
            con.execute("INSERT INTO t VALUES (randomblob(3000))")
            con.commit()
        salt = db.read_bytes()[:16]
        wal = db.with_name(db.name + "-wal")
        # read back through a kept descriptor, never a second name (a log with another name is never written, R839/R840)
        kept = _Kept(wal)
        before = _salt_hits(kept.read_bytes(), salt)
        assert [h for h in before if h >= crypto_erase._SQLCIPHER_PAGE1], "the setup must put the salt past the head"

        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    finally:
        con.close()

    assert report["overwrite_failures"] == []
    assert _salt_hits(kept.read_bytes(), salt) == [], "a copy of the salt survived in the write-ahead log"


@sqlcipher_only
@pytest.mark.skipif(os.name != "posix", reason="the kept descriptors are POSIX only")
@pytest.mark.parametrize("mode", ["DELETE", "WAL"])
def test_a_transaction_that_commits_after_the_erase_is_rewritten_through_the_kept_descriptors(tmp_path, mode):
    """A transaction already under way when the erase runs commits into the unlinked file and puts page 1, salt
    included, back on the disk (measured by the security read: 0 copies before the COMMIT, 1 after). The panic wipe
    keeps a descriptor on every unlinked main file, -wal and -journal, and rewrites them again once the pool is closed."""
    data = tmp_path / "OOS data"
    data.mkdir()
    db = data / "custody_log.db"
    con = connect(db, key=_PW)
    kept: list = []
    try:
        con.execute(f"PRAGMA journal_mode={mode}")
        con.execute("CREATE TABLE t(x)")
        con.commit()
        salt = db.read_bytes()[:16]
        os.link(db, tmp_path / "kept-db")
        con.execute("BEGIN")
        con.execute("CREATE TABLE u(x)")  # a schema change rewrites page 1
        con.execute("INSERT INTO t VALUES (randomblob(3000))")
        sides = [_Kept(side) for side in (db.with_name(db.name + s_) for s_ in ("-wal", "-journal")) if side.exists()]
        crypto_erase.quick_crypto_erase(confirm=True, data_dir=data, hold_for_rescrub=True)
        with contextlib.suppress(Exception):
            con.commit()
    finally:
        with contextlib.suppress(Exception):
            con.close()
    kept = sorted(tmp_path.glob("kept*")) + sides
    late = [k.name for k in kept if _salt_hits(k.read_bytes(), salt)]
    assert late, "the setup must reproduce the late commit putting the salt back"
    assert crypto_erase.rescrub_held(close=True) >= 1
    assert [k.name for k in kept if _salt_hits(k.read_bytes(), salt)] == [], (
        f"a late commit's salt survived the rescrub (before it: {late})"
    )


def test_the_log_index_head_is_zeroed_never_randomised(tmp_path, monkeypatch):
    """A connection that rolls back after the erase reads its frame count from the -shm header and grows the mapped file
    toward it: random bytes there grew it toward 32 GiB in the security read (the disk filled). The header holds no page
    data, so the erase writes zeros over it, which read as "rebuild the index from the log"."""
    data = tmp_path / "OOS data"
    data.mkdir()
    (data / "open_omniscience.db").write_bytes(b"S" * 8192)
    _evidence(monkeypatch)
    shm = data / "open_omniscience.db-shm"
    shm.write_bytes(b"\xff" * 32768)
    kept = _Kept(shm)

    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)

    assert kept.read_bytes()[: crypto_erase._SQLCIPHER_PAGE1] == bytes(crypto_erase._SQLCIPHER_PAGE1)
    assert str(shm) not in report["overwrite_failures"]


def test_a_log_index_whose_unlink_fails_is_zeroed_in_step_6_never_randomised(tmp_path, monkeypatch):
    """Row 625: an -shm that cannot be unlinked (Windows: anything holding it open) reaches step 6 still at its name; step 6 writes
    it in zeros like steps 1 and 5b, never random bytes, whose header a connection still on it reads as a frame count."""
    data = tmp_path / "OOS data"
    data.mkdir()
    (data / "open_omniscience.db").write_bytes(b"S" * 8192)
    _evidence(monkeypatch)
    shm = data / "open_omniscience.db-shm"
    shm.write_bytes(b"\xff" * 32768)
    kept = _Kept(shm)  # read back after the erase, whatever removed the name at the end
    refused: list[str] = []
    real_os_unlink, real_unlink = os.unlink, Path.unlink

    def os_unlink(path, *a, **k):
        if os.fsdecode(os.path.basename(path)) == shm.name:
            refused.append("os")
            raise PermissionError(errno.EACCES, "held open")
        return real_os_unlink(path, *a, **k)

    def unlink(self, *a, **k):
        if self.name == shm.name:
            refused.append("path")
            raise PermissionError(errno.EACCES, "held open")
        return real_unlink(self, *a, **k)

    scope_os(monkeypatch, crypto_erase, unlink=os_unlink, remove=os_unlink,
             supports_dir_fd=os.supports_dir_fd | {os_unlink})
    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(crypto_erase, "_hold", lambda *a, **k: False)  # as on Windows: no descriptor kept for a late pass
    crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    monkeypatch.undo()
    assert refused, "the setup must refuse the -shm's unlink"
    assert kept.read_bytes()[: crypto_erase._SQLCIPHER_PAGE1] == bytes(crypto_erase._SQLCIPHER_PAGE1)


def test_quick_crypto_erase_overwrites_the_whole_rollback_journal(tmp_path, monkeypatch):
    """R708, the rollback-mode twin: a hot -journal holds the original page 1, salt included, at an offset past the
    head. The erase rewrites it whole."""
    data = tmp_path / "OOS data"
    data.mkdir()
    (data / "open_omniscience.db").write_bytes(b"\x00" * 8192)
    _evidence(monkeypatch)
    salt = b"SALT-SALT-SALT-!"
    journal = data / "open_omniscience.db-journal"
    journal.write_bytes(b"\x00" * 8192 + salt + b"\x00" * 8192)
    kept = _Kept(journal)

    crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)

    assert salt not in kept.read_bytes()


def test_quick_crypto_erase_overwrites_the_columnar_key_sidecar_where_the_salt_lives(tmp_path, monkeypatch):
    """The cache's key is stretched from the passphrase AND the salt in ``analytics.duckdb.kdf``, so the erase destroys the
    sidecar with the cache's header: with the salt gone the key is not derivable even from the right passphrase. What is
    pinned is the BYTES at the moment the file is about to go: the overwrite ran, over the head, and no longer holds the
    salt. (The erase then unlinks the file and removes the directory, so nothing would be left for a later look.)"""
    from src.analytics import columnar

    salt = bytes(range(16))
    store = tmp_path / "analytics.duckdb"
    store.write_bytes(b"DUCK" * 2000)
    sidecar = columnar._kdf_sidecar_path(store)
    columnar._write_kdf_sidecar(sidecar, salt)
    assert salt.hex() in sidecar.read_text(encoding="utf-8")  # the salt is where the test says it is

    real_overwrite = crypto_erase._overwrite
    seen: dict[str, object] = {}

    def spy(path, *, head_bytes=None, zeros=False, **kw):
        done = real_overwrite(path, head_bytes=head_bytes, zeros=zeros, **kw)
        if path.name == sidecar.name:
            seen.update(done=done, head_bytes=head_bytes, after=path.read_bytes())
        return done

    monkeypatch.setattr(crypto_erase, "_overwrite", spy)

    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=tmp_path)

    assert seen, "the sidecar was never handed to the overwrite"
    assert seen["done"] is True and seen["head_bytes"] == crypto_erase._SQLCIPHER_PAGE1
    assert salt.hex().encode() not in seen["after"], "the salt survived the overwrite"
    assert not sidecar.exists() and report["removed"] is True


def test_quick_crypto_erase_takes_every_file_of_a_cache_directory_outside_the_data_dir_and_only_those(tmp_path, monkeypatch):
    """With ``OO_COLUMNAR_DIR`` outside the data directory the erase walks the cache's directory BY NAME (it is not ours to
    remove, so nothing else in it is touched). An unclean end leaves ``analytics.duckdb.wal`` beside the cache: ciphertext
    under the same key, and with the sidecar destroyed the key is not derivable, but it is the store's own file, so the
    list that is walked names it too. The unrelated file in that directory is left alone."""
    data = tmp_path / "OOS data"
    data.mkdir()
    cache = tmp_path / "columnar-cache"
    cache.mkdir()
    (data / "open_omniscience.db").write_bytes(b"S" * 8192)
    for name in ("analytics.duckdb", "analytics.duckdb.wal", ".oo_columnar_probe.duckdb"):
        (cache / name).write_bytes(b"D" * 8192)
    (cache / "analytics.duckdb.kdf").write_text('{"v": 2}', encoding="utf-8")
    (cache / "unrelated.txt").write_text("keep me", encoding="utf-8")
    monkeypatch.setattr(
        crypto_erase,
        "_resolve",
        lambda dd: {
            "base": data,
            "main_db": data / "open_omniscience.db",
            "keys_dir": data / "keys",
            "store_dir": cache,
            "custody_db": data / "custody_log.db",
            "anchors_db": data / "anchors.db",
        },
    )
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["removed"] is True and not data.exists()
    assert sorted(p.name for p in cache.iterdir()) == ["unrelated.txt"], "every file the cache keeps went, and nothing else"


def test_quick_crypto_erase_clears_passphrase_on_default_store(tmp_path, monkeypatch):
    """The default (data_dir=None) path clears the in-memory passphrase; an override dir
    does not (proven above). Resolvers are monkeypatched onto the temp dir so no real
    corpus is touched."""
    monkeypatch.setattr(
        crypto_erase,
        "_resolve",
        lambda dd: {
            "base": tmp_path,
            "main_db": tmp_path / "open_omniscience.db",
            "keys_dir": tmp_path / "keys",
            "store_dir": tmp_path,
            "custody_db": tmp_path / "custody_log.db",
            "anchors_db": tmp_path / "anchors.db",
        },
    )
    (tmp_path / "settings.json").write_text("{}", encoding="utf-8")
    set_passphrase("live-secret")
    try:
        assert get_passphrase() == "live-secret"
        report = crypto_erase.quick_crypto_erase(confirm=True)  # data_dir=None
        assert report["passphrase_cleared"] is True
        assert get_passphrase() is None
    finally:
        set_passphrase(None)


# --------------------------------------------------------------------------- #
#  full_secure_erase (optional defence-in-depth free-space scrub).
# --------------------------------------------------------------------------- #
def test_full_secure_erase_rejects_invalid_passes(tmp_path):
    for bad in (0, 2, 4, 5, 6, 7, 9, -1):
        with pytest.raises(ValueError):
            crypto_erase.full_secure_erase(bad, base_dir=tmp_path)


def test_full_secure_erase_scrubs_and_cleans_up(tmp_path):
    cap = 256 * 1024
    report = crypto_erase.full_secure_erase(3, base_dir=tmp_path, _cap_bytes=cap)
    assert report["passes"] == 3
    assert report["bytes_written"] == 3 * cap  # ~passes x free space (capped for the test)
    # Fill files + scrub dir are cleaned up.
    assert not (tmp_path / ".oo_scrub").exists()
    assert not list(tmp_path.glob("**/*.bin"))


# --------------------------------------------------------------------------- #
#  The uninstall watcher's embedded, import-free copy runs the same crypto-erase.
# --------------------------------------------------------------------------- #
def test_uninstall_watcher_embedded_crypto_erase(tmp_path):
    from src.safety.uninstall import _WATCHER_SRC

    # A pid that is already dead so the watcher's wait loop returns immediately.
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()

    data = tmp_path / "OOS data"
    data.mkdir()
    (data / "open_omniscience.db").write_bytes(b"S" * 8192)  # 'encrypted' corpus
    (data / "settings.json").write_text("{}", encoding="utf-8")
    audit = tmp_path / "audit.log"
    plan = {
        "files": [],
        "venv": None,
        "app_folder": None,
        "wipe_data_dir": str(data),
        "audit_log": str(audit),
    }

    subprocess.run(
        [sys.executable, watcher_file(_WATCHER_SRC), str(dead.pid)], input=(json.dumps(plan) + "\n").encode("ascii"),
        check=True,
        timeout=60,
    )

    assert not data.exists(), "the watcher must wipe the data dir"
    log_text = audit.read_text(encoding="utf-8")
    # the new (non-4-MiB-cap) code path ran; with no record read by the app it never says "salt pages destroyed" (row 515)
    assert "files, overwritten; encryption could not be determined" in log_text and "salt pages destroyed" not in log_text


def test_uninstall_watcher_overwrites_the_whole_write_ahead_log(tmp_path):
    """R708 in the watcher's embedded copy: a server that died without a clean close leaves a -wal whose frames hold
    copies of page 1, salt included, past the first 4 KiB. The watcher rewrites it whole (and the -shm stays head-only)."""
    from src.safety.uninstall import _WATCHER_SRC

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    data = tmp_path / "OOS data"
    data.mkdir()
    (data / "open_omniscience.db").write_bytes(b"S" * 8192)
    salt = b"SALT-SALT-SALT-!"
    wal = data / "open_omniscience.db-wal"
    wal.write_bytes(b"\x00" * 8192 + salt + b"\x00" * 8192)
    kept = _Kept(wal)
    plan = {"files": [], "venv": None, "app_folder": None, "wipe_data_dir": str(data), "audit_log": str(tmp_path / "a.log")}

    subprocess.run([sys.executable, watcher_file(_WATCHER_SRC), str(dead.pid)], input=(json.dumps(plan) + "\n").encode("ascii"), check=True, timeout=60)

    assert salt not in kept.read_bytes()


@pytest.mark.skipif(os.name != "posix", reason="the kept descriptors are POSIX only")
def test_a_closing_pass_closes_each_descriptor_once_and_keeps_later_ones(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"A" * 100)
    b.write_bytes(b"B" * 100)
    crypto_erase._hold(a, whole=True)
    assert crypto_erase.rescrub_held(close=False) >= 1
    first = crypto_erase.held_count()
    crypto_erase._hold(b, whole=True)
    assert crypto_erase.rescrub_held(close=True) == first + 1
    assert crypto_erase.held_count() == 0
    assert a.read_bytes() != b"A" * 100 and b.read_bytes() != b"B" * 100


@sqlcipher_only
def test_an_erase_stopped_before_step_six_leaves_no_readable_salt_anywhere_under_the_data_dir(tmp_path, monkeypatch):
    """Encrypted copies of the corpus live under the data dir under names no list keeps up with (pre-restore snapshots,
    salvage copies, anything copied byte for byte), each with the salt in its first page. Step 5b destroys every file's
    head before the slow step 6, so an erase stopped right before step 6 leaves no salt to read anywhere."""
    import shutil

    data = tmp_path / "OOS data"
    data.mkdir()
    db = data / "open_omniscience.db"
    con = connect(db, key=_PW)
    con.execute("CREATE TABLE t(x)")
    con.execute("INSERT INTO t VALUES (randomblob(9000))")
    con.commit()
    con.close()
    salt = db.read_bytes()[:16]
    copies = [
        data / "pre-restore-20261114T090000Z.db",
        data / ".restore-ab12" / "open_omniscience.db",
        data / ".bak-build-cd34" / "corpus.db",
        data / "open_omniscience.salvage-20261114T090000Z.db",
        data / "snapshots" / "deep" / "anything.bin",
    ]
    for c in copies:
        c.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(db, c)
    (data / "pre-restore-20261114T090000Z.db-wal").write_bytes(b"\x00" * 9000 + salt + b"\x00" * 100)

    def stopped(*_a, **_k):
        raise KeyboardInterrupt("the machine was switched off here")

    import src.safety.data_volume as data_volume

    monkeypatch.setattr(data_volume, "configured_folder", stopped)  # the first thing step 6 does
    with pytest.raises(KeyboardInterrupt):
        crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)

    left = [p for p in data.rglob("*") if p.is_file() and salt in p.read_bytes()]
    assert left == [], f"a salt is still readable before step 6: {left}"


@pytest.mark.skipif(os.name != "posix", reason="symlinks and FIFOs need POSIX here")
@pytest.mark.parametrize("stop_before_step_six", [True, False])
def test_the_erase_never_writes_outside_the_data_dir_through_a_link(tmp_path, monkeypatch, stop_before_step_six):
    """Steps 5b and 6 touch every file under the data dir, and no step may leave it. A symlinked folder is not entered, a
    symlinked file is removed and never written through, a FIFO never blocks the walk, and the targets outside are intact."""
    data = tmp_path / "OOS data"
    data.mkdir()
    (data / "open_omniscience.db").write_bytes(b"S" * 8192)
    outside = tmp_path / "outside"
    outside.mkdir()
    precious = outside / "precious.txt"
    precious.write_bytes(b"KEEP" * 2048)
    (outside / "inner.db-wal").write_bytes(b"KEEP" * 2048)
    (data / "linked-folder").symlink_to(outside, target_is_directory=True)
    (data / "linked-file.db").symlink_to(precious)
    (data / "loop").symlink_to(data, target_is_directory=True)
    os.mkfifo(data / "a-fifo")
    # The app's own names too: a sidecar, a key file and anchors.db that are links outside are never written through.
    for name, target in (("open_omniscience.db-wal", "w"), ("anchors.db", "a"), ("keys/custody_ed25519.pem", "k")):
        (outside / target).write_bytes(b"KEEP" * 2048)
        (data / name).parent.mkdir(exist_ok=True)
        (data / name).symlink_to(outside / target)
    if stop_before_step_six:

        def stopped(*_a, **_k):
            raise KeyboardInterrupt("stopped before step 6")

        import src.safety.data_volume as data_volume

        monkeypatch.setattr(data_volume, "configured_folder", stopped)
        with pytest.raises(KeyboardInterrupt):
            crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    else:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
        # R806 (2): a key name that is a link is not a key the app wrote, so keys is foreign: the folder is kept and said to be kept.
        assert report["removed"] is False and report["folder_kept_foreign"] is True and report["keys_folder"] == "foreign"
        assert sorted(os.listdir(data)) == ["keys"] and (data / "keys" / "custody_ed25519.pem").is_symlink()
    assert precious.read_bytes() == b"KEEP" * 2048
    assert (outside / "inner.db-wal").read_bytes() == b"KEEP" * 2048
    for target in ("w", "a", "k"):
        assert (outside / target).read_bytes() == b"KEEP" * 2048, target


@pytest.mark.skipif(os.name != "posix", reason="symlinks need POSIX here")
def test_a_corpus_linked_into_place_is_still_erased_where_it_really_is(tmp_path):
    """The app's own databases are the one place a link is followed: a corpus kept on another drive and linked into the
    data dir loses its salt page at its real location."""
    data = tmp_path / "OOS data"
    data.mkdir()
    real = tmp_path / "other-drive" / "corpus.db"
    real.parent.mkdir()
    real.write_bytes(b"SALT-SALT-SALT-!" + b"S" * 8176)
    (data / "open_omniscience.db").symlink_to(real)

    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)

    assert b"SALT-SALT-SALT-!" not in (real.read_bytes() if real.exists() else b"")
    assert report["overwrite_failures"] == []


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a folder this user cannot list")
def test_a_folder_the_erase_cannot_list_is_named_as_a_failure(tmp_path):
    data = tmp_path / "OOS data"
    locked = data / "locked"
    locked.mkdir(parents=True)
    (locked / "pre-restore-1.db").write_bytes(b"S" * 8192)
    locked.chmod(0)
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    finally:
        locked.chmod(0o700)
    assert str(locked) in report["overwrite_failures"]
    assert report["overwrite_failures"].count(str(locked)) == 1


def test_a_keys_subfolder_the_erase_cannot_list_is_named_as_a_failure(tmp_path, monkeypatch):
    """Runs as any user, root included: the listing itself is made to fail."""
    data = tmp_path / "OOS data"
    sub = data / "keys" / ".pending"  # the app's own private-copy folder (R806: a foreign subfolder is left, never walked)
    sub.mkdir(parents=True)
    (sub / "evidence_ed25519.pem.1.2.0123456789ab.new").write_bytes(b"K" * 100)

    def walk(top, *a, onerror=None, **k):  # the listing of keys/sub fails, as an unreadable folder's does
        for root, dirs, names in os.walk(top, *a, onerror=onerror, **k):
            if sub.name in dirs and Path(root, sub.name) == sub:
                dirs.remove(sub.name)
                if onerror is not None:
                    onerror(PermissionError(13, "Permission denied", str(sub)))
            yield root, dirs, names

    scope_os(monkeypatch, crypto_erase, walk=walk)  # the walk by path (no folder handles: Windows)
    real_open_below = crypto_erase._open_below

    def open_below(dfd, parts):  # row 380: the walk by the keys folder's handle; its .pending cannot be opened
        if tuple(parts) == (sub.name,) and os.path.samestat(os.fstat(dfd), os.stat(sub.parent)):
            return None, PermissionError(13, "Permission denied", sub.name)
        return real_open_below(dfd, parts)

    monkeypatch.setattr(crypto_erase, "_open_below", open_below)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["overwrite_failures"].count(str(sub)) == 1


@pytest.mark.skipif(os.name != "posix", reason="the kept descriptors are POSIX only")
def test_a_wipe_s_late_pass_closes_only_its_own_descriptors(tmp_path):
    """Row 36: a second wipe within the late delay keeps its own descriptors until its own late pass."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"A" * 100)
    b.write_bytes(b"B" * 100)
    first, second = crypto_erase.new_hold_generation(), crypto_erase.new_hold_generation()
    crypto_erase._hold(a, whole=True, generation=first)
    crypto_erase._hold(b, whole=True, generation=second)
    assert crypto_erase.rescrub_held(close=True, generation=first) == 1
    assert crypto_erase.held_count(first) == 0
    assert crypto_erase.held_count(second) == 1
    b.write_bytes(b"B" * 100)
    assert crypto_erase.rescrub_held(close=True, generation=second) == 1
    assert b.read_bytes() != b"B" * 100
    assert crypto_erase.held_count() == 0


def _plain_sqlite(path):
    import sqlite3

    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t(x)")
    con.execute("INSERT INTO t VALUES ('plaintext-row')")
    con.commit()
    con.close()


@pytest.mark.skipif(os.name == "nt", reason="reads the deleted copies through descriptors held across their unlink, which Windows refuses while a descriptor is open")
def test_copies_beside_a_corpus_kept_outside_the_data_folder_are_destroyed(tmp_path, monkeypatch):
    """Row 29: salvage, damaged and pre-encrypt copies sit beside the database, wherever DATABASE_URL keeps it."""
    data = tmp_path / "OOS data"
    data.mkdir()
    elsewhere = tmp_path / "corpus"
    elsewhere.mkdir()
    main = elsewhere / "open_omniscience.db"
    con = connect(main, key=_PW)
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    salvage = elsewhere / "open_omniscience.salvage-20261114T101010Z.db"
    damaged = elsewhere / "open_omniscience.damaged-20261114T101010Z-2.db"
    for p in (salvage, damaged):
        p.write_bytes(main.read_bytes())
    sidecar = elsewhere / "open_omniscience.salvage-20261114T101010Z.db.json"
    sidecar.write_text('{"finished": "x"}', encoding="utf-8")
    plain = elsewhere / "pre-encrypt-20261114T101010Z-open_omniscience.db"
    _plain_sqlite(plain)
    mine = elsewhere / "my-notes.db"
    mine.write_bytes(b"not the app's" * 10)
    salt_heads = {p: p.read_bytes()[:16] for p in (salvage, damaged)}
    # Kept read descriptors, never a second name: a copy with another name is never written (security reads, row 402)
    kept = {p: (os.open(p, os.O_RDONLY | getattr(os, "O_BINARY", 0)), p.stat().st_size) for p in (salvage, damaged, plain)}

    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)

    for p in (salvage, damaged, sidecar, plain):
        assert not p.exists(), p
    after = {p: read_at(fd, n, 0) for p, (fd, n) in kept.items()}
    for fd, _n in kept.values():
        os.close(fd)
    for p in (salvage, damaged):
        assert salt_heads[p] not in after[p][:4096]
    assert b"plaintext-row" not in after[plain]
    assert mine.exists() and mine.read_bytes() == b"not the app's" * 10
    # R823: no record names these copies, so none is head-only: each is rewritten in full and said "overwritten", by count and
    # kind, never by name; the sidecar (a side file, no salt) is destroyed whole as before, part of its copy, never counted as one
    assert report["copies_overwritten"] == {"salvage": 1, "damaged": 1, "pre-encrypt": 1}
    assert report["copies_destroyed"] == {}
    flat = json.dumps(report["copies_overwritten"]) + json.dumps(report["copies_destroyed"])
    assert all(p.name not in flat for p in (salvage, damaged, sidecar, plain))
    assert "overwritten in full rather than crypto-erased (count: 3)" in report["limit"]


def test_an_encrypted_copy_in_the_data_folder_is_head_shredded_and_never_rewritten_whole(tmp_path, monkeypatch):
    """Row 29: an encrypted pre-restore snapshot loses its head and is unlinked before step 6, which would rewrite it whole."""
    snap = tmp_path / "pre-restore-20261114T101010Z.db"
    con = connect(snap, key=_PW)
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    (tmp_path / "open_omniscience.db").write_bytes(snap.read_bytes())
    _evidence(monkeypatch)
    # the record the corpus's encryption wrote (the copy writer never creates one)
    (tmp_path / at_rest_state.RECORD_NAME).write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    # R823: its writer named it in the record, the live corpus being keyed and the copy carrying its very salt
    assert at_rest_state.record_copy(snap, tmp_path / "open_omniscience.db", "corpus")
    whole = []
    real_track = crypto_erase._shred

    def spy(path, *, head_bytes=None, zeros=False, **kw):
        if path.name == snap.name and head_bytes is None:
            whole.append(path)
        return real_track(path, head_bytes=head_bytes, zeros=zeros, **kw)

    monkeypatch.setattr(crypto_erase, "_shred", spy)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=tmp_path)
    assert report["copies_destroyed"] == {"pre-restore": 1} and not report["copies_overwritten"]
    assert whole == []


def test_an_encrypted_looking_copy_with_no_record_is_rewritten_in_full(tmp_path, monkeypatch):
    """R823: a header that is not SQLite's, the main store being encrypted, the copy's name: none of it is evidence. Without the
    record entry its writer binds to the very file, the copy is rewritten whole and said "overwritten"."""
    snap = tmp_path / "pre-restore-20261114T101010Z.db"
    con = connect(snap, key=_PW)
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    (tmp_path / "open_omniscience.db").write_bytes(snap.read_bytes())
    _evidence(monkeypatch)
    keep = os.open(snap, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    before = snap.read_bytes()
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=tmp_path)
        after = read_at(keep, len(before), 0)
    finally:
        os.close(keep)
    assert report["copies_overwritten"] == {"pre-restore": 1} and not report["copies_destroyed"]
    assert after[4096:] != before[4096:], "the body too, not only page 1"


def _home_stand_in(tmp_path: Path, monkeypatch) -> tuple[Path, Path, Path]:
    """A stand-in home folder holding the app's files and the operator's own: (home, its keys folder, the link's target)."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for name in ("open_omniscience.db", "custody_log.db"):
        con = connect(home / name, key=_PW)
        con.execute("CREATE TABLE t(x)")
        con.commit()
        con.close()
    keys = home / "keys"
    keys.mkdir()
    (keys / "custody_ed25519.pem").write_bytes(b"PRIVATE" * 10)
    (keys / "evidence_ed25519.pem").write_bytes(b"EVIDENCE" * 10)
    (keys / ".pending").mkdir()
    (keys / ".pending" / "custody_ed25519.pem.1.2.0123456789ab.new").write_bytes(b"STAGED" * 10)  # the app's one pending name
    (keys / "id_ed25519").write_bytes(b"the operator's own ssh key")
    (keys / "annotations_ed25519.pem").write_bytes(b"ANNOTATION SIGNER" * 10)
    (home / "annotations").mkdir()
    (home / "annotations" / "mine.json").write_text('{"note": "the source lives at"}', encoding="utf-8")
    (home / "app_settings.json").write_text("{}", encoding="utf-8")
    (home / "app_settings.json.tmp.123.456").write_text("{}", encoding="utf-8")
    (home / "session_history.jsonl.lock").write_bytes(b"")
    (home / "calendar_feed_imports.json").write_text("[]", encoding="utf-8")
    (home / "wiki_dumps").mkdir()
    (home / "wiki_dumps" / "enwiki-latest-pages-articles.xml.bz2").write_bytes(b"dump" * 10)
    (home / "models").mkdir()
    (home / "models" / "my_own_llm.bin").write_bytes(b"weights")
    (home / "Documents").mkdir()
    (home / "Documents" / "thesis.odt").write_bytes(b"years of work")
    (home / ".bashrc").write_text("export X=1", encoding="utf-8")
    link_target = tmp_path / "outside.txt"
    link_target.write_bytes(b"outside")
    (home / "notes.txt").symlink_to(link_target)
    return home, keys, link_target


def _the_operator_s_own_is_untouched(home: Path, keys: Path, link_target: Path, report: dict) -> None:
    for gone in ("app_settings.json", "app_settings.json.tmp.123.456", "session_history.jsonl.lock", "calendar_feed_imports.json",
                 "wiki_dumps", "annotations"):
        assert not (home / gone).exists(), gone
    assert sorted(p.name for p in keys.iterdir()) == ["id_ed25519"]
    assert (keys / "id_ed25519").read_bytes() == b"the operator's own ssh key"
    assert (home / "models" / "my_own_llm.bin").read_bytes() == b"weights"
    assert (home / "Documents" / "thesis.odt").read_bytes() == b"years of work"
    assert (home / ".bashrc").read_text(encoding="utf-8") == "export X=1"
    assert (home / "notes.txt").is_symlink() and link_target.read_bytes() == b"outside"
    assert report["left_untouched"] == [".bashrc", "Documents", "notes.txt"]
    # row 378 (R836): models is judged entry by entry now; the operator's file in it is left and counted, never named
    assert report["left_common_names"] == ["keys"] and report["shaped_left"] == {"models": 1}


@sqlcipher_only
def test_an_erase_in_a_folder_the_app_does_not_own_says_which_of_its_databases_it_could_not_delete(tmp_path, monkeypatch):
    """Row 627, the other half of the test below: both databases are held open across the erase and cannot be deleted (see
    :func:`_held_and_undeletable`). Their salt pages go, each is named in ``not_removed`` and the limit says something is left;
    everything else of the app's goes and the operator's own is untouched, exactly as when they can be deleted."""
    home, keys, link_target = _home_stand_in(tmp_path, monkeypatch)
    names = ("open_omniscience.db", "custody_log.db")
    salts = {name: (home / name).read_bytes()[:16] for name in names}
    _held_and_undeletable(monkeypatch, *(home / name for name in names))

    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=home)

    assert report["scope"] == "app-only" and report["scope_reason"] == "home"
    assert home.is_dir() and report["removed"] is False
    assert report["encrypted_corpus"] is True and report["corpus_encryption"] == "encrypted"
    assert {"open_omniscience.db", "custody_log.db"} <= set(report["headers_destroyed"])
    assert report["not_removed"] == ["custody_log.db", "open_omniscience.db"]
    assert crypto_erase._NOT_REMOVED_SENTENCE in report["limit"]
    assert report["files_seen"] - report["files_wiped"] >= 2
    _the_operator_s_own_is_untouched(home, keys, link_target, report)
    for name in names:
        _salt_is_gone_from_the_file_left(home / name, salts[name], tmp_path)


def test_an_erase_in_a_folder_the_app_does_not_own_removes_only_the_app_s_files(tmp_path, monkeypatch):
    """R711: the home folder (here a stand-in) keeps the operator's own files, the app's common names and the folder itself; the
    app's own go, its keys from a keys folder that also holds the operator's. Row 627: nothing holds the databases when they are
    deleted, on any platform (see :func:`_keyed_and_free`)."""
    home, keys, link_target = _home_stand_in(tmp_path, monkeypatch)
    for name in ("open_omniscience.db", "custody_log.db"):
        _keyed_and_free(home / name, monkeypatch)

    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=home)

    assert report["scope"] == "app-only" and report["scope_reason"] == "home"
    assert home.is_dir() and report["removed"] is False
    for gone in ("open_omniscience.db", "custody_log.db", "app_settings.json", "app_settings.json.tmp.123.456",
                 "session_history.jsonl.lock", "calendar_feed_imports.json", "wiki_dumps", "annotations"):
        assert not (home / gone).exists(), gone
    assert sorted(p.name for p in keys.iterdir()) == ["id_ed25519"]
    assert (keys / "id_ed25519").read_bytes() == b"the operator's own ssh key"
    assert (home / "models" / "my_own_llm.bin").read_bytes() == b"weights"
    assert (home / "Documents" / "thesis.odt").read_bytes() == b"years of work"
    assert (home / ".bashrc").read_text(encoding="utf-8") == "export X=1"
    assert (home / "notes.txt").is_symlink() and link_target.read_bytes() == b"outside"
    assert report["left_untouched"] == [".bashrc", "Documents", "notes.txt"]
    # row 378 (R836): models is judged entry by entry now; the operator's file in it is left and counted, never named
    assert report["left_common_names"] == ["keys"] and report["shaped_left"] == {"models": 1}
    assert report["not_removed"] == []
    assert "open_omniscience.db" in report["headers_destroyed"]
    assert set(report["keys_destroyed"]) == {"custody_ed25519.pem"}


def test_a_folder_the_app_did_not_choose_stays_shared_after_the_app_wrote_into_it(tmp_path, monkeypatch):
    """The security reads' finding: the app writes session_state.json at every start, so a file of the app's must never make a
    folder the app's. Ownership is where the app put the folder."""
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    (tmp_path / "holiday.jpg").write_bytes(b"jpeg")
    (tmp_path / "session_state.json").write_text("{}", encoding="utf-8")
    (tmp_path / "open_omniscience.db").write_bytes(b"S" * 8192)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=tmp_path)
    assert report["scope"] == "app-only" and report["scope_reason"] == "shared_folder"
    assert (tmp_path / "holiday.jpg").read_bytes() == b"jpeg"
    assert not (tmp_path / "session_state.json").exists() and not (tmp_path / "open_omniscience.db").exists()


def test_an_app_folder_is_still_removed_whole(tmp_path):
    """R711: in a folder the app chose the behaviour is unchanged, a file the app does not know included."""
    folder = tmp_path / "OOS data"
    folder.mkdir()
    (folder / "open_omniscience.db").write_bytes(b"S" * 8192)
    (folder / "something-new.bin").write_bytes(b"x" * 10)
    (folder / "models" / "ollama" / "blobs").mkdir(parents=True)  # row 378: the app's own models entry (R837)
    (folder / "models" / "ollama" / "blobs" / "w.bin").write_bytes(b"w")
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=folder)
    assert report["scope"] == "data-folder" and report["scope_reason"] is None
    assert not folder.exists() and report["left_untouched"] == []


def test_a_damaged_copy_of_a_plaintext_store_is_rewritten_whole(tmp_path):
    """Row 29: a copy of a store that is not known encrypted is never head-only, even when its page 1 no longer reads as SQLite."""
    folder = tmp_path / "OOS data"
    folder.mkdir()
    _plain_sqlite(folder / "open_omniscience.db")
    damaged = folder / "open_omniscience.damaged-20261114T101010Z.db"
    _plain_sqlite(damaged)
    with open(damaged, "r+b") as f:
        f.write(b"\x00" * 100)  # page 1 damaged: no longer the SQLite magic
    kept = os.open(damaged, os.O_RDONLY | getattr(os, "O_BINARY", 0))  # a read descriptor, never a second name (a copy with one is never written)
    size = damaged.stat().st_size
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=folder)
        after = read_at(kept, size, 0)
    finally:
        os.close(kept)
    assert report["encrypted_corpus"] is False
    assert b"plaintext-row" not in after


def test_the_lane_pools_close_after_the_salt_pages_and_before_the_passphrase(tmp_path, monkeypatch):
    """Row 28: closed first, a lane's last connection would write its log back while the salt is still on the disk."""
    import src.versioned.store as store

    folder = tmp_path / "OOS data"
    folder.mkdir()
    (folder / "wiki.db").write_bytes(b"S" * 8192)
    order = []
    real = crypto_erase._overwrite  # each write of its first page; Windows keeps the store's last pass for after the keys (row 1610)

    def overwrite(path, **kw):
        if path.name == "wiki.db" and "salt" not in order:
            order.append("salt")
        return real(path, **kw)

    monkeypatch.setattr(crypto_erase, "_overwrite", overwrite)
    monkeypatch.setattr(store, "dispose_all", lambda: order.append("dispose"))
    real_keys = crypto_erase._destroy_keys_folder
    monkeypatch.setattr(crypto_erase, "_destroy_keys_folder", lambda *a, **k: (order.append("keys"), real_keys(*a, **k))[1])
    crypto_erase.quick_crypto_erase(confirm=True, data_dir=folder)
    assert order[:3] == ["salt", "dispose", "keys"]


def _run_watcher(plan):
    from src.safety.uninstall import _WATCHER_SRC

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    subprocess.run([sys.executable, watcher_file(_WATCHER_SRC), str(dead.pid)], input=(json.dumps(plan) + "\n").encode("ascii"), check=True, timeout=60)


def test_the_watcher_keeps_a_lane_database_header_only(tmp_path):
    """Row 30: a lane file is an encrypted database with its own salt page; its body is never rewritten whole."""
    data = tmp_path / "OOS data"
    data.mkdir()
    lane = data / "wiki.db"
    sealed = os.urandom(16384)  # as an encrypted body looks: a readable one is overwritten in full (row 1610)
    lane.write_bytes(b"H" * 4096 + sealed)
    kept = tmp_path / "kept-lane"
    os.link(lane, kept)
    _run_watcher({"files": [], "venv": None, "app_folder": None, "wipe_data_dir": str(data), "audit_log": str(tmp_path / "a.log"),
                  "enc_names": ["wiki.db"]})
    assert not data.exists()
    body = kept.read_bytes()
    assert body[:4096] != b"H" * 4096 and body[4096:] == sealed


def test_the_watcher_in_a_folder_the_app_does_not_own_wipes_only_the_app_s_files(tmp_path):
    """R711: the plan's names decide, the folder, the operator's files and the app's common names stay, and the audit log gives a
    count, never the operator's file names (one of them not even UTF-8)."""
    from src.safety.uninstall import _app_only, _keys_spec

    home = tmp_path / "home"
    home.mkdir()
    (home / "open_omniscience.db").write_bytes(b"S" * 8192)
    (home / "app_settings.json.tmp").write_text("{}", encoding="utf-8")
    (home / "keys").mkdir()
    (home / "keys" / "custody_ed25519.pem").write_bytes(b"PRIVATE")
    (home / "session_state.json").write_text("{}", encoding="utf-8")
    (home / "thesis.odt").write_bytes(b"years of work")
    (home / "models").mkdir()
    (home / "models" / "mine.bin").write_bytes(b"weights")
    latin = None  # Windows names are UTF-16 and cannot carry a byte that is not UTF-8: there is no such name to meet there
    made_latin = False
    if os.name == "posix":
        latin = os.fsdecode(b"caf\xe9.txt")
        try:
            (home / latin).write_bytes(b"latin-1 name")
            made_latin = True
        except OSError as exc:
            # APFS (macOS) refuses a name that is not UTF-8 (EILSEQ), so an operator's file there cannot carry one: nothing for the
            # watcher to meet, and the rest of the folder is still what it is held to
            if exc.errno != errno.EILSEQ:
                raise
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    (home / "wiki_dumps").symlink_to(tmp_path)  # an app name that is a link: removed, never followed
    audit = tmp_path / "a.log"
    _run_watcher({"files": [], "venv": None, "app_folder": None, "wipe_data_dir": str(home), "audit_log": str(audit),
                  "app_only": _app_only({"broad": True, "reason": "home"}), "keys_spec": _keys_spec()})
    assert home.is_dir()
    left = sorted(os.listdir(home))
    assert "models" in left and "thesis.odt" in left and "keys" not in left
    assert latin is None or (latin in left) is made_latin  # the operator's non-UTF-8 name stays where the drive could hold one
    assert not {"open_omniscience.db", "app_settings.json.tmp", "session_state.json", "wiki_dumps"} & set(left)
    assert (home / "thesis.odt").read_bytes() == b"years of work"
    assert (home / "models" / "mine.bin").read_bytes() == b"weights"
    assert outside.read_bytes() == b"outside"
    log = audit.read_text(encoding="utf-8")
    assert "a folder it does not own (home)" in log and "thesis.odt" not in log


def test_the_uninstall_plan_reads_the_scope_and_hands_the_watcher_the_app_s_names(tmp_path, monkeypatch, fake_watcher_spawn, watcher_popen):
    from src.safety import uninstall

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    plan = uninstall.plan_uninstall(tmp_path / "src", wipe_data=True)
    assert plan["data_scope"]["broad"] is True and plan["data_scope"]["reason"] == "home"
    uninstall._default_spawn({**plan, "venv": None}, 1)
    assert "open_omniscience.db" in watcher_popen["plan"]["app_only"]["names"]
    assert set(watcher_popen["plan"]["enc_names"]) >= {"wiki.db", "law.db", "osm.db"}


def test_a_plaintext_database_step_one_could_not_unlink_is_rewritten_whole(tmp_path, monkeypatch):
    """Only an ENCRYPTED store's database skips a whole rewrite when its unlink failed (Windows, an open pool). A plaintext one
    (R817, row 392) is rewritten in full through the handle the erase kept on it, whether or not its unlink went through."""
    folder = tmp_path / "OOS data"
    folder.mkdir()
    main = folder / "open_omniscience.db"
    _plain_sqlite(main)
    kept = tmp_path / "kept"
    os.link(main, kept)
    calls = []
    if os.name == "posix" and os.unlink in os.supports_dir_fd:
        real_os_unlink = os.unlink

        def os_unlink(path, *a, **k):
            if path == "open_omniscience.db" and k.get("dir_fd") is not None and not calls:
                calls.append(path)
                raise PermissionError("held open")
            return real_os_unlink(path, *a, **k)

        scope_os(monkeypatch, crypto_erase, unlink=os_unlink, supports_dir_fd=os.supports_dir_fd | {os_unlink})
    else:
        real_unlink = Path.unlink

        def unlink(self, *a, **k):
            if self.name == "open_omniscience.db" and not calls:
                calls.append(self)
                raise PermissionError("held open")
            return real_unlink(self, *a, **k)

        monkeypatch.setattr(Path, "unlink", unlink)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=folder)
    if crypto_erase.plaintext_body_rewrite_supported():
        assert calls and b"plaintext-row" not in kept.read_bytes()
    else:  # Windows: the first-page fallback (R817 (4)); the rest was not overwritten, and the result says so and whether it went
        after = kept.read_bytes()
        assert calls and not after.startswith(b"SQLite format 3\0") and b"plaintext-row" in after
        st = report["plaintext_store"]
        assert st["state"] == "first_page" and crypto_erase.PLAIN_STORE_REST in crypto_erase.plaintext_store_sentences(report), st
        assert st["deleted"] is (not main.exists()), st


@sqlcipher_only
def test_an_encrypted_database_that_cannot_be_unlinked_at_all_loses_its_head_again_and_keeps_its_name(tmp_path, monkeypatch):
    """Row 627, the other half of the test below: the database is held open for the whole erase (Windows, a pool that stays open;
    see :func:`_held_and_undeletable`), so step 6 cannot unlink it either. Its head is still overwritten in step 1 and once more in
    step 6, its body is never rewritten whole, and the result says the file is left: never that it was deleted."""
    folder = tmp_path / "OOS data"
    folder.mkdir()
    main = folder / "open_omniscience.db"
    con = connect(main, key=_PW)
    con.execute("CREATE TABLE t(x)")
    con.executemany("INSERT INTO t VALUES (?)", [("row" * 50,)] * 200)
    con.commit()
    con.close()
    before = main.read_bytes()
    _held_and_undeletable(monkeypatch, main)
    heads = []
    real_overwrite = crypto_erase._overwrite

    def overwrite(path, *, head_bytes=None, zeros=False, **kw):
        if path.name == "open_omniscience.db":
            heads.append(head_bytes)
        return real_overwrite(path, head_bytes=head_bytes, zeros=zeros, **kw)

    monkeypatch.setattr(crypto_erase, "_overwrite", overwrite)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=folder)
    assert report["encrypted_corpus"] is True and report["corpus_encryption"] == "encrypted"
    assert "open_omniscience.db" in report["headers_destroyed"] and report["overwrite_failures"] == []
    assert None not in heads and heads.count(4096) == 4, "head passes only: three in step 1, and step 6 once more (its rewrite is the fourth)"
    assert [p.name for p in folder.iterdir()] == ["open_omniscience.db"]
    assert report["removed"] is False and report["removed_at_rmtree"] is False
    assert crypto_erase._NOT_REMOVED_SENTENCE in report["limit"]
    assert report["files_seen"] - report["files_wiped"] == 1
    after = main.read_bytes()
    assert after[:4096] != before[:4096] and len(after) == len(before)
    assert after[4096:] == before[4096:], "the body, noise without its key, is not rewritten"
    _salt_is_gone_from_the_file_left(main, before[:16], tmp_path)


def test_an_encrypted_database_step_one_could_not_unlink_loses_its_head_again_and_is_not_rewritten_whole(tmp_path, monkeypatch):
    """Step 6 (Windows, a pool closed after step 1): an encrypted store's database whose salt step 1 destroyed is overwritten at
    the head once more and unlinked, never rewritten whole (hours at corpus size). Row 627: the unlink is refused once, in step 1,
    by the stand-in below on every platform; nothing really holds the file (see :func:`_keyed_and_free`), so step 6 can unlink it."""
    folder = tmp_path / "OOS data"
    folder.mkdir()
    main = folder / "open_omniscience.db"
    con = connect(main, key=_PW)
    con.execute("CREATE TABLE t(x)")
    con.executemany("INSERT INTO t VALUES (?)", [("row" * 50,)] * 200)
    con.commit()
    con.close()
    _keyed_and_free(main, monkeypatch)
    body = main.read_bytes()[4096:]
    kept = tmp_path / "kept"
    os.link(main, kept)
    real_unlink = Path.unlink
    calls = []

    def unlink(self, *a, **k):
        if self.name == "open_omniscience.db" and not calls:
            calls.append(self)
            raise PermissionError("held open")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    heads = []
    real_overwrite = crypto_erase._overwrite

    def overwrite(path, *, head_bytes=None, zeros=False, **kw):
        if path.name == "open_omniscience.db":
            heads.append(head_bytes)
        return real_overwrite(path, head_bytes=head_bytes, zeros=zeros, **kw)

    monkeypatch.setattr(crypto_erase, "_overwrite", overwrite)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=folder)
    assert report["encrypted_corpus"] is True and calls
    assert not main.exists()
    assert None not in heads and heads.count(4096) >= 3, "head passes only, the last one in step 6"
    assert kept.read_bytes()[4096:] == body


def test_a_shared_keys_folder_without_pending_is_removed_once_empty(tmp_path):
    shared = tmp_path / "projects"
    shared.mkdir()
    (shared / "thesis.docx").write_bytes(b"x")
    (shared / "keys").mkdir()
    (shared / "keys" / "custody_ed25519.pem").write_bytes(b"PRIVATE")
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=shared)
    assert report["scope"] == "app-only" and not (shared / "keys").exists()
    assert report["left_common_names"] == []


@sqlcipher_only
@pytest.mark.skipif(sys.platform == "win32", reason="reads an open, unlinked WAL through a hard link (POSIX semantics)")
def test_in_a_shared_folder_every_copy_of_the_salt_and_every_key_of_the_app_s_is_destroyed(tmp_path, monkeypatch):
    """R715 condition 2: keeping to the app's names in a shared folder never keeps what opens the corpus. The database, its
    write-ahead log, a salvage copy beside it and the app's key files are all destroyed, read back through hard links."""
    shared = tmp_path / "projects"
    shared.mkdir()
    monkeypatch.setenv("OO_DATA_DIR", str(shared))
    (shared / "thesis.docx").write_bytes(b"years of work")
    db = shared / "open_omniscience.db"
    con = connect(db, key=_PW)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA wal_autocheckpoint=0")
        con.execute("CREATE TABLE t(x)")
        con.commit()
        _read_back(db)
        for _ in range(10):
            con.execute("CREATE TABLE IF NOT EXISTS u(x)")
            con.execute("INSERT INTO t VALUES (randomblob(3000))")
            con.commit()
        salt = db.read_bytes()[:16]
        salvage = shared / "open_omniscience.salvage-20261114T101010Z.db"
        salvage.write_bytes(db.read_bytes())
        (shared / "keys").mkdir()
        key = shared / "keys" / "custody_ed25519.pem"
        key.write_bytes(b"PRIVATE KEY " * 20)
        kept = {}
        for name, p in (("main", db), ("wal", db.with_name(db.name + "-wal"))):
            kept[name] = _Kept(p)
        # a key file with a name outside the keys folder is never written (R841): read back through a kept descriptor instead
        key_fd, key_size = os.open(key, os.O_RDONLY | getattr(os, "O_BINARY", 0)), key.stat().st_size
        # a copy with a second name is never written (security reads, row 402): read back through a kept descriptor instead
        salvage_fd, salvage_size = os.open(salvage, os.O_RDONLY | getattr(os, "O_BINARY", 0)), salvage.stat().st_size
        assert _salt_hits(kept["wal"].read_bytes(), salt), "the setup must put the salt in the log"

        try:
            report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=shared)
            salvage_after = read_at(salvage_fd, salvage_size, 0)
            key_after = read_at(key_fd, key_size, 0)
        finally:
            os.close(salvage_fd)
            os.close(key_fd)
    finally:
        con.close()

    assert report["scope"] == "app-only" and report["scope_reason"] == "shared_folder"
    assert report["overwrite_failures"] == []
    for name in ("main", "wal"):
        assert _salt_hits(kept[name].read_bytes(), salt) == [], f"a copy of the salt survived in the {name} file"
    assert _salt_hits(salvage_after, salt) == [], "a copy of the salt survived in the salvage file"
    assert b"PRIVATE KEY" not in key_after
    assert not db.exists() and not salvage.exists() and not key.exists()
    assert (shared / "thesis.docx").read_bytes() == b"years of work"


def test_an_unlistable_oos_data_folder_is_erased_app_only(tmp_path, monkeypatch):
    """R715 end to end: a folder the app chose that the scope question cannot list keeps everything but the app's own files."""
    from src.safety import data_scope

    folder = tmp_path / "OOS data"
    folder.mkdir()
    (folder / "open_omniscience.db").write_bytes(b"S" * 8192)
    (folder / "app_settings.json").write_text("{}", encoding="utf-8")
    (folder / "thesis.docx").write_bytes(b"years of work")

    def refuse(path):
        raise PermissionError(13, "denied", str(path))

    scope_os(monkeypatch, data_scope, scandir=refuse)  # only the scope question fails; the erase still walks the folder
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=folder)
    assert report["scope"] == "app-only" and report["scope_reason"] == "unlistable"
    assert folder.is_dir() and report["removed"] is False
    assert not (folder / "open_omniscience.db").exists() and not (folder / "app_settings.json").exists()
    assert (folder / "thesis.docx").read_bytes() == b"years of work"
    assert report["left_untouched"] == ["thesis.docx"]
