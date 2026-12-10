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
from src.backup import hf_layout as H
from src.backup.folder_backup import (
    BackupItem,
    _atomic_copy,
    restore_folder_backup,
    write_folder_backup,
)
from src.backup.import_queue import ImportQueueManager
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
    """Runs two copies of one file in a fixed order, so the rules are checked the same way every time: each copy uses
    its own temporary file, and a placed file is never overwritten."""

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
def test_each_copy_uses_its_own_temporary_file_and_the_placed_file_is_whole(tmp_path, small_chunks, second_finishes):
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
def test_a_restore_never_overwrites_a_placed_file_and_each_copy_uses_its_own_temporary_file(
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


def test_a_member_that_does_not_match_is_refused_before_placing_on_every_run(tmp_path, monkeypatch):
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
            if Path(b).name != fb.MANIFEST_NAME and not os.fspath(b).endswith(".oopart"):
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


# --------------------------------------------------------------------------- #
# The model cache's record keeps a file that was placed but not verified
# --------------------------------------------------------------------------- #
_REPO = "models--org--m"
_REV = "0123456789abcdef0123456789abcdef01234567"
_SNAP = f"{_REPO}/snapshots/{_REV}"


def _hf_backup(tmp_path: Path) -> Path:
    """A model-cache backup written by the backup itself, so each file carries its recorded checksum."""
    bk = tmp_path / "bk"
    files = {f"hub/{_SNAP}/config.json": b'{"architectures": ["X"]}', f"hub/{_SNAP}/tokenizer.json": b"{}",
             f"hub/{_REPO}/refs/main": _REV.encode()}
    items = [BackupItem("hf_models", rel, _touch(tmp_path / "hf-src" / rel, data), len(data)) for rel, data in files.items()]
    write_folder_backup(bk, items)
    return bk


@pytest.mark.parametrize(("after", "why"), [
    (lambda p: p.write_bytes(b'{"other": 1}'), "changed-after-placing"),  # H.HF_CHANGED_AFTER_PLACING
    (None, "not-read-back"),  # H.HF_NOT_READ_BACK
])
def test_a_model_file_placed_but_not_verified_stays_on_the_models_record(tmp_path, monkeypatch, after, why):
    bk = _hf_backup(tmp_path)
    live = tmp_path / "live-hub"
    live.mkdir()
    if after is not None:
        def hook(p: Path) -> None:
            if p.name == "tokenizer.json":
                after(p)
        _after_placing(monkeypatch, hook)
    else:
        real = fb.open_regular_fd

        def refuse(path, *a, **k):
            if Path(path).name == "tokenizer.json":
                raise PermissionError(13, "in use")
            return real(path, *a, **k)

        monkeypatch.setattr(fb, "open_regular_fd", refuse)
        monkeypatch.setattr(fb, "time", SimpleNamespace(sleep=lambda s: None))
    res = restore_folder_backup(bk, categories=["hf_models"], targets={"hf_models": live})
    assert res["incomplete"] is True and res["hf_record_failed"] == 0
    assert (live / _SNAP / "tokenizer.json").is_file()  # on the disk, and still on the record
    gaps = H.hf_record_gaps(live / _REPO)
    assert gaps == [{"file": "tokenizer.json", "why": why}]
    H.record_hf_left_out(live, [])  # a later write of the record keeps it while the file is on the disk
    assert H.hf_record_gaps(live / _REPO) == gaps
    H.hf_clear_record(live / _REPO)  # what a download of the model does
    assert H.hf_record_gaps(live / _REPO) == []


# --------------------------------------------------------------------------- #
# Temporary names for long member names, and a name this system cannot hold
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("n", [240, 247, 255])
@pytest.mark.parametrize("unit", ["c", "\u00e9", "\u20ac", "\U0001f600"])
def test_the_temporary_name_fits_for_every_name_length(tmp_path, n, unit):
    k = len(unit.encode("utf-8"))
    name = unit * ((n - 5) // k) + "x" * ((n - 5) % k) + ".json"
    assert len(name.encode("utf-8")) == n
    tmp = fb._temp_for(tmp_path / name)
    raw = tmp.name.encode("utf-8")  # decodes and encodes back: never cut inside a character
    assert len(raw) <= 255 and re.fullmatch(r".*\.[0-9a-f]{8}\.oopart", tmp.name, flags=re.S)
    assert name.startswith(tmp.name[: -len(".00000000.oopart")])
    src = _touch(tmp_path / "src.bin", b"payload")
    assert _atomic_copy(src, tmp_path / "live" / name, no_replace=True) is True
    assert (tmp_path / "live" / name).read_bytes() == b"payload" and _parts(tmp_path / "live") == []


@pytest.mark.parametrize("unit", ["c", "\u00e9"])
def test_a_model_file_with_a_long_name_is_restored(tmp_path, unit):
    stem = unit * (240 // len(unit.encode("utf-8")))
    snap = tmp_path / "backup" / "hf_models" / "hub" / "models--a--b" / "snapshots" / ("0" * 40)
    _touch(snap / (stem + ".json"), b"{}")
    _touch(snap / "config.json", b"{}")
    live = tmp_path / "live" / "hf_models"
    res = restore_folder_backup(tmp_path / "backup", categories=["hf_models"], targets={"hf_models": live})
    assert res["restored"] == 2 and res["unread_total"] == 0
    assert (live / "models--a--b" / "snapshots" / ("0" * 40) / (stem + ".json")).read_bytes() == b"{}"


def test_a_name_this_system_cannot_hold_leaves_that_member_out_and_the_restore_goes_on(tmp_path, monkeypatch):
    backup = tmp_path / "drive"
    src = tmp_path / "src"
    other = "aawiki-latest-pages-articles.xml.bz2"
    write_folder_backup(backup, [BackupItem("wiki_dumps", EN, _touch(src / "a", b"a" * 10), 10),
                                 BackupItem("wiki_dumps", other, _touch(src / "b", b"b" * 10), 10)])
    real = fb._temp_for

    def too_long(dst: Path) -> Path:
        return dst.with_name("n" * 300 + ".oopart") if dst.name == EN else real(dst)

    monkeypatch.setattr(fb, "_temp_for", too_long)
    live = tmp_path / "live" / "wiki_dumps"
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 1 and res["unread_total"] == 1 and res["incomplete"] is True
    assert res["unread"] == [{"category": "wiki_dumps", "rel": EN, "why": fb.UNREAD_NAME}]
    assert (live / other).is_file() and not (live / EN).exists()


# --------------------------------------------------------------------------- #
# Leftover temporary files are counted; a restore that was not handed the restore lock removes none (row 731)
# --------------------------------------------------------------------------- #
def test_leftover_temporary_files_beside_the_copies_are_counted_and_kept(tmp_path):
    backup = _backup_with_one_dump(tmp_path, b"d" * 100)
    live = tmp_path / "live" / "wiki_dumps"
    old = _touch(live / (EN + ".0123abcd.oopart"), b"x" * 7)
    fixed = _touch(live / (EN + ".oopart"), b"y" * 3)
    elsewhere = _touch(tmp_path / "live" / "unvisited" / "z.0123abcd.oopart", b"z")
    os.symlink(elsewhere, live / "link.oopart")
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 1
    assert res["leftover_temps"] == 2 and res["leftover_temp_bytes"] == 10  # links never counted, nothing removed
    assert old.exists() and fixed.exists() and (live / "link.oopart").is_symlink()


@pytest.mark.skipif(os.name == "nt", reason="the hard-link placement is the POSIX path: Windows renames, leaving no temp name")
def test_a_temporary_name_that_cannot_be_removed_after_placing_is_counted(tmp_path, monkeypatch):
    backup = _backup_with_one_dump(tmp_path, b"d" * 100)
    live = tmp_path / "live" / "wiki_dumps"
    tries: list[str] = []
    real = os.unlink

    def stuck(path, *a, **k):
        if os.fspath(path).endswith(".oopart"):
            tries.append(os.fspath(path))
            raise PermissionError(13, "in use")
        return real(path, *a, **k)

    scope_os(monkeypatch, fb, unlink=stuck)
    monkeypatch.setattr(fb, "time", SimpleNamespace(sleep=lambda s: None))
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 1 and len(tries) == 3
    assert res["leftover_temps"] == 1 and res["leftover_temp_bytes"] == 100


# --------------------------------------------------------------------------- #
# Placement details
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(os.name == "nt", reason="the hard-link placement is the POSIX path")
def test_the_placement_link_never_follows_a_link(tmp_path, monkeypatch):
    calls: list[dict] = []
    real = os.link

    def link(a, b, **kw):
        calls.append(kw)
        return real(a, b, **kw)

    scope_os(monkeypatch, fb, link=link)
    src = _touch(tmp_path / "src.bin", b"payload")
    assert _atomic_copy(src, tmp_path / "live" / "f.bin", no_replace=True) is True
    assert calls == [{"follow_symlinks": False}]


@pytest.mark.skipif(os.name == "nt", reason="the hard-link placement is the POSIX path")
def test_where_the_link_argument_is_not_available_the_plain_link_places_the_file(tmp_path, monkeypatch):
    real = os.link

    def link(a, b, **kw):
        if kw:
            raise NotImplementedError("follow_symlinks unavailable on this platform")
        return real(a, b)

    scope_os(monkeypatch, fb, link=link)
    src = _touch(tmp_path / "src.bin", b"payload")
    assert _atomic_copy(src, tmp_path / "live" / "f.bin", no_replace=True) is True
    assert (tmp_path / "live" / "f.bin").read_bytes() == b"payload"


def test_on_windows_a_folder_at_the_live_name_counts_as_present(tmp_path, monkeypatch):
    def rename(a, b):
        if os.path.lexists(b):
            raise PermissionError(13, "access is denied")  # what Windows answers for a folder at the name
        raise PermissionError(13, "in use")

    scope_os(monkeypatch, fb, name="nt", rename=rename)
    tmp = _touch(tmp_path / "f.bin.0123abcd.oopart", b"x")
    (tmp_path / "f.bin").mkdir()
    with pytest.raises(fb.AlreadyPresent):
        fb._place_new(tmp, tmp_path / "f.bin")
    with pytest.raises(PermissionError):  # nothing at the name: the failure is not taken for a present file
        fb._place_new(tmp, tmp_path / "g.bin")


def test_a_stop_during_the_read_again_is_placed_not_read_back_and_never_restored(tmp_path):
    data = b"d" * (_CHUNK * 4)
    backup = _backup_with_one_dump(tmp_path, data)
    live = tmp_path / "live" / "wiki_dumps"

    def stop() -> bool:
        return (live / EN).exists()  # only once the file has its live name, i.e. during the read again

    res = restore_folder_backup(backup, targets={"wiki_dumps": live}, should_stop=stop)
    assert res["stopped"] is True and res["restored"] == 0
    assert res["placed_not_read_back_list"] == [{"category": "wiki_dumps", "rel": EN, "why": "stopped"}]
    assert res["placed_not_read_back_by_why"] == {"stopped": 1}
    assert (live / EN).read_bytes() == data


# --------------------------------------------------------------------------- #
# The queue summary carries the new fields
# --------------------------------------------------------------------------- #
class _FakeJob:
    def __init__(self, progress: dict) -> None:
        self._st = {"state": "done", "progress": progress}

    def start(self, *a, **kw):
        return self._st

    def status(self):
        return dict(self._st)

    def cancel(self):
        pass


def test_the_queue_summary_carries_what_was_placed_but_not_verified_and_the_leftovers(tmp_path, monkeypatch):
    progress = {
        "restored": 1, "skipped": 0, "incomplete": True,
        "changed_after_placing": 1, "changed_after_placing_list": [{"category": "wiki_dumps", "rel": EN}],
        "placed_not_read_back": 2,
        "placed_not_read_back_list": [{"category": "wiki_dumps", "rel": "a", "why": "unreadable"},
                                      {"category": "wiki_dumps", "rel": "b", "why": "stopped"}],
        "placed_not_read_back_by_why": {"unreadable": 1, "stopped": 1},
        "leftover_temps": 3, "leftover_temp_bytes": 30,
    }
    monkeypatch.setattr("src.backup.folder_backup.get_folder_manager", lambda: _FakeJob(progress))
    out = ImportQueueManager(state_path=tmp_path / "q.json")._run_blobs({"path": str(tmp_path), "categories": []})
    for k, v in progress.items():
        if k not in ("restored", "skipped", "incomplete"):
            assert out[k] == v, k
    assert out["incomplete"] is True


# --------------------------------------------------------------------------- #
# The model record when a restore is killed between placing and reading again
# --------------------------------------------------------------------------- #
class _Killed(BaseException):
    """Stands in for the process dying: nothing after it runs, the end-of-run record write included."""


def _kill_at_first_read_again(monkeypatch) -> None:
    def killed(*a, **k):
        raise _Killed()

    monkeypatch.setattr(fb, "_read_back", killed)


def _placed_model_files(live: Path) -> list[str]:
    where = {"config.json": live / _SNAP / "config.json", "tokenizer.json": live / _SNAP / "tokenizer.json",
             "refs/main": live / _REPO / "refs" / "main"}
    return [k for k, v in where.items() if v.is_file()]


def _gaps(live: Path) -> dict[str, str]:
    return {g["file"]: g["why"] for g in H.hf_record_gaps(live / _REPO)}


def test_a_restore_killed_after_placing_leaves_the_placed_file_on_the_models_record(tmp_path, monkeypatch):
    bk = _hf_backup(tmp_path)
    live = tmp_path / "live-hub"
    live.mkdir()
    _kill_at_first_read_again(monkeypatch)
    with pytest.raises(_Killed):
        restore_folder_backup(bk, categories=["hf_models"], targets={"hf_models": live})
    placed = _placed_model_files(live)
    assert len(placed) == 1  # one file placed, then the process died before reading it again
    gaps = _gaps(live)
    assert gaps[placed[0]] == "not-yet-verified"  # H.HF_NOT_YET_VERIFIED, kept while the file is on the disk
    assert set(gaps) == {"config.json", "tokenizer.json", "refs/main"}  # the rest were never reached


def test_a_restore_that_ends_leaves_no_not_yet_verified_entry(tmp_path):
    bk = _hf_backup(tmp_path)
    live = tmp_path / "live-hub"
    live.mkdir()
    res = restore_folder_backup(bk, categories=["hf_models"], targets={"hf_models": live})
    assert res["restored"] == 3 and res["incomplete"] is False
    assert _gaps(live) == {}


def test_a_file_already_there_never_gains_an_entry_even_when_the_restore_is_killed(tmp_path, monkeypatch):
    bk = _hf_backup(tmp_path)
    live = tmp_path / "live-hub"
    _touch(live / _SNAP / "config.json", b'{"architectures": ["X"]}')  # there before the restore
    _touch(live / _SNAP / "tokenizer.json", b"{}")
    res = restore_folder_backup(bk, categories=["hf_models"], targets={"hf_models": live})
    assert res["skipped"] == 2 and _gaps(live) == {}
    (live / _SNAP / "tokenizer.json").unlink()
    _kill_at_first_read_again(monkeypatch)
    with pytest.raises(_Killed):
        restore_folder_backup(bk, categories=["hf_models"], targets={"hf_models": live})
    gaps = _gaps(live)
    assert "config.json" not in gaps  # already there: never on the record
    assert gaps.get("tokenizer.json") == "not-yet-verified"


def test_a_later_restore_that_skips_a_file_never_verified_keeps_it_on_the_record(tmp_path, monkeypatch):
    bk = _hf_backup(tmp_path)
    live = tmp_path / "live-hub"
    live.mkdir()
    with monkeypatch.context() as m:
        m.setattr(fb, "_read_back", lambda *a, **k: (_ for _ in ()).throw(_Killed()))
        with pytest.raises(_Killed):
            restore_folder_backup(bk, categories=["hf_models"], targets={"hf_models": live})
    placed = _placed_model_files(live)
    res = restore_folder_backup(bk, categories=["hf_models"], targets={"hf_models": live})
    assert res["skipped"] == 1  # the file the killed restore placed is there now: kept, never read again
    assert _gaps(live) == {placed[0]: "not-yet-verified"}


# --------------------------------------------------------------------------- #
# A temporary name that is taken, and folders made for a member that is given up
# --------------------------------------------------------------------------- #
def test_a_taken_temporary_name_draws_a_new_one(tmp_path, monkeypatch):
    src = _touch(tmp_path / "src.bin", b"payload")
    dst = tmp_path / "live" / "f.bin"
    taken = _touch(dst.with_name("f.bin.00000000.oopart"), b"not this copy's")
    real = fb._temp_for
    names = iter([taken])

    monkeypatch.setattr(fb, "_temp_for", lambda d: next(names, None) or real(d))
    assert _atomic_copy(src, dst, no_replace=True) is True
    assert taken.read_bytes() == b"not this copy's" and dst.read_bytes() == b"payload"


def test_when_every_temporary_name_drawn_is_taken_the_member_is_left_out_and_the_restore_goes_on(tmp_path, monkeypatch):
    backup = tmp_path / "drive"
    src = tmp_path / "src"
    other = "aawiki-latest-pages-articles.xml.bz2"
    write_folder_backup(backup, [BackupItem("wiki_dumps", EN, _touch(src / "a", b"a" * 10), 10),
                                 BackupItem("wiki_dumps", other, _touch(src / "b", b"b" * 10), 10)])
    live = tmp_path / "live" / "wiki_dumps"
    taken = _touch(live / (EN + ".00000000.oopart"), b"not this copy's")
    real = fb._temp_for
    drawn: list[Path] = []

    def always_taken(dst: Path) -> Path:
        if dst.name == EN:
            drawn.append(taken)
            return taken
        return real(dst)

    monkeypatch.setattr(fb, "_temp_for", always_taken)
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert len(drawn) == fb._TEMP_TRIES == 4
    assert res["unread"] == [{"category": "wiki_dumps", "rel": EN, "why": "temp-name-taken"}]
    assert res["restored"] == 1 and res["incomplete"] is True
    assert taken.read_bytes() == b"not this copy's" and not (live / EN).exists()


def test_folders_made_for_a_member_whose_name_cannot_be_held_are_removed_while_empty(tmp_path, monkeypatch):
    backup = _backup_with_one_dump(tmp_path, b"d" * 10)
    (tmp_path / "live").mkdir()
    live = tmp_path / "live" / "deeper" / "wiki_dumps"
    real = fb._temp_for
    monkeypatch.setattr(fb, "_temp_for", lambda d: d.with_name("n" * 300 + ".oopart") if d.name == EN else real(d))
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["unread"][0]["why"] == fb.UNREAD_NAME
    assert not (tmp_path / "live" / "deeper").exists() and (tmp_path / "live").exists()


def test_a_folder_that_holds_something_is_never_removed_after_a_name_error(tmp_path, monkeypatch):
    backup = _backup_with_one_dump(tmp_path, b"d" * 10)
    live = tmp_path / "live" / "wiki_dumps"
    real = fb._temp_for

    def too_long(d: Path) -> Path:
        _touch(d.parent / "someone-else.txt", b"x")  # something appears in the new folder during the copy
        return d.with_name("n" * 300 + ".oopart") if d.name == EN else real(d)

    monkeypatch.setattr(fb, "_temp_for", too_long)
    restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert (live / "someone-else.txt").is_file()


# --------------------------------------------------------------------------- #
# Row 776: on Windows ``os.open`` reports only the C runtime's errno, so a temp name or path that system cannot hold was a
# failure of the whole restore (the nightly Windows run: [Errno 22] on a 300-character temp name)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("num", [errno.EINVAL, errno.ENOENT])
def test_a_runtime_errno_from_the_temp_create_is_a_name_error_on_windows(tmp_path, monkeypatch, num):
    monkeypatch.setattr(fb, "_crt_errno_only", lambda: True)
    assert fb._is_name_error(num, None, tmp_path, temp_create=True) is True
    assert fb._is_name_error(num, None, tmp_path) is False  # any other call's (a write, a flush, a read): not a name
    monkeypatch.setattr(fb, "_drive_present", lambda root: False)
    assert fb._is_name_error(num, None, tmp_path, temp_create=True) is False  # a drive that is gone stops it, as code 3


@pytest.mark.parametrize("num", [errno.EINVAL, errno.ENOENT])
def test_the_same_errno_is_no_name_error_where_calls_carry_their_own_code(tmp_path, monkeypatch, num):
    monkeypatch.setattr(fb, "_crt_errno_only", lambda: False)
    assert fb._is_name_error(num, None, tmp_path, temp_create=True) is False
    monkeypatch.setattr(fb, "_crt_errno_only", lambda: True)
    assert fb._is_name_error(num, 5, tmp_path, temp_create=True) is False  # a Windows code was given: it alone decides
    assert fb._is_name_error(errno.ENOSPC, None, tmp_path, temp_create=True) is False  # a full disk is never a name


def test_a_write_failing_with_a_runtime_einval_still_stops_the_restore(tmp_path, monkeypatch):
    """The security reads of row 776: on Windows a failed write reports any code the runtime has no entry for (a disk quota,
    a failing device) as EINVAL with no Windows code. That must stop the restore, never pass as one member's bad name."""
    backup = _backup_with_one_dump(tmp_path, b"d" * 100)
    monkeypatch.setattr(fb, "_crt_errno_only", lambda: True)
    real_fdopen = os.fdopen

    class _QuotaFull:
        def __init__(self, f):
            self._f = f

        def write(self, b):
            raise OSError(errno.EINVAL, "Invalid argument")

        def __getattr__(self, name):
            return getattr(self._f, name)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._f.close()

    def fdopen(fd, mode="r", *a, **k):
        f = real_fdopen(fd, mode, *a, **k)
        return _QuotaFull(f) if "w" in mode else f

    scope_os(monkeypatch, fb, fdopen=fdopen)
    live = tmp_path / "live" / "wiki_dumps"
    with pytest.raises(OSError):
        restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert not list(live.glob("*.oopart")) if live.exists() else True  # its temp file is removed


def test_a_temp_open_refused_with_a_runtime_einval_leaves_that_member_out(tmp_path, monkeypatch):
    """The nightly's shape on any system: the temp file's open fails as Windows' C runtime reports a name it cannot hold."""
    backup = tmp_path / "drive"
    src = tmp_path / "src"
    other = "aawiki-latest-pages-articles.xml.bz2"
    write_folder_backup(backup, [BackupItem("wiki_dumps", EN, _touch(src / "a", b"a" * 10), 10),
                                 BackupItem("wiki_dumps", other, _touch(src / "b", b"b" * 10), 10)])
    real_open = os.open

    def crt_open(path, flags, *a, **k):
        if os.fspath(path).endswith(".oopart") and EN in os.fspath(path):
            raise OSError(errno.EINVAL, "Invalid argument", os.fspath(path))
        return real_open(path, flags, *a, **k)

    scope_os(monkeypatch, fb, open=crt_open)
    monkeypatch.setattr(fb, "_crt_errno_only", lambda: True)
    live = tmp_path / "live" / "wiki_dumps"
    res = restore_folder_backup(backup, targets={"wiki_dumps": live})
    assert res["restored"] == 1 and res["unread"] == [{"category": "wiki_dumps", "rel": EN, "why": fb.UNREAD_NAME}]
    assert (live / other).is_file() and not (live / EN).exists()
