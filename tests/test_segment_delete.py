"""R826 stage 4b (docket row 409): a source delete and the keyword prune reach every segment file.

A delete refused because a segment is unavailable changes nothing anywhere; once started it finishes (never half-applied to
one segment), with the keyword counters exactly where a delete without segments leaves them; a source being deleted takes no
new segment row; the freed pages keep none of the deleted text; and an intent from another copy of the corpus is never
acted on without a person."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from src.database import at_rest_state, segment_delete, segment_open, segment_write
from src.database import segments as sg
from src.database.segments import SegmentError
from tests._app_engine import app_sqlite_engine

posix_only = pytest.mark.skipif(os.name != "posix", reason="inode checks (POSIX)")
_PLANT = "zqxvplantedharbourword"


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


def _put(t, shared, source_id: int, n: int, kw: int = 3, plant: bool = False) -> None:
    """``n`` articles of ``source_id``, each mentioning ``kw`` twice, the shared counters moved as ingest moves them."""
    ids = t.add_articles([
        {
            "url": f"https://{source_id}.test/{i}", "canonical_url": f"https://{source_id}.test/{i}", "source_id": source_id,
            "title": f"Harbour report {source_id}-{i}",
            "content": f"The harbour authority published figures {i}." + (f" {_PLANT}" if plant else ""),
            "hash": f"h{source_id}-{i}-{os.urandom(4).hex()}",
        }
        for i in range(n)
    ])
    t.add_rows("keyword_mentions", [{"keyword_id": kw, "article_id": i, "source_id": source_id, "count": 2} for i in ids])
    shared.execute("UPDATE keywords SET mention_count = mention_count + ?, article_count = article_count + ? WHERE id = ?",
                   (2 * n, n, kw))


def _two_segments(shared, *, plant: bool = False) -> None:
    """Segment 1 (closed) and segment 2 (open), each holding articles of sources 7 and 8."""
    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        _put(t, shared, 7, 3, plant=plant)
        _put(t, shared, 8, 2)
    w = segment_write.rollover(w)
    with w.transaction() as t:
        _put(t, shared, 7, 2, plant=plant)
        _put(t, shared, 8, 1, kw=5)
    w.close()


def _seg_file(data: Path, n: int) -> Path:
    return data / "corpus" / f"seg-{n}.db"


def _rows(data: Path, n: int, source_id: int) -> tuple[int, int]:
    con = sqlite3.connect(f"file:{_seg_file(data, n)}?mode=ro", uri=True)
    try:
        a = con.execute("SELECT COUNT(*) FROM articles WHERE source_id = ?", (source_id,)).fetchone()[0]
        m = con.execute("SELECT COUNT(*) FROM keyword_mentions WHERE source_id = ?", (source_id,)).fetchone()[0]
    finally:
        con.close()
    return a, m


def _counters(shared) -> dict[int, tuple[int, int]]:
    return {int(k): (int(m), int(a)) for k, m, a in shared.execute("SELECT id, mention_count, article_count FROM keywords")}


def _shared_dump(shared) -> list[str]:
    return list(shared.iterdump())


def test_without_segments_the_shared_delete_runs_as_before(session, shared):
    assert segment_delete.delete_source_everywhere(session, 7) is False
    from src.database.source_manager import SourceManager

    assert SourceManager(session=session).delete_source(7) is True
    assert shared.execute("SELECT COUNT(*) FROM sources WHERE id = 7").fetchone()[0] == 0


def test_a_source_is_deleted_from_every_segment_and_the_counters_end_exact(data, session, shared):
    _two_segments(shared)
    gens = {s.seg_no: s.generation for s in sg.registry(shared)}
    from src.database.source_manager import SourceManager

    assert SourceManager(session=session).delete_source(7) is True
    assert _rows(data, 1, 7) == (0, 0) and _rows(data, 2, 7) == (0, 0)
    assert _rows(data, 1, 8) == (2, 2) and _rows(data, 2, 8) == (1, 1), "another source's rows are untouched"
    assert shared.execute("SELECT COUNT(*) FROM sources WHERE id = 7").fetchone()[0] == 0
    # What is left: source 8's 2 articles on keyword 3 (2 mentions each) and its 1 on keyword 5.
    assert _counters(shared) == {3: (4, 2), 4: (0, 0), 5: (2, 1)}
    assert segment_delete.read_intent(session, 7) is None
    after = {s.seg_no: s.generation for s in sg.registry(shared)}
    assert after[1] > gens[1] and after[2] > gens[2], "each segment's generation was raised, in the file and the registry"


def test_a_delete_refused_for_an_unavailable_segment_changes_nothing_anywhere(data, session, shared):
    _two_segments(shared)
    os.replace(_seg_file(data, 1), data / "away.db")  # segment 1 is missing
    dump, seg2 = _shared_dump(shared), _seg_file(data, 2).read_bytes()
    from src.database.source_manager import SourceManager

    with pytest.raises(segment_delete.SourceDeleteRefused) as e:
        SourceManager(session=session).delete_source(7)
    assert e.value.seg_no == 1 and str(e.value) == "segment 1 unavailable"
    assert _shared_dump(shared) == dump, "the shared file: no intent, no counter, no row"
    assert _seg_file(data, 2).read_bytes() == seg2, "no other segment was written"
    assert segment_delete.pending_deletions(session) == {}


def test_a_segment_lost_midway_leaves_the_delete_pending_and_it_finishes_exactly(data, session, shared, monkeypatch):
    _two_segments(shared)
    assert segment_delete.refresh_run_token(session)  # R862: the run has started
    real = segment_delete._delete_in_segment

    def segment_2_fails(seg, con, source_id, g=0):
        if seg.seg_no == 2:
            raise OSError("the disk went away")
        return real(seg, con, source_id, g)

    monkeypatch.setattr(segment_delete, "_delete_in_segment", segment_2_fails)
    with pytest.raises(segment_delete.SourceDeletePending) as e:
        segment_delete.delete_source_everywhere(session, 7, adopt=True)
    assert e.value.seg_no == 2
    assert _rows(data, 1, 7) == (0, 0) and _rows(data, 2, 7) == (2, 2), "segment 1 whole, segment 2 untouched: never half"
    assert shared.execute("SELECT COUNT(*) FROM sources WHERE id = 7").fetchone()[0] == 1, "not deleted yet"
    assert _counters(shared)[3] == (14, 7), "the counters move only at the end"
    p = segment_delete.pending_deletions(session)[7]
    assert (p.seg_no, p.reason) == (2, "unavailable")
    with pytest.raises(SegmentError):  # a source being deleted takes no new segment row
        w = segment_write.open_writer(shared)
        try:
            with w.transaction() as t:
                _put(t, shared, 7, 1)
        finally:
            w.close()
    seg2 = sqlite3.connect(f"file:{_seg_file(data, 2)}?mode=ro", uri=True)
    try:
        art = seg2.execute("SELECT id FROM articles WHERE source_id = 7 LIMIT 1").fetchone()[0]
    finally:
        seg2.close()
    w = segment_write.open_writer(shared)
    try:
        with pytest.raises(SegmentError, match="being deleted"), w.transaction() as t:  # whatever the row's own source_id says
            t.add_rows("keyword_mentions", [{"keyword_id": 4, "article_id": art, "source_id": None, "count": 3}])
    finally:
        w.close()
    monkeypatch.setattr(segment_delete, "_delete_in_segment", real)
    assert segment_delete.finish_pending(session) == {"finished": 1, "pending": 0, "other_copy": 0, "put_back": 0, "dismissed": 0}
    assert _rows(data, 2, 7) == (0, 0) and shared.execute("SELECT COUNT(*) FROM sources WHERE id = 7").fetchone()[0] == 0
    assert _counters(shared) == {3: (4, 2), 4: (0, 0), 5: (2, 1)}, "the same end state as a delete that never stopped"
    assert segment_delete.pending_deletions(session) == {}


@posix_only
def test_an_intent_from_another_copy_of_the_corpus_is_never_acted_on_without_a_person(data, session, shared):
    _two_segments(shared)
    rec = {"v": 1, "file": [1, 2], "source": 7, "segments": [1, 2], "shifts": {"3": [10, 5]}}
    shared.execute("INSERT INTO derived_meta (key, value, updated_at) VALUES (?, ?, '2026-11-28 00:00:00')",
                   (segment_delete.INTENT_PREFIX + "7", json.dumps(rec)))
    seg1 = _seg_file(data, 1).read_bytes()
    assert segment_delete.finish_pending(session) == {"finished": 0, "pending": 0, "other_copy": 1, "put_back": 0, "dismissed": 0}
    assert _seg_file(data, 1).read_bytes() == seg1 and _rows(data, 1, 7) == (3, 3)
    assert segment_delete.pending_deletions(session)[7].reason == "other_copy"
    with pytest.raises(segment_delete.SourceDeletePending):
        segment_delete.delete_source_everywhere(session, 7)  # not adopted without a person
    from src.database.source_manager import SourceManager

    assert SourceManager(session=session).delete_source(7) is True  # a person's delete finishes it, with the stored shifts
    assert _counters(shared) == {3: (4, 2), 4: (0, 0), 5: (2, 1)}
    assert _rows(data, 1, 7) == (0, 0) and _rows(data, 2, 7) == (0, 0)


def test_a_merge_restore_never_carries_the_intent():
    from src.backup.merge import _MERGE_NOT_CARRIED

    assert "derived_meta" in _MERGE_NOT_CARRIED


def test_a_deleted_articles_text_is_not_left_in_the_segment_file(data, session, shared):
    _two_segments(shared, plant=True)
    for n in (1, 2):
        assert _PLANT.encode() in _seg_file(data, n).read_bytes()
    from src.database.source_manager import SourceManager

    SourceManager(session=session).delete_source(7)
    for n in (1, 2):
        raw = _seg_file(data, n).read_bytes()
        assert _PLANT.encode() not in raw, f"segment {n}: freed pages and the search index keep none of the deleted text"
        assert not Path(f"{_seg_file(data, n)}-journal").exists()


def test_the_keyword_prune_keeps_a_keyword_only_a_segment_uses_and_stops_at_an_unreadable_one(data, session, shared):
    from src.analytics.store import prune_orphan_keywords

    _two_segments(shared)
    out = prune_orphan_keywords(session, budget_s=0)
    left = {int(k) for (k,) in shared.execute("SELECT id FROM keywords")}
    assert out["refused_segment"] is None and left == {3, 5}, "4 is used nowhere; 3 and 5 only in segments"
    shared.execute("INSERT INTO keywords (id, term, normalized_term) VALUES (6, 'gone', 'gone')")
    os.replace(_seg_file(data, 2), data / "away.db")
    out = prune_orphan_keywords(session, budget_s=0)
    assert out["refused_segment"] == 2 and out["pruned"] == 0
    assert {int(k) for (k,) in shared.execute("SELECT id FROM keywords")} == {3, 5, 6}, "nothing pruned past an unread segment"


def test_with_the_switch_off_a_registry_naming_segments_refuses_the_delete(data, session, shared, monkeypatch):
    _two_segments(shared)
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", False)
    dump = _shared_dump(shared)
    with pytest.raises(segment_delete.SourceDeleteRefused):
        segment_delete.delete_source_everywhere(session, 7, adopt=True)
    assert _shared_dump(shared) == dump


def test_a_mention_naming_the_source_on_another_sources_article_is_kept(data, session, shared):
    """A mention's source_id is a denormalised copy a moved article does not update: what goes is decided by ARTICLE, as the
    shared file's cascade decides (security read 2 on stage 4b)."""
    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        _put(t, shared, 7, 1)
        ids = t.add_articles([{"url": "https://8.test/x", "canonical_url": "https://8.test/x", "source_id": 8,
                               "title": "Moved", "content": "Moved article.", "hash": "moved"}])
        t.add_rows("keyword_mentions", [{"keyword_id": 3, "article_id": ids[0], "source_id": 8, "count": 1}])
        shared.execute("UPDATE keywords SET mention_count = mention_count + 1, article_count = article_count + 1 WHERE id = 3")
    w.close()
    # Row 758: the writer refuses such a row, so it is put in the file as an earlier or another build would have left it.
    raw = sqlite3.connect(_seg_file(data, 1), isolation_level=None)
    try:
        raw.execute("UPDATE keyword_mentions SET source_id = 7 WHERE article_id = ?", (ids[0],))
    finally:
        raw.close()
    from src.database.source_manager import SourceManager

    SourceManager(session=session).delete_source(7)
    con = sqlite3.connect(f"file:{_seg_file(data, 1)}?mode=ro", uri=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM keyword_mentions WHERE article_id = ?", (ids[0],)).fetchone()[0] == 1
    finally:
        con.close()
    assert _counters(shared)[3] == (1, 1), "the counters count exactly the mention that is left"


def test_a_rerun_raises_the_registry_to_a_generation_an_interrupted_run_left_behind(data, session, shared, monkeypatch):
    """Step 3 committed in segment 1, then the run stopped: the rerun finds nothing left there and still raises the
    registry to the file's generation, so a copy of segment 1 from before the delete reads as an older copy."""
    _two_segments(shared)
    real = segment_delete._finish_in_shared
    monkeypatch.setattr(segment_delete, "_finish_in_shared", lambda *a: (_ for _ in ()).throw(OSError("the run stopped")))
    with pytest.raises(OSError):
        segment_delete.delete_source_everywhere(session, 7, adopt=True)
    session.rollback()
    on_disk = sg.segment_counters(sqlite3.connect(f"file:{_seg_file(data, 1)}?mode=ro", uri=True))[0]
    assert next(s for s in sg.registry(shared) if s.seg_no == 1).generation < on_disk
    monkeypatch.setattr(segment_delete, "_finish_in_shared", real)
    assert segment_delete.delete_source_everywhere(session, 7, adopt=True) is True
    assert next(s for s in sg.registry(shared) if s.seg_no == 1).generation == on_disk
    assert _counters(shared) == {3: (4, 2), 4: (0, 0), 5: (2, 1)}


def test_the_prune_reaches_a_segment_registered_during_its_pass(data, session, shared):
    """The registry is read again for every chunk: a rollover after the first question is asked too."""
    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        _put(t, shared, 8, 1)
    use = segment_delete.SegmentKeywordUse(session)
    try:
        assert use.used([3, 5]) == {3}
        w = segment_write.rollover(w)
        with w.transaction() as t:
            _put(t, shared, 8, 1, kw=5)
        w.close()
        session.rollback()  # the next chunk's own read of the registry
        assert use.used([3, 5]) == {3, 5}
    finally:
        use.close()


def test_a_corrupt_or_foreign_key_in_derived_meta_never_breaks_the_sources_list(data, session, shared):
    shared.execute("INSERT INTO derived_meta (key, value, updated_at) VALUES (?, 'null', '2026-11-28 00:00:00'),"
                   " (?, 'x', '2026-11-28 00:00:00')", (segment_delete.INTENT_PREFIX + "7", segment_delete.INTENT_PREFIX + "\u00b2"))
    assert set(segment_delete.pending_deletions(session)) == {7}
    assert segment_delete.deleting_source_ids(shared) == frozenset({7})


def test_every_sources_endpoint_shows_a_pending_source_s_count_as_not_read(data, session, shared):
    """R775: while a delete is pending its count is never shown as a number, on /api/sources/ and /api/sources/{id} as on
    the catalogue list."""
    from starlette.requests import Request

    from src.api import source_management

    shared.execute("INSERT INTO derived_meta (key, value, updated_at) VALUES (?, 'null', '2026-11-28 00:00:00')",
                   (segment_delete.INTENT_PREFIX + "7",))
    request = Request({"type": "http", "method": "GET", "path": "/api/sources/", "query_string": b"", "headers": []})
    listed = source_management.list_sources(
        request, enabled=None, priority=None, tags=None, tag_mode="any", languages=None, countries=None, types=None,
        q=None, group_id=None, limit=100, offset=0, db=session,
    )
    rows = {r["id"]: r for r in (listed["sources"] if isinstance(listed, dict) else listed)}
    assert (rows[7]["article_count"], rows[7]["count_basis"]) == (None, "not_read")
    assert rows[8]["count_basis"] != "not_read"
    one = source_management.get_source(request, 7, db=session)
    assert (one["article_count"], one["count_basis"]) == (None, "not_read")


def _index_follows_rows(path: Path) -> tuple[set[int], set[int]]:
    """(article ids, ids the search index holds a document for) of one file: equal when the index is in step (row 541)."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        arts = {r[0] for r in con.execute("SELECT id FROM articles")}
        docs = {r[0] for r in con.execute("SELECT id FROM article_fts_docsize")}
    finally:
        con.close()
    return arts, docs


def test_a_segment_source_delete_takes_each_deleted_articles_index_entry_with_it(data, session, shared):
    """Row 541 (R875, the coordinator's condition): the delete removes the index entry in the transaction that removes the
    row, in every segment file, so the search gate never meets an entry whose row is gone after a delete."""
    _two_segments(shared)
    from src.database.source_manager import SourceManager

    for n in (1, 2):
        arts, docs = _index_follows_rows(_seg_file(data, n))
        assert arts == docs and arts, n
    assert SourceManager(session=session).delete_source(7) is True
    for n in (1, 2):
        arts, docs = _index_follows_rows(_seg_file(data, n))
        assert arts == docs, (n, docs - arts)


def test_a_pending_segment_delete_finished_later_leaves_no_index_entry_behind(data, session, shared, monkeypatch):
    _two_segments(shared)
    assert segment_delete.refresh_run_token(session)
    real = segment_delete._delete_in_segment

    def segment_2_fails(seg, con, source_id, g=0):
        if seg.seg_no == 2:
            raise OSError("the disk went away")
        return real(seg, con, source_id, g)

    monkeypatch.setattr(segment_delete, "_delete_in_segment", segment_2_fails)
    with pytest.raises(segment_delete.SourceDeletePending):
        segment_delete.delete_source_everywhere(session, 7, adopt=True)
    for n in (1, 2):  # one segment done, one untouched: each file's index in step with its own rows meanwhile
        arts, docs = _index_follows_rows(_seg_file(data, n))
        assert arts == docs, (n, docs - arts)
    monkeypatch.setattr(segment_delete, "_delete_in_segment", real)
    assert segment_delete.finish_pending(session)["finished"] == 1
    for n in (1, 2):
        arts, docs = _index_follows_rows(_seg_file(data, n))
        assert arts == docs and not any(_rows(data, n, 7)), (n, docs - arts)
