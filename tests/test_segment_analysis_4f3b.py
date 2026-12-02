"""R826 stage 4f part 3b (docket row 409): coordination, the mind map, links and medical read every corpus file.

Each article lives in one file, so its text, its keywords and its source are read in that file; the rows of the shared tables
(``sources``, ``keywords``) come from the shared file by id, and an article's links are in its own file (R906). A segment
that cannot be read is in no figure and the payload says so (``segments_not_read``). Without segments every route runs exactly as before."""

from __future__ import annotations

import sqlite3

import pytest

from src.analytics import corpus_files
from src.analytics import queries as q
from src.database import segment_search, segment_write
from tests import test_segment_insights_4f as _p3
from tests import test_segment_search as _s

data, shared, session, _closed_after = _s.data, _s.shared, _s.session, _s._closed_after
corpus = _p3.corpus
_open, _shared_article, _seg_rows, _resolve, _route = _s._open, _s._shared_article, _s._seg_rows, _p3._resolve, _p3._route

_STORY = (
    "The harbour authority said on Monday that the new container cranes would double the port's capacity by the end of "
    "next year, after a long dispute with the dock workers' union over shifts, pay and the safety of night operations."
)


@pytest.fixture()
def copies(data, session, shared):
    """One story printed three times: once in the shared file (source 7), once in a segment (source 8), once in another
    segment (source 7 again); and one unrelated article in the first segment."""
    main_id = _shared_article(session, 7, "Cranes to double capacity", _STORY)
    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        one = _seg_rows(t, 8, [("Cranes to double capacity", _STORY), ("Rail news", "the timetable changes on Sunday")])
    w = segment_write.rollover(w)
    with w.transaction() as t:
        two = _seg_rows(t, 7, [("Cranes to double capacity", _STORY + " Updated.")])
    w.close()
    _open(data)
    return main_id, one, two


def _without(seg: int, monkeypatch):
    real = segment_search.fan_out

    def without(seg_set, fn, segs=None, *, watch=None):
        got, missed = real(seg_set, fn, segs=[s for s in (segs or [1, 2]) if s != seg], watch=watch)
        return got, sorted({*missed, *([seg] if segs is None or seg in segs else [])}, reverse=True)

    monkeypatch.setattr(segment_search, "fan_out", without)


def _links(data, rows: list[tuple[int, str]]) -> None:
    """Each link in its article's own file (R906: a segment article's links are in its segment's ``article_links``)."""
    files = [data / "open_omniscience.db", *sorted((data / "corpus").glob("seg-*.db"))]
    for a, u in rows:
        for path in reversed(files):  # a segment's article is the segment's; the shared file last
            con = sqlite3.connect(path)
            try:
                if con.execute("SELECT 1 FROM articles WHERE id = ?", (a,)).fetchone() is None:
                    continue
                con.execute("INSERT INTO article_links (article_id, url, normalized_url) VALUES (?, ?, ?)", (a, u, u))
                con.commit()
                break
            finally:
                con.close()


# ---------------------------------------------------------------------------------------------------------- coordination


def test_a_story_copied_across_files_is_one_cluster(copies, session):
    main_id, one, two = copies
    ids, _t, files = _resolve(session, ids=[main_id, *one, *two])
    res = q.corpus_coordination(session, article_ids=ids, files=files)
    assert res["n_articles"] == 4
    (cluster,) = res["clusters"]
    assert sorted(cluster["article_ids"]) == sorted([main_id, one[0], two[0]])
    assert cluster["distinct_sources"] == 2 and cluster["sources"] == ["Seven", "eight"]
    member = next(m for m in cluster["members"] if m["id"] == one[0])
    assert member["source"] == "eight" and member["domain"] == "eight.test" and member["url"].startswith("https://8.test/")


def test_the_text_of_a_compressed_segment_article_is_read(copies, session, monkeypatch):
    """The stored text is decompressed as ``Article.get_content`` does, whichever file holds it."""
    from src.utils.compression import database_compressor

    main_id, one, two = copies
    ids, _t, files = _resolve(session, ids=[main_id, *one, *two])
    seen: list[bytes] = []
    real = corpus_files.per_file

    def packed(session_, files_, ids_, fn):
        parts = real(session_, files_, ids_, fn)
        for rows in parts:
            for r in rows:
                if isinstance(r, dict) and r.get("id") == one[0]:
                    r["compressed_content"] = database_compressor.compress_text_for_storage(r.pop("content"))
                    r["content"] = None
                    seen.append(r["compressed_content"])
        return parts

    monkeypatch.setattr(corpus_files, "per_file", packed)
    (cluster,) = q.corpus_coordination(session, article_ids=ids, files=files)["clusters"]
    assert seen and one[0] in cluster["article_ids"]


def test_an_unreadable_segment_leaves_its_copies_out_and_the_route_says_so(copies, session, monkeypatch):
    import src.api.insights as ins

    main_id, one, two = copies
    _without(2, monkeypatch)
    ins._read_cache.clear()
    res = _route(ins.insights_corpus_coordination, session, article_ids=",".join(map(str, [main_id, *one, *two])))
    (cluster,) = res["clusters"]
    assert sorted(cluster["article_ids"]) == sorted([main_id, one[0]])
    assert res["segments_not_read"] == 1 and res["total_exact"] is False


def test_the_coordination_route_reads_every_file_for_a_query(copies, session):
    import src.api.insights as ins

    main_id, one, two = copies
    ins._read_cache.clear()
    res = _route(ins.insights_corpus_coordination, session, query="cranes")
    assert sorted(res["clusters"][0]["article_ids"]) == sorted([main_id, one[0], two[0]])
    assert res["total_exact"] is True and "segments_not_read" not in res


# ---------------------------------------------------------------------------------------------------------- the mind map


def test_the_mind_map_counts_keywords_in_every_file(corpus, session):
    main_id, one, two = corpus
    ids, _t, files = _resolve(session, ids=[main_id, *one, *two])
    graph = q.article_graph(session, article_ids=ids, files=files)
    (node,) = graph["nodes"]
    assert node["center"] and node["mentions"] == 1 + 3 + 3 + 1 + 1 and node["articles"] == 5


def test_the_mind_map_route_reads_every_file_and_flags_an_unreadable_one(corpus, session, monkeypatch):
    import src.api.insights as ins

    main_id, one, two = corpus
    ins._read_cache.clear()
    graph = _route(ins.insights_graph, session, query="harbour")
    assert graph["nodes"][0]["mentions"] == 1 + 3 + 1 + 1 and "segments_not_read" not in graph
    _without(2, monkeypatch)
    ins._read_cache.clear()
    graph = _route(ins.insights_graph, session, article_ids=",".join(map(str, [main_id, *one, *two])))
    assert graph["nodes"][0]["mentions"] == 1 + 3 + 3 and graph["segments_not_read"] == 1


def test_a_mind_map_lower_bound_is_not_cached(corpus, session, monkeypatch):
    import src.api.insights as ins

    main_id, one, two = corpus
    ids = ",".join(map(str, [main_id, *one, *two]))
    ins._read_cache.clear()
    with monkeypatch.context() as m:
        _without(2, m)
        assert _route(ins.insights_graph, session, article_ids=ids)["segments_not_read"] == 1
    again = _route(ins.insights_graph, session, article_ids=ids)
    assert again["nodes"][0]["mentions"] == 1 + 3 + 3 + 1 + 1 and "segments_not_read" not in again


# ---------------------------------------------------------------------------------------------------------- links


def test_a_link_cited_from_two_files_counts_both_outlets(corpus, session, data):
    from src.api.link_analysis import corpus_links

    main_id, one, two = corpus
    _links(data, [(one[0], "https://origin.test/report"), (two[0], "https://origin.test/report"),
                  (main_id, "https://origin.test/other"), (one[1], "https://origin.test/other")])
    res = _route(corpus_links, session, article_ids=",".join(map(str, [main_id, *one, *two])))
    by_url = {i["normalized_url"]: i for i in res["items"]}
    # one[0] is source 7 (segment 1), two[0] source 8 (segment 2): two outlets, each source read in its own file
    report = by_url["https://origin.test/report"]
    assert report["citations"] == 2 and report["citing_sources"] == 2 and report["independence"] == "distinct_sources"
    # main_id (shared file) and one[1] (segment 1) are both source 7: one outlet
    other = by_url["https://origin.test/other"]
    assert other["citations"] == 2 and other["citing_sources"] == 1 and other["independence"] == "single_origin"
    assert res["n_articles"] == 5 and res["total_exact"] is True


def test_links_leave_out_an_article_whose_source_could_not_be_read(corpus, session, data, monkeypatch):
    from src.api.link_analysis import corpus_links

    main_id, one, two = corpus
    _links(data, [(main_id, "https://origin.test/a"), (two[0], "https://origin.test/a"), (two[1], "https://origin.test/a")])
    _without(2, monkeypatch)
    res = _route(corpus_links, session, article_ids=",".join(map(str, [main_id, *one, *two])))
    assert res["items"] == [] and res["n_articles"] == 3 and res["segments_not_read"] == 1


def test_links_in_the_shared_file_alone_take_the_single_file_path(corpus, session, data, monkeypatch):
    from src.api.link_analysis import corpus_links

    main_id, _one, _two = corpus
    _links(data, [(main_id, "https://origin.test/a")])
    monkeypatch.setattr(corpus_files, "per_file", lambda *a, **k: pytest.fail("one file: the single statement answers"))
    res = _route(corpus_links, session, article_ids=str(main_id), min_citations=1)
    assert [i["citations"] for i in res["items"]] == [1]


# ---------------------------------------------------------------------------------------------------------- medical


def test_medical_papers_count_the_citing_articles_of_every_file(corpus, session, data, monkeypatch):
    from src.api.medical import medical_corpus_papers

    main_id, one, two = corpus
    _links(data, [(main_id, "https://pubmed.ncbi.nlm.nih.gov/12345678/"), (two[0], "https://pubmed.ncbi.nlm.nih.gov/23456789/")])
    res = _route(medical_corpus_papers, session, query="harbour")
    assert res["n_articles"] == 4 and res["articles_citing"] == 2 and res["total_exact"] is True


def test_medical_says_when_a_segment_was_not_read(corpus, session, data, monkeypatch):
    from src.api.medical import medical_corpus_papers

    main_id, one, two = corpus
    _without(2, monkeypatch)
    res = _route(medical_corpus_papers, session, article_ids=",".join(map(str, [main_id, *one, *two])))
    assert res["segments_not_read"] == 1 and res["total_exact"] is False


# ---------------------------------------------------------------------------------------------------------- no segments


def test_without_segments_the_four_routes_never_reach_a_segment(session, shared, data, monkeypatch):
    import src.api.insights as ins
    from src.api.link_analysis import corpus_links
    from src.api.medical import medical_corpus_papers

    main_id = _shared_article(session, 7, "Harbour report", "harbour figures")
    _links(data, [(main_id, "https://origin.test/a")])
    for name in ("per_file", "locate"):
        monkeypatch.setattr(corpus_files, name, lambda *a, **k: pytest.fail("no segment: never reached"))
    ins._read_cache.clear()
    assert _route(ins.insights_corpus_coordination, session, query="harbour")["n_articles"] == 1
    assert _route(ins.insights_graph, session, query="harbour")["nodes"][0]["mentions"] == 1
    assert _route(corpus_links, session, query="harbour", min_citations=1)["items"][0]["citations"] == 1
    assert _route(medical_corpus_papers, session, query="harbour")["n_articles"] == 1


def test_one_id_list_read_from_two_files_is_two_mind_maps(corpus, session, monkeypatch):
    """A query follows the list it came from: an id a segment holds can be listed as the shared file's row at that id. The
    map of that row is not the map of the segment's article, so the cache keeps them apart."""
    import src.api.insights as ins
    from src.analytics.corpus_files import CorpusFiles
    from src.database.models import Article, KeywordMention

    _main_id, _one, two = corpus
    u = "https://7.test/copy"
    session.add(Article(id=two[0], url=u, canonical_url=u, source_id=7, title="copy", content="c", hash="copyhash",
                        language="en"))
    session.flush()
    session.add(KeywordMention(keyword_id=3, article_id=two[0], source_id=7, count=50))
    session.commit()
    segs = segment_search.active()

    def resolved(where):
        def fake(db, article_ids, *, files_out=None, **_kw):
            files_out.append(CorpusFiles(segs, where=dict(where)))
            return [two[0]], 1
        return fake

    ins._read_cache.clear()
    monkeypatch.setattr(ins, "_resolve_corpus", resolved({}))
    assert _route(ins.insights_graph, session, query="copy")["nodes"][0]["mentions"] == 50
    monkeypatch.setattr(ins, "_resolve_corpus", resolved({two[0]: 2}))
    assert _route(ins.insights_graph, session, query="harbour")["nodes"][0]["mentions"] == 1
