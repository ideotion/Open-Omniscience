"""Row 1489: every reader that checks a signature over JSON uses the one strict reader, and says so when it refuses a file.

Each case starts from a genuine file, which must pass, and changes one thing in its text.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.analytics import claim_bundle as cb
from src.annotations import bundle as annotations
from src.annotations import store
from src.api import annotations as annotations_api
from src.api import custody as custody_api
from src.api import reporting as reporting_api
from src.backup.folder_backup import MANIFEST_NAME as FOLDER_MANIFEST
from src.backup.folder_backup import (
    folder_manifest_signature_state,
    verify_folder_backup,
    write_folder_backup,
)
from src.backup.manifest_file import read_manifest_json
from src.backup.stream_backup import (
    _BUILDING_KIND,
    BUILDING_NAME,
    _crosscheck_envelope,
    _manifest_signature_state,
    backup_manifest_refusal,
    cleanup_cancelled_build,
    read_stream_backup,
)
from src.backup.volumes import MANIFEST_NAME, RepeatedFieldManifest, load_manifest
from src.custody.log import CustodyAction, CustodyLog, verify_export
from src.custody.signing import HybridSigner
from src.reporting.evidence import build_signed_bundle, load_or_create_signing_key, verify_bundle
from src.utils.unique_json import REPEATED_FIELD, RepeatedFieldError, loads_unique
from tests.test_evidence import _Art
from tests.test_folder_verify import _items
from tests.test_stream_backup import _backup, _make_corpus

ROOT = Path(__file__).resolve().parents[1]
WHY = "gives the same field twice"


def twice(text: str, field: str, other: object) -> str:
    """``text`` (a JSON object) with another value for ``field`` written before its own: so the two differ."""
    assert field in json.loads(text) and text.lstrip().startswith("{")
    out = "{" + json.dumps(field) + ": " + json.dumps(other) + ", " + text.lstrip()[1:]
    assert json.loads(out) == json.loads(text), "the standard reader keeps the last value"
    return out


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OO_KEY_PASSPHRASE", raising=False)
    return tmp_path / "data"


@pytest.fixture()
def client():
    app = FastAPI()
    for r in (reporting_api.router, custody_api.router, annotations_api.router):
        app.include_router(r)
    return TestClient(app, headers={"Content-Type": "application/json"})


@pytest.fixture()
def evidence(tmp_path) -> str:
    key = load_or_create_signing_key(tmp_path / "k.pem")
    return json.dumps(build_signed_bundle([_Art(1, "alpha"), _Art(2, "beta")], key, case_name="Case A"))


@pytest.fixture()
def custody(tmp_path) -> str:
    signer = HybridSigner(ed25519_path=tmp_path / "ed.pem", mldsa_path=tmp_path / "ml.key")
    with CustodyLog(db_path=str(tmp_path / "custody.db"), signer=signer) as log:
        log.record("article:1", "a" * 64, CustodyAction.INGEST, actor="pipeline")
        log.record("article:1", "a" * 64, CustodyAction.EXPORT, actor="alice")
        return json.dumps(log.export())


# --------------------------------------------------------------------------- #
# the reader
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("text", [
    '{"a": 1, "a": 1}',
    '{"a": {"b": [1, {"c": 1, "c": 2}]}}',
    '[{"x": null, "y": 2, "x": null}]',
    '{"a": 1, "\\u0061": 2}',  # the same field, spelled with an escape
])
def test_a_field_given_twice_is_refused_at_any_depth(text):
    json.loads(text)
    with pytest.raises(RepeatedFieldError, match=WHY):
        loads_unique(text)


@pytest.mark.parametrize("text", ['{"a": 1, "A": 2, "a ": 3}', '[{"a": 1}, {"a": 1}]', '{"a": {"a": {"a": 1}}}', "[]", "3", "{}"])
def test_every_other_document_reads_as_before(text):
    assert loads_unique(text) == json.loads(text) == loads_unique(text.encode())


def test_what_is_not_json_is_still_said_as_that():
    with pytest.raises(json.JSONDecodeError):
        loads_unique('{"a": 1,')


@pytest.mark.parametrize("url", ["/api/reports/evidence/verify", "/api/custody/verify", "/api/annotations/import"])
@pytest.mark.parametrize(("body", "kind"), [
    (b"", "application/json"), (b"hello", "text/plain"), (b"a=1&a=2", "application/x-www-form-urlencoded"),
    (b'{"bundle": ', "application/json"), (b"[" * 200_000, "text/plain"), (b"9" * 5000, "text/plain"),
])
def test_a_body_that_is_no_json_object_keeps_its_own_answer(client, url, body, kind):
    assert client.post(url, content=body, headers={"Content-Type": kind}).status_code == 422


# --------------------------------------------------------------------------- #
# the parts of a file its signature does not cover: one field in two letter cases
# --------------------------------------------------------------------------- #


def test_a_field_in_two_letter_cases_is_refused_where_nothing_signs_it(evidence, custody, tmp_path):
    ev, log = json.loads(evidence), json.loads(custody)
    assert verify_bundle({**ev, "Manifest": {"case_name": "Another"}}) == (False, REPEATED_FIELD)
    assert verify_bundle(ev)[0] and verify_export(log) == (True, [])
    assert verify_export({**log, "Entries": []}) == (False, [REPEATED_FIELD])
    first = {**log["entries"][0], "Action": "another"}
    assert verify_export({**log, "entries": [first, *log["entries"][1:]]}) == (False, [REPEATED_FIELD])
    assert verify_export({**log, "signer": {**log["signer"], "Ed25519_Pub": "0" * 64}}) == (False, [REPEATED_FIELD])
    assert verify_export({**log, "head_signature": {**log["head_signature"], "Ed25519": {}}}) == (False, [REPEATED_FIELD])
    for where in ("ed25519", None):  # inside an entry's own signature, which the shared check of a signature refuses
        sig = json.loads(json.dumps(log["entries"][0]["signature"]))
        (sig[where] if where else sig)["Pub" if where else "Algorithm"] = "another"
        ok, issues = verify_export({**log, "entries": [{**log["entries"][0], "signature": sig}, *log["entries"][1:]]})
        assert not ok and issues == [f"signature invalid at seq 1: {REPEATED_FIELD}"]
    signed = annotations.build_signed_bundle("Alice", [annotations.Annotation(target="a.test", kind="note", value="v")],
                                             annotations.annotation_signer())
    assert annotations.verify_bundle(signed)[0]
    assert annotations.verify_bundle({**signed, "MANIFEST": {}}) == (False, REPEATED_FIELD, {})
    trail = _trail(tmp_path, lambda m, s: (m, json.dumps({**json.loads(s), "Identity": {}})))
    assert cb.verify_trail_bundle(trail)["problems"] == [{"code": "repeated_field", "member": cb.SIGNATURE}]


def test_two_letter_cases_in_signed_or_free_content_are_two_fields(tmp_path):
    signer = HybridSigner(ed25519_path=tmp_path / "e.pem", mldsa_path=tmp_path / "m.key")
    with CustodyLog(db_path=str(tmp_path / "c.db"), signer=signer) as log:
        log.record("article:1", "a" * 64, CustodyAction.INGEST, actor="pipeline", metadata={"id": 1, "ID": 2})
        assert log.verify() == (True, []) and verify_export(log.export()) == (True, [])


# --------------------------------------------------------------------------- #
# signed evidence
# --------------------------------------------------------------------------- #


def _run(script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(ROOT / "scripts" / script), *args], capture_output=True, text=True,
                          encoding="utf-8", check=False)


def _said(out: str) -> str:
    return re.sub(r"\s+", " ", out)


def test_the_evidence_checks_refuse_it_and_pass_the_genuine_file(evidence, client, tmp_path):
    other = {**json.loads(evidence)["manifest"], "case_name": "Another case"}
    bad = twice(evidence, "manifest", other)
    assert verify_bundle(json.loads(bad))[0], "the standard reader keeps the last value"

    good_r = client.post("/api/reports/evidence/verify", content='{"bundle":' + evidence + "}")
    assert good_r.status_code == 200 and good_r.json()["verified"] is True, good_r.text
    r = client.post("/api/reports/evidence/verify", content='{"bundle":' + bad + ',"trusted_public_key":null}')
    assert r.status_code == 200 and r.json() == {"verified": False, "reason": REPEATED_FIELD}

    f = tmp_path / "bundle.json"
    f.write_text(evidence, encoding="utf-8")
    assert _run("verify_evidence.py", str(f)).returncode == 0
    f.write_text(bad, encoding="utf-8")
    p = _run("verify_evidence.py", str(f))
    assert p.returncode == 1 and WHY in _said(p.stdout) and "NOT VERIFIED" in p.stdout, p.stdout + p.stderr


def test_a_field_repeated_deep_inside_an_item_is_refused_too(evidence, client):
    title = json.loads(evidence)["manifest"]["items"][0]["title"]
    bad = evidence.replace('"title": ' + json.dumps(title), '"title": "Another title", "title": ' + json.dumps(title), 1)
    assert bad != evidence and verify_bundle(json.loads(bad))[0]
    assert client.post("/api/reports/evidence/verify", content='{"bundle":' + bad + "}").json()["reason"] == REPEATED_FIELD


# --------------------------------------------------------------------------- #
# custody log export
# --------------------------------------------------------------------------- #


def test_the_custody_checks_refuse_it_and_pass_the_genuine_file(custody, client, tmp_path):
    bad = twice(custody, "entries", [])
    assert verify_export(json.loads(bad)) == (True, [])

    good_r = client.post("/api/custody/verify", content='{"bundle":' + custody + "}").json()
    assert good_r["verified"] is True
    r = client.post("/api/custody/verify", content='{"bundle":' + bad + "}")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["verified"] is False and out["issues"] == [REPEATED_FIELD]
    assert set(out) == set(good_r), "the answer keeps its shape"
    assert out["signed_by"] == [], "it names no signer for a file it did not judge"

    f = tmp_path / "log.json"
    f.write_text(custody, encoding="utf-8")
    assert _run("verify_custody.py", str(f)).returncode == 0
    f.write_text(bad, encoding="utf-8")
    p = _run("verify_custody.py", str(f))
    assert p.returncode == 1 and WHY in _said(p.stdout) and "cut mid-record" not in p.stdout, p.stdout + p.stderr


def test_a_restored_custody_row_that_repeats_a_field_makes_its_chain_unverified(tmp_path):
    from src.backup.merge import _verify_chain_rows

    signer = HybridSigner(ed25519_path=tmp_path / "ed2.pem", mldsa_path=tmp_path / "ml2.key")
    with CustodyLog(db_path=str(tmp_path / "c.db"), signer=signer) as log:
        for i in range(4):
            log.record(f"article:{i}", "a" * 64, CustodyAction.INGEST, actor="pipeline", metadata={"note": "first"})
    con = sqlite3.connect(tmp_path / "c.db")
    try:
        rows = con.execute("SELECT * FROM custody_entries ORDER BY seq").fetchall()
    finally:
        con.close()
    assert _verify_chain_rows(rows) == (True, [], 4)
    for i in (1, 2):
        r = list(rows[i])
        r[5], r[8] = twice(r[5], "note", "another"), twice(r[8], "algorithm", "none")  # two documents of one row
        rows[i] = tuple(r)
    ok, issues, n = _verify_chain_rows(rows)
    assert (ok, n) == (False, 4) and issues == [f"entry {i}: {REPEATED_FIELD}" for i in (2, 3)]
    con = sqlite3.connect(tmp_path / "c.db")
    try:  # this installation's own log is judged the same way as the copy of it in a backup
        con.execute("UPDATE custody_entries SET metadata_json = ? WHERE seq = 2", (rows[1][5],))
        con.commit()
    finally:
        con.close()
    with CustodyLog(db_path=str(tmp_path / "c.db"), signer=signer) as log:
        assert log.verify() == (False, [f"entry 2: {REPEATED_FIELD}"])
        assert "repeated" not in json.dumps(log.export()["entries"])


# --------------------------------------------------------------------------- #
# annotation bundle
# --------------------------------------------------------------------------- #


def test_an_annotation_bundle_is_refused_and_nothing_is_stored(client, data_dir):
    text = json.dumps(annotations.build_signed_bundle(
        "Alice", [annotations.Annotation(target="a.test", kind="leaning", value="left")], annotations.annotation_signer()))
    bad = twice(text, "manifest", {"author_name": "Bob", "annotations": []})
    assert annotations.verify_bundle(json.loads(bad))[0]

    r = client.post("/api/annotations/import", content='{"bundle":' + bad + "}")
    assert r.status_code == 400 and WHY in r.json()["detail"], r.text
    assert store.list_authors() == []
    assert client.post("/api/annotations/import", content='{"bundle":' + text + "}").status_code == 200
    assert len(store.list_authors()) == 1


# --------------------------------------------------------------------------- #
# claim trail bundle
# --------------------------------------------------------------------------- #


def _trail(tmp_path, change=lambda manifest, sig: (manifest, sig)) -> bytes:
    signer = HybridSigner(tmp_path / "t" / "ed.pem", tmp_path / "t" / "ml.key", use_pqc=False)
    body = b'{"id": 1}'
    digest = hashlib.sha256(body).hexdigest()
    manifest = {"schema": cb.SCHEMA, "claim": "The one signed", "members": [{"name": "articles/1.json", "sha256": digest}],
                "merkle_root": cb._merkle([digest])}
    sig = {"identity": signer.public_identity().to_dict(), "signature": signer.sign(cb._canonical(manifest))}
    m, s = change(json.dumps(manifest), json.dumps(sig))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(cb.MANIFEST, m)
        zf.writestr(cb.SIGNATURE, s)
        zf.writestr("articles/1.json", body)
    return buf.getvalue()


@pytest.mark.parametrize(("member", "change"), [
    (cb.MANIFEST, lambda m, s: (twice(m, "claim", "Another claim"), s)),
    (cb.SIGNATURE, lambda m, s: (m, twice(s, "identity", {"ed25519_pub": "0" * 64}))),
])
def test_a_claim_trail_bundle_is_refused_naming_which_file(tmp_path, monkeypatch, member, change):
    assert cb.verify_trail_bundle(_trail(tmp_path))["verified"] is True
    bad = _trail(tmp_path, change)
    res = cb.verify_trail_bundle(bad)
    assert res["verified"] is False and res["problems"] == [{"code": "repeated_field", "member": member}]
    assert res["issues"] == [f"{member}: {REPEATED_FIELD}"]

    f = tmp_path / "trail.zip"
    f.write_bytes(bad)
    p = _run("verify_claim_trail.py", str(f))
    assert p.returncode == 1 and WHY in _said(p.stdout), p.stdout + p.stderr
    monkeypatch.setattr(cb, "loads_unique", json.loads)
    assert cb.verify_trail_bundle(bad)["verified"] is True, "only the stricter reading refuses it"


# --------------------------------------------------------------------------- #
# backups
# --------------------------------------------------------------------------- #


@pytest.fixture()
def volume_set(tmp_path) -> Path:
    corpus = tmp_path / "corpus.db"
    _make_corpus(corpus)
    dest = tmp_path / "dest"
    _backup(tmp_path, dest, corpus)
    return dest


def _repeat_in(path: Path, field: str, other: object) -> None:
    path.write_text(twice(path.read_text(encoding="utf-8"), field, other), encoding="utf-8")


def test_a_volume_backup_is_refused_before_anything_is_read(volume_set, tmp_path):
    assert backup_manifest_refusal(volume_set) is None
    _repeat_in(volume_set / MANIFEST_NAME, "volumes", [])
    assert _manifest_signature_state(json.loads((volume_set / MANIFEST_NAME).read_text(encoding="utf-8"))) == "verified"
    with pytest.raises(RepeatedFieldManifest, match=WHY):
        load_manifest(volume_set)
    with pytest.raises(RepeatedFieldManifest, match=WHY):
        read_stream_backup(volume_set, "pw", staging_root=tmp_path / "st")
    # the import queue names it before a run starts, so it never takes the other backups down with it
    assert WHY in (backup_manifest_refusal(volume_set) or "")


def _second_case_in_signature(path: Path) -> None:
    m = json.loads(path.read_text(encoding="utf-8"))
    m["signature"]["Public_Key"] = "0" * 64
    path.write_text(json.dumps(m), encoding="utf-8")


@pytest.mark.parametrize("change", [lambda p: _repeat_in(p, "volumes", []), _second_case_in_signature])
def test_cancelling_a_build_beside_it_removes_no_volume(volume_set, change):
    """The clean-up after a cancelled build removes only that build's own log when the set beside it is refused."""
    before = sorted(p.name for p in volume_set.iterdir())
    change(volume_set / MANIFEST_NAME)
    with pytest.raises(RepeatedFieldManifest, match=WHY):
        load_manifest(volume_set)
    assert WHY in (backup_manifest_refusal(volume_set) or ""), "said before an import starts, not inside it"
    (volume_set / BUILDING_NAME).write_text(json.dumps({"kind": _BUILDING_KIND, "written_tokens": []}), encoding="utf-8")
    assert cleanup_cancelled_build(volume_set) == 0
    assert sorted(p.name for p in volume_set.iterdir()) == before


def test_the_envelope_inside_a_backup_is_refused(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from src.reporting.evidence import canonical_bytes

    key = Ed25519PrivateKey.generate()
    manifest = {"members": [{"name": "corpus.db", "sha256": "0" * 64}]}
    text = json.dumps({"manifest": manifest, "signature": key.sign(canonical_bytes(manifest)).hex(),
                       "public_key": key.public_key().public_bytes_raw().hex()})
    index = {"members": [{"name": "corpus.db", "plaintext_sha256": "0" * 64}]}
    assert _crosscheck_envelope(text.encode(), index) == {"envelope_signature": "verified", "envelope_mismatches": []}
    bad = _crosscheck_envelope(twice(text, "manifest", {}).encode(), index)
    assert bad == {"envelope_signature": "bad-signature", "envelope_mismatches": [REPEATED_FIELD]}
    assert _crosscheck_envelope(json.dumps({**json.loads(text), "Manifest": {}}).encode(), index) == bad


def test_the_staged_manifest_a_restore_reads_is_refused_with_the_reason(tmp_path):
    from src.backup.artifact import ArtifactError, _read_staged_manifest

    f = tmp_path / "manifest.json"
    f.write_text('{"manifest": {"a": 1}}', encoding="utf-8")
    assert _read_staged_manifest(tmp_path) == {"manifest": {"a": 1}}
    _repeat_in(f, "manifest", {})
    with pytest.raises(ArtifactError, match=WHY):
        _read_staged_manifest(tmp_path)
    f.write_text('{"manifest": {"a": 1}, "Manifest": {}}', encoding="utf-8")
    with pytest.raises(ArtifactError, match=WHY):
        _read_staged_manifest(tmp_path)


def test_a_manifest_signature_with_a_field_in_two_letter_cases_is_not_a_good_one(tmp_path):
    write_folder_backup(tmp_path / "folder", _items(tmp_path / "src"))
    m = json.loads((tmp_path / "folder" / FOLDER_MANIFEST).read_text(encoding="utf-8"))
    assert folder_manifest_signature_state(m) == _manifest_signature_state(m) == "verified"
    m["signature"]["Public_Key"] = "0" * 64
    assert folder_manifest_signature_state(m) == _manifest_signature_state(m) == "bad-signature"


def test_a_folder_backup_check_fails_and_says_why(tmp_path):
    dest = tmp_path / "folder"
    write_folder_backup(dest, _items(tmp_path / "src"))
    assert verify_folder_backup(dest)["ok"] is True
    f = dest / FOLDER_MANIFEST
    _repeat_in(f, "categories", {})
    assert folder_manifest_signature_state(json.loads(f.read_text(encoding="utf-8"))) == "verified"
    rep = verify_folder_backup(dest)
    assert rep["ok"] is False and WHY in rep["reason"]
    assert read_manifest_json(f) is None, "a scan reads it as no manifest"
    write_folder_backup(tmp_path / "other", _items(tmp_path / "src2"))
    _second_case_in_signature(tmp_path / "other" / FOLDER_MANIFEST)
    rep = verify_folder_backup(tmp_path / "other")
    assert rep["ok"] is False and WHY in rep["reason"]


@pytest.mark.parametrize("change", [lambda p: _repeat_in(p, "categories", {}), _second_case_in_signature])
def test_a_folder_backup_is_refused_before_anything_is_placed(tmp_path, change):
    from src.backup.folder_backup import folder_manifest_refusal, restore_folder_backup
    from src.backup.import_queue import ImportQueueManager

    dest = tmp_path / "folder"
    items = _items(tmp_path / "src")
    write_folder_backup(dest, items)
    targets = {it.category: tmp_path / "live" / it.category for it in items}
    asked = [{"kind": "blobs", "path": str(dest), "label": "Drive"}]
    assert folder_manifest_refusal(dest) is None and folder_manifest_refusal(tmp_path / "nothing") is None
    ImportQueueManager._refuse_unreadable_backup_manifests(asked)
    change(dest / FOLDER_MANIFEST)
    text = (dest / FOLDER_MANIFEST).read_bytes()
    with pytest.raises(ValueError, match=WHY):  # nor is another backup written into it
        write_folder_backup(dest, items)
    assert (dest / FOLDER_MANIFEST).read_bytes() == text
    with pytest.raises(ValueError, match=WHY):
        restore_folder_backup(dest, targets=targets)
    assert not [p for p in (tmp_path / "live").rglob("*") if p.is_file()]
    with pytest.raises(ValueError, match="Drive.*" + WHY + ".*Nothing was started"):
        ImportQueueManager._refuse_unreadable_backup_manifests(asked)


# --------------------------------------------------------------------------- #
# the page, and the next verifier
# --------------------------------------------------------------------------- #


def test_the_page_sends_the_file_as_it_is_and_words_the_reason():
    p = subprocess.run(["node", str(ROOT / "tests" / "signed_file_body_node_test.js")], capture_output=True, text=True,
                       encoding="utf-8", check=False)
    assert p.returncode == 0, p.stdout + p.stderr


def test_every_offline_verifier_of_a_signature_reads_with_the_strict_reader():
    """A new ``scripts/verify_*.py`` that checks a signature reads the file with the same reader."""
    checked = 0
    for f in sorted((ROOT / "scripts").glob("verify_*.py")):
        src = f.read_text(encoding="utf-8")
        if re.search(r"signature|signer", src) and "from src." in src:
            checked += 1
            assert not re.search(r"\bjson\.loads?\(", src), f"{f.name}: use src.utils.unique_json.loads_unique"
    assert checked >= 3
