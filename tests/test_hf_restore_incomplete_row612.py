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


def test_a_model_none_of_whose_files_came_back_reads_absent_not_incomplete(tmp_path, cache):
    bk = tmp_path / "bk"
    _touch(bk / "hf_models" / "hub" / _SNAP / "pytorch_model.bin", b"x")
    _restore(bk, cache)
    st = vl.model_cache_state(_MODEL)
    assert st["cached"] is False and not st.get("incomplete_files")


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
