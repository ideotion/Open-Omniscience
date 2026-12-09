"""The stream-backed lane adapter: a firehose on one side, the substrate on the other.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The substrate PULLS (``read_changes(feed, since, budget) -> ChangeBatch``) and
EventStreams PUSHES. This module is the one place those two shapes meet, and it is a
module rather than a few lines at a call site because the meeting point is where a
stream quietly loses data: a buffer with no ceiling becomes a memory figure, and a
buffer with a ceiling and no accounting becomes a silent hole.

THE BUFFER IS BOUNDED AND ITS OVERFLOW IS PUBLISHED. When the reader falls behind the
firehose, the oldest buffered changes are dropped — there is no other option that
does not end in an OOM — and every drop is COUNTED and turned into a
``GapReport(reason="budget")`` on the next batch. So the lane's own record says "we
stopped looking between here and here" instead of showing an unbroken sequence with a
stretch missing from the middle. That is the same distinction the substrate's gap
machinery exists for; this module simply refuses to be the place it is lost.

Q713 = a ("tracked from the stream's log events; a deleted page keeps its last text
and is marked deleted") is implemented HERE rather than in the substrate, because
``delete`` and ``move`` are MediaWiki's vocabulary. The substrate already carries
both in ``KNOWN_CHANGE_KINDS``; what this module adds is what they MEAN for a wiki
entity, and the meaning is deliberately conservative: a delete sets ``missing`` and
leaves every stored revision alone, and a move rewrites the title while keeping the
page id — which is the whole reason Q715 keys on the id.

NO NETWORK IN THIS FILE. The stream is handed in, the client is handed in. That is
what keeps Q1018's "runs end to end in CI without a socket" true of the pipeline and
not only of the parts nobody wired.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections import deque
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from src.versioned.adapters.base import FetchedVersion, ReadBudget
from src.versioned.feed import ChangeBatch, FeedChange, GapReport
from src.wiki.identity import external_id_for, legacy_external_id_for, parse_external_id
from src.wiki.stream import StreamChange

_LOG = logging.getLogger("wiki.lane")

#: The i18n KEYS this lane owes its reader (Q726 = a). Keys, never sentences: the
#: record of what an operator was shown has to survive a locale change.
WIKI_DISCLOSURE_KEYS: tuple[str, ...] = (
    "Wikipedia text is licensed CC BY-SA 4.0; the reader links to the page history.",
    "This lane records every change it is told about, and fetches the text of some.",
    "A version this lane did not fetch is shown as a gap, never as no change.",
    "Wikimedia's API and stream are public services this app uses under their own etiquette, not under robots.txt.",
)

#: How many changes one edition may buffer before the oldest are dropped AND a gap
#: is published. Sized for the measured order of the firehose rather than guessed:
#: the answer sheet's SEARCH-VERIFIED figure is enwiki at ~80-160 k edits/day, i.e.
#: roughly 1-2 a second, and the other eleven together are of the same order (FROM
#: MEMORY, unconfirmed here). 20,000 is therefore several HOURS of one edition's
#: changes — long enough that a drop means the reader is genuinely broken, short
#: enough that the buffer is tens of megabytes rather than gigabytes.
DEFAULT_BUFFER_MAX: int = 20_000


def feed_name(edition: str) -> str:
    """``stream:<edition>``. Distinct from the adapter's ``recentchanges:<edition>``.

    Two names, because they are two feeds with two cursors and two retention stories.
    A shared name would make a gap in the fallback look like a gap in the stream —
    and Q727 is precisely about moving between them.
    """
    return f"stream:{edition}"


def edition_of(feed: str) -> str:
    """``stream:en`` -> ``en``."""
    prefix, _, code = feed.partition(":")
    if prefix != "stream" or not code:
        raise ValueError(f"not a wiki stream feed name: {feed!r}")
    return code


#: The declared width of ``VersionedCursor.token`` / ``VersionedChange.cursor_token``.
#: Kept here as a NAMED number so the refusal below cannot drift away from the column
#: it protects; ``tests/test_wiki_stream.py`` asserts the two are equal.
CURSOR_TOKEN_MAX: int = 256

#: How many distinct titles one entity's seen-list keeps per batch. See the
#: ``_seen`` comment: a page renamed back and forth would otherwise grow one list
#: without limit, and the earliest names are the ones a corpus mention matches.
SEEN_TITLES_MAX: int = 8


def change_token(change: StreamChange) -> str | None:
    """The cursor position for one change: the stream's OWN event id.

    ``Last-Event-ID`` is the only token EventStreams accepts for a resume, so it is
    the only honest cursor. A token of ours (a timestamp, a revid) would read back as
    a position and be refused by the service, which is the worst combination: it
    looks resumable and is not.

    A token too long for its column returns ``None`` rather than a truncation. A
    truncated resume token is the worst of the three outcomes available here: it
    LOOKS like a position, the service rejects or misreads it, and the lane resumes
    from somewhere it never chose while every counter reads normal. ``None`` means
    "this change carries no position", which the substrate already handles -- the
    cursor simply does not advance on it, and the next event with a usable token
    moves it. The refusal is counted by the caller, never silent.
    """
    token = change.event_id
    if token is None:
        return None
    if len(token) > CURSOR_TOKEN_MAX:
        _LOG.warning(
            "wiki stream: dropping a %d-character resume token (column holds %d); "
            "the cursor will not advance on this event",
            len(token),
            CURSOR_TOKEN_MAX,
        )
        return None
    return token


class StreamBuffer:
    """A bounded, thread-safe queue of changes for ONE edition, with honest overflow."""

    def __init__(self, *, maxlen: int = DEFAULT_BUFFER_MAX) -> None:
        #: Each change with the replay it came on (row 828): ``0`` for the live stream, else the number of the rewind
        #: (``WikiEventStream.request_rewind``) whose connection delivered it.
        self._items: deque[tuple[StreamChange, int]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        #: Changes dropped because the reader fell behind. Never reset by a read:
        #: it is the count the gap report is built from.
        self.dropped: int = 0
        #: The last token we HELD when a drop happened, and the first token we held
        #: after — the two ends of the hole, in the feed's own vocabulary.
        self.drop_from: str | None = None
        self.drop_to: str | None = None
        #: Row 828: the earliest and the latest event time (UTC milliseconds) among the changes this hole dropped. Times, not
        #: tokens, because the stream is read again from a TIME (EventStreams' ``since``), and a time is what says whether the
        #: hole is still inside the service's retention. ``None`` when no dropped change carried one.
        self.drop_from_ms: int | None = None
        self.drop_to_ms: int | None = None
        #: Every drop since this buffer was made, never reset.
        self.drops_total: int = 0
        #: Row 828. The replay being followed (``track``), and how far SAVING has reached on it: the largest, over the drained
        #: batches of that replay the lane reported SAVED (``confirm``), of the batch's EARLIEST event time. The earliest, not
        #: the latest, so one change dated wrongly cannot carry it past a stretch not yet stored; a batch handed out and not
        #: yet confirmed is ``_pending``. Changes of the live stream or of another replay never move it.
        self.tracked: int = 0
        self.tracked_out_ms: int | None = None
        #: Set when the followed replay can no longer vouch for what it saved: a change of it was dropped, or a batch was handed
        #: out and never saved (``discard``, ``mark_failed``). ``tracked_out_ms`` then stays where it was, the last point
        #: up to which everything was saved, and moves no more until the next ``track``.
        self.tracked_broken: bool = False
        self._pending_ms: int | None = None
        self._awaiting: bool = False
        #: A confirmed batch is SAVED IN THE DRAIN'S TRANSACTION, not yet committed: its time is held here and moves
        #: ``tracked_out_ms`` only on ``commit`` (after the lane's commit succeeded). A failed commit drops it.
        self._staged_ms: int | None = None
        self._saved_this_drain: bool = False
        #: Whether the last batch this buffer handed out was NOT saved (row 828: no re-read is asked for an edition whose
        #: drain is failing; it would only fail again).
        self.last_batch_failed: bool = False
        #: Row 842: changes of this edition whose handling raised on the stream thread, so they were never held here and the
        #: stream resumed after them. ``_unhandled`` gathers them, each as a stretch (its time twice, its stream id, its
        #: change ref), until ``take_unhandled`` hands them out to be recorded as gaps; ``_unhandled_out`` is what was handed
        #: out, kept until the lane commit that holds the rows succeeded. At most ``UNHANDLED_KEEP`` stretches each: past it a
        #: new one is joined to the last (earliest start, latest end, no ref), so a fault on every event costs a bounded list.
        #: ``unhandled_total`` counts them all, never reset.
        self.unhandled_total: int = 0
        self._unhandled: list[_Stretch] = []
        self._unhandled_out: list[_Stretch] = []
        self._unhandled_recorded: bool = False

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    @property
    def maxlen(self) -> int | None:
        return self._items.maxlen

    def track(self, replay: int) -> None:
        """Follow how far saving gets on replay ``replay``, from nothing."""
        with self._lock:
            self.tracked = int(replay)
            self.tracked_out_ms = None
            self.tracked_broken = False
            self._pending_ms = None
            self._awaiting = False
            self._staged_ms = None

    def confirm(self) -> None:
        """The batch last handed out was recorded IN THE DRAIN'S TRANSACTION (its ``record_batch`` succeeded). It is held
        until ``commit``: rows that roll back with a failed commit must never move ``tracked_out_ms``."""
        with self._lock:
            pending = self._pending_ms
            if self.tracked and not self.tracked_broken and pending is not None:
                self._staged_ms = pending if self._staged_ms is None else max(self._staged_ms, pending)
            self._pending_ms = None
            self._awaiting = False
            self._saved_this_drain = True

    def commit(self) -> None:
        """The lane's commit succeeded: what ``confirm`` held is now saved and may move ``tracked_out_ms``."""
        with self._lock:
            staged = self._staged_ms
            if (
                self.tracked
                and not self.tracked_broken
                and staged is not None
                and (self.tracked_out_ms is None or staged > self.tracked_out_ms)
            ):
                self.tracked_out_ms = staged
            self._staged_ms = None
            if self._saved_this_drain:
                self.last_batch_failed = False
            self._saved_this_drain = False
            if self._unhandled_recorded:
                self._unhandled_out = []
            self._unhandled_recorded = False

    def note_unhandled(self, when_ms: int | None, token: str | None, replay: int = 0, ref: str | None = None) -> None:
        """Row 842: a change of this edition was not handled (the stream thread's fault on it) and the stream goes on after
        it. On the followed replay it also breaks that replay: nothing later of it may read a gap as filled."""
        with self._lock:
            self.unhandled_total += 1
            if replay and int(replay) == self.tracked:
                self.tracked_broken = True
            _keep_stretch(self._unhandled, (when_ms, when_ms, token, ref))

    def take_unhandled(self) -> list[_Stretch]:
        """The unhandled changes to record now, each ``(from_ms, to_ms, stream id, change ref)``. It includes those handed out before
        whose commit did not succeed. ``unhandled_recorded`` then ``commit`` forget them."""
        with self._lock:
            for stretch in self._unhandled:
                _keep_stretch(self._unhandled_out, stretch)
            self._unhandled = []
            self._unhandled_recorded = False
            return list(self._unhandled_out)

    def unhandled_recorded(self) -> None:
        """What ``take_unhandled`` returned is in the drain's transaction (written, or already covered by a gap there)."""
        with self._lock:
            self._unhandled_recorded = True

    def discard(self) -> None:
        """The batch last handed out was NOT saved (its edition failed this drain): the followed replay is broken."""
        with self._lock:
            if self.tracked and self._awaiting:
                self.tracked_broken = True
            self._pending_ms = None
            self._awaiting = False
            self._saved_this_drain = False
            self.last_batch_failed = True

    def mark_failed(self) -> None:
        """The whole drain failed (or its commit did): nothing handed out since the last confirmation can be vouched for."""
        with self._lock:
            if self.tracked:
                self.tracked_broken = True
            self._pending_ms = None
            self._awaiting = False
            self._staged_ms = None
            self._saved_this_drain = False
            self.last_batch_failed = True

    def full(self) -> bool:
        """Whether the next push would drop the oldest change."""
        with self._lock:
            return self._items.maxlen is not None and len(self._items) >= self._items.maxlen

    def push(self, change: StreamChange, replay: int = 0) -> None:
        """Append, dropping the oldest when full and RECORDING that it happened."""
        with self._lock:
            if self._items.maxlen is not None and len(self._items) >= self._items.maxlen:
                oldest = self._items[0][0]
                if self.drop_from is None:
                    self.drop_from = change_token(oldest)
                self.dropped += 1
                self.drops_total += 1
                if self.tracked:
                    self.tracked_broken = True
                when = oldest.timestamp_ms
                if when is not None:
                    self.drop_from_ms = when if self.drop_from_ms is None else min(self.drop_from_ms, when)
                    self.drop_to_ms = when if self.drop_to_ms is None else max(self.drop_to_ms, when)
                # ``deque(maxlen=)`` would drop it for us; doing it explicitly is
                # what makes the count and the token real rather than inferred.
                self._items.popleft()
                self.drop_to = change_token(self._items[0][0]) if self._items else None
            self._items.append((change, int(replay)))

    def drain(self, limit: int | None = None) -> list[StreamChange]:
        """Remove and return up to ``limit`` changes, oldest first."""
        return [c for c, _ in self.drain_tagged(limit)]

    def drain_tagged(self, limit: int | None = None) -> list[tuple[StreamChange, int]]:
        """``drain``, each change with the replay it came from (0: the live stream)."""
        with self._lock:
            if limit is None or limit >= len(self._items):
                pairs = list(self._items)
                self._items.clear()
            else:
                pairs = [self._items.popleft() for _ in range(max(0, limit))]
            if self.tracked:
                if self._awaiting:
                    # The batch before this one was neither confirmed nor discarded: it was lost with its drain.
                    self.tracked_broken = True
                times = [c.timestamp_ms for c, r in pairs if r == self.tracked and c.timestamp_ms is not None]
                self._pending_ms = min(times) if times else None
                self._awaiting = True
            return pairs

    def take_gap(self) -> GapReport | None:
        """The overflow gap, if any, CLEARING it so it is reported exactly once."""
        with self._lock:
            if not self.dropped:
                return None
            # The state is cleared FIRST: a value that could not be turned into a report must not keep the next one from
            # being taken (row 828: a bad time raised here on every drain and wedged the edition).
            from_token, to_token, from_ms, to_ms = self.drop_from, self.drop_to, self.drop_from_ms, self.drop_to_ms
            self.dropped = 0
            self.drop_from = None
            self.drop_to = None
            self.drop_from_ms = None
            self.drop_to_ms = None
        return GapReport(
            reason="budget",
            from_token=from_token,
            to_token=to_token,
            from_time=_from_ms(from_ms),
            to_time=_from_ms(to_ms),
        )


#: Row 842: a stretch of changes that were not handled: its first and last time (UTC milliseconds, ``None`` when no change of
#: it carried one), the stream id of its first change, and the change's ref while it is ONE change (``None`` once joined).
_Stretch = tuple[int | None, int | None, str | None, str | None]

#: How many such stretches a buffer keeps apart between two drains; past it they are joined (``StreamBuffer.note_unhandled``).
UNHANDLED_KEEP: int = 32


def _keep_stretch(kept: list[_Stretch], new: _Stretch) -> None:
    """Add ``new`` to ``kept``; at ``UNHANDLED_KEEP`` it is joined to the last one: earliest start, latest end, first id."""
    if len(kept) < UNHANDLED_KEEP:
        kept.append(new)
        return
    last = kept[-1]
    starts = [t for t in (last[0], new[0]) if t is not None]
    ends = [t for t in (last[1], new[1]) if t is not None]
    kept[-1] = (min(starts) if starts else None, max(ends) if ends else None, last[2] if last[2] is not None else new[2], None)


def _from_ms(ms: int | None) -> datetime | None:
    """A UTC instant, or ``None`` for a value no ``datetime`` can hold."""
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None


def external_id_of(change: StreamChange) -> str | None:
    """The entity id one streamed change belongs to, or ``None`` when it names none.

    ONE function rather than an expression inlined wherever it is needed: the seen-map
    in :class:`WikiStreamAdapter` and the :class:`FeedChange` it builds must agree
    about which entity a change belongs to, and two copies of this three-branch
    decision are two chances to disagree — which would show up as a HOT page whose
    text never arrives, with nothing anywhere saying why.
    """
    if change.page_id is not None and change.page_id > 0:
        return external_id_for(change.wiki, change.page_id)
    if change.title:
        return legacy_external_id_for(change.wiki, change.title)
    return None


def to_feed_change(change: StreamChange, *, replay: bool = False) -> FeedChange:
    """One stream change in the substrate's vocabulary.

    ``external_id`` is the RULED one (Q715) whenever the event carries a page id, and
    the legacy title form ONLY when it does not — some log events omit it. That
    fallback is why :func:`src.wiki.identity.parse_external_id` must read both forms
    rather than the lane declaring a cut-over date it cannot enforce.

    ``replay``: the change came from a gap re-read (row 828), so it may already be stored under the ref an older build
    gave it. Only then are the older forms named; a live change is never matched against them.
    """
    external = external_id_of(change)
    ref = _change_ref(change)
    legacy = replay and ref.startswith((f"{change.wiki}:rc", f"{change.wiki}:l"))
    return FeedChange(
        change_ref=ref,
        change_kind=_change_kind(change),
        external_id=external,
        occurred_at=_when(change),
        cursor_token=change_token(change),
        byte_delta=change.delta_bytes,
        # THE TRANSITION (row 828): before this build a change with no revision was saved under the composite
        # (``<wiki>:<kind>:<title>:<ms>``, EXACT: it names the page and the millisecond) or its stream position
        # (``<wiki>:e<digest>``, which names nothing of the change and is matched by page, kind and time, one row for one).
        legacy_refs=(_composite_ref(change),) if legacy else (),
        legacy_ref_prefixes=(f"{change.wiki}:e",) if legacy else (),
    )


#: Facts built from a prop the API pages (``cllimit``/``imlimit``/``ellimit``): on a cut
#: answer they are partial, never a value to store.
_LIST_DERIVED_FACTS: tuple[str, ...] = ("categories", "image_count", "external_link_count")


class WikiStreamAdapter:
    """The ``VersionedAdapter`` the substrate drives for the stream. ``kind='wiki'``."""

    kind = "wiki"

    def __init__(
        self,
        *,
        client: Any,
        editions: Sequence[str],
        buffers: dict[str, StreamBuffer] | None = None,
        buffer_max: int = DEFAULT_BUFFER_MAX,
        extractor: Any | None = None,
    ) -> None:
        if not editions:
            raise ValueError("a wiki stream adapter needs at least one edition")
        self._client = client
        self._editions = tuple(editions)
        self._extractor = extractor
        self.buffers: dict[str, StreamBuffer] = buffers or {
            code: StreamBuffer(maxlen=buffer_max) for code in self._editions
        }
        #: The newest stream position this adapter has been TOLD about per edition,
        #: including for events it filtered. See ``read_changes`` for why.
        self._positions: dict[str, str] = {}
        self._positions_lock = threading.Lock()
        #: EVERY name the SOURCE used for each entity in the batch this adapter last
        #: drained: ``external_id -> (titles, page_id)``. Kept because the identity
        #: Q715 rules is ``(wiki, pageid)`` while every one of Q707's HOT sources
        #: speaks TITLES, and the stream is the one place both are in hand at once.
        #:
        #: ALL the titles, not the newest, and that is a MEASURED correction rather
        #: than caution. The recorded fixture moves page 101 from "Fixture Alpha" to
        #: "Fixture Alpha (renamed)" mid-batch; a map keeping only the last name
        #: offered the tier the new title alone, so a page the corpus plainly mentions
        #: was not admitted — and nothing anywhere would have said why. A move event
        #: carries only the NEW title (verified against the fixture's own payload), so
        #: the earlier edits in the same batch are the only in-batch record of the old
        #: one. What this still cannot do is match a page whose move happened BEFORE
        #: this run: the corpus then mentions a title the wiki no longer has, and no
        #: local lookup can bridge that. Stated rather than silently half-solved.
        #:
        #: Bounded twice: REPLACED on each ``read_changes`` rather than appended to,
        #: and at :data:`SEEN_TITLES_MAX` distinct names per id, keeping the FIRST
        #: seen — a move war would otherwise let one page's name list grow without
        #: limit, and the oldest names are the ones a corpus mention is likeliest to
        #: match.
        self._seen: dict[str, tuple[tuple[str, ...], int | None]] = {}

    # -- the contract ------------------------------------------------------- #
    def feeds(self) -> tuple[str, ...]:
        return tuple(feed_name(code) for code in self._editions)

    def note_position(self, edition: str, token: str | None) -> None:
        """Record where the stream is for ``edition``, whatever became of the event.

        Called for EVERY event the stream decodes, kept or filtered. Separate from
        :meth:`offer` on purpose: what we STORE and where we ARE are different facts,
        and conflating them is what left the cursor trailing the stream.
        """
        if not token or edition not in self.buffers:
            return
        with self._positions_lock:
            self._positions[edition] = token

    def offer(self, change: StreamChange, replay: int = 0) -> bool:
        """Hand one streamed change to its edition's buffer. ``False`` when unwatched.

        This is the stream's ``on_change`` callback. It returns rather than raises
        for an edition we do not watch, because the stream carries every wiki there
        is and an exception per foreign event would be the ordinary case.
        """
        buf = self.buffers.get(change.wiki)
        if buf is None:
            return False
        buf.push(change, replay)
        return True

    def note_unhandled(self, change: StreamChange, replay: int = 0) -> None:
        """Row 842, on the stream thread: handling ``change`` raised; its edition's buffer keeps it until the next drain
        records it as a gap (``gap_refetch.record_unhandled``). Never raises: it runs while a fault is being reported."""
        buf = self.buffers.get(change.wiki)
        if buf is None:
            return
        try:
            ref: str | None = _change_ref(change)
        except Exception:  # noqa: BLE001 - whatever broke the handling may break this too: the change is kept without a ref
            ref = None
        token = change.event_id
        buf.note_unhandled(change.timestamp_ms, token if token and len(token) <= CURSOR_TOKEN_MAX else None, replay, ref)

    def confirm_saved(self, feed: str) -> None:
        """The batch just read from ``feed`` was recorded in the drain's transaction; ``commit_saved`` makes it count (row
        828: only a COMMITTED batch moves a gap re-read forward)."""
        buf = self.buffers.get(edition_of(feed))
        if buf is not None:
            buf.confirm()

    def commit_saved(self) -> None:
        """The drain's lane commit succeeded: every batch ``confirm_saved`` held is saved now (row 828)."""
        for buf in self.buffers.values():
            buf.commit()

    def discard_unsaved(self, feed: str) -> None:
        """The batch just read from ``feed`` was NOT recorded (its edition failed this drain)."""
        buf = self.buffers.get(edition_of(feed))
        if buf is not None:
            buf.discard()

    def drain_failed(self) -> None:
        """The whole drain failed, or its commit did: no batch since the last confirmation was saved."""
        for buf in self.buffers.values():
            buf.mark_failed()

    def read_changes(self, *, feed: str, since: str | None, budget: ReadBudget) -> ChangeBatch:
        """Drain one edition's buffer into a batch.

        ``since`` is NOT used to filter. The stream already resumed from it — the
        service replayed from that id and sent us only what follows — so filtering
        again here would drop changes on a second, independent comparison of a token
        whose ordering this app does not define. That is the recorded defect the
        ``recentchanges`` adapter was corrected for twice; it is not repeated by
        re-deriving it, it is avoided by not comparing at all. The substrate's
        ``change_ref`` dedup is what makes a replayed overlap free.
        """
        code = edition_of(feed)
        buf = self.buffers.get(code)
        if buf is None:
            raise ValueError(f"{feed!r} is not a feed of this adapter")
        tagged = buf.drain_tagged(budget.max_requests if budget.max_requests else None)
        drained = [c for c, _ in tagged]
        changes = [to_feed_change(c, replay=bool(r)) for c, r in tagged]
        self._seen = {}
        for c in drained:
            eid = external_id_of(c)
            if not eid:
                continue
            titles, page_id = self._seen.get(eid, ((), None))
            if c.title and c.title not in titles and len(titles) < SEEN_TITLES_MAX:
                titles = titles + (c.title,)
            self._seen[eid] = (titles, page_id if page_id is not None else c.page_id)
        last_token = None
        for change in reversed(changes):
            if change.cursor_token:
                last_token = change.cursor_token
                break
        # THE CURSOR MUST ADVANCE PAST WHAT WE DELIBERATELY FILTERED, and this line
        # is the reason the adapter is told the stream's position at all. MEASURED on
        # the fixture: the last six events were a foreign edition, a category, a
        # redirect, a malformed body and an event of another type, so the newest KEPT
        # change sat six events behind the stream's own head. Storing that as the
        # cursor is safe for a moment and wrong over days -- an edition that is quiet
        # while the others are busy would hold a cursor further and further back,
        # until it fell outside EventStreams' retention and the lane reported a GAP
        # over a stretch in which nothing was missed. A fabricated gap is exactly as
        # dishonest as a fabricated measurement.
        #
        # Only used when the drain produced no positioned change of its own, and only
        # for a position the stream has actually PASSED, so it can never jump ahead of
        # what was read. ``since`` remains the floor: the cursor never goes backwards
        # to ``None``, which the substrate reads as a cold start.
        if last_token is None and self._positions.get(code):
            last_token = self._positions[code]
        return ChangeBatch(
            feed=feed,
            changes=tuple(changes),
            next_token=last_token or since,
            resumed_from=since,
            gap=buf.take_gap(),
        )

    def seen(self, external_id: str) -> tuple[tuple[str, ...], int | None]:
        """Every name the source used for ``external_id`` in the batch just drained.

        ``((), None)`` for an id this adapter has not just seen — an absence, not an
        error, and callers treat it as "decide without a title" rather than inventing
        one. The titles are in FIRST-SEEN order, so ``[0]`` is the oldest name in this
        batch and ``[-1]`` the newest.
        """
        return self._seen.get(external_id, ((), None))

    def fetch_version(self, external_id: str) -> FetchedVersion | None:
        """The current wikitext of one page, or ``None`` when the wiki says it is gone."""
        ident = parse_external_id(external_id)
        # What the request ASKED for AND GOT A WHOLE ANSWER TO: by id it is the HOT prop set
        # (``fetch_current_text_by_id`` goes through ``fetch_hot_pages`` without assessments),
        # but only when the answer was complete -- a ``continue`` leaves props unanswered, not
        # absent. By title the props are not known here. Either way nothing missing is read as
        # an answer unless both hold.
        requested: tuple[str, ...] = ()
        if ident.page_id is not None:
            data = self._client.fetch_current_text_by_id(ident.wiki, ident.page_id)
            from src.wiki.mediawiki import HOT_PROPS

            if data and data.get("props_complete") is True:
                requested = HOT_PROPS
        else:
            data = self._client.fetch_current_text(ident.wiki, ident.title)
        if not data or data.get("missing"):
            # The wiki ANSWERED and said there is no such page. A failure raises out
            # of the client; the two must not share this return value.
            return None
        text = data.get("text") or ""
        # The SAME response already carries Q705's props (``fetch_hot_pages`` asks for
        # them); reading them here costs no request. Absent props stay absent.
        from src.wiki.pagefacts import facts_from_page, unanswered_facts

        facts = facts_from_page(data, wikitext=text)
        if ident.page_id is not None and data.get("props_complete") is not True:
            # A cut answer (``continue``, no ``batchcomplete``) can hold a TRUNCATED list:
            # ``cllimit``/``ellimit``/``imlimit`` are ``max`` and a long page runs past them.
            # Storing that would overwrite a correct earlier value with a partial one, so the
            # list-derived facts are dropped and the stored ones kept until a whole answer.
            for name in _LIST_DERIVED_FACTS:
                facts.pop(name, None)
        return FetchedVersion(
            external_id=external_id,
            revision_ref=str(data.get("revid")),
            text=text,
            revised_at=_aware(data.get("timestamp")),
            title=data.get("title") or ident.title,
            language=ident.wiki,
            facts=facts or None,
            facts_unanswered=unanswered_facts(facts, requested_props=requested),
        )

    def store_facts(self, lane, entity_id: int, version: FetchedVersion) -> int:
        """The substrate's facts hook: write ``version.facts`` and clear the ones the source answered without."""
        from src.wiki.pagefacts import clear_facts, store_facts

        written = store_facts(lane, entity_id, dict(version.facts or {}), revision_ref=version.revision_ref)
        return written + clear_facts(lane, entity_id, version.facts_unanswered)

    def to_article(self, session, version: FetchedVersion) -> int | None:
        """Into the corpus through the EXISTING wiki upsert. Never a second path."""
        from src.wiki.corpus import plain_from_wikitext, upsert_wiki_corpus_article

        ident = parse_external_id(version.external_id)
        title = version.title or ident.title
        if not title:
            # Without a title there is no canonical URL and no reader link. Refusing
            # beats storing an Article that every surface would show as untitled.
            return None
        plain = plain_from_wikitext(version.text, wiki=ident.wiki)
        if not plain.strip():
            # A page whose wikitext reduces to nothing produces no Article. Saying so
            # beats storing an empty one, which every corpus figure would count.
            return None
        out = upsert_wiki_corpus_article(
            session,
            wiki=ident.wiki,
            title=title,
            plain=plain,
            published_at=version.revised_at,
            revid=_as_int(version.revision_ref),
            extractor=self._extractor or _default_extractor(),
        )
        return out.get("article_id")

    def disclosure_keys(self) -> tuple[str, ...]:
        return WIKI_DISCLOSURE_KEYS


# --------------------------------------------------------------------------- #
# Helpers.
# --------------------------------------------------------------------------- #
def _change_ref(change: StreamChange) -> str:
    """A ref unique per change, for the substrate's dedup.

    Prefers the revid because it is the change's own identity on the wiki. A LOG
    event has no revid, so it falls back to the stream's event id, and last to a
    composite — each step named so a reader can see which one produced a given row
    rather than guessing from its shape.
    """
    # ``> 0``, not ``is not None``. MEASURED, not anticipated: the first fixture run
    # gave a delete and a move the SAME ref (``oo:r0``), because both carried a revid
    # of 0 and 0 is not None. The substrate dedups on ``(feed, change_ref)``, so the
    # second event was silently discarded as a duplicate of the first -- two distinct
    # log events becoming one, with nothing anywhere reporting a loss. A revision id
    # of 0 is not a revision id.
    if change.revid is not None and change.revid > 0:
        return f"{change.wiki}:r{change.revid}"
    # Row 828: a change with no revision (a deletion, a move, another log event) is named by the wiki's OWN ids for it, the
    # recentchange id and then the log id. The stream position (below) names the DELIVERY, and a replay of the same change
    # arrives at another position, so it was saved twice. ``rc``/``l`` refs never collide with ``r<revid>`` ones.
    if change.rc_id is not None and change.rc_id > 0:
        return f"{change.wiki}:rc{change.rc_id}"
    if change.log_id is not None and change.log_id > 0:
        return f"{change.wiki}:l{change.log_id}"
    if change.event_id:
        # DIGESTED, not embedded. EventStreams' Last-Event-ID is a JSON array with one
        # object per Kafka partition, so it is ~80 characters for one partition and
        # grows with the topic's partitioning -- while ``VersionedChange.change_ref``
        # is ``String(128)``. SQLite would not complain; it would simply store an
        # over-long value, and the day this lane runs on a backend that enforces the
        # declared width, or the day the service adds a partition, the failure would
        # arrive in the field. A 16-hex digest is bounded, stable, and collides at a
        # rate far below the number of events any corpus will ever hold.
        digest = hashlib.blake2b(change.event_id.encode("utf-8"), digest_size=8).hexdigest()
        return f"{change.wiki}:e{digest}"
    return _composite_ref(change)


def _composite_ref(change: StreamChange) -> str:
    """The last-resort ref, and the exact form an older build saved a change with no revision and no event id under."""
    return f"{change.wiki}:{change.change_kind}:{change.title}:{change.timestamp_ms or 0}"


def _change_kind(change: StreamChange) -> str:
    """MediaWiki's vocabulary onto the substrate's. Unknown values pass VERBATIM.

    Q713's log events are the point: ``log`` with ``log_type='delete'`` is a
    deletion, with ``'move'`` a move. Anything else keeps the name the service gave
    it, because mapping a value we do not understand onto the nearest one we do
    invents a fact about someone else's data.
    """
    kind = (change.change_kind or "").strip()
    if kind in ("", "edit"):
        return "edit"
    if kind == "new":
        return "create"
    if kind == "log":
        log_type = (change.log_type or "").strip()
        if log_type in ("delete", "move"):
            return log_type
        return log_type or "log"
    return kind


def _when(change: StreamChange) -> datetime | None:
    if change.timestamp_ms is None:
        return None
    return datetime.fromtimestamp(change.timestamp_ms / 1000.0, tz=UTC)


def _aware(value: Any) -> datetime | None:
    """A tz-aware datetime, or ``None``. MediaWiki documents its timestamps as UTC."""
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _default_extractor():
    """The baseline extractor, resolved lazily so mere construction stays cheap."""
    from src.analytics.extract import get_extractor

    return get_extractor()
