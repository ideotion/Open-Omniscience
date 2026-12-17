"""R1042 (row 1088): a retired segment copy (``corpus/seg-<n>.db.old-<16 hex>``) is never removed on the strength of its name.
At start it is overwritten and removed only when the swap record names that very file AND the part that replaced it is open;
any other such file is listed (part, size, date) and removed only by the person's confirmed Delete."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.database import at_rest_state, segment_open
from tests.os_scope import scope_os

posix_only = pytest.mark.skipif(os.name != "posix", reason="inode checks (POSIX)")
OLD = "seg-1.db.old-0123456789abcdef"


@pytest.fixture()
def data(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "OOS data"
    d.mkdir()
    (d / at_rest_state.RECORD_NAME).write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    (d / at_rest_state.SEGMENT_DIR).mkdir()
    monkeypatch.setenv("OO_DATA_DIR", str(d))
    import src.api.unlock as unlock

    monkeypatch.setattr(unlock, "main_db_path", lambda **_: d / "open_omniscience.db")
    segment_open.dismiss_removed_copies()
    yield d
    segment_open.dismiss_removed_copies()


def _folder(d: Path) -> Path:
    return d / at_rest_state.SEGMENT_DIR


def _write(p: Path, body: bytes = b"SQLite format 3\x00" + b"x" * 4080) -> Path:
    p.write_bytes(body)
    return p


def _ident(p: Path) -> tuple[int, int]:
    st = os.lstat(p)
    return (st.st_dev, st.st_ino)


def _set(data: Path, *open_names: str):
    """A stand-in for the open set: each named part open, opened from the file at its name now."""
    segs = [SimpleNamespace(file_name=n, seg_no=int(n.split("-")[1].split(".")[0])) for n in open_names]
    froms = {s.seg_no: _ident(_folder(data) / s.file_name) for s in segs}
    return SimpleNamespace(segments=segs, opened=lambda: sorted(froms), opened_from=froms.get)


def _note(main: Path, old: Path, rep: tuple[int, int] = (0, 0)) -> bool:
    return at_rest_state.note_retired(main, old, rep)


def test_record_holds_only_retired_names(data):
    main = data / "open_omniscience.db"
    bad = _write(_folder(data) / "seg-1.db")
    assert not _note(main, bad)
    assert not _note(main, _write(_folder(data) / "seg-1.db.old-XYZ"))
    assert at_rest_state.retired_entry_names(main) == frozenset()


@posix_only
def test_note_binds_the_entry_to_that_very_file(data):
    main = data / "open_omniscience.db"
    old = _write(_folder(data) / OLD)
    assert _note(main, old)
    assert at_rest_state.retired_entry_names(main) == {OLD}
    assert at_rest_state.retired_names(main, old)
    # another file (same first bytes) moved under the same name is not the one the swap retired
    other = _write(_folder(data) / "other")
    os.replace(other, old)
    assert not at_rest_state.retired_names(main, old)
    at_rest_state.drop_retired(main, [OLD])
    assert at_rest_state.retired_entry_names(main) == frozenset()


@posix_only
def test_changed_head_breaks_the_binding(data):
    main = data / "open_omniscience.db"
    old = _write(_folder(data) / OLD)
    assert _note(main, old)
    with open(old, "r+b") as f:
        f.write(b"Z" * 16)
    assert not at_rest_state.retired_names(main, old)


def test_malformed_entries_are_dropped():
    doc = {at_rest_state.RETIRED_FIELD: {
        OLD: {"dev": 1, "ino": 2, "mac": "a" * 64, "replacement": "seg-1.db", "rep_dev": 1, "rep_ino": 3},
        "seg-2.db.old-0123456789abcdef": {"dev": 1, "ino": 2, "mac": "a" * 64, "replacement": "seg-1.db", "rep_dev": 1, "rep_ino": 3},
        "../x.db.old-0123456789abcdef": {"dev": 1, "ino": 2, "mac": "a" * 64, "replacement": "x.db", "rep_dev": 1, "rep_ino": 3},
        "seg-3.db.old-0123456789abcdef": {"dev": "1", "ino": 2, "mac": "a" * 64, "replacement": "seg-3.db", "rep_dev": 1, "rep_ino": 3},
    }}
    doc[at_rest_state.RETIRED_FIELD]["seg-4.db.old-0123456789abcdef"] = {
        "dev": 1, "ino": 2, "mac": "a" * 64, "replacement": "seg-4.db"}  # no replacement identity: dropped
    assert set(at_rest_state._retired_entries(doc)) == {OLD}


@posix_only
def test_sweep_removes_only_a_recorded_copy_whose_replacement_is_open(data):
    main = data / "open_omniscience.db"
    f = _folder(data)
    rep = _ident(_write(f / "seg-1.db"))
    recorded = _write(f / OLD)
    assert _note(main, recorded, rep)
    unrecorded = _write(f / "seg-1.db.old-fedcba9876543210")
    # replacement not open: nothing goes
    assert segment_open.sweep_retired_copies(_set(data)) == 0
    assert recorded.exists() and unrecorded.exists()
    # replacement open: only the recorded copy goes
    assert segment_open.sweep_retired_copies(_set(data, "seg-1.db")) == 1
    assert not recorded.exists() and unrecorded.exists()
    assert at_rest_state.retired_entry_names(main) == frozenset()
    got = segment_open.earlier_copies()
    assert [r["part"] for r in got["removed"]] == [1]
    assert got["removed"][0]["verdict"] == "overwritten and removed"
    assert [x["name"] for x in got["listed"]] == ["seg-1.db.old-fedcba9876543210"]
    segment_open.dismiss_removed_copies()
    assert segment_open.earlier_copies()["removed"] == []


@posix_only
def test_sweep_keeps_a_recorded_copy_when_its_replacement_file_is_missing(data):
    main = data / "open_omniscience.db"
    recorded = _write(_folder(data) / OLD)
    assert _note(main, recorded)
    assert segment_open.sweep_retired_copies(_set(data)) == 0
    assert recorded.exists()
    assert segment_open.earlier_copies()["listed"][0]["replacement_present"] is False


@posix_only
def test_sweep_keeps_a_copy_when_the_open_part_is_not_the_swap_s_replacement(data):
    main = data / "open_omniscience.db"
    f = _folder(data)
    swapped_in = _write(f / "seg-1.db")
    rep = _ident(swapped_in)
    recorded = _write(f / OLD)
    assert _note(main, recorded, rep)
    stale = _set(data, "seg-1.db")  # this process opened the file the swap put there
    # another process then put yet another file at the part's name: the open file is no longer the one at the name
    os.replace(_write(f / "newer"), f / "seg-1.db")
    assert segment_open.sweep_retired_copies(stale) == 0
    assert segment_open.sweep_retired_copies(_set(data, "seg-1.db")) == 0  # the file now there is not the recorded one
    assert recorded.exists()


@posix_only
def test_sweep_never_follows_a_link(data, tmp_path):
    main = data / "open_omniscience.db"
    f = _folder(data)
    rep = _ident(_write(f / "seg-1.db"))
    target = _write(tmp_path / "elsewhere.db")
    real = _write(f / OLD)
    assert _note(main, real, rep)
    real.unlink()
    os.symlink(target, f / OLD)
    assert segment_open.sweep_retired_copies(_set(data, "seg-1.db")) == 0
    assert target.read_bytes().startswith(b"SQLite format 3")


@posix_only
def test_sweep_waits_while_the_files_are_held(data, monkeypatch):
    main = data / "open_omniscience.db"
    f = _folder(data)
    rep = _ident(_write(f / "seg-1.db"))
    recorded = _write(f / OLD)
    assert _note(main, recorded, rep)
    with segment_open._FILES_LOCK:
        assert segment_open.sweep_retired_copies(_set(data, "seg-1.db")) == 0
        assert segment_open.delete_earlier_copy(OLD) == {"removed": False, "reason": "busy"}
    assert recorded.exists()


@posix_only
def test_listing_reports_part_size_and_date(data):
    _write(_folder(data) / OLD, b"a" * 5000)
    _write(_folder(data) / (OLD + "-wal"), b"b" * 100)
    _write(_folder(data) / "seg-1.db.old-short")
    got = segment_open.earlier_copies()["listed"]
    assert len(got) == 1
    assert got[0]["name"] == OLD and got[0]["part"] == 1 and got[0]["bytes"] == 5100
    assert got[0]["modified"].endswith("Z")


@posix_only
def test_person_delete_overwrites_and_removes_with_side_files(data):
    f = _folder(data)
    old = _write(f / OLD)
    wal = _write(f / (OLD + "-wal"), b"w" * 64)
    got = segment_open.delete_earlier_copy(OLD, alone_acknowledged=True)
    assert got["removed"] is True and got["verdict"] == "overwritten and removed" and got["bytes"] == 4096 + 64
    assert not old.exists() and not wal.exists()


def test_person_delete_refuses_other_names(data):
    _write(_folder(data) / "seg-1.db")
    assert segment_open.delete_earlier_copy("seg-1.db")["reason"] == "not_an_earlier_copy"
    assert segment_open.delete_earlier_copy("../seg-1.db.old-0123456789abcdef")["reason"] == "not_an_earlier_copy"
    assert segment_open.delete_earlier_copy(OLD)["reason"] == "not_a_plain_file"
    assert (_folder(data) / "seg-1.db").exists()


@posix_only
def test_routes_confirm_404_and_success(data):
    from src.api import database as api

    _write(_folder(data) / OLD)
    with pytest.raises(HTTPException) as e:
        api.earlier_copy_delete(api.EarlierCopyBody(name=OLD))
    assert e.value.status_code == 400
    assert (_folder(data) / OLD).exists()
    with pytest.raises(HTTPException) as e:
        api.earlier_copy_delete(api.EarlierCopyBody(name="open_omniscience.db", confirm=True))
    assert e.value.status_code == 404
    assert api.earlier_copy_delete(api.EarlierCopyBody(name=OLD, confirm=True, alone_acknowledged=True))["removed"] is True
    assert api.earlier_copies() == {"removed": [], "listed": []}
    assert api.earlier_copies_dismiss() == {"ok": True}


def test_swap_writes_the_record():
    import inspect

    src = inspect.getsource(segment_open._replace_segment)
    assert "_note_retired(folder / retired, rw.ident)" in src
    assert "sweep_retired_copies(self)" in inspect.getsource(segment_open.SegmentSet.open_all)


@posix_only
def test_a_copy_overwritten_but_not_unlinked_is_reported_as_such(data, monkeypatch):
    old = _write(_folder(data) / OLD)

    def refuse(*a, **k):
        raise PermissionError("held")

    scope_os(monkeypatch, segment_open, unlink=refuse)
    got = segment_open.delete_earlier_copy(OLD, alone_acknowledged=True)
    assert got["removed"] is False and got["reason"] == "overwritten_not_removed"
    monkeypatch.undo()
    assert old.read_bytes() == b"\0" * 4096  # overwritten in full, never reported as "left in place"


@posix_only
def test_the_milder_confirm_applies_only_to_a_replacement_this_process_opened_at_that_name(data, monkeypatch):
    """Reader C (#2700): the route re-checks the replacement under the sweep lock. Present AND opened from the file at its
    name: the milder confirm removes the copy. Present but not opened (or another file now at the name): refused with
    "confirm_alone" (409 "confirm again"), the copy untouched, until the page asks the stronger question."""
    from src.api import database as api

    f = _folder(data)
    _write(f / "seg-1.db")
    old = _write(f / OLD)
    monkeypatch.setattr(segment_open, "current_set", lambda: _set(data))  # the part is there but not opened
    assert segment_open.earlier_copies()["listed"][0]["replacement_present"] is False
    assert segment_open.delete_earlier_copy(OLD) == {"removed": False, "reason": "confirm_alone"}
    with pytest.raises(HTTPException) as e:
        api.earlier_copy_delete(api.EarlierCopyBody(name=OLD, confirm=True))
    assert e.value.status_code == 409 and "confirm again" in e.value.detail
    assert old.exists()
    opened = _set(data, "seg-1.db")
    monkeypatch.setattr(segment_open, "current_set", lambda: opened)
    assert segment_open.earlier_copies()["listed"][0]["replacement_present"] is True
    os.replace(_write(f / "newer"), f / "seg-1.db")  # another file at the name after the listing: not the opened one
    assert segment_open.delete_earlier_copy(OLD)["reason"] == "confirm_alone"
    assert old.exists()
    monkeypatch.setattr(segment_open, "current_set", lambda: _set(data, "seg-1.db"))
    assert segment_open.delete_earlier_copy(OLD)["removed"] is True
    assert not old.exists()


def test_the_delete_is_busy_while_the_start_runs(data, monkeypatch):
    _write(_folder(data) / OLD)
    monkeypatch.setattr(segment_open, "starting", lambda: True)
    assert segment_open.delete_earlier_copy(OLD, alone_acknowledged=True) == {"removed": False, "reason": "busy"}
    assert (_folder(data) / OLD).exists()


def test_the_page_sends_the_stronger_question_s_acknowledgement():
    js = (Path(__file__).resolve().parents[1] / "src/static/app-settings.js").read_text(encoding="utf-8")
    assert "alone_acknowledged: !!btn.dataset.earlierAlone" in js
