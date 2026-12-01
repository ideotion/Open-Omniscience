"""Row 502: the Home Alerts info tier counts every space-time convergence the scan found.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``compute_alerts`` lists at most ``convergence_limit`` clusters, and the tier count used to be the length of that
capped list, so the "Info" pill and the briefing card stopped at five. The scan already reports ``clusters_total``;
the count and the card now use it, and only the list stays capped. The strip half runs as real code in
``alert_convergence_total_node_test.js``, which this file drives.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from src.analytics import convergence
from src.analytics.alerts import compute_alerts
from src.database.models import Base
from tests._app_engine import app_sqlite_engine

_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def session():
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, future=True)()


def _clusters(listed: int, total: int):
    def fake(_session, *, limit, **_kw):
        rows = [
            {"place": f"P{i}", "place_country": "fr", "distinct_sources": 2, "n_articles": 3,
             "window_start": "2026-11-01", "window_end": "2026-11-08", "article_ids": [100 + i]}
            for i in range(min(listed, limit))
        ]
        return {"clusters": rows, "clusters_total": total}
    return fake


def _snapshot(records=()):
    return {"records": list(records), "saved_at": "2026-11-29T00:00:00+00:00", "age_hours": 1.0,
            "stale": False, "available": True}


def test_info_count_is_the_scan_total_and_the_list_stays_capped(session, monkeypatch):
    monkeypatch.setattr(convergence, "find_convergences", _clusters(9, 9))
    out = compute_alerts(session, snapshot=_snapshot(), convergence_limit=5)
    info = out["tiers"]["info"]
    assert len(info["convergences"]) == 5
    assert info["convergences_total"] == 9
    assert info["count"] == 9
    assert out["sources_used"]["convergences"] == 9
    assert out["total"] == 9


def test_total_is_never_below_what_is_listed(session, monkeypatch):
    # A scan that reports a smaller (or no) total cannot make the count smaller than the list beside it.
    monkeypatch.setattr(convergence, "find_convergences", _clusters(3, 0))
    out = compute_alerts(session, snapshot=_snapshot())
    assert out["tiers"]["info"]["convergences_total"] == 3
    assert out["tiers"]["info"]["count"] == 3


def test_other_tiers_carry_no_convergences(session, monkeypatch):
    monkeypatch.setattr(convergence, "find_convergences", _clusters(9, 9))
    out = compute_alerts(session, snapshot=_snapshot())
    for tier in ("urgent", "watch"):
        assert out["tiers"][tier]["convergences_total"] == 0


def test_briefing_card_counts_the_total(session, monkeypatch, tmp_path):
    from src.briefing.producers import severity_alerts
    from src.hazards.store import save_snapshot

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    save_snapshot([{"source": "gdacs", "severity": "info", "type": "wildfire", "title": "Green", "url": "https://gdacs.org/1"}])
    monkeypatch.setattr(convergence, "find_convergences", _clusters(9, 9))
    info = {c.signal["tier"]: c for c in severity_alerts(session)}["info"]
    assert info.signal["convergences"] == 9
    assert info.signal["value"] == 10  # one hazard + nine convergences
    assert info.n == 10


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_strip_names_the_convergences_it_does_not_list():
    out = subprocess.run(  # noqa: S603
        ["node", str(_ROOT / "tests" / "alert_convergence_total_node_test.js")],  # noqa: S607
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
    )
    assert out.returncode == 0, out.stdout + out.stderr
