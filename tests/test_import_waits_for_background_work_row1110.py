"""Row 1110: an import pauses the background work the APP started and WAITS for the work the operator started, instead of failing.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The user (2026-12-18): "On some imports, the app fails arguing that another thing is running at the same time. I'd like all other
background stuff to automatically be paused to let imports run as fast as possible." Pinned here, each exit tested:

* a job the app starts by itself (``resume_after_import``) is asked to stop at its next safe point, ends ``paused`` (never
  ``cancelled``), its starts are held while the import runs, and its own start-if-needed is called when the import ends, whichever way
  it ends; never after a shutdown or a wipe began, never over the operator's Cancel; a run the OPERATOR started is never paused;
* the committing restore's writer check still refuses, as R659 did, when a job did not stop and nothing may wait (a restore asked for
  directly), and starts the paused jobs again when it refuses;
* inside an import run the check WAITS instead, says what it waits for, goes on when it ends, and a Stop, a shutdown or a wipe ends the
  wait at once;
* a pause whose import is gone (no claim, no window) never holds a job for the life of the process;
* the pause lives in process memory only: a restart forgets it, and the boot starts these jobs as it always did.
"""

from __future__ import annotations

import threading
import time

import pytest

from src.backup import writer_wait
from src.jobs import background as bg


@pytest.fixture
def registry(monkeypatch):
    """The real registry emptied for the test, the import pause closed before and after, and 'an import holds' answered True unless a
    test says otherwise."""
    from src.backup import merge

    with bg._REG_LOCK:
        saved = dict(bg._REGISTRY)
        bg._REGISTRY.clear()
    with bg._IMPORT_PAUSE_LOCK:
        bg._IMPORT_PAUSE["open"] = False
        bg._IMPORT_PAUSE["owner"] = None
        bg._IMPORT_PAUSE["released"] = False
        bg._IMPORT_PAUSE["kinds"].clear()
    with merge._STOPPED_LOCK:
        merge._STOPPED_FOR_RESTORE.clear()
    monkeypatch.setattr(bg, "_an_import_holds", lambda: True)
    writer_wait.clear()
    yield
    writer_wait.clear()
    with bg._IMPORT_PAUSE_LOCK:
        bg._IMPORT_PAUSE["open"] = False
        bg._IMPORT_PAUSE["owner"] = None
        bg._IMPORT_PAUSE["released"] = False
        bg._IMPORT_PAUSE["kinds"].clear()
    with merge._STOPPED_LOCK:
        merge._STOPPED_FOR_RESTORE.clear()
    with bg._REG_LOCK:
        bg._REGISTRY.clear()
        bg._REGISTRY.update(saved)
        bg._STOPS_SEEN_AT_YIELD.clear()


class _AppJob:
    """A registered app-started job: its worker loops in safe steps until asked to stop or released; ``resumed`` counts the calls of its
    start-if-needed."""

    def __init__(self, kind: str = "app-build", label: str = "Building something", *, cancellable: bool = True) -> None:
        self.release = threading.Event()
        self.started = threading.Event()
        self.steps = 0
        self.resumed = 0

        def worker(ctx):
            self.started.set()
            while not ctx.stopping and not self.release.is_set():
                self.steps += 1
                time.sleep(0.01)
            return {"steps": self.steps}

        def resume():
            self.resumed += 1

        self.job = bg.register_job(
            bg.BackgroundJob(kind, label, worker, is_writer=True, cancellable=cancellable, resume_after_import=resume)
        )

    def start(self, **kw):
        out = self.job.start(**kw)
        assert self.started.wait(5)
        return out


def _operator_job(kind: str = "user-job", label: str = "Your own job"):
    release = threading.Event()
    started = threading.Event()

    def worker(ctx):
        started.set()
        while not release.wait(0.01):
            if ctx.stopping:
                return

    job = bg.register_job(bg.BackgroundJob(kind, label, worker, is_writer=True, cancellable=True))
    job.start()
    assert started.wait(5)
    return job, release


# ---- the pause itself ------------------------------------------------------------------------------------------------------------ #


def test_an_app_job_stops_at_its_safe_point_and_reads_paused_not_cancelled(registry):
    app = _AppJob()
    app.start()
    asked = bg.pause_jobs_for_import(5)
    assert asked == ["app-build"]
    assert app.job.join(5)
    st = app.job.status()
    assert st["state"] == "paused", "a pause for an import is not the operator's cancel"
    assert st["detail"] == bg.PAUSED_FOR_IMPORT and st["detail_i18n"] == bg.PAUSED_FOR_IMPORT
    assert bg.import_pause_open()


def test_a_start_while_the_import_runs_is_held_then_made_when_it_ends(registry):
    app = _AppJob()
    bg.pause_jobs_for_import(1)
    with pytest.raises(RuntimeError):  # the boot's or the idle maintenance's start: held, never run under the import
        app.job.start()
    assert not app.job._alive()
    assert bg.resume_jobs_after_import() == ["app-build"]
    assert app.resumed == 1
    assert not bg.import_pause_open()
    assert bg.resume_jobs_after_import() == [], "idempotent: a second end starts nothing twice"
    assert app.resumed == 1


def test_every_paused_job_is_started_again_when_the_import_ends(registry):
    a, b = _AppJob("a", "A"), _AppJob("b", "B")
    a.start()
    b.start()
    bg.pause_jobs_for_import(5)
    assert a.job.join(5) and b.job.join(5)
    assert bg.resume_jobs_after_import() == ["a", "b"]
    assert (a.resumed, b.resumed) == (1, 1)


def test_a_shutdown_or_wipe_since_the_pause_starts_nothing_again(registry, monkeypatch):
    app = _AppJob()
    app.start()
    bg.pause_jobs_for_import(5)
    assert app.job.join(5)
    monkeypatch.setattr(bg, "_STOP_ALL_SEQ", bg._STOP_ALL_SEQ + 1)  # stop_all_jobs ran: the lifespan's stop, the panic wipe, the erase
    assert bg.resume_jobs_after_import() == []
    assert app.resumed == 0
    assert not bg.import_pause_open(), "the pause is closed all the same"


def test_the_operators_cancel_since_is_never_overridden(registry):
    app = _AppJob()
    app.start()
    bg.pause_jobs_for_import(5)
    assert app.job.join(5)
    app.job.cancel()
    assert bg.resume_jobs_after_import() == []
    assert app.resumed == 0


def test_a_run_the_operator_started_is_never_paused_and_is_named(registry):
    app = _AppJob()
    app.job.start_for_operator()
    assert app.started.wait(5)
    try:
        assert bg.pause_jobs_for_import(0.2) == [], "the operator's run is not asked"
        assert app.job._alive()
        assert bg.running_writer_jobs(include_stoppable=False) == [("app-build", "Building something")], "an import waits for it"
    finally:
        app.release.set()
        app.job.join(5)


def test_an_app_run_is_left_out_of_what_a_restore_must_refuse_for(registry):
    app = _AppJob()
    app.start()
    try:
        assert bg.running_writer_jobs(include_stoppable=False) == []
        assert bg.running_writer_jobs() == [("app-build", "Building something")], "named if it is still running after the wait"
    finally:
        app.release.set()
        app.job.join(5)


def test_a_job_that_does_not_reach_its_safe_point_in_time_has_its_ask_withdrawn(registry):
    gate = threading.Event()
    entered = threading.Event()

    def worker(ctx):
        entered.set()
        gate.wait(10)  # a long unit of work: it reads ctx.stopping only after it
        return None

    job = bg.register_job(bg.BackgroundJob("slow", "Slow build", worker, is_writer=True, cancellable=True,
                                           resume_after_import=lambda: None))
    job.start()
    assert entered.wait(5)
    bg.pause_jobs_for_import(0.05)
    assert job._alive()
    assert not job._yield.is_set(), "withdrawn: it never stops later for an import that may have gone"
    gate.set()
    job.join(5)
    assert job.status()["state"] == "done"


def test_a_non_cancellable_app_job_is_still_paused_between_its_steps(registry):
    app = _AppJob("heal-like", "Rebuilding", cancellable=False)
    app.start()
    bg.pause_jobs_for_import(5)
    assert app.job.join(5)
    assert app.job.status()["state"] == "paused"
    assert app.job.status()["cancellable"] is False, "no Cancel is offered to the operator for it"


def test_a_job_that_stood_aside_on_its_own_is_started_again_too(registry):
    app = _AppJob()
    bg.note_stood_aside_for_import("app-build")  # no pause open: nothing recorded
    assert bg.resume_jobs_after_import() == []
    bg.pause_jobs_for_import(0)
    bg.note_stood_aside_for_import("app-build")
    assert bg.resume_jobs_after_import() == ["app-build"]
    assert app.resumed == 1


def test_a_resume_that_raises_never_escapes_and_does_not_stop_the_others(registry):
    def boom():
        raise RuntimeError("cannot")

    bg.register_job(bg.BackgroundJob("a", "A", lambda ctx: None, is_writer=True, cancellable=True, resume_after_import=boom))
    b = _AppJob("b", "B")
    bg.pause_jobs_for_import(0)
    bg.note_stood_aside_for_import("a")
    bg.note_stood_aside_for_import("b")
    assert bg.resume_jobs_after_import() == ["b"]
    assert b.resumed == 1


# ---- the safety net: a pause whose import is gone --------------------------------------------------------------------------- #


def test_a_stale_pause_never_holds_a_job_for_the_life_of_the_process(registry, monkeypatch):
    other = _AppJob("other", "Other")
    app = _AppJob()
    bg.pause_jobs_for_import(0)
    bg.note_stood_aside_for_import("other")
    monkeypatch.setattr(bg, "_an_import_holds", lambda: False)  # no restore claim, no window: the import is gone
    app.start()  # starts: the stale pause is closed
    assert app.job._alive()
    assert not bg.import_pause_open()
    deadline = time.monotonic() + 5
    while other.resumed == 0 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert other.resumed == 1, "what the stale pause held is started again"
    app.release.set()
    app.job.join(5)


def test_the_pause_is_process_memory_only(registry, tmp_path, monkeypatch):
    """A restart forgets it: nothing is written to disk by the pause (the boot starts these jobs as always)."""
    monkeypatch.chdir(tmp_path)
    bg.pause_jobs_for_import(0)
    bg.resume_jobs_after_import()
    assert list(tmp_path.iterdir()) == []


# ---- the restore's writer check ------------------------------------------------------------------------------------------------- #


def test_a_restore_asked_directly_pauses_app_jobs_and_goes_on(registry):
    from src.backup import merge

    app = _AppJob()
    app.start()
    merge.refuse_while_writer_jobs_run()  # no refusal: the app's job stepped aside
    assert app.job.status()["state"] == "paused"
    merge.start_jobs_stopped_for_restore()  # the restore's end, outside any window
    assert app.resumed == 1


def test_a_restore_asked_directly_still_refuses_for_the_operators_job_before_pausing_anything(registry):
    from src.backup import merge

    app = _AppJob()
    app.start()
    job, release = _operator_job()
    try:
        with pytest.raises(merge.WriterJobsRefused, match="Your own job"):
            merge.refuse_while_writer_jobs_run()
        assert app.resumed == 0, "the refusal came before anything was asked: nothing was paused"
        assert job._alive(), "nothing the operator started is cancelled"
    finally:
        release.set()
        job.join(5)
        app.release.set()
        app.job.join(5)


def test_inside_an_import_run_the_check_waits_for_the_operators_job_then_goes_on(registry, monkeypatch):
    from src.backup import merge

    monkeypatch.setattr(writer_wait, "POLL_S", 0.05)
    monkeypatch.setattr(writer_wait, "STOP_STEP_S", 0.01)
    job, release = _operator_job()
    seen: list[dict | None] = []

    def watch():
        deadline = time.monotonic() + 10  # polled, never a fixed sleep: a cold CI runner can take a while to the first beat
        while writer_wait.wait_state() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        seen.append(writer_wait.wait_state())
        release.set()

    t = threading.Thread(target=watch)
    with writer_wait.waiting_allowed(lambda: False):
        t.start()
        merge.refuse_while_writer_jobs_run()  # returns once the operator's job ended
    t.join(5)
    assert seen and seen[0] is not None and seen[0]["labels"] == ["Your own job"], "the dialog says what it waits for"
    assert writer_wait.wait_state() is None
    assert job.status()["state"] == "done", "it ran to its own end: never paused, never cancelled"


def test_a_stop_ends_the_wait_with_the_stopped_words(registry, monkeypatch):
    from src.backup import merge

    monkeypatch.setattr(writer_wait, "POLL_S", 0.05)
    monkeypatch.setattr(writer_wait, "STOP_STEP_S", 0.01)
    job, release = _operator_job()
    stop = threading.Event()
    threading.Timer(0.1, stop.set).start()
    try:
        with writer_wait.waiting_allowed(stop.is_set), pytest.raises(merge.WriterJobsRefused) as raised:
            merge.refuse_while_writer_jobs_run()
        assert str(raised.value) == writer_wait.STOPPED_WHILE_WAITING
        assert job._alive(), "the operator's job is untouched"
    finally:
        release.set()
        job.join(5)


def test_a_wipe_ends_a_waiting_import_at_once(registry, monkeypatch):
    """The panic wipe and the erase call ``stop_all_jobs``: a run's wait ends on it, within one stop step, and is never what delays it."""
    from src.backup import merge
    from src.backup.import_queue import ImportQueueManager

    monkeypatch.setattr(writer_wait, "POLL_S", 5.0)  # a long poll: the stop step must still answer fast
    job, release = _operator_job()
    mgr = ImportQueueManager.__new__(ImportQueueManager)
    mgr._stop = threading.Event()
    ender = mgr._wait_ender()
    ended_at: list[float] = []

    def wipe():
        time.sleep(0.2)
        ended_at.append(time.monotonic())
        bg.stop_all_jobs(0.0)  # what panic.stop_jobs_and_close(0) does first; it does not wait for the import

    t = threading.Thread(target=wipe)
    t.start()
    try:
        with writer_wait.waiting_allowed(ender), pytest.raises(merge.WriterJobsRefused):
            merge.refuse_while_writer_jobs_run()
        waited_after = time.monotonic() - ended_at[0]
        assert waited_after < 1.0, f"the wait outlived the wipe by {waited_after:.2f} s"
    finally:
        t.join(5)
        release.set()
        job.join(5)


def test_inside_a_run_an_app_job_that_misses_its_safe_point_is_waited_for_not_failed(registry, monkeypatch):
    from src.backup import merge

    monkeypatch.setattr(merge, "_STOP_FOR_RESTORE_S", 0.05)
    monkeypatch.setattr(writer_wait, "POLL_S", 0.05)
    monkeypatch.setattr(writer_wait, "STOP_STEP_S", 0.01)
    gate = threading.Event()
    entered = threading.Event()

    def worker(ctx):
        entered.set()
        gate.wait(10)
        return None

    job = bg.register_job(bg.BackgroundJob("slow", "Slow build", worker, is_writer=True, cancellable=True,
                                           resume_after_import=lambda: None))
    job.start()
    assert entered.wait(5)
    threading.Timer(0.3, gate.set).start()
    with writer_wait.waiting_allowed(lambda: False):
        merge.refuse_while_writer_jobs_run()
    assert not job._alive()


# ---- the import queue: every exit resumes --------------------------------------------------------------------------------------- #


@pytest.mark.parametrize("how", ["done", "raises"])
def test_the_run_resumes_the_paused_jobs_whichever_way_it_ends(registry, how):
    from src.backup.import_queue import jobs_paused_for_import

    app = _AppJob()
    app.start()

    def run():
        with jobs_paused_for_import():
            assert app.job.status()["state"] == "paused", "paused for the whole run, from its start"
            assert bg.import_pause_open()
            if how == "raises":
                raise RuntimeError("an item blew up")

    if how == "raises":
        with pytest.raises(RuntimeError):
            run()
    else:
        run()
    assert app.resumed == 1
    assert not bg.import_pause_open()


def test_the_run_holds_the_pause_around_its_whole_body_and_lets_waits_end_on_a_stop():
    """Source pin: ``_run`` enters the pause and the wait policy around ``_run_with_keys``, so every exit of the run (the drain's
    hand-off included) comes before the jobs start again."""
    import inspect

    from src.backup.import_queue import ImportQueueManager

    src = inspect.getsource(ImportQueueManager._run)
    assert "writer_wait.waiting_allowed(self._wait_ender())" in src
    assert "jobs_paused_for_import()" in src
    assert src.index("jobs_paused_for_import()") < src.index("self._run_with_keys()")


def test_the_run_waits_before_an_item_that_restores_and_never_for_one_that_does_not(registry, monkeypatch, tmp_path):
    from src.backup import merge
    from src.backup.import_queue import ImportQueueManager

    monkeypatch.setattr(writer_wait, "POLL_S", 0.05)
    monkeypatch.setattr(writer_wait, "STOP_STEP_S", 0.01)
    mgr = ImportQueueManager(state_path=tmp_path / "q.json")
    calls = iter(["a background job is writing to your corpus (x)", None])
    monkeypatch.setattr(merge, "writer_jobs_refusal", lambda: next(calls))
    monkeypatch.setattr(merge, "_blocking_labels", lambda: ["Your own job"])
    mgr._wait_for_writers({"kind": "corpus"})  # waited once, then went on
    monkeypatch.setattr(merge, "writer_jobs_refusal", lambda: pytest.fail("asked for an item that does not restore"))
    mgr._wait_for_writers({"kind": "blobs"})
    mgr._wait_for_writers({"kind": "newsletters"})


def test_the_queue_status_carries_the_wait(registry, tmp_path):
    from src.backup.import_queue import ImportQueueManager

    mgr = ImportQueueManager(state_path=tmp_path / "q.json")
    mgr._state = "running"
    writer_wait.beat(["Your own job"])
    st = mgr.status()
    assert st["writer_wait"]["labels"] == ["Your own job"] and st["writer_wait"]["elapsed_s"] >= 0
    writer_wait.clear()
    assert mgr.status()["writer_wait"] is None


# ---- the keyword-index heal: between two indexes, never during one --------------------------------------------------------------- #


def test_the_heal_stops_between_two_indexes(monkeypatch):
    from src.analytics import bulk_build as BB

    built: list[str] = []

    class _Conn:
        def exec_driver_sql(self, *_a):
            return None

        def execute(self, ddl):
            built.append(ddl)

    class _Session:
        def connection(self):
            return _Conn()

        def commit(self):
            pass

    monkeypatch.setattr(BB, "_index_by_name", lambda n: n)
    monkeypatch.setattr(BB, "CreateIndex", lambda ix: ix)
    monkeypatch.setattr(BB, "_existing_indexes", lambda conn: set(built))
    asks = iter([False, True])
    created = BB._rebuild_missing(_Session(), ["ix_a", "ix_b", "ix_c"], should_stop=lambda: next(asks))
    assert created == ["ix_a"] and built == ["ix_a"], "the first built whole, the rest left to the marker"


def test_the_app_started_jobs_are_the_ones_that_pause():
    """The five jobs the app starts by itself and that resume from a durable mark (or a ride-along check); the operator's own runs of
    two of them start through ``start_for_operator``, so they are waited for, never paused."""
    import src.analytics.bulk_build as BB
    import src.analytics.day_counts as DC
    import src.api.ai as AI
    import src.api.search_instant as SI
    import src.jobs.insights_backlog as IB

    for job in (BB.HEAL_JOB, DC.DAY_COUNTS_JOB, SI._BUILD_JOB, IB._JOB, AI._LANGDETECT_JOB):
        assert job.resume_after_import is not None, job.kind
    assert "start_for_operator" in SI.instant_build.__code__.co_names
    assert "start_for_operator" in AI.ai_detect_language_start.__code__.co_names


# --- a job that parks while an exclusive window holds the machine (the summary queue) ---------------------------------------------


def _parking_job(monkeypatch, held: dict):
    """A registered writer whose worker parks, through ``ctx.parked_while_held``, while ``held['on']`` says a window holds the machine."""

    class _Sched:
        def holds_exclusive(self):
            return held["on"]

    import src.scheduler.runner as runner

    monkeypatch.setattr(runner, "get_scheduler", lambda: _Sched())
    parked = threading.Event()
    left = threading.Event()

    def worker(ctx):
        sched = runner.get_scheduler()
        while not ctx.stopping and sched.holds_exclusive():
            with ctx.parked_while_held():
                parked.set()
                while not ctx.stopping and sched.holds_exclusive():
                    time.sleep(0.01)
        left.set()
        while not ctx.stopping:
            time.sleep(0.01)

    job = bg.register_job(bg.BackgroundJob("parking-queue", "Summary & translation queue", worker, is_writer=True, cancellable=True))
    return job, parked, left


def test_a_job_parked_for_the_window_is_named_and_refused_never_waited_for(registry, monkeypatch):
    """The summary queue parks while the import's window holds the machine: waiting for it could never end, so the run refuses for it
    by name, as R659 did, and the queue goes on when the window closes."""
    from src.backup import merge

    held = {"on": True}
    job, parked, left = _parking_job(monkeypatch, held)
    job.start_for_operator()
    try:
        assert parked.wait(10)
        assert bg.running_writer_jobs() == [("parking-queue", "Summary & translation queue")], "still named everywhere"
        assert bg.parked_writer_labels() == ["Summary & translation queue"]
        with writer_wait.waiting_allowed(lambda: False):
            t0 = time.monotonic()
            with pytest.raises(merge.WriterJobsRefused, match="Summary & translation queue") as refused:
                merge.refuse_while_writer_jobs_run()
            assert time.monotonic() - t0 < 5 and not isinstance(refused.value, merge.WaitStopped)
        held["on"] = False
        assert left.wait(10)
        assert bg.parked_writer_labels() == [], "going on: no longer parked"
    finally:
        job.cancel()
        job._thread.join(10)


def test_the_queue_wait_refuses_for_a_parked_job(registry, monkeypatch, tmp_path):
    from src.backup import merge
    from src.backup.import_queue import ImportQueueManager

    held = {"on": True}
    job, parked, _left = _parking_job(monkeypatch, held)
    job.start_for_operator()
    try:
        assert parked.wait(10)
        mgr = ImportQueueManager(state_path=tmp_path / "q.json")
        with writer_wait.waiting_allowed(lambda: False), pytest.raises(merge.WriterJobsRefused, match="Summary"):
            mgr._wait_for_writers({"kind": "corpus"})
    finally:
        job.cancel()
        job._thread.join(10)


def test_the_summary_queue_parks_through_the_mark():
    import inspect

    from src.jobs import llm_bulk_queue

    src = inspect.getsource(llm_bulk_queue)
    assert "with ctx.parked_while_held():" in src
    assert "while not _halt() and sched.holds_exclusive():" in src  # the hold read again after the mark clears


# --- the reads' findings on 099f93e (row 1110 round 2) -----------------------------------------------------------------------------


def test_only_the_run_that_owns_the_pause_closes_it(registry):
    """A run that starts while the previous one still leaves its window takes the pause over; the old run's end closes nothing of it,
    and a restore asked for directly never closes a run's pause."""
    app = _AppJob()
    app.start()
    old_run, new_run = threading.Thread(target=lambda: None), threading.Thread(target=lambda: None)
    bg.pause_jobs_for_import(5, owner=old_run)
    bg.pause_jobs_for_import(5, owner=new_run)
    assert bg.resume_jobs_after_import(old_run) == [] and bg.import_pause_open(), "the old run's end leaves the new run's pause"
    assert bg.resume_jobs_after_import() == [] and bg.import_pause_open(), "a direct restore's end leaves a run's pause"
    assert bg.resume_jobs_after_import(new_run) == ["app-build"] and not bg.import_pause_open()


def test_the_old_runs_end_leaves_the_new_runs_wait_setting():
    first, second = (lambda: False), (lambda: False)
    with writer_wait.waiting_allowed(first):
        pass
    cm = writer_wait.waiting_allowed(first)
    cm.__enter__()
    with writer_wait.waiting_allowed(second):
        cm.__exit__(None, None, None)  # the old run leaves after the new one began
        assert writer_wait.wait_policy() is second
    assert writer_wait.wait_policy() is None


def test_a_held_start_is_made_even_after_an_old_cancel(registry):
    app = _AppJob()
    app.start()
    app.job.cancel()
    app.job.join(5)
    assert app.job._stop.is_set(), "the old Cancel is still on the job"
    bg.pause_jobs_for_import(1)
    with pytest.raises(bg.StartHeldForRestore):
        app.job.start()
    assert bg.resume_jobs_after_import() == ["app-build"], "only a Cancel pressed while the import ran drops it"


def test_a_cancel_while_the_import_runs_still_drops_the_start(registry):
    app = _AppJob()
    app.start()
    bg.pause_jobs_for_import(5)
    app.job.cancel()
    assert bg.resume_jobs_after_import() == []


def test_a_waiting_runs_join_ends_on_its_stop_and_its_ask_stands(registry):
    release = threading.Event()

    def worker(ctx):  # never reaches a safe point until released
        release.wait(10)

    job = bg.register_job(bg.BackgroundJob("slow-app", "Slow", worker, is_writer=True, cancellable=True, resume_after_import=lambda: None))
    job.start()
    try:
        stop = threading.Event()
        threading.Timer(0.2, stop.set).start()
        t0 = time.monotonic()
        bg.pause_jobs_for_import(30, should_stop=stop.is_set)
        assert time.monotonic() - t0 < 5, "the Stop ends the join, never the 30 s patience"
        assert job._yield.is_set(), "the ask stands while the run waits: the job stops at its next safe point"
    finally:
        release.set()
        job.join(5)


def test_a_carried_group_copy_never_waits_it_refuses(registry, monkeypatch, tmp_path):
    from src.backup import merge
    from src.backup.import_queue import ImportQueueManager, _CheckpointGroup

    job, release = _operator_job()
    try:
        with writer_wait.waiting_allowed(lambda: False):
            with pytest.raises(merge.WriterJobsRefused, match="Your own job") as refused:
                merge.refuse_while_writer_jobs_run(may_wait=False)
            assert not isinstance(refused.value, merge.WaitStopped), "a refusal, as R659 made it, never a stopped wait"
        mgr = ImportQueueManager(state_path=tmp_path / "q.json")
        group = _CheckpointGroup(dir=tmp_path / "g")
        group.dir.mkdir()
        group.working.write_bytes(b"")
        mgr._group = group
        monkeypatch.setattr(merge, "writer_jobs_refusal", lambda: pytest.fail("a group in flight never waits"))
        mgr._wait_for_writers({"kind": "corpus"})  # returns at once: the restore's own check refuses
    finally:
        release.set()
        job.join(5)


def test_the_restore_never_waits_once_the_backup_is_unpacked():
    """Waits happen before anything is unpacked: ``run_restore`` (the backup is staged) never waits, and the volume restore does not
    wait for an item staged ahead or merging into a checkpoint group's carried copy."""
    import inspect

    from src.backup import merge, volume_job

    src = inspect.getsource(merge.run_restore)
    assert src.count("refuse_while_writer_jobs_run(may_wait=False)") == 2
    assert src.count("refuse_while_writer_jobs_run(") == 2
    vj = inspect.getsource(volume_job)
    assert "may_wait=prestaged is None and not (working_copy is not None and Path(working_copy).exists())" in vj


def test_a_failure_after_a_wipe_ends_the_run(monkeypatch, tmp_path):
    from src.backup.import_queue import ImportQueueManager
    from src.jobs import background

    mgr = ImportQueueManager(state_path=tmp_path / "q.json")
    mgr._wait_ender()
    assert not mgr._stopped_all_since_run()
    now = background.stop_all_count()
    monkeypatch.setattr(background, "stop_all_count", lambda: now + 1)
    assert mgr._stopped_all_since_run()
    import inspect

    assert "issubclass(type(exc), _wait_stopped_class()) or self._stopped_all_since_run()" in inspect.getsource(ImportQueueManager._drive)


def test_a_direct_restore_inside_someone_elses_window_still_closes_its_own_pause(registry, monkeypatch):
    from src.backup import merge
    from src.scheduler import runner

    app = _AppJob()
    app.start()
    bg.pause_jobs_for_import(5)
    monkeypatch.setattr(runner, "exclusive_window_open", lambda: True)  # a diagnostics bundle's window, say
    merge.start_jobs_stopped_for_restore()
    assert not bg.import_pause_open() and app.resumed == 1


def test_a_restore_after_the_run_gave_back_its_claim_takes_the_pause_over_and_refuses(registry):
    """The run's end gives back its claim, then still closes its window: a restore that comes in that gap refuses rather than waits, and
    the old run's end restarts nothing under it."""
    from src.backup import merge

    app = _AppJob()
    app.start()
    run = threading.Thread(target=lambda: None)

    def ender() -> bool:
        return False

    with writer_wait.waiting_allowed(ender):
        bg.pause_jobs_for_import(5, owner=run)
        writer_wait.give_back(ender)
        bg.release_import_pause(run)
        assert writer_wait.wait_policy() is None, "a restore from now on refuses rather than waits"
        job, release = _operator_job()
        try:
            with pytest.raises(merge.WriterJobsRefused, match="Your own job") as refused:
                merge.refuse_while_writer_jobs_run()
            assert not isinstance(refused.value, merge.WaitStopped)
            bg.pause_jobs_for_import(0)  # the direct restore's own check, after the run's release: it takes the pause over
            assert bg.resume_jobs_after_import(run) == [] and bg.import_pause_open(), "the old run's end restarts nothing under it"
            assert bg.resume_jobs_after_import() == ["app-build"], "the restore's own end closes it"
        finally:
            release.set()
            job.join(5)


def test_the_heal_reports_paused_when_its_stop_is_withdrawn_after_it_stopped(monkeypatch):
    """The rebuild stopped on an ask that is withdrawn afterwards: still reported paused, never failed (the answer is latched)."""
    from src.analytics import bulk_build

    answers = iter([True, False, False, False])

    def rebuild(session, planned, *, on_progress=None, should_stop=None):
        assert should_stop() is True  # stopped before the first index; the ask is withdrawn after
        return []

    class _S:
        def connection(self):
            return None

    monkeypatch.setattr(bulk_build, "read_state", lambda session: {"planned": ["ix_a"]})
    monkeypatch.setattr(bulk_build, "_existing_indexes", lambda conn: set())
    monkeypatch.setattr(bulk_build, "rebuild_preflight", lambda *a, **k: {"sufficient": True})
    monkeypatch.setattr(bulk_build, "mention_rows_bound", lambda session: 0)
    monkeypatch.setattr(bulk_build, "_rebuild_missing", rebuild)
    monkeypatch.setattr(bulk_build, "note_wait", lambda *a, **k: pytest.fail("a paused heal is never a failure"))
    out = bulk_build.finish_window(_S(), should_stop=lambda: next(answers))
    assert out.get("paused") is True and out["missing"] == ["ix_a"]


def test_a_resume_after_a_shutdown_began_is_refused_at_the_start_itself(registry, monkeypatch):
    """The mark is read again under the pause's lock at the start itself: a shutdown or a wipe that begins between the resume's first
    check and its start never gets a job started after it."""
    app = _AppJob()
    app.start()
    bg.pause_jobs_for_import(5)
    real = bg.stop_all_count
    base = real()

    def resume_after_a_shutdown_began():
        monkeypatch.setattr(bg, "stop_all_count", lambda: base + 1)  # the shutdown begins inside the start-if-needed
        app.job.start()

    app.job.resume_after_import = resume_after_a_shutdown_began
    bg.resume_jobs_after_import()
    assert app.job.status()["state"] != "running", "nothing started after the shutdown began"


def test_an_app_start_that_got_in_first_is_asked_even_after_an_operator_run(registry):
    """Whose run it is is read under the pause's lock: a job whose LAST run was the operator's and whose new run the app started just
    before the pause opened is asked like any app run."""
    app = _AppJob()
    app.job.start_for_operator()
    assert app.started.wait(5)
    app.release.set()
    app.job.join(5)
    app.release.clear()
    app.started.clear()
    app.start()  # the app's own start now
    assert bg.pause_jobs_for_import(5) == ["app-build"]


def test_a_refusal_for_a_parked_job_ends_the_run(monkeypatch):
    from src.backup import merge
    from src.backup.import_queue import _wait_stopped_class

    assert merge.ParkedWriterRefused in _wait_stopped_class() and merge.WaitStopped in _wait_stopped_class()
    assert issubclass(merge.ParkedWriterRefused, merge.WriterJobsRefused)


def test_an_insights_start_asked_while_an_import_runs_is_made_at_its_end(registry, monkeypatch):
    import src.jobs.insights_backlog as IB

    monkeypatch.setattr(IB, "_busy_reason", lambda: "exclusive_hold")
    bg.pause_jobs_for_import(0)
    out = IB.start()
    assert out["started"] is False
    with bg._IMPORT_PAUSE_LOCK:
        assert IB.KIND in bg._IMPORT_PAUSE["kinds"]
    started = []
    monkeypatch.setattr(IB, "_busy_reason", lambda: None)
    monkeypatch.setattr(IB._JOB, "start", lambda *a, **k: started.append(True))
    monkeypatch.setitem(bg._REGISTRY, IB.KIND, IB._JOB)  # the fixture emptied the registry
    assert IB.KIND in bg.resume_jobs_after_import()
    assert started, "the import's end makes the start it held"


def test_a_writer_that_parks_for_the_window_refuses_the_import_start(registry):
    """The summary and translation queue waits while an import holds the machine: an import asked for while it runs refuses its start
    by name, before anything runs, rather than failing mid-run."""
    from src.backup import merge
    from src.backup.import_queue import ImportQueueManager

    gate = threading.Event()
    job = bg.register_job(
        bg.BackgroundJob("parks", "Summary & translation queue", lambda ctx: gate.wait(5), is_writer=True, cancellable=True,
                         parks_for_window=True)
    )
    other = bg.register_job(bg.BackgroundJob("plain", "Plain", lambda ctx: gate.wait(5), is_writer=True))
    try:
        other.start()
        assert merge.window_parking_refusal() is None, "an ordinary writer is waited for, not refused at the start"
        job.start()
        refusal = merge.window_parking_refusal()
        assert refusal and "Summary & translation queue" in refusal
        with pytest.raises(ValueError, match="Summary"):
            ImportQueueManager._refuse_a_store_no_restore_may_enter([{"kind": "legacy", "path": "/nonexistent"}])
    finally:
        gate.set()
        job.join(5)
        other.join(5)


def test_a_job_the_operator_started_during_the_import_is_not_started_again(registry):
    gate = threading.Event()
    starts = []
    job = bg.register_job(
        bg.BackgroundJob("op", "Op", lambda ctx: gate.wait(5), is_writer=True, cancellable=True,
                         resume_after_import=lambda: starts.append(True))
    )
    try:
        job.start_for_operator()
        t0 = time.monotonic()
        assert bg._resume_one("op", bg._pause_mark(job)) is False
        assert time.monotonic() - t0 < 1.0, "never joined: it is not about to end"
        assert starts == [], "nothing to start: the operator's run goes on"
    finally:
        gate.set()
        job.join(5)


def test_the_language_detection_says_its_next_collection_pass_starts_it():
    from src.api import ai
    from src.jobs import background as B

    assert ai._LANGDETECT_JOB.paused_detail == B.PAUSED_UNTIL_NEXT_PASS
    assert bg.BackgroundJob("d", "D", lambda ctx: None).paused_detail == B.PAUSED_FOR_IMPORT


def test_an_unreadable_parked_check_refuses_rather_than_waits(registry, monkeypatch):
    """A parked read that fails names the job (a refusal), never an empty list (a wait for a job that waits for the import)."""
    job = bg.register_job(bg.BackgroundJob("pk", "Parked", lambda ctx: None, is_writer=True))
    monkeypatch.setattr(bg.BackgroundJob, "_alive", lambda self: (_ for _ in ()).throw(RuntimeError("boom")))
    assert bg.parked_writer_labels() == [job.label]
    monkeypatch.setattr(bg, "kept", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert bg.parked_writer_labels() == ["a background job"]


def test_a_direct_restore_starts_the_drain_before_the_paused_jobs(monkeypatch):
    """Outside a window the drain starts first, then the paused jobs (the counts and the heal defer to a running drain)."""
    from src.backup import merge
    from src.jobs import background
    from src.scheduler import runner

    calls = []
    monkeypatch.setattr(runner, "exclusive_window_open", lambda: False)
    monkeypatch.setattr(background, "start_jobs_after_refusal", lambda kinds: calls.append("drain") or [])
    monkeypatch.setattr(background, "resume_jobs_after_import", lambda owner=None: calls.append("resume"))
    merge.start_jobs_stopped_for_restore()
    assert calls[:2] == ["drain", "resume"]


def test_a_direct_restore_still_holding_the_machine_leaves_the_resume_to_its_caller(monkeypatch):
    """Under the volume restore's own collection pause the jobs are not started (Insights would decline and never be asked again):
    the volume restore resumes them once that hold is released."""
    import inspect

    from src.backup import merge, volume_job
    from src.jobs import background
    from src.scheduler import runner

    calls = []
    monkeypatch.setattr(runner, "exclusive_window_open", lambda: False)
    monkeypatch.setattr(background, "start_jobs_after_refusal", lambda kinds: calls.append("drain") or [])
    monkeypatch.setattr(background, "resume_jobs_after_import", lambda owner=None: calls.append("resume"))
    merge.start_jobs_stopped_for_restore(resume_paused=False)
    assert calls == ["drain"]
    monkeypatch.setattr(runner, "exclusive_window_open", lambda: True)  # inside another holder's window too
    merge.start_jobs_stopped_for_restore(resume_paused=False)
    assert calls == ["drain"]
    import ast
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(volume_job)))

    def _calls(node, name):
        return [n for n in ast.walk(node) if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) == name]

    holders = [t for t in ast.walk(tree) if isinstance(t, ast.Try) and any(_calls(st, "start_jobs_stopped_for_restore") for st in t.finalbody)]
    assert len(holders) == 1
    fin = holders[0].finalbody
    release = [st for st in fin if isinstance(st, ast.Try) and _calls(st, "resume_after_exclusive_operation")]
    assert len(release) == 1, "the hold's release is a statement of the restore's finally"
    resumed = [st for st in release[0].finalbody if isinstance(st, ast.Expr) and _calls(st, "resume_jobs_after_import")]
    assert resumed, "the paused jobs start in the release's own finally: after it, whatever it did"
    from src.backup import merge as _merge

    refusal = inspect.getsource(_merge._writer_check_once)
    assert "start_jobs_stopped_for_restore(resume_paused=False)" in refusal, "a refusal under the hold leaves the resume to the caller"


def test_a_run_ended_by_a_parked_refusal_reads_as_an_error_not_a_stop():
    import inspect

    from src.backup import import_queue

    src = inspect.getsource(import_queue.ImportQueueManager._drive)
    assert "refused_halt = refused_halt or issubclass(type(exc), _parked_refused_class())" in src
    assert "stopped = self._stop.is_set() or (halted and not refused_halt)" in src
    assert import_queue._parked_refused_class().__name__ == "ParkedWriterRefused"
