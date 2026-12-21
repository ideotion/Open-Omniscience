"""Row 1237 (R1111): search and export requests log the query's length and kind only, never its text, and the api log
files older versions wrote are rewritten once, at the first start after the update, without the query text."""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path

import pytest

from src.utils import log_query_scrub as scrub
from src.utils.log_query_scrub import MARKER_NAME, query_shape, scrub_api_logs

MARK = "zebrafinch-hidden-77"
OLD = (
    "2026-12-01 10:00:00 - api - INFO - Application starting\n"
    f"2026-12-01 10:00:01 - api - INFO - Search request: query={MARK} climate, source=None, limit=20, offset=0\n"
    "2026-12-01 10:00:02 - api - WARNING - something unrelated\n"
    f"2026-12-01 10:00:03 - api - INFO - Search request: query=first line {MARK}\n"
    f"second line of the same query {MARK}\n"
    "third, source=None, limit=20, offset=0\n"
    f"2026-12-01 10:00:04 - api - INFO - Export request: format=csv, query={MARK}, source=None\n"
    "2026-12-01 10:00:05 - api - ERROR - kept as it was\n"
    "Traceback (most recent call last):\n"
    "  kept frame line\n"
)


@pytest.fixture(autouse=True)
def _fresh_state():
    scrub.STATE.update(done=None, files=0, rewritten=0, lines=0, left=[])
    yield
    scrub.STATE.update(done=None, files=0, rewritten=0, lines=0, left=[])


def test_query_shape_never_carries_the_text():
    for q in (MARK, f'"{MARK}" AND x', f"{MARK} -y", None, "", "   "):
        shape = query_shape(q)
        assert MARK not in shape
        assert shape.startswith(f"length={len(q or '')}, kind=")
    assert query_shape("a b").endswith("kind=words")
    assert query_shape('"a b"').endswith("kind=advanced")
    assert query_shape("a -b").endswith("kind=advanced")
    assert query_shape(None).endswith("kind=none")
    assert query_shape("cats or dogs").endswith("kind=advanced")  # the parser reads operators in any case
    assert query_shape("-5 degrees").endswith("kind=words")  # a minus before a digit is not NOT
    assert query_shape("x (-y)").endswith("kind=advanced")


def test_rewrite_removes_query_text_and_keeps_every_other_line(tmp_path: Path):
    log = tmp_path / "api.log"
    log.write_text(OLD, encoding="utf-8")
    state = scrub_api_logs(tmp_path)
    text = log.read_text(encoding="utf-8")
    assert MARK not in text
    assert "second line of the same query" not in text and "third, source=None" not in text
    lines = text.splitlines()
    assert lines == [
        "2026-12-01 10:00:00 - api - INFO - Application starting",
        "2026-12-01 10:00:01 - api - INFO - Search request: query removed (row 1237)",
        "2026-12-01 10:00:02 - api - WARNING - something unrelated",
        "2026-12-01 10:00:03 - api - INFO - Search request: query removed (row 1237)",
        "2026-12-01 10:00:04 - api - INFO - Export request: query removed (row 1237)",
        "2026-12-01 10:00:05 - api - ERROR - kept as it was",
        "Traceback (most recent call last):",
        "  kept frame line",
    ]
    assert state == {"done": True, "files": 1, "rewritten": 1, "lines": 3, "left": []}
    marker = json.loads((tmp_path / MARKER_NAME).read_text())
    assert marker["request_lines"] == 3 and MARK not in json.dumps(marker)


def test_rotated_files_are_rewritten_and_others_left_alone(tmp_path: Path):
    for name in ("api.log", "api.log.1", "api.log.5"):
        (tmp_path / name).write_text(OLD, encoding="utf-8")
    other = tmp_path / "duckduckgo.log"
    other.write_text(OLD, encoding="utf-8")
    state = scrub_api_logs(tmp_path)
    for name in ("api.log", "api.log.1", "api.log.5"):
        assert MARK not in (tmp_path / name).read_text(encoding="utf-8")
    assert other.read_text(encoding="utf-8") == OLD  # only the api log's lines were named by R1111
    assert state["rewritten"] == 3 and state["lines"] == 9


def test_a_file_without_query_lines_is_byte_for_byte_unchanged(tmp_path: Path):
    log = tmp_path / "api.log"
    body = b"2026-12-01 10:00:00 - api - INFO - Application starting\r\nno stamp line\n"
    log.write_bytes(body)
    before = log.stat().st_mtime_ns
    scrub_api_logs(tmp_path)
    assert log.read_bytes() == body and log.stat().st_mtime_ns == before


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_the_file_keeps_its_permissions(tmp_path: Path):
    log = tmp_path / "api.log"
    log.write_text(OLD, encoding="utf-8")
    os.chmod(log, 0o640)
    scrub_api_logs(tmp_path)
    assert stat.S_IMODE(log.stat().st_mode) == 0o640


def test_later_starts_read_only_changed_files_and_catch_a_downgrade(tmp_path: Path):
    (tmp_path / "api.log").write_text(OLD, encoding="utf-8")
    (tmp_path / "api.log.1").write_text(OLD, encoding="utf-8")
    scrub_api_logs(tmp_path)
    marker = tmp_path / MARKER_NAME
    t = marker.stat().st_mtime
    os.utime(tmp_path / "api.log.1", (t - 100, t - 100))
    os.utime(tmp_path / "api.log", (t + 50, t + 50))  # the running app appended to it
    state = scrub_api_logs(tmp_path)
    assert state["done"] is True and state["files"] == 1 and state["rewritten"] == 0  # only api.log (changed since) is read
    (tmp_path / "api.log").write_text(OLD, encoding="utf-8")  # an older version ran again and wrote query lines
    os.utime(tmp_path / "api.log", (t + 100, t + 100))
    state = scrub_api_logs(tmp_path)
    assert state["rewritten"] == 1 and MARK not in (tmp_path / "api.log").read_text(encoding="utf-8")


def test_new_format_lines_are_never_rewritten(tmp_path: Path):
    body = (
        "2026-12-22 10:00:00 - api - INFO - Search request: length=5, kind=words, limit=20, offset=0\n"
        "2026-12-22 10:00:01 - api - INFO - Export request: format=csv, length=5, kind=words\n"
    )
    (tmp_path / "api.log").write_text(body, encoding="utf-8")
    state = scrub_api_logs(tmp_path)
    assert state["lines"] == 0 and (tmp_path / "api.log").read_text(encoding="utf-8") == body


def test_lone_carriage_return_and_date_shaped_spillover(tmp_path: Path):
    log = tmp_path / "api.log"
    log.write_bytes(
        b"2026-12-01 10:00:01 - api - INFO - Search request: query=a\r" + MARK.encode() + b", source=None\n"
        b"2026-12-01 10:00:02 - api - INFO - next record\n"
        b"2026-12-01 10:00:03 - api - INFO - Search request: query=x\n"
        b"2026-01-01 00:00:00 - " + MARK.encode() + b", source=None\n"
        b"2026-12-01 10:00:04 - api - INFO - last\n"
    )
    scrub_api_logs(tmp_path)
    assert log.read_bytes() == (
        b"2026-12-01 10:00:01 - api - INFO - Search request: query removed (row 1237)\n"
        b"2026-12-01 10:00:02 - api - INFO - next record\n"
        b"2026-12-01 10:00:03 - api - INFO - Search request: query removed (row 1237)\n"
        b"2026-12-01 10:00:04 - api - INFO - last\n"
    )


def test_old_rate_limit_lines_lose_their_query_string(tmp_path: Path):
    log = tmp_path / "api.log"
    log.write_text(
        f"2026-08-01 10:00:00 - api - WARNING - Rate limit exceeded for 127.0.0.1: http://127.0.0.1:8000/api/articles?query={MARK}&limit=20\n"
        "2026-08-01 10:00:01 - api - WARNING - Rate limit exceeded for 127.0.0.1: http://127.0.0.1:8000/api/stats\n",
        encoding="utf-8",
    )
    state = scrub_api_logs(tmp_path)
    assert log.read_text(encoding="utf-8").splitlines() == [
        "2026-08-01 10:00:00 - api - WARNING - Rate limit exceeded for 127.0.0.1: http://127.0.0.1:8000/api/articles?(query removed, row 1237)",
        "2026-08-01 10:00:01 - api - WARNING - Rate limit exceeded for 127.0.0.1: http://127.0.0.1:8000/api/stats",
    ]
    assert state["lines"] == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX links")
def test_links_and_second_names_are_named_never_claimed(tmp_path: Path):
    real = tmp_path / "elsewhere.log"
    real.write_text(OLD, encoding="utf-8")
    (tmp_path / "api.log").symlink_to(real)
    os.link(real, tmp_path / "api.log.1")
    state = scrub_api_logs(tmp_path)
    assert state["done"] is False and sorted(state["left"]) == ["api.log", "api.log.1"]
    assert not (tmp_path / MARKER_NAME).exists()
    assert real.read_text(encoding="utf-8") == OLD  # never followed


def test_a_folder_that_cannot_be_listed_is_not_done(tmp_path: Path, monkeypatch):
    def refuse(self):
        raise PermissionError("no listing")

    monkeypatch.setattr(Path, "iterdir", refuse)
    state = scrub_api_logs(tmp_path)
    assert state["done"] is False and state["left"] and not (tmp_path / MARKER_NAME).exists()


def test_a_file_that_cannot_be_rewritten_is_named_and_not_claimed(tmp_path: Path, monkeypatch):
    (tmp_path / "api.log").write_text(OLD, encoding="utf-8")
    (tmp_path / "api.log.1").write_text(OLD, encoding="utf-8")
    import src.safety.file_lock as fl

    real = fl.atomic_replace

    def failing(path, data, **kw):
        if Path(path).name == "api.log.1":
            raise OSError("read-only")
        return real(path, data, **kw)

    monkeypatch.setattr(fl, "atomic_replace", failing)
    state = scrub_api_logs(tmp_path)
    assert state["done"] is False and state["left"] == ["api.log.1"]
    assert not (tmp_path / MARKER_NAME).exists()  # the next start tries again
    assert MARK not in (tmp_path / "api.log").read_text(encoding="utf-8")
    monkeypatch.setattr(fl, "atomic_replace", real)
    state = scrub_api_logs(tmp_path)
    assert state["done"] is True and (tmp_path / MARKER_NAME).exists()
    assert MARK not in (tmp_path / "api.log.1").read_text(encoding="utf-8")


def test_setup_logging_rewrites_the_old_lines(tmp_path: Path, monkeypatch):
    import src.utils.logging_config as lc

    (tmp_path / "api.log").write_text(OLD, encoding="utf-8")
    monkeypatch.setattr(lc, "AUDIT_DIR", tmp_path)
    name = "row1237-test-api"
    logging.getLogger(name).handlers.clear()
    try:
        lg = lc.setup_logging(name, "api.log")
        assert MARK not in (tmp_path / "api.log").read_text(encoding="utf-8")
        lg.info("after")
    finally:
        for h in list(logging.getLogger(name).handlers):
            h.close()
        logging.getLogger(name).handlers.clear()


def test_health_names_files_left(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.main import app

    scrub.STATE.update(done=False, left=["api.log.2"])
    with TestClient(app) as client:
        body = client.get("/api/health").json()
    assert body.get("api_log_query_text_left") == ["api.log.2"]


def test_request_log_lines_carry_no_query_text():
    src = (Path(__file__).resolve().parents[1] / "src" / "api" / "main.py").read_text(encoding="utf-8")
    assert "Search request: query={query}" not in src
    assert "query={query}, source={source}" not in src
    assert src.count("query_shape(query)") >= 2


def test_setup_logging_warns_when_a_file_is_left(tmp_path: Path, monkeypatch, caplog):
    import src.utils.logging_config as lc

    def left(folder, base="api.log"):
        scrub.STATE.update(done=False, left=["api.log.3"])
        return scrub.STATE

    monkeypatch.setattr(lc, "AUDIT_DIR", tmp_path)
    monkeypatch.setattr(scrub, "scrub_api_logs", left)
    name = "row1237-test-api-warn"
    logging.getLogger(name).handlers.clear()
    try:
        with caplog.at_level(logging.WARNING, logger=name):
            lc.setup_logging(name, "api.log")
        assert any("could not be removed from 1 api log file" in r.getMessage() for r in caplog.records)
    finally:
        for h in list(logging.getLogger(name).handlers):
            h.close()
        logging.getLogger(name).handlers.clear()
