"""Row 1365: read one piece of an ``.osm.pbf`` at a time, in a child process that holds nothing of the app's.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Run as a SCRIPT by ``src/osm/block_read.py`` (``python -I -S <this file>``), like ``src/ingest/pdf_child.py``: an empty
environment, no site-packages, no database handle, no key, no settings, no network, no programs. It reads the extract and the
work files it is told to, and answers on stdout. The parent writes ``osm.db``.

WHY PIECES. An extract in the usual order (nodes, then ways, then relations, each by ascending id: ``Sort.Type_then_ID`` in its
header) is a list of independent blobs of about 8,000 objects. That order gives three things the whole-file passes of
``src/osm/ingest.py`` do not have: the start of the ways and of the relations is found by halving instead of by reading, several
processes can read at once, and a read that stops goes on from the piece it was at.

WHY MOST OF THE FILE COSTS LITTLE. A country is a small part of its continent's file. A node is refused on its raw latitude and
longitude, before its id, its tags or an object exist; a way is refused when its first vertex is not one of the nodes kept in
the box. Measured 2026-12-24 on a France file, one core: 690,000 nodes and 97,000 ways refused a second (pyosmium, one Python
object at a time: 110,000 nodes and 16,000 ways).

THE RULES ARE THE CUT'S OWN: ``tags.classify`` decides what is kept, ``geometry.Border`` what is inside, a way needs every one of
its vertices, a relation needs a member that was kept. ``tests/test_osm_block_read.py`` compares the rows with ``ingest_country``'s.
"""

from __future__ import annotations

import contextlib
import json
import mmap
import os
import socket
import struct
import sys
import time
from array import array
from bisect import bisect_left
from itertools import accumulate
from typing import Any

if __package__:
    from src.osm import pbf
    from src.osm import tags as T
    from src.osm.geometry import (
        Border,
        BorderError,
        decode_rings,
        encode_coords,
        encode_rings,
        mostly_open,
        representative_point,
        stitch,
    )
else:  # the script: this folder's own modules only, after the standard library (they import nothing else of the app's)
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    import pbf  # type: ignore[no-redef]
    import tags as T  # type: ignore[no-redef]
    from geometry import (  # type: ignore[no-redef]
        Border,
        BorderError,
        decode_rings,
        encode_coords,
        encode_rings,
        mostly_open,
        representative_point,
        stitch,
    )

NODE, WAY, RELATION = 0, 1, 2
#: The columns of a row, in the order the parent inserts them, before the tag columns.
STRUCTURAL = (
    "osm_type", "osm_id", "version", "timestamp", "country_alpha3", "kind", "notable", "primary_key", "primary_value",
    "lat", "lon", "geom", "node_count", "members",
)
_GEOM = STRUCTURAL.index("geom")
#: Rows in one answer frame: small, so the app reads each without holding its other threads up.
FRAME_ROWS = 2000
#: What one piece may unpack to, and what one answer may weigh. A piece of real data is 8 MB, unpacks to about 25 MB and answers with up to
#: about 100 MB; a few crafted kilobytes can stand for gigabytes of either, and the app holds an answer in its own memory.
UNPACKED_LIMIT = 512 * 1024 * 1024
ANSWER_LIMIT = 128 * 1024 * 1024
#: The largest number the map store holds.
_LARGEST = 2**63 - 1
#: The parts a border may have: joining them takes longer with the square of their number.
BORDER_WAYS = 100_000
#: The corners they may have together, far above a real one's (Austria: 127,930 on 2026-12-17).
BORDER_CORNERS = 3_000_000
#: Processor time one request may take: far above the longest real one. A reader whose app is gone and that has nothing to write ends by it.
CPU_SECONDS = 3600
#: What the kept-id and location files are searched through: one id in this many is held in memory.
FENCE = 512


class NotInOrder(pbf.PbfError):
    """The file does not list its nodes, ways and relations in that order, each by ascending id."""


# --------------------------------------------------------------------------- #
#  the file as blobs
# --------------------------------------------------------------------------- #
def walk(path: str, on_progress=None) -> array:
    """``offset, end`` of every data record, reading only the record headers. A file cut short raises."""
    with open(path, "rb") as fh:
        return _walk(fh, os.path.getsize(path), on_progress)


def _walk(fh, size: int, on_progress) -> array:
    out = array("q")
    pos = 0
    said = time.monotonic()
    while pos < size:
        fh.seek(pos)
        head = fh.read(4)
        if len(head) < 4:
            raise pbf.TruncatedExtract("the file ends inside a record length")
        (hlen,) = struct.unpack(">i", head)
        if hlen <= 0 or hlen > pbf._MAX_HEADER:
            raise pbf.PbfError(f"a BlobHeader of {hlen} bytes is not a valid .osm.pbf")
        hbuf = fh.read(hlen)
        if len(hbuf) < hlen:
            raise pbf.TruncatedExtract("the file ends inside a BlobHeader")
        btype, datasize = b"", 0
        for f, _w, v in pbf._fields(hbuf):
            if f == 1:
                btype = pbf._bytes(v)
            elif f == 3:
                datasize = int(v)  # type: ignore[arg-type]
        if datasize <= 0 or datasize > pbf._MAX_BLOB:
            raise pbf.PbfError(f"a Blob of {datasize} bytes is not a valid .osm.pbf")
        end = pos + 4 + hlen + datasize
        if end > size:
            raise pbf.TruncatedExtract("the file ends inside a Blob")
        if btype == b"OSMData":
            out.append(pos)
            out.append(end)
        pos = end
        if on_progress is not None and time.monotonic() - said > 1.0:
            said = time.monotonic()
            on_progress(pos, size)
    return out


def _blocks(fh, start: int, end: int):
    """The data blocks between two offsets that both stand at a record's edge."""
    fh.seek(start)
    pos = start
    unpacked = 0
    while pos < end:
        (hlen,) = struct.unpack(">i", fh.read(4))
        btype, datasize = b"", 0
        for f, _w, v in pbf._fields(fh.read(hlen)):
            if f == 1:
                btype = pbf._bytes(v)
            elif f == 3:
                datasize = int(v)  # type: ignore[arg-type]
        blob = fh.read(datasize)
        if len(blob) < datasize:
            raise pbf.TruncatedExtract("the file ends inside a Blob")
        pos += 4 + hlen + datasize
        if btype == b"OSMData":
            block = pbf._inflate(blob)
            unpacked += len(block)
            if unpacked > UNPACKED_LIMIT:
                raise pbf.PbfError("a stretch of this file unpacks to far more than a map file's does")
            yield pbf._Block(block)


def _items(blk):
    """``(kind, message)`` for every object message of a block; a dense group is one ``(NODE, group, True)``."""
    for g in blk.groups:
        for f, _w, v in pbf._fields(g):
            if f == 2:
                yield NODE, v, True
            elif f == 1:
                yield NODE, v, False
            elif f == 3:
                yield WAY, v, False
            elif f == 4:
                yield RELATION, v, False


def _first_field(msg: bytes, want: int) -> int:
    for f, _w, v in pbf._fields(msg):
        if f == want:
            return int(v)  # type: ignore[arg-type]
    return 0


def first_object(path: str, start: int, end: int) -> tuple[int, int]:
    """``(kind, id)`` of the first object of one blob; an empty blob is refused, because nothing can be placed by it."""
    with open(path, "rb") as fh:
        for blk in _blocks(fh, start, end):
            for kind, msg, dense in _items(blk):
                if kind == NODE and dense:
                    ids = next((v for f, _w, v in pbf._fields(msg) if f == 1), b"")
                    if ids:
                        return NODE, _signed(ids, 1)[0]
                elif kind == NODE:
                    return NODE, pbf._zz(_first_field(msg, 1))
                else:
                    return kind, _first_field(msg, 1)
    raise NotInOrder("a block of this file holds no object")


class Index:
    """The blobs of one file, and where the ways and the relations start (found by halving)."""

    def __init__(self, path: str, spans: array) -> None:
        self.path = path
        self.spans = spans
        self.n = len(spans) // 2
        self._first: dict[int, tuple[int, int]] = {}
        self.ways = self._bound(WAY)
        self.relations = self._bound(RELATION)
        self._one_kind_each()

    def first(self, i: int) -> tuple[int, int]:
        got = self._first.get(i)
        if got is None:
            got = self._first[i] = first_object(self.path, self.spans[2 * i], self.spans[2 * i + 1])
        return got

    def _bound(self, kind: int) -> int:
        lo, hi = 0, self.n
        while lo < hi:
            mid = (lo + hi) // 2
            if self.first(mid)[0] >= kind:
                hi = mid
            else:
                lo = mid + 1
        return lo

    def _one_kind_each(self) -> None:
        """Every published extract gives each kind blocks of its own; one that mixes them cannot be cut into pieces. Told before anything is
        written. In a file in the usual order, only the last block before each border can hold two kinds."""
        with open(self.path, "rb") as fh:
            for i in {self.ways - 1, self.relations - 1, self.n - 1}:
                if i >= 0 and len({kind for blk in _blocks(fh, self.spans[2 * i], self.spans[2 * i + 1]) for kind, _m, _d in _items(blk)}) > 1:
                    raise NotInOrder("a block of this file holds objects of two kinds")

    def part(self, kind: int) -> tuple[int, int]:
        return [(0, self.ways), (self.ways, self.relations), (self.relations, self.n)][kind]

    def holding(self, kind: int, ids: list[int]) -> dict[int, list[int]]:
        """Which blob would hold each id: ``{blob: [ids]}``."""
        lo0, hi0 = self.part(kind)
        out: dict[int, list[int]] = {}
        for i in sorted(ids):
            lo, hi = lo0, hi0
            while lo < hi:  # the last blob whose first id is not above ``i``
                mid = (lo + hi) // 2
                if self.first(mid)[1] <= i:
                    lo = mid + 1
                else:
                    hi = mid
            if lo > lo0:
                out.setdefault(lo - 1, []).append(i)
        return out


# --------------------------------------------------------------------------- #
#  the border
# --------------------------------------------------------------------------- #
def _is_country(t: dict[str, str], alpha2: str) -> bool:
    if t.get("boundary") != "administrative" or t.get("admin_level") != "2":
        return False
    return (t.get("ISO3166-1:alpha2") or t.get("ISO3166-1") or "").upper() == alpha2


def border(idx: Index, alpha2: str) -> dict[str, Any]:
    """The country's own relation, and its border as closed rings. The same choice and the same facts as ``ingest.build_border``."""
    with open(idx.path, "rb") as fh:
        return _border(fh, idx, alpha2)


def _border(fh, idx: Index, alpha2: str) -> dict[str, Any]:
    found = []
    a, b = idx.part(RELATION)
    for i in range(a, b):
        for blk in _blocks(fh, idx.spans[2 * i], idx.spans[2 * i + 1]):
            if "ISO3166-1:alpha2" not in blk.strings and "ISO3166-1" not in blk.strings:
                continue  # no object of this block can carry the key
            for kind, msg, _d in _items(blk):
                if kind == RELATION:
                    r = pbf._relation(blk, msg)
                    if _is_country(r.tags, alpha2):
                        found.append(r)
    if not found:
        if a == b:
            # Every published extract gives each kind blocks of its own; one that mixes them cannot be cut into pieces.
            raise NotInOrder("this file has no block that begins with a relation")
        return {"missing": True}
    rel = min(found, key=lambda r: r.id)
    want_ways = {m.ref for m in rel.members if m.type == "w" and m.role in ("outer", "inner", "")}
    if len(want_ways) > BORDER_WAYS:
        raise pbf.PbfError("the country's border has far more parts than any country's")
    ways: dict[int, tuple[int, ...]] = {}
    corners = 0
    for i, ids in idx.holding(WAY, list(want_ways)).items():
        wanted = set(ids)
        for blk in _blocks(fh, idx.spans[2 * i], idx.spans[2 * i + 1]):
            for kind, msg, _d in _items(blk):
                if kind == WAY and _first_field(msg, 1) in wanted:
                    w = pbf._way(blk, msg)
                    ways[w.id] = w.refs
                    corners += len(w.refs)
                    # A border passes each corner once, or twice where two of its parts meet. One that goes round the same few again and
                    # again costs its file nothing and the test of a point everything.
                    if corners > BORDER_CORNERS or len(w.refs) > 100 + 2 * len(set(w.refs)):
                        raise pbf.PbfError("the country's border has far more corners than any country's")
    coords: dict[int, tuple[float, float]] = {}
    for i, ids in idx.holding(NODE, list({n for refs in ways.values() for n in refs})).items():
        wanted = set(ids)
        for blk in _blocks(fh, idx.spans[2 * i], idx.spans[2 * i + 1]):
            for kind, msg, dense in _items(blk):
                if kind != NODE:
                    continue
                if not dense:
                    n = pbf._node(blk, msg)
                    if n.id in wanted:
                        coords[n.id] = (n.lat, n.lon)
                    continue
                # The three number runs only: building an object per node made this the slowest step of a long border.
                part = {f: v for f, _w, v in pbf._fields(msg)}
                places = [k for k, i in enumerate(accumulate(_signed(part.get(1)))) if i in wanted]
                if places:
                    ids_ = list(accumulate(_signed(part[1])))
                    lats, lons = list(accumulate(_signed(part[8]))), list(accumulate(_signed(part[9])))
                    for k in places:
                        coords[ids_[k]] = (blk.lat(lats[k]), blk.lon(lons[k]))
    rings_ids, dropped = stitch(ways[w] for w in sorted(ways))
    rings = []
    missing = 0
    for ring in rings_ids:
        pts = [coords[n] for n in ring if n in coords]
        if len(pts) != len(ring):
            missing += 1
            continue
        rings.append(pts)
    if mostly_open(ways.values(), rings):
        rings = []
    facts: dict[str, Any] = {
        "relation_id": rel.id, "relations_found": len(found), "member_ways": len(want_ways), "ways_found": len(ways),
        "rings": len(rings), "segments_left_open": dropped, "rings_missing_nodes": missing,
    }
    if rings:
        # The rings as they are stored, so the pieces, a resumed read and the daily update all place by the same line.
        stored = encode_rings(rings)
        b_ = Border(decode_rings(stored))
        facts.update(vertices=b_.vertices, bbox=list(b_.bbox), rings_hex=stored.hex())
    return facts


# --------------------------------------------------------------------------- #
#  the work files: ascending ids, and positions beside them
# --------------------------------------------------------------------------- #
class Ids:
    """A file of ascending 8-byte ids, searched where it lies (never read whole): :meth:`find` gives an id's place, or -1."""

    def __init__(self, path: str, count: int) -> None:
        self.n = count
        self._map = None
        self._mv: Any = array("q")
        if count:
            with open(path, "rb") as fh:
                self._map = mmap.mmap(fh.fileno(), count * 8, access=mmap.ACCESS_READ)
            self._mv = memoryview(self._map).cast("q")
        self._fence = array("q", (self._mv[i] for i in range(0, count, FENCE)))

    def find(self, i: int) -> int:
        k = bisect_left(self._fence, i + 1) - 1  # the last fence not above ``i``
        if k < 0:
            return -1
        lo = k * FENCE
        at = bisect_left(self._mv, i, lo, min(self.n, lo + FENCE))
        return at if at < self.n and self._mv[at] == i else -1


class Located(Ids):
    """The nodes kept in the box: ``positions`` holds latitude and longitude as whole ten-millionths of a degree."""

    def __init__(self, ids_path: str, pos_path: str, count: int) -> None:
        super().__init__(ids_path, count)
        self._pos: Any = array("i")
        if count:
            with open(pos_path, "rb") as fh:
                self._pmap = mmap.mmap(fh.fileno(), count * 8, access=mmap.ACCESS_READ)
            self._pos = memoryview(self._pmap).cast("i")

    def at(self, k: int) -> tuple[float, float]:
        return self._pos[2 * k] / 1e7, self._pos[2 * k + 1] / 1e7


# --------------------------------------------------------------------------- #
#  one piece
# --------------------------------------------------------------------------- #
def _run(value: int | bytes | None) -> bytes:
    """A packed field's bytes; a file that holds a single number there instead is damaged, and is said to be."""
    if value is None:
        return b""
    if isinstance(value, int):
        raise pbf.PbfError("a number where a run of numbers belongs")
    return value


def _signed(value: int | bytes | None, limit: int = 0) -> list[int]:
    """The packed zigzag varints of ``value``; the whole list, or its first ``limit``."""
    buf = _run(value)
    out: list[int] = []
    add = out.append
    n = shift = 0
    for c in buf:
        if c < 128:
            if shift:
                n |= c << shift
                add((n >> 1) ^ -(n & 1))
                n = shift = 0
            else:
                add((c >> 1) ^ -(c & 1))
            if limit and len(out) >= limit:
                return out
        else:
            n |= (c & 127) << shift
            shift += 7
            if shift > 70:
                raise pbf.PbfError("a varint longer than ten bytes")
    if shift:
        raise pbf.PbfError("a varint runs past the end of its message")
    return out


def _stamp(when) -> str | None:
    """The text SQLAlchemy's SQLite ``DateTime`` stores for the lane's UTC columns."""
    return None if when is None else when.strftime("%Y-%m-%d %H:%M:%S.000000")


class Piece:
    """Turns the blobs of one piece into rows. One per child, kept between pieces."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.path = cfg["path"]
        self.alpha3 = cfg["alpha3"]
        self.leave_out = frozenset(cfg.get("leave_out") or ())
        self.border = Border(decode_rings(bytes.fromhex(cfg["rings_hex"])))
        self.relation_id = cfg["relation_id"]
        cols = [*STRUCTURAL, *cfg["tag_columns"]]
        self.where = {c: i for i, c in enumerate(cols)}
        self.work = cfg["work"]
        self.located: Located | None = None
        self.kept: tuple[Ids, Ids] | None = None
        lo_lat, lo_lon, hi_lat, hi_lon = self.border.bbox
        self.box7 = tuple(round(x * 1e7) for x in (lo_lat, lo_lon, hi_lat, hi_lon))
        self.fh = open(self.path, "rb")  # noqa: SIM115 - kept for the child's life

    def begin(self) -> None:
        self.rows: list[tuple[tuple[int, ...], list[Any]]] = []  # the columns an object fills, and their values
        self.weight = 0
        self.geoms: list[bytes] = []
        self.counts: dict[str, int] = {}
        self.ids = array("q")
        self.pos = array("i")
        self.first: int | None = None
        self.last: int | None = None
        self.left = array("q")  # ids inside the border whose kind a person left out: no row, and still a member a relation is placed by

    def _fits(self, more: int) -> None:
        if self.weight + more > ANSWER_LIMIT:
            raise pbf.PbfError("the objects of a stretch of this file are far larger than a map file's are")

    def _count(self, key: str) -> None:
        self.counts[key] = self.counts.get(key, 0) + 1

    def _seen(self, i: int) -> None:
        if not 0 < i <= _LARGEST:
            raise pbf.PbfError("an object whose id no map file has")
        if self.last is not None and i <= self.last:
            raise NotInOrder("this file does not list its objects by ascending id")
        if self.first is None:
            self.first = i
        self.last = i

    def _leaves(self, i: int, kind: str) -> bool:
        """True for an object inside the border whose kind is left out: counted and remembered, never a row."""
        if kind not in self.leave_out:
            return False
        self._count("left_out")
        self.left.append(i)
        return True

    def _row(self, osm_type, osm_id, version, when, tags, cls, *, lat=None, lon=None, geom=None, n=None, members=None) -> None:
        kind, pkey, pval, notable = cls
        # Added up before a column is made of them: a block names a long text once and can point at it from thousands of tags.
        self._fits(sum(len(k) + len(v) for k, v in tags.items()))
        if version is not None and version > _LARGEST:  # -1, which is how some files write "not known", reads as this
            version = None
        row: dict[int, Any] = {
            k: v for k, v in enumerate((
                osm_type, osm_id, version, _stamp(when), self.alpha3, kind, 1 if notable else 0, pkey, pval, lat, lon,
                None if geom is None else len(geom), n, members,
            )) if v is not None
        }
        where = self.where
        for col, val in T.tag_columns(tags).items():
            if val is not None:
                row[where[col]] = val
                self.weight += len(val)
        if geom is not None:
            self.geoms.append(geom)
            self.weight += len(geom)
        filled = tuple(sorted(row))
        self.rows.append((filled, [row[k] for k in filled]))
        # The app makes a text of its own of every value: what an ordinary object fills is in the 200.
        self.weight += 200 + 64 * max(0, len(filled) - 20) + len(members or "")
        self._fits(0)
        self._count(kind)
        extended = row.get(where["other_tags"])
        if extended:
            self.counts["extended_bytes"] = self.counts.get("extended_bytes", 0) + len(extended.encode())

    # -- nodes ----------------------------------------------------------- #
    def nodes(self, start: int, end: int) -> None:
        for blk in _blocks(self.fh, start, end):
            for kind, msg, dense in _items(blk):
                if kind != NODE:
                    raise NotInOrder("a way or a relation stands among this file's nodes")
                if dense:
                    self._dense(blk, msg)
                else:
                    n = pbf._node(blk, msg)
                    self._seen(n.id)
                    self._node(n.id, n.version, n.timestamp, n.tags, round(n.lat * 1e7), round(n.lon * 1e7))

    def _node(self, i, version, when, tags, lat7: int, lon7: int) -> None:
        s, w, n, e = self.box7
        if not (s <= lat7 <= n and w <= lon7 <= e):
            return
        self.weight += 16
        self._fits(0)
        self.ids.append(i)
        self.pos.append(lat7)
        self.pos.append(lon7)
        if tags:
            self._tagged_node(i, version, when, tags, lat7 / 1e7, lon7 / 1e7)

    def _tagged_node(self, i, version, when, tags, lat: float, lon: float) -> None:
        self._count("nodes_in_bbox_tagged")
        cls = T.classify(tags, is_way=False)
        if cls[0] is None:
            return
        if not self.border.contains(lat, lon):
            self._count("outside_border")
            return
        if not self._leaves(i, cls[0]):
            self._row("n", i, version, when, tags, cls, lat=lat, lon=lon)

    def _dense(self, blk, msg: bytes) -> None:
        part = {f: v for f, _w, v in pbf._fields(msg)}
        if 8 not in part or 9 not in part or 1 not in part:
            if 1 not in part and 8 not in part and 9 not in part:
                return
            raise pbf.PbfError("a DenseNodes group whose id, lat and lon arrays disagree in length")
        lats = list(accumulate(_signed(part[8])))
        lons = list(accumulate(_signed(part[9])))
        raw_ids = _run(part[1])
        # As many ids as positions, counted without decoding them (a varint ends at the one byte below 128).
        count = len(lats)
        if len(lons) != count or _varints(raw_ids) != count:
            raise pbf.PbfError("a DenseNodes group whose id, lat and lon arrays disagree in length")
        s, w, n, e = self.box7
        if blk.gran == 100 and not blk.lat_off and not blk.lon_off:
            hits = [k for k, (y, x) in enumerate(zip(lats, lons, strict=True)) if s <= y <= n and w <= x <= e]
        else:
            lats = [round(blk.lat(y) * 1e7) for y in lats]
            lons = [round(blk.lon(x) * 1e7) for x in lons]
            hits = [k for k, (y, x) in enumerate(zip(lats, lons, strict=True)) if s <= y <= n and w <= x <= e]
        if not hits:
            return
        ids = list(accumulate(_signed(raw_ids)))
        for i in ids:
            self._seen(i)
        self.weight += 16 * len(hits)
        self._fits(0)
        for k in hits:
            self.ids.append(ids[k])
            self.pos.append(lats[k])
            self.pos.append(lons[k])
        kv = pbf._packed(_run(part.get(10)))
        if not kv:
            return
        info: tuple[list[int], list[int]] | None = None
        strings = blk.strings
        inside = set(hits)
        at = 0
        end = len(kv)
        for k in range(count):
            if at < end and kv[at] == 0:  # no tag on this node: the usual case
                at += 1
                continue
            tags: dict[str, str] = {}
            while at < end and kv[at] != 0:
                if k in inside:
                    tags[strings[kv[at]]] = strings[kv[at + 1]]
                at += 2
            at += 1
            if not tags:
                continue
            if info is None:
                info = self._info(part.get(5))
            versions, stamps = info
            self._tagged_node(
                ids[k], versions[k] if k < len(versions) else None, blk.when(stamps[k]) if k < len(stamps) else None,
                tags, lats[k] / 1e7, lons[k] / 1e7,
            )

    @staticmethod
    def _info(buf) -> tuple[list[int], list[int]]:
        versions: list[int] = []
        stamps: list[int] = []
        for f, _w, v in pbf._fields(buf or b""):
            if f == 1:
                versions = pbf._packed(v)  # type: ignore[arg-type]
            elif f == 2:
                stamps = list(accumulate(_signed(v)))  # type: ignore[arg-type]
        return versions, stamps

    # -- ways ------------------------------------------------------------ #
    def ways(self, start: int, end: int) -> None:
        if self.located is None:
            self.located = Located(self.work["ids"], self.work["positions"], self.work["located"])
        find, at = self.located.find, self.located.at
        for blk in _blocks(self.fh, start, end):
            for kind, msg, _d in _items(blk):
                if kind != WAY:
                    raise NotInOrder("a node or a relation stands among this file's ways")
                wid = 0
                keys = refs = None
                for f, _w, v in pbf._fields(msg):
                    if f == 1:
                        wid = int(v)  # type: ignore[arg-type]
                    elif f == 2:
                        keys = v
                    elif f == 8:
                        refs = v
                self._seen(wid)
                if not keys or not refs:
                    continue
                if find(_signed(refs, 1)[0]) < 0:  # type: ignore[arg-type]
                    continue  # its first vertex is outside the box: it can never have all of them
                way = pbf._way(blk, msg)
                cls = T.classify(way.tags, is_way=True)
                if cls[0] is None:
                    continue
                places = [find(r) for r in way.refs]
                if min(places) < 0:
                    self._count("ways_crossing_the_box")
                    continue
                pts = [at(k) for k in places]
                rp = representative_point(pts)
                if rp is None or not self.border.contains(*rp):
                    self._count("outside_border")
                    continue
                if self._leaves(wid, cls[0]):
                    continue
                self._row("w", wid, way.version, way.timestamp, way.tags, cls, lat=rp[0], lon=rp[1], geom=encode_coords(pts), n=len(pts))

    # -- relations ------------------------------------------------------- #
    def relations(self, start: int, end: int) -> None:
        if self.kept is None:
            self.kept = (Ids(self.work["kept_nodes_path"], self.work["kept_nodes"]), Ids(self.work["kept_ways_path"], self.work["kept_ways"]))
        nodes, ways = self.kept
        for blk in _blocks(self.fh, start, end):
            for kind, msg, _d in _items(blk):
                if kind != RELATION:
                    raise NotInOrder("a node or a way stands among this file's relations")
                rid = 0
                keys = refs = types = None
                for f, _w, v in pbf._fields(msg):
                    if f == 1:
                        rid = int(v)  # type: ignore[arg-type]
                    elif f == 2:
                        keys = v
                    elif f == 9:
                        refs = v
                    elif f == 10:
                        types = v
                self._seen(rid)
                if not keys:
                    continue
                if rid != self.relation_id and not any(
                    (t == 0 and nodes.find(r) >= 0) or (t == 1 and ways.find(r) >= 0)
                    for r, t in zip(accumulate(_signed(refs)), pbf._packed(_run(types)), strict=False)
                ):
                    continue
                rel = pbf._relation(blk, msg)
                cls = T.classify(rel.tags, is_way=False)
                if cls[0] is None or self._leaves(rid, cls[0]):
                    continue
                self._fits(sum(len(m.role) + 24 for m in rel.members))
                self._row(
                    "r", rid, rel.version, rel.timestamp, rel.tags, cls,
                    members=json.dumps([[m.type, m.ref, m.role] for m in rel.members], separators=(",", ":")),
                )

    def run(self, kind: int, start: int, end: int) -> None:
        self.begin()
        (self.nodes, self.ways, self.relations)[kind](start, end)


_CONTINUES = bytes(range(128, 256))


def _varints(buf: bytes) -> int:
    """How many varints end in ``buf``: the bytes below 128."""
    return len(buf.translate(None, _CONTINUES))


# --------------------------------------------------------------------------- #
#  the process
# --------------------------------------------------------------------------- #
def _refuse(*_a, **_k):
    raise OSError("refused in the map reader")


def guard(memory_bytes: int) -> None:
    """No core dump, a private-memory limit where the system enforces one, a lower priority, no network, no programs."""
    import subprocess

    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        if memory_bytes > 0 and sys.platform != "darwin":
            # Private memory only: the work files are mapped, and a country's can be larger than the whole limit.
            _soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
            cap = memory_bytes if hard == resource.RLIM_INFINITY else min(memory_bytes, hard)
            resource.setrlimit(resource.RLIMIT_DATA, (cap, cap))
    except Exception:  # noqa: BLE001,S110 - Windows has no resource module
        pass
    with contextlib.suppress(Exception):  # Windows: the parent starts it below normal priority
        os.nice(10)  # type: ignore[attr-defined]
    for name in ("socket", "create_connection", "getaddrinfo", "gethostbyname", "socketpair"):
        setattr(socket, name, _refuse)
    subprocess.Popen = _refuse  # type: ignore[assignment,misc]
    os.system = _refuse  # type: ignore[assignment]


def _allow_time() -> None:
    """:data:`CPU_SECONDS` from now, where the system counts them."""
    try:
        import resource

        used = resource.getrusage(resource.RUSAGE_SELF)
        _soft, hard = resource.getrlimit(resource.RLIMIT_CPU)
        want = int(used.ru_utime + used.ru_stime) + CPU_SECONDS
        resource.setrlimit(resource.RLIMIT_CPU, (want if hard == resource.RLIM_INFINITY else min(want, hard), hard))
    except Exception:  # noqa: BLE001,S110 - Windows has no resource module
        pass


def _read(stream, n: int) -> bytes | None:
    data = stream.read(n)
    return data if len(data) == n else None


def _request(stream) -> dict[str, Any] | None:
    """The next request, or None once the parent has closed the pipe (it stopped, or it is gone)."""
    head = _read(stream, 4)
    body = None if head is None else _read(stream, struct.unpack(">I", head)[0])
    return None if body is None else json.loads(body)


def _frame(stream, tag: bytes, payload: bytes) -> None:
    stream.write(tag + struct.pack(">I", len(payload)))
    stream.write(payload)


def _answer(out, piece: Piece) -> None:
    """Rows go out as ``[shapes, rows]``: a shape is the columns filled, and a row is its shape's place followed by its values."""
    g = 0
    for i in range(0, len(piece.rows), FRAME_ROWS):
        shapes: dict[tuple[int, ...], int] = {}
        rows, drawn = [], 0
        for filled, values in piece.rows[i : i + FRAME_ROWS]:
            rows.append([shapes.setdefault(filled, len(shapes)), *values])
            drawn += _GEOM in filled
        _frame(out, b"R", json.dumps([list(shapes), rows], ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace"))
        _frame(out, b"G", b"".join(piece.geoms[g : g + drawn]))
        g += drawn
    if piece.ids:
        _frame(out, b"I", piece.ids.tobytes())
        _frame(out, b"P", piece.pos.tobytes())
    if piece.left:
        _frame(out, b"L", piece.left.tobytes())
    _frame(out, b"E", json.dumps({"counts": piece.counts, "first": piece.first, "last": piece.last}).encode())


def main() -> int:
    stdin, out = sys.stdin.buffer, sys.stdout.buffer
    piece: Piece | None = None
    guarded = False
    while True:
        req = _request(stdin)
        if req is None:
            return 0
        try:
            if not guarded:
                guard(int(req.get("memory_bytes") or 0))
                guarded = True
            _allow_time()
            op = req["op"]
            if op == "look":
                def progress(done: int, total: int) -> None:
                    _frame(out, b"S", json.dumps([done, total]).encode())
                    out.flush()

                idx = Index(req["path"], walk(req["path"], progress))
                facts = border(idx, req["alpha2"]) if req.get("border", True) else None
                _frame(out, b"B", idx.spans.tobytes())
                _frame(out, b"E", json.dumps({"ways": idx.ways, "relations": idx.relations, "border": facts}).encode())
            elif op == "begin":
                piece = Piece(req)
                _frame(out, b"E", b"{}")
            else:
                assert piece is not None
                piece.run(int(req["kind"]), int(req["start"]), int(req["end"]))
                _answer(out, piece)
        except MemoryError:
            piece = None
            _frame(out, b"X", json.dumps({"class": "MemoryError", "text": "the map reader ran out of the memory it may use"}).encode())
        except Exception as exc:  # noqa: BLE001 - said to the parent, which decides
            name, text = type(exc).__name__, str(exc)[:300]
            if not isinstance(exc, pbf.PbfError | BorderError) and isinstance(exc, pbf.DAMAGE):
                name, text = "PbfError", f"the file could not be decoded ({name})"
            elif not isinstance(exc, pbf.PbfError | ValueError):
                text = ""
            _frame(out, b"X", json.dumps({"class": name, "text": text}).encode())
        out.flush()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:  # the app stopped listening: nothing is left to do
        os._exit(0)
