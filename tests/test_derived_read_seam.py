"""The read seam over the derived keyword rows (segmented-index step 0, ruling R96).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``docs/design/SEGMENTED_DERIVED_INDEX_2026-09-24.md`` §5 step 0: the view over today's table
must be BEHAVIOUR-NEUTRAL, which is provable rather than hoped, so this file proves it:

  * the same rows come back through the view and through the table (the differential -- the
    bar the design §6 sets for every later step: "a sealed segment's rows must equal what a
    re-index into the head would have written");
  * a keyed read through the view still uses the table's index (a view that turned an index
    range scan into a full scan would be a regression the results alone cannot show);
  * the view is created by ``create_all``, re-created when the column list is stale, and
    refuses a write (writers stay on the table = the "head");
  * a RATCHET on references to the write model: readers move onto the view file by file, the
    per-file counts only fall, and a NEW file naming ``KeywordMention`` fails until it is
    either a writer (say so here) or reads through ``KeywordMentionRead``.

The ratchet counts REFERENCES, not reads: the writers (``index_article``, the merge, the bulk
build) legitimately keep theirs, so a file's count can never reach zero for them. What it
prevents is the seam eroding by addition, which is how a seam dies.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from src.database.derived_views import (
    MENTIONS_VIEW,
    KeywordMentionRead,
    ensure_derived_views,
)
from src.database.models import Article, Base, Keyword, KeywordMention, Source
from tests._app_engine import app_sqlite_engine

_SRC = Path(__file__).resolve().parent.parent / "src"


@pytest.fixture()
def db(tmp_path):
    engine = app_sqlite_engine(tmp_path / 'seam.db', future=True)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    s.add(Source(name="S", domain="x.test", country="fr"))
    s.flush()
    for i in range(1, 6):
        s.add(
            Article(
                url=f"https://x.test/{i}", canonical_url=f"https://x.test/{i}", source_id=1,
                title="T", content="c", hash=f"h{i}", language="en",
                created_at=datetime.now(UTC),
            )
        )
        s.add(Keyword(term=f"k{i}", normalized_term=f"k{i}", language="en"))
    s.flush()
    for kid in (1, 2, 3):
        for aid in range(1, 5):
            s.add(
                KeywordMention(
                    keyword_id=kid, article_id=aid, count=kid + aid, first_offset=aid,
                    observed_on=date(2024, 1, aid), country="fr", language="en", source_id=1,
                )
            )
    s.commit()
    yield s
    s.close()


def test_create_all_gives_the_database_its_view(db):
    kinds = dict(
        db.execute(text("SELECT name, type FROM sqlite_master WHERE name IN (:t, :v)"),
                   {"t": "keyword_mentions", "v": MENTIONS_VIEW}).fetchall()
    )
    assert kinds == {"keyword_mentions": "table", MENTIONS_VIEW: "view"}


def test_the_view_returns_exactly_the_tables_rows(db):
    cols = "id, keyword_id, article_id, count, first_offset, observed_on, country, city, language, source_id, extractor, created_at"
    via_table = db.execute(text(f"SELECT {cols} FROM keyword_mentions ORDER BY id")).fetchall()
    via_view = db.execute(text(f"SELECT {cols} FROM {MENTIONS_VIEW} ORDER BY id")).fetchall()
    assert len(via_table) == 12 and via_view == via_table


def test_the_orm_read_model_matches_the_write_model(db):
    read = [
        (m.id, m.keyword_id, m.article_id, m.count, m.observed_on)
        for m in db.query(KeywordMentionRead).order_by(KeywordMentionRead.id)
    ]
    write = [
        (m.id, m.keyword_id, m.article_id, m.count, m.observed_on)
        for m in db.query(KeywordMention).order_by(KeywordMention.id)
    ]
    assert read == write and len(read) == 12
    assert {c.name for c in KeywordMentionRead.__table__.columns} == {
        c.name for c in KeywordMention.__table__.columns
    }


def test_the_typed_handles_cover_every_column():
    """The annotations on KeywordMentionRead exist for the type checker; a column added to
    KeywordMention without one would be readable at runtime and invisible to mypy."""
    annotated = set(KeywordMentionRead.__annotations__)
    assert annotated == {c.name for c in KeywordMention.__table__.columns}


def test_a_keyed_read_through_the_view_still_uses_an_index(db):
    plan = " ".join(
        str(r[3])
        for r in db.execute(
            text(f"EXPLAIN QUERY PLAN SELECT DISTINCT keyword_id FROM {MENTIONS_VIEW} "
                 "WHERE keyword_id > 0 AND keyword_id <= 3")
        )
    )
    assert "USING" in plan and "INDEX" in plan and "SCAN keyword_mentions " not in plan + " ", plan


def test_a_write_through_the_view_is_refused(db):
    with pytest.raises(OperationalError, match="view"):
        db.execute(text(f"INSERT INTO {MENTIONS_VIEW} (keyword_id, article_id, count) VALUES (1, 5, 1)"))
    db.rollback()


def test_ensure_is_idempotent_and_repairs_a_stale_view(db):
    bind = db.get_bind()
    assert ensure_derived_views(bind) == "ok"
    db.execute(text(f"DROP VIEW {MENTIONS_VIEW}"))
    db.commit()
    assert ensure_derived_views(bind) == "created"
    # a view frozen with an older column list (what SELECT * would leave after a migration)
    db.execute(text(f"DROP VIEW {MENTIONS_VIEW}"))
    db.execute(text(f"CREATE VIEW {MENTIONS_VIEW} AS SELECT id, keyword_id FROM keyword_mentions"))
    db.commit()
    assert ensure_derived_views(bind) == "recreated"
    assert db.query(KeywordMentionRead).count() == 12


def test_ensure_skips_a_database_with_no_table_yet(tmp_path):
    engine = app_sqlite_engine(tmp_path / 'empty.db', future=True)
    assert ensure_derived_views(engine) == "skipped"


def test_the_prune_pilot_still_prunes_only_true_orphans(db):
    from src.analytics.store import prune_orphan_keywords

    out = prune_orphan_keywords(db, budget_s=0)
    assert out["complete"] is True
    assert {k.id for k in db.query(Keyword)} == {1, 2, 3}  # 4 and 5 had no mention


# --------------------------------------------------------------------------- ratchet
# file -> references to the WRITE model ``KeywordMention``. Recorded 2026-09-29 (R96). Falls
# as readers move onto ``KeywordMentionRead``; never rises, and a file not listed is a new
# reference. Zero slack (the CLAUDE.md size-ratchet's own rule): a count left above the real
# one fails too, so the ceiling is lowered in the same PR as the move.
_CEILING: dict[str, int] = {
    "src/ai_layer/triage.py": 1,
    "src/analytics/article_lang_map.py": 1,
    # 4 since 2026-11-25 (row 415): the source-coverage rollup's per-country mention count reads through KeywordMentionRead.
    "src/analytics/columnar.py": 4,
    # R826 stage 4f part 3 (row 409): the analysis keyword totals read every file. The shared file reads the view; a SEGMENT
    # file has no keyword_mentions_all view (the view is the shared file's seam, as segment_delete/segment_search below), so
    # on a segment connection the same SELECT names the table. Read only, never a write (the import and the one use).
    "src/analytics/corpus_files.py": 2,
    "src/analytics/keyword_fold.py": 17,
    # 22 since 2026-10-16: ``backfill_keyword_counters`` walks the keywords in id slices so the write gate is held for one slice and not for
    # the table, and each slice's GROUP BY filters the mentions by the slice's id range (two more references to the columns the existing
    # aggregate already groups by). It is a WRITER that reads the mentions to repair the counters it writes, so it stays on the write model.
    # 24 since 2026-11-14 (R101): the reconcile and the backfill leave a quarantined article's mentions out of the counters they
    # write, one ``not_quarantined(KeywordMention.article_id)`` each on the GROUP BY they already run on the write model.
    # 17 since 2026-11-25 (row 424): the reconcile's GROUP BYs (``_exact_counts``) and the scoped pass's keyword gathering read
    # the view; only the backfill still reads the write model.
    "src/analytics/store.py": 17,
    # A user-facing sentence, keyed by its exact English text in the 11 bulletin catalogs
    # (configs/bulletin_i18n); renaming the model in it would orphan every translation.
    "src/bulletin/sections.py": 1,
    "src/database/maintenance.py": 3,
    "src/database/writer.py": 1,
    "src/testing/corpus_gen.py": 2,
}
_SKIP = {"src/database/models.py", "src/database/derived_views.py"}


def _actual() -> dict[str, int]:
    found: dict[str, int] = {}
    for f in _SRC.rglob("*.py"):
        rel = f.relative_to(_SRC.parent).as_posix()
        if rel in _SKIP:
            continue
        n = len(re.findall(r"\bKeywordMention\b", f.read_text(encoding="utf-8")))
        if n:
            found[rel] = n
    return found


def test_no_new_reference_to_the_write_model():
    grew = {
        f: (_CEILING.get(f, 0), n) for f, n in _actual().items() if n > _CEILING.get(f, 0)
    }
    assert not grew, (
        "new references to KeywordMention (the WRITE model). A reader must use "
        "src.database.derived_views.KeywordMentionRead (the read seam, R96); a genuine writer "
        f"raises its ceiling here with a reason: {grew}"
    )


def test_the_ceiling_is_not_left_above_the_real_count():
    actual = _actual()
    slack = {f: (c, actual.get(f, 0)) for f, c in _CEILING.items() if actual.get(f, 0) < c}
    assert not slack, f"lower the ceiling to the real count (ceiling, actual): {slack}"


# The same ratchet for RAW SQL naming the table (text() queries, the merge's INSERT..SELECT,
# DuckDB's sqlite_scan). A read written as SQL is invisible to the model-name ratchet above.
_RAW_CEILING: dict[str, int] = {
    "src/ai_layer/__init__.py": 1,
    "src/ai_layer/jobs.py": 1,
    "src/ai_layer/source_tags.py": 1,
    "src/ai_layer/source_tags_job.py": 1,
    "src/ai_layer/store.py": 1,
    "src/ai_layer/triage.py": 2,
    # R825 (row 407): the window measures the table it drops and rebuilds indexes on (MAX(id) of keyword_mentions in this
    # file, not the view): a writer-side bound, not a read.
    "src/analytics/bulk_build.py": 4,
    "src/analytics/columnar.py": 14,
    "src/analytics/concentration.py": 3,
    # R625: the two triggers that mark a day stale (a trigger must name its table, never the view) and the install
    # that checks the table and its triggers in sqlite_master; every read goes through the view.
    "src/analytics/day_counts.py": 7,
    # R824 (row 405): the golden-output pass reads the PHYSICAL rows it just wrote into a throwaway database built by create_all (no read
    # seam view exists there), to digest exactly what index_article writes: the canonical-rows key and its one SELECT.
    "src/analytics/golden_output.py": 2,
    "src/analytics/group_stats.py": 1,
    "src/analytics/keyword_fold.py": 1,
    "src/analytics/keyword_growth.py": 3,
    # The keyword-log export reads the mention rows through ONE constant (MENTIONS_TABLE), so
    # D22's move onto KeywordMentionRead is a one-line change there; it is a reader that has not
    # moved yet, owned by the keyword thread. This table counts EVERY mention of the name, so for
    # these three files it counts slots that are not reads: keyword_log_scan.py 4 = a docstring
    # line, the constant's definition (two matches: the constant and the literal table name) and
    # the scan's one ordered pass; keyword_log_export.py 2 = the import and the language-signature
    # probe; keywords.py 1 = a docstring sentence. A slot that vanishes could hide a real read that
    # appeared, so _EXPORT_REAL_READS below pins the READS of those three files exactly.
    "src/analytics/keyword_log_export.py": 2,
    "src/analytics/keyword_log_scan.py": 4,
    "src/analytics/latest.py": 2,
    "src/analytics/map_serve.py": 1,
    # Row 544: one slot is not a read: ``PRAGMA index_list`` names the physical table to ask SQLite whether the unique
    # (keyword_id, article_id) index stands (an index belongs to the table, never to the view); its rows are read via the view.
    "src/analytics/queries.py": 9,
    "src/analytics/source_quality.py": 1,
    "src/analytics/source_topics.py": 5,
    "src/analytics/store.py": 5,
    "src/analytics/story_propagation.py": 2,
    "src/analytics/supergroup_rising.py": 1,
    "src/analytics/supergroup_stats.py": 7,
    "src/analytics/supply_chain_ripple.py": 2,
    "src/analytics/weather_signals.py": 1,
    "src/api/ai.py": 1,
    "src/api/database.py": 3,
    "src/api/diagnostics/corpus.py": 1,
    # Lane X 2026-11-14: card_audit's linked-layer NAME, counted in the field-cards manifest; not a query.
    "src/api/diagnostics/field_cards.py": 1,
    # Was 3: the export's SQL moved into src/analytics/keyword_log_scan.py (above); what is left
    # here is one docstring sentence.
    "src/api/diagnostics/keywords.py": 1,
    "src/api/diagnostics/performance.py": 2,
    "src/api/feed.py": 1,
    "src/api/insights.py": 2,
    "src/api/main.py": 4,
    "src/api/served_cache.py": 1,
    "src/api/signals.py": 1,
    "src/backup/country_codes.py": 1,
    "src/backup/import_queue.py": 1,
    "src/analytics/mention_places.py": 2,  # the fill's UPDATE of country and city, and the check that names its index (a view takes no hint)
    "src/backup/merge.py": 22,
    # Row 1084: the opt-in import into a library part reads the BACKUP's keyword_mentions (inc.) to copy them into the part (a writer
    # of a new file), and names the table in its list of copied tables; never a read of this library's mentions.
    "src/backup/part_import.py": 3,
    # Row 1085: the sample check compares ONE article's mention rows, the backup's (inc.) with the scratch pass's own, and the confirm
    # the main file's before and after its re-index; a sample-carried article is always in the main file (row 1084 keeps it out of
    # parts), and the names are the comparison's table list and exclusion keys, never a read of the library's mentions as a whole.
    "src/backup/sample_check.py": 5,
    "src/briefing/card_audit.py": 1,
    "src/briefing/producers.py": 1,
    "src/bulletin/articles.py": 1,
    "src/bulletin/coverage.py": 1,
    "src/bulletin/sections.py": 1,
    "src/bulletin/stories.py": 3,
    "src/database/fts.py": 1,
    "src/database/maintenance.py": 16,
    "src/database/migrate.py": 3,  # row 1029 (R1034): the floor steps rewrite the mention geography of changed sources (a writer)
    "src/database/read_snapshot.py": 2,
    "src/database/session.py": 1,
    # R826 stage 3b (row 409): the segment schema names the per-article tables a segment file holds, keyword_mentions
    # among them (the module docstring twice, SEGMENT_TABLES and the two SHARED_REFERENCES keys): a schema, never a read.
    "src/database/segment_schema.py": 5,
    # R826 stage 4b (row 409): a source delete reads, and deletes, a SEGMENT file's own keyword_mentions rows (the shifts it
    # takes out of the counters, then the rows), and the keyword prune asks each segment which keywords it still uses. A
    # segment file has no keyword_mentions_all view: the view is the shared file's seam, and these statements run on a
    # segment connection, never on the shared file. Docket row 758 (+3): the full delete also removes a segment's mentions
    # that name the deleted source and have no article row (one existence read, one DELETE, one count of the rows it
    # keeps), on the same segment connection inside the same transaction.
    "src/database/segment_delete.py": 5,
    # R826 stage 4c (row 409): a search over segments counts the searched keyword's mentions in each segment, and the order of
    # the keyword-count sort reads them there. Same reason as segment_delete above: a segment has no keyword_mentions_all
    # view, and these statements run only on a segment connection (one SELECT, written in two branches of one function).
    "src/database/segment_search.py": 2,
    "src/monitoring/benchmark.py": 3,
    "src/monitoring/expedition.py": 1,
    # Reads go through the view since F9 (R459); the one name left is the physical table PRAGMA foreign_key_check skips.
    "src/monitoring/integrity.py": 1,
    # The diagnostic reads the PHYSICAL table on purpose: PRAGMA index_list and sqlite_stat1 need
    # its name and a view owns neither, and what it measures is the table's own index cost.
    "src/monitoring/keyword_write_cost.py": 1,
    "src/monitoring/rollup_benchmark.py": 5,
    "src/monitoring/slowquery.py": 4,
    "src/monitoring/storage.py": 1,
    # Rows 429/430: the newsletter filter edits a raw sqlite3 COPY of a backup, outside the ORM, deleting rows from the
    # physical table and recounting the keyword and per-day counters it owns there. The copy may predate the read-seam
    # view (an older backup), so the writer names its own table: the presence and column checks, the touched-keyword and
    # touched-day reads taken before its delete, and the two recounts.
    "src/backup/artifact.py": 9,
    # Row 822: the staged upgrade's memory estimate sizes the CREATE INDEX a pending migration runs on the PHYSICAL
    # table of a staged backup copy, so it names that table (the five registry entries of HEAVY_INDEX_BUILDS); the
    # copy may predate the read-seam view, and the view is not what the index is built on. Sizing reads only: a
    # row count and the byte width of sampled key values; nothing is kept or written.
    "src/backup/upgrade_memory.py": 5,
    "src/testing/scale_bench.py": 2,
}


# The literal table name, or the keyword export's constant for it (the one place that names the
# table). The constant is matched by NAME, not by the ``{MENTIONS_TABLE}`` an f-string writes, so a
# read spelled ``{kls.MENTIONS_TABLE}``, ``"FROM " + MENTIONS_TABLE``, ``.format(MENTIONS_TABLE)``
# or ``% MENTIONS_TABLE`` is counted as well.
_RAW_RE = re.compile(r"\bkeyword_mentions\b|\bMENTIONS_TABLE\b")


def test_the_raw_ratchet_sees_a_read_however_the_constant_is_spelled():
    for spelling in (
        'f"SELECT 1 FROM {MENTIONS_TABLE}"',
        'f"SELECT 1 FROM {kls.MENTIONS_TABLE}"',
        '"SELECT 1 FROM " + MENTIONS_TABLE',
        '"SELECT 1 FROM {}".format(MENTIONS_TABLE)',
        '"SELECT 1 FROM %s" % MENTIONS_TABLE',
        '"SELECT 1 FROM keyword_mentions"',
    ):
        assert _RAW_RE.search(spelling), spelling
    assert not _RAW_RE.search("MENTIONS_TABLES and keyword_mentions_all")


def _actual_raw() -> dict[str, int]:
    found: dict[str, int] = {}
    for f in _SRC.rglob("*.py"):
        rel = f.relative_to(_SRC.parent).as_posix()
        if rel in _SKIP:
            continue
        n = len(_RAW_RE.findall(f.read_text(encoding="utf-8")))
        if n:
            found[rel] = n
    return found


def test_no_new_raw_sql_reference_to_the_mentions_table():
    grew = {
        f: (_RAW_CEILING.get(f, 0), n)
        for f, n in _actual_raw().items()
        if n > _RAW_CEILING.get(f, 0)
    }
    assert not grew, (
        "new raw-SQL references to keyword_mentions. A read selects FROM keyword_mentions_all "
        f"(R96); a genuine writer raises its ceiling here with a reason: {grew}"
    )


def test_the_raw_ceiling_is_not_left_above_the_real_count():
    actual = _actual_raw()
    slack = {f: (c, actual.get(f, 0)) for f, c in _RAW_CEILING.items() if actual.get(f, 0) < c}
    assert not slack, f"lower the raw ceiling to the real count (ceiling, actual): {slack}"


# The three files that carry the keyword-log export's mention reads, counted as READS ONLY -- not
# the docstring sentence, the import or the constant's definition the table above also counts --
# so a read that appears where a docstring slot vanished (or the reverse) changes this number
# instead of cancelling out. Exact on purpose: zero slack, like the ceilings.
_EXPORT_REAL_READS: dict[str, int] = {
    "src/analytics/keyword_log_scan.py": 1,  # the ordered pass over the mention rows
    "src/analytics/keyword_log_export.py": 1,  # the language-signature probe
    "src/api/diagnostics/keywords.py": 0,
}


def _real_reads(source: str) -> int:
    """Names of the mentions table in ``source`` that are neither in a docstring, a comment (a whole
    line or the end of a line), an import nor the right-hand side of the ``MENTIONS_TABLE = ...``
    definition. A ``#`` inside a string is not a comment, so a query that carries one still
    counts."""
    tree = ast.parse(source)
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                skip.update(range(first.lineno, (first.end_lineno or first.lineno) + 1))
        elif isinstance(node, ast.Import | ast.ImportFrom) or (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "MENTIONS_TABLE" for t in node.targets)
        ):
            skip.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    comment_at = {
        tok.start[0]: tok.start[1]
        for tok in tokenize.generate_tokens(io.StringIO(source).readline)
        if tok.type == tokenize.COMMENT
    }
    return sum(
        len(_RAW_RE.findall(line[: comment_at.get(number, len(line))]))
        for number, line in enumerate(source.splitlines(), start=1)
        if number not in skip
    )


def test_the_real_read_counter_skips_what_is_not_a_read():
    source = (
        '"""Reads ``keyword_mentions`` (docstring)."""\n'
        "from m import MENTIONS_TABLE\n"
        'MENTIONS_TABLE = "keyword_mentions"\n'
        "# a comment naming keyword_mentions\n"
        "def read(c):\n"
        '    """Docstring naming MENTIONS_TABLE."""\n'
        '    return c.execute(f"SELECT 1 FROM {MENTIONS_TABLE}")\n'
        'def raw(c):\n'
        '    return c.execute("SELECT 1 FROM keyword_mentions")  # trailing note naming it\n'
        'def hashy(c):\n'
        '    return c.execute("SELECT \'#\' FROM keyword_mentions")\n'
        'def spaced(c):\n'
        '    return c.execute("SELECT \' #\' FROM keyword_mentions")\n'
    )
    assert _real_reads(source) == 4


def test_the_export_files_carry_exactly_the_reads_recorded():
    actual = {
        f: _real_reads((_SRC.parent / f).read_text(encoding="utf-8"))
        for f in _EXPORT_REAL_READS
    }
    assert actual == _EXPORT_REAL_READS, (
        "the keyword-log export's reads of the mentions table changed (file: recorded, now). A "
        "new read joins D22's move onto KeywordMentionRead, so say so here with its reason: "
        f"{actual}"
    )


# ------------------------------------------------- migrations, ordering, a missing view
def _alembic(args, data_dir):
    import os
    import subprocess
    import sys

    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_SRC.parent, env={**os.environ, "OO_DATA_DIR": str(data_dir)},
        capture_output=True, text=True,
    )


def test_a_migration_can_drop_a_mentions_column_while_the_view_exists(tmp_path):
    """SQLite refuses DROP COLUMN (and a table re-create) while a view names the column. Two
    existing downgrades drop keyword_mentions columns and a future one (row B's country-code
    migration) will alter one, so env.py drops the view before ANY migration runs and the
    next init_db re-creates it. Found by the Opus review of PR #1232."""
    db = tmp_path / "open_omniscience.db"
    engine = app_sqlite_engine(db, future=True)
    Base.metadata.create_all(engine)  # has the view
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM sqlite_master WHERE name=:v"),
                         {"v": MENTIONS_VIEW}).scalar() == 1
    engine.dispose()
    assert _alembic(["stamp", "head"], tmp_path).returncode == 0
    res = _alembic(["downgrade", "d6e7f8a9b0c1-1"], tmp_path)  # drops keyword_mentions.source_id
    assert res.returncode == 0, res.stdout + res.stderr
    engine = app_sqlite_engine(db, future=True)
    assert ensure_derived_views(engine) == "created"  # the next boot puts it back
    engine.dispose()


def test_init_db_ensures_the_view_after_the_column_self_heals():
    """A view naming a column the table does not have yet blocks every ALTER..RENAME until it
    is repaired, so the ensure runs AFTER ensure_keyword_mention_source_column."""
    src = (_SRC / "database" / "session.py").read_text(encoding="utf-8")
    heal = src.index("ensure_keyword_mention_source_column(engine)")
    seam = src.index("ensure_derived_views(engine)")
    assert heal < seam


def test_a_reader_recreates_a_missing_view_instead_of_failing(db):
    from src.analytics.store import prune_orphan_keywords

    db.execute(text(f"DROP VIEW {MENTIONS_VIEW}"))
    db.commit()
    out = prune_orphan_keywords(db, budget_s=0)
    assert out["complete"] is True
    assert db.execute(text("SELECT 1 FROM sqlite_master WHERE name=:v"),
                      {"v": MENTIONS_VIEW}).fetchone()


def test_the_view_survives_the_stamp_alignment_that_init_db_runs_after_it(tmp_path):
    """``init_db`` ensures the view, THEN aligns a stamp that lags a self-healed schema; that
    alignment runs alembic, and env.py drops the view for any run that is not at head. Without
    a second ensure the first boot of such an install left every migrated reader on
    "no such table: keyword_mentions_all" until the next restart. Found by the Opus review of
    the readers slice (PR #1250)."""
    import os
    import subprocess
    import sys

    code = (
        "from src.database.session import init_db;"
        "init_db();"
        "from src.database.session import engine;"
        "from sqlalchemy import text;"
        "c = engine.connect();"
        f"n = c.execute(text(\"SELECT count(*) FROM sqlite_master WHERE type='view' AND name='{MENTIONS_VIEW}'\")).scalar();"
        "raise SystemExit(0 if n == 1 else 3)"
    )

    def boot():
        return subprocess.run(
            [sys.executable, "-c", code], cwd=_SRC.parent,
            env={**os.environ, "OO_DATA_DIR": str(tmp_path), "OO_NO_SCHEDULER": "1"},
            capture_output=True, text=True,
        )

    first = boot()
    assert first.returncode == 0, first.stdout + first.stderr
    # An install whose stamp lags its (already healed) schema: the state align_stamp_to_head advances.
    from alembic.script import ScriptDirectory

    from src.database.migrate import _alembic_config

    script = ScriptDirectory.from_config(_alembic_config())
    parent = script.get_revision(script.get_current_head()).down_revision
    assert isinstance(parent, str)
    assert _alembic(["stamp", parent], tmp_path).returncode == 0
    second = boot()
    assert second.returncode == 0, "view missing after the stamp alignment: " + second.stdout + second.stderr

