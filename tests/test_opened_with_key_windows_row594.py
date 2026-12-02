"""Row 594: on Windows, "read under a key" must still mean "this very file, now" (R819 (1)), as it does on POSIX.

Before this row, ``opened_with_key`` answered True on Windows for every identity ever read under a key until the pool disposal,
with no live handle behind it. A FAT or exFAT data drive numbers a file by its directory slot, so after the keyed file is closed
and deleted, a plaintext file the app never opened can carry the same identity, and the erase would call it encrypted. Now the
file at the path the key read must still carry the identity and be held open (an open that shares nothing is refused). The
Windows API is replaced here so the rule runs on Linux; the last test runs the real probe on the Windows leg.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
import sqlite3

import pytest

from tests.os_scope import scope_os


@pytest.fixture
def connect(monkeypatch):
    from src.database import connect as module

    monkeypatch.setattr(module, "_opened_with_key", set())
    monkeypatch.setattr(module, "_opened_plain", set())
    monkeypatch.setattr(module, "_keyed_path", {})
    return module


def _ident(path) -> tuple[int, int]:
    st = os.stat(path)
    return (st.st_dev, st.st_ino)


def _as_windows(monkeypatch, module, held: bool) -> list:
    asked: list = []

    def probe(path, ident):
        asked.append((path, ident))
        return held

    scope_os(monkeypatch, module, name="nt")
    monkeypatch.setattr(module, "_held_open_nt", probe)
    return asked


def test_a_keyed_read_whose_file_nothing_holds_any_more_is_not_evidence(connect, monkeypatch, tmp_path):
    store = tmp_path / "open_omniscience.db"
    store.write_bytes(b"\x00" * 64)
    connect._note_open(store, keyed=True)
    asked = _as_windows(monkeypatch, connect, held=False)
    assert connect.opened_with_key(_ident(store)) is False, "no handle open: the identity may be another file's by now"
    assert asked == [(os.path.abspath(store), _ident(store))], "the file at the path the key read is the one asked"


def test_a_keyed_read_of_a_file_still_held_is_evidence(connect, monkeypatch, tmp_path):
    store = tmp_path / "open_omniscience.db"
    store.write_bytes(b"\x00" * 64)
    connect._note_open(store, keyed=True)
    _as_windows(monkeypatch, connect, held=True)
    assert connect.opened_with_key(_ident(store)) is True


def test_a_plaintext_open_since_forgets_the_path(connect, monkeypatch, tmp_path):
    store = tmp_path / "open_omniscience.db"
    store.write_bytes(b"\x00" * 64)
    connect._note_open(store, keyed=True)
    connect._note_open(store, keyed=False)
    asked = _as_windows(monkeypatch, connect, held=True)
    assert connect.opened_with_key(_ident(store)) is False and asked == []
    assert connect._keyed_path == {}


def test_the_disposal_forgets_the_paths(connect, tmp_path):
    store = tmp_path / "open_omniscience.db"
    store.write_bytes(b"\x00" * 64)
    connect._note_open(store, keyed=True)
    connect.forget_keyed_reads()
    assert connect._keyed_path == {} and connect._opened_with_key == set()


def test_the_probe_refuses_a_file_that_is_not_the_one_read(connect, tmp_path):
    store = tmp_path / "open_omniscience.db"
    store.write_bytes(b"\x00" * 64)
    ident = _ident(store)
    other = tmp_path / "other.db"
    other.write_bytes(b"\x00" * 64)
    os.replace(other, store)
    assert _ident(store) != ident
    assert connect._held_open_nt(str(store), ident) is False, "another file at the path is never the one the key read"
    assert connect._held_open_nt(str(tmp_path / "gone.db"), ident) is False


@pytest.mark.skipif(os.name != "nt", reason="the probe asks a Windows API (CreateFileW with no sharing); POSIX lists descriptors")
def test_the_windows_probe_sees_an_open_connection_and_not_a_closed_one(connect, tmp_path):
    store = tmp_path / "open_omniscience.db"
    conn = sqlite3.connect(store)
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    ident = _ident(store)
    try:
        assert connect._held_open_nt(str(store), ident) is True, "a connection holds it"
    finally:
        conn.close()
    assert connect._held_open_nt(str(store), ident) is False, "nothing holds it once the connection is closed"
