"""R906 (docket row 409, item 6): a segment article's links live in an ``article_links`` table inside its own segment file.

The shared file's ``article_links`` and its foreign key stay untouched. A segment's ``article_links`` is made from the model
like every segment table; its two columns that would name a shared-file row (``external_source_id``, ``source_article_id``)
stay NULL in a segment, which the file itself enforces. Reads go per file, delete removes the rows in the segment's own
transaction, and backup and restore carry the table with the file."""

from __future__ import annotations

import sqlite3

import pytest

from src.database import segment_open, segment_schema, segment_write
from src.database.segment_schema import SEGMENT_TABLES, segment_table_ddl
from tests import test_segment_schema as _schema
from tests import test_segment_search as _s

data, shared, session, _closed_after = _s.data, _s.shared, _s.session, _s._closed_after
_article, posix_only = _schema._article, _schema.posix_only
NULL_PAIRS = {("article_links", "external_source_id"), ("article_links", "source_article_id")}

# ---------------------------------------------------------------------------------------------------------- step 1: schema


def test_article_links_is_a_segment_table_that_references_only_its_own_articles():
    assert "article_links" in SEGMENT_TABLES
    (create,) = [s for s in segment_table_ddl() if s.startswith("CREATE TABLE article_links")]
    assert "REFERENCES articles" in create, "article_id -> articles stays a constraint inside the file"
    assert "REFERENCES external_sources" not in create and "REFERENCES source_articles" not in create
    assert getattr(segment_schema, "NULL_IN_SEGMENTS", None) == NULL_PAIRS
    for _t, col in segment_schema.NULL_IN_SEGMENTS:
        assert f"CHECK ({col} IS NULL)" in create


def test_the_segment_schema_has_the_link_indexes_the_reads_use():
    ddl = "\n".join(segment_table_ddl())
    # the covering (article_id, normalized_url) index the Links tab reads through, and the URL index a backlink probes
    assert "idx_article_link_article_url ON article_links" in ddl
    assert "idx_article_link_normalized_url ON article_links" in ddl
    names = {r[1] for r in segment_open.reference_schema() if r[0] == "table"}
    assert "article_links" in names, "the exact-schema check expects the table"


@posix_only
def test_a_segment_takes_its_own_article_s_links(data, shared):
    w = segment_write.open_writer(shared)
    try:
        with w.transaction() as t:
            (aid,) = t.add_articles([_article(1)])
            t.add_rows("article_links", [{"article_id": aid, "url": "https://o.test/a", "normalized_url": "o.test/a"}])
        got = w._con.execute("SELECT article_id, url, link_type, classification FROM article_links").fetchall()
        assert got == [(aid, "https://o.test/a", "external", "other")], "model defaults fill what the row leaves out"
    finally:
        w.close()


@posix_only
@pytest.mark.parametrize("column", ["external_source_id", "source_article_id"])
def test_a_segment_link_naming_a_shared_row_is_refused_and_nothing_is_written(data, shared, column):
    w = segment_write.open_writer(shared)
    try:
        with w.transaction() as t:
            (aid,) = t.add_articles([_article(1)])
        with pytest.raises(sqlite3.IntegrityError), w.transaction() as t:
            t.add_rows("article_links", [{"article_id": aid, "url": "u", "normalized_url": "u", column: 1}])
        assert w._con.execute("SELECT COUNT(*) FROM article_links").fetchone()[0] == 0
    finally:
        w.close()


@posix_only
def test_a_segment_link_must_name_an_article_of_this_segment(data, shared):
    w = segment_write.open_writer(shared)
    try:
        with pytest.raises(sqlite3.IntegrityError), w.transaction() as t:
            t.add_rows("article_links", [{"article_id": 1, "url": "u", "normalized_url": "u"}])
        assert w._con.execute("SELECT COUNT(*) FROM article_links").fetchone()[0] == 0
    finally:
        w.close()

