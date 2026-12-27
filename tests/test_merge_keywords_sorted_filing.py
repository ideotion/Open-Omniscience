"""The keyword step files each window in term order: the same library as before, with the disk read and written in order.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

FIELD (2026-12-27, a 1.8M-article restore onto an external hard disk): this one insert ran 41 h at 9 % of one core. Each
incoming word was looked up and filed at a random place of the term indexes, and each word already present cost one more
random read of the table for its language. Pinned here: the step gives the rows, the counts and the id map that the
statement it replaces gave (kept below as ``_filed_as_before``), over a corpus built to hit every edge, on each path; and
SQLite's own plan for the statements the step runs reads in order.
"""

from __future__ import annotations

import random
import re
import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("sqlalchemy")

from sqlalchemy.orm import sessionmaker  # noqa: E402

import src.backup.merge as merge_mod  # noqa: E402
import src.database.connect as connect_mod  # noqa: E402
from src.backup.merge import merge_corpus  # noqa: E402
from src.database.models import Article, Base, Keyword, KeywordCategory, KeywordTag, Source  # noqa: E402
from tests._app_engine import app_sqlite_engine  # noqa: E402

_KEY = "correct horse battery staple"
_META = {
    "artifact_kind": "oo-backup-2", "origin_fingerprint": "test", "app_version": "0.7.1",
    "alembic_rev": "head", "manifest": None,
}
_LANGS = [None, "en", "fr", "EN", ""]


def _filed_as_before(con, batch_id, results) -> None:  # noqa: ANN001
    """The step as it was up to 0.7.1: windows in id order, the language read off the table, the map in one statement."""
    r = merge_mod.DomainResult()
    same = "m.normalized_term = i.normalized_term AND COALESCE(m.language,'en') = COALESCE(i.language,'en')"
    pre_max = con.execute("SELECT COALESCE(MAX(id), 0) FROM main.keywords").fetchone()[0]
    merge_mod._materialise_rep(
        con, "rep_keywords",
        "SELECT MIN(id) FROM inc.keywords NOT INDEXED GROUP BY normalized_term, COALESCE(language,'en')",
    )
    cols = "is_ngram, ngram_size, is_entity, entity_type, relevance_score, extractor, created_at, updated_at"
    r.new = merge_mod._insert_tracked(
        con, batch_id, "keywords",
        f"INSERT INTO main.keywords (term, normalized_term, language, frequency, category_id, {cols})"
        " SELECT i.term, i.normalized_term, i.language, i.frequency, mc.new, i."
        + cols.replace(", ", ", i.")
        + " FROM inc.keywords i LEFT JOIN temp.map_kwcat mc ON mc.old = i.category_id"
        f" JOIN {merge_mod._rep_schema(con)}.rep_keywords rep ON rep.rep_id = i.id"
        f" WHERE NOT EXISTS (SELECT 1 FROM keywords m WHERE {same})" + merge_mod._WINDOW_MARK,
        src="keywords",
    )
    merge_mod._build_map(
        con, "map_keywords", f"SELECT i.id, (SELECT MIN(m.id) FROM keywords m WHERE {same}) FROM inc.keywords i"
    )
    r.duplicate = con.execute("SELECT COUNT(*) FROM temp.map_keywords WHERE new <= ?", (pre_max,)).fetchone()[0]
    results["keywords"] = r


def _corpus(path: Path, *, seed: int, n: int, first: int) -> None:
    rnd = random.Random(seed)
    engine = app_sqlite_engine(path, future=True)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, future=True)() as s:
        src = Source(name="Wire", domain="wire.example")
        cats = [KeywordCategory(name=x) for x in rnd.sample(["people", "places", "things"], 3)]
        s.add_all([src, *cats])
        s.flush()
        art = Article(url=f"https://wire.example/{first}", canonical_url=f"https://wire.example/{first}",
                      source_id=src.id, title="t", content="body", hash=f"h{first:08d}", language="en")
        s.add(art)
        for i in range(n):
            # 140 words over 5 languages: many matches, doubles on both sides, case and accents apart in `term` only
            term = rnd.choice(["Été", "oslo", "Zürich", "北京", "alpha beta", "x"]) + str(rnd.randrange(24) or "")
            term = rnd.choice([term, term.upper(), term.title()])
            k = Keyword(term=term, normalized_term=term.lower(), language=rnd.choice(_LANGS), frequency=first + i,
                        category_id=rnd.choice([None, *[c.id for c in cats]]), relevance_score=i / 7,
                        extractor=rnd.choice([None, "baseline"]), entity_type=rnd.choice([None, "place"]))
            s.add(k)
            s.flush()
            s.add(KeywordTag(keyword_id=k.id, axis="topic", tag=f"t{first + i}"))
        s.commit()
    engine.dispose()
    con = sqlite3.connect(path)
    con.execute("DELETE FROM keyword_tags WHERE keyword_id % 17 = 3")
    con.execute("DELETE FROM keywords WHERE id % 17 = 3")  # gaps in the ids
    con.commit()
    con.close()


#: every column but the id, which is the library's own running number
_ROWS = (
    "SELECT k.term, k.normalized_term, k.language, k.frequency, c.name, k.is_ngram, k.ngram_size, k.is_entity,"
    " k.entity_type, k.relevance_score, k.extractor, k.created_at, k.updated_at, k.mention_count, k.article_count"
)


def _library(path: Path) -> dict:
    con = connect_mod.connect(path)
    try:
        q = {
            "keywords": _ROWS + " FROM keywords k LEFT JOIN keyword_categories c ON c.id = k.category_id",
            "tags": _ROWS + ", t.tag FROM keyword_tags t JOIN keywords k ON k.id = t.keyword_id"
                    " LEFT JOIN keyword_categories c ON c.id = k.category_id",
            "provenance": _ROWS + ", r.batch_id FROM merged_rows r JOIN keywords k ON k.id = r.row_id"
                          " LEFT JOIN keyword_categories c ON c.id = k.category_id WHERE r.table_name = 'keywords'",
            # which ids are used is the same too: only who carries which of them moved, inside one window
            "ids": "SELECT id FROM keywords",
        }
        out = {name: sorted(map(repr, map(tuple, con.execute(sql).fetchall()))) for name, sql in q.items()}
        # the rows of ONE word keep their order by id: the indexer takes the lowest that accepts a language
        by_word: dict = {}
        for word, *row in con.execute("SELECT normalized_term, language, frequency FROM keywords ORDER BY id"):
            by_word.setdefault(word, []).append(tuple(row))
        out["order inside a word"] = by_word
        out["check"] = con.execute("PRAGMA integrity_check").fetchall()
        return out
    finally:
        con.close()


@pytest.fixture
def pair(tmp_path):
    before = connect_mod.get_passphrase()
    connect_mod.set_passphrase(_KEY)
    _corpus(tmp_path / "lib-plain.db", seed=1, n=300, first=0)
    _corpus(tmp_path / "staged.db", seed=2, n=700, first=1000)
    try:
        yield tmp_path
    finally:
        connect_mod.set_passphrase(before)


@pytest.mark.parametrize("window", [None, 40])
@pytest.mark.parametrize("path", ["plain", "encrypted, groupings in memory", "encrypted, groupings in the scratch file"])
@pytest.mark.parametrize("language_index", [True, False])
def test_the_library_is_the_one_the_old_order_gave(pair, monkeypatch, path, window, language_index) -> None:
    if path != "plain":
        pytest.importorskip("sqlcipher3")
    got = {}
    for how in ("before", "now"):
        with monkeypatch.context() as mp:
            work = pair / f"{how}.db"
            if path == "plain":
                work.write_bytes((pair / "lib-plain.db").read_bytes())
            else:
                connect_mod.reencrypt_plain_to(pair / "lib-plain.db", work, _KEY)
                mp.setattr(merge_mod, "check_memory_for_encrypted_merge",
                           lambda **kw: "scratch" if "scratch" in path else "memory")
            if not language_index:
                con = connect_mod.connect(work)
                con.execute("DROP INDEX idx_keyword_language")
                con.commit()
                con.close()
            if window:
                mp.setattr(merge_mod, "_MERGE_WINDOW_MIN_IDS", 1)
                mp.setattr(merge_mod, "_MERGE_WINDOW_MAX_IDS", window)
            maps: dict = {}
            step = _filed_as_before if how == "before" else merge_mod._merge_keywords

            def spy(con, batch_id, results, step=step, maps=maps):  # noqa: ANN001, ANN202
                step(con, batch_id, results)
                maps["rows"] = sorted(map(tuple, con.execute(
                    "SELECT p.old, k.normalized_term, COALESCE(k.language,'en'), k.frequency"
                    " FROM temp.map_keywords p JOIN main.keywords k ON k.id = p.new").fetchall()))

            mp.setattr(merge_mod, "_merge_keywords", spy)
            counts, _ = merge_corpus(pair / "staged.db", work, _META)
            got[how] = (counts["keywords"], maps["rows"], _library(work))
    assert got["now"] == got["before"]
    counts, mapped, library = got["now"]
    assert counts["new"] > 100 and counts["duplicate"] > 100, "the corpora overlap, and not wholly"
    assert len(mapped) == len(sqlite3.connect(pair / "staged.db").execute("SELECT id FROM keywords").fetchall())
    assert [tuple(r) for r in library["check"]] == [("ok",)]


def _plans(tmp_path: Path, *, drop: str = "") -> dict[str, str]:
    """SQLite's plan for each statement the step runs over ``inc.keywords`` and ``main.keywords``."""
    con = sqlite3.connect(tmp_path / "lib-plain.db")
    con.isolation_level = None
    con.execute("ATTACH DATABASE ? AS inc", (str(tmp_path / "staged.db"),))
    con.execute("CREATE TEMP TABLE map_kwcat (old INTEGER PRIMARY KEY, new INTEGER)")
    if drop:
        con.execute(drop)
    seen: list[str] = []
    con.execute("BEGIN IMMEDIATE")
    con.set_trace_callback(seen.append)
    merge_mod._merge_keywords(con, 1, {})
    con.set_trace_callback(None)
    out = {}
    for name, start in (("insert", "INSERT INTO main.keywords"), ("map", 'INSERT INTO temp."map_keywords"')):
        sql = next(s for s in seen if s.startswith(start))
        out[name] = " | ".join(str(r[3]) for r in con.execute("EXPLAIN QUERY PLAN " + sql))
    con.close()
    return out


def test_the_rows_are_sorted_before_the_library_is_searched(pair) -> None:
    for name, plan in _plans(pair).items():
        sort, probe = plan.find("USE TEMP B-TREE FOR ORDER BY"), plan.find("idx_keyword_normalized_term")
        assert 0 <= sort < probe, f"{name}: sorted first, then looked up: {plan}"
        # the words already there are recognised in the indexes alone: no read of the table per word
        assert re.search(r"SEARCH m USING COVERING INDEX idx_keyword_normalized_term", plan), plan
        assert plan.count("USING COVERING INDEX idx_keyword_language (language=? AND rowid=?)") == 2, plan


def test_without_the_language_index_the_step_reads_the_table_and_does_not_fail(pair) -> None:
    for plan in _plans(pair, drop="DROP INDEX main.idx_keyword_language").values():
        assert "idx_keyword_language" not in plan and "SEARCH m USING INDEX idx_keyword_normalized_term" in plan, plan


def test_the_two_ways_to_read_the_language_agree_on_every_kind_of_value() -> None:
    con = sqlite3.connect(":memory:")
    con.execute("ATTACH ':memory:' AS inc")
    con.execute("CREATE TABLE main.keywords (id INTEGER PRIMARY KEY, normalized_term TEXT, language VARCHAR(10))")
    con.execute("CREATE TABLE inc.keywords (id INTEGER PRIMARY KEY, normalized_term TEXT, language)")  # a backup's own column type
    values = [None, "en", "EN", "", "5", 5, 5.0, b"en", "fr", "fr "]
    con.executemany("INSERT INTO main.keywords (normalized_term, language) VALUES ('w', ?)", [(v,) for v in values])
    con.executemany("INSERT INTO inc.keywords (normalized_term, language) VALUES ('w', ?)", [(v,) for v in values])
    con.execute("CREATE INDEX main.idx_keyword_normalized_term ON keywords(normalized_term)")

    def answers() -> tuple[str, list]:
        match = merge_mod._keyword_match_sql(con)
        return match, con.execute(f"SELECT i.id, (SELECT group_concat(m.id) {match}) FROM inc.keywords i ORDER BY i.id").fetchall()

    by_table, expected = answers()
    con.execute("CREATE INDEX main.idx_keyword_language ON keywords(language)")
    by_index, got = answers()
    assert "idx_keyword_language" in by_index and "idx_keyword_language" not in by_table
    assert [(i, sorted((x or "").split(","))) for i, x in got] == [(i, sorted((x or "").split(","))) for i, x in expected]
