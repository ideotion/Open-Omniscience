"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism

Copyright (C) 2026 Ideotion

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program.  If not, see <http://www.gnu.org/licenses/>.

For inquiries, contact: open-omniscience@ideotion.com
"""

"""
Database Models for Open Omniscience

This module defines the SQLAlchemy models for the database. **SQLite is the
supported backend.** A PostgreSQL URL is honoured at the engine layer, but
full-text search (FTS5), the single-writer gate, and maintenance/PRAGMA tuning
are SQLite-only -- search would error on PostgreSQL because the FTS table is
never created there (a PostgreSQL FTS path is possible future server work, not a
supported deployment today).
Includes tables for sources and articles, with relationships and indexes.

Author: Ideotion
"""

from datetime import UTC, date, datetime
from typing import Any, cast

from sqlalchemy import (
    DDL,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Table,
    Text,
    TypeDecorator,
    UniqueConstraint,
    collate,
    event,
)

# ALIASED, never imported as a bare `text`: `KeywordTranslation` has a COLUMN called
# `text`, and inside a class body the attribute shadows the module-level name, so
# `__table_args__` would call the MappedColumn. Measured, as a TypeError at import.
from sqlalchemy import text as sql_text
from sqlalchemy.orm import DeclarativeBase, Mapped, backref, mapped_column, relationship

# Engine, session lifecycle, and the FastAPI dependency live in session.py and
# have NO import-time side effects (no create_all, no monitoring thread). They are
# re-exported here because much existing code does
# `from src.database.models import get_session` (and Session/SessionLocal) etc.
# noqa: F401 on each -- these are intentional backward-compat re-exports, not
# unused imports; without it `ruff --fix` strips them and breaks importers.
from src.database.country_form import CountryCode  # noqa: E402
from src.database.session import (  # noqa: E402
    Session,  # noqa: F401
    SessionLocal,  # noqa: F401
    engine,
    get_session,
    init_db,
)

# =============================================================================
# Compressed Text Type for SQLAlchemy
# =============================================================================


class CompressedText(TypeDecorator):
    """
    SQLAlchemy type decorator for storing compressed text.

    This type automatically compresses text data before storing it in the database
    and decompresses it when retrieving. This is particularly useful for large text
    fields like article content, where compression can significantly reduce storage
    requirements.

    Usage:
        class Article(Base):
            content: Mapped[str | None] = mapped_column(CompressedText)
    """

    impl = LargeBinary
    cache_ok = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """
        Initialize the CompressedText type.

        Args:
            *args: Positional arguments passed to TypeDecorator.
            **kwargs: Keyword arguments passed to TypeDecorator.
        """
        super().__init__(*args, **kwargs)
        # Import here to avoid circular imports
        from src.utils.compression import database_compressor

        self.compressor = database_compressor

    def process_bind_param(self, value: str | bytes | None, dialect: Any) -> bytes | None:
        """
        Process the value before storing in the database.

        Args:
            value: The value to compress.
            dialect: The database dialect.

        Returns:
            Compressed value as bytes, or None.
        """
        if value is None:
            return None

        if isinstance(value, bytes):
            value = value.decode("utf-8")

        # Compress the text
        return self.compressor.compress_text_for_storage(value)

    def process_result_value(self, value: bytes | None, dialect: Any) -> str | None:
        """
        Process the value after retrieving from the database.

        Args:
            value: The compressed value from the database.
            dialect: The database dialect.

        Returns:
            Decompressed value as string, or None.
        """
        if value is None:
            return None

        # Decompress the text
        return self.compressor.decompress_text_from_storage(value)

    def copy(self, *args: Any, **kwargs: Any) -> "CompressedText":
        """Create a copy of this type."""
        return CompressedText(*args, **kwargs)


# =============================================================================
# Compressed JSON Type for SQLAlchemy
# =============================================================================


class CompressedJSON(TypeDecorator):
    """
    SQLAlchemy type decorator for storing compressed JSON data.

    This type automatically serializes Python objects to JSON, compresses them,
    and stores them in the database. When retrieving, it decompresses and deserializes
    the JSON back to Python objects.

    Usage:
        class Article(Base):
            metadata: Mapped[Any | None] = mapped_column(CompressedJSON)
    """

    impl = LargeBinary
    cache_ok = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the CompressedJSON type."""
        super().__init__(*args, **kwargs)
        import json

        from src.utils.compression import database_compressor

        self.json = json
        self.compressor = database_compressor

    def process_bind_param(self, value: Any, dialect: Any) -> bytes | None:
        """
        Process the value before storing in the database.

        Args:
            value: The Python object to serialize and compress.
            dialect: The database dialect.

        Returns:
            Compressed JSON as bytes, or None.
        """
        if value is None:
            return None

        # Serialize to JSON
        json_str = self.json.dumps(value, ensure_ascii=False, default=str)

        # Compress the JSON string
        return self.compressor.compress_text_for_storage(json_str)

    def process_result_value(self, value: bytes | None, dialect: Any) -> Any:
        """
        Process the value after retrieving from the database.

        Args:
            value: The compressed JSON from the database.
            dialect: The database dialect.

        Returns:
            Deserialized Python object, or None.
        """
        if value is None:
            return None

        # Decompress the JSON string
        json_str = self.compressor.decompress_text_from_storage(value)

        # Deserialize from JSON
        return self.json.loads(json_str)

    def copy(self, *args: Any, **kwargs: Any) -> "CompressedJSON":
        """Create a copy of this type."""
        return CompressedJSON(*args, **kwargs)


# =============================================================================
# Database Configuration Utilities
# =============================================================================

# Base class for declarative models (SQLAlchemy 2.0 style: a real class, so
# mypy can type every model -- the dynamic declarative_base() was opaque to it).
class Base(DeclarativeBase):
    pass


# Association table for many-to-many relationship between Source and SourceGroup
source_group_association = Table(
    "source_group_association",
    Base.metadata,
    Column("source_id", Integer, ForeignKey("sources.id"), primary_key=True),
    Column("group_id", Integer, ForeignKey("source_groups.id"), primary_key=True),
    Column("added_at", DateTime, default=lambda: datetime.now(UTC)),
    # Indexes for performance
    Index("idx_source_group_source_id", "source_id"),
    Index("idx_source_group_group_id", "group_id"),
)


class SourceGroup(Base):
    """
    Represents a group of sources for organizational purposes.

    Groups allow users to categorize and manage sources in bulk.
    Sources can belong to multiple groups.

    Attributes:
        id: Primary key.
        name: Name of the group (e.g., "Technology News", "Financial Sources").
        description: Description of the group's purpose.
        color: Color code for UI display (e.g., "#FF5733").
        is_tag_based: Whether this group is automatically populated based on source tags.
        tag_pattern: Tag pattern for auto-population (e.g., "technology,tech").
        priority: Default priority for sources in this group.
        rate_limit_ms: Default rate limit for sources in this group.
        enabled: Whether sources in this group are enabled by default.
        created_at: Timestamp when the group was created.
        updated_at: Timestamp when the group was last updated.
        sources: Relationship to Source model (many-to-many).
    """

    __tablename__ = "source_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    color: Mapped[str | None] = mapped_column(String(20), default="#666666")
    is_tag_based: Mapped[bool | None] = mapped_column(Boolean, default=False)
    tag_pattern: Mapped[str | None] = mapped_column(String(500))  # Comma-separated tags for auto-population
    priority: Mapped[int | None] = mapped_column(Integer, default=2)
    rate_limit_ms: Mapped[int | None] = mapped_column(Integer, default=2000)
    enabled: Mapped[bool | None] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )

    # Many-to-many relationship with sources
    sources = relationship(
        "Source", secondary=source_group_association, back_populates="groups", lazy="dynamic"
    )

    def __repr__(self):
        return f"<SourceGroup(name='{self.name}', id={self.id})>"


class SourceMetadata(Base):
    """
    Additional metadata for sources.

    This table stores extended information about sources that doesn't
    fit in the main Source table, such as geographic and language data,
    robots.txt information, and other metadata.

    Attributes:
        id: Primary key.
        source_id: Foreign key to Source (one-to-one relationship).
        language: Primary language of the source (e.g., "en", "fr", "en-US").
        country: Country code where the source is based (ISO 3166-1 alpha-2).
        region: Region or state (for country-specific sources).
        city: City where the source is based.
        timezone: Timezone of the source (e.g., "America/New_York").
        robots_txt_url: URL to the source's robots.txt file.
        robots_allowed: Whether scraping is allowed according to robots.txt.
        crawl_delay: Crawl delay specified in robots.txt (in seconds).
        sitemap_url: URL to the source's sitemap.xml.
        favicon_url: URL to the source's favicon.
        logo_url: URL to the source's logo.
        contact_email: Contact email for the source.
        social_twitter: Twitter handle of the source.
        social_facebook: Facebook page URL.
        social_linkedin: LinkedIn page URL.
        alexa_rank: Alexa rank of the domain (if available).
        last_checked: Timestamp when metadata was last verified.
        notes: Additional notes about the source.
        source: Relationship to Source model.
    """

    __tablename__ = "source_metadata"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(Integer, ForeignKey("sources.id"), nullable=False, unique=True)

    # Geographic and language metadata
    language: Mapped[str | None] = mapped_column(String(20))
    country: Mapped[str | None] = mapped_column(CountryCode(8))
    region: Mapped[str | None] = mapped_column(String(100))
    city: Mapped[str | None] = mapped_column(String(100))
    timezone: Mapped[str | None] = mapped_column(String(50))

    # Robots.txt and crawling metadata
    robots_txt_url: Mapped[str | None] = mapped_column(String(500))
    robots_allowed: Mapped[bool | None] = mapped_column(Boolean, default=True)
    crawl_delay: Mapped[int | None] = mapped_column(Integer)  # In seconds
    sitemap_url: Mapped[str | None] = mapped_column(String(500))

    # Branding and contact
    favicon_url: Mapped[str | None] = mapped_column(String(500))
    logo_url: Mapped[str | None] = mapped_column(String(500))
    contact_email: Mapped[str | None] = mapped_column(String(255))

    # Social media
    social_twitter: Mapped[str | None] = mapped_column(String(255))
    social_facebook: Mapped[str | None] = mapped_column(String(500))
    social_linkedin: Mapped[str | None] = mapped_column(String(500))

    # Popularity and ranking
    alexa_rank: Mapped[int | None] = mapped_column(Integer)

    # Timestamps and notes
    last_checked: Mapped[datetime | None] = mapped_column(DateTime)
    notes: Mapped[str | None] = mapped_column(Text)

    # Relationship to source
    source = relationship("Source", back_populates="source_metadata", uselist=False)

    # Indexes for performance
    __table_args__ = (
        Index("idx_metadata_source_id", "source_id", unique=True),
        Index("idx_metadata_country", "country"),
        Index("idx_metadata_language", "language"),
        Index("idx_metadata_robots_allowed", "robots_allowed"),
    )

    def __repr__(self):
        return f"<SourceMetadata(source_id={self.source_id}, language='{self.language}', country='{self.country}')>"


class Source(Base):
    """
    Represents a news source.

    Attributes:
        id: Primary key.
        name: Name of the source (e.g., "BBC News").
        domain: Domain of the source (e.g., "bbc.com").
        rss_url: URL of the RSS feed, if available.
        rate_limit_ms: Delay between requests in milliseconds.
        enabled: Whether the source is active for scraping.
        priority: Priority level (1 = high, 3 = low).
        tags: Comma-separated list of tags.
        reliability_score: Reliability score (1-10, 10 = most reliable).
        language: Primary language of the source (ISO 639-1 code).
        region: Geographic region (e.g., "global", "europe", "asia").
        country: Country code (ISO 3166-1 alpha-2).
        source_type: Type of source (e.g., "news", "financial", "scientific").
        update_frequency: How often source updates (in minutes).
        cacheability: Whether responses can be cached.
        articles: Relationship to Article model.
        status: Qualification lifecycle state -- see the class-level note below.
    """

    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    # NOT unique on its own since row J (S05-10): a source is identified by (domain, feed_key).
    domain: Mapped[str] = mapped_column(String(255), nullable=False)
    rss_url: Mapped[str | None] = mapped_column(String(500))
    # The normalised feed (src/database/feed_key.py), '' for a source with no feed. Derived from
    # rss_url on every ORM write (see the mapper events below) and never set by hand; the other
    # half of the identity. server_default '' so a raw INSERT that omits it names a feed-less source
    # honestly rather than failing NOT NULL.
    feed_key: Mapped[str] = mapped_column(String(500), nullable=False, default="", server_default="")
    # The OUTLET as an integer (R177): the lowest id among the sources of this row's domain, so a gate that counts outlets
    # counts ``coalesce(sources.outlet_id, mentions.source_id)`` instead of hashing a text domain per scanned row. DERIVED, never
    # set by hand and never carried by a backup: three SQLite triggers on this table (``SOURCE_OUTLET_ID_TRIGGERS`` below,
    # created with the table and by the boot step ``ensure_source_outlet_id``) keep it right for every writer, inside that
    # writer's own transaction. NULL only on a row written before the boot step reached it.
    outlet_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rate_limit_ms: Mapped[int | None] = mapped_column(Integer, default=2000)
    enabled: Mapped[bool | None] = mapped_column(Boolean, default=True)
    priority: Mapped[int | None] = mapped_column(Integer, default=2)
    tags: Mapped[str | None] = mapped_column(String(500))  # Comma-separated tags

    # Enhanced metadata fields
    # No default: an unrated source has NO reliability figure (the old
    # default=5 asserted "medium" for every unrated source — fabricated data;
    # audit 06 remediation). Operator/catalog-set metadata only, never computed.
    reliability_score: Mapped[int | None] = mapped_column(Integer)  # 1-10 scale, operator-set
    # No default: an unknown language is honestly NULL, never silently "en"
    # (audit 06 remediation; the keyword export's language_mismatch evidence
    # exposed exactly this class of attribution noise).
    language: Mapped[str | None] = mapped_column(String(10))  # ISO 639-1 code
    region: Mapped[str | None] = mapped_column(String(50), default="global")
    # No default: a country is set from the catalog, the ccTLD, or the user —
    # never assumed. (The old default="US" fabricated a US bias; 0.09 fix.)
    country: Mapped[str | None] = mapped_column(CountryCode(8))  # ISO 3166-1 alpha-2, lowercase
    source_type: Mapped[str | None] = mapped_column(String(50), default="news")  # news, financial, scientific, etc.
    update_frequency: Mapped[int | None] = mapped_column(Integer, default=60)  # minutes
    cacheability: Mapped[bool | None] = mapped_column(Boolean, default=True)
    # Maintained per-source article counter (S6, 2026-07-14). Nullable: NULL = "never
    # reconciled" -> read surfaces fall back to a live COUNT(*) on the indexed
    # Article.source_id (idx_article_source_id), so the count is never WRONG, only
    # sometimes computed live. reconcile_source_counters() recomputes it (a whole-table
    # GROUP BY -- cheap, sources are few) and stamps counter_reconciled_at so the honesty
    # envelope discloses exact (fresh) vs estimated (stale). NOT maintained in
    # index_article (which RE-indexes existing articles -> incrementing there would
    # double-count), nor on any article write: it is RECOUNTED, by the idle-window
    # reconcile and, at the end of every collection pass, by catch_up_source_counters()
    # for the sources that gained an article since the last count, by id or by created_at
    # (field test 2026-11-14 row 75).
    article_count: Mapped[int | None] = mapped_column(Integer)
    counter_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime)

    # Qualification lifecycle (0.3 CLOSE GATE ruling, 2026-07-19/20): the ADMISSION GATE
    # -- only a QUALIFIED source feeds regular collection (select_sources). ``status`` is
    # one of exactly unqualified|qualified|disqualified (never a "candidate"/"trial"
    # status -- trial is the PROCESS, not a persisted state). NOT NULL DEFAULT
    # 'unqualified' so every self-healed/legacy row is honestly gated, never silently
    # admitted. ``qualified_at`` + ``qualification_criteria_version`` are the STAMP
    # ("qualified by Open Omniscience on DATE", judged by criteria version N) -- both are
    # cleared (NULL) whenever the source is not currently qualified, so a stale stamp
    # never survives a later disqualification. This states WHAT was checked --
    # extraction validity, via src.analytics.source_audit's reused criteria -- NEVER a
    # quality score (see src.catalog.qualification; the no-score/ranking/rating/grade
    # invariant applies here too). The per-attempt HISTORY (append-only, the vintage
    # convention -- never overwritten) lives in SourceQualificationAttempt, not here.
    # server_default="unqualified" (same precedent as mention_count/article_count
    # above): a NOT NULL column needs a DB-level default too, not just the Python-side
    # ORM default, or any raw-SQL INSERT that omits the column (e.g. backup/merge.py's
    # tracked-column copy) hits a NOT NULL constraint violation.
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="unqualified", server_default="unqualified"
    )
    qualified_at: Mapped[datetime | None] = mapped_column(DateTime)
    qualification_criteria_version: Mapped[str | None] = mapped_column(String(40))

    # Crawl-supplement rotation marker (§8 crawl-by-default ruling, 2026-07-24
    # throughput brief, C3): when this source was last visited by the bounded
    # crawl sub-pass (NEVER by the explicit whole-source mode="crawl" run, which
    # is orthogonal). NULL = never crawled by the supplement, so it sorts FIRST
    # in the least-recently-crawled rotation -- ordering, never exclusion, the
    # same cover-everything guarantee every other rotation in this file gives.
    last_crawled_at: Mapped[datetime | None] = mapped_column(DateTime)

    # WHAT THE CATALOGUE LAST SHIPPED FOR THIS ROW (2026-09-11), as a small JSON object over
    # src.ingest.seed_sources.CATALOGUE_OWNED_FIELDS. It is the THIRD SIDE of a three-way merge
    # and exists for one reason: without it, a re-seed cannot tell "the value we shipped,
    # untouched" from "the value the operator chose in the UI" -- both are merely "not the new
    # catalogue value" -- so a corrected feed URL could only ever be applied by overwriting the
    # operator's own edit, or not applied at all. It was not applied at all, and an export and
    # re-import was the only remedy.
    #
    # NOT a copy of the row and never read as one: only the owned fields, only for comparison.
    # NULL means "never recorded", which is every row predating the column -- those ADOPT the
    # current catalogue on the next boot and change nothing, because guessing whether an
    # untraceable value was an edit is exactly the guess this column exists to avoid.
    catalog_baseline: Mapped[str | None] = mapped_column(Text)

    # Relationship to articles
    articles = relationship("Article", back_populates="source", cascade="all, delete-orphan")

    # Many-to-many relationship with groups
    groups = relationship(
        "SourceGroup", secondary=source_group_association, back_populates="sources", lazy="dynamic"
    )

    # One-to-one relationship with metadata
    source_metadata = relationship(
        "SourceMetadata", back_populates="source", uselist=False, cascade="all, delete-orphan"
    )

    # Indexes for performance
    __table_args__ = (
        UniqueConstraint("domain", "feed_key", name="uq_source_domain_feed"),
        Index("idx_source_domain", "domain"),
        Index("idx_source_enabled", "enabled"),
        Index("idx_source_priority", "priority"),
        Index("idx_source_reliability", "reliability_score"),
        Index("idx_source_language", "language"),
        Index("idx_source_region", "region"),
        Index("idx_source_country", "country"),
        Index("idx_source_type", "source_type"),
        Index("idx_source_status", "status"),
        Index("idx_source_last_crawled", "last_crawled_at"),
    )

    @property
    def display_name(self) -> str:
        """The name to SHOW: the domain when the stored name is a bare Wikidata id (row 71)."""
        from src.database.source_names import shown_source_name

        return shown_source_name(self.name, self.domain) or self.name

    def __repr__(self):
        return f"<Source(name='{self.name}', domain='{self.domain}')>"


@event.listens_for(Source, "before_insert")
@event.listens_for(Source, "before_update")
def _derive_source_feed_key(mapper, connection, target: "Source") -> None:
    """``feed_key`` follows ``rss_url`` on EVERY ORM write path (row J, S05-10).

    A model-level hook, not a per-call-site one, for the same reason ``_stamp_article_identity`` is: the
    importers, the seeder, the catalogue corrections, the operator's edit and the collectors all assign
    ``rss_url`` and none of them may be able to forget the other half of the identity. A raw
    ``INSERT``/``UPDATE`` that bypasses the ORM must call ``src.database.feed_key.feed_key`` itself
    (the restore-merge does, as a SQLite function).

    R634: an UPDATE of a row that still holds its own feed's pre-R628 key keeps that key when re-deriving
    it would meet another row's (:func:`source_key_to_write`); the column is then left as it is, so the
    statement neither changes it nor carries it."""
    from sqlalchemy import inspect

    from src.database.feed_key import feed_key

    if inspect(target).has_identity and target.feed_key:  # an UPDATE of a stored row; an INSERT always derives
        key = source_key_to_write(connection, target.id, target.domain, target.feed_key, target.rss_url)
        if key != target.feed_key:
            target.feed_key = key
        return
    target.feed_key = feed_key(target.rss_url)


def source_key_to_write(conn: Any, row_id: int, domain: str | None, stored_key: str | None, rss_url: str | None) -> str:
    """The ``feed_key`` a STORED source row is written with (R634): ``feed_key(rss_url)``, or its stored key when that is its own
    feed's pre-R628 key and another row of ``domain`` holds today's key or would take it (``feed_key.key_to_write``). The ONE
    reading for every writer that re-derives a key of an existing row: the ``before_update`` event above, the source-topics bulk
    UPDATE and the curated stamp's heal. ``conn`` is a Connection or a Session.

    Cheap by construction: no query unless the stored key passes ``keeps_a_stored_key`` (it holds an ``@`` and is the pre-R628 key
    of the row's own URL), and then ONE query on the domain's index: the domain's other rows (a twin can store today's key, or a
    stale key under a URL that derives it), compared in Python. Its parameters are the domain and the id, never a key or a URL.

    It reads the DATABASE, not the flush (the R628 reads, Steward 3's item 3 and nit b): a row the same flush inserts, or another
    row's URL edit in the same flush, is not seen, so ONE flush that heals a row and also inserts the feed, or edits another row
    onto it, raises UNIQUE and is rolled back, where the same writes in two flushes succeed. No current writer does that: an add
    finds the row first (``source_for_feed``), an edit onto a held feed is refused first (``PUT /api/sources/{id}``, 409), and
    the CSV import writes one record per savepoint."""
    from sqlalchemy import select

    from src.database.feed_key import feed_key, keeps_a_stored_key, key_to_write

    if not keeps_a_stored_key(stored_key, rss_url):
        return feed_key(rss_url)
    t = cast(Table, Source.__table__)
    mates = conn.execute(select(t.c.feed_key, t.c.rss_url).where(t.c.domain == domain, t.c.id != row_id)).all()
    return key_to_write(stored_key, rss_url, [(m[0], m[1]) for m in mates])


def _outlet_id_recompute(domain_ref: str) -> str:
    """The one statement that makes ``outlet_id`` right for every row of the domain ``domain_ref`` names. Only rows that are
    wrong are written (``IS NOT`` is NULL-safe), so the trigger of a source that joins an existing outlet changes nothing
    when the outlet's id is already right."""
    return (
        "UPDATE sources SET outlet_id = (SELECT MIN(s2.id) FROM sources s2 WHERE s2.domain = sources.domain)"  # noqa: S608  # nosec B608 # {domain_ref} is NEW.domain or OLD.domain, a literal of this module
        f" WHERE domain = {domain_ref} AND outlet_id IS NOT (SELECT MIN(s3.id) FROM sources s3 WHERE s3.domain = {domain_ref});"
    )


#: R177: name -> CREATE TRIGGER. A trigger rather than a call at each writer, for the reason the ``feed_key`` listener above is a
#: model event: the seeder, the CSV/YAML import, ``POST /sources``, discovery and the restore merge's raw ``INSERT INTO sources``
#: all write this table and none may be able to forget. The ``AFTER DELETE`` rule is what keeps an outlet's id the id of a row
#: that EXISTS: SQLite re-uses the largest rowid, so siblings left pointing at a deleted oldest feed could later share an id with
#: an unrelated source and merge two outlets into one, which would manufacture agreement. ``UPDATE OF domain, id`` recomputes both
#: the domain the row left and the one it joined, and a changed id repairs the siblings that pointed at the old one. An UPDATE
#: that writes only ``outlet_id`` fires neither. NOT COVERED: ``INSERT OR REPLACE`` that replaces a row of ANOTHER domain, because
#: the implicit delete fires DELETE triggers only under ``PRAGMA recursive_triggers`` and this repo never sets it; nothing in
#: ``src/`` writes ``sources`` that way (``tests/test_source_outlet_id.py`` scans for it) and the next boot's heal repairs it.
SOURCE_OUTLET_ID_TRIGGERS: dict[str, str] = {
    "trg_sources_outlet_id_ai": (
        "CREATE TRIGGER IF NOT EXISTS trg_sources_outlet_id_ai AFTER INSERT ON sources BEGIN "
        + _outlet_id_recompute("NEW.domain") + " END"
    ),
    "trg_sources_outlet_id_au": (
        "CREATE TRIGGER IF NOT EXISTS trg_sources_outlet_id_au AFTER UPDATE OF domain, id ON sources BEGIN "
        + _outlet_id_recompute("OLD.domain") + " " + _outlet_id_recompute("NEW.domain") + " END"
    ),
    "trg_sources_outlet_id_ad": (
        "CREATE TRIGGER IF NOT EXISTS trg_sources_outlet_id_ad AFTER DELETE ON sources BEGIN "
        + _outlet_id_recompute("OLD.domain") + " END"
    ),
}

for _trigger_sql in SOURCE_OUTLET_ID_TRIGGERS.values():
    event.listen(Source.__table__, "after_create", DDL(_trigger_sql).execute_if(dialect="sqlite"))


class FeedFetchState(Base):
    """Per-feed HTTP conditional-GET validators (ETag / Last-Modified).

    Lets an unchanged RSS/Atom feed be answered with a cheap ``304 Not Modified``
    instead of being re-downloaded and re-parsed every collection pass (field log
    2026-06-13: ~93% of feed items were duplicates at 1-minute intervals — the
    feeds had not changed). One row per source feed.

    A SEPARATE table rather than columns on ``sources`` on purpose: ``create_all``
    materialises a missing TABLE on every existing database at boot, so there is
    no ADD COLUMN migration to run and no 'no such column' risk in the collection
    hot path (the project self-heals indexes but not columns). Validators are
    opaque HTTP tokens, stored verbatim and sent back verbatim — never parsed.

    De-churn backoff (field log finding F, 2026-06-13): some servers IGNORE the
    conditional headers and return a full 200 every pass even when nothing
    changed (~93% duplicate rate at 1-minute intervals). ``consecutive_unchanged``
    counts passes that fetched a 200 yet yielded ZERO new articles, and
    ``skip_until`` records a CAPPED, TEMPORARY, SELF-RESETTING UTC deadline before
    which the collect loop skips re-checking this feed. This is a transport
    de-churn, NEVER an exclusion: the cap guarantees the feed is always re-checked
    within :data:`src.ingest.pipeline.BACKOFF_CAP_S` (~6 h), and ANY new article,
    a 304 (the server says unchanged honestly), or a fetch error resets the
    counter and clears ``skip_until``. Stored (not hidden) so the task manager /
    diagnostics can surface "backed off until T".
    """

    __tablename__ = "feed_fetch_state"

    source_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sources.id", ondelete="CASCADE"), primary_key=True
    )
    etag: Mapped[str | None] = mapped_column(String(512))  # opaque If-None-Match token
    last_modified: Mapped[str | None] = mapped_column(String(128))  # opaque If-Modified-Since
    last_status: Mapped[int | None] = mapped_column(Integer)  # last feed HTTP status seen; 0 = none, -1 = answered but not read (row 1341)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    # De-churn backoff: consecutive 200-but-no-new-articles passes, and the
    # capped UTC deadline before which the feed is skipped (NULL = no backoff).
    consecutive_unchanged: Mapped[int | None] = mapped_column(Integer)
    skip_until: Mapped[datetime | None] = mapped_column(DateTime)
    # Row 465: what the last 8 checked passes did with this feed, counts only (src.ingest.outcome_history writes and reads
    # it; compact JSON, newest pass last). THIS instance's own observation, never adopted from a backup. NULL = no pass
    # recorded since the column arrived.
    recent_outcomes: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __repr__(self):
        return f"<FeedFetchState(source_id={self.source_id}, status={self.last_status})>"


class HostMismatchConfirmed(Base):
    """A person's note that ONE source legitimately publishes on ONE other site (R193, 2026-10-26).

    The quarantine job's host-mismatch REPORT (``src/ingest/host_mismatch.py``) counts articles stored
    on a different registrable site than their source's own. A page on another site can be a good
    article (syndication, a redirect, a wire feed), so after a person has looked at a pair and decided
    it is fine, this row says so: the report then lists that pair as ``confirmed`` instead of as
    something still to review. It never hides it, and it is never a quarantine signal.

    KEYED on (source id, the article's registrable site as ``check_host`` returns it -- the one
    normaliser, no second one here). A SEPARATE table, never a tag on ``sources`` (R193). OPERATOR
    data: it is carried by a restore (merge rule R195) and never rebuilt by a derived job.
    """

    __tablename__ = "host_mismatch_confirmed"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sources.id", ondelete="CASCADE"), nullable=False
    )
    article_site: Mapped[str] = mapped_column(String(255), nullable=False)
    confirmed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    note: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("source_id", "article_site", name="uq_host_confirmed_pair"),
    )

    def __repr__(self):
        return f"<HostMismatchConfirmed(source={self.source_id} site={self.article_site!r})>"


class IpccPrediction(Base):
    """A person's decision on ONE sentence the app suggested as a prediction in an IPCC SPM (row 121, G4).

    The suggestions themselves are never stored (``src/ingest/ipcc_predictions.py`` recomputes them
    from the stored report): a row exists only once someone KEPT a sentence as a prediction or SET IT
    ASIDE. ``sentence`` is the app's own copy of the stored report's sentence, looked up by the server
    from ``sentence_hash``, never text a caller sent.

    KEYED on (the SPM catalog key, the sentence's hash): both are the same on every install, so a
    restore matches rows without any id map. OPERATOR data: carried by a restore
    (``src.backup.merge._merge_ipcc_predictions``), local wins, never rebuilt by a derived job.
    """

    __tablename__ = "ipcc_predictions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    spm_key: Mapped[str] = mapped_column(String(16), nullable=False)
    sentence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    sentence: Mapped[str] = mapped_column(Text, nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)  # "kept" | "set_aside"
    method_version: Mapped[int] = mapped_column(Integer, nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        UniqueConstraint("spm_key", "sentence_hash", name="uq_ipcc_prediction_sentence"),
    )

    def __repr__(self):
        return f"<IpccPrediction({self.spm_key} {self.sentence_hash[:12]} {self.decision})>"


class SourceQualificationAttempt(Base):
    """One row per qualification/re-qualification ATTEMPT (append-only -- the vintage
    convention, matching StatFigure/law-document versioning: a re-attempt is a NEW row,
    never an overwrite of the last one). This is the system of record the re-
    qualification ladder reads: the most recent row's ``attempted_at`` is "last attempt",
    and the run of trailing ``disqualified`` verdicts (newest-first) is the ladder
    position (see src.catalog.qualification.consecutive_disqualifications).

    A SEPARATE table rather than columns on ``sources``, for the same reason as
    FeedFetchState: create_all materialises a missing table on every existing database
    at boot, so a brand-new table needs no ALTER-COLUMN self-heal (the qualification
    STAMP columns on Source do -- see ensure_source_qualification_columns).

    ``verdict`` is categorical (qualified|disqualified) -- never a score. ``criteria_version``
    records which version of src.analytics.source_audit's criteria judged this attempt,
    so a later criteria change is visible in the history rather than silently reinterpreted.
    """

    __tablename__ = "source_qualification_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sources.id", ondelete="CASCADE"), nullable=False
    )
    attempted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    verdict: Mapped[str] = mapped_column(String(20), nullable=False)  # qualified | disqualified
    criteria_version: Mapped[str] = mapped_column(String(40), nullable=False)
    # Row 450 (R850): the NAMES of the criteria that failed on a judging attempt, comma-separated and sorted, each one a
    # name from src.analytics.source_audit.CRITERIA and nothing else (never article text, never a value). "" = judged
    # and nothing failed; NULL = not recorded (an attempt from before this column, or one that judged nothing: an
    # inherited, curated, no-evidence or off-site row). Written by evaluate_and_stamp only.
    failing_criteria: Mapped[str | None] = mapped_column(String(400), nullable=True)

    __table_args__ = (
        Index("idx_qual_attempt_source_time", "source_id", "attempted_at"),
    )

    def __repr__(self):
        return (
            f"<SourceQualificationAttempt(source_id={self.source_id}, "
            f"verdict={self.verdict!r}, attempted_at={self.attempted_at})>"
        )


class SourceAdmissionEvent(Base):
    """One row per AUTOMATIC ``enabled`` flip made by the qualification engine
    (Q1101 = a, 2026-09-15: "a ``qualified`` verdict flips ``enabled=True``;
    qualification IS the admission gate ... the audit view's undo is the safety valve").

    THIS TABLE IS THE SAFETY VALVE. The flip is the app deciding, unattended, that a
    source may now be collected from; an operator must be able to SEE every such decision
    and REVERSE it. So the row records what the source looked like BEFORE the flip --
    both ``prior_enabled`` and ``prior_status`` -- because an undo that restored only
    ``enabled`` would leave a source stamped ``qualified`` and disabled, which the next
    pass has no reason to re-examine and no surface reports as reversed.

    Append-only, exactly like ``SourceQualificationAttempt``: an undo does not delete the
    row, it STAMPS ``undone_at``. A deleted record of a reversed decision is a record that
    the decision was never made.

    ``prior_enabled`` is deliberately nullable and deliberately three-valued: ``Source.enabled``
    is itself ``Boolean`` NULLABLE, and a NULL there means "never set", which is a different
    fact from ``False``. Storing it as NULL preserves that, so an undo restores the exact
    value rather than a plausible one.
    """

    __tablename__ = "source_admission_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sources.id", ondelete="CASCADE"), nullable=False
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # Categorical, never a score. Today only "qualified" can produce a row -- the column
    # exists so a future admission route is visible in the history rather than merged
    # silently into this one.
    verdict: Mapped[str] = mapped_column(String(20), nullable=False)
    criteria_version: Mapped[str] = mapped_column(String(40), nullable=False)
    prior_enabled: Mapped[bool | None] = mapped_column(Boolean)
    prior_status: Mapped[str | None] = mapped_column(String(20))
    undone_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (
        Index("idx_admission_event_time", "occurred_at"),
        Index("idx_admission_event_source_time", "source_id", "occurred_at"),
    )

    def __repr__(self):
        return (
            f"<SourceAdmissionEvent(source_id={self.source_id}, "
            f"verdict={self.verdict!r}, occurred_at={self.occurred_at}, "
            f"undone_at={self.undone_at})>"
        )


class Article(Base):
    """
    Represents a scraped article.

    Attributes:
        id: Primary key.
        url: Original URL of the article.
        canonical_url: Canonicalized URL (for duplicate detection).
        source_id: Foreign key to Source.
        title: Title of the article.
        content: Full text content of the article.
        published_at: Publication date/time (ISO format).
        language: Language code (e.g., "en", "fr").
        hash: SHA-256 hash of the content (for duplicate detection).
        created_at: Timestamp when the article was ingested.
        region: Geographic region detected from content.
        country: Country code detected from content.
        author: Author of the article.
        source: Relationship to Source model.
    """

    __tablename__ = "articles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(String(1000), nullable=False)
    canonical_url: Mapped[str] = mapped_column(String(1000), nullable=False)
    source_id: Mapped[int] = mapped_column(Integer, ForeignKey("sources.id"), nullable=False)
    title: Mapped[str | None] = mapped_column(String(500))
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # Compressed version of content for storage optimization
    compressed_content: Mapped[bytes | None] = mapped_column(LargeBinary)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    language: Mapped[str | None] = mapped_column(String(10))  # AUTHORITATIVE (source/extractor); NULL when untagged
    # SECONDARY / DEDUCED language (field §2.6, maintainer ruling Q3): set ONLY when
    # `language` is absent, by offline confidence-gated detection (src/analytics/
    # langdetect.py). Never overwrites the authoritative `language`; used as the
    # extraction + keyword-analytic fallback so a foreign untagged article gets the
    # right stoplist. NULL when truly unknown (the detector never guesses).
    detected_language: Mapped[str | None] = mapped_column(String(10))
    hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)  # SHA-256 hash length is 64
    # K1/K2 identity seams (data-architecture Slice 5). Additive, never reformat `hash`:
    #   * content_multihash -- the SELF-DESCRIBING content hash ("sha2-256:<hex>"),
    #     alongside the bare-hex dedup `hash`, so a future hash-algorithm change is
    #     unambiguous per-article (src/utils/url_utils.content_multihash).
    #   * canon_version -- which canonicalization produced `canonical_url`
    #     (src/utils/url_utils.CANON_VERSION), so a corpus spanning a canonicaliser
    #     change knows which rule made each canonical_url.
    # Both are stamped FORWARD on every insert path by the before_insert listener below
    # and backfilled for existing rows (migration + boot self-heal). Nullable: an
    # article whose hash is not a 64-hex SHA-256 leaves content_multihash NULL rather
    # than fabricating an algorithm label.
    content_multihash: Mapped[str | None] = mapped_column(String(80))
    canon_version: Mapped[str | None] = mapped_column(String(16))
    # Source IP provenance (data-architecture Slice 6a). The server IP we connected to
    # at fetch -- OUR VANTAGE POINT, usually a CDN edge / anycast, NOT proof of the
    # publisher's true origin. Captured only on a DIRECT clearnet connection; over a
    # SOCKS proxy / Tor the socket reaches the proxy, not the server, so server_ip is
    # NULL and server_ip_reason states why (never a guessed IP). ip_observed_at is when
    # we looked. Geolocated offline + mapped (6b/6c) with the caveats visible.
    server_ip: Mapped[str | None] = mapped_column(String(45))  # IPv6-max length
    ip_observed_at: Mapped[datetime | None] = mapped_column(DateTime)
    server_ip_reason: Mapped[str | None] = mapped_column(String(64))
    # Where the stored page was actually fetched from (queue item 61, R635's follow-up): the host of the address the fetch
    # ended on, after its redirects. A feed's items are followed wherever their link redirects (feeds stay unscoped, R635),
    # and the article is credited to the source, so this is what says it came from another site. The host only, as
    # urllib.parse reads it (lower-cased, no login, no port). Written by the page fetch (src.ingest.pipeline, which every
    # feed, crawl, sitemap, archive, markets and manual-URL path stores through) and the collector's batch. NULL means not
    # recorded, never a guess: an article stored before the column existed, an imported newsletter (nothing was fetched),
    # and the paths that store without that fetch record (the Wikipedia, law, hazards, IPCC and statistics imports, and the
    # local PDF import).
    fetched_host: Mapped[str | None] = mapped_column(String(255))
    # THE FEED ENTRY'S OWN DATE (row 457, R847): the date the source's feed gave this item, kept ONLY for an article whose
    # page carried no date of its own (``published_at`` NULL at store time). Naive UTC like every timestamp here. It is the
    # FEED's claim, never the page's, so it is never written into ``published_at``: a surface that uses it reads both through
    # ``src.ingest.feed_entry_date.article_date`` and shows it flagged as the feed's date. NULL means not recorded, never a
    # guess: an article that has its own date, one stored before this column existed (no backfill, no rewrite of stored rows),
    # one whose feed entry gave no usable date, and every path that stores without a feed entry.
    feed_entry_published_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, onupdate=lambda: datetime.now(UTC))

    # Enhanced metadata fields
    region: Mapped[str | None] = mapped_column(String(50))  # Geographic region
    country: Mapped[str | None] = mapped_column(CountryCode(8))  # ISO 3166-1 alpha-2 country code
    author: Mapped[str | None] = mapped_column(String(255))  # Article author
    word_count: Mapped[int | None] = mapped_column(Integer)  # Number of words in the article
    reading_time: Mapped[int | None] = mapped_column(Integer)  # Estimated reading time in minutes

    # Content analysis fields
    sentiment_score: Mapped[float | None] = mapped_column(Float)  # Sentiment analysis score (-1 to 1)
    sentiment_label: Mapped[str | None] = mapped_column(String(20))  # Sentiment label (positive, negative, neutral)

    # QUARANTINE (S3.2, 2026-07-23 field-feedback workflow -- the NAV-SOUP SPECIMEN ruling's row-5
    # execution scope, maintainer sign-off A2/A3). A REVERSIBLE stamp, never a delete: quarantined
    # rows, their keywords, and their provenance stay fully intact -- un-quarantining restores full
    # visibility exactly as it was. Additive + nullable: an article created before this column
    # existed simply has quarantined=NULL ("never judged" -- the same honest-NULL convention as
    # server_ip above), treated identically to quarantined=False by every reader (see
    # `Article.quarantined.isnot(True)`, the one condition every quarantine-aware query uses).
    # quarantine_reason/quarantine_criteria_version mirror src.ingest.non_article.NonArticleVerdict's
    # own (signal, reason) shape + src.analytics.criteria_calibration.CRITERIA_VERSION, so a stamp
    # records EXACTLY which criteria generation flagged it and why -- never a bare boolean with no
    # explanation.
    quarantined: Mapped[bool | None] = mapped_column(Boolean, default=False)
    quarantine_reason: Mapped[str | None] = mapped_column(String(255))
    quarantine_criteria_version: Mapped[str | None] = mapped_column(String(40))
    quarantined_at: Mapped[datetime | None] = mapped_column(DateTime)

    # THE ARTICLE'S OWN TOP KEYWORD (rulings 23/38/39, field feedback 2026-08-07).
    # A PRECOMPUTE, not a new measurement: index_article already holds this article's
    # per-keyword occurrence totals in memory when it writes the mention rows, so these
    # three columns cost zero extra queries. They exist because the Articles tab must
    # SORT ~1M rows by "this article's own top keyword", which a per-row query cannot do.
    #
    # Additive + nullable, exactly like detected_language/quarantined above: an article
    # indexed before these columns existed simply has NULL ("never computed"), which every
    # reader treats as "unknown", never as "no keywords". A re-index fills it forward.
    #
    #   * top_keyword_count -- the highest per-article occurrence count any one keyword
    #     reached in this article. The verifiable evidence number; NULL when the article
    #     has no keywords at all.
    #   * top_keyword_tied_n -- HOW MANY keywords reached that count. 1 = unambiguous.
    #   * top_keyword_id -- a deterministic REPRESENTATIVE of the top set (the lowest
    #     keyword id among those at the max), NEVER "the winner". When tied_n > 1 the
    #     article genuinely has no single top keyword, and picking one would fabricate a
    #     ranking the counts do not support -- so every reader MUST render this id
    #     together with tied_n (see `src.analytics.store.top_keyword_of`, which is the one
    #     place the rule is implemented, and the Articles-tab column, which shows
    #     "term +N tied").
    #
    # SHAPE DECISION (recorded for ruling 39, "ties store BOTH"): the tied keywords are
    # not stored as an id LIST. A wide tie is the COMMON shape, not a corner case -- an
    # article whose keywords each occur once has a tie as wide as its whole vocabulary
    # (hundreds), so an id list would be either unbounded or silently truncated, and this
    # project does not truncate a stored answer. Storing the tie's SIZE keeps the column
    # bounded, makes the tie impossible to hide behind a fabricated winner, and leaves
    # every tied keyword renderable: a reader that wants the full tied set reads it from
    # keyword_mentions for the VISIBLE rows only (bounded + batched, the same read the
    # Feed already performs for its per-article top three).
    # NO ForeignKey constraint, deliberately, following the KeywordMention.source_id
    # precedent above: SQLite cannot add a constraint to an existing table without
    # rebuilding it, and rebuilding `articles` is a multi-GB, multi-hour operation on a
    # field corpus -- exactly what an additive migration exists to avoid. Declaring the
    # constraint on the model anyway would mean a fresh create_all store HAS it and every
    # upgraded store does NOT: one model, two real schemas, which is the drift the
    # migration gate correctly refuses. The value is written only by index_article, from
    # a keyword id it has just resolved in the same transaction, never from input.
    top_keyword_id: Mapped[int | None] = mapped_column(Integer)
    top_keyword_count: Mapped[int | None] = mapped_column(Integer)
    top_keyword_tied_n: Mapped[int | None] = mapped_column(Integer)

    # WHEN THE KEYWORD PASS LAST RAN FOR THIS ARTICLE (PRH-01). Additive + NULLABLE with
    # NO backfill, on the detected_language / quarantined / top_keyword_* pattern: NULL
    # means "keyword indexing has never been attempted here", which on an existing store
    # is also what a pre-column article reads as -- both correctly mean "worth trying".
    #
    # It exists because "has this article been indexed?" was answered by "does it have
    # any KeywordMention row?", and those are DIFFERENT QUESTIONS for an article that
    # legitimately yields zero terms (an empty or whitespace body, all-stopword text, a
    # body killed by self-name suppression). Such an article can never leave a
    # has-no-mentions queue, so it was re-selected on every backfill pass forever and
    # everything behind it in id order was never reached -- the 2026-07-23 qualification
    # livelock, one subsystem over, and live-reproduced before this column existed
    # (scripts/analysis/repro_backfill_wedge.py).
    #
    # It is an ATTEMPT RECORD, never a verdict: it says the pass ran, not that it found
    # anything, exactly as a `no_evidence` qualification attempt says a judgement could
    # not be reached without pretending one was. Written by index_article on every scope
    # (a keyword-only cleanup is still a keyword-indexing attempt) and, on the failure
    # path, by backfill_corpus itself -- an article that raises every time must rotate
    # out of the way too, or the wedge simply moves from "yields nothing" to "always
    # fails".
    keyword_indexed_at: Mapped[datetime | None] = mapped_column(DateTime)

    # WHICH UPSTREAM REVISION THIS ARTICLE'S STORED TEXT CAME FROM (the version anchor).
    #
    # A VERSIONED SOURCE is an Article whose text is amendable — Wikipedia today, laws
    # next — and the ruling that makes its audit trail meaningful rather than decorative
    # is that an analytic result can name the version it was computed against. Every
    # analytic over an article (keyword mentions, When x Where x Who, sentiment) is
    # recomputed from `content` through the ONE index_article hook whenever that content
    # changes, so the version the analytics saw is the version the TEXT came from — which
    # is a fact about the ARTICLE, not about each of its mentions.
    #
    # THAT IS WHY IT IS NOT ON keyword_mentions. All of an article's mentions are produced
    # by one indexing pass over one text, so a per-mention column would store a per-article
    # constant once per mention: on the field corpus that is ~12.5M copies of a value with
    # ~one distinct reading per wiki article, on the largest table in the store, for no
    # fact the article-level column does not already carry. A term whose count equals the
    # article count is a fact about the channel, not about the corpus.
    #
    # WHAT IT CLAIMS, EXACTLY: the upstream identifier of the revision whose text is in
    # `content` — never "the analytics are current". It is written in the SAME transaction
    # as `content`/`hash` (src.wiki.corpus.upsert_wiki_corpus_article), so the pair cannot
    # drift: a value that is only meaningful beside another value travels with it.
    #
    # A STRING, not an int: a wiki revid is an integer but a law revision, a statistics
    # vintage or a gazette issue is not, and this column is the one seam all versioned
    # sources will write into. Additive + NULLABLE with no backfill, on the
    # detected_language / quarantined / top_keyword_* pattern: NULL means "this article
    # came from no versioned source, or predates the column" — deliberately NOT "revision
    # unknown", which the UI must never render as a version.
    source_revision: Mapped[str | None] = mapped_column(String(64))

    # THE NEWSLETTER'S RFC 2919 List-Id, kept as ingest provenance. RECIPIENT-SAFE by
    # construction and that is why the 2026-06-15 anonymisation ruling KEEPS it while
    # dropping List-Unsubscribe: List-Id names the LIST, never a subscriber (the
    # unsubscribe header carries a per-recipient token; this one cannot).
    #
    # It is stored because it is the only input to `publisher_key` that ingest cannot
    # recover later. The SEND DOMAIN deliberately gets no column of its own: `author`
    # already holds the raw From header and `sender_domain(author)` is exactly what the
    # resolver reads, so a second copy would be denormalisation rather than provenance.
    # The List-Id lives in a header of a file this app does not keep, so once the import
    # is done nothing but the user's own .eml can produce it again.
    #
    # WHAT IT UNLOCKS: for a platform sender (Substack, beehiiv, Mailchimp) whose
    # sending host carries no publication label, the List-Id is the ruled stable key --
    # the `platform-list-id` basis. Without it the ladder can only refuse, because
    # attaching to the platform itself would merge every publisher on it into one
    # source.
    #
    # Additive + NULLABLE, no backfill, on the detected_language / source_revision
    # pattern. NULL means "the message carried no List-Id, or it was imported before
    # this column existed" -- two different facts that a re-import distinguishes and
    # nothing else can, which is why the preview keeps naming the older corpus in its
    # caveat instead of claiming the gap is shut.
    newsletter_list_id: Mapped[str | None] = mapped_column(String(255))

    # THE AUTO-ATTACH RECORD (2026-06-15 ruling clause (d), shipped 2026-09-16 under
    # Q1151 = a). The ruled ladder now runs on the WRITE path, so an imported newsletter
    # can land on the publisher's own Source instead of the one undifferentiated
    # `newsletters.import.local` bucket. This column is what makes that reversible: it
    # holds the ladder's own verdict for the placement THIS APP CHOSE -- "attach-exact",
    # "attach-alias" or "new-email-source", each with the basis that produced it, e.g.
    # `attach-alias:public-suffix`.
    #
    # NULL is the load-bearing value and it means ONE thing: nothing automated moved this
    # article. That covers a newsletter that stayed in the bucket (the ladder refused), a
    # web article that was never a newsletter at all, and every row imported before this
    # column existed. So the UNDO can reverse exactly what it did and nothing else -- it
    # restores only rows carrying a value here, and a placement the USER made is
    # untouched because the app never wrote one.
    newsletter_attached_via: Mapped[str | None] = mapped_column(String(120))

    # Relationship to source
    source = relationship("Source", back_populates="articles")

    # Indexes for performance
    __table_args__ = (
        # Index for faster duplicate detection
        Index("idx_article_hash", "hash", unique=True),
        # Index for faster URL lookups
        Index("idx_article_canonical_url", "canonical_url"),
        # Index for faster source-based queries
        Index("idx_article_source_id", "source_id"),
        # NB: there is deliberately NO B-tree index on `content`. Full-text search
        # goes through the FTS5 virtual table (src/database/fts.py); a B-tree over
        # the full article body is never used by any query yet cost ~224 MB on a
        # 50k-article DB (63% of the file) and slowed every insert (finding PERF-02,
        # measured in scripts/benchmark_audit.py). Dropped via migration f1a2b3c4d5e6.
        # Index for faster language queries
        Index("idx_article_language", "language"),
        # Index for faster region queries
        Index("idx_article_region", "region"),
        # Index for faster country queries
        Index("idx_article_country", "country"),
        # Index for faster author queries
        Index("idx_article_author", "author"),
        # Index for faster date-based queries
        Index("idx_article_published_at", "published_at"),
        Index("idx_article_created_at", "created_at"),
        # Composite indexes for common query patterns
        Index("idx_article_source_published", "source_id", "published_at"),
        Index("idx_article_language_region", "language", "region"),
        Index("idx_article_country_language", "country", "language"),
        # Index for content length (word_count)
        Index("idx_article_word_count", "word_count"),
        # Index for sentiment analysis
        Index("idx_article_sentiment", "sentiment_score"),
        # Index for the quarantine exclusion (S3.2) -- every search/browse query filters on it
        Index("idx_article_quarantined", "quarantined"),
        # Covering index for the per-source-country GROUP BY behind /api/insights/
        # map-coverage (queries.source_country_counts): SELECT sources.country,
        # count(articles.id), avg(articles.sentiment_score), count(articles.sentiment_score)
        # JOIN sources GROUP BY sources.country. EXPLAIN QUERY PLAN (9.2, PR #740/#744
        # remediation field-diagnostics #728) confirmed the existing idx_article_source_id
        # is only a plain SEARCH (not COVERING) for this query -- SQLite finds matching
        # rows by source_id but still fetches the full table row to read sentiment_score,
        # dragging every ~35 KB article row through the SQLCipher codec (the same
        # column-order perf trap the ix_article_observed/ix_mention_covering indexes
        # already fixed elsewhere). With this covering index the plan becomes a pure
        # index-only SEARCH; measured 447 ms -> 38 ms on a 300k-article synthetic
        # PLAINTEXT store (the encrypted live corpus wins proportionally more, per the
        # documented codec cost). Mirrored in migration 04c029205aa8 (alembic-managed
        # DBs) and src/database/maintenance.py HOT_INDEXES (existing installs that don't
        # run `make migrate`).
        Index("idx_article_source_sentiment", "source_id", "sentiment_score"),
        # Covering index for the per-language corpus-growth feed
        # (snapshots.article_counts_by_language): a created_at range scan that reads
        # `language` per row to GROUP BY it. idx_article_created_at alone finds the
        # rows but then fetches each full article row to read one 10-char column --
        # the same SQLCipher column-order trap ix_article_observed and
        # idx_article_source_sentiment above already fixed for their own shapes
        # (content sits before language in the row, so the codec decrypts ~35 KB to
        # reach it). detected_language is carried as a third column ONLY so the
        # unassigned/deduced tally in the same call stays index-only too; it is
        # never read as a language for the series (an asserted value and a deduced
        # one are never pooled). Mirrored in migration 7b1e4a93c26d and in
        # src/database/maintenance.py HOT_INDEXES (installs that skip `make migrate`).
        Index("idx_article_created_lang", "created_at", "language", "detected_language"),
        # Sort key for the Articles tab's "top keyword" column (rulings 21/23). Leads with
        # top_keyword_count because that is what the column sorts on; top_keyword_id rides
        # along so grouping/lookup by the representative keyword stays index-only rather
        # than fetching the ~35 KB article row to read one integer (the recorded SQLCipher
        # column-order trap that idx_article_source_sentiment and ix_article_observed
        # already fixed for their own shapes). Mirrored in migration 3f9c17ab42de and in
        # src/database/maintenance.py HOT_INDEXES (installs that skip `make migrate`).
        Index("idx_article_top_keyword", "top_keyword_count", "top_keyword_id"),
        # COVERING index for the Feed's admissibility scan (rulings 8-13). The shuffled
        # order is an expression over `id`, so no index can order it -- the whole
        # admissible set is walked every page, and the only question is whether that walk
        # touches article ROWS. These three columns are the entire filter (quarantined +
        # the source_id that carries the qualification join) plus the id the order key is
        # computed from, so the walk stays inside the index. Measured on a synthetic
        # 200,000-article corpus: 314 ms -> 35 ms per page, and the gap is wider on a real
        # encrypted store, where a row read is also a codec read.
        Index("idx_article_feed_scan", "quarantined", "source_id", "id"),
        # Sort key for backfill_corpus's PRH-01 queue order (src/analytics/store.py):
        # `ORDER BY keyword_indexed_at ASC NULLS FIRST, id ASC`, run on every call and,
        # per that function's own docstring, exactly the query the un-indexed-backlog
        # scenario stresses hardest. SINGLE-COLUMN, not compound with `id` the way
        # idx_article_feed_scan pairs its trailing columns: `id` here is a plain
        # `Integer, primary_key=True` with no composite key, which SQLite treats as a
        # rowid alias, and every index on a rowid table already carries the rowid as an
        # implicit trailing key to break ties -- so an index on `keyword_indexed_at`
        # alone already orders equal values (overwhelmingly the NULL "never attempted"
        # group) by rowid ascending, i.e. exactly `id ASC`, for free. Adding `id`
        # explicitly would duplicate that implicit key without helping the plan, at the
        # cost of a wider index entry on every keyword-indexing write.
        Index("idx_article_keyword_indexed_at", "keyword_indexed_at"),
        # The article list's language filter (R128): language FIRST (an equality), the date SECOND
        # (the order the list reads it in), so the filter and its sort are one index range with no
        # sort step. idx_article_language alone found the rows and then read each whole row to get the
        # date (1,284 ms cold on a 40,000-article, 2 GB store; 3 ms with this). Mirrored in migration
        # c3a91f5e7b24 and in src/database/maintenance.py HOT_INDEXES, where it is DEFERRED to the
        # start-up step that builds it with a progress line.
        Index("idx_article_language_published", "language", "published_at"),
        # The article list's sort by title, which orders COLLATE NOCASE (the FTS path's casefold, so
        # "Zeta" never sorts before "apple"): only an index with the SAME collation can serve it. Declared
        # through ``collate(title, "NOCASE")`` and NOT as ``sql_text("title COLLATE NOCASE")``: both make
        # the same index, but with the text form the stamp alignment reports the live index as an extra
        # one (``remove_index``, permanently), with this form it reads the same with the index present or
        # absent (tests/test_article_indexes.py pins it). Same mirrors and the same deferral as above.
        # ``title`` is the MappedColumn here, which the stubs type as ``Mapped[...]`` (a plain
        # ColumnElement is what ``collate`` is typed to take; at run time it takes either).
        Index("idx_article_title_nocase", collate(cast("Any", title), "NOCASE")),
    )

    @property
    def is_compressed(self) -> bool:
        """Check if content is stored in compressed format."""
        return self.compressed_content is not None

    def compress_content(self) -> None:
        """Compress the content and store in compressed_content field."""
        if self.content and not self.compressed_content:
            from src.utils.compression import database_compressor

            self.compressed_content = database_compressor.compress_text_for_storage(self.content)

    def decompress_content(self) -> str:
        """Decompress the content from compressed_content field."""
        if self.compressed_content:
            from src.utils.compression import database_compressor

            return database_compressor.decompress_text_from_storage(self.compressed_content)
        return self.content or ""

    def get_content(self) -> str:
        """Get the content, decompressing if necessary."""
        if self.compressed_content:
            return self.decompress_content()
        return self.content or ""

    def set_content(self, content: str) -> None:
        """Set the content, optionally compressing it."""
        self.content = content
        # Clear compressed content to force recompression
        self.compressed_content = None

    def __repr__(self):
        title = (self.title or "")[:50]
        return f"<Article(id={self.id}, title='{title}...', source_id={self.source_id})>"


@event.listens_for(Article, "before_insert")
def _stamp_article_identity(mapper, connection, target: "Article") -> None:
    """Stamp the K1/K2 identity seams on EVERY insert path (Slice 5).

    A model-level hook (not per-call-site) so pipeline, crawl, email, wiki and any
    future ingest path all populate them — drift-proof. It only fills a value the
    caller left empty; it NEVER reformats ``hash`` and never fabricates a label:
    ``content_multihash`` is set only when ``hash`` is a 64-hex SHA-256 digest (which
    every ingest path produces via ``generate_content_hash``), else left NULL.
    """
    from src.utils.url_utils import CANON_VERSION, CONTENT_HASH_ALGO

    if not target.content_multihash and target.hash and len(target.hash) == 64:
        target.content_multihash = f"{CONTENT_HASH_ALGO}:{target.hash}"
    if not target.canon_version:
        target.canon_version = CANON_VERSION


# Keyword and Category Models for Keyword Extraction

# Association table for many-to-many relationship between Article and Keyword
article_keyword_association = Table(
    "article_keyword_association",
    Base.metadata,
    Column("article_id", Integer, ForeignKey("articles.id"), primary_key=True),
    Column("keyword_id", Integer, ForeignKey("keywords.id"), primary_key=True),
    Column("frequency", Integer, default=1),
    Column("position", Integer),
    Column("relevance_score", Float, default=0.0),
    Column("created_at", DateTime, default=lambda: datetime.now(UTC)),
    # Indexes for performance
    Index("idx_article_keyword_article_id", "article_id"),
    Index("idx_article_keyword_keyword_id", "keyword_id"),
)


class KeywordCategory(Base):
    """
    Represents a category for classifying keywords.

    Attributes:
        id: Primary key.
        name: Name of the category (e.g., "Politics", "Technology").
        description: Description of the category.
        parent_id: Foreign key to parent category (for hierarchical categories).
        color: Color code for UI display.
        is_active: Whether the category is active.
        created_at: Timestamp when the category was created.
        updated_at: Timestamp when the category was last updated.
        keywords: Relationship to Keyword model.
    """

    __tablename__ = "keyword_categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    parent_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("keyword_categories.id"))
    color: Mapped[str | None] = mapped_column(String(20), default="#666666")
    is_active: Mapped[bool | None] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )

    # Self-referential relationship for hierarchical categories
    parent = relationship("KeywordCategory", remote_side=[id], back_populates="children")
    children = relationship("KeywordCategory", back_populates="parent")

    # One-to-many relationship with keywords
    keywords = relationship("Keyword", back_populates="category", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<KeywordCategory(name='{self.name}', id={self.id})>"


class Keyword(Base):
    """
    Represents a keyword extracted from articles.

    Attributes:
        id: Primary key.
        term: The keyword term (normalized).
        normalized_term: Fully normalized term (lowercase, stemmed, etc.).
        language: Language code (e.g., "en", "fr").
        frequency: Total frequency across all articles.
        category_id: Foreign key to KeywordCategory.
        is_ngram: Whether this is an n-gram (multi-word keyword).
        ngram_size: Size of n-gram (1 for unigram, 2 for bigram, etc.).
        is_entity: Whether this keyword is a named entity.
        entity_type: Type of entity (person, organization, location, etc.).
        relevance_score: Overall relevance score.
        created_at: Timestamp when the keyword was first extracted.
        updated_at: Timestamp when the keyword was last updated.
        category: Relationship to KeywordCategory model.
        articles: Relationship to Article model (many-to-many).
    """

    __tablename__ = "keywords"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    term: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_term: Mapped[str] = mapped_column(String(255), nullable=False)
    language: Mapped[str | None] = mapped_column(String(10))  # honest NULL when unknown (audit 06)
    frequency: Mapped[int | None] = mapped_column(Integer, default=0)
    category_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("keyword_categories.id"))
    is_ngram: Mapped[bool | None] = mapped_column(Boolean, default=False)
    ngram_size: Mapped[int | None] = mapped_column(Integer, default=1)
    is_entity: Mapped[bool | None] = mapped_column(Boolean, default=False)
    entity_type: Mapped[str | None] = mapped_column(String(50))
    relevance_score: Mapped[float | None] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )

    # Provenance: which extractor labelled this term (e.g. "baseline", "spacy",
    # "llm:<model>"). An entity type is a *labelled-by-X assertion*, never ground
    # truth -- this records the X (PRODUCT_SYNTHESIS §8).
    extractor: Mapped[str | None] = mapped_column(String(40))

    # Denormalised corpus-wide counters maintained AT INDEX TIME (the one
    # src/analytics/store.py chokepoint), so the hot keyword aggregations
    # (top_terms, super-groups) read an indexed counter instead of joining +
    # GROUP BY-ing the 800k+-row keyword_mentions table -- the structural cold-cost
    # win of the perf workstream (field report 2026-06-18: a GROUP BY of every
    # keyword over every mention dragged whole article pages through the SQLCipher
    # codec). These are HONEST COUNTS, never a score:
    #   * mention_count = SUM of the per-article occurrence counts (total mentions);
    #   * article_count = DISTINCT articles mentioning the keyword. There is exactly
    #     ONE KeywordMention row per (keyword, article) -- the unique
    #     (keyword_id, article_id) index -- so article_count is also the row count,
    #     which is why re-indexing one article moves it by at most +/-1 (the
    #     incremental maintenance is drift-proof and O(article), never a corpus scan).
    # server_default="0" backfills existing rows when the column is self-healed in
    # (an ALTER TABLE ADD COLUMN that is NOT NULL needs a default); the boot self-heal
    # and the migration then populate the real values from the live mentions. The
    # backfill is the authoritative repair; tests assert counter == the live GROUP BY
    # after ingest AND re-index.
    mention_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    article_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # When the counters above were last RECONCILED -- recomputed exactly from the
    # live mentions and proven equal to the canonical GROUP BY -- by the bounded
    # background reconcile (src/analytics/store.reconcile_keyword_counters). NULL =
    # never reconciled (the counters are still maintained incrementally + correct by
    # construction, but UNVERIFIED). The honesty envelope reads this: counters served
    # via the hot endpoints are disclosed `exact` when this watermark is fresh and
    # `estimated` when it is NULL or stale -- the cascade-delete drift (ondelete=CASCADE
    # bypasses the ORM maintenance hook, so a rare delete can drift a counter) is then
    # NEVER silently wrong, only honestly "estimated" until the next reconcile repairs
    # it. A disclosure of freshness, never a score.
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    # Relationships
    category = relationship("KeywordCategory", back_populates="keywords")
    articles = relationship("Article", secondary=article_keyword_association, lazy="dynamic")

    # Indexes for performance
    __table_args__ = (
        Index("idx_keyword_term", "term"),
        Index("idx_keyword_normalized_term", "normalized_term"),
        Index("idx_keyword_language", "language"),
        Index("idx_keyword_category_id", "category_id"),
        Index("idx_keyword_frequency", "frequency"),
        Index("idx_keyword_is_ngram", "is_ngram"),
        Index("idx_keyword_is_entity", "is_entity"),
        # Ordered scan for the corpus-wide top-N by mentions (top_terms, the hot
        # Home grouped view) -- an index-only ORDER BY mention_count DESC LIMIT,
        # no keyword_mentions join. Mirrored in the boot self-heal + migration.
        #
        # F7 (2026-09-23): the SECOND column is why this replaced the single-column
        # `idx_keyword_mention_count`. `counter_envelope` runs on the Insights top path
        # and asks `min(last_reconciled_at) WHERE mention_count > 0`; with mention_count
        # alone that is a SEARCH, not a covering scan, so SQLite reads 1.1 M ROWS for the
        # timestamp -- measured at 50,781 ms across three calls on the field instance.
        # With the timestamp IN the index it is COVERING and touches no rows at all.
        #
        # THE OLD INDEX IS DROPPED RATHER THAN KEPT, and that was measured rather than
        # assumed: EXPLAIN QUERY PLAN shows this composite serving every query the
        # single-column one served -- including the hot `ORDER BY mention_count DESC
        # LIMIT` -- as a COVERING INDEX, because mention_count leads it. Keeping both
        # would buy nothing and charge write amplification on an 11 M-row table, on the
        # write-bound instance this whole audit is about.
        Index("idx_keyword_counter_freshness", "mention_count", "last_reconciled_at"),
    )

    def __repr__(self):
        return f"<Keyword(term='{self.term}', frequency={self.frequency})>"


class ArticleKeyword(Base):
    """
    Represents the relationship between an article and a keyword with additional metadata.

    This model stores information about how a keyword appears in a specific article,
    including frequency, position, and relevance score.

    Attributes:
        article_id: Foreign key to Article.
        keyword_id: Foreign key to Keyword.
        frequency: Number of times the keyword appears in the article.
        first_position: Position of first occurrence.
        last_position: Position of last occurrence.
        relevance_score: Relevance score for this keyword in this article.
        created_at: Timestamp when the relationship was created.
    """

    __tablename__ = "article_keywords"

    article_id: Mapped[int] = mapped_column(Integer, ForeignKey("articles.id"), primary_key=True)
    keyword_id: Mapped[int] = mapped_column(Integer, ForeignKey("keywords.id"), primary_key=True)
    frequency: Mapped[int | None] = mapped_column(Integer, default=1)
    first_position: Mapped[int | None] = mapped_column(Integer)
    last_position: Mapped[int | None] = mapped_column(Integer)
    relevance_score: Mapped[float | None] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    def __repr__(self):
        return f"<ArticleKeyword(article_id={self.article_id}, keyword_id={self.keyword_id}, frequency={self.frequency})>"


# Link Tracking Models for Source/Link Tracking System


class LinkClassificationRule(Base):
    """
    Represents a rule for classifying links.

    Attributes:
        id: Primary key.
        rule_name: Name of the classification rule.
        pattern: URL pattern to match (regex).
        classification_type: Type of classification (source, reference, ad, social, navigation, other).
        priority: Priority of the rule (higher = applied first).
        is_active: Whether the rule is active.
        created_at: Timestamp when the rule was created.
        updated_at: Timestamp when the rule was last updated.
    """

    __tablename__ = "link_classification_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rule_name: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    pattern: Mapped[str] = mapped_column(String(500), nullable=False)
    classification_type: Mapped[str] = mapped_column(
        String(50), nullable=False
    )  # source, reference, ad, social, navigation, other
    priority: Mapped[int | None] = mapped_column(Integer, default=1)
    is_active: Mapped[bool | None] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )

    # Indexes for performance
    __table_args__ = (
        Index("idx_link_classification_rule_name", "rule_name", unique=True),
        Index("idx_link_classification_type", "classification_type"),
        Index("idx_link_classification_priority", "priority"),
        Index("idx_link_classification_active", "is_active"),
    )

    def __repr__(self):
        return f"<LinkClassificationRule(rule_name='{self.rule_name}', classification_type='{self.classification_type}')>"


class ExternalSource(Base):
    """
    Represents an external source (website, publication, etc.) that is referenced in articles.

    Attributes:
        id: Primary key.
        domain: Domain of the source (e.g., "nytimes.com").
        name: Name of the source (e.g., "The New York Times").
        url: Base URL of the source.
        source_type: Type of source (news, blog, academic, government, etc.).
        credibility_score: Credibility score (0-100).
        political_bias: Political bias score (-100 to 100, left to right).
        country: Country code (ISO 3166-1 alpha-2).
        language: Primary language code (ISO 639-1).
        description: Description of the source.
        founded_year: Year the source was founded.
        alexa_rank: Alexa rank of the domain.
        social_media_followers: Number of social media followers.
        is_verified: Whether the source has been verified.
        last_verified_at: Timestamp when the source was last verified.
        created_at: Timestamp when the source was first added.
        updated_at: Timestamp when the source was last updated.
        source_articles: Relationship to SourceArticle model.
        links: Relationship to ArticleLink model.
    """

    __tablename__ = "external_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    domain: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    url: Mapped[str | None] = mapped_column(String(500))
    source_type: Mapped[str | None] = mapped_column(
        String(50), default="unknown"
    )  # news, blog, academic, government, social, etc.
    # No default: an unmeasured source has NO score (the old default=50.0 asserted
    # "medium credibility" for every unknown — fabricated data; audit 0.0.9). The
    # link-analysis API exposes counts only, never this field.
    credibility_score: Mapped[float | None] = mapped_column(Float)  # 0-100, unused today
    # No default: an unmeasured bias is NULL — default 0.0 asserted "centrist"
    # for every unknown (same fabrication class as credibility; audit 06).
    political_bias: Mapped[float | None] = mapped_column(Float)  # -100 (left) to 100 (right)
    country: Mapped[str | None] = mapped_column(CountryCode(8))
    language: Mapped[str | None] = mapped_column(String(10))  # honest NULL when unknown (audit 06)
    description: Mapped[str | None] = mapped_column(Text)
    founded_year: Mapped[int | None] = mapped_column(Integer)
    alexa_rank: Mapped[int | None] = mapped_column(Integer)
    social_media_followers: Mapped[int | None] = mapped_column(Integer)
    is_verified: Mapped[bool | None] = mapped_column(Boolean, default=False)
    # Discovery provenance (Q4a): which offline channel first RESOLVED this domain into the
    # registry -- "citation" | "wikipedia" | "catalog". This ends the table's dormancy: cited/
    # discovered domains now resolve to external_source rows WITH provenance (the funnel's
    # resolution table). Descriptive, never a score; first-writer-wins (a later channel never
    # overwrites the first provenance). NULL for a pre-existing row.
    discovered_via: Mapped[str | None] = mapped_column(String(60))
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )

    # Relationships
    source_articles = relationship(
        "SourceArticle", back_populates="external_source", cascade="all, delete-orphan"
    )
    links = relationship(
        "ArticleLink", back_populates="external_source", cascade="all, delete-orphan"
    )

    # Indexes for performance
    __table_args__ = (
        Index("idx_external_source_domain", "domain", unique=True),
        Index("idx_external_source_name", "name"),
        Index("idx_external_source_type", "source_type"),
        Index("idx_external_source_credibility", "credibility_score"),
        Index("idx_external_source_country", "country"),
        Index("idx_external_source_verified", "is_verified"),
    )

    def __repr__(self):
        return f"<ExternalSource(name='{self.name}', domain='{self.domain}', credibility={self.credibility_score})>"


class SourceArticle(Base):
    """
    Represents an article from an external source that is referenced in our articles.

    Attributes:
        id: Primary key.
        source_id: Foreign key to ExternalSource.
        url: URL of the source article.
        title: Title of the source article.
        published_at: Publication date of the source article.
        author: Author of the source article.
        summary: Summary/description of the source article.
        content_hash: SHA-256 hash of the source article content.
        word_count: Number of words in the source article.
        sentiment_score: Sentiment score of the source article.
        is_accessible: Whether the source article is still accessible.
        last_accessed_at: Timestamp when the source article was last accessed.
        created_at: Timestamp when the source article was first added.
        updated_at: Timestamp when the source article was last updated.
        source: Relationship to ExternalSource model.
        article_links: Relationship to ArticleLink model.
    """

    __tablename__ = "source_articles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(Integer, ForeignKey("external_sources.id"), nullable=False)
    url: Mapped[str] = mapped_column(String(1000), nullable=False)
    title: Mapped[str | None] = mapped_column(String(500))
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    author: Mapped[str | None] = mapped_column(String(255))
    summary: Mapped[str | None] = mapped_column(Text)
    content_hash: Mapped[str | None] = mapped_column(String(64))  # SHA-256 hash
    word_count: Mapped[int | None] = mapped_column(Integer)
    sentiment_score: Mapped[float | None] = mapped_column(Float)
    is_accessible: Mapped[bool | None] = mapped_column(Boolean, default=True)
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )

    # Relationships
    external_source = relationship("ExternalSource", back_populates="source_articles")
    article_links = relationship(
        "ArticleLink", back_populates="source_article", cascade="all, delete-orphan"
    )

    # Indexes for performance
    __table_args__ = (
        Index("idx_source_article_source_id", "source_id"),
        Index("idx_source_article_url", "url", unique=True),
        Index("idx_source_article_published", "published_at"),
        Index("idx_source_article_hash", "content_hash", unique=True),
        Index("idx_source_article_accessible", "is_accessible"),
    )

    def __repr__(self):
        return f"<SourceArticle(title='{self.title[:50] if self.title else 'Untitled'}...', source_id={self.source_id})>"


class ArticleLink(Base):
    """
    Represents a link found in an article, with classification and relationship tracking.

    Attributes:
        id: Primary key.
        article_id: Foreign key to Article.
        url: The URL of the link.
        normalized_url: Normalized URL (for duplicate detection).
        link_text: The text of the link (anchor text).
        position: Position of the link in the article (character offset).
        link_type: Type of link (internal, external, image, etc.).
        classification: Classification of the link (source, reference, ad, social, navigation, other).
        external_source_id: Foreign key to ExternalSource (if identified).
        source_article_id: Foreign key to SourceArticle (if the link points to a known article).
        is_followable: Whether the link should be followed for scraping.
        is_working: Whether the link is still working (not 404).
        last_checked_at: Timestamp when the link was last checked.
        redirect_url: Final URL after following redirects.
        http_status: HTTP status code of the link.
        created_at: Timestamp when the link was first extracted.
        updated_at: Timestamp when the link was last updated.
        article: Relationship to Article model.
        external_source: Relationship to ExternalSource model.
        source_article: Relationship to SourceArticle model.
    """

    __tablename__ = "article_links"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(Integer, ForeignKey("articles.id"), nullable=False)
    url: Mapped[str] = mapped_column(String(1000), nullable=False)
    normalized_url: Mapped[str] = mapped_column(String(1000), nullable=False)
    link_text: Mapped[str | None] = mapped_column(String(500))
    position: Mapped[int | None] = mapped_column(Integer)
    link_type: Mapped[str | None] = mapped_column(
        String(50), default="external"
    )  # internal, external, image, script, stylesheet, etc.
    classification: Mapped[str | None] = mapped_column(
        String(50), default="other"
    )  # source, reference, ad, social, navigation, other
    external_source_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("external_sources.id"))
    source_article_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("source_articles.id"))
    is_followable: Mapped[bool | None] = mapped_column(Boolean, default=True)
    is_working: Mapped[bool | None] = mapped_column(Boolean, default=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    redirect_url: Mapped[str | None] = mapped_column(String(1000))
    http_status: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )

    # Relationships
    article = relationship("Article", back_populates="links")
    external_source = relationship("ExternalSource", back_populates="links")
    source_article = relationship("SourceArticle", back_populates="article_links")

    # Indexes for performance
    __table_args__ = (
        Index("idx_article_link_article_id", "article_id"),
        # COVERING index for the restore-merge's link dedup, which asks
        # "does this article already have this url at this position?" once per
        # INCOMING link row -- 4,163,474 of them on the field's largest import
        # (2026-07-31 report #15, where the link-graph step cost 2483 s, 87% of
        # the whole merge). EXPLAIN QUERY PLAN confirmed the old plan was
        # `SEARCH t USING INDEX idx_article_link_article_id (article_id=?)`:
        # a seek, then a ROW READ per candidate just to compare url/position --
        # and those are two String(1000) columns, so under SQLCipher every one
        # of those reads is a page decrypt. With this index the same query is
        # `SEARCH t USING COVERING INDEX idx_article_link_dedup
        # (article_id=? AND url=?)` -- answered from the index, no row touched.
        Index("idx_article_link_dedup", "article_id", "url", "position"),
        Index("idx_article_link_url", "url"),
        Index("idx_article_link_normalized_url", "normalized_url"),
        # COVERING index for ``convergence._shared_origin`` (R455/R611; F2 of the 2026-11-07 field bundle): a
        # GROUP BY normalized_url over the links of a few hundred article ids. With only
        # idx_article_link_article_id the plan reads one whole row (two String(1000) columns, a page decrypt
        # under SQLCipher) per link; with this one it is `SEARCH article_links USING COVERING INDEX
        # idx_article_link_article_url (article_id=?)`. Measured on 4.16 M links, cold cache, SQLCipher with each
        # article's links scattered (a restore merge's shape): 1,392 -> 171 ms. Mirrored in maintenance.HOT_INDEXES
        # (DEFERRED: built by the visible start-up step in src/database/article_indexes.py) and migration a7c3e5f19b20.
        Index("idx_article_link_article_url", "article_id", "normalized_url"),
        Index("idx_article_link_classification", "classification"),
        Index("idx_article_link_source_id", "external_source_id"),
        Index("idx_article_link_source_article_id", "source_article_id"),
        Index("idx_article_link_working", "is_working"),
        Index("idx_article_link_type", "link_type"),
    )

    def __repr__(self):
        return f"<ArticleLink(url='{self.url[:50]}...', classification='{self.classification}', article_id={self.article_id})>"


class ArticleMentionedDate(Base):
    """A calendar date *mentioned in* an article's text — an extracted, human-confirmable tag.

    Provenance-first and honest about status: each row is a ``candidate`` produced by the
    high-precision extractor (with the matched ``snippet`` and a ``confidence``), which the
    user can ``confirm`` or ``reject``. The date is *when the story refers to*, not when the
    article was published — so a 2024 piece on the 1945 bombing carries a 1945 tag.
    """

    __tablename__ = "article_mentioned_dates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # ondelete=CASCADE is defense-in-depth: the ORM relationship already cascades on
    # session.delete(), this also covers any future bulk/raw delete of an article.
    article_id: Mapped[int] = mapped_column(Integer, ForeignKey("articles.id", ondelete="CASCADE"), nullable=False)
    mentioned_on: Mapped[date] = mapped_column(Date, nullable=False)  # normalized; month precision -> day 1
    precision: Mapped[str] = mapped_column(String(10), nullable=False, default="day")  # 'day' | 'month'
    snippet: Mapped[str | None] = mapped_column(String(300))  # provenance: the matched text
    confidence: Mapped[float | None] = mapped_column(Float)  # extractor confidence in [0, 1]
    extractor: Mapped[str | None] = mapped_column(String(40), default="dateextract")
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="candidate")  # candidate|confirmed|rejected
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    article = relationship("Article", back_populates="mentioned_dates")

    __table_args__ = (
        Index("ix_amd_article_id", "article_id"),
        Index("ix_amd_mentioned_on", "mentioned_on"),
        Index("ix_amd_status", "status"),
        UniqueConstraint("article_id", "mentioned_on", "precision", name="uq_amd_article_date"),
    )

    def __repr__(self):
        return (
            f"<ArticleMentionedDate(article_id={self.article_id}, "
            f"on={self.mentioned_on}, precision='{self.precision}', status='{self.status}')>"
        )


class ArticleSourceRelationship(Base):
    """
    Represents the relationship between an article and its external sources.

    This table tracks which external sources are referenced in which articles,
    including temporal analysis (article date vs. source article date).

    Attributes:
        id: Primary key.
        article_id: Foreign key to Article.
        source_id: Foreign key to ExternalSource.
        source_article_id: Foreign key to SourceArticle (if specific article is identified).
        link_id: Foreign key to ArticleLink (the specific link that created this relationship).
        relationship_type: Type of relationship (citation, reference, source, etc.).
        time_delta_days: Difference in days between article publication and source publication.
        is_temporal_anomaly: Whether there's a temporal anomaly (article published before source).
        confidence_score: Confidence score of the relationship (0-1).
        notes: Additional notes about the relationship.
        created_at: Timestamp when the relationship was created.
        updated_at: Timestamp when the relationship was last updated.
        article: Relationship to Article model.
        external_source: Relationship to ExternalSource model.
        source_article: Relationship to SourceArticle model.
        link: Relationship to ArticleLink model.
    """

    __tablename__ = "article_source_relationships"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(Integer, ForeignKey("articles.id"), nullable=False)
    source_id: Mapped[int] = mapped_column(Integer, ForeignKey("external_sources.id"), nullable=False)
    source_article_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("source_articles.id"))
    link_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("article_links.id"))
    relationship_type: Mapped[str | None] = mapped_column(
        String(50), default="reference"
    )  # citation, reference, source, mention, etc.
    time_delta_days: Mapped[float | None] = mapped_column(Float)  # Can be negative if article published before source
    is_temporal_anomaly: Mapped[bool | None] = mapped_column(Boolean, default=False)
    confidence_score: Mapped[float | None] = mapped_column(Float, default=0.0)  # 0-1
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )

    # Relationships
    article = relationship("Article")
    external_source = relationship("ExternalSource")
    source_article = relationship("SourceArticle")
    link = relationship("ArticleLink")

    # Indexes for performance
    __table_args__ = (
        Index("idx_article_source_rel_article_id", "article_id"),
        Index("idx_article_source_rel_source_id", "source_id"),
        Index("idx_article_source_rel_source_article_id", "source_article_id"),
        Index("idx_article_source_rel_link_id", "link_id"),
        Index("idx_article_source_rel_type", "relationship_type"),
        Index("idx_article_source_rel_anomaly", "is_temporal_anomaly"),
        Index("idx_article_source_rel_confidence", "confidence_score"),
    )

    def __repr__(self):
        return f"<ArticleSourceRelationship(article_id={self.article_id}, source_id={self.source_id}, time_delta={self.time_delta_days} days)"


class SourceCredibilityRule(Base):
    """
    Represents a rule for calculating source credibility scores.

    Attributes:
        id: Primary key.
        rule_name: Name of the credibility rule.
        factor: Factor to apply (e.g., alexa_rank, social_followers, etc.).
        weight: Weight of this factor in the overall score (0-1).
        min_value: Minimum value for normalization.
        max_value: Maximum value for normalization.
        is_inverse: Whether higher values should decrease credibility (e.g., alexa rank).
        is_active: Whether the rule is active.
        created_at: Timestamp when the rule was created.
        updated_at: Timestamp when the rule was last updated.
    """

    __tablename__ = "source_credibility_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rule_name: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    factor: Mapped[str] = mapped_column(
        String(50), nullable=False
    )  # alexa_rank, social_followers, age, verification_status, etc.
    weight: Mapped[float | None] = mapped_column(Float, default=1.0)  # 0-1
    min_value: Mapped[float | None] = mapped_column(Float, default=0.0)
    max_value: Mapped[float | None] = mapped_column(Float, default=100.0)
    is_inverse: Mapped[bool | None] = mapped_column(
        Boolean, default=False
    )  # True for factors where higher = worse (e.g., alexa rank)
    is_active: Mapped[bool | None] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )

    # Indexes for performance
    __table_args__ = (
        Index("idx_credibility_rule_name", "rule_name", unique=True),
        Index("idx_credibility_rule_factor", "factor"),
        Index("idx_credibility_rule_active", "is_active"),
    )

    def __repr__(self):
        return f"<SourceCredibilityRule(rule_name='{self.rule_name}', factor='{self.factor}', weight={self.weight})>"


# Add relationships to existing Article model
Article.links = relationship("ArticleLink", back_populates="article", cascade="all, delete-orphan")
Article.mentioned_dates = relationship(
    "ArticleMentionedDate", back_populates="article", cascade="all, delete-orphan"
)


class ArticleAnalysis(Base):
    """A derived analytic result for an article (LLM summary, translation, ...).

    Carries provenance so no number/text is ever shown without its origin
    (PRODUCT_SYNTHESIS §8): which model produced it, with which prompt version,
    and when. This is how LLM output is stored "with provenance".
    """

    __tablename__ = "article_analyses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("articles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(50), nullable=False)  # summary | translation | entities | ...
    result: Mapped[str] = mapped_column(Text, nullable=False)
    # provenance
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    prompt_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # The EXACT system prompt actually used to produce this result. Prompts are
    # operator-editable (Settings → Models), so the version alone is not enough for
    # honest provenance once a prompt is customised — we store the verbatim text used
    # at generation time. NULL only for rows written before this column existed.
    prompt_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    article = relationship("Article", backref="analyses")

    def __repr__(self) -> str:
        return f"<ArticleAnalysis(article_id={self.article_id}, kind='{self.kind}', model='{self.model}')>"


class CommodityPrice(Base):
    """A single observed commodity price point (time series).

    Stored alongside articles in the unified DB so price movements can be
    correlated with news. ``currency`` and ``unit`` are recorded explicitly --
    prices are NOT silently mixed across currencies/units (see src/commodity/units.py
    for correct, tested unit conversion).
    """

    __tablename__ = "commodity_prices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)  # e.g. "Nd", "Dy"
    market: Mapped[str | None] = mapped_column(String(100), nullable=True)  # e.g. "china_spot", "USGS"
    observed_on: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    unit: Mapped[str] = mapped_column(String(16), nullable=False, default="kg")  # mass unit (kg, t, lb, ozt, ...)
    source: Mapped[str | None] = mapped_column(String(255), nullable=True)  # provenance: where it came from
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (Index("ix_commodity_symbol_date", "symbol", "observed_on"),)

    def __repr__(self) -> str:
        return f"<CommodityPrice({self.symbol} {self.observed_on} {self.price} {self.currency}/{self.unit})>"


class MarketExtractionRule(Base):
    """Per-source rule for pulling ONE structured price point off a market page.

    Market/financial pages are structured data, not prose: running the article
    extractor on them yields text, not a clean ``symbol/price`` series. So a price
    series is only produced where the operator has told us *exactly where the
    number lives* on a specific page (a CSS selector, optionally narrowed by an
    attribute and/or a capture-group regex). This is the honest source of truth the
    Markets tabs chart from -- when a rule matches nothing, ingestion records an
    explicit failure and stores NO number (PRODUCT_SYNTHESIS §3.5). Pages without a
    rule are still captured as raw articles via the normal ethical path.
    """

    __tablename__ = "market_extraction_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sources.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Which Markets sub-view this instrument belongs to.
    category: Mapped[str] = mapped_column(String(20), nullable=False, default="commodity")  # financial|stock|commodity
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)  # e.g. "Nd", "AAPL", "XAU"
    label: Mapped[str | None] = mapped_column(String(120))  # human name, e.g. "Neodymium spot"
    url: Mapped[str] = mapped_column(String(1000), nullable=False)  # the exact page to fetch
    selector: Mapped[str] = mapped_column(String(500), nullable=False)  # CSS selector locating the price
    attribute: Mapped[str | None] = mapped_column(String(100))  # optional: read this attr, not text
    value_regex: Mapped[str | None] = mapped_column(String(300))  # optional: capture-group regex for the number
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    unit: Mapped[str] = mapped_column(String(16), nullable=False, default="kg")  # mass unit for commodities
    market: Mapped[str | None] = mapped_column(String(100))  # market label / provenance
    enabled: Mapped[bool | None] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_status: Mapped[str | None] = mapped_column(String(255))  # honest last outcome string
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )

    source = relationship("Source")

    __table_args__ = (
        Index("ix_market_rule_source", "source_id"),
        Index("ix_market_rule_category", "category"),
        Index("ix_market_rule_symbol", "symbol"),
    )

    def __repr__(self) -> str:
        return f"<MarketExtractionRule({self.symbol} <- {self.selector!r} @ {self.url})>"


class KeywordFamilyOverride(Base):
    """A user's manual correction to keyword-family grouping (the "user disposes" rule).

    Families (src/analytics/families.py) merge surface variants automatically, but the
    user is the final arbiter. Each row pins one normalised surface form to a
    ``family_key``: forms sharing a key are forced into one family (a manual *merge*);
    a form whose key is its own normalised term is pinned standalone (a *split* out of
    an auto-family). Overrides are authoritative over the automatic rules and fully
    reversible — deleting the row restores automatic behaviour. We store the user's
    decision, never a rewrite of the underlying keyword rows.
    """

    __tablename__ = "keyword_family_overrides"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    normalized_term: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    family_key: Mapped[str] = mapped_column(String(255), nullable=False)  # forms sharing this key = one family
    canonical_label: Mapped[str | None] = mapped_column(String(255))  # preferred display label for the family
    kind: Mapped[str | None] = mapped_column(String(40))  # cached kind for display
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (Index("ix_kwfam_family_key", "family_key"),)

    def __repr__(self) -> str:
        return f"<KeywordFamilyOverride({self.normalized_term} -> {self.family_key})>"


class KeywordSuperGroup(Base):
    """A user-named umbrella above keyword *families* (a group-of-groups).

    Where a family collapses surface variants of one entity (``Trump`` / ``Trump's`` /
    ``Donald Trump``), a super-group lets the user gather several distinct families under
    one theme for sorting, discovery and mind-map clustering — e.g. "Russia–Ukraine war"
    over {Russia, Ukraine, Putin, Zelensky, sanctions}. It is pure user curation: we
    never auto-assign without the user, and membership is by the family's canonical
    *normalized term* (the stable key), so nothing in the keyword store is rewritten.
    """

    __tablename__ = "keyword_supergroups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    color: Mapped[str | None] = mapped_column(String(16))  # optional UI accent (hex)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    members = relationship(
        "KeywordSuperGroupMember", back_populates="supergroup", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<KeywordSuperGroup({self.name})>"


class KeywordSuperGroupMember(Base):
    """One member of a super-group — a FAMILY or a RING (the super-ring model).

    Default: a family by its canonical ``normalized_term`` (``ring_id`` NULL). When
    ``ring_id`` is set the member is a cross-language RING (concept), so the
    super-group spans languages — "rings of rings": keyword → family → ring →
    super-group. A ring member stores the ring id in BOTH ``ring_id`` (the marker +
    link) and ``normalized_term`` (so the unique (supergroup_id, normalized_term)
    key and the existing remove-by-key path keep working unchanged)."""

    __tablename__ = "keyword_supergroup_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    supergroup_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("keyword_supergroups.id", ondelete="CASCADE"), nullable=False
    )
    normalized_term: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    ring_id: Mapped[str | None] = mapped_column(String(64))  # set => this member is a RING (concept)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    supergroup = relationship("KeywordSuperGroup", back_populates="members")

    __table_args__ = (
        Index("ix_kwsg_member_unique", "supergroup_id", "normalized_term", unique=True),
    )

    def __repr__(self) -> str:
        kind = f"ring:{self.ring_id}" if self.ring_id else self.normalized_term
        return f"<KeywordSuperGroupMember(sg={self.supergroup_id} {kind})>"


class KeywordTag(Base):
    """A tag on a keyword along a named AXIS (Item AC, slice 1).

    Two orthogonal, optional, multi-valued axes: a semantic ``type`` (event /
    disease / technology / currency …) and a ``topic``/domain (politics / economy /
    health …). A tag is a LABELLED ASSERTION, never ground truth and never a score:
    ``source`` records who asserted it — a curated, dated BASELINE applied at index
    time, or the USER (authoritative + reversible). Nothing in the keyword store is
    rewritten; deleting a row removes the assertion. The baseline is bundled +
    local-only (configs/keyword_baseline/<lang>.yml); see src/analytics/baseline.py.
    """

    __tablename__ = "keyword_tags"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    keyword_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("keywords.id", ondelete="CASCADE"), nullable=False
    )
    axis: Mapped[str] = mapped_column(String(16), nullable=False)  # "type" | "topic"
    tag: Mapped[str] = mapped_column(String(64), nullable=False)  # "event" | "politics" | ...
    source: Mapped[str] = mapped_column(
        String(40), nullable=False, default="baseline"
    )  # "baseline" (curated, dated) | "user" (authoritative)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (
        Index("ix_keyword_tags_keyword_id", "keyword_id"),
        Index("ix_keyword_tags_axis_tag", "axis", "tag"),
        UniqueConstraint("keyword_id", "axis", "tag", "source", name="uq_keyword_tag"),
    )

    def __repr__(self) -> str:
        return f"<KeywordTag(kw={self.keyword_id} {self.axis}={self.tag} [{self.source}])>"


class KeywordTranslation(Base):
    """A TENTATIVE keyword translation produced by a local model — never the index.

    Q404 🔒 = a (2026-09-15, gate row K): the LLM fallback tier the 2026-06-19
    "Wikidata rings + LLM fallback" ruling created has until now lived only in
    ``src/ai_layer/translate.py``'s process-global cache — 5,000 entries lost on every
    restart, and carried by no backup. This is its durable home, and it rides the
    artifact.

    **ALWAYS ≈, NEVER THE TRUSTED INDEX.** A row here is one model's answer, recorded
    with the provenance needed to judge it (``model``, ``prompt_version``), not a fact
    about the language. The VERIFIED ring translation always wins;
    ``translate_keywords`` already skips any term a ring covers, and nothing in the
    keyword index reads this table. A reader that renders one of these owes the
    tentative tier label (Q403's three-tier ladder, brief ``S04-06``).

    **CROSS-CORPUS IDENTITY, STATED** (the 2026-08-03 owed-tables rule — a table whose
    identity the schema cannot answer must not have one invented silently). It is the
    FULL tuple ``(term, source_lang, target_lang, model, prompt_version)``, i.e. the
    ``stat_figures`` vintage shape rather than the "one current translation" shape.
    Two reasons, and the second is the load-bearing one: a different model or prompt
    version is a DIFFERENT measurement and collapsing them would silently pick a winner
    between two answers nobody compared; and with the full tuple the merge is a pure
    ``WHERE NOT EXISTS`` dedupe that can never overwrite a local row with a foreign
    one. A display surface that needs exactly one answer picks the newest
    ``created_at`` and says so — a rule at the read, where it is visible, rather than a
    deletion at the write, where it is not.

    **COLUMN NAMING.** The ruling names the columns "term, source lang, target lang,
    text, model, prompt version, created". They are here verbatim in substance;
    ``created`` is spelled ``created_at`` because every other table in this schema does
    and one exception is a thing every future reader has to remember. ``term`` is the
    NORMALISED source term (``equivalence._norm``: whitespace-collapsed, casefolded),
    matching the key ``src/ai_layer/translate.py``'s cache already uses, so the two
    cannot disagree about what "the same term" means.

    **WRITERS LIVE IN ``S04-06``** (the ladder slice), deliberately not here: this
    slice owns the table, the migration and the merge handler, so the format bump
    carries it and the writers land on a schema that already restores.
    """

    __tablename__ = "keyword_translations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    term: Mapped[str] = mapped_column(String(200), nullable=False)  # normalised source term
    source_lang: Mapped[str] = mapped_column(String(16), nullable=False)  # ISO-639, lowercase
    target_lang: Mapped[str] = mapped_column(String(16), nullable=False)  # ISO-639, lowercase
    text: Mapped[str] = mapped_column(Text, nullable=False)  # the tentative translation
    model: Mapped[str | None] = mapped_column(String(120))  # e.g. "granite4.1:3b"
    prompt_version: Mapped[str | None] = mapped_column(String(40))  # TRANSLATE_PROMPT_VERSION
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (
        # The identity above, as a constraint the SCHEMA states rather than a
        # convention a handler remembers.
        UniqueConstraint(
            "term", "source_lang", "target_lang", "model", "prompt_version",
            name="uq_keyword_translation",
        ),
        # ...AND THE SAME IDENTITY, NULL-SAFE. In SQLite a UNIQUE constraint treats
        # NULL as distinct from NULL, so the constraint above stops nothing at all when
        # `model` and `prompt_version` are unset -- and they are nullable by design.
        # MEASURED: two byte-identical `INSERT OR IGNORE`s with both NULL produced TWO
        # rows. That would have made the DB's declared identity disagree with the merge
        # handler's, which COALESCEs the same five columns, and handed `S04-06`'s writer
        # a footgun: the obvious idiom silently fails to be idempotent exactly when the
        # provenance is unrecorded. This expression index makes the schema enforce what
        # the constraint above only declares.
        Index(
            "uq_keyword_translation_nullsafe",
            sql_text("term"), sql_text("source_lang"), sql_text("target_lang"),
            sql_text("COALESCE(model,'')"), sql_text("COALESCE(prompt_version,'')"),
            unique=True,
        ),
        # The lookup every reader makes: "is there a tentative translation of this
        # term into this language?"
        Index("ix_keyword_translations_lookup", "term", "source_lang", "target_lang"),
    )

    def __repr__(self) -> str:
        return (
            f"<KeywordTranslation({self.source_lang}->{self.target_lang} "
            f"{self.term!r} ~= {self.text!r})>"
        )


class ArticleTitleTranslation(Base):
    """A TENTATIVE ``≈`` title (and one-line summary) for ONE article, from a local model.

    Q513 = b (2026-09-15, brief ``S05-08`` S2): article titles and summaries translated by
    the local LLM, ``≈``-marked, shown on hover and in lists when the AI coordinator is on,
    **never stored as the article**, opt-in. This table is that "never": the article row is
    never written, the keyword indexer never reads here, and a reader that renders a row
    owes the ``≈`` label and the model that wrote it.

    **THE SUMMARY IS OF THE OPENING, AND SAYS SO.** The model is shown the title and the
    first ``OPENING_CHARS`` characters of the article, not the whole text, so ``summary`` is
    a one-sentence gist of the article's opening. Every surface that shows it names that,
    because "a summary" read as "a summary of the whole article" would claim a reading the
    model never did.

    **IDENTITY:** ``(article_id, target_lang, model, prompt_version)`` -- the
    ``keyword_translations`` vintage shape for the same reason: a different model or
    prompt is a different measurement, and the reader picks the newest, at the read.
    ``model`` and ``prompt_version`` are NOT NULL here (the sweep always knows both), so
    the plain UNIQUE constraint is enough and no NULL-safe twin index is needed.

    **CARRIED BY A RESTORE** (R61, 2026-09-29, «12=b»: all deduced metadata rides backups with
    its provenance). Until then this table sat in ``_MERGE_NOT_CARRIED``; ``_merge_ai_layer``
    now merges it on the identity above, and a row that contradicts a local one is kept beside
    it in ``metadata_alternates`` rather than dropped.
    """

    __tablename__ = "article_title_translations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("articles.id", ondelete="CASCADE"), nullable=False
    )
    source_lang: Mapped[str] = mapped_column(String(16), nullable=False)
    target_lang: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str] = mapped_column(String(120), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(40), nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (
        UniqueConstraint(
            "article_id", "target_lang", "model", "prompt_version",
            name="uq_article_title_translation",
        ),
        Index("ix_article_title_translations_lookup", "target_lang", "article_id"),
    )

    def __repr__(self) -> str:
        return f"<ArticleTitleTranslation(article={self.article_id} ->{self.target_lang})>"


class ArticleMentionedPlace(Base):
    """A place DEDUCED from an article's text at ingest (T12, When×Where×Who).

    Lexical candidates with snippet provenance and the rule note — displayed
    as deduced, never promoted to fact. Event-place (from the text) is
    distinct from coverage origin (the source's country on mentions)."""

    __tablename__ = "article_mentioned_places"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("articles.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    country: Mapped[str | None] = mapped_column(CountryCode(8))  # ISO-2, lowercase
    kind: Mapped[str | None] = mapped_column(String(20))  # city | country
    mentions: Mapped[int] = mapped_column(Integer, default=1)
    snippet: Mapped[str | None] = mapped_column(String(400))
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    note: Mapped[str | None] = mapped_column(String(300))  # which rule decided
    extractor: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )

    __table_args__ = (
        Index("ix_amp_article_place", "article_id", "name", unique=True),
        Index("ix_amp_country", "country"),
    )


class ArticleEntity(Base):
    """A person or organization DEDUCED from an article's text at ingest
    (T12). The two classes are separate BY DESIGN (maintainer ruling): they
    answer different questions and anchor to space differently."""

    __tablename__ = "article_entities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("articles.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    entity_class: Mapped[str] = mapped_column(String(16), nullable=False)  # person | organization
    mentions: Mapped[int] = mapped_column(Integer, default=1)
    snippet: Mapped[str | None] = mapped_column(String(400))
    note: Mapped[str | None] = mapped_column(String(300))
    extractor: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )

    __table_args__ = (
        Index("ix_ae_article_name_class", "article_id", "name", "entity_class", unique=True),
        Index("ix_ae_class_name", "entity_class", "name"),
    )


class WikidataItem(Base):
    """ONE Wikidata item, as this machine last read it (Q724 = a, row C of the 0.5 gate).

    «Labels, descriptions and a claims subset (P31, P17, P625, P571…) per QID the corpus
    mentions, fetched at etiquette pace, cached locally.» This is the cache. It is written
    ONLY by ``src/entities/items.py``'s consented, rate-gated fetch (R8: <= 1 request per
    10 seconds) and read by everything that needs a name or a description for a QID -- the
    entity ladder (Q415), the Place card (Q818) and the name fallback (Q827).

    **THE CLAIMS ARE A SUBSET, AND THE SUBSET IS NAMED.** Only P31 (instance of), P17
    (country), P625 (coordinate location) and P571 (inception) are kept, the four the
    ruling names; the brief leaves every other claim to a later ruling, so the parser drops
    the rest at the door rather than storing what nobody decided to keep.

    **A MISSING ITEM IS A ROW, NOT AN ABSENCE.** Wikidata answers a deleted or merged-away
    id with ``missing``; that answer is recorded (``status="missing"``) so the fetch does
    not ask again on every pass, and so a surface can say "Wikidata has no such item"
    instead of the weaker "not fetched yet". A merged item's redirect is followed by the
    API, and the row keeps the id the corpus ASKED for, with ``resolved_qid`` naming the
    item that answered.

    JSON as TEXT, the house shape (``event_imports.sources``), so the table carries no
    dialect-specific type. CARRIED by a backup restore since 2026-09-30 (R71 b): an item the
    corpus lacks is added, and one it already holds with other values keeps its own while the
    backup's go to ``metadata_alternates`` (``_merge_places`` in ``src/backup/merge.py``). It
    is a cache of a public CC0 source, so a restore that left it behind would only cost the
    re-read at R8's rate -- carrying it saves that, it does not make the row authoritative.
    """

    __tablename__ = "wikidata_items"

    qid: Mapped[str] = mapped_column(String(16), primary_key=True)
    #: ``ok`` or ``missing`` -- Wikidata's own answer, never inferred.
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ok")
    #: The item that answered, when Wikidata followed a merge redirect. NULL otherwise.
    resolved_qid: Mapped[str | None] = mapped_column(String(16))
    labels_json: Mapped[str | None] = mapped_column(Text)  # {lang: label}, the 12 UI languages
    descriptions_json: Mapped[str | None] = mapped_column(Text)  # {lang: description}
    claims_json: Mapped[str | None] = mapped_column(Text)  # {"P31": [...], "P17": [...], ...}
    lastrevid: Mapped[int | None] = mapped_column(Integer)
    #: When THIS machine read it -- the item's ``as_of`` on every surface that shows it.
    fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<WikidataItem({self.qid} {self.status})>"


class Place(Base):
    """A place, keyed on its OpenStreetMap object (Q818 = a, row C of the 0.5 gate).

    «``Place(id = OSM type+id, qid, kind, admin path, names ×12, geometry ref, as_of)``
    with ``article_mentioned_places`` resolving into it.» The id is the OSM object as OSM
    writes it (``node/240109189``), so a Place exists only where the gazetteer knows its
    OSM object: a mentioned place the gazetteer cannot name an object for stays an
    unresolved mention, never a Place under an invented id.

    WHAT EACH COLUMN IS, AND WHAT IS NOT DECIDED HERE (S05-03 §6 leaves three things to the
    maintainer; each is a PROPOSED default, recorded in ``OPEN_QUEUE.md``):

    * ``kind`` is the OSM ``place=*`` value VERBATIM (``city``, ``town``, ``village`` …).
      No vocabulary is invented on top of OSM's own.
    * ``admin_path_json`` is a JSON list of Place ids, outermost first. Empty until the
      admin boundaries arrive (row D / S05-05); an empty path says "not known yet".
    * ``geometry_ref`` names where the geometry lives (``osm.db:node/…``) and is NULL until
      the OSM lane holds it (row D). ``lat``/``lon`` are the gazetteer's point.
    * This table lives in the CORPUS database, because the rows it resolves
      (``article_mentioned_places``) and its body Article live there.

    **NAMES ×12 (Q827 = a).** ``names_json`` holds ONLY OSM's ``name:xx`` tags; the Wikidata
    label is the fallback and is read from :class:`WikidataItem` at display time, so the
    two sources are never blended into one column that could not say which one spoke.

    **Q823 = a (2026-09-29): OSM DATA MAY LEAVE THE MACHINE, CREDITED.** A Place rides a
    backup restore (``_merge_places`` in ``src/backup/merge.py``) and every artifact that
    holds one carries «© OpenStreetMap contributors» and the ODbL 1.0 line
    (``src/backup/attribution.py``, ``OSM_DERIVED_TABLES``). A restore never changes a Place
    this corpus already has: the backup's other values wait in ``metadata_alternates``.
    """

    __tablename__ = "places"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # "node/123" | "way/…" | "relation/…"
    qid: Mapped[str | None] = mapped_column(String(16))
    kind: Mapped[str | None] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(200), nullable=False)  # OSM `name`, the local name
    names_json: Mapped[str | None] = mapped_column(Text)  # {lang: name}, OSM name:xx ONLY
    #: The gazetteer's own country code (ISO 3166-1 alpha-2, lowercase) -- the key the
    #: mention rows carry, so a resolution compares like with like.
    country: Mapped[str | None] = mapped_column(CountryCode(8))
    #: ISO 3166-1 alpha-3, from birth (Q312 = a), for display and the alpha-3 surfaces.
    country_alpha3: Mapped[str | None] = mapped_column(String(3))
    admin_path_json: Mapped[str | None] = mapped_column(Text)
    geometry_ref: Mapped[str | None] = mapped_column(String(64))
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    population: Mapped[int | None] = mapped_column(Integer)
    #: The gazetteer artifact's vintage, shown wherever the gazetteer resolved a place (Q805).
    gazetteer_vintage: Mapped[str | None] = mapped_column(String(32))
    #: The body Article (Q818: «its body = the Wikidata/Wikipedia description + its OSM
    #: metadata rendered as metadata»), indexed through the one ``index_article`` hook.
    article_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("articles.id", ondelete="SET NULL")
    )
    as_of: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (
        Index("ix_places_qid", "qid"),
        Index("ix_places_name_country", "name", "country"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Place({self.id} {self.name!r} qid={self.qid})>"


class ArticleIndexStamp(Base):
    """WHICH ENGINE, ON WHICH INPUTS, produced an article's derived rows (R24, 2026-09-24).

    Written by ``index_article`` in the SAME pass as the rows it certifies -- the
    mentions, sentiment, the top keyword and the When x Where x Who rows -- and deleted
    when a pass refreshes only part of them under a different engine or different inputs.
    A row therefore always states something TRUE: "engine E, applied to inputs I,
    produced these rows". It never has to be invalidated when an input changes later,
    because ``inputs`` records which inputs it was, and a reader compares.

    WHY IT EXISTS. A restore may CARRY an incoming article's derived rows instead of
    re-extracting them exactly when a local re-index would reproduce them, and that is a
    per-ARTICLE fact: a backup's manifest could only name the engine its exporter runs
    now, and an instance upgraded half-way through its life holds rows from several
    engines under one version string. See ``src/analytics/engine_identity.py`` for what
    ``engine`` and ``inputs`` are hashes of.

    WHY A SIDE TABLE AND NOT A COLUMN ON ``articles``. Both readers -- the restore looking
    for stamped incoming articles, and the re-index backlog counting what is still owed
    -- ask about many articles at once. A column appended to ``articles`` sits AFTER
    ``content`` in every row, and SQLite reaches it only by walking the article's overflow
    pages: on the 27.7 GB field corpus that is a full read of every article, through the
    SQLCipher codec, to learn one short string each. Here it is ~60 bytes a row. The
    same reasoning put ``source_id`` and ``language`` on ``keyword_mentions``.

    Absence is the uncertified state -- never indexed since this table existed, or a
    pass that mixed engines. A restore carries ONLY stamped rows, so an absent stamp
    costs a re-extraction and never a wrong keyword.
    """

    __tablename__ = "article_index_stamps"

    article_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("articles.id", ondelete="CASCADE"), primary_key=True
    )
    engine: Mapped[str] = mapped_column(String(40), nullable=False)
    inputs: Mapped[str] = mapped_column(String(40), nullable=False)
    stamped_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )
    #: R824 (row 405): the stage's hand-bumped version that wrote the rows; NULL on a stamp written before it (read through ``engine``).
    stage_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: R824: the import batch whose carry wrote this stamp; NULL when the rows were extracted on this machine.
    carried_from_batch: Mapped[int | None] = mapped_column(Integer, nullable=True)


class IndexEngine(Base):
    """What an engine id is a hash of (R824, row 405): one row per id this store has stamped, written by ``index_article`` beside the
    stamp. The components are the JSON ``engine_identity`` hashes, so a reader can recompute the id from them and trust nothing it
    cannot recompute. A restore reads the incoming store's rows to name WHICH component differs when a stamp is not this machine's;
    it never copies them. ``stage`` is ``kw`` (keywords and dates) or ``www`` (places and entities)."""

    __tablename__ = "index_engines"

    engine: Mapped[str] = mapped_column(String(40), primary_key=True)
    stage: Mapped[str] = mapped_column(String(8), nullable=False)
    components: Mapped[str] = mapped_column(Text, nullable=False)
    recorded_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )


class ArticleSampleCheck(Base):
    """An article whose analysis an import carried because a SAMPLE of its group matched here, not because its own engine is this
    machine's (row 1085, design C, R1041, R1054). One row per article and half (``kw``: keywords and dates; ``www``: places and
    entities). Its stamp says the same on its own (``carried_from_batch`` is minus the batch id), so no reader that skips this
    table takes the rows for analysed here. The background confirm re-analyses the article, replaces any row that differs and
    removes this one (R1055). Created empty and only where missing: no existing row is touched."""

    __tablename__ = "article_sample_checks"

    article_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("articles.id", ondelete="CASCADE"), primary_key=True
    )
    half: Mapped[str] = mapped_column(String(4), primary_key=True)
    batch_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The other engine's stamp, an opaque id (``e1-``/``w1-`` and 32 hex digits).
    engine_seen: Mapped[str] = mapped_column(String(40), nullable=False)
    #: The sample group's language code, ``unknown`` or ``other``.
    language: Mapped[str] = mapped_column(String(10), nullable=False)
    #: How many of the group's articles were re-analysed here and matched, and how many the group held.
    sampled: Mapped[int] = mapped_column(Integer, nullable=False)
    group_articles: Mapped[int] = mapped_column(Integer, nullable=False)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))


class ConflictDataset(Base):
    """Which UCDP release this library holds for one dataset, and where it came from (row 1149, 0.8 row A, S08-01 S1).

    One row per dataset (``ged``: UCDP's yearly final coding; ``candidate``: its monthly PRELIMINARY release). ``version`` is
    the release the readers show; :class:`ConflictEvent` rows of any other version are a load under way or one a crash left
    behind, and no reader sees them. A newer release replaces an older one only once it is fully read: the version flips here
    in one commit, then the old rows go (the coordinator's 2026-12-18 ruling on row 1149). ``origin`` says whether the
    file was fetched from ucdp.uu.se or imported from a file the person downloaded. ``attribution`` is UCDP's licence line,
    kept with the rows so every export that carries them carries it too."""

    __tablename__ = "conflict_datasets"

    dataset: Mapped[str] = mapped_column(String(16), primary_key=True)
    version: Mapped[str] = mapped_column(String(16), nullable=False)
    origin: Mapped[str] = mapped_column(String(8), nullable=False)  # "fetch" | "file"
    loaded_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    events: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: What the parse could not read, as counts (``ParseTally.as_dict``), JSON.
    tally_json: Mapped[str | None] = mapped_column(Text)
    #: The release this one replaced, and how many of its events went with it; NULL on a first load.
    replaced_version: Mapped[str | None] = mapped_column(String(16))
    replaced_events: Mapped[int | None] = mapped_column(Integer)
    attribution: Mapped[str] = mapped_column(Text, nullable=False)


class ConflictEvent(Base):
    """One UCDP event: an incident of organised violence as UCDP coded it (row 1149, S08-01 S1; parser ``src/conflict/ucdp.py``).

    A REPORT CODED BY ONE PROJECT under its published rules, never ground truth. Deaths are UCDP's low, best and high
    estimates, each NULL where the file gave none: a range, never one number (V1 §4.4), and a gap is never a zero.
    ``iso2`` is derived from UCDP's Gleditsch-Ward code (``src/conflict/gw.py``) and is NULL for a state that no longer
    exists or a code the table does not know. Only rows whose ``version`` is the one :class:`ConflictDataset` names are read."""

    __tablename__ = "conflict_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dataset: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[str] = mapped_column(String(16), nullable=False)
    event_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: UCDP's type of violence: 1 state-based, 2 non-state, 3 one-sided; NULL when the file gave another code.
    violence_type: Mapped[int | None] = mapped_column(Integer)
    conflict_id: Mapped[int | None] = mapped_column(Integer)
    conflict_name: Mapped[str | None] = mapped_column(String(300))
    dyad_name: Mapped[str | None] = mapped_column(String(300))
    side_a: Mapped[str | None] = mapped_column(String(300))
    side_b: Mapped[str | None] = mapped_column(String(300))
    country: Mapped[str | None] = mapped_column(String(120))
    country_gw: Mapped[int | None] = mapped_column(Integer)
    iso2: Mapped[str | None] = mapped_column(String(2))
    region: Mapped[str | None] = mapped_column(String(60))
    adm_1: Mapped[str | None] = mapped_column(String(200))
    adm_2: Mapped[str | None] = mapped_column(String(200))
    where_description: Mapped[str | None] = mapped_column(String(500))
    where_prec: Mapped[int | None] = mapped_column(Integer)
    event_clarity: Mapped[int | None] = mapped_column(Integer)
    date_start: Mapped[str | None] = mapped_column(String(10))
    date_end: Mapped[str | None] = mapped_column(String(10))
    date_prec: Mapped[int | None] = mapped_column(Integer)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    deaths_low: Mapped[int | None] = mapped_column(Integer)
    deaths_best: Mapped[int | None] = mapped_column(Integer)
    deaths_high: Mapped[int | None] = mapped_column(Integer)
    deaths_a: Mapped[int | None] = mapped_column(Integer)
    deaths_b: Mapped[int | None] = mapped_column(Integer)
    deaths_civilians: Mapped[int | None] = mapped_column(Integer)
    deaths_unknown: Mapped[int | None] = mapped_column(Integer)
    number_of_sources: Mapped[int | None] = mapped_column(Integer)
    #: UCDP's own note of the reports it coded from, cut to 500 characters.
    source_original: Mapped[str | None] = mapped_column(String(500))

    __table_args__ = (
        UniqueConstraint("dataset", "version", "event_id", name="uq_conflict_event"),
        # Covering for the dossier's per-country read (row 1150): the death and violence-type columns ride in the index.
        Index("ix_conflict_event_country_tally", "dataset", "version", "iso2", "date_start", "violence_type",
              "deaths_low", "deaths_best", "deaths_high"),
    )


class ScreeningPending(Base):
    """An imported article the junk screening has not reached yet (R827 R10, R830; row 408 PR 3).

    A restore writes one row per article it ADDS, in the working copy before the swap, so the corpus that goes live already says
    which of its articles are unscreened. A background worker drains the table after the import run: it judges each article with the
    same rules as before (``default_quarantine_candidates_batch``), stamps the junk (whose mentions leave the keyword counters, as
    the screening has always done) and removes the row, all in one commit per chunk. The counters themselves still include a pending
    article; a reader that serves them as an aggregate subtracts the pending share at query time
    (``pending_keyword_contributions``). The table is therefore also the worker's durable cursor: a stop, a crash or a
    later swap leaves the rows of every article not yet judged, and the next start drains them.

    A pending article stays readable and searchable (R827), but the aggregates leave it out, through the one slice in
    ``src/analytics/quarantine_scope.py`` (``not_counted``), and say "N articles not screened yet" until the table is empty.

    A side table, not a column on ``articles``, for the reason ``ArticleIndexStamp`` gives: the readers ask about many articles at
    once, and a column after ``content`` is reached only through the row's overflow pages. Never merged from another corpus: an
    incoming article is pending HERE because it is new here.
    """

    __tablename__ = "screening_pending"

    article_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("articles.id", ondelete="CASCADE"), primary_key=True
    )
    queued_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )


class ArticleWwwStamp(Base):
    """The WWW engine's twin of :class:`ArticleIndexStamp` (R415, 2026-11-04).

    Says which www engine (places + entities extraction), on which inputs (the raw
    content column and country), produced an article's mentioned-place and entity rows.
    A SEPARATE table, not a second row of ``article_index_stamps``: that table's key is
    the article, and the keyword stamp's reader must not have to filter by kind. Dates
    merge on their own path and are covered by the keyword stamp, not this one.

    Written by ``index_article`` only after the places + entities savepoint succeeded
    (an upsert, never a delete: the two writes land together, so a failed savepoint
    leaves the previous stamp true of the previous rows). Absence is the uncertified
    state, which costs a www re-extraction and never a wrong row.
    """

    __tablename__ = "article_www_stamps"

    article_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("articles.id", ondelete="CASCADE"), primary_key=True
    )
    engine: Mapped[str] = mapped_column(String(40), nullable=False)
    inputs: Mapped[str] = mapped_column(String(40), nullable=False)
    stamped_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )
    #: R824 (row 405): the stage's hand-bumped version that wrote the rows; NULL on a stamp written before it (read through ``engine``).
    stage_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: R824: the import batch whose carry wrote this stamp; NULL when the rows were extracted on this machine.
    carried_from_batch: Mapped[int | None] = mapped_column(Integer, nullable=True)


class CorpusSegment(Base):
    """One file of the split corpus (R826, row 409, stage 1): the REGISTRY of the segment files and the article-id
    range each one owns.

    STAGE 1 WRITES NOTHING ON ITS OWN. An empty table means one thing: the corpus is a single file, which is legacy
    segment 0 (``src/database/segments.py`` answers that without writing a row), so an existing corpus keeps working
    untouched (R826 g). A row is written only by :func:`src.database.segments.reserve_segment`, which nothing in the app
    calls yet.

    ``file_name`` NULL is the shared file itself (segment 0); any other value is an exact ``seg-<n>.db`` name in the
    corpus folder. ``state``: ``reserved`` (the range is committed here, the file is not proven yet), ``open``,
    ``closed``, ``abandoned`` (a reservation whose segment never committed; its range is never given out again).
    ``id_hi`` NULL means the range is open-ended, which only segment 0 may be. The registry is never erase evidence by
    itself (R826 e)."""

    __tablename__ = "corpus_segments"

    seg_no: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    file_name: Mapped[str | None] = mapped_column(String(32), nullable=True, unique=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    id_lo: Mapped[int] = mapped_column(Integer, nullable=False)
    id_hi: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    state_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: R826 stage 3a: the generation the segment file last recorded when opened for writing (raised in the file first,
    #: then here). NULL: none recorded yet, never compared. A file older than this is refused as an older copy.
    generation: Mapped[int | None] = mapped_column(Integer, nullable=True)


class CorpusIdCounter(Base):
    """The one counter the split corpus's article-id ranges are given out from (R826 Q3). At most one row
    (``id`` = 1). ``next_id`` only ever grows: a range is reserved and COMMITTED here before any segment uses it, so a
    crash can waste ids and never reuse them."""

    __tablename__ = "corpus_id_counter"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    next_id: Mapped[int] = mapped_column(Integer, nullable=False)


class HazardEventDetail(Base):
    """Provider-ASSERTED event metadata for a hazard ingested as an Article
    (2026-07-24 field-feedback Session A §6, ruled: hazards ingest AS Articles).

    The TWO-CLASS discipline, the other way round from :class:`ArticleMentionedPlace`/
    :class:`ArticleEntity` (which are DEDUCED from text): magnitude/coordinates/
    severity here are exactly what the provider (USGS/GDACS) published for this
    event -- an ASSERTED fact, never inferred, never a score. One row per Article
    (the linked-layer pattern, mirroring LawRevisionSummary/ArticleAnalysis);
    ``event_id`` + ``provider`` are the provider's own dedup key (kept alongside
    the Article's canonical_url, which already encodes both, for a cheap lookup
    without parsing the URL).
    """

    __tablename__ = "hazard_event_details"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("articles.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    provider: Mapped[str] = mapped_column(String(20), nullable=False)  # "usgs" | "gdacs"
    event_id: Mapped[str] = mapped_column(String(120), nullable=False)
    event_type: Mapped[str | None] = mapped_column(String(40))  # earthquake | cyclone | flood | ...
    severity: Mapped[str | None] = mapped_column(String(20))  # the PROVIDER's own tier
    magnitude: Mapped[float | None] = mapped_column(Float)  # None when the provider states none
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    place: Mapped[str | None] = mapped_column(String(300))
    event_time: Mapped[datetime | None] = mapped_column(DateTime)  # the provider's own timestamp
    source_url: Mapped[str | None] = mapped_column(String(1000))
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )

    article = relationship("Article", backref=backref("hazard_detail", uselist=False))

    __table_args__ = (
        Index("ix_hazard_detail_provider_event", "provider", "event_id", unique=True),
    )

    def __repr__(self) -> str:
        return f"<HazardEventDetail(article_id={self.article_id}, provider='{self.provider}')>"


class KeywordMention(Base):
    """One article's mention of a keyword/entity, with context + denormalised facets.

    The foundation of keyword analytics. One row per (article, keyword): ``count``
    is how many times the term occurs in that article and ``first_offset`` points
    at the first occurrence so the surrounding sentence can be reconstructed from
    ``Article.content`` on read (we store offsets, not snippets, to stay lean).

    ``observed_on`` (the article's publish/ingest date), ``country`` and ``city``
    are denormalised from the article's source so trend, map and per-region
    queries are a single indexed scan instead of a multi-join. ``extractor``
    records how the keyword was found (provenance).
    """

    __tablename__ = "keyword_mentions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    keyword_id: Mapped[int] = mapped_column(Integer, ForeignKey("keywords.id", ondelete="CASCADE"), nullable=False)
    article_id: Mapped[int] = mapped_column(Integer, ForeignKey("articles.id", ondelete="CASCADE"), nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    first_offset: Mapped[int | None] = mapped_column(Integer)  # char offset in Article.content
    observed_on: Mapped[date | None] = mapped_column(Date, index=True)  # denormalised article date (for trends)
    country: Mapped[str | None] = mapped_column(CountryCode(8))  # denormalised source country (for the map)
    city: Mapped[str | None] = mapped_column(String(120))  # denormalised source city, when known
    # THE ARTICLE'S LANGUAGE, DENORMALISED PER MENTION (Q414 = a, 2026-09-15, gate row M).
    # Stored NORMALISED (``managed.normalize_lang``: "en-US" -> "en") while
    # ``Article.language`` keeps the raw ``<html lang>`` value, because every consumer of
    # this column compares it against a bare code and the recorded language-equilibrium
    # defect is exactly what happens when one side is normalised and the other is not:
    # en / en-US / en_us became three languages to a lever that then compared ONE
    # spelling's share against the whole target. The raw form is never lost -- it is one
    # join away, on the article.
    #
    # THE CARDINALITY CHECK, because the ledger requires it before a column is added
    # (the per-mention revid entry: "count how many rows would hold the same value for
    # one entity; if the answer is 'all of them', the column is on the wrong table").
    # Run here, the answer IS "all of them": one indexing pass reads one article in one
    # language, so every mention row from that pass carries the same code. The column is
    # kept anyway, for the same measured reason the four columns above it exist --
    # ``observed_on``, ``country``, ``city`` and ``source_id`` are all article-level facts
    # copied per mention, because the alternative is the recorded SQLCipher codec trap:
    # joining keyword_mentions -> articles for ONE small column drags whole ~35 KB article
    # rows through the codec (measured ~26 s of a 32 s wall), which is why
    # ``reconcile_keyword_language`` already builds an article-language map in PYTHON
    # rather than asking SQL for the join. This column is that map, materialised.
    # So the check's verdict is "redundant, deliberately, exactly like its four
    # neighbours" rather than "on the wrong table".
    #
    # NULL is honest: a mention written before this column existed, or one whose article
    # carries no language at all, has never been measured. It is NOT "unknown language"
    # dressed as a value, and the majority derivation below skips it rather than counting
    # it as a vote.
    language: Mapped[str | None] = mapped_column(String(10))
    # Denormalised source id (like observed_on/country) so per-SOURCE analytics (the
    # flood/bury concentration card #4) avoid the keyword_mentions->articles decrypt trap.
    # Populated forward at index time; a re-index fills it for an existing corpus (no heavy
    # boot backfill over millions of rows). Indexed for the GROUP BY source_id scan.
    source_id: Mapped[int | None] = mapped_column(Integer, index=True)
    extractor: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    keyword = relationship("Keyword")
    article = relationship("Article")

    __table_args__ = (
        # One mention row per article+keyword; re-indexing updates it in place.
        Index("ix_mention_keyword_article", "keyword_id", "article_id", unique=True),
        Index("ix_mention_keyword_date", "keyword_id", "observed_on"),
        Index("ix_mention_country", "country"),
        Index("ix_mention_article", "article_id"),
        # Covering index for the corpus-wide keyword aggregations (diagnostics
        # export, insights rankings): SUM(count)/COUNT(DISTINCT article_id)/
        # MIN-MAX(observed_on) GROUP BY keyword_id become index-only scans —
        # without it every mention row costs a table page read (a decrypt
        # each, under SQLCipher). Also in maintenance.HOT_INDEXES (boot
        # self-heal) and migration e2f3a4b5c6d7.
        Index("ix_mention_covering", "keyword_id", "article_id", "count", "observed_on"),
        # Covering index for the TIME-WINDOWED trending aggregation (the #1 perf
        # hotspot: /api/insights/trending-windows, polled from Home — ~20s idle /
        # ~98s under load on a 2.4M-mention corpus). `trending()._counts` runs
        # `SELECT keyword_id, SUM(count) WHERE observed_on IN [lo,hi) GROUP BY
        # keyword_id`; the keyword_id-leading covering index above can't serve an
        # observed_on RANGE, and the plain observed_on index forces a heap page
        # read (a SQLCipher decrypt) per in-range row. Leading with observed_on +
        # carrying keyword_id, count makes it an index-only ("USING COVERING
        # INDEX") range scan. Counters are corpus-wide; the per-day trend window
        # needs THIS. Also in maintenance.HOT_INDEXES + migration b4c5d6e7f8a9.
        Index("ix_mention_date_keyword", "observed_on", "keyword_id", "count"),
        # Covering index for the PER-ARTICLE top-keyword reads (Feed ruling 10: each post
        # shows its own top three; Articles tab: the full tied set for the visible rows).
        # Both are `SELECT keyword_id, count WHERE article_id IN (...) ORDER BY count DESC`
        # over one PAGE of articles. ix_mention_article finds the rows by article_id but
        # then reads the heap page for `count` and `keyword_id` -- a SQLCipher decrypt per
        # mention row, and an article carries tens of them, so a 20-row page costs hundreds
        # of decrypts. Carrying both columns makes it index-only. This is also what keeps
        # the Feed off the keyword_mentions -> articles join the recorded codec trap names.
        # Mirrored in migration 3f9c17ab42de + maintenance.HOT_INDEXES.
        Index("ix_mention_article_count", "article_id", "count", "keyword_id"),
        # The columnar rollup's FULL build streams every mention in (created_at, id)
        # order -- created_at because the single-writer gate makes it monotonic and
        # reuse-immune, which a rowid is not (see build_keyword_daily's PR-D / W2
        # correction). Without this index that ordered keyset was a bare
        # `SCAN keyword_mentions` PLUS a `USE TEMP B-TREE FOR ORDER BY` **per 50k
        # batch** -- EXPLAIN-confirmed, and the reason a full rebuild cost 109-194 s
        # a batch over 187 batches in the field. NOTE the index alone fixes nothing:
        # the old predicate wrapped the column in COALESCE(created_at, epoch), and an
        # expression is not indexable -- measured, the plan was unchanged. The query
        # had to lose the COALESCE (a NULL-created_at phase is streamed separately)
        # for this to be reachable at all. Mirrored in maintenance.HOT_INDEXES +
        # migration a8cbf5556b39.
        Index("ix_mention_created_id", "created_at", "id"),
    )

    def __repr__(self) -> str:
        return f"<KeywordMention(kw={self.keyword_id} art={self.article_id} x{self.count})>"


class KeywordDayCount(Base):
    """``SUM(keyword_mentions.count)`` per (day, keyword): the Home trends' windows read from here instead of from every
    mention (R623, R625; ``src/analytics/day_counts.py``). DERIVED and exact: a day is always written WHOLE from
    ``ix_mention_date_keyword`` (never by adding deltas), so a day that changed is recomputed, not adjusted. Which days changed
    comes from :class:`KeywordDayDirty` (the delete and update triggers) and from the mention ids above
    :class:`KeywordDayState`'s watermark (new rows; no insert trigger, R625). Counts only, never a score."""

    __tablename__ = "keyword_day_counts"
    __table_args__ = ({"sqlite_with_rowid": False},)

    observed_on: Mapped[date] = mapped_column(Date, primary_key=True)
    keyword_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mentions: Mapped[int] = mapped_column(Integer, nullable=False)


class KeywordDayDirty(Base):
    """The days whose mentions were deleted or changed in place since their counts were written (R625). Written by the triggers
    of ``day_counts.TRIGGERS`` (which also see a foreign-key cascade and a keyword fold); emptied day by day as the days are
    recomputed. A day listed here is never served from :class:`KeywordDayCount`."""

    __tablename__ = "keyword_day_dirty"
    __table_args__ = ({"sqlite_with_rowid": False},)

    observed_on: Mapped[date] = mapped_column(Date, primary_key=True)


class KeywordDayState(Base):
    """The one row (``id = 1``) that says how far :class:`KeywordDayCount` can be trusted (R625).

    ``complete``: every day was written by a build that finished. ``built_epoch``: the corpus epoch that build started at (a
    different epoch now means a full rebuild). ``watermark``: every mention with an id at or below it is in the counts, unless
    its day is dirty. ``reuse_floor``: the lowest id of a mention deleted from the TOP of the table since then (SQLite gives
    such an id out again, so a new row can land at or below the watermark; the delete trigger records it). ``floor_gen``: counts
    those deletes, so a fold clears the floor only when none ran while it worked. ``cursor``: the last day a build wrote, so a
    stopped build resumes there."""

    __tablename__ = "keyword_day_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    complete: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    built_epoch: Mapped[int | None] = mapped_column(Integer)
    watermark: Mapped[int | None] = mapped_column(Integer)
    reuse_floor: Mapped[int | None] = mapped_column(Integer)
    floor_gen: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    cursor: Mapped[date | None] = mapped_column(Date)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    built_at: Mapped[datetime | None] = mapped_column(DateTime)


class AiKeyword(Base):
    """AI-DERIVED keywords/entities — a labelled, UNRELIABLE lens, NEVER the trusted index.

    Maintainer ruling 2026-06-18 (REVERSES the earlier separate-database design): AI
    analytics live in their OWN tables in the MAIN database — not a separate file — for
    seamless UI integration + fast corpus-wide selection (a real indexed JOIN on
    ``article_id``). The integrity guarantee is preserved BY CONSTRUCTION, not by physical
    separation:
      * this is its OWN table, never the trusted ``keywords`` / ``keyword_mentions``;
      * the rule-based keyword index reads ONLY ``articles.content`` and NEVER this table
        (enforced by tests/test_ai_layer.py) — so AI output can never be confused with, or
        joined into, rule-based fact;
      * every row carries its model provenance; there is NO score column (honesty);
      * ``confirmed`` curates the lens IN PLACE — a confirmed row stays AI-derived, it never
        crosses into the trusted tables.
    Always surfaced in the UI as "AI-derived · unreliable" (the two-class convention).
    """

    __tablename__ = "ai_keyword"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # A REAL FK now (same database): referential integrity + cascade cleanup + the
    # indexed JOIN that makes corpus-wide AI-signal selection fast.
    article_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("articles.id", ondelete="CASCADE"), nullable=False
    )
    term: Mapped[str] = mapped_column(String(300), nullable=False)
    # The kind of AI analytic: keyword | entity | claim | dedup | perception (extensible).
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="keyword")
    language: Mapped[str | None] = mapped_column(String(16))
    # Provenance: which local model produced this, under which prompt version.
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str | None] = mapped_column(String(64))
    # Confirm-within-the-lens: default unconfirmed. A confirmed row STAYS AI-derived.
    confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Optional free-text evidence (e.g. the snippet the model drew the term from).
    evidence: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    article = relationship("Article")

    __table_args__ = (
        Index("ix_ai_keyword_article_kind", "article_id", "kind"),
        Index("ix_ai_keyword_term", "term"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"<AiKeyword {self.kind} {self.term!r} a={self.article_id}>"


class AiCustomPrompt(Base):
    """A user-defined AI extractor — a managed-list prompt producing TYPED AI metadata
    (maintainer ask 2026-06-18). Conceptually an extension of the built-in who/where/when
    extractors: each custom prompt declares an ``output_kind`` (the metadata TYPE, e.g.
    "figure", "statute", "quote") and its results are stored as ``AiKeyword`` rows of that
    kind — the UNIFIED, prompt-related AI-metadata store, labelled "AI-derived · unreliable"
    like the rest. These rows are config/definitions (no AI output lives here); a prompt runs
    on demand and/or — per ``run_on_ingest`` — automatically at ingest. The trusted rule-based
    index is never involved.
    """

    __tablename__ = "ai_custom_prompt"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    label: Mapped[str] = mapped_column(String(80), nullable=False)
    # The metadata TYPE this prompt produces (becomes the AiKeyword.kind of its results).
    output_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    prompt_text: Mapped[str] = mapped_column(Text, nullable=False)
    # Per-prompt run toggle (maintainer choice "both"): also run automatically at ingest.
    run_on_ingest: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"<AiCustomPrompt {self.label!r} kind={self.output_kind}>"


class SourceCandidate(Base):
    """A machine-suggested source awaiting the operator's decision (RM-19, WP5).

    Discovery is transparent by construction: every candidate records WHICH
    offline channel suggested it and the evidence (as JSON text), is clearly
    distinct from curated sources, and does nothing until the operator promotes
    it -- and even promotion creates a DISABLED Source the operator must enable.
    Statuses: candidate -> promoted | dismissed.
    """

    __tablename__ = "source_candidates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    domain: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    suggested_name: Mapped[str | None] = mapped_column(String(200))
    channel: Mapped[str] = mapped_column(String(30), nullable=False)  # citation | catalog
    evidence: Mapped[str | None] = mapped_column(Text)  # JSON: the channel's reasoning
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="candidate")
    first_seen: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )
    last_seen: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )

    __table_args__ = (
        Index("idx_source_candidate_status", "status"),
        Index("idx_source_candidate_channel", "channel"),
    )

    def __repr__(self) -> str:
        return f"<SourceCandidate(domain={self.domain!r}, channel={self.channel!r}, status={self.status!r})>"


class FeedProposal(Base):
    """A feed address PROPOSED for a feed-less source, awaiting the operator's click (row 463, R852).

    Found without a request of its own: ``crawl_page`` = a ``<link rel="alternate">`` feed link on a start page the crawl
    supplement had already fetched for its own walk, read in memory and never stored. A proposal changes nothing: the address is not fetched, probed or validated until the
    operator accepts it, which sets the source's ``rss_url`` and lets the normal collection read it under the consent and
    transport in force. Statuses: proposed -> accepted | dismissed (a dismissed address is never proposed again).
    Counted apart from sources and from discovery candidates (R773).
    """

    __tablename__ = "feed_proposals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(Integer, ForeignKey("sources.id", ondelete="CASCADE"), nullable=False)
    url: Mapped[str] = mapped_column(String(500), nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    origin: Mapped[str] = mapped_column(String(20), nullable=False)  # crawl_page (the one way found today)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="proposed")
    found_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (
        UniqueConstraint("source_id", "url", name="uq_feed_proposal_source_url"),
        Index("idx_feed_proposal_status", "status"),
    )

    def __repr__(self) -> str:
        return f"<FeedProposal(source_id={self.source_id}, origin={self.origin!r}, status={self.status!r})>"


class WikiPage(Base):
    """A tracked Wikipedia page in one language edition (e.g. en, fr, ar).

    Editions are per-*language*, not per-country (mapped to countries only in the
    UI). We keep ONE full-text baseline snapshot per page (``baseline_text``,
    compressed) taken when tracking starts; everything after is stored as per-edit
    diffs on :class:`WikiRevision`, so cosmetic edits cost almost nothing and the
    store scales with edit activity, not article size.
    """

    __tablename__ = "wiki_pages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    wiki: Mapped[str] = mapped_column(String(16), nullable=False)  # language edition code, e.g. "en"
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    pageid: Mapped[int | None] = mapped_column(Integer)  # MediaWiki page id
    watched: Mapped[bool | None] = mapped_column(Boolean, default=True)
    category: Mapped[str | None] = mapped_column(String(255))  # optional grouping (e.g. a watchlist name)
    baseline_revid: Mapped[int | None] = mapped_column(Integer)  # revid the baseline_text corresponds to
    baseline_text: Mapped[str | None] = mapped_column(CompressedText)  # one full snapshot; later versions = baseline + diffs
    last_revid: Mapped[int | None] = mapped_column(Integer)  # newest revid we have stored
    # The LATEST full text (maintainer-ruled 2026-06-12: the article shown is
    # always the newest version, with the change history beneath). Refreshed by
    # the tracker when new revisions land; the revid it corresponds to travels
    # with it so the UI can say exactly which version the user is reading.
    latest_text: Mapped[str | None] = mapped_column(CompressedText)
    latest_text_revid: Mapped[int | None] = mapped_column(Integer)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    # The wiki's own verdict on the title (live test 2026-06-10): True = the page
    # does not exist (typo / renamed / deleted) — surfaced loudly, never silent.
    missing: Mapped[bool | None] = mapped_column(Boolean)
    # The article's REAL Wikipedia categories (JSON list of strings) — fetched at
    # baseline for classification/filtering; distinct from the operator's own
    # `category` watchlist label above.
    wiki_categories: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    revisions = relationship("WikiRevision", back_populates="page", cascade="all, delete-orphan")

    __table_args__ = (
        Index("ix_wikipage_wiki_title", "wiki", "title", unique=True),
        Index("ix_wikipage_watched", "watched"),
        Index("ix_wikipage_category", "category"),
    )

    def __repr__(self) -> str:
        return f"<WikiPage({self.wiki}:{self.title})>"


class WikiRevision(Base):
    """One stored edit (revision) of a tracked page: a delta, not a re-copy.

    Holds the edit's metadata (editor, comment, flags, byte delta), the **diff**
    (added/removed text, compressed) rather than the whole new article, optional
    ORES model scores (a labelled-by-ORES assertion, with provenance), and the
    honest large-edit flag + reasons computed at ingest. Any historical full text
    is reconstructable by replaying diffs from the page baseline.
    """

    __tablename__ = "wiki_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    page_id: Mapped[int] = mapped_column(Integer, ForeignKey("wiki_pages.id", ondelete="CASCADE"), nullable=False)
    revid: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_revid: Mapped[int | None] = mapped_column(Integer)
    timestamp: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    editor: Mapped[str | None] = mapped_column(String(255))
    editor_anon: Mapped[bool | None] = mapped_column(Boolean, default=False)
    comment: Mapped[str | None] = mapped_column(Text)
    size: Mapped[int | None] = mapped_column(Integer)  # new article size in bytes
    delta_bytes: Mapped[int | None] = mapped_column(Integer)  # size - parent size (signed)
    tags: Mapped[str | None] = mapped_column(String(500))  # MediaWiki change tags, comma-separated
    minor: Mapped[bool | None] = mapped_column(Boolean, default=False)
    bot: Mapped[bool | None] = mapped_column(Boolean, default=False)
    diff: Mapped[str | None] = mapped_column(CompressedText)  # added/removed text for this edit
    # The revision's FULL TEXT (maintainer-agreed 2026-06-12, the storage
    # ruling for the living-source engine): exact, locally-materializable
    # versions — analytics can anchor to the precise text a revid had.
    # Compressed; storage grows with edit activity, and the UI SAYS so.
    full_text: Mapped[str | None] = mapped_column(CompressedText)

    # ORES (Wikimedia) model scores -- attributed, optional enrichment.
    ores_damaging: Mapped[float | None] = mapped_column(Float)
    ores_goodfaith: Mapped[float | None] = mapped_column(Float)
    ores_provenance: Mapped[str | None] = mapped_column(String(80))

    # Honest large-edit detection computed at ingest.
    flagged: Mapped[bool | None] = mapped_column(Boolean, default=False)
    flag_reasons: Mapped[str | None] = mapped_column(String(500))  # comma-separated reason codes
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    page = relationship("WikiPage", back_populates="revisions")

    __table_args__ = (
        Index("ix_wikirev_page_revid", "page_id", "revid", unique=True),
        Index("ix_wikirev_page_time", "page_id", "timestamp"),
        Index("ix_wikirev_flagged", "flagged"),
    )

    def __repr__(self) -> str:
        return f"<WikiRevision(page={self.page_id} rev={self.revid} d={self.delta_bytes})>"


class LawDocument(Base):
    """A tracked legal document (statute / gazette / IP record) from any jurisdiction.

    The world-law vertical (FUTURE_DEVELOPMENTS §5) reuses the Wikipedia change-tracking
    pattern almost wholesale: a legal document is a tracked source whose *edits are the
    data*. We keep ONE compressed baseline snapshot taken when tracking starts; every
    later change is stored as a per-revision diff on :class:`LawRevision`, so the store
    scales with amendment activity, not document size.

    A research *mirror*, never the authoritative source: ``official_url`` always links
    back to the official gazette, and ``consolidated`` records whether the text is a
    point-in-time consolidation or a raw fetch (honest about what we have).
    """

    __tablename__ = "law_documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    jurisdiction: Mapped[str] = mapped_column(CountryCode(8), nullable=False)  # ISO-ish code: uk, eu, fr, us, int…
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    url: Mapped[str] = mapped_column(String(1000), nullable=False)  # the page we fetch (consolidated text)
    official_url: Mapped[str | None] = mapped_column(String(1000))  # canonical official link (may equal url)
    category: Mapped[str | None] = mapped_column(String(40), default="legislation")  # legislation|gazette|ip|case-law
    consolidated: Mapped[bool | None] = mapped_column(Boolean, default=False)  # point-in-time consolidation vs raw fetch
    watched: Mapped[bool | None] = mapped_column(Boolean, default=True)
    baseline_text: Mapped[str | None] = mapped_column(CompressedText)  # one full snapshot; later = baseline + diffs
    baseline_hash: Mapped[str | None] = mapped_column(String(64))
    # The materialised NEWEST text (mirrors WikiPage.latest_text) so the CURRENT law is shown
    # without replaying diffs; latest_text_revid points at the LawRevision it corresponds to.
    # Versioned-sources ruling: a law is an Article + a linked revision/audit trail. Additive.
    latest_text: Mapped[str | None] = mapped_column(CompressedText)
    latest_text_revid: Mapped[int | None] = mapped_column(Integer)
    last_hash: Mapped[str | None] = mapped_column(String(64))  # content hash at last successful fetch
    last_size: Mapped[int | None] = mapped_column(Integer)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_status: Mapped[str | None] = mapped_column(String(255))  # honest last outcome (ok / fetch error / …)
    # S4b (the Cambodia fix, law-vertical brief 2026-07-17): the catalog carries the
    # document's OWN ASSERTED language/country (a French-language Cambodian code, an
    # English-language India Code…), but registration used to drop it, so the corpus
    # Article got no language -> wrong stoplist, no language facet. Additive, nullable:
    # a document the catalog never states a language for stays honestly None, never
    # guessed from the jurisdiction (uk/us are English, eu is multilingual, many
    # jurisdictions are ambiguous).
    language: Mapped[str | None] = mapped_column(String(8))
    country: Mapped[str | None] = mapped_column(CountryCode(8))
    # L0 defect 3 (Q917): the CLML adapter reads three independent dates and, until this
    # column existed, `track.py` used only `parsed.text` and dropped all three -- so the
    # reader showed the day we captured a 2018 Act as the only date it had. `enacted_on`
    # is the one that belongs to the DOCUMENT (when the legislature made it): it does not
    # change between consolidations, so a per-revision copy would be N copies of one fact.
    # The version-level date (`valid_on`) lives on LawRevision, and the third
    # (`retrieved_on`) is LawRevision.observed_at, already stored -- see the note there.
    # FILL-A-NULL, never overwrite: a later parse that states a DIFFERENT enactment date
    # is a disagreement between two readings, and picking the newer one silently would
    # re-date a statute. As a date string exactly as the document stated it, never parsed
    # into a datetime, because a partial date ("2018") is a real thing a document states.
    enacted_on: Mapped[str | None] = mapped_column(String(32))
    # The stable link into `law.db`'s `law_document_meta.lane_key` -- the document's
    # identity group, translation provenance and licence. Minted once, never reused,
    # and a string for the reason the sibling column on LawRevision states.
    lane_key: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    revisions = relationship("LawRevision", back_populates="document", cascade="all, delete-orphan")

    __table_args__ = (
        Index("ix_lawdoc_jurisdiction_url", "jurisdiction", "url", unique=True),
        Index("ix_lawdoc_watched", "watched"),
        Index("ix_lawdoc_category", "category"),
    )

    def __repr__(self) -> str:
        return f"<LawDocument({self.jurisdiction}:{self.title[:40]})>"


class LawRevision(Base):
    """One observed change of a tracked legal document: a delta, not a re-copy.

    Holds the change's metadata (observed time, content hash, byte delta), the **diff**
    (added/removed text, compressed) rather than the whole new document, and the honest
    large-change flag + reasons computed at ingest (reusing the wiki flagging thresholds).
    """

    __tablename__ = "law_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("law_documents.id", ondelete="CASCADE"), nullable=False
    )
    observed_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    size: Mapped[int | None] = mapped_column(Integer)
    delta_bytes: Mapped[int | None] = mapped_column(Integer)  # size - previous size (signed)
    diff: Mapped[str | None] = mapped_column(CompressedText)  # added/removed text for this change
    # The FULL text at this revision (mirrors WikiRevision.full_text) so ANY past version is
    # reconstructable locally, not just from a lossy capped diff. Additive, nullable.
    full_text: Mapped[str | None] = mapped_column(CompressedText)
    flagged: Mapped[bool | None] = mapped_column(Boolean, default=False)
    flag_reasons: Mapped[str | None] = mapped_column(String(500))
    # L0 defect 2 (Q917): "diffs run against the previous revision (the baseline diff kept
    # as a derived view)". Until these columns existed both `diff` and `delta_bytes` were
    # anchored on the IMMUTABLE BASELINE, so a document that grew 100 bytes per amendment
    # reported +100, +200, +300 -- a cumulative figure printed on a row that reads as one
    # amendment, and a large-change flag that fires forever once a document has drifted far
    # from its first capture.
    #
    # THE COLUMNS EXIST BECAUSE THE MEANING CHANGED AND THE OLD ROWS ARE STILL THERE. A
    # store that predates this carries baseline-anchored rows, and a history that silently
    # mixes two quantities is the one-key-two-meanings defect this ledger names repeatedly.
    # So each row says which anchor it used:
    #   diff_basis = "previous" -> `diff`/`delta_bytes` measure this revision against
    #                              `diff_base_revision_id`;
    #   diff_basis = "baseline" -> measured against the document's immutable baseline,
    #                              because the previous revision carries no stored
    #                              full_text to measure against (a legacy row, or a
    #                              revision recorded before `full_text` shipped);
    #   diff_basis IS NULL      -> recorded before the basis was tracked. NOT a synonym for
    #                              "baseline": it means nobody wrote it down, and the
    #                              reading happens to be baseline-anchored.
    # `diff_base_revision_id` is a plain integer naming a row in this same table. It is not
    # a ForeignKey deliberately: a revision may legitimately be deleted (cascade from its
    # document) while a sibling still names it, and a dangling anchor must read as an
    # honest gap rather than block the delete.
    diff_basis: Mapped[str | None] = mapped_column(String(16))
    diff_base_revision_id: Mapped[int | None] = mapped_column(Integer)
    # The point in time this consolidated text represents, exactly as the document stated
    # it (Q905's `valid_from` half; Q917's second persisted date). A version-level fact --
    # a re-consolidation changes it while the enactment date does not -- so it lives here
    # and not on the document. There is NO fallback to `observed_at`: falling back is how a
    # capture date becomes a consolidation date, which is the defect the adapter's own date
    # discipline was written to prevent.
    #
    # THE THIRD DATE (`retrieved_on`) IS `observed_at`, ABOVE, AND GETS NO COLUMN. Both are
    # set from the same `now` in one call of `track_document`, so a second column would be
    # two records of one fact -- the shape that produced the S04-13 per-host stamp defect.
    # The API composes `retrieved_on` from `observed_at` and names that basis.
    valid_on: Mapped[str | None] = mapped_column(String(32))
    # HOW `valid_on` WAS DETERMINED (Q905 = a's second clause: "an observed snapshot
    # without official dating becomes a version dated by observation and labelled so").
    # It sits HERE, beside the date it qualifies, rather than in `law.db` with the rest
    # of the new model, because a reader that can fetch the date without its label is a
    # reader that will eventually print an observation date as a consolidation date --
    # which is the exact fabrication this ruling exists to prevent. A value and the
    # method that produced it are one fact.
    #
    #   "official" -> the source stated the date; `valid_on` IS that date.
    #   "observed" -> the source stated none. The version is placed at `observed_at`,
    #                 `valid_on` stays NULL, and every surface must SAY it was dated by
    #                 observation (the string ships x12).
    #   NULL       -> recorded before the label existed. Not a synonym for either.
    valid_on_dating: Mapped[str | None] = mapped_column(String(16))
    # The stable link into `law.db`'s `law_provisions.revision_lane_key`. A MINTED
    # STRING, not this row's id, because `src/backup/merge.py` renumbers law revisions
    # on an incoming merge and an integer link would then attach one version's
    # provisions to another -- silently, and plausibly. See src/law/lane_models.py.
    lane_key: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    document = relationship("LawDocument", back_populates="revisions")

    __table_args__ = (
        Index("ix_lawrev_doc_hash", "document_id", "content_hash", unique=True),
        Index("ix_lawrev_doc_time", "document_id", "observed_at"),
        Index("ix_lawrev_flagged", "flagged"),
    )

    def __repr__(self) -> str:
        return f"<LawRevision(doc={self.document_id} d={self.delta_bytes})>"


class LawTextReturn(Base):
    """A tracked law that reads again as a text it had before (row 1531, 2026-12-25).

    ``law_revisions`` holds one row per TEXT of a law (its unique index is the law and the text's hash, and a restore matches
    on that pair), so a second row for the same text cannot be stored. This row says when the law went back, to which stored
    text and from which one. No text is held here: the words added and removed are worked out from the two revisions when a
    person opens the change. Empty until a law goes back, and it never says anything about a return seen before it existed.
    """

    __tablename__ = "law_text_returns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[int] = mapped_column(Integer, ForeignKey("law_documents.id", ondelete="CASCADE"), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # The stored text the law went back to.
    revision_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("law_revisions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The stored text it had until then; NULL where no revision holds it (a text re-read after an extraction change).
    from_revision_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("law_revisions.id", ondelete="SET NULL"), index=True
    )
    delta_bytes: Mapped[int | None] = mapped_column(Integer)  # signed size difference between the two; NULL when not known
    flag_reasons: Mapped[str | None] = mapped_column(String(500))  # the same reason codes a revision carries; NULL = not flagged

    __table_args__ = (Index("ix_lawret_doc_time", "document_id", "observed_at", unique=True),)


class LawFormatChange(Base):
    """A tracked document's move from one published FORMAT to another (R753, 2026-11-19).

    Not an amendment, and never counted as one: the act did not change, the way it is read
    did (the German federal acts move from the portal's HTML page to its own XML). The row is
    the permanent, visible entry in the document's history that says so -- when, from which
    address to which, and the hash of the text on each side -- and it KEEPS the last HTML
    reading (baseline and latest text with their hashes), so the move can be audited and
    undone: a migration deletes nothing.

    One row per (document, from_url, to_url). ``src/backup/merge.py`` reads it to map a
    backup taken before the move onto the moved document (and the reverse), so a restore
    never brings the old address back as a second copy of the same act.
    """

    __tablename__ = "law_format_changes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("law_documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    changed_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    from_url: Mapped[str] = mapped_column(String(1000), nullable=False)
    to_url: Mapped[str] = mapped_column(String(1000), nullable=False)
    from_format: Mapped[str] = mapped_column(String(40), nullable=False)  # "html"
    to_format: Mapped[str] = mapped_column(String(40), nullable=False)  # the adapter that read it: "gii"
    from_hash: Mapped[str] = mapped_column(String(64), nullable=False)  # the HTML reading, = last_hash then
    to_hash: Mapped[str] = mapped_column(String(64), nullable=False)  # the first XML reading
    # What the move replaced on the document, kept whole (condition 2).
    from_baseline_hash: Mapped[str | None] = mapped_column(String(64))
    from_baseline_text: Mapped[str | None] = mapped_column(CompressedText)
    from_latest_text: Mapped[str | None] = mapped_column(CompressedText)
    from_latest_text_revid: Mapped[int | None] = mapped_column(Integer)
    reason: Mapped[str | None] = mapped_column(String(255))

    __table_args__ = (
        Index("ix_lawfmt_doc_from_to", "document_id", "from_url", "to_url", unique=True),
    )

    def __repr__(self) -> str:
        return f"<LawFormatChange(document_id={self.document_id}, {self.from_format}->{self.to_format})>"


class LawRevisionSummary(Base):
    """An AI-generated plain-language summary of ONE law change (2026-07-24
    field-feedback Session A §3: "AI change summaries" -- ruled).

    A LINKED layer over :class:`LawRevision`, mirroring :class:`ArticleAnalysis`'s
    provenance shape exactly (model + prompt_version + the verbatim prompt_text
    used) so no AI text is ever shown without its origin. NEVER the trusted
    diff/revision record itself -- the ONE ``index_article`` corpus-keyword pass
    never reads this table. Rendered "AI-derived - unreliable" (the established
    third class); a revision may be re-summarized (a later, better prompt), so
    this is append-only like ArticleAnalysis, never an in-place overwrite.
    """

    __tablename__ = "law_revision_summaries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("law_revisions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    prompt_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    prompt_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    revision = relationship("LawRevision", backref="ai_summaries")

    def __repr__(self) -> str:
        return f"<LawRevisionSummary(revision_id={self.revision_id}, model='{self.model}')>"


class MergeBatch(Base):
    """One import/merge of an external backup artifact into this corpus.

    The provenance anchor for the DB-reliability mandate: every row that arrived
    via merge is traceable to the batch that brought it (see MergedRow), so
    imported material can never silently launder into first-party evidence.
    ``origin_fingerprint`` is the public key that signed the artifact's manifest
    when that signature verified, else "unsigned" -- verified, not trusted. The key
    travels in the same file, so it shows the content is unchanged since it was
    signed, never where it came from (R800; the column keeps its name, R755).
    """

    __tablename__ = "merge_batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    imported_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC), index=True
    )
    # The kind the restored artifact ACTUALLY carried (``StagedArtifact.kind``). A batch whose caller named none
    # records "unknown", never a guessed format: this column is the operator's record of what they restored.
    artifact_kind: Mapped[str] = mapped_column(String(20), nullable=False, default="unknown")
    origin_fingerprint: Mapped[str] = mapped_column(String(128), nullable=False, default="unsigned")
    app_version: Mapped[str | None] = mapped_column(String(20))  # from the manifest (legacy: None)
    alembic_rev: Mapped[str | None] = mapped_column(String(32))  # schema rev the artifact carried
    #: SHA-256 of the SOURCE ARTIFACT's whole plaintext archive, read from the
    #: container manifest's ``plaintext_sha256`` -- the identity of the BYTES that
    #: were imported, not of the signer (``origin_fingerprint`` is the signer, and
    #: every backup a machine writes shares it, so it can never answer "have I
    #: already merged THIS one?"). Recorded so a re-import of an artifact already
    #: fully merged can be refused up front instead of rediscovered three hours
    #: later: field logs 2026-07-31 show 8 of 18 imports adding ZERO articles, one
    #: of them spending 2.96 h to merge 700,503 duplicates and change nothing.
    #: NULL for batches merged before this column existed, and for any container
    #: whose manifest carries no digest -- an unknown must never read as a match.
    source_digest: Mapped[str | None] = mapped_column(String(64), index=True)
    manifest_json: Mapped[str | None] = mapped_column(Text)  # the verified manifest (or synthesized stub)
    counts_json: Mapped[str | None] = mapped_column(Text)  # per-domain plan {new, duplicate, conflict}
    report_json: Mapped[str | None] = mapped_column(Text)  # post-merge verification verdicts
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="previewed")  # previewed|merged|failed

    rows = relationship("MergedRow", back_populates="batch", cascade="all, delete-orphan")

    def __repr__(self) -> str:
        return f"<MergeBatch({self.id} {self.status} from {self.origin_fingerprint[:12]})>"


class MergedRow(Base):
    """One row written into this corpus by a merge batch (provenance of merge).

    A mapping table instead of an origin column on ~20 domain tables: no schema
    churn, one JOIN tells any surface (reader, evidence export, analytics)
    whether a row is first-party or arrived via import -- and from which batch.
    """

    __tablename__ = "merged_rows"

    batch_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("merge_batches.id", ondelete="CASCADE"), primary_key=True
    )
    table_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    #: The row's natural key, written ONLY for a table keyed on text (places: ``id``; Wikidata
    #: items: ``qid``). Such a table has no integer id, so ``row_id`` is its SQLite ``rowid`` --
    #: which VACUUM is allowed to renumber -- and a provenance lookup through it could name the
    #: wrong row afterwards. The lookup for those tables goes through this column instead
    #: (R71 b; ``src/backup/provenance.py`` ``KEYED_TABLES``). NULL for every other table.
    row_key: Mapped[str | None] = mapped_column(String(64))

    batch = relationship("MergeBatch", back_populates="rows")

    __table_args__ = (
        Index("ix_merged_rows_lookup", "table_name", "row_id"),
        Index("ix_merged_rows_key", "table_name", "row_key", sqlite_where=sql_text("row_key IS NOT NULL")),
    )

    def __repr__(self) -> str:
        return f"<MergedRow(b{self.batch_id} {self.table_name}#{self.row_id})>"


class MetadataAlternate(Base):
    """The OTHER value a restore brought for a deduced item this corpus already had (R61).

    The maintainer's rule (2026-09-29, item 12): deduced metadata rides backups with its
    provenance; on a contradiction the imported value never prevails over the local one, both
    are kept and reachable, and the operator may discard afterwards -- or, by an
    explicit choice, show the alternate instead (``swap`` in ``src/backup/alternates.py``,
    reversible). Before this table the merge kept the local row and DROPPED the incoming value without a trace.

    A row here is a RECORD BESIDE the local row, never a second copy of it: a restore does not
    write the deduced table, so every reader that shows local data is unchanged and no imported
    value can appear where a local one is shown. The operator can keep, discard or swap an
    alternate (the differences panel). A swap trades places: the row takes the alternate's values
    and the alternate takes the row's, with ``status`` = ``swapped`` marking the record that now
    holds the value that WAS shown (a batch discard leaves it alone).

    ``identity`` names the item by its natural key (an article by its content hash), so the
    pointer survives a later restore; ``local_row_id`` is the convenience id of the local row
    it contradicts. ``fields`` is the imported row's compared and shown fields; ``provenance``
    is the ``oo.prov/1`` tag of the imported value (see ``src/backup/provenance.py``).
    """

    __tablename__ = "metadata_alternates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("merge_batches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    table_name: Mapped[str] = mapped_column(String(64), nullable=False)
    identity: Mapped[str] = mapped_column(Text, nullable=False)  # JSON object
    local_row_id: Mapped[int | None] = mapped_column(Integer)
    fields: Mapped[str] = mapped_column(Text, nullable=False)  # JSON object
    provenance: Mapped[str] = mapped_column(Text, nullable=False)  # JSON object, oo.prov/1
    origin: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending")  # pending|kept
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (Index("ix_metadata_alternates_item", "table_name", "identity"),)

    def __repr__(self) -> str:
        return f"<MetadataAlternate({self.table_name} b{self.batch_id} {self.status})>"



class StatFigure(Base):
    """One observed value from an official statistical producer, with its full trail.

    Group N (official-statistics ingestion). A figure is a single (agency, series,
    area, period) observation fetched from a documented machine endpoint (World Bank
    API / SDMX-JSON) and parsed by ``src.stats.sdmx``. It carries NO score and NO
    verdict -- only the published value and the provenance needed to compare it
    honestly. The Python-level value object is ``src.stats.sdmx.StatFigure``; this is
    its durable form.

    VINTAGES are first-class (the law/wiki versioning model applied to statistics): a
    re-fetch at a later ``extracted_at`` is a NEW ROW, never an overwrite, so a
    revision is preserved as evidence. The unique key therefore includes
    ``extracted_at``. A published gap is stored with ``value=None`` (degrade loudly,
    never a fabricated 0); comparability fields (``unit`` / ``adjustment`` SA-NSA /
    ``base_year``) are stored only when the response stated them, else NULL -- so a
    later side-by-side triangulation can flag incomparable denominators instead of
    silently averaging across them. Producers are NEVER averaged.
    """

    __tablename__ = "stat_figures"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agency: Mapped[str] = mapped_column(String(40), nullable=False)  # "worldbank" | "eurostat" | ...
    series_id: Mapped[str] = mapped_column(String(120), nullable=False)  # indicator/dataset series id
    ref_area: Mapped[str] = mapped_column(String(24), nullable=False)  # producing/subject area as published
    time_period: Mapped[str] = mapped_column(String(24), nullable=False)  # period label as published
    value: Mapped[float | None] = mapped_column(Float, nullable=True)  # None = published gap (loud)
    unit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    methodology_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    adjustment: Mapped[str | None] = mapped_column(String(16), nullable=True)  # "SA"/"NSA"/raw, else None
    base_year: Mapped[str | None] = mapped_column(String(24), nullable=True)  # index base period, else None
    extracted_at: Mapped[str] = mapped_column(String(40), nullable=False)  # ISO-8601 vintage marker
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (
        # A new vintage (extracted_at) is a new row; the same vintage of the same
        # observation is idempotent. NO score column exists, by design.
        UniqueConstraint(
            "agency", "series_id", "ref_area", "time_period", "extracted_at",
            name="uq_stat_figure_vintage",
        ),
        Index("ix_stat_figures_series", "series_id", "ref_area", "time_period"),
        Index("ix_stat_figures_agency", "agency"),
    )

    def __repr__(self) -> str:
        return (
            f"<StatFigure({self.agency}:{self.series_id} {self.ref_area} "
            f"{self.time_period}={self.value} @{self.extracted_at})>"
        )


class StatSnapshot(Base):
    """One hourly snapshot of a cheap Library-tab counter (2026-07-23 field-feedback S2).

    The Library tab's "Downloaded"/"Database" figures were live single numbers with
    no history — the maintainer asked for small evolution GRAPHS instead. Most of
    those counters (sources, keywords, Wikipedia pages/revisions tracked, law
    documents/revisions tracked) have NO existing per-hour history anywhere in the
    store, unlike ``Article.created_at`` (which lets an articles/hour graph backfill
    retroactively for free) — so this table exists to start recording one, honestly,
    from the moment recording begins.

    An EAV shape (metric, taken_at, value) mirrors this project's own vintage
    convention (:class:`StatFigure`, :class:`SourceQualificationAttempt`): APPEND-ONLY,
    never an overwrite, one row per (metric, hour). Retention is INFINITE by design
    (ruled: "I would prefer infinite retention") — nothing here ever prunes old rows;
    a bounded READ window is a query-time concern (the serving endpoint), never a
    storage-time one. ``taken_at`` is the metric's HOUR BUCKET (minutes/seconds
    zeroed), so the unique constraint below is also the natural "already snapped
    this hour" freshness gate — no separate marker file needed, unlike the
    JSON-marker convention ``maybe_cleanup_keywords``/``maybe_incremental_vacuum``
    use (those gate a HEAVY multi-step operation; this gates a handful of cheap
    ``COUNT(*)`` reads, so the table itself is the cheaper and driftproof source of
    truth for "have we already recorded this hour").
    """

    __tablename__ = "stat_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    metric: Mapped[str] = mapped_column(String(40), nullable=False)
    taken_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)  # the hour bucket, UTC, naive
    value: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (
        UniqueConstraint("metric", "taken_at", name="uq_stat_snapshot_metric_hour"),
        Index("ix_stat_snapshots_metric_time", "metric", "taken_at"),
    )

    def __repr__(self) -> str:
        return f"<StatSnapshot({self.metric}={self.value} @{self.taken_at})>"


class Watch(Base):
    """A saved local CONDITION the convergence watch engine re-evaluates (ruling
    2026-06-17 #3: "if-this-then-WATCH", ON by default).

    A watch is a saved search/condition over the corpus. The engine evaluates every
    ENABLED watch after each scrape pass (local-only, NO notifications/network/
    telemetry, NO escalation tiers): when the corpus gains enough NEW matching
    articles in the recent window, the watch FIRES — recording a ``WatchMatch`` (the
    history) and surfacing a "watch" Lead card. ``enabled`` defaults TRUE (the engine
    is on by default); the user can enable/edit/delete each watch.

    Honesty: a watch fires on a real COUNT crossing a user-set threshold (no score, no
    fabricated urgency). ``last_seen_ids`` (JSON list) lets the engine fire only on
    genuinely NEW evidence, never re-alarming on the same articles every pass.
    """

    __tablename__ = "watches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    query: Mapped[str] = mapped_column(Text, nullable=False)  # the FTS condition
    threshold: Mapped[int] = mapped_column(Integer, nullable=False, default=3)  # min matching articles to fire
    window_days: Mapped[int] = mapped_column(Integer, nullable=False, default=7)  # recent window
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)  # ON by default (#3)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    last_evaluated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_matched_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_seen_ids: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON list of last firing ids
    # The advanced search's filter set (S05-01, Q606 = a): the stored form of
    # ``src.api.search_filters.AdvancedSearch`` as JSON, NULL = none. A watch whose
    # ``threshold`` is 0 is a SAVED SEARCH: it re-runs this query + these filters on
    # demand and never fires, so it never interrupts the reader with a Lead card.
    filters: Mapped[str | None] = mapped_column(Text, nullable=True)

    matches = relationship("WatchMatch", back_populates="watch", cascade="all, delete-orphan")

    __table_args__ = (Index("ix_watches_enabled", "enabled"),)

    def __repr__(self) -> str:
        return f"<Watch({self.id} {self.name!r} q={self.query!r} {'on' if self.enabled else 'off'})>"


class WatchMatch(Base):
    """One firing of a watch — the history a user browses (ruling #3 "Watches view +
    history"). Counts only, never a score; ``article_ids`` is the exact set that fired,
    so the UI can open it in the analysis window."""

    __tablename__ = "watch_matches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    watch_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("watches.id", ondelete="CASCADE"), nullable=False
    )
    matched_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    n_articles: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # total in window at fire
    new_articles: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # new since last fire
    article_ids: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON list of the firing set

    watch = relationship("Watch", back_populates="matches")

    __table_args__ = (Index("ix_watch_matches_watch", "watch_id", "matched_at"),)

    def __repr__(self) -> str:
        return f"<WatchMatch(watch={self.watch_id} n={self.n_articles} +{self.new_articles})>"


class StatSubscription(Base):
    """A TRACKED official-statistics fetch, re-run periodically to capture new VINTAGES
    (ruling 2026-06-17 #12: keep figures user-initiated AND add scheduled auto-refresh).

    Recorded when the user fetches figures, so the SAME fetch can be replayed on a
    cadence — each replay storing a new vintage (the figure store is vintage-additive,
    never an overwrite). The scheduler refreshes DUE subscriptions during its markets
    pass, freshness-gated (``interval_days``) and airplane-gated (the guarded fetch
    refuses under the kill switch). No score; this only records WHAT to re-fetch.
    """

    __tablename__ = "stat_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(20), nullable=False)  # "worldbank" | "eurostat"
    # World Bank: indicator (+ country). Eurostat/SDMX: dataset (+ params_json + agency).
    indicator: Mapped[str | None] = mapped_column(String(120), nullable=True)
    country: Mapped[str | None] = mapped_column(String(24), nullable=True)
    dataset: Mapped[str | None] = mapped_column(String(120), nullable=True)
    params_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    agency: Mapped[str | None] = mapped_column(String(40), nullable=True)
    interval_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    last_fetched_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(200), nullable=True)  # "stored N" | error text

    __table_args__ = (
        # One subscription per distinct fetch (dedupe re-records of the same fetch).
        UniqueConstraint("source", "indicator", "country", "dataset", "params_json", "agency",
                         name="uq_stat_subscription"),
        Index("ix_stat_subscriptions_enabled", "enabled"),
    )

    def __repr__(self) -> str:
        key = self.indicator or self.dataset or "?"
        return f"<StatSubscription({self.source}:{key} every {self.interval_days}d)>"


class DerivedMeta(Base):
    """A tiny canonical key->value store coordinating the DERIVED layer with the
    canonical corpus (scaling 5A-bis / D3 corpus-epoch guard).

    Today it holds ONE key: the *corpus epoch* -- a monotonic counter bumped by exactly
    the non-append mutators (re-index / prune / restore-merge). The disposable columnar
    rollup (:func:`src.analytics.columnar.refresh_keyword_daily`) compares its BUILT epoch
    to this value; a change forces a FULL rebuild instead of an incremental merge, which
    is what defeats the re-index trap: ``index_article`` rewrites the DIFFERENCE of an
    article's mentions (a gone row is deleted, a changed one is updated in place under its old
    id, a new one is inserted), so an id-watermark incremental merge would never see the
    in-place updates and would keep the OLD contribution in the rollup. Normal
    new-article ingest does NOT bump the epoch (else every scrape pass would full-rebuild).

    It is a COORDINATION watermark for a disposable cache, never an analytic and never a
    score. Values are stored as TEXT (the epoch as a decimal string) for a schema-neutral,
    extensible key->value shape; the typed helpers live in
    :mod:`src.analytics.corpus_epoch`.
    """

    __tablename__ = "derived_meta"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(255), nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )

    def __repr__(self) -> str:
        return f"<DerivedMeta({self.key}={self.value})>"


class SpellDelete(Base):
    """The "did you mean" table (Q605 = b): a SymSpell-shaped deletion neighbourhood.

    One row per (delete, keyword): every string reachable from a keyword's first
    ``PREFIX_LEN`` characters by deleting at most two characters, pointing back at the
    keyword. A misspelt query word finds its candidates by generating ITS deletes and
    looking them up here -- an indexed probe per delete, never a scan of the keyword table
    (the promise ``search_omni.py`` makes, "never scan-on-type"). Candidates are then
    checked by true edit distance on the whole word.

    DERIVED and rebuilt whole by a task-manager job (``src/analytics/spell_index.py``),
    never merged by a restore: a keyword collected after the last build is invisible to
    the suggester until the next one, and the suggestion says so. ``WITHOUT ROWID``: the
    composite key IS the index, so the table carries no second copy of either column.
    """

    __tablename__ = "spell_deletes"

    term_delete: Mapped[str] = mapped_column(String(64), primary_key=True)
    keyword_id: Mapped[int] = mapped_column(Integer, primary_key=True)

    __table_args__ = ({"sqlite_with_rowid": False},)


class AppState(Base):
    """The durable ``key -> value`` home for small config/UI state (DB-reliability D1).

    Replaces the loose JSON side-files (``app_settings.json``, ``scheduler_settings.json``,
    ``custody_settings.json``, ``safety_settings.json``) and the browser-only agenda
    subscription prefs: a JSON file is not transactional, is not in the encrypted store,
    and is absent from every backup. Each row holds ONE JSON blob per namespace key (e.g.
    ``settings.app``, ``settings.scheduler``, ``agenda.prefs``); the generic read/write
    primitive is :mod:`src.config.kv_store`, and each caller owns its own parse/validate.

    Deliberately NOT merged on restore (design D1 / T10: settings are per-machine — local
    wins entirely; incoming values are shown read-only for manual adoption), so it sits in
    ``_MERGE_IGNORED`` in :mod:`src.backup.merge`. It is a config store, never an analytic
    and never a score.
    """

    __tablename__ = "app_state"

    key: Mapped[str] = mapped_column(String(191), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )

    def __repr__(self) -> str:
        return f"<AppState({self.key})>"


class EventImport(Base):
    """One imported calendar EVENT, moved off the loose ``calendar_feed_imports.json``
    side-file into the encrypted corpus DB (DB-reliability D1: durable, transactional, and
    carried by a backup instead of sitting in cleartext beside the SQLCipher store).

    STATUS (Wave 4 J — conservative slice): this is the DURABLE TABLE + a DUAL-WRITE MIRROR.
    Every save of the imports store (:func:`src.events.feeds._save_json`) also writes here
    through :mod:`src.events.event_store`, so the table is a faithful encrypted mirror at all
    times — INCLUDING after an additive restore, because the side-file UNION-merge
    (``merge_imported_store``) itself ends in that same save. The legacy JSON remains the
    READ source of truth and the merge target, so behaviour is byte-unchanged and nothing
    regresses. Promoting reads to this table + a native UNION-merge handler (and retiring the
    JSON) is the deferred D1 follow-up; until then the table is registered in
    :data:`src.backup.merge._MERGE_IGNORED` (local wins) so a restore report stays clean.

    Keyed by ``(family_key, fingerprint)`` — the same calendar-family + normalized-title|date
    identity the side-file uses. No FK (a standalone config-style table, like ``app_state``),
    counts/facts only, never a score.
    """

    __tablename__ = "event_imports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    family_key: Mapped[str] = mapped_column(String(191), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(255), nullable=False)
    family_name: Mapped[str | None] = mapped_column(String(300))
    family_user: Mapped[bool | None] = mapped_column(Boolean, default=False)
    imported_at: Mapped[str | None] = mapped_column(String(40))  # ISO string, family-level
    title: Mapped[str | None] = mapped_column(String(300))
    date: Mapped[str | None] = mapped_column(String(20))  # yyyy-mm-dd, date-only precision
    sources: Mapped[str | None] = mapped_column(Text)  # JSON array of feed ids (union)
    uids: Mapped[str | None] = mapped_column(Text)  # JSON array of ICS UIDs (union)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )

    __table_args__ = (
        Index("ix_event_imports_family_fp", "family_key", "fingerprint", unique=True),
    )

    def __repr__(self) -> str:
        return f"<EventImport({self.family_key}:{self.fingerprint})>"


# The READ seam over the derived keyword rows (segmented-index step 0, R96): the view a
# ``create_all`` database gets the moment its table is created. It is defined HERE, beside the
# model it lists the columns of, and ``src.database.derived_views`` imports it -- the other way
# round would be a module-level import cycle. Existing databases are covered by
# ``derived_views.ensure_derived_views`` at boot; the ``IF NOT EXISTS`` form makes a second
# listener call harmless.
MENTIONS_VIEW = "keyword_mentions_all"


def mentions_view_sql() -> str:
    """The exact ``CREATE VIEW`` for the current column set (also what a stale view is
    compared against, whitespace-insensitively)."""
    cols = ", ".join(c.name for c in KeywordMention.__table__.columns)
    return f"CREATE VIEW {MENTIONS_VIEW} AS SELECT {cols} FROM {KeywordMention.__tablename__}"  # nosec B608 # view name is a module constant; columns and table name come from the KeywordMention model, never request, user or file input


event.listen(
    KeywordMention.__table__,
    "after_create",
    DDL(mentions_view_sql().replace("CREATE VIEW", "CREATE VIEW IF NOT EXISTS", 1)).execute_if(
        dialect="sqlite"
    ),
)

# Example usage
if __name__ == "__main__":
    # Test database connection and table creation
    init_db()
    session = get_session()

    # Check if tables exist
    from sqlalchemy.inspection import inspect

    inspector = inspect(engine)
    tables = inspector.get_table_names()
    print(f"Tables in database: {tables}")

    session.close()
    print("Database setup complete. Tables created if they didn't exist.")
