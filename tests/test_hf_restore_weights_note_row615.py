"""Row 615: a restore says how many model weight files it put back, and that their contents were checked for format only.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 607 places only model files in formats that carry no code. That is a format check, not a check of what a weight file
holds, so the restore result counts the safetensors and GGUF files it placed and the page says so beside the count. A
file the restore kept (already on the disk) or left out is not counted.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

from src.backup.folder_backup import place_artifact_file_members, restore_folder_backup

ROOT = Path(__file__).resolve().parents[1]
_REPO = "models--org--m"
_REV = "0123456789abcdef0123456789abcdef01234567"
_SNAP = f"{_REPO}/snapshots/{_REV}"
_LABEL = "Model weight files (safetensors, GGUF) restored from the backup; contents not checked beyond format"


def _safetensors() -> bytes:
    header = json.dumps({"w": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
    return struct.pack("<Q", len(header)) + header + b"\x00\x00\x80\x3f"


def _gguf() -> bytes:
    return b"GGUF" + (3).to_bytes(4, "little") + b"\x00" * 16


def _touch(p: Path, data: bytes) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


_FILES = {"config.json": b"{}", "model.safetensors": _safetensors(), "m.Q4.gguf": _gguf(), "tokenizer.model": b"\x0a\x05sp"}


def test_the_folder_restore_counts_only_the_weight_files_it_placed(tmp_path):
    bk = tmp_path / "bk"
    for name, data in _FILES.items():
        _touch(bk / "hf_models" / "hub" / _SNAP / name, data)
    live = tmp_path / "live"
    live.mkdir()
    res = restore_folder_backup(bk, categories=["hf_models"], targets={"hf_models": live})
    assert res["hf_weights_restored"] == 2  # the safetensors and the GGUF; never the config or the refused tokenizer.model
    again = restore_folder_backup(bk, categories=["hf_models"], targets={"hf_models": live})
    assert again["hf_weights_restored"] == 0  # kept, not restored: nothing to say about them


def test_the_artifact_path_counts_them_too(tmp_path):
    staging = tmp_path / "staging"
    members = []
    for i, (name, data) in enumerate(_FILES.items()):
        _touch(staging / f"m{i}", data)
        members.append({"category": "hf_models", "rel": f"hub/{_SNAP}/{name}", "name": f"m{i}"})
    live = tmp_path / "live"
    live.mkdir()
    res = place_artifact_file_members(staging, members, targets={"hf_models": live}, place_hf=True)
    assert res["hf_weights_restored"] == 2


def test_both_result_views_say_it_and_every_language_has_the_words():
    js = (ROOT / "src/static/app-backup.js").read_text(encoding="utf-8")
    assert js.count(f't("{_LABEL}")') == 2
    assert "fm.hf_weights_restored" in js and "p.hf_weights_restored" in js
    for loc in sorted((ROOT / "src/static/locales").glob("*.json")):
        text = json.loads(loc.read_text(encoding="utf-8")).get(_LABEL)
        assert text and "safetensors" in text and "GGUF" in text, loc.name


def test_the_import_queue_carries_the_count_and_the_format_refusals_to_the_page(monkeypatch):
    """The folder line is drawn from the queue's summary: a field the queue drops never reaches the page. Row 607's
    format refusals were dropped there too, so their "Restore incomplete" line could never show."""
    from src.backup import folder_backup as fb
    from src.backup import import_queue as iq

    refused = [{"category": "hf_models", "rel": "x/tokenizer.model", "why": "pickle"}]

    class _Mgr:
        def start(self, *a, **k): pass
        def status(self): return {"state": "done", "progress": {"hf_weights_restored": 3, "refused_format_total": 1,
                                                                 "refused_format": refused, "incomplete": True}}
        def cancel(self): pass

    monkeypatch.setattr(fb, "get_folder_manager", lambda: _Mgr())
    q = object.__new__(iq.ImportQueueManager)
    q._await = lambda status, cancel: status()  # an instance attribute: the class is untouched
    out = iq.ImportQueueManager._run_blobs(q, {"path": "/x", "categories": ["hf_models"]})
    assert out["hf_weights_restored"] == 3
    assert out["refused_format_total"] == 1 and out["refused_format"] == refused
