"""The memory a restore's staged schema upgrade needs (docket row 822).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY THE UPGRADE NEEDS MEMORY. An import upgrades its staged copy to the running schema before the merge
(``prepare_staged_corpus``). On an encrypted store that copy is keyed, and a keyed connection keeps its temp
structures in MEMORY on purpose: SQLCipher's compiled default, and a temp FILE would hold sorted rows in the clear
(``src/database/article_indexes.py``, the ``staged_key`` seal). With temp storage in memory SQLite's sorter never
spills to a file (``vdbesort.c``: no PMA size is set when the temp store is memory), so ``CREATE INDEX`` over an
existing table holds one sort record per row in RAM until the index is written: the index's key bytes plus the row
id plus a fixed cost per record (the record header, the sorter's list node, the allocator's chunk). On the field a
22 GB backup from July took 2.0 to 2.7 GB in this step on a 1 to 4 GB machine.

WHAT IS COUNTED. :data:`HEAVY_INDEX_BUILDS` names every migration that builds an index on an existing table that is
not in :data:`KNOWN_SMALL_TABLES` (settings, registries, catalogues): articles, links, keyword mentions, keywords,
merge provenance. An index on a table the same migration creates is empty when it is built and is not listed.
Only the migrations still to run on the staged file are counted, and an index the file already carries (a store
whose boot self-heal built it, or an ``IF NOT EXISTS``) costs nothing. The builds run one after another and each
sort's memory is freed when its index is written, so the need is the LARGEST build, not the sum.

LIMITS, stated: the migrations that UPDATE every row of a big table (``d3e4f5a6b7c8`` articles,
``a3b4c5d6e7f8`` keyword mentions, ``a2b3c4d5e6f7`` keywords, all from before 0.4) are not counted; see
:data:`_ROW_FIXED_BYTES` for what was measured. A future migration that builds an index on a counted table must
be added here: ``tests/test_staged_upgrade_memory_gate_row822.py`` fails when one is not (any table not listed as
small counts).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

#: revision -> the index builds it runs on a corpus-sized table: (index, table, key columns, the column a partial
#: index requires NOT NULL, or None).
#: An expression key is listed by the column of the same width: ``ix_article_observed`` is
#: ``coalesce(published_at, created_at)`` (two datetimes of one shape), ``idx_article_title_nocase`` is
#: ``title COLLATE NOCASE`` (the title's own bytes).
HEAVY_INDEX_BUILDS: dict[str, tuple[tuple[str, str, tuple[str, ...], str | None], ...]] = {
    "e2f3a4b5c6d7": (("ix_mention_covering", "keyword_mentions", ("keyword_id", "article_id", "count", "observed_on"), None),),
    "a2b3c4d5e6f7": (("idx_keyword_mention_count", "keywords", ("mention_count",), None),),
    "b4c5d6e7f8a9": (("ix_mention_date_keyword", "keyword_mentions", ("observed_on", "keyword_id", "count"), None),),
    "d6e7f8a9b0c1": (("ix_keyword_mentions_source_id", "keyword_mentions", ("source_id",), None),),
    "5ea842778603": (("ix_article_observed", "articles", ("published_at",), None),),
    "04c029205aa8": (("idx_article_source_sentiment", "articles", ("source_id", "sentiment_score"), None),),
    "95120f685050": (("idx_article_quarantined", "articles", ("quarantined",), None),),
    "d4e9c1a7b036": (("idx_article_link_dedup", "article_links", ("article_id", "url", "position"), None),),
    "7b1e4a93c26d": (("idx_article_created_lang", "articles", ("created_at", "language", "detected_language"), None),),
    "3f9c17ab42de": (
        ("idx_article_top_keyword", "articles", ("top_keyword_count", "top_keyword_id"), None),
        ("ix_mention_article_count", "keyword_mentions", ("article_id", "count", "keyword_id"), None),
    ),
    "6933c8d7c7b0": (("idx_article_feed_scan", "articles", ("quarantined", "source_id", "id"), None),),
    "a8cbf5556b39": (("ix_mention_created_id", "keyword_mentions", ("created_at", "id"), None),),
    "1f504b87844f": (("idx_article_keyword_indexed_at", "articles", ("keyword_indexed_at",), None),),
    "ea0be5f53d2f": (("idx_keyword_counter_freshness", "keywords", ("mention_count", "last_reconciled_at"), None),),
    "a7c9e1b3d5f7": (("ix_merged_rows_key", "merged_rows", ("table_name", "row_key"), "row_key"),),
    "c3a91f5e7b24": (
        ("idx_article_language_published", "articles", ("language", "published_at"), None),
        ("idx_article_title_nocase", "articles", ("title",), None),
    ),
    "a7c3e5f19b20": (("idx_article_link_article_url", "article_links", ("article_id", "normalized_url"), None),),
    # Row 1150: the conflict rail's covering index, on the UCDP events the person loaded (up to a few million rows).
    "f1150a7c2b9e": ((
        "ix_conflict_event_country_tally", "conflict_events",
        ("dataset", "version", "iso2", "date_start", "violence_type", "deaths_low", "deaths_best", "deaths_high"), None,
    ),),
}

#: The tables whose size does NOT follow the corpus (settings, registries, catalogues and the operator's own lists):
#: an index built on one of them is not counted. Every OTHER table is, so a table added later is counted by default;
#: the guard test fails when a migration builds an index on a counted table that is not listed above.
KNOWN_SMALL_TABLES = frozenset({
    "ai_custom_prompt", "alembic_version", "app_state", "corpus_id_counter", "corpus_segments", "derived_meta",
    "external_sources", "feed_fetch_state", "feed_proposals", "host_mismatch_confirmed", "index_engines",
    "ipcc_predictions", "keyword_categories", "keyword_family_overrides", "keyword_supergroup_members",
    "keyword_supergroups", "law_documents", "law_format_changes", "law_text_returns", "link_classification_rules",
    "market_extraction_rules", "merge_batches", "source_candidates", "source_credibility_rules",
    "source_group_association", "source_groups", "source_metadata", "sources", "stat_subscriptions", "watches",
    "wiki_pages",
})
#: The estimate's fitted margin: it was 4 to 17 % ABOVE every measured build, so a refusal divides it by this before
#: comparing (``merge.check_memory_for_staged_upgrade``); the warning keeps the padded figure.
ESTIMATE_MARGIN = 1.17

#: RAM per sorted row = _RECORD_FACTOR x the sort record's bytes (key, header, row id) + _ROW_FIXED_BYTES. FITTED,
#: not derived: the per-record costs read in ``vdbesort.c`` (a list node and one allocation per record) are additive,
#: yet the measured rise grows faster than the key, so both terms are taken from the measured builds (keyed synthetic
#: stores, RSS rise in a worker thread) and set so that every one is at or under the estimate: keys of 29 B (3 M
#: mentions, 68 B/row measured, estimate +5 %), 77 B (600 k titles, 131 B/row, +13 %), 80 B (2 M link urls,
#: 146 B/row, +4 %) and, not used for the fit, 100 B (2 M link urls with position, 158 B/row, +17 %). A whole chain of
#: 42 migrations from a July store peaked at the same rise as its largest build alone (300.5 vs 300.6 MiB).
_RECORD_FACTOR = 1.6
_ROW_FIXED_BYTES = 24
#: What the upgrade itself adds before any sort: the alembic and migration modules it imports, the engine. Row 820
#: measured about 45 MiB left by those modules after a release; rounded up.
UPGRADE_BASE_BYTES = 64 * 1024 * 1024
#: Rows read to size an average key: this many probes of :data:`_SAMPLE_ROWS` rows each, spread over the row ids.
_SAMPLE_PROBES = 8
_SAMPLE_ROWS = 250


@dataclass(frozen=True)
class UpgradeNeed:
    """The estimate: the largest pending build, in bytes (0 when nothing pending sorts), and what it is."""

    bytes: int
    index: str | None = None
    table: str | None = None
    rows: int = 0
    per_row: int = 0


def _value_bytes(v: object) -> int:
    """The bytes SQLite's record format stores for one value."""
    if v is None:
        return 0
    if isinstance(v, bool):
        return 0
    if isinstance(v, int):
        a = abs(v)
        if a <= 1:
            return 0
        for width, limit in ((1, 1 << 7), (2, 1 << 15), (3, 1 << 23), (4, 1 << 31), (6, 1 << 47)):
            if a < limit:
                return width
        return 8
    if isinstance(v, float):
        return 8
    if isinstance(v, str):
        return len(v.encode("utf-8", "surrogatepass"))
    if isinstance(v, (bytes, bytearray, memoryview)):
        return len(v)
    return 8


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in con.execute(f"PRAGMA table_info({_quote(table)})").fetchall()}


def _avg_key_bytes(con: sqlite3.Connection, table: str, present: list[str], where: str | None) -> float:
    """Average stored bytes of ``present`` over a spread sample of rows (seeks by row id, never a scan)."""
    if not present:
        return 0.0
    lo, hi = con.execute(f"SELECT MIN(rowid), MAX(rowid) FROM {_quote(table)}").fetchone()  # noqa: S608  # nosec B608 # names from this module's own map
    if lo is None:
        return 0.0
    cols = ", ".join(_quote(c) for c in present)
    cond = f" AND ({where})" if where else ""
    total, n = 0, 0
    step = max(1, (int(hi) - int(lo)) // _SAMPLE_PROBES)
    for start in range(int(lo), int(hi) + 1, step):
        rows = con.execute(
            f"SELECT {cols} FROM {_quote(table)} WHERE rowid >= ?{cond} ORDER BY rowid LIMIT {_SAMPLE_ROWS}",  # noqa: S608  # nosec B608
            (start,),
        ).fetchall()
        for row in rows:
            total += sum(_value_bytes(v) for v in row)
            n += 1
    return total / n if n else 0.0


def build_need(
    con: sqlite3.Connection, table: str, key: tuple[str, ...], where: str | None,
    counts: dict[tuple[str, str | None], int] | None = None,
) -> tuple[int, int]:
    """(rows, bytes per row) one index build would sort on this file: a key column the file does not carry yet is
    added NULL by its migration and stores nothing; a filter on a column it does not carry matches no row."""
    cols = _columns(con, table)
    if not cols:
        return 0, 0
    if where is not None and where not in cols:
        return 0, 0  # the migration adds the column NULL: a partial index on it holds nothing
    where = f"{_quote(where)} IS NOT NULL" if where is not None else None
    cond = f" WHERE {where}" if where else ""
    counts = {} if counts is None else counts
    if (table, where) not in counts:  # each table (and filter) is counted once per estimate
        counts[(table, where)] = int(con.execute(f"SELECT COUNT(*) FROM {_quote(table)}{cond}").fetchone()[0])  # noqa: S608  # nosec B608
    rows = counts[(table, where)]
    if rows == 0:
        return 0, 0
    present = [c for c in key if c in cols]
    # header: its own size byte plus one serial type per key column and the row id; the row id itself
    record = _avg_key_bytes(con, table, present, where) + 1 + (len(key) + 1) + _value_bytes(rows)
    return rows, int(_RECORD_FACTOR * record + _ROW_FIXED_BYTES + 0.999)


def estimate(con: sqlite3.Connection, pending: Iterable[str]) -> UpgradeNeed:
    """The largest sort the pending migrations will run on the file open on ``con``."""
    existing = {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
    best = UpgradeNeed(0)
    seen: set[str] = set()
    counts: dict[tuple[str, str | None], int] = {}
    for rev in pending:
        for index, table, key, where in HEAVY_INDEX_BUILDS.get(rev, ()):
            if index in existing or index in seen:
                continue
            seen.add(index)
            rows, per_row = build_need(con, table, key, where, counts)
            if rows * per_row > best.bytes:
                best = UpgradeNeed(rows * per_row, index, table, rows, per_row)
    return best


def estimate_file(path: Path | str, pending: Iterable[str]) -> UpgradeNeed:
    """:func:`estimate` on a staged file, opened read-only (keyed when the import sealed it)."""
    from src.backup.staged_key import open_staged

    con = open_staged(path)
    try:
        return estimate(con, list(pending))
    finally:
        con.close()
