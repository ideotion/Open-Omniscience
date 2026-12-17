"""R872 (row 536, row 409 stage 8; gate row 1081): "Encrypt my library" covers every part of a library stored in several
files. Pinned: a library in one file is untouched by the new path; every part is checked before anything is touched and one
that cannot be read refuses the run; each part ends encrypted with the key, its plaintext overwritten and removed and its pin
gone; a part left plaintext is pending, read only through its pin, and finished by the same encrypt; a crash between the two
renames is rolled back at start; a plaintext file put at a part's name later is never adopted; the key is in no file."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

import src.api.unlock as unlock
from src.database import at_rest_state, encrypt_segments, encrypt_tool, segment_open, segment_write
from src.database import segments as sg
from src.database.connect import have_driver, is_encrypted_file
from src.database.writer import write_gate
from tests._app_engine import app_sqlite_engine

pytestmark = [
    pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed"),
    pytest.mark.skipif(os.name != "posix", reason="inode pins (POSIX)"),
]
_KEY = "row-1081-encrypt-every-part-passphrase-Q7"
_MAIN = "open_omniscience.db"


@pytest.fixture(autouse=True)
def _clean_gate():
    write_gate._reset_for_tests()
    yield
    write_gate._reset_for_tests()
    segment_write._BULK_LOADING.clear()


@pytest.fixture()
def data(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "OOS data"
    d.mkdir()
    (d / at_rest_state.RECORD_NAME).write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(d))
    monkeypatch.setattr("src.paths.data_dir", lambda: d)
    monkeypatch.setattr(unlock, "main_db_path", lambda **_: d / _MAIN)
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "start_background_open", lambda *a, **k: None)

    @contextmanager
    def window(_enc_tmp):
        yield

    monkeypatch.setattr(encrypt_tool, "_library_window", window)
    monkeypatch.setattr(encrypt_tool, "dispose_lane_engines", lambda: None)
    from src.database.models import Base

    eng = app_sqlite_engine(d / _MAIN)
    Base.metadata.create_all(eng)
    eng.dispose()
    con = sqlite3.connect(d / _MAIN, isolation_level=None)
    con.execute("INSERT INTO sources (id, name, domain) VALUES (7, 's', 's.test')")
    con.close()
    return d


def _shared(d: Path):
    return sqlite3.connect(d / _MAIN, isolation_level=None, check_same_thread=False)


def _part(d: Path, n_articles: int = 5):
    con = _shared(d)
    try:
        load = segment_write.open_bulk_load(con, size=50)
        with load.transaction() as t:
            t.add_articles([{"url": f"https://s.test/{i}", "canonical_url": f"https://s.test/{i}", "source_id": 7,
                             "title": f"Harbour report {i}", "content": f"The harbour figures {i}.", "hash": f"h{i}"}
                            for i in range(n_articles)])
        seg = load.seal()
    finally:
        con.close()
    return seg


def _folder(d: Path) -> Path:
    return d / "corpus"


def _names(d: Path) -> list[str]:
    return sorted(os.listdir(_folder(d)))


def _count(seg, key) -> int:
    con = segment_open.open_segment(seg, key=key)
    try:
        return con.execute("SELECT count(*) FROM articles").fetchone()[0]
    finally:
        con.close()


def test_a_library_in_one_file_takes_the_old_path(data):
    assert encrypt_segments.prepare(data / _MAIN, _KEY) == []
    encrypt_tool.encrypt_all(_KEY)
    assert is_encrypted_file(data / _MAIN) is True
    assert not _folder(data).exists() or _names(data) == []


def test_every_part_is_encrypted_proven_and_its_plaintext_overwritten_and_removed(data):
    seg = _part(data)
    before = os.lstat(_folder(data) / seg.file_name)
    reports = encrypt_tool.encrypt_all(_KEY)
    assert reports[encrypt_segments.store_name(seg.seg_no)]["plaintext"] == "overwritten and removed"
    assert is_encrypted_file(data / _MAIN) is True
    assert is_encrypted_file(_folder(data) / seg.file_name) is True
    assert _names(data) == [seg.file_name], "no .old- or .rw- name is left"
    assert os.lstat(_folder(data) / seg.file_name).st_ino != before.st_ino
    assert _count(seg, _KEY) == 5
    assert at_rest_state.plaintext_pins(data / _MAIN) == {}
    assert at_rest_state.retired_entry_names(data / _MAIN) == frozenset()
    st = at_rest_state.status(data / _MAIN)
    assert encrypt_segments.store_name(seg.seg_no) not in st["pending"]


def test_a_part_that_cannot_be_opened_refuses_the_whole_run_nothing_touched(data):
    seg = _part(data)
    (_folder(data) / seg.file_name).write_bytes(b"not a database at all" * 10)
    with pytest.raises(encrypt_tool.EncryptToolError, match=f"Part {seg.seg_no} of your library could not be opened"):
        encrypt_tool.encrypt_all(_KEY)
    assert is_encrypted_file(data / _MAIN) is False
    assert at_rest_state.plaintext_pins(data / _MAIN) == {}


def test_switch_off_with_parts_refuses_before_anything(data, monkeypatch):
    _part(data)
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", False)
    with pytest.raises(encrypt_tool.EncryptToolError, match="cannot encrypt the other parts yet"):
        encrypt_tool.encrypt_all(_KEY)
    assert is_encrypted_file(data / _MAIN) is False


def test_an_import_writing_refuses(data):
    _part(data)
    segment_write._BULK_LOADING.add(99)
    with pytest.raises(encrypt_tool.EncryptToolError, match="An import is writing"):
        encrypt_tool.encrypt_all(_KEY)
    assert is_encrypted_file(data / _MAIN) is False


def test_a_part_that_fails_stays_plaintext_pinned_pending_and_the_same_encrypt_finishes_it(data, monkeypatch):
    seg = _part(data)
    real = segment_open.rewrite_segment

    def boom(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(segment_open, "rewrite_segment", boom)
    with pytest.raises(encrypt_tool.EncryptPartial) as partial:
        encrypt_tool.encrypt_all(_KEY)
    name = encrypt_segments.store_name(seg.seg_no)
    assert name in partial.value.pending
    assert is_encrypted_file(data / _MAIN) is True
    assert is_encrypted_file(_folder(data) / seg.file_name) is False
    pin = at_rest_state.plaintext_pins(data / _MAIN)[seg.file_name]
    assert pin == segment_open._identity_of_name(_folder(data) / seg.file_name)
    # beside the encrypted shared file the plaintext part is refused unless read through its pin
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(seg, key=_KEY)
    from src.database import connect as connect_mod

    monkeypatch.setattr(connect_mod, "get_passphrase", lambda: _KEY)
    assert name in at_rest_state.status(data / _MAIN)["pending"]
    monkeypatch.setattr(segment_open, "rewrite_segment", real)
    encrypt_tool.encrypt_all(_KEY)
    assert is_encrypted_file(_folder(data) / seg.file_name) is True
    assert _names(data) == [seg.file_name]
    assert at_rest_state.plaintext_pins(data / _MAIN) == {}
    assert name not in at_rest_state.status(data / _MAIN)["pending"]


def _stop_after_library(monkeypatch):
    monkeypatch.setattr(segment_open, "rewrite_segment", lambda *a, **k: (_ for _ in ()).throw(OSError("stop")))
    with pytest.raises(encrypt_tool.EncryptPartial):
        encrypt_tool.encrypt_all(_KEY)
    monkeypatch.undo()


def _redo_fixture(monkeypatch, d: Path):
    monkeypatch.setenv("OO_DATA_DIR", str(d))
    monkeypatch.setattr("src.paths.data_dir", lambda: d)
    monkeypatch.setattr(unlock, "main_db_path", lambda **_: d / _MAIN)
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "start_background_open", lambda *a, **k: None)

    @contextmanager
    def window(_enc_tmp):
        yield

    monkeypatch.setattr(encrypt_tool, "_library_window", window)
    monkeypatch.setattr(encrypt_tool, "dispose_lane_engines", lambda: None)


def test_a_plaintext_file_put_at_a_part_s_name_is_never_adopted(data, monkeypatch):
    seg = _part(data)
    _stop_after_library(monkeypatch)
    _redo_fixture(monkeypatch, data)
    p = _folder(data) / seg.file_name
    planted = _folder(data) / "planted"
    planted.write_bytes(p.read_bytes())
    os.replace(planted, p)  # same bytes, another inode: not the pinned file
    with pytest.raises(encrypt_tool.EncryptPartial) as partial:
        encrypt_tool.encrypt_all(_KEY)
    assert encrypt_segments.store_name(seg.seg_no) in partial.value.pending
    assert is_encrypted_file(p) is False


def test_a_file_reusing_the_pinned_inode_or_edited_in_place_is_never_adopted(data, monkeypatch):
    seg = _part(data)
    _stop_after_library(monkeypatch)
    _redo_fixture(monkeypatch, data)
    p = _folder(data) / seg.file_name
    with open(p, "r+b") as f:  # same inode (as a reused inode would be), other content
        f.seek(4096 * 2)
        f.write(b"planted")
    with pytest.raises(encrypt_tool.EncryptPartial):
        encrypt_tool.encrypt_all(_KEY)
    assert is_encrypted_file(p) is False


def test_a_pin_forged_into_the_at_rest_record_is_not_trusted(data, monkeypatch):
    seg = _part(data)
    _stop_after_library(monkeypatch)
    _redo_fixture(monkeypatch, data)
    p = _folder(data) / seg.file_name
    planted = _folder(data) / "planted"
    planted.write_bytes(p.read_bytes())
    os.replace(planted, p)
    ident = segment_open._identity_of_name(p)
    assert at_rest_state.note_pins(data / _MAIN, {seg.file_name: ident})  # the attacker rewrites the record's copy
    with pytest.raises(encrypt_tool.EncryptPartial):
        encrypt_tool.encrypt_all(_KEY)
    assert is_encrypted_file(p) is False, "the library's own pin decides, never the record"


def test_a_resume_skips_a_part_it_cannot_read_and_finishes_the_others(data, monkeypatch):
    one, two = _part(data), _part(data)
    _stop_after_library(monkeypatch)
    _redo_fixture(monkeypatch, data)
    p = _folder(data) / one.file_name
    planted = _folder(data) / "planted"
    planted.write_bytes(p.read_bytes())
    os.replace(planted, p)
    with pytest.raises(encrypt_tool.EncryptPartial) as partial:
        encrypt_tool.encrypt_all(_KEY)
    assert partial.value.pending == [encrypt_segments.store_name(one.seg_no)]
    assert is_encrypted_file(_folder(data) / two.file_name) is True


def test_a_new_file_that_does_not_open_with_the_key_is_put_aside_and_the_plaintext_put_back(data, monkeypatch):
    seg = _part(data)
    real_open = segment_open.open_segment
    calls = {"keyed": 0}

    def flaky(s, *, key=None, plaintext_pin=None):
        import inspect

        step4 = inspect.stack()[1].function == "_one" and key == _KEY and plaintext_pin is None
        if step4 and calls["keyed"] == 0:
            calls["keyed"] += 1
            raise segment_open.SegmentUnavailable(s.seg_no, "unreadable")
        return real_open(s, key=key, plaintext_pin=plaintext_pin)

    monkeypatch.setattr(segment_open, "open_segment", flaky)
    with pytest.raises(encrypt_tool.EncryptPartial):
        encrypt_tool.encrypt_all(_KEY)
    assert is_encrypted_file(_folder(data) / seg.file_name) is False, "the plaintext is back at the name"
    assert not [n for n in _names(data) if ".old-" in n]
    assert segment_open.sweep_rewrite_leftovers() == 1  # the unproven new file goes
    encrypt_tool.encrypt_all(_KEY)
    assert is_encrypted_file(_folder(data) / seg.file_name) is True and _names(data) == [seg.file_name]


def test_a_crash_mid_overwrite_leaves_it_pending_and_the_finish_overwrites_it_whole(data, monkeypatch):
    seg = _part(data)

    def half(retired, pin):
        path = _folder(data) / retired
        with open(path, "r+b") as f:
            f.write(b"\0" * 4096)  # the first page zeroed, the rest still plaintext; then the process dies
        return "untouched"

    monkeypatch.setattr(segment_open, "erase_retired", half)
    with pytest.raises(encrypt_tool.EncryptPartial) as partial:
        encrypt_tool.encrypt_all(_KEY)
    name = encrypt_segments.store_name(seg.seg_no)
    assert name in partial.value.pending
    monkeypatch.undo()
    _redo_fixture(monkeypatch, data)
    from src.database import connect as connect_mod

    monkeypatch.setattr(connect_mod, "get_passphrase", lambda: _KEY)
    assert name in at_rest_state.status(data / _MAIN)["pending"], "never complete while a copy may hold plaintext"
    encrypt_tool.encrypt_all(_KEY)
    assert _names(data) == [seg.file_name]
    assert name not in at_rest_state.status(data / _MAIN)["pending"]


def test_a_crash_before_the_swap_records_its_copy_is_still_overwritten(data, monkeypatch):
    seg = _part(data)
    monkeypatch.setattr(segment_open, "_note_retired", lambda *a, **k: False)
    monkeypatch.setattr(segment_open, "erase_retired", lambda *a, **k: "untouched")
    with pytest.raises(encrypt_tool.EncryptPartial):
        encrypt_tool.encrypt_all(_KEY)
    assert len([n for n in _names(data) if ".old-" in n]) == 1
    monkeypatch.undo()
    _redo_fixture(monkeypatch, data)
    encrypt_tool.encrypt_all(_KEY)
    assert _names(data) == [seg.file_name]


def test_a_crash_between_the_two_renames_is_rolled_back_at_start(data, monkeypatch):
    seg = _part(data)
    real_rename = segment_open._rename
    calls: list[str] = []

    def crash_on_second(old, new, dfd, folder):
        calls.append(new)
        if len(calls) == 2:
            raise KeyboardInterrupt  # the process dies between the retire rename and the install rename
        return real_rename(old, new, dfd, folder)

    monkeypatch.setattr(segment_open, "_rename", crash_on_second)
    with pytest.raises(KeyboardInterrupt):
        encrypt_tool.encrypt_all(_KEY)
    monkeypatch.setattr(segment_open, "_rename", real_rename)
    assert not (_folder(data) / seg.file_name).exists()
    olds = [n for n in _names(data) if ".old-" in n]
    assert len(olds) == 1
    assert segment_open.recover_interrupted_encrypt() == 1
    assert is_encrypted_file(_folder(data) / seg.file_name) is False
    assert segment_open.sweep_rewrite_leftovers() >= 1
    assert _names(data) == [seg.file_name]
    encrypt_tool.encrypt_all(_KEY)  # the same encrypt finishes it
    assert is_encrypted_file(_folder(data) / seg.file_name) is True and _names(data) == [seg.file_name]


def test_a_crash_after_the_swap_leaves_a_recorded_copy_the_start_removes(data, monkeypatch):
    seg = _part(data)
    real = segment_open.erase_retired
    monkeypatch.setattr(segment_open, "erase_retired", lambda *a, **k: "untouched")  # dies before step 5
    with pytest.raises(encrypt_tool.EncryptPartial):
        encrypt_tool.encrypt_all(_KEY)
    olds = [n for n in _names(data) if ".old-" in n]
    assert len(olds) == 1 and olds[0] in at_rest_state.retired_entry_names(data / _MAIN)
    monkeypatch.setattr(segment_open, "erase_retired", real)
    from types import SimpleNamespace

    ident = segment_open._name_identity(seg)
    sset = SimpleNamespace(segments=[seg], opened=lambda: [seg.seg_no], opened_from=lambda n: ident)
    assert segment_open.sweep_retired_copies(sset) == 1
    assert _names(data) == [seg.file_name]
    assert at_rest_state.plaintext_pins(data / _MAIN) == {}, "the pin of the removed plaintext goes with it"


def test_the_key_is_in_no_file(data):
    _part(data)
    encrypt_tool.encrypt_all(_KEY)
    for root, _dirs, files in os.walk(data):
        for f in files:
            assert _KEY.encode() not in (Path(root) / f).read_bytes(), f


def test_status_names_a_plaintext_part_beside_an_encrypted_library(data):
    seg = _part(data)
    assert encrypt_segments.plaintext_parts(data / _MAIN) == [encrypt_segments.store_name(seg.seg_no)]
    assert encrypt_tool._store_label(encrypt_segments.store_name(3)) == "Library part 3"


def test_registry_reads_only_the_parts_that_hold_articles(data):
    seg = _part(data)
    con = _shared(data)
    try:
        assert [s.seg_no for s in segment_open.SegmentSet.wanted(sg.registry(con))] == [seg.seg_no]
    finally:
        con.close()


def test_a_completed_swap_s_copy_is_never_brought_back_when_the_part_goes_missing(data, monkeypatch):
    seg = _part(data)
    monkeypatch.setattr(segment_open, "erase_retired", lambda *a, **k: "untouched")
    with pytest.raises(encrypt_tool.EncryptPartial):
        encrypt_tool.encrypt_all(_KEY)
    monkeypatch.undo()
    _redo_fixture(monkeypatch, data)
    os.unlink(_folder(data) / seg.file_name)  # the encrypted part disappears for another reason
    assert segment_open.recover_interrupted_encrypt() == 0, "no .rw- copy beside it and the swap recorded it: left, listed"
    assert not (_folder(data) / seg.file_name).exists()


def test_the_library_s_own_pins_go_once_every_part_is_done(data):
    _part(data)
    encrypt_tool.encrypt_all(_KEY)
    assert encrypt_segments._shared_pins(data / _MAIN, _KEY) == {}


def test_a_record_that_cannot_hold_the_pins_refuses_before_anything(data, monkeypatch):
    _part(data)
    monkeypatch.setattr(at_rest_state, "note_pins", lambda *a, **k: False)
    with pytest.raises(encrypt_tool.EncryptToolError, match="at-rest record could not be written"):
        encrypt_tool.encrypt_all(_KEY)
    assert is_encrypted_file(data / _MAIN) is False


def test_a_registry_that_cannot_be_read_refuses_with_fixed_words(data, monkeypatch):
    _part(data)
    monkeypatch.setattr(encrypt_segments, "_registry", lambda *a, **k: (_ for _ in ()).throw(sqlite3.DatabaseError("x")))
    with pytest.raises(encrypt_tool.EncryptToolError, match="list of your library's parts could not be read"):
        encrypt_tool.encrypt_all(_KEY)
    assert is_encrypted_file(data / _MAIN) is False


def test_any_earlier_copy_keeps_the_library_pending_whatever_its_header_and_record_say(data, monkeypatch):
    seg = _part(data)
    encrypt_tool.encrypt_all(_KEY)
    old = _folder(data) / (seg.file_name + ".old-0123456789abcdef")
    old.write_bytes(b"\0" * 8192)  # zero head (a half-overwritten copy), no record pin
    from src.database import connect as connect_mod

    monkeypatch.setattr(connect_mod, "get_passphrase", lambda: _KEY)
    name = encrypt_segments.store_name(seg.seg_no)
    assert name in at_rest_state.status(data / _MAIN)["pending"]
    with pytest.raises(encrypt_tool.EncryptPartial) as partial:
        encrypt_tool.encrypt_all(_KEY)
    assert "Settings > Storage" in str(partial.value)
    assert old.exists(), "an unpinned earlier copy is the person's to delete (R1042)"


def test_a_crash_inside_the_undo_is_finished_at_start(data, monkeypatch):
    seg = _part(data)
    real_open = segment_open.open_segment
    real_rename = segment_open._rename

    def fail_step4(s, *, key=None, plaintext_pin=None):
        import inspect

        if inspect.stack()[1].function == "_one" and key == _KEY and plaintext_pin is None:
            raise segment_open.SegmentUnavailable(s.seg_no, "unreadable")
        return real_open(s, key=key, plaintext_pin=plaintext_pin)

    def die_on_put_back(old, new, dfd, folder):
        if ".old-" in old:
            raise KeyboardInterrupt
        return real_rename(old, new, dfd, folder)

    monkeypatch.setattr(segment_open, "open_segment", fail_step4)
    monkeypatch.setattr(segment_open, "_rename", lambda o, n, d, f: (
        die_on_put_back(o, n, d, f) if ".rw-" not in o and ".old-" in o and n.endswith(".db") else real_rename(o, n, d, f)))
    with pytest.raises(KeyboardInterrupt):
        encrypt_tool.encrypt_all(_KEY)
    monkeypatch.undo()
    _redo_fixture(monkeypatch, data)
    assert not (_folder(data) / seg.file_name).exists()
    assert segment_open.recover_interrupted_encrypt() == 1
    assert is_encrypted_file(_folder(data) / seg.file_name) is False
