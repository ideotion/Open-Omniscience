"""Row 1285 (R1132): the startup upkeep ends at the shutdown instead of logging while the interpreter finalises.

The upkeep an unlock starts runs on a daemon thread (``oo-startup-upkeep``) that the shutdown never waited for: once the database was
closed to it, each remaining step was refused and logged a warning with a traceback, "started" came after "shut down cleanly", and a
thread writing to stderr while the interpreter finalised could abort the process at exit (macOS CI, exit -6: "could not acquire lock
for <stderr> at interpreter shutdown, possibly due to daemon threads"). Now the shutdown sets a stop the upkeep checks between its
steps, a step the shutdown refused logs one INFO line without a traceback and ends the upkeep, "started" is said under the lock the stop is set under, and the
shutdown waits (bounded) for the upkeep's threads.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def main_mod():
    from src.api import boot_sequence
    from src.api import main as m

    m._boot_open_stop.clear()
    boot_sequence.allow()
    yield m
    m._boot_open_stop.clear()
    boot_sequence.allow()


def _records(caplog, text: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if text in r.getMessage()]


def test_the_upkeep_runs_no_step_once_the_shutdown_began(main_mod, monkeypatch, caplog):
    ran: list[str] = []
    monkeypatch.setattr(main_mod, "_arm_database_check", lambda: ran.append("arm"))
    monkeypatch.setattr(main_mod, "_refresh_segment_run_token", lambda when: ran.append(f"token-{when}"))
    main_mod._boot_open_stop.set()
    with caplog.at_level(logging.INFO):
        main_mod._run_startup_upkeep()
    assert ran == ["arm"], "only the boot check's arming (bookkeeping, so an owed check is kept) runs before the first stop check"
    assert not _records(caplog, " started")
    assert len(_records(caplog, "the startup upkeep stopped at the shutdown")) == 1


def test_a_step_the_shutdown_refused_ends_the_upkeep_with_one_info_line(main_mod, monkeypatch, caplog):
    from src.analytics import supergroup_seed
    from src.database.after_shutdown import WriteAfterShutdownRefused
    from src.ingest import seed_sources

    later: list[str] = []

    def refused(_session):
        # As in the shutdown: the stop is set first (``_stop_background_open``), then the database is closed to the upkeep's thread.
        main_mod._boot_open_stop.set()
        raise WriteAfterShutdownRefused("the app is shutting down; the background job oo-startup-upkeep may no longer use the database")

    monkeypatch.setattr(supergroup_seed, "seed_supergroups", refused)
    monkeypatch.setattr(seed_sources, "seed_default_sources", lambda *_a, **_k: later.append("seed") or {})
    monkeypatch.setenv("OO_AUTOSEED", "1")
    with caplog.at_level(logging.INFO):
        main_mod._run_startup_upkeep()
    assert later == [], "a step after the refused one still ran"
    refusal = _records(caplog, "super-group seeding failed")
    assert len(refusal) == 1 and refusal[0].levelno == logging.INFO
    assert refusal[0].getMessage().endswith("stopped, the database is closed to this job")
    assert not [r for r in caplog.records if r.name == main_mod.logger.name and r.levelno >= logging.WARNING and r.exc_text]
    assert not _records(caplog, " started")
    stopped = _records(caplog, "the startup upkeep stopped at the shutdown")
    assert len(stopped) == 1 and stopped[0].levelno == logging.INFO


def _record_airplane(monkeypatch) -> list[str]:
    from src import ingest
    from src.ingest import airplane

    calls: list[str] = []
    monkeypatch.setattr(airplane, "install_airplane_socket_guard", lambda *a, **k: calls.append("guard"))
    monkeypatch.setattr(ingest, "kill_switch_active", lambda: False)
    monkeypatch.setattr(ingest, "crossed_online_since_boot", lambda: False)
    monkeypatch.setattr(ingest, "activate_kill_switch", lambda *a, **k: calls.append("engage"))
    monkeypatch.setenv("OO_NO_SCHEDULER", "0")
    return calls


def test_a_stop_never_skips_the_airplane_steps(main_mod, monkeypatch):
    """Ruled with R1132: a stop set before the upkeep starts still installs the socket guard and engages airplane mode."""
    calls = _record_airplane(monkeypatch)
    monkeypatch.setattr(main_mod, "_arm_database_check", lambda: None)
    main_mod._boot_open_stop.set()
    main_mod._run_startup_upkeep()
    assert calls == ["guard", "engage"]


def test_a_stop_set_mid_upkeep_still_reaches_the_airplane_steps(main_mod, monkeypatch):
    from src.analytics import supergroup_seed
    from src.database.after_shutdown import WriteAfterShutdownRefused

    calls = _record_airplane(monkeypatch)

    def refused(_session):
        main_mod._boot_open_stop.set()
        raise WriteAfterShutdownRefused("the app is shutting down; the background job oo-startup-upkeep may no longer use the database")

    monkeypatch.setattr(supergroup_seed, "seed_supergroups", refused)
    main_mod._run_startup_upkeep()
    assert calls == ["guard", "engage"]


def test_the_stopped_upkeep_never_engages_over_an_operator_who_went_online(main_mod, monkeypatch):
    from src import ingest

    calls = _record_airplane(monkeypatch)
    monkeypatch.setattr(ingest, "crossed_online_since_boot", lambda: True)
    monkeypatch.setattr(main_mod, "_arm_database_check", lambda: None)
    main_mod._boot_open_stop.set()
    main_mod._run_startup_upkeep()
    assert calls == ["guard"]


def test_started_is_never_said_after_the_shutdown_asked_the_upkeep_to_stop(main_mod, monkeypatch, caplog):
    from src.ingest import seed_sources

    entered, release = threading.Event(), threading.Event()

    def last_step():
        entered.set()
        release.wait(10)

    monkeypatch.setattr(seed_sources, "forget_parsed_catalogues", last_step)
    with caplog.at_level(logging.INFO):
        t = threading.Thread(target=main_mod._run_startup_upkeep, name="oo-startup-upkeep", daemon=True)
        t.start()
        assert entered.wait(60), "the upkeep never reached its last step"
        assert main_mod._stop_background_open(0.0) is None  # the shutdown's stop (no background open in this process)
        release.set()
        t.join(10)
    assert not t.is_alive()
    assert not _records(caplog, " started")
    assert len(_records(caplog, "the startup upkeep stopped at the shutdown")) == 1


def test_the_shutdown_waits_for_the_upkeep_threads_against_one_deadline(main_mod):
    release = threading.Event()
    quick = threading.Thread(target=lambda: release.wait(0.3), name="oo-startup-upkeep", daemon=True)
    stuck = threading.Thread(target=lambda: release.wait(5), name="oo-boot-sequence", daemon=True)
    other = threading.Thread(target=lambda: release.wait(5), name="not-the-upkeep", daemon=True)
    for t in (quick, stuck, other):
        t.start()
    try:
        t0 = time.monotonic()
        left = main_mod._join_upkeep_threads(1.0)
        took = time.monotonic() - t0
        assert "oo-boot-sequence" in left and set(left) <= set(main_mod._UPKEEP_THREADS)  # another test's straggler may be listed too
        assert not quick.is_alive()
        assert 0.9 <= took < 3.0, took  # one deadline for both, and the unrelated thread is not waited for
    finally:
        release.set()
        for t in (quick, stuck, other):
            t.join(5)


def test_the_boot_sequence_runs_no_step_once_stopped_and_a_cut_step_is_one_class_only_line(main_mod, caplog):
    from src.api import boot_sequence

    ran: list[str] = []
    boot_sequence.stop()
    with caplog.at_level(logging.INFO):
        boot_sequence._timed("rollup", lambda: ran.append("rollup"), holds="nothing")
    assert ran == []
    assert boot_sequence.snapshot()  # the record stays readable
    assert not [r for r in caplog.records if r.name == boot_sequence._LOG.name]

    boot_sequence.allow()
    stop_now = boot_sequence.stop

    from src.database.after_shutdown import WriteAfterShutdownRefused

    def cut():
        stop_now()  # the shutdown begins while the step runs, and the database refuses it
        raise WriteAfterShutdownRefused("the app is shutting down; the background job oo-boot-sequence may no longer use the database")

    with caplog.at_level(logging.INFO):
        boot_sequence._timed("rollup", cut, holds="nothing")
    mine = [r for r in caplog.records if r.name == boot_sequence._LOG.name]
    assert [(r.levelno, r.getMessage()) for r in mine] == [(logging.INFO, "boot step rollup ended during the shutdown (WriteAfterShutdownRefused)")]

    caplog.clear()
    boot_sequence.allow()

    def rollup_failed():
        # The real rollup step: its build caught the refusal itself and returned "failed", and the step raises its own RuntimeError.
        stop_now()
        raise RuntimeError("the rollup's first build failed (see the rollup_serve block)")

    with caplog.at_level(logging.INFO):
        boot_sequence._timed("rollup", rollup_failed, holds="nothing")
    mine = [r for r in caplog.records if r.name == boot_sequence._LOG.name]
    assert [(r.levelno, r.getMessage()) for r in mine] == [(logging.INFO, "boot step rollup ended during the shutdown (RuntimeError)")]
    assert not any(getattr(r, "exc_text", None) or "Traceback" in r.getMessage() for r in mine)

    caplog.clear()
    boot_sequence.allow()

    def broken():
        raise RuntimeError("a real failure")  # before any shutdown: the ordinary warning and traceback

    with caplog.at_level(logging.INFO):
        boot_sequence._timed("rollup", broken, holds="nothing")
    assert [r for r in caplog.records if r.name == boot_sequence._LOG.name and r.levelno == logging.WARNING]


_QUIT_DURING_UPKEEP = textwrap.dedent(
    """
    import json, logging, sys, threading, time
    from fastapi.testclient import TestClient

    import src.api.main as m
    from src.analytics import supergroup_seed
    from src.monitoring import forensics

    entered = threading.Event()

    def slow_seed(_session):  # a long upkeep step, still running when the operator quits
        entered.set()
        time.sleep(1.0)
        return {}

    lines = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    logging.getLogger().addHandler(Keep())
    with TestClient(m.app):
        lines.clear()
        supergroup_seed.seed_supergroups = slow_seed
        # The unlock path's thread (src/api/unlock._finish_unlock), on the same function and under the same name.
        threading.Thread(target=m._run_startup_upkeep, name="oo-startup-upkeep", daemon=True).start()
        assert entered.wait(60)
    # The lifespan's shutdown has returned: what is left is the interpreter's own exit.
    alive = [t.name for t in threading.enumerate() if t.name == "oo-startup-upkeep" and t.is_alive()]
    clean = [i for i, s in enumerate(lines) if "shut down cleanly" in s]
    started = [i for i, s in enumerate(lines) if s.endswith(" started") and "Open Omniscience API" in s]
    print(json.dumps({
        "alive": alive,
        "started_after_clean": bool(clean and started and started[-1] > clean[-1]),
        "stamp": (forensics._read_state() or {}).get("state"),
    }))
    """
)


def test_quitting_during_the_upkeep_exits_zero_after_the_clean_shutdown_stamp(tmp_path):
    """The guard is the upkeep thread outliving the shutdown (and "started" after "shut down cleanly"): the abort itself depends on a
    stderr write landing at finalisation and does not reproduce on demand; on main this test fails on ``alive``. The boot sequence
    is not started here (``OO_NO_SCHEDULER=1``): its stop is pinned in-process above."""
    env = dict(os.environ, OO_DATA_DIR=str(tmp_path), OO_DB_PLAINTEXT="1", OO_DB_PASSPHRASE="", OO_NO_SCHEDULER="1")
    proc = subprocess.run(
        [sys.executable, "-c", _QUIT_DURING_UPKEEP], capture_output=True, text=True, cwd=str(_REPO), env=env, timeout=240
    )
    assert proc.returncode == 0, f"exit {proc.returncode}\n{proc.stdout[-4000:]}\n{proc.stderr[-4000:]}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["alive"] == [], "the upkeep thread outlived the shutdown"
    assert out["started_after_clean"] is False
    assert out["stamp"] == "clean", "the clean-shutdown stamp was not written before the process began to exit"
