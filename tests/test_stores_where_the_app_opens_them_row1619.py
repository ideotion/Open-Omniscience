"""Row 1619: the library kept in another folder than the data folder. Encryption, its status, the finish at the next unlock, the backup's
check and the list of unencrypted files all look at the source stores where the app opens them."""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

import pytest

import src.api.unlock as unlock_mod
from src.backup import inventory, lane_merge
from src.database import at_rest_state, encrypt_segments, encrypt_tool, segment_open
from src.database import connect as connect_mod
from src.database.connect import is_encrypted_file
from src.database.writer import write_gate
from src.safety import leftovers
from src.versioned import store
from src.versioned.lanes import all_lanes
from tests.os_scope import scope_os, scope_os_path

KEY = "a-long-enough-passphrase-for-row-1619"
LANES = [spec.filename for spec in all_lanes()]
STAMP = "20261224T101112Z"


def _sqlite(path: Path, value: str = "saved") -> Path:
    c = sqlite3.connect(str(path))
    c.execute("CREATE TABLE notes(x TEXT)")
    c.execute("INSERT INTO notes VALUES (?)", (value,))
    c.commit()
    c.close()
    return path


def _value(path: Path) -> str:
    c = connect_mod.connect(path, key=KEY, check_same_thread=False)
    try:
        return c.execute("SELECT x FROM notes").fetchone()[0]
    finally:
        c.close()


def _point_at(mp, root: Path, held: list) -> tuple[Path, Path]:
    data, main = root / "data", root / "elsewhere" / "library.db"
    mp.setenv("OO_DATA_DIR", str(data))
    mp.setattr(unlock_mod, "main_db_path", lambda **_kw: main)
    mp.setattr(connect_mod, "get_passphrase", lambda: held[0])
    at_rest_state._probed.clear()
    return data, main


def _fill(root: Path) -> None:
    (root / "data").mkdir()
    (root / "elsewhere").mkdir()
    _sqlite(root / "elsewhere" / "library.db")
    for name in ("custody_log.db", "anchors.db", *LANES):
        _sqlite(root / "data" / name, name)


@pytest.fixture(autouse=True)
def _clean_gate():
    write_gate._reset_for_tests()
    yield
    write_gate._reset_for_tests()


@pytest.fixture()
def plain(tmp_path, monkeypatch):
    """``(data folder, library, held key)``: a library in a folder of its own, every other store in the data folder, all unencrypted."""
    held: list[str | None] = [None]
    _fill(tmp_path)
    return *_point_at(monkeypatch, tmp_path, held), held


def _encrypt(held) -> dict:
    return encrypt_tool.encrypt_all(KEY, on_library_encrypted=lambda: held.__setitem__(0, KEY))


@pytest.fixture(scope="module")
def encrypted_once(tmp_path_factory):
    """The same after one encryption, with somebody else's files beside the library (each store's key takes time to make)."""
    root = tmp_path_factory.mktemp("row1619")
    _fill(root)
    _sqlite(root / "elsewhere" / "law.db", "somebody else's")
    _sqlite(root / "elsewhere" / f"pre-encrypt-{STAMP}-osm.db")
    held: list[str | None] = [None]
    with pytest.MonkeyPatch.context() as mp:
        _point_at(mp, root, held)
        _encrypt(held)
    return root


@pytest.fixture()
def home(encrypted_once, tmp_path, monkeypatch):
    shutil.copytree(encrypted_once, tmp_path, dirs_exist_ok=True)
    held: list[str | None] = [KEY]
    data, main = _point_at(monkeypatch, tmp_path, held)
    assert at_rest_state.prove_corpus(KEY)  # as the unlock does: the record's entry names the file this one is a copy of
    return data, main, held


def _states() -> dict[str, str]:
    return {r["store"]: r["state"] for r in at_rest_state.status()["stores"]}


def test_every_store_is_listed_where_the_app_opens_it(plain):
    data, main, _held = plain
    rows = dict(at_rest_state.stores())
    assert rows["corpus"] == main and rows["custody"] == data / "custody_log.db" and rows["anchors"] == data / "anchors.db"
    for spec in all_lanes():
        assert rows[f"lane:{spec.kind}"] == store.lane_path(spec.kind) == data / spec.filename
    assert store._corpus_path() == main


def test_an_encryption_covers_the_source_stores_in_the_data_folder(home):
    data, main, _held = home
    for path in (main, data / "custody_log.db", data / "anchors.db", *(data / n for n in LANES)):
        assert is_encrypted_file(path) is True, path.name
    assert [_value(data / n) for n in LANES] == LANES
    st = at_rest_state.status()
    assert st["complete"] is True and st["pending"] == []


def test_a_store_left_behind_is_pending_and_finished_at_the_next_unlock(home):
    data, _main, _held = home
    for n in LANES:  # as an earlier version left them
        (data / n).unlink()
        _sqlite(data / n, n)
    st = at_rest_state.status()
    assert st["complete"] is False and st["pending"] == [f"lane:{s.kind}" for s in all_lanes()]
    assert at_rest_state.finish_pending(KEY) == {"finished": st["pending"], "still_pending": []}
    assert at_rest_state.status()["complete"] is True
    assert [_value(data / n) for n in LANES] == LANES


def test_a_store_that_cannot_be_encrypted_keeps_its_file_and_is_tried_again(home, monkeypatch):
    data, _main, _held = home
    real = encrypt_tool.encrypt_database
    (data / "law.db").unlink()
    before = _sqlite(data / "law.db", "law.db").read_bytes()

    def _fails(*_a, **_kw):
        raise OSError("no")

    monkeypatch.setattr(encrypt_tool, "encrypt_database", _fails)
    assert at_rest_state.finish_pending(KEY)["still_pending"] == ["lane:law"]
    st = at_rest_state.status()
    assert st["complete"] is False and _states()["lane:law"] == "plaintext" and (data / "law.db").read_bytes() == before
    monkeypatch.setattr(encrypt_tool, "encrypt_database", real)
    assert at_rest_state.finish_pending(KEY)["finished"] == ["lane:law"]
    assert at_rest_state.status()["complete"] is True


def test_the_copy_an_encryption_keeps_is_listed_and_can_be_erased(home):
    data, _main, _held = home
    listed = {f["name"]: f for f in leftovers.find()["files"]}
    mine = [n for n in listed if n.startswith("pre-encrypt-") and n.endswith("-wiki.db")]
    assert len(mine) == 1 and listed[mine[0]]["place"] == "data"
    assert any(n.endswith("-library.db") for n in listed)  # and the library's own copy, in the other folder
    f = listed[mine[0]]
    got = leftovers.erase(f["place"], f["name"], f["id"], lambda: [])
    assert got["removed"] is True and got.get("overwritten") is not False, got
    assert not (data / mine[0]).exists() and _value(data / "wiki.db") == "wiki.db"


def test_a_file_with_a_stores_name_beside_the_library_is_named_and_never_touched(home):
    _data, main, _held = home
    other, copy = main.parent / "law.db", main.parent / f"pre-encrypt-{STAMP}-osm.db"
    c = sqlite3.connect(other)
    assert c.execute("SELECT x FROM notes").fetchone()[0] == "somebody else's"
    c.close()
    st = at_rest_state.status()
    assert st["beside_library"] == ["law.db", copy.name] and st["complete"] is True
    assert copy.name not in st["plaintext_snapshots"]
    assert not {"law.db", copy.name} & {f["name"] for f in leftovers.find()["files"]}
    assert unlock_mod.doctor()["at_rest"]["beside_library"] == st["beside_library"]


def test_nothing_is_named_beside_a_library_in_the_data_folder(plain, monkeypatch):
    data, _main, _held = plain
    main = _sqlite(data / "library.db")
    monkeypatch.setattr(unlock_mod, "main_db_path", lambda **_kw: main)
    _sqlite(data / f"pre-encrypt-{STAMP}-osm.db")
    assert at_rest_state.beside_library() == []


def test_a_backup_never_copies_an_unencrypted_store_beside_an_encrypted_library(home, tmp_path):
    data, _main, _held = home
    assert inventory._library_encrypted() is True
    (data / "wiki.db").unlink()
    _sqlite(data / "wiki.db")
    with pytest.raises(store.PlaintextLaneRefused):
        lane_merge.snapshot_lane_for_backup("wiki", tmp_path / "out" / "wiki.db")
    assert not (tmp_path / "out" / "wiki.db").exists()


def test_the_record_of_a_store_is_the_librarys_and_goes_when_the_store_is_replaced(home):
    data, main, _held = home
    assert "lane:wiki" in at_rest_state.read_record()["stores"] and (main.parent / at_rest_state.RECORD_NAME).exists()
    assert not (data / at_rest_state.RECORD_NAME).exists()
    at_rest_state.forget("lane:wiki", data / "wiki.db")
    assert "lane:wiki" not in at_rest_state.read_record()["stores"]


def test_the_librarys_parts_are_looked_for_where_the_app_opens_them(plain):
    data, main, _held = plain
    parts = data / at_rest_state.SEGMENT_DIR
    parts.mkdir()
    _sqlite(parts / "seg-1.db")
    assert segment_open.corpus_folder() == parts
    assert encrypt_segments.plaintext_parts(main) == [encrypt_segments.store_name(1)]
    assert encrypt_segments.parts_may_hold_plaintext(main) is True
    shutil.rmtree(parts)
    (main.parent / at_rest_state.SEGMENT_DIR).mkdir()
    _sqlite(main.parent / at_rest_state.SEGMENT_DIR / "seg-1.db")  # not a part the app opens
    assert encrypt_segments.parts_may_hold_plaintext(main) is False


def test_the_backups_check_reads_the_parts_in_the_data_folder(home):
    data, _main, _held = home
    parts = data / at_rest_state.SEGMENT_DIR
    parts.mkdir()
    assert inventory._library_encrypted() is True
    _sqlite(parts / "seg-1.db")
    assert inventory._library_encrypted() is False
    assert at_rest_state.status()["pending"] == [encrypt_segments.store_name(1)]


def test_what_an_older_setup_left_beside_the_library_is_named_too(home):
    _data, main, _held = home
    parts = main.parent / at_rest_state.SEGMENT_DIR
    parts.mkdir()
    _sqlite(parts / "seg-1.db")
    _sqlite(parts / "seg-2.db.old-0123456789abcdef")
    left = ["corpus/seg-1.db", "corpus/seg-2.db.old-0123456789abcdef", "custody_log.db", f"law.db.replaced-{STAMP}"]
    for n in left[2:]:
        _sqlite(main.parent / n)
    st = at_rest_state.status()
    assert sorted(st["beside_library"]) == sorted(["law.db", f"pre-encrypt-{STAMP}-osm.db", *left])
    assert st["complete"] is True and f"law.db.replaced-{STAMP}" not in st["plaintext_snapshots"]


def _link(at: Path, to: Path, *, folder: bool = False) -> None:
    try:
        at.symlink_to(to, target_is_directory=folder)
    except OSError:
        pytest.skip("links cannot be made here")


def test_a_store_of_the_app_is_never_called_unused_when_its_folder_has_two_paths(plain, tmp_path, monkeypatch):
    data, _main, _held = plain
    main = _sqlite(data / "library.db")
    _sqlite(data / f"pre-encrypt-{STAMP}-wiki.db")
    (data / at_rest_state.SEGMENT_DIR).mkdir()
    _sqlite(data / at_rest_state.SEGMENT_DIR / "seg-1.db")
    other_path = tmp_path / "second-path"
    _link(other_path, data, folder=True)
    scope_os_path(monkeypatch, at_rest_state, realpath=os.path.abspath)  # as for a folder mounted twice: the paths alone cannot tell
    monkeypatch.setattr(unlock_mod, "main_db_path", lambda **_kw: other_path / main.name)
    assert at_rest_state.beside_library() == []


def test_a_linked_store_beside_the_library_is_the_apps_and_the_other_files_are_still_named(plain):
    data, main, _held = plain
    real = main.parent / "wiki.db"
    os.replace(data / "wiki.db", real)
    _link(data / "wiki.db", real)
    _sqlite(main.parent / f"pre-encrypt-{STAMP}-wiki.db")  # beside the store's real file: the app's own copy
    _sqlite(main.parent / "osm.db")
    st = at_rest_state.status()
    assert st["beside_library"] == ["osm.db"] and f"pre-encrypt-{STAMP}-wiki.db" in st["plaintext_snapshots"]


def test_the_copy_of_a_library_named_like_a_store_is_the_librarys(plain, monkeypatch):
    _data, main, _held = plain
    named = _sqlite(main.parent / "wiki.db")
    copy = _sqlite(main.parent / f"pre-encrypt-{STAMP}-wiki.db")
    monkeypatch.setattr(unlock_mod, "main_db_path", lambda **_kw: named)
    st = at_rest_state.status()
    assert st["beside_library"] == [] and copy.name in st["plaintext_snapshots"]


def test_the_apps_own_copy_stays_listed_beside_one_of_the_same_name(home):
    data, main, _held = home
    mine = next(p for p in data.glob("pre-encrypt-*-wiki.db"))
    shutil.copy(mine, main.parent / mine.name)
    st = at_rest_state.status()
    assert mine.name in st["beside_library"] and mine.name in st["plaintext_snapshots"]


def test_forgetting_a_store_never_fails_when_the_data_folder_is_gone(home, monkeypatch):
    from src import paths

    data, _main, _held = home

    def _gone():
        raise paths.DataFolderErased()

    monkeypatch.setattr(paths, "data_dir", _gone)
    at_rest_state.forget("lane:wiki", data / "wiki.db")


def test_only_unencrypted_files_are_named_and_not_without_end(home, monkeypatch):
    data, main, _held = home
    parts = main.parent / at_rest_state.SEGMENT_DIR
    parts.mkdir()
    for at in (main.parent / "medical.db", parts / "seg-1.db"):
        shutil.copy(data / "wiki.db", at)
    assert at_rest_state.beside_library() == ["law.db", f"pre-encrypt-{STAMP}-osm.db"]
    monkeypatch.setattr(at_rest_state, "MAX_BESIDE", 1)
    assert at_rest_state.beside_library() == ["law.db", "…"]  # the cut is said


def test_a_store_is_named_before_the_library_parts(home):
    _data, main, _held = home
    (main.parent / at_rest_state.SEGMENT_DIR).mkdir()
    _sqlite(main.parent / at_rest_state.SEGMENT_DIR / "seg-1.db")
    _sqlite(main.parent / "wiki.db")
    assert at_rest_state.beside_library() == ["law.db", "wiki.db", f"pre-encrypt-{STAMP}-osm.db", "corpus/seg-1.db"]


def test_two_paths_are_one_file_by_identity_and_when_there_is_none(tmp_path, monkeypatch):
    a, b, other = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    a.write_bytes(b"1")
    other.write_bytes(b"1")
    try:
        os.link(a, b)
    except OSError:
        pytest.skip("hard links cannot be made here")
    assert at_rest_state._one_file(a, b) and not at_rest_state._one_file(a, other) and not at_rest_state._one_file(a, tmp_path / "none")

    class _Stat:
        st_dev, st_ino = 1, 0

    scope_os(monkeypatch, at_rest_state, stat=lambda *_a, **_k: _Stat())
    assert at_rest_state._one_file(a, other)  # a file system with no file identity: never called unused
