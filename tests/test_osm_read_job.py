"""Row 1365: the job behind "Read into the map" and "Download and read" (``src/osm/read_job.py``), its routes and its rows.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import ast
import json
import threading
import time
from pathlib import Path

import pytest
import sqlalchemy as sa

from src.jobs import background as bg
from src.osm import block_read as B
from src.osm import read_job as J
from src.osm import update_job as U
from src.osm.lane_models import OsmCountry, OsmObject
from src.versioned import store
from tests import _osm_lane_helpers
from tests._osm_lane_helpers import generator

G = generator()
osm_lane_dir = _osm_lane_helpers.osm_lane_dir
SEQ = (1735689600, 100)


@pytest.fixture
def lane(osm_lane_dir, monkeypatch):
    """The fixture country's extract as a finished download of its region, small pieces, and settings kept in memory."""
    from src.config import app_settings as AS

    J._reset_for_tests()
    U._reset_for_tests()
    monkeypatch.setattr(B, "PIECE_BYTES", 1)
    kept = AS.AppSettings()
    monkeypatch.setattr(AS, "load_settings", lambda **kw: kept)
    monkeypatch.setattr(AS, "save_settings", lambda updates, **kw: [setattr(kept, k, v) for k, v in updates.items()] and kept)
    from src.osm import picker

    monkeypatch.setattr(picker, "extract_for", lambda cc: ("fixture", None) if cc in ("zz", "yy") else (None, "none"))
    disk: dict[str, Path] = {}

    class Manager:
        def list(self):
            return [{"key": k, "status": "done", "dest": str(p)} for k, p in disk.items()]

    from src.geo import osm_downloads

    monkeypatch.setattr(osm_downloads, "get_manager", lambda: Manager())
    path = osm_lane_dir / "fixture-latest.osm.pbf"
    path.write_bytes(G.build_in_blocks(replication=SEQ))
    disk["fixture"] = path
    yield disk
    for a in list(J._JOBS):
        J.stop(a)
    bg.get_job(J.KIND).join(20)
    J._reset_for_tests()


def _wait(alpha3="ZZZ", timeout=60.0) -> dict:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        rec = next((r for r in J.jobs() if r["alpha3"] == alpha3), None)
        if rec is not None and rec["state"] == "done":
            bg.get_job(J.KIND).join(10)
            return rec
        time.sleep(0.02)
    raise AssertionError(f"the read did not end: {J.jobs()}")


def _n() -> int:
    with store.lane_session("osm") as s:
        return s.query(OsmObject).count()


def _row() -> OsmCountry | None:
    with store.lane_session("osm") as s:
        row = s.query(OsmCountry).filter_by(alpha3="ZZZ").one_or_none()
        if row is not None:
            s.expunge(row)
        return row


@pytest.fixture
def held(monkeypatch):
    """The read waits, half way, until the test lets it go."""
    go, there = threading.Event(), threading.Event()
    real, n = B._commit_piece, [0]

    def slow(*a, **kw):
        real(*a, **kw)
        n[0] += 1
        if n[0] == 3:
            there.set()
            go.wait(30)

    monkeypatch.setattr(B, "_commit_piece", slow)
    yield there, go
    go.set()


# --------------------------------------------------------------------------- #
#  the two buttons
# --------------------------------------------------------------------------- #
def test_a_country_is_read_from_the_file_on_disk(lane):
    first = J.request_read("ZZ")
    assert first["started"] and first["state"] in ("queued", "running", "done")
    rec = _wait()
    assert rec["outcome"] == "read" and rec["sentence"] == "Read into the map."
    assert _n() == 10 and _row().status == "complete"


def test_without_a_finished_download_it_is_refused_by_name(lane):
    lane.clear()
    with pytest.raises(J.ReadNotStarted) as e:
        J.request_read("ZZ")
    assert e.value.kind == "no-file" and J.jobs() == []


def test_a_download_that_ends_reads_what_was_asked_for_and_nothing_else(lane):
    path = lane.pop("fixture")
    assert J.request_after_download("ZZ", buildings=False)["state"] == "waiting"
    assert J.waits_for_download("zz") and J.jobs() == []
    assert J.note_download_done("another-region") == []
    lane["fixture"] = path
    assert J.note_download_done("fixture") == ["zz"]
    assert _wait()["outcome"] == "read"
    assert not J.waits_for_download("zz"), "the wish outlived the read, so the next download would read again unasked"
    assert _n() == 9, "the tick taken off beside the button was not used"
    assert J.note_download_done("fixture") == [], "a download read a country nobody asked for"


def test_download_and_read_reads_at_once_when_the_file_is_already_here(lane):
    assert J.request_after_download("ZZ")["started"]
    assert _wait()["outcome"] == "read"


def test_the_download_manager_tells_the_job_once_a_file_is_whole(tmp_path):
    from src.geo.osm_downloads import OsmDownloadManager

    class Resp:
        status_code = 200
        headers = {"Content-Length": "4"}

        def raise_for_status(self):
            pass

        def iter_content(self, n):
            yield b"abcd"

    told: list[str] = []
    m = OsmDownloadManager(base_dir=tmp_path, http_get=lambda *a, **k: Resp(), on_done=told.append)
    m.start("europe")
    m._threads["europe"].join(10)
    assert told == ["europe"]


# --------------------------------------------------------------------------- #
#  stop, go on, remove
# --------------------------------------------------------------------------- #
def test_stop_keeps_the_place_and_reading_goes_on(lane, held):
    there, go = held
    J.request_read("ZZ")
    assert there.wait(30)
    assert J.stop("ZZ") is True
    go.set()
    assert _wait()["outcome"] == "stopped"
    row = _row()
    assert row.status == "ingesting" and 0 < B.percent_read(B.unfinished(row)) < 100
    J.request_read("ZZ")
    assert _wait()["outcome"] == "read" and _n() == 10


def test_an_unfinished_read_can_be_removed_and_a_finished_one_cannot(lane, held):
    there, go = held
    J.request_read("ZZ")
    assert there.wait(30)
    J.stop("ZZ")
    go.set()
    _wait()
    assert _n() > 0
    J.request_clear("ZZ")
    assert _wait()["outcome"] == "removed"
    assert _n() == 0 and _row() is None
    from src.paths import data_dir

    assert list((data_dir() / "osm_work").iterdir()) == []
    J.request_read("ZZ")
    _wait()
    with pytest.raises(J.ReadNotStarted) as e:
        J.request_clear("ZZ")
    assert e.value.kind == "nothing" and _n() == 10


def test_removing_an_unfinished_country_says_so_on_the_one_that_shared_with_it(lane):
    J.request_read("ZZ")
    _wait()
    with store.lane_session("osm") as s:
        s.add(OsmCountry(alpha2="YY", alpha3="YYY", status="complete", counts_json=json.dumps({"poi": 1, "shared": {"ZZZ": {"n": 0, "w": 2, "r": [101]}}})))
        s.execute(sa.text("UPDATE osm_countries SET status = 'failed' WHERE alpha3 = 'ZZZ'"))
    B.clear("ZZZ")
    with store.lane_session("osm") as s:
        other = s.query(OsmCountry).filter_by(alpha3="YYY").one()
        assert B.missing(other) == 3 and json.loads(other.counts_json)["shared"] == {}


def test_an_import_pauses_the_read_and_it_goes_on_by_itself(lane, held, monkeypatch):
    there, go = held
    monkeypatch.setattr(bg, "_an_import_holds", lambda: True)
    J.request_read("ZZ")
    assert there.wait(30)
    threading.Timer(0.3, go.set).start()
    assert J.KIND in bg.pause_jobs_for_import(20)
    rec = J.jobs()[0]
    assert rec["state"] == "queued" and rec["outcome"] is None, rec
    n = _n()
    J.start_if_needed()
    time.sleep(0.3)
    assert _n() == n, "a read started while the import held the machine"
    monkeypatch.setattr(bg, "_an_import_holds", lambda: False)
    bg.resume_jobs_after_import()
    assert _wait()["outcome"] == "read" and _n() == 10


def test_a_cancel_of_the_job_ends_the_whole_queue(lane, held):
    there, go = held
    J.request_read("ZZ")
    assert there.wait(30)
    bg.get_job(J.KIND).cancel()
    go.set()
    assert _wait()["outcome"] == "stopped"
    assert bg.get_job(J.KIND).status()["state"] == "cancelled"


# --------------------------------------------------------------------------- #
#  reading again, and the daily update
# --------------------------------------------------------------------------- #
def test_reading_the_same_file_again_only_builds_a_missing_index(lane, monkeypatch):
    from src.osm import places

    J.request_read("ZZ")
    _wait()
    before = _row().finished_at
    with store.lane_session("osm") as s:
        s.execute(sa.text("DELETE FROM osm_search_indexes"))
    J.request_read("ZZ")
    assert _wait()["outcome"] == "read"
    assert _row().finished_at == before and places.index_state()[0]["indexed"]


def test_a_newer_file_is_a_new_starting_point_and_the_days_between_are_published(lane):
    J.request_read("ZZ")
    _wait()
    lane["fixture"].write_bytes(G.build_in_blocks(replication=(SEQ[0] + 86400 * 5, SEQ[1] + 5)))
    J.request_read("ZZ")
    assert _wait()["outcome"] == "read"
    assert _row().extract_sequence == SEQ[1] + 5
    with store.lane_session("osm") as s:
        gaps = s.execute(sa.text("SELECT reason, from_token, to_token FROM versioned_gaps")).fetchall()
    assert [tuple(g) for g in gaps] == [("retention", "100", "105")]


def test_an_older_file_is_refused_unless_the_choice_changed(lane):
    J.request_read("ZZ")
    _wait()
    with store.lane_session("osm") as s:
        s.execute(sa.text("UPDATE osm_countries SET diff_sequence = 107"))
    with pytest.raises(J.ReadNotStarted) as e:
        J.request_read("ZZ")
    assert e.value.kind == "older"
    J.request_read("ZZ", buildings=False)
    assert _wait()["outcome"] == "read" and _n() == 9


def test_an_update_and_a_read_of_one_country_never_run_together(lane, held):
    there, go = held
    J.request_read("ZZ")
    assert there.wait(30)
    with pytest.raises(U.UpdateRefused) as e:
        U.request_update("ZZ", consent=True, kill_switch=lambda: False)
    assert e.value.kind == "reading"
    go.set()
    _wait()
    wait = threading.Event()

    def run(alpha3, **kw):
        wait.wait(30)
        raise RuntimeError("enough")

    U.request_update("ZZ", consent=True, kill_switch=lambda: False, run=run)
    try:
        with pytest.raises(J.ReadNotStarted) as r:
            J.request_read("ZZ")
        assert r.value.kind == "updating"
    finally:
        wait.set()
        U.wait_idle()


# --------------------------------------------------------------------------- #
#  how it ends
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(("data", "kind"), [
    (G.build_in_blocks(replication=SEQ)[:-7], "file-damaged"),
    (G.build_in_blocks(relations=[G.LANE_RELATIONS[0]]), "not-in-file"),
])
def test_a_file_that_cannot_be_read_ends_with_its_reason(lane, data, kind):
    lane["fixture"].write_bytes(data)
    J.request_read("ZZ")
    rec = _wait()
    assert rec["outcome"] == kind and rec["sentence"] == J.OUTCOME_SENTENCES[kind]


@pytest.mark.parametrize(("data", "kind"), [(b"", "file-damaged"), (b"<html>", "file-damaged"), (G.build_in_blocks(in_order=False), "not-in-order")])
def test_a_file_that_is_no_extract_is_refused_before_a_job_exists(lane, data, kind):
    lane["fixture"].write_bytes(data)
    with pytest.raises(J.ReadNotStarted) as e:
        J.request_read("ZZ")
    assert e.value.kind == kind and J.jobs() == []


def test_a_full_disk_stops_it_and_keeps_the_place(lane, monkeypatch):
    import shutil

    real = shutil.disk_usage
    monkeypatch.setattr(B.read_country, "__kwdefaults__", {**B.read_country.__kwdefaults__, "free_disk": lambda p: 5})
    J.request_read("ZZ")
    assert _wait()["outcome"] == "disk-full"
    monkeypatch.setattr(B.read_country, "__kwdefaults__", {**B.read_country.__kwdefaults__, "free_disk": lambda p: real(p).free})
    J.request_read("ZZ")
    assert _wait()["outcome"] == "read" and _n() == 10


def test_a_disk_without_the_room_a_read_needs_refuses_it_before_it_starts(lane, monkeypatch):
    from src.osm import read_cost

    monkeypatch.setattr(read_cost, "estimate", lambda cc, size, **kw: {"disk_bytes": 1000})
    monkeypatch.setattr(B, "free_where_the_map_is", lambda: B.KEEP_FREE + 999)
    with pytest.raises(J.ReadNotStarted) as exc:
        J.request_read("ZZ")
    assert exc.value.kind == "no-room" and J.jobs() == []
    monkeypatch.setattr(B, "free_where_the_map_is", lambda: B.KEEP_FREE + 1000)
    J.request_read("ZZ")
    assert _wait()["outcome"] == "read"
    # What is read already holds its room: only the floor counts for a second read.
    monkeypatch.setattr(B, "free_where_the_map_is", lambda: B.KEEP_FREE)
    J.request_read("ZZ", buildings=False)
    assert _wait()["outcome"] == "read"


def test_a_read_refused_after_its_download_says_why_and_the_wish_ends(lane, monkeypatch):
    path = lane.pop("fixture")
    J.request_after_download("ZZ")
    lane["fixture"] = path
    monkeypatch.setattr(B, "free_where_the_map_is", lambda: 5)
    assert J.note_download_done("fixture") == [] and not J.waits_for_download("zz")
    (rec,) = J.jobs()
    assert (rec["state"], rec["outcome"], rec["sentence"]) == ("done", "no-room", J.REFUSALS["no-room"])


def test_a_country_read_whose_indexes_are_missing_gets_them_without_its_file(lane, monkeypatch):
    from src.osm.completeness import countries
    from src.osm.places import search_names

    monkeypatch.setattr(B, "free_where_the_map_is", lambda: 1 << 40)
    J.request_read("ZZ")
    _wait()
    with pytest.raises(J.ReadNotStarted) as exc:
        J.request_indexes("ZZ")
    assert exc.value.kind == "ready"
    with store.lane_session("osm") as s:
        s.execute(sa.text("DELETE FROM osm_search_indexes"))
    assert countries()[0]["indexes_missing"] is True
    lane.pop("fixture").unlink()
    monkeypatch.setattr(B, "free_where_the_map_is", lambda: 5)
    J.request_indexes("ZZ")
    assert _wait()["outcome"] == "disk-full" and countries()[0]["indexes_missing"] is True
    monkeypatch.setattr(B, "free_where_the_map_is", lambda: 1 << 40)
    J.request_indexes("ZZ")
    assert _wait()["outcome"] == "read" and countries()[0]["indexes_missing"] is False
    assert search_names("Fixtureville")["total"] == 1


def test_the_days_between_are_published_even_when_the_indexes_are_stopped(lane, monkeypatch):
    from src.osm import places
    from src.osm.lane_work import LaneStopped

    J.request_read("ZZ")
    _wait()
    lane["fixture"].write_bytes(G.build_in_blocks(replication=(SEQ[0] + 86400 * 5, SEQ[1] + 5)))

    def stopped(*a, **kw):
        raise LaneStopped

    monkeypatch.setattr(places, "build_search_index", stopped)
    J.request_read("ZZ")
    assert _wait()["outcome"] == "stopped" and _row().extract_sequence == SEQ[1] + 5
    with store.lane_session("osm") as s:
        gaps = s.execute(sa.text("SELECT reason, from_token, to_token FROM versioned_gaps")).fetchall()
    assert [tuple(g) for g in gaps] == [("retention", "100", "105")]


# --------------------------------------------------------------------------- #
#  the routes and the task manager
# --------------------------------------------------------------------------- #
@pytest.fixture
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.api import osm_lane

    app = FastAPI()
    app.include_router(osm_lane.router)
    return TestClient(app)


def test_the_routes_start_stop_and_tell(lane, client, held):
    there, go = held
    assert client.put("/api/osm/countries/ZZ/buildings", json={"buildings": False}).json()["buildings"] is False
    r = client.post("/api/osm/countries/ZZ/read", json={})
    assert r.status_code == 200 and there.wait(30)
    from src.api.jobs import _background_jobs, _osm_read_jobs, cancel_job

    row = _osm_read_jobs()[0]
    assert row["id"] == "osm-read:ZZZ" and row["state"] == "running" and row["actions"] == ["cancel"]
    assert row["progress"]["unit"] == "bytes" and 0 < row["progress"]["percent"] < 100
    assert not [j for j in _background_jobs() if j["kind"] == J.KIND], "the read shows twice"
    assert cancel_job("osm-read:ZZZ")["cancelled"] == "osm-read:ZZZ"
    go.set()
    _wait()
    assert _osm_read_jobs() == []
    got = client.get("/api/osm/reads").json()["jobs"]
    assert got[0]["outcome"] == "stopped" and not any(k.startswith("_") for k in got[0])
    c = next(c for c in client.get("/api/osm/lane").json()["countries"] if c["alpha3"] == "ZZZ")
    assert c["unfinished"] is True and 0 < c["percent_read"] < 100 and "read" not in (c["blob"] or {})
    assert client.post("/api/osm/countries/ZZ/read/clear").status_code == 200
    _wait()
    assert client.get("/api/osm/lane").json()["countries"] == []
    assert client.post("/api/osm/countries/ZZ/read/clear").status_code == 409
    assert client.post("/api/osm/countries/!!/read", json={}).status_code == 400
    lane.clear()
    r = client.post("/api/osm/countries/ZZ/read", json={})
    assert r.status_code == 409 and r.json()["detail"] == J.REFUSALS["no-file"]
    assert client.post("/api/osm/countries/ZZ/read", json={"after_download": True}).json()["state"] == "waiting"
    assert client.post("/api/osm/countries/ZZ/read/stop").json() == {"stopped": True}
    assert not J.waits_for_download("zz")


def test_nothing_here_reaches_the_network_or_starts_with_the_app():
    root = Path(__file__).resolve().parents[1]
    for name in ("read_job", "block_read", "block_child", "read_cost", "lane_work"):
        tree = ast.parse((root / "src" / "osm" / f"{name}.py").read_text(encoding="utf-8"))
        names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        # The reader process imports ``socket`` for one purpose: to take it away from itself (``block_child.guard``).
        assert not names & ({"requests", "httpx", "urllib", "http", "aiohttp"} | (set() if name == "block_child" else {"socket"})), name
    main = (root / "src" / "api" / "main.py").read_text(encoding="utf-8")
    assert "read_job" not in main, "reading an extract starts with the app"


def test_the_page_asked_while_the_store_is_being_made_lists_no_country(osm_lane_dir):
    """The file exists a moment before its tables do; the page that asks then answered 500 (seen in the browser)."""
    from src.osm.completeness import countries

    store.create_lane("osm")
    with store.lane_session("osm") as s:
        s.execute(sa.text("PRAGMA foreign_keys=OFF"))
        s.execute(sa.text("DROP TABLE osm_countries"))
    assert countries() == []
