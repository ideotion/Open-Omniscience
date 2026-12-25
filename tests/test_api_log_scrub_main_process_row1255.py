"""Row 1255 (audit F-1 on #2758): the start-up rewrite of past search text out of api.log runs only from the server's own
start path (``src.api.main._serve``), never when the logger is set up. Setting it up happens at import, so every process that
imported ``src.api.main`` used to run it: re-analysis workers (spawn and forkserver re-import the main module before the child
knows it has a parent) and command-line subcommands beside a live server. Any of them could replace the live api.log under the
server's open handler, and the server's later lines were lost until a restart.
"""

from __future__ import annotations

import ast
import logging
import multiprocessing
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.utils import log_query_scrub as scrub
from src.utils.log_query_scrub import MARKER_NAME, scrub_api_logs

ROOT = Path(__file__).resolve().parent.parent
MARK = "kestrel-hidden-1255"
OLD = (
    "2026-12-01 10:00:00 - api - INFO - Application starting\n"
    f"2026-12-01 10:00:01 - api - INFO - Search request: query={MARK} climate, source=None, limit=20, offset=0\n"
)


@pytest.fixture(autouse=True)
def _fresh_state():
    scrub.STATE.update(done=None, files=0, rewritten=0, lines=0, left=[])
    yield
    scrub.STATE.update(done=None, files=0, rewritten=0, lines=0, left=[])


def _untouched(audit: Path, before: os.stat_result) -> None:
    log = audit / "api.log"
    after = os.stat(log)
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino), "api.log was replaced"
    assert log.read_text(encoding="utf-8").startswith(OLD), "api.log was rewritten"
    assert not (audit / MARKER_NAME).exists()
    assert not [p.name for p in audit.iterdir() if ".tmp." in p.name]


# The production shape: a main module that sets up the "api" logger at import (as src/api/main.py does), then a worker pool.
# Under spawn and forkserver the worker re-imports that module as __mp_main__ before multiprocessing.parent_process() is set.
_MAIN = r"""
import sys
from concurrent.futures import ProcessPoolExecutor
import multiprocessing
from src.utils.logging_config import setup_logging

logger = setup_logging("api")


def work():
    return 1


if __name__ == "__main__":
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context(sys.argv[1])) as pool:
        assert pool.submit(work).result(timeout=120) == 1
"""


@pytest.mark.parametrize(
    "method", [m for m in ("spawn", "forkserver", "fork") if m in multiprocessing.get_all_start_methods()]
)
def test_a_worker_that_reimports_the_main_module_never_touches_api_log(tmp_path: Path, method: str):
    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / "api.log").write_text(OLD, encoding="utf-8")
    before = os.stat(audit / "api.log")
    pkg = tmp_path / "standin"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "server.py").write_text(_MAIN, encoding="utf-8")
    env = dict(os.environ, OO_AUDIT_DIR=str(audit), PYTHONPATH=os.pathsep.join([str(ROOT), str(tmp_path)]))
    r = subprocess.run(
        [sys.executable, "-m", "standin.server", method], cwd=tmp_path, env=env, capture_output=True, timeout=180
    )
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")[-2000:]
    _untouched(audit, before)


def test_importing_the_app_module_never_touches_api_log(tmp_path: Path):
    # What a command-line subcommand, a second start or a worker's re-import does: import src.api.main and stop.
    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / "api.log").write_text(OLD, encoding="utf-8")
    before = os.stat(audit / "api.log")
    env = dict(os.environ, OO_AUDIT_DIR=str(audit), OO_DATA_DIR=str(tmp_path / "data"), OO_NO_SCHEDULER="1")
    env["PYTHONPATH"] = str(ROOT)
    r = subprocess.run(
        [sys.executable, "-c", "import src.api.main"], cwd=ROOT, env=env, capture_output=True, timeout=300
    )
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")[-2000:]
    _untouched(audit, before)


def test_setup_logging_never_rewrites(tmp_path: Path, monkeypatch):
    import src.utils.logging_config as lc

    (tmp_path / "api.log").write_text(OLD, encoding="utf-8")
    monkeypatch.setattr(lc, "AUDIT_DIR", tmp_path)
    name = "row1255-test-api"
    logging.getLogger(name).handlers.clear()
    try:
        lc.setup_logging(name, "api.log")
        assert MARK in (tmp_path / "api.log").read_text(encoding="utf-8")
        assert scrub.STATE["done"] is None
    finally:
        for h in list(logging.getLogger(name).handlers):
            h.close()
        logging.getLogger(name).handlers.clear()


def test_the_server_start_rewrites_and_the_logger_keeps_writing(tmp_path: Path, monkeypatch):
    import src.utils.logging_config as lc

    log = tmp_path / "api.log"
    log.write_text(OLD, encoding="utf-8")
    monkeypatch.setattr(lc, "AUDIT_DIR", tmp_path)
    name = "row1255-test-api-serve"
    logging.getLogger(name).handlers.clear()
    try:
        lg = lc.setup_logging(name, "api.log")
        lg.info("logged at import, before the clean-up")
        state = lc.scrub_api_log_for_server(name, "api.log")
        assert state["done"] is True and state["lines"] == 1
        lg.info("logged after the clean-up")
        for h in logging.getLogger(name).handlers:
            h.flush()
        text = log.read_text(encoding="utf-8")
        assert MARK not in text
        assert "logged at import, before the clean-up" in text and "logged after the clean-up" in text
    finally:
        for h in list(logging.getLogger(name).handlers):
            h.close()
        logging.getLogger(name).handlers.clear()


def test_only_the_server_start_path_calls_the_clean_up():
    # Source anchor over all of src: the server's start (src.api.main._serve, and the lifespan for a server started another way)
    # calls it; nothing at module level (import time) and nothing in setup_logging.
    callers = []
    for path in (ROOT / "src").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        owner: dict[int, str] = {}
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(fn):
                    owner.setdefault(id(node), fn.name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                f = node.func
                called = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
                if called in ("scrub_api_logs", "scrub_api_log_for_server"):
                    callers.append((path.relative_to(ROOT).as_posix(), owner.get(id(node), "<module>"), called))
    assert sorted(set(callers)) == [
        ("src/api/main.py", "_serve", "scrub_api_log_for_server"),
        ("src/api/main.py", "lifespan", "scrub_api_log_for_server"),
        ("src/utils/logging_config.py", "scrub_api_log_for_server", "scrub_api_logs"),
    ]


def test_a_server_started_without_serve_cleans_up_in_the_lifespan(tmp_path: Path, monkeypatch):
    # ``python -m uvicorn src.api.main:app --loop asyncio`` (the encrypted click-through) never runs _serve: the lifespan does it,
    # once per process (STATE["done"] is None until something ran it).
    from fastapi.testclient import TestClient

    import src.utils.logging_config as lc

    calls: list[int] = []
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")
    monkeypatch.setattr(lc, "scrub_api_log_for_server", lambda *a, **k: calls.append(1) or scrub.STATE)
    from src.api.main import app

    with TestClient(app, base_url="http://127.0.0.1:8000"):
        pass
    assert calls == [1]
    scrub.STATE.update(done=True)
    with TestClient(app, base_url="http://127.0.0.1:8000"):
        pass
    assert calls == [1], "a process whose start already cleaned up never does it again"


def test_a_new_line_with_a_negative_limit_or_offset_is_never_rewritten(tmp_path: Path):
    # /api/articles?limit=-1 logs before validation; the new shape with a signed number carries no text.
    body = (
        "2026-12-22 10:00:00 - api - INFO - Search request: length=0, kind=none, limit=-1, offset=-5\n"
        "2026-12-22 10:00:01 - api - INFO - Search request: length=3, kind=words, limit=20, offset=-1\n"
    )
    (tmp_path / "api.log").write_text(body, encoding="utf-8")
    state = scrub_api_logs(tmp_path)
    assert state["lines"] == 0 and (tmp_path / "api.log").read_text(encoding="utf-8") == body
