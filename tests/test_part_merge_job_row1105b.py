"""Row 1105 B, when parts are joined (R1069 Q4): by itself, idle only, giving way, asking for room, stoppable, and doing
nothing at all for a library in one file."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import tests.test_segment_merge_row1105b as m
from src.database import corpus_lease, segment_open, segment_write, segments
from src.jobs import part_merge as pm

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(pm, "QUIET_S", 0.0)
    monkeypatch.setattr(pm, "QUIET_BEFORE_SWAP_S", 0.0)
    monkeypatch.setattr(pm, "_WAIT_S", 0.02)
    monkeypatch.setattr(pm, "_LOOK_ROOM_EVERY_S", 0.0)
    monkeypatch.setattr(pm, "_LOOK_EVERY_S", 0.0)
    monkeypatch.setattr(pm, "_taken", corpus_lease.someone_waits)
    monkeypatch.setattr(pm, "_collecting", lambda: False)
    monkeypatch.setattr(pm, "_on_battery", lambda: False)
    monkeypatch.setattr(pm, "MIN_FREE_MB", 0.0)
    pm._skip.clear()
    pm._failed.clear()
    pm._changed.clear()
    pm._settles[0] = 0
    pm._counts.clear()
    pm._waiting[0] = None
    yield
    pm._JOB.cancel()
    pm._JOB.join(20)
    pm._JOB._state = "idle"
    pm._JOB._stop.clear()
    pm._STOP.set()
    m.sm._HALTED.clear()
    segment_open.close_all()
    segment_open._UNANNOUNCED.clear()


def _library(tmp_path, monkeypatch, **kw):
    reopen = segment_open.start_background_open
    con = m._library(tmp_path, monkeypatch, **kw)
    path = tmp_path / "lib" / "open_omniscience.db"
    monkeypatch.setattr(segment_open, "start_background_open",
                        lambda *_a: reopen(lambda: sqlite3.connect(path, check_same_thread=False)))
    segment_open.start_background_open()
    assert segment_open.current_set()._done.wait(30)
    return con


def _numbers(con) -> list[int]:
    return [s.seg_no for s in m._parts(con)]


def test_small_parts_are_joined_until_none_is_left_to_join(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch, parts=4)
    before = m._rows(con, None)
    assert pm.look() is True
    assert pm._JOB.join(60)
    st = pm._JOB.status()
    assert st["state"] == "done", st
    assert st["result"] == {"joined": 3, "articles": st["result"]["articles"], "ended": "none_due"}
    assert _numbers(con) == [1] and m._rows(con, None) == before
    deadline = time.monotonic() + 20
    while m._folder(tmp_path) != ["seg-1.db"] and time.monotonic() < deadline:
        time.sleep(0.05)
    assert m._folder(tmp_path) == ["seg-1.db"], "every old copy is gone while the app runs"
    assert pm.look() is False, "nothing is due any more"


def test_a_library_in_one_file_reads_nothing(monkeypatch):
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "current_set", lambda: None)
    monkeypatch.setattr(pm, "_shared", lambda: pytest.fail("the library was opened"))
    assert pm.look() is False


def test_nothing_starts_while_this_build_does_not_write_parts(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", False)
    assert pm.look() is False and _numbers(con) == [1, 2]


@pytest.mark.parametrize(("name", "value", "says"), [
    ("_on_battery", lambda: True, "plugged in"), ("MIN_FREE_MB", 1e12, "free memory"),
])
def test_it_waits_for_power_and_memory_and_says_why(tmp_path, monkeypatch, name, value, says):
    from src.api.jobs import _part_merge_waiting_rows

    con = _library(tmp_path, monkeypatch)
    with monkeypatch.context() as k:
        k.setattr(pm, name, value)
        assert pm.look() is False
        (row,) = _part_merge_waiting_rows()
        assert row["state"] == "paused" and says in row["detail"] and row["detail_i18n"]
    assert _numbers(con) == [1, 2]
    assert pm.look() is True and pm._JOB.join(60)
    assert _part_merge_waiting_rows() == [] and _numbers(con) == [1]


def test_it_waits_for_disk_space_and_says_how_much(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(m.sm, "_SPARE_BYTES", 1 << 60)
    assert pm.look() is False
    assert "free disk space" in pm.waiting_line() and pm.waiting_line().vars["need"] > 1e9
    assert _numbers(con) == [1, 2]


def test_an_operation_that_waits_for_the_leases_ends_a_running_join(tmp_path, monkeypatch):
    """A restore, an encrypt or a repair waits for the leases: the join gives its lease up at once, and nothing is left of it."""
    con = _library(tmp_path, monkeypatch)
    # A collection pass begins once the join has begun; it then waits in place.
    monkeypatch.setattr(pm, "_collecting", lambda: "part-merge" in corpus_lease.active_leases())
    pm._JOB.start()
    deadline = time.monotonic() + 20
    while "part-merge" not in corpus_lease.active_leases() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "part-merge" in corpus_lease.active_leases()
    time.sleep(0.2)
    assert _numbers(con) == [1, 2], "it waits while a collection pass runs"
    assert corpus_lease.wait_for_quiescence(20) == []
    assert not corpus_lease.someone_waits()
    assert pm._JOB.join(20) and pm._JOB.status()["result"]["ended"] == "gave_way"
    assert m._folder(tmp_path) == ["seg-1.db", "seg-2.db"]


def test_somebody_reading_a_part_holds_the_join_back(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(pm, "QUIET_S", 30.0)
    with segment_open.current_set().borrow(1) as c:
        assert c is not None
    assert segment_open.seconds_since_read() < 5
    pm._JOB.start()
    time.sleep(0.5)
    assert _numbers(con) == [1, 2] and pm._JOB.status()["running"]
    monkeypatch.setattr(pm, "QUIET_S", 0.0)
    pm._JOB.cancel()
    assert pm._JOB.join(20)


def test_a_cancel_is_not_undone_by_the_next_look(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(pm, "_collecting", lambda: True)
    pm._JOB.start()
    pm._JOB.cancel()
    assert pm._JOB.join(20) and pm._JOB.status()["state"] == "cancelled"
    monkeypatch.setattr(pm, "_collecting", lambda: False)
    assert pm.look() is False and _numbers(con) == [1, 2]
    assert m._folder(tmp_path) == ["seg-1.db", "seg-2.db"]


def test_a_pair_that_can_never_be_joined_is_tried_once(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch, parts=3, screened=("nav-soup-v1", "nav-soup-v2", "nav-soup-v2"))
    assert pm.look() is True and pm._JOB.join(60)
    assert _numbers(con) == [1, 2], "parts 2 and 3 are joined; part 1 was screened with other rules"
    assert pm._skip == {(1, 2)}
    assert pm.look() is False


def test_the_import_pause_and_the_restore_know_the_job():
    from src.backup import swap_wait
    from src.jobs.background import get_job

    job = get_job(pm.KIND)
    assert job.is_writer and job.cancellable and job.pauses_for_import
    assert swap_wait.holder_labels("part-merge") == [pm.LABEL]


def test_no_battery_reading_is_a_plugged_in_computer(monkeypatch):
    import psutil

    monkeypatch.undo()
    monkeypatch.setattr(psutil, "sensors_battery", lambda: None, raising=False)
    assert pm._on_battery() is False
    monkeypatch.setattr(psutil, "sensors_battery", lambda: SimpleNamespace(power_plugged=False), raising=False)
    assert pm._on_battery() is True


def test_the_app_starts_it_stops_it_and_an_erase_waits_for_its_renames():
    main = (ROOT / "src/api/main.py").read_text(encoding="utf-8")
    assert "_part_merge.start()" in main and "part_merge.stop()" in main
    panic = (ROOT / "src/safety/panic.py").read_text(encoding="utf-8")
    body = panic[panic.index("def _close_database_now"):panic.index("_HOLDS_TAKEN = 0")]
    assert body.index("stop_jobs_and_close(0.0)") < body.index("halt()")
    assert "merged" in segments.STATES


def test_a_moment_short_of_memory_ends_the_join_and_keeps_its_reason(tmp_path, monkeypatch):
    """With the shipped intervals: the reason seen inside a long statement is not looked at again for five seconds."""
    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(pm, "_LOOK_ROOM_EVERY_S", 5.0)
    real, looks = pm._power_or_memory, []

    def short_once(need):
        import sys

        f = sys._getframe()
        while f is not None and f.f_code.co_name != "tick":
            f = f.f_back
        if f is None or looks:
            return real(need)
        looks.append(1)
        return pm.Framed("Waiting for free memory: 9 GB needed, 1 GB free.", "x")

    monkeypatch.setattr(pm, "_power_or_memory", short_once)
    ask = pm._Pace._ask

    def due_inside(self):
        self._looked_at_room = 0.0 if not looks else self._looked_at_room
        ask(self)

    monkeypatch.setattr(pm._Pace, "_ask", due_inside)
    lists = segment_write._part_lists

    def long_lists(dest):
        lists(dest)
        with contextlib.suppress(sqlite3.OperationalError):  # interrupted: a seal takes it as "no lists"
            dest.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 200000) SELECT max(i) FROM n").fetchall()

    monkeypatch.setattr(segment_write, "_part_lists", long_lists)
    pm._JOB.start()
    assert pm._JOB.join(60) and looks
    assert pm._JOB.status()["result"]["ended"] == "gave_way" and _numbers(con) == [1, 2]
    assert "free memory" in pm.waiting_line()
    assert m._folder(tmp_path) == ["seg-1.db", "seg-2.db"]


def test_a_wait_that_lasts_ends_the_join(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(pm, "_collecting", lambda: True)
    monkeypatch.setattr(pm, "GIVE_UP_S", 0.2)
    pm._JOB.start()
    assert pm._JOB.join(30) and pm._JOB.status()["result"]["ended"] == "gave_way"
    assert corpus_lease.active_leases() == [] and _numbers(con) == [1, 2] and m._folder(tmp_path) == ["seg-1.db", "seg-2.db"]


def test_a_damaged_pair_is_tried_twice_and_the_others_are_joined(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch, parts=4)
    real, tried = m.sm._build, []

    def build(a, b, *rest):
        tried.append((a.seg_no, b.seg_no))
        if a.seg_no == 1:
            raise sqlite3.DatabaseError("database disk image is malformed")
        return real(a, b, *rest)

    monkeypatch.setattr(m.sm, "_build", build)
    for _ in range(3):
        if pm.look():
            assert pm._JOB.join(60) and pm._JOB.status()["state"] == "done"
    assert _numbers(con) == [1, 2]
    assert tried.count((1, 2)) == 2 and pm._skip == {(1, 2)}


def test_a_backup_reading_the_parts_is_not_a_failed_job(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(segment_open, "GATE_HOLDER_WAIT_S", 0.1)
    done = threading.Event()
    taken = threading.Event()

    def freeze():
        with segment_open.frozen_files():
            taken.set()
            done.wait(30)

    t = threading.Thread(target=freeze)
    t.start()
    try:
        assert taken.wait(10)
        pm._JOB.start()
        assert pm._JOB.join(60)
    finally:
        done.set()
        t.join(10)
    assert pm._JOB.status()["state"] == "done" and pm._JOB.status()["result"]["ended"] == "busy"
    assert _numbers(con) == [1, 2] and m._folder(tmp_path) == ["seg-1.db", "seg-2.db"]


def test_an_operation_that_owns_the_machine_is_seen(monkeypatch):
    from src.scheduler import runner

    monkeypatch.undo()
    monkeypatch.setattr(runner, "owns_the_machine", lambda: False)
    assert pm._taken() is False
    monkeypatch.setattr(corpus_lease, "someone_waits", lambda: True)
    assert pm._taken() is True
    monkeypatch.setattr(corpus_lease, "someone_waits", lambda: False)
    monkeypatch.setattr(runner, "owns_the_machine", lambda: True)
    assert pm._taken() is True
    monkeypatch.setattr(runner, "owns_the_machine", lambda: 1 / 0)
    assert pm._taken() is True, "unknown is not this job's turn"
    monkeypatch.setattr(runner, "get_scheduler", lambda: SimpleNamespace(_state_lock=threading.Lock(), _active=True))
    assert pm._collecting() is True


def test_a_shutdown_during_the_look_is_not_followed_by_a_start(tmp_path, monkeypatch):
    from src.jobs import background

    con = _library(tmp_path, monkeypatch)
    real = pm._due

    def due(*a):
        background.stop_all_jobs(0.0)
        return real(*a)

    monkeypatch.setattr(pm, "_due", due)
    assert pm.look() is False and not pm._JOB.status()["running"] and _numbers(con) == [1, 2]


def test_nothing_is_due_while_a_delete_or_an_unfinished_join_holds_every_join_back(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    con.execute("INSERT INTO derived_meta (key, value, updated_at) VALUES ('segment_delete.source.7', '{}', '2026-12-24')")
    assert pm._due() is None and pm.look() is False


def test_a_timer_that_is_still_ending_does_not_keep_a_new_one_away(monkeypatch):
    monkeypatch.setenv("OO_PART_MERGE_AUTOSTART", "1")
    monkeypatch.setattr(pm, "START_DELAY_S", 0.0)
    inside, go = threading.Event(), threading.Event()
    monkeypatch.setattr(pm, "look", lambda: (inside.set(), go.wait(10)))
    try:
        assert pm.start() is True and inside.wait(10)
        first = pm._THREAD
        assert pm.start() is False, "one timer"
        pm.stop()
        assert first.is_alive() and pm.start() is True and pm._THREAD is not first
    finally:
        go.set()
        pm.stop()
        pm._THREAD.join(10)
        first.join(10)


def test_a_long_read_is_never_interrupted_by_a_swap(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(pm, "QUIET_S", 0.05)
    monkeypatch.setattr(pm, "QUIET_BEFORE_SWAP_S", 0.05)
    with segment_open.current_set().borrow(2) as c:
        time.sleep(0.2)  # longer than the quiet asked for
        assert segment_open.seconds_since_read() == 0.0
        pm._JOB.start()
        time.sleep(1.0)
        assert _numbers(con) == [1, 2] and c.execute("SELECT count(*) FROM articles").fetchone()[0] == m._PER_PART
    assert pm._JOB.join(60)
    time.sleep(0.2)  # the quiet asked for, counted from the end of that read
    pm.look()
    pm._JOB.join(60)
    assert _numbers(con) == [1]


def test_a_part_that_cannot_be_counted_does_not_stop_the_others(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch, parts=3)
    cur, real, asked = segment_open.current_set(), segment_open.SegmentSet.borrow, []

    @contextlib.contextmanager
    def borrow(self, seg_no, **k):
        with real(self, seg_no, **k) as c:
            if seg_no == 1 and k.get("background"):
                asked.append(1)
                yield SimpleNamespace(execute=lambda *_a: (_ for _ in ()).throw(sqlite3.DatabaseError("malformed")))
            else:
                yield c

    monkeypatch.setattr(segment_open.SegmentSet, "borrow", borrow)
    monkeypatch.setattr(segment_open.SegmentSet, "still_lent", lambda *_a: True)
    assert cur is not None and pm.look() is True and pm._JOB.join(60)
    assert pm._JOB.status()["state"] == "done" and _numbers(con) == [1, 2]


def test_a_cancel_after_a_join_is_seen_while_the_old_copies_are_waited_for(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch, parts=3)
    monkeypatch.setattr(segment_open, "sweep_retired_copies", lambda _s: 0)
    assert pm.look() is True
    deadline = time.monotonic() + 30
    while _numbers(con) == [1, 2, 3] and time.monotonic() < deadline:
        time.sleep(0.02)
    pm._JOB.cancel()
    assert pm._JOB.join(10) and len(_numbers(con)) == 2


def test_an_interrupted_join_the_start_could_not_settle_is_settled_by_the_next_look(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    before = m._rows(con, None)
    segment_open.close_all()
    with m._crash_before(monkeypatch, 4), pytest.raises(m._Crash):
        m._merge(con)
    with monkeypatch.context() as k:
        k.setattr(m.sm, "settle", lambda *_a, **_k: "left")
        segment_open.start_background_open()
        assert segment_open.current_set()._done.wait(30) and segment_open.current_set().status()["unavailable"]
    path = tmp_path / "lib" / "open_omniscience.db"
    reopened = segment_open.start_background_open
    monkeypatch.setattr(segment_open, "start_in_background", lambda: reopened())
    pm.look()
    pm._JOB.join(60)
    assert m.sm.read_intent(sqlite3.connect(path)) is None
    assert segment_open.current_set()._done.wait(30) and segment_open.current_set().status()["unavailable"] == []
    assert m._rows(con, None) == before


def test_a_rebuild_is_not_refused_because_of_a_join(monkeypatch):
    from src.database import rebuild
    from src.jobs import background

    monkeypatch.setattr(background, "all_job_statuses", lambda: [{"kind": "part-merge", "state": "running", "label": pm.LABEL}])
    assert pm.LABEL not in rebuild._others_running()


def test_a_search_that_begins_while_the_swap_waits_for_the_gate_is_not_interrupted(tmp_path, monkeypatch):
    from src.database import segment_merge
    from src.database.writer import write_lock

    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(pm, "QUIET_BEFORE_SWAP_S", 0.05)
    at_the_gate, real = threading.Event(), segment_merge._swap

    def swap(*a):
        at_the_gate.set()
        return real(*a)

    monkeypatch.setattr(segment_merge, "_swap", swap)
    with write_lock():
        pm._JOB.start()
        assert at_the_gate.wait(30)
        time.sleep(0.2)
        lent = segment_open.current_set().borrow(2)
        part = lent.__enter__()
    try:
        time.sleep(0.5)
        assert part.execute("SELECT count(*) FROM articles").fetchone()[0] == m._PER_PART and _numbers(con) == [1, 2]
    finally:
        lent.__exit__(None, None, None)
    assert pm._JOB.join(60) and _numbers(con) == [1], "the file that was built is kept and put in place"


def test_a_search_between_two_joins_does_not_end_the_run(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch, parts=3)
    monkeypatch.setattr(pm, "QUIET_S", 0.05)
    real, began = pm._wait_until_open, []

    def then_a_search(*a, **k):
        got = real(*a, **k)
        if not began:
            began.append(1)
            lent = segment_open.current_set().borrow(1)
            lent.__enter__()
            threading.Timer(0.5, lambda: lent.__exit__(None, None, None)).start()
        return got

    monkeypatch.setattr(pm, "_wait_until_open", then_a_search)
    pm._JOB.start()
    assert pm._JOB.join(60) and _numbers(con) == [1]


def test_a_join_that_can_never_be_settled_is_tried_three_times(monkeypatch):
    opened = []
    monkeypatch.setattr(pm, "_shared", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(m.sm, "read_intent", lambda _c: {"v": 1})
    monkeypatch.setattr(segment_open, "start_in_background", lambda: opened.append(1))
    for _ in range(5):
        pm._settle_again()
    assert len(opened) == pm._SETTLES == 3


def test_a_locked_library_is_not_the_pairs_own_trouble(tmp_path, monkeypatch):
    from src.database import segment_merge

    _library(tmp_path, monkeypatch)

    def locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(segment_merge, "merge_pair", locked)
    for _ in range(3):
        pm._JOB.start()
        assert pm._JOB.join(30)
    assert not pm._failed and not pm._skip and pm._JOB.status()["state"] == "done"


def test_nothing_is_said_to_wait_when_no_pair_is_known_to_be_due(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    real = pm._wait_until_open

    def then_unplugged(*a, **k):
        got = real(*a, **k)
        monkeypatch.setattr(pm, "_on_battery", lambda: True)
        return got

    monkeypatch.setattr(pm, "_wait_until_open", then_unplugged)
    pm._JOB.start()
    assert pm._JOB.join(60) and _numbers(con) == [1] and pm.waiting_line() is None


def test_a_pair_that_changes_every_time_is_not_copied_for_ever(tmp_path, monkeypatch):
    from src.database import segment_merge

    con = _library(tmp_path, monkeypatch)
    tried = []

    def changed(*_a, **_k):
        tried.append(1)
        raise segment_merge.MergeRefused("changed")

    monkeypatch.setattr(segment_merge, "merge_pair", changed)
    for _ in range(pm._CHANGES + 3):
        pm.look()
        pm._JOB.join(30)
    assert len(tried) == pm._CHANGES and _numbers(con) == [1, 2]
