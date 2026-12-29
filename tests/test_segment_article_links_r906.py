"""R906 (docket row 409, item 6): a segment article's links live in an ``article_links`` table inside its own segment file.

The shared file's ``article_links`` and its foreign key stay untouched. A segment's ``article_links`` is made from the model
like every segment table; its two columns that would name a shared-file row (``external_source_id``, ``source_article_id``)
stay NULL in a segment, which the file itself enforces. Reads go per file, delete removes the rows in the segment's own
transaction, and backup and restore carry the table with the file."""

from __future__ import annotations

import sqlite3

import pytest

from src.database import segment_open, segment_schema, segment_search, segment_write
from src.database.segment_schema import SEGMENT_TABLES, segment_table_ddl
from tests import test_segment_insights_4f as _p3
from tests import test_segment_schema as _schema
from tests import test_segment_search as _s

data, shared, session, _closed_after = _s.data, _s.shared, _s.session, _s._closed_after
corpus, _route, _open = _p3.corpus, _p3._route, _s._open
_article, posix_only = _schema._article, _schema.posix_only
NULL_PAIRS = {("article_links", "external_source_id"), ("article_links", "source_article_id")}

# ---------------------------------------------------------------------------------------------------------- step 1: schema


def test_article_links_is_a_segment_table_that_references_only_its_own_articles():
    assert "article_links" in SEGMENT_TABLES
    (create,) = [s for s in segment_table_ddl() if s.startswith("CREATE TABLE article_links")]
    assert "REFERENCES articles" in create, "article_id -> articles stays a constraint inside the file"
    assert "REFERENCES external_sources" not in create and "REFERENCES source_articles" not in create
    assert getattr(segment_schema, "NULL_IN_SEGMENTS", None) == NULL_PAIRS
    for _t, col in segment_schema.NULL_IN_SEGMENTS:
        assert f"CHECK ({col} IS NULL)" in create


def test_the_segment_schema_has_the_link_indexes_the_reads_use():
    ddl = "\n".join(segment_table_ddl())
    # the covering (article_id, normalized_url) index the Links tab reads through, and the URL index a backlink probes
    assert "idx_article_link_article_url ON article_links" in ddl
    assert "idx_article_link_normalized_url ON article_links" in ddl
    names = {r[1] for r in segment_open.reference_schema() if r[0] == "table"}
    assert "article_links" in names, "the exact-schema check expects the table"


@posix_only
def test_a_segment_takes_its_own_article_s_links(data, shared):
    w = segment_write.open_writer(shared)
    try:
        with w.transaction() as t:
            (aid,) = t.add_articles([_article(1)])
            t.add_rows("article_links", [{"article_id": aid, "url": "https://o.test/a", "normalized_url": "o.test/a"}])
        got = w._con.execute("SELECT article_id, url, link_type, classification FROM article_links").fetchall()
        assert got == [(aid, "https://o.test/a", "external", "other")], "model defaults fill what the row leaves out"
    finally:
        w.close()


@posix_only
@pytest.mark.parametrize("column", ["external_source_id", "source_article_id"])
def test_a_segment_link_naming_a_shared_row_is_refused_and_nothing_is_written(data, shared, column):
    w = segment_write.open_writer(shared)
    try:
        with w.transaction() as t:
            (aid,) = t.add_articles([_article(1)])
        with pytest.raises(sqlite3.IntegrityError), w.transaction() as t:
            t.add_rows("article_links", [{"article_id": aid, "url": "u", "normalized_url": "u", column: 1}])
        assert w._con.execute("SELECT COUNT(*) FROM article_links").fetchone()[0] == 0
    finally:
        w.close()


@posix_only
def test_a_segment_link_must_name_an_article_of_this_segment(data, shared):
    w = segment_write.open_writer(shared)
    try:
        with pytest.raises(sqlite3.IntegrityError), w.transaction() as t:
            t.add_rows("article_links", [{"article_id": 1, "url": "u", "normalized_url": "u"}])
        assert w._con.execute("SELECT COUNT(*) FROM article_links").fetchone()[0] == 0
    finally:
        w.close()


# ---------------------------------------------------------------------------------------------------------- step 2: reads

_REPORT, _OTHER, _PUBMED = "https://origin.test/report", "https://origin.test/other", "https://pubmed.ncbi.nlm.nih.gov/12345678/"


def _link(aid: int, url: str, text: str | None = None) -> dict:
    return {"article_id": aid, "url": url, "normalized_url": url, "link_text": text}


@pytest.fixture()
def linked(data, session, shared):
    """A shared article (source 7) and two segments: segment 1 holds a1 (7) and a2 (8), segment 2 holds b1 (8) and b2 (7).
    Every link is written in its article's own file. ``_REPORT`` is cited once in each segment; ``_OTHER`` once in the
    shared file and once in segment 1; b2 cites a PubMed record."""
    from datetime import datetime

    from src.database.models import ArticleLink

    main_id = _s._shared_article(session, 7, "Harbour report", "harbour figures")
    session.add(ArticleLink(article_id=main_id, url=_OTHER, normalized_url=_OTHER, link_text="shared text"))
    session.commit()

    def rows(t, items):
        return t.add_articles([
            {"url": f"https://{sid}.test/{n}", "canonical_url": f"https://{sid}.test/{n}", "source_id": sid, "title": n,
             "content": "harbour", "hash": f"h-{n}", "language": "en", "published_at": when}
            for n, sid, when in items
        ])

    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        a1, a2 = rows(t, [("a1", 7, datetime(2025, 1, 1)), ("a2", 8, datetime(2025, 2, 1))])
        t.add_rows("article_links", [_link(a1, _REPORT, "a text"), _link(a2, _OTHER, "z text")])
    w = segment_write.rollover(w)
    with w.transaction() as t:
        b1, b2 = rows(t, [("b1", 8, datetime(2025, 3, 1)), ("b2", 7, None)])
        t.add_rows("article_links", [_link(b1, _REPORT), _link(b2, _PUBMED)])
    w.close()
    _open(data)
    return main_id, (a1, a2), (b1, b2)


def _all(linked) -> str:
    main_id, (a1, a2), (b1, b2) = linked
    return ",".join(map(str, [main_id, a1, a2, b1, b2]))


def _without(seg: int, monkeypatch):
    from tests import test_segment_analysis_4f3b as _b

    _b._without(seg, monkeypatch)


@posix_only
def test_the_links_tab_reads_each_article_s_links_in_its_own_file(linked, session):
    from src.api.link_analysis import corpus_links

    res = _route(corpus_links, session, article_ids=_all(linked), min_citations=2)
    by_url = {i["normalized_url"]: i for i in res["items"]}
    # cited once in segment 1 and once in segment 2: the min_citations cut is made after the sum, never per file
    assert by_url[_REPORT]["citations"] == 2 and by_url[_REPORT]["citing_sources"] == 2
    # cited once in the shared file and once in segment 1; the sample text is the max over both files
    assert by_url[_OTHER]["citations"] == 2 and by_url[_OTHER]["link_text"] == "z text"
    assert (res["link_reading"]["articles"], res["link_reading"]["read_before"]) == (5, 5), "each article in its own file"
    assert res["n_articles"] == 5 and res["total_exact"] is True and "segments_not_read" not in res


@posix_only
def test_the_links_tab_leaves_an_unreadable_segment_out_and_says_so(linked, session, monkeypatch):
    from src.api.link_analysis import corpus_links

    _without(2, monkeypatch)
    res = _route(corpus_links, session, article_ids=_all(linked), min_citations=1)
    by_url = {i["normalized_url"]: i for i in res["items"]}
    assert by_url[_REPORT]["citations"] == 1 and _PUBMED not in by_url
    assert res["n_articles"] == 3 and res["segments_not_read"] == 1 and res["total_exact"] is False


@posix_only
def test_a_segment_failing_while_its_links_are_read_is_in_no_count(linked, session, monkeypatch):
    """The source of every article was read, then segment 2 fails on its links: its articles leave every count."""
    from src.analytics import corpus_files
    from src.api.link_analysis import corpus_links

    real = corpus_files.per_file
    calls = {"n": 0}

    def flaky(session_, files, ids, fn):
        calls["n"] += 1
        if calls["n"] == 2:  # the first read is the sources, the second the links
            _without(2, monkeypatch)
        return real(session_, files, ids, fn)

    monkeypatch.setattr(corpus_files, "per_file", flaky)
    res = _route(corpus_links, session, article_ids=_all(linked), min_citations=1)
    by_url = {i["normalized_url"]: i for i in res["items"]}
    assert by_url[_REPORT]["citations"] == 1 and res["n_articles"] == 3 and res["segments_not_read"] == 1


@posix_only
def test_backlinks_find_the_citing_articles_of_every_file(linked, session):
    from src.api.link_analysis import articles_by_link

    main_id, (a1, a2), (b1, b2) = linked
    res = articles_by_link(url=_REPORT, domain=None, limit=200, db=session)
    assert res["count"] == 2 and res["article_ids"] == [b1, a1], "newest first, each date read in its own file"
    assert [a["title"] for a in res["articles"]] == ["b1", "a1"]
    assert res["articles"][0]["source"] and res["total_exact"] is True
    other = articles_by_link(url=_OTHER, domain=None, limit=200, db=session)
    assert sorted(other["article_ids"]) == sorted([main_id, a2])
    dom = articles_by_link(url=None, domain="origin.test", limit=200, db=session)
    assert sorted(dom["article_ids"]) == sorted([main_id, a1, a2, b1])


@posix_only
def test_backlinks_say_when_a_segment_was_not_read(linked, session, monkeypatch):
    from src.api.link_analysis import articles_by_link

    _main_id, (a1, _a2), _b = linked
    _without(2, monkeypatch)
    res = articles_by_link(url=_REPORT, domain=None, limit=200, db=session)
    assert res["article_ids"] == [a1] and res["segments_not_read"] == 1 and res["total_exact"] is False
    assert res["ids_complete"] is False, "the ids cannot be the whole citing set when a file was not read"


def _shadow(session, main_id: int, at_id: int, url: str) -> None:
    """A shared-file article at ``at_id`` (an id a segment's range holds) whose shared-file link cites ``url``."""
    con = session.connection().connection.driver_connection
    cols = [r[1] for r in con.execute("PRAGMA table_info(articles)").fetchall()]
    vals = dict(zip(cols, con.execute("SELECT * FROM articles WHERE id = ?", (main_id,)).fetchone(), strict=True))
    vals.update(id=at_id, url="https://shadow.test/x", canonical_url="https://shadow.test/x", hash="h-shadow", title="SHADOW")
    con.execute(f"INSERT INTO articles ({','.join(vals)}) VALUES ({','.join('?' * len(vals))})", list(vals.values()))
    con.execute("INSERT INTO article_links (article_id, url, normalized_url) VALUES (?, ?, ?)", (at_id, url, url))
    session.commit()


@posix_only
def test_backlinks_leave_out_a_shared_row_at_an_id_a_segment_holds(linked, session):
    """The corpus rule: an id a segment holds is the segment's, whether or not the segment's copy cites the link."""
    from src.api.link_analysis import articles_by_link, corpus_links

    main_id, (a1, a2), (b1, _b2) = linked
    _shadow(session, main_id, a2, _REPORT)  # segment 1 holds a2, whose own links cite only _OTHER
    res = articles_by_link(url=_REPORT, domain=None, limit=200, db=session)
    assert res["count"] == 2 and res["article_ids"] == [b1, a1] and "SHADOW" not in [a["title"] for a in res["articles"]]
    assert res["total_exact"] is True and res["ids_complete"] is True
    # the Links tab reads each id in the file locate() gave it, so the shadow row is never read there either
    tab = _route(corpus_links, session, article_ids=_all(linked), min_citations=1)
    assert {i["normalized_url"]: i["citations"] for i in tab["items"]}[_REPORT] == 2


@posix_only
def test_backlinks_leave_out_a_shared_row_in_the_range_of_an_unreadable_segment(linked, session, monkeypatch):
    """Whose row it is cannot be known: it is left out and the answer is a lower bound."""
    from src.api.link_analysis import articles_by_link

    main_id, (a1, _a2), (_b1, b2) = linked
    _shadow(session, main_id, b2 + 1000, _REPORT)  # inside segment 2's range, an id the segment does not hold
    _without(2, monkeypatch)
    res = articles_by_link(url=_REPORT, domain=None, limit=200, db=session)
    assert res["article_ids"] == [a1] and res["segments_not_read"] == 1 and res["total_exact"] is False
    assert res["ids_complete"] is False


@posix_only
def test_a_segment_failing_on_the_sample_text_alone_changes_no_count(linked, session, monkeypatch):
    """Counts read in full stay exact: a sample-text read that fails gives no sample, and the segment is not "not read"."""
    from src.analytics import corpus_files
    from src.api.link_analysis import corpus_links

    real = corpus_files.per_file
    calls = {"n": 0}

    def flaky(session_, files, ids, fn):
        calls["n"] += 1
        if calls["n"] == 3:  # sources, links, then the sample text
            _without(2, monkeypatch)
        return real(session_, files, ids, fn)

    monkeypatch.setattr(corpus_files, "per_file", flaky)
    res = _route(corpus_links, session, article_ids=_all(linked), min_citations=1)
    by_url = {i["normalized_url"]: i for i in res["items"]}
    assert by_url[_REPORT]["citations"] == 2 and by_url[_REPORT]["sample_url"] == _REPORT, "segment 1's sample stays"
    assert by_url[_PUBMED]["citations"] == 1 and by_url[_PUBMED]["sample_url"] is None
    assert res["n_articles"] == 5 and res["total_exact"] is True and "segments_not_read" not in res


def test_backlinks_without_segments_are_the_payload_before_segments(data, session, shared, monkeypatch):
    from src.api.link_analysis import articles_by_link
    from src.database.models import ArticleLink

    main_id = _s._shared_article(session, 7, "Harbour report", "harbour figures")
    session.add(ArticleLink(article_id=main_id, url=_REPORT, normalized_url=_REPORT))
    session.commit()
    monkeypatch.setattr(segment_search, "fan_out", lambda *a, **k: pytest.fail("no segment: never reached"))
    res = articles_by_link(url=_REPORT, domain=None, limit=200, db=session)
    assert res["article_ids"] == [main_id] and "total_exact" not in res


@posix_only
def test_medical_reads_a_segment_article_s_links_in_its_segment(linked, session, monkeypatch):
    from src.api.medical import medical_corpus_papers

    res = _route(medical_corpus_papers, session, article_ids=_all(linked))
    assert res["articles_citing"] == 1 and res["n_articles"] == 5 and res["total_exact"] is True
    assert (res["link_reading"]["articles"], res["link_reading"]["read_before"]) == (5, 5), "each article in its own file"
    _without(2, monkeypatch)
    res = _route(medical_corpus_papers, session, article_ids=_all(linked))
    assert res["articles_citing"] == 0 and res["n_articles"] == 3 and res["segments_not_read"] == 1
    assert res["capped"] is False, "an unread segment is a lower bound, not the candidate cap"


# ---------------------------------------------------------------------------------------------------------- step 3: delete


def _seg_links(data, n: int) -> list[tuple[int, str]]:
    con = sqlite3.connect(f"file:{data / 'corpus' / f'seg-{n}.db'}?mode=ro", uri=True)
    try:
        return [(int(a), str(u)) for a, u in con.execute("SELECT article_id, url FROM article_links ORDER BY article_id")]
    finally:
        con.close()


@posix_only
def test_a_source_delete_removes_its_links_from_every_segment_and_keeps_the_others(linked, data, session):
    from src.database.source_manager import SourceManager

    _main_id, (_a1, a2), (b1, _b2) = linked
    segment_open.close_all()  # the delete opens each segment for writing itself
    assert SourceManager(session=session).delete_source(7) is True
    assert _seg_links(data, 1) == [(a2, _OTHER)] and _seg_links(data, 2) == [(b1, _REPORT)], "source 8's links stay"


@posix_only
def test_a_link_for_an_article_of_a_source_being_deleted_is_refused(linked, data, session, shared, monkeypatch):
    from src.database import segment_delete
    from src.database.segments import SegmentError

    _main_id, _a, (b1, b2) = linked
    segment_open.close_all()
    assert segment_delete.refresh_run_token(session)
    real = segment_delete._delete_in_segment

    def segment_2_fails(seg, con, source_id, g=0):
        if seg.seg_no == 2:
            raise OSError("the disk went away")
        return real(seg, con, source_id, g)

    monkeypatch.setattr(segment_delete, "_delete_in_segment", segment_2_fails)
    with pytest.raises(segment_delete.SourceDeletePending):
        segment_delete.delete_source_everywhere(session, 7, adopt=True)
    assert _seg_links(data, 1) == [(linked[1][1], _OTHER)], "segment 1's delete took source 7's links with its articles"
    assert (b2, _PUBMED) in _seg_links(data, 2), "segment 2 untouched: never half"
    w = segment_write.open_writer(shared)
    try:
        with pytest.raises(SegmentError, match="being deleted"), w.transaction() as t:
            t.add_rows("article_links", [_link(b2, "https://late.test/")])
    finally:
        w.close()
    assert (b2, "https://late.test/") not in _seg_links(data, 2)


@posix_only
def test_a_pending_delete_leaves_its_segment_links_out_of_a_query_s_links_and_papers(linked, data, session, monkeypatch):
    """R856 (4): while source 7's delete is pending, its segment articles leave the query corpus, and their links with them."""
    from src.api.link_analysis import corpus_links
    from src.api.medical import medical_corpus_papers
    from src.database import segment_delete

    segment_open.close_all()
    assert segment_delete.refresh_run_token(session)
    real = segment_delete._delete_in_segment
    monkeypatch.setattr(segment_delete, "_delete_in_segment",
                        lambda seg, con, sid, g=0: (_ for _ in ()).throw(OSError("held")) if seg.seg_no == 2
                        else real(seg, con, sid, g))
    with pytest.raises(segment_delete.SourceDeletePending):
        segment_delete.delete_source_everywhere(session, 7, adopt=True)
    _open(data)
    res = _route(corpus_links, session, query="harbour", min_citations=1)
    by_url = {i["normalized_url"]: i for i in res["items"]}
    assert _PUBMED not in by_url, "b2 (source 7, pending delete) is in no figure"
    assert by_url[_REPORT]["citations"] == 1, "a1 went with segment 1's delete; b1 (source 8) stays"
    papers = _route(medical_corpus_papers, session, query="harbour")
    assert papers["articles_citing"] == 0


# ------------------------------------------------------------------------- docket row 725: the row load is under the watch


def test_a_row_load_past_the_deadline_stops_with_the_session_s_own_error(linked, session, monkeypatch):
    import time

    from src.database import maintenance

    _main, (a1, a2), (b1, b2) = linked
    sset = segment_search.active()
    by_seg = {1: [a1, a2], 2: [b1, b2]}
    monkeypatch.setattr(segment_search, "PROGRESS_STEPS", 1)
    with pytest.raises(maintenance.StatementTimeout) as got:
        segment_search.load_rows(session, sset, by_seg, watch=maintenance.OtherConnectionWatch(time.monotonic() - 1, None))
    assert not isinstance(got.value, maintenance.MemoryShort)
    rows, missed = segment_search.load_rows(session, sset, by_seg)
    assert set(rows) == {a1, a2, b1, b2} and missed == [], "no handler is left on a segment's connection after the stop"


def test_a_row_load_short_of_memory_stops_with_the_memory_error(linked, session, monkeypatch):
    import time

    from src.database import maintenance

    _main, (a1, a2), _two = linked
    monkeypatch.setattr(segment_search, "PROGRESS_STEPS", 1)
    monkeypatch.setattr(maintenance, "_available_mb", lambda: 10.0)
    watch = maintenance.OtherConnectionWatch(time.monotonic() + 600, 100.0)
    with pytest.raises(maintenance.MemoryShort):
        segment_search.load_rows(session, segment_search.active(), {1: [a1, a2]}, watch=watch)


def test_a_row_load_under_a_watch_that_does_not_stop_reads_every_row(linked, session, monkeypatch):
    import time

    from src.database import maintenance

    _main, (a1, a2), (b1, b2) = linked
    monkeypatch.setattr(segment_search, "PROGRESS_STEPS", 1)
    watch = maintenance.OtherConnectionWatch(time.monotonic() + 600, None)
    rows, missed = segment_search.load_rows(session, segment_search.active(), {1: [a1, a2], 2: [b1, b2]}, watch=watch)
    assert set(rows) == {a1, a2, b1, b2} and missed == [] and watch.stopped is None


def test_a_cancelled_row_load_raises_nothing_and_says_which_segments_it_did_not_read(linked, session, monkeypatch):
    import threading
    import time

    from src.database import maintenance

    _main, (a1, a2), _two = linked
    cancel = threading.Event()
    cancel.set()
    monkeypatch.setattr(segment_search, "PROGRESS_STEPS", 1)
    watch = maintenance.OtherConnectionWatch(time.monotonic() + 600, None, cancel)
    rows, missed = segment_search.load_rows(session, segment_search.active(), {1: [a1, a2]}, watch=watch)
    assert rows == {} and missed == [1] and watch.stopped == "cancelled"


def test_the_backlinks_row_load_runs_under_the_route_s_watch(linked, session, monkeypatch):
    import time

    from src.api import link_analysis
    from src.database import maintenance

    _main, (a1, _a2), (b1, _b2) = linked
    monkeypatch.setattr(segment_search, "PROGRESS_STEPS", 1)
    monkeypatch.setattr(
        maintenance, "other_connection_watch", lambda s, cancel=None: maintenance.OtherConnectionWatch(time.monotonic() - 1, None)
    )
    missed: set[int] = set()
    with pytest.raises(maintenance.StatementTimeout):
        link_analysis._segment_article_rows(session, {a1: 1, b1: 2}, missed)
    monkeypatch.undo()
    rows = link_analysis._segment_article_rows(session, {a1: 1, b1: 2}, missed)
    assert {r[0].id for r in rows} == {a1, b1} and missed == set()
