"""Row 1352: the panic wipe treats the app's own default data folder as its own, keys folder and Hugging Face token included.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The erase first marks the folder as erased, then asks whether the app chose it. That question went through ``src.paths.data_dir``,
which refuses a folder an erase has started on, so the default folder was answered "not the app's own" as soon as it held a
``keys`` folder: only the app's names went, the folder and the sign-in token stayed, and the page said the folder was not the
app's. A folder the person chose keeps its protection, and so does a default folder whose name is a link to a folder elsewhere.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from src import paths
from src.safety import crypto_erase, data_scope, uninstall
from tests.os_scope import scope_os_path


def _library(folder: Path) -> Path:
    (folder / "keys").mkdir(parents=True)
    (folder / "cache" / "huggingface").mkdir(parents=True)
    (folder / "open_omniscience.db").write_bytes(b"\x07" * 9000)
    (folder / "keys" / "custody_ed25519.pem").write_bytes(b"a key")
    (folder / "cache" / "huggingface" / "token").write_bytes(b"hf_secret")
    return folder


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "app"
    root.mkdir()
    monkeypatch.delenv("OO_DATA_DIR", raising=False)
    monkeypatch.setattr(paths, "_REPO_ROOT", root)
    monkeypatch.setattr(paths, "_is_source_checkout", lambda: True)
    return root


def test_the_default_folder_goes_whole_with_its_keys_and_token(app):
    folder = _library(app / "data")
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=folder)
    assert not folder.exists()
    assert report["removed"] and not report["hf_token_left"] and not report["left_untouched"]


def test_a_folder_the_person_chose_keeps_what_is_not_the_app_s(app, tmp_path, monkeypatch):
    folder = _library(tmp_path / "my folder")
    (folder / "thesis.txt").write_bytes(b"mine")
    monkeypatch.setenv("OO_DATA_DIR", str(folder))
    crypto_erase.quick_crypto_erase(confirm=True, data_dir=folder)
    assert (folder / "thesis.txt").read_bytes() == b"mine"
    assert not (folder / "open_omniscience.db").exists() and not (folder / "keys" / "custody_ed25519.pem").exists()


def test_a_default_folder_that_is_a_link_keeps_what_is_not_the_app_s_and_says_so(app, tmp_path):
    elsewhere = _library(tmp_path / "elsewhere")
    (elsewhere / "thesis.txt").write_bytes(b"mine")
    try:
        (app / "data").symlink_to(elsewhere, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"this account cannot make a link: {exc}")
    assert data_scope.folder_scope(app / "data")["reason"] == "shared_folder"
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=app / "data")
    assert (elsewhere / "thesis.txt").read_bytes() == b"mine"
    assert not (elsewhere / "open_omniscience.db").exists() and not (elsewhere / "keys" / "custody_ed25519.pem").exists()
    assert not report["removed"] and "thesis.txt" in str(report["left_untouched"])


def test_a_link_higher_up_the_path_does_not_make_the_default_folder_somebody_else_s(app, tmp_path, monkeypatch):
    _library(app / "data")
    try:
        (tmp_path / "way in").symlink_to(app, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"this account cannot make a link: {exc}")
    monkeypatch.setattr(paths, "_REPO_ROOT", tmp_path / "way in")
    paths.latch_erased(app / "data")
    assert data_scope.folder_scope(tmp_path / "way in" / "data")["broad"] is False


@pytest.mark.parametrize("seen_by", ["ismount", "mount table"])
def test_a_folder_mounted_on_the_default_folder_keeps_what_is_not_the_app_s(app, monkeypatch, seen_by):
    """A bind mount of the same disk is in the system's mount table only: ``ismount`` compares device numbers."""
    folder = _library(app / "data")
    (folder / "thesis.txt").write_bytes(b"mine")
    if seen_by == "ismount":
        scope_os_path(monkeypatch, data_scope, ismount=lambda p: Path(p) == folder.resolve())
    else:
        monkeypatch.setattr(uninstall, "_mount_points", lambda: {str(folder.resolve())})
    assert data_scope.folder_scope(folder)["reason"] == "mount_point"
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=folder)
    assert (folder / "thesis.txt").read_bytes() == b"mine" and "thesis.txt" in str(report["left_untouched"])
    assert not (folder / "open_omniscience.db").exists()


def test_a_linked_default_folder_with_only_the_app_s_files_is_said_as_a_link(app, tmp_path):
    elsewhere = _library(tmp_path / "elsewhere")
    try:
        (app / "data").symlink_to(elsewhere, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"this account cannot make a link: {exc}")
    assert data_scope.folder_scope(app / "data") == {"broad": True, "reason": "linked_folder"}
    assert "a link to a folder elsewhere" in (data_scope.startup_warning(app / "data") or "")
    js = (Path(__file__).resolve().parents[1] / "src/static/data-volume.js").read_text(encoding="utf-8")
    assert all(f"    {code}: " in js for code in data_scope.REASON_TEXT), "the page has a sentence for every reason"


@pytest.mark.skipif(os.name == "nt", reason="Windows takes '..' out of a path as text, before any link in it is followed")
def test_a_link_is_seen_behind_a_parent_step_that_follows_a_link(app, tmp_path, monkeypatch):
    theirs = _library(tmp_path / "theirs")
    (theirs / "thesis.txt").write_bytes(b"mine")
    (tmp_path / "real" / "deep").mkdir(parents=True)
    (tmp_path / "x").mkdir()
    (tmp_path / "real" / paths.APP_DIRNAME).symlink_to(theirs, target_is_directory=True)
    (tmp_path / "x" / "l").symlink_to(tmp_path / "real" / "deep", target_is_directory=True)
    monkeypatch.setattr(paths, "_is_source_checkout", lambda: False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "x" / "l") + "/..")
    assert data_scope.folder_scope(paths.data_dir_path())["reason"] == "shared_folder"
