"""Row 1255 (audit F-1 on #2758): the start-up rewrite of past search text out of api.log runs only in the server's own
process. A re-analysis worker (spawn/forkserver re-imports ``src.api.main``, which sets up the "api" logger) must never
touch api.log: replacing the live file under the server's open handler would lose every later server line until a restart.
"""

from __future__ import annotations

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


_CHILD = r"""
import multiprocessing, sys
from src.utils.logging_config import setup_logging

def work():
    setup_logging("api")

if __name__ == "__main__":
    ctx = multiprocessing.get_context(sys.argv[1])
    p = ctx.Process(target=work)
    p.start()
    p.join(120)
    sys.exit(p.exitcode)
"""


@pytest.mark.parametrize(
    "method", [m for m in ("spawn", "forkserver", "fork") if m in multiprocessing.get_all_start_methods()]
)
def test_a_worker_process_never_touches_api_log(tmp_path: Path, method: str):
    audit = tmp_path / "audit"
    audit.mkdir()
    log = audit / "api.log"
    log.write_text(OLD, encoding="utf-8")
    before = os.stat(log)
    script = tmp_path / "child.py"
    script.write_text(_CHILD, encoding="utf-8")
    env = dict(os.environ, OO_AUDIT_DIR=str(audit), PYTHONPATH=str(ROOT))
    r = subprocess.run([sys.executable, str(script), method], cwd=ROOT, env=env, capture_output=True, timeout=180)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")[-2000:]
    after = os.stat(log)
    # The same file (never replaced) and its past lines exactly as they were: the worker did not rewrite it.
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    assert log.read_text(encoding="utf-8").startswith(OLD)
    assert not (audit / MARKER_NAME).exists()
    assert not [p.name for p in audit.iterdir() if ".tmp." in p.name]


def test_setup_logging_in_a_child_skips_the_rewrite(tmp_path: Path, monkeypatch):
    import src.utils.logging_config as lc

    (tmp_path / "api.log").write_text(OLD, encoding="utf-8")
    monkeypatch.setattr(lc, "AUDIT_DIR", tmp_path)
    monkeypatch.setattr(lc.multiprocessing, "parent_process", lambda: object())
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


def test_the_server_process_still_rewrites(tmp_path: Path, monkeypatch):
    import src.utils.logging_config as lc

    assert multiprocessing.parent_process() is None
    (tmp_path / "api.log").write_text(OLD, encoding="utf-8")
    monkeypatch.setattr(lc, "AUDIT_DIR", tmp_path)
    name = "row1255-test-api-main"
    logging.getLogger(name).handlers.clear()
    try:
        lc.setup_logging(name, "api.log")
        assert MARK not in (tmp_path / "api.log").read_text(encoding="utf-8")
    finally:
        for h in list(logging.getLogger(name).handlers):
            h.close()
        logging.getLogger(name).handlers.clear()


def test_a_new_line_with_a_negative_limit_or_offset_is_never_rewritten(tmp_path: Path):
    # /api/articles?limit=-1 logs before validation; the new shape with a signed number carries no text.
    body = (
        "2026-12-22 10:00:00 - api - INFO - Search request: length=0, kind=none, limit=-1, offset=-5\n"
        "2026-12-22 10:00:01 - api - INFO - Search request: length=3, kind=words, limit=20, offset=-1\n"
    )
    (tmp_path / "api.log").write_text(body, encoding="utf-8")
    state = scrub_api_logs(tmp_path)
    assert state["lines"] == 0 and (tmp_path / "api.log").read_text(encoding="utf-8") == body
