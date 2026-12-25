"""A process that opens the library and ends at once waits for the thread that opens the library parts (follow-up of row 1084).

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


def _end_right_after_opening(tmp_path: Path, start_takes: str, wait: str) -> list[str]:
    env = dict(os.environ, OO_DATA_DIR=str(tmp_path / "data"), OO_NO_SCHEDULER="1", OO_DB_PLAINTEXT="1", PYTHONPATH=str(_REPO))
    env.pop("DATABASE_URL", None)
    done = subprocess.run(
        [sys.executable, "-c", _SCRIPT, start_takes, wait], capture_output=True, text=True, cwd=str(_REPO), env=env, timeout=120
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return [line for line in done.stdout.splitlines() if line.startswith("the ")]


def test_a_process_that_ends_at_once_waits_for_the_start(tmp_path):
    assert _end_right_after_opening(tmp_path, "1", "60") == ["the script ended", "the start ended"]


def test_the_wait_is_bounded(tmp_path):
    assert _end_right_after_opening(tmp_path, "60", "0.2") == ["the script ended"]


@pytest.mark.parametrize("ending", [False, True])
def test_a_start_that_ends_while_the_process_ends_opens_no_parts(monkeypatch, ending):
    """Python takes no new pool work while it ends, so opening the parts then would only print an error."""
    import threading

    from src.database import segment_open

    opened = threading.Event()

    class Parts:
        def open_all(self):
            opened.set()

    monkeypatch.setattr(segment_open, "_ENDING", ending)
    segment_open._open_parts_in_background(Parts())
    assert opened.wait(0.5 if ending else 30) is not ending
