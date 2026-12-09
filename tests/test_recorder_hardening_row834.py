"""Row 834: the write recorder made stricter, and the scoped check kept where it is safe.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The maintainer's decision (2026-12-09): the whole-file integrity check STAYS before every swap of a real merge. The
merge's ATTACH of the staged store is NOT taken as "no write", so a real merge records ``"*"`` and ``verify_copy`` picks
the whole-file check. What these tests pin:

  (a) the decision: a real ``merge_corpus`` merge, plaintext and SQLCipher, records ``"*"`` (first cause: the ATTACH)
      and ``verify_copy`` runs the whole-file check even when asked for the scoped one. It fails if anyone re-adds an
      ATTACH allowance;
  (b) the recorder: every ATTACH (bound or literal, of a watched file or not), re-key, ``auto_vacuum`` with a value,
      ``cipher_migrate``, schema and file rewrites -> ``"*"``; a connection opened BEFORE the watch -> ``"*"``; a view
      is a schema row (recorded through ``sqlite_master`` already, so the recorder needs no line of its own for it);
  (c) the scope: only on an INCREMENTAL store. On NONE a page claimed by the freelist and a tree passes every
      partial check (measured below), so ``verify_copy`` takes the whole file and catches it; on FULL every commit
      moves pages of tables nobody wrote; on INCREMENTAL the partial check sees the same damage through the pointer map;
  (d) ``file_check_tables.not_quick_checked`` counts the tables with pages that were left out, never a virtual table.
"""

from __future__ import annotations

import os
import sqlite3
import struct
from datetime import UTC, datetime
from pathlib import Path

import pytest

pytest.importorskip("sqlalchemy")

from sqlalchemy.orm import sessionmaker  # noqa: E402

import src.database.connect as c  # noqa: E402
from src.backup import staged_key  # noqa: E402
from src.backup.merge import merge_corpus, verify_copy, verify_file  # noqa: E402
from src.database.models import Article, Base, Source  # noqa: E402
from tests._app_engine import app_sqlite_engine  # noqa: E402
from tests.os_scope import scope_os  # noqa: E402

_META = {"artifact_kind": "oo-backup-2", "origin_fingerprint": "t", "app_version": "0.6", "alembic_rev": "head",
         "manifest": None}
_KEY = "row834-test-key"
_PAGE = 4096


def _has_sqlcipher() -> bool:
    try:
        import sqlcipher3  # noqa: F401
    except ImportError:
        return False
    return True


def _has_dbstat() -> bool:
    con = sqlite3.connect(":memory:")
    try:
        return bool(con.execute("SELECT 1 FROM pragma_compile_options WHERE compile_options = 'ENABLE_DBSTAT_VTAB'").fetchone())
    finally:
        con.close()


_PROC_FD = Path("/proc/self/fd").is_dir()


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    if not Path("/proc/locks").exists():  # see test_import_scoped_file_check.holders_told
        monkeypatch.setattr(c, "_another_process_holds", lambda _p: False)
    before = c.get_passphrase()
    yield
    c.set_passphrase(before)
    staged_key.forget_all()


# --------------------------------------------------------------------------- #
#  (a) the decision: a real merge records "*" and takes the whole-file check
# --------------------------------------------------------------------------- #
def _build(path: Path, n: int, first: int, *, auto_vacuum: int = 2, filler: bool = False) -> None:
    con = sqlite3.connect(path)
    con.execute(f"PRAGMA page_size = {_PAGE}")
    con.execute(f"PRAGMA auto_vacuum = {auto_vacuum}")
    con.execute("CREATE TABLE _init (x)")
    con.execute("DROP TABLE _init")
    con.close()
    engine = app_sqlite_engine(path, future=True)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, future=True)() as s:
        src = Source(name="Wire", domain="wire.example")
        s.add(src)
        s.flush()
        s.add_all([
            Article(url=f"https://wire.example/{i}", canonical_url=f"https://wire.example/{i}", source_id=src.id,
                    title=f"t{i}", content=f"body {i} " + "w" * (i % 7 * 300), hash=f"h{i:08d}", language="en",
                    created_at=datetime(2026, 1, 1, tzinfo=UTC))
            for i in range(first, first + n)
        ])
        s.commit()
    engine.dispose()
    con = sqlite3.connect(path)
    if filler:
        con.execute("CREATE TABLE zz_untouched (id INTEGER PRIMARY KEY, v TEXT)")
        con.executemany("INSERT INTO zz_untouched (v) VALUES (?)", [("z" * 300,) for _ in range(400)])
    con.execute("PRAGMA journal_mode = DELETE")
    con.commit()
    con.close()


def _case(tmp_path: Path, enc: bool, sealed: bool, *, auto_vacuum: int = 2) -> tuple[Path, Path]:
    work, inc = tmp_path / "work.db", tmp_path / "inc.db"
    _build(work, 120, 0, auto_vacuum=auto_vacuum, filler=True)
    _build(inc, 40, 100)  # 20 already present by hash, 20 new
    if sealed:
        staged_key.seal_plaintext(inc)
    if enc:
        plain = tmp_path / "plain.db"
        work.rename(plain)
        c.reencrypt_plain_to(plain, work, _KEY)
        plain.unlink()
        c.set_passphrase(_KEY)
    else:
        c.set_passphrase(None)
    return work, inc


def _merge_watched(work: Path, inc: Path) -> tuple[set[str], str | None, int]:
    c.unwatch_writes(work)
    c.watch_writes(work)
    try:
        _counts, batch = merge_corpus(inc, work, _META)
        got, why = c.watched_writes(work), c.unknown_reason(work)
    finally:
        c.unwatch_writes(work)
    assert got is not None
    return got, why, batch


_CASES = [
    pytest.param(False, False, id="plain-copy-plain-staged"),
    pytest.param(False, True, id="plain-copy-keyed-staged", marks=pytest.mark.skipif(not _has_sqlcipher(), reason="sqlcipher3")),
    pytest.param(True, False, id="sqlcipher-copy-plain-staged", marks=pytest.mark.skipif(not _has_sqlcipher(), reason="sqlcipher3")),
    pytest.param(True, True, id="sqlcipher-copy-keyed-staged", marks=pytest.mark.skipif(not _has_sqlcipher(), reason="sqlcipher3")),
]


@pytest.mark.parametrize(("enc", "sealed"), _CASES)
def test_a_real_merge_records_star_and_verify_copy_checks_the_whole_file(tmp_path, enc, sealed) -> None:
    """THE DECISION (maintainer, 2026-12-09). Re-adding an ATTACH allowance (the merge's ATTACH counted as no write)
    makes the set known here and this test fails."""
    work, inc = _case(tmp_path, enc, sealed)
    recorded, why, batch = _merge_watched(work, inc)
    assert c.WRITE_SET_UNKNOWN in recorded, f"a real merge must record '*' (maintainer 2026-12-09): {recorded}"
    assert why is not None and why.startswith("SQLITE_ATTACH("), why
    v = verify_copy(work, inc, batch, write_set=recorded, full=False)  # an intermediate checkpoint asks for the scope
    assert v["file_check"] == "full", v
    assert v["ok"], v
    assert "file_check_tables" not in v


def test_the_attach_allowance_is_not_in_the_product() -> None:
    """The source side of the decision: no named ATTACH allowance anywhere the merge or the recorder lives."""
    root = Path(__file__).resolve().parents[1]
    for rel in ("src/database/connect.py", "src/backup/merge.py", "src/backup/staged_key.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "attaching_another_file" not in text and "_ATTACHING_CONN" not in text, rel


# --------------------------------------------------------------------------- #
#  (b) the recorder
# --------------------------------------------------------------------------- #
def _plain_store(path: Path, *, auto_vacuum: int = 2) -> Path:
    con = sqlite3.connect(path)
    con.executescript(
        f"PRAGMA auto_vacuum = {auto_vacuum};"
        "CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT);"
        "CREATE TABLE u (id INTEGER PRIMARY KEY, v TEXT);"
        "INSERT INTO t (v) VALUES ('a'), ('b'); INSERT INTO u (v) VALUES ('c');"
    )
    con.commit()
    con.close()
    return path


@pytest.fixture
def watched(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    c.set_passphrase(None)
    db = _plain_store(tmp_path / "w.db")
    other = _plain_store(tmp_path / "other.db")
    seen = c.watch_writes(db)
    con = c.connect(db, check_same_thread=False)
    try:
        yield db, other, con, seen
    finally:
        con.close()
        c.unwatch_writes(db)


def test_main_is_recorded_by_table_and_temp_is_not_the_copy(watched) -> None:
    _db, _other, con, seen = watched
    con.execute("CREATE TEMP TABLE scratch (v)")
    con.execute("INSERT INTO temp.scratch VALUES (1)")
    con.commit()
    assert seen == set(), seen
    con.execute("INSERT INTO main.u (v) VALUES ('x')")
    con.execute("DELETE FROM t WHERE id = 1")  # unqualified: main
    con.commit()
    assert seen == {"t", "u"}, seen


@pytest.mark.parametrize("how", ["bound", "literal", "attach-helper"])
def test_every_attach_of_another_file_makes_the_set_unknown(watched, how) -> None:
    """A literal ATTACH of an unwatched file passed before row 834; the bound one and the helper's are the merge's."""
    db, other, con, seen = watched
    if how == "bound":
        con.execute("ATTACH DATABASE ? AS x", (str(other),))
    elif how == "literal":
        con.execute(f"ATTACH DATABASE '{other}' AS x")
    else:
        c.attach(con, other, "inc")
    assert c.WRITE_SET_UNKNOWN in seen
    assert (c.unknown_reason(db) or "").startswith("SQLITE_ATTACH("), c.unknown_reason(db)


@pytest.mark.parametrize("link", ["hard", "symbolic"])
def test_the_watched_file_under_another_name_is_unknown(watched, tmp_path, link) -> None:
    db, _other, con, seen = watched
    alias = tmp_path / f"alias-{link}.db"
    (os.link if link == "hard" else os.symlink)(db, alias)
    c.attach(con, alias, "w2")
    assert c.WRITE_SET_UNKNOWN in seen


def test_an_open_that_did_not_come_through_the_factory_is_unknown(watched) -> None:
    db, _other, _con, seen = watched
    raw = sqlite3.connect(db)
    raw.execute("UPDATE u SET v = 'z'")
    raw.commit()
    raw.close()
    assert c.WRITE_SET_UNKNOWN in seen


@pytest.mark.parametrize(
    "statement",
    ["CREATE INDEX ix_u ON u (v)", "CREATE TABLE n (x)", "DROP TABLE u", "ALTER TABLE u ADD COLUMN w", "VACUUM",
     "PRAGMA auto_vacuum = 1", "PRAGMA auto_vacuum = 0", "PRAGMA incremental_vacuum", "PRAGMA writable_schema = 1"],
)
def test_a_schema_change_or_a_file_rewrite_is_unknown(watched, statement) -> None:
    _db, _other, con, seen = watched
    con.execute(statement)
    con.commit()
    assert c.WRITE_SET_UNKNOWN in seen, statement


def test_a_view_is_a_schema_row_and_its_drop_is_never_scoped(watched) -> None:
    """Why the recorder has no CREATE/DROP VIEW line of its own (the reviewer's note, kept out): SQLite authorises the
    schema row's INSERT and DELETE on ``sqlite_master`` for every main-schema view, so the set already names the schema;
    a DROP VIEW also names the view, which no table holds, and the scope then falls back to the whole file."""
    db, _other, con, seen = watched
    con.execute("CREATE VIEW vu AS SELECT v FROM u")
    con.commit()
    assert seen == {"sqlite_master"}, seen
    con.execute("DROP VIEW vu")
    con.commit()
    assert "sqlite_master" in seen and c.WRITE_SET_UNKNOWN not in seen, seen
    assert verify_file(db, write_set=set(seen), full=False)["file_check"] == "full"


@pytest.mark.skipif(not _has_sqlcipher(), reason="sqlcipher3")
@pytest.mark.parametrize(
    "statement", ["PRAGMA rekey = 'another key'", "PRAGMA hexrekey = '00112233445566778899aabbccddeeff'", "PRAGMA cipher_migrate"]
)
def test_a_re_key_of_the_encrypted_copy_is_unknown(tmp_path, statement) -> None:
    plain = _plain_store(tmp_path / "p.db")
    db = tmp_path / "e.db"
    c.reencrypt_plain_to(plain, db, _KEY)
    c.set_passphrase(_KEY)
    seen = c.watch_writes(db)
    try:
        con = c.connect(db, check_same_thread=False)
        try:
            con.execute(statement)
        finally:
            con.close()
        assert c.WRITE_SET_UNKNOWN in seen
    finally:
        c.unwatch_writes(db)


@pytest.mark.skipif(not _PROC_FD, reason="no /proc/self/fd: the holder rule already makes every set unknown there")
@pytest.mark.parametrize("opener", ["factory", "standard driver"])
def test_a_connection_opened_before_the_watch_makes_the_set_unknown(tmp_path, monkeypatch, opener) -> None:
    """The reviewer's gap: a connection opened before ``watch_writes`` has no recorder, and its write left the set empty."""
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    c.set_passphrase(None)
    db = _plain_store(tmp_path / "w.db")
    early = c.connect(db, check_same_thread=False) if opener == "factory" else sqlite3.connect(db)
    try:
        seen = c.watch_writes(db)
        early.execute("UPDATE u SET v = 'unseen'")
        early.commit()
        assert c.WRITE_SET_UNKNOWN in seen, seen
        assert c.unknown_reason(db) == "open_before_watch"
    finally:
        early.close()
        c.unwatch_writes(db)


@pytest.mark.skipif(not _PROC_FD or os.name == "nt", reason="no /proc/self/fd")
def test_a_stale_header_reader_number_taken_by_a_writer_is_not_skipped(tmp_path, monkeypatch) -> None:
    """Row 335's case: a parked header-reader number is closed by someone else and a standard-driver writer opened before
    the watch takes it. The registry still lists the number; it is skipped only while it is still the reader."""
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    c.set_passphrase(None)
    db = _plain_store(tmp_path / "w.db")
    other = _plain_store(tmp_path / "other.db")
    held = c.connect(other, check_same_thread=False)  # its header read stays parked while the connection holds the file
    writer = None
    plugs: list[int] = []
    try:
        key = (other.stat().st_dev, other.stat().st_ino)
        numbers = list(c._hdr_fds.get(key, []))
        if not numbers:
            pytest.skip("the header reader was not parked here")
        os.close(numbers[0])  # a foreign double close
        filler = tmp_path / "plug"
        filler.write_bytes(b"")
        while True:  # fill every lower free number, so the writer's open takes the freed one (the lowest free)
            plug = os.open(filler, os.O_RDONLY)
            if plug >= numbers[0]:
                os.close(plug)
                break
            plugs.append(plug)
        writer = sqlite3.connect(db, check_same_thread=False)
        writer.execute("SELECT 1 FROM t").fetchall()
        assert os.path.samefile(f"/proc/self/fd/{numbers[0]}", db), "the premise: the writer took the freed number"
        assert numbers[0] in c._hdr_fds.get(key, []), "the premise: the registry still lists the number"
        seen = c.watch_writes(db)
        writer.execute("INSERT INTO t (v) VALUES ('unseen')")
        writer.commit()
        assert c.WRITE_SET_UNKNOWN in seen, seen
        assert c.unknown_reason(db) == "open_before_watch"
    finally:
        for plug in plugs:
            os.close(plug)
        if writer is not None:
            writer.close()
        held.close()
        c.unwatch_writes(db)


@pytest.mark.skipif(not _PROC_FD, reason="no /proc/self/fd")
def test_an_open_check_that_cannot_list_the_descriptors_makes_the_set_unknown(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    db = _plain_store(tmp_path / "w.db")
    real = os.listdir

    def _emfile(path):  # noqa: ANN001, ANN202
        if str(path) == "/proc/self/fd":
            raise OSError(24, "Too many open files")
        return real(path)

    scope_os(monkeypatch, c, listdir=_emfile)  # connect.py's own os only (R351), never the whole process
    seen = c.watch_writes(db)
    try:
        assert c.WRITE_SET_UNKNOWN in seen, seen
    finally:
        c.unwatch_writes(db)


def test_a_connection_closed_before_the_watch_leaves_the_set_known(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    c.set_passphrase(None)
    db = _plain_store(tmp_path / "w.db")
    early = c.connect(db, check_same_thread=False)
    early.execute("SELECT count(*) FROM u").fetchone()
    early.close()
    seen = c.watch_writes(db)
    try:
        con = c.connect(db, check_same_thread=False)
        con.execute("UPDATE u SET v = 'seen'")
        con.commit()
        con.close()
        assert seen == {"u"}, seen
    finally:
        c.unwatch_writes(db)


# --------------------------------------------------------------------------- #
#  (c) the scope: INCREMENTAL only
# --------------------------------------------------------------------------- #
def _freelist_store(path: Path, auto_vacuum: int) -> Path:
    con = sqlite3.connect(path)
    con.execute(f"PRAGMA page_size = {_PAGE}")
    con.execute(f"PRAGMA auto_vacuum = {auto_vacuum}")
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    con.execute("CREATE TABLE u (id INTEGER PRIMARY KEY, v TEXT)")
    for i in range(1, 401):
        con.execute("INSERT INTO t VALUES (?, ?)", (i, "t" * 200))
        con.execute("INSERT INTO u VALUES (?, ?)", (i, "u" * 200))
    con.commit()
    con.execute("DELETE FROM t WHERE id > 300")  # freed pages: a freelist
    con.commit()
    con.close()
    return path


def _first_leaf_of(path: Path, table: str) -> int:
    con = sqlite3.connect(path)
    try:
        return int(con.execute(
            "SELECT pageno FROM dbstat WHERE name = ? AND pagetype = 'leaf' ORDER BY pageno LIMIT 1", (table,)
        ).fetchone()[0])
    finally:
        con.close()


def _free_page_points_at(path: Path, page: int) -> None:
    """The first leaf entry of the freelist's first trunk now names ``page``, a page a table still uses."""
    raw = bytearray(path.read_bytes())
    trunk = struct.unpack(">I", raw[32:36])[0]
    assert trunk, "the premise: a freelist"
    off = (trunk - 1) * _PAGE
    assert struct.unpack(">I", raw[off + 4:off + 8])[0] >= 1, "the premise: a leaf entry on the trunk"
    raw[off + 8:off + 12] = struct.pack(">I", page)
    path.write_bytes(bytes(raw))


def _partial(path: Path, table: str) -> str:
    con = sqlite3.connect(path)
    try:
        return str(con.execute(f"PRAGMA quick_check({table})").fetchone()[0])
    finally:
        con.close()


@pytest.mark.skipif(not _has_dbstat(), reason="needs dbstat to find a page of the written table")
@pytest.mark.parametrize("owner", ["t", "u"])
def test_on_a_store_without_auto_vacuum_a_page_claimed_twice_passes_every_partial_check(tmp_path, monkeypatch, owner) -> None:
    """The reviewer's measurement (e2b/e3), pinned: with no pointer map the partial checks cannot see it, so the scope is
    refused on that store kind and the whole-file walk catches it."""
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    db = _freelist_store(tmp_path / "none.db", 0)
    _free_page_points_at(db, _first_leaf_of(db, owner))
    assert _partial(db, "t") == "ok" and _partial(db, "sqlite_master") == "ok", "the premise: the partial checks miss it"
    v = verify_file(db, write_set={"t"}, full=False)
    assert v["file_check"] == "full" and not v["file_ok"], v


@pytest.mark.skipif(not _has_dbstat(), reason="needs dbstat to find a page of the written table")
@pytest.mark.parametrize("owner", ["t", "u"])
def test_on_an_incremental_store_the_scoped_check_sees_the_same_damage(tmp_path, monkeypatch, owner) -> None:
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    db = _freelist_store(tmp_path / "incr.db", 2)
    _free_page_points_at(db, _first_leaf_of(db, owner))
    v = verify_file(db, write_set={"t"}, full=False)
    assert v["file_check"] == "scoped" and not v["file_ok"], v


@pytest.mark.skipif(not _has_dbstat(), reason="needs dbstat to find a page of articles")
def test_verify_copy_after_a_merge_into_a_store_without_auto_vacuum_takes_the_whole_file(tmp_path) -> None:
    """Through ``verify_copy`` on a merged working copy, with a KNOWN set handed in (what an allowance would produce):
    damage the partial checks miss on NONE is caught because the whole file is walked."""
    work, inc = _case(tmp_path, False, False, auto_vacuum=0)
    _recorded, _why, batch = _merge_watched(work, inc)
    con = sqlite3.connect(work)
    con.execute("DELETE FROM zz_untouched WHERE id > 40")  # a freelist to plant in
    con.commit()
    con.close()
    _free_page_points_at(work, _first_leaf_of(work, "articles"))
    assert _partial(work, "articles") == "ok" and _partial(work, "sqlite_master") == "ok", "the premise"
    v = verify_copy(work, inc, batch, write_set={"articles", "merged_rows"}, full=False)
    assert v["file_check"] == "full" and not v["file_ok"] and not v["ok"], v


def test_a_store_with_full_auto_vacuum_is_never_scoped(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    db = _plain_store(tmp_path / "full.db", auto_vacuum=1)
    v = verify_file(db, write_set={"t"}, full=False)
    assert v["file_check"] == "full" and v["file_ok"], v


def test_the_scoped_check_walks_the_freelist_whatever_was_written(tmp_path, monkeypatch) -> None:
    """A free-page entry out of the file's range: ``quick_check(t)`` misses it, ``quick_check(sqlite_master)`` does not."""
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    db = _freelist_store(tmp_path / "f.db", 2)
    _free_page_points_at(db, db.stat().st_size // _PAGE + 500)
    assert _partial(db, "t") == "ok", "the premise: a table's own check misses it"
    v = verify_file(db, write_set={"t"}, full=False)
    assert v["file_check"] == "scoped" and not v["file_ok"], v


# --------------------------------------------------------------------------- #
#  (d) what the scoped check left out, counted
# --------------------------------------------------------------------------- #
def test_left_out_counts_tables_with_pages_and_never_a_virtual_table(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    db = _plain_store(tmp_path / "v.db")
    con = sqlite3.connect(db)
    try:
        con.execute("CREATE VIRTUAL TABLE ft USING fts5(v)")
    except sqlite3.OperationalError:
        pytest.skip("no FTS5 in this build")
    con.commit()
    rows = con.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()
    con.close()
    paged = {n for n, sql in rows if not str(sql).upper().startswith("CREATE VIRTUAL")}
    v = verify_file(db, write_set={"t"}, full=False)
    assert v["file_check"] == "scoped", v
    checked = v["file_check_tables"]["quick_check"]  # t and sqlite_master
    assert checked == 2, v
    # u and ft's shadow tables are left out; ft itself has no pages and is not counted
    assert v["file_check_tables"]["not_quick_checked"] == len(paged - {"t"}), (v, sorted(paged))
