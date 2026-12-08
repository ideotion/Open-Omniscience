"""Row 828: what the stream buffer dropped while an import paused the drain is read again, or recorded as lost. No sockets.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Every test here drives the REAL stream (``WikiEventStream``), the real buffer and adapter, the real substrate on a real lane file
and the real re-read planner (``src/wiki/gap_refetch.py``), over a FAKE of EventStreams that serves a numbered list of changes and
honours the two resume mechanisms the service documents: ``Last-Event-ID`` (events after that id) and ``since`` (events at or
after that instant), with a retention floor below which it has nothing.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from src.ingest import activate_kill_switch, clear_kill_switch
from src.testing.wiki_fixture import FixtureWikiClient
from src.versioned.models import VersionedChange, VersionedGap
from src.versioned.store import create_lane, dispose_all, lane_session
from src.wiki import runner as runner_mod
from src.wiki.gap_refetch import GapRefetcher
from src.wiki.lane import WikiStreamAdapter
from src.wiki.runner import IMPORTING, WikiLaneRunner
from src.wiki.stream import StreamStopped, WikiEventStream
from src.wiki.tiers import HotSet, budget_state

EDITION = "oo"
FEED = f"stream:{EDITION}"
ALPHA = 101  # a page the fixture client holds a text for
#: The changes' times: one second apart, starting an hour ago, so the whole run is inside the stream's retention.
T0 = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())


def _ts(n: int) -> int:
    return T0 + n


def _event_lines(n: int) -> list[str]:
    page = ALPHA if n == 1 else 1000 + n
    title = "Fixture Alpha" if n == 1 else f"Page {n}"
    data = {
        "wiki": f"{EDITION}wiki", "title": title, "page_id": page, "namespace": 0, "type": "edit",
        "revision": {"new": 5000 + n, "old": 4000 + n}, "timestamp": _ts(n), "user": "u", "bot": False,
        "length": {"new": 10, "old": 9},
    }
    return [f"id: e{n}", f"data: {json.dumps(data)}", ""]


class _FakeEventStreams:
    """EventStreams, as far as this lane uses it. ``plan`` is the list of event numbers each successive connection serves when it
    resumes by position; a ``since`` connection serves every event at or after that instant, from ``oldest`` on."""

    def __init__(self, events: int, *, plan: list[list[int]] | None = None, oldest: int = 1) -> None:
        self.events = list(range(1, events + 1))
        self.plan = list(plan or [])
        self.oldest = oldest
        self.requests: list[dict] = []

    def get(self, url, headers=None, stream=False, timeout=None, params=None, **_kw):
        assert stream, "EventStreams is read as a stream"
        sent = {"headers": dict(headers or {}), "params": dict(params or {})}
        self.requests.append(sent)
        since = sent["params"].get("since")
        if since is not None:
            assert "Last-Event-ID" not in sent["headers"], "a rewind does not also send a position"
            at = int(datetime.strptime(since, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp())
            serve = [n for n in self.events if n >= self.oldest and _ts(n) >= at]
        elif self.plan:
            serve = self.plan.pop(0)
        else:
            serve = []
        lines: list[str] = []
        for n in serve:
            lines.extend(_event_lines(n))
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
    """Run the runner's stream for ``connections`` more connections, through the runner's own ``_offer``."""
    stream = runner._stream
    stream.run(on_change or runner._offer, max_connections=stream.counters.connections + connections)


def _gaps():
    with lane_session("wiki") as s:
        return [(g.id, g.reason, g.from_time, g.to_time, g.closed_at) for g in s.execute(select(VersionedGap)).scalars()]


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
    assert runner._adapter.buffers[EDITION].dropped == 5
    holds["v"] = False
    runner.run_until_stopped(max_drains=1)


def _replay(runner):
    """Run one connection while the drain keeps up: the runner's ``_offer`` waits for room in a full buffer during a replay,
    and on a single thread the room is made here, by draining when the buffer is full."""

    def offer_and_drain(change):
        runner._offer(change)
        if runner._adapter.buffers[EDITION].full():
            runner.drain()

    _read(runner, 1, on_change=offer_and_drain)


def _since_of(request) -> int:
    return int(datetime.strptime(request["params"]["since"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp())


# --------------------------------------------------------------------------- #
def test_an_overflow_while_an_import_pauses_the_drain_records_the_gap_with_its_dates(lane):
    runner = _runner(_FakeEventStreams(10, plan=[[1, 2], [3, 4, 5, 6, 7, 8, 9, 10]]))
    _paused_overflow(runner)
    [(_id, reason, start, end, closed)] = _gaps()
    assert reason == "budget" and closed is None
    assert int(start.replace(tzinfo=UTC).timestamp()) == _ts(3), "the gap starts at the first dropped change"
    assert int(end.replace(tzinfo=UTC).timestamp()) == _ts(7), "and ends at the last one"
    assert _change_count() == (5, 5), "1, 2 and the three held (8, 9, 10) were saved"


def test_on_resume_the_stream_reads_again_from_the_gap_and_fills_it_without_saving_anything_twice(lane, connected):
    client = _CountingClient()
    service = _FakeEventStreams(10, plan=[[1, 2], [3, 4, 5, 6, 7, 8, 9, 10]])
    runner = _runner(service, client=client)
    _paused_overflow(runner)
    fetched_before = list(client.by_id)
    assert fetched_before.count(ALPHA) == 1, "the followed page's text was fetched once, when event 1 was saved"

    asked = len(service.requests)
    _tick(runner)
    assert runner._stream.rewinds_requested == 1 and len(service.requests) == asked, "a request is made by the stream, not here"

    _replay(runner)
    rewind = service.requests[-1]
    assert "Last-Event-ID" not in rewind["headers"]
    assert _since_of(rewind) == _ts(3) - 60, "from just before the first dropped change, by the stream's own `since`"
    runner.drain()
    _tick(runner)

    [(_id, reason, _s, _e, closed)] = _gaps()
    assert reason == "budget" and closed is not None, "the stretch was read again and the gap is closed"
    assert _change_count() == (10, 10), "every change once: the re-read 1, 2, 8, 9, 10 were duplicates and not saved again"
    assert client.by_id.count(ALPHA) == 1, "and a duplicate fetched no text again"
    assert runner.drain_status()["gap_refetch"]["filled"] == 1


def test_airplane_mode_or_a_stream_that_is_off_never_reads_again(lane, monkeypatch):
    service = _FakeEventStreams(10, plan=[[1, 2], [3, 4, 5, 6, 7, 8, 9, 10]])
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
    assert reason == "budget" and closed is None, "the gap stays open, waiting"


def test_a_gap_older_than_the_stream_keeps_is_recorded_lost_with_its_dates_and_never_asked_for(lane):
    runner = _runner(_FakeEventStreams(1))
    start = datetime.now(UTC) - timedelta(days=8)
    with lane_session("wiki") as s:
        s.add(VersionedGap(feed=FEED, reason="budget", from_time=start, to_time=start + timedelta(hours=2)))
    _tick(runner)
    [(_id, reason, s_, e_, closed)] = _gaps()
    assert reason == "retention" and closed is None, "lost, and never claimed filled"
    assert s_.replace(tzinfo=UTC) == start and e_.replace(tzinfo=UTC) == start + timedelta(hours=2), "its dates kept"
    assert runner._stream.rewinds_requested == 0


def test_a_replay_that_begins_after_the_gap_records_it_lost_not_filled(lane, connected):
    # The service no longer holds events 1-5: its replay starts at 6, after the gap's start (3).
    service = _FakeEventStreams(10, plan=[[1, 2], [3, 4, 5, 6, 7, 8, 9, 10]], oldest=6)
    runner = _runner(service)
    _paused_overflow(runner)
    _tick(runner)
    _replay(runner)
    runner.drain()
    _tick(runner)
    [(_id, reason, _s, _e, closed)] = _gaps()
    assert reason == "retention" and closed is None
    assert runner._refetch.status()["lost"] == 1 and not runner._refetch.replaying


def test_a_restart_in_the_middle_keeps_the_gap_and_reads_again_from_the_same_point(lane, connected):
    service = _FakeEventStreams(10, plan=[[1, 2], [3, 4, 5, 6, 7, 8, 9, 10]])
    runner = _runner(service)
    _paused_overflow(runner)
    _tick(runner)
    # The replay starts and the drain is not there to keep up (the process is ending): the small buffer drops; then it ends.
    _read(runner, 1, on_change=lambda c: runner._adapter.offer(c, runner._refetch.replay_of_push()))
    first_since = _since_of(service.requests[-1])
    [(_id, reason, _s, _e, closed)] = _gaps()
    assert reason == "budget" and closed is None, "the marker is the gap row in the lane file, still open"

    # A new process: a new runner, a new stream, the same lane file.
    service2 = _FakeEventStreams(10)
    again = _runner(service2, buffer_max=50)
    assert not again._refetch.replaying
    _tick(again)
    assert again._stream.rewinds_requested == 1
    _read(again, 1)
    assert _since_of(service2.requests[-1]) == first_since
    again.drain()
    _tick(again)
    [(_id, reason, _s, _e, closed)] = _gaps()
    assert closed is not None
    assert _change_count() == (10, 10)


def test_a_stream_that_cannot_be_rewound_has_no_refetcher():
    class _Plain:
        counters = None

    assert GapRefetcher.supported(_Plain()) is False
