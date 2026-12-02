"""Row 616: a model-cache JSON file is never parsed when it holds more values than any real one does.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Python's JSON parser costs memory per VALUE, not per byte: measured 38 to 70 bytes per value, so 64 MB of ``{},{},...``
(under the 64 MB file cap) took about 1.6 GB to check. Before any parse, the values are now counted from the bytes
(``,`` ``:``, and ``[`` ``{`` weighted by what they cost) and a file weighing more than ``_JSON_MAX_VALUES`` is refused
unparsed, as a file too large to check already was. The heaviest real tokenizer.json shape (262,144 entries, no indentation,
merges as pairs) weighs about 2.6 M against a cap of 5 M.
"""

from __future__ import annotations

import json
import random

import pytest

from src.backup import hf_layout as H

_REV = "a" * 40


def _file(tmp_path, name: str, data: bytes):
    p = tmp_path / name
    p.write_bytes(data)
    return p


def _refusal(tmp_path, name: str, data: bytes):
    return H.hf_file_refusal(_file(tmp_path, name, data), f"hub/models--o--m/snapshots/{_REV}/{name}")


@pytest.fixture
def no_parse(monkeypatch):
    calls = []
    real = json.loads

    def counting(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(json, "loads", counting)
    return calls


def test_a_json_file_with_more_values_than_the_cap_is_refused_before_any_parse(tmp_path, monkeypatch, no_parse):
    monkeypatch.setattr(H, "_JSON_MAX_VALUES", 1000)
    assert _refusal(tmp_path, "tokenizer.json", b"[" + b"{}," * 1000 + b"{}]") == H.HF_REFUSED_BINARY
    assert no_parse == [], "the file was parsed before it was refused"


def test_a_json_file_at_the_cap_is_still_checked_and_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(H, "_JSON_MAX_VALUES", 1000)
    assert _refusal(tmp_path, "tokenizer.json", b"[" + b"{}," * 198 + b"{}]") is None


def test_the_cap_admits_the_largest_real_vocabulary_in_its_densest_shape():
    """A 262,144-entry vocabulary (Gemma 3's) with twice as many merges stored as pairs, unindented: the heaviest real
    tokenizer.json shape. Measured on a tenth of it and scaled, with half the cap again to spare."""
    random.seed(616)
    alpha = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ\u0120\u2581"
    keys: set[str] = set()
    while len(keys) < 26215:
        keys.add("".join(random.choice(alpha) for _ in range(random.choice([1, 2, 3, 3, 4, 4, 5, 5, 6, 7, 8, 10, 12]))))
    vocab = list(keys)
    merges = [[vocab[i % len(vocab)], vocab[(i * 7 + 1) % len(vocab)]] for i in range(2 * len(vocab))]
    doc = {"model": {"type": "BPE", "vocab": {k: i for i, k in enumerate(vocab)}, "merges": merges}}
    data = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()
    assert H._json_value_bound(data) * 10 * 1.5 <= H._JSON_MAX_VALUES


def test_a_one_key_object_weighs_more_than_a_plain_value():
    """One-key objects cost about 370 bytes for three delimiters, so ``{`` weighs more than ``,``."""
    assert H._json_value_bound(b'[{"a":"b"}]') > H._json_value_bound(b'["a","b","c"]')


def test_an_index_too_large_to_read_is_a_gap_never_a_complete_model(tmp_path, monkeypatch):
    monkeypatch.setattr(H, "_JSON_MAX_VALUES", 1000)
    rev = tmp_path / "models--o--m" / "snapshots" / _REV
    rev.mkdir(parents=True)
    wm = {f"t{i}": "model.safetensors" for i in range(1000)}
    (rev / "model.safetensors.index.json").write_text(json.dumps({"weight_map": wm}), encoding="utf-8")
    gaps = H.hf_revision_gaps(tmp_path / "models--o--m", rev)
    assert gaps == [{"file": "model.safetensors.index.json", "why": H.HF_INDEX_TOO_LARGE}]


def test_an_index_over_the_byte_cap_is_a_gap_too(tmp_path, monkeypatch):
    monkeypatch.setattr(H, "_INDEX_MAX", 100)
    rev = tmp_path / "models--o--m" / "snapshots" / _REV
    rev.mkdir(parents=True)
    (rev / "model.safetensors.index.json").write_text(json.dumps({"weight_map": {f"t{i}": "model.safetensors" for i in range(50)}}), encoding="utf-8")
    assert H.hf_revision_gaps(tmp_path / "models--o--m", rev) == [
        {"file": "model.safetensors.index.json", "why": H.HF_INDEX_TOO_LARGE}]


def test_a_record_with_more_values_than_the_cap_reads_as_unreadable(tmp_path, monkeypatch, no_parse):
    monkeypatch.setattr(H, "_JSON_MAX_VALUES", 1000)
    root = tmp_path / "models--o--m"
    root.mkdir()
    (root / H.HF_INCOMPLETE_NAME).write_bytes(b'{"files": [' + b"{}," * 1000 + b"{}]}")
    assert H.hf_record_gaps(root) == [{"file": H.HF_INCOMPLETE_NAME, "why": H.HF_RECORD_UNREADABLE}]
    assert no_parse == []


def test_a_safetensors_header_with_more_values_than_the_cap_is_refused_before_any_parse(tmp_path, monkeypatch, no_parse):
    """The safetensors header is JSON too: 63 MB of ``[]`` in its metadata took about 1.5 GB to check."""
    monkeypatch.setattr(H, "_JSON_MAX_VALUES", 1000)
    header = b'{"__metadata__":[' + b"[]," * 1000 + b"[]]}"
    data = len(header).to_bytes(8, "little") + header
    assert _refusal(tmp_path, "model.safetensors", data) == H.HF_REFUSED_BINARY
    assert no_parse == []


def test_a_safetensors_header_under_the_cap_is_still_checked(tmp_path, monkeypatch):
    monkeypatch.setattr(H, "_JSON_MAX_VALUES", 1000)
    header = json.dumps({"t": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
    data = len(header).to_bytes(8, "little") + header + b"\0" * 4
    assert _refusal(tmp_path, "model.safetensors", data) is None


@pytest.mark.parametrize("body", [b'{"weight_map": {"a": "m.safetensors"', b'{"weight_map": ["m.safetensors"]}', b"\xff\xfe",
                                  b"[" * 5000 + b"]" * 5000, b"{}"])
def test_an_index_that_cannot_be_read_is_a_gap_never_a_complete_model(tmp_path, body):
    rev = tmp_path / "models--o--m" / "snapshots" / _REV
    rev.mkdir(parents=True)
    (rev / "model.safetensors.index.json").write_bytes(body)
    assert H.hf_revision_gaps(tmp_path / "models--o--m", rev) == [
        {"file": "model.safetensors.index.json", "why": H.HF_INDEX_UNREADABLE}]


@pytest.mark.skipif(not hasattr(__import__("os"), "symlink"), reason="no links here")
def test_an_index_that_links_to_a_missing_blob_is_a_gap(tmp_path):
    import os

    rev = tmp_path / "models--o--m" / "snapshots" / _REV
    rev.mkdir(parents=True)
    try:
        os.symlink(tmp_path / "models--o--m" / "blobs" / "gone", rev / "model.safetensors.index.json")
    except OSError:
        pytest.skip("this system does not let this process make a link")
    assert H.hf_revision_gaps(tmp_path / "models--o--m", rev) == [
        {"file": "model.safetensors.index.json", "why": H.HF_INDEX_UNREADABLE}]
