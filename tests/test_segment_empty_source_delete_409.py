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


def test_the_callers_own_condition_is_read_under_the_gate(data, session, shared):
    _add_import_source(shared)
    _two_segments(shared)
    assert segment_delete.delete_source_if_empty(session, 9, may_delete=lambda src: bool(src.enabled)) is False
    assert _source_exists(shared)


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
