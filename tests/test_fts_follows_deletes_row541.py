"""Row 541 (R875), the coordinator's condition: every ordinary path that removes an article row removes its search-index
entry in the same transaction, so an index entry whose row is gone can only come from damage.

The search's quarantine gate became ``rowid NOT IN (the quarantined ids)`` (``fts._QUARANTINE_GATE``). Unlike the per-row
form it replaced it does not itself drop an index entry whose article row is gone, so that has to be true by construction.
It is: ``article_fts`` is kept in step by the ``article_fts_ad`` AFTER DELETE trigger, which SQLite runs inside the
statement that deletes the row (an ORM delete, a Core delete, a raw one, or a foreign-key cascade alike). One test per
path that deletes articles, in the shared file here and in segment files in ``tests/test_segment_delete.py``:

- a source delete (``SourceManager.delete_source``; with segments, ``segment_delete``), and its rollback;
- the live removal of imported newsletters (``email.delete_imported_newsletters``, chunked Core deletes);
- the newsletter filter on a backup's snapshot copy (``artifact._drop_newsletter_articles``; today it raises on a store with
  the transforming triggers, before deleting anything: see its test);
- a restore (``merge.merge_corpus``): the working copy's index is built from the rows the merge writes, never copied from
  the incoming file, so an incoming index out of step (an imported copy is filtered with its triggers dropped, row 432)
  never reaches it;
- a pending segment delete finished later (``tests/test_segment_delete.py``).

There is no article delete and no quarantine purge: quarantine is a reversible stamp. The guard at the end pins the list
of statements that delete article rows and that nothing in ``src`` drops the delete trigger outside the heal that puts it
back.
"""

from __future__ import annotations

import ast
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from src.database.models import Article, Base, Source
from tests._app_engine import app_sqlite_engine


def _session(url):
    from src.database.fts import ensure_fts
    from src.database.fts_norm import install_pool_hook

    install_pool_hook()
    engine = app_sqlite_engine(url, future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    return sessionmaker(bind=engine, future=True, autoflush=False)()


def _in_step(db) -> tuple[set[int], set[int]]:
    arts = {r[0] for r in db.execute(text("SELECT id FROM articles"))}
    docs = {r[0] for r in db.execute(text("SELECT id FROM article_fts_docsize"))}
    return arts, docs


def _src(db, name, domain):
    s = Source(name=name, domain=domain, enabled=True)
    db.add(s)
    db.commit()
    return s


def _article(db, source_id, h, words="harbour figures"):
    db.add(Article(url=f"https://x.test/{h}", canonical_url=f"https://x.test/{h}", source_id=source_id, title=f"T-{h}",
                   content=words, hash=h, language="en", published_at=datetime(2024, 3, 1, tzinfo=UTC)))
    db.commit()


@pytest.fixture()
def db(tmp_path):
    s = _session(str(tmp_path / "s.db"))
    yield s
    s.close()


def _seed(db):
    gone, kept = _src(db, "Gone", "gone.test"), _src(db, "Kept", "kept.test")
    for i in range(3):
        _article(db, gone.id, f"g{i}")
    for i in range(2):
        _article(db, kept.id, f"k{i}")
    arts, docs = _in_step(db)
    assert arts == docs and len(arts) == 5
    return gone, kept


def test_a_source_delete_removes_the_index_entries_in_its_own_transaction(db):
    from src.database.source_manager import SourceManager

    gone, _ = _seed(db)
    assert SourceManager(session=db).delete_source(gone.id) is True
    arts, docs = _in_step(db)
    assert arts == docs and len(arts) == 2


def test_a_source_delete_that_rolls_back_keeps_rows_and_entries_together(db, monkeypatch):
    import src.analytics.corpus_epoch as ce
    from src.database.source_manager import SourceManager

    gone, _ = _seed(db)

    def _fail(session, **_kw):
        session.rollback()
        raise RuntimeError("bump failed")

    monkeypatch.setattr(ce, "bump_corpus_epoch", _fail)
    with pytest.raises(RuntimeError):
        SourceManager(session=db).delete_source(gone.id)
    db.rollback()
    arts, docs = _in_step(db)
    assert arts == docs and len(arts) == 5, "the rows and their entries came back together"


def test_a_raw_article_delete_removes_the_entries_in_the_same_statement(db):
    """A Core or raw delete (the segment step and the newsletter removal use one) runs the trigger as the ORM's does."""
    gone, _ = _seed(db)
    db.execute(text("DELETE FROM articles WHERE source_id = :i"), {"i": gone.id})
    arts, docs = _in_step(db)  # same transaction, before the commit
    assert arts == docs and len(arts) == 2
    db.rollback()
    arts, docs = _in_step(db)
    assert arts == docs and len(arts) == 5


def test_the_live_newsletter_removal_removes_the_entries_chunk_by_chunk(db, monkeypatch):
    import src.ingest.email as email_mod

    nl = _src(db, "Imported newsletters (.eml)", "newsletters.import.local")
    web = _src(db, "Web", "news.test")
    for i in range(5):
        _article(db, nl.id, f"n{i}")
    _article(db, web.id, "w1")
    monkeypatch.setattr(email_mod, "_NEWSLETTER_DELETE_CHUNK", 2)
    monkeypatch.setattr(email_mod, "_refresh_counts_after_removal", lambda s: True)
    out = email_mod.delete_imported_newsletters(db)
    assert out["removed_articles"] == 5
    arts, docs = _in_step(db)
    assert arts == docs and len(arts) == 1


def test_the_backup_copy_filter_removes_the_entries_with_the_rows(tmp_path):
    from src.backup.artifact import _drop_newsletter_articles

    path = tmp_path / "snap.db"
    db = _session(str(path))
    nl = _src(db, "Imported newsletters (.eml)", "newsletters.import.local")
    web = _src(db, "Web", "news.test")
    for i in range(3):
        _article(db, nl.id, f"n{i}")
    _article(db, web.id, "w1")
    db.close()
    db.get_bind().dispose()
    # EXPECTED TO CHANGE with row 548 (lane D): today the copy's sync triggers call oo_fts_norm, which the staged open does
    # not register, so on a store with the transforming triggers the filter raises and deletes nothing. This test accepts
    # both outcomes on purpose and checks only what row 541 needs, that the index stays in step; row 548's own test
    # asserts the filter works.
    try:
        dropped = _drop_newsletter_articles(path)
    except sqlite3.OperationalError as exc:
        assert "oo_fts_norm" in str(exc)
        dropped = None
    con = sqlite3.connect(path)
    try:
        arts = {r[0] for r in con.execute("SELECT id FROM articles")}
        docs = {r[0] for r in con.execute("SELECT id FROM article_fts_docsize")}
    finally:
        con.close()
    assert arts == docs and len(arts) == (4 if dropped is None else 1)


def test_a_restore_builds_its_index_from_the_rows_it_writes_never_from_the_incoming_index(tmp_path):
    """The incoming file's index holds an entry with no row (as an imported copy filtered with its triggers dropped does):
    the working copy, which the swap makes the live corpus, is still in step."""
    from src.backup import merge

    staged, working = tmp_path / "staged.db", tmp_path / "working.db"
    for p in (staged, working):
        s = _session(str(p))
        if p == staged:
            src = _src(s, "Wire", "wire.test")
            for i in range(3):
                _article(s, src.id, f"r{i}", "harbour restore figures")
            s.execute(text("INSERT INTO article_fts(rowid, title, content) VALUES (424242, 'ghost', 'harbour ghost')"))
            s.commit()
        s.close()
        s.get_bind().dispose()
    merge.merge_corpus(staged, working, {
        "artifact_kind": "oo-backup-2", "origin_fingerprint": "test", "app_version": "0.5.0", "alembic_rev": "head",
        "manifest": None, "imported_at": datetime.now(UTC).isoformat(timespec="seconds"),
    })
    con = sqlite3.connect(working)
    try:
        arts = {r[0] for r in con.execute("SELECT id FROM articles")}
        docs = {r[0] for r in con.execute("SELECT id FROM article_fts_docsize")}
    finally:
        con.close()
    assert len(arts) == 3 and arts == docs and 424242 not in docs


# -- The guard: the statements that delete article rows, and the delete trigger's one remover.

_ROOT = Path(__file__).resolve().parent.parent / "src"

#: Every place in src that deletes rows of ``articles`` (directly, or a source whose articles cascade). A new one must add a
#: test above that the index follows it, then its line here.
_ARTICLE_DELETERS = {
    ("src/database/source_manager.py", "session.delete(source)"),  # SourceManager.delete_source (ORM cascade)
    # the shared step of a segment-wide source delete; and row 409 (5)'s empty-source delete (the attach undo's created
    # sources), which deletes no article: a source holding one in any file is kept, and a delete whose cascade would take
    # one is rolled back (tests/test_segment_empty_source_delete_409.py)
    ("src/database/segment_delete.py", "session.delete(source)"),
    ("src/database/segment_delete.py", "DELETE FROM articles"),  # each segment's own step
    ("src/ingest/email.py", "delete(Article)"),  # the live newsletter removal
    ("src/backup/artifact.py", "DELETE FROM"),  # the snapshot copy's newsletter filter (every article_id table)
}


def _sources():
    for f in sorted(_ROOT.rglob("*.py")):
        yield f, str(f.relative_to(_ROOT.parent)).replace("\\", "/"), f.read_text(encoding="utf-8")


def test_the_article_deleting_statements_are_the_ones_tested_above():
    import re

    found = set()
    for _f, rel, src in _sources():
        if re.search(r"DELETE FROM (?:main\.)?articles\b", src, flags=re.I):
            found.add((rel, "DELETE FROM articles"))
        if (re.search(r"\bdelete\(\s*Article\b", src) or re.search(r"query\(\s*Article\s*\)[^\n]*\n?[^\n]*\.delete\(", src)
                or re.search(r"\barticles?_(?:tbl|table)\.delete\(", src) or "Article.__table__.delete(" in src):
            found.add((rel, "delete(Article)"))
        for m in re.finditer(r"\b(session|db|self\.session)\.delete\((source|src)\)", src):
            found.add((rel, m.group(0).replace("self.session", "session")))
    expected = {(p, s) for p, s in _ARTICLE_DELETERS if s != "DELETE FROM"}
    assert found == expected, (found - expected, expected - found)
    art = (_ROOT / "backup" / "artifact.py").read_text(encoding="utf-8")
    assert "_drop_newsletter_rows" in art  # the copy filter's generic per-table delete, tested above
    for _f, rel, src in _sources():
        if "quarantin" in rel:
            assert not re.search(r"DELETE FROM (?:main\.)?articles|delete\(\s*Article\b", src), rel  # a stamp, never a purge


def test_nothing_drops_the_delete_trigger_except_the_heal_that_recreates_it():
    """``article_fts_ad`` is what keeps the index in step on every delete. The restore suspends only the INSERT triggers
    (merge.py, for its own bulk index); the one statement that drops a sync trigger is the heal of raw triggers, which
    ``ensure_fts`` follows by re-creating them."""
    hits = []
    for _f, rel, src in _sources():
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "DROP TRIGGER" in node.value.upper():
                hits.append((rel, node.value))
            if isinstance(node, ast.JoinedStr) and any(
                isinstance(v, ast.Constant) and "DROP TRIGGER" in str(v.value).upper() for v in node.values
            ):
                hits.append((rel, ast.unparse(node)))
    fts_drops = [(r, s) for r, s in hits if "article_fts" in s or "_FTS" in s or r == "src/database/fts.py"]
    assert {r for r, _ in fts_drops} <= {"src/database/fts.py", "src/backup/merge.py"}, fts_drops
    assert all("_INSERT_TRIGGER" in s for r, s in fts_drops if r == "src/backup/merge.py"), fts_drops
    from src.database import fts

    assert "article_fts_ad" in fts._FTS_TRIGGERS


def test_the_integrity_report_shows_an_index_entry_with_no_article_row(db):
    """Plan's condition on row 541: the existing check that reports an index out of step with its rows finds a planted
    orphan entry. ``monitoring.integrity.corpus_integrity`` reports ``fts.delta`` = articles - indexed documents (from
    ``fts.fts_status``'s count of the index's own shadow table): 0 when in step, below 0 with an orphan. It is reported as a
    figure in the diagnostics; since row 549 a separate index verdict beside drift names it (tests/test_integrity_fts_out_of_step_row549.py)."""
    from src.monitoring.integrity import corpus_integrity

    _seed(db)
    assert corpus_integrity(db)["fts"]["delta"] == 0
    db.execute(text("INSERT INTO article_fts(rowid, title, content) VALUES (424242, 'ghost', 'harbour ghost')"))
    db.commit()
    fts = corpus_integrity(db)["fts"]
    assert fts["delta"] == -1 and fts["indexed_documents"] == fts["articles"] + 1, fts
