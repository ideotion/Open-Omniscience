"""Row 1316 (R1152): stricter reading of imported annotation records.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

An entry is read by the fields an annotation has; its author is the record's, one key in one spelling; nothing stored is dropped.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from src.annotations import bundle as bundle_mod
from src.annotations import store
from src.custody.signing import HybridSigner
from tests.node_program import node_file

T0 = "2026-01-01T00:00:00+00:00"
KEY = "ab" * 32
HOME = Path(__file__).resolve().parents[1] / "src" / "static" / "app-home.js"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))


def _entry(target: str = "c.example", **extra) -> dict:
    return {"target": target, "kind": "ownership", "value": "owned by C", "note": "n", "created_at": T0, **extra}


def _record(*entries, **extra) -> dict:
    return {"version": store.STORE_VERSION, "author_id": KEY, "author_name": "Someone", "trusted": True,
            "annotations": list(entries), **extra}


def _store_raw(tmp_path: Path, record: dict) -> None:
    folder = tmp_path / "annotations" / "imported"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{KEY[:32]}.json").write_text(json.dumps(record), encoding="utf-8")


def _who(target: str = "c.example") -> list[dict]:
    return [w for c in store.aggregate_for_target(target)["claims"] for w in c["asserted_by"]]


def _bundle(tmp_path: Path) -> tuple[dict, str]:
    """A bundle signed by another installation's key, and that key."""
    signer = HybridSigner(tmp_path / "other" / "k.pem", use_pqc=False)
    made = bundle_mod.build_signed_bundle(
        "Someone", [bundle_mod.Annotation(target="c.example", kind="ownership", value="owned by C", note="n", created_at=T0)], signer)
    return made, bundle_mod.author_id(made["identity"])


def test_a_bundle_is_shown_under_the_key_that_signed_it(tmp_path):
    made, signer = _bundle(tmp_path)
    assert store.import_bundle(made)["annotations"] == 1
    [who] = _who()
    assert (who["author"], who["author_id"], who["yours"], who["imported"], who["note"]) == ("Someone", signer, False, False, "n")


def test_an_entry_keeps_the_fields_an_annotation_has_and_no_other(tmp_path):
    assert set(store._ENTRY_FIELDS) == set(bundle_mod.Annotation(target="c.example", kind="ownership", value="v").to_dict())
    assert store._entry(_entry(extra="x")) == _entry()
    store.adopt_imported_record(_record(_entry(extra="x")), allow_trusted=True)
    [stored] = json.loads(next((tmp_path / "annotations" / "imported").glob("*.json")).read_text("utf-8"))["annotations"]
    assert stored == _entry()


def test_the_lookup_reads_every_entry_by_those_fields_and_the_author_from_the_record(tmp_path, monkeypatch):
    store.add_annotation("c.example", "ownership", "mine")
    _store_raw(tmp_path, _record(_entry()))
    read = store._entry
    monkeypatch.setattr(store, "_entry", lambda raw: {**read(raw), "value": "read by its fields"})
    got = store.aggregate_for_target("c.example")
    assert [c["value"] for c in got["claims"]] == ["read by its fields"], "no entry reaches the page another way"
    assert {(w["author_id"], w["yours"]) for w in _who()} == {("me", True), (KEY, False)}
    said = {"author", "author_id", "yours", "trusted", "imported"}
    assert not said & set(store._ENTRY_FIELDS), "what the app says of an entry is no field of it"


def test_your_own_marked_entry_still_shows_the_mark():
    store.merge_mine({"author_name": "x", "annotations": [_entry()]}, signed_here=False)
    [who] = _who()
    assert who["yours"] is True and who["imported"] is True


@pytest.mark.parametrize("odd", [
    {"target": "c.example"},
    {"target": "c.example", "kind": None, "value": 3},
    {"target": "c.example", "kind": ["a"], "value": {"b": 1}, "note": [1], "created_at": 5},
])
def test_an_odd_entry_is_kept_and_does_not_break_the_page(tmp_path, odd):
    _store_raw(tmp_path, _record(odd, _entry(), "text", None, {"target": 7}))
    got = store.aggregate_for_target("c.example")
    assert got["total_assertions"] == 2
    assert all(isinstance(c["kind"], str) and isinstance(c["value"], str) for c in got["claims"])
    assert {w["author_id"] for w in _who()} == {KEY}


@pytest.mark.parametrize("record", [[], "x", {"trusted": True}, {"trusted": True, "author_id": 4, "annotations": [_entry()]}])
def test_a_file_that_names_no_author_is_passed_over(tmp_path, record):
    _store_raw(tmp_path, record)
    assert _who() == [] and store.list_authors() == [] and store.withheld_trust() == []


@pytest.mark.parametrize("name", [None, "", "  ", 5, ["me"]])
def test_an_author_with_no_usable_name_is_named_by_their_key(tmp_path, name):
    _store_raw(tmp_path, _record(_entry(), author_name=name))
    assert [w["author"] for w in _who()] == [KEY[:12]] and store.list_authors()[0]["author_name"] == KEY[:12]


def test_an_odd_value_is_shown_as_it_was_written_and_nobody_is_said_to_disagree_with_none(tmp_path):
    _store_raw(tmp_path, _record(_entry(value=3), _entry(value={"b": [1]}), _entry(kind="note", value=None), _entry(kind="note", value="x")))
    got = store.aggregate_for_target("c.example")
    assert {c["value"] for c in got["claims"]} == {"3", '{"b": [1]}', "", "x"} and got["dissent_kinds"] == ["ownership"]


def test_one_key_stored_in_several_spellings_is_one_author_to_trust_and_to_remove(tmp_path):
    folder = tmp_path / "annotations" / "imported"
    folder.mkdir(parents=True)
    for name, aid in (("a", KEY), ("b", KEY.upper()), ("c", " " * 40 + KEY)):
        (folder / f"{name}.json").write_text(json.dumps(_record(_entry(value=name), author_id=aid)), encoding="utf-8")
    assert {w["author_id"] for w in _who()} == {KEY} and {a["author_id"] for a in store.list_authors()} == {KEY}
    assert store.set_trusted(KEY, False) and _who() == []
    assert store.set_trusted(KEY, True) and len(_who()) == 3
    assert store.remove_author(KEY) and store.list_authors() == []


def test_a_restore_keeps_your_decision_about_a_key_an_older_build_filed_in_another_spelling(tmp_path):
    folder = tmp_path / "annotations" / "imported"
    folder.mkdir(parents=True)
    (folder / f"{KEY.upper()[:32]}_old.json").write_text(json.dumps(_record(_entry(), author_id=KEY.upper(), trusted=False)), encoding="utf-8")
    got = store.adopt_imported_record(_record(_entry()), allow_trusted=True)
    assert got["adopted"] is False and _who() == [] and len(store.list_authors()) == 1


def test_a_restored_key_is_stored_in_its_one_spelling():
    assert store.adopt_imported_record(_record(_entry(), author_id=KEY.upper(), author_name="N" * 300), allow_trusted=True)["adopted"]
    [stored] = store._imported_records()
    assert stored["author_id"] == KEY and stored["author_name"] == "N" * 200


def test_a_new_bundle_replaces_the_authors_records_in_every_spelling(tmp_path):
    made, signer = _bundle(tmp_path)
    folder = tmp_path / "annotations" / "imported"
    folder.mkdir(parents=True)
    (folder / "old.json").write_text(json.dumps(_record(_entry(), author_id=signer.upper())), encoding="utf-8")
    (folder / "else.json").write_text(json.dumps(_record(_entry(), author_id="cd" * 32, trusted=False)), encoding="utf-8")
    store.import_bundle(made, trusted=False)
    assert _who() == [], "what you chose for this bundle is what holds"
    assert sorted(a["author_id"] for a in store.list_authors()) == sorted([signer, "cd" * 32])


def test_the_file_just_written_is_kept_where_the_folder_lists_it_under_another_name(tmp_path, monkeypatch):
    """Names that ignore case (Windows, macOS): the folder may list the new file under the older spelling."""
    made, signer = _bundle(tmp_path)
    folder = tmp_path / "annotations" / "imported"
    alias = folder / "OLDER.json"

    def listed(_key):
        alias.symlink_to(folder / f"{signer[:32]}.json")
        return [alias]

    if os.name == "nt":
        pytest.skip("a link needs a privilege here")
    monkeypatch.setattr(store, "_older_files_of", listed)
    store.import_bundle(made)
    assert (folder / f"{signer[:32]}.json").exists() and store.list_authors()[0]["author_id"] == signer


def test_a_trust_switch_during_an_import_loses_nothing(tmp_path, monkeypatch):
    """Another writer replaces the record while the import looks for older files of the same author."""
    made, signer = _bundle(tmp_path)
    folder = tmp_path / "annotations" / "imported"
    folder.mkdir(parents=True)
    (folder / "older.json").write_text(json.dumps(_record(_entry(), author_id=signer.upper())), encoding="utf-8")
    look = store._older_files_of

    def switched(key):
        found = look(key)
        store.set_trusted(signer, False)
        return found

    monkeypatch.setattr(store, "_older_files_of", switched)
    store.import_bundle(made)
    assert [(a["author_id"], a["trusted"]) for a in store.list_authors()] == [(signer, False)]


def test_an_older_file_gone_or_held_open_does_not_fail_the_import(tmp_path, monkeypatch):
    made, signer = _bundle(tmp_path)
    folder = tmp_path / "annotations" / "imported"
    folder.mkdir(parents=True)
    held = folder / "held.json"
    held.write_text(json.dumps(_record(_entry(), author_id=signer.upper())), encoding="utf-8")
    monkeypatch.setattr(store, "_older_files_of", lambda _key: [folder / "gone.json", held])
    unlink = Path.unlink

    def refused(self, *a, **k):
        if self == held:
            raise PermissionError(13, "held open")
        return unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", refused)
    assert store.import_bundle(made)["annotations"] == 1
    assert (folder / f"{signer[:32]}.json").exists() and held.exists()


def test_one_author_saying_one_thing_twice_is_one_assertion(tmp_path):
    folder = tmp_path / "annotations" / "imported"
    folder.mkdir(parents=True)
    for name, aid in (("a", KEY), ("b", KEY.upper())):
        (folder / f"{name}.json").write_text(json.dumps(_record(_entry(), _entry(), _entry(note="other"), author_id=aid)), encoding="utf-8")
    got = store.aggregate_for_target("c.example")
    assert got["total_assertions"] == 2 and got["claims"][0]["count"] == 2, "the same words once, the other note beside them"


def test_a_withheld_question_can_be_answered_beside_a_file_that_names_no_author(tmp_path):
    signer = "cd" * 32
    mark = {"trusted": False, "trust_withheld": {"signer": signer}}
    _store_raw(tmp_path, _record(_entry(), author_id=KEY.upper(), **mark))
    (tmp_path / "annotations" / "imported" / "0.json").write_text(json.dumps(_record(author_id=4, **mark)), encoding="utf-8")
    [group] = store.withheld_trust()
    shown = [a["author_id"] for a in group["authors"]]
    assert shown == [KEY] and store.settle_withheld_trust(signer, apply=False, expected_count=group["count"], expected_authors=shown) == 1


def test_a_file_that_is_not_a_record_stops_no_button(tmp_path):
    signer = "cd" * 32
    _store_raw(tmp_path, _record(_entry(), trusted=False, trust_withheld={"signer": signer}, author_name="  ", imported_at=[1]))
    (tmp_path / "annotations" / "imported" / "0.json").write_text("[]", encoding="utf-8")
    [author] = store.list_authors()
    assert author["imported_at"] is None
    [group] = store.withheld_trust()
    assert group["authors"] == [{"author_id": KEY, "author_name": KEY[:12]}]
    assert store.settle_withheld_trust(signer, apply=True, expected_count=1, expected_authors=[KEY]) == 1
    assert store.set_trusted(KEY, False) and store.remove_author(KEY) and not store.remove_author(KEY)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_panel_says_you_only_on_the_servers_word_and_shows_an_authors_whole_key():
    js = HOME.read_text("utf-8")
    lifted = []
    for name in ("_annoNamed", "_annoAsserter", "_withheldTrustHtml"):
        found = re.search(r"    function " + name + r"\(.*?\n    \}\n", js, re.S)
        assert found, name
        lifted.append(found.group(0))
    assert "_annoNamed(a.author_name, a.author_id)" in js, "the author list shows them the same way"
    assert '"<div>" + _annoAsserter(a) + "</div>"' in js, "one line each"
    program = (
        "const window = {}; const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/\"/g, '&quot;');"
        "const _annoT = (s) => s;\n" + "".join(lifted)
        + "const rows = JSON.parse(process.argv[1]);"
        "console.log(JSON.stringify([...rows.map(_annoAsserter), _withheldTrustHtml([{signer: 'cd'.repeat(32), count: 1,"
        " authors: [{author_id: rows[2].author_id, author_name: 'B'}]}])]));"
    )
    rows = [
        {"author": "Me Myself", "author_id": "me", "yours": True, "imported": False},
        {"author": "Me Myself", "author_id": "me", "yours": True, "imported": True},
        {"author": "Someone <s>", "author_id": KEY, "yours": False, "imported": False},
    ]
    run = subprocess.run(["node", node_file(program), json.dumps(rows)], capture_output=True, text=True, encoding="utf-8", check=True)
    you, marked, someone, question = json.loads(run.stdout)
    assert you == "you" and marked == "you (marked imported)"
    assert someone.index(KEY) < someone.index("Someone &lt;s>"), "the whole key, then the name"
    assert KEY in question and '>B</bdi>' in question, "the question that grants trust names the key"
