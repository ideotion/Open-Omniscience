"""Row 789 (part of row 703): the alert strip's background refresh is a series of bounded reads.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Field observation, in general words: on large stores a pooled connection of the ``alerts-poll-refresh`` thread was
seen more than three hours old while the write-ahead log could not be reset. The refresh ran every statement of
``compute_alerts`` on one session with no bound on any of them.

What these tests hold, on a real SQLite file in WAL mode behind a small pool:
  * between two statements of the refresh (where its Python work happens) the refresh holds NO pooled connection,
    and no connection of the pool has a transaction open;
  * a checkpoint that resets the log completes while a refresh is in progress, on the app's driver mode and on an
    engine that sends an explicit BEGIN (where one session used to be one snapshot for the whole refresh);
  * a statement that runs past the bound is stopped, and the bound is the one Home puts on the producer of the same
    scan (``PRODUCER_DEADLINE_S``);
  * a refresh whose convergence scan was stopped stores new hazards and watches beside the last whole scan of the same
    store (``convergences_as_of`` says when that scan was made; null when there is none); during the wait that
    follows, refreshes run without the scan; a cold cache in the wait gets a strip, not "building"; a whole scan
    clears the wait; a scan of one store is never carried into another;
  * the payload the refresh stores equals a plain ``compute_alerts`` over the same store;
  * what the refresh carries between statements is plain values: a loaded entity is detached and reading it sends
    no statement; a session with unwritten work is left alone.

WHICH OF THEM FAIL WITHOUT THE CHANGE: the pool one, the explicit-BEGIN checkpoint one, the stopped-statement ones
and the detached-entity one. The five carry/wait tests also fail on the first version of this change (which kept the
whole earlier strip and started no refresh during the wait). The checkpoint test on the app's driver mode passes either way and says so: in that mode a
statement that has ended holds no place in the log, so there the bound on each statement is what the change adds.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import event, func, inspect, literal_column, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from src.analytics import convergence, poll_cache
from src.analytics.alerts import compute_alerts
from src.database import session as app_session
from src.database.models import (
    Article,
    ArticleMentionedDate,
    ArticleMentionedPlace,
    Base,
    Source,
    Watch,
    WatchMatch,
)
from tests._app_engine import app_sqlite_engine

_KEY = poll_cache._key(48, 48, 45)


def _seed(s) -> None:
    """Two outlets, three articles on one place and day (one convergence), one fired watch, one hazard article."""
    s.add(Source(id=1, name="Alpha", domain="alpha.test", country="fr"))
    s.add(Source(id=2, name="Beta", domain="beta.test", country="us"))
    s.commit()
    on = date.today() - timedelta(days=5)
    now = datetime.now(UTC)
    for aid, src in ((101, 1), (102, 2), (103, 1)):
        s.add(Article(
            id=aid, url=f"https://x.test/{aid}", canonical_url=f"https://x.test/{aid}", source_id=src,
            title=f"Story {aid}", content="event body text", hash=f"h{aid}", language="en",
            published_at=now, created_at=now,
        ))
        s.add(ArticleMentionedPlace(
            article_id=aid, name="Gaza", country="ps", kind="city", mentions=1, lat=31.5, lon=34.45,
            extractor="lexical-v1",
        ))
        s.add(ArticleMentionedDate(
            article_id=aid, mentioned_on=on, precision="day", extractor="dateextract", status="candidate",
        ))
    s.add(Article(
        id=201, url="hazard://usgs/ev1", canonical_url="hazard://usgs/ev1", source_id=1, title="M 6.1",
        content="quake", hash="h201", language="en", published_at=now, created_at=now,
    ))
    naive = now.replace(tzinfo=None)
    w = Watch(name="Flood watch", query="flood", threshold=3, window_days=7, enabled=True, last_matched_at=naive)
    s.add(w)
    s.flush()
    s.add(WatchMatch(watch_id=w.id, matched_at=naive, n_articles=2, new_articles=2, article_ids=json.dumps([901, 902])))
    s.commit()


@pytest.fixture()
def store(monkeypatch, tmp_path):
    """``build(explicit_begin=False)`` -> (engine, path, raw connections): a seeded WAL file behind a pool of two, wired
    as the store ``session_scope`` opens. ``explicit_begin`` takes pysqlite out of its legacy mode and sends a real
    BEGIN when a transaction starts, so a session that has read holds a snapshot until its transaction ends."""
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OO_ALERTS_CACHE_TTL_S", "600")
    (tmp_path / "data").mkdir()
    from src.hazards.store import save_snapshot

    save_snapshot([{
        "id": "ev1", "source": "usgs", "type": "earthquake", "title": "M 6.1", "severity": "strong",
        "magnitude": 6.1, "lat": 1.0, "lon": 2.0, "time": datetime.now(UTC).isoformat(),
    }])
    poll_cache.clear()
    path = tmp_path / "corpus.db"
    made = []

    def build(explicit_begin: bool = False, **pool):
        eng = app_sqlite_engine(
            path, poolclass=QueuePool, pool_size=2, max_overflow=0, connect_args={"check_same_thread": False}, **pool,
        )
        raws: list = []

        @event.listens_for(eng, "connect")
        def _connect(dbapi, _record):
            if explicit_begin:
                dbapi.isolation_level = None
            raws.append(dbapi)

        if explicit_begin:
            @event.listens_for(eng, "begin")
            def _begin(conn):
                conn.exec_driver_sql("BEGIN")

        Base.metadata.create_all(eng)
        factory = sessionmaker(bind=eng, autocommit=False, autoflush=False, future=True)
        with factory() as s:
            _seed(s)
        monkeypatch.setattr(app_session, "SessionLocal", factory)
        made.append(eng)
        return eng, path, raws

    yield build
    poll_cache.clear()
    for eng in made:
        eng.dispose()


def _commit_a_frame(path) -> None:
    """Another connection commits, so the log holds a frame that an older snapshot predates."""
    con = sqlite3.connect(path, timeout=0)
    try:
        con.execute("UPDATE sources SET name = name")
        con.commit()
    finally:
        con.close()


def _reset_is_blocked(path) -> int:
    """``wal_checkpoint(TRUNCATE)`` from a third connection with no busy wait: 1 when a reader holds the log, 0 when
    the log was reset."""
    con = sqlite3.connect(path, timeout=0)
    try:
        return con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    finally:
        con.close()


def _probe_between_statements(monkeypatch, eng, path, raws) -> dict:
    """Stand in the middle of the scan (after its place read, before its date read: where the refresh's Python work is)
    and record what a checkpoint, the pool and the driver see there."""
    seen: dict = {}
    real = convergence._window_dates_for_articles

    def slow_step(session, article_ids, **kw):
        _commit_a_frame(path)
        seen["checked_out"] = eng.pool.checkedout()
        seen["in_transaction"] = [bool(c.in_transaction) for c in raws]
        seen["reset_blocked"] = _reset_is_blocked(path)
        seen["thread"] = threading.current_thread().name
        return real(session, article_ids, **kw)

    monkeypatch.setattr(convergence, "_window_dates_for_articles", slow_step)
    return seen


def _run_the_background_refresh() -> dict:
    """The real path: ``refresh()`` starts the ``alerts-poll-refresh`` thread over ``session_scope``; wait for it and
    return what it stored."""
    poll_cache.refresh()
    for t in threading.enumerate():
        if t.name == "alerts-poll-refresh":
            t.join(60)
    deadline = time.monotonic() + 60
    while poll_cache._BUILD_LOCK.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not poll_cache._BUILD_LOCK.locked(), "the refresh finished"
    with poll_cache._LOCK:
        entry = poll_cache._CACHE.get(_KEY)
    assert entry is not None, "the refresh stored its payload"
    return entry["payload"]


def test_the_refresh_holds_no_connection_between_its_statements(store, monkeypatch):
    eng, path, raws = store()
    seen = _probe_between_statements(monkeypatch, eng, path, raws)
    payload = _run_the_background_refresh()
    assert seen["thread"] == "alerts-poll-refresh", "the probe ran inside the refresh"
    assert seen["checked_out"] == 0, "no pooled connection is out while the refresh works between two statements"
    assert seen["in_transaction"] and not any(seen["in_transaction"]), "no connection has a transaction open"
    assert payload["sources_used"] == {"hazards": 1, "watches": 1, "convergences": 1}, "and the scan still finished"
    assert eng.pool.checkedout() == 0


@pytest.mark.parametrize("explicit_begin", [False, True], ids=["app-driver-mode", "explicit-begin"])
def test_the_log_can_be_reset_while_a_refresh_is_in_progress(store, monkeypatch, explicit_begin):
    """``explicit-begin`` is the case the change turns: there the session's first read used to open one snapshot for
    the whole refresh. On the app's driver mode the reset completed before the change as well (a statement that has
    ended holds nothing), and this pins that it still does."""
    eng, path, raws = store(explicit_begin=explicit_begin)
    seen = _probe_between_statements(monkeypatch, eng, path, raws)
    _run_the_background_refresh()
    assert seen["reset_blocked"] == 0, "the checkpoint reset the log in the middle of the refresh"
    assert not any(seen["in_transaction"]), "no connection of the refresh was in a transaction between its statements"


def test_the_stored_payload_equals_a_plain_compute(store):
    eng, _path, _raws = store()
    stored = _run_the_background_refresh()
    with sessionmaker(bind=eng, future=True)() as plain:
        live = compute_alerts(plain, within_hours=48, hazard_max_age_hours=48, convergence_lookback_days=45)
    # The snapshot's age is a clock reading taken by each call; every other field is a figure of the store.
    stored, live = dict(stored), dict(live)
    assert abs(stored.pop("hazards_age_hours") - live.pop("hazards_age_hours")) <= 0.01
    assert stored == live
    assert stored["tiers"]["info"]["hazards"][0]["article_id"] == 201, "the hazard's article link was read"
    assert stored["tiers"]["watch"]["article_ids"] == [902, 901]  # newest first (row 1138)
    assert stored["tiers"]["info"]["convergences"][0]["n_articles"] == 3


def _a_scan_that_never_ends(monkeypatch, bound_s: float = 0.2) -> dict:
    """Put the producers' bound at ``bound_s`` and stand a statement that would count for a very long time in the
    scan's place. Returns what the scan saw: how often it ran, how each run ended, how long the last took."""
    from src.briefing import registry

    monkeypatch.setattr(registry, "PRODUCER_DEADLINE_S", bound_s)
    outcome: dict = {"runs": 0}

    def endless_scan(session, **_kw):
        outcome["runs"] += 1
        started = time.monotonic()
        counting = literal_column(
            "(WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 400000000) SELECT count(*) FROM c)"
        )
        try:
            session.execute(select(counting)).scalar()
            outcome["stopped"] = None
        except Exception as exc:
            outcome["stopped"] = type(exc)
            raise
        finally:
            outcome["took"] = time.monotonic() - started

    monkeypatch.setattr(convergence, "find_convergences", endless_scan)
    return outcome


def test_on_a_cold_cache_a_stopped_refresh_is_stored(store, monkeypatch):
    """The refresh had no bound on a statement. One that would count for a long time is stopped at the bound; with
    nothing earlier to keep, the payload is stored with that part empty beside the parts that were read."""
    from src.database.maintenance import StatementTimeout

    store()
    outcome = _a_scan_that_never_ends(monkeypatch)
    payload = _run_the_background_refresh()
    assert outcome["stopped"] is StatementTimeout
    assert outcome["took"] < 20
    assert payload["tiers"]["info"]["convergences"] == []
    assert payload["sources_used"]["watches"] == 1, "the parts read before it are kept"


def _served(eng) -> dict:
    with sessionmaker(bind=eng, future=True)() as s:
        return poll_cache.get_alerts(s)


def _a_newer_hazard_snapshot() -> None:
    """The disk snapshot changes between two refreshes: a later refresh that read it shows ``M 6.4``."""
    from src.hazards.store import save_snapshot

    save_snapshot([{
        "id": "ev2", "source": "usgs", "type": "earthquake", "title": "M 6.4", "severity": "strong",
        "magnitude": 6.4, "lat": 1.0, "lon": 2.0, "time": datetime.now(UTC).isoformat(),
    }])


def _hazard_titles(payload: dict) -> list:
    return [h["title"] for t in payload["tiers"].values() for h in t["hazards"]]


def _age_the_entry(seconds: float) -> float:
    """Move the entry and the scan it carries back in time; returns the scan's new time."""
    with poll_cache._LOCK:
        entry = poll_cache._CACHE[_KEY]
        entry["built_at"] -= seconds
        if entry.get("found_at") is not None:
            entry["found_at"] -= seconds
        return entry.get("found_at") or entry["built_at"]


def test_a_stopped_scan_stores_new_hazards_and_watches_with_the_last_whole_scan(store, monkeypatch):
    """The stopped scan is the only part put off: hazards (a disk snapshot) and watches are read anew and stored, beside
    the last whole scan, and ``convergences_as_of`` says when that scan was made."""
    eng, _path, _raws = store()
    good = _run_the_background_refresh()
    assert good["sources_used"]["convergences"] == 1
    scanned_at = _age_the_entry(5000.0)
    _a_newer_hazard_snapshot()

    outcome = _a_scan_that_never_ends(monkeypatch)
    after = _run_the_background_refresh()
    assert outcome["runs"] == 1 and outcome["stopped"] is not None, "the second refresh's scan ran and was stopped"
    assert _hazard_titles(after) == ["M 6.4"], "hazards are the snapshot read by this refresh"
    assert after["sources_used"]["watches"] == 1, "watches were read by this refresh"
    assert after["tiers"]["info"]["convergences"] == good["tiers"]["info"]["convergences"], "the last whole scan"
    assert after["sources_used"]["convergences"] == 1 and after["total"] == good["total"]
    served = _served(eng)
    assert served["cache_age_s"] < 60, "the strip itself is new"
    assert served["convergences_as_of"] == poll_cache._iso(scanned_at), "its convergences say when they were scanned"
    assert served["convergences_as_of"] != served["as_of"]


def test_a_scan_older_than_the_carry_limit_is_not_carried(store, monkeypatch):
    """The strip shows no time for its convergences, so a scan that keeps being stopped must not leave a list of any age on
    screen: past ``_CARRY_MAX_S`` nothing is carried, and the strip shows no convergences, as main did for a failed scan."""
    eng, _path, _raws = store()
    good = _run_the_background_refresh()
    assert good["sources_used"]["convergences"] == 1
    _age_the_entry(poll_cache._CARRY_MAX_S + 60.0)
    _a_scan_that_never_ends(monkeypatch)
    after = _run_the_background_refresh()
    assert after["sources_used"]["convergences"] == 0 and after["tiers"]["info"]["convergences"] == []
    assert _served(eng)["convergences_as_of"] is None


def test_during_the_wait_refreshes_run_without_the_scan(store, monkeypatch):
    """Otherwise every scrape pass, and every poll of an entry older than the TTL, would start the scan again and hold
    the log for the bound each time. The wait is ``_STOPPED_RETRY_TTLS`` TTLs from the end of the stopped refresh and
    puts off the scan only: a refresh still reads hazards and watches and carries the last whole scan."""
    eng, _path, _raws = store()
    _run_the_background_refresh()
    scanned_at = _age_the_entry(100.0)
    outcome = _a_scan_that_never_ends(monkeypatch)
    before = time.monotonic()
    _run_the_background_refresh()
    assert outcome["runs"] == 1
    wait = poll_cache._STOPPED_RETRY_TTLS * poll_cache._ttl_s()
    assert wait == 3600, "six TTLs of 600 s: one hour"
    with poll_cache._LOCK:
        not_before = poll_cache._RETRY_NOT_BEFORE[_KEY]
    assert before + wait <= not_before <= time.monotonic() + wait

    # A scrape pass during the wait: a refresh runs, reads the new snapshot, and does not run the scan.
    _a_newer_hazard_snapshot()
    during = _run_the_background_refresh()
    assert outcome["runs"] == 1, "the scan was not run"
    assert _hazard_titles(during) == ["M 6.4"], "the refresh itself ran"
    assert during["sources_used"]["convergences"] == 1, "the last whole scan is carried"
    # A poll of an entry older than the TTL: the same.
    with poll_cache._LOCK:
        poll_cache._CACHE[_KEY]["built_at"] = 1.0
    assert _served(eng)["cached"] is True
    _run_the_background_refresh()
    assert outcome["runs"] == 1
    served = _served(eng)
    assert served["cache_age_s"] < 60 and served["convergences_as_of"] == poll_cache._iso(scanned_at)
    with poll_cache._LOCK:
        assert poll_cache._RETRY_NOT_BEFORE[_KEY] == not_before, "the wait is not lengthened by the refreshes in it"


def test_a_cold_cache_during_the_wait_stores_hazards_and_watches_and_is_never_left_building(store, monkeypatch):
    eng, _path, _raws = store()
    outcome = _a_scan_that_never_ends(monkeypatch)
    with poll_cache._LOCK:
        poll_cache._RETRY_NOT_BEFORE[_KEY] = time.monotonic() + 3600
    first = _served(eng)
    if first.get("building"):
        assert poll_cache._BUILD_LOCK.locked() or poll_cache._CACHE.get(_KEY), "'building' only while a build runs"
    stored = _run_the_background_refresh()
    assert outcome["runs"] == 0, "the scan was not run during the wait"
    assert _hazard_titles(stored) == ["M 6.1"] and stored["sources_used"]["watches"] == 1
    assert stored["tiers"]["info"]["convergences"] == [] and stored["sources_used"]["convergences"] == 0
    served = _served(eng)
    assert not served.get("building"), "a poll after the build gets the strip"
    assert "convergences_as_of" in served and served["convergences_as_of"] is None, "no scan is behind it"


def test_a_whole_scan_clears_the_wait_and_renews_convergences_as_of(store, monkeypatch):
    eng, _path, _raws = store()
    real_scan = convergence.find_convergences
    _run_the_background_refresh()
    old = _age_the_entry(5000.0)
    _a_scan_that_never_ends(monkeypatch)
    _run_the_background_refresh()
    assert _served(eng).get("convergences_as_of") == poll_cache._iso(old)

    # The wait over, the scan runs again; this time whole, which clears the wait.
    monkeypatch.setattr(convergence, "find_convergences", real_scan)
    with poll_cache._LOCK:
        poll_cache._RETRY_NOT_BEFORE[_KEY] = time.monotonic() - 1
    whole = _run_the_background_refresh()
    assert whole["sources_used"]["convergences"] == 1
    with poll_cache._LOCK:
        assert _KEY not in poll_cache._RETRY_NOT_BEFORE
    served = _served(eng)
    assert served["convergences_as_of"] == served["as_of"], "the scan is as new as the strip"


def test_a_scan_of_one_store_is_never_carried_into_another(store, monkeypatch):
    """The entry was built over another database (another bind): its scan is not carried; the strip of this store shows
    no convergence and says no scan is behind it."""
    eng, _path, _raws = store()
    _run_the_background_refresh()
    with poll_cache._LOCK:
        poll_cache._CACHE[_KEY]["bind"] = object()  # built over another store
    _a_scan_that_never_ends(monkeypatch)
    after = _run_the_background_refresh()
    assert after["tiers"]["info"]["convergences"] == [] and after["sources_used"]["convergences"] == 0
    with poll_cache._LOCK:
        entry = poll_cache._CACHE[_KEY]
    assert entry["bind"] is eng and entry.get("found") is None
    served = _served(eng)
    assert "convergences_as_of" in served and served["convergences_as_of"] is None


def test_the_bound_is_the_one_home_puts_on_the_same_scan(store, monkeypatch):
    from src.briefing.registry import PRODUCER_DEADLINE_S
    from src.database import maintenance

    store()
    asked: list = []
    real = maintenance.statement_deadline

    def recording(session, seconds=None):
        asked.append(seconds)
        return real(session, seconds=seconds)

    monkeypatch.setattr(maintenance, "statement_deadline", recording)
    _run_the_background_refresh()
    assert PRODUCER_DEADLINE_S == 600
    assert asked and set(asked) == {PRODUCER_DEADLINE_S}, "every statement of the refresh, each under its own"


def test_a_checkout_the_pool_could_not_serve_counts_as_stopped(store):
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    eng, _path, _raws = store(pool_timeout=0.2)
    held = [eng.connect(), eng.connect()]  # the whole pool
    try:
        factory = sessionmaker(bind=eng, autocommit=False, autoflush=False, future=True)
        with factory() as s, poll_cache._one_bounded_read_at_a_time(s) as reads:
            with pytest.raises(PoolTimeout):
                s.execute(select(func.count()).select_from(Source)).scalar()
            assert reads["stopped"] == "TimeoutError"
    finally:
        for c in held:
            c.close()


def test_what_the_refresh_carries_is_plain_values(store):
    eng, _path, _raws = store()
    statements: list[str] = []
    event.listen(eng, "before_cursor_execute", lambda *a: statements.append(a[2]))
    with sessionmaker(bind=eng, autocommit=False, autoflush=False, future=True)() as s:
        with poll_cache._one_bounded_read_at_a_time(s):
            watch = s.execute(select(Watch)).scalars().first()
            rows = s.query(Source.id, Source.name).order_by(Source.id).all()
            n = s.execute(select(func.count()).select_from(Article)).scalar()
            assert eng.pool.checkedout() == 0
            sent = len(statements)
            assert inspect(watch).detached, "a loaded entity no longer belongs to the session"
            assert (watch.name, watch.query) == ("Flood watch", "flood")
            assert len(statements) == sent, "reading it sends no statement"
        assert [tuple(r) for r in rows] == [(1, "Alpha"), (2, "Beta")]
        assert n == 4
        # Outside the block the session is an ordinary one again.
        s.execute(select(Source)).scalars().all()
        assert eng.pool.checkedout() == 1


def test_a_session_with_unwritten_work_is_left_alone(store):
    eng, _path, _raws = store()
    with sessionmaker(bind=eng, autocommit=False, autoflush=False, future=True)() as s:
        with poll_cache._one_bounded_read_at_a_time(s):
            extra = Source(id=3, name="Gamma", domain="gamma.test", country="de")
            s.add(extra)
            assert s.execute(select(func.count()).select_from(Source)).scalar() == 2
            assert extra in s.new, "the pending row was not dropped"
        s.commit()
        assert s.execute(select(func.count()).select_from(Source)).scalar() == 3
