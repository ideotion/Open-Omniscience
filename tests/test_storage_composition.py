"""P1.5 storage-composition diagnostic — per-table/per-index bytes via SQLite dbstat.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The 2026-07-09 field event grew the data folder to ~130 GB with an 11.7 GB database;
session forensics names the FILES, this names the INSIDE of the database file. Proves:
real per-table/per-index byte totals over a seeded store (indexes grouped under their
table); the honest degrade blocks (dbstat not compiled in — the sqlcipher3 build's
production reality; a deadline abort; a non-SQLite backend) — degrade, NEVER 500; no
score-shaped keys anywhere; and the endpoint + all-diagnostics wiring.

DBSTAT AVAILABILITY IS PROBED, NOT ASSUMED (macOS lane failure at #606's head SHA):
SQLITE_ENABLE_DBSTAT_VTAB is a per-BUILD flag — Linux stdlib sqlite3 has it, the macOS
runner's Python build does NOT (and the sqlcipher3 build never does). The two tests that
need the full per-table split skip where dbstat is absent; the degrade tests run
everywhere (on macOS the degrade path is exercised natively — it IS the behavior there).
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import sessionmaker

from src.database.models import Article, Base, Keyword, KeywordMention, Source
from src.monitoring import storage as storage_mod
from src.monitoring.storage import storage_composition
from tests._app_engine import app_sqlite_engine


def _dbstat_available() -> bool:
    """Does THIS interpreter's SQLite build compile in the dbstat vtab? (SQLAlchemy's
    sqlite dialect rides the same stdlib sqlite3 library, so this probe matches the
    engine the tests use.)"""
    try:
        con = sqlite3.connect(":memory:")
        try:
            con.execute("SELECT COUNT(*) FROM dbstat").fetchone()
            return True
        finally:
            con.close()
    except Exception:  # noqa: BLE001 - any failure = the build lacks the vtab
        return False


_HAS_DBSTAT = _dbstat_available()


@pytest.fixture()
def db(tmp_path):
    # FILE-backed (dbstat pages are real on-disk pages).
    engine = app_sqlite_engine(
        tmp_path / 'store.db',
        future=True,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    s.add(Source(name="S", domain="x.test", country="fr"))
    s.flush()
    for i in range(30):
        a = Article(
            url=f"https://x.test/{i}", canonical_url=f"https://x.test/{i}", source_id=1,
            title="T" * 40, content="body " * 500, hash=f"h{i}", language="en",
            published_at=datetime(2024, 3, 1, tzinfo=UTC), created_at=datetime.now(UTC),
        )
        s.add(a)
        s.flush()
        kw = Keyword(term=f"kw{i}", normalized_term=f"kw{i}", language="en")
        s.add(kw)
        s.flush()
        s.add(KeywordMention(keyword_id=kw.id, article_id=a.id, count=1))
    s.commit()
    yield s
    s.close()


def _walk_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_keys(v)


@pytest.mark.skipif(
    not _HAS_DBSTAT,
    reason="dbstat not compiled into this SQLite build (e.g. the macOS runner's Python)",
)
def test_reports_real_per_table_and_per_index_bytes(db):
    out = storage_composition(db)
    assert out["available"] is True
    assert out["db_bytes"] and out["db_bytes"] > 0
    tables = {t["name"]: t for t in out["tables"]}
    for name in ("articles", "keywords", "keyword_mentions"):
        assert name in tables, f"{name} missing from the composition"
        assert tables[name]["bytes"] > 0 and tables[name]["pages"] > 0
    # The article bodies dominate this fixture — the ordering is by real size.
    assert out["tables"][0]["name"] == "articles"
    # Indexes are grouped UNDER their parent table, with real bytes.
    km = tables["keyword_mentions"]
    assert km["indexes"], "keyword_mentions' covering indexes appear under the table"
    assert all(i["bytes"] > 0 for i in km["indexes"])
    assert km["total_bytes"] == km["bytes"] + km["index_bytes"]
    # The measured btree total can never exceed the file's page total.
    assert out["measured_bytes"] <= out["db_bytes"]
    assert out["method"] and out["caveat"], "method + caveat stay visible"


def test_no_score_shaped_keys_anywhere(db):
    out = storage_composition(db)
    for k in _walk_keys(out):
        assert not any(
            bad in k.lower() for bad in ("score", "trust", "rank", "rating", "verdict")
        ), f"score-shaped key leaked: {k}"


def test_degrades_honestly_when_dbstat_is_not_compiled_in(db, monkeypatch):
    """The PRODUCTION reality on the encrypted store: the sqlcipher3 build ships WITHOUT
    SQLITE_ENABLE_DBSTAT_VTAB (probed 2026-07-09), so the walk must degrade to an honest
    {available: false, reason} block — with the PRAGMA-level totals still reported."""
    real_rows = storage_mod._rows

    def fake_rows(session, sql):
        if "dbstat" in sql:
            raise Exception("no such table: dbstat")  # noqa: TRY002 - mimics OperationalError
        return real_rows(session, sql)

    monkeypatch.setattr(storage_mod, "_rows", fake_rows)
    out = storage_composition(db)
    assert out["available"] is False
    assert "dbstat" in out["reason"]
    assert out["db_bytes"] > 0, "the cheap PRAGMA totals still stand"
    assert "tables" not in out, "never a fabricated per-table split"
    assert out["method"] and out["caveat"]


def _engine_failure(line: str) -> Exception:
    """A driver error carrying the engine's own line, wrapped as SQLAlchemy wraps it (its text adds the statement)."""
    from sqlalchemy.exc import DatabaseError

    inner = sqlite3.OperationalError(line)
    inner.sqlite_errorcode = 11  # type: ignore[attr-defined]
    inner.sqlite_errorname = "SQLITE_CORRUPT"  # type: ignore[attr-defined]
    return DatabaseError("SELECT name FROM sqlite_master -- MARKER-STATEMENT", (), inner)


@pytest.mark.parametrize("fails_on", ["FROM sqlite_master", "dbstat"])
def test_a_failed_read_reports_the_class_and_a_fixed_label_never_the_engines_line(db, monkeypatch, fails_on):
    """The block rides the diagnostics bundle, and a damaged schema is worded with the name of an object and a fragment of its
    definition (engine text into a record is class-only)."""
    from src.database import damage

    real_rows = storage_mod._rows

    def fake_rows(session, sql):
        if fails_on in sql:
            raise _engine_failure('malformed database schema (ix_secret_name) - near "MARKER-FRAGMENT": syntax error')
        return real_rows(session, sql)

    monkeypatch.setattr(storage_mod, "_rows", fake_rows)
    out = storage_composition(db)
    assert out["available"] is False
    assert out["reason"].endswith("OperationalError: " + damage.CORRUPT_SCHEMA), out["reason"]
    assert "MARKER" not in repr(out) and "ix_secret_name" not in repr(out)


def test_degrades_honestly_on_a_deadline_abort(db, monkeypatch):
    from contextlib import contextmanager

    from src.database.maintenance import StatementTimeout

    @contextmanager
    def instant_deadline(session, seconds=None):
        raise StatementTimeout("aborted after 60s")
        yield  # pragma: no cover

    monkeypatch.setattr(storage_mod, "statement_deadline", instant_deadline)
    out = storage_composition(db)
    assert out["available"] is False
    assert "deadline" in out["reason"]
    assert out["db_bytes"] > 0


def test_non_sqlite_backend_reports_unsupported():
    class _Dialect:
        name = "postgresql"

    class _Bind:
        dialect = _Dialect()

    class _Sess:
        def get_bind(self):
            return _Bind()

    out = storage_composition(_Sess())
    assert out["available"] is False
    assert out["dialect"] == "postgresql"


@pytest.mark.skipif(
    not _HAS_DBSTAT,
    reason="dbstat not compiled into this SQLite build (e.g. the macOS runner's Python)",
)
def test_endpoint_serves_and_downloads(tmp_path):
    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.database.session import get_db

    engine = app_sqlite_engine(
        tmp_path / 'api.db',
        future=True,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Sess = sessionmaker(bind=engine, future=True)

    def _db():
        d = Sess()
        try:
            yield d
        finally:
            d.close()

    app.dependency_overrides[get_db] = _db
    try:
        with TestClient(app) as client:
            r = client.get("/api/diagnostics/storage-composition")
            assert r.status_code == 200
            body = r.json()
            assert body["kind"] == "storage-composition"
            assert body["data"]["available"] is True
            assert any(t["name"] == "articles" for t in body["data"]["tables"])

            r2 = client.get("/api/diagnostics/storage-composition?download=1")
            assert r2.status_code == 200
            assert "oo-storage-composition-" in r2.headers.get("content-disposition", "")
    finally:
        app.dependency_overrides.clear()


def test_rides_the_debug_bundle_and_the_all_diagnostics_zip(db):
    """The member must reach the operator's export channels: the /all zip member list
    (behavioral) and the debug bundle's _safe(...) set (source-pinned — the bundle
    itself needs the full app runtime)."""
    import src.api.diagnostics as diag
    from tests.diagnostics_source import diagnostics_source

    members = dict(diag._all_diagnostics_members(db))
    # R119 (2026-10-06): the composition is a SECTION of storage.json now (with the footprint, the
    # data volume and the persistence check: one subject), and the old name stays listed.
    assert "storage.json" in members and "storage-composition.json" not in members
    member = members["storage.json"]()
    assert "storage-composition.json" in member["merged"]["replaces"]
    section = member["sections"]["storage-composition"]
    assert section["kind"] == "storage-composition" and "error" not in section

    # Q1139 split: read the whole package, not the package's __init__.
    src_text = diagnostics_source()
    # S8: the bundle member is individually guarded + budgeted via _member (db_bound so a
    # runaway dbstat scan is deadline-interrupted, never stalls the bundle).
    assert '"storage_composition": _member(' in src_text
    assert "lambda: _storage_composition(db)" in src_text


def test_without_dbstat_a_sampled_text_share_is_reported(db, monkeypatch):
    """The encrypted production build never has dbstat, so DB-10 §6's split could never be
    taken there. The degrade block now carries a SAMPLED estimate of the article-text share,
    labelled as sampled, with D45's row-cliff and stored-twice counts — and still no
    fabricated per-table split."""
    real_rows = storage_mod._rows

    def fake_rows(session, sql):
        if "dbstat" in sql:
            raise Exception("no such table: dbstat")  # noqa: TRY002 - mimics OperationalError
        return real_rows(session, sql)

    monkeypatch.setattr(storage_mod, "_rows", fake_rows)
    out = storage_composition(db)
    assert out["available"] is False and "tables" not in out
    est = out["estimate"]
    assert est["articles"] == 30 and est["sampled"] == 30
    # "body " * 500 = 2,500 bytes of text per article, nothing compressed in the fixture.
    assert est["mean_text_bytes_per_article"] == 2500
    assert est["article_text_bytes"] == 75000
    assert 0 < est["article_text_share"] <= 1
    assert est["remainder_bytes"] == out["db_bytes"] - 75000
    assert est["row_cliff"]["sampled_over"] == 0
    assert est["text_stored_twice"]["sampled_raw_and_compressed"] == 0
    assert est["derived_rows_upper_bound"]["keyword_mentions"] == 30
    assert "Sampled, not measured" in est["method"] and est["caveat"]


def test_the_estimate_counts_rows_above_the_d45_cliff(db, monkeypatch):
    real_rows = storage_mod._rows

    def fake_rows(session, sql):
        if "dbstat" in sql:
            raise Exception("no such table: dbstat")  # noqa: TRY002
        return real_rows(session, sql)

    a = db.get(Article, 1)
    a.content = "x" * 20000
    a.compressed_content = b"z" * 100
    db.commit()
    monkeypatch.setattr(storage_mod, "_rows", fake_rows)
    est = storage_composition(db)["estimate"]
    assert est["row_cliff"]["sampled_over"] == 1
    assert est["text_stored_twice"]["sampled_raw_and_compressed"] == 1


def test_the_estimate_reports_a_deadline_abort(db, monkeypatch):
    from src.database.maintenance import StatementTimeout

    def boom(session, sql, params=None):
        raise StatementTimeout("aborted after 60s")

    monkeypatch.setattr(storage_mod, "_scalar", boom)
    est = storage_mod.content_share_estimate(db, 10**6)
    assert est["aborted"] is True and "deadline" in est["reason"]


def test_a_gapped_small_store_is_read_in_full_not_sampled(tmp_path):
    """49 rows at ids 1..49 plus one at id 1,000,000: id-spread probes would all land on the
    far row. A store at or under the probe count is read in full and says so."""
    engine = app_sqlite_engine(tmp_path / 'gap.db', future=True)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    s.add(Source(name="S", domain="x.test", country="fr"))
    s.flush()
    ids = list(range(1, 50)) + [1_000_000]
    for i in ids:
        s.add(
            Article(
                id=i, url=f"https://x.test/{i}", canonical_url=f"https://x.test/{i}",
                source_id=1, title="T", content="a" * (100 if i != 1_000_000 else 5100),
                hash=f"g{i}", language="en", created_at=datetime.now(UTC),
            )
        )
    s.commit()
    est = storage_mod.content_share_estimate(s, 10**6)
    s.close()
    assert est["exact"] is True and est["sampled"] == 50
    assert est["article_text_bytes"] == 49 * 100 + 5100
    assert "LOWER BOUND" in est["row_cliff"]["note"]


def test_an_overshooting_share_is_flagged_never_clamped(db):
    est = storage_mod.content_share_estimate(db, 1000)  # file smaller than the text
    assert est["article_text_share"] > 1
    assert "exceeds_file" in est and "remainder_bytes" not in est


# --------------------------------------------------------------------------- #
#  The freelist is not the drive (2026-10-13, WAL's needs 1)
# --------------------------------------------------------------------------- #
def test_the_freelist_and_the_drive_are_named_apart(db):
    """The 2026-10 bundle called the freelist ``free_bytes`` (0 on a drive with room) and two readers took it for the drive. The
    freelist is ``freelist_bytes`` (inside the database file) and the volume's own figures sit beside ``db_bytes``."""
    from src.scheduler.storage_guard import disk_reserve_bytes

    out = storage_composition(db)
    assert "free_bytes" not in out and "free_bytes_note" not in out, "the ambiguous name is gone"
    assert out["freelist_bytes"] == out["page_size"] * out["freelist_pages"]
    assert out["auto_vacuum"] == "none" and "auto_vacuum=none" in out["freelist_bytes_note"]
    assert isinstance(out["drive_free_bytes"], int) and out["drive_free_bytes"] > 0
    assert out["drive_total_bytes"] >= out["drive_free_bytes"]
    assert out["reserve_bytes"] == disk_reserve_bytes(out["drive_total_bytes"]), "the reserve the storage guard pauses collection below"
    assert isinstance(out["filesystem"], str) and out["filesystem"]


def test_an_unreadable_drive_is_unmeasured_never_zero(db, monkeypatch):
    import src.config.hardware_reading as hw
    import src.monitoring.forensics as forensics

    monkeypatch.setattr(hw, "disk_bytes", lambda _p=None: (None, None))
    monkeypatch.setattr(forensics, "_filesystem_type", lambda _p: None)
    out = storage_composition(db)
    assert out["drive_free_bytes"] is None and out["drive_total_bytes"] is None, "could not tell is not the same as full"
    assert out["filesystem"] == "unknown"
    assert out["db_bytes"] > 0, "the rest of the block stands"


def test_a_drive_reading_that_raises_leaves_the_block_standing(db, monkeypatch):
    import src.config.hardware_reading as hw

    def boom(_p=None):
        raise RuntimeError("statvfs hung up")

    monkeypatch.setattr(hw, "disk_bytes", boom)
    out = storage_composition(db)
    assert out["drive_free_bytes"] is None and out["db_bytes"] > 0
    assert "statvfs" not in str(out), "the class and a fixed label, never the exception's words"


# --- Row 790 (d): the reason names the cause the BUILD answered, not both ------------------------


def _fail_the_walk(monkeypatch, module_rows):
    """The dbstat walk fails; the build's module list answers ``module_rows`` (an exception instance is raised)."""
    real_rows = storage_mod._rows

    def fake_rows(session, sql):
        if "pragma_module_list" in sql:
            if isinstance(module_rows, Exception):
                raise module_rows
            return module_rows
        if "dbstat" in sql:
            raise Exception("no such table: dbstat")  # noqa: TRY002 - mimics OperationalError
        return real_rows(session, sql)

    monkeypatch.setattr(storage_mod, "_rows", fake_rows)


def test_a_build_without_dbstat_says_so_and_that_it_says_nothing_about_the_store(db, monkeypatch):
    """Field read 2026-12-06: every healthy encrypted store's reason said "or the walk met a damaged page", because the
    bundled build never has the table. The reason now names the build's answer, and says that "absent" says nothing about the store."""
    _fail_the_walk(monkeypatch, [])
    out = storage_composition(db)
    assert out["available"] is False and out["dbstat_module"] == "absent"
    assert "dbstat module: absent;" in out["reason"]
    assert "absent means this SQLite/SQLCipher build lacks" in out["reason"] and "says nothing about the store" in out["reason"]
    assert "tables" not in out and out["db_bytes"] > 0


def test_a_failed_walk_on_a_build_that_has_dbstat_names_the_walk(db, monkeypatch):
    _fail_the_walk(monkeypatch, [(1,)])
    out = storage_composition(db)
    assert out["available"] is False and out["dbstat_module"] == "present"
    assert "dbstat module: present;" in out["reason"] and "present means the page walk failed" in out["reason"]


def test_an_unreadable_module_list_names_the_answer_unknown(db, monkeypatch):
    _fail_the_walk(monkeypatch, RuntimeError("no such table: pragma_module_list"))
    out = storage_composition(db)
    assert out["dbstat_module"] == "unknown"
    assert "dbstat module: unknown;" in out["reason"]


def test_the_module_probe_reads_this_builds_own_list(db):
    """Not a fake: the probe's answer is what this interpreter's SQLite really has (``_HAS_DBSTAT`` asks the table itself)."""
    assert storage_mod._dbstat_module_present(db) is _HAS_DBSTAT


def test_the_bundled_encrypted_build_reads_as_absent():
    """The production case, on the real driver when it is installed: its module list has no dbstat, and asking it raises nothing."""
    sqlcipher3 = pytest.importorskip("sqlcipher3")
    con = sqlcipher3.connect(":memory:")
    try:
        has_table = True
        try:
            con.execute("SELECT COUNT(*) FROM dbstat").fetchone()
        except Exception:  # noqa: BLE001
            has_table = False
        listed = bool(con.execute("SELECT 1 FROM pragma_module_list WHERE name = 'dbstat'").fetchall())
    finally:
        con.close()
    assert listed is has_table, "the module list and the table must agree, or the reason would name the wrong cause"
