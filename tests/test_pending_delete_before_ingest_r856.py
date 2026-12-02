"""R856 (4), docket row 409 stage 4f part 4: a collection pass finishes the pending source deletes this copy may finish
before it ingests, and logs what happened with counts only.

Nothing happens (one indexed read, nothing logged) when no delete is pending, which is every corpus without segment files.
One that cannot finish yet stays pending; another copy's, a put-back one and a dismissed one are left for a person exactly as
``finish_pending`` leaves them. A failure never stops the pass."""

from __future__ import annotations

import logging

import pytest

from src.database import segment_delete
from tests import test_deletion_pending_sources_list_r856 as listed
from tests import test_segment_delete as base
from tests import test_segment_delete_evidence_r856 as r856

data, shared, session, _no_writer_left = base.data, base.shared, base.session, base._no_writer_left
_two_segments = base._two_segments

_LOGGER = "src.database.segment_delete"


def test_nothing_pending_is_one_read_and_no_log(data, session, shared, monkeypatch, caplog):
    monkeypatch.setattr(segment_delete, "finish_pending", lambda *a, **k: pytest.fail("no intent: nothing to finish"))
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        assert segment_delete.finish_pending_before_ingest(session) is None
    assert not caplog.records


def test_this_copy_s_own_pending_delete_finishes_and_the_log_carries_counts_only(data, session, shared, monkeypatch, caplog):
    _two_segments(shared)
    r856._pending_7(monkeypatch, session)  # segment 2 failed; it is readable again now
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        counts = segment_delete.finish_pending_before_ingest(session)
    assert counts == {"finished": 1, "pending": 0, "other_copy": 0, "put_back": 0, "dismissed": 0}
    assert segment_delete.read_intent(session, 7) is None
    (rec,) = [r for r in caplog.records if "before ingest" in r.getMessage()]
    # counts only: no source name, id or address
    assert rec.getMessage() == ("pending source deletes before ingest: 1 finished, 0 still pending, 0 another copy's, "
                                "0 put back, 0 dismissed")


def test_a_delete_that_still_cannot_finish_stays_pending(data, session, shared, monkeypatch):
    _two_segments(shared)
    r856._pending_7(monkeypatch, session)

    def still_failing(seg, con, source_id, g=0):
        raise OSError("the disk went away")

    monkeypatch.setattr(segment_delete, "_delete_in_segment", still_failing)
    counts = segment_delete.finish_pending_before_ingest(session)
    assert counts is not None and counts["finished"] == 0 and counts["pending"] == 1
    session.expire_all()
    assert 7 in segment_delete.pending_deletions(session)


def test_another_copy_s_delete_is_left_for_a_person(data, session, shared, monkeypatch):
    _two_segments(shared)
    rec = r856._pending_7(monkeypatch, session)
    listed._not_ours(data, rec)
    session.expire_all()
    counts = segment_delete.finish_pending_before_ingest(session)
    assert counts is not None and counts["other_copy"] == 1 and counts["finished"] == 0
    assert base._rows(data, 2, 7)[0] == 2, "nothing of it deleted"


def test_a_failure_is_logged_and_never_stops_the_pass(data, session, shared, monkeypatch, caplog):
    _two_segments(shared)
    r856._pending_7(monkeypatch, session)

    def boom(*_a, **_k):
        raise RuntimeError("the gate was busy")

    monkeypatch.setattr(segment_delete, "finish_pending", boom)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        assert segment_delete.finish_pending_before_ingest(session) is None
    assert any("not finished before this ingest pass" in r.getMessage() for r in caplog.records)
    session.expire_all()
    assert 7 in segment_delete.pending_deletions(session), "it stays pending for a later pass or a person"


def test_the_collection_pass_finishes_pending_deletes_before_it_chooses_its_sources(monkeypatch):
    from src.scheduler import runner

    order: list[str] = []

    class _Stop(Exception):
        pass

    def chosen(*_a, **_k):
        order.append("select")
        raise _Stop

    monkeypatch.setattr(segment_delete, "finish_pending_before_ingest", lambda _s: order.append("finish"))
    monkeypatch.setattr(runner, "select_sources", chosen)
    with pytest.raises(_Stop):
        runner.run_scrape_once(object(), object(), runner.SchedulerSettings())
    assert order == ["finish", "select"]


def test_a_delete_a_person_finished_after_the_list_was_read_starts_nothing_new(data, session, shared, monkeypatch):
    """Security read 1 (#2551): the pass reads the pending list once, then finishes each delete. A person's click may
    finish one in between, and the freed id may then belong to a NEW source: the pass must never start a delete itself."""
    import sqlite3

    _two_segments(shared)
    r856._pending_7(monkeypatch, session)
    real = segment_delete.pending_deletions

    def listed_then_finished_by_a_person(session_):
        out = real(session_)
        assert segment_delete.delete_source_everywhere(session_, 7, adopt=True) is True  # the person's click
        con = sqlite3.connect(data / "open_omniscience.db")
        con.execute("INSERT INTO sources (id, name, domain) VALUES (7, 'new', 'new.test')")  # the id, reused
        con.commit()
        con.close()
        return out

    monkeypatch.setattr(segment_delete, "pending_deletions", listed_then_finished_by_a_person)
    counts = segment_delete.finish_pending(session)
    assert counts["finished"] == 0 and counts["pending"] == 0
    session.expire_all()
    assert segment_delete.read_intent(session, 7) is None, "no new delete started"
    from src.database.models import Source

    assert session.get(Source, 7).name == "new"


def test_an_intent_whose_shifts_do_not_read_is_left_for_a_person(data, session, shared, monkeypatch):
    """Security read 2 (#2551): only a person's delete starts such an intent over; the pass leaves it pending."""
    _two_segments(shared)
    r856._pending_7(monkeypatch, session)
    monkeypatch.setattr(segment_delete, "_stored_shifts", lambda _rec: None)
    counts = segment_delete.finish_pending(session)
    assert counts["finished"] == 0 and counts["pending"] == 1
    session.expire_all()
    assert segment_delete.read_intent(session, 7) is not None and base._rows(data, 2, 7)[0] == 2


def test_one_source_s_failure_never_stops_the_others_and_logs_no_id(data, session, shared, monkeypatch, caplog):
    """Security read 2 (#2551): any failure on one source counts it as still pending and the loop goes on; the log names
    the error's class only (a driver error's text can carry the source id)."""
    _two_segments(shared)
    r856._pending_7(monkeypatch, session)

    def boom(*_a, **_k):
        raise RuntimeError("UPDATE sources SET x WHERE id = 7")

    monkeypatch.setattr(segment_delete, "delete_source_everywhere", boom)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        counts = segment_delete.finish_pending(session)
    assert counts["pending"] == 1 and counts["finished"] == 0
    (rec,) = [r for r in caplog.records if "could not be finished" in r.getMessage()]
    assert rec.getMessage() == "a pending source delete could not be finished this time (RuntimeError); it stays pending"


def test_deletes_waiting_on_a_person_are_not_repeated_at_info_on_every_pass(data, session, shared, monkeypatch, caplog):
    _two_segments(shared)
    rec = r856._pending_7(monkeypatch, session)
    listed._not_ours(data, rec)
    session.expire_all()
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        segment_delete.finish_pending_before_ingest(session)
    (line,) = [r for r in caplog.records if "before ingest" in r.getMessage()]
    assert line.levelno == logging.DEBUG
