"""A process that opens the library and ends at once waits for the start still running in it (rows 1562 and 1563).

Without the wait Python shuts down under a thread that is inside SQLite, and the process can crash after its own work was done."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("sqlalchemy")

_REPO = Path(__file__).resolve().parents[1]

_SCRIPT = """
import sys, time
from src.database import segment_open
real = segment_open.start_background_open
def slow(*args, **kwargs):
    time.sleep(float(sys.argv[1]))
    real(*args, **kwargs)
    print("the start ended", flush=True)
segment_open.start_background_open = slow
segment_open.EXIT_WAIT_S = float(sys.argv[2])
from src.database.session import init_db
init_db()
print("the script ended", flush=True)
"""


def _run(tmp_path: Path, script: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, OO_DATA_DIR=str(tmp_path / "data"), OO_NO_SCHEDULER="1", OO_DB_PLAINTEXT="1", PYTHONPATH=str(_REPO))
    env.pop("DATABASE_URL", None)
    done = subprocess.run([sys.executable, "-c", script, *args], capture_output=True, text=True, cwd=str(_REPO), env=env, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return done


def _end_right_after_opening(tmp_path: Path, start_takes: str, wait: str) -> list[str]:
    done = _run(tmp_path, _SCRIPT, start_takes, wait)
    return [line for line in done.stdout.splitlines() if line.startswith("the ")]


def test_a_process_that_ends_at_once_waits_for_the_start(tmp_path):
    assert _end_right_after_opening(tmp_path, "1", "60") == ["the script ended", "the start ended"]


def test_the_wait_is_bounded(tmp_path):
    assert _end_right_after_opening(tmp_path, "60", "0.2") == ["the script ended"]


_WITH_A_PART = """
import sys, threading, time
from src.database import segment_open
opened = threading.Event()
class Parts:
    def __init__(self, *a, **k): self.segments = ()
    def open_all(self): print("the parts are opened", flush=True); opened.set()
    def close(self): pass
segment_open.SegmentSet = type("SegmentSet", (Parts,), {"wanted": staticmethod(lambda rows: ["a part"])})
real = segment_open.sweep_abandoned_loads
def slow(*args, **kwargs):
    time.sleep(1)
    real(*args, **kwargs)
    print("the start ended", flush=True)
segment_open.sweep_abandoned_loads = slow
from src.database.session import init_db
init_db()
how = sys.argv[1]
if how == "stays":
    segment_open.wait_started()
    opened.wait(30)
elif how == "another thread":
    threading.Thread(target=time.sleep, args=(3,)).start()
print("the script ended", flush=True)
"""


@pytest.mark.parametrize(("how", "said"), [
    ("ends", ["the script ended", "the start ended"]),
    ("another thread", ["the script ended", "the start ended"]),  # Python joins it before any exit handler runs
    ("stays", ["the start ended", "the parts are opened", "the script ended"]),
])
def test_a_start_that_ends_while_the_process_ends_opens_no_parts(tmp_path, how, said):
    done = _run(tmp_path, _WITH_A_PART, how)
    assert [line for line in done.stdout.splitlines() if line.startswith("the ")] == said
    assert "Traceback" not in done.stderr


def test_each_process_arms_the_wait_once(monkeypatch):
    from src.database import segment_open

    armed: list[tuple] = []
    monkeypatch.setattr(segment_open.atexit, "register", lambda *a: armed.append(a))
    monkeypatch.setattr(segment_open, "_EXIT_WAIT_ARMED_IN", os.getpid() + 1)  # as a forked process inherits it
    segment_open._arm_exit_wait()
    segment_open._arm_exit_wait()
    assert armed == [(segment_open._wait_for_the_start_at_exit, os.getpid())]


def test_a_process_forked_by_hand_does_not_wait_for_a_start_it_does_not_have(monkeypatch):
    from src.database import segment_open

    waited: list[float] = []
    monkeypatch.setattr(segment_open, "wait_started", waited.append)
    segment_open._wait_for_the_start_at_exit(os.getpid() + 1)
    assert waited == []
    segment_open._wait_for_the_start_at_exit(os.getpid())
    assert waited == [segment_open.EXIT_WAIT_S]
