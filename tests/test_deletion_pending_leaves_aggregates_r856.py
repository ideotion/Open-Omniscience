"""R856 (4) (docket row 409, stage 4e part 2b): while a source delete is open, the source's remaining articles stay out of
search and every aggregate, and the counters' share of them is taken off at query time.

The slice is :mod:`src.analytics.quarantine_scope`'s one (R101, R830): ``not_counted``, ``NOT_COUNTED_SQL``,
``not_counted_article_ids``, ``not_counted_tally`` (reason ``deletion_pending``) and ``pending_keyword_contributions`` (the
shared mention rows plus the shifts the intent stored for segment rows). Search and the article lists take a literal
``source_id`` exclusion (``main._deletion_pending_gate``: a literal id list, read once per data version, which a segment's
connection runs too and which leaves the default browse answered by its index)."""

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

    assert _deletion_pending_gate(db) == []  # read (and cached for this data version) before the delete
    _open_delete(db, 2)  # a commit: the data version moves, so the next read sees the intent
    gate = _deletion_pending_gate(db)
    assert sorted(i for (i,) in db.execute(select(Article.id).where(*gate))) == [1, 2, 5]
    # A literal list, no subquery: what a segment's connection (no derived_meta) runs.
    assert "derived_meta" not in str(select(Article.id).where(*gate).compile(compile_kwargs={"literal_binds": True}))


def test_the_list_and_search_paths_apply_the_gate():
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src/api/main.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fns = {n.name: ast.get_source_segment(src, n) for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    body = fns["_query_articles"]
    assert body.index("_dgate = _deletion_pending_gate(session)") > body.index("_timer = _new_search_timer("), "read after the clock starts"
    assert "*_q_gate, *_dgate" in fns["_query_articles"]
    assert "[*filters, *_dgate]" in fns["_query_articles"]
    # Row 504's resolve: the gate rides with the filters (the index form reads no q_gate condition; a filter sends it to the
    # row form, which applies it).
    assert "resolve_rows(\n            session, id_q, fts_ids, _q_gate, [*filters, *_dgate], sort_by" in body
    assert fns["_browse_total_with_source"].count("*_deletion_pending_gate(session)") == 2
    # An explicit id set, in the list and in its file (run by test_article_id_set_row1465.py).
    assert "*_deletion_pending_gate(session)" in fns["_article_id_set"] and src.count("= _article_id_set(") == 2


def test_the_fts_resolve_leaves_the_source_out_in_either_form(db):
    from src.api.fts_resolve import resolve_rows
    from src.api.main import _deletion_pending_gate

    id_q = db.query(Article.id)
    _open_delete(db, 2)
    gate = _deletion_pending_gate(db)
    for sort_by in (None, "relevance", "published_at"):
        rows, _form = resolve_rows(db, id_q, [1, 2, 3, 4, 5], [], [*gate], sort_by, plain_gate=True)
        assert sorted(r[0] for r in rows) == [1, 2, 5], sort_by


def test_starting_a_delete_bumps_the_corpus_epoch():
    import inspect

    assert 'bump_corpus_epoch(session, reason="delete_source_started")' in inspect.getsource(segment_delete._start)


# --- the readers the two security reads of part 2b found outside the slice -----------------------------------------------


def test_the_corpus_wide_top_keywords_take_the_leaving_share_off_and_reorder(db):
    from src.analytics.queries import _counter_rows_without_pending
    from src.database.models import Keyword

    db.execute(text("INSERT INTO keywords (id, term, normalized_term, mention_count, article_count) VALUES (11, 'j', 'j', 6, 1)"))
    db.execute(text("INSERT INTO keyword_mentions (keyword_id, article_id, count) VALUES (11, 5, 6)"))
    db.commit()
    q = db.query(Keyword, Keyword.mention_count.label("m"), Keyword.article_count.label("arts")).filter(Keyword.mention_count > 0)
    assert [(k.id, m, a) for k, m, a in _counter_rows_without_pending(db, q, 2)] == [(10, 20, 5), (11, 6, 1)]
    _open_delete(db, 2, {"10": [3, 2]})
    # 20 - (4 + 8 shared + 3 in segments) = 5 mentions, 5 - 4 = 1 article: below keyword 11 now.
    assert [(k.id, m, a) for k, m, a in _counter_rows_without_pending(db, q, 2)] == [(11, 6, 1), (10, 5, 1)]
    assert [k.id for k, _m, _a in _counter_rows_without_pending(db, q, 1)] == [11]


def test_user_facing_text_search_leaves_the_source_out(db):
    from src.database import fts

    gate = fts._user_gate()
    assert qs._DELETING_SOURCES_SQL in gate
    where = "a.quarantined IS NOT 1 AND a.source_id NOT IN (" + qs._DELETING_SOURCES_SQL + ")"
    assert sorted(r[0] for r in db.execute(text("SELECT a.id FROM articles a WHERE " + where))) == [1, 2, 3, 4, 5]
    _open_delete(db, 2)
    assert sorted(r[0] for r in db.execute(text("SELECT a.id FROM articles a WHERE " + where))) == [1, 2, 5]
    # The gate itself, run as the ranked query runs it (a stand-in index table keyed by rowid), in row 541's id-list form:
    db.execute(text("CREATE TEMP TABLE article_fts (x INTEGER)"))
    db.execute(text("INSERT INTO article_fts (rowid, x) VALUES (1, 0), (2, 0), (3, 0), (4, 0), (5, 0)"))
    hits = "SELECT article_fts.rowid FROM article_fts WHERE 1" + gate
    assert sorted(r[0] for r in db.execute(text(hits))) == [1, 2, 5]
    assert gate.startswith(fts._QUARANTINE_GATE) and "EXISTS" not in gate, "no article row is read per match (row 541)"
    fwhere, _p = fts._field_only_sql("author:x", exclude_quarantined=True, expand=None, near_default=10, exact=False, neg=None)
    assert qs._DELETING_SOURCES_SQL in fwhere
    raw, _p = fts._field_only_sql("author:x", exclude_quarantined=False, expand=None, near_default=10, exact=False, neg=None)
    assert qs._DELETING_SOURCES_SQL not in raw, "eval harnesses and segment search keep the raw match set"


def test_the_feed_the_briefing_evidence_and_the_per_source_counts_leave_it_out(db):
    from src.analytics.source_article_counts import (
        _fallback_unquarantined,
        unquarantined_counts_by_source,
    )
    from src.api.feed import _visible
    from src.database.models import Source

    _open_delete(db, 2)
    clause = _visible(Article, Source)[-1]
    assert sorted(i for (i,) in db.execute(select(Article.id).where(clause))) == [1, 2, 5]
    assert 2 not in unquarantined_counts_by_source(db)
    assert 2 not in {int(s) for s, _n in db.execute(_fallback_unquarantined())}
    import inspect

    from src.briefing import producers

    assert "deleting_sources_select" in inspect.getsource(producers)


def test_the_coverage_map_signature_moves_with_an_open_delete_and_not_otherwise(db):
    from src.analytics.columnar import _coverage_slice_signature

    before = _coverage_slice_signature(db)
    assert before.count(":") == 1, "no delete open: the signature a built map recorded, so nothing rebuilds for this change"
    _open_delete(db, 2)
    assert _coverage_slice_signature(db) == before + ":2"


def test_the_list_gate_is_never_cached_from_a_snapshot_older_than_its_version(db, monkeypatch):
    """Security re-read: a session already in a read transaction reads live, so a delete committed after its snapshot began
    is never stored as "no delete open" under the newer version."""
    from src.api import insights
    from src.api import main as m

    keys: list[str] = []
    monkeypatch.setattr(insights, "_data_version", lambda bind: "7")
    monkeypatch.setattr(insights, "_cached", lambda key, compute, **_k: keys.append(key) or compute())
    db.execute(select(Article.id)).all()  # a read transaction is open
    assert db.in_transaction()
    assert m._deletion_pending_gate(db) == [] and keys == [], "read live, nothing cached"
    db.commit()
    assert m._deletion_pending_gate(db) == []
    assert len(keys) == 1 and keys[0].startswith("deleting-sources|") and keys[0].endswith("|7")
    assert keys[0].split("|")[2].count(":") == 1, "the store's (device, inode) is in the key"


def test_instant_title_search_leaves_the_source_out():
    import inspect

    from src.database import fts_title

    assert "_deleting_sources_sql()" in inspect.getsource(fts_title)
    assert qs._DELETING_SOURCES_SQL == fts_title._deleting_sources_sql()


def test_the_exact_count_of_a_capped_search_is_taken_after_the_gated_resolve():
    # Row 509's count (count_all=True) returns the resolve's length: the deletion gate rides in that resolve's filters,
    # so a source with a delete open is out of the exact total as it is out of the list.
    import inspect

    from src.api import main

    src = inspect.getsource(main._query_articles)
    resolve = src.index("resolve_rows(\n            session, id_q, fts_ids, _q_gate, [*filters, *_dgate]")
    counted = src.index("return [], len(id_rows)")
    assert resolve < counted


def test_the_segment_ranking_takes_the_leaving_sources_as_a_literal_integer_list():
    # Row 541 gates the ranking in every file; a segment has no derived_meta, so its gate names the leaving sources.
    from src.database import fts

    sql, _p = fts._ranked_sql("x", "", {}, weights=(1.0, 1.0), exclude_quarantined=True, limit=5, with_score=True, leaving=[7, 3, 7])
    assert fts._QUARANTINE_GATE in sql and "derived_meta" not in sql
    assert "source_id IN (3,7)" in sql
    none, _p = fts._ranked_sql("x", "", {}, weights=(1.0, 1.0), exclude_quarantined=True, limit=5, with_score=True, leaving=[])
    assert "source_id IN" not in none and "derived_meta" not in none
    shared, _p = fts._ranked_sql("x", "", {}, weights=(1.0, 1.0), exclude_quarantined=True, limit=5, with_score=True)
    assert "derived_meta" in shared, "the shared file reads the open intents itself"


def test_the_segment_search_reads_the_leaving_sources_for_its_gate():
    import inspect

    from src.database import segment_search

    src = inspect.getsource(segment_search.search_everywhere)
    assert "deleting_sources_select()" in src and "leaving=leaving" in src
