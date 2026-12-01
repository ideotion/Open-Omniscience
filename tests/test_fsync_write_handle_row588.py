"""Row 588: a file is flushed to disk through a handle opened for writing, because Windows refuses fsync on a read-only one.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

On Windows, ``os.fsync`` on a descriptor opened read-only fails with EBADF (``FlushFileBuffers`` needs write access).
Two flushes did exactly that, so every backup import failed there: the seal of a plaintext staged corpus
(``staged_key.seal_plaintext``) and the import's safety-net copy (``connect.verified_store_copy`` through
``_fsync_file``, R830). These tests replace ``os.fsync``, as the two modules see it, with one that refuses a read-only descriptor the way Windows
does, so they fail on Linux and macOS too when a flush goes back to a read-only handle. On Windows, where ``fcntl`` is
missing, the real ``os.fsync`` makes the same refusal itself.
"""

from __future__ import annotations

import errno
import os
import sqlite3

import pytest

from tests.os_scope import scope_os

try:
    import fcntl
except ImportError:  # Windows: the real os.fsync refuses a read-only handle by itself
    fcntl = None  # type: ignore[assignment]

_PW = "correct horse battery staple"


def _windows_like_fsync(real, seen: list[int]):  # noqa: ANN001, ANN202
    def fsync(fd):  # noqa: ANN001, ANN202
        fd = fd if isinstance(fd, int) else fd.fileno()
        if fcntl is not None and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
            raise OSError(errno.EBADF, "Bad file descriptor (fsync on a read-only handle, as on Windows)")
        seen.append(fd)
        return real(fd)

    return fsync


@pytest.fixture()
def windows_fsync(monkeypatch):
    """The Windows-like ``fsync`` as the two modules under test see it, never for the whole process (R351, ``scope_os``)."""
    from src.backup import staged_key
    from src.database import connect as connect_module

    seen: list[int] = []
    fake = _windows_like_fsync(os.fsync, seen)
    for module in (staged_key, connect_module):
        scope_os(monkeypatch, module, fsync=fake)
    return seen


def test_the_stand_in_refuses_a_read_only_handle_and_takes_a_writable_one(tmp_path):
    """The guard is not vacuous: a read-only flush fails under it, a read-write one passes."""
    seen: list[int] = []
    fsync = _windows_like_fsync(os.fsync, seen)
    f = tmp_path / "f.bin"
    f.write_bytes(b"x" * 10)
    with open(f, "r+b") as fh:
        fsync(fh.fileno())
    assert seen
    if fcntl is None:
        pytest.skip("Windows: the real os.fsync is the refusal")
    with open(f, "rb") as fh, pytest.raises(OSError) as err:
        fsync(fh.fileno())
    assert err.value.errno == errno.EBADF


def test_sealing_a_plaintext_staged_corpus_flushes_through_a_writable_handle(tmp_path, windows_fsync):
    pytest.importorskip("sqlcipher3")
    from src.backup import staged_key

    p = tmp_path / "member.db"
    con = sqlite3.connect(p)
    con.executescript("CREATE TABLE articles(id INTEGER PRIMARY KEY, content TEXT);")
    con.executemany("INSERT INTO articles(content) VALUES(?)", [(f"body {i}",) for i in range(50)])
    con.commit()
    con.close()
    staged_key.seal_plaintext(p)  # raised OSError(EBADF) before row 588
    try:
        assert windows_fsync, "the sealed copy was never flushed"
        c = staged_key.open_staged(p)
        try:
            assert c.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 50
        finally:
            c.close()
    finally:
        staged_key.forget(p)


def test_the_import_safety_net_is_flushed_through_a_writable_handle(tmp_path, windows_fsync):
    from src.database.connect import (
        connect,
        get_passphrase,
        have_driver,
        set_passphrase,
        verified_store_copy,
    )

    if not have_driver():
        pytest.skip("sqlcipher3 not installed")
    before = get_passphrase()
    set_passphrase(_PW)
    try:
        live = tmp_path / "live.db"
        con = connect(live, key=_PW, check_same_thread=False)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE articles(id INTEGER PRIMARY KEY, content TEXT)")
            con.executemany("INSERT INTO articles VALUES(?,?)", [(i, f"body {i} " * 50) for i in range(100)])
            con.commit()
        finally:
            con.close()
        net = tmp_path / "net.db"
        facts = verified_store_copy(live, net)  # raised OSError(EBADF) before row 588
        assert facts is not None and facts["read_back"] is True
        assert net.read_bytes() == live.read_bytes()
        assert windows_fsync, "the safety net was never flushed"
    finally:
        set_passphrase(before)


def test_fsync_file_flushes_through_a_writable_handle(tmp_path, windows_fsync):
    """The helper itself, whatever calls it."""
    from src.database.connect import _fsync_file

    f = tmp_path / "copy.db"
    f.write_bytes(b"\0" * 4096)
    _fsync_file(f)
    assert windows_fsync


_FAKE_O_BINARY = 0x40000000  # stands in for Windows' O_BINARY where the platform has none; the recording open strips it again


def test_the_safety_net_copy_is_written_in_binary_mode(tmp_path, monkeypatch):
    """On Windows a descriptor opened without O_BINARY is in text mode, and os.write turns each LF byte into CR LF: the
    safety-net copy came out larger than the store and was refused on size (seen on windows-latest, run 46622723194). Off
    Windows, the module under test is handed an O_BINARY of its own and the open that makes the copy must ask for it."""
    import src.database.connect as connect_module

    real_open = os.open
    asked: list[tuple[str, int]] = []

    def recording_open(path, flags, *a, **kw):  # noqa: ANN001, ANN002, ANN003, ANN202
        asked.append((os.fspath(path), flags))
        return real_open(path, flags & ~_FAKE_O_BINARY if not hasattr(os, "O_BINARY") else flags, *a, **kw)

    if not hasattr(os, "O_BINARY"):
        # O_BINARY is passed as **{...} because this branch runs only where os lacks it, which the attribute check in
        # test_os_scope_helper would otherwise read as a typo
        scope_os(monkeypatch, connect_module, open=recording_open, **{"O_BINARY": _FAKE_O_BINARY})
    else:
        scope_os(monkeypatch, connect_module, open=recording_open)
    binary = connect_module.os.O_BINARY
    src = tmp_path / "store.db"
    payload = bytes(range(256)) * 64 + b"\n\r\n\n"  # every byte value, LF and CR LF among them
    src.write_bytes(payload)
    dest = tmp_path / "copy.db"
    fd = real_open(src, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        connect_module._copy_fd(src, fd, dest, chunk=4096, use_sendfile=False)
    finally:
        os.close(fd)
    made = [flags for path, flags in asked if path == os.fspath(dest)]
    assert made and all(flags & binary for flags in made), "the copy was opened without O_BINARY"
    assert dest.read_bytes() == payload
