"""Row 1742: a backup of Ollama's models takes what lies in Ollama's folder; a model with a link that leads out of it, or to nothing, is
named and not taken. Links inside the folder, and a folder that is a link as a whole, work as before."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from src.backup import export_summary as es
from src.backup import folder_backup as fb
from src.backup import inventory
from src.backup import stream_backup as sb
from tests.test_hf_backup_within_the_cache_row1742 import links

NAMES = "manifests/registry.ollama.ai/library"


def _model(store: Path, name: str) -> Path:
    """One model of the store; its weights are returned."""
    (store / "blobs").mkdir(parents=True, exist_ok=True)
    layers = []
    for part in ("config", "weights"):
        data = f"{name} {part}".encode()
        digest = hashlib.sha256(data).hexdigest()
        (store / "blobs" / f"sha256-{digest}").write_bytes(data)
        layers.append({"digest": f"sha256:{digest}", "size": len(data)})
    at = store / NAMES / name / "latest"
    at.parent.mkdir(parents=True)
    at.write_text(json.dumps({"config": layers[0], "layers": layers[1:]}), encoding="utf-8")
    return store / "blobs" / f"sha256-{digest}"


def _store(tmp_path: Path) -> tuple[Path, Path]:
    store = tmp_path / "models"
    _model(store, "kept")
    return store, _model(store, "moved")


def _away(path: Path, to: Path) -> None:
    path.rename(to)
    path.symlink_to(to)


@links
@pytest.mark.parametrize("where", ["file", "nothing", "entry"])
def test_a_model_behind_a_link_is_named_and_the_others_are_taken(tmp_path, monkeypatch, where):
    store, weights = _store(tmp_path)
    if where == "entry":
        _away(store / NAMES / "moved" / "latest", tmp_path / "entry")
    else:
        _away(weights, tmp_path / "weights")
    if where == "nothing":
        (tmp_path / "weights").unlink()
    left: list[dict] = []
    items = fb.collect_model_items(store, left_out=left)
    assert len(items) == 3 and items[0].rel == f"{NAMES}/kept/latest"
    [said] = left
    assert "moved" in said["name"] and (said["category"], said["why"]) == ("models", "missing" if where == "nothing" else "outside")
    fb.write_folder_backup(tmp_path / "bk", items, left_out=left)
    facts = es.export_facts(tmp_path / "bk")
    assert facts["left_out"] == {"count": 1, "names": [said["name"]]} and es.LEFT_OUT_WHY in es.render_summary_markdown(facts)
    monkeypatch.setenv("OLLAMA_MODELS", str(store))
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "none"))
    [row] = [m for m in inventory._members(inventory._blob_totals()) if m["key"] == "models"]
    assert (row["count"], row["links_left_out"]) == (3, 1)


@links
def test_a_blobs_folder_on_another_disk_names_every_model(tmp_path):
    store, _weights = _store(tmp_path)
    _away(store / "blobs", tmp_path / "disk")
    left: list[dict] = []
    assert fb.collect_model_items(store, left_out=left) == []
    assert [e["name"].rpartition("/")[2] for e in left] == ["kept:latest", "moved:latest"]


@links
def test_a_store_that_is_a_link_and_links_inside_it_are_taken(tmp_path):
    store, _weights = _store(tmp_path)
    entry = store / NAMES / "kept" / "latest"
    blob = store / "blobs" / f"sha256-{hashlib.sha256(entry.read_bytes()).hexdigest()}"
    entry.rename(blob)
    entry.symlink_to(blob)
    (tmp_path / "ollama").symlink_to(store)
    left: list[dict] = []
    items = fb.collect_model_items(tmp_path / "ollama", left_out=left)
    assert left == [] and fb.write_folder_backup(tmp_path / "bk", items)["copied"] == len(items) >= 6


@links
def test_a_file_that_becomes_a_link_while_the_backup_runs_is_named_by_its_model(tmp_path):
    store, weights = _store(tmp_path)
    items = fb.collect_model_items(store)
    _away(weights, tmp_path / "weights")
    result = fb.write_folder_backup(tmp_path / "bk", items)
    listed = json.loads((tmp_path / "bk" / fb.MANIFEST_NAME).read_text(encoding="utf-8"))
    assert result["left_out"] == 1 and "moved" in listed["left_out"][0]["name"]
    assert not (tmp_path / "bk" / "models" / "blobs" / weights.name).exists()


@links
def test_the_encrypted_backup_opens_them_from_the_store(tmp_path, monkeypatch):
    store, weights = _store(tmp_path)
    monkeypatch.setenv("OLLAMA_MODELS", str(store))
    pairs = sb.collect_blob_members(["models"])
    assert len(pairs) == 6 and all(m.within is not None and m.within.path == store for m, _where in pairs)
    _away(weights, tmp_path / "weights")
    left: list[dict] = []
    assert len(sb.collect_blob_members(["models"], left_out=left)) == 3 and len(left) == 1


@links
@pytest.mark.parametrize(("where", "names"), [
    ("entry", ["library/moved:latest"]), ("model", ["library/moved"]), ("host", ["registry.ollama.ai"]), ("tree", ["manifests"]), ("newer", ["library/kept:latest", "library/moved:latest"]),
])
@pytest.mark.parametrize("gone", [False, True])
def test_what_the_list_of_models_does_not_enter_is_named_too(tmp_path, where, names, gone):
    store, _weights = _store(tmp_path)
    top = store / "manifests"
    if where == "newer":  # the newer folder's entries are links to the blobs, which are on another disk
        (store / "manifests").rename(store / "manifests-v2")
        for entry in list((store / "manifests-v2").rglob("latest")):
            blob = store / "blobs" / f"sha256-{hashlib.sha256(entry.read_bytes()).hexdigest()}"
            entry.rename(blob)
            entry.symlink_to(blob)
        at = store / "blobs"
    else:
        at = {"entry": store / NAMES / "moved" / "latest", "model": store / NAMES / "moved", "host": top / "registry.ollama.ai", "tree": top}[where]
    _away(at, tmp_path / "disk")
    if gone:
        (tmp_path / "disk").rename(tmp_path / "unplugged")
    left: list[dict] = []
    items = fb.collect_model_items(store, left_out=left)
    assert [e["name"][-len(n):] for e, n in zip(left, names, strict=True)] == names
    assert len(items) == (3 if where in ("entry", "model") else 0)


@links
def test_a_manifests_folder_linked_inside_the_store_is_taken(tmp_path):
    store, _weights = _store(tmp_path)
    (store / "manifests").rename(store / "m2")
    (store / "manifests").symlink_to("m2")
    left: list[dict] = []
    assert len(fb.collect_model_items(store, left_out=left)) == 6 and left == []


@links
def test_a_file_that_two_models_share_names_both(tmp_path):
    store, weights = _store(tmp_path)
    entry = store / NAMES / "twin" / "latest"
    entry.parent.mkdir()
    entry.write_bytes((store / NAMES / "moved" / "latest").read_bytes())
    items = fb.collect_model_items(store)
    _away(weights, tmp_path / "weights")
    fb.write_folder_backup(tmp_path / "bk", items)
    listed = json.loads((tmp_path / "bk" / fb.MANIFEST_NAME).read_text(encoding="utf-8"))
    assert sorted(e["name"].rpartition("/")[2] for e in listed["left_out"]) == ["moved:latest", "twin:latest"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a user whom a folder's mode can keep out")
@pytest.mark.parametrize("mode", [0, 0o444])
@pytest.mark.parametrize("closed", ["", "manifests", f"{NAMES}/moved", "blobs"])
def test_a_folder_one_may_not_enter_stops_nothing(tmp_path, monkeypatch, closed, mode):
    store, _weights = _store(tmp_path)
    monkeypatch.setenv("OLLAMA_MODELS", str(store))
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "none"))
    (store / closed).chmod(mode)
    try:
        inventory._members(inventory._blob_totals())
        left: list[dict] = []
        assert len(fb.collect_model_items(store, left_out=left)) == (3 if closed == f"{NAMES}/moved" else 0)
        assert len(left) == (2 if closed == "blobs" else 0)
    finally:
        (store / closed).chmod(0o755)


@pytest.mark.parametrize("closed", ["", "library"])
def test_a_name_that_cannot_be_looked_at_stops_nothing(tmp_path, monkeypatch, closed):
    store, _weights = _store(tmp_path)
    real = fb.is_link

    def is_link(p):
        if (Path(p).parent.name == closed) if closed else (Path(p).parent == store):
            raise PermissionError(13, "closed")
        return real(p)

    monkeypatch.setattr(fb, "is_link", is_link)
    left: list[dict] = []
    assert len(fb.collect_model_items(store, left_out=left)) == 6 and left == []


@links
def test_a_dead_second_entry_of_a_model_that_is_taken_is_no_loss(tmp_path):
    store, _weights = _store(tmp_path)
    twin = store / NAMES.replace("manifests", "manifests-v2") / "kept" / "latest"
    twin.parent.mkdir(parents=True)
    twin.symlink_to(store / "blobs" / "gone")
    left: list[dict] = []
    assert len(fb.collect_model_items(store, left_out=left)) == 6 and left == []
