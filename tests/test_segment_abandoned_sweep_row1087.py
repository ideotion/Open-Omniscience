"""R1040 (row 1087): a segment load that never finished leaves no file behind. At unlock, the file an ``abandoned`` registry
row names is overwritten in full and removed when it is positively half-built (no identity recorded, or a crash's journal
beside it). A file that records an identity, cannot be read, is not a regular single-named file, or is held for file work
is never removed."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from src.database import at_rest_state, segment_open, segment_write
from src.database import segments as sg
from src.database.connect import have_driver
from tests._app_engine import app_sqlite_engine
from tests.os_scope import scope_os

_PW = "row-1087-abandoned-sweep-test-passphrase"
sqlcipher_only = pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed")
posix_only = pytest.mark.skipif(os.name != "posix", reason="links and inode checks (POSIX)")


@pytest.fixture()
def data(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "OOS data"
    d.mkdir()
    (d / at_rest_state.RECORD_NAME).write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(d))
    import src.api.unlock as unlock

    monkeypatch.setattr(unlock, "main_db_path", lambda **_: d / "open_omniscience.db")
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: False)
    return d


@pytest.fixture()
def shared(data):
    from src.database.models import Base

    path = data / "open_omniscience.db"
    eng = app_sqlite_engine(path)
    Base.metadata.create_all(eng)
    eng.dispose()
    con = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    con.execute("INSERT INTO sources (id, name, domain) VALUES (7, 's', 's.test')")
    con.execute("INSERT INTO keywords (id, term, normalized_term) VALUES (3, 'harbour', 'harbour')")
    yield con
    segment_write._BULK_LOADING.clear()
    con.close()


def _factory(data: Path):
    return lambda: sqlite3.connect(data / "open_omniscience.db", isolation_level=None, check_same_thread=False)


def _article(n: int) -> dict:
    return {"url": f"https://s.test/{n}", "canonical_url": f"https://s.test/{n}", "source_id": 7,
            "title": f"Harbour report {n}", "content": f"The harbour authority published figures {n}.", "hash": f"h{n}"}


def _crashed_load(shared, key):
    """A load that wrote rows and then 'crashed': its connection gone without the give-up, its row abandoned by a settle."""
    load = segment_write.open_bulk_load(shared, key=key, size=50)
    with load.transaction() as t:
        ids = t.add_articles([_article(i) for i in range(5)])
        t.add_rows("keyword_mentions", [{"keyword_id": 3, "article_id": i, "source_id": 7, "count": 1} for i in ids])
    load._con.close()
    load._done = True  # the process died: nothing of this load runs again
    segment_write._BULK_LOADING.discard(load.seg.seg_no)
    assert sg.mark_abandoned(shared, load.seg.seg_no)
    path = segment_open.corpus_folder() / load.seg.file_name
    assert path.exists()
    return load, path


@posix_only
@pytest.mark.parametrize("encrypted", [False, pytest.param(True, marks=sqlcipher_only)])
def test_a_half_built_file_under_an_abandoned_row_is_overwritten_and_removed(data, shared, monkeypatch, encrypted):
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: encrypted)
    key = _PW if encrypted else None
    _load, path = _crashed_load(shared, key)
    overwritten: list[str] = []
    real = segment_open._overwrite_whole

    def spy(name, dfd, folder, ident):
        ok = real(name, dfd, folder, ident)
        if ok:
            overwritten.append(name)
        return ok

    monkeypatch.setattr(segment_open, "_overwrite_whole", spy)
    assert segment_open.sweep_abandoned_loads(_factory(data), key=key) == 1
    assert not path.exists() and not any(Path(str(path) + s).exists() for s in segment_open._SIDECARS)
    assert path.name in overwritten, "the file is overwritten in full before it is unlinked (the erase rules)"
    assert segment_open.sweep_abandoned_loads(_factory(data), key=key) == 0, "nothing is left to remove"


@posix_only
def test_a_journal_beside_the_file_marks_it_half_built(data, shared):
    _load, path = _crashed_load(shared, None)
    Path(str(path) + "-journal").write_bytes(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"\0" * 504)  # a hot journal's magic
    path.write_bytes(os.urandom(8192))  # the journal alone decides: the file itself is not read
    assert segment_open.sweep_abandoned_loads(_factory(data)) == 1
    assert not path.exists() and not Path(str(path) + "-journal").exists()


@posix_only
def test_a_file_that_records_an_identity_is_kept_even_under_an_abandoned_row(data, shared):
    load = segment_write.open_bulk_load(shared, size=50)
    with load.transaction() as t:
        t.add_articles([_article(1)])
    sealed = load.seal()
    shared.execute("UPDATE corpus_segments SET state = 'abandoned' WHERE seg_no = ?", (sealed.seg_no,))
    path = segment_open.corpus_folder() / sealed.file_name
    assert segment_open.sweep_abandoned_loads(_factory(data)) == 0
    assert path.exists(), "a complete segment is never removed by this sweep, whatever its row says"


@posix_only
def test_an_unreadable_file_is_kept(data, shared):
    _load, path = _crashed_load(shared, None)
    path.write_bytes(os.urandom(8192))  # neither a database nor a journal: nothing proves it half-built
    assert segment_open.sweep_abandoned_loads(_factory(data)) == 0
    assert path.exists()


@posix_only
def test_a_link_at_the_name_is_never_followed(data, shared, tmp_path):
    _load, path = _crashed_load(shared, None)
    target = tmp_path / "elsewhere.db"
    path.rename(target)
    path.symlink_to(target)
    assert segment_open.sweep_abandoned_loads(_factory(data)) == 0
    assert path.is_symlink() and target.exists() and target.stat().st_size > 0


@posix_only
def test_nothing_is_removed_while_the_files_are_held(data, shared):
    _load, path = _crashed_load(shared, None)
    with segment_open.exclusive_files(reopen=False):
        assert segment_open.sweep_abandoned_loads(_factory(data)) == 0
    assert path.exists()


def test_the_unlock_path_runs_the_sweep():
    import inspect

    src = inspect.getsource(segment_open.start_background_open)
    assert "sweep_abandoned_loads(" in src


@posix_only
def test_an_empty_journal_proves_nothing(data, shared):
    _load, path = _crashed_load(shared, None)
    path.write_bytes(os.urandom(8192))
    Path(str(path) + "-journal").write_bytes(b"\0" * 512)
    assert segment_open.sweep_abandoned_loads(_factory(data)) == 0
    assert path.exists()


@posix_only
def test_a_link_at_the_journal_name_proves_nothing(data, shared, tmp_path):
    _load, path = _crashed_load(shared, None)
    path.write_bytes(os.urandom(8192))
    hot = tmp_path / "hot"
    hot.write_bytes(b"\xd9\xd5\x05\xf9" + b"\1" * 508)
    Path(str(path) + "-journal").symlink_to(hot)
    assert segment_open.sweep_abandoned_loads(_factory(data)) == 0
    assert path.exists() and hot.exists()


@posix_only
@pytest.mark.parametrize("rows", [0, 2])
def test_a_meta_table_with_other_than_one_row(data, shared, rows):
    """No row: a load that never sealed, removed. Two rows: a damaged complete segment, kept (never removed on a guess)."""
    _load, path = _crashed_load(shared, None)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE IF NOT EXISTS segment_meta (seg_no INTEGER, id_lo INTEGER, id_hi INTEGER)")
    con.execute("DELETE FROM segment_meta")
    for i in range(rows):
        con.execute("INSERT INTO segment_meta (seg_no, id_lo, id_hi) VALUES (?, 1, 2)", (i,))
    con.commit()
    con.close()
    assert segment_open.sweep_abandoned_loads(_factory(data)) == (1 if rows == 0 else 0)
    assert path.exists() is (rows != 0)


@posix_only
def test_an_unreadable_meta_table_keeps_the_file(data, shared):
    _load, path = _crashed_load(shared, None)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE IF NOT EXISTS segment_meta (seg_no INTEGER, id_lo INTEGER, id_hi INTEGER)")
    con.commit()
    con.close()
    real = segment_open._half_built

    import src.database.connect as connect_mod
    real_connect = connect_mod.connect

    class _Broken:
        def __init__(self, con):
            self._con = con

        def execute(self, sql, *a):
            if "FROM segment_meta" in sql:
                raise sqlite3.DatabaseError("database disk image is malformed")
            return self._con.execute(sql, *a)

        def close(self):
            self._con.close()

    connect_mod.connect = lambda *a, **k: _Broken(real_connect(*a, **k))
    try:
        assert real(path.name, None, path.parent, None) is False
        assert segment_open.sweep_abandoned_loads(_factory(data)) == 0
    finally:
        connect_mod.connect = real_connect
    assert path.exists()


@posix_only
def test_a_file_overwritten_but_not_removed_is_removed_next_time(data, shared, monkeypatch):
    _load, path = _crashed_load(shared, None)
    size = path.stat().st_size
    path.write_bytes(b"\0" * size)  # what an earlier sweep leaves when the unlink was refused
    assert segment_open.sweep_abandoned_loads(_factory(data)) == 1
    assert not path.exists()


@posix_only
def test_a_refused_unlink_keeps_the_record_and_logs(data, shared, monkeypatch, caplog):
    _load, path = _crashed_load(shared, None)
    forgotten: list[Path] = []
    monkeypatch.setattr(at_rest_state, "forget_segment", lambda p: forgotten.append(p))
    real_unlink = os.unlink

    def refuse(p, *a, **k):
        if str(p).endswith(path.name):
            raise PermissionError(13, "held by another program")
        return real_unlink(p, *a, **k)

    scope_os(monkeypatch, segment_open, unlink=refuse)
    with caplog.at_level("WARNING"):
        assert segment_open.sweep_abandoned_loads(_factory(data)) == 0
    assert path.exists() and not forgotten
    assert any("could not be removed" in r.getMessage() for r in caplog.records)


@posix_only
def test_a_name_already_gone_drops_its_record(data, shared, monkeypatch):
    _load, path = _crashed_load(shared, None)
    path.unlink()
    forgotten: list[Path] = []
    monkeypatch.setattr(at_rest_state, "forget_segment", lambda p: forgotten.append(p))
    assert segment_open.sweep_abandoned_loads(_factory(data)) == 0
    assert forgotten == [path]


@posix_only
def test_a_walk_in_progress_holds_off_the_sweep(data, shared):
    _load, path = _crashed_load(shared, None)
    assert segment_open._REWRITE_SWEEP_LOCK.acquire(blocking=False)
    try:
        assert segment_open.sweep_abandoned_loads(_factory(data)) == 0
    finally:
        segment_open._REWRITE_SWEEP_LOCK.release()
    assert path.exists()


@posix_only
def test_the_open_at_unlock_removes_a_half_built_file(data, shared):
    _load, path = _crashed_load(shared, None)
    segment_open.start_background_open(_factory(data))
    assert not path.exists()


@posix_only
def test_side_files_are_overwritten_before_the_file_goes(data, shared, monkeypatch):
    _load, path = _crashed_load(shared, None)
    journal = Path(str(path) + "-journal")
    journal.write_bytes(b"\xd9\xd5\x05\xf9" + b"page image" * 50)
    order: list[str] = []
    real_ow, real_unlink = segment_open._overwrite_whole, os.unlink
    monkeypatch.setattr(segment_open, "_overwrite_whole",
                        lambda n, d, f, i: order.append("ow " + n) or real_ow(n, d, f, i))
    scope_os(monkeypatch, segment_open,
             unlink=lambda p, *a, **k: order.append("rm " + Path(str(p)).name) or real_unlink(p, *a, **k))
    assert segment_open.sweep_abandoned_loads(_factory(data)) == 1
    assert order.index("ow " + journal.name) < order.index("rm " + path.name)


@posix_only
def test_a_side_file_left_by_a_crash_after_the_unlink_goes_next_time(data, shared, monkeypatch):
    _load, path = _crashed_load(shared, None)
    journal = Path(str(path) + "-journal")
    path.unlink()
    journal.write_bytes(b"\0" * 512)  # what the overwrite left before the crash
    forgotten: list[Path] = []
    monkeypatch.setattr(at_rest_state, "forget_segment", lambda p: forgotten.append(p))
    assert segment_open.sweep_abandoned_loads(_factory(data)) == 0
    assert not journal.exists() and forgotten == [path]
