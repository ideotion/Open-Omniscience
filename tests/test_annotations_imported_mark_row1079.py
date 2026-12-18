"""Row 1079 (R1033): annotations from a backup this installation did not sign carry an "imported" mark.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

What R1033 asks, each pinned below: an annotation adopted or merged from a backup not signed here carries the mark; an export never
signs a marked one as the user's own; what such a backup would have added to an existing set is held, and the user gets an explicit
choice to add it, marked imported (or to let it go); a click never adds more than it named; the held file never travels in a backup.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.annotations import bundle as bundle_mod
from src.annotations import store

T0 = "2026-01-01T00:00:00+00:00"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))


def _incoming(*targets: str, **extra) -> dict:
    return {"author_name": "x", "annotations": [
        {"target": t, "kind": "ownership", "value": "owned by " + t, "created_at": T0, **extra} for t in targets]}


def _mine_path(tmp_path: Path) -> Path:
    return tmp_path / "annotations" / "mine.json"


def test_an_adopted_unsigned_set_is_marked_and_never_signed_as_yours(tmp_path):
    counts = store.merge_mine(_incoming("c.example"), signed_here=False)
    assert counts["added"] == 1 and counts["unsigned"] is True
    [a] = store.load_mine()["annotations"]
    assert a["imported"] is True
    store.add_annotation("mine.example", "ownership", "owned by me")
    b = store.export_bundle()
    ok, reason, _identity = bundle_mod.verify_bundle(b)
    assert ok, reason
    assert [x["target"] for x in b["manifest"]["annotations"]] == ["mine.example"], "a marked annotation is never signed as yours"
    agg = store.aggregate_for_target("c.example")
    assert agg["total_assertions"] == 1 and agg["claims"][0]["asserted_by"][0]["imported"] is True
    assert store.aggregate_for_target("mine.example")["claims"][0]["asserted_by"][0]["imported"] is False


def test_a_signed_backup_keeps_a_mark_it_carries_and_adds_none(tmp_path):
    store.add_annotation("a.example", "ownership", "owned by A")
    store.merge_mine(_incoming("m.example", imported=True), signed_here=True)
    store.merge_mine(_incoming("u.example"), signed_here=True)
    marks = {a["target"]: a.get("imported") is True for a in store.load_mine()["annotations"]}
    assert marks == {"a.example": False, "m.example": True, "u.example": False}


def test_a_mark_in_a_backup_is_only_ever_true(tmp_path):
    """A crafted value (a string, a number) is not the mark, and an export treats the annotation as yours only when it is not True."""
    store.merge_mine(_incoming("s.example", imported="yes"), signed_here=True)
    [a] = store.load_mine()["annotations"]
    assert "imported" not in a, "only the normalised fields and the True mark are stored"


def test_withheld_annotations_are_held_until_the_person_chooses(tmp_path):
    store.add_annotation("a.example", "ownership", "owned by A")
    counts = store.merge_mine(_incoming("c.example", "d.example"), signed_here=False)
    assert counts["withheld"] == 2 and counts["withheld_held"] == 2
    assert [a["target"] for a in store.load_mine()["annotations"]] == ["a.example"], "nothing is added on its own"
    # a second import of the same backup holds nothing twice
    store.merge_mine(_incoming("c.example", "d.example"), signed_here=False)
    assert store.withheld_mine()["count"] == 2
    with pytest.raises(ValueError, match="nothing was changed"):
        store.settle_withheld_mine(apply=True, expected_count=1, expected_digest=store.withheld_mine()["digest"])  # not the number shown
    assert store.withheld_mine()["count"] == 2
    assert [a["target"] for a in store.load_mine()["annotations"]] == ["a.example"]
    out = store.settle_withheld_mine(apply=True, expected_count=2, expected_digest=store.withheld_mine()["digest"])
    assert out == {"added": 2, "same": 0, "conflicts": 0}
    got = {a["target"]: a.get("imported") is True for a in store.load_mine()["annotations"]}
    assert got == {"a.example": False, "c.example": True, "d.example": True}
    assert store.withheld_mine()["count"] == 0
    assert [x["target"] for x in store.export_bundle()["manifest"]["annotations"]] == ["a.example"]


def test_letting_them_go_adds_nothing(tmp_path):
    store.add_annotation("a.example", "ownership", "owned by A")
    store.merge_mine(_incoming("c.example"), signed_here=False)
    assert store.settle_withheld_mine(apply=False, expected_count=1, expected_digest=store.withheld_mine()["digest"]) == {"added": 0, "same": 0, "conflicts": 0}
    assert store.withheld_mine()["count"] == 0
    assert [a["target"] for a in store.load_mine()["annotations"]] == ["a.example"]


def test_one_you_already_have_is_not_added_twice(tmp_path):
    store.add_annotation("a.example", "ownership", "owned by A")
    store.merge_mine(_incoming("c.example"), signed_here=False)
    store.merge_mine(_incoming("c.example"), signed_here=True)  # your own backup brings the same annotation, unmarked
    out = store.settle_withheld_mine(apply=True, expected_count=1, expected_digest=store.withheld_mine()["digest"])
    assert out == {"added": 0, "same": 1, "conflicts": 0}
    c = [a for a in store.load_mine()["annotations"] if a["target"] == "c.example"]
    assert len(c) == 1 and c[0].get("imported") is not True, "yours wins"


def test_the_held_file_never_travels_in_a_backup(tmp_path, monkeypatch):
    from src.backup import artifact

    assert artifact._ANNOTATIONS_WITHHELD == store.WITHHELD_FILE
    store.add_annotation("a.example", "ownership", "owned by A")
    store.merge_mine(_incoming("c.example"), signed_here=False)
    assert (tmp_path / "annotations" / store.WITHHELD_FILE).exists()
    monkeypatch.setattr(artifact, "data_dir", lambda: tmp_path)
    monkeypatch.setattr("src.backup.sqlite_backup.live_db_path", lambda: tmp_path / "live.db")
    monkeypatch.setattr(artifact, "snapshot_sqlite", lambda _src, dest: Path(dest).write_bytes(b""))
    out = tmp_path / "stage"
    out.mkdir()
    names = [m.name for m in artifact._collect_members(False, out) if m.role == "annotations"]
    assert names == ["annotations/mine.json"]
    # the volume backup takes its list from the same helper (security read A of row 1079)
    assert [p.name for p in artifact.annotation_files(tmp_path / "annotations")] == ["mine.json"]
    src = (Path(__file__).resolve().parents[1] / "src" / "backup" / "stream_backup.py").read_text(encoding="utf-8")
    assert "for p in annotation_files(ann):" in src and 'ann.rglob("*.json")' not in src


def test_a_held_conflict_is_counted_as_one(tmp_path):
    store.add_annotation("a.example", "ownership", "owned by A")
    store.merge_mine(_incoming("c.example", note="theirs"), signed_here=False)
    store.merge_mine({"annotations": [{"target": "c.example", "kind": "ownership", "value": "owned by c.example", "note": "mine",
                                       "created_at": T0}]}, signed_here=True)
    assert store.settle_withheld_mine(apply=True, expected_count=1, expected_digest=store.withheld_mine()["digest"]) == {"added": 0, "same": 0, "conflicts": 1}
    [c] = [a for a in store.load_mine()["annotations"] if a["target"] == "c.example"]
    assert c["note"] == "mine" and c.get("imported") is not True


def test_the_held_file_is_bounded_and_says_what_it_could_not_hold(tmp_path, monkeypatch):
    from src.backup.import_reports import _annotations_markdown

    monkeypatch.setattr(store, "HELD_MAX_ANNOTATIONS", 2)
    store.add_annotation("a.example", "ownership", "owned by A")
    counts = store.merge_mine(_incoming("c.example", "d.example", "e.example"), signed_here=False)
    assert counts["withheld"] == 3 and counts["withheld_held"] == 2 and counts["withheld_not_held"] == 1
    lines: list[str] = []
    _annotations_markdown(lines, counts)
    assert "1 of those could not be held" in "\n".join(lines)


def test_remove_by_index_is_unaffected_by_the_mark(tmp_path):
    store.add_annotation("a.example", "ownership", "owned by A")
    store.merge_mine(_incoming("c.example"), signed_here=True)
    store.add_annotation("b.example", "ownership", "owned by B")
    store.merge_mine(_incoming("m.example", imported=True), signed_here=True)
    store.remove_annotation(1)
    assert [(a["target"], a.get("imported") is True) for a in store.load_mine()["annotations"]] == [
        ("a.example", False), ("b.example", False), ("m.example", True)]


def test_the_import_report_says_what_was_held_and_what_was_marked():
    from src.backup.import_reports import _annotations_markdown

    lines: list[str] = []
    _annotations_markdown(lines, {"added": 0, "kept": 1, "withheld": 2, "unsigned": True})
    text = "\n".join(lines)
    assert "held until you choose" in text and "marked imported" in text
    lines = []
    _annotations_markdown(lines, {"added": 3, "kept": 0, "unsigned": True})
    assert "marked imported" in "\n".join(lines) and "check them before you export" not in "\n".join(lines)


def test_the_routes_ask_with_the_number_shown(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.api.annotations import router

    app = FastAPI()
    app.include_router(router)
    c = TestClient(app)
    store.add_annotation("a.example", "ownership", "owned by A")
    store.merge_mine(_incoming("c.example"), signed_here=False)
    shown = c.get("/api/annotations/withheld-mine").json()
    assert shown["count"] == 1
    digest = shown["digest"]
    assert c.post("/api/annotations/withheld-mine", json={"apply": True, "count": 2, "digest": digest}).status_code == 409
    assert c.post("/api/annotations/withheld-mine", json={"apply": True, "count": -1, "digest": digest}).status_code == 400
    # the answer must name the held set: no digest, or another one, changes nothing
    assert c.post("/api/annotations/withheld-mine", json={"apply": True, "count": 1}).status_code == 422
    assert c.post("/api/annotations/withheld-mine", json={"apply": True, "count": 1, "digest": "0" * 64}).status_code == 409
    r = c.post("/api/annotations/withheld-mine", json={"apply": True, "count": 1, "digest": digest})
    assert r.status_code == 200 and r.json()["added"] == 1
    mine = c.get("/api/annotations/mine").json()["annotations"]
    assert [a.get("imported") is True for a in mine] == [False, True]


def test_the_panel_asks_and_marks(tmp_path):
    js = (Path(__file__).resolve().parents[1] / "src" / "static" / "app-home.js").read_text(encoding="utf-8")
    assert '"/api/annotations/withheld-mine"' in js
    assert "a.imported === true ? mark" in js, "the panel shows the mark beside a marked annotation"
    assert 'no.textContent = _annoT("No")' in js and "answerHeldAnnotations(n, false, digest)" in js


def test_the_same_number_of_other_annotations_is_not_the_set_shown(tmp_path):
    """Security read B: the count alone could match after another import replaced the held set; the digest of what was shown must too."""
    store.add_annotation("a.example", "ownership", "owned by A")
    store.merge_mine(_incoming("c.example"), signed_here=False)
    shown = store.withheld_mine()["digest"]
    store.settle_withheld_mine(apply=False, expected_count=1, expected_digest=store.withheld_mine()["digest"])
    store.merge_mine(_incoming("z.example"), signed_here=False)
    with pytest.raises(ValueError, match="no longer the ones shown"):
        store.settle_withheld_mine(apply=True, expected_count=1, expected_digest=shown)
    assert [a["target"] for a in store.load_mine()["annotations"]] == ["a.example"]
    now = store.withheld_mine()["digest"]
    assert store.settle_withheld_mine(apply=True, expected_count=1, expected_digest=now)["added"] == 1


def test_the_same_annotations_with_another_note_are_not_the_set_shown(tmp_path):
    """Final-head read: the digest covers the whole held entries, so a later set with the same keys and other notes is refused."""
    store.add_annotation("a.example", "ownership", "owned by A")
    store.merge_mine(_incoming("c.example", note="first"), signed_here=False)
    shown = store.withheld_mine()["digest"]
    store.settle_withheld_mine(apply=False, expected_count=1, expected_digest=shown)
    store.merge_mine(_incoming("c.example", note="second"), signed_here=False)
    assert store.withheld_mine()["count"] == 1
    with pytest.raises(ValueError):
        store.settle_withheld_mine(apply=True, expected_count=1, expected_digest=shown)


def test_the_held_file_on_disk_stays_within_its_byte_bound(tmp_path, monkeypatch):
    """Final-head read: the bound counts the entry as the file stores it (indented, two levels deep, mark included)."""
    store.add_annotation("a.example", "ownership", "owned by A")
    store.merge_mine(_incoming("c0.example"), signed_here=False)  # measure one entry as it is held, then let it go
    held_path = tmp_path / "annotations" / "withheld_mine.json"
    one = store._held_bytes(json.loads(held_path.read_text(encoding="utf-8"))["annotations"][0])
    store.settle_withheld_mine(apply=False, expected_count=1, expected_digest=store.withheld_mine()["digest"])
    monkeypatch.setattr(store, "HELD_MAX_BYTES", one * 3 + 10)
    targets = [f"c{i}.example" for i in range(6)]
    counts = store.merge_mine(_incoming(*targets), signed_here=False)
    assert counts["withheld_held"] == 3 and counts["withheld_not_held"] == 3
    held = held_path.read_text(encoding="utf-8")
    entries_text = held[held.index("[") + 1 : held.rindex("]")]
    assert len(entries_text.encode("utf-8")) <= store.HELD_MAX_BYTES
