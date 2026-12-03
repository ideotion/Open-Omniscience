"""Row 409 writes-on condition (5): the empty-source delete looks through every corpus file.

The newsletter-attach undo deletes a source it created once that source holds no article. With segment files, "no article"
must mean none in the shared file AND none in any segment; a segment that cannot be read (or a bulk load's reserved one, or
a registry that changes while the check runs) means "unknown", and an unknown source is kept, with nothing written anywhere.
Without segments the delete runs as before."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from src.database import at_rest_state, segment_delete, segment_open, segment_write
from tests._app_engine import app_sqlite_engine
from tests.test_segment_delete import _put, _seg_file, _shared_dump, _two_segments

_LADDER = "new-email-source"


# The fixtures of tests/test_segment_delete.py (stage 4b), repeated here so this file stands alone.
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
    con.execute("INSERT INTO sources (id, name, domain) VALUES (7, 'seven', 'seven.test'), (8, 'eight', 'eight.test')")
    con.execute(
        "INSERT INTO keywords (id, term, normalized_term, mention_count, article_count) VALUES"
        " (3, 'harbour', 'harbour', 0, 0), (4, 'unused', 'unused', 0, 0), (5, 'segonly', 'segonly', 0, 0)"
    )
    yield con
    con.close()


@pytest.fixture()
def session(data, shared):
    from sqlalchemy.orm import Session

    eng = app_sqlite_engine(data / "open_omniscience.db")
    s = Session(eng)
    yield s
    s.close()
    eng.dispose()


@pytest.fixture(autouse=True)
def _no_writer_left():
    yield
    assert not segment_write._WRITER_LOCK.locked(), "every test closes its writer"


def _add_import_source(shared, sid: int = 9) -> None:
    shared.execute(
        "INSERT INTO sources (id, name, domain, enabled, source_type) VALUES (?, 'letter', ?, 0, 'newsletter')",
        (sid, f"letter{sid}.test"),
    )


def _source_exists(shared, sid: int = 9) -> bool:
    return shared.execute("SELECT COUNT(*) FROM sources WHERE id = ?", (sid,)).fetchone()[0] == 1


def _segment_article_of(shared, sid: int = 9) -> None:
    w = segment_write.open_writer(shared)
    try:
        with w.transaction() as t:
            _put(t, shared, sid, 1)
    finally:
        w.close()


def _seg_bytes(data) -> dict[int, bytes]:
    return {n: _seg_file(data, n).read_bytes() for n in (1, 2) if _seg_file(data, n).exists()}


# --- the function ---------------------------------------------------------------------------------------------------------


def test_without_segments_an_empty_source_is_deleted_and_one_with_an_article_is_kept(session, shared):
    _add_import_source(shared)
    assert segment_delete.delete_source_if_empty(session, 9) is True
    assert not _source_exists(shared)
    # source 7 holds a shared-file article: kept
    shared.execute(
        "INSERT INTO articles (url, canonical_url, title, content, source_id, hash)"
        " VALUES ('https://7.test/s', 'https://7.test/s', 't', 'body', 7, 'hs7')"
    )
    assert segment_delete.delete_source_if_empty(session, 7) is False
    assert _source_exists(shared, 7)


def test_a_source_whose_only_article_is_in_a_segment_is_kept_and_nothing_is_written(data, session, shared):
    _add_import_source(shared)
    _two_segments(shared)
    _segment_article_of(shared)
    dump, segs = _shared_dump(shared), _seg_bytes(data)
    assert segment_delete.delete_source_if_empty(session, 9) is False
    assert _source_exists(shared)
    assert _shared_dump(shared) == dump and _seg_bytes(data) == segs
    assert segment_delete.pending_deletions(session) == {}


def test_a_source_empty_in_every_file_is_deleted_and_no_segment_is_written(data, session, shared):
    _add_import_source(shared)
    _two_segments(shared)
    segs = _seg_bytes(data)
    assert segment_delete.delete_source_if_empty(session, 9) is True
    assert not _source_exists(shared)
    assert _seg_bytes(data) == segs, "no segment row named the source: no segment is touched"
    assert segment_delete.pending_deletions(session) == {}, "no intent is left behind"


def test_an_unreadable_segment_keeps_the_source_and_writes_nothing(data, session, shared):
    _add_import_source(shared)
    _two_segments(shared)
    os.replace(_seg_file(data, 1), data / "away.db")  # segment 1 is missing: its content is unknown
    dump, seg2 = _shared_dump(shared), _seg_file(data, 2).read_bytes()
    assert segment_delete.delete_source_if_empty(session, 9) is False
    assert _source_exists(shared)
    assert _shared_dump(shared) == dump and _seg_file(data, 2).read_bytes() == seg2


def test_a_damaged_segment_keeps_the_source(data, session, shared):
    _add_import_source(shared)
    _two_segments(shared)
    _seg_file(data, 2).write_bytes(b"not a database" * 100)
    dump = _shared_dump(shared)
    assert segment_delete.delete_source_if_empty(session, 9) is False
    assert _source_exists(shared) and _shared_dump(shared) == dump


def test_with_the_switch_off_a_registry_naming_segments_keeps_the_source(data, session, shared, monkeypatch):
    _add_import_source(shared)
    _two_segments(shared)
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", False)
    dump = _shared_dump(shared)
    assert segment_delete.delete_source_if_empty(session, 9) is False
    assert _source_exists(shared) and _shared_dump(shared) == dump


def test_a_bulk_load_in_progress_keeps_the_source(data, session, shared):
    _add_import_source(shared)
    _two_segments(shared)
    load = segment_write.open_bulk_load(shared)
    try:
        dump = _shared_dump(shared)
        assert segment_delete.delete_source_if_empty(session, 9) is False
        assert _source_exists(shared) and _shared_dump(shared) == dump
    finally:
        load.abandon()


def test_a_registry_that_changes_during_the_check_keeps_the_source(data, session, shared, monkeypatch):
    _add_import_source(shared)
    _two_segments(shared)
    real = segment_delete.segments_to_reach
    calls = []

    def changing(s):
        calls.append(1)
        segs = real(s)
        return segs if len(calls) == 1 else segs[:-1]  # a different registry at the second read

    monkeypatch.setattr(segment_delete, "segments_to_reach", changing)
    dump = _shared_dump(shared)
    assert segment_delete.delete_source_if_empty(session, 9) is False
    assert len(calls) == 2, "the registry is read again after the delete is flushed"
    assert _source_exists(shared) and _shared_dump(shared) == dump


def test_a_source_with_a_delete_in_progress_is_left_to_that_delete(data, session, shared):
    _add_import_source(shared)
    _two_segments(shared)
    shared.execute("INSERT INTO derived_meta (key, value) VALUES (?, '{}')", (segment_delete.INTENT_PREFIX + "9",))
    dump = _shared_dump(shared)
    assert segment_delete.delete_source_if_empty(session, 9) is False
    assert _source_exists(shared) and _shared_dump(shared) == dump


def test_an_empty_source_the_callers_condition_refuses_is_kept(data, session, shared):
    _add_import_source(shared)
    _two_segments(shared)
    assert segment_delete.delete_source_if_empty(session, 9, may_delete=lambda src: bool(src.enabled)) is False
    assert _source_exists(shared)
    assert segment_delete.delete_sources_if_empty(session, [9], may_delete=lambda src: False) == {9: "empty"}


def test_the_callers_condition_reads_the_row_as_the_file_holds_it_not_the_sessions_earlier_copy(session, shared):
    """Review fix 2: the caller had the source in its session before the call; a person enables it meanwhile (another
    connection). The condition must judge the row as the file holds it under the lock, so the source is kept."""
    from src.database.models import Source

    _add_import_source(shared)
    # The caller's own copy, read before the gate and HELD (the identity map holds objects weakly: a copy nobody holds is
    # dropped and read again anyway, which is why a probe that does not hold it sees a fresh read).
    held = session.get(Source, 9)
    assert held.enabled is False
    shared.execute("UPDATE sources SET enabled = 1 WHERE id = 9")
    assert segment_delete.delete_source_if_empty(session, 9, may_delete=lambda s: not s.enabled) is False
    assert _source_exists(shared)
    assert held.enabled  # the caller's copy now reads as the file holds it


def _racing_article(path: Path, timeout: float):
    con = sqlite3.connect(path, timeout=timeout)
    try:
        con.execute(
            "INSERT INTO articles (url, canonical_url, title, content, source_id, hash)"
            " VALUES ('https://race.test/x', 'https://race.test/x', 't', 'body', 9, 'hrace9')"
        )
        con.commit()
    finally:
        con.close()


def _race_rows(shared) -> int:
    return shared.execute("SELECT COUNT(*) FROM articles WHERE url = 'https://race.test/x'").fetchone()[0]


def test_another_connection_cannot_commit_an_article_once_the_checks_start(data, session, shared):
    """Review fix 1: the shared file's write lock is taken before any check and held to the commit. A second connection
    (another process, for SQLite) trying to add an article for the source while the checks run is refused (busy), so
    the delete can never take an article it did not see."""
    _add_import_source(shared)
    _two_segments(shared)
    seen: list[str] = []

    def condition(src) -> bool:  # runs under the locks, between the emptiness checks and the delete
        try:
            _racing_article(data / "open_omniscience.db", timeout=0.2)
            seen.append("committed")
        except sqlite3.OperationalError as e:
            seen.append("locked" if "locked" in str(e) else str(e))
        return True

    assert segment_delete.delete_source_if_empty(session, 9, may_delete=condition) is True
    assert seen == ["locked"], "the second connection's insert was not blocked by the shared write lock"
    assert not _source_exists(shared) and _race_rows(shared) == 0


def test_a_shared_file_held_by_another_connection_ends_unknown_within_the_bounded_wait(data, session, shared, monkeypatch):
    """Review fix 3: the wait for the shared lock is bounded (the gate and every segment lock are held meanwhile); past it
    every source is "unknown", nothing is written, and the connection's own busy timeout is put back."""
    import time

    _add_import_source(shared)
    _two_segments(shared)
    monkeypatch.setattr(segment_delete, "SHARED_LOCK_WAIT_MS", 200)
    before = session.connection().exec_driver_sql("PRAGMA busy_timeout").scalar()
    session.rollback()
    other = sqlite3.connect(data / "open_omniscience.db", isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")  # another process mid-commit holds the shared write lock
        t0 = time.monotonic()
        assert segment_delete.delete_sources_if_empty(session, [9]) == {9: "unknown"}
        assert time.monotonic() - t0 < 5, "waited the connection's 30 s, not the bounded wait"
        other.execute("ROLLBACK")
    finally:
        other.close()
    assert _source_exists(shared)
    assert session.connection().exec_driver_sql("PRAGMA busy_timeout").scalar() == before
    session.rollback()


def test_an_article_slipping_past_the_lock_is_never_deleted_with_the_source(data, session, shared, monkeypatch):
    """The reviewers' probe, with the lock taken away: an article committed between the check and the delete (as another
    process could, were the lock not held) is seen in the delete's cascade, and the whole delete is rolled back."""
    _add_import_source(shared)
    monkeypatch.setattr(segment_delete, "_hold_shared_write_lock", lambda *_a: None, raising=False)
    orig = session.delete

    def racing_delete(obj):
        shared.execute(
            "INSERT INTO articles (url, canonical_url, title, content, source_id, hash)"
            " VALUES ('https://race.test/x', 'https://race.test/x', 't', 'body', 9, 'hrace9')"
        )
        return orig(obj)

    monkeypatch.setattr(session, "delete", racing_delete)
    assert segment_delete.delete_source_if_empty(session, 9) is False
    assert _source_exists(shared) and _race_rows(shared) == 1, "the article and its source are kept"


# --- the newsletter-attach undo -------------------------------------------------------------------------------------------


def _attached_article(session, sid: int = 9) -> None:
    from src.database.models import Article

    session.add(Article(url="https://letter.test/1", canonical_url="https://letter.test/1", title="Letter", content="body", source_id=sid, hash="hletter1",
                        newsletter_attached_via=_LADDER))
    session.commit()


def _undo(session) -> dict:
    from src.api.ingestion import newsletter_attach_undo

    return newsletter_attach_undo(db=session)


def test_the_undo_keeps_a_created_source_that_still_has_an_article_in_a_segment(data, session, shared):
    _add_import_source(shared)
    _two_segments(shared)
    _segment_article_of(shared)
    _attached_article(session)
    out = _undo(session)
    assert out["restored"] == 1 and out["sources_deleted"] == []
    assert _source_exists(shared)


def test_the_undo_keeps_a_created_source_when_a_segment_cannot_be_read(data, session, shared):
    _add_import_source(shared)
    _two_segments(shared)
    _attached_article(session)
    os.replace(_seg_file(data, 1), data / "away.db")
    out = _undo(session)
    assert out["restored"] == 1 and out["sources_deleted"] == []
    assert _source_exists(shared)


def test_the_undo_deletes_a_created_source_empty_in_every_file(data, session, shared):
    _add_import_source(shared)
    _two_segments(shared)
    _attached_article(session)
    segs = _seg_bytes(data)
    out = _undo(session)
    assert out["restored"] == 1 and out["sources_deleted"] == ["letter9.test"]
    assert not _source_exists(shared)
    assert _seg_bytes(data) == segs


def test_the_undo_answers_what_it_kept_and_why_and_what_it_did_not_read(data, session, shared):
    """Review fix 3: "emptied" counts only sources empty in every file; a kept created source says why; the restore
    reads the shared file only, and says how many segment files it did not read."""
    _add_import_source(shared, 9)
    _add_import_source(shared, 10)
    _two_segments(shared)
    _segment_article_of(shared, 9)
    _attached_article(session, 9)
    from src.database.models import Article

    session.add(Article(url="https://letter.test/2", canonical_url="https://letter.test/2", title="Letter",
                        content="body", source_id=10, hash="hletter2", newsletter_attached_via=_LADDER))
    session.commit()
    out = _undo(session)
    assert out["restored"] == 2
    assert out["sources_deleted"] == ["letter10.test"]
    assert out["sources_kept"] == [{"id": 9, "reason": "has_articles"}]
    assert out["sources_emptied"] == 1, "source 9 still holds a segment article: not emptied"
    assert out["segments_not_read"] == 2


def test_the_undo_says_unknown_when_a_segment_cannot_be_read(data, session, shared):
    _add_import_source(shared)
    _two_segments(shared)
    _attached_article(session)
    os.replace(_seg_file(data, 1), data / "away.db")
    out = _undo(session)
    assert out["sources_kept"] == [{"id": 9, "reason": "unknown"}] and out["sources_emptied"] == 0


def test_without_segments_the_undo_reads_everything(session, shared):
    _add_import_source(shared)
    _attached_article(session)
    out = _undo(session)
    assert out["sources_deleted"] == ["letter9.test"] and out["sources_kept"] == [] and out["segments_not_read"] == 0


# --- row 742: one bad connection never skips the others' release ---------------------------------------------------------


class _SpyCon:
    """A segment connection that records the statements and the close it is given, and passes everything through."""

    def __init__(self, con, seg_no: int, log: list) -> None:
        self.con, self.seg_no, self.log = con, seg_no, log

    @property
    def in_transaction(self) -> bool:
        return self.con.in_transaction  # raises on a closed connection, as sqlite3's own does

    def execute(self, sql, *args):
        self.log.append((self.seg_no, sql))
        return self.con.execute(sql, *args)

    def close(self) -> None:
        self.log.append((self.seg_no, "close"))
        self.con.close()


def _is_closed(con) -> bool:
    try:
        con.execute("SELECT 1")
    except sqlite3.ProgrammingError:
        return True
    return False


@pytest.mark.parametrize("closed_early", [0, 1])
def test_a_connection_closed_early_never_skips_the_others_rollback_and_close(data, session, shared, monkeypatch, closed_early):
    """Row 742: reading ``in_transaction`` on a closed connection raises. The release must still roll back and close every
    other connection, release the write gate, and return the result instead of raising."""
    from src.database import writer

    _add_import_source(shared)
    _two_segments(shared)
    real, spies, log = segment_delete._open_all, [], []

    def spying(segs, key):
        cons = [(seg, _SpyCon(con, seg.seg_no, log)) for seg, con in real(segs, key)]
        spies.extend(con for _seg, con in cons)
        return cons

    def condition(src) -> bool:  # runs under every lock: one segment connection is closed before the release
        spies[closed_early].con.close()
        return False

    monkeypatch.setattr(segment_delete, "_open_all", spying)
    dump, segs = _shared_dump(shared), _seg_bytes(data)
    assert segment_delete.delete_sources_if_empty(session, [9], may_delete=condition) == {9: "empty"}
    assert len(spies) == 2
    other = spies[1 - closed_early]
    assert (other.seg_no, "ROLLBACK") in log, "the other connection's lock was not rolled back"
    assert sorted(n for n, what in log if what == "close") == [1, 2], "every connection is closed, the bad one included"
    assert all(_is_closed(s.con) for s in spies)
    assert writer.write_gate.depth_of_current_thread() == 0, "the write gate is released"
    assert _source_exists(shared) and _shared_dump(shared) == dump and _seg_bytes(data) == segs
    # Every segment is writable again: no lock was left behind.
    for n in (1, 2):
        con = sqlite3.connect(_seg_file(data, n), timeout=0.2)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("ROLLBACK")
        finally:
            con.close()


# --- row 741: a source named by ANY segment row is kept --------------------------------------------------------------------


def _segment_mention_naming(shared, sid: int, *, on_article_of: int = 7) -> None:
    """One article of ``on_article_of`` in the open segment, with a keyword mention whose own ``source_id`` is ``sid``.
    The segment writer refuses such a row (row 758), so the mention is written under its article's source and the copy is
    then changed in the file, as a file an earlier or another build wrote could hold it."""
    w = segment_write.open_writer(shared)
    try:
        with w.transaction() as t:
            (aid,) = t.add_articles([{
                "url": f"https://{on_article_of}.test/m{sid}", "canonical_url": f"https://{on_article_of}.test/m{sid}",
                "source_id": on_article_of, "title": "Harbour note", "content": "The harbour authority.", "hash": f"hm{sid}",
            }])
            t.add_rows("keyword_mentions", [{"keyword_id": 4, "article_id": aid, "source_id": on_article_of, "count": 1}])
        path = segment_open.corpus_folder() / str(w.seg.file_name)
    finally:
        w.close()
    raw = sqlite3.connect(path, isolation_level=None)
    try:
        raw.execute("UPDATE keyword_mentions SET source_id = ? WHERE article_id = ?", (sid, aid))
    finally:
        raw.close()


def test_a_source_named_only_by_a_segment_mention_is_kept_and_nothing_is_written(data, session, shared):
    """Row 741: no article of source 9 in any file, but a mention row in a segment names it. Deleting the source would
    leave that row naming nothing, so it is kept ("unknown"); a source no row names still goes in the same call."""
    _add_import_source(shared, 9)
    _add_import_source(shared, 10)
    _two_segments(shared)
    _segment_mention_naming(shared, 9)
    segs = _seg_bytes(data)
    assert segment_delete.delete_sources_if_empty(session, [9, 10]) == {9: "unknown", 10: "deleted"}
    assert _source_exists(shared, 9) and not _source_exists(shared, 10)
    assert _seg_bytes(data) == segs and segment_delete.pending_deletions(session) == {}
    dump = _shared_dump(shared)
    assert segment_delete.delete_source_if_empty(session, 9) is False
    assert _source_exists(shared, 9) and _shared_dump(shared) == dump


def test_the_undo_keeps_a_created_source_a_segment_mention_still_names(data, session, shared):
    _add_import_source(shared)
    _two_segments(shared)
    _segment_mention_naming(shared, 9)
    _attached_article(session)
    out = _undo(session)
    assert out["restored"] == 1 and out["sources_deleted"] == [] and out["sources_emptied"] == 0
    assert out["sources_kept"] == [{"id": 9, "reason": "unknown"}]
    assert _source_exists(shared)


def test_the_check_reads_every_listed_segment_column_that_names_a_source():
    """Row 741: the columns come from ``segment_schema.SHARED_REFERENCES``. tests/test_segment_schema.py pins that list
    against the models' FOREIGN KEYS only: a column that names a source without one (as ``keyword_mentions.source_id``
    does) is read only once it is added to ``SHARED_REFERENCES`` by hand."""
    from src.database.segment_schema import SHARED_REFERENCES

    wanted = {(t, c) for (t, c), shared_table in SHARED_REFERENCES.items() if shared_table == "sources"}
    assert {("articles", "source_id"), ("keyword_mentions", "source_id")} <= wanted
    assert set(segment_delete._source_columns()) == wanted
    assert segment_delete._source_columns()[0] == ("articles", "source_id"), "articles first: its answer is has_articles"


def test_a_source_column_the_segment_cannot_answer_for_keeps_every_source(data, session, shared, monkeypatch):
    """Row 741, fail closed: a column the check is told to read and the file does not have is an error, never "no row"."""
    _add_import_source(shared)
    _two_segments(shared)
    monkeypatch.setattr(segment_delete, "_source_columns", lambda: (("articles", "source_id"), ("keyword_mentions", "no_such_column")))
    dump = _shared_dump(shared)
    assert segment_delete.delete_sources_if_empty(session, [9]) == {9: "unknown"}
    assert _source_exists(shared) and _shared_dump(shared) == dump


# --- a segment lock lost before the commit: nothing is deleted -----------------------------------------------------------


@pytest.mark.parametrize("closed_early", [0, 1])
def test_a_segment_lock_lost_before_the_commit_keeps_every_source(data, session, shared, monkeypatch, closed_early):
    """A segment connection closed under the locks no longer holds its file's lock, so another process could commit an
    article of the source there before the shared delete commits. The delete is not made: every source "unknown"."""
    from src.database import writer

    _add_import_source(shared, 9)
    _add_import_source(shared, 10)
    _two_segments(shared)
    real, spies, log = segment_delete._open_all, [], []

    def spying(segs, key):
        cons = [(seg, _SpyCon(con, seg.seg_no, log)) for seg, con in real(segs, key)]
        spies.extend(con for _seg, con in cons)
        return cons

    def condition(src) -> bool:  # runs under every lock; the LAST source's call, so no later read meets the closed one
        if int(src.id) == 10:
            spies[closed_early].con.close()
        return True

    monkeypatch.setattr(segment_delete, "_open_all", spying)
    dump, segs = _shared_dump(shared), _seg_bytes(data)
    assert segment_delete.delete_sources_if_empty(session, [9, 10], may_delete=condition) == {9: "unknown", 10: "unknown"}
    assert _source_exists(shared, 9) and _source_exists(shared, 10)
    assert _shared_dump(shared) == dump and _seg_bytes(data) == segs
    assert all(_is_closed(s.con) for s in spies)
    assert writer.write_gate.depth_of_current_thread() == 0, "the write gate is released"
    for n in (1, 2):
        con = sqlite3.connect(_seg_file(data, n), timeout=0.2)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("ROLLBACK")
        finally:
            con.close()
    # the shared file is free again too, and a later call deletes as usual
    monkeypatch.setattr(segment_delete, "_open_all", real)
    assert segment_delete.delete_sources_if_empty(session, [9, 10]) == {9: "deleted", 10: "deleted"}


@pytest.mark.parametrize("rolled_back", [0, 1])
def test_a_segment_lock_given_up_in_place_then_a_row_committed_there_keeps_every_source(data, session, shared, monkeypatch, rolled_back):
    """Row 760: the other way a lock is lost. The segment connection stays OPEN but its transaction is rolled back in
    place, so it reads ``in_transaction`` False without raising; another connection (another process, for SQLite) then
    takes that file's write lock and commits an article of the source there, after every check has read the file. The
    delete is not made: every source of the call "unknown", the sources kept, and no delete is left for a later commit."""
    from src.database import writer

    _add_import_source(shared, 9)
    _add_import_source(shared, 10)
    _two_segments(shared)
    real, spies, log = segment_delete._open_all, [], []
    opened: dict[int, object] = {}
    late: list[str] = []

    def spying(segs, key):
        cons = [(seg, _SpyCon(con, seg.seg_no, log)) for seg, con in real(segs, key)]
        spies.extend(con for _seg, con in cons)
        opened.update({seg.seg_no: seg for seg, _con in cons})
        return cons

    def condition(src) -> bool:  # runs under every lock; the LAST source's call, so every check has read the segments
        if int(src.id) == 10:
            spy = spies[rolled_back]
            assert spy.con.in_transaction is True, "the lock was held up to here"
            spy.con.execute("ROLLBACK")
            assert spy.con.in_transaction is False and not _is_closed(spy.con), "not in a transaction, and not closed"
            # the writer's own open of the file (its checks, and the functions the file's triggers call), as another process's
            other = segment_write._open_read_write(opened[spy.seg_no], None)
            try:
                other.execute("BEGIN IMMEDIATE")  # the file's write lock is free: the rolled-back connection gave it up
                top = other.execute("SELECT MAX(id) FROM articles").fetchone()[0]
                other.execute(
                    "INSERT INTO articles (id, url, canonical_url, title, content, source_id, hash)"
                    " VALUES (?, 'https://9.test/late', 'https://9.test/late', 't', 'body', 9, 'hlate9')",
                    (top + 1,),
                )
                other.execute("COMMIT")
                late.append("committed")
            except Exception as exc:  # the delete answers "unknown" for any error: say here why the row was not committed
                late.append(repr(exc))
                raise
            finally:
                other.close()
        return True

    monkeypatch.setattr(segment_delete, "_open_all", spying)
    dump, segs = _shared_dump(shared), _seg_bytes(data)
    assert segment_delete.delete_sources_if_empty(session, [9, 10], may_delete=condition) == {9: "unknown", 10: "unknown"}
    assert late == ["committed"], "the other connection did commit its row in the window"
    assert not list(session.deleted), "no delete is left pending in the session"
    session.commit()  # a caller's later commit flushes nothing of the refused delete
    assert _source_exists(shared, 9) and _source_exists(shared, 10)
    assert _shared_dump(shared) == dump, "nothing was written to the shared file"
    seg_no, other_no = spies[rolled_back].seg_no, spies[1 - rolled_back].seg_no
    assert _seg_bytes(data)[other_no] == segs[other_no], "the other segment is untouched"
    con = sqlite3.connect(_seg_file(data, seg_no))
    try:
        assert con.execute("SELECT COUNT(*) FROM articles WHERE source_id = 9").fetchone()[0] == 1, "the late row is there, its source kept"
    finally:
        con.close()
    assert all(_is_closed(s.con) for s in spies)
    assert writer.write_gate.depth_of_current_thread() == 0, "the write gate is released"
    for n in (1, 2):
        con = sqlite3.connect(_seg_file(data, n), timeout=0.2)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("ROLLBACK")
        finally:
            con.close()
    # a later call sees the late article and keeps its source; the other source, empty everywhere, is deleted as usual
    monkeypatch.setattr(segment_delete, "_open_all", real)
    assert segment_delete.delete_sources_if_empty(session, [9, 10]) == {9: "has_articles", 10: "deleted"}
    assert _source_exists(shared, 9) and not _source_exists(shared, 10)
