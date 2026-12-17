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


def test_a_plaintext_file_put_at_a_part_s_name_is_never_adopted(data, monkeypatch):
    seg = _part(data)
    monkeypatch.setattr(segment_open, "rewrite_segment", lambda *a, **k: (_ for _ in ()).throw(OSError("stop")))
    with pytest.raises(encrypt_tool.EncryptPartial):
        encrypt_tool.encrypt_all(_KEY)
    p = _folder(data) / seg.file_name
    planted = _folder(data) / "planted"
    planted.write_bytes(p.read_bytes())
    os.replace(planted, p)  # same bytes, another inode: not the pinned file
    with pytest.raises(encrypt_tool.EncryptToolError, match=f"Part {seg.seg_no} of your library could not be opened"):
        encrypt_tool.encrypt_all(_KEY)
    assert is_encrypted_file(p) is False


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
