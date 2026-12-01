"""R826 stage 4f part 2 (docket row 409): a browse (no text query) reads every corpus segment file.

Each file answers its count and its first ``offset + limit`` rows in the browse's own order; the merged page is the one a
single file holding every row would give, in every sort and both directions. A segment that cannot answer is not searched
(its rows and its count leave, and the coverage says so); an id both files hold is listed and counted once, as the
segment's; the export (every row) still reads the main file alone and says so."""

from __future__ import annotations

import os
import sqlite3

import pytest

from src.database import segment_search, segment_write
from tests import test_segment_search as _s

# The search tests' fixtures and helpers, shared rather than copied.
data, shared, session, _closed_after = _s.data, _s.shared, _s.session, _s._closed_after
_open, _search, _shared_article, _two_segments = _s._open, _s._search, _s._shared_article, _s._two_segments


def _browse(session, **kw):
    return _search(session, None, **kw)


def test_a_browse_lists_and_counts_every_file(data, session, shared):
    shared_id = _shared_article(session, 7, "Harbour report", "harbour figures")
    one, two = _two_segments(shared)
    _open(data)
    rows, total, cov = _browse(session)
    assert total == 5 and {r.id for r in rows} == {shared_id, *one, *two}
    assert cov == {"searched": 2, "total": 2, "capped": False, "cap": 0, "not_covered": 0}
    seg_row = next(r for r in rows if r.id == two[0])
    assert isinstance(seg_row, segment_search.SegmentArticle) and seg_row.segment == 2


def test_without_segments_a_browse_is_the_one_before_segments(session, shared, monkeypatch):
    _shared_article(session, 7, "Harbour report", "harbour figures")
    import src.api.main as main_mod

    monkeypatch.setattr(main_mod, "_browse_segmented", lambda *a, **k: pytest.fail("no segment: never reached"))
    rows, total, cov = _browse(session)
    assert total == 1 and cov == {}


def test_filters_run_in_each_segment(data, session, shared):
    _shared_article(session, 7, "Harbour report", "harbour figures")
    one, two = _two_segments(shared)
    _open(data)
    rows, total, _cov = _browse(session, language="fr")
    assert total == 2 and {r.id for r in rows} == set(two)
    rows, total, _cov = _browse(session, source="Seven")
    assert total == 3 and {r.source.name for r in rows} == {"Seven"}


def test_every_page_of_every_sort_is_the_single_file_order(data, session, shared):
    """The pages, walked two rows at a time, join into the order SQLite itself gives every row (NULL its own group, NOCASE
    for title and source, ties newest id first), in both directions."""
    import random
    from datetime import datetime

    from src.database.models import Article

    rng = random.Random(4096)
    titles = [None, "", "harbour", "Harbour", "HARBOUR b", "Écluse", "zebra"]
    langs = [None, "", "en", "EN", "fr"]
    dates = [None, datetime(2024, 1, 1), datetime(2025, 6, 1)]

    def values() -> dict:
        return {"title": rng.choice(titles), "language": rng.choice(langs), "word_count": rng.choice([None, 0, 5, 100]),
                "published_at": rng.choice(dates), "source_id": rng.choice([7, 8])}

    for _ in range(7):
        u = f"https://s.test/{os.urandom(4).hex()}"
        session.add(Article(url=u, canonical_url=u, content="x", hash=os.urandom(8).hex(), **values()))
    session.commit()
    w = segment_write.open_writer(shared)
    for n in range(2):
        if n:
            w = segment_write.rollover(w)
        with w.transaction() as t:
            t.add_articles([
                {"url": (u := f"https://g.test/{os.urandom(4).hex()}"), "canonical_url": u, "content": "x",
                 "hash": os.urandom(8).hex(), **values()}
                for _ in range(6)
            ])
    w.close()
    _open(data)
    ref = sqlite3.connect(":memory:")
    columns = {"title": "title", "source": "source", "language": "language", "words": "word_count", "date": "published_at",
               None: "published_at"}
    for sort_by, col in columns.items():
        for direction in ("asc", "desc"):
            walked: list = []
            for offset in range(0, 20, 2):
                rows, total, cov = _browse(session, sort_by=sort_by, sort_dir=direction, limit=2, offset=offset)
                assert total == 19 and cov["searched"] == 2
                walked.extend(rows)
            assert len(walked) == 19 and len({r.id for r in walked}) == 19

            def value(r, col=col):
                if col == "source":
                    return r.source.name
                got = getattr(r, col)
                return got.replace(tzinfo=None).isoformat(" ") if isinstance(got, datetime) else got

            ref.execute("DROP TABLE IF EXISTS t")
            ref.execute("CREATE TABLE t (id INTEGER, v)")
            ref.executemany("INSERT INTO t VALUES (?, ?)", [(r.id, value(r)) for r in walked])
            collate = " COLLATE NOCASE" if col in ("title", "source") else ""
            want = [i for (i,) in ref.execute(f"SELECT id FROM t ORDER BY v{collate} {direction.upper()}, id DESC")]  # nosec B608 # fixed test strings
            assert [r.id for r in walked] == want, (sort_by, direction)
    ref.close()


def test_an_unavailable_segment_is_not_searched_and_leaves_the_total(data, session, shared):
    shared_id = _shared_article(session, 7, "Harbour report", "harbour figures")
    one, _two = _two_segments(shared)
    sset = _open(data)
    sset.evict(2)
    rows, total, cov = _browse(session)
    assert total == 3 and {r.id for r in rows} == {shared_id, *one}
    assert cov["searched"] == 1 and cov["total"] == 2 and cov["not_covered"] == 0


def test_a_segment_failing_while_its_rows_load_leaves_the_page_and_the_total(data, session, shared, monkeypatch):
    shared_id = _shared_article(session, 7, "Harbour report", "harbour figures")
    one, _two = _two_segments(shared)
    _open(data)
    real = segment_search.load_rows

    def drop_two(session_, seg_set, ids_by_seg, **kw):
        rows, missed = real(session_, seg_set, {s: v for s, v in ids_by_seg.items() if s != 2}, **kw)
        return rows, sorted(set(missed) | ({2} if 2 in ids_by_seg else set()))

    monkeypatch.setattr(segment_search, "load_rows", drop_two)
    rows, total, cov = _browse(session)
    assert total == 3 and {r.id for r in rows} == {shared_id, *one} and cov["searched"] == 1


def test_an_id_both_files_hold_is_listed_and_counted_once(data, session, shared):
    _shared_article(session, 7, "Harbour report", "harbour figures")
    one, two = _two_segments(shared)
    _open(data)
    # A main-file copy of a segment's row (the registry keeps the files apart; this is the case it guards against).
    from src.database.models import Article

    session.add(Article(id=two[0], url="https://copy.test/1", canonical_url="https://copy.test/1", source_id=8, title="copy",
                        content="x", hash="h-copy", language="fr"))
    session.commit()
    rows, total, _cov = _browse(session)
    ids = [r.id for r in rows]
    assert total == 5 and ids.count(two[0]) == 1
    assert next(r for r in rows if r.id == two[0]).segment == 2, "the segment's row, never the main copy"


def test_the_export_reads_the_main_file_and_says_so(data, session, shared):
    shared_id = _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    _open(data)
    rows, total, cov = _browse(session, limit=None)
    assert [r.id for r in rows] == [shared_id] and total == 1
    assert cov["searched"] == 0 and cov["not_covered"] == 2


def test_the_ids_only_page_is_the_rows_page(data, session, shared):
    from src.api.main import _query_articles

    _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    _open(data)
    rows, total, _cov = _browse(session, limit=3, offset=1)
    ids, total_ids = _query_articles(
        session, query=None, source=None, start_date=None, end_date=None, language=None, tags=None, limit=3, offset=1,
        ids_only=True,
    )
    assert ids == [r.id for r in rows] and total_ids == total == 5



def test_a_field_only_counts_deadline_reaches_the_segments(data, session, shared, monkeypatch):
    import time

    from src.api.main import _query_articles
    from src.database import maintenance

    _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    _open(data)
    monkeypatch.setattr(segment_search, "PROGRESS_STEPS", 1)
    monkeypatch.setattr(
        maintenance, "other_connection_watch", lambda s, cancel=None: maintenance.OtherConnectionWatch(time.monotonic() - 1, None)
    )
    with pytest.raises(maintenance.StatementTimeout):
        _query_articles(
            session, query="source:eight", source=None, start_date=None, end_date=None, language=None, tags=None, limit=1,
            offset=0, count_all=True,
        )
