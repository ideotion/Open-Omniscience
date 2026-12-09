"""Row 827: the merge refreshes the WORKING COPY's planner statistics once per merge.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

During the maintainer's mass import the merge into a large working copy ran with the statistics the live file had when
it was copied (a K > 1 group then merges item after item into that same copy). Row 826 fixed the join order of the one
statement that went quadratic; row 827 keeps the statistics true for the others: ``PRAGMA analysis_limit`` then
``PRAGMA main.optimize(0x10002)`` on the merge's own connection, before ``inc`` is attached. These tests pin

  (a) it runs once per merge, on the working copy, and never sees another file;
  (b) it runs once, with ``analysis_limit`` set on the same connection before optimize, on the plain and the keyed
      engine (``analysis_limit`` caps sampling, not reading: a re-analysed table's indexes are read in full, so no
      wall-clock bound is claimed beyond a generous safety one);
  (c) a stats-dependent join of the merge's shape (row 826's old one) scans the local table under stale statistics and
      searches it through ``idx_article_hash`` after the refresh;
  (d) a failure of the refresh never fails the merge (logged, journalled, the merge goes on);
  (e) a Stop interrupts the refresh, the journal says ``stopped`` and the merge stops at its own check;
  (f) the refresh's statistics writes stay out of the working copy's write set, so the scoped checkpoint check is
      still chosen when it was before.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

pytest.importorskip("sqlalchemy")

from sqlalchemy.orm import sessionmaker  # noqa: E402

from src.backup import merge as merge_mod  # noqa: E402
from src.backup.merge import merge_corpus  # noqa: E402
from src.database.models import Article, Base, Source  # noqa: E402
from tests._app_engine import app_sqlite_engine  # noqa: E402

_BATCH_META = {
    "artifact_kind": "oo-backup-2",
    "origin_fingerprint": "test",
    "app_version": "0.3.0",
    "alembic_rev": "head",
    "manifest": None,
}

#: The join whose order the planner chooses from the statistics: row 826's old tally statement, reduced to its join.
_STATS_DEPENDENT_JOIN = (
    "SELECT m.id FROM inc.articles i JOIN main.articles m ON m.hash = i.hash WHERE i.id > 0 AND i.id <= 5000"
)


def _corpus(path: Path, *, articles: int, first_hash: int = 0) -> None:
    con = sqlite3.connect(path)  # INCREMENTAL auto-vacuum, as the app creates a store (row 834 scopes only that kind)
    con.execute("PRAGMA auto_vacuum = 2")
    con.execute("CREATE TABLE _init (x)")
    con.execute("DROP TABLE _init")
    con.close()
    engine = app_sqlite_engine(path, future=True)
    Base.metadata.create_all(engine)
    now = datetime.now(UTC)
    with sessionmaker(bind=engine, future=True)() as s:
        src = Source(name="Wire", domain="wire.example")
        s.add(src)
        s.flush()
        for i in range(first_hash, first_hash + articles):
            s.add(Article(
                url=f"https://wire.example/{i}", canonical_url=f"https://wire.example/{i}",
                source_id=src.id, title=f"t{i}", content=f"body {i}", hash=f"h{i:08d}",
                language="en", created_at=now,
            ))
        s.commit()
    engine.dispose()


def _engines() -> list[str]:
    out = ["sqlite3"]
    try:
        import sqlcipher3  # noqa: F401
    except ImportError:
        return out
    return [*out, "sqlcipher3"]


def _open(engine: str, path: Path):  # noqa: ANN202
    if engine == "sqlite3":
        con = sqlite3.connect(path)
    else:
        import sqlcipher3

        con = sqlcipher3.connect(str(path))
        con.execute("PRAGMA key='row827-test-key'")
    con.isolation_level = None
    return con


def _stale_store(engine: str, path: Path, rows: int) -> None:
    """``articles`` analysed at 10 rows, then grown to ``rows``: the statistics a copied working file carries."""
    con = _open(engine, path)
    con.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, content TEXT, hash TEXT, published_at TEXT)")
    con.execute("CREATE UNIQUE INDEX idx_article_hash ON articles (hash)")
    con.executemany("INSERT INTO articles (content, hash) VALUES (?, ?)", [("x" * 50, f"h{i}") for i in range(10)])
    con.execute("ANALYZE")
    con.execute("BEGIN")
    con.executemany("INSERT INTO articles (content, hash) VALUES (?, ?)", [("x" * 50, f"h{i}") for i in range(10, rows)])
    con.execute("COMMIT")
    con.close()


def _incoming(engine: str, path: Path, rows: int) -> None:
    """A staged copy with no statistics, as a backup's corpus arrives."""
    con = _open(engine, path)
    con.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, content TEXT, hash TEXT, published_at TEXT)")
    con.execute("CREATE UNIQUE INDEX idx_article_hash ON articles (hash)")
    con.execute("BEGIN")
    con.executemany("INSERT INTO articles (content, hash) VALUES (?, ?)", [("y", f"h{i * 7}") for i in range(rows)])
    con.execute("COMMIT")
    con.close()


def _stat1(con) -> list[tuple]:  # noqa: ANN001
    return [tuple(r) for r in con.execute("SELECT tbl, idx, stat FROM main.sqlite_stat1 ORDER BY tbl, idx")]


# --------------------------------------------------------------------------- #
#  (a) once per merge, on the working copy only
# --------------------------------------------------------------------------- #
def test_it_runs_once_per_merge_on_the_working_copy_only(tmp_path, monkeypatch) -> None:
    seen: list[list[tuple[str, str]]] = []
    real = merge_mod._refresh_working_copy_stats

    in_tx: list[bool] = []

    def spy(con, should_stop=None):  # noqa: ANN001, ANN202
        seen.append([(str(r[1]), str(r[2])) for r in con.execute("PRAGMA database_list")])
        in_tx.append(bool(con.in_transaction))
        return real(con, should_stop)

    monkeypatch.setattr(merge_mod, "_refresh_working_copy_stats", spy)
    working, first, second = tmp_path / "w.db", tmp_path / "s1.db", tmp_path / "s2.db"
    _corpus(working, articles=3)
    _corpus(first, articles=3, first_hash=100)
    _corpus(second, articles=3, first_hash=200)

    merge_corpus(first, working, _BATCH_META)
    merge_corpus(second, working, _BATCH_META)  # a K > 1 group: the same working copy, a second merge

    assert len(seen) == 2, "one refresh per merge"
    assert in_tx == [True, True], "inside the merge's own transaction, so a merge that fails rolls the statistics back too"
    from src.backup.sqlite_backup import live_db_path

    for schemas, staged in zip(seen, (first, second), strict=True):
        named = {name: file for name, file in schemas if file}
        assert set(named) == {"main", "inc"}, schemas
        assert Path(named["main"]).resolve() == working.resolve()
        assert Path(named["inc"]).resolve() == staged.resolve()
        assert Path(live_db_path()).resolve() not in {Path(f).resolve() for f in named.values()}


def test_it_runs_after_the_last_refusing_step_and_before_the_first_writing_one() -> None:
    """A refused restore writes nothing (tests/test_country_codes_no_inc_write_row439.py pins the bytes): the refresh follows the
    country-code plan, the last check that can refuse before any step writes, and that plan is the first step."""
    steps = merge_mod._merge_steps()
    assert steps[merge_mod._LAST_REFUSING_STEP_AT - 1][1] is merge_mod._normalise_country_codes
    assert merge_mod._LAST_REFUSING_STEP_AT == 1


def _make_articles_stale(working: Path) -> None:
    con = sqlite3.connect(working)
    con.execute("ANALYZE")
    # Every index of the table says one row, as after an ANALYZE taken when the table was that small (SQLite reads the
    # table's size from its indexes' rows, so one stale row among fresh ones would not be stale at all).
    for idx, stat in con.execute("SELECT idx, stat FROM sqlite_stat1 WHERE tbl = 'articles'").fetchall():
        con.execute(
            "UPDATE sqlite_stat1 SET stat = ? WHERE tbl = 'articles' AND idx IS ?",
            (" ".join("1" for p in stat.split() if p.isdigit()), idx),
        )
    con.commit()
    stale = con.execute("SELECT stat FROM sqlite_stat1 WHERE tbl = 'articles' AND idx = 'idx_article_hash'").fetchone()
    con.close()
    assert stale == ("1 1",), "the premise: the working copy's statistics say articles holds one row"


def test_a_merge_leaves_the_working_copy_with_fresh_statistics(tmp_path) -> None:
    """End to end: a working copy whose ``sqlite_stat1`` says ``articles`` holds 1 row is re-analysed by the merge."""
    working, staged = tmp_path / "w.db", tmp_path / "s.db"
    _corpus(working, articles=400)
    _corpus(staged, articles=2, first_hash=1000)
    _make_articles_stale(working)

    merge_corpus(staged, working, _BATCH_META)

    con = sqlite3.connect(working)
    try:
        stat = con.execute("SELECT stat FROM sqlite_stat1 WHERE tbl = 'articles' AND idx = 'idx_article_hash'").fetchone()
    finally:
        con.close()
    assert stat is not None and int(stat[0].split()[0]) >= 400, stat


# --------------------------------------------------------------------------- #
#  (b) once, the limit set first on the same connection
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("engine", _engines())
def test_it_runs_once_with_the_limit_set_first_on_the_same_connection(tmp_path, engine) -> None:
    path = tmp_path / f"big-{engine}.db"
    _stale_store(engine, path, 200_000)
    con = _open(engine, path)
    traced: list[str] = []
    con.set_trace_callback(traced.append)
    try:
        t0 = time.monotonic()
        out = merge_mod._refresh_working_copy_stats(con)
        wall = time.monotonic() - t0
        stats = _stat1(con)
    finally:
        con.close()

    assert out["state"] == "refreshed", out
    assert isinstance(out["seconds"], float)
    pragmas = [s.strip().lower() for s in traced if s.strip().lower().startswith("pragma")]
    limit_at = next(i for i, s in enumerate(pragmas) if s.startswith("pragma analysis_limit="))
    optimize_at = next(i for i, s in enumerate(pragmas) if "optimize" in s)
    assert limit_at < optimize_at, pragmas
    assert int(pragmas[limit_at].split("=")[1]) > 0, "0 means unlimited to SQLite"
    assert "main.optimize(0x10002)" in pragmas[optimize_at], "a fresh connection's plain optimize checks no table"
    assert sum("optimize" in p for p in pragmas) == 1, pragmas
    # A safety bound only, not a cost claim: analysis_limit caps sampling, and a re-analysed table's indexes are read in full.
    assert wall < 60.0, wall
    assert ("articles", "idx_article_hash", "200000 1") in stats, stats


# --------------------------------------------------------------------------- #
#  (c) the planner then uses the index
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("engine", _engines())
def test_the_stats_dependent_join_searches_the_local_table_after_the_refresh(tmp_path, engine) -> None:
    working, staged = tmp_path / f"w-{engine}.db", tmp_path / f"s-{engine}.db"
    _stale_store(engine, working, 50_000)
    _incoming(engine, staged, 25_000)

    def plan(con) -> list[str]:  # noqa: ANN001
        return [str(r[-1]) for r in con.execute("EXPLAIN QUERY PLAN " + _STATS_DEPENDENT_JOIN)]

    def attach(con) -> None:  # noqa: ANN001
        if engine == "sqlite3":
            con.execute("ATTACH DATABASE ? AS inc", (str(staged),))
        else:
            con.execute("ATTACH DATABASE ? AS inc KEY 'row827-test-key'", (str(staged),))

    con = _open(engine, working)
    try:
        attach(con)
        before = plan(con)
    finally:
        con.close()
    assert any(p.startswith("SCAN m") for p in before), f"the premise: stale statistics scan the local table {before}"

    con = _open(engine, working)
    try:
        merge_mod._refresh_working_copy_stats(con)  # as the merge runs it: before inc is attached
        attach(con)
        after = plan(con)
    finally:
        con.close()
    assert not any(p.startswith("SCAN m") for p in after), after
    assert any(p.startswith("SEARCH m USING") and "idx_article_hash" in p for p in after), after


# --------------------------------------------------------------------------- #
#  (d) a failure never fails the merge
# --------------------------------------------------------------------------- #
def test_a_failed_refresh_is_journalled_and_the_merge_goes_on(tmp_path, monkeypatch) -> None:
    import src.config.power_profiles as pp
    from src.backup import runlog

    def boom() -> int:
        raise RuntimeError("no limit today")

    journal: list[tuple[str, dict]] = []
    real_milestone = runlog.milestone

    def spy_milestone(ev, *a, **kw):  # noqa: ANN001, ANN202
        journal.append((ev, dict(kw)))
        return real_milestone(ev, *a, **kw)

    monkeypatch.setattr(pp, "fts_analysis_limit", boom)
    monkeypatch.setattr(runlog, "milestone", spy_milestone)
    working, staged = tmp_path / "w.db", tmp_path / "s.db"
    _corpus(working, articles=2)
    _corpus(staged, articles=3, first_hash=100)

    counts, batch_id = merge_corpus(staged, working, _BATCH_META)

    assert batch_id and counts["articles"]["new"] == 3, counts
    refresh = [kw for ev, kw in journal if ev == "merge_stats_refresh"]
    assert len(refresh) == 1 and refresh[0]["state"] == "failed" and refresh[0]["error"] == "RuntimeError", refresh
    assert isinstance(refresh[0]["seconds"], float)


def test_a_failure_inside_optimize_leaves_no_transaction_open() -> None:
    """optimize runs its ANALYZE in an implicit transaction; a failure must not leave it for the merge's BEGIN IMMEDIATE."""
    real = sqlite3.connect(":memory:")
    real.isolation_level = None

    class _Breaks:
        @property
        def in_transaction(self) -> bool:
            return real.in_transaction

        def execute(self, sql: str, *a):  # noqa: ANN002, ANN202
            if "optimize" in sql:
                raise sqlite3.OperationalError("database is locked")
            return real.execute(sql, *a)

    con = _Breaks()
    out = merge_mod._refresh_working_copy_stats(con)
    assert out["state"] == "failed" and out["error"] == "OperationalError", out
    assert not real.in_transaction
    real.execute("BEGIN IMMEDIATE")  # the merge's next statement
    real.execute("ROLLBACK")
    real.close()


def test_an_old_library_is_skipped_and_says_why() -> None:
    real = sqlite3.connect(":memory:")

    class _Old:
        in_transaction = False

        def execute(self, sql: str, *a):  # noqa: ANN002, ANN202
            if sql == "SELECT sqlite_version()":
                return real.execute("SELECT '3.45.3'")
            raise AssertionError(f"nothing else may run on an old library: {sql}")

    out = merge_mod._refresh_working_copy_stats(_Old())
    real.close()
    assert out["state"] == "skipped" and out["reason"] == "sqlite_below_3_46", out


# --------------------------------------------------------------------------- #
#  (e) a Stop interrupts the refresh
# --------------------------------------------------------------------------- #
def test_a_stop_interrupts_the_refresh_and_is_journalled(tmp_path) -> None:
    path = tmp_path / "stale.db"
    _stale_store("sqlite3", path, 50_000)
    con = _open("sqlite3", path)
    try:
        before = _stat1(con)
        out = merge_mod._refresh_working_copy_stats(con, lambda: True)
        assert out["state"] == "stopped" and "error" not in out, out
        assert isinstance(out["seconds"], float)
        assert not con.in_transaction
        assert _stat1(con) == before, "an interrupted ANALYZE is rolled back"
        con.execute("BEGIN IMMEDIATE")  # the progress handler is gone and the connection is usable
        con.execute("SELECT count(*) FROM articles").fetchone()
        con.execute("ROLLBACK")
    finally:
        con.close()


def test_a_stop_during_the_refresh_stops_the_merge(tmp_path, monkeypatch) -> None:
    from src.backup import runlog
    from src.backup.merge import RestoreAborted

    journal: list[tuple[str, dict]] = []
    real_milestone = runlog.milestone

    def spy_milestone(ev, *a, **kw):  # noqa: ANN001, ANN202
        journal.append((ev, dict(kw)))
        return real_milestone(ev, *a, **kw)

    monkeypatch.setattr(runlog, "milestone", spy_milestone)
    working, staged = tmp_path / "w.db", tmp_path / "s.db"
    _corpus(working, articles=400)
    _corpus(staged, articles=2, first_hash=1000)
    _make_articles_stale(working)

    import sys as _sys

    def stop_inside_the_refresh() -> bool:
        # The Stop is pressed while the refresh runs: True only when asked from the refresh's own progress handler.
        return _sys._getframe(1).f_code.co_name == "_stop_tick"

    before = hashlib.sha256(working.read_bytes()).hexdigest()
    with pytest.raises(RestoreAborted) as err:
        merge_corpus(staged, working, _BATCH_META, should_stop=stop_inside_the_refresh)
    refresh = [kw for ev, kw in journal if ev == "merge_stats_refresh"]
    assert len(refresh) == 1 and refresh[0]["state"] == "stopped", refresh
    assert "keyword categories" in str(err.value), err.value
    assert hashlib.sha256(working.read_bytes()).hexdigest() == before, "a merge stopped there wrote nothing"


# --------------------------------------------------------------------------- #
#  (f) the write set and the scoped checkpoint check
# --------------------------------------------------------------------------- #
def _stat_tables(path: Path) -> set[str]:
    con = sqlite3.connect(path)
    try:
        return {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE name IN ('sqlite_stat1', 'sqlite_stat4')")}
    finally:
        con.close()


def _drop_stat_tables(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("DROP TABLE IF EXISTS sqlite_stat1")
    con.execute("DROP TABLE IF EXISTS sqlite_stat4")
    con.commit()
    con.close()


def _analyse_with_stat4(path: Path) -> None:
    """Both statistics tables, as a STAT4 build (sqlcipher3; macOS's system SQLite) leaves them after an ANALYZE."""
    sqlcipher3 = pytest.importorskip("sqlcipher3")
    con = sqlcipher3.connect(str(path))
    con.execute("ANALYZE")
    con.commit()
    con.close()


def _stat4_build() -> bool:
    try:
        import sqlcipher3
    except ImportError:
        return False
    con = sqlcipher3.connect(":memory:")
    try:
        return "ENABLE_STAT4" in {str(r[0]) for r in con.execute("PRAGMA compile_options")}
    finally:
        con.close()


#: (driver, the statistics tables the store holds before the refresh). ``stat4`` = the connection is made through the
#: encrypting driver (``sqlcipher_host``), a STAT4 build, which is what CI's macOS shard had through its system SQLite.
_STATS_CASES = [
    ("plain", "none"), ("plain", "stat1"), ("stat4", "none"), ("stat4", "stat1"), ("stat4", "both"),
]


def _prepare(path: Path, before: str) -> None:
    if before == "none":
        _drop_stat_tables(path)
    elif before == "both":
        _analyse_with_stat4(path)
        _make_articles_stale_keeping(path)


def _make_articles_stale_keeping(path: Path) -> None:
    """Grow ``articles`` tenfold past what both statistics tables say, so the refresh re-analyses it."""
    con = sqlite3.connect(path)
    con.execute("BEGIN")
    con.executemany(
        "INSERT INTO articles (content, hash) VALUES (?, ?)", [("x" * 50, f"g{i}") for i in range(200_000)]
    )
    con.execute("COMMIT")
    con.close()


@pytest.fixture
def holders_told(monkeypatch):
    """Where /proc/locks is absent (macOS, Windows) the recorder cannot tell whether another process holds the file and
    rightly makes every set unknown ("holders_unknown": CI's macOS shard). These tests pin what the recorder sees within
    this process, so they take "no other holder" as told on every system, as tests/test_import_scoped_file_check.py does;
    on Linux the real reader runs."""
    if not Path("/proc/locks").exists():
        import src.database.connect as c

        monkeypatch.setattr(c, "_another_process_holds", lambda _p: False)


_WHY: dict[str, str | None] = {}


def _refresh_watched(path: Path, driver: str, *, write_first: str | None = None) -> tuple[set[str] | None, set[str] | None, dict]:
    from src.database.connect import connect as db_connect
    from src.database.connect import unknown_reason, unwatch_writes, watch_writes, watched_writes

    unwatch_writes(path)
    watch_writes(path)
    try:
        con = db_connect(path, check_same_thread=False, sqlcipher_host=(driver == "stat4"))
        try:
            if write_first:
                con.execute(write_first)
                con.commit()
            before = watched_writes(path)
            out = merge_mod._refresh_working_copy_stats(con)
            after = watched_writes(path)
            _WHY[str(path)] = unknown_reason(path)  # the first cause of a "*", named in the assertion messages below
        finally:
            con.close()
    finally:
        unwatch_writes(path)
    return before, after, out


@pytest.mark.parametrize(("driver", "stats_before"), _STATS_CASES)
def test_the_refresh_alone_records_only_the_statistics_tables_it_creates(tmp_path, holders_told, driver, stats_before) -> None:
    if driver == "stat4" and not _stat4_build():
        pytest.skip("no STAT4 build of the encrypting driver here")
    path = tmp_path / "stale.db"
    _stale_store("sqlite3", path, 20_000)
    _prepare(path, stats_before)
    had = _stat_tables(path)
    _, got, out = _refresh_watched(path, driver)
    made = _stat_tables(path) - had

    assert out["state"] == "refreshed", out
    why = _WHY.get(str(path))
    assert got is not None and "*" not in got, f"{got}; first unknown: {why}"
    assert got == (({"sqlite_master"} | made) if made else set()), (got, made, why)
    if driver == "stat4" and stats_before != "both":
        assert "sqlite_stat4" in made, "the premise: a STAT4 build creates sqlite_stat4 on its first analysis here"
    if stats_before == "none":
        assert "sqlite_stat1" in made, "the premise: a store never analysed gets sqlite_stat1"
    if stats_before == "both" or (driver == "plain" and stats_before == "stat1"):
        assert got == set(), "a store that already has its statistics tables: nothing recorded, as before"


def test_a_create_table_of_any_other_name_inside_the_allowance_is_unknown(tmp_path, holders_told) -> None:
    from src.database.connect import connect as db_connect
    from src.database.connect import (
        planner_stats_refresh_unrecorded,
        unknown_reason,
        unwatch_writes,
        watch_writes,
        watched_writes,
    )

    path = tmp_path / "w.db"
    _stale_store("sqlite3", path, 100)
    unwatch_writes(path)
    watch_writes(path)
    try:
        con = db_connect(path, check_same_thread=False)
        try:
            with planner_stats_refresh_unrecorded(con):
                con.execute("CREATE TABLE stat1_lookalike (x)")
            con.commit()
            got = watched_writes(path)
            why = unknown_reason(path)
        finally:
            con.close()
    finally:
        unwatch_writes(path)
    assert got is not None and "*" in got, got
    assert why is not None and why.startswith("SQLITE_CREATE_TABLE('stat1_lookalike'"), why


@pytest.mark.parametrize(("driver", "stats_before"), _STATS_CASES)
def test_the_scoped_check_is_still_picked_after_writes_and_a_refresh(tmp_path, holders_told, driver, stats_before) -> None:
    """A working copy written row by row, then refreshed: the scoped check is chosen, on every build and statistics state."""
    if driver == "stat4" and not _stat4_build():
        pytest.skip("no STAT4 build of the encrypting driver here")
    path = tmp_path / "w.db"
    _corpus(path, articles=400)
    if stats_before == "both":
        _analyse_with_stat4(path)
    if stats_before != "none":
        _make_articles_stale(path)
    else:
        _drop_stat_tables(path)
    had = _stat_tables(path)
    before, after, out = _refresh_watched(path, driver, write_first="UPDATE articles SET title = title || '.' WHERE id <= 3")
    made = _stat_tables(path) - had

    assert out["state"] == "refreshed", out
    why = _WHY.get(str(path))
    assert before == {"articles"}, f"{before}; first unknown: {why}"
    assert after == before | (({"sqlite_master"} | made) if made else set()), (after, made, why)
    v = merge_mod.verify_file(path, write_set=after, full=False)
    assert v["file_check"] == "scoped" and v["file_ok"], v


def test_the_scoped_check_always_reads_the_schema_and_the_statistics_tables(tmp_path) -> None:
    path = tmp_path / "w.db"
    _corpus(path, articles=20)
    con = sqlite3.connect(path)
    con.execute("ANALYZE")
    con.commit()
    try:
        qc, _ = merge_mod._scoped_check_tables(con, {"articles"})
    finally:
        con.close()
    assert {"sqlite_master", "sqlite_stat1", "articles"} <= set(qc), qc


def test_a_merge_records_the_same_write_set_with_and_without_the_refresh(tmp_path, monkeypatch) -> None:
    """The refresh adds nothing to a merge's write set. (A merge's set holds "*" whatever row 827 does: every ATTACH,
    the merge's own of the staged copy included, makes the set unknown, so a real merge always takes the whole-file
    check (row 834, maintainer 2026-12-09; pinned in tests/test_recorder_hardening_row834.py).)"""
    from src.database.connect import unwatch_writes, watch_writes, watched_writes

    def merged_write_set(name: str) -> set[str] | None:
        working, staged = tmp_path / f"w-{name}.db", tmp_path / f"s-{name}.db"
        _corpus(working, articles=400)
        _corpus(staged, articles=3, first_hash=1000)
        _make_articles_stale(working)
        unwatch_writes(working)
        watch_writes(working)
        try:
            merge_corpus(staged, working, _BATCH_META)
            return watched_writes(working)
        finally:
            unwatch_writes(working)

    with_refresh = merged_write_set("with")
    monkeypatch.setattr(merge_mod, "_refresh_working_copy_stats", lambda con, should_stop=None: {})
    without = merged_write_set("without")
    assert with_refresh == without, (with_refresh ^ (without or set()))


def test_inside_a_transaction_a_failure_rolls_back_to_its_savepoint_and_keeps_the_transaction() -> None:
    real = sqlite3.connect(":memory:")
    real.isolation_level = None
    real.execute("CREATE TABLE t (x)")
    real.execute("BEGIN IMMEDIATE")
    real.execute("INSERT INTO t VALUES (1)")  # the merge's own row, before the refresh

    class _Breaks:
        @property
        def in_transaction(self) -> bool:
            return real.in_transaction

        def execute(self, sql: str, *a):  # noqa: ANN002, ANN202
            if "optimize" in sql:
                raise sqlite3.OperationalError("disk I/O error")
            return real.execute(sql, *a)

    out = merge_mod._refresh_working_copy_stats(_Breaks())
    assert out["state"] == "failed", out
    assert real.in_transaction and real.execute("SELECT count(*) FROM t").fetchone() == (1,)
    real.execute("COMMIT")
    real.close()


def test_a_skip_reason_is_a_code_not_a_sentence() -> None:
    real = sqlite3.connect(":memory:")

    class _Old:
        in_transaction = False

        def execute(self, sql: str, *a):  # noqa: ANN002, ANN202
            return real.execute("SELECT '3.40.0'")

    out = merge_mod._refresh_working_copy_stats(_Old())
    real.close()
    assert out["reason"] == "sqlite_below_3_46", out


def test_the_first_unknown_reason_names_the_holder_probe_where_it_cannot_be_told(tmp_path, monkeypatch) -> None:
    """The macOS shard's cause, reproduced on Linux: no /proc/locks, so every set is unknown, and the reason says so."""
    import src.database.connect as c

    monkeypatch.setattr(c, "_another_process_holds", lambda _p: None)
    path = tmp_path / "stale.db"
    _stale_store("sqlite3", path, 100)
    _, got, _ = _refresh_watched(path, "plain")
    assert got == {"*"} and _WHY[str(path)] == "holders_unknown", (got, _WHY[str(path)])
