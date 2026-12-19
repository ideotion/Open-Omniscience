"""Row 1016 (R1060): on Windows the model move holds each copy shut to writing and deleting from just before its content
check until the removal loop ends, so a copy cannot change between the check and the removal of its original. A copy that
cannot be held so keeps every original.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import pytest

from src.llm import model_store

A, B = "sha256-aaa", "sha256-bbb"
_OLD = 10 * 24 * 3600
_WINDOWS = pytest.mark.skipif(os.name != "nt", reason="the share mode that denies writing is Windows'")


@pytest.fixture()
def app_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("src.llm.model_store.data_dir", lambda: tmp_path)
    for var in ("OLLAMA_MODELS", "HF_HOME", "HF_HUB_CACHE"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def _seed(root: Path) -> Path:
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


def _copies(dst: Path) -> list[Path]:
    return [dst / "blobs" / A, dst / "blobs" / B, dst / "manifests" / "registry.ollama.ai" / "library" / "mini" / "v1"]


def test_the_hold_runs_on_windows_only():
    assert model_store._HOLD_COPIES is (os.name == "nt")
    assert "copy-not-held" in model_store.MOVE_REFUSED_WHY


@pytest.fixture()
def fake_hold(monkeypatch):
    """The hold switched on wherever the test runs, with a recorder in place of the Windows handle."""
    monkeypatch.setattr(model_store, "_CONTENT_CHECK_BEFORE_REMOVAL", True)
    monkeypatch.setattr(model_store, "_HOLD_COPIES", True)
    calls: list = []
    answer = {"held": True}
    real_match = model_store._contents_match

    def _hold(self, placed, seen):
        calls.append(("hold", Path(placed), seen))
        return answer["held"]

    def _close(self):
        calls.append(("close",))

    def _match(original, placed, seen, was):
        calls.append(("compare", Path(placed)))
        return real_match(original, placed, seen, was)

    monkeypatch.setattr(model_store._HeldCopies, "hold", _hold)
    monkeypatch.setattr(model_store._HeldCopies, "close", _close)
    monkeypatch.setattr(model_store, "_contents_match", _match)
    return calls, answer


def test_each_copy_is_held_before_its_content_check_and_all_are_closed_after_the_removal(app_dir, fake_hold):
    calls, _ = fake_hold
    src, dst = _seed(app_dir / "old"), app_dir / "new"
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is True and out["removed"] == 3
    held = [c[1] for c in calls if c[0] == "hold"]
    compared = [c[1] for c in calls if c[0] == "compare"]
    assert sorted(held) == sorted(_copies(dst)) and held == compared
    for i, c in enumerate(calls):  # each hold comes straight before the comparison of the same copy
        if c[0] == "hold":
            assert calls[i + 1] == ("compare", c[1])
    assert calls[-1] == ("close",) and sum(c[0] == "close" for c in calls) == 1
    assert all(isinstance(c[2], tuple) and len(c[2]) == 5 for c in calls if c[0] == "hold")


def test_a_copy_that_cannot_be_held_keeps_every_original(app_dir, fake_hold):
    calls, answer = fake_hold
    answer["held"] = False
    src, dst = _seed(app_dir / "old"), app_dir / "new"
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "copy-not-held"
    assert all(p.is_file() for p in _originals(src))
    assert not any(c[0] == "compare" for c in calls)  # refused before any content is compared
    assert calls[-1] == ("close",)


def test_the_handles_are_closed_when_the_content_check_refuses(app_dir, fake_hold, monkeypatch):
    calls, _ = fake_hold
    monkeypatch.setattr(model_store, "_contents_match", lambda *a: False)
    src, dst = _seed(app_dir / "old"), app_dir / "new"
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["why"] == "content-differs-before-removal" and out["removed"] == 0
    assert calls[-1] == ("close",)


def test_the_handles_are_closed_when_the_removal_raises(app_dir, fake_hold, monkeypatch):
    calls, _ = fake_hold

    real = model_store._still_the_copy

    def _boom(*a):
        if any(c[0] == "hold" for c in calls):  # the look inside the removal loop, after the copies were held
            raise RuntimeError("stop")
        return real(*a)

    monkeypatch.setattr(model_store, "_still_the_copy", _boom)
    src = _seed(app_dir / "old")
    with pytest.raises(RuntimeError):
        model_store.migrate_ollama_store(src, app_dir / "new", delete_source=True)
    assert calls[-1] == ("close",)


def test_the_ui_says_the_refusal_in_every_language():
    root = Path(__file__).resolve().parents[1]
    js = (root / "src" / "static" / "app-ai-tools.js").read_text(encoding="utf-8")
    assert 'r.why === "copy-not-held"' in js
    keys = re.findall(r'(?:t|tf)\("((?:Originals deleted: \{removed\}\. In at least one model folder, another program|'
                      r'Nothing was deleted: just before deletion, another program)[^"]*)"', js)
    assert len(keys) == 2
    for loc in (root / "src" / "static" / "locales").glob("*.json"):
        data = json.loads(loc.read_text(encoding="utf-8"))
        for k in keys:
            assert data.get(k), (loc.name, k[:40])
            if "{removed}" in k:
                assert "{removed}" in data[k], loc.name


# --- Windows: the real share mode ----------------------------------------------------------------------------------------


def _refused(act) -> bool:
    try:
        act()
    except PermissionError:
        return True
    except OSError as exc:  # a sharing violation can surface as another OSError subclass
        return getattr(exc, "winerror", None) in (32, 5)
    return False


@_WINDOWS
def test_a_copy_cannot_be_written_renamed_or_deleted_between_its_check_and_the_removal(app_dir, monkeypatch):
    """The Windows CI proof R1060 asks for: in the window between the content check and the removal, a write, a rename
    over the copy and a deletion of the copy are each refused, and the removal then runs with the copies intact."""
    src, dst = _seed(app_dir / "old"), app_dir / "new"
    real, real_match = model_store._still_the_copy, model_store._contents_match
    tried: dict[str, list[bool]] = {"write": [], "replace": [], "delete": []}
    checked = {"n": 0}

    def _match(*a):
        checked["n"] += 1
        return real_match(*a)

    def _in_the_window(*a):
        # The first look after the content check is the removal loop's: every copy is held by then.
        if checked["n"] == 3 and not tried["write"]:
            for placed in _copies(dst):
                def _write(p=placed):
                    with open(p, "r+b") as f:
                        f.write(b"X")

                other = placed.with_name(placed.name + ".other")
                other.write_bytes(b"other")
                tried["write"].append(_refused(_write))
                tried["replace"].append(_refused(lambda p=placed, o=other: os.replace(o, p)))
                tried["delete"].append(_refused(lambda p=placed: os.unlink(p)))
                other.unlink()
        return real(*a)

    monkeypatch.setattr(model_store, "_still_the_copy", _in_the_window)
    monkeypatch.setattr(model_store, "_contents_match", _match)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert tried["write"] == [True, True, True], tried
    assert tried["replace"] == [True, True, True], tried
    assert tried["delete"] == [True, True, True], tried
    assert out["ok"] is True and out["removed"] == 3
    assert (dst / "blobs" / A).read_bytes() == b"weights-a" and (dst / "blobs" / B).read_bytes() == b"weights-b"
    with open(dst / "blobs" / A, "r+b") as f:  # closed again once the removal ended
        f.write(b"w")


@_WINDOWS
def test_a_copy_another_program_holds_open_for_writing_keeps_every_original(app_dir, monkeypatch):
    src, dst = _seed(app_dir / "old"), app_dir / "new"
    holder: dict = {}

    # Another program opens a copy for writing after the copies were confirmed, just before the first hold. (Hooked on the hold
    # itself: on Windows the hold block runs without asking _content_check_needed, so a hook there never ran: Opus read B of #2744.)
    real_hold = model_store._HeldCopies.hold

    def _hold(self, placed, seen):
        if "f" not in holder:
            holder["f"] = open(dst / "blobs" / B, "r+b")  # noqa: SIM115 - held across the run on purpose
        return real_hold(self, placed, seen)

    monkeypatch.setattr(model_store._HeldCopies, "hold", _hold)
    try:
        out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    finally:
        if "f" in holder:
            holder["f"].close()
    assert "f" in holder, "the hook before the first hold never ran"
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "copy-not-held"
    assert all(p.is_file() for p in _originals(src))


@_WINDOWS
def test_a_hold_whose_name_no_longer_is_the_file_read_is_refused(tmp_path):
    f = tmp_path / "copy"
    f.write_bytes(b"abc")
    st = os.lstat(f)
    good = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    held = model_store._HeldCopies()
    try:
        assert held.hold(f, good) is True
        assert held.hold(f, (*good[:2], good[2] + 1, *good[3:])) is False
        assert held.hold(tmp_path / "gone", good) is False
    finally:
        held.close()
    with open(f, "r+b") as h:  # every handle closed
        h.write(b"z")


def test_the_hold_runs_even_where_the_content_check_alone_would_be_skipped(app_dir, fake_hold, monkeypatch):
    calls, _ = fake_hold
    monkeypatch.setattr(model_store, "_CONTENT_CHECK_BEFORE_REMOVAL", False)
    monkeypatch.setattr(model_store, "_content_check_needed", lambda files: False)
    src, dst = _seed(app_dir / "old"), app_dir / "new"
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is True and out["removed"] == 3
    assert sorted(c[1] for c in calls if c[0] == "hold") == sorted(_copies(dst))


@_WINDOWS
def test_a_file_system_that_does_not_enforce_the_hold_keeps_every_original(app_dir, monkeypatch):
    """Security read S2 of #2744 (R1060 "or the filesystem doesn't honour it"): a hold the probe cannot show enforced is not a
    hold. Here the probe says so; the real handle is taken, let go of again, and every original stays."""
    src, dst = _seed(app_dir / "old"), app_dir / "new"
    monkeypatch.setattr(model_store._HeldCopies, "_honoured", lambda self, placed: False)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] is False and out["removed"] == 0 and out["why"] == "copy-not-held"
    assert all(p.is_file() for p in _originals(src))
    with open(dst / "blobs" / A, "r+b") as f:  # the hold that was not enforced was let go of at once
        f.write(b"w")


@_WINDOWS
def test_the_probe_finds_the_hold_enforced_on_the_runners_own_drive(tmp_path):
    """On NTFS the probe after a real hold answers a sharing violation, so the hold counts (the proof the probe is not always
    False)."""
    f = tmp_path / "copy.bin"
    f.write_bytes(b"x")
    st = os.lstat(f)
    held = model_store._HeldCopies()
    try:
        assert held.hold(f, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)) is True
        assert held._honoured(f) is True
    finally:
        held.close()
