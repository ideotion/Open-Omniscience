"""The lane's read-only surfaces: Q714's counts, Q712's analytics, Q711 and Q819 step 1.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A lane that has never run is the ordinary state of a fresh install, so the ABSENCE is
what most of these check. "This lane has not run" and "this lane ran and found nothing"
are different facts about an operator's machine, and a route that answered ``0`` to
both would make the Home strip claim a measurement nobody took.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from src.api import wiki_lane
from src.versioned.models import VersionedChange, VersionedEntityFact
from src.versioned.pipeline import ensure_entity
from src.versioned.store import create_lane, dispose_all, lane_session
from src.wiki.pagefacts import encode


@pytest.fixture(autouse=True)
def _fresh_status_cache():
    wiki_lane._reset_status_cache()
    yield
    wiki_lane._reset_status_cache()


@pytest.fixture
def no_lane(tmp_path, monkeypatch):
    """A machine where the lane has never run: no file at all."""
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")
    dispose_all()
    try:
        yield
    finally:
        dispose_all()


@pytest.fixture
def lane(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")
    dispose_all()
    create_lane("wiki")
    try:
        yield
    finally:
        dispose_all()


#: Called with their arguments SPELLED OUT rather than relying on the defaults. A
#: route function invoked directly receives FastAPI's ``Query(...)`` object where HTTP
#: would have put an int, and a test that let that through would be exercising a code
#: path no request can reach.
_ROUTES = (
    ("lane_status", lambda: wiki_lane.lane_status()),
    ("lane_analytics", lambda: wiki_lane.lane_analytics(window_days=7)),
    ("lane_counters", lambda: wiki_lane.lane_counters_route(window_days=7)),
    ("lane_places", lambda: wiki_lane.lane_places(limit=2000)),
)


@pytest.mark.parametrize("name,route", _ROUTES, ids=[n for n, _ in _ROUTES])
def test_every_route_answers_a_NAMED_absence_when_the_lane_has_never_run(no_lane, name, route):
    out = route()
    assert out["measured"] is False
    assert out["reason"] == "lane-never-run"
    assert "never run" in out["detail"]


@pytest.mark.parametrize("name,route", _ROUTES, ids=[n for n, _ in _ROUTES])
def test_no_route_returns_a_ZERO_for_an_absent_lane(no_lane, name, route):
    """A zero is a measurement. A lane that has never run took none.

    ``bool`` is excluded deliberately and not by accident: ``measured: False`` is the
    absence itself, and in Python ``False == 0``, so a naive scan would flag the one
    field that is doing this test's job.
    """
    out = route()
    for key, value in out.items():
        if isinstance(value, bool):
            continue
        assert value != 0, f"{name} answered {key}=0 for a lane with no file"


def test_all_four_routes_share_ONE_absence_shape(no_lane):
    """Two surfaces that word "not run yet" differently eventually disagree about it."""
    shapes = [tuple(sorted(route().keys())) for _n, route in _ROUTES]
    assert len(set(shapes)) == 1, shapes


@pytest.fixture
def empty_lane_file(no_lane):
    """A ``wiki.db`` that exists with NO tables -- what the 0.4 release run's machine had.

    An earlier build opened the lane file without its schema, so the file was there and
    every read raised "no such table: versioned_changes". The routes answered 500 (the
    Home strip's status call at the next boot, 2026-09-26) and the soak bundle recorded
    the counters block as an error.
    """
    from src.versioned.store import lane_path

    path = lane_path("wiki")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    yield


_ALL_READ_ROUTES = (
    *_ROUTES,
    ("lane_sections", lambda: wiki_lane.lane_sections(external_id="en:Example")),
    ("lane_changes", lambda: wiki_lane.lane_changes(limit=50, offset=0)),
)


@pytest.mark.parametrize("name,route", _ALL_READ_ROUTES, ids=[n for n, _ in _ALL_READ_ROUTES])
def test_a_lane_file_with_NO_TABLES_is_named_on_every_route_never_a_500(
    empty_lane_file, name, route
):
    out = route()
    assert out["measured"] is False
    assert out["reason"] == "lane-unreadable", f"{name} answered {out!r}"


def test_every_route_shares_ONE_unreadable_shape(empty_lane_file):
    shapes = {tuple(sorted(route().items())) for _n, route in _ALL_READ_ROUTES}
    assert len(shapes) == 1, shapes


# --------------------------------------------------------------------------- #
# Q714: the lane's own counts, separate from the corpus's.
# --------------------------------------------------------------------------- #
def test_the_status_counts_pages_and_TODAYS_changes_separately(lane):
    now = datetime.now(UTC)
    with lane_session("wiki") as db:
        ensure_entity(db, "en:p1", title="Rome")
        ensure_entity(db, "en:p2", title="Paris")
        db.add(VersionedChange(change_ref="a", feed="stream:en", change_kind="edit", recorded_at=now))
        db.add(
            VersionedChange(
                change_ref="old",
                feed="stream:en",
                change_kind="edit",
                recorded_at=now - timedelta(days=3),
            )
        )
        db.flush()
    out = wiki_lane.lane_status()
    assert out["pages"] == 2
    assert out["changes_today"] == 1
    assert out["changes_total"] == 2


def test_the_status_says_the_count_is_SEPARATE_from_the_article_count(lane):
    """Q714 = a: the "articles" headline stays press unless a lane filter is chosen."""
    out = wiki_lane.lane_status()
    assert "separate from the corpus" in out["caveat"]
    assert "not an article in your press corpus" in out["caveat"]


def test_the_status_names_WHICH_day_it_counted_and_from_when(lane):
    out = wiki_lane.lane_status()
    assert out["day"] == "local"
    assert "T00:00:00" in out["counted_since"], "local midnight, stated"


def test_the_local_midnight_boundary_is_TIMEZONE_AWARE(lane):
    """The lane's timestamp type refuses a naive datetime by name, and it is right to:
    a naive boundary compared against stored UTC shifts the count by the operator's
    offset. This reproduced as a StatementError before the fix."""
    from datetime import datetime as _dt

    out = wiki_lane.lane_status()
    parsed = _dt.fromisoformat(out["counted_since"])
    assert parsed.tzinfo is not None


# --------------------------------------------------------------------------- #
# Q711: the section diff.
# --------------------------------------------------------------------------- #
def test_a_page_the_lane_does_not_follow_is_a_404_not_an_empty_answer(lane):
    with pytest.raises(HTTPException) as exc:
        wiki_lane.lane_sections(external_id="en:p999")
    assert exc.value.status_code == 404


def test_a_followed_page_with_NO_stored_text_says_why_rather_than_showing_nothing(lane):
    with lane_session("wiki") as db:
        ensure_entity(db, "en:p1", title="Rome")
        db.flush()
    out = wiki_lane.lane_sections(external_id="en:p1")
    assert out["measured"] is False
    assert out["reason"] == "no-stored-text"
    assert "HOT tier" in out["detail"] and "budget" in out["detail"]


# --------------------------------------------------------------------------- #
# Q819 step 1: places.
# --------------------------------------------------------------------------- #
def _place(db, external_id, *, lat, lon, qid=None):
    entity = ensure_entity(db, external_id, title=external_id, qid=qid)
    db.flush()
    db.add(
        VersionedEntityFact(
            entity_id=entity.id, name="coordinates", value_json=encode({"lat": lat, "lon": lon})
        )
    )
    db.flush()


def test_a_page_with_no_coordinate_is_ABSENT_and_never_placed_at_null_island(lane):
    with lane_session("wiki") as db:
        ensure_entity(db, "en:p1", title="An idea")
        _place(db, "en:p2", lat=41.9, lon=12.5)
    out = wiki_lane.lane_places(limit=2000)
    assert [p["external_id"] for p in out["points"]] == ["en:p2"]
    assert not any(p["lat"] == 0 and p["lon"] == 0 for p in out["points"])


def test_an_OUT_OF_RANGE_coordinate_is_DROPPED_not_clamped(lane):
    """A clamped coordinate is a point drawn at the edge of the world as though it had
    been measured there."""
    with lane_session("wiki") as db:
        _place(db, "en:p1", lat=999.0, lon=12.5)
        _place(db, "en:p2", lat=41.9, lon=-999.0)
        _place(db, "en:p3", lat=41.9, lon=12.5)
    out = wiki_lane.lane_places(limit=2000)
    assert [p["external_id"] for p in out["points"]] == ["en:p3"]


def test_the_QID_travels_with_each_point_and_a_point_without_one_is_still_drawn(lane):
    """Step 2 (0.5) joins OSM objects on the QID. A point with none is a real place
    with a real coordinate and is marked unjoinable rather than dropped."""
    with lane_session("wiki") as db:
        _place(db, "en:p1", lat=41.9, lon=12.5, qid="Q220")
        _place(db, "en:p2", lat=48.9, lon=2.3)
    out = wiki_lane.lane_places(limit=2000)
    by_id = {p["external_id"]: p for p in out["points"]}
    assert by_id["en:p1"]["qid"] == "Q220" and by_id["en:p1"]["joinable"] is True
    assert by_id["en:p2"]["qid"] is None and by_id["en:p2"]["joinable"] is False
    assert out["with_qid"] == 1


def test_a_BOUNDED_answer_says_it_was_bounded(lane):
    """A truncated set that did not say so would be a silent downsample by another
    name -- the detailed-curves rule applies to points on a map too."""
    with lane_session("wiki") as db:
        for i in range(5):
            _place(db, f"en:p{i}", lat=10.0 + i, lon=20.0 + i)
    out = wiki_lane.lane_places(limit=2)
    assert out["n"] == 2
    assert out["total_with_coordinates"] == 5
    assert out["truncated"] is True


def test_the_places_caveat_distinguishes_an_UNREAD_page_from_a_placeless_one(lane):
    out = wiki_lane.lane_places(limit=2000)
    assert "gap in what has been read, not in the world" in out["caveat"]


def test_the_places_METHOD_names_the_source_of_the_coordinate(lane):
    out = wiki_lane.lane_places(limit=2000)
    assert "prop=coordinates" in out["method"]
    assert "never placed at 0,0" in out["method"]


# --------------------------------------------------------------------------- #
# The map layer's behavioural half, registered so the every-node-suite-has-a-driver
# guard can see it -- a node suite nothing runs is a file, not a test.
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(
    __import__("subprocess").run(["which", "node"], capture_output=True).returncode != 0,
    reason="node is not installed",
)
def test_the_node_driver_runs_the_real_map_layer():
    import pathlib
    import subprocess
    import sys

    root = pathlib.Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        ["node", str(root / "tests" / "wiki_map_layer_node_test.js")],
        capture_output=True,
        text=True, encoding="utf-8",
    )
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    assert proc.returncode == 0, proc.stderr or proc.stdout


# --------------------------------------------------------------------------- #
# An exception's own words must not travel in a response body.
#
# CodeQL flagged `POST /api/wiki/pages`'s pin result for exactly this, and it was
# right: `LaneAbsentError` names the database FILE, and a generic failure carries
# whatever the driver put in its message. Loopback-only is not a reason to hand
# internals to a surface -- the response carries the TOKEN the UI translates plus a
# fixed explanation, and the exception goes to the log.
# --------------------------------------------------------------------------- #
def test_a_pin_that_fails_returns_a_TOKEN_and_never_the_exceptions_own_words(
    tmp_path, monkeypatch, caplog
):
    import logging

    from src.api import wiki as wiki_api

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")

    secret = "/a/path/that/should/never/reach/a/response.db"

    def explode(*_a, **_kw):
        raise RuntimeError(secret)

    monkeypatch.setattr("src.versioned.store.lane_session", explode)
    with caplog.at_level(logging.WARNING, logger="api.wiki"):
        out = wiki_api._pin_to_hot("en", "Rome", 101)

    assert out["ok"] is False
    assert out["reason"] == "pin_failed", "a token the UI can translate"
    blob = " ".join(str(v) for v in out.values())
    assert secret not in blob, "the exception's message reached the response body"
    assert "RuntimeError" not in blob, "so did its type"
    # Row 1241 (R1112): the error can quote the page's title, so the log keeps its class and where it was raised, not its words
    said = "\n".join(caplog.handler.format(r) for r in caplog.records)
    assert "could not pin a page (length=" in said and "RuntimeError" in said, "the LOG still says what failed: an operator needs it"
    assert secret not in said and "Rome" not in said, "a log line quotes typed text or the words of an error raised over it"


def test_an_ABSENT_lane_says_so_without_naming_the_database_file(tmp_path, monkeypatch):
    from src.api import wiki as wiki_api

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")

    from src.versioned.store import LaneAbsentError

    def absent(*_a, **_kw):
        raise LaneAbsentError("the wiki lane has no database file at wiki.db")

    monkeypatch.setattr("src.versioned.store.lane_session", absent)
    out = wiki_api._pin_to_hot("en", "Rome", 101)
    assert out["reason"] == "lane_absent"
    assert "wiki.db" not in " ".join(str(v) for v in out.values())
    assert "has not been started" in out["detail"], "and still says what happened"


# ---- the status poll is read once per window, not once per poll (10-16 zips: 528 calls, p50 2.0 s over three full scans) ----


def _count_lane_reads(monkeypatch):
    calls = []
    real = wiki_lane._read_status

    def spy(midnight):
        calls.append(1)
        return real(midnight)

    monkeypatch.setattr(wiki_lane, "_read_status", spy)
    return calls


def test_a_second_poll_inside_the_window_does_not_read_the_lane_and_says_how_old_it_is(lane, monkeypatch):
    calls = _count_lane_reads(monkeypatch)
    first = wiki_lane.lane_status()
    second = wiki_lane.lane_status()
    assert len(calls) == 1
    assert first["cached"] is False and first["age_s"] == 0.0
    assert second["cached"] is True and second["age_s"] >= 0.0
    assert second["pages"] == first["pages"] and second["measured"] is True


def _wait_refreshed(timeout=10.0):
    import time as _t

    end = _t.monotonic() + timeout
    while _t.monotonic() < end:
        with wiki_lane._STATUS_LOCK:
            if not wiki_lane._STATUS_REFRESHING:
                return
        _t.sleep(0.01)
    raise AssertionError("the background refresh never finished")


def test_past_the_window_the_old_answer_is_served_at_once_and_one_background_read_replaces_it(lane, monkeypatch):
    calls = _count_lane_reads(monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(wiki_lane.time, "monotonic", lambda: clock[0])
    first = wiki_lane.lane_status()
    clock[0] += wiki_lane._STATUS_TTL_S - 1
    wiki_lane.lane_status()
    assert len(calls) == 1
    clock[0] += 2
    stale = wiki_lane.lane_status()
    assert stale["cached"] is True and stale["refreshing"] is True, "answered from the kept figures, and says a re-read is under way"
    assert stale["age_s"] > wiki_lane._STATUS_TTL_S - 1 and stale["pages"] == first["pages"]
    _wait_refreshed()
    assert len(calls) == 2, "exactly one background read"
    fresh = wiki_lane.lane_status()
    assert fresh["cached"] is True and "refreshing" not in fresh and fresh["age_s"] < 1.0, "the refresh replaced the kept answer"


def test_a_poll_past_the_window_never_waits_on_a_scan_in_flight(lane, monkeypatch):
    import threading

    clock = [1000.0]
    monkeypatch.setattr(wiki_lane.time, "monotonic", lambda: clock[0])
    wiki_lane.lane_status()
    gate = threading.Event()
    real = wiki_lane._read_status
    started = []

    def slow(midnight):
        started.append(1)
        assert gate.wait(10), "the test releases the scan"
        return real(midnight)

    monkeypatch.setattr(wiki_lane, "_read_status", slow)
    clock[0] += wiki_lane._STATUS_TTL_S + 1
    answers = [wiki_lane.lane_status() for _ in range(5)]  # none may block: the scan is held shut
    assert all(a["cached"] is True and a["refreshing"] is True for a in answers)
    assert len(started) <= 1, "five polls, at most one scan"
    gate.set()
    _wait_refreshed()


def test_a_refresh_that_fails_drops_the_kept_answer_so_the_next_poll_says_what_happened(lane, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(wiki_lane.time, "monotonic", lambda: clock[0])
    wiki_lane.lane_status()
    monkeypatch.setattr(wiki_lane, "_read_status", lambda _m: wiki_lane._unreadable("status", RuntimeError("x")))
    clock[0] += wiki_lane._STATUS_TTL_S + 1
    assert wiki_lane.lane_status()["cached"] is True
    _wait_refreshed()
    out = wiki_lane.lane_status()
    assert out.get("measured") is not True and out.get("cached") is not True, "a stale figure does not outlive the lane's ability to confirm it"


def test_a_new_local_day_is_read_again_even_inside_the_window(lane, monkeypatch):
    calls = _count_lane_reads(monkeypatch)
    wiki_lane.lane_status()
    with wiki_lane._STATUS_LOCK:
        key, (at, ans) = next(iter(wiki_lane._STATUS_CACHE.items()))
        wiki_lane._STATUS_CACHE[key] = (at, {**ans, "counted_since": "2000-01-01T00:00:00+00:00"})
    wiki_lane.lane_status()
    assert len(calls) == 2


def test_an_unreadable_lane_is_never_kept_so_the_next_poll_reads_again(empty_lane_file, monkeypatch):
    calls = _count_lane_reads(monkeypatch)
    assert wiki_lane.lane_status()["reason"] == "lane-unreadable"
    assert wiki_lane.lane_status()["reason"] == "lane-unreadable"
    assert len(calls) == 2


def test_concurrent_polls_share_one_read(lane, monkeypatch):
    import threading

    calls = _count_lane_reads(monkeypatch)
    out: list = []
    threads = [threading.Thread(target=lambda: out.append(wiki_lane.lane_status())) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1 and len(out) == 6 and all(o["measured"] for o in out)


def test_a_refresh_that_outlives_a_reset_neither_writes_nor_clears_the_flag_of_a_newer_one(lane, monkeypatch):
    import threading

    clock = [1000.0]
    monkeypatch.setattr(wiki_lane.time, "monotonic", lambda: clock[0])
    wiki_lane.lane_status()
    gate = threading.Event()
    real = wiki_lane._read_status

    def slow(midnight):
        assert gate.wait(10), "the test releases the scan"
        return real(midnight)

    monkeypatch.setattr(wiki_lane, "_read_status", slow)
    clock[0] += wiki_lane._STATUS_TTL_S + 1
    key = next(iter(wiki_lane._STATUS_CACHE))
    assert wiki_lane.lane_status()["refreshing"] is True
    wiki_lane._reset_status_cache()  # the old refresh is now one generation behind
    with wiki_lane._STATUS_LOCK:
        wiki_lane._STATUS_REFRESHING.add(key)  # a newer refresh of the same key owns the flag
    gate.set()
    import time as _t

    end = _t.monotonic() + 5
    while _t.monotonic() < end and threading.active_count() > 1 and any(t.name == "oo-wiki-lane-status" for t in threading.enumerate()):
        _t.sleep(0.01)
    with wiki_lane._STATUS_LOCK:
        assert key in wiki_lane._STATUS_REFRESHING, "the stale refresh did not clear the newer one's flag"
        assert key not in wiki_lane._STATUS_CACHE, "and did not write after the reset"
