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
    real = segment_delete._delete_in_segment

    def segment_2_fails(seg, con, source_id):
        if seg.seg_no == 2:
            raise OSError("the disk went away")
        return real(seg, con, source_id)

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
    monkeypatch.setattr(segment_delete, "_delete_in_segment", real)
    assert segment_delete.finish_pending(session) == {"finished": 1, "pending": 0, "other_copy": 0}
    assert _rows(data, 2, 7) == (0, 0) and shared.execute("SELECT COUNT(*) FROM sources WHERE id = 7").fetchone()[0] == 0
    assert _counters(shared) == {3: (4, 2), 4: (0, 0), 5: (2, 1)}, "the same end state as a delete that never stopped"
    assert segment_delete.pending_deletions(session) == {}


@posix_only
def test_an_intent_from_another_copy_of_the_corpus_is_never_acted_on_without_a_person(data, session, shared):
    _two_segments(shared)
    rec = {"v": 1, "file": [1, 2], "source": [7, "seven.test", "seven"], "segments": [1, 2], "shifts": {"3": [10, 5]}}
    shared.execute("INSERT INTO derived_meta (key, value, updated_at) VALUES (?, ?, '2026-11-28 00:00:00')",
                   (segment_delete.INTENT_PREFIX + "7", json.dumps(rec)))
    seg1 = _seg_file(data, 1).read_bytes()
    assert segment_delete.finish_pending(session) == {"finished": 0, "pending": 0, "other_copy": 1}
    assert _seg_file(data, 1).read_bytes() == seg1 and _rows(data, 1, 7) == (3, 3)
    assert segment_delete.pending_deletions(session)[7].reason == "other_copy"
    with pytest.raises(segment_delete.SourceDeletePending):
        segment_delete.delete_source_everywhere(session, 7)  # not adopted without a person
    from src.database.source_manager import SourceManager

    assert SourceManager(session=session).delete_source(7) is True  # a person's delete starts over, from what is here
    assert _counters(shared) == {3: (4, 2), 4: (0, 0), 5: (2, 1)}, "the stored shifts of the other copy were never used"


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
