"""Row 1365: the reader that goes through an extract in pieces (``src/osm/block_read.py``, ``src/osm/block_child.py``).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The reference is the cut the app already had (``ingest_country``): the same extract must give the same rows, column for column.
Then what the old cut could not do: stop and go on, survive a crash between two pieces, read a second time without hiding the
country, and leave alone what another country holds.
"""

from __future__ import annotations

import json
import subprocess
import sys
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
    assert rep.counts["shared"] == {"YYY": {"n": 1, "w": 1, "r": [101]}}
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
        assert not any(k.startswith("OO_") for k in kw["env"])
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
