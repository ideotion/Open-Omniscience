"""Row 1067 (audit D5-7): the re-index worker processes and their forkserver end at the app's shutdown.

A SIGTERM right after a re-index started left its forkserver and three workers (~290 MB each) running past the server: the
lifespan shutdown stopped job THREADS (A-029), and nothing reached the worker PROCESSES. The shutdown now ends every live pool's
workers and stops the forkserver. Exercised in a child process (its own pools and forkserver, nothing shared with the test run):
a pool is busy on a long task, the shutdown's two calls run, and every process they owned is gone.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from src.api.main import lifespan
from tests.test_core_guard import python_function_source

ROOT = Path(__file__).resolve().parents[1]

_CHILD = r"""
import json, os, time
from concurrent.futures import ProcessPoolExecutor
from src.analytics import reindex_parallel as rp

ctx = rp._pool_context()
pool = ProcessPoolExecutor(max_workers=2, mp_context=ctx)
rp._register_pool(pool)
futs = [pool.submit(time.sleep, 120) for _ in range(2)]
for _ in range(200):
    if len(pool._processes) == 2 and all(p.is_alive() for p in pool._processes.values()):
        break
    time.sleep(0.05)
workers = list(pool._processes.values())
from multiprocessing import forkserver as fs
fs_pid = getattr(fs._forkserver, "_forkserver_pid", None)
killed = rp.terminate_live_pools()
stopped = rp.stop_forkserver()
for w in workers:
    w.join(10)
alive_fs = None
if fs_pid is not None:
    for _ in range(200):
        try:
            os.kill(fs_pid, 0)
            alive_fs = True
        except OSError:
            alive_fs = False
            break
        try:
            os.waitpid(fs_pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            pass
        time.sleep(0.05)
print("RESULT " + json.dumps({"method": ctx.get_start_method(), "workers": len(workers), "killed": killed,
      "alive": [w.is_alive() for w in workers], "fs": fs_pid is not None, "stopped": stopped, "fs_alive": alive_fs}), flush=True)
os._exit(0)
"""


def test_the_shutdown_calls_end_busy_workers_and_the_forkserver():
    proc = subprocess.run([sys.executable, "-c", _CHILD], cwd=ROOT, capture_output=True, text=True, timeout=180,
                          env={**__import__("os").environ, "PYTHONPATH": str(ROOT), "PYTHONUNBUFFERED": "1"})
    line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT ")), None)
    assert line, (proc.stdout + proc.stderr)[-2000:]
    got = json.loads(line[7:])
    assert got["workers"] == 2 and got["killed"] == 2 and got["alive"] == [False, False], got
    if got["method"] == "forkserver":
        assert got["fs"] and got["stopped"] is True and got["fs_alive"] is False, got
    else:  # spawn (Windows): there is no forkserver to stop
        assert got["stopped"] is False, got


def test_stop_forkserver_is_a_no_op_without_one(monkeypatch):
    fs = pytest.importorskip("multiprocessing.forkserver")

    from src.analytics import reindex_parallel as rp

    monkeypatch.setattr(fs._forkserver, "_forkserver_pid", None)
    assert rp.stop_forkserver() is False


def test_the_lifespan_shutdown_ends_the_workers_after_the_jobs_had_their_deadline():
    src = python_function_source((ROOT / "src/api/main.py").read_text("utf-8"), lifespan.__name__)
    jobs = src.index("stop_all_jobs(5.0)")
    pools = src.index("terminate_live_pools()")
    server = src.index("stop_forkserver()")
    assert jobs < pools < server < src.index("close_for_jobs([*running_job_threads()")


def test_a_reindex_the_shutdown_cut_stays_resumable():
    """Security read B of #2695: the shutdown pauses a running re-index before ending its workers, and a run whose writes the
    shutdown refused is kept as paused at its last committed cursor, never "error" (which the next start would not offer to resume)."""
    src = python_function_source((ROOT / "src/api/main.py").read_text("utf-8"), lifespan.__name__)
    assert src.index("_reindex_job._MANAGER.pause()") < src.index("terminate_live_pools()")
    job = (ROOT / "src/analytics/reindex_job.py").read_text("utf-8")
    at = job.index("if isinstance(exc, WriteAfterShutdownRefused):")
    assert job.index('self._state = "paused"', at) < job.index('self._state = "error"', at)


def test_a_paused_state_file_is_offered_for_resume(tmp_path):
    import json as _json

    from src.analytics.reindex_job import ReindexJobManager

    path = tmp_path / "reindex_job.json"
    path.write_text(_json.dumps({"state": "paused", "cursor": 1500, "total": 9000, "done": 1500, "scope": "full"}), "utf-8")
    m = ReindexJobManager(state_path=path)
    assert m.status()["state"] == "paused" and m._cursor == 1500


def test_a_page_the_shutdown_cut_does_not_move_the_cursor(tmp_path, monkeypatch):
    """Final read of #2695: when the shutdown closes the database to the run mid-page, that page's writes were refused (counted
    as failed per article), so its last id is not a committed cursor. The run ends paused at the previous page's cursor."""
    from src.analytics import store as _store
    from src.analytics.extract import BaselineExtractor
    from src.analytics.reindex_job import ReindexJobManager
    from src.database import after_shutdown
    from tests.test_reindex_job import _join, _seed
    from tests.test_reindex_job import env as _env_fixture

    Session, tmp = _env_fixture.__wrapped__(tmp_path)
    _seed(Session, 5)
    real = _store.reindex_all_batch
    cut = {"on": False}

    def page_then_shutdown(*a, **kw):
        r = real(*a, **kw)
        cut["on"] = True  # the shutdown closed the database to this run while the page ran
        return r

    monkeypatch.setattr(_store, "reindex_all_batch", page_then_shutdown)
    monkeypatch.setattr(after_shutdown, "refused_kind", lambda: "reindex" if cut["on"] else None)
    mgr = ReindexJobManager(state_path=tmp / "reindex_state.json")
    mgr.start(_session_factory=Session, _extractor=BaselineExtractor())
    _join(mgr)
    s = mgr.status()
    assert s["state"] == "paused", s
    assert mgr._cursor == 0, mgr._cursor
