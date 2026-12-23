"""The model move (rows 735 and 740a): each blob is copied through its own temporary file, counted as copied only
after it is read again from its live name, and an original is removed only when its copy was read again and matches.
The temporary file never carries the original's old time.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import time
from pathlib import Path

import pytest

import src.backup.folder_backup as fb
from src.llm import model_store
from src.llm.uninstall import _TEMP_NAME
from tests.os_scope import scope_os

A, B = "sha256-aaa", "sha256-bbb"
_OLD = 10 * 24 * 3600  # the originals were written ten days ago
_PER_COPY = re.compile(r"(sha256-[ab]{3}|v1)\.[0-9a-f]{8}\.oopart")
MF = "v1"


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
    assert len(names) == 3 and len(set(names)) == 3  # the manifest and the two blobs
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
    assert sorted(r for r in read if r[0] != MF) == [(A, b"weights-a"), (B, b"weights-b")]
    assert [r[0] for r in read].count(MF) == 1  # the manifest is read again too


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
    assert sorted(read) == [A, B, MF]
    assert not any(p.exists() for p in _originals(src))
    dst = model_store.ollama_store() / "blobs"
    assert (dst / A).read_bytes() == b"weights-a" and (dst / B).read_bytes() == b"weights-b"


def test_a_plain_copy_does_not_read_the_blobs_already_there(app_dir, monkeypatch):
    src = _seed(app_dir / "legacy")
    model_store.migrate_ollama_store(src)
    real = fb._read_back

    def _manifests_only(d, w, s, st=None):
        if Path(d).name != MF:  # the manifest is a few bytes and is always compared
            pytest.fail("a plain copy read a blob that was already there")
        return real(d, w, s, st)

    monkeypatch.setattr(fb, "_read_back", _manifests_only)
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
    assert out["ok"] is True and len(ages) == 3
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
        if dst.name == A:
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
        if calls["n"] == 3:  # the manifest, the first blob, then this one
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


# --------------------------------------------------------------------------- #
#  The same file on both sides is never "a copy" (review fix 1)
# --------------------------------------------------------------------------- #
def _dst_blob_names(dst: Path) -> list[str]:
    return sorted(p.name for p in (dst / "blobs").iterdir())


def test_a_destination_blobs_folder_that_is_a_link_to_the_originals_removes_nothing(app_dir):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    (dst / "manifests").mkdir(parents=True)
    (dst / "blobs").symlink_to(src / "blobs")
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["copied"] == 0 and out["why"] == "same-file"
    assert _all_there(src)
    assert not any((dst / "manifests").iterdir())  # refused before any copy


def test_an_originals_blobs_folder_that_is_a_link_to_the_destination_removes_nothing(app_dir):
    dst = _seed(app_dir / "new")
    src = app_dir / "old"
    mdir = src / "manifests" / "registry.ollama.ai" / "library" / "mini"
    mdir.mkdir(parents=True)
    (mdir / MF).write_bytes((dst / "manifests" / "registry.ollama.ai" / "library" / "mini" / MF).read_bytes())
    (src / "blobs").symlink_to(dst / "blobs")
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "same-file"
    assert _dst_blob_names(dst) == [A, B] and (mdir / MF).is_file()


def test_a_store_reached_under_a_second_name_is_the_same_folder_and_removes_nothing(app_dir):
    dst = _seed(app_dir / "new")
    alias = app_dir / "alias"
    alias.symlink_to(dst, target_is_directory=True)
    out = model_store.migrate_ollama_store(alias, dst, delete_source=True)
    assert out["removed"] == 0 and out["copied"] == 0 and out["ok"] is True  # nothing to do, as for the same path
    assert _all_there(dst)


@pytest.mark.skipif(os.name == "nt", reason="hard links between the two test folders")
def test_a_blob_that_is_one_file_under_both_names_is_not_a_copy_and_removes_nothing(app_dir):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    (dst / "blobs").mkdir(parents=True)
    os.link(src / "blobs" / A, dst / "blobs" / A)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["not_verified"] == 1 and out["why"] == "same-file"
    assert _all_there(src)


def test_a_blob_at_the_destination_that_is_a_link_to_its_original_removes_nothing(app_dir):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    (dst / "blobs").mkdir(parents=True)
    (dst / "blobs" / A).symlink_to(src / "blobs" / A)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "same-file"
    assert _all_there(src)


# --------------------------------------------------------------------------- #
#  Looked at again just before each removal (review fix 2)
# --------------------------------------------------------------------------- #
@pytest.fixture()
def at_removal(monkeypatch):
    """Calls ``hook(path)`` just before the move removes an original; records the names removed, in order."""
    hooks: list = []
    removed: list[str] = []
    real = Path.unlink

    def _unlink(self, *a, **k):
        if "old" in self.parts:
            for h in hooks:
                h(self)
            removed.append(self.name)
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", _unlink)
    return hooks.append, removed


@pytest.mark.parametrize("how", ["gone", "replaced", "rewritten"])
def test_a_copy_that_is_gone_or_changed_after_it_was_read_stops_the_removal(app_dir, monkeypatch, how):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    real = model_store._stamp_like_original
    seen = {"n": 0}

    def _then_someone_else(d, o):
        real(d, o)
        seen["n"] += 1
        if seen["n"] == 3:  # the manifest, blob A, blob B: now A's verified copy is touched by someone else
            a = dst / "blobs" / A
            if how == "gone":
                a.unlink()
            elif how == "replaced":
                a.unlink()
                a.write_bytes(b"weights-a")  # the same bytes, another file: not the one that was read
            else:
                a.write_bytes(b"weights-X")

    monkeypatch.setattr(model_store, "_stamp_like_original", _then_someone_else)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["not_verified"] == 1
    assert out["why"] == "changed-before-removal"
    assert _all_there(src)


def test_a_copy_changed_while_the_removal_runs_stops_it_there(app_dir, at_removal):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    assert model_store.migrate_ollama_store(src, dst)["ok"] is True
    hook, removed = at_removal

    refused: list[str] = []

    def _spoil_the_next(path: Path) -> None:
        if path.name == A:
            try:
                (dst / "blobs" / B).write_bytes(b"weights-X")
            except PermissionError:
                refused.append(B)  # Windows (row 1016): the copy is held shut to writing until the removal ends

    hook(_spoil_the_next)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    if model_store._HOLD_COPIES:
        # The change never happens: the held copy refuses the write, so it still holds the bytes that were compared, and the
        # removal goes on to its end.
        assert refused == [B] and (dst / "blobs" / B).read_bytes() == b"weights-b"
        assert removed == [A, B, MF] and out["removed"] == 3 and out["ok"] is True and not (src / "blobs" / B).exists()
        return
    assert not refused
    assert removed == [A] and out["removed"] == 1 and out["ok"] is False and out["not_verified"] == 1
    assert (src / "blobs" / B).is_file() and _originals(src)[2].is_file()  # B and the manifest that lists it stay


# --------------------------------------------------------------------------- #
#  Manifests: never overwritten, read again like a blob (review fix 3)
# --------------------------------------------------------------------------- #
def _manifest(root: Path) -> Path:
    return root / "manifests" / "registry.ollama.ai" / "library" / "mini" / MF


def test_a_destination_manifest_that_names_other_blobs_is_never_overwritten_and_nothing_is_removed(app_dir):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    _manifest(dst).parent.mkdir(parents=True)
    theirs = json.dumps({"config": {"digest": "sha256:ccc"}, "layers": [{"digest": "sha256:ddd"}]})
    _manifest(dst).write_text(theirs, encoding="utf-8")
    for delete in (False, True):
        out = model_store.migrate_ollama_store(src, dst, delete_source=delete)
        assert out["ok"] is False and out["removed"] == 0 and out["not_verified"] == 1
        assert out["why"] == "manifest-differs" and out["copied"] == 0
        assert _manifest(dst).read_text(encoding="utf-8") == theirs
        assert _all_there(src)
        assert not (dst / "blobs" / A).exists()  # a model whose manifest is not placed is not copied


def test_one_manifest_that_differs_keeps_every_original_of_the_other_models_too(app_dir):
    src = _seed(app_dir / "old")
    other = src / "manifests" / "registry.ollama.ai" / "library" / "other"
    other.mkdir(parents=True)
    (other / MF).write_text(json.dumps({"layers": [{"digest": "sha256:bbb"}]}), encoding="utf-8")
    dst = app_dir / "new"
    _manifest(dst).parent.mkdir(parents=True)
    _manifest(dst).write_text("{}", encoding="utf-8")
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["copied"] == 1  # the other model's blob was copied
    assert _all_there(src) and (other / MF).is_file()
    assert (dst / "blobs" / B).read_bytes() == b"weights-b"


def test_a_manifest_that_appears_during_its_copy_is_never_overwritten(app_dir, at_placing):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"

    def _another_writer(tmp: Path, target: Path) -> None:
        if target.name == MF and not target.exists():
            target.write_text("{}", encoding="utf-8")

    at_placing(_another_writer)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert _manifest(dst).read_text(encoding="utf-8") == "{}"
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "manifest-differs"
    assert _all_there(src)


def test_a_manifest_original_is_not_removed_when_its_copy_does_not_read_back(app_dir, monkeypatch):
    src = _seed(app_dir / "old")
    real = fb._read_back
    monkeypatch.setattr(
        fb, "_read_back", lambda d, w, s, st=None: ("changed", "") if Path(d).name == MF else real(d, w, s, st)
    )
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["not_verified"] == 1 and out["why"] == "not-verified"
    assert _all_there(src)


# --------------------------------------------------------------------------- #
#  Removal order: blobs first, their manifest last (review fix 4)
# --------------------------------------------------------------------------- #
def _seed_two_models(root: Path) -> Path:
    """Two models that share blob B: mini (A, B) and other (B, C)."""
    _seed(root)
    (root / "blobs" / "sha256-ccc").write_bytes(b"weights-c")
    other = root / "manifests" / "registry.ollama.ai" / "library" / "other"
    other.mkdir(parents=True)
    (other / MF).write_text(
        json.dumps({"config": {"digest": "sha256:bbb"}, "layers": [{"digest": "sha256:ccc"}]}), encoding="utf-8"
    )
    return root


def _named(data: bytes) -> str:
    """The blob name Ollama gives these bytes: their sha256."""
    return "sha256-" + hashlib.sha256(data).hexdigest()


RA, RB, RC = _named(b"weights-a"), _named(b"weights-b"), _named(b"weights-c")


def _seed_real(root: Path, models: dict[str, list[str]]) -> Path:
    """A store whose blobs are named by their real sha256: ``{model: [blob names]}`` (the first is the config)."""
    (root / "blobs").mkdir(parents=True, exist_ok=True)
    for name, data in ((RA, b"weights-a"), (RB, b"weights-b"), (RC, b"weights-c")):
        if any(name in blobs for blobs in models.values()):
            (root / "blobs" / name).write_bytes(data)
    for model, blobs in models.items():
        mdir = root / "manifests" / "registry.ollama.ai" / "library" / model
        mdir.mkdir(parents=True, exist_ok=True)
        digests = [b.replace("-", ":", 1) for b in blobs]
        (mdir / MF).write_text(
            json.dumps({"config": {"digest": digests[0]}, "layers": [{"digest": d} for d in digests[1:]]}), encoding="utf-8"
        )
    return root


def _seed_two_models_real(root: Path) -> Path:
    """Two models that share blob RB: mini (RA, RB) and other (RB, RC)."""
    return _seed_real(root, {"mini": [RA, RB], "other": [RB, RC]})


def _unlisted_blobs(root: Path) -> list[str]:
    from src.backup.ollama_models import list_models

    listed = {b for m in list_models(root) for b in m.blobs}
    return sorted(p.name for p in (root / "blobs").iterdir() if p.name not in listed)


def test_each_manifest_is_removed_after_its_blobs(app_dir, at_removal):
    src = _seed_two_models(app_dir / "old")
    _hook, removed = at_removal
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is True and out["removed"] == 5
    assert removed == [A, B, MF, "sha256-ccc", MF]  # the shared blob goes with the first model that lists it
    assert not any((src / "blobs").iterdir())


@pytest.mark.parametrize("stop_at", [1, 2, 3, 4, 5])
def test_a_stop_at_any_removal_never_leaves_an_original_blob_no_manifest_lists_and_a_second_run_finishes(
    app_dir, at_removal, stop_at
):
    src = _seed_two_models_real(app_dir / "old")
    dst = app_dir / "new"
    hook, removed = at_removal
    state = {"armed": True}

    def _stop(path: Path) -> None:
        if state["armed"] and len(removed) + 1 == stop_at:
            raise KeyboardInterrupt

    hook(_stop)
    with pytest.raises(KeyboardInterrupt):
        model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert _unlisted_blobs(src) == []
    state["armed"] = False
    again = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert again["ok"] is True
    assert not any((src / "blobs").iterdir()) and not list((src / "manifests").rglob(MF))
    assert _dst_blob_names(dst) == sorted([RA, RB, RC]) and len(list((dst / "manifests").rglob(MF))) == 2


def test_a_manifest_stays_while_one_of_its_blobs_could_not_be_removed(app_dir, monkeypatch):
    src = _seed(app_dir / "old")
    real = Path.unlink

    def _unlink(self, *a, **k):
        if self.name == B and "old" in self.parts:
            raise PermissionError(13, "denied")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", _unlink)
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["why"] == "not-removed" and out["removed"] == 1 and not (src / "blobs" / A).exists()
    assert (src / "blobs" / B).is_file() and _originals(src)[2].is_file()
    assert _unlisted_blobs(src) == []


def test_a_refusal_says_which_in_a_fixed_word_and_no_sentence(app_dir, monkeypatch):
    src = _seed(app_dir / "old")
    monkeypatch.setattr(fb, "_read_back", lambda *a, **k: ("changed", ""))
    out = model_store.migrate_ollama_store(src, app_dir / "new")
    assert out["why"] in model_store.MOVE_REFUSED_WHY and "reason" not in out


# --------------------------------------------------------------------------- #
#  Second read: manifests the listing did not return, the original looked at again, nested folders
# --------------------------------------------------------------------------- #
def _tree(root: Path) -> list[tuple[str, bytes]]:
    return sorted((str(p.relative_to(root)), p.read_bytes()) for p in root.rglob("*") if p.is_file())


def _second_manifest(src: Path, name: str, raw: bytes) -> Path:
    mf = src / "manifests" / "registry.ollama.ai" / "library" / name / MF
    mf.parent.mkdir(parents=True)
    mf.write_bytes(raw)
    return mf


def test_a_manifest_the_listing_cannot_parse_stops_every_removal_for_that_store(app_dir):
    src = _seed(app_dir / "old")
    # a byte-order mark: the listing passes it over, and it names blob B, which the readable model shares
    bad = _second_manifest(src, "bad", b"\xef\xbb\xbf" + json.dumps({"layers": [{"digest": "sha256:bbb"}]}).encode())
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "manifest-unread"
    assert out["copied"] == 2  # the readable model is still copied
    assert _all_there(src) and bad.is_file()
    assert model_store.migrate_ollama_store(src, app_dir / "new")["ok"] is True  # a plain copy is not stopped by it


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs a file this user cannot read")
def test_a_manifest_that_cannot_be_read_stops_every_removal_for_that_store(app_dir):
    src = _seed(app_dir / "old")
    locked = _second_manifest(src, "locked", json.dumps({"layers": [{"digest": "sha256:bbb"}]}).encode())
    os.chmod(locked, 0)
    try:
        out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    finally:
        os.chmod(locked, 0o644)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "manifest-unread"
    assert _all_there(src)


def test_an_entry_under_manifests_that_is_not_a_plain_file_stops_every_removal(app_dir):
    src = _seed(app_dir / "old")
    link = src / "manifests" / "registry.ollama.ai" / "library" / "elsewhere"
    link.symlink_to(app_dir / "nowhere")
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "manifest-unread"
    assert _all_there(src)


def _before_the_first_last_look(monkeypatch, act) -> None:
    """Runs ``act()`` once, when the removal step takes its first look at a file it is about to remove."""
    real = model_store._still_the_copy
    fired = {"n": 0}

    def _hooked(*a):
        if not fired["n"]:
            fired["n"] = 1
            act()
        return real(*a)

    monkeypatch.setattr(model_store, "_still_the_copy", _hooked)


def test_an_original_manifest_rewritten_after_it_was_copied_is_not_removed(app_dir, monkeypatch):
    src = _seed(app_dir / "old")
    mf = _originals(src)[2]
    newer = json.dumps({"config": {"digest": "sha256:aaa"}, "layers": [{"digest": "sha256:ccc"}]})

    def _a_pull_at_the_source() -> None:
        (src / "blobs" / "sha256-ccc").write_bytes(b"NEW weights")
        with open(mf, "r+", encoding="utf-8") as f:  # in place, the inode stays
            f.write(newer)
            f.truncate()

    _before_the_first_last_look(monkeypatch, _a_pull_at_the_source)
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "changed-before-removal"
    assert mf.read_text(encoding="utf-8") == newer and _all_there(src)


def test_an_original_blob_rewritten_after_it_was_read_is_not_removed(app_dir, monkeypatch):
    src = _seed(app_dir / "old")
    _before_the_first_last_look(monkeypatch, lambda: (src / "blobs" / B).write_bytes(b"weights-Z"))
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "changed-before-removal"
    assert (src / "blobs" / B).read_bytes() == b"weights-Z" and _all_there(src)


@pytest.mark.parametrize("swap", [
    "the-original-under-a-second-name",
    "another-file-dated-back",
    "rewritten-and-dated-back",  # row 1004 (R1009): on Windows the content check before removal is what sees it
])
def test_a_copy_swapped_and_dated_back_after_it_was_read_stops_the_removal(app_dir, monkeypatch, swap):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    placed = dst / "blobs" / A

    def _swap() -> None:
        st = os.stat(placed)
        if swap == "the-original-under-a-second-name":
            if os.name == "nt":
                pytest.skip("hard links between the two test folders")
            placed.unlink()
            os.link(src / "blobs" / A, placed)
            return
        if swap == "another-file-dated-back":
            placed.unlink()
            placed.write_bytes(b"weights-X")  # the freed inode number is often handed straight back
        else:
            with open(placed, "r+b") as f:
                f.write(b"weights-X")
        os.utime(placed, ns=(st.st_atime_ns, st.st_mtime_ns))

    _before_the_first_last_look(monkeypatch, _swap)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    # POSIX: the change time differs at the look. Windows (row 1004): the change time is the creation time, and the bytes,
    # read again just before the first removal, differ.
    nt_rewrite = os.name == "nt" and swap == "rewritten-and-dated-back"
    want = "content-differs-before-removal" if nt_rewrite else "changed-before-removal"
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == want
    assert _all_there(src)


def test_every_file_is_looked_at_before_the_first_removal(app_dir, monkeypatch):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    # B is the LAST blob removed: spoiled before the removal starts, A must not be removed either
    _before_the_first_last_look(monkeypatch, lambda: (dst / "blobs" / B).write_bytes(b"weights-X"))
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "changed-before-removal"
    assert _all_there(src)


@pytest.mark.skipif(os.name == "nt", reason="the placement by hard link is the POSIX one")
def test_a_manifest_temporary_file_left_behind_is_not_listed_as_a_model(app_dir, monkeypatch):
    from src.backup.ollama_models import list_models

    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    real = os.unlink
    monkeypatch.setattr(fb, "_UNLINK_PAUSES", ())

    def _unlink(path, *a, **k):
        if str(path).endswith(".oopart") and "manifests" in str(path):
            raise PermissionError(13, "denied")
        return real(path, *a, **k)

    with monkeypatch.context() as m:
        scope_os(m, fb, unlink=_unlink)
        assert model_store.migrate_ollama_store(src, dst)["ok"] is True
    left = [p.name for p in (dst / "manifests").rglob("*.oopart")]
    assert len(left) == 1 and fb._is_leftover_temp_name(left[0])
    assert [m.ref for m in list_models(dst)] == ["registry.ollama.ai/library/mini:v1"]


@pytest.mark.parametrize("name", ["v1.0a1b2c3d.oopart", ".v1", "._v1", "v1~", ".DS_Store"])
def test_the_listing_passes_over_a_per_copy_temporary_name_and_a_hidden_or_backup_name(tmp_path, name):
    from src.backup.ollama_models import list_models

    store = _seed(tmp_path / "store")
    (_originals(store)[2].parent / name).write_bytes(_originals(store)[2].read_bytes())
    assert [m.ref for m in list_models(store)] == ["registry.ollama.ai/library/mini:v1"]


def test_a_tag_that_ends_in_the_plain_temporary_ending_is_a_model_and_is_moved(app_dir):
    from src.backup.ollama_models import list_models

    src = _seed(app_dir / "old")
    tag = _originals(src)[2].parent / "v2.oopart"
    tag.write_bytes(_originals(src)[2].read_bytes())
    assert [m.ref for m in list_models(src)] == ["registry.ollama.ai/library/mini:v1", "registry.ollama.ai/library/mini:v2.oopart"]
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is True and out["removed"] == 4 and "why" not in out
    assert (app_dir / "new" / "manifests" / "registry.ollama.ai" / "library" / "mini" / "v2.oopart").is_file()
    assert not tag.exists()


@pytest.mark.parametrize("where", ["in-the-originals-manifests", "in-the-originals-blobs", "originals-in-its-blobs", "originals-in-its-manifests"])
def test_a_store_inside_the_other_stores_folders_is_refused_before_any_copy(app_dir, where):
    if where.startswith("in-the-originals"):
        src = app_dir / "old"
        dst = src / ("manifests" if where.endswith("manifests") else "blobs") / "zz"
    else:
        dst = app_dir / "new"
        src = dst / ("blobs" if where.endswith("blobs") else "manifests") / "old"
    _seed(src)
    before = _tree(app_dir)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["copied"] == 0 and out["why"] == "nested"
    assert _tree(app_dir) == before


def test_the_run_over_every_store_keeps_the_first_refusal_word(app_dir, monkeypatch):
    fine = _seed(app_dir / "fine")
    src = _seed(app_dir / "old")
    _second_manifest(src, "bad", b"\xef\xbb\xbf{}")
    monkeypatch.setattr("src.backup.ollama_models.candidate_stores", lambda: [fine, src, model_store.ollama_store()])
    out = model_store.migrate_ollama_store(delete_source=True)
    assert out["ok"] is False and out["why"] == "manifest-unread" and "reason" not in out
    assert [s.get("why") for s in out["sources"]] == [None, "manifest-unread"]
    assert not any(p.exists() for p in _originals(fine)) and _all_there(src)  # per store: the first one is done


# --------------------------------------------------------------------------- #
#  Third read: listed files that are not copied, one place under two views, a refused removal, hidden files
# --------------------------------------------------------------------------- #
def _refused(out: dict, src: Path, why: str) -> None:
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == why and "reason" not in out
    assert _manifest(src).is_file() and (src / "blobs" / A).is_file()


def test_a_listed_blob_that_is_a_link_to_nothing_keeps_the_manifest_and_every_original(app_dir):
    src = _seed(app_dir / "old")
    (src / "blobs" / B).unlink()
    (src / "blobs" / B).symlink_to(app_dir / "drive-not-there" / "weights")
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    _refused(out, src, "blob-not-copied")
    assert os.path.islink(src / "blobs" / B)
    assert out["copied"] == 1 and (app_dir / "new" / "blobs" / A).read_bytes() == b"weights-a"  # the rest is copied


def test_a_listed_blob_that_is_a_link_to_a_file_is_copied_and_no_original_is_removed(app_dir):
    src = _seed(app_dir / "old")
    (app_dir / "elsewhere").write_bytes(b"weights-b")
    (src / "blobs" / B).unlink()
    (src / "blobs" / B).symlink_to(app_dir / "elsewhere")
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    _refused(out, src, "blob-not-copied")
    assert os.path.islink(src / "blobs" / B) and (app_dir / "elsewhere").read_bytes() == b"weights-b"
    placed = app_dir / "new" / "blobs" / B
    assert placed.read_bytes() == b"weights-b" and not os.path.islink(placed)


@pytest.mark.skipif(os.name == "nt", reason="a colon is not a file name character there")
def test_a_listed_blob_kept_under_the_older_colon_name_keeps_the_manifest(app_dir):
    src = _seed(app_dir / "old")
    (src / "blobs" / B).rename(src / "blobs" / "sha256:bbb")
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    _refused(out, src, "blob-not-copied")
    assert (src / "blobs" / "sha256:bbb").read_bytes() == b"weights-b"


@pytest.mark.parametrize(
    "layers",
    [[{"digest": "sha256-bbb"}], [{"digest": 5}], [{"size": 3}], ["sha256:bbb"], [{"digest": "sha256:not hex"}]],
    ids=["dash-form", "not-text", "no-digest", "not-an-object", "not-hex"],
)
def test_a_listed_entry_that_gives_no_blob_name_keeps_the_manifest(app_dir, layers):
    from src.backup.ollama_models import list_models

    src = _seed(app_dir / "old")
    _manifest(src).write_text(json.dumps({"config": {"digest": "sha256:aaa"}, "layers": layers}), encoding="utf-8")
    assert [m.unmapped for m in list_models(src)] == [1]
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    _refused(out, src, "blob-not-copied")
    assert (src / "blobs" / B).is_file()
    assert model_store.migrate_ollama_store(src, app_dir / "new")["ok"] is True  # a plain copy is not stopped by it


def test_a_listed_blob_that_is_nowhere_keeps_the_manifest(app_dir):
    src = _seed(app_dir / "old")
    (src / "blobs" / B).unlink()
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    _refused(out, src, "blob-not-copied")


def test_one_model_that_is_not_whole_keeps_the_originals_of_the_other_models_too(app_dir):
    src = _seed_two_models(app_dir / "old")
    (src / "blobs" / A).unlink()
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "blob-not-copied"
    assert len(list((src / "manifests").rglob(MF))) == 2 and (src / "blobs" / B).is_file()


@pytest.mark.parametrize(
    "raw",
    [b"[]", b'"text"', b"5", b"null", b'{"layers": 5}', b'{"layers": {"digest": "sha256:bbb"}}'],
    ids=["list", "text", "number", "null", "layers-number", "layers-object"],
)
def test_a_manifest_that_is_not_an_object_is_passed_over_by_the_listing_and_stops_the_removal(app_dir, raw):
    from src.backup.ollama_models import list_models

    src = _seed(app_dir / "old")
    bad = _second_manifest(src, "bad", raw)
    assert [m.ref for m in list_models(src)] == ["registry.ollama.ai/library/mini:v1"]  # and it does not raise
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "manifest-unread"
    assert out["copied"] == 2 and _all_there(src) and bad.is_file()


def test_an_original_the_system_refuses_to_remove_is_said_and_the_count_stays_true(app_dir, monkeypatch):
    src = _seed(app_dir / "old")
    real = Path.unlink

    def _unlink(self, *a, **k):
        if self.name == B and "old" in self.parts:
            raise PermissionError(13, "denied")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", _unlink)
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["why"] == "not-removed" and "reason" not in out
    assert out["removed"] == 1 and out["not_verified"] == 0
    assert (src / "blobs" / B).is_file() and _manifest(src).is_file() and not (src / "blobs" / A).exists()


@pytest.mark.parametrize("junk", [".DS_Store", "._v1", "v1~"])
def test_a_hidden_or_backup_file_beside_a_manifest_does_not_stop_the_removal(app_dir, junk):
    src = _seed(app_dir / "old")
    (_manifest(src).parent / junk).write_bytes(b"\x00\x00\x00\x01Bud1")
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is True and out["removed"] == 3 and "why" not in out
    assert (_manifest(src).parent / junk).is_file()  # not a model, not copied, not removed
    assert not (app_dir / "new" / "manifests" / "registry.ollama.ai" / "library" / "mini" / junk).exists()


@pytest.mark.parametrize("folder", [".old", "kept~"])
def test_a_folder_with_a_hidden_name_under_manifests_is_still_counted(app_dir, folder):
    src = _seed(app_dir / "old")
    inside = src / "manifests" / "registry.ollama.ai" / "library" / folder
    inside.mkdir()
    (inside / "v2").write_bytes(b"\xef\xbb\xbf{}")
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "manifest-unread"


class _St:
    """What ``os.stat`` answered, with some values replaced."""

    def __init__(self, st, **over):
        self._st, self._over = st, over

    def __getattr__(self, name):
        over = self.__dict__["_over"]
        return over[name] if name in over else getattr(self.__dict__["_st"], name)


def _a_second_view(app_dir: Path, monkeypatch) -> tuple[Path, Path]:
    """Stand-in for a destination that is the source store seen a second time through another file system (a layered
    folder, a share): the same files under another path, and the system gives them another device number, so neither
    the path nor device and inode say it is one place."""
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    dst.symlink_to(src, target_is_directory=True)
    real = os.stat

    def _stat(path, *a, **k):
        st = real(path, *a, **k)
        return _St(st, st_dev=st.st_dev + 1) if str(path).startswith(str(dst)) else st

    scope_os(monkeypatch, model_store, stat=_stat)
    monkeypatch.setattr(model_store, "_same_place", lambda a, b: False)
    return src, dst


def test_a_destination_that_is_the_source_seen_a_second_time_is_refused_before_any_copy(app_dir, monkeypatch):
    src, dst = _a_second_view(app_dir, monkeypatch)
    before = _tree(src)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["copied"] == 0 and out["why"] == "same-file"
    assert _all_there(src) and _tree(src) == before  # and the test file made in it is gone again


def test_a_second_view_that_shows_only_one_way_is_refused_too(app_dir, monkeypatch):
    from tests.os_scope import scope_os_path

    src, dst = _a_second_view(app_dir, monkeypatch)
    looked: list[str] = []

    def _lexists(path):
        # a file made in the view is kept by the view alone: it does not show in the folder underneath
        if str(path).startswith(str(src)) and str(path).endswith(".oopart"):
            looked.append(Path(path).name)
            return False
        return os.path.lexists(path)

    scope_os_path(monkeypatch, model_store, lexists=_lexists)
    before = _tree(src)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["copied"] == 0 and out["why"] == "same-file"
    assert looked and _all_there(src) and _tree(src) == before


def test_the_test_file_has_the_temporary_name_form_is_new_and_is_removed_again(app_dir, monkeypatch):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    made: list[tuple[Path, int]] = []

    def _open(path, flags, mode=0o777, **k):
        made.append((Path(path), flags))
        return os.open(path, flags, mode, **k)

    scope_os(monkeypatch, model_store, open=_open)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is True and out["removed"] == 3
    leaf = Path("manifests") / "registry.ollama.ai" / "library" / "mini"  # and the folder that holds the manifest
    assert [p.parent for p, _f in made] == [
        dst / "blobs", src / "blobs", dst / "manifests", src / "manifests", dst / leaf, src / leaf
    ]
    assert made
    for p, flags in made:
        assert flags & os.O_EXCL and flags & os.O_CREAT
        assert fb._is_leftover_temp_name(p.name) and _TEMP_NAME.fullmatch(p.name)  # what the two age rules recognise
        assert not os.path.lexists(p)
    assert len({p.name for p, _f in made}) == 6
    assert all(model_store._CANARY_NAME.fullmatch(p.name) for p, _f in made)
    assert not list(app_dir.rglob("*.oopart"))


def test_a_source_no_file_can_be_made_in_is_copied_from_and_nothing_is_removed(app_dir, monkeypatch):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"

    def _open(path, flags, mode=0o777, **k):
        if str(path).startswith(str(src)):
            raise PermissionError(30, "read-only")
        return os.open(path, flags, mode, **k)

    scope_os(monkeypatch, model_store, open=_open)
    out = model_store.migrate_ollama_store(src, dst)
    assert out["ok"] is True and out["copied"] == 2 and "why" not in out
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "same-file-unknown" and "reason" not in out
    assert _all_there(src) and _dst_blob_names(dst) == [A, B]


def _no_inode_numbers(monkeypatch) -> None:
    real = os.stat
    scope_os(monkeypatch, model_store, stat=lambda path, *a, **k: _St(real(path, *a, **k), st_ino=0))


def test_where_every_file_has_inode_zero_two_separate_stores_are_still_two(app_dir, monkeypatch):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    _no_inode_numbers(monkeypatch)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is True and out["copied"] == 2 and out["removed"] == 3 and "why" not in out
    assert _dst_blob_names(dst) == [A, B] and not any(p.exists() for p in _originals(src))


def test_where_every_file_has_inode_zero_same_folder_is_not_answered_from_device_and_inode(app_dir, monkeypatch):
    from tests.os_scope import scope_os_path

    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    _no_inode_numbers(monkeypatch)
    # what the system's own same-file answer is there: yes for any two names on that file system
    scope_os_path(monkeypatch, model_store, samefile=lambda a, b: True)
    assert model_store._same_place(src, dst) is False and model_store._same_place(src, src) is True
    out = model_store.migrate_ollama_store(src, dst)
    assert out["ok"] is True and out["copied"] == 2 and "reason" not in out
    assert _dst_blob_names(dst) == [A, B]


# --------------------------------------------------------------------------- #
#  Fourth read: a second view of a subfolder, a manifest that appears late, an absent original, a leftover test file
# --------------------------------------------------------------------------- #
def _a_second_view_of_a_subfolder(app_dir: Path, monkeypatch) -> tuple[Path, Path]:
    """Stand-in: the destination's ``manifests/registry.ollama.ai`` is the source's, seen again under another device
    number. The two blobs folders and the two top manifests folders are separate."""
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    (dst / "manifests").mkdir(parents=True)
    (dst / "manifests" / "registry.ollama.ai").symlink_to(src / "manifests" / "registry.ollama.ai", target_is_directory=True)
    real = os.stat

    def _stat(path, *a, **k):
        st = real(path, *a, **k)
        return _St(st, st_dev=st.st_dev + 1) if str(path).startswith(str(dst)) else st

    scope_os(monkeypatch, model_store, stat=_stat)
    return src, dst


def test_a_linked_folder_under_the_destinations_manifests_is_refused_before_any_copy(app_dir, monkeypatch):
    src, dst = _a_second_view_of_a_subfolder(app_dir, monkeypatch)
    before = _tree(src)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["copied"] == 0 and out["why"] == "same-file"
    assert _all_there(src) and _tree(src) == before and not (dst / "blobs" / A).exists()


def test_a_subfolder_seen_a_second_time_without_any_link_is_refused_before_any_copy(app_dir, monkeypatch):
    src, dst = _a_second_view_of_a_subfolder(app_dir, monkeypatch)
    # as a mount would be: no link to see anywhere
    monkeypatch.setattr(model_store, "_linked_folder_under", lambda root: False, raising=False)
    before = _tree(src)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["copied"] == 0 and out["why"] == "same-file"
    assert _all_there(src) and _tree(src) == before and not (dst / "blobs" / A).exists()


def test_a_linked_folder_under_the_sources_manifests_is_refused_even_for_a_plain_copy(app_dir):
    src = _seed(app_dir / "old")
    (app_dir / "kept-elsewhere").mkdir()
    (src / "manifests" / "registry.ollama.ai" / "library" / "alias").symlink_to(app_dir / "kept-elsewhere", target_is_directory=True)
    out = model_store.migrate_ollama_store(src, app_dir / "new")
    assert out["ok"] is False and out["copied"] == 0 and out["why"] == "same-file" and "reason" not in out
    assert not (app_dir / "new" / "blobs" / A).exists()


def test_a_manifest_that_appears_while_the_blobs_are_read_stops_the_removal(app_dir, monkeypatch):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    assert model_store.migrate_ollama_store(src, dst)["ok"] is True  # the blobs are there: the removal step reads them
    real = model_store._already_there
    late: list[Path] = []

    def _racing(fb_, original, placed):
        if "blobs" in original.parts and not late:
            # another program finishes a model in the source now; it shares blob B with the one being moved
            late.append(_second_manifest(src, "late", json.dumps({"layers": [{"digest": "sha256:bbb"}]}).encode()))
        return real(fb_, original, placed)

    monkeypatch.setattr(model_store, "_already_there", _racing)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert late and out["ok"] is False and out["removed"] == 0 and out["why"] == "changed-before-removal"
    assert _all_there(src) and late[0].is_file()


@pytest.mark.parametrize("at_dst", [b"trunc", None, b"weights-b"], ids=["other-bytes", "a-link", "its-bytes"])
def test_an_original_that_is_absent_counts_only_when_the_copy_is_the_bytes_its_name_says(app_dir, at_dst):
    src = _seed_real(app_dir / "old", {"mini": [RA, RB]})
    dst = app_dir / "new"
    (src / "blobs" / RB).unlink()
    (dst / "blobs").mkdir(parents=True)
    if at_dst is None:
        (app_dir / "elsewhere").write_bytes(b"weights-b")
        (dst / "blobs" / RB).symlink_to(app_dir / "elsewhere")
    else:
        (dst / "blobs" / RB).write_bytes(at_dst)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    manifest = src / "manifests" / "registry.ollama.ai" / "library" / "mini" / MF
    if at_dst == b"weights-b":
        assert out["ok"] is True and out["removed"] == 2 and "why" not in out
        assert not manifest.exists() and not (src / "blobs" / RA).exists()
    else:
        assert out["ok"] is False and out["removed"] == 0 and out["why"] == "blob-not-copied"
        assert manifest.is_file() and (src / "blobs" / RA).is_file()


def test_an_original_that_is_absent_under_a_name_that_is_no_sha256_is_not_copied(app_dir):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    (src / "blobs" / B).unlink()
    (dst / "blobs").mkdir(parents=True)
    (dst / "blobs" / B).write_bytes(b"weights-b")
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    _refused(out, src, "blob-not-copied")


@pytest.mark.parametrize("where", ["top", "beside-the-manifest"])
def test_a_test_file_left_behind_in_the_source_does_not_stop_the_removal_and_is_not_removed(app_dir, where):
    from src.backup.ollama_models import list_models

    src = _seed(app_dir / "old")
    left = (src / "manifests" if where == "top" else _manifest(src).parent) / "oo-move-check.0123abcd.oopart"
    left.write_bytes(b"")
    assert [m.ref for m in list_models(src)] == ["registry.ollama.ai/library/mini:v1"]
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is True and out["removed"] == 3 and "why" not in out
    assert left.is_file()  # passed over: the move removes no leftover
    assert not list((app_dir / "new").rglob("oo-move-check*"))


def test_a_manifest_under_the_test_file_name_is_not_passed_over(app_dir):
    """A model whose tag has the test file's name form shares blob B with the model being moved. The listing does not
    return it, so nothing may be removed: its blob would go and it was never copied."""
    src = _seed_two_models(app_dir / "old")
    other = src / "manifests" / "registry.ollama.ai" / "library" / "other" / MF
    raw = other.read_bytes()
    named = other.with_name("oo-move-check.0badc0de.oopart")
    other.rename(named)
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "manifest-unread"
    assert _all_there(src) and named.read_bytes() == raw and (src / "blobs" / "sha256-ccc").is_file()


@pytest.mark.parametrize("name", ["oo-move-check.0123abcd.oopart", "oo-move-check.0123ABCD.oopart", "v1.0123abcd.oopart"])
def test_only_a_plain_file_with_the_exact_test_file_name_is_passed_over(app_dir, name):
    src = _seed(app_dir / "old")
    left = src / "manifests" / name
    if name == "oo-move-check.0123abcd.oopart":
        left.symlink_to(app_dir / "nowhere")  # the exact name, and not a plain file
    else:
        left.write_bytes(b"")
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "manifest-unread"


# --- row 1004 (R1009): the content check before removal, run on every OS here --------------------------------------------


@pytest.fixture()
def content_check(monkeypatch):
    """The Windows check, switched on wherever the test runs; the look by times is made blind, as Windows' is to a rewrite
    dated back, so only the content check can stop the removal."""
    monkeypatch.setattr(model_store, "_CONTENT_CHECK_BEFORE_REMOVAL", True)


def _blind_look_then(monkeypatch, act) -> None:
    """``_still_the_copy`` as Windows sees a rewrite dated back (it always says the file is what was read), with ``act()``
    run once at its first call: after every copy was read and matched, before the content check and the removal."""
    fired = {"n": 0}

    def _blind(*_a):
        if not fired["n"]:
            fired["n"] = 1
            act()
        return True

    monkeypatch.setattr(model_store, "_still_the_copy", _blind)


@pytest.mark.parametrize("which", ["copy", "original"])
def test_a_rewrite_the_look_cannot_see_keeps_every_original(app_dir, monkeypatch, content_check, which):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    target = (dst if which == "copy" else src) / "blobs" / B  # B is the LAST blob removed: A must stay too

    def _rewrite() -> None:
        st = os.stat(target)
        with open(target, "r+b") as f:
            f.write(b"weights-X")  # same size
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))

    _blind_look_then(monkeypatch, _rewrite)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "content-differs-before-removal"
    assert _all_there(src)


def test_a_comparison_that_fails_keeps_every_original(app_dir, monkeypatch, content_check):
    src = _seed(app_dir / "old")
    real = model_store._digest_of_the_seen_file
    state = {"armed": False, "n": 0}

    def _fails_on_the_third_read_of_the_check(path, seen, **kw):
        if state["armed"]:
            state["n"] += 1
            if state["n"] == 3:
                raise PermissionError(13, "denied")
        return real(path, seen, **kw)

    monkeypatch.setattr(model_store, "_digest_of_the_seen_file", _fails_on_the_third_read_of_the_check)
    _blind_look_then(monkeypatch, lambda: state.update(armed=True))
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "content-differs-before-removal"
    assert _all_there(src)


def test_with_the_content_check_a_true_copy_still_removes_every_original(app_dir, monkeypatch, content_check):
    src = _seed(app_dir / "old")
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is True and out["removed"] == 3 and "why" not in out
    assert not any(p.exists() for p in _originals(src))


def test_the_content_check_reads_the_bytes_now_and_logs_nothing(app_dir, monkeypatch, content_check, caplog):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    read: list[str] = []
    real = model_store._digest_of_the_seen_file
    monkeypatch.setattr(model_store, "_digest_of_the_seen_file", lambda p, seen, **kw: (read.append(str(p)), real(p, seen, **kw))[1])
    caplog.set_level("DEBUG")
    assert model_store.migrate_ollama_store(src, dst, delete_source=True)["removed"] == 3
    # each original and its copy, read from their own names, once each, in the reverse of the removal order
    mf = _originals(src)[2]
    want = [mf, dst / mf.relative_to(src), src / "blobs" / B, dst / "blobs" / B, src / "blobs" / A, dst / "blobs" / A]
    assert sorted(read) == sorted(str(p) for p in want)
    assert read[-2:] == [str(dst / "blobs" / A), str(src / "blobs" / A)]
    assert not any("sha256" in r.getMessage() or str(src) in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("swap", ["copy", "original"])
def test_a_name_swapped_for_another_file_during_the_check_is_not_read_as_the_confirmed_one(app_dir, monkeypatch, content_check,
                                                                                            swap):
    """A good file put at the name for the check, the confirmed one set aside: the handle is not the file that was matched."""
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    target = (dst if swap == "copy" else src) / "blobs" / A

    def _swap_in_a_twin() -> None:
        twin = target.with_name("twin")
        twin.write_bytes(target.read_bytes())
        os.replace(twin, target)  # same bytes, another file

    _blind_look_then(monkeypatch, _swap_in_a_twin)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    # Windows (row 1016): the hold, taken before the content check, finds that the copy's name is no longer the file that was
    # read and refuses first; the page's words for it say so ("no longer the one the app had checked").
    why = "copy-not-held" if model_store._HOLD_COPIES and swap == "copy" else "content-differs-before-removal"
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == why
    assert _all_there(src)


def test_a_confirmed_original_gone_at_the_check_keeps_every_original(app_dir, monkeypatch, content_check):
    src = _seed(app_dir / "old")
    aside = app_dir / "aside"
    _blind_look_then(monkeypatch, lambda: os.replace(src / "blobs" / B, aside))
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "content-differs-before-removal"
    assert (src / "blobs" / A).is_file() and _originals(src)[2].is_file() and aside.is_file()


def test_the_check_is_on_where_the_change_time_is_the_creation_time():
    assert model_store._CONTENT_CHECK_BEFORE_REMOVAL is (os.name == "nt")
    assert "content-differs-before-removal" in model_store.MOVE_REFUSED_WHY


def test_the_page_says_why_in_plain_words_in_every_language():
    root = Path(__file__).resolve().parent.parent
    js = (root / "src" / "static" / "app-ai-tools.js").read_text(encoding="utf-8")
    assert 'r.why === "content-differs-before-removal"' in js
    words = re.search(r'r\.why === "content-differs-before-removal".*?:\s*t\("([^"]+)"\)\)', js, re.S).group(1)
    many = re.search(r'tf\("(Originals deleted: \{removed\}[^"]+)"', js).group(1)
    assert "every original was kept" in words and "Copy the models again" not in words
    assert 'tf("Originals deleted: {removed}.' in js  # more than one folder: some originals may already be gone, said
    for lang in ("ar", "bn", "de", "en", "es", "fr", "hi", "id", "ja", "pt", "ru", "zh"):
        loc = json.loads((root / "src" / "static" / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
        assert loc.get(words), lang
        assert loc.get(many) and "{removed}" in loc[many], lang


# --- R1011 (b): the content check also runs off Windows unless every file is on a filesystem known to keep a change time -----

_LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the type is read from Linux's mount list")


def _types(monkeypatch, kind) -> None:
    monkeypatch.setattr(model_store, "_CONTENT_CHECK_BEFORE_REMOVAL", False)
    monkeypatch.setattr(model_store, "_mount_type", lambda lines, want, real: kind)


@_LINUX
def test_off_windows_a_filesystem_without_a_real_change_time_runs_the_check(app_dir, monkeypatch):
    src = _seed(app_dir / "old")
    dst = app_dir / "new"
    _types(monkeypatch, "exfat")
    target = dst / "blobs" / B

    def _rewrite() -> None:
        st = os.stat(target)
        with open(target, "r+b") as f:
            f.write(b"weights-X")
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))

    _blind_look_then(monkeypatch, _rewrite)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "content-differs-before-removal"
    assert _all_there(src)


@pytest.mark.parametrize("kind", ["vfat", "exfat", "msdos", "ntfs3", "fuseblk", "cifs", "smb3", "nfs", "nfs4", "9p", "fuse.sshfs", "overlay", None])
def test_a_filesystem_not_known_to_keep_a_change_time_needs_the_check(tmp_path, monkeypatch, kind):
    f = tmp_path / "f"
    f.write_bytes(b"x")
    _types(monkeypatch, kind)
    assert model_store._content_check_needed([f]) is True


@_LINUX
def test_on_known_filesystems_the_full_read_is_not_paid(app_dir, monkeypatch):
    src = _seed(app_dir / "old")
    _types(monkeypatch, "ext4")
    read: list[str] = []
    real = model_store._digest_of_the_seen_file
    monkeypatch.setattr(model_store, "_digest_of_the_seen_file", lambda p, seen, **kw: (read.append(str(p)), real(p, seen, **kw))[1])
    out = model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert out["ok"] is True and out["removed"] == 3 and read == []


@pytest.mark.skipif(sys.platform.startswith("linux"), reason="off Linux the type is not read")
def test_off_linux_the_check_always_runs(tmp_path, monkeypatch):
    _types(monkeypatch, "ext4")
    assert model_store._content_check_needed([tmp_path]) is True


def test_a_file_that_cannot_be_looked_at_needs_the_check(tmp_path, monkeypatch):
    _types(monkeypatch, "ext4")
    assert model_store._content_check_needed([tmp_path / "gone"]) is True


def test_windows_always_runs_the_check(tmp_path, monkeypatch):
    monkeypatch.setattr(model_store, "_CONTENT_CHECK_BEFORE_REMOVAL", True)
    monkeypatch.setattr(model_store, "_mount_type", lambda lines, want, real: "ext4")
    assert model_store._content_check_needed([tmp_path]) is True


@_LINUX
def test_a_link_changed_after_the_type_was_read_is_not_trusted(tmp_path, monkeypatch):
    f = tmp_path / "f"
    f.write_bytes(b"x")
    _types(monkeypatch, "ext4")
    real_stat = os.stat
    calls = {"n": 0}

    class _Other:
        st_dev = -1

    def _moved(path, *a, **kw):
        calls["n"] += 1
        return _Other() if calls["n"] == 2 else real_stat(path, *a, **kw)  # the look again, after the type was read

    scope_os(monkeypatch, model_store, stat=_moved)
    assert model_store._keeps_change_time(f, {}) is False


@_LINUX
def test_the_type_of_a_real_folder_is_read(tmp_path):
    st = os.stat(tmp_path)
    with open("/proc/self/mountinfo", encoding="utf-8") as f:
        kind = model_store._mount_type(f.read().splitlines(), f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}", os.path.realpath(tmp_path))
    assert kind, "the mount holding the test folder was not found in /proc/self/mountinfo"
    assert model_store._keeps_change_time(tmp_path, {}) is (kind in model_store._KEEPS_CHANGE_TIME_LINUX)


_MOUNTS = [
    "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw",
    "40 22 8:17 / /media/usb\\040stick rw,relatime shared:2 - exfat /dev/sdb1 rw",
    "41 22 0:45 / /home rw - btrfs /dev/sdc1 rw,subvol=/home",
    "42 22 0:50 / /var/lib/docker/merged rw - overlay overlay rw,lowerdir=/x",
    "bad line",
]


def test_the_mount_list_is_read_by_device_first():
    assert model_store._mount_type(_MOUNTS, "8:17", "/elsewhere") == "exfat"
    assert model_store._mount_type(_MOUNTS, "8:17", "/var/x") == "exfat"  # the device wins over the path's ext4
    assert model_store._mount_type(_MOUNTS, "0:45", "/home/me") == "btrfs"
    assert model_store._mount_type(["bad"], "0:1", "/x") is None


def test_a_device_no_line_carries_is_trusted_only_under_a_filesystem_with_a_device_per_subvolume():
    assert model_store._mount_type(_MOUNTS, "0:99", "/home/me/.ollama") == "btrfs"  # a subvolume's own device
    assert model_store._mount_type(_MOUNTS, "0:99", "/media/usb stick/models") is None
    assert model_store._mount_type(_MOUNTS, "0:99", "/var/lib/docker/merged/models") is None  # an overlay's lower layer
    assert model_store._mount_type(_MOUNTS, "0:99", "/var/x") is None  # another mount namespace, read as this one's /


@_LINUX
def test_a_mount_point_that_is_not_utf8_is_matched_as_realpath_spells_it(tmp_path, monkeypatch):
    # the security read on R1011 (b): mountinfo read with "replace" lost such a line, and the fallback answered the parent btrfs
    weird = os.fsdecode(b"/m\xff")
    lines = ["22 1 0:30 / / rw - btrfs /dev/sda1 rw", "40 22 0:51 / " + os.fsencode(weird).decode("utf-8", "surrogateescape") + " rw - overlay o rw"]
    assert model_store._mount_type(lines, "0:99", weird + "/blob") is None
    src = (model_store.Path(model_store.__file__)).read_text(encoding="utf-8")
    assert 'errors="surrogateescape"' in src
