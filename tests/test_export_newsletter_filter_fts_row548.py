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

import re
import sqlite3
from datetime import UTC, datetime

import pytest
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



_ON = re.compile(r"^\s*PRAGMA\s+(main\.)?trusted_schema\s*=\s*['\"]?(on|1|true|yes)['\"]?\s*;?\s*$", re.IGNORECASE)


def _traced_open(monkeypatch):
    """Record every statement the filter's own connection runs (the trace sees each one as SQLite runs it)."""
    from src.backup import staged_key

    real = staged_key.open_staged
    seen: list[str] = []

    def _open(*a, **kw):
        con = real(*a, **kw)
        con.set_trace_callback(seen.append)
        return con

    monkeypatch.setattr(staged_key, "open_staged", _open)
    return seen


def test_a_foreign_trigger_calling_the_search_function_is_refused_before_trusted_schema_goes_on(tmp_path, monkeypatch):
    """A trigger of a name the app does not make, calling oo_fts_norm, is refused by the schema check: trusted_schema is
    never turned on, no DELETE runs, and nothing is deleted."""
    from src.backup.artifact import _drop_newsletter_articles
    from src.backup.staged_key import StagedSchemaRefused

    path = tmp_path / "corpus.db"
    _store(path)
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE seen (t TEXT)")
    con.execute(
        "CREATE TRIGGER not_the_apps AFTER DELETE ON articles BEGIN INSERT INTO seen VALUES (oo_fts_norm(old.title, 0)); END"
    )
    con.commit()
    con.close()
    seen = _traced_open(monkeypatch)
    with pytest.raises(StagedSchemaRefused):
        _drop_newsletter_articles(path)
    assert not any(_ON.match(s) for s in seen), seen
    assert not any(s.lstrip().upper().startswith("DELETE") for s in seen), seen
    con = sqlite3.connect(str(path))
    try:
        assert con.execute("SELECT count(*) FROM articles").fetchone()[0] == 5
        assert con.execute("SELECT count(*) FROM seen").fetchone()[0] == 0
    finally:
        con.close()


def test_the_export_path_turns_trusted_schema_on_right_after_the_schema_check(tmp_path, monkeypatch):
    """On the export's own connection, the statement right after the schema check's last statement is the
    trusted_schema switch, and the deletes come after it."""
    from src.backup import staged_key
    from src.backup.artifact import _drop_newsletter_articles

    path = tmp_path / "corpus.db"
    _store(path)
    seen = _traced_open(monkeypatch)
    real_check = staged_key.check_staged_schema
    ends: list[int] = []

    def _check(con, *a, **kw):
        out = real_check(con, *a, **kw)
        ends.append(len(seen))
        return out

    monkeypatch.setattr(staged_key, "check_staged_schema", _check)
    assert _drop_newsletter_articles(path) == 3
    on = [i for i, s in enumerate(seen) if _ON.match(s)]
    assert ends and on == [ends[0]], (ends, seen[: ends[0] + 2] if ends else seen)
    first_delete = next(i for i, s in enumerate(seen) if s.lstrip().upper().startswith("DELETE"))
    assert on[0] < first_delete


def test_only_the_export_path_switches_trusted_schema_on():
    """Source guard: the switch sits in the export path's own branch, right after the schema check, once; the import
    path (``foreign=True``) never reaches it."""
    import inspect

    from src.backup import artifact

    src = inspect.getsource(artifact._drop_newsletter_articles)
    assert src.count("trusted_schema = ON") == 1
    lines = [ln.strip() for ln in src.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    k = next(i for i, ln in enumerate(lines) if "trusted_schema = ON" in ln)
    assert lines[k - 2].startswith("check_staged_schema(con)")
    assert lines[k - 1] == "if not foreign:"


def test_no_import_or_restore_module_turns_trusted_schema_on():
    """Repo-wide: only the export filter, the segment writer (which checks the exact schema it made) and the join of two
    parts (row 1105 B: on the new file it has just made with that same schema, never on a part it reads) turn it on.
    Any other module doing so, the import, restore, backup merge and staged-copy code among them, fails here."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "src"
    pat = re.compile(r"trusted_schema\s*=\s*['\"]?(on|1|true|yes)\b", re.IGNORECASE)
    hits = {}
    for f in sorted(root.rglob("*.py")):
        n = len(pat.findall(f.read_text(encoding="utf-8")))
        if n:
            hits[f.relative_to(root).as_posix()] = n
    assert hits == {"backup/artifact.py": 1, "database/segment_merge.py": 1, "database/segment_write.py": 2}, hits
