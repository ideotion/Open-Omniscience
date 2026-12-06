"""Row 794: every 429 the app answers says how long to wait, or is listed here with the reason it cannot.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A report-only review (2026-12-05) said the rate limiter's 429 carries no ``Retry-After``. Checked in the code first: it
has carried one since the 2026-09-08 fix (``rate_limit_exceeded_handler`` in ``src/api/main.py`` reads the failed limit's
own window; ``tests/test_sources_route_and_compression.py`` pins the header, and the page's ``api()`` honours it,
``tests/api_honest_failure_node_test.js``). What was not pinned: that the VALUE is the caller's real remaining wait, and
that a 429 added later cannot leave the header out. Both are here.
"""

from __future__ import annotations

import ast
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from src.api.main import app
from src.api.ratelimit import limiter
from src.database.models import Base
from src.database.session import get_db
from tests._app_engine import app_sqlite_engine

_SRC = Path(__file__).resolve().parents[1] / "src"

#: 429 answers with NO ``Retry-After``, each with the reason no figure would be true. (file under src/, function)
_NO_FIGURE = {
    ("api/database.py", "_claim_backup_slot"):
        "another corpus snapshot is being made or downloaded: it lasts as long as the corpus is large and the reader is "
        "slow, which the refusing request cannot know; a number here would make the page retry on a guess",
}


def _functions_answering_429() -> dict[tuple[str, str], str]:
    """``(file, function) -> the function's source`` for every call in ``src/`` that passes ``status_code=429``."""
    found: dict[tuple[str, str], str] = {}
    for path in sorted(_SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "429" not in text:
            continue
        tree = ast.parse(text)
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and any(
                    kw.arg == "status_code" and isinstance(kw.value, ast.Constant) and kw.value.value == 429
                    for kw in node.keywords
                ):
                    found[(path.relative_to(_SRC).as_posix(), fn.name)] = ast.get_source_segment(text, fn) or ""
    return found


def test_every_429_carries_retry_after_or_is_listed_with_a_reason():
    found = _functions_answering_429()
    assert len(found) >= 5, f"the sweep found only {sorted(found)}: it has stopped seeing the 429 answers"
    without = {key for key, source in found.items() if '"Retry-After"' not in source}
    assert without == set(_NO_FIGURE), (
        "a 429 without Retry-After that is not listed (add the header, with the real wait when it is known), "
        f"or a listed one that now has it (drop it from the list): {sorted(without ^ set(_NO_FIGURE))}"
    )


@pytest.fixture()
def client(tmp_path):
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, future=True)

    def _db():
        db = sessions()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    limiter.reset()
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    limiter.reset()


def test_the_limiters_retry_after_is_the_real_remaining_wait(client):
    """A caller that is not this machine gets 100 an hour on ``/api/sources``. The 101st call, made seconds into the
    window, must be told about an hour less those seconds: the window's own end, not a constant and not zero."""
    started = time.time()
    last = None
    for _ in range(101):
        last = client.get("/api/sources?limit=1")
        if last.status_code == 429:
            break
    assert last is not None and last.status_code == 429
    elapsed = time.time() - started
    seconds = int(last.headers["retry-after"])
    assert 3600 - elapsed - 2 <= seconds <= 3601, f"Retry-After {seconds} s, {elapsed:.1f} s into a one-hour window"

    again = client.get("/api/sources?limit=1")
    assert again.status_code == 429
    assert int(again.headers["retry-after"]) <= seconds, "the wait must count down with the window, never grow"
