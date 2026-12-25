"""Something stuck elsewhere holds up neither the end of the process, nor a start, nor the answer of a control.

* Row 1361: the panic watchdog ended the worker processes before it ended the app, with no time limit: a stuck lock there kept the drive's key in memory.
* Row 1492: a program that holds ``session_state.json.lock`` for good kept the app from starting.
* Row 1495: a collector start that hangs held the answer of every later press of the airplane button, and of Stop.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from src import ingest
from src.api import action_token, control_lane
from src.api.main import app
from src.monitoring import forensics, session_claim
from src.safety import shutdown
from src.safety.file_lock import file_lock

ROOT = Path(__file__).resolve().parents[1]


# -- row 1361: the end of the process ----------------------------------------------------------------------------------


@pytest.fixture
def stuck(monkeypatch):
    """The end of the workers meets a lock nobody lets go of."""
    held = threading.Event()
    monkeypatch.setattr(shutdown, "_reap_worker_processes", lambda: held.wait(60))
    monkeypatch.setattr(shutdown, "REAP_WITHIN_S", 0.2)
    monkeypatch.setattr(shutdown.reap_worker_processes_within, "__defaults__", (0.2,))
    yield held
    held.set()


def _until(seen: list, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while not seen and time.monotonic() < deadline:
        time.sleep(0.01)
    return bool(seen)


def test_the_panic_watchdog_ends_the_process_also_when_the_workers_cannot_be_ended(stuck):
    from src.safety import panic

    ended: list[bool] = []
    panic.exit_after_panic(delay=0.0, hard_after=0.01, _arm=lambda _delay: None, _exit=lambda: ended.append(True))
    assert _until(ended), "the watchdog waits for ever behind the workers"


def test_and_when_its_own_log_line_cannot_be_written(monkeypatch):
    from src.safety import panic

    held = threading.Event()
    monkeypatch.setattr(shutdown, "_reap_worker_processes", lambda: None)
    monkeypatch.setattr(shutdown.reap_worker_processes_within, "__defaults__", (0.2,))
    monkeypatch.setattr(panic._LOG, "warning", lambda *_a, **_k: held.wait(60))  # the journal's file is locked
    ended: list[bool] = []
    panic.exit_after_panic(delay=0.0, hard_after=0.01, _arm=lambda _delay: None, _exit=lambda: ended.append(True))
    try:
        assert _until(ended)
    finally:
        held.set()


def test_the_power_button_stops_the_app_also_when_the_workers_cannot_be_ended(stuck, monkeypatch):
    stopped: list[bool] = []
    monkeypatch.setattr(shutdown, "stop_self", lambda: stopped.append(True))
    shutdown._default_arm(0.0)
    assert _until(stopped)


def test_the_workers_are_ended_and_said_to_be(monkeypatch):
    done: list[str] = []
    monkeypatch.setattr(shutdown, "_reap_worker_processes", lambda: done.append("reaped"))
    assert shutdown.reap_worker_processes_within(first=lambda: done.append("said")) is True
    assert done == ["said", "reaped"]


# -- row 1492: a start ---------------------------------------------------------------------------------------------------

_HOLDER = "import fcntl, sys, time\nf = open(sys.argv[1], 'w')\nfcntl.flock(f, fcntl.LOCK_EX)\nprint('held', flush=True)\ntime.sleep(60)\n"


@pytest.fixture
def held_by_another_program(tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("flock")
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    for name, value in (("_PENDING", None), ("_OTHER", None), ("_ADDRESS", (None, None)), ("_MINE", None), ("_CLOSING", None)):
        monkeypatch.setattr(session_claim, name, value)
    monkeypatch.setattr(session_claim, "LOCK_PATIENCE_S", 0.3)
    path = forensics._state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with subprocess.Popen([sys.executable, "-c", _HOLDER, str(path) + ".lock"], stdout=subprocess.PIPE, text=True) as proc:
        assert proc.stdout.readline().strip() == "held"
        yield path
        proc.kill()


def test_a_start_goes_on_when_another_program_holds_the_lock_for_good(held_by_another_program):
    began = time.monotonic()
    assert forensics.claim_session("127.0.0.1", 8000) is None, "nobody serves that address: start"
    forensics._write_state({"state": "running"})  # and so does every later step, the clean end included
    assert time.monotonic() - began < 5
    assert not held_by_another_program.exists(), "nothing is written without the lock"


def test_a_wait_without_a_limit_is_still_without_one_and_one_with_a_limit_says_which_file(held_by_another_program):
    with pytest.raises(TimeoutError, match=r"^session_state\.json has been locked by another program") as caught:
        with file_lock(held_by_another_program, patience=0.2):
            raise AssertionError("the body must not run")
    assert str(held_by_another_program.parent) not in str(caught.value)
    got: list[bool] = []
    waiter = threading.Thread(target=lambda: _hold(held_by_another_program, got), daemon=True)
    waiter.start()
    waiter.join(0.8)
    assert waiter.is_alive() and not got


def _hold(path: Path, got: list[bool]) -> None:
    with file_lock(path):
        got.append(True)


def test_the_limit_holds_between_two_threads_too_and_the_lock_is_whole_after_it(tmp_path):
    path, inside, leave = tmp_path / "x.json", threading.Event(), threading.Event()

    def keep() -> None:
        with file_lock(path):
            inside.set()
            leave.wait(30)

    keeper = threading.Thread(target=keep, daemon=True)
    keeper.start()
    assert inside.wait(5)
    with pytest.raises(TimeoutError):
        with file_lock(path, patience=0.2):
            raise AssertionError("the body must not run")
    leave.set()
    keeper.join(5)
    with file_lock(path, patience=1.0) as held:
        assert held.locked


# -- row 1495: the answer of a control ------------------------------------------------------------------------------------


@pytest.fixture
def stuck_collector(monkeypatch):
    """The one lane that starts and stops the collector is held by a start that hangs."""
    lane = control_lane._Lane("test-stuck", 1)
    free = threading.Event()
    lane.submit(lambda: free.wait(60))
    monkeypatch.setattr(control_lane, "_IN_ORDER", lane)
    monkeypatch.setattr(control_lane, "ANSWER_WITHIN_S", 0.3)
    was = ingest.kill_switch_active()
    yield free
    free.set()
    deadline = time.monotonic() + 10
    while lane.busy() and time.monotonic() < deadline:
        time.sleep(0.02)
    (ingest.activate_kill_switch if was else ingest.clear_kill_switch)()


def _post(path: str, body: dict | None = None):
    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1)),
            base_url="http://127.0.0.1:8000",
            headers={"Origin": "http://127.0.0.1:8000", action_token.ACTION_TOKEN_HEADER: action_token.token()},
            timeout=None,
        ) as c:
            return await c.post(path, json=body or {})

    return asyncio.run(run())


@pytest.mark.parametrize("path", ["/api/system/network/offline", "/api/system/network"])
def test_going_offline_is_answered_while_the_collector_hangs(stuck_collector, path):
    ingest.clear_kill_switch()
    began = time.monotonic()
    answer = _post(path, {"online": False})
    assert time.monotonic() - began < 5
    assert answer.status_code == 200 and answer.json()["online"] is False and ingest.kill_switch_active()


@pytest.mark.parametrize("path", ["/api/scheduler/stop", "/api/jobs/collect:current/cancel"])
def test_stop_is_answered_and_says_that_the_collection_has_not_ended_yet(stuck_collector, path):
    ingest.clear_kill_switch()
    got = _post(path).json()
    assert ingest.kill_switch_active()
    assert got["still_stopping"] is True and got["stopped"] is False and got["detail"] == control_lane.STILL_STOPPING


def test_a_press_to_go_online_whose_turn_never_came_is_refused_and_opens_nothing_later(stuck_collector):
    ingest.activate_kill_switch()
    answer = _post("/api/system/network", {"online": True})
    assert answer.status_code == 503 and answer.json()["detail"] == control_lane.NOT_OPENED
    stuck_collector.set()  # the stuck start ends at last
    deadline = time.monotonic() + 5
    while control_lane._IN_ORDER.busy() and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.2)
    assert ingest.kill_switch_active(), "the person was told that nothing was opened"


def test_a_press_to_go_online_that_hangs_in_the_collector_s_start_says_online(monkeypatch):
    """The other half: its turn came, the network is open, and only the collector is late."""
    from src.scheduler import runner

    free = threading.Event()

    class _Scheduler:
        def start(self):
            free.wait(60)

        def stop(self):
            return False

    monkeypatch.setenv("OO_NO_SCHEDULER", "0")
    monkeypatch.setattr(runner, "get_scheduler", lambda: _Scheduler())
    monkeypatch.setattr("src.wiki.service.start_wiki_lane", lambda: None)
    monkeypatch.setattr(control_lane, "_IN_ORDER", control_lane._Lane("test-late", 1))
    monkeypatch.setattr(control_lane, "ANSWER_WITHIN_S", 0.3)
    was = ingest.kill_switch_active()
    ingest.activate_kill_switch()
    try:
        answer = _post("/api/system/network", {"online": True})
        assert answer.status_code == 200 and answer.json() == {"online": True}
    finally:
        free.set()
        while control_lane._IN_ORDER.busy():
            time.sleep(0.02)
        (ingest.activate_kill_switch if was else ingest.clear_kill_switch)()


def test_a_job_that_fails_after_its_answer_is_logged(monkeypatch):
    said: list[str] = []
    monkeypatch.setattr(control_lane, "log_failure", lambda _log, text, exc, **_k: said.append(f"{text}: {exc}"))
    monkeypatch.setattr(control_lane, "ANSWER_WITHIN_S", 0.05)

    async def run():
        async def late():
            await asyncio.sleep(0.2)
            raise ValueError("late")

        assert await control_lane.within(late(), "without it") == "without it"
        await asyncio.sleep(0.3)

    asyncio.run(run())
    assert said == ["a control's job failed after it had been answered: late"]


def test_the_two_sentences_are_keys_in_every_language():
    import json

    for file in (ROOT / "src" / "static" / "locales").glob("*.json"):
        words = json.loads(file.read_text(encoding="utf-8"))
        for sentence in (control_lane.STILL_STOPPING, control_lane.NOT_OPENED):
            assert words.get(sentence), f"{file.name}: {sentence}"
            assert file.name == "en.json" or words[sentence] != sentence
