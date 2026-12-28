"""Row 613 (R904): a restore never places a file through one category inside another category's live folder.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Each category of a folder backup is restored into its own live folder, and the person can point two of them at
overlapping places (the Ollama store and the Hugging Face cache are set by their own environment variables). The model
cache has checks of its own (row 607: only safe formats are placed). Without this row, a member of another category whose
path, below that category's folder, reached into the model cache was placed there with none of them.

The rule: a member whose live destination lies inside ANOTHER category's live folder is refused, counted and named.
Layouts where one folder holds another still restore: a member whose own category folder is inside (or is) the other
folder is that category's own, except under the model cache's own ``models--*`` names, which only the model cache
category places.
"""

from __future__ import annotations

import json
import os
import pickle
from pathlib import Path

import pytest

from src.backup.folder_backup import place_artifact_file_members, restore_folder_backup
from tests.os_scope import scope_os

_REV = "a" * 40
_HUB_REL = f"models--o--m/snapshots/{_REV}/pytorch_model.bin"
_PICKLE = pickle.dumps({"weights": 1})
# Row 621: a restore places only each category's own file shapes, so a member meant to come back carries a real name.
_WIKI = "enwiki-latest-pages-articles.xml.bz2"
_OSM = "europe-latest.osm.pbf"


def _backup(tmp_path: Path, members: dict[str, bytes]) -> Path:
    bk = tmp_path / "bk"
    for rel, data in members.items():
        p = bk / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return bk


def _restore(bk: Path, targets: dict[str, Path], categories=("models",)) -> dict:
    return restore_folder_backup(bk, categories=list(categories), targets=targets)


def _store(tmp_path: Path) -> Path:
    store = tmp_path / "store"
    store.mkdir()
    return store


def test_a_model_cache_inside_the_ollama_store_takes_nothing_through_the_ollama_category(tmp_path):
    store = _store(tmp_path)
    hub = store / "hf" / "hub"
    hub.mkdir(parents=True)
    bk = _backup(tmp_path, {"models/hf/hub/" + _HUB_REL: _PICKLE, "models/blobs/sha256-" + "b" * 64: b"ollama blob"})
    r = _restore(bk, {"models": store, "hf_models": hub})
    assert not (hub / _HUB_REL).exists(), "a file reached the model cache through another category"
    assert r["refused_overlap"] == 1 and r["incomplete"] is True
    assert r["refused_overlap_list"] == [{"category": "models", "rel": "hf/hub/" + _HUB_REL, "into": "hf_models"}]
    assert (store / "blobs" / ("sha256-" + "b" * 64)).read_bytes() == b"ollama blob", "the store's own file still comes back"


def test_the_same_folder_for_both_keeps_the_model_cache_names_to_the_model_cache(tmp_path):
    store = _store(tmp_path)
    bk = _backup(tmp_path, {"models/" + _HUB_REL: _PICKLE, "models/blobs/sha256-" + "c" * 64: b"blob"})
    r = _restore(bk, {"models": store, "hf_models": store})
    assert not (store / _HUB_REL).exists()
    assert r["refused_overlap"] == 1
    assert (store / "blobs" / ("sha256-" + "c" * 64)).is_file()


@pytest.mark.parametrize("name", ["MODELS--o--m", "Models--O--M"])
def test_a_model_cache_name_in_another_case_is_refused_too(tmp_path, name):
    store = _store(tmp_path)
    bk = _backup(tmp_path, {f"models/{name}/snapshots/{_REV}/pytorch_model.bin": _PICKLE})
    r = _restore(bk, {"models": store, "hf_models": store})
    assert r["refused_overlap"] == 1 and not list(store.rglob("pytorch_model.bin"))


def test_a_model_cache_folder_that_does_not_exist_yet_is_not_made_through_another_category(tmp_path):
    store = _store(tmp_path)
    hub = store / "hf" / "hub"  # not made: a computer that never downloaded a model
    bk = _backup(tmp_path, {"models/hf/hub/" + _HUB_REL: _PICKLE})
    r = _restore(bk, {"models": store, "hf_models": hub})
    assert r["refused_overlap"] == 1 and not hub.exists()


def test_a_folder_named_in_another_case_than_the_model_cache_is_refused(tmp_path):
    """A drive that ignores case (Windows, macOS) opens ``HF/HUB`` as ``hf/hub``: the names are compared as such."""
    store = _store(tmp_path)
    hub = store / "hf" / "hub"
    hub.mkdir(parents=True)
    bk = _backup(tmp_path, {"models/HF/HUB/" + _HUB_REL: _PICKLE})
    r = _restore(bk, {"models": store, "hf_models": hub})
    assert r["refused_overlap"] == 1 and not list(store.rglob("pytorch_model.bin"))


def test_an_ollama_store_inside_the_model_cache_still_restores_both(tmp_path):
    hub = tmp_path / "hub"
    store = hub / "ollama"
    store.mkdir(parents=True)
    bk = _backup(tmp_path, {
        "models/blobs/sha256-" + "d" * 64: b"blob",
        "hf_models/hub/" + f"models--o--m/snapshots/{_REV}/config.json": b'{"architectures": ["X"]}',
    })
    r = _restore(bk, {"models": store, "hf_models": hub}, categories=("models", "hf_models"))
    assert r["refused_overlap"] == 0
    assert (store / "blobs" / ("sha256-" + "d" * 64)).is_file()
    assert (hub / f"models--o--m/snapshots/{_REV}/config.json").is_file()


def test_a_member_reaching_into_a_folder_nested_in_its_own_is_refused_for_every_category(tmp_path):
    wiki = tmp_path / "wiki"
    osm = wiki / "osm"
    osm.mkdir(parents=True)
    bk = _backup(tmp_path, {"wiki_dumps/osm/x.pbf": b"not the map's", "wiki_dumps/" + _WIKI: b"dump"})
    r = _restore(bk, {"wiki_dumps": wiki, "osm_regions": osm}, categories=("wiki_dumps",))
    assert r["refused_overlap"] == 1 and not (osm / "x.pbf").exists()
    assert (wiki / _WIKI).read_bytes() == b"dump"


def test_disjoint_folders_are_untouched_by_the_rule(tmp_path):
    store, hub = tmp_path / "ollama", tmp_path / "hub"
    store.mkdir()
    hub.mkdir()
    # Row 621: the store places only its own shapes, so the hub-like path sits below ``manifests/`` with a manifest's four
    # parts; it still names a folder like the model cache's, and disjoint folders still leave it to the store.
    rel = "manifests/hf/hub/models--a--b/snapshots"
    bk = _backup(tmp_path, {"models/" + rel: _PICKLE})
    r = _restore(bk, {"models": store, "hf_models": hub})
    assert r["refused_overlap"] == 0 and (store / rel).is_file()  # the store's own folder


def _staged(tmp_path: Path, members: list[tuple[str, str, bytes]]) -> tuple[Path, list[dict]]:
    staging = tmp_path / "staging"
    out = []
    for i, (cat, rel, data) in enumerate(members):
        name = f"blobs/{cat}/{i}"
        (staging / name).parent.mkdir(parents=True, exist_ok=True)
        (staging / name).write_bytes(data)
        out.append({"name": name, "category": cat, "rel": rel})
    return staging, out


def test_the_artifact_path_refuses_it_too(tmp_path):
    store = _store(tmp_path)
    hub = store / "hf" / "hub"
    hub.mkdir(parents=True)
    staging, fms = _staged(tmp_path, [("models", "hf/hub/" + _HUB_REL, _PICKLE), ("models", "blobs/sha256-" + "e" * 64, b"b")])
    out = place_artifact_file_members(staging, fms, targets={"models": store, "hf_models": hub})
    assert not (hub / _HUB_REL).exists()
    assert {"category": "models", "rel": "hf/hub/" + _HUB_REL, "why": "inside the hf_models folder"} in out["refused"]
    assert out["refused_overlap_total"] == 1 and out["placed"] == 1


def test_the_artifact_path_keeps_the_same_folder_names_to_the_model_cache(tmp_path):
    store = _store(tmp_path)
    staging, fms = _staged(tmp_path, [("models", _HUB_REL, _PICKLE)])
    out = place_artifact_file_members(staging, fms, targets={"models": store, "hf_models": store})
    assert out["refused_overlap_total"] == 1 and not (store / _HUB_REL).exists()


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="no links here")
def test_a_model_cache_reached_by_a_link_the_person_made_is_still_another_folder(tmp_path):
    """The live folders may be links the person made (a cache moved to another disk): compared where they really are."""
    store = _store(tmp_path)
    real_hub = tmp_path / "disk2" / "hub"
    real_hub.mkdir(parents=True)
    (store / "hf").mkdir()
    try:
        (store / "hf" / "hub").symlink_to(real_hub, target_is_directory=True)
    except OSError:
        pytest.skip("this system does not let this process make a link")
    bk = _backup(tmp_path, {"models/x.json": json.dumps({}).encode()})
    r = _restore(bk, {"models": store, "hf_models": real_hub})
    assert r["refused_overlap"] == 0  # nothing of the store's reaches the cache here


# --- the two security reads' findings ---------------------------------------------------------------------------------


def test_a_drive_that_gives_every_folder_the_number_zero_does_not_switch_the_rule_off(tmp_path, monkeypatch):
    """Some network and FAT drives report inode 0 for every folder: an identity they all share must only ever add a
    refusal, never make the member's own folder look as deep as the other one."""
    wiki = tmp_path / "wiki"
    osm = wiki / "osm"
    osm.mkdir(parents=True)
    real_stat = os.stat

    def zero_ino(path, *a, **k):
        st = real_stat(path, *a, **k)
        if not os.fspath(path).startswith(os.fspath(wiki)):  # only the live side: the backup's own checks stay real
            return st
        return os.stat_result((st.st_mode, 0, st.st_dev, *tuple(st)[3:]))

    import src.backup.folder_backup as FB

    scope_os(monkeypatch, FB, stat=zero_ino)  # R351: only the module under test sees the replacement
    bk = _backup(tmp_path, {"wiki_dumps/osm/x.pbf": b"not the map's", "wiki_dumps/" + _WIKI: b"dump"})
    r = _restore(bk, {"wiki_dumps": wiki, "osm_regions": osm}, categories=("wiki_dumps",))
    assert r["refused_overlap"] == 1 and not (osm / "x.pbf").exists()
    assert (wiki / _WIKI).read_bytes() == b"dump", "the wiki's own files still come back"


def test_a_dotless_i_is_read_as_a_drive_with_an_upper_case_table_reads_it(tmp_path):
    """NTFS opens ``huggıngface`` (dotless i) as ``huggingface``; case folding alone keeps them apart."""
    store = _store(tmp_path)
    hub = store / "huggingface" / "hub"  # not made yet: only the name can tell
    bk = _backup(tmp_path, {"models/huggıngface/hub/" + _HUB_REL: _PICKLE})
    r = _restore(bk, {"models": store, "hf_models": hub})
    assert r["refused_overlap"] == 1 and not list(store.rglob("pytorch_model.bin"))


@pytest.mark.parametrize("top", ["datasets--o--d", "spaces--o--s", ".locks", "SPACES--O--S"])
def test_every_name_the_hub_cache_reads_as_its_own_is_kept_to_the_model_cache(tmp_path, top):
    store = _store(tmp_path)
    bk = _backup(tmp_path, {f"models/{top}/x.pkl": _PICKLE, "models/blobs/sha256-" + "f" * 64: b"blob"})
    r = _restore(bk, {"models": store, "hf_models": store})
    assert r["refused_overlap"] == 1 and not (store / top / "x.pkl").exists()
    assert (store / "blobs" / ("sha256-" + "f" * 64)).is_file()


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="no links here")
def test_the_artifact_path_names_a_link_on_the_way_as_a_link(tmp_path):
    store = _store(tmp_path)
    hub = store / "hf" / "hub"
    hub.mkdir(parents=True)
    try:
        (store / "via").symlink_to(hub, target_is_directory=True)
    except OSError:
        pytest.skip("this system does not let this process make a link")
    staging, fms = _staged(tmp_path, [("models", "via/" + _HUB_REL, _PICKLE)])
    out = place_artifact_file_members(staging, fms, targets={"models": store, "hf_models": hub})
    assert out["refused"] == [{"category": "models", "rel": "via/" + _HUB_REL, "why": "a link on the way in your data folder"}]
    assert not (hub / _HUB_REL).exists()


def test_the_import_queue_hands_the_refusals_on_to_the_person():
    import inspect

    from src.backup import import_queue

    src = inspect.getsource(import_queue)
    for key in ("refused_overlap", "refused_overlap_list", "refused_format_total", "refused_format"):
        assert f'"{key}": ' in src, key


# --- the re-reads: an inner live folder that does not exist yet still takes its own files ---------------------------


def test_an_inner_folder_not_made_yet_still_restores_its_own_members(tmp_path):
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    osm = wiki / "osm"  # not made: a first restore on a new computer
    bk = _backup(tmp_path, {"osm_regions/" + _OSM: b"map", "wiki_dumps/" + _WIKI: b"dump"})
    r = _restore(bk, {"wiki_dumps": wiki, "osm_regions": osm}, categories=("wiki_dumps", "osm_regions"))
    assert r["refused_overlap"] == 0 and r["incomplete"] is False
    assert (osm / _OSM).read_bytes() == b"map"


def test_a_model_cache_not_made_yet_inside_the_store_still_restores_its_own_members(tmp_path):
    store = _store(tmp_path)
    hub = store / "hf" / "hub"  # not made
    bk = _backup(tmp_path, {"hf_models/hub/" + f"models--o--m/snapshots/{_REV}/config.json": b'{"architectures": ["X"]}',
                            "models/blobs/sha256-" + "1" * 64: b"blob"})
    r = _restore(bk, {"models": store, "hf_models": hub}, categories=("models", "hf_models"))
    assert r["refused_overlap"] == 0
    assert (hub / f"models--o--m/snapshots/{_REV}/config.json").is_file()
    assert (store / "blobs" / ("sha256-" + "1" * 64)).is_file()


def test_a_store_not_made_yet_inside_the_model_cache_still_restores_its_own_members(tmp_path):
    hub = tmp_path / "hub"
    hub.mkdir()
    store = hub / "ollama"  # not made
    bk = _backup(tmp_path, {"models/blobs/sha256-" + "2" * 64: b"blob"})
    r = _restore(bk, {"models": store, "hf_models": hub})
    assert r["refused_overlap"] == 0 and (store / "blobs" / ("sha256-" + "2" * 64)).is_file()


def test_the_artifact_path_restores_an_inner_folder_not_made_yet(tmp_path):
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    osm = wiki / "osm"
    staging, fms = _staged(tmp_path, [("osm_regions", _OSM, b"map")])
    out = place_artifact_file_members(staging, fms, targets={"wiki_dumps": wiki, "osm_regions": osm})
    assert out["refused_overlap_total"] == 0 and out["placed"] == 1
