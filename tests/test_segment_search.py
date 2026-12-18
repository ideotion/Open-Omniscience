"""R826 stage 4c (docket row 409): a text search reaches every corpus segment file.

With no segment the search runs exactly as before; with segments the matches of every file are merged by score, the cap is
applied once after the merge, filters and sorts run in each segment, page rows come from their own file, a segment that
cannot answer is counted as not searched, and no temp table ever reaches a file."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
from pathlib import Path

import pytest

from src.database import at_rest_state, segment_open, segment_search, segment_write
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
    from src.database.fts import ensure_fts

    ensure_fts(eng)
    eng.dispose()
    con = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    con.execute(
        "INSERT INTO sources (id, name, domain, tags) VALUES (7, 'Seven', 'seven.test', 'ports'),"
        " (8, 'eight', 'eight.test', 'rail')"
    )
    con.execute("INSERT INTO keywords (id, term, normalized_term, mention_count, article_count) VALUES (3, 'harbour', 'harbour', 0, 0)")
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
def _closed_after():
    yield
    segment_open.close_all()
    assert not segment_write._WRITER_LOCK.locked(), "every test closes its writer"


def _shared_article(session, source_id: int, title: str, content: str, *, lang: str = "en", count: int = 1) -> int:
    from src.database.models import Article, KeywordMention

    u = f"https://{source_id}.test/{os.urandom(4).hex()}"
    a = Article(
        url=u, canonical_url=u, source_id=source_id, title=title, content=content,
        hash=os.urandom(8).hex(), language=lang,
    )
    session.add(a)
    session.flush()
    session.add(KeywordMention(keyword_id=3, article_id=a.id, source_id=source_id, count=count))
    session.commit()
    return a.id


def _seg_rows(t, source_id: int, items: list[tuple[str, str]], *, lang: str = "en", count: int = 1) -> list[int]:
    ids = t.add_articles([
        {
            "url": (u := f"https://{source_id}.test/{os.urandom(4).hex()}"), "canonical_url": u, "source_id": source_id,
            "title": title,
            "content": content, "hash": os.urandom(8).hex(), "language": lang,
        }
        for title, content in items
    ])
    t.add_rows("keyword_mentions", [{"keyword_id": 3, "article_id": i, "source_id": source_id, "count": count} for i in ids])
    return ids


def _open(data: Path):
    path = data / "open_omniscience.db"
    sset = segment_open.start_background_open(lambda: sqlite3.connect(path, check_same_thread=False))
    assert sset is not None
    sset._done.wait(30)
    return sset


def _two_segments(shared) -> tuple[list[int], list[int]]:
    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        one = _seg_rows(t, 7, [("Harbour cranes", "harbour harbour harbour cranes"), ("Rail news", "rail only")], count=3)
    w = segment_write.rollover(w)
    with w.transaction() as t:
        two = _seg_rows(t, 8, [("Harbour pilots", "the harbour pilots"), ("Harbour fees", "harbour fees rise")], lang="fr")
    w.close()
    return one, two


def _search(session, query: str, **kw):
    from src.api.main import _query_articles

    cov: dict = {}
    kw.setdefault("limit", 50)
    rows, total = _query_articles(
        session, query=query, source=kw.pop("source", None), start_date=None, end_date=None,
        language=kw.pop("language", None), tags=kw.pop("tags", None), offset=kw.pop("offset", 0), coverage=cov, **kw,
    )
    return rows, total, cov


def test_without_segments_the_search_is_the_one_before_segments(session, shared, monkeypatch):
    _shared_article(session, 7, "Harbour report", "harbour figures")
    called = []
    monkeypatch.setattr(segment_search, "search_everywhere", lambda *a, **k: called.append(1))
    rows, total, cov = _search(session, "harbour")
    assert segment_search.active() is None
    assert total == 1 and [r.title for r in rows] == ["Harbour report"]
    assert cov == {} and called == [], "no segment: the old path, and no coverage in the payload"


def test_matches_from_every_file_are_merged_and_rows_come_from_their_own_file(data, session, shared):
    shared_id = _shared_article(session, 7, "Harbour report", "harbour figures")
    one, two = _two_segments(shared)
    _open(data)
    rows, total, cov = _search(session, "harbour")
    ids = [r.id for r in rows]
    assert total == 4 and set(ids) == {shared_id, one[0], *two}
    # row 1089: every file read, so the relevance order is the one file's (``global_rank``)
    assert cov == {"searched": 2, "total": 2, "capped": False, "cap": 20000, "not_covered": 0, "relevance_exact": True}
    by_id = {r.id: r for r in rows}
    seg_row = by_id[two[0]]
    assert isinstance(seg_row, segment_search.SegmentArticle) and seg_row.segment == 2
    assert seg_row.title == "Harbour pilots" and seg_row.source.name == "eight"
    with pytest.raises(AttributeError):
        seg_row.title = "changed"
    # The page dict the endpoint builds reads the same from either file.
    from src.api.main import _article_row

    assert _article_row(seg_row)["source"] == "eight" and _article_row(by_id[shared_id])["source"] == "Seven"


def test_filters_and_sorts_run_in_each_segment(data, session, shared):
    _shared_article(session, 7, "Harbour report", "harbour figures")
    one, two = _two_segments(shared)
    _open(data)
    rows, total, _ = _search(session, "harbour", language="fr")
    assert total == 2 and {r.id for r in rows} == set(two)
    rows, total, _ = _search(session, "harbour", source="Seven")
    assert {r.source.name for r in rows} == {"Seven"} and total == 2
    rows, _, _ = _search(session, "harbour", sort_by="title", sort_dir="asc")
    assert [r.title for r in rows] == sorted(r.title for r in rows)
    # The source sort reads the name through the mirror and orders as the path without segments does (rows 471 and 480):
    # by the name, folded, and within one source newest id first, in both directions.
    for direction in ("asc", "desc"):
        rows, total, cov = _search(session, "harbour", sort_by="source", sort_dir=direction)
        assert total == 4 and cov["searched"] == 2
        want = sorted(sorted(rows, key=lambda r: r.id, reverse=True), key=lambda r: r.source.name.casefold(),
                      reverse=direction == "desc")
        assert [r.id for r in rows] == [r.id for r in want], direction
        assert len({r.source.name for r in rows}) == 2
    rows, _, _ = _search(session, "harbour", sort_by="title", sort_dir="desc")
    assert [r.title for r in rows] == sorted((r.title for r in rows), reverse=True)
    # A field filter naming the sources table runs in the segment through the mirror.
    rows, total, cov = _search(session, "harbour source:eight")
    assert {r.id for r in rows} == set(two) and cov["searched"] == 2
    rows, total, cov = _search(session, "harbour tag:ports")
    assert total == 2 and cov["searched"] == 2


def test_the_keyword_count_sort_reads_each_segments_own_mentions(data, session, shared):
    from src.api.main import _keyword_counts

    low = _shared_article(session, 7, "Harbour report", "harbour figures", count=1)
    one, _two = _two_segments(shared)
    _open(data)
    rows, _, _ = _search(session, "harbour", sort_by="keyword_count", keyword_id=3)
    assert rows[0].id == one[0], "the segment article mentions the keyword 3 times"
    counts = _keyword_counts(session, 3, [low, one[0]])
    assert counts == {low: 1, one[0]: 3}


def test_an_unavailable_segment_is_counted_not_searched(data, session, shared):
    _shared_article(session, 7, "Harbour report", "harbour figures")
    _one, _two = _two_segments(shared)
    sset = _open(data)
    sset.evict(2)
    rows, total, cov = _search(session, "harbour")
    # row 1089: a file not read, so the library's statistics are not known and the order is not called exact
    assert cov == {"searched": 1, "total": 2, "capped": False, "cap": 20000, "not_covered": 0, "relevance_exact": False}
    assert total == 2 and all(getattr(r, "segment", 1) == 1 for r in rows)


def test_a_segment_failing_mid_search_is_not_searched_and_the_rest_answer(data, session, shared, monkeypatch):
    _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    _open(data)
    real_exec = segment_search.ensure_mirror

    def boom(con, *a):
        if con.execute("PRAGMA database_list").fetchall()[0][2].endswith("seg-1.db"):
            raise sqlite3.OperationalError("disk I/O error")
        return real_exec(con, *a)

    monkeypatch.setattr(segment_search, "ensure_mirror", boom)
    rows, total, cov = _search(session, "harbour source:eight")
    assert cov["searched"] == 1 and cov["total"] == 2 and {r.segment for r in rows} == {2}


def test_the_cap_is_applied_once_after_the_merge(data, session, shared, monkeypatch):
    from src.database import fts

    monkeypatch.setattr(fts, "_MAX_CANDIDATES", 3)
    _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    _open(data)
    rows, total, cov = _search(session, "harbour")
    assert total == 3 and cov == {"searched": 2, "total": 2, "capped": True, "cap": 3, "not_covered": 0, "relevance_exact": False}, "4 matches across three files, capped once at 3"
    # Segment 2 alone holds 2: neither file reached the cap by itself, the merge did.


def test_the_sources_mirror_stays_in_memory_and_no_temp_file_is_made(data, session, shared, monkeypatch):
    _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    sset = _open(data)
    tmp = Path(tempfile.gettempdir())
    before_tmp = set(tmp.iterdir())
    before_data = set(data.rglob("*"))
    _search(session, "harbour source:eight", sort_by="source")
    with sset.borrow(2) as con:
        assert int(con.execute("PRAGMA temp_store").fetchone()[0]) == 2
        assert con.execute("SELECT count(*) FROM temp.sources").fetchone()[0] == 2
    made = set(data.rglob("*")) - before_data
    assert {p.name for p in made} <= {"search_timing.jsonl"}, "only the search-timing log, never a temp file"
    new_tmp = {p.name for p in set(tmp.iterdir()) - before_tmp if p.name.startswith(("etilqs", "sqlite"))}
    assert not new_tmp


def test_a_renamed_source_rebuilds_the_mirror(data, session, shared):
    _two_segments(shared)
    _open(data)
    rows, _, _ = _search(session, "harbour source:eight")
    assert len(rows) == 2
    shared.execute("UPDATE sources SET name = 'Huit', domain = 'huit.test' WHERE id = 8")
    session.expire_all()
    rows, _, _ = _search(session, "harbour source:eight")
    assert rows == []
    rows, _, _ = _search(session, "harbour source:huit")
    assert len(rows) == 2


def test_a_borrowed_connection_is_closed_only_by_its_last_reader(data, shared):
    _two_segments(shared)
    sset = _open(data)
    with sset.borrow(1) as con:
        sset.evict(1)
        assert con.execute("SELECT count(*) FROM articles").fetchone()[0] == 2, "still usable while borrowed"
    with pytest.raises(sqlite3.ProgrammingError):  # closed by its last reader
        con.execute("SELECT 1")
    with sset.borrow(1) as gone:
        assert gone is None


def test_one_reader_at_a_time_per_connection(data, shared):
    _two_segments(shared)
    sset = _open(data)
    inside = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def first():
        with sset.borrow(1):
            order.append("first in")
            inside.set()
            release.wait(5)
            order.append("first out")

    t = threading.Thread(target=first)
    t.start()
    inside.wait(5)

    def second():
        with sset.borrow(1):
            order.append("second in")

    t2 = threading.Thread(target=second)
    t2.start()
    t2.join(0.2)
    assert order == ["first in"]
    release.set()
    t.join(5)
    t2.join(5)
    assert order == ["first in", "first out", "second in"]


def test_an_encrypted_segment_is_searched_through_the_same_statements(data, session, shared, monkeypatch):
    """The app's statements run on a keyed (sqlcipher) segment connection too: the dialect over it, the mirror in memory."""
    from src.database import segments as sg

    key = "correct horse battery staple 4c"
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: True)
    w = segment_write.open_writer(shared, key=key)
    with w.transaction() as t:
        ids = _seg_rows(t, 8, [("Harbour pilots", "the harbour pilots"), ("Rail news", "rail only")], count=2)
    w.close()
    assert b"SQLite format 3" not in (data / "corpus" / "seg-1.db").read_bytes()[:16]
    sset = segment_open.SegmentSet(segments=segment_open.SegmentSet.wanted(sg.registry(shared)))
    sset.open_all(key=key)
    monkeypatch.setattr(segment_open, "_CURRENT", sset)
    try:
        rows, total, cov = _search(session, "harbour source:eight", sort_by="title")
        assert [r.id for r in rows] == [ids[0]] and total == 1 and cov["searched"] == 1
        assert rows[0].content == "the harbour pilots"
        from src.api.main import _keyword_counts

        assert _keyword_counts(session, 3, [ids[0]]) == {ids[0]: 2}
        with sset.borrow(1) as con:
            assert int(con.execute("PRAGMA temp_store").fetchone()[0]) == 2
    finally:
        sset.close()


class _Announcing:
    """A connection's turn lock that says when a reader starts to wait for it (docket row 738)."""

    def __init__(self, lock, queued: threading.Event) -> None:
        self._lock, self._queued = lock, queued

    def __enter__(self):
        self._queued.set()
        return self._lock.__enter__()

    def __exit__(self, *exc):
        return self._lock.__exit__(*exc)


def test_a_close_interrupts_a_held_connection_and_a_waiting_reader_reads_nothing(data, shared):
    """Docket row 738: every step waits on an event, never on a guess about time. It failed on a loaded runner because the
    close could come after the holder said "inside" and before its statement had started: SQLite forgets an interrupt
    that arrives while no statement runs, so the statement (one with no end) was never stopped and the close gave up.

    * ``running`` is set by the holder's statement itself (a progress handler, called only while it executes), so the
      close interrupts a statement that IS running;
    * ``queued`` is set by the waiter after the set has counted it as a borrower of the same connection, as it starts to
      wait for its turn, so the reader really waited behind the close (it did not simply arrive after it).

    The time bounds left are not part of what is proven: ``close(wait=...)`` is the product's own bound (it returns as soon
    as the readers have given the connection back) and the other waits only stop a broken build from hanging the suite, so
    they are long. The threads are daemons for the same reason: the holder's statement has no end of its own."""
    _two_segments(shared)
    sset = _open(data)
    bound_s = 120
    running, queued = threading.Event(), threading.Event()
    seen: dict = {}

    def holder():
        with sset.borrow(1) as con:
            seen["held"] = con
            with sset._lock:  # the waiter's turn lock, announced; this reader keeps the real one it already holds
                sset._use[id(con)] = _Announcing(sset._use[id(con)], queued)
            con.set_progress_handler(lambda: running.set() or 0, 1000)
            try:
                # A statement with no end: only the close's interrupt stops it.
                con.execute("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c").fetchall()
            except sqlite3.OperationalError as exc:
                seen["holder"] = str(exc)

    def waiter():
        with sset.borrow(1) as con:
            seen["waiter"] = con

    t1, t2 = threading.Thread(target=holder, daemon=True), threading.Thread(target=waiter, daemon=True)
    t1.start()
    assert running.wait(bound_s), "the holder's statement is running"
    t2.start()
    assert queued.wait(bound_s), "the second reader is counted and waits for its turn on the held connection"
    assert "waiter" not in seen and "holder" not in seen and sset._borrowed[id(seen["held"])] == 2
    left = sset.close(wait=bound_s)
    t1.join(bound_s)
    t2.join(bound_s)
    assert not t1.is_alive() and not t2.is_alive()
    assert left == 0, "the close waited for its reader"
    assert "interrupt" in seen.get("holder", "")
    assert seen.get("waiter", "unset") is None, "a reader that waited behind a close reads nothing"


def test_an_id_both_files_answer_for_is_listed_once(data, session, shared, monkeypatch):
    one, _two = _two_segments(shared)
    sset = _open(data)
    real = segment_search.fan_out

    def plus_stray(seg_set, fn, segs=None, **kw):
        out, missed = real(seg_set, fn, segs, **kw)
        if 1 in out and isinstance(out[1], list) and out[1] and isinstance(out[1][0], tuple):
            out[1] = out[1] + [(one[0], -99.0)]  # the same id again, as a second answer
        return out, missed

    monkeypatch.setattr(segment_search, "fan_out", plus_stray)
    hits = segment_search.search_everywhere(session, sset, "harbour", near_default=10, exact=False)
    assert hits.ids.count(one[0]) == 1 and len(hits.ids) == len(set(hits.ids))


def test_a_segment_failing_while_its_rows_load_leaves_the_total(data, session, shared, monkeypatch):
    _shared_article(session, 7, "Harbour report", "harbour figures")
    _one, two = _two_segments(shared)
    _open(data)
    real = segment_search.load_rows

    def drop_two(session_, seg_set, ids_by_seg, **kw):
        rows, missed = real(session_, seg_set, {s: v for s, v in ids_by_seg.items() if s != 2}, **kw)
        return rows, sorted(set(missed) | ({2} if 2 in ids_by_seg else set()))

    monkeypatch.setattr(segment_search, "load_rows", drop_two)
    rows, total, cov = _search(session, "harbour")
    assert total == len(rows) == 2 and not set(two) & {r.id for r in rows}
    assert cov["searched"] == 1


def test_a_field_only_query_is_a_browse_of_every_file(data, session, shared):
    """Stage 4f: a query of field filters alone is a browse, and a browse now reads every segment (through the sources mirror
    when the filter names that table)."""
    _shared_article(session, 7, "Harbour report", "harbour figures")
    _one, two = _two_segments(shared)
    _open(data)
    rows, total, cov = _search(session, "source:eight")
    assert total == 2 and {r.id for r in rows} == set(two)
    assert cov["searched"] == 2 and cov["total"] == 2 and cov["not_covered"] == 0


def test_a_segment_whose_counts_cannot_be_read_is_not_searched_never_sorted_as_zero(data, session, shared, monkeypatch):
    _shared_article(session, 7, "Harbour report", "harbour figures")
    one, _two = _two_segments(shared)
    _open(data)
    real = segment_search.keyword_counts

    def fail_one(seg_set, kw, ids, **k):
        missed = k.get("missed")
        out = real(seg_set, kw, ids, **k)
        if missed is not None:
            missed.append(1)
        return {a: n for a, n in out.items() if segment_search.segment_of(seg_set, a) != 1}

    monkeypatch.setattr(segment_search, "keyword_counts", fail_one)
    rows, total, cov = _search(session, "harbour", sort_by="keyword_count", keyword_id=3)
    assert one[0] not in {r.id for r in rows} and total == 3 and cov["searched"] == 1


def test_over_segments_every_column_orders_as_sqlite_orders_a_browse(data, session, shared):
    """Rows 471, 480, 486: the merged order over the shared file and two segments is the order SQLite itself gives the same
    values (NULL its own group, NOCASE folding for title and source, binary for the rest, ties newest id first), in both
    directions. The reference is SQLite's ORDER BY, not the app's Python key."""
    import random
    from datetime import datetime

    from src.database.models import Article, KeywordMention

    shared.execute(
        "INSERT INTO sources (id, name, domain, tags) VALUES (9, 'ALPHA', 'a1.test', ''), (10, 'alpha', 'a2.test', ''),"
        " (11, 'Éclair', 'e.test', ''), (12, '中文', 'z.test', '')"
    )
    rng = random.Random(409)
    titles = [None, "", "harbour", "Harbour", "HARBOUR b", "Écluse", "zebra", "中文"]
    langs = [None, "", "en", "EN", "fr"]
    words = [None, 0, 5, 5, 100]
    dates = [None, datetime(2024, 1, 1), datetime(2024, 1, 1), datetime(2025, 6, 1)]
    sources = [7, 8, 9, 10, 11, 12]

    def values() -> dict:
        return {
            "title": rng.choice(titles), "language": rng.choice(langs), "word_count": rng.choice(words),
            "published_at": rng.choice(dates), "source_id": rng.choice(sources),
        }

    for _ in range(12):
        v = values()
        u = f"https://s.test/{os.urandom(4).hex()}"
        a = Article(url=u, canonical_url=u, content="harbour news", hash=os.urandom(8).hex(), **v)
        session.add(a)
        session.flush()
        session.add(KeywordMention(keyword_id=3, article_id=a.id, source_id=v["source_id"], count=1))
    session.commit()
    w = segment_write.open_writer(shared)
    for n in range(2):
        if n:
            w = segment_write.rollover(w)
        with w.transaction() as t:
            batch = [values() for _ in range(12)]
            t.add_articles([
                {"url": (u := f"https://g.test/{os.urandom(4).hex()}"), "canonical_url": u, "content": "harbour news",
                 "hash": os.urandom(8).hex(), **v}
                for v in batch
            ])
    w.close()
    _open(data)

    ref = sqlite3.connect(":memory:")
    columns = {"title": "title", "source": "source", "language": "language", "words": "word_count", "date": "published_at"}
    nocase = {"title", "source"}
    for sort_by, col in columns.items():
        for direction in ("asc", "desc"):
            rows, total, cov = _search(session, "harbour", sort_by=sort_by, sort_dir=direction, limit=None)
            assert total == 36 and cov["searched"] == 2, (sort_by, direction)

            def value(r, col=col):
                if col == "source":
                    return r.source.name
                got = getattr(r, col)
                return got.replace(tzinfo=None).isoformat(" ") if isinstance(got, datetime) else got

            ref.execute("DROP TABLE IF EXISTS t")
            ref.execute("CREATE TABLE t (id INTEGER, v)")
            ref.executemany("INSERT INTO t VALUES (?, ?)", [(r.id, value(r)) for r in rows])
            collate = " COLLATE NOCASE" if sort_by in nocase else ""
            want = [i for (i,) in ref.execute(f"SELECT id FROM t ORDER BY v{collate} {direction.upper()}, id DESC")]  # nosec B608 # fixed test strings
            assert [r.id for r in rows] == want, (sort_by, direction)
    ref.close()


# --- the final read's findings ------------------------------------------------------------------------------------------


def test_the_analysis_tabs_count_the_main_file_and_their_total_says_the_same(data, session, shared):
    """Until stage 4f the analysis tabs count over the main file only, so the set they are given is the main file's: ids and
    total agree, and no segment id reaches a count that would leave it out silently. The page says so above the tabs."""
    from src.api.insights import _resolve_corpus

    shared_id = _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    _open(data)
    ids, total = _resolve_corpus(
        session, None, query="harbour", source=None, start_date=None, end_date=None, language=None, tags=None, cap=1000,
    )
    assert ids == [shared_id] and total == 1
    rows, total, _cov = _search(session, "harbour")
    assert total == 4, "the Articles list still reads every part"
    root = Path(__file__).resolve().parents[1] / "src" / "static"
    assert 'id="an-parts-note"' in (root / "index.html").read_text(encoding="utf-8")
    js = (root / "app-analysis.js").read_text(encoding="utf-8")
    assert '_anShownTab !== "articles"' in js and "This kind of search does not cover the other parts of your corpus yet." in js


def test_a_reader_between_chunks_stops_once_its_segment_is_closed(data, session, shared):
    """An interrupt stops only the statement running at that moment: a reader between two chunks would carry on through
    the rest after a close. It asks before each chunk and stops, and the segment is counted as not searched."""
    _one, two = _two_segments(shared)
    sset = _open(data)
    seen: dict = {}
    real = segment_search._go_on

    def close_after_first(seg_set, con):
        seen["n"] = seen.get("n", 0) + 1
        if seen["n"] == 2:
            seg_set.close(wait=0)
        real(seg_set, con)

    import pytest as _pt

    mp = _pt.MonkeyPatch()
    mp.setattr(segment_search, "_go_on", close_after_first)
    try:
        rows, missed = segment_search.load_rows(session, sset, {2: list(two)}, chunk=1)
    finally:
        mp.undo()
    assert rows == {} and missed == [2], "nothing half-read is returned once the set closed"


def test_with_no_segment_match_the_order_is_the_one_without_segments(data, session, shared):
    """Equal scores: the main file's rows keep its own query's order, so a search no segment answers lists exactly what the
    search without segments lists."""
    from src.database import fts

    for _ in range(6):
        _shared_article(session, 7, "Same", "quay quay")  # identical text: identical bm25
    _two_segments(shared)
    sset = _open(data)
    hits = segment_search.search_everywhere(session, sset, "quay", near_default=10, exact=False)
    assert hits is not None and hits.where == {}
    assert hits.ids == fts.search_ids(session, "quay", near_default=10, exact=False)


def test_keyword_counts_read_the_file_each_id_came_from(data, session, shared, monkeypatch):
    from src.api.main import _segment_where

    one, _two = _two_segments(shared)
    sset = _open(data)
    asked: list = []
    monkeypatch.setattr(segment_search, "fan_out", lambda s, fn, segs=None, watch=None: (asked.append(segs), ({}, []))[1])
    assert segment_search.keyword_counts(sset, 3, [one[0]], where={}) == {} and asked == [], "a main-file copy: no segment read"
    segment_search.keyword_counts(sset, 3, [one[0]], where={one[0]: 1})
    assert asked == [[1]]
    row = segment_search.SegmentArticle({"id": one[0]}, None, 1)

    class Main:
        id = 5

    assert _segment_where([row, Main()]) == {one[0]: 1}


def test_quarantined_matches_never_fill_a_ranked_place_over_segments(data, session, shared, monkeypatch):
    """R875, row 541: on the segment path too, the cap and ``capped`` count only what the list can show."""
    from src.database import fts
    from src.database.models import Article

    monkeypatch.setattr(fts, "_MAX_CANDIDATES", 3)
    hidden = _shared_article(session, 7, "Harbour harbour", "harbour " * 30)
    session.query(Article).filter(Article.id == hidden).update({"quarantined": True, "quarantine_reason": "navigation page"})
    session.commit()
    one, two = _two_segments(shared)
    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        u = "https://8.test/hidden"
        seg_hidden = t.add_articles([{
            "url": u, "canonical_url": u, "source_id": 8, "title": "Harbour harbour", "content": "harbour " * 30,
            "hash": os.urandom(8).hex(), "language": "en", "quarantined": True, "quarantine_reason": "navigation page",
        }])
    w.close()
    _open(data)
    rows, total, cov = _search(session, "harbour")
    ids = {r.id for r in rows}
    assert hidden not in ids and seg_hidden[0] not in ids
    assert total == 3 and cov["capped"] is False, "3 visible matches, 2 quarantined ones above them: not past a cap of 3"
    visible = {one[0], two[0], two[1]}
    assert visible <= ids, "every visible match is listed, none pushed out by a quarantined one"
    # Every segment searched carries idx_article_quarantined, the open one too, so the gate is the index form in every file:
    # a file without it fails segment_open.check_schema and is never searched (a bulk load builds it at its seal and stays
    # "reserved" until then).
    for f in sorted((data / "corpus").glob("seg-*.db")):
        con = sqlite3.connect(f)
        try:
            assert con.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_article_quarantined'"
            ).fetchone(), f.name
            assert segment_open.check_schema(con)
            con.execute("BEGIN")
            con.execute("DROP INDEX idx_article_quarantined")
            assert not segment_open.check_schema(con), "a segment without the index is not one the reader searches"
            con.rollback()
        finally:
            con.close()


def test_a_file_holding_exactly_the_cap_is_not_called_capped(data, session, shared, monkeypatch):
    """Each file is asked for one past the cap, as the single-file path is (R864): exactly ``cap`` matches in one file is a
    complete list, never "at least" (row 541's independent read)."""
    from src.database import fts

    monkeypatch.setattr(fts, "_MAX_CANDIDATES", 3)
    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        three = _seg_rows(t, 7, [("Harbour a", "harbour"), ("Harbour b", "harbour two"), ("Harbour c", "harbour three")])
    w.close()
    _open(data)
    rows, total, cov = _search(session, "harbour")
    assert total == 3 and {r.id for r in rows} == set(three)
    assert cov["capped"] is False, cov


# --- stage 4f: one statement per file (row 504) and the exact count over every file (row 509) ---------------------------


def _count(session, query: str, **kw):
    from src.api.main import _query_articles

    rows, total = _query_articles(
        session, query=query, source=None, start_date=None, end_date=None, language=kw.pop("language", None), tags=None,
        limit=1, offset=0, count_all=True, **kw,
    )
    assert rows == []
    return total


def test_each_file_resolves_its_matches_in_one_statement(data, session, shared, monkeypatch):
    """Row 504 over segments: the shared file and each segment answer their whole id list in ONE resolve, never one
    statement per 900 ids (here forced to one id a chunk, which the old loop would have run per id)."""
    import src.api.fts_resolve as fr
    import src.api.main as main_mod

    shared_id = _shared_article(session, 7, "Harbour report", "harbour figures")
    one, two = _two_segments(shared)
    _open(data)
    monkeypatch.setattr(main_mod, "_FTS_ID_CHUNK", 1)
    calls: list[list[int]] = []
    real = fr.resolve_rows

    def spy(conn, id_q, ids, *a, **k):
        calls.append(sorted(ids))
        return real(conn, id_q, ids, *a, **k)

    monkeypatch.setattr(fr, "resolve_rows", spy)
    rows, total, _cov = _search(session, "harbour")
    assert total == 4 and {r.id for r in rows} == {shared_id, one[0], *two}
    assert sorted(calls) == sorted([[shared_id], [one[0]], sorted(two)]), "one resolve per file, every id in it"


def test_the_exact_count_covers_every_file_through_the_lists_filters(data, session, shared):
    _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    _open(data)
    _rows, listed, _cov = _search(session, "harbour")
    assert _count(session, "harbour") == listed == 4
    assert _count(session, "harbour", language="fr") == 2, "a filter runs in each segment as in the list"
    assert _count(session, "nothingmatchesthis") == 0


def test_a_segment_that_cannot_be_counted_makes_no_count(data, session, shared):
    import src.api.main as main_mod

    _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    sset = _open(data)
    sset.evict(2)
    with pytest.raises(main_mod.CountOverSegments):
        _count(session, "harbour")  # never the three it could read, called exact


def test_a_segment_failing_while_it_resolves_makes_no_count(data, session, shared, monkeypatch):
    import src.api.main as main_mod

    _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    _open(data)
    real = segment_search._go_on

    def boom(seg_set, con):
        if con.execute("PRAGMA database_list").fetchall()[0][2].endswith("seg-2.db"):
            raise sqlite3.OperationalError("disk I/O error")
        return real(seg_set, con)

    monkeypatch.setattr(segment_search, "_go_on", boom)
    with pytest.raises(main_mod.CountOverSegments):
        _count(session, "harbour")


def test_the_counts_deadline_stops_a_segments_statements_and_lets_them_go(data, session, shared, monkeypatch):
    """The session's deadline reaches the segments' statements (an interrupt or a progress handler on the session's
    connection never would): a segment past it stops, the count says timeout, and the handler is taken off again."""
    import time

    from src.database import maintenance

    _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    _open(data)
    monkeypatch.setattr(segment_search, "PROGRESS_STEPS", 1)
    monkeypatch.setattr(
        maintenance, "other_connection_watch", lambda s, cancel=None: maintenance.OtherConnectionWatch(time.monotonic() - 1, None)
    )
    with pytest.raises(maintenance.StatementTimeout) as got:
        _count(session, "harbour")
    assert not isinstance(got.value, maintenance.MemoryShort)
    monkeypatch.undo()
    _rows, total, cov = _search(session, "harbour")
    assert total == 4 and cov["searched"] == 2, "no handler is left on a segment's connection after the count"


def test_the_memory_stop_reaches_a_segments_statements(data, session, shared, monkeypatch):
    import time

    from src.database import maintenance

    _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    _open(data)
    monkeypatch.setattr(segment_search, "PROGRESS_STEPS", 1)
    monkeypatch.setattr(maintenance, "_available_mb", lambda: 10.0)
    monkeypatch.setattr(
        maintenance, "other_connection_watch",
        lambda s, cancel=None: maintenance.OtherConnectionWatch(time.monotonic() + 600, 100.0),
    )
    with pytest.raises(maintenance.MemoryShort):
        _count(session, "harbour")


def test_a_cancelled_count_stops_its_segments_and_reports_no_timeout(data, session, shared, monkeypatch):
    import src.api.main as main_mod

    _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    _open(data)
    monkeypatch.setattr(segment_search, "PROGRESS_STEPS", 1)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(main_mod.CountOverSegments):
        _count(session, "harbour", count_cancel=cancel)


def test_a_superseded_count_cancels_its_segment_statements():
    import src.api.main as main_mod

    older, newer = threading.Event(), threading.Event()
    with main_mod._COUNTS_LOCK:
        main_mod._COUNTS_IN_FLIGHT.clear()
        main_mod._COUNT_CANCELS.update({901: older, 902: newer})
        main_mod._COUNTS_IN_FLIGHT[901] = object()
    try:
        main_mod._supersede_older_counts(object(), 902)
        assert older.is_set() and not newer.is_set()
    finally:
        with main_mod._COUNTS_LOCK:
            for t in (901, 902):
                main_mod._COUNTS_IN_FLIGHT.pop(t, None)
                main_mod._COUNTS_SUPERSEDED.discard(t)
                main_mod._COUNT_CANCELS.pop(t, None)


def test_a_field_only_query_is_counted_over_every_file(data, session, shared):
    """A query of field filters alone is a browse, which reads every file (stage 4f part 2), so its count is exact over them
    (part 1's review: ``source:eight`` lives in segment 2 only); a segment it cannot read makes no count."""
    import src.api.main as main_mod

    _shared_article(session, 7, "Harbour report", "harbour figures")
    _two_segments(shared)
    sset = _open(data)
    assert _count(session, "source:eight") == 2
    sset.evict(2)
    with pytest.raises(main_mod.CountOverSegments):
        _count(session, "source:eight")
