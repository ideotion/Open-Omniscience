"""The Wikipedia lane's own search index (``R52``): held texts found from the one search box.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``R52`` («In the lane», 2026-09-28) keeps WARM's texts in ``wiki.db``, under the lane's
budget and never corpus articles by themselves (Q719), with a search index of their own.
The maintainer's intent, stated with the ruling: «when a user searches a term present in
wikipedia articles (whether an article or the edit of an article, or a previous version of
an article), the user can incorporate that in its created corpus for analysis». So this
module answers two questions -- which held Wikipedia texts contain a term, and which exact
version of which page that was -- and ``src/wiki/corpus.py:add_wiki_version_article`` adds
that version to the corpus when the operator asks.

WHAT IS INDEXED, AND WHY NOT EVERYTHING.

* A WARM page's LATEST text, in full, title included. The corpus does not hold it.
* Every OLDER held version -- a WARM page's previous text, and each version of a followed
  (HOT) page but the newest -- by the lines a later edit REMOVED: the lines of that version
  the next held version no longer has (``extent = "dropped"``). The rest of an older version
  is in the newer one, where it is already found. MEASURED before this was built: an FTS5
  index of 1.94 MB of prose weighed 1.03 MB, 1.14x its compressed text, so indexing every
  held version in full would cost about that much again per version for text already found.
* NOT the newest version of a followed page. ``store_version`` hands every version of a
  followed page to the corpus, which keeps the newest, so that one is searched there.
* A TRACKED page's versions (``R54``, source ``tracked``): the texts the old page tracker
  stores in ``corpus.db`` (``wiki_revisions.full_text``, a «Track now» press or a page check)
  are indexed HERE, in the lane's own file, on the same rule: each older version by the lines
  the next stored version removed, and the newest in full unless the page's corpus article
  already is it. The texts are not copied: the index holds words, and a hit is read back from
  the tracker's own row. See :func:`scan_tracked` and :func:`index_tracked_batch`.

THE ONE THING THIS CANNOT FIND, and every hit list says so (``CAVEAT``): an AND query whose
words sit partly in lines a version kept and partly in lines it lost finds neither version,
because the kept words are indexed with the newer version and the lost ones with the older.

HOW IT STAYS CURRENT. Triggers on ``wiki_warm_pages`` and ``versioned_revisions`` put a row in
``wiki_lane_index_queue`` in the same transaction as the write they follow, so no text change
is missed however the indexer is scheduled. :class:`LaneIndexer` drains that queue in the
lane's idle time, before WARM, for at most :data:`INDEX_SHARE` of each window. The first open
of a lane file that has texts but no index queues every one of them, in the same transaction
that creates the triggers, so nothing written in between is lost (:func:`ensure_index`).

A CONTENTLESS FTS5 TABLE with ``contentless_delete=1`` (SQLite 3.43+). The texts are already
stored, compressed, in the rows above; a second copy inside the index would double what the
operator's budget pays for. Contentless-delete removes an entry by its rowid alone, so an
entry never has to be re-derived to be removed -- the property ``article_fts_norm`` exists to
give the corpus index. An older SQLite (a system library on an older Linux, in plaintext mode
only: SQLCipher brings its own) gets a NAMED refusal, ``sqlite_too_old``, never a half-built
index.

THE TOKENIZER IS ``R39``'s FROM ITS FIRST DAY. ``categories 'L* N* Co M*'`` keeps combining
marks inside a word, so Hindi and Bengali are not split at every vowel sign. ``R39`` pays that
fix for ``article_fts`` inside row B's window because that table must be rebuilt to get it;
this one is new, so being right from the start costs nothing. Arabic folding and Chinese and
Japanese segmentation are ``src.database.fts_norm``'s, exactly as in the corpus index, so one
query finds both.

NOTHING HERE TOUCHES THE NETWORK. It reads what the lane already stored.
"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from src.database import damage, fts
from src.database.fts import (
    NEAR_DEFAULT,
    SearchQueryError,
    _bm25_weights,
    build_match,
    parse_query,
)
from src.database.fts_norm import (
    SEGMENTERS,
    available_mask,
    fold_arabic,
    index_entry,
    query_variants,
)
from src.monitoring.secret_scrub import exception_text, log_failure

_LOG = logging.getLogger("wiki.lane_search")

#: The index table. Contentless, so it holds the index and nothing else.
FTS_TABLE = "wiki_lane_fts"
#: Bumped when what an entry holds changes; :func:`ensure_index` rebuilds an older index
#: rather than trusting it.
FORMAT_VERSION = 1
#: ``contentless_delete`` arrived in SQLite 3.43.0 (2023-08-24).
MIN_SQLITE: tuple[int, int, int] = (3, 43, 0)

SOURCE_WARM = "warm"  # ``owner_id`` is a ``wiki_warm_pages`` row
SOURCE_HOT = "hot"  # ``owner_id`` is a ``versioned_entities`` row, a page the lane follows
SOURCE_TRACKED = "tracked"  # ``owner_id`` is a ``wiki_pages`` row in ``corpus.db`` (``R54``)
EXTENT_FULL = "full"
EXTENT_DROPPED = "dropped"
STATE_KEY = "index"

#: WHICH held text a hit or a version is, as TOKENS (the UI composes the words, ×12). A WARM
#: row keeps a page's ``latest`` and ``previous`` text; every indexed version of a followed
#: page is an ``earlier`` one, because its ``newest`` is the corpus article (and is read only
#: when a version is opened, never found by this index).
WHICH_LATEST = "latest"
WHICH_PREVIOUS = "previous"
WHICH_EARLIER = "earlier"
WHICH_NEWEST = "newest"

#: Why the index cannot answer, as TOKENS (the UI composes the words, ×12).
UNAVAILABLE_SQLITE = "sqlite_too_old"
UNAVAILABLE_NOT_BUILT = "index_not_built"

STATE_NOT_STARTED = "not_started"
STATE_INDEXING = "indexing"
STATE_CAUGHT_UP = "caught_up"
STATE_PAUSED = "paused"
STATE_UNAVAILABLE = "unavailable"

#: Queue rows settled per transaction. Small, so a search reading the lane never waits long
#: behind the indexer's write, and a fault rolls back little.
INDEX_BATCH = 100
#: Tracker pages one batch derives. Small on purpose: a page is derived whole, and a page with
#: hundreds of stored versions costs a text read and a reduction for each new one.
TRACKED_BATCH = 3
#: Between two looks at the tracker's signatures when nothing about its size changed (a version
#: removed, a page renamed): a probe that costs an index read decides the rest of the time.
TRACKED_RESCAN_S = 1800.0
#: The share of an idle window the indexer may take. The rest is WARM's and the walk's, so a
#: long backlog (a 0.4 lane's every older version, on its first open) never stops them.
INDEX_SHARE = 0.5
#: Characters in one snippet, and the time one search may spend building snippets. A hit
#: past the time budget is still listed, without a snippet, and the answer counts them.
SNIPPET_CHARS = 240
SNIPPET_BUDGET_S = 0.8

#: The one caveat every hit list carries, in the words the UI keys (×12).
CAVEAT = (
    "Older versions are found by the lines a later edit removed. A search whose words sit "
    "partly in kept lines and partly in removed ones finds neither version."
)
METHOD = (
    "SQLite FTS5 over the Wikipedia lane's own texts: each changed page's latest text in "
    "full, and each older held version by the lines the next held version no longer has; "
    "ranked by BM25 with the corpus index's title and body weights"
)

_FTS_DDL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS wiki_lane_fts USING fts5("
    "title, body, content='', contentless_delete=1, "
    "tokenize='unicode61 remove_diacritics 2 categories ''L* N* Co M*''')"
)

#: The queue's feeders. Each fires in the transaction of the write it follows, and an item
#: already waiting -- or one set aside after a failure -- is made pending again rather than
#: queued twice. The WARM update trigger reads OLD against NEW because an ORM update names
#: every column it set, changed or not. (No statement here takes a value from outside it.)
_TRIGGERS: dict[str, str] = {
    "wiki_lane_iq_warm_ai": (
        "CREATE TRIGGER IF NOT EXISTS wiki_lane_iq_warm_ai AFTER INSERT ON wiki_warm_pages "
        "WHEN NEW.latest_revid IS NOT NULL "
        "BEGIN INSERT INTO wiki_lane_index_queue(kind, ref) VALUES ('warm', NEW.id) "
        "ON CONFLICT(kind, ref) DO UPDATE SET failed_at = NULL; END"
    ),
    "wiki_lane_iq_warm_au": (
        "CREATE TRIGGER IF NOT EXISTS wiki_lane_iq_warm_au "
        "AFTER UPDATE OF latest_revid, previous_revid, title ON wiki_warm_pages "
        "WHEN NEW.latest_revid IS NOT OLD.latest_revid "
        "OR NEW.previous_revid IS NOT OLD.previous_revid "
        "OR (NEW.title IS NOT OLD.title AND NEW.latest_revid IS NOT NULL) "
        "BEGIN INSERT INTO wiki_lane_index_queue(kind, ref) VALUES ('warm', NEW.id) "
        "ON CONFLICT(kind, ref) DO UPDATE SET failed_at = NULL; END"
    ),
    "wiki_lane_iq_rev_ai": (
        "CREATE TRIGGER IF NOT EXISTS wiki_lane_iq_rev_ai AFTER INSERT ON versioned_revisions "
        "BEGIN INSERT INTO wiki_lane_index_queue(kind, ref) VALUES ('hot', NEW.id) "
        "ON CONFLICT(kind, ref) DO UPDATE SET failed_at = NULL; END"
    ),
}

#: Items a fault set aside, made pending again (:func:`retry_failed`, :func:`requeue_all`).
_RETRY_FAILED = "UPDATE wiki_lane_index_queue SET failed_at = NULL WHERE failed_at IS NOT NULL"

#: Everything already held, queued: when the index is new, a feeder was missing, or the
#: segmenters changed.
_BACKFILL = (
    "INSERT OR IGNORE INTO wiki_lane_index_queue(kind, ref) "
    "SELECT 'warm', id FROM wiki_warm_pages WHERE latest_revid IS NOT NULL",
    "INSERT OR IGNORE INTO wiki_lane_index_queue(kind, ref) SELECT 'hot', id FROM versioned_revisions",
    # The tracker's pages are not queued from here (their rows live in ``corpus.db``): forgetting
    # what was read makes the next scan of the tracker queue every page again.
    "DELETE FROM wiki_lane_tracked",
    _RETRY_FAILED,
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _version_tuple(value: str) -> tuple[int, ...]:
    out: list[int] = []
    for part in (value or "").split(".")[:3]:
        digits = re.match(r"\d+", part)
        out.append(int(digits.group(0)) if digits else 0)
    return tuple(out)


def sqlite_supports_index(version: str) -> bool:
    """Whether a SQLite of ``version`` can hold this index (contentless-delete, 3.43+)."""
    return _version_tuple(version) >= MIN_SQLITE


def _as_revid(ref: Any) -> int | None:
    """A lane ``revision_ref`` as a MediaWiki revid, or ``None`` when it is not one."""
    try:
        value = int(str(ref))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


# --------------------------------------------------------------------------- #
# The schema: the index table, its feeders, and the backfill
# --------------------------------------------------------------------------- #
def ensure_index(engine: Any) -> str:
    """Create the index and its feeders where missing. Idempotent and cheap when present.

    Returns ``"ready"`` (all there), ``"created"`` (something was missing and is now there,
    with every held text queued), ``"rebuilt"`` (an older format was dropped and started
    again) or :data:`UNAVAILABLE_SQLITE`. Called by ``src.versioned.store.create_schema`` for
    the wiki lane, after its tables exist, so the feeders are in place before the lane's
    first write; ONE transaction, so a text written while this runs is either queued by the
    backfill or by the trigger, never by neither.

    CHEAP ON PURPOSE when all is there -- two reads -- because ``wiki_lane_session`` runs
    ``create_lane``, and so this, on every drain open. Which is also why nothing that must
    happen once per START lives here (:meth:`LaneIndexer.index_for` retries set-aside
    items).
    """
    names = (FTS_TABLE, *_TRIGGERS)
    with engine.begin() as conn:
        version = str(conn.exec_driver_sql("SELECT sqlite_version()").scalar() or "")
        if not sqlite_supports_index(version):
            _LOG.info(
                "the Wikipedia lane search index needs SQLite %s or newer; this one is %s",
                ".".join(map(str, MIN_SQLITE)), version,
            )
            return UNAVAILABLE_SQLITE
        have = {
            row[0]
            for row in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')"
            )
        }
        stale = False
        if FTS_TABLE in have:
            fmt = conn.exec_driver_sql(
                "SELECT format_version FROM wiki_lane_index_state WHERE key = ?", (STATE_KEY,)
            ).scalar()
            stale = fmt is not None and int(fmt) < FORMAT_VERSION
        if not stale and all(name in have for name in names):
            return "ready"
        if stale:
            # A format change may change what a feeder queues as well as what an entry
            # holds, so the feeders are made again with the table.
            conn.exec_driver_sql("DROP TABLE IF EXISTS wiki_lane_fts")
            for name in _TRIGGERS:
                conn.exec_driver_sql(f'DROP TRIGGER IF EXISTS "{name}"')
            have.discard(FTS_TABLE)
        if FTS_TABLE not in have:
            # A NEW index: any entry rows left from an earlier one describe entries that no
            # longer exist, so they go with it, and the counts start again.
            conn.exec_driver_sql(_FTS_DDL)
            conn.exec_driver_sql("DELETE FROM wiki_lane_docs")
            conn.exec_driver_sql("DELETE FROM wiki_lane_index_state")
        for ddl in _TRIGGERS.values():
            conn.exec_driver_sql(ddl)
        for sql in _BACKFILL:
            conn.exec_driver_sql(sql)
    _LOG.info("the Wikipedia lane search index is %s", "rebuilt" if stale else "created")
    return "rebuilt" if stale else "created"


def index_available(lane: Any) -> str | None:
    """``None`` when the index can answer on this lane session, else the reason token."""
    have = lane.execute(
        text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'wiki_lane_fts'")
    ).first()
    if have is not None:
        return None
    version = str(lane.execute(text("SELECT sqlite_version()")).scalar() or "")
    return UNAVAILABLE_NOT_BUILT if sqlite_supports_index(version) else UNAVAILABLE_SQLITE


# --------------------------------------------------------------------------- #
# What an entry holds
# --------------------------------------------------------------------------- #
def plain_text(wikitext: str | None, wiki: str | None = None) -> str:
    """A held wikitext as the index reads it: the corpus's own reduction, never a second one.

    ``wiki`` is the edition, so File and Category links go by its namespace names exactly as
    on the article path (row 813); without it the index and an added article would differ."""
    if not wikitext:
        return ""
    from src.wiki.corpus import plain_from_wikitext

    return plain_from_wikitext(wikitext, wiki=wiki)


def dropped_lines(older: str, newer: str) -> str:
    """The lines of ``older`` that ``newer`` does not have, once each, in ``older``'s order.

    Compared as SETS of stripped lines: a line an edit moved is not a line it removed, and
    one that occurs twice is found once. Both texts are plain text (:func:`plain_text`), so
    a markup change that leaves the words alone removes nothing.
    """
    kept = {line.strip() for line in newer.splitlines()}
    out: list[str] = []
    seen: set[str] = set()
    for line in older.splitlines():
        stripped = line.strip()
        if not stripped or stripped in kept or stripped in seen:
            continue
        seen.add(stripped)
        out.append(stripped)
    return "\n".join(out)


@dataclass(slots=True)
class _Entry:
    """One index entry, derived in full -- normalised too -- before anything is written."""

    source: str
    owner_id: int
    edition: str
    page_id: int | None
    title: str | None
    revid: int
    extent: str
    successor_revid: int | None
    revised_at: datetime | None
    #: The ``src.database.fts_norm`` transform applied, and the two values as the index holds them.
    mask: int
    index_title: str
    index_body: str
    #: Characters of plain text the entry was read from, before the transform.
    chars: int


def _entry(
    *,
    source: str,
    owner_id: int,
    edition: str,
    page_id: int | None,
    title: str | None,
    revid: int,
    extent: str,
    successor_revid: int | None,
    revised_at: datetime | None,
    index_title: str,
    body: str,
    caps: int,
) -> _Entry:
    mask, title_value, body_value = index_entry(index_title, body, caps)
    return _Entry(
        source=source, owner_id=owner_id, edition=edition, page_id=page_id,
        title=title[:512] if title else None, revid=revid, extent=extent,
        successor_revid=successor_revid, revised_at=revised_at, mask=mask,
        index_title=title_value or "", index_body=body_value or "",
        chars=len(index_title) + len(body),
    )


@dataclass(slots=True)
class _Plan:
    """One unit's entries, and which of its old entries they replace (``None``: all of them)."""

    source: str
    owner_id: int
    revids: list[int] | None
    entries: list[_Entry] = field(default_factory=list)
    #: A tracked page's mirror rows (``wiki_lane_tracked``) to write: ``(revid, successor, has_text)``.
    mirror: list[tuple[int, int | None, int]] = field(default_factory=list)
    #: Tracked page: the edition and article revision recorded with those rows.
    edition: str = ""
    article_rev: int = 0
    #: Tracked page: mirror rows to forget (versions the tracker no longer holds).
    forget: list[int] = field(default_factory=list)
    #: Tracked page: the tracker no longer holds the page at all.
    purge: bool = False


@dataclass(slots=True)
class _Tally:
    written: int = 0
    removed: int = 0
    docs: int = 0
    chars: int = 0

    def add(self, other: _Tally) -> None:
        self.written += other.written
        self.removed += other.removed
        self.docs += other.docs
        self.chars += other.chars


def _apply(lane: Any, plan: _Plan) -> _Tally:
    """Remove the owner's entries ``plan`` replaces, then write its entries. Writes only.

    Removal before writing, always. MEASURED on SQLite 3.45: a contentless FTS5 table
    ACCEPTS a second entry under a rowid it already holds, and after that the first entry's
    words stay findable even once the rowid is deleted -- an entry nothing can remove. A
    rowid deleted first and then written again is clean.
    """
    from src.wiki.lane_models import WikiLaneDoc

    tally = _Tally()
    wanted = None if plan.revids is None else sorted(set(plan.revids))
    if wanted is None or wanted:
        query = select(WikiLaneDoc).where(
            WikiLaneDoc.source == plan.source, WikiLaneDoc.owner_id == plan.owner_id
        )
        if wanted:
            query = query.where(WikiLaneDoc.revid.in_(wanted))
        for doc in lane.execute(query).scalars().all():
            # The index entry and its row go together, in one transaction: an entry whose
            # row is gone could never be deleted again, and a row whose entry is gone would
            # count words nothing can find.
            lane.execute(text("DELETE FROM wiki_lane_fts WHERE rowid = :id"), {"id": doc.id})
            tally.removed += 1
            tally.docs -= 1
            tally.chars -= int(doc.chars or 0)
            lane.delete(doc)
        lane.flush()
    for entry in plan.entries:
        doc = WikiLaneDoc(
            source=entry.source, owner_id=entry.owner_id, edition=entry.edition,
            page_id=entry.page_id, title=entry.title, revid=entry.revid, extent=entry.extent,
            successor_revid=entry.successor_revid, revised_at=entry.revised_at,
            mask=entry.mask, chars=entry.chars,
        )
        lane.add(doc)
        lane.flush()
        lane.execute(
            text("INSERT INTO wiki_lane_fts(rowid, title, body) VALUES (:id, :title, :body)"),
            {"id": doc.id, "title": entry.index_title, "body": entry.index_body},
        )
        tally.written += 1
        tally.docs += 1
        tally.chars += entry.chars
    return tally


def _warm_text(lane: Any, row_id: int, which: str) -> str | None:
    """ONE of a WARM row's two texts. Read column by column, so a text that cannot be
    decompressed takes down only what needs it, never its sibling."""
    from src.wiki.lane_models import WikiWarmPage

    column = WikiWarmPage.latest_text if which == "latest" else WikiWarmPage.previous_text
    return lane.execute(select(column).where(WikiWarmPage.id == row_id)).scalar()


def _plan_warm(lane: Any, row_id: int, caps: int) -> _Plan:
    """One WARM page's entries: its latest in full, its previous by dropped lines.

    EVERY entry of the row is replaced, not only those of the two held revids: the text a
    third fetch dropped (Q710) must stop being found the moment it stops being held.
    """
    from src.wiki.lane_models import WikiWarmPage

    plan = _Plan(SOURCE_WARM, row_id, None)
    head = lane.execute(
        select(
            WikiWarmPage.edition, WikiWarmPage.page_id, WikiWarmPage.title,
            WikiWarmPage.latest_revid, WikiWarmPage.latest_revised_at,
            WikiWarmPage.previous_revid, WikiWarmPage.previous_revised_at,
        ).where(WikiWarmPage.id == row_id)
    ).first()
    if head is None or not head.latest_revid:
        return plan
    raw = _warm_text(lane, row_id, "latest")
    if raw is None:
        return plan
    latest = plain_text(raw, head.edition)
    title = head.title or ""
    common: dict[str, Any] = {"source": SOURCE_WARM, "owner_id": row_id, "edition": head.edition,
                              "page_id": head.page_id, "title": head.title, "caps": caps}
    if latest.strip() or title.strip():
        plan.entries.append(
            _entry(**common, revid=int(head.latest_revid), extent=EXTENT_FULL,
                   successor_revid=None, revised_at=head.latest_revised_at,
                   index_title=title, body=latest)
        )
    if head.previous_revid:
        before = _warm_text(lane, row_id, "previous")
        gone = dropped_lines(plain_text(before, head.edition), latest) if before is not None else ""
        if gone:
            plan.entries.append(
                _entry(**common, revid=int(head.previous_revid), extent=EXTENT_DROPPED,
                       successor_revid=int(head.latest_revid),
                       revised_at=head.previous_revised_at, index_title="", body=gone)
            )
    return plan


@dataclass(slots=True)
class _Version:
    """One held version of a followed page, in the lane's own order."""

    kind: str  # "baseline" | "revision"
    row_id: int
    revid: int | None
    revised_at: datetime | None


def hot_chain(lane: Any, entity_id: int) -> list[_Version]:
    """A followed page's held versions, oldest first: the baseline, then the revisions.

    The revisions in the order ``src.versioned.revisions.previous_ingested`` reads them
    newest-first -- by ``revised_at``, an unknown date oldest, then by ``id`` -- so "the next
    held version" here is the version that function would have named.
    """
    from src.versioned.models import VersionedBaseline, VersionedRevision

    out: list[_Version] = []
    base = lane.execute(
        select(VersionedBaseline.id, VersionedBaseline.revision_ref, VersionedBaseline.revised_at)
        .where(VersionedBaseline.entity_id == entity_id)
    ).first()
    if base is not None:
        out.append(_Version("baseline", int(base[0]), _as_revid(base[1]), base[2]))
    for rid, ref, at in lane.execute(
        select(VersionedRevision.id, VersionedRevision.revision_ref, VersionedRevision.revised_at)
        .where(VersionedRevision.entity_id == entity_id)
        .order_by(VersionedRevision.revised_at.asc().nullsfirst(), VersionedRevision.id.asc())
    ).all():
        out.append(_Version("revision", int(rid), _as_revid(ref), at))
    return out


def _version_text(lane: Any, version: _Version) -> str | None:
    from src.versioned.models import VersionedBaseline, VersionedRevision

    model = VersionedBaseline if version.kind == "baseline" else VersionedRevision
    return lane.execute(select(model.content).where(model.id == version.row_id)).scalar()


def _plan_hot(lane: Any, entity_id: int, queued: set[int], caps: int) -> _Plan:
    """The entries a followed page's new versions changed.

    A new version makes the one before it OLDER (so it is now indexed by what the new one
    removed) and is itself the NEWEST (so it has no entry: the corpus article is it). A
    version that arrived out of order (a backfill) sits between two held ones, so both it
    and the one before it are re-derived. Everything else about the page is unchanged.
    """
    from src.versioned.models import VersionedEntity
    from src.wiki.identity import parse_external_id

    entity = lane.get(VersionedEntity, entity_id)
    if entity is None:
        return _Plan(SOURCE_HOT, entity_id, None)
    try:
        ident = parse_external_id(entity.external_id)
    except ValueError:
        _LOG.info("lane search: entity %s has no wiki identity; not indexed", entity_id)
        return _Plan(SOURCE_HOT, entity_id, [])
    title = entity.title or ident.title
    chain = hot_chain(lane, entity_id)
    positions: set[int] = set()
    for pos, version in enumerate(chain):
        if version.kind == "revision" and version.row_id in queued:
            positions.add(pos)
            if pos > 0:
                positions.add(pos - 1)
    touched: list[int] = []
    plan = _Plan(SOURCE_HOT, entity_id, touched)
    plains: dict[int, str | None] = {}

    def plain_at(pos: int) -> str | None:
        if pos not in plains:
            raw = _version_text(lane, chain[pos])
            plains[pos] = plain_text(raw, ident.wiki) if raw is not None else None
            # Two texts at a time is all a pass needs; a page with hundreds of versions must
            # not hold them all in memory.
            for old in [p for p in plains if p < pos - 1]:
                plains.pop(old, None)
        return plains[pos]

    common: dict[str, Any] = {"source": SOURCE_HOT, "owner_id": entity_id, "edition": ident.wiki,
                              "page_id": ident.page_id, "title": title, "caps": caps}
    for pos in sorted(positions):
        version = chain[pos]
        if version.revid is None:
            continue
        touched.append(version.revid)
        if pos == len(chain) - 1:
            continue  # the newest: the corpus article holds it
        body = plain_at(pos)
        if not body:
            continue
        successor = chain[pos + 1]
        after = plain_at(pos + 1)
        if after is None:
            # The next version's text is not held, so nothing else covers this one.
            plan.entries.append(
                _entry(**common, revid=version.revid, extent=EXTENT_FULL,
                       successor_revid=successor.revid, revised_at=version.revised_at,
                       index_title="", body=body)
            )
            continue
        gone = dropped_lines(body, after)
        if gone:
            plan.entries.append(
                _entry(**common, revid=version.revid, extent=EXTENT_DROPPED,
                       successor_revid=successor.revid, revised_at=version.revised_at,
                       index_title="", body=gone)
            )
    return plan


@dataclass(slots=True)
class BatchResult:
    """What one queue batch did. Counts, never a verdict.

    ``settled`` is every queue row the batch took off the pending list, the ``failed`` ones
    among them."""

    settled: int = 0
    written: int = 0
    removed: int = 0
    failed: int = 0
    chars: int = 0
    stopped_early: bool = False
    #: The tracker's database could not be read, so the batch stopped with its pages still queued.
    deferred: bool = False


def _state(lane: Any, caps: int, now: datetime) -> Any:
    from src.wiki.lane_models import WikiLaneIndexState

    state = lane.get(WikiLaneIndexState, STATE_KEY)
    if state is None:
        state = WikiLaneIndexState(
            key=STATE_KEY, format_version=FORMAT_VERSION, segmenters=caps & SEGMENTERS,
            docs=0, chars=0, created_at=now, updated_at=now,
        )
        lane.add(state)
        # A lane session does not autoflush, and ``get`` finds only what was flushed: a second
        # batch in the same session would otherwise make a second row under this key.
        lane.flush()
    return state


def index_batch(
    lane: Any,
    *,
    limit: int = INDEX_BATCH,
    caps: int | None = None,
    deadline: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = _utcnow,
) -> BatchResult:
    """Take up to ``limit`` pending queue rows off the queue, in ``lane``'s ONE transaction.

    The caller commits (``lane_session`` does), so a batch is all or nothing: a crash, or a
    fault in the lane itself (a ``SQLAlchemyError``, re-raised), leaves every row it took
    still pending and every entry as it was, and the counts cannot drift from the entries.

    NO SAVEPOINTS, deliberately. MEASURED on this driver's default transaction handling: a
    SAVEPOINT issued before a transaction's first write OPENS the transaction, its RELEASE
    COMMITS it, and a rollback afterwards undoes nothing -- so a savepoint per unit would
    commit unit by unit while its code read as one transaction. Instead each unit (one WARM
    page, or one followed page with every version of it the batch names) is DERIVED in full
    -- its texts read, reduced, compared and normalised -- before a single write of it, and
    only a unit that derived cleanly is written. A text that cannot be read or normalised
    fails its unit with nothing half-written: its rows are set aside with ``failed_at``,
    logged with the cause, and retried when the lane next starts or the page next changes
    (:func:`retry_failed`, the feeders). The tracker's pages (``tracked`` queue rows) are not
    this function's: they are read from another database and settled by
    :func:`index_tracked_batch`.
    """
    from src.versioned.models import VersionedRevision
    from src.wiki.lane_models import WikiLaneIndexQueue

    result = BatchResult()
    rows = lane.execute(
        select(WikiLaneIndexQueue.kind, WikiLaneIndexQueue.ref)
        .where(WikiLaneIndexQueue.failed_at.is_(None), WikiLaneIndexQueue.kind != SOURCE_TRACKED)
        .order_by(WikiLaneIndexQueue.kind, WikiLaneIndexQueue.ref)
        .limit(max(1, int(limit)))
    ).all()
    if not rows:
        return result
    caps = available_mask() if caps is None else caps
    warm_refs = [int(ref) for kind, ref in rows if kind == SOURCE_WARM]
    hot_refs = [int(ref) for kind, ref in rows if kind == SOURCE_HOT]
    unknown = [(kind, ref) for kind, ref in rows if kind not in (SOURCE_WARM, SOURCE_HOT)]
    entity_of: dict[int, int] = {}
    if hot_refs:
        entity_of = {
            int(rid): int(eid)
            for rid, eid in lane.execute(
                select(VersionedRevision.id, VersionedRevision.entity_id).where(
                    VersionedRevision.id.in_(hot_refs)
                )
            ).all()
        }
    groups: dict[int, set[int]] = {}
    for ref in hot_refs:
        eid = entity_of.get(ref)
        if eid is not None:
            groups.setdefault(eid, set()).add(ref)

    units: list[tuple[str, int, set[int], list[int]]] = [
        (SOURCE_WARM, ref, set(), [ref]) for ref in warm_refs
    ]
    units += [(SOURCE_HOT, eid, refs, sorted(refs)) for eid, refs in groups.items()]
    # A queued revision that no longer exists has nothing to index; it is settled as is.
    done: dict[str, list[int]] = {SOURCE_WARM: [], SOURCE_HOT: [ref for ref in hot_refs if ref not in entity_of]}
    failed: dict[str, list[int]] = {SOURCE_WARM: [], SOURCE_HOT: []}
    tally = _Tally()
    for source, owner, queued, refs in units:
        if deadline is not None and monotonic() >= deadline and (
            done[SOURCE_WARM] or done[SOURCE_HOT] or failed[SOURCE_WARM] or failed[SOURCE_HOT]
        ):
            result.stopped_early = True
            break
        try:
            plan = _plan_warm(lane, owner, caps) if source == SOURCE_WARM else _plan_hot(lane, owner, queued, caps)
        except (SQLAlchemyError, MemoryError):
            raise  # the lane or the process, not this text: the whole batch waits
        except Exception as exc:  # noqa: BLE001 - one unreadable text must not stop the index
            # BROAD ON PURPOSE, and around the DERIVING only, which writes nothing: what fails
            # here is reading back a stored text (the decompressor's own errors), reducing its
            # markup, or a segmenter on a text it cannot take -- each this unit's alone.
            failed[source].extend(refs)
            result.failed += len(refs)
            log_failure(
                _LOG,
                f"lane search: could not index {source} {owner}; set aside, and tried again when "
                "the lane next starts or the page next changes",
                exc,
                level=logging.WARNING,
            )
            continue
        tally.add(_apply(lane, plan))
        done[source].extend(refs)
    for source, refs in done.items():
        if refs:
            lane.execute(
                delete(WikiLaneIndexQueue).where(
                    WikiLaneIndexQueue.kind == source, WikiLaneIndexQueue.ref.in_(refs)
                )
            )
    stamp = now()
    for source, refs in failed.items():
        if refs:
            lane.execute(
                update(WikiLaneIndexQueue)
                .where(WikiLaneIndexQueue.kind == source, WikiLaneIndexQueue.ref.in_(refs))
                .values(failed_at=stamp)
            )
    for kind, ref in unknown:
        _LOG.warning("lane search: an unknown queue kind %r (ref %s) was dropped", kind, ref)
        lane.execute(
            delete(WikiLaneIndexQueue).where(
                WikiLaneIndexQueue.kind == kind, WikiLaneIndexQueue.ref == ref
            )
        )
    state = _state(lane, caps, stamp)
    state.docs = max(0, int(state.docs or 0) + tally.docs)
    state.chars = max(0, int(state.chars or 0) + tally.chars)
    state.updated_at = stamp
    result.settled = sum(map(len, done.values())) + sum(map(len, failed.values())) + len(unknown)
    result.written = tally.written
    result.removed = tally.removed
    result.chars = tally.chars
    return result


# --------------------------------------------------------------------------- #
# The old page tracker's versions (R54)
# --------------------------------------------------------------------------- #
class _TrackerUnavailable(SQLAlchemyError):
    """The tracker's database could not be read now (locked, busy, gone). The unit WAITS: it is
    not the text that is wrong, so nothing is set aside and nothing is written. (A
    ``SQLAlchemyError`` so a caller reading one version answers it as it answers a lane fault.)"""


class _TrackerReader:
    """Reads ``corpus.db`` for the indexer, naming a database fault as :class:`_TrackerUnavailable`.

    Only the DATABASE's faults are translated. A stored text that cannot be decompressed
    raises what the decompressor raises, and that is the unit's own failure, set aside like
    any unreadable text (:func:`index_tracked_batch`)."""

    def __init__(self, session: Any) -> None:
        self.session = session

    def _run(self, stmt: Any, how: str) -> Any:
        try:
            result = self.session.execute(stmt)
            return getattr(result, how)()
        except SQLAlchemyError as exc:
            raise _TrackerUnavailable(exception_text(exc)) from None

    def all(self, stmt: Any) -> list[Any]:
        return self._run(stmt, "all")

    def first(self, stmt: Any) -> Any:
        return self._run(stmt, "first")

    def scalar(self, stmt: Any) -> Any:
        return self._run(stmt, "scalar")

    def release(self) -> None:
        """End the read transaction, so the tracker's writer is never kept waiting on it."""
        try:
            self.session.rollback()
        except SQLAlchemyError as exc:  # pragma: no cover - nothing to release
            log_failure(_LOG, "lane search: could not release the tracker session", exc, level=logging.DEBUG)


def _utc(value: datetime | None) -> datetime | None:
    """The tracker keeps naive UTC datetimes; the lane speaks aware ones."""
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


@dataclass(slots=True)
class _TrackedVersion:
    row_id: int
    revid: int
    revised_at: datetime | None
    has_text: bool


def _tracked_chain(reader: _TrackerReader, page_id: int) -> list[_TrackedVersion]:
    """A tracked page's stored versions, oldest first: by the edit's own time (an unknown one
    first), then by row -- the order the version reader lists them in."""
    from src.database.models import WikiRevision

    rows = reader.all(
        select(
            WikiRevision.id, WikiRevision.revid, WikiRevision.timestamp,
            WikiRevision.full_text.is_not(None),
        )
        .where(WikiRevision.page_id == page_id)
        .order_by(WikiRevision.timestamp.asc().nullsfirst(), WikiRevision.id.asc())
    )
    return [_TrackedVersion(int(r[0]), int(r[1]), _utc(r[2]), bool(r[3])) for r in rows]


def _tracked_text(reader: _TrackerReader, version: _TrackedVersion) -> str | None:
    from src.database.models import WikiRevision

    return reader.scalar(select(WikiRevision.full_text).where(WikiRevision.id == version.row_id))


def _article_holds(reader: _TrackerReader, edition: str, title: str) -> int | None:
    """The revision the page's corpus article was made from, or ``None`` (no article, or one
    that never recorded it)."""
    from src.database.models import Article
    from src.wiki.corpus import wiki_article_url

    rev = reader.scalar(
        select(Article.source_revision).where(
            Article.canonical_url == wiki_article_url(edition, title)
        )
    )
    return _as_revid(rev)


def _article_revisions(reader: _TrackerReader, pages: list[tuple[int, str, str]]) -> dict[int, int]:
    """``{page id: revision its corpus article was made from}`` for the pages that have one.

    ``pages`` are ``(id, edition, title)``. One read per few hundred pages; a page without an
    article, or one whose article never recorded a revision, is absent (the fingerprint reads 0)."""
    from src.database.models import Article
    from src.wiki.corpus import wiki_article_url

    by_url = {wiki_article_url(edition, title): pid for pid, edition, title in pages}
    urls = list(by_url)
    out: dict[int, int] = {}
    for i in range(0, len(urls), 400):
        for url, rev in reader.all(
            select(Article.canonical_url, Article.source_revision).where(
                Article.canonical_url.in_(urls[i : i + 400])
            )
        ):
            revid = _as_revid(rev)
            if revid:
                out[by_url[url]] = revid
    return out


def _plan_tracked(lane: Any, reader: _TrackerReader, page_id: int, caps: int) -> _Plan:
    """The entries one tracked page's NEW or CHANGED versions need, and the mirror rows to keep.

    Read once, in this order, before anything is written: the page's row and its versions'
    metadata (no text), what the mirror already says of them, and only then the texts of the
    versions that need deriving -- two at a time, so a page with hundreds of versions never
    holds them all.

    A version is derived when the mirror has never seen it, or saw it with a different
    successor (the next stored text: an older version is indexed by what THAT one removed), or
    it is the newest and the corpus article's revision changed. The NEWEST version is indexed
    in full unless the corpus article of the page already is that revision (then the corpus
    search finds it, and here it would only be found twice). Nothing else is left out: what the
    stream also holds is indexed here too, because an entry that depended on the stream's own
    state would go stale whenever that changed and no fingerprint of THIS store would notice.
    A page both followed and tracked can therefore list a version once for each store.
    """
    from src.database.models import WikiPage
    from src.wiki.lane_models import WikiLaneDoc, WikiLaneTracked

    plan = _Plan(SOURCE_TRACKED, page_id, None, purge=True)
    page = reader.first(
        select(WikiPage.wiki, WikiPage.title, WikiPage.pageid).where(WikiPage.id == page_id)
    )
    if page is None:
        return plan
    chain = _tracked_chain(reader, page_id)
    if not chain:
        return plan
    edition, title = str(page[0]), str(page[1])
    holds = _article_holds(reader, edition, title)
    article_rev = holds or 0
    mirror = {
        int(r[0]): (r[1], int(r[2] or 0))
        for r in lane.execute(
            select(WikiLaneTracked.revid, WikiLaneTracked.successor_revid, WikiLaneTracked.article_rev)
            .where(WikiLaneTracked.owner_id == page_id)
        ).all()
    }
    texted = [v for v in chain if v.has_text]
    successor = {v.revid: (texted[i + 1].revid if i + 1 < len(texted) else None) for i, v in enumerate(texted)}
    newest = texted[-1].revid if texted else None
    every = {v.revid for v in chain}
    todo: list[int] = []
    for pos, v in enumerate(texted):
        seen = mirror.get(v.revid)
        stale = seen is None or seen[0] != successor[v.revid]
        if v.revid == newest and seen is not None and seen[1] != article_rev:
            stale = True
        if stale:
            todo.append(pos)
    held_docs = {
        int(r)
        for r in lane.execute(
            select(WikiLaneDoc.revid).where(
                WikiLaneDoc.source == SOURCE_TRACKED, WikiLaneDoc.owner_id == page_id
            )
        ).scalars()
    }
    gone = sorted((set(mirror) | held_docs) - every)
    touched: list[int] = list(gone)
    plan = _Plan(
        SOURCE_TRACKED, page_id, touched, edition=edition, article_rev=article_rev,
        forget=[r for r in gone if r in mirror],
    )
    derive = {texted[pos].revid for pos in todo}
    plan.mirror = [
        (v.revid, successor.get(v.revid), 1 if v.has_text else 0)
        for v in chain
        if (v.revid in derive) or (not v.has_text and v.revid not in mirror)
    ]
    if not todo:
        return plan
    common: dict[str, Any] = {
        "source": SOURCE_TRACKED, "owner_id": page_id, "edition": edition,
        "page_id": int(page[2]) if page[2] else None, "title": title, "caps": caps,
    }
    plains: dict[int, str | None] = {}

    def plain_at(pos: int) -> str | None:
        if pos not in plains:
            raw = _tracked_text(reader, texted[pos])
            plains[pos] = plain_text(raw, edition) if raw is not None else None
            for old in [p for p in plains if p < pos - 1]:
                plains.pop(old, None)
        return plains[pos]

    for pos in todo:
        v = texted[pos]
        touched.append(v.revid)
        if pos == len(texted) - 1:
            if holds == v.revid:
                continue  # the corpus article is this text
            body = plain_at(pos)
            if body is not None and (body.strip() or title.strip()):
                plan.entries.append(
                    _entry(**common, revid=v.revid, extent=EXTENT_FULL, successor_revid=None,
                           revised_at=v.revised_at, index_title=title, body=body)
                )
            continue
        body = plain_at(pos)
        after = plain_at(pos + 1)
        if not body or after is None:
            continue
        gone_lines = dropped_lines(body, after)
        if gone_lines:
            plan.entries.append(
                _entry(**common, revid=v.revid, extent=EXTENT_DROPPED,
                       successor_revid=texted[pos + 1].revid, revised_at=v.revised_at,
                       index_title="", body=gone_lines)
            )
    return plan


def _apply_tracked(lane: Any, plan: _Plan) -> _Tally:
    """Write a tracked page's entries (:func:`_apply`), then its mirror rows. Writes only."""
    tally = _apply(lane, plan)
    if plan.purge:
        lane.execute(
            text("DELETE FROM wiki_lane_tracked WHERE owner_id = :o"), {"o": plan.owner_id}
        )
        return tally
    for revid in plan.forget:
        lane.execute(
            text("DELETE FROM wiki_lane_tracked WHERE owner_id = :o AND revid = :r"),
            {"o": plan.owner_id, "r": revid},
        )
    if plan.mirror:
        lane.execute(
            text(
                "INSERT INTO wiki_lane_tracked(owner_id, revid, successor_revid, edition, "
                "has_text, article_rev) VALUES (:o, :r, :s, :e, :h, :a) "
                "ON CONFLICT(owner_id, revid) DO UPDATE SET successor_revid = excluded.successor_revid, "
                "edition = excluded.edition, has_text = excluded.has_text"
            ),
            [
                {"o": plan.owner_id, "r": r, "s": s, "e": plan.edition, "h": h, "a": plan.article_rev}
                for r, s, h in plan.mirror
            ],
        )
    lane.execute(
        text("UPDATE wiki_lane_tracked SET article_rev = :a WHERE owner_id = :o"),
        {"a": plan.article_rev, "o": plan.owner_id},
    )
    return tally


def tracker_probe(reader: _TrackerReader) -> tuple[int, int, int]:
    """A cheap fingerprint of the tracker's size: versions held, the newest row, pages tracked.

    Three index reads. It is not a proof that nothing changed (a version removed and another
    added leaves the count alone), which is why :data:`TRACKED_RESCAN_S` also bounds the wait."""
    from src.database.models import WikiPage, WikiRevision

    versions, newest = reader.first(select(func.count(WikiRevision.id), func.max(WikiRevision.id)))
    pages = reader.scalar(select(func.count(WikiPage.id)))
    return int(versions or 0), int(newest or 0), int(pages or 0)


def scan_tracked(lane: Any, reader: _TrackerReader) -> int:
    """Queue every tracker page whose stored versions differ from what the index has read.

    Compares ONE fingerprint per page -- how many versions, the newest revision, the sum of
    the revisions and the revision of the page's corpus article -- against the mirror's own, so no
    text is read to find what changed. That also finds what no counter would: a page the
    tracker dropped, a version it removed, a restore that replaced its rows. Returns the pages
    queued. A page already waiting stays as it is, and one set aside stays set aside until the
    lane next starts (:func:`retry_failed`), or it would be tried again on every scan.
    """
    from src.database.models import WikiPage, WikiRevision

    theirs: dict[int, tuple[int, int, int]] = {
        int(pid): (int(n), int(mx or 0), int(sm or 0))
        for pid, n, mx, sm in reader.all(
            select(
                WikiRevision.page_id, func.count(WikiRevision.id), func.max(WikiRevision.revid),
                func.sum(WikiRevision.revid),
            ).group_by(WikiRevision.page_id)
        )
    }
    article_rev = _article_revisions(
        reader, [(int(r[0]), str(r[1]), str(r[2])) for r in reader.all(
            select(WikiPage.id, WikiPage.wiki, WikiPage.title)
        )],
    )
    ours: dict[int, tuple[int, int, int, int]] = {
        int(o): (int(n), int(mx or 0), int(sm or 0), int(art or 0))
        for o, n, mx, sm, art in lane.execute(
            text(
                "SELECT owner_id, COUNT(*), MAX(revid), SUM(revid), MAX(article_rev) "
                "FROM wiki_lane_tracked GROUP BY owner_id"
            )
        ).all()
    }
    dirty = [
        pid
        for pid, sig in theirs.items()
        if ours.get(pid) != (*sig, article_rev.get(pid, 0))
    ]
    dirty += [pid for pid in ours if pid not in theirs]
    # A page whose ENTRIES outlived its mirror rows (the mirror is wiped when the index is
    # remade) and which the tracker has since dropped is in neither list above.
    dirty += [
        int(pid)
        for pid in lane.execute(
            text("SELECT DISTINCT owner_id FROM wiki_lane_docs WHERE source = 'tracked'")
        ).scalars()
        if int(pid) not in theirs and int(pid) not in ours
    ]
    queued = 0
    for pid in dirty:
        queued += int(
            lane.execute(
                text(
                    "INSERT INTO wiki_lane_index_queue(kind, ref) VALUES ('tracked', :p) "
                    "ON CONFLICT(kind, ref) DO NOTHING"
                ),
                {"p": pid},
            ).rowcount
            or 0
        )
    return queued


def index_tracked_batch(
    lane: Any,
    reader: _TrackerReader,
    *,
    limit: int = TRACKED_BATCH,
    caps: int | None = None,
    deadline: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = _utcnow,
) -> BatchResult:
    """Derive up to ``limit`` queued tracker pages into ``lane``'s ONE transaction.

    The same contract as :func:`index_batch`: derive a unit whole before writing any of it, a
    lane fault re-raised so the batch waits, an unreadable TEXT setting only its own page
    aside (``failed_at``, logged, tried again at the lane's next start). One difference, and it is the point of this function: the texts are in ANOTHER
    database, so a fault of THAT one (locked, busy) is neither the page's nor the lane's --
    the unit stays pending, nothing is set aside, and the batch stops with ``deferred`` set.
    """
    from src.wiki.lane_models import WikiLaneIndexQueue

    result = BatchResult()
    refs = [
        int(ref)
        for (ref,) in lane.execute(
            select(WikiLaneIndexQueue.ref)
            .where(WikiLaneIndexQueue.kind == SOURCE_TRACKED, WikiLaneIndexQueue.failed_at.is_(None))
            .order_by(WikiLaneIndexQueue.ref)
            .limit(max(1, int(limit)))
        ).all()
    ]
    if not refs:
        return result
    caps = available_mask() if caps is None else caps
    done: list[int] = []
    failed: list[int] = []
    tally = _Tally()
    for ref in refs:
        if deadline is not None and monotonic() >= deadline and (done or failed):
            result.stopped_early = True
            break
        try:
            plan = _plan_tracked(lane, reader, ref, caps)
        except _TrackerUnavailable as exc:
            log_failure(_LOG, "lane search: the page tracker could not be read now; it waits", exc, level=logging.INFO)
            result.deferred = True
            break
        except (SQLAlchemyError, MemoryError):
            raise  # the lane or the process, not this text: the whole batch waits
        except Exception as exc:  # noqa: BLE001 - one unreadable text must not stop the index
            failed.append(ref)
            result.failed += 1
            log_failure(
                _LOG,
                f"lane search: could not index tracked page {ref}; set aside, and tried "
                "again when the lane next starts",
                exc,
                level=logging.WARNING,
            )
            continue
        tally.add(_apply_tracked(lane, plan))
        done.append(ref)
    if done:
        lane.execute(
            delete(WikiLaneIndexQueue).where(
                WikiLaneIndexQueue.kind == SOURCE_TRACKED, WikiLaneIndexQueue.ref.in_(done)
            )
        )
    stamp = now()
    if failed:
        lane.execute(
            update(WikiLaneIndexQueue)
            .where(WikiLaneIndexQueue.kind == SOURCE_TRACKED, WikiLaneIndexQueue.ref.in_(failed))
            .values(failed_at=stamp)
        )
    state = _state(lane, caps, stamp)
    state.docs = max(0, int(state.docs or 0) + tally.docs)
    state.chars = max(0, int(state.chars or 0) + tally.chars)
    state.updated_at = stamp
    result.settled = len(done) + len(failed)
    result.written = tally.written
    result.removed = tally.removed
    result.chars = tally.chars
    return result


def requeue_all(lane: Any) -> int:
    """Queue every held text again, and make every failed item pending. Returns the queue size.

    For the day the segmenters change (:meth:`LaneIndexer.index_for` notices): entries
    written without jieba hold a Chinese sentence as one token, and a query split by jieba
    would never find them. Re-deriving an entry REPLACES it, so this is safe at any time.
    """
    from src.wiki.lane_models import WikiLaneIndexQueue

    for sql in _BACKFILL:
        lane.execute(text(sql))
    return int(lane.execute(select(func.count()).select_from(WikiLaneIndexQueue)).scalar() or 0)


def retry_failed(lane: Any) -> int:
    """Make every set-aside item pending again. Returns how many.

    Once per START of the lane (:meth:`LaneIndexer.index_for`), so a fault since repaired
    -- a segmenter installed, a disk cleaned -- never keeps a text out for good, and one that
    still cannot be read costs one attempt and one log line per start, never a loop.
    """
    return int(lane.execute(text(_RETRY_FAILED)).rowcount or 0)


def follow_segmenters(lane: Any, caps: int) -> int:
    """Queue every held text again when this process's segmenters differ from the index's.

    Returns how many queue rows that left pending (0 when nothing changed). An index with no
    state row yet was just queued in full by :func:`ensure_index`, so it is left alone.
    """
    from src.wiki.lane_models import WikiLaneIndexState

    state = lane.get(WikiLaneIndexState, STATE_KEY)
    want = int(caps) & SEGMENTERS
    if state is None or int(state.segmenters or 0) == want:
        return 0
    queued = requeue_all(lane)
    _LOG.info(
        "lane search: the segmenters changed (%s to %s); %d held texts are queued again",
        state.segmenters, want, queued,
    )
    state.segmenters = want
    return queued


def queue_counts(lane: Any) -> tuple[int, int]:
    """``(pending, failed)``: counted over the queue's own rows, never kept as a tally."""
    from src.wiki.lane_models import WikiLaneIndexQueue

    pending = failed = 0
    for is_failed, n in lane.execute(
        select(WikiLaneIndexQueue.failed_at.is_not(None), func.count())
        .group_by(WikiLaneIndexQueue.failed_at.is_not(None))
    ).all():
        if is_failed:
            failed = int(n)
        else:
            pending = int(n)
    return pending, failed


def index_status(lane: Any) -> dict[str, Any]:
    """The index's counts from its own rows, or a named absence. Never counts the index."""
    from src.wiki.lane_models import WikiLaneIndexState

    reason = index_available(lane)
    if reason is not None:
        return {"available": False, "reason": reason}
    state = lane.get(WikiLaneIndexState, STATE_KEY)
    pending, failed = queue_counts(lane)
    return {
        "available": True,
        "entries": int(state.docs) if state else 0,
        "chars": int(state.chars) if state else 0,
        "pending": pending,
        "failed": failed,
        "updated_at": state.updated_at.isoformat() if state and state.updated_at else None,
    }


def search_coverage(lane: Any) -> dict[str, Any]:
    """What a lane search looked through: which editions, and how many pages hold a text there.

    OWED by ``R52`` so that a search with no Wikipedia hit is never read as «Wikipedia does not
    say this»: the lane holds only what THIS machine's stream and WARM fetched, and a hit list is
    about those texts and nothing wider. Counted from rows kept beside the texts (WARM's own
    per-edition counts, the stream's pages, the index's state and queue), never by counting the
    index itself.
    """
    from src.versioned.models import VersionedEntity
    from src.wiki.warm import warm_coverage

    warm = warm_coverage(lane)
    warm_editions = (
        [{"edition": r["edition"], "pages": r["pages_with_text"]} for r in warm["editions"]]
        if warm.get("measured")
        else []
    )
    # ``external_id`` is ``<edition>:p<pageid>`` or, for the few log events without a page
    # id, ``<edition>:<title>`` (``src/wiki/identity.py``); an edition name has no colon.
    edition = func.substr(
        VersionedEntity.external_id, 1, func.instr(VersionedEntity.external_id, ":") - 1
    )
    stream = [
        {"edition": str(name), "pages": int(n)}
        for name, n in lane.execute(
            select(edition, func.count(VersionedEntity.id)).group_by(edition).order_by(edition)
        ).all()
        if name
    ]
    warm_editions = [r for r in warm_editions if r["pages"]]  # an edition only QUEUED holds none
    tracked = [
        {"edition": str(name), "pages": int(n)}
        for name, n in lane.execute(
            text(
                "SELECT edition, COUNT(DISTINCT owner_id) FROM wiki_lane_docs "
                "WHERE source = 'tracked' GROUP BY edition ORDER BY edition"
            )
        ).all()
        if name
    ]
    status = index_status(lane)
    return {
        "editions": sorted(
            {r["edition"] for r in warm_editions}
            | {r["edition"] for r in stream}
            | {r["edition"] for r in tracked}
        ),
        # Changed pages whose latest (and previous) text WARM holds: found by that text.
        "changed_pages": {
            "pages": sum(r["pages"] for r in warm_editions),
            "editions": warm_editions,
        },
        # Pages the stream follows or has followed (an entity the operator stops following
        # keeps its versions): their OLDER versions are found here; the newest is the corpus
        # article and is found among the corpus hits.
        "stream_pages": {"pages": sum(r["pages"] for r in stream), "editions": stream},
        # Pages the old page tracker holds stored versions of («Track now», ``R54``): found
        # here by their older versions, and by the newest when no corpus article is it.
        "tracked_pages": {"pages": sum(r["pages"] for r in tracked), "editions": tracked},
        "entries": status.get("entries"),
        "pending": status.get("pending"),
        "failed": status.get("failed"),
        "method": (
            "wiki_warm_editions' counts of pages holding text, versioned_entities grouped by "
            "edition, the pages with an entry from the page tracker's versions, and the "
            "index's own state row and queue; the lane holds what this machine's Wikipedia "
            "stream, the fetch of other changed pages and the page tracker stored, nothing wider"
        ),
    }


# --------------------------------------------------------------------------- #
# The indexer, in the lane's idle time
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class IndexReport:
    """What one indexing window did."""

    batches: int = 0
    settled: int = 0
    written: int = 0
    removed: int = 0
    failed: int = 0
    chars: int = 0
    paused: str | None = None
    unavailable: str | None = None
    #: Held texts queued again this window because the segmenters changed (0 almost always).
    requeued: int = 0
    #: Set-aside items made pending again: the first window after a start only.
    retried: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "batches": self.batches,
            "settled": self.settled,
            "written": self.written,
            "removed": self.removed,
            "failed": self.failed,
            "chars": self.chars,
            "paused": self.paused,
            "unavailable": self.unavailable,
            "requeued": self.requeued,
            "retried": self.retried,
        }


def budget_pause(budget: Any) -> str | None:
    """The reason the indexer may not grow the lane file under ``budget``, or ``None``.

    The index lives in the lane file, so it is paid for from the lane's budget like the
    texts. A SPENT budget pauses it under the drain's own word; an unmeasured one pauses
    nothing, for the reason ``BudgetState.exhausted`` gives.
    """
    from src.wiki.walk import PAUSED_BUDGET

    return PAUSED_BUDGET if getattr(budget, "exhausted", False) else None


class LaneIndexer:
    """Drains the index queue in the lane's idle time. Every moving part is injected."""

    def __init__(
        self,
        *,
        lane_session: Callable[[], Any],
        budget: Callable[[], Any],
        tracker_session: Callable[[], Any] | None = None,
        batch: int = INDEX_BATCH,
        caps: Callable[[], int] = available_mask,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = _utcnow,
    ) -> None:
        if int(batch) < 1:
            raise ValueError("an index batch settles at least one queue row")
        self._lane_session = lane_session
        self._budget = budget
        #: Opens a session on the page tracker's database (``corpus.db``), for ``R54``. ``None``
        #: leaves the tracker's versions unindexed, as every test of the older sources does.
        self._tracker_session = tracker_session
        self._tracker_probe: tuple[int, int, int] | None = None
        self._tracker_scanned_at: float | None = None
        self._tracker_force = False
        self._batch = int(batch)
        self._caps = caps
        self._monotonic = monotonic
        self._now = now
        self.state: str = STATE_NOT_STARTED
        self.reason: str | None = None
        self.entries_this_process = 0
        self.last_indexed_at: datetime | None = None
        self._retried = False

    def _set(self, state: str, reason: str | None) -> None:
        if (state, reason) != (self.state, self.reason):
            _LOG.info("the Wikipedia lane search index is %s%s", state, f" ({reason})" if reason else "")
        self.state, self.reason = state, reason

    def index_for(self, seconds: float, *, should_stop: Callable[[], bool] = lambda: False) -> IndexReport:
        """Settle queue rows until ``seconds`` pass, the queue is empty, or a pause holds."""
        report = IndexReport()
        paused = budget_pause(self._budget())
        if paused:
            report.paused = paused
            self._set(STATE_PAUSED, paused)
            return report
        deadline = self._monotonic() + max(0.0, float(seconds))
        caps = self._caps()
        followed = False
        while not should_stop() and self._monotonic() < deadline:
            with self._lane_session() as lane:
                reason = index_available(lane)
                if reason is not None:
                    report.unavailable = reason
                    self._set(STATE_UNAVAILABLE, reason)
                    return report
                if not followed:
                    followed = True
                    report.requeued = follow_segmenters(lane, caps)
                    if not self._retried:
                        self._retried = True
                        report.retried = retry_failed(lane)
                out = index_batch(
                    lane, limit=self._batch, caps=caps, deadline=deadline,
                    monotonic=self._monotonic, now=self._now,
                )
            if report.requeued:
                self._tracker_force = True
            self._tally(report, out)
            if out.settled < self._batch and not out.stopped_early:
                # The queue of the lane's own texts is empty: the tracker's versions are next.
                if self._tracker_session is None or self._index_tracker(report, deadline, caps, should_stop):
                    self._set(STATE_CAUGHT_UP, None)
                    return report
                break
        self._set(STATE_INDEXING, None)
        return report

    def _tally(self, report: IndexReport, out: BatchResult) -> None:
        report.batches += 1
        report.settled += out.settled
        report.written += out.written
        report.removed += out.removed
        report.failed += out.failed
        report.chars += out.chars
        self.entries_this_process += out.written
        if out.settled:
            self.last_indexed_at = self._now()

    def _scan_due(self, probe: tuple[int, int, int]) -> bool:
        """Whether the tracker's signatures are worth reading now: its size changed since the
        last look, the segmenters made everything stale, or half an hour passed."""
        return (
            self._tracker_force
            or self._tracker_scanned_at is None
            or probe != self._tracker_probe
            or self._monotonic() - self._tracker_scanned_at >= TRACKED_RESCAN_S
        )

    def _index_tracker(
        self, report: IndexReport, deadline: float, caps: int, should_stop: Callable[[], bool]
    ) -> bool:
        """The tracker's turn (``R54``). True when every queued page was settled, False when the
        window ran out or the tracker's database could not be read now.

        The tracker's session is opened for the window and given back after every batch, so
        the tracker's own writer (a «Track now» press) never waits on an indexing read."""
        assert self._tracker_session is not None
        try:
            session = self._tracker_session()
        except Exception as exc:  # noqa: BLE001 - no tracker to read is not a failure of the index
            log_failure(_LOG, "lane search: no tracker session", exc, level=logging.DEBUG)
            return True
        reader = _TrackerReader(session)
        try:
            try:
                probe = tracker_probe(reader)
                if self._scan_due(probe):
                    with self._lane_session() as lane:
                        scan_tracked(lane, reader)
                    reader.release()
                    # Remembered only once the scan HAS run: a look that failed is made again.
                    self._tracker_probe = probe
                    self._tracker_scanned_at = self._monotonic()
                    self._tracker_force = False
                while not should_stop() and self._monotonic() < deadline:
                    with self._lane_session() as lane:
                        out = index_tracked_batch(
                            lane, reader, limit=TRACKED_BATCH, caps=caps, deadline=deadline,
                            monotonic=self._monotonic, now=self._now,
                        )
                    reader.release()
                    self._tally(report, out)
                    if out.deferred:
                        return False
                    if out.settled < TRACKED_BATCH and not out.stopped_early:
                        return True
            except _TrackerUnavailable as exc:
                log_failure(_LOG, "lane search: the page tracker could not be read now; it waits", exc, level=logging.INFO)
            return False
        finally:
            try:
                session.close()
            except Exception as exc:  # noqa: BLE001 - closing must never fail a window
                log_failure(_LOG, "lane search: could not close the tracker session", exc, level=logging.DEBUG)

    def status(self) -> dict[str, Any]:
        """This process's indexer state. No row read; the counts are :func:`index_status`'s."""
        return {
            "state": self.state,
            "reason": self.reason,
            "entries_this_process": self.entries_this_process,
            "last_indexed_at": self.last_indexed_at.isoformat() if self.last_indexed_at else None,
            "share": INDEX_SHARE,
        }


# --------------------------------------------------------------------------- #
# Search
# --------------------------------------------------------------------------- #
_QUERY_TOKEN = re.compile(r'"[^"]*"|\(|\)|[^\s()"]+')
_SPACES = re.compile(r"\s+")


def snippet_literals(query: str | None) -> list[str]:
    """The words and phrases a snippet should mark: the query's POSITIVE terms, read by the
    corpus search's own parser (so ``salt*``, ``NEAR(salt works)`` and ``title:salt`` mark
    ``salt``), less anything after a NOT and the SQL field filters, which never search these
    texts. Only for marking -- which entries match is FTS5's answer -- so a query that does
    not parse marks nothing rather than fail the search."""
    try:
        parsed = parse_query(query, grammar=True)
    except SearchQueryError:
        return []
    out: list[str] = []

    def add(value: str) -> None:
        v = _SPACES.sub(" ", value).strip()
        if re.search(r"\w", v) and v not in out:
            out.append(v)

    def walk(node: Any) -> None:
        if isinstance(node, fts._Term | fts._Prefix):
            add(node.value)
        elif isinstance(node, fts._Near):
            for item in node.items:
                add(item)
        elif isinstance(node, fts.FieldFilter):
            if node.in_index and not node.negated:
                add(node.value)
        elif isinstance(node, fts._Or):
            for child in node.children:
                walk(child)
        elif isinstance(node, fts._AndGroup):
            for child in node.includes:
                walk(child)

    walk(parsed.ast)
    return out


@lru_cache(maxsize=8192)
def _fold_char(ch: str) -> str:
    decomposed = unicodedata.normalize("NFKD", ch)
    kept = "".join(c for c in decomposed if not unicodedata.combining(c))
    return fold_arabic(kept).casefold() if kept else ""


def _folded(value: str) -> tuple[str, list[int]]:
    """``value`` case-, accent- and Arabic-folded, with each folded character's source index."""
    chars: list[str] = []
    where: list[int] = []
    for i, ch in enumerate(value):
        for out in _fold_char(ch):
            chars.append(out)
            where.append(i)
    return "".join(chars), where


def _spans(body: str, literals: list[str]) -> list[tuple[int, int]]:
    """Where the literals occur in ``body``: exact-case-insensitive first, folded if none."""
    found: list[tuple[int, int]] = []
    for lit in literals:
        for m in re.finditer(re.escape(lit), body, flags=re.IGNORECASE):
            if m.end() > m.start():
                found.append((m.start(), m.end()))
    if found:
        return sorted(set(found))
    folded, where = _folded(body)
    for lit in literals:
        needle, _ = _folded(lit)
        if not needle:
            continue
        start = folded.find(needle)
        while start >= 0:
            end = start + len(needle) - 1
            found.append((where[start], where[end] + 1))
            start = folded.find(needle, start + len(needle))
    return sorted(set(found))


def snippet(body: str, literals: list[str], *, width: int = SNIPPET_CHARS) -> list[dict[str, Any]]:
    """A window of ``body`` around its first match, as ``[{"text", "hit"}]`` parts.

    PARTS, NOT OFFSETS: a browser counts a string in UTF-16 units and Python in code
    points, so an offset into a text with an emoji or a rare Han character would mark the
    wrong letters. Parts carry their own text and need no counting.
    """
    body = body or ""
    spans = _spans(body, literals) if literals else []
    if not spans:
        cut = body[:width]
        return [{"text": _SPACES.sub(" ", cut).strip() + ("…" if len(body) > width else ""), "hit": False}]
    first = spans[0][0]
    start = max(0, first - width // 3)
    end = min(len(body), start + width)
    if start > 0:
        space = body.find(" ", start, first)
        start = space + 1 if space >= 0 else start
    if end < len(body):
        space = body.rfind(" ", spans[0][1], end)
        end = space if space > 0 else end
    parts: list[dict[str, Any]] = []
    if start > 0:
        parts.append({"text": "…", "hit": False})
    cursor = start
    for s, e in spans:
        if s < cursor or s >= end:
            continue
        e = min(e, end)
        if s > cursor:
            parts.append({"text": _SPACES.sub(" ", body[cursor:s]), "hit": False})
        parts.append({"text": body[s:e], "hit": True})
        cursor = e
    if cursor < end:
        parts.append({"text": _SPACES.sub(" ", body[cursor:end]), "hit": False})
    if end < len(body):
        parts.append({"text": "…", "hit": False})
    return parts


@dataclass(slots=True)
class HeldVersion:
    """One version this lane holds, addressed as a search hit addresses it."""

    source: str
    owner_id: int
    edition: str
    page_id: int | None
    title: str | None
    revid: int
    revised_at: datetime | None
    text: str
    #: ``WHICH_*``: ``latest``/``previous`` for a WARM row; ``newest``/``earlier`` for a
    #: followed page, and ``None`` when ``check_newest`` was off and so it was not asked.
    which: str | None = None
    #: The newest held version of a followed page: the corpus article already is it.
    newest_followed: bool = False
    deleted: bool = False


def _held_tracked(
    corpus: Any, owner_id: int, revid: int, *, check_newest: bool
) -> HeldVersion | None:
    """One stored version of a TRACKED page (``R54``), read from the tracker's own row.

    ``corpus`` is a session on ``corpus.db``. ``newest_followed`` is true only for the page's
    newest version WHEN the corpus article is made from that very revision: a newest version
    the article does not hold was indexed in full, so it is offered like any other."""
    from src.database.models import WikiPage, WikiRevision

    reader = _TrackerReader(corpus)
    page = reader.first(
        select(WikiPage.wiki, WikiPage.title, WikiPage.pageid, WikiPage.missing).where(
            WikiPage.id == owner_id
        )
    )
    if page is None:
        return None
    row = reader.first(
        select(WikiRevision.id, WikiRevision.timestamp, WikiRevision.full_text).where(
            WikiRevision.page_id == owner_id, WikiRevision.revid == revid
        )
    )
    if row is None or row[2] is None:
        return None
    newest = False
    which: str | None = None
    followed = False
    if check_newest:
        texted = [v for v in _tracked_chain(reader, owner_id) if v.has_text]
        newest = bool(texted) and texted[-1].revid == revid
        which = WHICH_NEWEST if newest else WHICH_EARLIER
        followed = newest and _article_holds(reader, str(page[0]), str(page[1])) == revid
    return HeldVersion(
        source=SOURCE_TRACKED, owner_id=owner_id, edition=str(page[0]),
        page_id=int(page[2]) if page[2] else None, title=str(page[1]), revid=revid,
        revised_at=_utc(row[1]), text=row[2], which=which, newest_followed=followed,
        deleted=bool(page[3]),
    )


def held_version(
    lane: Any,
    source: str,
    owner_id: int,
    revid: int,
    *,
    check_newest: bool = True,
    corpus: Any = None,
) -> HeldVersion | None:
    """The text of ``revid`` of one page, when this lane holds it; ``None`` otherwise.

    ``check_newest`` reads the followed page's version list to say whether this is its
    newest, which the corpus article already is; a snippet needs only the text. ``corpus``
    is a session on the tracker's database, which a ``tracked`` version is read from (``None``
    holds nothing of that source)."""
    from src.versioned.models import VersionedBaseline, VersionedEntity, VersionedRevision
    from src.wiki.identity import parse_external_id
    from src.wiki.lane_models import WikiWarmPage

    if source == SOURCE_WARM:
        head = lane.execute(
            select(
                WikiWarmPage.edition, WikiWarmPage.page_id, WikiWarmPage.title,
                WikiWarmPage.deleted_at, WikiWarmPage.latest_revid, WikiWarmPage.latest_revised_at,
                WikiWarmPage.previous_revid, WikiWarmPage.previous_revised_at,
            ).where(WikiWarmPage.id == owner_id)
        ).first()
        if head is None:
            return None
        if head.latest_revid == revid:
            warm_which, warm_at = WHICH_LATEST, head.latest_revised_at
        elif head.previous_revid == revid:
            warm_which, warm_at = WHICH_PREVIOUS, head.previous_revised_at
        else:
            return None
        warm_text = _warm_text(lane, owner_id, warm_which)
        if warm_text is None:
            return None
        return HeldVersion(
            source=SOURCE_WARM, owner_id=owner_id, edition=head.edition, page_id=head.page_id,
            title=head.title, revid=revid, revised_at=warm_at, text=warm_text, which=warm_which,
            deleted=head.deleted_at is not None,
        )
    if source == SOURCE_TRACKED:
        if corpus is None:
            return None
        return _held_tracked(corpus, owner_id, revid, check_newest=check_newest)
    if source != SOURCE_HOT:
        return None
    entity = lane.get(VersionedEntity, owner_id)
    if entity is None:
        return None
    try:
        ident = parse_external_id(entity.external_id)
    except ValueError:
        return None
    ref = str(revid)
    body: str | None = None
    at: datetime | None = None
    rev = lane.execute(
        select(VersionedRevision).where(
            VersionedRevision.entity_id == owner_id, VersionedRevision.revision_ref == ref
        )
    ).scalar_one_or_none()
    if rev is not None:
        body, at = rev.content, rev.revised_at
    else:
        base = lane.execute(
            select(VersionedBaseline).where(
                VersionedBaseline.entity_id == owner_id, VersionedBaseline.revision_ref == ref
            )
        ).scalar_one_or_none()
        if base is not None:
            body, at = base.content, base.revised_at
    if body is None:
        return None
    newest = False
    which: str | None = None
    if check_newest:
        chain = hot_chain(lane, owner_id)
        newest = bool(chain) and chain[-1].revid == revid
        which = WHICH_NEWEST if newest else WHICH_EARLIER
    return HeldVersion(
        source=SOURCE_HOT, owner_id=owner_id, edition=ident.wiki, page_id=ident.page_id,
        title=entity.title or ident.title, revid=revid, revised_at=at, text=body, which=which,
        newest_followed=newest, deleted=entity.deleted_at is not None,
    )


def _hit_which(doc: Any) -> str:
    """A hit's ``WHICH_*`` token, from its entry alone: a WARM row's latest text has no
    successor and its previous one does; a followed page's indexed versions are all earlier,
    because its newest is never indexed here (the corpus article is it)."""
    if doc.source == SOURCE_WARM:
        return WHICH_LATEST if doc.successor_revid is None else WHICH_PREVIOUS
    if doc.source == SOURCE_TRACKED and doc.successor_revid is None:
        return WHICH_NEWEST  # a tracked page's newest version, indexed because no article is it
    return WHICH_EARLIER


def _indexed_body(lane: Any, doc: Any, corpus: Any = None) -> str | None:
    """The plain text an entry was indexed from, re-derived the way it was derived."""
    held = held_version(
        lane, doc.source, doc.owner_id, doc.revid, check_newest=False, corpus=corpus
    )
    if held is None:
        return None
    body = plain_text(held.text, held.edition)
    if doc.extent != EXTENT_DROPPED or doc.successor_revid is None:
        return body
    after = held_version(
        lane, doc.source, doc.owner_id, int(doc.successor_revid), check_newest=False,
        corpus=corpus,
    )
    if after is None:
        return body
    return dropped_lines(body, plain_text(after.text, after.edition))


def _owner_gone(source: str, owner: Any) -> bool:
    """Whether the page a hit belongs to is gone: a lane row's ``deleted_at`` is set, or the
    tracker's ``missing`` flag says the wiki no longer has the title."""
    if not owner:
        return False
    return bool(owner[1]) if source == SOURCE_TRACKED else owner[1] is not None


def _unavailable(reason: str, query: str) -> dict[str, Any]:
    return {"available": False, "reason": reason, "query": query, "total": None, "items": []}


def search(
    lane: Any,
    query: str | None,
    *,
    limit: int = 20,
    offset: int = 0,
    snippets: bool = True,
    queue: bool = True,
    near_default: int = NEAR_DEFAULT,
    snippet_budget_s: float = SNIPPET_BUDGET_S,
    monotonic: Callable[[], float] = time.monotonic,
    corpus: Any = None,
) -> dict[str, Any]:
    """The held Wikipedia texts matching ``query``, best first, with an EXACT total.

    ``corpus`` is a session on the tracker's database: a hit of a tracked page is read back
    from there (its snippet, and whether the page is gone). Without one those hits are still
    listed, from what the index kept, and carry no snippet.

    ``queue`` adds how many texts wait for the index and how many were set aside -- a count
    over the queue, which a long first backlog makes worth skipping per keystroke.

    THE CORPUS SEARCH'S GRAMMAR (S05-01), so one query means one thing in both lists:
    ``salt*``, ``NEAR(salt works, 5)`` and ``title:salt`` search these texts as they search
    the corpus (``near_default`` is the reader's own NEAR distance). Its SQL field filters
    (``source:``, ``author:``, ``url:``, ``tag:`` and ``title:=``) describe corpus ARTICLES:
    they are never widened into a word search here, only dropped and NAMED in
    ``fields_not_applied``, so the Search tab can say they did not reach these texts.

    ``total`` is ``count(*)`` over the same MATCH the ranked rows come from, so the number
    and the list describe one set, and a limit never becomes a count (the 2026-07-18
    ruling: «a cap may bound which EXAMPLES are listed; it must never bound a displayed
    NUMBER»). ``None`` means the query had nothing to search for, never "no match".
    """
    from src.versioned.models import VersionedEntity
    from src.wiki.corpus import wiki_version_url
    from src.wiki.lane_models import WikiLaneDoc, WikiWarmPage

    q = " ".join((query or "").split())
    reason = index_available(lane)
    if reason is not None:
        return _unavailable(reason, q)
    base: dict[str, Any] = {"available": True, "query": q, "method": METHOD, "caveat": CAVEAT}
    if queue:
        base["pending"], base["failed"] = queue_counts(lane)
    try:
        parsed = parse_query(q, grammar=True)
        match = build_match(q, variants=query_variants, grammar=True, near_default=near_default)
    except SearchQueryError as exc:
        return {**base, "total": None, "items": [], "error": "query_invalid", "detail": exception_text(exc, typed=False)}
    if parsed.fields:
        base["fields_not_applied"] = sorted(
            {f.field + ("=" if f.mode == "exact" else "") for f in parsed.fields}
        )
    if match is None:
        return {**base, "total": None, "items": []}
    total = int(
        lane.execute(
            text("SELECT count(*) FROM wiki_lane_fts WHERE wiki_lane_fts MATCH :q"), {"q": match}
        ).scalar()
        or 0
    )
    wt, wb = _bm25_weights()
    ids = [
        int(r[0])
        for r in lane.execute(
            text(
                "SELECT rowid FROM wiki_lane_fts WHERE wiki_lane_fts MATCH :q "
                "ORDER BY bm25(wiki_lane_fts, :wt, :wb) LIMIT :lim OFFSET :off"
            ),
            {"q": match, "wt": wt, "wb": wb, "lim": max(1, int(limit)), "off": max(0, int(offset))},
        ).all()
    ]
    docs = {d.id: d for d in lane.execute(select(WikiLaneDoc).where(WikiLaneDoc.id.in_(ids))).scalars()} if ids else {}
    warm_ids = sorted({d.owner_id for d in docs.values() if d.source == SOURCE_WARM})
    hot_ids = sorted({d.owner_id for d in docs.values() if d.source == SOURCE_HOT})
    tracked_ids = sorted({d.owner_id for d in docs.values() if d.source == SOURCE_TRACKED})
    tracked_rows: dict[int, tuple[Any, Any]] = {}
    if tracked_ids and corpus is not None:
        from src.database.models import WikiPage

        try:
            tracked_rows = {
                int(r[0]): (r[1], r[2])
                for r in _TrackerReader(corpus).all(
                    select(WikiPage.id, WikiPage.title, WikiPage.missing).where(
                        WikiPage.id.in_(tracked_ids)
                    )
                )
            }
        except _TrackerUnavailable as exc:
            log_failure(_LOG, "lane search: the page tracker could not be read for titles", exc, level=logging.DEBUG)
    warm_rows = {
        r[0]: r[1:]
        for r in lane.execute(
            select(WikiWarmPage.id, WikiWarmPage.title, WikiWarmPage.deleted_at).where(
                WikiWarmPage.id.in_(warm_ids)
            )
        ).all()
    } if warm_ids else {}
    entities = {
        r[0]: r[1:]
        for r in lane.execute(
            select(VersionedEntity.id, VersionedEntity.title, VersionedEntity.deleted_at).where(
                VersionedEntity.id.in_(hot_ids)
            )
        ).all()
    } if hot_ids else {}
    literals = snippet_literals(q)
    started = monotonic()
    skipped = 0
    items: list[dict[str, Any]] = []
    for doc_id in ids:
        doc = docs.get(doc_id)
        if doc is None:
            continue
        if doc.source == SOURCE_WARM:
            owner = warm_rows.get(doc.owner_id)
        elif doc.source == SOURCE_TRACKED:
            owner = tracked_rows.get(doc.owner_id)
        else:
            owner = entities.get(doc.owner_id)
        title = (owner[0] if owner and owner[0] else None) or doc.title
        item: dict[str, Any] = {
            "doc_id": doc.id,
            "source": doc.source,
            "owner_id": doc.owner_id,
            "edition": doc.edition,
            "page_id": doc.page_id,
            "title": title,
            "revid": doc.revid,
            "extent": doc.extent,
            "which": _hit_which(doc),
            "successor_revid": doc.successor_revid,
            "revised_at": doc.revised_at.isoformat() if doc.revised_at else None,
            "deleted": _owner_gone(doc.source, owner),
            "url": wiki_version_url(doc.edition, title, doc.revid),
            "snippet": None,
        }
        if snippets:
            if monotonic() - started <= snippet_budget_s:
                try:
                    body = _indexed_body(lane, doc, corpus)
                except MemoryError:
                    raise
                except Exception as exc:  # noqa: BLE001 - a snippet must never fail the search
                    if damage.is_corruption(exc):
                        # SQLCipher 4.12 poisons a connection with an empty MemoryError (re-raised above); 4.19 answers the real
                        # code-11 corruption error instead. Same fact, same handling: the connection is finished, and swallowing
                        # it here only moved the failure to the session's close (a PendingRollbackError, after the hits were built).
                        raise
                    # The hit stands without one: the list and the total are the index's
                    # answer, and a text that cannot be read back is the indexer's to report.
                    log_failure(_LOG, f"lane search: no snippet for entry {doc.id}", exc, level=logging.DEBUG)
                    body = None
                if body is not None:
                    item["snippet"] = snippet(body, literals)
            else:
                skipped += 1
        items.append(item)
    return {**base, "total": total, "items": items, "snippets_skipped": skipped}
