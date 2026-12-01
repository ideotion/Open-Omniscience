"""R854 (R826 stage 4d, docket row 409): a segment torn by a power cut beside its hot journal is confirmed on a rolled-back
COPY in ``<data>/corpus/recovery`` before the real file is rolled back. The copy is checked (identity, counters, generation,
``quick_check``), then removed (page 1 and the journal header overwritten, synced, unlinked) on success and on failure; a
copy that fails leaves the real file and its journal byte-identical; a leftover copy is swept at unlock, never used; the
names are exactly the ones the erase sweeps (#2443)."""
from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import threading
from pathlib import Path

import pytest

from src.database import segment_open, segment_write
from src.database import segments as sg
from src.safety import crypto_erase
from tests import test_segment_write as _w
from tests.os_scope import scope_os

# The writer tests' fixtures and helpers, shared rather than copied.
data, shared, _no_writer_left = _w.data, _w.shared, _w._no_writer_left
_PW, _row, sqlcipher_only = _w._PW, _w._row, _w.sqlcipher_only

# Row 470: the recovery runs on Windows too, so these tests run there; only making a symbolic link is left to POSIX,
# because Windows allows it only with administrator rights or developer mode. Windows' own refusal of links and junctions
# is tested by test_a_junction_or_a_link_is_never_a_folder_or_a_file_here and
# test_by_path_a_data_folder_under_a_junction_or_on_fat_makes_no_copy.
needs_symlinks = pytest.mark.skipif(os.name != "posix", reason="making a symbolic link needs administrator rights on Windows")
PAGE = segment_open.SEGMENT_PAGE_SIZE
_REAL_MODE = segment_open._recovery_mode


@pytest.fixture(autouse=True, params=["fd", "path"])
def recovery_mode(request, monkeypatch):
    """Row 470: every test runs with the folder held by a descriptor (POSIX) and again reached BY PATH, its identity checked
    before each step, as Windows does (R855 (3)). On Windows itself the path is the one there is."""
    if request.param == "path":
        monkeypatch.setattr(segment_open, "_recovery_mode", lambda: "path")
    return request.param


@pytest.fixture(autouse=True)
def _no_remembered_failures():
    segment_open._FAILED_RECOVERIES.clear()
    yield
    segment_open._FAILED_RECOVERIES.clear()


def _keep_open(path) -> int:
    """A read descriptor that still reads the file after its name is unlinked. Windows' ``os.open`` shares no delete, so
    the recovery's own unlink would fail while it is open; there the handle is opened sharing read, write and delete."""
    if os.name != "nt":
        return os.open(path, os.O_RDONLY)
    import _winapi
    import msvcrt

    share = 0x1 | 0x2 | 0x4  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
    handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, share, 0, _winapi.OPEN_EXISTING, 0, 0)
    return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)


def _read_at(fd: int, n: int, offset: int) -> bytes:
    """``os.pread`` where it exists; Windows has none, so seek then read there."""
    if hasattr(os, "pread"):
        return os.pread(fd, n, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, n)


def _committed_next_id(shared, key=None) -> int:
    con = segment_open.open_segment(_row(shared, 1), key=key)
    try:
        return sg.segment_counters(con)[1]
    finally:
        con.close()


def _hot_journal(data: Path, tmp_path: Path, key=None, *, spill: bool = False) -> Path:
    """seg-1.db as a crash inside a write transaction leaves it: the changed pages written, the journal hot beside it."""
    from src.database.connect import connect

    p = data / "corpus" / "seg-1.db"
    con = connect(p, key=key, cipher_page_size=PAGE) if key else sqlite3.connect(p)
    con.isolation_level = None
    con.execute("PRAGMA cache_size = 1")
    con.execute("BEGIN IMMEDIATE")
    con.execute("UPDATE segment_meta SET next_id = next_id + 1000, created_at = hex(randomblob(200000))")
    if spill:  # cache pressure inside the same transaction: the dirty counters page is written out (and journaled first)
        con.execute("CREATE TABLE crash_pressure (x BLOB)")
        con.executemany("INSERT INTO crash_pressure VALUES (randomblob(3000))", [()] * 400)
    db_copy, j_copy = tmp_path / "crash.db", tmp_path / "crash.db-journal"
    shutil.copyfile(p, db_copy)
    shutil.copyfile(f"{p}-journal", j_copy)
    con.execute("ROLLBACK")
    con.close()
    os.replace(db_copy, p)
    os.replace(j_copy, f"{p}-journal")
    assert Path(f"{p}-journal").stat().st_size > 0
    return p


def _tear(p: Path, offset: int, n: int = 512) -> None:
    with open(p, "r+b") as f:
        f.seek(offset)
        f.write(b"\xa5" * n)


def _counters_page(p: Path) -> tuple[int, int]:
    con = sqlite3.connect(f"file:{p}?mode=ro&immutable=1", uri=True)
    try:
        root = int(con.execute("SELECT rootpage FROM sqlite_master WHERE name = 'segment_meta'").fetchone()[0])
        size = int(con.execute("PRAGMA page_size").fetchone()[0])
        return (root - 1) * size, size
    finally:
        con.close()


def _journaled_pages(p: Path) -> list[int]:
    """The page numbers a rollback journal holds: one or more segments, each a header (magic, record count, sector size,
    page size) on a sector boundary, then its records (page number, page, checksum)."""
    import struct

    magic = bytes.fromhex("d9d505f920a163d7")
    j = Path(f"{p}-journal").read_bytes()
    sector, size = struct.unpack(">I", j[20:24])[0], struct.unpack(">I", j[24:28])[0]
    pages, off = [], 0
    while off + 28 <= len(j) and j[off : off + 8] == magic:
        (nrec,) = struct.unpack(">i", j[off + 8 : off + 12])
        off += sector
        for _ in range(nrec if nrec > 0 else (len(j) - off) // (size + 8)):
            if off + 4 + size + 4 > len(j):
                break
            pages.append(struct.unpack(">I", j[off : off + 4])[0])
            off += 4 + size + 4
        off = -(-off // sector) * sector
    return pages


def _files(folder: Path) -> dict[str, bytes]:
    return {x.name: x.read_bytes() for x in sorted(folder.iterdir()) if x.is_file()}


@pytest.fixture()
def seen(monkeypatch):
    """What the recovery folder held at the moment the checked copy was removed: names and modes."""
    got: list[dict] = []
    real = segment_open._remove_copies_of

    def spy(dfd, seg_no):
        folder = segment_open.recovery_folder()
        if folder.exists() and any(folder.iterdir()):
            got.append(
                {
                    "dir_mode": stat.S_IMODE(os.lstat(folder).st_mode),
                    "files": {x.name: stat.S_IMODE(os.lstat(x).st_mode) for x in folder.iterdir()},
                }
            )
        return real(dfd, seg_no)

    monkeypatch.setattr(segment_open, "_remove_copies_of", spy)
    return got


# --- the names: exactly the erase's -------------------------------------------------------------------------------------


def test_the_copy_names_are_exactly_the_ones_the_erase_sweeps():
    assert segment_open.RECOVERY_DIR == crypto_erase.RECOVERY_DIR
    # Row 475 widened the erase to a crashed copy's -wal and -shm too (segment_open's _COPY_LOG_RE): the erase sweeps exactly
    # the names the two segment_open patterns accept between them, and nothing else.
    names = [f"seg-{n}.check.db{s}" for n in (0, 1, 64, 9999, 10000) for s in ("", "-journal", "-wal", "-shm", "-wall", "-shm-x",
                                                                                  "\n", "-journal\n")]
    names += ["seg-01.check.db", "x/seg-1.check.db", "seg-1.db", "recovery", "seg-1.check.db-WAL"]
    for name in names:
        ours = bool(segment_open._COPY_RE.match(name) or segment_open._COPY_LOG_RE.match(name))
        assert bool(crypto_erase._RECOVERY_RE.match(name)) == ours, repr(name)
    for n in (1, 2, 64, 9999):
        for name in segment_open._copy_names(n):
            assert crypto_erase._RECOVERY_RE.match(name), name
            assert segment_open._COPY_RE.match(name), name
    for n in (10000, 123456):
        assert not any(crypto_erase._RECOVERY_RE.match(x) for x in segment_open._copy_names(n))


def test_a_segment_number_the_erase_would_not_sweep_is_never_copied(data, shared, tmp_path, monkeypatch):
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    before = _files(p.parent)
    seg = _row(shared, 1)
    monkeypatch.setattr(segment_open, "_copy_names", lambda n: ("seg-10000.check.db", "seg-10000.check.db-journal"))
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open._confirm_on_a_copy(seg, p, segment_open._identity_of_name(p), None, False)
    assert _files(p.parent) == before and not segment_open.recovery_folder().exists()


# --- a torn segment is recovered ----------------------------------------------------------------------------------------


def test_a_torn_page_one_beside_a_hot_journal_is_recovered_through_a_copy(data, shared, tmp_path, seen):
    segment_write.open_writer(shared).close()
    next_id = _committed_next_id(shared)
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)  # the schema header of page 1, torn by the power cut
    got = segment_open.open_segment(_row(shared, 1))
    try:
        assert sg.segment_counters(got)[1] == next_id, "the committed state, not the crashed write"
    finally:
        got.close()
    assert not Path(f"{p}-journal").exists()
    assert seen and list(seen[0]["files"]) == ["seg-1.check.db"], "rolled back in rollback-journal mode: no -wal, no -shm"
    if os.name == "posix":  # on Windows the folder keeps the data folder's own access rules (R888 (3))
        assert seen[0]["dir_mode"] == 0o700
        assert seen[0]["files"] == {"seg-1.check.db": 0o600}
    assert not segment_open.recovery_folder().exists(), "the copy and its folder are gone after a success"


def test_a_torn_counters_page_beside_a_hot_journal_is_recovered_through_a_copy(data, shared, tmp_path, seen):
    segment_write.open_writer(shared).close()
    next_id = _committed_next_id(shared)
    off, size = _counters_page(data / "corpus" / "seg-1.db")  # where the committed file keeps its counters
    p = _hot_journal(data, tmp_path, spill=True)
    assert off // size + 1 in _journaled_pages(p), "the fixture tears a page the journal holds, as a crash mid-commit leaves it"
    _tear(p, off, size)
    got = segment_open.open_segment(_row(shared, 1))
    try:
        assert sg.segment_counters(got)[1] == next_id
    finally:
        got.close()
    assert seen and not segment_open.recovery_folder().exists()


@sqlcipher_only
def test_an_encrypted_torn_page_one_is_recovered_and_a_wrong_key_rolls_nothing_back(data, shared, tmp_path, monkeypatch):
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: True)
    segment_write.open_writer(shared, key=_PW).close()
    next_id = _committed_next_id(shared, key=_PW)
    p = _hot_journal(data, tmp_path, key=_PW)
    _tear(p, 200)  # page 1's HMAC no longer checks: read as it lies, this is what a wrong passphrase also looks like
    before = _files(p.parent)
    rolled: list[int] = []
    real_roll = segment_open._roll_back_journal
    monkeypatch.setattr(segment_open, "_roll_back_journal", lambda *a: (rolled.append(1), real_roll(*a))[1])
    with pytest.raises(segment_open.SegmentUnavailable) as e:
        segment_open.open_segment(_row(shared, 1), key="not-the-passphrase")
    assert (e.value.reason, e.value.detail) == ("unreadable", "page_1_check_failed") and rolled == [], (
        "a wrong key and a torn page 1 look the same here (R855 (2))")
    with pytest.raises(segment_open.SegmentUnavailable) as e:  # the remembered failure keeps its detail
        segment_open.open_segment(_row(shared, 1), key="not-the-passphrase")
    assert (e.value.reason, e.value.detail) == ("unreadable", "page_1_check_failed")
    assert _files(p.parent) == before and not segment_open.recovery_folder().exists()
    segment_open.close_all()  # a new unlock: the failure this session remembered is forgotten, and the right key tries
    got = segment_open.open_segment(_row(shared, 1), key=_PW)
    try:
        assert sg.segment_counters(got)[1] == next_id
    finally:
        got.close()
    assert rolled == [1] and not segment_open.recovery_folder().exists()


# --- R888: where the copy lives, and what it holds ------------------------------------------------------------------------


def _spy_on_the_copy(monkeypatch) -> list[tuple[Path, bytes, bytes]]:
    """(the copy's path, its bytes and its journal's bytes) at the moment the check opens it, before SQLite rolls it back."""
    import src.database.connect as connect_mod

    got: list[tuple[Path, bytes, bytes]] = []
    real = connect_mod.connect

    def spy(path, *a, **kw):
        if Path(path).name.endswith(segment_open._COPY_SUFFIX):
            got.append((Path(path), Path(path).read_bytes(), Path(f"{path}-journal").read_bytes()))
        return real(path, *a, **kw)

    monkeypatch.setattr(connect_mod, "connect", spy)
    return got


def test_the_recovery_copy_is_made_inside_the_data_folder_never_in_temp_or_the_profile(data, shared, tmp_path, monkeypatch):
    # R888 (1): on Windows the copy has no owner-only access rules of its own, so it must sit where the segment's do: inside
    # the data folder, on the segment's volume (another volume is refused: test_a_copy_is_never_made_on_another_filesystem).
    import tempfile

    elsewhere = tmp_path / "elsewhere"
    temp_dir, home = elsewhere / "temp", elsewhere / "home"
    temp_dir.mkdir(parents=True)
    home.mkdir()
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(var, str(temp_dir))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(tempfile, "tempdir", str(temp_dir))
    assert segment_open.recovery_folder() == data / "corpus" / segment_open.RECOVERY_DIR
    copies = _spy_on_the_copy(monkeypatch)
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    segment_open.open_segment(_row(shared, 1)).close()
    assert [c[0] for c in copies] == [data / "corpus" / segment_open.RECOVERY_DIR / "seg-1.check.db"]
    assert not [x for x in elsewhere.rglob("*") if not x.is_dir()], "nothing written to the temp folder or the profile"


def test_the_copy_is_the_segments_own_bytes_never_a_decrypted_or_rekeyed_form(data, shared, tmp_path, monkeypatch):
    # R888 (2): the copy is a byte copy of the file and its journal, opened with the segment's own key; nothing decrypts,
    # re-keys or exports it, so it is plaintext only when the corpus is.
    copies = _spy_on_the_copy(monkeypatch)
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    torn, journal = p.read_bytes(), Path(f"{p}-journal").read_bytes()
    segment_open.open_segment(_row(shared, 1)).close()
    assert len(copies) == 1 and copies[0][1:] == (torn, journal), "byte for byte the torn file and its journal"


@sqlcipher_only
def test_an_encrypted_segments_copy_is_never_written_in_clear(data, shared, tmp_path, monkeypatch):
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: True)
    copies = _spy_on_the_copy(monkeypatch)
    at_removal: list[bytes] = []
    real_remove = segment_open._remove_copies_of

    def remove(dfd, seg_no):
        c = segment_open.recovery_folder() / "seg-1.check.db"
        if c.exists():
            at_removal.append(c.read_bytes())
        return real_remove(dfd, seg_no)

    monkeypatch.setattr(segment_open, "_remove_copies_of", remove)
    segment_write.open_writer(shared, key=_PW).close()
    p = _hot_journal(data, tmp_path, key=_PW)
    _tear(p, 200)
    torn, journal = p.read_bytes(), Path(f"{p}-journal").read_bytes()
    segment_open.open_segment(_row(shared, 1), key=_PW).close()
    assert len(copies) == 1 and copies[0][1:] == (torn, journal)
    rolled_back = at_removal[-1]
    assert not rolled_back.startswith(b"SQLite format 3\x00"), "the rolled-back copy is still encrypted"
    assert rolled_back[:16] == torn[:16], "the same salt: the same key, never re-keyed"


def test_the_recovery_never_decrypts_rekeys_or_exports_its_copy():
    import inspect

    src = inspect.getsource(segment_open._confirm_on_a_copy).lower()
    for word in ("rekey", "sqlcipher_export", "attach", "vacuum", "backup(", "key=none"):
        assert word not in src, word


# --- row 470's security reads: a copy still there is never taken for a removed one; where by path makes no copy --------


def _when_the_copy_is_there(monkeypatch, act):
    """Runs ``act(copy)`` just before the recovery removes a copy that exists (after its check, before any real rollback)."""
    real = segment_open._remove_copies_of

    def remove(dfd, seg_no):
        copy = segment_open.recovery_folder() / "seg-1.check.db"
        if copy.exists():
            act(copy)
        return real(dfd, seg_no)

    monkeypatch.setattr(segment_open, "_remove_copies_of", remove)


def test_a_copy_given_a_second_name_is_left_and_nothing_is_rolled_back(data, shared, tmp_path, monkeypatch):
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    before = _files(p.parent)
    second = tmp_path / "second-name"
    _when_the_copy_is_there(monkeypatch, lambda copy: second.exists() or os.link(copy, second))
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(_row(shared, 1))
    assert second.exists() and (segment_open.recovery_folder() / "seg-1.check.db").exists(), "left, never unlinked"
    assert _files(p.parent) == before, "a copy that is still there means no rollback of the real file"
    segment_open.close_all()


def test_by_path_a_folder_swapped_before_the_copy_is_removed_rolls_nothing_back(data, shared, tmp_path, monkeypatch,
                                                                                 recovery_mode):
    if recovery_mode != "path":
        pytest.skip("the descriptor holds the folder itself: a swap of the name is never followed")
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    before = _files(p.parent)
    moved = tmp_path / "moved"

    def swap(copy):
        if not moved.exists():
            os.rename(copy.parent, moved)
            os.mkdir(copy.parent, 0o700)

    _when_the_copy_is_there(monkeypatch, swap)
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(_row(shared, 1))
    assert _files(p.parent) == before, "the removal checks the folder again: nothing is rolled back"
    segment_open.close_all()


def test_by_path_a_data_folder_under_a_junction_or_on_fat_makes_no_copy(data, shared, tmp_path, monkeypatch, recovery_mode):
    if recovery_mode != "path":
        pytest.skip("by descriptor, the folder is held itself")
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    before = _files(p.parent)
    for case in ("junction", "fat", "unreadable"):
        segment_open.close_all()
        with monkeypatch.context() as m:
            if case == "junction":
                m.setattr(segment_open, "_redirect_above", lambda folder: True)
            else:
                m.setattr(segment_open, "_RECOVERY_BY_PATH", True)
                m.setattr(segment_open, "_file_system_name", lambda path, c=case: "FAT32" if c == "fat" else None)
            with pytest.raises(segment_open.SegmentUnavailable) as e:
                segment_open.open_segment(_row(shared, 1))
        assert e.value.reason == "recovery_unavailable", case
        assert _files(p.parent) == before and not segment_open.recovery_folder().exists(), case
    segment_open.close_all()
    with monkeypatch.context() as m:  # NTFS (any case) is a volume whose files keep their identity
        m.setattr(segment_open, "_RECOVERY_BY_PATH", True)
        m.setattr(segment_open, "_file_system_name", lambda path: "ntfs")
        segment_open.open_segment(_row(shared, 1)).close()


def test_a_folder_above_that_redirects_is_seen(monkeypatch, tmp_path):
    from types import SimpleNamespace

    target = tmp_path / "a" / "b" / "corpus" / "recovery"
    junction = tmp_path / "a"
    real_lstat = os.lstat

    def lstat(path, *a, **kw):
        if Path(path) == junction:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400, st_reparse_tag=0xA0000003)
        return real_lstat(path, *a, **kw)

    scope_os(monkeypatch, segment_open, lstat=lstat)
    assert segment_open._redirect_above(target) is True
    scope_os(monkeypatch, segment_open, lstat=real_lstat)
    (tmp_path / "a" / "b" / "corpus").mkdir(parents=True)
    assert segment_open._redirect_above(target) is False


# --- a copy that fails leaves the real file untouched -------------------------------------------------------------------


def test_a_copy_that_does_not_recover_leaves_the_real_file_and_journal_byte_identical(data, shared, tmp_path, monkeypatch):
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    j = Path(f"{p}-journal")
    raw = bytearray(j.read_bytes())
    raw[600:] = b"\x5a" * (len(raw) - 600)  # the journal's page records damaged too: SQLite stops its playback there
    j.write_bytes(bytes(raw))
    before = _files(p.parent)
    rolled: list[int] = []
    real_roll = segment_open._roll_back_journal
    monkeypatch.setattr(segment_open, "_roll_back_journal", lambda *a: (rolled.append(1), real_roll(*a))[1])
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(_row(shared, 1))
    assert rolled == [] and _files(p.parent) == before
    assert not segment_open.recovery_folder().exists(), "a failed recovery removes its own copy (R794)"


def test_no_room_for_the_copy_makes_nothing(data, shared, tmp_path, monkeypatch):
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    before = _files(p.parent)
    real_usage = shutil.disk_usage
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(10**9, 10**9, 1024))
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(_row(shared, 1))
    assert _files(p.parent) == before and not segment_open.recovery_folder().exists()
    monkeypatch.setattr(shutil, "disk_usage", real_usage)  # room again: a copy not MADE is never the file's own failure
    got = segment_open.open_segment(_row(shared, 1))
    got.close()


def test_a_copy_that_cannot_be_removed_after_its_check_passed_rolls_nothing_back(data, shared, tmp_path, monkeypatch):
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    before = _files(p.parent)
    rolled: list[int] = []
    monkeypatch.setattr(segment_open, "_roll_back_journal", lambda *a: rolled.append(1))
    real = segment_open._remove_copies_of
    calls: list[int] = []

    def fail_after_check(dfd, seg_no):
        calls.append(1)
        if len(calls) == 2:  # the first call clears leftovers before the copy; the second destroys the checked copy
            raise OSError("no space to overwrite")
        return real(dfd, seg_no)

    monkeypatch.setattr(segment_open, "_remove_copies_of", fail_after_check)
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(_row(shared, 1))
    assert rolled == [] and _files(p.parent) == before, "R854: destroyed first, only then rolled back"


def test_a_check_is_never_run_on_another_file_than_the_copy_written(data, shared, tmp_path, monkeypatch):
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    before = _files(p.parent)
    rolled: list[int] = []
    monkeypatch.setattr(segment_open, "_roll_back_journal", lambda *a: rolled.append(1))
    real = segment_open._copy_through
    monkeypatch.setattr(segment_open, "_copy_through", lambda *a: (real(*a), (0, 0))[1])  # as if the name now led elsewhere
    with pytest.raises(segment_open.SegmentUnavailable) as e:
        segment_open.open_segment(_row(shared, 1))
    assert e.value.reason == "changed_while_opening" and rolled == [] and _files(p.parent) == before
    assert not segment_open.recovery_folder().exists()


@needs_symlinks
def test_a_recovery_folder_that_is_a_link_is_never_followed(data, shared, tmp_path):
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    os.symlink(elsewhere, segment_open.recovery_folder())
    before = _files(p.parent)
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(_row(shared, 1))
    assert _files(p.parent) == before and list(elsewhere.iterdir()) == []


def test_with_the_switch_off_no_copy_is_made(data, shared, tmp_path, monkeypatch):
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    before = _files(p.parent)
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", False)
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(_row(shared, 1))
    assert _files(p.parent) == before and not segment_open.recovery_folder().exists()


# --- a leftover copy (a crash after the copy was checked, before it was removed) ----------------------------------------


def _plant_leftover(data: Path) -> Path:
    folder = segment_open.recovery_folder()
    folder.parent.mkdir(mode=0o700, exist_ok=True)
    folder.mkdir(mode=0o700)
    copy = folder / "seg-1.check.db"
    copy.write_bytes(b"SQLite format 3\x00" + os.urandom(PAGE * 2))
    (folder / "seg-1.check.db-journal").write_bytes(os.urandom(PAGE))
    (folder / "notes.txt").write_bytes(b"not the app's")
    return copy


def test_a_leftover_copy_is_overwritten_then_removed_at_unlock_and_foreign_names_are_left(data, shared):
    copy = _plant_leftover(data)
    page_one = copy.read_bytes()[:PAGE]
    keep = _keep_open(copy)  # still reads the file after the unlink
    try:
        segment_open.start_background_open(lambda: sqlite3.connect(data / "open_omniscience.db", check_same_thread=False))
        assert _read_at(keep, PAGE, 0) != page_one, "page 1 overwritten before the name went (R854 (4))"
    finally:
        os.close(keep)
        segment_open.close_all()
    folder = segment_open.recovery_folder()
    assert sorted(x.name for x in folder.iterdir()) == ["notes.txt"]


def test_the_sweep_makes_nothing_when_there_is_no_folder(data, shared):
    assert segment_open.sweep_recovery_leftovers() == 0
    assert not segment_open.recovery_folder().exists()


def test_a_leftover_copy_is_never_used_the_recovery_starts_again_from_the_real_file(data, shared, tmp_path):
    segment_write.open_writer(shared).close()
    next_id = _committed_next_id(shared)
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    folder = segment_open.recovery_folder()
    folder.mkdir(mode=0o700)
    (folder / "seg-1.check.db").write_bytes(os.urandom(PAGE * 3))  # what a crash between the check and the removal left
    got = segment_open.open_segment(_row(shared, 1))
    try:
        assert sg.segment_counters(got)[1] == next_id
    finally:
        got.close()
    assert not folder.exists()


def test_a_crash_between_the_check_and_the_removal_leaves_a_copy_the_erase_destroys(data, shared, tmp_path, monkeypatch):
    """R854 (8): the copy passed (step 3) and could not be removed (step 4). The real file is NOT rolled back while the copy
    exists (destroyed first, R854), the leftover is never used, and the erase destroys it (R854 (3)) under the name this
    module made it with. The recovery itself, once a copy can go, is pinned by the tests above."""
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    real = segment_open._remove_copies_of
    calls: list[int] = []

    def crash_on_the_removal(dfd, seg_no):
        calls.append(1)
        if len(calls) == 2:  # the first call clears what an earlier run left; the second is step 4
            raise OSError("the power went")
        return real(dfd, seg_no)

    monkeypatch.setattr(segment_open, "_remove_copies_of", crash_on_the_removal)
    before = _files(p.parent)
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(_row(shared, 1))
    assert _files(p.parent) == before, "no rollback while the checked copy still exists"
    folder = segment_open.recovery_folder()
    assert [x.name for x in folder.iterdir()] == ["seg-1.check.db"]
    keep = _keep_open(folder / "seg-1.check.db")
    try:
        page_one = _read_at(keep, PAGE, 0)
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
        assert _read_at(keep, PAGE, 0) != page_one, "the copy's page 1 is destroyed"
    finally:
        os.close(keep)
    if os.name == "posix":
        assert report["corpus_segments"]["recovery_copies"] == 1, report["corpus_segments"]
    # On Windows the erase's steps 5b and 6 rewrite the recovery folder's every byte by path (#2443) and the segment sweep
    # that counts copies is POSIX-only, so the copy is destroyed (page 1 above) but not counted; that count is row 580.
    assert not folder.exists()


# --- the security reads' findings -----------------------------------------------------------------------------------------


def test_a_journal_swapped_in_after_the_copy_passed_is_never_replayed(data, shared, tmp_path, monkeypatch):
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    j = Path(f"{p}-journal")
    real = segment_open._confirm_on_a_copy

    def then_swap(*a):
        real(*a)
        other = tmp_path / "other-journal"
        other.write_bytes(j.read_bytes())
        os.replace(other, j)  # same bytes, another file: not the journal that was checked

    monkeypatch.setattr(segment_open, "_confirm_on_a_copy", then_swap)
    before = _files(p.parent)
    with pytest.raises(segment_open.SegmentUnavailable) as e:
        segment_open.open_segment(_row(shared, 1))
    assert e.value.reason == "changed_while_opening"
    assert p.read_bytes() == before["seg-1.db"], "the real file was never rolled back"


def test_the_unlock_sweep_never_removes_a_copy_a_recovery_is_checking(data, shared, tmp_path, monkeypatch):
    segment_write.open_writer(shared).close()
    next_id = _committed_next_id(shared)
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    swept: list[int] = []
    real_copy = segment_open._copy_through

    def sweep_while_copying(*a):
        written = real_copy(*a)
        t = threading.Thread(target=lambda: swept.append(segment_open.sweep_recovery_leftovers()))
        t.start()  # what an unlock on another thread does in this window
        t.join(10)
        return written

    monkeypatch.setattr(segment_open, "_copy_through", sweep_while_copying)
    got = segment_open.open_segment(_row(shared, 1))
    try:
        assert sg.segment_counters(got)[1] == next_id
    finally:
        got.close()
    assert swept == [0, 0]


def test_a_wal_or_shm_left_beside_a_copy_is_swept_at_unlock(data, shared):
    _plant_leftover(data)
    folder = segment_open.recovery_folder()
    for name in ("seg-1.check.db-wal", "seg-1.check.db-shm"):
        (folder / name).write_bytes(os.urandom(PAGE))
    segment_open.sweep_recovery_leftovers()
    assert sorted(x.name for x in folder.iterdir()) == ["notes.txt"]


def test_a_copy_is_never_made_on_another_filesystem(data, shared, tmp_path, monkeypatch):
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    before = _files(p.parent)
    real_open_folder = segment_open._open_recovery_folder

    def open_folder(create):
        d = real_open_folder(create)
        if d is not None:  # the folder as found reports another device than the segment's
            d.ident = (d.ident[0] + 1, d.ident[1])
        return d

    monkeypatch.setattr(segment_open, "_open_recovery_folder", open_folder)
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(_row(shared, 1))
    assert _files(p.parent) == before and not segment_open.recovery_folder().exists()


def test_a_copy_whose_page_one_cannot_be_overwritten_in_full_is_left_for_the_sweep(data, shared, monkeypatch):
    copy = _plant_leftover(data)
    real_write = os.write
    scope_os(monkeypatch, segment_open, write=lambda fd, b: real_write(fd, b[: len(b) // 2]))
    segment_open.sweep_recovery_leftovers()
    assert copy.exists(), "never unlinked half-overwritten"
    scope_os(monkeypatch, segment_open, write=real_write)
    segment_open.sweep_recovery_leftovers()
    assert not copy.exists()


# --- R855 (Plan's amendments) -----------------------------------------------------------------------------------------


@sqlcipher_only
def test_a_wrong_key_without_a_journal_never_makes_a_copy(data, shared, monkeypatch):
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: True)
    segment_write.open_writer(shared, key=_PW).close()
    copies: list[int] = []
    monkeypatch.setattr(segment_open, "_confirm_on_a_copy", lambda *a: copies.append(1))
    for _ in range(2):
        with pytest.raises(segment_open.SegmentUnavailable) as e:
            segment_open.open_segment(_row(shared, 1), key="not-the-passphrase")
        assert (e.value.reason, e.value.detail) == ("unreadable", "page_1_check_failed")
    assert copies == [] and not segment_open.recovery_folder().exists()


def test_a_failed_recovery_is_not_repeated_on_every_open_this_session(data, shared, tmp_path, monkeypatch):
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    j = Path(f"{p}-journal")
    raw = bytearray(j.read_bytes())
    raw[600:] = b"\x5a" * (len(raw) - 600)
    j.write_bytes(bytes(raw))
    copies: list[int] = []
    real = segment_open._copy_through
    monkeypatch.setattr(segment_open, "_copy_through", lambda *a: (copies.append(1), real(*a))[1])
    for _ in range(3):
        with pytest.raises(segment_open.SegmentUnavailable) as e:
            segment_open.open_segment(_row(shared, 1))
        assert e.value.reason == "unreadable"
    assert len(copies) == 2, "one copy of the file and one of its journal, once"
    segment_open.close_all()
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(_row(shared, 1))
    assert len(copies) == 4, "a new unlock tries once more"
    segment_open.close_all()


def test_where_no_copy_can_be_made_the_reason_says_so_and_the_file_is_untouched(data, shared, tmp_path, monkeypatch):
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    before = _files(p.parent)
    scope_os(monkeypatch, segment_open, supports_dir_fd=set())  # no descriptor-relative calls,
    monkeypatch.setattr(segment_open, "_RECOVERY_BY_PATH", False)  # and not Windows: no copy can be made
    monkeypatch.setattr(segment_open, "_recovery_mode", _REAL_MODE)  # the real answer for this system, whatever the mode
    with pytest.raises(segment_open.SegmentUnavailable) as e:
        segment_open.open_segment(_row(shared, 1))
    monkeypatch.undo()
    assert e.value.reason == "recovery_unavailable"
    assert _files(p.parent) == before and not segment_open.recovery_folder().exists()
    segment_open.close_all()


@sqlcipher_only
def test_the_key_never_reaches_a_log_an_exception_or_a_traceback(data, shared, tmp_path, monkeypatch, caplog):
    """R855 (1): the key goes only through the app's keyed-open helper. Planted, it is searched for in every log record
    (at DEBUG, the level the recovery's failures are logged at), in every exception's text and in its formatted traceback,
    on a recovery that succeeds and on one that fails."""
    import logging
    import traceback

    planted = "PLANTED-key-4d-" + os.urandom(6).hex()
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: True)
    segment_write.open_writer(shared, key=planted).close()
    caplog.set_level(logging.DEBUG)
    seen: list[str] = []
    p = _hot_journal(data, tmp_path, key=planted)
    _tear(p, 200)
    for key in ("not-the-planted-one", planted):
        try:
            segment_open.open_segment(_row(shared, 1), key=key).close()
        except segment_open.SegmentUnavailable as exc:
            seen.append(str(exc))
            seen.append("".join(traceback.format_exception(exc)))
        segment_open.close_all()
    seen.extend(r.getMessage() for r in caplog.records)
    seen.extend(str(r.exc_info) for r in caplog.records if r.exc_info)
    assert seen, "something was logged or raised"
    assert not any(planted in text for text in seen)


# --- row 470: the recovery on Windows, by path ---------------------------------------------------------------------------


def test_the_recovery_mode_is_by_descriptor_on_posix_by_path_on_windows_and_none_elsewhere(monkeypatch):
    monkeypatch.setattr(segment_open, "_recovery_mode", _REAL_MODE)
    if os.name == "posix":
        assert segment_open._recovery_mode() == "fd"
    scope_os(monkeypatch, segment_open, supports_dir_fd=set(), name="nt")
    monkeypatch.setattr(segment_open, "_RECOVERY_BY_PATH", True)
    assert segment_open._recovery_mode() == "path"
    monkeypatch.setattr(segment_open, "_RECOVERY_BY_PATH", False)
    assert segment_open._recovery_mode() is None
    with pytest.raises(OSError):
        segment_open._open_recovery_folder(create=True)  # nothing is made where no copy can be
    if os.name == "nt":
        monkeypatch.undo()
        assert segment_open._recovery_mode() == "path"


def test_a_junction_or_a_link_is_never_a_folder_or_a_file_here():
    """On Windows ``lstat`` reports a junction as a folder with the reparse-point attribute: never taken as the folder, and a
    link is never taken as a copy. A reparse point that is the file itself (a cloud placeholder) is not a link."""
    from types import SimpleNamespace

    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    junction, symlink, cloud = 0xA0000003, 0xA000000C, 0x9000001A

    def d(**kw):
        return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, **kw)

    assert segment_open._plain_dir(d(st_file_attributes=0))
    assert segment_open._plain_dir(d())  # POSIX: no such attribute
    assert not segment_open._plain_dir(d(st_file_attributes=reparse, st_reparse_tag=junction))
    assert not segment_open._plain_dir(d(st_file_attributes=reparse, st_reparse_tag=symlink))
    assert not segment_open._plain_dir(d(st_file_attributes=reparse))  # a tag that cannot be read: taken as a link
    assert segment_open._plain_dir(d(st_file_attributes=reparse, st_reparse_tag=cloud))
    assert not segment_open._plain_dir(SimpleNamespace(st_mode=stat.S_IFLNK | 0o700, st_file_attributes=0))
    f = {"st_mode": stat.S_IFREG | 0o600, "st_nlink": 1}
    assert segment_open._plain_file(SimpleNamespace(**f, st_file_attributes=0))
    assert not segment_open._plain_file(SimpleNamespace(**f, st_file_attributes=reparse, st_reparse_tag=symlink))
    assert segment_open._plain_file(SimpleNamespace(**f, st_file_attributes=reparse, st_reparse_tag=cloud))
    assert not segment_open._plain_file(SimpleNamespace(**{**f, "st_nlink": 2}, st_file_attributes=0))


def test_by_path_a_folder_renamed_and_made_again_is_never_written_into(data, shared, tmp_path, monkeypatch, recovery_mode):
    """Row 470: reached by path, the folder's identity is checked again before each step; renamed away and replaced by a new
    real folder after it was found (Windows refuses the rename while the recovery holds its handle, which this checks there),
    nothing is written into either and the real file and its journal are untouched."""
    if recovery_mode != "path":
        pytest.skip("the descriptor holds the folder itself: a swap of the name is never followed")
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    before = _files(p.parent)
    moved = tmp_path / "moved"
    real_copy = segment_open._copy_through

    refused = []

    def swap_then_copy(src_fd, d, name, size):
        folder = segment_open.recovery_folder()
        if not moved.exists() and not refused:
            try:
                os.rename(folder, moved)
            except PermissionError:  # Windows: the recovery holds the folder's handle, which shares no delete
                refused.append(True)
                raise
            os.mkdir(folder, 0o700)
        return real_copy(src_fd, d, name, size)

    monkeypatch.setattr(segment_open, "_copy_through", swap_then_copy)
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(_row(shared, 1))
    if os.name == "nt":
        assert refused and not moved.exists(), "Windows refuses the rename while the recovery holds the folder"
    else:
        assert list(moved.iterdir()) == [], "nothing written into the folder found first, now elsewhere"
    folder = segment_open.recovery_folder()
    assert not folder.exists() or list(folder.iterdir()) == [], "nor into the new one at its name"
    assert _files(p.parent) == before
    segment_open.close_all()


def test_by_path_a_volume_without_file_identities_makes_no_copy(data, shared, tmp_path, monkeypatch):
    """Row 470: a network share may give every file the index 0, which no identity check can rely on: no copy is made."""
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    before = _files(p.parent)
    monkeypatch.setattr(segment_open, "_recovery_mode", lambda: "path")
    real_lstat = os.lstat

    def no_ino(path, *a, **k):
        st = real_lstat(path, *a, **k)
        if Path(path) == p:
            return os.stat_result((st.st_mode, 0) + tuple(st)[2:])
        return st

    scope_os(monkeypatch, segment_open, lstat=no_ino)
    with pytest.raises(segment_open.SegmentUnavailable) as e:
        segment_open._confirm_on_a_copy(_row(shared, 1), p, (real_lstat(p).st_dev, real_lstat(p).st_ino), None, False)
    assert e.value.reason == "recovery_unavailable"
    assert _files(p.parent) == before and not segment_open.recovery_folder().exists()


@pytest.mark.skipif(os.name != "nt", reason="the Windows handle (row 470)")
def test_on_windows_the_folder_cannot_be_renamed_while_a_recovery_holds_it(data, tmp_path):
    (data / "corpus").mkdir(exist_ok=True)
    d = segment_open._open_recovery_folder(create=True)
    assert d is not None and d.held is not None
    try:
        with pytest.raises(OSError):
            os.rename(segment_open.recovery_folder(), tmp_path / "moved")
        with pytest.raises(OSError):
            os.rename(data / "corpus", tmp_path / "moved-corpus")
    finally:
        d.close()
    os.rename(segment_open.recovery_folder(), tmp_path / "moved")  # released: the rename goes through


@needs_symlinks
def test_by_path_a_folder_swapped_for_a_link_is_never_written_into(data, shared, tmp_path, monkeypatch, recovery_mode):
    """Row 470: reached by path, the folder's identity is checked again before each step; swapped for a link to another
    folder after it was found, nothing is written into the link's target and the real file and its journal are untouched."""
    if recovery_mode != "path":
        pytest.skip("the descriptor holds the folder itself: a swap of the name is never followed")
    segment_write.open_writer(shared).close()
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    before = _files(p.parent)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    real_copy = segment_open._copy_through

    def swap_then_copy(src_fd, d, name, size):
        folder = segment_open.recovery_folder()
        if folder.is_dir() and not folder.is_symlink():
            os.rmdir(folder)
            os.symlink(elsewhere, folder)
        return real_copy(src_fd, d, name, size)

    monkeypatch.setattr(segment_open, "_copy_through", swap_then_copy)
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(_row(shared, 1))
    assert list(elsewhere.iterdir()) == [], "nothing written through the swapped name"
    assert _files(p.parent) == before
    segment_open.close_all()


@pytest.mark.skipif(os.name != "nt", reason="the Windows recovery itself (row 470)")
def test_on_windows_a_torn_page_one_beside_a_hot_journal_is_recovered_through_a_copy(data, shared, tmp_path):
    assert _REAL_MODE() == "path"
    segment_write.open_writer(shared).close()
    next_id = _committed_next_id(shared)
    p = _hot_journal(data, tmp_path)
    _tear(p, 100)
    got = segment_open.open_segment(_row(shared, 1))
    try:
        assert sg.segment_counters(got)[1] == next_id, "the committed state, not the crashed write"
    finally:
        got.close()
    assert not Path(f"{p}-journal").exists()
    assert not segment_open.recovery_folder().exists(), "the copy and its folder are gone after a success"
    segment_open.close_all()


@pytest.mark.skipif(os.name != "nt", reason="the Windows sweep itself (row 470)")
def test_on_windows_a_leftover_copy_is_removed_at_unlock_and_foreign_names_are_left(data, shared):
    _plant_leftover(data)
    assert segment_open.sweep_recovery_leftovers() == 2
    assert sorted(x.name for x in segment_open.recovery_folder().iterdir()) == ["notes.txt"]
