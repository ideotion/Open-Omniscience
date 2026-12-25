"""Row 1365: the time and the disk said before a country is read (``src/osm/read_cost.py``), and the cell of the page that says them.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path

from src.osm import read_cost as C
from src.versioned import store
from tests import _osm_lane_helpers

osm_lane_dir = _osm_lane_helpers.osm_lane_dir
ROOT = Path(__file__).resolve().parent.parent


def test_the_time_follows_the_file_and_the_country_and_the_disk_only_the_country():
    europe, own_file = 28 * 1024**3, C.own_bytes("at")
    big, small = (C.estimate("at", n, readers=2, speed=None) for n in (europe, own_file))
    assert big["seconds"] > small["seconds"] > 0
    assert big["disk_bytes"] == small["disk_bytes"] > 0
    assert C.estimate("fr", europe, readers=2, speed=None)["disk_bytes"] > big["disk_bytes"]


def test_more_readers_take_less_time_and_this_computers_own_speed_corrects_it():
    n = 6 * 1024**3
    assert C.estimate("at", n, readers=3, speed=None)["seconds"] < C.estimate("at", n, readers=1, speed=None)["seconds"]
    assert C.estimate("at", n, readers=2, speed=2.0)["seconds"] == round(2 * (C._seconds(n, C.own_bytes("at"), 2) + C.own_bytes("at") * C.INDEX_SECONDS_PER_BYTE))


def test_what_is_not_known_is_none_never_a_zero():
    assert C.estimate("at", None, readers=2, speed=None) is None
    assert C.estimate("xx", 10**9, readers=2, speed=None) is None


def test_a_country_is_never_estimated_larger_than_its_file():
    assert C.estimate("us", 5_000_000, readers=1, speed=None)["disk_bytes"] == round(5_000_000 * C.STORED_PER_BYTE)


def test_the_shares_are_country_codes_and_add_up_to_less_than_the_planet():
    assert all(len(k) == 2 and k == k.lower() and v >= 1 for k, v in C.SHARE_PPM.items())
    assert 900_000 < sum(C.SHARE_PPM.values()) < 1_000_000
    from src.catalog.countries import ISO_3166_1_ALPHA2
    from src.osm.picker import (  # every country the page can offer with an extract has a figure
        _REGION_OF_CONTINENT,
        _row,
    )

    assert _REGION_OF_CONTINENT
    without = sorted(cc for cc in ISO_3166_1_ALPHA2 if _row(cc)["extract"] and cc not in C.SHARE_PPM)
    assert len(without) <= 30, f"these say 'cannot be estimated': {without}"


def test_the_speed_of_this_computer_comes_from_its_finished_reads_alone(osm_lane_dir):
    from src.osm.block_read import READER_NAME
    from src.osm.lane_models import OsmCountry

    assert C.speed_here(2) is None and not store.lane_exists("osm"), "asking never makes the file"
    store.create_lane("osm")
    size = C.own_bytes("lu") * 3
    usual = C._seconds(size, C.own_bytes("lu"), 2)  # a row keeps the read's own time, taken before the search and the map are prepared
    assert C.estimate("lu", size, readers=2, speed=None)["seconds"] > usual
    now = datetime.now(UTC)
    with store.lane_session("osm") as s:
        for a2, a3, status, reader, seconds in (("LU", "LUX", "complete", READER_NAME, usual * 3), ("AT", "AUT", "ingesting", READER_NAME, 1),
                                                ("MT", "MLT", "complete", "pyosmium", 1)):
            s.add(OsmCountry(alpha2=a2, alpha3=a3, status=status, reader=reader, extract_bytes=size, ingest_seconds=seconds, started_at=now))
    assert 2.9 < C.speed_here(2) < 3.1


def test_the_cell_of_the_page():
    proc = subprocess.run(
        ["node", str(ROOT / "tests" / "osm_read_cell_node_test.js")],
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
