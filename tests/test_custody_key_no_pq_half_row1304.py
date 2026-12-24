"""A custody key made without the post-quantum library is restored, marked, and never called this installation's (row 1304, R1142).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

An install without the optional post-quantum library makes ``keys/custody_ed25519.pem`` and no ML-DSA file. The restore
took that for half of a pair and never placed it. It is that install's whole identity, so it is placed now, with the
restored-key marker written FIRST (R816: a placed key counts as another installation's) and a visible mark that it has no
post-quantum half. A key whose log was last signed with both halves has lost one, and is still refused.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.backup import merge
from src.backup.import_reports import render_import_report_markdown
from src.custody import signing
from src.custody.log import CustodyLog, describe_export
from src.custody.signing import HybridSigner
from src.reporting.evidence import is_this_installations_key, restored_key_marker
from tests.test_restore_key_rewrap import (
    CUSTODY_ED,
    CUSTODY_ML,
    HERE,
    SOURCE,
    _FakeMldsa,
    _hold,
    _nothing_held_unless_a_test_holds_one,  # noqa: F401 - autouse here too: its own data folder, no passphrase held
    _pub,
    _stage,
    _wrapped,
)

ANNOTATIONS_ED = "keys/annotations_ed25519.pem"


@pytest.fixture(autouse=True)
def _no_pq(monkeypatch):
    monkeypatch.setattr(signing, "PQC_AVAILABLE", False)


def _log(tmp_path: Path, name: str = "source") -> tuple[Path, HybridSigner, dict]:
    """A custody log signed with an Ed25519 key alone, its signer, and its export."""
    folder = tmp_path / name
    folder.mkdir()
    signer = HybridSigner(folder / "ed.pem", folder / "ml.key", use_pqc=False)
    with CustodyLog(db_path=folder / "custody_log.db", signer=signer) as log:
        log.record("article:1", "00" * 32, "ingest")
        bundle = log.export()
    return folder / "custody_log.db", signer, bundle


def _set_tail_signature(db: Path, text: str) -> None:
    import sqlite3

    con = sqlite3.connect(db)
    try:
        con.execute("UPDATE custody_entries SET signature_json = ? WHERE seq = (SELECT MAX(seq) FROM custody_entries)", (text,))
        con.commit()
    finally:
        con.close()


@pytest.mark.parametrize("library_here", [False, True])
def test_the_key_is_placed_marked_and_the_marker_is_there_first(tmp_path, monkeypatch, library_here):
    if library_here:
        monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
        monkeypatch.setattr(signing, "PQC_AVAILABLE", True)
    _hold(monkeypatch, HERE)
    key = Ed25519PrivateKey.generate()
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(key, SOURCE)}, SOURCE)
    marker = restored_key_marker(live / CUSTODY_ED)
    real, seen = merge._place_key_file, []

    def place(local, data):
        seen.append((local.name, marker.exists()))
        return real(local, data)

    monkeypatch.setattr(merge, "_place_key_file", place)
    out = merge.merge_side_files(staged)["keys"]
    assert out["restored"] == [CUSTODY_ED] and out["not_placed"] == [] and out["lone_halves"] == 0, out
    assert "notes" not in out
    assert seen == [("custody_ed25519.pem", True)], "R816: the marker is written before the key is placed"
    assert is_this_installations_key(_pub(key).hex(), live / CUSTODY_ED, own=_pub(key).hex()) is False
    [mark] = out["no_post_quantum_half"]
    assert mark["name"] == CUSTODY_ED and mark["mark"].startswith("custody_ed25519.pem was placed with no post-quantum half")
    assert mark["mark_i18n"][0]["t"] == merge._KEY_NO_PQ_HALF
    assert mark["mark"] in render_import_report_markdown({"outcome": "ok", "side_files": {"keys": out}})


def test_a_marker_that_cannot_be_written_places_no_key(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE)}, SOURCE)
    from src.reporting import evidence

    real = evidence.mark_key_as_restored

    def refuse(path=None, **kw):
        if path is not None and path.name == "custody_ed25519.pem":
            raise OSError(28, "no space")
        return real(path, **kw)

    monkeypatch.setattr(evidence, "mark_key_as_restored", refuse)
    out = merge.merge_side_files(staged)["keys"]
    assert out["restored"] == [] and out["no_post_quantum_half"] == [], out
    assert [e["reason"] for e in out["not_placed"]] == [merge._KEY_MARKER_UNWRITTEN]
    assert not (live / CUSTODY_ED).exists()


def test_the_old_log_never_reads_as_this_installations_once_the_key_is_placed(tmp_path, monkeypatch):
    """No false pass: the same bundle that would read as this installation's own if the marker were not asked."""
    from src.api import custody as api

    db, signer, bundle = _log(tmp_path)
    staged, live = _stage(tmp_path, {CUSTODY_ED: (tmp_path / "source" / "ed.pem").read_bytes()})
    staged.custody_path = db
    out = merge.merge_side_files(staged)["keys"]
    assert out["restored"] == [CUSTODY_ED], out
    local = signer.public_identity()
    assert describe_export(bundle, local=local)["verdict"] == "verified-against-your-keys", "the marker is what stops it"
    monkeypatch.setattr(api, "load_settings", lambda: type("S", (), {"pqc_enabled": False, "store_unreadable": False})())
    got = api.verify_bundle(api.VerifyBundleRequest(bundle=bundle))
    assert got["verified"] is True and got["verdict"] == "signatures-valid-signer-not-yours", got
    assert not any(s["yours"] for s in got["signed_by"])
    assert api._restored_without_pq_half() is True
    (live / CUSTODY_ML).write_bytes(b"made since")
    assert api._restored_without_pq_half() is False


@pytest.mark.parametrize(
    "tail",
    [
        json.dumps({"algorithm": "hybrid", "ed25519": {"pub": "aa"}, "ml_dsa": {"variant": "ML-DSA-65", "pub": "bb"}}),
        json.dumps({"algorithm": "hybrid"}),
        json.dumps(["hybrid"]),
        "not json",
    ],
)
def test_a_key_that_lost_its_other_half_is_still_refused(tmp_path, monkeypatch, tail):
    db, _signer, _bundle = _log(tmp_path)
    _set_tail_signature(db, tail)
    staged, live = _stage(tmp_path, {CUSTODY_ED: (tmp_path / "source" / "ed.pem").read_bytes()})
    staged.custody_path = db
    out = merge.merge_side_files(staged)["keys"]
    assert [e["reason"] for e in out["not_placed"]] == [merge._KEY_PAIR_LONE] and out["restored"] == [], out
    assert "cannot be checked here: key not restored" in out["notes"][0]["note"]
    assert not (live / CUSTODY_ED).exists()


def test_a_custody_log_refused_or_unreadable_places_no_lone_key(tmp_path):
    staged, live = _stage(tmp_path, {CUSTODY_ED: b"unused"})
    staged.custody_refused = "refused"
    assert merge._custody_log_never_needed_pq(staged) is False
    staged.custody_refused = None
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not a database" * 100)
    staged.custody_path = junk
    assert merge._custody_log_never_needed_pq(staged) is False


@pytest.mark.parametrize("local", [CUSTODY_ED, CUSTODY_ML])
def test_a_key_here_is_kept_and_gets_no_marker(tmp_path, monkeypatch, local):
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE)}, SOURCE)
    (live / "keys").mkdir()
    (live / local).write_bytes(b"mine")
    out = merge.merge_side_files(staged)["keys"]
    assert out["kept_local"] == [CUSTODY_ED] and out["restored"] == [] and out["no_post_quantum_half"] == [], out
    assert (live / local).read_bytes() == b"mine"
    assert not restored_key_marker(live / CUSTODY_ED).exists()


def test_only_the_custody_signer_is_covered(tmp_path, monkeypatch):
    """R1142 names the custody key. The annotation signer's lone half keeps R811's refusal and its note."""
    _hold(monkeypatch, HERE)
    staged, _live = _stage(tmp_path, {ANNOTATIONS_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE)}, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    assert [e["reason"] for e in out["not_placed"]] == [merge._KEY_PAIR_LONE], out
    assert "Signed by another installation" in out["notes"][0]["note"]


def test_the_words_are_in_every_locale_and_the_tab_says_the_same_sentence():
    import re

    root = Path(__file__).resolve().parent.parent / "src" / "static"
    files = sorted((root / "locales").glob("*.json"))
    assert len(files) == 12
    for f in files:
        table = json.loads(f.read_text(encoding="utf-8"))
        for text in (merge._CUSTODY_KEY_NONE_HERE, merge._KEY_NO_PQ_HALF):
            assert "{name}" in table[text], f.name
            assert f.name == "en.json" or table[text] != text, f.name
    js = (root / "app-ai-tools.js").read_text(encoding="utf-8")
    decl = re.search(r"const CUST_NO_PQ_HALF = ([^;]*);", js)
    assert "".join(re.findall(r'"([^"]*)"', decl.group(1))) == merge._KEY_NO_PQ_HALF
    assert "s.restored_without_pq_half ?" in js
