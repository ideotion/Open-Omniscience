"""Row 775: what one test leaves in the worker no longer reaches the next one (tests/conftest.py).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Three sightings on 2026-12-03, each on a change that did not touch the failing tests:
  (a) an erase that found its drive lost pinned it for the rest of the process, and later rollup builds read drive-changed
      (``_drive_pins_forgotten`` now forgets the pins after every test of the suite);
  (b) a first-run preflight job an earlier test started was still writing when tests/test_import_prestage.py ran, and its imports
      were refused (``_no_background_job_outlives_its_test`` waits for, stops and names a job a test leaves running);
  (c) an import run's status listed the safety copies an earlier restore test left in the suite's shared folder (the queue tests
      now use their own folder; tests/test_backup_v2_api.py removes the copies its restores make).
Pairs of tests here rely on file order (pytest keeps it): the second is red if the first one's leftover survived it.
"""

from __future__ import annotations

import time

import pytest

from src.database import drive_pin
from src.jobs import background as bg
from tests import conftest

# --------------------------------------------------------------------------- (a)


def test_a_test_whose_erase_found_its_drive_lost(tmp_path):
    drive_pin._FROZEN.append(tmp_path / "OOS data")  # what the erase records when the drive is absent, unidentified or changed
    assert drive_pin.on_frozen_drive(tmp_path / "OOS data" / "columnar")


def test_the_next_test_is_not_told_the_drive_changed():
    assert drive_pin._FROZEN == []
    assert drive_pin._gone_bases() == []


# --------------------------------------------------------------------------- (b)

_KIND = "row775-test-job"


def _job(worker) -> bg.BackgroundJob:
    return bg.register_job(bg.BackgroundJob(_KIND, "row 775 test job", worker, is_writer=True, cancellable=True))


@pytest.fixture()
def registered():
    yield
    with bg._REG_LOCK:
        bg._REGISTRY.pop(_KIND, None)


def _until_stopped(ctx):
    while not ctx.stopping:
        time.sleep(0.01)
    return {"stopped": True}


def test_a_writer_job_left_running_is_named_stopped_and_fails_the_test_that_left_it(registered):
    before = set(conftest._running_job_threads())
    job = _job(_until_stopped)
    job.start()
    assert (_KIND, "row 775 test job") in bg.running_writer_jobs(), "while it runs, every import is refused for it (sighting (b))"
    with pytest.raises(AssertionError, match=f"test-id left background jobs running .*{_KIND}"):
        conftest._jobs_left_by("test-id", before, join_s=0.2, cancel_join_s=5.0)
    assert not job._alive(), "the guard asked it to stop and it did"
    assert job.status()["state"] == "cancelled"
    assert (_KIND, "row 775 test job") not in bg.running_writer_jobs()


def test_a_job_that_ends_on_its_own_within_the_wait_is_not_a_failure(registered):
    before = set(conftest._running_job_threads())
    job = _job(lambda ctx: time.sleep(0.2) or {"ok": True})
    job.start()
    conftest._jobs_left_by("test-id", before, join_s=5.0)
    assert job.status()["state"] == "done"


def test_a_job_already_running_before_the_test_is_not_its_own(registered):
    job = _job(_until_stopped)
    job.start()
    try:
        before = set(conftest._running_job_threads())
        conftest._jobs_left_by("test-id", before, join_s=0.05)  # not raised: it was running when this "test" began
        assert job._alive()
    finally:
        job.cancel()
        assert job.join(5.0)


def test_the_real_first_run_preflight_job_left_running_is_caught(monkeypatch):
    """Sighting (b) itself: the preflight job, a registered writer, left running by a test (its worker stood in, nothing fetched)."""
    from src.monitoring import preflight_job

    monkeypatch.setattr(preflight_job.PREFLIGHT_JOB, "_worker", _until_stopped)
    before = set(conftest._running_job_threads())
    preflight_job.PREFLIGHT_JOB.start()
    with pytest.raises(AssertionError, match="first-run-preflight"):
        conftest._jobs_left_by("test-id", before, join_s=0.2, cancel_join_s=5.0)
    assert not preflight_job.PREFLIGHT_JOB._alive()


def test_a_test_that_leaves_a_short_job_running():
    """Registered until the next test, so the suite's own guard (run after this test's teardown) sees it and waits it out."""
    _job(lambda ctx: time.sleep(0.5) or {"ok": True}).start()


def test_the_next_test_finds_that_job_ended(registered):
    job = bg.get_job(_KIND)
    assert job is not None and not job._alive() and job.status()["state"] == "done"


def test_fakes_in_the_job_table_and_patched_helpers_are_not_judged(registered, monkeypatch):
    """The guard reads only REAL live threads off the registry's own table: a fake a test put there (an object with only
    ``is_alive``, as tests/test_vllm_endpoints.py does) and the jobs module's helpers patched to raise
    (tests/test_panic_and_restart_close_jobs.py) are neither judged nor called."""

    class _Alive:
        def is_alive(self):
            return True

    def boom(*_a, **_k):
        raise RuntimeError("a helper the test patched")

    before = set(conftest._running_job_threads())
    job = _job(lambda ctx: None)
    job._thread = _Alive()
    for name in ("running_job_threads", "stop_all_jobs", "get_job", "running_writer_jobs"):
        monkeypatch.setattr(bg, name, boom)
    assert conftest._running_job_threads() == {}
    conftest._jobs_left_by("test-id", before, join_s=0.05)  # neither raises nor reaches a patched helper
