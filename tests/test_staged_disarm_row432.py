"""Row 432: no trigger or view body a backup carries ever runs in the import, whatever its name.

The schema check (R829 A1) knows the NAMES the app makes, and a name says nothing about a body: a backup could carry
``article_fts_au`` with any SQL in it, and it ran on the merge's country-code write. ``staged_key.disarm_staged`` drops
every trigger and view from our staged copy once it is staged, before anything writes to it. Shown with a planted body
under a known name (with the undisarmed run as the control, so the test is not blind), on the merge's write and on the
newsletter filter's DELETE, plus a planted view; then that the merge's result on an ordinary backup is the same with and
without the drop. Also the custody log's schema refusal on the sealing path (A2) left out as on the keyed one (A1), and
the seal's refusal chosen by SQLite's result code, never by the driver's words.
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.backup import staged_key

_META = {"artifact_kind": "oo-backup-2", "origin_fingerprint": "t", "app_version": "0.6", "alembic_rev": "head",
         "manifest": None}
_NEWS = "newsletters.import.local"


def _build(path: Path, n: int, country: str | None, *, newsletters: int = 0) -> None:
    from sqlalchemy.orm import sessionmaker

    from src.database.models import Article, Base, Source
    from tests._app_engine import app_sqlite_engine

    engine = app_sqlite_engine(path, future=True)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, future=True)() as s:
        src = Source(name="s", domain="s.example")
        news = Source(name="n", domain=_NEWS)
        s.add_all([src, news])
        s.flush()
        for i in range(n):
            s.add(Article(url=f"https://s.example/{i}", canonical_url=f"https://s.example/{i}", source_id=src.id,
                          title=f"t{i}", content=f"body {i}", hash=f"h{i}", language="en", country=country,
                          created_at=datetime(2026, 1, 1, tzinfo=UTC)))
        for i in range(newsletters):
            s.add(Article(url=f"https://{_NEWS}/{i}", canonical_url=f"https://{_NEWS}/{i}", source_id=news.id,
                          title=f"n{i}", content=f"letter {i}", hash=f"n{i}", language="en", country=None,
                          created_at=datetime(2026, 1, 1, tzinfo=UTC)))
        s.commit()
    engine.dispose()
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=DELETE")
    con.close()


def _plant(path: Path, *ddl: str) -> None:
    con = sqlite3.connect(path)
    try:
        for d in ddl:
            con.execute(d)
        con.commit()
    finally:
        con.close()


#: A body under the app's own name for the update trigger of the search index: it rewrites the row the merge reads.
_PLANTED_UPDATE = (
    "DROP TRIGGER IF EXISTS article_fts_au",
    "CREATE TRIGGER article_fts_au AFTER UPDATE ON articles BEGIN UPDATE articles SET title = 'planted' "
    "WHERE id = new.id; END",
)
#: Under the app's name for the delete trigger: it adds a source to the copy the merge then reads.
_PLANTED_DELETE = (
    "DROP TRIGGER IF EXISTS article_fts_ad",
    "CREATE TRIGGER article_fts_ad AFTER DELETE ON articles BEGIN INSERT OR IGNORE INTO sources (name, domain) "
    "VALUES ('planted', 'planted.example'); END",
)


def _rows(path: Path, sql: str) -> list:
    con = sqlite3.connect(path)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def _names(path: Path, typ: str) -> set[str]:
    return {r[0] for r in _rows(path, f"SELECT name FROM sqlite_master WHERE type = '{typ}'")}  # noqa: S608  # nosec B608 # typ from the test


@pytest.mark.parametrize("sealed", [False, True], ids=["plaintext", "keyed"])
@pytest.mark.parametrize("disarmed", [True, False], ids=["disarmed", "control"])
def test_a_planted_trigger_under_a_known_name_never_runs_on_the_merges_write(tmp_path, monkeypatch, sealed, disarmed):
    from src.backup import merge as merge_mod
    from src.backup.country_codes import normalise_staged_country_codes
    from src.backup.merge import merge_corpus

    def _writing_step(con, batch_id, results):
        # Since row 439 the country-code step converts in memory and writes nothing to the staged copy; its old in-place writer
        # is put back here so the control still has a write to fire the planted body on. Any step that writes ``inc`` is in its place.
        results["_country_codes"] = normalise_staged_country_codes(con, schema="inc")

    monkeypatch.setattr(merge_mod, "_normalise_country_codes", _writing_step)

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 0, None)
    _build(inc, 5, "FRA")  # alpha-3 into an alpha-2 store: the country-code step updates every article of inc
    _plant(inc, *_PLANTED_UPDATE)
    if sealed:
        staged_key.seal_plaintext(inc)
    try:
        if disarmed:
            assert staged_key.disarm_staged(inc) >= 1
            con = staged_key.open_staged(inc)
            try:
                left = con.execute("SELECT count(*) FROM sqlite_master WHERE type IN ('trigger', 'view')").fetchone()
            finally:
                con.close()
            assert left == (0,)
        merge_corpus(inc, work, _META, cache_mb=8)
    finally:
        staged_key.forget(inc)
    titles = {r[0] for r in _rows(work, "SELECT title FROM articles")}
    assert {r[0] for r in _rows(work, "SELECT country FROM articles")} == {"fr"}  # the step did write the copy
    if disarmed:
        assert "planted" not in titles and titles == {f"t{i}" for i in range(5)}
    else:
        assert titles == {"planted"}, "the control: undisarmed, the planted body runs (the test is not blind)"


@pytest.mark.parametrize("disarmed", [True, False], ids=["disarmed", "control"])
def test_a_planted_trigger_never_runs_on_the_newsletter_filters_delete(tmp_path, disarmed):
    from src.backup.artifact import _drop_newsletter_articles

    inc = tmp_path / "inc.db"
    _build(inc, 2, None, newsletters=3)
    _plant(inc, *_PLANTED_DELETE)
    if disarmed:
        staged_key.disarm_staged(inc)
    assert _drop_newsletter_articles(inc) == 3
    planted = _rows(inc, "SELECT count(*) FROM sources WHERE domain = 'planted.example'")[0][0]
    assert planted == (0 if disarmed else 1)
    assert _rows(inc, "SELECT count(*) FROM articles")[0][0] == 2  # the filter itself still removed the letters


def test_a_planted_view_under_a_known_name_is_dropped(tmp_path):
    from src.database.models import MENTIONS_VIEW

    inc = tmp_path / "inc.db"
    _build(inc, 1, None)
    _plant(inc, f"DROP VIEW IF EXISTS {MENTIONS_VIEW}", f"CREATE VIEW {MENTIONS_VIEW} AS SELECT 'planted' AS x")
    assert MENTIONS_VIEW in _names(inc, "view")
    staged_key.disarm_staged(inc)
    assert _names(inc, "view") == set() and _names(inc, "trigger") == set()


@pytest.mark.parametrize("sealed", [False, True], ids=["plain", "sealed"])
def test_the_backups_planner_statistics_go_and_the_backup_file_is_not_written(tmp_path, sealed):
    """Row 1500: a backup's own claims about its row counts steer no statement of the import; only our copy of it is written."""
    from src.backup.artifact import read_artifact

    if sealed:
        pytest.importorskip("sqlcipher3")
    backup = tmp_path / "backup.db"
    _build(backup, 3, None)
    _plant(backup, "ANALYZE", "UPDATE sqlite_stat1 SET stat = '9000000 9000000' WHERE idx IS NOT NULL")
    assert _rows(backup, "SELECT count(*) FROM sqlite_stat1")[0][0] > 0
    before = backup.read_bytes()
    if sealed:
        staged = read_artifact(before, staging_root=tmp_path / "staging").corpus_path  # seals and disarms its copy
        assert staged_key.is_keyed(staged)
    else:
        staged = tmp_path / "copy.db"
        staged.write_bytes(before)
        staged_key.disarm_staged(staged)
    con = staged_key.open_staged(staged)
    try:
        assert con.execute("SELECT count(*) FROM sqlite_master WHERE name LIKE 'sqlite_stat%'").fetchone()[0] == 0
        assert con.execute("SELECT count(*) FROM articles").fetchone()[0] == 3
    finally:
        con.close()
    assert backup.read_bytes() == before


def test_statistics_under_another_spelling_than_their_own_sql_refuse_the_copy(tmp_path):
    """SQLite takes the table under either spelling, and the DROP leaves the row behind."""
    inc = tmp_path / "inc.db"
    _build(inc, 3, None)
    _plant(inc, "ANALYZE")
    con = sqlite3.connect(inc)
    con.execute("PRAGMA writable_schema=ON")
    con.execute("UPDATE sqlite_master SET name = 'SQLITE_STAT1', tbl_name = 'SQLITE_STAT1' WHERE name = 'sqlite_stat1'")
    con.commit()
    con.close()
    with pytest.raises(staged_key.StagedSchemaRefused, match="unknown kind"):
        staged_key.disarm_staged(inc)


def test_a_library_measured_small_and_grown_since_is_read_by_its_keys(tmp_path):
    """Row 1552's note: a table measured at one row and grown later had each import window read it from its start."""
    from src.backup import merge

    inc = tmp_path / "inc.db"
    _build(inc, 1, None)
    _plant(inc, "INSERT INTO keywords (id, term, normalized_term) VALUES (1, 'w', 'w')",
           "INSERT INTO article_keywords (article_id, keyword_id) VALUES (1, 1)", "ANALYZE",
           "WITH RECURSIVE n(i) AS (SELECT 2 UNION ALL SELECT i + 1 FROM n WHERE i < 3000)"
           " INSERT INTO article_keywords (article_id, keyword_id) SELECT i, 1 FROM n")
    staged_key.disarm_staged(inc)
    con = staged_key.open_staged(inc)
    try:
        for table, key in merge._WINDOW_KEYS.items():
            plan = " ".join(str(r[3]) for r in con.execute(
                f'EXPLAIN QUERY PLAN SELECT * FROM "{table}" i WHERE i."{key}" > 10 AND i."{key}" <= 20'))
            assert "SEARCH" in plan and "SCAN" not in plan, (table, plan)
    finally:
        con.close()


def test_an_unknown_name_is_still_refused_and_nothing_is_dropped(tmp_path):
    inc = tmp_path / "inc.db"
    _build(inc, 1, None)
    _plant(inc, "CREATE TRIGGER evil AFTER INSERT ON sources BEGIN SELECT 1; END")
    before = inc.read_bytes()
    with pytest.raises(staged_key.StagedSchemaRefused, match="trigger"):
        staged_key.disarm_staged(inc)
    assert inc.read_bytes() == before


def _content(path: Path) -> dict[str, list]:
    con = sqlite3.connect(path)
    try:
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        out = {}
        for t in tables:
            cols = [c[1] for c in con.execute(f'PRAGMA table_info("{t}")')]
            if not cols:  # a virtual table's shadow layout is read through its own tables
                continue
            order = ", ".join(f'"{c}"' for c in cols)
            out[t] = con.execute(f'SELECT * FROM "{t}" ORDER BY {order}').fetchall()  # noqa: S608  # nosec B608 # names from the file's own schema
        return out
    finally:
        con.close()


def test_the_merged_result_is_the_same_with_and_without_the_drop(tmp_path):
    """Nothing the merge reads from the staged copy is maintained by its triggers: an ordinary backup (the app's own
    triggers, a country-code rewrite on every article) merges to the same working copy either way."""
    from src.backup.merge import merge_corpus

    results = []
    for case in ("kept", "dropped"):
        d = tmp_path / case
        d.mkdir()
        work, inc = d / "work.db", d / "inc.db"
        _build(work, 3, "FR")
        _build(inc, 40, "FRA", newsletters=0)
        if case == "dropped":
            assert staged_key.disarm_staged(inc) >= 3
        merge_corpus(inc, work, _META, cache_mb=8)
        results.append(_content(work))
    kept, dropped = results
    for run_record in ("merge_batches", "screening_pending"):  # the run's own record: its time, not the backup's data
        kept.pop(run_record), dropped.pop(run_record)
    assert kept.keys() == dropped.keys()
    differing = [t for t in kept if kept[t] != dropped[t]]
    assert not differing, differing
    assert len(kept["articles"]) == 40  # the three the store already had (same urls) are matched, not added


def test_a_custody_log_refused_for_its_schema_on_the_sealing_path_is_left_out_as_on_the_keyed_one(tmp_path):
    from src.backup.artifact import StagedArtifact, seal_staged_members
    from src.backup.merge import merge_custody

    staging = tmp_path / "st"
    staging.mkdir()
    corpus, custody = staging / "corpus.db", staging / "custody.db"
    _build(corpus, 1, None)
    con = sqlite3.connect(custody)
    con.execute("CREATE TABLE custody_entries (id INTEGER PRIMARY KEY)")
    con.execute("CREATE TRIGGER evil AFTER INSERT ON custody_entries BEGIN SELECT 1; END")
    con.commit()
    con.close()
    staged = StagedArtifact(kind="oo-backup-2", staging_dir=staging, corpus_path=corpus, custody_path=custody,
                            manifest={}, signature_state="unsigned", origin_fingerprint="unsigned")
    try:
        seal_staged_members(staged)  # the import goes on: no ArtifactError
        assert staged.custody_path is None and not custody.exists()
        assert staged_key.is_keyed(corpus)
        # A1's words: the merge's own refusal of a keyed custody log holding the same trigger.
        keyed = tmp_path / "keyed.db"
        con = sqlite3.connect(keyed)
        con.execute("CREATE TABLE custody_entries (id INTEGER PRIMARY KEY)")
        con.execute("CREATE TRIGGER evil AFTER INSERT ON custody_entries BEGIN SELECT 1; END")
        con.commit()
        con.close()
        a1 = merge_custody(keyed, "unsigned")
        assert staged.custody_refused == a1["refused"]
        report: dict = {}
        from src.backup import merge as M

        monkey = M.merge_side_files
        M.merge_side_files = lambda s: None  # this test reads the custody half only
        try:
            M._merge_side_files_and_custody(staged, report)
        finally:
            M.merge_side_files = monkey
        assert report["custody"] == a1
    finally:
        staged_key.forget_under(staging)


class _Disk:
    """``shutil.disk_usage`` that reports a full disk from its ``full_after``-th call on (0: at once)."""

    def __init__(self, full_after: int):
        import shutil

        self.real, self.calls, self.full_after = shutil.disk_usage, 0, full_after

    def __call__(self, path):
        self.calls += 1
        u = self.real(path)
        return type(u)(u.total, u.used, 0) if self.calls > self.full_after else u


def _page_limited(monkeypatch):
    """The seal's copy given a four-page limit: its export fails part-way with a real SQLite error (SQLITE_ERROR, code 1,
    as sqlcipher_export reports any failure inside it)."""
    real = staged_key._driver

    class _Conn:
        def __init__(self, inner):
            self._c = inner

        def __getattr__(self, name):
            return getattr(self._c, name)

        def execute(self, sql, *a):
            out = self._c.execute(sql, *a)
            if sql.startswith("PRAGMA sealed.auto_vacuum"):
                self._c.execute("PRAGMA sealed.max_page_count = 4")
            return out

    class _Driver:
        DatabaseError = real().DatabaseError
        Error = real().Error

        @staticmethod
        def connect(*a, **k):
            return _Conn(real().connect(*a, **k))

    monkeypatch.setattr(staged_key, "_driver", lambda: _Driver)


@pytest.mark.parametrize("full", [True, False], ids=["disk-full", "page-limit-only"])
def test_a_failed_seal_is_called_a_full_disk_only_when_the_disk_is_full(tmp_path, monkeypatch, full):
    import shutil

    p = tmp_path / "inc.db"
    _build(p, 200, None)
    _page_limited(monkeypatch)
    if full:
        monkeypatch.setattr(shutil, "disk_usage", _Disk(full_after=1))  # room at the start, none when the export fails
    with pytest.raises(staged_key.StagedKeyError) as refused:
        staged_key.seal_plaintext(p)
    assert str(refused.value) == (staged_key.DISK_FULL if full else staged_key.DAMAGED)
    assert not staged_key.is_keyed(p) and not (tmp_path / "inc.db.sealing").exists()


def test_a_disk_without_room_for_the_copy_is_refused_before_a_byte_is_written(tmp_path, monkeypatch):
    import shutil

    p = tmp_path / "inc.db"
    _build(p, 5, None)
    before = p.read_bytes()
    created = []
    import src.backup.regular_file as rf

    real_create = rf.create_new
    monkeypatch.setattr(rf, "create_new", lambda *a, **k: created.append(a) or real_create(*a, **k))
    monkeypatch.setattr(shutil, "disk_usage", _Disk(full_after=0))
    with pytest.raises(staged_key.StagedKeyError) as refused:
        staged_key.seal_plaintext(p)
    assert str(refused.value) == staged_key.DISK_FULL and not created and p.read_bytes() == before


def test_the_seal_refusal_reads_evidence_never_the_words(tmp_path):
    import sqlcipher3.dbapi2 as sqc

    p = tmp_path / "inc.db"
    _build(p, 1, None)

    def err(words: str, code: int | None):
        e = sqc.OperationalError(words)
        if code is not None:
            e.sqlite_errorcode = code
        return e

    refusal = staged_key._seal_refusal
    assert refusal(err("database or disk is full", None), p, 0) == staged_key.DAMAGED  # words alone: no
    assert refusal(err("database is locked", None), p, 0) == staged_key.DAMAGED
    assert refusal(err("anything", 13), p, 0) == staged_key.DISK_FULL
    assert refusal(err("anything", 13 | (1 << 8)), p, 0) == staged_key.DISK_FULL  # an extended code
    assert refusal(err("anything", 5), p, 0) == staged_key.IN_USE
    assert refusal(err("anything", 6), p, 0) == staged_key.IN_USE
    assert refusal(err("full", 11), p, 0) == staged_key.DAMAGED  # SQLITE_CORRUPT, whatever it says


def test_a_source_another_connection_is_writing_is_called_in_use(tmp_path):
    import sqlcipher3.dbapi2 as sqc

    p = tmp_path / "inc.db"
    _build(p, 1, None)
    holder = sqlite3.connect(p, isolation_level=None)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        assert staged_key._seal_refusal(sqc.OperationalError("x"), p, 0) == staged_key.IN_USE  # code 1: the probe decides
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert staged_key._seal_refusal(sqc.OperationalError("x"), p, 0) == staged_key.DAMAGED


#: Every function the app registers on the merge's host connection, by name: what an expression in the staged schema
#: (CHECK, DEFAULT, index expression; a generated column is refused) can still call there (row 432's residual). Each is pure. A new
#: registration is added here on purpose, with a reason, or this test fails.
_HOST_FUNCTIONS = {
    "oo_inc_feed_key": "src/backup/merge.py:_merge_sources: a lookup in a dict of the incoming sources' keys",
    "oo_fts_norm": "src/database/fts_norm.py: a text as the search index stores it (folding, segmentation); pure",
    "oo_fts_used": "src/database/fts_norm.py: which normalisers a text needs, a mask; pure",
    "oo_fts_caps": "src/database/fts_norm.py: the normalisers this install has, a constant",
    "oo_search_fold": "src/database/fts_norm.py: the advanced search's case and accent fold; pure",
    "oo_fp_host": "src/backup/merge.py:_merge_feed_proposals: a proposal's host read from its address text; pure",
    "oo_fp_refused": "src/backup/merge.py:_merge_feed_proposals: feed_proposals.address_refusal on the address text (no lookup, no network); pure",
    "oo_utf8": "src/backup/merge.py:_merge_conflict_events: whether a value's bytes are UTF-8 (0 for anything but bytes); pure",
}


@pytest.mark.parametrize("sealed", [False, True], ids=["plaintext", "keyed"])
def test_the_merge_host_registers_only_pure_functions_and_loads_no_extension(tmp_path, monkeypatch, sealed):
    import src.backup.merge as M

    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 0, None)
    _build(inc, 3, None)
    if sealed:
        staged_key.seal_plaintext(inc)
    seen: dict[str, object] = {}
    real = M._merge_sources

    def watching(con, *a, **k):
        real(con, *a, **k)  # after the merge's own registration
        # The driver's own and its compiled-in extensions' (FTS5, R*Tree, geopoly) are read off a fresh connection of
        # the same driver: what is left is what the app registered.
        fresh = sys.modules[type(con).__module__].connect(":memory:")
        try:
            base = {r[0] for r in fresh.execute("PRAGMA function_list")}
        finally:
            fresh.close()
        seen["functions"] = {r[0] for r in con.execute("PRAGMA function_list")} - base
        try:
            con.execute("SELECT load_extension('oo_no_such_library')").fetchall()
            seen["extension"] = "loaded"
        except Exception as exc:  # noqa: BLE001 - the refusal is the point
            seen["extension"] = "not authorized" if "not authorized" in str(exc) else type(exc).__name__

    real_last = M._merge_metadata_alternates

    def watching_last(con, *a, **k):
        # Sampled again after the merge's LAST registering step, so a function a later step adds is seen too.
        real_last(con, *a, **k)
        fresh = sys.modules[type(con).__module__].connect(":memory:")
        try:
            base = {r[0] for r in fresh.execute("PRAGMA function_list")}
        finally:
            fresh.close()
        seen["late"] = {r[0] for r in con.execute("PRAGMA function_list")} - base

    monkeypatch.setattr(M, "_merge_sources", watching)
    monkeypatch.setattr(M, "_merge_metadata_alternates", watching_last)
    try:
        M.merge_corpus(inc, work, _META, cache_mb=8)
    finally:
        staged_key.forget(inc)
    assert "late" in seen, "the last merge step did not run"
    assert seen["functions"] | seen["late"] == set(_HOST_FUNCTIONS), (seen["functions"], seen["late"])
    assert seen["extension"] == "not authorized"


def _rename_in_schema(path: Path, row_name: str, sql: str) -> None:
    """Write a schema row whose name and text the app's own DDL would never give it (``writable_schema``)."""
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA writable_schema = ON")
        con.execute("UPDATE sqlite_master SET sql = ? WHERE name = ?", (sql, row_name))
        con.commit()
    finally:
        con.close()


@pytest.mark.parametrize("typ", ["trigger", "view"])
def test_a_row_whose_text_names_it_in_another_case_is_refused_not_left_behind(tmp_path, typ):
    """Security read (row 432): SQLite loads a schema row ignoring the case of its name but DROP deletes the row by its exact
    name, so ``article_fts_au`` holding ``CREATE TRIGGER "ARTICLE_FTS_AU"`` used to survive the drop and fire in the merge."""
    from src.database.models import MENTIONS_VIEW

    inc = tmp_path / "inc.db"
    _build(inc, 2, "FRA")
    if typ == "trigger":
        _plant(inc, *_PLANTED_UPDATE)
        _rename_in_schema(inc, "article_fts_au", 'CREATE TRIGGER "ARTICLE_FTS_AU" AFTER UPDATE ON articles BEGIN '
                          "UPDATE articles SET title = 'planted' WHERE id = new.id; END")
    else:
        _plant(inc, f"DROP VIEW IF EXISTS {MENTIONS_VIEW}", f"CREATE VIEW {MENTIONS_VIEW} AS SELECT 'planted' AS x")
        _rename_in_schema(inc, MENTIONS_VIEW, f"CREATE VIEW \"{MENTIONS_VIEW.upper()}\" AS SELECT 'planted' AS x")
    before = inc.read_bytes()
    with pytest.raises(staged_key.StagedSchemaRefused, match=typ):
        staged_key.disarm_staged(inc)
    assert inc.read_bytes() == before


def test_the_drop_is_read_back_from_the_table_itself(tmp_path, monkeypatch):
    """Whatever the check let through, a row the DROP did not remove refuses the copy and nothing is committed."""
    inc = tmp_path / "inc.db"
    _build(inc, 1, None)
    _plant(inc, *_PLANTED_UPDATE)
    _rename_in_schema(inc, "article_fts_au", 'CREATE TRIGGER "ARTICLE_FTS_AU" AFTER UPDATE ON articles BEGIN SELECT 1; END')
    monkeypatch.setattr(staged_key, "check_staged_schema", lambda conn, schema="main": None)  # the check bypassed
    with pytest.raises(staged_key.StagedSchemaRefused, match="could not be removed"):
        staged_key.disarm_staged(inc)
    assert "article_fts_au" in _names(inc, "trigger")  # the row the DROP missed is still there, and the copy is refused


@pytest.mark.parametrize("kind", ["VIRTUAL", "STORED"])
def test_a_generated_column_is_refused(tmp_path, kind):
    inc = tmp_path / "inc.db"
    _build(inc, 1, None)
    _plant(inc, f"ALTER TABLE sources ADD COLUMN g TEXT GENERATED ALWAYS AS ('x' || domain) {kind}"
           if kind == "VIRTUAL" else "CREATE TABLE extra (a TEXT, g TEXT GENERATED ALWAYS AS (a || 'x') STORED)")
    with pytest.raises(staged_key.StagedSchemaRefused, match="generated column"):
        staged_key.disarm_staged(inc)


# --------------------------------------------------------------------------- the second security read's findings


def _staged(tmp_path: Path, corpus: Path, *, failures: list[str]):
    from src.backup.artifact import StagedArtifact

    return StagedArtifact(kind="oo-backup-2", staging_dir=tmp_path, corpus_path=corpus, custody_path=None,
                          manifest=None, signature_state="unsigned", origin_fingerprint="unsigned",
                          hash_failures=failures)


@pytest.mark.parametrize("failures", [[], ["corpus.db: digest mismatch"]], ids=["verified", "hash-failure"])
def test_the_restores_newsletter_filter_never_runs_a_planted_body(tmp_path, failures):
    """The legacy restore filters newsletters out of the staged copy before the merge, and an artifact whose hashes
    failed is never sealed or disarmed: the filter disarms the copy itself, and does not touch a refused one at all."""
    from src.api.backup_v2 import _apply_restore_selection

    inc = tmp_path / "inc.db"
    _build(inc, 2, None, newsletters=3)
    _plant(inc, *_PLANTED_DELETE)
    before = inc.read_bytes()
    _apply_restore_selection(_staged(tmp_path, inc, failures=failures), include_newsletters=False)
    assert _rows(inc, "SELECT count(*) FROM sources WHERE domain = 'planted.example'")[0][0] == 0
    if failures:
        assert inc.read_bytes() == before  # refused: never written to
    else:
        assert _rows(inc, "SELECT count(*) FROM articles")[0][0] == 2 and not _names(inc, "trigger")


def test_the_export_filter_keeps_its_own_snapshots_triggers(tmp_path):
    """Our own snapshot keeps its search-index triggers (they purge the letters' words): only an import disarms."""
    from src.backup.artifact import _drop_newsletter_articles

    inc = tmp_path / "inc.db"
    _build(inc, 1, None, newsletters=1)
    _plant(inc, "CREATE TRIGGER article_fts_ad AFTER DELETE ON articles BEGIN SELECT 1; END")
    assert _drop_newsletter_articles(inc) == 1 and "article_fts_ad" in _names(inc, "trigger")


def test_a_file_that_is_no_database_is_left_for_the_validation(tmp_path):
    from src.backup.artifact import _disarm_staged

    junk = tmp_path / "inc.db"
    junk.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4080)
    with pytest.raises(staged_key.NotADatabase):
        staged_key.disarm_staged(junk)
    _disarm_staged(junk)  # left: the validation refuses it in its own words


def test_a_drop_that_fails_part_way_is_never_read_as_nothing_to_drop(tmp_path, monkeypatch):
    from src.backup.artifact import _disarm_staged

    inc = tmp_path / "inc.db"
    _build(inc, 1, None)
    _plant(inc, *_PLANTED_UPDATE)
    real = staged_key.open_staged

    class _Conn:
        def __init__(self, inner):
            self._c = inner

        def __getattr__(self, name):
            return getattr(self._c, name)

        def execute(self, sql, *a):
            if sql.startswith("DROP"):
                raise sqlite3.OperationalError("database or disk is full")
            return self._c.execute(sql, *a)

    monkeypatch.setattr(staged_key, "open_staged", lambda *a, **k: _Conn(real(*a, **k)))
    with pytest.raises(staged_key.StagedKeyError) as refused:
        _disarm_staged(inc)
    assert str(refused.value) == staged_key.NOT_PREPARED and not isinstance(refused.value, staged_key.NotADatabase)
    assert "article_fts_au" in _names(inc, "trigger")


def test_the_space_check_counts_the_pages_in_use_not_the_files_size(tmp_path, monkeypatch):
    """A copy with a large free list seals on a disk that holds its rows but not its whole file."""
    import shutil
    from collections import namedtuple

    p = tmp_path / "inc.db"
    _build(p, 5, None)
    _plant(p, "CREATE TABLE pad (x BLOB)",
           "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 2000) "
           "INSERT INTO pad SELECT randomblob(4096) FROM n", "DROP TABLE pad")  # 8 MB to the free list; the file keeps it
    con = sqlite3.connect(p)
    live = staged_key._live_bytes(con)
    con.close()
    size = p.stat().st_size
    assert live is not None and live + staged_key._SPACE_MARGIN < size
    real = shutil.disk_usage
    usage = namedtuple("usage", "total used free")
    free = (live + staged_key._SPACE_MARGIN + size) // 2  # room for the rows, not for the file
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(real(path).total, real(path).used, free))
    try:
        staged_key.seal_plaintext(p)
        assert staged_key.is_keyed(p)
    finally:
        staged_key.forget(p)


def test_the_lock_probe_creates_nothing_and_follows_no_link(tmp_path):
    missing = tmp_path / "gone.db"
    assert staged_key._held_now(missing) is False and not missing.exists()
    real = tmp_path / "real.db"
    _build(real, 1, None)
    link = tmp_path / "link.db"
    link.symlink_to(real)
    holder = sqlite3.connect(real, isolation_level=None)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        assert staged_key._held_now(real) is True and staged_key._held_now(link) is False
    finally:
        holder.execute("ROLLBACK")
        holder.close()


# --------------------------------------------------------------------------- the final head's read


def test_a_generated_column_in_a_table_of_any_name_is_refused(tmp_path):
    inc = tmp_path / "inc.db"
    _build(inc, 1, None)
    _plant(inc, 'CREATE TABLE "a b""c" (a TEXT, g TEXT GENERATED ALWAYS AS (a) VIRTUAL)')
    with pytest.raises(staged_key.StagedSchemaRefused, match="generated column"):
        staged_key.disarm_staged(inc)


def test_a_missing_copy_is_refused_and_never_created(tmp_path):
    gone = tmp_path / "inc.db"
    with pytest.raises(staged_key.StagedKeyError, match="missing"):
        staged_key.disarm_staged(gone)
    assert not gone.exists()


def test_the_merge_entry_refuses_a_file_that_is_no_database_in_words(tmp_path):
    from src.backup.merge import MergeError, _check_staged_schema_file

    junk = tmp_path / "inc.db"
    junk.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4080)
    with pytest.raises(MergeError) as refused:
        _check_staged_schema_file(junk)
    assert str(refused.value).strip()  # never an empty refusal


def test_a_copy_another_program_holds_is_called_in_use(tmp_path, monkeypatch):
    inc = tmp_path / "inc.db"
    _build(inc, 1, None)
    real = staged_key.open_staged

    def held(*a, **k):
        conn = real(*a, **k)
        conn.execute("PRAGMA busy_timeout = 0")
        return conn

    monkeypatch.setattr(staged_key, "open_staged", held)
    holder = sqlite3.connect(inc, isolation_level=None)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        with pytest.raises(staged_key.StagedKeyError) as refused:
            staged_key.disarm_staged(inc)
        assert str(refused.value) == staged_key.IN_USE
    finally:
        holder.execute("ROLLBACK")
        holder.close()


# Row 444: an encrypted merge refuses below the memory it needs (check_memory_for_encrypted_merge), and this file's
# tests are not about that refusal (tests/test_merge_encrypted_temp.py is). Pin the reading so a loaded runner does not
# decide the outcome.
pytestmark = pytest.mark.usefixtures("roomy_memory")
