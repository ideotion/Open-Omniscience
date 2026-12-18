"""Row 1019 (R1061): a plaintext file is never held by sqlcipher3 and the standard library's SQLite at once in one process.

sqlcipher3 and the standard library each carry their own SQLite, and two SQLite libraries in one process do not see each
other's POSIX locks (row 1020: a sqlcipher3 open of a plaintext file can truncate the ``-shm`` under a standard-library
connection, SIGBUS; its close can remove a ``-wal`` the other still uses). Every place that opens a plaintext file through
sqlcipher3 does it through ``connect.open_hosted``: refused while a standard-library connection of this process holds the
file (a descriptor on it), and every standard-library open of it (``sqlite3.connect``, the ``attach`` helper) refused until
the sqlcipher3 connection closes. The sites (R1061: an assertion and a test each): the merge's working copy
(``merge_corpus``, ``verify_merge``), a library part's rewrite (``segment_open._sqlcipher_host``) and the seal of a staged
plaintext member (``staged_key.seal_plaintext``)."""
from __future__ import annotations

import gc
import inspect
import os
import shutil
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
    from tests.test_segment_file_ops_r871 import _PW, _names, _res, _seg

    import json

    from src.database import at_rest_state, segment_open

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
            with segment_open.exclusive_files(reopen=False):
                with pytest.raises(segment_open.SegmentUnavailable) as e:
                    segment_open.rewrite_segment(_seg(1), key_to=_PW)
            assert e.value.reason == "in_use", repr(e.value)
            assert refused, "the refusal did not come from the hosting check"
            assert _names(d) == before, "a refused rewrite left a file"
        finally:
            held.close()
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
        assert str(e.value) == staged_key.NOT_PREPARED
        assert p.read_bytes() == before and not staged_key.is_keyed(p)
        assert not p.with_name(p.name + ".sealing").exists()
    finally:
        held.close()
    staged_key.seal_plaintext(p)  # alone, it seals
    try:
        assert staged_key.is_keyed(p)
    finally:
        staged_key.forget(p)


def test_every_keyless_sqlcipher3_open_of_a_plaintext_file_goes_through_the_hosting():
    """The sites, by source: ``_connect``'s ``sqlcipher_host`` branch and the seal open through ``open_hosted``; nothing
    else in ``src`` hands a path to sqlcipher3's ``connect`` except the key-proven opens of encrypted files, the in-memory
    probes and row 1020's private copies."""
    from src.backup import staged_key

    branch = inspect.getsource(connect_mod._connect)
    host_at = branch.index("if sqlcipher_host:")
    assert "open_hosted(" in branch[host_at:host_at + 1200]
    assert "open_hosted(" in inspect.getsource(staged_key.seal_plaintext)
    src = Path(connect_mod.__file__).resolve().parents[1]
    direct = sorted(
        f"{p.relative_to(src)}:{i}" for p in src.rglob("*.py") for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if ("sqc.connect(" in line or "sqlcipher3.connect(" in line) and "open_hosted" not in line
        and "factory=factory" not in line
    )
    reviewed = {
        # keyed opens of files whose header is encrypted (state True) or fresh encrypted files: one library only
        "database/connect.py", "backup/staged_key.py",
        # in-memory probes
        "database/verify.py", "monitoring/machine_record.py", "backup/lane_merge.py",
    }
    assert {d.split(":")[0] for d in direct} <= reviewed, direct
