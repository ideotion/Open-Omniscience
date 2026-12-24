"""An annotation key a restore placed: placed alone when it is whole, marked, and never signing before the person's choice.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1307 (R1144, R1148): an annotation key made without the post-quantum library is its installation's whole identity, so a
restore places it, marker first; one the backup shows with a second half has lost it, and is refused. Row 1343: before the
first export a restored key signs, the person chooses to sign with it or to make a new key; the choice is in the custody log.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.annotations import restored_key, store
from src.annotations.bundle import verify_bundle
from src.api import annotations as api
from src.backup import merge
from src.backup.import_reports import render_import_report_markdown
from src.custody import keyfile, signing
from src.custody.log import CustodyLog
from src.custody.signing import HybridSigner
from src.reporting import evidence
from src.reporting.evidence import mark_key_as_restored, restored_key_marker
from tests.js_source_helper import function_source
from tests.test_restore_key_rewrap import (
    HERE,
    SOURCE,
    _FakeMldsa,
    _hold,
    _nothing_held_unless_a_test_holds_one,  # noqa: F401 - autouse here too: its own data folder, no passphrase held
    _pub,
    _stage,
    _wrapped,
)

ED = "keys/annotations_ed25519.pem"
ML = "keys/annotations_ml_dsa_65.key"
MARKER = ED + evidence.RESTORED_KEY_MARKER_SUFFIX
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True, params=["library absent", "library here"])
def _pq_library(request, monkeypatch):
    here = request.param == "library here"
    if here:
        monkeypatch.setattr(signing, "_mldsa", _FakeMldsa)
    monkeypatch.setattr(signing, "PQC_AVAILABLE", here)
    return here


@pytest.fixture
def client(tmp_path):
    (tmp_path / "live").mkdir(exist_ok=True)
    app = FastAPI()
    app.include_router(api.router)
    return TestClient(app)


def _record(key: Ed25519PrivateKey, **identity) -> bytes:
    pub = _pub(key).hex()
    return json.dumps({"author_id": pub, "author_name": "a", "identity": {"ed25519_pub": pub, **identity}, "annotations": []}).encode()


def _with_annotations(staged, tmp_path: Path, files: dict[str, bytes]):
    """The staged backup with annotation files in it too (``_stage`` makes key members only)."""
    for name, data in files.items():
        p = staged.staging_dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        staged.members.append({"name": name, "role": "annotations"})
    return staged


def _placed(tmp_path: Path, monkeypatch) -> tuple[Path, Ed25519PrivateKey]:
    """A live installation whose annotation key a restore just placed alone."""
    _hold(monkeypatch, HERE)
    key = Ed25519PrivateKey.generate()
    staged, live = _stage(tmp_path, {ED: _wrapped(key, SOURCE)}, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    assert out["restored"] == [ED] and out["no_post_quantum_half"] == [ED] and "notes" not in out, out
    return live, key


def _choices(live: Path) -> list[dict]:
    if not (live / "custody_log.db").exists():
        return []
    with CustodyLog(create=False) as log:
        assert log.verify()[0] is True
        return [e.metadata for e in log.entries_for(restored_key.CHOICE_ITEM)]


# -- row 1307: placing the key ---------------------------------------------------------------------------------------- #
def test_the_key_is_placed_alone_after_its_marker(tmp_path, monkeypatch):
    seen, real = [], merge._place_key_file
    marker = tmp_path / "live" / MARKER

    def place(local, data):
        seen.append((local.name, marker.exists()))
        return real(local, data)

    monkeypatch.setattr(merge, "_place_key_file", place)
    live, _key = _placed(tmp_path, monkeypatch)
    assert seen == [("annotations_ed25519.pem", True)]
    assert not (live / ML).exists()
    state = restored_key.status()
    assert state["restored"] is True and state["ask"] is True and state["no_post_quantum_half"] is True


@pytest.mark.parametrize("what", ["record", "record without identity", "unreadable record", "marker", "unreadable marker"])
def test_a_key_the_backup_shows_with_a_second_half_is_refused(tmp_path, monkeypatch, what):
    _hold(monkeypatch, HERE)
    key = Ed25519PrivateKey.generate()
    pub = _pub(key).hex()
    keys = {ED: _wrapped(key, SOURCE)}
    if what == "marker":
        keys[MARKER] = b'{"placed_by": "a restore"}'
    if what == "unreadable marker":
        keys[MARKER] = b"not json"
    staged, live = _stage(tmp_path, keys, SOURCE)
    record = {
        "record": _record(key, ml_dsa_variant="ml_dsa_65", ml_dsa_pub="bb"),
        "record without identity": json.dumps({"author_id": pub}).encode(),
        "unreadable record": b"{",
    }.get(what)
    if record is not None:
        _with_annotations(staged, tmp_path, {f"annotations/imported/{pub[:32]}.json": record})
    out = merge.merge_side_files(staged)["keys"]
    assert out["restored"] == [] and out["no_post_quantum_half"] == [] and out["lone_halves"] == 1, out
    assert {e["name"]: e["reason"] for e in out["not_placed"]}[ED] == merge._KEY_PAIR_LONE
    assert "cannot be checked here: key not restored" in out["notes"][0]["note"]
    assert not (live / ED).exists() and not (live / MARKER).exists()


def test_what_says_nothing_of_a_second_half_does_not_hold_the_key_back(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    key, other = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    staged, live = _stage(tmp_path, {ED: _wrapped(key, SOURCE), MARKER: b'{"no_post_quantum_half": true}'}, SOURCE)
    _with_annotations(staged, tmp_path, {
        f"annotations/imported/{_pub(other).hex()[:32]}.json": _record(other, ml_dsa_variant="ml_dsa_65", ml_dsa_pub="bb"),
        f"annotations/imported/{_pub(key).hex()[:32]}.json": _record(key, ml_dsa_variant=None, ml_dsa_pub=None),
    })
    out = merge.merge_side_files(staged)["keys"]
    assert out["restored"] == [ED], out
    assert (live / ED).exists() and (live / MARKER).exists()


def test_the_other_half_under_another_spelling_is_a_lost_half(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    staged, live = _stage(tmp_path, {ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE), "keys/Annotations_ml_dsa_65.KEY": b"x"}, SOURCE)
    assert merge.merge_side_files(staged)["keys"]["restored"] == []
    assert not (live / ED).exists()


# -- row 1343: the choice --------------------------------------------------------------------------------------------- #
def test_nothing_is_signed_before_the_choice(tmp_path, monkeypatch, client):
    live, key = _placed(tmp_path, monkeypatch)
    before = sorted(p.name for p in (live / "keys").iterdir())
    got = client.post("/api/annotations/export")
    assert got.status_code == 409 and got.json()["detail"] == restored_key.CHOICE_NEEDED
    state = client.get("/api/annotations/signing-key").json()
    assert state["restored"] is True and state["ask"] is True and state["key"] == _pub(key).hex()
    assert sorted(p.name for p in (live / "keys").iterdir()) == before, "asking makes no key and no half of one"
    assert _choices(live) == []


def test_a_key_made_here_is_never_asked_about(client):
    assert client.get("/api/annotations/signing-key").json() == {"restored": False, "ask": False}
    assert client.post("/api/annotations/export").status_code == 200
    assert client.get("/api/annotations/signing-key").json() == {"restored": False, "ask": False}


def test_signing_with_the_restored_key(tmp_path, monkeypatch, client, _pq_library):
    live, key = _placed(tmp_path, monkeypatch)
    pub = _pub(key).hex()
    got = client.post("/api/annotations/signing-key", json={"choice": "use", "key": pub})
    assert got.status_code == 200 and got.json()["ask"] is False and got.json()["restored"] is True, got.text
    bundle = client.post("/api/annotations/export").json()
    ok, _why, identity = verify_bundle(bundle)
    assert ok and identity["ed25519_pub"] == pub
    assert restored_key_marker(live / ED).exists(), "the key still came from a backup"
    assert client.get("/api/annotations/signing-key").json()["no_post_quantum_half"] is not _pq_library
    (entry,) = _choices(live)
    assert entry["choice"] == "sign-with-the-restored-key" and entry["restored_ed25519_pub"] == pub
    assert "new_ed25519_pub" not in entry


def test_the_choice_is_for_that_key_alone(tmp_path, monkeypatch, client):
    live, key = _placed(tmp_path, monkeypatch)
    client.post("/api/annotations/signing-key", json={"choice": "use", "key": _pub(key).hex()})
    (live / ED).write_bytes(_wrapped(Ed25519PrivateKey.generate(), HERE))
    assert client.get("/api/annotations/signing-key").json()["ask"] is True
    assert client.post("/api/annotations/export").status_code == 409


def test_a_new_key(tmp_path, monkeypatch, client, _pq_library):
    """A whole pair was restored: both halves are replaced, both public halves are kept in the custody log."""
    _hold(monkeypatch, HERE)
    live = tmp_path / "live"
    if _pq_library:
        old = HybridSigner(live / ED, live / ML)
    else:
        old = HybridSigner(live / ED, live / ML, use_pqc=False)
        (live / ML).write_bytes(signing._wrap(b"P" * 1952 + b"S" * 4032, HERE.encode()))
    was = old.public_identity()
    mark_key_as_restored(live / ED)
    from src.annotations.bundle import Annotation, build_signed_bundle

    earlier = build_signed_bundle("me", [Annotation("s.example", "note", "v")], old)
    got = client.post("/api/annotations/signing-key", json={"choice": "new", "key": was.ed25519_pub})
    assert got.status_code == 200 and got.json() == {"restored": False, "ask": False}, got.text
    assert not (live / MARKER).exists() and not (live / ML).exists()
    ok, _why, identity = verify_bundle(client.post("/api/annotations/export").json())
    assert ok and identity["ed25519_pub"] != was.ed25519_pub
    assert bool(identity["ml_dsa_pub"]) is _pq_library
    assert verify_bundle(earlier)[0] is True, "what the restored key signed still verifies"
    (entry,) = _choices(live)
    assert entry["restored_ed25519_pub"] == was.ed25519_pub and entry["new_ed25519_pub"] == identity["ed25519_pub"]
    assert entry["restored_ml_dsa_pub"] == (was.ml_dsa_pub if _pq_library else (b"P" * 1952).hex())


@pytest.mark.parametrize("choice", ["use", "new"])
def test_a_choice_the_custody_log_cannot_hold_changes_nothing(tmp_path, monkeypatch, client, choice):
    live, key = _placed(tmp_path, monkeypatch)
    before = {p.name: p.read_bytes() for p in (live / "keys").iterdir()}

    def refuse(self, *a, **k):
        raise OSError(28, "no space")

    monkeypatch.setattr(CustodyLog, "record", refuse)
    got = client.post("/api/annotations/signing-key", json={"choice": choice, "key": _pub(key).hex()})
    assert got.status_code == 409 and got.json()["detail"] == restored_key.NOT_RECORDED
    after = {p.name: p.read_bytes() for p in (live / "keys").iterdir()}
    assert {n: b for n, b in after.items() if n.startswith("annotations")} == {n: b for n, b in before.items() if n.startswith("annotations")}
    assert client.post("/api/annotations/export").status_code == 409


def test_a_stop_that_refuses_the_custody_entry_is_named(tmp_path, monkeypatch, client):
    from src.custody.timestamp import ENTRY_REFUSED_OFFLINE, TimestampRefusedOffline

    live, key = _placed(tmp_path, monkeypatch)

    def refuse(self, *a, **k):
        raise TimestampRefusedOffline(ENTRY_REFUSED_OFFLINE)

    monkeypatch.setattr(CustodyLog, "record", refuse)
    got = client.post("/api/annotations/signing-key", json={"choice": "use", "key": _pub(key).hex()})
    assert got.status_code == 503 and got.json()["detail"] == restored_key.REFUSED_OFFLINE
    assert _choices(live) == [] and client.get("/api/annotations/signing-key").json()["ask"] is True


def test_a_new_key_that_cannot_be_written_leaves_the_pair_whole(tmp_path, monkeypatch, client, _pq_library):
    _hold(monkeypatch, HERE)
    live = tmp_path / "live"
    pub = HybridSigner(live / ED, live / ML).public_identity().ed25519_pub
    if not _pq_library:
        (live / ML).write_bytes(signing._wrap(b"P" * 5984, HERE.encode()))
    mark_key_as_restored(live / ED)
    before = {n: (live / n).read_bytes() for n in (ED, ML)}
    real = keyfile.replace_in_place
    monkeypatch.setattr(keyfile, "replace_in_place", lambda path, *a, **k: path.name != "annotations_ed25519.pem" and real(path, *a, **k))
    got = client.post("/api/annotations/signing-key", json={"choice": "new", "key": pub})
    assert got.status_code == 409 and got.json()["detail"] == restored_key.NOT_SAVED
    assert {n: (live / n).read_bytes() for n in before} == before
    assert client.get("/api/annotations/signing-key").json()["ask"] is True
    kinds = [e["kind"] for e in _choices(live)]
    assert kinds == ["annotation-signing-key-choice", "annotation-signing-key-choice-not-applied"], "the log says it was not done"


def _whole_pair(live: Path, monkeypatch, pq: bool) -> str:
    """A restored pair with an ML-DSA file (made by hand where the library is absent); returns its Ed25519 public key."""
    _hold(monkeypatch, HERE)
    pub = HybridSigner(live / ED, live / ML).public_identity().ed25519_pub
    if not pq:
        (live / ML).write_bytes(signing._wrap(b"P" * 5984, HERE.encode()))
    mark_key_as_restored(live / ED)
    return pub


class _Cut(BaseException):
    """The process ends here."""


def test_a_new_key_cut_short_before_the_replacement_loses_nothing(tmp_path, monkeypatch, client, _pq_library):
    live = tmp_path / "live"
    pub = _whole_pair(live, monkeypatch, _pq_library)
    before = {n: (live / n).read_bytes() for n in (ED, ML)}
    real = keyfile.replace_in_place

    def cut(path, *a, **k):
        if path.name == "annotations_ed25519.pem":
            raise _Cut
        return real(path, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(keyfile, "replace_in_place", cut)
        with pytest.raises(_Cut):
            restored_key.choose("new", pub)
    assert {n: (live / n).read_bytes() for n in before} == before
    state = restored_key.status()
    assert state["ask"] is True and state["key"] == pub


def test_a_new_key_cut_short_after_the_replacement_is_finished_before_anything_signs(tmp_path, monkeypatch, client, _pq_library):
    live = tmp_path / "live"
    pub = _whole_pair(live, monkeypatch, _pq_library)
    old_ml = (live / ML).read_bytes()

    def cut(*a):
        raise _Cut

    with monkeypatch.context() as m:
        real = restored_key._finish_new
        m.setattr(restored_key, "_finish_new", lambda ed, ml: cut() if evidence.restored_marker_body(ed).get("replaced_by") else real(ed, ml))
        with pytest.raises(_Cut):
            restored_key.choose("new", pub)
    assert (live / ML).read_bytes() == old_ml and (live / MARKER).exists(), "cut short with the old half still there"
    bundle = client.post("/api/annotations/export").json()
    ok, _why, identity = verify_bundle(bundle)
    assert ok and identity["ed25519_pub"] == _choices(live)[0]["new_ed25519_pub"] != pub
    assert not (live / MARKER).exists() and (not (live / ML).exists() or (live / ML).read_bytes() != old_ml)


def test_a_new_key_that_cannot_be_finished_yet_signs_nothing(tmp_path, monkeypatch, client, _pq_library):
    from tests.os_scope import scope_os

    live = tmp_path / "live"
    pub = _whole_pair(live, monkeypatch, _pq_library)

    def held_open(path, *a, **k):
        raise PermissionError("in use")

    with monkeypatch.context() as m:
        scope_os(m, restored_key, unlink=held_open)
        got = client.post("/api/annotations/signing-key", json={"choice": "new", "key": pub})
        assert got.status_code == 200 and got.json()["restored"] is False
        got = client.post("/api/annotations/export")
        assert got.status_code == 409 and got.json()["detail"] == restored_key.NOT_FINISHED
        assert (live / ML).exists()
    assert client.post("/api/annotations/export").status_code == 200


def test_an_export_that_opened_the_old_key_does_not_sign_once_a_new_one_is_made(tmp_path, monkeypatch, client):
    live, key = _placed(tmp_path, monkeypatch)
    pub = _pub(key).hex()
    restored_key.choose("use", pub)
    opened = store.annotation_signer

    def opened_then_replaced():
        signer = opened()
        restored_key.choose("new", pub)
        return signer

    with monkeypatch.context() as m:
        m.setattr(store, "annotation_signer", opened_then_replaced)
        got = client.post("/api/annotations/export")
    assert got.status_code == 409 and got.json()["detail"] == restored_key.KEY_CHANGED
    assert client.post("/api/annotations/export").json()["identity"]["ed25519_pub"] != pub


def test_a_new_key_waits_for_an_export_under_way(tmp_path, monkeypatch, client):
    """No export opens a pair that is half one key and half the other."""
    import threading

    live, key = _placed(tmp_path, monkeypatch)
    pub = _pub(key).hex()
    restored_key.choose("use", pub)
    assert client.post("/api/annotations/export").status_code == 200  # its second half, where the library is, is made here
    opened, seen = store.annotation_signer, []
    other = threading.Thread(target=restored_key.choose, args=("new", pub))

    def answered_meanwhile():
        other.start()
        other.join(1.0)
        seen.append((other.is_alive(), restored_key._open(live / ED)[0]))
        return opened()

    with monkeypatch.context() as m:
        m.setattr(store, "annotation_signer", answered_meanwhile)
        got = client.post("/api/annotations/export")
    other.join(60)
    assert seen == [(True, pub)] and got.json()["identity"]["ed25519_pub"] == pub
    assert not other.is_alive() and client.post("/api/annotations/export").json()["identity"]["ed25519_pub"] != pub


def test_an_export_opening_its_key_does_not_hold_the_key_files(tmp_path, monkeypatch, client):
    """The emergency erase takes the key files' lock, and must not wait for an export's key derivations."""
    import threading

    _live, key = _placed(tmp_path, monkeypatch)
    restored_key.choose("use", _pub(key).hex())
    opened, free = store.annotation_signer, []

    def try_lock():
        got = keyfile.KEY_FILES_LOCK.acquire(timeout=5)
        free.append(got)
        if got:
            keyfile.KEY_FILES_LOCK.release()

    def looked_at():
        other = threading.Thread(target=try_lock)
        other.start()
        other.join(30)
        return opened()

    monkeypatch.setattr(store, "annotation_signer", looked_at)
    assert client.post("/api/annotations/export").status_code == 200 and free == [True]


def test_signing_with_the_key_that_could_not_be_kept_as_the_choice_is_refused(tmp_path, monkeypatch, client):
    live, key = _placed(tmp_path, monkeypatch)
    monkeypatch.setattr(evidence, "update_restored_marker", lambda *a, **k: False)
    got = client.post("/api/annotations/signing-key", json={"choice": "use", "key": _pub(key).hex()})
    assert got.status_code == 409 and got.json()["detail"] == restored_key.NOT_SAVED
    assert client.post("/api/annotations/export").status_code == 409


@pytest.mark.parametrize("what", ["the key", "the second half", "a second half"])
def test_a_file_changed_since_it_was_read_stops_a_new_key(tmp_path, monkeypatch, client, _pq_library, what):
    live = tmp_path / "live"
    if what == "a second half":
        live, key = _placed(tmp_path, monkeypatch)
        pub, name = _pub(key).hex(), ML
    else:
        pub, name = _whole_pair(live, monkeypatch, _pq_library), ED if what == "the key" else ML
    real = restored_key._record

    def changed_meanwhile(answer, metadata):
        real(answer, metadata)
        (live / name).unlink(missing_ok=True)
        (live / name).write_bytes(b"another file")

    monkeypatch.setattr(restored_key, "_record", changed_meanwhile)
    got = client.post("/api/annotations/signing-key", json={"choice": "new", "key": pub})
    assert got.status_code == 409 and got.json()["detail"] == restored_key.NOT_SAVED
    assert (live / name).read_bytes() == b"another file" and (live / MARKER).exists()


def test_a_later_backup_says_its_own_signer_and_is_asked_about(tmp_path):
    """The first key was moved aside, its marker left behind; another backup then brings its own key."""
    ed = tmp_path / "live" / ED
    mark_key_as_restored(ed, backup_key="AA" * 32)
    evidence.update_restored_marker(ed, chosen_to_sign="cc" * 32)
    assert evidence.restored_marker_body(ed)["backup_signing_key"] == "aa" * 32
    assert mark_key_as_restored(ed, backup_key="bb" * 32) is None
    assert evidence.restored_marker_body(ed) == {"placed_by": "a restore", "backup_signing_key": "bb" * 32}


def test_an_answer_about_a_key_that_is_gone_is_never_left_for_the_next_one(tmp_path, monkeypatch):
    ed = tmp_path / "live" / ED
    mark_key_as_restored(ed)
    evidence.update_restored_marker(ed, chosen_to_sign="cc" * 32)
    monkeypatch.setattr(keyfile, "replace_in_place", lambda *a, **k: False)
    with pytest.raises(OSError):
        mark_key_as_restored(ed, backup_key="bb" * 32)


def test_the_question_says_when_the_entry_goes_to_the_timestamp_servers(tmp_path, monkeypatch):
    from src.custody import settings, timestamp

    _placed(tmp_path, monkeypatch)
    assert restored_key.status()["timestamped_outside"] is False
    monkeypatch.setattr(timestamp, "OTS_AVAILABLE", True)
    monkeypatch.setattr(settings, "load_settings", lambda: settings.CustodySettings(anchoring_mode="opentimestamps"))
    assert restored_key.status()["timestamped_outside"] is True


def test_the_import_report_says_the_annotation_key_waits_for_the_choice(tmp_path, monkeypatch):
    _hold(monkeypatch, HERE)
    staged, _live = _stage(tmp_path, {ED: _wrapped(Ed25519PrivateKey.generate(), SOURCE)}, SOURCE)
    out = merge.merge_side_files(staged)["keys"]
    md = render_import_report_markdown({"outcome": "ok", "side_files": {"keys": out}})
    assert "The annotation key signs no export until you choose" in md
    assert "Restored without a post-quantum half, because the backup holds none" in md


def test_another_key_than_the_one_shown_or_one_that_cannot_be_opened_changes_nothing(tmp_path, monkeypatch, client):
    live, key = _placed(tmp_path, monkeypatch)
    got = client.post("/api/annotations/signing-key", json={"choice": "new", "key": "ab" * 32})
    assert got.status_code == 409 and got.json()["detail"] == restored_key.KEY_CHANGED
    (live / ED).write_bytes(_wrapped(key, SOURCE))
    state = client.get("/api/annotations/signing-key").json()
    assert state["restored"] is True and state["key"] is None and state["ask"] is True
    got = client.post("/api/annotations/signing-key", json={"choice": "new", "key": _pub(key).hex()})
    assert got.status_code == 409 and got.json()["detail"] == restored_key.KEY_NOT_OPENED
    assert client.post("/api/annotations/signing-key", json={"choice": "maybe", "key": "x"}).status_code == 422
    assert _choices(live) == []


def test_a_marker_that_cannot_be_read_asks_and_keeps_the_choice(tmp_path, monkeypatch, client):
    live, key = _placed(tmp_path, monkeypatch)
    (live / MARKER).write_text("not json", encoding="utf-8")
    assert client.get("/api/annotations/signing-key").json()["ask"] is True
    client.post("/api/annotations/signing-key", json={"choice": "use", "key": _pub(key).hex()})
    assert client.post("/api/annotations/export").status_code == 200


def test_the_key_that_was_opened_must_be_the_one_chosen(tmp_path, monkeypatch):
    live, key = _placed(tmp_path, monkeypatch)
    assert evidence.update_restored_marker(live / ED, chosen_to_sign=_pub(key).hex()) is True
    restored_key.refuse_without_choice()
    other = HybridSigner(tmp_path / "o" / "ed.pem", tmp_path / "o" / "ml.key")
    with pytest.raises(restored_key.ChoiceNeededError):
        restored_key.refuse_without_choice(other)
    assert store.export_bundle()["identity"]["ed25519_pub"] == _pub(key).hex()


# -- the panel ------------------------------------------------------------------------------------------------------- #
def test_the_panel_asks_with_nothing_preselected_and_every_word_is_translated():
    js = (ROOT / "src" / "static" / "app-home.js").read_text(encoding="utf-8")
    note = function_source(js, "_annoKeyNote")
    assert "innerHTML" not in note and "autofocus" not in note
    assert note.count(".focus(") == 1 and "if (!repaint) el.focus()" in note, "the question takes the focus, never a button"
    assert note.count('b.className = "secondary tiny"') == 1, "the choices look alike"
    export = function_source(js, "exportAnnotations")
    assert export.index("/api/annotations/signing-key") < export.index("/api/annotations/export")
    assert f'const ANNO_KEY_NOT_OPENED = "{restored_key.KEY_NOT_OPENED}";' in js
    assert "aria-describedby" in note and "b.disabled = _annoKeyBusy" in note
    assert "loadAnnotationKeyNote()" in function_source(js, "loadIntegrity")
    import re

    # the texts of a _annoT/_annoTf call, of a button and of a constant
    texts = set(re.findall(r'(?:_annoTf?|button)\("([^"]+)"', note))
    assert len(texts) == 13, sorted(texts)
    texts |= {restored_key.CHOICE_NEEDED, restored_key.KEY_CHANGED, restored_key.KEY_NOT_OPENED, restored_key.NOT_RECORDED,
              restored_key.NOT_SAVED, restored_key.REFUSED_OFFLINE, restored_key.NOT_FINISHED, merge._ANNOTATIONS_KEY_NONE_HERE}
    files = sorted((ROOT / "src" / "static" / "locales").glob("*.json"))
    assert len(files) == 12
    for f in files:
        table = json.loads(f.read_text(encoding="utf-8"))
        for text in texts:
            assert text in table, (f.name, text)
            assert f.name == "en.json" or table[text] != text, (f.name, text)
            assert re.findall(r"\{\w+\}", table[text]) == re.findall(r"\{\w+\}", text), (f.name, text)
