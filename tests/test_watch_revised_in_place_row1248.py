"""Row 1248 part 2 (R1117 option C): an article a watch kept, revised in place, counts as new once.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Since row 1146 a watch's "new" is an article id above its mark, so a Wikipedia page, a law, a hazard or a statistics series
revised in place (same row, same id, new ``content`` and ``hash``) never counted. One additive nullable column,
``watches.last_seen_hashes``, keeps the stored ``Article.hash`` of each article the last firing kept (at most 500).

Pinned: a kept article whose hash changed and that still matches in the window counts as new once, then not again; one
that no longer matches, or one the watch did not keep, is not counted (the stated limit); NULL never fires, so the first
pass after the upgrade (or a merge) only records; an edited question clears the hashes; a deleted id's hash is dropped
when the mark comes down; unreadable stored text compares nothing; the migration is one ``ADD COLUMN`` that rewrites no
row, and goes back down; backup, restore, merge, wipe and export each carry or drop the column as stated; and an older
version reads the store exactly as before.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from src.analytics import watches as W
from src.database import fts
from src.database.models import Article, Base, Source, Watch
from tests._app_engine import app_sqlite_engine

_ROOT = Path(__file__).resolve().parents[1]
_STEP = _ROOT / "migrations" / "versions" / "b1248d3e5f7a_watch_seen_hashes.py"


@pytest.fixture()
def db(tmp_path):
    from src.database.fts_norm import install_pool_hook

    install_pool_hook()
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    fts.ensure_fts(engine)
    s = sessionmaker(bind=engine, future=True)()
    s.add(Source(id=1, name="S", domain="x.test"))
    s.commit()
    try:
        yield s
    finally:
        s.close()
        engine.dispose()


_n = [0]


def _art(db, body: str = "flood in the valley", *, days_ago: float = 1) -> int:
    _n[0] += 1
    h = f"h{_n[0]}"
    when = (datetime.now(UTC) - timedelta(days=days_ago)).replace(tzinfo=None)
    a = Article(url=f"https://x.test/{h}", canonical_url=f"https://x.test/{h}", source_id=1, title="page",
                content=body, hash=h, language="en", published_at=when, created_at=when)
    db.add(a)
    db.commit()
    return a.id


def _revise(db, aid: int, body: str) -> None:
    """What the wiki, law, hazard and stats corpora do: the same row and id, new content and hash (and the search index
    follows the row)."""
    _n[0] += 1
    a = db.get(Article, aid)
    a.content = body
    a.hash = f"rev{_n[0]}"
    db.commit()


def _watch(db, query: str = "flood", threshold: int = 1) -> int:
    w = W.create_watch(db, name=f"W{query}", query=query, threshold=threshold, window_days=7)
    db.commit()
    return w.id


def _pass(db) -> list[dict]:
    fired = W.evaluate_watches(db)
    db.commit()
    return fired


def _hashes(db, wid: int) -> dict | None:
    blob = db.execute(text("SELECT last_seen_hashes FROM watches WHERE id = :i"), {"i": wid}).scalar()
    return None if blob is None else json.loads(blob)


# --------------------------------------------------------------------------- #
# The trigger
# --------------------------------------------------------------------------- #
def test_a_kept_article_revised_in_place_counts_as_new_once(db):
    ids = [_art(db) for _ in range(3)]
    wid = _watch(db)
    assert _pass(db)[0]["new_articles"] == 3
    assert set(_hashes(db, wid)) == {str(a) for a in ids}
    assert _pass(db) == []
    _revise(db, ids[0], "flood again, the page was edited")
    again = _pass(db)
    assert again and again[0]["new_articles"] == 1 and again[0]["n_articles"] == 3, again
    assert _hashes(db, wid)[str(ids[0])] == db.get(Article, ids[0]).hash  # the new hash is recorded at the firing
    for _ in range(2):
        assert _pass(db) == []  # once, never again for the same revision


def test_a_revision_and_a_new_article_count_together(db):
    ids = [_art(db) for _ in range(2)]
    _watch(db)
    _pass(db)
    _revise(db, ids[1], "flood, revised")
    _art(db)
    fired = _pass(db)
    assert fired and fired[0]["new_articles"] == 2, fired


def test_a_revision_that_no_longer_matches_is_not_counted(db):
    ids = [_art(db) for _ in range(2)]
    _watch(db)
    _pass(db)
    _revise(db, ids[0], "a quiet day in the valley")
    assert _pass(db) == []


def test_a_revised_article_the_watch_did_not_keep_is_not_counted(db, monkeypatch):
    """The stated limit: only the kept articles (the 500 highest ids of the firing) are compared."""
    monkeypatch.setattr(W, "_MAX_SEEN", 2)
    ids = [_art(db) for _ in range(4)]
    wid = _watch(db)
    _pass(db)
    assert set(_hashes(db, wid)) == {str(ids[3]), str(ids[2])}
    _revise(db, ids[0], "flood, revised, but not kept")
    assert _pass(db) == []


def test_below_the_threshold_a_revision_waits_like_a_new_article(db):
    ids = [_art(db) for _ in range(2)]
    wid = _watch(db, threshold=2)
    _pass(db)
    _revise(db, ids[0], "a quiet day")  # now one match: below the threshold
    _revise(db, ids[1], "flood, revised")
    assert _pass(db) == []
    _revise(db, ids[0], "flood, back")
    fired = _pass(db)
    assert fired and fired[0]["new_articles"] == 2, fired  # both revisions, counted at the firing that comes
    assert _hashes(db, wid)[str(ids[1])] == db.get(Article, ids[1]).hash


# --------------------------------------------------------------------------- #
# NULL never fires: the upgrade, a merge, an edit
# --------------------------------------------------------------------------- #
def test_the_first_pass_after_the_upgrade_only_records(db):
    """A watch that fired before the column existed has NULL: a revision made before the first pass is recorded, not
    counted; one made after it counts."""
    ids = [_art(db) for _ in range(3)]
    wid = _watch(db)
    _pass(db)
    db.execute(text("UPDATE watches SET last_seen_hashes = NULL WHERE id = :i"), {"i": wid})
    db.commit()
    _revise(db, ids[1], "flood, revised before the first pass")
    assert _pass(db) == []
    assert _hashes(db, wid)[str(ids[1])] == db.get(Article, ids[1]).hash
    _revise(db, ids[2], "flood, revised after it")
    fired = _pass(db)
    assert fired and fired[0]["new_articles"] == 1, fired


def test_the_first_pass_records_only_articles_the_watch_matches(db):
    """A mark also holds the store's top at the firing, which the watch may never have matched; the record-only pass keeps
    hashes only for what it matches now, so revising that top article to match is a new match by its id rule, never a
    revision (the same answer a watch whose hashes came from a firing gives)."""
    a1, a2 = _art(db), _art(db)
    top = _art(db, "a quiet day in the valley")
    wid = _watch(db)
    _pass(db)
    assert set(json.loads(db.execute(text("SELECT last_seen_ids FROM watches")).scalar())) == {a1, a2, top}
    db.execute(text("UPDATE watches SET last_seen_hashes = NULL WHERE id = :i"), {"i": wid})
    db.commit()
    assert _pass(db) == []
    assert set(_hashes(db, wid)) == {str(a1), str(a2)}
    _revise(db, top, "flood now")
    assert _pass(db) == []


def test_stored_ids_of_any_length_cost_one_bounded_read_and_never_break_the_pass(db, caplog):
    """A restored or hand-edited ``last_seen_ids`` can hold more ids than SQLite takes in one statement; the record-only
    pass and the comparison read at most the 501 highest, and another watch still fires."""
    ids = [_art(db) for _ in range(3)]
    far = Article(id=40_001, url="https://x.test/far", canonical_url="https://x.test/far", source_id=1, title="far",
                  content="nothing here", hash="far", language="en")
    db.add(far)  # the store's top above every stored id, so the mark is not lowered and the ids are all kept
    db.commit()
    bad = _watch(db, "flood", threshold=100)
    _watch(db, "valley", threshold=1)
    many = json.dumps(list(range(1, 40_001)))
    hashes = json.dumps({str(i): "x" for i in range(1, 40_001)})
    db.execute(text("UPDATE watches SET last_seen_ids = :s WHERE id = :i"), {"s": many, "i": bad})
    db.commit()
    fired = _pass(db)  # record-only for "bad" (NULL hashes), a first firing for the other
    assert [r["query"] for r in fired] == ["valley"], fired
    assert _hashes(db, bad) is None  # only the 501 highest stored ids are looked at; none of them matches
    assert ids
    db.execute(text("UPDATE watches SET last_seen_hashes = :h WHERE id = :i"), {"h": hashes, "i": bad})
    db.commit()
    import logging

    with caplog.at_level(logging.WARNING):
        _pass(db)  # compares at most the 501 highest stored ids: no error, nothing logged as a failed watch
    assert "could not be evaluated" not in caplog.text


def test_every_hash_read_is_bounded_to_the_kept_ids(db, monkeypatch, caplog):
    """Stored ids and hashes longer than a writer of ours keeps are cut to the _MAX_SEEN + 1 highest before any read, in
    the comparison and in the record-only pass (here with _MAX_SEEN = 2 and ten matching kept ids)."""
    import logging

    monkeypatch.setattr(W, "_MAX_SEEN", 2)
    ids = [_art(db) for _ in range(10)]
    wid = _watch(db, threshold=100)
    real = W._hashes_of
    sizes: list[int] = []

    def spy(session, ids_):
        ids_ = list(ids_)
        sizes.append(len(ids_))
        return real(session, ids_)

    monkeypatch.setattr(W, "_hashes_of", spy)
    db.execute(text("UPDATE watches SET last_seen_ids = :s WHERE id = :i"), {"s": json.dumps(ids), "i": wid})
    db.commit()
    with caplog.at_level(logging.WARNING):
        assert _pass(db) == []  # record-only
    assert sizes and max(sizes) <= 2, sizes
    assert set(_hashes(db, wid)) == {str(ids[-1]), str(ids[-2])}
    sizes.clear()
    every = json.dumps({str(a): "old" for a in ids})  # every id "revised", longer than kept
    db.execute(text("UPDATE watches SET last_seen_hashes = :h, threshold = 1 WHERE id = :i"), {"h": every, "i": wid})
    db.commit()
    with caplog.at_level(logging.WARNING):
        fired = _pass(db)
    assert sizes[0] <= 3, sizes  # the comparison: the 3 highest stored ids at most
    assert fired and fired[0]["new_articles"] == 3, fired
    assert "could not be evaluated" not in caplog.text


def test_a_firing_reads_its_hashes_before_it_changes_the_watch(db, monkeypatch):
    """A read cut at the firing leaves the watch as it was (no firing kept with the previous firing's hashes, which would
    count the same revision twice)."""
    ids = [_art(db) for _ in range(2)]
    wid = _watch(db)
    _pass(db)
    before = _hashes(db, wid)
    _revise(db, ids[0], "flood, revised")

    real = W._hashes_of
    calls: list[int] = []

    def boom(session, ids_):
        calls.append(len(list(ids_)))
        if len(calls) == 1:
            return real(session, ids_)  # the comparison read succeeds: the revision is counted
        raise RuntimeError("read failed")  # the firing's own read fails

    monkeypatch.setattr(W, "_hashes_of", boom)
    assert _pass(db) == []  # this watch's own error, caught in its try: no firing recorded, nothing escapes the pass
    assert len(calls) == 2
    assert _hashes(db, wid) == before
    assert db.execute(text("SELECT count(*) FROM watch_matches")).scalar() == 1
    monkeypatch.undo()
    fired = _pass(db)
    assert fired and fired[0]["new_articles"] == 1, fired


def test_a_watch_that_never_fired_records_nothing_until_it_fires(db):
    _watch(db, threshold=5)
    wid = W.list_watches(db)[0]["id"]
    _art(db)
    assert _pass(db) == []
    assert _hashes(db, wid) is None


@pytest.mark.parametrize("edit", [{"query": "flood OR valley"}, {"filters": {"langs": ["en"]}}])
def test_an_edited_question_clears_the_hashes(db, edit):
    _art(db)
    wid = _watch(db)
    _pass(db)
    assert _hashes(db, wid)
    W.update_watch(db, wid, **edit)
    db.commit()
    assert _hashes(db, wid) is None


def test_a_deleted_id_loses_its_hash_when_the_mark_comes_down(db):
    ids = [_art(db) for _ in range(3)]
    wid = _watch(db)
    _pass(db)
    db.execute(text("DELETE FROM articles WHERE id = :i"), {"i": ids[2]})
    db.commit()
    assert _pass(db) == []
    assert set(_hashes(db, wid)) == {str(ids[0]), str(ids[1])}
    db.execute(text("DELETE FROM articles"))
    db.commit()
    _pass(db)
    assert _hashes(db, wid) is None  # an emptied store keeps no mark and nothing to compare


@pytest.mark.parametrize("blob", ["not json", "[1, 2]", '{"x": "h"}', '{"1": 5}', '{"0": "h"}', '{"²": "h"}', "{}",
                                  '{"' + "9" * 5000 + '": "h"}', '{"' + "9" * 20 + '": "h"}'])
def test_unreadable_stored_hashes_compare_nothing(db, blob):
    ids = [_art(db) for _ in range(2)]
    wid = _watch(db)
    _pass(db)
    db.execute(text("UPDATE watches SET last_seen_hashes = :b WHERE id = :i"), {"b": blob, "i": wid})
    db.commit()
    _revise(db, ids[0], "flood, revised")
    assert _pass(db) == []  # treated as nothing recorded: never fires
    assert W._hash_map(blob) is None or W._hash_map(blob) == {}


def test_an_unreadable_long_key_never_breaks_the_pass_when_the_mark_comes_down(db, caplog):
    """``_lower_mark`` reads the stored hashes outside the per-watch try; a key int() refuses must read as nothing."""
    import logging

    a = _art(db)
    bad = _watch(db, "flood", threshold=1)
    _watch(db, "valley", threshold=1)
    db.execute(text("UPDATE watches SET last_seen_ids = :s, last_seen_hashes = :h WHERE id = :i"),
               {"s": json.dumps([a, 10**9]), "h": '{"' + "9" * 5000 + '": "x"}', "i": bad})
    db.commit()
    with caplog.at_level(logging.WARNING):
        fired = _pass(db)
    assert [r["query"] for r in fired] == ["valley"], fired
    assert "could not be evaluated" not in caplog.text
    _art(db)
    assert "flood" in [r["query"] for r in _pass(db)]  # the watch still fires on a new article


# --------------------------------------------------------------------------- #
# The migration: additive, constant-time, reversible, guarded
# --------------------------------------------------------------------------- #
def _step():
    spec = importlib.util.spec_from_file_location("watch_seen_hashes_step", _STEP)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(conn, fn):
    import alembic.op as op_module

    ops = Operations(MigrationContext.configure(conn))
    op_module._proxy = ops
    try:
        fn()
    finally:
        del op_module._proxy


_OLD_WATCHES = ("CREATE TABLE watches (id INTEGER PRIMARY KEY, name VARCHAR(120) NOT NULL, query TEXT NOT NULL, "
                "threshold INTEGER NOT NULL, window_days INTEGER NOT NULL, enabled BOOLEAN NOT NULL, created_at DATETIME, "
                "last_evaluated_at DATETIME, last_matched_at DATETIME, last_seen_ids TEXT, filters TEXT)")


def test_the_step_adds_one_nullable_column_rewriting_no_row_and_goes_back(tmp_path):
    step = _step()
    assert step.down_revision == "f1150a7c2b9e"
    eng = app_sqlite_engine(tmp_path / "m.db")
    statements: list[str] = []
    sa.event.listen(eng, "before_cursor_execute", lambda c, cur, stmt, *a: statements.append(stmt))
    with eng.begin() as conn:
        conn.exec_driver_sql(_OLD_WATCHES)
        conn.exec_driver_sql("INSERT INTO watches (name, query, threshold, window_days, enabled, last_seen_ids, filters) "
                             "VALUES ('w', 'flood', 3, 7, 1, '[4, 9]', NULL)")
        statements.clear()
        _run(conn, step.upgrade)
        writes = [s for s in statements if not s.lstrip().upper().startswith(("SELECT", "PRAGMA"))]
        assert writes == ["ALTER TABLE watches ADD COLUMN last_seen_hashes TEXT"], writes  # no copy, no back-fill
        cols = {c["name"]: c for c in sa.inspect(conn).get_columns("watches")}
        assert cols["last_seen_hashes"]["nullable"] is True
        assert conn.exec_driver_sql("SELECT last_seen_ids, last_seen_hashes FROM watches").one() == ("[4, 9]", None)
        _run(conn, step.upgrade)  # guarded: the boot self-heal or create_all may have added it first
        _run(conn, step.downgrade)
        assert "last_seen_hashes" not in {c["name"] for c in sa.inspect(conn).get_columns("watches")}
        assert conn.exec_driver_sql("SELECT name, last_seen_ids FROM watches").one() == ("w", "[4, 9]")


def test_the_step_does_nothing_without_the_table(tmp_path):
    step = _step()
    eng = app_sqlite_engine(tmp_path / "e.db")
    with eng.begin() as conn:
        _run(conn, step.upgrade)
        _run(conn, step.downgrade)
        assert "watches" not in sa.inspect(conn).get_table_names()


def test_the_boot_self_heal_adds_it_to_an_older_store(tmp_path):
    from src.database.maintenance import ensure_watch_filters_column

    eng = app_sqlite_engine(tmp_path / "h.db")
    with eng.begin() as conn:
        conn.exec_driver_sql(_OLD_WATCHES)
    assert ensure_watch_filters_column(eng) == ["last_seen_hashes"]
    assert ensure_watch_filters_column(eng) == []


# --------------------------------------------------------------------------- #
# Backup, restore, merge, wipe, export
# --------------------------------------------------------------------------- #
def _store_with_a_fired_watch(path: Path) -> str:
    eng = app_sqlite_engine(path, future=True)
    Base.metadata.create_all(eng)
    with eng.begin() as conn:
        conn.exec_driver_sql("INSERT INTO watches (name, query, threshold, window_days, enabled, last_seen_ids, "
                             "last_seen_hashes) VALUES ('kept', 'flood', 1, 7, 1, '[1, 2]', '{\"1\": \"aa\", \"2\": \"bb\"}')")
    eng.dispose()
    return '{"1": "aa", "2": "bb"}'


def test_a_backup_snapshot_carries_the_hashes_and_a_restore_of_it_reads_them(tmp_path):
    """The backup artifact's database member is a whole snapshot (``snapshot_to_plaintext``); a restore puts that file
    in place, so the hashes come back with the watch they belong to."""
    from src.database.connect import snapshot_to_plaintext

    live = tmp_path / "live.db"
    blob = _store_with_a_fired_watch(live)
    snap = snapshot_to_plaintext(live, tmp_path / "out" / "snap.db")
    con = sqlite3.connect(snap)
    try:
        row = con.execute("SELECT last_seen_ids, last_seen_hashes FROM watches WHERE name = 'kept'").fetchone()
        assert row == ("[1, 2]", blob)
    finally:
        con.close()
    eng = app_sqlite_engine(snap, future=True)
    s = sessionmaker(bind=eng, future=True)()
    try:
        w = s.execute(sa.select(Watch).where(Watch.name == "kept")).scalar_one()
        assert W._hash_map(w.last_seen_hashes) == {1: "aa", 2: "bb"}
    finally:
        s.close()
        eng.dispose()


def test_a_restored_backup_from_before_the_column_reads_null(tmp_path):
    """An older backup has no such column; the upgrade a restore runs adds it as NULL, which never fires."""
    path = tmp_path / "old.db"
    eng = app_sqlite_engine(path)
    with eng.begin() as conn:
        conn.exec_driver_sql(_OLD_WATCHES)
        conn.exec_driver_sql("INSERT INTO watches (name, query, threshold, window_days, enabled, last_seen_ids) "
                             "VALUES ('old', 'flood', 1, 7, 1, '[3]')")
        _run(conn, _step().upgrade)
        assert conn.exec_driver_sql("SELECT last_seen_ids, last_seen_hashes FROM watches").one() == ("[3]", None)


def test_a_merged_watch_starts_with_no_hashes(tmp_path):
    from src.backup.merge import merge_corpus
    from tests.test_derived_carry import _BATCH_META, _backup, _schema

    backup = tmp_path / "backup.db"
    _backup(backup)
    con = sqlite3.connect(backup)
    con.execute("INSERT INTO watches (name, query, threshold, window_days, enabled, last_seen_ids, last_seen_hashes) "
                "VALUES ('incoming', 'flood', 1, 7, 1, '[1, 2]', '{\"1\": \"aa\"}')")
    con.commit()
    con.close()
    target = tmp_path / "target.db"
    _schema(target)
    merge_corpus(backup, target, dict(_BATCH_META))
    con = sqlite3.connect(target)
    try:
        row = con.execute("SELECT last_seen_ids, last_seen_hashes FROM watches WHERE name = 'incoming'").fetchone()
    finally:
        con.close()
    assert row == (None, None)  # the incoming ids and their hashes mean nothing here; NULL never fires


def test_the_panic_wipe_takes_the_hashes_with_the_database(tmp_path, monkeypatch):
    from src import paths
    from src.safety import crypto_erase

    data = tmp_path / "OOS data"
    data.mkdir()
    _store_with_a_fired_watch(data / "open_omniscience.db")
    monkeypatch.setattr(paths, "_memo", None)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["removed"] is True, report
    assert not data.exists()


def test_the_watch_list_and_its_export_never_carry_the_hashes(db):
    """Like ``last_seen_ids``, the hashes are the engine's own memory: the watch list (what the page shows and what a
    person copies out) does not carry them."""
    _art(db)
    _watch(db)
    _pass(db)
    row = W.list_watches(db)[0]
    assert "last_seen_hashes" not in row and "last_seen_ids" not in row
    assert not any(isinstance(v, str) and '"h' in v for v in row.values())


# --------------------------------------------------------------------------- #
# Older versions are unaffected
# --------------------------------------------------------------------------- #
def test_an_older_version_reads_the_store_as_before(db):
    """0.7.0 reads ``last_seen_ids`` as a JSON list whose highest id is the mark, names its own columns, and merges with
    its own column list: all three are unchanged by the new column."""
    ids = [_art(db) for _ in range(3)]
    wid = _watch(db)
    _pass(db)
    ids_blob = db.execute(text("SELECT last_seen_ids FROM watches WHERE id = :i"), {"i": wid}).scalar()
    assert isinstance(json.loads(ids_blob), list) and max(json.loads(ids_blob)) == max(ids)
    old_cols = ("id, name, query, threshold, window_days, enabled, created_at, last_evaluated_at, last_matched_at, "
                "last_seen_ids, filters")
    assert db.execute(text(f"SELECT {old_cols} FROM watches")).one()[1] == "Wflood"  # nosec B608 - fixed test text
    db.execute(text("INSERT INTO watches (name, query, threshold, window_days, enabled, created_at, last_evaluated_at, "
                    "last_matched_at, last_seen_ids, filters) VALUES ('from 0.7', 'x', 1, 7, 1, NULL, NULL, NULL, NULL, "
                    "NULL)"))
    db.commit()
    assert db.execute(text("SELECT last_seen_hashes FROM watches WHERE name = 'from 0.7'")).scalar() is None
