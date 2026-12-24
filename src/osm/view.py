"""What the map draws of the OSM lane in one view, under published caps (S05-04 S6, Q822 = a).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Q822 = a: «Canvas 2D with published level-of-detail caps (points per view, polygon vertices per
zoom), degrading to clusters, never to a frozen tab.» The caps are this module's constants and
travel with every answer, so the legend hover states the numbers the drawing obeyed:

* :data:`POINTS_PER_VIEW` -- above this many objects in the view, NO object is sent: the view
  is cut into a :data:`CLUSTER_GRID` x :data:`CLUSTER_GRID` lattice and each occupied cell comes
  back as one cluster with its exact count. Every object is counted in some cluster; none is
  dropped to make the picture lighter.
* :data:`VERTICES_PER_VIEW` -- the shapes (roads, buildings, water, land use, power lines) are
  first thinned to the view: a vertex closer than one :data:`SIMPLIFY_PX`-th of the view's width
  to the last one kept is skipped (the first and last always stay), and a shape smaller than
  that is sent as its point. If the thinned shapes still exceed the budget, every shape is sent
  as its point instead, and the answer says so (``shapes: "points"``).

THE PYRAMID. Counting a country's tens of millions of objects on every pan would take seconds
(measured: 1.8 s for two million synthetic objects over a France-sized box, the live R*Tree
grouping in :func:`view`'s last branch). So the clusters of a wide view come from
``osm_view_cells``, one row per occupied cell at each of :data:`PYRAMID_LEVELS`, built once per
ingest: the finest level from the R*Tree, each coarser one from the level below. A view picks the
finest level whose cells are at least its width over :data:`CLUSTER_GRID`.

THE INDEX. An R*Tree (``osm_rtree``, SQLite's own module, present in SQLCipher too) holds each
object's bounding box, built from ``osm.db`` after every complete ingest, beside the search
indexes. ``osm_view_indexes`` records which ingest each country's rows were built from, so a
re-ingest is noticed and rebuilt, never served stale.

The time each answer took is measured here and returned (``seconds``); the page adds its own
drawing time. Both are shown in the legend hover, so the caps are read beside what they cost
on the machine in front of the reader. The reference-VM figures are the operator's run.

NOTHING HERE TOUCHES THE NETWORK: it reads ``osm.db`` and nothing else.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

#: Objects in one view above which the view is drawn as clusters (Q822's points per view).
#: 8,000 objects with their shapes is about 1.2 MiB of JSON over loopback and 0.14 s to read
#: (measured on a synthetic two-million-object country in the sandbox, 2026-09-29).
POINTS_PER_VIEW = 8000
#: Shape vertices in one view above which every shape is drawn as its point.
VERTICES_PER_VIEW = 60000
#: Cells per side of the cluster lattice.
CLUSTER_GRID = 40
#: The thinning tolerance is the view's width divided by this (about one screen pixel).
SIMPLIFY_PX = 1600
#: The cluster pyramid's levels: level L cuts the globe into cells 360 / 2**L degrees a side.
#: The finest (17) is about 0.0027 degrees, some 300 m; a view narrower than
#: CLUSTER_GRID of those cells is clustered live from the R*Tree instead.
PYRAMID_LEVELS = range(2, 18)
#: Objects read, and boxes written, in one transaction of the index build.
READ_PAGE = 20_000

CLUSTER_EDGE = (
    "A cluster counts every object in its grid cell, so a cell on the edge of the view also "
    "counts the objects just beyond it."
)
CAPS_METHOD = (
    "Up to {points} objects in a view are drawn one by one; more are drawn as clusters on a "
    "{grid} by {grid} grid, each with its exact count. Shapes are thinned to about one screen "
    "pixel; above {vertices} vertices in a view every shape is drawn as its point."
)

_DDL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS osm_rtree USING rtree("
    "id, min_lon, max_lon, min_lat, max_lat)",
)


class ViewError(ValueError):
    """A view box that is not four ordered coordinates on the globe."""


def _ensure(session) -> None:
    from sqlalchemy import text

    for ddl in _DDL:
        session.execute(text(ddl))


# --------------------------------------------------------------------------- #
#  The index                                                                   #
# --------------------------------------------------------------------------- #


def _box(lat, lon, geom) -> tuple[float, float, float, float] | None:
    """``(min_lon, max_lon, min_lat, max_lat)`` from a way's shape, else its point."""
    from src.osm.geometry import decode_coords

    if geom:
        pts = decode_coords(geom)
        if pts:
            lats = [p[0] for p in pts]
            lons = [p[1] for p in pts]
            return (min(lons), max(lons), min(lats), max(lats))
    if lat is None or lon is None:
        return None
    return (lon, lon, lat, lat)


def build_view_index(alpha3: str, *, stopping: Callable[[], bool] | None = None) -> dict:
    """(Re)build one complete country's rows in the R*Tree. Reads ``osm.db``; opens nothing else.

    A page of objects at a time, each its own transaction (row 1365, as ``places.build_search_index``): a large country was read
    whole into memory and held ``osm.db`` for the whole build. The country's index row goes first and comes back last."""
    from src.osm.lane_work import lane_work

    with lane_work(stopping):
        return _build_view_index(alpha3, stopping or (lambda: False))


def _build_view_index(alpha3: str, stopping: Callable[[], bool]) -> dict:
    from sqlalchemy import literal_column, select, text

    from src.osm.lane_models import OsmCountry, OsmViewIndex, country_basis, osm_objects_table
    from src.osm.lane_work import LaneStopped
    from src.versioned import store

    t0 = time.monotonic()
    t = osm_objects_table
    rows = no_box = 0
    with store.lane_session("osm") as s:
        country = s.query(OsmCountry).filter_by(alpha3=alpha3).one_or_none()
        if country is None or country.status != "complete":
            raise ValueError("not-ingested")
        basis = country_basis(country)
        _ensure(s)
        s.query(OsmViewIndex).filter_by(alpha3=alpha3).delete()
        # A re-ingest writes new row ids, so the old ones are cleared by absence as well as
        # by country: an id no object holds any more is never drawn.
        s.execute(text("DELETE FROM osm_rtree WHERE id NOT IN (SELECT id FROM osm_objects)"))
        s.execute(
            text("DELETE FROM osm_rtree WHERE id IN (SELECT id FROM osm_objects WHERE country_alpha3 = :a)"),
            {"a": alpha3},
        )
    # The unary plus: see ``places.build_search_index`` (the row id drives the page, not the country index).
    country_col: Any = literal_column(f"+{t.name}.country_alpha3")
    query = select(t.c.id, t.c.lat, t.c.lon, t.c.geom).where(country_col == alpha3)
    last = -1
    while True:
        if stopping():
            raise LaneStopped
        buf: list[dict] = []
        with store.lane_session("osm") as s:
            page = s.execute(query.where(t.c.id > last).order_by(t.c.id).limit(READ_PAGE)).all()
            for oid, lat, lon, geom in page:
                box = _box(lat, lon, geom)
                if box is None:
                    no_box += 1
                    continue
                buf.append({"i": oid, "a": box[0], "b": box[1], "c": box[2], "d": box[3]})
            if buf:
                s.execute(text("INSERT INTO osm_rtree VALUES (:i, :a, :b, :c, :d)"), buf)
        if not page:
            break
        last = page[-1][0]
        rows += len(buf)
    with store.lane_session("osm") as s:
        _build_pyramid(s, alpha3)
        row = OsmViewIndex(alpha3=alpha3)
        row.basis_ingest, row.rows, row.no_box = basis, rows, no_box
        row.built_at = datetime.now(UTC)
        row.seconds = round(time.monotonic() - t0, 3)
        s.add(row)
    return {"alpha3": alpha3, "rows": rows, "no_box": no_box}


def cell_size(level: int) -> float:
    return 360.0 / (2**level)


def _build_pyramid(s, alpha3: str) -> None:
    """The finest level from the R*Tree centres, then each coarser level from the one below."""
    from sqlalchemy import text

    s.execute(text("DELETE FROM osm_view_cells WHERE alpha3 = :a"), {"a": alpha3})
    top = PYRAMID_LEVELS[-1]
    s.execute(
        text(
            "INSERT INTO osm_view_cells (alpha3, level, cx, cy, n, slat, slon) "
            "SELECT :a, :lv, CAST(((min_lon + max_lon) / 2 + 180) / :sz AS INTEGER) AS gx, "
            "CAST(((min_lat + max_lat) / 2 + 90) / :sz AS INTEGER) AS gy, count(*), "
            "sum((min_lat + max_lat) / 2), sum((min_lon + max_lon) / 2) FROM osm_rtree "
            "WHERE id IN (SELECT id FROM osm_objects WHERE country_alpha3 = :a) GROUP BY gx, gy"
        ),
        {"a": alpha3, "lv": top, "sz": cell_size(top)},
    )
    for lv in reversed(PYRAMID_LEVELS[:-1]):
        s.execute(
            text(
                "INSERT INTO osm_view_cells (alpha3, level, cx, cy, n, slat, slon) "
                "SELECT :a, :lv, cx / 2 AS gx, cy / 2 AS gy, sum(n), sum(slat), sum(slon) "
                "FROM osm_view_cells WHERE alpha3 = :a AND level = :fine GROUP BY gx, gy"
            ),
            {"a": alpha3, "lv": lv, "fine": lv + 1},
        )


def refresh_view_indexes(*, stopping: Callable[[], bool] | None = None) -> dict:
    """Build the view rows of every complete country whose rows do not match its ingest."""
    from src.osm.lane_models import OsmCountry, OsmViewIndex, country_basis
    from src.versioned import store

    if not store.lane_exists("osm"):
        return {}
    todo = []
    with store.lane_session("osm") as s:
        built = {r.alpha3: r.basis_ingest for r in s.query(OsmViewIndex)}
        for c in s.query(OsmCountry).filter_by(status="complete"):
            basis = country_basis(c)
            if built.get(c.alpha3, "-") != basis:
                todo.append(c.alpha3)
    return {a3: build_view_index(a3, stopping=stopping) for a3 in todo}


# --------------------------------------------------------------------------- #
#  One view                                                                    #
# --------------------------------------------------------------------------- #


def caps() -> dict[str, Any]:
    return {
        "points_per_view": POINTS_PER_VIEW,
        "vertices_per_view": VERTICES_PER_VIEW,
        "cluster_grid": CLUSTER_GRID,
        "simplify_px": SIMPLIFY_PX,
        "method": CAPS_METHOD,
        "cluster_edge": CLUSTER_EDGE,
    }


def parse_bbox(w: float, s: float, e: float, n: float) -> tuple[float, float, float, float]:
    for v in (w, s, e, n):
        if v != v:  # NaN
            raise ViewError("a coordinate is not a number")
    w, e = max(-180.0, w), min(180.0, e)
    s, n = max(-90.0, s), min(90.0, n)
    if not (w < e and s < n):
        raise ViewError("the view box must run west < east and south < north")
    return w, s, e, n


def thin(coords: list[tuple[float, float]], tol: float) -> list[tuple[float, float]]:
    """Skip a vertex closer than ``tol`` degrees to the last one kept; first and last stay."""
    if len(coords) <= 2:
        return list(coords)
    out = [coords[0]]
    t2 = tol * tol
    for p in coords[1:-1]:
        q = out[-1]
        if (p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 >= t2:
            out.append(p)
    out.append(coords[-1])
    return out


def view(w: float, s: float, e: float, n: float) -> dict[str, Any]:
    """What to draw of the lane in the box ``w, s, e, n`` (degrees). Reads ``osm.db`` only."""
    from sqlalchemy import text

    from src.osm.geometry import decode_coords
    from src.osm.lane_models import OsmViewIndex, osm_objects_table
    from src.osm.tags import column_name
    from src.versioned import store

    w, s, e, n = parse_bbox(w, s, e, n)
    t0 = time.monotonic()
    out: dict[str, Any] = {"bbox": [w, s, e, n], "caps": caps()}
    if not store.lane_exists("osm"):
        return {**out, "status": "no-lane", "total": 0, "seconds": 0.0}
    hit = "max_lon >= :w AND min_lon <= :e AND max_lat >= :s AND min_lat <= :n"
    p = {"w": w, "s": s, "e": e, "n": n}
    with store.lane_session("osm") as ses:
        if not ses.query(OsmViewIndex).count():
            return {**out, "status": "not-indexed", "total": 0, "seconds": 0.0}
        _ensure(ses)
        # Every map states the date of the OpenStreetMap data it draws (0.6 gate, row 259): the
        # street layer always did; the object and cluster layers drew undated.
        out["vintage"] = _vintage(_countries_in_box(ses, out["bbox"]))
        few: int = ses.execute(
            text(f"SELECT count(*) FROM (SELECT 1 FROM osm_rtree WHERE {hit} LIMIT :cap)"),  # nosec B608 # hit is a constant clause; values are bound
            {**p, "cap": POINTS_PER_VIEW + 1},
        ).scalar_one()
        if few > POINTS_PER_VIEW:
            want = (e - w) / CLUSTER_GRID
            fit = [lv for lv in PYRAMID_LEVELS if cell_size(lv) >= want]
            lv = fit[-1] if fit else PYRAMID_LEVELS[0]
            # Sizes halve level by level, so only a view finer than the finest level fails this.
            if cell_size(lv) <= 2 * want:
                sz = cell_size(lv)
                rows = ses.execute(
                    text(
                        "SELECT sum(n), sum(slat), sum(slon) FROM osm_view_cells WHERE level = :lv "
                        "AND cx BETWEEN :x0 AND :x1 AND cy BETWEEN :y0 AND :y1 GROUP BY cx, cy ORDER BY cy, cx"
                    ),
                    {"lv": lv, "x0": int((w + 180) // sz), "x1": int((e + 180) // sz),
                     "y0": int((s + 90) // sz), "y1": int((n + 90) // sz)},
                ).all()
                clusters = [{"n": int(c), "lat": round(la / c, 6), "lon": round(lo / c, 6)} for c, la, lo in rows]
                out["level"] = lv
            else:
                cw, ch = (e - w) / CLUSTER_GRID, (n - s) / CLUSTER_GRID
                live = ses.execute(
                    text(
                        "SELECT min(:g - 1, max(0, CAST(((min_lon + max_lon) / 2 - :w) / :cw AS INTEGER))) AS cx, "  # nosec B608 # hit is a constant clause; values are bound
                        "min(:g - 1, max(0, CAST(((min_lat + max_lat) / 2 - :s) / :ch AS INTEGER))) AS cy, "
                        "count(*), avg((min_lat + max_lat) / 2), avg((min_lon + max_lon) / 2) "
                        f"FROM osm_rtree WHERE {hit} GROUP BY cx, cy ORDER BY cy, cx"
                    ),
                    {**p, "cw": cw, "ch": ch, "g": CLUSTER_GRID},
                ).all()
                clusters = [{"n": int(c), "lat": round(la, 6), "lon": round(lo, 6)} for _, _, c, la, lo in live]
                out["level"] = None
            out.update(status="clusters", total=sum(c["n"] for c in clusters), clusters=clusters)
        else:
            name = osm_objects_table.c[column_name("name")].name
            rows = ses.execute(
                text(
                    f"SELECT o.osm_type, o.osm_id, o.kind, o.lat, o.lon, o.geom, o.{name} "  # nosec B608 # name is a column name read from the table definition, never input
                    "FROM osm_rtree r JOIN osm_objects o ON o.id = r.id "
                    "WHERE r.max_lon >= :w AND r.min_lon <= :e AND r.max_lat >= :s AND r.min_lat <= :n "
                    "ORDER BY o.id"
                ),
                p,
            ).all()
            tol = (e - w) / SIMPLIFY_PX
            feats: list[dict[str, Any]] = []
            vertices = 0
            for otype, oid, kind, lat, lon, geom, label in rows:
                f: dict[str, Any] = {"o": f"{otype}/{oid}", "k": kind}
                if label:
                    f["name"] = label
                shape = decode_coords(geom) if geom else None
                if shape:
                    lats = [q[0] for q in shape]
                    lons = [q[1] for q in shape]
                    if max(lats) - min(lats) >= tol or max(lons) - min(lons) >= tol:
                        thinned = thin(shape, tol)
                        f["c"] = [[round(a, 6), round(b, 6)] for a, b in thinned]
                        vertices += len(thinned)
                if lat is not None and lon is not None:
                    f["p"] = [round(lat, 6), round(lon, 6)]
                if "c" in f or "p" in f:
                    feats.append(f)
            shapes = "shapes"
            if vertices > VERTICES_PER_VIEW:
                shapes = "points"
                for f in feats:
                    f.pop("c", None)
                feats = [f for f in feats if "p" in f]
            out.update(status="objects", total=len(rows), objects=feats, vertices=vertices, shapes=shapes)
    out["seconds"] = round(time.monotonic() - t0, 3)
    return out


# --------------------------------------------------------------------------- #
#  The street layer (S07-02 S2, Q821 = b, Q822)                                #
# --------------------------------------------------------------------------- #

#: The widest view, in degrees of longitude, the street layer serves. About 22 km at the equator
#: and 15 km at 48 degrees north: wide enough for a town, narrow enough that a dense city's roads
#: stay within the caps once the smallest classes are dropped. A wider view is the object layer's.
STREET_VIEW_MAX_DEG = 0.2

#: The street classes, MOST important first, by the stored ``highway`` value only (Q809's road is
#: a way with ``highway=*``; the value is ``osm_objects.primary_value``). Over a cap, classes are
#: dropped from the END of this tuple, one whole class at a time, and the answer names each one
#: dropped. A value in no class falls in the last, ``other``, and is the first to go.
#: Pinned by tests/test_osm_streets.py: reordering it is a visible change, never a silent one.
STREET_CLASSES: tuple[tuple[str, frozenset[str]], ...] = (
    ("motorway", frozenset({"motorway", "motorway_link"})),
    ("trunk", frozenset({"trunk", "trunk_link"})),
    ("primary", frozenset({"primary", "primary_link"})),
    ("secondary", frozenset({"secondary", "secondary_link"})),
    ("tertiary", frozenset({"tertiary", "tertiary_link"})),
    ("minor", frozenset({"unclassified", "residential", "living_street", "road"})),
    ("service", frozenset({"service", "pedestrian", "busway", "track"})),
    ("path", frozenset({"footway", "path", "cycleway", "bridleway", "steps", "corridor"})),
    ("other", frozenset()),
)

STREETS_METHOD = (
    "Streets are drawn from the roads in this computer's OpenStreetMap data, never from a tile "
    "server. Up to {points} roads and {vertices} vertices are drawn in a view; above either, the "
    "least important road classes are left out one whole class at a time, in a fixed order "
    "(paths first, motorways last), and the legend names each class left out."
)


def street_class(value: str | None) -> int:
    """The index in :data:`STREET_CLASSES` of a stored ``highway`` value; unknown is ``other``."""
    for i, (_, values) in enumerate(STREET_CLASSES):
        if value in values:
            return i
    return len(STREET_CLASSES) - 1


def _iso(d: datetime | None) -> str | None:
    if d is None:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=UTC)).isoformat()


def _vintage(rows: list[Any]) -> list[dict[str, Any]]:
    """Each country's data date as the legend states it, from the one source every OSM surface reads (row 286, R775)."""
    from src.osm.lane_models import country_data_date

    out = []
    for c in rows:
        d = country_data_date(c)
        out.append({"alpha3": c.alpha3, "extract_date": d["extract"], "last_diff": d["last_diff"],
                    "diff_sequence": d["diff_sequence"], "updates": d["updates"]})
    return out


def _countries_in_box(ses: Any, view_box: list[float]) -> list[Any]:
    """The lane's countries whose data can be in ``view_box`` (west, south, east, north): their border's box meets it.

    Read from the country rows (a handful), never from the objects, so the cluster view that
    reads no object still names its data's date. A row whose border box is not recorded (a cut
    still running, or one that failed before its border) is KEPT: its objects may be on the map,
    and listing a date too many is honest where leaving one out is not. Any status is kept for
    the same reason: a cut's objects are written as it goes, under the extract date of its row.
    """
    from src.osm.lane_models import OsmCountry

    west, south, east, north = view_box
    out = []
    for c in ses.query(OsmCountry).order_by(OsmCountry.alpha3):
        try:
            box = (json.loads(c.border_json) if c.border_json else {}).get("bbox")
        except (ValueError, AttributeError):
            box = None
        if isinstance(box, list) and len(box) == 4:
            min_lat, min_lon, max_lat, max_lon = (float(x) for x in box)   # Border.bbox's order
            if max_lon < west or min_lon > east or max_lat < south or min_lat > north:
                continue
        out.append(c)
    return out


def streets(west: float, south: float, east: float, north: float) -> dict[str, Any]:
    """The roads to draw in the box ``west, south, east, north``, under the published caps. Reads ``osm.db`` only.

    ``status`` is ``streets`` (``roads`` drawn and ``drawn`` their count; of the kept classes, ``subpixel``
    roads are smaller than a pixel at this zoom and ``no_shape`` have no stored shape, both counted and
    not drawn; ``dropped`` names the classes left out),
    ``no-roads`` (the lane is ready and no road of it lies in the box), ``too-many`` (the most
    important class alone is over a cap: the caller draws the object layer's clusters and says so),
    or the object layer's ``no-lane`` / ``not-indexed``. ``vintage`` lists, for each country whose
    roads are in the box, its extract date and the timestamp of the last daily change applied:
    what the drawing is as of, never "current".
    """
    from sqlalchemy import text

    from src.osm.geometry import decode_coords
    from src.osm.lane_models import OsmCountry, OsmViewIndex, osm_objects_table
    from src.osm.tags import column_name
    from src.versioned import store

    x0, y0, x1, y1 = parse_bbox(west, south, east, north)
    if x1 - x0 > STREET_VIEW_MAX_DEG + 1e-9 or y1 - y0 > 2 * STREET_VIEW_MAX_DEG + 1e-9:
        # The height is bounded too, so a direct call cannot scan a whole meridian strip.
        raise ViewError(f"the street layer serves views up to {STREET_VIEW_MAX_DEG} degrees wide and twice that tall")
    t0 = time.monotonic()
    out: dict[str, Any] = {
        "bbox": [x0, y0, x1, y1], "layer": "streets",
        "caps": {**caps(), "streets_method": STREETS_METHOD, "street_view_max_deg": STREET_VIEW_MAX_DEG},
        "classes": [c for c, _ in STREET_CLASSES],
    }
    if not store.lane_exists("osm"):
        return {**out, "status": "no-lane", "total": 0, "seconds": 0.0}
    p = {"w": x0, "s": y0, "e": x1, "n": y1}
    hit = "r.max_lon >= :w AND r.min_lon <= :e AND r.max_lat >= :s AND r.min_lat <= :n AND o.kind = 'road'"
    with store.lane_session("osm") as ses:
        if not ses.query(OsmViewIndex).count():
            return {**out, "status": "not-indexed", "total": 0, "seconds": 0.0}
        _ensure(ses)
        per_value = ses.execute(
            text(
                "SELECT o.primary_value, count(*), group_concat(DISTINCT o.country_alpha3) "  # nosec B608 # hit is a constant clause; values are bound
                f"FROM osm_rtree r JOIN osm_objects o ON o.id = r.id WHERE {hit} GROUP BY o.primary_value"
            ),
            p,
        ).all()
        counts = [0] * len(STREET_CLASSES)
        countries: set[str] = set()
        for value, c, a3s in per_value:
            counts[street_class(value)] += int(c)
            countries.update(x for x in (a3s or "").split(",") if x)
        total = sum(counts)
        out["counts"] = dict(zip(out["classes"], counts, strict=True))
        out["total"] = total
        out["vintage"] = _vintage(
            ses.query(OsmCountry).filter(OsmCountry.alpha3.in_(sorted(countries))).order_by(OsmCountry.alpha3).all()
            if countries else []
        )
        if not total:
            out.update(status="no-roads", roads=[], dropped=[])
            out["seconds"] = round(time.monotonic() - t0, 3)
            return out
        # The count cap first: keep whole classes from the top while they fit.
        keep = 0
        running = 0
        for i, c in enumerate(counts):
            if running + c > POINTS_PER_VIEW:
                break
            running += c
            keep = i + 1
        name = osm_objects_table.c[column_name("name")].name
        tol = (x1 - x0) / SIMPLIFY_PX
        roads: list[dict[str, Any]] = []
        vertices = 0
        subpixel = no_shape = 0
        # Nothing to read when the kept classes hold no road (the too-many case below).
        if sum(counts[:keep]):
            rows = ses.execute(
                text(
                    f"SELECT o.osm_type, o.osm_id, o.primary_value, o.geom, o.{name} "  # nosec B608 # name is a column name read from the table definition, never input
                    f"FROM osm_rtree r JOIN osm_objects o ON o.id = r.id WHERE {hit} ORDER BY o.id"
                ),
                p,
            ).all()
            by_class: list[list[dict[str, Any]]] = [[] for _ in STREET_CLASSES]
            verts = [0] * len(STREET_CLASSES)
            subs = [0] * len(STREET_CLASSES)
            bare = [0] * len(STREET_CLASSES)
            for otype, oid, value, geom, label in rows:
                k = street_class(value)
                if k >= keep:
                    continue
                shape = decode_coords(geom) if geom else None
                if not shape or len(shape) < 2:
                    bare[k] += 1
                    continue
                lats = [q[0] for q in shape]
                lons = [q[1] for q in shape]
                if max(lats) - min(lats) < tol and max(lons) - min(lons) < tol:
                    subs[k] += 1
                    continue
                thinned = thin(shape, tol)
                f: dict[str, Any] = {"o": f"{otype}/{oid}", "k": k, "v": value,
                                     "c": [[round(a, 6), round(b, 6)] for a, b in thinned]}
                if label:
                    f["name"] = label
                by_class[k].append(f)
                verts[k] += len(thinned)
            # Then the vertex cap: still whole classes, still from the top.
            kept = 0
            for i in range(keep):
                if vertices + verts[i] > VERTICES_PER_VIEW:
                    break
                vertices += verts[i]
                kept = i + 1
            keep = kept
            for i in range(keep):
                roads.extend(by_class[i])
                subpixel += subs[i]
                no_shape += bare[i]
        if not sum(counts[:keep]):
            out.update(status="too-many", roads=[], dropped=[c for c, k in zip(out["classes"], counts, strict=True) if k])
        else:
            dropped = [out["classes"][i] for i in range(keep, len(STREET_CLASSES)) if counts[i]]
            out.update(status="streets", roads=roads, dropped=dropped, vertices=vertices,
                       drawn=len(roads), subpixel=subpixel, no_shape=no_shape)
    if out["status"] == "too-many":
        # Even the most important class present is over a cap: draw what the object layer draws
        # (clusters, or shapes as points), and keep the street answer's counts beside it.
        out["fallback"] = view(x0, y0, x1, y1)
    out["seconds"] = round(time.monotonic() - t0, 3)
    return out
