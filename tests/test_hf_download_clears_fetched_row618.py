"""Row 618: a model download clears only the restore-record entries of the revision it fetched.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 612 records, in a model's folder, the files a restore left out; a download used to remove that record whole. The
server starts offline with no revision, so it opens the revision ``refs/main`` names. A download pinned to a commit
fetches that commit and leaves ``refs/main`` where it was, so clearing the whole record hid the files left out of the
revision the server opens: the model read as cached and the start would fail on a missing file. The download is faked
here, as in the other tests of the download worker; it lays down only what the hub would.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.backup import hf_layout as H
from src.llm import vllm_lifecycle as vl
from src.llm.ollama import MINISTRAL_VLLM_MODEL

_REPO = "models--" + MINISTRAL_VLLM_MODEL.replace("/", "--")
_HEAD = "a" * 40  # what refs/main names: the revision the server opens
_PIN = "b" * 40  # the commit a pinned download fetches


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
    live = tmp_path / "live-hub"
    live.mkdir()
    monkeypatch.setattr(vl, "hf_cache_dir", lambda: live)
    monkeypatch.setattr("src.llm.model_store.legacy_hf_home", lambda: None)
    venv_py = tmp_path / "python"
    venv_py.write_text("", encoding="utf-8")
    monkeypatch.setattr(vl, "venv_python", lambda: venv_py)
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: False)
    # The restored revision refs/main names, with its tokenizer left out and recorded (row 612).
    _touch(live / _REPO / "refs" / "main", _HEAD.encode())
    _touch(live / _REPO / "snapshots" / _HEAD / "config.json", b"{}")
    H.record_hf_left_out(live, [(f"hub/{_REPO}/snapshots/{_HEAD}/tokenizer.json", H.HF_REFUSED_UNREAD),
                                (f"hub/{_REPO}/snapshots/{_PIN}/tokenizer.json", H.HF_REFUSED_UNREAD)])
    return live


def _hub(cache: Path, rev: str, *, moves_main: bool):
    """A fake ``snapshot_download``: lays ``rev`` down complete; moves ``refs/main`` only for a branch download."""

    def _runner(argv, env=None, should_stop=None):
        snap = cache / _REPO / "snapshots" / rev
        _touch(snap / "config.json", b"{}")
        _touch(snap / "tokenizer.json", b"{}")
        if moves_main:
            (cache / _REPO / "refs" / "main").write_bytes(rev.encode())
        yield f"__downloaded__ {snap}"
        yield "__exit__ 0"

    return _runner


def test_a_pinned_download_never_hides_what_the_revision_refs_main_names_is_missing(cache, monkeypatch):
    monkeypatch.setenv("OO_MODEL_REVISION", _PIN)
    assert vl.model_cache_state(MINISTRAL_VLLM_MODEL)["cached"] is False
    out = vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, _PIN, moves_main=False))
    assert out["downloaded"] is True and out["integrity"]["verified"] is True
    assert out["cached"] is False, "the server opens refs/main's revision, and its tokenizer is still not there"
    assert {"file": "tokenizer.json", "why": H.HF_REFUSED_UNREAD} in out["incomplete_files"]
    left = H._read_record(cache / _REPO)
    assert left == [{"rel": f"snapshots/{_HEAD}/tokenizer.json", "why": H.HF_REFUSED_UNREAD}], (
        "only the fetched revision's entries go"
    )


def test_the_fetched_revisions_entries_go_even_for_a_file_the_hub_did_not_send(cache, monkeypatch):
    monkeypatch.setenv("OO_MODEL_REVISION", _PIN)
    H.record_hf_left_out(cache, [(f"hub/{_REPO}/snapshots/{_PIN}/extra.txt", H.HF_REFUSED_UNREAD)])
    vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, _PIN, moves_main=False))
    assert [e["rel"] for e in H._read_record(cache / _REPO)] == [f"snapshots/{_HEAD}/tokenizer.json"]


def test_a_pinned_download_keeps_another_revisions_placed_but_unverified_entry(cache, monkeypatch):
    """An entry that says a file is on this computer but was not verified there is not cleared by a download of a
    different revision: that download verified nothing of it."""
    monkeypatch.setenv("OO_MODEL_REVISION", _PIN)
    H.record_hf_left_out(cache, [(f"hub/{_REPO}/snapshots/{_HEAD}/config.json", H.HF_NOT_READ_BACK)])
    vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, _PIN, moves_main=False))
    assert {"rel": f"snapshots/{_HEAD}/config.json", "why": H.HF_NOT_READ_BACK} in H._read_record(cache / _REPO)


def test_under_a_pin_a_placed_but_unverified_file_of_refs_mains_revision_gets_the_pin_advice(cache, monkeypatch):
    """Such an entry survives a download of the pinned revision, so the advice must be the pin sentence, before and
    after that download: "download it again" could never complete it."""
    monkeypatch.setenv("OO_MODEL_REVISION", _PIN)
    (cache / _REPO / H.HF_INCOMPLETE_NAME).unlink()
    H.record_hf_left_out(cache, [(f"hub/{_REPO}/snapshots/{_HEAD}/config.json", H.HF_NOT_READ_BACK)])
    before = vl.model_cache_state(MINISTRAL_VLLM_MODEL)
    assert before["cached"] is False and before["pin_blocks_completion"] is True
    vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, _PIN, moves_main=False))
    after = vl.model_cache_state(MINISTRAL_VLLM_MODEL)
    assert after["cached"] is False and after["pin_blocks_completion"] is True


def test_a_download_of_the_revision_refs_main_names_clears_the_whole_record(cache, monkeypatch):
    """An unpinned download moves refs/main to what it fetched: the server opens that, so nothing recorded for an
    older revision may hold the model back (else no download could ever make it complete again)."""
    monkeypatch.delenv("OO_MODEL_REVISION", raising=False)
    new = "c" * 40
    out = vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, new, moves_main=True))
    assert out["cached"] is True
    assert not (cache / _REPO / H.HF_INCOMPLETE_NAME).exists()


def test_an_unreadable_record_stays_when_the_download_is_not_what_refs_main_names(cache, monkeypatch):
    """What it listed cannot be known, so it may name the revision the server opens: the model stays incomplete."""
    monkeypatch.setenv("OO_MODEL_REVISION", _PIN)
    (cache / _REPO / H.HF_INCOMPLETE_NAME).write_bytes(b"\xff")
    out = vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, _PIN, moves_main=False))
    assert out["cached"] is False
    assert (cache / _REPO / H.HF_INCOMPLETE_NAME).read_bytes() == b"\xff"


def test_an_unreadable_record_goes_when_the_download_is_what_refs_main_names(cache, monkeypatch):
    monkeypatch.delenv("OO_MODEL_REVISION", raising=False)
    (cache / _REPO / H.HF_INCOMPLETE_NAME).write_bytes(b"\xff")
    out = vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, _HEAD, moves_main=True))
    assert out["cached"] is True


# -- Review fixes: the advice must be one that can work, and a failed rewrite is said --------------------------------

_PLAIN = ": a restore left them out or they are missing. Download it again to complete it."


def test_with_a_pin_on_another_revision_the_advice_is_to_clear_the_pin(cache, monkeypatch):
    monkeypatch.setenv("OO_MODEL_REVISION", _PIN)
    out = vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, _PIN, moves_main=False))
    msg = out["incomplete"]
    assert _PLAIN not in msg
    assert "OO_MODEL_REVISION" in msg and f"revision {_HEAD}, the one refs/main names" in msg
    assert msg.endswith("Remove that setting, restart the app, then download it again.")
    # The same state reads the same way before any download, and an unreadable record too.
    (cache / _REPO / H.HF_INCOMPLETE_NAME).write_bytes(b"\xff")
    assert "Remove that setting" in vl.model_cache_state(MINISTRAL_VLLM_MODEL)["incomplete"]


def test_without_a_pin_the_advice_is_unchanged(cache, monkeypatch):
    monkeypatch.delenv("OO_MODEL_REVISION", raising=False)
    msg = vl.model_cache_state(MINISTRAL_VLLM_MODEL)["incomplete"]
    assert msg == "the model is on the disk but 1 of its files are not (tokenizer.json)" + _PLAIN


def test_with_a_pin_whose_own_revision_is_all_that_is_missing_a_download_is_still_the_advice(cache, monkeypatch):
    """A download of the pinned revision clears its own entries, so here "download it again" does work."""
    monkeypatch.setenv("OO_MODEL_REVISION", _PIN)
    _touch(cache / _REPO / "snapshots" / _HEAD / "tokenizer.json", b"{}")
    msg = vl.model_cache_state(MINISTRAL_VLLM_MODEL)["incomplete"]
    assert msg.endswith(_PLAIN)


def test_a_record_that_cannot_be_rewritten_is_kept_and_said(cache, monkeypatch, caplog):
    """The rewrite fails for real, with no os function replaced (R351): the temporary name it would create is already
    taken, so its exclusive create refuses. The record stays, one warning says so, and the file that was there is
    never removed (only a file the call itself created ever is)."""
    import logging
    import secrets

    monkeypatch.setattr(secrets, "token_hex", lambda _n=None: "f" * 16)
    rec = cache / _REPO / H.HF_INCOMPLETE_NAME
    taken = Path(str(rec) + "." + "f" * 16 + ".tmp")
    taken.write_bytes(b"not ours")
    before = rec.read_bytes()
    with caplog.at_level(logging.WARNING, logger="src.backup.hf_layout"):
        H.hf_clear_record(cache / _REPO, _PIN)
    assert rec.read_bytes() == before
    assert "could not be rewritten" in caplog.text and "kept" in caplog.text and "FileExistsError" in caplog.text
    assert str(cache) not in caplog.text
    assert taken.read_bytes() == b"not ours"


# -- The page side: the catalogue passes the fact, the page says the way out that works -------------------------------

_PAGE_PIN = ("{n} of its files are not on this computer ({files}). A revision pin is set (OO_MODEL_REVISION), and a "
             "download of the pinned revision cannot complete it. Remove that setting, restart the app, then download "
             "it again.")  # approved by the user 2026-12-02


def _catalog(monkeypatch) -> dict:
    from src.api import llm as api

    monkeypatch.setattr(api, "_provisioning_backend", lambda _r: {"backend": "vllm", "chosen_because": "t",
                                                                  "prerequisite": None})
    monkeypatch.setattr("src.llm.backend.resolve_backend", lambda: None)
    monkeypatch.setattr(api, "active_model", lambda *_a: MINISTRAL_VLLM_MODEL)
    monkeypatch.setattr("src.llm.model_catalog.catalog_for",
                        lambda _b: {"models": [{"available": True, "artifact": MINISTRAL_VLLM_MODEL}]})
    return api.llm_model_catalog(backend="vllm")["models"][0]


def test_the_catalogue_says_when_a_pin_blocks_completion(cache, monkeypatch):
    monkeypatch.setenv("OO_MODEL_REVISION", _PIN)
    m = _catalog(monkeypatch)
    assert m["installed"] is False and m["incomplete_files"] and m["pin_blocks_completion"] is True


def test_the_catalogue_says_no_pin_block_without_a_pin(cache, monkeypatch):
    monkeypatch.delenv("OO_MODEL_REVISION", raising=False)
    m = _catalog(monkeypatch)
    assert m["installed"] is False and m["incomplete_files"] and m["pin_blocks_completion"] is False


def test_the_page_picks_the_pin_sentence_from_the_field_and_has_it_in_every_locale():
    import json

    root = Path(__file__).resolve().parents[1]
    js = (root / "src/static/app-ai-tools.js").read_text(encoding="utf-8")
    assert "m.pin_blocks_completion" in js and f'_tf("{_PAGE_PIN}", gapArgs)' in js
    for f in sorted((root / "src/static/locales").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        assert d.get(_PAGE_PIN) and all(x in d[_PAGE_PIN] for x in ("{n}", "{files}", "OO_MODEL_REVISION")), f.name
        assert not any(k.startswith("{n} of its files are not on this computer ({files}). A revision pin is set, so")
                       for k in d), f.name  # the earlier wording is gone


# -- refs/main missing under a pin (a restore stopped part-way): never the advice that loops -------------------------

def _no_main(cache: Path) -> None:
    (cache / _REPO / "refs" / "main").unlink()
    H.record_hf_left_out(cache, [(f"hub/{_REPO}/refs/main", H.HF_NOT_RESTORED)])


def test_refs_main_missing_under_a_pin_says_so_and_two_downloads_never_loop_on_the_plain_advice(cache, monkeypatch):
    monkeypatch.setenv("OO_MODEL_REVISION", _PIN)
    _no_main(cache)
    for _ in range(2):
        out = vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL,
                                        runner=_hub(cache, _PIN, moves_main=False))
        assert out["cached"] is False and out["pin_blocks_completion"] is True
        assert _PLAIN not in out["incomplete"]
        assert "the cache does not say which revision the server opens (refs/main is missing)" in out["incomplete"]
        assert out["incomplete"].endswith("Remove that setting, restart the app, then download it again.")
    m = _catalog(monkeypatch)
    assert m["pin_blocks_completion"] is True


def test_refs_main_missing_with_an_unreadable_record_under_a_pin_blocks_too(cache, monkeypatch):
    monkeypatch.setenv("OO_MODEL_REVISION", _PIN)
    (cache / _REPO / "refs" / "main").unlink()
    (cache / _REPO / H.HF_INCOMPLETE_NAME).write_bytes(b"\xff")
    out = vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, _PIN, moves_main=False))
    assert out["cached"] is False and out["pin_blocks_completion"] is True
    assert "refs/main is missing" in out["incomplete"]


def test_refs_main_missing_then_the_pin_cleared_one_download_completes_it(cache, monkeypatch):
    """What the advice says works: an unpinned download writes refs/main and the record goes whole."""
    monkeypatch.setenv("OO_MODEL_REVISION", _PIN)
    _no_main(cache)
    vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, _PIN, moves_main=False))
    monkeypatch.delenv("OO_MODEL_REVISION")
    out = vl.run_model_download_job(_Ctx(), model=MINISTRAL_VLLM_MODEL, runner=_hub(cache, "c" * 40, moves_main=True))
    assert out["cached"] is True


def test_a_pin_recorded_in_the_build_is_never_told_to_be_removed(cache, monkeypatch):
    """Unreachable today (the table ships blank): the server text must still be true for that basis."""
    from src.llm import weights_pin as W

    monkeypatch.delenv("OO_MODEL_REVISION", raising=False)
    monkeypatch.setattr(W, "HF_REVISION_PINS", {MINISTRAL_VLLM_MODEL: _PIN})
    st = vl.model_cache_state(MINISTRAL_VLLM_MODEL)
    assert st["pin_blocks_completion"] is True
    assert "Remove that setting" not in st["incomplete"]
    assert st["incomplete"].endswith("This build pins that revision, so a download here cannot complete the model.")
