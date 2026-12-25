"""Row 826: the duplicate-metadata adoption is bounded, and adopts exactly what it adopted before.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

On one field import of a backup that largely duplicated a store of about 1.65 M articles, the two statements of
``_adopt_article_metadata`` (a ``SELECT SUM(...)`` tally and an ``UPDATE ... FROM inc.articles``, per window) ran about
23 h each. Their join order was the planner's choice, and with the working copy's statistics saying ``articles`` is small
(a merged file keeps the live file's old ``sqlite_stat1``) and none in the staged copy, the plan became a FULL scan of the
local articles per window. The rewrite fixes the order and reads each pair once; these tests pin

  * equality: the old two statements (kept here verbatim as the reference) and the new pass leave every column of every
    local row the same and report the same counts, on synthetic stores with duplicates, NULLs, ties, conflicting values,
    half-filled groups, the feed-date guard and country codes, in one window and in many;
  * the plan: no statement the adoption runs scans the local ``articles`` table, with fresh, absent or stale statistics.
"""

from __future__ import annotations

import random
import shutil
import sqlite3
from pathlib import Path

import pytest

from src.backup import merge as M
from src.backup.country_codes import plan_staged_country_codes
from src.database.models import Base
from tests._app_engine import app_sqlite_engine


# --------------------------------------------------------------------------- #
#  The reference: the two statements as they were before row 826, verbatim
# --------------------------------------------------------------------------- #
def _reference_adopt(con) -> dict:
    sets, guards, counts_sql = [], [], []
    for anchor, cols in M._ADOPTABLE_ARTICLE_COLUMNS:
        extra = M._ADOPTION_EXTRA_GUARD.get(anchor)
        local_open = f'm."{anchor}" IS NULL' + (f" AND {extra}" if extra else "")
        for c in cols:
            value = M._cc(con, "articles", c) if c == "country" else f'i."{c}"'
            sets.append(f'"{c}" = CASE WHEN {local_open} THEN {value} ELSE m."{c}" END')
        guards.append(f'({local_open} AND i."{anchor}" IS NOT NULL)')
        counts_sql.append(f'SUM({local_open} AND i."{anchor}" IS NOT NULL)')
    where = (
        " FROM inc.articles i WHERE i.hash = m.hash"
        " AND i.id > ? AND i.id <= ? AND (" + " OR ".join(guards) + ")"
    )
    update_sql = "UPDATE main.articles AS m SET " + ", ".join(sets) + where  # nosec B608 # test-local, module constants only
    count_sql = (
        "SELECT " + ", ".join(counts_sql)  # nosec B608 # test-local, module constants only
        + " FROM articles m JOIN inc.articles i ON i.hash = m.hash"
        " WHERE i.id > ? AND i.id <= ?"
    )
    row = M._q(con, "SELECT COALESCE(MIN(id), 1) - 1, COALESCE(MAX(id), 0) FROM inc.articles")[0]
    lo_min, hi_max = int(row[0]), int(row[1])
    step = M._window_ids_for(con, "articles", lo_min, hi_max)
    by_group: dict[str, int] = {}
    rows = 0

    def _one(lo: int, hi: int) -> None:
        nonlocal rows
        for (anchor, _), n in zip(M._ADOPTABLE_ARTICLE_COLUMNS, M._q(con, count_sql, (lo, hi))[0], strict=True):
            if n:
                by_group[anchor] = by_group.get(anchor, 0) + int(n)
        cur = con.execute(update_sql, (lo, hi))
        rows += max(0, cur.rowcount or 0)

    if hi_max - lo_min <= step:
        _one(lo_min, hi_max)
        return {"articles_enriched": rows, "by_column": by_group}
    lo = lo_min
    while lo < hi_max:
        hi = min(lo + step, hi_max)
        _one(lo, hi)
        con.execute("COMMIT")
        con.execute("BEGIN IMMEDIATE")
        lo = hi
    return {"articles_enriched": rows, "by_column": by_group}


# --------------------------------------------------------------------------- #
#  Synthetic stores
# --------------------------------------------------------------------------- #
_ADOPTABLE = [c for _, cols in M._ADOPTABLE_ARTICLE_COLUMNS for c in cols]


def _pool(col: str) -> list:
    """Values a column may hold on either side: NULL most often, an empty string (a measurement, not an absence), and two
    real values so that a pair can tie or conflict."""
    if col in ("word_count", "reading_time"):
        return [None, None, 0, 7, 120]
    if col == "sentiment_score":
        return [None, None, 0.0, -0.25, 0.5]
    if col == "country":
        return [None, None, "FR", "DE"]
    if col.endswith("_at"):
        return [None, None, "2026-03-03 10:00:00", "2025-01-01 00:00:00"]
    return [None, None, "", "a", "b"]


def _schema(path: Path) -> None:
    engine = app_sqlite_engine(path, future=True)
    Base.metadata.create_all(engine)
    engine.dispose()


def _insert(con: sqlite3.Connection, aid: int, h: str, meta: dict) -> None:
    cols = ["id", "url", "canonical_url", "source_id", "title", "content", "hash", "created_at", "updated_at", *meta]
    vals = [aid, f"http://x.example/{h}", f"http://x.example/{h}", 1, "t", "body " + h, h, "2026-01-01", "2026-01-01",
            *meta.values()]
    con.execute(
        f"INSERT INTO articles ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",  # noqa: S608  # nosec B608 # test-local column names
        vals,
    )


def _build(tmp: Path, n: int, seed: int) -> Path:
    """A live and an incoming store sharing ``n`` articles by hash, at different ids, each side with rows of its own, the
    incoming ids with gaps. Returns the folder."""
    rnd = random.Random(seed)
    for name in ("live.db", "inc.db"):
        _schema(tmp / name)
    live, inc = sqlite3.connect(tmp / "live.db"), sqlite3.connect(tmp / "inc.db")
    for c in (live, inc):
        c.execute("INSERT INTO sources (id, name, domain) VALUES (1, 'x', 'x.example')")

    def meta() -> dict:
        return {c: rnd.choice(_pool(c)) for c in _ADOPTABLE}

    lid = iid = 0
    for k in range(n):
        h = f"{k:064x}"
        lid += 1
        iid += rnd.choice((1, 1, 1, 3))  # gaps in the incoming ids
        lm, im = meta(), meta()
        if k % 5 == 0:
            im = dict(lm)  # a tie: nothing to adopt
        _insert(live, lid, h, lm)
        _insert(inc, iid, h, im)
        if k % 7 == 0:  # an article each side holds alone
            lid += 1
            _insert(live, lid, f"L{k:063x}", meta())
            iid += 1
            _insert(inc, iid, f"I{k:063x}", meta())
    # The explicit edge cases, beside the random ones.
    edges = [
        ({}, {c: _pool(c)[-1] for c in _ADOPTABLE}),  # all NULL here, everything there
        ({"sentiment_label": "here"}, {"sentiment_score": 0.5, "sentiment_label": "there"}),  # half a pair here
        ({"sentiment_score": 0.1}, {"sentiment_score": None, "sentiment_label": "there"}),  # incoming half a pair
        ({"server_ip_reason": "kept"}, {"server_ip": "192.0.2.1", "ip_observed_at": None}),  # the triple, partly
        ({}, {"feed_entry_published_at": "2026-02-02 00:00:00"}),  # neither side dated: the feed date moves
        ({}, {"feed_entry_published_at": "2026-02-02 00:00:00", "published_at": "2026-02-01 00:00:00"}),
        ({"published_at": "2026-02-01 00:00:00"}, {"feed_entry_published_at": "2026-02-02 00:00:00"}),
        ({"author": "x"}, {"author": "y"}),  # conflict: local kept
        ({"author": ""}, {"author": "y"}),  # an empty string is a measurement
        ({"country": None}, {"country": "FR"}),
    ]
    for j, (lm, im) in enumerate(edges):
        h = f"E{j:063x}"
        lid += 1
        iid += 1
        _insert(live, lid, h, lm)
        _insert(inc, iid, h, im)
    for c in (live, inc):
        c.commit()
        c.close()
    return tmp


def _run(src: Path, work: Path, fn, *, stats: tuple | None = None) -> tuple[dict, list]:
    """Run ``fn`` the way the merge does (staged copy ATTACHed as ``inc``, inside BEGIN IMMEDIATE) on a fresh copy of the
    pair; return its result and every column of every local article, quoted so a type change shows."""
    work.mkdir(parents=True, exist_ok=True)
    for name in ("live.db", "inc.db"):
        shutil.copy(src / name, work / name)
    if stats is not None:
        _set_stats(work, *stats)
    con = _open(work)
    plan_staged_country_codes(con, schema="inc")
    con.execute("BEGIN IMMEDIATE")
    out = fn(con)
    con.execute("COMMIT")
    cols = [r[1] for r in con.execute("PRAGMA main.table_info(articles)")]
    dump = con.execute(
        "SELECT " + ", ".join(f'quote("{c}")' for c in cols) + " FROM main.articles ORDER BY id"  # noqa: S608  # nosec B608 # the table's own column names
    ).fetchall()
    leftover = con.execute("SELECT COUNT(*) FROM temp.sqlite_master WHERE name = 'oo_adopt_window'").fetchone()[0]
    con.close()
    assert leftover == 0, "the window table outlived the pass"
    return out, dump


def _open(work: Path) -> sqlite3.Connection:
    con = sqlite3.connect(work / "live.db", isolation_level=None)
    con.execute("ATTACH DATABASE ? AS inc", (str(work / "inc.db"),))
    M._ensure_identity_tables(con)  # the merge's plan of which articles are one (row 1313); here every shared hash is a pair
    con.execute("INSERT INTO temp.article_twin SELECT i.id, m.id FROM inc.articles i JOIN main.articles m ON m.hash = i.hash")
    return con


def _set_stats(work: Path, local_rows: int | None, incoming_rows: int | None) -> None:
    """Planner statistics as a store may carry them (``None`` = none at all), written and the file closed, so the next
    connection's planner reads them."""
    con = _open(work)
    for schema, n in (("main", local_rows), ("inc", incoming_rows)):
        con.execute(f"ANALYZE {schema}")
        con.execute(f"DELETE FROM {schema}.sqlite_stat1")
        if n is not None:
            con.execute(
                f"INSERT INTO {schema}.sqlite_stat1 VALUES ('articles', NULL, ?), ('articles', 'idx_article_hash', ?)",
                (str(n), f"{n} 1"),
            )
    con.close()


@pytest.fixture(scope="module")
def pair(tmp_path_factory) -> Path:
    return _build(tmp_path_factory.mktemp("r826"), n=400, seed=826)


# --------------------------------------------------------------------------- #
#  Equality
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("window", [None, 7, 1000])
def test_the_bounded_pass_adopts_exactly_what_the_two_statements_did(pair, tmp_path, monkeypatch, window):
    if window is not None:  # many windows: the COMMIT/BEGIN path between them
        monkeypatch.setattr(M, "_window_ids_for", lambda *a, **k: window)
    want, want_rows = _run(pair, tmp_path / "old", _reference_adopt)
    got, got_rows = _run(pair, tmp_path / "new", M._adopt_article_metadata)
    assert want["articles_enriched"] > 50, "the fixture must exercise the adoption"
    assert len(want["by_column"]) == len(M._ADOPTABLE_ARTICLE_COLUMNS), "every group must adopt somewhere"
    assert got == want
    assert got_rows == want_rows


def test_a_second_pass_adopts_nothing_and_changes_nothing(pair, tmp_path):
    work = tmp_path / "w"
    _run(pair, work, M._adopt_article_metadata)
    shutil.copy(work / "live.db", tmp_path / "live.db")
    shutil.copy(pair / "inc.db", tmp_path / "inc.db")
    again, rows_after = _run(tmp_path, tmp_path / "again", M._adopt_article_metadata)
    _, rows_before = _run(tmp_path, tmp_path / "ref", lambda con: {})
    assert again == {"articles_enriched": 0, "by_column": {}}
    assert rows_after == rows_before


# --------------------------------------------------------------------------- #
#  The plan
# --------------------------------------------------------------------------- #
def _plans(src: Path, work: Path, fn, stats) -> list[str]:
    """The EXPLAIN QUERY PLAN of every statement ``fn`` runs that reads ``inc.articles`` or writes ``main.articles``."""
    seen: list[str] = []

    def traced(con):
        con.set_trace_callback(seen.append)
        try:
            return fn(con)
        finally:
            con.set_trace_callback(None)

    _run(src, work, traced, stats=stats)
    for name in ("live.db", "inc.db"):
        shutil.copy(src / name, work / name)
    _set_stats(work, *stats)
    con = _open(work)
    plan_staged_country_codes(con, schema="inc")
    con.execute("CREATE TEMP TABLE oo_adopt_window (mid INTEGER PRIMARY KEY, "
                + ", ".join(f"o{g}, f{g}" for g in range(len(M._ADOPTABLE_ARTICLE_COLUMNS)))
                + ", " + ", ".join(f"v{k}" for k in range(len(_ADOPTABLE))) + ")")
    out = []
    for sql in seen:
        if "inc.articles" not in sql and "UPDATE main.articles" not in sql:
            continue
        if sql.startswith(("SELECT SUM(n)", "SELECT COALESCE(MIN(id)")):
            continue  # the window sizing reads: the incoming table alone, by rowid
        n_params = sql.count("?") if "?1" not in sql else 1
        detail = [r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql, (1,) * n_params)]
        out.append(" | ".join(detail))
    con.close()
    return out


@pytest.mark.parametrize(
    "stats",
    [(None, None), (1000, None), (1000, 1_800_000), (1_650_000, 1_800_000)],
    ids=["no-stats", "stale-local-none-incoming", "stale-local-large-incoming", "fresh"],
)
def test_no_statement_scans_the_local_articles(pair, tmp_path, stats):
    """Field shape: the working copy keeps the live file's statistics, which may describe a far smaller corpus. With them
    the old statements' plan was ``SCAN m`` (every local row, each walking its text's overflow chain) once per window."""
    plans = _plans(pair, tmp_path, M._adopt_article_metadata, stats)
    assert plans, "the adoption's statements were not seen"
    for p in plans:
        assert "SCAN m" not in p and "SCAN main.articles" not in p and "SCAN articles" not in p, p
    fill = [p for p in plans if "SEARCH tw" in p]  # both sides by rowid, through the checked pairs (row 1313)
    assert fill and all(p.startswith("SEARCH i USING INTEGER PRIMARY KEY") for p in fill), fill


def test_the_old_statements_did_scan_under_stale_statistics(pair, tmp_path):
    """The defect the test above guards against, shown on the reference so the guard is known to discriminate."""
    plans = _plans(pair, tmp_path, _reference_adopt, (1000, None))
    assert any(p.startswith("SCAN m") for p in plans), plans


# --------------------------------------------------------------------------- #
#  A backup without the UNIQUE on hash: two incoming twins of one local article
# --------------------------------------------------------------------------- #
def _twins_pair(tmp: Path) -> tuple[Path, list[str]]:
    """The fixture pair, with the incoming ``articles`` rebuilt WITHOUT its UNIQUE on ``hash`` (the staged-schema check does
    not require it) and two more incoming twins for some local articles, carrying metadata of their own. Returns the folder
    and the hashes that have twins."""
    import re

    tmp.mkdir(parents=True, exist_ok=True)
    src = _build(tmp, n=60, seed=8261)
    con = sqlite3.connect(src / "inc.db")
    ddl = con.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'articles'").fetchone()[0]
    loose = re.sub(r",\s*UNIQUE \(hash\)", "", ddl)
    assert loose != ddl
    indexes = [r[0] for r in con.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'articles'"
                                         " AND sql IS NOT NULL")]
    con.execute(loose.replace("CREATE TABLE articles", "CREATE TABLE articles_loose", 1))
    con.execute("INSERT INTO articles_loose SELECT * FROM articles")
    con.execute("DROP TABLE articles")
    con.execute("ALTER TABLE articles_loose RENAME TO articles")
    for sql in indexes:
        con.execute(sql.replace("CREATE UNIQUE INDEX", "CREATE INDEX"))
    con.commit()
    con.close()
    rnd = random.Random(8262)
    con = sqlite3.connect(src / "inc.db")
    twinned = [f"{k:064x}" for k in range(0, 60, 4)] + [f"E{j:063x}" for j in range(3)]
    nxt = con.execute("SELECT MAX(id) FROM articles").fetchone()[0]
    for h in twinned:
        for _ in range(2):
            nxt += 1
            _insert(con, nxt, h, {c: rnd.choice(_pool(c)) for c in _ADOPTABLE})
    con.commit()
    con.close()
    return src, twinned


def _keep_lowest_adopting_twin(src: Path, dst: Path) -> Path:
    """The oracle's store: of each hash's incoming twins, only the lowest id that has something to adopt (the reference's own
    guard, built as the reference builds it); twins with nothing to adopt are inert in either version, so they go too."""
    dst.mkdir(parents=True, exist_ok=True)
    for name in ("live.db", "inc.db"):
        shutil.copy(src / name, dst / name)
    con = _open(dst)
    plan_staged_country_codes(con, schema="inc")
    guards = []
    for anchor, _cols in M._ADOPTABLE_ARTICLE_COLUMNS:
        extra = M._ADOPTION_EXTRA_GUARD.get(anchor)
        local_open = f'm."{anchor}" IS NULL' + (f" AND {extra}" if extra else "")
        guards.append(f'({local_open} AND i."{anchor}" IS NOT NULL)')
    keep = [r[0] for r in con.execute(
        "SELECT MIN(i.id) FROM inc.articles i JOIN main.articles m ON m.hash = i.hash"  # noqa: S608  # nosec B608 # module constants
        " WHERE " + " OR ".join(guards) + " GROUP BY i.hash"
    )]
    con.execute("CREATE TEMP TABLE keep (id INTEGER PRIMARY KEY)")
    con.executemany("INSERT INTO temp.keep VALUES (?)", [(k,) for k in keep])
    con.execute("DELETE FROM inc.articles WHERE id NOT IN (SELECT id FROM temp.keep)")
    con.close()
    return dst


def test_twins_in_one_window_adopt_the_lowest_incoming_id_and_never_fail(tmp_path):
    """The read's probe: the first version raised a UNIQUE error on the window table here, failing the whole merge. Now the
    lowest incoming id among the twins that have something to adopt wins (the old UPDATE took one of those, unspecified which)."""
    src, twinned = _twins_pair(tmp_path / "src")
    got, got_rows = _run(src, tmp_path / "new", M._adopt_article_metadata)
    want, want_rows = _run(_keep_lowest_adopting_twin(src, tmp_path / "lowest"), tmp_path / "ref", _reference_adopt)
    assert want["articles_enriched"] > 10
    assert got == want, "one adoption per local article, from its lowest adopting incoming id; the tally counts it once"
    assert got_rows == want_rows


def test_twins_in_different_windows_adopt_as_the_old_statements_did(tmp_path, monkeypatch):
    """One incoming id per window: each twin is weighed against the row as the previous window left it, old and new alike."""
    src, _ = _twins_pair(tmp_path / "src")
    monkeypatch.setattr(M, "_window_ids_for", lambda *a, **k: 1)
    want, want_rows = _run(src, tmp_path / "old", _reference_adopt)
    got, got_rows = _run(src, tmp_path / "new", M._adopt_article_metadata)
    assert got == want
    assert got_rows == want_rows
