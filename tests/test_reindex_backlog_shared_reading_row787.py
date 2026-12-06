"""Row 787: every polling surface shares ONE reading of the re-index backlog, with a bounded age.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The import dialog polls ``GET /api/backup/reindex-backlog/resume/status`` every 5 s, and that route read the backlog
uncached on the strength of a measurement (about 100 to 180 ms at a million pending articles, plaintext fixture). Field
diagnostics of a large encrypted store during an import: the statement ran 43,266 times in 71 h at 2.08 s mean, 13.1 s at
most, about 22 h of one core. ``/api/jobs`` had a 30 s cache for the same figure, with nothing to stop two polls reading
at once.

Held here: concurrent callers get one computation; a reading past its lifetime is served with its age while ONE re-read
runs; the lifetime is the longer of 30 s and ten times the read's own duration; nothing is re-read while nothing was
written; a reading known to be out of date (the pending imports or the job changed) is not served; an unreadable backlog
is never a zero and is asked again soon; the polled route uses the shared reading.

The clock is never replaced: a reading is aged by moving its own timestamps.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager

import pytest
from sqlalchemy.orm import sessionmaker

import src.api.jobs as jobs_api
from src.database.models import Base, MergeBatch
from tests._app_engine import app_sqlite_engine

_THREAD = "oo-reindex-backlog-read"


@pytest.fixture()
def shared(monkeypatch):
    """The cache over a counted, gateable stand-in for the read; the signature and the write probe are the test's."""
    box = {"pending": 12, "available": True, "signature": ("idle", None, None, 1, 1), "probe": 7, "raise": False}
    reads: list[int] = []
    gate = threading.Event()
    gate.set()
    entered = threading.Event()

    def _read():
        reads.append(1)
        entered.set()
        assert gate.wait(10), "the test never released the read"
        if box["raise"]:
            raise RuntimeError("database is locked")
        return {"available": box["available"], "articles_pending": box["pending"]}

    monkeypatch.setattr("src.backup.merge.reindex_backlog", _read)
    monkeypatch.setattr(jobs_api, "_backlog_signature", lambda: box["signature"])
    monkeypatch.setattr(jobs_api, "_backlog_probe", lambda: box["probe"])
    monkeypatch.setattr(jobs_api, "_backlog_cache", {"at": 0.0, "value": None})
    yield box, reads, gate, entered
    gate.set()
    _join_reads()


def _join_reads() -> None:
    for th in threading.enumerate():
        if th.name == _THREAD:
            th.join(10)
            assert not th.is_alive(), "a background read outlived its test"


def _age(seconds: float) -> None:
    for key in ("at", "checked"):
        jobs_api._backlog_cache[key] -= seconds


def test_concurrent_callers_are_served_by_one_computation(shared):
    _box, reads, gate, entered = shared
    gate.clear()
    out: list[dict] = []
    callers = [threading.Thread(target=lambda: out.append(jobs_api.reindex_backlog_cached())) for _ in range(6)]
    for th in callers:
        th.start()
    assert entered.wait(10)
    gate.set()
    for th in callers:
        th.join(10)
    assert len(reads) == 1, f"{len(reads)} reads for six simultaneous polls"
    assert [o["articles_pending"] for o in out] == [12] * 6
    assert sum(1 for o in out if o["cached"] is False) == 1, "exactly one caller made the read"


def test_a_reading_inside_its_lifetime_is_not_read_again_and_states_its_age(shared):
    _box, reads, _gate, _entered = shared
    first = jobs_api.reindex_backlog_cached()
    assert first["cached"] is False and first["cache_age_s"] < 30 and first["as_of"] and first["read_took_s"] is not None
    _age(jobs_api._BACKLOG_TTL_S - 5)
    again = jobs_api.reindex_backlog_cached()
    assert len(reads) == 1
    assert again["cached"] is True and again["cache_age_s"] >= jobs_api._BACKLOG_TTL_S - 6 and again["reread_running"] is False


def test_past_its_lifetime_the_last_reading_is_served_with_its_age_while_one_reread_runs(shared):
    box, reads, gate, entered = shared
    jobs_api.reindex_backlog_cached()
    box["pending"], box["probe"] = 5, 8  # something was written since
    _age(jobs_api._BACKLOG_TTL_S + 1)
    gate.clear()
    entered.clear()
    stale = jobs_api.reindex_backlog_cached()  # returns at once: the read is on its own thread
    assert stale["articles_pending"] == 12 and stale["cached"] is True and stale["cache_age_s"] >= 30
    assert stale["reread_running"] is True
    assert entered.wait(10)
    for _ in range(4):
        assert jobs_api.reindex_backlog_cached()["articles_pending"] == 12
    assert len(reads) == 2, "a second re-read started beside the one in flight"
    gate.set()
    _join_reads()
    fresh = jobs_api.reindex_backlog_cached()
    assert fresh["articles_pending"] == 5 and fresh["cache_age_s"] < 30 and len(reads) == 2


def test_the_lifetime_is_ten_times_the_reads_own_duration_when_that_is_longer(shared):
    box, reads, _gate, _entered = shared
    jobs_api.reindex_backlog_cached()
    jobs_api._backlog_cache["took_s"] = 13.0  # the slowest read the field diagnostics recorded: 130 s between reads
    box["probe"] = 8
    _age(125)
    assert jobs_api.reindex_backlog_cached()["cache_age_s"] >= 125
    _join_reads()
    assert len(reads) == 1, "a 13 s read was repeated inside ten times its duration"
    _age(10)
    jobs_api.reindex_backlog_cached()
    _join_reads()
    assert len(reads) == 2


def test_nothing_is_read_again_while_nothing_was_written(shared):
    _box, reads, _gate, _entered = shared
    jobs_api.reindex_backlog_cached()
    _age(10_000)
    out = jobs_api.reindex_backlog_cached()
    _join_reads()
    assert len(reads) == 1 and out["cache_age_s"] >= 10_000, "the age stays the reading's real age"


def test_a_reading_taken_without_a_signature_is_read_again_past_its_lifetime_even_with_nothing_written(shared):
    """With no signature held, a change the write gate did not see could never drop the reading: a zero would be served for good."""
    box, reads, _gate, _entered = shared
    box["signature"] = None  # the signature could not be read when the reading was taken
    box["pending"] = 0
    assert jobs_api.reindex_backlog_cached()["articles_pending"] == 0
    box["signature"] = ("idle", None, None, 2, 2)
    box["pending"] = 9  # a batch was merged by a writer the gate did not see: the probe is unchanged
    _age(10_000)
    jobs_api.reindex_backlog_cached()
    _join_reads()
    assert len(reads) == 2, "the reading was kept on the probe alone"
    assert jobs_api.reindex_backlog_cached()["articles_pending"] == 9


def test_a_reading_known_to_be_out_of_date_is_not_served(shared):
    box, reads, _gate, _entered = shared
    assert jobs_api.reindex_backlog_cached()["articles_pending"] == 12
    box["pending"], box["signature"] = 4_800, ("idle", None, None, 2, 2)  # an import was merged a second ago
    out = jobs_api.reindex_backlog_cached()
    assert out["articles_pending"] == 4_800 and out["cached"] is False and len(reads) == 2
    box["pending"], box["signature"] = 0, ("done", 1.0, 2.0, 0, 0)  # the drain ended
    assert jobs_api.reindex_backlog_cached()["articles_pending"] == 0 and len(reads) == 3
    box["signature"] = None  # the signature could not be read: unknown is not "changed"
    assert jobs_api.reindex_backlog_cached()["cached"] is True and len(reads) == 3


def test_a_read_that_ran_across_a_change_is_not_kept(shared):
    box, reads, gate, entered = shared
    gate.clear()
    first: list[dict] = []
    th = threading.Thread(target=lambda: first.append(jobs_api.reindex_backlog_cached()))
    th.start()
    assert entered.wait(10)
    jobs_api.served_cache.invalidate()  # a corpus swap while the read runs
    gate.set()
    th.join(10)
    box["pending"] = 99
    assert first[0]["articles_pending"] == 12, "the caller that asked gets what it read"
    assert jobs_api.reindex_backlog_cached()["articles_pending"] == 99 and len(reads) == 2


def test_an_unreadable_backlog_is_never_a_zero_and_is_asked_again_soon(shared):
    box, reads, _gate, _entered = shared
    box["raise"] = True
    out = jobs_api.reindex_backlog_cached()
    assert out["available"] is False and "articles_pending" not in out
    box["raise"] = False
    assert jobs_api.reindex_backlog_cached()["available"] is False and len(reads) == 1
    _age(jobs_api._BACKLOG_FAILED_TTL_S + 1)  # the probe has not moved: a failure is retried all the same
    jobs_api.reindex_backlog_cached()
    _join_reads()
    assert jobs_api.reindex_backlog_cached()["articles_pending"] == 12 and len(reads) == 2


def test_the_polled_status_route_takes_the_shared_reading(shared):
    from src.api import backup_v2

    _box, reads, _gate, _entered = shared
    one = backup_v2.reindex_backlog_resume_status()
    two = backup_v2.reindex_backlog_resume_status()
    jobs_api._reindex_backlog_rows()
    assert len(reads) == 1, f"the 5 s poll and the task manager read the backlog {len(reads)} times"
    assert one["backlog"]["articles_pending"] == two["backlog"]["articles_pending"] == 12
    assert two["backlog"]["cached"] is True and two["backlog"]["cache_age_s"] is not None


def test_the_signature_follows_the_pending_imports_and_never_reads_their_rows(monkeypatch):
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, future=True)()

    @contextmanager
    def _scope():
        yield session

    monkeypatch.setattr("src.database.session.session_scope", _scope)
    empty = jobs_api._backlog_signature()
    assert empty is not None and empty[3:] == (0, 0)
    session.add(MergeBatch(status="merged"))
    session.commit()
    merged = jobs_api._backlog_signature()
    assert merged[3:] == (1, 1) and merged != empty
    session.query(MergeBatch).update({"status": "reindexed"})
    session.commit()
    assert jobs_api._backlog_signature()[3:] == (0, 0)

    @contextmanager
    def _broken():
        raise RuntimeError("database is locked")
        yield

    monkeypatch.setattr("src.database.session.session_scope", _broken)
    assert jobs_api._backlog_signature() is None
