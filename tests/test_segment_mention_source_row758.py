"""Docket row 758 (row 409, segment files): a segment row that names a source itself.

(a) The segment writer refuses a keyword mention whose own ``source_id`` is not its article's source: the article is read
in the segment, whether it was written in the same transaction or before; when it cannot be read there the row is refused.
The whole transaction is refused, as for the writer's other refusals.

(b) The full source delete also removes, from every segment, a mention that names the deleted source and has NO article
row (a file an earlier or another build wrote). A mention that names the deleted source on an article of ANOTHER source is
that article's row and is kept, with the article."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from src.database import at_rest_state, segment_open, segment_write
from src.database import segments as sg
from src.database.segments import SegmentError
from tests._app_engine import app_sqlite_engine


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
    con.execute("INSERT INTO keywords (id, term, normalized_term, mention_count, article_count) VALUES"
                " (3, 'harbour', 'harbour', 0, 0)")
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


def _article(source_id: int, tag: str) -> dict:
    return {"url": f"https://x.test/{tag}", "canonical_url": f"https://x.test/{tag}", "source_id": source_id,
            "title": f"Harbour report {tag}", "content": f"The harbour authority published figures {tag}.",
            "hash": f"h-{tag}"}


def _mention(article_id: int, source_id: int | None) -> dict:
    return {"keyword_id": 3, "article_id": article_id, "source_id": source_id, "count": 1}


def _seg_file(data: Path, n: int) -> Path:
    return data / "corpus" / f"seg-{n}.db"


def _count(data: Path, n: int, sql: str, params: tuple = ()) -> int:
    con = sqlite3.connect(f"file:{_seg_file(data, n)}?mode=ro", uri=True)
    try:
        return int(con.execute(sql, params).fetchone()[0])
    finally:
        con.close()


# --- (a) the writer -------------------------------------------------------------------------------------------------------


def test_a_mention_naming_another_source_than_its_article_refuses_the_whole_transaction(data, shared):
    w = segment_write.open_writer(shared)
    try:
        before = sg.segment_counters(w._con)
        with pytest.raises(SegmentError, match="not its article's source"), w.transaction() as t:
            ids = t.add_articles([_article(7, "a"), _article(8, "b")])
            t.add_rows("keyword_mentions", [_mention(ids[0], 7), _mention(ids[1], 7)])
        assert sg.segment_counters(w._con) == before, "no id and no generation was taken"
    finally:
        w.close()
    assert _count(data, 1, "SELECT COUNT(*) FROM articles") == 0
    assert _count(data, 1, "SELECT COUNT(*) FROM keyword_mentions") == 0


def test_a_mention_for_an_article_written_before_is_checked_against_that_article(data, shared):
    w = segment_write.open_writer(shared)
    try:
        with w.transaction() as t:
            ids = t.add_articles([_article(8, "b")])
        with pytest.raises(SegmentError, match="not its article's source"), w.transaction() as t:
            t.add_rows("keyword_mentions", [_mention(ids[0], 7)])
        with w.transaction() as t:
            t.add_rows("keyword_mentions", [_mention(ids[0], 8)])
    finally:
        w.close()
    assert _count(data, 1, "SELECT COUNT(*) FROM keyword_mentions") == 1
    assert _count(data, 1, "SELECT COUNT(*) FROM keyword_mentions WHERE source_id = 8") == 1


def test_a_mention_whose_article_is_not_in_the_segment_is_refused(data, shared):
    w = segment_write.open_writer(shared)
    try:
        with pytest.raises(SegmentError, match="an article this segment does not hold"), w.transaction() as t:
            t.add_rows("keyword_mentions", [_mention(w.seg.id_lo + 50, 7)])
        with pytest.raises(SegmentError, match="no article of this segment"), w.transaction() as t:
            t.add_rows("keyword_mentions", [{"keyword_id": 3, "source_id": 7, "count": 1}])
    finally:
        w.close()
    assert _count(data, 1, "SELECT COUNT(*) FROM keyword_mentions") == 0


def test_a_mention_naming_no_source_and_one_naming_its_articles_source_are_written(data, shared):
    w = segment_write.open_writer(shared)
    try:
        with w.transaction() as t:
            ids = t.add_articles([_article(7, "a"), _article(8, "b")])
            t.add_rows("keyword_mentions", [_mention(ids[0], 7), _mention(ids[1], None)])
    finally:
        w.close()
    assert _count(data, 1, "SELECT COUNT(*) FROM keyword_mentions") == 2


def test_a_bulk_load_refuses_the_same_row_and_goes_on(data, shared):
    with segment_write.open_bulk_load(shared, size=10) as load:
        with pytest.raises(SegmentError, match="not its article's source"), load.transaction() as t:
            ids = t.add_articles([_article(8, "b")])
            t.add_rows("keyword_mentions", [_mention(ids[0], 7)])
        with load.transaction() as t:
            ids = t.add_articles([_article(8, "b")])
            t.add_rows("keyword_mentions", [_mention(ids[0], 8)])
        seg = load.seal()
    assert _count(data, seg.seg_no, "SELECT COUNT(*) FROM keyword_mentions") == 1
    assert _count(data, seg.seg_no, "SELECT COUNT(*) FROM keyword_mentions WHERE source_id = 7") == 0


# --- (b) the full source delete -------------------------------------------------------------------------------------------


def _plant(data: Path, n: int, rows: list[tuple[int, int, int]]) -> None:
    """(keyword, article id, source id) mention rows written straight into segment ``n``, as a file an earlier or another
    build wrote could hold them (this build's writer refuses them; SQLite's foreign keys are off on a plain connection)."""
    raw = sqlite3.connect(_seg_file(data, n), isolation_level=None)
    try:
        raw.executemany("INSERT INTO keyword_mentions (keyword_id, article_id, source_id, count) VALUES (?, ?, ?, 1)", rows)
    finally:
        raw.close()


def test_the_full_delete_removes_articleless_mentions_naming_the_source_and_nothing_of_another(data, session, shared, caplog):
    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        seven = t.add_articles([_article(7, "a1")])
        eight = t.add_articles([_article(8, "b1"), _article(8, "b2")])
        t.add_rows("keyword_mentions", [_mention(seven[0], 7), _mention(eight[0], 8), _mention(eight[1], 8)])
    lo1 = w.seg.id_lo
    w = segment_write.rollover(w)
    with w.transaction() as t:  # segment 2 holds NO article of source 7
        only8 = t.add_articles([_article(8, "b3")])
        t.add_rows("keyword_mentions", [_mention(only8[0], 8)])
    lo2 = w.seg.id_lo
    w.close()
    shared.execute("UPDATE keywords SET mention_count = 4, article_count = 4 WHERE id = 3")
    # Segment 1: an article-less mention naming 7, one naming 8, and a mention naming 7 on source 8's article.
    raw = sqlite3.connect(_seg_file(data, 1), isolation_level=None)
    raw.execute("UPDATE keyword_mentions SET source_id = 7 WHERE article_id = ?", (eight[1],))
    raw.close()
    _plant(data, 1, [(3, lo1 + 900, 7), (3, lo1 + 901, 8)])
    # ... and one naming 7 whose article id is segment 2's (a live article of source 8 there): not this segment's to judge.
    _plant(data, 1, [(3, only8[0], 7)])
    _plant(data, 2, [(3, lo2 + 900, 7)])  # segment 2: only an article-less mention names the source
    gens = {s.seg_no: s.generation for s in sg.registry(shared)}
    from src.database.source_manager import SourceManager

    with caplog.at_level("WARNING", logger="src.database.segment_delete"):
        assert SourceManager(session=session).delete_source(7) is True

    assert shared.execute("SELECT COUNT(*) FROM sources WHERE id = 7").fetchone()[0] == 0
    assert _count(data, 1, "SELECT COUNT(*) FROM articles WHERE source_id = 7") == 0
    for n, lo in ((1, lo1), (2, lo2)):
        assert _count(data, n, "SELECT COUNT(*) FROM keyword_mentions WHERE article_id = ?", (lo + 900,)) == 0, n
    # Nothing of source 8 went: its three articles, each one's mention (one of them names source 7), its article-less row.
    assert _count(data, 1, "SELECT COUNT(*) FROM articles WHERE source_id = 8") == 2
    assert _count(data, 2, "SELECT COUNT(*) FROM articles WHERE source_id = 8") == 1
    for n, ids in ((1, eight), (2, only8)):
        for i in ids:
            assert _count(data, n, "SELECT COUNT(*) FROM keyword_mentions WHERE article_id = ?", (i,)) == 1, (n, i)
    assert _count(data, 1, "SELECT COUNT(*) FROM keyword_mentions WHERE article_id = ?", (lo1 + 901,)) == 1
    assert _count(data, 1, "SELECT source_id FROM keyword_mentions WHERE article_id = ?", (eight[1],)) == 7, "kept as it was"
    assert _count(data, 1, "SELECT COUNT(*) FROM keyword_mentions WHERE article_id = ?", (only8[0],)) == 1, "outside its ids"
    # Both segments were written (each raised its generation, and the registry followed).
    after = {s.seg_no: s.generation for s in sg.registry(shared)}
    assert after[1] == gens[1] + 1 and after[2] == gens[2] + 1
    # The counters moved by source 7's own article only (the article-less rows were never an article's).
    assert shared.execute("SELECT mention_count, article_count FROM keywords WHERE id = 3").fetchone() == (3, 3)
    lines = [r.getMessage() for r in caplog.records if "naming the source with no article" in r.getMessage()]
    assert len(lines) == 2 and any("2 naming it on another source's article or outside" in m for m in lines)


def test_a_segment_with_no_row_of_the_source_is_still_not_written(data, session, shared):
    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        seven = t.add_articles([_article(7, "a1")])
        t.add_rows("keyword_mentions", [_mention(seven[0], 7)])
    w = segment_write.rollover(w)
    with w.transaction() as t:
        only8 = t.add_articles([_article(8, "b3")])
        t.add_rows("keyword_mentions", [_mention(only8[0], 8)])
    w.close()
    shared.execute("UPDATE keywords SET mention_count = 2, article_count = 2 WHERE id = 3")
    raw = sqlite3.connect(_seg_file(data, 2), isolation_level=None)
    raw.execute("UPDATE keyword_mentions SET source_id = 7")  # names 7, on source 8's article: not a reason to write
    raw.close()
    gens = {s.seg_no: s.generation for s in sg.registry(shared)}
    from src.database.source_manager import SourceManager

    assert SourceManager(session=session).delete_source(7) is True
    after = {s.seg_no: s.generation for s in sg.registry(shared)}
    assert after[1] == gens[1] + 1 and after[2] == gens[2]
    assert _count(data, 2, "SELECT COUNT(*) FROM keyword_mentions") == 1
