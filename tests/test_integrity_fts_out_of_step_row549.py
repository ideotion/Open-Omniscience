"""Row 549 (Plan: option C): the integrity report carries a SEPARATE search-index verdict, ``fts_index_out_of_step``, beside
the drift verdict and never folded into it.

``fts.out_of_step`` = count(articles) - count(article_fts_docsize), both read in ONE statement (one snapshot, so no ingest
can fall between them). Since row 541 the search gate keeps an index entry whose article is gone, so such an entry gets a
loud, named verdict of its own. Drift, ``drift_found_in`` and the drift method are untouched (the 11-13 reasons for
declining option B: drift routes to reconcile/prune, keeps its meaning across collected bundles, and a slow count must never
downgrade a clean store's drift verdict). A count that cannot run reads "could not check" (R798); no index at all reads
nothing to compare.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from src.database.models import Article, Base, Source
from src.monitoring import integrity
from tests._app_engine import app_sqlite_engine


def _session(url, *, with_fts=True):
    from src.database.fts import ensure_fts
    from src.database.fts_norm import install_pool_hook

    install_pool_hook()
    engine = app_sqlite_engine(url, future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    if with_fts:
        ensure_fts(engine)
    return sessionmaker(bind=engine, future=True, autoflush=False)()


def _seed(db, n=3):
    s = Source(name="S", domain="s.test", enabled=True)
    db.add(s)
    db.commit()
    for i in range(n):
        db.add(Article(url=f"https://s.test/{i}", canonical_url=f"https://s.test/{i}", source_id=s.id, title=f"T{i}",
                       content="harbour figures", hash=f"h{i}", language="en",
                       published_at=datetime(2024, 3, 1, tzinfo=UTC)))
    db.commit()


@pytest.fixture()
def db(tmp_path):
    s = _session(str(tmp_path / "s.db"))
    _seed(s)
    yield s
    s.close()


def _drift_part(r):
    return r["drift"], r["drift_found_in"], r["incomplete_checks"], r["verdict"]


def test_the_drift_checks_have_no_index_check():
    assert not any("fts" in name or "index" in name for name, _ in integrity._VERDICT_CHECKS)


def test_a_clean_store_reads_in_step(db):
    r = integrity.corpus_integrity(db)
    assert r["fts"]["out_of_step"] == 0, r["fts"]
    assert r["fts_index_out_of_step"] is False
    assert r["fts_index_out_of_step_reason"].startswith("in step")
    assert r["drift"] is False and r["verdict"] == "no drift"


def test_a_planted_orphan_sets_the_index_verdict_and_leaves_drift_alone(db):
    before = _drift_part(integrity.corpus_integrity(db))
    db.execute(text("INSERT INTO article_fts(rowid, title, content) VALUES (424242, 'ghost', 'harbour ghost')"))
    db.commit()
    r = integrity.corpus_integrity(db)
    assert r["fts"]["out_of_step"] == -1, r["fts"]
    assert r["fts_index_out_of_step"] is True
    reason = r["fts_index_out_of_step_reason"]
    assert "1 document(s) whose article is gone" in reason and reason.endswith("a search re-index rebuilds it")
    assert _drift_part(r) == before and "fts_index_out_of_step" not in r["drift_found_in"]


def test_an_article_missing_from_the_index_sets_the_index_verdict(db):
    hid = db.execute(text("SELECT id FROM articles ORDER BY id LIMIT 1")).scalar_one()
    db.execute(text("INSERT INTO article_fts(article_fts, rowid, title, content) "
                    "SELECT 'delete', id, title, content FROM articles WHERE id = :i"), {"i": hid})
    db.commit()
    r = integrity.corpus_integrity(db)
    assert r["fts"]["out_of_step"] == 1, r["fts"]
    assert r["fts_index_out_of_step"] is True
    assert "1 article(s) are missing from the search index" in r["fts_index_out_of_step_reason"]
    assert r["drift"] is False


def test_a_store_without_a_search_index_has_nothing_to_compare(tmp_path):
    s = _session(str(tmp_path / "bare.db"), with_fts=False)
    _seed(s)
    try:
        r = integrity.corpus_integrity(s)
        assert r["fts"]["present"] is False and r["fts"]["out_of_step"] is None
        assert r["fts_index_out_of_step"] is False
        assert r["fts_index_out_of_step_reason"] == "no search index: nothing to compare"
    finally:
        s.close()


def test_a_failed_count_reads_could_not_check_and_drift_is_unchanged(db, monkeypatch):
    before = _drift_part(integrity.corpus_integrity(db))
    orig = db.execute

    def fake(stmt, *a, **k):
        if "(SELECT count(*) FROM article_fts_docsize)" in str(stmt) and "count(1) FROM articles" in str(stmt):
            raise RuntimeError("simulated slow count")
        return orig(stmt, *a, **k)

    monkeypatch.setattr(db, "execute", fake)
    r = integrity.corpus_integrity(db)
    assert r["fts"]["out_of_step"] is None
    assert r["fts_index_out_of_step"] is None
    assert r["fts_index_out_of_step_reason"].startswith("could not check")
    assert _drift_part(r) == before


def test_an_index_without_a_document_count_reads_could_not_check(db):
    out = integrity._fts_out_of_step(db, {"present": True, "indexed_status": "unprobeable"})
    assert out == {"out_of_step": None, "verdict": None,
                   "reason": "could not check: the search index has no document count"}


def test_presence_unknown_reads_could_not_check_with_its_own_reason(db):
    out = integrity._fts_out_of_step(db, {"present": None})
    assert out["verdict"] is None and out["reason"] == "could not check: whether a search index exists could not be read"


def test_matching_counts_beside_an_unhealthy_index_do_not_say_in_step(db):
    out = integrity._fts_out_of_step(db, {"present": True, "indexed_status": "ok", "healthy": False})
    assert out["out_of_step"] == 0 and out["verdict"] is False
    assert out["reason"].startswith("counts match, but the index is reported unhealthy")
