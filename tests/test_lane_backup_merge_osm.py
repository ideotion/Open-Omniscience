"""Living sources in a backup: the maps lane, copied country by country (R729, R739).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Two "machines" are two data directories, as in the wiki and law merge tests. Machine B cuts
the synthetic country from the committed fixture (and, where a test says so, applies a daily
change file to it); its maps lane is snapshotted as a backup member; machine A imports it.

R739: the country is the unit. A finished country A lacks is copied whole in one transaction;
a country both hold keeps A's copy whole and the backup's is counted (and reported when it is
newer); a country the backup never finished is never copied; nothing is replaced or deleted;
the first daily update after an import applies from the copied cursor.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from src.backup import lane_merge
from src.osm import apply as A
from src.osm import history, ingest
from src.osm.lane_models import (
    OsmCountry,
    OsmDiffRun,
    OsmHistoryChange,
    OsmHistoryCut,
    OsmObject,
    OsmSearchIndex,
    OsmTagChange,
    OsmViewIndex,
    country_basis,
)
from src.versioned import store
from src.versioned.models import VersionedChange, VersionedGap
from tests import test_osm_apply as T
from tests._osm_lane_helpers import FIXTURE

HISTORY = FIXTURE.parent / "synthetic-history.osm.pbf"


@pytest.fixture
def machines(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()

    def use(which: Path) -> None:
        store.dispose_all()
        monkeypatch.setenv("OO_DATA_DIR", str(which))
        store.create_lane("osm")

    store.dispose_all()
    yield a, b, use
    store.dispose_all()


def _cut_here(where: Path, *, day1: bool = False) -> None:
    path = T._extract(where)
    assert ingest.ingest_country(path, "ZZ", reader="python").status == "complete"
    if day1:
        rep = A.update_country("ZZ", T.Mirror(101, {101: T.DAY1}), workdir=where / "w", kill_switch=lambda: False)
        assert rep.outcome == "applied", rep.reason


def _snap(b: Path, use, tmp_path: Path, *, edit=None) -> Path:
    use(b)
    if edit is not None:
        con = sqlite3.connect(b / "osm.db")
        try:
            edit(con)
            con.commit()
        finally:
            con.close()
        store.dispose_lane("osm")
    snap = tmp_path / "snap" / "osm.db"
    entry = lane_merge.snapshot_lane_for_backup("osm", snap)
    assert entry["name"] == "lanes/osm.db"
    store.dispose_lane("osm")
    return snap


def _objects() -> dict:
    with store.lane_session("osm") as s:
        return {
            (o.osm_type, o.osm_id): {c.name: getattr(o, c.name) for c in OsmObject.__table__.columns if c.name != "id"}
            for o in s.query(OsmObject)
        }


def _country_row() -> dict | None:
    with store.lane_session("osm") as s:
        row = s.query(OsmCountry).filter_by(alpha3="ZZZ").one_or_none()
        if row is None:
            return None
        return {c.name: getattr(row, c.name) for c in OsmCountry.__table__.columns if c.name != "id"}


def _records() -> dict:
    with store.lane_session("osm") as s:
        return {
            "tag_changes": sorted((r.osm_type, r.osm_id, r.key, r.change, r.old_value, r.new_value) for r in s.query(OsmTagChange)),
            "runs": sorted((r.alpha3, r.sequence, r.diff_timestamp) for r in s.query(OsmDiffRun)),
            "feed": sorted((r.feed, r.change_ref, r.cursor_token) for r in s.query(VersionedChange)),
            "history": sorted((r.osm_type, r.osm_id, r.object_version, r.change, r.key or "") for r in s.query(OsmHistoryChange)),
            "cuts": sorted((r.alpha3, r.status) for r in s.query(OsmHistoryCut)),
        }


def _b_state(b: Path, use) -> tuple[dict, dict | None, dict]:
    use(b)
    return _objects(), _country_row(), _records()


def _db_path() -> str:
    from src.versioned.store import lane_path

    return str(lane_path("osm"))


def test_a_finished_country_this_machine_lacks_is_copied_whole_and_its_indexes_rebuilt(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b, day1=True)
    want_objects, want_country, want_records = _b_state(b, use)
    assert want_records["tag_changes"] and want_records["runs"] and want_records["feed"], "the fixture day writes change records"
    snap = _snap(b, use, tmp_path)

    use(a)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["tables"]["osm_countries"] == {"copied": 1, "kept_here": 0, "not_finished_in_backup": 0}
    assert rep["osm_copied"] == ["ZZZ"] and rep["osm_newer_in_backup"] == []
    assert _objects() == want_objects
    assert _country_row() == want_country, "the row comes with its diff cursor, border and counts"
    assert want_country["machine_json"], "row 1013: the kind of machine the cut ran on travels with the row"
    assert _records() == want_records
    assert rep["tables"]["osm_objects"]["inserted"] == len(want_objects)
    # The indexes a local cut builds at its end were built here, from the copied rows.
    with store.lane_session("osm") as s:
        basis = country_basis(s.query(OsmCountry).filter_by(alpha3="ZZZ").one())
        assert s.query(OsmSearchIndex).filter_by(alpha3="ZZZ").one().basis_ingest == basis
        assert s.query(OsmViewIndex).filter_by(alpha3="ZZZ").one().basis_ingest == basis

    # Importing the same backup again copies nothing and changes nothing.
    again = lane_merge.merge_lane_file("osm", snap, [None])
    assert again["tables"]["osm_countries"] == {"copied": 0, "kept_here": 1, "not_finished_in_backup": 0}
    assert again["osm_newer_in_backup"] == []
    assert _objects() == want_objects and _country_row() == want_country and _records() == want_records


def test_the_first_daily_update_after_the_import_applies_from_the_copied_cursor(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path)
    use(b)
    T_b = A.update_country("ZZ", T.Mirror(101, {101: T.DAY1}), workdir=b / "w", kill_switch=lambda: False)
    assert T_b.outcome == "applied"
    want = _objects()

    use(a)
    lane_merge.merge_lane_file("osm", snap, [None])
    rep = A.update_country("ZZ", T.Mirror(101, {101: T.DAY1}), workdir=a / "w", kill_switch=lambda: False)
    assert (rep.outcome, rep.from_sequence, rep.to_sequence) == ("applied", T.SEQ0, 101), rep.reason
    assert _objects() == want, "the copied country updates exactly as the machine that cut it does"


def test_a_country_copied_after_an_update_continues_from_that_update(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b, day1=True)
    snap = _snap(b, use, tmp_path)
    use(a)
    lane_merge.merge_lane_file("osm", snap, [None])
    rep = A.update_country("ZZ", T.Mirror(101, {101: T.DAY1}), workdir=a / "w", kill_switch=lambda: False)
    assert (rep.outcome, rep.to_sequence) == ("current", 101), "the copied cursor already stands at day 101"


def test_a_country_both_hold_keeps_this_copy_whole_and_a_newer_backup_copy_is_reported(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b, day1=True)
    snap = _snap(b, use, tmp_path)

    use(a)
    _cut_here(a)
    mine_objects, mine_country, mine_records = _objects(), _country_row(), _records()
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["tables"]["osm_countries"] == {"copied": 0, "kept_here": 1, "not_finished_in_backup": 0}
    assert rep["osm_newer_in_backup"] == ["ZZZ"], "the backup's copy stands at day 101, this one at the extract"
    assert (_objects(), _country_row(), _records()) == (mine_objects, mine_country, mine_records)


def test_an_older_backup_copy_is_counted_and_not_reported_newer(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path)
    use(a)
    _cut_here(a, day1=True)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["tables"]["osm_countries"]["kept_here"] == 1 and rep["osm_newer_in_backup"] == []


@pytest.mark.parametrize("status", ["failed", "ingesting"])
def test_a_country_the_backup_never_finished_is_never_copied(machines, tmp_path, status):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path, edit=lambda con: con.execute("UPDATE osm_countries SET status = ?", (status,)))
    use(a)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["tables"]["osm_countries"] == {"copied": 0, "kept_here": 0, "not_finished_in_backup": 1}
    assert _country_row() is None and _objects() == {}


def _ruin_a_way(con) -> None:
    con.execute("UPDATE osm_objects SET geom = x'05' WHERE id = (SELECT min(id) FROM osm_objects WHERE osm_type = 'w')")


def _ruin_a_kind(con) -> None:
    con.execute("UPDATE osm_objects SET kind = 'weapons' WHERE id = (SELECT max(id) FROM osm_objects)")


def _ruin_the_border(con) -> None:
    con.execute("UPDATE osm_countries SET border_rings = x'0102'")


def _ruin_the_alpha2(con) -> None:
    con.execute("UPDATE osm_countries SET alpha2 = 'FR'")


def _ruin_a_text_column(con) -> None:
    con.execute("UPDATE osm_objects SET t_name = x'00ff' WHERE id = (SELECT min(id) FROM osm_objects)")


def _ruin_the_other_tags(con) -> None:
    con.execute("UPDATE osm_objects SET other_tags = '[1, 2]' WHERE id = (SELECT min(id) FROM osm_objects)")


def _ruin_the_cursor(con) -> None:
    con.execute("UPDATE osm_countries SET diff_sequence = 7")


def _ruin_a_name_map(con) -> None:
    con.execute("""UPDATE osm_objects SET names = '{"name:en":{"x":[1,2]}}' WHERE id = (SELECT min(id) FROM osm_objects)""")


def _ruin_a_name(con) -> None:
    con.execute("UPDATE osm_objects SET t_name = CAST(x'c3' AS TEXT) WHERE id = (SELECT min(id) FROM osm_objects)")


def _ruin_the_country_name(con) -> None:
    con.execute("UPDATE osm_countries SET name = CAST(x'ff' AS TEXT)")


def _ruin_the_border_json(con) -> None:
    con.execute("UPDATE osm_countries SET border_json = CAST(x'7b2261223a22ff227d' AS TEXT)")


def _ruin_the_bbox(con) -> None:
    con.execute("""UPDATE osm_countries SET border_json = '{"bbox":["x",0,1,1]}'""")


def _a_shape_too_long_for_its_nodes(con) -> None:
    # 300 KB of continuation bytes: once a read whose cost grew with the square of its length.
    con.execute("UPDATE osm_objects SET geom = zeroblob(300000) WHERE id = (SELECT min(id) FROM osm_objects WHERE osm_type = 'w')")
    con.execute("UPDATE osm_objects SET geom = CAST(replace(CAST(geom AS TEXT), char(0), char(255)) AS BLOB) "
                "WHERE id = (SELECT min(id) FROM osm_objects WHERE osm_type = 'w')")


def _drop_an_object(con) -> None:
    con.execute("DELETE FROM osm_objects WHERE id = (SELECT max(id) FROM osm_objects)")


@pytest.mark.parametrize(
    ("ruin", "reason"),
    [
        (_ruin_a_way, "refused_unreadable"),
        (_ruin_a_kind, "refused_unreadable"),
        (_ruin_the_border, "refused_unreadable"),
        (_ruin_the_alpha2, "refused_unreadable"),
        (_ruin_a_text_column, "refused_unreadable"),
        (_ruin_the_other_tags, "refused_unreadable"),
        (_ruin_the_cursor, "refused_unreadable"),
        (_ruin_a_name_map, "refused_unreadable"),
        (_ruin_a_name, "refused_unreadable"),
        (_ruin_the_country_name, "refused_unreadable"),
        (_ruin_the_border_json, "refused_unreadable"),
        (_ruin_the_bbox, "refused_unreadable"),
        (_a_shape_too_long_for_its_nodes, "refused_unreadable"),
        (_drop_an_object, "refused_incomplete"),
    ],
)
def test_a_country_that_fails_a_readers_checks_is_refused_and_nothing_of_it_is_kept(machines, tmp_path, ruin, reason):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path, edit=ruin)
    use(a)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    counts = rep["tables"]["osm_countries"]
    assert counts["copied"] == 0 and counts[reason] == 1, counts
    assert _country_row() is None and _objects() == {} and _records()["feed"] == []


def test_the_side_texts_of_a_copied_country_are_text_or_absent(machines, tmp_path):
    """The country comes, every table it brings can be read whole, and what is left out is exactly what was damaged."""
    a, b, use = machines
    use(b)
    _cut_here(b, day1=True)
    _, _, want = _b_state(b, use)
    assert len(want["tag_changes"]) >= 3 and want["feed"]
    bad = "CAST(x'ff' AS TEXT)"

    def edit(con) -> None:
        first, second = (r[0] for r in con.execute("SELECT id FROM osm_tag_changes ORDER BY id LIMIT 2"))
        con.execute(f"UPDATE osm_tag_changes SET old_value = {bad}, new_value = {bad}, object_event = {bad} WHERE id = ?", (first,))
        con.execute(f"UPDATE osm_tag_changes SET key = {bad} WHERE id = ?", (second,))
        con.execute(f"UPDATE osm_countries SET machine_json = {bad}")
        con.execute("UPDATE osm_diff_runs SET counts_json = x'7b7d'")
        con.execute(f"UPDATE versioned_changes SET cursor_token = {bad}, external_id = {bad}")
        con.execute(
            "INSERT INTO versioned_gaps (feed, detected_at, reason, from_token) SELECT feed, recorded_at, 'rebaseline', "
            f"{bad} FROM versioned_changes LIMIT 1"
        )
        con.execute(f"INSERT INTO versioned_gaps (feed, detected_at, reason) SELECT feed, recorded_at, {bad} FROM versioned_changes LIMIT 1")

    snap = _snap(b, use, tmp_path, edit=edit)
    use(a)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["tables"]["osm_countries"]["copied"] == 1
    got = _records()
    assert len(got["tag_changes"]) == len(want["tag_changes"]) - 1, "a change with no readable key says nothing"
    assert [(f, ref) for f, ref, _ in got["feed"]] == [(f, ref) for f, ref, _ in want["feed"]]
    assert all(token is None for _, _, token in got["feed"])
    country = _country_row()
    assert country is not None and country["machine_json"] is None
    with store.lane_session("osm") as s:
        assert all(r.counts_json is None for r in s.query(OsmDiffRun))
        assert [(c.old_value, c.new_value, c.object_event) for c in s.query(OsmTagChange)].count((None, None, None)) == 1
        assert [(g.reason, g.from_token) for g in s.query(VersionedGap)] == [("rebaseline", None)]


_COPIED = (OsmCountry, OsmHistoryCut, OsmHistoryChange, OsmTagChange, OsmDiffRun, VersionedChange, VersionedGap, OsmObject)


def _read_everything() -> int:
    """Every row of every copied table, read as the app reads it and written as a page is sent."""
    n = 0
    with store.lane_session("osm") as s:
        for model in _COPIED:
            for row in s.query(model):
                cells = {c.name: getattr(row, c.name) for c in model.__table__.columns}
                for name, v in cells.items():
                    if name.endswith("_json") and v:
                        json.loads(v)
                    cells[name] = v.hex() if isinstance(v, bytes) and name in ("geom", "border_rings") else v
                    assert not isinstance(cells[name], bytes), (model.__table__.name, name)
                json.dumps(cells, default=str, ensure_ascii=False, allow_nan=False).encode("utf-8")
                n += 1
    return n


@pytest.mark.parametrize("model", _COPIED, ids=lambda m: m.__table__.name)
def test_whatever_one_column_of_a_backup_holds_everything_copied_can_be_read(machines, tmp_path, model):
    """Each column in turn, so one added later is asked too; of the many tag columns of the objects, one of each type."""
    import shutil

    a, b, use = machines
    use(b)
    assert ingest.ingest_country(FIXTURE, "ZZ", reader="python").status == "complete"
    if model in (OsmTagChange, OsmDiffRun, VersionedChange, VersionedGap):
        _records_of_a_day()
    else:
        assert history.ingest_history(HISTORY, FIXTURE, "ZZ", reader="python").status == "complete"
    snap = _snap(b, use, tmp_path)
    columns, types = [], set()
    for c in model.__table__.columns:
        kind = str(c.type.compile()), c.nullable, c.name.startswith("t_")
        if c.name != "id" and (model is not OsmObject or not c.name.startswith("t_") or kind not in types):
            types.add(kind)
            columns.append((c.name, "DATE" in kind[0]))
    table, damaged = model.__table__.name, tmp_path / "damaged.db"
    # Every copy lands in one machine: a country it took is removed again, so the next one is copied and not kept.
    use(a)
    for name, is_time in columns:
        for value in ("CAST(x'ff' AS TEXT)", "x'ff'", "9e999", "'{\"a\": \"\\ud800\"}'", "CAST(x'323032352d30312d30312030303a30303a303000ff' AS TEXT)",
                      "CAST(x'7b2261223a2262227d00' AS TEXT)"):
            shutil.copy2(snap, damaged)
            con = sqlite3.connect(damaged)
            try:
                try:
                    assert con.execute(f'UPDATE "{table}" SET "{name}" = {value} WHERE id = (SELECT min(id) FROM "{table}")').rowcount == 1
                except sqlite3.IntegrityError:
                    continue  # the schema itself does not take it
                con.commit()
            finally:
                con.close()
            try:
                rep = lane_merge.merge_lane_file("osm", damaged, [None])
            except lane_merge.LaneMergeError:
                assert is_time, (name, value)
            else:
                assert not is_time and not rep.get("owed"), (name, value, rep["tables"]["osm_countries"])
            _read_everything()
            store.dispose_lane("osm")
            con = sqlite3.connect(_db_path())
            try:
                for m in _COPIED:
                    con.execute(f'DELETE FROM "{m.__table__.name}"')
                con.commit()
            finally:
                con.close()
            store.dispose_lane("osm")
    lane_merge.merge_lane_file("osm", snap, [None])
    assert _read_everything() > 10, "the undamaged backup still comes whole"


def _records_of_a_day() -> None:
    """One record of each kind a daily update leaves, beside the country just cut."""
    from datetime import UTC, datetime

    at = datetime(2026, 1, 2, tzinfo=UTC)
    with store.lane_session("osm") as s:
        s.add(OsmTagChange(osm_type="n", osm_id=1, key="name", change="modified", old_value="a", new_value="b", country_alpha3="ZZZ",
                           recorded_at=at, diff_timestamp=at, object_version=2, object_event="created"))
        s.add(OsmDiffRun(alpha3="ZZZ", sequence=101, diff_timestamp=at, applied_at=at, bytes_fetched=1, fetch_seconds=1.0,
                         apply_seconds=1.0, counts_json="{}"))
        feed = f"{A.FEED_PREFIX}ZZZ"
        s.add(VersionedChange(change_ref="r1", feed=feed, change_kind="edit", recorded_at=at))
        s.add(VersionedGap(feed=feed, detected_at=at, reason="rebaseline"))
        s.commit()


@pytest.mark.parametrize(
    ("when", "comes"),
    [
        *((f"2025-01-11 00:00:00{rest}", True) for rest in ("", ".5", ".123456", ".123456789", "+00:00", ".123456+00:00")),
        *((f"2025-01-11 00:00:00{rest}", False) for rest in (" ", ".", ".12x", ".5+00:005", "\n", "   Z", "+01:00", "+00:00+00:00", ".1234567890", "\0")),
        ("0000-06-01 00:00:00.000000", False),
        ("0001-01-01 00:00:00.000000", True),
        ("9999-12-31 23:59:59.999999", True),
        ("2025-01-31 23:59:59.999999", True),
        ("2025-02-30 00:00:00", False),
        ("2025-01-11 24:00:00", False),
        ("2025-01-11 00:00:00" + " " * 40, False),
        ("2025-01-11", False),
        ("2025-01-11T00:00:00", False),
    ],
)
def test_a_time_comes_only_in_a_shape_this_build_reads_back(machines, tmp_path, when, comes):
    a, b, use = machines
    use(b)
    assert ingest.ingest_country(FIXTURE, "ZZ", reader="python").status == "complete"
    snap = _snap(b, use, tmp_path, edit=lambda con: con.execute("UPDATE osm_objects SET timestamp = ?", (when,)))
    use(a)
    if comes:
        assert lane_merge.merge_lane_file("osm", snap, [None])["tables"]["osm_countries"]["copied"] == 1
        assert _read_everything() > 10
    else:
        with pytest.raises(lane_merge.LaneMergeError, match="timestamp"):
            lane_merge.merge_lane_file("osm", snap, [None])
        assert _country_row() is None


def test_a_very_long_text_is_checked_in_about_its_own_size(machines, tmp_path, monkeypatch):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path, edit=lambda con: con.execute(
        "UPDATE osm_objects SET t_name = replace(hex(zeroblob(2000000)), '0', 'a') WHERE id = (SELECT min(id) FROM osm_objects)"))
    use(a)
    seen: list[int] = []
    real = lane_merge._is_text
    monkeypatch.setattr(lane_merge, "_is_text", lambda raw, json_too: (seen.append(len(raw)), real(raw, json_too))[1])
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["tables"]["osm_countries"]["copied"] == 1
    assert sorted(seen)[-1] == 4_000_000 and sum(n > 1_000_000 for n in seen) == 1, "each cell is looked at once, alone"


def _with_an_index_of_before(path: Path, index: str, create: str | None, update: str) -> None:
    """``update`` the file at ``path`` while its ``index`` keeps what it held before."""
    def on(*statements: tuple) -> None:
        con = sqlite3.connect(path)
        try:
            con.execute("PRAGMA writable_schema = ON")
            for sql, *args in statements:
                con.execute(sql, *args)
            con.commit()
        finally:
            con.close()

    if create:
        on((create,))
    con = sqlite3.connect(path)
    try:
        row = con.execute("SELECT type, name, tbl_name, rootpage, sql FROM sqlite_master WHERE name = ?", (index,)).fetchone()
    finally:
        con.close()
    on(("DELETE FROM sqlite_master WHERE name = ?", (index,)))
    on((update,))
    on(("INSERT INTO sqlite_master (type, name, tbl_name, rootpage, sql) VALUES (?, ?, ?, ?, ?)", row))


@pytest.mark.parametrize(
    ("index", "create", "update"),
    [
        ("more", 'CREATE INDEX more ON osm_objects (country_alpha3, CAST("t_name" AS BLOB), "t_name")',
         "UPDATE osm_objects SET t_name = CAST(x'ff' AS TEXT)"),
        ("more", "CREATE INDEX more ON osm_objects (country_alpha3, geom, node_count)", "UPDATE osm_objects SET geom = x'05' WHERE osm_type = 'w'"),
        ("ix_versioned_change_entity_time", None, "UPDATE versioned_changes SET occurred_at = '2025-13-01 00:00:00'"),
        ("more", "CREATE INDEX more ON osm_objects (timestamp)", "UPDATE osm_objects SET timestamp = '2025-13-01 00:00:00'"),
        ("more", "CREATE INDEX more ON osm_countries (alpha3, name)", "UPDATE osm_countries SET name = CAST(x'ff' AS TEXT)"),
    ],
)
def test_the_checks_read_the_tables_and_not_an_index(machines, tmp_path, index, create, update):
    a, b, use = machines
    use(b)
    assert ingest.ingest_country(FIXTURE, "ZZ", reader="python").status == "complete"
    _records_of_a_day()
    snap = _snap(b, use, tmp_path)
    _with_an_index_of_before(snap, index, create, update)
    use(a)
    try:
        counts = lane_merge.merge_lane_file("osm", snap, [None])["tables"]["osm_countries"]
        assert counts["copied"] == 0 and counts["refused_unreadable"] == 1, counts
    except lane_merge.LaneMergeError as exc:
        assert "timestamp" in str(exc) and ("timestamp" in update or "occurred_at" in update)
    assert _country_row() is None and _objects() == {}


def test_a_country_listed_more_than_once_is_refused_once_and_the_others_come(machines, tmp_path, monkeypatch):
    a, b, use = machines
    use(b)
    _cut_here(b)

    def edit(con) -> None:
        create = con.execute("SELECT sql FROM sqlite_master WHERE name = 'osm_countries'").fetchone()[0]
        names = ", ".join(f'"{r[1]}"' for r in con.execute("PRAGMA table_info(osm_countries)") if r[1] not in ("id", "alpha3"))
        assert "UNIQUE (alpha3)" in create
        con.execute("ALTER TABLE osm_countries RENAME TO before")
        con.execute(create.replace("UNIQUE (alpha3)", "CHECK (1)"))
        con.execute(f'INSERT INTO osm_countries (alpha3, {names}) SELECT alpha3, {names} FROM before')
        for _ in range(20):
            con.execute(f"INSERT INTO osm_countries (alpha3, {names}) SELECT 'ABW', {names} FROM before")
        con.execute("DROP TABLE before")

    snap = _snap(b, use, tmp_path, edit=edit)
    looked: list[str] = []
    real = lane_merge._osm_validate
    monkeypatch.setattr(lane_merge, "_osm_validate", lambda conn, alpha3, live: (looked.append(alpha3), real(conn, alpha3, live))[1])
    use(a)
    counts = lane_merge.merge_lane_file("osm", snap, [None])["tables"]["osm_countries"]
    assert (counts["copied"], counts["refused_unreadable"], looked) == (1, 1, ["ZZZ"]), counts


@pytest.mark.parametrize(("error", "count", "owed"), [("IntegrityError", "refused_unreadable", None), ("OperationalError", "not_copied_database_error", True)])
def test_one_country_that_fails_in_an_encrypted_store_does_not_stop_the_others(machines, tmp_path, monkeypatch, error, count, owed):
    from sqlcipher3 import dbapi2

    a, b, use = machines
    monkeypatch.delenv("OO_DB_PLAINTEXT", raising=False)
    monkeypatch.setattr("src.database.connect._passphrase", "machine pass", raising=False)
    use(b)
    _cut_here(b)
    with store.lane_session("osm") as s:
        have = s.query(OsmCountry).one()
        cells = {c.name: getattr(have, c.name) for c in OsmCountry.__table__.columns if c.name != "id"}
        s.add(OsmCountry(**{**cells, "alpha2": "AW", "alpha3": "ABW", "counts_json": None}))
        s.commit()
    snap = _snap(b, use, tmp_path)
    real = lane_merge._osm_copy_country

    def copy(conn, alpha3, *rest):
        if alpha3 == "ABW":
            raise getattr(dbapi2, error)("as a damaged country fails")
        return real(conn, alpha3, *rest)

    monkeypatch.setattr(lane_merge, "_osm_copy_country", copy)
    use(a)
    rep = lane_merge.merge_lane_file("osm", snap, ["machine pass"])
    counts = rep["tables"]["osm_countries"]
    assert (counts["copied"], counts[count], rep.get("owed")) == (1, 1, owed), rep
    assert _country_row() is not None


@pytest.mark.parametrize("table", [m.__table__.name for m in _COPIED])
def test_a_column_spelled_in_other_letters_refuses_the_maps_part(machines, tmp_path, table):
    a, b, use = machines
    use(b)
    assert ingest.ingest_country(FIXTURE, "ZZ", reader="python").status == "complete"
    snap = _snap(b, use, tmp_path)
    con = sqlite3.connect(snap)
    try:
        name = next(r[1] for r in con.execute(f'PRAGMA table_info("{table}")') if r[2] == "DATETIME")
        con.execute(f'ALTER TABLE "{table}" RENAME COLUMN "{name}" TO "{name.upper()}"')
        con.commit()
    finally:
        con.close()
    use(a)
    with pytest.raises(lane_merge.LaneMergeError, match="spelled otherwise"):
        lane_merge.merge_lane_file("osm", snap, [None])
    assert _country_row() is None and _objects() == {}


@pytest.mark.parametrize(
    ("raw", "json_too", "want"),
    [
        (b'{"name:en":"x"}', 1, 1),
        (b'{"name:en":"\\ud83d\\ude00"}', 1, 1),
        (b'{"name:en":"\\ud800"}', 1, 0),
        (b'{"name:en":"x"}\0', 1, 0),
        ("é\0é".encode(), 0, 1),
        (b"\xff", 0, 0),
        (None, 0, 0),
        (b"[" * 32 + b"]" * 32, 2, 1),
        (b"[" * 33 + b"]" * 33, 2, 0),
        (b'{"bbox":[1],"bbox":["x"]}', 2, 0),
        (b"[1e999]", 2, 0),
        (b"[" + b" " * lane_merge._OSM_TEXT_BYTES + b"]", 2, 0),
    ],
)
def test_what_a_cell_of_text_may_hold(raw, json_too, want):
    assert lane_merge._is_text(raw, json_too) == want


def test_a_country_row_with_no_readable_name_does_not_stop_the_others(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b)

    def edit(con) -> None:
        cols = [r[1] for r in con.execute("PRAGMA table_info(osm_countries)") if r[1] not in ("id", "alpha3", "status")]
        names = ", ".join(cols)
        for alpha3, status in (("CAST(x'ff' AS TEXT)", "status"), ("'QQQ'", "CAST(x'ff' AS TEXT)")):
            con.execute(f"INSERT INTO osm_countries (alpha3, status, {names}) SELECT {alpha3}, {status}, {names} FROM osm_countries "
                        "WHERE alpha3 = 'ZZZ'")

    snap = _snap(b, use, tmp_path, edit=edit)
    use(a)
    counts = lane_merge.merge_lane_file("osm", snap, [None])["tables"]["osm_countries"]
    assert (counts["copied"], counts["refused_unreadable"], counts["not_finished_in_backup"]) == (1, 1, 1), counts


@pytest.mark.parametrize(
    "ruin",
    [
        "UPDATE osm_history_changes SET new_value = CAST(x'ff' AS TEXT) WHERE id = (SELECT min(id) FROM osm_history_changes)",
        "UPDATE osm_history_changes SET key = CAST(x'c3' AS TEXT), old_value = CAST(x'a9' AS TEXT) "
        "WHERE id = (SELECT min(id) FROM osm_history_changes)",
        "UPDATE osm_history_cuts SET history_name = CAST(x'ff' AS TEXT)",
        "UPDATE osm_history_cuts SET error = x'01'",
    ],
)
def test_a_damaged_history_text_refuses_the_country(machines, tmp_path, ruin):
    a, b, use = machines
    use(b)
    assert ingest.ingest_country(FIXTURE, "ZZ", reader="python").status == "complete"
    assert history.ingest_history(HISTORY, FIXTURE, "ZZ", reader="python").status == "complete"
    snap = _snap(b, use, tmp_path, edit=lambda con: con.execute(ruin))
    use(a)
    counts = lane_merge.merge_lane_file("osm", snap, [None])["tables"]["osm_countries"]
    assert counts["copied"] == 0 and counts["refused_unreadable"] == 1, counts
    assert _country_row() is None and _objects() == {} and _records()["history"] == []


def test_an_object_this_lane_already_holds_under_another_country_refuses_the_copy(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path)
    use(b)
    taken = next(iter(_objects()))
    use(a)
    con = sqlite3.connect(_db_path())
    try:
        con.execute(
            "INSERT INTO osm_objects (osm_type, osm_id, country_alpha3, kind, notable) VALUES (?, ?, 'FRA', 'poi', 0)", taken
        )
        con.commit()
    finally:
        con.close()
    store.dispose_lane("osm")
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["tables"]["osm_countries"]["refused_shares_objects"] == 1
    assert _country_row() is None
    assert list(_objects()) == [taken], "only this machine's own row is there"


def test_a_finished_history_cut_travels_with_its_country(machines, tmp_path):
    a, b, use = machines
    use(b)
    assert ingest.ingest_country(FIXTURE, "ZZ", reader="python").status == "complete"
    assert history.ingest_history(HISTORY, FIXTURE, "ZZ", reader="python").status == "complete"
    want = _records()
    assert want["history"] and want["cuts"] == [("ZZZ", "complete")]
    snap = _snap(b, use, tmp_path)
    use(a)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["osm_history_copied"] == ["ZZZ"]
    assert _records()["history"] == want["history"] and _records()["cuts"] == want["cuts"]


def test_an_unfinished_history_cut_stays_behind_and_the_country_still_comes(machines, tmp_path):
    a, b, use = machines
    use(b)
    assert ingest.ingest_country(FIXTURE, "ZZ", reader="python").status == "complete"
    assert history.ingest_history(HISTORY, FIXTURE, "ZZ", reader="python").status == "complete"
    snap = _snap(b, use, tmp_path, edit=lambda con: con.execute("UPDATE osm_history_cuts SET status = 'failed'"))
    use(a)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["tables"]["osm_countries"]["copied"] == 1 and rep["osm_history_copied"] == []
    assert _records()["history"] == [] and _records()["cuts"] == []


def test_a_backup_from_a_build_with_more_tag_columns_waits_for_that_build(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path, edit=lambda con: con.execute("ALTER TABLE osm_objects ADD COLUMN t_future TEXT"))
    use(a)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["tables"]["osm_countries"]["made_by_a_newer_version"] == 1
    assert _country_row() is None


def test_the_import_report_says_when_the_backup_holds_a_newer_copy():
    from src.backup.import_reports import _living_sources_markdown

    lines: list[str] = []
    _living_sources_markdown(lines, {"lanes": [{
        "kind": "osm", "state": "merged", "seconds": 1.0,
        "tables": {"osm_countries": {"copied": 0, "kept_here": 1, "not_finished_in_backup": 0}},
        "osm_newer_in_backup": ["ZZZ"],
    }]})
    text = "\n".join(lines)
    assert "Maps (OpenStreetMap): merged" in text
    assert "newer copy of 1 country" in text and "ZZZ" in text and "kept whole" in text


def test_a_backup_carrying_the_maps_store_credits_openstreetmap_and_the_odbl(tmp_path):
    """Q823 = a: OpenStreetMap's credit and the ODbL line wherever map data leaves the machine,
    and a backup that carries the maps store is such a place. Measured from the folder's own
    manifest, so a backup without the store carries no such line."""
    from src.backup.export_summary import export_facts

    def keys(members):
        d = tmp_path / f"dest{len(members)}"
        d.mkdir()
        (d / "volumes.json").write_text(json.dumps({"lane_members": members}), encoding="utf-8")
        return {line["key"] for line in export_facts(d)["attribution"]}

    assert "openstreetmap" not in keys([])
    got = keys([{"name": "lanes/osm.db", "kind": "osm"}, {"name": "lanes/wiki.db", "kind": "wiki"}])
    assert {"openstreetmap", "wikipedia"} <= got
    assert "openstreetmap" not in keys([{"name": "../osm.db", "kind": "osm"}]), "a member this build would not have written names nothing"


def test_an_encrypted_maps_store_rides_with_its_virtual_tables_and_merges(machines, tmp_path, monkeypatch):
    """The real path: the store is SQLCipher, and it holds the map's R*Tree and the search's
    full-text tables. The snapshot keeps the encryption, and the import opens it with its key."""
    import shutil

    from src.database.connect import is_encrypted_file

    a, b, use = machines
    monkeypatch.delenv("OO_DB_PLAINTEXT", raising=False)
    monkeypatch.setattr("src.database.connect._passphrase", "machine pass", raising=False)
    use(b)
    _cut_here(b, day1=True)
    want_objects, want_country, want_records = _b_state(b, use)
    snap = _snap(b, use, tmp_path)
    assert is_encrypted_file(snap) is True
    staging = tmp_path / "staging"
    (staging / "lanes").mkdir(parents=True)
    shutil.copy2(snap, staging / "lanes" / "osm.db")
    use(a)
    rep = lane_merge.merge_staged_lanes(staging, [{"name": "lanes/osm.db", "kind": "osm", "sqlcipher": True}], ["machine pass"])
    assert rep["lanes"][0]["state"] == "merged", rep
    assert rep["lanes"][0]["tables"]["osm_countries"]["copied"] == 1
    assert (_objects(), _country_row(), _records()) == (want_objects, want_country, want_records)


def test_a_coordinate_number_longer_than_64_bits_is_refused_at_once():
    import time

    from src.osm.geometry import decode_coords, decode_rings

    t0 = time.monotonic()
    for decode in (decode_coords, decode_rings):
        with pytest.raises(ValueError):
            decode(b"\x01" + b"\xff" * 200_000)
    assert time.monotonic() - t0 < 1.0


def _a_db_edit(sql: str, *args) -> None:
    con = sqlite3.connect(_db_path())
    try:
        con.execute(sql, args)
        con.commit()
    finally:
        con.close()
    store.dispose_lane("osm")


def test_a_failure_half_way_through_the_copy_leaves_nothing_of_the_country(machines, tmp_path, monkeypatch):
    a, b, use = machines
    use(b)
    _cut_here(b, day1=True)
    snap = _snap(b, use, tmp_path)
    use(a)
    real = lane_merge._insert_select

    def failing(conn, table, **kw):
        if table == "versioned_changes":  # after the row, the objects, the tag changes and the runs
            raise sqlite3.IntegrityError("injected")
        return real(conn, table, **kw)

    monkeypatch.setattr(lane_merge, "_insert_select", failing)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["tables"]["osm_countries"]["refused_unreadable"] == 1 and not rep.get("owed")
    assert _country_row() is None and _objects() == {} and _records() == {k: [] for k in _records()}


def test_a_country_this_machine_could_not_write_is_owed_and_the_next_import_copies_it(machines, tmp_path, monkeypatch):
    import shutil

    a, b, use = machines
    use(b)
    _cut_here(b, day1=True)
    want = _b_state(b, use)
    snap = _snap(b, use, tmp_path)
    staging = tmp_path / "staging"
    (staging / "lanes").mkdir(parents=True)
    shutil.copy2(snap, staging / "lanes" / "osm.db")
    member = [{"name": "lanes/osm.db", "kind": "osm"}]
    use(a)
    real = lane_merge._insert_select

    def busy(conn, table, **kw):
        if table == "osm_diff_runs":
            raise sqlite3.OperationalError("database is locked")
        return real(conn, table, **kw)

    with monkeypatch.context() as m:
        m.setattr(lane_merge, "_insert_select", busy)
        rep = lane_merge.merge_staged_lanes(staging, member, [None])
    lane = rep["lanes"][0]
    assert lane["state"] == "partial" and lane["tables"]["osm_countries"]["not_copied_database_error"] == 1
    assert _country_row() is None and _objects() == {}
    lane_merge.mark_lanes_owed("d", member)
    lane_merge.record_lane_outcome("d", rep)
    assert lane_merge.lanes_pending("d") is True, "a partial lane keeps the backup owed"
    rep = lane_merge.merge_staged_lanes(staging, member, [None])
    assert rep["lanes"][0]["state"] == "merged"
    assert (_objects(), _country_row(), _records()) == want
    lane_merge.record_lane_outcome("d", rep)
    assert lane_merge.lanes_pending("d") is False


def test_a_gap_the_countrys_feed_published_travels_with_it(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path, edit=lambda con: con.execute(
        "INSERT INTO versioned_gaps (feed, detected_at, from_token, to_token, reason) "
        "VALUES ('osm-daily:ZZZ', '2025-02-01 00:00:00.000000', '90', '100', 'retention')"
    ))
    use(a)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["tables"]["versioned_gaps"]["inserted"] == 1
    from src.versioned.feed import open_gaps

    with store.lane_session("osm") as s:
        assert [(g.from_token, g.to_token, g.reason) for g in open_gaps(s, A.feed_name("ZZZ"))] == [("90", "100", "retention")]


def test_the_first_update_after_an_import_publishes_no_gap(machines, tmp_path):
    from src.versioned.feed import open_gaps

    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path)
    use(a)
    lane_merge.merge_lane_file("osm", snap, [None])
    A.update_country("ZZ", T.Mirror(101, {101: T.DAY1}), workdir=a / "w", kill_switch=lambda: False)
    with store.lane_session("osm") as s:
        assert open_gaps(s, A.feed_name("ZZZ")) == []


def test_a_backup_copy_dated_past_this_machines_clock_is_never_called_newer(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path, edit=lambda con: con.execute(
        "UPDATE osm_countries SET extract_vintage = '2999-01-01 00:00:00.000000', extract_sequence = 999"
    ))
    use(a)
    _cut_here(a)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["osm_newer_in_backup"] == []


def test_a_finished_backup_copy_of_a_cut_that_never_finished_here_is_said_apart(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path)
    use(a)
    _cut_here(a)
    _a_db_edit("UPDATE osm_countries SET status = 'failed'")
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["osm_unfinished_here"] == ["ZZZ"] and rep["osm_newer_in_backup"] == []
    from src.backup.import_reports import _living_sources_markdown

    lines: list[str] = []
    _living_sources_markdown(lines, {"lanes": [{**rep, "state": "merged"}]})
    assert "never finished" in "\n".join(lines)


def _collated_country_column(con) -> None:
    # Rebuild osm_objects with a NOCASE country column and split the country's rows in two spellings.
    sql = con.execute("SELECT sql FROM sqlite_master WHERE name = 'osm_objects'").fetchone()[0]
    con.execute("ALTER TABLE osm_objects RENAME TO old_objects")
    con.execute(sql.replace("country_alpha3 VARCHAR(3)", "country_alpha3 VARCHAR(3) COLLATE NOCASE", 1))
    con.execute("INSERT INTO osm_objects SELECT * FROM old_objects")
    con.execute("DROP TABLE old_objects")
    con.execute("UPDATE osm_objects SET country_alpha3 = 'zzz' WHERE id % 2 = 0")


def test_a_backup_table_declaring_a_collation_is_refused(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path, edit=_collated_country_column)
    use(a)
    with pytest.raises(lane_merge.LaneMergeError, match="collation"):
        lane_merge.merge_lane_file("osm", snap, [None])
    assert _country_row() is None and _objects() == {}


def test_a_country_holding_objects_outside_its_own_border_is_refused(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path, edit=lambda con: con.execute(
        "UPDATE osm_objects SET lat = 45.0, lon = 2.0 WHERE id = (SELECT min(id) FROM osm_objects WHERE osm_type = 'n')"
    ))
    use(a)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["tables"]["osm_countries"]["refused_outside_border"] == 1
    assert _country_row() is None and _objects() == {}


def test_a_country_with_no_stored_border_is_not_copied(machines, tmp_path):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path, edit=lambda con: con.execute("UPDATE osm_countries SET border_rings = NULL"))
    use(a)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["tables"]["osm_countries"]["not_copied_no_border"] == 1 and _country_row() is None


def test_a_cut_started_here_while_the_copy_was_checked_keeps_the_country(machines, tmp_path, monkeypatch):
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path)
    use(a)
    real = lane_merge._osm_validate

    def validate_then_cut_starts(conn, alpha3, live):
        out = real(conn, alpha3, live)
        conn.execute(
            "INSERT INTO main.osm_countries (alpha2, alpha3, status, started_at) VALUES ('ZZ', 'ZZZ', 'ingesting', '2026-01-01 00:00:00.000000')"
        )
        return out

    monkeypatch.setattr(lane_merge, "_osm_validate", validate_then_cut_starts)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    counts = rep["tables"]["osm_countries"]
    assert counts["kept_here"] == 1 and counts["copied"] == 0 and "refused_unreadable" not in counts
    assert rep["osm_unfinished_here"] == ["ZZZ"] and _objects() == {}


def test_row_1013_a_backup_from_a_build_before_the_machine_column_is_copied_with_no_machine(machines, tmp_path):
    """A lane file written before ``machine_json`` existed merges as before; its cut reads as not having recorded the machine."""
    a, b, use = machines
    use(b)
    _cut_here(b)
    snap = _snap(b, use, tmp_path)
    con = sqlite3.connect(snap)  # the backup's own file, after the snapshot: the build that wrote it had no such column
    try:
        con.execute("ALTER TABLE osm_countries DROP COLUMN machine_json")
        con.commit()
        assert "machine_json" not in {r[1] for r in con.execute("PRAGMA table_info(osm_countries)")}
    finally:
        con.close()

    use(a)
    rep = lane_merge.merge_lane_file("osm", snap, [None])
    assert rep["osm_copied"] == ["ZZZ"]
    row = _country_row()
    assert row is not None and row["machine_json"] is None and row["status"] == "complete"
