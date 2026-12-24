"""
Direct unit tests for the additive backup-merge engine (audit PR F).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The merge engine is otherwise exercised only through the subprocess torture
harness (tests/test_db_reliability_torture.py). These tests call
``src.backup.merge.merge_corpus`` DIRECTLY on tiny plaintext SQLite corpora so the
three load-bearing behaviours are pinned in isolation and fast:

  * FK remap — an incoming article's ``source_id`` is rewritten to the LOCAL
    source matched by domain (never the incoming row's id);
  * bit-level dedup — same hash AND same content bytes = duplicate (skipped);
  * conflict — same hash, different content = conflict: LOCAL kept, BOTH reported.

Restore is additive-only: nothing in the working copy is ever overwritten.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from src.backup.merge import merge_corpus
from src.database.models import Article, Base, Source
from src.utils.url_utils import generate_content_hash
from tests._app_engine import app_sqlite_engine

_BATCH_META = {
    "artifact_kind": "oo-backup-2",
    "origin_fingerprint": "test",
    "app_version": "0.0.9",
    "alembic_rev": "head",
    "manifest": None,
}


def _build_corpus(path: Path, sources: list[dict], articles: list[dict]) -> dict:
    """Create a plaintext SQLite corpus with the full schema; return {natural_key: id}.

    ``sources`` rows are dicts with at least ``domain`` (+ optional ``name``);
    ``articles`` rows reference a source by ``domain`` and carry hash/content/etc.
    """
    engine = app_sqlite_engine(path, future=True)
    Base.metadata.create_all(engine)
    now = datetime.now(UTC)
    ids: dict = {}
    with sessionmaker(bind=engine, future=True)() as s:
        dom_to_id: dict[str, int] = {}
        for spec in sources:
            src = Source(name=spec.get("name", spec["domain"]), domain=spec["domain"])
            s.add(src)
            s.flush()
            dom_to_id[spec["domain"]] = src.id
            ids[f"source:{spec['domain']}"] = src.id
        for spec in articles:
            a = Article(
                url=spec["url"],
                canonical_url=spec.get("canonical_url", spec["url"]),
                source_id=dom_to_id[spec["source_domain"]],
                title=spec.get("title", spec["hash"]),
                content=spec["content"],
                hash=spec["hash"],
                language="en",
                created_at=now,
            )
            s.add(a)
            s.flush()
            ids[f"article:{spec['hash']}"] = a.id
        s.commit()
    engine.dispose()
    return ids


def _article_rows(path: Path) -> list[dict]:
    engine = app_sqlite_engine(path, future=True)
    try:
        with engine.connect() as c:
            rows = c.execute(
                text("SELECT hash, content, title, source_id FROM articles ORDER BY hash")
            ).all()
        return [dict(hash=r[0], content=r[1], title=r[2], source_id=r[3]) for r in rows]
    finally:
        engine.dispose()


def test_fk_remap_source_id_by_domain(tmp_path):
    """An incoming article's source_id is remapped to the LOCAL source (matched on
    domain), not carried over as the incoming row's id."""
    working = tmp_path / "working.db"
    staged = tmp_path / "staged.db"
    local_ids = _build_corpus(working, [{"domain": "wire.example", "name": "Wire A"}], [])
    # In the staged corpus, force the wire.example source to a DIFFERENT id (2) by
    # inserting a filler source first, then attach the incoming article to it.
    _build_corpus(
        staged,
        [{"domain": "filler.example"}, {"domain": "wire.example", "name": "Wire B"}],
        [{"url": "https://wire.example/x", "source_domain": "wire.example",
          "hash": generate_content_hash("incoming body"), "content": "incoming body"}],
    )

    counts, batch_id = merge_corpus(staged, working, _BATCH_META)

    assert counts["sources"]["new"] == 1  # filler.example is new
    assert counts["sources"]["duplicate"] == 1  # wire.example already present
    assert counts["sources"]["conflict"] == 1  # same domain, different name -> reported
    assert counts["articles"]["new"] == 1
    # The merged article points at the LOCAL wire.example source id, not the
    # incoming id (which was 2 in the staged DB).
    merged = [a for a in _article_rows(working) if a["content"] == "incoming body"]
    assert len(merged) == 1
    assert merged[0]["source_id"] == local_ids["source:wire.example"], (
        "FK remap failed: article kept the incoming source_id instead of the local one"
    )


def test_merge_reports_step_progress_without_changing_the_result(tmp_path):
    """The progress callback (field ask 2026-07-02: a bar + ETA on the merge phase)
    fires once per table-step with monotonically increasing (done -> total) and never
    alters the merge outcome — and a callback that RAISES can never break the merge."""
    working = tmp_path / "working.db"
    staged = tmp_path / "staged.db"
    art = {"url": "https://s.example/a", "source_domain": "s.example",
           "hash": "hNEW", "content": "incoming"}
    _build_corpus(working, [{"domain": "s.example"}], [])
    _build_corpus(staged, [{"domain": "s.example"}], [art])

    calls: list[tuple[int, int, str]] = []
    counts, _ = merge_corpus(staged, working, _BATCH_META, progress_cb=lambda d, t, n: calls.append((d, t, n)))

    assert counts["articles"]["new"] == 1  # the merge still worked
    assert calls, "the progress callback must fire"
    total = calls[0][1]
    assert [d for d, _, _ in calls] == list(range(1, total + 1))  # 1..total, in order
    assert all(t == total for _, t, _ in calls)
    assert all(isinstance(n, str) and n for _, _, n in calls)  # each step named

    # A raising callback must not break the merge (report-only, wrapped).
    working2 = tmp_path / "working2.db"
    staged2 = tmp_path / "staged2.db"
    _build_corpus(working2, [{"domain": "s.example"}], [])
    _build_corpus(staged2, [{"domain": "s.example"}], [dict(art)])

    def _boom(*_a):
        raise RuntimeError("progress sink exploded")

    counts2, _ = merge_corpus(staged2, working2, _BATCH_META, progress_cb=_boom)
    assert counts2["articles"]["new"] == 1  # merge unaffected by the failing callback


def test_bit_level_dedup_identical_article(tmp_path):
    """Same hash AND identical content bytes = duplicate (skipped, not re-inserted)."""
    working = tmp_path / "working.db"
    staged = tmp_path / "staged.db"
    art = {"url": "https://s.example/a", "source_domain": "s.example",
           "hash": "hSAME", "content": "identical body bytes"}
    _build_corpus(working, [{"domain": "s.example"}], [art])
    _build_corpus(staged, [{"domain": "s.example"}], [dict(art)])

    counts, _ = merge_corpus(staged, working, _BATCH_META)

    assert counts["articles"]["duplicate"] == 1
    assert counts["articles"]["new"] == 0
    assert counts["articles"]["conflict"] == 0
    assert len(_article_rows(working)) == 1  # nothing added


def test_conflict_same_hash_diff_content_keeps_local_reports_both(tmp_path):
    """Same hash, both of them their own text's, different bytes (a layout difference) = conflict: the LOCAL row is kept and BOTH
    values are surfaced (never averaged, never overwritten)."""
    working = tmp_path / "working.db"
    staged = tmp_path / "staged.db"
    _build_corpus(
        working, [{"domain": "s.example"}],
        [{"url": "https://s.example/a", "source_domain": "s.example", "hash": generate_content_hash("One same text"),
          "title": "Local", "content": "One same text"}],
    )
    _build_corpus(
        staged, [{"domain": "s.example"}],
        [{"url": "https://s.example/a", "source_domain": "s.example", "hash": generate_content_hash("One same text"),
          "title": "Incoming", "content": "One\nsame  text"}],
    )

    counts, _ = merge_corpus(staged, working, _BATCH_META)

    assert counts["articles"]["conflict"] == 1
    assert counts["articles"]["new"] == 0
    assert counts["articles"]["duplicate"] == 0
    # Both values reported; local kept.
    conflicts = counts["articles"]["conflicts"]
    assert conflicts and conflicts[0]["hash"] == generate_content_hash("One same text")
    assert conflicts[0]["incoming_title"] == "Incoming"
    assert conflicts[0]["kept"] == "local"
    # The working copy still holds the LOCAL content (never overwritten).
    rows = _article_rows(working)
    assert len(rows) == 1 and rows[0]["content"] == "One same text"


def test_new_rows_recorded_in_merged_rows_provenance(tmp_path):
    """Every inserted row is tracked in merged_rows under its batch_id (provenance)."""
    working = tmp_path / "working.db"
    staged = tmp_path / "staged.db"
    _build_corpus(working, [{"domain": "a.example"}], [])
    _build_corpus(
        staged, [{"domain": "a.example"}],
        [{"url": "https://a.example/1", "source_domain": "a.example",
          "hash": "hNEW", "content": "new body"}],
    )

    counts, batch_id = merge_corpus(staged, working, _BATCH_META)
    assert counts["articles"]["new"] == 1

    engine = app_sqlite_engine(working, future=True)
    try:
        with engine.connect() as c:
            tracked = c.execute(
                text("SELECT COUNT(*) FROM merged_rows WHERE batch_id = :b AND table_name = 'articles'"),
                {"b": batch_id},
            ).scalar()
    finally:
        engine.dispose()
    assert tracked == 1, "the merged article must be recorded in merged_rows provenance"
