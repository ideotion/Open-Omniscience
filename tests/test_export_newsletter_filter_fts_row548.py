"""Row 548: a backup made with "exclude newsletters" works on a store that has the search index's triggers.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The export filters its own plaintext snapshot of the store (``artifact._drop_newsletter_articles``). The snapshot keeps
the search index's delete trigger, which calls ``oo_fts_norm`` (Q506/Q507), and the connection the filter used never
registered that function, so every such export failed with "no such function" before deleting anything. The trigger
stays: it is what takes the newsletters' words out of the copy's index. Each test checks that the filter removed the
articles AND that the copy's index lists exactly the articles left.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from sqlalchemy.orm import sessionmaker

from src.database.models import Article, Base, Source
from tests._app_engine import app_sqlite_engine

_TEXTS = (
    "Election coverage and inflation in the newsletter today.",
    "Drought and climate policy from the mailbox digest.",
    "Election coverage from the web about inflation worldwide.",
    "選挙と物価のニュース。東京で発表された。",  # a Japanese text: the segmenting branch of the trigger
)


def _store(path):
    from src.database import fts_norm
    from src.database.fts import ensure_fts

    fts_norm.install_pool_hook()
    engine = app_sqlite_engine(str(path), connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    db = sessionmaker(bind=engine, future=True, autoflush=False)()
    nl = Source(name="Imported newsletters (.eml)", domain="newsletters.import.local", enabled=True)
    mbx = Source(name="Mailbox", domain="mailbox.import.local", enabled=True)
    web = Source(name="Web", domain="news.test", enabled=True)
    db.add_all([nl, mbx, web])
    db.commit()
    for i, (sid, text_, lang) in enumerate(
        [(nl.id, _TEXTS[0], "en"), (mbx.id, _TEXTS[1], "en"), (nl.id, _TEXTS[3], "ja"), (web.id, _TEXTS[2], "en"),
         (web.id, _TEXTS[3], "ja")]
    ):
        db.add(
            Article(
                url=f"https://x.test/{i}", canonical_url=f"https://x.test/{i}", source_id=sid, title=f"T{i}",
                content=text_, hash=f"h{i}", language=lang, published_at=datetime(2024, 3, 1, tzinfo=UTC),
                created_at=datetime.now(UTC),
            )
        )
    db.commit()
    db.close()
    engine.dispose()


def _index_matches_articles(path) -> tuple[list[int], list[int]]:
    con = sqlite3.connect(str(path))
    try:
        arts = [r[0] for r in con.execute("SELECT id FROM articles ORDER BY id")]
        docs = [r[0] for r in con.execute("SELECT id FROM article_fts_docsize ORDER BY id")]
    finally:
        con.close()
    return arts, docs


def test_the_store_has_the_trigger_that_calls_the_search_function(tmp_path):
    """The premise: without this the tests below would pass on the bug."""
    path = tmp_path / "live.db"
    _store(path)
    con = sqlite3.connect(str(path))
    try:
        bodies = [r[0] for r in con.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name='articles'")]
    finally:
        con.close()
    assert any("oo_fts_norm" in (b or "") and "DELETE" in (b or "").upper() for b in bodies)


def test_the_export_filter_removes_newsletters_and_keeps_the_index_in_step(tmp_path):
    from src.backup.artifact import _drop_newsletter_articles

    path = tmp_path / "corpus.db"
    _store(path)
    before, docs_before = _index_matches_articles(path)
    assert before == docs_before and len(before) == 5

    assert _drop_newsletter_articles(path) == 3
    arts, docs = _index_matches_articles(path)
    assert len(arts) == 2
    assert docs == arts, "the copy's search index lists exactly the articles left"


def test_the_export_path_snapshot_then_filter(tmp_path):
    """The export's own two steps: the plaintext snapshot of the store, then the filter on it."""
    from src.backup.artifact import _drop_newsletter_articles, snapshot_sqlite

    live = tmp_path / "live.db"
    _store(live)
    snap = tmp_path / "out" / "corpus.db"
    snapshot_sqlite(live, snap)
    assert _drop_newsletter_articles(snap) == 3
    arts, docs = _index_matches_articles(snap)
    assert len(arts) == 2 and docs == arts
    assert len(_index_matches_articles(live)[0]) == 5, "the live store is untouched"


def test_the_left_articles_are_still_found_by_the_copy_index(tmp_path):
    from src.backup.artifact import _drop_newsletter_articles
    from src.database import fts_norm

    path = tmp_path / "corpus.db"
    _store(path)
    _drop_newsletter_articles(path)
    con = sqlite3.connect(str(path))
    try:
        fts_norm.register(con)
        hits = [r[0] for r in con.execute("SELECT rowid FROM article_fts WHERE article_fts MATCH 'inflation'")]
        # The index's own consistency (raises when broken). Not the rank=1 form: that compares against the articles'
        # raw text, which the segmenting triggers never index as it is, so it fails on any store with such a text.
        con.execute("INSERT INTO article_fts(article_fts) VALUES ('integrity-check')")
    finally:
        con.close()
    assert len(hits) == 1


def test_a_copy_with_a_trigger_the_app_does_not_make_is_refused_before_any_trigger_can_run(tmp_path):
    """The app's functions are switched on for the copy only after its schema is checked: a trigger of another name on
    the articles table is refused, and nothing is deleted."""
    import pytest

    from src.backup.artifact import _drop_newsletter_articles
    from src.backup.staged_key import StagedKeyError

    path = tmp_path / "corpus.db"
    _store(path)
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE seen (n INTEGER)")
    con.execute("CREATE TRIGGER not_the_apps AFTER DELETE ON articles BEGIN INSERT INTO seen VALUES (1); END")
    con.commit()
    con.close()
    with pytest.raises(StagedKeyError):
        _drop_newsletter_articles(path)
    con = sqlite3.connect(str(path))
    try:
        assert con.execute("SELECT count(*) FROM articles").fetchone()[0] == 5
        assert con.execute("SELECT count(*) FROM seen").fetchone()[0] == 0
    finally:
        con.close()


def test_only_the_export_path_switches_the_functions_on():
    """The import path (``foreign=True``) drops the copy's triggers first and never turns trusted_schema on."""
    import inspect

    from src.backup import artifact

    src = inspect.getsource(artifact._drop_newsletter_articles)
    check, gate, on = src.index("check_staged_schema(con)"), src.index("if not foreign:"), src.index("trusted_schema = ON")
    assert check < gate < on
