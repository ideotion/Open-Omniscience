"""The task manager's Coverage tab can be opened and draws the collector's own figures (row 1468)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def test_pressing_the_tab_reads_and_draws_the_coverage():
    proc = subprocess.run(["node", str(_ROOT / "tests" / "tm_coverage_node_test.js")], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    assert proc.returncode == 0 and "tm_coverage_node_test.js: OK" in proc.stdout, proc.stdout + proc.stderr


def test_its_method_and_caveat_are_said_in_every_language():
    from sqlalchemy.orm import sessionmaker

    from src.database.models import Base
    from src.scheduler.coverage import tag_coverage
    from tests._app_engine import app_sqlite_engine

    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, future=True)() as db:
        out = tag_coverage(db)
    for loc in sorted((_ROOT / "src/static/locales").glob("*.json")):
        d = json.loads(loc.read_text(encoding="utf-8"))
        for s in (out["method"], out["caveat"]):
            assert s in d and (loc.stem == "en" or d[s] != s), (loc.stem, s[:40])
