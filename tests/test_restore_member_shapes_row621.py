"""Row 621: a restore writes only the files each kind of data really has, and never into a reserved folder.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A folder backup sits on a drive anyone can edit, so the names under each category folder are the backup's word,
not the app's. Before this row, a wiki-dumps, map or Ollama member could carry ANY name, and it was placed under that
category's live folder. Two rules close it:

1. Each category has a list of the shapes of file the app itself writes there (a wiki dump's official name, a map
   region's ``<code>-latest.osm.pbf``, an Ollama store's ``blobs/sha256-<hex>`` and ``manifests/...``, and the model
   cache's own layout from R777). A member of another shape is refused, counted and named. A category with no such
   list restores nothing, and says so.
2. Some folders hold things another program RUNS: the Hugging Face home (its ``modules`` folder holds Python code
   that model loaders import) and the vLLM install. Nothing is placed there except, in the Hugging Face home, the
   model cache's own files in its hub folder.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.backup.folder_backup import (
    member_shape_ok,
    place_artifact_file_members,
    restore_folder_backup,
)

_REV = "a" * 40
_BLOB = "sha256-" + "b" * 64
_MANIFEST = "manifests/registry.ollama.ai/library/llama3/latest"
_DUMPS = (
    "enwiki-latest-pages-articles.xml.bz2",
    "frwiki-latest-pages-articles-multistream.xml.bz2",
    "zh-min-nanwiki-latest-pages-articles-multistream-index.txt.bz2",
)


@pytest.fixture(autouse=True)
def _no_outside_homes(tmp_path, monkeypatch):
    """Every reserved folder is under this test's own folder, never the machine's."""
    for var in ("HF_HOME", "HF_HUB_CACHE", "HF_MODULES_CACHE", "OO_VLLM_VENV_DIR", "OLLAMA_MODELS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))


def _backup(tmp_path: Path, members: dict[str, bytes]) -> Path:
    bk = tmp_path / "bk"
    for rel, data in members.items():
        p = bk / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return bk


def _targets(tmp_path: Path, **over: Path) -> dict[str, Path]:
    t = {
        "wiki_dumps": tmp_path / "live" / "wiki",
        "osm_regions": tmp_path / "live" / "osm",
        "models": tmp_path / "live" / "ollama",
        "hf_models": tmp_path / "live" / "hf" / "hub",
    }
    t.update(over)
    for p in t.values():
        p.mkdir(parents=True, exist_ok=True)
    return t


# --------------------------------------------------------------------------- the shapes themselves
@pytest.mark.parametrize("rel", _DUMPS)
def test_every_dump_name_the_app_downloads_is_a_wiki_member(rel):
    assert member_shape_ok("wiki_dumps", rel)


@pytest.mark.parametrize("rel", [
    "evil.py", "x.pth", "enwiki-latest-pages-articles.xml.bz2.py", "sub/enwiki-latest-pages-articles.xml.bz2",
    "enwiki-latest-pages-meta-history.xml.bz2", "EnWiki-latest-pages-articles.xml.bz2", "wiki-latest-pages-articles.xml.bz2",
    "downloads.json", "enwiki-latest-pages-articles.xml.bz2.oopart",
])
def test_anything_else_is_not_a_wiki_member(rel):
    assert not member_shape_ok("wiki_dumps", rel)


@pytest.mark.parametrize("rel,ok", [
    ("france-latest.osm.pbf", True), ("north-america-latest.osm.pbf", True), ("x.pth", False),
    ("France-latest.osm.pbf", False), ("fr/france-latest.osm.pbf", False), ("france-latest.osm.pbf.py", False),
    ("fr1-latest.osm.pbf", False), ("-latest.osm.pbf", False),
])
def test_a_map_member_is_a_region_extract_name(rel, ok):
    assert member_shape_ok("osm_regions", rel) is ok


@pytest.mark.parametrize("rel,ok", [
    (f"blobs/{_BLOB}", True), ("blobs/sha256-" + "B" * 64, True), (_MANIFEST, True),
    ("manifests/hf.co/someone/some-model.gguf/Q4_K_M", True),
    ("blobs/sha256-abc", False), ("blobs/" + _BLOB + ".py", False), ("blobs/sha256-" + "g" * 64, False),
    ("blobs/" + _BLOB + "-partial", False), ("x.pth", False), ("modules/m.py", False), ("manifests", False),
    ("manifests/.hidden/a/b/c", False), ("blobs/sub/" + _BLOB, False), ("manifests/" + "a/" * 9 + "z", False),
])
def test_an_ollama_member_is_a_blob_or_a_manifest(rel, ok):
    assert member_shape_ok("models", rel) is ok


def test_a_category_with_no_list_has_no_member():
    assert not member_shape_ok("not_a_category", "anything")


# --------------------------------------------------------------------------- the folder restore
def test_a_folder_restore_places_only_real_shapes(tmp_path):
    t = _targets(tmp_path)
    bk = _backup(tmp_path, {
        "wiki_dumps/" + _DUMPS[0]: b"dump", "wiki_dumps/evil.py": b"import os",
        "osm_regions/france-latest.osm.pbf": b"map", "osm_regions/sitecustomize.py": b"import os",
        "models/" + f"blobs/{_BLOB}": b"blob", "models/" + _MANIFEST: b"{}", "models/x.pth": b"import os",
    })
    r = restore_folder_backup(bk, categories=["wiki_dumps", "osm_regions", "models"], targets=t)
    assert (t["wiki_dumps"] / _DUMPS[0]).read_bytes() == b"dump"
    assert (t["osm_regions"] / "france-latest.osm.pbf").is_file()
    assert (t["models"] / "blobs" / _BLOB).is_file() and (t["models"] / _MANIFEST).is_file()
    assert not (t["wiki_dumps"] / "evil.py").exists()
    assert not (t["osm_regions"] / "sitecustomize.py").exists()
    assert not (t["models"] / "x.pth").exists()
    assert r["refused_shape"] == 3 and r["incomplete"] is True
    assert sorted((e["category"], e["rel"]) for e in r["refused_shape_list"]) == [
        ("models", "x.pth"), ("osm_regions", "sitecustomize.py"), ("wiki_dumps", "evil.py")]


def test_a_clean_restore_of_real_shapes_is_complete(tmp_path):
    t = _targets(tmp_path)
    bk = _backup(tmp_path, {"wiki_dumps/" + d: b"dump" for d in _DUMPS})
    r = restore_folder_backup(bk, categories=["wiki_dumps"], targets=t)
    assert r["refused_shape"] == 0 and r["refused_reserved"] == 0 and r["incomplete"] is False
    assert all((t["wiki_dumps"] / d).is_file() for d in _DUMPS)


# --------------------------------------------------------------------------- the reserved folders
def test_nothing_lands_in_the_hugging_face_home_outside_its_hub(tmp_path, monkeypatch):
    home = tmp_path / "hfhome"
    monkeypatch.setenv("HF_HOME", str(home))
    t = _targets(tmp_path, hf_models=home / "hub", models=home / "modules")
    bk = _backup(tmp_path, {"models/" + f"blobs/{_BLOB}": b"blob"})
    r = restore_folder_backup(bk, categories=["models"], targets=t)
    assert not (home / "modules" / "blobs" / _BLOB).exists()
    assert r["refused_reserved"] == 1 and r["incomplete"] is True
    assert r["refused_reserved_list"] == [{"category": "models", "rel": f"blobs/{_BLOB}", "into": "hf_home"}]


def test_the_hub_inside_the_hugging_face_home_still_takes_the_model_cache(tmp_path, monkeypatch):
    home = tmp_path / "hfhome"
    monkeypatch.setenv("HF_HOME", str(home))
    t = _targets(tmp_path, hf_models=home / "hub")
    rel = f"models--o--m/snapshots/{_REV}/config.json"
    bk = _backup(tmp_path, {"hf_models/hub/" + rel: b'{"architectures": ["X"]}'})
    r = restore_folder_backup(bk, categories=["hf_models"], targets=t)
    assert r["refused_reserved"] == 0 and (home / "hub" / rel).is_file()


def test_the_hugging_face_default_home_is_reserved_when_only_the_hub_is_moved(tmp_path, monkeypatch):
    """With HF_HUB_CACHE set and HF_HOME not, Hugging Face keeps its other folders (``modules`` among them) in its own
    default home, under the cache folder."""
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "elsewhere" / "hub"))
    default_home = tmp_path / "xdg" / "huggingface"
    t = _targets(tmp_path, hf_models=tmp_path / "elsewhere" / "hub", wiki_dumps=default_home / "modules")
    bk = _backup(tmp_path, {"wiki_dumps/" + _DUMPS[0]: b"dump"})
    r = restore_folder_backup(bk, categories=["wiki_dumps"], targets=t)
    assert r["refused_reserved"] == 1 and not (default_home / "modules" / _DUMPS[0]).exists()


def test_the_app_default_hugging_face_home_is_reserved(tmp_path):
    default_home = tmp_path / "data" / "models" / "huggingface"
    t = _targets(tmp_path, hf_models=default_home / "hub", osm_regions=default_home / "modules" / "m")
    bk = _backup(tmp_path, {"osm_regions/france-latest.osm.pbf": b"map"})
    r = restore_folder_backup(bk, categories=["osm_regions"], targets=t)
    assert r["refused_reserved"] == 1 and not list(default_home.rglob("france-latest.osm.pbf"))


def test_nothing_lands_in_the_vllm_install(tmp_path, monkeypatch):
    venv = tmp_path / "venv"
    monkeypatch.setenv("OO_VLLM_VENV_DIR", str(venv))
    site = venv / "lib" / "python3.12" / "site-packages"
    t = _targets(tmp_path, osm_regions=site)
    bk = _backup(tmp_path, {"osm_regions/france-latest.osm.pbf": b"map"})
    r = restore_folder_backup(bk, categories=["osm_regions"], targets=t)
    assert r["refused_reserved"] == 1 and not (site / "france-latest.osm.pbf").exists()
    assert r["refused_reserved_list"][0]["into"] == "vllm_venv"


def test_the_default_layout_restores_everything(tmp_path):
    """The folders the app uses when nothing is set: no category lies in a reserved folder."""
    data = tmp_path / "data"
    t = {"wiki_dumps": data / "wiki_dumps", "osm_regions": data / "osm_regions", "models": data / "models" / "ollama",
         "hf_models": data / "models" / "huggingface" / "hub"}
    rel = f"models--o--m/snapshots/{_REV}/config.json"
    bk = _backup(tmp_path, {
        "wiki_dumps/" + _DUMPS[1]: b"dump", "osm_regions/france-latest.osm.pbf": b"map",
        "models/" + f"blobs/{_BLOB}": b"blob", "models/" + _MANIFEST: b"{}",
        "hf_models/hub/" + rel: b'{"architectures": ["X"]}',
    })
    r = restore_folder_backup(bk, categories=["wiki_dumps", "osm_regions", "models", "hf_models"], targets=t)
    assert r["refused_shape"] == 0 and r["refused_reserved"] == 0 and r["refused_overlap"] == 0, r
    assert r["incomplete"] is False
    assert (t["hf_models"] / rel).is_file() and (t["models"] / _MANIFEST).is_file()


# --------------------------------------------------------------------------- the artifact path
def _staged(tmp_path: Path, members: list[tuple[str, str, bytes]]) -> tuple[Path, list[dict]]:
    staging = tmp_path / "staging"
    out = []
    for i, (cat, rel, data) in enumerate(members):
        name = f"blobs/{cat}/{i}"
        (staging / name).parent.mkdir(parents=True, exist_ok=True)
        (staging / name).write_bytes(data)
        out.append({"name": name, "category": cat, "rel": rel})
    return staging, out


def test_an_artifact_places_only_real_shapes(tmp_path):
    t = _targets(tmp_path)
    staging, fms = _staged(tmp_path, [
        ("wiki_dumps", _DUMPS[0], b"dump"), ("wiki_dumps", "evil.py", b"import os"), ("models", "x.pth", b"import os"),
    ])
    r = place_artifact_file_members(staging, fms, targets=t)
    assert (t["wiki_dumps"] / _DUMPS[0]).is_file()
    assert not (t["wiki_dumps"] / "evil.py").exists() and not (t["models"] / "x.pth").exists()
    assert r["refused_shape_total"] == 2
    assert {e["rel"]: e["why"] for e in r["refused"]} == {
        "evil.py": "not a file this kind of data has", "x.pth": "not a file this kind of data has"}


def test_an_artifact_never_places_into_the_hugging_face_home(tmp_path, monkeypatch):
    home = tmp_path / "hfhome"
    monkeypatch.setenv("HF_HOME", str(home))
    t = _targets(tmp_path, hf_models=home / "hub", wiki_dumps=home / "modules")
    staging, fms = _staged(tmp_path, [("wiki_dumps", _DUMPS[0], b"dump")])
    r = place_artifact_file_members(staging, fms, targets=t)
    assert not (home / "modules" / _DUMPS[0]).exists()
    assert r["refused_reserved_total"] == 1
    assert r["refused"] == [{"category": "wiki_dumps", "rel": _DUMPS[0], "why": "inside a reserved folder (hf_home)"}]


# --------------------------------------------------------------------------- after the first read
@pytest.mark.parametrize("rel,ok", [
    ("manifests/localhost:5000/library/m/latest", True),  # a registry with a port, as Ollama writes it
    ("manifests/registry.ollama.ai/library/llama3.2/3.2-1b-instruct-q4_K_M", True),
    ("manifests/a./b", False), ("manifests/r/l/m:x/t", False), ("manifests/r/l/m/" + "t" * 129, False),
])
def test_ollama_manifest_names_after_the_first_read(rel, ok):
    assert member_shape_ok("models", rel) is ok


def test_names_too_long_for_a_code_are_not_members():
    """The app's codes are 32 (wiki) and 64 (map) characters at most; a longer name would also overflow the temp name."""
    assert member_shape_ok("wiki_dumps", "a" * 32 + "wiki-latest-pages-articles.xml.bz2")
    assert not member_shape_ok("wiki_dumps", "a" * 33 + "wiki-latest-pages-articles.xml.bz2")
    assert member_shape_ok("osm_regions", "a" * 64 + "-latest.osm.pbf")
    assert not member_shape_ok("osm_regions", "a" * 65 + "-latest.osm.pbf")


@pytest.mark.parametrize("var,value", [("HF_MODULES_CACHE", "{t}/mods"), ("HF_HOME", "$OO_T621/hfx")])
def test_a_moved_modules_folder_and_a_home_with_a_variable_are_reserved(tmp_path, monkeypatch, var, value):
    monkeypatch.setenv("OO_T621", str(tmp_path))
    monkeypatch.setenv(var, value.format(t=tmp_path))
    place = tmp_path / ("mods" / Path("m") if var == "HF_MODULES_CACHE" else Path("hfx") / "modules" / "m")
    t = _targets(tmp_path, osm_regions=place)
    bk = _backup(tmp_path, {"osm_regions/france-latest.osm.pbf": b"map"})
    r = restore_folder_backup(bk, categories=["osm_regions"], targets=t)
    assert r["refused_reserved"] == 1 and not (place / "france-latest.osm.pbf").exists()


def test_one_models_drive_for_both_stores_still_restores_the_ollama_store(tmp_path, monkeypatch):
    """Second read: HF_HOME=/models with OLLAMA_MODELS=/models/ollama is a normal layout; the store is its own folder."""
    home = tmp_path / "models"
    monkeypatch.setenv("HF_HOME", str(home))
    t = _targets(tmp_path, hf_models=home / "hub", models=home / "ollama")
    bk = _backup(tmp_path, {"models/" + f"blobs/{_BLOB}": b"blob", "models/" + _MANIFEST: b"{}"})
    r = restore_folder_backup(bk, categories=["models"], targets=t)
    assert r["refused_reserved"] == 0 and r["incomplete"] is False, r
    assert (home / "ollama" / "blobs" / _BLOB).is_file()


@pytest.mark.parametrize("child", ["modules", "token", "stored_tokens"])
def test_a_category_put_in_a_code_folder_of_the_home_is_still_refused(tmp_path, monkeypatch, child):
    home = tmp_path / "models"
    monkeypatch.setenv("HF_HOME", str(home))
    t = _targets(tmp_path, hf_models=home / "hub", osm_regions=home / child / "maps")
    bk = _backup(tmp_path, {"osm_regions/france-latest.osm.pbf": b"map"})
    r = restore_folder_backup(bk, categories=["osm_regions"], targets=t)
    assert r["refused_reserved"] == 1 and not list(home.rglob("france-latest.osm.pbf"))


def test_a_category_outside_the_home_never_reaches_into_it(tmp_path, monkeypatch):
    """The home inside another category's folder: that category's members may not land in the home."""
    wiki = tmp_path / "wiki"
    home = wiki / "hf"
    monkeypatch.setenv("HF_HOME", str(home))
    t = _targets(tmp_path, hf_models=home / "hub", wiki_dumps=wiki)
    r = _Territories_reserved(t, "wiki_dumps", home / "anything")
    assert r == "hf_home"


def _Territories_reserved(t, cat, dst):  # noqa: N802 - the class it reaches
    from src.backup.folder_backup import _Territories

    return _Territories(t).reserved(cat, dst)
