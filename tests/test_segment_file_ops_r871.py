"""R871 / R872 (row 409): the helpers stages 7 and 8 work on the segment files through, so neither touches lane S's files.

``exclusive_files`` (a restore, an encrypt) closes every segment connection and keeps other threads out; ``frozen_files`` (a
backup's read) holds every segment write while readers go on; ``rewrite_segment`` copies a segment whole into a checked new
file beside it and ``replace_segment`` puts it in place (an encrypt retires the old file by rename, never unlinks it); the
corpus folder holds nothing but ``seg-<n>.db``, its sidecars, the recovery folder and the names of ``LEFTOVER_PATTERNS``."""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from src.database import at_rest_state, segment_open, segments
from src.database.connect import have_driver
from src.database.segments import Reservation, Segment, SegmentError

_PW = "r871-segment-file-ops-test-passphrase"
_PW2 = "r871-segment-file-ops-second-passphrase"
sqlcipher_only = pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed")
posix_only = pytest.mark.skipif(os.name != "posix", reason="inode checks (POSIX)")


@pytest.fixture()
def data(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "OOS data"
    d.mkdir()
    (d / at_rest_state.RECORD_NAME).write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(d))
    import src.api.unlock as unlock

    monkeypatch.setattr(unlock, "main_db_path", lambda **_: d / "open_omniscience.db")
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "start_background_open", lambda *a, **k: None)
    yield d
    segment_open.close_all()


def _shared(monkeypatch, encrypted: bool) -> None:
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: encrypted)


def _res(n: int) -> Reservation:
    return Reservation(n, f"seg-{n}.db", 1000 * n, 1000 * n + 999)


def _seg(n: int) -> Segment:
    r = _res(n)
    return Segment(r.seg_no, r.file_name, "closed", r.id_lo, r.id_hi)


def _ident(p: Path) -> tuple[int, int]:
    st = os.lstat(p)
    return (st.st_dev, st.st_ino)


def _names(data: Path) -> list[str]:
    return sorted(os.listdir(data / "corpus"))


def _allowed(name: str) -> bool:
    return bool(
        name == segment_open.RECOVERY_DIR
        or segments.SEGMENT_NAME_RE.match(name)
        or any(segments.SEGMENT_NAME_RE.match(name[: -len(s)]) for s in segment_open._SIDECARS if name.endswith(s))
        or any(p.match(name) for p in segment_open.LEFTOVER_PATTERNS)
    )


# --- exclusive_files and frozen_files ---------------------------------------------------------------------------------


def test_nothing_is_rewritten_outside_the_exclusive_hold(data, monkeypatch):
    _shared(monkeypatch, False)
    segment_open.create_segment(_res(1))
    with pytest.raises(SegmentError):
        segment_open.rewrite_segment(_seg(1), key_to=_PW)


def test_while_held_other_threads_open_nothing_and_the_status_says_paused(data, monkeypatch):
    _shared(monkeypatch, False)
    segment_open.create_segment(_res(1))
    got = {}

    def other():
        try:
            segment_open.open_segment(_seg(1)).close()
            got["reason"] = None
        except segment_open.SegmentUnavailable as e:
            got["reason"] = e.reason

    with segment_open.exclusive_files(reopen=False):
        t = threading.Thread(target=other)
        t.start()
        t.join(10)
        assert got["reason"] == "files_busy"
        assert segment_open.current_status() == segment_open.FILES_BUSY_STATUS
        segment_open.open_segment(_seg(1)).close()  # the holder's own thread opens
        with pytest.raises(SegmentError), segment_open.exclusive_files(reopen=False):
            pass  # refused, never waited for
    assert segment_open.current_status()["total"] == 0


def test_a_frozen_hold_makes_every_segment_write_wait_and_readers_go_on(data, monkeypatch):
    _shared(monkeypatch, False)
    segment_open.create_segment(_res(1))
    done = threading.Event()

    def writer():
        with segment_open.write_section():
            done.set()

    with segment_open.frozen_files():
        segment_open.open_segment(_seg(1)).close()  # a reader is not held
        t = threading.Thread(target=writer)
        t.start()
        time.sleep(0.3)
        assert not done.is_set(), "a write waits while a backup reads"
    t.join(10)
    assert done.is_set()


# --- rewrite_segment and replace_segment -------------------------------------------------------------------------------


@sqlcipher_only
@posix_only
def test_a_rekey_copies_the_segment_whole_under_a_new_salt_and_replaces_it(data, monkeypatch):
    _shared(monkeypatch, True)
    p = segment_open.create_segment(_res(1), key=_PW)
    old_salt, old_ident = p.read_bytes()[:16], _ident(p)
    with segment_open.exclusive_files(reopen=False):
        rw = segment_open.rewrite_segment(_seg(1), key_from=_PW, key_to=_PW2)
        assert segment_open.REWRITE_RE.match(rw.path.name) and rw.path.parent == data / "corpus"
        assert (os.stat(rw.path).st_mode & 0o777) == 0o600 and rw.encrypted and rw.source_ident == old_ident
        assert rw.path.read_bytes()[:16] != old_salt
        assert all(_allowed(n) for n in _names(data)), _names(data)
        assert segment_open.replace_segment(rw, key=_PW2) is None
    assert _names(data) == ["seg-1.db"]
    with pytest.raises(segment_open.SegmentUnavailable):
        segment_open.open_segment(_seg(1), key=_PW)
    con = segment_open.open_segment(_seg(1), key=_PW2)
    con.close()
    stores = json.loads((data / at_rest_state.RECORD_NAME).read_text(encoding="utf-8"))["stores"]
    assert "corpus:seg-1" in stores, "R872 (5): the new file is named in the record"


@sqlcipher_only
@posix_only
def test_an_encrypt_reads_a_pinned_plaintext_file_and_retires_it_by_rename(data, monkeypatch):
    _shared(monkeypatch, False)
    p = segment_open.create_segment(_res(1))
    pin = _ident(p)
    _shared(monkeypatch, True)  # the shared file was encrypted first; the segment is still plaintext
    with pytest.raises(segment_open.SegmentUnavailable) as e:
        segment_open.open_segment(_seg(1), key=_PW)
    assert e.value.reason == "encryption_differs", "without the pin a plaintext file stays refused"
    with segment_open.exclusive_files(reopen=False):
        with pytest.raises(segment_open.SegmentUnavailable) as e:
            segment_open.rewrite_segment(_seg(1), key_to=_PW, plaintext_pin=(pin[0], pin[1] + 1))
        assert e.value.reason == "encryption_differs", "a pin that names another file reads nothing"
        rw = segment_open.rewrite_segment(_seg(1), key_to=_PW, plaintext_pin=pin)
        retired = segment_open.replace_segment(rw, key=_PW, retire=True)
    assert retired is not None and segment_open.RETIRED_RE.match(retired)
    assert _ident(data / "corpus" / retired) == pin, "the plaintext file kept its one name, never unlinked here"
    assert (data / "corpus" / retired).read_bytes()[:15] == b"SQLite format 3"
    assert (data / "corpus" / "seg-1.db").read_bytes()[:15] != b"SQLite format 3"
    assert sorted(_names(data)) == sorted(["seg-1.db", retired])
    main = data / "open_omniscience.db"
    assert at_rest_state.retired_names(main, data / "corpus" / retired) == _ident(data / "corpus" / "seg-1.db"), (
        "R1042: the swap records its retired copy, bound to it and to the replacement it put in place")
    segment_open.open_segment(_seg(1), key=_PW).close()
    assert segment_open.sweep_rewrite_leftovers() == 0 and retired in _names(data), "a retired file is never swept"


@sqlcipher_only
def test_a_rewrite_that_fails_its_check_is_removed(data, monkeypatch):
    _shared(monkeypatch, True)
    segment_open.create_segment(_res(1), key=_PW)

    def bad(*a, **k):
        raise SegmentError("the rewritten segment's row counts differ; it was removed")

    monkeypatch.setattr(segment_open, "_verify_rewrite", bad)
    with segment_open.exclusive_files(reopen=False), pytest.raises(SegmentError):
        segment_open.rewrite_segment(_seg(1), key_from=_PW, key_to=_PW2)
    assert _names(data) == ["seg-1.db"]


@posix_only
def test_a_replace_refuses_when_a_name_no_longer_leads_to_the_rewritten_files(data, monkeypatch):
    _shared(monkeypatch, False)
    p = segment_open.create_segment(_res(1))
    rw = segment_open.Rewritten(_seg(1), data / "corpus" / ("seg-1.db.rw-" + "0" * 16), (1, 2), True, _ident(p))
    (data / "corpus" / rw.path.name).write_bytes(b"x")
    with segment_open.exclusive_files(reopen=False), pytest.raises(SegmentError):
        segment_open.replace_segment(rw)
    assert _ident(p) == rw.source_ident and p.exists()


def test_the_unlock_sweep_removes_a_rewrite_only_beside_its_segment(data, monkeypatch):
    _shared(monkeypatch, False)
    segment_open.create_segment(_res(1))
    folder = data / "corpus"
    for n in ("seg-1.db.rw-" + "a" * 16, "seg-1.db.rw-" + "a" * 16 + "-journal", "seg-2.db.rw-" + "b" * 16,
              # Upper-case hex that no lower-case name here shares: on a case-insensitive file system (macOS APFS) an
              # "A" * 16 name IS the "a" * 16 file, so the sweep removed it with its twin.
              "seg-1.db.old-" + "c" * 16, "seg-1.db.rw-" + "D" * 16):
        (folder / n).write_bytes(b"x")
    assert segment_open.sweep_rewrite_leftovers() == 1, "the rewrite beside seg-1.db, its journal with it"
    left = _names(data)
    assert "seg-1.db.rw-" + "a" * 16 not in left and "seg-1.db.rw-" + "a" * 16 + "-journal" not in left
    assert "seg-2.db.rw-" + "b" * 16 in left, "no seg-2.db: a crash between an encrypt's two renames keeps it"
    assert "seg-1.db.old-" + "c" * 16 in left and "seg-1.db.rw-" + "D" * 16 in left
    with segment_open.exclusive_files(reopen=False):
        assert segment_open.sweep_rewrite_leftovers() == 0


def test_the_leftover_patterns_are_exact():
    rw, old = segment_open.REWRITE_RE, segment_open.RETIRED_RE
    assert rw.match("seg-1.db.rw-0123456789abcdef") and rw.match("seg-9999.db.rw-0123456789abcdef-journal")
    for bad in ("seg-01.db.rw-0123456789abcdef", "seg-1.db.rw-0123456789abcde", "seg-1.db.rw-0123456789abcdef\n",
                "seg-1.db.rw-0123456789ABCDEF", "seg-1.db.rw-0123456789abcdef-wal", "x/seg-1.db.rw-0123456789abcdef"):
        assert not rw.match(bad), bad
    assert old.match("seg-12.db.old-0123456789abcdef") and not old.match("seg-12.db.old-0123456789abcdef-journal")


# --- open_staged_segment and file_manifest -------------------------------------------------------------------------------


@sqlcipher_only
def test_a_staged_segment_is_checked_against_the_manifest_identity(data, monkeypatch, tmp_path):
    _shared(monkeypatch, True)
    p = segment_open.create_segment(_res(1), key=_PW)
    stage = tmp_path / "staging"
    stage.mkdir(mode=0o700)
    (stage / "seg-1.db").write_bytes(p.read_bytes())
    con = segment_open.open_staged_segment(stage / "seg-1.db", (1, 1000, 1999), key=_PW, encrypted=True)
    con.close()
    with pytest.raises(segment_open.SegmentUnavailable) as e:
        segment_open.open_staged_segment(stage / "seg-1.db", (1, 1000, 2999), key=_PW, encrypted=True)
    assert e.value.reason == "identity"
    with pytest.raises(segment_open.SegmentUnavailable) as e:
        segment_open.open_staged_segment(stage / "seg-1.db", (1, 1000, 1999), key=_PW, encrypted=False)
    assert e.value.reason == "encryption_differs"


def test_the_file_manifest_lists_every_registered_file_in_every_state():
    con = sqlite3.connect(":memory:")
    con.execute(
        "CREATE TABLE corpus_segments (seg_no INTEGER PRIMARY KEY, file_name TEXT, state TEXT, id_lo INTEGER,"
        " id_hi INTEGER, created_at TEXT, state_at TEXT)"
    )
    con.execute("CREATE TABLE corpus_id_counter (id INTEGER PRIMARY KEY, next_id INTEGER)")
    for n, st in ((1, "closed"), (2, "open"), (3, "reserved"), (4, "abandoned")):
        con.execute("INSERT INTO corpus_segments VALUES (?, ?, ?, ?, ?, '', '')", (n, f"seg-{n}.db", st, 1000 * n, 1000 * n + 999))
    m = segments.file_manifest(con)
    assert [(r["seg_no"], r["state"]) for r in m] == [(1, "closed"), (2, "open"), (3, "reserved"), (4, "abandoned")]
    assert m[0]["identity"] == (1, 1000, 1999) and m[0]["file_name"] == "seg-1.db"
    empty = sqlite3.connect(":memory:")
    assert segments.file_manifest(empty) == [], "an empty registry is segment 0 alone: no file"


# --- R872 (amended): nothing but the known names is ever made in the corpus folder ---------------------------------------


def test_only_the_segment_modules_reach_the_corpus_folder_and_they_build_only_the_known_names():
    root = Path(__file__).resolve().parents[1]
    reach = ("corpus_folder", "SEGMENT_DIR", "recovery_folder")
    modules = {}
    for f in sorted((root / "src").rglob("*.py")):
        text = f.read_text(encoding="utf-8")
        if any(r in text for r in reach):
            modules[f.relative_to(root).as_posix()] = text
    assert set(modules) == {
        "src/backup/segment_members.py",  # R873: a backup lists and reads each registered file; it makes none, writes none
        "src/database/at_rest_state.py",  # SEGMENT_DIR itself, and the record's entries (never a file made there)
        "src/database/encrypt_segments.py",  # R872: lists and reads the parts; every file it makes is segment_open's
        "src/database/segment_merge.py",  # row 1105 B: its new file is segment_open's _take_rewrite_name; it renames by known names
        "src/database/segment_open.py",  # every file made in the corpus folder is made here
        "src/database/segment_write.py",  # through segment_open's creators only (a failed load frees its name)
        "src/database/segments.py",  # the names, and the manifest
        "src/jobs/part_merge.py",  # row 1105 B: reads the folder's free space only
    }, "a new module reaching the corpus folder: make its files through segment_open, or list it here with the reason"
    # Every name the segment modules build that starts "seg-" is one of the known shapes.
    known = {
        ("seg-", ".db"),  # segments.segment_file_name
        ("seg-", ".check.db"),  # R854's recovery copy (in corpus/recovery)
        ("", ".rw-"),  # rewrite_segment's staging name, built on seg.file_name
        ("", ".old-"),  # replace_segment's retired name, built on the segment's name
    }
    found = set()
    for rel in ("src/database/segment_open.py", "src/database/segments.py", "src/database/segment_write.py",
                "src/database/segment_merge.py"):
        tree = ast.parse(modules[rel])
        for node in ast.walk(tree):
            if not isinstance(node, ast.JoinedStr):
                continue
            parts = [v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
            joined = "".join(parts)
            if joined.startswith("seg-") or ".rw-" in joined or ".old-" in joined:
                first = parts[0] if isinstance(node.values[0], ast.Constant) else ""
                tail = next((p for p in parts if p.startswith(".")), "")
                found.add((first, tail if tail != "{_COPY_SUFFIX}" else ""))
    assert found <= known | {("seg-", "")}, found
    os_open = [n for n in ast.walk(ast.parse(modules["src/database/segment_open.py"]))
               if isinstance(n, ast.FunctionDef) and "O_CREAT" in ast.unparse(n)]
    assert sorted(f.name for f in os_open) == ["_copy_through", "_take_name", "_take_rewrite_name"], (
        "a new function creating a file in the corpus folder: give it a LEFTOVER_PATTERNS name and list it here")


@sqlcipher_only
@posix_only
def test_after_every_step_the_folder_holds_only_known_names(data, monkeypatch):
    _shared(monkeypatch, True)
    segment_open.create_segment(_res(1), key=_PW)
    segment_open.create_segment(_res(2), key=_PW)
    with segment_open.exclusive_files(reopen=False):
        for n in (1, 2):
            rw = segment_open.rewrite_segment(_seg(n), key_from=_PW, key_to=_PW2)
            assert all(_allowed(x) for x in _names(data)), _names(data)
            segment_open.replace_segment(rw, key=_PW2)
            assert all(_allowed(x) for x in _names(data)), _names(data)
    assert _names(data) == ["seg-1.db", "seg-2.db"]


# --- the two security reads -------------------------------------------------------------------------------------------


@sqlcipher_only
@posix_only
def test_a_file_renamed_in_after_the_checked_open_is_never_copied(data, monkeypatch):
    """Read 1: the rewrite works on the file every check ran on, never on one renamed in at the name since."""
    _shared(monkeypatch, False)
    p = segment_open.create_segment(_res(1))
    pin = _ident(p)
    planted = data / "planted.db"
    planted.write_bytes(p.read_bytes())
    _shared(monkeypatch, True)
    real = segment_open._open_with_identity

    def then_swap(*a, **k):
        out = real(*a, **k)
        os.replace(planted, p)  # a crafted file with the same schema and identity
        return out

    monkeypatch.setattr(segment_open, "_open_with_identity", then_swap)
    with segment_open.exclusive_files(reopen=False), pytest.raises(segment_open.SegmentUnavailable) as e:
        segment_open.rewrite_segment(_seg(1), key_to=_PW, plaintext_pin=pin)
    assert e.value.reason == "changed_while_opening"
    assert _names(data) == ["seg-1.db"]


@sqlcipher_only
@posix_only
def test_a_decrypt_of_a_segment_with_statistics_opens_on_a_plaintext_corpus(data, monkeypatch):
    """Read 2: SQLCipher writes sqlite_stat4, which the standard driver does not know; the decrypt drops it."""
    from src.database.connect import connect

    _shared(monkeypatch, True)
    p = segment_open.create_segment(_res(1), key=_PW)
    con = connect(p, key=_PW, existing_no_follow=True, cipher_page_size=segment_open.SEGMENT_PAGE_SIZE)
    con.execute("ANALYZE")
    con.commit()
    con.close()
    with segment_open.exclusive_files(reopen=False):
        rw = segment_open.rewrite_segment(_seg(1), key_from=_PW, key_to=None)
        assert not rw.encrypted and rw.source_encrypted
        assert segment_open.replace_segment(rw) is None
    _shared(monkeypatch, False)
    assert (data / "corpus" / "seg-1.db").read_bytes()[:15] == b"SQLite format 3"
    segment_open.open_segment(_seg(1)).close()


@posix_only
def test_a_failed_rewrite_is_overwritten_before_it_is_removed(data, monkeypatch):
    """Read 1: a decrypt's copy is plaintext; a failure never leaves its content in freed blocks."""
    _shared(monkeypatch, False)
    segment_open.create_segment(_res(1))
    name = "seg-1.db.rw-" + "d" * 16
    (data / "corpus" / name).write_bytes(b"plaintext pages" * 100)
    (data / "corpus" / (name + "-journal")).write_bytes(b"journal pages" * 10)
    seen = []
    real = segment_open._overwrite_whole

    def spy(n, dfd, folder, ident):
        seen.append(n)
        return real(n, dfd, folder, ident)

    monkeypatch.setattr(segment_open, "_overwrite_whole", spy)
    assert segment_open.sweep_rewrite_leftovers() == 1
    assert seen == [name, name + "-journal"] and _names(data) == ["seg-1.db"]


def test_an_exclusive_hold_that_starts_during_the_sweep_waits_for_it_and_readers_never_do(data, monkeypatch):
    """Re-read: a rewrite starting while the sweep walks waits for the walk to end; a reader is never "files_busy"."""
    _shared(monkeypatch, False)
    segment_open.create_segment(_res(1))
    (data / "corpus" / ("seg-1.db.rw-" + "e" * 16)).write_bytes(b"x")
    order = []
    real = segment_open._discard_rewrite

    def during(*a, **k):
        segment_open.open_segment(_seg(1)).close()  # a reader on the sweeping thread's watch: not busy
        t = threading.Thread(target=hold)
        t.start()
        time.sleep(0.3)
        order.append("sweep")
        out = real(*a, **k)
        during.t = t
        return out

    def hold():
        with segment_open.exclusive_files(reopen=False):
            order.append("exclusive")

    monkeypatch.setattr(segment_open, "_discard_rewrite", during)
    assert segment_open.sweep_rewrite_leftovers() == 1
    during.t.join(10)
    assert order == ["sweep", "exclusive"]


def test_a_freeze_waits_for_a_write_already_running(data, monkeypatch):
    """Read 1: a write that passed the gate before the freeze finishes before the freeze is held."""
    started, release, frozen = threading.Event(), threading.Event(), threading.Event()

    def write():
        with segment_open.write_section():
            started.set()
            release.wait(10)

    def freeze():
        with segment_open.frozen_files():
            frozen.set()

    w = threading.Thread(target=write)
    w.start()
    started.wait(10)
    f = threading.Thread(target=freeze)
    f.start()
    time.sleep(0.3)
    assert not frozen.is_set(), "the freeze waits for the running write"
    release.set()
    w.join(10)
    f.join(10)
    assert frozen.is_set()
    with segment_open.write_section(), pytest.raises(SegmentError), segment_open.frozen_files():
        pass  # a freeze inside this thread's own write would wait forever: refused


@sqlcipher_only
@posix_only
def test_a_plaintext_source_is_only_ever_retired(data, monkeypatch):
    """Read 1: a rename over a plaintext file would unlink it unoverwritten."""
    _shared(monkeypatch, False)
    p = segment_open.create_segment(_res(1))
    pin = _ident(p)
    _shared(monkeypatch, True)
    with segment_open.exclusive_files(reopen=False):
        rw = segment_open.rewrite_segment(_seg(1), key_to=_PW, plaintext_pin=pin)
        assert rw.source_encrypted is False
        with pytest.raises(SegmentError):
            segment_open.replace_segment(rw, key=_PW)
        assert _ident(p) == pin


@sqlcipher_only
@posix_only
def test_a_record_that_cannot_be_written_after_the_swap_still_names_the_retired_file(data, monkeypatch):
    """Read 2: the replace is complete once the renames are done; the caller still gets the retired name."""
    _shared(monkeypatch, False)
    p = segment_open.create_segment(_res(1))
    pin = _ident(p)
    _shared(monkeypatch, True)

    def fails(*a, **k):
        raise SegmentError("the new segment could not be named in the at-rest record")

    with segment_open.exclusive_files(reopen=False):
        rw = segment_open.rewrite_segment(_seg(1), key_to=_PW, plaintext_pin=pin)
        monkeypatch.setattr(segment_open, "record_keyed", fails)
        with pytest.raises(segment_open.ReplacedNotRecorded) as e:
            segment_open.replace_segment(rw, key=_PW, retire=True)
    assert e.value.retired and segment_open.RETIRED_RE.match(e.value.retired)
    assert _ident(data / "corpus" / e.value.retired) == pin


def test_a_write_under_the_registry_lock_never_waits_for_a_freeze(data, monkeypatch):
    """Re-read: a create (made under the registry lock) raises at a freeze rather than wait, so a seal finishing inside its
    own section never deadlocks with it; the seal's section closes before it takes the registry lock."""
    import inspect

    from src.database import segment_write

    _shared(monkeypatch, False)
    with segment_open.frozen_files(), pytest.raises(segment_open.FilesFrozen):
        segment_open.create_segment(_res(1))
    assert not (data / "corpus" / "seg-1.db").exists()
    seal = inspect.getsource(segment_write.BulkLoad.seal)
    assert seal.index("section.close()  # before the registry lock") < seal.index("self._give_up()")
    # Row 409 condition (3): the registry steps and the load's end run under the registry lock, after the section closed.
    assert seal.index("section.close()  # the file is complete") < seal.index("with _REGISTRY_LOCK:")


def test_a_freeze_waits_a_bounded_time_and_never_holds_a_gate_forever(data, monkeypatch):
    """Row 576: a backup takes the freeze inside the app's write gate; a running write that waits for that gate never ends,
    so the freeze gives up after its bound, says so, and new writes go on (nothing is left held)."""
    monkeypatch.setattr(segment_open, "FREEZE_WAIT_S", 0.3, raising=False)
    gate = threading.Lock()  # stands in for the app's write gate the backup holds
    started = threading.Event()
    outcome: list[object] = []

    def write():
        with segment_open.write_section():
            started.set()
            with gate:  # waits for the backup's gate
                pass

    def backup():
        try:
            with segment_open.frozen_files():
                outcome.append("frozen")
        except SegmentError as exc:
            outcome.append(exc)

    gate.acquire()  # the backup holds the gate
    try:
        w = threading.Thread(target=write, daemon=True)
        w.start()
        assert started.wait(10)
        b = threading.Thread(target=backup, daemon=True)
        b.start()
        b.join(5)
        assert not b.is_alive(), "the freeze waited past its bound while the backup held the gate"
    finally:
        gate.release()
    w.join(5)
    assert not w.is_alive(), "the write went on once the backup let the gate go"
    assert len(outcome) == 1 and isinstance(outcome[0], segment_open.FreezeTimedOut), outcome
    with segment_open.write_section():  # nothing is left frozen
        pass


def test_a_freeze_bound_can_be_given_and_a_short_write_still_freezes(data):
    """Row 576: a write that ends within the bound is waited for, as before; one that does not makes the freeze give up;
    the default bound is finite and a bound that is not a finite number of seconds is refused."""
    assert 0 < segment_open.FREEZE_WAIT_S < 3600
    for bad in (float("inf"), float("nan"), -1):
        with pytest.raises(ValueError), segment_open.frozen_files(timeout=bad):
            pass
    started, release = threading.Event(), threading.Event()

    def write():
        with segment_open.write_section():
            started.set()
            release.wait(10)

    w = threading.Thread(target=write)
    w.start()
    assert started.wait(10)
    threading.Timer(0.2, release.set).start()
    with segment_open.frozen_files(timeout=5):
        assert release.is_set(), "the freeze was taken only after the write ended"
    w.join(10)

    started.clear()
    release.clear()
    w = threading.Thread(target=write)
    w.start()
    assert started.wait(10)
    try:
        with pytest.raises(segment_open.FreezeTimedOut), segment_open.frozen_files(timeout=0.2):
            pass
    finally:
        release.set()
        w.join(10)


def test_a_write_holding_the_app_gate_gives_up_on_a_freeze_and_lets_the_gate_go(data, monkeypatch):
    """Row 579: a segment write whose thread holds the app's write gate waits only GATE_HOLDER_WAIT_S for a backup's
    freeze, then raises FilesFrozen with nothing written, so every other writer of the app is not queued behind the copy."""
    from src.database.writer import write_lock

    monkeypatch.setattr(segment_open, "GATE_HOLDER_WAIT_S", 0.3)
    assert 0 < segment_open.GATE_HOLDER_WAIT_S < 60
    held, release = threading.Event(), threading.Event()
    outcome: list[object] = []

    def backup():
        with segment_open.frozen_files():
            held.set()
            release.wait(30)

    def writer():
        try:
            with write_lock(), segment_open.write_section():
                outcome.append("written")
        except SegmentError as exc:
            outcome.append(exc)

    b = threading.Thread(target=backup, daemon=True)
    b.start()
    try:
        assert held.wait(10)
        t0 = time.monotonic()
        w = threading.Thread(target=writer, daemon=True)
        w.start()
        w.join(5)
        assert not w.is_alive(), "a gate holder waited on the backup's freeze without a bound"
        assert time.monotonic() - t0 < 5
        assert len(outcome) == 1 and isinstance(outcome[0], segment_open.FilesFrozen), outcome
        with write_lock(timeout=5):  # the gate is free again while the backup still copies
            pass
    finally:
        release.set()
        b.join(10)
    with write_lock(), segment_open.write_section():  # after the freeze, a gate holder writes as before
        pass


def test_a_write_not_holding_the_gate_still_waits_for_the_freeze_to_end(data, monkeypatch):
    monkeypatch.setattr(segment_open, "GATE_HOLDER_WAIT_S", 0.1)
    held, release = threading.Event(), threading.Event()
    outcome: list[object] = []

    def backup():
        with segment_open.frozen_files():
            held.set()
            release.wait(30)

    def writer():
        with segment_open.write_section():
            outcome.append("written")

    b = threading.Thread(target=backup, daemon=True)
    b.start()
    try:
        assert held.wait(10)
        w = threading.Thread(target=writer, daemon=True)
        w.start()
        w.join(0.5)  # well past the gate holder's bound
        assert w.is_alive() and outcome == [], "a write without the gate is held until the freeze ends, never refused"
    finally:
        release.set()
        b.join(10)
    w.join(10)
    assert outcome == ["written"]
