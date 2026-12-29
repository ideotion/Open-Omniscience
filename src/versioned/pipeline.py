"""One pass of one lane: read the feed, store what the budget allows, index the latest.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

This is the module the brief's S1 acceptance clause names: *"one fixture page
round-trips baseline -> change -> revision -> Article; point in time reads."* It
composes the pieces and adds nothing the pieces do not already own — the store
opens the file, the feed dedups and detects gaps, the revision store diffs, the
adapter speaks the source's language, and ``index_article`` indexes.

TWO KINDS OF "WE DID NOT SEE IT", AND THEY MUST NOT MERGE.

* A **feed gap** is a stretch of the CHANGE LOG this app was never handed. It is
  recorded in ``versioned_gaps`` and it is a claim about coverage.
* An **un-ingested change** is a change we WERE told about and chose not to fetch
  the text of, because the budget ran out. It is an ordinary
  ``versioned_changes`` row with ``ingested_revision_id IS NULL``.

The first means "we cannot say what happened"; the second means "we know exactly
what happened and did not keep the text". Merging them would let a lane under a
tight budget report itself as having holes in its knowledge when it has holes only
in its storage — and, worse, would let a real retention gap hide among them.

* A **withheld text** (added for S04-09) is the THIRD member of that family and
  gets its own counter and its own reason string: the caller's ``text_policy`` said
  not to fetch this one, and said WHY. A storage budget that is full and a tier this
  release does not ingest are both legitimate answers and they are not the same
  answer — folding either into ``text_deferred`` would report a lane working exactly
  as ruled as a lane that ran out of room.

NOTHING HERE REACHES THE NETWORK. Every outbound call belongs to the adapter's
client, which the caller supplies. That is what lets the whole pass run in CI with
the airplane socket guard armed, and it is the property
``tests/test_versioned_lane.py::test_a_full_pass_makes_ZERO_NAME_RESOLUTIONS`` asserts
by counting resolutions rather than requests — a DNS lookup is itself egress. The
wiki lane (``tests/test_wiki_lane_end_to_end.py``) and the law lane
(``tests/test_law_lane_offline.py``) are measured the same way end to end.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.monitoring.secret_scrub import log_failure
from src.safety.transport_watch import TransportStopped
from src.versioned import feed as feedmod
from src.versioned import revisions as revmod
from src.versioned.adapters.base import FetchedVersion, ReadBudget, VersionedAdapter
from src.versioned.feed import FeedChange
from src.versioned.models import VersionedChange, VersionedEntity, _utcnow

_LOG = logging.getLogger("versioned.pipeline")


class LaneTransactionLost(RuntimeError):
    """A savepoint could not be rolled back: the lane's whole transaction is no longer ours.

    SQLite ends the ENTIRE transaction on its own for SQLITE_FULL, IOERR, BUSY and NOMEM, and
    the savepoint rollback then fails ("no such savepoint"). Carrying on would commit what a
    later feed writes and silently lose every earlier feed's rows of this drain, so this is
    raised past the pass and the drain fails loudly (and is counted) instead.
    """


@dataclass(slots=True)
class PassResult:
    """What one pass did. Counts and named refusals — never a verdict about the lane."""

    feed: str
    changes_recorded: int = 0
    changes_duplicate: int = 0
    changes_unknown_kind: int = 0
    gap_recorded: bool = False
    baselines_captured: int = 0
    revisions_stored: int = 0
    revisions_unchanged: int = 0
    articles_indexed: int = 0
    #: Changes recorded whose text this pass did not fetch, because the budget ran
    #: out. NOT a gap — see the module docstring.
    text_deferred: int = 0
    #: Followed pages whose text an EARLIER pass left unfetched and this pass's catch-up FOUND
    #: waiting (at most ``catch_up``; found, not necessarily fetched: the time bound may have
    #: run out). Not added to ``text_deferred``, which counts a page once, on the pass that
    #: left it. 0 while every waiting page is cooling off or once this feed's time is spent.
    text_backlog: int = 0
    #: Entities this pass STARTED following because ``admit`` said to. Its own
    #: counter because "the lane grew" is a fact an operator is owed: a rule that
    #: admits pages is still the operator's choice, but it is a choice they made
    #: once and this is where its consequences become visible.
    entities_admitted: int = 0
    #: Entities whose text ``text_policy`` withheld, and the tally by REASON. Two
    #: fields rather than one because the total is what a status line shows and the
    #: breakdown is what makes it actionable — a lane withholding 100,000 texts
    #: because a tier is not built yet and one withholding them because the disk is
    #: full need opposite responses from the operator.
    text_withheld: int = 0
    text_withheld_reasons: dict[str, int] = field(default_factory=dict)
    #: Entities the source reported as GONE this pass. Its own counter and NOT an
    #: error: a deletion is a fact about the source, and filing it under errors
    #: would make a lane that is working correctly look like one that is failing —
    #: and would bury a real failure among the deletions.
    deleted_reported: int = 0
    #: Per-entity failures, named. A pass never dies on one bad entity, and it never
    #: swallows the reason either.
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        """A plain dict for a job report. No field name carries a banned fragment."""
        return {
            "feed": self.feed,
            "changes_recorded": self.changes_recorded,
            "changes_duplicate": self.changes_duplicate,
            "changes_unknown_kind": self.changes_unknown_kind,
            "gap_recorded": self.gap_recorded,
            "baselines_captured": self.baselines_captured,
            "revisions_stored": self.revisions_stored,
            "revisions_unchanged": self.revisions_unchanged,
            "articles_indexed": self.articles_indexed,
            "text_deferred": self.text_deferred,
            "text_backlog": self.text_backlog,
            "entities_admitted": self.entities_admitted,
            "text_withheld": self.text_withheld,
            "text_withheld_reasons": dict(self.text_withheld_reasons),
            "deleted_reported": self.deleted_reported,
            "errors": list(self.errors),
        }


@dataclass(frozen=True, slots=True)
class Admission:
    """What an ``admit`` callback returns when a lane should START following a thing.

    A dataclass rather than a bare ``True`` because the moment of admission is the
    only moment the caller has the source's own words for this entity in hand — the
    title it was changed under, its language, a QID if the change carried one. Losing
    them here costs a second request later, per entity, to learn what we were already
    told.

    ``None`` from the callback means "do not follow this", which stays the default
    for every lane that passes no callback at all.
    """

    title: str | None = None
    qid: str | None = None
    language: str | None = None
    country_alpha3: str | None = None
    #: Whether the operator asked for this page BY HAND (Q716's pin). Never set by a
    #: rule: a rule that could pin would make the operator's own mark unreadable.
    pinned: bool = False
    #: The token naming WHY the lane is admitting this. Stored on the entity, so a
    #: surface listing 40,000 followed pages can say which rule brought each one in
    #: rather than asking the operator to take the count on faith.
    reason: str | None = None


def ensure_entity(
    lane: Session,
    external_id: str,
    *,
    title: str | None = None,
    qid: str | None = None,
    language: str | None = None,
    country_alpha3: str | None = None,
    pinned: bool = False,
    admitted_reason: str | None = None,
) -> VersionedEntity:
    """Get or create the tracked entity for ``external_id``.

    Fills a NULL, never overwrites a value. The rule is the recorded
    qualification one, one subject over: an existing row's ``title`` may have been
    corrected by an operator, and a later automated read must not revert it.
    ``pinned`` is the exception and is deliberately one-way here — a caller asking
    to pin means it; unpinning is its own action, not a side effect of a read.
    """
    row = lane.execute(
        select(VersionedEntity).where(VersionedEntity.external_id == external_id)
    ).scalar_one_or_none()
    if row is None:
        row = VersionedEntity(
            external_id=external_id,
            title=title,
            qid=qid,
            language=language,
            country_alpha3=country_alpha3,
            pinned=pinned,
            admitted_reason=admitted_reason,
        )
        lane.add(row)
        lane.flush()
        return row
    if title and not row.title:
        row.title = title
    if qid and not row.qid:
        row.qid = qid
    if language and not row.language:
        row.language = language
    if country_alpha3 and not row.country_alpha3:
        row.country_alpha3 = country_alpha3
    if pinned:
        row.pinned = True
    if admitted_reason and not row.admitted_reason:
        # FILLS A NULL, never overwrites. A page admitted for one reason and later
        # matching another was admitted ONCE, and rewriting the record of that to
        # the newest matching rule would erase the history the column exists to keep.
        row.admitted_reason = admitted_reason
    return row


def store_version(
    lane: Session,
    adapter: VersionedAdapter,
    entity: VersionedEntity,
    version: FetchedVersion,
    *,
    corpus: Session | None = None,
) -> tuple[str, int | None]:
    """Store one fetched version in the LANE and, given a corpus session, index it.

    TWO SESSIONS, NAMED, BECAUSE THERE ARE TWO FILES. ``lane`` writes
    ``wiki.db``/``law.db``/``osm.db``; ``corpus`` writes ``corpus.db`` through the
    existing ``index_article`` path. Passing one session for both would be a
    silent bug the type system cannot see — and hiding the second behind a global
    would hide exactly the architecture Q719/Q1004 are about. ``corpus=None`` means
    "store the version, index nothing", which is a real mode (a lane catching up on
    history it does not want in the corpus yet).

    THEY ARE NOT ONE TRANSACTION, AND THEY CANNOT BE. Two SQLite files have two
    transactions; there is no two-phase commit here and none is pretended. The
    order is chosen so the failure mode is the recoverable one: the Article is
    written FIRST and the lane revision second, so a crash between them leaves a
    corpus article with no lane revision pointing at it — which the next pass
    re-links, because ``upsert_wiki_corpus_article`` is idempotent on the content
    hash. The other order would leave a lane revision claiming an ``article_id``
    that was never committed, which nothing later can detect.

    Returns ``(outcome, article_id)`` where outcome is ``baseline`` | ``revision`` |
    ``unchanged``.

    ``unchanged`` is a REAL outcome, not a failure: a source can publish a new
    version whose text is identical to the one we hold (a null edit; a template
    change that our reduction drops). The change was already recorded by the feed,
    so nothing is lost by declining to store a duplicate body — and storing one
    would put a row in the timeline that a reader opening the diff would find empty
    with no explanation.
    """
    base = revmod.baseline_for(lane, entity.id)
    if base is None:
        article_id = adapter.to_article(corpus, version) if corpus is not None else None
        row = revmod.capture_baseline(
            lane,
            entity,
            revision_ref=version.revision_ref,
            text=version.text,
            revised_at=version.revised_at,
        )
        entity.last_checked_at = _utcnow()
        # The baseline has no article column: the ARTICLE is the latest state and
        # the baseline is the anchor. Linking it would make the corpus row read as
        # a record of the FIRST version forever.
        _LOG.debug("baseline %s, corpus article %s", row.revision_ref, article_id)
        return ("baseline", article_id)

    held = revmod.previous_ingested(lane, entity.id)
    # The hash comparison is guarded by the two None checks rather than nested under
    # them (SIM102): a lane that holds a version's METADATA without its TEXT is a real
    # state, and it is not the same as holding no previous version at all.
    if (
        held is not None
        and held[1] is not None
        and revmod.content_hash(held[1]) == revmod.content_hash(version.text)
    ):
        entity.last_checked_at = _utcnow()
        return ("unchanged", None)

    article_id = adapter.to_article(corpus, version) if corpus is not None else None
    revmod.record_revision(
        lane,
        entity,
        revision_ref=version.revision_ref,
        text=version.text,
        revised_at=version.revised_at,
        article_id=article_id,
    )
    return ("revision", article_id)


def _store_facts(lane: Session, adapter: VersionedAdapter, entity: VersionedEntity, version: FetchedVersion) -> None:
    """Hand a version's facts back to the adapter that read them, in the version's savepoint.

    LANE-AGNOSTIC BY DESIGN: the substrate neither names nor reads a fact. A lane that
    has facts implements ``store_facts(lane, entity_id, version)``; a lane without the
    hook, or a version that carries none, stores nothing. Called on every successful
    outcome, ``unchanged`` included, because a page's facts (its protection, its
    categories) can change while its text does not. A version may also carry facts the
    source was asked for and answered without, which the hook clears. A failure here rolls
    the version back with it, so a stored version never claims facts that were not written.
    """
    if not version.facts and not version.facts_unanswered:
        return
    hook = getattr(adapter, "store_facts", None)
    if hook is None:
        return
    hook(lane, entity.id, version)


def run_feed_once(
    lane: Session,
    adapter: VersionedAdapter,
    feed: str,
    *,
    corpus: Session | None = None,
    budget: ReadBudget | None = None,
    admit: Callable[[FeedChange], Admission | None] | None = None,
    text_policy: Callable[[VersionedEntity], tuple[bool, str | None]] | None = None,
    fetch_deadline: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    catch_up: int = 0,
    attempts: dict[int, float] | None = None,
    store_failures: dict[int, int] | None = None,
) -> PassResult:
    """One pass: read the feed, record every change, fetch what the budget allows.

    THE ORDER IS THE HONESTY. Changes are recorded FIRST, in full, before a single
    text is fetched — so a pass that dies half way through fetching still leaves a
    complete record of what it was told, and the next pass can tell which of those
    it has not yet stored. Fetching first and recording after would lose exactly the
    changes a crash interrupted, with nothing anywhere to say they existed.

    ``admit`` lets a lane start following something it was merely TOLD about. It runs
    BEFORE the batch is recorded, so a page admitted on the edit that first mentions
    it has that very change linked to it — running it afterwards would leave the
    admitting change orphaned and the page would wait for its NEXT edit before any
    text arrived. It exists because S04-09's HOT tier (Q707) is a rule the operator
    set once — "follow the pages my corpus mentions" — and the default without it is
    unchanged: no callback, no lane ever grows by itself.

    ``text_policy`` answers "fetch this entity's text?" and, when the answer is no,
    says WHY in a word the caller chose. It runs INSIDE the per-entity loop, after
    the budget allowance, because the two refusals are different and both belong on
    the record. An adapter must never express either of them by returning ``None``
    from ``fetch_version``: that value means the source says the thing is GONE, and
    a lane that said "gone" when it meant "not this tier" would mark live pages
    deleted.
    """
    from src.ingest import kill_switch_engaged_since, kill_switch_epoch

    budget = budget or ReadBudget()
    result = PassResult(feed=feed)

    since = feedmod.stored_token(lane, feed)
    batch = adapter.read_changes(feed=feed, since=since, budget=budget)

    # Every entity this lane already KNOWS gets an id — including ones it is not
    # currently watching. This query deliberately does NOT filter on ``watching``:
    # a change to a page the operator unwatched still belongs to that page, and
    # orphaning it would throw away an attribution we have in hand. ``watching``
    # governs FETCHING, one layer down, where the bandwidth is actually spent.
    #
    # What it does NOT do is CREATE entities. A feed reports changes to things
    # nobody asked to follow, and materialising an entity for each would make the
    # watch list grow by itself — what this lane follows is the operator's choice.
    wanted = {c.external_id for c in batch.changes if c.external_id}
    entity_ids: dict[str, int] = {}
    if wanted:
        for row in lane.execute(
            select(VersionedEntity).where(VersionedEntity.external_id.in_(list(wanted)))
        ).scalars():
            entity_ids[row.external_id] = row.id

    # ADMISSION, before the batch is recorded. See the docstring for why the order
    # matters: a page admitted here has its admitting change linked to it, and one
    # admitted after ``record_batch`` would not.
    if admit is not None:
        for change in batch.changes:
            eid = change.external_id
            if not eid or eid in entity_ids:
                continue
            decision = admit(change)
            if decision is None:
                continue
            row = ensure_entity(
                lane,
                eid,
                title=decision.title,
                qid=decision.qid,
                language=decision.language,
                country_alpha3=decision.country_alpha3,
                pinned=decision.pinned,
                admitted_reason=decision.reason,
            )
            lane.flush()
            entity_ids[eid] = row.id
            result.entities_admitted += 1

    ingest = feedmod.record_batch(lane, batch, entity_ids=entity_ids)
    result.changes_recorded = ingest.recorded
    result.changes_duplicate = ingest.duplicates
    result.changes_unknown_kind = ingest.unknown_kind
    result.gap_recorded = ingest.gap_recorded
    lane.flush()

    # Which KNOWN entities actually changed in this batch, oldest change first so
    # a budget spends itself on the longest-waiting page rather than on whichever
    # the source happened to list first.
    touched: list[str] = []
    seen: set[str] = set()
    # THE BACKLOG FIRST, oldest waiting first. A text that a time bound (or a failed fetch)
    # left unfetched has its change recorded with ``ingested_revision_id`` still NULL, and
    # nothing else ever comes back for it: without this, a page admitted on its first edit
    # whose baseline was deferred would have no text until it happened to change again --
    # the outcome ``admit`` exists to prevent. Opt-in (``catch_up`` > 0), so a lane that
    # never bounds its fetching (law, OSM) behaves exactly as before.
    #
    # Skipped when this feed's time is already spent (the read is outside the bound, and there
    # is no time to fetch what it would find). Backlog-only pages are NOT counted as deferred
    # or withheld below: they were counted on the pass that first left them, and counting them
    # again every 30 s would report the same page thousands of times.
    batch_ids = {c.external_id for c in batch.changes}
    backlog_only: set[str] = set()
    if catch_up > 0 and not (fetch_deadline is not None and monotonic() >= fetch_deadline):
        now = monotonic()
        recent: set[int] = set()
        if attempts is not None:
            for entity_key, at in list(attempts.items()):
                if now - at < backlog_cooldown(store_failures.get(entity_key, 0) if store_failures else 0):
                    recent.add(entity_key)
                else:
                    del attempts[entity_key]
        for backlog_id, backlog_entity in _unfetched_entities(lane, feed, catch_up, exclude=recent):
            if backlog_id not in seen:
                seen.add(backlog_id)
                touched.append(backlog_id)
                entity_ids.setdefault(backlog_id, backlog_entity)
                if backlog_id not in batch_ids:
                    backlog_only.add(backlog_id)
        result.text_backlog = len(backlog_only)
    # A change the feed already held (a replay, row 828) is not a reason to fetch: the pass that first recorded it touched its
    # page, and a text it left unfetched is the backlog's above.
    already = ingest.duplicate_refs
    for change in sorted(
        (c for c in batch.changes if c.external_id in entity_ids and c.change_ref not in already),
        key=lambda c: (c.occurred_at is None, c.occurred_at),
    ):
        if change.external_id not in seen:
            seen.add(change.external_id or "")
            touched.append(change.external_id or "")

    allowance = budget.max_versions if budget.max_versions is not None else len(touched)
    for external_id in touched:
        if allowance <= 0:
            if external_id not in backlog_only:
                result.text_deferred += 1
            continue
        entity = lane.get(VersionedEntity, entity_ids[external_id])
        if entity is None or not entity.watching:
            continue
        if text_policy is not None:
            fetch, why = text_policy(entity)
            if not fetch:
                # WITHHELD, not deferred and not a gap. The reason is the caller's
                # own word and is counted under it; an empty reason is stored as
                # ``"unstated"`` rather than dropped, because a withheld text with
                # no reason anywhere is the shape this whole family of counters
                # exists to prevent.
                if external_id not in backlog_only:
                    result.text_withheld += 1
                    key = why or "unstated"
                    result.text_withheld_reasons[key] = result.text_withheld_reasons.get(key, 0) + 1
                continue
        # A TIME BOUND ON FETCHING, beside the count bound, checked where a request is about
        # to be made: AFTER the watching and policy refusals, so an unwatched page and a text
        # the storage budget refused are never relabelled "deferred" (the module docstring
        # forbids exactly that merge). A feed that resumes behind a backlog touches thousands
        # of pages, each one polite request, and without a bound the pass -- and everything
        # the caller runs after it -- waits for all of them. Changes are already recorded, so
        # an unfetched text is counted under ``text_deferred`` and is picked up by the next
        # pass's backlog (``catch_up``); a fetch already in flight is not interrupted.
        if fetch_deadline is not None and monotonic() >= fetch_deadline:
            if external_id not in backlog_only:
                result.text_deferred += 1
            continue
        # THE ATTEMPT IS REMEMBERED (in this process, by the caller's ``attempts`` map), not
        # written to ``last_checked_at``: that column means "a text was fetched and stored",
        # and the backlog is exactly the changes newer than it. A page that fails at ANY later
        # step (the fetch, the store, the link) is left alone for ``BACKLOG_COOLDOWN_S`` instead
        # of heading every pass; a restart forgets it, which costs one more try.
        if attempts is not None:
            attempts[entity.id] = monotonic()
        # The text is covered only up to when the fetch BEGAN (less a margin for the source's
        # whole-second times and a little clock skew): an edit that lands while we fetch, store or
        # index is not in the text we got, and stamping "now" afterwards would call it covered.
        covered_through = _utcnow() - timedelta(seconds=COVERED_MARGIN_S)
        epoch = kill_switch_epoch()  # this fetch's window (R617, R614): a Stop pressed and cleared again inside it is a Stop
        try:
            version = adapter.fetch_version(external_id)
        except TransportStopped:
            # R772(a): the run's transport changed. Not this page's failure, exactly as for a Stop (below): the attempt is forgotten,
            # it is not counted as an error, and the pass stops fetching (every later fetch would be refused the same way). What the
            # pass already holds is still stored; the caller sees the stopped run at its next check and holds the lane.
            _LOG.info("fetching entity %s was stopped: the transport changed", entity.id)
            if attempts is not None:
                attempts.pop(entity.id, None)
            break
        except Exception as exc:  # noqa: BLE001 - one entity must not end the pass
            if kill_switch_engaged_since(epoch):
                # R617: the Stop's failure, not the page's. The attempt is forgotten (the catch-up would hold the page back for
                # BACKLOG_COOLDOWN_S), it is not counted as an error, and the pass stops fetching: with the switch still engaged every
                # later fetch would be refused the same way. The change is already recorded with no text, which the catch-up asks
                # for again. The cost: a genuine failure sharing the window with a Stop is asked again.
                log_failure(_LOG, f"fetching entity {entity.id} was cut by the network kill switch", exc, level=logging.INFO, quotes_input=True)
                if attempts is not None:
                    attempts.pop(entity.id, None)
                break
            log_failure(_LOG, f"fetching entity {entity.id} failed", exc, level=logging.WARNING, quotes_input=True)
            result.errors.append(f"{external_id}: {type(exc).__name__}")
            continue
        allowance -= 1
        if version is None:
            # The source says it is gone. Recorded as a change by the feed; the
            # entity keeps its history, because deleting it would destroy evidence.
            #
            # THE COUNT IS NOT THE MARK. ``deleted_reported`` lives for the length of
            # this pass and is then a number in a log; Q713 asks for the page to BE
            # marked, which only a column can do. Without it, a reader coming back
            # tomorrow sees an entity whose text simply stopped changing — the exact
            # shape of a page nobody edits, which is a different fact entirely.
            if entity.deleted_at is None:
                entity.deleted_at = _utcnow()
                # FLUSHED HERE, not left to the caller's commit. A pass that dies
                # after this point — a later entity raising, a kill switch, a crash —
                # would otherwise lose the one fact this iteration learned, and the
                # next pass would see a page that merely stopped changing.
                lane.flush()
            result.deleted_reported += 1
            continue
        if entity.deleted_at is not None:
            # The source answered with a version, so the page is back. The column
            # tracks the SOURCE's current state, not our history of it.
            entity.deleted_at = None
            lane.flush()
        # ONE PAGE'S STORE FAILING must not end the pass, leave the session needing a rollback
        # for the feeds after it, or (with the catch-up) be asked for again at the head of every
        # pass: its lane writes run in a SAVEPOINT (the corpus index path commits on its own, so
        # it gets none), and a failure is named and moved on from.
        entity_id = entity.id  # read before a failure can leave the session unable to load it
        lane_sp = lane.begin_nested()
        try:
            outcome, article_id = store_version(lane, adapter, entity, version, corpus=corpus)
            _store_facts(lane, adapter, entity, version)
            _link_ingested(lane, feed, external_id, entity.id)
            # On EVERY successful path (a revision already held, an unchanged text, a baseline),
            # so the backlog's "newer than the stored text" is decided in one place.
            entity.last_checked_at = covered_through
            lane_sp.commit()
            if store_failures is not None:
                store_failures.pop(entity.id, None)
        except Exception as exc:  # noqa: BLE001 - one entity must not end the pass
            # UNCONDITIONALLY: a failure raised inside a flush leaves the savepoint INACTIVE,
            # and skipping the rollback then leaves the session needing one, so every later
            # query (this feed's and the next feeds') raises and the whole drain rolls back.
            try:
                lane_sp.rollback()
            except Exception as rollback_exc:
                log_failure(_LOG, f"the savepoint rollback of entity {entity_id} failed after a failure", rollback_exc, quotes_input=True)
                log_failure(_LOG, f"the failure the savepoint rollback of entity {entity_id} followed", exc, quotes_input=True)
                raise LaneTransactionLost(
                    f"entity {entity_id}: {type(exc).__name__}; then the savepoint rollback "
                    f"failed: {type(rollback_exc).__name__}"
                ) from None
            if corpus is not None and hasattr(corpus, "rollback"):
                # The corpus index path commits per article, so nothing already stored is lost
                # here; what this clears is a session a failed flush left pending-rollback.
                try:
                    corpus.rollback()
                except Exception as rollback_exc:  # noqa: BLE001 - the original failure is the one to report
                    log_failure(_LOG, "the corpus session could not be rolled back", rollback_exc, level=logging.DEBUG)
            broke = constraint_of(exc)
            failures = 0
            if store_failures is not None:
                failures = store_failures[entity.id] = store_failures.get(entity.id, 0) + 1
            log_failure(
                _LOG,
                f"storing entity {entity_id} failed"
                + (f" ({broke})" if broke else "")
                + (f", {failures} in a row: the catch-up asks for it again after {backlog_cooldown(failures) / 60:.0f} min (a new edit to it still brings it back sooner)" if failures > 1 else ""),
                exc,
                level=logging.WARNING,
                quotes_input=True,
            )
            result.errors.append(f"{external_id}: store: {type(exc).__name__}" + (f" ({broke})" if broke else ""))
            continue
        if outcome == "baseline":
            result.baselines_captured += 1
        elif outcome == "revision":
            result.revisions_stored += 1
        else:
            result.revisions_unchanged += 1
        if article_id is not None:
            result.articles_indexed += 1

    return result


#: Seconds a followed page is left alone after the catch-up last ATTEMPTED it (this process's
#: own memory, never stored) before the backlog asks for it again. Its backoff: a page that
#: keeps failing, or the source answering 429, is not re-asked on every 30 s drain. It binds the
#: catch-up only: a page in the current batch is not held back by it (though the catch-up's
#: pages are tried first within the feed's time share).
BACKLOG_COOLDOWN_S: float = 300.0


def backlog_cooldown(store_failures: int) -> float:
    """Seconds a page is left alone after its last attempt, given how many times in a row its STORE has failed in this process.

    A page that failed to store is not asked for every ``BACKLOG_COOLDOWN_S``: the wait doubles with each consecutive failure (the 2026-11-07
    Windows run had three pages fail with an IntegrityError every drain they were asked for, 18, 10 and 9 times in 3.4 h, each one a fetch
    and a rolled-back savepoint). A store that works clears the count, and a restart forgets it, which costs one more try. The exponent stops
    at 16 only so the float cannot overflow; that is a wait of 2 years, never a limit anyone meets."""
    if store_failures <= 0:
        return BACKLOG_COOLDOWN_S
    return BACKLOG_COOLDOWN_S * (2.0 ** min(store_failures, 16))


_CONSTRAINT_RE = re.compile(r"^(UNIQUE|NOT NULL|CHECK|FOREIGN KEY) constraint failed(?:: ([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)?(?:, [A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)?)*))?$")


def constraint_of(exc: BaseException) -> str | None:
    """The constraint an integrity failure broke, as ``"UNIQUE on table.column"``, or ``None`` when ``exc`` is not one or SQLite's line is not
    in its fixed shape. Only the kind and the table.column names are read, from a line that has to match whole; a driver text in any other
    shape (one that could carry a value) is not repeated, so a log line built from this holds names and never page text."""
    from sqlalchemy.exc import IntegrityError

    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, IntegrityError):
            line = str(getattr(cur, "orig", "") or "").strip()
            m = _CONSTRAINT_RE.match(line)
            if m is None:
                return "an integrity constraint (not named by the driver)"
            kind, where = m.group(1), m.group(2)
            return f"{kind} on {where}" if where else kind
        cur = cur.__cause__ or cur.__context__
    return None

#: Seconds taken off the fetch's start time when it is recorded as the time a text is good
#: through: the source's times are whole seconds and its clock is not ours. The price is one
#: extra fetch of a page edited within this margin of its own fetch.
COVERED_MARGIN_S: float = 2.0


def _unfetched_entities(
    lane: Session, feed: str, limit: int, *, exclude: Collection[int] = ()
) -> list[tuple[str, int]]:
    """``(external_id, entity_id)`` of followed entities holding a change NEWER than the last
    text stored for them, the longest-unchecked first.

    "Newer than the last stored text" is ``VersionedChange.occurred_at > last_checked_at``
    (or no text stored yet): ``last_checked_at`` is written only when a text was fetched and
    stored, and a text fetched at T reflects every edit that occurred before T. It is NOT
    ``ingested_revision_id IS NULL``, which is also NULL for every page that only has a
    baseline and for every re-fetch that found the text unchanged, so a read on it would
    hand back every followed page for ever.

    Driven from the ENTITIES (the followed set: thousands) with one ``EXISTS`` per entity,
    which seeks ``ix_versioned_change_entity_time (entity_id, occurred_at)`` straight past
    the changes a fetch already covered, never a scan of the feed's changes (millions, most
    for pages nobody follows). A page the source reported GONE (``deleted_at``) is excluded,
    or it would be asked for again on every pass for ever, and so are the ids in ``exclude``
    (attempted within ``BACKLOG_COOLDOWN_S``).
    """
    from sqlalchemy import and_, exists, func, literal, or_

    # COALESCE, not ``last_checked_at IS NULL OR ...``: an OR keeps the planner from seeking the
    # range on ``occurred_at`` and it walks every change of every followed page instead.
    epoch = literal(datetime(1970, 1, 1, tzinfo=UTC), type_=VersionedEntity.last_checked_at.type)
    newer = exists().where(
        VersionedChange.entity_id == VersionedEntity.id,
        VersionedChange.feed == feed,
        VersionedChange.occurred_at > func.coalesce(VersionedEntity.last_checked_at, epoch),
    )
    # A page never stored whose changes carry NO time is waiting too (NULL compares as nothing).
    never_stored = and_(
        VersionedEntity.last_checked_at.is_(None),
        exists().where(
            VersionedChange.entity_id == VersionedEntity.id, VersionedChange.feed == feed
        ),
    )
    waiting = or_(newer, never_stored)
    query = select(VersionedEntity.external_id, VersionedEntity.id).where(
        VersionedEntity.watching.is_(True),
        VersionedEntity.deleted_at.is_(None),
        waiting,
    )
    if exclude:
        query = query.where(VersionedEntity.id.not_in(list(exclude)))
    rows = lane.execute(
        query.order_by(
            VersionedEntity.last_checked_at.asc().nullsfirst(), VersionedEntity.id
        ).limit(limit)
    ).all()
    return [(str(r[0]), int(r[1])) for r in rows if r[0]]


def _link_ingested(lane: Session, feed: str, external_id: str, entity_id: int) -> None:
    """Point this entity's un-ingested changes at the version they produced.

    Best effort and deliberately coarse: a pass that fetched the CURRENT text has
    covered every change up to it, so every un-ingested change for this entity is
    marked against the newest revision. Claiming a one-to-one mapping between a
    change row and a revision row would be a fabrication — a single fetch can
    subsume a dozen edits, and which of them the text reflects is not knowable from
    a current-text read.
    """
    newest = lane.execute(
        select(revmod.VersionedRevision)
        .where(revmod.VersionedRevision.entity_id == entity_id)
        .order_by(
            revmod.VersionedRevision.revised_at.desc().nullslast(),
            revmod.VersionedRevision.id.desc(),
        )
        .limit(1)
    ).scalar_one_or_none()
    if newest is None:
        return
    for change in lane.execute(
        select(VersionedChange).where(
            VersionedChange.entity_id == entity_id,
            VersionedChange.feed == feed,
            VersionedChange.ingested_revision_id.is_(None),
        )
    ).scalars():
        change.ingested_revision_id = newest.id
