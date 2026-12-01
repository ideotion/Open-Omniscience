"""Row 566 (R886): a speed figure states the store's condition, and a bench refuses a store it must not measure.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from src.analytics import bulk_build as bb
from src.database.models import Base
from src.testing.bench_store import (
    IMPORT_WINDOW_LABEL,
    BenchStoreRefused,
    other_writers,
    require_measurable,
    store_condition,
    store_line,
)
from tests._app_engine import app_sqlite_engine

ROOT = Path(__file__).resolve().parents[1]


def _store(tmp_path, *, open_window: bool):
    db = tmp_path / "open_omniscience.db"
    eng = app_sqlite_engine(db)
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng, future=True)()
    if open_window:
        bb.open_window(s, keep=bb.DRAIN_KEEP, reason="test")
    return eng, s, db


def test_a_healed_store_passes_and_says_so(tmp_path):
    eng, s, db = _store(tmp_path, open_window=False)
    cond = require_measurable(store_condition(s, db, text_kind="synthetic"))
    assert cond["window"] == "closed" and cond["indexes_present"] == cond["indexes_expected"] > 0
    assert cond["label"] == "healed" and cond["encrypted"] is False
    line = store_line(cond)
    assert "synthetic text" in line and "plaintext" in line and "window closed" in line and str(tmp_path) not in line
    s.close()
    eng.dispose()


def test_an_open_window_with_absent_indexes_is_refused_naming_both(tmp_path):
    eng, s, db = _store(tmp_path, open_window=True)
    cond = store_condition(s, db, text_kind="real")
    assert cond["window"] == "open" and cond["indexes_present"] < cond["indexes_expected"]
    with pytest.raises(BenchStoreRefused) as ei:
        require_measurable(cond)
    msg = str(ei.value)
    assert "droppable keyword indexes are absent" in msg and "bulk-build window is open" in msg
    s.close()
    eng.dispose()


def test_an_open_window_with_every_index_present_is_still_refused(tmp_path):
    eng, s, db = _store(tmp_path, open_window=False)
    s.execute(text("INSERT INTO derived_meta (key, value) VALUES (:k, :v)"), {"k": bb.BULK_BUILD_KEY, "v": "2026-11-30T00:00:00+00:00\n"})
    s.commit()
    with pytest.raises(BenchStoreRefused, match="window is open"):
        require_measurable(store_condition(s, db, text_kind="real"))
    s.close()
    eng.dispose()


def test_the_import_window_label_lets_it_through_and_the_line_carries_it(tmp_path):
    eng, s, db = _store(tmp_path, open_window=True)
    cond = require_measurable(store_condition(s, db, text_kind="synthetic"), import_window=True)
    assert cond["label"] == IMPORT_WINDOW_LABEL
    assert "IMPORT-WINDOW STATE" in store_line(cond) and "window open since" in store_line(cond)
    s.close()
    eng.dispose()


def test_unstated_text_is_refused_even_on_a_healed_store(tmp_path):
    eng, s, db = _store(tmp_path, open_window=False)
    with pytest.raises(BenchStoreRefused, match="text is not stated"):
        require_measurable(store_condition(s, db, text_kind=None), import_window=True)
    s.close()
    eng.dispose()


def test_another_writer_is_refused(tmp_path):
    cond = {"articles": 1, "indexes_expected": 2, "indexes_present": 2, "window": "closed", "window_since": None,
            "text": "real", "encrypted": True, "writers": 1}
    with pytest.raises(BenchStoreRefused, match="other process"):
        require_measurable(cond, import_window=True)


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="reads /proc")
def test_other_writers_counts_a_process_holding_the_file(tmp_path):
    db = tmp_path / "x.db"
    db.write_bytes(b"x")
    assert other_writers(db) == 0
    p = subprocess.Popen(
        [sys.executable, "-c", "import sys,time; f=open(sys.argv[1],'rb'); print('ok',flush=True); time.sleep(30)", str(db)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert p.stdout.readline().strip() == "ok"
        assert other_writers(db) == 1
    finally:
        p.kill()
        p.wait()


def test_the_scale_bench_refuses_before_measuring(tmp_path):
    eng, s, db = _store(tmp_path, open_window=True)
    s.close()
    eng.dispose()
    env = {**os.environ, "OO_DB_PLAINTEXT": "1", "PYTHONPATH": str(ROOT)}
    env.pop("OO_DB_PASSPHRASE", None)
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts/run_scale_bench.py"), "--corpus", str(tmp_path), "--phases", "endpoints", "--text", "synthetic"],
        capture_output=True, text=True, env=env, timeout=300,
    )
    assert r.returncode == 3, r.stderr[-2000:]
    assert "refused:" in r.stderr and "window is open" in r.stderr
    assert "STORE:" not in r.stdout
