"""Rows 1184 and 1185: a backup whose staged corpus the app did not make is refused whole, in fixed words, before anything
is written, instead of failing part-way through the merge with a driver's error.

Row 1184: a windowed merge step reads its key's range with ``int(MIN(..))``/``int(MAX(..))``. A key that is not a whole
number (a text, a blob, a real at either end) is refused by ``merge._refuse_unwindowable_keys`` before the batch row is
written. Row 1185: a table or index that names a collation SQLite does not build in loads, and fails only when a statement
needs the collation; ``staged_key.check_staged_schema`` refuses it when the copy is staged. Each case runs a control with the
check switched off, which fails with the driver's error the row is about, so the test is not blind.
"""

from __future__ import annotations

import inspect
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.backup import staged_key

_META = {"artifact_kind": "oo-backup-2", "origin_fingerprint": "t", "app_version": "0.6", "alembic_rev": "head",
         "manifest": None}


def _build(path: Path, n: int) -> None:
    from sqlalchemy.orm import sessionmaker

    from src.database.models import Article, Base, Source
    from tests._app_engine import app_sqlite_engine

    engine = app_sqlite_engine(path, future=True)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, future=True)() as s:
        src = Source(name="s", domain="s.example")
        s.add(src)
        s.flush()
        for i in range(n):
            s.add(Article(url=f"https://s.example/{i}", canonical_url=f"https://s.example/{i}", source_id=src.id,
                          title=f"t{i}", content=f"body {i}", hash=f"h{i}", language="en",
                          created_at=datetime(2026, 1, 1, tzinfo=UTC)))
        s.commit()
    engine.dispose()
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=DELETE")
    con.close()


def _rows(path: Path, sql: str) -> list:
    con = sqlite3.connect(path)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def _rewrite_schema(path: Path, name: str, change) -> None:
    """Rewrite one object's text in ``sqlite_master`` (what a forged backup can carry; SQLite loads it as written)."""
    con = sqlite3.connect(path)
    try:
        (sql,) = con.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()
        new = change(sql)
        assert new != sql, "the rewrite changed nothing"
        con.execute("PRAGMA writable_schema=ON")
        con.execute("UPDATE sqlite_master SET sql = ? WHERE name = ?", (new, name))
        con.commit()
    finally:
        con.close()


def _with_collation(column: str, collation: str):
    def change(sql: str) -> str:
        return re.sub(rf"(\b{column}\s+[A-Z]+(?:\(\d+\))?)", rf"\1 {collation}", sql, count=1)
    return change


def _merge_state(work: Path) -> tuple:
    return (_rows(work, "SELECT count(*) FROM merge_batches")[0][0], _rows(work, "SELECT count(*) FROM articles")[0][0],
            _rows(work, "SELECT count(*) FROM merged_rows")[0][0])


# --- row 1185 ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("collation", ["COLLATE nosuch", 'COLLATE "nosuch"', "COLLATE [nosuch]", "COLLATE/**/nosuch"],
                         ids=["bare", "quoted", "bracketed", "comment"])
def test_an_unknown_collation_on_a_column_is_refused_when_staged(tmp_path, collation):
    inc = tmp_path / "inc.db"
    _build(inc, 2)
    _rewrite_schema(inc, "articles", _with_collation("hash", collation))
    with pytest.raises(staged_key.StagedSchemaRefused) as e:
        staged_key.disarm_staged(inc)
    assert str(e.value) == ("the backup's corpus table articles uses a text ordering (collation) this app does not know; "
                            "it was not read")


def test_an_unknown_collation_on_an_index_key_is_refused_when_staged(tmp_path):
    inc = tmp_path / "inc.db"
    _build(inc, 2)
    _rewrite_schema(inc, "idx_article_keyword_keyword_id", lambda sql: sql.replace("(keyword_id)", "(keyword_id COLLATE nosuch)"))
    # named by the table the index belongs to, never as a table of its own name
    with pytest.raises(staged_key.StagedSchemaRefused, match="table article_keyword_association uses a text ordering"):
        staged_key.disarm_staged(inc)


def test_the_column_probe_finds_what_the_text_reading_misses(tmp_path, monkeypatch):
    """The text reading is the first net; SQLite's own resolution of each column is the second."""
    inc = tmp_path / "inc.db"
    _build(inc, 2)
    _rewrite_schema(inc, "articles", _with_collation("hash", "COLLATE nosuch"))
    monkeypatch.setattr(staged_key, "_declares_unknown_collation", lambda sql: False)
    with pytest.raises(staged_key.StagedSchemaRefused, match="table articles uses a text ordering"):
        staged_key.disarm_staged(inc)


def test_built_in_collations_and_the_apps_own_schema_pass(tmp_path):
    inc = tmp_path / "inc.db"
    _build(inc, 2)
    staged_key.disarm_staged(inc)  # the app's own schema
    _rewrite_schema(inc, "articles", _with_collation("hash", "COLLATE NOCASE"))
    _rewrite_schema(inc, "sources", _with_collation("domain", "collate rtrim"))
    staged_key.disarm_staged(inc)


def test_a_table_name_that_is_not_plain_is_left_out_of_the_refusal(tmp_path):
    inc = tmp_path / "inc.db"
    _build(inc, 0)
    con = sqlite3.connect(inc)
    con.execute('CREATE TABLE "odd name; x" (v TEXT)')
    con.commit()
    con.close()
    _rewrite_schema(inc, "odd name; x", lambda sql: sql.replace("v TEXT", "v TEXT COLLATE nosuch"))
    with pytest.raises(staged_key.StagedSchemaRefused) as e:
        staged_key.disarm_staged(inc)
    assert str(e.value) == "the backup's corpus uses a text ordering (collation) this app does not know; it was not read"


@pytest.mark.parametrize("checked", [True, False], ids=["checked", "control"])
def test_the_merge_refuses_an_unknown_collation_before_writing(tmp_path, monkeypatch, checked):
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _build(inc, 3)
    _rewrite_schema(inc, "articles", _with_collation("hash", "COLLATE nosuch"))
    before = _merge_state(work)
    if not checked:
        monkeypatch.setattr(staged_key, "_check_collations", lambda *a, **k: None)
        merge_mod._check_staged_schema_file(inc)  # the schema check passes without the row 1185 check
        with pytest.raises(sqlite3.OperationalError, match="no such collation sequence"):
            merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
        return
    with pytest.raises(merge_mod.MergeError) as e:
        merge_mod._check_staged_schema_file(inc)
    assert "table articles uses a text ordering (collation) this app does not know" in str(e.value)
    assert _merge_state(work) == before  # nothing was written


# --- row 1184 ---------------------------------------------------------------------------------------------------------


def _plant_link_row(path: Path, table: str, article_id) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA foreign_keys=OFF")
        con.execute("INSERT INTO keywords (term, normalized_term, language) VALUES ('k', 'k', 'en')")
        kid = con.execute("SELECT max(id) FROM keywords").fetchone()[0]
        con.execute(f"INSERT INTO {table} (article_id, keyword_id) VALUES (?, ?)", (article_id, kid))  # noqa: S608  # nosec B608 # test literal
        con.commit()
    finally:
        con.close()


@pytest.mark.parametrize("table", ["article_keyword_association", "article_keywords"])
@pytest.mark.parametrize("value", ["abc", b"\x01", 1e300], ids=["text", "blob", "real"])
def test_a_window_key_that_is_not_a_whole_number_is_refused_before_any_write(tmp_path, table, value):
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _build(inc, 3)
    _plant_link_row(inc, table, value)
    assert _rows(inc, f"SELECT count(*) FROM {table} WHERE typeof(article_id) != 'integer'") == [(1,)]  # noqa: S608  # nosec B608 # test literal
    before = _merge_state(work)
    with pytest.raises(merge_mod.MergeError) as e:
        merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert str(e.value) == (f"the backup's corpus table {table} holds a row whose article_id is not a whole number; "
                            "it was not read")
    assert _merge_state(work) == before  # no batch row, no article, no provenance row


def test_the_control_without_the_preflight_fails_with_the_drivers_value(tmp_path, monkeypatch):
    """Without the preflight the same backup fails part-way, in a ValueError no person can act on (the row's report)."""
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _build(inc, 3)
    _plant_link_row(inc, "article_keyword_association", "abc")
    monkeypatch.setattr(merge_mod, "_refuse_unwindowable_keys", lambda con: None)
    with pytest.raises(ValueError, match="invalid literal for int"):
        merge_mod.merge_corpus(inc, work, _META, cache_mb=8)


def test_whole_numbers_and_an_empty_table_pass(tmp_path):
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 0)
    _build(inc, 3)
    _plant_link_row(inc, "article_keywords", 1)
    merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert _rows(work, "SELECT count(*) FROM articles") == [(3,)]


def test_every_windowed_step_has_a_checked_key():
    from src.backup import merge as merge_mod

    assert set(merge_mod._WINDOW_KEYS) == set(merge_mod._WINDOWED_STEPS)
    assert merge_mod._WINDOW_KEYS["article_keywords"] == "article_id"
    assert merge_mod._WINDOW_KEYS["articles"] == "id"


# --- the page ---------------------------------------------------------------------------------------------------------

_KEY_ROW = "the backup's corpus table article_keywords holds a row whose article_id is not a whole number; it was not read"
_COLL_TABLE = "the backup's corpus table articles uses a text ordering (collation) this app does not know; it was not read"
_COLL_BARE = "the backup's corpus uses a text ordering (collation) this app does not know; it was not read"
_KEYS = (
    "The backup's table {table} holds a row whose {column} is not a whole number, so the backup was not imported. "
    "Nothing was changed.",
    "The backup's table {table} uses a text ordering (collation) this app does not know, so the backup was not imported. "
    "Nothing was changed.",
    "The backup uses a text ordering (collation) this app does not know, so it was not imported. Nothing was changed.",
)


def test_the_page_translates_the_three_refusals():
    from tests.test_clickthrough_b13_leftovers import _run_server_text

    out = _run_server_text([_KEY_ROW, _COLL_TABLE, _COLL_BARE, _COLL_TABLE.replace("articles", "a; b")], translate=True)
    assert out[0].startswith("T[The backup's table ") and "article_keywords" in out[0] and "article_id" in out[0], out
    assert out[1].startswith("T[The backup's table ") and "articles" in out[1], out
    assert out[2] == f"T[{_KEYS[2]}]", out
    assert not out[3].startswith("T["), out  # a sentence that is not exactly the server's stays as it came


def test_the_page_translates_the_other_refusals_and_the_queue_prefix():
    """The reads: no column, no index, the two other staged-schema refusals, and a collation refusal as the import queue and
    the volume restore show it, after "could not restore this backup: " (classify_restore_error)."""
    import json

    from tests.test_clickthrough_b13_leftovers import _run_server_text

    msgs = [
        "the backup's corpus table article_keywords has no column frequency, which this app always makes; it was not read",
        "the backup's corpus table conflict_events has no index on id, which this app always makes; it was not read",
        staged_key._SCHEMA_UNREAD,
        "the backup's corpus holds a definition whose name or text is not text; it was not read",
        "could not restore this backup: " + _COLL_TABLE,
        "could not restore this backup: " + _COLL_BARE,
    ]
    out = _run_server_text(msgs, translate=True)
    assert out[0].startswith("T[The backup's table ") and "frequency" in out[0], out
    assert out[1].startswith("T[The backup's table ") and "has no index on" in out[1] and "conflict_events" in out[1], out
    keys = ("The backup holds a table whose columns could not be read, so it was not imported. Nothing was changed.",
            "The backup holds a database definition (such as a table or index) that is not stored as text, so it was not imported. Nothing was changed.")
    assert out[2] == f"T[{keys[0]}]" and out[3] == f"T[{keys[1]}]", out
    assert out[4].startswith("T[The backup's table ") and "articles" in out[4], out
    assert out[5] == f"T[{_KEYS[2]}]", out
    src = Path(staged_key.__file__).read_text(encoding="utf-8")
    assert '"' + msgs[3] + '"' in src
    more = keys + (
        "The backup's table {table} has no column {column}, which this app always makes, so the backup was not imported. Nothing was changed.",
        "The backup's table {table} has no index on {column}, which this app always makes, so the backup was not imported. Nothing was changed.",
    )
    for p in sorted((Path(__file__).resolve().parents[1] / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in more:
            assert d.get(k) and set(re.findall(r"\{\w+\}", d[k])) == set(re.findall(r"\{\w+\}", k)), (p.name, k)


def test_the_three_keys_are_in_all_twelve_locales_with_their_fields():
    import json

    root = Path(__file__).resolve().parents[1] / "src" / "static" / "locales"
    files = sorted(root.glob("*.json"))
    assert len(files) == 12
    for p in files:
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in _KEYS:
            v = d.get(k)
            assert v, f"{p.name} lacks {k!r}"
            assert set(re.findall(r"\{\w+\}", v)) == set(re.findall(r"\{\w+\}", k)), (p.name, k)


def test_the_python_sentences_are_the_ones_the_page_reads():
    """The page matches whole sentences: pin them to the Python texts so a reworded refusal cannot fall back to English."""
    from src.backup import merge as merge_mod

    assert str(staged_key._unknown_collation("articles")) == _COLL_TABLE
    assert str(staged_key._unknown_collation("a; b")) == _COLL_BARE
    src = Path(merge_mod.__file__).read_text(encoding="utf-8")
    assert ('"the backup\'s corpus table {table} holds a row whose {column} is not a whole number; it was not read"'
            in src)


# --- the reads' cases (2026-12-19) ------------------------------------------------------------------------------------


@pytest.mark.parametrize("ddl", [
    "CREATE TABLE t(a TEXT DEFAULT '--', b TEXT CHECK (b COLLATE evil <> 'x'))",
    "CREATE TABLE t(a TEXT DEFAULT '/*', b TEXT CHECK (b <> 'x' COLLATE evil))",
    "CREATE TABLE t(a TEXT, b TEXT); CREATE INDEX i ON t(a) WHERE a = '--' AND b COLLATE evil = 'x'",
    "CREATE TABLE t(a TEXT, b TEXT); CREATE INDEX i ON t(('--' = a COLLATE evil))",
    "CREATE TABLE t(a TEXT, b TEXT CHECK (b <> 'y' COLLATE 'evil'))",
], ids=["check-dash", "check-slash", "partial-index", "expression-index", "literal-name"])
def test_a_collation_behind_a_quoted_comment_marker_is_refused(tmp_path, ddl):
    """A ``--`` or ``/*`` inside a string literal is not a comment, so it hides nothing that follows it."""
    inc = tmp_path / "inc.db"
    _build(inc, 0)
    con = sqlite3.connect(inc)
    for stmt in ddl.split("; "):
        con.execute(stmt.replace("evil", "nocase"))  # made with a collation SQLite has, then renamed in the schema text
    con.commit()
    con.close()
    for name in ("t", "i"):
        con = sqlite3.connect(inc)
        has = con.execute("SELECT count(*) FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0]
        con.close()
        if has and "nocase" in _rows(inc, f"SELECT lower(sql) FROM sqlite_master WHERE name = '{name}'")[0][0]:  # noqa: S608  # nosec B608 # test literal
            _rewrite_schema(inc, name, lambda sql: sql.replace("nocase", "evil"))
    with pytest.raises(staged_key.StagedSchemaRefused, match="table t uses a text ordering"):
        staged_key.disarm_staged(inc)


def test_an_identifier_that_starts_with_collate_is_not_a_collation(tmp_path):
    inc = tmp_path / "inc.db"
    _build(inc, 0)
    con = sqlite3.connect(inc)
    con.execute("CREATE TABLE t(collateral TEXT, collated_at TEXT)")
    con.commit()
    con.close()
    staged_key.disarm_staged(inc)


def test_a_schema_name_stored_as_bytes_is_refused(tmp_path):
    inc = tmp_path / "inc.db"
    _build(inc, 0)
    con = sqlite3.connect(inc)
    con.execute("PRAGMA writable_schema=ON")
    con.execute("UPDATE sqlite_master SET name = CAST(name AS BLOB) WHERE name = 'sources'")
    con.commit()
    con.close()
    with pytest.raises(staged_key.StagedSchemaRefused, match="whose name or text is not text"):
        staged_key.disarm_staged(inc)


def test_a_window_table_named_in_other_case_is_still_checked(tmp_path):
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _build(inc, 3)
    _plant_link_row(inc, "article_keyword_association", "abc")
    con = sqlite3.connect(inc)
    con.execute("PRAGMA writable_schema=ON")
    con.execute("UPDATE sqlite_master SET name = 'ARTICLE_KEYWORD_ASSOCIATION' WHERE name = 'article_keyword_association'")
    con.commit()
    con.close()
    before = _merge_state(work)
    with pytest.raises(merge_mod.MergeError, match="table article_keyword_association holds a row whose article_id"):
        merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert _merge_state(work) == before


def test_the_smallest_whole_number_is_refused(tmp_path):
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _build(inc, 3)
    _plant_link_row(inc, "article_keywords", -(2**63))
    with pytest.raises(merge_mod.MergeError, match="table article_keywords holds a row whose article_id"):
        merge_mod.merge_corpus(inc, work, _META, cache_mb=8)


def test_the_key_reads_seek_and_never_scan(tmp_path):
    """A lone MIN or MAX is a seek; the two together are a scan of the whole table (row 1184's reads).

    The source half pins the code (no MIN and MAX in one statement); the plan half pins SQLite's own behaviour on queries
    shaped like the code's, not the code's strings themselves."""
    import inspect

    from src.backup import merge as merge_mod

    for fn in (merge_mod._refuse_unwindowable_keys, merge_mod._insert_tracked, merge_mod._adopt_article_metadata):
        src = inspect.getsource(fn)
        assert "MIN(" in src or "MAX(" in src, fn.__name__
        assert not re.search(r"MIN\([^)]*\)[^\n]*MAX\(", src), fn.__name__
    inc = tmp_path / "inc.db"
    _build(inc, 3)
    con = sqlite3.connect(inc)
    try:
        for table, key in merge_mod._WINDOW_KEYS.items():
            for q in (f'SELECT typeof(MIN("{key}")), MIN("{key}") FROM "{table}"', f'SELECT typeof(MAX("{key}")) FROM "{table}"',
                      f'SELECT COALESCE(MIN("{key}"), 1) - 1 FROM "{table}"', f'SELECT COALESCE(MAX("{key}"), 0) FROM "{table}"'):
                plan = " ".join(str(r[3]) for r in con.execute("EXPLAIN QUERY PLAN " + q))
                assert plan.startswith("SEARCH"), (q, plan)
    finally:
        con.close()


def test_a_schema_text_stored_as_bytes_is_refused(tmp_path):
    """A partial index's WHERE is seen by no probe, only by the text scan: its text stored as bytes must not slip past."""
    inc = tmp_path / "inc.db"
    _build(inc, 0)
    con = sqlite3.connect(inc)
    con.execute("CREATE INDEX zz ON articles(title) WHERE title COLLATE nocase = 1")
    con.execute("PRAGMA writable_schema=ON")
    con.execute("UPDATE sqlite_master SET sql = CAST(replace(sql, 'nocase', 'evil') AS BLOB) WHERE name = 'zz'")
    con.commit()
    con.close()
    with pytest.raises(staged_key.StagedSchemaRefused, match="whose name or text is not text"):
        staged_key.disarm_staged(inc)


# --- rows 1193 and 1194 -----------------------------------------------------------------------------------------------


def test_a_sparse_key_range_takes_windows_by_rows_not_by_span(tmp_path, monkeypatch):
    """Row 1193: keys 1 .. 2**62 in a forged backup made ~2**62 / step empty windows; keyset windows take one per step rows."""
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 0)
    _build(inc, 0)
    con = sqlite3.connect(inc)
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("INSERT INTO keywords (term, normalized_term, language) VALUES ('k', 'k', 'en')")
    kid = con.execute("SELECT max(id) FROM keywords").fetchone()[0]
    keys = [1, 2, 3, 2**40, 2**40 + 1, 2**62]
    con.executemany("INSERT INTO article_keyword_association (article_id, keyword_id) VALUES (?, ?)", [(k, kid) for k in keys])
    con.commit()
    con.close()
    monkeypatch.setattr(merge_mod, "_window_ids_for", lambda *a, **k: 2)
    seen: list[tuple] = []
    real = merge_mod._insert_window

    def _spy(con, batch_id, table, sql, params=(), *a):
        if table == "article_keyword_association":
            seen.append(params)
        return real(con, batch_id, table, sql, params, *a)

    monkeypatch.setattr(merge_mod, "_insert_window", _spy)
    merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert seen == [(0, 2), (2, 2**40), (2**40, 2**62)], seen  # three windows of two rows, whatever the gaps


def test_a_dense_key_range_keeps_its_windows(tmp_path, monkeypatch):
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 0)
    _build(inc, 7)
    monkeypatch.setattr(merge_mod, "_window_ids_for", lambda *a, **k: 3)
    seen: list[tuple] = []
    real = merge_mod._insert_window

    def _spy(con, batch_id, table, sql, params=(), *a):
        if table == "articles":
            seen.append(params)
        return real(con, batch_id, table, sql, params, *a)

    monkeypatch.setattr(merge_mod, "_insert_window", _spy)
    merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert seen == [(0, 3), (3, 6), (6, 7)], seen  # one row past each floor+step: three windows
    assert _rows(work, "SELECT count(*) FROM articles") == [(7,)]


@pytest.mark.parametrize("sql, kept", [
    ("CREATE TRIGGER t AFTER INSERT ON a WHEN '--' BEGIN SELECT 1; END", "WHEN 'x' BEGIN"),
    ('CREATE TABLE "a--b" (v)', '"a--b"'),
    ("CREATE TABLE t (v DEFAULT '/*') -- c", "DEFAULT 'x')"),
    ("CREATE /* x */ VIRTUAL TABLE t USING fts5(a)", "VIRTUAL TABLE"),
])
def test_schema_text_is_read_as_sqlite_reads_it(sql, kept):
    """Row 1194: a ``--`` or ``/*`` inside a literal or a quoted name is not a comment."""
    out = staged_key._without_comments(sql)
    assert kept in out, out
    assert "/* x */" not in out and "-- c" not in out


def test_the_schema_reader_is_linear_on_hostile_text():
    import time

    for hostile in ("'" + "a" * 1_000_000, "/*" * 500_000, "-" * 1_000_000, "[" * 1_000_000, "a b " * 250_000):
        t0 = time.perf_counter()
        staged_key._without_comments(hostile)
        assert time.perf_counter() - t0 < 2.0


@pytest.mark.parametrize("module", ["fts5$x", "fts5\u00a0x", "fts5x"])
def test_a_module_name_is_read_whole(module):
    """SQLite reads ``$`` and non-ASCII bytes as part of a name: ``fts5$x`` is another module, not fts5."""
    m = staged_key._USING.match(staged_key._without_comments(f"CREATE VIRTUAL TABLE article_fts USING {module}(a)"))
    assert m is None or m.group(1).lower() != "fts5"
    assert staged_key._USING.match("CREATE VIRTUAL TABLE article_fts USING fts5 (a)").group(1) == "fts5"


# --- rows 1195 and 1196 -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("checked", [True, False], ids=["checked", "control"])
def test_a_missing_window_table_is_refused_before_any_write(tmp_path, monkeypatch, checked):
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _build(inc, 3)
    con = sqlite3.connect(inc)
    con.execute("DROP TABLE article_mentioned_dates")
    con.commit()
    con.close()
    before = _merge_state(work)
    if not checked:
        monkeypatch.setattr(merge_mod, "_refuse_unwindowable_keys", lambda con: None)  # the step meets the missing table itself
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
        return
    with pytest.raises(merge_mod.MergeError) as e:
        merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert str(e.value) == ("the backup's corpus has no table article_mentioned_dates, which this app always makes; "
                            "it was not read")
    assert _merge_state(work) == before


def test_a_refused_custody_log_is_named_as_such(tmp_path):
    from src.backup import merge as merge_mod

    cust = tmp_path / "custody.db"
    con = sqlite3.connect(cust)
    con.execute("CREATE TABLE custody_entries (seq INTEGER, v TEXT COLLATE nocase)")
    con.commit()
    con.close()
    _rewrite_schema(cust, "custody_entries", lambda sql: sql.replace("nocase", "nosuch"))
    out = merge_mod.merge_custody(cust, "t")
    assert out["refused"] == staged_key.CUSTODY_REFUSED
    assert "custody log" in out["refused"] and "corpus" not in out["refused"]


def test_a_custody_log_with_a_trigger_is_refused_in_custody_words(tmp_path):
    """Row 1196 on its own: a custody log holding a trigger (refused on main too, in corpus words) names the custody log."""
    from src.backup import merge as merge_mod

    cust = tmp_path / "custody.db"
    con = sqlite3.connect(cust)
    con.execute("CREATE TABLE custody_entries (seq INTEGER, v TEXT)")
    con.execute("CREATE TRIGGER tr AFTER INSERT ON custody_entries BEGIN SELECT 1; END")
    con.commit()
    con.close()
    out = merge_mod.merge_custody(cust, "t")
    assert out["refused"] == staged_key.CUSTODY_REFUSED


def test_the_page_says_both_x12():
    import json

    from tests.test_clickthrough_b13_leftovers import _run_server_text

    out = _run_server_text(["the backup's corpus has no table article_links, which this app always makes; it was not read"],
                           translate=True)
    assert out[0].startswith("T[The backup has no table ") and "article_links" in out[0], out
    keys = ("The backup has no table {table}, which this app always makes, so it was not imported. Nothing was changed.",
            "The backup's custody log was left out: it holds something this app does not make, so it was not read. "
            "The rest of the backup was imported.")
    for p in sorted((Path(__file__).resolve().parents[1] / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in keys:
            assert d.get(k) and set(re.findall(r"\{\w+\}", d[k])) == set(re.findall(r"\{\w+\}", k)), (p.name, k)
    js = (Path(__file__).resolve().parents[1] / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    assert "rep.custody && rep.custody.refused" in js and keys[1] in js


# --- the reads of rows 1195 and 1196 ----------------------------------------------------------------------------------


def test_a_sparse_article_id_range_finishes_the_metadata_pass_too(tmp_path, monkeypatch):
    """Row 1193's security read: the article metadata pass windowed by arithmetic too; ids 1, 2 and 2**62 must finish."""
    import time

    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 0)
    _build(inc, 3)
    con = sqlite3.connect(inc)
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("UPDATE articles SET id = 4611686018427387904 WHERE id = 3")
    con.commit()
    con.close()
    monkeypatch.setattr(merge_mod, "_window_ids_for", lambda *a, **k: 1_000)
    t0 = time.monotonic()
    merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert time.monotonic() - t0 < 60
    assert _rows(work, "SELECT count(*) FROM articles") == [(3,)]
    src = Path(merge_mod.__file__).read_text(encoding="utf-8")
    assert "lo + step" not in src  # no window anywhere steps by arithmetic


def test_a_window_table_without_its_key_column_is_refused_by_name(tmp_path):
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _build(inc, 2)
    con = sqlite3.connect(inc)
    con.execute("DROP TABLE article_keywords")
    con.execute("CREATE TABLE article_keywords (keyword_id INTEGER, frequency INTEGER)")
    con.commit()
    con.close()
    before = _merge_state(work)
    with pytest.raises(merge_mod.MergeError) as e:
        merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert str(e.value) == ("the backup's corpus table article_keywords has no column article_id, which this app always "
                            "makes; it was not read")
    assert _merge_state(work) == before


def test_a_module_name_followed_by_a_non_ascii_space_is_not_fts5():
    for text in ("CREATE VIRTUAL TABLE article_fts USING fts5\u00a0(a)", "CREATE VIRTUAL TABLE article_fts USING fts5\u3000"):
        m = staged_key._USING.match(staged_key._without_comments(text))
        assert m is None or m.group(1).lower() != "fts5", text


def test_the_custody_line_shows_only_for_an_imported_item():
    js = (Path(__file__).resolve().parents[1] / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    assert "if (_uxOutcome(it.state).ok && rep.custody && rep.custody.refused)" in js


def test_a_window_bound_of_zero_is_a_bound(tmp_path):
    """A keyset bound that lands on key 0 is a real bound, never "to the end" (delta read of rows 1193-1196)."""
    from src.backup import merge as merge_mod

    con = sqlite3.connect(":memory:")
    con.execute("ATTACH ':memory:' AS inc")
    con.execute("CREATE TABLE inc.t (id INTEGER PRIMARY KEY)")
    con.executemany("INSERT INTO inc.t VALUES (?)", [(i,) for i in range(-9, 11)])
    assert merge_mod._keyset_hi(con, "t", "id", -10, 10, 10, "NOT INDEXED") == 0
    src = Path(merge_mod.__file__).read_text(encoding="utf-8")
    assert "_keyset_hi(" in src and ") or hi_max" not in src


def test_a_window_key_without_an_index_is_refused_by_name(tmp_path):
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _build(inc, 2)
    con = sqlite3.connect(inc)
    con.execute("DROP TABLE article_keywords")
    con.execute("CREATE TABLE article_keywords (article_id INTEGER, keyword_id INTEGER, frequency INTEGER, "
                "first_position INTEGER, last_position INTEGER, relevance_score FLOAT, created_at DATETIME)")
    con.commit()
    con.close()
    before = _merge_state(work)
    with pytest.raises(merge_mod.MergeError) as e:
        merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert str(e.value) == ("the backup's corpus table article_keywords has no index on article_id, which this app always "
                            "makes; it was not read")
    assert _merge_state(work) == before


def test_a_partial_index_on_the_window_key_is_not_an_index(tmp_path):
    """Delta read: a partial index served a probe with a fixed bound and none of the windows' later bounds."""
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _build(inc, 2)
    con = sqlite3.connect(inc)
    con.execute("DROP TABLE article_keywords")
    con.execute("CREATE TABLE article_keywords (article_id INTEGER, keyword_id INTEGER, frequency INTEGER, "
                "first_position INTEGER, last_position INTEGER, relevance_score FLOAT, created_at DATETIME)")
    con.execute("CREATE INDEX pidx ON article_keywords(article_id) WHERE article_id > 0")
    con.commit()
    con.close()
    with pytest.raises(merge_mod.MergeError, match="table article_keywords has no index on article_id"):
        merge_mod.merge_corpus(inc, work, _META, cache_mb=8)


def test_a_window_table_missing_a_column_the_merge_reads_is_refused_by_name(tmp_path):
    """Row 1200: a non-key column the merge reads (frequency) is checked like the key."""
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _build(inc, 2)
    con = sqlite3.connect(inc)
    con.execute("DROP TABLE article_keywords")
    con.execute("CREATE TABLE article_keywords (article_id INTEGER, keyword_id INTEGER, first_position INTEGER, "
                "last_position INTEGER, relevance_score FLOAT, created_at DATETIME, PRIMARY KEY (article_id, keyword_id))")
    con.commit()
    con.close()
    before = _merge_state(work)
    with pytest.raises(merge_mod.MergeError) as e:
        merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert str(e.value) == ("the backup's corpus table article_keywords has no column frequency, which this app always "
                            "makes; it was not read")
    assert _merge_state(work) == before


def test_the_app_schema_has_every_window_column(tmp_path):
    from src.backup import merge as merge_mod

    inc = tmp_path / "inc.db"
    _build(inc, 1)
    for table in merge_mod._WINDOW_KEYS:
        have = {r[1].lower() for r in _rows(inc, f'PRAGMA table_info("{table}")')}
        assert set(merge_mod._window_table_columns(table)) <= have, table


def test_the_conflict_table_may_be_absent_but_is_checked_when_present(tmp_path):
    """Row 1149's step merges nothing from a backup without conflict_events, so the preflight leaves its absence alone;
    a conflict_events table that is there gets the same checks as every windowed table."""
    from src.backup import merge as merge_mod

    assert frozenset({"conflict_events"}) == merge_mod._WINDOW_TABLES_A_STEP_MAY_LACK
    assert set(merge_mod._WINDOW_KEYS) >= merge_mod._WINDOW_TABLES_A_STEP_MAY_LACK
    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _build(inc, 2)
    con = sqlite3.connect(inc)
    sql = con.execute("SELECT sql FROM sqlite_master WHERE name = 'conflict_events'").fetchone()[0]
    con.execute("DROP TABLE conflict_events")
    con.execute(sql.replace("PRIMARY KEY (id)", "UNIQUE (dataset, version, event_id, id)"))
    con.commit()
    con.close()
    before = _merge_state(work)
    with pytest.raises(merge_mod.MergeError, match="table conflict_events has no index on id"):
        merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert _merge_state(work) == before


# --- the security reads of #2738 ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("space", ["\x85", "\xa0", "\u2028"])
def test_a_collation_name_running_on_past_a_non_sqlite_space_is_read_whole(tmp_path, space):
    """SQLite's whitespace is five bytes; to it ``nocase<U+0085>x`` is one unknown name, never the built-in ``nocase``. In a
    partial index's WHERE only the text reading sees it (the column probes do not reach a WHERE)."""
    inc = tmp_path / "inc.db"
    _build(inc, 2)
    _rewrite_schema(inc, "idx_article_keyword_keyword_id",
                    lambda sql: sql + f" WHERE keyword_id <> 'z' COLLATE nocase{space}x")
    with pytest.raises(staged_key.StagedSchemaRefused, match="text ordering"):
        staged_key.disarm_staged(inc)


def test_a_refusal_naming_a_definition_is_not_called_a_version_gap():
    """The staging refusals reach the volume restore through classify_restore_error; none of them may read as an
    incompatible version (a word "schema" in one did), and the page reads each after the plain prefix."""
    from src.backup import merge as merge_mod

    for sentence in (staged_key._DEFINITION_NOT_TEXT, staged_key._DEFINITION_UNKNOWN_KIND, staged_key._SCHEMA_UNREAD,
                     _COLL_TABLE, _COLL_BARE):
        from src.backup.artifact import ArtifactError

        said = merge_mod.restore_failure_text("restore", ArtifactError(sentence))  # the volume job's text-wrapped form
        assert said == "could not restore this backup: " + sentence, said


def test_a_column_name_the_backup_chose_is_quoted_in_the_row_size_sample(tmp_path):
    """The row-size sample reads every column the backup's table has, by the backup's own names: a name holding a double
    quote is an identifier there, never SQL."""
    from src.backup import merge as merge_mod

    inc = tmp_path / "inc.db"
    _build(inc, 3)
    evil = "x\", '') AS BLOB)) + abs(-9223372036854775807-1) + LENGTH(CAST(COALESCE(\"id"
    con = sqlite3.connect(inc)
    con.execute(f'ALTER TABLE articles ADD COLUMN "{evil.replace(chr(34), chr(34) * 2)}" TEXT')
    con.commit()
    con.close()
    con = sqlite3.connect(":memory:")
    try:
        con.execute("ATTACH DATABASE ? AS inc", (str(inc),))
        assert merge_mod._avg_row_bytes(con, "articles", 1, 3) > 0
    finally:
        con.close()


@pytest.mark.parametrize("name", ['real")--', 'a"b'])
def test_an_index_name_the_backup_chose_is_quoted_when_its_columns_are_read(tmp_path, name):
    """The carry asks whether the incoming table has an index led by article_id; the index names are the backup's own."""
    from src.backup import merge as merge_mod

    inc = tmp_path / "inc.db"
    c = sqlite3.connect(inc)
    c.execute("CREATE TABLE t (article_id INTEGER, kw TEXT)")
    c.execute("CREATE INDEX real ON t(article_id)")
    c.execute(f'CREATE INDEX "{name.replace(chr(34), chr(34) * 2)}" ON t(kw)')
    c.execute("DROP INDEX real")
    c.commit()
    c.close()
    con = sqlite3.connect(":memory:")
    try:
        con.execute("ATTACH DATABASE ? AS inc", (str(inc),))
        assert merge_mod._inc_has_leading_index(con, "t", "article_id") is False
        assert merge_mod._inc_has_leading_index(con, "t", "kw") is True
    finally:
        con.close()


def test_the_remaining_staged_refusals_are_translated_whatever_path_they_take():
    """Row 1209: the unknown-definition refusal has a page sentence, and a legacy single-file queue item's refusal (kept as
    the HTTP error's own "400: <sentence>", or "500: could not restore this backup: <sentence>") is read like the others."""
    import json

    from tests.test_clickthrough_b13_leftovers import _run_server_text

    unk = "The backup holds a database definition of a kind this app does not make, so it was not imported. Nothing was changed."
    msgs = [
        staged_key._DEFINITION_UNKNOWN_KIND,
        "400: " + _COLL_TABLE,
        "500: could not restore this backup: " + staged_key._DEFINITION_UNKNOWN_KIND,
        "400: something else entirely",
        "401: " + _COLL_BARE,
    ]
    out = _run_server_text(msgs, translate=True)
    assert out[0] == f"T[{unk}]" and out[2] == f"T[{unk}]", out
    assert out[1].startswith("T[The backup's table ") and "articles" in out[1], out
    assert not out[3].startswith("T[") and not out[4].startswith("T["), out  # nothing else is rewritten
    for p in sorted((Path(__file__).resolve().parents[1] / "src" / "static" / "locales").glob("*.json")):
        assert json.loads(p.read_text(encoding="utf-8")).get(unk), p.name


def test_the_older_staged_refusals_are_translated_too():
    """Row 1209 (reads): the staged-schema refusals older than row 1184 (a trigger, view, generated column or virtual table
    the app does not make, a trigger or view that could not be removed) reach the page translated, on every path, and
    the sentences compared are the server's own texts (the {typ} one through the same sentence object it raises)."""
    import json

    from src.monitoring import sentence
    from tests.test_clickthrough_b13_leftovers import _run_server_text

    src = inspect.getsource(staged_key)
    server = [
        str(staged_key.StagedSchemaRefused(sentence.said(
            "the backup's corpus holds a {typ} this app does not make; it was not read", typ="trigger"))),
        str(staged_key.StagedSchemaRefused(sentence.said(
            "the backup's corpus holds a {typ} this app does not make; it was not read", typ="view"))),
        "the backup's corpus holds a generated column this app does not make; it was not read",
        "the backup's corpus holds a virtual table this app does not make; it was not read",
        "the backup's corpus holds a trigger or view that could not be removed; it was not read",
    ]
    assert '"the backup\'s corpus holds a {typ} this app does not make; it was not read"' in src
    for text in server[2:]:
        assert f'"{text}"' in src, text
    keys = [
        "The backup holds a trigger this app does not make, so it was not imported. Nothing was changed.",
        "The backup holds a view this app does not make, so it was not imported. Nothing was changed.",
        "The backup holds a generated column this app does not make, so it was not imported. Nothing was changed.",
        "The backup holds a virtual table this app does not make, so it was not imported. Nothing was changed.",
        "The backup holds a trigger or view that could not be removed, so it was not imported. Nothing was changed.",
    ]
    msgs = server + ["could not restore this backup: " + m for m in server] + ["400: " + m for m in server]
    out = _run_server_text(msgs, translate=True)
    assert out == [f"T[{k}]" for k in keys] * 3, out
    for p in sorted((Path(__file__).resolve().parents[1] / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in keys:
            assert d.get(k), (p.name, k)


def test_the_staged_copy_refusals_are_translated():
    """Row 1209: the staged copy's own refusals (NOT_PREPARED, IN_USE_HERE, IN_USE) reach the page translated on every
    path, and the sentences compared are the server's own constants."""
    import json

    from tests.test_clickthrough_b13_leftovers import _run_server_text

    server = [staged_key.NOT_PREPARED, staged_key.IN_USE_HERE, staged_key.IN_USE]
    keys = [
        "The backup's copy could not be prepared for the import, so nothing was read from it.",
        "The staged copy of the backup was open elsewhere in this app, so nothing was read from it.",
        "Another program is using the staged copy of the backup.",
    ]
    msgs = server + ["could not restore this backup: " + m for m in server] + ["409: " + m for m in server]
    out = _run_server_text(msgs, translate=True)
    assert out == [f"T[{k}]" for k in keys] * 3, out
    for p in sorted((Path(__file__).resolve().parents[1] / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in keys:
            assert d.get(k), (p.name, k)


# --- row 1552: the stored sizes never decide whether a key is in order ------------------------------------------------


def _measured_apart(path: Path) -> None:
    """The library as the app leaves it: measured at its first start, grown to 6 times that (below 10 times SQLite does not
    measure again), then given the article list's indexes by an update, which measures those alone."""
    from sqlalchemy.orm import sessionmaker

    from src.database import article_indexes
    from src.database.maintenance import optimize_at_boot
    from src.database.models import Article
    from tests._app_engine import app_sqlite_engine

    _build(path, 300)
    engine = app_sqlite_engine(path, future=True)
    try:
        assert optimize_at_boot(engine)["analyzed_fresh"]
        with sessionmaker(bind=engine, future=True)() as s:
            for i in range(300, 1800):
                s.add(Article(url=f"https://s.example/{i}", canonical_url=f"https://s.example/{i}", source_id=1,
                              title=f"t{i}", content=f"body {i}", hash=f"h{i}", language="en",
                              created_at=datetime(2026, 1, 1, tzinfo=UTC)))
            s.commit()
        optimize_at_boot(engine)
        article_indexes._refresh_stats(engine, list(article_indexes.ALL_NAMES))
    finally:
        engine.dispose()
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=DELETE")
    con.close()


def test_a_sound_library_whose_indexes_were_measured_at_different_sizes_is_imported(tmp_path, monkeypatch):
    from src.backup import merge as merge_mod

    asked: list[tuple[str, str, int]] = []
    bound = merge_mod._keyset_hi

    def _seen(con, src, key, lo, hi_max, rows, walk):
        asked.append((src, walk, rows))
        return bound(con, src, key, lo, hi_max, rows, walk)

    monkeypatch.setattr(merge_mod, "_keyset_hi", _seen)
    monkeypatch.setattr(merge_mod, "_window_ids_for", lambda *a, **k: 500)
    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _measured_apart(inc)
    plan = " ".join(str(r[3]) for r in _rows(inc, "EXPLAIN QUERY PLAN SELECT id FROM articles ORDER BY id LIMIT 1"))
    assert "TEMP B-TREE" in plan, "the scenario needs SQLite to choose a sort by itself"
    merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert _rows(work, "SELECT count(*) FROM articles") == [(1800,)]
    windows = [a for a in asked if a[0] == "articles" and a[2] > 1]  # one row: a look for a gap in the numbers (R1256)
    assert len(windows) == 10, "two steps read the articles in windows: one look ahead and four bounds each"
    assert {walk for _src, walk, _rows_asked in asked} == {"NOT INDEXED"}, "every window names the order it is read in"


def test_every_window_walks_its_key_whatever_sizes_are_stored(tmp_path):
    """The bound of each window is read in the key's own order: a sort there would cost the whole table for every window.

    Not asked of a table whose stored size is 0 or 1 row: SQLite then expects the read to cost nothing and starts at the table's
    first row, and 3.45 (a Linux system's own) sorts what it read as well. The bound is the same, and no backup is refused for it."""
    import random

    from src.backup import merge as merge_mod

    inc = tmp_path / "inc.db"
    _build(inc, 1)
    con = sqlite3.connect(inc)
    con.execute("ANALYZE")
    indexes = {t: [r[1] for r in con.execute(f'PRAGMA index_list("{t}")')] for t in merge_mod._WINDOW_KEYS}
    width = {i: len(con.execute(f'PRAGMA index_info("{i}")').fetchall()) for names in indexes.values() for i in names}
    rng, sorts, checked = random.Random(1), 0, 0
    for turn in range(25):
        con.execute("DELETE FROM sqlite_stat1")
        sizes = [3, 30, 900, 10**5, 10**7] if turn % 3 else [0, 1, 3, 30, 900, 10**5, 10**7]
        stored = {(t, i): rng.choice(sizes) for t, names in indexes.items() for i in names}
        con.executemany("INSERT INTO sqlite_stat1 VALUES (?, ?, ?)", [
            (t, i, " ".join([str(n)] + ["1"] * width[i])) for (t, i), n in stored.items()])
        con.commit()
        m = sqlite3.connect(":memory:")
        m.execute("ATTACH DATABASE ? AS inc", (str(inc),))
        asked: list[str] = []
        m.set_trace_callback(asked.append)
        for table, key in merge_mod._WINDOW_KEYS.items():
            walk = merge_mod._key_walk(m, table, key)
            assert walk, table
            merge_mod._keyset_hi(m, table, key, 0, 10, 2, walk)
        m.set_trace_callback(None)
        bounds = [a for a in asked if "OFFSET" in a]
        assert len(bounds) == len(merge_mod._WINDOW_KEYS)
        for table, sql in zip(merge_mod._WINDOW_KEYS, bounds, strict=True):
            assert f'inc."{table}"' in sql
            plan = " ".join(str(r[3]) for r in m.execute("EXPLAIN QUERY PLAN " + sql))
            if min((n for (t, _i), n in stored.items() if t == table), default=2) > 1:
                checked += 1
                assert "TEMP B-TREE" not in plan, (sql, plan)
            left_free = re.sub(r"NOT INDEXED|INDEXED BY \S+", "", sql)
            sorts += "TEMP B-TREE" in " ".join(str(r[3]) for r in m.execute("EXPLAIN QUERY PLAN " + left_free))
        merge_mod._refuse_unwindowable_keys(m)
        m.close()
    con.close()
    assert sorts, "the stored sizes must have made SQLite choose a sort somewhere, or this proves nothing"
    assert checked >= 128, f"only {checked} bounds had a plan to check"


@pytest.mark.parametrize(("column", "index", "walks"), [
    ("id INTEGER", "CREATE INDEX x ON articles (id)", True),
    ("ID INTEGER", 'CREATE INDEX "x"" y" ON articles (id DESC, url)', True),
    ("id INTEGER", "CREATE INDEX x ON articles (url, id)", False),
    ("id INTEGER", "CREATE INDEX x ON articles (id) WHERE id > 5", False),
    ("id INTEGER", "CREATE INDEX x ON articles (id COLLATE NOCASE)", False),
    ("id INTEGER COLLATE NOCASE", "CREATE INDEX x ON articles (id COLLATE BINARY)", False),
    ("id INTEGER", "CREATE INDEX x ON articles (id + 1)", False),
    ("id INTEGER", None, False),
])
def test_a_table_without_its_row_id_key_needs_a_whole_index_that_starts_with_it(tmp_path, column, index, walks):
    from src.backup import merge as merge_mod

    inc = tmp_path / "inc.db"
    con = sqlite3.connect(inc)
    con.execute(f"CREATE TABLE articles ({column}, url TEXT)")
    con.executemany("INSERT INTO articles VALUES (?, ?)", [(i, f"u{i}") for i in range(9, 0, -1)])
    if index:
        con.execute(index)
    con.commit()
    con.close()
    m = sqlite3.connect(":memory:")
    m.execute("ATTACH DATABASE ? AS inc", (str(inc),))
    walk = merge_mod._key_walk(m, "articles", "id")
    assert bool(walk) is walks
    if walks:
        assert merge_mod._keyset_hi(m, "articles", "id", 0, 9, 4, walk) == 4
    m.close()


def test_a_table_without_row_ids_is_walked_by_its_own_key(tmp_path):
    from src.backup import merge as merge_mod

    inc = tmp_path / "inc.db"
    con = sqlite3.connect(inc)
    con.execute("CREATE TABLE article_keywords (article_id INTEGER, keyword_id INTEGER, PRIMARY KEY (article_id, keyword_id)) WITHOUT ROWID")
    con.execute("CREATE INDEX x ON article_keywords (keyword_id, article_id)")
    con.commit()
    con.close()
    m = sqlite3.connect(":memory:")
    m.execute("ATTACH DATABASE ? AS inc", (str(inc),))
    assert merge_mod._key_walk(m, "article_keywords", "article_id") == 'INDEXED BY "sqlite_autoindex_article_keywords_1"'
    m.close()


def test_an_index_that_holds_other_values_than_its_table_is_refused_before_any_write(tmp_path):
    """Both ends of the key are read in the order the windows read: SQLite, left to choose, takes the sound index here."""
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _build(inc, 3)
    con = sqlite3.connect(inc)
    con.executescript("""
        INSERT INTO keywords (id, term, normalized_term) VALUES (1, 'word', 'word');
        DROP TABLE article_keywords;
    """)
    from src.database.models import Base
    columns = [c.name for c in Base.metadata.tables["article_keywords"].columns]
    con.execute("CREATE TABLE article_keywords (" + ", ".join(f"{c} INTEGER" for c in columns) + ", words TEXT)")
    con.execute("INSERT INTO article_keywords (article_id, keyword_id, words) VALUES (1, 1, 'text')")
    con.execute("CREATE INDEX sound ON article_keywords (article_id)")
    con.execute("CREATE INDEX other ON article_keywords (words)")
    con.execute("ANALYZE")
    con.execute("UPDATE sqlite_stat1 SET stat = '1000000 1000000' WHERE idx = 'other'")
    con.commit()
    con.close()
    _rewrite_schema(inc, "other", lambda sql: sql.replace("(words)", "(article_id)"))
    before = _merge_state(work)
    with pytest.raises(merge_mod.MergeError, match="article_keywords holds a row whose article_id is not a whole number"):
        merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert _merge_state(work) == before


@pytest.mark.parametrize("table", ["article_keywords", "article_keyword_association"])
def test_stored_sizes_that_forbid_the_order_of_an_index_are_refused(tmp_path, table):
    """``unordered`` in the stored sizes is a word SQLite obeys and never writes itself: the index is there, and every window would
    sort the whole table."""
    from src.backup import merge as merge_mod

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 1)
    _build(inc, 1)
    con = sqlite3.connect(inc)
    con.execute("ANALYZE")
    con.executemany("INSERT INTO sqlite_stat1 VALUES (?, ?, '1000 10 1 unordered')",
                    [(table, r[1]) for r in con.execute(f'PRAGMA index_list("{table}")').fetchall()])
    con.commit()
    con.close()
    before = _merge_state(work)
    with pytest.raises(merge_mod.MergeError, match=f"table {table} has no index on article_id"):
        merge_mod.merge_corpus(inc, work, _META, cache_mb=8)
    assert _merge_state(work) == before
