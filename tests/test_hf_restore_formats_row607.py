"""Row 607 (R899): a restore places only safetensors, GGUF and text in the Hugging Face model cache.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Every other file a backup carries there is left out and listed as not restored, with its reason. The format is told
by the file's bytes and by its name together, so a renamed file gains nothing. Both restore paths are pinned: a
folder backup, and the files an encrypted artifact carries.
"""

from __future__ import annotations

import json
import pickle
import struct
from pathlib import Path

import pytest

from src.backup import hf_layout as H
from src.backup.folder_backup import (
    collect_hf_model_items,
    place_artifact_file_members,
    restore_folder_backup,
    write_folder_backup,
)

_SNAP = "models--org--m/snapshots/r1"


def _safetensors() -> bytes:
    header = json.dumps({"w": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
    return struct.pack("<Q", len(header)) + header + b"\x00\x00\x80\x3f"


class _Inert:
    """A pickled object of a class (any GLOBAL opcode is what an unpickler resolves on load)."""


_PICKLE = pickle.dumps(_Inert(), protocol=2)
_PICKLE_TEXT = b"(lp0\nI1\naI2\na."  # protocol 0: plain ASCII
_ZIP = b"PK\x03\x04" + b"\x00" * 60  # the zip container a newer torch save writes

KEPT = {
    "model.safetensors": _safetensors(),
    "weights.bin.safetensors": _safetensors(),
    "renamed-safetensors.bin": _safetensors(),  # the bytes decide: a safetensors file under a weight name is kept
    "model-q4.gguf": b"GGUF" + b"\x03\x00\x00\x00" + b"\x00" * 24,
    "config.json": b'{"architectures": ["X"]}',
    "tokenizer.json": '{"vocab": {"é": 1}}'.encode(),
    "merges.txt": b"a b\nc d\n",
    "README.md": b"# model\n",
    ".gitattributes": b"*.bin filter=lfs\n",
}
REFUSED = {
    "pytorch_model.bin": (_PICKLE, H.HF_REFUSED_PICKLE),
    "model.pt": (_ZIP, H.HF_REFUSED_PICKLE),
    "model.pth": (_PICKLE, H.HF_REFUSED_PICKLE),
    "x.pkl": (_PICKLE, H.HF_REFUSED_PICKLE),
    "last.ckpt": (_PICKLE, H.HF_REFUSED_PICKLE),
    "training_args.bin": (_PICKLE_TEXT, H.HF_REFUSED_PICKLE),  # text bytes, weight name: refused
    "config-not.json": (_PICKLE, H.HF_REFUSED_BINARY),  # pickle bytes under a text name: refused
    "weights": (_ZIP, H.HF_REFUSED_BINARY),
    "tokenizer.model": (b"\x0a\x05\x00\x01\x02\xff\xfe", H.HF_REFUSED_BINARY),
    "modeling_x.py": (b"import os\n", H.HF_REFUSED_CODE),
}


@pytest.mark.parametrize("name", sorted(KEPT))
def test_safe_formats_are_kept(name):
    data = KEPT[name]
    assert H.hf_format_refusal(data, name, len(data)) is None


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_everything_else_is_refused_with_its_reason(name):
    data, why = REFUSED[name]
    assert H.hf_format_refusal(data, name, len(data)) == why


def test_a_bad_safetensors_header_is_not_safetensors():
    bogus = struct.pack("<Q", 10**12) + b"{" + b"\x00" * 20
    assert H.hf_format_refusal(bogus, "model.safetensors", len(bogus)) == H.HF_REFUSED_BINARY
    claims_past_end = struct.pack("<Q", 500) + b'{"a":1}'
    assert H.hf_format_refusal(claims_past_end, "x.bin", len(claims_past_end)) == H.HF_REFUSED_PICKLE


def test_a_long_text_file_cut_inside_a_character_is_still_text():
    data = ("é" * 40_000).encode()  # 80,000 bytes; the sniff reads 64 KiB, and may cut a character in two
    head = data[: H.HF_SNIFF_BYTES - 1]
    assert H.hf_format_refusal(head, "vocab.txt", len(data)) is None


@pytest.fixture
def no_hf_env(monkeypatch):
    for v in ("HF_HUB_CACHE", "HF_HOME"):
        monkeypatch.delenv(v, raising=False)
    return monkeypatch


def _cache_with_everything(home: Path) -> None:
    snap = home / "hub" / _SNAP
    snap.mkdir(parents=True)
    (home / "hub" / "models--org--m" / "refs").mkdir(parents=True)
    (home / "hub" / "models--org--m" / "refs" / "main").write_text("r1", encoding="utf-8")
    for n, data in KEPT.items():
        (snap / n).write_bytes(data)
    for n, (data, _why) in REFUSED.items():
        (snap / n).write_bytes(data)


def test_a_folder_restore_places_only_the_safe_formats_and_lists_the_rest(tmp_path, no_hf_env):
    _cache_with_everything(tmp_path / "a")
    bk = tmp_path / "bk"
    write_folder_backup(bk, collect_hf_model_items(tmp_path / "a"))
    live = tmp_path / "live"
    res = restore_folder_backup(bk, categories=["hf_models"], targets={"hf_models": live})
    snap = live / _SNAP
    for n, data in KEPT.items():
        assert (snap / n).read_bytes() == data, n
    for n in REFUSED:
        assert not (snap / n).exists(), n
        assert not (snap / (n + ".oopart")).exists(), n
    listed = {(u["rel"].rsplit("/", 1)[-1], u["why"]) for u in res["refused_format"]}
    assert listed == {(n, why) for n, (_d, why) in REFUSED.items()}
    assert res["refused_format_total"] == len(REFUSED) and res["incomplete"] is True
    assert res["restored"] == len(KEPT) + 1  # the ref too


def test_an_artifact_restore_places_only_the_safe_formats_and_lists_the_rest(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    members = []
    for i, (n, data) in enumerate([*KEPT.items(), *((n, d) for n, (d, _w) in REFUSED.items())]):
        (staging / f"m{i}").write_bytes(data)
        members.append({"category": "hf_models", "rel": f"hub/{_SNAP}/{n}", "name": f"m{i}"})
    live = tmp_path / "cache"
    out = place_artifact_file_members(staging, members, targets={"hf_models": live}, place_hf=True)
    for n, data in KEPT.items():
        assert (live / _SNAP / n).read_bytes() == data, n
    for n in REFUSED:
        assert not (live / _SNAP / n).exists(), n
    listed = {(r["rel"].rsplit("/", 1)[-1], r["why"]) for r in out["refused"]}
    assert listed == {(n, f"model file format: {why}") for n, (_d, why) in REFUSED.items()}
    assert out["placed"] == len(KEPT) and out["incomplete"] is True
    assert out["refused_format_total"] == len(REFUSED)


def test_other_categories_are_not_sniffed(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "w").write_bytes(_PICKLE)
    out = place_artifact_file_members(staging, [{"category": "wiki_dumps", "rel": "a.bin", "name": "w"}],
                                      targets={"wiki_dumps": tmp_path / "wiki"})
    assert out["placed"] == 1 and (tmp_path / "wiki" / "a.bin").read_bytes() == _PICKLE
