"""Ollama's newer model folder, ``manifests-v2`` (seen in Ollama 0.40.26): a pulled model is named there by a link to its
manifest among the blobs, and its old ``manifests/`` entry is taken away. Everything that lists, moves, backs up, restores or
erases models must see it, and a backup must say what it leaves out.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.backup import folder_backup as fb
from src.backup import inventory
from src.backup import ollama_models as om
from src.backup.member_shapes import member_shape_ok
from src.llm import model_store
from tests.os_scope import scope_os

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
    stores = om.candidate_stores
    if tmp_path / "service" not in stores():  # the app looks for a service's folder on Linux only: elsewhere it stands for any folder of another owner
        monkeypatch.setattr(om, "candidate_stores", lambda: [*stores(), tmp_path / "service"])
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
    names = {("localhost:5000", "me", "m", "1"): {"manifests/localhost:5000/me/m/1"},
             ("registry.ollama.ai", "library", "m", "1"): {f"{V2}/m/1"}}
    assert om.other_places(names, "manifests-v2/localhost%3A5000/me/m/1") == {"manifests/localhost:5000/me/m/1"}
    assert om.other_places(names, f"{OLD}/M/1") == {f"{V2}/m/1"} and om.other_places(names, f"{V2}/m/1") == set()
    assert om.other_places(names, "blobs/sha256-aa") == set()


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
    (tmp_path / "elsewhere").write_text("{}", encoding="utf-8")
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
    (only / "elsewhere").write_text("{}", encoding="utf-8")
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
    (app / OLD / "torn" / "1b").write_text('{"config": ', encoding="utf-8")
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


# --- the faults four reads found ------------------------------------------------------------------------------------------

LIST = "application/vnd.ollama.manifest.list.v2+json"


def _manifest(store: Path, weights: bytes) -> dict:
    return {"schemaVersion": 2, "config": {"digest": _blob(store, b"config of " + weights)},
            "layers": [{"digest": _blob(store, weights)}]}


def test_an_empty_config_still_makes_a_list_entry_a_reference(only):
    src, dst = only / "home" / ".ollama" / "models", model_store.ollama_store()
    child = _blob(src, json.dumps(_manifest(src, b"weights")).encode())
    _name(src, f"{V2}/m/1b", {"mediaType": LIST, "manifests": [{"digest": child, "config": {"digest": ""}}]})
    files = {p.name for p in (src / "blobs").iterdir()}
    assert model_store.migrate_ollama_store(src, dst, delete_source=True)["ok"]
    assert {p.name for p in (dst / "blobs").iterdir()} == files and _tree(src) == set()


def test_a_list_names_its_childrens_own_files_last(only):
    """The removal follows this order: after a stop the child is still there to say which files are its own."""
    src = only / "home" / ".ollama" / "models"
    child = _blob(src, json.dumps(_manifest(src, b"weights")).encode())
    own = _name(src, f"{V2}/m/1b", {"mediaType": LIST, "manifests": [{"digest": child}]})
    [m] = om.list_models(src)
    assert m.blobs[-2:] == [child.replace(":", "-"), f"sha256-{own}"] and len(m.blobs) == 4


@pytest.mark.parametrize("depth", [1, 3000])
def test_a_list_inside_a_list_is_no_model(only, depth):
    src = only / "home" / ".ollama" / "models"
    inner = json.dumps(_manifest(src, b"weights"))
    p = src / V2 / "m" / "1b"
    p.parent.mkdir(parents=True)
    head = f'{{"mediaType": "{LIST}", "manifests": ['
    p.write_text(head * (depth + 1) + inner + "]}" * (depth + 1), encoding="utf-8")
    assert om.list_models(src) == [] and om.left_out(src)["models"] == 1


def test_a_list_with_no_child_here_is_left_out_and_said(only):
    src = only / "home" / ".ollama" / "models"
    _name(src, f"{V2}/m/1b", {"mediaType": LIST, "manifests": [{"digest": "sha256:" + "a" * 64}]})
    assert om.list_models(src) == [] and om.left_out(src)["models"] == 1


def test_a_child_is_read_once_and_never_whole_when_it_is_no_manifest(only, monkeypatch):
    src = only / "home" / ".ollama" / "models"
    monkeypatch.setattr(om, "_MANIFEST_MAX_BYTES", 4096)
    seen = []
    read = om._read_manifest
    monkeypatch.setattr(om, "_read_manifest", lambda path: seen.append(path.name) or read(path))
    child = _blob(src, json.dumps(_manifest(src, b"weights")).encode())
    _name(src, f"{V2}/m/1b", {"mediaType": LIST, "manifests": [{"digest": child}] * 20})
    assert len(om.list_models(src)) == 1 and seen.count(child.replace(":", "-")) == 1
    big = _blob(src, json.dumps({"layers": [], "x": "y" * 5000}).encode())
    _name(src, f"{V2}/m/2b", {"mediaType": LIST, "manifests": [{"digest": big}]})
    assert [m.path_rel for m in om.list_models(src)] == [f"{V2}/m/1b"]


def test_names_that_differ_only_by_case_are_two_models(only):
    app = model_store.ollama_store()
    _model(app, f"{V2}/m/1b", b"small")
    _model(app, f"{OLD}/M/1b", b"capital")
    assert {m.path_rel for m in om.named_models(app)} == {f"{V2}/m/1b", f"{OLD}/M/1b"}


def test_a_damaged_newer_entry_at_the_destination_stops_the_move_of_that_name(only):
    src, dst = only / "home" / ".ollama" / "models", model_store.ollama_store()
    _model(src, f"{OLD}/m/1b", b"whole")
    (dst / V2 / "m").mkdir(parents=True)
    (dst / V2 / "m" / "1b").write_text("{torn", encoding="utf-8")
    before = _tree(src)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["why"] == "manifest-differs" and out["removed"] == 0 and _tree(src) == before


def test_ollamas_other_public_host_is_the_same_name(only):
    src, dst = only / "home" / ".ollama" / "models", model_store.ollama_store()
    _model(src, f"{OLD}/m/1b", b"theirs")
    _model(dst, "manifests/ollama.com/library/m/1b", b"mine")
    before = _tree(src)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["why"] == "manifest-differs" and _tree(src) == before


def test_a_move_stopped_between_two_entries_of_one_name_goes_on(only):
    src, dst = only / "home" / ".ollama" / "models", model_store.ollama_store()
    _model(src, f"{OLD}/m/1b", b"old")
    _model(src, f"{V2}/m/1b", b"new")
    assert model_store.migrate_ollama_store(src, dst)["ok"]
    (src / V2 / "m" / "1b").unlink()  # what a stop after the first of the two leaves
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["ok"] and not (src / OLD / "m" / "1b").exists()


def test_a_folder_of_a_later_ollama_keeps_every_original_and_is_said(only):
    src, dst = only / "home" / ".ollama" / "models", model_store.ollama_store()
    _model(src, f"{V2}/m/1b", b"weights")
    (src / "manifests-v3").mkdir()
    before = _tree(src)
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert out["why"] == "manifest-unread" and _tree(src) == before
    assert om.left_out()["models"] is None


def test_another_version_of_a_name_and_a_stray_file(only):
    app, other = model_store.ollama_store(), only / "home" / ".ollama" / "models"
    _model(app, f"{V2}/m/1b", b"mine")
    _model(other, f"{V2}/m/1b", b"another version")
    (other / V2 / "Thumbs.db").write_bytes(b"x")
    assert om.left_out() == {"models": 1, "protected": False}


@pytest.mark.parametrize("rel", ["ollama.com", "ollama.com/library/m", "ollama.com/library/m/1b/x"])
def test_a_restore_never_puts_a_file_where_ollama_expects_a_folder(rel):
    assert not member_shape_ok("models", f"manifests-v2/{rel}")


def test_a_list_that_lost_its_entry_first_leaves_only_small_files_and_the_next_move_works(only, monkeypatch):
    """The manifests a list names go after the entry that names them: a stop anywhere leaves a store that still moves."""
    src, dst = only / "home" / ".ollama" / "models", model_store.ollama_store()
    child = _blob(src, json.dumps(_manifest(src, b"weights")).encode())
    _name(src, f"{V2}/l/1b", {"mediaType": LIST, "manifests": [{"digest": child}]})
    _model(src, f"{V2}/m/1b", b"other")
    unlink, left = Path.unlink, len(_tree(src))
    for stop in range(1, left):
        calls = {"n": 0}

        def _stops(self, *a, _calls=calls, _stop=stop, **kw):
            if src in self.parents and (self.parent.name == "blobs" or "manifests" in str(self)) and ".oo" not in self.name:
                _calls["n"] += 1
                if _calls["n"] > _stop:
                    raise KeyboardInterrupt
            return unlink(self, *a, **kw)

        monkeypatch.setattr(Path, "unlink", _stops)
        with contextlib.suppress(KeyboardInterrupt):
            model_store.migrate_ollama_store(src, dst, delete_source=True)
        monkeypatch.setattr(Path, "unlink", unlink)
        assert model_store.migrate_ollama_store(src, dst)["ok"] or not om.list_models(src)
        assert len(om.named_models(dst)) == 2 and not any(m.missing for m in om.named_models(dst))
        if not om.list_models(src):
            break
    model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert om.list_models(src) == [] and not any(p.is_symlink() for p in (src / V2).rglob("*"))


def test_the_two_restores_keep_a_live_model_of_that_name_in_other_letters(only, tmp_path):
    store = tmp_path / "live"
    kept = _model(store, f"{V2}/llama3/latest", b"mine")
    for i, rel in enumerate([f"{V2}/Llama3/latest", f"{OLD}/LLAMA3/latest", f"{OLD}/llama3/latest"]):
        bk = tmp_path / f"bk{i}"
        _name(bk / "models", rel, _manifest(bk / "models", b"theirs"), link=False)
        (bk / "folder_backup_manifest.json").write_text("{}", encoding="utf-8")
        assert fb.restore_folder_backup(bk, categories=["models"], targets={"models": store})["skipped"] >= 1
        stage = tmp_path / f"st{i}"
        stage.mkdir()
        (stage / "m0").write_bytes((bk / "models" / rel).read_bytes())
        out = fb.place_artifact_file_members(stage, [{"category": "models", "rel": rel, "name": "m0"}], targets={"models": store})
        assert out["placed"] == 0 and out["skipped"] == 1
    assert [m.digest for m in om.list_models(store)] == [kept]


def test_a_backup_that_holds_two_names_of_other_case_brings_both_back(tmp_path):
    bk, store = tmp_path / "bk", tmp_path / "live"
    for rel in (f"{V2}/m/1b", f"{OLD}/M/1b"):
        _name(bk / "models", rel, _manifest(bk / "models", rel.encode()), link=False)
    (bk / "folder_backup_manifest.json").write_text("{}", encoding="utf-8")
    fb.restore_folder_backup(bk, categories=["models"], targets={"models": store})
    assert {m.path_rel for m in om.named_models(store)} == {f"{V2}/m/1b", f"{OLD}/M/1b"}


@pytest.mark.parametrize("tree", om.TREES)
def test_only_a_whole_name_is_a_manifest(tmp_path, tree):
    for rel in ("ollama.com", "registry.ollama.ai", "registry.ollama.ai/library", "a/b/c/d/e"):
        assert not member_shape_ok("models", f"{tree}/{rel}")


def test_a_manifest_with_very_many_layers_is_listed_quickly(tmp_path):
    p = tmp_path / OLD / "m" / "1b"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"layers": [{"digest": f"sha256:{k:064x}"} for k in range(40_000)]}), encoding="utf-8")
    began = time.process_time()
    assert om.list_models(tmp_path)[0].missing == 40_000
    assert time.process_time() - began < 10  # quadratic, this took far longer


@pytest.mark.skipif(sys.platform == "win32", reason="makes a link")
def test_models_below_a_linked_folder_are_said_to_be_unknown(only):
    app, away = model_store.ollama_store(), only / "away"
    _model(away, f"{V2}/m/1b", b"weights")
    (app / V2).parent.mkdir(parents=True)
    os.symlink(away / V2, app / V2)
    assert om.left_out(app)["models"] is None


def test_what_is_left_out_is_counted_once_and_completely(only, monkeypatch):
    app, other = model_store.ollama_store(), only / "home" / ".ollama" / "models"
    _model(app, f"{V2}/m/1b", b"new")
    _model(app, f"{OLD}/m/1b", b"old")  # hidden: a backup does not take it
    _model(other, f"{V2}/m/1b", b"old")  # and it is live here
    assert om.left_out()["models"] == 1
    (app / V2 / "torn").mkdir()
    (app / V2 / "torn" / "1b").write_text("{", encoding="utf-8")
    _model(other, f"{V2}/torn/1b", b"whole")
    assert om.left_out()["models"] == 2
    (other / V2 / "torn2").mkdir()
    (other / V2 / "torn2" / "1b").write_text("{", encoding="utf-8")
    assert om.left_out()["models"] == 3
    _name(app, f"{V2}/odd/1b", {"config": {"digest": _blob(app, b"c")}, "layers": [{"size": 5}]})  # a layer with no digest
    assert om.left_out() == {"models": 4, "protected": False}
    monkeypatch.setattr(om, "_read_refused", lambda root: app in root.parents or root == app)
    assert om.left_out()["protected"] is True


@pytest.mark.skipif(sys.platform == "win32", reason="makes a link")
def test_one_entry_the_system_cannot_look_at_hides_no_other(only, tmp_path):
    store = tmp_path / "live"
    _model(store, f"{V2}/llama3/latest", b"mine")
    (store / V2 / "odd").mkdir()
    os.symlink("x" * 300, store / V2 / "odd" / "1b")  # a name too long to look at
    with pytest.raises(OSError):
        os.stat(store / V2 / "odd" / "1b")
    assert [m.path_rel for m in om.list_models(store)] == [f"{V2}/llama3/latest"] and om.left_out(store)["models"] == 1
    names = om.places_by_name(store)
    assert om.other_places(names, f"{V2}/Llama3/latest") and om.other_places(names, f"{OLD}/odd/1b")


@pytest.mark.parametrize("tree", [V2, OLD])
def test_a_manifest_with_an_impossible_file_name_hides_no_other(only, tree):
    """No folder can hold a name of 300 digits: asking for it is an error of its own, which stopped the listing."""
    store = only / "models" / "ollama"
    good = _model(store, f"{tree}/good/1b", b"weights")
    long = "sha256:" + "a" * 300
    _name(store, f"{tree}/layer/1b", {"config": {"digest": long}, "layers": [{"digest": long}]}, link=False)
    _name(store, f"{tree}/child/1b", {"mediaType": om._MANIFEST_LIST, "manifests": [{"digest": long}]}, link=False)
    assert [m.digest for m in om.list_models(store) if not m.unmapped] == [good]
    assert om.left_out(store)["models"] == 2 and len(fb.collect_model_items(store)) >= 3
    assert om._digest_to_blob("sha256:" + "A" * 64) == "sha256-" + "A" * 64
    assert [om._digest_to_blob(d) for d in ("sha256:" + "a" * 65, "sha512:aa", "sha256:", "aa", "")] == [None] * 5


@pytest.mark.skipif(sys.platform == "win32", reason="makes a link")
def test_a_link_that_loops_holds_its_name_and_a_link_to_nothing_does_not(only, tmp_path):
    src, dst = tmp_path / "src", only / "models" / "ollama"
    _model(src, f"{OLD}/odd/1", b"weights")
    before = _tree(src)
    (dst / V2 / "odd").mkdir(parents=True)
    os.symlink("1", dst / V2 / "odd" / "1")  # leads to itself: Ollama stops at it
    os.symlink("gone", dst / V2 / "odd" / "2")
    names = om.places_by_name(dst)
    assert om.other_places(names, f"{OLD}/odd/1") == {f"{V2}/odd/1"} and om.other_places(names, f"{OLD}/odd/2") == set()
    out = model_store.migrate_ollama_store(src, dst, delete_source=True)
    assert _tree(src) == before and not (dst / OLD / "odd" / "1").exists(), out


@pytest.mark.parametrize("closed", ["manifests", OLD, f"{OLD}/llama3"])
def test_a_restore_places_no_model_a_closed_folder_may_name(only, tmp_path, monkeypatch, closed):
    """The live model is in a folder of another user: the backup's entry in the other folder would be opened in its place."""
    store = tmp_path / "live"
    _model(store, f"{OLD}/llama3/latest", b"mine")

    def listdir(at):
        if Path(at) == store / closed:
            raise PermissionError(13, "closed", str(at))
        return os.listdir(at)

    scope_os(monkeypatch, om, listdir=listdir)
    bk, stage = tmp_path / "bk", tmp_path / "stage"
    _name(bk / "models", f"{V2}/Llama3/latest", _manifest(bk / "models", b"theirs"), link=False)
    _name(bk / "models", f"{V2}/other/latest", _manifest(bk / "models", b"another"), link=False)
    (bk / "folder_backup_manifest.json").write_text("{}", encoding="utf-8")
    free = closed.endswith("llama3")  # only that model's own folder is closed: the other name is free
    left = [f"{V2}/Llama3/latest"] + ([] if free else [f"{V2}/other/latest"])
    stage.mkdir()
    members = []
    for i, rel in enumerate([f"{V2}/Llama3/latest", f"{V2}/other/latest"]):
        (stage / f"m{i}").write_bytes((bk / "models" / rel).read_bytes())
        members.append({"category": "models", "rel": rel, "name": f"m{i}"})
    out = fb.place_artifact_file_members(stage, members, targets={"models": store})
    assert [r["rel"] for r in out["refused"]] == left and out["incomplete"] and out["placed"] == int(free)
    assert out["refused_closed_total"] == len(left)
    out = fb.restore_folder_backup(bk, categories=["models"], targets={"models": store})
    assert sorted(u["rel"] for u in out["refused_closed_list"]) == left and out["refused_closed"] == len(left)
    assert out["incomplete"] and not out["unread_total"]
    assert not (store / V2 / "Llama3").exists() and (store / V2 / "other" / "latest").exists() is free


@pytest.mark.skipif(sys.platform == "win32" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a folder closed to this user")
@pytest.mark.parametrize("tree", [OLD, V2])
@pytest.mark.parametrize("up", [0, 1, 2, 3])  # the model's own folder, the library, the host, the whole tree
@pytest.mark.parametrize("mode", [0o000, 0o444, 0o111])
def test_a_restore_into_a_closed_folder_goes_on_with_the_others(only, tmp_path, tree, up, mode):
    """Every entry of the backup has its own place in the closed folder: it is left out and said, never an error that ends the
    restore, and one that is seen to be there is kept as in an open folder."""
    store, bk, stage = tmp_path / "live", tmp_path / "bk", tmp_path / "stage"
    _model(store, f"{tree}/llama3/latest", b"mine")
    rels = [f"{tree}/llama3/latest", f"{tree}/llama3/tag2", f"{tree}/other/latest", "manifests/example.org/me/free/latest"]
    stage.mkdir()
    for i, rel in enumerate(rels):
        _name(bk / "models", rel, _manifest(bk / "models", rel.encode()), link=False)
        (stage / f"m{i}").write_bytes((bk / "models" / rel).read_bytes())
    (bk / "folder_backup_manifest.json").write_text("{}", encoding="utf-8")
    live = _tree(store)
    at = [store / tree / "llama3", *(store / tree / "llama3").parents][up]
    os.chmod(at, mode)
    try:
        two = fb.place_artifact_file_members(
            stage, [{"category": "models", "rel": rel, "name": f"m{i}"} for i, rel in enumerate(rels[:3])], targets={"models": store})
        one = fb.restore_folder_backup(bk, categories=["models"], targets={"models": store})
    finally:
        os.chmod(at, 0o755)
    own_seen = mode == 0o111 or (mode == 0o444 and up == 0)  # entered, or listed: the live entry is seen
    closed = {rels[1]} | (set() if own_seen else {rels[0]}) | ({rels[2]} if up else set())
    # Another host's model may be named in the whole tree only: known not to be when the newer tree's hosts can be listed.
    free = up < 3 or (tree == V2 and mode == 0o444)
    assert {r["rel"] for r in one["refused_closed_list"]} == closed | (set() if free else {rels[3]})
    assert one["refused_closed"] == len(one["refused_closed_list"]) and (store / rels[3]).exists() is free
    assert {r["rel"] for r in two["refused"]} == closed and two["refused_closed_total"] == len(closed)
    assert two["skipped"] == int(own_seen) and one["incomplete"] and two["incomplete"] and live <= _tree(store)


def test_the_page_says_which_models_a_closed_folder_may_hold():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    js = Path(__file__).with_name("restore_closed_folder_node_test.js")
    r = subprocess.run([node, str(js)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
