"""A backup that reads a file which is a second name of an open database closes nothing that drops this process's lock on it (R789)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from src.backup import folder_backup as fb
from src.backup import ollama_models as om
from src.backup import stream_backup as sb
from src.backup.volumes import MANIFEST_NAME
from src.database import connect
from tests.test_artifact_file_members import _corpus
from tests.test_hf_models_backup import _hf_cache

pytestmark = pytest.mark.skipif(os.name == "nt", reason="fcntl locks are POSIX's")

_TAKER = """
import sqlite3, sys
con = sqlite3.connect(sys.argv[1], timeout=0)
try:
    con.execute("BEGIN IMMEDIATE")
    print("taken")
except sqlite3.OperationalError:
    print("refused")
"""


def _another_process(db) -> str:
    return subprocess.run([sys.executable, "-c", _TAKER, str(db)], capture_output=True, text=True, timeout=60).stdout.strip()


@pytest.fixture
def held(tmp_path):
    """A database this process holds the write lock of."""
    db = tmp_path / "held.db"
    con = sqlite3.connect(db, isolation_level=None)
    con.execute("PRAGMA journal_mode=DELETE")
    con.execute("CREATE TABLE t(x)")
    con.execute("BEGIN IMMEDIATE")
    try:
        assert _another_process(db) == "refused"
        yield db
        assert _another_process(db) == "refused"
    finally:
        con.close()
        connect.let_go_of_idle_readers()
    ident = (db.stat().st_dev, db.stat().st_ino)
    assert ident not in connect._hdr_fds  # and nothing of ours stays open once nobody holds it


def _in_the_cache(tmp_path, held):
    root = _hf_cache(tmp_path)
    at = max(fb.collect_hf_model_items(root), key=lambda it: it.size).src
    at.unlink()
    os.link(held, at)
    return root, at


def _in_the_store(tmp_path, held):
    """Its second name is the file of an Ollama model."""
    store = tmp_path / "models"
    (store / "blobs").mkdir(parents=True)
    digest = hashlib.sha256(b"a model").hexdigest()
    os.link(held, store / "blobs" / f"sha256-{digest}")
    entry = store / "manifests" / "registry.ollama.ai" / "library" / "m" / "latest"
    entry.parent.mkdir(parents=True)
    entry.write_text(json.dumps({"layers": [{"digest": f"sha256:{digest}", "size": held.stat().st_size}]}), encoding="utf-8")
    return store


@pytest.mark.parametrize("handles", [True, False])
def test_a_folder_backup_of_a_second_name(tmp_path, held, monkeypatch, handles):
    if not handles:
        monkeypatch.setattr(fb, "_FD_RELATIVE", False)
    root, at = _in_the_cache(tmp_path, held)
    items = fb.collect_hf_model_items(root) + fb.collect_model_items(_in_the_store(tmp_path, held))
    for _ in range(2):  # the second run compares, or keeps
        assert _another_process(held) == "refused"
        res = fb.write_folder_backup(tmp_path / "bk", items)
        assert res["complete"] and res["files"] == len(items)
    copy = tmp_path / "bk" / "hf_models" / "hub" / at.relative_to(root / "hub")
    assert copy.stat().st_size == held.stat().st_size


def test_a_folder_backup_of_a_second_name_among_the_other_files(tmp_path, held):
    dumps = tmp_path / "wiki_dumps"
    dumps.mkdir()
    os.link(held, dumps / "a.bz2")
    items = fb.collect_dir_items(dumps, "wiki_dumps", None)
    assert fb.write_folder_backup(tmp_path / "bk", items)["copied"] == 1


def test_an_encrypted_backup_of_a_second_name(tmp_path, held, monkeypatch):
    root, _at = _in_the_cache(tmp_path, held)
    monkeypatch.setenv("HF_HUB_CACHE", str(root / "hub"))
    res = sb.write_stream_backup(tmp_path / "enc", "backup pass phrase one", 
                                 corpus_source=sb.CorpusSource(_corpus(tmp_path / "c.db"), "corpus.db", False, sb._no_freeze), side_members=[],
                                 include_blobs=["hf_models"], volume_size=65536)
    assert not res.get("files_left_out")
    listed = json.loads((tmp_path / "enc" / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert any(m["plaintext_bytes"] == held.stat().st_size for m in listed["members"])


def test_a_list_of_the_models_reads_a_second_name(tmp_path, held):
    store = _in_the_store(tmp_path, held)
    entry = store / "manifests" / "registry.ollama.ai" / "library" / "db" / "latest"
    entry.parent.mkdir(parents=True)
    os.link(held, entry)
    assert [m.ref for m in om.list_models(store)] == ["registry.ollama.ai/library/m:latest"]


@pytest.mark.parametrize("by", ["entry", "folder"])
def test_a_list_of_the_models_reads_a_link_to_it(tmp_path, held, by):
    store = tmp_path / "models"
    if by == "entry":
        entry = store / "manifests" / "registry.ollama.ai" / "library" / "db" / "latest"
        entry.parent.mkdir(parents=True)
        entry.symlink_to(held)
    else:
        (tmp_path / "home" / "a" / "b" / "c").mkdir(parents=True)
        os.rename(held, tmp_path / "home" / "a" / "b" / "c" / "held.db")  # one name, and the lock goes with it
        store.mkdir()
        (store / "manifests-v2").symlink_to(tmp_path / "home")
    for _ in range(3):
        om.list_models(store)
    if by == "folder":
        os.rename(tmp_path / "home" / "a" / "b" / "c" / "held.db", held)
    assert len(connect._hdr_fds[(held.stat().st_dev, held.stat().st_ino)]) == 1


def test_many_backups_of_a_second_name_keep_one_descriptor(tmp_path, held, monkeypatch):
    connect.let_go_of_idle_readers()
    monkeypatch.setattr(connect, "_IDLE_READERS_MAX", connect._idle_readers() + 3)  # those of an earlier test in this process may still wait
    monkeypatch.setattr(connect, "_ROOM_WAIT_S", 0)
    root, at = _in_the_cache(tmp_path, held)
    for n in range(5):
        os.link(held, at.with_name(f"{n}.safetensors"))
    items = fb.collect_hf_model_items(root)
    for n in range(5):
        assert fb.write_folder_backup(tmp_path / f"bk{n}", items)["copied"] == len(items)
    assert len(connect._hdr_fds[(held.stat().st_dev, held.stat().st_ino)]) == 1


def test_an_ordinary_backup_waits_for_no_database(tmp_path, monkeypatch):
    """An open of a database that failed keeps the descriptors of a while; those of files with one name are none of them."""
    monkeypatch.setattr(connect, "_IDLE_READERS_MAX", 1)
    monkeypatch.setattr(connect, "_ROOM_WAIT_S", 0)
    with pytest.raises(sqlite3.OperationalError):
        sqlite3.connect(tmp_path / "no" / "folder.db")
    before = {k: list(v) for k, v in connect._hdr_fds.items()}
    items = fb.collect_hf_model_items(_hf_cache(tmp_path))
    assert len(items) > 2 and fb.write_folder_backup(tmp_path / "bk", items)["copied"] == len(items)
    assert {k: list(v) for k, v in connect._hdr_fds.items()} == before
