"""Row 1365: the reader that goes through an extract in pieces (``src/osm/block_read.py``, ``src/osm/block_child.py``).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The reference is the cut the app already had (``ingest_country``): the same extract must give the same rows, column for column.
Then what the old cut could not do: stop and go on, survive a crash between two pieces, read a second time without hiding the
country, and leave alone what another country holds.
"""

from __future__ import annotations

import json
import struct
import subprocess
import sys
import threading
import zlib
from pathlib import Path

import pytest
import sqlalchemy as sa

from src.osm import block_read as B
from src.osm import ingest, pbf
from src.osm.geometry import BorderError
from src.osm.lane_models import OsmCountry, OsmObject
from src.versioned import store
from tests import _osm_lane_helpers
from tests._osm_lane_helpers import generator

osm_lane_dir = _osm_lane_helpers.osm_lane_dir
ROOT = Path(__file__).resolve().parents[1]
G = generator()


@pytest.fixture
def small_pieces(monkeypatch):
    """Every block a piece of its own."""
    monkeypatch.setattr(B, "PIECE_BYTES", 1)


def _file(tmp_path, name="zz.osm.pbf", **kw) -> Path:
    p = tmp_path / name
    p.write_bytes(G.build_in_blocks(**kw))
    return p


def _rows(alpha3="ZZZ"):
    with store.lane_session("osm") as s:
        return {
            (o.osm_type, o.osm_id): {c.name: getattr(o, c.name) for c in OsmObject.__table__.columns if c.name != "id"}
            for o in s.query(OsmObject).filter_by(country_alpha3=alpha3)
        }


def _country(alpha3="ZZZ") -> dict:
    with store.lane_session("osm") as s:
        c = s.query(OsmCountry).filter_by(alpha3=alpha3).one()
        return {col.name: getattr(c, col.name) for col in OsmCountry.__table__.columns}


def _clear():
    with store.lane_session("osm") as s:
        s.execute(sa.text("DELETE FROM osm_objects"))
        s.execute(sa.text("DELETE FROM osm_countries"))


def _stop_after(n: int):
    """``stopping`` that says yes once ``n`` pieces were committed, and the progress callback that counts them."""
    seen = [0]

    def progress(phase, done, total, kept):
        seen[0] += phase == "read"

    return (lambda: seen[0] >= n), progress


# --------------------------------------------------------------------------- #
#  the same rows
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("size", [1, 3, 100])
@pytest.mark.parametrize("readers", [1, 3])
def test_the_rows_are_the_shipped_cuts_own(osm_lane_dir, small_pieces, size, readers):
    path = _file(osm_lane_dir, size=size)
    old = ingest.ingest_country(path, "ZZ", reader="python")
    want, before = _rows(), _country()
    assert len(want) == 10, "the reference cut is not the fixture's"
    _clear()
    rep = B.read_country(path, "ZZ", readers=readers)
    assert _rows() == want
    after = _country()
    assert rep.status == after["status"] == "complete" and after["reader"] == B.READER_NAME
    assert after["border_rings"] == before["border_rings"] and after["relation_id"] == before["relation_id"]
    assert after["name"] == before["name"] == "Fixture Land"
    for k, v in old.counts.items():
        if k in rep.counts:
            assert rep.counts[k] == v, k
    assert {k: rep.counts[k] for k in B.T.KINDS} == {k: old.counts.get(k, 0) for k in B.T.KINDS}
    assert rep.search_index and rep.view_index, "the indexes were not built after the read"


def test_a_file_that_mixes_the_kinds_in_a_block_is_refused_for_that_and_not_as_a_missing_country(osm_lane_dir):
    """No published extract does it; a hand-made one can, and "does not contain that country" would be untrue."""
    path = osm_lane_dir / "one.osm.pbf"
    path.write_bytes(G._fileblock("OSMHeader", G._header_block(in_order=True)) + G._fileblock("OSMData", G._primitive_block()))
    with pytest.raises(B.NotInOrder):
        B.read_country(path, "ZZ")


def test_nothing_is_left_on_disk_and_no_state_is_kept(osm_lane_dir, small_pieces):
    B.read_country(_file(osm_lane_dir), "ZZ")
    assert [p.name for p in (osm_lane_dir / "osm_work").iterdir()] == []
    assert B.STATE_KEY not in json.loads(_country()["blob_json"])
    assert set() == B._LIVE, "a reader process was not closed"


# --------------------------------------------------------------------------- #
#  stop, go on, crash
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("at", [1, 4, 6, 8, 9])
def test_a_stopped_read_goes_on_from_where_it_stopped(osm_lane_dir, small_pieces, at):
    path = _file(osm_lane_dir, size=2)
    B.read_country(path, "ZZ", readers=1)
    want = _rows()
    _clear()
    stopping, progress = _stop_after(at)
    with pytest.raises(B.ReadStopped):
        B.read_country(path, "ZZ", readers=1, stopping=stopping, on_progress=progress)
    with store.lane_session("osm") as s:
        row = s.query(OsmCountry).one()
        state = B.unfinished(row)
        assert row.status == "ingesting", "a country read half way was shown as read"
    assert state is not None and 0 < B.percent_read(state) < 100
    asked: list[int] = []
    real = B._Pool.answers

    def spy(self, requests, stopping):
        requests = list(requests)
        asked.extend(r["start"] for r in requests)
        return real(self, requests, stopping)

    B._Pool.answers = spy
    try:
        rep = B.read_country(path, "ZZ", readers=1)
    finally:
        B._Pool.answers = real
    assert _rows() == want
    assert min(asked) == state["at"], "the read began again instead of going on"
    assert sum(rep.counts[k] for k in B.T.KINDS) == len(want), "a piece was counted twice"


def test_a_crash_between_the_work_files_and_the_commit_costs_one_piece_and_nothing_else(osm_lane_dir, small_pieces, monkeypatch):
    path = _file(osm_lane_dir, size=2)
    B.read_country(path, "ZZ", readers=1)
    want = _rows()
    _clear()
    real, n = B._put, [0]

    def dies(*a, **kw):
        n[0] += 1
        if n[0] == 4:
            raise KeyboardInterrupt  # not an Exception: nothing on the way out may tidy up, as after a power cut
        return real(*a, **kw)

    monkeypatch.setattr(B, "_put", dies)
    with pytest.raises(KeyboardInterrupt):
        B.read_country(path, "ZZ", readers=1)
    # The work files are ahead of the last commit now, which is the point of cutting them back.
    with store.lane_session("osm") as s:
        state = B.unfinished(s.query(OsmCountry).one())
    assert (osm_lane_dir / "osm_work" / "ZZZ-nodes.ids").stat().st_size > state["work"]["ids"] * 8
    monkeypatch.setattr(B, "_put", real)
    B.read_country(path, "ZZ", readers=1)
    assert _rows() == want


def test_lost_work_files_start_the_read_again(osm_lane_dir, small_pieces):
    path = _file(osm_lane_dir, size=2)
    stopping, progress = _stop_after(5)
    with pytest.raises(B.ReadStopped):
        B.read_country(path, "ZZ", readers=1, stopping=stopping, on_progress=progress)
    for p in (osm_lane_dir / "osm_work").iterdir():
        p.unlink()
    B.read_country(path, "ZZ", readers=1)
    assert len(_rows()) == 10


def test_another_file_or_another_choice_starts_again(osm_lane_dir, small_pieces):
    path = _file(osm_lane_dir, size=2)
    stopping, progress = _stop_after(10)
    with pytest.raises(B.ReadStopped):
        B.read_country(path, "ZZ", readers=1, stopping=stopping, on_progress=progress)
    assert ("w", 13) in _rows()
    B.read_country(path, "ZZ", readers=1, leave_out=("building",))
    assert ("w", 13) not in _rows() and len(_rows()) == 9


def test_forget_drops_the_state_and_the_work_files(osm_lane_dir, small_pieces):
    path = _file(osm_lane_dir, size=2)
    stopping, progress = _stop_after(3)
    with pytest.raises(B.ReadStopped):
        B.read_country(path, "ZZ", readers=1, stopping=stopping, on_progress=progress)
    B.forget("ZZZ")
    with store.lane_session("osm") as s:
        assert B.unfinished(s.query(OsmCountry).one()) is None
    assert list((osm_lane_dir / "osm_work").iterdir()) == []


# --------------------------------------------------------------------------- #
#  a second read
# --------------------------------------------------------------------------- #
def _newer():
    """The fixture some days later: the bakery closed, the cafe renamed, the top relation gone, a school opened."""
    nodes = [(i, a, o, {**t, "name": "New Cafe"} if i == 5 else t) for i, a, o, t in G._all_nodes() if i != 6]
    nodes.append((30, 0.15, 0.18, {"amenity": "school", "name": "Fixture School"}))
    return {"nodes": nodes, "relations": [G.RELATION]}


def test_a_second_read_writes_the_differences_and_the_country_stays_readable(osm_lane_dir, small_pieces):
    from src.osm.places import search_names

    B.read_country(_file(osm_lane_dir), "ZZ")
    with store.lane_session("osm") as s:
        kept = {(o.osm_type, o.osm_id): o.id for o in s.query(OsmObject)}
    newer = _file(osm_lane_dir, "newer.osm.pbf", **_newer())
    seen: list[tuple[str, int]] = []

    def look(phase, done, total, n):
        if phase == "read":
            c = _country()
            seen.append((c["status"], search_names("Fixtureville")["total"]))

    before = _country()
    rep = B.read_country(newer, "ZZ", readers=1, on_progress=look)
    assert set(seen) == {("complete", 1)}, "the country was hidden while its second read ran"
    assert rep.blob["changes"] == {"appeared": 1, "changed": 1, "gone": 2}
    got = _rows()
    _clear()
    ingest.ingest_country(newer, "ZZ", reader="python")
    assert got == _rows()
    with store.lane_session("osm") as s:
        s.execute(sa.text("DELETE FROM osm_objects"))
    assert before["finished_at"] != _country()["finished_at"]
    assert kept  # the ids of the first read, compared below


def test_a_second_read_keeps_the_row_ids_and_gives_no_deleted_id_away(osm_lane_dir, small_pieces):
    """The indexes answer from the old row ids until the read ends, so an id must never come to mean another object meanwhile."""
    B.read_country(_file(osm_lane_dir), "ZZ")
    with store.lane_session("osm") as s:
        first = {o.id: (o.osm_type, o.osm_id) for o in s.query(OsmObject)}
        # The object about to go holds the highest row id, the one SQLite would give to the next row.
        s.execute(sa.text("UPDATE osm_objects SET id = 5000 WHERE osm_type = 'n' AND osm_id = 6"))
    first = {**{i: k for i, k in first.items() if k != ("n", 6)}, 5000: ("n", 6)}
    newer = _file(osm_lane_dir, "newer.osm.pbf", **_newer())
    during: list[dict] = []

    def look(phase, done, total, n):
        with store.lane_session("osm") as s:
            during.append({o.id: (o.osm_type, o.osm_id) for o in s.query(OsmObject)})

    B.read_country(newer, "ZZ", readers=1, on_progress=look)
    assert during, "the read reported no step to look at"
    for now in during:
        assert all(first[i] == k for i, k in now.items() if i in first), "a row id came to mean another object"
    with store.lane_session("osm") as s:
        assert s.query(OsmObject).filter_by(osm_type="n", osm_id=6).count() == 0
        assert s.query(OsmObject).filter_by(osm_type="n", osm_id=30).one().id == 5001


def test_a_stopped_second_read_goes_on_and_ends_the_same(osm_lane_dir, small_pieces):
    B.read_country(_file(osm_lane_dir), "ZZ")
    newer = _file(osm_lane_dir, "newer.osm.pbf", **_newer())
    stopping, progress = _stop_after(4)
    with pytest.raises(B.ReadStopped):
        B.read_country(newer, "ZZ", readers=1, stopping=stopping, on_progress=progress)
    c = _country()
    assert c["status"] == "complete" and c["extract_name"] == "zz.osm.pbf", "the date moved before the read ended"
    rep = B.read_country(newer, "ZZ", readers=1)
    assert rep.blob["changes"] == {"appeared": 1, "changed": 1, "gone": 2}
    assert _country()["extract_name"] == "newer.osm.pbf"


def test_a_failed_second_read_leaves_the_country_as_it_was(osm_lane_dir, small_pieces, monkeypatch):
    B.read_country(_file(osm_lane_dir), "ZZ")
    newer = _file(osm_lane_dir, "newer.osm.pbf", **_newer())
    with pytest.raises(B.ReadRefused, match="disk is almost full"):
        B.read_country(newer, "ZZ", free_disk=lambda p: 10)
    c = _country()
    assert c["status"] == "complete" and c["error"] is None


# --------------------------------------------------------------------------- #
#  shared objects, kinds left out
# --------------------------------------------------------------------------- #
def _hold_for_another(keys):
    with store.lane_session("osm") as s:
        for t, i in keys:
            s.execute(sa.text("UPDATE osm_objects SET country_alpha3 = 'YYY' WHERE osm_type = :t AND osm_id = :i"), {"t": t, "i": i})


@pytest.mark.parametrize("cut", ["pieces", "whole"])
def test_what_another_country_holds_stays_there_and_is_counted(osm_lane_dir, small_pieces, cut):
    """Reproduced 2026-12-24 on the shipped cut: a relation two countries share ended the second one with a UNIQUE failure."""
    path = _file(osm_lane_dir)

    def read():
        return B.read_country(path, "ZZ") if cut == "pieces" else ingest.ingest_country(path, "ZZ", reader="python")

    read()
    _hold_for_another([("r", 101), ("w", 11), ("n", 5)])
    rep = read()
    assert rep.status == "complete"
    assert set(_rows("YYY")) == {("r", 101), ("w", 11), ("n", 5)}
    assert len(_rows()) == 7
    assert rep.counts["shared"] == {"YYY": {"n": 1, "w": 1, "r": [101], "ids": {"n": [5], "w": [11]}}}
    assert json.loads(_country()["counts_json"])["shared"] == rep.counts["shared"]
    assert sum(rep.counts[k] for k in B.T.KINDS) == 7, "what another country holds was counted for this one"


def test_buildings_can_be_left_out_and_the_row_says_so(osm_lane_dir, small_pieces):
    path = _file(osm_lane_dir)
    rep = B.read_country(path, "ZZ", leave_out=("building", "road"))
    assert ("w", 13) not in _rows() and ("w", 12) in _rows(), "only the kinds offered may be left out"
    assert ("r", 101) in _rows(), "an attraction whose only member is a building went with the building"
    assert rep.counts["building"] == 0 and rep.counts["left_out_kinds"] == ["building"]
    with store.lane_session("osm") as s:
        assert B.left_out(s.query(OsmCountry).one()) == ("building",)
    # Taking them back is a second read of the same file.
    rep = B.read_country(path, "ZZ")
    assert ("w", 13) in _rows() and rep.blob["changes"] == {"appeared": 1, "changed": 0, "gone": 0}


# --------------------------------------------------------------------------- #
#  files that cannot be read this way
# --------------------------------------------------------------------------- #
def test_a_file_that_does_not_say_it_is_in_order_is_refused_and_named(osm_lane_dir):
    path = _file(osm_lane_dir, in_order=False)
    assert not B.can_read(path)
    with pytest.raises(B.NotInOrder):
        B.read_country(path, "ZZ")


def test_a_file_that_says_it_is_in_order_and_is_not_is_refused(osm_lane_dir, small_pieces):
    nodes = G._all_nodes()
    path = _file(osm_lane_dir, nodes=nodes[:4] + nodes[8:] + nodes[4:8], size=2)
    with pytest.raises(B.NotInOrder):
        B.read_country(path, "ZZ")
    assert _country()["status"] == "failed"


def test_a_truncated_file_is_a_named_error(osm_lane_dir):
    whole = G.build_in_blocks()
    path = osm_lane_dir / "cut-short.osm.pbf"
    path.write_bytes(whole[:-5])
    with pytest.raises(pbf.TruncatedExtract):
        B.read_country(path, "ZZ")


def test_a_country_the_extract_does_not_hold_is_named(osm_lane_dir):
    with pytest.raises(BorderError, match="does not contain that country"):
        B.read_country(_file(osm_lane_dir), "LU")
    assert set() == B._LIVE


def test_a_reader_that_is_killed_ends_the_read_with_a_name_and_it_can_go_on(osm_lane_dir, small_pieces):
    path = _file(osm_lane_dir, size=1)
    n = [0]

    def kill(phase, *a):
        n[0] += phase == "read"
        if n[0] == 5:
            B.kill_live_readers()

    with pytest.raises(B.ReaderFailed):
        B.read_country(path, "ZZ", readers=1, on_progress=kill)
    c = _country()
    assert c["status"] == "failed" and "ReaderFailed" in c["error"]
    B.read_country(path, "ZZ")
    assert len(_rows()) == 10


# --------------------------------------------------------------------------- #
#  the reader process
# --------------------------------------------------------------------------- #
def test_the_reader_process_is_given_no_key_and_no_environment(osm_lane_dir, small_pieces, monkeypatch):
    monkeypatch.setenv("OO_DB_PASSPHRASE", "a-secret-only-the-app-has")
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    calls: list[tuple] = []
    real = subprocess.Popen

    def spy(argv, **kw):
        calls.append((argv, kw))
        return real(argv, **kw)

    monkeypatch.setattr(B.subprocess, "Popen", spy)
    sent: list[bytes] = []
    ask = B.Reader.ask
    monkeypatch.setattr(B.Reader, "ask", lambda self, req, *a: (sent.append(json.dumps(req).encode()), ask(self, req, *a))[1])
    B.read_country(_file(osm_lane_dir), "ZZ")
    assert calls and sent
    for argv, kw in calls:
        assert argv[1:3] == ["-I", "-S"] and argv[3].endswith("block_child.py") and len(argv) == 4
        assert [k for k in kw["env"] if "OO_" in k] == []
        assert "a-secret-only-the-app-has" not in " ".join([*argv, *kw["env"].values()])
    assert not any(b"a-secret-only-the-app-has" in b for b in sent)


def test_the_reader_process_cannot_open_a_socket_or_start_a_program():
    code = (
        "import runpy, sys\n"
        f"m = runpy.run_path({str(ROOT / 'src' / 'osm' / 'block_child.py')!r}, run_name='child')\n"
        "m['guard'](0)\n"
        "for what in ('import socket; socket.create_connection((\"127.0.0.1\", 9), 1)', 'import os; os.system(\"true\")',\n"
        "             'import subprocess; subprocess.run([\"true\"])'):\n"
        "    try:\n"
        "        exec(what)\n"
        "    except (OSError, ImportError, RuntimeError) as e:\n"
        "        print('refused', type(e).__name__)\n"
        "    else:\n"
        "        print('ALLOWED', what)\n"
    )
    out = subprocess.run([sys.executable, "-I", "-S", "-c", code], capture_output=True, text=True, encoding="utf-8", check=False)
    assert out.stdout.split("\n").count("") == 1 and "ALLOWED" not in out.stdout, out.stdout + out.stderr
    assert out.stdout.count("refused") == 3, out.stdout + out.stderr


@pytest.mark.parametrize(("room", "cpus", "want"), [
    (None, 8, 1), (100, 8, 1), (B.READER_ROOM * 2, 8, 2), (B.READER_ROOM * 50, 8, B.MAX_READERS), (B.READER_ROOM * 50, 1, 1), (None, None, 1),
])
def test_the_number_of_readers_follows_the_machine(room, cpus, want):
    assert B.readers_for(room, cpus) == want


def test_the_columns_the_readers_send_are_the_tables_own():
    names = {c.name for c in OsmObject.__table__.columns}
    assert set(B.COLUMNS) == names - {"id"}


# --------------------------------------------------------------------------- #
#  a removal or a second read that stops, and what another country then misses
# --------------------------------------------------------------------------- #
def _border_hex() -> str:
    return _country()["border_rings"].hex()


def _other(state: dict | None = None, **shared) -> None:
    """Another country, read, with ``shared`` counted as stored here, and with an unfinished read of its own when ``state`` is given."""
    counts = {"poi": 1, "shared": {"ZZZ": {"n": 0, "w": 0, "r": [], **shared}}}
    blob = None if state is None else json.dumps({B.STATE_KEY: {"v": 1, "border": {"rings_hex": _border_hex()}, "shared": counts["shared"], **state}})
    rings = _country()["border_rings"]
    with store.lane_session("osm") as s:
        s.add(OsmCountry(alpha2="YY", alpha3="YYY", status="complete", counts_json=json.dumps(counts), blob_json=blob, border_rings=rings))


def _of_other() -> tuple[dict, dict]:
    row = _country("YYY")
    return json.loads(row["counts_json"]), json.loads(row["blob_json"] or "{}").get(B.STATE_KEY, {})


def test_a_second_read_that_has_to_start_over_keeps_the_mark_that_the_country_is_half_done(osm_lane_dir, small_pieces):
    """The first try deleted the building and stopped; the next, of another file, ends before its first piece. The objects still stand at
    two dates, and a daily update that took the country for whole would hide it."""
    B.read_country(_file(osm_lane_dir, size=1), "ZZ", readers=1)
    stopping, progress = _stop_after(20)
    with pytest.raises(B.ReadStopped):
        B.read_country(_file(osm_lane_dir, "two.osm.pbf", size=1), "ZZ", readers=1, leave_out=("building",), stopping=stopping, on_progress=progress)
    assert ("w", 13) not in _rows()
    for _ in range(2):  # and the mark is carried on from one such try to the next
        with pytest.raises(B.DiskFull):
            B.read_country(_file(osm_lane_dir, "three.osm.pbf", size=1, **_newer()), "ZZ", readers=1, free_disk=lambda p: 0)
        with store.lane_session("osm") as s:
            row = s.query(OsmCountry).one()
            assert B.unfinished(row)["at"] == 0 and B.half_done(row)
    B.read_country(_file(osm_lane_dir, "three.osm.pbf", size=1, **_newer()), "ZZ", readers=1)
    with store.lane_session("osm") as s:
        assert not B.half_done(s.query(OsmCountry).one())


def test_a_second_read_that_had_changed_nothing_is_not_half_done(osm_lane_dir, small_pieces):
    B.read_country(_file(osm_lane_dir), "ZZ")
    with pytest.raises(B.DiskFull):
        B.read_country(_file(osm_lane_dir, "two.osm.pbf"), "ZZ", free_disk=lambda p: 0)
    with store.lane_session("osm") as s:
        assert not B.half_done(s.query(OsmCountry).one())


def test_an_object_that_moved_to_the_other_country_is_found_by_its_id(osm_lane_dir, small_pieces):
    """Its last place here was outside the other country's border, so its place would never have said it."""
    B.read_country(_file(osm_lane_dir), "ZZ")
    _other({}, n=2, ids={"n": [5, 6]})
    with store.lane_session("osm") as s:
        s.execute(sa.text("UPDATE osm_objects SET lat = 80, lon = 80 WHERE osm_type = 'n' AND osm_id = 6"))
    B.read_country(_file(osm_lane_dir, "new.osm.pbf", **_newer()), "ZZ")
    counts, state = _of_other()
    for said, key in ((counts, "missing"), (state, "lost")):
        assert said[key] == 1 and said["shared"]["ZZZ"] == {"n": 1, "w": 0, "r": [], "ids": {"n": [5]}}
        assert said[f"{key}_ids"] == ["n6"]


def test_an_object_the_country_that_counts_it_holds_by_now_is_not_missing(osm_lane_dir, small_pieces):
    """A daily file brought it there after the counts were made: it is no longer stored here, and nobody misses it."""
    B.read_country(_file(osm_lane_dir), "ZZ")
    _other({}, n=2, ids={"n": [5, 6]})
    _hold_for_another([("n", 6)])
    B.read_country(_file(osm_lane_dir), "ZZ")
    counts, state = _of_other()
    for said, key in ((counts, "missing"), (state, "lost")):
        assert not said.get(key) and said["shared"]["ZZZ"] == {"n": 1, "w": 0, "r": [], "ids": {"n": [5]}}


def test_an_object_a_third_country_holds_by_now_is_counted_as_stored_there(osm_lane_dir, small_pieces):
    """Dropped from the counts, nothing would say it is missing when that third country is removed."""
    B.read_country(_file(osm_lane_dir), "ZZ")
    _other({}, n=2, r=[101], ids={"n": [5, 6]})
    with store.lane_session("osm") as s:
        s.add(OsmCountry(alpha2="XX", alpha3="XXX", status="complete"))
        s.execute(sa.text("UPDATE osm_objects SET country_alpha3 = 'XXX' WHERE (osm_type, osm_id) IN (VALUES ('n', 6), ('r', 101))"))
    B.read_country(_file(osm_lane_dir), "ZZ")
    counts, state = _of_other()
    for said, key in ((counts, "missing"), (state, "lost")):
        assert not said.get(key) and said["shared"]["ZZZ"] == {"n": 1, "w": 0, "r": [], "ids": {"n": [5]}}
        assert said["shared"]["XXX"] == {"n": 1, "w": 0, "r": [101], "ids": {"n": [6]}}


def test_past_the_limit_only_the_number_is_kept_and_the_place_decides(osm_lane_dir, small_pieces, monkeypatch):
    path = _file(osm_lane_dir)
    B.read_country(path, "ZZ")
    _hold_for_another([("n", 5), ("n", 6)])
    monkeypatch.setattr(B, "SHARED_IDS", 1)
    shared = B.read_country(path, "ZZ").counts["shared"]
    assert shared["YYY"]["n"] == 2 and len(shared["YYY"]["ids"]["n"]) == 1 and B._known(shared["YYY"], "n") is None


@pytest.mark.parametrize("cut", ["pieces", "whole"])
def test_a_first_read_that_starts_over_tells_who_counted_on_what_does_not_come_back(osm_lane_dir, small_pieces, cut):
    B.read_country(_file(osm_lane_dir), "ZZ")
    _other({}, r=[100, 101])
    with store.lane_session("osm") as s:
        s.execute(sa.text("UPDATE osm_countries SET status = 'failed' WHERE alpha3 = 'ZZZ'"))
    path = _file(osm_lane_dir, "new.osm.pbf", **_newer())
    B.read_country(path, "ZZ") if cut == "pieces" else ingest.ingest_country(path, "ZZ", reader="python")
    counts, state = _of_other()
    assert counts["missing"] == state["lost"] == 1 and counts["shared"]["ZZZ"]["r"] == state["shared"]["ZZZ"]["r"] == [100]


def test_a_block_of_two_kinds_is_refused_before_anything_is_written(osm_lane_dir, small_pieces):
    """The last node block also holds the first way: the first object of every block still looks right."""
    B.read_country(_file(osm_lane_dir), "ZZ")
    before = _rows()
    nodes = [n for n in G._all_nodes() if n[0] != 6]

    def block(**kw):
        return G._fileblock("OSMData", G._primitive_block(**kw))

    path = osm_lane_dir / "mixed.osm.pbf"
    path.write_bytes(
        G._fileblock("OSMHeader", G._header_block((1735776000, 110), in_order=True)) + b"".join(block(all_nodes=[n]) for n in nodes[:-1])
        + block(all_nodes=nodes[-1:], all_ways=[(1, [20, 21], {})]) + b"".join(block(all_ways=[w]) for w in G.WAYS + G.LANE_WAYS)
        + block(relations=[G.RELATION, *G.LANE_RELATIONS])
    )
    with pytest.raises(B.NotInOrder, match="two kinds"):
        B.read_country(path, "ZZ")
    assert _rows() == before


def test_a_removal_that_stops_half_way_is_not_gone_on_from_as_a_read(osm_lane_dir, small_pieces, monkeypatch):
    path = _file(osm_lane_dir, size=2)
    B.read_country(path, "ZZ", readers=1)
    want = _rows()
    _clear()
    stopping, progress = _stop_after(6)
    with pytest.raises(B.ReadStopped):
        B.read_country(path, "ZZ", readers=1, stopping=stopping, on_progress=progress)
    asked = iter([False, True])
    with pytest.raises(B.ReadStopped):
        B.clear("ZZZ", stopping=lambda: next(asked))
    with store.lane_session("osm") as s:
        assert B.unfinished(s.query(OsmCountry).one()) is None, "the place reached outlived the objects it stood for"
    assert B.read_country(path, "ZZ", readers=1).status == "complete"
    assert _rows() == want


def test_a_removal_is_counted_in_an_unfinished_read_of_the_other_country_too(osm_lane_dir, small_pieces):
    B.read_country(_file(osm_lane_dir), "ZZ")
    _other({}, w=2, r=[101])
    with store.lane_session("osm") as s:
        s.execute(sa.text("UPDATE osm_countries SET status = 'failed' WHERE alpha3 = 'ZZZ'"))
    B.clear("ZZZ")
    counts, state = _of_other()
    assert counts["missing"] == 3 and state["lost"] == 3 and counts["shared"] == state["shared"] == {}


def test_what_a_second_read_gives_up_is_missing_from_the_country_that_shared_it(osm_lane_dir, small_pieces):
    B.read_country(_file(osm_lane_dir), "ZZ")
    _other({}, n=2, r=[100, 101])
    B.read_country(_file(osm_lane_dir, "new.osm.pbf", **_newer()), "ZZ")
    assert {i for t, i in _rows() if t == "r"} == {100}, "the newer file does not drop what this test is about"
    counts, state = _of_other()
    for said, key in ((counts, "missing"), (state, "lost")):
        # The bakery (node 6), inside the other country's border, and relation 101; relation 100 is still held here.
        assert said[key] == 2 and said["shared"]["ZZZ"] == {"n": 1, "w": 0, "r": [100]}


def test_the_object_kept_to_the_end_is_told_to_the_others_when_it_goes(osm_lane_dir, small_pieces):
    """The row with the highest number stays until the read ends. A country read in between counts it as stored here, so it is told then."""
    B.read_country(_file(osm_lane_dir), "ZZ")
    with store.lane_session("osm") as s:
        s.execute(sa.text("UPDATE osm_objects SET id = 9999 WHERE osm_type = 'n' AND osm_id = 6"))
    path = _file(osm_lane_dir, "new.osm.pbf", size=2, **_newer())
    while True:
        stopping, progress = _stop_after(3)
        with pytest.raises(B.ReadStopped):
            B.read_country(path, "ZZ", readers=1, stopping=stopping, on_progress=progress)
        if json.loads(_country()["blob_json"])[B.STATE_KEY]["delete_last"]:
            break
    assert ("n", 6) in _rows()
    _other({}, n=1)
    B.read_country(path, "ZZ", readers=1)
    assert ("n", 6) not in _rows()
    counts, state = _of_other()
    assert counts["missing"] == 1 and state["lost"] == 1 and counts["shared"]["ZZZ"]["n"] == 0


def test_what_was_lost_while_a_country_was_being_read_is_on_its_row_when_it_ends(osm_lane_dir, small_pieces):
    path = _file(osm_lane_dir, size=2)
    stopping, progress = _stop_after(4)
    with pytest.raises(B.ReadStopped):
        B.read_country(path, "ZZ", readers=1, stopping=stopping, on_progress=progress)
    with store.lane_session("osm") as s:
        row = s.query(OsmCountry).one()
        blob = json.loads(row.blob_json)
        blob[B.STATE_KEY]["lost"], blob[B.STATE_KEY]["lost_ids"] = 4, ["r7"]
        row.blob_json = json.dumps(blob)
    assert B.read_country(path, "ZZ", readers=1).counts["missing"] == 4
    with store.lane_session("osm") as s:
        row = s.query(OsmCountry).one()
        assert B.missing(row) == 4 and B.missing_ids(row) == {"r7"}


def test_a_loss_told_while_the_country_is_being_read_survives_the_next_piece(osm_lane_dir, small_pieces):
    """The running read holds its counts in memory: what another country's work writes into its row must not be written over."""
    store.create_lane("osm")
    with store.lane_session("osm") as s:
        s.add(OsmCountry(alpha2="YY", alpha3="YYY", status="ingesting"))
        s.add(OsmObject(osm_type="n", osm_id=6, country_alpha3="YYY", kind="poi", primary_key="shop", primary_value="yes", lat=0.05, lon=0.05))
    done = [False]

    def progress(phase, *_a):
        with store.lane_session("osm") as s:
            state = B.unfinished(s.query(OsmCountry).filter_by(alpha3="ZZZ").one()) if phase == "read" else None
        if state and state["shared"].get("YYY", {}).get("n") and not done[0]:
            done[0] = True
            B.clear("YYY")

    B.read_country(_file(osm_lane_dir, size=2), "ZZ", readers=1, on_progress=progress)
    counts = json.loads(_country()["counts_json"])
    assert done[0] and counts["missing"] == 1 and "YYY" not in counts.get("shared", {}), counts


def test_a_second_read_holds_a_page_of_the_stored_country_not_all_of_it(osm_lane_dir, small_pieces, monkeypatch):
    B.read_country(_file(osm_lane_dir), "ZZ")
    want = None
    for page in (20_000, 2, 1):
        monkeypatch.setattr(B, "HELD_PAGE", page)
        got = B.read_country(_file(osm_lane_dir, f"n{page}.osm.pbf", **_newer()), "ZZ")
        now = (_rows(), got.blob["changes"], got.counts)
        want = want or now
        assert now == want
        with store.lane_session("osm") as s:
            pages = [len(x) for x in B._held_between(B.runner(s), "n", None, None, "ZZZ")]
            assert max(pages) <= page and sum(pages) == sum(1 for t, _i in now[0] if t == "n")
        B.read_country(_file(osm_lane_dir), "ZZ")  # back to the first file


def test_an_answer_about_something_else_is_refused(osm_lane_dir, small_pieces, monkeypatch):
    real, swap = B._rows_of, {}

    def other(frames):
        return [r._replace(values=[swap.get(v, v) if isinstance(v, str) else v for v in r.values]) for r in real(frames)]

    monkeypatch.setattr(B, "_rows_of", other)
    for swap in ({"n": "r"}, {"ZZZ": "FRA"}):  # noqa: B007 - ``other`` reads it
        with pytest.raises(B.ReaderFailed):
            B.read_country(_file(osm_lane_dir), "ZZ", readers=1)
        assert not _rows("FRA") and not _rows()
    monkeypatch.setattr(B, "_rows_of", lambda frames: [r._replace(osm_id=r.osm_id + 10**9) for r in real(frames)])
    with pytest.raises(B.ReaderFailed):
        B.read_country(_file(osm_lane_dir), "ZZ", readers=1)


def test_the_objects_are_published_before_the_indexes_so_a_stop_there_loses_nothing(osm_lane_dir, small_pieces, monkeypatch):
    told, ended = [], [False]

    def done(report):
        told.append((report.status, _country()["status"]))
        ended[0] = True

    with pytest.raises(B.ReadStopped):
        B.read_country(_file(osm_lane_dir), "ZZ", on_complete=done, stopping=lambda: ended[0])
    assert told == [("complete", "complete")]


# --------------------------------------------------------------------------- #
#  a file that is damaged, or made to do harm
# --------------------------------------------------------------------------- #
def test_a_file_that_changes_during_the_last_piece_does_not_end_as_read(osm_lane_dir, small_pieces, monkeypatch):
    path = _file(osm_lane_dir)
    real = B._commit_piece

    def then_change(state, kind, end, *a, **kw):
        real(state, kind, end, *a, **kw)
        if end == path.stat().st_size:
            path.write_bytes(path.read_bytes() + b"x")

    monkeypatch.setattr(B, "_commit_piece", then_change)
    with pytest.raises(B.FileChanged):
        B.read_country(path, "ZZ")
    row = _country()
    assert row["status"] == "failed" and row["blob_json"] is None, "a read of a file that is gone keeps a place in it"
    assert list((osm_lane_dir / "osm_work").iterdir()) == []


def _crafted(tmp_path, blob: bytes) -> Path:
    """The fixture's file with one more block of ways, made of ``blob`` (a whole Blob message)."""
    good = G.build_in_blocks()
    at = good.index(G._fileblock("OSMData", G._primitive_block(relations=[G.RELATION, *G.LANE_RELATIONS])))
    head = G._len(1, b"OSMData") + G._uint(3, len(blob))
    p = tmp_path / "crafted.osm.pbf"
    p.write_bytes(good[:at] + struct.pack(">i", len(head)) + head + blob + good[at:])
    return p


def _zipped(block: bytes) -> bytes:
    return G._uint(2, len(block)) + G._len(3, zlib.compress(block))


WAY_9000 = G._primitive_block(all_ways=[(9000, [1, 2], {"highway": "service"})])


@pytest.mark.parametrize(
    "blob",
    [
        pytest.param(G._uint(2, 10) + G._len(3, b"not zlib at all"), id="does not unpack"),
        pytest.param(_zipped(WAY_9000 + G._len(2, G._len(3, G._uint(1, 9001) + G._packed(2, [9999], signed=False) + G._packed(3, [1], signed=False) + G._packed(8, G._deltas([1, 2]), signed=True)))), id="a word that is not in the table"),
        pytest.param(G._uint(1, 1 << 40), id="a number where the block belongs"),
        pytest.param(_zipped(WAY_9000 + G._len(2, G._uint(3, 1 << 40))), id="a number where a way belongs"),
        pytest.param(_zipped(G._primitive_block(all_ways=[(1 << 63, [1, 2], {"highway": "service"})])), id="an id no map file has"),
    ],
)
def test_a_damaged_block_is_a_damaged_file_and_nothing_else(osm_lane_dir, small_pieces, monkeypatch, blob):
    remove, alive = B.Work.remove, []
    monkeypatch.setattr(B.Work, "remove", lambda self: (alive.append(len(B._LIVE)), remove(self)))
    with pytest.raises(pbf.PbfError):
        B.read_country(_crafted(osm_lane_dir, blob), "ZZ", readers=1)
    with store.lane_session("osm") as s:
        row = s.query(OsmCountry).one_or_none()  # none when the file did not get past the look at its blocks
        assert row is None or (row.status, row.blob_json) == ("failed", None)
    assert alive and not any(alive), "Windows deletes no file a reader still has open"
    assert list((osm_lane_dir / "osm_work").iterdir()) == []


def test_a_reader_closed_twice_gives_its_job_back_once(tmp_path, monkeypatch):
    """Windows may have given the number to another handle of the app by the second time."""
    from src.ingest import child_job

    given = []
    monkeypatch.setattr(child_job, "close", given.append)
    r = B.Reader(tmp_path)
    r._job = 1234
    r.close()
    r.close()
    assert given == [1234]


@pytest.mark.parametrize("header", [G._uint(1, 1 << 40), G._len(1, b"OSMHeader") + G._uint(3, 5), G._len(5, b"xx"), b"\xff" * 12])
def test_a_damaged_header_is_a_damaged_file(tmp_path, header):
    p = tmp_path / "h.osm.pbf"
    p.write_bytes(struct.pack(">i", len(header)) + header + b"\x08\x01\x1a\x01\x00")
    with pytest.raises(pbf.PbfError):
        pbf.read_header(p)


@pytest.mark.parametrize("block", [G._uint(32, 1 << 56), G._len(5, b"x") * 400_000], ids=["a time after every calendar", "more than a header is"])
def test_a_crafted_header_block_is_a_damaged_file(tmp_path, block):
    p = tmp_path / "h.osm.pbf"
    p.write_bytes(G._fileblock("OSMHeader", block))
    with pytest.raises(pbf.PbfError):
        pbf.read_header(p)


def test_a_header_whose_box_has_other_sides_has_no_box(tmp_path):
    p = tmp_path / "h.osm.pbf"
    p.write_bytes(G._fileblock("OSMHeader", G._len(1, b"".join(G._uint(i, 1) for i in (5, 6, 7, 8)))))
    assert pbf.read_header(p).bbox is None


def test_a_number_is_never_taken_for_that_many_bytes():
    with pytest.raises(pbf.PbfError):
        pbf._bytes(1 << 50)


def test_a_small_block_that_stands_for_far_too_much_is_refused(osm_lane_dir, small_pieces, monkeypatch):
    """What one piece may unpack to and what its answer may weigh are both bounded, in the reader and in the app."""
    from src.osm import block_child

    text = {"name": "x" * 2_000_000}
    piece = object.__new__(block_child.Piece)
    piece.where = {c: i for i, c in enumerate(B.COLUMNS)}
    piece.alpha3 = "ZZZ"
    piece.begin()
    with pytest.raises(pbf.PbfError):
        for i in range(1000):
            piece._row("w", i, 1, None, text, ("poi", "shop", "yes", False))
    assert piece.weight < 2 * block_child.ANSWER_LIMIT
    monkeypatch.setattr(block_child, "UNPACKED_LIMIT", 100)
    path = _file(osm_lane_dir, size=100)
    spans = block_child.walk(str(path))
    with open(path, "rb") as fh, pytest.raises(pbf.PbfError):
        list(block_child._blocks(fh, spans[0], spans[-1]))
    monkeypatch.setattr(B, "ANSWER_BYTES", 40)
    with pytest.raises(pbf.PbfError):
        B.read_country(path, "ZZ", readers=1)
    assert set() == B._LIVE, "the reader that answered too much was left running"


def test_one_object_with_a_long_text_thousands_of_times_is_refused_before_it_is_written_out():
    """A block names a text once and points at it from every tag or member: kilobytes in, gigabytes out."""
    import tracemalloc

    from src.osm import block_child

    piece = object.__new__(block_child.Piece)
    piece.where = {c: i for i, c in enumerate(B.COLUMNS)}
    piece.alpha3 = "ZZZ"
    piece.begin()
    word = "x" * 1_000_000
    tracemalloc.start()
    with pytest.raises(pbf.PbfError):
        piece._row("n", 1, 1, None, {f"k{i}": word for i in range(2000)}, ("poi", "shop", "yes", False))
    with pytest.raises(pbf.PbfError):
        piece._fits(2000 * len(word))
    assert tracemalloc.get_traced_memory()[1] < 20_000_000
    tracemalloc.stop()


def _piece():
    from src.osm import block_child

    piece = object.__new__(block_child.Piece)
    piece.where = {c: i for i, c in enumerate(B.COLUMNS)}
    piece.alpha3 = "ZZZ"
    piece.box7 = (0, 0, 10, 10)
    piece.begin()
    return piece


def test_what_an_answer_takes_in_the_app_is_counted_by_column_and_by_kept_node():
    ordinary, crafted = _piece(), _piece()
    ordinary._row("n", 1, 1, None, {"shop": "bakery", "name": "x"}, ("poi", "shop", "bakery", False))
    assert ordinary.weight < 260, "an ordinary object weighs what it did"
    crafted._row("n", 1, 1, None, dict.fromkeys(B.T.SCALAR_KEYS, "x"), ("poi", "shop", "x", False))
    assert crafted.weight > 64 * (len(B.T.SCALAR_KEYS) - 20), "each filled column becomes a text of the app's own"
    kept = _piece()
    kept._node(1, 1, None, {}, 5, 5)
    assert kept.weight == 16


def test_ways_are_cut_into_pieces_by_blocks_too():
    """Buildings drawn alike take a few bytes each: by bytes alone, one piece of a good file stood for more than an answer may hold."""
    from array import array

    spans = array("q", (v for i in range(60) for v in (100 * i, 100 * i + 100)))
    assert list(B._pieces(spans, 0, 60, 0)) == [(0, 6000)]
    assert list(B._pieces(spans, 0, 60, 0, B.PIECE_BLOCKS)) == [(0, 2400), (2400, 4800), (4800, 6000)]
    assert list(B._pieces(spans, 0, 60, 2400, B.PIECE_BLOCKS)) == [(2400, 4800), (4800, 6000)], "a read that goes on cuts at the same places"


def test_a_border_that_goes_round_the_same_corners_again_and_again_is_refused(osm_lane_dir, monkeypatch):
    from src.osm import block_child

    ways = [(i, refs * 300 if i == 10 else refs, tags) for i, refs, tags in G.WAYS] + G.LANE_WAYS
    assert any(len(refs) >= 600 for _i, refs, _t in ways), "the border way of the fixture has another number"
    path = _file(osm_lane_dir, ways=ways)
    with pytest.raises(pbf.PbfError, match="far more corners"):
        B.read_country(path, "ZZ")
    monkeypatch.setattr(block_child, "BORDER_CORNERS", 3)
    good = _file(osm_lane_dir, "good.osm.pbf")
    with pytest.raises(pbf.PbfError, match="far more corners"):
        block_child.border(block_child.Index(str(good), block_child.walk(str(good))), "ZZ")


@pytest.mark.parametrize("limit", ["MOST_SQUARES", "MOST_COMPARED"])
def test_a_border_whose_lines_zigzag_over_the_whole_country_is_refused_soon(monkeypatch, limit):
    """A file of 2 KB kept the app at work for minutes: every line passed through every row of the grid."""
    from src.osm import geometry

    comb = [((k % 2) * 1.0, (k // 20 * 8 + k / 5000) / 512) for k in range(400)]
    ring = [*comb, comb[0]]
    whole = geometry.Border([ring])
    assert whole.squares > 512 * 390 and whole.compared > 512 * 390
    monkeypatch.setattr(geometry, limit, 512 * 200)
    with pytest.raises(BorderError, match="far longer than a country's"):
        geometry.Border([ring])


@pytest.mark.parametrize("cut", ["pieces", "whole"])
def test_a_country_the_file_was_cut_through_is_refused_and_not_read_by_what_is_left_of_its_border(osm_lane_dir, cut):
    """Met on a file cut along the coast: the mainland's border was open, an enclave's ring was whole, and the country was read as that."""
    nodes = G._all_nodes() + [(60 + k, 0.11 + k / 1000, 0.11 + (k % 2) / 1000, {}) for k in range(3)]
    ways = [w for w in G.WAYS if w[0] != 11] + G.LANE_WAYS + [(15, [60, 61, 62, 60], {}), (16, [3, 4, 5, 6, 20, 21, 22, 23], {})]
    border = (G.RELATION[0], G.RELATION[1], [*G.RELATION[2], (15, "outer"), (16, "outer")])
    path = _file(osm_lane_dir, nodes=sorted(nodes), ways=ways, relations=[border])
    with pytest.raises(BorderError, match="could not be closed"):
        B.read_country(path, "ZZ") if cut == "pieces" else ingest.ingest_country(path, "ZZ", reader="python")


def test_a_reader_whose_app_is_gone_has_an_end():
    resource = pytest.importorskip("resource")
    code = (
        "import resource, sys; sys.path.insert(0, sys.argv[1]); from src.osm import block_child as C; C._allow_time(); "
        "print(resource.getrlimit(resource.RLIMIT_CPU)[0])"
    )
    said = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True, encoding="utf-8", check=True)
    assert resource and 3600 <= int(said.stdout) < 3700


def test_no_reader_starts_after_an_emergency_wipe_and_the_running_ones_end_with_the_others(osm_lane_dir, monkeypatch):
    from src.safety import children

    monkeypatch.setattr(children, "_NO_MORE", threading.Event())
    work = osm_lane_dir / "osm_work"
    work.mkdir()
    reader = B.Reader(work)
    try:
        children.start_no_more()
        children.end_every_child()
        assert reader._proc.wait(20) is not None
        with pytest.raises(B.ReadRefused, match="emergency wipe"):
            B.Reader(work)
    finally:
        reader.close()
    assert set() == B._LIVE


def test_a_version_the_store_cannot_hold_is_kept_as_not_known():
    from src.osm import block_child

    piece = object.__new__(block_child.Piece)
    piece.where = {c: i for i, c in enumerate(B.COLUMNS)}
    piece.alpha3 = "ZZZ"
    piece.begin()
    piece._row("n", 1, 2**64 - 1, None, {"shop": "yes"}, ("poi", "shop", "yes", False))
    ((filled, _values),) = piece.rows
    assert B.COLUMNS.index("version") not in filled


def test_a_work_folder_that_is_a_link_is_refused_and_what_it_leads_to_is_left_alone(osm_lane_dir, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "ZZZ-nodes.ids").write_text("keep", encoding="utf-8")
    try:
        (osm_lane_dir / "osm_work").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this system does not let the test make a link")
    with pytest.raises(B.ReadRefused, match="is a link"):
        B.read_country(_file(osm_lane_dir), "ZZ")
    B.forget("ZZZ")
    assert [p.name for p in outside.iterdir()] == ["ZZZ-nodes.ids"] and (outside / "ZZZ-nodes.ids").read_text(encoding="utf-8") == "keep"


def test_a_link_in_the_work_folder_is_replaced_and_never_written_through(osm_lane_dir, small_pieces):
    mine = osm_lane_dir / "mine.txt"
    mine.write_text("keep", encoding="utf-8")
    work = osm_lane_dir / "osm_work"
    work.mkdir()
    try:
        (work / "ZZZ-nodes.ids").symlink_to(mine)
    except OSError:
        pytest.skip("this system does not let the test make a link")
    B.read_country(_file(osm_lane_dir), "ZZ")
    assert mine.read_text(encoding="utf-8") == "keep"


# --------------------------------------------------------------------------- #
#  the disk
# --------------------------------------------------------------------------- #
def test_the_indexes_stop_before_the_disk_is_full_and_the_read_stands(osm_lane_dir, small_pieces):
    from src.osm.completeness import countries

    ended = [False]
    with pytest.raises(B.DiskFull):
        B.read_country(
            _file(osm_lane_dir), "ZZ", on_complete=lambda r: ended.__setitem__(0, True), free_disk=lambda p: 5 if ended[0] else 1 << 40
        )
    assert _country()["status"] == "complete" and [c["indexes_missing"] for c in countries()] == [True]


def test_a_large_answer_needs_its_own_room_on_the_disk(osm_lane_dir, small_pieces):
    with pytest.raises(B.DiskFull):
        B.read_country(_file(osm_lane_dir), "ZZ", free_disk=lambda p: B.KEEP_FREE + 10)


# --------------------------------------------------------------------------- #
#  the older ways in and out
# --------------------------------------------------------------------------- #
def test_a_whole_cut_from_a_file_without_the_country_leaves_a_finished_one_as_it_was(osm_lane_dir):
    path = _file(osm_lane_dir)
    B.read_country(path, "ZZ")
    before, rows = _country(), _rows()
    bad = _file(osm_lane_dir, "bad.osm.pbf", relations=G.LANE_RELATIONS)
    with pytest.raises(BorderError):
        ingest.ingest_country(bad, "ZZ", reader="python")
    assert _country() == before and _rows() == rows


def test_a_whole_cut_removes_the_work_files_of_a_read_that_did_not_finish(osm_lane_dir, small_pieces):
    path = _file(osm_lane_dir, size=2)
    stopping, progress = _stop_after(4)
    with pytest.raises(B.ReadStopped):
        B.read_country(path, "ZZ", readers=1, stopping=stopping, on_progress=progress)
    assert list((osm_lane_dir / "osm_work").glob("ZZZ-*"))
    ingest.ingest_country(path, "ZZ", reader="python")
    assert not list((osm_lane_dir / "osm_work").glob("ZZZ-*"))


def test_a_whole_cut_that_is_killed_leaves_no_place_to_go_on_from(osm_lane_dir, small_pieces, monkeypatch):
    path = _file(osm_lane_dir, size=2)
    stopping, progress = _stop_after(6)
    with pytest.raises(B.ReadStopped):
        B.read_country(path, "ZZ", readers=1, stopping=stopping, on_progress=progress)
    seen = []

    class Killed(BaseException):
        pass

    def scan(self, *_a, **_k):
        with store.lane_session("osm") as s:  # what a process killed here leaves behind
            seen.append((B.unfinished(s.query(OsmCountry).one()), s.query(OsmObject).count()))
        raise Killed

    monkeypatch.setattr(type(ingest.open_extract(path, reader="python")), "scan", scan)
    with pytest.raises(Killed):
        ingest.ingest_country(path, "ZZ", reader="python")
    assert seen == [(None, 0)]


def test_a_panic_wipe_ends_the_readers():
    """They hold the extract and their work files open, and Windows deletes no open file."""
    from src.safety import panic
    from tests.js_source_helper import python_function_source

    body = python_function_source(Path(panic.__file__).read_text(encoding="utf-8"), "_close_database_now")
    told, found = body.index("stop_jobs_and_close(0.0)"), body.index('sys.modules.get("src.osm.block_read")')
    assert told < found < body.index("kill_live_readers()"), "a reader could be started again after it was ended"
