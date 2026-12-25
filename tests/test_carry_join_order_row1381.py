"""Row 1381: a carried import reads each article's own mentions, never every keyword of its language.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE FINDING (audit A7, 2026-12-24): the carry joins the plan to the incoming mentions and those to ``temp.carry_kw``.
The first pair was pinned with ``CROSS JOIN``, the second was a plain ``JOIN``, so with planner statistics in the
incoming file SQLite put the keyword map BETWEEN them: for each article it walked every incoming keyword of the
article's language and probed the mentions by (keyword, article). The rows were right and the cost was articles x
keywords. Every real backup carries those statistics (a library runs ``ANALYZE`` when it opens, and a backup is a copy
of it); a fixture written by direct inserts does not, which is why no test saw it. So these tests give the incoming file
the statistics of a 3,000-article backup and read the plan of the statements the merge REALLY runs.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
from pathlib import Path

import pytest

import src.database.connect as connect_mod
from src.backup import part_import, staged_key
from src.backup.merge import merge_corpus
from src.database.country_form import writing_in
from tests.test_derived_carry import (
    _ARTICLES,
    _BATCH_META,
    _backup,
    _restore,
    _schema,
    _snapshot,
    _writer,
)

_KEY = "a synthetic passphrase for row 1381"

#: ``sqlite_stat1`` of a synthetic 3,000-article backup (2026-12-24): every index of the five tables
#: these joins read, taken together (figures that disagree with each other would describe no real file).
_STATS = [
    ("article_entities", "ix_ae_article_name_class", "5138 3 1 1"),
    ("article_entities", "ix_ae_class_name", "5138 2569 108"),
    ("article_mentioned_dates", "ix_amd_article_id", "3671 2"),
    ("article_mentioned_dates", "ix_amd_mentioned_on", "3671 11"),
    ("article_mentioned_dates", "ix_amd_status", "3671 3671"),
    ("article_mentioned_dates", "sqlite_autoindex_article_mentioned_dates_1", "3671 2 1 1"),
    ("article_mentioned_places", "ix_amp_article_place", "11652 4 1"),
    ("article_mentioned_places", "ix_amp_country", "11652 402"),
    ("articles", "idx_article_author", "3000 3000"),
    ("articles", "idx_article_canonical_url", "3000 1"),
    ("articles", "idx_article_country", "3000 231"),
    ("articles", "idx_article_country_language", "3000 231 231"),
    ("articles", "idx_article_created_at", "3000 1"),
    ("articles", "idx_article_created_lang", "3000 1 1 1"),
    ("articles", "idx_article_feed_scan", "3000 3000 75 1"),
    ("articles", "idx_article_hash", "3000 1"),
    ("articles", "idx_article_keyword_indexed_at", "3000 1"),
    ("articles", "idx_article_language", "3000 375"),
    ("articles", "idx_article_language_published", "3000 375 1"),
    ("articles", "idx_article_language_region", "3000 375 375"),
    ("articles", "idx_article_published_at", "3000 1"),
    ("articles", "idx_article_quarantined", "3000 3000"),
    ("articles", "idx_article_region", "3000 3000"),
    ("articles", "idx_article_sentiment", "3000 9"),
    ("articles", "idx_article_source_id", "3000 75"),
    ("articles", "idx_article_source_published", "3000 75 1"),
    ("articles", "idx_article_source_sentiment", "3000 75 4"),
    ("articles", "idx_article_title_nocase", "3000 1"),
    ("articles", "idx_article_top_keyword", "3000 334 11"),
    ("articles", "idx_article_word_count", "3000 131"),
    ("articles", "sqlite_autoindex_articles_1", "3000 1"),
    ("keyword_mentions", "ix_keyword_mentions_observed_on", "240563 702"),
    ("keyword_mentions", "ix_keyword_mentions_source_id", "240563 6015"),
    ("keyword_mentions", "ix_mention_article", "240563 81"),
    ("keyword_mentions", "ix_mention_article_count", "240563 81 14 1"),
    ("keyword_mentions", "ix_mention_country", "240563 18505"),
    ("keyword_mentions", "ix_mention_covering", "240563 8 1 1 1"),
    ("keyword_mentions", "ix_mention_created_id", "240563 81 1"),
    ("keyword_mentions", "ix_mention_date_keyword", "240563 702 2 2"),
    ("keyword_mentions", "ix_mention_keyword_article", "240563 8 1"),
    ("keyword_mentions", "ix_mention_keyword_date", "240563 8 2"),
]


@pytest.fixture(autouse=True)
def _alpha2(monkeypatch):
    monkeypatch.setenv("OO_CARRY_DERIVED", "1")
    with writing_in("alpha2"):
        yield


def _with_statistics(path: Path) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute("ANALYZE")
        con.executemany("DELETE FROM sqlite_stat1 WHERE tbl = ?", [(t,) for t in sorted({t for t, _, _ in _STATS})])
        con.executemany("INSERT INTO sqlite_stat1 (tbl, idx, stat) VALUES (?, ?, ?)", _STATS)
        con.commit()
    finally:
        con.close()


@pytest.fixture(scope="module")
def bare(tmp_path_factory) -> Path:
    """The backup of tests/test_derived_carry.py, without planner statistics."""
    path = tmp_path_factory.mktemp("row1381") / "bare.db"
    with writing_in("alpha2"):
        _backup(path)
    return path


@pytest.fixture(scope="module")
def backup(bare, tmp_path_factory) -> Path:
    """The same backup with the statistics every real one carries."""
    path = tmp_path_factory.mktemp("row1381") / "backup.db"
    shutil.copyfile(bare, path)
    _with_statistics(path)
    return path


class _Planned:
    """A connection that records the query plan of each statement the moment before it runs."""

    def __init__(self, con, seen: list[tuple[str, list[str]]]) -> None:
        self.__dict__["_con"], self.__dict__["_seen"] = con, seen

    def __getattr__(self, name):
        return getattr(self._con, name)

    def __setattr__(self, name, value) -> None:
        setattr(self._con, name, value)

    def execute(self, sql, *args):
        if "inc." in sql and "JOIN" in sql:
            self._seen.append((sql, [r[3] for r in self._con.execute("EXPLAIN QUERY PLAN " + sql, *args)]))
        return self._con.execute(sql, *args)


@pytest.fixture()
def plans(monkeypatch) -> list[tuple[str, list[str]]]:
    seen: list[tuple[str, list[str]]] = []
    real = connect_mod.connect
    monkeypatch.setattr(connect_mod, "connect", lambda *a, **kw: _Planned(real(*a, **kw), seen))
    return seen


def _assert_keyword_map_is_probed_last(seen) -> int:
    """Every statement over ``carry_kw``: the mentions by article first, then the map by its whole key."""
    joined = [(s, p) for s, p in seen if "temp.carry_kw ck" in s]
    for sql, plan in joined:
        steps = [x for x in plan if x.split(" ")[0] in ("SCAN", "SEARCH") and x.split(" ")[1] in ("im", "ck")]
        assert steps and len(steps) % 2 == 0, (sql, plan)
        for mention, keyword in zip(steps[::2], steps[1::2], strict=True):
            assert mention.startswith("SEARCH im ") and "(article_id=?" in mention, (sql, plan)
            assert keyword.startswith("SEARCH ck ") and "(old=? AND lang=?)" in keyword, (sql, plan)
    return len(joined)


def test_the_merge_reads_the_mentions_of_its_articles_and_then_their_keywords(backup, tmp_path, plans):
    target = tmp_path / "target.db"
    _schema(target)
    counts, _ = merge_corpus(backup, target, dict(_BATCH_META))
    assert counts["_derived_carry"]["carried"]["articles"] == len(_ARTICLES)
    # Three refusals, two top-keyword updates, the mention rows and the counters: a statement added later is read too.
    assert _assert_keyword_map_is_probed_last(plans) >= 7
    # And the other rows a window carries are read by article, not by a pass over the backup's table.
    for table, alias in (("article_mentioned_places", "p"), ("article_entities", "e")):
        found = [p for s, p in plans if f"temp.carry_win w CROSS JOIN inc.{table} {alias}" in s]
        assert found and all(any(x.startswith(f"SEARCH {alias} ") and "(article_id=?)" in x for x in p) for p in found), found


def test_a_library_part_reads_the_mentions_the_same_way(backup, tmp_path, plans):
    main = tmp_path / "main.db"
    _schema(main)
    _, batch_id = merge_corpus(backup, main, dict(_BATCH_META))
    con = _writer(main)
    source_map = dict(con.execute(
        "SELECT i.id, m.id FROM (SELECT 1 AS id, 'dailytest.example' AS d UNION SELECT 2, 'wire.example') i"
        " JOIN sources m ON m.domain = i.d"))
    # An empty library the plan can carry into: the articles just merged would all be refused as already present.
    con.executescript("DELETE FROM keyword_mentions; DELETE FROM articles;")
    con.close()
    con = sqlite3.connect(backup)
    planned = [int(r[0]) for r in con.execute("SELECT id FROM articles ORDER BY id")]
    con.close()
    reader = part_import._reader(main, backup, {"source_map": source_map, "ids": planned}, batch_id, None)
    try:
        ids = [int(r[0]) for r in reader.con.execute("SELECT old FROM temp.carry_plan ORDER BY old")]
        assert ids, "the plan carries nothing, so no statement below would mean anything"
        reader.articles(ids[:3])
        plans.clear()
        assert reader.rows("keyword_mentions", ids[:3], {i: 1000 + i for i in ids[:3]}, "2026-12-24 00:00:00")
    finally:
        reader.con.close()
    assert _assert_keyword_map_is_probed_last(plans) == 1


def test_no_statement_joins_the_keyword_map_without_pinning_it():
    """The plan tests see what one SQLite version chose for one set of figures; this reads the statements themselves."""
    for name in ("merge.py", "part_import.py"):
        source = (Path(part_import.__file__).parent / name).read_text(encoding="utf-8")
        joins = re.findall(r"(\w+) JOIN temp\.carry_kw\b", source)
        assert joins and set(joins) <= {"CROSS", "LEFT"}, (name, joins)
        assert len(joins) == source.count("JOIN temp.carry_kw"), f"{name}: a JOIN of temp.carry_kw with no word before it"


def test_the_statistics_change_no_row(backup, bare, tmp_path, monkeypatch):
    """The same backup with and without statistics, and a re-index: the same derived rows, ids included."""
    target = tmp_path / "empty.db"
    _schema(target)
    _restore(backup, target, tmp_path / "with.db", carry=True, monkeypatch=monkeypatch)
    _restore(bare, target, tmp_path / "without.db", carry=True, monkeypatch=monkeypatch)
    _restore(backup, target, tmp_path / "reindexed.db", carry=False, monkeypatch=monkeypatch)
    with_stats = _snapshot(tmp_path / "with.db")
    assert with_stats["mentions"] and with_stats["keywords"]
    assert with_stats == _snapshot(tmp_path / "without.db")
    assert with_stats == _snapshot(tmp_path / "reindexed.db")

    def ids(path: Path) -> list:
        con = sqlite3.connect(path)
        try:
            return con.execute("SELECT id, keyword_id, article_id, count FROM keyword_mentions ORDER BY id").fetchall()
        finally:
            con.close()

    assert ids(tmp_path / "with.db") == ids(tmp_path / "without.db")


def test_an_encrypted_library_gets_the_same_rows_from_a_sealed_backup(backup, tmp_path):
    pytest.importorskip("sqlcipher3")
    plain = tmp_path / "plain.db"
    _schema(plain)
    encrypted = tmp_path / "encrypted.db"
    connect_mod.reencrypt_plain_to(plain, encrypted, _KEY)
    sealed = tmp_path / "sealed.db"
    shutil.copyfile(backup, sealed)
    staged_key.seal_plaintext(sealed)
    merge_corpus(backup, plain, dict(_BATCH_META))
    before = connect_mod.get_passphrase()
    connect_mod.set_passphrase(_KEY)
    try:
        merge_corpus(sealed, encrypted, dict(_BATCH_META))
        assert connect_mod.is_encrypted_file(encrypted) is True

        def derived(path: Path) -> dict:
            con = connect_mod.connect(path, read_only=True)
            try:
                return {t: [tuple(r) for r in con.execute(f"SELECT {cols} FROM {t} ORDER BY 1, 2")] for t, cols in {  # noqa: S608 - this test's literals
                    "keyword_mentions": "id, keyword_id, article_id, count, first_offset, observed_on, country, city, language, source_id",
                    "article_mentioned_places": "id, article_id, name, country, kind, mentions, snippet",
                    "article_entities": "id, article_id, name, entity_class, mentions",
                    "keywords": "id, normalized_term, language, is_entity, mention_count, article_count",
                    "articles": "id, hash, top_keyword_id, top_keyword_count, top_keyword_tied_n",
                    "article_index_stamps": "article_id, engine, inputs",
                }.items()}
            finally:
                con.close()

        got = derived(encrypted)
    finally:
        connect_mod.set_passphrase(before)
        staged_key.forget(sealed)
    assert got["keyword_mentions"] and got == derived(plain)
