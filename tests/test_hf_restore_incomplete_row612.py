"""Row 612 (R903(2)): a model a restore left files out of, or that lacks a shard its index names, never reads as cached.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 607 leaves out of a restore every model-cache file not in a safe format. Without this row the cache check asked only
for ``config.json``, so a model missing its tokenizer read as "Downloaded", the Download button went away and the
start was allowed. The restore now records, in the model's own folder, which files it left out and why; the check reads
that record (and the model's own index) and calls the model incomplete, naming the files, until they are on the disk.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from src.backup import hf_layout as H
from src.backup.folder_backup import place_artifact_file_members, restore_folder_backup
from src.llm import vllm_lifecycle as vl

_MODEL = "org/m"
_REPO = "models--org--m"
_REV = "0123456789abcdef0123456789abcdef01234567"
_SNAP = f"{_REPO}/snapshots/{_REV}"


def _safetensors() -> bytes:
    header = json.dumps({"w": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
    return struct.pack("<Q", len(header)) + header + b"\x00\x00\x80\x3f"


def _touch(p: Path, data: bytes) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


@pytest.fixture
def cache(tmp_path, monkeypatch):
    live = tmp_path / "live-hub"
    live.mkdir()
    monkeypatch.setattr(vl, "hf_cache_dir", lambda: live)
    monkeypatch.setattr("src.llm.model_store.legacy_hf_home", lambda: None)
    return live


def _backup(tmp_path: Path, extra: dict[str, bytes]) -> Path:
    bk = tmp_path / "bk"
    hub = bk / "hf_models" / "hub" / _SNAP
    _touch(hub / "config.json", b'{"architectures": ["X"]}')
    _touch(hub / "model.safetensors", _safetensors())
    for name, data in extra.items():
        _touch(hub / name, data)
    _touch(bk / "hf_models" / "hub" / _REPO / "refs" / "main", _REV.encode())
    return bk


def _restore(bk: Path, live: Path) -> dict:
    return restore_folder_backup(bk, categories=["hf_models"], targets={"hf_models": live})


def test_a_model_with_a_file_left_out_reads_incomplete_with_the_file_and_why(tmp_path, cache):
    res = _restore(_backup(tmp_path, {"tokenizer.model": b"\x0a\x05sp"}), cache)
    assert res["refused_format_total"] == 1 and res["hf_record_failed"] == 0
    st = vl.model_cache_state(_MODEL)
    assert st["cached"] is False
    assert st["incomplete_files"] == [{"file": "tokenizer.model", "why": H.HF_REFUSED_BINARY}]
    assert "tokenizer.model" in st["incomplete"]


def test_a_complete_restore_reads_cached_and_writes_no_record(tmp_path, cache):
    _restore(_backup(tmp_path, {"tokenizer.json": b"{}"}), cache)
    assert vl.model_cache_state(_MODEL)["cached"] is True
    assert not (cache / _REPO / H.HF_INCOMPLETE_NAME).exists()


def test_once_the_file_is_downloaded_the_model_reads_complete_again(tmp_path, cache):
    _restore(_backup(tmp_path, {"tokenizer.model": b"\x0a\x05sp"}), cache)
    _touch(cache / _SNAP / "tokenizer.model", b"\x0a\x05sp")  # what a download puts there
    assert vl.model_cache_state(_MODEL)["cached"] is True


def test_a_later_restore_keeps_what_an_earlier_one_left_out(tmp_path, cache):
    _restore(_backup(tmp_path, {"tokenizer.model": b"\x0a\x05sp"}), cache)
    bk2 = tmp_path / "bk2"
    _touch(bk2 / "hf_models" / "hub" / _SNAP / "extra.pt", b"x")
    _restore(bk2, cache)
    files = {g["file"] for g in vl.model_cache_state(_MODEL)["incomplete_files"]}
    assert files == {"tokenizer.model", "extra.pt"}


def test_a_shard_the_index_names_but_that_is_not_there_is_missing(tmp_path, cache):
    idx = json.dumps({"weight_map": {"a": "model-00001.safetensors", "b": "model-00002.safetensors"}}).encode()
    _restore(_backup(tmp_path, {"model.safetensors.index.json": idx, "model-00001.safetensors": _safetensors()}), cache)
    st = vl.model_cache_state(_MODEL)
    assert st["cached"] is False
    assert st["incomplete_files"] == [{"file": "model-00002.safetensors", "why": H.HF_MISSING}]


def test_an_unreadable_record_never_reads_complete(tmp_path, cache):
    _restore(_backup(tmp_path, {}), cache)
    (cache / _REPO / H.HF_INCOMPLETE_NAME).write_bytes(b"\xff not json")
    st = vl.model_cache_state(_MODEL)
    assert st["cached"] is False and st["incomplete_files"][0]["why"] == H.HF_RECORD_UNREADABLE


def test_the_record_never_travels_in_a_backup_or_comes_back_from_one(tmp_path, cache):
    assert not H.hf_member_allowed(f"hub/{_REPO}/{H.HF_INCOMPLETE_NAME}")
    bk = _backup(tmp_path, {})
    _touch(bk / "hf_models" / "hub" / _REPO / H.HF_INCOMPLETE_NAME, json.dumps({"files": []}).encode())
    res = _restore(bk, cache)
    assert res["refused_layout"] == 1 and not (cache / _REPO / H.HF_INCOMPLETE_NAME).exists()


def test_a_model_none_of_whose_files_came_back_reads_incomplete_with_the_reason(tmp_path, cache):
    bk = tmp_path / "bk"
    _touch(bk / "hf_models" / "hub" / _SNAP / "pytorch_model.bin", b"x")
    _restore(bk, cache)
    st = vl.model_cache_state(_MODEL)
    assert st["cached"] is False
    assert st["incomplete_files"] == [{"file": "pytorch_model.bin", "why": H.HF_REFUSED_PICKLE}]


def test_the_artifact_path_records_too(tmp_path, cache):
    staging = tmp_path / "staging"
    members = []
    for i, (name, data) in enumerate({"config.json": b"{}", "model.safetensors": _safetensors(),
                                      "tokenizer.model": b"\x0a\x05sp"}.items()):
        _touch(staging / f"m{i}", data)
        members.append({"category": "hf_models", "rel": f"hub/{_SNAP}/{name}", "name": f"m{i}"})
    res = place_artifact_file_members(staging, members, targets={"hf_models": cache}, place_hf=True)
    assert res["refused_format_total"] == 1 and res["hf_record_failed"] == 0
    assert vl.model_cache_state(_MODEL)["incomplete_files"] == [{"file": "tokenizer.model", "why": H.HF_REFUSED_BINARY}]


def test_the_page_names_the_files_and_keeps_the_download_button():
    js = (Path(__file__).resolve().parents[1] / "src/static/app-ai-tools.js").read_text(encoding="utf-8")
    assert "m.incomplete_files" in js and 'pill warn">${esc(t("Incomplete"))}' in js
    key = ("{n} of its files are not on this computer ({files}): a restore left them out or they are missing. "
           "Download it again to complete it.")
    assert key in js
    for f in sorted((Path(__file__).resolve().parents[1] / "src/static/locales").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        assert d.get(key) and d.get("Incomplete"), f.name


# -- Fourth security read ---------------------------------------------------------------------------------------------


def test_a_stopped_restore_leaves_what_it_never_reached_on_the_record(tmp_path, cache):
    bk = _backup(tmp_path, {"tokenizer.json": b"{}"})
    calls = {"n": 0}

    def stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 2  # a few files in, then the person presses Stop

    res = restore_folder_backup(bk, categories=["hf_models"], targets={"hf_models": cache}, should_stop=stop)
    assert res["stopped"] is True
    st = vl.model_cache_state(_MODEL)
    assert st["cached"] is not True
    assert all(g["why"] == H.HF_NOT_RESTORED for g in st.get("incomplete_files") or [{"why": H.HF_NOT_RESTORED}])


def test_a_restore_that_dies_part_way_is_never_complete(tmp_path, cache):
    """The plan is recorded before anything is placed: a config that landed before the process died is not enough."""
    H.record_hf_left_out(cache, [(f"hub/{_SNAP}/config.json", H.HF_NOT_RESTORED),
                                 (f"hub/{_SNAP}/model.safetensors", H.HF_NOT_RESTORED)], create=True)
    _touch(cache / _SNAP / "config.json", b"{}")
    st = vl.model_cache_state(_MODEL)
    assert st["cached"] is False
    assert st["incomplete_files"] == [{"file": "model.safetensors", "why": H.HF_NOT_RESTORED}]


def test_a_linked_member_is_recorded_too(tmp_path, cache):
    import os

    if not hasattr(os, "symlink") or os.name == "nt":
        pytest.skip("needs POSIX symlinks")
    bk = _backup(tmp_path, {})
    (bk / "hf_models" / "hub" / _SNAP / "model.safetensors").unlink()
    _touch(tmp_path / "elsewhere", _safetensors())
    os.symlink(tmp_path / "elsewhere", bk / "hf_models" / "hub" / _SNAP / "model.safetensors")
    _restore(bk, cache)
    st = vl.model_cache_state(_MODEL)
    assert st["cached"] is False and {g["file"] for g in st["incomplete_files"]} == {"model.safetensors"}


def test_a_complete_older_revision_never_hides_a_newer_gap(tmp_path, cache):
    old = cache / _REPO / "snapshots" / ("f" * 40)
    _touch(old / "config.json", b"{}")
    _touch(old / "model.safetensors", _safetensors())
    _restore(_backup(tmp_path, {"tokenizer.model": b"\x0a\x05sp"}), cache)
    assert vl.model_cache_state(_MODEL)["cached"] is False


def test_a_complete_legacy_copy_is_never_offered_over_an_incomplete_app_copy(tmp_path, cache, monkeypatch):
    legacy = tmp_path / "legacy"
    _touch(legacy / "hub" / _SNAP / "config.json", b"{}")
    monkeypatch.setattr("src.llm.model_store.legacy_hf_home", lambda: legacy)
    _restore(_backup(tmp_path, {"tokenizer.model": b"\x0a\x05sp"}), cache)
    st = vl.model_cache_state(_MODEL)
    assert st["cached"] is False and st["location"] == "app"


def test_a_leftover_temp_file_is_never_deleted_and_the_record_is_written(tmp_path, cache):
    import os

    _touch(cache / _SNAP / "config.json", b"{}")
    stray = cache / _REPO / f"{H.HF_INCOMPLETE_NAME}.{os.getpid()}.tmp"
    stray.write_bytes(b"mine")
    assert H.record_hf_left_out(cache, [(f"hub/{_SNAP}/tokenizer.model", "x")]) == 0
    assert stray.read_bytes() == b"mine"
    assert vl.model_cache_state(_MODEL)["cached"] is False


def test_an_unreadable_record_is_never_overwritten(tmp_path, cache):
    _touch(cache / _SNAP / "config.json", b"{}")
    rec = cache / _REPO / H.HF_INCOMPLETE_NAME
    rec.write_bytes(b"\xff")
    assert H.record_hf_left_out(cache, [(f"hub/{_SNAP}/tokenizer.model", "x")]) == 1
    assert rec.read_bytes() == b"\xff" and vl.model_cache_state(_MODEL)["cached"] is False


def test_an_index_that_is_not_a_regular_file_is_never_opened(tmp_path, cache):
    import os

    if not hasattr(os, "mkfifo"):
        pytest.skip("needs FIFOs")
    _touch(cache / _SNAP / "config.json", b"{}")
    os.mkfifo(cache / _SNAP / "model.safetensors.index.json")  # opening it for reading would block
    st = vl.model_cache_state(_MODEL)  # returns at all: the index was never opened
    # Row 616: an index that is not a file cannot be read, so the model is never read as complete.
    assert st["cached"] is False
    assert {"file": "model.safetensors.index.json", "why": H.HF_INDEX_UNREADABLE} in st["incomplete_files"]


# -- Fifth security read ----------------------------------------------------------------------------------------------


def test_refs_main_names_the_revision_whose_index_is_judged(tmp_path, cache):
    """A shard missing from an older revision does not hold back the one the loader opens."""
    old = cache / _REPO / "snapshots" / _REV
    _touch(old / "config.json", b"{}")
    _touch(old / "model.safetensors.index.json", json.dumps({"weight_map": {"a": "gone.safetensors"}}).encode())
    new = cache / _REPO / "snapshots" / ("e" * 40)
    _touch(new / "config.json", b"{}")
    _touch(cache / _REPO / "refs" / "main", b"e" * 40)
    assert vl.model_cache_state(_MODEL)["cached"] is True
    (cache / _REPO / "refs" / "main").write_bytes(_REV.encode())
    assert vl.model_cache_state(_MODEL)["cached"] is False


def test_any_recorded_file_not_on_the_disk_keeps_the_model_incomplete_whatever_its_revision(tmp_path, cache):
    old = cache / _REPO / "snapshots" / ("f" * 40)
    _touch(old / "config.json", b"{}")
    _touch(old / "model.safetensors", _safetensors())
    H.record_hf_left_out(cache, [(f"hub/{_REPO}/snapshots/{'e' * 40}/model.safetensors", "x")])
    assert vl.model_cache_state(_MODEL)["cached"] is False


def test_a_refused_config_of_a_newer_revision_keeps_the_model_incomplete(tmp_path, cache):
    """Lane F (a): the config is the file left out, so its revision has no config for a per-revision look to find."""
    old = cache / _REPO / "snapshots" / ("f" * 40)
    _touch(old / "config.json", b"{}")
    _touch(old / "model.safetensors", _safetensors())
    bk = tmp_path / "bk"
    hub = bk / "hf_models" / "hub" / _SNAP
    _touch(hub / "config.json", b"\xff not json")
    _touch(hub / "model.safetensors", _safetensors())
    _touch(bk / "hf_models" / "hub" / _REPO / "refs" / "main", _REV.encode())
    res = _restore(bk, cache)
    assert res["refused_format_total"] == 1
    st = vl.model_cache_state(_MODEL)
    assert st["cached"] is False and {"file": "config.json", "why": H.HF_REFUSED_BINARY} in st["incomplete_files"]


def test_a_restore_stopped_after_its_first_file_keeps_the_model_incomplete(tmp_path, cache):
    """Lane F (b): an older complete revision is there, and the newer one stopped after one file."""
    old = cache / _REPO / "snapshots" / ("f" * 40)
    _touch(old / "config.json", b"{}")
    _touch(old / "model.safetensors", _safetensors())
    calls = {"n": 0}

    def stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 1

    res = restore_folder_backup(_backup(tmp_path, {"tokenizer.json": b"{}"}), categories=["hf_models"],
                                targets={"hf_models": cache}, should_stop=stop)
    assert res["stopped"] is True
    assert vl.model_cache_state(_MODEL)["cached"] is False


def test_a_download_clears_the_record_an_unreadable_one_included(tmp_path, cache):
    _restore(_backup(tmp_path, {"tokenizer.model": b"\x0a\x05sp"}), cache)
    H.hf_clear_record(cache / _REPO)
    assert not (cache / _REPO / H.HF_INCOMPLETE_NAME).exists()
    (cache / _REPO / H.HF_INCOMPLETE_NAME).write_bytes(b"\xff")
    assert vl.model_cache_state(_MODEL)["cached"] is False
    H.hf_clear_record(cache / _REPO)
    assert vl.model_cache_state(_MODEL)["cached"] is True


def test_a_name_that_is_not_valid_text_is_shown_never_a_failure(tmp_path, cache):
    _touch(cache / _SNAP / "config.json", b"{}")
    H.record_hf_left_out(cache, [(f"hub/{_SNAP}/tok\udcff.model", "x")])
    st = vl.model_cache_state(_MODEL)
    json.dumps(st["incomplete_files"]).encode("utf-8")  # what the API sends
    assert st["incomplete_files"][0]["file"] == "tok�.model"


def test_the_list_is_capped_and_the_count_is_whole(tmp_path, cache):
    _touch(cache / _SNAP / "config.json", b"{}")
    H.record_hf_left_out(cache, [(f"hub/{_SNAP}/f{i}.txt", "x") for i in range(120)])
    st = vl.model_cache_state(_MODEL)
    assert len(st["incomplete_files"]) == 50 and st["incomplete_count"] == 120


def test_an_index_naming_too_many_shards_is_one_gap(tmp_path, cache):
    _touch(cache / _SNAP / "config.json", b"{}")
    wm = {f"t{i}": f"s{i}.safetensors" for i in range(H._INDEX_SHARDS_MAX + 1)}
    _touch(cache / _SNAP / "model.safetensors.index.json", json.dumps({"weight_map": wm}).encode())
    st = vl.model_cache_state(_MODEL)
    assert st["incomplete_files"] == [{"file": "model.safetensors.index.json", "why": H.HF_INDEX_TOO_LARGE}]


def test_a_model_the_restore_never_reaches_gets_no_folder(tmp_path, cache):
    staging = tmp_path / "staging"
    members = [{"category": "hf_models", "rel": f"hub/models--x--{i}/snapshots/{_REV}/config.json", "name": f"m{i}"}
               for i in range(50)]  # listed, but the artifact carries none of them
    res = place_artifact_file_members(staging, members, targets={"hf_models": cache}, place_hf=True)
    assert res["missing_total"] == 50 and not any(cache.iterdir())
