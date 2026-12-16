"""Rows 1028, 1052, 1053 (R1024): the user's small state files are never read as empty.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Before: a damaged ``annotations/mine.json`` read as empty, the next edit wrote one annotation over every earlier one, and a
restore kept the near-empty local file and dropped the backup's. The same for the collapse and dismissed-card files.
"""

from __future__ import annotations

import errno
import json
import re
from pathlib import Path

import pytest

from src.annotations import store
from src.safety import state_file
from src.safety.state_file import (
    SET_ASIDE_INFIX,
    StateFileUnavailable,
    read_json_state,
    set_aside_copies,
)
from tests.os_scope import scope_os


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))


def _mine(tmp_path: Path) -> Path:
    return tmp_path / "annotations" / "mine.json"


def _copies(p: Path) -> list[Path]:
    return sorted(x for x in p.parent.iterdir() if x.name.startswith(p.name + SET_ASIDE_INFIX))


DAMAGE = [b"{not json", b"\xff\xfe\x00", b"[1, 2, 3]", b'{"annotations": "nope"}', b'{"annotations": [1]}']


@pytest.mark.parametrize("bad", DAMAGE)
def test_damaged_annotations_are_kept_aside_and_never_overwritten(tmp_path, bad):
    store.add_annotation("a.example", "ownership", "owned by A")
    mine = _mine(tmp_path)
    mine.write_bytes(bad)
    # The page reads a fresh set: the damaged file is moved aside first, byte for byte.
    assert store.load_mine()["annotations"] == []
    kept = _copies(mine)
    assert len(kept) == 1 and kept[0].read_bytes() == bad
    assert re.fullmatch(r"mine\.json\.unreadable-\d{8}T\d{6}Z", kept[0].name)
    assert not mine.exists()
    # The next edit starts the fresh file BESIDE the copy, never over it.
    store.add_annotation("b.example", "ownership", "owned by B")
    assert kept[0].read_bytes() == bad
    assert [a["target"] for a in store.load_mine()["annotations"]] == ["b.example"]
    listed = set_aside_copies("annotations")
    assert [c["kept_as"] for c in listed] == [f"annotations/{kept[0].name}"] and listed[0]["at"]


def test_a_second_damage_in_the_same_second_takes_a_new_name(tmp_path, monkeypatch):
    mine = _mine(tmp_path)
    mine.parent.mkdir(parents=True, exist_ok=True)

    class _Now:
        @staticmethod
        def now(tz=None):
            import datetime as _dt

            return _dt.datetime(2026, 12, 15, 23, 0, 0, tzinfo=tz)

    monkeypatch.setattr(state_file, "datetime", type("D", (), {"now": _Now.now, "strptime": staticmethod(__import__("datetime").datetime.strptime)}))
    mine.write_bytes(b"first")
    store.load_mine()
    mine.write_bytes(b"second")
    store.load_mine()
    kept = _copies(mine)
    assert [k.name for k in kept] == ["mine.json.unreadable-20261215T230000Z", "mine.json.unreadable-20261215T230000Z-2"]
    assert [k.read_bytes() for k in kept] == [b"first", b"second"]


def test_a_passing_read_error_moves_nothing_and_refuses_the_edit(tmp_path, monkeypatch):
    store.add_annotation("a.example", "ownership", "owned by A")
    mine = _mine(tmp_path)
    before = mine.read_bytes()
    real = Path.read_bytes

    def busy(self):
        if self == mine:
            raise OSError(errno.EMFILE, "too many open files")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", busy)
    with pytest.raises(StateFileUnavailable):
        store.add_annotation("b.example", "ownership", "owned by B")
    monkeypatch.setattr(Path, "read_bytes", real)
    assert mine.read_bytes() == before and _copies(mine) == []


def test_an_eio_read_is_damage(tmp_path, monkeypatch):
    store.add_annotation("a.example", "ownership", "owned by A")
    mine = _mine(tmp_path)
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(OSError(errno.EIO, "io")) if self == mine else real(self))
    assert read_json_state(mine) is None
    monkeypatch.setattr(Path, "read_bytes", real)
    assert len(_copies(mine)) == 1 and not mine.exists()


def test_a_damaged_file_that_cannot_be_moved_refuses_the_edit(tmp_path, monkeypatch):
    store.add_annotation("a.example", "ownership", "owned by A")
    mine = _mine(tmp_path)
    mine.write_bytes(b"{bad")

    def no(*_a, **_k):
        raise PermissionError(errno.EACCES, "read-only")

    scope_os(monkeypatch, state_file, rename=no)
    with pytest.raises(StateFileUnavailable):
        store.add_annotation("b.example", "ownership", "owned by B")
    assert mine.read_bytes() == b"{bad"


def test_restore_merges_annotations_by_identity_and_local_wins(tmp_path):
    a = store.add_annotation("a.example", "ownership", "owned by A", note="mine")["annotations"][0]
    incoming = {
        "author_name": "someone",
        "annotations": [
            dict(a),  # the same annotation: counted once
            {**a, "note": "theirs"},  # the same annotation with another note: yours kept
            {"target": "c.example", "kind": "ownership", "value": "owned by C", "note": "", "created_at": "2026-01-01T00:00:00+00:00"},
            {"target": "d.example", "kind": "not-a-kind", "value": "x", "created_at": "2026-01-01T00:00:00+00:00"},
            {"target": "e.example", "kind": "ownership", "value": "owned by E"},  # no time: not the backup's own annotation
        ],
    }
    counts = store.merge_mine(incoming)
    assert counts == {"kept": 1, "added": 1, "withheld": 0, "same": 1, "conflicts": 1, "refused": 2, "unsigned": False}
    d = store.load_mine()
    assert [x["target"] for x in d["annotations"]] == ["a.example", "c.example"]
    assert d["annotations"][0]["note"] == "mine"
    assert d["author_name"] == "me"  # yours kept
    assert store.merge_mine(incoming)["added"] == 0  # idempotent


def test_restore_into_a_damaged_local_file_keeps_both(tmp_path):
    mine = _mine(tmp_path)
    mine.parent.mkdir(parents=True, exist_ok=True)
    mine.write_bytes(b"{torn")
    counts = store.merge_mine({"author_name": "me2", "annotations": [
        {"target": "c.example", "kind": "ownership", "value": "owned by C", "created_at": "2026-01-01T00:00:00+00:00"}]})
    assert counts["added"] == 1
    assert _copies(mine)[0].read_bytes() == b"{torn"
    assert store.load_mine()["author_name"] == "me2"


def test_collapse_and_dismissed_files_follow_the_rule(tmp_path):
    from src.briefing import dismiss_reasons, service
    from src.integrity import collapse

    collapse.apply_collapse("sig-a")
    (tmp_path / "integrity_collapse.json").write_bytes(b"{bad")
    assert collapse.applied_signatures() == set()
    assert collapse.apply_collapse("sig-b") == {"sig-b"}
    assert [c["kind"] for c in set_aside_copies()] == ["collapse"]

    service.dismiss("card-a")
    (tmp_path / "briefing_dismissed.json").write_bytes(b"[]")
    service.clear_dismissed()  # read first: the damaged file is kept aside, never written over by the empty set
    assert {c["kind"] for c in set_aside_copies()} == {"collapse", "dismissed"}

    dismiss_reasons.record_reason("card-a", "dull")
    (tmp_path / "briefing_dismiss_reasons.json").write_bytes(b'"x"')
    dismiss_reasons.record_reason("card-b", "")
    assert [r["card_id"] for r in dismiss_reasons.all_reasons()] == ["card-b"]
    assert {c["kind"] for c in set_aside_copies()} == {"collapse", "dismissed", "dismiss_reasons"}


def test_collapse_saves_through_atomic_replace_under_its_lock(tmp_path, monkeypatch):
    """Row 1053: no fixed ``.json.tmp`` (two saves at once shared it): ``atomic_replace`` (a unique temp, flushed with its default ``fsync``),
    called while the file's lock is held."""
    from src.integrity import collapse
    from src.safety import file_lock

    seen: list = []
    real = file_lock.atomic_replace

    def spy(p, data, **k):
        try:  # the lock is not re-entrant: taking it again in this thread raises while the save holds it
            with file_lock.file_lock(Path(p)):
                held = False
        except RuntimeError:
            held = True
        seen.append((Path(p).name, "fsync" not in k, held))
        return real(p, data, **k)

    monkeypatch.setattr(file_lock, "atomic_replace", spy)
    collapse.apply_collapse("sig-a")
    assert seen == [("integrity_collapse.json", True, True)]
    assert not (tmp_path / "integrity_collapse.json.tmp").exists()
    assert json.loads((tmp_path / "integrity_collapse.json").read_text("utf-8"))["applied"] == ["sig-a"]


def test_erase_counts_the_kept_copies_as_the_apps():
    from src.safety.data_scope import is_app_owned

    for name in ("integrity_collapse.json.unreadable-20261215T230000Z", "briefing_dismissed.json.unreadable-20261215T230000Z-3",
                 "briefing_dismiss_reasons.json.unreadable-20261215T230000Z"):
        assert is_app_owned(name), name
    assert not is_app_owned("notes.txt.unreadable-20261215T230000Z")


def test_the_listing_endpoints_name_the_copy(tmp_path):
    from fastapi.testclient import TestClient

    from src.api.main import app

    mine = _mine(tmp_path)
    mine.parent.mkdir(parents=True, exist_ok=True)
    mine.write_bytes(b"{bad")
    c = TestClient(app)
    r = c.get("/api/annotations/mine")
    assert r.status_code == 200 and r.json()["annotations"] == [] and len(r.json()["set_aside"]) == 1
    assert c.get("/api/system/set-aside-files").json()["copies"][0]["kind"] == "annotations"


def test_the_refusal_is_a_503_with_the_keyed_words(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.integrity import collapse

    def busy(**_k):
        raise StateFileUnavailable(errno.EAGAIN, "busy")

    monkeypatch.setattr(collapse, "_read", busy)
    r = TestClient(app).post("/api/integrity/collapse/apply", json={"signature": "x"})
    assert r.status_code == 503 and r.json()["detail"] == state_file.BUSY_DETAIL


def test_a_file_replaced_after_the_read_is_not_moved_aside(tmp_path):
    from src.safety.file_lock import atomic_replace

    mine = _mine(tmp_path)
    mine.parent.mkdir(parents=True, exist_ok=True)
    mine.write_bytes(b"{bad")
    read_ident = state_file._identity(mine)
    atomic_replace(mine, '{"annotations": []}')  # another writer's healthy file, a new inode, lands between the read and the move
    assert state_file._move_aside(mine, read_ident) is None
    assert _copies(mine) == [] and mine.read_bytes() == b'{"annotations": []}'


def test_restore_refuses_annotations_whose_fields_are_not_text(tmp_path):
    t = "2026-01-01T00:00:00+00:00"
    counts = store.merge_mine({"annotations": [
        {"target": ["x"], "kind": "ownership", "value": {"a": 1}, "created_at": t},
        {"target": "x", "kind": "ownership", "value": "v", "note": 7, "created_at": t},
        {"target": "x", "kind": "ownership", "value": "v", "created_at": 5},
        {"target": "x" * 5000, "kind": "ownership", "value": "v", "created_at": t},
        {"target": "ok.example", "kind": "ownership", "value": "v", "created_at": t},
    ]})
    assert counts["refused"] == 4 and counts["added"] == 1
    assert store.aggregate_for_target("ok.example")["total_assertions"] == 1


def test_a_backup_not_signed_here_adds_nothing_to_a_set_you_have(tmp_path):
    store.add_annotation("a.example", "ownership", "owned by A")
    incoming = {"author_name": "x", "annotations": [
        {"target": "c.example", "kind": "ownership", "value": "owned by C", "created_at": "2026-01-01T00:00:00+00:00"}]}
    counts = store.merge_mine(incoming, signed_here=False)
    assert counts["withheld"] == 1 and counts["added"] == 0
    assert [a["target"] for a in store.load_mine()["annotations"]] == ["a.example"]
    assert store.load_mine()["author_name"] == "me"


def test_a_backup_not_signed_here_is_adopted_only_where_you_have_no_file(tmp_path):
    incoming = {"author_name": "x", "annotations": [
        {"target": "c.example", "kind": "ownership", "value": "owned by C", "created_at": "2026-01-01T00:00:00+00:00"}]}
    store.set_author_name("Jane")  # a file of yours with no annotations in it: nothing is planted into it
    assert store.merge_mine(incoming, signed_here=False)["withheld"] == 1
    assert store.load_mine() == {"author_name": "Jane", "annotations": []}
    _mine(tmp_path).unlink()  # no file here: adopted, as a restore onto a new installation always was, and said so
    counts = store.merge_mine(incoming, signed_here=False)
    assert counts["added"] == 1 and counts["unsigned"] is True and store.load_mine()["author_name"] == "x"


def test_a_move_aside_never_leaves_a_second_name(tmp_path, monkeypatch):
    """Security read B: link then unlink could leave the bytes under two names (a crash between, or a Windows file held open), and the erase
    leaves a file with more than one name unwritten. A rename only: refused when it fails, never a growing set of names."""
    p = tmp_path / "briefing_dismiss_reasons.json"
    p.write_bytes(b"{bad")
    scope_os(monkeypatch, state_file, link=lambda *_a, **_k: pytest.fail("no second name is ever made"))
    assert read_json_state(p) is None
    kept = _copies(p)
    assert len(kept) == 1 and kept[0].stat().st_nlink == 1 and not p.exists()
    p.write_bytes(b"{bad again")
    scope_os(monkeypatch, state_file, rename=lambda *_a, **_k: (_ for _ in ()).throw(PermissionError(errno.EACCES, "held")))
    for _ in range(3):
        with pytest.raises(StateFileUnavailable):
            read_json_state(p)
    assert len(_copies(p)) == 1 and p.read_bytes() == b"{bad again"


def _staged(staging: Path):
    from src.backup.artifact import StagedArtifact

    return StagedArtifact(
        kind="oo-backup-2", staging_dir=staging, corpus_path=staging / "corpus.db", custody_path=None,
        manifest={"app_version": "0.6.0"}, signature_state="verified", origin_fingerprint="deadbeef" * 8,
        members=[{"name": "annotations/mine.json", "role": "annotations"}],
    )


def test_merge_side_files_merges_and_reports(tmp_path, monkeypatch):
    from src.backup import merge as merge_mod
    from src.backup.import_reports import render_import_report_markdown
    from src.reporting import evidence

    staging = tmp_path / "staging"
    (staging / "annotations").mkdir(parents=True)
    (staging / "annotations" / "mine.json").write_text(json.dumps({"author_name": "me", "annotations": [
        {"target": "c.example", "kind": "ownership", "value": "owned by C", "note": "", "created_at": "2026-01-01T00:00:00+00:00"}]}), "utf-8")
    store.add_annotation("a.example", "ownership", "owned by A")

    monkeypatch.setattr(evidence, "is_this_installations_key", lambda _fp: True)
    ann = merge_mod.merge_side_files(_staged(staging))["annotations"]
    assert ann["mine"]["added"] == 1 and ann["mine"]["kept"] == 1 and ann.get("restored_mine") is True and not ann["errors"]
    assert sorted(a["target"] for a in store.load_mine()["annotations"]) == ["a.example", "c.example"]
    md = render_import_report_markdown({"kind": "restore", "annotations": ann})
    assert "## Your annotations" in md and "1 added from the backup" in md

    store.remove_annotation(1)
    monkeypatch.setattr(evidence, "is_this_installations_key", lambda _fp: False)
    ann = merge_mod.merge_side_files(_staged(staging))["annotations"]
    assert ann["mine"]["withheld"] == 1 and ann["mine"]["added"] == 0
    assert "were not added: this backup was not signed by this installation" in render_import_report_markdown({"kind": "restore", "annotations": ann})

    _mine(tmp_path).write_bytes(b"x")  # passing read error on the local file: reported, nothing merged
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(OSError(errno.EMFILE, "busy")) if self == _mine(tmp_path) else real(self))
    ann = merge_mod.merge_side_files(_staged(staging))["annotations"]
    assert "mine" not in ann and any("not merged" in e for e in ann["errors"])


def test_an_annotation_edit_is_refused_with_the_keyed_words(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.main import app

    store.add_annotation("a.example", "ownership", "owned by A")
    before = _mine(tmp_path).read_bytes()
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(OSError(errno.EMFILE, "busy")) if self == _mine(tmp_path) else real(self))
    r = TestClient(app).post("/api/annotations/mine", json={"target": "b.example", "kind": "ownership", "value": "owned by B"})
    monkeypatch.setattr(Path, "read_bytes", real)
    assert r.status_code == 503 and r.json()["detail"] == state_file.BUSY_DETAIL
    assert _mine(tmp_path).read_bytes() == before


def test_simple_mode_keeps_no_query_in_session_storage_with_history_off():
    """Row 1077 (R1030): the stored copy drops the query, the opened ids and the card title unless the server said history is on."""
    src = (Path(__file__).resolve().parents[1] / "src" / "static" / "simple" / "simple.js").read_text("utf-8")
    assert "var _historyOn = false;" in src
    assert 'kept.query = ""; kept.ids = null; kept.label = "";' in src
    assert "function saveState() { ssSet(K_STATE, JSON.stringify(_storable())); }" in src
    assert 'if (view === "search") learnHistorySetting();' in src


def test_a_stored_null_note_does_not_break_the_export(tmp_path):
    mine = _mine(tmp_path)
    mine.parent.mkdir(parents=True, exist_ok=True)
    mine.write_text(json.dumps({"author_name": "me", "annotations": [
        {"target": "a.example", "kind": "ownership", "value": "v", "note": None, "created_at": "2026-01-01T00:00:00+00:00"}]}), "utf-8")
    assert store.export_bundle()["manifest"]["annotations"][0]["note"] == ""
