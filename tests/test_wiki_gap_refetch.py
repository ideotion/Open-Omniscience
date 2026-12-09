"""Row 828: what the stream buffer dropped while an import paused the drain is read again, or recorded as lost. No sockets.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Every test here drives the REAL stream (``WikiEventStream``), the real buffer and adapter, the real substrate on a real lane file
and the real re-read planner (``src/wiki/gap_refetch.py``), over a FAKE of EventStreams that serves a numbered list of changes and
honours the two resume mechanisms the service documents: ``Last-Event-ID`` (here: the next planned list) and ``since`` (events at
or after that instant), with a retention floor below which it has nothing. Like the service, it names each DELIVERY with its own
SSE id, so the same change read twice arrives under two ids. Changes 4 and 6 are log events with no revision (a deletion and a
move); 4 carries a log id and 6 does not, so 6 is named ONLY by the wiki's own recentchange id.

A batch counts towards a re-read only once the drain's lane COMMIT succeeded, so a gap closes on the drain AFTER the one that
saved past its end.
"""

from __future__ import annotations

import contextlib
import json
import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from src.ingest import activate_kill_switch, clear_kill_switch
from src.testing.wiki_fixture import FixtureWikiClient
from src.versioned.feed import ChangeBatch, record_batch
from src.versioned.models import VersionedChange, VersionedGap
from src.versioned.store import create_lane, dispose_all, lane_session
from src.wiki import runner as runner_mod
from src.wiki.gap_refetch import MAX_ASKS, GapRefetcher
from src.wiki.lane import StreamBuffer, WikiStreamAdapter, to_feed_change
from src.wiki.runner import IMPORTING, REPLAY_ROOM_MAX_WAIT_S, REPLAY_ROOM_WAIT_S, WikiLaneRunner
from src.wiki.stream import StreamChange, StreamStopped, WikiEventStream, parse_change
from src.wiki.tiers import HotSet, budget_state

EDITION = "oo"
FEED = f"stream:{EDITION}"
ALPHA = 101  # a page the fixture client holds a text for
LOG_EVENTS = {4: "delete", 6: "move"}
#: The changes' times: one second apart, starting an hour ago.
T0 = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())


def _ts(n: int) -> int:
    return T0 + n


def _payload(n: int, *, timestamp: int | None = None) -> dict:
    page = ALPHA if n == 1 else 1000 + n
    data: dict = {
        "id": 900_000 + n, "wiki": f"{EDITION}wiki", "title": "Fixture Alpha" if n == 1 else f"Page {n}", "page_id": page,
        "namespace": 0, "timestamp": _ts(n) if timestamp is None else timestamp, "user": "u", "bot": False,
    }
    if n in LOG_EVENTS:
        data.update({"type": "log", "log_type": LOG_EVENTS[n], "log_action": LOG_EVENTS[n]})
        if n == 4:
            data["log_id"] = 70_000 + n
    else:
        data.update({"type": "edit", "revision": {"new": 5000 + n, "old": 4000 + n}, "length": {"new": 10, "old": 9}})
    return data


class _FakeEventStreams:
    """EventStreams, as far as this lane uses it. ``plan`` is the list of event numbers each successive connection serves when it
    resumes by position; a ``since`` connection serves every event at or after that instant, from ``oldest`` on."""

    def __init__(self, events: int, *, plan: list[list[int]] | None = None, oldest: int = 1, odd: dict | None = None) -> None:
        self.events = list(range(1, events + 1))
        self.plan = list(plan or [])
        self.oldest = oldest
        self.odd = dict(odd or {})  # event number -> a timestamp to send instead of the real one
        self.requests: list[dict] = []

    def get(self, url, headers=None, stream=False, timeout=None, params=None, **_kw):
        assert stream, "EventStreams is read as a stream"
        sent = {"headers": dict(headers or {}), "params": dict(params or {})}
        self.requests.append(sent)
        since = sent["params"].get("since")
        if since is not None:
            assert "Last-Event-ID" not in sent["headers"], "a rewind does not also send a position"
            at = _since_s(since)
            serve = [n for n in self.events if n >= self.oldest and _ts(n) >= at]
        elif self.plan:
            serve = self.plan.pop(0)
        else:
            serve = []
        conn = len(self.requests)
        lines: list[str] = []
        for n in serve:
            # The DELIVERY's id: another connection gives the same change another id, as the service's partition offsets do.
            lines += [f'id: [{{"partition":0,"offset":{conn * 1000 + n}}}]', f"data: {json.dumps(_payload(n, timestamp=self.odd.get(n)))}", ""]
        return _Response(lines)


class _Response:
    def __init__(self, lines):
        self._lines = lines

    def raise_for_status(self):
        return None

    def iter_lines(self, decode_unicode=False, **_kw):
        yield from self._lines

    def close(self):
        return None


class _CountingClient(FixtureWikiClient):
    def __init__(self):
        super().__init__()
        self.by_id: list[int] = []

    def fetch_current_text_by_id(self, wiki, pageid):
        self.by_id.append(pageid)
        return super().fetch_current_text_by_id(wiki, pageid)


@pytest.fixture
def lane(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")
    monkeypatch.setattr(runner_mod, "_an_import_holds_the_corpus", lambda: False)
    dispose_all()
    create_lane("wiki")
    clear_kill_switch()
    try:
        yield
    finally:
        clear_kill_switch()
        dispose_all()


@pytest.fixture
def connected(monkeypatch):
    """The runner's stream reads as connected, as it is in production while the drain runs (the tests drive the stream on
    this thread instead of the runner's stream thread)."""
    monkeypatch.setattr(WikiLaneRunner, "streaming", property(lambda _self: True))


def _runner(service, *, buffer_max=3, client=None):
    adapter = WikiStreamAdapter(client=client or _CountingClient(), editions=(EDITION,), buffer_max=buffer_max)
    stream = WikiEventStream(session=service, editions=(EDITION,), sleep=lambda _s: None)
    return WikiLaneRunner(
        adapter=adapter,
        stream=stream,
        lane_session=lambda: lane_session("wiki"),
        state_of=lambda: "running",
        hot_sets=lambda: {EDITION: HotSet(EDITION, corpus_mention_titles={"Fixture Alpha"})},
        budget=lambda: budget_state(total_gb=20, disk_bytes=0, editions=1),
        sleep=lambda _s: None,
    )


def _read(runner, connections, *, on_change=None):
    """Run the runner's stream for ``connections`` more connections, through ``on_change`` (default: the runner's ``_offer``)."""
    stream = runner._stream
    stream.run(on_change or runner._offer, max_connections=stream.counters.connections + connections)


def _collect(runner) -> list:
    """Run one connection and keep what it delivers, to be offered by hand (so a test chooses when each drain happens)."""
    got: list = []
    _read(runner, 1, on_change=got.append)
    return got


def _buf(runner) -> StreamBuffer:
    return runner._adapter.buffers[EDITION]


def _offer_all(runner, changes):
    for c in changes:
        runner._offer(c)


def _gaps():
    with lane_session("wiki") as s:
        rows = s.execute(select(VersionedGap).order_by(VersionedGap.from_time)).scalars()
        return [(g.id, g.reason, _sec(g.from_time), _sec(g.to_time), g.closed_at is not None) for g in rows]


def _sec(value):
    return None if value is None else int(value.replace(tzinfo=UTC).timestamp())


def _change_count():
    with lane_session("wiki") as s:
        refs = s.execute(select(VersionedChange.change_ref).where(VersionedChange.feed == FEED)).scalars().all()
    return len(refs), len(set(refs))


def _tick(runner, *, may=True):
    with lane_session("wiki") as s:
        runner._refetch.tick(s, may_reread=may)


def _paused_overflow(runner):
    """Events 1-2 are saved; then an import pauses the drain while events 3-10 arrive into a buffer of 3: 3-7 are dropped."""
    _read(runner, 1)
    runner.drain()
    holds = {"v": True}
    runner_mod._an_import_holds_the_corpus = lambda: holds["v"]  # undone by the fixture's monkeypatch
    assert runner.run_until_stopped(max_drains=1) == 0 and runner.paused_reason == IMPORTING
    _read(runner, 1)
    assert _buf(runner).dropped == 5
    holds["v"] = False
    runner.run_until_stopped(max_drains=1)


def _since_s(since: str) -> int:
    return int(datetime.strptime(since, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp())


def _since_of(request) -> int:
    return _since_s(request["params"]["since"])


def _service():
    return _FakeEventStreams(10, plan=[[1, 2], [3, 4, 5, 6, 7, 8, 9, 10]])


# --------------------------------------------------------------------------- #
def test_an_overflow_while_an_import_pauses_the_drain_records_the_gap_with_its_dates(lane):
    runner = _runner(_service())
    _paused_overflow(runner)
    [(_id, reason, start, end, closed)] = _gaps()
    assert reason == "budget" and not closed
    assert (start, end) == (_ts(3), _ts(7)), "from the first dropped change to the last"
    assert _change_count() == (5, 5), "1, 2 and the three held (8, 9, 10) were saved"


def test_the_replay_fills_the_gap_only_once_SAVED_past_its_end_and_saves_nothing_twice(lane, connected):
    client = _CountingClient()
    service = _service()
    runner = _runner(service, client=client)
    _paused_overflow(runner)
    assert client.by_id.count(ALPHA) == 1, "the followed page's text was fetched once, when event 1 was saved"
    assert runner._refetch.replaying and runner._stream.rewinds_requested == 1, "asked for after the first drain back"

    replay = _collect(runner)
    rewind = service.requests[-1]
    assert "Last-Event-ID" not in rewind["headers"]
    assert _since_of(rewind) == _ts(3) - 60, "from just before the first dropped change, by the stream's own `since`"
    assert [c.timestamp_ms // 1000 for c in replay] == [_ts(n) for n in range(1, 11)]

    # Batches of the drain: [1, 2, 3], [4, 5, 6], [7, 8, 9], [10]. The gap ends at 7: only a SAVED batch entirely after 7
    # may close it, not the first change of the replay, nor a batch that merely reaches 7.
    for i, batch in enumerate(([1, 2, 3], [4, 5, 6], [7, 8, 9])):
        _offer_all(runner, replay[batch[0] - 1 : batch[-1]])
        runner.drain()
        assert not _gaps()[0][4], f"still open after saved batch {i + 1}"
    _offer_all(runner, replay[9:])
    runner.drain()
    assert not _gaps()[0][4], "[10] is saved in this drain's transaction: it counts once that has committed"
    runner.drain()
    [(_id, reason, _s, _e, closed)] = _gaps()
    assert reason == "budget" and closed, "filled: a saved batch of the replay lies after the gap's end"
    assert _change_count() == (10, 10), (
        "every change once: 1, 2, 8, 9, 10 and the log events 4 and 6, delivered under other stream ids, were duplicates"
    )
    assert client.by_id.count(ALPHA) == 1, "and a duplicate fetched no text again"
    assert runner.drain_status()["gap_refetch"]["filled"] == 1 and not runner._refetch.replaying


def test_an_edition_that_fails_its_drain_during_a_replay_closes_nothing_past_what_was_saved(lane, connected, monkeypatch):
    service = _service()
    runner = _runner(service)
    _paused_overflow(runner)
    replay = _collect(runner)
    _offer_all(runner, replay[0:3])
    runner.drain()
    _offer_all(runner, replay[3:6])
    runner.drain()  # saved: [4, 5, 6] -> everything up to 4 is saved
    _offer_all(runner, replay[6:9])
    real = runner_mod.run_feed_once

    def read_then_fail(lane_, adapter, feed, **kw):
        adapter.read_changes(feed=feed, since=None, budget=kw["budget"])  # handed out of the buffer...
        raise RuntimeError("disk")  # ...and never recorded

    monkeypatch.setattr(runner_mod, "run_feed_once", read_then_fail)
    runner.drain()  # [7, 8, 9] handed out and NOT saved
    monkeypatch.setattr(runner_mod, "run_feed_once", real)
    _offer_all(runner, replay[9:])
    runner.drain()  # [10] saved: after the gap's end, but 7 was never saved
    gaps = _gaps()
    assert [(g[1], g[2], g[3], g[4]) for g in gaps] == [
        ("budget", _ts(3), _ts(4), True),  # the saved part, closed
        ("budget", _ts(4), _ts(7), False),  # the rest, open for the next re-read
    ], gaps
    # The next re-read waits for the edition's saving to have COMMITTED again ([10]'s drain), then starts where saving
    # stopped, never again at the old start.
    assert runner._stream.rewinds_requested == 1
    runner.drain()
    assert runner._stream.rewinds_requested == 2
    _collect(runner)
    assert _since_of(service.requests[-1]) == _ts(4) - 60


def test_a_batch_whose_lane_commit_fails_never_counts_and_the_gap_is_filled_once_a_commit_succeeds(lane, connected):
    """``record_batch`` succeeded, then the lane's COMMIT failed and its rows rolled back: the batch past the gap's end must
    not read as saved (the review's false "filled" path)."""
    service = _service()
    runner = _runner(service)
    _paused_overflow(runner)
    replay = _collect(runner)
    for batch in ([1, 2, 3], [4, 5, 6], [7, 8, 9]):
        _offer_all(runner, replay[batch[0] - 1 : batch[-1]])
        runner.drain()
    assert not _gaps()[0][4]
    real_session = runner._lane_session

    @contextlib.contextmanager
    def commit_fails():
        with lane_session("wiki") as s:
            yield s
            s.flush()  # [10] is recorded in the transaction...
            raise OSError("disk full at commit")  # ...which then rolls back

    runner._lane_session = commit_fails
    _offer_all(runner, replay[9:])
    with pytest.raises(OSError):
        runner.drain()
    runner._lane_session = real_session
    runner.drain()
    gaps = _gaps()
    assert [(g[1], g[2], g[3], g[4]) for g in gaps] == [
        ("budget", _ts(3), _ts(7), True),  # what [7, 8, 9]'s committed drain vouched for
        ("budget", _ts(7), _ts(7), False),  # never read as filled on the strength of the rolled-back [10]
    ], gaps
    assert runner._refetch.status()["filled"] == 0
    # Asked again once the edition's saving has committed again, from where saving stopped; this time the commit holds.
    assert runner._stream.rewinds_requested == 1
    runner.drain()
    assert runner._stream.rewinds_requested == 2
    again = _collect(runner)
    assert _since_of(service.requests[-1]) == _ts(7) - 60
    for batch in ([1, 2, 3], [4, 5, 6], [7, 8, 9], [10]):
        _offer_all(runner, again[batch[0] - 1 : batch[-1]])
        runner.drain()
    runner.drain()
    assert [g[4] for g in _gaps()] == [True, True]
    assert _change_count() == (10, 10)


def test_no_re_ask_while_the_editions_last_batch_failed_whatever_the_wait(lane):
    """A fresh gap (no wait recorded) of an edition whose last drain did not save: nothing is asked until it saves again."""
    planner, adapter, stream = _planner()
    _gap(FEED, datetime.now(UTC) - timedelta(hours=1))
    buf = adapter.buffers[EDITION]
    buf.push(_kept_at(EDITION, datetime.now(UTC), 1))
    buf.drain()
    buf.discard()
    with lane_session("wiki") as s:
        planner.tick(s, may_reread=True)
    assert stream.rewinds_requested == 0
    buf.drain()
    buf.confirm()
    with lane_session("wiki") as s:
        planner.tick(s, may_reread=True)
    assert stream.rewinds_requested == 0, "saved in a transaction that has not committed yet"
    buf.commit()
    with lane_session("wiki") as s:
        planner.tick(s, may_reread=True)
    assert stream.rewinds_requested == 1


def test_a_change_named_only_by_its_recentchange_id_is_saved_once_across_a_replay(lane, connected):
    """Change 6 (a move) has no revision and no log id: only the recentchange id names it across two deliveries."""
    service = _service()
    runner = _runner(service, buffer_max=50)
    _read(runner, 1)
    _read(runner, 1)
    runner.drain()
    assert _change_count() == (10, 10)
    runner._stream.request_rewind(_ts(1) * 1000)
    _read(runner, 1)  # every change again, each under a new stream id
    runner.drain()
    assert _change_count() == (10, 10)


def test_wait_for_room_waits_during_a_replay_instead_of_dropping_and_gives_up_after_its_bound(lane, connected):
    runner = _runner(_service())
    _paused_overflow(runner)
    replay = _collect(runner)
    _offer_all(runner, replay[0:3])
    buf = _buf(runner)
    assert buf.full()
    drops = buf.drops_total
    slept: list[float] = []

    def drain_after_a_wait(s):
        slept.append(s)
        runner.drain()

    runner._sleep = drain_after_a_wait
    runner._offer(replay[3])
    assert slept and buf.drops_total == drops, "it waited for the drain to make room, and dropped nothing"
    # A drain that makes no room: the wait is bounded, then the change is dropped and counted, as without a replay.
    _offer_all(runner, replay[4:6])
    assert buf.full()
    slept.clear()
    runner._sleep = slept.append
    runner._offer(replay[6])
    assert len(slept) == int(REPLAY_ROOM_MAX_WAIT_S / REPLAY_ROOM_WAIT_S)
    assert buf.drops_total == drops + 1 and buf.tracked_broken
    slept.clear()
    runner._offer(replay[7])
    assert not slept, "a replay that already lost a change of this edition does not wait again"


def test_airplane_mode_or_a_stream_that_is_off_never_reads_again(lane, monkeypatch):
    service = _service()
    runner = _runner(service)
    _paused_overflow(runner)
    # The stream is not connected (no stream thread): the step asks for nothing.
    with lane_session("wiki") as s:
        runner._refetch_step(s)
    assert runner._stream.rewinds_requested == 0
    # Airplane mode: nothing asked for either, even with the stream reported connected.
    monkeypatch.setattr(WikiLaneRunner, "streaming", property(lambda _self: True))
    activate_kill_switch()
    with lane_session("wiki") as s:
        runner._refetch_step(s)
    assert runner._stream.rewinds_requested == 0
    # And a rewind already asked for is never acted on while the kill switch holds: no connection opens.
    runner._stream.request_rewind(_ts(1) * 1000)
    asked = len(service.requests)
    with pytest.raises(StreamStopped):
        _read(runner, 1)
    assert len(service.requests) == asked
    clear_kill_switch()
    [(_id, reason, _s, _e, closed)] = _gaps()
    assert reason == "budget" and not closed, "the gap stays open, waiting"


def test_an_old_gap_is_still_ASKED_for_the_local_clock_never_decides_retention(lane, connected):
    service = _FakeEventStreams(10)
    runner = _runner(service, buffer_max=50)
    start = datetime.now(UTC) - timedelta(days=20)
    with lane_session("wiki") as s:
        s.add(VersionedGap(feed=FEED, reason="budget", from_time=start, to_time=start + timedelta(hours=2)))
    _tick(runner)
    assert runner._stream.rewinds_requested == 1, "asked, although older than seven days: the docs give 7 to 31"
    _read(runner, 1)  # the service no longer holds it: it answers with what it has, all later than the gap
    runner.drain()
    [(_id, reason, s_, e_, closed)] = _gaps()
    assert reason == "retention" and not closed, "lost, decided by the replay's first change, never claimed filled"
    assert (s_, e_) == (_sec(start), _sec(start + timedelta(hours=2))), "its dates kept"


def test_a_replay_that_begins_after_the_gap_records_it_lost_not_filled(lane, connected):
    service = _FakeEventStreams(10, plan=[[1, 2], [3, 4, 5, 6, 7, 8, 9, 10]], oldest=6)
    runner = _runner(service)
    _paused_overflow(runner)
    replay = _collect(runner)
    _offer_all(runner, replay[:3])
    runner.drain()
    [(_id, reason, _s, _e, closed)] = _gaps()
    assert reason == "retention" and not closed
    assert runner._refetch.status()["lost"] == 1 and not runner._refetch.replaying


def test_a_restart_in_the_middle_keeps_the_gap_and_reads_again_from_the_same_point(lane, connected):
    service = _service()
    runner = _runner(service)
    _paused_overflow(runner)
    _collect(runner)  # the replay starts; the process ends before anything of it is saved
    first_since = _since_of(service.requests[-1])
    [(_id, reason, _s, _e, closed)] = _gaps()
    assert reason == "budget" and not closed, "the marker is the gap row in the lane file, still open"

    service2 = _FakeEventStreams(10)
    again = _runner(service2, buffer_max=50)  # a new process: a new runner and stream, the same lane file
    assert not again._refetch.replaying
    _tick(again)
    assert again._stream.rewinds_requested == 1
    _read(again, 1)
    assert _since_of(service2.requests[-1]) == first_since
    again.drain()  # one batch of 1-10: its earliest change is before the gap's end, so not yet
    assert not _gaps()[0][4]
    # The stream goes on past the gap on the same connection (event 11): a saved batch after the gap's end fills it.
    again._offer(StreamChange(**_as_kept(_payload(11))))
    again.drain()
    again.drain()
    [(_id, reason, _s, _e, closed)] = _gaps()
    assert closed
    assert _change_count() == (11, 11)


def _as_kept(payload: dict) -> dict:
    """A parsed change as the stream hands it on (the edition's code, not the wiki's database name)."""
    change = parse_change(json.dumps(payload))
    assert change is not None
    fields = {f: getattr(change, f) for f in change.__slots__}  # type: ignore[attr-defined]
    fields["wiki"] = EDITION
    return fields


def _parsed_ts(timestamp: int) -> int | None:
    change = parse_change(json.dumps(_payload(3, timestamp=timestamp)))
    assert change is not None
    return change.timestamp_ms


def test_a_bad_or_future_time_is_unknown_and_never_wedges_the_drain(lane, connected):
    assert _parsed_ts(10**12) is None
    future = int((datetime.now(UTC) + timedelta(hours=1)).timestamp())
    assert _parsed_ts(future) is None
    near = int(datetime.now(UTC).timestamp()) + 30
    assert _parsed_ts(near) == near * 1000, "seconds of skew are a time"

    # The dropped changes carry a huge and a future time: the gap is taken (its time from the good ones), the drain goes on.
    service = _FakeEventStreams(10, plan=[[1, 2], [3, 4, 5, 6, 7, 8, 9, 10]], odd={3: 10**12, 5: future})
    runner = _runner(service)
    _paused_overflow(runner)
    assert runner.consecutive_failures == 0
    [(_id, reason, start, end, closed)] = _gaps()
    assert (start, end) == (_ts(4), _ts(7)) and not closed
    assert runner._stream._pending_rewind_ms == (_ts(4) - 60) * 1000, "the re-read is asked from the good times only"
    runner.drain()
    assert runner.consecutive_failures == 0
    # A buffer whose drop times no datetime can hold still hands its gap over and clears (it raised here and wedged).
    buf = StreamBuffer(maxlen=1)
    buf.dropped, buf.drop_from_ms, buf.drop_to_ms = 1, 10**18, 10**18
    report = buf.take_gap()
    assert report is not None and report.from_time is None and buf.take_gap() is None


def test_a_future_dated_gap_never_sets_a_future_since(lane, connected):
    runner = _runner(_FakeEventStreams(1), buffer_max=50)
    ahead = datetime.now(UTC) + timedelta(days=2)
    with lane_session("wiki") as s:
        s.add(VersionedGap(feed=FEED, reason="budget", from_time=ahead, to_time=ahead + timedelta(hours=1)))
    _tick(runner)
    assert runner._stream.rewinds_requested == 0 and not runner._refetch.replaying


def _old_row(ref: str, fc) -> None:
    """A row an older build saved: the same change under its older ref."""
    with lane_session("wiki") as s:
        s.add(VersionedChange(
            external_id=fc.external_id, change_ref=ref, feed=FEED, change_kind=fc.change_kind, occurred_at=fc.occurred_at,
        ))


def _record(*changes):
    with lane_session("wiki") as s:
        return record_batch(s, ChangeBatch(feed=FEED, changes=tuple(changes), next_token="x"))


def test_a_log_change_saved_by_an_older_build_under_its_stream_position_is_not_saved_again(lane):
    kept = StreamChange(**_as_kept(_payload(4)))
    fc = to_feed_change(kept, replay=True)
    assert fc.change_ref == f"{EDITION}:rc{900_004}", "named by the wiki's own recentchange id"
    _old_row(f"{EDITION}:e0123456789abcdef", fc)
    result = _record(fc)
    assert result.recorded == 0 and result.duplicates == 1 and fc.change_ref in result.duplicate_refs
    assert _change_count() == (1, 1)
    # Only a REPLAY is matched against the older forms: the live stream's changes are new by construction.
    assert to_feed_change(kept).legacy_ref_prefixes == () and to_feed_change(kept).legacy_refs == ()


def test_the_older_composite_ref_matches_only_its_own_page_and_millisecond(lane):
    kept = StreamChange(**_as_kept(_payload(4)))
    fc = to_feed_change(kept, replay=True)
    composite = f"{EDITION}:{kept.change_kind}:{kept.title}:{kept.timestamp_ms}"
    assert fc.legacy_refs == (composite,)
    _old_row(f"{EDITION}:{kept.change_kind}:{kept.title}:{(kept.timestamp_ms or 0) + 1}", fc)  # another millisecond
    _old_row(f"{EDITION}:{kept.change_kind}:Another page:{kept.timestamp_ms}", fc)  # another title
    assert _record(fc).recorded == 1, "neither names this change"
    other = StreamChange(**{**_as_kept(_payload(4)), "rc_id": 900_204, "log_id": None})
    fc2 = to_feed_change(other, replay=True)
    _old_row(f"{EDITION}:{other.change_kind}:{other.title}:{other.timestamp_ms}", fc2)
    held = _record(fc2)
    assert held.duplicates == 1 and fc2.change_ref in held.duplicate_refs


def test_a_deletion_and_a_restore_in_the_same_second_are_both_kept(lane):
    """Both map to the kind ``delete`` with the same page and time; the older build saved ONE of them under its stream
    position. A replay brings both: one is that row, the other is new, and neither swallows the other."""
    delete = StreamChange(**_as_kept(_payload(4)))
    restore = StreamChange(**{**_as_kept(_payload(4)), "log_action": "restore", "rc_id": 900_104, "log_id": 70_104})
    fd, fr = to_feed_change(delete, replay=True), to_feed_change(restore, replay=True)
    assert (fd.change_kind, fd.external_id, fd.occurred_at) == (fr.change_kind, fr.external_id, fr.occurred_at)
    assert fd.change_ref != fr.change_ref
    _old_row(f"{EDITION}:e0123456789abcdef", fd)
    result = _record(fd, fr)
    assert (result.recorded, result.duplicates) == (1, 1)
    assert _change_count() == (2, 2), "the older row and one new row: two events, two rows"
    # The next replay of the same pair saves nothing more.
    again = _record(to_feed_change(delete, replay=True), to_feed_change(restore, replay=True))
    assert (again.recorded, again.duplicates) == (0, 2) and _change_count() == (2, 2)


def test_a_stream_that_cannot_be_rewound_has_no_refetcher():
    class _Plain:
        counters = None

    assert GapRefetcher.supported(_Plain()) is False


# --------------------------------------------------------------------------- #
# Bounded asks (the review's unbounded-rewind finding): a wait that grows, a cap, eligibility per edition.
# --------------------------------------------------------------------------- #
class _Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


class _RewindOnly:
    """A stand-in stream for the planner alone: it records each rewind, and the test says when it was applied."""

    def __init__(self) -> None:
        self.rewinds_requested = 0
        self.rewinds_applied = 0
        self.rewind_first_ms: int | None = None
        self.since: list[int] = []

    def request_rewind(self, since_ms: int) -> int:
        self.rewinds_requested += 1
        self.since.append(since_ms)
        return self.rewinds_requested

    def apply(self, first_ms: int) -> None:
        self.rewinds_applied = self.rewinds_requested
        self.rewind_first_ms = first_ms


def _planner(editions=(EDITION,), clock=None):
    adapter = WikiStreamAdapter(client=FixtureWikiClient(), editions=editions, buffer_max=50)
    stream = _RewindOnly()
    return GapRefetcher(adapter=adapter, stream=stream, now=clock or _Clock(datetime.now(UTC))), adapter, stream


def _gap(feed: str, start: datetime, minutes: int = 10) -> int:
    with lane_session("wiki") as s:
        g = VersionedGap(feed=feed, reason="budget", from_time=start, to_time=start + timedelta(minutes=minutes))
        s.add(g)
        s.flush()
        return g.id


def _kept_at(code: str, when: datetime, n: int) -> StreamChange:
    fields = _as_kept(_payload(n))
    fields.update(wiki=code, timestamp_ms=int(when.timestamp() * 1000))
    return StreamChange(**fields)


def _replay_batch(buf: StreamBuffer, request: int, when: datetime, *, saved: bool, n: int = 1) -> None:
    """One drained batch of replay ``request`` with one change at ``when``, saved or not."""
    buf.push(_kept_at(EDITION, when, n), request)
    buf.drain()
    if saved:
        buf.confirm()
        buf.commit()
    else:
        buf.discard()


def _live_ok(buf: StreamBuffer) -> None:
    """A drain of the live stream that saved: the edition's saving works again."""
    buf.drain()
    buf.confirm()
    buf.commit()


def test_an_edition_whose_replay_never_saves_is_asked_with_growing_waits_then_given_up(lane):
    start = datetime.now(UTC) - timedelta(days=1)
    clock = _Clock(datetime.now(UTC))
    planner, adapter, stream = _planner(clock=clock)
    gap_id = _gap(FEED, start)
    buf = adapter.buffers[EDITION]
    asked_at: list[float] = []
    t0 = clock.at
    for _minute in range(24 * 60):  # a simulated day, one drain a minute
        before = stream.rewinds_requested
        with lane_session("wiki") as s:
            planner.tick(s, may_reread=True)
        if stream.rewinds_requested > before:
            asked_at.append((clock.at - t0).total_seconds() / 60)
            stream.apply(int((start - timedelta(seconds=60)).timestamp() * 1000))
            _replay_batch(buf, stream.rewinds_requested, start + timedelta(seconds=1), saved=False)
            with lane_session("wiki") as s:
                planner.tick(s, may_reread=True)  # the replay saved nothing of the gap
            assert not planner.replaying
            with lane_session("wiki") as s:
                planner.tick(s, may_reread=True)
            assert stream.rewinds_requested == before + 1, "no re-ask while the edition's last batch was not saved"
            _live_ok(buf)
        clock.at += timedelta(minutes=1)
    # Waits of 5, 10, 20, 40, 80, 160 and 320 minutes between the eight asks: bounded, and spread out.
    assert len(asked_at) == 8, asked_at
    gaps_between = [b - a for a, b in zip(asked_at, asked_at[1:], strict=False)]
    assert gaps_between == [5, 10, 20, 40, 80, 160, 320], gaps_between
    with lane_session("wiki") as s:
        g = s.get(VersionedGap, gap_id)
        assert g is not None
        assert g.reason == "gave-up" and g.closed_at is None, "still open, still counted, never read as filled"
        assert _sec(g.from_time) == _sec(start), "its dates kept"
    assert planner.status()["gave_up"] == 1
    assert _asks(gap_id)[0] == MAX_ASKS, "exactly eight asks, each one a rewind that ran and saved nothing"


def _asks(gap_id: int):
    """(asks, not_before) of a gap; (0, None) when no ask was ever settled for it."""
    from src.wiki.lane_models import WikiGapRefetch

    with lane_session("wiki") as s:
        state = s.get(WikiGapRefetch, gap_id)
        return (0, None) if state is None else (state.asks, state.not_before)


def test_a_restart_in_the_middle_of_a_replay_spends_no_ask(lane):
    start = datetime.now(UTC) - timedelta(hours=3)
    planner, adapter, stream = _planner()
    gap_id = _gap(FEED, start)
    with lane_session("wiki") as s:
        planner.tick(s, may_reread=True)
    stream.apply(int(start.timestamp() * 1000) - 60_000)
    adapter.buffers[EDITION].push(_kept_at(EDITION, start - timedelta(seconds=30), 1), 1)  # the replay's first event
    assert _asks(gap_id) == (0, None), "asking is not spending"
    again, _adapter2, stream2 = _planner()  # the process ends mid-replay; a new one, the same lane file
    with lane_session("wiki") as s:
        again.tick(s, may_reread=True)
    assert stream2.rewinds_requested == 1, "asked again at once: no wait was charged"
    assert _asks(gap_id) == (0, None)


def test_stop_or_airplane_mode_in_the_middle_of_a_replay_spends_no_ask_and_no_wait(lane):
    start = datetime.now(UTC) - timedelta(hours=3)
    planner, adapter, stream = _planner()
    gap_id = _gap(FEED, start)
    for _round in range(MAX_ASKS + 2):  # more interruptions than the cap: none of them counts
        with lane_session("wiki") as s:
            planner.tick(s, may_reread=True)
        assert planner.replaying
        stream.apply(int(start.timestamp() * 1000) - 60_000)
        _replay_batch(adapter.buffers[EDITION], stream.rewinds_requested, start - timedelta(seconds=30), saved=True)
        with lane_session("wiki") as s:
            planner.tick(s, may_reread=False)  # Stop, the kill switch, a hold: the replay is cut short
        assert not planner.replaying
        assert _asks(gap_id) == (0, None)
    assert stream.rewinds_requested == MAX_ASKS + 2
    with lane_session("wiki") as s:
        g = s.get(VersionedGap, gap_id)
        assert g is not None and g.reason == "budget" and g.closed_at is None


def test_airplane_mode_after_the_first_replayed_event_spends_no_ask_and_nothing_is_asked_offline(lane, connected):
    service = _service()
    runner = _runner(service)
    _paused_overflow(runner)
    [(gap_id, *_rest)] = _gaps()
    replay = _collect(runner)
    _offer_all(runner, replay[0:3])  # 1, 2, 3: the replay's first events, saved; nothing past the gap's start yet
    runner.drain()
    activate_kill_switch()
    try:
        runner.drain()  # the replay is cut short by airplane mode
        assert not runner._refetch.replaying
        assert _asks(gap_id) == (0, None), "no ask spent, no wait charged"
        runner.drain()
        assert runner._stream.rewinds_requested == 1, "offline, nothing is asked for"
    finally:
        clear_kill_switch()
    runner.drain()
    assert runner._stream.rewinds_requested == 2, "online again: asked again at the next drain"
    assert _gaps()[0][1] == "budget" and not _gaps()[0][4]


def _set_import(value: bool) -> None:
    runner_mod._an_import_holds_the_corpus = lambda: value  # undone by the lane fixture's monkeypatch


def test_imports_that_pause_saving_during_replays_spend_no_ask_and_the_gap_is_filled_after(lane, connected):
    """The field case: a series of imports, each pausing the drain while a replay runs. A pause ends the replay at no cost."""
    runner = _runner(_service())
    _paused_overflow(runner)
    [(gap_id, *_rest)] = _gaps()
    for round_ in range(MAX_ASKS):
        assert runner._stream.rewinds_requested == round_ + 1
        replay = _collect(runner)
        _set_import(True)
        assert runner.run_until_stopped(max_drains=1) == 0 and runner.paused_reason == IMPORTING
        _offer_all(runner, replay)  # saving is paused: the buffer overflows, and nothing of it is filed under the replay
        _set_import(False)
        runner.run_until_stopped(max_drains=1)  # the replay ends, interrupted
        assert not runner._refetch.replaying
        assert all(_asks(g[0]) == (0, None) for g in _gaps()), f"round {round_}: no ask, no wait"
        assert [g[4] for g in _gaps() if g[0] == gap_id] == [False], "the gap stays open"
        runner.run_until_stopped(max_drains=1)  # asked again after the pause
    assert runner._stream.rewinds_requested == MAX_ASKS + 1
    assert all(g[1] == "budget" for g in _gaps()), "none gave up"
    replay = _collect(runner)
    for start in range(0, 10, 3):
        _offer_all(runner, replay[start : start + 3])
        runner.drain()
    runner.drain()
    assert all(g[4] for g in _gaps()), _gaps()
    assert _change_count() == (10, 10)


def test_a_replay_the_stream_thread_died_in_counts_and_stays_bounded(lane):
    """A replay whose stream thread dies (a fault, not the kill switch) is settled: an ask and a wait, then gave-up."""
    start = datetime.now(UTC) - timedelta(days=1)
    clock = _Clock(datetime.now(UTC))
    planner, _adapter, stream = _planner(clock=clock)
    gap_id = _gap(FEED, start)
    for _minute in range(24 * 60):
        with lane_session("wiki") as s:
            planner.tick(s, may_reread=True)
        if planner.replaying:
            stream.apply(int(start.timestamp() * 1000) - 60_000)
            planner.interrupt(settled=True)  # the stream thread died on the replay, again
            assert planner.replay_of_push() == 0, "nothing more is filed under the replay"
            with lane_session("wiki") as s:
                planner.tick(s, may_reread=True)
            assert not planner.replaying
        clock.at += timedelta(minutes=1)
    assert stream.rewinds_requested == MAX_ASKS
    with lane_session("wiki") as s:
        g = s.get(VersionedGap, gap_id)
        assert g is not None and g.reason == "gave-up" and g.closed_at is None
    assert _asks(gap_id)[0] == MAX_ASKS


class _InterruptedAsItEnds(GapRefetcher):
    """Row 841's interleaving, made exact: ``interrupt`` reads ``_active`` and then writes ``_ending``, and ``between`` (set by
    the test) runs once between the two, as the drain thread can. No thread and no wait: the order is the test's."""

    between = None

    @property
    def _active(self):
        value = self.__dict__.get("active_now")
        step, self.between = self.between, None
        if step is not None:
            step()
        return value

    @_active.setter
    def _active(self, value):
        self.__dict__["active_now"] = value


def test_an_interrupt_that_lands_as_a_replay_ends_does_not_end_the_next_replay(lane):
    """Row 841: the interrupt saw the first replay, the drain ended that replay, then the interrupt set its flag. The flag
    must not end the replay planned next."""
    first = datetime.now(UTC) - timedelta(hours=5)
    second = datetime.now(UTC) - timedelta(hours=2)
    adapter = WikiStreamAdapter(client=FixtureWikiClient(), editions=(EDITION,), buffer_max=50)
    stream = _RewindOnly()
    planner = _InterruptedAsItEnds(adapter=adapter, stream=stream)
    buf = adapter.buffers[EDITION]
    one = _gap(FEED, first)

    def tick():
        with lane_session("wiki") as s:
            planner.tick(s, may_reread=True)

    tick()
    stream.apply(int(first.timestamp() * 1000) - 60_000)
    _replay_batch(buf, 1, first + timedelta(minutes=11), saved=True)
    planner.between = tick  # the drain fills the gap and ends the replay between the interrupt's read and its write
    planner.interrupt(settled=False)
    assert not planner.replaying and planner.status()["filled"] == 1

    two = _gap(FEED, second)
    tick()
    assert planner.replaying and stream.rewinds_requested == 2
    stream.apply(int(second.timestamp() * 1000) - 60_000)
    assert planner.replay_of_push() == 2, "what the stream hands on is filed under the new replay"
    _replay_batch(buf, 2, second + timedelta(minutes=11), saved=True)
    tick()
    tick()
    assert stream.rewinds_requested == 2, "the second replay was followed, not ended and asked for again"
    assert planner.status()["filled"] == 2
    with lane_session("wiki") as s:
        assert all(s.get(VersionedGap, g).closed_at is not None for g in (one, two))


def test_the_runner_counts_a_stream_death_during_a_replay_and_not_a_kill_switch_stop(lane, monkeypatch):
    on = {"v": True}
    monkeypatch.setattr(WikiLaneRunner, "streaming", property(lambda _self: on["v"]))
    for died, expected in ((False, 0), (True, 1)):
        runner = _runner(_FakeEventStreams(1), buffer_max=50)
        monkeypatch.setattr(runner, "start", lambda: True)
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        with lane_session("wiki") as s:
            for g in s.execute(select(VersionedGap)).scalars():
                s.delete(g)
        gap_id = _gap(FEED, datetime.now(UTC) - timedelta(hours=2))
        on["v"] = True
        runner.drain()
        assert runner._refetch.replaying
        on["v"] = False
        runner._thread = dead
        runner._stream_died = died  # what ``_stream_body`` records: a fault, or the kill switch's refusal
        assert runner.revive_stream()
        on["v"] = True
        runner.drain()
        assert not runner._refetch.replaying
        asks, wait = _asks(gap_id)
        assert asks == expected and (wait is not None) == bool(expected), (died, asks, wait)


def test_a_replayed_event_that_breaks_the_reader_is_skipped_on_reconnect_not_rewound_again(lane):
    """Refutes a loop inside the stream thread: a fault on one replayed event is a transport fault; the reconnect resumes AFTER
    that event by its position (Last-Event-ID), never by a new rewind."""
    service = _FakeEventStreams(10)
    stream = WikiEventStream(session=service, editions=(EDITION,), sleep=lambda _s: None)
    stream.request_rewind(_ts(1) * 1000)

    def poisoned(change):
        if change.rc_id == 900_005:
            raise RuntimeError("cannot handle this one")

    told: list = []
    stream.on_unhandled = told.append
    stream.run(poisoned, max_connections=2)
    assert "since" in service.requests[0]["params"]
    again = service.requests[1]
    assert "since" not in again["params"] and '"offset":1005' in again["headers"].get("Last-Event-ID", "")
    assert stream.rewinds_requested == 1 and stream.counters.transport_errors == 1
    [skipped] = told
    assert (skipped.wiki, skipped.rc_id, skipped.timestamp_ms, skipped.event_id) == (
        EDITION, 900_005, _ts(5) * 1000, '[{"partition":0,"offset":1005}]'
    ), "row 842: and the skipped change is said"


def test_the_wait_survives_a_restart(lane):
    start = datetime.now(UTC) - timedelta(days=1)
    clock = _Clock(datetime.now(UTC))
    planner, adapter, stream = _planner(clock=clock)
    _gap(FEED, start)
    with lane_session("wiki") as s:
        planner.tick(s, may_reread=True)
    stream.apply(int(start.timestamp() * 1000) - 60_000)
    _replay_batch(adapter.buffers[EDITION], 1, start, saved=False)
    with lane_session("wiki") as s:
        planner.tick(s, may_reread=True)
    _live_ok(adapter.buffers[EDITION])

    again, _adapter2, stream2 = _planner(clock=_Clock(clock.at + timedelta(minutes=4)))  # a new process, the same lane file
    with lane_session("wiki") as s:
        again.tick(s, may_reread=True)
    assert stream2.rewinds_requested == 0, "the five-minute wait was kept in the lane file"
    again._now = _Clock(clock.at + timedelta(minutes=6))
    with lane_session("wiki") as s:
        again.tick(s, may_reread=True)
    assert stream2.rewinds_requested == 1
    with lane_session("wiki") as s:
        from src.wiki.lane_models import WikiGapRefetch

        assert [r.asks for r in s.execute(select(WikiGapRefetch)).scalars()] == [1], "the settled ask is counted on; the new one counts when it settles"


def test_a_failing_edition_does_not_hold_back_or_drag_back_a_healthy_one(lane):
    other = "xx"
    clock = _Clock(datetime.now(UTC))
    planner, adapter, stream = _planner(editions=(EDITION, other), clock=clock)
    early = datetime.now(UTC) - timedelta(hours=5)
    later = datetime.now(UTC) - timedelta(hours=2)
    bad = _gap(f"stream:{other}", early)
    good = _gap(FEED, later)
    with lane_session("wiki") as s:
        planner.tick(s, may_reread=True)
    assert stream.since == [int((early - timedelta(seconds=60)).timestamp() * 1000)]
    stream.apply(stream.since[-1])
    adapter.buffers[other].push(_kept_at(other, early, 3), 1)
    adapter.buffers[other].drain()
    adapter.buffers[other].discard()  # the failing edition saves nothing
    _replay_batch(adapter.buffers[EDITION], 1, later + timedelta(minutes=11), saved=True)
    with lane_session("wiki") as s:
        planner.tick(s, may_reread=True)
    with lane_session("wiki") as s:
        g_good, g_bad = s.get(VersionedGap, good), s.get(VersionedGap, bad)
        assert g_good is not None and g_bad is not None
        assert g_good.closed_at is not None, "the healthy edition's gap is filled"
        assert g_bad.closed_at is None
    # A new gap of the healthy edition: asked for from ITS start, not from the failing edition's older one.
    newer = datetime.now(UTC) - timedelta(hours=1)
    _gap(FEED, newer)
    with lane_session("wiki") as s:
        planner.tick(s, may_reread=True)
    assert stream.since[-1] == int((newer - timedelta(seconds=60)).timestamp() * 1000)


# --------------------------------------------------------------------------- #
# Row 842: a change whose handling raised is skipped by the reconnect (above). It is recorded as missed; nothing asks for it.
# --------------------------------------------------------------------------- #
def _failing_offer(runner, numbers: set[int], *, times: int | None = None):
    """The adapter's ``offer`` raises for the changes ``numbers`` (``times`` times in all; ``None``: every time)."""
    real = runner._adapter.offer
    left = {"n": times}

    def offer(change, replay=0):
        if change.rc_id is not None and change.rc_id - 900_000 in numbers and left["n"] != 0:
            if left["n"] is not None:
                left["n"] -= 1
            raise RuntimeError("cannot handle this one")
        return real(change, replay)

    runner._adapter.offer = offer


def _unhandled_runner():
    """Events 1-5; handling 3 raises once; the reconnect resumes after 3 by position."""
    service = _FakeEventStreams(5, plan=[[1, 2, 3, 4, 5], [4, 5]])
    runner = _runner(service, buffer_max=50)
    _failing_offer(runner, {3}, times=1)
    _read(runner, 2)
    assert "Last-Event-ID" in service.requests[1]["headers"] and runner._stream.counters.transport_errors == 1
    return runner, service


def test_a_change_whose_handling_fails_is_recorded_as_missed_and_never_asked_for(lane, connected):
    runner, service = _unhandled_runner()
    clock = _Clock(datetime.now(UTC))
    runner._refetch._now = clock
    runner.drain()
    assert _change_count() == (4, 4), "3 was never stored"
    for _hour in range(48):
        runner.drain()
        clock.at += timedelta(hours=1)
    assert [(g[1], g[2], g[3], g[4]) for g in _gaps()] == [("unhandled", _ts(3), _ts(3), False)], "one dated row, open, once"
    assert runner._stream.rewinds_requested == 0 and len(service.requests) == 2, "no request is ever made for it"
    assert _buf(runner).unhandled_total == 1


def test_an_unhandled_change_whose_drain_does_not_commit_is_recorded_at_the_next_one(lane):
    runner, _service_ = _unhandled_runner()
    real_session = runner._lane_session

    @contextlib.contextmanager
    def commit_fails():
        with lane_session("wiki") as s:
            yield s
            s.flush()
            raise OSError("disk full at commit")

    runner._lane_session = commit_fails
    with pytest.raises(OSError):
        runner.drain()
    assert _gaps() == [], "the row rolled back with its drain"
    runner._lane_session = real_session
    runner.drain()
    runner.drain()
    assert [(g[1], g[2], g[3], g[4]) for g in _gaps()] == [("unhandled", _ts(3), _ts(3), False)], "written once, not twice"


def test_an_unhandled_change_that_could_not_be_recorded_is_kept_for_the_next_drain(lane, monkeypatch):
    from src.wiki import gap_refetch

    runner, _service_ = _unhandled_runner()
    real = gap_refetch._record_one
    calls = {"n": 0}

    def unreadable_once(*args):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("the gaps could not be read")
        return real(*args)

    monkeypatch.setattr(gap_refetch, "_record_one", unreadable_once)
    runner.drain()  # the drain itself commits; only the recording failed
    assert _gaps() == [] and _change_count() == (4, 4)
    runner.drain()
    assert [(g[1], g[2], g[4]) for g in _gaps()] == [("unhandled", _ts(3), False)]


def test_a_change_the_lane_already_holds_is_not_recorded_as_missed(lane):
    """A second delivery (a replay) of a stored change whose handling raises: nothing was lost, nothing is written."""
    runner = _runner(_FakeEventStreams(5, plan=[[1, 2, 3, 4, 5]]), buffer_max=50)
    seen = _collect(runner)
    _offer_all(runner, seen[:4])
    runner.drain()
    runner._note_unhandled(seen[2])  # 3 is stored
    runner._note_unhandled(seen[4])  # 5 is not
    runner.drain()
    assert [(g[1], g[2]) for g in _gaps()] == [("unhandled", _ts(5))]


def test_unhandled_changes_cost_eight_rows_a_day_whatever_their_number(lane):
    from src.wiki.gap_refetch import UNHANDLED_GAPS_PER_DAY, record_unhandled

    assert UNHANDLED_GAPS_PER_DAY == 8
    clock = _Clock(datetime.now(UTC))
    adapter = WikiStreamAdapter(client=FixtureWikiClient(), editions=(EDITION,), buffer_max=50)
    base = datetime.now(UTC) - timedelta(hours=6)

    def fail(minute: int) -> None:
        adapter.note_unhandled(_kept_at(EDITION, base + timedelta(minutes=minute), 1000 + minute))
        with lane_session("wiki") as s:
            record_unhandled(s, adapter, now=clock)
        adapter.commit_saved()

    for minute in range(10, 110, 10):  # ten changes, ten minutes apart
        fail(minute)
    fail(5)  # and one that lies BEFORE them all
    rows = [(g[1], g[2] - _sec(base), g[3] - _sec(base), g[4]) for g in _gaps()]
    assert rows == [("unhandled", 5 * 60, 100 * 60, False)] + [("unhandled", m * 60, m * 60, False) for m in range(10, 80, 10)], (
        "seven rows of their own instant; the eighth widened to hold every later one: no ninth row"
    )
    fail(50)
    assert len(_gaps()) == 8, "covered: nothing written"
    clock.at += timedelta(hours=24, minutes=1)
    fail(200)
    assert len(_gaps()) == 9, "a day later a change gets a row of its own again"
    assert all(g[1] == "unhandled" for g in _gaps()), "never a row the re-read would ask for"


def test_a_stretch_row_828_gave_up_takes_no_slot_and_is_never_widened(lane):
    """The cap and the widening concern ``unhandled`` rows alone."""
    from src.wiki.gap_refetch import GAVE_UP_REASON, UNHANDLED_GAPS_PER_DAY, record_unhandled

    clock = _Clock(datetime.now(UTC))
    adapter = WikiStreamAdapter(client=FixtureWikiClient(), editions=(EDITION,), buffer_max=50)
    base = datetime.now(UTC) - timedelta(hours=6)
    with lane_session("wiki") as s:  # an overflow stretch given up today, the NEWEST row when the cap is reached below
        s.add(VersionedGap(feed=FEED, reason=GAVE_UP_REASON, detected_at=clock.at, from_time=base - timedelta(hours=2),
                           to_time=base - timedelta(hours=1)))
    for minute in range(10, 10 * (UNHANDLED_GAPS_PER_DAY + 3), 10):
        adapter.note_unhandled(_kept_at(EDITION, base + timedelta(minutes=minute), 1000 + minute))
        with lane_session("wiki") as s:
            record_unhandled(s, adapter, now=clock)
        adapter.commit_saved()
    rows = [(g[1], g[2] - _sec(base), g[3] - _sec(base)) for g in _gaps()]
    assert rows[0] == ("gave-up", -7200, -3600), "row 828's row keeps its dates"
    assert [r[0] for r in rows[1:]] == ["unhandled"] * UNHANDLED_GAPS_PER_DAY, "and took none of the eight"
    assert rows[-1] == ("unhandled", 80 * 60, 100 * 60), "the newest unhandled row was the one widened"


def test_every_reader_counts_an_unhandled_row_as_it_counts_a_given_up_one(lane, connected):
    """The readers of gap rows name no reason: the Living sources figure and the contiguity check count rows that are not
    closed, the coverage report and the gap history group by the reason they find. And the planner asks for neither."""
    from src.versioned.feed import _has_open_gap, open_gaps
    from src.versioned.models import VersionedCursor
    from src.wiki.counters import gap_history
    from src.wiki.coverage import _gaps as coverage_gaps

    def read(reason):
        with lane_session("wiki") as s:
            for g in s.execute(select(VersionedGap)).scalars():
                s.delete(g)
        with lane_session("wiki") as s:
            s.add(VersionedGap(feed=FEED, reason=reason, from_time=datetime.now(UTC) - timedelta(hours=2),
                               to_time=datetime.now(UTC) - timedelta(hours=2)))
        with lane_session("wiki") as s:
            block = coverage_gaps(s)[EDITION]
            history = gap_history(s, window_days=7, now=datetime.now(UTC))
            return (
                _has_open_gap(s, FEED), len(open_gaps(s, FEED)), block["total"], block["by_reason"] == {reason: 1},
                history["by_reason"] == {reason: 1},
            )

    assert read("unhandled") == read("gave-up") == (True, 1, 1, True, True)

    # "Complete through" stops at the first unhandled change, as after any gap; and nothing is asked for.
    with lane_session("wiki") as s:
        for g in s.execute(select(VersionedGap)).scalars():
            s.delete(g)
    runner, _service_ = _unhandled_runner()
    runner.drain()
    with lane_session("wiki") as s:
        before = s.execute(select(VersionedCursor.contiguous_through).where(VersionedCursor.feed == FEED)).scalar_one()
    for c in [_kept_at(EDITION, datetime.now(UTC), 40 + i) for i in range(3)]:
        runner._offer(c)
    runner.drain()
    with lane_session("wiki") as s:
        after = s.execute(select(VersionedCursor.contiguous_through).where(VersionedCursor.feed == FEED)).scalar_one()
    assert before is not None and after == before and runner._stream.rewinds_requested == 0


def test_a_fault_inside_a_re_read_keeps_its_gap_from_reading_as_filled(lane):
    """An overflow gap being read again (row 828), and handling one change inside it raises: the replay is broken there, so a
    later saved batch does not close the gap; the change is covered by that open gap and gets no row of its own."""
    start = datetime.now(UTC) - timedelta(hours=3)
    planner, adapter, stream = _planner()
    gap_id = _gap(FEED, start)
    with lane_session("wiki") as s:
        planner.tick(s, may_reread=True)
    stream.apply(int(start.timestamp() * 1000) - 60_000)
    adapter.note_unhandled(_kept_at(EDITION, start + timedelta(minutes=5), 5), planner.replay_of_push())
    _replay_batch(adapter.buffers[EDITION], 1, start + timedelta(minutes=11), saved=True)  # after the gap's end
    with lane_session("wiki") as s:
        assert planner.record_unhandled(s) == 0
        planner.tick(s, may_reread=True)
    with lane_session("wiki") as s:
        g = s.get(VersionedGap, gap_id)
        assert g is not None and g.closed_at is None and g.reason == "budget", "not filled: a change inside it was not stored"
    assert len(_gaps()) == 1 and _asks(gap_id)[0] == 1 and planner.status()["filled"] == 0


# --------------------------------------------------------------------------- #
# Row 842, over time: the real stream, runner and planner over a fake service for two simulated hours of a handling fault.
# One change of the watched edition a second (change n at ``_ts(n)``), each after another wiki's; a drain every 30 s.
# --------------------------------------------------------------------------- #
SIM_START = 1000
SIM_HOURS = 2


class _Sim:
    def __init__(self) -> None:
        self.t = float(SIM_START)  # simulated seconds; change n exists once t >= n
        self.end = SIM_START + SIM_HOURS * 3600
        self.next_drain = self.t + runner_mod.DRAIN_INTERVAL_S
        self.runner: WikiLaneRunner | None = None
        self.requests: list[str] = []

    def now(self) -> datetime:
        return datetime.fromtimestamp(T0 + self.t, tz=UTC)

    def advance(self, seconds: float) -> None:
        self.t += seconds
        while self.t >= self.next_drain:
            self.next_drain += runner_mod.DRAIN_INTERVAL_S
            assert self.runner is not None
            self.runner.drain()

    def get(self, url, headers=None, stream=False, timeout=None, params=None, **_kw):
        since = (params or {}).get("since")
        position = (headers or {}).get("Last-Event-ID")
        self.requests.append("since" if since else "position")
        if since:
            first = 2 * max(1, _since_s(since) - T0)
        else:
            first = json.loads(position)[0]["offset"] % 1_000_000 + 1 if position else 2 * int(self.t)
        conn = len(self.requests)

        def lines():
            i = first
            while self.t < self.end:
                n = i // 2
                if n > self.t:  # at the head: the connection waits for the next change
                    self.advance(1.0)
                    continue
                data = _payload(n)
                if i % 2 == 0:
                    data["wiki"] = "zzwiki"
                yield f'id: [{{"partition":0,"offset":{conn * 1_000_000 + i}}}]'
                yield f"data: {json.dumps(data)}"
                yield ""
                i += 1

        return _Response(_Lazy(lines))


class _Lazy:
    def __init__(self, make) -> None:
        self._make = make

    def __iter__(self):
        return self._make()


def _simulate(fails):
    sim = _Sim()
    adapter = WikiStreamAdapter(client=_CountingClient(), editions=(EDITION,), buffer_max=100_000)
    stream = WikiEventStream(session=sim, editions=(EDITION,), sleep=sim.advance)
    runner = WikiLaneRunner(
        adapter=adapter, stream=stream, lane_session=lambda: lane_session("wiki"), state_of=lambda: "running",
        hot_sets=lambda: {EDITION: HotSet(EDITION, corpus_mention_titles=set())},
        budget=lambda: budget_state(total_gb=20, disk_bytes=0, editions=1), sleep=lambda _s: None,
    )
    sim.runner = runner
    runner._refetch._now = sim.now
    real = adapter.offer

    def offer(change, replay=0):
        if fails(change.rc_id - 900_000):
            raise RuntimeError("cannot handle this one")
        return real(change, replay)

    adapter.offer = offer
    stream.run(runner._offer, should_stop=lambda: sim.t >= sim.end)
    gaps = _gaps()
    return {
        "since": sim.requests.count("since"), "rewinds": stream.rewinds_requested, "connections": len(sim.requests),
        "unhandled": adapter.buffers[EDITION].unhandled_total, "gaps": len(gaps),
        "reasons": sorted({(g[1], g[4]) for g in gaps}), "earliest": min((g[2] - T0 for g in gaps), default=None),
    }


@pytest.mark.parametrize(("fails", "connections", "unhandled", "gaps"), [
    (lambda n: True, 30, 30, 8),
    (lambda n: n % 20 == 0, 30, 30, 8),
    (lambda n: n % 60 == 0, 29, 29, 8),
    (lambda n: n % 300 == 0, 24, 24, 8),
    (lambda n: n == 1100, 2, 1, 1),
], ids=["every change", "one in 20", "one in 60", "one in 300", "one change"])
def test_two_hours_of_a_handling_fault_ask_for_nothing_and_cost_eight_rows_at_most(lane, connected, fails, connections,
                                                                                    unhandled, gaps):
    got = _simulate(fails)
    assert got["since"] == 0 and got["rewinds"] == 0, "no re-read, whatever the fault's rate"
    assert got["reasons"] == [("unhandled", False)], "recorded as missed: open, never asked for"
    assert got["gaps"] <= 8
    assert got["earliest"] >= SIM_START, "no row earlier than the first change read"
    # The connections are the stream's own reconnects after each fault, by position, under its backoff: the same number as
    # before row 842. The rows are capped at eight for the day; the newest is widened over the rest.
    assert (got["connections"], got["unhandled"], got["gaps"]) == (connections, unhandled, gaps)
