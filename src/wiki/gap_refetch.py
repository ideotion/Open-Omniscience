"""Reading again what the stream buffer dropped (row 828, maintainer-approved DEC-2026-12-08-05).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE PROBLEM. While an import holds the corpus, the drain waits (row 819) and the stream keeps filling its bounded buffer
(``lane.DEFAULT_BUFFER_MAX`` changes per edition). A long import overflows it: the oldest changes are dropped and the next drain
publishes a ``budget`` gap (``StreamBuffer.take_gap``). Before this module that gap stayed open for good, although the service
still held every dropped change.

WHAT THIS DOES. After a drain, while the lane is running and its stream is connected, it reads the open ``budget`` gaps of the
stream's feeds (the gap rows ARE the marker: they sit in the lane file beside the stream's cursors, so a restart in the middle
finds them and starts again), and asks the stream to read again from just before the earliest one
(``WikiEventStream.request_rewind``: EventStreams' own ``since``, over the same session, the same kill-switch and transport checks;
no new egress, and nothing opens while the stream is off or airplane mode holds it). What the replay delivers goes through the
ordinary drain; a change the lane already holds is a duplicate (``versioned_changes`` is unique per feed and ref, and
``record_batch`` reports it) and is neither written nor fetched again.

WHEN A GAP IS FILLED, AND WHEN IT IS LOST. Filled: the replay's first change is no later than the gap's first dropped change (the
service really went back that far), the edition's buffer dropped nothing since the rewind, and the drain has handed on changes OF
THE REPLAY (never the live stream's, which are later than any gap) up to the gap's last dropped change; then ``close_gap``. Lost: the gap's start is older than the stream's retention
(``stream.EVENTSTREAMS_RETENTION_S``), or the replay's first change is LATER than the gap's start (the service no longer had it);
the row keeps its dates and its ``closed_at`` stays empty, and its reason becomes ``retention`` (the substrate's own word for "the
source no longer had it"), so nothing asks for it again and nothing reads it as filled. A gap whose dropped changes carried no time
cannot be placed and is left exactly as it was.

WHAT IT DOES NOT CLAIM. The comparison is at the precision of the events' own times (EventStreams sends seconds), and across the
topic's partitions the order is close to, not exactly, time order: a change sent a second out of order around a gap's edge could
be missed while the gap reads filled. The rewind starts ``REWIND_MARGIN_S`` before the gap to cover that; it is a margin, not a
proof. A gap still held only in memory when the app stops (the drain had not run since the overflow) is not written; the next
start resumes from the stored cursor, which is before it.

NO NETWORK IN THIS FILE: the stream is handed in.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from src.monitoring.secret_scrub import log_failure
from src.versioned.feed import close_gap
from src.versioned.models import VersionedGap
from src.wiki.lane import WikiStreamAdapter, edition_of
from src.wiki.stream import EVENTSTREAMS_RETENTION_S

_LOG = logging.getLogger("wiki.gap_refetch")

#: How long before a gap's first dropped change the rewind starts. The replay re-reads that minute (duplicates, free) so that a
#: change a few seconds out of time order at the gap's edge is read too.
REWIND_MARGIN_S: float = 60.0

#: A rewind is not asked for while any edition's buffer is fuller than this share: the replay would arrive behind a backlog.
ROOM_SHARE: float = 0.5

#: The reason an open overflow gap carries (``StreamBuffer.take_gap``), and the one a gap the service no longer holds gets.
OPEN_REASON: str = "budget"
LOST_REASON: str = "retention"


@dataclass(slots=True)
class _Rewind:
    """One rewind in progress: which gaps it is for, the request's number, and each edition's drop count when it was asked."""

    gap_ids: set[int]
    request: int
    drops: dict[str, int] = field(default_factory=dict)


class GapRefetcher:
    """Plans and follows the re-reads of dropped stretches for one runner. Driven from the drain thread."""

    def __init__(
        self,
        *,
        adapter: WikiStreamAdapter,
        stream: Any,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        retention_s: float = EVENTSTREAMS_RETENTION_S,
        margin_s: float = REWIND_MARGIN_S,
    ) -> None:
        self._adapter = adapter
        self._stream = stream
        self._now = now
        self._retention = timedelta(seconds=retention_s)
        self._margin = timedelta(seconds=margin_s)
        self._active: _Rewind | None = None
        self.filled = 0
        self.lost = 0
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
            "lost": self.lost,
            "last_error": self.last_error,
        }

    def replay_of_push(self) -> int:
        """The replay a change the stream hands on NOW belongs to: the rewind in progress once the stream has applied it, else 0
        (the live stream). Read on the stream thread, which is also the one that applies a rewind, so no change is misfiled."""
        active = self._active
        if active is None:
            return 0
        return active.request if int(getattr(self._stream, "rewinds_applied", 0)) >= active.request else 0

    def abandon(self) -> None:
        """Forget the rewind in progress (the stream ended, the drain paused). Its gaps stay open and are asked for again."""
        self._active = None

    # -- the step ----------------------------------------------------------- #
    def tick(self, lane: Any, *, may_reread: bool) -> None:
        """One step after a drain, in the drain's thread, on a lane session the caller commits. Never raises.

        ``may_reread`` is the caller's word that the lane is running, its stream is connected and the kill switch is clear;
        without it nothing is asked for, and a replay in progress is abandoned (its gaps stay open for the next one)."""
        try:
            if self._active is not None:
                if not may_reread:
                    # The stream ended or the lane is held: a replay that is not running cannot be followed. Its gaps stay open.
                    self.abandon()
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

    def _mark_lost(self, lane: Any, gap: VersionedGap, why: str) -> None:
        gap.reason = LOST_REASON
        lane.flush()
        self.lost += 1
        _LOG.warning(
            "the Wikipedia feed %s: the stretch %s -> %s could not be read again (%s); it stays recorded as missed",
            gap.feed,
            _iso(gap.from_time),
            _iso(gap.to_time),
            why,
        )

    def _plan(self, lane: Any) -> None:
        gaps = self._open_gaps(lane)
        if not gaps:
            return
        oldest_readable = self._now() - self._retention
        readable: list[tuple[datetime, VersionedGap]] = []
        for gap in gaps:
            if gap.from_time is None:
                continue  # the query leaves these out; a gap that cannot be placed in time is never asked for
            start = _aware(gap.from_time)
            if start < oldest_readable:
                self._mark_lost(lane, gap, "older than the stream keeps")
            else:
                readable.append((start, gap))
        if not readable:
            return
        for buf in self._adapter.buffers.values():
            cap = buf.maxlen
            if cap is not None and len(buf) > cap * ROOM_SHARE:
                return  # the drain catches up first
        since = min(start for start, _ in readable) - self._margin
        request = self._stream.request_rewind(int(since.timestamp() * 1000))
        for buf in self._adapter.buffers.values():
            buf.track(int(request))
        self._active = _Rewind(
            gap_ids={g.id for _, g in readable},
            request=int(request),
            drops={code: buf.drops_total for code, buf in self._adapter.buffers.items()},
        )
        self.rewinds += 1
        _LOG.info("the Wikipedia stream reads again from %s, for %d stretch(es) its buffer dropped", since.isoformat(), len(readable))

    def _follow(self, lane: Any) -> None:
        active = self._active
        assert active is not None
        if int(getattr(self._stream, "rewinds_applied", 0)) < active.request:
            return  # the stream has not reconnected yet
        first_ms = getattr(self._stream, "rewind_first_ms", None)
        if first_ms is None:
            return  # nothing has arrived on the replay yet
        for gap_id in sorted(active.gap_ids):
            gap = lane.get(VersionedGap, gap_id)
            if gap is None or gap.closed_at is not None or gap.reason != OPEN_REASON or gap.from_time is None:
                active.gap_ids.discard(gap_id)
                continue
            code = edition_of(gap.feed)
            buf = self._adapter.buffers.get(code)
            if buf is None:
                active.gap_ids.discard(gap_id)
                continue
            if int(first_ms) > _ms(gap.from_time):
                self._mark_lost(lane, gap, "the stream's replay began after it")
                active.gap_ids.discard(gap_id)
                continue
            if buf.drops_total != active.drops.get(code, buf.drops_total):
                # The replay itself was dropped (the drain paused again): this gap stays open and is asked for again.
                active.gap_ids.discard(gap_id)
                continue
            reached = buf.tracked_out_ms
            end = _ms(gap.to_time) if gap.to_time is not None else _ms(gap.from_time)
            if reached is not None and reached >= end:
                if close_gap(lane, gap.id):
                    self.filled += 1
                    _LOG.info("the Wikipedia feed %s: the stretch %s -> %s was read again and filled", gap.feed,
                              _iso(gap.from_time), _iso(gap.to_time))
                active.gap_ids.discard(gap_id)
        if not active.gap_ids:
            self._active = None


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _ms(value: datetime) -> int:
    return int(_aware(value).timestamp() * 1000)


def _iso(value: datetime | None) -> str:
    return _aware(value).isoformat() if value is not None else "an unknown time"
