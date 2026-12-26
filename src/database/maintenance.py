"""
Database maintenance: hot-path indexes, boot-time optimizer stats, statement
deadlines and the on-demand VACUUM tool (the 0.09 performance batch).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Honesty rules:
  * Everything here is mechanical database upkeep — no data is interpreted,
    no scores are computed.
  * Each helper degrades loudly: a deadline aborts with a typed error the API
    maps to an honest 503; VACUUM reports real before/after bytes; nothing is
    silently skipped.
  * mmap is applied to PLAINTEXT stores only — SQLCipher pages cannot be
    memory-mapped through the codec (each page must pass the decrypt), so
    setting it there would claim a speed-up that cannot exist.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from src.monitoring.secret_scrub import log_failure, scrubbed_name

_LOG = logging.getLogger("database.maintenance")

# The keyword analytics aggregate SUM(count)/COUNT(DISTINCT article_id)/
# MIN-MAX(observed_on) GROUP BY keyword_id over the whole mentions table
# (diagnostics export, insights top/trending). Without these payload columns
# in an index every row costs a table b-tree page read — a decrypt each,
# under SQLCipher. With them the scan is index-only. Mirrored in
# KeywordMention.__table_args__ (fresh DBs) and migration e2f3a4b5c6d7
# (alembic-managed DBs); this boot self-heal covers existing installs that
# don't run `make migrate` — create_all does not add indexes to existing
# tables (same pattern as ensure_fts).
HOT_INDEXES: dict[str, str] = {
    "ix_mention_covering": (
        "CREATE INDEX IF NOT EXISTS ix_mention_covering ON keyword_mentions "
        "(keyword_id, article_id, count, observed_on)"
    ),
    # Covering index for the time-windowed trending aggregation (the #1 perf
    # hotspot; see the KeywordMention model). Leads with observed_on so
    # `SUM(count) WHERE observed_on IN [lo,hi) GROUP BY keyword_id` becomes an
    # index-only range scan instead of a heap page read (a decrypt) per row.
    "ix_mention_date_keyword": (
        "CREATE INDEX IF NOT EXISTS ix_mention_date_keyword ON keyword_mentions "
        "(observed_on, keyword_id, count)"
    ),
    # Ordering key for the columnar rollup's FULL build. It streams every mention in
    # (created_at, id) order; without this the ordered keyset was a bare SCAN plus a
    # temp B-tree sort per 50k batch. See the KeywordMention model for why the sort key
    # is created_at rather than the rowid, and why the query had to drop its COALESCE
    # before any index could serve it. Byte-identical to migration a8cbf5556b39.
    "ix_mention_created_id": (
        "CREATE INDEX IF NOT EXISTS ix_mention_created_id ON keyword_mentions "
        "(created_at, id)"
    ),
    # Covering index for the PER-ARTICLE top-keyword reads (Feed ruling 10, and the
    # tied set the Articles tab shows for its visible rows): "keyword_id, count WHERE
    # article_id IN (one page)". ix_mention_article alone finds the rows then reads the
    # heap page for count/keyword_id -- a decrypt per mention row under SQLCipher, and an
    # article carries tens of them. Byte-identical to migration 3f9c17ab42de.
    "ix_mention_article_count": (
        "CREATE INDEX IF NOT EXISTS ix_mention_article_count ON keyword_mentions "
        "(article_id, count, keyword_id)"
    ),
    # Sort key for the Articles tab's own-top-keyword column. Created here only when the
    # columns already exist -- see ensure_hot_indexes' guard; a CREATE INDEX over a
    # missing column is an error, and on a store that has not yet self-healed the columns
    # this index must simply wait for the next boot rather than abort the whole pass.
    "idx_article_top_keyword": (
        "CREATE INDEX IF NOT EXISTS idx_article_top_keyword ON articles "
        "(top_keyword_count, top_keyword_id)"
    ),
    # COVERING index for the Feed's admissibility scan. Its shuffled order is an
    # expression over `id`, so nothing can index the ORDER -- every page walks the whole
    # admissible set, and these three columns are the entire walk (the quarantine filter,
    # the source_id the qualification join rides, and the id the key is computed from).
    # Index-only instead of a row read per candidate: measured 314 ms -> 35 ms per page on
    # a synthetic 200,000-article corpus, and worth more on the encrypted store, where a
    # row read is also a decrypt. Byte-identical to migration 6933c8d7c7b0.
    "idx_article_feed_scan": (
        "CREATE INDEX IF NOT EXISTS idx_article_feed_scan ON articles "
        "(quarantined, source_id, id)"
    ),
    # Expression index on the article "observed date" = coalesce(published_at,
    # created_at) (field-test 2026-07-08 Item 8 P0, the single biggest cost).
    # The corpus date-range probe `min(coalesce(..)), max(coalesce(..))` and the
    # `>= cutoff` range filters in integrity/link-analysis/analytics all wrote a
    # bare `SCAN articles`, dragging every ~35 KB article row (content column)
    # through the SQLCipher codec (measured 4,775 ms x 154 calls = 735 s). With
    # this index those plans become index-only (`SCAN/SEARCH articles USING
    # COVERING INDEX ix_article_observed`). SQLite matches an expression index
    # ONLY when the query expression is written identically; every call site
    # already uses func.coalesce(Article.published_at, Article.created_at), and
    # SQLite normalises the qualified query form against this unqualified index
    # expression. Byte-identical to migration 5ea842778603 (keep in lock-step).
    # NOT on the ORM model: SQLAlchemy cannot reflect expression indexes, so
    # `alembic check` never sees it -- the migration + this self-heal are the
    # two canonical creators, exactly like the mention indexes above.
    "ix_article_observed": (
        "CREATE INDEX IF NOT EXISTS ix_article_observed "
        "ON articles (coalesce(published_at, created_at))"
    ),
    # Covering index for /api/insights/map-coverage's per-source-country GROUP BY
    # (queries.source_country_counts; PR #740/#744 remediation, field-diagnostics
    # #728 item 9.2). EXPLAIN QUERY PLAN confirmed the existing idx_article_source_id
    # is a plain SEARCH (not COVERING) for this query, so every matching row still
    # costs a table page read -- a decrypt, under SQLCipher -- just to read
    # sentiment_score. Mirrored in Article.__table_args__ (fresh DBs) and migration
    # 04c029205aa8 (alembic-managed DBs); this boot self-heal covers existing
    # installs that don't run `make migrate`.
    "idx_article_source_sentiment": (
        "CREATE INDEX IF NOT EXISTS idx_article_source_sentiment "
        "ON articles (source_id, sentiment_score)"
    ),
    # S3.2 (2026-07-23 field-feedback workflow): every search/browse query filters on
    # articles.quarantined -- mirrored on the ORM model's __table_args__ (fresh DBs) +
    # the migration (alembic-managed DBs); this boot self-heal covers existing installs
    # that don't run `make migrate`.
    "idx_article_quarantined": (
        "CREATE INDEX IF NOT EXISTS idx_article_quarantined ON articles (quarantined)"
    ),
    # Restore-merge link dedup (field logs 2026-07-31: the link-graph step was
    # 2483 s of report #15's 2857 s merge, over 4,163,474 incoming link rows --
    # every one of them a duplicate). Makes the per-row EXISTS index-only instead
    # of a seek-then-row-read of two String(1000) columns; see the ArticleLink
    # model for the measured EXPLAIN plans. Mirrored on the model (fresh DBs) and
    # migration d4e9c1a7b036 (alembic-managed); this covers installs that never
    # run `make migrate`. ONE-TIME BUILD COST on an existing large corpus, paid at
    # the next boot -- same as every other entry here.
    "idx_article_link_dedup": (
        "CREATE INDEX IF NOT EXISTS idx_article_link_dedup "
        "ON article_links (article_id, url, position)"
    ),
    # convergence._shared_origin's GROUP BY normalized_url over a set of article ids (R455/R611): answered
    # from the index instead of one row read per link (1,392 -> 171 ms on 4.16 M scattered links, SQLCipher,
    # cold). DEFERRED: a sort of every link's url, about 100 bytes of RAM per link measured, so it is built by
    # the ``article-indexes`` start-up step (src/database/article_indexes.py) with its free-space and memory
    # gates, never inside init_db. Mirrored on the model and in migration a7c3e5f19b20.
    "idx_article_link_article_url": (
        "CREATE INDEX IF NOT EXISTS idx_article_link_article_url "
        "ON article_links (article_id, normalized_url)"
    ),
    # Per-language corpus-growth feed (snapshots.article_counts_by_language): a
    # created_at range scan that reads `language` per row to GROUP BY it. Without
    # this, idx_article_created_at finds the rows and then fetches each full article
    # row for one 10-char column -- the same codec trap as the entries above.
    # detected_language rides along only to keep the unassigned/deduced tally in the
    # same call index-only. Mirrored on the model (fresh DBs) + migration
    # 7b1e4a93c26d (alembic-managed); this covers installs that never migrate.
    "idx_article_created_lang": (
        "CREATE INDEX IF NOT EXISTS idx_article_created_lang "
        "ON articles (created_at, language, detected_language)"
    ),
    # Sort key for backfill_corpus's PRH-01 queue order (src/analytics/store.py):
    # `ORDER BY keyword_indexed_at ASC NULLS FIRST, id ASC`, run on every call and worst
    # on exactly the large-unindexed-backlog scenario that query exists to fix. The
    # column itself is additive (migration 7280ec4d08b1, 2026-09-07), so this index needs
    # the same _INDEX_REQUIRES guard below as the other post-hoc columns in this table.
    # Mirrored on the model (fresh DBs) + migration (alembic-managed); this self-heal
    # covers installs that never run `make migrate`.
    "idx_article_keyword_indexed_at": (
        "CREATE INDEX IF NOT EXISTS idx_article_keyword_indexed_at "
        "ON articles (keyword_indexed_at)"
    ),
    # The article list's language filter (R128, 2026-10-06). The list orders by the date, which
    # idx_article_language (language) does not carry: the planner found the rows by language and then
    # read one whole row per candidate to sort them (1,284 ms cold on a 40,000-article, 2 GB store).
    # Language FIRST (the filter is an equality), the date SECOND (the order), so the walk is one
    # index range read backwards with no sort step: 1,284 -> 3 ms cold, plan `SEARCH articles USING
    # COVERING INDEX`. DEFERRED (see DEFERRED_INDEXES): built by the start-up step that shows in the
    # task manager, not inside init_db. Mirrored on the model and in migration c3a91f5e7b24.
    "idx_article_language_published": (
        "CREATE INDEX IF NOT EXISTS idx_article_language_published "
        "ON articles (language, published_at)"
    ),
    # The article list's sort by title, which orders COLLATE NOCASE (src/api/main.py:_query_articles):
    # a plain index on title cannot serve it, the collation has to be the index's own. With it the
    # sort is an index walk (807 -> 3 ms cold, same store) instead of reading every row's title and
    # sorting them. DEFERRED, like the one above. NOT a drift: the model declares it through the
    # `collate(title, "NOCASE")` and the stamp alignment reports no difference with
    # it present or absent (tests/test_article_indexes.py pins both). Migration c3a91f5e7b24.
    "idx_article_title_nocase": (
        "CREATE INDEX IF NOT EXISTS idx_article_title_nocase "
        "ON articles (title COLLATE NOCASE)"
    ),
}

# The HOT_INDEXES entries init_db does NOT build: a CREATE INDEX over a corpus-sized table reads every
# row once and holds the write lock while it runs, so on a big store on a slow drive it is minutes with
# nothing on screen, inside the call that opens the database. They are built instead by the
# ``article-indexes`` start-up step (src/database/article_indexes.py): after the check of the data
# files, one at a time, with the free space measured first and its progress in the task manager. A
# database that has no articles yet (a fresh one) gets them from create_all with the table.
DEFERRED_INDEXES: frozenset[str] = frozenset(
    {"idx_article_language_published", "idx_article_title_nocase", "idx_article_link_article_url"}
)

# --------------------------------------------------------------------------- #
# PROPOSED, deliberately NOT wired: idx_keyword_normterm_nocase
# --------------------------------------------------------------------------- #
# The omnibar's keyword group (src/api/search_omni.py:_keywords_group) runs a PREFIX
# match, `normalized_term LIKE 'abc%'`, per debounced keystroke. SQLite rewrites that
# into a range scan only when the indexed column's collation matches the LIKE
# case-sensitivity -- and with `case_sensitive_like` off (the default) that means
# NOCASE. `idx_keyword_normalized_term` is BINARY, so the rewrite can never fire and
# the query reads EVERY key. On the field corpus that is ~5M keys, twice per keystroke.
#
#   CREATE INDEX idx_keyword_normterm_nocase ON keywords (normalized_term COLLATE NOCASE)
#
# MEASURED on a 2,000,000-row fixture carrying this table's REAL index set (plaintext;
# the SQLCipher codec multiplies it -- this machine has measured 2.4x):
#   before  count(*)  SCAN ... USING COVERING INDEX   126.7 ms
#           top-3     full traversal + TEMP B-TREE    140.8 ms
#   after   count(*)  SEARCH ... (term>? AND term<?)    0.02 ms
#           top-3     SEARCH ... (term>? AND term<?)    0.22 ms
# Characterised by tests/test_keyword_prefix_index.py against the statements the
# PRODUCTION path emits, in both directions.
#
# WHY IT IS NOT IN THE DICT ABOVE, which is the part worth reading. Every entry there
# is mirrored on its model, and that is not tidiness: `alembic_stamp_align` compares
# the live schema against the models, so an index the self-heal creates but the model
# does not declare reads as schema DRIFT and flips the stamp verdict to
# "schema-behind" (reproduced -- it is what caught this). Mirroring it does not fix
# that either: `COLLATE NOCASE` makes it an EXPRESSION index, and alembic's
# autogenerate cannot compare those --
#   "Generating approximate signature for index ... The dialect implementation should
#    either skip expression indexes or provide a custom implementation"
# -- after which it reports a permanent spurious "changed index". So shipping this
# needs a migrations-layer decision (an `include_object` exclusion, or an equivalent),
# which belongs to whoever owns models.py/migrations rather than to a perf pass.
# UPDATE (R128, 2026-10-06): idx_article_title_nocase (above, in HOT_INDEXES) IS a COLLATE NOCASE
# index and ships declared on its model as ``collate(title, "NOCASE")`` (NOT as a ``text()``: that
# form reads as a permanent ``remove_index``); the stamp alignment reports no difference with it present
# or absent (tests/test_article_indexes.py). That is the mirroring this note says is missing, so this
# index may be shippable the same way -- not tried here.
# Two honest limits on the numbers above, for whoever picks it up: WHICH full
# traversal the planner takes before the fix varies with table statistics and with the
# exact ORDER BY form (a bare table scan and a full index scan were both measured), so
# the tests assert only the range-SEARCH-vs-full-traversal distinction; and a very
# broad prefix still sorts all its matches by frequency (a 1-char prefix measured
# 119 ms even after the fix), though the endpoint's own `min_length=2` keeps the
# realistic worst case near 4 ms.


# Indexes here that are built over a column added by one of the additive self-heal
# helpers below, rather than by the original schema. On a store that has not yet been
# self-healed the column is simply absent for one boot, and CREATE INDEX over a missing
# column is an ERROR -- which, inside the single transaction ensure_hot_indexes opens,
# would abort EVERY index in this map and then propagate out of init_db, i.e. one
# not-yet-healed column would take the whole boot down. The callers all run the column
# self-heal first, so this is defence in depth for any that is ever added that does not.
#
# Declared explicitly per index rather than wrapping the loop in try/except: a genuine
# DDL error (a typo, a corrupt store) must still surface loudly. Only "the column is not
# there yet", a state we know is transient, is allowed to skip.
_INDEX_REQUIRES: dict[str, tuple[str, tuple[str, ...]]] = {
    "idx_article_created_lang": ("articles", ("detected_language",)),
    "idx_article_quarantined": ("articles", ("quarantined",)),
    "idx_article_top_keyword": ("articles", ("top_keyword_count", "top_keyword_id")),
    "idx_article_feed_scan": ("articles", ("quarantined", "source_id", "id")),
    "idx_article_keyword_indexed_at": ("articles", ("keyword_indexed_at",)),
}


def _owed_to_bulk_heal(conn) -> set[str]:
    """The indexes an open bulk-build marker names (``derived_meta`` key ``bulk_build_open``), else empty.
    Read raw: this runs inside ``init_db`` before anything else may have opened the ORM."""
    from src.analytics.bulk_build import BULK_BUILD_KEY

    try:
        row = conn.execute(text("SELECT value FROM derived_meta WHERE key = :k"), {"k": BULK_BUILD_KEY}).fetchone()
    except Exception:  # noqa: BLE001 - no derived_meta yet: nothing can be owed
        return set()
    if row is None:
        return set()
    return {p for p in str(row[0] or "").split("\n")[1:] if p}


def ensure_hot_indexes(engine: Engine, *, include_deferred: bool = True) -> list[str]:
    """Create any missing hot-path indexes (idempotent). Returns those created.

    ``include_deferred=False`` leaves out :data:`DEFERRED_INDEXES`, the ones the start-up step builds
    with a visible progress; ``init_db`` passes it. Every other caller keeps the whole map."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    created: list[str] = []
    skipped: list[str] = []
    with engine.begin() as conn:
        existing = {
            r[0]
            for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='index'")
            ).fetchall()
        }
        cols_of: dict[str, set[str]] = {}
        # R825 (b): an index an open bulk-build window dropped is the background heal's to rebuild
        # (src/analytics/bulk_build.py), never a CREATE INDEX inside the call that opens the database.
        owed = _owed_to_bulk_heal(conn) if not include_deferred else set()
        for name, ddl in HOT_INDEXES.items():
            if name in existing:
                continue
            if not include_deferred and name in DEFERRED_INDEXES:
                continue
            if name in owed:
                continue
            need = _INDEX_REQUIRES.get(name)
            if need is not None:
                table, columns = need
                if table not in cols_of:
                    cols_of[table] = {
                        r[1]
                        for r in conn.execute(text(f"PRAGMA table_info({table})")).fetchall()  # noqa: S608  table name is a literal from the module-level _INDEX_REQUIRES map, never input
                    }
                if not set(columns).issubset(cols_of[table]):
                    skipped.append(name)
                    continue
            conn.execute(text(ddl))
            created.append(name)
    if skipped:
        _LOG.info(
            "deferred hot-path index(es) until their column(s) exist: " + ", ".join(skipped)
        )
    if created:
        _LOG.info(f"created hot-path index(es): {', '.join(created)}")
    return created


# De-churn backoff columns on feed_fetch_state (field log finding F). create_all
# materialises a MISSING table but never adds columns to an existing one, and not
# every install runs `make migrate`, so an install that already has
# feed_fetch_state (from the conditional-GET ship) needs these added at boot.
# Same self-heal pattern as ensure_hot_indexes; idempotent (checks PRAGMA first).
_FEED_BACKOFF_COLUMNS: dict[str, str] = {
    "consecutive_unchanged": "ALTER TABLE feed_fetch_state ADD COLUMN consecutive_unchanged INTEGER",
    "skip_until": "ALTER TABLE feed_fetch_state ADD COLUMN skip_until DATETIME",
    # Row 465: the rolling per-pass outcome counter (src.ingest.outcome_history). NULL until the feed's next pass.
    "recent_outcomes": "ALTER TABLE feed_fetch_state ADD COLUMN recent_outcomes TEXT",
}


def ensure_feed_backoff_columns(engine: Engine) -> list[str]:
    """Add the missing per-feed backoff columns to feed_fetch_state (idempotent).

    Returns the column names added. No-op on a fresh DB (create_all already built
    them from the model) or a non-sqlite backend or if the table doesn't exist yet.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='feed_fetch_state'")
        ).fetchone()
        if not has_table:
            return []
        existing = {
            r[1] for r in conn.execute(text("PRAGMA table_info(feed_fetch_state)")).fetchall()
        }
        for name, ddl in _FEED_BACKOFF_COLUMNS.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added feed_fetch_state backoff column(s): {', '.join(added)}")
    return added


_ARTICLE_ANALYSIS_COLUMNS: dict[str, str] = {
    "prompt_text": "ALTER TABLE article_analyses ADD COLUMN prompt_text TEXT",
}


def ensure_article_analysis_columns(engine: Engine) -> list[str]:
    """Add the missing article_analyses columns (idempotent).

    The live DB is never auto-upgraded by alembic (only staged copies are), so a new
    column the model expects must be self-healed at boot for existing stores, exactly
    like the feed-backoff columns. No-op on a fresh DB (create_all built them) or a
    non-sqlite backend or if the table doesn't exist yet.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='article_analyses'")
        ).fetchone()
        if not has_table:
            return []
        existing = {
            r[1] for r in conn.execute(text("PRAGMA table_info(article_analyses)")).fetchall()
        }
        for name, ddl in _ARTICLE_ANALYSIS_COLUMNS.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added article_analyses column(s): {', '.join(added)}")
    return added


# K1/K2 identity seams (data-architecture Slice 5): content_multihash + canon_version
# on articles, for stores created before these columns existed. Additive + nullable; the
# backfill is a pure string op over the small `hash`/`canonical_url` columns (no content
# decrypt), so it is cheap even on a large encrypted corpus.
_ARTICLE_IDENTITY_COLUMNS: dict[str, str] = {
    "content_multihash": "ALTER TABLE articles ADD COLUMN content_multihash VARCHAR(80)",
    "canon_version": "ALTER TABLE articles ADD COLUMN canon_version VARCHAR(16)",
}

#: The ``canon_version`` the backfill writes on rows that predate the column: ``url-v1``, as the Alembic revision
#: (d3e4f5a6b7c8) writes it. Not :data:`~src.utils.url_utils.CANON_VERSION`: a row stored before the column existed was
#: canonicalised by url-v1's rules (or an older build's), never by a later version's (R628 bumped it to url-v2).
_CANON_VERSION_BACKFILL = "url-v1"

# Which ARTIFACT a merge batch came from, so a re-import of the same bytes can be
# refused up front. Additive + nullable, and deliberately NOT backfilled: the
# digest of an artifact merged before this column existed is genuinely unknown,
# and inventing one would risk skipping an import that was never actually done.
_MERGE_BATCH_SOURCE_COLUMNS: dict[str, str] = {
    "source_digest": "ALTER TABLE merge_batches ADD COLUMN source_digest VARCHAR(64)",
}


def ensure_merge_batch_source_digest(engine: Engine) -> list[str]:
    """Self-heal ``merge_batches.source_digest`` (+ its index) on an existing store.

    Mirrors the other self-heals -- the live DB never auto-runs alembic. Existing
    rows keep NULL, which never matches a lookup, so an older corpus simply does
    the redundant import once more and records the digest on its way through.
    Idempotent; no-op on non-sqlite or a store with no merge_batches table.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='merge_batches'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(merge_batches)")).fetchall()}
        for name, ddl in _MERGE_BATCH_SOURCE_COLUMNS.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_merge_batches_source_digest"
                " ON merge_batches (source_digest)"
            )
        )
    return added


def ensure_article_identity_columns(engine: Engine) -> list[str]:
    """Self-heal ``articles.content_multihash`` / ``canon_version`` + backfill them.

    Mirrors the other self-heals (the live DB never auto-runs alembic). content_multihash
    is backfilled as ``sha2-256:<hash>`` for rows whose hash is a 64-char SHA-256 digest
    (every ingest path produces one) — never a fabricated label for an odd hash; the
    bare-hex dedup ``hash`` is untouched. canon_version is backfilled to ``url-v1`` for existing
    rows, as the Alembic revision does (they were canonicalised before the column existed, so by
    url-v1's rules at the latest; ``CANON_VERSION`` moved on to url-v2 in R628).
    Idempotent; no-op on a fresh DB / non-sqlite / missing table.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    from src.utils.url_utils import CONTENT_HASH_ALGO

    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='articles'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(articles)")).fetchall()}
        for name, ddl in _ARTICLE_IDENTITY_COLUMNS.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        with engine.begin() as conn:
            if "content_multihash" in added:
                conn.execute(
                    text(
                        "UPDATE articles SET content_multihash = :pfx || hash "
                        "WHERE content_multihash IS NULL AND length(hash) = 64"
                    ),
                    {"pfx": f"{CONTENT_HASH_ALGO}:"},
                )
            if "canon_version" in added:
                conn.execute(
                    text("UPDATE articles SET canon_version = :v WHERE canon_version IS NULL"),
                    {"v": _CANON_VERSION_BACKFILL},
                )
        _LOG.info(f"added + backfilled articles identity column(s): {', '.join(added)}")
    return added


# Source IP provenance (data-architecture Slice 6a): server_ip / ip_observed_at /
# server_ip_reason on articles, for stores created before these columns existed. All
# nullable, NO backfill -- a pre-existing article simply has no captured server IP
# (honest NULL), and future fetches populate it forward via the pipeline.
_ARTICLE_IP_COLUMNS: dict[str, str] = {
    "server_ip": "ALTER TABLE articles ADD COLUMN server_ip VARCHAR(45)",
    "ip_observed_at": "ALTER TABLE articles ADD COLUMN ip_observed_at DATETIME",
    "server_ip_reason": "ALTER TABLE articles ADD COLUMN server_ip_reason VARCHAR(64)",
}


def ensure_article_ip_columns(engine: Engine) -> list[str]:
    """Self-heal the source-IP columns on ``articles`` (idempotent, additive).

    No backfill: existing articles have no captured server IP (honest NULL); the fetch
    pipeline populates them forward. No-op on a fresh DB / non-sqlite / missing table.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='articles'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(articles)")).fetchall()}
        for name, ddl in _ARTICLE_IP_COLUMNS.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added articles source-IP column(s): {', '.join(added)}")
    return added


# QUARANTINE columns (S3.2, 2026-07-23 field-feedback workflow). Additive + NULLABLE,
# no backfill -- an existing article simply has quarantined=NULL ("never judged"),
# treated identically to False by every reader (Article.quarantined.isnot(True)). Same
# self-heal pattern as the IP/identity columns.
_ARTICLE_QUARANTINE_COLUMNS: dict[str, str] = {
    "quarantined": "ALTER TABLE articles ADD COLUMN quarantined BOOLEAN",
    "quarantine_reason": "ALTER TABLE articles ADD COLUMN quarantine_reason VARCHAR(255)",
    "quarantine_criteria_version": "ALTER TABLE articles ADD COLUMN quarantine_criteria_version VARCHAR(40)",
    "quarantined_at": "ALTER TABLE articles ADD COLUMN quarantined_at DATETIME",
}


def ensure_article_quarantine_columns(engine: Engine) -> list[str]:
    """Self-heal the quarantine columns on ``articles`` (idempotent, additive).

    No backfill: an existing article has quarantined=NULL (never judged), identical in
    meaning to quarantined=False. No-op on a fresh DB / non-sqlite / missing table."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='articles'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(articles)")).fetchall()}
        for name, ddl in _ARTICLE_QUARANTINE_COLUMNS.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added articles quarantine column(s): {', '.join(added)}")
    return added


# THE ARTICLE'S OWN TOP KEYWORD (rulings 23/38/39, field feedback 2026-08-07). Additive
# + NULLABLE with NO backfill: an existing article keeps NULL, which means "never
# computed" and is deliberately distinct from "no keywords" -- index_article fills it
# forward at ingest, and a re-index fills an existing corpus. Same self-heal pattern as
# the quarantine / detected_language columns above, because not every install runs alembic.
_ARTICLE_TOP_KEYWORD_COLUMNS: dict[str, str] = {
    "top_keyword_id": "ALTER TABLE articles ADD COLUMN top_keyword_id INTEGER",
    "top_keyword_count": "ALTER TABLE articles ADD COLUMN top_keyword_count INTEGER",
    "top_keyword_tied_n": "ALTER TABLE articles ADD COLUMN top_keyword_tied_n INTEGER",
}


# THE KEYWORD PASS'S ATTEMPT RECORD (PRH-01). Additive + NULLABLE with NO backfill:
# an existing article reads NULL, which means "keyword indexing has never been attempted
# here" -- the same thing a genuinely never-attempted article means, and the correct
# reading for both (worth trying). Populates forward from index_article. Same self-heal
# pattern as the quarantine / detected_language / top_keyword columns above.
_ARTICLE_KEYWORD_INDEXED_COLUMN: dict[str, str] = {
    "keyword_indexed_at": "ALTER TABLE articles ADD COLUMN keyword_indexed_at DATETIME",
}


def ensure_article_keyword_indexed_column(engine: Engine) -> list[str]:
    """Self-heal ``articles.keyword_indexed_at`` (idempotent, additive).

    No backfill, deliberately: stamping every existing article now would claim an
    attempt that never happened, and the honest NULL already sorts such an article
    FIRST in the backfill queue, which is exactly where it belongs."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='articles'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(articles)")).fetchall()}
        for name, ddl in _ARTICLE_KEYWORD_INDEXED_COLUMN.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added articles column(s): {', '.join(added)}")
    return added


#: R824 (row 405): the stage version and carry provenance on both stamp tables. The live store is never put through alembic, so
#: an existing install gets them here (create_all builds them on a fresh one). No backfill: NULL is "written before the record".
_STAMP_PROVENANCE_COLUMNS: dict[str, tuple[str, ...]] = {
    "article_index_stamps": ("stage_version", "carried_from_batch"),
    "article_www_stamps": ("stage_version", "carried_from_batch"),
}


def ensure_stamp_provenance_columns(engine: Engine) -> list[str]:
    """Self-heal the stamp tables' ``stage_version`` and ``carried_from_batch`` (R824; idempotent, additive, a plain ADD COLUMN)."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        for table, columns in _STAMP_PROVENANCE_COLUMNS.items():
            if not conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name=:t"), {"t": table}
            ).fetchone():
                continue
            existing = {r[1] for r in conn.execute(text(f"PRAGMA table_info({table})")).fetchall()}  # noqa: S608  # nosec B608 # module-local literals
            for name in columns:
                if name in existing:
                    continue
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} INTEGER"))  # nosec B608 # module-local literals
                added.append(f"{table}.{name}")
    if added:
        _LOG.info(f"added stamp provenance column(s): {', '.join(added)}")
    return added


def ensure_article_top_keyword_columns(engine: Engine) -> list[str]:
    """Self-heal the articles top-keyword precompute columns (idempotent, additive).

    Must run BEFORE ensure_hot_indexes, which builds idx_article_top_keyword over them.
    No backfill (see the module note above). No-op on a fresh DB / non-sqlite / missing
    table."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='articles'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(articles)")).fetchall()}
        for name, ddl in _ARTICLE_TOP_KEYWORD_COLUMNS.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added articles top-keyword column(s): {', '.join(added)}")
    return added


# Secondary/deduced language column (field §2.6). Same additive self-heal as the IP /
# identity columns: create_all builds it on a fresh DB, this ALTERs an existing one, and
# not every install runs alembic. No backfill -- it populates forward at ingest/re-index
# (only for articles whose authoritative `language` is NULL).
_ARTICLE_DETECTED_LANG_COLUMN: dict[str, str] = {
    "detected_language": "ALTER TABLE articles ADD COLUMN detected_language VARCHAR(10)",
}


def ensure_article_detected_language_column(engine: Engine) -> list[str]:
    """Self-heal the ``articles.detected_language`` column (idempotent, additive)."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='articles'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(articles)")).fetchall()}
        for name, ddl in _ARTICLE_DETECTED_LANG_COLUMN.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added articles deduced-language column(s): {', '.join(added)}")
    return added


# S05-01 (Q606 = a): a saved search keeps its full filter set as JSON beside its query.
# Additive, NO backfill -- an existing watch has no filters, which is what NULL says.
_WATCH_FILTERS_COLUMN: dict[str, str] = {
    "filters": "ALTER TABLE watches ADD COLUMN filters TEXT",
    # Row 1248 (R1117): the kept articles' content hashes. Additive, NO backfill: NULL compares nothing, and the watch
    # pass records it on its own (``src.analytics.watches``).
    "last_seen_hashes": "ALTER TABLE watches ADD COLUMN last_seen_hashes TEXT",
}


def ensure_watch_filters_column(engine: Engine) -> list[str]:
    """Self-heal the ``watches.filters`` and ``watches.last_seen_hashes`` columns (idempotent, additive)."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='watches'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(watches)")).fetchall()}
        for name, ddl in _WATCH_FILTERS_COLUMN.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added watches column(s): {', '.join(added)}")
    return added


# R826 stage 3a (b8d4f2a6c1e9): the registry's half of a segment's generation number. Additive, nullable, NO backfill: NULL
# is "none recorded yet" and is never compared. ``ALTER TABLE ... ADD COLUMN`` on SQLite is a schema edit only (no row is
# rewritten), and the table holds no segment row in the field yet, so nothing is rebuilt or re-extracted (the import hold).
_CORPUS_SEGMENT_GENERATION_COLUMN: dict[str, str] = {
    "generation": "ALTER TABLE corpus_segments ADD COLUMN generation INTEGER",
}


def ensure_corpus_segment_generation_column(engine: Engine) -> list[str]:
    """Self-heal ``corpus_segments.generation`` (idempotent, additive)."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='corpus_segments'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(corpus_segments)")).fetchall()}
        for name, ddl in _CORPUS_SEGMENT_GENERATION_COLUMN.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added corpus_segments column(s): {', '.join(added)}")
    return added


# Q4a: the discovery funnel's resolution-table provenance. Additive, NO backfill -- it populates
# forward as discovery resolves a domain (a pre-existing row stays NULL until re-resolved).
_EXTERNAL_SOURCE_DISCOVERY_COLUMNS: dict[str, str] = {
    "discovered_via": "ALTER TABLE external_sources ADD COLUMN discovered_via VARCHAR(60)",
}


def ensure_external_source_discovery_columns(engine: Engine) -> list[str]:
    """Self-heal the ``external_sources.discovered_via`` provenance column (idempotent, additive)."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='external_sources'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(external_sources)")).fetchall()}
        for name, ddl in _EXTERNAL_SOURCE_DISCOVERY_COLUMNS.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added external_sources discovery column(s): {', '.join(added)}")
    return added


# Law versioned-text columns (the versioned-sources ruling): the materialised latest + per-revision
# full text so the current law shows without replaying diffs and any past version reconstructs.
# Additive, no backfill (populates forward as the tracker stores full text).
_LAW_DOCUMENT_TEXT_COLUMNS: dict[str, str] = {
    "latest_text": "ALTER TABLE law_documents ADD COLUMN latest_text BLOB",
    "latest_text_revid": "ALTER TABLE law_documents ADD COLUMN latest_text_revid INTEGER",
}
_LAW_REVISION_TEXT_COLUMNS: dict[str, str] = {
    "full_text": "ALTER TABLE law_revisions ADD COLUMN full_text BLOB",
}


def ensure_law_text_columns(engine: Engine) -> list[str]:
    """Self-heal the law versioned-text columns (law_documents.latest_text/_revid,
    law_revisions.full_text) — idempotent, additive. Literal-string SQL (no f-string) so bandit
    B608 stays clean; table names are fixed constants either way."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        if conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='law_documents'")
        ).fetchone():
            existing = {r[1] for r in conn.execute(text("PRAGMA table_info(law_documents)")).fetchall()}
            for name, ddl in _LAW_DOCUMENT_TEXT_COLUMNS.items():
                if name in existing:
                    continue
                conn.execute(text(ddl))
                added.append(f"law_documents.{name}")
        if conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='law_revisions'")
        ).fetchone():
            existing = {r[1] for r in conn.execute(text("PRAGMA table_info(law_revisions)")).fetchall()}
            for name, ddl in _LAW_REVISION_TEXT_COLUMNS.items():
                if name in existing:
                    continue
                conn.execute(text(ddl))
                added.append(f"law_revisions.{name}")
    if added:
        _LOG.info(f"added law versioned-text column(s): {', '.join(added)}")
    return added


# S4b (the Cambodia fix, law-vertical brief 2026-07-17): law_documents.language/.country
# thread the catalog's OWN asserted per-document language/country to the corpus Article
# (src/law/corpus.py). Additive, no backfill: a pre-existing document heals forward the
# next time register_documents re-reads the catalog (which also heals the ALREADY-
# INGESTED Article in the same pass), never guessed retroactively.
_LAW_DOCUMENT_LANGUAGE_COLUMNS: dict[str, str] = {
    "language": "ALTER TABLE law_documents ADD COLUMN language VARCHAR(8)",
    "country": "ALTER TABLE law_documents ADD COLUMN country VARCHAR(8)",
}


def ensure_law_document_language_columns(engine: Engine) -> list[str]:
    """Self-heal ``law_documents.language`` / ``.country`` (idempotent, additive)."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        if conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='law_documents'")
        ).fetchone():
            existing = {r[1] for r in conn.execute(text("PRAGMA table_info(law_documents)")).fetchall()}
            for name, ddl in _LAW_DOCUMENT_LANGUAGE_COLUMNS.items():
                if name in existing:
                    continue
                conn.execute(text(ddl))
                added.append(f"law_documents.{name}")
    if added:
        _LOG.info(f"added law_documents language column(s): {', '.join(added)}")
    return added


# The law L0 columns (Q917, brief S04-10 S1): the adapter's dates and the diff's anchor.
# Additive, no backfill. A NULL `diff_basis` on a pre-existing revision is the honest
# record of "recorded before the basis was tracked" -- see the models.py note on why that
# is NOT a synonym for "baseline", and why re-deriving it is impossible for a row whose
# previous revision carries no stored full_text.
_LAW_DOCUMENT_DATE_COLUMNS: dict[str, str] = {
    "enacted_on": "ALTER TABLE law_documents ADD COLUMN enacted_on VARCHAR(32)",
}
_LAW_REVISION_BASIS_COLUMNS: dict[str, str] = {
    "valid_on": "ALTER TABLE law_revisions ADD COLUMN valid_on VARCHAR(32)",
    "diff_basis": "ALTER TABLE law_revisions ADD COLUMN diff_basis VARCHAR(16)",
    "diff_base_revision_id": "ALTER TABLE law_revisions ADD COLUMN diff_base_revision_id INTEGER",
}


def ensure_law_l0_columns(engine: Engine) -> list[str]:
    """Self-heal ``law_documents.enacted_on`` and the ``law_revisions`` basis/date columns.

    Idempotent and additive, the established pattern. Literal-string SQL (no f-string) so
    bandit B608 stays clean; the table names are fixed constants either way.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        if conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='law_documents'")
        ).fetchone():
            existing = {
                r[1] for r in conn.execute(text("PRAGMA table_info(law_documents)")).fetchall()
            }
            for name, ddl in _LAW_DOCUMENT_DATE_COLUMNS.items():
                if name in existing:
                    continue
                conn.execute(text(ddl))
                added.append(f"law_documents.{name}")
        if conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='law_revisions'")
        ).fetchone():
            existing = {
                r[1] for r in conn.execute(text("PRAGMA table_info(law_revisions)")).fetchall()
            }
            for name, ddl in _LAW_REVISION_BASIS_COLUMNS.items():
                if name in existing:
                    continue
                conn.execute(text(ddl))
                added.append(f"law_revisions.{name}")
    if added:
        _LOG.info(f"added law L0 column(s): {', '.join(added)}")
    return added


# The law METADATA MODEL's corpus-side seam (brief S04-10 S2): the two stable links into
# `law.db` and Q905's dating label. A SEPARATE function from the L0 one above rather than
# three more entries in its dicts, because that function's name says which ruling it heals
# and a function that heals two slices tells a later reader neither.
_LAW_DOCUMENT_MODEL_COLUMNS: dict[str, str] = {
    "lane_key": "ALTER TABLE law_documents ADD COLUMN lane_key VARCHAR(36)",
}
_LAW_REVISION_MODEL_COLUMNS: dict[str, str] = {
    "lane_key": "ALTER TABLE law_revisions ADD COLUMN lane_key VARCHAR(36)",
    "valid_on_dating": "ALTER TABLE law_revisions ADD COLUMN valid_on_dating VARCHAR(16)",
}


def _add_missing_columns(conn, table: str, ddl_by_name: dict[str, str]) -> list[str]:
    """Add whichever of ``ddl_by_name`` the table lacks. Returns what it added.

    The table-existence check comes first because a store can legitimately predate a
    whole feature -- `PRAGMA table_info` on a missing table returns no rows rather than
    raising, so without it every column would read as missing and every ALTER would fail.
    """
    if not conn.execute(
        text("SELECT name FROM sqlite_master WHERE type='table' AND name=:t"), {"t": table}
    ).fetchone():
        return []
    existing = {r[1] for r in conn.execute(text(f"PRAGMA table_info({table})")).fetchall()}  # noqa: S608
    added: list[str] = []
    for name, ddl in ddl_by_name.items():
        if name in existing:
            continue
        conn.execute(text(ddl))
        added.append(f"{table}.{name}")
    return added


def ensure_law_model_columns(engine: Engine) -> list[str]:
    """Self-heal the law model's corpus-side columns. Idempotent, additive, no backfill.

    NO BACKFILL is the honest choice for both kinds of column here. A pre-existing
    document has no minted `lane_key`, and inventing one would create a link to a
    `law.db` row that does not exist -- the tracker mints it on the next pass, and until
    then the reader reports the metadata as absent, which is true. A pre-existing
    revision has no recorded `valid_on_dating`, and guessing "observed" for it would
    label a date nobody looked at.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        added += _add_missing_columns(conn, "law_documents", _LAW_DOCUMENT_MODEL_COLUMNS)
        added += _add_missing_columns(conn, "law_revisions", _LAW_REVISION_MODEL_COLUMNS)
    if added:
        _LOG.info(f"added law model column(s): {', '.join(added)}")
    return added


def ensure_law_source_type(engine: Engine) -> int:
    """Q919's vocabulary migration, for stores seeded before it: ``legal`` -> ``law``.

    RETURNS THE ROW COUNT, not a column list, because nothing is being added: this moves
    rows that already exist onto the token Q919 ruled.

    IT IS KEYED ON THE PROVENANCE TAG, NOT ON A DOMAIN LIST. The obvious implementation
    reads the law catalogue and updates the 263 domains in it, which would (a) put a
    277-row YAML load on the boot path of every install and (b) silently MISS a row whose
    catalogue entry was later removed or renamed, leaving it on the old token forever.
    The ``via:legal`` tag is what ``seed_sources`` stamps on exactly the rows this
    catalogue seeded, so it answers the question being asked -- "did this row come from
    the law catalogue?" -- rather than approximating it.

    ``ip`` ROWS ARE DELIBERATELY UNTOUCHED: an intellectual-property office is a registry,
    not a law authority, and Q919 names the latter. ``case_law`` likewise, for a stronger
    reason -- Q902's (e) was not chosen, so moving those rows in would quietly admit a
    document class this cycle declined.

    Idempotent: a second run matches nothing, because the rows it would match no longer
    carry the old token.
    """
    if engine.url.get_backend_name() != "sqlite":
        return 0
    with engine.begin() as conn:
        if not conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='sources'")
        ).fetchone():
            return 0
        result = conn.execute(
            text(
                "UPDATE sources SET source_type = 'law'"
                " WHERE source_type IN ('legal', 'gazette')"
                "   AND tags IS NOT NULL AND tags LIKE '%via:legal%'"
            )
        )
        moved = int(result.rowcount or 0)
    if moved:
        _LOG.info("moved %d law-catalogue source(s) onto source_type='law' (Q919)", moved)
    return moved


def ensure_keyword_mention_source_column(engine: Engine) -> list[str]:
    """Self-heal the denormalised ``keyword_mentions.source_id`` column + its index.

    Additive, NO backfill: a re-index fills it forward (index_article sets it from the
    article's source) -- deliberately NOT a multi-million-row boot UPDATE join. So
    per-source analytics (flood/bury) grow as the corpus is re-indexed. Idempotent.

    ALSO SELF-HEALS language since 2026-09-17 (Q414 = a): the same shape, the same
    reason, the same forward-fill. The live store is never ``alembic upgrade``d, so
    without this an existing corpus would meet "no such column: language" on the first
    query that reads it -- which is exactly what the migration-drift ratchet caught.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='keyword_mentions'")
        ).fetchone()
        if not has_table:
            return []
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(keyword_mentions)")).fetchall()}
        if "source_id" not in cols:
            conn.execute(text("ALTER TABLE keyword_mentions ADD COLUMN source_id INTEGER"))
            added.append("source_id")
        # Q414 = a (2026-09-17, gate row M): the article's language, denormalised per
        # mention. Added HERE rather than in a second `ensure_*` beside this one, because
        # both columns denormalise an article-level fact onto the same table for the same
        # measured reason (the SQLCipher codec trap), and two self-heals over one table
        # are two things to keep in step. Nullable, NO backfill: a pre-existing mention
        # reads NULL, which means "never measured here" and is a different fact from
        # "language unknown" -- the majority derivation skips NULLs rather than counting
        # them as votes, and the rows fill forward as the re-index reaches each article.
        #
        # NO INDEX. Unlike `source_id`, nothing GROUPs BY this column: it is read as a
        # per-row facet beside rows already found by keyword_id or observed_on, and an
        # index over a low-cardinality column on the corpus's largest table would cost
        # write throughput on every ingest to serve no query that exists.
        if "language" not in cols:
            conn.execute(text("ALTER TABLE keyword_mentions ADD COLUMN language VARCHAR(10)"))
            added.append("language")
        idx = {r[1] for r in conn.execute(text("PRAGMA index_list(keyword_mentions)")).fetchall()}
        # R825 (b): an index an open bulk-build window dropped is the background heal's, never this open path's.
        if "ix_keyword_mentions_source_id" not in idx and "ix_keyword_mentions_source_id" not in _owed_to_bulk_heal(conn):
            conn.execute(
                text("CREATE INDEX ix_keyword_mentions_source_id ON keyword_mentions(source_id)")
            )
            added.append("ix_keyword_mentions_source_id")
    if added:
        _LOG.info(f"added keyword_mentions denormalisation: {', '.join(added)}")
    return added


_SOURCE_COUNTER_COLUMNS: dict[str, str] = {
    # S6 (2026-07-14). Nullable, NO backfill: NULL = "never reconciled" -> the read falls
    # back to a live COUNT(*) (never wrong), and reconcile_source_counters() populates it
    # forward + stamps the freshness watermark. Same additive self-heal pattern as the
    # keyword-source / law-text columns; idempotent (PRAGMA-checked).
    "article_count": "ALTER TABLE sources ADD COLUMN article_count INTEGER",
    "counter_reconciled_at": "ALTER TABLE sources ADD COLUMN counter_reconciled_at DATETIME",
}


# Populate the per-source counter from the live article rows in one pass, stamping the
# freshness watermark, so there is NO NULL window after boot (a NULL counter would make the
# "articles" sort order on NULL while the row displays a live count — the skeptic's finding).
# Cheap: one correlated COUNT over the indexed articles.source_id per source (sources are few).
_SOURCE_COUNTER_BACKFILL = (
    "UPDATE sources SET "
    "article_count = COALESCE("
    "(SELECT COUNT(*) FROM articles WHERE articles.source_id = sources.id), 0), "
    "counter_reconciled_at = CURRENT_TIMESTAMP"
)


# Qualification lifecycle STAMP columns (0.3 CLOSE GATE ruling, 2026-07-19/20) for
# stores created before they existed. ``status`` gets a real DEFAULT so every existing
# row is immediately, honestly 'unqualified' (no NULL window, no silent admission); the
# backfill below then runs in TWO PASSES, in order:
#
#   1. RECORDED VERDICT WINS (P0 finding, 2026-09-11 field bundle): if this instance's
#      own ``source_qualification_attempts`` history already JUDGED the source, that
#      verdict is restored -- in EITHER direction -- rather than re-derived from articles.
#      Before this pass existed, a store whose ``status`` column was ever dropped and
#      re-added (demonstrated here to happen via a restore that predates the column, or
#      any path that recreates ``sources`` without it) reset EVERY row to 'unqualified'
#      and then rebuilt the verdict from ``articles`` ALONE, silently discarding a real
#      disqualification (laundering a known-bad source back into the trial queue) or a
#      real qualification of a source this store simply has zero local articles for (e.g.
#      a wire service whose corpus was pruned/never re-collected after the verdict was
#      reached) -- starving it out of collection with no re-trial needed to explain it.
#      See ``_source_qualification_history_restore_sql`` for the exact query.
#   2. THE HAS-ARTICLES HEURISTIC (original rule, unchanged in meaning): only for a
#      source pass 1 did NOT touch -- i.e. one with NO judging attempt on record at all
#      -- "the first collect pass over the catalog IS its qualification pass" (maintainer
#      ruling): a source this store already scraped has already, de facto, passed its
#      trial. A source with zero articles ever collected AND no judging attempt stays
#      'unqualified' and enters the qualification job's normal candidate queue.
#
# Same additive self-heal pattern as ensure_source_counter_columns; idempotent
# (PRAGMA-checked).
_SOURCE_QUALIFICATION_COLUMNS: dict[str, str] = {
    "status": "ALTER TABLE sources ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'unqualified'",
    "qualified_at": "ALTER TABLE sources ADD COLUMN qualified_at DATETIME",
    "qualification_criteria_version": "ALTER TABLE sources ADD COLUMN qualification_criteria_version VARCHAR(40)",
}


def _source_qualification_history_restore_sql() -> str:
    """Pass 1 of the backfill: restore ``status`` (+ the stamp columns) from the newest
    JUDGING attempt already on record for a source, before the has-articles guess ever
    runs. "Newest judging attempt" is defined EXACTLY as
    ``src.catalog.qualification_integrity._newest_judging`` defines it -- ordered
    ``(attempted_at DESC, id DESC)`` among ``verdict IN ('qualified', 'disqualified')``
    rows only (``JUDGING_VERDICTS``; the inner correlated subquery reproduces that same
    order/tie-break per source) -- reused here as raw SQL rather than re-derived, because
    this self-heal runs against a bare ``Engine`` with no ORM ``Session`` to call the ORM
    helper through. ``no_evidence`` / ``inherited`` / ``curated`` attempts are NOT
    judgements and are excluded exactly as ``qualification_integrity_report`` excludes
    them -- a source with only those falls through untouched to pass 2.

    The stamp mirrors ``evaluate_and_stamp``'s own rule exactly: a restored
    'disqualified' verdict carries NO ``qualified_at``/``qualification_criteria_version``
    (a stale 'qualified' stamp must never survive a later failure -- the same reason
    ``evaluate_and_stamp`` clears them); a restored 'qualified' verdict carries the
    ATTEMPT's own ``attempted_at``/``criteria_version``, never ``CURRENT_TIMESTAMP`` --
    restoring a July verdict must not date it today, which would make a stale stamp read
    as freshly re-checked and defeat the re-verification clock.

    Only ever touches a row still 'unqualified' (the column's fresh DEFAULT) AND named by
    the ``newest_judging`` CTE, so this can only ever RESTORE a verdict onto a
    freshly-defaulted row -- never overwrite a real verdict written since (same safety
    property as the has-articles pass: both are gated to run only once, immediately after
    ``status`` was just added). No interpolation: the verdict strings are SQL literals
    written directly in this constant query text, not built from a variable, so the
    blocking bandit B608 gate has nothing to flag.
    """
    return (
        "WITH newest_judging AS ("
        "  SELECT a.source_id AS source_id, a.verdict AS verdict, "
        "         a.attempted_at AS attempted_at, a.criteria_version AS criteria_version "
        "  FROM source_qualification_attempts a "
        "  WHERE a.verdict IN ('qualified', 'disqualified') "
        "    AND a.id = ("
        "      SELECT a2.id FROM source_qualification_attempts a2 "
        "      WHERE a2.source_id = a.source_id "
        "        AND a2.verdict IN ('qualified', 'disqualified') "
        "      ORDER BY a2.attempted_at DESC, a2.id DESC LIMIT 1"
        "    )"
        ") "
        "UPDATE sources SET "
        "status = (SELECT verdict FROM newest_judging WHERE source_id = sources.id), "
        "qualified_at = (SELECT CASE WHEN verdict = 'qualified' THEN attempted_at ELSE NULL END "
        "FROM newest_judging WHERE source_id = sources.id), "
        "qualification_criteria_version = (SELECT CASE WHEN verdict = 'qualified' "
        "THEN criteria_version ELSE NULL END FROM newest_judging WHERE source_id = sources.id) "
        "WHERE status = 'unqualified' "
        "AND id IN (SELECT source_id FROM newest_judging)"
    )


def _source_qualification_backfill_sql() -> str:
    # Pass 2 (the original rule): promote to 'qualified' only sources with >=1
    # already-collected article; the rest keep the column DEFAULT ('unqualified'). Runs
    # AFTER the history-restore pass, so it only ever sees rows pass 1 did NOT already
    # settle (status is still 'unqualified' there iff there was no judging attempt to
    # restore) -- "only where no judging attempt exists does the has-articles heuristic
    # apply" (2026-09-11 fix). Never touches a row the self-heal did not just create
    # (WHERE status = 'unqualified' AND ... -- a fresh column is always 'unqualified'
    # until this runs once, so this is safe to run only right after ADD).
    # criteria_version rides as a BOUND parameter (:criteria_version) -- the constant
    # SQL carries no interpolation, so the blocking bandit B608 gate has nothing to flag.
    return (
        "UPDATE sources SET "
        "status = 'qualified', "
        "qualified_at = CURRENT_TIMESTAMP, "
        "qualification_criteria_version = :criteria_version "
        "WHERE status = 'unqualified' "
        "AND (SELECT COUNT(*) FROM articles WHERE articles.source_id = sources.id) > 0"
    )


def ensure_source_qualification_columns(engine: Engine) -> list[str]:
    """Self-heal ``sources.status`` / ``.qualified_at`` / ``.qualification_criteria_version``
    (the admission-gate STAMP) on a store created before they existed, then BACKFILL in
    order of precedence: (1) a source this instance already JUDGED (a row in
    ``source_qualification_attempts`` with a ``qualified``/``disqualified`` verdict) has
    that verdict RESTORED, in either direction -- see
    ``_source_qualification_history_restore_sql`` for why this must run first: without it,
    a store whose ``status`` column is ever dropped and recreated silently re-derives every
    verdict from ``articles`` alone and discards real history (demonstrated in
    tests/test_source_qualification.py). (2) only a source with NO judging attempt on
    record falls to the has-articles guess: an already-collected article stamps it
    'qualified' (its first collect pass already served as its qualification pass, per the
    original maintainer ruling); everything else stays 'unqualified' (the column default)
    and is picked up by the background qualification job. Additive, idempotent; both
    passes run ONLY when ``status`` was just added (a fresh DB gets it from create_all's
    own default, so neither pass finds anything to do -- but running them unconditionally
    after a fresh add is still a no-op there).
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    from src.catalog.qualification import CRITERIA_VERSION

    added: list[str] = []
    with engine.begin() as conn:
        if not conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='sources'")
        ).fetchone():
            return []
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(sources)")).fetchall()}
        for name, ddl in _SOURCE_QUALIFICATION_COLUMNS.items():
            if name in cols:
                continue
            conn.execute(text(ddl))
            added.append(f"sources.{name}")
        if "sources.status" in added:
            # Pass 1: a recorded verdict wins. Guarded on the attempts table actually
            # existing -- a hand-built legacy store (or one whose self-heal chain has not
            # yet reached the point create_all would have added this table) simply has no
            # history to restore, and every source falls straight through to pass 2.
            has_attempts = conn.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name='source_qualification_attempts'"
                )
            ).fetchone()
            if has_attempts:
                conn.execute(text(_source_qualification_history_restore_sql()))
            # Pass 2: the has-articles heuristic, for whatever pass 1 left 'unqualified'.
            conn.execute(
                text(_source_qualification_backfill_sql()),
                {"criteria_version": CRITERIA_VERSION},
            )
    if added:
        _LOG.info(f"added source qualification column(s): {', '.join(added)}")
    return added


# Crawl-supplement rotation marker (§8 crawl-by-default, 2026-07-24 throughput
# brief C3). Additive, NULLABLE, no backfill: an existing source simply reads
# as "never crawled by the supplement" (NULL sorts first in the rotation --
# the standing self-heal pattern, e.g. ensure_article_ip_columns).
_SOURCE_LAST_CRAWLED_COLUMN: dict[str, str] = {
    "last_crawled_at": "ALTER TABLE sources ADD COLUMN last_crawled_at DATETIME",
}


def ensure_source_last_crawled_column(engine: Engine) -> list[str]:
    """Self-heal ``sources.last_crawled_at`` AND its covering index on a store created
    before either existed. The migration (4fc4be4dffef) creates the column and the
    index together; this self-heal must mirror that pairing exactly -- a store that
    got only the column (every real install, since the live store is never
    ``alembic upgrade``d) was left with a bare ``SCAN sources`` on the
    least-recently-crawled ORDER BY the §8 crawl-by-default rung depends on across a
    76k+-row ``sources`` table (2026-07-26 field diagnostics, 3 of 7 instances). The
    index is created INSIDE this function's own transaction, after the column-add
    loop, rather than via the ``HOT_INDEXES`` registry above -- that registry runs in
    ONE transaction at boot BEFORE this function does (session.py), so registering it
    there would try ``CREATE INDEX ... (last_crawled_at)`` before the column exists on
    any pre-2026-07-24 store."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        if not conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='sources'")
        ).fetchone():
            return []
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(sources)")).fetchall()}
        for name, ddl in _SOURCE_LAST_CRAWLED_COLUMN.items():
            if name in cols:
                continue
            conn.execute(text(ddl))
            added.append(f"sources.{name}")
        # Idempotent (IF NOT EXISTS) and unconditional so a store that already has the
        # column from a partial/earlier self-heal run (added is empty) still gets the
        # index repaired on this boot.
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_source_last_crawled "
                "ON sources (last_crawled_at)"
            )
        )
    if added:
        _LOG.info(f"added source last-crawled column(s): {', '.join(added)}")
    return added


def ensure_source_counter_columns(engine: Engine) -> list[str]:
    """Self-heal ``sources.article_count`` + ``sources.counter_reconciled_at`` (S6) on a store
    created before they existed, then BACKFILL from the live articles so there is no NULL window
    (a NULL counter would make the 'articles' sort disagree with the displayed live-fallback
    count). Additive, idempotent; the backfill runs ONLY when the count column was just added."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        if not conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='sources'")
        ).fetchone():
            return []
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(sources)")).fetchall()}
        for name, ddl in _SOURCE_COUNTER_COLUMNS.items():
            if name in cols:
                continue
            conn.execute(text(ddl))
            added.append(f"sources.{name}")
        if "sources.article_count" in added:  # just created -> make it true at once
            conn.execute(text(_SOURCE_COUNTER_BACKFILL))
    if added:
        _LOG.info(f"added source counter column(s): {', '.join(added)}")
    return added


# Denormalised corpus-wide keyword counters (perf workstream 2026-06-18) for stores
# created before these columns existed. create_all builds them on a fresh DB but never
# ALTERs an existing table, and not every install runs alembic — so an existing corpus
# self-heals the columns here, then is POPULATED once from the live mentions (the
# columns are wrong-zero the instant they exist; the one-time backfill makes them true,
# and index_article keeps them true thereafter). Same self-heal pattern as the feed /
# analysis columns; idempotent (PRAGMA-checked).
_KEYWORD_COUNTER_COLUMNS: dict[str, str] = {
    "mention_count": "ALTER TABLE keywords ADD COLUMN mention_count INTEGER NOT NULL DEFAULT 0",
    "article_count": "ALTER TABLE keywords ADD COLUMN article_count INTEGER NOT NULL DEFAULT 0",
    # Freshness watermark for the counter honesty envelope (Slice 2). Nullable, no
    # default: a freshly self-healed column is NULL = "never reconciled" = honestly
    # `estimated` until the background reconcile stamps it. Adding it does NOT make
    # the counters wrong (they stay backfilled below), so it never forces a re-backfill.
    "last_reconciled_at": "ALTER TABLE keywords ADD COLUMN last_reconciled_at DATETIME",
}

# Populate both counters from the live mentions in one pass. Correlated subqueries
# (portable across every SQLite version) over the covering index ix_mention_covering,
# so each is an index-only scan; runs ONCE, only when a column was just added.
_KEYWORD_COUNTER_BACKFILL = (
    "UPDATE keywords SET "
    "mention_count = COALESCE("
    "(SELECT SUM(count) FROM keyword_mentions WHERE keyword_id = keywords.id), 0), "
    "article_count = COALESCE("
    "(SELECT COUNT(DISTINCT article_id) FROM keyword_mentions WHERE keyword_id = keywords.id), 0)"
)


def ensure_keyword_counter_columns(engine: Engine) -> list[str]:
    """Self-heal ``keywords.mention_count`` / ``article_count`` + their index, then
    backfill from the live mentions when freshly added (idempotent).

    Returns the column names added (empty when already present / fresh DB / non-sqlite /
    no keywords table). When ANY column is added the counters are wrong-zero, so a
    one-time backfill recomputes the true ``SUM(count)`` / ``COUNT(DISTINCT article_id)``
    — after which :func:`src.analytics.store.index_article` maintains them incrementally.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='keywords'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(keywords)")).fetchall()}
        for name, ddl in _KEYWORD_COUNTER_COLUMNS.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
        # The ordered top-N scan index (depends on the column existing, so it is
        # created here rather than in HOT_INDEXES). F7: now COMPOSITE with
        # `last_reconciled_at`, so `counter_envelope`'s `min(last_reconciled_at) WHERE
        # mention_count > 0` is covering instead of reading 1.1 M rows for the timestamp.
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_keyword_counter_freshness "
                "ON keywords (mention_count, last_reconciled_at)"
            )
        )
        # The single-column predecessor is redundant once the composite exists (measured:
        # the composite is COVERING for every query it served, mention_count leading).
        # Dropped HERE as well as in the migration because a store that reaches this path
        # may never run alembic -- the recorded create_all-vs-migration split.
        conn.execute(text("DROP INDEX IF EXISTS idx_keyword_mention_count"))
    # Only a freshly-added VALUE column is wrong-zero and needs the (potentially
    # expensive) one-pass backfill. Adding the nullable `last_reconciled_at` watermark
    # alone must NOT trigger a full recompute of already-correct counters (it would pay
    # the whole GROUP BY at boot just to add a freshness column).
    if added and ({"mention_count", "article_count"} & set(added)):
        t0 = time.perf_counter()
        with engine.begin() as conn:
            conn.execute(text(_KEYWORD_COUNTER_BACKFILL))
        _LOG.info(
            "added keywords counter column(s) %s and backfilled from live mentions in %d ms",
            ", ".join(added),
            round((time.perf_counter() - t0) * 1000),
        )
    return added


# Keyword extractor provenance (migration c3d4e5f6a7b8) for stores whose `keywords`
# table predates the column (a 0.0.8 / early-0.09 store). The keyword_mentions table
# from the same migration needs no heal — create_all materialises a MISSING table in
# full — but `keywords` already existed, so the column must be ALTERed in. Same
# self-heal pattern as the counter columns; idempotent (PRAGMA-checked). No backfill:
# NULL extractor is the honest "provenance unrecorded" state for pre-existing rows.
_KEYWORD_EXTRACTOR_COLUMNS: dict[str, str] = {
    "extractor": "ALTER TABLE keywords ADD COLUMN extractor VARCHAR(40)",
}


def ensure_keyword_extractor_column(engine: Engine) -> list[str]:
    """Self-heal ``keywords.extractor`` (idempotent, additive; migration c3d4e5f6a7b8).

    The live DB is never auto-upgraded by alembic (only staged copies are), so a store
    created before this column existed would hit "no such column: keywords.extractor"
    on any Keyword ORM query. No-op on a fresh DB / non-sqlite / missing table.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='keywords'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(keywords)")).fetchall()}
        for name, ddl in _KEYWORD_EXTRACTOR_COLUMNS.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added keywords column(s): {', '.join(added)}")
    return added


# Wiki living-source columns (migrations b6c7d8e9f0a1 + c9d8e7f6a5b4) for stores whose
# wiki tables predate them. latest_text / full_text are CompressedText in the model =
# BLOB at the SQL layer (the migrations used LargeBinary). Neither migration created an
# index on these columns, so columns are the whole heal. All nullable, NO backfill:
# an old page row simply has no stored latest/full text yet (honest NULL — the tracker
# populates them forward), no missing-verdict and no fetched categories.
_WIKI_PAGE_COLUMNS: dict[str, str] = {
    "latest_text": "ALTER TABLE wiki_pages ADD COLUMN latest_text BLOB",
    "latest_text_revid": "ALTER TABLE wiki_pages ADD COLUMN latest_text_revid INTEGER",
    "missing": "ALTER TABLE wiki_pages ADD COLUMN missing BOOLEAN",
    "wiki_categories": "ALTER TABLE wiki_pages ADD COLUMN wiki_categories TEXT",
}
_WIKI_REVISION_COLUMNS: dict[str, str] = {
    "full_text": "ALTER TABLE wiki_revisions ADD COLUMN full_text BLOB",
}


def ensure_wiki_text_columns(engine: Engine) -> list[str]:
    """Self-heal the wiki living-source columns (idempotent, additive).

    Covers migrations b6c7d8e9f0a1 (``wiki_pages.latest_text`` /
    ``latest_text_revid``, ``wiki_revisions.full_text``) and c9d8e7f6a5b4
    (``wiki_pages.missing`` / ``wiki_categories``) for stores created before those
    columns existed — the live DB never auto-runs alembic, so without this any
    WikiPage/WikiRevision ORM query on an old store raises "no such column".
    No-op on a fresh DB / non-sqlite / missing tables.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        for table, columns in (
            ("wiki_pages", _WIKI_PAGE_COLUMNS),
            ("wiki_revisions", _WIKI_REVISION_COLUMNS),
        ):
            has_table = conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name=:t"),
                {"t": table},
            ).fetchone()
            if not has_table:
                continue
            existing = {
                r[1] for r in conn.execute(text(f"PRAGMA table_info({table})")).fetchall()
            }
            for name, ddl in columns.items():
                if name in existing:
                    continue
                conn.execute(text(ddl))
                added.append(f"{table}.{name}")
    if added:
        _LOG.info(f"added wiki column(s): {', '.join(added)}")
    return added


# Super-ring member marker (migration f4a5b6c7d8e9) for stores whose
# keyword_supergroup_members table predates it. Nullable, no index in the migration,
# NO backfill: NULL ring_id = a plain family member (the pre-existing meaning).
_SUPERGROUP_MEMBER_COLUMNS: dict[str, str] = {
    "ring_id": "ALTER TABLE keyword_supergroup_members ADD COLUMN ring_id VARCHAR(64)",
}


def ensure_supergroup_ring_column(engine: Engine) -> list[str]:
    """Self-heal ``keyword_supergroup_members.ring_id`` (idempotent, additive;
    migration f4a5b6c7d8e9). Same live-DB-never-migrated reason as the others.
    No-op on a fresh DB / non-sqlite / missing table.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name='keyword_supergroup_members'"
            )
        ).fetchone()
        if not has_table:
            return []
        existing = {
            r[1]
            for r in conn.execute(
                text("PRAGMA table_info(keyword_supergroup_members)")
            ).fetchall()
        }
        for name, ddl in _SUPERGROUP_MEMBER_COLUMNS.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added keyword_supergroup_members column(s): {', '.join(added)}")
    return added


# THE VERSION ANCHOR on `articles` (Wikipedia-as-a-living-source, S4). Additive +
# NULLABLE with NO backfill, on the quarantine / detected_language pattern: an article
# stored before this column existed reads NULL, which means "came from no versioned
# source, or predates the column" and is deliberately NOT "revision unknown". A re-sync
# of a watched page or a re-ingest from a dump fills it forward; nothing guesses it,
# because a revision that was not recorded cannot be recovered from the text.
_ARTICLE_SOURCE_REVISION_COLUMN: dict[str, str] = {
    "source_revision": "ALTER TABLE articles ADD COLUMN source_revision VARCHAR(64)",
}


def ensure_article_source_revision_column(engine: Engine) -> list[str]:
    """Self-heal ``articles.source_revision`` (idempotent, additive, no backfill).

    Not every install runs alembic, and ``create_all`` never ALTERs an existing
    table, so a store predating this column would raise "no such column" on the
    first wiki sync without this. No-op on a fresh DB / non-sqlite / missing table.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='articles'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(articles)")).fetchall()}
        for name, ddl in _ARTICLE_SOURCE_REVISION_COLUMN.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added articles version-anchor column(s): {', '.join(added)}")
    return added


# THE NEWSLETTER List-Id on `articles` (ingest provenance for the publisher ladder).
# Additive + NULLABLE with NO backfill, on the source_revision pattern: a message
# imported before this column existed reads NULL, which means "carried no List-Id, or
# predates the column" and is deliberately NOT "no List-Id". Nothing can recover it --
# the header lives in a file the app does not keep -- so only a re-import of the user's
# own .eml fills it, and no reader may treat the NULL as a measured absence.
_ARTICLE_NEWSLETTER_LIST_ID_COLUMN: dict[str, str] = {
    "newsletter_list_id": "ALTER TABLE articles ADD COLUMN newsletter_list_id VARCHAR(255)",
}


def ensure_article_newsletter_list_id_column(engine: Engine) -> list[str]:
    """Self-heal ``articles.newsletter_list_id`` (idempotent, additive, no backfill).

    Not every install runs alembic and ``create_all`` never ALTERs an existing table,
    so a store predating this column would raise "no such column" on the first .eml
    import. No-op on a fresh DB / non-sqlite / missing table.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='articles'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(articles)")).fetchall()}
        for name, ddl in _ARTICLE_NEWSLETTER_LIST_ID_COLUMN.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added articles newsletter-provenance column(s): {', '.join(added)}")
    return added


# THE NEWSLETTER AUTO-ATTACH RECORD on `articles` (Q1151 = a). Additive + NULLABLE with NO
# backfill, on the same pattern. NULL means "nothing automated moved this article" -- which
# is exactly right for every row predating the column, because nothing automated had moved
# any of them. That is the one case in this family where the no-backfill NULL is not an
# ambiguity to disclose but the literally correct value.
_ARTICLE_NEWSLETTER_ATTACH_COLUMN: dict[str, str] = {
    "newsletter_attached_via": "ALTER TABLE articles ADD COLUMN newsletter_attached_via VARCHAR(120)",
}


def ensure_article_newsletter_attach_column(engine: Engine) -> list[str]:
    """Self-heal ``articles.newsletter_attached_via`` (idempotent, additive, no backfill).

    Not every install runs alembic and ``create_all`` never ALTERs an existing table, so a
    store predating this column would raise "no such column" on the first .eml import AND on
    the undo endpoint. No-op on a fresh DB / non-sqlite / missing table.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='articles'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(articles)")).fetchall()}
        for name, ddl in _ARTICLE_NEWSLETTER_ATTACH_COLUMN.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added articles newsletter-attach column(s): {', '.join(added)}")
    return added



# WHERE THE PAGE WAS FETCHED FROM, on `articles` (queue item 61). Additive + NULLABLE with NO backfill: a stored article
# keeps NULL, "not recorded", because the fetch that stored it is gone and its redirects were never kept. Only a new fetch
# writes it (src/ingest/pipeline.py, src/ingest/batch.py).
_ARTICLE_FETCHED_HOST_COLUMN: dict[str, str] = {
    "fetched_host": "ALTER TABLE articles ADD COLUMN fetched_host VARCHAR(255)",
}


def ensure_article_fetched_host_column(engine: Engine) -> list[str]:
    """Self-heal ``articles.fetched_host`` (idempotent, additive, no backfill; queue item 61).

    Not every install runs alembic and ``create_all`` never ALTERs an existing table, so a store predating the column would
    raise "no such column" on the first article stored after the upgrade. No-op on a fresh DB / non-sqlite / missing table.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='articles'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(articles)")).fetchall()}
        for name, ddl in _ARTICLE_FETCHED_HOST_COLUMN.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added articles fetched-host column(s): {', '.join(added)}")
    return added


# THE FEED ENTRY'S OWN DATE on `articles` (row 457, R847). Additive + NULLABLE with NO backfill: a stored article keeps NULL,
# "not recorded", because the feed entry that brought it is gone. Only a new feed item stored without a date of its own writes
# it (src/ingest/pipeline.py, src/ingest/batch.py). An ADD COLUMN only, so it costs the same on a 2M-article store as on an
# empty one: nothing is rewritten.
_ARTICLE_FEED_ENTRY_DATE_COLUMN: dict[str, str] = {
    "feed_entry_published_at": "ALTER TABLE articles ADD COLUMN feed_entry_published_at DATETIME",
}


def ensure_article_feed_entry_date_column(engine: Engine) -> list[str]:
    """Self-heal ``articles.feed_entry_published_at`` (idempotent, additive, no backfill; row 457).

    Not every install runs alembic and ``create_all`` never ALTERs an existing table, so a store predating the column would
    raise "no such column" on the first article stored after the upgrade. No-op on a fresh DB / non-sqlite / missing table.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='articles'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(articles)")).fetchall()}
        for name, ddl in _ARTICLE_FEED_ENTRY_DATE_COLUMN.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added articles feed-entry-date column(s): {', '.join(added)}")
    return added

# Additive + NULLABLE with NO backfill, on the source_revision pattern. NULL means "the
# catalogue baseline was never recorded for this row", which is every row predating the
# column -- and sync_catalogue_corrections ADOPTS the current catalogue for those and changes
# nothing, rather than guessing whether an untraceable value was an operator's edit.
_SOURCE_CATALOG_BASELINE_COLUMN: dict[str, str] = {
    "catalog_baseline": "ALTER TABLE sources ADD COLUMN catalog_baseline TEXT",
}


def ensure_source_catalog_baseline_column(engine: Engine) -> list[str]:
    """Self-heal ``sources.catalog_baseline`` (idempotent, additive, no backfill).

    Not every install runs alembic and ``create_all`` never ALTERs an existing table, so a
    store predating this column would raise "no such column" on the first BOOT -- the seed
    path reads it on every start. No-op on a fresh DB / non-sqlite / missing table.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='sources'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(sources)")).fetchall()}
        for name, ddl in _SOURCE_CATALOG_BASELINE_COLUMN.items():
            if name in existing:
                continue
            conn.execute(text(ddl))
            added.append(name)
    if added:
        _LOG.info(f"added sources catalogue-baseline column(s): {', '.join(added)}")
    return added


_QUALIFICATION_ATTEMPT_FAILING_COLUMN: dict[str, str] = {
    "failing_criteria": "ALTER TABLE source_qualification_attempts ADD COLUMN failing_criteria VARCHAR(400)",
}


def ensure_qualification_attempt_failing_column(engine: Engine) -> list[str]:
    """Self-heal ``source_qualification_attempts.failing_criteria`` (row 450; idempotent, additive, no backfill).

    NULL on every row written before it: those attempts kept no reasons, and none is guessed. No-op on a fresh DB /
    non-sqlite / missing table."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='source_qualification_attempts'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(source_qualification_attempts)")).fetchall()}
        if "failing_criteria" not in existing:
            conn.execute(text(_QUALIFICATION_ATTEMPT_FAILING_COLUMN["failing_criteria"]))
            added.append("failing_criteria")
    if added:
        _LOG.info(f"added source_qualification_attempts column(s): {', '.join(added)}")
    return added


def ensure_merged_rows_row_key_column(engine: Engine) -> list[str]:
    """Self-heal ``merged_rows.row_key`` and its partial index (idempotent, additive, no backfill).

    The natural key of a text-keyed row (places, Wikidata items) a restore added, read by the
    provenance lookup for those two tables because VACUUM may renumber their rowids (R71 b).
    NULL for every other table and for every row a restore added before this existed -- such a
    row's arrival is then honestly unresolved, never guessed. No-op on a fresh DB / non-sqlite /
    missing table."""
    if engine.url.get_backend_name() != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        has_table = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name='merged_rows'")
        ).fetchone()
        if not has_table:
            return []
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(merged_rows)")).fetchall()}
        if "row_key" not in existing:
            conn.execute(text("ALTER TABLE merged_rows ADD COLUMN row_key VARCHAR(64)"))
            added.append("row_key")
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_merged_rows_key ON merged_rows (table_name, row_key)"
            " WHERE row_key IS NOT NULL"
        ))
    if added:
        _LOG.info(f"added merged_rows column(s): {', '.join(added)}")
    return added


# The complete map of live-DB self-healed columns, table -> column names. This is the
# machine-readable contract the migration-drift guard test checks every add_column in
# migrations/versions/ against (tests/test_migration_self_heal_drift.py), so a future
# migration that adds a column WITHOUT a boot self-heal fails CI instead of breaking a
# 0.0.8/early-0.09 store at upgrade ("no such column"). Keep it in sync with the
# ensure_* functions above (it is built from their DDL dicts where one exists).
SELF_HEALED_COLUMNS: dict[str, frozenset[str]] = {
    "feed_fetch_state": frozenset(_FEED_BACKOFF_COLUMNS),
    "article_analyses": frozenset(_ARTICLE_ANALYSIS_COLUMNS),
    # top_keyword_* and keyword_indexed_at were self-healed but UNREGISTERED until
    # 2026-09-07: their migrations add columns from a loop over a module table, which the
    # drift guard's parser could not resolve, so they were silently exempt from it. The
    # parser now reads that form (tests/test_migration_self_heal_drift.py) and these are
    # declared -- the self-heals themselves were always wired, only the registry was blind.
    "articles": (
        frozenset(_ARTICLE_IDENTITY_COLUMNS)
        | frozenset(_ARTICLE_IP_COLUMNS)
        | frozenset(_ARTICLE_DETECTED_LANG_COLUMN)
        | frozenset(_ARTICLE_QUARANTINE_COLUMNS)
        | frozenset(_ARTICLE_TOP_KEYWORD_COLUMNS)
        | frozenset(_ARTICLE_KEYWORD_INDEXED_COLUMN)
        | frozenset(_ARTICLE_SOURCE_REVISION_COLUMN)
        | frozenset(_ARTICLE_NEWSLETTER_LIST_ID_COLUMN)
        | frozenset(_ARTICLE_NEWSLETTER_ATTACH_COLUMN)
        | frozenset(_ARTICLE_FETCHED_HOST_COLUMN)
        | frozenset(_ARTICLE_FEED_ENTRY_DATE_COLUMN)
    ),
    "merged_rows": frozenset({"row_key"}),
    "source_qualification_attempts": frozenset(_QUALIFICATION_ATTEMPT_FAILING_COLUMN),
    "keywords": frozenset(_KEYWORD_COUNTER_COLUMNS) | frozenset(_KEYWORD_EXTRACTOR_COLUMNS),
    # ensure_keyword_mention_source_column (inline DDL): source_id + its index, and
    # `language` (Q414 = a) in the same function -- see the note there on why one
    # self-heal serves both and why `language` gets no index.
    "keyword_mentions": frozenset({"source_id", "language"}),
    "wiki_pages": frozenset(_WIKI_PAGE_COLUMNS),
    "wiki_revisions": frozenset(_WIKI_REVISION_COLUMNS),
    "keyword_supergroup_members": frozenset(_SUPERGROUP_MEMBER_COLUMNS),
    "watches": frozenset(_WATCH_FILTERS_COLUMN),
    "corpus_segments": frozenset(_CORPUS_SEGMENT_GENERATION_COLUMN),
    "external_sources": frozenset(_EXTERNAL_SOURCE_DISCOVERY_COLUMNS),
    "law_documents": (
        frozenset(_LAW_DOCUMENT_TEXT_COLUMNS)
        | frozenset(_LAW_DOCUMENT_LANGUAGE_COLUMNS)
        | frozenset(_LAW_DOCUMENT_DATE_COLUMNS)
        | frozenset(_LAW_DOCUMENT_MODEL_COLUMNS)
    ),
    "law_revisions": frozenset(_LAW_REVISION_TEXT_COLUMNS)
    | frozenset(_LAW_REVISION_BASIS_COLUMNS)
    | frozenset(_LAW_REVISION_MODEL_COLUMNS),
    # ensure_source_qualification_columns (the admission-gate STAMP columns) +
    # ensure_source_last_crawled_column (§8 crawl-by-default rotation marker).
    # ensure_source_counter_columns joins them for the same reason as the articles note.
    "sources": (
        frozenset(_SOURCE_QUALIFICATION_COLUMNS)
        | frozenset(_SOURCE_LAST_CRAWLED_COLUMN)
        | frozenset(_SOURCE_COUNTER_COLUMNS)
        | frozenset(_SOURCE_CATALOG_BASELINE_COLUMN)
    ),
}


def optimize_at_boot(engine: Engine) -> dict:
    """Refresh the query planner's statistics, bounded (PRAGMA analysis_limit).

    `PRAGMA optimize` analyzes only tables whose stats are missing/stale, so
    repeat boots are near-free; the first boot on a large corpus pays a bounded
    scan (analysis_limit caps pages examined per index). Returns what was done
    with the real duration — never blocks startup (caller wraps best-effort).
    """
    if engine.url.get_backend_name() != "sqlite":
        return {"skipped": "non-sqlite backend"}
    t0 = time.perf_counter()
    with engine.begin() as conn:
        conn.execute(text("PRAGMA analysis_limit=1000"))
        had_stats = bool(
            conn.execute(
                text("SELECT name FROM sqlite_master WHERE name='sqlite_stat1'")
            ).fetchone()
        )
        if not had_stats:
            # First boot at this schema: seed the stat tables (bounded scan).
            conn.execute(text("ANALYZE"))
        conn.execute(text("PRAGMA optimize"))
    out = {"analyzed_fresh": not had_stats, "duration_ms": round((time.perf_counter() - t0) * 1000)}
    _LOG.info(f"planner statistics refreshed: {out}")
    return out


class StatementTimeout(RuntimeError):
    """A read exceeded its deadline and was aborted (loud, typed — the API
    maps this to HTTP 503 with the deadline stated, never a hung request)."""


class MemoryShort(StatementTimeout):
    """A read was stopped, or never started, because the machine was nearly out of memory.

    A SUBCLASS of :class:`StatementTimeout` on purpose: every caller already handles a
    deadline abort at any progress tick (the API's 503, a diagnostics member's "skipped",
    a probe's "timed out"), and this is the same abort for a different reason. Its message
    names the reason and the numbers, so it never reads as a slow query.

    WHY A TIME DEADLINE WAS NOT ENOUGH (crash bundle, 2026-09-26, a 3.9 GB machine): in
    its last half minute the app gained 13.5 million Python objects, about 575,000 a
    second, and its memory grew 39 MB a second on average and 64 at the steepest. Available
    memory went from 1,065 MB to 135 MB in 25 seconds, and the session ended there. A
    60-second deadline cannot stop that; a floor on available memory can.
    """


#: How stale an available-memory reading may be before a progress tick re-reads it. The
#: handler fires every 20,000 opcodes, which on a streaming read is hundreds of times a
#: second; re-reading on every tick would put a system call on the hot path of the very
#: query it is watching. A quarter second, at the steepest growth measured (64 MB/s), lets
#: a read go about 16 MB past the floor before it stops.
_AVAIL_READ_EVERY_S = 0.25
_AVAIL_CACHE: tuple[float, float | None] = (float("-inf"), None)


def _available_mb_now() -> float | None:
    """Available system memory in MB, measured; ``None`` when it cannot be read.

    ``None`` never stops anything: a machine that cannot report its memory gets no
    memory stop, never one fabricated from a missing reading (the memory guard's rule).
    """
    try:
        import psutil

        return float(psutil.virtual_memory().available) / (1024 * 1024)
    except Exception:  # noqa: BLE001 - a reading is best-effort
        return None


def _available_mb() -> float | None:
    """The available-memory reading, re-read at most every ``_AVAIL_READ_EVERY_S``.

    Shared across threads. Two threads racing past a stale entry both read and both store;
    each stores a whole tuple, so a reader never sees a time from one reading beside a
    value from another."""
    global _AVAIL_CACHE
    now = time.monotonic()
    at, value = _AVAIL_CACHE
    if now - at >= _AVAIL_READ_EVERY_S:
        value = _available_mb_now()
        _AVAIL_CACHE = (now, value)
    return value


def _read_memory_floor_mb() -> float | None:
    """The available-memory floor below which a deadlined read stops, or ``None`` when off.

    It is the MEMORY GUARD'S OWN floor (``OO_MEM_GUARD_AVAIL_MB``, default 256), read from
    the live guard, so the two never disagree about what "nearly out of memory" means: the
    guard pauses collection at that line, and a read stops at it. ``OO_READ_MEMORY_STOP=0``
    turns the read stop off without touching the guard.
    """
    if os.environ.get("OO_READ_MEMORY_STOP", "1").strip() == "0":
        return None
    try:
        from src.scheduler import memguard

        floor = float(memguard.memory_guard.avail_floor_mb)
    except Exception:  # noqa: BLE001 - no guard, no floor: never a fabricated one
        return None
    return floor if floor > 0 else None


def _memory_short_message(avail: float, floor: float, *, elapsed: float | None) -> str:
    where = (
        "did not start this read"
        if elapsed is None
        else f"stopped this read after {elapsed:.0f}s"
    )
    return (
        f"{where}: the machine was nearly out of memory ({avail:.0f} MB available, "
        f"at or below the {floor:.0f} MB floor the memory guard uses), and letting it "
        "run risked the whole app being killed"
    )


def raise_if_memory_short(*, started: float | None = None) -> None:
    """Stop a read the caller is driving from Python, when the machine is nearly out of memory.

    THE HOLE THIS CLOSES (keyword export crash, 2026-09-30). :func:`statement_deadline`
    watches memory only from inside SQLite's progress handler, and only while a deadline is
    armed -- ``OO_KEYWORD_EXPORT_TIMEOUT_S=0`` (the export's shipped default: "a cap may
    bound a REPORT, never the crunching") disabled the deadline and with it the stop, so a
    killed 6.9 GB instance showed ``memory_guard_engaged: false`` while growing 2 GB in the
    last three minutes of its life. A loop that does its own work between rows can call this
    every few tens of thousands of rows instead, with no deadline and no handler installed
    (installing one would REPLACE an enclosing block's handler, which is per connection).

    The floor and the ``OO_READ_MEMORY_STOP=0`` switch are the stop's own (see
    :func:`_read_memory_floor_mb`); an unreadable machine is never stopped (``None`` never
    fabricates a refusal). ``started`` is a ``time.monotonic()`` reading, for the message.
    """
    floor = _read_memory_floor_mb()
    if floor is None:
        return
    avail = _available_mb()
    if avail is None or avail > floor:
        return
    elapsed = None if started is None else max(0.0, time.monotonic() - started)
    _LOG.warning(
        "memory stop: stopped a read on thread %s (%.0f MB available, floor %.0f MB)",
        scrubbed_name(threading.current_thread().name), avail, floor,
    )
    raise MemoryShort(_memory_short_message(avail, floor, elapsed=elapsed))


def _deadline_seconds() -> float:
    """Heavy-read deadline in seconds (OO_STATEMENT_TIMEOUT_S; 0 disables)."""
    try:
        return float(os.environ.get("OO_STATEMENT_TIMEOUT_S", "60"))
    except ValueError:
        return 60.0


_DEADLINE_KEY = "_oo_statement_deadline_at"
#: The enclosing block's progress handler, kept beside its expiry so that a nested block can put it back when it exits.
#: The progress handler each ``statement_deadline`` block armed on a session, so a nested block's exit can re-arm its enclosing one. Kept
#: here and not in ``session.info`` (which the records guard reads as a log name): a weak map, so a session that goes takes its entry.
_CHECKS: weakref.WeakKeyDictionary[Any, Any] = weakref.WeakKeyDictionary()


def _checks_get(session):
    try:
        return _CHECKS.get(session)
    except TypeError:  # a stand-in session that cannot be weakly referenced has no enclosing block to restore
        return None


def _checks_set(session, check) -> None:
    try:
        if check is None:
            _CHECKS.pop(session, None)
        else:
            _CHECKS[session] = check
    except TypeError:
        pass


def deadline_left_s(session) -> float | None:
    """Seconds left on an enclosing :func:`statement_deadline` (negative once it has elapsed), or ``None`` when there is none.

    ``None`` is the honest answer for "no deadline", which is not "expired": a loop that reads it as expired would stop on every
    unbounded path."""
    try:
        at = session.info.get(_DEADLINE_KEY)
    except Exception:  # noqa: BLE001 - a stub session with no .info
        return None
    return None if at is None else at - time.monotonic()


class OtherConnectionWatch:
    """The deadline and memory stop of an enclosing :func:`statement_deadline`, for statements that run on OTHER
    connections than the session's, on any thread: a corpus segment's (R826 stage 4f, row 509's exact count over
    segments). :meth:`check` is a progress handler; once it has stopped a statement, ``stopped`` names why
    (``"timeout"`` or ``"memory"``) and :meth:`raise_if_stopped` raises the same typed error the session's own
    handler would."""

    def __init__(self, deadline_at: float, floor: float | None, cancel: threading.Event | None = None) -> None:
        self._at = deadline_at
        self._floor = floor
        self._cancel = cancel
        self.stopped: str | None = None
        self._avail: float | None = None

    def check(self) -> int:
        if self.stopped is not None:
            return 1
        if self._cancel is not None and self._cancel.is_set():
            self.stopped = "cancelled"  # the caller's own reason (a superseded count); raise_if_stopped leaves it to it
            return 1
        if time.monotonic() > self._at:
            self.stopped = "timeout"
            return 1
        if self._floor is not None:
            avail = _available_mb()
            if avail is not None and avail <= self._floor:
                self._avail = avail
                self.stopped = "memory"
                return 1
        return 0

    def raise_if_stopped(self) -> None:
        """The session's typed error for a deadline or memory stop; nothing for a cancel, which the caller reports."""
        if self.stopped == "cancelled":
            return
        if self.stopped == "memory" and self._floor is not None and self._avail is not None:
            raise MemoryShort(_memory_short_message(self._avail, self._floor, elapsed=None))
        if self.stopped is not None:
            raise StatementTimeout("a statement on a corpus segment exceeded the deadline and was aborted")


def other_connection_watch(session, cancel: threading.Event | None = None) -> OtherConnectionWatch | None:
    """An :class:`OtherConnectionWatch` for the session's enclosing :func:`statement_deadline` (and ``cancel``, set by the
    caller to stop the statements at once), or ``None`` when there is neither (then nothing is bounded here either, exactly
    as on the session)."""
    left = deadline_left_s(session)
    if left is None:
        if cancel is None:
            return None
        return OtherConnectionWatch(float("inf"), None, cancel)
    return OtherConnectionWatch(time.monotonic() + left, _read_memory_floor_mb(), cancel)


def deadline_expired(session) -> bool:
    """Has an enclosing :func:`statement_deadline` already elapsed?

    ``False`` when there is no deadline at all, which is the honest answer: a loop
    that reads "no deadline" as "expired" would stop on every unbounded path.

    This exists so a LOOP can stop on its own terms. The deadline's other signal is
    an exception, and the loops that need this all wrap each item in ``except
    Exception`` so one bad item cannot break the whole -- correct isolation that
    also eats the deadline, once per item, silently.
    """
    left = deadline_left_s(session)
    return left is not None and left <= 0


@contextmanager
def statement_deadline(session, seconds: float | None = None) -> Iterator[None]:
    """Abort the session's SQLite statements if they run past ``seconds``.

    Uses the driver progress handler (fires every N VM opcodes; returning
    nonzero interrupts the statement), so a runaway aggregation ends with a
    typed StatementTimeout instead of an unbounded hang. Read paths only —
    an aborted write would roll back, but none of the wrapped endpoints write.
    No-op for non-SQLite backends or when the deadline is 0/None.

    The same handler also watches MEMORY: a read that starts with available memory at or
    below the memory guard's floor is refused, and one that drives it there is stopped,
    both with a typed :class:`MemoryShort`. The stop rides the deadline, so a disabled
    deadline disables it too. It sees what grows while SQLite is producing rows, which is
    where a whole-table ``.all()`` grows; Python work after the last row is outside it.

    WHAT IT DOES NOT BOUND. The handler is asked once per 20,000 VM opcodes of ONE prepared
    statement: re-running one SQL text carries the counter from run to run, and distinct texts
    never add up. So it cannot stop (a) statements that each end under 20,000 opcodes, however
    many distinct ones run in a row (20,000 of them ran whole under a deadline of a millionth
    of a second, in 1.8 s), (b) a statement whose work is ONE opcode (a bare ``count(*)``, the
    aggregated ``dbstat``, an integrity-check page walk) or (c) Python between statements. A
    loop that must honour the deadline asks :func:`deadline_expired` between iterations, as
    ``keyword_write_cost._sample_rows`` does. The handler is also armed on THIS session's
    connection only: a block that opens its own (the app-state KV store, the keyword export's
    read snapshot) is not seen.

    HOW MUCH, measured 2026-10-27 by forcing every block the walks reached to a millionth of a
    second and timing how long it then stayed open (what is left is what the deadline cannot
    stop). The number of distinct texts in a block is bounded by the code and the schema
    (identical in 77 of 81 cases between a 60,000- and a 300,000-article store), and no block
    the walks reached is held open by (a): the largest is the diagnostics bundle's schema-drift
    member, 285 inspector queries over 63 tables and 182 indexes. On plain SQLite 3.45.1, warm,
    300,000 articles and 848,841 mentions (794 MiB), that member ran whole in 0.25 s and the 32
    database-touching bundle members each returned within 0.87 s, against up to 14.1 s as
    shipped. On SQLCipher 4.12.0, cold, 300,000 articles and 9,900,000 mentions (3,221 MiB): the
    same 285 in 0.45 s, every database-touching member within 0.92 s. The long stretches that
    remain are (b) and (c) and are listed, with their sizes and what the walks did not drive, in
    docs/ledger/lessons.d/2026-10-27-blocks-of-short-statements-timed-at-a-forced-deadline.md.
    """
    limit = _deadline_seconds() if seconds is None else seconds
    if not limit or limit <= 0:
        # Deadline disabled — don't even acquire the connection.
        yield
        return
    try:
        raw = session.connection().connection.dbapi_connection
    except Exception:
        # No raw DBAPI connection available (a unit-test stub, or a
        # non-standard session) — degrade to a no-op rather than crash; the
        # wrapped read still runs and surfaces its own error if any.
        yield
        return
    if not hasattr(raw, "set_progress_handler"):
        yield
        return
    floor = _read_memory_floor_mb()
    if floor is not None:
        avail_at_start = _available_mb()
        if avail_at_start is not None and avail_at_start <= floor:
            _LOG.warning(
                "memory stop: refused a read on thread %s (%.0f MB available, floor %.0f MB)",
                scrubbed_name(threading.current_thread().name), avail_at_start, floor,
            )
            raise MemoryShort(_memory_short_message(avail_at_start, floor, elapsed=None))
    # The reading that stopped the read, for the message. A list so the handler can set it.
    short_at: list[float] = []
    started = time.monotonic()
    deadline_at = started + limit
    # S2.2: publish the expiry so a LOOP can treat it as its own budget. The
    # deadline's only signal used to be an exception, and an exception is
    # catchable by design -- ``run_all_bounded``'s per-producer isolation ate one
    # per producer and the caller learned nothing (the 69-minute member, field
    # report 2026-08-09). A queryable expiry is CONTROL FLOW the isolation cannot
    # intercept, which is the same reason that loop's own budget is a ``break``.
    prev_deadline = session.info.get(_DEADLINE_KEY)
    prev_check = _checks_get(session)
    session.info[_DEADLINE_KEY] = deadline_at
    # S2.1 belt: the handler is per-CONNECTION, and a connection can outlive this
    # block (it is pooled). Even if one escapes still armed, it may only ever
    # interrupt the thread that armed it -- so a leak costs this block's own
    # statement, never a stranger's. One get_ident per 20,000 opcodes.
    owner = threading.get_ident()

    def _check() -> int:
        if threading.get_ident() != owner:
            return 0
        if (time.monotonic() - started) > limit:
            return 1
        if floor is not None:
            avail = _available_mb()
            if avail is not None and avail <= floor:
                short_at[:] = [avail]
                return 1
        return 0

    # A progress handler is per-DBAPI-CONNECTION, and a block may legitimately RECONNECT
    # while we are inside it: the briefing registry's WAL guard closes its cursor and
    # commits every ``_WAL_GUARD_MIN_RELEASE_INTERVAL_S`` by design, and on a NullPool bind
    # (the read-snapshot engines) returning the connection CLOSES the real DBAPI handle.
    #
    # FIELD DEFECT this fixes (all-diagnostics bundle, 2026-08-23): three members --
    # home-cards, leads-quality and card-audit, the only three that drive the producer
    # registry, and 400 s of a 713 s run -- each completed its work and then died in this
    # ``finally`` with "Cannot operate on a closed database", writing 0 bytes. A teardown
    # that can destroy the value of the work it was guarding is worse than no guard.
    #
    # So: re-arm on reconnect (``after_begin`` is session-scoped -- an engine-level
    # listener would arm OTHER sessions' connections and interrupt their statements on
    # our clock).
    #
    # S2.1: re-arm UNCONDITIONALLY. The old code skipped a connection it had already
    # armed, which was correct only while a handler, once set, stayed set. It does not:
    # the engine's ``reset`` listener now disarms every connection on its way back to
    # the pool, so the SAME object handed back to this session arrives DISARMED. Skipping
    # it would silently drop this block's own deadline the moment it commits -- the
    # positive half of the guarantee, lost to the fix for the negative half.
    def _rearm(_session, _transaction, connection) -> None:
        try:
            new_raw = connection.connection.dbapi_connection
        except Exception:  # noqa: BLE001 - no raw handle here; the deadline simply lapses
            return
        if new_raw is None or not hasattr(new_raw, "set_progress_handler"):
            return
        new_raw.set_progress_handler(_check, 20_000)

    _checks_set(session, _check)
    raw.set_progress_handler(_check, 20_000)
    event.listen(session, "after_begin", _rearm)
    try:
        yield
    except Exception as exc:
        # Both sqlite3 and sqlcipher3 surface an interrupt as OperationalError;
        # translate only when WE caused it (the deadline elapsed, or memory ran short).
        interrupted = "interrupt" in str(exc).lower()
        if interrupted and short_at and floor is not None:
            elapsed = time.monotonic() - started
            _LOG.warning(
                "memory stop: stopped a read on thread %s after %.1f s "
                "(%.0f MB available, floor %.0f MB)",
                scrubbed_name(threading.current_thread().name), elapsed, short_at[-1], floor,
            )
            raise MemoryShort(
                _memory_short_message(short_at[-1], floor, elapsed=elapsed)
            ) from exc
        if (time.monotonic() - started) > limit and interrupted:
            raise StatementTimeout(
                f"statement exceeded the {limit:.0f}s deadline and was aborted"
            ) from exc
        raise
    finally:
        # Restore rather than delete: deadlines can nest (a member's own inside the
        # bundle's), and clearing the key would tell the OUTER block it has no
        # deadline at all.
        if prev_deadline is None:
            session.info.pop(_DEADLINE_KEY, None)
        else:
            session.info[_DEADLINE_KEY] = prev_deadline
        if prev_check is None:
            _checks_set(session, None)
        else:
            _checks_set(session, prev_check)
        try:
            event.remove(session, "after_begin", _rearm)
        except Exception as exc:  # noqa: BLE001 - teardown must never replace the block's outcome
            log_failure(_LOG, "statement_deadline: listener removal failed", exc, level=logging.DEBUG)
        # S2.1: disarm ONLY the connection this session still holds. The old code
        # walked a historical list of every connection it had ever armed -- and after
        # a checkin those objects can belong to ANOTHER session with its own live
        # deadline, so this teardown stripped a stranger's handler (reproduced: X's
        # exit erased Y's, and Y's runaway query then ran unbounded). Everything this
        # block released along the way was already disarmed by the engine's ``reset``
        # listener, so nothing is missed by narrowing it.
        held = None
        try:
            # in_transaction() FIRST: session.connection() would OPEN one, and a
            # finally that checks out a connection just to disarm it is a new way
            # to fail during teardown.
            if getattr(session, "in_transaction", lambda: False)():
                held = session.connection().connection.dbapi_connection
        except Exception:  # noqa: BLE001 - nothing held, or a stub session
            held = None
        if held is not None:
            try:
                # An ENCLOSING block's handler goes back on the connection this block was using; the old code disarmed it, and the
                # enclosing deadline then could not stop a statement run after the nested block (it re-armed only on the next
                # transaction): the member deadline was gone for every case after a case that opened its own.
                if prev_check is not None:
                    held.set_progress_handler(prev_check, 20_000)
                else:
                    held.set_progress_handler(None, 0)
            except Exception as exc:  # noqa: BLE001 - a closed/replaced connection needs no disarm
                log_failure(_LOG, "statement_deadline: disarm skipped", exc, level=logging.DEBUG)


#: SQLite's VACUUM rebuilds the database into a second copy of its LIVE pages (the pages in use, not the free ones) and only
#: then swaps it in: the copy is held in memory (every pooled connection of the app sets ``temp_store=MEMORY``, see
#: :data:`VACUUM_RAM_FACTOR`) and its content is written back through the log, so the database's volume needs that much free
#: again, on top of whatever log is already there. Measured 2026-10-06 (a 41 MB file of which 10 MB was live): the log grew by
#: 10.3 MB, the live bytes, and the file did not grow at all. 2.0x the live bytes is therefore twice what the rewrite adds, a
#: margin and not a floor.
VACUUM_HEADROOM = 2.0

#: What a VACUUM holds in RAM per byte of the pages it copies (the pages in use), under ``temp_store=MEMORY``. Measured
#: 2026-10-06 on a 257 MB file: +266 MB resident (1.03x of the file, whose free pages that measurement did not separate;
#: against +4 MB under ``FILE``); 1.25 leaves room for the page cache the rebuild fills. WHAT IT PROTECTS: a machine that
#: has less memory than the copy needs, plus the memory guard's own floor, is not asked to
#: build it (the kernel's out-of-memory kill would end the whole app, the failure the
#: rollup's in-memory build brought down the 4.81 GiB machines with). It is NOT moved to a
#: temporary file to avoid the question: at the app's 16 KiB page size a VACUUM with
#: ``temp_store=FILE`` wrote a CORRUPT encrypted store (the deep read of the index build,
#: reproduced through this function), so the cost of this tool is memory, and memory is
#: what is gated.
VACUUM_RAM_FACTOR = 1.25


class VacuumSpaceError(RuntimeError):
    """A VACUUM was refused because the volume it would write to, or the memory it would hold its copy in, is too small.

    Carries the measurement, so the caller can tell the operator the actual
    numbers rather than "not enough space".
    """

    def __init__(self, report: dict) -> None:
        super().__init__(report.get("detail") or "insufficient free space for VACUUM")
        self.report = report


def _vacuum_copy_bytes(engine: Engine) -> int | None:
    """The bytes a VACUUM copies: the pages in use (``page_count`` minus ``freelist_count``) times the page size, read on a
    connection, so pages that are still only in the write-ahead log count (the file's size on disk does not include them,
    and does include the free pages a delete left). ``None`` when the connection cannot say."""
    try:
        with engine.connect() as conn:
            pages = int(conn.execute(text("PRAGMA page_count")).scalar() or 0)
            free = int(conn.execute(text("PRAGMA freelist_count")).scalar() or 0)
            size = int(conn.execute(text("PRAGMA page_size")).scalar() or 0)
    except Exception as exc:  # noqa: BLE001 - an unreadable figure is reported as unread, never as a refusal
        # The TYPE only, never the text: the engine's and the connection factory's messages can carry the passphrase, and this
        # record is one a diagnostics bundle carries.
        _LOG.debug("vacuum preflight: the page count could not be read (%s)", type(exc).__name__)
        return None
    in_use = pages - free
    if pages <= 0 or size <= 0 or in_use <= 0:
        # a store always holds its first page: a count that says otherwise was not read, and zero must never stand for it
        return None
    return in_use * size


def _unread_notes(
    unread: list[str], *, wal_unread: bool, whole_file: bool, log_read: bool
) -> tuple[list[str], list[str]]:
    """The sentences that say which figures of a preflight were not read, in the words the report's ``detail`` ends with, as
    ``(not_checked, counted)``: the sentence naming the figures that were NOT CHECKED (the free space, the memory), kept apart so
    that the one branch which already says so in its main sentence can drop it by what it is rather than by how it starts, and the
    sentences about the log and the pages in use, which say what was COUNTED in place of a figure that could not be read."""
    not_checked = ["Not checked, because it could not be read: " + " and ".join(unread) + "."] if unread else []
    counted = []
    if wal_unread:
        counted.append("The size of the file's log could not be read and was counted as none.")
    if whole_file:
        counted.append(
            "The pages in use could not be read, so the whole file "
            + ("and its log were counted." if log_read else "was counted.")
        )
    return not_checked, counted


def _with_notes(detail: str, notes: list[str]) -> str:
    """``detail`` followed by ``notes`` as sentences of their own (a detail that ends in a full stop is not joined to the next
    clause by a semicolon)."""
    if not notes:
        return detail
    return detail.rstrip(".") + ". " + " ".join(notes)


def vacuum_preflight(engine: Engine) -> dict:
    """Can this store be VACUUMed without filling the disk?

    DB-10 §2 carry-over. The UI already discloses an estimated DURATION and
    confirms; nothing checked SPACE. A VACUUM rewrites the pages in use into a
    second copy, and running out of room mid-rebuild is the worst moment to
    discover it.

    TWO THINGS are measured: the free space on the database's volume (the new
    content goes through the log into the file) and the MEMORY the rebuilt copy is
    held in (``VACUUM_RAM_FACTOR`` times the copy, plus the memory guard's floor,
    against what is available, through the guard's own reader). THE COPY IS SIZED
    FROM WHAT VACUUM COPIES, not from the file on disk: the pages in use (the pages
    still only in the log count, the free pages a delete left do not), read on a
    connection; when that cannot be read, the file plus its log is used and the report
    says so. The log's own size is added to the disk figure; a log that exists and
    cannot be measured is counted as none, which can under-ask, so the report says it
    was and lists it in ``not_read``. The temporary-file volume is NOT measured: every pooled connection sets
    ``temp_store=MEMORY``, so nothing is written there, and a refusal for a small
    ``/tmp`` would point the operator at a volume the rebuild never touches.

    AN UNREADABLE FIGURE IS NOT A REFUSAL. ``shutil.disk_usage`` can raise, and
    a fabricated 0 would manufacture a refusal out of an unreadable ``statvfs``
    -- the same distinction ``vllm_lifecycle._free_disk_bytes`` already draws.
    When a figure cannot be read it is NOT checked, and the detail NAMES it (an
    unreadable memory figure lets a store of any size through, the memory guard's
    own rule); when neither can be read, ``sufficient`` is ``None`` and the caller
    proceeds having been TOLD it was not preflighted, rather than being blocked
    by a measurement nobody took.
    """
    import shutil

    # the one reader of the memory guard, shared with the index build
    from src.database import article_indexes as _memory

    if engine.url.get_backend_name() != "sqlite":
        return {"checked": False, "sufficient": None,
                "detail": "VACUUM preflight applies to SQLite stores only"}
    db_path = engine.url.database
    if not db_path or not os.path.exists(db_path):
        return {"checked": False, "sufficient": None,
                "detail": "no database file on disk to measure"}

    db_bytes = os.path.getsize(db_path)
    wal_bytes: int | None
    try:
        wal_bytes = os.path.getsize(db_path + "-wal")
    except FileNotFoundError:
        wal_bytes = 0  # no log file is a log of nothing: that is a reading
    except OSError:
        wal_bytes = None  # a log that exists and cannot be measured (permissions, a failing drive) is not a log of nothing
    log = wal_bytes or 0
    live_bytes = _vacuum_copy_bytes(engine)
    copy_bytes = live_bytes if live_bytes is not None else db_bytes + log
    copy_what = (
        "bytes in use" if live_bytes is not None else "bytes in the file and its log" if wal_bytes is not None else "bytes in the file"
    )
    needed = int(copy_bytes * VACUUM_HEADROOM) + log

    def _free(where: str) -> int | None:
        try:
            return int(shutil.disk_usage(where).free)
        except OSError:
            return None

    volumes = {"database": os.path.dirname(os.path.abspath(db_path)) or "."}
    measured = {name: _free(path) for name, path in volumes.items()}
    readable = {k: v for k, v in measured.items() if v is not None}
    ram_needed = int(copy_bytes * VACUUM_RAM_FACTOR)
    floor = _memory._floor_bytes()
    available = _memory._available_ram_bytes()
    unread = []
    if not readable:
        unread.append("the free space on the database's volume")
    if available is None:
        unread.append("the memory available")
    not_checked, counted = _unread_notes(
        unread, wal_unread=wal_bytes is None, whole_file=live_bytes is None, log_read=wal_bytes is not None
    )
    if wal_bytes is None:
        unread.append("the size of the file's log")

    report: dict = {
        "checked": bool(readable) or available is not None,
        "db_bytes": db_bytes,
        "wal_bytes": wal_bytes,  # None when the log exists and its size could not be read
        "copy_bytes": copy_bytes,
        "copy_bytes_read": live_bytes is not None,
        "needed_bytes": needed,
        "headroom": VACUUM_HEADROOM,
        "free_bytes": {k: measured[k] for k in measured},
        "ram_estimate_bytes": ram_needed,
        "ram_floor_bytes": floor,
        "ram_available_bytes": available,
        "ram_factor": VACUUM_RAM_FACTOR,
        "not_read": unread,
        "method": (
            "VACUUM rewrites the pages in use into a second copy before swapping it "
            "in. The copy is held in memory (about "
            f"{VACUUM_RAM_FACTOR} times the pages in use, measured), so the machine must have that much "
            "available on top of the floor the memory guard keeps free, and the "
            f"database's own volume needs about {VACUUM_HEADROOM:g} times the pages in use free "
            "for the new content, plus the size of the file's log. Nothing is written to the "
            "temporary-file volume."
        ),
    }
    if not readable and available is None:
        report["sufficient"] = None
        # the main sentence already says that neither figure was read: the "not checked" sentence would say it twice
        report["detail"] = _with_notes(
            "neither the free space nor the available memory could be read; this VACUUM was not preflighted", counted
        )
        return report

    short = sorted(k for k, v in readable.items() if v < needed)
    if available is not None and available < ram_needed + floor:
        short.append("memory")
    report["sufficient"] = not short
    if short:
        report["short_on"] = short
        parts = []
        if "database" in short:
            parts.append(
                f"The database volume has {readable['database']:,} bytes free and this "
                f"VACUUM needs about {needed:,} ({VACUUM_HEADROOM:g} times the {copy_bytes:,} {copy_what}, plus "
                + (f"the {wal_bytes:,}-byte log" if wal_bytes is not None else "a log whose size could not be read")
                + "). Free space, then retry."
            )
        if "memory" in short:
            parts.append(
                f"This computer has {available:,} bytes of memory available and the rebuilt "
                f"copy of the {copy_bytes:,} {copy_what} is held in memory (about {ram_needed:,}) on top "
                f"of the {floor:,} the memory guard keeps free. Close other programs and retry. "
                "The copy is held in memory (every connection of the app keeps its temporary data there), "
                "and a temporary file instead would corrupt an encrypted library at the app's page size (measured)."
            )
        report["detail"] = " ".join(parts)
    elif unread:
        what = " and ".join(
            word for word, got in (("free space", bool(readable)), ("memory", available is not None)) if got
        )
        report["detail"] = f"enough {what} for this VACUUM"
    else:
        report["detail"] = "enough free space and memory for this VACUUM"
    report["detail"] = _with_notes(report["detail"], not_checked + counted)
    return report


def _on_disk_bytes(db_path: str | None) -> dict:
    """The database file and its write-ahead log as the filesystem measures them NOW (R785).

    ``total_bytes`` is what the store holds on disk: the file plus its ``-wal`` log, because on the app's
    WAL stores a released page stays on disk in the log until a checkpoint copies it back, so the file's
    size alone can fall while the disk gives nothing back. No log file is a log of nothing (0); a size that
    exists and cannot be read is ``None``, never 0, and then there is no total."""
    out: dict[str, int | None] = {"file_bytes": None, "log_bytes": None, "total_bytes": None}
    if not db_path:
        return out
    try:
        out["file_bytes"] = os.path.getsize(db_path)
    except OSError:
        return out
    try:
        out["log_bytes"] = os.path.getsize(db_path + "-wal")
    except FileNotFoundError:
        out["log_bytes"] = 0
    except OSError:
        return out
    out["total_bytes"] = int(out["file_bytes"] or 0) + int(out["log_bytes"] or 0)
    return out


# Why space a pass freed can still be on disk afterwards. Measured on WAL stores, plain and encrypted
# (tests/test_incremental_vacuum_shortfall.py): incremental_vacuum and VACUUM both run to completion with
# or without a reader holding a snapshot; what a reader changes is only WHEN the disk sees it.
_FREED_NOT_SHRUNK_WAL = (
    "On this store's write-ahead log, freed pages are released inside the log first: the database file "
    "shrinks only when a checkpoint has copied the log back into it, and the log's own space returns when "
    "the log is next reset, down to the size limit the app sets for the log rather than to nothing. That happens when a later checkpoint completes, such as an automatic one or the "
    "one the app attempts when it closes; a reader still holding an older view of the database, or an abrupt "
    "stop, can delay it. This pass does not force a checkpoint."
)
_FREED_NOT_SHRUNK_OTHER = (
    "The file's size on disk did not fall by what was freed inside the database. On a store that does not "
    "use a write-ahead log this has not been measured, so no cause is named."
)


def _space_account(before: dict, after: dict, *, freed_bytes: int, journal_mode: str | None) -> dict:
    """R785: what a vacuum gave back to the disk, measured, kept apart from what it freed inside the database.

    ``bytes_reclaimed`` is the measured fall in file plus log, never a freelist or page count, and is ``None``
    when either side could not be measured. Space freed inside the database that the disk has not yet seen
    is reported as exactly that, ``freed_not_yet_shrunk``, with its reason, and is never called reclaimed."""
    b, a = before.get("total_bytes"), after.get("total_bytes")
    reclaimed = max(b - a, 0) if b is not None and a is not None else None
    acc: dict[str, Any] = {
        "on_disk_before": before,
        "on_disk_after": after,
        "bytes_reclaimed": reclaimed,
        # On a write-ahead log the disk often GROWS during a vacuum (the log is added on top): stated, not
        # folded into a reclaimed figure of 0.
        "bytes_added_on_disk": max(a - b, 0) if b is not None and a is not None else None,
        "bytes_freed_in_database": max(int(freed_bytes), 0),
        "journal_mode": journal_mode,
    }
    if freed_bytes > 0 and (reclaimed is None or reclaimed < freed_bytes):
        pending = freed_bytes - (reclaimed or 0)
        if reclaimed is None:
            detail = (
                f"{freed_bytes:,} bytes were freed inside the database, but the size of the file or its log "
                "could not be read, so none of it is called reclaimed."
            )
        else:
            why = _FREED_NOT_SHRUNK_WAL if (journal_mode or "").lower() == "wal" else _FREED_NOT_SHRUNK_OTHER
            detail = f"{pending:,} bytes are freed inside the database but not yet returned to the disk. {why}"
        acc["freed_not_yet_shrunk"] = {"bytes": pending, "detail": detail}
    return acc


def vacuum_database(engine: Engine) -> dict:
    """VACUUM the main store + refresh planner stats; report real numbers.

    Rebuilds the database without its free pages (deletes/retractions leave
    free pages that only VACUUM compacts). Honest costs, stated to the caller:
    the rebuild takes time proportional to the file and blocks writers for the
    duration (readers continue via WAL). Works identically on SQLCipher stores
    (pages re-encrypt on write).

    WHAT THE DISK GETS BACK, AND WHEN (R785, measured on WAL stores plain and
    encrypted): the rebuilt pages are written through the write-ahead log, so
    straight after a VACUUM the log holds about the rebuilt database's size. With
    no other reader the FILE shrinks once the log crosses the automatic checkpoint
    (measured: 4 KiB pages yes, the encrypted 16 KiB stores' smaller page count
    often not), and the log keeps the bytes it took; with a reader holding an older view the file does not
    shrink at all and the log is added on top. The file-only figure this used to
    report as "reclaimed" was therefore the rebuild's size, not the disk's gain.
    ``bytes_reclaimed`` is now the measured fall in file plus log, and the
    rebuild's shrink that the disk has not yet seen is ``freed_not_yet_shrunk``,
    with its reason.
    """
    if engine.url.get_backend_name() != "sqlite":
        return {"supported": False, "detail": "VACUUM tool applies to SQLite stores only"}
    db_path = engine.url.database
    # PREFLIGHT BEFORE THE EXCLUSIVE LOCK, so a refusal costs nobody their writer.
    preflight = vacuum_preflight(engine)
    if preflight.get("sufficient") is False:
        _LOG.warning("compaction not run: %s", preflight.get("detail"))
        raise VacuumSpaceError(preflight)
    t0 = time.perf_counter()
    # VACUUM is a raw-SQL write that takes an exclusive lock; route it through
    # the single-writer gate so it queues with collection/import writers instead
    # of racing them on the SQLite lock (it bypasses the ORM-flush hook).
    from src.database.writer import write_lock

    # The connection first, then the gate (writer.connection_first): the other order made this wait for the pool while holding the gate.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn, write_lock():
        journal_mode = str(conn.execute(text("PRAGMA journal_mode")).scalar() or "") or None
        page_size = int(conn.execute(text("PRAGMA page_size")).scalar() or 0)
        freelist_before = conn.execute(text("PRAGMA freelist_count")).scalar() or 0
        pages_before = int(conn.execute(text("PRAGMA page_count")).scalar() or 0)
        # Measured INSIDE the gate, both sides, so a collection writer growing the log while this waited
        # is not charged to (or credited to) the VACUUM.
        disk_before = _on_disk_bytes(db_path)
        conn.execute(text("VACUUM"))
        conn.execute(text("PRAGMA analysis_limit=1000"))
        conn.execute(text("PRAGMA optimize"))
        freelist_after = conn.execute(text("PRAGMA freelist_count")).scalar() or 0
        pages_after = int(conn.execute(text("PRAGMA page_count")).scalar() or 0)
        disk_after = _on_disk_bytes(db_path)
    account = _space_account(
        disk_before, disk_after, freed_bytes=(pages_before - pages_after) * page_size, journal_mode=journal_mode
    )
    return {
        "supported": True,
        # file plus its write-ahead log, as the filesystem measured them (R785)
        "bytes_before": disk_before["total_bytes"],
        "bytes_after": disk_after["total_bytes"],
        **account,
        "page_size": page_size,
        "database_pages_before": pages_before,
        "database_pages_after": pages_after,
        "freelist_pages_before": int(freelist_before),
        "freelist_pages_after": int(freelist_after),
        "duration_ms": round((time.perf_counter() - t0) * 1000),
        # Travels with the result so an operator can see the check happened -- and,
        # when it could not, that it did not.
        "preflight": preflight,
        "method": (
            "SQLite VACUUM (full file rebuild; frees unused pages) followed by "
            "PRAGMA optimize. Space reclaimed is the measured fall in the database file plus its "
            "write-ahead log; space freed inside the database that the disk has not yet seen is reported "
            "apart, never as reclaimed. Checked first: free space "
            "on the database's volume against twice the pages in use plus the log, and the memory the "
            "rebuilt copy is held in against what is available."
        ),
    }


def _vacuum_marker_path():
    from src.paths import data_dir

    return data_dir() / "incremental_vacuum.json"


def incremental_vacuum_state() -> dict:
    """The last automatic incremental-vacuum pass (for the diagnostics logs). Never raises."""
    import json

    try:
        p = _vacuum_marker_path()
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a diagnostic read must never crash
        pass
    return {"last_run": None}


def _incremental_vacuum_hours() -> float:
    """Minimum hours between automatic incremental-vacuum passes (OO_INCREMENTAL_VACUUM_HOURS)."""
    try:
        return float(os.getenv("OO_INCREMENTAL_VACUUM_HOURS", "1"))
    except ValueError:
        return 1.0


def _incremental_vacuum_pages() -> int:
    """Pages freed per automatic pass (bounded; OO_INCREMENTAL_VACUUM_PAGES)."""
    try:
        n = int(os.getenv("OO_INCREMENTAL_VACUUM_PAGES", "2000"))
    except ValueError:
        n = 2000
    return max(n, 0)


def maybe_incremental_vacuum(engine: Engine, *, now=None) -> dict:
    """DB-10 §1a/§3: release a BOUNDED number of free pages via
    ``PRAGMA incremental_vacuum(N)`` in the scheduler's idle window, instead of
    relying only on the heavy, blocking full VACUUM (the Settings button).

    Called by :func:`src.scheduler.maintenance.run_idle_maintenance` — same
    idle-gated, bounded, throttled, freshness-marker pattern as the keyword
    cleanup it runs alongside. A documented, HONEST no-op on:
      * a non-SQLite backend,
      * a store still on the PRE-ruling auto_vacuum mode (NONE/FULL) — the
        pragma has nothing to do until the store is rebuilt at INCREMENTAL (a
        migrate op, not this pass's job; reports the real mode it found),
      * a fresh-enough marker (throttled to OO_INCREMENTAL_VACUUM_HOURS).
    Freelist-page counts are real PRAGMA reads, never estimated. Off the
    request path, best-effort, never raises.

    FREED IS NOT RECLAIMED (R785). ``pages_freed`` is the freelist's fall: pages
    released inside the database. ``bytes_reclaimed`` is what the disk got back,
    the measured fall in the file plus its write-ahead log. On the app's WAL
    stores the two differ by design: the pragma releases pages in the log and the
    file shrinks only at a later checkpoint, so straight after a pass the disk has
    usually seen none of it. That difference is ``freed_not_yet_shrunk``, with its
    reason, and is never called reclaimed. No checkpoint is forced here.
    """
    import json
    from datetime import datetime, timedelta

    if engine.url.get_backend_name() != "sqlite":
        return {"skipped": "unsupported-backend"}

    from src.database.damage import guard_raw_driver as damage_guard
    from src.database.writer import write_lock

    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn, write_lock():
            av = int(conn.execute(text("PRAGMA auto_vacuum")).scalar() or 0)
            if av != 2:
                return {"skipped": "not-incremental-mode", "auto_vacuum": av}

            now = now or datetime.now()
            state = incremental_vacuum_state()
            last = state.get("last_run")
            if last:
                try:
                    if datetime.fromisoformat(last) > now - timedelta(
                        hours=_incremental_vacuum_hours()
                    ):
                        return {"skipped": "fresh", "last_run": last}
                except (ValueError, TypeError):
                    pass  # unparseable marker -> treat as due

            pages = _incremental_vacuum_pages()
            journal_mode = str(conn.execute(text("PRAGMA journal_mode")).scalar() or "") or None
            disk_before = _on_disk_bytes(engine.url.database)
            freelist_before = int(conn.execute(text("PRAGMA freelist_count")).scalar() or 0)
            # C3 (field diagnostics 2026-09-09): PRAGMA incremental_vacuum(N) frees
            # pages ONE AT A TIME, yielding one result row per page freed, and only
            # runs its VDBE program as far as the caller steps it. pysqlite reports
            # no column `description` for this pragma, so SQLAlchemy's CursorResult
            # reads `description is None` as "this statement returns no rows" and
            # closes/finalizes the cursor right after the single execute() step --
            # which is exactly the step that frees page #1. So `conn.execute(text(...))`
            # reclaimed exactly 1 page on every call, independent of `pages`, of the
            # freelist size, and of whether the store predates auto_vacuum=INCREMENTAL
            # (reproduced live and on a from-creation-INCREMENTAL store, ruling that
            # hypothesis out). Fix: drive the DBAPI cursor directly, bypassing
            # SQLAlchemy's CursorResult, and drain every yielded row so the VDBE
            # program actually runs to completion. fetchmany() in bounded chunks
            # rather than fetchall() so a large/unbounded `pages` never holds the
            # whole freed-page count as buffered rows at once.
            # SQLAlchemy types this Optional, and it really is None for an invalidated
            # or detached connection. REFUSED BY NAME rather than fallen back on: the
            # only fallback available is conn.execute(), which is precisely the path
            # that silently reclaims 1 page of the N requested. A quiet degradation to
            # the bug this comment describes would be worse than a logged failure, so
            # the raise lands in the enclosing handler and is recorded with a reason.
            dbapi_conn = conn.connection.dbapi_connection
            if dbapi_conn is None:
                raise RuntimeError(
                    "no DBAPI connection to drive PRAGMA incremental_vacuum on; "
                    "refusing rather than falling back to the single-page path"
                )
            raw_cur = dbapi_conn.cursor()
            # A raw driver cursor raises past the engine's damage observer; the guard discards a poisoned
            # connection and names the file for it (src/database/damage.py). It sits OUTSIDE the cursor's own
            # try/finally: the cursor is closed while its connection is still open, and only then does the guard
            # invalidate the connection. The other order closes the cursor on a connection the guard has already
            # closed, and that ProgrammingError replaces the real (code 11) error.
            with damage_guard(conn, statement=f"PRAGMA incremental_vacuum({pages})"):
                try:
                    raw_cur.execute(f"PRAGMA incremental_vacuum({pages})")
                    while raw_cur.fetchmany(1000):
                        pass
                finally:
                    raw_cur.close()
            freelist_after = int(conn.execute(text("PRAGMA freelist_count")).scalar() or 0)
            freed = max(freelist_before - freelist_after, 0)
            page_size = int(conn.execute(text("PRAGMA page_size")).scalar() or 0)
            disk_after = _on_disk_bytes(engine.url.database)
            report = {
                "freelist_pages_before": freelist_before,
                "freelist_pages_after": freelist_after,
                "pages_freed": freed,
                "requested_pages": pages,
                "page_size": page_size,
                "freelist_bytes_after": freelist_after * page_size,
                **_space_account(disk_before, disk_after, freed_bytes=freed * page_size, journal_mode=journal_mode),
                "at": now.isoformat(timespec="seconds"),
            }
            # C3 (field diagnostics 2026-09-11), REVISED once the mechanism was known.
            # The field reported `pages_reclaimed: 1` against `requested_pages: 2000`
            # with 141,679 pages still free -- about 2.22 GB stranded in a 27.7 GB
            # database -- and said nothing about it. The first version of this block
            # treated that as an unexplained partial reclaim and raised an alarm on
            # "asked for N, got fewer, and more than N are still free".
            #
            # THAT CONDITION WAS MEASURING THE BUG, NOT THE STORE. The drain above is
            # why every run returned 1: the pragma was never stepped past its first
            # page. With it fixed, the three reachable outcomes were measured directly
            # on a real store (freelist 445, page_size 4096):
            #
            #   * budget-bound  -- requested 5  -> freed exactly 5, 440 still free.
            #   * unobstructed  -- requested 100,000 -> freelist drained to ZERO.
            #   * reader-held  -- measured then on a store WITHOUT a write-ahead log, where a
            #     second connection holding a read snapshot made the pragma RAISE
            #     `database is locked` (the `except` below, `skipped: error`).
            #
            # R785, MEASURED AGAIN ON THE APP'S OWN STORES, WHICH ARE WAL: the third outcome
            # above was a rollback-journal store's. On WAL (plain and encrypted), a reader
            # holding a snapshot does NOT stop the pragma: it frees every page it is asked
            # to, in the log, and what the reader holds back is the checkpoint that would
            # shrink the file. That is reported as freed_not_yet_shrunk, never as reclaimed.
            #
            # So "asked for N and got fewer" is not the shape a healthy store produces,
            # and an alarm hung on it would now fire approximately never while the thing
            # an operator actually needs to know -- that pages remain -- went unsaid.
            #
            # WHAT IS REPORTED IS THEREFORE A BUDGET STATEMENT, NOT A FAULT. A residual
            # after a full-budget run means the freelist is larger than one pass's
            # allowance, which is the design working: bounded work in an idle window.
            # It is named, with its real numbers and the knob that changes it, so the
            # operator can tell "this needs more passes" from "this is stuck" -- and it
            # deliberately carries no reader-snapshot or pointer-map "candidates", which
            # were written for the partial-reclaim shape that the measurements above show
            # does not occur. Inventing a cause for a healthy run is the same defect as
            # staying silent about an unhealthy one, pointed the other way.
            if freelist_after > 0 and page_size > 0:
                budget_bound = pages > 0 and freed >= pages
                report["residual"] = {
                    "still_free_pages": freelist_after,
                    "still_free_bytes": freelist_after * page_size,
                    "freed": freed,
                    "requested": pages,
                    "budget_bound": budget_bound,
                    "detail": (
                        f"freed {freed:,} of the {pages:,} pages this pass was "
                        f"allowed, leaving {freelist_after:,} free "
                        f"({freelist_after * page_size:,} bytes). The per-pass budget was "
                        "the limit, not the store: later passes continue from here, and "
                        "OO_INCREMENTAL_VACUUM_PAGES raises it."
                        if budget_bound
                        else
                        f"freed {freed:,} of {pages:,} requested pages while "
                        f"{freelist_after:,} remain free, and the budget was not the limit. "
                        "No cause for this shape has been measured: on a write-ahead-log "
                        "store a reader does not stop the pragma, so none is named here."
                    ),
                    "full_vacuum_note": (
                        "A full VACUUM is the only operation that always compacts, and it "
                        "is deliberately NOT run here: it blocks writes for its whole "
                        "duration and needs free disk roughly equal to the database size, "
                        "which on a large corpus is a real constraint rather than a "
                        "footnote. It stays the operator's button in Settings."
                    ),
                }
    except Exception as exc:  # noqa: BLE001 - a background safety net must never break the pass
        log_failure(_LOG, "off-peak incremental vacuum failed", exc, level=logging.WARNING)
        return {"skipped": "error"}

    try:
        p = _vacuum_marker_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"last_run": report["at"], "last_tally": report}), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        log_failure(_LOG, "could not persist the incremental-vacuum marker", exc, level=logging.WARNING)
    return report
