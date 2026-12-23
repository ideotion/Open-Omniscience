"""Row 728: ``refs/main`` naming a snapshot that is not on the disk reads incomplete, never cached.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The server starts offline with no revision, so it opens the revision ``refs/main`` names. The cache check judged that
revision when it was on the disk, and every revision with a config otherwise: with ``refs/main`` naming a snapshot
that was not there (or was there with nothing the loader needs), another complete revision made the model read as
cached, and the start would then fail. The same held for a ``refs/main`` that could not be read.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.backup import hf_layout as H
from src.llm import vllm_lifecycle as vl
from src.llm.ollama import MINISTRAL_VLLM_MODEL

_REPO = "models--" + MINISTRAL_VLLM_MODEL.replace("/", "--")
_HEAD = "a" * 40  # what refs/main names
_OTHER = "b" * 40  # a complete revision that is on the disk
_PLAIN = ": a restore left them out or they are missing. Download it again to complete it."
_NO_SNAPSHOT = [{"file": "config.json", "why": H.HF_MISSING}]
_UNREAD = [{"file": "refs/main", "why": H.HF_REFUSED_UNREAD}]


def _touch(p: Path, data: bytes) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


class _Ctx:
    stopping = False

    def set_progress(self, **_kw) -> None:
        return None


@pytest.fixture
def cache(tmp_path, monkeypatch):
    """A complete revision on the disk, and ``refs/main`` naming another one that is not there."""
    live = tmp_path / "live-hub"
    live.mkdir()
    monkeypatch.setattr(vl, "hf_cache_dir", lambda: live)
    monkeypatch.setattr("src.llm.model_store.legacy_hf_home", lambda: None)
    venv_py = tmp_path / "python"
    venv_py.write_text("", encoding="utf-8")
    monkeypatch.setattr(vl, "venv_python", lambda: venv_py)
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: False)
    monkeypatch.delenv("OO_MODEL_REVISION", raising=False)
    _touch(live / _REPO / "refs" / "main", _HEAD.encode())
    _touch(live / _REPO / "snapshots" / _OTHER / "config.json", b"{}")
    return live


def _hub(cache: Path, rev: str, *, moves_main: bool):
    def _runner(argv, env=None, should_stop=None):
        snap = cache / _REPO / "snapshots" / rev
        _touch(snap / "config.json", b"{}")
        if moves_main:
            (cache / _REPO / "refs" / "main").write_bytes(rev.encode())
        yield f"__downloaded__ {snap}"
        yield "__exit__ 0"

    return _runner


def _state() -> dict:
    return vl.model_cache_state(MINISTRAL_VLLM_MODEL)


# -- the row: refs/main names a snapshot the loader could not open ---------------------------------------------------

def test_refs_main_naming_a_snapshot_folder_that_does_not_exist_reads_incomplete(cache):
    st = _state()
    assert st["cached"] is False, "the server opens refs/main's revision, and it is not on the disk"
    assert st["incomplete_files"] == _NO_SNAPSHOT and st["incomplete_count"] == 1
    assert st["incomplete"] == "the model is on the disk but 1 of its files are not (config.json)" + _PLAIN
    assert st["pin_blocks_completion"] is False


def test_refs_main_naming_an_empty_snapshot_folder_reads_incomplete(cache):
    (cache / _REPO / "snapshots" / _HEAD).mkdir()
    st = _state()
    assert st["cached"] is False and st["incomplete_files"] == _NO_SNAPSHOT


def test_refs_main_naming_a_snapshot_without_a_loader_config_reads_incomplete(cache):
    _touch(cache / _REPO / "snapshots" / _HEAD / "tokenizer.json", b"{}")
    st = _state()
    assert st["cached"] is False and st["incomplete_files"] == _NO_SNAPSHOT


def test_refs_main_naming_a_complete_snapshot_reads_cached_as_before(cache):
    _touch(cache / _REPO / "snapshots" / _HEAD / "config.json", b"{}")
    st = _state()
    assert st["cached"] is True and st["incomplete"] is None


def test_a_trailing_newline_in_refs_main_changes_nothing(cache):
    _touch(cache / _REPO / "snapshots" / _HEAD / "config.json", b"{}")
    (cache / _REPO / "refs" / "main").write_bytes(_HEAD.encode() + b"\n")
    assert _state()["cached"] is True


def test_the_other_gaps_are_still_listed_beside_it(cache):
    """A shard another revision's index names is still shown: nothing is hidden by the new entry."""
    _touch(cache / _REPO / "snapshots" / _OTHER / "model.safetensors.index.json",
           b'{"weight_map": {"w": "model-00001-of-00001.safetensors"}}')
    files = _state()["incomplete_files"]
    assert _NO_SNAPSHOT[0] in files
    assert {"file": "model-00001-of-00001.safetensors", "why": H.HF_MISSING} in files


# -- refs/main that cannot be read ------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw", [b"\xff\xfe", b"../" + b"a" * 40, b"a b", b"\x00" * 40])
def test_refs_main_that_does_not_hold_a_revision_name_reads_incomplete(cache, raw):
    (cache / _REPO / "refs" / "main").write_bytes(raw)
    st = _state()
    assert st["cached"] is False and st["incomplete_files"] == _UNREAD
    assert st["incomplete"] == "the model is on the disk but 1 of its files are not (refs/main)" + _PLAIN


def test_refs_main_that_is_a_folder_reads_incomplete(cache):
    (cache / _REPO / "refs" / "main").unlink()
    (cache / _REPO / "refs" / "main").mkdir()
    st = _state()
    assert st["cached"] is False and st["incomplete_files"] == _UNREAD


def test_refs_main_whose_read_fails_reads_incomplete(cache, monkeypatch):
    import builtins

    real_open = builtins.open
    target = str(cache / _REPO / "refs" / "main")

    def _open(file, *a, **kw):
        if str(file) == target:
            raise PermissionError(13, "denied")
        return real_open(file, *a, **kw)

    monkeypatch.setattr(builtins, "open", _open)
    st = _state()
    assert st["cached"] is False and st["incomplete_files"] == _UNREAD


def test_an_overlong_refs_main_is_never_read_whole_and_reads_incomplete(cache):
    (cache / _REPO / "refs" / "main").write_bytes(b"a" * 5000)
    st = _state()
    assert st["cached"] is False and st["incomplete_files"] == _UNREAD


# -- unchanged: refs/main missing altogether, and a cache with nothing loadable --------------------------------------

def test_refs_main_missing_altogether_with_a_complete_revision_reads_cached_as_before(cache):
    (cache / _REPO / "refs" / "main").unlink()
    assert _state()["cached"] is True


def test_no_refs_folder_at_all_reads_cached_as_before(cache):
    (cache / _REPO / "refs" / "main").unlink()
    (cache / _REPO / "refs").rmdir()
    assert _state()["cached"] is True


def test_with_no_revision_holding_a_config_the_answer_is_unchanged(cache):
    """Nothing here could have read as cached, so the earlier answers (partial, or not downloaded) stay."""
    (cache / _REPO / "snapshots" / _OTHER / "config.json").unlink()
    st = _state()
    assert st["cached"] is False and not st.get("incomplete_files")
    _touch(cache / _REPO / "snapshots" / _HEAD / "tokenizer.json", b"{}")
    st = _state()
    assert st["cached"] is False and not st.get("incomplete_files") and st["incomplete"]


# -- the advice is one that works -------------------------------------------------------------------------------------

def test_an_unpinned_download_completes_it(cache):
    out = vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, "c" * 40, moves_main=True))
    assert out["cached"] is True


def test_under_a_pin_on_another_revision_the_advice_is_to_clear_the_pin_and_never_loops(cache, monkeypatch):
    monkeypatch.setenv("OO_MODEL_REVISION", _OTHER)
    for _ in range(2):
        out = vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL,
                                        runner=_hub(cache, _OTHER, moves_main=False))
        assert out["cached"] is False and out["pin_blocks_completion"] is True
        assert out["incomplete_files"] == _NO_SNAPSHOT
        assert _PLAIN not in out["incomplete"]
        assert f"but the server opens revision {_HEAD}, the one refs/main names" in out["incomplete"]
        assert out["incomplete"].endswith("Remove that setting, restart the app, then download it again.")


def test_under_a_pin_on_the_revision_refs_main_names_a_download_is_the_advice_and_works(cache, monkeypatch):
    monkeypatch.setenv("OO_MODEL_REVISION", _HEAD)
    st = _state()
    assert st["pin_blocks_completion"] is False and st["incomplete"].endswith(_PLAIN)
    out = vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, _HEAD, moves_main=False))
    assert out["cached"] is True


def test_refs_main_unreadable_under_a_pin_never_gets_the_advice_that_loops(cache, monkeypatch):
    monkeypatch.setenv("OO_MODEL_REVISION", _OTHER)
    (cache / _REPO / "refs" / "main").write_bytes(b"\xff\xfe")
    out = vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, _OTHER, moves_main=False))
    assert out["cached"] is False and out["pin_blocks_completion"] is True
    assert out["incomplete_files"] == _UNREAD and _PLAIN not in out["incomplete"]
    assert out["incomplete"].endswith("Remove that setting, restart the app, then download it again.")


# -- what reads it ----------------------------------------------------------------------------------------------------

def test_the_catalogue_carries_it_and_the_model_is_not_installed(cache, monkeypatch):
    from src.api import llm as api

    monkeypatch.setattr(api, "_provisioning_backend", lambda _r: {"backend": "vllm", "chosen_because": "t",
                                                                  "prerequisite": None})
    monkeypatch.setattr("src.llm.backend.resolve_backend", lambda: None)
    monkeypatch.setattr(api, "active_model", lambda *_a: MINISTRAL_VLLM_MODEL)
    monkeypatch.setattr("src.llm.model_catalog.catalog_for",
                        lambda _b: {"models": [{"available": True, "artifact": MINISTRAL_VLLM_MODEL}]})
    m = api.llm_model_catalog(backend="vllm")["models"][0]
    assert m["installed"] is False and m["incomplete_files"] == _NO_SNAPSHOT and m["pin_blocks_completion"] is False


def test_the_page_says_the_existing_line_whatever_the_reason_code():
    """No sentence was added for this row: the page picks its line from the pin field alone, never from ``why``."""
    import re

    from tests.js_source_helper import function_source, read_static

    js = read_static("app-ai-tools.js")
    # The line is chosen by the pin field; the file reads no reason code of an entry anywhere. The one ``.why`` the file
    # reads is the model MOVE's result (row 1004, R1009: its content check before removal), never a model entry's.
    assert ".why" not in function_source(js, "_modelCatalogRowsHtml")
    assert re.findall(r"\w+\.why\b[^\n]*", js) == ['r.why === "content-differs-before-removal"', 'r.why === "copy-not-held"']  # row 1016: its own line
    assert ".why" in function_source(js, "migrateOllamaStore")
    assert "const gapText = m.pin_blocks_completion\n" in js
    assert ('_tf("{n} of its files are not on this computer ({files}): a restore left them out or they are missing. '
            'Download it again to complete it.", gapArgs)') in js
