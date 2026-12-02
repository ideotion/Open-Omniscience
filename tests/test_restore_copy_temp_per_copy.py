"""Restore copy hardening: each copy uses its own temporary file, and a file is called verified only after it is read
again from its live name. A file is never overwritten or removed by a restore that did not place it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import threading
from pathlib import Path
from types import SimpleNamespace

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
    """Two copies of one file at the same time, each with its own temporary file, run in a fixed order so the test
    gives the same answer every time."""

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


@pytest.mark.parametrize("second_finishes", [False, True])
def test_two_restores_of_one_backup_at_once_place_one_whole_verified_file_and_never_overwrite(
        tmp_path, small_chunks, second_finishes):
    data = os.urandom(_CHUNK * 16)
    backup = _backup_with_one_dump(tmp_path, data)
    live = tmp_path / "live" / "wiki_dumps"
    live.mkdir(parents=True)
    run = _TwoCopies(live, second_finishes=second_finishes)
    a, b = run.run(
        lambda: restore_folder_backup(backup, targets={"wiki_dumps": live}, should_stop=run.stop_a),
        lambda: restore_folder_backup(backup, targets={"wiki_dumps": live}, should_stop=run.stop_b),
    )
    assert run.errors == []
    assert isinstance(a, dict) and isinstance(b, dict)
    assert a["restored"] == 1 and a["restored_unverified"] == 0 and a["corrupt"] == []
    assert b["restored"] == 0
    if second_finishes:
        assert b["skipped"] == 1  # the second copy found the file placed and kept it, never overwrote it
    else:
        assert b["stopped"] is True
    assert (live / EN).read_bytes() == data
    assert _parts(live) == []


def test_a_file_that_appears_at_the_live_name_during_the_copy_is_never_overwritten(tmp_path, small_chunks):
    data = os.urandom(_CHUNK * 8)
    backup = _backup_with_one_dump(tmp_path, data)
    live = tmp_path / "live" / "wiki_dumps"
    live.mkdir(parents=True)

    def stop() -> bool:
        if _parts(live) and not (live / EN).exists():
            (live / EN).write_bytes(b"someone else's file")
        return False

    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, should_stop=stop)
    assert res["restored"] == 0 and res["skipped"] == 1
    assert (live / EN).read_bytes() == b"someone else's file"
    assert _parts(live) == []


def _rotted_backup(tmp_path: Path) -> Path:
    data = b"d" * 5000
    backup = _backup_with_one_dump(tmp_path, data)
    member = next(p for p in backup.rglob(EN))
    member.write_bytes(b"X" + data[1:])  # the member on the drive no longer matches its recorded checksum
    return backup


def _record_placements(monkeypatch, live: Path) -> list[tuple[str, list[str]]]:
    """Every rename or link the module makes, with what the live folder held just before it."""
    seen: list[tuple[str, list[str]]] = []

    def wrap(real):
        def call(a, b, *rest, **kw):
            seen.append((Path(b).name, sorted(n.name for n in live.iterdir()) if live.exists() else []))
            return real(a, b, *rest, **kw)
        return call

    scope_os(monkeypatch, fb, link=wrap(os.link), replace=wrap(os.replace), rename=wrap(os.rename))
    return seen


def test_a_member_that_does_not_match_its_checksum_never_appears_at_the_live_name(tmp_path, monkeypatch):
    backup = _rotted_backup(tmp_path)
    live = tmp_path / "live" / "wiki_dumps"
    seen = _record_placements(monkeypatch, live)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 0 and res["corrupt_refused"] == 1 and res["incomplete"] is True
    assert [name for name, _ in seen if name == EN] == []  # never renamed or linked to its live name
    assert list(live.iterdir()) == []


def test_a_mismatching_member_is_refused_and_refused_again_when_the_read_again_cannot_open(tmp_path, monkeypatch):
    backup = _rotted_backup(tmp_path)
    live = tmp_path / "live" / "wiki_dumps"

    def refuse(*a, **k):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(fb, "open_regular_fd", refuse)
    monkeypatch.setattr(fb, "time", SimpleNamespace(sleep=lambda s: None))
    r1 = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert r1["restored"] == 0 and r1["corrupt_refused"] == 1 and r1["incomplete"] is True
    assert not (live / EN).exists()
    monkeypatch.undo()
    r2 = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert r2["skipped"] == 0 and r2["corrupt_refused"] == 1 and r2["incomplete"] is True
    assert not (live / EN).exists()


def _after_placing(monkeypatch, after) -> None:
    """Runs ``after`` on the file just after it takes its live name (the module's own ``os`` name only, R351)."""

    def wrap(real):
        def call(a, b, *rest, **kw):
            out = real(a, b, *rest, **kw)
            if not os.fspath(b).endswith((".json", ".oopart")):
                after(Path(b))
            return out
        return call

    scope_os(monkeypatch, fb, link=wrap(os.link), replace=wrap(os.replace), rename=wrap(os.rename))


def test_a_file_whose_bytes_change_after_placing_is_not_verified_and_never_removed(tmp_path, monkeypatch):
    data = b"d" * 5000
    backup = _backup_with_one_dump(tmp_path, data)
    live = tmp_path / "live" / "wiki_dumps"

    def write_other_bytes(p: Path) -> None:
        with open(p, "r+b") as f:
            f.write(b"X")

    _after_placing(monkeypatch, write_other_bytes)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 0 and res["corrupt_refused"] == 0
    assert res["changed_after_placing"] == 1 and [c["rel"] for c in res["changed_after_placing_list"]] == [EN]
    assert res["incomplete"] is True
    assert (live / EN).read_bytes() == b"X" + data[1:]  # left as found: a restore removes nothing it read again
    assert _parts(live) == []


def test_a_file_put_at_the_live_name_by_another_writer_after_placing_is_never_removed(tmp_path, monkeypatch):
    data = b"d" * 5000
    backup = _backup_with_one_dump(tmp_path, data)
    live = tmp_path / "live" / "wiki_dumps"

    def another_writer(p: Path) -> None:
        other = p.with_name("other-writer")
        other.write_bytes(b"o" * 5000)
        os.replace(other, p)

    _after_placing(monkeypatch, another_writer)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 0 and res["changed_after_placing"] == 1 and res["incomplete"] is True
    assert (live / EN).read_bytes() == b"o" * 5000


def test_a_file_another_writer_put_there_with_the_same_bytes_is_verified(tmp_path, monkeypatch):
    data = b"d" * 5000
    backup = _backup_with_one_dump(tmp_path, data)
    live = tmp_path / "live" / "wiki_dumps"

    def same_bytes(p: Path) -> None:
        other = p.with_name("other-writer")
        other.write_bytes(data)
        os.replace(other, p)

    _after_placing(monkeypatch, same_bytes)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 1 and res["corrupt"] == [] and res["restored_unverified"] == 0
    assert res["changed_after_placing"] == 0 and res["placed_not_read_back"] == 0 and res["incomplete"] is False
    assert (live / EN).read_bytes() == data


def test_a_file_gone_after_placing_is_placed_not_read_back(tmp_path, monkeypatch):
    backup = _backup_with_one_dump(tmp_path, b"d" * 5000)
    live = tmp_path / "live" / "wiki_dumps"
    _after_placing(monkeypatch, lambda p: p.unlink())
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 0 and res["placed_not_read_back"] == 1 and res["incomplete"] is True
    assert res["placed_not_read_back_list"] == [{"category": "wiki_dumps", "rel": EN, "why": "vanished"}]


def test_a_file_that_cannot_be_read_again_is_tried_four_times_then_left_in_place(tmp_path, monkeypatch):
    data = b"d" * 5000
    backup = _backup_with_one_dump(tmp_path, data)
    live = tmp_path / "live" / "wiki_dumps"
    calls: list[str] = []
    pauses: list[float] = []

    def refuse(path, *a, **k):
        calls.append(os.fspath(path))
        raise PermissionError(13, "in use")

    monkeypatch.setattr(fb, "open_regular_fd", refuse)
    monkeypatch.setattr(fb, "time", SimpleNamespace(sleep=pauses.append))
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert len(calls) == 4 and pauses == [0.05, 0.1, 0.2] and sum(pauses) < 0.5
    assert res["restored"] == 0 and res["placed_not_read_back"] == 1 and res["incomplete"] is True
    assert res["placed_not_read_back_list"][0]["why"] == "unreadable"
    assert (live / EN).read_bytes() == data  # it matched its checksum before it took its name: left in place


def test_a_read_again_that_succeeds_on_a_later_try_is_verified(tmp_path, monkeypatch):
    data = b"d" * 5000
    backup = _backup_with_one_dump(tmp_path, data)
    live = tmp_path / "live" / "wiki_dumps"
    real = fb.open_regular_fd
    calls: list[int] = []

    def flaky(path, *a, **k):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError(13, "in use")
        return real(path, *a, **k)

    monkeypatch.setattr(fb, "open_regular_fd", flaky)
    monkeypatch.setattr(fb, "time", SimpleNamespace(sleep=lambda s: None))
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 1 and res["placed_not_read_back"] == 0 and len(calls) == 3


def test_no_replace_never_overwrites_and_removes_its_own_temporary_file(tmp_path):
    src = _touch(tmp_path / "src.bin", b"payload")
    dst = _touch(tmp_path / "live" / "file.bin", b"already here")
    with pytest.raises(fb.AlreadyPresent):
        _atomic_copy(src, dst, no_replace=True)
    assert dst.read_bytes() == b"already here" and _parts(dst.parent) == []


@pytest.mark.skipif(os.name == "nt", reason="the hard-link placement is the POSIX path")
def test_without_hard_links_the_placement_falls_back_and_still_refuses_a_name_that_is_there(tmp_path, monkeypatch):
    def no_links(*a, **k):
        raise OSError(errno.EPERM, "no hard links here")

    scope_os(monkeypatch, fb, link=no_links)
    src = _touch(tmp_path / "src.bin", b"payload")
    dst = tmp_path / "live" / "file.bin"
    assert _atomic_copy(src, dst, no_replace=True) is True
    assert dst.read_bytes() == b"payload"
    with pytest.raises(fb.AlreadyPresent):
        _atomic_copy(src, dst, no_replace=True)
    assert _parts(dst.parent) == []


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
