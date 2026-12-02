"""R906 (c), row 535: a segment's ``article_links`` travels with its segment file through a volume backup and a restore.

A restore folds each checked segment's rows into the staged shared file (``segment_restore._fold_one``, which walks
``SEGMENT_TABLES``), so the links come back beside their articles and the one merge carries them; a source whose delete was
pending when the backup was made has its segment links left out with its articles (R887). The exact-schema check expects
the table: a segment file made without it is a foreign schema."""

from __future__ import annotations

import sqlite3

from src.database import segment_open, segment_write
from tests import test_segment_backup_restore_row535 as _b

data, shared, _closed_after = _b.data, _b.shared, _b._closed_after
PW, sb = _b.PW, _b.sb


def _linked_segments(shared) -> tuple[list[int], list[int]]:
    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        one = _b._rows(t, 7, ["Harbour cranes", "Rail news"])
        t.add_rows("article_links", [{"article_id": one[0], "url": "https://o.test/1", "normalized_url": "o.test/1"}])
    w = segment_write.rollover(w)
    with w.transaction() as t:
        two = _b._rows(t, 8, ["Harbour pilots"])
        t.add_rows("article_links", [{"article_id": two[0], "url": "https://o.test/2", "normalized_url": "o.test/2"}])
    w.close()
    return one, two


def test_a_restore_brings_each_segment_s_links_back_beside_their_articles(tmp_path, data, shared):
    from src.backup.merge import merge_corpus
    from src.database.models import Base
    from tests._app_engine import app_sqlite_engine

    one, two = _linked_segments(shared)
    _b._open_set(data)
    dest = _b._backup(tmp_path)
    staged = sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")
    assert staged.segment_report["complete"] is True, "each segment passed the exact-schema check with its links table"
    got = _b._staged_rows(staged, "SELECT article_id, url FROM article_links ORDER BY url")
    assert got == [(one[0], "https://o.test/1"), (two[0], "https://o.test/2")]
    working = tmp_path / "working.db"
    eng = app_sqlite_engine(working)
    Base.metadata.create_all(eng)
    eng.dispose()
    merge_corpus(staged.corpus_path, working, {"artifact_kind": "oo-backup-2"})
    con = sqlite3.connect(working)
    try:
        merged = con.execute(
            "SELECT a.title, l.url FROM article_links l JOIN articles a ON a.id = l.article_id ORDER BY l.url").fetchall()
    finally:
        con.close()
    assert merged == [("Harbour cranes", "https://o.test/1"), ("Harbour pilots", "https://o.test/2")]


def test_a_source_being_deleted_has_its_segment_links_left_out_with_its_articles(tmp_path, data, shared):
    one, _two = _linked_segments(shared)
    _b._intent(shared, 8)
    _b._open_set(data)
    dest = _b._backup(tmp_path)
    staged = sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")
    assert staged.segment_report["left_for_pending_delete"]["articles"] == 1
    assert _b._staged_rows(staged, "SELECT article_id, url FROM article_links") == [(one[0], "https://o.test/1")]


def test_a_segment_made_without_the_links_table_is_a_foreign_schema():
    mem = sqlite3.connect(":memory:")
    try:
        for ddl in segment_open.segment_ddl():
            if "article_links" not in ddl:
                mem.execute(ddl)
        assert segment_open.check_schema(mem) is False
    finally:
        mem.close()
    full = sqlite3.connect(":memory:")
    try:
        for ddl in segment_open.segment_ddl():
            full.execute(ddl)
        assert segment_open.check_schema(full) is True
    finally:
        full.close()
