"""R856 (4) (docket row 409, stage 4e part 2b): while a source delete is open, the source's remaining articles stay out of
search and every aggregate, and the counters' share of them is taken off at query time.

The slice is :mod:`src.analytics.quarantine_scope`'s one (R101, R830): ``not_counted``, ``NOT_COUNTED_SQL``,
``not_counted_article_ids``, ``not_counted_tally`` (reason ``deletion_pending``) and ``pending_keyword_contributions`` (the
shared mention rows plus the shifts the intent stored for segment rows). Search and the article lists take a literal
``source_id`` exclusion (``main._deletion_pending_gate``), which also runs on a segment's connection."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from src.analytics import quarantine_scope as qs
from src.database import segment_delete
from src.database.models import Article, Base, DerivedMeta
from tests._app_engine import app_sqlite_engine


@pytest.fixture
def db(tmp_path):
    eng = app_sqlite_engine(tmp_path / "c.db")
    Base.metadata.create_all(eng)
    s = Session(eng)
    s.execute(text("INSERT INTO sources (id, name, domain) VALUES (1, 'kept', 'a.test'), (2, 'going', 'b.test'), (3, 'other', 'c.test')"))
    for i, sid in ((1, 1), (2, 1), (3, 2), (4, 2), (5, 3)):
        s.add(Article(id=i, source_id=sid, title=f"t{i}", url=f"https://x.test/{i}", canonical_url=f"https://x.test/{i}",
                      content="c", hash=f"{i:064d}"))
    s.flush()
    s.execute(text("INSERT INTO keywords (id, term, normalized_term, mention_count, article_count) VALUES (10, 'k', 'k', 20, 5)"))
    for aid, cnt in ((1, 1), (2, 2), (3, 4), (4, 8), (5, 1)):
        s.execute(text("INSERT INTO keyword_mentions (keyword_id, article_id, count) VALUES (10, :a, :c)"), {"a": aid, "c": cnt})
    s.commit()
    yield s
    s.close()
    eng.dispose()


def _open_delete(s: Session, source_id: int, shifts: dict | None = None) -> None:
    rec = {"v": 2, "source": source_id, "segments": [1], "shifts": shifts if shifts is not None else {"10": [3, 2]}}
    s.add(DerivedMeta(key=segment_delete.INTENT_PREFIX + str(source_id), value=json.dumps(rec)))
    s.commit()


def test_the_prefix_is_the_one_segment_delete_writes():
    assert qs._INTENT_PREFIX == segment_delete.INTENT_PREFIX


def test_with_no_delete_open_nothing_changes(db):
    assert not qs.any_deleting(db)
    assert sorted(i for (i,) in db.execute(select(Article.id).where(qs.not_counted(Article.id)))) == [1, 2, 3, 4, 5]
    assert "deletion_pending" not in qs.not_counted_tally(db)
    assert qs.pending_keyword_contributions(db) == {}
    from src.api.main import _deletion_pending_gate

    assert _deletion_pending_gate(db) == []


def test_an_open_delete_leaves_its_source_out_of_every_aggregate_form(db):
    _open_delete(db, 2)
    assert qs.any_deleting(db)
    assert sorted(i for (i,) in db.execute(select(Article.id).where(qs.not_counted(Article.id)))) == [1, 2, 5]
    raw = db.execute(text("SELECT article_id FROM keyword_mentions WHERE 1 = 1" + qs.NOT_COUNTED_SQL)).all()
    assert sorted(r[0] for r in raw) == [1, 2, 5]
    assert {3, 4} <= qs.not_counted_article_ids(db)
    assert qs.not_counted_tally(db)["deletion_pending"] == 2


def test_the_counters_share_is_its_shared_mentions_plus_the_stored_segment_shifts(db):
    _open_delete(db, 2, {"10": [3, 2]})
    # Shared: articles 3 and 4, 4 + 8 mentions in 2 articles; segments: the intent's 3 mentions in 2 articles.
    assert qs.pending_keyword_contributions(db) == {10: (15, 4)}
    assert qs.pending_keyword_contributions(db, [10]) == {10: (15, 4)}
    assert qs.pending_keyword_contributions(db, (k for k in [10])) == {10: (15, 4)}, "a generator is read once only"
    assert qs.pending_keyword_contributions(db, [11]) == {}


def test_a_quarantined_or_unscreened_article_is_never_taken_off_twice(db):
    db.execute(text("UPDATE articles SET quarantined = 1 WHERE id = 3"))
    db.commit()
    _open_delete(db, 2, {})
    assert qs.pending_keyword_contributions(db) == {10: (8, 1)}
    assert qs.not_counted_tally(db)["deletion_pending"] == 1


def test_unreadable_shifts_make_the_counters_estimated(db):
    _open_delete(db, 2, {"10": "x"})
    assert qs.deleting_shifts_unreadable(db)
    from src.analytics.store import counter_envelope

    env = counter_envelope(db)
    assert env.basis == "estimated" and "deletion is pending" in env.method


def test_search_and_the_lists_leave_the_source_out_and_keep_the_others(db):
    from src.api.main import _deletion_pending_gate

    _open_delete(db, 2)
    gate = _deletion_pending_gate(db)
    assert sorted(i for (i,) in db.execute(select(Article.id).where(*gate))) == [1, 2, 5]


def test_the_list_and_search_paths_apply_the_gate():
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src/api/main.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fns = {n.name: ast.get_source_segment(src, n) for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert "filters.extend(_deletion_pending_gate(session))" in fns["_query_articles"]
    assert src.count("*_quarantine_gate(adv.include_quarantined), *_deletion_pending_gate(db)") == 2


def test_starting_a_delete_bumps_the_corpus_epoch():
    import inspect

    assert 'bump_corpus_epoch(session, reason="delete_source_started")' in inspect.getsource(segment_delete._start)
