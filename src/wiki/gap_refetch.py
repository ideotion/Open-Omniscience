"""Reading again what the stream buffer dropped (row 828, maintainer-approved DEC-2026-12-08-05).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE PROBLEM. While an import holds the corpus, the drain waits (row 819) and the stream keeps filling its bounded buffer
(``lane.DEFAULT_BUFFER_MAX`` changes per edition). A long import overflows it: the oldest changes are dropped and the next drain
publishes a ``budget`` gap (``StreamBuffer.take_gap``). Before this module that gap stayed open for good, although the service
may still hold every dropped change.

WHAT THIS DOES. After a drain, while the lane is running and its stream is connected, it reads the open ``budget`` gaps of the
stream's feeds (the gap rows ARE the marker: they sit in the lane file beside the stream's cursors, so a restart in the middle
finds them and starts again), and asks the stream to read again from just before the earliest one
(``WikiEventStream.request_rewind``: EventStreams' own ``since``, over the same session, the same kill-switch and transport checks;
no new egress, and nothing opens while the stream is off or airplane mode holds it). What the replay delivers goes through the
ordinary drain; a change the lane already holds is a duplicate (``versioned_changes`` is unique per feed and ref, and
``record_batch`` reports it) and is neither written nor fetched again.

ONE REPLAY AT A TIME, AND IT NEVER GOES BACK OVER WHAT IT SAVED. The stream is one connection for every wiki, so a rewind
re-reads the whole firehose from that point (filtered here); a replay is therefore never restarted from the start of a stretch it
has already saved part of. When a replay cannot vouch for an edition any more (a change of it dropped, a batch of it not saved,
the stream ended), that edition's gaps are SPLIT at the point up to which everything was saved: the saved part is closed as
filled, the rest stays open as a new, later gap, and the next rewind starts there. Gaps that appear during a replay wait for the
next rewind.

WHEN A GAP IS FILLED, AND WHEN IT IS LOST. Filled: the replay's first change is no later than the gap's first dropped change (the
service really went back that far), and the drain has SAVED (``record_batch`` succeeded, ``StreamBuffer.confirm``) a batch of the
replay whose earliest change is LATER than the gap's last dropped change, with nothing of the replay dropped or unsaved before
it. Lost: the replay's first change is later than the gap's start (the service no longer had it, or answered from its head). The
local clock never decides: the service's retention is its own (Wikimedia documents 7 to 31 days,
``stream.EVENTSTREAMS_RETENTION_S`` records it), so every gap is asked for. A lost row keeps its dates, its ``closed_at`` stays
empty and its reason becomes ``retention`` (the substrate's word for "the source no longer had it"), so nothing asks for it again
and nothing reads it as filled. A gap whose dropped changes carried no time cannot be placed and is left exactly as it was.

WHAT IT DOES NOT CLAIM. The comparison is at the precision of the events' own times (EventStreams sends seconds), and across the
topic's partitions the order is close to, not exactly, time order: a change sent a second out of order around a gap's edge could
be missed while the gap reads filled. The rewind starts ``REWIND_MARGIN_S`` before the gap to cover that; it is a margin, not a
proof. A gap whose replay began inside it is recorded lost whole, although its later part was read. A gap still held only in
memory when the app stops (the drain had not run since the overflow) is not written; the next start resumes from the stored
cursor, which is before it.

EVERY STRETCH COSTS A BOUNDED NUMBER OF REWINDS. A rewind that saved nothing of a gap (its edition's drain failed, its replay
was dropped) makes that gap wait ``BACKOFF_FIRST_S``, doubled after each such rewind in a row up to ``BACKOFF_CAP_S``; no gap is
asked for while its edition's last batch was not saved; and after ``MAX_ASKS`` rewinds (counting those of the gap it was split
from) a gap gets reason ``gave-up``: open, dated, counted under Open gaps, never asked for again and never read as filled. The
waits and counts are rows of ``wiki_gap_refetch`` in the lane file, so a restart resets neither. A replay starts at the oldest
ELIGIBLE gap, so one edition in its wait never holds back the others. ONLY A REWIND THAT SETTLED counts (it was followed to the
gap's end, or broke on a drop or an unsaved batch): one interrupted by Stop, the kill switch, a transport hold, a pause, a
shutdown or a restart costs no ask and no wait, and is asked again at a later drain, only while the lane is online; a drain
pause ends a replay at once (saving is paused, so it could only overflow again), and none is planned while paused. A replay the
stream thread DIED in (a fault, not the kill switch) counts as settled, so a replay that kills the stream every time is bounded.

A CHANGE WHOSE HANDLING RAISED (row 842) IS RECORDED AS MISSED, AND NEVER ASKED FOR. The fault ends the connection and the next
one resumes after that change by ``Last-Event-ID``, so nothing else says it is missing: ``record_unhandled`` writes it as a gap
of its own reason (``unhandled``: open, dated, counted, never asked for, as a given-up one). No rewind is ever planned for it: a handling
fault that lasts would otherwise turn every reconnect into a re-read of the all-wiki stream.

NO NETWORK IN THIS FILE: the stream is handed in.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from src.monitoring.secret_scrub import log_failure
from src.versioned.feed import close_gap
from src.versioned.models import VersionedChange, VersionedGap
from src.wiki.lane import WikiStreamAdapter, _from_ms, edition_of, feed_name
from src.wiki.lane_models import WikiGapRefetch

_LOG = logging.getLogger("wiki.gap_refetch")

#: How long before a gap's first dropped change the rewind starts. The replay re-reads that minute (duplicates, free) so that a
#: change a few seconds out of time order at the gap's edge is read too.
REWIND_MARGIN_S: float = 60.0

#: A rewind is not asked for while any edition's buffer is fuller than this share: the replay would arrive behind a backlog.
ROOM_SHARE: float = 0.5

#: The reason an open overflow gap carries (``StreamBuffer.take_gap``), and the one a gap the service no longer holds gets.
OPEN_REASON: str = "budget"
LOST_REASON: str = "retention"
#: The reason a gap gets once it has been asked for ``MAX_ASKS`` times without being filled: it stays OPEN with its dates (the
#: Open gaps figure counts it), is never read as filled, and is not asked for again.
GAVE_UP_REASON: str = "gave-up"
#: Row 842: the reason of a row written for a change that could not be handled. The same state as ``gave-up`` (open, dated,
#: counted, never read as filled, never asked for: the planner reads ``OPEN_REASON`` rows only), under a name of its own so
#: that row 842's cap and its widening concern these rows alone: a stretch row 828 gave up is never counted there nor widened.
#: Every reader of gap rows counts by ``closed_at`` or groups by whatever reason it finds; none names a reason.
UNHANDLED_REASON: str = "unhandled"

#: Row 842: how many ``unhandled`` rows an edition may get in 24 hours for changes that could not be handled, each of its own
#: instant; past it the newest is widened. Eight is room for the separate, rare faults of a day to keep their exact times, and
#: a fixed cost for a fault that lasts: at most 8 rows a day per edition, whatever its rate.
UNHANDLED_GAPS_PER_DAY: int = 8
UNHANDLED_DAY: timedelta = timedelta(hours=24)

#: How many rewinds one dropped stretch may cost, counting those asked for the gap it was split from. A bound on the volume a
#: stretch can draw (every rewind re-reads the all-wiki stream from its start), not a tuning knob.
MAX_ASKS: int = 8

#: After a rewind that saved nothing of a gap, the wait before it is asked again: this, doubled after each such rewind in a row,
#: up to ``BACKOFF_CAP_S``. An edition whose drain keeps failing would otherwise reconnect the stream every minute, each time
#: re-reading days of every wiki, and the live stream would never catch up for any edition.
BACKOFF_FIRST_S: float = 5 * 60.0
BACKOFF_CAP_S: float = 6 * 3600.0


@dataclass(slots=True)
class _Rewind:
    """The replay in progress: which gaps it is for, and the request's number (the replay its changes are tagged with)."""

    gap_ids: set[int]
    request: int


class GapRefetcher:
    """Plans and follows the re-reads of dropped stretches for one runner. Driven from the drain thread."""

    def __init__(
        self,
        *,
        adapter: WikiStreamAdapter,
        stream: Any,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        margin_s: float = REWIND_MARGIN_S,
    ) -> None:
        self._adapter = adapter
        self._stream = stream
        self._now = now
        self._margin = timedelta(seconds=margin_s)
        self._active: _Rewind | None = None
        #: Set by ``interrupt``: the rewind in progress ends at the next ``tick``; ``True`` when it counts as settled.
        self._ending: bool | None = None
        self.filled = 0
        self.lost = 0
        self.split = 0
        self.gave_up = 0
        self.rewinds = 0
        self.last_error: str | None = None

    @staticmethod
    def supported(stream: Any) -> bool:
        """Whether ``stream`` can be rewound (a test's stand-in stream may not)."""
        return callable(getattr(stream, "request_rewind", None))

    @property
    def replaying(self) -> bool:
        """True while a rewind is in progress: the stream then waits for room rather than dropping (``WikiLaneRunner._offer``)."""
        return self._active is not None

    def status(self) -> dict:
        """For the drain status: counts only, no sentence."""
        active = self._active
        return {
            "replaying": active is not None,
            "gaps_in_replay": len(active.gap_ids) if active is not None else 0,
            "rewinds": self.rewinds,
            "filled": self.filled,
            "split": self.split,
            "lost": self.lost,
            "gave_up": self.gave_up,
            "last_error": self.last_error,
        }

    def interrupt(self, *, settled: bool) -> None:
        """End the rewind in progress at the next ``tick``, from any thread. ``settled=False`` for an interruption that costs
        nothing (a drain pause for an import or a check); ``settled=True`` when the stream itself died during the replay, which
        counts as an ask (and a wait when nothing was saved), so a replay that kills the stream every time stays bounded. From
        now on nothing the stream hands on is filed under the replay."""
        if self._active is not None and not self._ending:
            self._ending = bool(settled)

    def replay_of_push(self) -> int:
        """The replay a change the stream hands on NOW belongs to: the rewind in progress once the stream has applied it, else 0
        (the live stream). Read on the stream thread, which is also the one that applies a rewind, so no change is misfiled."""
        active = self._active
        if active is None or self._ending is not None:
            return 0
        return active.request if int(getattr(self._stream, "rewinds_applied", 0)) >= active.request else 0

    def record_unhandled(self, lane: Any) -> int:
        """Row 842, before the step: the changes that could not be handled are recorded as missed (this refetcher's clock)."""
        return record_unhandled(lane, self._adapter, now=self._now)

    # -- the step ----------------------------------------------------------- #
    def tick(self, lane: Any, *, may_reread: bool) -> None:
        """One step after a drain, in the drain's thread, on a lane session the caller commits. Never raises.

        ``may_reread`` is the caller's word that the lane is running, its stream is connected and the kill switch is clear;
        without it nothing is asked for, and a replay in progress ends: each of its gaps is split at what was saved."""
        try:
            if self._active is not None:
                if self._ending is not None or not may_reread:
                    self._end(lane, settled=bool(self._ending))
                    return
                self._follow(lane)
                return
            if may_reread:
                self._plan(lane)
        except Exception as exc:  # noqa: BLE001 - a step that failed is tried again after the next drain
            self.last_error = type(exc).__name__
            log_failure(_LOG, "the Wikipedia gap re-read step failed", exc, level=logging.WARNING)

    def _open_gaps(self, lane: Any) -> list[VersionedGap]:
        feeds = self._adapter.feeds()
        return list(
            lane.execute(
                select(VersionedGap)
                .where(
                    VersionedGap.feed.in_(feeds),
                    VersionedGap.closed_at.is_(None),
                    VersionedGap.reason == OPEN_REASON,
                    VersionedGap.from_time.is_not(None),
                )
                .order_by(VersionedGap.from_time)
            ).scalars()
        )

    def _plan(self, lane: Any) -> None:
        now = _aware(self._now())
        # A start in the future is not a time this lane can ask for (the stream refuses such times at intake; a row from an
        # earlier build might hold one): it waits, and never decides when a replay begins.
        gaps = [g for g in self._open_gaps(lane) if g.from_time is not None and _aware(g.from_time) <= now]
        # ELIGIBLE ONLY, and the rewind starts at the oldest eligible gap: one in its wait, or of an edition whose last batch
        # was not saved, never holds back (or drags back) the others.
        eligible = []
        for gap in gaps:
            buf = self._adapter.buffers.get(edition_of(gap.feed))
            if buf is None or buf.last_batch_failed:
                continue
            state = lane.get(WikiGapRefetch, gap.id)
            if state is not None and state.asks >= MAX_ASKS:
                self._give_up(lane, gap, state)
                continue
            if state is not None and state.not_before is not None and _aware(state.not_before) > now:
                continue
            eligible.append(gap)
        gaps = eligible
        if not gaps:
            return
        for buf in self._adapter.buffers.values():
            cap = buf.maxlen
            if cap is not None and len(buf) > cap * ROOM_SHARE:
                return  # the drain catches up first
        earliest = min(_aware(g.from_time) for g in gaps if g.from_time is not None)
        since = earliest - self._margin
        request = self._stream.request_rewind(int(since.timestamp() * 1000))
        for buf in self._adapter.buffers.values():
            buf.track(int(request))
        # NO ask is counted here: an ask counts only when its rewind SETTLES on its own (``_follow``: saved past the gap,
        # broken by a drop or an unsaved batch). A rewind interrupted by Stop, the kill switch, a transport hold, a pause or a
        # restart (``_end``, or a runner that never comes back to it) costs no ask and no wait; it is planned again at a later
        # drain, only while the lane is online, one rewind at a time.
        for gap in gaps:
            state = self._state(lane, gap.id)
            state.not_before = None
            state.updated_at = now
        lane.flush()
        # Row 841: ``interrupt`` reads ``_active`` and then sets ``_ending``, on another thread. One that read the replay before
        # this one as it ended would leave the flag set with no replay to end, and the next tick would end THIS replay before it
        # was followed: one rewind spent for nothing. A new replay starts with no ending asked for.
        self._ending = None
        self._active = _Rewind(gap_ids={g.id for g in gaps}, request=int(request))
        self.rewinds += 1
        _LOG.info("the Wikipedia stream reads again from %s, for %d stretch(es) its buffer dropped", since.isoformat(), len(gaps))

    def _follow(self, lane: Any) -> None:
        active = self._active
        assert active is not None
        if int(getattr(self._stream, "rewinds_applied", 0)) < active.request:
            return  # the stream has not reconnected yet
        first_ms = getattr(self._stream, "rewind_first_ms", None)
        for gap_id in sorted(active.gap_ids):
            gap = self._live_gap(lane, gap_id)
            if gap is None or gap.from_time is None:
                active.gap_ids.discard(gap_id)
                continue
            buf = self._adapter.buffers.get(edition_of(gap.feed))
            if buf is None:
                active.gap_ids.discard(gap_id)
                continue
            if first_ms is not None and int(first_ms) > _ms(gap.from_time):
                self._mark_lost(lane, gap, "the stream's replay began after it")
                active.gap_ids.discard(gap_id)
                continue
            # ``tracked_out_ms`` is COMMITTED progress only (``StreamBuffer.commit``). A broken replay is looked at FIRST:
            # it keeps what was committed (``_split`` closes the whole gap only when that already passed its end) and
            # leaves the rest for the next rewind; never read as filled on the strength of a later, unsaved batch.
            reached = buf.tracked_out_ms
            if buf.tracked_broken:
                if not self._split(lane, gap, reached, settled=True):
                    self._wait_after_empty(lane, gap)
                active.gap_ids.discard(gap_id)
                continue
            end = _ms(gap.to_time) if gap.to_time is not None else _ms(gap.from_time)
            if first_ms is not None and reached is not None and reached > end:
                if close_gap(lane, gap.id):
                    self.filled += 1
                    feed = gap.feed  # this lane's name (stream:<edition>), never an address: logged as runner.drain_once does
                    _LOG.info("the Wikipedia feed %s: the stretch %s -> %s was read again and filled", feed,
                              _iso(gap.from_time), _iso(gap.to_time))
                active.gap_ids.discard(gap_id)
        if not active.gap_ids:
            self._active = None

    def _end(self, lane: Any, *, settled: bool = False) -> None:
        """The replay was INTERRUPTED (the stream is not connected, the kill switch holds, the lane is held or stopped): each gap
        keeps what was saved (split there), and the interruption costs no ask and no wait. ``settled``: the stream DIED during
        the replay (``interrupt``); that counts as an ask, and a wait when nothing of the gap was saved."""
        active, self._active = self._active, None
        self._ending = None
        if active is None:
            return
        first_ms = getattr(self._stream, "rewind_first_ms", None)
        for gap_id in sorted(active.gap_ids):
            gap = self._live_gap(lane, gap_id)
            buf = self._adapter.buffers.get(edition_of(gap.feed)) if gap is not None else None
            if gap is None or buf is None or gap.from_time is None:
                continue
            if first_ms is not None and int(first_ms) > _ms(gap.from_time):
                continue
            saved = first_ms is not None and self._split(lane, gap, buf.tracked_out_ms, settled=settled)
            if settled and not saved:
                self._wait_after_empty(lane, gap)

    def _live_gap(self, lane: Any, gap_id: int) -> VersionedGap | None:
        gap = lane.get(VersionedGap, gap_id)
        if gap is None or gap.closed_at is not None or gap.reason != OPEN_REASON or gap.from_time is None:
            return None
        return gap

    def _split(self, lane: Any, gap: VersionedGap, reached: int | None, *, settled: bool) -> bool:
        """Close the part of ``gap`` the replay saved (up to ``reached``) and keep the rest open as a new gap, which inherits the
        asks spent, plus this one when the rewind ``settled`` on its own (an interrupted one costs none). Returns whether anything
        of the gap was saved; when nothing was, the gap stays exactly as it was."""
        if reached is None or gap.from_time is None or reached <= _ms(gap.from_time):
            return False
        if gap.to_time is not None and reached > _ms(gap.to_time):
            if close_gap(lane, gap.id):
                self.filled += 1
            return True
        at = datetime.fromtimestamp(reached / 1000.0, tz=UTC)
        rest = VersionedGap(
            feed=gap.feed, reason=OPEN_REASON, from_time=at, to_time=gap.to_time, from_token=None, to_token=gap.to_token,
        )
        lane.add(rest)
        gap.to_time = at
        gap.to_token = None
        close_gap(lane, gap.id)
        lane.flush()
        old = lane.get(WikiGapRefetch, gap.id)
        spent = (old.asks if old is not None else 0) + (1 if settled else 0)
        lane.add(WikiGapRefetch(gap_id=rest.id, asks=spent, empty=0, not_before=None))
        self.split += 1
        feed = gap.feed  # this lane's name, never an address
        _LOG.info("the Wikipedia feed %s: read again up to %s; the rest stays open for the next re-read",
                  feed, at.isoformat())
        return True

    def _state(self, lane: Any, gap_id: int) -> WikiGapRefetch:
        state = lane.get(WikiGapRefetch, gap_id)
        if state is None:
            state = WikiGapRefetch(gap_id=gap_id, asks=0, empty=0, not_before=None)
            lane.add(state)
        return state

    def _wait_after_empty(self, lane: Any, gap: VersionedGap) -> None:
        """A rewind SETTLED and saved nothing of ``gap``: the ask counts; wait longer before asking again, or give it up after
        ``MAX_ASKS``."""
        state = self._state(lane, gap.id)
        state.asks += 1
        state.empty += 1
        now = _aware(self._now())
        state.updated_at = now
        if state.asks >= MAX_ASKS:
            self._give_up(lane, gap, state)
            return
        wait = min(BACKOFF_CAP_S, BACKOFF_FIRST_S * (2 ** (state.empty - 1)))
        state.not_before = now + timedelta(seconds=wait)
        lane.flush()

    def _give_up(self, lane: Any, gap: VersionedGap, state: WikiGapRefetch) -> None:
        gap.reason = GAVE_UP_REASON
        state.not_before = None
        lane.flush()
        self.gave_up += 1
        feed = gap.feed  # this lane's name, never an address
        _LOG.warning(
            "the Wikipedia feed %s: the stretch %s -> %s was asked for %d times without being filled; it stays recorded as missed",
            feed, _iso(gap.from_time), _iso(gap.to_time), state.asks,
        )

    def _mark_lost(self, lane: Any, gap: VersionedGap, why: str) -> None:
        gap.reason = LOST_REASON
        lane.flush()
        self.lost += 1
        feed = gap.feed  # this lane's name, never an address
        _LOG.warning(
            "the Wikipedia feed %s: the stretch %s -> %s could not be read again (%s); it stays recorded as missed",
            feed,
            _iso(gap.from_time),
            _iso(gap.to_time),
            why,
        )


def record_unhandled(lane: Any, adapter: WikiStreamAdapter, *, now: Callable[[], datetime] | None = None) -> int:
    """Row 842: record as MISSED each change whose handling raised on the stream thread (``WikiEventStream.on_unhandled``; the
    stream resumed after it by position, so nothing else says it is missing). In the drain's thread, on the lane session the
    caller commits. Returns how many gap rows were written. Never raises.

    NO REQUEST, EVER. The row is written with ``UNHANDLED_REASON``: open, dated, counted with the stretches the lane did
    not see, and never asked for (the planner reads ``OPEN_REASON`` rows only). A first design asked for these changes again
    and was withdrawn: while a handling fault lasted, every reconnect became a re-read, each one starting earlier.

    FEW ROWS. Nothing is written for a change the lane already holds (its ref is stored: a replay delivered it a second time),
    nor while a gap that is not closed covers it. Otherwise it gets a row of its own instant while the edition has fewer than
    ``UNHANDLED_GAPS_PER_DAY`` such rows found in the last 24 hours; past that the newest of those rows is WIDENED to
    reach it, so a fault on every change costs that many rows a day and no more, and such a row then says "changes were
    missed inside this stretch", not "all of it".

    NOT CLAIMED. The change is in memory until the next drain: a stop before it loses the record, as it does an overflow not
    yet drained. The cursor may pass the change one drain before its row is written. Past ``lane.UNHANDLED_KEEP`` changes
    between two drains they are joined and their refs dropped, so one of them already stored is then recorded all the same;
    and a change stored by an older build under another ref is not recognised. A change with no time gets a row with none,
    and none once the day's rows are spent (it is then only counted, ``StreamBuffer.unhandled_total``)."""
    at = _aware(now() if now is not None else datetime.now(UTC))
    written = 0
    for edition, buf in adapter.buffers.items():
        try:
            feed = feed_name(edition)  # this lane's name, never an address
            for from_ms, to_ms, token, ref in buf.take_unhandled():
                written += _record_one(lane, feed, from_ms, to_ms, token, ref, at)
            buf.unhandled_recorded()
        except Exception as exc:  # noqa: BLE001 - kept in the buffer and tried again after the next drain
            log_failure(_LOG, "could not record a Wikipedia change that was not handled", exc, level=logging.WARNING)
    return written


def _record_one(lane: Any, feed: str, from_ms: int | None, to_ms: int | None, token: str | None, ref: str | None,
                at: datetime) -> int:
    if ref is not None and lane.execute(
        select(VersionedChange.id).where(VersionedChange.feed == feed, VersionedChange.change_ref == ref).limit(1)
    ).first() is not None:
        return 0  # the lane holds it: this was a second delivery
    unclosed = list(lane.execute(
        select(VersionedGap).where(VersionedGap.feed == feed, VersionedGap.closed_at.is_(None)).order_by(VersionedGap.id)
    ).scalars())
    for gap in unclosed:
        if from_ms is not None and to_ms is not None:
            if gap.from_time is not None and _ms(gap.from_time) <= from_ms and to_ms <= _ms(gap.to_time or gap.from_time):
                return 0
        elif gap.from_time is None and token is not None and gap.from_token == token:
            return 0
    recent = [g for g in unclosed if g.reason == UNHANDLED_REASON and _aware(g.detected_at) > at - UNHANDLED_DAY]
    if len(recent) < UNHANDLED_GAPS_PER_DAY:
        lane.add(VersionedGap(
            feed=feed, reason=UNHANDLED_REASON, detected_at=at, from_token=token, to_token=token,
            from_time=_from_ms(from_ms), to_time=_from_ms(to_ms),
        ))
        lane.flush()
        _LOG.warning("the Wikipedia feed %s: a change could not be handled and the stream went on after it; "
                     "recorded as missed, not asked for again", feed)
        return 1
    dated = [g for g in recent if g.from_time is not None]
    if from_ms is not None and to_ms is not None and dated:
        gap = dated[-1]
        start, end = _ms(gap.from_time), _ms(gap.to_time or gap.from_time)
        gap.from_time, gap.to_time = _from_ms(min(start, from_ms)), _from_ms(max(end, to_ms))
        lane.flush()
    return 0


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _ms(value: datetime) -> int:
    return int(_aware(value).timestamp() * 1000)


def _iso(value: datetime | None) -> str:
    return _aware(value).isoformat() if value is not None else "an unknown time"
