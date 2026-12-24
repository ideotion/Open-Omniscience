"""A custody key made without the post-quantum library is restored, marked, and never called this installation's (row 1304, R1142).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

An install with post-quantum signing off (the default), or without its optional library, makes
``keys/custody_ed25519.pem`` and no ML-DSA file. The restore
took that for half of a pair and never placed it. It is that install's whole identity, so it is placed now, with the
restored-key marker written FIRST (R816: a placed key counts as another installation's) and a visible mark that it has no
post-quantum half. A key whose log shows it signing with both halves has lost one, and is still refused.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.backup import merge, staged_key
from src.backup.import_reports import render_import_report_markdown
from src.custody import signing
from src.custody.log import CustodyLog, describe_export
from src.custody.settings import CustodySettings
from src.custody.signing import HybridSigner
from src.reporting.evidence import (
    is_this_installations_key,
    mark_key_as_restored,
    restored_key_marker,
)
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


@pytest.fixture(autouse=True, params=["library absent", "library here, signing off"])
def _pq_library(request, monkeypatch):
    """Every test runs in both cases an Ed25519-only key comes from; the second is the default settings (R1148)."""
    here = request.param == "library here, signing off"
    if here:
        monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", here)
    return here


def _log(tmp_path: Path, name: str = "source") -> tuple[Path, HybridSigner, dict]:
    """A custody log signed with an Ed25519 key alone, its signer, and its export."""
    folder = tmp_path / name
    folder.mkdir()
    assert CustodySettings().pqc_enabled is False, "the default these tests stand for"
    signer = HybridSigner(folder / "ed.pem", folder / "ml.key", use_pqc=CustodySettings().pqc_enabled)
    assert not (folder / "ml.key").exists()
    with CustodyLog(db_path=folder / "custody_log.db", signer=signer) as log:
        log.record("article:1", "00" * 32, "ingest")
        bundle = log.export()
    return folder / "custody_log.db", signer, bundle


def _sql(db: Path, *statements: tuple) -> None:
    con = sqlite3.connect(db)
    try:
        for s in statements:
            con.execute(*s)
        con.commit()
    finally:
        con.close()


def _staged_with_log(tmp_path: Path, db: Path, *, sealed: bool = False):
    staged, live = _stage(tmp_path, {CUSTODY_ED: (tmp_path / "source" / "ed.pem").read_bytes()})
    if sealed:
        pytest.importorskip("sqlcipher3")
        staged_key.seal_plaintext(db)
    staged.custody_path = db
    return staged, live


def _refused(staged, live) -> None:
    out = merge.merge_side_files(staged)["keys"]
    assert [e["reason"] for e in out["not_placed"]] == [merge._KEY_PAIR_LONE] and out["restored"] == [], out
    assert out["lone_halves"] == 1 and out["no_post_quantum_half"] == []
    assert "cannot be checked here: key not restored" in out["notes"][0]["note"]
    assert not (live / CUSTODY_ED).exists() and not restored_key_marker(live / CUSTODY_ED).exists()


def test_the_key_is_placed_marked_and_the_marker_is_there_first(tmp_path, monkeypatch):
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
    assert out["no_post_quantum_half"] == [CUSTODY_ED]
    md = render_import_report_markdown({"outcome": "ok", "side_files": {"keys": out}})
    assert "Restored without a post-quantum half, because the backup holds none" in md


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


def test_records_signed_after_the_restore_never_read_as_this_installations(tmp_path, monkeypatch, _pq_library):
    """No false pass later either: the placed key signs here, then post-quantum signing is turned on."""
    from src.api import custody as api

    _db, _signer, _bundle = _log(tmp_path)
    staged, live = _stage(tmp_path, {CUSTODY_ED: (tmp_path / "source" / "ed.pem").read_bytes()})
    merge.merge_side_files(staged)
    for use_pqc in (False, True) if _pq_library else (False,):
        monkeypatch.setattr(api, "load_settings", lambda on=use_pqc: type("S", (), {"pqc_enabled": on, "store_unreadable": False})())
        with CustodyLog(db_path=live / "custody_log.db", signer=HybridSigner(use_pqc=use_pqc)) as log:
            log.record("article:9", "22" * 32, "ingest")
            entries, bundle = log.all_entries(), log.export()
        got = api.verify_bundle(api.VerifyBundleRequest(bundle=bundle, accept_unendorsed_rotation=True))
        assert got["verified"] is True and got["verdict"] == "signatures-valid-signer-not-yours", got
        assert api._chain_signer(entries, "article:9")["signed_by"] == "another-installation"
        assert restored_key_marker(live / CUSTODY_ED).exists()
        assert api._restored_without_pq_half() is not use_pqc


@pytest.mark.parametrize("left", [False, True])
def test_a_marker_left_beside_no_key_is_kept_and_its_record_brought_up_to_date(tmp_path, monkeypatch, left):
    from src.api import custody as api

    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE)}, SOURCE)
    mark_key_as_restored(live / CUSTODY_ED, no_pq_half=left)
    assert merge.merge_side_files(staged)["keys"]["restored"] == [CUSTODY_ED]
    assert api._restored_without_pq_half() is True
    (live / CUSTODY_ED).unlink()
    assert mark_key_as_restored(live / CUSTODY_ED) is None, "still not this call's marker, so never taken back"
    assert restored_key_marker(live / CUSTODY_ED).exists() and api._restored_without_pq_half() is False


def test_a_marker_beside_a_key_is_never_rewritten(tmp_path):
    ed = tmp_path / "live" / CUSTODY_ED
    mark_key_as_restored(ed)
    ed.write_bytes(b"a key")
    before = restored_key_marker(ed).read_bytes()
    assert mark_key_as_restored(ed, no_pq_half=True) is None
    assert restored_key_marker(ed).read_bytes() == before


def test_the_tab_notice_needs_the_restore_to_have_recorded_it(tmp_path):
    """A whole pair restored, then its ML-DSA file lost: the notice would say the backup held none, which is false."""
    from src.api import custody as api

    ed = tmp_path / "live" / CUSTODY_ED
    mark_key_as_restored(ed)
    assert api._restored_without_pq_half() is False
    restored_key_marker(ed).write_text("not json", encoding="utf-8")
    assert api._restored_without_pq_half() is False


@pytest.mark.parametrize("sealed", [False, True])
def test_a_key_that_signed_with_both_halves_is_still_refused(tmp_path, sealed):
    """Even when post-quantum signing was turned off later, so the newest entry carries the Ed25519 half alone."""
    db, signer, _bundle = _log(tmp_path)
    pub = signer.public_identity().ed25519_pub
    first = json.dumps({"algorithm": "hybrid", "ed25519": {"pub": pub}, "ml_dsa": {"variant": "ML-DSA-65", "pub": "bb"}})
    _sql(db, ("UPDATE custody_entries SET signature_json = ? WHERE seq = 1", (first,)))
    with CustodyLog(db_path=db, signer=signer) as log:
        log.record("article:2", "11" * 32, "ingest")
    _refused(*_staged_with_log(tmp_path, db, sealed=sealed))


def test_both_halves_in_the_imported_entries_count_too(tmp_path):
    """The backup's install had itself restored the key, so the entries it signed with both halves are imported ones."""
    db, signer, _bundle = _log(tmp_path)
    pub = signer.public_identity().ed25519_pub
    both = json.dumps({"algorithm": "hybrid", "ed25519": {"pub": pub}, "ml_dsa": {"variant": "ML-DSA-65", "pub": "bb"}})
    _sql(db, ("CREATE TABLE custody_imported_entries AS SELECT * FROM custody_entries",),
         ("UPDATE custody_imported_entries SET signature_json = ?", (both,)))
    _refused(*_staged_with_log(tmp_path, db))


def test_an_older_key_that_signed_with_both_halves_does_not_hold_this_one_back(tmp_path):
    db, _signer, _bundle = _log(tmp_path)
    other = json.dumps({"algorithm": "hybrid", "ed25519": {"pub": "aa" * 32}, "ml_dsa": {"variant": "ML-DSA-65", "pub": "bb"}})
    with CustodyLog(db_path=db, signer=_signer) as log:
        log.record("article:2", "11" * 32, "ingest")
    _sql(db, ("UPDATE custody_entries SET signature_json = ? WHERE seq = 1", (other,)))
    staged, _live = _staged_with_log(tmp_path, db)
    assert merge.merge_side_files(staged)["keys"]["restored"] == [CUSTODY_ED]


@pytest.mark.parametrize("sealed", [False, True])
@pytest.mark.parametrize("change", ["DELETE FROM custody_entries", "DROP TABLE custody_entries"])
def test_an_empty_log_or_none_in_the_file_places_the_key(tmp_path, sealed, change):
    db, _signer, _bundle = _log(tmp_path)
    _sql(db, (change,))
    staged, _live = _staged_with_log(tmp_path, db, sealed=sealed)
    assert merge.merge_side_files(staged)["keys"]["restored"] == [CUSTODY_ED]


@pytest.mark.parametrize("sealed", [False, True])
def test_a_log_that_cannot_be_read_places_no_key_and_the_restore_goes_on(tmp_path, sealed):
    """A sealed log raises sqlcipher3's errors, which share no base class with sqlite3's."""
    db, _signer, _bundle = _log(tmp_path)
    _sql(db, ("ALTER TABLE custody_entries RENAME COLUMN signature_json TO other",))
    _refused(*_staged_with_log(tmp_path, db, sealed=sealed))


def test_a_log_refused_or_no_database_places_no_key(tmp_path):
    db, _signer, _bundle = _log(tmp_path)
    staged, live = _staged_with_log(tmp_path, db)
    staged.custody_path, staged.custody_refused = None, "refused"
    _refused(staged, live)
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not a database" * 100)
    staged.custody_path, staged.custody_refused = junk, None
    _refused(staged, live)


def test_the_other_half_under_another_spelling_is_not_no_other_half(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), "keys/Custody_ml_dsa_65.KEY": b"x"}, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    assert out["restored"] == [] and out["no_post_quantum_half"] == [], out
    assert {e["name"]: e["reason"] for e in out["not_placed"]}[CUSTODY_ED] == merge._KEY_PAIR_LONE
    assert not (live / CUSTODY_ED).exists()


def test_with_no_passphrase_here_the_lone_key_stays_encrypted(tmp_path):
    carried = _wrapped(Ed25519PrivateKey.generate(), SOURCE)
    staged, live = _stage(tmp_path, {CUSTODY_ED: carried}, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    assert [e["name"] for e in out["still_encrypted"]] == [CUSTODY_ED] and out["no_post_quantum_half"] == [CUSTODY_ED], out
    assert (live / CUSTODY_ED).read_bytes() == carried


def test_a_key_here_is_kept_and_gets_no_marker(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE)}, SOURCE)
    (live / "keys").mkdir()
    (live / CUSTODY_ED).write_bytes(b"mine")
    out = merge.merge_side_files(staged)["keys"]
    assert out["kept_local"] == [CUSTODY_ED] and out["restored"] == [] and out["no_post_quantum_half"] == [], out
    assert (live / CUSTODY_ED).read_bytes() == b"mine"
    assert not restored_key_marker(live / CUSTODY_ED).exists()


def test_beside_an_ml_dsa_file_alone_here_nothing_is_placed_and_it_is_said(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {CUSTODY_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE)}, SOURCE)
    (live / "keys").mkdir()
    (live / CUSTODY_ML).write_bytes(b"mine")
    _refused(staged, live)
    assert (live / CUSTODY_ML).read_bytes() == b"mine"


def test_only_the_custody_signer_is_covered(tmp_path, monkeypatch):
    """R1142 names the custody key. The annotation signer's lone half keeps R811's refusal and its note."""
    _hold(monkeypatch, HERE)
    staged, _live = _stage(tmp_path, {ANNOTATIONS_ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE)}, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    assert [e["reason"] for e in out["not_placed"]] == [merge._KEY_PAIR_LONE], out
    assert "Signed by another installation" in out["notes"][0]["note"]


def test_the_words_are_in_every_locale():
    import re

    root = Path(__file__).resolve().parent.parent / "src" / "static"
    js = (root / "app-ai-tools.js").read_text(encoding="utf-8")
    decl = re.search(r"const CUST_NO_PQ_HALF = ([^;]*);", js)
    mark = "".join(re.findall(r'"([^"]*)"', decl.group(1)))
    assert "s.restored_without_pq_half ?" in js and "tf(CUST_NO_PQ_HALF" in js
    files = sorted((root / "locales").glob("*.json"))
    assert len(files) == 12
    for f in files:
        table = json.loads(f.read_text(encoding="utf-8"))
        for text in (merge._CUSTODY_KEY_NONE_HERE, mark):
            assert "{name}" in table[text], f.name
            assert f.name == "en.json" or table[text] != text, f.name
