"""Row 1105 A (R1069): search top lists inside each library part, and a page over every part from them.

- A fuzz test over libraries split into a main file and two parts, with lists in some files and not others, a small list
  depth (so the bounds decide), and articles added, rewritten and deleted after the lists were built: every page the lists
  answer is the page one file holding the whole library gives. Its twin, with the bound check off, gets pages wrong (so the
  bound is what makes them right).
- A part gets no prefix lists, and a query with a prefix over parts is left to the search as before.
- A part with lists passes the part schema check; with one list object missing or changed it does not.
- A delete in a part takes its list rows in the same transaction (row 1106's trigger, R1064 inside the part).
- A bulk-loaded part gets its lists when it is sealed, and opens.
"""

from __future__ import annotations

import random
import sqlite3
import time
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

import tests.test_search_golden_one_file_vs_split_row1083 as g
import tests.test_search_relevance_one_order_row1089 as r89
from src.database import fts, fts_norm, fts_top, fts_top_parts, models, segment_open
from src.database import global_rank as gr
from tests._app_engine import app_sqlite_engine

_WORDS = ["harbour", "rail", "crane", "pilot", "grain", "price", "storm", "w3", "w12"]
_MULTI = ["w1*", "w2*", "st*"]


@pytest.fixture(autouse=True)
def _closed_after():
    fts_top_parts._SPENT.n = 0  # a test that calls the page's parts directly starts with a fresh budget
    yield
    segment_open.close_all()


def _queries(rng: random.Random) -> list[str]:
    qs = list(_WORDS) + list(_MULTI)
    for _ in range(12):
        a, b = rng.sample(_WORDS, 2)
        qs += [f"{a} {b}", f"{a} OR {b}"]
    return qs


def _whole_scores(whole: Path, match: str) -> dict[int, float]:
    """FTS5's own scores in the one file holding the whole library, through the user gate."""
    eng = app_sqlite_engine(whole / "open_omniscience.db")
    try:
        with eng.connect() as c:
            wt, wb = fts._bm25_weights()
            return {int(r[0]): float(r[1]) for r in c.execute(text(
                "SELECT rowid, bm25(article_fts, :wt, :wb) FROM article_fts WHERE article_fts MATCH :q" + fts._user_gate()),  # nosec B608
                {"q": match, "wt": wt, "wb": wb})}
    finally:
        eng.dispose()


def _varint(v: int) -> bytes:
    """SQLite's FTS5 varint for ``v`` (big-endian 7-bit groups), as the docsize and averages records hold it."""
    out = [v & 0x7F]
    v >>= 7
    while v:
        out.append(0x80 | (v & 0x7F))
        v >>= 7
    return bytes(reversed(out))


def _right(got: list[int], scores: dict[int, float], k: int) -> bool:
    """``got`` is the one-file page: the same ids in the same order as the one file lists them (near-ties by id, R1047)."""
    return got == gr._tie_sorted(scores)[:k]


def _part_paths(split: Path) -> list[Path]:
    return sorted((split / "corpus").glob("seg-*.db"))


def _lists_in_part(path: Path) -> int:
    con = sqlite3.connect(path, isolation_level=None)
    fts_norm.register(con)
    try:
        return fts_top_parts.build_part_lists(con)
    finally:
        con.close()


def _move_part(path: Path, rng: random.Random) -> None:
    """In a part, after its lists: rows deleted, rewritten (the part's own triggers see them) and quarantined (the gate)."""
    con = sqlite3.connect(path, isolation_level=None)
    fts_norm.register(con)
    con.execute("PRAGMA trusted_schema = ON")  # as the app's part writes run (after the exact schema check)
    try:
        ids = [int(r[0]) for r in con.execute("SELECT id FROM articles ORDER BY id")]
        picked = rng.sample(ids, 22)
        con.execute("BEGIN")
        for i in picked[:12]:
            con.execute("DELETE FROM keyword_mentions WHERE article_id = ?", (i,))
            con.execute("DELETE FROM articles WHERE id = ?", (i,))
        for i in picked[12:17]:
            con.execute("UPDATE articles SET content = ? WHERE id = ?",
                        (" ".join(rng.choice(_WORDS) for _ in range(rng.randint(5, 40))), i))
        _quarantine_best(con, 5)
        con.execute("COMMIT")
    finally:
        con.close()


def _quarantine_best(con, n: int) -> None:
    """Quarantine the ``n`` rows that hold the most of the commonest words (rows a page would otherwise show)."""
    for w in ("harbour", "rail", "w3"):
        for (i,) in con.execute("SELECT rowid FROM article_fts WHERE article_fts MATCH ? ORDER BY bm25(article_fts) LIMIT ?",
                                (fts.build_match(w, grammar=True), n)).fetchall():
            con.execute("UPDATE articles SET quarantined = 1 WHERE id = ?", (i,))


def _library(tmp_path: Path, monkeypatch, seed: int, rng: random.Random, *, lists: tuple[bool, bool, bool]):
    split, whole = r89._build(tmp_path, monkeypatch, seed, key=None)
    monkeypatch.setenv("OO_SEARCH_TOP_PART_MIN", "3")
    monkeypatch.setenv("OO_SEARCH_TOP_MIN", "100000")  # a file with no list ranks its matches itself
    for path, want in zip(_part_paths(split), lists[1:], strict=True):
        if want:
            assert _lists_in_part(path) > 0
            _move_part(path, rng)
    return split, whole


def _run(tmp_path, monkeypatch, seed: int, *, check: bool, lists: tuple[bool, bool, bool] | None = None) -> tuple[int, int]:
    rng = random.Random(seed * 7919 + 1)  # not the builder's sequence (its articles would come again)
    monkeypatch.setattr(fts_top, "DEPTH", rng.choice([6, 12, 25]))
    drawn = (rng.random() < 0.8, rng.random() < 0.8, rng.random() < 0.7)
    lists = drawn if lists is None else lists
    split, whole = _library(tmp_path, monkeypatch, seed, rng, lists=lists)
    monkeypatch.setenv("OO_DATA_DIR", str(split))
    sset = g._open(split)
    eng = app_sqlite_engine(split / "open_omniscience.db")
    used = wrong = 0
    try:
        with Session(eng) as s:
            if lists[0]:
                for w in _WORDS + _MULTI:
                    fts_top.build_term(s, w)
                # after the build: new rows above the watermark, a rewrite and a delete in the main file
                arts = g._articles(rng, 15)
                top = int(s.execute(text("SELECT MAX(COALESCE(id_hi, id_lo)) FROM corpus_segments")).scalar() or 0)
                new = list(zip(range(top + 1, top + 1 + len(arts)), arts, strict=True))  # above every part's range
                s.commit()
                g._insert_shared(sqlite3.connect(split / "open_omniscience.db"), new)
                first = [int(r[0]) for r in s.execute(text("SELECT id FROM articles ORDER BY id LIMIT 60"))]
                for i in rng.sample(first, 4):
                    s.execute(text("UPDATE articles SET content = :c WHERE id = :i"),
                              {"c": " ".join(rng.choice(_WORDS) for _ in range(rng.randint(5, 40))), "i": i})
                s.execute(text("DELETE FROM keyword_mentions WHERE article_id = :i"), {"i": first[-1]})
                s.execute(text("DELETE FROM articles WHERE id = :i"), {"i": first[-1]})
                s.commit()
            else:
                new = []
            q = sqlite3.connect(split / "open_omniscience.db", isolation_level=None)
            try:
                q.execute("BEGIN")
                _quarantine_best(q, 4)
                q.execute("COMMIT")
            finally:
                q.close()
            # the one-file library gets the same writes (it is the reference)
            _mirror(split, whole, new)
            for q in _queries(rng):
                match = fts.build_match(q, grammar=True)
                plan = fts_top.plan_of(s, match)
                if plan is None:
                    continue
                scores = _whole_scores(whole, match)
                for k in (1, 3, 5, 10, 20):
                    got = fts_top_parts.parts_page(s, sset, plan, k, check_bound=check)
                    s.rollback()
                    if got is not None and any(fts_top.is_prefix(t) for t in plan.terms.values()):
                        raise AssertionError(q)  # parts have no prefix lists
                    if got is None:
                        continue
                    used += 1
                    ids, where = got
                    if not _right(ids, scores, k):
                        wrong += 1
                    for i in ids:
                        owner = next((seg.seg_no for seg in sset.segments if seg.id_lo <= i <= seg.id_hi), 0)
                        assert where.get(i, 0) == owner, (q, i)
    finally:
        eng.dispose()
        sset.close()
    fts_top.STATS.clear()
    return used, wrong


def _mirror(split: Path, whole: Path, new: list) -> None:
    """Make the one-file library hold exactly the split library's articles (the deletes, rewrites and new rows above)."""
    rows: dict[int, tuple] = {}
    quarantined: dict[int, object] = {}
    for p in [split / "open_omniscience.db", *_part_paths(split)]:
        con = sqlite3.connect(p)
        try:
            for r in con.execute("SELECT id, title, content, quarantined FROM articles"):
                rows[int(r[0])] = (r[1], r[2])
                quarantined[int(r[0])] = r[3]
        finally:
            con.close()
    if new:
        g._insert_shared(sqlite3.connect(whole / "open_omniscience.db"), new)
    e = app_sqlite_engine(whole / "open_omniscience.db")
    try:
        with Session(e) as w:
            have = {int(r[0]): (r[1], r[2]) for r in w.execute(text("SELECT id, title, content FROM articles"))}
            for i in sorted(set(have) - set(rows)):
                w.execute(text("DELETE FROM keyword_mentions WHERE article_id = :i"), {"i": i})
                w.execute(text("DELETE FROM articles WHERE id = :i"), {"i": i})
            for i, (t, c) in rows.items():
                if i in have and have[i] != (t, c):
                    w.execute(text("UPDATE articles SET title = :t, content = :c WHERE id = :i"), {"t": t, "c": c, "i": i})
            for i, mark in quarantined.items():
                w.execute(text("UPDATE articles SET quarantined = :m WHERE id = :i"), {"m": mark, "i": i})
            w.commit()
            assert {int(r[0]) for r in w.execute(text("SELECT id FROM articles"))} == set(rows)
    finally:
        e.dispose()


@pytest.mark.parametrize("seed", [3, 11, 29, 47])
@pytest.mark.parametrize("lists", [None, (False, True, True), (True, False, False), (False, False, True)])
def test_every_page_over_parts_from_the_lists_is_the_one_file_page(tmp_path, monkeypatch, seed, lists):
    """``lists``: which files have lists (main, part 1, part 2); None draws it. A file without one ranks its own matches."""
    used, wrong = _run(tmp_path, monkeypatch, seed, check=True, lists=lists)
    assert used > 0
    assert wrong == 0


def test_one_word_pages_take_counts_from_the_ranking_and_stay_right(tmp_path, monkeypatch):
    """A one-word query reads no candidate again: its counts come from the per-column scores read with the ranking."""
    from src.database import global_rank as gr

    real, single = gr._read_candidates, []

    def counted(con, phrases, *a, **kw):
        if len(phrases) == 1:
            single.append(len(a[0]) if a else 0)
        return real(con, phrases, *a, **kw)

    monkeypatch.setattr(gr, "_read_candidates", counted)
    used, wrong = _run(tmp_path, monkeypatch, 11, check=True, lists=(False, False, False))
    assert used > 0
    assert wrong == 0
    assert single == []


def test_a_score_the_counts_do_not_give_back_is_read_again():
    from types import SimpleNamespace

    from src.database import global_rank as gr

    p = SimpleNamespace(index=0, match="w")
    plan = SimpleNamespace(phrases=[p], match="w")
    totals = SimpleNamespace(rows=1000, tokens=20000)
    f = fts_top_parts._File(1, None, "", totals, {0: 50}, {0: {}}, {7: 20, 8: 20})
    local_idf, avgdl = gr.idf(1000, 50), 20.0

    def one(t: int, b: int, w: tuple[float, float]) -> float:
        a = gr._freq(t, b, w)
        return -local_idf * ((a * (gr.K1 + 1.0)) / (a + gr.K1 * (1 - gr.B + gr.B * 20 / avgdl)))

    f.unread = {7, 8}
    f.scored = {7: (one(1, 2, (2.0, 1.0)), one(1, 0, (1.0, 0.0)), one(0, 2, (0.0, 1.0))),
                8: (one(1, 2, (2.0, 1.0)) * 1.001, one(1, 0, (1.0, 0.0)), one(0, 2, (0.0, 1.0)))}
    fts_top_parts._counts_from_scores(f, plan, (2.0, 1.0))
    assert f.counts[0] == {7: (1, 2)}
    assert f.unread == {8}


def test_without_the_bound_check_pages_over_parts_go_wrong(tmp_path, monkeypatch):
    wrong = 0
    for seed in (3, 11, 29, 47):
        d = tmp_path / str(seed)
        d.mkdir()
        wrong += _run(d, monkeypatch, seed, check=False)[1]
        if wrong:
            break
    assert wrong > 0  # the bound is what makes the pages right


def test_a_part_gets_word_lists_only(tmp_path, monkeypatch):
    """No prefix list in a part: each would cost a read merging every word under the prefix at the seal."""
    path = _a_part(tmp_path, monkeypatch)
    monkeypatch.setenv("OO_SEARCH_TOP_PART_MIN", "3")
    con = sqlite3.connect(path, isolation_level=None)
    fts_norm.register(con)
    try:
        assert fts_top_parts.build_part_lists(con) > 0
        terms = [str(r[0]) for r in con.execute(f"SELECT term FROM {fts_top.WORDS}")]
        assert terms and not any(fts_top.is_prefix(t) for t in terms)
    finally:
        con.close()


def _a_part(tmp_path, monkeypatch) -> Path:
    split, _whole = r89._build(tmp_path, monkeypatch, 7, key=None)
    return _part_paths(split)[0]


def test_the_part_schema_check_takes_the_lists_whole_or_not_at_all(tmp_path, monkeypatch):
    path = _a_part(tmp_path, monkeypatch)
    monkeypatch.setenv("OO_SEARCH_TOP_PART_MIN", "3")
    con = sqlite3.connect(path, isolation_level=None)
    fts_norm.register(con)
    try:
        assert segment_open.check_schema(con)  # no lists
        assert fts_top_parts.build_part_lists(con) > 0
        assert segment_open.check_schema(con)  # every list object
        con.execute("DROP TRIGGER article_fts_top_ad")
        assert not segment_open.check_schema(con)  # one missing
        con.execute(fts_top.list_ddl()[-1])
        assert segment_open.check_schema(con)
        con.execute("DROP INDEX article_fts_top_article")
        con.execute(f"CREATE INDEX article_fts_top_article ON {fts_top.TOP}(term)")
        assert not segment_open.check_schema(con)  # one changed
    finally:
        con.close()


def test_a_delete_in_a_part_takes_its_list_rows(tmp_path, monkeypatch):
    path = _a_part(tmp_path, monkeypatch)
    monkeypatch.setenv("OO_SEARCH_TOP_PART_MIN", "3")
    con = sqlite3.connect(path, isolation_level=None)
    fts_norm.register(con)
    try:
        assert fts_top_parts.build_part_lists(con) > 0
        aid, before = con.execute(f"SELECT article_id, count(*) FROM {fts_top.TOP} GROUP BY article_id ORDER BY 2 DESC LIMIT 1").fetchone()
        n_before = dict(con.execute(f"SELECT term, n FROM {fts_top.WORDS}").fetchall())
        terms = [str(r[0]) for r in con.execute(f"SELECT term FROM {fts_top.TOP} WHERE article_id = ?", (aid,))]
        con.execute("BEGIN")
        con.execute("DELETE FROM keyword_mentions WHERE article_id = ?", (aid,))
        con.execute("DELETE FROM articles WHERE id = ?", (aid,))
        assert con.execute(f"SELECT count(*) FROM {fts_top.TOP} WHERE article_id = ?", (aid,)).fetchone()[0] == 0
        con.execute("COMMIT")
        n_after = dict(con.execute(f"SELECT term, n FROM {fts_top.WORDS}").fetchall())
        assert before == len(terms) > 0
        for t in n_before:
            assert n_after[t] == n_before[t] - terms.count(t)
            assert n_after[t] == con.execute(f"SELECT count(*) FROM {fts_top.TOP} WHERE term = ?", (t,)).fetchone()[0]
    finally:
        con.close()


def test_a_sealed_part_gets_its_lists_and_opens(tmp_path, monkeypatch):
    from src.database import segment_write

    d = tmp_path / "lib"
    con = g._store(d, monkeypatch)
    monkeypatch.setenv("OO_SEARCH_TOP_PART_MIN", "3")
    rng = random.Random(4)
    load = segment_write.open_bulk_load(con, size=5000)
    with load.transaction() as t:
        t.add_articles(g._articles(rng, 200))
    seg = load.seal()
    con.close()
    part = sqlite3.connect(d / "corpus" / seg.file_name)
    try:
        assert part.execute(f"SELECT count(*) FROM {fts_top.WORDS}").fetchone()[0] > 0
        assert part.execute(f"SELECT count(*) FROM {fts_top.TOP}").fetchone()[0] > 0
        assert segment_open.check_schema(part)
        # every listed row gives back FTS5's own score in the part
        wt, wb = fts._bm25_weights()
        totals = gr.file_totals(part)
        term, hits = part.execute(f"SELECT term, hits FROM {fts_top.WORDS} WHERE term NOT LIKE '%*' LIMIT 1").fetchone()
        fts_scores = {int(r[0]): float(r[1]) for r in part.execute(
            "SELECT rowid, bm25(article_fts, ?, ?) FROM article_fts WHERE article_fts MATCH ?", (wt, wb, fts_top.match_of(term)))}
        avgdl = totals.tokens / totals.rows
        for aid, tn, bn, ln in part.execute(f"SELECT article_id, title_n, body_n, len FROM {fts_top.TOP} WHERE term = ?", (term,)):
            a = gr._freq(int(tn), int(bn), (wt, wb))
            mine = -gr.idf(totals.rows, int(hits)) * ((a * (gr.K1 + 1.0)) / (a + gr.K1 * (1 - gr.B + gr.B * int(ln) / avgdl)))
            assert abs(mine - fts_scores[int(aid)]) <= 1e-12 * abs(fts_scores[int(aid)])
    finally:
        part.close()
    sset = g._open(d)
    try:
        assert not sset._unavailable, sset._unavailable
    finally:
        sset.close()


def test_the_search_list_over_parts_takes_the_page_from_the_lists(tmp_path, monkeypatch):
    """Through the app's own list query: a capped relevance page over the main file and two parts comes from the lists, is
    the one-file page, and says what the segment path says (every part searched, capped at the cap, one-file order)."""
    import src.api.main as m

    rng = random.Random(61)
    monkeypatch.setattr(fts_top, "DEPTH", 40)
    monkeypatch.setattr(m, "_MAX_FTS_CANDIDATES", 30)
    monkeypatch.setattr(fts, "_MAX_CANDIDATES", 30)  # the path the lists replace caps there too: both say the same
    split, whole = _library(tmp_path, monkeypatch, 61, rng, lists=(True, True, True))
    monkeypatch.setenv("OO_DATA_DIR", str(split))
    sset = g._open(split)
    assert not sset._unavailable
    eng = app_sqlite_engine(split / "open_omniscience.db")
    fts_top.STATS.clear()
    try:
        with Session(eng) as s:
            for w in _WORDS:
                assert fts_top.build_term(s, w)
            s.commit()
            _mirror(split, whole, [])  # the deletes made in the parts
            monkeypatch.setattr(segment_open, "_CURRENT", sset)
            for q in ("harbour", "rail", "harbour rail", "crane OR pilot"):
                scores = _whole_scores(whole, fts.build_match(q, grammar=True))
                for offset, limit in ((0, 10), (5, 10), (0, 1)):
                    cov: dict = {}
                    where: dict = {}
                    cap: dict = {}
                    before = fts_top.STATS.get("parts_used", 0)
                    rows, total = m._query_articles(s, query=q, source=None, start_date=None, end_date=None, language=None,
                                                    tags=None, offset=offset, limit=limit, coverage=cov, where_out=where,
                                                    capped=cap)
                    ids = [r.id for r in rows]
                    assert total == 30 and cap == {"cap": 30}
                    assert cov["searched"] == cov["total"] == 2 and cov["capped"]
                    if fts_top.STATS.get("parts_used", 0) == before:
                        continue  # not proved from the lists: the search ranked as before
                    assert cov["relevance_exact"] and not m._parts_capped(cov)  # row 1123: no capped sentence
                    want = sorted(scores, key=lambda i: (scores[i], i))[offset:]
                    assert _right(ids, {i: scores[i] for i in want}, limit), q
                    for i in ids:
                        owner = next((seg.seg_no for seg in sset.segments if seg.id_lo <= i <= seg.id_hi), 0)
                        assert where.get(i, 0) == owner
    finally:
        eng.dispose()
        sset.close()
    assert fts_top.STATS.get("parts_used", 0) >= 6, fts_top.STATS


def _app_split(tmp_path, monkeypatch, seed: int):
    import src.api.main as m

    rng = random.Random(seed)
    monkeypatch.setattr(fts_top, "DEPTH", 40)
    monkeypatch.setattr(m, "_MAX_FTS_CANDIDATES", 30)
    monkeypatch.setattr(fts, "_MAX_CANDIDATES", 30)
    split, _whole = _library(tmp_path, monkeypatch, seed, rng, lists=(True, True, True))
    monkeypatch.setenv("OO_DATA_DIR", str(split))
    sset = g._open(split)
    assert not sset._unavailable
    monkeypatch.setattr(segment_open, "_CURRENT", sset)
    return m, split, sset


def _ask(m, s, q: str, **kw):
    cov: dict = {}
    rows, total = m._query_articles(s, query=q, source=None, start_date=None, end_date=None, language=kw.pop("language", None),
                                    tags=None, offset=0, limit=10, coverage=cov, **kw)
    return [r.id for r in rows], total


def test_an_error_reading_a_part_falls_back_to_the_search_as_before(tmp_path, monkeypatch):
    """Any driver's error (sqlcipher3's shares no base class with sqlite3's) in the lists over parts is not the search's: it
    ranks as before."""
    m, split, sset = _app_split(tmp_path, monkeypatch, 67)
    eng = app_sqlite_engine(split / "open_omniscience.db")

    def boom(*_a, **_k):
        raise sqlite3.OperationalError("disk I/O error")  # a driver's error: the search ranks as before

    try:
        with Session(eng) as s:
            for w in _WORDS:
                assert fts_top.build_term(s, w)
            s.commit()
            fts_top.STATS.clear()
            with_lists = _ask(m, s, "harbour")
            assert fts_top.STATS.get("parts_used", 0) == 1
            monkeypatch.setattr(fts_top_parts, "parts_page", boom)
            ids, total = _ask(m, s, "harbour")
            assert total == with_lists[1] and len(ids) == len(with_lists[0])  # ranked by the segment path, as before
            assert fts_top.STATS.get("parts_error", 0) == 1

            pending = models.SourceGroup(name="unsaved caller change")
            s.add(pending)  # a driver's error in the lists ends no transaction of the caller's (the connection is not lost)
            assert fts_top_parts.top_page_over_parts(s, sset, "harbour", 3, cap=3) is None
            assert pending in s  # flushed by the search's own reads, and not rolled back (a rollback would expunge it)
            s.rollback()

            def bug(*_a, **_k):
                raise KeyError("not a driver's error")

            monkeypatch.setattr(fts_top_parts, "parts_page", bug)  # a bug in the lists' code is raised, never hidden
            with pytest.raises(KeyError):
                fts_top_parts.top_page_over_parts(s, sset, "harbour", 3, cap=3)
    finally:
        eng.dispose()
        sset.close()


def test_a_filter_or_quarantined_items_included_never_take_a_page_from_the_lists_over_parts(tmp_path, monkeypatch):
    from src.api.search_filters import AdvancedSearch

    m, split, sset = _app_split(tmp_path, monkeypatch, 71)
    eng = app_sqlite_engine(split / "open_omniscience.db")
    try:
        with Session(eng) as s:
            for w in _WORDS:
                assert fts_top.build_term(s, w)
            s.commit()
            fts_top.STATS.clear()
            _ask(m, s, "harbour", language="en")
            _ask(m, s, "harbour", adv=AdvancedSearch(include_quarantined=True))
            assert not any(k.startswith("parts_") for k in fts_top.STATS), fts_top.STATS
            _ask(m, s, "harbour")
            assert fts_top.STATS.get("parts_used", 0) == 1  # the same query without them does
    finally:
        eng.dispose()
        sset.close()


def test_the_list_layout_in_parts_is_pinned():
    """A part sealed with lists is opened only if its list objects are exactly this build's (``check_schema``), and no
    idle builder writes into a closed part: a change to the list DDL makes every part sealed before it unreadable until a
    migration of parts (or the row 1105 B merge) rewrites them. Change this digest only together with that path."""
    import hashlib

    got = hashlib.sha256("".join(fts_top.list_ddl()).encode()).hexdigest()
    assert got == "f40fc4464ace7e74bc73f45a506ce6f523c5c07fbbd27a09dae225f611234f75"


@pytest.mark.skipif(not __import__("src.database.connect", fromlist=["have_driver"]).have_driver(), reason="sqlcipher3 not installed")
@pytest.mark.skipif(__import__("os").name != "posix", reason="inode pins (POSIX)")
def test_encrypting_a_part_keeps_its_lists_and_the_copy_opens(tmp_path, monkeypatch):
    """Stage 8's encrypt over parts copies a part whole (``sqlcipher_export``): its lists come with it, encrypted, and the
    copy passes the part's checks."""
    import json
    import os

    from src.database import at_rest_state
    from src.database.segments import Reservation, Segment

    d = tmp_path / "data"
    d.mkdir()
    (d / at_rest_state.RECORD_NAME).write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(d))
    import src.api.unlock as unlock

    monkeypatch.setattr(unlock, "main_db_path", lambda **_: d / "open_omniscience.db")
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "start_background_open", lambda *a, **k: None)
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: False)
    pw = "row-1105a-test-passphrase-not-secret"
    p = segment_open.create_segment(Reservation(1, "seg-1.db", 1000, 1999))
    con = sqlite3.connect(p, isolation_level=None)
    for ddl in fts_top.list_ddl():
        con.execute(ddl)
    con.execute(f"INSERT INTO {fts_top.STATE}(k, watermark, tok) VALUES (1, 0, 'x')")
    con.close()
    st = os.lstat(p)
    seg = Segment(1, "seg-1.db", "closed", 1000, 1999)
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: True)
    with segment_open.exclusive_files(reopen=False):
        rw = segment_open.rewrite_segment(seg, key_to=pw, plaintext_pin=(st.st_dev, st.st_ino))
        segment_open.replace_segment(rw, key=pw, retire=True)
    assert (d / "corpus" / "seg-1.db").read_bytes()[:15] != b"SQLite format 3"
    con = segment_open.open_segment(seg, key=pw)  # every reader check, the schema among them
    try:
        assert con.execute(f"SELECT watermark, tok FROM {fts_top.STATE}").fetchone() == (0, "x")
        assert {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")} >= set(fts_top.TRIGGERS)
    finally:
        con.close()
    segment_open.close_all()


from tests.test_segment_delete import _two_segments, data, session, shared  # noqa: E402,F401 - the segment delete's fixtures


def test_a_source_delete_over_parts_takes_the_list_rows_of_its_articles(data, session, shared, monkeypatch):  # noqa: F811
    """The app's own source delete across parts (``segment_delete``, R1064 inside a part): in the part that has lists, the
    deleted articles' list rows go in the part's own delete transaction, the counts follow, and the part still opens."""
    from src.database.source_manager import SourceManager

    _two_segments(shared)
    monkeypatch.setenv("OO_SEARCH_TOP_PART_MIN", "1")
    part = data / "corpus" / "seg-1.db"
    con = sqlite3.connect(part, isolation_level=None)
    fts_norm.register(con)
    try:
        assert fts_top_parts.build_part_lists(con) > 0
        gone = {int(r[0]) for r in con.execute("SELECT id FROM articles WHERE source_id = 7")}
        assert gone & {int(r[0]) for r in con.execute(f"SELECT article_id FROM {fts_top.TOP}")}
    finally:
        con.close()
    assert SourceManager(session=session).delete_source(7) is True
    con = sqlite3.connect(f"file:{part}?mode=ro", uri=True)
    try:
        assert con.execute("SELECT count(*) FROM articles WHERE source_id = 7").fetchone()[0] == 0
        assert not gone & {int(r[0]) for r in con.execute(f"SELECT article_id FROM {fts_top.TOP}")}
        for term, n in con.execute(f"SELECT term, n FROM {fts_top.WORDS}").fetchall():
            assert n == con.execute(f"SELECT count(*) FROM {fts_top.TOP} WHERE term = ?", (term,)).fetchone()[0]
        assert segment_open.check_schema(con)
    finally:
        con.close()


def test_a_lifted_bound_holds_whatever_the_library_statistics_become():
    """A list's bound lifted to the library's statistics is never below what an unlisted row can score now: drawn over
    lengths, frequencies and average lengths that grow and shrink. Without the average-length factor it falls below."""
    rng = random.Random(1105)

    def term(a: float, d: float, idf: float, avgdl: float) -> float:
        return idf * (a * (gr.K1 + 1.0)) / (a + gr.K1 * (1 - gr.B + gr.B * d / avgdl))

    broke_without = 0
    for _ in range(20000):
        a, d = rng.uniform(0.5, 30.0), rng.uniform(1.0, 400.0)
        idf_then, idf_now = rng.uniform(1e-6, 8.0), rng.uniform(1e-6, 8.0)
        avgdl_then, avgdl_now = rng.uniform(3.0, 200.0), rng.uniform(3.0, 200.0)
        b = term(a, d, idf_then, avgdl_then)  # the row at the bound (no unlisted row scored more)
        now = term(a, d, idf_now, avgdl_now)
        assert now <= fts_top_parts.lifted_bound(b, idf_then, avgdl_then, idf_now, avgdl_now) * (1 + 1e-12)
        broke_without += now > idf_now * (b / idf_then) * (1 + 1e-12)
    assert broke_without > 0  # the factor is needed: without it the bound is too low somewhere


@pytest.mark.parametrize("table, column, value, reason", [
    ("words", "bound", -1.0, "bad_list"),  # would lower the bound
    ("words", "wt", "x", "bad_list"),  # text: the list tables are not STRICT
    ("words", "rows", 1e999, "bad_list"),  # an infinity in an integer column
    ("words", "depth", 1e999, "bad_list"),
    ("words", "change_seq", "x", "bad_list"),
    ("top", "title_n", -1, "bad_list"),  # a listed count no build writes
    ("top", "len", "x", "bad_list"),
    ("top", "title_n", 10**12, "bad_list"),  # in range, but more than the row's words: the score loop would run 10**12 times
    ("words", "tokens", 1e-320, "bad_list"),  # fewer tokens than matching rows: an average length near zero, an infinite bound
    ("changes", "article_id", "x", "bad_value"),  # a change-log row no trigger writes
    ("changes", "article_id", 1e999, "bad_value"),
    ("index", "block", "x", "bad_list"),  # the part's own FTS5 statistics damaged
    ("index", "block", b"\x80", "bad_value"),  # a truncated varint
    ("index", "block", b"", "bad_list"),  # no statistics for rows the part holds: never left out of a page that says exact
    ("docsize", "sz", _varint(2**40) + _varint(3), "bad_list"),  # a size no article has (FTS5 reads 31 bits of it)
    ("both", "", 2**40, "bad_list"),  # the size and the list forged together: the score loop would run 2**40 times
    ("both", "", fts_top_parts.MAX_ROW_TOKENS, "too_many_words"),  # every row at the ceiling: the page's budget, not each row's
    ("nostats", "", None, "bad_list"),  # statistics and sizes both gone, the rows still matched: never left out
    ("nostats", "", True, "bad_list"),  # ... and no segment either: the index pages remain
    ("words", "depth", 2001, "bad_list"),  # deeper than any build lists
    ("words", "n", 0, "bad_list"),  # more listed rows than the list says
    ("index", "block", b"\x05" * 1000, "bad_list"),  # an averages record no index writes, never parsed at length
    ("docsize", "sz", b"\x05" * 1000, "bad_list"),
    ("index", "block", 10**8, "bad_list"),  # a number where the index keeps bytes: bytes(n) would build n of them
    ("index", "block", 2**62, "bad_list"),
    ("docsize", "sz", 2**62, "bad_list"),
    ("docsize", "sz", "x", "bad_list"),
    ("index10", "block", 2**62, "bad_list"),  # the structure record: a number, text, no segments, or longer than any index's
    ("index10", "block", "x", "bad_list"),
    ("index10", "block", b"\x00" * 40, "bad_list"),  # MATCH would find nothing and the part would drop out of the page
    ("index10", "block", b"\x00" * 4 + b"\x01\x01" + b"\x00" * (2 << 20), "bad_list"),  # a valid header, too long
    # 0 segments to FTS5 (it reads 31 bits), and more segments than FTS5 allows:
    ("index10", "block", b"\x00" * 4 + b"\x01" + _varint(2**31) + b"\x00\x00\x00", "bad_list"),
    ("index10", "block", b"\x00" * 4 + b"\x01" + _varint(2**32) + b"\x00\x00\x00", "bad_list"),
    ("index10", "block", b"\x00" * 4 + b"\x01" + _varint(2001) + b"\x00\x00\x00", "bad_list"),
    ("zerotok", "", False, "bad_list"),  # averages with no token over rows that hold the word
    ("zerotok", "", True, "bad_list"),  # ... and no segment either: the index pages and the rows' sizes still show words
    ("zerotok", "leaves", True, "bad_list"),  # ... and every size zeroed too: the index pages remain
    ("zerotok", "sizes", True, "bad_list"),  # ... and the index pages removed: the rows' sizes still show words
    ("zerotok", "nullsize", True, "bad_list"),  # ... index pages removed, sizes NULL: no size FTS5 writes
    ("zerotok", "longzero", True, "bad_list"),  # ... sizes zero but longer than any row's
    ("zerotok", "shortzero", True, "bad_list"),  # ... sizes zero but shorter than one count a column
])
def test_a_list_with_a_value_no_build_writes_is_not_trusted(tmp_path, monkeypatch, table, column, value, reason):
    """A damaged or forged value in a part's lists or index is refused (bad_list, or bad_value where a stored value cannot be
    used, or too_many_words past the page's budget): the search ranks as before, never a page and never a failed search."""
    real_freq = gr._freq

    def freq(title: int, body: int, weights):  # a guard that regressed fails here, never hangs the run
        assert title + body <= 10**6, "the score loop was handed a count no article has"
        return real_freq(title, body, weights)

    monkeypatch.setattr(gr, "_freq", freq)
    rng = random.Random(5)
    monkeypatch.setattr(fts_top, "DEPTH", 12)
    split, _whole = _library(tmp_path, monkeypatch, 3, rng, lists=(False, True, True))
    name = {"words": fts_top.WORDS, "top": fts_top.TOP, "changes": fts_top.CHANGES, "index": "article_fts_data",
            "docsize": "article_fts_docsize", "both": "", "nostats": "", "index10": "article_fts_data", "zerotok": ""}[table]
    for path in _part_paths(split):
        con = sqlite3.connect(path, isolation_level=None)
        try:
            if table == "zerotok":
                (avg,) = con.execute("SELECT block FROM article_fts_data WHERE id = 1").fetchone()
                rows, _i = gr._varint(bytes(avg), 0)
                con.execute("UPDATE article_fts_data SET block = ? WHERE id = 1", (_varint(rows) + b"\x00\x00",))
                if value:
                    con.execute("UPDATE article_fts_data SET block = ? WHERE id = 10", (b"\x00" * 40,))
                if column == "leaves":
                    con.execute("UPDATE article_fts_docsize SET sz = x'0000'")
                if column in ("sizes", "nullsize", "longzero", "shortzero"):
                    con.execute("DELETE FROM article_fts_data WHERE id NOT IN (1, 10)")
                if column == "nullsize":
                    con.execute("UPDATE article_fts_docsize SET sz = NULL")
                if column in ("longzero", "shortzero"):
                    con.execute("UPDATE article_fts_docsize SET sz = zeroblob(?)", (100 if column == "longzero" else 0,))
            elif table == "nostats":
                con.execute("DELETE FROM article_fts_data WHERE id = 1")
                con.execute("DELETE FROM article_fts_docsize")
                if value:
                    con.execute("UPDATE article_fts_data SET block = ? WHERE id = 10", (b"\x00" * 40,))
            elif table == "both":
                con.execute("UPDATE article_fts_docsize SET sz = ?", (_varint(value) + _varint(0),))
                con.execute(f"UPDATE {fts_top.TOP} SET len = ?, title_n = ?, body_n = 0", (value, value))  # noqa: S608  # nosec B608 # test constants
            elif table == "changes":
                con.execute(f"INSERT INTO {name}({column}) VALUES (?)", (value,))  # noqa: S608  # nosec B608 # test constants
            elif table in ("index", "index10"):
                con.execute(f"UPDATE {name} SET {column} = ? WHERE id = ?", (value, 10 if table == "index10" else 1))  # noqa: S608  # nosec B608 # test constants
            else:
                con.execute(f"UPDATE {name} SET {column} = ?", (value,))  # noqa: S608  # nosec B608 # test constants
        finally:
            con.close()
    monkeypatch.setenv("OO_DATA_DIR", str(split))
    sset = g._open(split)
    eng = app_sqlite_engine(split / "open_omniscience.db")
    try:
        with Session(eng) as s:
            out: list = []
            plan = fts_top.plan_of(s, fts.build_match("harbour", grammar=True))
            assert fts_top_parts.parts_page(s, sset, plan, 5, outcome=out) is None
            assert out and out[-1].reason == reason
    finally:
        eng.dispose()
        sset.close()


def test_a_page_over_parts_ends_no_transaction_of_the_callers(tmp_path, monkeypatch):
    """No rollback on the way (each read already sees the latest commit): a caller's transaction and pooled connection are
    left as they were."""
    from src.database.maintenance import statement_deadline

    m, split, sset = _app_split(tmp_path, monkeypatch, 67)
    from sqlalchemy.pool import QueuePool

    eng = app_sqlite_engine(split / "open_omniscience.db", poolclass=QueuePool)  # as the app's file engine pools
    try:
        with Session(eng) as s:
            for w in _WORDS:
                assert fts_top.build_term(s, w)
            s.commit()
            fts_top.STATS.clear()
            rollbacks: list = []
            real_rollback = s.rollback
            monkeypatch.setattr(s, "rollback", lambda: (rollbacks.append(1), real_rollback())[1])
            with statement_deadline(s, seconds=30):
                before = s.connection().connection.dbapi_connection
                _ask(m, s, "harbour")
                assert fts_top.STATS.get("parts_used", 0) == 1  # the page came from the lists
                _ask(m, s, "harbour rail")
                with Session(eng) as other:  # another request takes a connection: never the one this one's deadline is on
                    assert other.connection().connection.dbapi_connection is not before
                    assert s.connection().connection.dbapi_connection is before
                assert rollbacks == []  # a rollback would end the caller's transaction and hand its connection back
    finally:
        eng.dispose()
        sset.close()


def test_the_request_deadline_stops_a_part_read(tmp_path, monkeypatch):
    """A part's statement runs under the request's deadline (the watch armed on its borrowed connection): once it has passed,
    the search is stopped with the caller's typed error, never a fallback after the deadline."""
    from src.database import maintenance, segment_search

    m, split, sset = _app_split(tmp_path, monkeypatch, 73)
    eng = app_sqlite_engine(split / "open_omniscience.db")
    monkeypatch.setattr(segment_search, "PROGRESS_STEPS", 1)
    try:
        with Session(eng) as s:
            for w in _WORDS:
                assert fts_top.build_term(s, w)
            s.commit()
            fts_top.STATS.clear()
            # Only the parts' watch has passed (the session has no deadline): what stops is a part's statement.
            monkeypatch.setattr(maintenance, "other_connection_watch",
                                lambda _s, cancel=None: maintenance.OtherConnectionWatch(time.monotonic() - 1.0, None))
            with pytest.raises(maintenance.StatementTimeout):
                fts_top_parts.top_page_over_parts(s, sset, "harbour", 3, cap=3)
            assert fts_top.STATS.get("parts_error", 0) == 0
    finally:
        eng.dispose()
        sset.close()


def test_the_request_deadline_on_the_sessions_own_read_is_raised_not_a_fallback(tmp_path, monkeypatch):
    """The session's own handler stopping a main-file read (its deadline passed) is the caller's, as a part's is: never
    counted as a lists error and ranked again after the deadline."""
    from src.database import maintenance

    m, split, sset = _app_split(tmp_path, monkeypatch, 79)
    eng = app_sqlite_engine(split / "open_omniscience.db")

    def interrupted(*_a, **_k):
        time.sleep(0.05)
        raise sqlite3.OperationalError("interrupted")  # as the session's handler leaves it

    try:
        with Session(eng) as s:
            fts_top.STATS.clear()
            monkeypatch.setattr(fts_top_parts, "parts_page", interrupted)
            monkeypatch.setattr(fts_top_parts, "_capped_over_parts", lambda *_a, **_k: True)
            with pytest.raises(maintenance.StatementTimeout), maintenance.statement_deadline(s, seconds=0.01):
                fts_top_parts.top_page_over_parts(s, sset, "harbour", 3, cap=3)
            assert fts_top.STATS.get("parts_error", 0) == 0
    finally:
        eng.dispose()
        sset.close()


def test_a_stored_value_no_build_writes_is_refused_where_it_is_parsed():
    """The checks themselves, without a library: a count above the row's length or past any article's size, a negative
    count, text; a meta row with fewer tokens than matching rows, or text."""
    lr = fts_top_parts._listed_row
    assert lr(7, 2, 1, 50) == (7, 2, 1, 50)
    assert lr(7, 10**12, 0, 50) is None and lr(7, 30, 30, 50) is None  # more words than the row holds
    assert lr(7, 1, 0, fts_top_parts.MAX_ROW_TOKENS + 1) is None  # a size no article has
    assert lr(7, -1, 0, 50) is None and lr("x", 1, 0, 50) is None
    good = ("w", 1.0, 1.0, 10, 200, 5, 9, 0, 1.5, 12, 12)
    assert fts_top_parts._sane(good)
    assert not fts_top_parts._sane(good[:4] + (4,) + good[5:])  # 4 tokens, 5 matching rows
    assert not fts_top_parts._sane(good[:3] + ("x",) + good[4:])
    assert not fts_top_parts._sane(good[:8] + (float("inf"),) + good[9:])


def test_two_lists_giving_one_row_two_lengths_are_refused(tmp_path, monkeypatch):
    """A row on two words' lists has one length: a forged row on one list, whose length the other list's row would put back
    before the check, is refused, never scored with its count."""
    rng = random.Random(83)
    monkeypatch.setattr(fts_top, "DEPTH", 40)
    split, _whole = _library(tmp_path, monkeypatch, 3, rng, lists=(False, True, True))
    for path in _part_paths(split):
        con = sqlite3.connect(path, isolation_level=None)
        try:
            both = con.execute(f"SELECT article_id FROM {fts_top.TOP} WHERE term IN ('harbour', 'rail')"  # noqa: S608  # nosec B608 # a module constant
                               " GROUP BY article_id HAVING count(*) = 2").fetchall()
            assert both  # rows on both lists, so the forged length meets the other list's
            for (aid,) in both:
                con.execute(f"UPDATE {fts_top.TOP} SET title_n = 10000000, body_n = 0, len = 10000000"  # noqa: S608  # nosec B608 # a module constant
                            " WHERE term = 'harbour' AND article_id = ?", (aid,))
        finally:
            con.close()
    monkeypatch.setenv("OO_DATA_DIR", str(split))
    sset = g._open(split)
    eng = app_sqlite_engine(split / "open_omniscience.db")
    try:
        with Session(eng) as s:
            out: list = []
            plan = fts_top.plan_of(s, fts.build_match("harbour rail", grammar=True))
            assert fts_top_parts.parts_page(s, sset, plan, 5, outcome=out) is None
            assert out and out[-1].reason == "bad_list"
    finally:
        eng.dispose()
        sset.close()


def test_a_lost_connection_rolls_the_session_back_and_the_search_goes_on(tmp_path, monkeypatch):
    """Only a lost connection needs the session's transaction ended: then it is, and the session stays usable."""
    from sqlalchemy.exc import OperationalError

    m, split, sset = _app_split(tmp_path, monkeypatch, 89)
    eng = app_sqlite_engine(split / "open_omniscience.db")

    def lost(*_a, **_k):
        raise OperationalError("SELECT 1", {}, sqlite3.OperationalError("lost"), connection_invalidated=True)

    try:
        with Session(eng) as s:
            rollbacks: list = []
            real_rollback = s.rollback
            monkeypatch.setattr(s, "rollback", lambda: (rollbacks.append(1), real_rollback())[1])
            monkeypatch.setattr(fts_top_parts, "parts_page", lost)
            monkeypatch.setattr(fts_top_parts, "_capped_over_parts", lambda *_a, **_k: True)
            assert fts_top_parts.top_page_over_parts(s, sset, "harbour", 3, cap=3) is None
            assert rollbacks == [1]
            assert s.execute(text("SELECT 1")).scalar() == 1
    finally:
        eng.dispose()
        sset.close()


def test_a_count_derived_from_a_score_above_its_row_is_never_scored(tmp_path, monkeypatch):
    """Counts a file without lists derives from its scores (or reads again) are held to the row's length: a count above it is
    no row's, so it is read again and then refused, never charged to the page's budget as if real."""
    rng = random.Random(97)
    monkeypatch.setattr(fts_top, "DEPTH", 12)
    split, _whole = _library(tmp_path, monkeypatch, 3, rng, lists=(False, True, True))
    real_count, real_freq = gr._count_from, gr._freq

    def freq(title: int, body: int, weights):  # a regressed guard fails here, never hangs the run
        assert title + body <= 10**6, "the score loop was handed a count no article has"
        return real_freq(title, body, weights)

    monkeypatch.setattr(gr, "_freq", freq)
    monkeypatch.setattr(gr, "_count_from", lambda score, idf_value, doc_len, avgdl:
                        10**9 if real_count(score, idf_value, doc_len, avgdl) else 0)
    monkeypatch.setenv("OO_DATA_DIR", str(split))
    sset = g._open(split)
    eng = app_sqlite_engine(split / "open_omniscience.db")
    try:
        with Session(eng) as s:
            out: list = []
            plan = fts_top.plan_of(s, fts.build_match("harbour", grammar=True))
            assert fts_top_parts.parts_page(s, sset, plan, 5, outcome=out) is None
            assert out and out[-1].reason == "bad_list"
    finally:
        eng.dispose()
        sset.close()


def test_an_honest_page_stays_far_below_the_page_budget(tmp_path, monkeypatch):
    """The budget refuses only what no article holds: a page over honest lists spends a small part of it."""
    rng = random.Random(101)
    monkeypatch.setattr(fts_top, "DEPTH", 40)
    split, _whole = _library(tmp_path, monkeypatch, 3, rng, lists=(True, True, True))
    monkeypatch.setenv("OO_DATA_DIR", str(split))
    sset = g._open(split)
    eng = app_sqlite_engine(split / "open_omniscience.db")
    try:
        with Session(eng) as s:
            out: list = []
            plan = fts_top.plan_of(s, fts.build_match("harbour rail", grammar=True))
            assert fts_top_parts.parts_page(s, sset, plan, 10, outcome=out) is not None
            assert out[-1].reason == "used"
            assert 0 < fts_top_parts._SPENT.n < fts_top_parts.PAGE_WORDS // 1000  # on this library
    finally:
        eng.dispose()
        sset.close()


def test_a_row_the_query_still_matches_without_a_size_is_never_left_out(tmp_path, monkeypatch):
    """A row whose size record is gone while the index still matches it (a damaged part) refuses the page: only a row the
    index no longer matches may be left out."""
    rng = random.Random(3)
    monkeypatch.setattr(fts_top, "DEPTH", 12)
    split, _whole = _library(tmp_path, monkeypatch, 3, rng, lists=(False, True, True))
    for path in _part_paths(split):
        con = sqlite3.connect(path, isolation_level=None)
        try:
            (victim,) = con.execute(f"SELECT min(article_id) FROM {fts_top.TOP} WHERE term = 'harbour'").fetchone()  # noqa: S608  # nosec B608 # a module constant
            con.execute(f"INSERT INTO {fts_top.CHANGES}(article_id) VALUES (?)", (victim,))  # noqa: S608  # nosec B608 # a module constant
            con.execute("DELETE FROM article_fts_docsize WHERE id = ?", (victim,))
        finally:
            con.close()
    monkeypatch.setenv("OO_DATA_DIR", str(split))
    sset = g._open(split)
    eng = app_sqlite_engine(split / "open_omniscience.db")
    try:
        with Session(eng) as s:
            for k in (1, 3, 5):
                out: list = []
                plan = fts_top.plan_of(s, fts.build_match("harbour", grammar=True))
                assert fts_top_parts.parts_page(s, sset, plan, k, outcome=out) is None
                assert out[-1].reason == "bad_list"
    finally:
        eng.dispose()
        sset.close()


def test_the_blob_limits_fit_the_index_columns(tmp_path):
    """The size and averages limits are a varint (9 bytes at most) a column of article_fts, and one more for the row count:
    a column added to the index must move them."""
    from src.database import fts as fts_mod

    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, content TEXT)")
        con.execute(fts_mod._article_fts_ddl())
        ncols = sum(1 for r in con.execute("PRAGMA table_info(article_fts)"))
    finally:
        con.close()
    assert 9 * ncols == fts_top_parts._MAX_SIZE_BLOB
    assert 9 * (ncols + 1) == fts_top_parts._MAX_AVERAGES_BLOB


def test_an_honest_part_whose_rows_hold_no_token_is_not_refused():
    """FTS5 writes rows but no segment for rows that hold no token: nothing can match them, and such a file is no damage. The
    file is read through the page's own preparation, never refused."""
    from src.database import fts as fts_mod

    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, content TEXT, quarantined INTEGER DEFAULT 0)")
        con.execute(fts_mod._article_fts_ddl())
        con.executemany("INSERT INTO article_fts(rowid, title, content) VALUES (?, '', '')", [(1,), (2,)])
        con.commit()
        totals = gr.file_totals(con)
        assert totals is not None and totals.rows == 2 and totals.tokens == 0
        assert fts_top_parts._segments(con) == 0
        match = fts.build_match("harbour", grammar=True)
        tree, phrases = gr.phrases_of(match)
        plan = fts_top.Plan(match, tree, list(phrases), {p.index: "harbour" for p in phrases}, {})
        f = fts_top_parts._prepare(1, con, "", [], plan, 5, fts._bm25_weights(), gr._tokenizer_of(con))
        assert f is not None and not any(f.hits.values())  # its rows count in the statistics; nothing of it matches
    finally:
        con.close()


def test_the_structure_record_is_read_as_fts5_reads_it():
    """Segment counts in 31 bits, as FTS5's 32-bit varint read keeps them, and none past FTS5's most segments."""
    def seg(levels: int, segments: int) -> int:
        con = sqlite3.connect(":memory:")
        try:
            con.execute("CREATE TABLE article_fts_data (id INTEGER PRIMARY KEY, block BLOB)")
            con.execute("INSERT INTO article_fts_data VALUES (10, ?)", (b"\x00" * 4 + _varint(levels) + _varint(segments),))
            return fts_top_parts._segments(con)
        finally:
            con.close()

    assert seg(1, 3) == 3
    assert seg(1, 2**31 + 1) == 1  # FTS5 reads 1
    assert seg(1, 2001) == 0 and seg(2001, 1) == 0  # past FTS5_MAX_SEGMENT: no index's
    assert seg(1, 2000) == 2000 and seg(2000, 1) == 1  # at it: still an index's


@pytest.mark.parametrize("secure", [0, 1])
def test_a_part_whose_rows_were_all_deleted_is_left_out_not_refused(tmp_path, monkeypatch, secure):
    """Deleting every row of a part (a source delete covering all of it) leaves no statistics but its segments listed: the
    index says no row matches, so the part is left out of the page, which is still the one-file page."""
    rng = random.Random(7)
    monkeypatch.setattr(fts_top, "DEPTH", 40)
    split, whole = _library(tmp_path, monkeypatch, 3, rng, lists=(True, True, True))
    part = _part_paths(split)[0]
    con = sqlite3.connect(part, isolation_level=None)
    fts_norm.register(con)
    con.execute("PRAGMA trusted_schema = ON")
    try:
        con.execute("INSERT INTO article_fts(article_fts, rank) VALUES ('secure-delete', ?)", (secure,))
        con.execute("BEGIN")
        con.execute("DELETE FROM keyword_mentions")
        con.execute("DELETE FROM articles")
        con.execute("COMMIT")
        assert gr.file_totals(con) is None
        assert fts_top_parts._segments(con) >= 1  # what this pins: the deletes' segments stay listed
        assert con.execute("SELECT 1 FROM article_fts_data WHERE id NOT IN (1, 10) LIMIT 1").fetchone() is not None
    finally:
        con.close()
    _mirror(split, whole, [])
    monkeypatch.setenv("OO_DATA_DIR", str(split))
    sset = g._open(split)
    eng = app_sqlite_engine(split / "open_omniscience.db")
    try:
        with Session(eng) as s:
            for words in ("harbour", "rail"):
                out: list = []
                match = fts.build_match(words, grammar=True)
                got = fts_top_parts.parts_page(s, sset, fts_top.plan_of(s, match), 5, outcome=out)
                assert out[-1].reason == "used"
                assert got is not None and _right(list(got[0]), _whole_scores(whole, match), 5)
    finally:
        eng.dispose()
        sset.close()


def test_listed_rows_with_no_size_the_change_log_does_not_name_are_refused_before_any_match(tmp_path, monkeypatch):
    """No write leaves a listed row without its article (a delete takes its list rows and logs it): rows forged into a list
    are refused before a MATCH seeks each of them through every segment."""
    rng = random.Random(5)
    monkeypatch.setattr(fts_top, "DEPTH", 40)
    split, _whole = _library(tmp_path, monkeypatch, 3, rng, lists=(True, True, True))
    part = _part_paths(split)[0]
    con = sqlite3.connect(part, isolation_level=None)
    try:
        (term,) = con.execute(f"SELECT term FROM {fts_top.WORDS} WHERE term LIKE '%harbour%' LIMIT 1").fetchone()  # noqa: S608  # nosec B608 # test constants
        con.execute(f"INSERT INTO {fts_top.TOP}(term, article_id, title_n, body_n, len) VALUES (?, 1, 0, 1, 5)", (term,))  # noqa: S608  # nosec B608 # test constants
        con.execute(f"UPDATE {fts_top.WORDS} SET n = n + 1 WHERE term = ?", (term,))  # noqa: S608  # nosec B608 # test constants
    finally:
        con.close()
    monkeypatch.setenv("OO_DATA_DIR", str(split))
    sset = g._open(split)
    eng = app_sqlite_engine(split / "open_omniscience.db")
    seen: list = []
    real = fts_top_parts._gone
    monkeypatch.setattr(fts_top_parts, "_gone", lambda f, plan, ids: (seen.append(set(ids)), real(f, plan, ids))[1])
    try:
        with Session(eng) as s:
            out: list = []
            plan = fts_top.plan_of(s, fts.build_match("harbour", grammar=True))
            assert fts_top_parts.parts_page(s, sset, plan, 5, outcome=out) is None
            assert out[-1].reason == "bad_list"
            assert 1 not in set().union(*seen)  # never handed to a MATCH
    finally:
        eng.dispose()
        sset.close()


def test_a_part_with_articles_and_no_statistics_is_refused_even_where_the_query_finds_nothing():
    """Statistics and sizes gone while the part still holds articles: the part's rows count in the library's statistics,
    so it is refused, not left out, even for a query none of its rows match."""
    from src.database import fts as fts_mod

    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, content TEXT, quarantined INTEGER DEFAULT 0)")
        con.execute(fts_mod._article_fts_ddl())
        for i in (1, 2, 3):
            con.execute("INSERT INTO articles(id, title, content) VALUES (?, 'rail', 'rail crane pilot')", (i,))
            con.execute("INSERT INTO article_fts(rowid, title, content) VALUES (?, 'rail', 'rail crane pilot')", (i,))
        con.commit()
        con.execute("DELETE FROM article_fts_data WHERE id = 1")
        con.execute("DELETE FROM article_fts_docsize")
        con.commit()
        assert gr.file_totals(con) is None
        match = fts.build_match("harbour", grammar=True)
        tree, phrases = gr.phrases_of(match)
        plan = fts_top.Plan(match, tree, list(phrases), {p.index: "harbour" for p in phrases}, {})
        with pytest.raises(fts_top_parts._No) as no:
            fts_top_parts._prepare(1, con, "", [], plan, 5, fts._bm25_weights(), gr._tokenizer_of(con))
        assert no.value.reason == "bad_list"
    finally:
        con.close()


def test_a_listed_article_deleted_while_the_page_reads_moves_it(tmp_path, monkeypatch):
    """A delete between the list read and the size read (its list rows and log entries go with it) is a moved index, read
    again, never counted as a damaged list."""
    rng = random.Random(9)
    monkeypatch.setattr(fts_top, "DEPTH", 40)
    split, _whole = _library(tmp_path, monkeypatch, 3, rng, lists=(True, True, True))
    part = _part_paths(split)[0]
    monkeypatch.setenv("OO_DATA_DIR", str(split))
    sset = g._open(split)
    eng = app_sqlite_engine(split / "open_omniscience.db")
    real = fts_top_parts._lengths
    done: list = []

    def lengths(f, ids):
        if f.label == 1 and ids and not done:
            con = sqlite3.connect(part, isolation_level=None)
            fts_norm.register(con)
            con.execute("PRAGMA trusted_schema = ON")
            try:
                con.execute("BEGIN")
                con.execute("DELETE FROM keyword_mentions WHERE article_id = ?", (ids[0],))
                con.execute("DELETE FROM articles WHERE id = ?", (ids[0],))
                con.execute("COMMIT")
            finally:
                con.close()
            done.append(ids[0])
        return real(f, ids)

    monkeypatch.setattr(fts_top_parts, "_lengths", lengths)
    try:
        with Session(eng) as s:
            out: list = []
            plan = fts_top.plan_of(s, fts.build_match("harbour", grammar=True))
            assert fts_top_parts.parts_page(s, sset, plan, 5, outcome=out) is None
            assert done and out[-1].reason == "moved"
    finally:
        eng.dispose()
        sset.close()


def test_rows_left_without_a_size_are_looked_for_in_one_read_of_each_phrase():
    """The phrase's matches read once and the ids looked up in them (never a seek per id, which a forged file makes cost
    ids times segments or ids times a word's list); a phrase that matched nothing here is not read again."""
    from types import SimpleNamespace

    from src.database import fts as fts_mod

    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, content TEXT)")
        con.execute(fts_mod._article_fts_ddl())
        for i, body in ((5, "harbour"), (6, "crane")):
            con.execute("INSERT INTO articles(id, title, content) VALUES (?, 'rail', ?)", (i, body))
            con.execute("INSERT INTO article_fts(rowid, title, content) VALUES (?, 'rail', ?)", (i, body))
        plan = [str(row[-1]) for row in con.execute("EXPLAIN QUERY PLAN " + fts_top_parts._GONE, {"q": "harbour", "ids": "[5]"})]
        fts_row = plan[0]
        assert "article_fts" in fts_row  # the matches are the outer loop, never a list built of them
        assert "=" not in fts_row.split("INDEX", 1)[-1]  # no rowid handed to FTS5: its matches streamed once, no seek per id
        assert any("LIST SUBQUERY" in r for r in plan)  # the ids, a list looked up per match
        for ids, found in (("[5, 99]", True), ("[6]", False), ("[99]", False)):  # 6 exists, the phrase does not match it
            assert (con.execute(fts_top_parts._GONE, {"q": "harbour", "ids": ids}).fetchone() is not None) is found

        sent: list = []

        class Reads:
            def execute(self, sql, args):
                assert sql is fts_top_parts._GONE
                sent.append(args["q"])
                return con.execute(sql, args)

        phrases = [SimpleNamespace(index=0, match="harbour"), SimpleNamespace(index=1, match="pilot"),
                   SimpleNamespace(index=2, match="harbour")]
        f = SimpleNamespace(reads=Reads(), hits={0: 1, 1: 0, 2: 1})
        fts_top_parts._gone(f, SimpleNamespace(phrases=phrases), {6, 99})  # gone rows: left out
        assert sent == ["harbour"]  # read once though repeated; the phrase with no match here is never read
        with pytest.raises(fts_top_parts._No):
            fts_top_parts._gone(f, SimpleNamespace(phrases=phrases), {5})  # a row the phrase still matches
    finally:
        con.close()


def test_a_main_file_whose_index_is_not_built_is_named_unindexed_not_damaged():
    """The main file holding articles with no index statistics (its index not built yet, or a rebuild interrupted that the
    next start heals) falls back under its own reason, never counted as a damaged list."""
    from src.database import fts as fts_mod

    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, content TEXT, quarantined INTEGER DEFAULT 0)")
        con.execute(fts_mod._article_fts_ddl())
        con.execute("INSERT INTO articles(id, title, content) VALUES (1, 'rail', 'harbour')")
        con.commit()
        match = fts.build_match("harbour", grammar=True)
        tree, phrases = gr.phrases_of(match)
        plan = fts_top.Plan(match, tree, list(phrases), {p.index: "harbour" for p in phrases}, {})
        for label, reason in ((0, "unindexed"), (1, "bad_list")):
            with pytest.raises(fts_top_parts._No) as no:
                fts_top_parts._prepare(label, con, "", [], plan, 5, fts._bm25_weights(), gr._tokenizer_of(con))
            assert no.value.reason == reason
    finally:
        con.close()


def test_a_phrase_repeated_in_the_query_is_counted_once():
    """The same MATCH gives the same count: a query repeating one word sixteen times reads its matches once."""
    from src.database import fts as fts_mod

    con = sqlite3.connect(":memory:")
    counts: list = []

    class Reads:
        def execute(self, sql, args=()):
            if sql.startswith("SELECT count(*) FROM (SELECT rowid FROM article_fts"):
                counts.append(args["q"])
            return con.execute(sql, args)

    try:
        con.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, content TEXT, quarantined INTEGER DEFAULT 0)")
        con.execute(fts_mod._article_fts_ddl())
        con.execute("INSERT INTO articles(id, title, content) VALUES (1, 'rail', 'harbour')")
        con.execute("INSERT INTO article_fts(rowid, title, content) VALUES (1, 'rail', 'harbour')")
        con.commit()
        match = fts.build_match("harbour harbour harbour", grammar=True)
        tree, phrases = gr.phrases_of(match)
        assert len(phrases) == 3
        plan = fts_top.Plan(match, tree, list(phrases), {p.index: "harbour" for p in phrases}, {})
        f = fts_top_parts._prepare(1, Reads(), "", [], plan, 5, fts._bm25_weights(), gr._tokenizer_of(con))
        assert f is not None and set(f.hits.values()) == {1} and len(f.hits) == 3
        assert len(counts) == 1
    finally:
        con.close()
