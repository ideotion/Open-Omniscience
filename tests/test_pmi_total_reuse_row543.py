"""Row 543 (R877): the PMI denominator is reused only while nothing it reads can have changed.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``associations()`` counted the distinct articles of the whole mention table on every call (3.0 s at 87M rows). The same query
now runs once and its answer is reused (src/analytics/pmi_total.py). These pin that a reuse happens, and that every committed
write that changes the count (an article indexed, deleted, quarantined, queued for screening), a lock or unlock, a library swap,
another engine, an open transaction, a thread holding the gate and a disabled gate each give a fresh count, equal to the live
one.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import event, func, text
from sqlalchemy.orm import sessionmaker

from src.analytics import pmi_total
from src.analytics import queries as q
from src.analytics.extract import BaselineExtractor
from src.analytics.store import index_article
from src.database.models import Article, Base, KeywordMention, Source
from tests._app_engine import app_sqlite_engine

TEXTS = [
    "The Senate debated sanctions on Russia over the federal budget crisis.",
    "Russia responded to the sanctions while the budget debate continued.",
    "Sanctions and the budget dominated the Senate session on Russia.",
]


def _engine(tmp_path, name="c.db"):
    engine = app_sqlite_engine(tmp_path / name, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return engine


def _add(s, i, text_="Climate policy entered the budget debate in the Senate."):
    a = Article(
        url=f"https://x.test/{i}", canonical_url=f"https://x.test/{i}", source_id=1, title="T", content=text_,
        hash=f"h{i}", language="en", published_at=datetime(2024, 3, 1, tzinfo=UTC), created_at=datetime.now(UTC),
    )
    s.add(a)
    s.commit()
    index_article(s, a, extractor=BaselineExtractor())
    s.commit()
    return a


@pytest.fixture()
def corpus(tmp_path):
    pmi_total.forget()
    engine = _engine(tmp_path)
    Session = sessionmaker(bind=engine, future=True)
    s = Session()
    s.add(Source(name="S", domain="x.test", country="fr"))
    s.commit()
    for i, t in enumerate(TEXTS):
        _add(s, i, t)
    s.close()
    counts: list[str] = []

    def _count(conn, cursor, statement, parameters, context, executemany):
        # The denominator alone: the distinct-article count over the mention table that names no keyword.
        low = statement.lower()
        if low.startswith("select count(distinct(keyword_mentions_all.article_id))") and "keyword_id" not in low:
            counts.append(statement)

    event.listen(engine, "before_cursor_execute", _count)
    yield engine, Session, counts
    event.remove(engine, "before_cursor_execute", _count)
    engine.dispose()
    pmi_total.forget()


def _live(s) -> int:
    return int(s.query(func.count(func.distinct(KeywordMention.article_id))).scalar() or 0)


def _total(Session) -> int:
    with Session() as s:
        return pmi_total.corpus_article_total(s)


def test_a_second_call_reuses_the_count(corpus):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    assert _total(Session) == 3
    assert len(counts) == 1, "the second call counted again"


def test_associations_reads_the_reused_count_and_says_the_live_one(corpus, monkeypatch):
    engine, Session, counts = corpus
    import threading
    import traceback

    bumps: list[str] = []
    real_bump = pmi_total._bump

    def _traced_bump() -> None:
        frames = [f"{f.filename.rsplit('/', 2)[-1]}:{f.lineno} {f.name}" for f in traceback.extract_stack(limit=12)[:-1]]
        bumps.append(f"{threading.current_thread().name}: " + " < ".join(reversed(frames)))
        real_bump()

    monkeypatch.setattr(pmi_total, "_bump", _traced_bump)
    with Session() as s:
        first = q.associations(s, "sanctions", min_cooccur=1)
        seen = [_why(s, engine)]
        second = q.associations(s, "sanctions", min_cooccur=1)
        seen.append(_why(s, engine))
        assert first == second
        assert first["corpus_articles"] == _live(s) == 3
    # The two readings name what moved when the reuse misses (a macOS-only miss on the R856 branches, row 559).
    assert len(counts) == 1, _diff(seen, counts) + "\nbumps " + "\n".join(bumps) + f"\nthreads {[t.name for t in threading.enumerate()]}"


def _diff(seen, counts) -> str:
    """One short line per stamp part that differs between the two readings, and where each count statement starts and ends."""
    a, b = seen
    names = ("holds_ended", "checkins_after_write", "library_generation", "era", "files")
    lines = [f"flags {[{k: r[k] for k in ('reusable', 'gate', 'held', 'in_tx')} for r in seen]}"]
    sa, sb = a["stamp"], b["stamp"]
    if sa is None or sb is None:
        lines.append(f"stamp None: {sa is None} {sb is None}")
    else:
        lines += [f"{n}: {x!r} -> {y!r}" for n, x, y in zip(names, sa, sb, strict=True) if x != y]
    lines.append(f"cache after first {list(a['cache'].values())!r}")
    lines.append(f"stamp after first {sa!r}")
    lines += [f"count {i}: {c[:60]!r} ... {c[-160:]!r}" for i, c in enumerate(counts)]
    return "\n".join(lines)


def _why(s, engine):
    """What decides a reuse, read now: whether this session may reuse at all, and the stamp it would be filed under."""
    from src.database.writer import gate_enabled, write_gate

    dbapi = s.connection().connection.dbapi_connection
    return {
        "reusable": pmi_total._reusable_here(s) is not None,
        "gate": gate_enabled(),
        "held": write_gate.held_by_current_thread(),
        "in_tx": getattr(dbapi, "in_transaction", None),
        "stamp": pmi_total._stamp(engine),
        "cache": {k: v.stamp for k, v in pmi_total._CACHE.items()},
    }


def test_an_indexed_article_between_two_calls_changes_the_answer(corpus):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    with Session() as s:
        _add(s, 10)
    assert _total(Session) == 4
    with Session() as s:
        assert _live(s) == 4


def test_a_deleted_article_between_two_calls_changes_the_answer(corpus):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    with Session() as s:
        s.execute(text("DELETE FROM keyword_mentions WHERE article_id = 1"))
        s.commit()
    assert _total(Session) == 2


def test_a_quarantine_between_two_calls_changes_the_answer(corpus):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    with Session() as s:
        s.execute(text("UPDATE articles SET quarantined = 1 WHERE id = 2"))
        s.commit()
    assert _total(Session) == 2


def test_an_article_queued_for_screening_changes_the_answer(corpus):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    with Session() as s:
        s.execute(text("INSERT INTO screening_pending (article_id) VALUES (3)"))
        s.commit()
    assert _total(Session) == 2


def test_a_write_through_the_engine_without_a_session_changes_the_answer(corpus):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM keyword_mentions WHERE article_id = 3"))
    assert _total(Session) == 2


def test_a_disposal_drops_the_kept_count(corpus, monkeypatch):
    engine, Session, counts = corpus
    _total(Session)
    from src.database import session as app_session

    monkeypatch.setattr(app_session.engine, "dispose", lambda *a, **k: None)
    monkeypatch.setattr(app_session, "_close_segments", lambda: None)
    app_session.dispose_engine()
    _total(Session)
    assert len(counts) == 2


def test_a_library_swap_drops_the_kept_count(corpus, monkeypatch):
    engine, Session, counts = corpus
    from src.database import library_generation

    _total(Session)
    now = library_generation.current()
    monkeypatch.setattr(library_generation, "current", lambda: now + 1)
    _total(Session)
    assert len(counts) == 2


def test_another_engine_never_reads_this_engines_count(corpus, tmp_path):
    engine, Session, counts = corpus
    assert _total(Session) == 3
    other = _engine(tmp_path, "other.db")
    try:
        with sessionmaker(bind=other, future=True)() as s:
            assert pmi_total.corpus_article_total(s) == 0
    finally:
        other.dispose()


def test_inside_an_open_transaction_it_counts_and_keeps_nothing(corpus):
    engine, Session, counts = corpus
    with Session() as s:
        s.execute(text("UPDATE sources SET country = 'de' WHERE id = 1"))  # a DML opens the driver's transaction
        assert pmi_total.corpus_article_total(s) == 3
        s.rollback()
    assert pmi_total._CACHE == {}
    assert len(counts) == 1


def test_a_thread_holding_the_gate_counts_afresh(corpus):
    engine, Session, counts = corpus
    from src.database.writer import write_lock

    _total(Session)
    with write_lock():
        _total(Session)
        _total(Session)
    assert len(counts) == 3


def test_a_disabled_gate_never_reuses(corpus, monkeypatch):
    engine, Session, counts = corpus
    monkeypatch.setenv("OO_WRITE_GATE", "0")
    _total(Session)
    _total(Session)
    assert len(counts) == 2


def test_a_date_window_is_kept_apart_from_the_corpus_wide_count(corpus):
    engine, Session, counts = corpus
    with Session() as s:
        assert pmi_total.corpus_article_total(s) == 3
        assert pmi_total.corpus_article_total(s, "2030-01-01", None) == 0
        assert pmi_total.corpus_article_total(s, "2030-01-01", None) == 0
        assert pmi_total.corpus_article_total(s) == 3
    assert len(counts) == 2


def _only(monkeypatch, keep: str) -> None:
    """Freeze the gate count, the pool count and the file marks except ``keep``, so a test proves that one key alone catches
    its writes (the library generation and the era do not move in these tests)."""
    real = pmi_total._stamp
    kept = {"gate": 0, "checkins": 1, "files": 4}[keep]

    def frozen(engine):
        st = real(engine)
        return None if st is None else tuple(v if i in (kept, 2, 3) else "frozen" for i, v in enumerate(st))

    monkeypatch.setattr(pmi_total, "_stamp", frozen)


def test_the_end_of_a_gate_hold_moves_the_stamp(corpus):
    engine, Session, counts = corpus
    from src.database.writer import write_lock

    before = pmi_total._stamp(engine)
    with write_lock():
        assert pmi_total._stamp(engine)[0] == before[0]  # a hold that has not ended moves nothing yet
    assert pmi_total._stamp(engine)[0] == before[0] + 1


def test_a_drain_commit_under_the_gate_is_caught_by_the_gate_alone(corpus, monkeypatch):
    """The post-import drain writes each batch inside the write gate: with the file marks and the pool count frozen, the
    end of its hold alone makes the next call count again."""
    engine, Session, counts = corpus
    from src.database.writer import write_lock

    _only(monkeypatch, "gate")
    assert _total(Session) == 3
    with write_lock(), Session() as s:
        _add(s, 20)
    assert _total(Session) == 4


def test_a_write_through_the_engine_is_caught_by_the_pool_count_alone(corpus, monkeypatch):
    engine, Session, counts = corpus
    _only(monkeypatch, "checkins")
    assert _total(Session) == 3
    with engine.begin() as conn:  # no session, no gate
        conn.execute(text("DELETE FROM keyword_mentions WHERE article_id = 2"))
    assert _total(Session) == 2


def test_another_programs_write_is_caught_by_the_file_marks_alone(corpus, tmp_path, monkeypatch):
    """A raw driver connection, as a script run beside the app would hold: no gate, no pool, only the file."""
    import sqlite3

    engine, Session, counts = corpus
    _only(monkeypatch, "files")
    assert _total(Session) == 3
    raw = sqlite3.connect(str(tmp_path / "c.db"))
    try:
        raw.execute("DELETE FROM keyword_mentions WHERE article_id = 1")
        raw.commit()
    finally:
        raw.close()
    assert _total(Session) == 2


def test_a_file_put_in_place_of_the_library_moves_the_file_marks(corpus, tmp_path):
    """A restore or repair swap puts another file under the library's name (it also moves the library generation, and the
    swap's own disposal moves the era): the inode alone already tells the two apart."""
    import os
    import shutil

    engine, Session, counts = corpus
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    shutil.copyfile(tmp_path / "c.db", tmp_path / "copy.db")
    before = pmi_total._file_marks(engine)  # after the checkpoint, so only the replace can move it
    os.replace(tmp_path / "copy.db", tmp_path / "c.db")
    after = pmi_total._file_marks(engine)
    assert after[0][2] != before[0][2], "the inode alone tells the two files apart"


def test_a_write_that_opens_with_a_comment_or_a_with_is_seen(corpus, monkeypatch):
    engine, Session, counts = corpus
    _only(monkeypatch, "checkins")
    assert _total(Session) == 3
    with engine.begin() as conn:
        conn.execute(text("/* tidy */ -- one line\n DELETE FROM keyword_mentions WHERE article_id = 1"))
    assert _total(Session) == 2
    with engine.begin() as conn:
        conn.execute(text("WITH gone AS (SELECT 2 AS id) DELETE FROM keyword_mentions WHERE article_id IN (SELECT id FROM gone)"))
    assert _total(Session) == 1


def test_a_connection_held_across_two_commits_is_seen_after_each(corpus, monkeypatch):
    engine, Session, counts = corpus
    _only(monkeypatch, "checkins")
    with engine.connect() as conn:
        assert _total(Session) == 3
        conn.execute(text("DELETE FROM keyword_mentions WHERE article_id = 1"))
        conn.commit()
        assert _total(Session) == 2  # counted at the commit, the connection still held
        conn.execute(text("DELETE FROM keyword_mentions WHERE article_id = 2"))
        conn.commit()
        assert _total(Session) == 1


def test_a_session_on_the_gate_moves_the_gate_key_through_its_own_release(corpus, monkeypatch):
    """The app's sessions take the gate at the first write and give it back when the transaction ends, after the commit:
    the same hooks attached to this test's sessions, with the other keys frozen."""
    engine, Session, counts = corpus
    from src.database import writer

    for name, fn in (("before_flush", writer._on_before_flush), ("do_orm_execute", writer._on_orm_execute),
                     ("after_transaction_end", writer._on_after_transaction_end)):
        event.listen(Session, name, fn)
    try:
        _only(monkeypatch, "gate")
        assert _total(Session) == 3
        with Session() as s:
            s.execute(text("UPDATE articles SET quarantined = 1 WHERE id = 3"))
            s.commit()
        assert not writer.write_gate.held_by_current_thread()
        assert _total(Session) == 2
    finally:
        for name, fn in (("before_flush", writer._on_before_flush), ("do_orm_execute", writer._on_orm_execute),
                         ("after_transaction_end", writer._on_after_transaction_end)):
            event.remove(Session, name, fn)
