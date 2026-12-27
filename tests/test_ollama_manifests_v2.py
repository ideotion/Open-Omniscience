"""Ollama's newer model folder, ``manifests-v2`` (seen in Ollama 0.40.26): a pulled model is named there by a link to its
manifest among the blobs, and its old ``manifests/`` entry is taken away. Everything that lists, moves, backs up, restores or
erases models must see it, and a backup must say what it leaves out.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from src.backup import folder_backup as fb
from src.backup import inventory
from src.backup import ollama_models as om
from src.backup.member_shapes import member_shape_ok
from src.llm import model_store

V2, OLD = "manifests-v2/ollama.com/library", "manifests/registry.ollama.ai/library"


def _blob(store: Path, data: bytes) -> str:
    """Write a blob as Ollama does and return its digest."""
    h = hashlib.sha256(data).hexdigest()
    (store / "blobs").mkdir(parents=True, exist_ok=True)
    (store / "blobs" / f"sha256-{h}").write_bytes(data)
    return f"sha256:{h}"


def _name(store: Path, rel: str, manifest: dict, *, link: bool | None = None) -> str:
    """Name a model by ``rel``: as a link to its manifest's blob in the newer folder (a copy on Windows), as a file in the older."""
    raw = json.dumps(manifest).encode()
    p = store / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if not rel.startswith("manifests-v2/"):
        p.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()
    digest = _blob(store, raw).split(":")[1]
    if link if link is not None else sys.platform != "win32":
        os.symlink(os.path.relpath(store / "blobs" / f"sha256-{digest}", p.parent), p)
    else:
        p.write_bytes(raw)
    return digest


def _model(store: Path, rel: str, weights: bytes, *, link: bool | None = None) -> str:
    return _name(store, rel, {"schemaVersion": 2, "config": {"digest": _blob(store, b"config of " + weights)},
                              "layers": [{"digest": _blob(store, weights)}]}, link=link)


@pytest.fixture()
def only(tmp_path, monkeypatch):
    """The app's own store is ``tmp_path/models/ollama`` and there is no other on the computer."""
    monkeypatch.setattr(model_store, "data_dir", lambda: tmp_path)
    for var in ("OLLAMA_MODELS", "HF_HOME", "HF_HUB_CACHE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setattr(om, "_LINUX_SERVICE_STORE", tmp_path / "service")
    return tmp_path


def _tree(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() or p.is_symlink()}


@pytest.mark.parametrize("link", [pytest.param(True, marks=pytest.mark.skipif(sys.platform == "win32", reason="links")), False])
def test_a_model_of_the_newer_folder_is_listed_with_its_files(tmp_path, link):
    digest = _model(tmp_path, f"{V2}/pulled/1b", b"weights", link=link)
    [m] = om.list_models(tmp_path)
    assert (m.ref, m.path_rel, m.missing, m.unmapped) == ("registry.ollama.ai/library/pulled:1b", f"{V2}/pulled/1b", 0, 0)
    assert m.manifest_blob == f"sha256-{digest}" and len(m.blobs) == 3
    st = om.store_status(tmp_path)
    assert len(st["models"]) == 1 and st["hint"] is None and st["store_present"]


def test_a_name_in_both_folders_is_one_model_the_newer_one(tmp_path):
    _model(tmp_path, f"{OLD}/m/1b", b"old")
    new = _model(tmp_path, f"{V2}/m/1b", b"new")
    _model(tmp_path, f"{OLD}/other/1b", b"other")
    assert {m.ref.rsplit("/", 1)[1]: m.digest for m in om.named_models(tmp_path)}["m:1b"] == new
    assert len(om.named_models(tmp_path)) == 2 and len(om.list_models(tmp_path)) == 3


def test_a_registry_with_a_port_is_one_name_in_both_folders(tmp_path):
    assert om._ref_of(("localhost%3A5000", "me", "m", "1")) == "localhost:5000/me/m:1"
    assert om.same_name_paths("manifests-v2/localhost%3A5000/me/m/1") == ["manifests/localhost:5000/me/m/1"]
    assert om.same_name_paths("manifests/localhost:5000/me/m/1") == ["manifests-v2/localhost%3A5000/me/m/1"]
    assert f"{V2}/m/1" in om.same_name_paths(f"{OLD}/m/1") and om.same_name_paths("blobs/sha256-aa") == []


def test_a_list_of_manifests_names_the_files_of_the_children_that_are_here(tmp_path):
    child = {"schemaVersion": 2, "config": {"digest": _blob(tmp_path, b"c")}, "layers": [{"digest": _blob(tmp_path, b"w")}]}
    here = _blob(tmp_path, json.dumps(child).encode())
    inline = {"config": {"digest": _blob(tmp_path, b"c2")}, "layers": []}
    _name(tmp_path, f"{V2}/both/1b", {"mediaType": om._MANIFEST_LIST, "manifests": [
        {"digest": here}, {"digest": "sha256:" + "0" * 64, "runner": "mlx"}, inline]})
    [m] = om.list_models(tmp_path)
    assert (m.missing, m.unmapped) == (0, 0)  # a runner's child that was never downloaded is not a missing file
    assert set(m.blobs) == {p.name for p in (tmp_path / "blobs").iterdir()}


@pytest.mark.skipif(sys.platform == "win32", reason="Ollama writes no links there")
def test_a_link_that_does_not_lead_to_the_blob_of_its_bytes_is_no_model(tmp_path):
    _model(tmp_path, f"{V2}/m/1b", b"w")
    (tmp_path / "elsewhere").write_text("{}")
    os.symlink(tmp_path / "elsewhere", tmp_path / V2 / "m" / "2b")
    assert [m.manifest_rel for m in om.list_models(tmp_path)] == ["ollama.com/library/m/1b"]


def test_a_backup_takes_the_model_and_a_restore_brings_it_back(only):
    src, back, live = only / "src", only / "drive", only / "live"
    _model(src, f"{V2}/pulled/1b", b"weights")
    _model(src, f"{OLD}/older/1b", b"weights")  # the same weights: one blob
    items = fb.collect_model_items(src)
    assert {i.rel for i in items} == _tree(src)
    assert all(member_shape_ok("models", i.rel) for i in items)
    fb.write_folder_backup(back, items)
    assert not [p for p in back.rglob("*") if p.is_symlink()]
    res = fb.restore_folder_backup(back, categories=["models"], targets={"models": live})
    assert res["restored"] == len(items) and not res.get("refused_shape_total")
    assert _tree(live) == _tree(src)
    assert {m.ref for m in om.named_models(live)} == {m.ref for m in om.named_models(src)}


def test_an_entry_the_newer_folder_hides_is_not_in_the_backup(tmp_path):
    _model(tmp_path, f"{OLD}/m/1b", b"old")
    _model(tmp_path, f"{V2}/m/1b", b"new")
    rels = {i.rel for i in fb.collect_model_items(tmp_path)}
    assert f"{V2}/m/1b" in rels and f"{OLD}/m/1b" not in rels


@pytest.mark.parametrize("theirs, ours", [(V2, OLD), (OLD, V2)])
def test_a_restore_never_takes_over_a_name_the_other_folder_holds(only, theirs, ours):
    src, back, live = only / "src", only / "drive", only / "live"
    _model(src, f"{theirs}/m/1b", b"from the backup")
    mine = _model(live, f"{ours}/m/1b", b"mine")
    items = fb.collect_model_items(src)
    fb.write_folder_backup(back, items)
    res = fb.restore_folder_backup(back, categories=["models"], targets={"models": live})
    assert res["skipped"] == 1 and not (live / theirs / "m" / "1b").exists()
    [m] = om.named_models(live)
    assert m.digest == mine
    # the encrypted backup's own placement keeps the same rule
    staged = only / "staged"
    members = []
    for n, it in enumerate(items):
        (staged / f"f{n}").parent.mkdir(parents=True, exist_ok=True)
        (staged / f"f{n}").write_bytes(it.src.read_bytes())
        members.append({"name": f"f{n}", "category": "models", "rel": it.rel})
    out = fb.place_artifact_file_members(staged, members, targets={"models": live})
    assert not (live / theirs / "m" / "1b").exists() and not out["refused"]


@pytest.mark.parametrize("delete", [False, True])
def test_the_move_carries_the_model_and_can_free_the_old_place(only, delete):
    src, dst = only / "home" / ".ollama" / "models", model_store.ollama_store()
    _model(src, f"{V2}/pulled/1b", b"weights")
    _model(src, f"{V2}/copied/1b", b"weights")  # ``ollama cp``: two names, one manifest
    _model(src, f"{OLD}/older/1b", b"other weights")
    before = _tree(src)
    out = model_store.migrate_ollama_store(delete_source=delete)
    assert out["ok"] and len(out["models"]) == 3, out
    assert _tree(dst) == before and not [p for p in dst.rglob("*") if p.is_symlink()]
    assert _tree(src) == (set() if delete else before)
    assert out["removed"] == (len(before) if delete else 0)
    assert model_store.migrate_ollama_store(src, dst)["ok"] or delete


def test_the_move_frees_no_file_a_model_it_could_not_place_still_needs(only):
    """Two models share their weights. The one the destination names otherwise is left out, and keeps its files."""
    src, dst = only / "home" / ".ollama" / "models", model_store.ollama_store()
    _model(src, f"{OLD}/older/1b", b"weights")
    _model(src, f"{V2}/newer/1b", b"weights")
    _model(dst, f"{OLD}/newer/1b", b"another")
    before = _tree(src)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert not out["ok"] and out["removed"] == 0 and _tree(src) == before


@pytest.mark.skipif(sys.platform == "win32", reason="Ollama writes no links there")
def test_a_link_to_another_place_keeps_every_original(only):
    src = only / "home" / ".ollama" / "models"
    _model(src, f"{V2}/pulled/1b", b"weights")
    (only / "elsewhere").write_text("{}")
    os.symlink(only / "elsewhere", src / V2 / "pulled" / "2b")
    before = _tree(src)
    out = model_store.migrate_ollama_store(delete_source=True)
    assert out["why"] == "manifest-unread" and out["removed"] == 0 and _tree(src) == before


@pytest.mark.parametrize("mine, theirs", [(OLD, V2), (V2, OLD)])
def test_the_move_never_hides_another_model_of_that_name(only, mine, theirs):
    src, dst = only / "home" / ".ollama" / "models", model_store.ollama_store()
    _model(src, f"{theirs}/m/1b", b"theirs")
    kept = _model(dst, f"{mine}/m/1b", b"mine")
    before = _tree(src)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["why"] == "manifest-differs" and out["removed"] == 0 and _tree(src) == before
    assert [m.digest for m in om.named_models(dst)] == [kept]


def test_a_store_that_names_a_model_twice_moves_and_can_be_moved_again(only):
    src, dst = only / "home" / ".ollama" / "models", model_store.ollama_store()
    _model(src, f"{OLD}/m/1b", b"old")
    new = _model(src, f"{V2}/m/1b", b"new")
    assert model_store.migrate_ollama_store(src, dst)["ok"]
    assert model_store.migrate_ollama_store(src, dst, delete_source=True)["ok"]
    assert _tree(src) == set() and [m.digest for m in om.named_models(dst)] == [new]


def test_the_storage_card_and_the_store_search_see_it(only):
    src = only / "home" / ".ollama" / "models"
    _model(src, f"{V2}/pulled/1b", b"weights")
    assert om.default_store() == src
    assert [s["models"] for s in model_store.store_report()["ollama"]["stores"]] == [1]
    assert model_store._store_keys(src) == {"pulled:1b"}
    assert model_store._TREES == om.TREES


def test_what_a_backup_leaves_out_is_counted(only, monkeypatch):
    app, other = model_store.ollama_store(), only / "home" / ".ollama" / "models"
    assert om.left_out() == {"models": 0, "protected": False}
    _model(app, f"{V2}/whole/1b", b"whole")
    assert om.left_out() == {"models": 0, "protected": False}
    digest = _model(app, f"{OLD}/holed/1b", b"holed")
    (app / OLD / "torn").mkdir()
    (app / OLD / "torn" / "1b").write_text('{"config": ')
    _model(other, f"{V2}/elsewhere/1b", b"elsewhere")
    _model(other, f"{OLD}/whole/1b", b"whole")  # the same name: the backup has it
    [holed] = [m for m in om.list_models(app) if m.digest == digest]
    (app / "blobs" / holed.blobs[-1]).unlink()
    assert om.left_out() == {"models": 3, "protected": False}
    monkeypatch.setattr(om, "_read_refused", lambda root: other in root.parents)
    assert om.left_out()["protected"] is True


def test_the_export_dialog_is_told(only, monkeypatch):
    monkeypatch.setattr(om, "left_out", lambda store=None: {"models": 2, "protected": True})
    [row] = [m for m in inventory._members({}) if m["key"] == "models"]
    assert row["left_out"] == {"models": 2, "protected": True}
    monkeypatch.setattr(om, "left_out", lambda store=None: 1 / 0)
    [row] = [m for m in inventory._members({}) if m["key"] == "models"]
    assert row["left_out"]["models"] is None
    page = (Path(__file__).parents[1] / "src/static/app-backup.js").read_text(encoding="utf-8")
    assert "d.left_out" in page and page.count('data-left-out="1"') == 1 and 'class="card-caveat" data-left-out' in page


@pytest.mark.parametrize("rel, ok", [
    ("manifests-v2/ollama.com/library/m/1b", True), ("manifests-v2/localhost%3A5000/me/m/1", True),
    ("manifests-v2/localhost%2F5000/me/m/1", False), ("manifests-v2/../m", False), ("manifests-v3/ollama.com/library/m/1b", False),
])
def test_a_restore_places_only_its_own_shape(rel, ok):
    assert member_shape_ok("models", rel) is ok


def test_the_newer_folder_is_the_apps_own_to_erase():
    from src.safety.data_scope import SHAPED_DIRS, second_level_ok

    [ollama] = [s for s in SHAPED_DIRS["models"] if s["re"] == "ollama"]
    assert second_level_ok(ollama, [("blobs", "dir"), ("manifests", "dir"), ("manifests-v2", "dir")])
    assert not second_level_ok(ollama, [("manifests-v2", "file")])
