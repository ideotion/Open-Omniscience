"""Restore copy hardening: each copy uses its own temporary file, and "verified" is said after re-reading the placed file.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
from pathlib import Path

import pytest

import src.backup.folder_backup as fb
from src.backup.folder_backup import (
    BackupItem,
    _atomic_copy,
    restore_folder_backup,
    write_folder_backup,
)
from src.safety.data_scope import shaped_match, shaped_spec
from tests.os_scope import scope_os

EN = "enwiki-latest-pages-articles.xml.bz2"
_CHUNK = 4096
_WAIT = 20.0


def _touch(p: Path, data: bytes) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def _parts(d: Path) -> list[Path]:
    return sorted(d.glob("*.oopart")) if d.exists() else []


class _TwoCopies:
    """Runs two copies of one file at once, in a fixed order: the first copy writes one chunk and waits; the second
    starts, writes one chunk and waits; the first then finishes; the second then stops or finishes."""

    def __init__(self, live: Path, *, second_finishes: bool) -> None:
        self.live = live
        self.second_finishes = second_finishes
        self.a_mid = threading.Event()
        self.b_mid = threading.Event()
        self.a_done = threading.Event()
        self.a_inode: int | None = None
        self.errors: list[BaseException] = []

    def _written(self) -> list[os.stat_result]:
        out = []
        for p in _parts(self.live):
            try:
                st = os.lstat(p)
            except FileNotFoundError:
                continue
            if st.st_size > 0:
                out.append(st)
        return out

    def stop_a(self) -> bool:
        if not self.a_mid.is_set():
            written = self._written()
            if written:
                self.a_inode = written[0].st_ino
                self.a_mid.set()
                assert self.b_mid.wait(_WAIT)
        return False

    def stop_b(self) -> bool:
        if not self.b_mid.is_set() and any(st.st_ino != self.a_inode for st in self._written()):
            self.b_mid.set()
            assert self.a_done.wait(_WAIT)
            return not self.second_finishes
        return False

    def run(self, first, second) -> tuple[object, object]:
        out: dict[str, object] = {}

        def go(name, fn, done=None):
            try:
                out[name] = fn()
            except BaseException as exc:  # noqa: BLE001 - reported by the test
                self.errors.append(exc)
                out[name] = exc
            finally:
                if done is not None:
                    done.set()
                if name == "a":
                    self.b_mid.set()  # never leave the second copy waiting

        ta = threading.Thread(target=go, args=("a", first, self.a_done))
        ta.start()
        assert self.a_mid.wait(_WAIT)
        tb = threading.Thread(target=go, args=("b", second))
        tb.start()
        ta.join(_WAIT)
        tb.join(_WAIT)
        assert not ta.is_alive() and not tb.is_alive()
        return out.get("a"), out.get("b")


@pytest.fixture
def small_chunks(monkeypatch):
    monkeypatch.setattr(fb, "_COPY_BUF", _CHUNK)


@pytest.mark.parametrize("second_finishes", [False, True])
def test_two_copies_of_one_file_at_once_end_with_one_whole_file(tmp_path, small_chunks, second_finishes):
    data = os.urandom(_CHUNK * 16)
    src = _touch(tmp_path / "src.bin", data)
    live = tmp_path / "live"
    dst = live / "file.bin"
    live.mkdir()
    run = _TwoCopies(live, second_finishes=second_finishes)
    ha, hb = hashlib.sha256(), hashlib.sha256()
    a, b = run.run(lambda: _atomic_copy(src, dst, should_stop=run.stop_a, digest=ha),
                   lambda: _atomic_copy(src, dst, should_stop=run.stop_b, digest=hb))
    assert run.errors == []
    assert a is True and b is second_finishes
    assert dst.read_bytes() == data  # whole, whichever copy placed it
    assert _parts(live) == []  # each copy removed only its own temporary file, and nothing is left


def _backup_with_one_dump(tmp_path: Path, data: bytes) -> Path:
    backup = tmp_path / "drive"
    write_folder_backup(backup, [BackupItem("wiki_dumps", EN, _touch(tmp_path / "src" / "a.bz2", data), len(data))])
    return backup


def test_two_restores_of_one_backup_at_once_end_with_one_whole_verified_file(tmp_path, small_chunks):
    data = os.urandom(_CHUNK * 16)
    backup = _backup_with_one_dump(tmp_path, data)
    live = tmp_path / "live" / "wiki_dumps"
    live.mkdir(parents=True)
    run = _TwoCopies(live, second_finishes=False)
    a, b = run.run(
        lambda: restore_folder_backup(backup, targets={"wiki_dumps": live}, should_stop=run.stop_a),
        lambda: restore_folder_backup(backup, targets={"wiki_dumps": live}, should_stop=run.stop_b),
    )
    assert run.errors == []
    assert isinstance(a, dict) and a["restored"] == 1 and a["restored_unverified"] == 0 and a["corrupt"] == []
    assert (live / EN).read_bytes() == data  # the file the first restore said was verified is whole
    assert _parts(live) == []


def _after_rename(monkeypatch, after) -> None:
    """The module under test's ``replace`` (only its own ``os`` name, R351) does something to the placed file just after
    the rename."""
    real = os.replace

    def replace(a, b):
        real(a, b)
        if not os.fspath(b).endswith((".json", ".oopart")):
            after(Path(b))

    scope_os(monkeypatch, fb, replace=replace)


def test_verified_is_said_only_after_re_reading_the_placed_file(tmp_path, monkeypatch):
    data = b"d" * 5000
    backup = _backup_with_one_dump(tmp_path, data)
    live = tmp_path / "live" / "wiki_dumps"

    def changed_in_place(p: Path) -> None:
        with open(p, "r+b") as f:  # the same file, other bytes, same size
            f.write(b"X")

    _after_rename(monkeypatch, changed_in_place)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 0
    assert [c["rel"] for c in res["corrupt"]] == [EN]
    assert not (live / EN).exists()  # this restore's own file, read back wrong: removed
    assert _parts(live) == []


def test_a_placed_file_another_writer_replaced_is_not_verified_and_not_removed(tmp_path, monkeypatch):
    data = b"d" * 5000
    backup = _backup_with_one_dump(tmp_path, data)
    live = tmp_path / "live" / "wiki_dumps"

    def replaced_by_another(p: Path) -> None:
        other = p.with_name("other-writer")
        other.write_bytes(b"o" * 5000)
        os.replace(other, p)

    _after_rename(monkeypatch, replaced_by_another)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 0
    assert [c["rel"] for c in res["corrupt"]] == [EN]
    assert (live / EN).read_bytes() == b"o" * 5000  # a file this restore did not make is never removed by it


def test_a_placed_file_another_writer_replaced_with_the_same_bytes_is_verified(tmp_path, monkeypatch):
    data = b"d" * 5000
    backup = _backup_with_one_dump(tmp_path, data)
    live = tmp_path / "live" / "wiki_dumps"

    def replaced_same(p: Path) -> None:
        other = p.with_name("other-writer")
        other.write_bytes(data)
        os.replace(other, p)

    _after_rename(monkeypatch, replaced_same)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 1 and res["corrupt"] == [] and res["restored_unverified"] == 0
    assert (live / EN).read_bytes() == data


def test_each_copy_names_its_own_temporary_file_with_the_usual_ending(tmp_path, monkeypatch):
    seen: list[str] = []
    real_open = os.open

    def open_(path, flags, *a, **kw):
        if os.fspath(path).endswith(".oopart"):
            seen.append(os.fspath(path))
            assert flags & os.O_EXCL and flags & os.O_CREAT
        return real_open(path, flags, *a, **kw)

    scope_os(monkeypatch, fb, open=open_)
    src = _touch(tmp_path / "src.bin", b"payload")
    dst = tmp_path / "live" / "file.bin"
    assert _atomic_copy(src, dst) is True
    dst.unlink()
    assert _atomic_copy(src, dst) is True
    assert len(seen) == 2 and seen[0] != seen[1]
    for name in seen:
        assert re.fullmatch(r"file\.bin\.[0-9a-f]{8}\.oopart", Path(name).name)


def test_a_file_already_at_a_temporary_name_is_never_touched(tmp_path):
    src = _touch(tmp_path / "src.bin", b"payload")
    dst = tmp_path / "live" / "file.bin"
    other = _touch(dst.with_name(dst.name + ".oopart"), b"another copy in progress")
    assert _atomic_copy(src, dst) is True
    assert other.read_bytes() == b"another copy in progress"
    assert dst.read_bytes() == b"payload"


@pytest.mark.parametrize("name", [EN + ".oopart", EN + ".0123abcd.oopart", EN + ".tmp.12.34"])
def test_the_erase_scope_still_recognises_each_temporary_name(name):
    for shared in (False, True):
        assert shaped_match(shaped_spec(shared=shared)["wiki_dumps"], name, "file") is not None


@pytest.mark.parametrize("name", [EN + ".0123abcd", EN + ".0123ABCD.oopart", EN + ".0123abc.oopart", EN + ".x.oopart"])
def test_the_erase_scope_takes_no_other_ending(name):
    assert shaped_match(shaped_spec(shared=False)["wiki_dumps"], name, "file") is None
