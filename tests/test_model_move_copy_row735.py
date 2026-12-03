"""The model move (rows 735 and 740a): each blob is copied through its own temporary file, counted as copied only
after it is read again from its live name, and an original is removed only when its copy was read again and matches.
The temporary file never carries the original's old time.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path

import pytest

import src.backup.folder_backup as fb
from src.llm import model_store
from src.llm.uninstall import _TEMP_NAME
from tests.os_scope import scope_os

A, B = "sha256-aaa", "sha256-bbb"
_OLD = 10 * 24 * 3600  # the originals were written ten days ago
_PER_COPY = re.compile(r"sha256-[ab]{3}\.[0-9a-f]{8}\.oopart")


@pytest.fixture()
def app_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("src.llm.model_store.data_dir", lambda: tmp_path)
    for var in ("OLLAMA_MODELS", "HF_HOME", "HF_HUB_CACHE"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def _seed(root: Path) -> Path:
    """A small real Ollama store: one manifest naming two blobs, all written ten days ago."""
    mdir = root / "manifests" / "registry.ollama.ai" / "library" / "mini"
    mdir.mkdir(parents=True, exist_ok=True)
    (mdir / "v1").write_text(
        json.dumps({"config": {"digest": "sha256:aaa"}, "layers": [{"digest": "sha256:bbb"}]}), encoding="utf-8"
    )
    (root / "blobs").mkdir(parents=True, exist_ok=True)
    then = time.time() - _OLD
    for name, data in ((A, b"weights-a"), (B, b"weights-b")):
        (root / "blobs" / name).write_bytes(data)
        os.utime(root / "blobs" / name, (then, then))
    return root


def _originals(src: Path) -> list[Path]:
    return [src / "blobs" / A, src / "blobs" / B, src / "manifests" / "registry.ollama.ai" / "library" / "mini" / "v1"]


def _all_there(src: Path) -> bool:
    return all(p.is_file() for p in _originals(src))


def _temps(d: Path) -> list[str]:
    return sorted(p.name for p in d.iterdir() if p.name.endswith(".oopart")) if d.is_dir() else []


@pytest.fixture()
def at_placing(monkeypatch):
    """Calls ``hook(tmp, dst)`` at the moment a finished temporary file is about to take its live name, whichever of
    the two ways the copy places it (the placement that never overwrites, or a plain rename)."""
    hooks: list = []
    real_place, real_replace = fb._place_new, Path.replace

    def _place(tmp, dst):
        for h in hooks:
            h(Path(tmp), Path(dst))
        return real_place(tmp, dst)

    def _replace(self, target):
        if self.name.endswith(".oopart"):
            for h in hooks:
                h(Path(self), Path(target))
        return real_replace(self, target)

    monkeypatch.setattr(fb, "_place_new", _place)
    monkeypatch.setattr(Path, "replace", _replace)
    return hooks.append


def test_each_blob_is_copied_through_its_own_temporary_name(app_dir, at_placing):
    src = _seed(app_dir / "legacy")
    names: list[str] = []
    at_placing(lambda tmp, dst: names.append(tmp.name))
    out = model_store.migrate_ollama_store(src)
    assert out["ok"] is True and out["copied"] == 2
    assert len(names) == 2 and len(set(names)) == 2
    for n in names:
        assert _PER_COPY.fullmatch(n), n
        assert fb._is_leftover_temp_name(n) and _TEMP_NAME.fullmatch(n)  # the forms the two age rules recognise
    assert _temps(model_store.ollama_store() / "blobs") == []


def test_a_file_already_at_the_old_fixed_temporary_name_is_never_touched(app_dir):
    src = _seed(app_dir / "legacy")
    blobs = model_store.ollama_store() / "blobs"
    blobs.mkdir(parents=True)
    (blobs / f"{A}.oopart").write_bytes(b"another copy's")
    out = model_store.migrate_ollama_store(src)
    assert out["ok"] is True
    assert (blobs / f"{A}.oopart").read_bytes() == b"another copy's"
    assert (blobs / A).read_bytes() == b"weights-a"


def test_a_blob_counts_as_copied_only_after_it_is_read_again_from_its_live_name(app_dir, monkeypatch):
    src = _seed(app_dir / "legacy")
    read: list[tuple[str, bytes]] = []
    real = fb._read_back

    def _spy(dst, want, size, should_stop=None):
        read.append((Path(dst).name, Path(dst).read_bytes()))  # it is at its live name when it is read again
        return real(dst, want, size, should_stop)

    monkeypatch.setattr(fb, "_read_back", _spy)
    out = model_store.migrate_ollama_store(src)
    assert out["ok"] is True and out["copied"] == 2 and out["not_verified"] == 0
    assert sorted(read) == [(A, b"weights-a"), (B, b"weights-b")]


@pytest.mark.parametrize("answer", [("changed", ""), ("not-read", "unreadable"), ("not-read", "vanished")])
def test_no_original_is_removed_when_the_read_again_fails_or_differs(app_dir, monkeypatch, answer):
    src = _seed(app_dir / "legacy")
    monkeypatch.setattr(fb, "_read_back", lambda *a, **k: answer)
    out = model_store.migrate_ollama_store(src, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["copied"] == 0 and out["not_verified"] == 1
    assert _all_there(src)


def test_a_placed_blob_whose_bytes_change_before_the_read_again_keeps_every_original(app_dir, at_placing, monkeypatch):
    src = _seed(app_dir / "legacy")
    real = fb._read_back

    def _spoil_then_read(dst, want, size, should_stop=None):
        Path(dst).write_bytes(b"weights-X")  # same length, other bytes
        return real(dst, want, size, should_stop)

    monkeypatch.setattr(fb, "_read_back", _spoil_then_read)
    out = model_store.migrate_ollama_store(src, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0
    assert _all_there(src)


def test_a_blob_already_there_with_other_bytes_is_never_overwritten_and_its_original_is_kept(app_dir):
    src = _seed(app_dir / "legacy")
    blobs = model_store.ollama_store() / "blobs"
    blobs.mkdir(parents=True)
    (blobs / A).write_bytes(b"cut short")
    out = model_store.migrate_ollama_store(src, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["not_verified"] == 1
    assert (blobs / A).read_bytes() == b"cut short"
    assert _all_there(src)


def test_the_second_step_removes_the_originals_of_blobs_already_there_once_they_are_read_and_match(app_dir, monkeypatch):
    src = _seed(app_dir / "legacy")
    assert model_store.migrate_ollama_store(src)["copied"] == 2
    read: list[str] = []
    real = fb._read_back
    monkeypatch.setattr(fb, "_read_back", lambda d, w, s, st=None: (read.append(Path(d).name), real(d, w, s, st))[1])
    out = model_store.migrate_ollama_store(src, delete_source=True)
    assert out["ok"] is True and out["skipped"] == 2 and out["removed"] == 3
    assert sorted(read) == [A, B]
    assert not any(p.exists() for p in _originals(src))
    dst = model_store.ollama_store() / "blobs"
    assert (dst / A).read_bytes() == b"weights-a" and (dst / B).read_bytes() == b"weights-b"


def test_a_plain_copy_does_not_read_the_blobs_already_there(app_dir, monkeypatch):
    src = _seed(app_dir / "legacy")
    model_store.migrate_ollama_store(src)
    monkeypatch.setattr(fb, "_read_back", lambda *a, **k: pytest.fail("a plain copy read a blob that was already there"))
    again = model_store.migrate_ollama_store(src)
    assert again["ok"] is True and again["skipped"] == 2 and again["copied"] == 0


def test_a_file_that_appears_at_the_live_name_during_the_copy_is_never_overwritten(app_dir, at_placing):
    src = _seed(app_dir / "legacy")

    def _another_writer(tmp: Path, dst: Path) -> None:
        if dst.name == A and not dst.exists():
            dst.write_bytes(b"someone else")

    at_placing(_another_writer)
    out = model_store.migrate_ollama_store(src, delete_source=True)
    blobs = model_store.ollama_store() / "blobs"
    assert (blobs / A).read_bytes() == b"someone else"
    assert out["ok"] is False and out["removed"] == 0
    assert _all_there(src)
    assert _temps(blobs) == []


def test_the_temporary_file_is_never_dated_like_the_original(app_dir, at_placing):
    src = _seed(app_dir / "legacy")
    ages: list[float] = []
    at_placing(lambda tmp, dst: ages.append(time.time() - os.lstat(tmp).st_mtime))
    out = model_store.migrate_ollama_store(src)
    assert out["ok"] is True and len(ages) == 2
    assert all(-5 < age < 600 for age in ages), ages  # written just now: both age rules keep it


def test_the_placed_blob_carries_the_originals_time_and_permissions(app_dir):
    src = _seed(app_dir / "legacy")
    os.chmod(src / "blobs" / A, 0o600)
    want = os.stat(src / "blobs" / A)
    model_store.migrate_ollama_store(src)
    got = os.stat(model_store.ollama_store() / "blobs" / A)
    assert abs(got.st_mtime - want.st_mtime) < 2
    if os.name != "nt":
        assert stat.S_IMODE(got.st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="the placement by hard link is the POSIX one")
def test_a_temporary_name_that_could_not_be_removed_after_placing_is_not_dated_back(app_dir, monkeypatch):
    src = _seed(app_dir / "legacy")
    real = os.unlink
    monkeypatch.setattr(fb, "_UNLINK_PAUSES", ())

    def _unlink(path, *a, **k):
        if str(path).endswith(".oopart"):
            raise PermissionError(13, "denied")
        return real(path, *a, **k)

    scope_os(monkeypatch, fb, unlink=_unlink)  # as the copy sees it only
    out = model_store.migrate_ollama_store(src)
    blobs = model_store.ollama_store() / "blobs"
    assert out["ok"] is True and len(_temps(blobs)) == 2
    for n in _temps(blobs):  # the same file as the placed blob, under its temporary name: still dated now
        assert time.time() - os.lstat(blobs / n).st_mtime < 600


def test_a_stop_while_copying_leaves_every_original_and_at_most_a_temporary_file(app_dir, at_placing):
    src = _seed(app_dir / "legacy")

    def _stop(tmp: Path, dst: Path) -> None:
        raise KeyboardInterrupt

    at_placing(_stop)
    with pytest.raises(KeyboardInterrupt):
        model_store.migrate_ollama_store(src, delete_source=True)
    blobs = model_store.ollama_store() / "blobs"
    assert _all_there(src)
    assert not (blobs / A).exists() and not (blobs / B).exists()
    left = _temps(blobs)
    assert len(left) <= 1 and all(fb._is_leftover_temp_name(n) for n in left)
    assert sorted(p.name for p in blobs.iterdir()) == left


def test_a_copy_that_fails_part_way_removes_nothing_and_leaves_no_temporary_file(app_dir, monkeypatch):
    src = _seed(app_dir / "legacy")
    real = os.fsync
    calls = {"n": 0}

    def _full(fd):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(28, "No space left on device")
        return real(fd)

    scope_os(monkeypatch, fb, fsync=_full)
    out = model_store.migrate_ollama_store(src, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["copied"] == 1
    assert _all_there(src)
    assert _temps(model_store.ollama_store() / "blobs") == []


def test_the_run_over_every_store_adds_up_what_was_not_verified(app_dir, monkeypatch):
    src = _seed(app_dir / "legacy")
    monkeypatch.setattr("src.backup.ollama_models.candidate_stores", lambda: [src, model_store.ollama_store()])
    monkeypatch.setattr(fb, "_read_back", lambda *a, **k: ("changed", ""))
    out = model_store.migrate_ollama_store(delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["not_verified"] == 1
    assert _all_there(src)
