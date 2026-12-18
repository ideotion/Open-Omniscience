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

from src.database import fts, fts_top, segment_open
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


def _no_trace(s: Session, ids: set[int]) -> bool:
    return not (_listed(s) & ids)


def test_a_single_article_delete_takes_its_list_rows_and_pages_stay_exact(tmp_path, monkeypatch):
    _rng, eng = _library(tmp_path, monkeypatch, 101, n=300)
    with Session(eng) as s:
        _built(s)
        victims = sorted(_listed(s))[:5]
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


def test_lists_made_before_the_trigger_lose_their_leftovers_at_the_next_open(tmp_path, monkeypatch):
    """R1064 (c): a library whose lists predate the trigger kept rows of deleted articles; the open (ensure_fts, every unlock)
    purges them and adds the trigger and its index in one transaction, and then has nothing more to do."""
    _rng, eng = _library(tmp_path, monkeypatch, 109, n=300)
    with Session(eng) as s:
        _built(s)
        s.execute(text("DROP TRIGGER article_fts_top_ad"))
        s.execute(text(f"DROP INDEX {fts_top.ARTICLE_INDEX}"))
        s.commit()
        victims = set(sorted(_listed(s))[:4])
        for v in victims:
            s.execute(text("DELETE FROM articles WHERE id = :i"), {"i": v})
        s.commit()
        assert victims <= _listed(s)  # the old build's trace: left behind
    eng.dispose()
    eng = app_sqlite_engine(Path(str(tmp_path / "lib109" / "open_omniscience.db")))
    fts.ensure_fts(eng)
    with Session(eng) as s:
        assert _no_trace(s, victims) and _counts_agree(s)
        names = {str(r[0]) for r in s.execute(text("SELECT name FROM sqlite_master WHERE type IN ('trigger', 'index')"))}
        assert {"article_fts_top_ad", fts_top.ARTICLE_INDEX} <= names
        assert fts_top.heal_delete_trigger(s.connection()) == -1  # once only
        aid = sorted(_listed(s))[0]
        s.execute(text("DELETE FROM articles WHERE id = :i"), {"i": aid})
        s.commit()
        assert _no_trace(s, {aid})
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
