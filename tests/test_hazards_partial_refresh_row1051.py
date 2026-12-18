"""Row 1051 (audit D3-8): a hazards refresh where SOME feeds failed keeps the previous values of the failed feeds, dated, and names them.

Before, the feeds that answered replaced the whole snapshot, so a failed feed's events vanished from Home's alerts and the map until the
next good refresh, with nothing saying so. Both savers are covered: the scheduled pass (``auto_snapshot_due``) and the manual refresh
(``POST /api/signals/hazards/snapshot?refresh=1``). No network: the relay is a seam, and the snapshot lives in a temporary folder.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _rec(source: str, rid: str, time: str = "2026-12-01T00:00:00Z") -> dict:
    return {"source": source, "id": rid, "type": "earthquake" if source == "usgs" else "flood", "severity": "info",
            "title": rid, "lat": 1.0, "lon": 2.0, "place": "x", "time": time, "url": f"https://{source}.example/{rid}"}


@pytest.fixture()
def snap(tmp_path, monkeypatch):
    from src.hazards import store
    from src.ingest import clear_kill_switch

    clear_kill_switch()
    path = tmp_path / "hazards_snapshot.json"
    monkeypatch.setattr(store, "_snapshot_path", lambda: path)
    store.save_snapshot([_rec("usgs", "us-old"), _rec("gdacs", "gd-old")], now=T0)
    return store


def _ids(store) -> list[str]:
    return sorted(r["id"] for r in store.load_snapshot(max_age_hours=10**9)["records"])


def test_the_scheduled_pass_keeps_a_failed_feeds_earlier_records_and_names_it(snap):
    from src.hazards import track

    later = T0 + timedelta(hours=7)
    out = track.auto_snapshot_due(None, now=later, fetch_fn=lambda: ([_rec("usgs", "us-new")], ["gdacs: TimeoutError: read timed out"]))
    assert _ids(snap) == ["gd-old", "us-new"], out
    assert out["kept_from_previous"] == [{"feed": "gdacs", "count": 1, "fetched_at": T0.isoformat()}]
    loaded = snap.load_snapshot(now=later)
    assert loaded["kept_feeds"] == [{"feed": "gdacs", "fetched_at": T0.isoformat(), "count": 1}]
    assert loaded["feeds"]["usgs"] == later.isoformat()


def test_a_second_failure_keeps_the_first_date_not_the_last_save(snap):
    from src.hazards import track

    t1, t2 = T0 + timedelta(hours=7), T0 + timedelta(hours=14)
    track.auto_snapshot_due(None, now=t1, fetch_fn=lambda: ([_rec("usgs", "us-1")], ["gdacs: x"]))
    track.auto_snapshot_due(None, now=t2, fetch_fn=lambda: ([_rec("usgs", "us-2")], ["gdacs: x"]))
    assert _ids(snap) == ["gd-old", "us-2"]
    assert snap.load_snapshot(now=t2)["kept_feeds"] == [{"feed": "gdacs", "fetched_at": T0.isoformat(), "count": 1}]


def test_a_good_refresh_clears_the_named_feed(snap):
    from src.hazards import track

    t1, t2 = T0 + timedelta(hours=7), T0 + timedelta(hours=14)
    track.auto_snapshot_due(None, now=t1, fetch_fn=lambda: ([_rec("usgs", "us-1")], ["gdacs: x"]))
    out = track.auto_snapshot_due(None, now=t2, fetch_fn=lambda: ([_rec("usgs", "us-2"), _rec("gdacs", "gd-2")], []))
    assert _ids(snap) == ["gd-2", "us-2"] and out["kept_from_previous"] == []
    assert snap.load_snapshot(now=t2)["kept_feeds"] == []


def test_a_failed_feed_with_nothing_earlier_is_still_named(tmp_path, monkeypatch):
    from src.hazards import store, track
    from src.ingest import clear_kill_switch

    clear_kill_switch()
    path = tmp_path / "hazards_snapshot.json"
    monkeypatch.setattr(store, "_snapshot_path", lambda: path)
    out = track.auto_snapshot_due(None, now=T0, fetch_fn=lambda: ([_rec("usgs", "us-1")], ["gdacs: x"]))
    assert out["kept_from_previous"] == [{"feed": "gdacs", "count": 0, "fetched_at": None}]
    assert store.load_snapshot(now=T0)["kept_feeds"] == [{"feed": "gdacs", "fetched_at": None, "count": 0}]


def test_an_old_snapshot_without_feed_dates_uses_its_own_save_time(snap):
    """A snapshot written before row 1051 has no per-feed dates; the save time is when its records were fetched."""
    from src.hazards import track

    later = T0 + timedelta(hours=7)
    out = track.auto_snapshot_due(None, now=later, fetch_fn=lambda: ([_rec("usgs", "us-new")], ["gdacs: x"]))
    assert out["kept_from_previous"][0]["fetched_at"] == T0.isoformat()


def test_the_manual_refresh_keeps_and_names_the_failed_feed(snap, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    from src.api import hazards as H
    from src.api.signals import signals_hazards_snapshot
    from src.database.models import Base
    from tests._app_engine import app_sqlite_engine

    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, future=True)()
    monkeypatch.setattr(H, "fetch_hazards", lambda source="all", **_kw: ([_rec("gdacs", "gd-new")], ["usgs: ConnectionError: reset"]))
    out = signals_hazards_snapshot(body=None, refresh=True, db=db)
    assert out["saved"] is True and _ids(snap) == ["gd-new", "us-old"], out
    assert [k["feed"] for k in out["kept_from_previous"]] == ["usgs"]


def test_alerts_and_the_map_name_the_kept_feed(snap):
    from src.api.timemap import _hazard_signals
    from src.hazards import track

    track.auto_snapshot_due(None, now=datetime.now(UTC), fetch_fn=lambda: ([_rec("usgs", "us-new")], ["gdacs: x"]))
    _sigs, failures = _hazard_signals()
    assert any(f.startswith("gdacs failed at the last refresh; its records are from") for f in failures), failures


def test_a_feed_carried_past_the_age_limit_makes_the_snapshot_stale(snap):
    from src.hazards import track

    later = T0 + timedelta(hours=snap.DEFAULT_MAX_AGE_HOURS + 5)
    track.auto_snapshot_due(None, now=later, fetch_fn=lambda: ([_rec("usgs", "us-new")], ["gdacs: x"]))
    loaded = snap.load_snapshot(now=later)
    assert loaded["age_hours"] == 0.0 and loaded["stale"] is True
