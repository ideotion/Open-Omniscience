"""Row 1106 (R1064): an article's rows leave the per-word top lists with it, by every path that deletes articles.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A list row holds an article's number, a word it held and its counts: after the article is deleted none may stay (R1064 d),
and lists made before the delete trigger lose their leftover rows at the next open, before anything can report the article
gone (R1064 c).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.database import fts, fts_norm, fts_top, segment_open
from tests._app_engine import app_sqlite_engine
from tests.test_fts_top_row1093 import _full, _library, _same_page


@pytest.fixture(autouse=True)
def _small(monkeypatch):
    monkeypatch.setattr(fts_top, "DEPTH", 25)
    monkeypatch.setattr(fts_top, "MAX_DRIFT", 10.0)
    monkeypatch.setattr(fts_top, "MAX_TAIL_FRACTION", 1.0)
    monkeypatch.setattr(fts_top, "MAX_READS", 10_000)
    fts_top.STATS.clear()
    yield
    segment_open.close_all()


_WORDS_TO_LIST = ("harbour", "port", "crane", "rail", "w1*")


def _built(s: Session) -> None:
    for w in _WORDS_TO_LIST:
        assert fts_top.build_term(s, w)
    s.commit()


def _listed(s: Session) -> set[int]:
    return {int(r[0]) for r in s.execute(text(f"SELECT DISTINCT article_id FROM {fts_top.TOP}"))}  # noqa: S608


def _counts_agree(s: Session) -> bool:
    """Every list's recorded row count is the rows it holds (else its pages would all read as moved)."""
    bad = s.execute(text(f"SELECT count(*) FROM {fts_top.WORDS} w WHERE w.n <> "  # noqa: S608
                         f"(SELECT count(*) FROM {fts_top.TOP} t WHERE t.term = w.term)")).scalar()
    return int(bad or 0) == 0


def _rows(s: Session) -> set[tuple[str, int]]:
    return {(str(t), int(a)) for t, a in s.execute(text(f"SELECT term, article_id FROM {fts_top.TOP}"))}  # noqa: S608


def _logged(s: Session) -> set[int]:
    return {int(r[0]) for r in s.execute(text(f"SELECT DISTINCT article_id FROM {fts_top.CHANGES}"))}  # noqa: S608


def _no_trace(s: Session, ids: set[int]) -> bool:
    """No list row and no change-log entry names any of ``ids``."""
    return not (_listed(s) & ids) and not (_logged(s) & ids)


def test_a_single_article_delete_takes_its_list_rows_and_pages_stay_exact(tmp_path, monkeypatch):
    _rng, eng = _library(tmp_path, monkeypatch, 101, n=300)
    with Session(eng) as s:
        _built(s)
        victims = sorted(_listed(s))[:5]
        s.execute(text("UPDATE articles SET content = content || ' x' WHERE id = :i"), {"i": victims[0]})
        s.commit()
        assert victims[0] in _logged(s)  # the trigger must take its change-log entries too
        for v in victims:
            s.execute(text("DELETE FROM articles WHERE id = :i"), {"i": v})
        s.commit()
        assert _no_trace(s, set(victims)) and _counts_agree(s)
        for w in _WORDS_TO_LIST:
            plan = fts_top.plan_of(s, fts.build_match(w, grammar=True))
            got = fts_top.page(s, plan, 10, gate=fts._user_gate())
            s.rollback()
            assert got is not None, w  # still answered from the list, not left "moved" until a rebuild
            assert _same_page(got, _full(s, plan.match, 10)) and not set(got) & set(victims)
    eng.dispose()


def test_a_source_delete_takes_every_list_row_of_its_articles(tmp_path, monkeypatch):
    from src.database.models import Article
    from src.database.source_manager import SourceManager

    _rng, eng = _library(tmp_path, monkeypatch, 103, n=300)
    with Session(eng) as s:
        _built(s)
        ids = {int(r[0]) for r in s.query(Article.id).filter(Article.source_id == 7)}
        assert ids & _listed(s)  # the source's articles are on the lists before
        assert SourceManager(s).delete_source(7)
        s.commit()
        assert not s.query(Article.id).filter(Article.source_id == 7).count()
        assert _no_trace(s, ids) and _counts_agree(s)
    eng.dispose()


def test_an_orm_cascade_delete_takes_the_list_rows(tmp_path, monkeypatch):
    from src.database.models import Article

    _rng, eng = _library(tmp_path, monkeypatch, 107, n=200)
    with Session(eng) as s:
        _built(s)
        aid = sorted(_listed(s))[0]
        s.delete(s.get(Article, aid))
        s.commit()
        assert _no_trace(s, {aid}) and _counts_agree(s)
    eng.dispose()


@pytest.mark.parametrize("rewritten", [False, True])
def test_lists_made_before_the_trigger_lose_their_leftovers_at_the_next_open(tmp_path, monkeypatch, rewritten):
    """R1064 (c): a library whose lists predate the trigger kept rows of deleted articles; the open (ensure_fts, every unlock)
    purges them and adds the trigger and its indexes in one transaction, and then has nothing more to do. Victims never
    rewritten are found by the orphan purge alone; rewritten ones are in the change log too. No other row goes."""
    _rng, eng = _library(tmp_path, monkeypatch, 109, n=300)
    with Session(eng) as s:
        _built(s)
        s.execute(text("DROP TRIGGER article_fts_top_ad"))
        s.execute(text(f"DROP INDEX {fts_top.ARTICLE_INDEX}"))
        s.execute(text(f"DROP INDEX {fts_top.CHANGES_INDEX}"))
        s.commit()
        victims = set(sorted(_listed(s))[:4])
        if rewritten:  # their numbers are in the change log too
            for v in victims:
                s.execute(text("UPDATE articles SET content = content || ' x' WHERE id = :i"), {"i": v})
            s.commit()
            assert victims <= _logged(s)
        else:
            assert not victims & _logged(s)  # only the orphan purge can find these
        kept = _rows(s) - {r for r in _rows(s) if r[1] in victims}
        for v in victims:
            s.execute(text("DELETE FROM articles WHERE id = :i"), {"i": v})
        s.commit()
        assert victims <= _listed(s)  # the old build's trace: left behind
    eng.dispose()
    eng = app_sqlite_engine(Path(str(tmp_path / "lib109" / "open_omniscience.db")))
    fts.ensure_fts(eng)
    with Session(eng) as s:
        assert _no_trace(s, victims) and _counts_agree(s)
        assert _rows(s) == kept  # every other article's rows stay
        names = {str(r[0]) for r in s.execute(text("SELECT name FROM sqlite_master WHERE type IN ('trigger', 'index')"))}
        assert {"article_fts_top_ad", fts_top.ARTICLE_INDEX, fts_top.CHANGES_INDEX} <= names
        assert fts_top.heal_delete_trigger(s.connection()) == -1  # once only
        aid = sorted(_listed(s))[0]
        s.execute(text("DELETE FROM articles WHERE id = :i"), {"i": aid})
        s.commit()
        assert _no_trace(s, {aid})
    eng.dispose()


def test_a_number_given_again_before_the_trigger_keeps_no_old_rows(tmp_path, monkeypatch):
    """Before the trigger, deleting the article with the highest number let SQLite give that number to the next article: the
    old article's rows sat under a live number, which the orphan purge cannot see. The heal takes the rows of every article
    logged since its list was built."""
    _rng, eng = _library(tmp_path, monkeypatch, 131, n=300)
    with Session(eng) as s:
        _built(s)
        s.execute(text("DROP TRIGGER article_fts_top_ad"))
        s.execute(text(f"DROP INDEX {fts_top.ARTICLE_INDEX}"))
        s.commit()
        top = max(_listed(s))  # make the highest number a listed one: articles above it go first, with their rows
        s.execute(text("DELETE FROM keyword_mentions WHERE article_id > :t"), {"t": top})
        s.execute(text(f"DELETE FROM {fts_top.TOP} WHERE article_id > :t"), {"t": top})  # noqa: S608
        s.execute(text("DELETE FROM articles WHERE id > :t"), {"t": top})
        s.execute(text(f"UPDATE {fts_top.WORDS} SET n = (SELECT count(*) FROM {fts_top.TOP} t"  # noqa: S608
                       f" WHERE t.term = {fts_top.WORDS}.term)"))
        assert int(s.execute(text("SELECT max(id) FROM articles")).scalar()) == top
        row = s.execute(text("SELECT source_id, url, canonical_url, title, content, hash FROM articles WHERE id = :i"),
                        {"i": top}).mappings().one()
        s.execute(text("DELETE FROM keyword_mentions WHERE article_id = :i"), {"i": top})
        s.execute(text("DELETE FROM articles WHERE id = :i"), {"i": top})
        s.execute(text("INSERT INTO articles (source_id, url, canonical_url, title, content, hash, canon_version, created_at)"
                       " VALUES (:source_id, :url || '?again', :canonical_url || '?again', 'other', 'nothing alike',"
                       " :hash || 'x', 'url-v2', CURRENT_TIMESTAMP)"), dict(row))
        s.commit()
        assert int(s.execute(text("SELECT max(id) FROM articles")).scalar()) == top  # the number given again
        old = {(str(t), int(a)) for t, a in s.execute(text(f"SELECT term, article_id FROM {fts_top.TOP} WHERE article_id = :i"),  # noqa: S608
                                                         {"i": top})}
        assert old
    eng.dispose()
    eng = app_sqlite_engine(Path(str(tmp_path / "lib131" / "open_omniscience.db")))
    fts.ensure_fts(eng)
    with Session(eng) as s:
        assert top not in _listed(s) and _counts_agree(s)
        answered = 0
        for w in _WORDS_TO_LIST:
            plan = fts_top.plan_of(s, fts.build_match(w, grammar=True))
            got = fts_top.page(s, plan, 10, gate=fts._user_gate())
            s.rollback()
            if got is not None:
                answered += 1
                assert _same_page(got, _full(s, plan.match, 10)) and top not in got, w
        assert answered  # the healed lists still answer, exactly

    eng.dispose()


def test_lists_of_another_layout_get_no_trigger(tmp_path, monkeypatch):
    """A trigger naming columns the tables lack would make every article delete fail: the heal drops such tables whole
    (derived; the next build makes them again) and adds no trigger."""
    _rng, eng = _library(tmp_path, monkeypatch, 137, n=50)
    with Session(eng) as s:
        s.execute(text(f"CREATE TABLE {fts_top.WORDS} (term TEXT PRIMARY KEY, bound REAL)"))
        s.execute(text(f"CREATE TABLE {fts_top.TOP} (term TEXT, article_id INTEGER)"))
        s.commit()
        assert fts_top.heal_delete_trigger(s.connection()) == -1
        s.commit()
        assert not s.execute(text("SELECT 1 FROM sqlite_master WHERE name LIKE 'article_fts_top%'")).fetchone()
        aid = int(s.execute(text("SELECT min(id) FROM articles")).scalar())
        s.execute(text("DELETE FROM keyword_mentions WHERE article_id = :i"), {"i": aid})
        s.execute(text("DELETE FROM articles WHERE id = :i"), {"i": aid})  # deletes still work
        s.commit()
    eng.dispose()


def test_the_lists_and_their_indexes_leave_the_schema_check_clean(tmp_path, monkeypatch):
    """The lists' tables and indexes are ensure_fts's own, not ORM objects: with lists built, the store's schema still matches
    the migrations' head (else the stamp would never advance and a restore would replay migrations, rows 1029/708)."""
    from src.database import migrate

    _rng, eng = _library(tmp_path, monkeypatch, 139, n=100)
    with Session(eng) as s:
        _built(s)
    assert migrate._schema_diffs_vs_head(eng) == []
    eng.dispose()


def test_a_library_without_lists_gets_nothing_at_open(tmp_path, monkeypatch):
    _rng, eng = _library(tmp_path, monkeypatch, 113, n=50)
    with Session(eng) as s:
        assert fts_top.heal_delete_trigger(s.connection()) == -1
        names = {str(r[0]) for r in s.execute(text("SELECT name FROM sqlite_master"))}
        assert "article_fts_top_ad" not in names and fts_top.TOP not in names
    eng.dispose()


def test_a_delete_during_a_build_is_never_listed(tmp_path, monkeypatch):
    """A build reads, then writes under the gate only when the index is exactly as read: an article deleted in between is never
    written onto a list (the build gives up and is made again later)."""
    _rng, eng = _library(tmp_path, monkeypatch, 127, n=200)
    victim: list[int] = []
    from src.database import writer

    real = writer.connection_first

    def deleting(session):  # after the build's reads (their transaction ended), before its write
        if not victim:
            with eng.connect() as other:
                row = other.execute(text("SELECT rowid FROM article_fts WHERE article_fts MATCH 'harbour' ORDER BY rank LIMIT 1")).fetchone()
                victim.append(int(row[0]))
                other.execute(text("DELETE FROM articles WHERE id = :i"), {"i": victim[0]})
                other.commit()
        return real(session)

    monkeypatch.setattr(writer, "connection_first", deleting)
    with Session(eng) as s:
        assert not fts_top.build_term(s, "harbour")  # given up: the index moved
        s.commit()
        assert victim and _no_trace(s, set(victim))
        monkeypatch.setattr(writer, "connection_first", real)
        assert fts_top.build_term(s, "harbour")  # made again, without it
        s.commit()
        assert _no_trace(s, set(victim)) and _counts_agree(s)
    eng.dispose()


def test_the_newsletter_free_copy_carries_no_lists(tmp_path, monkeypatch):
    """The backup copy without newsletters deletes their rows table by table, so the trigger counts nothing down, and the
    lists' totals and bounds were taken over the newsletters: the copy carries no lists (rebuilt when idle after a restore)."""
    import sqlite3

    from src.backup.artifact import _drop_newsletter_rows

    _rng, eng = _library(tmp_path, monkeypatch, 141, n=200)
    with Session(eng) as s:
        _built(s)
        victims = sorted(_listed(s))[:6]
        s.execute(text("UPDATE articles SET newsletter_attached_via = 'mail' WHERE id IN (" + ",".join(map(str, victims)) + ")"))  # noqa: S608
        s.commit()
    eng.dispose()
    con = sqlite3.connect(str(tmp_path / "lib141" / "open_omniscience.db"))
    try:
        fts_norm.register(con)  # as the export's own copy does (artifact.py, row 548)
        con.execute("PRAGMA trusted_schema = ON")
        assert _drop_newsletter_rows(con, vacuum=False) == len(victims)
        con.commit()
    finally:
        con.close()
    eng = app_sqlite_engine(Path(str(tmp_path / "lib141" / "open_omniscience.db")))
    with Session(eng) as s:
        left = s.execute(text("SELECT name FROM sqlite_master WHERE name LIKE 'article_fts_top%'")).fetchall()
        assert not left, left
        assert int(s.execute(text("SELECT count(*) FROM articles")).scalar()) == 200 - len(victims)
    eng.dispose()


def test_a_heal_that_fails_drops_the_lists_and_the_library_opens(tmp_path, monkeypatch):
    """A full disk or a lock during the one-time heal must not keep the library shut, nor leave leftovers without a trigger:
    the lists (derived) are dropped instead and built again when idle."""
    _rng, eng = _library(tmp_path, monkeypatch, 151, n=120)
    with Session(eng) as s:
        _built(s)
        s.execute(text("DROP TRIGGER article_fts_top_ad"))
        s.commit()
        victim = sorted(_listed(s))[0]
        s.execute(text("DELETE FROM articles WHERE id = :i"), {"i": victim})
        s.commit()
    eng.dispose()

    def boom(conn):
        conn.execute(text(fts_top._DELETE_DDL[0]))  # part of the work done, then the failure
        raise OSError("disk full")

    monkeypatch.setattr(fts_top, "heal_delete_trigger", boom)
    eng = app_sqlite_engine(Path(str(tmp_path / "lib151" / "open_omniscience.db")))
    fts.ensure_fts(eng)  # opens
    with Session(eng) as s:
        left = s.execute(text("SELECT name FROM sqlite_master WHERE name LIKE 'article_fts_top%'")).fetchall()
        assert not left, left
        aid = int(s.execute(text("SELECT min(id) FROM articles")).scalar())
        s.execute(text("DELETE FROM keyword_mentions WHERE article_id = :i"), {"i": aid})
        s.execute(text("DELETE FROM articles WHERE id = :i"), {"i": aid})  # deletes still work
        s.commit()
    eng.dispose()


def test_a_list_trigger_left_without_its_tables_goes(tmp_path, monkeypatch):
    """An older build drops the tables but knows only its own triggers: a delete trigger naming missing tables would fail
    every article delete, so the heal drops it."""
    _rng, eng = _library(tmp_path, monkeypatch, 157, n=60)
    with Session(eng) as s:
        _built(s)
        for t in (fts_top.TOP, fts_top.WORDS, fts_top.CHANGES, fts_top.STATE):
            s.execute(text(f"DROP TABLE {t}"))
        s.commit()
        assert s.execute(text("SELECT 1 FROM sqlite_master WHERE name = 'article_fts_top_ad'")).fetchone()
        assert fts_top.heal_delete_trigger(s.connection()) == -1
        s.commit()
        assert not s.execute(text("SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'article_fts_top%'")).fetchone()
        aid = int(s.execute(text("SELECT min(id) FROM articles")).scalar())
        s.execute(text("DELETE FROM keyword_mentions WHERE article_id = :i"), {"i": aid})
        s.execute(text("DELETE FROM articles WHERE id = :i"), {"i": aid})
        s.commit()
    eng.dispose()


def test_a_page_needs_the_delete_trigger(tmp_path, monkeypatch):
    """Without the delete trigger, deletes would leave rows again: pages fall back to the full ranking until the heal adds it."""
    _rng, eng = _library(tmp_path, monkeypatch, 163, n=120)
    with Session(eng) as s:
        _built(s)
        plan = fts_top.plan_of(s, fts.build_match("harbour", grammar=True))
        assert fts_top.page(s, plan, 10, gate=fts._user_gate()) is not None
        s.rollback()
        s.execute(text("DROP TRIGGER article_fts_top_ad"))
        s.commit()
        assert fts_top.page(s, plan, 10, gate=fts._user_gate()) is None
        s.rollback()
    eng.dispose()


def test_rows_of_an_article_rewritten_before_its_list_was_built_stay(tmp_path, monkeypatch):
    """The reused-number purge takes only rows logged AFTER their list's build: an article rewritten before a list was built
    (its entry kept because an older list still needs it) is listed correctly there, and losing those rows would let a page
    treat it as unlisted under the bound."""
    _rng, eng = _library(tmp_path, monkeypatch, 167, n=300)
    with Session(eng) as s:
        _built(s)
        x = sorted(int(r[0]) for r in s.execute(text(f"SELECT article_id FROM {fts_top.TOP} WHERE term = 'port'")))[0]  # noqa: S608
        s.execute(text("UPDATE articles SET content = content || ' port' WHERE id = :i"), {"i": x})
        s.commit()
        assert fts_top.build_term(s, "port")  # built after x's entry; the other lists are older, so the entry stays
        s.commit()
        assert x in _logged(s)
        in_port = {r for r in _rows(s) if r[0] == "port" and r[1] == x}
        assert in_port
        s.execute(text("DROP TRIGGER article_fts_top_ad"))
        s.execute(text(f"DROP INDEX {fts_top.ARTICLE_INDEX}"))
        s.commit()
    eng.dispose()
    eng = app_sqlite_engine(Path(str(tmp_path / "lib167" / "open_omniscience.db")))
    fts.ensure_fts(eng)
    with Session(eng) as s:
        assert in_port <= _rows(s) and _counts_agree(s)
        plan = fts_top.plan_of(s, fts.build_match("port", grammar=True))
        got = fts_top.page(s, plan, 10, gate=fts._user_gate())
        s.rollback()
        assert got is not None and _same_page(got, _full(s, plan.match, 10))
    eng.dispose()


def test_a_heal_whose_transaction_is_lost_drops_the_lists_and_says_so(tmp_path, monkeypatch):
    """A full disk or an I/O error can make SQLite roll the whole transaction back: no savepoint is left, so the lists are
    dropped and the error reaches the caller; the next open has nothing left to heal and opens."""
    import sqlite3

    _rng, eng = _library(tmp_path, monkeypatch, 173, n=120)
    with Session(eng) as s:
        _built(s)
        s.execute(text("DROP TRIGGER article_fts_top_ad"))
        s.commit()
    eng.dispose()
    real = fts_top.heal_delete_trigger

    def lost(conn):
        conn.exec_driver_sql("ROLLBACK")  # what SQLite may do itself on SQLITE_FULL or an I/O error
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(fts_top, "heal_delete_trigger", lost)
    eng = app_sqlite_engine(Path(str(tmp_path / "lib173" / "open_omniscience.db")))
    with pytest.raises(sqlite3.OperationalError):
        fts.ensure_fts(eng)
    monkeypatch.setattr(fts_top, "heal_delete_trigger", real)
    fts.ensure_fts(eng)
    with Session(eng) as s:
        assert not s.execute(text("SELECT 1 FROM sqlite_master WHERE name LIKE 'article_fts_top%'")).fetchone()
    eng.dispose()


def test_a_drop_that_fails_leaves_the_lists_as_they_were(tmp_path, monkeypatch):
    """The fallback drop is one unit: never the triggers gone and the tables left (rewrites would then go unlogged)."""
    _rng, eng = _library(tmp_path, monkeypatch, 179, n=120)
    with Session(eng) as s:
        _built(s)
        s.execute(text("DROP TRIGGER article_fts_top_ad"))
        s.commit()
    eng.dispose()

    def boom(conn):
        raise OSError("disk full")

    def half(con):
        from src.database.fts import _run

        for name in fts_top.TRIGGERS:
            _run(con, f"DROP TRIGGER IF EXISTS {name}")
        raise OSError("still full")

    monkeypatch.setattr(fts_top, "heal_delete_trigger", boom)
    monkeypatch.setattr(fts_top, "drop_all", half)
    eng = app_sqlite_engine(Path(str(tmp_path / "lib179" / "open_omniscience.db")))
    with pytest.raises(OSError, match="still full"):
        fts.ensure_fts(eng)
    with eng.connect() as c:  # the unit itself, with a caller that commits what is left
        with pytest.raises(OSError, match="still full"):
            fts_top.heal_or_drop(c)
        c.commit()
    with Session(eng) as s:
        names = {str(r[0]) for r in s.execute(text("SELECT name FROM sqlite_master WHERE type = 'trigger'"))}
        assert {"article_fts_top_au", "article_fts_top_ai"} <= names
    eng.dispose()


@pytest.mark.skipif(not __import__("src.database.connect", fromlist=["have_driver"]).have_driver(), reason="sqlcipher3 not installed")
def test_an_encrypted_librarys_driver_error_takes_the_fallback_too(tmp_path, monkeypatch):
    """SQLAlchemy wraps only the stdlib driver's errors: on an encrypted library sqlcipher3's arrive bare, and must still
    take the drop path rather than keep the library shut."""
    from sqlcipher3 import dbapi2

    _rng, eng = _library(tmp_path, monkeypatch, 181, n=80)
    with Session(eng) as s:
        _built(s)
        s.execute(text("DROP TRIGGER article_fts_top_ad"))
        s.commit()
    eng.dispose()

    def boom(conn):
        raise dbapi2.OperationalError("database or disk is full")

    monkeypatch.setattr(fts_top, "heal_delete_trigger", boom)
    eng = app_sqlite_engine(Path(str(tmp_path / "lib181" / "open_omniscience.db")))
    fts.ensure_fts(eng)  # opens
    with Session(eng) as s:
        assert not s.execute(text("SELECT 1 FROM sqlite_master WHERE name LIKE 'article_fts_top%'")).fetchone()
    eng.dispose()


def test_a_bug_in_the_heal_leaves_everything_as_it_was(tmp_path, monkeypatch):
    """Only database errors take the drop path: anything else (a bug) is rolled back to before the heal and raised."""
    _rng, eng = _library(tmp_path, monkeypatch, 191, n=80)
    with Session(eng) as s:
        _built(s)
        s.execute(text("DROP TRIGGER article_fts_top_ad"))
        s.execute(text(f"DROP INDEX {fts_top.ARTICLE_INDEX}"))
        s.commit()
        before = {str(r[0]) for r in s.execute(text("SELECT name FROM sqlite_master WHERE name LIKE 'article_fts_top%'"))}
    eng.dispose()

    def bug(conn):
        conn.execute(text(fts_top._DELETE_DDL[0]))
        raise ValueError("a bug")

    monkeypatch.setattr(fts_top, "heal_delete_trigger", bug)
    eng = app_sqlite_engine(Path(str(tmp_path / "lib191" / "open_omniscience.db")))
    with pytest.raises(ValueError):
        fts.ensure_fts(eng)
    with Session(eng) as s:
        after = {str(r[0]) for r in s.execute(text("SELECT name FROM sqlite_master WHERE name LIKE 'article_fts_top%'"))}
        assert after == before
    eng.dispose()
