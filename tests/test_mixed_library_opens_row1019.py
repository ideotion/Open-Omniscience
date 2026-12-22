"""Row 1019 (R1061): a plaintext file is never held by sqlcipher3 and the standard library's SQLite at once in one process.

sqlcipher3 and the standard library each carry their own SQLite, and two SQLite libraries in one process do not see each
other's POSIX locks (row 1020: a sqlcipher3 open of a plaintext file can truncate the ``-shm`` under a standard-library
connection, SIGBUS; its close can remove a ``-wal`` the other still uses). Every place that opens a plaintext file through
sqlcipher3 does it through ``connect.open_hosted``: refused while a standard-library connection of this process holds the
file (a descriptor on it), and every standard-library open of it (``sqlite3.connect``, the ``attach`` helper) refused until
the sqlcipher3 connection closes. The sites (R1061: an assertion and a test each): the merge's working copy
(``merge_corpus``, ``verify_merge``), a library part's rewrite (``segment_open._sqlcipher_host``), the part import's reader
(``part_import._reader``, which reaches it only if the main file were plaintext, which row 1109 refuses first) and the seal
of a staged plaintext member (``staged_key.seal_plaintext``)."""
from __future__ import annotations

import gc
import inspect
import os
import re
import sqlite3
from pathlib import Path

import pytest

from src.database import connect as connect_mod
from src.database.connect import SharedOpenRefused, have_driver, hosted_holds

needs_driver = pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed")
posix_only = pytest.mark.skipif(os.name != "posix", reason="descriptor listing (/proc/self/fd, /dev/fd)")


def _plain(path: Path) -> Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (x)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()
    return path


@needs_driver
@posix_only
def test_a_file_a_standard_connection_holds_is_never_opened_through_sqlcipher3(tmp_path):
    p = _plain(tmp_path / "store.db")
    held = sqlite3.connect(p)
    try:
        for read_only in (False, True):
            with pytest.raises(SharedOpenRefused):
                connect_mod.connect(p, sqlcipher_host=True, read_only=read_only)
        assert not hosted_holds(p), "a refused open left the file marked"
    finally:
        held.close()
    con = connect_mod.connect(p, sqlcipher_host=True)  # nothing holds it now
    try:
        assert "sqlcipher" in type(con).__module__ and con.execute("SELECT x FROM t").fetchone() == (1,)
    finally:
        con.close()


@needs_driver
def test_while_sqlcipher3_holds_a_file_no_standard_connection_opens_it(tmp_path):
    p = _plain(tmp_path / "store.db")
    con = connect_mod.connect(p, sqlcipher_host=True)
    try:
        assert hosted_holds(p)
        with pytest.raises(SharedOpenRefused):
            sqlite3.connect(p)
        with pytest.raises(SharedOpenRefused):
            sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        with pytest.raises(SharedOpenRefused):
            connect_mod.connect(p)  # the factory's own standard-library open
        other = sqlite3.connect(":memory:")
        try:
            with pytest.raises(SharedOpenRefused):
                connect_mod.attach(other, p, "x")  # an ATTACH raises no audit event: the helper refuses it
        finally:
            other.close()
        sqlite3.connect(tmp_path / "another.db").close()  # another file is not held
    finally:
        con.close()
    assert not hosted_holds(p)
    sqlite3.connect(p).close()  # released at close


@needs_driver
def test_a_connection_collected_unclosed_releases_its_file(tmp_path):
    p = _plain(tmp_path / "store.db")
    con = connect_mod.connect(p, sqlcipher_host=True)
    assert hosted_holds(p)
    del con
    gc.collect()
    assert not hosted_holds(p)
    sqlite3.connect(p).close()


# --- the sites ------------------------------------------------------------------------------------------------------- #


def _keyed_staged(tmp_path: Path) -> Path:
    from src.backup import staged_key
    from tests.test_derived_carry import _backup

    staged = tmp_path / "staged.db"
    _backup(staged)
    staged_key.seal_plaintext(staged)
    assert staged_key.is_keyed(staged)
    return staged


@needs_driver
@posix_only
@pytest.mark.parametrize("site", ["merge_corpus", "verify_merge"])
def test_the_merge_working_copy_is_refused_while_a_standard_connection_holds_it(tmp_path, monkeypatch, site):
    """Sites merge.py ``merge_corpus`` and ``verify_merge``: the working copy is the merge's private copy, opened by it one
    connection at a time; a standard-library connection left open on it is refused before anything is read or written."""
    from src.backup import merge, staged_key
    from tests.test_derived_carry import _BATCH_META, _schema

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    staged = _keyed_staged(tmp_path)
    working = tmp_path / "working.db"
    _schema(working)
    try:
        held = sqlite3.connect(working)
        before = working.read_bytes()
        try:
            with pytest.raises(SharedOpenRefused):
                if site == "merge_corpus":
                    merge.merge_corpus(staged, working, _BATCH_META)
                else:
                    merge.verify_merge(working, staged, 1)
            assert working.read_bytes() == before
        finally:
            held.close()
        counts, batch_id = merge.merge_corpus(staged, working, _BATCH_META)  # alone, it merges
        assert merge.verify_merge(working, staged, batch_id)["merge_ok"]
    finally:
        staged_key.forget(staged)


@needs_driver
@posix_only
def test_a_library_part_rewrite_is_refused_while_a_standard_connection_holds_the_part(tmp_path, monkeypatch):
    """Site segment_open ``_sqlcipher_host`` (an encrypt of a plaintext part): inside ``exclusive_files`` every part
    connection of the registry is closed; one held outside it is refused, and no rewrite file is left."""
    import json

    from src.database import at_rest_state, segment_open
    from tests.test_segment_file_ops_r871 import _PW, _names, _res, _seg

    d = tmp_path / "OOS data"
    d.mkdir()
    (d / at_rest_state.RECORD_NAME).write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(d))
    import src.api.unlock as unlock

    monkeypatch.setattr(unlock, "main_db_path", lambda **_: d / "open_omniscience.db")
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "start_background_open", lambda *a, **k: None)
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: False)
    try:
        part = segment_open.create_segment(_res(1))
        before = _names(d)
        refused: list[BaseException] = []
        real_open_hosted = connect_mod.open_hosted

        def _spy(path, opener):
            try:
                return real_open_hosted(path, opener)
            except SharedOpenRefused as exc:
                refused.append(exc)
                raise

        monkeypatch.setattr(connect_mod, "open_hosted", _spy)
        held = sqlite3.connect(part)
        try:
            with segment_open.exclusive_files(reopen=False), pytest.raises(segment_open.SegmentUnavailable) as e:
                segment_open.rewrite_segment(_seg(1), key_to=_PW)
            assert e.value.reason == "in_use", repr(e.value)
            assert refused, "the refusal did not come from the hosting check"
            assert _names(d) == before, "a refused rewrite left a file"
        finally:
            held.close()
        with monkeypatch.context() as m:  # a system that cannot list its own open files: unreadable, not in use
            m.setattr(connect_mod, "_descriptors_on", lambda ident: -1)
            with segment_open.exclusive_files(reopen=False), pytest.raises(segment_open.SegmentUnavailable) as e:
                segment_open.rewrite_segment(_seg(1), key_to=_PW)
            assert e.value.reason == "unreadable", repr(e.value)
            assert _names(d) == before
        with segment_open.exclusive_files(reopen=False):
            rw = segment_open.rewrite_segment(_seg(1), key_to=_PW)  # alone, it rewrites
            segment_open._discard_rewrite(rw.path.parent, rw.path.name, rw.ident)
    finally:
        segment_open.close_all()


@needs_driver
@posix_only
def test_a_staged_member_is_not_sealed_while_a_standard_connection_holds_it(tmp_path):
    """Site staged_key ``seal_plaintext``: the member is in the private staging folder and sealed after its checks closed;
    a standard-library connection still open on it is refused, and the member is left as it was."""
    from src.backup import staged_key

    p = _plain(tmp_path / "corpus.db")
    before = p.read_bytes()
    held = sqlite3.connect(p)
    try:
        with pytest.raises(staged_key.StagedKeyError) as e:
            staged_key.seal_plaintext(p)
        assert str(e.value) == staged_key.IN_USE_HERE  # row 1190: held elsewhere in this app
        assert p.read_bytes() == before and not staged_key.is_keyed(p)
        assert not p.with_name(p.name + ".sealing").exists()
    finally:
        held.close()
    staged_key.seal_plaintext(p)  # alone, it seals
    try:
        assert staged_key.is_keyed(p)
    finally:
        staged_key.forget(p)


#: Every direct sqlcipher3 ``connect`` in ``src`` outside ``open_hosted``, per file, and why it is not a plaintext file a
#: standard-library connection could hold. A new one (or one gone) fails until it is classified here.
_DIRECT_SQLCIPHER_CONNECTS = {
    "database/connect.py": (7, "keyed opens of files whose header is encrypted, or of missing or empty files it "
                               "creates encrypted (no caller holds such a file through the standard library), and row "
                               "1020's private plaintext copies (no other connection knows their name)"),
    "backup/staged_key.py": (2, "_open_with: keyed opens of registered sealed staging files only"),
    "database/segment_open.py": (3, "in-memory connections (the ANALYZE probe, the reference schema, and row 1105 A's list schema)"),
    "database/verify.py": (1, "in-memory probe"),
    "monitoring/machine_record.py": (2, "in-memory probes"),
    "monitoring/merge_diag.py": (3, "the diagnostic's in-memory probe and the two scratch files it makes and closes"),
    "backup/lane_merge.py": (1, "in-memory host for the ATTACHed staged lanes"),
}
#: Every ATTACH that can be keyless (sqlcipher3 opening the attached file as PLAINTEXT), per file, and why it is safe.
_KEYLESS_ATTACHES = {
    "database/connect.py": (3, "attach(): guarded by refuse_keyless_attach_beside_standard; snapshot_to_plaintext's and "
                               "the rebuild's destinations: fresh files this call creates, which no other connection opens"),
    "database/segment_open.py": (1, "a part rewrite's fresh destination (keyless only for a plaintext rewrite), made here"),
    "backup/lane_merge.py": (1, "_attach's plaintext candidate: guarded by refuse_keyless_attach_beside_standard"),
}
#: Every ATTACH with no KEY clause, per file, and why it is safe.
_NO_KEY_ATTACHES = {
    "database/connect.py": (1, "attach()'s standard-library branch: guarded by refuse_keyless_attach_beside_standard"),
    "backup/merge.py": (1, "_attach_scratch: a fresh scratch file it creates beside the working copy"),
    "monitoring/merge_diag.py": (1, "the probe's own scratch copy, made and closed by it"),
    "analytics/columnar.py": (4, "DuckDB ATTACHes (its own ENCRYPTION_KEY option), not SQLite"),
}
_OPENER = re.compile(r"(?<![\w.])_?(sqc|sqlcipher3?|drv|driver|dbapi2|mod)\s*\.\s*connect\b")
_KEYLESS = re.compile(r"""(?i)ATTACH\s+(DATABASE\s+)?.*\bKEY\s*('{2}|\\'\\'|\?.*(""|else ""))""")
#: An ATTACH with no KEY clause: on a keyless sqlcipher3 connection it opens the file as plaintext too.
_NO_KEY = re.compile(r"""(?i)["']ATTACH\s+(DATABASE\s+)?[?'{]""")


def test_every_keyless_sqlcipher3_open_of_a_plaintext_file_goes_through_the_hosting():
    """The sites, by source: ``_connect``'s ``sqlcipher_host`` branch and the seal open through ``open_hosted``, and the
    keyless ATTACH helpers through ``refuse_keyless_attach_beside_standard``; every other sqlcipher3 ``connect`` and every
    keyless ATTACH in ``src`` is counted per file and classified above."""
    from src.backup import lane_merge, staged_key

    branch = inspect.getsource(connect_mod._connect)
    assert branch.count("open_hosted(") == 2, "the sqlcipher_host branch opens through open_hosted"
    assert "open_hosted(" in inspect.getsource(staged_key.seal_plaintext)
    assert "refuse_keyless_attach_beside_standard(" in inspect.getsource(connect_mod.attach)
    assert "_refuse_beside_other_library(" in inspect.getsource(lane_merge._attach)  # row 1190: inside sqlite_opening()
    assert "keyless_attach_refusal(" in inspect.getsource(lane_merge._refuse_beside_other_library)
    src = Path(connect_mod.__file__).resolve().parents[1]
    connects: dict[str, int] = {}
    attaches: dict[str, int] = {}
    no_key: dict[str, int] = {}
    for p in sorted(src.rglob("*.py")):
        rel = p.relative_to(src).as_posix()
        text = p.read_text(encoding="utf-8")
        for line in text.splitlines():
            code = line.split(" # ", 1)[0]
            if _OPENER.search(code) and "open_hosted(" not in code and "``" not in code:
                connects[rel] = connects.get(rel, 0) + 1
            if _KEYLESS.search(code):
                attaches[rel] = attaches.get(rel, 0) + 1
            if _NO_KEY.search(code) and not re.search(r"(?i)\bKEY\b", code):
                no_key[rel] = no_key.get(rel, 0) + 1
        if rel == "backup/lane_merge.py":  # its keyless candidate is a list, not on the ATTACH line
            attaches[rel] = attaches.get(rel, 0) + text.count('else [""]')
    assert connects == {k: n for k, (n, _why) in _DIRECT_SQLCIPHER_CONNECTS.items()}, connects
    assert attaches == {k: n for k, (n, _why) in _KEYLESS_ATTACHES.items()}, attaches
    assert no_key == {k: n for k, (n, _why) in _NO_KEY_ATTACHES.items()}, no_key


# --- the reads' findings on 40ac91cff ---------------------------------------------------------------------------------- #


@needs_driver
def test_a_close_that_fails_keeps_the_file_marked(tmp_path):
    """A close from another thread of a ``check_same_thread`` connection raises and leaves it open: the marking stays, so
    no standard-library open lands beside it; the owner's own close then releases it."""
    import threading

    p = _plain(tmp_path / "store.db")
    con = connect_mod.connect(p, sqlcipher_host=True, check_same_thread=True)
    try:
        errors: list[BaseException] = []

        def close_elsewhere() -> None:
            try:
                con.close()
            except BaseException as exc:  # noqa: BLE001 - the refusal is what is looked at
                errors.append(exc)

        t = threading.Thread(target=close_elsewhere)
        t.start()
        t.join()
        assert errors, "the driver let another thread close the connection"
        assert con.execute("SELECT x FROM t").fetchone() == (1,)
        assert hosted_holds(p), "a failed close released the marking while the connection stays open"
        with pytest.raises(SharedOpenRefused):
            sqlite3.connect(p)
    finally:
        con.close()
    assert not hosted_holds(p)


@needs_driver
@posix_only
def test_two_hosted_opens_of_one_file_do_not_pass_each_other_beside_a_standard_holder(tmp_path, monkeypatch):
    """One hosted open at a time: a second one of the same file cannot count a first one's marking, still being checked,
    as a verified hosting and skip its own descriptor reads."""
    import threading
    import time

    p = _plain(tmp_path / "store.db")
    real = connect_mod._descriptors_on
    first_in_scan = threading.Event()

    def slow(ident):
        if not first_in_scan.is_set():
            first_in_scan.set()
            time.sleep(1.0)  # b starts during this and reaches the open while a still holds the one-at-a-time lock
        return real(ident)

    monkeypatch.setattr(connect_mod, "_descriptors_on", slow)
    held = sqlite3.connect(p)
    results: dict[str, object] = {}

    def host(name: str) -> None:
        try:
            results[name] = connect_mod.connect(p, sqlcipher_host=True, check_same_thread=False)
        except BaseException as exc:  # noqa: BLE001 - the outcome is what is looked at
            results[name] = exc

    try:
        a = threading.Thread(target=host, args=("a",))
        a.start()
        assert first_in_scan.wait(5)
        b_started = threading.Event()

        def host_b() -> None:
            b_started.set()
            host("b")

        b = threading.Thread(target=host_b)
        b.start()
        assert b_started.wait(5)
        a.join()
        b.join()
    finally:
        held.close()
        for r in results.values():
            if not isinstance(r, BaseException):
                r.close()
    assert isinstance(results["a"], SharedOpenRefused), results
    assert isinstance(results["b"], SharedOpenRefused), results
    assert not hosted_holds(p)


@needs_driver
@posix_only
def test_a_connection_collected_unclosed_is_closed_before_its_file_is_released(tmp_path):
    """Garbage collection of a hosted connection held in a cycle with an object whose ``__del__`` opens the same file
    through the standard library: that open is refused, or it comes after the sqlcipher3 handle is closed (never two
    descriptors on the file at once). A weak-reference finalizer would release first and let it in beside the handle."""
    p = _plain(tmp_path / "store.db")
    ident = connect_mod._file_ident(p)
    seen: dict[str, object] = {}

    class Peer:
        def __del__(self):
            try:
                s = sqlite3.connect(p)
            except SharedOpenRefused:
                seen["refused"] = True
                return
            seen["descriptors"] = connect_mod._descriptors_on(ident)
            s.close()

    conn = connect_mod.connect(p, sqlcipher_host=True, check_same_thread=False)
    peer = Peer()
    peer.conn, conn.peer = conn, peer  # one garbage cycle holding both
    del conn, peer
    gc.collect()
    assert seen.get("refused") or seen.get("descriptors") == 1, seen
    assert not hosted_holds(p)


@needs_driver
def test_a_release_never_waits_on_the_lock(tmp_path):
    """A close can run inside garbage collection while another thread holds the lock: the release is queued and applied
    by the next holder, never waited for."""
    import threading

    p = _plain(tmp_path / "store.db")
    con = connect_mod.connect(p, sqlcipher_host=True, check_same_thread=False)
    taken, go = threading.Event(), threading.Event()

    def hold() -> None:
        with connect_mod._HOSTED_LOCK:
            taken.set()
            go.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    try:
        assert taken.wait(5)
        closer = threading.Thread(target=con.close)
        closer.start()
        closer.join(5)
        assert not closer.is_alive(), "the release waited on the lock"
        assert connect_mod._RELEASES, "the release was not queued"
    finally:
        go.set()
        t.join()
    assert not hosted_holds(p)
    assert not connect_mod._RELEASES


@posix_only
def test_on_a_volume_without_inode_numbers_files_are_told_apart_by_path(tmp_path, monkeypatch):
    """FAT/exFAT and some network mounts give every file ``st_ino == 0``: keyed by (device, 0) every file of the volume
    would be one file, so every hosted open there would be refused and every standard open blocked while one is hosted."""
    from tests.os_scope import scope_os

    def no_inode(st):
        return os.stat_result((st[0], 0, *st[2:10]))

    scope_os(monkeypatch, connect_mod, stat=lambda p, *a, **k: no_inode(os.stat(p, *a, **k)),
             fstat=lambda fd: no_inode(os.fstat(fd)))
    a = _plain(tmp_path / "a.db")
    b = _plain(tmp_path / "b.db")
    ia, ib = connect_mod._file_ident(a), connect_mod._file_ident(b)
    assert ia != ib and isinstance(ia[1], str)
    held = sqlite3.connect(a)
    try:
        got_a, got_b = connect_mod._descriptors_on(ia), connect_mod._descriptors_on(ib)
    finally:
        held.close()
    if os.path.isdir("/proc/self/fd"):
        assert got_a == 1 and got_b == 0
    else:  # descriptors on such a volume cannot be named: refused, never counted as another file's
        assert got_a == -1


@needs_driver
@posix_only
def test_a_keyless_attach_of_a_plaintext_file_a_standard_connection_holds_is_refused(tmp_path):
    """``ATTACH ... KEY ''`` through sqlcipher3 opens the plaintext file through its SQLite: refused while the standard
    library holds it (``connect.attach`` and the lane merge's own ATTACH)."""
    from sqlcipher3 import dbapi2 as sqc

    from src.backup import lane_merge

    p = _plain(tmp_path / "member.db")
    keyed = sqc.connect(":memory:")
    held = sqlite3.connect(p)
    try:
        with pytest.raises(SharedOpenRefused):
            connect_mod.attach(keyed, p, "m")
        with pytest.raises(lane_merge.LaneMemberInUse):
            lane_merge._attach(keyed, p, [None])
        assert not keyed.execute("SELECT name FROM pragma_database_list WHERE name IN ('m', 'inc')").fetchall()
    finally:
        held.close()
    connect_mod.attach(keyed, p, "m")  # alone, it attaches
    assert keyed.execute("SELECT x FROM m.t").fetchone() == (1,)
    keyed.close()


@needs_driver
def test_a_lane_member_that_cannot_be_checked_is_a_counted_failure_not_in_use(tmp_path, monkeypatch):
    """Where this system cannot list its own open files, waiting does not help: the lane merge counts the try (so the
    lane reaches its limit) rather than calling the member in use (which is never counted). (A library part reads as
    unreadable there: the part rewrite test.)"""
    from sqlcipher3 import dbapi2 as sqc

    from src.backup import lane_merge

    p = _plain(tmp_path / "member.db")
    keyed = sqc.connect(":memory:")
    monkeypatch.setattr(connect_mod, "_descriptors_on", lambda ident: -1)
    try:
        with pytest.raises(lane_merge.LaneMergeError) as caught:
            lane_merge._attach(keyed, p, [None])
        assert not isinstance(caught.value, lane_merge.LaneMemberInUse)
        assert "could not be checked" in str(caught.value)
    finally:
        keyed.close()


@needs_driver
@posix_only
def test_a_refused_standard_open_leaves_no_open_counted_in_flight(tmp_path):
    """R789's hook counts every ``sqlite3.connect`` as in flight until its handle exists; a refused one never gets a
    handle, so the refusal takes its mark back (else header readers park for a minute after each refusal)."""
    import threading

    p = _plain(tmp_path / "store.db")
    con = connect_mod.connect(p, sqlcipher_host=True)
    try:
        before = len(connect_mod._audit_pending.get(threading.get_ident(), []))  # an earlier failed open may be counted
        with pytest.raises(SharedOpenRefused):
            sqlite3.connect(p)
        assert len(connect_mod._audit_pending.get(threading.get_ident(), [])) == before
    finally:
        con.close()


@needs_driver
@posix_only
def test_the_first_descriptor_read_refuses_before_sqlcipher3_opens_anything(tmp_path):
    """A standard holder: the driver is never called (an open, then a close on refusal, would drop the holder's POSIX
    locks on the file)."""
    from sqlcipher3 import dbapi2 as sqc

    p = _plain(tmp_path / "store.db")
    calls: list[object] = []

    def opener(factory):
        calls.append(factory)
        return sqc.connect(str(p), factory=factory)

    held = sqlite3.connect(p)
    try:
        with pytest.raises(SharedOpenRefused):
            connect_mod.open_hosted(p, opener)
    finally:
        held.close()
    assert calls == [], "sqlcipher3 opened the file beside the standard holder"
    assert not hosted_holds(p)


@needs_driver
@posix_only
def test_the_second_descriptor_read_refuses_a_holder_that_came_during_the_open(tmp_path, monkeypatch):
    """No holder before the open, one beside the new connection after it: refused, the new connection closed, the
    file not left marked."""
    from sqlcipher3 import dbapi2 as sqc

    p = _plain(tmp_path / "store.db")
    reads = iter([0, 2])
    monkeypatch.setattr(connect_mod, "_descriptors_on", lambda ident: next(reads))
    made: list[object] = []

    def opener(factory):
        made.append(sqc.connect(str(p), factory=factory))
        return made[-1]

    with pytest.raises(SharedOpenRefused):
        connect_mod.open_hosted(p, opener)
    assert len(made) == 1
    with pytest.raises(sqc.ProgrammingError):
        made[0].execute("SELECT 1")  # closed
    assert not hosted_holds(p)


@needs_driver
def test_a_release_inside_a_held_section_is_applied_after_it_and_never_lost(tmp_path):
    """A close inside a section that holds the lock (a finalizer run in the middle of an update of the counts) only
    queues its release; the section's end or the next holder applies it, so no count is lost (a lost one would leave
    the file refused for good)."""
    p = _plain(tmp_path / "store.db")
    c1 = connect_mod.connect(p, sqlcipher_host=True)
    c2 = connect_mod.connect(p, sqlcipher_host=True)  # the same file, already hosted
    with connect_mod._hosted_locked():
        c1.close()
        assert connect_mod._RELEASES, "the nested release was applied in the middle of the section"
    assert not connect_mod._RELEASES, "the outermost section's end did not apply the queued release"
    assert hosted_holds(p), "c2 still holds it"
    c2.close()
    assert not hosted_holds(p)
    assert not connect_mod._RELEASES


def test_the_refusal_keeps_its_own_words_in_a_record():
    """A refused merge reaches the user through a record (the import queue, the restore failure text), which withholds a
    database driver's text; the refusal's words are fixed sentences of ours, so they are kept, and the two kinds read
    differently."""
    from src.monitoring.secret_scrub import is_driver_error, record_text

    held, unknown = SharedOpenRefused(), SharedOpenRefused(cannot_tell=True)
    assert not is_driver_error(held) and not is_driver_error(unknown)
    assert "another connection of this app" in record_text(held)
    assert "could not be checked" in record_text(unknown)

    class Other(SharedOpenRefused):  # a subclass is not vouched for: its words could be anything
        pass

    assert is_driver_error(Other())
    changed = SharedOpenRefused()
    changed.args = ("/home/someone/store.db key=x",)  # words that are no longer its own are withheld
    assert is_driver_error(changed) and "/home/someone" not in record_text(changed)
    noted = SharedOpenRefused()
    noted.add_note("/home/someone/store.db")  # a note would print beside the words
    assert is_driver_error(noted)


def test_the_refusal_survives_copy_and_pickle_with_its_kind():
    """BaseException rebuilds as ``cls(*args)``; this one takes no positional message, so it says how to rebuild itself
    (a refusal sent back from a worker process keeps its kind)."""
    import copy
    import pickle

    for e in (SharedOpenRefused(), SharedOpenRefused(cannot_tell=True)):
        for back in (copy.copy(e), copy.deepcopy(e), pickle.loads(pickle.dumps(e))):
            assert type(back) is SharedOpenRefused
            assert back.cannot_tell is e.cannot_tell and back.args == e.args


@needs_driver
def test_the_standard_open_hook_applies_a_queued_release_before_it_refuses(tmp_path):
    """A release queued while another thread held the lock is applied by the next standard open itself, which then
    goes ahead (nothing holds the file any more)."""
    import threading

    p = _plain(tmp_path / "store.db")
    con = connect_mod.connect(p, sqlcipher_host=True, check_same_thread=False)
    taken, go = threading.Event(), threading.Event()

    def hold() -> None:
        with connect_mod._HOSTED_LOCK:
            taken.set()
            go.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    assert taken.wait(5)
    con.close()  # queued: the lock is held elsewhere
    go.set()
    t.join()
    gc.collect()  # no stray finalizer may drain the queue between here and the assert
    with connect_mod._HOSTED_LOCK:
        assert list(connect_mod._RELEASES) == [connect_mod._file_ident(p)]
    sqlite3.connect(p).close()  # the hook drains first: no refusal
    assert not connect_mod._RELEASES


@needs_driver
@posix_only
def test_a_marking_left_by_a_refused_open_whose_close_failed_is_checked_again(tmp_path, monkeypatch):
    """A refused open whose close fails stays marked (refused, never shared) but was never verified: the next hosted open
    of the file reads the descriptors again rather than taking the marking as a checked hosting."""
    from sqlcipher3 import dbapi2 as sqc

    p = _plain(tmp_path / "store.db")
    reads: list[int] = []
    real = connect_mod._descriptors_on
    answers = iter([0, 2])  # first read: alone; second read: a holder arrived during the open

    def counted(ident):
        reads.append(1)
        return next(answers, None) if len(reads) <= 2 else real(ident)

    monkeypatch.setattr(connect_mod, "_descriptors_on", counted)
    kept: list = []

    def opener(factory):
        class Stuck(factory):
            fail = True

            def close(self):
                if Stuck.fail:
                    raise sqc.ProgrammingError("simulated failed close")
                super().close()

        kept.append(sqc.connect(str(p), factory=Stuck))
        return kept[-1]

    with pytest.raises(SharedOpenRefused):
        connect_mod.open_hosted(p, opener)
    assert hosted_holds(p), "a failed close must keep the marking"
    try:
        before = len(reads)
        with pytest.raises(SharedOpenRefused):  # the stuck connection's own descriptor is on it: refused
            connect_mod.open_hosted(p, lambda f: sqc.connect(str(p), factory=f))
        assert len(reads) > before, "the unverified marking was taken as a checked hosting"
    finally:
        type(kept[0]).fail = False
        kept[0].close()
    assert not hosted_holds(p)
    assert connect_mod._file_ident(p) not in connect_mod._UNVERIFIED


@needs_driver
@posix_only
def test_a_name_that_leads_to_another_file_by_the_end_of_the_open_is_refused(tmp_path):
    """The file checked is the one named before the open; if the name leads elsewhere once the driver has opened it, the
    opened file was never checked: refused and closed. That holds for a second open of a file already hosted too, which
    skips the descriptor reads (the first hosting was checked, not the file the name now leads to)."""
    from sqlcipher3 import dbapi2 as sqc

    p = _plain(tmp_path / "store.db")
    other = _plain(tmp_path / "other.db")
    first = connect_mod.connect(p, sqlcipher_host=True)  # hosted and checked
    old = connect_mod._file_ident(p)
    made: list = []

    def opener(factory):
        os.replace(other, p)  # the name now leads to another file
        made.append(sqc.connect(str(p), factory=factory))
        return made[-1]

    try:
        with pytest.raises(SharedOpenRefused):
            connect_mod.open_hosted(p, opener)
        with pytest.raises(sqc.ProgrammingError):
            made[0].execute("SELECT 1")  # closed
        assert connect_mod._HOSTED.get(old) == 1, "the refused open's count was not given back"
    finally:
        first.close()
    assert old not in connect_mod._HOSTED


def test_words_that_only_compare_equal_are_not_its_own():
    """A string that compares equal to a fixed sentence but prints otherwise is not vouched for."""
    from src.database.connect import _HELD_BESIDE
    from src.monitoring.secret_scrub import is_driver_error

    class Sly(str):
        def __str__(self) -> str:
            return "/home/someone/store.db"

    e = SharedOpenRefused()
    e.args = (Sly(_HELD_BESIDE),)
    assert is_driver_error(e)
