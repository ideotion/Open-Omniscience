"""Row 607 (R899): a restore places in the Hugging Face model cache only names it knows, each checked in full.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Kept: whole safetensors files, GGUF files, JSON that parses (an index naming only safetensors shards), text under a
text name that is not a pickle program, and refs holding a commit hash. Everything else is left out and listed as not
restored with its reason. The cases below include the ones two security reads built to get a pickle or code through:
a magic prefix, a header-shaped prefix, a plain-text pickle, a name a system would rewrite. Both restore paths are
pinned: a folder backup, and the files an encrypted artifact carries.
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
_HASH = "0123456789abcdef0123456789abcdef01234567"


def _safetensors() -> bytes:
    header = json.dumps({"w": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
    return struct.pack("<Q", len(header)) + header + b"\x00\x00\x80\x3f"


class _Inert:
    """A pickled object of a class (any GLOBAL opcode is what an unpickler resolves on load)."""


_PICKLE = pickle.dumps(_Inert(), protocol=2)
_TEXT_PICKLE = b"cbuiltins\nlen\n(S'ab'\ntR."  # protocol 0: plain ASCII, and it imports and calls (here a harmless len)
_GGUF_PICKLE = b"GGUF" + b"\x00" * 5 + b"0" + _PICKLE  # G is BINFLOAT: it swallows 8 bytes, then the pickle runs
_ZIP = b"PK\x03\x04" + b"\x00" * 60


def _header_shaped_pickle() -> bytes:
    """8 bytes that read as a safetensors header length, byte 8 a '{', and a working pickle after it."""
    body = b"X" + b"\x04\x00\x00\x00" + b"\x00\x00\x00{" + b"0" + _PICKLE
    return body + b"\n" * (int.from_bytes(body[:8], "little") + 8 - len(body))


KEPT = {
    "model.safetensors": _safetensors(),
    "model-q4.gguf": b"GGUF" + b"\x03\x00\x00\x00" + b"\x00" * 24,
    "config.json": b'{"architectures": ["X"]}',
    "tokenizer.json": '{"vocab": {"é": 1}}'.encode(),
    "model.safetensors.index.json": json.dumps({"weight_map": {"w": "model-00001.safetensors"}}).encode(),
    "merges.txt": b"a b\nc d\n",
    "README.md": b"# model\n",
    "LICENSE": b"Apache 2.0\n",
    "chat_template.jinja": b"{{ messages }}\n",
    ".gitattributes": b"*.bin filter=lfs\n",
    "README-numbered.md": b"1. Install\n2. Run\n",  # a complete pickle program too, but one that calls nothing
    "notes.txt": b"0.5 is the threshold.\n",
}
REFUSED = {
    "pytorch_model.bin": (_PICKLE, H.HF_REFUSED_PICKLE),
    "model.pt": (_ZIP, H.HF_REFUSED_PICKLE),
    "model.pth": (_PICKLE, H.HF_REFUSED_PICKLE),
    "x.pkl": (_PICKLE, H.HF_REFUSED_PICKLE),
    "last.ckpt": (_PICKLE, H.HF_REFUSED_PICKLE),
    "arr.npz": (_GGUF_PICKLE, H.HF_REFUSED_PICKLE),
    "best.th": (_TEXT_PICKLE, H.HF_REFUSED_PICKLE),
    "checkpoint.pth.tar": (_TEXT_PICKLE, H.HF_REFUSED_PICKLE),
    "tokenizer.model": (b"\x0a\x05\x00\x01\x02\xff\xfe", H.HF_REFUSED_BINARY),  # SentencePiece: not on the list
    "hyperparams.yaml": (b"x: !new:os.getpid\n", H.HF_REFUSED_BINARY),  # YAML tags can build objects
    "readme.pyw": (b"print(1)\n", H.HF_REFUSED_BINARY),
    "LICENSE.cu": (b"int x;\n", H.HF_REFUSED_BINARY),
    "renamed-safetensors.bin": (_safetensors(), H.HF_REFUSED_PICKLE),  # a weight name is refused whatever its bytes
    "training_args.bin": (_TEXT_PICKLE, H.HF_REFUSED_PICKLE),
    "gguf-prefixed.bin": (_GGUF_PICKLE, H.HF_REFUSED_PICKLE),
    "header-shaped.bin": (_header_shaped_pickle(), H.HF_REFUSED_PICKLE),
    "modeling_x.py": (b"GGUF = 1\nimport os\n", H.HF_REFUSED_CODE),
    "run.sh": (b"GGUF=1; true\n", H.HF_REFUSED_CODE),
    "fake.gguf": (_PICKLE, H.HF_REFUSED_BINARY),
    "header-shaped.safetensors": (_header_shaped_pickle(), H.HF_REFUSED_BINARY),
    "gguf-prefixed.safetensors": (_GGUF_PICKLE, H.HF_REFUSED_BINARY),
    "config-not.json": (_PICKLE, H.HF_REFUSED_BINARY),
    "shard-1.json": (_TEXT_PICKLE, H.HF_REFUSED_BINARY),
    "weights.txt": (_TEXT_PICKLE, H.HF_REFUSED_BINARY),
    "pytorch_model.bin.index.json": (json.dumps({"weight_map": {"w": "weights.txt"}}).encode(), H.HF_REFUSED_PICKLE),
    "shard-00001": (_TEXT_PICKLE, H.HF_REFUSED_BINARY),  # a name this list does not know
    "weights": (_ZIP, H.HF_REFUSED_BINARY),
    "model.msgpack": (_TEXT_PICKLE, H.HF_REFUSED_BINARY),
    "x.pdparams": (_TEXT_PICKLE, H.HF_REFUSED_BINARY),
    "vocab-utf16.txt": ("vocab".encode("utf-16"), H.HF_REFUSED_BINARY),
}
# Names a system would rewrite into a weight name (Windows drops a trailing dot or space; ':' opens a stream).
BAD_NAMES = ["pytorch_model.bin.", "pytorch_model.bin ", "w.bin:s", "config.json::$DATA"]


def _judge(tmp_path: Path, name: str, data: bytes, folder: str = "snapshots/r1") -> str | None:
    p = tmp_path / "f"
    p.write_bytes(data)
    return H.hf_file_refusal(p, f"hub/models--org--m/{folder}/{name}")


@pytest.mark.parametrize("name", sorted(KEPT))
def test_safe_files_are_kept(tmp_path, name):
    assert _judge(tmp_path, name, KEPT[name]) is None


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_everything_else_is_refused_with_its_reason(tmp_path, name):
    data, why = REFUSED[name]
    assert _judge(tmp_path, name, data) == why


@pytest.mark.parametrize("name", BAD_NAMES)
def test_a_name_a_system_would_rewrite_is_refused(tmp_path, name):
    assert _judge(tmp_path, name, _TEXT_PICKLE) == H.HF_REFUSED_NAME


# Third security read: a pickle the old opcode reader stopped short of, and JSON that is inert itself but sends a loader
# to code or to a file outside the model. (case, file name, bytes, expected: None = kept, else the reason code)
_J = json.dumps
CASES = [
    ("base-0 int before the import", "readme", b"I0x1\n0cbuiltins\nlen\n(S'ab'\ntR.", H.HF_REFUSED_BINARY),
    ("base-0 long before the import", "notice", b"L0x1L\n0cbuiltins\nlen\n(S'ab'\ntR.", H.HF_REFUSED_BINARY),
    ("an octal int before the import (strtol base 0)", "vocab.txt", b"I012\n0cbuiltins\nlen\n(S'ab'\ntR.",
     H.HF_REFUSED_BINARY),
    ("a signed octal int before the import", "merges.txt", b"I-007\n0cbuiltins\nlen\n(S'ab'\ntR.",
     H.HF_REFUSED_BINARY),
    ("a spaced int before the import", "added.txt", b"I 010\n0cbuiltins\nlen\n(S'ab'\ntR.", H.HF_REFUSED_BINARY),
    ("a second pickle after the first STOP", "copying", b"N.cbuiltins\nlen\n(S'ab'\ntR.", H.HF_REFUSED_BINARY),
    ("text that never stops parsing", "long.txt", b"N" * 10000, H.HF_REFUSED_BINARY),
    ("text starting with R", "intro.txt", b"Read me first.\n", None),
    ("text starting with c and two lines", "license", b"copyright 2024\nAll rights reserved\n", None),
    ("text starting with P", "usage.md", b"Please read\nthis\n", None),
    ("sentence-transformers modules", "modules.json",
     _J([{"idx": 0, "name": "0", "path": "", "type": "sentence_transformers.models.Transformer"},
         {"idx": 1, "name": "1", "path": "1_Pooling", "type": "sentence_transformers.models.Pooling"}]).encode(), None),
    ("a module of another library", "modules.json",
     _J([{"idx": 0, "name": "0", "path": "README.md", "type": "joblib.numpy_pickle"}]).encode(), H.HF_REFUSED_CODE),
    ("a module folder outside the model", "modules.json",
     _J([{"idx": 0, "name": "0", "path": "/home/u/x", "type": "sentence_transformers.models.Pooling"}]).encode(),
     H.HF_REFUSED_CODE),
    ("code in another repository", "tokenizer_config.json",
     _J({"auto_map": {"AutoTokenizer": ["evil/repo--tok.T", None]}}).encode(), H.HF_REFUSED_CODE),
    ("code in another repository", "config.json", _J({"auto_map": {"AutoModel": "evil/repo--m.M"}}).encode(),
     H.HF_REFUSED_CODE),
    ("code in the model's own folder (its .py is never placed)", "config.json",
     _J({"auto_map": {"AutoModel": "modeling_x.M"}}).encode(), None),
    ("a base model elsewhere on the disk", "adapter_config.json",
     _J({"base_model_name_or_path": "/home/u/other"}).encode(), H.HF_REFUSED_BINARY),
    ("a base model in another repository", "adapter_config.json", _J({"base_model_name_or_path": "org/base"}).encode(),
     H.HF_REFUSED_BINARY),
    ("a tokenizer file in another repository", "tokenizer_config.json", _J({"tokenizer_file": "org/x"}).encode(),
     H.HF_REFUSED_BINARY),
    ("where the tokenizer was saved (loaders overwrite it)", "tokenizer_config.json",
     _J({"name_or_path": "meta-llama/Llama-2-7b-hf", "tokenizer_file": None, "vocab_file": "vocab.txt"}).encode(), None),
    ("a vocabulary file elsewhere", "tokenizer_config.json", _J({"vocab_file": "../../../x.model"}).encode(),
     H.HF_REFUSED_BINARY),
    ("where the model was saved (loaders overwrite it)", "config.json", _J({"_name_or_path": "/home/a/m"}).encode(),
     None),
    ("a shard outside the snapshot", "model.safetensors.index.json",
     _J({"weight_map": {"w": "../../x.safetensors"}}).encode(), H.HF_REFUSED_BINARY),
    ("a pipeline of another library", "model_index.json", _J({"unet": ["evil_lib", "U"]}).encode(), H.HF_REFUSED_CODE),
    ("a diffusers pipeline", "model_index.json",
     _J({"_class_name": "P", "unet": ["diffusers", "UNet2DConditionModel"], "safety_checker": [None, None]}).encode(),
     None),
]


@pytest.mark.parametrize("case,name,data,why", CASES, ids=[f"{c[1]}: {c[0]}" for c in CASES])
def test_third_read_cases(tmp_path, case, name, data, why):
    assert _judge(tmp_path, name, data) == why, case


def test_the_third_read_pickles_really_run():
    """A loader takes these: the base-0 int, and a second load on the same stream."""
    import io

    assert pickle.loads(b"I0x1\n0cbuiltins\nlen\n(S'ab'\ntR.") == 2
    for head in (b"I012\n", b"I-007\n", b"I 010\n"):
        assert pickle.loads(head + b"0cbuiltins\nlen\n(S'ab'\ntR.") == 2
    f = io.BytesIO(b"N.cbuiltins\nlen\n(S'ab'\ntR.")
    assert pickle.load(f) is None and pickle.load(f) == 2


def test_the_crafted_files_really_are_pickles():
    """The adversarial cases above are working pickles (loaded here with a harmless class), so they test the real thing."""
    for data in (_TEXT_PICKLE, _GGUF_PICKLE, _header_shaped_pickle()):
        pickle.loads(data)


def test_a_ref_holds_a_commit_hash_and_nothing_else(tmp_path):
    assert _judge(tmp_path, "main", (_HASH + "\n").encode(), folder="refs") is None
    assert _judge(tmp_path, "main", _HASH.encode(), folder="snapshots/r1/refs") == H.HF_REFUSED_BINARY  # only the repo's refs/
    for bad in (b"r1", b"../../models--other--x/snapshots/abc", _TEXT_PICKLE):
        assert _judge(tmp_path, "main", bad, folder="refs") == H.HF_REFUSED_BINARY


def test_a_safetensors_file_must_parse_whole(tmp_path):
    good = _safetensors()
    assert _judge(tmp_path, "a.safetensors", good + b"x") == H.HF_REFUSED_BINARY  # bytes past the tensors
    assert _judge(tmp_path, "a.safetensors", good[:-1]) == H.HF_REFUSED_BINARY  # tensors past the end
    bad_json = struct.pack("<Q", 3) + b"{x}"
    assert _judge(tmp_path, "a.safetensors", bad_json) == H.HF_REFUSED_BINARY


def test_json_nested_past_the_recursion_limit_is_refused_not_raised(tmp_path):
    deep = b"[" * 100_000 + b"]" * 100_000
    assert _judge(tmp_path, "config.json", deep) == H.HF_REFUSED_BINARY
    st = struct.pack("<Q", len(deep)) + deep
    assert _judge(tmp_path, "model.safetensors", st) == H.HF_REFUSED_BINARY


def test_a_crafted_file_refuses_itself_and_the_restore_goes_on(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "a").write_bytes(b"[" * 100_000 + b"]" * 100_000)
    (staging / "b").write_bytes(b"{}")
    out = place_artifact_file_members(
        staging, [{"category": "hf_models", "rel": f"hub/{_SNAP}/config.json", "name": "a"},
                  {"category": "hf_models", "rel": f"hub/{_SNAP}/generation_config.json", "name": "b"}],
        targets={"hf_models": tmp_path / "cache"}, place_hf=True)
    assert out["placed"] == 1 and out["refused_format_total"] == 1
    assert (tmp_path / "cache" / _SNAP / "generation_config.json").read_bytes() == b"{}"


def test_a_file_that_cannot_be_read_is_never_placed_unchecked(tmp_path):
    assert H.hf_file_refusal(tmp_path / "missing", "hub/models--o--m/snapshots/r/config.json") == H.HF_REFUSED_UNREAD


@pytest.fixture
def no_hf_env(monkeypatch):
    for v in ("HF_HUB_CACHE", "HF_HOME"):
        monkeypatch.delenv(v, raising=False)
    return monkeypatch


def _cache_with_everything(home: Path) -> None:
    snap = home / "hub" / _SNAP
    snap.mkdir(parents=True)
    (home / "hub" / "models--org--m" / "refs").mkdir(parents=True)
    (home / "hub" / "models--org--m" / "refs" / "main").write_text(_HASH, encoding="utf-8")
    for n, data in KEPT.items():
        (snap / n).write_bytes(data)
    for n, (data, _why) in REFUSED.items():
        (snap / n).write_bytes(data)


def test_a_folder_restore_places_only_the_safe_files_and_lists_the_rest(tmp_path, no_hf_env):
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


def test_an_artifact_restore_places_only_the_safe_files_and_lists_the_rest(tmp_path):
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
        assert not (live / _SNAP / (n + ".oopart")).exists(), n
    listed = {(r["rel"].rsplit("/", 1)[-1], r["why"]) for r in out["refused"]}
    assert listed == {(n, f"model file format: {why}") for n, (_d, why) in REFUSED.items()}
    assert out["placed"] == len(KEPT) and out["incomplete"] is True
    assert out["refused_format_total"] == len(REFUSED)


# Row 621: the wiki folder takes only a real dump name.
_WIKI = "enwiki-latest-pages-articles.xml.bz2"


def test_a_check_that_fails_refuses_the_file_and_the_restore_goes_on(tmp_path, monkeypatch):
    import src.backup.folder_backup as FB

    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "a").write_bytes(b"{}")
    (staging / "b").write_bytes(b"dump")

    monkeypatch.setattr(FB, "hf_file_refusal", lambda path, rel: H.HF_REFUSED_UNREAD)
    out = place_artifact_file_members(
        staging, [{"category": "hf_models", "rel": f"hub/{_SNAP}/config.json", "name": "a"},
                  {"category": "wiki_dumps", "rel": _WIKI, "name": "b"}],
        targets={"hf_models": tmp_path / "cache", "wiki_dumps": tmp_path / "wiki"}, place_hf=True)
    assert not (tmp_path / "cache" / _SNAP / "config.json").exists()
    assert out["placed"] == 1 and out["refused_format_total"] == 1 and out["incomplete"] is True


def test_other_categories_are_not_checked(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "w").write_bytes(_PICKLE)
    # a real dump name (row 621 places nothing else there), holding what a model-cache check would refuse
    out = place_artifact_file_members(staging, [{"category": "wiki_dumps", "rel": _WIKI, "name": "w"}],
                                      targets={"wiki_dumps": tmp_path / "wiki"})
    assert out["placed"] == 1 and (tmp_path / "wiki" / _WIKI).read_bytes() == _PICKLE
